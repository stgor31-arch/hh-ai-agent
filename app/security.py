"""Tenant-bound encryption and irreversible token hashing.

``SESSION_ENCRYPTION_ACTIVE_VERSION`` explicitly selects the key used for new
envelopes. Every configured key remains available for decrypting older
envelopes during rotation; list order has no security meaning.
"""

import base64
import binascii
import hashlib
import hmac
import os
import uuid
from dataclasses import dataclass
from typing import Dict, Tuple
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings


_NONCE_BYTES = 12
_KEY_BYTES = 32


class EncryptionConfigurationError(ValueError):
    """Raised when the configured encryption keyring is unusable."""


@dataclass(frozen=True)
class HHIdentityFingerprint:
    """A versioned pseudonymous identity safe for durable persistence."""

    version: str
    digest: str


def _decode_base64url(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.b64decode(
            (value + padding).encode("ascii"), altchars=b"-_", validate=True
        )
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise ValueError("invalid base64url value") from exc


def _load_keys() -> Tuple[str, Dict[str, bytes]]:
    keys = {}
    settings = get_settings()
    for entry in settings.session_encryption_keys.split(","):
        try:
            version, encoded_key = entry.split(":", 1)
            key = _decode_base64url(encoded_key)
        except ValueError as exc:
            raise EncryptionConfigurationError(
                "invalid versioned session encryption key"
            ) from exc
        if not version:
            raise EncryptionConfigurationError(
                "session encryption key version cannot be empty"
            )
        if len(key) != _KEY_BYTES:
            raise EncryptionConfigurationError(
                "session encryption keys must decode to exactly 32 bytes"
            )
        if version in keys:
            raise EncryptionConfigurationError(
                "session encryption key versions must be unique"
            )
        keys[version] = key
    if not keys:
        raise EncryptionConfigurationError(
            "at least one session encryption key is required"
        )
    active_version = settings.session_encryption_active_version
    if active_version not in keys:
        raise EncryptionConfigurationError(
            "active session encryption key version is not configured"
        )
    return active_version, keys


def _load_identity_keys() -> Tuple[str, Dict[str, bytes]]:
    keys = {}
    settings = get_settings()
    for entry in settings.hh_identity_hmac_keys.split(","):
        try:
            version, encoded_key = entry.split(":", 1)
            key = _decode_base64url(encoded_key)
        except ValueError as exc:
            raise EncryptionConfigurationError(
                "invalid versioned HH identity HMAC key"
            ) from exc
        if not version or len(key) != _KEY_BYTES or version in keys:
            raise EncryptionConfigurationError(
                "HH identity HMAC keys must be unique versioned 32-byte keys"
            )
        keys[version] = key
    active_version = settings.hh_identity_hmac_active_version
    if active_version not in keys:
        raise EncryptionConfigurationError(
            "active HH identity HMAC key version is not configured"
        )
    return active_version, keys


def _associated_data(user_id, purpose=None) -> bytes:
    try:
        normalized = user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(user_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("user_id must be a valid internal UUID") from exc
    if purpose is None:
        return str(normalized).encode("ascii")
    if (
        not isinstance(purpose, str)
        or not purpose
        or len(purpose) > 64
        or not all(character.isalnum() or character in "-_" for character in purpose)
    ):
        raise ValueError("purpose must be a short stable identifier")
    return ("hh-approval-service:%s:%s" % (purpose, normalized)).encode("ascii")


def encrypt_bytes(user_id, plaintext: bytes, *, purpose=None) -> str:
    """Encrypt bytes with the active key and bind the envelope to one tenant."""

    if not isinstance(plaintext, bytes):
        raise TypeError("plaintext must be bytes")
    active_version, keys = _load_keys()
    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(keys[active_version]).encrypt(
        nonce, plaintext, _associated_data(user_id, purpose)
    )
    payload = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii").rstrip("=")
    return "%s.%s" % (active_version, payload)


def decrypt_bytes(user_id, envelope: str, *, purpose=None) -> bytes:
    """Decrypt a versioned tenant-bound envelope or raise ``InvalidToken``."""

    associated_data = _associated_data(user_id, purpose)
    _, keys = _load_keys()
    try:
        version, encoded_payload = envelope.split(".", 1)
        key = keys[version]
        payload = _decode_base64url(encoded_payload)
        if len(payload) <= _NONCE_BYTES:
            raise ValueError("encrypted payload is too short")
        return AESGCM(key).decrypt(
            payload[:_NONCE_BYTES],
            payload[_NONCE_BYTES:],
            associated_data,
        )
    except (AttributeError, KeyError, TypeError, ValueError, InvalidTag) as exc:
        raise InvalidToken from exc


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest used instead of storing a raw token."""

    return hashlib.sha256(token.encode()).hexdigest()


def hh_account_identity_fingerprints(identity: str):
    """Return active-first fingerprints for safe keyring rotation matching."""

    if not isinstance(identity, str) or not identity:
        raise ValueError("HH account identity is unavailable")
    active_version, keys = _load_identity_keys()
    versions = (active_version,) + tuple(
        sorted(version for version in keys if version != active_version)
    )
    return tuple(
        HHIdentityFingerprint(
            version=version,
            digest=hmac.new(
                keys[version],
                b"hh-account-identity-v1\x00" + identity.encode("ascii"),
                hashlib.sha256,
            ).hexdigest(),
        )
        for version in versions
    )


def hash_hh_account_identity(identity: str) -> HHIdentityFingerprint:
    """HMAC a normalized HH account identifier under a dedicated domain."""

    return hh_account_identity_fingerprints(identity)[0]


def configured_hh_identity_versions():
    """Return configured versions; stored unknown versions force trial closed."""

    _, keys = _load_identity_keys()
    return frozenset(keys)


def canonical_https_origin(value: str, *, approved_ports=(443,)) -> str:
    """Return a strict HTTPS origin with no credential or URL suffix ambiguity."""

    try:
        parts = urlsplit(value)
        port = parts.port or 443
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("invalid HTTPS origin") from exc
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or port not in tuple(approved_ports)
    ):
        raise ValueError("invalid HTTPS origin")
    host = parts.hostname.lower().encode("idna").decode("ascii")
    return "https://%s%s" % (host, "" if port == 443 else ":%d" % port)
