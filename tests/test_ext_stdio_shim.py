"""The stdio shim swaps its worker between calls, never during one.

End to end with invented data: the shim runs as a real subprocess and its
workers are a tiny stdlib JSON-RPC server written to a temp dir. No browser.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

FAKE_WORKER = textwrap.dedent(
    """
    import json, sys, time, os
    from pathlib import Path
    tag, tools = sys.argv[1], sys.argv[2].split(",")
    gate = Path(sys.argv[3])
    def out(m):
        sys.stdout.write(json.dumps(m) + "\\n"); sys.stdout.flush()
    for line in sys.stdin:
        m = json.loads(line)
        if "id" not in m or "method" not in m:
            continue
        meth, rid = m["method"], m["id"]
        if meth == "initialize":
            out({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-06-18",
                 "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": tag}}})
        elif meth == "tools/list":
            out({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": t, "inputSchema": {"type": "object"}} for t in tools]}})
        elif meth == "tools/call":
            name = m["params"]["name"]
            if name == "crash":
                os._exit(3)
            if name == "slow":
                while not gate.exists():
                    time.sleep(0.05)
            out({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": tag}]}})
    """
)


class Client:
    def __init__(self, pointer: Path) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "linkedin_mcp_server.stdio_shim", "--pointer", str(pointer), "--grace", "5"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.n = 0

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.q.put(json.loads(line))

    def send(self, method: str, params: dict | None = None, notify: bool = False) -> int | None:
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        rid = None
        if not notify:
            self.n += 1
            rid = msg["id"] = self.n
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()
        return rid

    def recv(self, timeout: float = 20) -> dict:
        return self.q.get(timeout=timeout)

    def call(self, method: str, params: dict | None = None) -> dict:
        rid = self.send(method, params)
        while True:
            msg = self.recv()
            if msg.get("id") == rid:
                return msg

    def tool(self, name: str) -> dict:
        return self.call("tools/call", {"name": name, "arguments": {}})

    def close(self) -> None:
        self.proc.stdin.close()
        self.proc.wait(timeout=30)


@pytest.fixture
def env(tmp_path: Path):
    worker = tmp_path / "fake_worker.py"
    worker.write_text(FAKE_WORKER, encoding="utf-8")
    pointer = tmp_path / "current.json"
    gate = tmp_path / "gate"

    def point(tag: str, tools: str = "echo,slow,crash") -> None:
        pointer.write_text(
            json.dumps({"commit": tag, "exe": "unused", "argv": [sys.executable, str(worker), tag, tools, str(gate)]}),
            encoding="utf-8",
        )

    point("aaaa")
    client = Client(pointer)
    client.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    client.send("notifications/initialized", notify=True)
    yield client, point, gate
    client.close()


def _text(resp: dict) -> str:
    return resp["result"]["content"][0]["text"]


def test_swaps_version_between_calls(env) -> None:
    client, point, _ = env
    names = [t["name"] for t in client.call("tools/list")["result"]["tools"]]
    assert "server_version" in names
    assert _text(client.tool("echo")) == "aaaa"
    point("bbbb")
    info = json.loads(_text(client.tool("server_version")))
    assert info["loaded_commit"] == "bbbb" and not info["drift"] and info["restarts"] == 1
    assert _text(client.tool("echo")) == "bbbb"


def test_no_swap_during_a_call(env) -> None:
    client, point, gate = env
    slow = client.send("tools/call", {"name": "slow", "arguments": {}})
    time.sleep(0.5)
    point("bbbb")
    # A second call while the first is in flight stays on the old worker.
    second = client.send("tools/call", {"name": "echo", "arguments": {}})
    got = {}
    gate.write_text("go")
    while len(got) < 2:
        msg = client.recv()
        got[msg.get("id")] = msg
    assert _text(got[slow]) == "aaaa"
    assert _text(got[second]) == "aaaa"
    # Idle now: the next call runs on the new version.
    assert _text(client.tool("echo")) == "bbbb"


def test_tool_list_change_is_notified(env) -> None:
    client, point, _ = env
    client.call("tools/list")
    point("cccc", "echo,slow,crash,new_tool")
    resp = client.send("tools/call", {"name": "echo", "arguments": {}})
    seen = []
    while True:
        msg = client.recv()
        seen.append(msg)
        if msg.get("id") == resp:
            break
    assert any(m.get("method") == "notifications/tools/list_changed" for m in seen)


def test_worker_crash_is_reported_and_recovers(env) -> None:
    client, _, _ = env
    resp = client.tool("crash")
    assert resp["error"]["code"] == -32603
    assert "Exitcode 3" in resp["error"]["message"]
    info = json.loads(_text(client.tool("server_version")))
    assert "Exitcode 3" in info["last_crash"]
    assert _text(client.tool("echo")) == "aaaa"


def test_initialize_advertises_list_changed(tmp_path: Path, env) -> None:
    client, _, _ = env
    resp = client.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    assert resp["result"]["capabilities"]["tools"]["listChanged"] is True
