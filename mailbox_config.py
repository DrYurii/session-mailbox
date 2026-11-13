"""Per-machine settings shared by the scripts: where the mailbox is, the token, and this machine's handle.

Each value comes from an environment variable or, failing that, from the first line of a small file beside
the scripts. The files are gitignored: they differ per machine and the token is a secret. `configure.py`
writes them.

  host    MAILBOX_HOST   .host    the server machine's address (default 127.0.0.1)
  port    MAILBOX_PORT            default 8765
  token   MAILBOX_TOKEN  .token   the shared secret every route but /health asks for
  name    MAILBOX_NAME   .name    this machine's own handle, such as master or windows
"""
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _first_line(filename: str) -> str:
    path = HERE / filename
    if not path.exists():
        return ""
    raw = path.read_bytes()
    # A file made by a Windows shell redirect can be UTF-16; one made anywhere else is UTF-8.
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    parts = text.split()
    return parts[0] if parts else ""


HOST = os.environ.get("MAILBOX_HOST") or _first_line(".host") or "127.0.0.1"
PORT = int(os.environ.get("MAILBOX_PORT") or 8765)
TOKEN = os.environ.get("MAILBOX_TOKEN") or _first_line(".token")
NAME = os.environ.get("MAILBOX_NAME") or _first_line(".name")
AUTH = {"Authorization": "Bearer " + TOKEN} if TOKEN else {}
BASE = f"http://{HOST}:{PORT}"
