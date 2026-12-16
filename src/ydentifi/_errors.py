"""The exceptions the client raises.

A gRPC status, from the server or from the transport, becomes the
:class:`StatusError` subclass of its code. Three reasons narrow that class
further. A configuration that cannot be used raises :class:`ConfigurationError`,
and an offline answer of the wrong form :class:`MalformedOfflineAnswerError`.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import grpc
from google.protobuf.message import DecodeError
from google.rpc import status_pb2

from ydentifi._enums import ErrorReason
from ydentifi._protogen.protos.identity import errors_pb2

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_DETAILS_KEY = "grpc-status-details-bin"


class YdentifiError(Exception):
    """The base class of every exception the client raises."""


class StatusError(YdentifiError):
    """A gRPC status, with the server's reason and details when the server sent them.

    Attributes:
        code: The gRPC status code.
        reason: The server's reason, or ``ErrorReason.UNSPECIFIED`` when the
            status carries none.
        message: The status message.
        trace_id: The call's W3C trace ID, or empty.
        field: The request field that failed a check, or empty.
        subject: What the call referred to, or empty.
        auto_expires_at: When a spent limit admits the call again, or ``None``.
    """

    # Every field is positional, so that pickle rebuilds the error from its args.
    def __init__(  # noqa: PLR0917
        self,
        code: grpc.StatusCode,
        reason: int,
        message: str,
        trace_id: str = "",
        field: str = "",
        subject: str = "",
        auto_expires_at: datetime | None = None,
    ) -> None:
        super().__init__(code, reason, message, trace_id, field, subject, auto_expires_at)
        self.code = code
        self.reason = ErrorReason(reason)
        self.message = message
        self.trace_id = trace_id
        self.field = field
        self.subject = subject
        self.auto_expires_at = auto_expires_at

    def __str__(self) -> str:
        message = self.message
        if self.code == grpc.StatusCode.UNAVAILABLE and self.reason == ErrorReason.UNSPECIFIED:
            message += _UNAVAILABLE_HINT
        if self.trace_id:
            return f"{message} (trace_id={self.trace_id})"
        return message


# The end of the text of an Unavailable error that carries no reason: a
# failed TLS handshake reads as the last address's network fault, as
# "Network is unreachable" for an IPv6 address the host cannot reach.
_UNAVAILABLE_HINT = (
    "; if the server is reachable, the TLS handshake may have failed: "
    "check the CA bundle, the server name and the client certificate"
)


class NotFoundError(StatusError):
    """The user, device or challenge does not exist for the calling relying party.

    Another relying party's user, device or challenge gets the same answer.
    """


class AlreadyExistsError(StatusError):
    """What the call would create already exists, as on a retry with the same ``challenge_id``."""


class UnauthenticatedError(StatusError):
    """The certificate passed the TLS handshake, but the server refused it.

    The certificate names no relying party the server knows, or it expired
    after the connection opened. A certificate the handshake refuses raises
    :class:`UnavailableError` instead, since no gRPC status is sent.
    """


class PermissionDeniedError(StatusError):
    """The deployment's operator has disabled the relying party."""


class ResourceExhaustedError(StatusError):
    """A per-user limit is spent, or the relying party's user cap is reached.

    A spent limit has reason ``RATE_LIMIT_EXCEEDED``; the cap has reason
    ``MAX_USERS_REACHED``.
    """


class UnavailableError(StatusError):
    """The server could not be reached, the TLS handshake failed, or the server refuses every call.

    The server refuses every call while the deployment holds more users than
    its license allows (``LICENSE_USER_CAP_REACHED``), or while it cannot read
    its own seat counts (``SERVER_UNAVAILABLE``).
    """


class InvalidArgumentError(StatusError):
    """A request field failed the server's checks; :attr:`StatusError.field` names it."""


class InternalError(StatusError):
    """The server failed; :attr:`StatusError.trace_id` finds the call in the server's logs."""


class UnimplementedError(StatusError):
    """The server does not implement the call.

    A server that does not offer offline approval answers
    ``submit_offline_answer`` so.
    """


class AbortedError(StatusError):
    """A concurrent call held a lock too long; nothing changed, and a retry may succeed."""


class DeadlineExceededError(StatusError, TimeoutError):
    """The call ran past its deadline or past the server's own limit.

    It is also the builtin :class:`TimeoutError`.
    """


class CancelledError(StatusError):
    """The call was cancelled, or it was made after the client was closed.

    This is not :class:`asyncio.CancelledError`, which the cancellation of an
    asyncio task raises.
    """


