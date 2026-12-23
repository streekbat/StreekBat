import time
from datetime import date, datetime, timezone
from curl_cffi import requests as cffi_requests

GRAPHQL_URL = "https://leetcode.com/graphql"
READ_RETRY_STATUSES = {429, 500, 502, 503, 504}
AUTH_ERROR_STATUSES = {401, 403}


def _build_session(lc_session: str | None = None, csrf_token: str | None = None, referer: str = "https://leetcode.com/"):
    sess = cffi_requests.Session(impersonate="chrome")
    headers = {
        "Content-Type": "application/json",
        "Origin": "https://leetcode.com",
        "Referer": referer,
    }
    if csrf_token:
        headers["x-csrftoken"] = csrf_token
        sess.cookies.set("csrftoken", csrf_token, domain=".leetcode.com")
    if lc_session:
        sess.cookies.set("LEETCODE_SESSION", lc_session, domain=".leetcode.com")
    return sess, headers


def _safe_json(res) -> dict | None:
    try:
        data = res.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _post_request(
    url: str,
    payload: dict,
    lc_session: str | None = None,
    csrf_token: str | None = None,
    referer: str = "https://leetcode.com/",
    timeout: int = 20,
    allow_retry: bool = True,
):
    attempts = 3 if allow_retry else 1
    last_exc = None
    last_pair = None

    for attempt in range(1, attempts + 1):
        sess, headers = _build_session(lc_session, csrf_token, referer=referer)
        try:
            res = sess.post(url, json=payload, headers=headers, timeout=timeout)
            last_pair = (sess, headers, res)
            if not allow_retry or res.status_code not in READ_RETRY_STATUSES:
                return sess, headers, res
        except Exception as exc:
            last_exc = exc
            if attempt == attempts:
                raise
        if attempt < attempts:
            time.sleep(2 * attempt)

    if last_pair is not None:
        return last_pair
    raise RuntimeError(f"Request failed: {last_exc}")


def check_session_health(lc_session: str, csrf_token: str) -> dict:
    payload = {"query": "query globalData { userStatus { username isSignedIn } }"}
    sess, _, res = _post_request(GRAPHQL_URL, payload, lc_session, csrf_token, allow_retry=True)
    if res.status_code != 200:
        return {
            "ok": False,
            "status_code": res.status_code,
            "auth_expired": res.status_code in AUTH_ERROR_STATUSES,
            "error": res.text[:200],
        }

    body = _safe_json(res)
    if not body or "data" not in body:
        return {"ok": False, "status_code": res.status_code, "error": "Non-JSON or Cloudflare response"}

    user_status = (body.get("data") or {}).get("userStatus") or {}
    return {
        "ok": True,
        "is_signed_in": bool(user_status.get("isSignedIn")),
        "username": user_status.get("username"),
        "refreshed_session": sess.cookies.get("LEETCODE_SESSION"),
        "refreshed_csrf": sess.cookies.get("csrftoken"),
    }


def fetch_daily_problem(lc_session: str = "", csrf_token: str = "") -> dict:
    payload = {
        "query": """
        query questionOfToday {
          userStatus {
            isSignedIn
            username
          }
          activeDailyCodingChallengeQuestion {
            date
            userStatus
            question {
              questionId
              questionFrontendId
              title
              titleSlug
              difficulty
              content
              exampleTestcases
              sampleTestCase
              codeSnippets {
                langSlug
                code
              }
            }
          }
        }
        """
    }
    sess, _, res = _post_request(GRAPHQL_URL, payload, lc_session, csrf_token, allow_retry=True)
    res.raise_for_status()

    body = _safe_json(res)
    if not body or not body.get("data") or not body["data"].get("activeDailyCodingChallengeQuestion"):
        raise RuntimeError(f"Invalid LeetCode GraphQL response: {res.text[:200]}")

    user_status = body["data"].get("userStatus") or {}
    daily = body["data"]["activeDailyCodingChallengeQuestion"]
    q = daily["question"]
    snippets = q.get("codeSnippets") or []

    return {
        "date": daily["date"],
        "user_status": daily["userStatus"],
        "is_signed_in": bool(user_status.get("isSignedIn")),
        "username": user_status.get("username"),
        "question_id": q["questionId"],
        "question_frontend_id": str(q.get("questionFrontendId") or q["questionId"]),
        "title": q["title"],
        "slug": q["titleSlug"],
        "difficulty": q["difficulty"],
        "content": q["content"],
        "example_testcases": q.get("exampleTestcases") or q.get("sampleTestCase") or "",
        "snippets": {s["langSlug"]: s["code"] for s in snippets},
        "refreshed_session": sess.cookies.get("LEETCODE_SESSION"),
        "refreshed_csrf": sess.cookies.get("csrftoken"),
    }


def verify_daily_solved_public(username: str, slug: str, challenge_date_iso: str) -> dict:
    """
    Independent public profile check by username (no user cookies needed).
    Confirms an Accepted submission for `slug` exists within the UTC challenge day.
    """
    payload = {
        "query": """
        query recentAcSubmissions($username: String!, $limit: Int!) {
          recentAcSubmissionList(username: $username, limit: $limit) {
            titleSlug
            timestamp
          }
        }
        """,
        "variables": {"username": username, "limit": 20},
    }
    _, _, res = _post_request(
        GRAPHQL_URL,
        payload,
        referer=f"https://leetcode.com/u/{username}/",
        allow_retry=True,
    )
    if res.status_code != 200:
        return {"ok": False, "solved": False, "error": f"HTTP {res.status_code}"}

    body = _safe_json(res)
    if not body or not body.get("data"):
        return {"ok": False, "solved": False, "error": "Invalid GraphQL response"}

    subs = body["data"].get("recentAcSubmissionList")
    if subs is None:
        return {"ok": False, "solved": False, "error": "Profile not found or private"}

    day = date.fromisoformat(challenge_date_iso[:10])
    start_ts = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    end_ts = start_ts + 86400

    for sub in subs:
        if sub.get("titleSlug") == slug:
            try:
                ts = int(sub.get("timestamp", 0))
            except (TypeError, ValueError):
                continue
            if start_ts <= ts < end_ts:
                return {"ok": True, "solved": True, "timestamp": ts}

    return {"ok": True, "solved": False}


