#!/usr/bin/env python3
"""Private control endpoint inside one disposable HH authorization container."""

import asyncio
import hmac
import os

from aiohttp import web
from playwright.async_api import async_playwright

from hh_auth_markers import (
    ACCOUNT_IDENTITY_ATTRIBUTES,
    AUTHENTICATED_ACCOUNT_SELECTORS,
    MARKER_SELECTORS,
)


async def _authorized(request):
    supplied = request.headers.get("Authorization", "")
    expected = "Bearer " + request.app["control_token"]
    if not hmac.compare_digest(supplied, expected):
        raise web.HTTPUnauthorized()


async def _account_identity(page):
    """Return an account-scoped UI identifier without touching session tokens."""

    for selector in AUTHENTICATED_ACCOUNT_SELECTORS:
        locator = page.locator(selector).first
        try:
            if not await locator.is_visible():
                continue
        except Exception:
            continue
        for attribute in ACCOUNT_IDENTITY_ATTRIBUTES:
            try:
                value = await locator.get_attribute(attribute)
            except Exception:
                value = None
            if isinstance(value, str) and value.strip():
                return value.strip()
    raise web.HTTPConflict(text="stable HH account identity is unavailable")


async def snapshot(request):
    await _authorized(request)
    page = request.app["page"]
    markers = []
    for name, selectors in MARKER_SELECTORS.items():
        try:
            if any(
                [
                    await page.locator(selector).first.is_visible()
                    for selector in selectors
                ]
            ):
                markers.append(name)
        except Exception:
            pass
    account_identity = await _account_identity(page)
    return web.json_response(
        {
            "current_url": page.url,
            "visible_markers": markers,
            "storage_state": await request.app["context"].storage_state(),
            "account_identity": account_identity,
        }
    )


async def main():
    with open("/run/hh/control-token", encoding="ascii") as token_file:
        control_token = token_file.read().strip()
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(
        executable_path="/usr/bin/chromium",
        headless=False,
        args=[
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-sync",
            "--no-first-run",
            "--no-default-browser-check",
            "--proxy-server=%s" % os.environ["HH_BROWSER_PROXY"],
            "--proxy-bypass-list=<-loopback>",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE egress",
        ],
    )
    context = await browser.new_context()
    page = await context.new_page()
    await page.goto("https://hh.ru/", wait_until="domcontentloaded")
    app = web.Application(client_max_size=1024)
    app.update(
        {
            "control_token": control_token,
            "playwright": playwright,
            "browser": browser,
            "context": context,
            "page": page,
        }
    )
    app.router.add_post("/snapshot", snapshot)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8765).start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    os.umask(0o077)
    asyncio.run(main())
