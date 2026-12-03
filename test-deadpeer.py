"""Prove that listen.py leaves a server that died without a word within minutes, and that nothing else changed.

Usage: python3 -I -B test-deadpeer.py [--subject PATH] [--hang PATH ...] [--window S] [--hold S] [--work DIR] [--keep]

It runs in a network namespace of its own (`unshare -rn`: unprivileged user namespaces, `ip` and `nft`), so it
touches no server and no network of the machine. Inside it, on its private loopback, it starts three servers of
its own (server.py beside this file, by `uv run --offline` from uv's cache, warmed first outside the namespace) with a
fresh token, and runs copies of the listeners under test from a scratch folder, so their inbox logs land there.

1. The cut. The subject (default: listen.py beside this file) and each --hang listener (an older listen.py, a broken
   copy) wait on server A with the default 12-hour wait; then an nft rule drops every packet to and from A's port, so
   A vanishes without a FIN or RST, as when its machine goes down. At the same time server C is cut the same way and,
   10 seconds later, answers every packet sent to it with a TCP reset, as a rebooted machine's kernel does for a
   connection it no longer knows; the subject and each --hang listener wait on C too. A third subject waits on server
   B, never cut. Pass: the subject on A exits 3 within --window seconds of the cut (default 240) with one "went away"
   line on stderr, and the one on C within 120 seconds, at its first keepalive probe; each --hang listener, on A and
   on C, is still waiting at --hold seconds (default 360); the listener on B is still waiting too, through its
   keepalive probes, and then takes a message and exits 0.
2. A short wait that ends empty, every listener in turn: exit 0 and the same output.
3. A message, every listener in turn, and the subject once with no arguments (its handle from MAILBOX_NAME): exit 0,
   the message in the JSON, one line in inbox-<handle>.log.
4. Server B's process killed on a live machine: the connection resets and the subject exits 3 within seconds.
5. No server: the subject exits 1 with "cannot reach".
Prints one line a check and a RESULT line; exits 0 when every check passes. Standard library only (the servers use
uv's cached mcp, as run-server.sh does).
"""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT_A, PORT_B, PORT_C = 18765, 18766, 18767
UV = ["uv", "run", "--no-project", "--with", "mcp<2"]

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--subject", default=str(HERE / "listen.py"), help="the listen.py that must leave a dead server")
parser.add_argument("--hang", action="append", default=[], help="a listen.py expected to hang on a dead server")
parser.add_argument("--window", type=float, default=240, help="seconds after the cut the subject must exit within")
parser.add_argument("--hold", type=float, default=360, help="seconds after the cut each --hang must still wait at")
parser.add_argument("--work", help="scratch folder to create (default: a new temporary folder)")
parser.add_argument("--keep", action="store_true", help="keep the scratch folder")
parser.add_argument("--in-ns", action="store_true", help=argparse.SUPPRESS)
args = parser.parse_args()

if not args.in_ns:
    for tool in ("unshare", "ip", "nft", "uv"):
        if not shutil.which(tool):
            sys.exit(f"test-deadpeer: {tool} not found")
    warm = subprocess.run(UV + ["python", "-c", "import mcp, uvicorn"], cwd=HERE, capture_output=True, text=True)
    if warm.returncode:
        sys.exit(f"test-deadpeer: uv could not provide mcp: {warm.stderr.strip()[-300:]}")
    os.execvp("unshare", ["unshare", "-rn", sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--in-ns",
                          *sys.argv[1:]])

results: list[tuple[bool, str]] = []
procs: list[subprocess.Popen] = []
servers: dict[int, subprocess.Popen] = {}
TOKEN = secrets.token_urlsafe(24)
ENV = {**os.environ, "MAILBOX_HOST": "127.0.0.1", "MAILBOX_TOKEN": TOKEN, "MAILBOX_NAME": "deadpeer-test"}


def check(ok: bool, name: str, detail: str) -> bool:
    results.append((ok, name))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)
    return ok


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:12]


