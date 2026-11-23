"""How the controller classifies a fault it catches (shared by the stages and the delta planning):

    fault_code(exc)      # a stable code to log: the exception's own code, the AWS error code, else the class name
    is_transient(exc)    # worth retrying later: a throttle / timeout AWS code, or a connection / timeout error
The same idea as the agent's uploader.is_transient (agent code is not imported here)."""
from __future__ import annotations

from botocore import exceptions as bexc

TRANSIENT_CODES = frozenset({
    "SlowDown", "RequestTimeout", "InternalError", "ServiceUnavailable", "ExpiredToken", "ExpiredTokenException",
    "RequestExpired", "Throttling", "ThrottlingException", "RequestThrottled", "RequestLimitExceeded",
    "ProvisionedThroughputExceededException", "TransactionConflictException",   # DynamoDB throttles
})
CONNECTION_ERRORS = (ConnectionError, TimeoutError, bexc.ConnectionError, bexc.HTTPClientError,
                     bexc.IncompleteReadError, bexc.ResponseStreamingError)   # a body cut short while streaming
MISSING_CODES = ("NoSuchKey", "404", "NotFound")


def fault_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    if isinstance(exc, bexc.ClientError):
        return exc.response.get("Error", {}).get("Code", "") or "ClientError"
    return type(exc).__name__


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, bexc.ClientError):
        return fault_code(exc) in TRANSIENT_CODES
    return isinstance(exc, CONNECTION_ERRORS)


def is_missing(exc: BaseException) -> bool:
    return isinstance(exc, bexc.ClientError) and fault_code(exc) in MISSING_CODES
