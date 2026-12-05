"""What the sign-in code screens show people says "code", never "OTP" (BACKEND_CHANGES B48,
testing fix #23). The app shows these messages as they come.

Runs without a database: `pytest tests/unit/test_auth_messages_b48.py --noconftest`.
"""
import inspect
import re

from src.modules.auth import auth_controller
from src.shared.utils import messages


def test_the_code_messages_are_plain_words():
    assert messages.OTP_VERIFICATION_FAILED == "Invalid or expired code."
    assert messages.OTP_SENT == "Code sent."


def test_no_auth_error_says_otp():
    source = inspect.getsource(auth_controller)
    shown = re.findall(r'AppError\(\s*"([^"]*)"', source)
    assert shown, "found the controller's messages"
    assert not [m for m in shown if re.search(r"\bOTP\b", m)]
    for name in dir(messages):
        value = getattr(messages, name)
        if isinstance(value, str) and not name.startswith("_"):
            assert not re.search(r"\bOTP\b", value), name
