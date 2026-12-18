"""Client configuration: the keyword arguments first, then the environment."""

from __future__ import annotations

import errno
import ipaddress
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from ydentifi._errors import ConfigurationError
from ydentifi._version import __version__

ENV_SERVER_ADDR = "YDFI_SERVER_ADDR"
ENV_SERVER_NAME = "YDFI_SERVER_NAME"
ENV_TLS_CERT_PATH = "YDFI_TLS_CERT_PATH"
ENV_TLS_KEY_PATH = "YDFI_TLS_KEY_PATH"
ENV_TLS_CA_PATH = "YDFI_TLS_CA_PATH"

# The characters of Unicode's White_Space property, which an address may not hold.
_WHITE_SPACE = frozenset(
    chr(c)
    for c in (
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
    )
)

# U+0130, whose simple lowercase mapping is U+0069 and whose full mapping,
# which str.lower applies, is two characters.
_CAPITAL_I_WITH_DOT = chr(0x130)

# A DNS name of LDH labels, with at most one trailing dot.
_DNS_NAME = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?"
)
# A last label that resolvers may read as a number.
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9A-Fa-f]*")

_MIN_KEEPALIVE_TIME_SECONDS = 10
_DEFAULT_KEEPALIVE_TIMEOUT_SECONDS = 20
# gRPC takes an integer channel option as a 32-bit signed number of
# milliseconds.
_MAX_KEEPALIVE_SECONDS = (2**31 - 1) // 1000

# A PEM block of the type CERTIFICATE. Blocks of other types, such as
# X509 CERTIFICATE, do not match.
_CERTIFICATE_BLOCK = re.compile(
    rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL
)

# Channel options a caller's channel_options may not give, since they would
# replace the client's own settings: the user agent, the verification name
# and the authority it gives, the refusal of a service config from DNS, and
# no TLS session resumption. A caller's option of one of these names, or of
# a keepalive argument given, is dropped, so that gRPC sees each name once.
_CLIENT_OPTIONS = frozenset(
    {
        "grpc.primary_user_agent",
        "grpc.ssl_target_name_override",
        "grpc.default_authority",
        "grpc.service_config_disable_resolution",
        "grpc.ssl_session_cache",
    }
)


@dataclass(frozen=True)
class Config:
    """A client configuration that has passed every check.

    Attributes:
        target: The gRPC target: the server address, resolved through DNS.
        options: The gRPC channel options.
        cert_pem: The client certificate chain.
        key_pem: The certificate's private key, left out of ``repr``.
        ca_pem: The deployment's CA bundle that verifies the server.
        cert_path: The certificate's file, or empty when the certificate was
            given in memory.
        key_path: The key's file, or empty.
    """

    target: str
    options: list[tuple[str, str | int]]
    cert_pem: bytes
    key_pem: bytes = field(repr=False)
    ca_pem: bytes
    cert_path: str
    key_path: str


def _certificate_variables(env: Mapping[str, str]) -> tuple[str, str, str]:
    """Returns the certificate's paths the environment gives, and the half pair it sets alone.

    The two variables are used together or not at all: when one is set
    without the other, both paths are empty, and the third value names the
    variable set and the one missing.
    """
    cert_path, key_path = env.get(ENV_TLS_CERT_PATH, ""), env.get(ENV_TLS_KEY_PATH, "")
    if cert_path and key_path:
        return cert_path, key_path, ""
    if cert_path:
        return "", "", f"{ENV_TLS_CERT_PATH} is set without {ENV_TLS_KEY_PATH}"
    if key_path:
        return "", "", f"{ENV_TLS_KEY_PATH} is set without {ENV_TLS_CERT_PATH}"
    return "", "", ""


