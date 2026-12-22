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


def _sign_hs256_jwt(secret: str, claims: dict, *, alg: str = "HS256") -> str:
    import hashlib
    import hmac

    hdr = _b64u(json.dumps({"alg": alg, "typ": "JWT"}).encode("utf-8"))
    pld = _b64u(json.dumps(claims).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), f"{hdr}.{pld}".encode("utf-8"), hashlib.sha256).digest()
    return f"{hdr}.{pld}.{_b64u(sig)}"


def test_foynet_microsoft_sso_security_and_directory_sync(tmp_path):
    from tp_app.auth import verify_foynet_oauth_jwt
    from tp_app.config import Settings
    from tp_app.main import create_app

    secret = "super-test-foynet-jwt-secret-32chars!!"
    now = int(time.time())
    good_tok = _sign_hs256_jwt(secret, {"id": 42, "iat": now - 5, "exp": now + 300})
    assert verify_foynet_oauth_jwt(good_tok, secret, now_ts=now)["id"] == 42

    # Manipulerad signatur -> 401
    with pytest.raises(HTTPException) as exc:
        verify_foynet_oauth_jwt(good_tok[:-4] + "XXXX", secret, now_ts=now)
    assert exc.value.status_code == 401

    # alg=none -> 401
    none_tok = _sign_hs256_jwt(secret, {"id": 42, "iat": now - 5, "exp": now + 300}, alg="none")
    with pytest.raises(HTTPException) as exc:
        verify_foynet_oauth_jwt(none_tok, secret, now_ts=now)
    assert exc.value.status_code == 401

    # För gammal iat (>300s) -> 401
    stale_tok = _sign_hs256_jwt(secret, {"id": 42, "iat": now - 360, "exp": now + 300})
    with pytest.raises(HTTPException) as exc:
        verify_foynet_oauth_jwt(stale_tok, secret, now_ts=now)
    assert exc.value.status_code == 401

    # End-to-end flöde med subpath /transkribering + replay-skydd + automatisk avstängning
    secret_file = tmp_path / "istlegal-jwt-secret"
    secret_file.write_text(secret, encoding="utf-8")
    dir_file = tmp_path / "foynet-directory.json"
    dir_file.write_text(
        json.dumps(
            {
                "users": [
                    {"id": 42, "email": "sara.ek@demo.local", "display_name": "Sara Ek", "role": "default", "suspended": 0},
                    {"id": 99, "email": "ext@other.example", "display_name": "Extern", "role": "default", "suspended": 0},
                    {"id": 100, "email": "ext2@demo.local", "display_name": "Extern Roll", "role": "external", "suspended": 0},
                ]
            }
        ),
        encoding="utf-8",
    )

    cfg = Settings(
        env="test",
        base_url="https://www.foynet.se/transkribering",
        database_url=f"sqlite:///{tmp_path / 'sso.db'}",
        storage_dir=tmp_path / "storage",
        session_secret="a" * 40,
        worker_token="b" * 40,
        dev_auth=False,
        entra_tenant_id="",
        entra_client_id="",
        entra_client_secret="",
        entra_allowed_group_id="",
        foynet_jwt_secret_file=str(secret_file),
        foynet_directory_file=str(dir_file),
        foynet_sso_login_url="https://www.foynet.se/api/auth/oauth/microsoft/login",
        allowed_email_domains=("demo.local",),
        use_x_accel_redirect=False,
        x_accel_prefix="/internal-audio",
        local_ai_base_url="",
        local_ai_token="",
        local_ai_model="",
        max_upload_bytes=1024 * 1024,
        cookie_secure=True,
        seed_demo_on_startup=False,
    )
    assert cfg.base_path == "/transkribering"
    assert cfg.cookie_path == "/transkribering/"
    assert cfg.cookie_name == "tp_session"
    assert cfg.auth_mode == "foynet_microsoft"

    app = create_app(cfg)
    with TestClient(app, base_url="https://www.foynet.se") as client:
        # 1. Starta login -> 302 till Foynet Microsoft SSO + tp_sso_nonce-cookie
        r_start = client.get("/api/auth/login", follow_redirects=False)
        assert r_start.status_code == 302
        loc = r_start.headers["location"]
        assert loc.startswith("https://www.foynet.se/api/auth/oauth/microsoft/login?redirectPath=")
        import urllib.parse

        redir_path = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["redirectPath"][0]
        assert redir_path.startswith("/transkribering/api/auth/callback?sso_id=")
        sso_id = urllib.parse.parse_qs(urllib.parse.urlparse(redir_path).query)["sso_id"][0]

        # TestClient skickar cookies som matchar Path=/transkribering/api/auth/ endast om vi läser den ur Set-Cookie
        set_cookie_hdr = r_start.headers.get("set-cookie", "")
        assert "tp_sso_nonce=" in set_cookie_hdr
        nonce_val = set_cookie_hdr.split("tp_sso_nonce=", 1)[1].split(";", 1)[0]

        # 2. Extern användare (id=99, fel domän) -> nekas med 403
        bad_user_tok = _sign_hs256_jwt(secret, {"id": 99, "iat": now, "exp": now + 300})
        r_start2 = client.get("/api/auth/login", follow_redirects=False)
        redir2 = urllib.parse.parse_qs(urllib.parse.urlparse(r_start2.headers["location"]).query)["redirectPath"][0]
        sso_id2 = urllib.parse.parse_qs(urllib.parse.urlparse(redir2).query)["sso_id"][0]
        nonce2 = r_start2.headers["set-cookie"].split("tp_sso_nonce=", 1)[1].split(";", 1)[0]
        r_deny = client.get(
            f"/api/auth/callback?sso_id={sso_id2}&oauthToken={bad_user_tok}",
            cookies={"tp_sso_nonce": nonce2},
            follow_redirects=False,
        )
        assert r_deny.status_code == 403

        # 3. Giltig Foyen-användare (id=42) -> 303 till /transkribering/ + sessionscookie
        r_cb = client.get(
            f"/api/auth/callback?sso_id={sso_id}&oauthToken={good_tok}",
            cookies={"tp_sso_nonce": nonce_val},
            follow_redirects=False,
        )
        assert r_cb.status_code == 303
        assert r_cb.headers["location"] == "/transkribering/"
        sess_hdr = [h for h in r_cb.headers.get_list("set-cookie") if h.startswith("tp_session=")]
        assert sess_hdr and "Path=/transkribering/" in sess_hdr[0] and "HttpOnly" in sess_hdr[0] and "Secure" in sess_hdr[0]
        sess_val = sess_hdr[0].split("tp_session=", 1)[1].split(";", 1)[0]

        # 4. Replay av samma sso_id -> 400
        r_replay = client.get(
            f"/api/auth/callback?sso_id={sso_id}&oauthToken={good_tok}",
            cookies={"tp_sso_nonce": nonce_val},
            follow_redirects=False,
        )
        assert r_replay.status_code == 400

        # 5. Autentiserat anrop fungerar
        r_me = client.get("/api/auth/me", cookies={"tp_session": sess_val})
        assert r_me.status_code == 200
        assert r_me.json()["authenticated"] is True
        assert r_me.json()["user"]["email"] == "sara.ek@demo.local"

        # 6. Användaren tas bort/stängs av i Foynet-katalogen -> sessionen bryts automatiskt
        time.sleep(0.02)
        dir_file.write_text(
            json.dumps(
                {
                    "users": [
                        {"id": 43, "email": "other.staff@demo.local", "display_name": "Other Staff", "role": "default", "suspended": 0}
                    ]
                }
            ),
            encoding="utf-8",
        )
        r_cases_after = client.get("/api/cases", cookies={"tp_session": sess_val})
        assert r_cases_after.status_code in (401, 403)


