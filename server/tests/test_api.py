import os
import sqlite3
from datetime import datetime, timezone

os.environ["TIMETRACK_ADMIN_TOKEN"] = "test-admin-token"
os.environ["TIMETRACK_PAIRING_TOKEN"] = "test-pairing-token"

from fastapi.testclient import TestClient

from app import main


ADMIN = {"X-Admin-Token": "test-admin-token"}
PAIRING_TOKEN = "test-pairing-token"


def register_device(client: TestClient, name: str, platform: str) -> dict[str, str]:
    response = client.post(
        "/api/devices/register",
        json={"name": name, "platform": platform, "pairing_token": PAIRING_TOKEN},
    )
    assert response.status_code == 200
    return response.json()


def test_tracker_is_device_scoped_and_afk_is_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        first = register_device(client, "phone", "android")
        second = register_device(client, "desktop", "linux-x11")
        first_auth = {"Authorization": f"Bearer {first['device_token']}"}
        second_auth = {"Authorization": f"Bearer {second['device_token']}"}

        tracker = client.post(
            "/api/admin/trackers",
            headers=ADMIN,
            json={
                "name": "Browser",
                "app_id": "firefox",
                "daily_limit_minutes": 30,
                "reminder_minutes": 20,
                "device_ids": [first["device_id"]],
            },
        )
        assert tracker.status_code == 201
        tracker_config = client.get("/api/client/config", headers=first_auth).json()
        assert len(tracker_config["trackers"]) == 1
        assert tracker_config["trackers"][0]["reminder_seconds"] == 1200
        assert client.get("/api/client/config", headers=second_auth).json()["trackers"] == []

        schedule = client.post(
            "/api/admin/schedules",
            headers=ADMIN,
            json={
                "name": "Focus time",
                "app_ids": ["youtube", "instagram"],
                "days": [0, 1, 2, 3, 4],
                "start_time": "22:00",
                "end_time": "07:00",
                "device_ids": [first["device_id"]],
            },
        )
        assert schedule.status_code == 201
        tracker_config = client.get("/api/client/config", headers=first_auth).json()
        assert tracker_config["schedules"] == [{
            "id": schedule.json()["id"],
            "name": "Focus time",
            "app_ids": ["youtube", "instagram"],
            "days": [0, 1, 2, 3, 4],
            "start_time": "22:00",
            "end_time": "07:00",
        }]
        assert client.get("/api/client/config", headers=second_auth).json()["schedules"] == []

        usage = client.post(
            "/api/usage",
            headers=first_auth,
            json={
                "records": [
                    {
                        "app_id": "firefox",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": 120,
                    },
                    {
                        "app_id": "__afk__",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": 180,
                        "is_afk": True,
                    },
                ]
            },
        )
        assert usage.json() == {"accepted": 2}
        config = client.get("/api/client/config", headers=first_auth).json()
        assert config["trackers"][0]["used_seconds"] == 120

        summary = {row["app_id"]: row for row in client.get("/api/admin/summary", headers=ADMIN).json()}
        assert summary["firefox"]["seconds"] == 120
        assert summary["__afk__"] == {
            "app_id": "__afk__",
            "display_name": "__afk__",
            "icon_url": None,
            "seconds": 0,
            "afk_seconds": 180,
        }
        history = client.get("/api/admin/history?days=7", headers=ADMIN).json()
        assert len(history["days"]) == 7
        assert history["total_active_seconds"] == 120
        assert history["total_afk_seconds"] == 180
        export = client.get("/api/admin/export.csv?days=7", headers=ADMIN)
        assert export.status_code == 200
        assert "text/csv" in export.headers["content-type"]
        assert "firefox" in export.text

        assert client.delete(
            f"/api/admin/schedules/{schedule.json()['id']}", headers=ADMIN
        ).status_code == 204


