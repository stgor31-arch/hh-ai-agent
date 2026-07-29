"""PostgreSQL ORM entities for tenant-owned service state."""

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.enums import (
    EntitlementKind,
    HHAccountState,
    HHAuthorizationStatus,
    NotificationState,
    PaymentProvider,
    PaymentState,
    ResumeProposalState,
    SearchJobState,
    SubmissionState,
    SubscriptionState,
    UserState,
    VacancyState,
)


def _enum_type(enum_class, name: str) -> SAEnum:
    return SAEnum(
        enum_class,
        name=name,
        native_enum=False,
        create_constraint=True,
        values_callable=lambda members: [member.value for member in members],
    )


class Base(DeclarativeBase):
    pass


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class UpdatedAtMixin(CreatedAtMixin):
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class User(UpdatedAtMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("telegram_id", name="uq_users_telegram_id"),
        UniqueConstraint("launch_slot", name="uq_users_launch_slot"),
        CheckConstraint(
            "launch_slot IS NULL OR launch_slot BETWEEN 1 AND 100",
            name="ck_users_launch_slot",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[UserState] = mapped_column(
        _enum_type(UserState, "user_state"),
        nullable=False,
        default=UserState.TERMS_PENDING,
        server_default=UserState.TERMS_PENDING.value,
    )
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Europe/Moscow", server_default="Europe/Moscow"
    )
    offer_version: Mapped[Optional[str]] = mapped_column(String(64))
    privacy_version: Mapped[Optional[str]] = mapped_column(String(64))
    consent_version: Mapped[Optional[str]] = mapped_column(String(64))
    consented_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    trial_cards_delivered: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    trial_responses_submitted: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    launch_eligible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    launch_slot: Mapped[Optional[int]] = mapped_column(SmallInteger)
    identity_conflicted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    suspended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class Invitation(CreatedAtMixin, Base):
    __tablename__ = "invitations"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_invitations_token_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    issued_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    redeemed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    redeemed_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT")
    )


