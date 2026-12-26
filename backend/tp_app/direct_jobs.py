"""Ephemeral zero-retention Direct Transcription Job API for Foyflow Desktop.

Isolated completely from collaborative portal cases/recordings:
- Authenticates strictly via purpose-scoped Bearer JWT (`purpose=tp_direct`, `aud=tp-direct`).
- Never persists transcript text in PostgreSQL (stored strictly on ephemeral disk under
  `storage_dir/direct_tmp/{job_id}/result.json` until fetched/purged).
- Deletes raw uploaded audio & chunks immediately on complete/fail/cancel.
- Sweeps abandoned uploads, unfetched results, and orphan temp directories via TTL.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .audit import log_security_event
from .auth import authenticate_direct_bearer
from .config import Settings
from .db import CursorWrapper, Database, new_uuid7, utcnow_iso
from .uploads import ALLOWED_EXTS, probe_audio_media

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ALLOWED_LANGUAGES = {"sv", "en", "no", "nb", "nn", "da", "fi", "de", "fr", "es", "pl", "auto"}
MAX_TRACK_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB per track
MAX_JOB_BYTES = 3 * 1024 * 1024 * 1024    # 3 GiB total
MIN_CHUNK_BYTES = 64 * 1024
MAX_CHUNK_BYTES = 16 * 1024 * 1024
MAX_ACTIVE_PER_USER = 2
MAX_HOURLY_PER_USER = 20
MAX_GLOBAL_ACTIVE = 20
UPLOAD_TTL_MIN = 30
ACTIVE_TTL_MIN = 180
RESULT_TTL_MIN = 60
FETCHED_GRACE_MIN = 5
FAILED_TTL_MIN = 15

_AUTH_FAIL_LOCK = threading.Lock()
_AUTH_FAIL_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_AUTH_FAIL_MAX_BUCKETS = 1000


class DirectTrackInit(BaseModel):
    role: Literal["mono", "microphone", "system"]
    filename: str = Field(min_length=1, max_length=255)
    total_size: int = Field(gt=0)
    chunk_size: int = Field(default=8 * 1024 * 1024, ge=MIN_CHUNK_BYTES, le=MAX_CHUNK_BYTES)
    speaker_label: str = Field(default="", max_length=120)
    offset_ms: int = Field(default=0, ge=-3_600_000, le=86_400_000)
    expected_sha256: str = Field(default="", max_length=64)


class DirectJobCreateReq(BaseModel):
    mode: Literal["single", "dual_track"] = "single"
    language: str = Field(default="sv", max_length=12)
    diarize: bool = True
    initial_prompt: str = Field(default="", max_length=1000)
    tracks: list[DirectTrackInit] = Field(min_length=1, max_length=2)


class DirectWorkerClaimReq(BaseModel):
    worker_id: str = Field(min_length=1, max_length=120)


class DirectWorkerProgressReq(BaseModel):
    worker_id: str = Field(min_length=1, max_length=120)
    stage: str = Field(min_length=1, max_length=40)
    progress_pct: int = Field(ge=0, le=100)
    progress_label: str = Field(default="", max_length=240)


class DirectWorkerCompleteReq(BaseModel):
    worker_id: str = Field(min_length=1, max_length=120)
    duration_ms: int = Field(ge=0)
    detected_language: str = Field(default="", max_length=16)
    detected_language_probability: float | None = None
    model: str = Field(default="KBLab/kb-whisper-large", max_length=120)
    engine: str = Field(default="faster-whisper", max_length=120)
    speakers: list[dict[str, Any]] = Field(default_factory=list)
    segments: list[dict[str, Any]] = Field(default_factory=list)


class DirectWorkerFailReq(BaseModel):
    worker_id: str = Field(default="", max_length=120)
    error_message: str = Field(default="Okänt fel")


def _future_iso(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _direct_root(settings: Settings) -> Path:
    root = (settings.storage_dir / "direct_tmp").resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o750)
    except OSError:
        pass
    return root


def _validate_job_id(job_id: str) -> str:
    if not UUID_RE.match(job_id or ""):
        raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
    return job_id


def _job_dir(settings: Settings, job_id: str) -> Path:
    _validate_job_id(job_id)
    root = _direct_root(settings)
    d = (root / job_id).resolve()
    if not d.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Ogiltig jobbsökväg.")
    return d


def _safe_rmtree(path: Path, root: Path) -> None:
    try:
        resolved = path.resolve()
        if resolved == root or not resolved.is_relative_to(root):
            return
        if resolved.exists():
            shutil.rmtree(resolved, ignore_errors=True)
    except Exception:
        pass


def _delete_job_audio(settings: Settings, job_id: str) -> None:
    root = _direct_root(settings)
    _safe_rmtree(_job_dir(settings, job_id) / "tracks", root)


def _delete_job_all_files(settings: Settings, job_id: str) -> None:
    root = _direct_root(settings)
    _safe_rmtree(_job_dir(settings, job_id), root)


def _client_ip(request: Request) -> str:
    host = (request.client.host if request.client else "unknown") or "unknown"
    if host in ("127.0.0.1", "::1", "localhost"):
        # Trust only the rightmost X-Forwarded-For entry appended by the loopback proxy.
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                return parts[-1]
    return host


def _check_auth_rate_limit(request: Request) -> None:
    ip = _client_ip(request)
    now = time.monotonic()
    with _AUTH_FAIL_LOCK:
        q = _AUTH_FAIL_BUCKETS.get(ip)
        if not q:
            return
        while q and now - q[0] > 60.0:
            q.popleft()
        if not q:
            _AUTH_FAIL_BUCKETS.pop(ip, None)
            return
        if len(q) >= 20:
            raise HTTPException(status_code=429, detail="För många misslyckade inloggningsförsök.")


def _record_auth_failure(request: Request) -> None:
    ip = _client_ip(request)
    now = time.monotonic()
    with _AUTH_FAIL_LOCK:
        if len(_AUTH_FAIL_BUCKETS) >= _AUTH_FAIL_MAX_BUCKETS and ip not in _AUTH_FAIL_BUCKETS:
            stale = [k for k, v in _AUTH_FAIL_BUCKETS.items() if not v or now - v[-1] > 60.0]
            for k in stale:
                _AUTH_FAIL_BUCKETS.pop(k, None)
            # Hard cap: evict oldest bucket even if all are within 60 s
            while len(_AUTH_FAIL_BUCKETS) >= _AUTH_FAIL_MAX_BUCKETS:
                oldest_key = min(
                    _AUTH_FAIL_BUCKETS.keys(),
                    key=lambda k: _AUTH_FAIL_BUCKETS[k][-1] if _AUTH_FAIL_BUCKETS[k] else 0.0,
                )
                _AUTH_FAIL_BUCKETS.pop(oldest_key, None)
        _AUTH_FAIL_BUCKETS[ip].append(now)


def purge_expired_direct_jobs(db: Database, settings: Settings) -> int:
    """Remove expired direct jobs from DB + ephemeral disk and sweep orphan temp dirs."""
    now = utcnow_iso()
    root = _direct_root(settings)
    purged_ids: list[str] = []
    with db.transaction(write=True) as cur:
        lock_sql = " FOR UPDATE SKIP LOCKED" if settings.is_postgres else ""
        rows = cur.fetchall(
            f"""
            SELECT id FROM direct_jobs
            WHERE expires_at <= %s
              AND NOT (status IN ('preparing_audio', 'transcribing', 'diarizing') AND lease_expires_at > %s)
            {lock_sql}
            """,
            (now, now),
        )
        for r in rows:
            jid = str(r["id"])
            res_cur = cur.execute(
                """
                DELETE FROM direct_jobs
                WHERE id = %s
                  AND expires_at <= %s
                  AND NOT (status IN ('preparing_audio', 'transcribing', 'diarizing') AND lease_expires_at > %s)
                """,
                (jid, now, now),
            )
            if getattr(res_cur, "rowcount", 0) > 0:
                purged_ids.append(jid)
        live_rows = cur.fetchall("SELECT id FROM direct_jobs")
        live_ids = {str(r["id"]) for r in live_rows}

    for jid in purged_ids:
        _safe_rmtree(root / jid, root)

    # Sweep orphaned temp directories older than 5 minutes
    cutoff = time.time() - 300.0
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            if child.name not in live_ids:
                try:
                    if child.stat().st_mtime < cutoff:
                        _safe_rmtree(child, root)
                except OSError:
                    pass
    except OSError:
        pass
    return len(purged_ids)


def _assemble_track_sync(track_dir: Path, ext: str, total_chunks: int, total_size: int, expected_sha256: str) -> tuple[Path, str, int]:
    chunks_dir = track_dir / "chunks"
    out_path = track_dir / f"source{ext}"
    tmp_out = track_dir / f"source{ext}.part"
    h = hashlib.sha256()
    written = 0
    with open(tmp_out, "wb") as dst:
        for idx in range(total_chunks):
            part = chunks_dir / f"chunk_{idx:06d}.part"
            if not part.is_file():
                raise HTTPException(status_code=400, detail=f"Saknar del {idx} för ljudspår.")
            with open(part, "rb") as src:
                while True:
                    buf = src.read(1024 * 1024)
                    if not buf:
                        break
                    dst.write(buf)
                    h.update(buf)
                    written += len(buf)
    if written != total_size:
        tmp_out.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Filstorleken matchar inte ({written} != {total_size}).")
    digest = h.hexdigest()
    if expected_sha256 and digest.lower() != expected_sha256.lower():
        tmp_out.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="SHA-256-kontrollsumman stämmer inte.")
    ok, dur_ms = probe_audio_media(tmp_out)
    if not ok:
        tmp_out.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Filen innehåller inget giltigt ljudspår.")
    os.replace(tmp_out, out_path)
    try:
        os.chmod(out_path, 0o440)
    except OSError:
        pass
    return out_path, digest, dur_ms


def _purge_job_bg(db: Database, settings: Settings, job_id: str, actor_id: str, actor_name: str, reason: str) -> None:
    _delete_job_all_files(settings, job_id)
    try:
        with db.transaction(write=True) as cur:
            cur.execute("DELETE FROM direct_jobs WHERE id = %s", (job_id,))
            log_security_event(
                cur,
                action="direct_job_purged",
                actor_id=actor_id,
                actor_name=actor_name,
                detail={"direct_job_id": job_id, "reason": reason},
            )
    except Exception:
        pass


def register_direct_job_routes(
    app: FastAPI,
    db: Database,
    cfg: Settings,
    *,
    require_worker: Callable[[Request], None],
) -> None:
    def _auth_client(request: Request) -> dict[str, Any]:
        _check_auth_rate_limit(request)
        try:
            return authenticate_direct_bearer(request, db, cfg)
        except HTTPException as exc:
            if exc.status_code in (401, 403):
                _record_auth_failure(request)
            raise

    @app.get("/api/direct/capabilities")
    def direct_capabilities(request: Request):
        _auth_client(request)
        return {
            "available": True,
            "modes": ["single", "dual_track"],
            "max_track_bytes": MAX_TRACK_BYTES,
            "max_job_bytes": MAX_JOB_BYTES,
            "default_chunk_bytes": 8 * 1024 * 1024,
            "allowed_extensions": sorted(ALLOWED_EXTS),
            "languages": sorted(ALLOWED_LANGUAGES),
        }

    @app.post("/api/direct/jobs", status_code=201)
    def direct_create_job(body: DirectJobCreateReq, request: Request):
        user = _auth_client(request)
        lang = (body.language or "sv").strip().lower()
        if lang == "nb":
            lang = "no"
        if lang not in ALLOWED_LANGUAGES:
            raise HTTPException(status_code=400, detail=f"Språket '{lang}' stöds inte.")

        roles = [t.role for t in body.tracks]
        if body.mode == "single":
            if roles != ["mono"]:
                raise HTTPException(status_code=400, detail="Single-läge kräver exakt ett spår med role='mono'.")
        else:
            if set(roles) != {"microphone", "system"} or len(roles) != 2:
                raise HTTPException(status_code=400, detail="Dual-track-läge kräver exakt spåren 'microphone' och 'system'.")

        total_bytes = 0
        validated_tracks: list[tuple[DirectTrackInit, str, int]] = []
        for tr in body.tracks:
            ext = Path(Path(tr.filename).name).suffix.lower()
            if ext not in ALLOWED_EXTS:
                raise HTTPException(status_code=400, detail=f"Filformatet '{ext}' stöds inte.")
            if tr.total_size > MAX_TRACK_BYTES:
                raise HTTPException(status_code=400, detail="Ljudspåret överstiger maxgränsen (2 GB).")
            if tr.expected_sha256 and not re.match(r"^[0-9a-fA-F]{64}$", tr.expected_sha256):
                raise HTTPException(status_code=400, detail="Ogiltig SHA-256-kontrollsumma.")
            total_bytes += tr.total_size
            total_chunks = max(1, math.ceil(tr.total_size / tr.chunk_size))
            validated_tracks.append((tr, ext, total_chunks))

        if total_bytes > MAX_JOB_BYTES:
            raise HTTPException(status_code=400, detail="Total filstorlek överstiger maxgränsen (3 GB).")

        root = _direct_root(cfg)
        free_bytes = shutil.disk_usage(root).free
        if free_bytes < total_bytes * 2 + 512 * 1024 * 1024:
            raise HTTPException(status_code=507, detail="Otillräckligt tillfälligt diskutrymme på servern.")

        now = utcnow_iso()
        hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        expires_at = _future_iso(UPLOAD_TTL_MIN)
        job_id = new_uuid7()

        with db.transaction(write=True) as cur:
            if cfg.is_postgres:
                cur.execute("SELECT pg_advisory_xact_lock(7192837466)")
                cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user["id"],))
            active_statuses = ("uploading", "assembling", "queued", "preparing_audio", "transcribing", "diarizing")
            placeholders = ", ".join(["%s"] * len(active_statuses))
            user_active = cur.fetchone(
                f"SELECT COUNT(*) AS n FROM direct_jobs WHERE owner_user_id = %s AND status IN ({placeholders})",
                (user["id"], *active_statuses),
            )
            if user_active and int(user_active["n"]) >= MAX_ACTIVE_PER_USER:
                raise HTTPException(status_code=429, detail="Du har redan max antal aktiva transkriberingar igång.")

            user_hourly = cur.fetchone(
                """
                SELECT COUNT(*) AS n
                FROM security_audit_events
                WHERE actor_id = %s AND action = 'direct_job_created' AND created_at >= %s
                """,
                (user["id"], hour_ago),
            )
            if user_hourly and int(user_hourly["n"]) >= MAX_HOURLY_PER_USER:
                raise HTTPException(status_code=429, detail="Gränsen för antal transkriberingar per timme har nåtts.")

            global_active = cur.fetchone(
                f"SELECT COUNT(*) AS n FROM direct_jobs WHERE status IN ({placeholders})",
                active_statuses,
            )
            if global_active and int(global_active["n"]) >= MAX_GLOBAL_ACTIVE:
                raise HTTPException(status_code=503, detail="Transkriberingskön är full just nu. Försök igen om en stund.", headers={"Retry-After": "30"})

            cur.execute(
                """
                INSERT INTO direct_jobs
                  (id, owner_user_id, mode, language, diarize, initial_prompt, status, stage, progress_pct, progress_label, expires_at, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'uploading', 'uploading', 0, 'Väntar på ljudfil…', %s, %s, %s)
                """,
                (job_id, user["id"], body.mode, lang, bool(body.diarize), body.initial_prompt.strip(), expires_at, now, now),
            )
            tracks_out: dict[str, Any] = {}
            for tr, ext, total_chunks in validated_tracks:
                tid = new_uuid7()
                cur.execute(
                    """
                    INSERT INTO direct_job_tracks
                      (id, job_id, track_role, speaker_label, offset_ms, ext, total_size, chunk_size, expected_sha256, received_chunks, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '[]', 'uploading')
                    """,
                    (tid, job_id, tr.role, tr.speaker_label.strip(), int(tr.offset_ms), ext, int(tr.total_size), int(tr.chunk_size), tr.expected_sha256.lower()),
                )
                tracks_out[tr.role] = {"chunk_size": tr.chunk_size, "total_chunks": total_chunks}

            log_security_event(
                cur,
                action="direct_job_created",
                actor_id=user["id"],
                actor_name=user["display_name"],
                detail={"direct_job_id": job_id, "mode": body.mode, "language": lang},
            )

        jdir = _job_dir(cfg, job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(jdir, 0o750)
        except OSError:
            pass
        for tr, _, _ in validated_tracks:
            (jdir / "tracks" / tr.role / "chunks").mkdir(parents=True, exist_ok=True)

        return {"job_id": job_id, "status": "uploading", "expires_at": expires_at, "tracks": tracks_out}

    @app.put("/api/direct/jobs/{job_id}/tracks/{track_role}/chunks/{chunk_index}")
    async def direct_upload_chunk(
        job_id: str,
        track_role: Literal["mono", "microphone", "system"],
        chunk_index: int,
        request: Request,
    ):
        def _authorize_and_prepare() -> tuple[dict[str, Any], int, int]:
            u = _auth_client(request)
            _validate_job_id(job_id)
            with db.transaction(write=False) as cur:
                job = cur.fetchone("SELECT id, status FROM direct_jobs WHERE id = %s AND owner_user_id = %s", (job_id, u["id"]))
                if not job:
                    raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
                if job["status"] != "uploading":
                    raise HTTPException(status_code=409, detail="Jobbet tar inte längre emot delar.")
                tr = cur.fetchone("SELECT id, total_size, chunk_size FROM direct_job_tracks WHERE job_id = %s AND track_role = %s", (job_id, track_role))
                if not tr:
                    raise HTTPException(status_code=404, detail="Ljudspåret hittades inte.")
            total_size = int(tr["total_size"])
            chunk_size = int(tr["chunk_size"])
            total_chunks = max(1, math.ceil(total_size / chunk_size))
            if chunk_index < 0 or chunk_index >= total_chunks:
                raise HTTPException(status_code=400, detail="Ogiltigt delindex.")
            expected_len = total_size - chunk_index * chunk_size if chunk_index == total_chunks - 1 else chunk_size
            return u, total_chunks, expected_len

        user, total_chunks, expected_len = await asyncio.to_thread(_authorize_and_prepare)

        payload = bytearray()
        async for block in request.stream():
            if not block:
                continue
            if len(payload) + len(block) > expected_len:
                raise HTTPException(status_code=413, detail="Delen överskrider förväntad storlek.")
            payload.extend(block)
        if len(payload) != expected_len:
            raise HTTPException(status_code=400, detail=f"Ofullständig del ({len(payload)} != {expected_len}).")

        def _write_and_record() -> int:
            chunks_dir = _job_dir(cfg, job_id) / "tracks" / track_role / "chunks"
            if not chunks_dir.is_dir():
                raise HTTPException(status_code=409, detail="Jobbet tar inte längre emot delar.")
            tmp_file = chunks_dir / f"chunk_{chunk_index:06d}.part.{os.getpid()}.{time.time_ns()}.tmp"
            dst_file = chunks_dir / f"chunk_{chunk_index:06d}.part"
            try:
                tmp_file.write_bytes(payload)
            except FileNotFoundError:
                raise HTTPException(status_code=409, detail="Jobbet avbröts under uppladdningen.")
            except Exception:
                tmp_file.unlink(missing_ok=True)
                raise

            now = utcnow_iso()
            new_exp = _future_iso(UPLOAD_TTL_MIN)
            replaced = False
            try:
                with db.transaction(write=True) as cur:
                    lock_sql = " FOR UPDATE" if cfg.is_postgres else ""
                    job_row = cur.fetchone(
                        f"SELECT status FROM direct_jobs WHERE id = %s AND owner_user_id = %s{lock_sql}",
                        (job_id, user["id"]),
                    )
                    if not job_row or job_row["status"] != "uploading":
                        raise HTTPException(status_code=409, detail="Jobbet avbröts under uppladdningen.")
                    tr_row = cur.fetchone(
                        f"SELECT id, received_chunks FROM direct_job_tracks WHERE job_id = %s AND track_role = %s{lock_sql}",
                        (job_id, track_role),
                    )
                    if not tr_row:
                        raise HTTPException(status_code=404, detail="Ljudspåret hittades inte.")
                    if not chunks_dir.is_dir():
                        raise HTTPException(status_code=409, detail="Jobbet avbröts under uppladdningen.")
                    os.replace(tmp_file, dst_file)
                    replaced = True
                    received = set(json.loads(tr_row["received_chunks"] or "[]"))
                    received.add(chunk_index)
                    cur.execute(
                        "UPDATE direct_job_tracks SET received_chunks = %s WHERE id = %s",
                        (json.dumps(sorted(received)), tr_row["id"]),
                    )
                    cur.execute("UPDATE direct_jobs SET updated_at = %s, expires_at = %s WHERE id = %s", (now, new_exp, job_id))
                    return len(received)
            finally:
                if not replaced:
                    tmp_file.unlink(missing_ok=True)

        received_count = await asyncio.to_thread(_write_and_record)
        return {"ok": True, "received": received_count, "total_chunks": total_chunks}

    @app.post("/api/direct/jobs/{job_id}/start")
    async def direct_start_job(job_id: str, request: Request):
        user = _auth_client(request)
        _validate_job_id(job_id)
        now = utcnow_iso()
        with db.transaction(write=True) as cur:
            lock_sql = " FOR UPDATE" if cfg.is_postgres else ""
            job = cur.fetchone(f"SELECT * FROM direct_jobs WHERE id = %s AND owner_user_id = %s{lock_sql}", (job_id, user["id"]))
            if not job:
                raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
            if job["status"] != "uploading":
                raise HTTPException(status_code=409, detail="Jobbet är redan startat eller avslutat.")
            tracks = cur.fetchall("SELECT * FROM direct_job_tracks WHERE job_id = %s ORDER BY track_role", (job_id,))
            if not tracks:
                raise HTTPException(status_code=400, detail="Inga ljudspår registrerade.")
            for tr in tracks:
                total_chunks = max(1, math.ceil(int(tr["total_size"]) / int(tr["chunk_size"])))
                received = set(json.loads(tr["received_chunks"] or "[]"))
                if len(received) < total_chunks:
                    raise HTTPException(status_code=400, detail=f"Spåret '{tr['track_role']}' saknar delar ({len(received)}/{total_chunks}).")
            cur.execute("UPDATE direct_jobs SET status = 'assembling', stage = 'assembling', updated_at = %s WHERE id = %s", (now, job_id))

        assembled_info: list[tuple[str, str, str, int, Path]] = []
        try:
            for tr in tracks:
                tdir = _job_dir(cfg, job_id) / "tracks" / str(tr["track_role"])
                total_chunks = max(1, math.ceil(int(tr["total_size"]) / int(tr["chunk_size"])))
                out_path, digest, dur_ms = await asyncio.to_thread(
                    _assemble_track_sync,
                    tdir,
                    str(tr["ext"]),
                    total_chunks,
                    int(tr["total_size"]),
                    str(tr["expected_sha256"] or ""),
                )
                rel = str(out_path.relative_to(cfg.storage_dir.resolve()))
                assembled_info.append((str(tr["id"]), rel, digest, dur_ms, tdir / "chunks"))
        except HTTPException as exc:
            if exc.status_code == 400:
                _delete_job_audio(cfg, job_id)
                fail_exp = _future_iso(FAILED_TTL_MIN)
                with db.transaction(write=True) as cur:
                    cur.execute(
                        """
                        UPDATE direct_jobs
                        SET status = 'failed', stage = 'failed', progress_label = 'Misslyckades',
                            initial_prompt = '', error_message = %s, expires_at = %s, updated_at = %s
                        WHERE id = %s AND status = 'assembling'
                        """,
                        (str(exc.detail)[:2000], fail_exp, utcnow_iso(), job_id),
                    )
            else:
                with db.transaction(write=True) as cur:
                    cur.execute(
                        "UPDATE direct_jobs SET status = 'uploading', stage = 'uploading', updated_at = %s WHERE id = %s AND status = 'assembling'",
                        (utcnow_iso(), job_id),
                    )
            raise
        except Exception:
            with db.transaction(write=True) as cur:
                cur.execute(
                    "UPDATE direct_jobs SET status = 'uploading', stage = 'uploading', updated_at = %s WHERE id = %s AND status = 'assembling'",
                    (utcnow_iso(), job_id),
                )
            raise

        for _, _, _, _, chunks_dir in assembled_info:
            shutil.rmtree(chunks_dir, ignore_errors=True)

        q_now = utcnow_iso()
        q_exp = _future_iso(ACTIVE_TTL_MIN)
        max_dur = max((d for _, _, _, d, _ in assembled_info), default=0)
        queued = False
        with db.transaction(write=True) as cur:
            lock_sql = " FOR UPDATE" if cfg.is_postgres else ""
            current_row = cur.fetchone(
                f"SELECT status FROM direct_jobs WHERE id = %s{lock_sql}",
                (job_id,),
            )
            if current_row and current_row["status"] == "assembling":
                cur.execute(
                    """
                    UPDATE direct_jobs
                    SET status = 'queued', stage = 'queued', progress_pct = 2, progress_label = 'I kö för transkribering…',
                        duration_ms = %s, expires_at = %s, updated_at = %s
                    WHERE id = %s AND status = 'assembling'
                    """,
                    (max_dur, q_exp, q_now, job_id),
                )
                for tid, rel, digest, dur_ms, _ in assembled_info:
                    cur.execute(
                        "UPDATE direct_job_tracks SET assembled_relpath = %s, sha256 = %s, duration_ms = %s, status = 'ready' WHERE id = %s",
                        (rel, digest, dur_ms, tid),
                    )
                queued = True
        if not queued:
            _delete_job_audio(cfg, job_id)
            raise HTTPException(status_code=409, detail="Jobbet avbröts under sammansättningen.")
        return {"job_id": job_id, "status": "queued", "duration_ms": max_dur}

    @app.get("/api/direct/jobs/{job_id}")
    def direct_job_status(job_id: str, request: Request):
        user = _auth_client(request)
        _validate_job_id(job_id)
        with db.transaction(write=False) as cur:
            job = cur.fetchone("SELECT * FROM direct_jobs WHERE id = %s AND owner_user_id = %s", (job_id, user["id"]))
            if not job:
                raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
            tracks = cur.fetchall("SELECT track_role, total_size, chunk_size, received_chunks, status FROM direct_job_tracks WHERE job_id = %s", (job_id,))
            queue_pos = 0
            if job["status"] == "queued":
                row = cur.fetchone(
                    "SELECT COUNT(*) AS n FROM direct_jobs WHERE status = 'queued' AND created_at < %s",
                    (job["created_at"],),
                )
                queue_pos = (int(row["n"]) if row else 0) + 1
        tracks_status = {}
        for tr in tracks:
            tc = max(1, math.ceil(int(tr["total_size"]) / int(tr["chunk_size"])))
            tracks_status[tr["track_role"]] = {
                "status": tr["status"],
                "received_chunks": json.loads(tr["received_chunks"] or "[]"),
                "total_chunks": tc,
            }
        return {
            "job_id": job["id"],
            "mode": job["mode"],
            "language": job["language"],
            "status": job["status"],
            "stage": job["stage"],
            "progress_pct": int(job["progress_pct"] or 0),
            "progress_label": job["progress_label"] or "",
            "queue_position": queue_pos,
            "duration_ms": int(job["duration_ms"] or 0),
            "detected_language": job["detected_language"] or "",
            "error_message": job["error_message"] or "",
            "expires_at": job["expires_at"],
            "tracks": tracks_status,
        }

    @app.get("/api/direct/jobs/{job_id}/result")
    def direct_job_result(
        job_id: str,
        request: Request,
        background_tasks: BackgroundTasks,
        consume: int = Query(default=0, ge=0, le=1),
    ):
        user = _auth_client(request)
        _validate_job_id(job_id)
        now = utcnow_iso()
        grace_exp = _future_iso(FETCHED_GRACE_MIN)
        with db.transaction(write=True) as cur:
            job = cur.fetchone("SELECT * FROM direct_jobs WHERE id = %s AND owner_user_id = %s", (job_id, user["id"]))
            if not job:
                raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
            if job["status"] != "completed":
                raise HTTPException(status_code=409, detail=f"Resultatet är inte klart ännu (status: {job['status']}).")
            rel = str(job["result_relpath"] or "")
            sha = str(job["result_sha256"] or "")
            new_exp = min(str(job["expires_at"]), grace_exp)
            cur.execute(
                "UPDATE direct_jobs SET fetched_at = COALESCE(fetched_at, %s), expires_at = %s, updated_at = %s WHERE id = %s",
                (now, new_exp, now, job_id),
            )
            log_security_event(
                cur,
                action="direct_job_fetched",
                actor_id=user["id"],
                actor_name=user["display_name"],
                detail={"direct_job_id": job_id, "consume": bool(consume)},
            )

        res_path = (cfg.storage_dir.resolve() / rel).resolve()
        if not rel or not res_path.is_relative_to(_direct_root(cfg)) or not res_path.is_file():
            raise HTTPException(status_code=410, detail="Resultatet har redan rensats.")

        if consume == 1:
            background_tasks.add_task(_purge_job_bg, db, cfg, job_id, user["id"], user["display_name"], "consume")

        return FileResponse(
            res_path,
            media_type="application/json",
            headers={
                "X-Result-SHA256": sha,
                "Cache-Control": "private, no-store",
            },
        )

    @app.post("/api/direct/jobs/{job_id}/cancel")
    def direct_cancel_job(job_id: str, request: Request):
        user = _auth_client(request)
        _validate_job_id(job_id)
        now = utcnow_iso()
        exp = _future_iso(FAILED_TTL_MIN)
        with db.transaction(write=True) as cur:
            lock_sql = " FOR UPDATE" if cfg.is_postgres else ""
            job = cur.fetchone(f"SELECT id, status FROM direct_jobs WHERE id = %s AND owner_user_id = %s{lock_sql}", (job_id, user["id"]))
            if not job:
                raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
            if job["status"] not in ("completed", "cancelled"):
                cur.execute(
                    """
                    UPDATE direct_jobs
                    SET status = 'cancelled', stage = 'cancelled', progress_label = 'Avbruten',
                        initial_prompt = '', lease_expires_at = NULL, expires_at = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (exp, now, job_id),
                )
                log_security_event(
                    cur,
                    action="direct_job_cancelled",
                    actor_id=user["id"],
                    actor_name=user["display_name"],
                    detail={"direct_job_id": job_id},
                )
        _delete_job_audio(cfg, job_id)
        return {"ok": True, "status": "cancelled"}

    @app.delete("/api/direct/jobs/{job_id}", status_code=204)
    def direct_delete_job(job_id: str, request: Request):
        user = _auth_client(request)
        _validate_job_id(job_id)
        with db.transaction(write=True) as cur:
            job = cur.fetchone("SELECT id FROM direct_jobs WHERE id = %s AND owner_user_id = %s", (job_id, user["id"]))
            if not job:
                return Response(status_code=204)
            cur.execute("DELETE FROM direct_jobs WHERE id = %s", (job_id,))
            log_security_event(
                cur,
                action="direct_job_purged",
                actor_id=user["id"],
                actor_name=user["display_name"],
                detail={"direct_job_id": job_id, "reason": "client_delete"},
            )
        _delete_job_all_files(cfg, job_id)
        return Response(status_code=204)

    # ---------------- Internal Worker Endpoints (TP_WORKER_TOKEN only) ----------------

    @app.post("/internal/direct-jobs/claim")
    def internal_direct_claim(body: DirectWorkerClaimReq, request: Request):
        require_worker(request)
        now = utcnow_iso()
        lease_until = _future_iso(10)
        exhausted_ids: list[str] = []
        claimed_payload: dict[str, Any] | None = None
        lock_sql = " FOR UPDATE SKIP LOCKED" if cfg.is_postgres else ""
        with db.transaction(write=True) as cur:
            exhausted = cur.fetchall(
                f"""
                SELECT id FROM direct_jobs
                WHERE status IN ('preparing_audio', 'transcribing', 'diarizing')
                  AND lease_expires_at < %s AND attempts >= 3
                {lock_sql}
                """,
                (now,),
            )
            if exhausted:
                fail_exp = _future_iso(FAILED_TTL_MIN)
                for ex in exhausted:
                    ex_id = str(ex["id"])
                    res_cur = cur.execute(
                        """
                        UPDATE direct_jobs
                        SET status = 'failed', stage = 'failed', progress_label = 'Misslyckades',
                            initial_prompt = '', error_message = 'Transkriberingen avbröts upprepade gånger.',
                            lease_expires_at = NULL, expires_at = %s, updated_at = %s
                        WHERE id = %s
                          AND status IN ('preparing_audio', 'transcribing', 'diarizing')
                          AND lease_expires_at < %s AND attempts >= 3
                        """,
                        (fail_exp, now, ex_id, now),
                    )
                    if getattr(res_cur, "rowcount", 0) > 0:
                        exhausted_ids.append(ex_id)

            row = cur.fetchone(
                f"""
                SELECT *
                FROM direct_jobs
                WHERE (status = 'queued' OR (status IN ('preparing_audio', 'transcribing', 'diarizing') AND lease_expires_at < %s))
                  AND attempts < 3
                ORDER BY created_at ASC
                LIMIT 1{lock_sql}
                """,
                (now,),
            )
            if row:
                jid = str(row["id"])
                active_exp = _future_iso(ACTIVE_TTL_MIN)
                cur.execute(
                    """
                    UPDATE direct_jobs
                    SET status = 'preparing_audio', stage = 'preparing_audio', worker_id = %s,
                        lease_expires_at = %s, expires_at = %s, attempts = attempts + 1, updated_at = %s
                    WHERE id = %s
                    """,
                    (body.worker_id, lease_until, active_exp, now, jid),
                )
                tracks = cur.fetchall(
                    "SELECT track_role, speaker_label, offset_ms, assembled_relpath, duration_ms FROM direct_job_tracks WHERE job_id = %s ORDER BY track_role",
                    (jid,),
                )
                claimed_payload = {
                    "job_id": jid,
                    "mode": row["mode"],
                    "language": row["language"],
                    "diarize": bool(row["diarize"]),
                    "initial_prompt": row["initial_prompt"] or "",
                    "tracks": [
                        {
                            "role": t["track_role"],
                            "speaker_label": t["speaker_label"] or "",
                            "offset_ms": int(t["offset_ms"] or 0),
                            "relpath": t["assembled_relpath"],
                            "duration_ms": int(t["duration_ms"] or 0),
                        }
                        for t in tracks
                    ],
                }
        for ex_id in exhausted_ids:
            _delete_job_audio(cfg, ex_id)
        return {"job": claimed_payload}

    @app.post("/internal/direct-jobs/{job_id}/progress")
    def internal_direct_progress(job_id: str, body: DirectWorkerProgressReq, request: Request):
        require_worker(request)
        _validate_job_id(job_id)
        now = utcnow_iso()
        lease_until = _future_iso(10)
        stage_status = body.stage if body.stage in ("preparing_audio", "transcribing", "diarizing") else "transcribing"
        with db.transaction(write=True) as cur:
            lock_sql = " FOR UPDATE" if cfg.is_postgres else ""
            row = cur.fetchone(f"SELECT status, worker_id FROM direct_jobs WHERE id = %s{lock_sql}", (job_id,))
            if not row or row["status"] in ("cancelled", "completed", "failed") or row["worker_id"] != body.worker_id:
                raise HTTPException(status_code=409, detail="Direktjobbet har avbrutits eller övertagits.")
            active_exp = _future_iso(ACTIVE_TTL_MIN)
            cur.execute(
                """
                UPDATE direct_jobs
                SET status = %s, stage = %s, progress_pct = %s, progress_label = %s,
                    lease_expires_at = %s, expires_at = %s, updated_at = %s
                WHERE id = %s
                """,
                (stage_status, body.stage, int(body.progress_pct), body.progress_label, lease_until, active_exp, now, job_id),
            )
        return {"ok": True}

    @app.post("/internal/direct-jobs/{job_id}/complete")
    def internal_direct_complete(job_id: str, body: DirectWorkerCompleteReq, request: Request):
        require_worker(request)
        _validate_job_id(job_id)
        now = utcnow_iso()
        res_exp = _future_iso(RESULT_TTL_MIN)

        with db.transaction(write=False) as cur:
            job = cur.fetchone("SELECT id, owner_user_id, mode, language, status, worker_id FROM direct_jobs WHERE id = %s", (job_id,))
            if not job or job["status"] in ("cancelled", "completed", "failed") or job["worker_id"] != body.worker_id:
                raise HTTPException(status_code=409, detail="Direktjobbet är inte längre aktivt.")

        payload = {
            "job_id": job_id,
            "mode": job["mode"],
            "language": job["language"],
            "detected_language": body.detected_language or job["language"],
            "detected_language_probability": body.detected_language_probability,
            "duration_ms": int(body.duration_ms),
            "model": body.model,
            "engine": body.engine,
            "speakers": body.speakers,
            "segments": body.segments,
        }
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw_bytes).hexdigest()

        jdir = _job_dir(cfg, job_id)
        if not jdir.is_dir():
            raise HTTPException(status_code=409, detail="Direktjobbet har redan rensats.")
        res_path = jdir / "result.json"
        tmp_path = jdir / f"result.{os.getpid()}.{time.time_ns()}.tmp"
        try:
            tmp_path.write_bytes(raw_bytes)
            try:
                os.chmod(tmp_path, 0o640)
            except OSError:
                pass
        except FileNotFoundError:
            raise HTTPException(status_code=409, detail="Direktjobbet har redan rensats.")
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        rel_result = str(res_path.relative_to(cfg.storage_dir.resolve()))

        replaced = False
        try:
            with db.transaction(write=True) as cur:
                lock_sql = " FOR UPDATE" if cfg.is_postgres else ""
                row = cur.fetchone(f"SELECT status, worker_id, owner_user_id FROM direct_jobs WHERE id = %s{lock_sql}", (job_id,))
                if not row or row["status"] in ("cancelled", "completed", "failed") or row["worker_id"] != body.worker_id:
                    raise HTTPException(status_code=409, detail="Direktjobbet avbröts under slutförandet.")
                if not jdir.is_dir():
                    raise HTTPException(status_code=409, detail="Direktjobbet har redan rensats.")
                os.replace(tmp_path, res_path)
                replaced = True
                owner = cur.fetchone("SELECT id, display_name FROM users WHERE id = %s", (row["owner_user_id"],))
                cur.execute(
                    """
                    UPDATE direct_jobs
                    SET status = 'completed', stage = 'completed', progress_pct = 100, progress_label = 'Klar',
                        initial_prompt = '', duration_ms = %s, detected_language = %s, model = %s, engine = %s,
                        result_relpath = %s, result_sha256 = %s, lease_expires_at = NULL,
                        expires_at = %s, completed_at = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        int(body.duration_ms),
                        body.detected_language or job["language"],
                        body.model,
                        body.engine,
                        rel_result,
                        digest,
                        res_exp,
                        now,
                        now,
                        job_id,
                    ),
                )
                log_security_event(
                    cur,
                    action="direct_job_completed",
                    actor_id=str(owner["id"]) if owner else str(row["owner_user_id"]),
                    actor_name=str(owner["display_name"]) if owner else "",
                    detail={
                        "direct_job_id": job_id,
                        "mode": job["mode"],
                        "language": job["language"],
                        "duration_ms": int(body.duration_ms),
                    },
                )
        finally:
            if not replaced:
                tmp_path.unlink(missing_ok=True)

        # Stage 1 zero-retention: delete raw audio immediately!
        _delete_job_audio(cfg, job_id)
        return {"ok": True, "result_sha256": digest}

    @app.post("/internal/direct-jobs/{job_id}/fail")
    def internal_direct_fail(job_id: str, body: DirectWorkerFailReq, request: Request):
        require_worker(request)
        _validate_job_id(job_id)
        now = utcnow_iso()
        exp = _future_iso(FAILED_TTL_MIN)
        transitioned = False
        with db.transaction(write=True) as cur:
            lock_sql = " FOR UPDATE" if cfg.is_postgres else ""
            row = cur.fetchone(f"SELECT status, worker_id, owner_user_id FROM direct_jobs WHERE id = %s{lock_sql}", (job_id,))
            if not row:
                raise HTTPException(status_code=404, detail="Direktjobbet hittades inte.")
            if row["status"] in ("cancelled", "completed", "failed"):
                return {"ok": True}
            if body.worker_id and row["worker_id"] and row["worker_id"] != body.worker_id:
                raise HTTPException(status_code=409, detail="Direktjobbet har övertagits av en annan worker.")
            owner = cur.fetchone("SELECT id, display_name FROM users WHERE id = %s", (row["owner_user_id"],))
            err_text = (body.error_message.strip() or "Okänt fel")[:2000]
            cur.execute(
                """
                UPDATE direct_jobs
                SET status = 'failed', stage = 'failed', progress_label = 'Misslyckades',
                    initial_prompt = '', error_message = %s, lease_expires_at = NULL,
                    expires_at = %s, updated_at = %s
                WHERE id = %s
                """,
                (err_text, exp, now, job_id),
            )
            transitioned = True
            log_security_event(
                cur,
                action="direct_job_failed",
                actor_id=str(owner["id"]) if owner else str(row["owner_user_id"]),
                actor_name=str(owner["display_name"]) if owner else "",
                detail={"direct_job_id": job_id},
            )
        if transitioned:
            _delete_job_audio(cfg, job_id)
        return {"ok": True}
