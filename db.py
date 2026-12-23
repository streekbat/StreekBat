import os
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import RealDictCursor

from crypto import encrypt_text

load_dotenv()

IST = timezone(timedelta(hours=5, minutes=30))


def today_ist() -> date:
    return datetime.now(IST).date()


@contextmanager
def get_db():
    conn = psycopg2.connect(os.getenv("DATABASE_URL"), cursor_factory=RealDictCursor)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def maybe_update_refreshed_cookies(conn, user_id: int, new_sess: str | None, new_csrf: str | None):
    if not new_sess and not new_csrf:
        return
    with conn.cursor() as cur:
        if new_sess and new_csrf:
            cur.execute(
                "UPDATE users SET enc_session=%s, enc_csrf=%s, session_valid=TRUE, expiry_alert_stage=0, session_synced_at=NOW(), updated_at=NOW() WHERE id=%s",
                (encrypt_text(new_sess), encrypt_text(new_csrf), user_id),
            )
        elif new_sess:
            cur.execute(
                "UPDATE users SET enc_session=%s, session_valid=TRUE, expiry_alert_stage=0, session_synced_at=NOW(), updated_at=NOW() WHERE id=%s",
                (encrypt_text(new_sess), user_id),
            )
        elif new_csrf:
            cur.execute(
                "UPDATE users SET enc_csrf=%s, session_valid=TRUE, expiry_alert_stage=0, session_synced_at=NOW(), updated_at=NOW() WHERE id=%s",
                (encrypt_text(new_csrf), user_id),
            )


def ensure_daily_run(conn, user_id: int, run_date: date, slug: str, title: str):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO daily_runs (user_id, run_date, problem_slug, problem_title, status)
            VALUES (%s, %s, %s, %s, 'PENDING')
            ON CONFLICT (user_id, run_date) DO NOTHING;
            """,
            (user_id, run_date, slug, title),
        )
        cur.execute(
            "SELECT * FROM daily_runs WHERE user_id=%s AND run_date=%s",
            (user_id, run_date),
        )
        return cur.fetchone()


def increment_metric(metric_key: str, amount: int = 1, metric_date: date | None = None):
    mdate = metric_date or today_ist()
    try:
        with get_db() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO usage_metrics (metric_date, metric_key, metric_value, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (metric_date, metric_key) DO UPDATE SET
                    metric_value = usage_metrics.metric_value + EXCLUDED.metric_value,
                    updated_at = NOW();
                """,
                (mdate, metric_key, amount),
            )
    except Exception:
        pass


def get_capacity_snapshot() -> dict:
    rdate = today_ist()
    limits = {
        "db_mb": float(os.getenv("LIMIT_DB_MB", "500")),
        "daily_emails": int(os.getenv("LIMIT_DAILY_EMAILS", "300")),
        "monthly_jobs": int(os.getenv("LIMIT_MONTHLY_JOBS", "50000")),
        "daily_llm_calls": int(os.getenv("LIMIT_DAILY_LLM_CALLS", "1000")),
        "active_users": int(os.getenv("LIMIT_ACTIVE_USERS", "100")),
    }
    warn_pct = float(os.getenv("CAPACITY_WARN_PCT", "40"))
    crit_pct = float(os.getenv("CAPACITY_CRIT_PCT", "75"))

    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_database_size(current_database()) AS db_bytes;")
        db_mb = round((cur.fetchone()["db_bytes"] or 0) / (1024 * 1024), 2)

        cur.execute("SELECT COUNT(*) AS cnt FROM users WHERE session_valid = TRUE;")
        active_users = int(cur.fetchone()["cnt"] or 0)

        cur.execute(
            "SELECT metric_key, metric_value FROM usage_metrics WHERE metric_date = %s;",
            (rdate,),
        )
        today_map = {r["metric_key"]: int(r["metric_value"]) for r in cur.fetchall()}

        cur.execute(
            """
            SELECT COALESCE(SUM(metric_value), 0) AS total
            FROM usage_metrics
            WHERE metric_key = 'job_runs'
              AND metric_date >= date_trunc('month', %s::date)::date;
            """,
            (rdate,),
        )
        monthly_jobs = int(cur.fetchone()["total"] or 0)

    current = {
        "db_mb": db_mb,
        "daily_emails": today_map.get("emails_sent", 0),
        "monthly_jobs": monthly_jobs,
        "daily_llm_calls": today_map.get("llm_calls", 0),
        "active_users": active_users,
    }

    report = {}
    alerts = []
    for key, used in current.items():
        cap = limits[key]
        pct = round((used / cap) * 100, 1) if cap > 0 else 0.0
        level = "OK"
        if pct >= crit_pct:
            level = "CRITICAL"
            alerts.append(f"CRITICAL: {key} at {used}/{cap} ({pct}%)")
        elif pct >= warn_pct:
            level = "WARNING"
            alerts.append(f"WARNING: {key} at {used}/{cap} ({pct}%)")
        report[key] = {"used": used, "limit": cap, "pct": pct, "level": level}

    return {
        "date": str(rdate),
        "warn_threshold_pct": warn_pct,
        "crit_threshold_pct": crit_pct,
        "metrics": report,
        "alerts": alerts,
        "rescue_failures_today": today_map.get("rescue_failures", 0),
    }
