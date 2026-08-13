"""Validated configuration for the multi-user service."""

import base64
import binascii
from functools import lru_cache
import ipaddress
import os
import re
import stat
from typing import Annotated, Optional, Tuple
from urllib.parse import unquote, urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


_VERSIONED_KEY = re.compile(r"v[1-9][0-9]*:[A-Za-z0-9_-]+$")
_KEY_BYTES = 32
_CORE_SECRET_FILES = (
    ("database_url", "database_url_file", "DATABASE_URL"),
    ("telegram_bot_token", "telegram_bot_token_file", "TG_BOT_TOKEN"),
    (
        "session_encryption_keys",
        "session_encryption_keys_file",
        "SESSION_ENCRYPTION_KEYS",
    ),
    (
        "hh_identity_hmac_keys",
        "hh_identity_hmac_keys_file",
        "HH_IDENTITY_HMAC_KEYS",
    ),
    (
        "internal_health_token",
        "internal_health_token_file",
        "INTERNAL_HEALTH_TOKEN",
    ),
)
_OPTIONAL_SECRET_FILES = (
    ("robokassa_password1", "robokassa_password1_file", "ROBOKASSA_PASSWORD1"),
    ("robokassa_password2", "robokassa_password2_file", "ROBOKASSA_PASSWORD2"),
    (
        "hh_display_orchestrator_token",
        "hh_display_orchestrator_token_file",
        "HH_DISPLAY_ORCHESTRATOR_TOKEN",
    ),
)
_ROLE_SECRET_FILES = {
    "api": (
        _CORE_SECRET_FILES[0],
        _CORE_SECRET_FILES[2],
        _CORE_SECRET_FILES[3],
        _CORE_SECRET_FILES[4],
    ),
    "bot": _CORE_SECRET_FILES[:4],
    "scheduler": (_CORE_SECRET_FILES[0],),
    "search-worker": (_CORE_SECRET_FILES[0], _CORE_SECRET_FILES[2]),
    "submission-worker": (
        _CORE_SECRET_FILES[0],
        _CORE_SECRET_FILES[1],
        _CORE_SECRET_FILES[2],
    ),
    "all": _CORE_SECRET_FILES,
}


def _read_secret_file(path, setting_name):
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ValueError("%s secret file is unreadable" % setting_name) from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o400
    ):
        raise ValueError(
            "%s secret file must be owned by the runtime user and read-only"
            % setting_name
        )
    with open(path, "r", encoding="utf-8") as secret:
        value = secret.read().rstrip("\r\n")
    if not value:
        raise ValueError("%s secret file is empty" % setting_name)
    return value


def _is_public_legal_url(value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        return False
    decoded = value
    for _ in range(8):
        if re.search(r"%(?![0-9A-Fa-f]{2})", decoded):
            return False
        next_decoded = unquote(decoded)
        if len(next_decoded) > 4096:
            return False
        if next_decoded == decoded:
            break
        decoded = next_decoded
    else:
        return False
    if "%" in decoded:
        return False
    try:
        parsed = urlsplit(decoded)
        host = parsed.hostname or ""
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    except (AttributeError, TypeError):
        return False
    host_folded = host.casefold()
    decoded = decoded.casefold()
    marker_tokens = tuple(
        token for token in re.split(r"[^a-z0-9]+", decoded) if token
    )
    compact = re.sub(r"[^a-z0-9]+", "", decoded)
    has_marker = (
        any(
            token in {"placeholder", "changeme", "example", "localhost"}
            for token in marker_tokens
        )
        or any(
            left == "change" and right == "me"
            for left, right in zip(marker_tokens, marker_tokens[1:])
        )
        or "placeholder" in compact
        or "changeme" in compact
    )
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or has_marker
        or host_folded == "localhost"
        or host_folded.endswith(
            (".localhost", ".local", ".test", ".invalid")
        )
        or "example" in host_folded.split(".")
    ):
        return False
    if literal is not None and (
        literal.is_private
        or literal.is_loopback
        or literal.is_link_local
        or literal.is_reserved
        or literal.is_unspecified
        or literal.is_multicast
    ):
        return False
    return True


def _decode_base64url(value: str, setting_name="SESSION_ENCRYPTION_KEYS") -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.b64decode(
            (value + padding).encode("ascii"), altchars=b"-_", validate=True
        )
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise ValueError("%s contains invalid base64url" % setting_name) from exc


