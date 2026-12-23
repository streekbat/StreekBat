import json
import os
from datetime import date, datetime, timezone
from typing import Optional

from groq import Groq

from crypto import decrypt_text
from db import get_db, increment_metric, maybe_update_refreshed_cookies
from leetcode_client import fetch_daily_problem, run_code_and_poll
from solver import _html_to_text, generate_styled_solution, repair_solution

FACTORY_LANGS = tuple(
    x.strip().lower()
    for x in os.getenv("POTD_FACTORY_LANGS", "python3,cpp,java").split(",")
    if x.strip()
)

DEFAULT_STYLE_NOTES = (
    "Clean, idiomatic competitive programming style with clear variable names "
    "and optimal time/space complexity."
)


def normalize_lang(lang: str) -> str:
    raw = (lang or "python3").strip().lower()
    if raw in ("py", "python", "python3"):
        return "python3"
    if raw in ("c++", "cpp"):
        return "cpp"
    if raw == "java":
        return "java"
    return raw


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _save_cookies(user_id: Optional[int], new_sess: Optional[str], new_csrf: Optional[str]) -> None:
    if not user_id or (not new_sess and not new_csrf):
        return
    with get_db() as conn:
        maybe_update_refreshed_cookies(conn, user_id, new_sess, new_csrf)


def _mark_session_invalid(user_id: Optional[int]) -> None:
    if not user_id:
        return
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("UPDATE users SET session_valid = FALSE, updated_at = NOW() WHERE id = %s", (user_id,))


def _get_factory_credentials() -> tuple[Optional[int], str, str]:
    """Use dedicated FACTORY_LC_* env vars if set, otherwise borrow the freshest valid user session."""
    env_sess = (os.getenv("FACTORY_LC_SESSION") or "").strip()
    env_csrf = (os.getenv("FACTORY_LC_CSRF") or "").strip()
    if env_sess and env_csrf:
        return None, env_sess, env_csrf

    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, enc_session, enc_csrf
            FROM users
            WHERE session_valid = TRUE
            ORDER BY session_synced_at DESC NULLS LAST, id ASC
            LIMIT 1
            """
        )
        row = cur.fetchone()

    if not row:
        raise RuntimeError("No valid LeetCode session available for POTD factory")

    return row["id"], decrypt_text(row["enc_session"]), decrypt_text(row["enc_csrf"])


def format_run_feedback(run_res: dict) -> str:
    """Build cookie-free judge feedback safe to pass into LLM repair prompts."""
    parts = []
    if run_res.get("compile_error"):
        parts.append(f"Compile Error:\n{run_res['compile_error']}")
    if run_res.get("runtime_error"):
        parts.append(f"Runtime Error:\n{run_res['runtime_error']}")
    if run_res.get("code_output") is not None or run_res.get("expected_output") is not None:
        parts.append(f"Output: {run_res.get('code_output')}\nExpected: {run_res.get('expected_output')}")
    if run_res.get("std_output"):
        parts.append(f"Stdout: {run_res.get('std_output')}")
    if run_res.get("error"):
        parts.append(f"Error: {run_res['error']}")
    return "\n".join(parts)[:1200] or str(run_res.get("verdict") or "Sample Failed")


def _generate_review_summary(title: str, problem_html: str, code: str, lang: str) -> str:
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        return ""
    try:
        increment_metric("llm_calls")
        client = Groq(api_key=api_key)
        model = os.getenv("GROQ_REVIEW_MODEL") or os.getenv("GROQ_MODEL") or "llama-3.3-70b-versatile"
        problem_text = _html_to_text(problem_html)[:1800]
        prompt = (
            f"Write a concise 4-bullet study review for this accepted {lang} solution to LeetCode '{title}'.\n"
            "Include: (1) Core intuition, (2) Key edge case handled, (3) Time complexity, (4) Space complexity.\n"
            "Keep the entire response under 90 words in plain text.\n\n"
            f"Problem:\n{problem_text}\n\nCode:\n{code}"
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=220,
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception:
        return ""


def fetch_and_cache_potd(target_date: Optional[date] = None) -> dict:
    run_date = target_date or _today_utc()

    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM daily_potd WHERE run_date = %s", (run_date,))
        existing = cur.fetchone()
        if existing:
            return json.loads(json.dumps(dict(existing), default=str))

    user_id, lc_session, csrf_token = _get_factory_credentials()
    daily = fetch_daily_problem(lc_session, csrf_token)

    if daily.get("is_signed_in"):
        _save_cookies(user_id, daily.get("refreshed_session"), daily.get("refreshed_csrf"))
    elif user_id:
        _mark_session_invalid(user_id)

    potd_date = date.fromisoformat(daily["date"]) if daily.get("date") else run_date
    snippets = daily.get("snippets") or {}

    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO daily_potd (
                run_date, question_id, problem_slug, problem_title,
                difficulty, content, example_testcases, snippets
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (run_date) DO UPDATE SET
                question_id = EXCLUDED.question_id,
                problem_slug = EXCLUDED.problem_slug,
                problem_title = EXCLUDED.problem_title,
                difficulty = EXCLUDED.difficulty,
                content = EXCLUDED.content,
                example_testcases = EXCLUDED.example_testcases,
                snippets = EXCLUDED.snippets
            RETURNING *
            """,
            (
                potd_date,
                str(daily["question_id"]),
                daily["slug"],
                daily["title"],
                daily.get("difficulty"),
                daily.get("content") or "",
                daily.get("example_testcases") or "",
                json.dumps(snippets),
            ),
        )
        row = cur.fetchone()

    return json.loads(json.dumps(dict(row), default=str))


