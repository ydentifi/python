"""The asyncio client.

A grpc.aio call holds its channel's connection open, after ``close()``,
for as long as the call itself is referenced. The client therefore leaves
no reference to a call behind it:

- Streams are read with ``call.read()`` until ``aio.EOF``. Iterating a
  grpc.aio call with ``async for`` creates a reference cycle through the
  call, which lasts until the garbage collector runs.
- A stream's generator drops its call when the stream ends. The frame of
  the generator outlives it whenever an error raised from the stream is
  kept, since the error's traceback holds the frame.
- An error is raised from the gRPC error without that error's traceback,
  whose frames hold the call. The gRPC error stays the cause.
"""

from __future__ import annotations

import asyncio
import functools
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Sequence
from typing import Any

import grpc
from grpc import aio

from ydentifi import _converters as convert
from ydentifi._cert_files import CertFiles
from ydentifi._client import DEFAULT_TIMEOUT
from ydentifi._config import resolve
from ydentifi._enums import ChallengeStatus, ErrorReason, UserStatus
from ydentifi._errors import (
    CancelledError,
    ConfigurationError,
    deadline_of,
    map_rpc_error,
    undecodable_response_error,
    unknown_code_error,
)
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

# grpc's type information omits aio.EOF, the documented end-of-stream marker.
_EOF = aio.EOF  # type: ignore[attr-defined]


async def _ainvoke(rpc: Callable[..., Any], request: object, timeout: float | None) -> Any:
    """Makes one unary call and returns its response.

    grpc.aio raises ``KeyError`` for a status code it does not name, and
    returns ``None`` in place of a response that does not decode; each
    becomes a status error of the code the synchronous client reports.

    Raises:
        StatusError: The call ended with a gRPC error, with a status code
            gRPC does not name, or with a response that does not decode.
    """
    call = rpc(request, timeout=timeout)
    deadline = deadline_of(timeout)
    try:
        response = await call
    except grpc.RpcError as exc:
        raise map_rpc_error(exc, deadline) from exc.with_traceback(None)
    except KeyError as exc:
        message = await call.details()
        raise unknown_code_error(message) from exc.with_traceback(None)
    finally:
        # The call has ended; its cancellation counts the end on its channel.
        call.cancel()
        del call
    if response is None:
        raise undecodable_response_error()
    return response


