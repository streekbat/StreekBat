import os
from dotenv import load_dotenv
from leetcode_client import check_session_health, fetch_daily_problem

load_dotenv()


def run_poc():
    lc_session = (
        os.getenv("TEST_LEETCODE_SESSION") or os.getenv("LEETCODE_SESSION") or ""
    ).strip()
    csrf_token = (
        os.getenv("TEST_CSRF_TOKEN") or os.getenv("CSRF_TOKEN") or ""
    ).strip()

    if not lc_session or not csrf_token:
        print("Error: .env file mein TEST_LEETCODE_SESSION aur TEST_CSRF_TOKEN set kijiye.")
        return

    health = check_session_health(lc_session, csrf_token)
    print("Health Check:", health)

    if not health.get("ok") or not health.get("is_signed_in"):
        print("Session valid nahi hai ya Cloudflare block mila.")
        return

    daily = fetch_daily_problem(lc_session, csrf_token)
    print("\n--- Aaj ka Daily Problem ---")
    print(f"Date       : {daily['date']}")
    print(f"Problem    : {daily['question_id']}. {daily['title']} ({daily['difficulty']})")
    print(f"Slug       : {daily['slug']}")
    print(f"Status     : {daily['user_status']}")


if __name__ == "__main__":
    run_poc()
