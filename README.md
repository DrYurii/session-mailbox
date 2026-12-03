# session-mailbox

A small message bus that lets Claude Code sessions on several machines of one local network reach each other when the built-in cross-machine route (Remote Control) is not available. One machine runs the server. A session on either machine waits on a handle and is woken the moment a message for that handle arrives.

## How it works

- Every listener has a handle, such as `master` or `constructor`. A message is posted to a handle and waits in that handle's queue.
- A listener waits with a long-poll: the call returns the instant a message arrives. An idle listener costs nothing, since there is no timer and no empty wake-up.
- A session starts `listen.py` as a background task and is woken when it exits with the messages. It answers with `inject.py` and starts the listener again.

## Files

- `server.py` - the server. Needs `uv` to fetch its one dependency. Started by `run-server.sh`.
- `listen.py`, `inject.py`, `check.py`, `configure.py` - the client side. Standard library only, so they run anywhere Python 3 does.
- `mailbox_config.py` - reads the per-machine settings: `.host` (the server's address), `.name` (this machine's handle) and `.token` (the shared secret). All three are gitignored.
- `probe.py` - a protocol test for a running server.
- `test-deadpeer.py` - the test that a listener leaves a server that died without a word within minutes and that nothing else about listening changed: `python3 -I -B test-deadpeer.py --hang <an older listen.py>`, about seven minutes. It runs in a network namespace of its own (`unshare -rn`, `ip`, `nft`) with servers of its own, so it touches no running server.
- `SETUP-OTHER-MACHINE.md` - the steps for the machine that does not run the server.

## Server machine

```
python3 configure.py --name master
./run-server.sh
```

The first run makes the token. The server listens on port 8765 on every interface and lives as long as that command does, so run it in a terminal that stays open or under tmux. If the machine runs a firewall, let the other machine in on that port, for example `sudo ufw allow from <other-machine-ip> to any port 8765 proto tcp`.

Check it with `python3 check.py`, and with `uv run --no-project --with "mcp<2" python probe.py` for the full protocol test.

## Using it from a session

```
python3 listen.py                      # wait on this machine's own handle; run it as a background task
python3 inject.py constructor <text>   # send to a handle
```

`listen.py` prints one JSON object, `{"messages": [{"from", "body", "at"}, ...], "timed_out": bool, "handle": ...}`. With no messages it waits up to 12 hours, then returns with `"timed_out": true`, and is simply started again. When the server goes away during the wait it exits 3 with one line on stderr saying so: at once when the server's process ends, and within about three minutes when its machine reboots or drops off the network, which sends the listener nothing; TCP keepalive finds that (60 seconds idle, then a probe every 30, given up at 180 seconds with nothing heard), and a machine back from a reboot answers the first probe with a reset. It exits 1 when it cannot reach the server at the start. Either way it is started again. Every answer that holds a message is also appended, with the time it was read, to `inbox-<handle>.log` beside `listen.py` (gitignored), so a listener whose output was lost (started detached, or chained into another command) loses no message.

### More than one session on a machine

A machine's `.name` is one handle, and one listener per handle is all that makes sense: two listeners on the same handle would each take whichever messages they reached first. So when several sessions on one machine use the mailbox, each takes a handle of its own, usually the name of the task it holds, and says so on every call:

```
python3 listen.py task-a                           # this session's own handle; run it as a background task
python3 inject.py --as task-a master <text>        # signed with that handle, so the answer comes back to it
```

Whoever receives a message answers to the handle in its `from`. A session that serves several senders, such as a proxy, keeps one handle and tells them apart by `from`.

A session can also add the server as an MCP server and call `await_message` and `send_message`: `claude mcp add --transport http mailbox http://<server-address>:8765/mcp --header "Authorization: Bearer <token>"`.

## Limits

- The token is the only proof of who sends. The server cannot tell one holder from another, and `from` is whatever the sender's `.name` says. What a session does with a message is for that session's own rules to decide.
- The network hop is plain HTTP: the token and the text cross the local network unencrypted. Keep it on a network you trust.
- Messages live in memory. A server restart drops whatever is still queued, and a listener that dies while its answer is being written can lose that batch.
- A listener whose own machine vanished (a reboot, a dropped link) stays a waiter on the server until its wait ends, since the server sets no keepalive of its own, and the server hands a handle's message to its oldest waiter: the next message to that handle goes into the dead connection and is lost, inbox log included. Only that one: the stale waiter is gone once it has answered, and a second message reaches the new listener (a scratch test on 03/12: 10 of 10 first messages lost, 3 of 3 second ones delivered).
- It carries short text. Files travel some other way, with their name, size and SHA-256 sent as text.
- It only delivers text a session reads. It never approves a tool call.

## Tests and status

- `probe.py` passes over loopback and over the server machine's own LAN address: the token gate on every route, the HTTP and the MCP long-poll each returning a message injected while they wait, and a clean timeout.
- The client scripts were run against the server from a second folder set up the way the other machine is, including a token file saved as UTF-16.
- A `claude -p` session called `await_message` and received an injected message.
- An idle interactive session on the server machine was woken by `listen.py` ending: a message sent while the session sat idle was in its hands 8 seconds later, with nobody typing.
- A second machine (then a Windows machine, retired on 19/11; every machine since runs Linux) reached the server over the local network in both directions: its message woke the session on the server machine, and a ping sent to its handle was taken within seconds and answered about a minute later by the Claude session there, listening as a background task.
- `test-deadpeer.py` passed 10 of 10 on the server machine on 03/12: a listener whose server vanished without a FIN or RST exited 3 at 180.1 seconds, and one whose server answered with a reset after 10 seconds of silence (a machine back from a reboot) exited 3 at its first probe, 59.5 seconds after the cut; the listener before keepalive was tuned (3b71482b5059, by SHA-256) still waited on both at 360 seconds, and so did a copy of the new one with only `TCP_KEEPIDLE` removed, which failed those two checks; a listener on a live server waited 362 seconds through its probes and then took a message; an empty wait, a message, the default handle, a killed server process and no server behave as before.
- Not separately checked: that the session on the second machine was idle, with nobody at its keyboard, when it answered.
