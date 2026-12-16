"""The request and result types, and their conversion to and from protocol messages."""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest

import ydentifi
from ydentifi import _converters as convert
from ydentifi._protogen.protos.identity import identity_pb2
from ydentifi._protogen.protos.identity import identity_service_pb2 as pb


def test_a_request_is_frozen_and_keyword_only() -> None:
    req = ydentifi.IssueAuthChallengeRequest(
        opaque_id="a" * 64,
        context=b"x" * 16,
        min_strength=ydentifi.AuthStrength.BIOMETRIC,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.ttl_seconds = 30  # type: ignore[misc]
    with pytest.raises(TypeError):
        ydentifi.IssueEnrollmentInviteRequest("a" * 64)  # type: ignore[misc]


def test_a_challenge_request_needs_its_text_and_strength() -> None:
    with pytest.raises(TypeError):
        ydentifi.IssueAuthChallengeRequest(opaque_id="a" * 64)  # type: ignore[call-arg]


def test_a_challenge_request_carries_every_field() -> None:
    req = ydentifi.IssueAuthChallengeRequest(
        opaque_id="a" * 64,
        context=b"Approve the transfer",
        min_strength=ydentifi.AuthStrength.BIOMETRIC,
        ttl_seconds=120,
        location_constraint=ydentifi.LocationConstraint(
            latitude=48.9,
            longitude=2.4,
            radius_meters=500,
            enforcement=ydentifi.LocationEnforcement.REQUIRED,
        ),
        match_code=42,
        challenge_id="01JD0000000000000000000000",
    )
    out = convert.auth_challenge_request(req)
    assert out == pb.IssueAuthChallengeRequest(
        opaque_id="a" * 64,
        context=b"Approve the transfer",
        min_strength=identity_pb2.AUTH_STRENGTH_BIOMETRIC,
        ttl_seconds=120,
        location_constraint=identity_pb2.LocationConstraint(
            latitude=48.9,
            longitude=2.4,
            radius_m=500,
            enforcement=identity_pb2.LOCATION_ENFORCEMENT_REQUIRED,
        ),
        match_code=42,
        challenge_id="01JD0000000000000000000000",
    )
    assert not convert.auth_challenge_request(
        dataclasses.replace(req, location_constraint=None),
    ).HasField("location_constraint")


def test_a_user_reads_its_times_and_leaves_absent_ones_none() -> None:
    u = convert.user(
        pb.GetUserResponse(
            opaque_id="a" * 64,
            status=identity_pb2.USER_STATUS_LOCKED,
            created_at="2026-11-16T10:00:00Z",
            last_activity_at="2026-11-16T00:00:00Z",
            totp_locked=True,
        ),
    )
    assert u == ydentifi.User(
        opaque_id="a" * 64,
        status=ydentifi.UserStatus.LOCKED,
        created_at=dt.datetime(2026, 11, 16, 10, tzinfo=dt.UTC),
        last_authenticated_at=None,
        last_activity_at=dt.datetime(2026, 11, 16, tzinfo=dt.UTC),
        totp_locked=True,
    )


def test_a_frame_has_a_location_result_only_when_the_phone_reported_one() -> None:
    bare = convert.challenge_result(
        pb.AwaitChallengeFrame(
            status=identity_pb2.AUTH_CHALLENGE_STATUS_PENDING,
            emitted_at="2026-11-16T10:00:00Z",
        )
    )
    assert bare.location_result is None
    assert bare.emitted_at == dt.datetime(2026, 11, 16, 10, tzinfo=dt.UTC)
    reported = convert.challenge_result(
        pb.AwaitChallengeFrame(
            status=identity_pb2.AUTH_CHALLENGE_STATUS_APPROVED,
            location_result=identity_pb2.LocationResult(
                bucket=identity_pb2.LOCATION_BUCKET_NEAR,
                accuracy=identity_pb2.LOCATION_ACCURACY_HIGH,
            ),
            emitted_at="2026-11-16T10:00:00.123456789Z",
        ),
    )
    assert reported.location_result == ydentifi.LocationResult(
        bucket=ydentifi.LocationBucket.NEAR,
        accuracy=ydentifi.LocationAccuracy.HIGH,
    )
    assert reported.emitted_at == dt.datetime(2026, 11, 16, 10, 0, 0, 123456, tzinfo=dt.UTC)


def test_a_frames_repr_leaves_out_the_signature() -> None:
    frame = ydentifi.ChallengeResult(
        status=ydentifi.ChallengeStatus.APPROVED, signature=b"\x01" * 3309
    )
    assert "signature" not in repr(frame)
    assert frame.signature == b"\x01" * 3309


def test_an_enum_value_newer_than_the_sdk_keeps_its_number() -> None:
    status = ydentifi.ChallengeStatus(42)
    assert status == 42
    assert status.name == "UNKNOWN_42"
    assert not status.is_terminal


def test_an_enum_refuses_a_value_that_is_not_a_number() -> None:
    with pytest.raises(ValueError, match="is not a valid ChallengeStatus"):
        ydentifi.ChallengeStatus("APPROVED")  # type: ignore[arg-type]


def test_an_enum_holds_every_32_bit_signed_number_and_no_other() -> None:
    """SDK-VAL-001: every value denotes one 32-bit signed integer."""
    assert ydentifi.UserStatus(2**31 - 1).name == "UNKNOWN_2147483647"
    assert ydentifi.UserStatus(-(2**31)).name == "UNKNOWN_-2147483648"
    for number in (2**31, -(2**31) - 1):
        with pytest.raises(ValueError, match="is not a valid UserStatus"):
            ydentifi.UserStatus(number)


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-18T12:00:00+00:60",
        "2026-11-18T12:00:00+00:99",
        "2026-11-18T12:00:00+24:00",
        "2026-11-18T24:00:00Z",
        "2026-11-18T12:60:00Z",
        "2026-11-18T12:00:60Z",
        "2026-02-30T12:00:00Z",
    ],
)
def test_a_time_outside_the_ranges_of_rfc_3339_is_refused(value: str) -> None:
    """SDK-VAL-004: an hour to 23, a minute and a second to 59, an offset to 23:59, a real date."""
    with pytest.raises(ydentifi.MalformedResponseError, match=r"^created_at: "):
        convert.user(pb.GetUserResponse(created_at=value))


