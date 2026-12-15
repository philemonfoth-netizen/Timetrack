import argparse
import json
from datetime import datetime

from timetrack_client import Client, parse_hyprland_window, parse_sway_window


def test_parse_hyprland_active_window():
    assert parse_hyprland_window(json.dumps({
        "class": "Firefox",
        "pid": 1234,
        "address": "0xabc",
    })) == ("firefox", 1234, "0xabc")


def test_parse_sway_active_window():
    tree = {
        "nodes": [{
            "nodes": [{
                "id": 19,
                "focused": True,
                "app_id": "org.example.Editor",
                "pid": 4321,
                "nodes": [],
                "floating_nodes": [],
            }],
            "floating_nodes": [],
        }],
        "floating_nodes": [],
    }
    assert parse_sway_window(json.dumps(tree)) == ("org.example.editor", 4321, "19")


def test_parse_sway_xwayland_class():
    tree = {
        "focused": True,
        "id": 6,
        "window_properties": {"class": "Gimp"},
        "pid": 48,
        "nodes": [],
        "floating_nodes": [],
    }
    assert parse_sway_window(json.dumps(tree)) == ("gimp", 48, "6")


def test_malformed_compositor_output_is_ignored():
    assert parse_hyprland_window("{") == (None, None, None)
    assert parse_sway_window("{") == (None, None, None)


def test_wayland_session_uses_wayland_backend(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "sway")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/swaymsg" if command == "swaymsg" else None)
    monkeypatch.setattr(client, "run", lambda command: json.dumps({
        "focused": True, "id": 9, "app_id": "org.example.App", "pid": 51,
        "nodes": [], "floating_nodes": [],
    }))
    assert client.focused_window() == ("org.example.app", 51, "9")


def test_kde_session_uses_kdotool(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("KDE_SESSION_VERSION", "6")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/kdotool" if command == "kdotool" else None)
    commands = {
        ("kdotool", "getactivewindow"): "window-42",
        ("kdotool", "getwindowclassname", "window-42"): "Firefox",
        ("kdotool", "getwindowpid", "window-42"): "1024",
    }
    monkeypatch.setattr(client, "run", lambda command: commands.get(tuple(command)))
    assert client.focused_window() == ("firefox", 1024, "window-42")


def test_wayland_afk_uses_session_idle_hint(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_SESSION_ID", "3")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/loginctl" if command == "loginctl" else None)
    calls = []

    def run(command):
        calls.append(command)
        return "yes"

    monkeypatch.setattr(client, "run", run)
    assert client.is_afk()
    assert calls == [["loginctl", "show-session", "3", "-p", "IdleHint", "--value"]]


def test_x11_idle_time_counts_mouse_and_keyboard_activity(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/xprintidle" if command == "xprintidle" else None)
    outputs = iter(("299000", "300000"))
    monkeypatch.setattr(client, "run", lambda command: next(outputs))

    assert not client.is_afk()
    assert client.is_afk()


def test_xssstate_is_used_when_xprintidle_is_missing(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/xssstate" if command == "xssstate" else None)
    calls = []

    def run(command):
        calls.append(command)
        return "300001"

    monkeypatch.setattr(client, "run", run)
    assert client.is_afk()
    assert calls == [["xssstate", "-i"]]


def test_gnome_wayland_afk_uses_idle_milliseconds_and_configured_threshold(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/gdbus" if command == "gdbus" else None)
    calls = []

    def run(command):
        calls.append(command)
        return "(uint64 300001,)"

    monkeypatch.setattr(client, "run", run)
    assert client.is_afk()
    assert calls == [[
        "gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
        "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
        "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime",
    ]]


def test_kde_wayland_afk_respects_configured_idle_threshold(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/gdbus" if command == "gdbus" else None)
    monkeypatch.setattr(client, "run", lambda command: "(uint32 299,)")
    assert not client.is_afk()


def test_focus_schedule_handles_normal_and_overnight_windows():
    weekday_evening = {"days": [0], "start_time": "22:00", "end_time": "23:00"}
    assert Client.schedule_is_active(weekday_evening, datetime(2026, 12, 14, 22, 30))
    assert not Client.schedule_is_active(weekday_evening, datetime(2026, 12, 14, 23, 0))
    overnight = {"days": [0], "start_time": "22:00", "end_time": "07:00"}
    assert Client.schedule_is_active(overnight, datetime(2026, 12, 14, 23, 0))
    assert Client.schedule_is_active(overnight, datetime(2026, 12, 15, 6, 59))
    assert not Client.schedule_is_active(overnight, datetime(2026, 12, 15, 7, 0))


def test_tracker_reminder_fires_once_at_usage_threshold(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    notifications = []
    client.notify = lambda title, body: notifications.append((title, body))
    client.config = {"trackers": [{
        "id": "tracker-1",
        "name": "Browser",
        "app_id": "firefox",
        "used_seconds": 600,
        "daily_limit_seconds": 3600,
        "reminder_seconds": 600,
    }], "schedules": []}
    client.enforce_limits("firefox", None, None)
    client.enforce_limits("firefox", None, None)
    assert len(notifications) == 1


def test_website_trackers_are_not_treated_as_app_limits(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    overlays = []
    client.show_overlay = overlays.append
    client.config = {"trackers": [{
        "id": "website-tracker",
        "name": "Example",
        "kind": "website",
        "app_id": "example.com",
        "used_seconds": 3600,
        "daily_limit_seconds": 3600,
    }], "schedules": []}

    client.enforce_limits("example.com", 123, "window-1")

    assert overlays == []


def test_app_limits_can_be_disabled_by_category(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    overlays = []
    client.show_overlay = overlays.append
    client.config = {"trackers": [{
        "id": "tracker-1",
        "name": "Browser",
        "kind": "app",
        "app_id": "firefox",
        "used_seconds": 3600,
        "daily_limit_seconds": 3600,
        "enabled": True,
        "category_enabled": False,
    }], "schedules": []}

    client.enforce_limits("firefox", 123, "window-1")

    assert overlays == []


def test_window_title_is_used_for_usage_label(monkeypatch, tmp_path):
    client = Client(argparse.Namespace(
        server="http://localhost:8000",
        name="desktop",
        pairing_token=None,
        device_token=None,
        token_file=str(tmp_path / "token"),
        afk_minutes=5,
        interval=2,
    ))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("KDE_SESSION_VERSION", "6")
    monkeypatch.setattr("shutil.which", lambda command: "/usr/bin/kdotool" if command == "kdotool" else None)
    monkeypatch.setattr(client, "run", lambda command: "Project plan — Mozilla Firefox")

    assert client.window_display_name("firefox", "window-id") == "Project plan — Mozilla Firefox"
