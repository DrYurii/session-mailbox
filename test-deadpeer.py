"""Prove that a listener leaves a server that died without a word, that the server keeps one listener per handle and
drops one whose machine vanished, that a listener waits out a server that is down, and that nothing else changed.

Usage: python3 -I -B test-deadpeer.py [--subject PATH] [--server PATH] [--hang PATH ...] [--other PATH ...]
                                      [--window S] [--hold S] [--trials N] [--cap S] [--late S] [--work DIR] [--keep]

It runs in a network namespace of its own (`unshare -rn`: unprivileged user namespaces, `ip`, `nft` and `ss`), so it
touches no server and no network of the machine. Inside it, on its private loopback, it starts servers of its own
(--server, default server.py beside this file, by `uv run --offline` from uv's cache, warmed first outside the
namespace) with a fresh token, and runs copies of the listeners under test from a scratch folder, so their inbox logs
land there. --hang names an older listen.py expected to hang on a dead server (one before keepalive); --other an older
listen.py run through every check but the cut (one still deployed elsewhere), its outcome printed beside the subject's.

1. The cut. The subject (default: listen.py beside this file) and each --hang listener wait on server A with the
   default 12-hour wait; then an nft rule drops every packet to and from A's port, so A vanishes without a FIN or RST,
   as when its machine goes down. At the same time server C is cut the same way and, 10 seconds later, answers every
   packet sent to it with a TCP reset, as a rebooted machine's kernel does for a connection it no longer knows, while
   C's own packets but those resets stay dropped (a rebooted machine's old server sends nothing, keepalive probes
   included); the subject and each --hang listener wait on C too. A third subject waits on server B, never cut. Pass:
   the subject on A exits 3 within --window seconds of the cut (default 240) with one "went away" line on stderr, and
   the one on C within 120 seconds, at its first keepalive probe; each --hang listener, on A and on C, is still waiting
   at --hold seconds (default 360); the listener on B is still waiting too, through both sides' keepalive probes, and
   then takes a message and exits 0.
   During the same hold:
   a. A vanished listener is dropped. A waiter on B whose one connection is then cut by its port (its machine went
      away; the server stays reachable) is dropped by the server's keepalive, so a message sent 240 s after the cut
      stays queued (depth 1), and a listener started after the hold takes it. Before, the dead waiter took it.
   b. A late server. Each listener starts on E, where no server runs yet; E's server starts --late seconds later
      (default 30). Pass: the subject waits quietly, reaches E, takes the message sent once it waits, and exits 0
      with nothing on stderr.
   c. No server. Each listener starts on F, where no server ever runs. Pass: the subject exits 1 with one "cannot
      reach" line between --cap - 5 and --cap + 30 seconds after it started (default cap 300), nothing on stdout.
2. A short wait that ends empty, every listener in turn: exit 0 and the same output.
3. A message, every listener in turn, and the subject once with no arguments (its handle from MAILBOX_NAME): exit 0,
   the message in the JSON, one line in inbox-<handle>.log.
4. Server B's process killed on a live machine: the connection resets and the subject exits 3 within seconds.
5. A stale waiter, --trials times (default 10): a waiter on D whose one connection is then cut by its port, a new
   subject listener on the same handle, then a message. Pass: the new listener takes it within 5 seconds every time,
   and once the cut is lifted the stale connection holds the server's 409, not the message.
6. Two live listeners: each listener in turn waits on D, then the subject starts on the same handle. Pass: the older
   ends within 2 seconds of the newer connecting, non-zero and with nothing on stdout (the subject with 4 and one
   "newer listener" line), and the newer takes the message sent next.
Prints one line a check and a RESULT line; exits 0 when every check passes. Standard library only (the servers use
uv's cached mcp, as run-server.sh does).
"""
import argparse
import hashlib
import http.client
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
PORT_A, PORT_B, PORT_C, PORT_D, PORT_E, PORT_F = 18765, 18766, 18767, 18768, 18769, 18770
UV = ["uv", "run", "--no-project", "--with", "mcp<2"]
KEPT_AT = 240  # seconds after the cut that the message to the vanished listener's handle is sent

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--subject", default=str(HERE / "listen.py"), help="the listen.py under test")
parser.add_argument("--server", default=str(HERE / "server.py"), help="the server.py under test")
parser.add_argument("--hang", action="append", default=[], help="a listen.py expected to hang on a dead server")
parser.add_argument("--other", action="append", default=[], help="an older listen.py run through all but the cut")
parser.add_argument("--window", type=float, default=240, help="seconds after the cut the subject must exit within")
parser.add_argument("--hold", type=float, default=360, help="seconds after the cut each --hang must still wait at")
parser.add_argument("--trials", type=int, default=10, help="stale-waiter trials (check 5)")
parser.add_argument("--cap", type=float, default=300, help="seconds the subject keeps trying a server that is down")
parser.add_argument("--late", type=float, default=30, help="seconds after the listeners that server E starts")
parser.add_argument("--work", help="scratch folder to create (default: a new temporary folder)")
parser.add_argument("--keep", action="store_true", help="keep the scratch folder")
parser.add_argument("--in-ns", action="store_true", help=argparse.SUPPRESS)
args = parser.parse_args()
if args.hold < KEPT_AT + 10:
    sys.exit(f"test-deadpeer: --hold must be at least {KEPT_AT + 10} s (the vanished-listener check sends at {KEPT_AT} s)")