@pytest.mark.parametrize(
    ("value", "instant"),
    [
        ("2026-11-18T12:00:00+23:59", dt.datetime(2026, 11, 17, 12, 1, tzinfo=dt.UTC)),
        ("2026-11-18T12:00:00-23:59", dt.datetime(2026, 11, 19, 11, 59, tzinfo=dt.UTC)),
        ("2026-11-18T23:59:59.999Z", dt.datetime(2026, 11, 18, 23, 59, 59, 999000, tzinfo=dt.UTC)),
    ],
)
def test_a_time_at_the_ranges_of_rfc_3339_is_read(value: str, instant: dt.datetime) -> None:
    assert convert.user(pb.GetUserResponse(created_at=value)).created_at == instant


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-18T12:00:00+00:00:00",
        "2026-11-18T12:00:00+00:00:00.5",
        "2026-11-18T12:00:00Z ",
        "2026-11-18T12:00:00Z\n",
        "2026-11-18T12:00:00+01:00Z",
        " 2026-11-18T12:00:00Z",
    ],
)
def test_a_time_is_read_only_when_its_whole_text_matches(value: str) -> None:
    """An offset with seconds, and text before or after the time, are refused."""
    with pytest.raises(ydentifi.MalformedResponseError, match=r"^created_at: "):
        convert.user(pb.GetUserResponse(created_at=value))


@pytest.mark.parametrize("value", ["2026-11-18T12:00:00.Z", "2026-11-18T12:00:00.+01:00"])
def test_a_decimal_point_without_digits_is_refused(value: str) -> None:
    """A fraction of a second is a point and digits, though datetime.fromisoformat takes a point."""
    with pytest.raises(ydentifi.MalformedResponseError, match=r"^created_at: "):
        convert.user(pb.GetUserResponse(created_at=value))


