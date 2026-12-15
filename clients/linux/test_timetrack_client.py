import argparse
import json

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
