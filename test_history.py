"""The dashboard reader and delivery see the same HTTP and MCP messages independently."""
import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server


class MailboxHistoryTest(unittest.TestCase):
    def test_history_and_live_delivery(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, "_boxes", {}), patch.object(server, "_history", None):
            archive = Path(tmp) / "history.sqlite3"
            with patch.object(server, "HISTORY_FILE", archive):
                msg = {"from": "alpha", "at": "2026-12-07T12:00:00Z", "body": "Earlier message"}
                batch = {"messages": [msg, dict(msg, **{"from": "dashboard-chat"})], "handle": "beta"}
                (Path(tmp) / "inbox-beta.log").write_text("bad line\n" + msg["at"] + " " + json.dumps(batch) + "\n")
                req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"),
                                      json=AsyncMock(return_value={"to": "alpha", "from": "beta", "body": "HTTP"}))
                async def exchange():
                    await server.inject(req)
                    await server.send_message("beta", "MCP", "alpha")
                    await server.send_message("dashboard-chat", "Private reply", "master")
                    await server.send_message("master", "Private draft", "dashboard-chat")
                    db = server._open_history()
                    self.assertEqual(db.execute("SELECT sender, recipient, body FROM messages ORDER BY id").fetchall(),
                                     [("alpha", "beta", "Earlier message"), ("beta", "alpha", "HTTP"), ("alpha", "beta", "MCP")])
                    for handle, text in (("alpha", "HTTP"), ("beta", "MCP"), ("master", "Private draft"), ("dashboard-chat", "Private reply")):
                        result = await server._wait(handle, 1)
                        self.assertEqual([m["body"] for m in result["messages"]], [text])
                try:
                    asyncio.run(exchange())
                    server._history.close()
                    server._history = None
                    self.assertEqual(server._open_history().execute("SELECT COUNT(*) FROM messages").fetchone(), (3,))
                    self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
                    with patch.object(server, "_open_history", side_effect=sqlite3.OperationalError("read-only test database")):
                        self.assertEqual(server._enqueue("alpha", "Still delivered", "beta"), 1)
                finally:
                    if server._history:
                        server._history.close()
