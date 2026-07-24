"""Resource-limited PDF text extraction subprocess.

The parent process treats this program as an untrusted decoder.  It accepts a
bounded PDF on stdin and emits one bounded JSON document on stdout.  It never
logs document contents.
"""

import io
import json
import os
import resource
import sys
import unicodedata

from pypdf import PdfReader


MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 30
MAX_EXTRACTED_TEXT_CHARS = 250_000
MAX_DECODED_STREAM_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024


def _limit_resources():
    limits = (
        (resource.RLIMIT_CPU, 2, 3),
        (resource.RLIMIT_AS, 256 * 1024 * 1024, 256 * 1024 * 1024),
        (resource.RLIMIT_DATA, 256 * 1024 * 1024, 256 * 1024 * 1024),
        (resource.RLIMIT_FSIZE, MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES),
        (resource.RLIMIT_NOFILE, 32, 32),
    )
    for kind, soft, hard in limits:
        try:
            resource.setrlimit(kind, (soft, hard))
        except (OSError, ValueError):
            pass


def _read_input():
    chunks = []
    total = 0
    while True:
        chunk = os.read(sys.stdin.fileno(), min(64 * 1024, MAX_PDF_BYTES + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_PDF_BYTES:
            raise ValueError("oversized")
    return b"".join(chunks)


def _normalize(value):
    normalized = unicodedata.normalize("NFKC", value)
    characters = []
    for character in normalized:
        if character in "\n\t":
            characters.append(character)
        elif unicodedata.category(character) not in ("Cc", "Cf", "Cs"):
            characters.append(character)
    normalized = "".join(characters).replace("\r", "\n").replace("\t", " ")
    return "\n".join(" ".join(line.split()) for line in normalized.splitlines()).strip()


def _extract(payload):
    if not payload.startswith(b"%PDF-"):
        raise ValueError("signature")
    reader = PdfReader(io.BytesIO(payload), strict=True)
    if reader.is_encrypted:
        raise ValueError("encrypted")
    if not 1 <= len(reader.pages) <= MAX_PDF_PAGES:
        raise ValueError("pages")
    pages = []
    total = 0
    for page_number, page in enumerate(reader.pages, 1):
        contents = page.get_contents()
        if contents is not None:
            decoded = contents.get_data()
            if len(decoded) > MAX_DECODED_STREAM_BYTES:
                raise ValueError("decoded stream")
        fragments = []

        def visitor(text, *_args):
            nonlocal total
            if not isinstance(text, str):
                return
            total += len(text)
            if total > MAX_EXTRACTED_TEXT_CHARS:
                raise ValueError("text")
            fragments.append(text)

        page.extract_text(visitor_text=visitor)
        page_text = _normalize("".join(fragments))
        total += max(0, len(page_text) - sum(len(item) for item in fragments))
        if total > MAX_EXTRACTED_TEXT_CHARS:
            raise ValueError("text")
        pages.append({"page": page_number, "text": page_text})
    return {"pages": pages}


def main():
    _limit_resources()
    try:
        output = json.dumps(
            _extract(_read_input()),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(output) > MAX_OUTPUT_BYTES:
            raise ValueError("output")
    except ValueError as exc:
        output = (
            b'{"error":"page_limit"}'
            if str(exc) == "pages"
            else b'{"error":"invalid"}'
        )
    except BaseException:
        output = b'{"error":"invalid"}'
    os.write(sys.stdout.fileno(), output)


if __name__ == "__main__":
    main()
