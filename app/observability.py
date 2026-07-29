"""Safe structured logging helpers."""

import re


_SENSITIVE_KEY = re.compile(
    r"(token|cookie|authorization|resume|letter|storage_?state|password|"
    r"signature|payment_?(credential|secret|password))",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"


def redact_sensitive(value):
    """Return a logging-safe representation of structured event data."""

    if isinstance(value, dict):
        safe = {}
        for key, item in value.items():
            normalized_key = str(key).replace("-", "_")
            safe[key] = (
                _REDACTED
                if _SENSITIVE_KEY.search(normalized_key)
                else redact_sensitive(item)
            )
        return safe
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_sensitive(item) for item in value)
    return value
