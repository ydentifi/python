"""The configuration rules: arguments, the environment, files and channel options."""

from __future__ import annotations

import datetime as dt
import logging
import os
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ed448, ed25519

import ydentifi
from tests.unit.support import CA, write_private
from ydentifi import _cert_files
from ydentifi._cert_files import CertFiles
from ydentifi._config import resolve, verification_name

_CA = CA()
_CERT, _KEY = _CA.issue()
_ENV = (
    "YDFI_SERVER_ADDR",
    "YDFI_SERVER_NAME",
    "YDFI_TLS_CERT_PATH",
    "YDFI_TLS_KEY_PATH",
    "YDFI_TLS_CA_PATH",
)


@pytest.fixture(autouse=True)
def _no_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def files(tmp_path: Path) -> dict[str, str]:
    """The certificate, its key and the CA as files."""
    paths = {
        "cert_path": tmp_path / "rp.crt",
        "key_path": tmp_path / "rp.key",
        "ca_path": tmp_path / "ca.crt",
    }
    write_private(paths["cert_path"], _CERT)
    write_private(paths["key_path"], _KEY)
    write_private(paths["ca_path"], _CA.pem)
    return {k: str(v) for k, v in paths.items()}


def test_the_arguments_give_the_whole_configuration(files: dict[str, str]) -> None:
    cfg = resolve(
        server_addr="auth.example.com:443",
        cert_path=files["cert_path"],
        key_path=files["key_path"],
        ca_path=files["ca_path"],
    )
    assert cfg.target == "dns:///auth.example.com:443"
    assert (cfg.cert_pem, cfg.key_pem, cfg.ca_pem) == (_CERT, _KEY, _CA.pem)
    assert (cfg.cert_path, cfg.key_path) == (files["cert_path"], files["key_path"])


def test_a_path_may_be_a_pathlike(files: dict[str, str]) -> None:
    cfg = resolve(
        server_addr="auth.example.com:443",
        cert_path=Path(files["cert_path"]),
        key_path=Path(files["key_path"]),
        ca_path=Path(files["ca_path"]),
    )
    assert (cfg.cert_pem, cfg.key_pem, cfg.ca_pem) == (_CERT, _KEY, _CA.pem)
    assert (cfg.cert_path, cfg.key_path) == (files["cert_path"], files["key_path"])