def resolve(  # noqa: PLR0912 -- one branch per configuration rule, in order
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
) -> Config:
    """Returns the configuration the arguments give, with the environment supplying the rest.

    An empty path, server name or user agent is taken as not given. The
    certificate is given by a non-empty ``cert_path`` or by ``cert_pem``; a
    key given without its certificate is ignored. The checks run in this
    order: the material given twice, the empty address, the address and the
    server name, the certificate and its key, the CA bundle, then the
    channel's settings. No file is read before the certificate's, and a
    file the environment names is read only when no argument gives that
    material.

    Raises:
        ConfigurationError: The configuration is missing, cannot be read, or
            cannot be used.
    """
    cert_path = "" if cert_path is None else os.fspath(cert_path)
    key_path = "" if key_path is None else os.fspath(key_path)
    ca_path = "" if ca_path is None else os.fspath(ca_path)
    if cert_path and cert_pem is not None:
        raise ConfigurationError(
            "the certificate is given both as files and as PEM; only one of the two may be given",
        )
    if ca_path and ca_pem is not None:
        raise ConfigurationError(
            "the CA bundle is given both as a file and as PEM; only one of the two may be given",
        )
    if server_addr is not None and not server_addr:
        raise ConfigurationError("server_addr was given an empty address")

    env = os.environ
    addr = server_addr or env.get(ENV_SERVER_ADDR, "")
    name = server_name or env.get(ENV_SERVER_NAME, "")
    half_pair = ""
    if not cert_path and cert_pem is None:
        cert_path, key_path, half_pair = _certificate_variables(env)
    if not ca_path and ca_pem is None:
        ca_path = env.get(ENV_TLS_CA_PATH, "")

    if not addr:
        raise ConfigurationError(f"no server address: {ENV_SERVER_ADDR} and server_addr are unset")
    name = verification_name(addr, name)

    if cert_pem is not None:
        if key_pem is None:
            raise ConfigurationError(
                "cert_pem is given without key_pem; the two are given together"
            )
        cert_path = key_path = ""
    elif cert_path:
        cert_pem = _read(cert_path)
        if not key_path:
            raise ConfigurationError(
                "cert_path is given without key_path; the two are given together"
            )
        key_pem = _read(key_path)
    elif half_pair:
        raise ConfigurationError(f"no client certificate: {half_pair}; the two are used together")
    else:
        raise ConfigurationError(
            f"no client certificate: {ENV_TLS_CERT_PATH} and {ENV_TLS_KEY_PATH} are unset, "
            "and neither cert_path and key_path nor cert_pem and key_pem are given",
        )
    try:
        cert_pem = certificate_pem(cert_pem)
        load_pair(cert_pem, key_pem)
    except ValueError as exc:
        raise ConfigurationError(f"client certificate: {exc}") from exc

    if ca_pem is None:
        if not ca_path:
            # The server's certificate comes from the deployment's own CA.
            # gRPC's bundled public roots would trust any server a public CA
            # names for the host, so they are never used.
            raise ConfigurationError(
                f"no CA bundle: {ENV_TLS_CA_PATH} is unset, and neither ca_path nor ca_pem is "
                "given; the deployment's CA bundle is required",
            )
        ca_pem = _read(ca_path)
    try:
        ca_pem = certificate_pem(ca_pem)
    except ValueError as exc:
        raise ConfigurationError(f"CA bundle: {exc}") from exc

    return Config(
        target=f"dns:///{addr}",
        options=_options(
            name,
            user_agent,
            keepalive_time_seconds,
            keepalive_timeout_seconds,
            channel_options,
        ),
        cert_pem=cert_pem,
        key_pem=key_pem,
        ca_pem=ca_pem,
        cert_path=cert_path,
        key_path=key_path,
    )


