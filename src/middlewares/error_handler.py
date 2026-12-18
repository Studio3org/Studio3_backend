"""Global exception handler: AppError -> status_code + message; HTTPException -> its own status code; else 500 + generic message."""
from werkzeug.exceptions import HTTPException

from src.shared.utils.app_error import AppError
from src.shared.utils.api_response import error_response, internal_error_response
from src.shared.utils.logger import get_logger

logger = get_logger(__name__)


def register_error_handler(app):
    @app.errorhandler(AppError)
    def handle_app_error(e: AppError):
        # The reason a request was refused, next to the request line, so "it didn't work"
        # can be answered from the logs. Our own messages only; never the request body.
        # 401s are routine (expired tokens) and stay quiet.
        if e.status_code != 401:
            from flask import request

            logger.info("Refused %s %s -> %s: %s", request.method, request.path, e.status_code, e.message)
        return error_response(e.message, e.status_code, getattr(e, "data", None))

    @app.errorhandler(HTTPException)
    def handle_http_exception(e: HTTPException):
        return error_response(e.description or e.name, e.code)

    @app.errorhandler(Exception)
    def handle_unhandled(e: Exception):
        logger.exception("Unhandled exception: %s", e)
        return internal_error_response()
