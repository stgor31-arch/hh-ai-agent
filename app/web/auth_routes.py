"""Protected one-time-token exchange for HH interactive authorization."""

import json
import secrets
import time
import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from app.security import decrypt_bytes, encrypt_bytes, hash_token
from app.services.hh_sessions import (
    HHAuthenticationIncomplete,
    HHBrowserUnavailable,
    LoginTokenUnavailable,
)


COOKIE_NAME = "__Host-hh_auth"
WEB_SESSION_SECONDS = 15 * 60


def _security_headers(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


def _error(status_code: int, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail=detail,
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Strict-Transport-Security": "max-age=31536000",
        },
    )


def _expected_origin(public_base_url: str) -> str:
    parts = urlsplit(public_base_url)
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError("public_base_url must be an absolute HTTPS origin")
    return "%s://%s" % (parts.scheme, parts.netloc)


def _encode_web_session(user_id, session_id: str, csrf_token: str) -> str:
    payload = json.dumps(
        {
            "session_id": session_id,
            "csrf_hash": hash_token(csrf_token),
            "expires_at": int(time.time()) + WEB_SESSION_SECONDS,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return "%s.%s" % (user_id, encrypt_bytes(user_id, payload))


def _decode_web_session(cookie: str):
    try:
        user_text, envelope = cookie.split(".", 1)
        user_id = uuid.UUID(user_text)
        payload = json.loads(decrypt_bytes(user_id, envelope))
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("session_id"), str)
            or not isinstance(payload.get("csrf_hash"), str)
            or payload.get("expires_at", 0) < int(time.time())
        ):
            raise ValueError
        return user_id, payload
    except Exception as exc:
        raise _error(401, "authorization session unavailable") from exc


def create_auth_router(hh_sessions, *, public_base_url: str) -> APIRouter:
    """Build routes that derive tenant identity only from protected server state."""

    expected_origin = _expected_origin(public_base_url)
    router = APIRouter()

    @router.get("/hh/auth", response_class=HTMLResponse)
    async def auth_landing():
        nonce = secrets.token_urlsafe(18)
        html = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="referrer" content="no-referrer">
<title>HH.ru authorization</title></head>
<body><p id="status">Preparing secure HH.ru authorization…</p>
<script nonce="%s">
const token = new URLSearchParams(location.hash.slice(1)).get("token");
history.replaceState(null, "", location.pathname);
if (!token) { document.querySelector("#status").textContent = "Link unavailable."; }
else {
  fetch("/hh/auth/exchange", {
    method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({token})
  }).then(r => r.ok ? r.json() : Promise.reject())
    .then(() => { document.querySelector("#status").textContent =
      "Secure browser session started. Complete sign-in in the isolated HH window."; })
    .catch(() => { document.querySelector("#status").textContent = "Link unavailable."; });
}
</script></body></html>""" % nonce
        response = HTMLResponse(html)
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'nonce-%s'; connect-src 'self'; "
            "style-src 'none'; img-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'"
        ) % nonce
        return _security_headers(response)

    @router.post("/hh/auth/exchange")
    async def exchange_token(request: Request):
        if request.headers.get("origin") != expected_origin:
            raise _error(403, "origin rejected")
        content_length = request.headers.get("content-length")
        if content_length and (not content_length.isdecimal() or int(content_length) > 2048):
            raise _error(400, "login link unavailable")
        raw_body = await request.body()
        if len(raw_body) > 2048:
            raise _error(400, "login link unavailable")
        try:
            body = json.loads(raw_body)
            raw_token = body["token"]
            if (
                set(body) != {"token"}
                or not isinstance(raw_token, str)
                or not (20 <= len(raw_token) <= 512)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise _error(400, "login link unavailable")
        try:
            user_id = await hh_sessions.consume_login_token(raw_token)
        except LoginTokenUnavailable as exc:
            raise _error(410, "login link unavailable") from exc
        csrf_token = secrets.token_urlsafe(32)
        session_id = secrets.token_urlsafe(32)
        try:
            await hh_sessions.begin_web_login(user_id, session_id)
        except (HHAuthenticationIncomplete, HHBrowserUnavailable) as exc:
            raise _error(503, "interactive HH browser unavailable") from exc
        cookie = _encode_web_session(user_id, session_id, csrf_token)
        response = JSONResponse(
            {"status": "authorized", "csrf_token": csrf_token}
        )
        response.set_cookie(
            COOKIE_NAME,
            cookie,
            max_age=WEB_SESSION_SECONDS,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return _security_headers(response)

    @router.post("/hh/auth/complete")
    async def complete_login(
        request: Request,
        x_csrf_token: str = Header(default=""),
    ):
        content_length = request.headers.get("content-length")
        if content_length not in (None, "0"):
            raise _error(400, "credential payloads are not accepted")
        cookie = request.cookies.get(COOKIE_NAME)
        if not cookie:
            raise _error(401, "authorization session unavailable")
        user_id, payload = _decode_web_session(cookie)
        supplied_hash = hash_token(x_csrf_token)
        if not secrets.compare_digest(supplied_hash, payload["csrf_hash"]):
            raise _error(403, "CSRF validation failed")
        try:
            await hh_sessions.complete_web_login(user_id, payload["session_id"])
        except HHAuthenticationIncomplete as exc:
            raise _error(409, "HH login incomplete") from exc
        response = JSONResponse({"status": "connected"})
        response.delete_cookie(
            COOKIE_NAME,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return _security_headers(response)

    return router