class HHLoginToken(CreatedAtMixin, Base):
    __tablename__ = "hh_login_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_hh_login_tokens_token_hash"),
        CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_hh_login_tokens_token_hash_sha256",
        ),
        Index("ix_hh_login_tokens_user_expires", "user_id", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class HHAuthorizationSession(UpdatedAtMixin, Base):
    __tablename__ = "hh_authorization_sessions"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "generation", name="uq_hh_authorization_user_generation"
        ),
        UniqueConstraint("nonce_hash", name="uq_hh_authorization_nonce_hash"),
        UniqueConstraint("runtime_id", name="uq_hh_authorization_runtime_id"),
        CheckConstraint("generation > 0", name="ck_hh_authorization_generation"),
        CheckConstraint(
            "nonce_hash ~ '^[0-9a-f]{64}$'",
            name="ck_hh_authorization_nonce_sha256",
        ),
        Index(
            "ix_hh_authorization_status_expires",
            "status",
            "expires_at",
        ),
        Index(
            "ix_hh_authorization_destroy_pending",
            "destroy_pending",
            "updated_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    nonce_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime_id: Mapped[Optional[str]] = mapped_column(String(128))
    status: Mapped[HHAuthorizationStatus] = mapped_column(
        _enum_type(HHAuthorizationStatus, "hh_authorization_status"),
        nullable=False,
        default=HHAuthorizationStatus.PENDING,
        server_default=HHAuthorizationStatus.PENDING.value,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    destroy_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    destroy_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    destroy_last_error: Mapped[Optional[str]] = mapped_column(String(500))
    destroyed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class HHAccount(UpdatedAtMixin, Base):
    __tablename__ = "hh_accounts"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_hh_accounts_user"),
        CheckConstraint(
            "(hh_identity_hash IS NULL AND hh_identity_version IS NULL) OR "
            "(hh_identity_hash ~ '^[0-9a-f]{64}$' "
            "AND hh_identity_version ~ '^v[1-9][0-9]*$')",
            name="ck_hh_accounts_identity_fingerprint",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[HHAccountState] = mapped_column(
        _enum_type(HHAccountState, "hh_account_state"),
        nullable=False,
        default=HHAccountState.PENDING,
        server_default=HHAccountState.PENDING.value,
    )
    hh_identity_hash: Mapped[Optional[str]] = mapped_column(String(64))
    hh_identity_version: Mapped[Optional[str]] = mapped_column(String(16))
    identity_conflicted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    encrypted_session: Mapped[Optional[str]] = mapped_column(Text)
    session_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    last_connected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    last_error_code: Mapped[Optional[str]] = mapped_column(String(64))
    captcha_detected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    auth_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    session_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    session_ciphertext_hash: Mapped[Optional[str]] = mapped_column(String(64))


class TrialIdentity(UpdatedAtMixin, Base):
    """Active anti-abuse binding for one Telegram and one HH identity."""

    __tablename__ = "trial_identities"
    __table_args__ = (
        UniqueConstraint("telegram_id", name="uq_trial_identities_telegram"),
        UniqueConstraint(
            "hh_identity_version",
            "hh_identity_hash",
            name="uq_trial_identities_hh",
        ),
        CheckConstraint(
            "(hh_identity_hash IS NULL AND hh_identity_version IS NULL) OR "
            "(hh_identity_hash ~ '^[0-9a-f]{64}$' "
            "AND hh_identity_version ~ '^v[1-9][0-9]*$')",
            name="ck_trial_identities_hh_fingerprint",
        ),
        CheckConstraint(
            "cards_delivered BETWEEN 0 AND 3",
            name="ck_trial_identities_cards",
        ),
        CheckConstraint(
            "responses_submitted BETWEEN 0 AND 3",
            name="ck_trial_identities_responses",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    hh_identity_hash: Mapped[Optional[str]] = mapped_column(String(64))
    hh_identity_version: Mapped[Optional[str]] = mapped_column(String(16))
    identity_conflicted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    cards_delivered: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    responses_submitted: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class AccountDeletionRequest(CreatedAtMixin, Base):
    """Hashed, user-bound two-step deletion request and resumable tombstone."""

    __tablename__ = "account_deletion_requests"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_account_deletion_requests_user"),
        UniqueConstraint("token_hash", name="uq_account_deletion_requests_token"),
        CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_deletion_requests_token_hash",
        ),
        CheckConstraint(
            "completed_token_hash IS NULL OR "
            "completed_token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_deletion_requests_completed_token_hash",
        ),
        CheckConstraint(
            "trial_identity_digest IS NULL OR "
            "trial_identity_digest ~ '^[0-9a-f]{64}$'",
            name="ck_account_deletion_requests_trial_digest",
        ),
        CheckConstraint(
            "(trial_identity_digest IS NULL) = "
            "(trial_digest_expires_at IS NULL)",
            name="ck_account_deletion_requests_trial_digest_pair",
        ),
        Index("ix_account_deletion_requests_expires", "expires_at"),
        Index(
            "ix_account_deletion_requests_trial_expiry",
            "trial_digest_expires_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    stopped_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    external_destroyed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_token_hash: Mapped[Optional[str]] = mapped_column(String(64))
    trial_identity_digest: Mapped[Optional[str]] = mapped_column(String(64))
    trial_digest_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )


class Resume(UpdatedAtMixin, Base):
    __tablename__ = "resumes"
    __table_args__ = (
        UniqueConstraint("user_id", "hh_resume_id", name="uq_resumes_user_hh_id"),
        UniqueConstraint("id", "user_id", name="uq_resumes_id_user"),
        CheckConstraint(
            "artifact_digest IS NULL OR artifact_digest ~ '^[0-9a-f]{64}$'",
            name="ck_resumes_artifact_digest_sha256",
        ),
        ForeignKeyConstraint(
            ["current_summary_version_id", "user_id", "id"],
            [
                "resume_summary_versions.id",
                "resume_summary_versions.user_id",
                "resume_summary_versions.resume_id",
            ],
            name="fk_resumes_current_summary_version_user",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    hh_resume_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    hh_url: Mapped[Optional[str]] = mapped_column(Text)
    encrypted_artifact: Mapped[Optional[str]] = mapped_column(Text)
    artifact_digest: Mapped[Optional[str]] = mapped_column(String(64))
    candidate_summary_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    current_summary_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True)
    )
    summary_confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class PDFDecodeLease(CreatedAtMixin, Base):
    __tablename__ = "pdf_decode_leases"
    __table_args__ = (
        CheckConstraint(
            "lease_token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_pdf_decode_leases_token_sha256",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_pdf_decode_leases_positive_ttl",
        ),
        Index("ix_pdf_decode_leases_expires", "expires_at"),
        Index("ix_pdf_decode_leases_user_expires", "user_id", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    lease_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ResumeSummaryProposal(UpdatedAtMixin, Base):
    __tablename__ = "resume_summary_proposals"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "user_id",
            "resume_id",
            name="uq_resume_summary_proposals_id_user_resume",
        ),
        UniqueConstraint(
            "resume_id",
            "idempotency_key_hash",
            name="uq_resume_summary_proposals_idempotency",
        ),
        UniqueConstraint("claim_id", name="uq_resume_summary_proposals_claim"),
        ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_resume_summary_proposals_resume_user",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "source_digest ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_proposals_source_sha256",
        ),
        CheckConstraint(
            "idempotency_key_hash ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_proposals_idempotency_sha256",
        ),
        CheckConstraint(
            "requested_by_user_id = user_id",
            name="ck_resume_summary_proposals_requester_owner",
        ),
        CheckConstraint(
            "(state = 'pending' AND claim_id IS NOT NULL "
            "AND claim_expires_at IS NOT NULL AND summary_encrypted IS NULL "
            "AND failure_code IS NULL) OR "
            "(state = 'succeeded' AND claim_id IS NULL "
            "AND claim_expires_at IS NULL AND summary_encrypted IS NOT NULL "
            "AND failure_code IS NULL) OR "
            "(state = 'failed' AND claim_id IS NULL "
            "AND claim_expires_at IS NULL AND summary_encrypted IS NULL "
            "AND failure_code IS NOT NULL)",
            name="ck_resume_summary_proposals_state_payload",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    resume_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[ResumeProposalState] = mapped_column(
        _enum_type(ResumeProposalState, "resume_proposal_state"),
        nullable=False,
        default=ResumeProposalState.PENDING,
        server_default=ResumeProposalState.PENDING.value,
    )
    summary_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    model_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model_name: Mapped[str] = mapped_column(String(200), nullable=False)
    requested_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    claim_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    claim_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    failure_code: Mapped[Optional[str]] = mapped_column(String(64))


class ResumeSummaryVersion(CreatedAtMixin, Base):
    __tablename__ = "resume_summary_versions"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "user_id",
            "resume_id",
            name="uq_resume_summary_versions_id_user_resume",
        ),
        UniqueConstraint(
            "resume_id",
            "version",
            name="uq_resume_summary_versions_resume_version",
        ),
        UniqueConstraint(
            "proposal_id",
            name="uq_resume_summary_versions_proposal",
        ),
        UniqueConstraint(
            "resume_id",
            "confirmation_idempotency_hash",
            name="uq_resume_summary_versions_confirmation_idempotency",
        ),
        ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_resume_summary_versions_resume_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["proposal_id", "user_id", "resume_id"],
            [
                "resume_summary_proposals.id",
                "resume_summary_proposals.user_id",
                "resume_summary_proposals.resume_id",
            ],
            name="fk_resume_summary_versions_proposal_user_resume",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "version > 0",
            name="ck_resume_summary_versions_positive",
        ),
        CheckConstraint(
            "source_digest ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_versions_source_sha256",
        ),
        CheckConstraint(
            "confirmation_idempotency_hash ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_versions_confirmation_sha256",
        ),
        CheckConstraint(
            "confirmed_by_user_id = user_id",
            name="ck_resume_summary_versions_confirmer_owner",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    resume_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    proposal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    summary_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    confirmed_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    confirmation_idempotency_hash: Mapped[str] = mapped_column(
        String(64), nullable=False
    )
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SearchProfile(UpdatedAtMixin, Base):
    __tablename__ = "search_profiles"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_search_profiles_id_user"),
        ForeignKeyConstraint(
            ["current_version_id", "user_id"],
            ["search_profile_versions.id", "search_profile_versions.user_id"],
            name="fk_search_profiles_current_version_user",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        Index("ix_search_profiles_due", "next_run_at", postgresql_where="is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    current_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class SearchProfileVersion(CreatedAtMixin, Base):
    __tablename__ = "search_profile_versions"
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "version", name="uq_search_profile_versions_number"
        ),
        UniqueConstraint(
            "id", "user_id", name="uq_search_profile_versions_id_user"
        ),
        ForeignKeyConstraint(
            ["profile_id", "user_id"],
            ["search_profiles.id", "search_profiles.user_id"],
            name="fk_search_profile_versions_profile_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_search_profile_versions_resume_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint("version > 0", name="ck_search_profile_versions_positive"),
        CheckConstraint(
            "minimum_salary_rub IS NULL OR minimum_salary_rub > 0",
            name="ck_search_profile_versions_salary_positive",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    queries: Mapped[List[str]] = mapped_column(JSONB, nullable=False)
    target_titles: Mapped[List[str]] = mapped_column(JSONB, nullable=False)
    hh_area_id: Mapped[str] = mapped_column(String(64), nullable=False)
    hh_area_name: Mapped[str] = mapped_column(String(255), nullable=False)
    minimum_salary_rub: Mapped[Optional[int]] = mapped_column(Integer)
    include_without_salary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    work_formats: Mapped[List[str]] = mapped_column(JSONB, nullable=False)
    resume_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    additional_preferences: Mapped[Optional[str]] = mapped_column(Text)


class SearchProfileDraft(UpdatedAtMixin, Base):
    __tablename__ = "search_profile_drafts"
    __table_args__ = (
        UniqueConstraint("profile_id", name="uq_search_profile_drafts_profile"),
        ForeignKeyConstraint(
            ["profile_id", "user_id"],
            ["search_profiles.id", "search_profiles.user_id"],
            name="fk_search_profile_drafts_profile_user",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    draft_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    values: Mapped[Dict[str, Any]] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SearchJob(UpdatedAtMixin, Base):
    """Durable schedule and lease; Redis is only a wake-up transport."""

    __tablename__ = "search_jobs"
    __table_args__ = (
        UniqueConstraint(
            "profile_version_id",
            "scheduled_slot",
            name="uq_search_jobs_version_slot",
        ),
        UniqueConstraint("claim_id", name="uq_search_jobs_claim"),
        ForeignKeyConstraint(
            ["profile_id", "user_id"],
            ["search_profiles.id", "search_profiles.user_id"],
            name="fk_search_jobs_profile_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["profile_version_id", "user_id"],
            ["search_profile_versions.id", "search_profile_versions.user_id"],
            name="fk_search_jobs_profile_version_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_search_jobs_attempts"),
        Index("ix_search_jobs_dispatch", "state", "enqueued_at", "scheduled_slot"),
        Index("ix_search_jobs_lease", "state", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    profile_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    profile_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    scheduled_slot: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    state: Mapped[SearchJobState] = mapped_column(
        _enum_type(SearchJobState, "search_job_state"),
        nullable=False,
        default=SearchJobState.SCHEDULED,
        server_default=SearchJobState.SCHEDULED.value,
    )
    enqueued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    claim_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[Optional[str]] = mapped_column(String(64))
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class Vacancy(UpdatedAtMixin, Base):
    __tablename__ = "vacancies"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "hh_vacancy_id",
            "resume_id",
            name="uq_user_vacancy_resume",
        ),
        UniqueConstraint("id", "user_id", name="uq_vacancies_id_user"),
        ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_vacancies_resume_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["profile_version_id", "user_id"],
            ["search_profile_versions.id", "search_profile_versions.user_id"],
            name="fk_vacancies_profile_version_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["confirmed_summary_version_id", "user_id", "resume_id"],
            [
                "resume_summary_versions.id",
                "resume_summary_versions.user_id",
                "resume_summary_versions.resume_id",
            ],
            name="fk_vacancies_confirmed_summary_user_resume",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["ai_claim_summary_version_id", "user_id", "resume_id"],
            [
                "resume_summary_versions.id",
                "resume_summary_versions.user_id",
                "resume_summary_versions.resume_id",
            ],
            name="fk_vacancies_ai_claim_summary_user_resume",
            ondelete="CASCADE",
        ),
        UniqueConstraint("ai_claim_id", name="uq_vacancies_ai_claim"),
        CheckConstraint(
            "(ai_claim_id IS NULL AND ai_claim_kind IS NULL "
            "AND ai_claim_source_state IS NULL "
            "AND ai_claim_expires_at IS NULL "
            "AND ai_claim_summary_version_id IS NULL "
            "AND ai_claim_profile_version_id IS NULL) OR "
            "(ai_claim_id IS NOT NULL "
            "AND ai_claim_kind IN ('relevance', 'letter') "
            "AND ai_claim_source_state = 'found' "
            "AND state = ai_claim_source_state "
            "AND ai_claim_expires_at IS NOT NULL "
            "AND ai_claim_summary_version_id = confirmed_summary_version_id "
            "AND ai_claim_profile_version_id IS NOT DISTINCT FROM profile_version_id)",
            name="ck_vacancies_ai_claim_consistent",
        ),
        Index("ix_vacancies_user_state", "user_id", "state"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    hh_vacancy_id: Mapped[str] = mapped_column(String(128), nullable=False)
    resume_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    profile_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    confirmed_summary_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True)
    )
    state: Mapped[VacancyState] = mapped_column(
        _enum_type(VacancyState, "vacancy_state"),
        nullable=False,
        default=VacancyState.FOUND,
        server_default=VacancyState.FOUND.value,
    )
    title: Mapped[Optional[str]] = mapped_column(String(255))
    employer_name: Mapped[Optional[str]] = mapped_column(String(255))
    hh_url: Mapped[Optional[str]] = mapped_column(Text)
    extracted_data_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    evaluation_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    letter_text_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    found_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    filtered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    delivery_reserved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    delivery_entitlement_kind: Mapped[Optional[EntitlementKind]] = mapped_column(
        _enum_type(EntitlementKind, "vacancy_delivery_entitlement_kind")
    )
    telegram_message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    decision_callback_id: Mapped[Optional[str]] = mapped_column(String(128))
    failure_code: Mapped[Optional[str]] = mapped_column(String(64))
    terminal_failure_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    ai_claim_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    ai_claim_kind: Mapped[Optional[str]] = mapped_column(String(32))
    ai_claim_source_state: Mapped[Optional[str]] = mapped_column(String(32))
    ai_claim_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    ai_claim_summary_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True)
    )
    ai_claim_profile_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True)
    )


class VacancyEvent(CreatedAtMixin, Base):
    """One immutable durable identity for each discovery lifecycle event."""

    __tablename__ = "vacancy_events"
    __table_args__ = (
        UniqueConstraint(
            "vacancy_id", "event_type", name="uq_vacancy_events_type"
        ),
        ForeignKeyConstraint(
            ["vacancy_id", "user_id"],
            ["vacancies.id", "vacancies.user_id"],
            name="fk_vacancy_events_vacancy_user",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["profile_version_id", "user_id"],
            ["search_profile_versions.id", "search_profile_versions.user_id"],
            name="fk_vacancy_events_profile_version_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "event_type IN ("
            "'found', 'filtered', 'delivered', 'approved', 'rejected', "
            "'submitting', 'submitted', 'failure', 'submission_failure'"
            ")",
            name="ck_vacancy_events_type",
        ),
        Index("ix_vacancy_events_user_time", "user_id", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    vacancy_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    profile_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    failure_code: Mapped[Optional[str]] = mapped_column(String(64))


class SubmissionAttempt(UpdatedAtMixin, Base):
    __tablename__ = "submission_attempts"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "vacancy_id", name="uq_submission_attempts_user_vacancy"
        ),
        UniqueConstraint("claim_id", name="uq_submission_attempts_claim"),
        ForeignKeyConstraint(
            ["vacancy_id", "user_id"],
            ["vacancies.id", "vacancies.user_id"],
            name="fk_submission_attempts_vacancy_user",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    vacancy_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    state: Mapped[SubmissionState] = mapped_column(
        _enum_type(SubmissionState, "submission_state"),
        nullable=False,
        default=SubmissionState.CLAIMED,
        server_default=SubmissionState.CLAIMED.value,
    )
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    claim_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    claimed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    claim_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    hh_evidence: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB)
    error_class: Mapped[Optional[str]] = mapped_column(String(128))
    error_detail: Mapped[Optional[str]] = mapped_column(Text)
    retry_classification: Mapped[Optional[str]] = mapped_column(String(64))
    terminal_failure_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class BillingQuote(CreatedAtMixin, Base):
    """Immutable server quote; the single-use raw payload is never persisted."""

    __tablename__ = "billing_quotes"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_billing_quotes_id_user"),
        UniqueConstraint(
            "invoice_payload_hash", name="uq_billing_quotes_invoice_payload_hash"
        ),
        UniqueConstraint(
            "pre_checkout_query_id",
            name="uq_billing_quotes_pre_checkout_query",
        ),
        CheckConstraint("gross_amount > 0", name="ck_billing_quotes_positive_amount"),
        CheckConstraint(
            "quoted_ends_at > quoted_starts_at",
            name="ck_billing_quotes_positive_period",
        ),
        CheckConstraint(
            "invoice_payload_hash ~ '^[0-9a-f]{64}$'",
            name="ck_billing_quotes_invoice_payload_sha256",
        ),
        CheckConstraint(
            "regular_reference_rub = 700 AND launch_reference_rub = 290",
            name="ck_billing_quotes_launch_reference",
        ),
        CheckConstraint(
            "(promotion_reserved_at IS NULL AND "
            "promotion_reservation_expires_at IS NULL) OR "
            "(promotion_reserved_at IS NOT NULL AND "
            "promotion_reservation_expires_at > promotion_reserved_at)",
            name="ck_billing_quotes_promotion_reservation",
        ),
        Index("ix_billing_quotes_user_created", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    provider: Mapped[PaymentProvider] = mapped_column(
        _enum_type(PaymentProvider, "billing_quote_provider"), nullable=False
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    gross_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    quoted_starts_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    quoted_ends_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    promotional_price: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    regular_reference_rub: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="700"
    )
    launch_reference_rub: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="290"
    )
    subscription_price_stars: Mapped[int] = mapped_column(
        BigInteger, nullable=False
    )
    regular_price_stars: Mapped[int] = mapped_column(BigInteger, nullable=False)
    invoice_payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_telegram_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    expected_bot_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    promotion_reserved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    promotion_reservation_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    pre_checkout_query_id: Mapped[Optional[str]] = mapped_column(String(255))
    pre_checkout_accepted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )


class Subscription(CreatedAtMixin, Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_subscriptions_id_user"),
        CheckConstraint("ends_at > starts_at", name="ck_subscriptions_positive_period"),
        Index("ix_subscriptions_user_ends", "user_id", "ends_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[EntitlementKind] = mapped_column(
        _enum_type(EntitlementKind, "entitlement_kind"), nullable=False
    )
    state: Mapped[SubscriptionState] = mapped_column(
        _enum_type(SubscriptionState, "subscription_state"),
        nullable=False,
        default=SubscriptionState.ACTIVE,
        server_default=SubscriptionState.ACTIVE.value,
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    promotional_price: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class Payment(UpdatedAtMixin, Base):
    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_payments_id_user"),
        UniqueConstraint("provider", "provider_charge_id", name="uq_payment_charge"),
        UniqueConstraint(
            "provider",
            "provider_payment_charge_id",
            name="uq_payment_provider_charge",
        ),
        UniqueConstraint("provider", "order_id", name="uq_payment_order"),
        ForeignKeyConstraint(
            ["subscription_id", "user_id"],
            ["subscriptions.id", "subscriptions.user_id"],
            name="fk_payments_subscription_user",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["quote_id", "user_id"],
            ["billing_quotes.id", "billing_quotes.user_id"],
            name="fk_payments_quote_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint("gross_amount >= 0", name="ck_payments_nonnegative_amount"),
        CheckConstraint(
            "invoice_payload_hash IS NULL OR "
            "invoice_payload_hash ~ '^[0-9a-f]{64}$'",
            name="ck_payments_invoice_payload_sha256",
        ),
        Index("ix_payments_user_created", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    subscription_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    quote_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
    )
    provider: Mapped[PaymentProvider] = mapped_column(
        _enum_type(PaymentProvider, "payment_provider"), nullable=False
    )
    provider_charge_id: Mapped[Optional[str]] = mapped_column(String(255))
    provider_payment_charge_id: Mapped[Optional[str]] = mapped_column(String(255))
    order_id: Mapped[Optional[str]] = mapped_column(String(255))
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    gross_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    invoice_payload_hash: Mapped[Optional[str]] = mapped_column(String(64))
    provider_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB)
    entitlement_starts_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    entitlement_ends_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    receipt_reference: Mapped[Optional[str]] = mapped_column(String(255))
    status: Mapped[PaymentState] = mapped_column(
        _enum_type(PaymentState, "payment_state"),
        nullable=False,
        default=PaymentState.PENDING,
        server_default=PaymentState.PENDING.value,
    )
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    refunded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class AccountLoginToken(CreatedAtMixin, Base):
    """Short-lived single-use token exchanged for an encrypted account cookie."""

    __tablename__ = "account_login_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_account_login_tokens_hash"),
        CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_login_tokens_hash",
        ),
        Index("ix_account_login_tokens_user_expires", "user_id", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class RobokassaOrder(CreatedAtMixin, Base):
    """Tenant-owned immutable provider order; public ID is opaque."""

    __tablename__ = "robokassa_orders"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_robokassa_orders_public"),
        UniqueConstraint("quote_id", name="uq_robokassa_orders_quote"),
        Index("ix_robokassa_orders_user_created", "user_id", "created_at"),
    )

    inv_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    quote_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("billing_quotes.id", ondelete="RESTRICT"),
        nullable=False,
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    gross_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    receipt_reference: Mapped[Optional[str]] = mapped_column(String(255))


class AccountCheckoutToken(CreatedAtMixin, Base):
    """Single-use CSRF token bound to one encrypted account session."""

    __tablename__ = "account_checkout_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_account_checkout_tokens_hash"),
        CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$' AND "
            "session_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_checkout_tokens_hashes",
        ),
        Index("ix_account_checkout_tokens_user_expires", "user_id", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    session_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class PaymentEventRecord(CreatedAtMixin, Base):
    """Append-only sanitized provider event audit."""

    __tablename__ = "payment_event_records"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "event_type",
            "provider_charge_id",
            name="uq_payment_event_provider_type_charge",
        ),
        ForeignKeyConstraint(
            ["payment_id", "user_id"],
            ["payments.id", "payments.user_id"],
            name="fk_payment_events_payment_user",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "event_type IN "
            "('successful_payment', 'refund_requested', 'refunded')",
            name="ck_payment_events_type",
        ),
        Index("ix_payment_events_user_created", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    payment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    provider: Mapped[PaymentProvider] = mapped_column(
        _enum_type(PaymentProvider, "payment_event_provider"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_charge_id: Mapped[str] = mapped_column(String(255), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    details: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB)


class AuditEvent(CreatedAtMixin, Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_user_created", "user_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    entity_type: Mapped[Optional[str]] = mapped_column(String(64))
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    correlation_id: Mapped[Optional[str]] = mapped_column(String(128))
    details: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB)


class Notification(UpdatedAtMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("deduplication_key", name="uq_notifications_deduplication_key"),
        UniqueConstraint("claim_id", name="uq_notifications_claim"),
        ForeignKeyConstraint(
            ["vacancy_id", "user_id"],
            ["vacancies.id", "vacancies.user_id"],
            name="fk_notifications_vacancy_user",
            ondelete="CASCADE",
        ),
        Index("ix_notifications_delivery_queue", "status", "next_attempt_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    vacancy_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    deduplication_key: Mapped[str] = mapped_column(String(255), nullable=False)
    telegram_message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    claim_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True))
    payload_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[NotificationState] = mapped_column(
        _enum_type(NotificationState, "notification_state"),
        nullable=False,
        default=NotificationState.PENDING,
        server_default=NotificationState.PENDING.value,
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True)
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[Optional[str]] = mapped_column(String(64))
