"""Conversion between the protocol messages and the public types.

Both clients build their requests and read their responses through these
functions. The client checks each text, integer and enum argument itself,
in the order of its method, before the request message is built, so that
the errors do not depend on the protobuf runtime in use.
"""

from __future__ import annotations

import operator
import re
from datetime import datetime
from typing import SupportsIndex, cast

from ydentifi._enums import (
    AnswerMode,
    AuthStrength,
    ChallengeExpression,
    ChallengeStatus,
    DeclineReason,
    DevicePlatform,
    DeviceStatus,
    LocationAccuracy,
    LocationBucket,
    LocationEnforcement,
    UserStatus,
    VerificationFailure,
)
from ydentifi._errors import MalformedOfflineAnswerError, MalformedResponseError
from ydentifi._protogen.protos.identity import identity_pb2
from ydentifi._protogen.protos.identity import identity_service_pb2 as pb
from ydentifi._types import (
    ActiveChallenge,
    Challenge,
    ChallengeResult,
    Device,
    EnrollmentInvite,
    IssueAuthChallengeRequest,
    IssueEnrollmentInviteRequest,
    IssueRecoveryInviteRequest,
    LocationConstraint,
    LocationResult,
    OfflineTarget,
    RecoveryInvite,
    TOTPEnrollment,
    User,
)

# An RFC 3339 date and time, its "T" and its offset required: hours 00 to
# 23, minutes and seconds 00 to 59, and an offset of 00 to 23 hours and 00
# to 59 minutes. datetime.fromisoformat alone also takes a date alone, a
# time without an offset, an offset without its colon, and the basic
# format; it checks the calendar date that the expression lets through.
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]+)?"
    r"(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])"
)

# The numbers a 32-bit signed field, and so an enum field, carries, and those
# of a 32-bit unsigned field.
_INT32 = range(-(2**31), 2**31)
_UINT32 = range(2**32)


