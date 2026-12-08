"""Mailbox server: a long-poll message bus between sessions that cannot message each other directly.

A listener waits on a handle and gets every pending message the instant one arrives. It is a long-poll, not a
timed poll: an idle listener costs nothing until there is a message. Two ways to wait, same queues:
  - HTTP:  GET /await?handle=<h>&timeout=<s>   (listen.py, run as a background task)
  - MCP:   the await_message tool              (for a session that added this as an MCP server)
Two ways to send: POST /inject {"to", "body", "from"} (inject.py) and the send_message tool.

Every route but /health needs "Authorization: Bearer <token>". The token comes from MAILBOX_TOKEN or the
gitignored .token file beside this script, and the server refuses to listen beyond loopback without one.

One listener per handle: a new wait on a handle ends any older wait on it at once (HTTP 409, "superseded"), so
the newest waiter alone takes the handle's messages. A listener whose machine vanished stays a waiter here until
something ends it, and before this rule the next message to its handle went into its dead connection.

The listening socket carries TCP keepalive, which every accepted connection inherits (Linux), so a waiter whose
machine vanished without a word is dropped within about three minutes and a message sent after that stays queued
for the next listener.

Run it with run-server.sh. The bind address is MAILBOX_HOST (default 127.0.0.1), the port MAILBOX_PORT.
Limits are in README.md: delivery queues live in memory, the network hop is plain HTTP, and the token is the
only proof of who is sending.
"""
import asyncio
import collections
import datetime
import hmac
import json
import os
import socket
import sqlite3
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
# A peer that goes quiet is probed after KEEPIDLE_S seconds, then every KEEPINTVL_S, and dropped after KEEPCNT
# probes with no answer: 180 s. A live peer's kernel answers every probe, however long its wait.
KEEPIDLE_S = 60
KEEPINTVL_S = 30
KEEPCNT = 4
SUPERSEDED = ("superseded: a newer listener took this handle, so this wait ends without a message; start no other"
              " listener on it (one per handle), and if none of yours is still running, another session listens on it")

mcp = FastMCP("mailbox", host=BIND, port=PORT)


class Box:
    """One handle's pending messages and its one current waiter. Nothing is taken out until a waiter is ready to
    return it, and only the current waiter takes anything."""

    def __init__(self) -> None:
        self.items: collections.deque = collections.deque()
        self.event = asyncio.Event()
        self.holder: object | None = None

    def take_turn(self) -> object:
        """Make a new waiter the handle's only one; an older waiter still waiting is woken and ends superseded."""
        me = object()
        if self.holder is not None:
            self.event.set()
        self.holder = me
        return me

    def release(self, me: object) -> None:
        if self.holder is me:
            self.holder = None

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

# The co-hosted dashboard reads this file in read-only mode. Reading it never touches a handle's queue.
HISTORY_FILE = Path(__file__).resolve().with_name("history.sqlite3")
_history = None
_INSERT = "INSERT INTO messages (at, sender, recipient, body) VALUES (?, ?, ?, ?)"


def _past_messages(folder):
    rows = []
    for path in sorted(folder.glob("inbox-*.log")):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                stamp, _, payload = line.partition(" ")
                try:
                    batch = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(batch, dict) or not isinstance(batch.get("messages"), list):
                    continue
                recipient = batch.get("handle") or path.stem.removeprefix("inbox-")
                if not isinstance(recipient, str) or recipient == "dashboard-chat":
                    continue
                for msg in batch["messages"]:
                    if not isinstance(msg, dict) or not all(isinstance(msg.get(k), str) for k in ("from", "body")):
                        continue
                    if msg["from"] != "dashboard-chat":
                        at = msg.get("at") if isinstance(msg.get("at"), str) else stamp
                        rows.append((at, msg["from"], recipient, msg["body"]))
    return sorted(rows, key=lambda row: row[0])


def _open_history():
    global _history
    if _history is None:
        os.close(os.open(HISTORY_FILE, os.O_CREAT | os.O_WRONLY, 0o600))
        db = sqlite3.connect(HISTORY_FILE, timeout=1)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone():
                    db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, at TEXT NOT NULL, sender TEXT NOT NULL, "
                               "recipient TEXT NOT NULL, body TEXT NOT NULL)")
                    db.executemany(_INSERT, _past_messages(HISTORY_FILE.parent))
        except BaseException:
            db.close()
            raise
        _history = db
    return _history


def _box(handle: str) -> Box:
    box = _boxes.get(handle)
    if box is None:
        box = _boxes[handle] = Box()
    return box


def _message(body: str, sender: str, addr: str = "mcp") -> dict:
    """`from` is the handle the sender names, which the shared token does not prove; `addr` is the network address
    the message came from, so a handle sent from an unexpected machine shows."""
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"from": sender or "unknown", "body": body, "at": now, "addr": addr}


