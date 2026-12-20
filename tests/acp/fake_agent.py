"""Minimal ACP agent speaking raw JSON lines, for tests that need a real subprocess.

Usage: `fake_agent.py MODE [CHILD_PIDFILE]` with MODE one of `ok`, `oversize`, `load-error`,
`crash`, `with-child`.
"""

import json
import os
import signal
import subprocess
import sys
import time

CHILD = (
    "import os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
    "time.sleep(120)\n"
)
OVERSIZE_BYTES = 256 * 1024


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def main() -> None:
    mode = sys.argv[1]
    if mode == "crash":
        sys.exit(3)
    if mode == "with-child":
        subprocess.Popen([sys.executable, "-c", CHILD, sys.argv[2]], stdout=subprocess.DEVNULL)
    for raw in sys.stdin:
        request = json.loads(raw)
        method, request_id = request.get("method"), request.get("id")
        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}},
                }
            )
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"sessionId": "fake-session"}})
        elif method == "session/load" and mode == "load-error":
            send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32002, "message": "unknown session"}})
        elif method == "session/prompt" and mode == "oversize":
            update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "x" * OVERSIZE_BYTES}}
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {"sessionId": "fake-session", "update": update},
                }
            )
            send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})
        elif method == "session/prompt":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    main()
    time.sleep(0)
    os._exit(0)