class FailedPreconditionError(StatusError):
    """The call is valid, but the user or the deployment is not in a state that allows it."""


class DeviceLimitReachedError(FailedPreconditionError):
    """An enrollment invite was refused because the user already has three active devices."""


class ChallengeTooSoonError(ResourceExhaustedError):
    """A challenge was refused because the user's newest challenge is open and under 15 seconds old.

    The refusal spends no try. The call is admitted again at
    :attr:`StatusError.auto_expires_at`, or as soon as the open challenge ends.
    """


class TOTPLockedError(FailedPreconditionError):
    """The user's TOTP codes are locked after 100 wrong codes in a row.

    Only a new secret, issued by ``issue_user_totp_enrollment`` with
    ``reuse_existing=False``, unlocks them.
    """


class ConfigurationError(YdentifiError):
    """The client configuration is missing, cannot be read, or cannot be used."""


class MalformedResponseError(YdentifiError):
    """An answer of the server could not be read, such as a time that is not RFC 3339."""


class MalformedOfflineAnswerError(YdentifiError, ValueError):
    """An offline answer of the wrong form, refused before anything was sent.

    ``submit_offline_answer`` raises it for a code that is not 8 ASCII
    digits, an answer text that is not ``YOA:`` and 120 Base45 characters
    decoding to 80 bytes, or a call that gives both forms or neither. The
    challenge is left as it was, and the answer may be entered again. It is
    also the builtin :class:`ValueError`, and it is not a
    :class:`StatusError`: the server's :class:`InvalidArgumentError` refuses
    the request itself.
    """


_ERROR_BY_CODE: dict[grpc.StatusCode, type[StatusError]] = {
    grpc.StatusCode.NOT_FOUND: NotFoundError,
    grpc.StatusCode.ALREADY_EXISTS: AlreadyExistsError,
    grpc.StatusCode.UNAUTHENTICATED: UnauthenticatedError,
    grpc.StatusCode.PERMISSION_DENIED: PermissionDeniedError,
    grpc.StatusCode.RESOURCE_EXHAUSTED: ResourceExhaustedError,
    grpc.StatusCode.UNAVAILABLE: UnavailableError,
    grpc.StatusCode.INVALID_ARGUMENT: InvalidArgumentError,
    grpc.StatusCode.INTERNAL: InternalError,
    grpc.StatusCode.UNIMPLEMENTED: UnimplementedError,
    grpc.StatusCode.ABORTED: AbortedError,
    grpc.StatusCode.DEADLINE_EXCEEDED: DeadlineExceededError,
    grpc.StatusCode.CANCELLED: CancelledError,
    grpc.StatusCode.FAILED_PRECONDITION: FailedPreconditionError,
}

_ERROR_BY_REASON: dict[tuple[grpc.StatusCode, ErrorReason], type[StatusError]] = {
    (grpc.StatusCode.FAILED_PRECONDITION, ErrorReason.MAX_DEVICES_REACHED): DeviceLimitReachedError,
    (grpc.StatusCode.FAILED_PRECONDITION, ErrorReason.TOTP_LOCKED): TOTPLockedError,
    (grpc.StatusCode.RESOURCE_EXHAUSTED, ErrorReason.CHALLENGE_TOO_SOON): ChallengeTooSoonError,
}


def deadline_of(timeout: float | None) -> float | None:
    """Returns the deadline of a call started now with ``timeout``.

    The deadline is a :func:`time.monotonic` time, or ``None`` for a call
    without a timeout.
    """
    return None if timeout is None else time.monotonic() + timeout


def code_at_deadline(code: grpc.StatusCode, deadline: float | None, now: float) -> grpc.StatusCode:
    """Returns the status code of a call that ended with ``code`` at ``now``.

    The server resets a stream with ``CANCEL`` when the deadline it was sent
    passes, and the reset can reach the client before the client's own timer
    ends the call; gRPC then reports ``CANCELLED``. A call that ends
    ``CANCELLED`` once its deadline has passed ended at that deadline, and
    its code is ``DEADLINE_EXCEEDED``, as grpc-go reports such a reset.
    """
    if code is grpc.StatusCode.CANCELLED and deadline is not None and now >= deadline:
        return grpc.StatusCode.DEADLINE_EXCEEDED
    return code


def map_rpc_error(exc: grpc.RpcError, deadline: float | None = None) -> StatusError:
    """Returns the :class:`StatusError` for a gRPC error, as :func:`map_status` maps its status.

    ``deadline`` is the call's, from :func:`deadline_of`; the time the call
    ended is read from :func:`time.monotonic`.
    """
    code: grpc.StatusCode = exc.code()  # type: ignore[attr-defined]
    now = time.monotonic()
    details: str | None = exc.details()  # type: ignore[attr-defined]
    # Each trailer is a key and a value, whatever grpc's type stubs state.
    trailers: Sequence[tuple[str, str | bytes]] | None = exc.trailing_metadata()  # type: ignore[attr-defined]
    return map_status(code, details, trailers, deadline=deadline, now=now)


