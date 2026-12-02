"""Wait for messages on a handle and print them. Run it as a background task: it exits when messages arrive.

Usage: python3 listen.py [handle] [timeout-seconds]      (Windows: py listen.py)
With no handle it listens on this machine's own name (.name, written by configure.py).
Prints one JSON object: {"messages": [{"from", "body", "at"}, ...], "timed_out": bool, "handle": ...}.
Standard library only. The default wait is the server's cap of 12 hours, so an idle listener wakes nobody.
Every answer that holds a message is also appended, one line with the time it was read, to inbox-<handle>.log beside
this script (gitignored), so a listener whose output was lost (started detached, or chained into another command)
loses no message: read that file's last lines when a message may have gone astray.
"""
import datetime
import http.client
import socket
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mailbox_config as cfg  # noqa: E402

handle = sys.argv[1] if len(sys.argv) > 1 else cfg.NAME
if not handle:
    sys.exit("usage: listen.py [handle] [timeout-seconds]  (no handle given and no .name file)")
timeout_s = int(sys.argv[2]) if len(sys.argv) > 2 else 12 * 3600

try:
    conn = http.client.HTTPConnection(cfg.HOST, cfg.PORT, timeout=timeout_s + 60)
    conn.connect()
    conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)  # notice a dead link instead of hanging
    conn.request("GET", f"/await?handle={urllib.parse.quote(handle)}&timeout={timeout_s}", headers=cfg.AUTH)
    resp = conn.getresponse()
    body = resp.read().decode()
except OSError as e:
    sys.exit(f"cannot reach the mailbox at {cfg.BASE}: {e}  (run check.py)")
if resp.status != 200:
    sys.exit(f"mailbox answered {resp.status}: {body}  (run check.py)")
if '"messages": []' not in body and '"messages":[]' not in body:
    try:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        safe = ''.join(c if c.isalnum() or c in '-_' else '_' for c in handle)
        with open(Path(__file__).resolve().parent / f'inbox-{safe}.log', 'a', encoding='utf-8') as f:
            f.write(f'{stamp} {body.strip()}\n')
    except OSError:
        pass
print(body)