def get(port: int, path: str, timeout: float = 3) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Authorization": "Bearer " + TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def start_server(port: int, folder: Path) -> None:
    log = open(folder / f"server-{port}.log", "w")
    servers[port] = subprocess.Popen(UV[:2] + ["--offline"] + UV[2:] + ["python", "server.py"], cwd=folder,
                                     env={**ENV, "MAILBOX_PORT": str(port)}, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if get(port, "/health", 1).get("ok"):
                return
        except OSError:
            time.sleep(0.3)
    sys.exit(f"test-deadpeer: server on {port} did not come up (see {log.name})")


def stop_server(port: int) -> None:
    p = servers.pop(port, None)
    if p and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()


class Listener:
    def __init__(self, folder: Path, port: int, argv: list[str], env: dict | None = None) -> None:
        self.folder, self.port = folder, port
        self.out, self.err = folder / f"out-{len(procs)}.txt", folder / f"err-{len(procs)}.txt"
        with open(self.out, "w") as o, open(self.err, "w") as e:
            self.p = subprocess.Popen([sys.executable, "-I", "-B", str(folder / "listen.py"), *argv],
                                      env={**ENV, "MAILBOX_PORT": str(port), **(env or {})}, stdout=o, stderr=e)
        procs.append(self.p)
        self.started = time.monotonic()
        self.ended: float | None = None

    def poll(self) -> int | None:
        code = self.p.poll()
        if code is not None and self.ended is None:
            self.ended = time.monotonic()
        return code

    def wait(self, seconds: float) -> int | None:
        deadline = time.monotonic() + seconds
        while self.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        return self.poll()

    def stdout(self) -> str:
        return self.out.read_text()

    def stderr(self) -> str:
        return self.err.read_text()

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(5)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()


def waiting(port: int, handles: list[str], seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if all(h in get(port, "/handles") for h in handles):
                return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


def inject(port: int, to: str, body: str) -> bool:
    r = subprocess.run([sys.executable, "-I", "-B", str(WORK / "inject" / "inject.py"), "--as", "deadpeer-test", to,
                        body], env={**ENV, "MAILBOX_PORT": str(port)}, capture_output=True, text=True, timeout=20)
    return r.returncode == 0


def reachable(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        return True
    except OSError:
        return False


def nft(script: str) -> None:
    subprocess.run(["nft", "-f", "-"], input=script, text=True, check=True)


def one_line(text: str) -> str:
    return text.strip().replace("\n", " | ")


WORK = Path(args.work) if args.work else Path(tempfile.mkdtemp(prefix="mailbox-deadpeer-"))
if args.work:
    WORK.mkdir(parents=True)  # a new folder: an existing one is refused, so the cleanup never removes a stranger's
try:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    sysctl = {k: Path(f"/proc/sys/net/ipv4/tcp_keepalive_{k}").read_text().strip() for k in ("time", "intvl", "probes")}
    print(f"namespace: own loopback, kernel keepalive defaults {sysctl}, servers on {PORT_A} (cut), {PORT_C} (cut,"
          f" then reset) and {PORT_B}")
    for name, src in (("server", HERE / "server.py"), ("inject", HERE / "inject.py")):
        (WORK / name).mkdir()
        shutil.copy2(src, WORK / name / src.name)
        shutil.copy2(HERE / "mailbox_config.py", WORK / name / "mailbox_config.py")
    roles = [("subject", Path(args.subject))] + [(f"hang-{i + 1}", Path(h)) for i, h in enumerate(args.hang)]
    for role, src in roles:
        (WORK / role).mkdir()
        shutil.copy2(src, WORK / role / "listen.py")
        shutil.copy2(HERE / "mailbox_config.py", WORK / role / "mailbox_config.py")
        print(f"{role}: {src} sha256 {sha(src)}")
    start_server(PORT_A, WORK / "server")
    start_server(PORT_B, WORK / "server")
    start_server(PORT_C, WORK / "server")

    # 1. The cut.
    subject = Listener(WORK / "subject", PORT_A, ["subject"])
    hangs = [Listener(WORK / role, PORT_A, [role]) for role, _ in roles[1:]]
    back = Listener(WORK / "subject", PORT_C, ["back-subject"])
    back_hangs = [Listener(WORK / role, PORT_C, [f"back-{role}"]) for role, _ in roles[1:]]
    live = Listener(WORK / "subject", PORT_B, ["live"])
    if not (waiting(PORT_A, ["subject"] + [r for r, _ in roles[1:]]) and waiting(PORT_B, ["live"])
            and waiting(PORT_C, ["back-subject"] + [f"back-{r}" for r, _ in roles[1:]])):
        sys.exit("test-deadpeer: the listeners never reached the servers")
    time.sleep(2)
    drop_a = f" tcp dport {PORT_A} drop\n tcp sport {PORT_A} drop\n"
    head = "table inet deadpeer {\n chain out {\n type filter hook output priority 0; policy accept;\n"
    nft(head + drop_a + f" tcp dport {PORT_C} drop\n tcp sport {PORT_C} drop\n }}\n}}\n")
    cut = time.monotonic()
    blocked = [p for p in (PORT_A, PORT_C) if not reachable(p)]
    check(blocked == [PORT_A, PORT_C] and reachable(PORT_B), "cut",
          f"a fresh connect fails to {blocked}, to {PORT_B} {'works' if reachable(PORT_B) else 'fails'}")
    reset = False
    everyone = [subject, *hangs, back, *back_hangs, live]
    while time.monotonic() < cut + args.hold:
        if not reset and time.monotonic() >= cut + 10:
            nft("delete table inet deadpeer\n" + head + drop_a + f" tcp dport {PORT_C} reject with tcp reset\n }}\n}}\n")
            reset = True
        for x in everyone:
            x.poll()
        time.sleep(0.5)
    at = {x: (x.ended - cut if x.ended else None) for x in everyone}
    code, err = subject.poll(), one_line(subject.stderr())
    check(code == 3 and at[subject] is not None and at[subject] <= args.window and "went away" in err
          and len(subject.stderr().strip().splitlines()) == 1 and not subject.stdout().strip(),
          "subject leaves the dead server",
          f"exit {code} at {at[subject]:.1f} s after the cut ({subject.ended - subject.started:.1f} s after it started),"
          f" window {args.window:.0f} s; stderr: {err}" if at[subject] is not None
          else f"still waiting {args.hold:.0f} s after the cut, window {args.window:.0f} s")
    code, err = back.poll(), one_line(back.stderr())
    check(code == 3 and at[back] is not None and at[back] <= 120 and "went away" in err
          and len(back.stderr().strip().splitlines()) == 1, "subject leaves a server whose machine came back",
          f"exit {code} at {at[back]:.1f} s after the cut ({back.ended - back.started:.1f} s after it started),"
          f" window 120 s; stderr: {err}" if at[back] is not None
          else f"still waiting {args.hold:.0f} s after the cut, window 120 s")
    for (role, _), x, y in zip(roles[1:], hangs, back_hangs):
        check(x.poll() is None and y.poll() is None, f"{role} hangs on the dead server and on the one back",
              "; ".join(f"on {port}: " + (f"still waiting at {args.hold:.0f} s after the cut" if z.poll() is None
                        else f"exit {z.poll()} at {at[z]:.1f} s after the cut; stderr: {one_line(z.stderr())}")
                        for port, z in ((PORT_A, x), (PORT_C, y))))
    still = live.poll() is None
    sent = still and inject(PORT_B, "live", "after the hold")
    code = live.wait(10)
    try:
        got = json.loads(live.stdout())
    except ValueError:
        got = {}
    check(still and sent and code == 0 and [m.get("body") for m in got.get("messages", [])] == ["after the hold"],
          "a live server's listener is not cut short",
          f"waited {cut + args.hold - live.started:.0f} s on the uncut server ({'alive' if still else 'had exited'}),"
          f" then exit {code} with {[m.get('body') for m in got.get('messages', [])]}")
    for x in hangs + back_hangs:
        x.stop()
    nft("delete table inet deadpeer")

    # 2. A short wait that ends empty.
    outs = {}
    for role, _ in roles:
        x = Listener(WORK / role, PORT_B, ["empty", "2"])
        outs[role] = (x.wait(20), x.stdout().strip(), one_line(x.stderr()))
    first = outs["subject"]
    check(first[0] == 0 and json.loads(first[1] or "{}") == {"messages": [], "timed_out": True, "handle": "empty"}
          and all(o == first for o in outs.values()), "an empty wait ends as before",
          "; ".join(f"{r}: exit {o[0]} {o[1]}{' stderr ' + o[2] if o[2] else ''}" for r, o in outs.items()))

    # 3. A message, and the subject with no arguments.
    shapes = {}
    for role, _ in roles:
        x = Listener(WORK / role, PORT_B, ["msg"])
        ok = waiting(PORT_B, ["msg"]) and inject(PORT_B, "msg", f"hello {role}")
        code = x.wait(10)
        try:
            got = json.loads(x.stdout())
        except ValueError:
            got = {}
        logged = (WORK / role / "inbox-msg.log").read_text().splitlines() if (WORK / role / "inbox-msg.log").exists() else []
        shapes[role] = (code, [(m.get("from"), m.get("body")) for m in got.get("messages", [])], got.get("timed_out"),
                        len(logged), f"hello {role}" in "".join(logged))
    check(all(ok and s[0] == 0 and s[1] == [("deadpeer-test", f"hello {r}")] and s[2] is False and s[3] == 1 and s[4]
              for r, s in shapes.items()), "a message arrives as before",
          "; ".join(f"{r}: exit {s[0]}, messages {s[1]}, timed_out {s[2]}, inbox log lines {s[3]}" for r, s in shapes.items()))
    x = Listener(WORK / "subject", PORT_B, [], env={"MAILBOX_NAME": "named"})
    ok = waiting(PORT_B, ["named"]) and inject(PORT_B, "named", "to the default handle")
    code = x.wait(10)
    check(ok and code == 0 and json.loads(x.stdout() or "{}").get("handle") == "named", "no arguments: the default handle",
          f"exit {code}, {one_line(x.stdout())[:160]}")

    # 4. Server B's process killed on a live machine.
    crash = [Listener(WORK / role, PORT_B, [f"crash-{role}"]) for role, _ in roles]
    waiting(PORT_B, [f"crash-{role}" for role, _ in roles])
    killed = time.monotonic()
    stop_server(PORT_B)
    for x in crash:
        x.wait(15)
    lines = [f"{role}: exit {x.poll()} at {(x.ended or time.monotonic()) - killed:.1f} s, stderr: {one_line(x.stderr())}"
             for (role, _), x in zip(roles, crash)]
    s = crash[0]
    check(s.poll() == 3 and s.ended - killed < 10 and "went away" in s.stderr(), "a killed server process",
          "; ".join(lines))
    for x in crash:
        x.stop()

    # 5. No server.
    x = Listener(WORK / "subject", PORT_B, ["nobody", "5"])
    code = x.wait(15)
    check(code == 1 and "cannot reach" in x.stderr(), "no server", f"exit {code}, stderr: {one_line(x.stderr())}")
finally:
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.wait()
    for port in list(servers):
        stop_server(port)
    if not args.keep:
        shutil.rmtree(WORK, ignore_errors=True)

passed = sum(ok for ok, _ in results)
print(f"RESULT {passed}/{len(results)} checks pass" + ("" if passed == len(results) else ": FAIL " + ", ".join(
    n for ok, n in results if not ok)) + (f"  (scratch kept: {WORK})" if args.keep else ""))
sys.exit(0 if results and passed == len(results) else 1)
