"""Durable state values persisted by the multi-user service."""

from enum import Enum


class StringEnum(str, Enum):
    """String-valued enum with stable database values."""


class UserState(StringEnum):
    TERMS_PENDING = "terms_pending"
    HH_PENDING = "hh_pending"
    RESUME_PENDING = "resume_pending"
    PROFILE_PENDING = "profile_pending"
    READY = "ready"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class HHAccountState(StringEnum):
    PENDING = "pending"
    CONNECTED = "connected"
    EXPIRED = "expired"
    CAPTCHA = "captcha"
    REAUTH_REQUIRED = "reauth_required"
    # Compatibility name for status code written before the durable HH auth task.
    RECONNECT_REQUIRED = "reauth_required"
    DELETED = "deleted"


class HHAuthorizationStatus(StringEnum):
    PENDING = "pending"
    ACTIVE = "active"
    COMPLETED = "completed"
    REVOKED = "revoked"
    EXPIRED = "expired"
    FAILED = "failed"


class ResumeProposalState(StringEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class VacancyState(StringEnum):
    FOUND = "found"
    FILTERED = "filtered"
    PREPARED = "prepared"
    DELIVERED = "delivered"
    APPROVED = "approved"
    SUBMITTING = "submitting"
    REJECTED = "rejected"
    SUBMITTED = "submitted"
    SKIPPED = "skipped"
    FAILED = "failed"


class SearchJobState(StringEnum):
    SCHEDULED = "scheduled"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class SubmissionState(StringEnum):
    APPROVED = "approved"
    SUBMITTING = "submitting"
    # Compatibility value for rows written before approval and claim were split.
    CLAIMED = "claimed"
    SUBMITTED = "submitted"
    FAILED = "failed"
    CANCELLED = "cancelled"


class EntitlementKind(StringEnum):
    TRIAL = "trial"
    PAID = "paid"


class SubscriptionState(StringEnum):
    ACTIVE = "active"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"


class PaymentProvider(StringEnum):
    TELEGRAM_STARS = "telegram_stars"
    STARS = "telegram_stars"
    ROBOKASSA = "robokassa"


class PaymentState(StringEnum):
    PENDING = "pending"
    PAID = "paid"
    REFUND_PENDING = "refund_pending"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"


class NotificationState(StringEnum):
    PENDING = "pending"
    SENDING = "sending"
    DELIVERY_UNCERTAIN = "delivery_uncertain"
    SENT = "sent"
    FAILED = "failed"
    DEAD = "dead"
