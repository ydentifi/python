"""The enumerations of the public types.

Each is an :class:`enum.IntEnum` whose values are the protocol's numbers.
"""

from __future__ import annotations

from enum import IntEnum

# The numbers of a protocol enum: the 32-bit signed integers.
_INT32 = range(-(2**31), 2**31)


class _OpenIntEnum(IntEnum):
    """An ``IntEnum`` that keeps a value it has no member for.

    An unknown 32-bit signed integer becomes a member named ``UNKNOWN_<n>``
    that is equal to the number. ``_missing_`` is the standard library's hook
    for this. A number outside the 32-bit signed range is refused with
    ``ValueError``, as a value that is not an integer is.
    """

    @classmethod
    def _missing_(cls, value: object) -> _OpenIntEnum | None:
        if not isinstance(value, int) or isinstance(value, bool) or value not in _INT32:
            return None
        member = int.__new__(cls, value)
        member._name_ = f"UNKNOWN_{value}"
        member._value_ = value
        return member


class UserStatus(_OpenIntEnum):
    """The state of a user."""

    UNSPECIFIED = 0
    ACTIVE = 1
    LOCKED = 2


class DevicePlatform(_OpenIntEnum):
    """The operating system of an enrolled phone."""

    UNSPECIFIED = 0
    IOS = 1
    ANDROID = 2


class DeviceStatus(_OpenIntEnum):
    """The state of an enrolled device."""

    UNSPECIFIED = 0
    ACTIVE = 1
    #: A revoked or replaced device; ``revoke_device`` leaves a device here.
    INACTIVE = 3
    BANNED = 4


class ChallengeStatus(_OpenIntEnum):
    """The state of an authentication challenge.

    The states ``3``, ``4``, ``5``, ``7`` and ``8`` end the challenge, and ``6``
    (``SUPERSEDED``) ends a wait while the challenge stays open;
    :attr:`ChallengeStatus.is_terminal` says whether a state ends a wait.
    """

    UNSPECIFIED = 0
    PENDING = 1
    DELIVERED = 2
    APPROVED = 3
    #: The user refused.
    DENIED = 4
    EXPIRED = 5
    SUPERSEDED = 6
    DISMISSED = 7
    #: The user approved, but a location or match-code check failed; or the
    #: answer submitted to a challenge of ``AnswerMode.OFFLINE`` was not
    #: accepted (``WRONG_OFFLINE_ANSWER``), with no expression.
    #: ChallengeResult.verification_failure identifies the failed check.
    #: This result must not be recorded as a user decline.
    REJECTED = 8

    @property
    def is_terminal(self) -> bool:
        """Whether the state ends a wait.

        ``APPROVED``, ``DENIED``, ``REJECTED``, ``EXPIRED`` and ``DISMISSED``
        end the challenge; ``SUPERSEDED`` ends the wait while the challenge
        stays open.
        """
        return self in _TERMINAL_CHALLENGE_STATUSES


_TERMINAL_CHALLENGE_STATUSES: frozenset[ChallengeStatus] = frozenset(
    {
        ChallengeStatus.APPROVED,
        ChallengeStatus.DENIED,
        ChallengeStatus.REJECTED,
        ChallengeStatus.EXPIRED,
        ChallengeStatus.SUPERSEDED,
        ChallengeStatus.DISMISSED,
    }
)


class ChallengeExpression(_OpenIntEnum):
    """The user's response, recorded separately from verification.

    User approval that fails verification has status ``REJECTED`` and
    expression ``APPROVED``; a wrong offline answer has status ``REJECTED``
    and expression ``UNSPECIFIED``.
    """

    #: No answer of the user's is recorded: the challenge expired, is still
    #: in flight, or received a wrong offline answer.
    UNSPECIFIED = 0
    APPROVED = 1
    DECLINED = 2
    DISMISSED = 3


class DeclineReason(_OpenIntEnum):
    """The user-selected reason for a declined challenge.

    This field is set only on ``DENIED``. A failed check after user approval
    is reported separately as a :class:`VerificationFailure` on ``REJECTED``.
    """

    UNSPECIFIED = 0
    NOT_ME = 1
    SECURITY_CONCERN = 2
    WRONG_DETAILS = 3
    CANCELLED = 4
    # Values 5 through 10 are reserved and must not be reused.


