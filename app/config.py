"""Validated configuration for the multi-user service."""

import base64
import binascii
from functools import lru_cache
import ipaddress
import re
from typing import Annotated, Tuple
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


_VERSIONED_KEY = re.compile(r"v[1-9][0-9]*:[A-Za-z0-9_-]+$")
_KEY_BYTES = 32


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
    environment: str = Field("development", validation_alias="ENVIRONMENT")
    redis_url: str = Field(validation_alias="REDIS_URL")
    telegram_bot_token: str = Field(validation_alias="TG_BOT_TOKEN")
    public_base_url: str = Field(validation_alias="PUBLIC_BASE_URL")
    session_encryption_keys: str = Field(validation_alias="SESSION_ENCRYPTION_KEYS")
    session_encryption_active_version: str = Field(
        validation_alias="SESSION_ENCRYPTION_ACTIVE_VERSION"
    )
    hh_identity_hmac_keys: str = Field(
        validation_alias="HH_IDENTITY_HMAC_KEYS"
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
    robokassa_password2: str = Field(
        "test-placeholder-two", validation_alias="ROBOKASSA_PASSWORD2"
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
    secrets_files_read_only: bool = Field(
        False, validation_alias="SECRETS_FILES_READ_ONLY"
    )

    def __init__(self, **values):
        """Allow explicit field-name construction without adding env aliases."""

        aliases = {
            "database_url": "DATABASE_URL",
            "environment": "ENVIRONMENT",
            "redis_url": "REDIS_URL",
            "telegram_bot_token": "TG_BOT_TOKEN",
            "public_base_url": "PUBLIC_BASE_URL",
            "session_encryption_keys": "SESSION_ENCRYPTION_KEYS",
            "session_encryption_active_version": (
                "SESSION_ENCRYPTION_ACTIVE_VERSION"
            ),
            "hh_identity_hmac_keys": "HH_IDENTITY_HMAC_KEYS",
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
            "robokassa_password2": "ROBOKASSA_PASSWORD2",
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
            "hh_auth_max_global_sessions": "HH_AUTH_MAX_GLOBAL_SESSIONS",
            "hh_auth_max_sessions_per_user": "HH_AUTH_MAX_SESSIONS_PER_USER",
            "hh_login_token_retention_seconds": "HH_LOGIN_TOKEN_RETENTION_SECONDS",
            "hh_auth_cleanup_interval_seconds": "HH_AUTH_CLEANUP_INTERVAL_SECONDS",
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
            "secrets_files_read_only": "SECRETS_FILES_READ_ONLY",
        }
        for field_name, alias in aliases.items():
            if field_name in values and alias not in values:
                values[alias] = values.pop(field_name)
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
            if not self.secrets_files_read_only:
                raise ValueError("production secret files must be read-only")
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
            if any(
                urlsplit(url).scheme != "https"
                or not urlsplit(url).hostname
                or urlsplit(url).hostname.endswith(".invalid")
                or urlsplit(url).hostname.startswith("example.")
                for url in legal_urls
            ):
                raise ValueError("production legal URLs are required")
            if self.robokassa_test_mode:
                raise ValueError("production test payment mode is forbidden")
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
