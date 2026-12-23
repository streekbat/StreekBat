import json
import os
from datetime import date, datetime, timezone
from typing import Optional

from groq import Groq

from crypto import decrypt_text
from db import get_db, increment_metric, maybe_update_refreshed_cookies
from leetcode_client import fetch_daily_problem, run_code_and_poll
from public_solutions import fetch_public_accepted_solution
from solver import _html_to_text, generate_styled_solution, repair_solution

FACTORY_LANGS = tuple(
    x.strip().lower()
    for x in os.getenv("POTD_FACTORY_LANGS", "python3,cpp,java").split(",")
    if x.strip()
)

FACTORY_POOL_SIZE = int(os.getenv("POTD_FACTORY_POOL_SIZE", "5"))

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


def _get_factory_credential_pool(limit: int = FACTORY_POOL_SIZE) -> list[tuple[Optional[int], str, str]]:
    """Build a failover pool of freshest active user sessions, with FACTORY_LC_* env vars only as last-resort fallback."""
    pool: list[tuple[Optional[int], str, str]] = []
    max_rows = max(1, limit)

    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, enc_session, enc_csrf
            FROM users
            WHERE session_valid = TRUE
            ORDER BY session_synced_at DESC NULLS LAST, id ASC
            LIMIT %s
            """,
            (max_rows,),
        )
        rows = cur.fetchall()

    for row in rows:
        try:
            sess = decrypt_text(row["enc_session"])
            csrf = decrypt_text(row["enc_csrf"])
            if sess and csrf:
                pool.append((row["id"], sess, csrf))
        except Exception:
            continue

    env_sess = (os.getenv("FACTORY_LC_SESSION") or "").strip()
    env_csrf = (os.getenv("FACTORY_LC_CSRF") or "").strip()
    if env_sess and env_csrf:
        pool.append((None, env_sess, env_csrf))

    return pool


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
        if existing and existing.get("question_frontend_id"):
            return json.loads(json.dumps(dict(existing), default=str))

    daily = None
    try:
        cand = fetch_daily_problem("", "")
        if cand and cand.get("slug") and cand.get("question_id"):
            daily = cand
    except Exception:
        daily = None

    if not daily:
        last_err = None
        for user_id, lc_session, csrf_token in _get_factory_credential_pool():
            try:
                cand = fetch_daily_problem(lc_session, csrf_token)
            except Exception as err:
                last_err = err
                continue

            if cand.get("is_signed_in"):
                _save_cookies(user_id, cand.get("refreshed_session"), cand.get("refreshed_csrf"))
            elif user_id:
                _mark_session_invalid(user_id)

            if cand.get("slug") and cand.get("question_id"):
                daily = cand
                break

        if not daily:
            if existing:
                return json.loads(json.dumps(dict(existing), default=str))
            raise RuntimeError(f"Failed to fetch daily POTD from public endpoint and session pool: {last_err}")

    potd_date = date.fromisoformat(daily["date"]) if daily.get("date") else run_date
    snippets = daily.get("snippets") or {}
    frontend_id = str(daily.get("question_frontend_id") or daily["question_id"])

    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO daily_potd (
                run_date, question_id, question_frontend_id, problem_slug, problem_title,
                difficulty, content, example_testcases, snippets
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (run_date) DO UPDATE SET
                question_id = EXCLUDED.question_id,
                question_frontend_id = EXCLUDED.question_frontend_id,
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
                frontend_id,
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


def try_fetch_public_solution(potd: dict, lang: str) -> dict:
    """Tier 1 (doocs -> walkccc) + Tier 2 (LeetCode Community) lookup validated against starter_code."""
    norm_lang = normalize_lang(lang)
    snippets = potd.get("snippets") or {}
    if isinstance(snippets, str):
        snippets = json.loads(snippets)

    starter_code = snippets.get(norm_lang)
    if not starter_code:
        return {"hit": False, "lang": norm_lang, "error": f"No starter snippet for {norm_lang}"}

    found = fetch_public_accepted_solution(
        frontend_id=str(potd.get("question_frontend_id") or ""),
        title=potd.get("problem_title") or "",
        slug=potd.get("problem_slug") or "",
        lang=norm_lang,
        starter_code=starter_code,
    )
    if not found:
        return {"hit": False, "lang": norm_lang}

    return {
        "hit": True,
        "lang": norm_lang,
        "code": found["code"],
        "source": found["source"],
        "url": found.get("url", ""),
    }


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
    pool = _get_factory_credential_pool()
    if not pool:
        return {
            "ok": False,
            "passed": False,
            "verdict": "NO_VALID_SESSIONS",
            "feedback": "No valid LeetCode sessions available for POTD verification.",
            "rate_limited": False,
            "auth_expired": True,
            "pool_exhausted": True,
            "sessions_tried": 0,
        }

    sessions_tried = 0
    saw_rate_limited = False
    saw_auth_expired = False

    for user_id, lc_session, csrf_token in pool:
        sessions_tried += 1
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
            saw_auth_expired = True
            continue

        _save_cookies(user_id, run_res.get("refreshed_session"), run_res.get("refreshed_csrf"))

        if run_res.get("rate_limited"):
            saw_rate_limited = True
            continue

        passed = bool(run_res.get("passed"))
        verdict = run_res.get("verdict") or run_res.get("error") or ("Accepted" if passed else "Sample Failed")
        return {
            "ok": bool(run_res.get("ok")),
            "passed": passed,
            "verdict": verdict,
            "feedback": "" if passed else format_run_feedback(run_res),
            "rate_limited": False,
            "auth_expired": False,
            "pool_exhausted": False,
            "sessions_tried": sessions_tried,
        }

    verdict = "Rate Limited (Pool Exhausted)" if saw_rate_limited else "Session Expired (Pool Exhausted)"
    return {
        "ok": False,
        "passed": False,
        "verdict": verdict,
        "feedback": f"All {sessions_tried} candidate factory sessions failed (expired or rate-limited).",
        "rate_limited": saw_rate_limited,
        "auth_expired": saw_auth_expired and not saw_rate_limited,
        "pool_exhausted": True,
        "sessions_tried": sessions_tried,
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


def save_factory_solution(
    potd: dict,
    lang: str,
    code: str,
    verified: bool,
    verdict: str,
    source: str = "llm_factory",
) -> dict:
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
                run_date, lang, base_code, verified, verdict, source, review_summary
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_date, lang) DO UPDATE SET
                base_code = EXCLUDED.base_code,
                verified = EXCLUDED.verified,
                verdict = EXCLUDED.verdict,
                source = EXCLUDED.source,
                review_summary = EXCLUDED.review_summary,
                created_at = NOW()
            """,
            (potd["run_date"], norm_lang, code, verified, verdict, source, review_summary),
        )

    return {
        "lang": norm_lang,
        "verified": verified,
        "verdict": verdict,
        "source": source,
        "has_review": bool(review_summary),
    }