def _options(
    name: str,
    user_agent: str | None,
    keepalive_time_seconds: int | None,
    keepalive_timeout_seconds: int | None,
    channel_options: Sequence[tuple[str, str | int]] | None,
) -> list[tuple[str, str | int]]:
    """Returns the channel options: the client's own, then the caller's that do not replace them.

    An interval of keepalive pings below 10 seconds is raised to 10 seconds,
    and a wait of 0 for their answer selects 20 seconds.

    Raises:
        ConfigurationError: The user agent holds a character outside U+0020
            to U+007E, a keepalive argument is not a whole number of seconds
            to 2,147,483, or ``channel_options`` is not a sequence of
            ``(name, value)`` tuples.
    """
    if user_agent and not all(" " <= c <= "~" for c in user_agent):
        raise ConfigurationError(
            f"the user agent {user_agent!r} holds a character outside U+0020 to U+007E"
        )
    options: list[tuple[str, str | int]] = [
        ("grpc.primary_user_agent", user_agent or f"ydentifi-python/{__version__}"),
        ("grpc.ssl_target_name_override", name),
        ("grpc.service_config_disable_resolution", 1),
    ]
    if keepalive_time_seconds is not None:
        if (
            type(keepalive_time_seconds) is not int
            or keepalive_time_seconds > _MAX_KEEPALIVE_SECONDS
        ):
            raise ConfigurationError(
                f"keepalive_time_seconds is a whole number of seconds to {_MAX_KEEPALIVE_SECONDS}, "
                f"not {keepalive_time_seconds!r}"
            )
        seconds = max(keepalive_time_seconds, _MIN_KEEPALIVE_TIME_SECONDS)
        options.append(("grpc.keepalive_time_ms", seconds * 1000))
    if keepalive_timeout_seconds is not None:
        if (
            type(keepalive_timeout_seconds) is not int
            or not 0 <= keepalive_timeout_seconds <= _MAX_KEEPALIVE_SECONDS
        ):
            raise ConfigurationError(
                "keepalive_timeout_seconds is a whole number of seconds "
                f"from 0 to {_MAX_KEEPALIVE_SECONDS}, not {keepalive_timeout_seconds!r}"
            )
        seconds = keepalive_timeout_seconds or _DEFAULT_KEEPALIVE_TIMEOUT_SECONDS
        options.append(("grpc.keepalive_timeout_ms", seconds * 1000))
    fixed = _CLIENT_OPTIONS | {option for option, _ in options}
    try:
        for pair in channel_options or ():
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ConfigurationError(f"channel_options: {pair!r} is not a (name, value) tuple")
            option, value = pair
            if option not in fixed:
                options.append((option, value))
    except TypeError as exc:
        raise ConfigurationError(f"channel_options: {exc}") from exc
    return options


def verification_name(addr: str, server_name: str) -> str:
    """Returns the name the server's certificate is verified against.

    The name is ``server_name`` when it is given, as it is given, and
    otherwise the address's host, lower-cased by the Unicode simple
    lowercase mapping. An address whose host is an IP address requires a
    ``server_name``. A ``server_name`` is a DNS name of ASCII letters,
    digits and hyphens, an IPv4 address in dotted-decimal form, or an IPv6
    address without a zone, in brackets or not.

    Raises:
        ConfigurationError: The address is not ``host``, ``host:port`` or
            ``[IPv6]:port``; its host is an IP address and ``server_name``
            is empty; or ``server_name`` is not a DNS name or an IP address.
    """
    host, is_ip = _host(addr)
    if is_ip and not server_name:
        raise ConfigurationError(
            f"server address {addr!r} is an IP address, so a server_name "
            f"(or {ENV_SERVER_NAME}) is required to verify the server's certificate",
        )
    if server_name:
        if not _is_server_name(server_name):
            raise ConfigurationError(
                f"server name {server_name!r} is not a DNS name or an IP address"
            )
        return server_name
    return _simple_lower(host)


def _host(addr: str) -> tuple[str, bool]:
    """Returns the host of a server address, and whether the host is an IP address.

    The checks run in this order: the characters, the split of the host
    from the port, the port, a bracketed host's IPv6 address, then an empty
    host and stray brackets.

    Raises:
        ConfigurationError: The address is not ``host``, ``host:port`` or
            ``[IPv6]:port``, its host is empty, or its port is not a number
            from 1 to 65535.
    """
    if not addr or any(c in "/?#@" or c in _WHITE_SPACE for c in addr):
        raise _bad_address(addr)
    bracketed = addr.startswith("[")
    if bracketed:
        host, sep, port = addr[1:].partition("]:")
        if not sep:
            raise _bad_address(addr)
    elif addr.count(":") > 1:
        raise _bad_address(addr)
    else:
        host, sep, port = addr.partition(":")
    if sep and not _is_port(port):
        raise _bad_address(addr)
    if bracketed and not _is_ipv6(host, zone=True):
        raise _bad_address(addr)
    if not host or "[" in host or "]" in host:
        raise _bad_address(addr)
    return host, bracketed or _is_ipv4(host)


def _is_port(text: str) -> bool:
    """Returns whether the text is a port: ASCII digits whose value is from 1 to 65535.

    Leading zeros are allowed, in any number. They are stripped before the
    value is read, so that no port reaches the limit :func:`int` sets on the
    digits of a string; the value 0 leaves no digit.
    """
    if not (text.isascii() and text.isdigit()):
        return False
    digits = text.lstrip("0")
    return 1 <= len(digits) <= 5 and int(digits) <= 65535


