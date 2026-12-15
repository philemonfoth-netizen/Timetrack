#!/usr/bin/env python3
"""Foreground-app and AFK tracker for X11 and supported Wayland compositors."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG = logging.getLogger("timetrack")
AFK_APP_ID = "__afk__"


def is_wayland_session() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"


def parse_hyprland_window(output: str) -> tuple[str | None, int | None, str | None]:
    try:
        window = json.loads(output)
    except json.JSONDecodeError:
        return None, None, None
    if not isinstance(window, dict):
        return None, None, None
    app_id = (window.get("class") or window.get("initialClass") or "").strip().lower()
    window_id = window.get("address")
    pid = window.get("pid")
    return app_id or None, pid if isinstance(pid, int) else None, str(window_id) if window_id else None


def parse_sway_window(output: str) -> tuple[str | None, int | None, str | None]:
    try:
        root = json.loads(output)
    except json.JSONDecodeError:
        return None, None, None
    if not isinstance(root, dict):
        return None, None, None
    window = Client.find_sway_window(root)
    if not window:
        return None, None, None
    app_id = window.get("app_id") or (window.get("window_properties") or {}).get("class")
    pid = window.get("pid")
    return (
        (app_id or "").strip().lower() or None,
        pid if isinstance(pid, int) else None,
        str(window.get("id")) if window.get("id") is not None else None,
    )


class Client:
    def __init__(self, args: argparse.Namespace) -> None:
        self.server = args.server.rstrip("/")
        self.name = args.name
        self.pairing_token = args.pairing_token
        self.token_file = Path(args.token_file).expanduser()
        self.device_token = args.device_token or self.read_saved_token()
        self.device_id: str | None = None
        self.pending: list[dict[str, Any]] = []
        self.config: dict[str, Any] = {"trackers": []}
        self.current_app: str | None = None
        self.current_started = datetime.now(timezone.utc)
        self.current_afk = False
        self.local_usage: dict[str, int] = {}
        self.afk_threshold = args.afk_minutes * 60
        self.interval = args.interval
        self.last_upload = 0.0
        self.last_config = 0.0
        self.blocked_windows: set[str] = set()

    def read_saved_token(self) -> str | None:
        try:
            return self.token_file.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def request(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        device_auth: bool = False,
    ) -> Any:
        headers = {"Content-Type": "application/json"}
        if device_auth:
            if not self.device_token:
                raise RuntimeError("Device token is not configured")
            headers["Authorization"] = f"Bearer {self.device_token}"
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            self.server + path, data=data, headers=headers, method="POST" if data else "GET"
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                if response.status == 204:
                    return None
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Server returned HTTP {error.code}: {details}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"Cannot reach server: {error.reason}") from error

    def register(self) -> None:
        if not self.device_token:
            if not self.pairing_token:
                raise RuntimeError("Provide --pairing-token to register this device")
            result = self.request(
                "/api/devices/register",
                {
                    "name": self.name,
                    "platform": "linux-wayland" if is_wayland_session() else "linux-x11",
                    "pairing_token": self.pairing_token,
                },
            )
            self.device_token = result["device_token"]
            self.device_id = result["device_id"]
            self.token_file.parent.mkdir(parents=True, exist_ok=True)
            self.token_file.write_text(self.device_token + "\n", encoding="utf-8")
            os.chmod(self.token_file, 0o600)
            LOG.info("Registered device %s; saved its token to %s", self.device_id, self.token_file)
        self.config = self.request("/api/client/config", device_auth=True)
        self.device_id = self.config["device_id"]

    def refresh_config(self) -> None:
        self.config = self.request("/api/client/config", device_auth=True)
        if not self.pending:
            self.local_usage.clear()

    def upload(self) -> None:
        if not self.pending:
            return
        batch = self.pending[:100]
        self.request("/api/usage", {"records": batch}, device_auth=True)
        del self.pending[: len(batch)]

    @staticmethod
    def run(command: list[str]) -> str | None:
        try:
            result = subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                timeout=2,
            )
            return result.stdout.strip()
        except FileNotFoundError:
            return None
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None

    @staticmethod
    def find_sway_window(node: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(node, dict):
            return None
        window_properties = node.get("window_properties") or {}
        if node.get("focused") and (node.get("app_id") or window_properties.get("class")):
            return node
        children = (node.get("nodes") or []) + (node.get("floating_nodes") or [])
        for child in children:
            focused = Client.find_sway_window(child)
            if focused:
                return focused
        return None

    def focused_wayland_window(self) -> tuple[str | None, int | None, str | None]:
        if shutil.which("hyprctl") and (
            os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
            or "hyprland" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        ):
            output = self.run(["hyprctl", "activewindow", "-j"])
            if output:
                result = parse_hyprland_window(output)
                if result[0]:
                    return result
                else:
                    LOG.warning("Could not parse active window from hyprctl")
            return None, None, None

        if shutil.which("swaymsg") and (os.environ.get("SWAYSOCK") or "sway" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()):
            output = self.run(["swaymsg", "-t", "get_tree", "-r"])
            if output:
                result = parse_sway_window(output)
                if result[0]:
                    return result
                else:
                    LOG.warning("Could not parse active window from swaymsg")
            return None, None, None

        if shutil.which("kdotool") and (
            os.environ.get("KDE_SESSION_VERSION") or "kde" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        ):
            window_id = self.run(["kdotool", "getactivewindow"])
            if window_id:
                app_id = self.run(["kdotool", "getwindowclassname", window_id])
                pid = self.run(["kdotool", "getwindowpid", window_id])
                try:
                    return (app_id or "").strip().lower() or None, int(pid) if pid else None, window_id
                except ValueError:
                    LOG.warning("Could not parse active window PID from kdotool")
            return None, None, None

        raise RuntimeError(
            "Wayland compositor not supported or its window utility is missing. "
            "Install the compositor utility: kdotool (KDE), swaymsg (Sway), or hyprctl (Hyprland)."
        )

    def focused_x11_window(self) -> tuple[str | None, int | None, str | None]:
        active = self.run(["xprop", "-root", "_NET_ACTIVE_WINDOW"])
        if not active:
            return None, None, None
        match = re.search(r"window id # (0x[0-9a-fA-F]+)", active)
        if not match or match.group(1) == "0x0":
            return None, None, None
        window_id = match.group(1)
        properties = self.run(["xprop", "-id", window_id, "WM_CLASS", "_NET_WM_PID"])
        if not properties:
            return None, None, window_id
        classes = re.search(r'WM_CLASS\(STRING\) = (.+)', properties)
        pid = re.search(r"_NET_WM_PID\(CARDINAL\) = (\d+)", properties)
        app_id = None
        if classes:
            values = re.findall(r'"([^"]*)"', classes.group(1))
            if values:
                app_id = values[0].strip().lower()
        return app_id, int(pid.group(1)) if pid else None, window_id

    def focused_window(self) -> tuple[str | None, int | None, str | None]:
        if is_wayland_session():
            return self.focused_wayland_window()
        if not shutil.which("xprop"):
            raise RuntimeError("xprop is required for X11 tracking; install the x11-utils package")
        return self.focused_x11_window()

    def is_afk(self) -> bool:
        if not is_wayland_session():
            idle = self.run(["xprintidle"])
            if idle is None:
                return False
            try:
                return int(idle) >= self.afk_threshold * 1000
            except ValueError:
                LOG.warning("Could not parse xprintidle output")
            return False

        session_id = os.environ.get("XDG_SESSION_ID")
        if session_id and shutil.which("loginctl"):
            idle_hint = self.run(["loginctl", "show-session", session_id, "-p", "IdleHint", "--value"])
            return idle_hint is not None and idle_hint.lower() == "yes"
        return False

    def close_interval(self, now: datetime) -> None:
        if not self.current_app:
            return
        seconds = max(1, int((now - self.current_started).total_seconds()))
        self.pending.append(
            {
                "app_id": self.current_app,
                "started_at": self.current_started.isoformat(),
                "duration_seconds": seconds,
                "is_afk": self.current_afk,
            }
        )
        if not self.current_afk:
            self.local_usage[self.current_app] = self.local_usage.get(self.current_app, 0) + seconds
        self.current_started = now

    def enforce_limits(self, app_id: str | None, pid: int | None, window_id: str | None) -> None:
        if not app_id or not pid or not window_id or window_id in self.blocked_windows:
            return
        for tracker in self.config.get("trackers", []):
            if tracker["app_id"] != app_id:
                continue
            used = int(tracker["used_seconds"]) + self.local_usage.get(app_id, 0)
            if used < int(tracker["daily_limit_seconds"]):
                continue
            try:
                if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
                    self.run(["hyprctl", "dispatch", "closewindow", f"address:{window_id}"])
                elif os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
                    self.run(["swaymsg", f"[con_id={window_id}]", "kill"])
                else:
                    os.kill(pid, signal.SIGTERM)
                self.blocked_windows.add(window_id)
                LOG.warning("Blocked %s after its %s minute daily limit", app_id, tracker["daily_limit_seconds"] // 60)
            except ProcessLookupError:
                LOG.info("App %s already exited when the limit was reached", app_id)
            except PermissionError as error:
                LOG.error("Cannot terminate %s (pid %d): %s", app_id, pid, error)
    def run_forever(self) -> None:
        self.register()
        LOG.info("Tracking started for device %s", self.device_id)
        while True:
            now = datetime.now(timezone.utc)
            app_id, pid, window_id = self.focused_window()
            afk = self.is_afk()
            app_id = AFK_APP_ID if afk else app_id
            if app_id != self.current_app or afk != self.current_afk:
                self.close_interval(now)
                self.current_app = app_id
                self.current_afk = afk
                self.current_started = now
            if not afk:
                self.enforce_limits(app_id, pid, window_id)
            if time.monotonic() - self.last_upload >= 30:
                try:
                    self.close_interval(now)
                    self.upload()
                    self.last_upload = time.monotonic()
                except (RuntimeError, OSError) as error:
                    LOG.error("Usage upload failed; keeping data queued: %s", error)
            if time.monotonic() - self.last_config >= 60:
                try:
                    self.refresh_config()
                    self.last_config = time.monotonic()
                except (RuntimeError, OSError) as error:
                    LOG.error("Could not refresh tracker settings: %s", error)
            time.sleep(self.interval)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="Base URL of the Timetrack server")
    parser.add_argument("--name", default=os.uname().nodename, help="Name used in the dashboard")
    parser.add_argument("--pairing-token", help="One-time token from the server administrator")
    parser.add_argument("--device-token", help="Previously issued device token")
    parser.add_argument(
        "--token-file",
        default="~/.config/timetrack/device-token",
        help="Path to store/reuse the device token",
    )
    parser.add_argument("--afk-minutes", type=int, default=5, help="Idle time before counting AFK")
    parser.add_argument("--interval", type=float, default=2, help="Polling interval in seconds")
    args = parser.parse_args()
    if args.afk_minutes < 1 or args.interval <= 0:
        parser.error("--afk-minutes and --interval must be positive")
    return args


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = Client(parse_args())
    try:
        client.run_forever()
    except KeyboardInterrupt:
        LOG.info("Tracking stopped")
        client.close_interval(datetime.now(timezone.utc))
        try:
            client.upload()
        except (RuntimeError, OSError) as error:
            LOG.error("Final usage upload failed: %s", error)
    except RuntimeError as error:
        LOG.error("%s", error)
        sys.exit(1)
