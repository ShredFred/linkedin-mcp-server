"""Stable stdio entry point that hot-swaps the real server between tool calls.

An MCP host (Claude Code, Claude Desktop) spawns a stdio server once per
session and keeps it until the user reconnects by hand. A versioned install
(``versions/<commit>`` plus a ``current.json`` pointer) therefore never reaches
a running session: the old process keeps serving the old code.

This module is the thin process the host spawns instead. It holds the stdio
connection and relays newline-delimited JSON-RPC to a worker subprocess, the
real server of whatever version ``current.json`` names. When the pointer
changes, the worker is replaced *between* requests: only when no request is in
flight, so a tool call (and with it every send) runs to its end on the code it
started on. The old worker gets EOF on stdin, which runs the server's own
shutdown path (browser lifespan, profile lease); it is killed only after a
grace period.

Standard library only, on purpose: the shim is copied to a stable place and
started by a base interpreter, so it must not depend on any one version's venv.

The shim adds one tool, ``server_version``, answered by itself: the commit the
worker was started from, the commit ``current.json`` names now, and whether the
two drift. When the worker's tool list changes across a swap, the client gets
``notifications/tools/list_changed``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

SHIM_TOOL = "server_version"
GRACE_SECONDS = 20.0
WORKER_START_TIMEOUT = 120.0

_SHIM_TOOL_DEF = {
    "name": SHIM_TOOL,
    "description": (
        "Report the server version: the commit the running worker was started "
        "from, the commit current.json names now, and whether they drift. A "
        "drifting worker is replaced before the next tool call; no reconnect "
        "is needed."
    ),
    "inputSchema": {"type": "object", "properties": {}},
}


def read_pointer(path: Path) -> dict[str, Any] | None:
    """Read current.json; ``None`` when missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("exe") else None


def worker_command(pointer: dict[str, Any], args: list[str]) -> list[str]:
    """Command for the worker of the version ``pointer`` names.

    ``exe`` is the uv trampoline ``versions/<c>/bin/<pkg>.exe``; the venv
    interpreter sits under ``tool_dir/<pkg>/Scripts``. pythonw is preferred so
    Windows opens no console window. A pointer may name a full ``argv``
    (tests do).
    """
    if pointer.get("argv"):
        return [*map(str, pointer["argv"]), *args]
    tool_dir = Path(str(pointer.get("tool_dir", "")))
    for name in ("pythonw.exe", "python.exe"):
        cand = tool_dir / "mcp-server-linkedin" / "Scripts" / name
        if cand.exists():
            return [str(cand), "-m", "linkedin_mcp_server", *args]
    return [str(pointer["exe"]), *args]


class Worker:
    """One worker process and its stdout reader."""

    def __init__(self, shim: Shim, pointer: dict[str, Any]) -> None:
        self.shim = shim
        self.pointer = pointer
        self.commit = str(pointer.get("commit", ""))
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            worker_command(pointer, shim.worker_args),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=shim.worker_stderr,
            creationflags=flags,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            self.shim.from_worker(self, msg)
        self.proc.wait()
        self.shim.worker_exited(self)

    def send(self, msg: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg, separators=(",", ":")).encode() + b"\n")
        self.proc.stdin.flush()

    def stop(self, grace: float) -> None:
        """EOF on stdin first, so the server's shutdown path runs; kill last."""
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