def _is_ipv4(text: str) -> bool:
    """Returns whether the text is an IPv4 address in dotted-decimal form, without leading zeros."""
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def _is_ipv6(text: str, *, zone: bool) -> bool:
    """Returns whether the text is an IPv6 address; with ``zone``, ``%`` and a zone may follow it.

    The zone is one or more characters of any kind.
    """
    address, sep, scope = text.partition("%")
    if sep and not (zone and scope):
        return False
    try:
        ipaddress.IPv6Address(address)
    except ValueError:
        return False
    return True


def _is_server_name(name: str) -> bool:
    """Returns whether a server name given is a DNS name or an IP address."""
    if _is_ipv4(name):
        return True
    if name.startswith("[") and name.endswith("]"):
        return _is_ipv6(name[1:-1], zone=False)
    if _is_ipv6(name, zone=False):
        return True
    if len(name) > 253 or not _DNS_NAME.fullmatch(name):
        return False
    last_label = name.removesuffix(".").rpartition(".")[2]
    return not _NUMERIC_LABEL.fullmatch(last_label)


def _simple_lower(text: str) -> str:
    """Returns the text with each character mapped to its Unicode simple lowercase mapping.

    ``str.lower`` applies the full mappings, under which a capital sigma
    depends on its neighbours and U+0130 becomes two characters. Lowered one
    at a time, every character but U+0130 takes its simple mapping.
    """
    return "".join("i" if c == _CAPITAL_I_WITH_DOT else c.lower() for c in text)


def _bad_address(addr: str) -> ConfigurationError:
    return ConfigurationError(
        f"server address {addr!r} is not host, host:port or [IPv6]:port "
        "with a port from 1 to 65535",
    )


def certificate_pem(pem: bytes) -> bytes:
    """Returns the PEM blocks of the type CERTIFICATE, in input order, each on a line of its own.

    Text outside them, and blocks of other types, are left out, so that
    gRPC is given the certificates the client checked and no others.

    Raises:
        ValueError: There is no block of the type CERTIFICATE, or one does
            not parse as an X.509 certificate.
    """
    blocks = _CERTIFICATE_BLOCK.findall(pem)
    if not blocks:
        raise ValueError("no PEM block of the type CERTIFICATE")
    for block in blocks:
        x509.load_pem_x509_certificate(block)
    return b"\n".join(blocks) + b"\n"


def load_pair(cert_pem: bytes, key_pem: bytes) -> x509.Certificate:
    """Returns the leaf certificate of a PEM chain, once its private key is found to match.

    ``cert_pem`` holds the blocks :func:`certificate_pem` returns. The
    leaf's public key is RSA, ECDSA or Ed25519.

    Raises:
        ValueError: The chain or the key does not parse, the leaf's key is
            of another algorithm, or the key is not the leaf certificate's.
    """
    try:
        leaf = x509.load_pem_x509_certificates(cert_pem)[0]
        key = serialization.load_pem_private_key(key_pem, password=None)
        public_key = leaf.public_key()
    except (TypeError, UnsupportedAlgorithm) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(
        public_key, (rsa.RSAPublicKey, ec.EllipticCurvePublicKey, ed25519.Ed25519PublicKey)
    ):
        raise ValueError("the certificate's key is not RSA, ECDSA or Ed25519")
    if key.public_key() != public_key:
        raise ValueError("the private key is not the certificate's")
    return leaf


def read_file(path: str) -> bytes:
    """Returns the bytes of a regular file.

    A path that names anything else, such as a FIFO or a directory, is
    refused before it is opened, since the read of a FIFO waits for a
    writer. A symbolic link is followed.

    Raises:
        OSError: The file cannot be read, or it is not a regular file.
    """
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError(errno.EINVAL, "not a regular file", path)
    return Path(path).read_bytes()


def _read(path: str) -> bytes:
    """Returns a file's bytes.

    Raises:
        ConfigurationError: The file cannot be read, or it is not a regular
            file. The message names the file by its base name only, so that
            logs do not show the directory layout.
    """
    try:
        return read_file(path)
    except OSError as exc:
        # from None: the OSError names the full path.
        raise ConfigurationError(f"read {Path(path).name}: {exc.strerror}") from None
