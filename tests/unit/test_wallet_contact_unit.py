"""Wallet passes carry the issuer's contact (App Store guideline 1.5: "ensure that Wallet passes
include valid contact information from the issuer"). Built from plain objects, no database."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from src.modules.wallet import apple_pass, google_pass
from src.modules.wallet.wallet_config import AppleCredentials

_start = datetime(2027, 1, 9, 20, 0, tzinfo=timezone.utc)
_event = SimpleNamespace(
    id=uuid.uuid4(), title="Open studio", venue_name="Gallery 3", address="1 Main St, Dallas, TX",
    starts_at=_start, ends_at=_start + timedelta(hours=3), timezone="America/Chicago",
    age_limit="all", latitude=None, longitude=None,
)
_ticket = SimpleNamespace(id=uuid.uuid4(), number="S3-0001")


def test_the_apple_pass_back_gives_the_support_email(monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    creds = AppleCredentials(pass_type_id="pass.co.studio-3.ticket", team_id="5XVXDNBNKN",
                             certificate=None, private_key=None, wwdr=None)
    data = apple_pass.pass_json(creds, event=_event, ticket=_ticket, type_name="General",
                                code="code", position=1, count=1, holder_name="Jordan Lee",
                                voided=False)
    back = {f["key"]: f for f in data["eventTicket"]["backFields"]}
    assert back["contact"]["label"] == "Questions about this ticket"
    assert "support@studio-3.co" in back["contact"]["value"]
    assert data["organizationName"] == "Studio 3"


def test_the_google_pass_gives_the_support_email_too():
    data = google_pass.ticket_object("issuer", event=_event, ticket=_ticket, type_name="General",
                                     code="code", position=1, count=1, holder_name=None)
    modules = {m["id"]: m for m in data["textModulesData"]}
    assert "support@studio-3.co" in modules["contact"]["body"]