def _validated_key_versions(value, active_version, setting_name):
    entries = value.split(",")
    if not value or any(_VERSIONED_KEY.fullmatch(entry) is None for entry in entries):
        raise ValueError("%s must contain versioned keys" % setting_name)
    versions = set()
    for entry in entries:
        version, encoded_key = entry.split(":", 1)
        if version in versions:
            raise ValueError("%s versions must be unique" % setting_name)
        versions.add(version)
        if len(_decode_base64url(encoded_key, setting_name)) != _KEY_BYTES:
            raise ValueError("%s must decode to exactly 32 bytes" % setting_name)
    if active_version not in versions:
        raise ValueError("%s active version is not configured" % setting_name)
    return versions


class Settings(BaseSettings):
    """Configuration sourced exclusively from explicit environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="", case_sensitive=True, validate_by_name=True
    )

    database_url: str = Field(validation_alias="DATABASE_URL")
    database_url_file: Optional[str] = Field(
        None, validation_alias="DATABASE_URL_FILE"
    )
    environment: str = Field("development", validation_alias="ENVIRONMENT")
    service_role: str = Field("all", validation_alias="SERVICE_ROLE")
    redis_url: str = Field(validation_alias="REDIS_URL")
    telegram_bot_token: str = Field(validation_alias="TG_BOT_TOKEN")
    telegram_bot_token_file: Optional[str] = Field(
        None, validation_alias="TG_BOT_TOKEN_FILE"
    )
    public_base_url: str = Field(validation_alias="PUBLIC_BASE_URL")
    session_encryption_keys: str = Field(validation_alias="SESSION_ENCRYPTION_KEYS")
    session_encryption_keys_file: Optional[str] = Field(
        None, validation_alias="SESSION_ENCRYPTION_KEYS_FILE"
    )
    session_encryption_active_version: str = Field(
        validation_alias="SESSION_ENCRYPTION_ACTIVE_VERSION"
    )
    hh_identity_hmac_keys: str = Field(
        validation_alias="HH_IDENTITY_HMAC_KEYS"
    )
    hh_identity_hmac_keys_file: Optional[str] = Field(
        None, validation_alias="HH_IDENTITY_HMAC_KEYS_FILE"
    )
    hh_identity_hmac_active_version: str = Field(
        validation_alias="HH_IDENTITY_HMAC_ACTIVE_VERSION"
    )
    search_interval_seconds: int = Field(
        1800, validation_alias="SEARCH_INTERVAL_SECONDS"
    )
    default_timezone: str = Field("Europe/Moscow", validation_alias="DEFAULT_TIMEZONE")
    max_active_profiles: int = Field(3, validation_alias="MAX_ACTIVE_PROFILES")
    trial_card_limit: int = Field(3, validation_alias="TRIAL_CARD_LIMIT")
    trial_response_limit: int = Field(3, validation_alias="TRIAL_RESPONSE_LIMIT")
    subscription_price_stars: int = Field(
        validation_alias="SUBSCRIPTION_PRICE_STARS", gt=0
    )
    regular_price_stars: int = Field(
        validation_alias="REGULAR_PRICE_STARS", gt=0
    )
    robokassa_merchant_login: str = Field(
        "test-merchant", validation_alias="ROBOKASSA_MERCHANT_LOGIN"
    )
    robokassa_password1: str = Field(
        "test-placeholder-one", validation_alias="ROBOKASSA_PASSWORD1"
    )
    robokassa_password1_file: Optional[str] = Field(
        None, validation_alias="ROBOKASSA_PASSWORD1_FILE"
    )
    robokassa_password2: str = Field(
        "test-placeholder-two", validation_alias="ROBOKASSA_PASSWORD2"
    )
    robokassa_password2_file: Optional[str] = Field(
        None, validation_alias="ROBOKASSA_PASSWORD2_FILE"
    )
    robokassa_test_password1: str = Field(
        "test-one", validation_alias="ROBOKASSA_TEST_PASSWORD1"
    )
    robokassa_test_password2: str = Field(
        "test-two", validation_alias="ROBOKASSA_TEST_PASSWORD2"
    )
    robokassa_enabled: bool = Field(
        False, validation_alias="ROBOKASSA_ENABLED"
    )
    robokassa_test_mode: bool = Field(
        False, validation_alias="ROBOKASSA_TEST_MODE"
    )
    robokassa_payment_method: str = Field(
        "full_payment", validation_alias="ROBOKASSA_PAYMENT_METHOD"
    )
    billing_offer_url: str = Field(
        "https://example.invalid/offer", validation_alias="BILLING_OFFER_URL"
    )
    billing_refund_url: str = Field(
        "https://example.invalid/refund", validation_alias="BILLING_REFUND_URL"
    )
    billing_privacy_url: str = Field(
        "https://example.invalid/privacy", validation_alias="BILLING_PRIVACY_URL"
    )
    billing_legal_reviewed: bool = Field(
        False, validation_alias="BILLING_LEGAL_REVIEWED"
    )
    robokassa_receipts_configured: bool = Field(
        False, validation_alias="ROBOKASSA_RECEIPTS_CONFIGURED"
    )
    administrator_telegram_ids: Annotated[Tuple[int, ...], NoDecode] = Field(
        (), validation_alias="ADMIN_TELEGRAM_IDS"
    )
    trial_identity_retention_days: int = Field(
        ge=1,
        le=3650,
        validation_alias="TRIAL_IDENTITY_RETENTION_DAYS",
    )
    trial_identity_legal_reviewed: bool = Field(
        False, validation_alias="TRIAL_IDENTITY_LEGAL_REVIEWED"
    )
    trial_identity_policy_url: str = Field(
        "https://example.invalid/privacy",
        validation_alias="TRIAL_IDENTITY_POLICY_URL",
    )
    hh_auth_enabled: bool = Field(False, validation_alias="HH_AUTH_ENABLED")
    hh_display_orchestrator_url: str = Field(
        "", validation_alias="HH_DISPLAY_ORCHESTRATOR_URL"
    )
    hh_display_public_base_url: str = Field(
        "", validation_alias="HH_DISPLAY_PUBLIC_BASE_URL"
    )
    hh_display_orchestrator_token: str = Field(
        "", validation_alias="HH_DISPLAY_ORCHESTRATOR_TOKEN"
    )
    hh_display_orchestrator_token_file: Optional[str] = Field(
        None, validation_alias="HH_DISPLAY_ORCHESTRATOR_TOKEN_FILE"
    )
    hh_auth_max_global_sessions: int = Field(
        4, ge=1, le=32, validation_alias="HH_AUTH_MAX_GLOBAL_SESSIONS"
    )
    hh_auth_max_sessions_per_user: int = Field(
        1, ge=1, le=2, validation_alias="HH_AUTH_MAX_SESSIONS_PER_USER"
    )
    hh_login_token_retention_seconds: int = Field(
        86400,
        ge=900,
        le=604800,
        validation_alias="HH_LOGIN_TOKEN_RETENTION_SECONDS",
    )
    hh_auth_cleanup_interval_seconds: int = Field(
        60, ge=10, le=600, validation_alias="HH_AUTH_CLEANUP_INTERVAL_SECONDS"
    )
    internal_health_token: str = Field(
        "", validation_alias="INTERNAL_HEALTH_TOKEN"
    )
    internal_health_token_file: Optional[str] = Field(
        None, validation_alias="INTERNAL_HEALTH_TOKEN_FILE"
    )
    operator_name: str = Field(
        "placeholder", validation_alias="OPERATOR_NAME"
    )
    operator_inn: str = Field("placeholder", validation_alias="OPERATOR_INN")
    backup_enabled: bool = Field(False, validation_alias="BACKUP_ENABLED")
    backup_restore_verified: bool = Field(
        False, validation_alias="BACKUP_RESTORE_VERIFIED"
    )
    encryption_key_rotation_confirmed: bool = Field(
        False, validation_alias="ENCRYPTION_KEY_ROTATION_CONFIRMED"
    )
    secure_cookies: bool = Field(False, validation_alias="SECURE_COOKIES")
    tls_enabled: bool = Field(False, validation_alias="TLS_ENABLED")
    trusted_proxy_cidrs: str = Field(
        "", validation_alias="TRUSTED_PROXY_CIDRS"
    )

    def __init__(self, **values):
        """Allow explicit field-name construction without adding env aliases."""

        aliases = {
            "database_url": "DATABASE_URL",
            "database_url_file": "DATABASE_URL_FILE",
            "environment": "ENVIRONMENT",
            "service_role": "SERVICE_ROLE",
            "redis_url": "REDIS_URL",
            "telegram_bot_token": "TG_BOT_TOKEN",
            "telegram_bot_token_file": "TG_BOT_TOKEN_FILE",
            "public_base_url": "PUBLIC_BASE_URL",
            "session_encryption_keys": "SESSION_ENCRYPTION_KEYS",
            "session_encryption_keys_file": "SESSION_ENCRYPTION_KEYS_FILE",
            "session_encryption_active_version": (
                "SESSION_ENCRYPTION_ACTIVE_VERSION"
            ),
            "hh_identity_hmac_keys": "HH_IDENTITY_HMAC_KEYS",
            "hh_identity_hmac_keys_file": "HH_IDENTITY_HMAC_KEYS_FILE",
            "hh_identity_hmac_active_version": (
                "HH_IDENTITY_HMAC_ACTIVE_VERSION"
            ),
            "search_interval_seconds": "SEARCH_INTERVAL_SECONDS",
            "default_timezone": "DEFAULT_TIMEZONE",
            "max_active_profiles": "MAX_ACTIVE_PROFILES",
            "trial_card_limit": "TRIAL_CARD_LIMIT",
            "trial_response_limit": "TRIAL_RESPONSE_LIMIT",
            "subscription_price_stars": "SUBSCRIPTION_PRICE_STARS",
            "regular_price_stars": "REGULAR_PRICE_STARS",
            "robokassa_merchant_login": "ROBOKASSA_MERCHANT_LOGIN",
            "robokassa_password1": "ROBOKASSA_PASSWORD1",
            "robokassa_password1_file": "ROBOKASSA_PASSWORD1_FILE",
            "robokassa_password2": "ROBOKASSA_PASSWORD2",
            "robokassa_password2_file": "ROBOKASSA_PASSWORD2_FILE",
            "robokassa_test_password1": "ROBOKASSA_TEST_PASSWORD1",
            "robokassa_test_password2": "ROBOKASSA_TEST_PASSWORD2",
            "robokassa_test_mode": "ROBOKASSA_TEST_MODE",
            "robokassa_enabled": "ROBOKASSA_ENABLED",
            "robokassa_payment_method": "ROBOKASSA_PAYMENT_METHOD",
            "billing_offer_url": "BILLING_OFFER_URL",
            "billing_refund_url": "BILLING_REFUND_URL",
            "billing_privacy_url": "BILLING_PRIVACY_URL",
            "billing_legal_reviewed": "BILLING_LEGAL_REVIEWED",
            "robokassa_receipts_configured": "ROBOKASSA_RECEIPTS_CONFIGURED",
            "administrator_telegram_ids": "ADMIN_TELEGRAM_IDS",
            "trial_identity_retention_days": "TRIAL_IDENTITY_RETENTION_DAYS",
            "trial_identity_legal_reviewed": "TRIAL_IDENTITY_LEGAL_REVIEWED",
            "trial_identity_policy_url": "TRIAL_IDENTITY_POLICY_URL",
            "hh_auth_enabled": "HH_AUTH_ENABLED",
            "hh_display_orchestrator_url": "HH_DISPLAY_ORCHESTRATOR_URL",
            "hh_display_public_base_url": "HH_DISPLAY_PUBLIC_BASE_URL",
            "hh_display_orchestrator_token": "HH_DISPLAY_ORCHESTRATOR_TOKEN",
            "hh_display_orchestrator_token_file": (
                "HH_DISPLAY_ORCHESTRATOR_TOKEN_FILE"
            ),
            "hh_auth_max_global_sessions": "HH_AUTH_MAX_GLOBAL_SESSIONS",
            "hh_auth_max_sessions_per_user": "HH_AUTH_MAX_SESSIONS_PER_USER",
            "hh_login_token_retention_seconds": "HH_LOGIN_TOKEN_RETENTION_SECONDS",
            "hh_auth_cleanup_interval_seconds": "HH_AUTH_CLEANUP_INTERVAL_SECONDS",
            "internal_health_token": "INTERNAL_HEALTH_TOKEN",
            "internal_health_token_file": "INTERNAL_HEALTH_TOKEN_FILE",
            "operator_name": "OPERATOR_NAME",
            "operator_inn": "OPERATOR_INN",
            "backup_enabled": "BACKUP_ENABLED",
            "backup_restore_verified": "BACKUP_RESTORE_VERIFIED",
            "encryption_key_rotation_confirmed": (
                "ENCRYPTION_KEY_ROTATION_CONFIRMED"
            ),
            "secure_cookies": "SECURE_COOKIES",
            "tls_enabled": "TLS_ENABLED",
            "trusted_proxy_cidrs": "TRUSTED_PROXY_CIDRS",
        }
        for field_name, alias in aliases.items():
            if field_name in values and alias not in values:
                values[alias] = values.pop(field_name)
        for _field_name, file_field_name, value_alias in (
            _CORE_SECRET_FILES + _OPTIONAL_SECRET_FILES
        ):
            file_alias = aliases[file_field_name]
            path = values.get(file_alias) or os.environ.get(file_alias)
            if path:
                values[file_alias] = path
                values[value_alias] = _read_secret_file(path, value_alias)
        super().__init__(**values)

    @field_validator("administrator_telegram_ids", mode="before")
    @classmethod
    def parse_administrator_telegram_ids(cls, value):
        """Parse the comma-separated configured Telegram administrator IDs."""

        if value is None or value == "":
            return ()
        if isinstance(value, str):
            values = tuple(part.strip() for part in value.split(","))
        elif isinstance(value, (tuple, list, set)):
            values = tuple(value)
        else:
            raise ValueError("ADMIN_TELEGRAM_IDS must contain numeric IDs")

        if any(
            isinstance(item, bool)
            or not (
                isinstance(item, int)
                or (isinstance(item, str) and item.isdecimal())
            )
            for item in values
        ):
            raise ValueError("ADMIN_TELEGRAM_IDS must contain numeric IDs")
        return values

    @field_validator("administrator_telegram_ids")
    @classmethod
    def validate_administrator_telegram_ids(cls, values):
        if any(value <= 0 for value in values):
            raise ValueError("ADMIN_TELEGRAM_IDS must contain positive IDs")
        if len(values) != len(set(values)):
            raise ValueError("ADMIN_TELEGRAM_IDS must not contain duplicate IDs")
        return values

    @model_validator(mode="after")
    def validate_versioned_session_keys(self):
        """Validate the complete keyring and its explicit encryption key."""

        _validated_key_versions(
            self.session_encryption_keys,
            self.session_encryption_active_version,
            "SESSION_ENCRYPTION_KEYS",
        )
        public_host = urlsplit(self.public_base_url).hostname or ""
        production_origin = not (
            public_host in ("localhost", "127.0.0.1", "::1")
            or public_host.endswith(".test")
        )
        if self.environment not in ("development", "test", "production"):
            raise ValueError("ENVIRONMENT is invalid")
        if self.service_role not in _ROLE_SECRET_FILES:
            raise ValueError("SERVICE_ROLE is invalid")
        if self.environment == "production":
            public_url = urlsplit(self.public_base_url)
            if (
                public_url.scheme != "https"
                or not public_url.hostname
                or public_url.username is not None
                or public_url.password is not None
                or public_url.query
                or public_url.fragment
            ):
                raise ValueError("production PUBLIC_BASE_URL must use HTTPS")
            if not self.backup_enabled:
                raise ValueError("production backups must be enabled")
            if not self.backup_restore_verified:
                raise ValueError("production backup restore must be verified")
            if not self.encryption_key_rotation_confirmed:
                raise ValueError("production encryption key rotation is required")
            if not self.secure_cookies:
                raise ValueError("production secure cookies are required")
            if not self.tls_enabled:
                raise ValueError("production TLS is required")
            try:
                proxy_networks = tuple(
                    ipaddress.ip_network(item.strip(), strict=True)
                    for item in self.trusted_proxy_cidrs.split(",")
                    if item.strip()
                )
            except ValueError as exc:
                raise ValueError(
                    "production trusted proxies are invalid"
                ) from exc
            if not proxy_networks or any(
                not network.is_private
                or (
                    network.version == 4 and network.prefixlen < 24
                )
                or (
                    network.version == 6 and network.prefixlen < 64
                )
                for network in proxy_networks
            ):
                raise ValueError("production trusted proxies are required")
            required_secret_files = _ROLE_SECRET_FILES[self.service_role]
            for field_name, file_field_name, setting_name in required_secret_files:
                path = getattr(self, file_field_name)
                if not path:
                    raise ValueError(
                        "production %s must use a secret file" % setting_name
                    )
                _read_secret_file(path, setting_name)
                if not getattr(self, field_name):
                    raise ValueError(
                        "production %s secret is empty" % setting_name
                    )
            if (
                _CORE_SECRET_FILES[4] in required_secret_files
                and len(self.internal_health_token) < 32
            ):
                raise ValueError("production internal health token is too short")
            operator_values = (self.operator_name, self.operator_inn)
            if any(
                not value.strip()
                or "placeholder" in value.casefold()
                or "example" in value.casefold()
                for value in operator_values
            ) or not (
                self.operator_inn.isdecimal()
                and len(self.operator_inn) in (10, 12)
            ):
                raise ValueError("production operator values are required")
            legal_urls = (
                self.billing_offer_url,
                self.billing_refund_url,
                self.billing_privacy_url,
                self.trial_identity_policy_url,
            )
            if any(not _is_public_legal_url(url) for url in legal_urls):
                raise ValueError("production legal URLs are required")
            if self.robokassa_test_mode:
                raise ValueError("production test payment mode is forbidden")
            if (
                self.service_role in ("all", "api", "bot")
                and self.robokassa_enabled
                and not self.robokassa_test_mode
            ):
                for _field, file_field, setting_name in (
                    _OPTIONAL_SECRET_FILES[:2]
                ):
                    path = getattr(self, file_field)
                    if not path:
                        raise ValueError(
                            "production %s must use a secret file"
                            % setting_name
                        )
                    _read_secret_file(path, setting_name)
            if (
                self.service_role in ("all", "api", "bot")
                and self.hh_auth_enabled
            ):
                path = self.hh_display_orchestrator_token_file
                if not path:
                    raise ValueError(
                        "production HH_DISPLAY_ORCHESTRATOR_TOKEN "
                        "must use a secret file"
                    )
                _read_secret_file(path, "HH_DISPLAY_ORCHESTRATOR_TOKEN")
        if production_origin:
            if not self.trial_identity_legal_reviewed:
                raise ValueError("retention legal review is required")
            policy = urlsplit(self.trial_identity_policy_url)
            if (
                policy.scheme != "https"
                or not policy.hostname
                or policy.hostname.endswith(".invalid")
                or policy.hostname.startswith("example.")
                or "placeholder" in policy.hostname
                or policy.username is not None
                or policy.password is not None
                or policy.fragment
            ):
                raise ValueError("retention policy URL must be secure HTTPS")
        _validated_key_versions(
            self.hh_identity_hmac_keys,
            self.hh_identity_hmac_active_version,
            "HH_IDENTITY_HMAC_KEYS",
        )
        if self.hh_auth_enabled:
            try:
                orchestrator = urlsplit(self.hh_display_orchestrator_url)
                loopback = orchestrator.hostname in ("127.0.0.1", "::1", "localhost")
                orchestrator_valid = (
                    orchestrator.username is None
                    and orchestrator.password is None
                    and not orchestrator.query
                    and not orchestrator.fragment
                    and orchestrator.path in ("", "/")
                    and (
                        orchestrator.scheme == "https"
                        or (orchestrator.scheme == "http" and loopback)
                    )
                )
                from app.security import canonical_https_origin

                display_origin = canonical_https_origin(
                    self.hh_display_public_base_url
                )
                application_origin = canonical_https_origin(self.public_base_url)
            except (AttributeError, TypeError, ValueError):
                orchestrator_valid = False
            if not orchestrator_valid:
                raise ValueError("HH display origins are not secure")
            if len(self.hh_display_orchestrator_token) < 32:
                raise ValueError("HH display orchestrator token is too short")
            if display_origin == application_origin:
                raise ValueError(
                    "application and display origins must be distinct"
                )
        if self.hh_auth_max_sessions_per_user > self.hh_auth_max_global_sessions:
            raise ValueError("HH per-user session cap cannot exceed global cap")
        if self.regular_price_stars < self.subscription_price_stars:
            raise ValueError(
                "REGULAR_PRICE_STARS cannot be below SUBSCRIPTION_PRICE_STARS"
            )
        if self.robokassa_enabled and not self.robokassa_test_mode:
            secrets = (
                self.robokassa_merchant_login,
                self.robokassa_password1,
                self.robokassa_password2,
            )
            if any(len(value) < 8 or "placeholder" in value for value in secrets):
                raise ValueError("production Robokassa credentials are required")
            if not (
                self.robokassa_receipts_configured and self.billing_legal_reviewed
            ):
                raise ValueError(
                    "production billing requires receipts and reviewed legal documents"
                )
            for url in (
                self.billing_offer_url,
                self.billing_refund_url,
                self.billing_privacy_url,
            ):
                if (
                    not url.startswith("https://")
                    or "example.invalid" in url
                ):
                    raise ValueError("production billing legal URLs are required")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide validated settings instance."""

    return Settings()
