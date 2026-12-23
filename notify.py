import logging
import os
import httpx
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


def _tg_url(method: str) -> str:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    return f"https://api.telegram.org/bot{token}/{method}"


def get_admin_chat_id() -> int:
    raw = os.getenv("ADMIN_TELEGRAM_CHAT_ID", os.getenv("TEST_TELEGRAM_CHAT_ID", "")).strip()
    return int(raw) if raw.lstrip("-").isdigit() else 0


def build_busy_check_buttons(run_id: int | str) -> list:
    """3-button inline keyboard for the 10:30 PM check."""
    return [
        [
            {"text": "Yes, solve kar do", "callback_data": f"busy_yes:{run_id}"},
            {"text": "No, main kar lunga", "callback_data": f"busy_snooze:{run_id}"},
        ],
        [
            {"text": "Skip today (no bot)", "callback_data": f"busy_skip:{run_id}"},
        ],
    ]


async def send_telegram(
    chat_id: int,
    text: str,
    buttons: list | None = None,
    silent: bool = False,
) -> int | None:
    """Send a Telegram message and return its message_id (or None on failure)."""
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or not chat_id:
        return None
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "disable_notification": silent,
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(_tg_url("sendMessage"), json=payload)
            data = resp.json()
            if resp.is_success and data.get("ok"):
                return data.get("result", {}).get("message_id")
            logger.warning("sendMessage failed (%s): %s", resp.status_code, data)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("sendMessage error: %s", exc)
    return None


async def remove_telegram_buttons(chat_id: int, message_id: int | None) -> bool:
    """Strip inline buttons from an existing message (safe if already removed)."""
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or not chat_id or not message_id:
        return False
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "reply_markup": {"inline_keyboard": []},
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(_tg_url("editMessageReplyMarkup"), json=payload)
            data = resp.json()
            if resp.is_success and data.get("ok"):
                return True
            desc = str(data.get("description", "")).lower()
            if "message is not modified" in desc or "message to edit not found" in desc:
                return True
            logger.warning("editMessageReplyMarkup failed (%s): %s", resp.status_code, data)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("editMessageReplyMarkup error: %s", exc)
    return False


async def edit_telegram_message(
    chat_id: int,
    message_id: int | None,
    text: str,
    remove_buttons: bool = True,
) -> bool:
    """Update message text and clear buttons in a single API call."""
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or not chat_id or not message_id:
        return False
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
    }
    if remove_buttons:
        payload["reply_markup"] = {"inline_keyboard": []}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(_tg_url("editMessageText"), json=payload)
            data = resp.json()
            if resp.is_success and data.get("ok"):
                return True
            desc = str(data.get("description", "")).lower()
            if "message is not modified" in desc:
                return True
            logger.warning("editMessageText failed (%s): %s", resp.status_code, data)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("editMessageText error: %s", exc)
    return False


async def answer_callback(
    callback_query_id: str,
    text: str | None = None,
    show_alert: bool = False,
) -> bool:
    """Dismiss Telegram's button spinner and optionally show a brief toast."""
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or not callback_query_id:
        return False
    payload: dict = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
        payload["show_alert"] = show_alert
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(_tg_url("answerCallbackQuery"), json=payload)
            data = resp.json()
            return bool(resp.is_success and data.get("ok"))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("answerCallbackQuery error: %s", exc)
    return False


async def send_admin_alert(
    text: str,
    buttons: list | None = None,
    silent: bool = False,
) -> int | None:
    admin_id = get_admin_chat_id()
    if admin_id:
        return await send_telegram(admin_id, text, buttons=buttons, silent=silent)
    return None
def verify_and_welcome_telegram(chat_id: int, text: str) -> dict:
    """Sync reachability probe + confirmation message used by /connect.
    Flags unreachable=True only on definitive Telegram 400/403 errors (never started bot / blocked / bad ID).
    """
    if not chat_id:
        return {"ok": False, "unreachable": True, "error": "Valid Telegram Chat ID is required."}
    if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
        return {"ok": True, "unreachable": False, "skipped": True}

    payload = {"chat_id": int(chat_id), "text": text}
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.post(_tg_url("sendMessage"), json=payload)
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if resp.is_success and data.get("ok"):
                return {
                    "ok": True,
                    "unreachable": False,
                    "message_id": (data.get("result") or {}).get("message_id"),
                }
            desc = str(data.get("description") or f"HTTP {resp.status_code}")
            unreachable = resp.status_code in (400, 403)
            logger.warning("verify_and_welcome_telegram failed (%s): %s", resp.status_code, desc)
            return {
                "ok": False,
                "unreachable": unreachable,
                "status_code": resp.status_code,
                "error": desc,
            }
    except httpx.HTTPError as exc:
        logger.warning("verify_and_welcome_telegram network error: %s", exc)
        return {"ok": False, "unreachable": False, "error": str(exc)}
