"""Wait for messages on a handle and print them. Run it as a background task: it exits when messages arrive.

Usage: python3 listen.py [handle] [timeout-seconds]
With no handle it listens on this machine's own name (.name, written by configure.py).
Prints one JSON object: {"messages": [{"from", "body", "at"}, ...], "timed_out": bool, "handle": ...}.
Standard library only. The default wait is the server's cap of 12 hours, so an idle listener wakes nobody.
Every answer that holds a message is also appended, one line with the time it was read, to inbox-<handle>.log beside
this script (gitignored), so a listener whose output was lost (started detached, or chained into another command)
loses no message: read that file's last lines when a message may have gone astray.

A server it cannot reach at the start (down, restarting, its machine away) is tried again quietly, after 1, 2, 4 and
8 seconds and then every 10, for up to 5 minutes, so a listener re-armed while the server restarts waits for it
instead of waking its session at once; once connected it waits as it always did.

Exit codes: 0 with the JSON above, whether messages came or the wait ended empty. 1 when the server could not be
reached for 5 minutes, or refused the request, so nothing was waited on. 3 when the server went away during the wait,
with one line on stderr saying so: its process ended (the connection resets at once), or its machine rebooted or
dropped off the network, which sends nothing, and TCP keepalive finds that within about three minutes. Both are
answered by starting the listener again; the server's queue keeps what was sent meanwhile unless the server itself
restarted. 4 when a newer listener took the handle (the server keeps one listener per handle, the newest), with one
line on stderr saying so: this listener ends without a message and is not started again, since another is listening.
"""
import datetime
import http.client
import socket
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mailbox_config as cfg  # noqa: E402

# A server whose machine reboots or loses the network sends no FIN or RST, so a plain read would wait out its whole
# timeout, deaf. Keepalive finds it: after KEEPIDLE_S seconds with nothing received the kernel probes every
# KEEPINTVL_S seconds, and the read fails once USER_TIMEOUT_MS has passed with nothing heard (Linux). A live server's
# kernel answers every probe however long the server holds the request, so a normal wait is not cut short.
KEEPIDLE_S = 60
KEEPINTVL_S = 30
KEEPCNT = 4
USER_TIMEOUT_MS = (KEEPIDLE_S + KEEPINTVL_S * KEEPCNT) * 1000  # 180 s; also bounds a request the server never acked
CONNECT_TIMEOUT_S = 10  # one attempt to connect
RETRY_FOR_S = 300  # how long a server that cannot be reached is tried again before the listener gives up
RETRY_MAX_GAP_S = 10
GONE_EXIT = 3
SUPERSEDED_EXIT = 4


def keep_alive(sock: socket.socket) -> None:
    """Turn on TCP keepalive with the timings above; an option the platform lacks is skipped."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (("TCP_KEEPIDLE", KEEPIDLE_S), ("TCP_KEEPINTVL", KEEPINTVL_S), ("TCP_KEEPCNT", KEEPCNT),
                        ("TCP_USER_TIMEOUT", USER_TIMEOUT_MS)):
        option = getattr(socket, name, None)
        if option is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, option, value)
            except OSError:
                pass


def connect(wait_s: int) -> http.client.HTTPConnection:
    """Connect to the server, trying again quietly with a growing gap for up to RETRY_FOR_S seconds."""
    start = time.monotonic()
    gap = 1.0
    while True:
        conn = http.client.HTTPConnection(cfg.HOST, cfg.PORT, timeout=CONNECT_TIMEOUT_S)
        try:
            conn.connect()
        except OSError as e:
            conn.close()
            left = RETRY_FOR_S - (time.monotonic() - start)
            if left <= 0:
                sys.exit(f"cannot reach the mailbox at {cfg.BASE}: {e}  (tried for {RETRY_FOR_S} s; run check.py)")
            time.sleep(min(gap, left))
            gap = min(gap * 2, RETRY_MAX_GAP_S)
            continue
        conn.sock.settimeout(wait_s + 60)
        keep_alive(conn.sock)
        return conn


handle = sys.argv[1] if len(sys.argv) > 1 else cfg.NAME
if not handle:
    sys.exit("usage: listen.py [handle] [timeout-seconds]  (no handle given and no .name file)")
timeout_s = int(sys.argv[2]) if len(sys.argv) > 2 else 12 * 3600

conn = connect(timeout_s)
try:
    conn.request("GET", f"/await?handle={urllib.parse.quote(handle)}&timeout={timeout_s}", headers=cfg.AUTH)
    resp = conn.getresponse()
    body = resp.read().decode()
except (OSError, http.client.HTTPException) as e:
    print(f"listen.py: the mailbox server at {cfg.BASE} went away while {handle} waited ({str(e) or type(e).__name__});"
          " start the listener again", file=sys.stderr, flush=True)
    sys.exit(GONE_EXIT)
if resp.status == 409:
    print(f"listen.py: a newer listener took the handle {handle!r} (the server keeps one per handle), so this one ends"
          f" without a message; start no other listener on {handle!r}: if none of yours is still running, another"
          " session listens on it", file=sys.stderr, flush=True)
    sys.exit(SUPERSEDED_EXIT)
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
