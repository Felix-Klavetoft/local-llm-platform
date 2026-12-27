from enum import StrEnum
from http import HTTPStatus
from typing import Self


class ErrorCode(StrEnum):
    status: HTTPStatus

    def __new__(cls, code: str, status: HTTPStatus) -> Self:
        member = str.__new__(cls, code)
        member._value_ = code
        member.status = status
        return member

    ANSWER_TOO_LONG = "answer_too_long", HTTPStatus.BAD_REQUEST
    CONCURRENT_REQUESTS_REACHED = (
        "concurrent_requests_reached",
        HTTPStatus.TOO_MANY_REQUESTS,
    )
    CONTEXT_LENGTH_EXCEEDED = "context_length_exceeded", HTTPStatus.BAD_REQUEST
    INTERNAL_ERROR = "internal_error", HTTPStatus.INTERNAL_SERVER_ERROR
    INVALID_API_KEY = "invalid_api_key", HTTPStatus.UNAUTHORIZED
    INVALID_REQUEST = "invalid_request", HTTPStatus.BAD_REQUEST
    KEYS_UNAVAILABLE = "keys_unavailable", HTTPStatus.SERVICE_UNAVAILABLE
    MODEL_NOT_FOUND = "model_not_found", HTTPStatus.NOT_FOUND
    MODEL_TIMEOUT = "model_timeout", HTTPStatus.GATEWAY_TIMEOUT
    MODEL_UNAVAILABLE = "model_unavailable", HTTPStatus.BAD_GATEWAY
    OVER_WHOLE_QUOTA = "over_whole_quota", HTTPStatus.BAD_REQUEST
    PLATFORM_FULL = "platform_full", HTTPStatus.SERVICE_UNAVAILABLE
    QUOTAS_UNAVAILABLE = "quotas_unavailable", HTTPStatus.SERVICE_UNAVAILABLE
    REFUSED_BY_MODEL = "refused_by_model", HTTPStatus.BAD_REQUEST
    REQUEST_TIMEOUT = "request_timeout", HTTPStatus.REQUEST_TIMEOUT
    REQUEST_TOO_LARGE = "request_too_large", HTTPStatus.CONTENT_TOO_LARGE
    REQUESTS_PER_MINUTE_REACHED = (
        "requests_per_minute_reached",
        HTTPStatus.TOO_MANY_REQUESTS,
    )
    TOKENS_PER_DAY_REACHED = "tokens_per_day_reached", HTTPStatus.TOO_MANY_REQUESTS


class GatewayError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        param: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = code.status
        self.headers = headers
        self.code = code
        self.body = {
            "error": {
                "message": message,
                "type": "server_error"
                if code.status.is_server_error
                else "invalid_request_error",
                "param": param,
                "code": code,
            },
        }


def invalid_key() -> GatewayError:
    return GatewayError(
        ErrorCode.INVALID_API_KEY,
        "send an active key in one header, as Authorization: Bearer <key>",
        headers={"WWW-Authenticate": "Bearer"},
    )
