"""/api/brand: logo images that email clients fetch by URL (no login, cached a day).

The files are drawn by the app repo's tool/brand/make_brand_pngs.py from the app's own "studio 3"
wordmark (Outfit Bold, as on Home's top bar), so an email looks like the app.
"""
from pathlib import Path

from flask import Blueprint, abort, send_from_directory

brand_bp = Blueprint("brand", __name__)

ASSETS = Path(__file__).resolve().parent / "assets"
EMAIL_WORDMARK = "email_wordmark.png"            # ink with an ivory edge: light and dark
EMAIL_WORDMARK_DARK = "email_wordmark_dark.png"  # ivory: mail apps in dark mode
IMAGE_FILES = (EMAIL_WORDMARK, EMAIL_WORDMARK_DARK)


@brand_bp.get("/assets/<path:name>")
def asset(name):
    if name not in IMAGE_FILES:
        abort(404)
    return send_from_directory(ASSETS, name, mimetype="image/png", max_age=86400)