def test_a_text_argument_is_checked_by_the_client() -> None:
    """SDK-VAL-T-Text-001: the error is the client's, and its reason names the argument."""
    assert convert.text("opaque_id", "a" * 64) == "a" * 64
    assert convert.text("opaque_id", None) == ""
    with pytest.raises(UnicodeEncodeError, match=r"surrogates not allowed in opaque_id$"):
        convert.text("opaque_id", "a\udfff")
    for value in (b"a" * 64, bytearray(b"a"), 1):
        with pytest.raises(TypeError, match=r"^opaque_id must be str, not "):
            convert.text("opaque_id", value)


@pytest.mark.parametrize(
    ("value", "raised"),
    [(-1, ValueError), (2**32, ValueError), (1.0, TypeError), ("1", TypeError), (True, TypeError)],
)
def test_a_number_its_unsigned_field_cannot_carry_is_refused(
    value: object, raised: type[Exception]
) -> None:
    """SDK-VAL-012: the error names the argument; a value of another type is a TypeError."""
    with pytest.raises(raised, match=r"^count ") as refused:
        convert.uint32("count", value)
    assert refused.type is raised


def test_the_bounds_of_each_number_are_carried() -> None:
    assert convert.uint32("count", 0) == 0
    assert convert.uint32("count", 2**32 - 1) == 2**32 - 1
    assert convert.enum_number("status", -(2**31)) == -(2**31)
    assert convert.enum_number("status", 2**31 - 1) == 2**31 - 1
    with pytest.raises(ValueError, match=r"^status 2147483648 is out of range"):
        convert.enum_number("status", 2**31)


def test_an_enum_given_by_name_is_refused() -> None:
    """SDK-ERR-011: protobuf would take the label as its number; the client refuses the str."""
    with pytest.raises(TypeError, match=r"^status must be int, not str"):
        convert.update_user_status_request("a" * 64, "USER_STATUS_LOCKED")  # type: ignore[arg-type]


_GEOFENCE = ("radius_meters", "enforcement")


@pytest.mark.parametrize(
    ("fields", "raised", "message"),
    [
        ({"opaque_id": "\ud800", "challenge_id": "\ud800"}, UnicodeEncodeError, " in opaque_id$"),
        ({"challenge_id": "\ud800", "ttl_seconds": -1}, UnicodeEncodeError, " in challenge_id$"),
        ({"ttl_seconds": -1, "match_code": 2**32}, ValueError, "^ttl_seconds -1 "),
        ({"match_code": 2**32, "radius_meters": -1}, ValueError, "^match_code 4294967296 "),
        ({"radius_meters": -1, "enforcement": "REQUIRED"}, ValueError, "^radius_meters -1 "),
        ({"enforcement": "REQUIRED", "min_strength": "BIOMETRIC"}, TypeError, "^enforcement "),
        ({"min_strength": "BIOMETRIC", "answer_mode": 2**31}, TypeError, "^min_strength "),
        ({"answer_mode": 2**31}, ValueError, "^answer_mode 2147483648 "),
    ],
)
def test_the_checks_of_a_challenge_request_run_in_order(
    fields: dict[str, Any], raised: type[Exception], message: str
) -> None:
    """SDK-M-IssueAuthChallenge-002: the IDs, TTL, match code and radius, then the enums."""
    geofence = {k: v for k, v in fields.items() if k in _GEOFENCE}
    req = ydentifi.IssueAuthChallengeRequest(
        opaque_id=fields.get("opaque_id", "a" * 64),
        context=b"Approve the transfer",
        min_strength=fields.get("min_strength", ydentifi.AuthStrength.BIOMETRIC),
        ttl_seconds=fields.get("ttl_seconds", 0),
        location_constraint=ydentifi.LocationConstraint(
            latitude=48.9,
            longitude=2.4,
            radius_meters=geofence.get("radius_meters", 500),
            enforcement=geofence.get("enforcement", ydentifi.LocationEnforcement.REQUIRED),
        ),
        match_code=fields.get("match_code", 0),
        challenge_id=fields.get("challenge_id", ""),
        answer_mode=fields.get("answer_mode", ydentifi.AnswerMode.UNSPECIFIED),
    )
    with pytest.raises(raised, match=message) as refused:
        convert.auth_challenge_request(req)
    assert refused.type is raised


