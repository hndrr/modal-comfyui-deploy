"""Serve a small startup page while the CPU environment becomes ready."""

import asyncio
import contextlib
import logging
import time
from pathlib import Path

from aiohttp import web
from comfy_split import voice

log = logging.getLogger(__name__)
PAGE = Path(__file__).with_name("startup.html").read_text()
NO_CACHE = {"Cache-Control": "no-store"}
RETRY_SECONDS = 2


async def needs_comfy(request, path):
    # Dedicated workers, their media and job management run directly on the gateway.
    if path in voice.ROUTES or path in {"/split/status", "/modal-control/v1/status", "/split/gpu-fallback",
                "/queue", "/interrupt", "/free", "/history", "/_remote_mcp/studio", "/_remote_mcp/call",
                "/_remote_mcp/sdcpp", "/_remote_mcp/music", "/_remote_mcp/stems", "/_remote_mcp/h3", "/_remote_mcp/magi2", "/_remote_mcp/ideogram", "/_remote_mcp/upscale_video",
                "/_remote_mcp/progress", "/_remote_mcp/cancel", "/_remote_mcp/media"}:
        return False
    if path.startswith(("/_split/", "/split/jobs/", "/history/", "/_remote_mcp/review/")):
        return False
    if path == "/_remote_mcp/operations":
        from comfy_split.remote_mcp import authorize
        authorize(request, "split")
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid operation") from None
        return isinstance(body, dict) and body.get("name") in (
            "list_nodes", "prepare_environment", "apply_environment", "change_node", "discard_environment")
    return True


def startup_page():
    return web.Response(text=PAGE, content_type="text/html", headers={**NO_CACHE,
        "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'self'"})


def unavailable(status):
    return web.json_response({"error": "起動に失敗しました。" if status["failed"]
                              else "準備しています。しばらくして再接続してください。",
                              "startup": status}, status=503, headers={**NO_CACHE, "Retry-After": str(RETRY_SECONDS)})


class StartupGate:
    def __init__(self, controller, *, request_wait=20):
        self.controller = controller
        self.request_wait = request_wait
        self.task = None
        self.finished = asyncio.Event()
        self.ready = False
        self.failed = False
        self.started = time.monotonic()
        self.comfy_task = None
        self.comfy_started = None
        self.comfy_retry_at = None

    async def start(self, app):
        # Binding HTTP must not wait for Git, Volume copies, pip or Comfy imports.
        self.controller.starting = True
        self.task = asyncio.create_task(self.initialize(app))

    async def initialize(self, app, *, comfy=False):
        try:
            await self.controller.pin_cpu(True)
            if comfy:
                await self.controller.start_comfy()
            else:
                await self.controller.start(app)
                self.ready = True
        except Exception:
            if comfy:
                self.comfy_retry_at = time.monotonic() + RETRY_SECONDS
            else:
                self.failed = True
            log.exception("%s startup failed", "ComfyUI" if comfy else "Gateway")
        finally:
            self.controller.starting = False
            try:
                await self.controller.reconcile_cpu_scaling()
            except Exception:
                log.exception("Could not reconcile CPU scaling after startup")
            if not comfy:
                self.finished.set()

    def status(self, comfy=False):
        ready, failed, started = self.ready, self.failed, self.started
        if comfy and self.comfy_task:
            failed = self.comfy_retry_at is not None
            ready = self.comfy_task.done() and not failed
            started = self.comfy_started
        return {"ready": ready, "failed": failed,
                "stage": "ready" if ready else "failed" if failed else self.controller.startup_phase,
                "elapsed_seconds": round(time.monotonic() - started),
                "snapshot": getattr(self.controller, "snapshot_status", None)}

    async def handle(self, request):
        path = request.path.removeprefix("/api") if request.path.startswith("/api/") else request.path
        probe = path == "/split/startup" and request.method in {"GET", "HEAD"}
        if probe and (not self.ready or request.query.get("comfy") != "1"):
            return web.json_response(self.status(), headers=NO_CACHE)
        home = request.method in {"GET", "HEAD"} and path in {"/", "/index.html"}
        if not self.ready and home:
            return startup_page()
        if not self.finished.is_set():
            # Existing API clients can complete a short cold start in one request.
            # A timed-out or disconnected request never cancels initialization.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.finished.wait(), self.request_wait)
        if not self.ready:
            return unavailable(self.status())
        lazy = self.controller.snapshot_status is None and self.controller.journal.data["mode"] == "split"
        if lazy and (probe or await needs_comfy(request, path)):
            now = time.monotonic()
            if self.comfy_task is None or (self.comfy_task.done() and self.comfy_retry_at is not None
                                           and now >= self.comfy_retry_at):
                self.comfy_retry_at = None
                self.comfy_started = now
                self.controller.startup_phase = "initializing"
                self.controller.starting = True
                self.comfy_task = asyncio.create_task(self.initialize(request.app, comfy=True))
            if probe:
                return web.json_response(self.status(comfy=True), headers=NO_CACHE)
            if home and not self.status(comfy=True)["ready"]:
                return startup_page()
            if not self.comfy_task.done():
                await asyncio.wait([self.comfy_task], timeout=self.request_wait)
            if self.comfy_retry_at is not None or not self.comfy_task.done():
                return unavailable(self.status(comfy=True))
        if probe:
            return web.json_response(self.status(), headers=NO_CACHE)
        return await self.controller.handle(request)

    async def close(self, app):
        for task in (self.comfy_task, self.task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.controller.close(app)
