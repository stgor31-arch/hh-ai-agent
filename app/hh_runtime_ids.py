"""Strict identifiers shared by application and HH runtime services."""

import re


_RUNTIME_ID = re.compile(r"runtime-[A-Za-z0-9_]{1,96}")


def is_valid_runtime_id(value):
    return isinstance(value, str) and _RUNTIME_ID.fullmatch(value) is not None


def require_runtime_id(value):
    if not is_valid_runtime_id(value):
        raise ValueError("invalid runtime identifier")
    return value
