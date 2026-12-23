from datetime import datetime, timezone
import os

import inngest
import inngest.fast_api
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from crypto import encrypt_text
from db import get_capacity_snapshot, get_db, today_ist
from leetcode_client import check_session_health
from notify import (
    answer_callback,
    get_admin_chat_id,
    remove_telegram_buttons,
    send_telegram,
    verify_and_welcome_telegram,
)
from workflows import ALL_FUNCTIONS, inngest_client, is_dry_run

load_dotenv()

app = FastAPI(title="StreekBat API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

VALID_EVENING_SLOTS = ("20:00", "20:30", "21:00", "21:30", "22:00")
DEFAULT_EVENING_SLOT = "22:00"


def today_utc():
    return datetime.now(timezone.utc).date()


def _normalize_evening_slot(slot: str | None) -> str:
    val = (slot or "").strip()
    return val if val in VALID_EVENING_SLOTS else DEFAULT_EVENING_SLOT


def _format_ist_time(slot: str, offset_minutes: int = 0) -> str:
    norm = _normalize_evening_slot(slot)
    hh, mm = map(int, norm.split(":"))
    total = (hh * 60 + mm + offset_minutes) % (24 * 60)
    h24, m = divmod(total, 60)
    suffix = "AM" if h24 < 12 else "PM"
    h12 = h24 % 12 or 12
    return f"{h12}:{m:02d} {suffix} IST"


def verify_secret(x_cron_secret: str | None):
    secret = os.getenv("CRON_SECRET", "").strip()
    if secret and x_cron_secret != secret:
        raise HTTPException(status_code=401, detail="Invalid secret")


class ConnectPayload(BaseModel):
    email: str
    telegram_chat_id: int
    leetcode_session: str
    csrf_token: str
    preferred_lang: str = "python3"
    evening_slot: str = DEFAULT_EVENING_SLOT
    auto_fallback_consent: bool = True


SHARD_ID = os.getenv("SHARD_ID", "shard-1").strip()
MAX_USERS_PER_SHARD = int(os.getenv("MAX_USERS_PER_SHARD", "100"))


def _count_users(cur) -> int:
    cur.execute("SELECT COUNT(*) AS cnt FROM users")
    row = cur.fetchone()
    if not row:
        return 0
    return int(row["cnt"] if isinstance(row, dict) else row[0])


@app.get("/health")
def health_ping():
    return {
        "status": "ok",
        "shard_id": SHARD_ID,
        "dry_run": is_dry_run(),
        "ist_date": str(today_ist()),
        "utc_date": str(today_utc()),
    }


@app.get("/capacity")
def public_capacity():
    with get_db() as conn, conn.cursor() as cur:
        used = _count_users(cur)
    return {
        "shard_id": SHARD_ID,
        "active_users": used,
        "max_users": MAX_USERS_PER_SHARD,
        "available_slots": max(0, MAX_USERS_PER_SHARD - used),
        "accepting_new": used < MAX_USERS_PER_SHARD,
    }


@app.post("/connect")
def connect_user(data: ConnectPayload):
    email = data.email.strip().lower()
    if not email:
        return {"connected": False, "detail": "Valid email is required."}

    evening_slot = _normalize_evening_slot(data.evening_slot)

    health = check_session_health(data.leetcode_session, data.csrf_token)
    if not health.get("ok") or not health.get("is_signed_in"):
        return {"connected": False, "detail": health}

    lc_username = (health.get("username") or "").strip()
    if not lc_username:
        return {"connected": False, "detail": "Could not verify LeetCode username from session."}

    enc_sess = encrypt_text(data.leetcode_session)
    enc_csrf = encrypt_text(data.csrf_token)

    # Phase 1: Validate uniqueness & shard capacity before external Telegram probe
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT email FROM users WHERE telegram_chat_id = %s LIMIT 1", (data.telegram_chat_id,))
        tg_owner = cur.fetchone()
        if tg_owner:
            owner_email = tg_owner["email"] if isinstance(tg_owner, dict) else tg_owner[0]
            if (owner_email or "").strip().lower() != email:
                return {
                    "connected": False,
                    "detail": "This Telegram Chat ID is already linked to another email.",
                }

        cur.execute(
            "SELECT email FROM users WHERE LOWER(leetcode_username) = LOWER(%s) LIMIT 1",
            (lc_username,),
        )
        lc_owner = cur.fetchone()
        if lc_owner:
            owner_email = lc_owner["email"] if isinstance(lc_owner, dict) else lc_owner[0]
            if (owner_email or "").strip().lower() != email:
                return {
                    "connected": False,
                    "detail": f"LeetCode account '{lc_username}' is already linked to another email.",
                }

        cur.execute("SELECT 1 FROM users WHERE email = %s LIMIT 1", (email,))
        is_existing = cur.fetchone() is not None
        if not is_existing:
            used = _count_users(cur)
            if used >= MAX_USERS_PER_SHARD:
                return {
                    "connected": False,
                    "shard_full": True,
                    "shard_id": SHARD_ID,
                    "detail": f"Shard {SHARD_ID} is full ({used}/{MAX_USERS_PER_SHARD}).",
                }

    # Phase 2: Verify bot can actually message this Telegram Chat ID (blocks 400/403 before saving)
    slot_display = _format_ist_time(evening_slot)
    welcome_msg = (
        f"Session synced! StreekBat is active for LeetCode '{lc_username}' (Evening slot: {slot_display})."
        if is_existing
        else f"Connected! StreekBat is now protecting LeetCode '{lc_username}' (Evening slot: {slot_display}). Type /status anytime."
    )
    tg_check = verify_and_welcome_telegram(data.telegram_chat_id, welcome_msg)
    if tg_check.get("unreachable"):
        return {
            "connected": False,
            "telegram_unreachable": True,
            "detail": (
                "Cannot reach your Telegram Chat ID. Open the StreekBat bot on Telegram, "
                "tap Start (/start), copy the Chat ID it sends you, and try again."
            ),
        }

    # Phase 3: Persist user (DB unique indexes guard concurrent races)
    try:
        with get_db() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (
                    email, leetcode_username, telegram_chat_id,
                    enc_session, enc_csrf, preferred_lang, evening_slot,
                    auto_fallback_consent, session_valid, expiry_alert_stage, session_synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE, 0, NOW())
                ON CONFLICT (email) DO UPDATE SET
                    leetcode_username = EXCLUDED.leetcode_username,
                    telegram_chat_id = EXCLUDED.telegram_chat_id,
                    enc_session = EXCLUDED.enc_session,
                    enc_csrf = EXCLUDED.enc_csrf,
                    preferred_lang = EXCLUDED.preferred_lang,
                    evening_slot = EXCLUDED.evening_slot,
                    auto_fallback_consent = EXCLUDED.auto_fallback_consent,
                    session_valid = TRUE,
                    expiry_alert_stage = 0,
                    session_synced_at = NOW(),
                    updated_at = NOW();
                """,
                (
                    email,
                    lc_username,
                    data.telegram_chat_id,
                    enc_sess,
                    enc_csrf,
                    data.preferred_lang,
                    evening_slot,
                    data.auto_fallback_consent,
                ),
            )
    except Exception as exc:
        err_low = str(exc).lower()
        if "idx_users_leetcode_username_lower" in err_low:
            return {
                "connected": False,
                "detail": f"LeetCode account '{lc_username}' is already linked to another email.",
            }
        if "telegram_chat_id" in err_low:
            return {
                "connected": False,
                "detail": "This Telegram Chat ID is already linked to another email.",
            }
        raise

    out = {
        "connected": True,
        "username": lc_username,
        "shard_id": SHARD_ID,
        "evening_slot": evening_slot,
    }
    if not tg_check.get("ok"):
        out["telegram_warning"] = tg_check.get("error")
    return out


@app.post("/telegram/webhook")
async def telegram_webhook(req: Request):
    update = await req.json()

    # Handle direct bot commands (/start, /id, /status, /help)
    msg_update = update.get("message")
    if msg_update and msg_update.get("text"):
        chat_id = (msg_update.get("chat") or {}).get("id")
        raw_text = (msg_update.get("text") or "").strip()
        cmd = raw_text.split()[0].split("@")[0].lower() if raw_text.startswith("/") else ""

        if chat_id and cmd in ("/start", "/id"):
            with get_db() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT leetcode_username, evening_slot, session_valid FROM users WHERE telegram_chat_id=%s LIMIT 1",
                    (chat_id,),
                )
                linked = cur.fetchone()
            if linked:
                state = "Active" if linked.get("session_valid") else "Expired (please refresh in Chrome extension)"
                slot_str = _format_ist_time(linked.get("evening_slot"))
                reply = (
                    f"Welcome back to StreekBat!\n\n"
                    f"Your Telegram Chat ID: {chat_id}\n"
                    f"Linked LeetCode: {linked.get('leetcode_username')}\n"
                    f"Evening Slot: {slot_str}\n"
                    f"Session: {state}\n\n"
                    f"Use /status anytime to check today's POTD status."
                )
            else:
                reply = (
                    f"Welcome to StreekBat!\n\n"
                    f"Your Telegram Chat ID: {chat_id}\n\n"
                    f"Next step: Copy this number and paste it into the StreekBat Chrome extension to connect your LeetCode account."
                )
            await send_telegram(chat_id, reply)
            return {"ok": True, "command": cmd}

        if chat_id and cmd == "/status":
            rdate = today_utc()
            with get_db() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT u.leetcode_username, u.evening_slot, u.preferred_lang, u.session_valid,
                           dr.problem_title, dr.status, dr.verdict
                    FROM users u
                    LEFT JOIN daily_runs dr
                      ON dr.user_id = u.id AND dr.run_date = %s
                    WHERE u.telegram_chat_id = %s
                    LIMIT 1
                    """,
                    (rdate, chat_id),
                )
                row = cur.fetchone()
            if not row:
                await send_telegram(
                    chat_id,
                    f"No StreekBat account linked yet.\nYour Telegram Chat ID is {chat_id} — paste it in the StreekBat Chrome extension to connect.",
                )
            else:
                sess_str = "Active" if row.get("session_valid") else "Expired (refresh via Chrome extension)"
                slot_str = _format_ist_time(row.get("evening_slot"))
                run_status = row.get("status") or "Not checked yet"
                prob = row.get("problem_title") or "Today's POTD"
                reply = (
                    f"StreekBat Status ({rdate} UTC)\n"
                    f"LeetCode: {row.get('leetcode_username')} ({row.get('preferred_lang') or 'python3'})\n"
                    f"Session: {sess_str}\n"
                    f"Evening Slot: {slot_str}\n"
                    f"Today ({prob}): {run_status}"
                )
                if row.get("verdict"):
                    reply += f" ({row['verdict']})"
                await send_telegram(chat_id, reply)
            return {"ok": True, "command": "/status"}

        if chat_id and cmd == "/help":
            await send_telegram(
                chat_id,
                f"StreekBat Bot Commands:\n"
                f"/start or /id — Get your Telegram Chat ID ({chat_id})\n"
                f"/status — Check your LeetCode session & today's POTD status",
            )
            return {"ok": True, "command": "/help"}

        return {"ok": True}

    cb = update.get("callback_query")
    if not cb:
        return {"ok": True}

    cb_id = cb.get("id", "")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    raw_data = cb.get("data", "")

    if not chat_id or ":" not in raw_data:
        await answer_callback(cb_id)
        return {"ok": True}

    action, ref = raw_data.split(":", 1)
    rdate = today_utc()

    # 1. Admin-only manual override buttons
    if action in ("admin_retry", "admin_done"):
        if chat_id != get_admin_chat_id():
            await answer_callback(cb_id, text="Unauthorized", show_alert=True)
            return {"ok": False, "error": "unauthorized"}

        if not ref.isdigit():
            await answer_callback(cb_id, text="Invalid target")
            return {"ok": False, "error": "invalid_ref"}

        target_uid = int(ref)
        await remove_telegram_buttons(chat_id, message_id)

        if action == "admin_retry":
            await answer_callback(cb_id, text="Retry queued")
            await inngest_client.send(
                inngest.Event(
                    name="streekbat/rescue.requested",
                    data={
                        "user_id": target_uid,
                        "reason": "Admin manual retry",
                        "jitter": False,
                        "force": True,
                    },
                )
            )
            await send_telegram(chat_id, f"Retry queued for user_id={target_uid}.")
        else:
            await answer_callback(cb_id, text="Marked solved")
            with get_db() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE daily_runs
                    SET status='ALREADY_SOLVED',
                        reason='Solved manually by admin',
                        verdict='Manual',
                        updated_at=NOW()
                    WHERE user_id=%s AND run_date=%s
                    """,
                    (target_uid, rdate),
                )
                updated = cur.rowcount
            if updated:
                await send_telegram(
                    chat_id,
                    f"Marked user_id={target_uid} as manually solved for UTC {rdate}.",
                )
            else:
                await send_telegram(
                    chat_id,
                    f"No daily_runs row found for user_id={target_uid} on UTC {rdate}.",
                )
        return {"ok": True, "action": action}

    # 2. Test buttons
    if ref == "test":
        await remove_telegram_buttons(chat_id, message_id)
        await answer_callback(cb_id, text="Test click received")
        await send_telegram(chat_id, f"Test mode: {action} click hua!")
        return {"ok": True, "action": action, "test": True}

    # 3. User lookup
    with get_db() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, evening_slot FROM users WHERE telegram_chat_id=%s", (chat_id,))
        user = cur.fetchone()

    if not user:
        await remove_telegram_buttons(chat_id, message_id)
        await answer_callback(cb_id, text="Account not linked")
        await send_telegram(chat_id, "Account nahi mila. Please pehle StreekBat par connect kijiye.")
        return {"ok": False}

    user_id = int(user["id"])
    user_slot = _normalize_evening_slot(user.get("evening_slot"))
    busy_time = _format_ist_time(user_slot, 30)
    rescue_time = _format_ist_time(user_slot, 60)
    verify_time = _format_ist_time(user_slot, 90)

    # Map button actions -> target DB status
    action_to_status = {
        "busy_yes": "RESCUE_QUEUED",
        "grant_yes": "RESCUE_QUEUED",
        "busy_snooze": "USER_PROMISED",
        "busy_skip": "USER_DECLINED",
        "busy_no": "USER_DECLINED",
        "grant_no": "USER_DECLINED",
    }
    target_status = action_to_status.get(action)
    if not target_status:
        await answer_callback(cb_id)
        return {"ok": True, "ignored": action}

    # 4. Single universal rule: buttons ONLY work while status == 'BUSY_ASKED' for today's UTC run.
    # Atomic UPDATE prevents double-taps and T+50m cleanup races across all users.
    with get_db() as conn, conn.cursor() as cur:
        if ref.isdigit():
            cur.execute(
                """
                UPDATE daily_runs
                SET status=%s, updated_at=NOW()
                WHERE id=%s AND user_id=%s AND run_date=%s AND status='BUSY_ASKED'
                RETURNING id
                """,
                (target_status, int(ref), user_id, rdate),
            )
        else:
            cur.execute(
                """
                UPDATE daily_runs
                SET status=%s, updated_at=NOW()
                WHERE user_id=%s AND run_date=%s AND status='BUSY_ASKED'
                RETURNING id
                """,
                (target_status, user_id, rdate),
            )
        locked_row = cur.fetchone()

    # Always remove buttons from the tapped message
    await remove_telegram_buttons(chat_id, message_id)

    if not locked_row:
        await answer_callback(cb_id, text="This check is already closed.")
        return {"ok": True, "stale": True, "action": action}

    run_id = int(locked_row["id"])

    # 5. Execute the locked user choice
    if target_status == "RESCUE_QUEUED":
        try:
            await inngest_client.send(
                inngest.Event(
                    name="streekbat/rescue.requested",
                    data={
                        "user_id": user_id,
                        "reason": f"User confirmed busy at {busy_time}",
                        "jitter": False,
                        "force": True,
                    },
                )
            )
        except Exception:
            with get_db() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE daily_runs SET status='FAILED', updated_at=NOW() WHERE id=%s",
                    (run_id,),
                )
            await answer_callback(cb_id, text=f"Queue failed, will retry at {rescue_time}")
            raise

        await answer_callback(cb_id, text="StreekBat triggered!")
        await send_telegram(chat_id, "Thik hai, StreekBat abhi aapka POTD solve kar raha hai...")

    elif target_status == "USER_PROMISED":
        await answer_callback(cb_id, text=f"Snoozed to {verify_time}")
        await send_telegram(
            chat_id,
            f"Cool, {rescue_time} skip kar diya. Aaram se solve kijiye — agar {verify_time} tak unsolved raha toh StreekBat safety net sambhal lega.",
        )

    elif target_status == "USER_DECLINED":
        await answer_callback(cb_id, text="Paused for today")
        await send_telegram(
            chat_id,
            "Done! Aaj ke POTD ke liye StreekBat paused hai — koi submission ya alert nahi aayega. Kal automatically resume ho jayega.",
        )

    return {"ok": True, "action": action, "status": target_status}


@app.get("/admin/capacity")
def admin_capacity(x_cron_secret: str | None = Header(default=None)):
    verify_secret(x_cron_secret)
    return get_capacity_snapshot()


@app.post("/admin/retry-rescue/{user_id}")
async def admin_retry_rescue(user_id: int, x_cron_secret: str | None = Header(default=None)):
    verify_secret(x_cron_secret)
    await inngest_client.send(
        inngest.Event(
            name="streekbat/rescue.requested",
            data={
                "user_id": user_id,
                "reason": "Admin API manual retry",
                "jitter": False,
                "force": True,
            },
        )
    )
    return {"queued": True, "user_id": user_id}


# Mounts /api/inngest automatically for Inngest Cloud & Dev Server
inngest.fast_api.serve(app, inngest_client, ALL_FUNCTIONS)