def test_same_origin_logout_from_foynet(tmp_path):
    """Same-origin federated logout from Foynet revokes session without portal CSRF token, while blocking cross-origin."""
    cfg = Settings(
        env="test",
        base_url="https://www.foynet.se/transkribering",
        database_url=f"sqlite:///{tmp_path / 'tp.db'}",
        storage_dir=tmp_path / "storage",
        session_secret="c" * 40,
        worker_token="d" * 40,
        dev_auth=True,
        entra_tenant_id="",
        entra_client_id="",
        entra_client_secret="",
        entra_allowed_group_id="",
        foynet_jwt_secret_file="",
        foynet_directory_file="",
        foynet_sso_login_url="",
        allowed_email_domains=("demo.local",),
        use_x_accel_redirect=False,
        x_accel_prefix="/internal-audio",
        local_ai_base_url="",
        local_ai_token="",
        local_ai_model="",
        max_upload_bytes=1024 * 1024,
        cookie_secure=False,
        seed_demo_on_startup=False,
    )
    app = create_app(cfg)
    with TestClient(app, base_url="https://www.foynet.se") as client:
        r_login = client.post("/api/auth/dev-login", json={"user_id": "dev-owner"})
        assert r_login.status_code == 200
        prefix = f"{cfg.cookie_name}="
        sess_hdr = [h for h in r_login.headers.get_list("set-cookie") if h.startswith(prefix)]
        assert sess_hdr
        sess_val = sess_hdr[0].split(prefix, 1)[1].split(";", 1)[0]
        assert client.get("/api/auth/me", cookies={cfg.cookie_name: sess_val}).json()["authenticated"] is True

        # Cross-origin attempt is blocked with 403 and session stays active
        r_evil = client.post(
            "/api/auth/logout",
            cookies={cfg.cookie_name: sess_val},
            headers={
                "X-TP-Same-Origin-Logout": "1",
                "Origin": "https://evil.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert r_evil.status_code == 403
        assert client.get("/api/auth/me", cookies={cfg.cookie_name: sess_val}).json()["authenticated"] is True

        # Missing Origin is blocked with 403
        r_no_origin = client.post(
            "/api/auth/logout",
            cookies={cfg.cookie_name: sess_val},
            headers={"X-TP-Same-Origin-Logout": "1"},
        )
        assert r_no_origin.status_code == 403
        assert client.get("/api/auth/me", cookies={cfg.cookie_name: sess_val}).json()["authenticated"] is True

        # Strict same-origin logout from Foynet succeeds and revokes session
        r_ok = client.post(
            "/api/auth/logout",
            cookies={cfg.cookie_name: sess_val},
            headers={
                "X-TP-Same-Origin-Logout": "1",
                "Origin": "https://www.foynet.se",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"ok": True}
        assert client.get("/api/auth/me", cookies={cfg.cookie_name: sess_val}).json()["authenticated"] is False
