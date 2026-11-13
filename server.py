"""Mailbox server: a long-poll message bus between sessions that cannot message each other directly.

A listener waits on a handle and gets every pending message the instant one arrives. It is a long-poll, not a
timed poll: an idle listener costs nothing until there is a message. Two ways to wait, same queues:
  - HTTP:  GET /await?handle=<h>&timeout=<s>   (listen.py, run as a background task)
  - MCP:   the await_message tool              (for a session that added this as an MCP server)
Two ways to send: POST /inject {"to", "body", "from"} (inject.py) and the send_message tool.

Every route but /health needs "Authorization: Bearer <token>". The token comes from MAILBOX_TOKEN or the
gitignored .token file beside this script, and the server refuses to listen beyond loopback without one.

Run it with run-server.sh. The bind address is MAILBOX_HOST (default 127.0.0.1), the port MAILBOX_PORT.
Limits are in README.md: messages live in memory only, the network hop is plain HTTP, and the token is the
only proof of who is sending.
"""
import asyncio
import collections
import datetime
import hmac
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

import mailbox_config as cfg  # noqa: E402

BIND = os.environ.get("MAILBOX_HOST", "127.0.0.1")
PORT = cfg.PORT
TOKEN = cfg.TOKEN
MAX_WAIT_S = 12 * 3600
LOOPBACK = ("127.0.0.1", "localhost", "::1")

mcp = FastMCP("mailbox", host=BIND, port=PORT)


class Box:
    """One handle's pending messages. Nothing is taken out until a waiter is ready to return it."""

    def __init__(self) -> None:
        self.items: collections.deque = collections.deque()
        self.event = asyncio.Event()

    def put(self, message: dict) -> None:
        self.items.append(message)
        self.event.set()

    def drain(self) -> list:
        out = list(self.items)
        self.items.clear()
        self.event.clear()
        return out

    def put_back(self, messages: list) -> None:
        self.items.extendleft(reversed(messages))
        self.event.set()


_boxes: dict[str, Box] = {}


def _box(handle: str) -> Box:
    box = _boxes.get(handle)
    if box is None:
        box = _boxes[handle] = Box()
    return box


def _message(body: str, sender: str) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"from": sender or "unknown", "body": body, "at": now}


def _clamp(value, default: int = 240) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = default
    return max(1, min(seconds, MAX_WAIT_S))


async def _wait(handle: str, timeout_s: int, gone=None) -> dict:
    """Return the handle's pending messages as soon as there are any, or time out empty.

    `gone` is an async check that the caller hung up; a waiter that hung up takes nothing, and messages
    drained for one that hung up in the same instant go back to the front of the queue.
    """
    box = _box(handle)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    empty = {"messages": [], "timed_out": True, "handle": handle}
    while True:
        if box.items:
            messages = box.drain()
            if gone is not None and await gone():
                box.put_back(messages)
                return empty
            return {"messages": messages, "timed_out": False, "handle": handle}
        left = deadline - loop.time()
        if left <= 0 or (gone is not None and await gone()):
            return empty
        try:
            await asyncio.wait_for(box.event.wait(), timeout=min(left, 5.0))
        except asyncio.TimeoutError:
            pass


@mcp.tool()
async def await_message(handle: str, timeout_s: int = 240) -> dict:
    """Wait for messages addressed to `handle` and return all pending ones.

    Returns {"messages": [{"from", "body", "at"}, ...], "timed_out": bool, "handle": handle} the instant a
    message arrives, or empty at the timeout. After handling what you get, call it again to keep listening.
    """
    return await _wait(handle, _clamp(timeout_s))


@mcp.tool()
async def send_message(to: str, body: str, sender: str = "") -> str:
    """Queue `body` for handle `to`, waking whatever is waiting on it. `sender` is your own handle."""
    _box(to).put(_message(body, sender))
    return f"queued for {to!r} (depth {len(_box(to).items)})"


@mcp.custom_route("/inject", methods=["POST"])
async def inject(request: Request):
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or not data.get("to") or not isinstance(data.get("body"), str):
        return JSONResponse({"ok": False, "error": "need JSON {to, body[, from]}"}, status_code=400)
    box = _box(str(data["to"]))
    box.put(_message(data["body"], str(data.get("from") or "")))
    return JSONResponse({"ok": True, "to": data["to"], "depth": len(box.items)})


@mcp.custom_route("/await", methods=["GET"])
async def await_http(request: Request):
    handle = request.query_params.get("handle")
    if not handle:
        return JSONResponse({"ok": False, "error": "need ?handle="}, status_code=400)
    timeout_s = _clamp(request.query_params.get("timeout"))
    return JSONResponse(await _wait(handle, timeout_s, gone=request.is_disconnected))


@mcp.custom_route("/handles", methods=["GET"])
async def handles(request: Request):
    return JSONResponse({handle: len(box.items) for handle, box in _boxes.items()})


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request):
    return JSONResponse({"ok": True})


class TokenGate:
    """Refuse every HTTP request but /health that does not carry the bearer token."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and TOKEN and scope.get("path") != "/health":
            got = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
            if not hmac.compare_digest(got, "Bearer " + TOKEN):
                refusal = JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
                await refusal(scope, receive, send)
                return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    if not TOKEN and BIND not in LOOPBACK:
        sys.exit("refusing to listen beyond loopback without a token (MAILBOX_TOKEN or the .token file)")
    app = mcp.streamable_http_app()
    app.add_middleware(TokenGate)
    print(f"mailbox on http://{BIND}:{PORT}  token {'required' if TOKEN else 'off (loopback only)'}", flush=True)
    uvicorn.run(app, host=BIND, port=PORT, log_level="warning")
