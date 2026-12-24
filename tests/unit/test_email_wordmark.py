"""The app's "studio 3" wordmark at the top of every email (drawn by the app repo's
tool/brand/make_brand_pngs.py)."""
from flask import Flask
from PIL import Image

from src.modules.brand import brand_routes
from src.shared.notification import email_service


def test_every_email_starts_with_the_wordmark_once(monkeypatch):
    monkeypatch.setenv("BACKEND_URL", "https://api.example.test/")
    html = "<!DOCTYPE html><html><body style='padding:20px;'><h2>Hi</h2></body></html>"
    out = email_service.with_brand_header(html)
    assert out.index("<body style='padding:20px;'>") < out.index("email_wordmark.png") < out.index("<h2>")
    assert 'src="https://api.example.test/api/brand/assets/email_wordmark.png"' in out
    assert 'alt="studio 3"' in out
    assert email_service.with_brand_header(out) == out


def test_an_email_without_a_body_tag_still_gets_it_first():
    assert email_service.with_brand_header("<p>Code</p>").startswith("<img ")


def test_a_local_run_points_the_logo_at_the_public_api(monkeypatch):
    monkeypatch.setenv("BACKEND_URL", "http://localhost:5000")
    assert email_service.email_wordmark_url() == "https://api.studio-3.co/api/brand/assets/email_wordmark.png"


def test_send_account_email_adds_the_header(monkeypatch):
    sent = {}

    class _Ses:
        def send_email(self, **kwargs):
            sent.update(kwargs)

    monkeypatch.setattr(email_service, "SES_FROM_EMAIL", "noreply@example.test")
    monkeypatch.setattr(email_service, "_get_ses_client", lambda: _Ses())
    assert email_service.send_account_email("a@example.test", "Code", "<body><p>1</p></body>")
    assert "email_wordmark.png" in sent["Message"]["Body"]["Html"]["Data"]


def test_the_brand_route_serves_only_its_images():
    app = Flask(__name__)
    app.register_blueprint(brand_routes.brand_bp, url_prefix="/api/brand")
    client = app.test_client()
    ok = client.get("/api/brand/assets/email_wordmark.png")
    assert ok.status_code == 200 and ok.mimetype == "image/png"
    ok.close()
    assert client.get("/api/brand/assets/../brand_routes.py").status_code == 404


def test_the_email_wordmark_matches_its_display_size():
    with Image.open(brand_routes.ASSETS / brand_routes.EMAIL_WORDMARK) as im:
        # Drawn at 3x the size the email shows it.
        assert abs(im.width / 3 - email_service._LOGO_WIDTH) < 1
        assert im.height == email_service._LOGO_HEIGHT * 3
