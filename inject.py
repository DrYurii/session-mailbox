"""Send one message to a handle.

Usage: python3 inject.py <to-handle> <text...>      (Windows: py inject.py <to-handle> <text...>)
The message is stamped with this machine's own name (.name, written by configure.py). Standard library only.
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mailbox_config as cfg  # noqa: E402

if len(sys.argv) < 3:
    sys.exit("usage: inject.py <to-handle> <text...>")
payload = {"to": sys.argv[1], "body": " ".join(sys.argv[2:]), "from": cfg.NAME}
headers = {"Content-Type": "application/json", **cfg.AUTH}
req = urllib.request.Request(cfg.BASE + "/inject", data=json.dumps(payload).encode(), headers=headers, method="POST")
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        print(json.load(r))
except urllib.error.HTTPError as e:
    sys.exit(f"mailbox answered {e.code}  (run check.py)")
except OSError as e:
    sys.exit(f"cannot reach the mailbox at {cfg.BASE}: {e}  (run check.py)")