if not args.in_ns:
    for tool in ("unshare", "ip", "nft", "ss", "uv"):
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
AUTH = {"Authorization": "Bearer " + TOKEN}
ENV = {**os.environ, "MAILBOX_HOST": "127.0.0.1", "MAILBOX_TOKEN": TOKEN, "MAILBOX_NAME": "deadpeer-test"}


def check(ok: bool, name: str, detail: str) -> bool:
    results.append((ok, name))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)
    return ok


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:12]


def get(port: int, path: str, timeout: float = 3) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=AUTH)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def launch_server(port: int, folder: Path) -> None:
    log = open(folder / f"server-{port}.log", "w")
    servers[port] = subprocess.Popen(UV[:2] + ["--offline"] + UV[2:] + ["python", "server.py"], cwd=folder,
                                     env={**ENV, "MAILBOX_PORT": str(port)}, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)


def healthy(port: int, timeout: float = 1) -> bool:
    try:
        return bool(get(port, "/health", timeout).get("ok"))
    except OSError:
        return False


def start_server(port: int, folder: Path) -> None:
    launch_server(port, folder)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if healthy(port):
            return
        time.sleep(0.3)
    sys.exit(f"test-deadpeer: server on {port} did not come up (see {folder / f'server-{port}.log'})")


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
            time.sleep(0.05)
        return self.poll()

    def stdout(self) -> str:
        return self.out.read_text()

    def stderr(self) -> str:
        return self.err.read_text()

    def bodies(self) -> list:
        try:
            got = json.loads(self.stdout())
        except ValueError:
            return []
        return [(m.get("from"), m.get("body")) for m in got.get("messages", [])]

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


def connected(x: Listener, port: int, seconds: float = 10) -> float | None:
    """The moment listener x holds an established connection to port (by its pid), or None."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        out = subprocess.run(["ss", "-Htnp", "state", "established", f"( dport = :{port} )"], capture_output=True,
                             text=True).stdout
        if f"pid={x.p.pid}," in out:
            return time.monotonic()
        if x.poll() is not None:
            return None
        time.sleep(0.05)
    return None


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


def stale_waiter(port: int, handle: str) -> tuple[http.client.HTTPConnection, int]:
    """A bare HTTP wait on handle, as listen.py sends it, from a socket of the test's own: (connection, its port)."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", f"/await?handle={handle}&timeout=43200", headers=AUTH)
    return c, c.sock.getsockname()[1]


def cut_conn(table: str, port: int) -> None:
    """Drop every packet of the one connection whose client side is on port: its machine vanished."""
    nft(f"table inet {table} {{\n chain out {{\n type filter hook output priority 0; policy accept;\n"
        f" tcp sport {port} drop\n tcp dport {port} drop\n }}\n}}\n")


def stale_answer(c: http.client.HTTPConnection, seconds: float) -> str:
    """What reached a cut connection once its cut is lifted (the server retransmits what it wrote meanwhile)."""
    c.sock.settimeout(seconds)
    try:
        r = c.getresponse()
        body = r.read().decode()
        try:
            data = json.loads(body)
        except ValueError:
            data = {}
        if r.status == 409:
            return "409 superseded"
        return f"{r.status} {[m.get('body') for m in data.get('messages', [])]}"
    except (OSError, http.client.HTTPException) as e:
        return f"nothing ({type(e).__name__})"
    finally:
        c.close()