class AsyncClient:
    """The asyncio client: the methods of :class:`Client`, as coroutines and async generators.

    It is built inside a coroutine of the event loop that uses it, and is
    shared by the tasks of that loop. Built where no event loop runs, it
    raises :class:`RuntimeError`.
    The streaming methods are async generators, closed when exhausted or by
    :func:`contextlib.aclosing`. A task cancelled during a call raises
    :class:`asyncio.CancelledError`, and so does a call in flight when the
    client is closed.

    Certificate files are read again as for :class:`Client`; the read runs
    in a worker thread (:func:`asyncio.to_thread`), one at a time. A channel
    a renewal replaced stays open for its calls in flight, and is closed
    when the last of them ends.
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
        asyncio.get_running_loop()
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
        self._old_channels: list[aio.Channel] = []
        # The calls in flight on each open channel, counted from the moment
        # the channel's stub is handed out for them.
        self._calls: dict[aio.Channel, int] = {self._channel: 0}
        # The closes of replaced channels, each started when the channel's
        # last call ended.
        self._closing: set[asyncio.Task[None]] = set()
        self._closed = False
        # The close of the client, run once as a task of its own.
        self._close_task: asyncio.Task[None] | None = None
        # Held by the one task that reads the certificate files.
        self._renewing = asyncio.Lock()

    async def close(self) -> None:
        """Closes the client's channels; calls in flight raise :class:`asyncio.CancelledError`.

        The close runs once. Every call of ``close`` waits for it, and a
        cancelled call does not stop it.
        """
        if self._close_task is None:
            self._closed = True
            channels = [self._channel, *self._old_channels]
            self._old_channels.clear()
            self._close_task = asyncio.create_task(self._close(channels))
        await asyncio.shield(self._close_task)

    async def _close(self, channels: list[aio.Channel]) -> None:
        """Closes the channels, then waits for the closes of the replaced channels in progress."""
        for channel in channels:
            await channel.close()
        if self._closing:
            await asyncio.wait(self._closing)

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def create_user(self, *, timeout: float | None = DEFAULT_TIMEOUT) -> str:
        """Creates an anonymous user and returns its opaque ID."""
        request = pb.CreateUserRequest()
        stub = await self._service()
        resp = await _ainvoke(stub.CreateUser, request, timeout)
        return resp.opaque_id

    async def bulk_create_users(
        self,
        count: int,
        idempotency_key: str,
        *,
        timeout: float | None = None,
    ) -> AsyncGenerator[str, None]:
        """Creates up to ``count`` users under an idempotency key and yields their opaque IDs.

        A call again with the same key first yields the users the key already
        created, then creates the rest. When the relying party's user cap is
        reached, the iteration ends with fewer than ``count`` IDs.
        """
        request = pb.BulkCreateUsersRequest(
            count=convert.uint32("count", count),
            idempotency_key=convert.text("idempotency_key", idempotency_key),
        )
        call = (await self._service()).BulkCreateUsers(request, timeout=timeout)
        deadline = deadline_of(timeout)
        try:
            # The summary frame that ends the stream carries no chunk.
            while (frame := await call.read()) is not _EOF:
                if frame is None:
                    raise undecodable_response_error()
                for opaque_id in frame.chunk.opaque_ids:
                    yield opaque_id
        except grpc.RpcError as exc:
            raise map_rpc_error(exc, deadline) from exc.with_traceback(None)
        except KeyError as exc:
            raise unknown_code_error(await call.details()) from exc.with_traceback(None)
        finally:
            call.cancel()
            del call

    async def get_user(self, opaque_id: str, *, timeout: float | None = DEFAULT_TIMEOUT) -> User:
        """Returns one user."""
        request = pb.GetUserRequest(opaque_id=convert.text("opaque_id", opaque_id))
        stub = await self._service()
        resp = await _ainvoke(stub.GetUser, request, timeout)
        return convert.user(resp)

    async def export_users(
        self,
        start_after_id: str = "",
        *,
        timeout: float | None = None,
    ) -> AsyncGenerator[User, None]:
        """Yields every user of the relying party, after ``start_after_id`` when it is given."""
        request = pb.ExportUsersRequest(
            start_after_user_id=convert.text("start_after_id", start_after_id)
        )
        call = (await self._service()).ExportUsers(request, timeout=timeout)
        deadline = deadline_of(timeout)
        try:
            while (page := await call.read()) is not _EOF:
                if page is None:
                    raise undecodable_response_error()
                for u in page.users:
                    yield convert.user(u)
        except grpc.RpcError as exc:
            raise map_rpc_error(exc, deadline) from exc.with_traceback(None)
        except KeyError as exc:
            raise unknown_code_error(await call.details()) from exc.with_traceback(None)
        finally:
            call.cancel()
            del call

    async def update_user_status(
        self,
        opaque_id: str,
        status: UserStatus,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> None:
        """Locks a user (``UserStatus.LOCKED``) or unlocks one (``UserStatus.ACTIVE``)."""
        request = convert.update_user_status_request(opaque_id, status)
        stub = await self._service()
        await _ainvoke(stub.UpdateUserStatus, request, timeout)

    async def delete_user(self, opaque_id: str, *, timeout: float | None = DEFAULT_TIMEOUT) -> None:
        """Deletes a user with the user's devices and challenges; the user's bans stay."""
        request = pb.DeleteUserRequest(opaque_id=convert.text("opaque_id", opaque_id))
        stub = await self._service()
        await _ainvoke(stub.DeleteUser, request, timeout)

    async def unlock_user_request_limits(
        self,
        opaque_id: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> None:
        """Gives a user back every try of every per-user limit."""
        request = pb.UnlockUserRequestLimitsRequest(opaque_id=convert.text("opaque_id", opaque_id))
        stub = await self._service()
        await _ainvoke(stub.UnlockUserRequestLimits, request, timeout)

    async def list_devices_for_user(
        self,
        opaque_id: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> list[Device]:
        """Returns the user's devices in every status: active, inactive and banned."""
        request = pb.ListDevicesForUserRequest(opaque_id=convert.text("opaque_id", opaque_id))
        stub = await self._service()
        resp = await _ainvoke(stub.ListDevicesForUser, request, timeout)
        return [convert.device(d) for d in resp.devices]

    async def revoke_device(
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
        stub = await self._service()
        await _ainvoke(stub.RevokeDevice, request, timeout)

    async def ban_device(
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
        stub = await self._service()
        return (await _ainvoke(stub.BanDevice, request, timeout)).cascaded_device_count

    async def unban_device(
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
        stub = await self._service()
        await _ainvoke(stub.UnbanDevice, request, timeout)

    async def issue_auth_challenge(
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
        stub = await self._service()
        return convert.challenge(
            await _ainvoke(stub.IssueAuthChallenge, request, timeout), req.answer_mode
        )

    async def await_challenge(
        self,
        challenge_id: str,
        *,
        timeout: float | None = None,
    ) -> AsyncGenerator[ChallengeResult, None]:
        """Yields the frames of a challenge until the server ends the stream.

        The first frame is the challenge's state when the stream opens. The
        last frame is the first terminal one (``ChallengeStatus.is_terminal``),
        after which the server ends the stream.
        """
        request = pb.AwaitChallengeRequest(challenge_id=convert.text("challenge_id", challenge_id))
        call = (await self._service()).AwaitChallenge(request, timeout=timeout)
        deadline = deadline_of(timeout)
        try:
            while (frame := await call.read()) is not _EOF:
                if frame is None:
                    raise undecodable_response_error()
                yield convert.challenge_result(frame)
        except grpc.RpcError as exc:
            raise map_rpc_error(exc, deadline) from exc.with_traceback(None)
        except KeyError as exc:
            raise unknown_code_error(await call.details()) from exc.with_traceback(None)
        finally:
            call.cancel()
            del call

    async def list_active_challenges(
        self,
        opaque_id: str,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> list[ActiveChallenge]:
        """Returns the user's open challenges: those pending or delivered, not yet ended."""
        request = pb.ListActiveChallengesRequest(opaque_id=convert.text("opaque_id", opaque_id))
        stub = await self._service()
        resp = await _ainvoke(stub.ListActiveChallenges, request, timeout)
        return [convert.active_challenge(s) for s in resp.challenges]

    async def submit_offline_answer(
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
        stub = await self._service()
        resp = await _ainvoke(stub.SubmitOfflineAnswer, request, timeout)
        return ChallengeStatus(resp.status)

    async def issue_user_totp_enrollment(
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
        stub = await self._service()
        resp = await _ainvoke(stub.IssueUserTotpEnrollment, request, timeout)
        return convert.totp_enrollment(resp)

    async def verify_user_totp(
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
        stub = await self._service()
        return (await _ainvoke(stub.VerifyUserTotp, request, timeout)).valid

    async def issue_enrollment_invite(
        self,
        req: IssueEnrollmentInviteRequest,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> EnrollmentInvite:
        """Issues an invite to enroll a phone, revoking the user's previous invite."""
        request = convert.enrollment_invite_request(req)
        stub = await self._service()
        resp = await _ainvoke(stub.IssueEnrollmentInvite, request, timeout)
        return convert.enrollment_invite(resp)

    async def issue_recovery_invite(
        self,
        req: IssueRecoveryInviteRequest,
        *,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> RecoveryInvite:
        """Revokes every active device of the user and issues an invite to enroll a new phone."""
        request = convert.recovery_invite_request(req)
        stub = await self._service()
        resp = await _ainvoke(stub.IssueRecoveryInvite, request, timeout)
        return convert.recovery_invite(resp)

    async def _service(self) -> pb_grpc.IdentityServiceStub:
        """Returns the stub for one call, first moving to a renewed certificate when one is due.

        The call is counted on its channel from here until it ends, so that a
        channel a renewal replaces is closed after its last call, and never
        between the handing out of its stub and the start of a call. A
        replaced channel that carries no call is closed at once.

        Raises:
            CancelledError: The client is closed.
        """
        certs = self._certs
        if certs is not None and certs.due():
            async with self._renewing:
                if certs.due():
                    pair = await asyncio.to_thread(certs.read)
                    if pair is not None and not self._closed:
                        replaced = self._channel
                        self._channel = self._open(*pair)
                        self._stub = self._stub_on(self._channel)
                        self._calls[self._channel] = 0
                        certs.cert_pem = pair[0]
                        if self._calls[replaced]:
                            self._old_channels.append(replaced)
                        else:
                            del self._calls[replaced]
                            await replaced.close()
        if self._closed:
            raise CancelledError(
                grpc.StatusCode.CANCELLED,
                ErrorReason.UNSPECIFIED,
                "the client is closed",
            )
        self._calls[self._channel] += 1
        return self._stub

    def _ended(self, channel: aio.Channel) -> None:
        """Counts the end of a call on a channel, and closes a replaced channel after its last."""
        self._calls[channel] -= 1
        if channel in self._old_channels and not self._calls[channel]:
            self._old_channels.remove(channel)
            del self._calls[channel]
            task = asyncio.create_task(channel.close())
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

    def _stub_on(self, channel: aio.Channel) -> pb_grpc.IdentityServiceStub:
        """Returns a stub that makes its calls on the channel and counts the end of each."""
        ended = functools.partial(self._ended, channel)
        return pb_grpc.IdentityServiceStub(_CountingChannel(channel, ended))

    def _open(self, cert_pem: bytes, key_pem: bytes) -> aio.Channel:
        """Returns a new channel that presents the certificate."""
        creds = grpc.ssl_channel_credentials(self._ca_pem, key_pem, cert_pem)
        return aio.secure_channel(self._target, creds, options=self._options)


class _CountingChannel:
    """The channel a stub is built on: it gives the stub a channel's methods, counting calls.

    Each call counts its end at its first cancellation, which the client
    makes once the call has ended or is to end: when a unary call returns
    or raises, and when a stream is read to its end, raises, or is closed.
    A call that does not start counts its end at once.
    """

    def __init__(self, channel: aio.Channel, ended: Callable[[], None]) -> None:
        self._channel = channel
        self._ended = ended

    def unary_unary(self, method: str, **kwargs: Any) -> Callable[..., _CountedCall]:
        """Returns the channel's unary method, counting the end of each call."""
        return self._counted(self._channel.unary_unary(method, **kwargs))

    def unary_stream(self, method: str, **kwargs: Any) -> Callable[..., _CountedCall]:
        """Returns the channel's streaming method, counting the end of each call."""
        return self._counted(self._channel.unary_stream(method, **kwargs))

    def _counted(self, rpc: Callable[..., Any]) -> Callable[..., _CountedCall]:
        """Returns a method that starts the calls of ``rpc``, each counted."""

        def call(request: object, *, timeout: float | None) -> _CountedCall:
            try:
                return _CountedCall(rpc(request, timeout=timeout), self._ended)
            except BaseException:
                self._ended()
                raise

        return call


class _CountedCall:
    """A grpc.aio call, whose first cancellation counts the end of the call."""

    def __init__(self, call: Any, ended: Callable[[], None]) -> None:
        self._call = call
        self._ended: Callable[[], None] | None = ended

    def __await__(self) -> Generator[Any, None, Any]:
        return self._call.__await__()

    def read(self) -> Awaitable[Any]:
        """Returns the read of the stream's next message."""
        return self._call.read()

    def details(self) -> Awaitable[str]:
        """Returns the wait for the call's status message."""
        return self._call.details()

    def cancel(self) -> None:
        """Cancels the call, and counts its end the first time."""
        self._call.cancel()
        ended, self._ended = self._ended, None
        if ended is not None:
            ended()
