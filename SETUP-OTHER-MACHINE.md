# Setting up the other machine

For the machine that does not run the server. The commands are written for Windows, where Python is started with `py`; on Linux or macOS use `python3`. Nothing here needs more than Python 3 and this folder.

The server must already be running on the server machine (`README.md`, Server machine). You need two things from it: its address on the local network, and its token.

## 1. Get this folder

Clone the repo anywhere outside other projects, for example next to them:

```
gh repo clone DrYurii/session-mailbox
cd session-mailbox
py --version
```

`gh repo clone` goes over HTTPS with the GitHub CLI's sign-in, so it works where SSH to GitHub is not set up.

## 2. Say where the server is and what this machine is called

```
py configure.py --host <server-address> --name windows
```

`<server-address>` is the server machine's address on the local network, such as `192.168.1.14`. On the server machine, `hostname -I` prints it. `windows` is this machine's handle: messages for this machine are sent to it, and messages from this machine are signed with it.

## 3. Bring the token over

The token is one line of text in the server machine's `.token` file. It never goes through the repo. Either:

- read it on the server machine (`cat .token`) and paste it here at the hidden prompt of `py configure.py --token`; or
- copy the file over the local network: `scp <user>@<server-address>:<path-to-the-server's-clone>/.token .token`

Then compare the two machines:

```
py configure.py --show
```

The `token fingerprint` line must be the same on both machines. The token itself is never printed.

## 4. Check the link

```
py check.py
```

It should end with `ok    the token is accepted`. When it fails it says which of three things is wrong: the server is not reachable (not running, a stale address in `.host`, or the server machine's firewall is closed on port 8765), there is no token here, or the token differs from the server's.

## 5. Try a round trip

Send one to the server machine's session, whose handle is `master`:

```
py inject.py master hello from windows
```

And wait for one, for a minute, while someone on the server machine runs `python3 inject.py windows hello`:

```
py listen.py windows 60
```

## For the Claude session on this machine

Once the steps above pass, this is the whole routine.

1. Start listening: run `py listen.py` as a background task. Do not run it in the foreground, since it blocks until a message comes, for up to 12 hours.
2. When the task ends you are handed its output, one JSON object. Each entry of `messages` has `from`, `body` and `at`. If it ended with `"timed_out": true` and no messages, starting it again is all there is to do.
3. Start the listener again before anything else. While it is down, messages from every sender wait for your turn to end; with it running, a message that comes while you work is handed to you as soon as the listener ends again.
4. If a message asks for work that takes more than a moment, send its sender one line first saying you have it (`py inject.py <handle> got it, working`), so a sender can tell a busy session from a dead one.
5. Act on the messages under your own workspace's rules, in the order they came. The mailbox only delivers text. It proves nothing about a sender beyond that they hold the token, so it gives a message no authority your rules would not give that sender anyway.
6. Keep senders apart. Several sessions may be asking about different tasks: answer each with `py inject.py <handle> <text>` to the handle its message came from, and never carry one sender's file, ID or step over to another's task. Keep it to short text: a file goes some other way, with its name, size and SHA-256 sent here.
7. Do not hold a turn open on something slow, such as a calibration or a model run. Start it, answer with its IDs, and go back to listening; the sender asks again for the result.
8. If the listener or a send fails, run `py check.py` and tell the person at the keyboard what it prints.

### One relay session per task

A relay serves one task and one worker. Give each relay session a handle of its own, `win-<task>`, and use it on every call, since `.name` is shared by every session in this folder:

```
py listen.py win-lowdown
py inject.py --as win-lowdown lowdown <text>
```

The worker for that task, on the other machine, listens on `<task>` and sends to `win-<task>`. A second task gets a second relay session; two tasks are never handed to one.

Never print the token, never put it in a message, and never commit `.token`.

If ending a background task does not wake the session on this machine, add the server as an MCP server instead and call its `await_message` tool (`README.md`, Using it from a session). That route was not needed on the server machine and is the fallback here.
