import os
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
                "device_ids": [first["device_id"]],
            },
        )
        assert tracker.status_code == 201
        assert len(client.get("/api/client/config", headers=first_auth).json()["trackers"]) == 1
        assert client.get("/api/client/config", headers=second_auth).json()["trackers"] == []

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


def test_admin_and_pairing_tokens_are_required(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "timetrack.db"))
    with TestClient(main.app) as client:
        assert client.get("/api/admin/devices").status_code == 401
        response = client.post(
            "/api/devices/register",
            json={"name": "phone", "platform": "android", "pairing_token": "wrong"},
        )
        assert response.status_code == 401