@pytest.mark.parametrize(
    "request_type", [ydentifi.IssueEnrollmentInviteRequest, ydentifi.IssueRecoveryInviteRequest]
)
def test_the_opaque_id_of_an_invite_is_checked_before_its_ttl(request_type: Any) -> None:
    """SDK-M-IssueEnrollmentInvite-002 and SDK-M-IssueRecoveryInvite-002."""
    to_request = {
        ydentifi.IssueEnrollmentInviteRequest: convert.enrollment_invite_request,
        ydentifi.IssueRecoveryInviteRequest: convert.recovery_invite_request,
    }[request_type]
    with pytest.raises(UnicodeEncodeError, match=r" in opaque_id$"):
        to_request(request_type(opaque_id="\ud800", ttl_seconds=-1))
    with pytest.raises(ValueError, match=r"^ttl_seconds 4294967296 "):
        to_request(request_type(opaque_id="a" * 64, ttl_seconds=2**32))


def test_a_challenge_request_carries_its_answer_mode() -> None:
    req = ydentifi.IssueAuthChallengeRequest(
        opaque_id="a" * 64,
        context=b"Approve the withdrawal",
        min_strength=ydentifi.AuthStrength.BIOMETRIC,
    )
    assert convert.auth_challenge_request(req).answer_mode == pb.ANSWER_MODE_UNSPECIFIED
    offline = dataclasses.replace(req, answer_mode=ydentifi.AnswerMode.OFFLINE)
    assert convert.auth_challenge_request(offline).answer_mode == pb.ANSWER_MODE_OFFLINE


_EXPIRES = "2026-11-18T12:00:00Z"


@pytest.mark.parametrize(
    ("asked", "answered"),
    [
        (ydentifi.AnswerMode.OFFLINE, pb.ANSWER_MODE_UNSPECIFIED),
        (ydentifi.AnswerMode.UNSPECIFIED, pb.ANSWER_MODE_OFFLINE),
        (ydentifi.AnswerMode.OFFLINE, 2),
    ],
)
def test_a_challenge_of_another_answer_mode_is_refused(
    asked: ydentifi.AnswerMode, answered: int
) -> None:
    response = pb.IssueAuthChallengeResponse(
        challenge_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
        expires_at=_EXPIRES,
        answer_mode=answered,  # type: ignore[arg-type]
    )
    with pytest.raises(ydentifi.MalformedResponseError, match="answer_mode") as refused:
        convert.challenge(response, asked)
    assert not isinstance(refused.value, ydentifi.StatusError)


def test_an_offline_challenge_carries_its_targets() -> None:
    response = pb.IssueAuthChallengeResponse(
        challenge_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
        expires_at=_EXPIRES,
        answer_mode=pb.ANSWER_MODE_OFFLINE,
        offline_targets=[
            pb.OfflineTarget(
                device=pb.OfflineTargetDevice(
                    device_id="d1",
                    name="Work phone",
                    device_model="iPhone17,4",
                    platform=identity_pb2.DEVICE_PLATFORM_IOS,
                ),
                qr_encoded="YOC:1",
            ),
            pb.OfflineTarget(qr_encoded="YOC:2"),
        ],
    )
    challenge = convert.challenge(response, ydentifi.AnswerMode.OFFLINE)
    # The enums are the SDK's own types, not bare numbers: an IntEnum equals
    # its number, so the comparison below would not tell them apart.
    assert type(challenge.answer_mode) is ydentifi.AnswerMode
    assert [type(t.platform) for t in challenge.offline_targets] == [ydentifi.DevicePlatform] * 2
    assert challenge == ydentifi.Challenge(
        challenge_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
        expires_at=dt.datetime(2026, 11, 18, 12, tzinfo=dt.UTC),
        answer_mode=ydentifi.AnswerMode.OFFLINE,
        offline_targets=(
            ydentifi.OfflineTarget(
                device_id="d1",
                name="Work phone",
                model="iPhone17,4",
                platform=ydentifi.DevicePlatform.IOS,
                qr_encoded="YOC:1",
            ),
            ydentifi.OfflineTarget(
                device_id="",
                name="",
                model="",
                platform=ydentifi.DevicePlatform.UNSPECIFIED,
                qr_encoded="YOC:2",
            ),
        ),
    )
    online = pb.IssueAuthChallengeResponse(
        challenge_id="01ARZ3NDEKTSV4RRFFQ69G5FAV", expires_at=_EXPIRES
    )
    assert convert.challenge(online, ydentifi.AnswerMode.UNSPECIFIED).offline_targets == ()


