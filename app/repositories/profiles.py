"""Tenant-safe persistence for mutable search-profile drafts and versions."""

from datetime import timedelta
from typing import Any, Dict

from sqlalchemy import func, select

from app.models import Resume, SearchProfile, SearchProfileDraft, SearchProfileVersion


class ProfileLimitReached(Exception):
    """Raised when a tenant already has the allowed number of live profiles."""


class DraftUnavailable(Exception):
    """Raised when a draft is absent, expired, or its callback token is stale."""


class ProfileRepository:
    """Keep every profile operation scoped to an internal tenant UUID."""

    _VERSION_FIELDS = (
        "queries",
        "target_titles",
        "hh_area_id",
        "hh_area_name",
        "minimum_salary_rub",
        "include_without_salary",
        "work_formats",
        "resume_id",
        "additional_preferences",
    )

    def __init__(self, session_factory, *, max_active_profiles=3):
        self._session_factory = session_factory
        self._max_active_profiles = max_active_profiles

    async def list_profiles(self, user_id):
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(SearchProfile)
                .where(
                    SearchProfile.user_id == user_id,
                    SearchProfile.archived_at.is_(None),
                )
                .order_by(SearchProfile.updated_at.desc(), SearchProfile.id)
            )
            return list(rows)

    async def create(self, user_id, name: str, values: Dict[str, Any]):
        """Create version one while serializing the tenant-wide live-profile cap."""

        async with self._session_factory() as session:
            async with session.begin():
                await self._tenant_lock(session, user_id)
                active_count = await session.scalar(
                    select(func.count(SearchProfile.id)).where(
                        SearchProfile.user_id == user_id,
                        SearchProfile.archived_at.is_(None),
                    )
                )
                if active_count >= self._max_active_profiles:
                    raise ProfileLimitReached("active profile limit reached")
                prepared = await self._validated_values(session, user_id, values)
                profile = SearchProfile(user_id=user_id, name=self._name(name))
                session.add(profile)
                await session.flush()
                version = SearchProfileVersion(
                    user_id=user_id, profile_id=profile.id, version=1, **prepared
                )
                session.add(version)
                await session.flush()
                profile.current_version_id = version.id
            return profile

    async def current_version(self, user_id, profile_id):
        async with self._session_factory() as session:
            version = await session.scalar(
                select(SearchProfileVersion)
                .join(SearchProfile, SearchProfile.current_version_id == SearchProfileVersion.id)
                .where(
                    SearchProfile.id == profile_id,
                    SearchProfile.user_id == user_id,
                    SearchProfile.archived_at.is_(None),
                    SearchProfileVersion.user_id == user_id,
                )
            )
            if version is None:
                raise PermissionError("profile is unavailable")
            return version

    async def begin_draft(self, user_id, profile_id):
        """Return a durable draft snapshot, creating it only on the first edit."""

        async with self._session_factory() as session:
            async with session.begin():
                profile = await self._owned_profile(session, user_id, profile_id, lock=True)
                now = await self._now(session)
                draft = await session.scalar(
                    select(SearchProfileDraft)
                    .where(
                        SearchProfileDraft.user_id == user_id,
                        SearchProfileDraft.profile_id == profile.id,
                    )
                    .with_for_update()
                )
                if draft is not None and draft.expires_at <= now:
                    # Do not revive a stale token. A new focused edit explicitly
                    # replaces the expired draft with a new version token.
                    await session.delete(draft)
                    draft = None
                if draft is None:
                    current = await self._current_for_profile(session, user_id, profile)
                    draft = SearchProfileDraft(
                        user_id=user_id,
                        profile_id=profile.id,
                        draft_version=1,
                        values=self._draft_values(current),
                        expires_at=now + timedelta(days=7),
                    )
                    session.add(draft)
                    await session.flush()
                else:
                    draft.expires_at = now + timedelta(days=7)
            return draft

    async def draft(self, user_id, profile_id):
        """Return a live draft without refreshing its inactivity deadline."""

        async with self._session_factory() as session:
            await self._owned_profile(session, user_id, profile_id)
            draft = await session.scalar(
                select(SearchProfileDraft).where(
                    SearchProfileDraft.user_id == user_id,
                    SearchProfileDraft.profile_id == profile_id,
                )
            )
            if draft is None:
                return None
            if draft.expires_at <= await self._now(session):
                return None
            return draft

    async def touch_draft(self, user_id, profile_id):
        """Refresh a live draft when its owner returns to the profile."""

        async with self._session_factory() as session:
            async with session.begin():
                profile = await self._owned_profile(session, user_id, profile_id, lock=True)
                draft = await session.scalar(
                    select(SearchProfileDraft)
                    .where(
                        SearchProfileDraft.user_id == user_id,
                        SearchProfileDraft.profile_id == profile.id,
                    )
                    .with_for_update()
                )
                now = await self._now(session)
                if draft is None or draft.expires_at <= now:
                    return None
                draft.expires_at = now + timedelta(days=7)
            return draft

    async def save_draft(
        self, user_id, profile_id, changes: Dict[str, Any], expected_draft_version=None
    ):
        """Merge validated edits into a draft and issue the next callback token."""

        async with self._session_factory() as session:
            async with session.begin():
                profile = await self._owned_profile(session, user_id, profile_id, lock=True)
                now = await self._now(session)
                draft = await session.scalar(
                    select(SearchProfileDraft)
                    .where(
                        SearchProfileDraft.user_id == user_id,
                        SearchProfileDraft.profile_id == profile.id,
                    )
                    .with_for_update()
                )
                if draft is None:
                    if expected_draft_version is not None:
                        raise DraftUnavailable("draft is unavailable")
                    current = await self._current_for_profile(session, user_id, profile)
                    draft = SearchProfileDraft(
                        user_id=user_id,
                        profile_id=profile.id,
                        draft_version=0,
                        values=self._draft_values(current),
                        expires_at=now + timedelta(days=7),
                    )
                    session.add(draft)
                elif draft.expires_at <= now:
                    raise DraftUnavailable("draft is unavailable")
                if (
                    expected_draft_version is not None
                    and draft.draft_version != expected_draft_version
                ):
                    raise DraftUnavailable("draft callback is stale")
                merged = dict(draft.values)
                merged.update(changes)
                draft.values = await self._validated_values(session, user_id, merged)
                draft.draft_version += 1
                draft.expires_at = now + timedelta(days=7)
                await session.flush()
            return draft

    async def confirm_draft(self, user_id, profile_id, expected_draft_version=None):
        """Atomically replace only the current-version pointer with a new row."""

        async with self._session_factory() as session:
            async with session.begin():
                profile = await self._owned_profile(session, user_id, profile_id, lock=True)
                now = await self._now(session)
                draft = await session.scalar(
                    select(SearchProfileDraft)
                    .where(
                        SearchProfileDraft.user_id == user_id,
                        SearchProfileDraft.profile_id == profile.id,
                    )
                    .with_for_update()
                )
                if draft is None or draft.expires_at <= now:
                    raise DraftUnavailable("draft is unavailable")
                if (
                    expected_draft_version is not None
                    and draft.draft_version != expected_draft_version
                ):
                    raise DraftUnavailable("draft callback is stale")
                values = await self._validated_values(session, user_id, dict(draft.values))
                version_number = await session.scalar(
                    select(func.coalesce(func.max(SearchProfileVersion.version), 0)).where(
                        SearchProfileVersion.user_id == user_id,
                        SearchProfileVersion.profile_id == profile.id,
                    )
                )
                version = SearchProfileVersion(
                    user_id=user_id,
                    profile_id=profile.id,
                    version=version_number + 1,
                    **values
                )
                session.add(version)
                await session.flush()
                profile.current_version_id = version.id
                profile.next_run_at = now
                await session.delete(draft)
            return version

    async def cancel_draft(self, user_id, profile_id, expected_draft_version=None):
        """Discard only a matching live draft; stale callbacks never write."""

        async with self._session_factory() as session:
            async with session.begin():
                profile = await self._owned_profile(session, user_id, profile_id, lock=True)
                draft = await session.scalar(
                    select(SearchProfileDraft)
                    .where(
                        SearchProfileDraft.user_id == user_id,
                        SearchProfileDraft.profile_id == profile.id,
                    )
                    .with_for_update()
                )
                if draft is None or draft.expires_at <= await self._now(session):
                    raise DraftUnavailable("draft is unavailable")
                if (
                    expected_draft_version is not None
                    and draft.draft_version != expected_draft_version
                ):
                    raise DraftUnavailable("draft callback is stale")
                await session.delete(draft)

    async def set_active(self, user_id, profile_id, is_active: bool):
        async with self._session_factory() as session:
            async with session.begin():
                await self._tenant_lock(session, user_id)
                profile = await self._owned_profile(session, user_id, profile_id, lock=True)
                if is_active:
                    active_count = await session.scalar(
                        select(func.count(SearchProfile.id)).where(
                            SearchProfile.user_id == user_id,
                            SearchProfile.archived_at.is_(None),
                            SearchProfile.is_active.is_(True),
                        )
                    )
                    if not profile.is_active and active_count >= self._max_active_profiles:
                        raise ProfileLimitReached("active profile limit reached")
                profile.is_active = is_active
            return profile

    async def copy(self, user_id, profile_id, name=None):
        current = await self.current_version(user_id, profile_id)
        source_name = await self.profile(user_id, profile_id)
        return await self.create(
            user_id,
            name or "%s (копия)" % source_name.name,
            self._version_values(current),
        )

    async def archive(self, user_id, profile_id):
        async with self._session_factory() as session:
            async with session.begin():
                await self._tenant_lock(session, user_id)
                profile = await self._owned_profile(session, user_id, profile_id, lock=True)
                profile.is_active = False
                profile.archived_at = await self._now(session)

    async def profile(self, user_id, profile_id):
        async with self._session_factory() as session:
            return await self._owned_profile(session, user_id, profile_id)

    async def profile_details(self, user_id, profile_id):
        """Read the current version and its tenant-owned resume for the UI."""

        async with self._session_factory() as session:
            profile = await self._owned_profile(session, user_id, profile_id)
            version = await self._current_for_profile(session, user_id, profile)
            resume = await session.scalar(
                select(Resume).where(
                    Resume.id == version.resume_id,
                    Resume.user_id == user_id,
                    Resume.archived_at.is_(None),
                )
            )
            if resume is None:
                raise PermissionError("resume is unavailable")
            return profile, version, resume

    async def _owned_profile(self, session, user_id, profile_id, lock=False):
        statement = select(SearchProfile).where(
            SearchProfile.id == profile_id,
            SearchProfile.user_id == user_id,
            SearchProfile.archived_at.is_(None),
        )
        if lock:
            statement = statement.with_for_update()
        profile = await session.scalar(statement)
        if profile is None:
            raise PermissionError("profile is unavailable")
        return profile

    async def _current_for_profile(self, session, user_id, profile):
        version = await session.scalar(
            select(SearchProfileVersion).where(
                SearchProfileVersion.id == profile.current_version_id,
                SearchProfileVersion.user_id == user_id,
                SearchProfileVersion.profile_id == profile.id,
            )
        )
        if version is None:
            raise PermissionError("profile version is unavailable")
        return version

    async def _validated_values(self, session, user_id, values):
        missing = [field for field in self._VERSION_FIELDS if field not in values]
        if missing:
            raise ValueError("missing profile values: %s" % ", ".join(missing))
        result = {field: values[field] for field in self._VERSION_FIELDS}
        resume = await session.scalar(
            select(Resume).where(
                Resume.id == result["resume_id"],
                Resume.user_id == user_id,
                Resume.archived_at.is_(None),
            )
        )
        if resume is None:
            raise PermissionError("resume is unavailable")
        return result

    async def _tenant_lock(self, session, user_id):
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(str(user_id)))))

    async def _now(self, session):
        return await session.scalar(select(func.clock_timestamp()))

    @classmethod
    def _version_values(cls, version):
        return {field: getattr(version, field) for field in cls._VERSION_FIELDS}

    @classmethod
    def _draft_values(cls, version):
        values = cls._version_values(version)
        values["resume_id"] = str(values["resume_id"])
        return values

    @staticmethod
    def _name(value):
        name = (value or "").strip()
        if not name or len(name) > 120:
            raise ValueError("profile name must contain 1 to 120 characters")
        return name
