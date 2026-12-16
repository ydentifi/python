"""The exception classes: their hierarchy, their text and pickling."""

from __future__ import annotations

import datetime as dt
import pickle
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Generator
from typing import Any

import grpc
import pytest
from google.protobuf import any_pb2
from google.rpc import status_pb2

import ydentifi
from tests.unit.support import CA
from ydentifi._errors import (
    code_at_deadline,
    deadline_of,
    map_rpc_error,
    map_status,
    undecodable_response_error,
    unknown_code_error,
)
from ydentifi._protogen.protos.identity import errors_pb2

_STATUS_ERRORS = [
    ydentifi.NotFoundError,
    ydentifi.AlreadyExistsError,
    ydentifi.UnauthenticatedError,
    ydentifi.PermissionDeniedError,
    ydentifi.ResourceExhaustedError,
    ydentifi.ChallengeTooSoonError,
    ydentifi.UnavailableError,
    ydentifi.InvalidArgumentError,
    ydentifi.InternalError,
    ydentifi.UnimplementedError,
    ydentifi.AbortedError,
    ydentifi.DeadlineExceededError,
    ydentifi.CancelledError,
    ydentifi.FailedPreconditionError,
    ydentifi.DeviceLimitReachedError,
    ydentifi.TOTPLockedError,
]


