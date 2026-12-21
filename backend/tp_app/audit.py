"""Manipuleringsskyddad (tamper-evident) audit-loggning (SEC-D018 / SEC-D019)."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .db import CursorWrapper, new_uuid7, utcnow_iso


def compute_event_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{prev_hash}|{canonical}".encode("utf-8")).hexdigest()


def log_security_event(
    cur: CursorWrapper,
    *,
    action: str,
    actor_id: str | None = None,
    actor_name: str | None = None,
    case_id: str | None = None,
    recording_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> str:
    """Skriv en hash-kedjad säkerhetshändelse (läsning, ljudström, export, ACL/jäv, 403)."""
    if cur.is_postgres:
        # Serialisera hash-kedjan över samtidiga PostgreSQL-transaktioner (förhindrar MVCC-förgrening)
        cur.execute("SELECT pg_advisory_xact_lock(7192837465)")
    last = cur.fetchone(
        "SELECT event_hash FROM security_audit_events ORDER BY created_at DESC, id DESC LIMIT 1"
    )
    prev_hash = last["event_hash"] if last else "GENESIS"
    eid = new_uuid7()
    now = utcnow_iso()
    detail_str = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)
    ev_hash = compute_event_hash(
        prev_hash,
        {
            "id": eid,
            "case_id": case_id,
            "recording_id": recording_id,
            "actor_id": actor_id,
            "action": action,
            "detail": detail_str,
            "created_at": now,
        },
    )
    cur.execute(
        """
        INSERT INTO security_audit_events
            (id, case_id, recording_id, actor_id, actor_name, action, detail_json, prev_hash, event_hash, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (eid, case_id, recording_id, actor_id, actor_name, action, detail_str, prev_hash, ev_hash, now),
    )
    return eid
