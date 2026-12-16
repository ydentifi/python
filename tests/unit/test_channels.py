"""The channels a renewal replaces, and the close of the client.

The channels are gRPC's own and carry no call, so that no connection is
attempted: a call is counted on its channel by the handing out of its stub,
and its end by the client's own count of it.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import grpc
import pytest
from grpc import aio

import ydentifi
from tests.unit.support import CA, write_private
from ydentifi._protogen.protos.identity import identity_service_pb2 as pb

_CA = CA()
_ADDR = "auth.example.com:443"


@pytest.fixture(autouse=True)
def _no_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("YDFI_SERVER_ADDR", "YDFI_SERVER_NAME", "YDFI_TLS_CERT_PATH", "YDFI_TLS_KEY_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def pair_files(tmp_path: Path) -> tuple[Path, Path]:
    cert, key = tmp_path / "rp.crt", tmp_path / "rp.key"
    _renew(cert, key)
    return cert, key


def _renew(cert: Path, key: Path) -> None:
    """Writes a new pair to the files, the key first."""
    cert_pem, key_pem = _CA.issue()
    write_private(key, key_pem)
    write_private(cert, cert_pem)


def _closed(channel: grpc.Channel) -> bool:
    """Returns whether a channel is closed, without a connection attempt."""
    try:
        channel._channel.check_connectivity_state(False)  # type: ignore[attr-defined]
    except ValueError:
        return True
    return False


def _aio_closed(channel: aio.Channel) -> bool:
    """Returns whether a grpc.aio channel is closed, without a connection attempt."""
    return channel.get_state(try_to_connect=False) is grpc.ChannelConnectivity.SHUTDOWN


def _renewing_client(cert: Path, key: Path) -> ydentifi.Client:
    client = ydentifi.Client(server_addr=_ADDR, cert_path=cert, key_path=key, ca_pem=_CA.pem)
    assert client._certs is not None
    client._certs.interval = 0
    return client


def _renewing_async_client(cert: Path, key: Path) -> ydentifi.AsyncClient:
    client = ydentifi.AsyncClient(server_addr=_ADDR, cert_path=cert, key_path=key, ca_pem=_CA.pem)
    assert client._certs is not None
    client._certs.interval = 0
    return client


def test_sdk_con_002_a_replaced_channel_is_closed_after_its_last_call(
    pair_files: tuple[Path, Path],
) -> None:
    cert, key = pair_files
    with _renewing_client(cert, key) as client:
        client._service()
        first = client._channel
        _renew(cert, key)
        client._service()
        second = client._channel
        assert second is not first, "the new pair was not used"
        assert not _closed(first), "the replaced channel was closed under its call"
        client._ended(first)
        assert _closed(first), "the replaced channel outlived its last call"
        assert client._old_channels == []
        assert first not in client._calls
        # A channel that carries no call when it is replaced is closed at once.
        client._ended(second)
        _renew(cert, key)
        client._service()
        assert _closed(second)
        assert not _closed(client._channel)
    assert _closed(client._channel)


def test_a_closed_client_hands_out_no_stub_and_reads_no_files(
    pair_files: tuple[Path, Path],
) -> None:
    """A call after close() is refused before a renewal due is read, so no channel is opened."""
    cert, key = pair_files
    client = _renewing_client(cert, key)
    channel = client._channel
    client.close()
    _renew(cert, key)
    with pytest.raises(ydentifi.CancelledError):
        client._service()
    assert client._channel is channel
    assert client._calls == {channel: 0}


def test_sdk_con_002_close_closes_a_replaced_channel_that_still_carries_calls(
    pair_files: tuple[Path, Path],
) -> None:
    cert, key = pair_files
    client = _renewing_client(cert, key)
    client._service()
    first = client._channel
    _renew(cert, key)
    client._service()
    client.close()
    assert _closed(first)
    assert _closed(client._channel)
    # The call's end, after the close, closes nothing again.
    client._ended(first)
    assert client._old_channels == []


def test_sdk_con_002_a_call_that_does_not_start_ends_its_count() -> None:
    """A call given its stub before close() starts after it, on the closed channel."""
    cert_pem, key_pem = _CA.issue()
    client = ydentifi.Client(server_addr=_ADDR, cert_pem=cert_pem, key_pem=key_pem, ca_pem=_CA.pem)
    channel = client._channel
    unary, stream = client._service(), client._service()
    assert client._calls == {channel: 2}
    client.close()
    with pytest.raises(ValueError, match=r"[Cc]losed"):
        unary.CreateUser(pb.CreateUserRequest(), timeout=None)
    with pytest.raises(ValueError, match=r"[Cc]losed"):
        stream.ExportUsers(pb.ExportUsersRequest(), timeout=None)
    assert client._calls == {channel: 0}


def test_sdk_con_002_the_end_of_a_call_is_counted_on_a_thread_that_holds_the_lock() -> None:
    """The garbage collector closes a stream left in a reference cycle on any thread.

    That thread may hold the client's lock. The end is counted here on a
    thread of its own, so that a deadlock fails the test instead of hanging it.
    """
    cert_pem, key_pem = _CA.issue()
    client = ydentifi.Client(server_addr=_ADDR, cert_pem=cert_pem, key_pem=key_pem, ca_pem=_CA.pem)
    channel = client._channel
    client._service()
    ended = threading.Event()

    def end_under_the_lock() -> None:
        with client._lock:
            client._ended(channel)
        ended.set()

    threading.Thread(target=end_under_the_lock, daemon=True).start()
    assert ended.wait(5), "the end of a call on a thread that holds the lock deadlocked"
    assert client._calls == {channel: 0}
    client.close()


def test_sdk_con_006_every_concurrent_close_returns_after_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The close of the channel is held until the second close has started."""
    cert_pem, key_pem = _CA.issue()
    client = ydentifi.Client(server_addr=_ADDR, cert_pem=cert_pem, key_pem=key_pem, ca_pem=_CA.pem)
    channel = client._channel
    entered, release = threading.Event(), threading.Event()
    close_channel = channel.close

    def held_close() -> None:
        entered.set()
        release.wait(5)
        close_channel()

    monkeypatch.setattr(channel, "close", held_close)
    first = threading.Thread(target=client.close, daemon=True)
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=client.close, daemon=True)
    second.start()
    second.join(0.2)
    assert second.is_alive(), "a second close returned before the close had finished"
    release.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive()
    assert not second.is_alive()
    assert _closed(channel)


