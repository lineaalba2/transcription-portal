"""Enhetligt databaslager: PostgreSQL 17 (produktion) + SQLite WAL (lokal dev/test).

All SQL skrivs med `%s`-platshållare och översätts automatiskt till `?` för SQLite.
Skrivtransaktioner på inspelningar serialiseras via `FOR UPDATE` i PostgreSQL och
`BEGIN IMMEDIATE` + Python-lås i SQLite för identisk MVCC-säkerhet.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import Settings

SCHEMA_DIR = Path(__file__).resolve().parent


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_uuid7() -> str:
    """Tidsordnad UUIDv7 (RFC 9562) för oföränderliga segment- och händelse-ID:n."""
    ms = int(time.time() * 1000)
    rand_bytes = os.urandom(10)
    b = bytearray(16)
    b[0:6] = ms.to_bytes(6, "big")
    b[6:16] = rand_bytes
    b[6] = (b[6] & 0x0F) | 0x70
    b[8] = (b[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(b)))


class CursorWrapper:
    def __init__(self, conn: Any, is_pg: bool) -> None:
        self._conn = conn
        self._is_pg = is_pg

    def _adapt_sql(self, sql: str) -> str:
        if self._is_pg:
            return sql
        # Konvertera PG-platshållare %s -> ? samt strippa PG-låsklausuler för SQLite
        out = sql.replace("FOR UPDATE SKIP LOCKED", "").replace("FOR UPDATE", "")
        out = out.replace('COLLATE "C"', "COLLATE BINARY")
        return out.replace("%s", "?")

    @property
    def is_postgres(self) -> bool:
        return self._is_pg

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        q = self._adapt_sql(sql)
        if self._is_pg:
            cur = self._conn.cursor()
            cur.execute(q, params)
            return cur
        return self._conn.execute(q, params)

    def fetchone(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> dict[str, Any] | None:
        cur = self.execute(sql, params)
        row = cur.fetchone()
        if row is None:
            return None
        if self._is_pg:
            cols = [d.name for d in cur.description]
            return {c: _norm_val(v) for c, v in zip(cols, row)}
        return {k: _norm_val(row[k]) for k in row.keys()}

    def fetchall(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
        cur = self.execute(sql, params)
        rows = cur.fetchall()
        if not rows:
            return []
        if self._is_pg:
            cols = [d.name for d in cur.description]
            return [{c: _norm_val(v) for c, v in zip(cols, r)} for r in rows]
        return [{k: _norm_val(r[k]) for k in r.keys()} for r in rows]


def _norm_val(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return v


class Database:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.is_pg = settings.is_postgres
        self._sqlite_lock = threading.RLock()
        self._sqlite_path: Path | None = None
        if not self.is_pg:
            raw = settings.database_url
            if raw.startswith("sqlite:///"):
                self._sqlite_path = Path(raw[len("sqlite:///") :])
            else:
                self._sqlite_path = Path(raw)
            self._sqlite_path.parent.mkdir(parents=True, exist_ok=True)

    def _connect_sqlite(self) -> sqlite3.Connection:
        assert self._sqlite_path is not None
        conn = sqlite3.connect(str(self._sqlite_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    def _connect_pg(self) -> Any:
        import psycopg

        return psycopg.connect(self.settings.database_url, autocommit=False)

    def init_schema(self) -> None:
        if self.is_pg:
            sql = (SCHEMA_DIR / "schema_pg.sql").read_text(encoding="utf-8")
            with self._connect_pg() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql)
                conn.commit()
        else:
            sql = (SCHEMA_DIR / "schema_sqlite.sql").read_text(encoding="utf-8")
            with self._sqlite_lock:
                conn = self._connect_sqlite()
                try:
                    conn.executescript(sql)
                finally:
                    conn.close()

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[CursorWrapper]:
        if self.is_pg:
            conn = self._connect_pg()
            try:
                cur = CursorWrapper(conn, is_pg=True)
                yield cur
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        else:
            with self._sqlite_lock:
                conn = self._connect_sqlite()
                try:
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    cur = CursorWrapper(conn, is_pg=False)
                    yield cur
                    conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()
