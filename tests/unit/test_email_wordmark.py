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
    out = email_service.with_brand_header("<p>Code</p>")
    assert out.index("<style>") < out.index("<img ") < out.index("<p>Code</p>")


def test_it_reads_on_light_and_dark_mail_apps(monkeypatch):
    monkeypatch.setenv("BACKEND_URL", "https://api.example.test")
    html = "<html><head><title>T</title></head><body><p>1</p></body></html>"
    out = email_service.with_brand_header(html)
    # The swap rules go in the head; every app shows the edged ink logo first.
    assert out.index("prefers-color-scheme: dark") < out.index("</head>")
    assert "[data-ogsc] .s3-logo-light{display:none!important}" in out
    light = out.index('class="s3-logo-light" src="https://api.example.test/api/brand/assets/email_wordmark.png"')
    dark = out.index('class="s3-logo-dark" src="https://api.example.test/api/brand/assets/email_wordmark_dark.png"')
    assert out.index("<body>") < light < dark < out.index("<p>1</p>")
    # The ivory one stays hidden (and out of Outlook on Windows) unless the app is dark.
    assert "display:none;max-height:0;overflow:hidden;mso-hide:all;" in out[dark:]
    assert out.count("<style>") == 1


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
    for name in ("email_wordmark.png", "email_wordmark_dark.png"):
        ok = client.get(f"/api/brand/assets/{name}")
        assert ok.status_code == 200 and ok.mimetype == "image/png", name
        ok.close()
    assert client.get("/api/brand/assets/../brand_routes.py").status_code == 404


def test_both_email_wordmarks_match_their_display_size_and_are_clear():
    for name in brand_routes.IMAGE_FILES:
        with Image.open(brand_routes.ASSETS / name) as im:
            # Drawn at 3x the size the email shows it, on clear (no white box on a dark app).
            assert abs(im.width / 3 - email_service._LOGO_WIDTH) < 1, name
            assert im.height == email_service._LOGO_HEIGHT * 3, name
            assert im.mode == "RGBA" and im.getpixel((0, 0))[3] == 0, name
