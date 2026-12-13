"""Message constants for API responses."""

INTERNAL_SERVER_ERROR = "Something went wrong."
UNAUTHORIZED = "Unauthorized."
FORBIDDEN = "Forbidden."

# Shown to people as is: "code", never "OTP" (BACKEND_CHANGES B48, testing fix #23).
OTP_SENT = "Code sent."
OTP_VERIFICATION_FAILED = "Invalid or expired code."
CODE_VERIFIED = "Code verified."
CODE_SERVICE_UNAVAILABLE = "Sign-in codes are unavailable for a moment. Please try again shortly."
EMAIL_REQUIRED = "Email is required."
USERNAME_REQUIRED = "Username is required."
NAME_REQUIRED = "Name is required."
PASSWORD_REQUIRED = "Password is required."
LOGIN_IDENTIFIER_REQUIRED = "Username or email is required."
INVALID_CREDENTIALS = "Invalid username, email, or password."
USER_ALREADY_EXISTS = "User with this email already exists."
USERNAME_TAKEN = "Username is already taken."
LOGIN_SUCCESS = "Login successful."
LOGOUT_SUCCESS = "Logout successful."
LOGOUT_ALL_SUCCESS = "Logged out of all other devices."
REFRESH_SUCCESS = "Token refreshed."
PASSWORD_RESET_EMAIL_SENT = "If an account exists with this email, you will receive a password reset link."
PASSWORD_RESET_SUCCESS = "Password has been reset successfully."
INVALID_RESET_TOKEN = "Invalid or expired reset token."
ONBOARDING_REQUIRED = "Please complete onboarding before performing this action."
EMAIL_NOT_VERIFIED = "Please verify your email before performing this action."

# Delivered (Convelio webhook and a hand-entered delivery). The damage line is Convelio's
# insurance rule of 2 Dec: damage reported within 48 hours, with photos.
ORDER_DELIVERED_TITLE = "Your artwork has arrived"
ORDER_DELIVERED_BODY = (
    "Confirm you received it in good condition to release payment to the artist. "
    "Check your artwork and the packaging. If anything is damaged, report it within 48 hours "
    "with photos."
)

# Report an issue (disputes, 064).
DISPUTE_KIND_INVALID = 'kind must be "damaged", "not_arrived" or "other".'
DISPUTE_PHOTOS_INVALID = "photoUrls must be a list of photo links."
DISPUTE_PHOTOS_TOO_MANY = "Add up to 10 photos."
DISPUTE_PHOTOS_REQUIRED = (
    "Add photos of the damage and of the packaging, inside and out, so we can claim on the "
    "insurance."
)
