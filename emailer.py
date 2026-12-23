import html
import os
import httpx
from dotenv import load_dotenv

load_dotenv()

BREVO_URL = "https://api.brevo.com/v3/smtp/email"
RESEND_URL = "https://api.resend.com/emails"
DEFAULT_ADMIN_EMAIL = "streekbat@gmail.com"


def _parse_sender(raw_from: str) -> tuple[str, str]:
    raw_from = raw_from.strip()
    if "<" in raw_from and ">" in raw_from:
        name, addr = raw_from.split("<", 1)
        return name.strip().strip('"') or "StreekBat", addr.split(">", 1)[0].strip()
    return "StreekBat", raw_from


async def _send_html_email(
    to_email: str,
    to_name: str,
    subject: str,
    body_html: str,
) -> bool:
    recipients = [e.strip() for e in (to_email or "").split(",") if e.strip()]
    if not recipients:
        return False

    provider = os.getenv("EMAIL_PROVIDER", "").strip().lower()
    brevo_key = os.getenv("BREVO_API_KEY", "").strip()
    resend_key = os.getenv("RESEND_API_KEY", "").strip()

    use_brevo = provider == "brevo" or (provider == "" and bool(brevo_key))

    if use_brevo and brevo_key:
        sender_name, sender_email = _parse_sender(
            os.getenv("FROM_EMAIL", f"StreekBat <{DEFAULT_ADMIN_EMAIL}>")
        )
        headers = {
            "api-key": brevo_key,
            "Content-Type": "application/json",
            "accept": "application/json",
        }
        payload = {
            "sender": {"name": sender_name, "email": sender_email},
            "to": [{"email": addr, "name": to_name or addr} for addr in recipients],
            "subject": subject,
            "htmlContent": body_html,
        }
        async with httpx.AsyncClient(timeout=20) as client:
            res = await client.post(BREVO_URL, json=payload, headers=headers)
            return res.status_code in (200, 201, 202)

    if resend_key:
        from_email = os.getenv("FROM_EMAIL", "StreekBat <onboarding@resend.dev>").strip()
        headers = {
            "Authorization": f"Bearer {resend_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "from": from_email,
            "to": recipients,
            "subject": subject,
            "html": body_html,
        }
        async with httpx.AsyncClient(timeout=20) as client:
            res = await client.post(RESEND_URL, json=payload, headers=headers)
            return res.status_code in (200, 201)

    return False


async def send_audit_email(
    to_email: str,
    username: str,
    problem_title: str,
    problem_slug: str,
    reason: str,
    verdict: str,
    runtime: str,
    memory: str,
    submitted_code: str,
    review_summary: str = "",
) -> bool:
    if not to_email:
        return False

    escaped_code = html.escape(submitted_code or "")
    review_html = ""
    if (review_summary or "").strip():
        escaped_review = html.escape(review_summary.strip()).replace("\n", "<br>")
        review_html = (
            '\n      <h3>Quick Study Notes</h3>\n'
            '      <div style="background:#f0f7ff; border-left:4px solid #1a73e8; '
            'padding:12px; border-radius:4px; line-height:1.5; margin-bottom:16px;">'
            f'{escaped_review}</div>'
        )
    problem_url = f"https://leetcode.com/problems/{problem_slug}/"
    subject = f"Streak Saved: {problem_title} ({verdict})"

    body_html = f"""
    <div style="font-family: Arial, sans-serif; max-width: 640px; margin: auto; color: #111;">
      <h2>StreekBat Morning Audit</h2>
      <p>Hi <strong>{html.escape(username or '')}</strong>,</p>
      <p>Yesterday we accessed your LeetCode session to protect your daily streak.</p>
      <ul>
        <li><strong>Problem:</strong> <a href="{problem_url}">{html.escape(problem_title or problem_slug)}</a></li>
        <li><strong>Reason:</strong> {html.escape(reason)}</li>
        <li><strong>Verdict:</strong> {html.escape(verdict or 'N/A')} ({html.escape(runtime or '-')}, {html.escape(memory or '-')})</li>
      </ul>
{review_html}
      <h3>Submitted Code (Please review)</h3>
      <pre style="background:#f5f5f5; padding:12px; border-radius:6px; overflow-x:auto;"><code>{escaped_code}</code></pre>
      <p style="font-size:13px; color:#555;">
        Review this code to lock in the concept. You can pause auto-rescue anytime via Telegram.
      </p>
    </div>
    """

    return await _send_html_email(
        to_email=to_email,
        to_name=username or to_email,
        subject=subject,
        body_html=body_html,
    )


async def send_admin_escalation_email(
    alert_title: str,
    username: str,
    user_email: str = "",
    problem_title: str = "",
    problem_slug: str = "",
    run_date: str = "",
    last_status: str = "",
    last_verdict: str = "",
    details: str = "",
    to_email: str | None = None,
) -> bool:
    recipient = (to_email or os.getenv("ADMIN_EMAIL") or DEFAULT_ADMIN_EMAIL).strip()
    if not recipient:
        return False

    safe_user = html.escape(username or "Unknown")
    safe_email = html.escape(user_email or "-")
    safe_title = html.escape(problem_title or problem_slug or "Unknown Problem")
    safe_date = html.escape(run_date or "-")
    safe_status = html.escape(str(last_status or "-"))
    safe_verdict = html.escape(str(last_verdict or "-"))
    safe_details = html.escape(details or "No additional error details.")

    profile_link = (
        f'<a href="https://leetcode.com/u/{html.escape(username)}/">{safe_user}</a>'
        if username
        else safe_user
    )
    problem_link = (
        f'<a href="https://leetcode.com/problems/{html.escape(problem_slug)}/">{safe_title}</a>'
        if problem_slug
        else safe_title
    )

    subject = f"[StreekBat ALERT] {alert_title} — {username or 'User'} ({run_date or 'Today'})"

    body_html = f"""
    <div style="font-family: Arial, sans-serif; max-width: 640px; margin: auto; color: #111; border: 1px solid #f5c2c7; border-radius: 8px; padding: 20px;">
      <h2 style="color: #b02a37; margin-top: 0;">{html.escape(alert_title)}</h2>
      <p>Automated protection could not verify a completed daily submission. Manual intervention may be required before <strong>5:30 AM IST</strong> (00:00 UTC rollover).</p>
      <ul>
        <li><strong>User:</strong> {profile_link} ({safe_email})</li>
        <li><strong>Challenge Date (UTC):</strong> {safe_date}</li>
        <li><strong>Problem:</strong> {problem_link}</li>
        <li><strong>Last DB Status:</strong> {safe_status}</li>
        <li><strong>Last Verdict:</strong> {safe_verdict}</li>
      </ul>
      <h3>Details / Failure Context</h3>
      <pre style="background:#fff5f5; border: 1px solid #f5c2c7; padding:12px; border-radius:6px; overflow-x:auto; white-space:pre-wrap;"><code>{safe_details}</code></pre>
      <p style="font-size:13px; color:#555;">
        Other users remain isolated and unaffected. Use your Telegram admin buttons to Retry Bot or Mark Manually Solved.
      </p>
    </div>
    """

    return await _send_html_email(
        to_email=recipient,
        to_name="StreekBat Admin",
        subject=subject,
        body_html=body_html,
    )