class Shim:
    def __init__(
        self,
        pointer_path: Path,
        worker_args: list[str],
        out: Any,
        grace: float = GRACE_SECONDS,
        worker_stderr: Any = None,
    ) -> None:
        self.pointer_path = pointer_path
        self.worker_args = worker_args
        self.out = out
        self.grace = grace
        self.worker_stderr = worker_stderr
        self.lock = threading.RLock()
        self.out_lock = threading.Lock()
        self.worker: Worker | None = None
        self.pending: dict[Any, str] = {}  # client request id -> method
        self.init_params: dict[str, Any] | None = None
        self.initialized = False
        self.tool_names: list[str] | None = None
        self.restarts = 0
        self.last_crash: str | None = None
        self._internal: dict[str, threading.Event] = {}
        self._internal_result: dict[str, Any] = {}
        self._seq = 0

    # -- output -------------------------------------------------------------
    def write(self, msg: dict[str, Any]) -> None:
        data = json.dumps(msg, separators=(",", ":")) + "\n"
        with self.out_lock:
            self.out.write(data.encode())
            self.out.flush()

    def error(self, rid: Any, code: int, message: str) -> None:
        self.write({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    # -- worker side --------------------------------------------------------
    def from_worker(self, worker: Worker, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        if "method" not in msg and isinstance(rid, str) and rid.startswith("shim-"):
            ev = self._internal.get(rid)
            if ev:
                self._internal_result[rid] = msg
                ev.set()
            return
        if "method" not in msg:
            with self.lock:
                method = self.pending.pop(rid, None)
            if method == "initialize" and "result" in msg:
                caps = msg["result"].setdefault("capabilities", {})
                tools = caps.setdefault("tools", {})
                tools["listChanged"] = True
            elif method == "tools/list" and "result" in msg:
                tools = msg["result"].setdefault("tools", [])
                self.tool_names = sorted(t.get("name", "") for t in tools)
                if not any(t.get("name") == SHIM_TOOL for t in tools):
                    tools.append(dict(_SHIM_TOOL_DEF))
        if worker is self.worker:
            self.write(msg)

    def worker_exited(self, worker: Worker) -> None:
        with self.lock:
            if worker is not self.worker:
                return
            code = worker.proc.returncode
            self.last_crash = f"Worker {worker.commit[:12]} beendet (Exitcode {code})"
            self.worker = None
            orphans = list(self.pending.items())
            self.pending.clear()
            for ev in self._internal.values():
                ev.set()
        for rid, _method in orphans:
            self.error(
                rid,
                -32603,
                f"{self.last_crash} waehrend des Aufrufs; Ergebnis unbekannt, "
                "vor einer Wiederholung auf LinkedIn pruefen. Der naechste Aufruf "
                "startet den Worker neu.",
            )

    def _internal_request(self, worker: Worker, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self._seq += 1
        rid = f"shim-{self._seq}"
        ev = threading.Event()
        self._internal[rid] = ev
        try:
            worker.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            ev.wait(WORKER_START_TIMEOUT)
            return self._internal_result.pop(rid, None)
        finally:
            self._internal.pop(rid, None)

    def _start_worker(self, pointer: dict[str, Any]) -> Worker:
        worker = Worker(self, pointer)
        self.worker = worker
        if self.init_params is not None:
            # Replay the handshake the client did with the first worker.
            resp = self._internal_request(worker, "initialize", self.init_params)
            if resp is None or "result" not in resp:
                raise RuntimeError(f"Worker {worker.commit[:12]} antwortet nicht auf initialize")
            if self.initialized:
                worker.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                lst = self._internal_request(worker, "tools/list", {})
                names = sorted(t.get("name", "") for t in ((lst or {}).get("result") or {}).get("tools", []))
                if self.tool_names is not None and names != self.tool_names:
                    self.write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                self.tool_names = names
        return worker

    def ensure_worker(self) -> Worker:
        """Called with no request in flight: swap or (re)start as needed."""
        pointer = read_pointer(self.pointer_path)
        w = self.worker
        if w is not None and (pointer is None or str(pointer.get("commit", "")) == w.commit):
            return w
        if pointer is None:
            raise RuntimeError(f"{self.pointer_path} fehlt oder ist unlesbar")
        if w is not None:
            self.worker = None
            w.stop(self.grace)
            self.restarts += 1
        return self._start_worker(pointer)

    # -- client side --------------------------------------------------------
    def version_info(self) -> dict[str, Any]:
        pointer = read_pointer(self.pointer_path) or {}
        loaded = self.worker.commit if self.worker else None
        return {
            "loaded_commit": loaded,
            "current_commit": pointer.get("commit"),
            "drift": bool(loaded and loaded != pointer.get("commit")),
            "worker_pid": self.worker.proc.pid if self.worker else None,
            "restarts": self.restarts,
            "last_crash": self.last_crash,
            "pointer": str(self.pointer_path),
            "note": "Bei Drift tauscht der Shim den Worker vor dem naechsten Aufruf, ohne Reconnect.",
        }

    def from_client(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        rid = msg.get("id")
        if method is None:  # a response to a worker->client request
            if self.worker:
                self.worker.send(msg)
            return
        if method == "notifications/initialized":
            self.initialized = True
        if rid is None:  # notification
            if self.worker:
                self.worker.send(msg)
            return
        if method == "initialize":
            self.init_params = msg.get("params") or {}
        if method == "tools/call" and (msg.get("params") or {}).get("name") == SHIM_TOOL:
            if not self.pending:
                try:
                    self.ensure_worker()
                except Exception:
                    pass
            text = json.dumps(self.version_info(), indent=2)
            self.write({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}]}})
            return
        with self.lock:
            idle = not self.pending
        try:
            worker = self.ensure_worker() if idle or self.worker is None else self.worker
        except Exception as exc:  # noqa: BLE001 -- reported to the client
            self.error(rid, -32603, f"Worker nicht startbar: {exc}")
            return
        with self.lock:
            self.pending[rid] = method
        try:
            worker.send(msg)
        except OSError as exc:
            with self.lock:
                self.pending.pop(rid, None)
            self.error(rid, -32603, f"Worker nicht erreichbar: {exc}")

    def run(self, inp: Any) -> None:
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            self.from_client(msg)
        if self.worker:
            self.worker.stop(self.grace)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pointer", required=True, help="Pfad zu current.json")
    parser.add_argument("--grace", type=float, default=GRACE_SECONDS)
    parser.add_argument("worker_args", nargs=argparse.REMAINDER, help="nach -- an den Worker")
    ns = parser.parse_args(argv)
    args = ns.worker_args[1:] if ns.worker_args[:1] == ["--"] else ns.worker_args
    stderr = sys.stderr if sys.stderr is not None else subprocess.DEVNULL
    shim = Shim(Path(ns.pointer), args, sys.stdout.buffer, grace=ns.grace, worker_stderr=stderr)
    shim.run(sys.stdin.buffer)
    os._exit(0)


if __name__ == "__main__":
    main()
