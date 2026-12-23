import json
import os
import random
from datetime import date, datetime, timedelta, timezone

import inngest
from dotenv import load_dotenv

from crypto import decrypt_text
from code_tweaker import tweak_solution
from potd_factory import (
    FACTORY_LANGS,
    fetch_and_cache_potd,
    generate_initial_candidate,
    get_cached_potd_solution,
    get_verified_solution,
    normalize_lang,
    promote_accepted_solution,
    repair_candidate_once,
    save_factory_solution,
    try_fetch_public_solution,
    verify_candidate_once,
)
from db import (
    IST,
    ensure_daily_run,
    get_capacity_snapshot,
    get_db,
    increment_metric,
    maybe_update_refreshed_cookies,
    today_ist,
)
from emailer import send_admin_escalation_email, send_audit_email
from leetcode_client import (
    check_session_health,
    fetch_daily_problem,
    run_code_and_poll,
    submit_and_poll,
    verify_daily_solved_public,
)
from notify import (
    build_busy_check_buttons,
    remove_telegram_buttons,
    send_admin_alert,
    send_telegram,
)
from solver import generate_styled_solution, repair_solution

load_dotenv()

inngest_client = inngest.Inngest(app_id="streekbat")

VALID_EVENING_SLOTS = ("20:00", "20:30", "21:00", "21:30", "22:00")
DEFAULT_EVENING_SLOT = "22:00"
# Order keeps busy_check in the earliest wave so its 20m expiry finishes before T+60m auto_rescue
STAGE_OFFSETS = (
    ("busy_check", 30),
    ("verify_retry", 90),
    ("remind", 0),
    ("auto_rescue", 60),
)


def is_dry_run() -> bool:
    return os.getenv("DRY_RUN", "true").lower() == "true"


def today_utc() -> date:
    """Matches LeetCode's 00:00 UTC (05:30 AM IST) daily challenge rollover."""
    return datetime.now(timezone.utc).date()


def challenge_date(daily: dict) -> date:
    """Prefer LeetCode's own challenge date if present; otherwise UTC date."""
    raw = daily.get("date")
    if isinstance(raw, str) and raw:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            pass
    return today_utc()


def _normalize_evening_slot(slot: str | None) -> str:
    val = (slot or "").strip()
    return val if val in VALID_EVENING_SLOTS else DEFAULT_EVENING_SLOT


def _minutes_to_slot(total_minutes: int) -> str | None:
    if total_minutes < 0 or total_minutes >= 24 * 60:
        return None
    hh, mm = divmod(total_minutes, 60)
    candidate = f"{hh:02d}:{mm:02d}"
    return candidate if candidate in VALID_EVENING_SLOTS else None


def _format_ist_time(slot: str, offset_minutes: int = 0) -> str:
    norm = _normalize_evening_slot(slot)
    hh, mm = map(int, norm.split(":"))
    total = (hh * 60 + mm + offset_minutes) % (24 * 60)
    h24, m = divmod(total, 60)
    suffix = "AM" if h24 < 12 else "PM"
    h12 = h24 % 12 or 12
    return f"{h12}:{m:02d} {suffix} IST"


def _format_lc_feedback(res: dict) -> str:
    parts = []
    if res.get("verdict"):
        parts.append(f"Verdict: {res['verdict']}")
    if res.get("compile_error"):
        parts.append(f"Compile Error:\n{str(res['compile_error'])[:800]}")
    if res.get("runtime_error"):
        parts.append(f"Runtime Error:\n{str(res['runtime_error'])[:800]}")
    if res.get("total_correct") is not None and res.get("total_testcases") is not None:
        parts.append(f"Passed: {res['total_correct']} / {res['total_testcases']} testcases")
    if res.get("last_testcase"):
        parts.append(f"Failing Testcase:\n{str(res['last_testcase'])[:500]}")
    if res.get("code_output") not in (None, ""):
        parts.append(f"Your Output: {str(res['code_output'])[:300]}")
    if res.get("expected_output") not in (None, ""):
        parts.append(f"Expected Output: {str(res['expected_output'])[:300]}")
    if res.get("error"):
        parts.append(f"Error: {str(res['error'])[:300]}")
    return "\n".join(parts) or "Unknown failure"


async def notify_admin_failure(ctx: inngest.Context) -> None:
    """Fires only after all automatic retries fail for a single user."""
    increment_metric("rescue_failures")
    orig_event = ctx.event.data.get("event", {}) if isinstance(ctx.event.data, dict) else {}
    orig_data = orig_event.get("data", {}) if isinstance(orig_event, dict) else {}
    err_info = ctx.event.data.get("error", {}) if isinstance(ctx.event.data, dict) else {}

    fn_id = ctx.event.data.get("function_id", "unknown") if isinstance(ctx.event.data, dict) else "unknown"
    err_msg = err_info.get("message", "Unknown error") if isinstance(err_info, dict) else str(err_info)
    user_id = orig_data.get("user_id")

    username = f"user_id={user_id}" if user_id else "unknown"
    user_email = ""
    handle = username
    if user_id:
        try:
            with get_db() as conn, conn.cursor() as cur:
                cur.execute("SELECT leetcode_username, email FROM users WHERE id=%s", (user_id,))
                row = cur.fetchone()
                if row:
                    username = row["leetcode_username"] or username
                    user_email = row["email"] or ""
                    handle = f"{username} ({user_email})" if user_email else username
        except Exception:
            pass

    buttons = None
    if user_id:
        buttons = [
            [
                {"text": "Retry Bot", "callback_data": f"admin_retry:{user_id}"},
                {"text": "Mark Manually Solved", "callback_data": f"admin_done:{user_id}"},
            ]
        ]

    await send_admin_alert(
        (
            f"[ADMIN ALERT] Isolated Failure (Other users unaffected)\n"
            f"Job: {fn_id}\n"
            f"User: {handle}\n"
            f"Error: {err_msg[:300]}\n\n"
            f"Step in manually for this user or tap Retry below."
        ),
        buttons=buttons,
    )

    try:
        sent = await send_admin_escalation_email(
            alert_title=f"Worker Failure: {fn_id}",
            username=username,
            user_email=user_email,
            run_date=today_utc().isoformat(),
            last_status="WORKER_CRASHED",
            last_verdict=fn_id,
            details=err_msg[:1000],
        )
        if sent:
            increment_metric("emails_sent")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 1. HEALTH CHECK (10:00 AM & 5:00 PM IST) — Fan-out per user
# ---------------------------------------------------------------------------
STAGGER_WAVE_SIZE = int(os.getenv("STAGGER_WAVE_SIZE", "20"))
STAGGER_SLOT_MINUTES = int(os.getenv("STAGGER_SLOT_MINUTES", "25"))
MAX_DAILY_EMAILS = int(os.getenv("MAX_DAILY_EMAILS", "180"))


