"""SQLite persistence layer for jobs, notification channels, and run history."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.cron_utils import CronSchedule, slugify_name
from app.models import ChannelPayload, JobPayload


MAX_DETAILS_BYTES = 64_000
# Bulky free-text fields, trimmed (in this order of preference) when a details record is too large.
_TRIMMABLE_KEYS = ("body_excerpt", "body", "stdout", "stderr", "extracted", "headers")


def _encoded_size(value: Any) -> int:
    return len(json.dumps(value, default=str, ensure_ascii=False).encode("utf-8"))


def _trim_bulky(value: Any, limit: int) -> Any:
    """Copy of `value` with every trimmable text field cut to `limit` chars (header maps to `limit // 100` entries)."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in _TRIMMABLE_KEYS and isinstance(v, str):
                out[k] = v[:limit] + ("…[truncated]" if len(v) > limit else "")
            elif k == "headers" and isinstance(v, dict):
                out[k] = dict(list(v.items())[: max(5, limit // 100)])
            else:
                out[k] = _trim_bulky(v, limit)
        return out
    if isinstance(value, list):
        return [_trim_bulky(v, limit) for v in value]
    return value


def _scalars_only(value: Any) -> Any:
    """Keep the small identifying fields (statuses, URLs, exit codes) and drop all bulky text."""
    if isinstance(value, dict):
        return {
            k: _scalars_only(v)
            for k, v in value.items()
            if k not in _TRIMMABLE_KEYS and (not isinstance(v, str) or len(v) <= 500)
        }
    if isinstance(value, list):
        return [_scalars_only(v) for v in value[:50]]
    return value


def _dump_details(details: Optional[Dict[str, Any]]) -> str:
    """Serialize run details for storage within MAX_DETAILS_BYTES, trimming bulky text before dropping anything."""
    if not details:
        return "{}"
    candidate: Any = details
    for limit in (None, 4000, 1000, 200):
        if limit is not None:
            candidate = _trim_bulky(details, limit)
        if _encoded_size(candidate) <= MAX_DETAILS_BYTES:
            return json.dumps(candidate, default=str, ensure_ascii=False)
    fallback = {**_scalars_only(details), "truncated": True}
    if _encoded_size(fallback) <= MAX_DETAILS_BYTES:
        return json.dumps(fallback, default=str, ensure_ascii=False)
    return json.dumps({"truncated": True, "note": "run details exceeded storage limit"})


def _load_details(raw: Optional[str]) -> Dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SchedulerDB:
    """Thread-safe SQLite repository for scheduler state."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS channels (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    channel_type TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    is_default INTEGER NOT NULL DEFAULT 1,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    job_type TEXT NOT NULL,
                    cron_expr TEXT NOT NULL,
                    timezone TEXT NOT NULL DEFAULT 'UTC',
                    config_json TEXT NOT NULL DEFAULT '{}',
                    notify_on TEXT NOT NULL DEFAULT 'match',
                    notify_on_error INTEGER NOT NULL DEFAULT 0,
                    cooldown_minutes INTEGER NOT NULL DEFAULT 60,
                    channel_ids_json TEXT NOT NULL DEFAULT '[]',
                    message_title TEXT NOT NULL,
                    message_template TEXT NOT NULL,
                    publish_ha_entity INTEGER NOT NULL DEFAULT 1,
                    fire_ha_event INTEGER NOT NULL DEFAULT 1,
                    ha_event_name TEXT NOT NULL DEFAULT 'watchalert_triggered',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_run_at TEXT,
                    next_run_at TEXT,
                    last_status TEXT,
                    last_summary TEXT,
                    last_notified_at TEXT,
                    last_hash TEXT,
                    last_matched INTEGER
                );

                CREATE TABLE IF NOT EXISTS job_runs (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    matched INTEGER NOT NULL DEFAULT 0,
                    notified INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    output_excerpt TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_job_runs_job_started
                    ON job_runs(job_id, started_at DESC);
                """
            )
            # Safe additive column migrations for existing v1.0.0 databases
            existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "publish_ha_entity" not in existing_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN publish_ha_entity INTEGER NOT NULL DEFAULT 1")
            if "fire_ha_event" not in existing_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN fire_ha_event INTEGER NOT NULL DEFAULT 1")
            if "ha_event_name" not in existing_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN ha_event_name TEXT NOT NULL DEFAULT 'watchalert_triggered'")
            run_cols = {row["name"] for row in conn.execute("PRAGMA table_info(job_runs)").fetchall()}
            if "details" not in run_cols:
                conn.execute("ALTER TABLE job_runs ADD COLUMN details TEXT NOT NULL DEFAULT '{}'")

    def ensure_default_channel(self, default_service: str = "notify.notify") -> None:
        """Seed a default Home Assistant notify channel on fresh install."""
        with self._lock, self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
            if count == 0:
                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO channels (id, name, channel_type, enabled, is_default, config_json, created_at, updated_at)
                    VALUES (?, ?, ?, 1, 1, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        "Home Assistant Default Notify",
                        "ha_notify",
                        json.dumps({"service": default_service or "notify.notify"}),
                        now,
                        now,
                    ),
                )

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Dict[str, Any]:
        slug = slugify_name(row["name"])
        return {
            "id": row["id"],
            "slug": slug,
            "ha_binary_sensor": f"binary_sensor.watchalert_{slug}",
            "ha_sensor": f"sensor.watchalert_{slug}",
            "name": row["name"],
            "description": row["description"],
            "enabled": bool(row["enabled"]),
            "job_type": row["job_type"],
            "cron_expr": row["cron_expr"],
            "timezone": row["timezone"],
            "config": json.loads(row["config_json"] or "{}"),
            "notify_on": row["notify_on"],
            "notify_on_error": bool(row["notify_on_error"]),
            "cooldown_minutes": row["cooldown_minutes"],
            "channel_ids": json.loads(row["channel_ids_json"] or "[]"),
            "message_title": row["message_title"],
            "message_template": row["message_template"],
            "publish_ha_entity": bool(row["publish_ha_entity"]),
            "fire_ha_event": bool(row["fire_ha_event"]),
            "ha_event_name": row["ha_event_name"] or "watchalert_triggered",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_run_at": row["last_run_at"],
            "next_run_at": row["next_run_at"],
            "last_status": row["last_status"],
            "last_summary": row["last_summary"],
            "last_notified_at": row["last_notified_at"],
            "last_hash": row["last_hash"],
            "last_matched": None if row["last_matched"] is None else bool(row["last_matched"]),
        }

    @staticmethod
    def _row_to_channel(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "channel_type": row["channel_type"],
            "enabled": bool(row["enabled"]),
            "is_default": bool(row["is_default"]),
            "config": json.loads(row["config_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _compute_next_run(cron_expr: str, tz_name: str, enabled: bool) -> Optional[str]:
        if not enabled:
            return None
        sched = CronSchedule.parse(cron_expr)
        return sched.next_run_after(datetime.now(timezone.utc), tz_name).astimezone(timezone.utc).isoformat()

    # --- Jobs ---

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()
            return [self._row_to_job(r) for r in rows]

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def create_job(self, payload: JobPayload) -> Dict[str, Any]:
        job_id = str(uuid.uuid4())
        now = utc_now_iso()
        next_run = self._compute_next_run(payload.cron_expr, payload.timezone, payload.enabled)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    id, name, description, enabled, job_type, cron_expr, timezone,
                    config_json, notify_on, notify_on_error, cooldown_minutes,
                    channel_ids_json, message_title, message_template,
                    publish_ha_entity, fire_ha_event, ha_event_name,
                    created_at, updated_at, next_run_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    payload.name,
                    payload.description,
                    int(payload.enabled),
                    payload.job_type,
                    payload.cron_expr,
                    payload.timezone,
                    json.dumps(payload.config),
                    payload.notify_on,
                    int(payload.notify_on_error),
                    payload.cooldown_minutes,
                    json.dumps(payload.channel_ids),
                    payload.message_title,
                    payload.message_template,
                    int(payload.publish_ha_entity),
                    int(payload.fire_ha_event),
                    payload.ha_event_name,
                    now,
                    now,
                    next_run,
                ),
            )
        return self.get_job(job_id)  # type: ignore[return-value]

    def update_job(self, job_id: str, payload: JobPayload) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()
        next_run = self._compute_next_run(payload.cron_expr, payload.timezone, payload.enabled)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs SET
                    name = ?, description = ?, enabled = ?, job_type = ?,
                    cron_expr = ?, timezone = ?, config_json = ?, notify_on = ?,
                    notify_on_error = ?, cooldown_minutes = ?, channel_ids_json = ?,
                    message_title = ?, message_template = ?,
                    publish_ha_entity = ?, fire_ha_event = ?, ha_event_name = ?,
                    updated_at = ?, next_run_at = ?
                WHERE id = ?
                """,
                (
                    payload.name,
                    payload.description,
                    int(payload.enabled),
                    payload.job_type,
                    payload.cron_expr,
                    payload.timezone,
                    json.dumps(payload.config),
                    payload.notify_on,
                    int(payload.notify_on_error),
                    payload.cooldown_minutes,
                    json.dumps(payload.channel_ids),
                    payload.message_title,
                    payload.message_template,
                    int(payload.publish_ha_entity),
                    int(payload.fire_ha_event),
                    payload.ha_event_name,
                    now,
                    next_run,
                    job_id,
                ),
            )
            if cur.rowcount == 0:
                return None
        return self.get_job(job_id)

    def toggle_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.get_job(job_id)
        if not job:
            return None
        new_enabled = not job["enabled"]
        next_run = self._compute_next_run(job["cron_expr"], job["timezone"], new_enabled)
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET enabled = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
                (int(new_enabled), next_run, now, job_id),
            )
        return self.get_job(job_id)

    def delete_job(self, job_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            return cur.rowcount > 0

    def record_job_execution(
        self,
        job_id: str,
        started_at: str,
        finished_at: str,
        duration_ms: int,
        status: str,
        matched: bool,
        notified: bool,
        summary: str,
        output_excerpt: str,
        error: str,
        next_run_at: Optional[str],
        last_hash: Optional[str],
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        run_id = str(uuid.uuid4())
        details_json = _dump_details(details)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO job_runs (
                    id, job_id, started_at, finished_at, duration_ms,
                    status, matched, notified, summary, output_excerpt, error, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    job_id,
                    started_at,
                    finished_at,
                    duration_ms,
                    status,
                    int(matched),
                    int(notified),
                    summary,
                    output_excerpt[:4000],
                    error[:2000],
                    details_json,
                ),
            )
            if notified:
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_run_at = ?, next_run_at = ?, last_status = ?,
                        last_summary = ?, last_notified_at = ?, last_hash = ?, last_matched = ?
                    WHERE id = ?
                    """,
                    (finished_at, next_run_at, status, summary, finished_at, last_hash, int(matched), job_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE jobs SET
                        last_run_at = ?, next_run_at = ?, last_status = ?,
                        last_summary = ?, last_hash = ?, last_matched = ?
                    WHERE id = ?
                    """,
                    (finished_at, next_run_at, status, summary, last_hash, int(matched), job_id),
                )
            conn.execute(
                """
                DELETE FROM job_runs WHERE job_id = ? AND id NOT IN (
                    SELECT id FROM job_runs WHERE job_id = ? ORDER BY started_at DESC LIMIT 200
                )
                """,
                (job_id, job_id),
            )
        return {
            "id": run_id,
            "job_id": job_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": duration_ms,
            "status": status,
            "matched": matched,
            "notified": notified,
            "summary": summary,
            "output_excerpt": output_excerpt[:4000],
            "error": error[:2000],
            "details": json.loads(details_json),
            "has_details": details_json != "{}",
        }

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            r = conn.execute(
                """
                SELECT r.*, j.name AS job_name
                FROM job_runs r LEFT JOIN jobs j ON j.id = r.job_id
                WHERE r.id = ?
                """,
                (run_id,),
            ).fetchone()
        return self._run_row(r, include_details=True) if r else None

    @staticmethod
    def _run_row(r: sqlite3.Row, include_details: bool) -> Dict[str, Any]:
        row = {
            "id": r["id"],
            "job_id": r["job_id"],
            "job_name": r["job_name"],
            "started_at": r["started_at"],
            "finished_at": r["finished_at"],
            "duration_ms": r["duration_ms"],
            "status": r["status"],
            "matched": bool(r["matched"]),
            "notified": bool(r["notified"]),
            "summary": r["summary"],
            "output_excerpt": r["output_excerpt"],
            "error": r["error"],
            "has_details": (r["details"] or "{}") != "{}",
        }
        if include_details:
            row["details"] = _load_details(r["details"])
        return row

    def list_runs(
        self, job_id: Optional[str] = None, limit: int = 50, include_details: bool = False
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self._lock, self._connect() as conn:
            if job_id:
                rows = conn.execute(
                    """
                    SELECT r.*, j.name AS job_name
                    FROM job_runs r
                    LEFT JOIN jobs j ON j.id = r.job_id
                    WHERE r.job_id = ?
                    ORDER BY r.started_at DESC
                    LIMIT ?
                    """,
                    (job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT r.*, j.name AS job_name
                    FROM job_runs r
                    LEFT JOIN jobs j ON j.id = r.job_id
                    ORDER BY r.started_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._run_row(r, include_details) for r in rows]

    def delete_run(self, run_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM job_runs WHERE id = ?", (run_id,))
            return cur.rowcount > 0

    def clear_runs(self, job_id: Optional[str] = None) -> int:
        with self._lock, self._connect() as conn:
            if job_id:
                cur = conn.execute("DELETE FROM job_runs WHERE job_id = ?", (job_id,))
            else:
                cur = conn.execute("DELETE FROM job_runs")
            return cur.rowcount

    # --- Channels ---

    def list_channels(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM channels ORDER BY created_at ASC").fetchall()
            return [self._row_to_channel(r) for r in rows]

    def get_channel(self, channel_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
            return self._row_to_channel(row) if row else None

    def create_channel(self, payload: ChannelPayload) -> Dict[str, Any]:
        channel_id = str(uuid.uuid4())
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channels (id, name, channel_type, enabled, is_default, config_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    channel_id,
                    payload.name,
                    payload.channel_type,
                    int(payload.enabled),
                    int(payload.is_default),
                    json.dumps(payload.config),
                    now,
                    now,
                ),
            )
        return self.get_channel(channel_id)  # type: ignore[return-value]

    def update_channel(self, channel_id: str, payload: ChannelPayload) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE channels SET
                    name = ?, channel_type = ?, enabled = ?, is_default = ?, config_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    payload.name,
                    payload.channel_type,
                    int(payload.enabled),
                    int(payload.is_default),
                    json.dumps(payload.config),
                    now,
                    channel_id,
                ),
            )
            if cur.rowcount == 0:
                return None
        return self.get_channel(channel_id)

    def delete_channel(self, channel_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
            return cur.rowcount > 0
