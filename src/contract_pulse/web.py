"""The web service behind the screen.

Read routes are open: every figure they show is synthetic. The one route that
changes something (`POST /api/fault`, which puts a fault into the demo) needs
the control token, is checked field by field, and is rate limited. With no
token set, that route is closed.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from contract_pulse.board import Board
from contract_pulse.contract import Contract
from contract_pulse.scenario import Scenario
from contract_pulse.simulator import MAX_COMMAND_DELAY_S, MAX_COMMAND_TRIPS

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 2048
FAULT_MIN_GAP_S = 2.0
STREAM_TICK_S = 1.0
STREAM_HEARTBEAT_S = 15.0

CSP_TEMPLATE = (
    "default-src 'self'; img-src 'self' data:; style-src {style}; script-src {script}; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP_TEMPLATE.format(style="'self'", script="'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

Publish = Callable[[dict[str, Any]], None]


class Picture:
    """The picture of the board as JSON text, one text for each part.

    It is made once for each version of the board, however many viewers
    there are. A viewer gets only the parts that changed since the
    message before, so a second of the stream is a few kilobytes.
    """

    def __init__(self, board: Board) -> None:
        self._board = board
        self._version = -1
        self._parts: dict[str, str] = {}

    def parts(self) -> tuple[int, dict[str, str]]:
        if self._board.version != self._version:
            snapshot = self._board.snapshot()
            self._version = snapshot["version"]
            self._parts = {
                key: json.dumps(value, separators=(",", ":")) for key, value in snapshot.items()
            }
        return self._version, self._parts

    def full(self) -> str:
        return join_parts(self.parts()[1])


def join_parts(parts: dict[str, str]) -> str:
    """One JSON object from parts that are JSON text already."""
    return "{" + ",".join(f'"{key}":{text}' for key, text in parts.items()) + "}"


class _SecurityHeaders:
    """Adds the security headers to every HTTP response (plain ASGI, safe for streams)."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        await self._app(scope, receive, send_with_headers)


def meta(contract: Contract, scenario: Scenario, *, can_control: bool) -> dict[str, Any]:
    """What does not change during a run: the depot, the routes and the rule."""
    rule = contract.start_punctuality
    return {
        "synthetic": True,
        "contract": {"title": contract.title, "source": contract.source},
        "depot": {
            "id": scenario.depot_id,
            "name": scenario.depot_name,
            "buses": len(scenario.buses),
            "utc_offset_minutes": scenario.utc_offset_minutes,
        },
        "monthly_fees_paise": contract.fees.monthly_fees_paise(len(scenario.buses)),
        # The month did not begin with the stream: these figures were there before it.
        "opening": {
            "month": scenario.month_key(scenario.day_start_ms()),
            "trips_due": scenario.month.opening_trips_due,
            "trips_on_time": scenario.month.opening_trips_on_time,
        },
        "rule": {
            "kpi_id": rule.kpi_id,
            "title": rule.title,
            "clause": rule.clause,
            "guaranteed_pct": str(rule.guaranteed_pct),
            "relaxation_s": rule.relaxation_s,
            "warn_after_s": rule.warn_after_s,
            "step_mode": rule.step_mode,
        },
        "routes": [
            {
                "id": route.route_id,
                "stops": [[stop.stop_id, stop.name, stop.lat, stop.lon] for stop in route.stops],
            }
            for route in scenario.routes
        ],
        "can_control": can_control,
        "limits": {"count": MAX_COMMAND_TRIPS, "delay_s": MAX_COMMAND_DELAY_S},
    }


def build_page() -> tuple[str, str]:
    """The screen as one self-contained document, and the policy that allows it.

    The style and the script are put inside the page, so the page has no
    address of its own to get wrong: it works at any path prefix. The policy
    names the two blocks by their hash; no other style or script may run.
    """
    style = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    script = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    icon = quote((STATIC_DIR / "favicon.svg").read_text(encoding="utf-8").strip(), safe="")
    if "</style" in style or "</script" in script:
        raise ValueError("a static file would close its own tag")
    page = (
        (STATIC_DIR / "index.html")
        .read_text(encoding="utf-8")
        .replace("<!--ICON-->", icon)
        .replace("<!--STYLE-->", style)
        .replace("<!--SCRIPT-->", script)
    )

    def source(text: str) -> str:
        digest = base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode()
        return f"'sha256-{digest}'"

    return page, CSP_TEMPLATE.format(style=source(style), script=source(script))


