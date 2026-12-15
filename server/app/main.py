from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, AsyncIterator, Iterator
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Response, status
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
                daily_limit_seconds INTEGER NOT NULL CHECK(daily_limit_seconds > 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tracker_devices (
                tracker_id TEXT NOT NULL REFERENCES trackers(id) ON DELETE CASCADE,
                device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                PRIMARY KEY (tracker_id, device_id)
            );
            CREATE INDEX IF NOT EXISTS usage_sessions_device_date
                ON usage_sessions(device_id, started_at);
            """
        )


def require_admin(
    x_admin_token: Annotated[str | None, Header()] = None,
) -> None:
    if not x_admin_token or not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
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
    app_id: str = Field(min_length=1, max_length=255)
    daily_limit_minutes: int = Field(gt=0, le=1440)
    device_ids: list[str] = Field(min_length=1)

    @field_validator("device_ids")
    @classmethod
    def device_ids_must_be_unique(cls, device_ids: list[str]) -> list[str]:
        if len(device_ids) != len(set(device_ids)):
            raise ValueError("device_ids must not contain duplicates")
        return device_ids


def usage_for_app(db: sqlite3.Connection, app_id: str, device_ids: list[str]) -> int:
    placeholders = ",".join("?" for _ in device_ids)
    utc_day = datetime.now(timezone.utc).date().isoformat()
    result = db.execute(
        f"""SELECT COALESCE(SUM(duration_seconds), 0) AS seconds
            FROM usage_sessions
            WHERE app_id = ? AND is_afk = 0 AND started_at >= ?
              AND device_id IN ({placeholders})""",
        [app_id, f"{utc_day}T00:00:00+00:00", *device_ids],
    ).fetchone()
    return int(result["seconds"])


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.post("/api/devices/register")
def register_device(payload: RegisterDevice) -> dict[str, str]:
    if not secrets.compare_digest(payload.pairing_token, PAIRING_TOKEN):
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
            """SELECT t.id, t.name, t.app_id, t.daily_limit_seconds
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
                    "app_id": tracker["app_id"],
                    "daily_limit_seconds": tracker["daily_limit_seconds"],
                    "used_seconds": usage_for_app(db, tracker["app_id"], assigned),
                }
            )
    return {"device_id": device_id, "trackers": result}


@app.get("/api/admin/devices", dependencies=[Depends(require_admin)])
def list_devices() -> list[dict[str, object]]:
    with connect() as db:
        devices = db.execute(
            "SELECT id, name, platform, created_at, last_seen FROM devices ORDER BY created_at"
        ).fetchall()
    return [dict(device) for device in devices]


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


@app.get("/api/admin/trackers", dependencies=[Depends(require_admin)])
def list_trackers() -> list[dict[str, object]]:
    with connect() as db:
        trackers = db.execute(
            "SELECT id, name, app_id, daily_limit_seconds FROM trackers ORDER BY name"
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
        known_devices = {
            row["id"]
            for row in db.execute(
                f"SELECT id FROM devices WHERE id IN ({','.join('?' for _ in payload.device_ids)})",
                payload.device_ids,
            ).fetchall()
        }
        if known_devices != set(payload.device_ids):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown device selected")
        db.execute(
            "INSERT INTO trackers(id, name, app_id, daily_limit_seconds, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                tracker_id,
                payload.name.strip(),
                payload.app_id.strip(),
                payload.daily_limit_minutes * 60,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        db.executemany(
            "INSERT INTO tracker_devices(tracker_id, device_id) VALUES (?, ?)",
            [(tracker_id, device_id) for device_id in payload.device_ids],
        )
    return {"id": tracker_id}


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