@pytest.mark.parametrize(
    ("symbols", "named"),
    [
        ([], "offline_targets"),
        ([""], "offline_targets.0.qr_encoded"),
        (["YOC:"], "offline_targets.0.qr_encoded"),
        (["YOC:1", "https://example.com/o#YOC:1"], "offline_targets.1.qr_encoded"),
        (["yoc:1"], "offline_targets.0.qr_encoded"),
        (["YOC:1a"], "offline_targets.0.qr_encoded"),
        (["YOC:1\n"], "offline_targets.0.qr_encoded"),
        (["YOA:1"], "offline_targets.0.qr_encoded"),
    ],
)
def test_an_offline_challenge_without_a_usable_target_is_refused(
    symbols: list[str], named: str
) -> None:
    """The terminal has no symbol it may draw: no target, or a text that is not a request symbol."""
    response = pb.IssueAuthChallengeResponse(
        challenge_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
        expires_at=_EXPIRES,
        answer_mode=pb.ANSWER_MODE_OFFLINE,
        offline_targets=[pb.OfflineTarget(qr_encoded=s) for s in symbols],
    )
    with pytest.raises(ydentifi.MalformedResponseError, match="^" + named + ":") as refused:
        convert.challenge(response, ydentifi.AnswerMode.OFFLINE)
    assert not isinstance(refused.value, ydentifi.StatusError)


def test_every_base45_character_may_stand_in_a_request_symbol() -> None:
    response = pb.IssueAuthChallengeResponse(
        challenge_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
        expires_at=_EXPIRES,
        answer_mode=pb.ANSWER_MODE_OFFLINE,
        offline_targets=[
            pb.OfflineTarget(qr_encoded="YOC:0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:")
        ],
    )
    assert len(convert.challenge(response, ydentifi.AnswerMode.OFFLINE).offline_targets) == 1


# An answer symbol's text: the prefix and the Base45 encoding of 80 zero bytes.
_TEXT = "YOA:" + "000" * 40


@pytest.mark.parametrize(
    ("code", "answer_text", "field", "sent"),
    [
        ("01234567", None, "code", "01234567"),
        (None, _TEXT, "counter_qr", _TEXT.encode()),
        (None, _TEXT + "\r\n", "counter_qr", _TEXT.encode()),
        (None, _TEXT + "\n\n", "counter_qr", _TEXT.encode()),
    ],
)
def test_an_offline_answer_goes_in_its_forms_field(
    code: str | None, answer_text: str | None, field: str, sent: object
) -> None:
    request = convert.offline_answer_request("c", "d", code, answer_text)
    assert request.WhichOneof("answer") == field
    assert getattr(request, field) == sent


@pytest.mark.parametrize(
    ("code", "answer_text"),
    [
        ("", None),
        ("1234 5678", None),
        ("1234567", None),
        (chr(0xFF11) * 8, None),
        ("12345678", _TEXT),
        ("", ""),
        (None, _TEXT + " "),
        (None, "\n" + _TEXT),
        (None, "ZOA:" + _TEXT[4:]),
        (None, _TEXT[:-1]),
        (None, _TEXT[:-1] + "a"),
        (None, _TEXT[:-3] + "GGW"),
    ],
)
def test_an_offline_answer_of_the_wrong_form_is_refused(
    code: str | None, answer_text: str | None
) -> None:
    with pytest.raises(
        ydentifi.MalformedOfflineAnswerError,
        match=r"^(the code|the answer text|exactly one of code and answer_text)",
    ) as refused:
        convert.offline_answer_request("c", "d", code, answer_text)
    assert isinstance(refused.value, ValueError)
    assert isinstance(refused.value, ydentifi.YdentifiError)
    assert not isinstance(refused.value, ydentifi.StatusError)


