#!/usr/bin/env python3
"""Foreground-app and AFK tracker for X11 and supported Wayland compositors."""

from __future__ import annotations

import argparse
import base64
import configparser
import json
import logging
import os
import re
import shutil
import signal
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


class DesktopOverlay:
    def __init__(self) -> None:
        import tkinter as tk

        self.tk = tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.configure(background="#11121a")
        self.root.attributes("-fullscreen", True)
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.title = tk.Label(
            self.root,
            text="Time is up",
            font=("Sans", 30, "bold"),
            foreground="#f2f0ff",
            background="#242536",
        )
        self.detail = tk.Label(
            self.root,
            text="This app is blocked by your Timetrack limit.",
            font=("Sans", 15),
            foreground="#c5c3d6",
            background="#242536",
            wraplength=500,
            justify="center",
        )
        self.dismiss = tk.Button(
            self.root,
            text="Got it",
            command=self.hide,
            font=("Sans", 12, "bold"),
            foreground="white",
            background="#6b63dc",
            activebackground="#827bf0",
            activeforeground="white",
            relief="flat",
            padx=28,
            pady=12,
        )
        self.card = tk.Frame(self.root, background="#242536", padx=54, pady=48)
        self.title.pack(in_=self.card, pady=(0, 16))
        self.detail.pack(in_=self.card, pady=(0, 28))
        self.dismiss.pack(in_=self.card)
        self.card.place(relx=0.5, rely=0.5, anchor="center")
        self.current_detail: str | None = None
        self.dismissed_detail: str | None = None

    def show(self, detail: str) -> None:
        if self.dismissed_detail == detail:
            return
        if self.current_detail != detail:
            self.dismissed_detail = None
        self.current_detail = detail
        self.detail.configure(text=detail)
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide(self) -> None:
        self.dismissed_detail = self.current_detail
        self.root.withdraw()

    def pump(self) -> None:
        self.root.update_idletasks()
        self.root.update()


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
        self.current_display_name: str | None = None
        self.current_icon_url: str | None = None
        self.current_started = datetime.now(timezone.utc)
        self.current_afk = False
        self.local_usage: dict[str, int] = {}
        self.afk_threshold = args.afk_minutes * 60
        self.interval = args.interval
        self.last_upload = 0.0
        self.last_config = 0.0
        self.blocked_windows: set[str] = set()
        self.reminders_sent: set[str] = set()
        self.overlay: DesktopOverlay | None = None
        self.overlay_reason: str | None = None
        self.overlay_disabled = False
        self.afk_detection_warning_sent = False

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

    def window_display_name(self, app_id: str | None, window_id: str | None) -> str | None:
        if not app_id or not window_id:
            return app_id
        if is_wayland_session():
            desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
            if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "hyprland" in desktop:
                output = self.run(["hyprctl", "activewindow", "-j"])
                if output:
                    try:
                        title = json.loads(output).get("title")
                        return title.strip() if isinstance(title, str) and title.strip() else app_id
                    except (json.JSONDecodeError, AttributeError):
                        LOG.warning("Could not read the active window title from hyprctl")
            elif os.environ.get("SWAYSOCK") or "sway" in desktop:
                output = self.run(["swaymsg", "-t", "get_tree", "-r"])
                if output:
                    try:
                        window = self.find_sway_window(json.loads(output))
                        title = window.get("name") if window else None
                        return title.strip() if isinstance(title, str) and title.strip() else app_id
                    except (json.JSONDecodeError, AttributeError):
                        LOG.warning("Could not read the active window title from swaymsg")
            elif shutil.which("kdotool") and (
                os.environ.get("KDE_SESSION_VERSION") or "kde" in desktop
            ):
                title = self.run(["kdotool", "getwindowname", window_id])
                return title or app_id
        else:
            output = self.run(["xprop", "-id", window_id, "_NET_WM_NAME"])
            if output:
                match = re.search(r'_NET_WM_NAME\(UTF8_STRING\) = "([^"]*)"', output)
                if match and match.group(1).strip():
                    return match.group(1).strip()
        return app_id

    @staticmethod
    def application_icon_url(app_id: str | None) -> str | None:
        if not app_id:
            return None
        app_key = app_id.rsplit(".", 1)[-1].lower()
        desktop_names = {f"{app_id}.desktop", f"{app_key}.desktop"}
        desktop_dirs = (
            Path.home() / ".local/share/applications",
            Path("/usr/local/share/applications"),
            Path("/usr/share/applications"),
        )
        icon_name = None
        for directory in desktop_dirs:
            for desktop_name in desktop_names:
                candidate = directory / desktop_name
                if candidate.is_file():
                    parser = configparser.ConfigParser(interpolation=None)
                    try:
                        parser.read(candidate, encoding="utf-8")
                        icon_name = parser.get("Desktop Entry", "Icon", fallback=None)
                    except (configparser.Error, OSError):
                        LOG.warning("Could not read desktop entry %s", candidate)
                    break
            if icon_name:
                break
        if not icon_name:
            icon_name = app_key
        icon_path = Path(icon_name).expanduser()
        candidates = [icon_path] if icon_path.is_absolute() else []
        if not icon_path.suffix:
            candidates.extend(
                Path(f"/usr/share/icons/hicolor/{size}/apps/{icon_name}.png")
                for size in ("256x256", "128x128", "64x64", "48x48", "32x32", "24x24")
            )
            candidates.extend(
                (Path("/usr/share/pixmaps") / f"{icon_name}{suffix}")
                for suffix in (".png", ".PNG")
            )
        for candidate in candidates:
            try:
                if candidate.is_file() and candidate.suffix.lower() == ".png" and candidate.stat().st_size <= 120_000:
                    encoded = base64.b64encode(candidate.read_bytes()).decode("ascii")
                    return f"data:image/png;base64,{encoded}"
            except OSError as error:
                LOG.warning("Could not read application icon %s: %s", candidate, error)
        return None

    def wayland_idle_seconds(self) -> float | None:
        desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        providers: list[tuple[str, str, str, bool]] = []
        if "gnome" in desktop:
            providers.append((
                "org.gnome.Mutter.IdleMonitor",
                "/org/gnome/Mutter/IdleMonitor/Core",
                "org.gnome.Mutter.IdleMonitor.GetIdletime",
                True,
            ))
        if "kde" in desktop or os.environ.get("KDE_SESSION_VERSION"):
            providers.append((
                "org.freedesktop.ScreenSaver",
                "/ScreenSaver",
                "org.freedesktop.ScreenSaver.GetSessionIdleTime",
                False,
            ))

        for destination, path, method, milliseconds in providers:
            if not shutil.which("gdbus"):
                break
            output = self.run([
                "gdbus", "call", "--session", "--dest", destination,
                "--object-path", path, "--method", method,
            ])
            if output is None:
                continue
            match = re.search(r"\((?:u?int(?:32|64)\s+)?(\d+),?\)", output)
            if not match:
                LOG.warning("Could not parse idle time returned by %s", destination)
                continue
            idle = int(match.group(1))
            return idle / 1000 if milliseconds else float(idle)
        return None

    def x11_idle_seconds(self) -> float | None:
        for command, args in (("xprintidle", []), ("xssstate", ["-i"])):
            if not shutil.which(command):
                continue
            output = self.run([command, *args])
            if output is None:
                continue
            try:
                return int(output) / 1000
            except ValueError:
                LOG.warning("Could not parse idle time returned by %s", command)
        return None

    def is_afk(self) -> bool:
        if not is_wayland_session():
            idle_seconds = self.x11_idle_seconds()
            if idle_seconds is not None:
                return idle_seconds >= self.afk_threshold
        else:
            idle_seconds = self.wayland_idle_seconds()
            if idle_seconds is not None:
                return idle_seconds >= self.afk_threshold

        session_id = os.environ.get("XDG_SESSION_ID")
        if session_id and shutil.which("loginctl"):
            idle_hint = self.run(["loginctl", "show-session", session_id, "-p", "IdleHint", "--value"])
            if idle_hint is not None:
                return idle_hint.lower() == "yes"
        if not self.afk_detection_warning_sent:
            LOG.warning(
                "No supported desktop idle-time source is available; install xprintidle or xssstate "
                "on X11, or use GNOME/KDE idle monitoring on Wayland. AFK time may be underreported."
            )
            self.afk_detection_warning_sent = True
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
                "display_name": self.current_display_name,
                "icon_url": self.current_icon_url,
            }
        )
        if not self.current_afk:
            self.local_usage[self.current_app] = self.local_usage.get(self.current_app, 0) + seconds
        self.current_started = now

    def enforce_limits(self, app_id: str | None, pid: int | None, window_id: str | None) -> None:
        if not app_id:
            return
        today = datetime.now().date().isoformat()
        usage = int(self.local_usage.get(app_id, 0))
        for tracker in self.config.get("trackers", []):
            if (
                tracker.get("kind", "app") != "app"
                or not tracker.get("enabled", True)
                or not tracker.get("category_enabled", True)
                or tracker["app_id"] != app_id
            ):
                continue
            used = int(tracker["used_seconds"]) + usage
            reminder_seconds = tracker.get("reminder_seconds")
            reminder_key = f"{today}:{tracker['id']}"
            if reminder_seconds and used >= int(reminder_seconds) and reminder_key not in self.reminders_sent:
                self.notify(
                    "App time reminder",
                    f"{tracker['name']}: {app_id} has reached {int(reminder_seconds) // 60} minutes today.",
                )
                self.reminders_sent.add(reminder_key)
            if used < int(tracker["daily_limit_seconds"]):
                continue
            self.show_overlay(f"{tracker['name']}: {app_id} reached its daily limit.")
            if not pid or not window_id or window_id in self.blocked_windows:
                continue
            try:
                if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
                    self.run(["hyprctl", "dispatch", "closewindow", f"address:{window_id}"])
                elif os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
                    self.run(["swaymsg", f"[con_id={window_id}]", "kill"])
                elif is_wayland_session() and shutil.which("kdotool"):
                    self.run(["kdotool", "windowclose", window_id])
                else:
                    os.kill(pid, signal.SIGTERM)
                self.blocked_windows.add(window_id)
                LOG.warning("Blocked %s after its %s minute daily limit", app_id, tracker["daily_limit_seconds"] // 60)
            except ProcessLookupError:
                LOG.info("App %s already exited when the limit was reached", app_id)
            except PermissionError as error:
                LOG.error("Cannot terminate %s (pid %d): %s", app_id, pid, error)

        for schedule in self.config.get("schedules", []):
            if app_id in schedule["app_ids"] and self.schedule_is_active(schedule):
                self.show_overlay(f"{app_id} is blocked during “{schedule['name']}”.")
                self.block_window(app_id, pid, window_id, schedule["name"])

    def show_overlay(self, detail: str) -> None:
        self.overlay_reason = detail
        if self.overlay_disabled:
            return
        try:
            if self.overlay is None:
                self.overlay = DesktopOverlay()
            self.overlay.show(detail)
        except ImportError as error:
            LOG.error("Could not display the full-screen blocking overlay: %s", error)
            self.overlay_disabled = True
        except self._tk_error_type() as error:
            LOG.error("Could not display the full-screen blocking overlay: %s", error)
            self.overlay_disabled = True

    @staticmethod
    def _tk_error_type() -> type[Exception]:
        try:
            import tkinter

            return tkinter.TclError
        except ImportError:
            return RuntimeError

    @staticmethod
    def schedule_is_active(schedule: dict[str, Any], now: datetime | None = None) -> bool:
        now = now or datetime.now().astimezone()
        start = datetime.strptime(schedule["start_time"], "%H:%M").time()
        end = datetime.strptime(schedule["end_time"], "%H:%M").time()
        days = {int(day) for day in schedule["days"]}
        current_time = now.time().replace(tzinfo=None)
        if start < end:
            return now.weekday() in days and start <= current_time < end
        if current_time >= start:
            return now.weekday() in days
        previous_day = (now.weekday() - 1) % 7
        return current_time < end and previous_day in days

    def block_window(self, app_id: str, pid: int | None, window_id: str | None, reason: str) -> None:
        if not pid or not window_id or window_id in self.blocked_windows:
            return
        try:
            if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
                self.run(["hyprctl", "dispatch", "closewindow", f"address:{window_id}"])
            elif os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
                self.run(["swaymsg", f"[con_id={window_id}]", "kill"])
            elif is_wayland_session() and shutil.which("kdotool"):
                self.run(["kdotool", "windowclose", window_id])
            else:
                os.kill(pid, signal.SIGTERM)
            self.blocked_windows.add(window_id)
            LOG.warning("Blocked %s during scheduled focus period: %s", app_id, reason)
        except ProcessLookupError:
            LOG.info("App %s already exited when scheduled blocking started", app_id)
        except PermissionError as error:
            LOG.error("Cannot close %s for schedule %s: %s", app_id, reason, error)

    @staticmethod
    def notify(title: str, body: str) -> None:
        notify_send = shutil.which("notify-send")
        if not notify_send:
            LOG.warning("Cannot show usage reminder: install libnotify-bin (notify-send)")
            return
        try:
            subprocess.run([notify_send, title, body], check=True, timeout=5)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
            LOG.error("Could not display usage reminder: %s", error)
    def run_forever(self) -> None:
        self.register()
        LOG.info("Tracking started for device %s", self.device_id)
        while True:
            now = datetime.now(timezone.utc)
            app_id, pid, window_id = self.focused_window()
            display_name = self.window_display_name(app_id, window_id)
            icon_url = self.application_icon_url(app_id) if app_id != self.current_app else self.current_icon_url
            afk = self.is_afk()
            if afk:
                app_id = AFK_APP_ID
                display_name = None
                icon_url = None
            if app_id != self.current_app or display_name != self.current_display_name or afk != self.current_afk:
                self.close_interval(now)
                self.current_app = app_id
                self.current_display_name = display_name
                self.current_icon_url = icon_url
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
            if self.overlay:
                try:
                    self.overlay.pump()
                except self._tk_error_type() as error:
                    LOG.error("Blocking overlay stopped: %s", error)
                    self.overlay = None
                    self.overlay_disabled = True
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
