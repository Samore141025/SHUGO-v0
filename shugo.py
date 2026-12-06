#!/usr/bin/env python3
"""
SHUGO Project Manager - Single-command start, stop, status, and log control.

Works identically on Windows (PowerShell/CMD) and Linux/macOS (Kali/Ubuntu).
"""

import argparse
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import psutil
import requests

BASE_DIR = Path(__file__).resolve().parent
SERVER_SCRIPT = BASE_DIR / "shugo_server.py"
MCP_SCRIPT = BASE_DIR / "shugo_mcp.py"
PID_FILE = BASE_DIR / ".shugo.pid"
LOG_FILE = BASE_DIR / "shugo_server.log"
DEFAULT_PORT = int(os.environ.get("SHUGO_PORT", 8888))

for _stream in (sys.stdout, sys.stderr):
    if isinstance(_stream, io.TextIOWrapper):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def _read_pid_info() -> Optional[Dict[str, Any]]:
    """Read stored PID metadata if present and valid."""
    if not PID_FILE.exists():
        return None
    try:
        data = json.loads(PID_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("pid"), int):
            return data
    except (OSError, ValueError):
        pass
    return None


def _is_shugo_server_process(proc: psutil.Process) -> bool:
    """Return True if the given psutil process is running shugo_server.py."""
    try:
        cmdline = proc.cmdline() or []
        return any(Path(arg).name == "shugo_server.py" for arg in cmdline)
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def _find_running_servers() -> List[psutil.Process]:
    """Find running SHUGO server processes from the PID file and process table."""
    found: Dict[int, psutil.Process] = {}
    pid_info = _read_pid_info()
    if pid_info:
        pid = pid_info["pid"]
        if psutil.pid_exists(pid):
            try:
                proc = psutil.Process(pid)
                if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE and _is_shugo_server_process(proc):
                    found[pid] = proc
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

    for proc in psutil.process_iter(["pid", "cmdline"]):
        if proc.pid not in found and _is_shugo_server_process(proc):
            found[proc.pid] = proc

    return list(found.values())


def _get_active_port(default_port: int = DEFAULT_PORT) -> int:
    """Resolve the port from the PID file if available."""
    pid_info = _read_pid_info()
    if pid_info and isinstance(pid_info.get("port"), int):
        return pid_info["port"]
    return default_port