async def _fan_out_staggered(
    ctx: inngest.Context,
    step_prefix: str,
    events: list[inngest.Event],
    window_minutes: int = STAGGER_SLOT_MINUTES,
    wave_size: int = STAGGER_WAVE_SIZE,
) -> int:
    if not events:
        return 0

    size = max(1, wave_size)
    waves = [events[i : i + size] for i in range(0, len(events), size)]
    if len(waves) == 1 or window_minutes <= 0:
        await ctx.step.send_event(f"{step_prefix}-w0", waves[0])
        return len(events)

    gap_seconds = 2 if is_dry_run() else max(30, int((window_minutes * 60) / (len(waves) - 1)))
    for idx, batch in enumerate(waves):
        if idx > 0:
            await ctx.step.sleep(f"{step_prefix}-sleep-{idx}", timedelta(seconds=gap_seconds))
        await ctx.step.send_event(f"{step_prefix}-w{idx}", batch)
    return len(events)


@inngest_client.create_function(
    fn_id="health-check-dispatch",
    trigger=inngest.TriggerCron(cron="TZ=Asia/Kolkata 0 10,17 * * *"),
    retries=2,
)
async def health_check_dispatch(ctx: inngest.Context) -> dict:
    def _load_ids():
        increment_metric("job_runs")
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE session_valid = TRUE")
            return [r["id"] for r in cur.fetchall()]

    user_ids = await ctx.step.run("load-user-ids", _load_ids)
    if user_ids:
        events = [inngest.Event(name="streekbat/health.user", data={"user_id": uid}) for uid in user_ids]
        await _fan_out_staggered(ctx, "fan-out-health", events, window_minutes=STAGGER_SLOT_MINUTES)
    return {"dispatched": len(user_ids)}


@inngest_client.create_function(
    fn_id="health-check-user",
    trigger=inngest.TriggerEvent(event="streekbat/health.user"),
    retries=2,
    concurrency=[inngest.Concurrency(limit=5)],
    on_failure=notify_admin_failure,
)
async def health_check_user(ctx: inngest.Context) -> dict:
    user_id = int(ctx.event.data["user_id"])

    def _check():
        increment_metric("job_runs")
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE id=%s", (user_id,))
            u = cur.fetchone()
            if not u:
                return {"status": "missing"}
            if not u.get("session_valid"):
                return {"status": "already_expired"}
            h = check_session_health(decrypt_text(u["enc_session"]), decrypt_text(u["enc_csrf"]))
            if h.get("ok") and h.get("is_signed_in"):
                maybe_update_refreshed_cookies(conn, u["id"], h.get("refreshed_session"), h.get("refreshed_csrf"))
                return {"status": "valid", "chat_id": u["telegram_chat_id"]}
            if not h.get("ok") and not h.get("auth_expired"):
                return {"status": "transient_error", "error": h.get("error")}
            prev_stage = int(u.get("expiry_alert_stage") or 0)
            cur.execute(
                """
                UPDATE users
                SET session_valid=FALSE,
                    expiry_alert_stage=GREATEST(COALESCE(expiry_alert_stage, 0), 1),
                    updated_at=NOW()
                WHERE id=%s
                """,
                (u["id"],),
            )
            return {
                "status": "expired",
                "should_notify": prev_stage < 1,
                "chat_id": u["telegram_chat_id"],
                "username": u["leetcode_username"],
            }

    res = await ctx.step.run("check-session", _check)
    if res["status"] == "expired" and res.get("should_notify") and res.get("chat_id"):
        await ctx.step.run(
            "notify-expired",
            lambda: send_telegram(
                res["chat_id"],
                "Alert: Aapka LeetCode session expire ho gaya hai. Laptop par Chrome extension se 10 second mein refresh kar lijiye warna raat ko streak rescue nahi ho payega.",
            ),
        )
    return res


