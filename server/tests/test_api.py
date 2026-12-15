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
        assert summary["__afk__"] == {"app_id": "__afk__", "seconds": 0, "afk_seconds": 180}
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
            columns = {row[1] for row in db.execute("PRAGMA table_info(trackers)")}
    assert {"reminder_seconds", "kind"} <= columns
