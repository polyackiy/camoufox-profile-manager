"""One error shape for the whole API.

Every non-2xx response carries the same body:

    {"error": {"code": "...", "message": "...", "details": [...] | null},
     "detail": "..."}

``error`` is the contract; ``detail`` mirrors ``error.message`` for clients
written against FastAPI's default shape and goes away in 1.0. Handlers here
catch both plain ``HTTPException`` (routes, the auth guard, 405s from Starlette)
and request validation, so a validation failure is no longer the one error that
looked different.
"""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from camoufox_pm.core.database import StaleWriteError
from camoufox_pm.core.leases import ProfileLocked

if TYPE_CHECKING:
    from camoufox_pm.core.browser_session import BrowserLaunchBlocked

# Codes are keyed by status so a plain HTTPException still yields a stable,
# machine-readable code without every raise site naming one.
DEFAULT_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "validation_error",
    # Not in the status map above: 409 covers several conflicts, and a client
    # needs to tell "someone else saved this" from "someone else is running it".
    # See STALE_WRITE_CODE.
    500: "internal_error",
    503: "unavailable",
}


STALE_WRITE_CODE = "stale_write"


class ApiError(HTTPException):
    """An ``HTTPException`` that names its error code and structured details."""

    def __init__(
        self,
        status_code: int,
        message: str,
        code: str | None = None,
        details: Sequence[Any] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message)
        self.code = code or DEFAULT_CODES.get(status_code, "error")
        self.details = details


class BrowserCloseError(ApiError):
    """Only fixed process-close recovery text may cross role redaction."""

    def __init__(self, *, all_profiles: bool = False) -> None:
        from camoufox_pm.core.browser_session import (
            BROWSER_EXIT_UNCONFIRMED,
            BROWSER_EXITS_UNCONFIRMED,
        )

        self.public_message = (
            BROWSER_EXITS_UNCONFIRMED if all_profiles else BROWSER_EXIT_UNCONFIRMED
        )
        super().__init__(500, self.public_message, code="browser_exit_unconfirmed")


class BrowserLaunchRefusal(ApiError):
    """Fixed launch-block diagnostics are safe for any authorized profile user."""

    def __init__(self, error: "BrowserLaunchBlocked") -> None:
        from camoufox_pm.core.browser_session import BROWSER_LAUNCH_BLOCK_MESSAGES

        self.public_message = BROWSER_LAUNCH_BLOCK_MESSAGES[error.reason]
        code = (
            "browser_launch_blocked_by_smart_app_control"
            if error.reason == "smart_app_control"
            else "browser_launch_blocked_by_windows_policy"
        )
        super().__init__(500, self.public_message, code=code)


def _payload(code: str, message: str, details: Sequence[Any] | None = None) -> dict[str, Any]:
    return {
        "error": {"code": code, "message": message, "details": jsonable_encoder(details)},
        "detail": message,
    }


def install_error_handlers(app: FastAPI) -> None:
    """Route every error FastAPI can produce through the one shape."""

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = getattr(exc, "code", None) or DEFAULT_CODES.get(exc.status_code, "error")
        details = getattr(exc, "details", None)
        message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        principal = getattr(request.state, "principal", None)
        if exc.status_code >= 500 and principal is not None and principal.role != "administrator":
            message = (
                exc.public_message
                if type(exc) is BrowserCloseError or type(exc) is BrowserLaunchRefusal
                else "Operation failed. Ask an administrator to inspect the server log."
            )
            details = None
        return JSONResponse(
            status_code=exc.status_code,
            content=_payload(code, message, details),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(ProfileLocked)
    async def _profile_locked(request: Request, exc: ProfileLocked) -> JSONResponse:
        principal = getattr(request.state, "principal", None)
        message = str(exc)
        if principal is not None and principal.role != "administrator":
            message = "Profile is in use. Try again after it is closed."
        return JSONResponse(status_code=409, content=_payload("conflict", message))

    @app.exception_handler(StaleWriteError)
    async def _stale_write(request: Request, exc: StaleWriteError) -> JSONResponse:
        """A lost update, refused.

        Rendered in one place because several routes can raise it. They each
        have to let it past their own catch-all first — a route that swallows it
        reports a conflict the design intends as a server fault — so the routes
        in profiles.py re-raise it explicitly and this is the only place that
        decides what it looks like on the wire.

        The body carries no profile: the client reloads it to see both the
        current values and the version its retry has to be built on.
        """
        return JSONResponse(
            status_code=409,
            content=_payload(STALE_WRITE_CODE, str(exc)),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = exc.errors()
        sensitive_cookie_path = (
            request.url.path.startswith(("/api/profiles/", "/api/v1/profiles/"))
            and "/cookies/" in request.url.path
        )
        if sensitive_cookie_path or any(
            request.url.path == prefix or request.url.path.startswith(prefix + "/")
            for prefix in (
                "/api/auth",
                "/api/v1/auth",
                "/api/access",
                "/api/v1/access",
                "/api/profiles",
                "/api/v1/profiles",
                "/api/proxies",
                "/api/v1/proxies",
                "/api/templates",
                "/api/v1/templates",
                "/api/extensions",
                "/api/v1/extensions",
                "/api/action-sync",
                "/api/v1/action-sync",
                "/api/workflows",
                "/api/v1/workflows",
                "/api/system/browser/install",
                "/api/v1/system/browser/install",
            )
        ):
            # These request bodies can contain account credentials or download tokens.
            errors = [
                {key: value for key, value in error.items() if key not in {"input", "ctx"}}
                for error in errors
            ]
        return JSONResponse(
            status_code=422,
            content=_payload("validation_error", validation_message(errors), errors),
        )


def validation_message(errors: Sequence[Mapping[str, Any]]) -> str:
    """Flatten pydantic's error list into one readable sentence.

    The structured list still travels in ``error.details``; this is so ``detail``
    and ``error.message`` stay strings even for validation failures.
    """
    parts = []
    for error in errors[:3]:
        location = ".".join(str(piece) for piece in error.get("loc", ()))
        message = error.get("msg", "invalid value")
        parts.append(f"{location}: {message}" if location else message)
    if len(errors) > 3:
        parts.append(f"and {len(errors) - 3} more")
    return "Validation failed — " + "; ".join(parts)
