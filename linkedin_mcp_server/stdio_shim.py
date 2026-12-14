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

The handshake never waits for the worker. Importing the real server takes
9-15 s on a warm machine and more on a cold one (fresh version, virus scan,
several sessions starting at once); the host gives up after 30 s. So the shim
answers ``initialize``, ``ping`` and -- from a tool catalog cached per commit
next to the pointer -- ``tools/list`` itself, and starts the worker in the
background right after ``initialize``. A tool call waits for that start; a
start that fails or times out is answered with an error naming the cause (the
tail of the worker's stderr), never with a hang. Without a catalog for the
current commit the newest catalog of another commit is served and
``notifications/tools/list_changed`` follows once the worker's real list
differs; with no catalog at all ``tools/list`` waits for the worker.
``--write-catalog`` fills the cache at install time.

Every shim has its own worker, so parallel sessions never wait on each other in
the shim; the catalog is written atomically and read tolerantly.

Standard library only, on purpose: the shim is copied to a stable place and
started by a base interpreter, so it must not depend on any one version's venv.

The shim adds one tool, ``server_version``, answered by itself: the commit the
worker was started from, the commit ``current.json`` names now, and whether the
two drift.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

SHIM_TOOL = "server_version"
GRACE_SECONDS = 20.0
WORKER_START_TIMEOUT = 120.0
CATALOG_DIR = "shim-cache"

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
    """Read current.json; ``None`` when missing or unreadable.

    The installer replaces the file while sessions read it; a read that hits
    the swap is retried briefly instead of being reported as missing.
    """
    for attempt in range(5):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            if attempt == 4:
                return None
            time.sleep(0.1)
            continue
        return data if isinstance(data, dict) and data.get("exe") else None
    return None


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


# -- tool catalog cache -----------------------------------------------------
def catalog_path(pointer_path: Path, commit: str) -> Path:
    return pointer_path.parent / CATALOG_DIR / f"catalog-{commit}.json"


def read_catalog(pointer_path: Path, commit: str | None) -> dict[str, Any] | None:
    """Catalog of ``commit``; else the newest one of any commit (marked stale)."""
    cands: list[Path] = []
    if commit:
        cands.append(catalog_path(pointer_path, commit))
    try:
        others = sorted(
            (pointer_path.parent / CATALOG_DIR).glob("catalog-*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        others = []
    cands.extend(p for p in others if p not in cands)
    for p in cands:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("tools"), list):
            data["stale"] = data.get("commit") != commit
            return data
    return None


def write_catalog(
    pointer_path: Path,
    commit: str,
    init_result: dict[str, Any],
    tools: list[dict[str, Any]],
) -> None:
    """Atomic write; a parallel shim writing the same file is harmless."""
    target = catalog_path(pointer_path, commit)
    body = json.dumps(
        {
            "commit": commit,
            "initialize": init_result,
            "tools": [t for t in tools if t.get("name") != SHIM_TOOL],
        },
        separators=(",", ":"),
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(
            f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        tmp.write_text(body, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:  # Windows: a reader holds the target open
                time.sleep(0.05 * (attempt + 1))
        tmp.unlink(missing_ok=True)
    except OSError:
        pass  # a cache that cannot be written only costs the next start time


class Worker:
    """One worker process, its stdout reader and a stderr tail for errors."""

    def __init__(self, shim: Shim, pointer: dict[str, Any]) -> None:
        self.shim = shim
        self.pointer = pointer
        self.commit = str(pointer.get("commit", ""))
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=12)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            worker_command(pointer, shim.worker_args),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        threading.Thread(target=self._read_err, daemon=True).start()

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

    def _read_err(self) -> None:
        assert self.proc.stderr is not None
        sink = self.shim.worker_stderr
        for raw in self.proc.stderr:
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                self.stderr_tail.append(text[:300])
            if sink is not None:
                try:
                    sink.write(raw)
                    sink.flush()
                except (OSError, ValueError):
                    sink = None

    def cause(self) -> str:
        tail = " | ".join(list(self.stderr_tail)[-4:])
        return f" Letzte Worker-Ausgabe: {tail}" if tail else ""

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
        start_timeout: float = WORKER_START_TIMEOUT,
    ) -> None:
        self.pointer_path = pointer_path
        self.worker_args = worker_args
        self.out = out
        self.grace = grace
        self.worker_stderr = worker_stderr
        self.start_timeout = start_timeout
        self.lock = threading.RLock()
        self.out_lock = threading.Lock()
        self.start_lock = threading.Lock()  # one start/swap at a time
        self.worker: Worker | None = None
        self.pending: dict[Any, str] = {}  # client request id -> method
        self.init_params: dict[str, Any] | None = None
        self.tool_names: list[str] | None = None
        self.restarts = 0
        self.last_crash: str | None = None
        self.start_error: str | None = None
        self._internal: dict[str, tuple[Worker, threading.Event]] = {}
        self._internal_result: dict[str, Any] = {}
        self._seq = 0
        self._queue: queue.Queue = queue.Queue()
        self._dispatcher = threading.Thread(target=self._dispatch, daemon=True)
        self._dispatcher.start()

    # -- output -------------------------------------------------------------
    def write(self, msg: dict[str, Any]) -> None:
        data = json.dumps(msg, separators=(",", ":")) + "\n"
        with self.out_lock:
            self.out.write(data.encode())
            self.out.flush()

    def error(self, rid: Any, code: int, message: str) -> None:
        self.write(
            {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}
        )

    # -- worker side --------------------------------------------------------
    def from_worker(self, worker: Worker, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        if "method" not in msg and isinstance(rid, str) and rid.startswith("shim-"):
            entry = self._internal.get(rid)
            if entry:
                self._internal_result[rid] = msg
                entry[1].set()
            return
        if "method" not in msg:
            with self.lock:
                method = self.pending.pop(rid, None)
            if method == "tools/list" and "result" in msg:
                tools = msg["result"].setdefault("tools", [])
                if not any(t.get("name") == SHIM_TOOL for t in tools):
                    tools.append(dict(_SHIM_TOOL_DEF))
        if worker is self.worker:
            self.write(msg)

    def worker_exited(self, worker: Worker) -> None:
        with self.lock:
            self._wake_internal(worker)
            if worker is not self.worker:
                return
            code = worker.proc.returncode
            self.last_crash = f"Worker {worker.commit[:12]} beendet (Exitcode {code}).{worker.cause()}"
            self.worker = None
            orphans = list(self.pending.items())
            self.pending.clear()
        for rid, _method in orphans:
            self.error(
                rid,
                -32603,
                f"{self.last_crash} Abbruch waehrend des Aufrufs; Ergebnis unbekannt, "
                "vor einer Wiederholung auf LinkedIn pruefen. Der naechste Aufruf "
                "startet den Worker neu.",
            )

    def _wake_internal(self, worker: Worker) -> None:
        for owner, ev in list(self._internal.values()):
            if owner is worker:
                ev.set()

    def _internal_request(
        self, worker: Worker, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        with self.lock:
            self._seq += 1
            rid = f"shim-{self._seq}"
        ev = threading.Event()
        self._internal[rid] = (worker, ev)
        try:
            try:
                worker.send(
                    {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
                )
            except OSError:
                return None
            ev.wait(self.start_timeout)
            return self._internal_result.pop(rid, None)
        finally:
            self._internal.pop(rid, None)

    def _start_worker(self, pointer: dict[str, Any]) -> Worker:
        """Start and handshake a worker; the shim is its client.

        Raises with the cause (stderr tail) when the worker exits or does not
        answer in time; the half-started process is stopped.
        """
        t0 = time.monotonic()
        try:
            worker = Worker(self, pointer)
        except OSError as exc:
            raise RuntimeError(
                f"Worker {str(pointer.get('commit', ''))[:12]} nicht startbar: {exc}"
            ) from exc
        self.worker = worker
        params = self.init_params or {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "linkedin-mcp-shim", "version": "1"},
        }
        resp = self._internal_request(worker, "initialize", params)
        lst = None
        if resp is not None and "result" in resp:
            worker.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            lst = self._internal_request(worker, "tools/list", {})
        if resp is None or lst is None or "result" not in lst:
            self.worker = None
            alive = worker.proc.poll() is None
            worker.stop(0.5)
            why = (
                f"antwortet nach {time.monotonic() - t0:.0f} s nicht"
                if alive
                else f"endet beim Start (Exitcode {worker.proc.returncode})"
            )
            raise RuntimeError(f"Worker {worker.commit[:12]} {why}.{worker.cause()}")
        tools = lst["result"].get("tools", [])
        write_catalog(self.pointer_path, worker.commit, resp["result"], tools)
        names = sorted(t.get("name", "") for t in tools if t.get("name") != SHIM_TOOL)
        if self.tool_names is not None and names != self.tool_names:
            self.write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        self.tool_names = names
        return worker

    def ensure_worker(self) -> Worker:
        """Called with no request in flight: swap or (re)start as needed."""
        with self.start_lock:
            pointer = read_pointer(self.pointer_path)
            w = self.worker
            if w is not None and (
                pointer is None or str(pointer.get("commit", "")) == w.commit
            ):
                return w
            if pointer is None:
                raise RuntimeError(f"{self.pointer_path} fehlt oder ist unlesbar")
            if w is not None:
                self.worker = None
                w.stop(self.grace)
                self.restarts += 1
            try:
                worker = self._start_worker(pointer)
            except Exception as exc:
                self.start_error = str(exc)
                raise
            self.start_error = None
            return worker

    def _background_start(self) -> None:
        try:
            self.ensure_worker()
        except Exception:  # noqa: BLE001 -- kept in start_error, reported on the next call
            pass

    # -- client side --------------------------------------------------------
    def version_info(self) -> dict[str, Any]:
        pointer = read_pointer(self.pointer_path) or {}
        w = self.worker
        loaded = w.commit if w else None
        return {
            "loaded_commit": loaded,
            "current_commit": pointer.get("commit"),
            "drift": bool(loaded and loaded != pointer.get("commit")),
            "worker_pid": w.proc.pid if w else None,
            "restarts": self.restarts,
            "last_crash": self.last_crash,
            "start_error": self.start_error,
            "pointer": str(self.pointer_path),
            "note": "Bei Drift tauscht der Shim den Worker vor dem naechsten Aufruf, ohne Reconnect.",
        }

    def _answer_initialize(self, rid: Any, params: dict[str, Any]) -> None:
        pointer = read_pointer(self.pointer_path) or {}
        commit = str(pointer.get("commit", "")) or None
        cat = read_catalog(self.pointer_path, commit)
        result: dict[str, Any] = dict((cat or {}).get("initialize") or {})
        result.setdefault(
            "serverInfo", {"name": "linkedin", "version": (commit or "unbekannt")[:12]}
        )
        result["protocolVersion"] = (
            params.get("protocolVersion")
            or result.get("protocolVersion")
            or "2025-06-18"
        )
        caps = result.setdefault("capabilities", {})
        caps.setdefault("tools", {})["listChanged"] = True
        self.write({"jsonrpc": "2.0", "id": rid, "result": result})

    def _answer_tools_list(self, rid: Any) -> bool:
        """Answer from the catalog; ``False`` when there is none."""
        if self.worker is not None and self.tool_names is not None:
            return False  # a live worker answers itself
        pointer = read_pointer(self.pointer_path) or {}
        cat = read_catalog(self.pointer_path, str(pointer.get("commit", "")) or None)
        if cat is None:
            return False
        tools = [dict(t) for t in cat["tools"]]
        if self.tool_names is None:
            self.tool_names = sorted(t.get("name", "") for t in tools)
        tools.append(dict(_SHIM_TOOL_DEF))
        self.write({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}})
        return True

    def from_client(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        rid = msg.get("id")
        if method is None:  # a response to a worker->client request
            w = self.worker
            if w:
                try:
                    w.send(msg)
                except OSError:
                    pass
            return
        if method in ("notifications/initialized", "initialized"):
            return  # the shim did the worker handshake itself
        if rid is None:  # other notifications keep their order with requests
            self._queue.put(msg)
            return
        if method == "initialize":
            self.init_params = msg.get("params") or {}
            self._answer_initialize(rid, self.init_params)
            threading.Thread(target=self._background_start, daemon=True).start()
            return
        if method == "ping":
            self.write({"jsonrpc": "2.0", "id": rid, "result": {}})
            return
        if method == "tools/list" and self._answer_tools_list(rid):
            return
        if (
            method == "tools/call"
            and (msg.get("params") or {}).get("name") == SHIM_TOOL
            and self.worker is None
        ):
            self._answer_version(rid)  # nothing to swap: answer at once, even mid-start
            return
        self._queue.put(msg)

    def _answer_version(self, rid: Any) -> None:
        text = json.dumps(self.version_info(), indent=2)
        self.write(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": text}]},
            }
        )

    def _dispatch(self) -> None:
        """Worker-bound traffic in arrival order; may block on a worker start."""
        while True:
            msg = self._queue.get()
            if msg is None:
                return
            rid = msg.get("id")
            if rid is None:
                w = self.worker
                if w:
                    try:
                        w.send(msg)
                    except OSError:
                        pass
                continue
            with self.lock:
                idle = not self.pending
            if (
                msg.get("method") == "tools/call"
                and (msg.get("params") or {}).get("name") == SHIM_TOOL
            ):
                if (
                    idle
                ):  # a drifting worker is swapped now, so the answer shows the new one
                    try:
                        self.ensure_worker()
                    except Exception:  # noqa: BLE001 -- visible as start_error
                        pass
                self._answer_version(rid)
                continue
            try:
                worker = (
                    self.ensure_worker() if idle or self.worker is None else self.worker
                )
            except Exception as exc:  # noqa: BLE001 -- reported to the client
                self.error(rid, -32603, f"LinkedIn-Server nicht startbar: {exc}")
                continue
            with self.lock:
                self.pending[rid] = msg["method"]
            try:
                worker.send(msg)
            except OSError as exc:
                with self.lock:
                    self.pending.pop(rid, None)
                self.error(
                    rid, -32603, f"Worker nicht erreichbar: {exc}.{worker.cause()}"
                )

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
        self._queue.put(None)
        self._dispatcher.join(timeout=5)
        if not self.start_lock.acquire(timeout=0.5):
            # A start is still running: EOF lets that worker shut down by itself;
            # the session ending must not wait for it.
            w = self.worker
            if w is not None and w.proc.stdin:
                try:
                    w.proc.stdin.close()
                except OSError:
                    pass
            return
        try:
            if self.worker:
                self.worker.stop(self.grace)
        finally:
            self.start_lock.release()


def write_catalog_once(pointer_path: Path, worker_args: list[str]) -> int:
    """Install-time: start the current worker once and cache its tool catalog."""

    class _Null:
        def write(self, _b: bytes) -> None: ...
        def flush(self) -> None: ...

    shim = Shim(pointer_path, worker_args, _Null(), grace=10)
    try:
        shim.ensure_worker()
    except Exception as exc:  # noqa: BLE001
        print(f"Katalog nicht geschrieben: {exc}", file=sys.stderr)
        return 1
    finally:
        if shim.worker:
            shim.worker.stop(10)
    print("Katalog geschrieben", flush=True)
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pointer", required=True, help="Pfad zu current.json")
    parser.add_argument("--grace", type=float, default=GRACE_SECONDS)
    parser.add_argument("--start-timeout", type=float, default=WORKER_START_TIMEOUT)
    parser.add_argument(
        "--write-catalog",
        action="store_true",
        help="Werkzeugkatalog der aktuellen Version cachen und beenden",
    )
    parser.add_argument(
        "worker_args", nargs=argparse.REMAINDER, help="nach -- an den Worker"
    )
    ns = parser.parse_args(argv)
    args = ns.worker_args[1:] if ns.worker_args[:1] == ["--"] else ns.worker_args
    if ns.write_catalog:
        sys.stdout.flush()
        os._exit(write_catalog_once(Path(ns.pointer), args))
    stderr = sys.stderr.buffer if sys.stderr is not None else None
    shim = Shim(
        Path(ns.pointer),
        args,
        sys.stdout.buffer,
        grace=ns.grace,
        worker_stderr=stderr,
        start_timeout=ns.start_timeout,
    )
    shim.run(sys.stdin.buffer)
    os._exit(0)


if __name__ == "__main__":
    main()
