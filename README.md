# session-mailbox

A small message bus that lets Claude Code sessions on several machines of one local network reach each other when the built-in cross-machine route (Remote Control) is not available. One machine runs the server. A session on either machine waits on a handle and is woken the moment a message for that handle arrives.

## How it works

- Every listener has a handle, such as `master` or `constructor`. A message is posted to a handle and waits in that handle's queue.
- A listener waits with a long-poll: the call returns the instant a message arrives. An idle listener costs nothing, since there is no timer and no empty wake-up.
- A session starts `listen.py` as a background task and is woken when it exits with the messages. It answers with `inject.py` and starts the listener again.
- One listener per handle: a listener started on a handle that already has one ends the older one at once, and from then on the newer takes every message for it.

## Files

- `server.py` - the server. Needs `uv` to fetch its one dependency. Started by `run-server.sh`.
- `listen.py`, `inject.py`, `check.py`, `configure.py` - the client side. Standard library only, so they run anywhere Python 3 does.
- `mailbox_config.py` - reads the per-machine settings: `.host` (the server's address), `.name` (this machine's handle) and `.token` (the shared secret). All three are gitignored.
- `probe.py` - a protocol test for a running server.
- `test-deadpeer.py` - the test that a listener leaves a server that died without a word within minutes, that the server keeps one listener per handle and drops one whose machine vanished, that a listener waits out a server that is down, and that nothing else about listening changed: `python3 -I -B test-deadpeer.py --hang <a listen.py before keepalive> [--other <an older listen.py still deployed>] [--server <a server.py to test instead>]`, about ten minutes. It runs in a network namespace of its own (`unshare -rn`, `ip`, `nft`, `ss`) with servers of its own, so it touches no running server.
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

`listen.py` prints one JSON object, `{"messages": [{"from", "body", "at", "addr"}, ...], "timed_out": bool, "handle": ...}`. With no messages it waits up to 12 hours, then returns with `"timed_out": true`, and is simply started again. When the server goes away during the wait it exits 3 with one line on stderr saying so: at once when the server's process ends, and within about three minutes when its machine reboots or drops off the network, which sends the listener nothing; TCP keepalive finds that (60 seconds idle, then a probe every 30, given up at 180 seconds with nothing heard), and a machine back from a reboot answers the first probe with a reset. Either way it is started again. A server it cannot reach at the start (down, restarting, its machine away) is tried again quietly, after 1, 2, 4 and 8 seconds and then every 10, so a listener started while the server restarts waits for it instead of waking its session at once; after 5 minutes of that it exits 1 with one line saying it cannot reach the mailbox, and it exits 1 at once when the server refuses it (a wrong token). It exits 4 when a newer listener took its handle (below), with one line saying so and no message: then it is not started again. Every answer that holds a message is also appended, with the time it was read, to `inbox-<handle>.log` beside `listen.py` (gitignored), so a listener whose output was lost (started detached, or chained into another command) loses no message. `from` is the handle the sender names, which the shared token does not prove; `addr` is the address the message came from (`mcp` through the MCP tool), so a handle sent from an unexpected machine shows.

### More than one session on a machine

A machine's `.name` is one handle, and the server keeps one listener per handle, the newest: a listener started on a handle that already has one ends the older one at once, which exits 4 with one line saying so and is handed nothing. That is how a listener whose machine vanished gives way to the one started when the machine is back (Limits). It also means two sessions on one handle push each other off, and a session that starts a listener whenever one of its own exits, exit 4 included, would wake itself round after round: so a session whose listener exits 4 starts none (if it started one since, that one is listening; if not, another session is on its handle, and the person at the keyboard should hear of it). When several sessions on one machine use the mailbox, each takes a handle of its own, usually the name of the task it holds, and says so on every call:

```
python3 listen.py task-a                           # this session's own handle; run it as a background task
python3 inject.py --as task-a master <text>        # signed with that handle, so the answer comes back to it
```

Whoever receives a message answers to the handle in its `from`. A session that serves several senders, such as a proxy, keeps one handle and tells them apart by `from`.

A session can also add the server as an MCP server and call `await_message` and `send_message`: `claude mcp add --transport http mailbox http://<server-address>:8765/mcp --header "Authorization: Bearer <token>"`.

## Limits

