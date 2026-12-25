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

SHIM_FILE = (
    Path(__file__).resolve().parents[1] / "linkedin_mcp_server" / "stdio_shim.py"
)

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
            # Run as a plain file, as installed (shim/linkedin_mcp_shim.py): `-m`
            # would import the whole package first and measure that instead.
            [sys.executable, str(SHIM_FILE), "--pointer", str(pointer), "--grace", "5"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.n = 0

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.q.put(json.loads(line))

    def send(
        self, method: str, params: dict | None = None, notify: bool = False
    ) -> int | None:
        msg: dict[str, object] = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params or {},
        }
        rid = None
        if not notify:
            self.n += 1
            rid = msg["id"] = self.n
        assert self.proc.stdin is not None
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
        assert self.proc.stdin is not None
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
            json.dumps(
                {
                    "commit": tag,
                    "exe": "unused",
                    "argv": [sys.executable, str(worker), tag, tools, str(gate)],
                }
            ),
            encoding="utf-8",
        )

    point("aaaa")
    client = Client(pointer)
    client.call(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    )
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
    assert (
        info["loaded_commit"] == "bbbb" and not info["drift"] and info["restarts"] == 1
    )
    assert _text(client.tool("echo")) == "bbbb"


def test_no_swap_during_a_call(env) -> None:
    client, point, gate = env
    assert (
        _text(client.tool("echo")) == "aaaa"
    )  # worker is up (it starts in the background)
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
    resp = client.call(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    )
    assert resp["result"]["capabilities"]["tools"]["listChanged"] is True


# -- handshake without waiting for the worker (11.12.2026) ------------------
SLOW_WORKER = textwrap.dedent(
    """
    import sys, time, runpy
    delay, mode = float(sys.argv[4]), sys.argv[5]
    time.sleep(delay)
    if mode == "fail":
        sys.stderr.write("Browserprofil belegt: Sperre gehalten von PID 4242\\n"); sys.stderr.flush()
        sys.exit(7)
    sys.argv = sys.argv[:4]
    runpy.run_path(sys.argv[0].replace("slow_worker.py", "fake_worker.py"), run_name="__main__")
    """
)

INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "t", "version": "0"},
}


@pytest.fixture
def slow(tmp_path: Path):
    (tmp_path / "fake_worker.py").write_text(FAKE_WORKER, encoding="utf-8")
    worker = tmp_path / "slow_worker.py"
    worker.write_text(SLOW_WORKER, encoding="utf-8")
    pointer = tmp_path / "current.json"

    def point(
        tag: str, delay: float = 4.0, mode: str = "ok", tools: str = "echo,slow,crash"
    ) -> Path:
        pointer.write_text(
            json.dumps(
                {
                    "commit": tag,
                    "exe": "unused",
                    "argv": [
                        sys.executable,
                        str(worker),
                        tag,
                        tools,
                        str(tmp_path / "gate"),
                        str(delay),
                        mode,
                    ],
                }
            ),
            encoding="utf-8",
        )
        return pointer

    return point


def _handshake(client: Client) -> float:
    t0 = time.monotonic()
    resp = client.call("initialize", INIT)
    client.send("notifications/initialized", notify=True)
    assert resp["result"]["capabilities"]["tools"]["listChanged"] is True
    return time.monotonic() - t0


def test_cold_start_handshake_is_immediate(slow) -> None:
    pointer = slow("aaaa", delay=4.0)
    client = Client(pointer)
    try:
        assert _handshake(client) < 2.0
        # No catalog yet: tools/list waits for the worker, then the catalog exists.
        names = [t["name"] for t in client.call("tools/list")["result"]["tools"]]
        assert "echo" in names and "server_version" in names
        assert (pointer.parent / "shim-cache" / "catalog-aaaa.json").exists()
    finally:
        client.close()


def test_cached_catalog_answers_tools_list_immediately(slow) -> None:
    pointer = slow("aaaa", delay=0.0)
    first = Client(pointer)
    _handshake(first)
    first.call("tools/list")
    first.close()
    slow("aaaa", delay=5.0)
    client = Client(pointer)
    try:
        t0 = time.monotonic()
        _handshake(client)
        names = [t["name"] for t in client.call("tools/list")["result"]["tools"]]
        assert time.monotonic() - t0 < 2.0
        assert names.count("server_version") == 1 and "echo" in names
        # The first real call waits for the background start, then runs.
        assert _text(client.tool("echo")) == "aaaa"
    finally:
        client.close()


def test_parallel_shims_do_not_block_each_other(slow) -> None:
    pointer = slow("aaaa", delay=4.0)
    clients = [Client(pointer), Client(pointer)]
    times: list[float] = []
    try:
        threads = [
            threading.Thread(target=lambda c=c: times.append(_handshake(c)))
            for c in clients
        ]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(times) == 2 and max(times) < 2.0
        assert all(_text(c.tool("echo")) == "aaaa" for c in clients)
    finally:
        for c in clients:
            c.close()


def test_failed_worker_start_is_a_clean_error_with_cause(slow) -> None:
    pointer = slow("aaaa", delay=0.2, mode="fail")
    client = Client(pointer)
    try:
        assert _handshake(client) < 2.0
        t0 = time.monotonic()
        resp = client.tool("echo")
        assert time.monotonic() - t0 < 10
        msg = resp["error"]["message"]
        assert "Exitcode 7" in msg and "Browserprofil belegt" in msg
        info = json.loads(_text(client.tool("server_version")))
        assert "Browserprofil belegt" in (info["start_error"] or "")
    finally:
        client.close()


def test_stale_catalog_is_served_then_list_changed(slow) -> None:
    pointer = slow("aaaa", delay=0.0)
    first = Client(pointer)
    _handshake(first)
    first.call("tools/list")
    first.close()
    slow("bbbb", delay=1.0, tools="echo,slow,crash,new_tool")
    client = Client(pointer)
    try:
        _handshake(client)
        names = [t["name"] for t in client.call("tools/list")["result"]["tools"]]
        assert "new_tool" not in names  # stale catalog of aaaa, served at once
        seen = []
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            msg = client.recv()
            seen.append(msg)
            if msg.get("method") == "notifications/tools/list_changed":
                break
        assert any(m.get("method") == "notifications/tools/list_changed" for m in seen)
        names = [t["name"] for t in client.call("tools/list")["result"]["tools"]]
        assert "new_tool" in names
    finally:
        client.close()
