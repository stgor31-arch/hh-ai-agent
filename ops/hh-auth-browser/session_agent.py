#!/usr/bin/env python3
"""Private control endpoint inside one disposable HH authorization container."""

import asyncio
import hmac
import os

from aiohttp import web
from playwright.async_api import async_playwright


async def _authorized(request):
    supplied = request.headers.get("Authorization", "")
    expected = "Bearer " + request.app["control_token"]
    if not hmac.compare_digest(supplied, expected):
        raise web.HTTPUnauthorized()


async def snapshot(request):
    await _authorized(request)
    page = request.app["page"]
    marker_selectors = {
        "captcha": (
            '[data-qa*="captcha"], iframe[src*="captcha"], '
            'input[name*="captcha"]'
        ),
        "applicant-account": (
            '[data-qa="mainmenu_applicantProfile"], '
            '[data-qa="applicant-profile"]'
        ),
        "applicant-resumes": (
            'a[data-qa="resumes-link"], [data-qa="mainmenu_myResumes"]'
        ),
    }
    markers = []
    for name, selector in marker_selectors.items():
        try:
            if await page.locator(selector).first.is_visible():
                markers.append(name)
        except Exception:
            pass
    return web.json_response(
        {
            "current_url": page.url,
            "visible_markers": markers,
            "storage_state": await request.app["context"].storage_state(),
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
    await web.TCPSite(runner, "0.0.0.0", 8765).start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    os.umask(0o077)
    asyncio.run(main())
