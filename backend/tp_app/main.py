"""FastAPI-applikation för Foyen Transkriptportal (MVP v1)."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import mimetypes
import os
import re
import shlex
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .access import AccessDeniedError, check_case_access, check_recording_access
from .ai_enrich import enrich_transcript_with_local_ai, identify_speakers_with_local_ai
from .audit import log_security_event
from .auth import (
    DEV_USERS,
    clear_session_cookie,
    complete_entra_oidc,
    complete_foynet_microsoft_sso,
    create_session,
    ensure_dev_users,
    get_current_session,
    get_foynet_role,
    set_session_cookie,
    start_entra_oidc,
    start_foynet_microsoft_sso,
    sync_foynet_directory,
    verify_csrf_and_origin,
    verify_same_origin_logout,
)
from .config import Settings, load_settings
from .db import Database, new_uuid7, utcnow_iso
from .direct_jobs import purge_expired_direct_jobs, register_direct_job_routes
from .exports import build_10s_txt, build_docx_bytes, build_paragraph_txt, build_schema_v2_json, build_srt
from .fractional import initial_keys
from .ops import acquire_or_renew_lease, apply_operation, fetch_recording_snapshot
from .qc import evaluate_recording_qc
from .realtime import RealtimeBroker, format_sse
from .seed_demo import seed_demo_data
from .uploads import complete_chunked_upload, get_upload_status, init_chunked_upload, write_upload_chunk

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


class CaseCreateReq(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    case_number: str = Field("", max_length=80)
    court: str = Field("", max_length=120)
    language: str = Field("sv", max_length=16)
    initial_prompt: str = Field("", max_length=1000)


class CaseUpdateReq(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=200)
    case_number: str | None = Field(None, max_length=80)
    court: str | None = Field(None, max_length=120)
    language: str | None = Field(None, max_length=16)
    initial_prompt: str | None = Field(None, max_length=1000)
    legal_hold: bool | None = None


class RecordingUpdateReq(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=200)
    person: str | None = Field(None, max_length=120)
    role: str | None = Field(None, max_length=80)
    recording_part: str | None = Field(None, max_length=80)


class MemberReq(BaseModel):
    email: str = Field(..., min_length=3, max_length=200)
    role: str = Field("editor", pattern="^(owner|editor|viewer)$")


class DenyReq(BaseModel):
    email: str = Field(..., min_length=3, max_length=200)
    reason: str = Field("", max_length=300)


class UploadInitReq(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    total_size: int = Field(..., gt=0)
    chunk_size: int = Field(8 * 1024 * 1024, ge=64 * 1024, le=32 * 1024 * 1024)


class OpReq(BaseModel):
    op_type: str
    client_op_id: str = Field(..., min_length=8, max_length=80)
    payload: dict[str, Any] = Field(default_factory=dict)


class LeaseReq(BaseModel):
    segment_id: str
    force: bool = False


class DevLoginReq(BaseModel):
    user_id: str


class WorkerClaimReq(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=120)


class WorkerProgressReq(BaseModel):
    worker_id: str = ""
    stage: str
    progress_pct: int = Field(0, ge=0, le=100)
    progress_label: str = ""


class WorkerCompleteReq(BaseModel):
    worker_id: str = ""
    playback_relpath: str
    duration_ms: int
    model: str
    engine: str
    speakers: list[dict[str, Any]]
    segments: list[dict[str, Any]]


class WorkerFailReq(BaseModel):
    error_message: str


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    db = Database(cfg)
    broker = RealtimeBroker()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        db.init_schema()
        ensure_dev_users(db, cfg)
        if cfg.auth_mode == "foynet_microsoft":
            sync_foynet_directory(db, cfg, force=True)
        if cfg.seed_demo_on_startup:
            seed_demo_data(db, cfg)
        broker.attach_loop(asyncio.get_running_loop())
        purge_expired_direct_jobs(db, cfg)

        async def _direct_ttl_sweeper() -> None:
            while True:
                await asyncio.sleep(60.0)
                try:
                    await asyncio.to_thread(purge_expired_direct_jobs, db, cfg)
                except Exception:
                    pass

        sweeper = asyncio.create_task(_direct_ttl_sweeper())
        try:
            yield
        finally:
            sweeper.cancel()
            try:
                await sweeper
            except asyncio.CancelledError:
                pass

    app = FastAPI(title="Foyen Transkriptportal", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.broker = broker
    app.state.bg_tasks: set[asyncio.Task[Any]] = set()

    @app.exception_handler(AccessDeniedError)
    def handle_access_denied(_request: Request, exc: AccessDeniedError):
        # Committa 403/jäv-audit i en egen transaktion så den aldrig rullas tillbaka
        with db.transaction(write=True) as cur:
            log_security_event(
                cur,
                action=exc.action,
                actor_id=exc.actor_id,
                actor_name=exc.actor_name,
                case_id=exc.case_id,
                recording_id=exc.recording_id,
                detail=exc.audit_detail,
            )
        return JSONResponse(status_code=403, content={"detail": exc.detail})

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp: Response = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; media-src 'self' blob:; connect-src 'self'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'self'"
        )
        if request.url.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "private, no-store"
        elif request.url.path.startswith("/assets/"):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif request.url.path.startswith(("/fonts/", "/brand/")) or request.url.path in ("/favicon.png", "/favicon.ico"):
            resp.headers["Cache-Control"] = "public, max-age=86400"
        else:
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    def _require_auth(request: Request, *, require_csrf: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        if cfg.auth_mode == "foynet_microsoft":
            sync_foynet_directory(db, cfg)
        user, sess = get_current_session(request, db, cfg)
        if require_csrf:
            verify_csrf_and_origin(request, cfg, sess)
        return user, sess

    def _require_worker(request: Request) -> None:
        auth_hdr = request.headers.get("authorization", "")
        token = auth_hdr[7:] if auth_hdr.startswith("Bearer ") else ""
        if not token or not hmac.compare_digest(token, cfg.worker_token):
            raise HTTPException(status_code=401, detail="Ogiltig worker-token.")

    # ---------------- Hälsa ----------------
    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "db": "postgres" if cfg.is_postgres else "sqlite", "dev_auth": cfg.dev_auth}

    # ---------------- Autentisering ----------------
    @app.get("/api/auth/me")
    def auth_me(request: Request):
        try:
            user, sess = get_current_session(request, db, cfg)
            foynet_role = get_foynet_role(user)
            user_out = {
                **user,
                "foynet_role": foynet_role,
                "can_manage_settings": foynet_role in ("admin", "manager"),
            }
            return {
                "authenticated": True,
                "user": user_out,
                "csrf_token": sess["csrf_token"],
                "dev_auth": cfg.dev_auth,
                "dev_users": DEV_USERS if cfg.dev_auth else [],
            }
        except HTTPException:
            return {
                "authenticated": False,
                "user": None,
                "csrf_token": None,
                "dev_auth": cfg.dev_auth,
                "dev_users": DEV_USERS if cfg.dev_auth else [],
            }

    @app.get("/api/auth/login")
    def auth_login():
        resp = RedirectResponse(url=f"{cfg.base_path}/", status_code=302)
        if cfg.auth_mode == "foynet_microsoft":
            url = start_foynet_microsoft_sso(db, cfg, resp)
        else:
            url = start_entra_oidc(cfg, resp)
        resp.headers["location"] = url
        resp.headers["cache-control"] = "no-store"
        return resp

    @app.get("/api/auth/callback")
    async def auth_callback(
        request: Request,
        code: str = "",
        state: str = "",
        sso_id: str = "",
        oauthToken: str = "",
    ):
        resp = RedirectResponse(url=f"{cfg.base_path}/", status_code=303)
        resp.headers["cache-control"] = "no-store"
        if cfg.auth_mode == "foynet_microsoft":
            complete_foynet_microsoft_sso(request, resp, db, cfg, sso_id, oauthToken)
            return resp
        if not code or not state:
            raise HTTPException(status_code=400, detail="Saknar code/state från Entra ID.")
        await complete_entra_oidc(request, resp, db, cfg, code, state)
        return resp

    @app.post("/api/auth/dev-login")
    def auth_dev_login(body: DevLoginReq, response: Response):
        if not cfg.dev_auth:
            raise HTTPException(status_code=404, detail="Not found")
        with db.transaction(write=True) as cur:
            user = cur.fetchone("SELECT * FROM users WHERE id = %s", (body.user_id,))
            if not user:
                raise HTTPException(status_code=404, detail="Dev-användaren hittades inte.")
            sid, csrf = create_session(cur, user)
        set_session_cookie(response, cfg, sid)
        return {"user": user, "csrf_token": csrf}

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response):
        same_origin_logout = (request.headers.get("x-tp-same-origin-logout") or "").strip() == "1"
        if same_origin_logout:
            verify_same_origin_logout(request, cfg)
        sid = request.cookies.get(cfg.cookie_name)
        if sid:
            # Verify CSRF for normal portal logout, or strict same-origin headers for federated Foynet logout
            try:
                user, sess = get_current_session(request, db, cfg)
                if not same_origin_logout:
                    verify_csrf_and_origin(request, cfg, sess)
            except HTTPException as exc:
                if exc.status_code == 403:
                    raise
                user = None
            with db.transaction(write=True) as cur:
                if user:
                    log_security_event(
                        cur,
                        action="logout",
                        actor_id=user["id"],
                        actor_name=user["display_name"],
                        detail={"source": "foynet_same_origin"} if same_origin_logout else None,
                    )
                cur.execute("DELETE FROM sessions WHERE id = %s", (sid,))
        clear_session_cookie(response, cfg)
        return {"ok": True}

    # ---------------- Ärenden, behörighet & etiska väggar ----------------
    @app.get("/api/cases")
    def list_cases(request: Request):
        user, _ = _require_auth(request)
        with db.transaction(write=False) as cur:
            cases = cur.fetchall(
                """
                SELECT c.*, cm.role AS my_role,
                       (SELECT COUNT(*) FROM recordings r WHERE r.case_id = c.id AND r.archived_at IS NULL) AS recording_count
                FROM cases c
                JOIN case_members cm ON cm.case_id = c.id AND cm.user_id = %s
                WHERE c.archived_at IS NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM case_denies cd WHERE cd.case_id = c.id AND cd.user_id = %s
                  )
                ORDER BY c.updated_at DESC
                """,
                (user["id"], user["id"]),
            )
            return {"cases": cases}

    @app.post("/api/cases")
    def create_case(body: CaseCreateReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        cid = new_uuid7()
        with db.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO cases (id, title, case_number, court, language, initial_prompt, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    cid,
                    body.title.strip(),
                    body.case_number.strip(),
                    body.court.strip(),
                    (body.language or "sv").strip()[:16],
                    body.initial_prompt.strip()[:1000],
                    user["id"],
                ),
            )
            # Skapare-enbart som standard (VRGA §§ 2.2.3 & 7.12.2)
            cur.execute(
                "INSERT INTO case_members (case_id, user_id, role, added_by) VALUES (%s, %s, 'owner', %s)",
                (cid, user["id"], user["id"]),
            )
            log_security_event(cur, action="case_created", actor_id=user["id"], actor_name=user["display_name"], case_id=cid)
            row = cur.fetchone("SELECT * FROM cases WHERE id = %s", (cid,))
        return {"case": row}

    @app.patch("/api/cases/{case_id}")
    def update_case(case_id: str, body: CaseUpdateReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="owner")
            existing = cur.fetchone("SELECT * FROM cases WHERE id = %s AND archived_at IS NULL", (case_id,))
            if not existing:
                raise HTTPException(status_code=404, detail="Ärendet hittades inte.")
            new_title = body.title.strip() if body.title is not None else existing["title"]
            new_num = body.case_number.strip() if body.case_number is not None else existing["case_number"]
            new_court = body.court.strip() if body.court is not None else existing["court"]
            new_lang = body.language.strip()[:16] if body.language is not None else existing.get("language", "sv")
            new_prompt = body.initial_prompt.strip()[:1000] if body.initial_prompt is not None else existing.get("initial_prompt", "")
            new_hold = bool(body.legal_hold) if body.legal_hold is not None else bool(existing["legal_hold"])
            cur.execute(
                """
                UPDATE cases
                SET title = %s, case_number = %s, court = %s, language = %s, initial_prompt = %s, legal_hold = %s, updated_at = %s
                WHERE id = %s
                """,
                (new_title, new_num, new_court, new_lang, new_prompt, new_hold, utcnow_iso(), case_id),
            )
            log_security_event(cur, action="case_updated", actor_id=user["id"], actor_name=user["display_name"], case_id=case_id)
            row = cur.fetchone("SELECT * FROM cases WHERE id = %s", (case_id,))
        return {"case": row}

    @app.delete("/api/cases/{case_id}")
    def archive_case(case_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="owner")
            existing = cur.fetchone("SELECT legal_hold FROM cases WHERE id = %s AND archived_at IS NULL", (case_id,))
            if not existing:
                raise HTTPException(status_code=404, detail="Ärendet hittades inte.")
            if existing["legal_hold"]:
                raise HTTPException(status_code=409, detail="Ärendet har bevarandespärr (legal hold) och kan inte arkiveras.")
            now = utcnow_iso()
            cur.execute("UPDATE cases SET archived_at = %s, updated_at = %s WHERE id = %s", (now, now, case_id))
            cur.execute("UPDATE recordings SET archived_at = %s, updated_at = %s WHERE case_id = %s AND archived_at IS NULL", (now, now, case_id))
            log_security_event(cur, action="case_archived", actor_id=user["id"], actor_name=user["display_name"], case_id=case_id)
        return {"ok": True}

    @app.get("/api/cases/{case_id}")
    def get_case(case_id: str, request: Request):
        user, _ = _require_auth(request)
        if cfg.auth_mode == "foynet_microsoft":
            sync_foynet_directory(db, cfg)
        with db.transaction(write=True) as cur:
            dec = check_case_access(cur, case_id=case_id, user=user, min_role="viewer")
            case_row = cur.fetchone("SELECT * FROM cases WHERE id = %s AND archived_at IS NULL", (case_id,))
            if not case_row:
                raise HTTPException(status_code=404, detail="Ärendet hittades inte.")
            recs = cur.fetchall(
                """
                SELECT r.id, r.slug, r.title, r.person, r.role, r.recording_part, r.sort_order,
                       r.original_filename, r.original_relpath, r.duration_ms, r.status,
                       r.progress_pct, r.progress_label, r.error_message,
                       r.review_state, r.rev, r.created_at, r.updated_at,
                       (SELECT u.total_size FROM uploads u WHERE u.recording_id = r.id ORDER BY u.created_at DESC LIMIT 1) AS upload_size
                FROM recordings r
                WHERE r.case_id = %s AND r.archived_at IS NULL
                ORDER BY r.sort_order ASC, r.created_at ASC
                """,
                (case_id,),
            )
            for rec_row in recs:
                rel = str(rec_row.pop("original_relpath", "") or "")
                up_sz = rec_row.pop("upload_size", None)
                size_bytes: int | None = int(up_sz) if up_sz else None
                if rel:
                    p = (cfg.storage_dir / rel).resolve()
                    if p.is_file() and p.is_relative_to(cfg.storage_dir):
                        try:
                            size_bytes = p.stat().st_size
                        except OSError:
                            pass
                rec_row["file_size_bytes"] = size_bytes
            members = cur.fetchall(
                """
                SELECT u.id, u.email, u.display_name, cm.role, cm.created_at
                FROM case_members cm JOIN users u ON u.id = cm.user_id
                WHERE cm.case_id = %s ORDER BY cm.created_at ASC
                """,
                (case_id,),
            )
            # Begränsa byråkatalog och känsliga jävsskäl till ägare (owner)
            if dec.role == "owner":
                denies = cur.fetchall(
                    """
                    SELECT u.id, u.email, u.display_name, cd.reason, cd.created_at
                    FROM case_denies cd JOIN users u ON u.id = cd.user_id
                    WHERE cd.case_id = %s ORDER BY cd.created_at ASC
                    """,
                    (case_id,),
                )
                all_users = cur.fetchall("SELECT id, email, display_name FROM users WHERE suspended = %s ORDER BY display_name", (False,))
            else:
                denies = []
                all_users = []
            log_security_event(cur, action="case_viewed", actor_id=user["id"], actor_name=user["display_name"], case_id=case_id)
        return {"case": case_row, "my_role": dec.role, "recordings": recs, "members": members, "denies": denies, "directory": all_users}

    @app.get("/api/cases/{case_id}/search")
    def search_case_hearings(case_id: str, request: Request, q: str = Query(..., min_length=1, max_length=200)):
        """Sök i alla förhör i ärendet (stöder flera ord och citattecken)."""
        user, _ = _require_auth(request)
        try:
            terms = [t.lower() for t in shlex.split(q) if t.strip()]
        except ValueError:
            terms = [t.lower() for t in q.split() if t.strip()]
        if not terms:
            return {"query": q, "matches": []}
        with db.transaction(write=False) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="viewer")
            rows = cur.fetchall(
                """
                SELECT r.id AS recording_id, r.title AS recording_title,
                       s.id AS segment_id, s.start_ms, s.end_ms, s.text,
                       sp.name AS speaker_name
                FROM recordings r
                JOIN segments s ON s.recording_id = r.id AND s.deleted_at IS NULL
                LEFT JOIN speakers sp ON sp.id = s.speaker_id AND sp.deleted_at IS NULL
                WHERE r.case_id = %s AND r.archived_at IS NULL
                ORDER BY r.sort_order ASC, r.created_at ASC, s.order_key COLLATE "C" ASC
                """,
                (case_id,),
            )
        matches: list[dict[str, Any]] = []
        for row in rows:
            hay = f"{row['text']} {row.get('speaker_name') or ''}".lower()
            if all(t in hay for t in terms):
                matches.append({
                    "recording_id": row["recording_id"],
                    "recording_title": row["recording_title"],
                    "segment_id": row["segment_id"],
                    "start_ms": int(row["start_ms"]),
                    "end_ms": int(row["end_ms"]),
                    "speaker_name": row.get("speaker_name") or "Okänd",
                    "text": row["text"],
                })
                if len(matches) >= 200:
                    break
        return {"query": q, "total": len(matches), "matches": matches}

    @app.patch("/api/recordings/{recording_id}")
    def update_recording(recording_id: str, body: RecordingUpdateReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role="editor")
            new_title = body.title.strip() if body.title is not None else rec["title"]
            new_person = body.person.strip() if body.person is not None else rec["person"]
            new_role = body.role.strip() if body.role is not None else rec["role"]
            new_part = body.recording_part.strip() if body.recording_part is not None else rec["recording_part"]
            cur.execute(
                """
                UPDATE recordings SET title = %s, person = %s, role = %s, recording_part = %s, updated_at = %s
                WHERE id = %s
                """,
                (new_title, new_person, new_role, new_part, utcnow_iso(), recording_id),
            )
            log_security_event(cur, action="recording_updated", actor_id=user["id"], actor_name=user["display_name"], case_id=rec["case_id"], recording_id=recording_id)
            row = cur.fetchone("SELECT * FROM recordings WHERE id = %s", (recording_id,))
        return {"recording": row}

    @app.delete("/api/recordings/{recording_id}")
    def archive_recording(recording_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role="owner")
            c_row = cur.fetchone("SELECT legal_hold FROM cases WHERE id = %s", (rec["case_id"],))
            if c_row and c_row["legal_hold"]:
                raise HTTPException(status_code=409, detail="Ärendet har bevarandespärr (legal hold) och förhör kan inte arkiveras.")
            now = utcnow_iso()
            cur.execute("UPDATE recordings SET archived_at = %s, updated_at = %s WHERE id = %s", (now, now, recording_id))
            cur.execute("DELETE FROM segment_leases WHERE recording_id = %s", (recording_id,))
            log_security_event(cur, action="recording_archived", actor_id=user["id"], actor_name=user["display_name"], case_id=rec["case_id"], recording_id=recording_id)
        return {"ok": True}

    @app.post("/api/cases/{case_id}/members")
    def add_case_member(case_id: str, body: MemberReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="owner")
            target = cur.fetchone("SELECT * FROM users WHERE LOWER(email) = %s", (body.email.strip().lower(),))
            if not target:
                raise HTTPException(status_code=404, detail="Användaren hittades inte i Foyen-katalogen.")
            existing = cur.fetchone("SELECT role FROM case_members WHERE case_id = %s AND user_id = %s", (case_id, target["id"]))
            if existing:
                cur.execute("UPDATE case_members SET role = %s WHERE case_id = %s AND user_id = %s", (body.role, case_id, target["id"]))
            else:
                cur.execute(
                    "INSERT INTO case_members (case_id, user_id, role, added_by) VALUES (%s, %s, %s, %s)",
                    (case_id, target["id"], body.role, user["id"]),
                )
            cur.execute("UPDATE cases SET policy_epoch = policy_epoch + 1, updated_at = %s WHERE id = %s", (utcnow_iso(), case_id))
            if body.role == "viewer":
                cur.execute(
                    "DELETE FROM segment_leases WHERE user_id = %s AND recording_id IN (SELECT id FROM recordings WHERE case_id = %s)",
                    (target["id"], case_id),
                )
            log_security_event(
                cur,
                action="member_updated",
                actor_id=user["id"],
                actor_name=user["display_name"],
                case_id=case_id,
                detail={"target_user_id": target["id"], "role": body.role},
            )
        return {"ok": True}

    @app.delete("/api/cases/{case_id}/members/{target_user_id}")
    def remove_case_member(case_id: str, target_user_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="owner")
            if target_user_id == user["id"]:
                owners = cur.fetchone("SELECT COUNT(*) AS c FROM case_members WHERE case_id = %s AND role = 'owner'", (case_id,))
                if owners and int(owners["c"]) <= 1:
                    raise HTTPException(status_code=400, detail="Ärendet måste ha minst en ägare.")
            cur.execute("DELETE FROM case_members WHERE case_id = %s AND user_id = %s", (case_id, target_user_id))
            cur.execute(
                "DELETE FROM segment_leases WHERE user_id = %s AND recording_id IN (SELECT id FROM recordings WHERE case_id = %s)",
                (target_user_id, case_id),
            )
            cur.execute("UPDATE cases SET policy_epoch = policy_epoch + 1, updated_at = %s WHERE id = %s", (utcnow_iso(), case_id))
            log_security_event(
                cur,
                action="member_removed",
                actor_id=user["id"],
                actor_name=user["display_name"],
                case_id=case_id,
                detail={"target_user_id": target_user_id},
            )
        broker.revoke_user_on_case(case_id, target_user_id)
        return {"ok": True}

    @app.post("/api/cases/{case_id}/denies")
    def add_ethical_wall(case_id: str, body: DenyReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="owner")
            target = cur.fetchone("SELECT * FROM users WHERE LOWER(email) = %s", (body.email.strip().lower(),))
            if not target:
                raise HTTPException(status_code=404, detail="Användaren hittades inte.")
            if target["id"] == user["id"]:
                raise HTTPException(status_code=400, detail="Du kan inte jävsspärra dig själv.")
            exists = cur.fetchone("SELECT 1 AS x FROM case_denies WHERE case_id = %s AND user_id = %s", (case_id, target["id"]))
            if not exists:
                cur.execute(
                    "INSERT INTO case_denies (case_id, user_id, reason, created_by) VALUES (%s, %s, %s, %s)",
                    (case_id, target["id"], body.reason.strip(), user["id"]),
                )
            cur.execute(
                "DELETE FROM segment_leases WHERE user_id = %s AND recording_id IN (SELECT id FROM recordings WHERE case_id = %s)",
                (target["id"], case_id),
            )
            cur.execute("UPDATE cases SET policy_epoch = policy_epoch + 1, updated_at = %s WHERE id = %s", (utcnow_iso(), case_id))
            log_security_event(
                cur,
                action="ethical_wall_added",
                actor_id=user["id"],
                actor_name=user["display_name"],
                case_id=case_id,
                detail={"target_user_id": target["id"], "reason": body.reason.strip()},
            )
        broker.revoke_user_on_case(case_id, target["id"])
        return {"ok": True}

    @app.delete("/api/cases/{case_id}/denies/{target_user_id}")
    def remove_ethical_wall(case_id: str, target_user_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="owner")
            cur.execute("DELETE FROM case_denies WHERE case_id = %s AND user_id = %s", (case_id, target_user_id))
            cur.execute("UPDATE cases SET policy_epoch = policy_epoch + 1, updated_at = %s WHERE id = %s", (utcnow_iso(), case_id))
            log_security_event(
                cur,
                action="ethical_wall_removed",
                actor_id=user["id"],
                actor_name=user["display_name"],
                case_id=case_id,
                detail={"target_user_id": target_user_id},
            )
        return {"ok": True}

    # ---------------- Chunked återupptagningsbar uppladdning ----------------
    @app.post("/api/cases/{case_id}/uploads")
    def api_init_upload(case_id: str, body: UploadInitReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_case_access(cur, case_id=case_id, user=user, min_role="editor")
            res = init_chunked_upload(
                cur, cfg, case_id=case_id, user=user,
                filename=body.filename, total_size=body.total_size, chunk_size=body.chunk_size,
            )
            log_security_event(cur, action="upload_started", actor_id=user["id"], actor_name=user["display_name"], case_id=case_id, recording_id=res["recording_id"])
        return res

    @app.get("/api/uploads/{upload_id}")
    def api_get_upload(upload_id: str, request: Request):
        user, _ = _require_auth(request)
        with db.transaction(write=False) as cur:
            up = cur.fetchone("SELECT case_id FROM uploads WHERE id = %s", (upload_id,))
            if not up:
                raise HTTPException(status_code=404, detail="Uppladdning saknas.")
            check_case_access(cur, case_id=up["case_id"], user=user, min_role="editor")
            return get_upload_status(cur, upload_id=upload_id)

    @app.put("/api/uploads/{upload_id}/chunks/{chunk_index}")
    async def api_put_chunk(upload_id: str, chunk_index: int, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        data = await request.body()
        with db.transaction(write=True) as cur:
            up = cur.fetchone("SELECT case_id FROM uploads WHERE id = %s", (upload_id,))
            if not up:
                raise HTTPException(status_code=404, detail="Uppladdning saknas.")
            check_case_access(cur, case_id=up["case_id"], user=user, min_role="editor")
            return write_upload_chunk(cur, upload_id=upload_id, chunk_index=chunk_index, data=data)

    @app.post("/api/uploads/{upload_id}/complete")
    def api_complete_upload(upload_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            up = cur.fetchone("SELECT case_id FROM uploads WHERE id = %s", (upload_id,))
            if not up:
                raise HTTPException(status_code=404, detail="Uppladdning saknas.")
            check_case_access(cur, case_id=up["case_id"], user=user, min_role="editor")
            res = complete_chunked_upload(cur, cfg, upload_id=upload_id)
            log_security_event(cur, action="upload_completed", actor_id=user["id"], actor_name=user["display_name"], case_id=up["case_id"], recording_id=res["recording_id"])
        return res

    # ---------------- Inspelning: Snapshot, Events, Ops, Leases, SSE, Historik ----------------
    @app.get("/api/recordings/{recording_id}/snapshot")
    def api_snapshot(recording_id: str, request: Request):
        user, _ = _require_auth(request)
        with db.transaction(write=True) as cur:
            rec, dec = check_recording_access(cur, recording_id=recording_id, user=user, min_role="viewer")
            snap = fetch_recording_snapshot(cur, recording_id, user_id=user["id"])
            snap["my_role"] = dec.role
            log_security_event(cur, action="recording_viewed", actor_id=user["id"], actor_name=user["display_name"], case_id=rec["case_id"], recording_id=recording_id)
        return snap

    @app.get("/api/recordings/{recording_id}/events")
    def api_events(recording_id: str, request: Request, since_rev: int = Query(0, ge=0)):
        user, _ = _require_auth(request)
        with db.transaction(write=False) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role="viewer")
            cur_rev = int(rec["rev"])
            if cur_rev - since_rev > 200:
                return {"require_snapshot": True, "current_rev": cur_rev, "events": []}
            rows = cur.fetchall(
                "SELECT * FROM transcript_events WHERE recording_id = %s AND rev > %s ORDER BY rev ASC",
                (recording_id, since_rev),
            )
            events = [
                {
                    "id": r["id"],
                    "recording_id": r["recording_id"],
                    "rev": int(r["rev"]),
                    "client_op_id": r["client_op_id"],
                    "actor_id": r["actor_id"],
                    "actor_name": r["actor_name"],
                    "op_type": r["op_type"],
                    "undoes_event_id": r["undoes_event_id"],
                    "affected_segment_ids": json.loads(r["affected_segment_ids"]),
                    "before": json.loads(r["before_json"]),
                    "after": json.loads(r["after_json"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
            return {"require_snapshot": False, "current_rev": cur_rev, "events": events}

    @app.get("/api/recordings/{recording_id}/history")
    def api_history(recording_id: str, request: Request, limit: int = Query(100, ge=1, le=300)):
        user, _ = _require_auth(request)
        with db.transaction(write=False) as cur:
            check_recording_access(cur, recording_id=recording_id, user=user, min_role="viewer")
            rows = cur.fetchall(
                """
                SELECT id, rev, actor_id, actor_name, op_type, undoes_event_id,
                       affected_segment_ids, before_json, after_json, event_hash, created_at
                FROM transcript_events WHERE recording_id = %s ORDER BY rev DESC LIMIT %s
                """,
                (recording_id, limit),
            )
            return {
                "history": [
                    {
                        "id": r["id"],
                        "rev": int(r["rev"]),
                        "actor_id": r["actor_id"],
                        "actor_name": r["actor_name"],
                        "op_type": r["op_type"],
                        "undoes_event_id": r["undoes_event_id"],
                        "affected_segment_ids": json.loads(r["affected_segment_ids"]),
                        "before": json.loads(r["before_json"]),
                        "after": json.loads(r["after_json"]),
                        "event_hash": r["event_hash"],
                        "created_at": r["created_at"],
                    }
                    for r in rows
                ]
            }

    @app.post("/api/recordings/{recording_id}/ops")
    def api_post_op(recording_id: str, body: OpReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_recording_access(cur, recording_id=recording_id, user=user, min_role="editor")
            ev = apply_operation(
                cur,
                recording_id=recording_id,
                user=user,
                op_type=body.op_type,
                client_op_id=body.client_op_id,
                payload=body.payload,
            )
        # Publicera SSE strikt EFTER COMMIT (B3)
        if not ev.get("no_op") and not ev.get("deduplicated"):
            broker.publish_recording_event(recording_id, "op", ev, event_id=str(ev["rev"]))
        return ev

    @app.post("/api/recordings/{recording_id}/leases")
    def api_acquire_lease(recording_id: str, body: LeaseReq, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_recording_access(cur, recording_id=recording_id, user=user, min_role="editor")
            lease = acquire_or_renew_lease(
                cur, recording_id=recording_id, segment_id=body.segment_id, user=user, force=body.force
            )
        broker.publish_recording_event(recording_id, "lease", {"action": "acquired", "lease": lease})
        return {"lease": lease}

    @app.delete("/api/recordings/{recording_id}/leases/{segment_id}")
    def api_release_lease(recording_id: str, segment_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            check_recording_access(cur, recording_id=recording_id, user=user, min_role="editor")
            cur.execute(
                "DELETE FROM segment_leases WHERE recording_id = %s AND segment_id = %s AND user_id = %s",
                (recording_id, segment_id, user["id"]),
            )
        broker.publish_recording_event(recording_id, "lease", {"action": "released", "segment_id": segment_id, "user_id": user["id"]})
        return {"ok": True}

    @app.get("/api/recordings/{recording_id}/stream")
    async def api_sse_stream(recording_id: str, request: Request, since_rev: int = Query(0, ge=0)):
        user, _ = _require_auth(request)
        with db.transaction(write=False) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role="viewer")
            case_id = rec["case_id"]
            last_hdr = request.headers.get("last-event-id")
            start_rev = max(since_rev, int(last_hdr)) if (last_hdr and last_hdr.isdigit()) else since_rev
            missed = cur.fetchall(
                "SELECT * FROM transcript_events WHERE recording_id = %s AND rev > %s ORDER BY rev ASC LIMIT 201",
                (recording_id, start_rev),
            )

        sub = broker.subscribe(recording_id, case_id, user["id"])

        async def gen():
            try:
                if len(missed) > 200:
                    yield format_sse("resync", {"reason": "gap_too_large"})
                else:
                    for r in missed:
                        ev = {
                            "id": r["id"],
                            "recording_id": r["recording_id"],
                            "rev": int(r["rev"]),
                            "client_op_id": r["client_op_id"],
                            "actor_id": r["actor_id"],
                            "actor_name": r["actor_name"],
                            "op_type": r["op_type"],
                            "undoes_event_id": r["undoes_event_id"],
                            "affected_segment_ids": json.loads(r["affected_segment_ids"]),
                            "before": json.loads(r["before_json"]),
                            "after": json.loads(r["after_json"]),
                            "created_at": r["created_at"],
                        }
                        yield format_sse("op", ev, event_id=str(ev["rev"]))
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(sub.queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if msg is None:
                        yield format_sse("revoked", {"reason": "policy_epoch"})
                        break
                    yield format_sse(msg["event"], msg["data"], event_id=msg.get("id"))
            finally:
                broker.unsubscribe(sub)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
        )

    # ---------------- Autentiserad ljudströmning (HTTP 206 Range / X-Accel-Redirect) ----------------
    @app.get("/api/recordings/{recording_id}/audio")
    def api_audio(recording_id: str, request: Request, download: int = Query(0, ge=0, le=1)):
        user, _ = _require_auth(request)
        min_role = "editor" if download else "viewer"
        with db.transaction(write=True) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role=min_role)
            rel = rec["playback_relpath"] or rec["original_relpath"]
            if not rel:
                raise HTTPException(status_code=404, detail="Ljudfil saknas.")
            audio_path = (cfg.storage_dir / rel).resolve()
            if not audio_path.is_file() or not audio_path.is_relative_to(cfg.storage_dir):
                raise HTTPException(status_code=404, detail="Ljudfilen hittades inte på disk.")
            rng_hdr = request.headers.get("range", "")
            if download:
                log_security_event(cur, action="audio_downloaded", actor_id=user["id"], actor_name=user["display_name"], case_id=rec["case_id"], recording_id=recording_id)
            elif not rng_hdr or rng_hdr.startswith("bytes=0-"):
                log_security_event(cur, action="audio_streamed", actor_id=user["id"], actor_name=user["display_name"], case_id=rec["case_id"], recording_id=recording_id)

        mime = mimetypes.guess_type(audio_path.name)[0] or "audio/mp4"
        extra_hdrs: dict[str, str] = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
        if download:
            dl_ext = audio_path.suffix or ".m4a"
            dl_name = f"{rec['slug'] or 'ljud'}{dl_ext}"
            extra_hdrs["Content-Disposition"] = f'attachment; filename="{dl_name}"'

        if cfg.use_x_accel_redirect:
            return Response(
                status_code=200,
                headers={"X-Accel-Redirect": f"{cfg.x_accel_prefix}/{rel}", "Content-Type": mime, **extra_hdrs},
            )

        if download:
            return FileResponse(audio_path, media_type=mime, headers=extra_hdrs)

        file_size = audio_path.stat().st_size
        range_header = request.headers.get("range")
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if not m:
                raise HTTPException(status_code=416, detail="Ogiltigt Range-huvud.")
            start = int(m.group(1)) if m.group(1) else 0
            end = int(m.group(2)) if m.group(2) else file_size - 1
            if start >= file_size or end < start:
                raise HTTPException(status_code=416, detail="Range utanför filstorlek.")
            end = min(end, file_size - 1)
            length = end - start + 1

            def iter_range():
                with audio_path.open("rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(65536, rem))
                        if not chunk:
                            break
                        rem -= len(chunk)
                        yield chunk

            return StreamingResponse(
                iter_range(),
                status_code=206,
                media_type=mime,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(length),
                    **extra_hdrs,
                },
            )
        return FileResponse(audio_path, media_type=mime, headers=extra_hdrs)

    # ---------------- Export (owner/editor endast + audit-logg) ----------------
    @app.get("/api/recordings/{recording_id}/export/{fmt}")
    def api_export(recording_id: str, fmt: str, request: Request, reason: str = Query("Arbetsutskrift")):
        user, _ = _require_auth(request)
        if fmt not in ("docx", "txt", "txt10s", "srt", "json"):
            raise HTTPException(status_code=400, detail="Formatet stöds inte (välj docx, txt, txt10s, srt eller json).")
        with db.transaction(write=True) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role="editor")
            case_info = cur.fetchone("SELECT * FROM cases WHERE id = %s", (rec["case_id"],))
            assert case_info is not None
            snap = fetch_recording_snapshot(cur, recording_id, user_id=user["id"])
            log_security_event(
                cur,
                action="recording_exported",
                actor_id=user["id"],
                actor_name=user["display_name"],
                case_id=rec["case_id"],
                recording_id=recording_id,
                detail={"format": fmt, "rev": rec["rev"], "reason": reason[:200]},
            )
        slug = rec["slug"] or "transkript"
        if fmt == "docx":
            data = build_docx_bytes(snap, case_info)
            return Response(
                content=data,
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={"Content-Disposition": f'attachment; filename="{slug}.docx"'},
            )
        if fmt == "txt":
            txt = build_paragraph_txt(snap, case_info)
            return Response(content=txt.encode("utf-8"), media_type="text/plain; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{slug}.txt"'})
        if fmt == "txt10s":
            txt10 = build_10s_txt(snap, case_info)
            return Response(content=txt10.encode("utf-8"), media_type="text/plain; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{slug}_10s.txt"'})
        if fmt == "srt":
            srt = build_srt(snap)
            return Response(content=srt.encode("utf-8"), media_type="text/plain; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{slug}.srt"'})
        js = build_schema_v2_json(snap, case_info)
        return Response(content=js.encode("utf-8"), media_type="application/json; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{slug}.json"'})

    # ---------------- Interna jobb-API:er för sandlådad ML-worker (0 DB/AI-nycklar i workern) ----------------
    @app.post("/internal/jobs/claim")
    def internal_claim_job(body: WorkerClaimReq, request: Request):
        _require_worker(request)
        now = utcnow_iso()
        lease_exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with db.transaction(write=True) as cur:
            job = cur.fetchone(
                """
                SELECT j.*, r.original_relpath, r.original_filename, r.person, r.role, r.title,
                       c.language, c.initial_prompt
                FROM transcription_jobs j
                JOIN recordings r ON r.id = j.recording_id
                JOIN cases c ON c.id = r.case_id
                WHERE r.archived_at IS NULL
                  AND (j.status = 'queued'
                       OR (j.status = 'running' AND j.lease_expires_at IS NOT NULL AND j.lease_expires_at <= %s))
                ORDER BY j.created_at ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
                """,
                (now,),
            )
            if not job:
                return {"job": None}
            cur.execute(
                """
                UPDATE transcription_jobs
                SET status = 'running', stage = 'preparing_audio', attempts = attempts + 1,
                    worker_id = %s, lease_expires_at = %s, updated_at = %s
                WHERE id = %s
                """,
                (body.worker_id, lease_exp, now, job["id"]),
            )
            cur.execute(
                "UPDATE recordings SET status = 'preparing_audio', progress_pct = 5, progress_label = 'Förbereder ljud…', updated_at = %s WHERE id = %s",
                (now, job["recording_id"]),
            )
        broker.publish_recording_event(job["recording_id"], "job_status", {"status": "preparing_audio", "progress_pct": 5, "progress_label": "Förbereder ljud…"})
        return {
            "job": {
                "job_id": job["id"],
                "recording_id": job["recording_id"],
                "original_relpath": job["original_relpath"],
                "original_filename": job["original_filename"],
                "person": job["person"],
                "role": job["role"],
                "title": job["title"],
                "language": job.get("language") or "sv",
                "initial_prompt": job.get("initial_prompt") or "",
            }
        }

    @app.post("/internal/jobs/{job_id}/progress")
    def internal_job_progress(job_id: str, body: WorkerProgressReq, request: Request):
        _require_worker(request)
        now = utcnow_iso()
        lease_exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with db.transaction(write=True) as cur:
            job = cur.fetchone("SELECT recording_id, status, worker_id FROM transcription_jobs WHERE id = %s", (job_id,))
            if not job:
                raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
            if job["status"] != "running" or (body.worker_id and job["worker_id"] and job["worker_id"] != body.worker_id):
                raise HTTPException(status_code=409, detail="Jobblåset tillhör inte längre denna worker.")
            cur.execute("UPDATE transcription_jobs SET stage = %s, lease_expires_at = %s, updated_at = %s WHERE id = %s", (body.stage, lease_exp, now, job_id))
            cur.execute(
                "UPDATE recordings SET status = %s, progress_pct = %s, progress_label = %s, updated_at = %s WHERE id = %s",
                (body.stage, body.progress_pct, body.progress_label, now, job["recording_id"]),
            )
        broker.publish_recording_event(job["recording_id"], "job_status", {"status": body.stage, "progress_pct": body.progress_pct, "progress_label": body.progress_label})
        return {"ok": True}

    @app.post("/internal/jobs/{job_id}/complete")
    async def internal_job_complete(job_id: str, body: WorkerCompleteReq, request: Request):
        _require_worker(request)
        now = utcnow_iso()
        with db.transaction(write=True) as cur:
            job = cur.fetchone("SELECT recording_id, status, worker_id FROM transcription_jobs WHERE id = %s", (job_id,))
            if not job:
                raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
            if job["status"] != "running" or (body.worker_id and job["worker_id"] and job["worker_id"] != body.worker_id):
                raise HTTPException(status_code=409, detail="Jobbet är inte aktivt eller tillhör en annan worker.")
            rec_id = job["recording_id"]
            rec = cur.fetchone("SELECT title, person, role, original_filename, rev, source_sha256 FROM recordings WHERE id = %s", (rec_id,))
            assert rec is not None
            if int(rec["rev"]) != 0:
                raise HTTPException(status_code=409, detail="Transkriptet har redan manuella redigeringar (rev > 0) och kan inte skrivas över.")

            # Validera att playback_relpath ligger inom recordings/{rec_id}/
            rec_root = (cfg.storage_dir / "recordings" / rec_id).resolve()
            pb_abs = (cfg.storage_dir / body.playback_relpath).resolve()
            if not pb_abs.is_relative_to(rec_root):
                raise HTTPException(status_code=400, detail="Ogiltig playback_relpath utanför inspelningskatalogen.")

            cleaned_input: list[dict[str, Any]] = []
            for seg in body.segments:
                txt = str(seg.get("text") or "").strip()
                if not txt:
                    continue
                s_ms = max(0, int(seg.get("start_ms", 0)))
                e_ms = max(s_ms + 50, int(seg.get("end_ms", s_ms + 100)))
                cleaned_input.append({"start_ms": s_ms, "end_ms": e_ms, "text": txt, "speaker_id": seg.get("speaker_id")})
            if not cleaned_input:
                raise HTTPException(status_code=400, detail="Transkriberingen innehöll inga giltiga textsegment.")

            # Rensa ev. gamla segment från tidigare kraschat försök (strikt när rev == 0)
            cur.execute("DELETE FROM suggestions WHERE recording_id = %s", (rec_id,))
            cur.execute("DELETE FROM segments WHERE recording_id = %s", (rec_id,))
            cur.execute("DELETE FROM speakers WHERE recording_id = %s", (rec_id,))

            spk_id_map: dict[str, str] = {}
            inserted_speakers: list[dict[str, Any]] = []
            for idx, sp in enumerate(body.speakers):
                new_sid = new_uuid7()
                orig_key = str(sp.get("id") or f"spk-{idx}")
                spk_id_map[orig_key] = new_sid
                sp_name = str(sp.get("name") or f"Talare {idx + 1}")
                sp_role = str(sp.get("role") or "")
                cur.execute(
                    "INSERT INTO speakers (id, recording_id, name, role, color_idx, source) VALUES (%s, %s, %s, %s, %s, %s)",
                    (new_sid, rec_id, sp_name, sp_role, int(sp.get("color_idx", idx % 8)), str(sp.get("source") or "diarization")),
                )
                inserted_speakers.append({"id": new_sid, "name": sp_name, "role": sp_role})

            keys = initial_keys(len(cleaned_input))
            inserted_segs: list[dict[str, Any]] = []
            for okey, seg in zip(keys, cleaned_input):
                sid = new_uuid7()
                mapped_spk = spk_id_map.get(str(seg["speaker_id"])) if seg.get("speaker_id") else None
                cur.execute(
                    """
                    INSERT INTO segments (id, recording_id, order_key, start_ms, end_ms, raw_text, text, speaker_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (sid, rec_id, okey, seg["start_ms"], seg["end_ms"], seg["text"], seg["text"], mapped_spk),
                )
                inserted_segs.append({"id": sid, "start_ms": seg["start_ms"], "end_ms": seg["end_ms"], "speaker_id": mapped_spk, "text": seg["text"]})

            qc = evaluate_recording_qc(inserted_segs, duration_ms=int(body.duration_ms), source_sha256=rec["source_sha256"])

            cur.execute(
                """
                UPDATE recordings
                SET playback_relpath = %s, duration_ms = %s, model = %s, engine = %s,
                    qc_json = %s, progress_pct = 95, progress_label = 'Identifierar talarnamn lokalt…', updated_at = %s
                WHERE id = %s
                """,
                (body.playback_relpath, body.duration_ms, body.model, body.engine, json.dumps(qc, ensure_ascii=False), now, rec_id),
            )

        # Identifiera säkra talarnamn lokalt (0-ms förhörsheuristik + Foyens lokala vLLM, icke-fatalt)
        identified_count = 0
        if inserted_speakers and inserted_segs:
            broker.publish_recording_event(rec_id, "job_status", {"status": "diarizing", "progress_pct": 95, "progress_label": "Identifierar talarnamn lokalt…"})
            identified = await identify_speakers_with_local_ai(
                cfg,
                title=str(rec["title"] or ""),
                person=str(rec.get("person") or ""),
                role=str(rec.get("role") or ""),
                original_filename=str(rec.get("original_filename") or ""),
                speakers=inserted_speakers,
                segments=inserted_segs,
            )
            if identified:
                with db.transaction(write=True) as cur_sp:
                    for item in identified:
                        cur_sp.execute(
                            """
                            UPDATE speakers
                            SET name = %s, role = %s, source = 'local_ai'
                            WHERE id = %s AND recording_id = %s AND source = 'diarization' AND speaker_rev = 1
                            """,
                            (item["name"], item["role"], item["id"], rec_id),
                        )
                identified_count = len(identified)

        done_now = utcnow_iso()
        with db.transaction(write=True) as cur_done:
            cur_done.execute(
                "UPDATE recordings SET status = 'ready', progress_pct = 100, progress_label = 'Klar', error_message = '', updated_at = %s WHERE id = %s",
                (done_now, rec_id),
            )
            cur_done.execute("UPDATE transcription_jobs SET status = 'completed', stage = 'ready', updated_at = %s WHERE id = %s", (done_now, job_id))

        broker.publish_recording_event(rec_id, "job_status", {"status": "ready", "progress_pct": 100, "progress_label": "Klar"})

        # Icke-blockerande korrekturförslag i bakgrunden (endast egennamn/facktermer, ändrar aldrig brödtexten)
        if cfg.local_ai_base_url and cfg.local_ai_token and inserted_segs:
            valid_ids = {s["id"] for s in inserted_segs}

            async def _bg_enrich():
                try:
                    _, sugs = await enrich_transcript_with_local_ai(cfg, title=rec["title"], segments=inserted_segs)
                    if not sugs:
                        return
                    with db.transaction(write=True) as cur2:
                        for sg in sugs:
                            sid_val = sg["segment_id"] if sg.get("segment_id") in valid_ids else None
                            cur2.execute(
                                "INSERT INTO suggestions (id, recording_id, segment_id, find_text, replace_text, reason) VALUES (%s, %s, %s, %s, %s, %s)",
                                (new_uuid7(), rec_id, sid_val, sg["find"], sg["replace"], sg["reason"]),
                            )
                    broker.publish_recording_event(rec_id, "suggestions_ready", {"summary": "", "suggestion_count": len(sugs)})
                except Exception:
                    log.exception("Bakgrundsberikning (Local AI) misslyckades för inspelning %s", rec_id)

            task = asyncio.create_task(_bg_enrich())
            app.state.bg_tasks.add(task)
            task.add_done_callback(app.state.bg_tasks.discard)

        return {"ok": True, "segment_count": len(inserted_segs), "speakers_identified": identified_count, "qc": qc}

    @app.post("/internal/jobs/{job_id}/fail")
    def internal_job_fail(job_id: str, body: WorkerFailReq, request: Request):
        _require_worker(request)
        now = utcnow_iso()
        with db.transaction(write=True) as cur:
            job = cur.fetchone("SELECT recording_id, status, stage FROM transcription_jobs WHERE id = %s", (job_id,))
            if not job:
                raise HTTPException(status_code=404, detail="Jobbet hittades inte.")
            if job["stage"] == "cancelled":
                return {"ok": True, "cancelled": True}
            cur.execute("UPDATE transcription_jobs SET status = 'failed', stage = 'failed', error_message = %s, updated_at = %s WHERE id = %s", (body.error_message[:500], now, job_id))
            cur.execute(
                "UPDATE recordings SET status = 'failed', error_message = %s, progress_label = 'Misslyckades', updated_at = %s WHERE id = %s",
                (body.error_message[:500], now, job["recording_id"]),
            )
        broker.publish_recording_event(job["recording_id"], "job_status", {"status": "failed", "error_message": body.error_message[:500]})
        return {"ok": True}

    @app.post("/api/recordings/{recording_id}/cancel")
    def api_cancel_job(recording_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        now = utcnow_iso()
        with db.transaction(write=True) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role="editor")
            if rec["status"] not in ("uploading", "queued", "preparing_audio", "transcribing", "diarizing"):
                raise HTTPException(status_code=400, detail="Endast pågående eller köade transkriberingar kan avbrytas.")
            cur.execute(
                """
                UPDATE transcription_jobs
                SET status = 'failed', stage = 'cancelled', error_message = 'Avbruten av användare',
                    lease_expires_at = NULL, updated_at = %s
                WHERE recording_id = %s AND status IN ('queued', 'running')
                """,
                (now, recording_id),
            )
            cur.execute(
                """
                UPDATE recordings
                SET status = 'failed', progress_pct = 0, progress_label = 'Avbruten',
                    error_message = 'Transkriberingen avbröts.', updated_at = %s
                WHERE id = %s
                """,
                (now, recording_id),
            )
            log_security_event(
                cur,
                action="recording_cancelled",
                actor_id=user["id"],
                actor_name=user["display_name"],
                case_id=rec["case_id"],
                recording_id=recording_id,
            )
        broker.publish_recording_event(
            recording_id,
            "job_status",
            {"status": "failed", "progress_pct": 0, "progress_label": "Avbruten", "error_message": "Transkriberingen avbröts."},
        )
        return {"ok": True}

    @app.post("/api/recordings/{recording_id}/retry")
    def api_retry_job(recording_id: str, request: Request):
        user, _ = _require_auth(request, require_csrf=True)
        with db.transaction(write=True) as cur:
            rec, _ = check_recording_access(cur, recording_id=recording_id, user=user, min_role="editor")
            if rec["status"] != "failed":
                raise HTTPException(status_code=400, detail="Endast misslyckade jobb kan köras om.")
            jid = new_uuid7()
            now = utcnow_iso()
            cur.execute("INSERT INTO transcription_jobs (id, recording_id, stage, status) VALUES (%s, %s, 'queued', 'queued')", (jid, recording_id))
            cur.execute("UPDATE recordings SET status = 'queued', progress_pct = 0, progress_label = 'I kö igen…', error_message = '', updated_at = %s WHERE id = %s", (now, recording_id))
        return {"job_id": jid}

    # ---------------- Direkttranskribering (Foyflow Desktop, zero-retention) ----------------
    register_direct_job_routes(app, db, cfg, require_worker=_require_worker)

    # ---------------- Statisk SPA-leverans ----------------
    if STATIC_DIR.is_dir():
        for static_sub in ("assets", "fonts", "brand"):
            sub_dir = STATIC_DIR / static_sub
            if sub_dir.is_dir():
                app.mount(f"/{static_sub}", StaticFiles(directory=sub_dir), name=static_sub)

        @app.get("/theme-init.js")
        def theme_init_js():
            script = STATIC_DIR / "theme-init.js"
            if script.is_file():
                return FileResponse(script, media_type="application/javascript")
            raise HTTPException(status_code=404, detail="Not found")

        @app.get("/favicon.png")
        @app.get("/favicon.ico")
        def favicon():
            fav = STATIC_DIR / "favicon.png"
            if fav.is_file():
                return FileResponse(fav, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
            raise HTTPException(status_code=404, detail="Not found")

        _STATIC_EXTS = (".png", ".svg", ".ico", ".jpg", ".jpeg", ".webp", ".ttf", ".otf", ".woff", ".woff2", ".js", ".css", ".map")

        @app.get("/{full_path:path}")
        def spa_fallback(full_path: str):
            lower = full_path.lower()
            if lower.startswith(("api/", "internal/", "assets/", "fonts/", "brand/")) or lower.endswith(_STATIC_EXTS):
                raise HTTPException(status_code=404, detail="Not found")
            index_file = STATIC_DIR / "index.html"
            if index_file.is_file():
                return FileResponse(index_file)
            return JSONResponse({"message": "Frontend ej byggd ännu (kör `cd web && npm run build`)."}, status_code=200)

    return app


app = create_app()
