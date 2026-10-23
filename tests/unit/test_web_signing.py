"""Signature schemes against the vendors' published test vectors, plus tampering cases."""

from __future__ import annotations

import base64
import hmac
from typing import Any

import pytest

from outreach.web import signing
from outreach.web.settings import decode_svix_secret
from outreach.web.signing import verify_context, verify_slack, verify_svix
from tests.unit.web_helpers import sign_context

# https://docs.svix.com/receiving/verifying-payloads/how-manual
SVIX_SECRET = "whsec_plJ3nmyCDGBKInavdOK15jsl"
SVIX_ID = "msg_loFOjxBNrRLzqYUf"
SVIX_TS = 1731705121
SVIX_BODY = b'{"event_type":"ping","data":{"success":true}}'
SVIX_SIG = "v1,rAvfW3dJ/X/qxhsaXPOyyCGmRKsaKWcsNccKXlIktD0="

# https://docs.slack.dev/authentication/verifying-requests-from-slack
SLACK_SECRET = "8f742231b10e8888abcd99yyyzzz85a5"
SLACK_TS = 1531420618
SLACK_BODY = (
    b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow&channel_id="
    b"G8PSS9T3V&channel_name=foobar&user_id=U2CERLKJA&user_name=roadrunner&command=%2Fwebhook-"
    b"collect&text=&response_url=https%3A%2F%2Fhooks.slack.com%2Fcommands%2FT1DC2JH3J%2F39770"
    b"0885554%2F96rGlfmibIGlgcZRskXaIFfN&trigger_id=398738663015.47445629121.803a0bc887a14d10"
    b"d2c447fce8b6703c"
)
SLACK_SIG = "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503"

KEY = decode_svix_secret(SVIX_SECRET)


def svix(now: float, *, key: bytes = KEY, msg_id: str = SVIX_ID, body: bytes = SVIX_BODY,
         sig: str | None = SVIX_SIG, ts: str | None = str(SVIX_TS)) -> bool:  # fmt: skip
    return verify_svix(key, msg_id, ts, sig, body, now)


def test_svix_doc_vector_and_window() -> None:
    assert svix(SVIX_TS)
    assert svix(SVIX_TS + 299)
    assert svix(SVIX_TS - 299)
    assert not svix(SVIX_TS + 301)
    assert not svix(SVIX_TS - 301)


def test_svix_rejects_tampering() -> None:
    assert not svix(
        SVIX_TS, key=decode_svix_secret("whsec_" + base64.b64encode(b"x" * 24).decode())
    )
    assert not svix(SVIX_TS, body=SVIX_BODY.replace(b"true", b"tru3"))
    assert not svix(SVIX_TS, msg_id="msg_other")
    assert not svix(SVIX_TS, sig="v2," + SVIX_SIG[3:])  # only v1 is accepted
    assert not svix(SVIX_TS, sig=None)
    assert not svix(SVIX_TS, ts=None)
    assert not svix(SVIX_TS, ts="17317051e1")
    assert not svix(SVIX_TS, ts=" 1731705121")
    assert not svix(SVIX_TS, sig="v1,!!!not-base64!!!")
    assert not svix(SVIX_TS, msg_id="")
    assert not svix(SVIX_TS, key=b"")


def test_svix_any_listed_signature_matches() -> None:
    assert svix(SVIX_TS, sig=f"v1,AAAA {SVIX_SIG}")
    assert svix(SVIX_TS, sig=f"v2,xyz {SVIX_SIG}")


def test_svix_secret_decoding() -> None:
    for bad in ("plJ3nmyCDGBKInavdOK15jsl", "whsec_", "whsec_***"):
        with pytest.raises(ValueError, match="whsec_"):
            decode_svix_secret(bad)


def slack(now: float, *, secret: str = SLACK_SECRET, body: bytes = SLACK_BODY,
          sig: str | None = SLACK_SIG, ts: str | None = str(SLACK_TS)) -> bool:  # fmt: skip
    return verify_slack(secret, ts, sig, body, now)


def test_slack_doc_vector_and_window() -> None:
    assert slack(SLACK_TS)
    assert slack(SLACK_TS + 300)
    assert slack(SLACK_TS - 300)
    assert not slack(SLACK_TS + 301)
    assert not slack(SLACK_TS - 301)


def test_slack_rejects_tampering() -> None:
    assert not slack(SLACK_TS, secret="wrong-secret")
    assert not slack(SLACK_TS, body=SLACK_BODY + b"&x=1")
    assert not slack(SLACK_TS, sig=SLACK_SIG[3:])  # missing v0=
    assert not slack(SLACK_TS, sig=None)
    assert not slack(SLACK_TS, ts=None)
    assert not slack(SLACK_TS, ts="abc")


CTX_SECRET = "synthetic-context-dev-secret-01"
CTX_BODY = b'{"event":"monitor.changed"}'


def ctx(now: float, header: str | None, *, secret: str = CTX_SECRET,
        body: bytes = CTX_BODY) -> bool:  # fmt: skip
    return verify_context(secret, header, body, now)


def test_context_dev_scheme() -> None:
    header = sign_context(1000, CTX_BODY, CTX_SECRET)
    assert ctx(1000, header)
    assert ctx(1000, header + ",v0=ignored,x=1")  # unknown fields ignored
    assert ctx(1300, header)
    assert not ctx(1301, header)
    assert not ctx(1000, header, secret="wrong-secret-wrong")
    assert not ctx(1000, header, body=CTX_BODY + b" ")
    assert not ctx(1000, None)
    assert not ctx(1000, "garbage")
    assert not ctx(1000, "t=1000")
    assert not ctx(1000, header.replace("t=1000", "t=x"))


def test_constant_time_compare_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    real = hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(signing.hmac, "compare_digest", spy)
    assert svix(SVIX_TS)
    assert slack(SLACK_TS)
    assert ctx(1000, sign_context(1000, CTX_BODY, CTX_SECRET))
    assert len(calls) == 3