def get_verified_solution(run_date: str | date, lang: str) -> Optional[dict]:
    norm_lang = normalize_lang(lang)
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM daily_potd_solutions
            WHERE run_date = %s AND lang = %s AND verified = TRUE
            """,
            (run_date, norm_lang),
        )
        row = cur.fetchone()
    return json.loads(json.dumps(dict(row), default=str)) if row else None


def generate_initial_candidate(potd: dict, lang: str) -> dict:
    norm_lang = normalize_lang(lang)
    snippets = potd.get("snippets") or {}
    if isinstance(snippets, str):
        snippets = json.loads(snippets)

    starter_code = snippets.get(norm_lang)
    if not starter_code:
        return {"ok": False, "lang": norm_lang, "error": f"No starter snippet for {norm_lang}"}

    increment_metric("llm_calls")
    code = generate_styled_solution(
        title=potd["problem_title"],
        problem_html=potd.get("content") or "",
        starter_code=starter_code,
        lang=norm_lang,
        style_notes=DEFAULT_STYLE_NOTES,
    )
    return {"ok": True, "lang": norm_lang, "starter_code": starter_code, "code": code}


def verify_candidate_once(potd: dict, lang: str, code: str) -> dict:
    norm_lang = normalize_lang(lang)
    user_id, lc_session, csrf_token = _get_factory_credentials()
    run_res = run_code_and_poll(
        lc_session=lc_session,
        csrf_token=csrf_token,
        slug=potd["problem_slug"],
        question_id=str(potd["question_id"]),
        lang=norm_lang,
        typed_code=code,
        data_input=potd.get("example_testcases") or "",
    )

    if run_res.get("auth_expired"):
        _mark_session_invalid(user_id)
    else:
        _save_cookies(user_id, run_res.get("refreshed_session"), run_res.get("refreshed_csrf"))

    passed = bool(run_res.get("passed"))
    verdict = run_res.get("verdict") or run_res.get("error") or ("Accepted" if passed else "Sample Failed")
    return {
        "ok": bool(run_res.get("ok")),
        "passed": passed,
        "verdict": verdict,
        "feedback": "" if passed else format_run_feedback(run_res),
        "rate_limited": bool(run_res.get("rate_limited")),
        "auth_expired": bool(run_res.get("auth_expired")),
    }


def repair_candidate_once(
    potd: dict,
    lang: str,
    starter_code: str,
    previous_code: str,
    verdict: str,
    feedback: str,
) -> str:
    increment_metric("llm_calls")
    return repair_solution(
        title=potd["problem_title"],
        problem_html=potd.get("content") or "",
        starter_code=starter_code,
        lang=normalize_lang(lang),
        style_notes=DEFAULT_STYLE_NOTES,
        previous_code=previous_code,
        verdict=verdict,
        feedback=feedback,
    )


def save_factory_solution(potd: dict, lang: str, code: str, verified: bool, verdict: str) -> dict:
    norm_lang = normalize_lang(lang)
    review_summary = (
        _generate_review_summary(potd["problem_title"], potd.get("content") or "", code, norm_lang)
        if verified
        else ""
    )

    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO daily_potd_solutions (
                run_date, lang, base_code, verified, verdict, review_summary
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_date, lang) DO UPDATE SET
                base_code = EXCLUDED.base_code,
                verified = EXCLUDED.verified,
                verdict = EXCLUDED.verdict,
                review_summary = EXCLUDED.review_summary,
                created_at = NOW()
            """,
            (potd["run_date"], norm_lang, code, verified, verdict, review_summary),
        )

    return {"lang": norm_lang, "verified": verified, "verdict": verdict, "has_review": bool(review_summary)}


def get_cached_potd_solution(run_date: date | str, lang: str) -> tuple[Optional[dict], Optional[dict]]:
    """Fetch today's cached POTD metadata and verified solution for a user's preferred language."""
    norm_lang = normalize_lang(lang)
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM daily_potd WHERE run_date = %s", (run_date,))
        potd = cur.fetchone()
        if not potd:
            return None, None

        cur.execute(
            """
            SELECT * FROM daily_potd_solutions
            WHERE run_date = %s AND lang = %s AND verified = TRUE
            """,
            (run_date, norm_lang),
        )
        sol = cur.fetchone()

    potd_dict = json.loads(json.dumps(dict(potd), default=str))
    sol_dict = json.loads(json.dumps(dict(sol), default=str)) if sol else None
    return potd_dict, sol_dict
