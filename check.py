"""Check that this machine can reach the mailbox, and say what to fix when it cannot.

Usage: python3 check.py      (Windows: py check.py)
Exit 0 when the server answers and accepts the token. Standard library only.
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mailbox_config as cfg  # noqa: E402

print(f"mailbox: {cfg.BASE}   this machine's name: {cfg.NAME or '(not set)'}   token: {'set' if cfg.TOKEN else 'MISSING'}")

try:
    with urllib.request.urlopen(cfg.BASE + "/health", timeout=5) as r:
        json.load(r)
except OSError as e:
    print(f"FAIL  cannot reach the server: {e}")
    print("      Check, in this order: the server is running on the other machine; .host holds its current")
    print(f"      address; that machine's firewall lets this one in on TCP port {cfg.PORT}.")
    sys.exit(1)
print("ok    the server answers")

if not cfg.TOKEN:
    print("FAIL  no token on this machine: run configure.py --token and paste the server's token")
    sys.exit(1)
req = urllib.request.Request(cfg.BASE + "/handles", headers=cfg.AUTH)
try:
    with urllib.request.urlopen(req, timeout=5) as r:
        waiting = json.load(r)
except urllib.error.HTTPError as e:
    if e.code == 401:
        print("FAIL  the server refused the token: this machine's .token differs from the server's")
        print("      Compare `configure.py --show` on both machines; the token fingerprints must match.")
    else:
        print(f"FAIL  the server answered {e.code}")
    sys.exit(1)
print("ok    the token is accepted")
if not cfg.NAME:
    print("note  no name set: run configure.py --name <handle> so messages say who sent them")
print("queued messages per handle:", waiting or "none")
