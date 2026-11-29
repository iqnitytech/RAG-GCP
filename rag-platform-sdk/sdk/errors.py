"""Exception hierarchy and handlers that never leak internals to clients."""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from sdk.logging.context import get_request_id

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base class for expected, client-presentable errors.

    ``str(exc)`` carries internal detail and is only logged; clients receive
    ``public_message``.
    """

    status_code: int = 500
    public_message: str = "Internal server error"

    def __init__(self, message: str | None = None, *, public_message: str | None = None):
        super().__init__(message or public_message or self.public_message)
        if public_message:
            self.public_message = public_message


class BadRequestError(AppError):
    status_code = 400
    public_message = "Bad request"


class NotFoundError(AppError):
    status_code = 404
    public_message = "Resource not found"


class ServiceUnavailableError(AppError):
    status_code = 503
    public_message = "Service is temporarily unavailable"


def _error_body(request: Request, detail: str, *, error_code: str = "") -> dict:
    request_id = getattr(request.state, "request_id", None) or get_request_id()
    body = {"detail": detail, "request_id": request_id}
    if error_code:
        body["error_code"] = error_code
    return body


def register_exception_handlers(app: FastAPI) -> None:
    """Install handlers for ``AppError`` and unexpected exceptions."""

    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError):
        err_code = getattr(exc, "error_code", "") or ""
        logger.error("%s on %s %s: %s", type(exc).__name__, request.method, request.url.path, exc)
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(request, exc.public_message, error_code=err_code),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content=_error_body(request, "Internal server error"),
        )

