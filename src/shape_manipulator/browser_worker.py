"""The sandboxed Playwright process. Only the sign-in window can return storage state."""

import asyncio
import base64
import json
import re
import socket
import sys
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, async_playwright

from .browser_sites import BrowserError, origin

LOGIN_PATH = re.compile(r"/(?:log-?in|sign-?in)(?:/|$)", re.I)
CONTROLS = ("button", "link", "tab", "checkbox", "radio", "option", "menuitem", "switch", "combobox")
TEXT = ("textbox", "searchbox", "combobox")


class Window:
    def __init__(self, settings):
        self.start = settings["start"]
        self.allowed = set(settings["origins"])
        self.visible = settings["visible"]
        self.expired = False
        self.blocked = set()

    def observe(self, response):
        if response.request.resource_type == "document" and response.frame == self.page.main_frame:
            self.expired = response.status in (401, 403)
        elif response.status == 401 and response.request.resource_type in ("xhr", "fetch"):
            self.expired = True

    def websocket(self, socket):
        try:
            self.check(re.sub("^ws", "http", socket.url))
        except BrowserError:
            pass  # The external proxy handles the actual refusal.

    def check(self, url):
        site = origin(url)
        if site not in self.allowed:
            if len(self.blocked) < 64:
                self.blocked.add(site)
            raise BrowserError("Blocked site")
        return site

    async def route(self, route):
        # Early refusal gives useful diagnostics even when Chromium never
        # reaches the proxy. The proxy independently checks every destination.
        try:
            self.check(route.request.url)
        except BrowserError:
            await route.abort("blockedbyclient")
        else:
            await route.continue_()

    async def start_window(self, chromium, settings):
        self.browser = await chromium.launch(
            # Chromium helpers inherit sm's process-wide Seatbelt policy.
            # macOS can refuse a second Seatbelt initialization in a helper.
            channel="chromium", chromium_sandbox=False, headless=not self.visible,
            proxy={"server": f"http://127.0.0.1:{settings['port']}"},
            args=["--ignore-certificate-errors-spki-list=" + settings["pin"],
                  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                  "--disable-quic", "--disable-extensions", "--disable-background-networking",
                  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
        )
        self.context = await self.browser.new_context(
            storage_state=settings["state"], accept_downloads=False, service_workers="block",
            viewport={"width": 1360, "height": 900},
        )
        self.context.set_default_timeout(5000)
        self.page = await self.context.new_page()
        self.context.on("response", self.observe)
        if self.visible:
            # Leave all site refusals to the proxy so the terminal can
            # report them while Justin is still in the window.
            await self.goto(self.start)
        else:
            await self.context.route("**/*", self.route)
            self.page.on("websocket", self.websocket)
            self.context.on("page", lambda page: asyncio.create_task(page.close()))
            self.page.on("filechooser", lambda chooser: asyncio.create_task(chooser.set_files([])))

    async def goto(self, url):
        self.check(url)
        self.expired = False
        await self.page.goto(url, wait_until="domcontentloaded", timeout=15000)

    async def signed_out(self):
        return (self.expired or bool(LOGIN_PATH.search(urlsplit(self.page.url).path))
                or await self.page.locator('input[type="password"]:visible').count() > 0)

    async def control(self, label, roles):
        if not label or len(label) > 256:
            raise BrowserError("Use one short accessible name")
        locator = self.page.get_by_role(roles[0], name=label, exact=True)
        for role in roles[1:]:
            locator = locator.or_(self.page.get_by_role(role, name=label, exact=True))
        if await locator.count() != 1:
            raise BrowserError("Expected one visible control with this accessible name. Read the page again.")
        return locator

    async def action(self, action, **args):
        if self.visible:
            if action != "save" or self.check(self.page.url) not in args["app_origins"] or await self.signed_out():
                raise BrowserError("Return to the signed-in app before saving.")
            return {"state": await self.context.storage_state(indexed_db=True)}

        if action == "navigate":
            await self.goto(args["url"] or self.start)
        else:
            self.check(self.page.url)
            if await self.signed_out():
                return {"expired": True}
            if action == "click":
                locator = await self.control(args["label"], CONTROLS)
                href = await locator.get_attribute("href")
                if href:
                    try:
                        self.check(urljoin(self.page.url, href))
                    except ValueError:
                        raise BrowserError("Only approved app navigation is allowed") from None
                await locator.click()
            elif action == "type_text":
                locator = await self.control(args["label"], TEXT)
                if (await locator.get_attribute("type") or "text").lower() not in ("text", "search"):
                    raise BrowserError("Use a plain text or search field")
                await locator.fill(args["text"])
            elif action not in ("read_page", "screenshot"):
                raise BrowserError("Unknown browser tool")

        await self.page.wait_for_timeout(200)
        site = self.check(self.page.url)
        if await self.signed_out():
            return {"expired": True}
        if action == "screenshot":
            data = await self.page.screenshot(type="png", timeout=5000)
            self.check(self.page.url)
            return {"site": site, "png": base64.b64encode(data).decode()}
        tree = await self.page.locator("body").aria_snapshot()
        # No link targets (including query strings or OAuth fragments).
        tree = re.sub(r"(?m)^\s*- /url:.*$", "", tree)
        self.check(self.page.url)
        return {"site": site, "page": tree[:24000], "truncated": len(tree) > 24000}

    async def respond(self, request):
        try:
            result = await self.action(**request)
        except BrowserError as exc:
            result = {"error": str(exc)}
        except Error:
            result = {"error": "Could not access the requested page or control."}
        result["blocked"] = sorted(self.blocked)
        self.blocked.clear()
        return result


def check_confinement(port):
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        try:
            with socket.socket(socket.AF_INET, kind) as probe:
                probe.settimeout(2)
                probe.connect(("127.0.0.1", port))
                probe.send(b"probe")
        except PermissionError:
            continue
        raise BrowserError("Direct browser network access is possible")


async def main():
    check_confinement(json.loads(sys.stdin.readline())["probe"])
    print(json.dumps({"confined": True}), flush=True)
    settings = json.loads(sys.stdin.readline())
    window = Window(settings)
    async with async_playwright() as playwright:
        await window.start_window(playwright.chromium, settings)
        try:
            print(json.dumps({"ready": True}), flush=True)
            while line := await asyncio.to_thread(sys.stdin.readline):
                result = await window.respond(json.loads(line))
                print(json.dumps(result), flush=True)
        finally:
            await window.browser.close()


if __name__ == "__main__":
    asyncio.run(main())