def run_code_and_poll(
    lc_session: str,
    csrf_token: str,
    slug: str,
    question_id: str,
    lang: str,
    typed_code: str,
    data_input: str,
) -> dict:
    """Tests code against LeetCode's sample test cases BEFORE calling /submit/."""
    url = f"https://leetcode.com/problems/{slug}/interpret_solution/"
    body = {
        "lang": lang,
        "question_id": str(question_id),
        "typed_code": typed_code,
        "data_input": data_input,
    }
    # Never auto-retry write endpoints in-process (prevents 429 cooldown spam)
    sess, headers, res = _post_request(
        url,
        body,
        lc_session,
        csrf_token,
        referer=f"https://leetcode.com/problems/{slug}/",
        timeout=25,
        allow_retry=False,
    )
    if res.status_code != 200:
        return {
            "ok": False,
            "passed": False,
            "status_code": res.status_code,
            "rate_limited": res.status_code == 429,
            "auth_expired": res.status_code in AUTH_ERROR_STATUSES,
            "error": res.text[:250],
        }

    resp_json = _safe_json(res) or {}
    interpret_id = resp_json.get("interpret_id")
    if not interpret_id:
        return {"ok": False, "passed": False, "error": f"No interpret_id returned: {res.text[:200]}"}

    check_url = f"https://leetcode.com/submissions/detail/{interpret_id}/check/"
    for _ in range(12):
        time.sleep(2)
        chk = sess.get(check_url, headers=headers, timeout=15)
        if chk.status_code == 200:
            data = _safe_json(chk) or {}
            if data.get("state") == "SUCCESS":
                run_success = bool(data.get("run_success"))
                correct = bool(data.get("correct_answer"))
                verdict = data.get("status_msg") or ("Accepted" if (run_success and correct) else "Failed")
                return {
                    "ok": True,
                    "passed": run_success and correct,
                    "interpret_id": interpret_id,
                    "verdict": verdict,
                    "compile_error": data.get("full_compile_error") or data.get("compile_error") or "",
                    "runtime_error": data.get("full_runtime_error") or data.get("runtime_error") or "",
                    "code_output": data.get("code_answer"),
                    "expected_output": data.get("expected_code_answer"),
                    "std_output": data.get("std_output_list"),
                    "refreshed_session": sess.cookies.get("LEETCODE_SESSION"),
                    "refreshed_csrf": sess.cookies.get("csrftoken"),
                }

    return {"ok": False, "passed": False, "interpret_id": interpret_id, "error": "Run-code polling timed out"}


def submit_and_poll(
    lc_session: str,
    csrf_token: str,
    slug: str,
    question_id: str,
    lang: str,
    typed_code: str,
) -> dict:
    submit_url = f"https://leetcode.com/problems/{slug}/submit/"
    body = {
        "lang": lang,
        "question_id": str(question_id),
        "typed_code": typed_code,
    }
    # Never auto-retry /submit/ in-process (prevents duplicate submits & 429 bans)
    sess, headers, res = _post_request(
        submit_url,
        body,
        lc_session,
        csrf_token,
        referer=f"https://leetcode.com/problems/{slug}/",
        timeout=25,
        allow_retry=False,
    )
    if res.status_code != 200:
        return {
            "ok": False,
            "status_code": res.status_code,
            "rate_limited": res.status_code == 429,
            "auth_expired": res.status_code in AUTH_ERROR_STATUSES,
            "error": res.text[:250],
        }

    resp_json = _safe_json(res) or {}
    sub_id = resp_json.get("submission_id")
    if not sub_id:
        return {"ok": False, "error": f"No submission_id returned: {res.text[:200]}"}

    check_url = f"https://leetcode.com/submissions/detail/{sub_id}/check/"
    for _ in range(14):
        time.sleep(2)
        chk = sess.get(check_url, headers=headers, timeout=15)
        if chk.status_code == 200:
            data = _safe_json(chk) or {}
            if data.get("state") == "SUCCESS":
                return {
                    "ok": True,
                    "submission_id": sub_id,
                    "verdict": data.get("status_msg"),
                    "runtime": data.get("status_runtime"),
                    "memory": data.get("status_memory"),
                    "compile_error": data.get("full_compile_error") or data.get("compile_error") or "",
                    "runtime_error": data.get("full_runtime_error") or data.get("runtime_error") or "",
                    "last_testcase": data.get("last_testcase") or "",
                    "expected_output": data.get("expected_output") or "",
                    "code_output": data.get("code_output") or "",
                    "total_correct": data.get("total_correct"),
                    "total_testcases": data.get("total_testcases"),
                    "refreshed_session": sess.cookies.get("LEETCODE_SESSION"),
                    "refreshed_csrf": sess.cookies.get("csrftoken"),
                }

    return {"ok": False, "submission_id": sub_id, "error": "Polling timed out"}
