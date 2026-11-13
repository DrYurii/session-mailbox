#!/bin/sh
# Start the mailbox server for the local network. Makes the token on the first run.
# The server lives as long as this command does: run it in a terminal that stays open, or under tmux.
set -eu
cd "$(dirname "$0")"
if [ ! -s .token ]; then
    python3 configure.py --new-token
    echo "A new token was made. The other machine needs the same one: python3 configure.py --show"
fi
exec env MAILBOX_HOST="${MAILBOX_HOST:-0.0.0.0}" uv run --no-project --with "mcp<2" python server.py
