import base64
import hashlib
from types import SimpleNamespace
import uuid

import pytest
from cryptography.fernet import InvalidToken

import app.security as security


@pytest.fixture(autouse=True)
def encryption_keys(monkeypatch):
    key_v1 = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    key_v2 = base64.urlsafe_b64encode(b"b" * 32).decode().rstrip("=")
    identity_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    settings = SimpleNamespace(
        session_encryption_keys="v1:%s,v2:%s" % (key_v1, key_v2),
        session_encryption_active_version="v1",
        hh_identity_hmac_keys="v1:%s" % identity_key,
        hh_identity_hmac_active_version="v1",
    )
    monkeypatch.setattr(security, "get_settings", lambda: settings)


def test_encrypted_envelope_is_bound_to_user():
    owner_id = uuid.uuid4()
    other_id = uuid.uuid4()
    plaintext = b"candidate-secret-cookie-state"
    envelope = security.encrypt_bytes(owner_id, plaintext)

    assert envelope.startswith("v1.")
    assert plaintext.decode() not in envelope
    assert security.decrypt_bytes(owner_id, envelope) == plaintext
    with pytest.raises(InvalidToken):
        security.decrypt_bytes(other_id, envelope)


def test_decrypt_uses_key_version_recorded_in_envelope(monkeypatch):
    key_v1 = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    first_settings = SimpleNamespace(
        session_encryption_keys="v1:%s" % key_v1,
        session_encryption_active_version="v1",
    )
    monkeypatch.setattr(security, "get_settings", lambda: first_settings)
    user_id = uuid.uuid4()
    envelope = security.encrypt_bytes(user_id, b"rotatable")

    key_v2 = base64.urlsafe_b64encode(b"b" * 32).decode().rstrip("=")
    rotated_settings = SimpleNamespace(
        session_encryption_keys="v1:%s,v2:%s" % (key_v1, key_v2),
        session_encryption_active_version="v2",
    )
    monkeypatch.setattr(security, "get_settings", lambda: rotated_settings)

    assert security.decrypt_bytes(user_id, envelope) == b"rotatable"


def test_encrypt_uses_explicit_active_version_independent_of_key_order(monkeypatch):
    key_v1 = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    key_v2 = base64.urlsafe_b64encode(b"b" * 32).decode().rstrip("=")
    settings = SimpleNamespace(
        session_encryption_keys="v2:%s,v1:%s" % (key_v2, key_v1),
        session_encryption_active_version="v2",
    )
    monkeypatch.setattr(security, "get_settings", lambda: settings)

    assert security.encrypt_bytes(uuid.uuid4(), b"active").startswith("v2.")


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
        security.decrypt_bytes(uuid.uuid4(), envelope)


def test_hash_token_is_sha256_hex_digest():
    token = "single-use-secret"

    assert security.hash_token(token) == hashlib.sha256(token.encode()).hexdigest()
    assert len(security.hash_token(token)) == 64


def test_hh_identity_fingerprint_is_versioned_and_ignores_encryption_rotation(
    monkeypatch,
):
    encryption_v1 = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    encryption_v2 = base64.urlsafe_b64encode(b"b" * 32).decode().rstrip("=")
    identity_key = base64.urlsafe_b64encode(b"i" * 32).decode().rstrip("=")
    first = SimpleNamespace(
        session_encryption_keys="v1:%s,v2:%s"
        % (encryption_v1, encryption_v2),
        session_encryption_active_version="v1",
        hh_identity_hmac_keys="v1:%s" % identity_key,
        hh_identity_hmac_active_version="v1",
    )
    monkeypatch.setattr(security, "get_settings", lambda: first)
    before = security.hash_hh_account_identity("applicant-42")

    rotated = SimpleNamespace(
        session_encryption_keys=first.session_encryption_keys,
        session_encryption_active_version="v2",
        hh_identity_hmac_keys=first.hh_identity_hmac_keys,
        hh_identity_hmac_active_version="v1",
    )
    monkeypatch.setattr(security, "get_settings", lambda: rotated)
    after = security.hash_hh_account_identity("applicant-42")

    assert after == before
    assert after.version == "v1"
    assert len(after.digest) == 64


def test_encryption_rejects_non_32_byte_key(monkeypatch):
    short_key = base64.urlsafe_b64encode(b"short").decode().rstrip("=")
    settings = SimpleNamespace(
        session_encryption_keys="v1:%s" % short_key,
        session_encryption_active_version="v1",
    )
    monkeypatch.setattr(security, "get_settings", lambda: settings)

    with pytest.raises(security.EncryptionConfigurationError, match="32 bytes"):
        security.encrypt_bytes(uuid.uuid4(), b"cookie-state")


def test_decrypt_surfaces_configuration_errors_separately(monkeypatch):
    key = base64.urlsafe_b64encode(b"a" * 32).decode().rstrip("=")
    settings = SimpleNamespace(
        session_encryption_keys="v1:%s" % key,
        session_encryption_active_version="v2",
    )
    monkeypatch.setattr(security, "get_settings", lambda: settings)

    with pytest.raises(security.EncryptionConfigurationError, match="active"):
        security.decrypt_bytes(uuid.uuid4(), "v1.invalid!")


@pytest.mark.parametrize("user_id", [None, "", " ", "user-a", 0])
def test_encryption_requires_internal_uuid_user_identifier(user_id):
    with pytest.raises(ValueError, match="user_id"):
        security.encrypt_bytes(user_id, b"cookie-state")


def test_encryption_purposes_are_cryptographically_separated():
    user_id = uuid.uuid4()
    storage = security.encrypt_bytes(
        user_id, b"state", purpose="hh-storage-state-v1"
    )
    cookie = security.encrypt_bytes(
        user_id, b"state", purpose="hh-web-cookie-v1"
    )

    assert security.decrypt_bytes(
        user_id, storage, purpose="hh-storage-state-v1"
    ) == b"state"
    assert security.decrypt_bytes(
        user_id, cookie, purpose="hh-web-cookie-v1"
    ) == b"state"
    with pytest.raises(InvalidToken):
        security.decrypt_bytes(user_id, storage, purpose="hh-web-cookie-v1")
    with pytest.raises(InvalidToken):
        security.decrypt_bytes(user_id, cookie, purpose="hh-storage-state-v1")


@pytest.mark.parametrize(
    "value",
    [
        "http://example.test",
        "https://user:pass@example.test",
        "https://example.test/path",
        "https://example.test?query=1",
        "https://example.test#fragment",
        "https://example.test:8443",
    ],
)
def test_canonical_https_origin_rejects_unsafe_forms(value):
    with pytest.raises(ValueError):
        security.canonical_https_origin(value, approved_ports=(443,))


def test_canonical_https_origin_normalizes_host_and_approved_port():
    assert (
        security.canonical_https_origin(
            "https://EXAMPLE.test:8443", approved_ports=(443, 8443)
        )
        == "https://example.test:8443"
    )
