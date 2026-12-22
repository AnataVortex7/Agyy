#!/usr/bin/env python3
"""
Universal Zero-Dependency Remote Hub Agent (Public-Repo Safe, Zero-ENV, Unrestricted Access)
===========================================================================================
Drop this single file (`hub_agent.py`) into ANY public/private project (Docker, Koyeb,
HF Spaces, Render, Codespaces, VPS, or local PC). Uses ONLY Python 3 standard library.

Zero-ENV & Public-Repo Safe:
- Zero secrets and zero ENV variables required — just add this file and run it.
- Connects over HTTPS to your Main Hub and stays in "pending" state until you
  approve it from your Hub dashboard (optional HUB_TOKEN ENV still supported).
- Once approved, full unrestricted filesystem & command access is enabled
  (relative, absolute, parent, and home paths are all allowed).
- Never crashes your main app: auto-retries with backoff if Hub is offline.

Usage:
  1) Standalone / Background:
       python3 hub_agent.py
       python3 hub_agent.py &
  2) Supervisor mode (1-second soft-restart of main app without redeploy):
       python3 hub_agent.py --exec "node index.js"
  3) Inside an existing Python app (1-line import, multi-worker safe):
       import hub_agent; hub_agent.start_in_background()

Main Hub Routes on https://dangerous-pet-mpsc-7c9b4b98.koyeb.app :
  1) POST /api/agent/register
       Req JSON : {agent_id, project_name, hostname, cwd, os, python, pid, supervisor_mode, token?}
       Res JSON : {"status": "approved"|"pending", "session_token": "...", "sync_files": [{"path": "...", "content": "..."}]}
  2) GET  /api/agent/poll?agent_id=<id>   (Header: Authorization: Bearer <session_token>)
       Res JSON : {"tasks": [{"id": "t1", "action": "...", ...}]}  (or 204 / {"tasks": []})
  3) POST /api/agent/result               (Header: Authorization: Bearer <session_token>)
       Req JSON : {agent_id, task_id, ok, stdout, stderr, returncode, data, elapsed_ms}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import fcntl  # POSIX file locking for multi-worker deduplication
except ImportError:
    fcntl = None  # type: ignore[assignment]

# ==============================================================================
# DEFAULT CONFIGURATION (Public-Repo Safe — Zero Secrets, Zero ENV Required)
# ==============================================================================
DEFAULT_HUB_URL = "https://dangerous-pet-mpsc-7c9b4b98.koyeb.app"
START_TIME = time.time()

_IS_POSIX = os.name == "posix"
_BG_LOCK_FH: Optional[Any] = None  # Keeps process-level singleton lock alive


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _get_project_root() -> Path:
    raw = os.environ.get("HUB_PROJECT_ROOT", "").strip()
    return Path(raw or os.getcwd()).resolve()


def _get_project_name(project_root: Path) -> str:
    return os.environ.get("PROJECT_NAME", "").strip() or project_root.name or "project"


def _is_silent() -> bool:
    return os.environ.get("HUB_AGENT_SILENT", "0").strip() == "1"


def _log(msg: str) -> None:
    if not _is_silent():
        ts = time.strftime("%H:%M:%S")
        sys.stderr.write(f"[hub_agent {ts}] {msg}\n")
        sys.stderr.flush()


def _sanitize_name(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return safe or "task"


def _get_or_create_agent_id(project_root: Path, project_name: str) -> str:
    """Returns a stable per-container/project agent_id without touching git files."""
    env_id = os.environ.get("HUB_AGENT_ID", "").strip()
    if env_id:
        return env_id

    root_hash = hashlib.sha256(str(project_root).encode("utf-8")).hexdigest()[:10]
    id_file = Path(tempfile.gettempdir()) / f".hub_agent_id_{root_hash}"
    try:
        if id_file.exists():
            saved = id_file.read_text(encoding="utf-8").strip()
            if saved:
                return saved
        new_id = f"{project_name}-{socket.gethostname()[:12]}-{uuid.uuid4().hex[:6]}"
        id_file.write_text(new_id, encoding="utf-8")
        return new_id
    except Exception:
        return f"{project_name}-{uuid.uuid4().hex[:8]}"


def _acquire_singleton_lock(project_root: Path) -> bool:
    """Prevents duplicate background agents in multi-worker servers (Gunicorn/Uvicorn)."""
    global _BG_LOCK_FH
    if fcntl is None:
        return True
    if _BG_LOCK_FH is not None:
        return False
    root_hash = hashlib.sha256(str(project_root).encode("utf-8")).hexdigest()[:10]
    lock_path = Path(tempfile.gettempdir()) / f".hub_agent_lock_{root_hash}.lock"
    try:
        fh = open(lock_path, "w", encoding="utf-8")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        _BG_LOCK_FH = fh
        return True
    except OSError:
        return False


def _spawn_shell(
    cmd: str,
    cwd: str,
    stdout: Any = None,
    stderr: Any = None,
    text: bool = False,
) -> subprocess.Popen:
    """Spawns a shell command in its own process group so child processes can be cleanly stopped."""
    kwargs: Dict[str, Any] = {
        "shell": True,
        "cwd": cwd,
        "stdout": stdout,
        "stderr": stderr,
        "text": text,
    }
    if _IS_POSIX:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def _terminate_proc(proc: Optional[subprocess.Popen], timeout: float = 8.0) -> None:
    """Terminates a process and its entire child process group cleanly (avoids orphan ports)."""
    if proc is None or proc.poll() is not None:
        return

    if _IS_POSIX:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
    else:
        try:
            proc.terminate()
        except Exception:
            pass

    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass

    if _IS_POSIX:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        try:
            proc.kill()
        except Exception:
            pass

    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def resolve_path(path_str: str, project_root: Optional[Path] = None) -> Path:
    """Resolves any relative, absolute, parent, or ~ path without restrictions."""
    if not path_str or "\x00" in path_str:
        raise ValueError("Invalid file path")
    root = project_root if project_root is not None else _get_project_root()
    p = Path(os.path.expanduser(path_str))
    if not p.is_absolute():
        p = root / p
    return p.resolve()


def _display_path(p: Path, project_root: Path) -> str:
    try:
        return str(p.relative_to(project_root))
    except ValueError:
        return str(p)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n... [truncated {len(text) - limit} chars] ...\n" + text[-half:]


class ManagedAppSupervisor:
    """Optional supervisor for --exec mode so main app can soft-restart cleanly in 1-2s."""

    def __init__(self, exec_cmd: Optional[str], project_root: Optional[Path] = None) -> None:
        self.exec_cmd = exec_cmd
        self.project_root = project_root or _get_project_root()
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._stop = False

    def start(self) -> None:
        if not self.exec_cmd:
            return
        self._spawn()

    def _spawn(self) -> None:
        with self._lock:
            if self._stop or not self.exec_cmd:
                return
            _log(f"Starting main app: {self.exec_cmd}")
            self.proc = _spawn_shell(self.exec_cmd, cwd=str(self.project_root))

    def restart(self) -> Dict[str, Any]:
        if not self.exec_cmd:
            return {"ok": False, "error": "Agent not started in --exec supervisor mode."}
        with self._lock:
            old_pid = self.proc.pid if self.proc else None
            _terminate_proc(self.proc, timeout=8.0)
            self.proc = _spawn_shell(self.exec_cmd, cwd=str(self.project_root))
            return {"ok": True, "old_pid": old_pid, "new_pid": self.proc.pid}

    def stop(self) -> None:
        self._stop = True
        with self._lock:
            _terminate_proc(self.proc, timeout=5.0)

    def wait_forever(self) -> int:
        if not self.exec_cmd:
            while not self._stop:
                time.sleep(1)
            return 0
        while not self._stop:
            proc = self.proc
            if proc is None:
                time.sleep(0.5)
                continue
            code = proc.poll()
            if code is not None:
                time.sleep(0.5)
                if self.proc is proc and not self._stop:
                    return code
            time.sleep(0.5)
        return 0


class HubAgent:
    def __init__(
        self,
        hub_url: Optional[str] = None,
        supervisor: Optional[ManagedAppSupervisor] = None,
    ) -> None:
        resolved_url = (hub_url or os.environ.get("HUB_URL", "") or DEFAULT_HUB_URL).strip().rstrip("/")
        allow_http = os.environ.get("HUB_ALLOW_HTTP", "0").strip() == "1"
        if not allow_http and not resolved_url.startswith("https://"):
            raise ValueError("HUB_URL must use https:// (set HUB_ALLOW_HTTP=1 only for local dev).")

        self.hub_url = resolved_url
        self.hub_token = os.environ.get("HUB_TOKEN", "").strip()
        self.project_root = _get_project_root()
        self.project_name = _get_project_name(self.project_root)
        self.poll_interval = _env_float("HUB_POLL_INTERVAL", 5.0)
        self.poll_timeout = _env_float("HUB_POLL_TIMEOUT", 30.0)
        self.cmd_timeout = _env_int("HUB_CMD_TIMEOUT", 60)
        self.max_output_chars = _env_int("HUB_MAX_OUTPUT", 64000)

        self.agent_id = _get_or_create_agent_id(self.project_root, self.project_name)
        self.session_token: Optional[str] = None
        self.supervisor = supervisor
        self.stop_event = threading.Event()
        self.bg_procs: Dict[str, subprocess.Popen] = {}
        self._bg_lock = threading.Lock()
        self._ssl_ctx = ssl.create_default_context()

    # ------------------------------------------------------------------
    # HTTP Helper (Zero-Dependency stdlib)
    # ------------------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        url = f"{self.hub_url}{path}"
        headers = {
            "User-Agent": "UniversalHubAgent/1.1",
            "Accept": "application/json",
            "X-Agent-ID": self.agent_id,
        }
        if self.session_token:
            headers["Authorization"] = f"Bearer {self.session_token}"

        data_bytes = None
        if payload is not None:
            data_bytes = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        ctx = self._ssl_ctx if url.startswith("https://") else None
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            return json.loads(raw)

    # ------------------------------------------------------------------
    # Registration & Startup Auto-Sync
    # ------------------------------------------------------------------
    def register(self) -> bool:
        payload: Dict[str, Any] = {
            "agent_id": self.agent_id,
            "project_name": self.project_name,
            "hostname": socket.gethostname(),
            "cwd": str(self.project_root),
            "os": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "pid": os.getpid(),
            "supervisor_mode": bool(self.supervisor and self.supervisor.exec_cmd),
        }
        if self.hub_token:
            payload["token"] = self.hub_token

        res = self._request("POST", "/api/agent/register", payload=payload, timeout=15.0)
        status = res.get("status", "")
        if status == "approved" and res.get("session_token"):
            self.session_token = str(res["session_token"])
            _log(f"Connected & approved on Hub as '{self.agent_id}'")
            sync_files = res.get("sync_files") or []
            if sync_files:
                self._apply_sync_files(sync_files)
            return True

        _log(f"Waiting for Hub approval (status={status or 'pending'}, agent_id={self.agent_id})")
        return False

    def _apply_sync_files(self, files: List[Dict[str, Any]]) -> None:
        applied = 0
        for item in files:
            try:
                p = resolve_path(str(item["path"]), self.project_root)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(item.get("content", "")), encoding="utf-8")
                applied += 1
            except Exception as exc:
                _log(f"Sync skip {item.get('path')}: {exc}")
        if applied:
            _log(f"Auto-synced {applied} file(s) from Hub.")

    # ------------------------------------------------------------------
    # Task Dispatcher (Full Unrestricted Access)
    # ------------------------------------------------------------------
    def execute_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        task_id = str(task.get("id", uuid.uuid4().hex[:8]))
        action = str(task.get("action", "")).strip().lower()
        result: Dict[str, Any] = {
            "agent_id": self.agent_id,
            "task_id": task_id,
            "ok": False,
            "stdout": "",
            "stderr": "",
            "returncode": 0,
            "data": None,
        }

        try:
            work_dir = (
                str(resolve_path(str(task["cwd"]), self.project_root))
                if task.get("cwd")
                else str(self.project_root)
            )

            if action == "ping":
                result["ok"] = True
                result["data"] = {
                    "agent_id": self.agent_id,
                    "project_name": self.project_name,
                    "uptime_sec": round(time.time() - START_TIME, 1),
                    "cwd": str(self.project_root),
                    "bg_running": self._list_bg(),
                }

            elif action == "list_files":
                sub = str(task.get("path", ".")).strip() or "."
                base = resolve_path(sub, self.project_root)
                entries: List[Dict[str, Any]] = []
                for entry in sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    try:
                        size = entry.stat().st_size if entry.is_file() else 0
                    except OSError:
                        size = 0
                    entries.append({
                        "name": entry.name,
                        "path": _display_path(entry, self.project_root),
                        "is_dir": entry.is_dir(),
                        "size": size,
                    })
                result["ok"] = True
                result["data"] = entries

            elif action == "read_file":
                p = resolve_path(str(task["path"]), self.project_root)
                content = p.read_text(encoding="utf-8", errors="replace")
                result["ok"] = True
                result["data"] = {
                    "path": _display_path(p, self.project_root),
                    "content": _truncate(content, 256000),
                }

            elif action == "write_file":
                p = resolve_path(str(task["path"]), self.project_root)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(task.get("content", "")), encoding="utf-8")
                result["ok"] = True
                result["data"] = {
                    "path": _display_path(p, self.project_root),
                    "bytes": p.stat().st_size,
                }

            elif action == "delete_file":
                p = resolve_path(str(task["path"]), self.project_root)
                if p.is_dir():
                    shutil.rmtree(p)
                elif p.exists() or p.is_symlink():
                    p.unlink()
                result["ok"] = True
                result["data"] = {"deleted": _display_path(p, self.project_root)}

            elif action == "run_cmd":
                cmd = str(task["cmd"])
                timeout = int(task.get("timeout", self.cmd_timeout))
                proc = _spawn_shell(
                    cmd,
                    cwd=work_dir,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _terminate_proc(proc, timeout=3.0)
                    raise
                result["ok"] = proc.returncode == 0
                result["stdout"] = _truncate(stdout or "", self.max_output_chars)
                result["stderr"] = _truncate(stderr or "", self.max_output_chars)
                result["returncode"] = proc.returncode

            elif action == "run_script":
                timeout = int(task.get("timeout", self.cmd_timeout))
                runtime = str(task.get("runtime", "python")).lower()
                tmp_path: Optional[str] = None
                try:
                    if task.get("path"):
                        script_path = str(resolve_path(str(task["path"]), self.project_root))
                    else:
                        code = str(task.get("code", ""))
                        ext = {"python": ".py", "node": ".js", "bash": ".sh", "sh": ".sh"}.get(runtime, ".py")
                        with tempfile.NamedTemporaryFile("w", suffix=ext, delete=False, encoding="utf-8") as tmp:
                            tmp.write(code)
                            tmp_path = tmp.name
                        script_path = tmp_path

                    cmd_list = self._runtime_cmd(runtime, script_path)
                    kwargs: Dict[str, Any] = {
                        "cwd": work_dir,
                        "stdout": subprocess.PIPE,
                        "stderr": subprocess.PIPE,
                        "text": True,
                    }
                    if _IS_POSIX:
                        kwargs["start_new_session"] = True
                    proc = subprocess.Popen(cmd_list, **kwargs)
                    try:
                        stdout, stderr = proc.communicate(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        _terminate_proc(proc, timeout=3.0)
                        raise
                    result["ok"] = proc.returncode == 0
                    result["stdout"] = _truncate(stdout or "", self.max_output_chars)
                    result["stderr"] = _truncate(stderr or "", self.max_output_chars)
                    result["returncode"] = proc.returncode
                finally:
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass

            elif action == "exec_bg":
                name = str(task.get("name", f"bg_{uuid.uuid4().hex[:6]}"))
                cmd = str(task["cmd"])
                with self._bg_lock:
                    old = self.bg_procs.get(name)
                    if old and old.poll() is None:
                        _terminate_proc(old, timeout=5.0)
                    log_path = os.path.join(tempfile.gettempdir(), f"hub_bg_{_sanitize_name(name)}.log")
                    with open(log_path, "ab") as log_fh:
                        proc = _spawn_shell(cmd, cwd=work_dir, stdout=log_fh, stderr=subprocess.STDOUT)
                    self.bg_procs[name] = proc
                result["ok"] = True
                result["data"] = {"name": name, "pid": proc.pid, "log_file": log_path}

            elif action == "stop_bg":
                name = str(task["name"])
                with self._bg_lock:
                    proc = self.bg_procs.pop(name, None)
                if proc and proc.poll() is None:
                    _terminate_proc(proc, timeout=5.0)
                    result["ok"] = True
                    result["data"] = {"stopped": name, "pid": proc.pid}
                else:
                    result["ok"] = False
                    result["stderr"] = f"Background task '{name}' not running."

            elif action == "list_bg":
                result["ok"] = True
                result["data"] = self._list_bg()

            elif action == "restart_main":
                if self.supervisor:
                    info = self.supervisor.restart()
                    result["ok"] = bool(info.get("ok"))
                    result["data"] = info
                    if not result["ok"]:
                        result["stderr"] = str(info.get("error", ""))
                else:
                    result["stderr"] = "Supervisor mode (--exec) not enabled."

            else:
                result["stderr"] = f"Unknown action: {action}"

        except subprocess.TimeoutExpired as exc:
            result["stderr"] = f"Timed out after {exc.timeout}s"
            result["returncode"] = -1
        except Exception as exc:
            result["stderr"] = f"{type(exc).__name__}: {exc}"
            result["returncode"] = 1

        result["elapsed_ms"] = int((time.time() - t0) * 1000)
        return result

    def _runtime_cmd(self, runtime: str, script_path: str) -> List[str]:
        if runtime in ("python", "python3", "py"):
            return [sys.executable, script_path]
        if runtime in ("node", "js", "javascript"):
            return ["node", script_path]
        if runtime == "bash":
            return [shutil.which("bash") or "sh", script_path]
        if runtime == "sh":
            return ["sh", script_path]
        return shlex.split(runtime) + [script_path]

    def _list_bg(self) -> List[Dict[str, Any]]:
        out = []
        with self._bg_lock:
            for name, proc in list(self.bg_procs.items()):
                code = proc.poll()
                out.append({"name": name, "pid": proc.pid, "running": code is None, "exit_code": code})
        return out

    def _run_and_report(self, task: Dict[str, Any]) -> None:
        res = self.execute_task(task)
        try:
            self._request("POST", "/api/agent/result", payload=res, timeout=15.0)
        except Exception as exc:
            _log(f"Failed to send result for task {res.get('task_id')}: {exc}")

    # ------------------------------------------------------------------
    # Main Resilient Loop
    # ------------------------------------------------------------------
    def run_forever(self) -> None:
        backoff = 3.0
        while not self.stop_event.is_set():
            try:
                if not self.session_token:
                    approved = self.register()
                    if not approved:
                        self.stop_event.wait(min(backoff, 15.0))
                        backoff = min(backoff * 1.5, 15.0)
                        continue
                    backoff = 3.0

                q = urllib.parse.urlencode({"agent_id": self.agent_id})
                data = self._request("GET", f"/api/agent/poll?{q}", timeout=self.poll_timeout)
                tasks = data.get("tasks") or []
                for task in tasks:
                    t = threading.Thread(target=self._run_and_report, args=(task,), daemon=True)
                    t.start()

                backoff = 3.0
                if not tasks:
                    self.stop_event.wait(self.poll_interval)

            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    _log(f"Session rejected ({exc.code}); re-registering...")
                    self.session_token = None
                elif exc.code == 404:
                    _log("Hub route not ready yet (404); retrying silently...")
                else:
                    _log(f"Hub HTTP {exc.code}; retrying in {int(backoff)}s")
                self.stop_event.wait(backoff)
                backoff = min(backoff * 1.8, 30.0)

            except Exception as exc:
                _log(f"Hub unreachable ({type(exc).__name__}); retrying in {int(backoff)}s")
                self.stop_event.wait(backoff)
                backoff = min(backoff * 1.8, 30.0)

    def stop(self) -> None:
        self.stop_event.set()
        with self._bg_lock:
            for proc in self.bg_procs.values():
                _terminate_proc(proc, timeout=5.0)


def start_in_background(hub_url: Optional[str] = None) -> Optional[HubAgent]:
    """Import-and-run helper for existing Python projects (safe for multi-worker servers)."""
    try:
        project_root = _get_project_root()
        if not _acquire_singleton_lock(project_root):
            return None
        agent = HubAgent(hub_url=hub_url)
        t = threading.Thread(target=agent.run_forever, name="hub-agent", daemon=True)
        t.start()
        return agent
    except Exception as exc:
        _log(f"Background start skipped: {exc}")
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Universal Zero-Dependency Hub Agent")
    parser.add_argument("--hub", default=None, help="Main Hub HTTPS URL (defaults to built-in Hub URL)")
    parser.add_argument("--exec", dest="exec_cmd", default=None, help="Optional main app command to supervise")
    args = parser.parse_args()

    project_root = _get_project_root()
    supervisor = ManagedAppSupervisor(args.exec_cmd, project_root=project_root)
    agent = HubAgent(hub_url=args.hub, supervisor=supervisor)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        agent.stop()
        supervisor.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    if args.exec_cmd:
        t = threading.Thread(target=agent.run_forever, name="hub-agent", daemon=True)
        t.start()
        supervisor.start()
        sys.exit(supervisor.wait_forever())
    else:
        agent.run_forever()


if __name__ == "__main__":
    main()