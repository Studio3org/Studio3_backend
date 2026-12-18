"""Success and error response helpers - same shape as reference."""

from flask import jsonify
from typing import Any

from src.shared.utils.messages import INTERNAL_SERVER_ERROR


def success_response(
    message: str,
    data: Any = None,
    status_code: int = 200,
    *,
    image_sizes: bool = True,
):
    """Return JSON: { success: true, message, data?, imageSizes? }.

    imageSizes (BACKEND_CHANGES B40): the 480 and 1080 wide versions of the photos in `data`
    that have them, by the original's URL. Left out when there are none.

    `image_sizes=False` skips that, for a response naming a photo that doesn't exist yet: the
    upload presign hands out the URL before the file is uploaded, and looking it up there
    queued the small versions too early, so they failed and waited 10 minutes to retry."""
    body = {"success": True, "message": message}
    if data is not None:
        body["data"] = data
        if image_sizes and 200 <= status_code < 300:
            from src.shared.storage.image_sizes import sizes_for_response

            sizes = sizes_for_response(data)
            if sizes:
                body["imageSizes"] = sizes
    return jsonify(body), status_code


def error_response(
    message: str,
    status_code: int = 500,
    data: dict | None = None,
):
    """Return JSON: { success: false, message } (+ data when the app needs more to act on)."""
    body = {"success": False, "message": message}
    if data is not None:
        body["data"] = data
    return jsonify(body), status_code


def internal_error_response():
    """Generic 500 response."""
    return error_response(INTERNAL_SERVER_ERROR, 500)


def apply_cookie_ops(resp, cookie_ops):
    """Apply a controller's requested cookie mutation (set/clear the
    refreshToken cookie) to a Flask response — shared by any route wrapper
    that forwards a (data, status, cookie_ops) tuple from a controller."""
    if not cookie_ops:
        return
    if cookie_ops.get("set_refresh_cookie"):
        opts = cookie_ops["set_refresh_cookie"].copy()
        value = opts.pop("value")
        resp.set_cookie("refreshToken", value, **opts)
    if cookie_ops.get("clear_refresh_cookie"):
        flags = cookie_ops["clear_refresh_cookie"]
        if flags is True:
            resp.delete_cookie("refreshToken", path="/")
        else:
            delete_kw = {
                k: flags[k]
                for k in ("path", "samesite", "secure", "domain")
                if k in flags
            }
            resp.delete_cookie("refreshToken", **delete_kw)
