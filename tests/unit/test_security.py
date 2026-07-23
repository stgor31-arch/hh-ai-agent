import base64
import hashlib
from types import SimpleNamespace

import pytest
from cryptography.fernet import InvalidToken

import app.security as security


@pytest.fixture(autouse=True)
def encryption_keys(monkeypatch):
    key_v1 = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    key_v2 = base64.urlsafe_b64encode(b"b" * 32).decode().rstrip("=")
    settings = SimpleNamespace(session_encryption_keys="v1:%s,v2:%s" % (key_v1, key_v2))
    monkeypatch.setattr(security, "get_settings", lambda: settings)


def test_encrypted_envelope_is_bound_to_user():
    envelope = security.encrypt_bytes("user-a", b"cookie-state")

    assert envelope.startswith("v2.")
    assert security.decrypt_bytes("user-a", envelope) == b"cookie-state"
    with pytest.raises(InvalidToken):
        security.decrypt_bytes("user-b", envelope)


def test_decrypt_uses_key_version_recorded_in_envelope(monkeypatch):
    key_v1 = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    first_settings = SimpleNamespace(session_encryption_keys="v1:%s" % key_v1)
    monkeypatch.setattr(security, "get_settings", lambda: first_settings)
    envelope = security.encrypt_bytes("user-a", b"rotatable")

    key_v2 = base64.urlsafe_b64encode(b"b" * 32).decode().rstrip("=")
    rotated_settings = SimpleNamespace(
        session_encryption_keys="v1:%s,v2:%s" % (key_v1, key_v2)
    )
    monkeypatch.setattr(security, "get_settings", lambda: rotated_settings)

    assert security.decrypt_bytes("user-a", envelope) == b"rotatable"


@pytest.mark.parametrize(
    "envelope",
    [
        "missing-separator",
        "v99.invalid!",
        "v99." + base64.urlsafe_b64encode(b"too-short").decode().rstrip("="),
    ],
)
def test_decrypt_rejects_malformed_or_unknown_envelopes(envelope):
    with pytest.raises(InvalidToken):
        security.decrypt_bytes("user-a", envelope)


def test_hash_token_is_sha256_hex_digest():
    token = "single-use-secret"

    assert security.hash_token(token) == hashlib.sha256(token.encode()).hexdigest()
    assert len(security.hash_token(token)) == 64


def test_encryption_rejects_non_32_byte_key(monkeypatch):
    short_key = base64.urlsafe_b64encode(b"short").decode().rstrip("=")
    settings = SimpleNamespace(session_encryption_keys="v1:%s" % short_key)
    monkeypatch.setattr(security, "get_settings", lambda: settings)

    with pytest.raises(ValueError, match="32 bytes"):
        security.encrypt_bytes("user-a", b"cookie-state")
