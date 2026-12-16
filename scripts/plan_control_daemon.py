#!/usr/bin/env python3
"""Host-side Unix socket daemon for managing Airfield plans from the GUI."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


_WINDOWS_RE = re.compile(r"(?m)^windows:")
_SIMULATOR_PKG_RE = re.compile(r"(?m)^\s*-?\s*package:\s*simulator\b")
_STANDALONE_GUI_CMD = (
    "until [ -S /tmp/.X11-unix/X0 ]; do sleep 0.5; done && "
    "DISPLAY=:0 XAUTHORITY=/run/user/$(id -u)/gdm/Xauthority ros2 run ut_automata gui"
)


def default_socket_path() -> Path:
    env_sock = os.environ.get("ROBORACER_PLAN_SOCKET")
    if env_sock:
        return Path(env_sock).expanduser()
    return Path(f"/run/user/{os.getuid()}/roboracer-plan-control/control.sock")


def default_workspace_dir() -> Path:
    env_ws = os.environ.get("ROBORACER_WS")
    if env_ws:
        return Path(env_ws).expanduser()
    return Path.home() / "roboracer_ws"


def env_with_airfield() -> Dict[str, str]:
    env = os.environ.copy()
    local_bin = str(Path.home() / ".local" / "bin")
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    if local_bin not in path_parts:
        path_parts.insert(0, local_bin)
    env["PATH"] = os.pathsep.join(path_parts)
    return env


def is_arm64() -> bool:
    return platform.machine().lower() in ("aarch64", "arm64")


def list_plans(ws_dir: Path) -> List[str]:
    """Return sorted launchable Airfield plan names from <ws_dir>/plans/*.yaml."""
    plans_path = ws_dir / "plans"
    if not plans_path.is_dir():
        return []
    arm64 = is_arm64()
    names: List[str] = []
    for p in sorted(plans_path.glob("*.yaml"), key=lambda item: item.stem):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not _WINDOWS_RE.search(text):
            continue
        if arm64 and _SIMULATOR_PKG_RE.search(text):
            continue
        names.append(p.stem)
    return names


def running_plans(known_plans: List[str]) -> List[str]:
    """Return sorted intersection of active tmux session names with known plans."""
    if not known_plans:
        return []
    try:
        proc = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    known_set: Set[str] = set(known_plans)
    active = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    return sorted(active & known_set)


def is_standalone_gui_running() -> bool:
    """Return True if a running airfield-pkg-ut_automata container runs `ut_automata gui`."""
    try:
        proc = subprocess.run(
            ["docker", "ps", "--no-trunc", "--format", "{{.Image}}\t{{.Command}}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        image, cmd = parts
        if "airfield-pkg-ut_automata" in image and "ros2 run ut_automata gui" in cmd:
            return True
    return False


def strip_gui_panes(yml_text: str) -> str:
    """Remove any tmuxinator pane line running `ros2 run ut_automata gui`."""
    lines = yml_text.splitlines(keepends=True)
    kept = [line for line in lines if "ros2 run ut_automata gui" not in line]
    return "".join(kept)


def strip_vnc_panes(yml_text: str) -> str:
    """Remove any tmuxinator pane line launching `scripts/vnc`."""
    lines = yml_text.splitlines(keepends=True)
    kept = [line for line in lines if "scripts/vnc" not in line]
    return "".join(kept)


def detect_vnc_status() -> Tuple[bool, int]:
    """Detect whether Xvnc is listening and return `(running, port)`."""
    try:
        proc = subprocess.run(
            ["ss", "-tlnp"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if "Xvnc" not in line:
                    continue
                fields = line.split()
                if len(fields) >= 4:
                    m = re.search(r":(\d+)$", fields[3])
                    if m:
                        return True, int(m.group(1))
    except (OSError, subprocess.TimeoutExpired):
        pass

    try:
        with socket.create_connection(("127.0.0.1", 5909), timeout=0.2):
            return True, 5909
    except OSError:
        return False, 0


def yaml_has_display0_gui(yml_text: str) -> bool:
    """Return True if any line in the generated YAML runs `ut_automata gui` on DISPLAY=:0."""
    for line in yml_text.splitlines():
        if "DISPLAY=:0" in line and "ros2 run ut_automata gui" in line:
            return True
    return False


def _is_vnc_container_running() -> bool:
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{.Image}}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    if proc.returncode != 0:
        return True
    return any("airfield-pkg-vnc" in line for line in proc.stdout.splitlines())


def cleanup_stale_x9() -> None:
    """Remove stale X9 socket/lock when no VNC container is running."""
    if _is_vnc_container_running():
        return
    for stale in ("/tmp/.X11-unix/X9", "/tmp/.X9-lock"):
        try:
            os.unlink(stale)
        except FileNotFoundError:
            pass
        except OSError:
            pass


class PlanController:
    """Serialized background controller for starting and stopping Airfield plans."""

    def __init__(self, ws_dir: Path) -> None:
        self.ws_dir = ws_dir
        self._lock = threading.Lock()
        self._busy = False
        self._busy_action = ""
        self._last_error = ""
        self._vnc_starting_until = 0.0

    def _finish(self, error: str = "") -> None:
        with self._lock:
            self._busy = False
            self._busy_action = ""
            self._last_error = error

    def _run_cmd(self, cmd: List[str], env: Dict[str, str], timeout: float) -> str:
        proc = subprocess.run(
            cmd,
            cwd=str(self.ws_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"{' '.join(cmd)} failed: {detail}")
        return proc.stdout

    def status(self) -> Dict[str, Any]:
        plans = list_plans(self.ws_dir)
        active = running_plans(plans)
        vnc_running, vnc_port = detect_vnc_status()
        with self._lock:
            if vnc_running:
                self._vnc_starting_until = 0.0
            vnc_starting = not vnc_running and time.monotonic() < self._vnc_starting_until
            return {
                "ok": True,
                "plans": plans,
                "running": active,
                "busy": self._busy,
                "busy_action": self._busy_action,
                "last_error": self._last_error,
                "vnc_running": vnc_running,
                "vnc_port": vnc_port,
                "vnc_starting": vnc_starting,
            }

    def start_vnc(self) -> Dict[str, Any]:
        vnc_running, vnc_port = detect_vnc_status()
        if vnc_running:
            with self._lock:
                self._vnc_starting_until = 0.0
            return {
                "ok": True,
                "already_running": True,
                "vnc_running": True,
                "vnc_port": vnc_port,
            }

        with self._lock:
            if not _is_vnc_container_running():
                subprocess.Popen(
                    [
                        "airfield",
                        "package",
                        "cmd",
                        "vnc",
                        "--",
                        "bash",
                        "-lc",
                        "$HOME/roboracer_ws/scripts/vnc",
                    ],
                    cwd=str(self.ws_dir),
                    env=env_with_airfield(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            self._vnc_starting_until = time.monotonic() + 12.0
        return {"ok": True, "vnc_starting": True}

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            if self._busy:
                return {
                    "ok": False,
                    "error": f"Controller busy: {self._busy_action}",
                    "busy": True,
                    "busy_action": self._busy_action,
                }
            self._busy = True
            self._busy_action = "stopping"
            self._last_error = ""

        thread = threading.Thread(target=self._stop_worker, daemon=True)
        thread.start()
        return {"ok": True, "busy": True, "busy_action": "stopping"}

    def _stop_worker(self) -> None:
        err = ""
        try:
            env = env_with_airfield()
            self._run_cmd(
                ["airfield", "project", "down", "--timeout", "20"],
                env=env,
                timeout=35,
            )
            cleanup_stale_x9()
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        finally:
            self._finish(err)

    def start(self, plan: str, caller_display: str = "") -> Dict[str, Any]:
        if not plan:
            return {"ok": False, "error": "Missing 'plan' field"}
        plans = list_plans(self.ws_dir)
        if plan not in plans:
            return {"ok": False, "error": f"Unknown plan '{plan}'"}

        with self._lock:
            if self._busy:
                return {
                    "ok": False,
                    "error": f"Controller busy: {self._busy_action}",
                    "busy": True,
                    "busy_action": self._busy_action,
                }
            self._busy = True
            self._busy_action = f"starting {plan}"
            self._last_error = ""

        thread = threading.Thread(
            target=self._start_worker,
            args=(plan, caller_display),
            daemon=True,
        )
        thread.start()
        return {"ok": True, "busy": True, "busy_action": f"starting {plan}"}

    def _start_worker(self, plan: str, caller_display: str) -> None:
        err = ""
        try:
            env = env_with_airfield()
            self._run_cmd(
                ["airfield", "project", "down", "--timeout", "20"],
                env=env,
                timeout=35,
            )
            cleanup_stale_x9()

            self._run_cmd(
                ["airfield", "project", "up", "--no-launch", plan],
                env=env,
                timeout=30,
            )

            yml_path = self.ws_dir / ".airfield" / f"{plan}.tmuxinator.yml"
            yml_text = yml_path.read_text(encoding="utf-8")

            gui_alive = is_standalone_gui_running()
            vnc_alive = _is_vnc_container_running()
            launch_text = yml_text
            if gui_alive:
                launch_text = strip_gui_panes(launch_text)
            if vnc_alive:
                launch_text = strip_vnc_panes(launch_text)
            launch_path = yml_path
            if launch_text != yml_text:
                custom_path = self.ws_dir / ".airfield" / f"{plan}.custom.tmuxinator.yml"
                custom_path.write_text(launch_text, encoding="utf-8")
                launch_path = custom_path

            self._run_cmd(
                ["tmuxinator", "start", "-p", str(launch_path), "--no-attach"],
                env=env,
                timeout=30,
            )

            if (
                not gui_alive
                and caller_display == ":0"
                and not yaml_has_display0_gui(yml_text)
            ):
                subprocess.Popen(
                    ["airfield", "package", "cmd", "ut_automata", "--", "bash", "-lc", _STANDALONE_GUI_CMD],
                    cwd=str(self.ws_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        finally:
            self._finish(err)


def _handle_request(controller: PlanController, raw: bytes) -> Dict[str, Any]:
    if not raw.strip():
        return {"ok": False, "error": "Empty request"}
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"Invalid JSON: {exc}"}
    if not isinstance(req, dict):
        return {"ok": False, "error": "Request must be a JSON object"}

    action = req.get("action")
    if action == "status":
        return controller.status()
    if action == "stop":
        return controller.stop()
    if action == "start_vnc":
        return controller.start_vnc()
    if action == "start":
        plan = str(req.get("plan", "")).strip()
        caller_display = str(req.get("caller_display", "")).strip()
        return controller.start(plan, caller_display=caller_display)
    return {"ok": False, "error": f"Unsupported action: {action!r}"}


def _handle_client(conn: socket.socket, controller: PlanController) -> None:
    try:
        conn.settimeout(2.0)
        chunks: List[bytes] = []
        while True:
            data = conn.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        line = b"".join(chunks).split(b"\n", 1)[0]
        resp = _handle_request(controller, line)
        payload = (json.dumps(resp) + "\n").encode("utf-8")
        conn.sendall(payload)
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def serve_forever(ws_dir: Path, sock_path: Path) -> int:
    sock_dir = sock_path.parent
    sock_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_dir, 0o700)

    try:
        sock_path.unlink()
    except FileNotFoundError:
        pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        server.listen(16)
        server.settimeout(0.5)
    except Exception:
        server.close()
        raise

    controller = PlanController(ws_dir)
    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                if stop_event.is_set():
                    break
                raise
            t = threading.Thread(target=_handle_client, args=(conn, controller), daemon=True)
            t.start()
    finally:
        server.close()
        try:
            sock_path.unlink()
        except OSError:
            pass
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="RoboRacer Airfield plan control daemon")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=default_workspace_dir(),
        help="Path to roboracer_ws workspace (default: ~/roboracer_ws)",
    )
    parser.add_argument(
        "--socket",
        type=Path,
        default=default_socket_path(),
        help="Unix domain socket path",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    return serve_forever(args.workspace.expanduser().resolve(), args.socket.expanduser())


if __name__ == "__main__":
    sys.exit(main())
