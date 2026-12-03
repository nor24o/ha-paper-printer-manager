"""Async SQLite persistence for print jobs, history, settings, and activity log."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Async SQLite repository."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._init_schema()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def _init_schema(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS print_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cups_job_id INTEGER UNIQUE,
                title TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'unknown',
                origin_user TEXT NOT NULL DEFAULT '',
                origin_host TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                status_message TEXT NOT NULL DEFAULT '',
                copies INTEGER NOT NULL DEFAULT 1,
                sides TEXT NOT NULL DEFAULT 'one-sided',
                media TEXT NOT NULL DEFAULT 'iso_a4_210x297mm',
                pages INTEGER,
                file_size INTEGER,
                document_format TEXT NOT NULL DEFAULT 'application/pdf',
                archive_path TEXT,
                original_filename TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_print_jobs_status ON print_jobs(status);
            CREATE INDEX IF NOT EXISTS idx_print_jobs_created ON print_jobs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_print_jobs_cups_id ON print_jobs(cups_job_id);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                message TEXT NOT NULL,
                details TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_log(created_at DESC);
            """
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    async def get_setting(self, key: str, default: Any = None) -> Any:
        cursor = await self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cursor.fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    async def set_setting(self, key: str, value: Any) -> None:
        now = utc_now_iso()
        serialized = json.dumps(value)
        await self.conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, serialized, now),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Activity log
    # ------------------------------------------------------------------
    async def log_activity(self, category: str, message: str, details: dict[str, Any] | None = None) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            "INSERT INTO activity_log (category, message, details, created_at) VALUES (?, ?, ?, ?)",
            (category, message, json.dumps(details) if details else None, now),
        )
        # Keep activity log bounded to last 500 entries
        await self.conn.execute(
            """
            DELETE FROM activity_log
            WHERE id NOT IN (SELECT id FROM activity_log ORDER BY id DESC LIMIT 500)
            """
        )
        await self.conn.commit()

    async def get_activity(self, limit: int = 50) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            if item.get("details"):
                try:
                    item["details"] = json.loads(item["details"])
                except json.JSONDecodeError:
                    pass
            result.append(item)
        return result

    # ------------------------------------------------------------------
    # Print jobs CRUD & sync
    # ------------------------------------------------------------------
    async def create_job(
        self,
        *,
        title: str,
        source: str,
        origin_user: str = "",
        origin_host: str = "",
        status: str = "pending",
        status_message: str = "",
        copies: int = 1,
        sides: str = "one-sided",
        media: str = "iso_a4_210x297mm",
        pages: int | None = None,
        file_size: int | None = None,
        document_format: str = "application/pdf",
        archive_path: str | None = None,
        original_filename: str | None = None,
        cups_job_id: int | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        created = created_at or now
        completed = now if status in {"completed", "canceled", "aborted", "failed"} else None
        cursor = await self.conn.execute(
            """
            INSERT INTO print_jobs (
                cups_job_id, title, source, origin_user, origin_host,
                status, status_message, copies, sides, media, pages,
                file_size, document_format, archive_path, original_filename,
                created_at, completed_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cups_job_id,
                title,
                source,
                origin_user,
                origin_host,
                status,
                status_message,
                max(1, int(copies)),
                sides,
                media,
                pages,
                file_size,
                document_format,
                archive_path,
                original_filename,
                created,
                completed,
                now,
            ),
        )
        await self.conn.commit()
        return await self.get_job(int(cursor.lastrowid))  # type: ignore[return-value]

    async def get_job(self, job_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute("SELECT * FROM print_jobs WHERE id = ?", (job_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_job_by_cups_id(self, cups_job_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute("SELECT * FROM print_jobs WHERE cups_job_id = ?", (cups_job_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def update_job(self, job_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "cups_job_id",
            "title",
            "source",
            "origin_user",
            "origin_host",
            "status",
            "status_message",
            "copies",
            "sides",
            "media",
            "pages",
            "file_size",
            "document_format",
            "archive_path",
            "original_filename",
            "completed_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return await self.get_job(job_id)

        now = utc_now_iso()
        updates["updated_at"] = now
        if (
            updates.get("status") in {"completed", "canceled", "aborted", "failed"}
            and "completed_at" not in updates
        ):
            existing = await self.get_job(job_id)
            if existing and not existing.get("completed_at"):
                updates["completed_at"] = now

        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [job_id]
        await self.conn.execute(f"UPDATE print_jobs SET {set_clause} WHERE id = ?", params)
        await self.conn.commit()
        return await self.get_job(job_id)

    async def delete_job(self, job_id: int) -> dict[str, Any] | None:
        job = await self.get_job(job_id)
        if not job:
            return None
        await self.conn.execute("DELETE FROM print_jobs WHERE id = ?", (job_id,))
        await self.conn.commit()
        return job

    async def list_jobs(
        self,
        *,
        status: str | None = None,
        active_only: bool = False,
        search: str | None = None,
        source: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where_parts: list[str] = []
        params: list[Any] = []

        if active_only:
            where_parts.append("status IN ('pending', 'held', 'printing')")
        elif status and status != "all":
            where_parts.append("status = ?")
            params.append(status)

        if source and source != "all":
            where_parts.append("source = ?")
            params.append(source)

        if search:
            q = f"%{search.strip()}%"
            where_parts.append(
                "(title LIKE ? OR origin_user LIKE ? OR origin_host LIKE ? OR original_filename LIKE ?)"
            )
            params.extend([q, q, q, q])

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

        count_cur = await self.conn.execute(f"SELECT COUNT(*) AS cnt FROM print_jobs {where_sql}", params)
        total = int((await count_cur.fetchone())["cnt"])

        query = f"""
            SELECT * FROM print_jobs
            {where_sql}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
        """
        cur = await self.conn.execute(query, params + [limit, offset])
        rows = [dict(r) for r in await cur.fetchall()]
        return rows, total

    async def get_latest_job(self) -> dict[str, Any] | None:
        cur = await self.conn.execute("SELECT * FROM print_jobs ORDER BY id DESC LIMIT 1")
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_stats(self, archive_dir: Path | None = None) -> dict[str, Any]:
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        week_start = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()

        cur = await self.conn.execute(
            """
            SELECT
                COUNT(*) AS total_jobs,
                SUM(CASE WHEN status IN ('pending', 'held', 'printing') THEN 1 ELSE 0 END) AS active_jobs,
                SUM(CASE WHEN status = 'held' THEN 1 ELSE 0 END) AS held_jobs,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_jobs,
                SUM(CASE WHEN status IN ('canceled', 'aborted', 'failed') THEN 1 ELSE 0 END) AS failed_jobs,
                COALESCE(SUM(CASE WHEN status = 'completed' THEN COALESCE(pages, 1) * COALESCE(copies, 1) ELSE 0 END), 0) AS total_pages_tracked,
                COALESCE(SUM(CASE WHEN status = 'completed' AND created_at >= ? THEN COALESCE(pages, 1) * COALESCE(copies, 1) ELSE 0 END), 0) AS pages_today,
                COALESCE(SUM(CASE WHEN status = 'completed' AND created_at >= ? THEN COALESCE(pages, 1) * COALESCE(copies, 1) ELSE 0 END), 0) AS pages_last_7_days
            FROM print_jobs
            """,
            (today_start, week_start),
        )
        row = dict(await cur.fetchone())

        src_cur = await self.conn.execute(
            "SELECT source, COUNT(*) AS count FROM print_jobs GROUP BY source ORDER BY count DESC"
        )
        by_source = {r["source"]: int(r["count"]) for r in await src_cur.fetchall()}

        archive_count = 0
        archive_bytes = 0
        if archive_dir and archive_dir.exists():
            for p in archive_dir.iterdir():
                if p.is_file():
                    archive_count += 1
                    try:
                        archive_bytes += p.stat().st_size
                    except OSError:
                        pass

        return {
            "total_jobs": int(row["total_jobs"] or 0),
            "active_jobs": int(row["active_jobs"] or 0),
            "held_jobs": int(row["held_jobs"] or 0),
            "completed_jobs": int(row["completed_jobs"] or 0),
            "failed_jobs": int(row["failed_jobs"] or 0),
            "total_pages_tracked": int(row["total_pages_tracked"] or 0),
            "pages_today": int(row["pages_today"] or 0),
            "pages_last_7_days": int(row["pages_last_7_days"] or 0),
            "by_source": by_source,
            "archive_files": archive_count,
            "archive_bytes": archive_bytes,
        }

    async def prune_archives(self, archive_dir: Path, max_jobs: int, max_mb: int) -> int:
        """Delete oldest archived files exceeding retention count or size limits (metadata stays in DB)."""
        if not archive_dir.exists():
            return 0
        cur = await self.conn.execute(
            "SELECT id, archive_path FROM print_jobs WHERE archive_path IS NOT NULL ORDER BY id DESC"
        )
        rows = [dict(r) for r in await cur.fetchall()]

        max_bytes = max(1, max_mb) * 1024 * 1024
        kept = 0
        total_bytes = 0
        removed = 0

        for row in rows:
            rel = row["archive_path"]
            fpath = archive_dir / rel
            if not fpath.exists():
                await self.conn.execute("UPDATE print_jobs SET archive_path = NULL WHERE id = ?", (row["id"],))
                continue
            try:
                size = fpath.stat().st_size
            except OSError:
                size = 0

            if kept < max_jobs and (total_bytes + size) <= max_bytes:
                kept += 1
                total_bytes += size
            else:
                try:
                    fpath.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Failed to prune archive file %s: %s", fpath, exc)
                await self.conn.execute("UPDATE print_jobs SET archive_path = NULL WHERE id = ?", (row["id"],))
                removed += 1

        if removed:
            await self.conn.commit()
        return removed
