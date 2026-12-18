"""Issues a challenge of the offline ceremony and submits the code the user typed.

Usage: python submit_offline_answer.py OPAQUE_ID
"""

from __future__ import annotations

import sys

import ydentifi
from _common import args, make_client


def main() -> None:
    (opaque_id,) = args("opaque_id")
    with make_client() as client:
        try:
            challenge = client.issue_auth_challenge(
                ydentifi.IssueAuthChallengeRequest(
                    opaque_id=opaque_id,
                    context=b"Withdrawal of 200 EUR at terminal 4",
                    min_strength=ydentifi.AuthStrength.BIOMETRIC,
                    answer_mode=ydentifi.AnswerMode.OFFLINE,
                )
            )
        except ydentifi.FailedPreconditionError as exc:
            if exc.reason != ydentifi.ErrorReason.NO_OFFLINE_DEVICE_FOR_USER:
                raise
            # No try was spent, and the user is asked by the online ceremony
            # or by TOTP instead.
            sys.exit(
                "no device of the user can answer offline: "
                "the user is asked online or by TOTP instead"
            )
        # An offline challenge has at least one target; with two or more,
        # the user picks the phone. The terminal shows the chosen target's
        # symbol as a QR code, and keeps the challenge and the target with
        # the terminal's own session.
        target = challenge.offline_targets[0]
        print(target.qr_encoded)

        code = input("code: ")
        try:
            status = client.submit_offline_answer(
                challenge.challenge_id, target.device_id, code=code
            )
        except ydentifi.MalformedOfflineAnswerError as exc:
            # Nothing was sent, and the challenge is still open.
            print("the code is not 8 digits:", exc)
            return
        print(status.name)


if __name__ == "__main__":
    main()
