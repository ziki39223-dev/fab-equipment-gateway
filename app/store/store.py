"""SQLite 存储：事件、告警、Recipe、设备状态。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

import aiosqlite

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,
    category TEXT NOT NULL,
    ceid INTEGER,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alarm_id TEXT UNIQUE NOT NULL,
    code TEXT NOT NULL,
    description TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT NOT NULL,
    acked_at TEXT,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS recipes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_id TEXT UNIQUE NOT NULL,
    params TEXT NOT NULL,
    ack_code INTEGER,
    status TEXT NOT NULL,
    downloaded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS device_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

ALARM_TRANSITIONS = {
    "ACTIVE": {"ACKNOWLEDGED"},
    "ACKNOWLEDGED": {"RESOLVED"},
    "RESOLVED": set(),
}


class Store:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None

    async def init(self) -> None:
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    # ---------- 状态键值 ----------

    async def set_state(self, key: str, value: str) -> None:
        await self._db.execute(
            """INSERT INTO device_state(key, value, updated_at) VALUES (?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (key, value, utc_now()),
        )
        await self._db.commit()

    async def get_state(self, key: str) -> Optional[str]:
        cur = await self._db.execute("SELECT value FROM device_state WHERE key=?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else None

    async def get_states(self) -> dict[str, str]:
        cur = await self._db.execute("SELECT key, value FROM device_state")
        rows = await cur.fetchall()
        return {row["key"]: row["value"] for row in rows}

    # ---------- 事件 ----------

    async def add_event(
        self, event_id: str, category: str, ceid: int, payload: dict[str, Any]
    ) -> bool:
        """写入事件；event_id 重复（断线补传）时幂等忽略。返回是否新写入。"""
        cur = await self._db.execute(
            "INSERT OR IGNORE INTO events(event_id, category, ceid, payload, created_at) VALUES (?,?,?,?,?)",
            (event_id, category, ceid, json.dumps(payload, ensure_ascii=False), utc_now()),
        )
        await self._db.commit()
        return cur.rowcount > 0

    async def list_events(
        self, limit: int = 100, category: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if category:
            cur = await self._db.execute(
                "SELECT * FROM events WHERE category=? ORDER BY id DESC LIMIT ?",
                (category, limit),
            )
        else:
            cur = await self._db.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            )
        rows = await cur.fetchall()
        return [
            {
                "id": row["id"],
                "event_id": row["event_id"],
                "category": row["category"],
                "ceid": row["ceid"],
                "fields": json.loads(row["payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ---------- 告警 ----------

    async def upsert_alarm(
        self, alarm_id: str, code: str, description: str, severity: str
    ) -> bool:
        cur = await self._db.execute(
            "INSERT OR IGNORE INTO alarms(alarm_id, code, description, severity, status, created_at) VALUES (?,?,?,?,?,?)",
            (alarm_id, code, description, severity, "ACTIVE", utc_now()),
        )
        await self._db.commit()
        return cur.rowcount > 0

    async def get_alarm(self, alarm_id: str) -> Optional[dict[str, Any]]:
        cur = await self._db.execute("SELECT * FROM alarms WHERE alarm_id=?", (alarm_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_alarms(
        self, status: Optional[str] = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        if status:
            cur = await self._db.execute(
                "SELECT * FROM alarms WHERE status=? ORDER BY id DESC LIMIT ?",
                (status, limit),
            )
        else:
            cur = await self._db.execute(
                "SELECT * FROM alarms ORDER BY id DESC LIMIT ?", (limit,)
            )
        return [dict(row) for row in await cur.fetchall()]

    async def update_alarm_status(self, alarm_id: str, status: str) -> Optional[dict[str, Any]]:
        """状态流转：ACTIVE -> ACKNOWLEDGED -> RESOLVED，非法流转抛 ValueError。"""
        current = await self.get_alarm(alarm_id)
        if current is None:
            return None
        if status not in ALARM_TRANSITIONS.get(current["status"], set()):
            raise ValueError(
                f"告警状态不允许从 {current['status']} 变更为 {status}"
            )
        now = utc_now()
        if status == "ACKNOWLEDGED":
            await self._db.execute(
                "UPDATE alarms SET status=?, acked_at=? WHERE alarm_id=?",
                (status, now, alarm_id),
            )
        elif status == "RESOLVED":
            await self._db.execute(
                "UPDATE alarms SET status=?, resolved_at=? WHERE alarm_id=?",
                (status, now, alarm_id),
            )
        await self._db.commit()
        return await self.get_alarm(alarm_id)

    # ---------- Recipe ----------

    async def save_recipe(
        self, recipe_id: str, params: dict[str, Any], ack_code: int, status: str
    ) -> dict[str, Any]:
        await self._db.execute(
            """INSERT INTO recipes(recipe_id, params, ack_code, status, downloaded_at) VALUES (?,?,?,?,?)
               ON CONFLICT(recipe_id) DO UPDATE SET
                   params=excluded.params, ack_code=excluded.ack_code,
                   status=excluded.status, downloaded_at=excluded.downloaded_at""",
            (recipe_id, json.dumps(params, ensure_ascii=False), ack_code, status, utc_now()),
        )
        await self._db.commit()
        cur = await self._db.execute(
            "SELECT * FROM recipes WHERE recipe_id=?", (recipe_id,)
        )
        row = await cur.fetchone()
        return self._recipe_row(row)

    @staticmethod
    def _recipe_row(row: aiosqlite.Row) -> dict[str, Any]:
        data = dict(row)
        data["params"] = json.loads(data["params"])
        return data

    async def list_recipes(self, limit: int = 100) -> list[dict[str, Any]]:
        cur = await self._db.execute(
            "SELECT * FROM recipes ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [self._recipe_row(row) for row in await cur.fetchall()]
