"""The app's "studio 3" wordmark on Apple and Google Wallet passes (drawn by the app repo's
tool/brand/make_brand_pngs.py)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from flask import Flask
from PIL import Image

from src.modules.wallet import apple_pass, google_pass


def test_apple_pass_images_are_apples_sizes():
    sizes = {"icon.png": (29, 29), "icon@2x.png": (58, 58), "icon@3x.png": (87, 87),
             "logo.png": (160, 50), "logo@2x.png": (320, 100), "logo@3x.png": (480, 150)}
    assert set(apple_pass.IMAGE_FILES) == set(sizes)
    for name, size in sizes.items():
        with Image.open(apple_pass.ASSETS / name) as im:
            assert im.size == size, name


def test_google_pass_carries_the_round_and_wide_wordmark(monkeypatch):
    monkeypatch.setenv("BACKEND_URL", "https://api.example.test")
    start = datetime(2027, 1, 1, tzinfo=timezone.utc)
    event = SimpleNamespace(id="e1", title="Show", starts_at=start, ends_at=start + timedelta(hours=2),
                            venue_name=None, address=None, cover_media_url=None)
    data = google_pass.event_class("issuer", event)
    assert data["logo"]["sourceUri"]["uri"] == "https://api.example.test/api/wallet/assets/google_logo.png"
    assert data["wideLogo"]["sourceUri"]["uri"] == "https://api.example.test/api/wallet/assets/google_wide_logo.png"
    with Image.open(apple_pass.ASSETS / google_pass.LOGO) as im:
        # Google masks it to a circle and fills transparency with white: square and opaque.
        assert im.size == (660, 660) and im.mode == "RGB"
    with Image.open(apple_pass.ASSETS / google_pass.WIDE_LOGO) as im:
        assert im.size == (1280, 400) and im.mode == "RGB"


def test_passes_issued_before_answer_with_googles_logo():
    from src.modules.wallet.wallet_routes import wallet_bp  # the asset route opens no session

    app = Flask(__name__)
    app.register_blueprint(wallet_bp, url_prefix="/api/wallet")
    client = app.test_client()
    old = client.get("/api/wallet/assets/logo.png")
    assert old.status_code == 200
    assert old.data == (apple_pass.ASSETS / google_pass.LOGO).read_bytes()
    old.close()
    for name in ("google_wide_logo.png", "icon@3x.png"):
        response = client.get(f"/api/wallet/assets/{name}")
        assert response.status_code == 200, name
        response.close()
    assert client.get("/api/wallet/assets/apple_pass.py").status_code == 404
