"""Protocol test for a running mailbox server. Needs the MCP client library, so it runs on the server machine:

  uv run --no-project --with "mcp<2" python probe.py      (MAILBOX_HOST picks another address to test through)

Checks that /health is open, that the other routes refuse a request without the token, that the HTTP and the
MCP long-poll each return a message injected while they wait, and that an empty handle times out cleanly.
"""
import asyncio
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamablehttp_client  # noqa: E402

import mailbox_config as cfg  # noqa: E402


def http(method: str, path: str, payload=None, auth: bool = True, timeout: int = 30):
    headers = {"Content-Type": "application/json"}
    if auth:
        headers.update(cfg.AUTH)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(cfg.BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, None


async def main() -> int:
    results = []

    def check(name: str, ok: bool) -> None:
        results.append(bool(ok))
        print(("ok    " if ok else "FAIL  ") + name)

    print(f"probing {cfg.BASE}")
    status, _ = http("GET", "/health", auth=False)
    check("health is open", status == 200)
    if cfg.TOKEN:
        status, _ = http("POST", "/inject", {"to": "x", "body": "y"}, auth=False)
        check("inject without the token is refused", status == 401)
        status, _ = http("GET", "/await?handle=x&timeout=1", auth=False)
        check("await without the token is refused", status == 401)
        status, _ = http("POST", "/mcp", {}, auth=False)
        check("the MCP endpoint without the token is refused", status == 401)

    got = {}
    waiter = threading.Thread(target=lambda: got.update(r=http("GET", "/await?handle=probe-http&timeout=15")))
    waiter.start()
    await asyncio.sleep(1.0)
    http("POST", "/inject", {"to": "probe-http", "body": "PING http", "from": "probe"})
    await asyncio.to_thread(waiter.join, 20)
    status, res = got.get("r", (0, None))
    check(
        "HTTP long-poll returns the injected message",
        status == 200 and res and any(m.get("body") == "PING http" for m in res["messages"]),
    )

    async with streamablehttp_client(cfg.BASE + "/mcp", headers=cfg.AUTH) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            poll = asyncio.create_task(s.call_tool("await_message", {"handle": "probe-mcp", "timeout_s": 15}))
            await asyncio.sleep(1.0)
            await asyncio.to_thread(http, "POST", "/inject", {"to": "probe-mcp", "body": "PING mcp", "from": "probe"})
            res = await poll
            blob = " ".join(getattr(c, "text", "") or "" for c in res.content)
            check("MCP long-poll returns the injected message", "PING mcp" in blob)

    status, res = await asyncio.to_thread(http, "GET", "/await?handle=probe-empty&timeout=1")
    check("an empty handle times out cleanly", status == 200 and res["timed_out"] and res["messages"] == [])

    print("PASS" if all(results) else "FAIL")
    return 0 if all(results) else 1


sys.exit(asyncio.run(main()))
