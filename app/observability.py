"""Safe structured logging helpers."""

import logging
import json
import re
import sys


_SENSITIVE_KEY = re.compile(
    r"(token|cookie|authorization|resume|letter|storage_?state|password|"
    r"signature|payment_?(credential|secret|password))",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"


class RedactingJsonFormatter(logging.Formatter):
    """Render only explicitly safe record metadata as one JSON object."""

    def format(self, record):
        payload = {
            "level": record.levelname,
            "logger": record.name,
            # Keep the template, never interpolate arbitrary runtime values.
            "message": (
                redact_sensitive(record.msg)
                if isinstance(record.msg, (dict, list, tuple))
                else str(record.msg)
            ),
        }
        if hasattr(record, "event_data"):
            payload["event_data"] = redact_sensitive(record.event_data)
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = {"type": record.exc_info[0].__name__}
        return json.dumps(
            redact_sensitive(payload),
            ensure_ascii=False,
            separators=(",", ":"),
        )


def configure_logging(level=logging.INFO):
    """Install the process-wide redacting structured handler."""

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingJsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)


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
