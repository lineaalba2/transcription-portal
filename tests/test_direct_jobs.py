"""Security, zero-retention, and lifecycle tests for Foyflow Direct Transcription API."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import sys
import time
import wave
from pathlib import Path

from fastapi.testclient import TestClient

from tp_app.config import Settings
from tp_app.direct_jobs import purge_expired_direct_jobs
from tp_app.main import create_app


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _sign_jwt(secret: str, payload: dict) -> str:
    hdr = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    pl = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64url(hmac.new(secret.encode("utf-8"), f"{hdr}.{pl}".encode("utf-8"), hashlib.sha256).digest())
    return f"{hdr}.{pl}.{sig}"


def _make_wav_bytes(duration_s: float = 0.5, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x01\x00" * int(sr * duration_s))
    return buf.getvalue()


def _make_direct_app(tmp_path: Path):
    secret = "foynet-shared-jwt-secret-for-tests-123456"
    secret_file = tmp_path / "istlegal-jwt-secret"
    secret_file.write_text(secret, encoding="utf-8")
    dir_file = tmp_path / "foynet-directory.json"
    dir_file.write_text(
        json.dumps(
            {
                "users": [
                    {"id": 10, "email": "anna.lind@foyen.se", "display_name": "Anna Lind", "role": "admin", "suspended": 0},
                    {"id": 11, "email": "karin.holm@foyen.se", "display_name": "Karin Holm", "role": "default", "suspended": 0},
                    {"id": 99, "email": "guest@gmail.com", "display_name": "Extern", "role": "default", "suspended": 0},
                ]
            }
        ),
        encoding="utf-8",
    )
    cfg = Settings(
        env="test",
        base_url="https://www.foynet.se/transkribering",
        database_url=f"sqlite:///{tmp_path / 'direct.db'}",
        storage_dir=tmp_path / "storage",
        session_secret="s" * 40,
        worker_token="w" * 40,
        dev_auth=False,
        entra_tenant_id="",
        entra_client_id="",
        entra_client_secret="",
        entra_allowed_group_id="",
        foynet_jwt_secret_file=str(secret_file),
        foynet_directory_file=str(dir_file),
        foynet_sso_login_url="https://www.foynet.se/api/auth/oauth/microsoft/login",
        allowed_email_domains=("foyen.se",),
        use_x_accel_redirect=False,
        x_accel_prefix="/internal-audio",
        local_ai_base_url="",
        local_ai_token="",
        local_ai_model="",
        max_upload_bytes=50 * 1024 * 1024,
        cookie_secure=True,
        seed_demo_on_startup=False,
    )
    return create_app(cfg), cfg, secret


def test_direct_auth_blocks_mfa_mcp_and_unscoped_tokens(tmp_path: Path):
    app, _, secret = _make_direct_app(tmp_path)
    now = int(time.time())
    with TestClient(app) as client:
        # 1. Pre-MFA challenge token signed with SAME JWT_SECRET -> 401
        mfa_tok = _sign_jwt(secret, {"id": 10, "scope": "mfa_challenge", "jti": "jti-12345678", "iat": now, "exp": now + 300})
        assert client.get("/api/direct/capabilities", headers={"Authorization": f"Bearer {mfa_tok}"}).status_code == 401

        # 2. MCP OAuth access token -> 401
        mcp_tok = _sign_jwt(secret, {"id": 10, "type": "mcp_oauth_access", "jti": "jti-12345678", "iat": now, "exp": now + 300})
        assert client.get("/api/direct/capabilities", headers={"Authorization": f"Bearer {mcp_tok}"}).status_code == 401

        # 3. Regular web login JWT without purpose=tp_direct -> 401
        web_tok = _sign_jwt(secret, {"id": 10, "jti": "jti-12345678", "iat": now, "exp": now + 300})
        assert client.get("/api/direct/capabilities", headers={"Authorization": f"Bearer {web_tok}"}).status_code == 401

        # 4. Too-long TTL (>30 min) -> 401
        long_tok = _sign_jwt(
            secret,
            {"id": 10, "username": "anna.lind@foyen.se", "purpose": "tp_direct", "aud": "tp-direct", "jti": "jti-12345678", "iat": now, "exp": now + 7200},
        )
        assert client.get("/api/direct/capabilities", headers={"Authorization": f"Bearer {long_tok}"}).status_code == 401

        # 5. Non-@foyen.se user -> 403
        ext_tok = _sign_jwt(
            secret,
            {"id": 99, "username": "guest@gmail.com", "purpose": "tp_direct", "aud": "tp-direct", "jti": "jti-12345678", "iat": now, "exp": now + 900},
        )
        assert client.get("/api/direct/capabilities", headers={"Authorization": f"Bearer {ext_tok}"}).status_code == 403

        # 6. Valid short-lived tp_direct token -> 200
        good_tok = _sign_jwt(
            secret,
            {"id": 10, "username": "anna.lind@foyen.se", "purpose": "tp_direct", "aud": "tp-direct", "jti": "jti-12345678", "iat": now, "exp": now + 900},
        )
        r = client.get("/api/direct/capabilities", headers={"Authorization": f"Bearer {good_tok}"})
        assert r.status_code == 200
        assert r.json()["available"] is True
        assert "dual_track" in r.json()["modes"]

        # 7. Reverse token-confusion guard: tp_direct token MUST be rejected by portal OAuth verifier
        from fastapi import HTTPException
        import pytest
        from tp_app.auth import verify_foynet_oauth_jwt
        with pytest.raises(HTTPException) as exc_info:
            verify_foynet_oauth_jwt(good_tok, secret, now_ts=float(now + 10))
        assert exc_info.value.status_code == 401


def test_direct_dual_track_zero_retention_lifecycle_and_isolation(tmp_path: Path):
    app, cfg, secret = _make_direct_app(tmp_path)
    now = int(time.time())
    anna_tok = _sign_jwt(
        secret,
        {"id": 10, "username": "anna.lind@foyen.se", "purpose": "tp_direct", "aud": "tp-direct", "jti": "jti-anna-0001", "iat": now, "exp": now + 900},
    )
    karin_tok = _sign_jwt(
        secret,
        {"id": 11, "username": "karin.holm@foyen.se", "purpose": "tp_direct", "aud": "tp-direct", "jti": "jti-karin-001", "iat": now, "exp": now + 900},
    )
    anna_hdr = {"Authorization": f"Bearer {anna_tok}"}
    karin_hdr = {"Authorization": f"Bearer {karin_tok}"}
    worker_hdr = {"Authorization": f"Bearer {cfg.worker_token}"}

    mic_wav = _make_wav_bytes(0.4)
    sys_wav = _make_wav_bytes(0.5)
    mic_sha = hashlib.sha256(mic_wav).hexdigest()
    sys_sha = hashlib.sha256(sys_wav).hexdigest()

    with TestClient(app) as client:
        # 1. Create dual-track job
        r_create = client.post(
            "/api/direct/jobs",
            headers=anna_hdr,
            json={
                "mode": "dual_track",
                "language": "sv",
                "diarize": True,
                "initial_prompt": "ABT 06, entreprenadrätt",
                "tracks": [
                    {"role": "microphone", "filename": "mic.wav", "total_size": len(mic_wav), "chunk_size": 65536, "speaker_label": "Jag", "expected_sha256": mic_sha},
                    {"role": "system", "filename": "sys.wav", "total_size": len(sys_wav), "chunk_size": 65536, "expected_sha256": sys_sha},
                ],
            },
        )
        assert r_create.status_code == 201, r_create.text
        job_id = r_create.json()["job_id"]

        # Karin (different user) cannot even see Anna's job (404, no existence oracle)
        assert client.get(f"/api/direct/jobs/{job_id}", headers=karin_hdr).status_code == 404

        # 2. Upload chunks for both tracks
        r_m = client.put(f"/api/direct/jobs/{job_id}/tracks/microphone/chunks/0", headers=anna_hdr, content=mic_wav)
        assert r_m.status_code == 200
        r_s = client.put(f"/api/direct/jobs/{job_id}/tracks/system/chunks/0", headers=anna_hdr, content=sys_wav)
        assert r_s.status_code == 200

        # 3. Start job -> assembles & validates
        r_start = client.post(f"/api/direct/jobs/{job_id}/start", headers=anna_hdr)
        assert r_start.status_code == 200, r_start.text
        assert r_start.json()["status"] == "queued"
        tracks_dir = cfg.storage_dir / "direct_tmp" / job_id / "tracks"
        assert (tracks_dir / "microphone" / "source.wav").is_file()
        assert (tracks_dir / "system" / "source.wav").is_file()

        # 4. Worker claims & completes job
        r_claim = client.post("/internal/direct-jobs/claim", headers=worker_hdr, json={"worker_id": "w1"})
        assert r_claim.status_code == 200
        claimed = r_claim.json()["job"]
        assert claimed["job_id"] == job_id
        assert len(claimed["tracks"]) == 2

        r_prog = client.post(
            f"/internal/direct-jobs/{job_id}/progress",
            headers=worker_hdr,
            json={"worker_id": "w1", "stage": "transcribing", "progress_pct": 55, "progress_label": "Transkriberar…"},
        )
        assert r_prog.status_code == 200

        r_done = client.post(
            f"/internal/direct-jobs/{job_id}/complete",
            headers=worker_hdr,
            json={
                "worker_id": "w1",
                "duration_ms": 500,
                "detected_language": "sv",
                "model": "KBLab/kb-whisper-large",
                "engine": "faster-whisper (cuda/float16)",
                "speakers": [
                    {"id": "you", "name": "Jag", "track": "microphone", "source": "track"},
                    {"id": "speaker-1", "name": "Talare 1", "track": "system", "source": "diarization"},
                ],
                "segments": [
                    {"start_ms": 0, "end_ms": 200, "text": "Det ska ju vara enligt ABT 06.", "speaker_id": "you", "track": "microphone"},
                    {"start_ms": 220, "end_ms": 480, "text": "Precis, vi kollar det direkt.", "speaker_id": "speaker-1", "track": "system"},
                ],
            },
        )
        assert r_done.status_code == 200

        # Stage 1 zero-retention: raw audio deleted IMMEDIATELY upon complete!
        assert not tracks_dir.exists()
        # initial_prompt wiped from DB immediately!
        with app.state.db.transaction(write=False) as cur:
            row = cur.fetchone("SELECT initial_prompt FROM direct_jobs WHERE id = %s", (job_id,))
            assert row is not None and row["initial_prompt"] == ""

        # 5. Fetch result + verify SHA-256
        r_res = client.get(f"/api/direct/jobs/{job_id}/result", headers=anna_hdr)
        assert r_res.status_code == 200
        sha_hdr = r_res.headers["x-result-sha256"]
        assert hashlib.sha256(r_res.content).hexdigest() == sha_hdr
        data = r_res.json()
        assert len(data["segments"]) == 2
        assert data["segments"][0]["speaker_id"] == "you"

        # 6. Explicit DELETE ACK purges result.json AND DB row immediately
        r_del = client.delete(f"/api/direct/jobs/{job_id}", headers=anna_hdr)
        assert r_del.status_code == 204
        assert not (cfg.storage_dir / "direct_tmp" / job_id).exists()
        assert client.get(f"/api/direct/jobs/{job_id}", headers=anna_hdr).status_code == 404


def test_direct_job_cancel_and_ttl_sweeper(tmp_path: Path):
    app, cfg, secret = _make_direct_app(tmp_path)
    now = int(time.time())
    tok = _sign_jwt(
        secret,
        {"id": 10, "username": "anna.lind@foyen.se", "purpose": "tp_direct", "aud": "tp-direct", "jti": "jti-ttl-0001", "iat": now, "exp": now + 900},
    )
    hdr = {"Authorization": f"Bearer {tok}"}
    wav = _make_wav_bytes(0.3)

    with TestClient(app) as client:
        r_c = client.post(
            "/api/direct/jobs",
            headers=hdr,
            json={"mode": "single", "language": "sv", "tracks": [{"role": "mono", "filename": "call.wav", "total_size": len(wav), "chunk_size": 65536}]},
        )
        assert r_c.status_code == 201
        job_id = r_c.json()["job_id"]
        assert client.put(f"/api/direct/jobs/{job_id}/tracks/mono/chunks/0", headers=hdr, content=wav).status_code == 200
        assert client.post(f"/api/direct/jobs/{job_id}/cancel", headers=hdr).status_code == 200
        assert not (cfg.storage_dir / "direct_tmp" / job_id / "tracks").exists()

        # Force expiration and verify TTL sweeper cleans DB + disk
        with app.state.db.transaction(write=True) as cur:
            cur.execute("UPDATE direct_jobs SET expires_at = '2020-01-01T00:00:00.000000Z' WHERE id = %s", (job_id,))
        purged = purge_expired_direct_jobs(app.state.db, cfg)
        assert purged == 1
        assert not (cfg.storage_dir / "direct_tmp" / job_id).exists()


def test_worker_mic_bleed_guard():
    worker_dir = str(Path(__file__).resolve().parents[1] / "worker")
    if worker_dir not in sys.path:
        sys.path.insert(0, worker_dir)
    import run_worker

    sys_segs = [{"start_ms": 1000, "end_ms": 4000, "text": "Det gäller entreprenaden i Kalmar.", "_rms": 0.20}]
    mic_segs = [
        # Echoed bleed (overlap 100%, identical text, 18 dB quieter) -> dropped
        {"start_ms": 1050, "end_ms": 3950, "text": "Det gäller entreprenaden i Kalmar", "_rms": 0.025},
        # Genuine backchannel during system speech (different text) -> kept
        {"start_ms": 2000, "end_ms": 2500, "text": "Ja precis.", "_rms": 0.03},
        # Genuine same-text confirmation spoken loudly into mic -> kept
        {"start_ms": 1050, "end_ms": 3950, "text": "Det gäller entreprenaden i Kalmar.", "_rms": 0.18},
    ]
    kept = run_worker._filter_mic_bleed(mic_segs, sys_segs)
    assert len(kept) == 2
    assert kept[0]["text"] == "Ja precis."
    assert kept[1]["_rms"] == 0.18


def test_worker_process_direct_job_single_and_dual_track(tmp_path: Path, monkeypatch):
    import types

    worker_dir = str(Path(__file__).resolve().parents[1] / "worker")
    if worker_dir not in sys.path:
        sys.path.insert(0, worker_dir)
    import run_worker

    # Lightweight numpy stub if numpy is not installed in the backend test venv
    if "numpy" not in sys.modules:
        fake_np = types.ModuleType("numpy")
        fake_np.abs = lambda xs: [abs(x) for x in xs]
        fake_np.max = lambda xs: max(xs) if len(xs) else 0.0
        fake_np.mean = lambda xs: (sum(xs) / len(xs)) if len(xs) else 0.0
        fake_np.square = lambda xs: [x * x for x in xs]
        fake_np.sqrt = lambda x: float(x) ** 0.5
        monkeypatch.setitem(sys.modules, "numpy", fake_np)

    storage = tmp_path / "storage"
    tracks_dir = storage / "direct_tmp" / "job-1" / "tracks"
    tracks_dir.mkdir(parents=True, exist_ok=True)
    mono_file = tracks_dir / "mono.wav"
    mic_file = tracks_dir / "mic.wav"
    sys_file = tracks_dir / "sys.wav"
    wav_bytes = _make_wav_bytes(1.0)
    mono_file.write_bytes(wav_bytes)
    mic_file.write_bytes(wav_bytes)
    sys_file.write_bytes(wav_bytes)

    class _FakeWord:
        def __init__(self, start: float, end: float, word: str):
            self.start = start
            self.end = end
            self.word = word

    class _FakeSeg:
        def __init__(self, start: float, end: float, text: str):
            self.start = start
            self.end = end
            self.text = text
            self.words = [_FakeWord(start, end, text)]

    class _FakeInfo:
        language = "sv"
        language_probability = 0.99

    class _FakeModel:
        def transcribe(self, audio, **kwargs):
            return [_FakeSeg(0.1, 0.9, "Vi träffades ju i tisdags.")], _FakeInfo()

    class _FakeResp:
        def __init__(self, status_code: int = 200):
            self.status_code = status_code
            self.text = ""

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _FakeClient:
        def __init__(self):
            self.posts: list[tuple[str, dict]] = []

        def post(self, url: str, json: dict | None = None, timeout: float | None = None):
            self.posts.append((url, json or {}))
            return _FakeResp(200)

    class _FakeArray(list):
        def __getitem__(self, item):
            res = super().__getitem__(item)
            return _FakeArray(res) if isinstance(item, slice) else res

        def __mul__(self, other):
            return _FakeArray(a * b for a, b in zip(self, other))

    monkeypatch.setattr(run_worker, "_decode_pcm16k", lambda src, wav: _FakeArray([0.1] * 16000))
    monkeypatch.setattr(run_worker, "_resolve_whisper_runtime", lambda: ("cpu", "int8", 1))
    monkeypatch.setattr(run_worker, "_get_whisper_model", lambda *a, **kw: (_FakeModel(), "cpu", "int8"))
    monkeypatch.setattr(
        run_worker,
        "_extract_diarization_intervals",
        lambda wav, diar_dir: [{"start_ms": 0, "end_ms": 1000, "spk": 0}],
    )

    # 1. Single-track direct job
    c_single = _FakeClient()
    run_worker._process_direct_job(
        c_single,
        storage,
        "test-worker",
        {
            "job_id": "job-single",
            "mode": "single",
            "language": "sv",
            "diarize": True,
            "initial_prompt": "",
            "tracks": [
                {
                    "role": "mono",
                    "relpath": str(mono_file.relative_to(storage)),
                    "duration_ms": 1000,
                    "offset_ms": 0,
                    "speaker_label": "",
                }
            ],
        },
    )
    complete_single = [p for u, p in c_single.posts if u.endswith("/complete")]
    assert len(complete_single) == 1
    assert len(complete_single[0]["segments"]) == 1
    assert complete_single[0]["segments"][0]["speaker_id"] == "speaker-1"
    assert complete_single[0]["segments"][0]["track"] == "mono"

    # 2. Dual-track direct job (mic -> "you", system -> diarized "speaker-1")
    c_dual = _FakeClient()
    run_worker._process_direct_job(
        c_dual,
        storage,
        "test-worker",
        {
            "job_id": "job-dual",
            "mode": "dual_track",
            "language": "sv",
            "diarize": True,
            "initial_prompt": "",
            "tracks": [
                {
                    "role": "microphone",
                    "relpath": str(mic_file.relative_to(storage)),
                    "duration_ms": 1000,
                    "offset_ms": 0,
                    "speaker_label": "Jag",
                },
                {
                    "role": "system",
                    "relpath": str(sys_file.relative_to(storage)),
                    "duration_ms": 1000,
                    "offset_ms": 1200,
                    "speaker_label": "",
                },
            ],
        },
    )
    complete_dual = [p for u, p in c_dual.posts if u.endswith("/complete")]
    assert len(complete_dual) == 1
    segs = complete_dual[0]["segments"]
    assert len(segs) == 2
    assert {s["speaker_id"] for s in segs} == {"you", "speaker-1"}
    assert {s["track"] for s in segs} == {"microphone", "system"}