@pytest.mark.parametrize("cls", _STATUS_ERRORS)
def test_py_007_every_status_error_survives_pickle(cls: type[ydentifi.StatusError]) -> None:
    err = cls(
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        ydentifi.ErrorReason.RATE_LIMIT_EXCEEDED,
        "spent",
        "4bf92f3577b34da6a3ce929d0e0e4736",
        "field",
        "subject",
        dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    back = pickle.loads(pickle.dumps(err))
    assert type(back) is cls
    assert (back.code, back.reason, back.message, back.trace_id) == (
        err.code,
        err.reason,
        err.message,
        err.trace_id,
    )
    assert (back.field, back.subject, back.auto_expires_at) == (
        err.field,
        err.subject,
        err.auto_expires_at,
    )
    assert isinstance(back, ydentifi.YdentifiError)


def test_the_args_of_a_status_error_hold_every_field_in_order() -> None:
    """Pickle rebuilds an error from its args, so they hold every field, the retry time included."""
    when = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    err = ydentifi.ResourceExhaustedError(
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        ydentifi.ErrorReason.RATE_LIMIT_EXCEEDED,
        "spent",
        "ab" * 16,
        "field",
        "subject",
        when,
    )
    assert err.args == (
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        ydentifi.ErrorReason.RATE_LIMIT_EXCEEDED,
        "spent",
        "ab" * 16,
        "field",
        "subject",
        when,
    )
    back = pickle.loads(pickle.dumps(err))
    assert (back.args, back.auto_expires_at) == (err.args, when)


def test_the_text_is_the_message_and_the_trace_id() -> None:
    err = ydentifi.NotFoundError(grpc.StatusCode.NOT_FOUND, 1, "no entity found")
    assert str(err) == "no entity found"
    traced = ydentifi.InternalError(grpc.StatusCode.INTERNAL, 0, "failed", "abc")
    assert str(traced) == "failed (trace_id=abc)"


def test_an_unavailable_error_with_no_reason_points_at_the_handshake() -> None:
    message = "failed to connect to all addresses; last error: Network is unreachable"
    err = ydentifi.UnavailableError(grpc.StatusCode.UNAVAILABLE, 0, message)
    assert err.message == message
    assert str(err) == (
        message + "; if the server is reachable, the TLS handshake may have failed: "
        "check the CA bundle, the server name and the client certificate"
    )
    refused = ydentifi.UnavailableError(
        grpc.StatusCode.UNAVAILABLE, ydentifi.ErrorReason.SERVER_UNAVAILABLE, "server unavailable"
    )
    assert str(refused) == "server unavailable"


def test_a_deadline_is_also_the_builtin_timeout_error() -> None:
    err = ydentifi.DeadlineExceededError(grpc.StatusCode.DEADLINE_EXCEEDED, 0, "Deadline Exceeded")
    assert isinstance(err, TimeoutError)
    assert isinstance(err, ydentifi.StatusError)


def test_sdk_070_the_reason_narrowed_classes_keep_their_code_class() -> None:
    assert issubclass(ydentifi.DeviceLimitReachedError, ydentifi.FailedPreconditionError)
    assert issubclass(ydentifi.TOTPLockedError, ydentifi.FailedPreconditionError)
    assert issubclass(ydentifi.ChallengeTooSoonError, ydentifi.ResourceExhaustedError)


def test_a_configuration_error_is_not_a_status() -> None:
    assert issubclass(ydentifi.ConfigurationError, ydentifi.YdentifiError)
    assert not issubclass(ydentifi.ConfigurationError, ydentifi.StatusError)


def test_a_malformed_offline_answer_is_a_value_error_and_not_a_status() -> None:
    assert issubclass(ydentifi.MalformedOfflineAnswerError, ydentifi.YdentifiError)
    assert issubclass(ydentifi.MalformedOfflineAnswerError, ValueError)
    assert not issubclass(ydentifi.MalformedOfflineAnswerError, ydentifi.StatusError)
    assert not issubclass(ydentifi.InvalidArgumentError, ydentifi.MalformedOfflineAnswerError)


def test_the_reasons_are_the_protocols() -> None:
    protocol = {
        errors_pb2.ErrorReason.Name(v).removeprefix("ERROR_REASON_"): v
        for v in errors_pb2.ErrorReason.values()
    }
    assert {m.name: int(m) for m in ydentifi.ErrorReason} == protocol


def test_a_reason_newer_than_the_sdk_keeps_its_number() -> None:
    err = ydentifi.StatusError(grpc.StatusCode.UNKNOWN, 999, "newer")
    assert err.reason == 999
    assert err.reason.name == "UNKNOWN_999"


# --- SDK-ERR-005: the status details ------------------------------------------

_DETAIL = errors_pb2.ErrorDetail(reason=errors_pb2.CHALLENGE_TOO_SOON, trace_id="ab" * 16)


class _Refused(grpc.RpcError):
    """A RESOURCE_EXHAUSTED status as a call raises it, with the trailers given."""

    def __init__(self, *trailers: tuple[str, bytes]) -> None:
        self._trailers = trailers

    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode.RESOURCE_EXHAUSTED

    def details(self) -> str:
        return "refused"

    def trailing_metadata(self) -> Any:
        return self._trailers


def _details_bin(*details: any_pb2.Any) -> tuple[str, bytes]:
    """A details-bin trailer of the status RESOURCE_EXHAUSTED, "refused", with the details given."""
    status = status_pb2.Status(
        code=grpc.StatusCode.RESOURCE_EXHAUSTED.value[0], message="refused", details=details
    )
    return ("grpc-status-details-bin", status.SerializeToString())


def _packed(detail: errors_pb2.ErrorDetail) -> any_pb2.Any:
    packed = any_pb2.Any()
    packed.Pack(detail)
    return packed


def _undecodable() -> any_pb2.Any:
    """An entry of the ErrorDetail type whose bytes do not decode."""
    return any_pb2.Any(
        type_url="type.googleapis.com/" + errors_pb2.ErrorDetail.DESCRIPTOR.full_name,
        value=b"\xff\xff\xff",
    )


def _exhausted(*trailers: tuple[str, bytes]) -> ydentifi.StatusError:
    """Returns the error of a RESOURCE_EXHAUSTED status, "refused", with the trailers given."""
    return map_status(grpc.StatusCode.RESOURCE_EXHAUSTED, "refused", trailers)


def test_sdk_err_005_the_details_of_one_header_are_read() -> None:
    err = _exhausted(_details_bin(_packed(_DETAIL)))
    assert type(err) is ydentifi.ChallengeTooSoonError
    assert err.trace_id == "ab" * 16


def test_sdk_err_005_several_details_headers_are_ignored() -> None:
    header = _details_bin(_packed(_DETAIL))
    err = map_rpc_error(_Refused(header, ("other-bin", b"x"), header))
    assert type(err) is ydentifi.ResourceExhaustedError
    assert (err.reason, err.trace_id, err.message) == (
        ydentifi.ErrorReason.UNSPECIFIED,
        "",
        "refused",
    )


def test_sdk_err_005_an_entry_that_does_not_decode_is_skipped() -> None:
    other = any_pb2.Any()
    other.Pack(status_pb2.Status(code=1))
    err = map_rpc_error(_Refused(_details_bin(other, _undecodable(), _packed(_DETAIL))))
    assert type(err) is ydentifi.ChallengeTooSoonError
    assert err.trace_id == "ab" * 16


def test_trailers_of_other_keys_beside_the_details_header_are_ignored() -> None:
    """Only the details header is read; a trailer of another key, before or after it, is not."""
    trailers = [
        ("x-request-id", "abc"),
        _details_bin(_packed(_DETAIL)),
        ("other-bin", b"x"),
    ]
    err = map_status(grpc.StatusCode.RESOURCE_EXHAUSTED, "refused", trailers)
    assert type(err) is ydentifi.ChallengeTooSoonError
    assert err.trace_id == "ab" * 16


def test_sdk_err_005_a_second_error_detail_is_not_read() -> None:
    second = errors_pb2.ErrorDetail(reason=errors_pb2.RATE_LIMIT_EXCEEDED, trace_id="cd" * 16)
    err = _exhausted(_details_bin(_packed(_DETAIL), _packed(second)))
    assert err.trace_id == "ab" * 16


def test_the_details_of_a_status_cancelled_at_its_deadline_are_read() -> None:
    """The status ends at its deadline; its details are checked against its own code."""
    cancelled = status_pb2.Status(
        code=grpc.StatusCode.CANCELLED.value[0], message="cancelled", details=[_packed(_DETAIL)]
    )
    trailers = (("grpc-status-details-bin", cancelled.SerializeToString()),)
    code = grpc.StatusCode.CANCELLED
    err = map_status(code, "cancelled", trailers, deadline=100.0, now=100.0)
    assert type(err) is ydentifi.DeadlineExceededError
    assert (err.code, err.reason, err.trace_id) == (
        grpc.StatusCode.DEADLINE_EXCEEDED,
        ydentifi.ErrorReason.CHALLENGE_TOO_SOON,
        "ab" * 16,
    )
    early = map_status(code, "cancelled", trailers, deadline=100.0, now=99.0)
    assert type(early) is ydentifi.CancelledError
    assert early.trace_id == "ab" * 16


# --- SDK-ERR-009 as gRPC's Python library limits it, and SDK-ERR-010: what grpc.aio does not raise


def test_sdk_err_009_departure_a_code_above_16_becomes_unknown() -> None:
    """SDK-ERR-009 as gRPC's Python library limits it: the code's number is not kept.

    grpc.aio raises ``KeyError`` for a code above 16 and gives no detail. The
    error is a plain status error of code ``UNKNOWN``, with the call's message.
    """
    err = unknown_code_error("a status of code 17")
    assert type(err) is ydentifi.StatusError
    assert (err.code, err.reason, err.message, err.trace_id) == (
        grpc.StatusCode.UNKNOWN,
        ydentifi.ErrorReason.UNSPECIFIED,
        "a status of code 17",
        "",
    )


def test_sdk_err_010_a_response_that_does_not_decode_is_internal() -> None:
    err = undecodable_response_error()
    assert type(err) is ydentifi.InternalError
    assert (err.code, err.reason, err.trace_id) == (
        grpc.StatusCode.INTERNAL,
        ydentifi.ErrorReason.UNSPECIFIED,
        "",
    )


class _MisbehavingCall:
    """A grpc.aio call standing in for a server that misbehaves.

    The server never sends a status code above 16 or a response that does
    not decode, so the answer is made here. For ``"code 17"`` the call
    raises ``KeyError``, as grpc.aio does for a code it does not name; for
    ``"undecodable"`` it gives ``None``, as grpc.aio does for a response that
    does not decode.
    """

    def __init__(self, answer: str) -> None:
        self._answer = answer
        self.cancelled = False

    def __await__(self) -> Generator[Any, None, Any]:
        return self.read().__await__()

    async def read(self) -> None:
        """Raises ``KeyError`` for ``"code 17"``, and gives ``None`` otherwise."""
        if self._answer == "code 17":
            raise KeyError(17)

    async def details(self) -> str:
        return "a status of code 17"

    def cancel(self) -> None:
        self.cancelled = True


class _MisbehavingChannel:
    """A channel whose every call is a :class:`_MisbehavingCall` of one answer."""

    def __init__(self, answer: str) -> None:
        self._answer = answer
        self.calls: list[_MisbehavingCall] = []

    def unary_unary(self, method: str, **kwargs: Any) -> Callable[..., _MisbehavingCall]:
        return self._call

    def unary_stream(self, method: str, **kwargs: Any) -> Callable[..., _MisbehavingCall]:
        return self._call

    def _call(self, request: object, *, timeout: float | None) -> _MisbehavingCall:
        call = _MisbehavingCall(self._answer)
        self.calls.append(call)
        return call

    async def close(self, grace: float | None = None) -> None:
        """Closes nothing: the channel carries no connection."""


@pytest.mark.parametrize(
    ("answer", "kind", "code"),
    [
        ("code 17", ydentifi.StatusError, grpc.StatusCode.UNKNOWN),
        ("undecodable", ydentifi.InternalError, grpc.StatusCode.INTERNAL),
    ],
)
async def test_sdk_err_009_and_010_end_each_async_call_form(
    answer: str, kind: type[ydentifi.StatusError], code: grpc.StatusCode
) -> None:
    """A code above 16 and a response that does not decode end a unary call and each stream.

    The error is that of :func:`unknown_code_error` or
    :func:`undecodable_response_error`; the call is cancelled, and its end
    counted on its channel.
    """
    ca = CA()
    cert_pem, key_pem = ca.issue()
    client = ydentifi.AsyncClient(
        server_addr="auth.example.com:443", cert_pem=cert_pem, key_pem=key_pem, ca_pem=ca.pem
    )
    await client._channel.close()
    channel = _MisbehavingChannel(answer)
    client._channel = channel  # type: ignore[assignment]
    client._calls = {channel: 0}  # type: ignore[dict-item]
    client._stub = client._stub_on(channel)  # type: ignore[arg-type]
    try:
        forms: list[Callable[[], Awaitable[object]]] = [
            lambda: client.get_user("ab" * 32),
            lambda: _drain(client.export_users()),
            lambda: _drain(client.bulk_create_users(1, "0f8e7d6c-5b4a-4392-8170-6e5d4c3b2a19")),
            lambda: _drain(client.await_challenge("01JF0000000000000000000000")),
        ]
        for form in forms:
            with pytest.raises(ydentifi.StatusError) as raised:
                await form()
            assert type(raised.value) is kind
            assert (raised.value.code, raised.value.reason, raised.value.trace_id) == (
                code,
                ydentifi.ErrorReason.UNSPECIFIED,
                "",
            )
            if answer == "code 17":
                assert raised.value.message == "a status of code 17"
        assert len(channel.calls) == len(forms)
        assert all(call.cancelled for call in channel.calls)
        assert client._calls[channel] == 0  # type: ignore[index]
    finally:
        await client.close()


async def _drain(items: AsyncIterator[object]) -> list[object]:
    return [item async for item in items]


def test_a_deadline_is_the_monotonic_time_plus_the_timeout() -> None:
    before = time.monotonic()
    deadline = deadline_of(2.0)
    after = time.monotonic()
    assert deadline is not None
    assert before + 2.0 <= deadline <= after + 2.0
    assert deadline_of(None) is None


def test_a_call_cancelled_once_its_deadline_has_passed_ended_at_its_deadline() -> None:
    """The server resets a stream with ``CANCEL`` at the deadline it was sent,
    and the reset can come before the client's own timer: such a call ended at
    its deadline, as grpc-go reports it."""
    cancelled = grpc.StatusCode.CANCELLED
    assert code_at_deadline(cancelled, 100.0, 100.0) is grpc.StatusCode.DEADLINE_EXCEEDED
    assert code_at_deadline(cancelled, 100.0, 100.5) is grpc.StatusCode.DEADLINE_EXCEEDED


def test_a_call_cancelled_before_its_deadline_or_without_one_stays_cancelled() -> None:
    cancelled = grpc.StatusCode.CANCELLED
    assert code_at_deadline(cancelled, 100.0, 99.999) is cancelled
    assert code_at_deadline(cancelled, None, 100.0) is cancelled


def test_only_a_cancellation_is_read_as_the_deadline() -> None:
    for code in grpc.StatusCode:
        if code is not grpc.StatusCode.CANCELLED:
            assert code_at_deadline(code, 100.0, 200.0) is code