def test_admin_can_update_tracker_limit_and_device_assignment(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        first = register_device(client, "phone", "android")
        second = register_device(client, "desktop", "linux-wayland")
        tracker = client.post(
            "/api/admin/trackers",
            headers=ADMIN,
            json={
                "name": "Browser",
                "app_id": "firefox",
                "daily_limit_minutes": 30,
                "reminder_minutes": 20,
                "device_ids": [first["device_id"]],
            },
        )
        tracker_id = tracker.json()["id"]
        category = client.post(
            "/api/admin/categories",
            headers=ADMIN,
            json={"name": "Focus", "tracker_ids": [tracker_id]},
        )
        updated = client.put(
            f"/api/admin/trackers/{tracker_id}",
            headers=ADMIN,
            json={
                "name": "Work browser",
                "kind": "app",
                "app_id": "firefox",
                "daily_limit_minutes": 45,
                "reminder_minutes": None,
                "device_ids": [second["device_id"]],
            },
        )
        assert updated.status_code == 200
        assert updated.json() == {"id": tracker_id}
        tracker_list = client.get("/api/admin/trackers", headers=ADMIN).json()
        assert tracker_list[0]["name"] == "Work browser"
        assert tracker_list[0]["daily_limit_seconds"] == 2700
        assert tracker_list[0]["reminder_seconds"] is None
        assert tracker_list[0]["device_ids"] == [second["device_id"]]
        assert tracker_list[0]["category_id"] == category.json()["id"]
        assert client.get(
            "/api/client/config",
            headers={"Authorization": f"Bearer {first['device_token']}"},
        ).json()["trackers"] == []
        second_config = client.get(
            "/api/client/config",
            headers={"Authorization": f"Bearer {second['device_token']}"},
        ).json()
        assert second_config["trackers"][0]["daily_limit_seconds"] == 2700
        assert client.put(
            "/api/admin/trackers/missing",
            headers=ADMIN,
            json={
                "name": "Missing",
                "app_id": "missing",
                "daily_limit_minutes": 10,
                "device_ids": [second["device_id"]],
            },
        ).status_code == 404


def test_device_logs_stats_metadata_and_category_toggle(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        device = register_device(client, "Browser", "browser")
        auth = {"Authorization": f"Bearer {device['device_token']}"}
        tracker_ids = []
        for name, kind, app_id in (
            ("Firefox", "app", "firefox"),
            ("Example website", "website", "example.com"),
        ):
            response = client.post(
                "/api/admin/trackers",
                headers=ADMIN,
                json={
                    "name": name,
                    "kind": kind,
                    "app_id": app_id,
                    "daily_limit_minutes": 30,
                    "device_ids": [device["device_id"]],
                },
            )
            assert response.status_code == 201
            tracker_ids.append(response.json()["id"])

        category = client.post(
            "/api/admin/categories",
            headers=ADMIN,
            json={"name": "Focus blockers", "tracker_ids": tracker_ids},
        )
        assert category.status_code == 201
        category_id = category.json()["id"]
        listed_category = client.get("/api/admin/categories", headers=ADMIN).json()[0]
        assert set(listed_category["tracker_ids"]) == set(tracker_ids)

        config = client.get("/api/client/config", headers=auth).json()
        assert all(tracker["category_enabled"] is True for tracker in config["trackers"])
        disabled = client.patch(
            f"/api/admin/categories/{category_id}/enabled",
            headers=ADMIN,
            json={"enabled": False},
        )
        assert disabled.json() == {"enabled": False}
        config = client.get("/api/client/config", headers=auth).json()
        assert all(tracker["category_enabled"] is False for tracker in config["trackers"])

        metadata = client.post(
            "/api/metadata",
            headers=auth,
            json={
                "app_id": "firefox",
                "display_name": "Mozilla Firefox",
                "icon_url": "https://example.com/favicon.png",
            },
        )
        assert metadata.status_code == 204
        now = datetime.now(timezone.utc).isoformat()
        usage = client.post(
            "/api/usage",
            headers=auth,
            json={
                "records": [
                    {"app_id": "firefox", "started_at": now, "duration_seconds": 120},
                    {
                        "app_id": "__afk__",
                        "started_at": now,
                        "duration_seconds": 30,
                        "is_afk": True,
                    },
                ]
            },
        )
        assert usage.status_code == 200
        logs = client.get(f"/api/admin/devices/{device['device_id']}/logs", headers=ADMIN)
        assert logs.status_code == 200
        assert logs.json()[1]["display_name"] == "Mozilla Firefox"
        assert logs.json()[1]["icon_url"] == "https://example.com/favicon.png"
        website_metadata = client.post(
            "/api/metadata",
            headers=auth,
            json={
                "app_id": "website:example.com",
                "display_name": "Example Homepage",
                "icon_url": "https://example.com/favicon.png",
            },
        )
        assert website_metadata.status_code == 204
        website_tracker = next(
            tracker
            for tracker in client.get("/api/admin/trackers", headers=ADMIN).json()
            if tracker["kind"] == "website"
        )
        assert website_tracker["display_name"] == "Example Homepage"
        assert website_tracker["icon_url"] == "https://example.com/favicon.png"

        stats = client.get(f"/api/admin/devices/{device['device_id']}/stats?days=7", headers=ADMIN)
        assert stats.status_code == 200
        assert stats.json()["active_seconds"] == 120
        assert stats.json()["afk_seconds"] == 30
        assert stats.json()["session_count"] == 2
        firefox = next(app for app in stats.json()["apps"] if app["app_id"] == "firefox")
        assert firefox["display_name"] == "Mozilla Firefox"

        assert client.delete(f"/api/admin/categories/{category_id}", headers=ADMIN).status_code == 204
        assert all(
            tracker["category_id"] is None
            for tracker in client.get("/api/admin/trackers", headers=ADMIN).json()
        )


def test_metadata_rejects_non_http_icon_urls(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        device = register_device(client, "desktop", "linux")
        response = client.post(
            "/api/metadata",
            headers={"Authorization": f"Bearer {device['device_token']}"},
            json={"app_id": "editor", "display_name": "Editor", "icon_url": "javascript:alert(1)"},
        )
        assert response.status_code == 422


def test_website_tracker_counts_domain_and_subdomains(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        browser = register_device(client, "browser", "browser")
        auth = {"Authorization": f"Bearer {browser['device_token']}"}
        response = client.post(
            "/api/admin/trackers",
            headers=ADMIN,
            json={
                "name": "Social websites",
                "kind": "website",
                "app_id": "https://Example.COM/path",
                "daily_limit_minutes": 30,
                "device_ids": [browser["device_id"]],
            },
        )
        assert response.status_code == 201
        tracker = client.get("/api/admin/trackers", headers=ADMIN).json()[0]
        assert tracker["kind"] == "website"
        assert tracker["app_id"] == "example.com"

        client.post(
            "/api/usage",
            headers=auth,
            json={
                "records": [
                    {
                        "app_id": "website:example.com",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": 120,
                    },
                    {
                        "app_id": "website:video.example.com",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": 60,
                    },
                    {
                        "app_id": "website:notexample.com",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": 600,
                    },
                ]
            },
        )
        config = client.get("/api/client/config", headers=auth).json()
        assert config["trackers"][0]["kind"] == "website"
        assert config["trackers"][0]["used_seconds"] == 180


def test_website_tracker_rejects_invalid_hostnames(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        device = register_device(client, "browser", "browser")
        response = client.post(
            "/api/admin/trackers",
            headers=ADMIN,
            json={
                "name": "Invalid website",
                "kind": "website",
                "app_id": "bad_domain.com",
                "daily_limit_minutes": 30,
                "device_ids": [device["device_id"]],
            },
        )
        assert response.status_code == 422


def test_admin_can_delete_device_and_cascades_associated_data(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        device = register_device(client, "old desktop", "linux-wayland")
        auth = {"Authorization": f"Bearer {device['device_token']}"}
        tracker = client.post(
            "/api/admin/trackers",
            headers=ADMIN,
            json={
                "name": "Browser limit",
                "app_id": "firefox",
                "daily_limit_minutes": 30,
                "device_ids": [device["device_id"]],
            },
        )
        schedule = client.post(
            "/api/admin/schedules",
            headers=ADMIN,
            json={
                "name": "Focus",
                "app_ids": ["firefox"],
                "days": [0],
                "start_time": "09:00",
                "end_time": "10:00",
                "device_ids": [device["device_id"]],
            },
        )
        client.post(
            "/api/usage",
            headers=auth,
            json={
                "records": [
                    {
                        "app_id": "firefox",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": 60,
                    }
                ]
            },
        )

        assert client.delete(
            f"/api/admin/devices/{device['device_id']}", headers=ADMIN
        ).status_code == 204
        assert client.get("/api/admin/devices", headers=ADMIN).json() == []
        assert client.get("/api/admin/summary", headers=ADMIN).json() == []
        assert client.get("/api/admin/trackers", headers=ADMIN).json()[0]["device_ids"] == []
        assert client.get("/api/admin/schedules", headers=ADMIN).json()[0]["device_ids"] == []
        assert client.get("/api/client/config", headers=auth).status_code == 401
        assert client.delete(
            f"/api/admin/devices/{device['device_id']}", headers=ADMIN
        ).status_code == 404
        assert tracker.status_code == 201
        assert schedule.status_code == 201


def test_device_delete_requires_admin_token(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        device = register_device(client, "desktop", "linux-wayland")
        assert client.delete(f"/api/admin/devices/{device['device_id']}").status_code == 401
        assert len(client.get("/api/admin/devices", headers=ADMIN).json()) == 1


def test_admin_and_pairing_tokens_are_required(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        assert client.get("/api/admin/devices").status_code == 401
        response = client.post(
            "/api/devices/register",
            json={"name": "phone", "platform": "android", "pairing_token": "TATSÄCHLICHER_TOKEN_HIER_EINSETZEN"},
        )
        assert response.status_code == 401


def test_existing_database_gets_tracker_reminder_migration(tmp_path, monkeypatch):
    database = tmp_path / "legacy.db"
    with sqlite3.connect(database) as db:
        db.execute(
            """CREATE TABLE devices (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                platform TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                last_seen TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE usage_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                app_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                duration_seconds INTEGER NOT NULL CHECK(duration_seconds > 0),
                is_afk INTEGER NOT NULL DEFAULT 0 CHECK(is_afk IN (0, 1))
            )"""
        )
        db.execute(
            """CREATE TABLE trackers (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                app_id TEXT NOT NULL,
                daily_limit_seconds INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
    monkeypatch.setattr(main, "DATABASE", str(database))
    with TestClient(main.app):
        with sqlite3.connect(database) as db:
            tracker_columns = {row[1] for row in db.execute("PRAGMA table_info(trackers)")}
            session_columns = {row[1] for row in db.execute("PRAGMA table_info(usage_sessions)")}
    assert {"reminder_seconds", "kind", "category_id", "enabled"} <= tracker_columns
    assert {"display_name", "icon_url"} <= session_columns