class VerificationFailure(_OpenIntEnum):
    """A verification check that rejected user approval, or a wrong offline answer.

    The value is set only on ``REJECTED`` results.
    """

    UNSPECIFIED = 0
    #: The challenge required a place and the device did not report
    #: being in it. Reporting no place at all counts as not satisfying.
    LOCATION_MISMATCH = 1
    #: The submitted number differs from the issued number. This may indicate
    #: approval of a request originating from another session.
    WRONG_MATCH_CODE = 2
    #: The answer submitted to a challenge of ``AnswerMode.OFFLINE`` was not
    #: accepted: a code that is not the code, an answer symbol that does not
    #: decode or whose signature does not verify, or a device that is not a
    #: target of the challenge or is not active.
    WRONG_OFFLINE_ANSWER = 3


class AnswerMode(_OpenIntEnum):
    """How the user answers a challenge, chosen at issuance."""

    #: The online ceremony: the challenge reaches the user's phones over their
    #: own connections, and a phone answers it with a signed response.
    UNSPECIFIED = 0
    #: The offline ceremony, in which the phone needs no network connection.
    #: The answer returns to the terminal as a code or an answer symbol, and
    #: is submitted with ``submit_offline_answer``.
    OFFLINE = 1


class AuthStrength(_OpenIntEnum):
    """The unlock a phone used, or the weakest one a challenge accepts.

    The server refuses a challenge whose ``min_strength`` is ``UNSPECIFIED``.
    """

    UNSPECIFIED = 0
    DEVICE_ACCESS = 1
    #: Biometric authentication is the highest supported strength.
    BIOMETRIC = 2


class LocationBucket(_OpenIntEnum):
    """Where the phone was, relative to a geofence, as the phone reported it."""

    UNSPECIFIED = 0
    WITHIN_RADIUS = 1
    NEAR = 2
    FAR = 3
    UNAVAILABLE = 4
    DENIED_BY_USER = 5


class LocationAccuracy(_OpenIntEnum):
    """How precise the phone's own location fix was."""

    UNSPECIFIED = 0
    HIGH = 1
    MEDIUM = 2
    LOW = 3


class LocationEnforcement(_OpenIntEnum):
    """How a geofence is applied."""

    UNSPECIFIED = 0
    ADVISORY = 1
    REQUIRED = 2


class ErrorReason(_OpenIntEnum):
    """The server's domain reason for an error, carried by :attr:`StatusError.reason`.

    The error tables in the README say which call sends which. A reason
    this SDK does not name is kept as ``UNKNOWN_<n>``.
    """

    UNSPECIFIED = 0
    USER_NOT_FOUND = 1
    USER_ALREADY_EXISTS = 2
    USER_LOCKED = 3
    MAX_USERS_REACHED = 4
    DEVICE_NOT_FOUND = 20
    MAX_DEVICES_REACHED = 21
    DEVICE_BANNED = 22
    CHALLENGE_NOT_FOUND = 40
    CHALLENGE_ALREADY_TERMINAL = 41
    NO_ACTIVE_DEVICE_FOR_USER = 42
    CHALLENGE_ALREADY_EXISTS = 43
    MIN_STRENGTH_REQUIRED = 44
    DEVICE_INCAPABLE = 45
    AUTH_STRENGTH_REQUIRED = 46
    AUTH_STRENGTH_INSUFFICIENT = 47
    CHALLENGE_TOO_SOON = 48
    ANSWER_MODE_MISMATCH = 49
    NO_OFFLINE_DEVICE_FOR_USER = 50
    TOTP_NOT_ENROLLED = 60
    TOTP_SECRET_KEY_UNAVAILABLE = 61
    TOTP_LOCKED = 62
    ENROLLMENT_INVITE_EXPIRED = 80
    ENROLLMENT_INVITE_ALREADY_EXISTS = 81
    RECOVERY_INVITE_ALREADY_EXISTS = 82
    LICENSE_USER_CAP_REACHED = 100
    LICENSE_EXPIRED = 101
    LICENSE_VIOLATED = 102
    RATE_LIMIT_EXCEEDED = 120
    MTLS_CERT_REFUSED = 140
    MTLS_CERT_EXPIRED = 141
    PERMISSION_DENIED = 142
    INVALID_ARGUMENT = 160
    NOT_IMPLEMENTED = 180
    SERVER_INTERNAL = 181
    SERVER_UNAVAILABLE = 182
    SERVER_TIMEOUT = 183
    APP_VERSION_TOO_OLD = 200


__all__ = [
    "AnswerMode",
    "AuthStrength",
    "ChallengeExpression",
    "ChallengeStatus",
    "DeclineReason",
    "DevicePlatform",
    "DeviceStatus",
    "ErrorReason",
    "LocationAccuracy",
    "LocationBucket",
    "LocationEnforcement",
    "UserStatus",
    "VerificationFailure",
]
