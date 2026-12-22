"""Atomär kommandomotor för realtidssamredigering, konflikthantering och kompenserande Ångra.

Samtliga mutationer på en inspelning:
  1. Serialiseras via `SELECT rev, last_event_hash FROM recordings WHERE id = %s FOR UPDATE`.
  2. Är idempotenta via `client_op_id` (`UNIQUE (recording_id, client_op_id)`).
  3. Använder oföränderliga UUIDv7-ID:n, ASCII base-62 `order_key` och soft-delete tombstones.
  4. Skriver en hash-kedjad, append-only händelse till `transcript_events` (Undo skapar en
     ny kompenserande händelse, raderar aldrig historik).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from .audit import compute_event_hash
from .db import CursorWrapper, new_uuid7, utcnow_iso
from .fractional import key_between


def _conflict(code: str, message: str, extra: dict[str, Any] | None = None) -> None:
    detail: dict[str, Any] = {"code": code, "message": message}
    if extra:
        detail.update(extra)
    raise HTTPException(status_code=409, detail=detail)


def _active_leases(cur: CursorWrapper, recording_id: str) -> dict[str, dict[str, Any]]:
    now = utcnow_iso()
    rows = cur.fetchall(
        "SELECT segment_id, user_id, user_name, expires_at FROM segment_leases WHERE recording_id = %s AND expires_at > %s",
        (recording_id, now),
    )
    return {r["segment_id"]: r for r in rows}


def _fetch_active_segment(cur: CursorWrapper, recording_id: str, seg_id: str) -> dict[str, Any]:
    seg = cur.fetchone(
        "SELECT * FROM segments WHERE recording_id = %s AND id = %s",
        (recording_id, seg_id),
    )
    if not seg:
        raise HTTPException(status_code=404, detail="Segmentet hittades inte.")
    if seg["deleted_at"] is not None:
        _conflict(
            "SEGMENT_DELETED",
            "Segmentet har redan slagits ihop eller tagits bort av en kollega.",
            {"merged_into_segment_id": seg["merged_into_segment_id"]},
        )
    return seg


def _append_event(
    cur: CursorWrapper,
    *,
    recording_id: str,
    prev_rev: int,
    prev_hash: str,
    client_op_id: str,
    user: dict[str, Any],
    op_type: str,
    affected_segment_ids: list[str],
    before_obj: dict[str, Any],
    after_obj: dict[str, Any],
    undoes_event_id: str | None = None,
) -> dict[str, Any]:
    new_rev = prev_rev + 1
    eid = new_uuid7()
    now = utcnow_iso()
    aff_json = json.dumps(affected_segment_ids, ensure_ascii=False)
    bef_json = json.dumps(before_obj, ensure_ascii=False, sort_keys=True)
    aft_json = json.dumps(after_obj, ensure_ascii=False, sort_keys=True)
    ev_hash = compute_event_hash(
        prev_hash,
        {
            "id": eid,
            "recording_id": recording_id,
            "rev": new_rev,
            "actor_id": user["id"],
            "op_type": op_type,
            "undoes_event_id": undoes_event_id,
            "affected_segment_ids": aff_json,
            "before_json": bef_json,
            "after_json": aft_json,
            "created_at": now,
        },
    )
    cur.execute(
        """
        INSERT INTO transcript_events
            (id, recording_id, rev, client_op_id, actor_id, actor_name, op_type, undoes_event_id,
             affected_segment_ids, before_json, after_json, prev_hash, event_hash, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            eid,
            recording_id,
            new_rev,
            client_op_id,
            user["id"],
            user["display_name"],
            op_type,
            undoes_event_id,
            aff_json,
            bef_json,
            aft_json,
            prev_hash,
            ev_hash,
            now,
        ),
    )
    cur.execute(
        "UPDATE recordings SET rev = %s, last_event_hash = %s, updated_at = %s WHERE id = %s",
        (new_rev, ev_hash, now, recording_id),
    )
    return {
        "id": eid,
        "recording_id": recording_id,
        "rev": new_rev,
        "client_op_id": client_op_id,
        "actor_id": user["id"],
        "actor_name": user["display_name"],
        "op_type": op_type,
        "undoes_event_id": undoes_event_id,
        "affected_segment_ids": affected_segment_ids,
        "before": before_obj,
        "after": after_obj,
        "created_at": now,
    }


def _serialize_segment(seg: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": seg["id"],
        "order_key": seg["order_key"],
        "start_ms": int(seg["start_ms"]),
        "end_ms": int(seg["end_ms"]),
        "raw_text": seg["raw_text"],
        "text": seg["text"],
        "speaker_id": seg["speaker_id"],
        "new_paragraph": bool(seg["new_paragraph"]),
        "edited": bool(seg["edited"]),
        "split_interpolated": bool(seg["split_interpolated"]),
        "merged": bool(seg["merged"]),
        "seg_rev": int(seg["seg_rev"]),
        "deleted_at": seg["deleted_at"],
    }


def _serialize_speaker(sp: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": sp["id"],
        "name": sp["name"],
        "role": sp["role"],
        "color_idx": int(sp["color_idx"]),
        "source": sp["source"],
        "speaker_rev": int(sp["speaker_rev"]),
        "deleted_at": sp["deleted_at"],
        "merged_into_speaker_id": sp["merged_into_speaker_id"],
    }


def fetch_recording_snapshot(cur: CursorWrapper, recording_id: str) -> dict[str, Any]:
    rec = cur.fetchone("SELECT * FROM recordings WHERE id = %s", (recording_id,))
    if not rec:
        raise HTTPException(status_code=404, detail="Inspelningen hittades inte.")
    speakers = cur.fetchall(
        "SELECT * FROM speakers WHERE recording_id = %s AND deleted_at IS NULL ORDER BY id ASC",
        (recording_id,),
    )
    segments = cur.fetchall(
        'SELECT * FROM segments WHERE recording_id = %s AND deleted_at IS NULL ORDER BY order_key COLLATE "C" ASC',
        (recording_id,),
    )
    first_seen: dict[str, int] = {}
    for idx, seg in enumerate(segments):
        sid = seg.get("speaker_id")
        if sid and sid not in first_seen:
            first_seen[str(sid)] = idx
    speakers.sort(key=lambda sp: (first_seen.get(str(sp["id"]), 10**9), str(sp["name"])))
    suggestions = cur.fetchall(
        "SELECT * FROM suggestions WHERE recording_id = %s ORDER BY id ASC",
        (recording_id,),
    )
    leases = _active_leases(cur, recording_id)
    return {
        "recording": {
            "id": rec["id"],
            "case_id": rec["case_id"],
            "slug": rec["slug"],
            "title": rec["title"],
            "person": rec["person"],
            "role": rec["role"],
            "recording_part": rec["recording_part"],
            "original_filename": rec["original_filename"],
            "source_sha256": rec["source_sha256"],
            "duration_ms": int(rec["duration_ms"]),
            "model": rec["model"],
            "engine": rec["engine"],
            "status": rec["status"],
            "progress_pct": int(rec["progress_pct"]),
            "progress_label": rec["progress_label"],
            "error_message": rec["error_message"],
            "summary": rec["summary"],
            "qc": json.loads(rec.get("qc_json") or "{}"),
            "review_status": {
                "state": rec["review_state"],
                "reviewed_until_ms": rec["reviewed_until_ms"],
                "reviewer": rec["reviewer_name"],
                "reviewed_at": rec["reviewed_at"],
            },
            "rev": int(rec["rev"]),
            "has_audio": bool(rec["playback_relpath"]),
        },
        "speakers": [_serialize_speaker(s) for s in speakers],
        "segments": [_serialize_segment(s) for s in segments],
        "suggestions": [
            {
                "id": sg["id"],
                "segment_id": sg["segment_id"],
                "find": sg["find_text"],
                "replace": sg["replace_text"],
                "reason": sg["reason"],
                "status": sg["status"],
            }
            for sg in suggestions
        ],
        "leases": list(leases.values()),
    }


