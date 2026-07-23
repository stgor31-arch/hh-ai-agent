"""Validation and field-by-field editing for durable search-profile drafts."""

import inspect
import re
from dataclasses import dataclass

from app.repositories.profiles import DraftUnavailable


_SPACE = re.compile(r"\s+")
_SALARY = re.compile(r"^[0-9][0-9\s\u00a0]*(?:\s*(?:руб\.?|₽))?$", re.IGNORECASE)


def validate_salary(value):
    """Parse a positive ruble salary without accepting a silent zero/default."""

    if isinstance(value, bool):
        raise ValueError("salary must be a positive RUB amount")
    if isinstance(value, int):
        result = value
    else:
        text = str(value).strip()
        if not _SALARY.fullmatch(text):
            raise ValueError("salary must be a positive RUB amount")
        result = int(re.sub(r"\D", "", text))
    if result <= 0:
        raise ValueError("salary must be a positive RUB amount")
    return result


def normalize_queries(value):
    """Normalize newline-separated search phrases and remove case-folded repeats."""

    source = value.splitlines() if isinstance(value, str) else value
    if not isinstance(source, (list, tuple)):
        raise ValueError("queries must be supplied as text lines")
    result = []
    seen = set()
    for item in source:
        normalized = _SPACE.sub(" ", str(item).strip())
        if not normalized:
            continue
        key = normalized.casefold()
        if key not in seen:
            seen.add(key)
            result.append(normalized)
    if not result:
        raise ValueError("at least one query is required")
    return result


async def resolve_hh_area(value, lookup):
    """Resolve a region only from a verified HH area lookup result."""

    result = lookup(value) if callable(lookup) else lookup
    if inspect.isawaitable(result):
        result = await result
    query = str(value).strip().casefold()
    for area in result or ():
        area_id = str(area.get("id", "")).strip()
        name = str(area.get("name", "")).strip()
        if area_id and name and name.casefold() == query:
            return area_id, name
    raise ValueError("choose an HH.ru region from the verified results")


@dataclass(frozen=True)
class EditDraft:
    profile_id: object
    field: str
    draft_version: int
    value: object


class ProfileEditor:
    """Apply one validated value at a time while the active version stays fixed."""

    _FIELDS = frozenset(
        (
            "queries",
            "target_titles",
            "hh_area",
            "minimum_salary_rub",
            "include_without_salary",
            "work_formats",
            "resume_id",
            "additional_preferences",
        )
    )

    def __init__(self, profiles_repository, *, area_lookup=None):
        self._profiles = profiles_repository
        self._area_lookup = area_lookup

    async def begin_edit(self, user_id, profile_id, field):
        if field not in self._FIELDS:
            raise ValueError("unknown profile field")
        draft = await self._profiles.begin_draft(user_id, profile_id)
        values = draft.values
        value = (
            (values["hh_area_id"], values["hh_area_name"])
            if field == "hh_area"
            else values[field]
        )
        return EditDraft(profile_id, field, draft.draft_version, value)

    async def update(self, user_id, profile_id, field, value, draft_version):
        changes = await self._changes(field, value)
        draft = await self._profiles.save_draft(
            user_id, profile_id, changes, expected_draft_version=draft_version
        )
        return EditDraft(profile_id, field, draft.draft_version, changes.get(field, value))

    async def confirm_draft(self, user_id, profile_id, expected_draft_version=None):
        return await self._profiles.confirm_draft(
            user_id, profile_id, expected_draft_version=expected_draft_version
        )

    async def draft(self, user_id, profile_id):
        return await self._profiles.draft(user_id, profile_id)

    async def cancel_draft(self, user_id, profile_id, expected_draft_version=None):
        return await self._profiles.cancel_draft(
            user_id, profile_id, expected_draft_version=expected_draft_version
        )

    async def _changes(self, field, value):
        if field not in self._FIELDS:
            raise ValueError("unknown profile field")
        if field in ("queries", "target_titles", "work_formats"):
            return {field: normalize_queries(value)}
        if field == "minimum_salary_rub":
            return {field: validate_salary(value)}
        if field == "include_without_salary":
            if isinstance(value, str):
                value = value.strip().casefold() in ("да", "yes", "true", "1")
            if not isinstance(value, bool):
                raise ValueError("include_without_salary must be yes or no")
            return {field: value}
        if field == "hh_area":
            if self._area_lookup is None:
                raise ValueError("HH.ru area lookup is unavailable")
            area_id, area_name = await resolve_hh_area(value, self._area_lookup)
            return {"hh_area_id": area_id, "hh_area_name": area_name}
        if field == "resume_id":
            return {field: value}
        return {field: str(value).strip() or None}