def _enqueue(to, body, sender, addr="mcp"):
    message = _message(body, sender, addr)
    box = _box(to)
    box.put(message)
    if "dashboard-chat" not in (to, message["from"]):
        try:
            with _open_history() as db:
                db.execute(_INSERT, (message["at"], message["from"], to, body))
        except (OSError, sqlite3.Error, UnicodeError) as exc:
            print(f"Mailbox history write failed: {exc}", file=sys.stderr, flush=True)
    return len(box.items)


def _clamp(value, default: int = 240) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = default
    return max(1, min(seconds, MAX_WAIT_S))


async def _wait(handle: str, timeout_s: int, gone=None) -> dict:
    """Return the handle's pending messages as soon as there are any, or time out empty.

    `gone` is an async check that the caller hung up; a waiter that hung up takes nothing, and messages
    drained for one that hung up in the same instant go back to the front of the queue. A newer wait on the
    same handle ends this one at once with "superseded" and nothing taken.
    """
    box = _box(handle)
    me = box.take_turn()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    empty = {"messages": [], "timed_out": True, "handle": handle}
    superseded = {"messages": [], "timed_out": False, "superseded": True, "handle": handle}
    try:
        while True:
            if box.holder is not me:
                return superseded
            if box.items:
                messages = box.drain()
                if gone is not None and await gone():
                    box.put_back(messages)
                    return empty
                if box.holder is not me:  # a newer waiter came while the hang-up was checked
                    box.put_back(messages)
                    return superseded
                return {"messages": messages, "timed_out": False, "handle": handle}
            box.event.clear()  # woken with nothing queued: an older waiter was told to stop
            left = deadline - loop.time()
            if left <= 0 or (gone is not None and await gone()):
                return empty
            try:
                await asyncio.wait_for(box.event.wait(), timeout=min(left, 5.0))
            except asyncio.TimeoutError:
                pass
    finally:
        box.release(me)


@mcp.tool()
async def await_message(handle: str, timeout_s: int = 240) -> dict:
    """Wait for messages addressed to `handle` and return all pending ones.

    Returns {"messages": [{"from", "body", "at"}, ...], "timed_out": bool, "handle": handle} the instant a
    message arrives, or empty at the timeout. After handling what you get, call it again to keep listening.
    One waiter per handle: a newer wait on it ends this one at once, empty, with "superseded": true.
    """
    return await _wait(handle, _clamp(timeout_s))


@mcp.tool()
async def send_message(to: str, body: str, sender: str = "") -> str:
    """Queue `body` for handle `to`, waking whatever is waiting on it. `sender` is your own handle."""
    return f"queued for {to!r} (depth {_enqueue(to, body, sender)})"


@mcp.custom_route("/inject", methods=["POST"])
async def inject(request: Request):
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or not data.get("to") or not isinstance(data.get("body"), str):
        return JSONResponse({"ok": False, "error": "need JSON {to, body[, from]}"}, status_code=400)
    depth = _enqueue(str(data["to"]), data["body"], str(data.get("from") or ""), request.client.host if request.client else "unknown")
    return JSONResponse({"ok": True, "to": data["to"], "depth": depth})


@mcp.custom_route("/await", methods=["GET"])
async def await_http(request: Request):
    handle = request.query_params.get("handle")
    if not handle:
        return JSONResponse({"ok": False, "error": "need ?handle="}, status_code=400)
    timeout_s = _clamp(request.query_params.get("timeout"))
    result = await _wait(handle, timeout_s, gone=request.is_disconnected)
    if result.get("superseded"):
        return JSONResponse({"ok": False, "error": SUPERSEDED, "handle": handle, "messages": []}, status_code=409)
    return JSONResponse(result)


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


def keep_alive(sock: socket.socket) -> None:
    """Turn on TCP keepalive with the timings above; an option the platform lacks is skipped."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (("TCP_KEEPIDLE", KEEPIDLE_S), ("TCP_KEEPINTVL", KEEPINTVL_S), ("TCP_KEEPCNT", KEEPCNT)):
        option = getattr(socket, name, None)
        if option is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, option, value)
            except OSError:
                pass


if __name__ == "__main__":
    if not TOKEN and BIND not in LOOPBACK:
        sys.exit("refusing to listen beyond loopback without a token (MAILBOX_TOKEN or the .token file)")
    try:
        _open_history()
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        print(f"Mailbox history unavailable: {exc}", file=sys.stderr, flush=True)
    app = mcp.streamable_http_app()
    app.add_middleware(TokenGate)
    config = uvicorn.Config(app, host=BIND, port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    listening = config.bind_socket()
    keep_alive(listening)  # each accepted connection inherits it
    print(f"mailbox on http://{BIND}:{PORT}  token {'required' if TOKEN else 'off (loopback only)'}", flush=True)
    server.run(sockets=[listening])
    if not server.started:
        sys.exit(3)
