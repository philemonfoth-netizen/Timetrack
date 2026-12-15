from __future__ import annotations

import hashlib
import csv
import io
import json
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Iterator
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

BASE_DIR = Path(__file__).resolve().parent
DATABASE = os.environ.get("TIMETRACK_DATABASE", "timetrack.db")
ADMIN_TOKEN = os.environ.get("TIMETRACK_ADMIN_TOKEN", "")
PAIRING_TOKEN = os.environ.get("TIMETRACK_PAIRING_TOKEN", "")

if not ADMIN_TOKEN or not PAIRING_TOKEN:
    raise RuntimeError("TIMETRACK_ADMIN_TOKEN and TIMETRACK_PAIRING_TOKEN must be set")

@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    initialize_database()
    yield


app = FastAPI(title="Timetrack", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(DATABASE, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database() -> None:
    Path(DATABASE).parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                platform TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS usage_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                app_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                duration_seconds INTEGER NOT NULL CHECK(duration_seconds > 0),
                is_afk INTEGER NOT NULL DEFAULT 0 CHECK(is_afk IN (0, 1))
            );
            CREATE TABLE IF NOT EXISTS trackers (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                app_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'app' CHECK(kind IN ('app', 'website')),
                daily_limit_seconds INTEGER NOT NULL CHECK(daily_limit_seconds > 0),
                reminder_seconds INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tracker_devices (
                tracker_id TEXT NOT NULL REFERENCES trackers(id) ON DELETE CASCADE,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                PRIMARY KEY (tracker_id, device_id)
            );
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                app_ids_json TEXT NOT NULL,
                days_json TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS schedule_devices (
                schedule_id TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                PRIMARY KEY (schedule_id, device_id)
            );
            CREATE INDEX IF NOT EXISTS usage_sessions_device_date
                ON usage_sessions(device_id, started_at);
            """
        )
        tracker_columns = {row["name"] for row in db.execute("PRAGMA table_info(trackers)")}
        if "reminder_seconds" not in tracker_columns:
            db.execute("ALTER TABLE trackers ADD COLUMN reminder_seconds INTEGER")
        if "kind" not in tracker_columns:
            db.execute("ALTER TABLE trackers ADD COLUMN kind TEXT NOT NULL DEFAULT 'app'")


def require_admin(
    x_admin_token: Annotated[str | None, Header()] = None,
) -> None:
    if not x_admin_token or not secrets.compare_digest(
        x_admin_token.encode("utf-8"), ADMIN_TOKEN.encode("utf-8")
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid admin token")


def require_device(
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Device token required")
    token_hash = hashlib.sha256(authorization[7:].encode()).hexdigest()
    with connect() as db:
        device = db.execute("SELECT id FROM devices WHERE token_hash = ?", (token_hash,)).fetchone()
        if device is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid device token")
        db.execute(
            "UPDATE devices SET last_seen = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), device["id"]),
        )
    return str(device["id"])


class RegisterDevice(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    platform: str = Field(min_length=1, max_length=40)
    pairing_token: str = Field(min_length=1)


class UsageRecord(BaseModel):
    app_id: str = Field(min_length=1, max_length=255)
    started_at: datetime
    duration_seconds: int = Field(gt=0, le=86400)
    is_afk: bool = False

    @field_validator("started_at")
    @classmethod
    def timestamp_must_include_timezone(cls, started_at: datetime) -> datetime:
        if started_at.tzinfo is None or started_at.utcoffset() is None:
            raise ValueError("started_at must include a timezone")
        return started_at


class UsageBatch(BaseModel):
    records: list[UsageRecord] = Field(max_length=100)


class TrackerInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["app", "website"] = "app"
    app_id: str = Field(min_length=1, max_length=255)
    daily_limit_minutes: int = Field(gt=0, le=1440)
    reminder_minutes: int | None = Field(default=None, gt=0, le=1440)
    device_ids: list[str] = Field(min_length=1)

    @field_validator("device_ids")
    @classmethod
    def device_ids_must_be_unique(cls, device_ids: list[str]) -> list[str]:
        if len(device_ids) != len(set(device_ids)):
            raise ValueError("device_ids must not contain duplicates")
        return device_ids

    @field_validator("app_id")
    @classmethod
    def normalize_tracker_subject(cls, app_id: str, info: Any) -> str:
        if info.data.get("kind") != "website":
            return app_id.strip()
        value = app_id.strip()
        parsed = urlsplit(value if "://" in value else f"//{value}")
        hostname = (parsed.hostname or "").rstrip(".").lower()
        if not hostname or any(char.isspace() for char in hostname):
            raise ValueError("Enter a valid website hostname, for example example.com")
        try:
            hostname = hostname.encode("idna").decode("ascii")
        except UnicodeError as error:
            raise ValueError("Website hostname is invalid") from error
        labels = hostname.split(".")
        if len(labels) < 2 or any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            or not all(char.isalnum() or char == "-" for char in label)
            for label in labels
        ):
            raise ValueError("Enter a valid website hostname, for example example.com")
        return hostname


class ScheduleInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    app_ids: list[str] = Field(min_length=1, max_length=50)
    days: list[int] = Field(min_length=1, max_length=7)
    start_time: time
    end_time: time
    device_ids: list[str] = Field(min_length=1, max_length=100)

    @field_validator("app_ids")
    @classmethod
    def app_ids_must_be_unique(cls, app_ids: list[str]) -> list[str]:
        cleaned = [app_id.strip().lower() for app_id in app_ids]
        if any(not app_id for app_id in cleaned) or len(cleaned) != len(set(cleaned)):
            raise ValueError("app_ids must be non-empty and unique")
        return cleaned

    @field_validator("days")
    @classmethod
    def days_must_be_unique_and_valid(cls, days: list[int]) -> list[int]:
        if len(days) != len(set(days)) or any(day < 0 or day > 6 for day in days):
            raise ValueError("days must be unique weekdays from 0 (Monday) to 6 (Sunday)")
        return days

    @field_validator("device_ids")
    @classmethod
    def schedule_devices_must_be_unique(cls, device_ids: list[str]) -> list[str]:
        if len(device_ids) != len(set(device_ids)):
            raise ValueError("device_ids must not contain duplicates")
        return device_ids

    @field_validator("end_time")
    @classmethod
    def schedule_must_have_duration(cls, end_time: time, info: Any) -> time:
        start_time = info.data.get("start_time")
        if start_time is not None and end_time == start_time:
            raise ValueError("start_time and end_time cannot be equal")
        return end_time


def usage_for_app(
    db: sqlite3.Connection,
    app_id: str,
    device_ids: list[str],
    kind: str = "app",
) -> int:
    placeholders = ",".join("?" for _ in device_ids)
    utc_day = datetime.now(timezone.utc).date().isoformat()
    app_match = "app_id = ?"
    query_args: list[object] = [f"website:{app_id}"] if kind == "website" else [app_id]
    if kind == "website":
        app_match = "(app_id = ? OR app_id LIKE ?)"
        query_args.append(f"website:%.{app_id}")
    result = db.execute(
        f"""SELECT COALESCE(SUM(duration_seconds), 0) AS seconds
            FROM usage_sessions
            WHERE {app_match} AND is_afk = 0 AND started_at >= ?
              AND device_id IN ({placeholders})""",
        [*query_args, f"{utc_day}T00:00:00+00:00", *device_ids],
    ).fetchone()
    return int(result["seconds"])


def valid_device_ids(db: sqlite3.Connection, device_ids: list[str]) -> set[str]:
    if not device_ids:
        return set()
    placeholders = ",".join("?" for _ in device_ids)
    return {
        row["id"]
        for row in db.execute(
            f"SELECT id FROM devices WHERE id IN ({placeholders})",
            device_ids,
        ).fetchall()
    }


def list_device_schedules(db: sqlite3.Connection, device_id: str) -> list[dict[str, object]]:
    rows = db.execute(
        """SELECT s.* FROM schedules s
           JOIN schedule_devices sd ON sd.schedule_id = s.id
           WHERE sd.device_id = ? AND s.enabled = 1""",
        (device_id,),
    ).fetchall()
    return [
        {
            "id": row["id"],
            "name": row["name"],
            "app_ids": json.loads(row["app_ids_json"]),
            "days": json.loads(row["days_json"]),
            "start_time": row["start_time"],
            "end_time": row["end_time"],
        }
        for row in rows
    ]


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.post("/api/devices/register")
def register_device(payload: RegisterDevice) -> dict[str, str]:
    if not secrets.compare_digest(
        payload.pairing_token.encode("utf-8"), PAIRING_TOKEN.encode("utf-8")
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid pairing token")
    device_id = str(uuid4())
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).isoformat()
    with connect() as db:
        db.execute(
            """INSERT INTO devices(id, name, platform, token_hash, created_at, last_seen)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (device_id, payload.name.strip(), payload.platform, hashlib.sha256(token.encode()).hexdigest(), now, now),
        )
    return {"device_id": device_id, "device_token": token}


@app.post("/api/usage")
def add_usage(payload: UsageBatch, device_id: Annotated[str, Depends(require_device)]) -> dict[str, int]:
    if payload.records:
        with connect() as db:
            db.executemany(
                """INSERT INTO usage_sessions(device_id, app_id, started_at, duration_seconds, is_afk)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (
                        device_id,
                        record.app_id,
                        record.started_at.astimezone(timezone.utc).isoformat(),
                        record.duration_seconds,
                        int(record.is_afk),
                    )
                    for record in payload.records
                ],
            )
    return {"accepted": len(payload.records)}


@app.get("/api/client/config")
def client_config(device_id: Annotated[str, Depends(require_device)]) -> dict[str, object]:
    with connect() as db:
        trackers = db.execute(
            """SELECT t.id, t.name, t.kind, t.app_id, t.daily_limit_seconds, t.reminder_seconds
               FROM trackers t
               JOIN tracker_devices td ON td.tracker_id = t.id
               WHERE td.device_id = ?""",
            (device_id,),
        ).fetchall()
        result = []
        for tracker in trackers:
            assigned = [
                row["device_id"]
                for row in db.execute(
                    "SELECT device_id FROM tracker_devices WHERE tracker_id = ?",
                    (tracker["id"],),
                ).fetchall()
            ]
            result.append(
                {
                    "id": tracker["id"],
                    "name": tracker["name"],
                    "kind": tracker["kind"],
                    "app_id": tracker["app_id"],
                    "daily_limit_seconds": tracker["daily_limit_seconds"],
                    "reminder_seconds": tracker["reminder_seconds"],
                    "used_seconds": usage_for_app(db, tracker["app_id"], assigned, tracker["kind"]),
                }
            )
        schedules = list_device_schedules(db, device_id)
    return {"device_id": device_id, "trackers": result, "schedules": schedules}


@app.get("/api/admin/devices", dependencies=[Depends(require_admin)])
def list_devices() -> list[dict[str, object]]:
    with connect() as db:
        devices = db.execute(
            "SELECT id, name, platform, created_at, last_seen FROM devices ORDER BY created_at"
        ).fetchall()
    return [dict(device) for device in devices]


@app.delete(
    "/api/admin/devices/{device_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    response_model=None,
    dependencies=[Depends(require_admin)],
)
def delete_device(device_id: str) -> Response:
    with connect() as db:
        cursor = db.execute("DELETE FROM devices WHERE id = ?", (device_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/api/admin/summary", dependencies=[Depends(require_admin)])
def summary() -> list[dict[str, object]]:
    utc_day = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        rows = db.execute(
            """SELECT u.app_id,
                      SUM(CASE WHEN u.is_afk = 0 THEN u.duration_seconds ELSE 0 END) AS seconds,
                      SUM(CASE WHEN u.is_afk = 1 THEN u.duration_seconds ELSE 0 END) AS afk_seconds
               FROM usage_sessions u
               WHERE u.started_at >= ?
               GROUP BY u.app_id ORDER BY seconds DESC""",
            (f"{utc_day}T00:00:00+00:00",),
        ).fetchall()
    return [dict(row) for row in rows]


@app.get("/api/admin/history", dependencies=[Depends(require_admin)])
def usage_history(days: Annotated[int, Query(ge=1, le=90)] = 7) -> dict[str, object]:
    today = datetime.now(timezone.utc).date()
    start_day = today - timedelta(days=days - 1)
    start_at = datetime.combine(start_day, time.min, timezone.utc).isoformat()
    end_at = datetime.combine(today + timedelta(days=1), time.min, timezone.utc).isoformat()
    with connect() as db:
        daily_rows = db.execute(
            """SELECT substr(started_at, 1, 10) AS day,
                      SUM(CASE WHEN is_afk = 0 THEN duration_seconds ELSE 0 END) AS active_seconds,
                      SUM(CASE WHEN is_afk = 1 THEN duration_seconds ELSE 0 END) AS afk_seconds
               FROM usage_sessions
               WHERE started_at >= ? AND started_at < ?
               GROUP BY substr(started_at, 1, 10) ORDER BY day""",
            (start_at, end_at),
        ).fetchall()
        app_rows = db.execute(
            """SELECT app_id,
                      SUM(CASE WHEN is_afk = 0 THEN duration_seconds ELSE 0 END) AS active_seconds,
                      SUM(CASE WHEN is_afk = 1 THEN duration_seconds ELSE 0 END) AS afk_seconds
               FROM usage_sessions
               WHERE started_at >= ? AND started_at < ?
               GROUP BY app_id ORDER BY active_seconds DESC""",
            (start_at, end_at),
        ).fetchall()
    daily = {row["day"]: dict(row) for row in daily_rows}
    days_result = []
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        row = daily.get(day.isoformat(), {})
        days_result.append(
            {
                "day": day.isoformat(),
                "active_seconds": int(row.get("active_seconds", 0)),
                "afk_seconds": int(row.get("afk_seconds", 0)),
            }
        )
    return {
        "days": days_result,
        "apps": [dict(row) for row in app_rows],
        "total_active_seconds": sum(day["active_seconds"] for day in days_result),
        "total_afk_seconds": sum(day["afk_seconds"] for day in days_result),
    }


@app.get("/api/admin/export.csv", dependencies=[Depends(require_admin)])
def export_usage(days: Annotated[int, Query(ge=1, le=365)] = 30) -> Response:
    end_day = datetime.now(timezone.utc).date() + timedelta(days=1)
    start_day = end_day - timedelta(days=days)
    with connect() as db:
        rows = db.execute(
            """SELECT u.started_at, d.name AS device, u.app_id, u.duration_seconds, u.is_afk
               FROM usage_sessions u JOIN devices d ON d.id = u.device_id
               WHERE u.started_at >= ? AND u.started_at < ?
               ORDER BY u.started_at, d.name, u.app_id""",
            (
                datetime.combine(start_day, time.min, timezone.utc).isoformat(),
                datetime.combine(end_day, time.min, timezone.utc).isoformat(),
            ),
        ).fetchall()
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["started_at_utc", "device", "app_id", "duration_seconds", "is_afk"])
    for row in rows:
        device_name = str(row["device"])
        app_id = str(row["app_id"])
        if device_name.startswith(("=", "+", "-", "@")):
            device_name = "'" + device_name
        if app_id.startswith(("=", "+", "-", "@")):
            app_id = "'" + app_id
        writer.writerow(
            [row["started_at"], device_name, app_id, row["duration_seconds"], bool(row["is_afk"])]
        )
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="timetrack-{days}-days.csv"'},
    )


@app.get("/api/admin/trackers", dependencies=[Depends(require_admin)])
def list_trackers() -> list[dict[str, object]]:
    with connect() as db:
        trackers = db.execute(
            "SELECT id, name, kind, app_id, daily_limit_seconds, reminder_seconds FROM trackers ORDER BY name"
        ).fetchall()
        result = []
        for tracker in trackers:
            devices = db.execute(
                "SELECT device_id FROM tracker_devices WHERE tracker_id = ?",
                (tracker["id"],),
            ).fetchall()
            result.append({**dict(tracker), "device_ids": [device["device_id"] for device in devices]})
    return result


@app.post("/api/admin/trackers", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_admin)])
def create_tracker(payload: TrackerInput) -> dict[str, str]:
    tracker_id = str(uuid4())
    with connect() as db:
        known_devices = valid_device_ids(db, payload.device_ids)
        if known_devices != set(payload.device_ids):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown device selected")
        db.execute(
            """INSERT INTO trackers(
                   id, name, kind, app_id, daily_limit_seconds, reminder_seconds, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                tracker_id,
                payload.name.strip(),
                payload.kind,
                payload.app_id.strip(),
                payload.daily_limit_minutes * 60,
                payload.reminder_minutes * 60 if payload.reminder_minutes else None,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        db.executemany(
            "INSERT INTO tracker_devices(tracker_id, device_id) VALUES (?, ?)",
            [(tracker_id, device_id) for device_id in payload.device_ids],
        )
    return {"id": tracker_id}


@app.get("/api/admin/schedules", dependencies=[Depends(require_admin)])
def list_schedules() -> list[dict[str, object]]:
    with connect() as db:
        rows = db.execute("SELECT * FROM schedules ORDER BY created_at DESC").fetchall()
        result = []
        for row in rows:
            devices = db.execute(
                "SELECT device_id FROM schedule_devices WHERE schedule_id = ?",
                (row["id"],),
            ).fetchall()
            result.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "app_ids": json.loads(row["app_ids_json"]),
                    "days": json.loads(row["days_json"]),
                    "start_time": row["start_time"],
                    "end_time": row["end_time"],
                    "enabled": bool(row["enabled"]),
                    "device_ids": [device["device_id"] for device in devices],
                }
            )
    return result


@app.post(
    "/api/admin/schedules",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
def create_schedule(payload: ScheduleInput) -> dict[str, str]:
    schedule_id = str(uuid4())
    with connect() as db:
        if valid_device_ids(db, payload.device_ids) != set(payload.device_ids):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown device selected")
        db.execute(
            """INSERT INTO schedules(
                   id, name, app_ids_json, days_json, start_time, end_time, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                schedule_id,
                payload.name.strip(),
                json.dumps(payload.app_ids),
                json.dumps(sorted(payload.days)),
                payload.start_time.strftime("%H:%M"),
                payload.end_time.strftime("%H:%M"),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        db.executemany(
            "INSERT INTO schedule_devices(schedule_id, device_id) VALUES (?, ?)",
            [(schedule_id, device_id) for device_id in payload.device_ids],
        )
    return {"id": schedule_id}


@app.delete(
    "/api/admin/schedules/{schedule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    response_model=None,
    dependencies=[Depends(require_admin)],
)
def delete_schedule(schedule_id: str) -> Response:
    with connect() as db:
        cursor = db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.delete(
    "/api/admin/trackers/{tracker_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    response_model=None,
    dependencies=[Depends(require_admin)],
)
def delete_tracker(tracker_id: str) -> Response:
    with connect() as db:
        cursor = db.execute("DELETE FROM trackers WHERE id = ?", (tracker_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tracker not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
