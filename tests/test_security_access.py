import base64
import json
import sqlite3
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tp_app.auth import verify_entra_id_token_claims
from tp_app.config import Settings, load_settings
from tp_app.main import create_app


def _make_app(tmp_path: Path):
    storage = tmp_path / "storage"
    storage.mkdir()
    cfg = Settings(
        env="development",
        base_url="http://testserver",
        database_url=f"sqlite:///{tmp_path / 'sec.db'}",
        storage_dir=storage,
        session_secret="test-secret-012345678901234567890123456789",
        worker_token="test-worker-012345678901234567890123456789",
        dev_auth=True,
        entra_tenant_id="",
        entra_client_id="",
        entra_client_secret="",
        entra_allowed_group_id="",
        use_x_accel_redirect=False,
        x_accel_prefix="/internal-audio",
        local_ai_base_url="",
        local_ai_token="",
        local_ai_model="",
        max_upload_bytes=1024 * 1024 * 100,
        cookie_secure=False,
        seed_demo_on_startup=True,
    )
    return create_app(cfg)


def _login(client: TestClient, user_id: str) -> dict[str, str]:
    r = client.post("/api/auth/dev-login", json={"user_id": user_id})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def test_creator_only_default_and_ethical_wall_overrides_allow(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own, TestClient(app) as c_ed, TestClient(app) as c_blk:
        h_own = _login(c_own, "dev-owner")
        _login(c_ed, "dev-editor")
        _login(c_blk, "dev-blocked")

        # Blockerad användare ser 0 ärenden och får 403 direkt
        assert c_blk.get("/api/cases").json()["cases"] == []
        demo_case_id = c_own.get("/api/cases").json()["cases"][0]["id"]
        assert c_blk.get(f"/api/cases/{demo_case_id}").status_code == 403

        # Editor kan läsa ärendet men får INTE se katalog eller jävsskäl (owner-only!)
        ed_case = c_ed.get(f"/api/cases/{demo_case_id}")
        assert ed_case.status_code == 200
        assert ed_case.json()["directory"] == []
        assert ed_case.json()["denies"] == []

        # Ägare lägger etisk vägg (jävsspärr) på editor -> deny overrides allow!
        dr = c_own.post(
            f"/api/cases/{demo_case_id}/denies",
            headers=h_own,
            json={"email": "karin.holm@demo.local", "reason": "Jäv mot motpart"},
        )
        assert dr.status_code == 200
        assert c_ed.get(f"/api/cases/{demo_case_id}").status_code == 403
        assert c_ed.get("/api/cases").json()["cases"] == []

        # Verifiera att security_audit_events fångade ethical_wall_denied och ej går att radera
        with app.state.db.transaction(write=False) as cur:
            row = cur.fetchone("SELECT action FROM security_audit_events WHERE action = 'ethical_wall_denied' LIMIT 1")
            assert row is not None
        with pytest.raises(sqlite3.IntegrityError):
            with app.state.db.transaction(write=True) as cur:
                cur.execute("DELETE FROM security_audit_events")


def test_csrf_and_origin_enforcement(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own:
        h_own = _login(c_own, "dev-owner")
        # Utan CSRF-token -> 403
        r_no_csrf = c_own.post("/api/cases", json={"title": "Test", "case_number": "", "court": ""})
        assert r_no_csrf.status_code == 403
        # Utloggning utan CSRF -> 403
        assert c_own.post("/api/auth/logout").status_code == 403
        # Fel Origin-huvud -> 403
        r_bad_origin = c_own.post(
            "/api/cases",
            headers={**h_own, "Origin": "https://evil.example"},
            json={"title": "Test", "case_number": "", "court": ""},
        )
        assert r_bad_origin.status_code == 403


def test_production_refuses_dev_auth_and_requires_group_and_internal_ai(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TP_ENV", "production")
    monkeypatch.setenv("TP_DEV_AUTH", "1")
    monkeypatch.setenv("TP_STORAGE_DIR", str(tmp_path / "s"))
    with pytest.raises(RuntimeError, match="TP_DEV_AUTH"):
        load_settings()

    monkeypatch.setenv("TP_DEV_AUTH", "0")
    monkeypatch.setenv("TP_DATABASE_URL", "postgresql://u:p@db/tp")
    monkeypatch.setenv("TP_SESSION_SECRET", "a" * 40)
    monkeypatch.setenv("TP_WORKER_TOKEN", "b" * 40)
    monkeypatch.setenv("TP_ENTRA_TENANT_ID", "tenant-1")
    monkeypatch.setenv("TP_ENTRA_CLIENT_ID", "client-1")
    monkeypatch.setenv("TP_ENTRA_CLIENT_SECRET", "secret-1")
    monkeypatch.setenv("TP_BASE_URL", "https://transkribering.foynet.se")
    monkeypatch.delenv("TP_ENTRA_ALLOWED_GROUP_ID", raising=False)
    with pytest.raises(RuntimeError, match="TP_ENTRA_ALLOWED_GROUP_ID"):
        load_settings()

    monkeypatch.setenv("TP_ENTRA_ALLOWED_GROUP_ID", "grp-1")
    monkeypatch.setenv("TP_LOCAL_AI_BASE_URL", "https://api.openai.com/v1")
    with pytest.raises(RuntimeError, match="intern/privat"):
        load_settings()


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sign_rs256_jwt(priv: rsa.RSAPrivateKey, kid: str, claims: dict) -> str:
    hdr = _b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": kid}).encode("utf-8"))
    pld = _b64u(json.dumps(claims).encode("utf-8"))
    sig = priv.sign(f"{hdr}.{pld}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{hdr}.{pld}.{_b64u(sig)}"


def test_entra_jwks_signature_and_claim_validation():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": "k1",
        "n": _b64u(pub_nums.n.to_bytes((pub_nums.n.bit_length() + 7) // 8, "big")),
        "e": _b64u(pub_nums.e.to_bytes((pub_nums.e.bit_length() + 7) // 8, "big")),
    }
    now = time.time()
    base_claims = {
        "iss": "https://login.microsoftonline.com/tid-123/v2.0",
        "tid": "tid-123",
        "aud": "cid-456",
        "nonce": "nonce-789",
        "exp": int(now + 300),
        "nbf": int(now - 10),
        "oid": "user-oid",
        "preferred_username": "test@demo.local",
        "groups": ["grp-ok"],
    }
    good = _sign_rs256_jwt(priv, "k1", base_claims)
    verified = verify_entra_id_token_claims(
        good,
        jwks_keys=[jwk],
        tenant_id="tid-123",
        client_id="cid-456",
        expected_nonce="nonce-789",
        allowed_group_id="grp-ok",
        now_ts=now,
    )
    assert verified["oid"] == "user-oid"

    # Manipulerad signatur -> 401
    bad_sig = good[:-4] + "AAAA"
    with pytest.raises(HTTPException) as exc:
        verify_entra_id_token_claims(bad_sig, jwks_keys=[jwk], tenant_id="tid-123", client_id="cid-456", expected_nonce="nonce-789", now_ts=now)
    assert exc.value.status_code == 401

    # Utgången token -> 401
    expired = _sign_rs256_jwt(priv, "k1", {**base_claims, "exp": int(now - 300)})
    with pytest.raises(HTTPException) as exc:
        verify_entra_id_token_claims(expired, jwks_keys=[jwk], tenant_id="tid-123", client_id="cid-456", expected_nonce="nonce-789", now_ts=now)
    assert exc.value.status_code == 401

    # Fel grupp -> 403
    with pytest.raises(HTTPException) as exc:
        verify_entra_id_token_claims(good, jwks_keys=[jwk], tenant_id="tid-123", client_id="cid-456", expected_nonce="nonce-789", allowed_group_id="grp-other", now_ts=now)
    assert exc.value.status_code == 403
