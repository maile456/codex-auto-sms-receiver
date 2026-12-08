"""Thread-safe SQLite (WAL) persistence backbone for accounts and runtime state.

Provides atomic row-level writes, automatic one-time migration from legacy JSON
files, and per-thread SQLite connections safe for Waitress + background workers.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SqliteStateDB:
    """Lightweight WAL-mode SQLite store with per-thread connections."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._local = threading.local()
        self._init_lock = threading.RLock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        self._local.conn = conn
        if not self._initialized:
            with self._init_lock:
                if not self._initialized:
                    self._init_schema(conn)
                    self._initialized = True
        return conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                codex_status TEXT NOT NULL DEFAULT '',
                phone_verified INTEGER NOT NULL DEFAULT 0,
                has_credential INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_accounts_email ON accounts(email);
            CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(codex_status);
            CREATE INDEX IF NOT EXISTS idx_accounts_phone ON accounts(phone_verified);

            CREATE TABLE IF NOT EXISTS kv_store (
                namespace TEXT NOT NULL,
                key TEXT NOT NULL,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (namespace, key)
            );
            """
        )

    def count_accounts(self) -> int:
        conn = self._connect()
        row = conn.execute("SELECT COUNT(*) AS c FROM accounts").fetchone()
        return int(row["c"]) if row else 0

    def load_all_accounts(self) -> dict[str, dict[str, Any]]:
        conn = self._connect()
        rows = conn.execute("SELECT id, payload_json FROM accounts").fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                parsed = json.loads(row["payload_json"])
                if isinstance(parsed, dict):
                    result[str(row["id"])] = parsed
            except (TypeError, ValueError):
                continue
        return result

    def replace_all_accounts(self, records: Mapping[str, Mapping[str, Any]]) -> None:
        conn = self._connect()
        rows_to_insert = []
        for account_id, rec in records.items():
            if not isinstance(rec, Mapping):
                continue
            rows_to_insert.append(
                (
                    str(account_id),
                    str(rec.get("email") or "").strip().casefold(),
                    str(rec.get("source") or ""),
                    str(rec.get("codex_status") or ""),
                    1 if rec.get("phone_verified") else 0,
                    1 if rec.get("credential_path") else 0,
                    str(rec.get("updated_at") or ""),
                    json.dumps(dict(rec), ensure_ascii=False, separators=(",", ":")),
                )
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing_ids = {
                str(r["id"])
                for r in conn.execute("SELECT id FROM accounts").fetchall()
            }
            new_ids = {r[0] for r in rows_to_insert}
            stale_ids = existing_ids - new_ids
            if stale_ids:
                conn.executemany(
                    "DELETE FROM accounts WHERE id = ?",
                    [(sid,) for sid in stale_ids],
                )
            if rows_to_insert:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO accounts
                        (id, email, source, codex_status, phone_verified, has_credential, updated_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def upsert_account(self, account_id: str, rec: Mapping[str, Any]) -> None:
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO accounts
                    (id, email, source, codex_status, phone_verified, has_credential, updated_at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(account_id),
                    str(rec.get("email") or "").strip().casefold(),
                    str(rec.get("source") or ""),
                    str(rec.get("codex_status") or ""),
                    1 if rec.get("phone_verified") else 0,
                    1 if rec.get("credential_path") else 0,
                    str(rec.get("updated_at") or ""),
                    json.dumps(dict(rec), ensure_ascii=False, separators=(",", ":")),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def delete_account(self, account_id: str) -> bool:
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute("DELETE FROM accounts WHERE id = ?", (str(account_id),))
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def kv_get(self, namespace: str, key: str, default: Any = None) -> Any:
        conn = self._connect()
        row = conn.execute(
            "SELECT value_json FROM kv_store WHERE namespace = ? AND key = ?",
            (str(namespace), str(key)),
        ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value_json"])
        except (TypeError, ValueError):
            return default

    def kv_set(self, namespace: str, key: str, value: Any) -> None:
        conn = self._connect()
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO kv_store (namespace, key, value_json, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (str(namespace), str(key), payload, _utc_now()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def backup_to(self, target_path: Path) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        src = self._connect()
        dst = sqlite3.connect(str(target_path))
        try:
            src.backup(dst)
        finally:
            dst.close()

    def close_thread_connection(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None