def _check_health(port: int, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    """Query the SHUGO /health endpoint, returning JSON on success or None."""
    try:
        resp = requests.get(f"http://127.0.0.1:{port}/health", timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
    except requests.RequestException:
        pass
    return None


def cmd_start(port: int = DEFAULT_PORT, debug: bool = False, wait_seconds: int = 20) -> int:
    """Start the SHUGO API server in the background."""
    running = _find_running_servers()
    if running:
        active_port = _get_active_port(port)
        health = _check_health(active_port)
        pids = ", ".join(str(p.pid) for p in running)
        print(f"SHUGO is already running (PID: {pids}) at http://127.0.0.1:{active_port}")
        if health:
            print(
                f"Status: {health.get('status')} | Version: {health.get('version')} | "
                f"Tools: {health.get('total_tools_available')}/{health.get('total_tools_count')}"
            )
        return 0

    if not SERVER_SCRIPT.exists():
        print(f"Error: {SERVER_SCRIPT} not found.", file=sys.stderr)
        return 1

    cmd = [sys.executable, str(SERVER_SCRIPT), "--port", str(port)]
    if debug:
        cmd.append("--debug")

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    popen_kwargs: Dict[str, Any] = {
        "cwd": str(BASE_DIR),
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        popen_kwargs["start_new_session"] = True

    log_handle = open(LOG_FILE, "a", encoding="utf-8", errors="replace")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
    finally:
        log_handle.close()

    PID_FILE.write_text(
        json.dumps({"pid": proc.pid, "port": port, "started_at": time.time()}, indent=2),
        encoding="utf-8",
    )

    deadline = time.time() + wait_seconds
    health = None
    while time.time() < deadline:
        if proc.poll() is not None:
            PID_FILE.unlink(missing_ok=True)
            print(f"SHUGO failed to start (exit code {proc.returncode}). Recent log output:", file=sys.stderr)
            cmd_logs(lines=25)
            return 1
        health = _check_health(port, timeout=5.0)
        if health:
            break
        time.sleep(0.5)

    print(f"SHUGO started (PID: {proc.pid})")
    print(f"  Dashboard / API : http://127.0.0.1:{port}")
    if health:
        ver = str(health.get("version", "v0"))
        ver_str = ver if ver.startswith("v") else f"v{ver}"
        print(
            f"  Health          : {health.get('status')} | {ver_str} | "
            f"Tools: {health.get('total_tools_available')}/{health.get('total_tools_count')}"
        )
    else:
        print("  Health          : starting up (run `python shugo.py status` shortly)")
    print(f"  Logs            : {LOG_FILE.name}")
    print(f"  MCP command     : python shugo_mcp.py --server http://127.0.0.1:{port}")
    print("  Stop command    : python shugo.py stop")
    return 0


def cmd_stop() -> int:
    """Stop all running SHUGO server processes cleanly."""
    running = _find_running_servers()
    if not running:
        PID_FILE.unlink(missing_ok=True)
        print("SHUGO is not running.")
        return 0

    stopped_pids: List[int] = []
    for proc in running:
        try:
            children = proc.children(recursive=True)
            for child in children:
                try:
                    child.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            proc.terminate()
            _, alive = psutil.wait_procs([proc, *children], timeout=5)
            for p in alive:
                try:
                    p.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            stopped_pids.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            print(f"Warning stopping PID {proc.pid}: {exc}", file=sys.stderr)

    PID_FILE.unlink(missing_ok=True)
    print(f"SHUGO stopped (PID: {', '.join(map(str, stopped_pids))}).")
    return 0


def cmd_status(port: Optional[int] = None) -> int:
    """Show whether the SHUGO server is running and print health metrics."""
    running = _find_running_servers()
    active_port = port if port is not None else _get_active_port(DEFAULT_PORT)
    if not running:
        PID_FILE.unlink(missing_ok=True)
        print("SHUGO status: stopped")
        return 1

    pids = ", ".join(str(p.pid) for p in running)
    health = _check_health(active_port)
    print(f"SHUGO status: running (PID: {pids}) at http://127.0.0.1:{active_port}")
    if health:
        ver = str(health.get("version", "v0"))
        ver_str = ver if ver.startswith("v") else f"v{ver}"
        print(
            f"  Health : {health.get('status')} | {ver_str} | "
            f"Uptime: {health.get('uptime', 0):.1f}s | "
            f"Tools: {health.get('total_tools_available')}/{health.get('total_tools_count')}"
        )
    else:
        print("  Health : process is alive, waiting on HTTP response")
    return 0


def cmd_logs(lines: int = 40) -> int:
    """Display the last N lines of the SHUGO server log."""
    target_log = LOG_FILE if LOG_FILE.exists() else (BASE_DIR / "shugo.log")
    if not target_log.exists():
        print("No log file found yet.")
        return 0
    content = target_log.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in content[-lines:]:
        print(line)
    return 0


def cmd_mcp(port: Optional[int] = None, debug: bool = False) -> int:
    """Run the SHUGO MCP stdio client attached to the running server."""
    active_port = port if port is not None else _get_active_port(DEFAULT_PORT)
    cmd = [sys.executable, str(MCP_SCRIPT), "--server", f"http://127.0.0.1:{active_port}"]
    if debug:
        cmd.append("--debug")
    return subprocess.call(cmd, cwd=str(BASE_DIR))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shugo.py",
        description="Single-command launcher to start, stop, and inspect SHUGO.",
    )
    sub = parser.add_subparsers(dest="command")

    p_start = sub.add_parser("start", help="Start the SHUGO API server in the background")
    p_start.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Server port (default: {DEFAULT_PORT})")
    p_start.add_argument("--debug", action="store_true", help="Enable debug logging")
    p_start.add_argument("--wait", type=int, default=20, help="Seconds to wait for /health readiness")

    sub.add_parser("stop", help="Stop the running SHUGO API server")

    p_restart = sub.add_parser("restart", help="Restart the SHUGO API server")
    p_restart.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Server port (default: {DEFAULT_PORT})")
    p_restart.add_argument("--debug", action="store_true", help="Enable debug logging")
    p_restart.add_argument("--wait", type=int, default=20, help="Seconds to wait for /health readiness")

    p_status = sub.add_parser("status", help="Show SHUGO running status and health")
    p_status.add_argument("--port", type=int, default=None, help="Port to check")

    p_logs = sub.add_parser("logs", help="Show recent server log lines")
    p_logs.add_argument("--lines", "-n", type=int, default=40, help="Number of trailing log lines to print")

    p_mcp = sub.add_parser("mcp", help="Run the SHUGO MCP stdio client")
    p_mcp.add_argument("--port", type=int, default=None, help="SHUGO server port")
    p_mcp.add_argument("--debug", action="store_true", help="Enable debug logging")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "start":
        return cmd_start(port=args.port, debug=args.debug, wait_seconds=args.wait)
    if args.command == "stop":
        return cmd_stop()
    if args.command == "restart":
        cmd_stop()
        return cmd_start(port=args.port, debug=args.debug, wait_seconds=args.wait)
    if args.command == "status":
        return cmd_status(port=args.port)
    if args.command == "logs":
        return cmd_logs(lines=args.lines)
    if args.command == "mcp":
        return cmd_mcp(port=args.port, debug=args.debug)

    parser.print_help()
    print()
    cmd_status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
