"""Send email via AWS SES (from env)."""
import os
import re

from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

SES_FROM_EMAIL = os.getenv("SES_FROM_EMAIL", "")


def _get_ses_client():
    import boto3

    return boto3.client(
        "ses",
        region_name=os.getenv("AWS_REGION", "us-east-1"),
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
    )


def _recipient_hidden(to: str) -> bool:
    """A deactivated account, or one waiting to be deleted, gets no emails but its account
    ones (send_account_email). Never raises: an unreachable database must not stop email."""
    try:
        from sqlalchemy import select

        from src.shared.config.database import SessionLocal
        from src.shared.models.user import User

        db = SessionLocal()
        try:
            return db.execute(
                select(User.id).where(User.email == (to or "").strip().lower(), User.hidden_at.is_not(None))
            ).first() is not None
        finally:
            db.close()
    except Exception as e:  # pragma: no cover - logged, not fatal
        logger.warning("Could not check whether %s is hidden: %s", to, e)
        return False


def send_email(to: str, subject: str, html: str) -> bool:
    """Send email with given HTML body via SES. Returns True on success.

    Skipped for a hidden account (deactivated, or waiting to be deleted)."""
    if _recipient_hidden(to):
        logger.info("Not emailing %s: the account is hidden", to)
        return False
    return send_account_email(to, subject, html)


# The production API, for the logo when BACKEND_URL isn't an https address (local runs): an
# email is read on a phone, which can't reach localhost.
_PUBLIC_API = "https://api.studio-3.co"
# The email wordmark is 307 x 66, drawn at 3x: shown 22 px tall, like the ink of Home's
# 27 px wordmark.
_LOGO_WIDTH, _LOGO_HEIGHT = 102, 22
_BODY_TAG = re.compile(r"<body\b[^>]*>", re.IGNORECASE)


def email_wordmark_url() -> str:
    base = (os.getenv("BACKEND_URL") or "").strip().rstrip("/")
    if not base.startswith("https://"):
        base = _PUBLIC_API
    return f"{base}/api/brand/assets/email_wordmark.png"


def with_brand_header(html: str) -> str:
    """Puts the app's "studio 3" wordmark (an image of it, as on Home's top bar) at the top of
    an email, so no email spells the name in the client's font. Once only."""
    if "email_wordmark.png" in html:
        return html
    header = (
        f'<img src="{email_wordmark_url()}" width="{_LOGO_WIDTH}" height="{_LOGO_HEIGHT}" '
        'alt="studio 3" style="display:block;border:0;outline:none;margin:0 0 24px;'
        f'width:{_LOGO_WIDTH}px;height:{_LOGO_HEIGHT}px;">'
    )
    match = _BODY_TAG.search(html)
    if match is None:
        return header + html
    return html[: match.end()] + header + html[match.end():]


def send_account_email(to: str, subject: str, html: str) -> bool:
    """Email about the account itself (codes, password reset, deactivation and deletion):
    sent even while the account is hidden, so nobody is locked out of coming back.

    Every email goes out through here, and each gets the wordmark header."""
    html = with_brand_header(html)
    if not SES_FROM_EMAIL:
        logger.warning("SES_FROM_EMAIL not configured; skipping email to %s", to)
        return False
    try:
        client = _get_ses_client()
        client.send_email(
            Source=SES_FROM_EMAIL,
            Destination={"ToAddresses": [to]},
            Message={
                "Subject": {"Data": subject},
                "Body": {"Html": {"Data": html}},
            },
        )
        return True
    except Exception as e:
        logger.exception("Failed to send email to %s: %s", to, e)
        return False
