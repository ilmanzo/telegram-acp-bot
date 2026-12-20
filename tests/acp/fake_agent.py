"""Minimal ACP agent speaking raw JSON lines, for tests that need a real subprocess.

Usage: `fake_agent.py MODE [CHILD_PIDFILE]` with MODE one of `ok`, `oversize`, `load-error`,
`crash`, `with-child`, `hang` (never answers a prompt and ignores `session/cancel`, optionally starting a
SIGTERM-ignoring child like `with-child`) and `cancel-aware` (answers a prompt with `cancelled` once it gets
`session/cancel`).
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
CHILD_PIDFILE_ARG = 2


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def main() -> None:
    mode = sys.argv[1]
    if mode == "crash":
        sys.exit(3)
    if mode in {"with-child", "hang"} and len(sys.argv) > CHILD_PIDFILE_ARG:
        subprocess.Popen([sys.executable, "-c", CHILD, sys.argv[CHILD_PIDFILE_ARG]], stdout=subprocess.DEVNULL)
    prompt_ids: list = []
    for raw in sys.stdin:
        handle(mode, json.loads(raw), prompt_ids)


def handle(mode: str, request: dict, prompt_ids: list) -> None:
    method, request_id = request.get("method"), request.get("id")
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
        send({"jsonrpc": "2.0", "id": request_id, "result": result})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"sessionId": "fake-session"}})
    elif method == "session/load" and mode == "load-error":
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32002, "message": "unknown session"}})
    elif method == "session/prompt":
        handle_prompt(mode, request_id, prompt_ids)
    elif method == "session/cancel" and mode == "cancel-aware":
        send({"jsonrpc": "2.0", "id": prompt_ids.pop(), "result": {"stopReason": "cancelled"}})


def handle_prompt(mode: str, request_id: int | None, prompt_ids: list) -> None:
    if mode == "hang":
        return
    if mode == "cancel-aware":
        prompt_ids.append(request_id)
        return
    if mode == "oversize":
        update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "x" * OVERSIZE_BYTES}}
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "fake-session", "update": update}})
    send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    main()
    time.sleep(0)
    os._exit(0)