def apply_operation(
    cur: CursorWrapper,
    *,
    recording_id: str,
    user: dict[str, Any],
    op_type: str,
    client_op_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Kör en atomär redigeringsoperation inuti en serialiserad inspelningstransaktion."""
    # 1. Serialisera ALLA skrivningar per inspelning (eliminerar PG MVCC rev-luckor)
    rec = cur.fetchone(
        "SELECT id, rev, last_event_hash, review_state, reviewed_until_ms, reviewer_name, reviewed_at "
        "FROM recordings WHERE id = %s FOR UPDATE",
        (recording_id,),
    )
    if not rec:
        raise HTTPException(status_code=404, detail="Inspelningen hittades inte.")

    # 2. Idempotenskontroll (client_op_id)
    dup = cur.fetchone(
        "SELECT * FROM transcript_events WHERE recording_id = %s AND client_op_id = %s",
        (recording_id, client_op_id),
    )
    if dup:
        return {
            "id": dup["id"],
            "recording_id": dup["recording_id"],
            "rev": int(dup["rev"]),
            "client_op_id": dup["client_op_id"],
            "actor_id": dup["actor_id"],
            "actor_name": dup["actor_name"],
            "op_type": dup["op_type"],
            "undoes_event_id": dup["undoes_event_id"],
            "affected_segment_ids": json.loads(dup["affected_segment_ids"]),
            "before": json.loads(dup["before_json"]),
            "after": json.loads(dup["after_json"]),
            "created_at": dup["created_at"],
            "deduplicated": True,
        }

    prev_rev = int(rec["rev"])
    prev_hash = str(rec["last_event_hash"])
    now = utcnow_iso()

    if op_type == "edit_text":
        seg_id = str(payload["segment_id"])
        expected_rev = int(payload["expected_rev"])
        new_text = str(payload.get("text", "")).strip()
        if not new_text:
            raise HTTPException(status_code=400, detail="Ett segment får inte vara tomt.")
        seg = _fetch_active_segment(cur, recording_id, seg_id)
        if int(seg["seg_rev"]) != expected_rev:
            _conflict(
                "STALE_SEGMENT",
                "Segmentet har ändrats av en kollega medan du skrev.",
                {"current_segment": _serialize_segment(seg)},
            )
        new_seg_rev = int(seg["seg_rev"]) + 1
        edited = new_text != seg["raw_text"] or bool(seg["merged"]) or bool(seg["split_interpolated"])
        cur.execute(
            "UPDATE segments SET text = %s, edited = %s, seg_rev = %s WHERE id = %s",
            (new_text, edited, new_seg_rev, seg_id),
        )
        cur.execute("DELETE FROM segment_leases WHERE recording_id = %s AND segment_id = %s AND user_id = %s", (recording_id, seg_id, user["id"]))
        updated = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_id,))
        assert updated is not None
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="edit_text",
            affected_segment_ids=[seg_id],
            before_obj={"segment": _serialize_segment(seg)},
            after_obj={"segment": _serialize_segment(updated)},
        )

    if op_type == "restore_original":
        seg_id = str(payload["segment_id"])
        expected_rev = int(payload["expected_rev"])
        seg = _fetch_active_segment(cur, recording_id, seg_id)
        if int(seg["seg_rev"]) != expected_rev:
            _conflict("STALE_SEGMENT", "Segmentet har ändrats av en kollega.", {"current_segment": _serialize_segment(seg)})
        new_seg_rev = int(seg["seg_rev"]) + 1
        cur.execute(
            "UPDATE segments SET text = raw_text, edited = %s, seg_rev = %s WHERE id = %s",
            (False, new_seg_rev, seg_id),
        )
        updated = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_id,))
        assert updated is not None
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="restore_original",
            affected_segment_ids=[seg_id],
            before_obj={"segment": _serialize_segment(seg)},
            after_obj={"segment": _serialize_segment(updated)},
        )

    if op_type == "toggle_paragraph":
        seg_id = str(payload["segment_id"])
        expected_rev = int(payload["expected_rev"])
        seg = _fetch_active_segment(cur, recording_id, seg_id)
        if int(seg["seg_rev"]) != expected_rev:
            _conflict("STALE_SEGMENT", "Segmentet har ändrats av en kollega.", {"current_segment": _serialize_segment(seg)})
        new_flag = not bool(seg["new_paragraph"])
        new_seg_rev = int(seg["seg_rev"]) + 1
        cur.execute(
            "UPDATE segments SET new_paragraph = %s, seg_rev = %s WHERE id = %s",
            (new_flag, new_seg_rev, seg_id),
        )
        updated = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_id,))
        assert updated is not None
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="toggle_paragraph",
            affected_segment_ids=[seg_id],
            before_obj={"segment": _serialize_segment(seg)},
            after_obj={"segment": _serialize_segment(updated)},
        )

    if op_type == "split_segment":
        seg_id = str(payload["segment_id"])
        expected_rev = int(payload["expected_rev"])
        cursor_pos = int(payload["cursor_pos"])
        source_text = str(payload.get("text")) if payload.get("text") is not None else None
        seg = _fetch_active_segment(cur, recording_id, seg_id)
        if int(seg["seg_rev"]) != expected_rev:
            _conflict("STALE_SEGMENT", "Segmentet har ändrats av en kollega.", {"current_segment": _serialize_segment(seg)})
        text_val = source_text if source_text is not None else str(seg["text"])
        fore = text_val[:cursor_pos].strip()
        efter = text_val[cursor_pos:].strip()
        if not fore or not efter:
            raise HTTPException(status_code=400, detail="Placera markören mellan två ord innan du delar.")
        start_ms = int(seg["start_ms"])
        end_ms = int(seg["end_ms"])
        dur = end_ms - start_ms
        if dur < 2:
            raise HTTPException(status_code=400, detail="Segmentet är för kort för att delas (< 2 ms).")
        margin = max(1, min(100, dur // 4))
        ratio = len(fore) / float(len(fore) + len(efter))
        split_ms = max(start_ms + margin, min(end_ms - margin, start_ms + round(dur * ratio)))

        # Hitta nästa order_key INKLUSIVE tombstones (så UNIQUE (recording_id, order_key) aldrig krockar)
        nxt = cur.fetchone(
            'SELECT order_key FROM segments WHERE recording_id = %s AND order_key COLLATE "C" > %s '
            'ORDER BY order_key COLLATE "C" ASC LIMIT 1',
            (recording_id, seg["order_key"]),
        )
        new_order = key_between(seg["order_key"], nxt["order_key"] if nxt else None)
        new_seg_id = new_uuid7()
        new_rev_a = int(seg["seg_rev"]) + 1
        cur.execute(
            "UPDATE segments SET end_ms = %s, text = %s, edited = %s, seg_rev = %s WHERE id = %s",
            (split_ms, fore, True, new_rev_a, seg_id),
        )
        cur.execute(
            """
            INSERT INTO segments
                (id, recording_id, order_key, start_ms, end_ms, raw_text, text, speaker_id,
                 new_paragraph, edited, split_interpolated, merged, seg_rev)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
            """,
            (new_seg_id, recording_id, new_order, split_ms, end_ms, seg["raw_text"], efter, seg["speaker_id"], True, True, True, False),
        )
        cur.execute("DELETE FROM segment_leases WHERE recording_id = %s AND segment_id = %s", (recording_id, seg_id))
        seg_a = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_id,))
        seg_b = cur.fetchone("SELECT * FROM segments WHERE id = %s", (new_seg_id,))
        assert seg_a is not None and seg_b is not None
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="split_segment",
            affected_segment_ids=[seg_id, new_seg_id],
            before_obj={"segment": _serialize_segment(seg)},
            after_obj={"segments": [_serialize_segment(seg_a), _serialize_segment(seg_b)]},
        )

    if op_type == "merge_segments":
        seg_a_id = str(payload["segment_a_id"])
        seg_b_id = str(payload["segment_b_id"])
        rev_a = int(payload["expected_rev_a"])
        rev_b = int(payload["expected_rev_b"])
        seg_a = _fetch_active_segment(cur, recording_id, seg_a_id)
        seg_b = _fetch_active_segment(cur, recording_id, seg_b_id)
        if int(seg_a["seg_rev"]) != rev_a or int(seg_b["seg_rev"]) != rev_b:
            _conflict(
                "STALE_SEGMENT",
                "Ett av segmenten ändrades innan sammanslagningen.",
                {"current_a": _serialize_segment(seg_a), "current_b": _serialize_segment(seg_b)},
            )
        if not (seg_a["order_key"] < seg_b["order_key"]):
            raise HTTPException(status_code=400, detail="Segment A måste ligga före Segment B.")
        # Kontrollera i SQL att inget aktivt segment lagts in emellan (B2)
        between = cur.fetchone(
            'SELECT id FROM segments WHERE recording_id = %s AND deleted_at IS NULL '
            'AND order_key COLLATE "C" > %s AND order_key COLLATE "C" < %s LIMIT 1',
            (recording_id, seg_a["order_key"], seg_b["order_key"]),
        )
        if between:
            _conflict("NOT_ADJACENT", "Ett nytt segment har infogats mellan styckena – ladda om och försök igen.")

        merged_text = f"{str(seg_a['text']).strip()} {str(seg_b['text']).strip()}".strip()
        merged_raw = f"{str(seg_a['raw_text']).strip()} {str(seg_b['raw_text']).strip()}".strip()
        new_end = max(int(seg_a["end_ms"]), int(seg_b["end_ms"]))
        new_rev_a = int(seg_a["seg_rev"]) + 1
        new_rev_b = int(seg_b["seg_rev"]) + 1

        cur.execute(
            "UPDATE segments SET end_ms = %s, text = %s, raw_text = %s, edited = %s, merged = %s, seg_rev = %s WHERE id = %s",
            (new_end, merged_text, merged_raw, True, True, new_rev_a, seg_a_id),
        )
        cur.execute(
            "UPDATE segments SET deleted_at = %s, merged_into_segment_id = %s, seg_rev = %s WHERE id = %s",
            (now, seg_a_id, new_rev_b, seg_b_id),
        )
        # Flytta väntande korrekturförslag från B -> A (eller markera stale)
        moved_sugs = cur.fetchall(
            "SELECT id, find_text FROM suggestions WHERE recording_id = %s AND segment_id = %s AND status = 'pending'",
            (recording_id, seg_b_id),
        )
        reparented_ids: list[str] = []
        for sg in moved_sugs:
            if sg["find_text"] in merged_text:
                cur.execute("UPDATE suggestions SET segment_id = %s WHERE id = %s", (seg_a_id, sg["id"]))
                reparented_ids.append(sg["id"])
            else:
                cur.execute("UPDATE suggestions SET status = 'stale' WHERE id = %s", (sg["id"],))
        cur.execute("DELETE FROM segment_leases WHERE recording_id = %s AND segment_id IN (%s, %s)", (recording_id, seg_a_id, seg_b_id))
        updated_a = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_a_id,))
        assert updated_a is not None
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="merge_segments",
            affected_segment_ids=[seg_a_id, seg_b_id],
            before_obj={
                "segment_a": _serialize_segment(seg_a),
                "segment_b": _serialize_segment(seg_b),
                "reparented_suggestions": reparented_ids,
            },
            after_obj={
                "segment_a": _serialize_segment(updated_a),
                "deleted_segment_id": seg_b_id,
                "post_rev_b": new_rev_b,
            },
        )

    if op_type == "delete_segment":
        seg_id = str(payload["segment_id"])
        expected_rev = int(payload["expected_rev"])
        seg = _fetch_active_segment(cur, recording_id, seg_id)
        if int(seg["seg_rev"]) != expected_rev:
            _conflict("STALE_SEGMENT", "Segmentet har ändrats av en kollega.", {"current_segment": _serialize_segment(seg)})
        cnt_row = cur.fetchone(
            "SELECT COUNT(*) AS c FROM segments WHERE recording_id = %s AND deleted_at IS NULL",
            (recording_id,),
        )
        if not cnt_row or int(cnt_row["c"]) <= 1:
            raise HTTPException(status_code=400, detail="Det sista återstående segmentet kan inte tas bort.")
        new_rev_s = int(seg["seg_rev"]) + 1
        cur.execute(
            "UPDATE segments SET deleted_at = %s, seg_rev = %s WHERE id = %s",
            (now, new_rev_s, seg_id),
        )
        cur.execute("UPDATE suggestions SET status = 'stale' WHERE recording_id = %s AND segment_id = %s AND status = 'pending'", (recording_id, seg_id))
        cur.execute("DELETE FROM segment_leases WHERE recording_id = %s AND segment_id = %s", (recording_id, seg_id))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="delete_segment",
            affected_segment_ids=[seg_id],
            before_obj={"segment": _serialize_segment(seg)},
            after_obj={"deleted_segment_id": seg_id, "post_seg_rev": new_rev_s},
        )

    if op_type == "add_speaker":
        name = str(payload.get("name", "")).strip()
        role = str(payload.get("role", "")).strip()
        if not name:
            raise HTTPException(status_code=400, detail="Talarnamn får inte vara tomt.")
        cnt = cur.fetchone("SELECT COUNT(*) AS c FROM speakers WHERE recording_id = %s", (recording_id,))
        color_idx = (int(cnt["c"]) if cnt else 0) % 8
        sp_id = new_uuid7()
        cur.execute(
            "INSERT INTO speakers (id, recording_id, name, role, color_idx, source, speaker_rev) VALUES (%s, %s, %s, %s, %s, 'manual', 1)",
            (sp_id, recording_id, name, role, color_idx),
        )
        sp = cur.fetchone("SELECT * FROM speakers WHERE id = %s", (sp_id,))
        assert sp is not None
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="add_speaker",
            affected_segment_ids=[],
            before_obj={},
            after_obj={"speaker": _serialize_speaker(sp)},
        )

    if op_type == "rename_speaker":
        sp_id = str(payload["speaker_id"])
        expected_rev = int(payload["expected_speaker_rev"])
        new_name = str(payload.get("name", "")).strip()
        new_role = payload.get("role")
        if not new_name:
            raise HTTPException(status_code=400, detail="Talarnamn får inte vara tomt.")
        sp = cur.fetchone("SELECT * FROM speakers WHERE recording_id = %s AND id = %s", (recording_id, sp_id))
        if not sp:
            raise HTTPException(status_code=404, detail="Talaren hittades inte.")
        if sp["deleted_at"] is not None:
            _conflict("SPEAKER_MERGED", "Talaren har slagits ihop med en annan talare.", {"merged_into_speaker_id": sp["merged_into_speaker_id"]})
        if int(sp["speaker_rev"]) != expected_rev:
            _conflict("STALE_SPEAKER", "Talaren ändrades nyss av en kollega.", {"current_speaker": _serialize_speaker(sp)})
        role_val = str(new_role).strip() if new_role is not None else str(sp["role"])
        new_sp_rev = int(sp["speaker_rev"]) + 1
        cur.execute(
            "UPDATE speakers SET name = %s, role = %s, speaker_rev = %s WHERE id = %s",
            (new_name, role_val, new_sp_rev, sp_id),
        )
        updated = cur.fetchone("SELECT * FROM speakers WHERE id = %s", (sp_id,))
        assert updated is not None
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="rename_speaker",
            affected_segment_ids=[],
            before_obj={"speaker": _serialize_speaker(sp)},
            after_obj={"speaker": _serialize_speaker(updated)},
        )

    if op_type == "assign_speaker":
        seg_ids = [str(x) for x in (payload.get("segment_ids") or [])]
        if not seg_ids:
            raise HTTPException(status_code=400, detail="Minst ett segment-ID krävs.")
        speaker_id = payload.get("speaker_id")
        if speaker_id is not None and str(speaker_id).strip() != "":
            speaker_id = str(speaker_id)
            sp = cur.fetchone("SELECT * FROM speakers WHERE recording_id = %s AND id = %s", (recording_id, speaker_id))
            if not sp:
                raise HTTPException(status_code=404, detail="Talaren hittades inte.")
            if sp["deleted_at"] is not None:
                _conflict("SPEAKER_MERGED", "Talaren har redan slagits ihop.", {"merged_into_speaker_id": sp["merged_into_speaker_id"]})
        else:
            speaker_id = None

        changes: list[dict[str, Any]] = []
        updated_segs: list[dict[str, Any]] = []
        for sid in seg_ids:
            seg = _fetch_active_segment(cur, recording_id, sid)
            new_srev = int(seg["seg_rev"]) + 1
            cur.execute("UPDATE segments SET speaker_id = %s, seg_rev = %s WHERE id = %s", (speaker_id, new_srev, sid))
            changes.append({"segment_id": sid, "before_speaker_id": seg["speaker_id"], "after_speaker_id": speaker_id, "post_seg_rev": new_srev})
            u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (sid,))
            if u:
                updated_segs.append(_serialize_segment(u))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="assign_speaker",
            affected_segment_ids=seg_ids,
            before_obj={"changes": changes},
            after_obj={"speaker_id": speaker_id, "segments": updated_segs},
        )

    if op_type == "merge_speakers":
        src_id = str(payload["source_speaker_id"])
        dst_id = str(payload["target_speaker_id"])
        if src_id == dst_id:
            raise HTTPException(status_code=400, detail="Kan inte slå ihop en talare med sig själv.")
        src = cur.fetchone("SELECT * FROM speakers WHERE recording_id = %s AND id = %s", (recording_id, src_id))
        dst = cur.fetchone("SELECT * FROM speakers WHERE recording_id = %s AND id = %s", (recording_id, dst_id))
        if not src or not dst:
            raise HTTPException(status_code=404, detail="Talaren hittades inte.")
        if src["deleted_at"] is not None or dst["deleted_at"] is not None:
            _conflict("SPEAKER_MERGED", "En av talarna har redan slagits ihop.")
        segs = cur.fetchall(
            "SELECT id, seg_rev FROM segments WHERE recording_id = %s AND deleted_at IS NULL AND speaker_id = %s",
            (recording_id, src_id),
        )
        moved: list[dict[str, Any]] = []
        for s in segs:
            nr = int(s["seg_rev"]) + 1
            cur.execute("UPDATE segments SET speaker_id = %s, seg_rev = %s WHERE id = %s", (dst_id, nr, s["id"]))
            moved.append({"segment_id": s["id"], "post_seg_rev": nr})
        new_src_rev = int(src["speaker_rev"]) + 1
        cur.execute(
            "UPDATE speakers SET deleted_at = %s, merged_into_speaker_id = %s, speaker_rev = %s WHERE id = %s",
            (now, dst_id, new_src_rev, src_id),
        )
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="merge_speakers",
            affected_segment_ids=[m["segment_id"] for m in moved],
            before_obj={"source_speaker": _serialize_speaker(src), "moved": moved},
            after_obj={"source_speaker_id": src_id, "target_speaker_id": dst_id, "post_source_rev": new_src_rev, "moved_count": len(moved)},
        )

    if op_type == "replace_all":
        find_str = str(payload.get("find", ""))
        replace_str = str(payload.get("replace", ""))
        replace_all_flag = bool(payload.get("all", True))
        if not find_str:
            raise HTTPException(status_code=400, detail="Sökord saknas.")
        rx = re.compile(re.escape(find_str), re.IGNORECASE)
        leases = _active_leases(cur, recording_id)
        segs = cur.fetchall(
            'SELECT * FROM segments WHERE recording_id = %s AND deleted_at IS NULL ORDER BY order_key COLLATE "C" ASC',
            (recording_id,),
        )
        diffs: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        updated_segs: list[dict[str, Any]] = []
        for s in segs:
            if not rx.search(s["text"]):
                continue
            lease = leases.get(s["id"])
            if lease and lease["user_id"] != user["id"]:
                skipped.append({"segment_id": s["id"], "locked_by": lease["user_name"]})
                continue
            new_txt = rx.sub(lambda _: replace_str, s["text"], count=0 if replace_all_flag else 1)
            if new_txt == s["text"]:
                continue
            new_srev = int(s["seg_rev"]) + 1
            edited = new_txt != s["raw_text"] or bool(s["merged"]) or bool(s["split_interpolated"])
            cur.execute("UPDATE segments SET text = %s, edited = %s, seg_rev = %s WHERE id = %s", (new_txt, edited, new_srev, s["id"]))
            diffs.append({
                "segment_id": s["id"],
                "before_text": s["text"],
                "before_edited": bool(s["edited"]),
                "after_text": new_txt,
                "post_seg_rev": new_srev,
            })
            u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (s["id"],))
            if u:
                updated_segs.append(_serialize_segment(u))
            if not replace_all_flag:
                break
        if not diffs:
            return {
                "id": None,
                "recording_id": recording_id,
                "rev": prev_rev,
                "op_type": "replace_all",
                "replaced_count": 0,
                "skipped_segments": skipped,
                "no_op": True,
            }
        ev = _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="replace_all",
            affected_segment_ids=[d["segment_id"] for d in diffs],
            before_obj={"diffs": diffs},
            after_obj={"find": find_str, "replace": replace_str, "segments": updated_segs, "skipped_segments": skipped},
        )
        ev["replaced_count"] = len(diffs)
        ev["skipped_segments"] = skipped
        return ev

    if op_type == "resolve_suggestion":
        sug_id = str(payload["suggestion_id"])
        decision = str(payload["decision"])
        if decision not in ("accepted", "dismissed"):
            raise HTTPException(status_code=400, detail="Ogiltigt beslut för förslag.")
        sg = cur.fetchone("SELECT * FROM suggestions WHERE recording_id = %s AND id = %s", (recording_id, sug_id))
        if not sg:
            raise HTTPException(status_code=404, detail="Förslaget hittades inte.")
        if sg["status"] != "pending":
            _conflict("SUGGESTION_ALREADY_RESOLVED", "Förslaget har redan hanterats.", {"status": sg["status"]})

        affected_ids: list[str] = []
        before_seg: dict[str, Any] | None = None
        after_seg: dict[str, Any] | None = None
        if decision == "accepted":
            seg = None
            if sg["segment_id"]:
                raw_s = cur.fetchone("SELECT * FROM segments WHERE recording_id = %s AND id = %s", (recording_id, sg["segment_id"]))
                if raw_s and raw_s["deleted_at"] is not None:
                    _conflict("SEGMENT_MERGED", "Segmentet har slagits ihop eller tagits bort.", {"merged_into_segment_id": raw_s["merged_into_segment_id"]})
                if raw_s and sg["find_text"] in raw_s["text"]:
                    seg = raw_s
            if seg is None:
                cands = cur.fetchall(
                    'SELECT * FROM segments WHERE recording_id = %s AND deleted_at IS NULL ORDER BY order_key COLLATE "C" ASC',
                    (recording_id,),
                )
                seg = next((c for c in cands if sg["find_text"] in c["text"]), None)
            if seg is not None:
                before_seg = _serialize_segment(seg)
                new_txt = seg["text"].replace(sg["find_text"], sg["replace_text"], 1)
                new_srev = int(seg["seg_rev"]) + 1
                cur.execute(
                    "UPDATE segments SET text = %s, edited = %s, seg_rev = %s WHERE id = %s",
                    (new_txt, True, new_srev, seg["id"]),
                )
                u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg["id"],))
                after_seg = _serialize_segment(u) if u else None
                affected_ids.append(seg["id"])

        cur.execute(
            "UPDATE suggestions SET status = %s, resolved_by = %s, resolved_at = %s WHERE id = %s AND status = 'pending'",
            (decision, user["id"], now, sug_id),
        )
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="resolve_suggestion",
            affected_segment_ids=affected_ids,
            before_obj={"suggestion_id": sug_id, "segment": before_seg},
            after_obj={"suggestion_id": sug_id, "decision": decision, "segment": after_seg},
        )

    if op_type == "accept_all_suggestions":
        pending = cur.fetchall(
            "SELECT * FROM suggestions WHERE recording_id = %s AND status = 'pending' ORDER BY id ASC",
            (recording_id,),
        )
        if not pending:
            return {"no_op": True, "rev": prev_rev, "accepted_count": 0, "skipped_segments": []}
        leases = _active_leases(cur, recording_id)
        seg_rows = cur.fetchall(
            'SELECT * FROM segments WHERE recording_id = %s AND deleted_at IS NULL ORDER BY order_key COLLATE "C" ASC',
            (recording_id,),
        )
        seg_by_id = {s["id"]: dict(s) for s in seg_rows}
        seg_diffs: list[dict[str, Any]] = []
        accepted_sugs: list[str] = []
        skipped: list[dict[str, str]] = []
        for sg in pending:
            seg = None
            if sg["segment_id"] and sg["segment_id"] in seg_by_id and sg["find_text"] in seg_by_id[sg["segment_id"]]["text"]:
                seg = seg_by_id[sg["segment_id"]]
            if seg is None:
                seg = next((s for s in seg_by_id.values() if sg["find_text"] in s["text"]), None)
            if seg is None:
                continue
            lease = leases.get(seg["id"])
            if lease and lease["user_id"] != user["id"]:
                skipped.append({"segment_id": seg["id"], "locked_by": lease["user_name"]})
                continue
            before_txt = seg["text"]
            before_edited = bool(seg["edited"])
            new_txt = before_txt.replace(sg["find_text"], sg["replace_text"], 1)
            new_srev = int(seg["seg_rev"]) + 1
            cur.execute(
                "UPDATE segments SET text = %s, edited = %s, seg_rev = %s WHERE id = %s",
                (new_txt, True, new_srev, seg["id"]),
            )
            cur.execute(
                "UPDATE suggestions SET status = 'accepted', resolved_by = %s, resolved_at = %s WHERE id = %s",
                (user["id"], now, sg["id"]),
            )
            seg["text"] = new_txt
            seg["edited"] = True
            seg["seg_rev"] = new_srev
            accepted_sugs.append(sg["id"])
            seg_diffs.append({
                "suggestion_id": sg["id"],
                "segment_id": seg["id"],
                "before_text": before_txt,
                "before_edited": before_edited,
                "post_seg_rev": new_srev,
            })
        if not accepted_sugs:
            return {"no_op": True, "rev": prev_rev, "accepted_count": 0, "skipped_segments": skipped}
        ev = _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="accept_all_suggestions",
            affected_segment_ids=list({d["segment_id"] for d in seg_diffs}),
            before_obj={"diffs": seg_diffs},
            after_obj={"accepted_count": len(accepted_sugs), "skipped_segments": skipped},
        )
        ev["accepted_count"] = len(accepted_sugs)
        ev["skipped_segments"] = skipped
        return ev

    if op_type == "set_review_status":
        state = str(payload.get("state", "unreviewed"))
        if state not in ("unreviewed", "in_progress", "reviewed"):
            raise HTTPException(status_code=400, detail="Ogiltig granskningsstatus.")
        reviewed_until_ms = payload.get("reviewed_until_ms", rec["reviewed_until_ms"])
        if state == "reviewed":
            reviewer = user["display_name"]
            reviewed_at = now[:10]
        elif state == "unreviewed":
            reviewer = None
            reviewed_at = None
            reviewed_until_ms = None
        else:
            reviewer = None
            reviewed_at = None
        before_rs = {
            "state": rec["review_state"],
            "reviewed_until_ms": rec["reviewed_until_ms"],
            "reviewer": rec["reviewer_name"],
            "reviewed_at": rec["reviewed_at"],
        }
        cur.execute(
            "UPDATE recordings SET review_state = %s, reviewed_until_ms = %s, reviewer_name = %s, reviewed_at = %s WHERE id = %s",
            (state, reviewed_until_ms, reviewer, reviewed_at, recording_id),
        )
        after_rs = {"state": state, "reviewed_until_ms": reviewed_until_ms, "reviewer": reviewer, "reviewed_at": reviewed_at}
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="set_review_status",
            affected_segment_ids=[],
            before_obj={"review_status": before_rs},
            after_obj={"review_status": after_rs},
        )

    if op_type == "undo":
        target_id = payload.get("event_id")
        return _apply_compensating_undo(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            target_event_id=str(target_id) if target_id else None,
        )

    raise HTTPException(status_code=400, detail=f"Okänd operation: {op_type}")


def _apply_compensating_undo(
    cur: CursorWrapper,
    *,
    recording_id: str,
    prev_rev: int,
    prev_hash: str,
    client_op_id: str,
    user: dict[str, Any],
    target_event_id: str | None,
) -> dict[str, Any]:
    """Per-användar kompenserande Ångra (B5): raderar aldrig historik, committar ny forward-händelse."""
    undone_rows = cur.fetchall(
        "SELECT undoes_event_id FROM transcript_events WHERE recording_id = %s AND undoes_event_id IS NOT NULL",
        (recording_id,),
    )
    already_undone = {r["undoes_event_id"] for r in undone_rows}

    if target_event_id:
        ev = cur.fetchone(
            "SELECT * FROM transcript_events WHERE recording_id = %s AND id = %s AND actor_id = %s",
            (recording_id, target_event_id, user["id"]),
        )
    else:
        rows = cur.fetchall(
            "SELECT * FROM transcript_events WHERE recording_id = %s AND actor_id = %s AND op_type != 'undo' ORDER BY rev DESC LIMIT 30",
            (recording_id, user["id"]),
        )
        ev = next((r for r in rows if r["id"] not in already_undone), None)

    if not ev:
        raise HTTPException(status_code=400, detail="Det finns ingen egen ändring att ångra.")
    if ev["id"] in already_undone:
        _conflict("ALREADY_UNDONE", "Ändringen är redan ångrad.")

    op = ev["op_type"]
    before = json.loads(ev["before_json"])
    after = json.loads(ev["after_json"])
    now = utcnow_iso()

    if op in ("edit_text", "restore_original", "toggle_paragraph"):
        b_seg = before["segment"]
        a_seg = after["segment"]
        cur_seg = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_seg["id"],))
        if not cur_seg or cur_seg["deleted_at"] is not None or int(cur_seg["seg_rev"]) != int(a_seg["seg_rev"]):
            _conflict("UNDO_CONFLICT", "Kan inte ångra eftersom en kollega har ändrat segmentet efter dig.")
        nr = int(cur_seg["seg_rev"]) + 1
        cur.execute(
            "UPDATE segments SET text = %s, edited = %s, new_paragraph = %s, seg_rev = %s WHERE id = %s",
            (b_seg["text"], b_seg["edited"], b_seg["new_paragraph"], nr, b_seg["id"]),
        )
        u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_seg["id"],))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[b_seg["id"]],
            before_obj={"undone_op": op},
            after_obj={"restored_segment": _serialize_segment(u) if u else None},
        )

    if op == "split_segment":
        orig = before["segment"]
        seg_a_after, seg_b_after = after["segments"]
        cur_a = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_a_after["id"],))
        cur_b = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_b_after["id"],))
        if (
            not cur_a or not cur_b
            or cur_a["deleted_at"] is not None or cur_b["deleted_at"] is not None
            or int(cur_a["seg_rev"]) != int(seg_a_after["seg_rev"])
            or int(cur_b["seg_rev"]) != int(seg_b_after["seg_rev"])
        ):
            _conflict("UNDO_CONFLICT", "Kan inte ångra delningen eftersom ett av styckena ändrats efteråt.")
        between = cur.fetchone(
            'SELECT id FROM segments WHERE recording_id = %s AND deleted_at IS NULL '
            'AND order_key COLLATE "C" > %s AND order_key COLLATE "C" < %s LIMIT 1',
            (recording_id, cur_a["order_key"], cur_b["order_key"]),
        )
        if between:
            _conflict("UNDO_CONFLICT", "Kan inte ångra delningen eftersom ett nytt stycke infogats emellan.")
        nr_a = int(cur_a["seg_rev"]) + 1
        nr_b = int(cur_b["seg_rev"]) + 1
        cur.execute(
            "UPDATE segments SET end_ms = %s, text = %s, edited = %s, seg_rev = %s WHERE id = %s",
            (orig["end_ms"], orig["text"], orig["edited"], nr_a, orig["id"]),
        )
        cur.execute(
            "UPDATE segments SET deleted_at = %s, merged_into_segment_id = %s, seg_rev = %s WHERE id = %s",
            (now, orig["id"], nr_b, cur_b["id"]),
        )
        u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (orig["id"],))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[orig["id"], cur_b["id"]],
            before_obj={"undone_op": op},
            after_obj={"restored_segment": _serialize_segment(u) if u else None, "deleted_segment_id": cur_b["id"]},
        )

    if op == "merge_segments":
        b_a = before["segment_a"]
        b_b = before["segment_b"]
        a_a = after["segment_a"]
        cur_a = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_a["id"],))
        cur_b = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_b["id"],))
        if (
            not cur_a or not cur_b
            or cur_a["deleted_at"] is not None or cur_b["deleted_at"] is None
            or int(cur_a["seg_rev"]) != int(a_a["seg_rev"])
            or int(cur_b["seg_rev"]) != int(after["post_rev_b"])
        ):
            _conflict("UNDO_CONFLICT", "Kan inte ångra sammanslagningen eftersom stycket ändrats efteråt.")
        nr_a = int(cur_a["seg_rev"]) + 1
        nr_b = int(cur_b["seg_rev"]) + 1
        cur.execute(
            "UPDATE segments SET end_ms = %s, text = %s, raw_text = %s, edited = %s, merged = %s, seg_rev = %s WHERE id = %s",
            (b_a["end_ms"], b_a["text"], b_a["raw_text"], b_a["edited"], b_a["merged"], nr_a, b_a["id"]),
        )
        cur.execute(
            "UPDATE segments SET deleted_at = NULL, merged_into_segment_id = NULL, seg_rev = %s WHERE id = %s",
            (nr_b, b_b["id"]),
        )
        for sg_id in before.get("reparented_suggestions") or []:
            cur.execute("UPDATE suggestions SET segment_id = %s WHERE id = %s AND status = 'pending'", (b_b["id"], sg_id))
        ua = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_a["id"],))
        ub = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_b["id"],))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[b_a["id"], b_b["id"]],
            before_obj={"undone_op": op},
            after_obj={"restored_segments": [_serialize_segment(ua), _serialize_segment(ub)]},
        )

    if op == "delete_segment":
        b_seg = before["segment"]
        cur_seg = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_seg["id"],))
        if not cur_seg or cur_seg["deleted_at"] is None or int(cur_seg["seg_rev"]) != int(after["post_seg_rev"]):
            _conflict("UNDO_CONFLICT", "Kan inte återställa borttaget segment.")
        nr = int(cur_seg["seg_rev"]) + 1
        cur.execute("UPDATE segments SET deleted_at = NULL, seg_rev = %s WHERE id = %s", (nr, b_seg["id"]))
        u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_seg["id"],))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[b_seg["id"]],
            before_obj={"undone_op": op},
            after_obj={"restored_segment": _serialize_segment(u) if u else None},
        )

    if op == "assign_speaker":
        changes = before["changes"]
        for ch in changes:
            s = cur.fetchone("SELECT seg_rev, deleted_at FROM segments WHERE id = %s", (ch["segment_id"],))
            if not s or s["deleted_at"] is not None or int(s["seg_rev"]) != int(ch["post_seg_rev"]):
                _conflict("UNDO_CONFLICT", "Kan inte ångra talarbyte eftersom ett stycke ändrats av en kollega.")
        restored: list[dict[str, Any]] = []
        for ch in changes:
            nr = int(ch["post_seg_rev"]) + 1
            cur.execute("UPDATE segments SET speaker_id = %s, seg_rev = %s WHERE id = %s", (ch["before_speaker_id"], nr, ch["segment_id"]))
            u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (ch["segment_id"],))
            if u:
                restored.append(_serialize_segment(u))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[c["segment_id"] for c in changes],
            before_obj={"undone_op": op},
            after_obj={"restored_segments": restored},
        )

    if op == "rename_speaker":
        b_sp = before["speaker"]
        a_sp = after["speaker"]
        cur_sp = cur.fetchone("SELECT * FROM speakers WHERE id = %s", (b_sp["id"],))
        if not cur_sp or cur_sp["deleted_at"] is not None or int(cur_sp["speaker_rev"]) != int(a_sp["speaker_rev"]):
            _conflict("UNDO_CONFLICT", "Kan inte ångra namnbytet eftersom talaren ändrats efteråt.")
        nr = int(cur_sp["speaker_rev"]) + 1
        cur.execute("UPDATE speakers SET name = %s, role = %s, speaker_rev = %s WHERE id = %s", (b_sp["name"], b_sp["role"], nr, b_sp["id"]))
        u = cur.fetchone("SELECT * FROM speakers WHERE id = %s", (b_sp["id"],))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[],
            before_obj={"undone_op": op},
            after_obj={"restored_speaker": _serialize_speaker(u) if u else None},
        )

    if op == "replace_all":
        diffs = before["diffs"]
        for d in diffs:
            s = cur.fetchone("SELECT seg_rev, deleted_at FROM segments WHERE id = %s", (d["segment_id"],))
            if not s or s["deleted_at"] is not None or int(s["seg_rev"]) != int(d["post_seg_rev"]):
                _conflict("UNDO_CONFLICT", "Kan inte ångra 'Ersätt alla' eftersom ett av segmenten ändrats efteråt.")
        restored = []
        for d in diffs:
            nr = int(d["post_seg_rev"]) + 1
            cur.execute("UPDATE segments SET text = %s, edited = %s, seg_rev = %s WHERE id = %s", (d["before_text"], d["before_edited"], nr, d["segment_id"]))
            u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (d["segment_id"],))
            if u:
                restored.append(_serialize_segment(u))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[d["segment_id"] for d in diffs],
            before_obj={"undone_op": op},
            after_obj={"restored_segments": restored},
        )

    if op == "resolve_suggestion":
        sug_id = before["suggestion_id"]
        b_seg = before.get("segment")
        a_seg = after.get("segment")
        restored_seg = None
        if b_seg and a_seg:
            cur_s = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_seg["id"],))
            if not cur_s or cur_s["deleted_at"] is not None or int(cur_s["seg_rev"]) != int(a_seg["seg_rev"]):
                _conflict("UNDO_CONFLICT", "Kan inte ångra förslaget eftersom segmentet ändrats efteråt.")
            nr = int(cur_s["seg_rev"]) + 1
            cur.execute("UPDATE segments SET text = %s, edited = %s, seg_rev = %s WHERE id = %s", (b_seg["text"], b_seg["edited"], nr, b_seg["id"]))
            u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (b_seg["id"],))
            restored_seg = _serialize_segment(u) if u else None
        cur.execute("UPDATE suggestions SET status = 'pending', resolved_by = NULL, resolved_at = NULL WHERE id = %s", (sug_id,))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[b_seg["id"]] if b_seg else [],
            before_obj={"undone_op": op},
            after_obj={"suggestion_id": sug_id, "restored_segment": restored_seg},
        )

    if op == "merge_speakers":
        src = before["source_speaker"]
        moved = before["moved"]
        cur_src = cur.fetchone("SELECT speaker_rev, deleted_at FROM speakers WHERE id = %s", (src["id"],))
        if not cur_src or cur_src["deleted_at"] is None or int(cur_src["speaker_rev"]) != int(after["post_source_rev"]):
            _conflict("UNDO_CONFLICT", "Kan inte ångra talarsammanslagningen.")
        for m in moved:
            s = cur.fetchone("SELECT seg_rev, deleted_at FROM segments WHERE id = %s", (m["segment_id"],))
            if not s or s["deleted_at"] is not None or int(s["seg_rev"]) != int(m["post_seg_rev"]):
                _conflict("UNDO_CONFLICT", "Kan inte ångra talarsammanslagningen eftersom ett stycke ändrats efteråt.")
        nr_sp = int(cur_src["speaker_rev"]) + 1
        cur.execute("UPDATE speakers SET deleted_at = NULL, merged_into_speaker_id = NULL, speaker_rev = %s WHERE id = %s", (nr_sp, src["id"]))
        for m in moved:
            cur.execute("UPDATE segments SET speaker_id = %s, seg_rev = %s WHERE id = %s", (src["id"], int(m["post_seg_rev"]) + 1, m["segment_id"]))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[m["segment_id"] for m in moved],
            before_obj={"undone_op": op},
            after_obj={"restored_speaker_id": src["id"]},
        )

    if op == "add_speaker":
        a_sp = after["speaker"]
        cur_sp = cur.fetchone("SELECT * FROM speakers WHERE id = %s", (a_sp["id"],))
        if not cur_sp or cur_sp["deleted_at"] is not None:
            _conflict("UNDO_CONFLICT", "Talaren är redan borttagen.")
        ref = cur.fetchone(
            "SELECT id FROM segments WHERE recording_id = %s AND speaker_id = %s AND deleted_at IS NULL LIMIT 1",
            (recording_id, a_sp["id"]),
        )
        if ref:
            _conflict("UNDO_CONFLICT", "Kan inte ångra skapandet av talaren eftersom stycken använder den.")
        nr_sp = int(cur_sp["speaker_rev"]) + 1
        cur.execute("UPDATE speakers SET deleted_at = %s, speaker_rev = %s WHERE id = %s", (now, nr_sp, a_sp["id"]))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[],
            before_obj={"undone_op": op},
            after_obj={"deleted_speaker_id": a_sp["id"]},
        )

    if op == "set_review_status":
        b_rs = before["review_status"]
        cur.execute(
            "UPDATE recordings SET review_state = %s, reviewed_until_ms = %s, reviewer_name = %s, reviewed_at = %s WHERE id = %s",
            (b_rs["state"], b_rs.get("reviewed_until_ms"), b_rs.get("reviewer"), b_rs.get("reviewed_at"), recording_id),
        )
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=[],
            before_obj={"undone_op": op},
            after_obj={"restored_review_status": b_rs},
        )

    if op == "accept_all_suggestions":
        diffs = list(reversed(before["diffs"]))
        # Verifiera att varje berört segment har kvar sin senaste post_seg_rev
        latest_rev_by_seg: dict[str, int] = {}
        for d in before["diffs"]:
            latest_rev_by_seg[d["segment_id"]] = int(d["post_seg_rev"])
        for seg_id, expected_rev in latest_rev_by_seg.items():
            s = cur.fetchone("SELECT seg_rev, deleted_at FROM segments WHERE id = %s", (seg_id,))
            if not s or s["deleted_at"] is not None or int(s["seg_rev"]) != expected_rev:
                _conflict("UNDO_CONFLICT", "Kan inte ångra 'Godkänn alla' eftersom ett segment ändrats efteråt.")
        # Återställ varje segment till sitt första before_text/before_edited
        first_by_seg: dict[str, dict[str, Any]] = {}
        for d in before["diffs"]:
            if d["segment_id"] not in first_by_seg:
                first_by_seg[d["segment_id"]] = d
        restored = []
        for seg_id, d in first_by_seg.items():
            nr = latest_rev_by_seg[seg_id] + 1
            cur.execute(
                "UPDATE segments SET text = %s, edited = %s, seg_rev = %s WHERE id = %s",
                (d["before_text"], d["before_edited"], nr, seg_id),
            )
            u = cur.fetchone("SELECT * FROM segments WHERE id = %s", (seg_id,))
            if u:
                restored.append(_serialize_segment(u))
        for d in diffs:
            cur.execute("UPDATE suggestions SET status = 'pending', resolved_by = NULL, resolved_at = NULL WHERE id = %s", (d["suggestion_id"],))
        return _append_event(
            cur,
            recording_id=recording_id,
            prev_rev=prev_rev,
            prev_hash=prev_hash,
            client_op_id=client_op_id,
            user=user,
            op_type="undo",
            undoes_event_id=ev["id"],
            affected_segment_ids=list(first_by_seg.keys()),
            before_obj={"undone_op": op},
            after_obj={"restored_segments": restored},
        )

    raise HTTPException(status_code=400, detail=f"Ångra stöds inte för operationstypen {op}.")


def acquire_or_renew_lease(
    cur: CursorWrapper,
    *,
    recording_id: str,
    segment_id: str,
    user: dict[str, Any],
    force: bool = False,
    ttl_seconds: int = 30,
) -> dict[str, Any]:
    now = utcnow_iso()
    exp = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    cur.execute("DELETE FROM segment_leases WHERE recording_id = %s AND expires_at <= %s", (recording_id, now))
    existing = cur.fetchone(
        "SELECT * FROM segment_leases WHERE recording_id = %s AND segment_id = %s",
        (recording_id, segment_id),
    )
    if existing and existing["user_id"] != user["id"] and not force:
        _conflict(
            "SEGMENT_LOCKED",
            f"{existing['user_name']} redigerar detta stycke just nu.",
            {"locked_by": existing["user_name"], "locked_by_id": existing["user_id"], "expires_at": existing["expires_at"]},
        )
    if existing:
        cur.execute(
            "UPDATE segment_leases SET user_id = %s, user_name = %s, expires_at = %s WHERE recording_id = %s AND segment_id = %s",
            (user["id"], user["display_name"], exp, recording_id, segment_id),
        )
    else:
        cur.execute(
            "INSERT INTO segment_leases (recording_id, segment_id, user_id, user_name, expires_at) VALUES (%s, %s, %s, %s, %s)",
            (recording_id, segment_id, user["id"], user["display_name"], exp),
        )
    return {"segment_id": segment_id, "user_id": user["id"], "user_name": user["display_name"], "expires_at": exp}