def text(name: str, value: object) -> str:
    """Returns a text argument, ``""`` for ``None``, once it is known to have a UTF-8 encoding.

    Raises:
        TypeError: ``value`` is neither a ``str`` nor ``None``.
        UnicodeEncodeError: ``value`` holds a lone surrogate, and so has no
            UTF-8 encoding. The error's reason names the argument.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be str, not {type(value).__name__}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as e:
        raise UnicodeEncodeError(
            e.encoding, e.object, e.start, e.end, f"{e.reason} in {name}"
        ) from None
    return value


def uint32(name: str, value: object) -> int:
    """Returns an integer argument that a 32-bit unsigned field carries.

    Raises:
        TypeError: ``value`` is not an integer, or is a ``bool``.
        ValueError: ``value`` is below 0 or above 4,294,967,295.
    """
    return _integer(name, value, _UINT32)


def enum_number(name: str, value: object) -> int:
    """Returns the number of an enum argument, which a 32-bit signed field carries.

    Raises:
        TypeError: ``value`` is not an integer, such as the name of a value,
            or is a ``bool``.
        ValueError: ``value`` is outside the 32-bit signed range.
    """
    return _integer(name, value, _INT32)


def _integer(name: str, value: object, bounds: range) -> int:
    """Returns an integer argument once it is known to lie within the bounds of its field."""
    if isinstance(value, bool) or not isinstance(value, SupportsIndex):
        raise TypeError(f"{name} must be int, not {type(value).__name__}")
    number = operator.index(value)
    if number not in bounds:
        raise ValueError(
            f"{name} {number} is out of range: not from {bounds.start} to {bounds.stop - 1}"
        )
    return number


def _required_time(field: str, s: str) -> datetime:
    """Returns an RFC 3339 time of the server's answer, with the offset its text gives.

    Raises:
        MalformedResponseError: ``s`` is not an RFC 3339 time.
    """
    error = MalformedResponseError(f"{field}: {s!r} is not an RFC 3339 time")
    if not _RFC3339.fullmatch(s):
        raise error
    try:
        return datetime.fromisoformat(s)
    except ValueError as e:
        raise error from e


def _time(field: str, s: str) -> datetime | None:
    """Returns an RFC 3339 time, or ``None`` for the empty string the server sends for no time."""
    return _required_time(field, s) if s else None


def update_user_status_request(opaque_id: str, status: UserStatus) -> pb.UpdateUserStatusRequest:
    """Returns the protocol request of ``update_user_status``."""
    # Each public enum holds the protocol enum's numbers; the casts say so to
    # the type checker.
    return pb.UpdateUserStatusRequest(
        opaque_id=text("opaque_id", opaque_id),
        status=cast("identity_pb2.UserStatus", enum_number("status", status)),
    )


def auth_challenge_request(req: IssueAuthChallengeRequest) -> pb.IssueAuthChallengeRequest:
    """Returns the protocol request of ``issue_auth_challenge``.

    The checks run in this order: ``opaque_id``, ``challenge_id``,
    ``ttl_seconds``, ``match_code``, the geofence's ``radius_meters``, then
    the types of the enum values.
    """
    opaque_id = text("opaque_id", req.opaque_id)
    challenge_id = text("challenge_id", req.challenge_id)
    ttl_seconds = uint32("ttl_seconds", req.ttl_seconds)
    match_code = uint32("match_code", req.match_code)
    lc = req.location_constraint
    constraint = None
    if lc is not None:
        constraint = identity_pb2.LocationConstraint(
            latitude=lc.latitude,
            longitude=lc.longitude,
            radius_m=uint32("radius_meters", lc.radius_meters),
            enforcement=cast(
                "identity_pb2.LocationEnforcement", enum_number("enforcement", lc.enforcement)
            ),
        )
    return pb.IssueAuthChallengeRequest(
        opaque_id=opaque_id,
        context=req.context,
        min_strength=cast(
            "identity_pb2.AuthStrength", enum_number("min_strength", req.min_strength)
        ),
        ttl_seconds=ttl_seconds,
        location_constraint=constraint,
        match_code=match_code,
        challenge_id=challenge_id,
        answer_mode=cast("pb.AnswerMode", enum_number("answer_mode", req.answer_mode)),
    )


def enrollment_invite_request(
    req: IssueEnrollmentInviteRequest,
) -> pb.IssueEnrollmentInviteRequest:
    """Returns the protocol request of ``issue_enrollment_invite``."""
    return pb.IssueEnrollmentInviteRequest(
        opaque_id=text("opaque_id", req.opaque_id),
        ttl_seconds=uint32("ttl_seconds", req.ttl_seconds),
        context=req.context,
    )


def recovery_invite_request(req: IssueRecoveryInviteRequest) -> pb.IssueRecoveryInviteRequest:
    """Returns the protocol request of ``issue_recovery_invite``."""
    return pb.IssueRecoveryInviteRequest(
        opaque_id=text("opaque_id", req.opaque_id),
        ttl_seconds=uint32("ttl_seconds", req.ttl_seconds),
        context=req.context,
    )


def user(r: pb.GetUserResponse) -> User:
    """Returns the :class:`User` a response or an export page carries."""
    return User(
        opaque_id=r.opaque_id,
        status=UserStatus(r.status),
        created_at=_required_time("created_at", r.created_at),
        last_authenticated_at=_time("last_authenticated_at", r.last_authenticated_at),
        last_activity_at=_time("last_activity_at", r.last_activity_at),
        totp_locked=r.totp_locked,
    )


def device(d: pb.DeviceSummary) -> Device:
    """Returns the :class:`Device` of a device summary."""
    return Device(
        device_id=d.device_id,
        permanent_id=d.permanent_id,
        platform=DevicePlatform(d.platform),
        status=DeviceStatus(d.status),
        created_at=_required_time("created_at", d.created_at),
        last_authenticated_at=_time("last_authenticated_at", d.last_authenticated_at),
        name=d.name,
        model=d.device_model,
    )


def challenge(r: pb.IssueAuthChallengeResponse, asked: AnswerMode) -> Challenge:
    """Returns the :class:`Challenge` an issued challenge's response carries.

    Raises:
        MalformedResponseError: The response's answer mode is not ``asked``,
            the mode of the request; a response of ``AnswerMode.OFFLINE``
            has no target; or a target's ``qr_encoded`` is not ``YOC:``
            followed by Base45 characters.
    """
    mode = AnswerMode(r.answer_mode)
    if mode != asked:
        raise MalformedResponseError(
            f"answer_mode: the server issued a challenge of answer mode {mode.name} "
            f"for a request of answer mode {AnswerMode(asked).name}"
        )
    expires_at = _required_time("expires_at", r.expires_at)
    if mode == AnswerMode.OFFLINE and not r.offline_targets:
        raise MalformedResponseError(
            "offline_targets: the server issued a challenge of answer mode OFFLINE with no target"
        )
    for i, t in enumerate(r.offline_targets):
        if not _REQUEST_TEXT.fullmatch(t.qr_encoded):
            raise MalformedResponseError(
                f"offline_targets.{i}.qr_encoded: "
                f"not {_REQUEST_PREFIX!r} followed by Base45 characters"
            )
    return Challenge(
        challenge_id=r.challenge_id,
        expires_at=expires_at,
        answer_mode=mode,
        offline_targets=tuple(
            OfflineTarget(
                device_id=t.device.device_id,
                name=t.device.name,
                model=t.device.device_model,
                platform=DevicePlatform(t.device.platform),
                qr_encoded=t.qr_encoded,
            )
            for t in r.offline_targets
        ),
    )


# The forms of an offline answer.
_CODE_DIGITS = 8
_ANSWER_PREFIX = "YOA:"
# The prefix and the Base45 encoding of 80 bytes.
_ANSWER_LENGTH = len(_ANSWER_PREFIX) + 120
# The alphabet of RFC 9285, section 4, in the order of its values.
_BASE45 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
# The text of a request symbol: its prefix and one or more Base45 characters.
_REQUEST_PREFIX = "YOC:"
_REQUEST_TEXT = re.compile(re.escape(_REQUEST_PREFIX) + "[" + re.escape(_BASE45) + "]+")


def offline_answer_request(
    challenge_id: str, device_id: str, code: str | None, answer_text: str | None
) -> pb.SubmitOfflineAnswerRequest:
    """Returns the protocol request of ``submit_offline_answer``.

    An empty ``code`` or ``answer_text`` is a form not given, as ``None`` is.
    The checks run in this order: ``challenge_id``, ``device_id``, the
    encoding of ``code``, then of ``answer_text``, both forms given, the
    form of the answer text, and last the form of the code, which a call
    that gives neither form fails as an empty code. An answer text loses the
    carriage returns and line feeds at its end; it counts as given before
    they are removed.

    Raises:
        UnicodeEncodeError: ``challenge_id`` or ``device_id`` has no UTF-8
            encoding.
        TypeError: An argument is neither a ``str`` nor ``None``.
        MalformedOfflineAnswerError: The code or the answer text has no
            UTF-8 encoding; both are given; the answer text does not begin
            ``YOA:``, is not 124 characters, holds a character outside the
            Base45 alphabet, or does not decode to 80 bytes; or the code is
            not 8 ASCII digits, or neither form is given.
    """
    challenge_id = text("challenge_id", challenge_id)
    device_id = text("device_id", device_id)
    code = _answer_input("the code", "code", code)
    answer_text = _answer_input("the answer text", "answer_text", answer_text)
    if code and answer_text:
        raise MalformedOfflineAnswerError("exactly one of code and answer_text is to be given")
    if answer_text:
        stripped = answer_text.rstrip("\r\n")
        _check_answer_text(stripped)
        return pb.SubmitOfflineAnswerRequest(
            challenge_id=challenge_id, device_id=device_id, counter_qr=stripped.encode("ascii")
        )
    if not code:
        raise MalformedOfflineAnswerError("the code is empty, and no answer text is given")
    _check_code(code)
    return pb.SubmitOfflineAnswerRequest(challenge_id=challenge_id, device_id=device_id, code=code)


def _answer_input(label: str, name: str, value: str | None) -> str:
    """Returns the code or the answer text as given, ``""`` for ``None``.

    Raises:
        TypeError: ``value`` is neither a ``str`` nor ``None``.
        MalformedOfflineAnswerError: ``value`` holds a lone surrogate, and so
            has no UTF-8 encoding.
    """
    try:
        return text(name, value)
    except UnicodeEncodeError as e:
        raise MalformedOfflineAnswerError(
            f"{label} holds a character with no UTF-8 encoding at offset {e.start}"
        ) from None


def _check_code(code: str) -> None:
    """Raises ``MalformedOfflineAnswerError`` for a code that is not 8 ASCII digits."""
    if len(code) != _CODE_DIGITS:
        raise MalformedOfflineAnswerError(
            f"the code is {len(code)} characters, not {_CODE_DIGITS} digits"
        )
    for i, c in enumerate(code):
        if c not in "0123456789":
            raise MalformedOfflineAnswerError(
                f"the code holds a character that is not an ASCII digit at offset {i}"
            )


def _check_answer_text(answer: str) -> None:
    """Raises ``MalformedOfflineAnswerError`` for the text of an answer symbol of the wrong form."""
    if not answer.startswith(_ANSWER_PREFIX):
        raise MalformedOfflineAnswerError(f"the answer text does not begin {_ANSWER_PREFIX!r}")
    if len(answer) != _ANSWER_LENGTH:
        raise MalformedOfflineAnswerError(
            f"the answer text is {len(answer)} characters, not {_ANSWER_LENGTH}"
        )
    body = answer[len(_ANSWER_PREFIX) :]
    for i in range(0, len(body), 3):
        value = 0
        for j, weight in enumerate((1, 45, 45 * 45)):
            digit = _BASE45.find(body[i + j])
            if digit < 0:
                raise MalformedOfflineAnswerError(
                    "the answer text holds a character outside the Base45 alphabet "
                    f"at offset {len(_ANSWER_PREFIX) + i + j}"
                )
            value += digit * weight
        if value > 0xFFFF:
            raise MalformedOfflineAnswerError(
                f"the answer text is not Base45 at offset {len(_ANSWER_PREFIX) + i}"
            )


def challenge_result(f: pb.AwaitChallengeFrame) -> ChallengeResult:
    """Returns the :class:`ChallengeResult` of one challenge frame.

    Raises:
        MalformedResponseError: ``emitted_at``, which the server always
            sets, is empty or is not an RFC 3339 time.
    """
    location = None
    if f.HasField("location_result"):
        location = LocationResult(
            bucket=LocationBucket(f.location_result.bucket),
            accuracy=LocationAccuracy(f.location_result.accuracy),
        )
    return ChallengeResult(
        status=ChallengeStatus(f.status),
        expression=ChallengeExpression(f.expression),
        signature=f.signature,
        decline_reason=DeclineReason(f.decline_reason),
        verification_failure=VerificationFailure(f.verification_failure),
        location_result=location,
        emitted_at=_required_time("emitted_at", f.emitted_at),
        auth_strength=AuthStrength(f.auth_strength),
    )


def active_challenge(s: pb.ActiveChallengeSummary) -> ActiveChallenge:
    """Returns the :class:`ActiveChallenge` of an open challenge's summary."""
    constraint = None
    if s.HasField("location_constraint"):
        lc = s.location_constraint
        constraint = LocationConstraint(
            latitude=lc.latitude,
            longitude=lc.longitude,
            radius_meters=lc.radius_m,
            enforcement=LocationEnforcement(lc.enforcement),
        )
    return ActiveChallenge(
        challenge_id=s.challenge_id,
        status=ChallengeStatus(s.status),
        context=s.context,
        location_constraint=constraint,
        issued_at=_required_time("issued_at", s.issued_at),
        expires_at=_required_time("expires_at", s.expires_at),
        delivered_at=_time("delivered_at", s.delivered_at),
    )


def totp_enrollment(r: pb.IssueUserTotpEnrollmentResponse) -> TOTPEnrollment:
    """Returns the :class:`TOTPEnrollment` of a TOTP enrollment's response."""
    return TOTPEnrollment(
        qr_code_png_base64=r.qr_code_png_base64,
        totp_url=r.totp_url,
        secret_base32=r.secret_base32,
    )


def enrollment_invite(r: pb.IssueEnrollmentInviteResponse) -> EnrollmentInvite:
    """Returns the :class:`EnrollmentInvite` of an enrollment invite's response."""
    return EnrollmentInvite(
        invite_token=r.invite_token,
        qr_payload=r.qr_payload,
        expires_at=_required_time("expires_at", r.expires_at),
    )


def recovery_invite(r: pb.IssueRecoveryInviteResponse) -> RecoveryInvite:
    """Returns the :class:`RecoveryInvite` of a recovery invite's response."""
    return RecoveryInvite(
        invite_token=r.invite_token,
        qr_payload=r.qr_payload,
        expires_at=_required_time("expires_at", r.expires_at),
        revoked_device_count=r.revoked_device_count,
    )
