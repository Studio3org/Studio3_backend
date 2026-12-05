"""What the sign-in code screens show people says "code", never "OTP" (BACKEND_CHANGES B48,
testing fix #23). The app shows these messages as they come.

Runs without a database: `pytest tests/unit/test_auth_messages_b48.py --noconftest`.
"""
import inspect
import re

from src.modules.auth import auth_controller, auth_routes
from src.modules.auth.services import otp_service
from src.shared.utils import messages


def test_the_code_messages_are_plain_words():
    assert messages.OTP_VERIFICATION_FAILED == "Invalid or expired code."
    assert messages.OTP_SENT == "Code sent."
    assert messages.CODE_VERIFIED == "Code verified."
    # A Redis outage (503): the app shows this one as is too.
    assert otp_service.OTP_SERVICE_UNAVAILABLE == messages.CODE_SERVICE_UNAVAILABLE
    assert "code" in messages.CODE_SERVICE_UNAVAILABLE


def test_no_literal_message_in_the_auth_routes_or_code_service_says_otp():
    """Messages written in place, not taken from `messages` (the verify route's said
    "OTP verified."). Docstrings and comments may say OTP; strings people see may not."""
    for module in (auth_routes, otp_service):
        source = inspect.getsource(module)
        # One-line double-quoted strings, not part of a triple-quoted docstring.
        literals = re.findall(r'(?<![\w"])"([^"\n]+)"(?!")', source)
        assert not [s for s in literals if re.search(r"\bOTP\b", s)], module.__name__


def test_no_auth_error_says_otp():
    source = inspect.getsource(auth_controller)
    shown = re.findall(r'AppError\(\s*"([^"]*)"', source)
    assert shown, "found the controller's messages"
    assert not [m for m in shown if re.search(r"\bOTP\b", m)]
    for name in dir(messages):
        value = getattr(messages, name)
        if isinstance(value, str) and not name.startswith("_"):
            assert not re.search(r"\bOTP\b", value), name