def map_status(
    code: grpc.StatusCode,
    details: str | None,
    trailers: Sequence[tuple[str, str | bytes]] | None,
    *,
    deadline: float | None = None,
    now: float = 0.0,
) -> StatusError:
    """Returns the :class:`StatusError` for a gRPC status: its code, message and trailing metadata.

    ``deadline`` is the call's, from :func:`deadline_of`, and ``now`` the
    :func:`time.monotonic` time the call ended: a call cancelled once its
    deadline has passed is reported as the deadline's end (:func:`code_at_deadline`).
    The class follows the status code, and the reason narrows it under that
    code only. The server's ``ErrorDetail``, when the status carries one,
    supplies the reason, the trace ID, the field, the subject and the retry time.
    Details that cannot be read are ignored: trailers that hold more than one
    details header, details whose code or message differs from the status's,
    details that do not decode, and a retry time past the last
    :class:`~datetime.datetime`.
    """
    message = details or ""
    try:
        detail = _error_detail(code, details, trailers or ())
        retry_at = _retry_at(detail)
    except (ValueError, DecodeError, OverflowError):
        detail = None
    code = code_at_deadline(code, deadline, now)
    if detail is None:
        return _ERROR_BY_CODE.get(code, StatusError)(code, ErrorReason.UNSPECIFIED, message)
    reason = ErrorReason(detail.reason)
    cls = _ERROR_BY_REASON.get((code, reason)) or _ERROR_BY_CODE.get(code, StatusError)
    return cls(code, reason, message, detail.trace_id, detail.field, detail.subject, retry_at)


def _retry_at(detail: errors_pb2.ErrorDetail | None) -> datetime | None:
    """Returns the retry time of a detail, or ``None`` for a detail without one.

    Raises:
        OverflowError: The time is past the last :class:`~datetime.datetime`.
    """
    if detail is None or detail.auto_expires_at_unix_ms <= 0:
        return None
    return _EPOCH + timedelta(milliseconds=detail.auto_expires_at_unix_ms)


def _error_detail(
    code: grpc.StatusCode, details: str | None, trailers: Sequence[tuple[str, str | bytes]]
) -> errors_pb2.ErrorDetail | None:
    """Returns the first ``ErrorDetail`` of a status, or ``None`` for a status without one.

    The details are read only from trailers that hold exactly one
    ``grpc-status-details-bin`` header, and are checked as
    ``grpc_status.rpc_status.from_call`` checks them. A status from the
    server that carries details carries its ``ErrorDetail`` first; a license
    refusal adds a second detail after it. The first ``ErrorDetail`` that
    decodes is read wherever it stands; entries of other types, and entries
    that do not decode, are skipped.

    Raises:
        ValueError: The details' code or message differs from the status's.
        DecodeError: The header does not decode as a ``google.rpc.Status``.
    """
    headers = [value for key, value in trailers if key == _DETAILS_KEY]
    if len(headers) != 1:
        return None
    # The value of a header whose key ends in "-bin" is bytes.
    status = status_pb2.Status.FromString(headers[0])  # type: ignore[arg-type]
    if status.code != code.value[0]:
        raise ValueError(f"the details' code {status.code} differs from the status's {code}")
    if status.message != details:
        raise ValueError("the details' message differs from the status's")
    for packed in status.details:
        out = errors_pb2.ErrorDetail()
        try:
            if packed.Unpack(out):
                return out
        except DecodeError:
            continue
    return None


def unknown_code_error(message: str) -> StatusError:
    """Returns the error of a status whose code gRPC does not name, a number above 16.

    The asyncio API of gRPC raises ``KeyError`` for such a code. The error is
    the code the synchronous API reports for it, ``UNKNOWN``, with the call's
    message and no detail.
    """
    return StatusError(grpc.StatusCode.UNKNOWN, ErrorReason.UNSPECIFIED, message)


def undecodable_response_error() -> InternalError:
    """Returns the error of a response that does not decode as its message type.

    The synchronous API of gRPC ends such a call with this status; the
    asyncio one returns ``None`` in place of the response.
    """
    return InternalError(
        grpc.StatusCode.INTERNAL, ErrorReason.UNSPECIFIED, "Exception deserializing response!"
    )
