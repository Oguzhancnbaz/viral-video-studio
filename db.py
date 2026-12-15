"""SQLite persistence layer for Viral Video Stüdyosu."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

import auth
import config


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Database:
    """Thread-safe SQLite wrapper using WAL mode for concurrent reads and writes."""

    def __init__(self, db_path: str | os.PathLike[str] | None = None) -> None:
        self.db_path = str(db_path or config.DB_PATH)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()
            self._bootstrap_defaults()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                ip TEXT,
                user_agent TEXT
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                stage TEXT NOT NULL,
                progress INTEGER NOT NULL DEFAULT 0,
                user_prompt TEXT DEFAULT '',
                aspect_ratio TEXT NOT NULL DEFAULT '9:16',
                voice TEXT NOT NULL DEFAULT 'tr-TR-AhmetNeural',
                language TEXT NOT NULL DEFAULT 'tr',
                mode TEXT NOT NULL DEFAULT 'auto',
                source_filename TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_thumb TEXT DEFAULT '',
                source_meta_json TEXT DEFAULT '{}',
                analysis_json TEXT DEFAULT '{}',
                script_json TEXT DEFAULT '{}',
                output_path TEXT DEFAULT '',
                output_thumb TEXT DEFAULT '',
                output_meta_json TEXT DEFAULT '{}',
                error_message TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS job_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'info',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs(job_id, id ASC);
            """
        )
        self._conn.commit()

    def _bootstrap_defaults(self) -> None:
        now = utc_now_iso()
        if not self.get_setting("password_hash"):
            env_pass = os.getenv("PANEL_PASSWORD", "").strip()
            if env_pass:
                raw_password = env_pass
            else:
                alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
                suffix = "".join(secrets.choice(alphabet) for _ in range(8))
                raw_password = f"Viral-{suffix}"
            self.set_setting("password_hash", auth.hash_password(raw_password))
            try:
                config.INITIAL_PASSWORD_PATH.parent.mkdir(parents=True, exist_ok=True)
                config.INITIAL_PASSWORD_PATH.write_text(
                    f"Viral Video Stüdyosu Başlangıç Şifresi: {raw_password}\n",
                    encoding="utf-8",
                )
            except OSError:
                pass

        defaults = {
            "gemini_api_key": os.getenv("GEMINI_API_KEY", "").strip(),
            "gemini_model": config.DEFAULT_GEMINI_MODEL,
            "use_ai_images": "true",
            "video_engine": "auto",
            "veo_model": "veo-2.0-generate-001",
            "session_secret": secrets.token_hex(32),
        }
        for key, value in defaults.items():
            if self.get_setting(key) is None:
                self._conn.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                    (key, value, now),
                )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── Settings ─────────────────────────────────────────────────────────────

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            self._conn.commit()

    def get_public_settings(self) -> dict[str, Any]:
        api_key = self.get_setting("gemini_api_key", "") or ""
        masked = ""
        if api_key:
            masked = f"{api_key[:6]}...{api_key[-4:]}" if len(api_key) > 12 else "***"
        return {
            "has_gemini_key": bool(api_key),
            "gemini_key_masked": masked,
            "gemini_model": self.get_setting("gemini_model", config.DEFAULT_GEMINI_MODEL),
            "use_ai_images": (self.get_setting("use_ai_images", "true") == "true"),
            "video_engine": self.get_setting("video_engine", "auto") or "auto",
            "veo_model": self.get_setting("veo_model", "veo-2.0-generate-001") or "veo-2.0-generate-001",
        }

    # ── Sessions ─────────────────────────────────────────────────────────────

    def create_session(self, ip: str, user_agent: str, ttl_seconds: int | None = None) -> str:
        token = secrets.token_urlsafe(32)
        ttl = ttl_seconds or config.SESSION_TTL_SECONDS
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        exp_dt = now_dt + timedelta(seconds=ttl)
        with self._lock:
            self._conn.execute(
                "DELETE FROM sessions WHERE expires_at <= ?", (now_dt.isoformat(),)
            )
            self._conn.execute(
                "INSERT INTO sessions(token, created_at, expires_at, ip, user_agent) VALUES (?, ?, ?, ?, ?)",
                (token, now_dt.isoformat(), exp_dt.isoformat(), ip[:100], user_agent[:250]),
            )
            self._conn.commit()
        return token

    def validate_session(self, token: str) -> bool:
        if not token:
            return False
        now_iso = utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM sessions WHERE token = ?", (token,)
            ).fetchone()
            if row is None:
                return False
            if str(row["expires_at"]) <= now_iso:
                self._conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                self._conn.commit()
                return False
            return True

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            self._conn.commit()

    def clear_all_sessions(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sessions")
            self._conn.commit()

    # ── Jobs & Logs ──────────────────────────────────────────────────────────

    @staticmethod
    def _parse_json(raw: str | None) -> Any:
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return {}

    def _row_to_job(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["source_meta"] = self._parse_json(d.pop("source_meta_json", "{}"))
        d["analysis"] = self._parse_json(d.pop("analysis_json", "{}"))
        d["script"] = self._parse_json(d.pop("script_json", "{}"))
        d["output_meta"] = self._parse_json(d.pop("output_meta_json", "{}"))
        d["has_output"] = bool(d.get("output_path") and os.path.isfile(d["output_path"]))
        d["has_source"] = bool(d.get("source_path") and os.path.isfile(d["source_path"]))
        return d

    def create_job(self, job: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs(
                    id, title, status, stage, progress, user_prompt, aspect_ratio,
                    voice, language, mode, source_filename, source_path, source_thumb,
                    source_meta_json, analysis_json, script_json, output_path, output_thumb,
                    output_meta_json, error_message, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["id"],
                    job["title"],
                    job.get("status", "queued"),
                    job.get("stage", "upload"),
                    int(job.get("progress", 5)),
                    job.get("user_prompt", ""),
                    job.get("aspect_ratio", config.DEFAULT_ASPECT_RATIO),
                    job.get("voice", config.DEFAULT_VOICE),
                    job.get("language", config.DEFAULT_LANGUAGE),
                    job.get("mode", "auto"),
                    job["source_filename"],
                    job["source_path"],
                    job.get("source_thumb", ""),
                    json.dumps(job.get("source_meta", {}), ensure_ascii=False),
                    json.dumps(job.get("analysis", {}), ensure_ascii=False),
                    json.dumps(job.get("script", {}), ensure_ascii=False),
                    job.get("output_path", ""),
                    job.get("output_thumb", ""),
                    json.dumps(job.get("output_meta", {}), ensure_ascii=False),
                    job.get("error_message", ""),
                    now,
                    now,
                    "",
                ),
            )
            self._conn.commit()
        return self.get_job(job["id"])  # type: ignore[return-value]

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_job(job_id)
        json_map = {
            "source_meta": "source_meta_json",
            "analysis": "analysis_json",
            "script": "script_json",
            "output_meta": "output_meta_json",
        }
        columns: list[str] = []
        values: list[Any] = []
        for k, v in fields.items():
            if k in json_map:
                columns.append(f"{json_map[k]} = ?")
                values.append(json.dumps(v, ensure_ascii=False))
            else:
                columns.append(f"{k} = ?")
                values.append(v)
        columns.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(job_id)

        with self._lock:
            self._conn.execute(
                f"UPDATE jobs SET {', '.join(columns)} WHERE id = ?",
                values,
            )
            self._conn.commit()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row is not None else None

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._row_to_job(r) for r in rows]

    def get_recent_concepts(self, exclude_job_id: str = "", limit: int = 30) -> list[dict[str, str]]:
        """Return prior produced video concepts so new generations never repeat them."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, title, analysis_json, script_json
                FROM jobs
                WHERE id != ? AND (script_json != '{}' OR analysis_json != '{}')
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (exclude_job_id, limit),
            ).fetchall()
        concepts: list[dict[str, str]] = []
        for r in rows:
            sc = self._parse_json(r["script_json"])
            an = self._parse_json(r["analysis_json"])
            if not sc and not an:
                continue
            title = str(sc.get("title") or r["title"] or "").strip()
            sub_topic = str(sc.get("sub_topic") or "").strip()
            hook = str(sc.get("hook_text") or "").strip()
            exact_subject = str(an.get("exact_subject") or "").strip()
            if title or sub_topic or hook:
                concepts.append(
                    {
                        "title": title,
                        "sub_topic": sub_topic,
                        "hook_text": hook,
                        "exact_subject": exact_subject,
                    }
                )
        return concepts

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def add_log(self, job_id: str, stage: str, message: str, level: str = "info") -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO job_logs(job_id, stage, level, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (job_id, stage, level, message, now),
            )
            self._conn.commit()
            log_id = cur.lastrowid
        return {
            "id": log_id,
            "job_id": job_id,
            "stage": stage,
            "level": level,
            "message": message,
            "created_at": now,
        }

    def get_logs(self, job_id: str, limit: int = 300) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_logs WHERE job_id = ? ORDER BY id ASC LIMIT ?",
                (job_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def recover_stale_jobs(self) -> list[str]:
        """Re-queue any jobs interrupted mid-flight by an unexpected crash/reboot."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM jobs WHERE status IN ('queued', 'processing') ORDER BY created_at ASC"
            ).fetchall()
            requeue_ids = [str(r["id"]) for r in rows]
            if requeue_ids:
                now = utc_now_iso()
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'queued',
                        error_message = '',
                        updated_at = ?
                    WHERE status IN ('queued', 'processing')
                    """,
                    (now,),
                )
                self._conn.commit()
        for jid in requeue_ids:
            self.add_log(jid, "upload", "Sunucu yeniden başlatıldığı için işlem otomatik kuyruğa alındı.", "warn")
        return requeue_ids