WORK = Path(args.work) if args.work else Path(tempfile.mkdtemp(prefix="mailbox-deadpeer-"))
if args.work:
    WORK.mkdir(parents=True)  # a new folder: an existing one is refused, so the cleanup never removes a stranger's
try:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    sysctl = {k: Path(f"/proc/sys/net/ipv4/tcp_keepalive_{k}").read_text().strip() for k in ("time", "intvl", "probes")}
    print(f"namespace: own loopback, kernel keepalive defaults {sysctl}, servers on {PORT_A} (cut), {PORT_C} (cut,"
          f" then reset), {PORT_B}, {PORT_D}, {PORT_E} (late) and none on {PORT_F}")
    for name, src in (("server", Path(args.server)), ("inject", HERE / "inject.py")):
        (WORK / name).mkdir()
        shutil.copy2(src, WORK / name / src.name if name == "inject" else WORK / name / "server.py")
        shutil.copy2(HERE / "mailbox_config.py", WORK / name / "mailbox_config.py")
    print(f"server: {args.server} sha256 {sha(Path(args.server))}")
    roles = ([("subject", Path(args.subject))] + [(f"hang-{i + 1}", Path(h)) for i, h in enumerate(args.hang)]
             + [(f"other-{i + 1}", Path(o)) for i, o in enumerate(args.other)])
    hang_roles = [r for r, _ in roles if r.startswith("hang-")]
    for role, src in roles:
        (WORK / role).mkdir()
        shutil.copy2(src, WORK / role / "listen.py")
        shutil.copy2(HERE / "mailbox_config.py", WORK / role / "mailbox_config.py")
        print(f"{role}: {src} sha256 {sha(src)}")
    for port in (PORT_A, PORT_B, PORT_C, PORT_D):
        start_server(port, WORK / "server")

    # 1. The cut, and during its hold: a vanished listener, a late server, no server.
    subject = Listener(WORK / "subject", PORT_A, ["subject"])
    hangs = [Listener(WORK / role, PORT_A, [role]) for role in hang_roles]
    back = Listener(WORK / "subject", PORT_C, ["back-subject"])
    back_hangs = [Listener(WORK / role, PORT_C, [f"back-{role}"]) for role in hang_roles]
    live = Listener(WORK / "subject", PORT_B, ["live"])
    kept_conn, kept_port = stale_waiter(PORT_B, "kept")
    if not (waiting(PORT_A, ["subject"] + hang_roles) and waiting(PORT_B, ["live", "kept"])
            and waiting(PORT_C, ["back-subject"] + [f"back-{r}" for r in hang_roles])):
        sys.exit("test-deadpeer: the listeners never reached the servers")
    late = {role: Listener(WORK / role, PORT_E, [f"late-{role}"]) for role, _ in roles}
    none = {role: Listener(WORK / role, PORT_F, [f"none-{role}"]) for role, _ in roles}
    late_start = min(x.started for x in late.values())
    settle = time.monotonic() + 2
    while time.monotonic() < settle:  # polled meanwhile, so a listener that gives up at once is timed as such
        for x in [*late.values(), *none.values()]:
            x.poll()
        time.sleep(0.05)
    drop_a = f" tcp dport {PORT_A} drop\n tcp sport {PORT_A} drop\n"
    head = "table inet deadpeer {\n chain out {\n type filter hook output priority 0; policy accept;\n"
    nft(head + drop_a + f" tcp dport {PORT_C} drop\n tcp sport {PORT_C} drop\n }}\n}}\n")
    cut_conn("kept", kept_port)
    cut = time.monotonic()
    blocked = [p for p in (PORT_A, PORT_C) if not reachable(p)]
    check(blocked == [PORT_A, PORT_C] and reachable(PORT_B), "cut",
          f"a fresh connect fails to {blocked}, to {PORT_B} {'works' if reachable(PORT_B) else 'fails'}")
    reset = False
    e_launched = e_up = None
    late_sent: dict[str, float] = {}
    kept_depth = kept_sent = None
    everyone = [subject, *hangs, back, *back_hangs, live, *late.values(), *none.values()]
    while time.monotonic() < cut + args.hold:
        now = time.monotonic()
        if not reset and now >= cut + 10:
            nft("delete table inet deadpeer\n" + head + drop_a + f" tcp sport {PORT_C} tcp flags & ack == ack drop\n"
                f" tcp dport {PORT_C} reject with tcp reset\n }}\n}}\n")
            reset = True
        if e_launched is None and now >= late_start + args.late:
            launch_server(PORT_E, WORK / "server")
            e_launched = time.monotonic()
        if e_launched is not None and e_up is None and healthy(PORT_E, 0.3):
            e_up = time.monotonic()
        pending = [r for r, x in late.items() if r not in late_sent and x.poll() is None]
        if e_up is not None and pending:
            try:
                there = get(PORT_E, "/handles", 1)
            except OSError:
                there = {}
            for role in pending:
                if f"late-{role}" in there:
                    late_sent[role] = time.monotonic() if inject(PORT_E, f"late-{role}", f"late {role}") else -1
        if kept_sent is None and now >= cut + KEPT_AT:
            kept_sent = time.monotonic() if inject(PORT_B, "kept", "after the vanish") else -1
            time.sleep(0.5)
            try:
                kept_depth = get(PORT_B, "/handles").get("kept")
            except OSError as e:
                kept_depth = f"unread ({e})"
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
    for role, x, y in zip(hang_roles, hangs, back_hangs):
        check(x.poll() is None and y.poll() is None, f"{role} hangs on the dead server and on the one back",
              "; ".join(f"on {port}: " + (f"still waiting at {args.hold:.0f} s after the cut" if z.poll() is None
                        else f"exit {z.poll()} at {at[z]:.1f} s after the cut; stderr: {one_line(z.stderr())}")
                        for port, z in ((PORT_A, x), (PORT_C, y))))
    still = live.poll() is None
    sent = still and inject(PORT_B, "live", "after the hold")
    code = live.wait(10)
    check(still and sent and code == 0 and [b for _, b in live.bodies()] == ["after the hold"],
          "a live server's listener is not cut short",
          f"waited {cut + args.hold - live.started:.0f} s on the uncut server ({'alive' if still else 'had exited'}),"
          f" then exit {code} with {[b for _, b in live.bodies()]}")
    for x in hangs + back_hangs:
        x.stop()
    nft("delete table inet deadpeer")

    # 1a. The vanished listener on B: dropped by the server's keepalive, its message kept for the next listener.
    nft("delete table inet kept")
    kept_conn.close()
    x = Listener(WORK / "subject", PORT_B, ["kept"])
    code = x.wait(5)
    check(kept_sent not in (None, -1) and kept_depth == 1 and code == 0 and x.bodies() == [("deadpeer-test",
          "after the vanish")], "the server drops a listener whose machine vanished",
          f"a waiter on {PORT_B} cut by its port at the cut; a message sent {KEPT_AT} s after it: queue depth"
          f" {kept_depth} half a second later ({'kept' if kept_depth == 1 else 'taken by the dead waiter, lost'});"
          f" a listener started after the hold: exit {code}, {x.bodies()}")
    x.stop()

    # 1b. A late server.
    lines = []
    for role, x in late.items():
        x.wait(15)
        since = (x.ended - x.started) if x.ended else None
        lines.append(f"{role}: " + (f"exit {x.poll()} at {since:.1f} s, {x.bodies()}" if since is not None
                                    else "still waiting") + (f", stderr: {one_line(x.stderr())}" if x.stderr() else ""))
    s = late["subject"]
    check(e_up is not None and s.poll() == 0 and s.bodies() == [("deadpeer-test", "late subject")]
          and not s.stderr().strip() and s.ended is not None and s.ended > e_up, "a late server",
          (f"E's server launched {e_launched - late_start:.1f} s after the listeners, up at {e_up - late_start:.1f} s;"
           if e_up is not None else "E's server never came up;") + " " + "; ".join(lines))

    # 1c. No server for the whole retry window.
    s = none["subject"]
    s.wait(max(0.0, s.started + args.cap + 30 - time.monotonic()))
    lines = []
    for role, x in none.items():
        since = (x.ended - x.started) if x.ended else None
        lines.append(f"{role}: " + (f"exit {x.poll()} at {since:.1f} s" if since is not None else "still waiting")
                     + f", stderr: {one_line(x.stderr())[:200]}")
    since = (s.ended - s.started) if s.ended else None
    check(s.poll() == 1 and since is not None and args.cap - 5 <= since <= args.cap + 30
          and "cannot reach" in s.stderr() and len(s.stderr().strip().splitlines()) == 1 and not s.stdout().strip(),
          "no server for the whole retry window", f"cap {args.cap:.0f} s; " + "; ".join(lines))
    for x in [*late.values(), *none.values()]:
        x.stop()
    stop_server(PORT_E)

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
                        len(logged), f"hello {role}" in "".join(logged), ok)
    check(all(s[5] and s[0] == 0 and s[1] == [("deadpeer-test", f"hello {r}")] and s[2] is False and s[3] == 1 and s[4]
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

    # 5. A stale waiter, then a new listener on its handle, then a message.
    trials = []
    for i in range(args.trials):
        h, table = f"stale-{i + 1}", f"stale{i + 1}"
        c, cport = stale_waiter(PORT_D, h)
        ready = waiting(PORT_D, [h])
        cut_conn(table, cport)
        x = Listener(WORK / "subject", PORT_D, [h])
        joined = connected(x, PORT_D)
        time.sleep(1)  # its wait reaches the server
        body = f"trial {i + 1}"
        sent_at = time.monotonic()
        sent = ready and joined is not None and inject(PORT_D, h, body)
        code = x.wait(5)
        delivered = sent and code == 0 and x.bodies() == [("deadpeer-test", body)]
        depth = None
        if not delivered:
            try:
                depth = get(PORT_D, "/handles").get(h)
            except OSError:
                pass
        x.stop()
        nft(f"delete table inet {table}")
        answer = stale_answer(c, 30)
        trials.append((delivered, (x.ended - sent_at) if delivered else None, code, depth, answer, body))
    got = [t for t in trials if t[0]]
    lost = [t for t in trials if not t[0] and t[2] is None and t[3] == 0]
    answers: dict[str, int] = {}
    for t in trials:
        key = "409 superseded" if t[4] == "409 superseded" else ("200 with its message" if t[4] == f"200 {[t[5]]}"
                                                                 else t[4])
        answers[key] = answers.get(key, 0) + 1
    check(len(got) == args.trials and answers == {"409 superseded": args.trials}, "a stale waiter does not take the"
          f" next message", f"{len(got)} of {args.trials} delivered to the new listener"
          + (f" ({min(t[1] for t in got):.2f}-{max(t[1] for t in got):.2f} s after the send)" if got else "")
          + f"; {len(lost)} lost (the new listener still waiting 5 s after the send, the queue empty);"
          f" other {args.trials - len(got) - len(lost)}; the stale connection, cut lifted, held: {answers}")

    # 6. Two live listeners on one handle.
    lines, oks = [], []
    for role, _ in roles:
        h = f"pair-{role}"
        older = Listener(WORK / role, PORT_D, [h])
        old_in = connected(older, PORT_D)
        time.sleep(0.5)  # its wait reaches the server
        newer = Listener(WORK / "subject", PORT_D, [h])
        new_in = connected(newer, PORT_D)
        older.wait(5)
        time.sleep(0.5)
        sent = inject(PORT_D, h, f"pair {role}")
        newer.wait(5)
        older.wait(1)
        gap = (older.ended - new_in) if older.ended and new_in else None
        oc, nc = older.poll(), newer.poll()
        ok = (old_in is not None and new_in is not None and sent and oc not in (None, 0) and gap is not None
              and gap <= 2 and not older.stdout().strip() and nc == 0 and newer.bodies() == [("deadpeer-test",
                                                                                                f"pair {role}")])
        if role == "subject":
            ok = ok and oc == 4 and "newer listener" in older.stderr() and len(older.stderr().strip().splitlines()) == 1
        oks.append(ok)
        lines.append(f"older {role}: exit {oc}" + (f" {gap:.2f} s after the newer connected" if gap is not None else "")
                     + f", stdout {'empty' if not older.stdout().strip() else one_line(older.stdout())[:120]},"
                     f" stderr {one_line(older.stderr())[:160] or 'empty'}; newer: exit {nc}, {newer.bodies()}")
        older.stop()
        newer.stop()
    check(all(oks), "two live listeners: the newer takes the handle", "; ".join(lines))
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
