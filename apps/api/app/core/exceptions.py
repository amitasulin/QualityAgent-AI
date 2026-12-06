"""Custom exceptions and error handlers"""
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError

from app.core.config import settings

try:  # asyncpg is the production driver; tolerate its absence in tests.
    import asyncpg

    DATABASE_CONNECTION_ERRORS = (
        asyncpg.PostgresConnectionError,
        asyncpg.exceptions.InterfaceError,
        # DNS failures (socket.gaierror) and refused connections arrive as
        # plain OSError; database timeouts arrive as TimeoutError.
        OSError,
        TimeoutError,
    )
except Exception:  # pragma: no cover - driver always present in production
    DATABASE_CONNECTION_ERRORS = ()


class AppException(Exception):
    """Base application exception"""

    def __init__(
        self,
        message: str,
        status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
        code: str = "INTERNAL_ERROR",
        details: dict = None,
        headers: dict = None,
    ):
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details or {}
        self.headers = headers
        super().__init__(message)


class NotFoundError(AppException):
    def __init__(self, resource: str, identifier: str):
        super().__init__(
            message=f"{resource} not found: {identifier}",
            status_code=status.HTTP_404_NOT_FOUND,
            code="NOT_FOUND",
            details={"resource": resource, "identifier": identifier},
        )


class ValidationError(AppException):
    def __init__(self, message: str, details: dict = None):
        super().__init__(
            message=message,
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="VALIDATION_ERROR",
            details=details,
        )


class AuthorizationError(AppException):
    def __init__(self, message: str = "Not authorized"):
        super().__init__(
            message=message,
            status_code=status.HTTP_403_FORBIDDEN,
            code="FORBIDDEN",
        )


class AuthenticationError(AppException):
    def __init__(self, message: str = "Authentication required"):
        super().__init__(
            message=message,
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="UNAUTHORIZED",
        )


class TwoFactorRequired(AppException):
    """Password is correct but the account needs a second factor."""

    def __init__(self):
        super().__init__(
            message="נדרש קוד אימות דו-שלבי. הזן קוד מהאפליקציה.",
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="TOTP_REQUIRED",
            headers={"WWW-Authenticate": "Bearer"},
        )


class RateLimitError(AppException):
    """Too many attempts; the caller should retry after the given delay."""

    def __init__(self, retry_after_seconds: int):
        minutes = max(1, -(-retry_after_seconds // 60))
        super().__init__(
            message=f"יותר מדי ניסיונות התחברות. נסה שוב בעוד {minutes} דקות.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="RATE_LIMITED",
            details={"retry_after_seconds": retry_after_seconds},
            headers={"Retry-After": str(retry_after_seconds)},
        )


class ConflictError(AppException):
    def __init__(self, message: str, details: dict = None):
        super().__init__(
            message=message,
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT",
            details=details,
        )


def register_exception_handlers(app: FastAPI) -> None:
    async def database_unavailable_response() -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "DATABASE_UNAVAILABLE",
                    "message": "מסד הנתונים אינו זמין כרגע. נסה שוב בעוד דקה.",
                    "details": {},
                }
            },
            headers={"Retry-After": "30"},
        )

    async def database_unavailable_handler(request: Request, exc: Exception) -> JSONResponse:
        return await database_unavailable_response()

    # asyncpg raises its own connection errors without wrapping them in
    # SQLAlchemyError. Treat them as a temporary outage (503), not a crash (500).
    for exc_type in DATABASE_CONNECTION_ERRORS:
        app.add_exception_handler(exc_type, database_unavailable_handler)

    @app.exception_handler(AppException)
    async def app_exception_handler(request: Request, exc: AppException):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Request validation failed",
                    "details": exc.errors(),
                }
            },
        )

    @app.exception_handler(PydanticValidationError)
    async def pydantic_validation_exception_handler(request: Request, exc: PydanticValidationError):
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Data validation failed",
                    "details": exc.errors(),
                }
            },
        )

    @app.exception_handler(IntegrityError)
    async def integrity_error_handler(request: Request, exc: IntegrityError):
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error": {
                    "code": "CONFLICT",
                    "message": "Data integrity constraint violation",
                    "details": str(exc.orig) if settings.DEBUG else "Duplicate or invalid data",
                }
            },
        )

    @app.exception_handler(SQLAlchemyError)
    async def sqlalchemy_error_handler(request: Request, exc: SQLAlchemyError):
        message = str(exc).lower()
        unavailable = isinstance(exc, DBAPIError) and (
            exc.connection_invalidated
            or any(
                word in message
                for word in (
                    "connect",
                    "connection",
                    "timeout",
                    "timed out",
                    "refused",
                    "closed",
                    "server closed",
                )
            )
        )
        if unavailable:
            # A database outage is a temporary, expected condition, not a bug.
            # Return 503 so clients retry quietly instead of reporting a 500.
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "error": {
                        "code": "DATABASE_UNAVAILABLE",
                        "message": "מסד הנתונים אינו זמין כרגע. נסה שוב בעוד דקה.",
                        "details": {},
                    }
                },
                headers={"Retry-After": "30"},
            )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "DATABASE_ERROR",
                    "message": "Database operation failed",
                    "details": str(exc) if settings.DEBUG else "Internal server error",
                }
            },
        )

    @app.exception_handler(Exception)
    async def generic_exception_handler(request: Request, exc: Exception):
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "An unexpected error occurred",
                    "details": str(exc) if settings.DEBUG else "Internal server error",
                }
            },
        )