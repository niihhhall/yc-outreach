"""HTTP Basic check for the dashboard: constant-time, both parts always compared."""

from __future__ import annotations

import base64
import binascii
import secrets

from pydantic import SecretStr


def check_basic(authorization: str | None, user: SecretStr, password: SecretStr) -> bool:
    """True only for `Basic base64(user:password)` matching the configured pair."""
    if not authorization:
        return False
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "basic" or not token.strip():
        return False
    try:
        decoded = base64.b64decode(token.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    got_user, sep, got_password = decoded.partition(b":")
    if not sep:
        return False
    want_user = user.get_secret_value().encode("utf-8")
    want_password = password.get_secret_value().encode("utf-8")
    if not want_user or not want_password:
        return False  # never a default or empty credential
    user_ok = secrets.compare_digest(got_user, want_user)
    password_ok = secrets.compare_digest(got_password, want_password)
    return user_ok and password_ok
