"""Write this machine's settings: the server's address, this machine's handle, the token.

Usage (Windows: py in place of python3):
  python3 configure.py --host 192.168.1.14 --name windows    set the server address and this machine's handle
  python3 configure.py --token                                paste the token at a hidden prompt
  python3 configure.py --new-token                            make a fresh token (on the server machine)
  python3 configure.py --show                                 print the settings and the token's fingerprint

The values land in .host, .name and .token beside the scripts, all gitignored. The token is never printed:
--show prints a short fingerprint of it, which must be the same on both machines.
"""
import argparse
import getpass
import hashlib
import os
import secrets
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def write(filename: str, value: str, secret: bool = False) -> None:
    path = HERE / filename
    path.write_text(value.strip() + "\n", encoding="utf-8")
    if secret and os.name == "posix":
        path.chmod(0o600)
    print(f"wrote {filename}")


parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--host", help="the server machine's address")
parser.add_argument("--name", help="this machine's own handle, such as master or windows")
parser.add_argument("--token", action="store_true", help="paste the token at a hidden prompt")
parser.add_argument("--new-token", action="store_true", help="generate a fresh token (server machine only)")
parser.add_argument("--show", action="store_true", help="print the settings and the token's fingerprint")
args = parser.parse_args()

if not any((args.host, args.name, args.token, args.new_token, args.show)):
    parser.print_help()
    sys.exit(1)
if args.host:
    write(".host", args.host)
if args.name:
    write(".name", args.name)
if args.new_token:
    write(".token", secrets.token_urlsafe(32), secret=True)
if args.token:
    pasted = getpass.getpass("token (hidden): ").strip()
    if not pasted:
        sys.exit("nothing pasted; .token left as it was")
    write(".token", pasted, secret=True)
if args.show:
    sys.path.insert(0, str(HERE))
    import mailbox_config as cfg

    fingerprint = hashlib.sha256(cfg.TOKEN.encode()).hexdigest()[:12] if cfg.TOKEN else "MISSING"
    print(f"server: {cfg.BASE}")
    print(f"name:   {cfg.NAME or '(not set)'}")
    print(f"token fingerprint: {fingerprint}")
