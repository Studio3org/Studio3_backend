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
# The email wordmarks are 313 x 72, drawn at 3x: the ink 22 px tall (like the ink of Home's
# 27 px wordmark) plus a 1 px edge all round.
_LOGO_WIDTH, _LOGO_HEIGHT = 104, 24
_HEAD_CLOSE = re.compile(r"</head\s*>", re.IGNORECASE)
_BODY_TAG = re.compile(r"<body\b[^>]*>", re.IGNORECASE)

# Light or dark mail app, the same email: every app shows the ink wordmark with its thin ivory
# edge (plain ink on light, still readable on dark: Gmail can't swap images); apps that follow
# dark mode (Apple Mail and iOS Mail by the media query, Outlook.com by [data-ogsc]) swap in the
# ivory one.
_LOGO_STYLE = (
    "<style>"
    "@media (prefers-color-scheme: dark){"
    ".s3-logo-light{display:none!important}"
    ".s3-logo-dark{display:block!important;max-height:none!important;overflow:visible!important}}"
    "[data-ogsc] .s3-logo-light{display:none!important}"
    "[data-ogsc] .s3-logo-dark{display:block!important;max-height:none!important;overflow:visible!important}"
    "</style>"
)


def email_wordmark_url(dark: bool = False) -> str:
    base = (os.getenv("BACKEND_URL") or "").strip().rstrip("/")
    if not base.startswith("https://"):
        base = _PUBLIC_API
    return f"{base}/api/brand/assets/email_wordmark{'_dark' if dark else ''}.png"


def with_brand_header(html: str) -> str:
    """Puts the app's "studio 3" wordmark (an image of it, as on Home's top bar) at the top of
    an email, so no email spells the name in the client's font, and it reads on a light or a
    dark mail app. Once only."""
    if "email_wordmark" in html:
        return html
    size = (f'width="{_LOGO_WIDTH}" height="{_LOGO_HEIGHT}" alt="studio 3"')
    box = f"border:0;outline:none;margin:0 0 24px;width:{_LOGO_WIDTH}px;height:{_LOGO_HEIGHT}px;"
    header = (
        f'<img class="s3-logo-light" src="{email_wordmark_url()}" {size} style="display:block;{box}">'
        # Hidden unless the app is in dark mode; Outlook on Windows never shows it.
        f'<!--[if !mso]><!--><img class="s3-logo-dark" src="{email_wordmark_url(dark=True)}" {size} '
        f'style="display:none;max-height:0;overflow:hidden;mso-hide:all;{box}"><!--<![endif]-->'
    )
    head = _HEAD_CLOSE.search(html)
    if head is not None:
        html = html[: head.start()] + _LOGO_STYLE + html[head.start():]
    else:
        header = _LOGO_STYLE + header
    body = _BODY_TAG.search(html)
    if body is None:
        return header + html
    return html[: body.end()] + header + html[body.end():]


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