def promote_accepted_solution(
    run_date: date | str,
    lang: str,
    code: str,
    problem_title: str = "",
    problem_html: str = "",
    source: str = "canary_writeback",
) -> dict:
    """Tier 4 Canary Write-Back: persist a proven hidden-testcase Accepted solution for all remaining users."""
    norm_lang = normalize_lang(lang)
    if not code or not code.strip():
        return {"promoted": False, "reason": "empty_code"}

    run_date_obj = date.fromisoformat(str(run_date))
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT run_date, problem_title, content FROM daily_potd WHERE run_date = %s", (run_date_obj,))
        potd_row = cur.fetchone()

    if not potd_row:
        try:
            fetched = fetch_and_cache_potd(run_date_obj)
            if str(fetched.get("run_date")) != str(run_date_obj):
                return {"promoted": False, "reason": "potd_date_mismatch"}
            potd_row = fetched
        except Exception as err:
            return {"promoted": False, "reason": f"missing_potd_row: {err}"}

    title = problem_title or potd_row.get("problem_title") or ""
    html = problem_html or potd_row.get("content") or ""
    review_summary = _generate_review_summary(title, html, code, norm_lang)

    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO daily_potd_solutions (
                run_date, lang, base_code, verified, verdict, source, review_summary
            )
            VALUES (%s, %s, %s, TRUE, 'Accepted', %s, %s)
            ON CONFLICT (run_date, lang) DO UPDATE SET
                base_code = EXCLUDED.base_code,
                verified = TRUE,
                verdict = 'Accepted',
                source = EXCLUDED.source,
                review_summary = CASE
                    WHEN EXCLUDED.review_summary <> '' THEN EXCLUDED.review_summary
                    ELSE daily_potd_solutions.review_summary
                END,
                created_at = NOW()
            """,
            (run_date_obj, norm_lang, code, source, review_summary),
        )

    return {"promoted": True, "lang": norm_lang, "source": source, "has_review": bool(review_summary)}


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