# ---------------------------------------------------------------------------
# 2. FLEXIBLE EVENING PIPELINE (5 Slots: 8:00 PM - 10:00 PM IST, default 10 PM)
#    Single 30-min dispatcher across 8:00 PM - 11:30 PM IST (8 ticks/day):
#      T+0m Remind | T+30m Busy Check (expires T+50m) | T+60m Auto-Rescue | T+90m Verify/Retry
#    11:55 PM IST Final Audit sweeps all slots.
# ---------------------------------------------------------------------------
@inngest_client.create_function(
    fn_id="cron-evening-dispatcher",
    trigger=inngest.TriggerCron(cron="TZ=Asia/Kolkata 0,30 20-23 * * *"),
    retries=2,
)
async def cron_evening_dispatcher(ctx: inngest.Context) -> dict:
    def _load_tick():
        increment_metric("job_runs")
        now_ist = datetime.now(IST)
        raw_minutes = now_ist.hour * 60 + now_ist.minute
        tick_minutes = ((raw_minutes + 15) // 30) * 30
        if tick_minutes >= 24 * 60:
            return {"tick": "24:00", "items": [], "counts": {}}

        tick_hh, tick_mm = divmod(tick_minutes, 60)
        tick_label = f"{tick_hh:02d}:{tick_mm:02d}"
        rdate = today_utc()
        ist_today = today_ist()

        items = []
        counts = {}

        with get_db() as conn, conn.cursor() as cur:
            for stage, offset in STAGE_OFFSETS:
                target_slot = _minutes_to_slot(tick_minutes - offset)
                if not target_slot:
                    continue

                if stage == "remind":
                    cur.execute(
                        """
                        SELECT DISTINCT u.id
                        FROM users u
                        LEFT JOIN daily_runs dr
                          ON dr.user_id = u.id AND dr.run_date = %s
                        WHERE u.session_valid = TRUE
                          AND COALESCE(u.evening_slot, '22:00') = %s
                          AND (u.vacation_until IS NULL OR u.vacation_until < %s)
                          AND (dr.status IS NULL OR dr.status NOT IN ('ALREADY_SOLVED', 'RESCUED', 'USER_DECLINED'))
                        """,
                        (rdate, target_slot, ist_today),
                    )
                elif stage == "busy_check":
                    cur.execute(
                        """
                        SELECT DISTINCT u.id
                        FROM users u
                        LEFT JOIN daily_runs dr
                          ON dr.user_id = u.id AND dr.run_date = %s
                        WHERE u.session_valid = TRUE
                          AND COALESCE(u.evening_slot, '22:00') = %s
                          AND (u.vacation_until IS NULL OR u.vacation_until < %s)
                          AND (dr.status IS NULL OR dr.status NOT IN (
                              'ALREADY_SOLVED', 'RESCUED', 'USER_DECLINED', 'USER_PROMISED', 'RESCUE_QUEUED'
                          ))
                        """,
                        (rdate, target_slot, ist_today),
                    )
                elif stage == "auto_rescue":
                    cur.execute(
                        """
                        SELECT DISTINCT u.id
                        FROM users u
                        LEFT JOIN daily_runs dr
                          ON dr.user_id = u.id AND dr.run_date = %s
                        WHERE u.session_valid = TRUE
                          AND COALESCE(u.evening_slot, '22:00') = %s
                          AND (u.auto_fallback_consent = TRUE OR (u.vacation_until IS NOT NULL AND u.vacation_until >= %s))
                          AND (dr.status IS NULL OR dr.status NOT IN (
                              'ALREADY_SOLVED', 'RESCUED', 'USER_DECLINED', 'USER_PROMISED', 'RESCUE_QUEUED'
                          ))
                        """,
                        (rdate, target_slot, ist_today),
                    )
                elif stage == "verify_retry":
                    cur.execute(
                        """
                        SELECT DISTINCT u.id
                        FROM users u
                        LEFT JOIN daily_runs dr
                          ON dr.user_id = u.id AND dr.run_date = %s
                        WHERE u.session_valid = TRUE
                          AND COALESCE(u.evening_slot, '22:00') = %s
                          AND (u.auto_fallback_consent = TRUE OR (u.vacation_until IS NOT NULL AND u.vacation_until >= %s))
                          AND (dr.status IS NULL OR dr.status NOT IN (
                              'ALREADY_SOLVED', 'RESCUED', 'USER_DECLINED', 'RESCUE_QUEUED'
                          ))
                        """,
                        (rdate, target_slot, ist_today),
                    )

                uids = [r["id"] for r in cur.fetchall()]
                counts[f"{stage}@{target_slot}"] = len(uids)
                for uid in uids:
                    items.append({"user_id": uid, "stage": stage})

        return {"tick": tick_label, "items": items, "counts": counts}

    tick_data = await ctx.step.run("load-evening-tick", _load_tick)
    items = tick_data["items"]
    if items:
        has_busy = any(item["stage"] == "busy_check" for item in items)
        window_minutes = min(5, STAGGER_SLOT_MINUTES) if has_busy else min(15, STAGGER_SLOT_MINUTES)
        events = [
            inngest.Event(
                name="streekbat/stage.user",
                data={"user_id": item["user_id"], "stage": item["stage"]},
            )
            for item in items
        ]
        await _fan_out_staggered(ctx, "fan-out-evening", events, window_minutes=window_minutes)
    return {
        "tick": tick_data["tick"],
        "dispatched": len(items),
        "counts": tick_data["counts"],
    }


@inngest_client.create_function(
    fn_id="cron-stage-final-audit",
    trigger=inngest.TriggerCron(cron="TZ=Asia/Kolkata 55 23 * * *"),
    retries=2,
)
async def cron_stage_final_audit(ctx: inngest.Context) -> dict:
    def _load_final_audit():
        increment_metric("job_runs")
        rdate = today_utc()
        ist_today = today_ist()
        with get_db() as conn, conn.cursor() as cur:
            # Active users + same-night expired users (stage < 2); stops infinite nightly loops
            cur.execute(
                """
                SELECT DISTINCT u.id
                FROM users u
                LEFT JOIN daily_runs dr
                  ON dr.user_id = u.id AND dr.run_date = %s
                WHERE (u.session_valid = TRUE OR COALESCE(u.expiry_alert_stage, 0) < 2)
                  AND (u.auto_fallback_consent = TRUE OR (u.vacation_until IS NOT NULL AND u.vacation_until >= %s))
                  AND (dr.status IS NULL OR dr.status NOT IN ('ALREADY_SOLVED', 'RESCUED', 'USER_DECLINED'))
                """,
                (rdate, ist_today),
            )
            return [r["id"] for r in cur.fetchall()]

    user_ids = await ctx.step.run("load-final-audit-users", _load_final_audit)
    if user_ids:
        events = [
            inngest.Event(name="streekbat/stage.user", data={"user_id": uid, "stage": "final_audit"})
            for uid in user_ids
        ]
        await _fan_out_staggered(ctx, "fan-out-final_audit", events, window_minutes=0)
    return {"stage": "final_audit", "dispatched": len(user_ids)}


@inngest_client.create_function(
    fn_id="process-stage-user",
    trigger=inngest.TriggerEvent(event="streekbat/stage.user"),
    retries=3,
    concurrency=[
        inngest.Concurrency(limit=5),
        inngest.Concurrency(limit=1, key="event.data.user_id"),
    ],
    on_failure=notify_admin_failure,
)
async def process_stage_user(ctx: inngest.Context) -> dict:
    user_id = int(ctx.event.data["user_id"])
    stage = str(ctx.event.data["stage"])

    def _evaluate():
        increment_metric("job_runs")
        with get_db() as conn, conn.cursor() as cur:
            if stage == "final_audit":
                cur.execute(
                    "SELECT * FROM users WHERE id=%s AND (session_valid=TRUE OR COALESCE(expiry_alert_stage, 0) < 2)",
                    (user_id,),
                )
            else:
                cur.execute("SELECT * FROM users WHERE id=%s AND session_valid=TRUE", (user_id,))
            u = cur.fetchone()
            if not u:
                return {"action": "skip", "reason": "inactive"}

            user_slot = _normalize_evening_slot(u.get("evening_slot"))
            slot_label = _format_ist_time(user_slot, 0)
            busy_label = _format_ist_time(user_slot, 30)
            expire_label = _format_ist_time(user_slot, 50)
            rescue_label = _format_ist_time(user_slot, 60)
            verify_label = _format_ist_time(user_slot, 90)

            daily = fetch_daily_problem(decrypt_text(u["enc_session"]), decrypt_text(u["enc_csrf"]))
            if daily.get("is_signed_in"):
                maybe_update_refreshed_cookies(
                    conn, u["id"], daily.get("refreshed_session"), daily.get("refreshed_csrf")
                )

            rdate = challenge_date(daily)
            run = ensure_daily_run(conn, u["id"], rdate, daily["slug"], daily["title"])

            # Independent public username check (true profile verification)
            solved_live = daily["user_status"] == "Finish"
            if not solved_live and (stage in ("verify_retry", "final_audit") or not daily.get("is_signed_in")):
                pub = verify_daily_solved_public(u["leetcode_username"], daily["slug"], rdate.isoformat())
                if pub.get("ok") and pub.get("solved"):
                    solved_live = True

            if solved_live:
                prev_status = run.get("status")
                if prev_status != "RESCUED":
                    cur.execute(
                        "UPDATE daily_runs SET status='ALREADY_SOLVED', updated_at=NOW() WHERE id=%s",
                        (run["id"],),
                    )
                # Send ONE silent check-in when first detected during evening reminder/check
                if stage in ("remind", "busy_check") and prev_status not in ("ALREADY_SOLVED", "RESCUED"):
                    return {
                        "action": "already_solved_notify",
                        "chat_id": u["telegram_chat_id"],
                        "title": daily["title"],
                    }
                return {"action": "skip", "reason": "already_solved_live"}

            if run["status"] == "USER_DECLINED":
                return {"action": "skip", "reason": "USER_DECLINED"}

            # Detect dead cookie and advance one-way alert stage (0 -> 1 evening, -> 2 final_audit)
            if not daily.get("is_signed_in") or not u.get("session_valid"):
                prev_stage = int(u.get("expiry_alert_stage") or 0)
                next_stage = 2 if stage == "final_audit" else max(prev_stage, 1)
                should_notify = prev_stage < (2 if stage == "final_audit" else 1)
                if u.get("session_valid") or prev_stage != next_stage:
                    cur.execute(
                        "UPDATE users SET session_valid=FALSE, expiry_alert_stage=%s, updated_at=NOW() WHERE id=%s",
                        (next_stage, u["id"]),
                    )
                return {
                    "action": "session_expired",
                    "should_notify": should_notify,
                    "chat_id": u["telegram_chat_id"],
                    "username": u["leetcode_username"],
                    "email": u["email"],
                    "title": daily["title"],
                    "slug": daily["slug"],
                    "run_date": rdate.isoformat(),
                }

            on_vacation = bool(u.get("vacation_until") and u["vacation_until"] >= today_ist())

            if stage == "remind" and not on_vacation:
                cur.execute("UPDATE daily_runs SET status='REMINDED', updated_at=NOW() WHERE id=%s", (run["id"],))
                return {
                    "action": "remind",
                    "chat_id": u["telegram_chat_id"],
                    "title": daily["title"],
                    "slot_label": slot_label,
                }

            if stage == "busy_check" and not on_vacation:
                if run["status"] in ("USER_PROMISED", "RESCUE_QUEUED"):
                    return {"action": "skip", "reason": run["status"]}
                cur.execute("UPDATE daily_runs SET status='BUSY_ASKED', updated_at=NOW() WHERE id=%s", (run["id"],))
                return {
                    "action": "busy_check",
                    "chat_id": u["telegram_chat_id"],
                    "title": daily["title"],
                    "run_id": int(run["id"]),
                    "busy_label": busy_label,
                }

            if stage == "auto_rescue":
                if run["status"] in ("USER_PROMISED", "RESCUE_QUEUED"):
                    return {"action": "skip", "reason": run["status"]}
                if on_vacation or u["auto_fallback_consent"]:
                    if on_vacation:
                        reason = "Travel/Vacation mode active"
                        notice = f"Travel mode active — StreekBat is solving today's POTD ({daily['title']}) now..."
                    else:
                        reason = f"No response by {expire_label} ({rescue_label} auto-rescue)"
                        notice = f"No response — StreekBat auto-rescue triggered for {daily['title']}..."
                    return {
                        "action": "trigger_rescue",
                        "reason": reason,
                        "jitter": True,
                        "force": False,
                        "trigger_notice": notice,
                    }

            if stage == "verify_retry":
                if run["status"] == "RESCUE_QUEUED":
                    return {"action": "skip", "reason": "RESCUE_QUEUED"}
                if on_vacation or u["auto_fallback_consent"]:
                    if run["status"] == "USER_PROMISED":
                        reason = f"{verify_label} safety net triggered (promised problem still unsolved)"
                        notice = f"{verify_label} safety net triggered — {daily['title']} abhi unsolved hai, StreekBat solve kar raha hai..."
                    else:
                        reason = f"{verify_label} silent verification found POTD still unsolved (emergency retry)"
                        notice = f"{verify_label} retry triggered — {daily['title']} abhi unsolved hai, StreekBat phir se try kar raha hai..."
                    return {
                        "action": "trigger_rescue",
                        "reason": reason,
                        "jitter": False,
                        "force": False,
                        "trigger_notice": notice,
                    }

            if stage == "final_audit":
                if on_vacation or u["auto_fallback_consent"]:
                    return {
                        "action": "escalate_admin",
                        "username": u["leetcode_username"],
                        "email": u["email"],
                        "title": daily["title"],
                        "slug": daily["slug"],
                        "run_date": rdate.isoformat(),
                        "last_status": run.get("status"),
                        "last_verdict": run.get("verdict"),
                    }

            return {"action": "skip", "reason": "no_match"}

    decision = await ctx.step.run("evaluate-user-stage", _evaluate)
    act = decision["action"]

    if act == "already_solved_notify":
        if decision.get("chat_id"):
            await ctx.step.run(
                "send-already-solved",
                lambda: send_telegram(
                    decision["chat_id"],
                    f"Good work! Aaj ka LeetCode Daily ({decision['title']}) solved hai — aapki streak safe hai.",
                    silent=True,
                ),
            )
    elif act == "session_expired":
        if decision.get("should_notify") and decision.get("chat_id"):
            msg = (
                f"Urgent (11:55 PM): Aapka LeetCode session expired hai aur aaj ka POTD ({decision['title']}) abhi unsolved hai. "
                f"5:30 AM IST se pehle manually solve kar lijiye ya extension se session refresh kijiye. "
                f"(Jab tak refresh nahi karenge, aage alerts paused rahenge.)"
                if stage == "final_audit"
                else "Alert: Aapka LeetCode session expire ho gaya hai. Chrome extension se refresh kar lijiye warna streak rescue nahi ho payega."
            )
            await ctx.step.run(
                "notify-expired-stage",
                lambda: send_telegram(decision["chat_id"], msg),
            )
    elif act == "remind":
        await ctx.step.run(
            "send-remind",
            lambda: send_telegram(
                decision["chat_id"],
                f"Evening Reminder (Slot: {decision['slot_label']}): Aaj ka LeetCode Daily ({decision['title']}) abhi pending hai. Streak bachane ke liye solve kar lijiye!",
            ),
        )
    elif act == "busy_check":
        msg_id = await ctx.step.run(
            "send-busy-check",
            lambda: send_telegram(
                decision["chat_id"],
                f"{decision['busy_label']} Check: {decision['title']} abhi unsolved hai. Are you busy somewhere?",
                buttons=build_busy_check_buttons(decision["run_id"]),
            ),
        )

        # Self-expiring T+50m button window (0 extra crons, 0 extra DB columns)
        wait_seconds = 20 if is_dry_run() else 20 * 60
        await ctx.step.sleep("wait-busy-window", timedelta(seconds=wait_seconds))

        async def _expire_busy_window():
            with get_db() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE daily_runs
                    SET status='NO_RESPONSE', updated_at=NOW()
                    WHERE id=%s AND status='BUSY_ASKED'
                    RETURNING id
                    """,
                    (decision["run_id"],),
                )
                expired = cur.fetchone() is not None
            if expired and msg_id:
                await remove_telegram_buttons(decision["chat_id"], msg_id)
            return {"expired": expired, "message_id": msg_id}

        await ctx.step.run("expire-busy-check", _expire_busy_window)
    elif act == "trigger_rescue":
        await ctx.step.send_event(
            "enqueue-rescue",
            inngest.Event(
                name="streekbat/rescue.requested",
                data={
                    "user_id": user_id,
                    "reason": decision["reason"],
                    "jitter": bool(decision.get("jitter", True)),
                    "force": bool(decision.get("force", False)),
                    "trigger_notice": decision.get("trigger_notice", ""),
                },
            ),
        )
    elif act == "escalate_admin":
        await ctx.step.run(
            "escalate-admin",
            lambda: send_admin_alert(
                (
                    f"[CRITICAL 11:55 PM AUDIT] Streak Still Unsolved on LeetCode!\n"
                    f"User: {decision['username']} ({decision['email']})\n"
                    f"Challenge Date (UTC): {decision['run_date']}\n"
                    f"Problem: {decision['title']}\n"
                    f"Last DB Status: {decision['last_status']} | Verdict: {decision['last_verdict']}\n\n"
                    f"Window stays open until 5:30 AM IST. Step in manually or tap Retry below."
                ),
                buttons=[
                    [
                        {"text": "Retry Bot", "callback_data": f"admin_retry:{user_id}"},
                        {"text": "Mark Manually Solved", "callback_data": f"admin_done:{user_id}"},
                    ]
                ],
            ),
        )

        async def _send_escalation_email():
            ok = await send_admin_escalation_email(
                alert_title="CRITICAL 11:55 PM Audit — Streak Unsolved",
                username=decision["username"],
                user_email=decision["email"],
                problem_title=decision["title"],
                problem_slug=decision.get("slug", ""),
                run_date=decision["run_date"],
                last_status=str(decision.get("last_status") or "-"),
                last_verdict=str(decision.get("last_verdict") or "-"),
                details=(
                    "11:55 PM IST live verification confirmed today's LeetCode POTD is still unsolved "
                    "after both auto-rescue and safety-net retry."
                ),
            )
            if ok:
                increment_metric("emails_sent")
            return {"email_sent": ok}

        await ctx.step.run("escalate-admin-email", _send_escalation_email)

    return decision


# ---------------------------------------------------------------------------
# 3. ISOLATED PER-USER RESCUE WORKER
#    Safe pipeline: Generate -> Run Code (max 2) -> Cooldown -> Submit (max 2)
# ---------------------------------------------------------------------------
@inngest_client.create_function(
    fn_id="rescue-user",
    trigger=inngest.TriggerEvent(event="streekbat/rescue.requested"),
    retries=2,
    concurrency=[
        inngest.Concurrency(limit=3),
        inngest.Concurrency(limit=1, key="event.data.user_id"),
    ],
    on_failure=notify_admin_failure,
)
async def rescue_user(ctx: inngest.Context) -> dict:
    user_id = int(ctx.event.data["user_id"])
    reason = str(ctx.event.data.get("reason") or "Auto-rescue")
    use_jitter = bool(ctx.event.data.get("jitter", False))
    force = bool(ctx.event.data.get("force", False))
    trigger_notice = str(ctx.event.data.get("trigger_notice") or "")

    if use_jitter:
        delay = random.randint(3, 8) if is_dry_run() else random.randint(45, 180)
        await ctx.step.sleep("human-jitter", timedelta(seconds=delay))

    # Step A: Load user & fetch today's active UTC daily problem
    def _fetch():
        increment_metric("job_runs")
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE id=%s", (user_id,))
            u = cur.fetchone()
            if not u:
                return {"skip": True, "reason": "user_not_found"}

            lc_sess = decrypt_text(u["enc_session"])
            csrf = decrypt_text(u["enc_csrf"])
            daily = fetch_daily_problem(lc_sess, csrf)
            if daily.get("is_signed_in"):
                maybe_update_refreshed_cookies(
                    conn, u["id"], daily.get("refreshed_session"), daily.get("refreshed_csrf")
                )

            rdate = challenge_date(daily)
            run = ensure_daily_run(conn, u["id"], rdate, daily["slug"], daily["title"])

            solved_live = daily["user_status"] == "Finish"
            if not solved_live:
                pub = verify_daily_solved_public(u["leetcode_username"], daily["slug"], rdate.isoformat())
                if pub.get("ok") and pub.get("solved"):
                    solved_live = True

            if solved_live:
                if run["status"] != "RESCUED":
                    cur.execute(
                        "UPDATE daily_runs SET status='ALREADY_SOLVED', updated_at=NOW() WHERE id=%s",
                        (run["id"],),
                    )
                return {"skip": True, "reason": "ALREADY_SOLVED"}

            if not daily.get("is_signed_in"):
                prev_stage = int(u.get("expiry_alert_stage") or 0)
                cur.execute(
                    """
                    UPDATE users
                    SET session_valid=FALSE,
                        expiry_alert_stage=GREATEST(COALESCE(expiry_alert_stage, 0), 1),
                        updated_at=NOW()
                    WHERE id=%s
                    """,
                    (u["id"],),
                )
                return {
                    "skip": True,
                    "reason": "SESSION_EXPIRED",
                    "should_notify": prev_stage < 1,
                    "chat_id": u["telegram_chat_id"],
                }

            if not force and run["status"] == "USER_DECLINED":
                return {"skip": True, "reason": "USER_DECLINED"}

            req_lang = normalize_lang(u.get("preferred_lang") or "python3")
            if req_lang in daily["snippets"]:
                lang = req_lang
                starter = daily["snippets"][req_lang]
            else:
                lang = "python3"
                starter = daily["snippets"].get("python3", "")
            return {
                "skip": False,
                "user_id": u["id"],
                "run_date": rdate.isoformat(),
                "username": u["leetcode_username"],
                "email": u["email"],
                "chat_id": u["telegram_chat_id"],
                "lang": lang,
                "style_notes": u.get("style_notes") or "short variable names; zero comments",
                "slug": daily["slug"],
                "title": daily["title"],
                "question_id": daily["question_id"],
                "question_frontend_id": str(daily.get("question_frontend_id") or daily["question_id"]),
                "content": daily["content"],
                "example_testcases": daily.get("example_testcases") or "",
                "starter": starter,
            }

    ctx_data = await ctx.step.run("fetch-problem", _fetch)
    if ctx_data.get("skip"):
        if ctx_data["reason"] == "SESSION_EXPIRED" and ctx_data.get("should_notify", True) and ctx_data.get("chat_id"):
            await ctx.step.run(
                "notify-session-expired",
                lambda: send_telegram(
                    ctx_data["chat_id"],
                    "Alert: Aapka LeetCode session expire ho gaya hai, isliye auto-rescue nahi chal saka. Chrome extension se refresh kar lijiye.",
                ),
            )
        return {"status": ctx_data["reason"]}

    # Sent AFTER jitter & live verification so users never get a false "triggered" alarm
    if trigger_notice and ctx_data.get("chat_id"):
        await ctx.step.run(
            "notify-rescue-started",
            lambda: send_telegram(ctx_data["chat_id"], trigger_notice),
        )

    def _run_sample(candidate_code: str) -> dict:
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("SELECT enc_session, enc_csrf FROM users WHERE id=%s", (user_id,))
            u = cur.fetchone()
            out = run_code_and_poll(
                decrypt_text(u["enc_session"]),
                decrypt_text(u["enc_csrf"]),
                ctx_data["slug"],
                ctx_data["question_id"],
                ctx_data["lang"],
                candidate_code,
                ctx_data["example_testcases"],
            )
            maybe_update_refreshed_cookies(conn, user_id, out.get("refreshed_session"), out.get("refreshed_csrf"))
            if out.get("auth_expired"):
                cur.execute(
                    "UPDATE users SET session_valid=FALSE, expiry_alert_stage=GREATEST(COALESCE(expiry_alert_stage, 0), 1), updated_at=NOW() WHERE id=%s",
                    (user_id,),
                )
            return out

    def _submit_code(candidate_code: str) -> dict:
        if is_dry_run():
            return {"ok": True, "verdict": "DRY_RUN_ACCEPTED", "runtime": "0 ms", "memory": "0 MB"}
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("SELECT enc_session, enc_csrf FROM users WHERE id=%s", (user_id,))
            u = cur.fetchone()
            out = submit_and_poll(
                decrypt_text(u["enc_session"]),
                decrypt_text(u["enc_csrf"]),
                ctx_data["slug"],
                ctx_data["question_id"],
                ctx_data["lang"],
                candidate_code,
            )
            maybe_update_refreshed_cookies(conn, user_id, out.get("refreshed_session"), out.get("refreshed_csrf"))
            if out.get("auth_expired"):
                cur.execute(
                    "UPDATE users SET session_valid=FALSE, expiry_alert_stage=GREATEST(COALESCE(expiry_alert_stage, 0), 1), updated_at=NOW() WHERE id=%s",
                    (user_id,),
                )
            return out

    # Step B: Cache-first verified POTD -> public repo on miss -> per-user LLM fallback
    def _load_cached_and_tweak():
        _, cached_sol = get_cached_potd_solution(ctx_data["run_date"], ctx_data["lang"])
        if not cached_sol or not cached_sol.get("base_code"):
            return {"hit": False}
        tweaked = tweak_solution(
            cached_sol["base_code"],
            ctx_data["lang"],
            str(ctx_data["user_id"]),
            ctx_data["run_date"],
        )
        return {"hit": True, "code": tweaked}

    cached_res = await ctx.step.run("load-cached-potd", _load_cached_and_tweak)
    used_cache = bool(cached_res.get("hit"))
    skip_sample_check = used_cache
    raw_base_code = ""
    promote_source = "canary_writeback"
    repaired_after_submit = False

    if used_cache:
        code = cached_res["code"]
    else:
        def _try_public_on_miss():
            if normalize_lang(ctx_data["lang"]) not in FACTORY_LANGS:
                return {"hit": False}
            pub_potd = {
                "question_frontend_id": ctx_data.get("question_frontend_id") or "",
                "problem_title": ctx_data["title"],
                "problem_slug": ctx_data["slug"],
                "snippets": {normalize_lang(ctx_data["lang"]): ctx_data["starter"]},
            }
            pub = try_fetch_public_solution(pub_potd, ctx_data["lang"])
            if pub.get("hit") and pub.get("source") in ("doocs", "walkccc"):
                tweaked = tweak_solution(
                    pub["code"],
                    ctx_data["lang"],
                    str(ctx_data["user_id"]),
                    ctx_data["run_date"],
                )
                return {"hit": True, "code": tweaked, "raw_code": pub["code"], "source": pub["source"]}
            return {"hit": False}

        pub_res = await ctx.step.run("fetch-public-on-miss", _try_public_on_miss)
        if pub_res.get("hit"):
            code = pub_res["code"]
            raw_base_code = pub_res["raw_code"]
            promote_source = pub_res["source"]
            skip_sample_check = True
        else:
            def _solve_initial():
                increment_metric("llm_calls")
                return generate_styled_solution(
                    title=ctx_data["title"],
                    problem_html=ctx_data["content"],
                    starter_code=ctx_data["starter"],
                    lang=ctx_data["lang"],
                    style_notes=ctx_data["style_notes"],
                )

            code = await ctx.step.run("generate-solution", _solve_initial)

    res = None
    ran_sample = False

    # Step C: Pre-submit Run Code check + max 1 sample repair (skipped when using verified cache/public repo)
    if not skip_sample_check and not is_dry_run() and ctx_data.get("example_testcases"):
        ran_sample = True
        run1 = await ctx.step.run("run-code-1", lambda: _run_sample(code))
        if run1.get("auth_expired"):
            res = {"ok": False, "verdict": "SESSION_EXPIRED", "error": "Session expired during Run Code"}
        elif run1.get("ok") and not run1.get("passed"):
            fb1 = _format_lc_feedback(run1)
            verdict1 = run1.get("verdict") or "Sample Failed"

            def _repair_run():
                increment_metric("llm_calls")
                return repair_solution(
                    title=ctx_data["title"],
                    problem_html=ctx_data["content"],
                    starter_code=ctx_data["starter"],
                    lang=ctx_data["lang"],
                    style_notes=ctx_data["style_notes"],
                    previous_code=code,
                    verdict=verdict1,
                    feedback=fb1,
                )

            code = await ctx.step.run("repair-after-run-1", _repair_run)
            await ctx.step.sleep("cooldown-run-2", timedelta(seconds=random.randint(25, 40)))
            run2 = await ctx.step.run("run-code-2", lambda: _run_sample(code))

            # Hard guard: never call /submit/ if code still does not compile
            if run2.get("auth_expired"):
                res = {"ok": False, "verdict": "SESSION_EXPIRED", "error": "Session expired during Run Code"}
            elif run2.get("ok") and not run2.get("passed") and (
                run2.get("compile_error") or "Compile Error" in str(run2.get("verdict", ""))
            ):
                res = {
                    "ok": False,
                    "verdict": run2.get("verdict") or "Compile Error",
                    "error": _format_lc_feedback(run2)[:300],
                }

    # Step D: Submit Attempt #1 (after human-like cooldown if Run Code was called)
    if res is None:
        if ran_sample:
            await ctx.step.sleep("pre-submit-cooldown", timedelta(seconds=random.randint(15, 25)))
        res = await ctx.step.run("submit-and-poll-1", lambda: _submit_code(code))

        # Step D2: If judge rejected (TLE / WA / RE / CE), run 1 targeted repair + 1 final submit
        fixable_verdicts = {
            "Wrong Answer",
            "Time Limit Exceeded",
            "Runtime Error",
            "Compile Error",
            "Memory Limit Exceeded",
        }
        if (
            not is_dry_run()
            and res.get("ok")
            and res.get("verdict") in fixable_verdicts
            and not res.get("auth_expired")
            and not res.get("rate_limited")
        ):
            fb_sub = _format_lc_feedback(res)
            verdict_sub = res.get("verdict") or "Failed"

            def _repair_submit():
                increment_metric("llm_calls")
                return repair_solution(
                    title=ctx_data["title"],
                    problem_html=ctx_data["content"],
                    starter_code=ctx_data["starter"],
                    lang=ctx_data["lang"],
                    style_notes=ctx_data["style_notes"],
                    previous_code=code,
                    verdict=verdict_sub,
                    feedback=fb_sub,
                )

            code = await ctx.step.run("repair-after-submit-1", _repair_submit)
            repaired_after_submit = True
            raw_base_code = ""
            promote_source = "canary_writeback"
            await ctx.step.sleep("cooldown-submit-2", timedelta(seconds=random.randint(35, 55)))
            res = await ctx.step.run("submit-and-poll-2", lambda: _submit_code(code))

    # Step E: Persist result using exact UTC run_date captured in _fetch()
    def _save():
        rdate = date.fromisoformat(ctx_data["run_date"])
        ok = bool(res.get("ok") and res.get("verdict") in ("Accepted", "DRY_RUN_ACCEPTED"))
        status = "RESCUED" if ok else "FAILED"
        verdict = res.get("verdict") or res.get("error") or "UNKNOWN_ERROR"
        with get_db() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE daily_runs
                SET status=%s, reason=%s, submitted_code=%s, submitted_lang=%s, verdict=%s, runtime=%s, memory=%s, updated_at=NOW()
                WHERE user_id=%s AND run_date=%s
                """,
                (status, reason, code, ctx_data["lang"], verdict, res.get("runtime"), res.get("memory"), user_id, rdate),
            )
        return {"status": status, "verdict": verdict}

    saved = await ctx.step.run("save-result", _save)

    # Step E2 (Tier 4 Canary Write-Back): Promote proven hidden-testcase Accepted solution for remaining users
    if (
        not is_dry_run()
        and saved["status"] == "RESCUED"
        and saved["verdict"] == "Accepted"
        and (not used_cache or repaired_after_submit)
        and normalize_lang(ctx_data["lang"]) in FACTORY_LANGS
    ):
        code_to_promote = raw_base_code or code

        def _promote():
            try:
                return promote_accepted_solution(
                    run_date=ctx_data["run_date"],
                    lang=ctx_data["lang"],
                    code=code_to_promote,
                    problem_title=ctx_data["title"],
                    problem_html=ctx_data["content"],
                    source=promote_source,
                )
            except Exception as err:
                return {"promoted": False, "error": str(err)}

        await ctx.step.run("canary-promote-solution", _promote)

    # Step F: Notify user — and alert Admin immediately on FAILED verdict
    async def _notify():
        chat_id = ctx_data.get("chat_id")
        if saved["status"] == "RESCUED":
            if chat_id:
                await send_telegram(
                    chat_id,
                    f"Streak saved! {ctx_data['title']} ({saved['verdict']}). Kal subah 8 baje full code review email aa jayega.",
                )
        else:
            increment_metric("rescue_failures")
            if chat_id:
                await send_telegram(
                    chat_id,
                    f"Auto-rescue fail ho gaya ({saved['verdict']}). Admin ko alert bhej diya gaya hai; aap bhi manually check kar sakte hain.",
                )
            await send_admin_alert(
                (
                    f"[ADMIN ALERT] Rescue FAILED (Manual Action Needed)\n"
                    f"User: {ctx_data['username']} ({ctx_data['email']})\n"
                    f"Problem: {ctx_data['title']}\n"
                    f"Verdict: {saved['verdict']}\n\n"
                    f"Other users are unaffected. Tap below to retry or mark done after manual solve."
                ),
                buttons=[
                    [
                        {"text": "Retry Bot", "callback_data": f"admin_retry:{user_id}"},
                        {"text": "Mark Manually Solved", "callback_data": f"admin_done:{user_id}"},
                    ]
                ],
            )

    await ctx.step.run("notify-outcome", _notify)
    return {"status": saved["status"], "verdict": saved["verdict"]}


