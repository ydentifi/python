"""The synchronous client."""

from __future__ import annotations

import functools
import os
import threading
from collections.abc import Callable, Generator, Sequence
from typing import Any

import grpc

from ydentifi import _converters as convert
from ydentifi._cert_files import CertFiles
from ydentifi._config import resolve
from ydentifi._enums import ChallengeStatus, ErrorReason, UserStatus
from ydentifi._errors import CancelledError, ConfigurationError, deadline_of, map_rpc_error
from ydentifi._protogen.protos.identity import identity_service_pb2 as pb
from ydentifi._protogen.protos.identity import identity_service_pb2_grpc as pb_grpc
from ydentifi._types import (
    ActiveChallenge,
    Challenge,
    ChallengeResult,
    Device,
    EnrollmentInvite,
    IssueAuthChallengeRequest,
    IssueEnrollmentInviteRequest,
    IssueRecoveryInviteRequest,
    RecoveryInvite,
    TOTPEnrollment,
    User,
)

DEFAULT_TIMEOUT = 30.0
"""The seconds a call that is not a stream waits by default: the server's own limit."""


def _closed_error() -> CancelledError:
    """The error a call on a closed client ends with."""
    return CancelledError(
        grpc.StatusCode.CANCELLED, ErrorReason.UNSPECIFIED, "the client is closed"
    )