@pytest.mark.parametrize(
    ("code", "answer_text", "field", "sent"),
    [
        ("", _TEXT, "counter_qr", _TEXT.encode()),
        ("12345678", "", "code", "12345678"),
    ],
)
def test_an_empty_form_is_a_form_not_given(
    code: str, answer_text: str, field: str, sent: object
) -> None:
    """SDK-M-SubmitOfflineAnswer-001: an empty code or answer text counts as not given."""
    request = convert.offline_answer_request("c", "d", code, answer_text)
    assert request.WhichOneof("answer") == field
    assert getattr(request, field) == sent


@pytest.mark.parametrize(
    ("code", "answer_text", "message"),
    [
        (None, None, "the code is empty, and no answer text is given"),
        ("", "", "the code is empty, and no answer text is given"),
        (None, "", "the code is empty, and no answer text is given"),
        ("", None, "the code is empty, and no answer text is given"),
        ("12345678", _TEXT, "exactly one of code and answer_text is to be given"),
        ("12345678", "\r\n", "exactly one of code and answer_text is to be given"),
    ],
)
def test_an_offline_answer_of_neither_form_or_both_is_refused(
    code: str | None, answer_text: str | None, message: str
) -> None:
    """Neither form fails as an empty code; a line end alone is an answer text given."""
    with pytest.raises(ydentifi.MalformedOfflineAnswerError) as refused:
        convert.offline_answer_request("c", "d", code, answer_text)
    assert str(refused.value) == message


_BAD = "\ud800"
"""A ``str`` with no UTF-8 encoding: a lone surrogate."""


@pytest.mark.parametrize(
    ("args", "raised", "message"),
    [
        ((_BAD, "d", "1", _TEXT), UnicodeEncodeError, "in challenge_id"),
        (("c", _BAD, "12345678", _TEXT), UnicodeEncodeError, "in device_id"),
        ((_BAD, _BAD, None, None), UnicodeEncodeError, "in challenge_id"),
        (("c", "d", "1234567" + _BAD, _TEXT), ydentifi.MalformedOfflineAnswerError, "^the code "),
        (("c", "d", "12345678", _BAD), ydentifi.MalformedOfflineAnswerError, "^the answer text "),
        (("c", "d", "1", _TEXT[:-1]), ydentifi.MalformedOfflineAnswerError, "^exactly one of"),
        (("c", "d", "", _TEXT[:-1] + "a"), ydentifi.MalformedOfflineAnswerError, "^the answer "),
        (("c", "d", None, "\n"), ydentifi.MalformedOfflineAnswerError, "^the answer text does"),
    ],
)
def test_the_checks_of_an_offline_answer_run_in_order(
    args: tuple[str, str, str | None, str | None], raised: type[Exception], message: str
) -> None:
    """SDK-M-SubmitOfflineAnswer-002: the IDs, the encodings, both forms, the text, the code."""
    with pytest.raises(raised, match=message) as refused:
        convert.offline_answer_request(*args)
    assert refused.type is raised


@pytest.mark.parametrize(
    ("args", "name"),
    [
        ((b"c", "d", "12345678", None), "challenge_id"),
        (("c", b"d", "12345678", None), "device_id"),
        (("c", "d", b"12345678", None), "code"),
        (("c", "d", None, _TEXT.encode()), "answer_text"),
        (("c", "d", 12345678, None), "code"),
    ],
)
def test_an_offline_answer_argument_of_another_type_is_refused(
    args: tuple[object, ...], name: str
) -> None:
    """SDK-ERR-011: an argument that is not a str raises TypeError, not a form refusal."""
    with pytest.raises(TypeError, match=f"^{name} must be str") as refused:
        convert.offline_answer_request(*args)  # type: ignore[arg-type]
    assert refused.type is TypeError