async def test_async_sdk_con_002_a_replaced_channel_is_closed_after_its_last_call(
    pair_files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cert, key = pair_files
    async with _renewing_async_client(cert, key) as client:
        await client._service()
        first = client._channel
        graces = _record_graces(first, monkeypatch)
        _renew(cert, key)
        await client._service()
        second = client._channel
        assert second is not first, "the new pair was not used"
        assert not _aio_closed(first), "the replaced channel was closed under its call"
        client._ended(first)
        await asyncio.wait(client._closing)
        assert _aio_closed(first), "the replaced channel outlived its last call"
        assert graces == [None], f"grace periods {graces}; want none"
        assert client._old_channels == []
        assert first not in client._calls
        # A channel that carries no call when it is replaced is closed at once.
        client._ended(second)
        _renew(cert, key)
        await client._service()
        assert _aio_closed(second)
        assert not _aio_closed(client._channel)
    assert _aio_closed(client._channel)


async def test_async_sdk_con_006_close_closes_a_replaced_channel_that_still_carries_calls(
    pair_files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cert, key = pair_files
    client = _renewing_async_client(cert, key)
    await client._service()
    first = client._channel
    graces = _record_graces(first, monkeypatch)
    _renew(cert, key)
    await client._service()
    await asyncio.wait_for(client.close(), 1)
    assert _aio_closed(first), "a replaced channel outlived the client"
    assert graces == [None], f"grace periods {graces}; want none"
    assert _aio_closed(client._channel)
    client._ended(first)
    assert client._closing == set()


async def test_async_sdk_con_002_a_call_that_does_not_start_ends_its_count() -> None:
    """A call given its stub before close() starts after it; grpc.aio refuses it."""
    cert_pem, key_pem = _CA.issue()
    client = ydentifi.AsyncClient(
        server_addr=_ADDR, cert_pem=cert_pem, key_pem=key_pem, ca_pem=_CA.pem
    )
    channel = client._channel
    unary, stream = await client._service(), await client._service()
    assert client._calls == {channel: 2}
    await client.close()
    with pytest.raises(Exception, match="Channel is closed"):
        unary.CreateUser(pb.CreateUserRequest(), timeout=None)
    with pytest.raises(Exception, match="Channel is closed"):
        stream.ExportUsers(pb.ExportUsersRequest(), timeout=None)
    assert client._calls == {channel: 0}


def _hold_close(
    channel: aio.Channel, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, asyncio.Event]:
    """Holds the channel's close until the second event is set; the first is set at its start."""
    entered, release = asyncio.Event(), asyncio.Event()
    close_channel = channel.close

    async def held_close(grace: float | None = None) -> None:
        entered.set()
        await release.wait()
        await close_channel(grace)

    monkeypatch.setattr(channel, "close", held_close)
    return entered, release


def _record_graces(channel: aio.Channel, monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """Returns the grace periods passed to the channel's own close."""
    graces: list[float | None] = []
    close_channel = channel.close

    async def recorded_close(grace: float | None = None) -> None:
        graces.append(grace)
        await close_channel(grace)

    monkeypatch.setattr(channel, "close", recorded_close)
    return graces


async def test_async_sdk_con_006_a_cancelled_close_still_closes_every_channel(
    pair_files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cert, key = pair_files
    client = _renewing_async_client(cert, key)
    await client._service()
    first = client._channel
    _renew(cert, key)
    await client._service()
    entered, release = _hold_close(client._channel, monkeypatch)
    closing = asyncio.create_task(client.close())
    await entered.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    release.set()
    await asyncio.wait_for(client.close(), 1)
    assert _aio_closed(client._channel), "a cancelled close left the channel open"
    assert _aio_closed(first), "a cancelled close left a replaced channel open"


async def test_async_sdk_con_006_every_concurrent_close_returns_after_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert_pem, key_pem = _CA.issue()
    client = ydentifi.AsyncClient(
        server_addr=_ADDR, cert_pem=cert_pem, key_pem=key_pem, ca_pem=_CA.pem
    )
    channel = client._channel
    entered, release = _hold_close(channel, monkeypatch)
    closes = [asyncio.create_task(client.close()) for _ in range(3)]
    await entered.wait()
    await asyncio.sleep(0.05)
    assert not any(close.done() for close in closes), "a close returned before the close"
    release.set()
    await asyncio.wait_for(asyncio.gather(*closes), 1)
    assert _aio_closed(channel)