def test_the_environment_gives_what_the_arguments_leave_out(
    files: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YDFI_SERVER_ADDR", "10.0.0.5:443")
    monkeypatch.setenv("YDFI_SERVER_NAME", "auth.example.com")
    monkeypatch.setenv("YDFI_TLS_CERT_PATH", files["cert_path"])
    monkeypatch.setenv("YDFI_TLS_KEY_PATH", files["key_path"])
    monkeypatch.setenv("YDFI_TLS_CA_PATH", files["ca_path"])
    cfg = resolve()
    assert cfg.target == "dns:///10.0.0.5:443"
    assert ("grpc.ssl_target_name_override", "auth.example.com") in cfg.options
    assert (cfg.cert_pem, cfg.key_pem, cfg.ca_pem) == (_CERT, _KEY, _CA.pem)


def test_the_server_name_argument_wins_over_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The arguments give the configuration; the environment supplies only what they leave out."""
    monkeypatch.setenv("YDFI_SERVER_NAME", "env.example.com")
    cfg = resolve(
        server_addr="10.0.0.5:443",
        server_name="arg.example.com",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
    )
    assert ("grpc.ssl_target_name_override", "arg.example.com") in cfg.options
    assert ("grpc.ssl_target_name_override", "env.example.com") not in cfg.options


def test_an_argument_wins_over_files_the_environment_names_that_cannot_be_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YDFI_SERVER_ADDR", "127.0.0.1:1")
    monkeypatch.setenv("YDFI_TLS_CERT_PATH", str(tmp_path / "missing.crt"))
    monkeypatch.setenv("YDFI_TLS_KEY_PATH", str(tmp_path / "missing.key"))
    monkeypatch.setenv("YDFI_TLS_CA_PATH", str(tmp_path / "missing-ca.crt"))
    cfg = resolve(server_addr="auth.example.com:443", cert_pem=_CERT, key_pem=_KEY, ca_pem=_CA.pem)
    assert cfg.target == "dns:///auth.example.com:443"
    assert (cfg.cert_path, cfg.key_path, cfg.ca_pem) == ("", "", _CA.pem)


def test_without_a_ca_bundle_the_client_is_refused() -> None:
    with pytest.raises(ydentifi.ConfigurationError, match="CA bundle"):
        resolve(server_addr="auth.example.com", cert_pem=_CERT, key_pem=_KEY)


@pytest.mark.parametrize("given", ["cert_path", "cert_pem"])
async def test_sdk_006_a_certificate_without_its_key_is_refused(
    given: str, files: dict[str, str]
) -> None:
    kwargs: dict[str, object] = {given: files["cert_path"] if given == "cert_path" else _CERT}
    with pytest.raises(ydentifi.ConfigurationError, match="together"):
        ydentifi.Client(server_addr="auth.example.com:443", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ydentifi.ConfigurationError, match="together"):
        ydentifi.AsyncClient(server_addr="auth.example.com:443", **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("given", ["key_path", "key_pem"])
async def test_sdk_cfg_003_a_key_without_its_certificate_is_ignored(
    given: str, files: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The certificate is absent: none from the environment is refused, both are used."""
    kwargs: dict[str, object] = {given: files["key_path"] if given == "key_path" else _KEY}
    with pytest.raises(ydentifi.ConfigurationError, match="no client certificate"):
        ydentifi.Client(server_addr="auth.example.com:443", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ydentifi.ConfigurationError, match="no client certificate"):
        ydentifi.AsyncClient(server_addr="auth.example.com:443", **kwargs)  # type: ignore[arg-type]
    monkeypatch.setenv("YDFI_TLS_CERT_PATH", files["cert_path"])
    monkeypatch.setenv("YDFI_TLS_KEY_PATH", files["key_path"])
    cfg = resolve(
        server_addr="auth.example.com:443",
        ca_pem=_CA.pem,
        **kwargs,  # type: ignore[arg-type]
    )
    assert (cfg.cert_pem, cfg.key_pem) == (_CERT, _KEY)


@pytest.mark.parametrize("unset", ["YDFI_TLS_CERT_PATH", "YDFI_TLS_KEY_PATH"])
def test_sdk_cfg_003_the_certificate_variables_are_used_together(
    unset: str, files: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("YDFI_TLS_CERT_PATH", files["cert_path"])
    monkeypatch.setenv("YDFI_TLS_KEY_PATH", files["key_path"])
    monkeypatch.setenv(unset, "")
    with pytest.raises(ydentifi.ConfigurationError, match="no client certificate"):
        resolve(server_addr="auth.example.com:443", ca_pem=_CA.pem)


@pytest.mark.parametrize(
    ("given", "missing"),
    [("YDFI_TLS_CERT_PATH", "YDFI_TLS_KEY_PATH"), ("YDFI_TLS_KEY_PATH", "YDFI_TLS_CERT_PATH")],
)
def test_one_certificate_variable_alone_names_the_other(
    given: str, missing: str, files: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(given, files["cert_path"])
    monkeypatch.setenv(missing, "")
    with pytest.raises(ydentifi.ConfigurationError) as raised:
        resolve(server_addr="auth.example.com:443", ca_pem=_CA.pem)
    assert str(raised.value) == (
        f"no client certificate: {given} is set without {missing}; the two are used together"
    )


def test_sdk_cfg_003_an_empty_path_is_not_given(
    files: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("YDFI_TLS_CERT_PATH", files["cert_path"])
    monkeypatch.setenv("YDFI_TLS_KEY_PATH", files["key_path"])
    monkeypatch.setenv("YDFI_TLS_CA_PATH", files["ca_path"])
    cfg = resolve(server_addr="auth.example.com:443", cert_path="", key_path="", ca_path="")
    assert (cfg.cert_pem, cfg.key_pem, cfg.ca_pem) == (_CERT, _KEY, _CA.pem)
    # An empty path beside PEM is not the material given twice.
    cfg = resolve(
        server_addr="auth.example.com:443",
        cert_path="",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_path="",
        ca_pem=_CA.pem,
    )
    assert (cfg.cert_path, cfg.ca_pem) == ("", _CA.pem)


@pytest.mark.parametrize(
    ("kwargs", "env"),
    [
        ({"server_addr": "not an address"}, {}),
        ({}, {}),
        ({}, {"YDFI_SERVER_ADDR": "not an address"}),
    ],
    ids=["a bad address", "no address", "a bad address from the environment"],
)
@pytest.mark.parametrize(
    "twice",
    [
        {"cert_path": "/nonexistent/rp.crt", "cert_pem": b"cert"},
        {"ca_path": "/nonexistent/ca.crt", "ca_pem": b"ca"},
    ],
    ids=["the certificate", "the CA bundle"],
)
def test_sdk_cfg_005_the_material_given_twice_is_the_first_check(
    kwargs: dict[str, object],
    env: dict[str, str],
    twice: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ydentifi.ConfigurationError, match="both"):
        resolve(**kwargs, **twice)  # type: ignore[arg-type]


def test_sdk_cfg_007_the_pair_is_parsed_before_the_ca_bundle_is_sought() -> None:
    with pytest.raises(ydentifi.ConfigurationError, match="client certificate"):
        resolve(server_addr="auth.example.com:443", cert_pem=b"not a pem", key_pem=_KEY)


def test_sdk_007_the_same_material_twice(files: dict[str, str]) -> None:
    # A keyword argument given twice is refused by Python itself, so the
    # material given twice is a certificate and a CA bundle, each by file and
    # as bytes.
    with pytest.raises(ydentifi.ConfigurationError, match="both"):
        ydentifi.Client(
            server_addr="auth.example.com:443",
            cert_path=files["cert_path"],
            key_path=files["key_path"],
            cert_pem=_CERT,
            key_pem=_KEY,
        )
    with pytest.raises(ydentifi.ConfigurationError, match="both"):
        ydentifi.Client(
            server_addr="auth.example.com:443",
            cert_pem=_CERT,
            key_pem=_KEY,
            ca_path=files["ca_path"],
            ca_pem=_CA.pem,
        )


def test_sdk_008_an_unreadable_file_is_named_by_its_base_name_only(tmp_path: Path) -> None:
    missing = tmp_path / "secret-dir" / "rp.crt"
    with pytest.raises(ydentifi.ConfigurationError) as refused:
        resolve(server_addr="auth.example.com:443", cert_path=str(missing), key_path=str(missing))
    assert "rp.crt" in str(refused.value)
    assert "secret-dir" not in str(refused.value)
    # The OSError, which names the directory, is not chained.
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__


def test_sdk_cfg_016_the_channel_options_cannot_replace_the_clients_own() -> None:
    cfg = resolve(
        server_addr="Auth.Example.com:443",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
        keepalive_time_seconds=20,
        keepalive_timeout_seconds=5,
        channel_options=[
            ("grpc.primary_user_agent", "other/1"),
            ("grpc.ssl_target_name_override", "other"),
            ("grpc.default_authority", "other"),
            ("grpc.service_config_disable_resolution", 0),
            ("grpc.ssl_session_cache", 1),
            ("grpc.keepalive_time_ms", 1_000),
            ("grpc.keepalive_timeout_ms", 1_000),
            ("grpc.max_send_message_length", 1),
        ],
    )
    assert cfg.options == [
        ("grpc.primary_user_agent", f"ydentifi-python/{ydentifi.__version__}"),
        ("grpc.ssl_target_name_override", "auth.example.com"),
        ("grpc.service_config_disable_resolution", 1),
        ("grpc.keepalive_time_ms", 20_000),
        ("grpc.keepalive_timeout_ms", 5_000),
        ("grpc.max_send_message_length", 1),
    ]


def test_sdk_cfg_016_a_keepalive_option_applies_when_no_keepalive_argument_is_given() -> None:
    cfg = resolve(
        server_addr="auth.example.com",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
        channel_options=[("grpc.keepalive_time_ms", 300_000)],
    )
    assert cfg.options[-1] == ("grpc.keepalive_time_ms", 300_000)


@pytest.mark.parametrize(
    "channel_options",
    [
        [("grpc.max_send_message_length",)],
        [1],
        [("a", 1, 2)],
        ["ab"],
        [["grpc.max_send_message_length", 1]],
    ],
)
def test_sdk_cfg_016_channel_options_that_are_not_pairs_are_refused(
    channel_options: list[object],
) -> None:
    with pytest.raises(ydentifi.ConfigurationError, match="channel_options"):
        resolve(
            server_addr="auth.example.com",
            cert_pem=_CERT,
            key_pem=_KEY,
            ca_pem=_CA.pem,
            channel_options=channel_options,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "channel_options",
    [5, [([1], 2)]],
    ids=["not a sequence", "a name that cannot be looked up"],
)
def test_sdk_cfg_016_channel_options_that_cannot_be_read_are_refused(
    channel_options: object,
) -> None:
    with pytest.raises(ydentifi.ConfigurationError, match="channel_options"):
        resolve(
            server_addr="auth.example.com",
            cert_pem=_CERT,
            key_pem=_KEY,
            ca_pem=_CA.pem,
            channel_options=channel_options,  # type: ignore[arg-type]
        )


async def test_sdk_cfg_016_a_channel_option_grpc_refuses_is_a_configuration_error() -> None:
    kwargs: dict[str, object] = {
        "server_addr": "auth.example.com",
        "cert_pem": _CERT,
        "key_pem": _KEY,
        "ca_pem": _CA.pem,
        "channel_options": [("grpc.max_send_message_length", None)],
    }
    with pytest.raises(ydentifi.ConfigurationError, match="gRPC refused the channel options"):
        ydentifi.Client(**kwargs)  # type: ignore[arg-type]
    with pytest.raises(ydentifi.ConfigurationError, match="gRPC refused the channel options"):
        ydentifi.AsyncClient(**kwargs)  # type: ignore[arg-type]


def test_the_channel_options_may_be_any_sequence() -> None:
    cfg = resolve(
        server_addr="auth.example.com",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
        channel_options=(("grpc.max_send_message_length", 1),),
    )
    assert cfg.options[-1] == ("grpc.max_send_message_length", 1)


@pytest.mark.parametrize(
    ("argument", "seconds"),
    [
        *[
            (argument, seconds)
            for argument in ("keepalive_time_seconds", "keepalive_timeout_seconds")
            for seconds in ("20", 0.5, True)
        ],
        ("keepalive_timeout_seconds", -1),
        ("keepalive_time_seconds", 2_147_484),
        ("keepalive_timeout_seconds", 2_147_484),
    ],
)
def test_a_keepalive_is_a_whole_number_of_seconds(argument: str, seconds: object) -> None:
    with pytest.raises(ydentifi.ConfigurationError, match=argument):
        resolve(
            server_addr="auth.example.com",
            cert_pem=_CERT,
            key_pem=_KEY,
            ca_pem=_CA.pem,
            **{argument: seconds},  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("argument", "seconds", "option"),
    [
        ("keepalive_time_seconds", -1, ("grpc.keepalive_time_ms", 10_000)),
        ("keepalive_time_seconds", 0, ("grpc.keepalive_time_ms", 10_000)),
        ("keepalive_time_seconds", 9, ("grpc.keepalive_time_ms", 10_000)),
        ("keepalive_time_seconds", 10, ("grpc.keepalive_time_ms", 10_000)),
        ("keepalive_time_seconds", 300, ("grpc.keepalive_time_ms", 300_000)),
        ("keepalive_timeout_seconds", 0, ("grpc.keepalive_timeout_ms", 20_000)),
        ("keepalive_timeout_seconds", 1, ("grpc.keepalive_timeout_ms", 1_000)),
        ("keepalive_time_seconds", 2_147_483, ("grpc.keepalive_time_ms", 2_147_483_000)),
        ("keepalive_timeout_seconds", 2_147_483, ("grpc.keepalive_timeout_ms", 2_147_483_000)),
    ],
)
def test_sdk_con_005_an_interval_below_10_seconds_is_raised_and_a_wait_of_0_is_20_seconds(
    argument: str, seconds: int, option: tuple[str, int]
) -> None:
    cfg = resolve(
        server_addr="auth.example.com",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
        **{argument: seconds},  # type: ignore[arg-type]
    )
    assert cfg.options[-1] == option


def test_the_user_agent_can_be_replaced() -> None:
    cfg = resolve(
        server_addr="auth.example.com",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
        user_agent="rp/1",
    )
    assert cfg.options[0] == ("grpc.primary_user_agent", "rp/1")


def test_sdk_out_002_an_empty_user_agent_selects_the_default() -> None:
    cfg = resolve(
        server_addr="auth.example.com", cert_pem=_CERT, key_pem=_KEY, ca_pem=_CA.pem, user_agent=""
    )
    assert cfg.options[0] == ("grpc.primary_user_agent", f"ydentifi-python/{ydentifi.__version__}")


def test_sdk_out_002_a_user_agent_of_visible_ascii_and_spaces_is_kept() -> None:
    every = "".join(chr(c) for c in range(0x20, 0x7F))
    cfg = resolve(
        server_addr="auth.example.com",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
        user_agent=every,
    )
    assert cfg.options[0] == ("grpc.primary_user_agent", every)


@pytest.mark.parametrize("char", [0x00, 0x09, 0x0A, 0x1F, 0x7F, 0x80, 0xE9, 0x2028])
def test_sdk_out_002_a_user_agent_outside_u0020_to_u007e_is_refused(char: int) -> None:
    with pytest.raises(ydentifi.ConfigurationError, match="user agent"):
        resolve(
            server_addr="auth.example.com",
            cert_pem=_CERT,
            key_pem=_KEY,
            ca_pem=_CA.pem,
            user_agent="rp/1" + chr(char),
        )


def test_sdk_out_002_the_user_agent_is_checked_after_the_ca_bundle() -> None:
    with pytest.raises(ydentifi.ConfigurationError, match="no CA bundle"):
        resolve(
            server_addr="auth.example.com", cert_pem=_CERT, key_pem=_KEY, user_agent="rp/1" + chr(0)
        )


def test_the_key_is_left_out_of_the_configurations_repr() -> None:
    cfg = resolve(server_addr="auth.example.com", cert_pem=_CERT, key_pem=_KEY, ca_pem=_CA.pem)
    assert "PRIVATE KEY" not in repr(cfg)


def test_sdk_cfg_009_an_ed25519_leaf_is_accepted() -> None:
    cert, key = _CA.issue(key=ed25519.Ed25519PrivateKey.generate())
    resolve(server_addr="auth.example.com", cert_pem=cert, key_pem=key, ca_pem=_CA.pem)


def _old_type(pem: bytes) -> bytes:
    """Returns the PEM text with each CERTIFICATE block typed X509 CERTIFICATE."""
    return pem.replace(b"BEGIN CERTIFICATE", b"BEGIN X509 CERTIFICATE").replace(
        b"END CERTIFICATE", b"END X509 CERTIFICATE"
    )


def test_sdk_cfg_009_and_010_a_block_of_another_type_is_not_a_certificate() -> None:
    with pytest.raises(ydentifi.ConfigurationError, match=r"^client certificate: no PEM block"):
        resolve(
            server_addr="auth.example.com",
            cert_pem=_old_type(_CERT),
            key_pem=_KEY,
            ca_pem=_CA.pem,
        )
    with pytest.raises(ydentifi.ConfigurationError, match=r"^CA bundle: no PEM block"):
        resolve(
            server_addr="auth.example.com",
            cert_pem=_CERT,
            key_pem=_KEY,
            ca_pem=_old_type(_CA.pem),
        )
    # A block of another type before the leaf is skipped, and gRPC is not given it.
    other, _ = _CA.issue()
    cfg = resolve(
        server_addr="auth.example.com",
        cert_pem=_old_type(other) + _CERT,
        key_pem=_KEY,
        ca_pem=_old_type(other) + _CA.pem,
    )
    assert b"X509" not in cfg.cert_pem
    assert b"X509" not in cfg.ca_pem


def test_sdk_cfg_009_a_read_of_the_files_skips_a_block_of_another_type(tmp_path: Path) -> None:
    cert, key = tmp_path / "rp.crt", tmp_path / "rp.key"
    other, _ = _CA.issue()
    cert_pem, key_pem = _CA.issue()
    write_private(key, key_pem)
    write_private(cert, _old_type(other) + cert_pem)
    pair = CertFiles(str(cert), str(key), _CERT).read()
    assert pair is not None, "the pair was refused"
    assert b"X509" not in pair[0]


def test_sdk_cfg_009_a_leaf_whose_key_is_not_rsa_ecdsa_or_ed25519_is_refused() -> None:
    cert, key = _CA.issue(key=ed448.Ed448PrivateKey.generate())
    with pytest.raises(ydentifi.ConfigurationError, match="not RSA, ECDSA or Ed25519"):
        resolve(server_addr="auth.example.com", cert_pem=cert, key_pem=key, ca_pem=_CA.pem)


# --- the address and the server name -----------------------------------------

_WHITE_SPACE = [
    *range(0x09, 0x0E),
    0x20,
    0x85,
    0xA0,
    0x1680,
    *range(0x2000, 0x200B),
    0x2028,
    0x2029,
    0x202F,
    0x205F,
    0x3000,
]


@pytest.mark.parametrize("char", _WHITE_SPACE, ids=hex)
def test_sdk_adr_001_white_space_in_the_address_is_refused(char: int) -> None:
    with pytest.raises(ydentifi.ConfigurationError):
        verification_name(f"auth{chr(char)}.example.com:443", "")


@pytest.mark.parametrize("char", [0x1C, 0x1D, 0x1E, 0x1F, 0x200B], ids=hex)
def test_sdk_adr_001_characters_without_the_white_space_property_are_kept(char: int) -> None:
    host = f"auth{chr(char)}.example.com"
    assert verification_name(f"{host}:443", "") == host


@pytest.mark.parametrize("zone", ["eth0", "1", "a%b", "a:b"])
def test_sdk_adr_002_a_zone_is_any_text_of_one_or_more_characters(zone: str) -> None:
    assert verification_name(f"[fe80::1%{zone}]:443", "auth.example.com") == "auth.example.com"


def test_sdk_adr_002_an_empty_zone_is_refused() -> None:
    with pytest.raises(ydentifi.ConfigurationError):
        verification_name("[fe80::1%]:443", "auth.example.com")


def test_sdk_adr_003_a_port_longer_than_int_reads_is_still_checked() -> None:
    """Python's int() refuses a string of more than 4,300 digits, leading zeros included."""
    assert verification_name(f"auth.example.com:{'0' * 5000}443", "") == "auth.example.com"
    for port in ("0" * 5000, "0" * 5000 + "65536", "1" * 5000):
        with pytest.raises(ydentifi.ConfigurationError):
            verification_name(f"auth.example.com:{port}", "")


def test_sdk_adr_005_the_host_is_lowered_by_the_simple_lowercase_mapping() -> None:
    # U+0130's full mapping is two characters; its simple mapping is "i".
    assert verification_name(f"{chr(0x130)}x.example:443", "") == "ix.example"
    # A capital sigma that ends a word has the final form under the full
    # mapping only.
    assert verification_name(f"{chr(0x391)}{chr(0x3A3)}:443", "") == chr(0x3B1) + chr(0x3C3)


def test_sdk_adr_008_the_server_name_from_the_environment_is_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YDFI_SERVER_NAME", "auth.example.com:443")
    with pytest.raises(ydentifi.ConfigurationError, match="server name"):
        resolve(server_addr="10.0.0.5:443", cert_pem=_CERT, key_pem=_KEY, ca_pem=_CA.pem)


def test_sdk_adr_008_the_server_name_is_kept_as_given() -> None:
    cfg = resolve(
        server_addr="auth.example.com:443",
        server_name="Other.Example.",
        cert_pem=_CERT,
        key_pem=_KEY,
        ca_pem=_CA.pem,
    )
    assert ("grpc.ssl_target_name_override", "Other.Example.") in cfg.options


# --- certificate files -------------------------------------------------------


@pytest.fixture
def cert_files(tmp_path: Path) -> CertFiles:
    write_private(tmp_path / "rp.crt", _CERT)
    write_private(tmp_path / "rp.key", _KEY)
    return CertFiles(str(tmp_path / "rp.crt"), str(tmp_path / "rp.key"), _CERT)


def _replace(certs: CertFiles, cert_pem: bytes, key_pem: bytes) -> None:
    write_private(Path(certs.key_path), key_pem)
    write_private(Path(certs.cert_path), cert_pem)


def test_the_files_are_read_once_an_interval(cert_files: CertFiles) -> None:
    assert cert_files.interval == 60.0, "the README states once a minute"
    assert not cert_files.due()
    cert_files.interval = 0
    assert cert_files.due()


class _StoppedClock:
    """A monotonic clock that reads the time it is set to."""

    def __init__(self, now: float) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


def test_a_read_is_due_once_the_whole_interval_has_passed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _StoppedClock(1000.0)
    monkeypatch.setattr(_cert_files, "time", clock)
    certs = CertFiles(str(tmp_path / "rp.crt"), str(tmp_path / "rp.key"), _CERT)
    clock.now = 1000.0 + _cert_files.CHECK_INTERVAL - 0.001
    assert not certs.due()
    clock.now = 1000.0 + _cert_files.CHECK_INTERVAL
    assert certs.due()


def test_relative_paths_name_the_same_files_after_a_change_of_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files, elsewhere = tmp_path / "files", tmp_path / "elsewhere"
    files.mkdir()
    elsewhere.mkdir()
    write_private(files / "rp.crt", _CERT)
    write_private(files / "rp.key", _KEY)
    monkeypatch.chdir(files)
    certs = CertFiles("rp.crt", "rp.key", _CERT)
    monkeypatch.chdir(elsewhere)
    pair = _CA.issue()
    write_private(files / "rp.key", pair[1])
    write_private(files / "rp.crt", pair[0])
    assert certs.read() == pair


def test_unchanged_files_hold_no_renewal(cert_files: CertFiles) -> None:
    assert cert_files.read() is None


def test_a_new_pair_inside_its_dates_is_a_renewal(cert_files: CertFiles) -> None:
    pair = _CA.issue()
    _replace(cert_files, *pair)
    assert cert_files.read() == pair


@pytest.mark.parametrize(
    "dates",
    [
        {"not_before": dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)},
        {
            "not_before": dt.datetime.now(dt.UTC) - dt.timedelta(hours=2),
            "not_after": dt.datetime.now(dt.UTC) - dt.timedelta(hours=1),
        },
    ],
    ids=["not yet valid", "expired"],
)
def test_a_pair_outside_its_dates_is_logged_and_not_used(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
    dates: dict[str, dt.datetime],
) -> None:
    if "not_after" not in dates:
        dates["not_after"] = dates["not_before"] + dt.timedelta(hours=1)
    _replace(cert_files, *_CA.issue(not_before=dates["not_before"], not_after=dates["not_after"]))
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        assert cert_files.read() is None
    assert "rp.crt is valid from" in caplog.text


def test_a_pair_that_does_not_match_is_logged_and_not_used(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    new_cert, _ = _CA.issue()
    _replace(cert_files, new_cert, _KEY)
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        assert cert_files.read() is None
    assert "the private key is not the certificate's" in caplog.text


def test_a_file_that_cannot_be_read_is_logged_by_its_base_name(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    Path(cert_files.cert_path).unlink()
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        assert cert_files.read() is None
    assert "read rp.crt:" in caplog.text
    assert str(Path(cert_files.cert_path).parent) not in caplog.text


def test_sdk_033_the_same_certificate_in_another_encoding_is_no_new_pair(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    encodings = {
        "CRLF line breaks": _CERT.replace(b"\n", b"\r\n"),
        "text before the PEM block": b"subject=CN=test-rp\n" + _CERT,
    }
    for name, cert_pem in encodings.items():
        _replace(cert_files, cert_pem, _KEY)
        with caplog.at_level(logging.WARNING, logger="ydentifi"):
            assert cert_files.read() is None, name
    assert caplog.text == ""


def _warnings(caplog: pytest.LogCaptureFixture, start: int) -> list[str]:
    return [r.getMessage() for r in caplog.records[start:] if r.levelno == logging.WARNING]


def test_sdk_032_each_problem_is_logged_once_while_it_lasts(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    other, _ = _CA.issue()
    now = dt.datetime.now(dt.UTC)
    expired = _CA.issue(
        not_before=now - dt.timedelta(hours=2), not_after=now - dt.timedelta(hours=1)
    )
    steps: list[tuple[str, tuple[bytes, bytes], str]] = [
        ("a key that is not the certificate's", (other, _KEY), "is not the certificate's"),
        ("the pair in use again", (_CERT, _KEY), ""),
        ("the same problem after the pair in use", (other, _KEY), "is not the certificate's"),
        ("a certificate outside its dates", expired, "rp.crt is valid from"),
    ]
    directory = str(Path(cert_files.cert_path).parent)
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        for name, pair, reason in steps:
            start = len(caplog.records)
            _replace(cert_files, *pair)
            for _ in range(3):
                assert cert_files.read() is None, name
            lines = _warnings(caplog, start)
            if not reason:
                assert lines == [], name
                continue
            assert len(lines) == 1, (name, lines)
            assert reason in lines[0], (name, lines)
            assert directory not in lines[0], (name, lines)


def test_sdk_032_a_fifo_in_place_of_the_certificate_is_refused_at_once(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fifo = Path(cert_files.cert_path).with_name(".tmp-fifo")
    os.mkfifo(fifo)
    fifo.replace(cert_files.cert_path)
    result: list[tuple[bytes, bytes] | None] = []
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        reader = threading.Thread(target=lambda: result.append(cert_files.read()))
        reader.start()
        reader.join(2.0)
        blocked = reader.is_alive()
        while reader.is_alive():
            # A writer that opens and closes gives the blocked reader an empty file.
            try:
                os.close(os.open(cert_files.cert_path, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            reader.join(0.05)
    assert not blocked, "the read of a FIFO waited for a writer; want it refused at once"
    assert result == [None]
    assert _warnings(caplog, 0) == [
        "certificate files not used; the certificate in use is presented again: "
        "read rp.crt: not a regular file"
    ]


def test_sdk_ren_004_the_key_of_the_certificate_in_use_is_checked_at_each_read(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_private(Path(cert_files.key_path), b"not a key")
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        for _ in range(3):
            assert cert_files.read() is None
    lines = _warnings(caplog, 0)
    assert len(lines) == 1, lines
    assert "rp.crt and rp.key:" in lines[0]


def test_sdk_ren_004_the_certificate_in_use_is_refused_once_it_has_expired(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = dt.datetime.now(dt.UTC)
    cert, key = _CA.issue(
        not_before=now - dt.timedelta(hours=2), not_after=now - dt.timedelta(hours=1)
    )
    write_private(tmp_path / "rp.crt", cert)
    write_private(tmp_path / "rp.key", key)
    certs = CertFiles(str(tmp_path / "rp.crt"), str(tmp_path / "rp.key"), cert)
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        for _ in range(3):
            assert certs.read() is None
    lines = _warnings(caplog, 0)
    assert len(lines) == 1, lines
    assert "rp.crt is valid from" in lines[0]


def test_sdk_ren_004_the_record_names_both_files_and_the_reason(
    cert_files: CertFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    Path(cert_files.key_path).unlink()
    with caplog.at_level(logging.WARNING, logger="ydentifi"):
        assert cert_files.read() is None
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    reason = "read rp.key: No such file or directory"
    assert record.getMessage() == (
        f"certificate files not used; the certificate in use is presented again: {reason}"
    )
    assert (record.__dict__["cert"], record.__dict__["key"], record.__dict__["err"]) == (
        "rp.crt",
        "rp.key",
        reason,
    )