async def sse_events(
    picture: Picture,
    is_disconnected: Callable[[], Awaitable[bool]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[str]:
    """Server-sent events: first the whole picture, then the parts that changed."""
    sent_version = -1
    sent: dict[str, str] = {}
    last_write = clock()
    while not await is_disconnected():
        version, parts = picture.parts()
        if version != sent_version:
            changed = {key: text for key, text in parts.items() if sent.get(key) != text}
            sent_version, sent = version, parts
            last_write = clock()
            yield f"data: {join_parts(changed)}\n\n"
        elif clock() - last_write >= STREAM_HEARTBEAT_S:
            last_write = clock()
            yield ": keep-alive\n\n"
        await sleep(STREAM_TICK_S)


def create_app(
    board: Board,
    contract: Contract,
    scenario: Scenario,
    *,
    publish: Publish | None,
    control_token: str,
) -> Starlette:
    route_ids = {route.route_id for route in scenario.routes}
    can_control = bool(control_token) and publish is not None
    static_meta = meta(contract, scenario, can_control=can_control)
    last_fault = {"at": 0.0}
    page, page_policy = build_page()
    picture = Picture(board)

    async def index(_request: Request) -> Response:
        return HTMLResponse(page, headers={"Content-Security-Policy": page_policy})

    async def get_meta(_request: Request) -> Response:
        return JSONResponse(static_meta)

    async def get_state(_request: Request) -> Response:
        return Response(picture.full(), media_type="application/json")

    async def get_ledger(_request: Request) -> Response:
        return JSONResponse(board.ledger())

    async def stream(request: Request) -> Response:
        return StreamingResponse(
            sse_events(picture, request.is_disconnected),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    async def health(_request: Request) -> Response:
        return JSONResponse({"ok": True})

    async def post_fault(request: Request) -> Response:
        if not can_control or publish is None:
            return JSONResponse({"error": "control is switched off"}, status_code=403)
        given = request.headers.get("x-control-token", "")
        if not hmac.compare_digest(given.encode(), control_token.encode()):
            return JSONResponse({"error": "wrong or missing control token"}, status_code=401)
        # The size is checked before the body is read, and again while it is read.
        declared = request.headers.get("content-length", "")
        if not declared.isdigit() or int(declared) > MAX_BODY_BYTES:
            return JSONResponse({"error": "request too large"}, status_code=413)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return JSONResponse({"error": "request too large"}, status_code=413)
        try:
            data = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "the body is not JSON"}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"error": "the body is not an object"}, status_code=400)
        route_id, count, delay_s = data.get("route_id"), data.get("count"), data.get("delay_s")
        if route_id not in route_ids:
            return JSONResponse({"error": "unknown route"}, status_code=422)
        if type(count) is not int or not 1 <= count <= MAX_COMMAND_TRIPS:
            return JSONResponse({"error": "count is out of range"}, status_code=422)
        if type(delay_s) is not int or not 1 <= delay_s <= MAX_COMMAND_DELAY_S:
            return JSONResponse({"error": "delay_s is out of range"}, status_code=422)
        now = time.monotonic()
        if now - last_fault["at"] < FAULT_MIN_GAP_S:
            return JSONResponse({"error": "too many requests"}, status_code=429)
        last_fault["at"] = now
        command = {
            "cmd": "delay_next_starts",
            "route_id": route_id,
            "count": count,
            "delay_s": delay_s,
        }
        await asyncio.to_thread(publish, command)
        return JSONResponse({"accepted": command}, status_code=202)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/healthz", health),
            Route("/api/meta", get_meta),
            Route("/api/state", get_state),
            Route("/api/ledger", get_ledger),
            Route("/api/stream", stream),
            Route("/api/fault", post_fault, methods=["POST"]),
            Mount("/static", StaticFiles(directory=STATIC_DIR), name="static"),
        ],
        middleware=[Middleware(_SecurityHeaders)],
    )