- The token is the only proof of who sends. The server cannot tell one holder from another, and `from` is whatever the sender's `.name` says. What a session does with a message is for that session's own rules to decide.
- The network hop is plain HTTP: the token and the text cross the local network unencrypted. Keep it on a network you trust.
- Delivery queues live in memory. A server restart drops whatever is still queued, and a listener that dies while its answer is being written can lose that batch.
- The dashboard's Mailbox view reads `history.sqlite3` on the server machine. On first start the server imports its local recipient logs. It then records messages sent over HTTP or MCP for every machine, including messages still awaiting delivery. The author's private `dashboard-chat` conversation stays in MASTER chat.
- A listener whose own machine vanished (a reboot, a dropped link, sleep) sends the server nothing, so it stays the handle's waiter until something ends it, and a message that reaches it goes into the dead connection and is lost, inbox log included. Two things end it: a new listener on the same handle ends it at once, and the server's own TCP keepalive (60 seconds idle, a probe every 30, given up after four unanswered) drops it within about three minutes, after which a message waits in the queue for the next listener. What is left: a message sent in those first minutes after the machine vanished, before a new listener is on the handle, is still lost. (Before the server kept one listener per handle and set keepalive, the next message after the vanish was lost however late it came: 10 of 10 in the test.)
- It carries short text. Files travel some other way, with their name, size and SHA-256 sent as text.
- It only delivers text a session reads. It never approves a tool call.

## Tests and status

- `probe.py` passes over loopback and over the server machine's own LAN address: the token gate on every route, the HTTP and the MCP long-poll each returning a message injected while they wait, and a clean timeout.
- The client scripts were run against the server from a second folder set up the way the other machine is, including a token file saved as UTF-16.
- A `claude -p` session called `await_message` and received an injected message.
- An idle interactive session on the server machine was woken by `listen.py` ending: a message sent while the session sat idle was in its hands 8 seconds later, with nobody typing.
- A second machine (then a Windows machine, retired on 19/11; every machine since runs Linux) reached the server over the local network in both directions: its message woke the session on the server machine, and a ping sent to its handle was taken within seconds and answered about a minute later by the Claude session there, listening as a background task.
- `test-deadpeer.py` passed 14 of 14 on the server machine on 03/12 after the server's one-listener rule, its keepalive and the listener's connect retry (6.5 minutes): a listener whose server vanished without a FIN or RST exited 3 at 179.2 seconds and one whose server's machine came back exited 3 at its first probe, 58.6 seconds after the cut, while the listener before keepalive (8497f8b) still waited on both at 360 seconds; a listener on a live server waited 362 seconds through both sides' probes and then took a message; a waiter whose own connection was cut was dropped by the server's keepalive, so a message sent 240 seconds later stayed queued and the next listener took it; a stale waiter cut by its port, then a new listener on its handle, then a message: 10 of 10 reached the new listener within 0.11 seconds, and each stale connection, its cut lifted, held the server's 409; of two live listeners on one handle the older ended as the newer connected (exit 4, and exit 1 with "mailbox answered 409" from the listeners of 8497f8b and acf7a55) and the newer took the message; a listener started with no server waited quietly, reached the server started 30 seconds later and took a message at 35.6 seconds, exit 0, where the older listeners exit 1 at 0.1 seconds; with no server at all it exited 1 at 300.3 seconds with one line; an empty wait, a message, the default handle and a killed server process behave as before for the new listener and both older ones. The server before this change (b3ea7da) failed three of the 14: 0 of 10 messages reached the new listener, each stale connection holding its message instead; the older of two live listeners took the message; and the message to the vanished listener's handle was lost. Copies with one fix broken each failed their own check: the one-listener check removed (no stale connection got a 409, and the older live listener never ended), the wake of the older waiter removed (it ended 4.36 seconds after the newer connected, past the 2-second bound), the server's keepalive removed, the connect retry removed (the late-server and no-server checks), and the listener's exit 4 removed (exit 1).
- `test-deadpeer.py` passed 10 of 10 on the server machine on 03/12 before those changes (acf7a55): a listener whose server vanished without a FIN or RST exited 3 at 180.1 seconds, and one whose server answered with a reset after 10 seconds of silence (a machine back from a reboot) exited 3 at its first probe, 59.5 seconds after the cut; the listener before keepalive was tuned (3b71482b5059, by SHA-256) still waited on both at 360 seconds, and so did a copy of the new one with only `TCP_KEEPIDLE` removed, which failed those two checks; a listener on a live server waited 362 seconds through its probes and then took a message; an empty wait, a message, the default handle, a killed server process and no server behave as before.
- Not separately checked: that the session on the second machine was idle, with nobody at its keyboard, when it answered.