# ---------------------------------------------------------------------------
# 4. MORNING AUDIT EMAIL (8:00 AM IST) — Fan-out per user
# ---------------------------------------------------------------------------
@inngest_client.create_function(
    fn_id="morning-email-dispatch",
    trigger=inngest.TriggerCron(cron="TZ=Asia/Kolkata 0 8 * * *"),
    retries=2,
)
async def morning_email_dispatch(ctx: inngest.Context) -> dict:
    def _load_runs():
        increment_metric("job_runs")
        yesterday = today_utc() - timedelta(days=1)
        ist_day = today_ist()
        with get_db() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM daily_runs
                WHERE emailed_at IS NOT NULL
                  AND (emailed_at AT TIME ZONE 'Asia/Kolkata')::date = %s
                """,
                (ist_day,),
            )
            cnt_row = cur.fetchone()
            sent_today = int(cnt_row["cnt"] if isinstance(cnt_row, dict) else cnt_row[0]) if cnt_row else 0

            oldest_backlog = yesterday - timedelta(days=7)
            cur.execute(
                """
                SELECT dr.id AS run_id, dr.user_id
                FROM daily_runs dr
                WHERE dr.run_date BETWEEN %s AND %s
                  AND dr.status = 'RESCUED'
                  AND dr.emailed_at IS NULL
                ORDER BY dr.run_date ASC, dr.id ASC
                """,
                (oldest_backlog, yesterday),
            )
            rows = [dict(r) for r in cur.fetchall()]
            return {"sent_today": sent_today, "rows": rows}

    data = await ctx.step.run("load-unsent-runs", _load_runs)
    rows = data["rows"]
    remaining = max(0, MAX_DAILY_EMAILS - data["sent_today"])
    to_send = rows[:remaining]
    deferred = len(rows) - len(to_send)

    if to_send:
        events = [
            inngest.Event(name="streekbat/email.user", data={"run_id": r["run_id"], "user_id": r["user_id"]})
            for r in to_send
        ]
        await _fan_out_staggered(ctx, "fan-out-emails", events, window_minutes=STAGGER_SLOT_MINUTES)

    if deferred > 0:
        await ctx.step.run(
            "alert-email-cap",
            lambda: send_admin_alert(
                f"[StreekBat] Daily email buffer cap reached ({MAX_DAILY_EMAILS}/day). "
                f"Dispatched {len(to_send)}, deferred {deferred} audit emails."
            ),
        )

    return {"dispatched": len(to_send), "deferred": deferred, "daily_cap": MAX_DAILY_EMAILS}


@inngest_client.create_function(
    fn_id="morning-email-user",
    trigger=inngest.TriggerEvent(event="streekbat/email.user"),
    retries=3,
    concurrency=[inngest.Concurrency(limit=5)],
    on_failure=notify_admin_failure,
)
async def morning_email_user(ctx: inngest.Context) -> dict:
    run_id = int(ctx.event.data["run_id"])

    def _load():
        increment_metric("job_runs")
        with get_db() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT dr.*, u.email, u.leetcode_username, u.preferred_lang
                FROM daily_runs dr
                JOIN users u ON u.id = dr.user_id
                WHERE dr.id = %s AND dr.emailed_at IS NULL
                """,
                (run_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        data = json.loads(json.dumps(dict(row), default=str))
        effective_lang = data.get("submitted_lang") or data.get("preferred_lang") or "python3"
        _, cached_sol = get_cached_potd_solution(data["run_date"], effective_lang)
        data["review_summary"] = (cached_sol or {}).get("review_summary") or ""
        return data

    row = await ctx.step.run("load-run", _load)
    if not row:
        return {"status": "already_sent_or_missing"}

    async def _send():
        ok = await send_audit_email(
            to_email=row["email"],
            username=row["leetcode_username"],
            problem_title=row["problem_title"] or row["problem_slug"],
            problem_slug=row["problem_slug"],
            reason=row["reason"] or "Auto-rescue triggered",
            verdict=row["verdict"] or "Accepted",
            runtime=row["runtime"] or "-",
            memory=row["memory"] or "-",
            submitted_code=row["submitted_code"] or "",
            review_summary=row.get("review_summary") or "",
        )
        if not ok:
            raise RuntimeError(f"Email delivery failed for {row['email']}")
        increment_metric("emails_sent")
        with get_db() as conn, conn.cursor() as cur:
            cur.execute("UPDATE daily_runs SET emailed_at=NOW() WHERE id=%s", (run_id,))
        return True

    await ctx.step.run("send-email", _send)
    return {"status": "sent", "email": row["email"]}


# ---------------------------------------------------------------------------
# 5. 40% CAPACITY EARLY-WARNING MONITOR (9:00 AM IST Daily)
# ---------------------------------------------------------------------------
@inngest_client.create_function(
    fn_id="capacity-guardrail-monitor",
    trigger=inngest.TriggerCron(cron="TZ=Asia/Kolkata 0 9 * * *"),
    retries=2,
)
async def capacity_guardrail_monitor(ctx: inngest.Context) -> dict:
    def _collect():
        increment_metric("job_runs")
        return get_capacity_snapshot()

    snapshot = await ctx.step.run("collect-capacity", _collect)

    send_always = os.getenv("CAPACITY_DAILY_DIGEST", "false").lower() == "true"
    if snapshot["alerts"] or send_always:
        lines = [f"[StreekBat Capacity Guardrail — {snapshot['date']}]"]
        for name, info in snapshot["metrics"].items():
            lines.append(f"- {name}: {info['used']} / {info['limit']} ({info['pct']}%) [{info['level']}]")
        if snapshot["alerts"]:
            lines.append("\nAction: Free-tier ceiling >= 40% reached. Plan upgrade before growth spikes.")
        await ctx.step.run("send-capacity-alert", lambda: send_admin_alert("\n".join(lines)))

    return snapshot


@inngest_client.create_function(
    fn_id="potd-factory-daily",
    trigger=inngest.TriggerCron(cron="TZ=Asia/Kolkata 45 5 * * *"),
    retries=2,
    on_failure=notify_admin_failure,
)
async def potd_factory_daily(ctx: inngest.Context) -> dict:
    def _fetch_potd():
        increment_metric("job_runs")
        return fetch_and_cache_potd()

    potd = await ctx.step.run("fetch-and-cache-potd", _fetch_potd)
    results = {}
    ran_live_check = False

    snippets = potd.get("snippets") or {}
    if isinstance(snippets, str):
        snippets = json.loads(snippets)

    for lang in FACTORY_LANGS:
        norm_lang = normalize_lang(lang)
        cached = await ctx.step.run(
            f"check-cached-{norm_lang}",
            lambda l=norm_lang: get_verified_solution(potd["run_date"], l),
        )
        if cached:
            results[norm_lang] = {
                "verified": True,
                "cached": True,
                "verdict": cached.get("verdict"),
                "source": cached.get("source"),
            }
            continue

        # Tier 1 (doocs -> walkccc) & Tier 2 (LeetCode Community), zero user auth required
        pub = await ctx.step.run(
            f"fetch-public-{norm_lang}",
            lambda l=norm_lang: try_fetch_public_solution(potd, l),
        )
        if pub.get("hit") and pub.get("source") in ("doocs", "walkccc"):
            results[norm_lang] = await ctx.step.run(
                f"save-{norm_lang}",
                lambda l=norm_lang, c=pub["code"], src=pub["source"]: save_factory_solution(
                    potd, l, c, True, "Accepted (Public)", source=src
                ),
            )
            continue

        # Tier 2 (LeetCode Community) sanity check or Tier 3 (LLM + 5-user rotating session pool)
        starter = snippets.get(norm_lang) or ""
        source = "llm_factory"
        if pub.get("hit") and pub.get("code"):
            code = pub["code"]
            source = pub.get("source") or "leetcode_community"
        else:
            cand = await ctx.step.run(
                f"generate-{norm_lang}",
                lambda l=norm_lang: generate_initial_candidate(potd, l),
            )
            if not cand.get("ok"):
                results[norm_lang] = {"verified": False, "verdict": cand.get("error")}
                continue
            code = cand["code"]
            starter = cand["starter_code"]

        if ran_live_check:
            await ctx.step.sleep(f"inter-lang-cooldown-{norm_lang}", timedelta(seconds=15))

        verified = False
        verdict = "Unverified"

        for attempt in range(1, 4):
            ran_live_check = True
            v = await ctx.step.run(
                f"verify-{norm_lang}-{attempt}",
                lambda l=norm_lang, c=code: verify_candidate_once(potd, l, c),
            )
            verdict = v.get("verdict") or "Sample Failed"
            if v.get("passed"):
                verified = True
                break
            if source == "leetcode_community" and v.get("pool_exhausted"):
                verified = True
                verdict = "Accepted (Community)"
                break
            if v.get("pool_exhausted") or v.get("rate_limited") or v.get("auth_expired") or attempt >= 3:
                break

            fb = v.get("feedback") or ""
            source = "llm_factory"
            code = await ctx.step.run(
                f"repair-{norm_lang}-{attempt}",
                lambda l=norm_lang, s=starter, prev=code, vd=verdict, feedback=fb: repair_candidate_once(
                    potd, l, s, prev, vd, feedback
                ),
            )
            await ctx.step.sleep(
                f"cooldown-{norm_lang}-{attempt}",
                timedelta(seconds=random.randint(20, 35)),
            )

        results[norm_lang] = await ctx.step.run(
            f"save-{norm_lang}",
            lambda l=norm_lang, c=code, ok=verified, vd=verdict, src=source: save_factory_solution(
                potd, l, c, ok, vd, source=src
            ),
        )

    return {"run_date": potd["run_date"], "slug": potd["problem_slug"], "results": results}


ALL_FUNCTIONS = [
    potd_factory_daily,
    health_check_dispatch,
    health_check_user,
    cron_evening_dispatcher,
    cron_stage_final_audit,
    process_stage_user,
    rescue_user,
    morning_email_dispatch,
    morning_email_user,
    capacity_guardrail_monitor,
]