class Client:
    """The synchronous client.

    One instance is shared by any number of threads; one gRPC channel
    carries every call. Every method takes a keyword-only ``timeout`` in
    seconds: 30 by default for a call that is not a stream, none for a
    stream, and ``None`` for no limit.

    The streaming methods are generators. Each one starts its call at its
    first iteration and ends it when the generator is exhausted or closed,
    as by :func:`contextlib.closing`.

    A certificate given as files is read again at most once a minute, by the
    next call. A new pair inside its validity dates is presented on a new
    channel from that call on; the channel it replaces stays open for the
    calls in flight on it, and is closed when the last of them ends.
    """

    def __init__(
        self,
        *,
        server_addr: str | None = None,
        server_name: str | None = None,
        cert_path: str | os.PathLike[str] | None = None,
        key_path: str | os.PathLike[str] | None = None,
        cert_pem: bytes | None = None,
        key_pem: bytes | None = None,
        ca_path: str | os.PathLike[str] | None = None,
        ca_pem: bytes | None = None,
        user_agent: str | None = None,
        keepalive_time_seconds: int | None = None,
        keepalive_timeout_seconds: int | None = None,
        channel_options: Sequence[tuple[str, str | int]] | None = None,
    ) -> None:
        cfg = resolve(
            server_addr=server_addr,
            server_name=server_name,
            cert_path=cert_path,
            key_path=key_path,
            cert_pem=cert_pem,
            key_pem=key_pem,
            ca_path=ca_path,
            ca_pem=ca_pem,
            user_agent=user_agent,
            keepalive_time_seconds=keepalive_time_seconds,
            keepalive_timeout_seconds=keepalive_timeout_seconds,
            channel_options=channel_options,
        )
        self._target, self._options, self._ca_pem = cfg.target, cfg.options, cfg.ca_pem
        self._certs = None
        if cfg.cert_path:
            self._certs = CertFiles(cfg.cert_path, cfg.key_path, cfg.cert_pem)
        try:
            self._channel = self._open(cfg.cert_pem, cfg.key_pem)
        except (TypeError, ValueError, OverflowError) as exc:
            # gRPC refuses a channel option whose name or value it cannot use.
            raise ConfigurationError(f"gRPC refused the channel options: {exc}") from exc
        self._stub = self._stub_on(self._channel)
        # The channels a renewal replaced that still carry calls; each is
        # closed when its last call ends.
        self._old_channels: list[grpc.Channel] = []
        # The calls in flight on each open channel, counted from the moment
        # the channel's stub is handed out for them.
        self._calls: dict[grpc.Channel, int] = {self._channel: 0}
        self._closed = False
        # Guards the channels, the stub, the counts, the closed flag and the
        # certificate check. It is re-entrant because the end of a call can be
        # counted on a thread that already holds it: a stream's generator left
        # in a reference cycle is closed by the garbage collector on whichever
        # thread the collection runs.
        self._lock = threading.RLock()
        # Held for the whole of a close, so that every other close returns
        # only once the channels are closed.
        self._close_lock = threading.Lock()

    def close(self) -> None:
        """Closes the client's channels; calls still in flight end with :class:`CancelledError`.

        A close while another is in progress returns when that close has
        finished.
        """
        with self._close_lock:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                channels = [self._channel, *self._old_channels]
                self._old_channels.clear()
            for channel in channels:
                channel.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def create_user(self, *, timeout: float | None = DEFAULT_TIMEOUT) -> str:
        """Creates an anonymous user and returns its opaque ID."""
        request = pb.CreateUserRequest()
        resp = self._invoke(self._service().CreateUser, request, timeout)
        return resp.opaque_id

    def bulk_create_users(
        self,
        count: int,
        idempotency_key: str,
        *,
        timeout: float | None = None,
    ) -> Generator[str, None, None]:
        """Creates up to ``count`` users under an idempotency key and yields their opaque IDs.

        A call again with the same key first yields the users the key already
        created, then creates the rest. When the relying party's user cap is
        reached, the iteration ends with fewer than ``count`` IDs.
        """
        request = pb.BulkCreateUsersRequest(
            count=convert.uint32("count", count),
            idempotency_key=convert.text("idempotency_key", idempotency_key),
        )
        call = self._invoke(self._service().BulkCreateUsers, request, timeout)
        deadline = deadline_of(timeout)
        try:
            # The summary frame that ends the stream carries no chunk.
            for frame in call:
                yield from frame.chunk.opaque_ids
        except grpc.RpcError as exc:
            raise map_rpc_error(exc, deadline) from exc
        finally:
            call.cancel()

    def get_user(self, opaque_id: str, *, timeout: float | None = DEFAULT_TIMEOUT) -> User:
        """Returns one user."""
        request = pb.GetUserRequest(opaque_id=convert.text("opaque_id", opaque_id))
        resp = self._invoke(self._service().GetUser, request, timeout)
        return convert.user(resp)

    def export_users(
        self,
        start_after_id: str = "",
        *,
        timeout: float | None = None,
    ) -> Generator[User, None, None]:
        """Yields every user of the relying party, after ``start_after_id`` when it is given."""
        request = pb.ExportUsersRequest(
            start_after_user_id=convert.text("start_after_id", start_after_id)
        )
        call = self._invoke(self._service().ExportUsers, request, timeout)
        deadline = deadline_of(timeout)
        try:
            for page in call:
                for u in page.users:
                    yield convert.user(u)
        except grpc.RpcError as exc:
            raise map_rpc_error(exc, deadline) from exc
        finally:
            call.cancel()

    def update_user_status(
        self,
        opaque_id: str,
        status: UserStatus,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> None:
        """Locks a user (``UserStatus.LOCKED``) or unlocks one (``UserStatus.ACTIVE``)."""
        request = convert.update_user_status_request(opaque_id, status)
        self._invoke(self._service().UpdateUserStatus, request, timeout)

    def delete_user(self, opaque_id: str, *, timeout: float | None = DEFAULT_TIMEOUT) -> None:
        """Deletes a user with the user's devices and challenges; the user's bans stay."""
        request = pb.DeleteUserRequest(opaque_id=convert.text("opaque_id", opaque_id))
        self._invoke(self._service().DeleteUser, request, timeout)

    def unlock_user_request_limits(
        self,
        opaque_id: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> None:
        """Gives a user back every try of every per-user limit."""
        request = pb.UnlockUserRequestLimitsRequest(opaque_id=convert.text("opaque_id", opaque_id))
        self._invoke(self._service().UnlockUserRequestLimits, request, timeout)

    def list_devices_for_user(
        self,
        opaque_id: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> list[Device]:
        """Returns the user's devices in every status: active, inactive and banned."""
        request = pb.ListDevicesForUserRequest(opaque_id=convert.text("opaque_id", opaque_id))
        resp = self._invoke(self._service().ListDevicesForUser, request, timeout)
        return [convert.device(d) for d in resp.devices]

    def revoke_device(
        self,
        opaque_id: str,
        device_id: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> None:
        """Revokes one device; the user's TOTP secret is not replaced."""
        request = pb.RevokeDeviceRequest(
            opaque_id=convert.text("opaque_id", opaque_id),
            device_id=convert.text("device_id", device_id),
        )
        self._invoke(self._service().RevokeDevice, request, timeout)

    def ban_device(
        self,
        opaque_id: str,
        device_id: str,
        reason: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> int:
        """Bans the phone behind a device for its user at the relying party.

        Returns how many of the user's active devices on that phone the ban
        moved to ``BANNED``: 0 or 1.
        """
        request = pb.BanDeviceRequest(
            opaque_id=convert.text("opaque_id", opaque_id),
            device_id=convert.text("device_id", device_id),
            reason=convert.text("reason", reason),
        )
        return self._invoke(self._service().BanDevice, request, timeout).cascaded_device_count

    def unban_device(
        self,
        opaque_id: str,
        *,
        device_id: str = "",
        permanent_id: str = "",
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> None:
        """Lifts the ban on a phone, named by one of its device IDs or by its permanent ID.

        Exactly one of ``device_id`` and ``permanent_id`` is to be given; the
        server refuses both and neither.
        """
        request = pb.UnbanDeviceRequest(
            opaque_id=convert.text("opaque_id", opaque_id),
            device_id=convert.text("device_id", device_id),
            permanent_id=convert.text("permanent_id", permanent_id),
        )
        self._invoke(self._service().UnbanDevice, request, timeout)

    def issue_auth_challenge(
        self,
        req: IssueAuthChallengeRequest,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> Challenge:
        """Issues a challenge to the user.

        In the online ceremony the user's phones receive the challenge. For
        ``AnswerMode.OFFLINE`` it is not sent to them, and the result holds a
        request symbol for each phone that can answer offline.

        Raises:
            MalformedResponseError: The response's answer mode is not
                ``req.answer_mode``, as from a server that does not offer
                offline approval; or a response of ``AnswerMode.OFFLINE`` has
                no target, or a target whose ``qr_encoded`` is not ``YOC:``
                followed by Base45 characters.
        """
        request = convert.auth_challenge_request(req)
        return convert.challenge(
            self._invoke(self._service().IssueAuthChallenge, request, timeout), req.answer_mode
        )

    def await_challenge(
        self,
        challenge_id: str,
        *,
        timeout: float | None = None,
    ) -> Generator[ChallengeResult, None, None]:
        """Yields the frames of a challenge until the server ends the stream.

        The first frame is the challenge's state when the stream opens. The
        last frame is the first terminal one (``ChallengeStatus.is_terminal``),
        after which the server ends the stream.
        """
        request = pb.AwaitChallengeRequest(challenge_id=convert.text("challenge_id", challenge_id))
        call = self._invoke(self._service().AwaitChallenge, request, timeout)
        deadline = deadline_of(timeout)
        try:
            for frame in call:
                yield convert.challenge_result(frame)
        except grpc.RpcError as exc:
            raise map_rpc_error(exc, deadline) from exc
        finally:
            call.cancel()

    def list_active_challenges(
        self,
        opaque_id: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> list[ActiveChallenge]:
        """Returns the user's open challenges: those pending or delivered, not yet ended."""
        request = pb.ListActiveChallengesRequest(opaque_id=convert.text("opaque_id", opaque_id))
        resp = self._invoke(self._service().ListActiveChallenges, request, timeout)
        return [convert.active_challenge(s) for s in resp.challenges]

    def submit_offline_answer(
        self,
        challenge_id: str,
        device_id: str,
        *,
        code: str | None = None,
        answer_text: str | None = None,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> ChallengeStatus:
        """Submits the answer to a challenge of ``AnswerMode.OFFLINE``; returns its status after.

        Exactly one of ``code``, the code the user typed, and ``answer_text``,
        the text the terminal's reader read, is given; an empty one counts as
        not given. The form of the answer is checked before anything is sent,
        after the encodings of ``challenge_id`` and ``device_id``.
        ``device_id`` is not otherwise checked: the server evaluates it with
        the answer, and one that does not name a target of the challenge, in
        the 36-character form of a UUID, ends the challenge ``REJECTED``.

        Raises:
            MalformedOfflineAnswerError: The answer's form is wrong, or not
                exactly one form is given; nothing was sent.
        """
        request = convert.offline_answer_request(challenge_id, device_id, code, answer_text)
        resp = self._invoke(self._service().SubmitOfflineAnswer, request, timeout)
        return ChallengeStatus(resp.status)

    def issue_user_totp_enrollment(
        self,
        opaque_id: str,
        *,
        reuse_existing: bool,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> TOTPEnrollment:
        """Returns the user's TOTP secret, or replaces it when ``reuse_existing`` is false."""
        request = pb.IssueUserTotpEnrollmentRequest(
            opaque_id=convert.text("opaque_id", opaque_id),
            reuse_existing=reuse_existing,
        )
        resp = self._invoke(self._service().IssueUserTotpEnrollment, request, timeout)
        return convert.totp_enrollment(resp)

    def verify_user_totp(
        self,
        opaque_id: str,
        code: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> bool:
        """Returns whether a TOTP code is right; a code already accepted is not."""
        request = pb.VerifyUserTotpRequest(
            opaque_id=convert.text("opaque_id", opaque_id),
            totp_code=convert.text("code", code),
        )
        return self._invoke(self._service().VerifyUserTotp, request, timeout).valid

    def issue_enrollment_invite(
        self,
        req: IssueEnrollmentInviteRequest,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> EnrollmentInvite:
        """Issues an invite to enroll a phone, revoking the user's previous invite."""
        request = convert.enrollment_invite_request(req)
        resp = self._invoke(self._service().IssueEnrollmentInvite, request, timeout)
        return convert.enrollment_invite(resp)

    def issue_recovery_invite(
        self,
        req: IssueRecoveryInviteRequest,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> RecoveryInvite:
        """Revokes every active device of the user and issues an invite to enroll a new phone."""
        request = convert.recovery_invite_request(req)
        resp = self._invoke(self._service().IssueRecoveryInvite, request, timeout)
        return convert.recovery_invite(resp)

    def _service(self) -> pb_grpc.IdentityServiceStub:
        """Returns the stub for one call, first moving to a renewed certificate when one is due.

        The call is counted on its channel from here until it ends, so that a
        channel a renewal replaces is closed after its last call, and never
        between the handing out of its stub and the start of a call.

        Raises:
            CancelledError: The client is closed.
        """
        replaced = None
        with self._lock:
            if self._closed:
                raise _closed_error()
            if self._certs is not None and self._certs.due():
                pair = self._certs.read()
                if pair is not None:
                    replaced = self._channel
                    self._channel = self._open(*pair)
                    self._stub = self._stub_on(self._channel)
                    self._calls[self._channel] = 0
                    self._certs.cert_pem = pair[0]
                    if self._calls[replaced]:
                        self._old_channels.append(replaced)
                        replaced = None
                    else:
                        del self._calls[replaced]
            self._calls[self._channel] += 1
            stub = self._stub
        if replaced is not None:
            replaced.close()
        return stub

    def _ended(self, channel: grpc.Channel) -> None:
        """Counts the end of a call on a channel, and closes a replaced channel after its last."""
        with self._lock:
            self._calls[channel] -= 1
            last = channel in self._old_channels and not self._calls[channel]
            if last:
                self._old_channels.remove(channel)
                del self._calls[channel]
        if last:
            channel.close()

    def _stub_on(self, channel: grpc.Channel) -> pb_grpc.IdentityServiceStub:
        """Returns a stub that makes its calls on the channel and counts the end of each."""
        ended = functools.partial(self._ended, channel)
        return pb_grpc.IdentityServiceStub(_CountingChannel(channel, ended))

    def _invoke(self, rpc: Callable[..., Any], request: object, timeout: float | None) -> Any:
        """Starts one call and returns a unary call's response or a stream's call.

        A call may be given its stub before :meth:`Client.close` and start
        after it, on a closed channel, which gRPC refuses with ``ValueError``.

        Raises:
            StatusError: The call ended with a gRPC error.
            CancelledError: The client was closed before the call started.
        """
        deadline = deadline_of(timeout)
        try:
            return rpc(request, timeout=timeout)
        except grpc.RpcError as exc:
            raise map_rpc_error(exc, deadline) from exc
        except ValueError:
            with self._lock:
                closed = self._closed
            if closed:
                raise _closed_error() from None
            raise

    def _open(self, cert_pem: bytes, key_pem: bytes) -> grpc.Channel:
        """Returns a new channel that presents the certificate."""
        creds = grpc.ssl_channel_credentials(self._ca_pem, key_pem, cert_pem)
        return grpc.secure_channel(self._target, creds, options=self._options)


class _CountingChannel:
    """The channel a stub is built on: it gives the stub a gRPC channel's methods, counting calls.

    Each method calls ``ended`` once its call ends. A unary call ends when it
    returns or raises. A stream ends when it is cancelled, which each
    streaming method of :class:`Client` does once the stream is read to its
    end, raises, or is closed.
    """

    def __init__(self, channel: grpc.Channel, ended: Callable[[], None]) -> None:
        self._channel = channel
        self._ended = ended

    def unary_unary(self, method: str, **kwargs: Any) -> Callable[..., Any]:
        """Returns the channel's unary method, counting the end of each call."""
        rpc = self._channel.unary_unary(method, **kwargs)

        def call(request: object, *, timeout: float | None) -> Any:
            try:
                return rpc(request, timeout=timeout)
            finally:
                self._ended()

        return call

    def unary_stream(self, method: str, **kwargs: Any) -> Callable[..., Any]:
        """Returns the channel's streaming method, counting the end of each call."""
        rpc = self._channel.unary_stream(method, **kwargs)

        def call(request: object, *, timeout: float | None) -> _CountedStream:
            try:
                return _CountedStream(rpc(request, timeout=timeout), self._ended)
            except BaseException:
                self._ended()
                raise

        return call


class _CountedStream:
    """A stream's call, whose first cancellation counts the end of the call."""

    def __init__(self, call: Any, ended: Callable[[], None]) -> None:
        self._call = call
        self._ended: Callable[[], None] | None = ended

    def __iter__(self) -> _CountedStream:
        return self

    def __next__(self) -> Any:
        return next(self._call)

    def cancel(self) -> None:
        """Cancels the call, and counts its end the first time."""
        self._call.cancel()
        ended, self._ended = self._ended, None
        if ended is not None:
            ended()
