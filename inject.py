"""Send one message to a handle.

Usage: python3 inject.py [--as <my-handle>] <to-handle> <text...>      (Windows: py inject.py ...)
The message is stamped with this machine's own name (.name, written by configure.py), or with the handle given
after --as, which is how several sessions on one machine each sign as themselves. Standard library only.
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mailbox_config as cfg  # noqa: E402

args = sys.argv[1:]
sender = cfg.NAME
if len(args) >= 2 and args[0] == "--as":
    sender, args = args[1], args[2:]
if len(args) < 2:
    sys.exit("usage: inject.py [--as <my-handle>] <to-handle> <text...>")
payload = {"to": args[0], "body": " ".join(args[1:]), "from": sender}
headers = {"Content-Type": "application/json", **cfg.AUTH}
req = urllib.request.Request(cfg.BASE + "/inject", data=json.dumps(payload).encode(), headers=headers, method="POST")
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        print(json.load(r))
except urllib.error.HTTPError as e:
    sys.exit(f"mailbox answered {e.code}  (run check.py)")
except OSError as e:
    sys.exit(f"cannot reach the mailbox at {cfg.BASE}: {e}  (run check.py)")
