"""Autentisering: Direkt Microsoft Entra ID OIDC (Authorization Code + PKCE + JWKS RS256) + __Host- sessionscookie.

I lokal utvecklingsmiljö (TP_DEV_AUTH=1, spärrad när TP_ENV=production) finns en snabb
användarväxlare med helt syntetiska demokonton så att man kan testa samredigering och jäv lokalt.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException, Request, Response

from .audit import log_security_event
from .config import Settings
from .db import CursorWrapper, Database, utcnow_iso

SESSION_TTL_HOURS = 12
OIDC_COOKIE = "tp_oidc_state"
FOYNET_SSO_COOKIE = "tp_sso_nonce"
_JWKS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_JWKS_TTL_S = 3600.0
_DIR_MTIME_CACHE: dict[str, int] = {}
_FOYNET_ROLE_BY_UID: dict[str, str] = {}


def get_foynet_role(user: dict[str, Any]) -> str:
    """Return raw Foynet role (admin/manager/superuser/partner/default) for UI parity."""
    raw = _FOYNET_ROLE_BY_UID.get(str(user.get("id") or ""))
    if raw:
        return raw
    return "admin" if user.get("role") == "admin" else "default"

DEV_USERS = [
    {"id": "dev-owner", "email": "anna.lind@demo.local", "display_name": "Anna Lind", "role": "staff"},
    {"id": "dev-editor", "email": "karin.holm@demo.local", "display_name": "Karin Holm", "role": "staff"},
    {"id": "dev-blocked", "email": "erik.berg@demo.local", "display_name": "Erik Berg", "role": "staff"},
]


def _b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign_blob(secret: str, payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_blob(secret: str, token: str) -> dict[str, Any] | None:
    if "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        return json.loads(_b64url_decode(b64).decode("utf-8"))
    except Exception:
        return None


def _rsa_public_key_from_jwk(jwk: dict[str, Any]) -> rsa.RSAPublicKey:
    n_int = int.from_bytes(_b64url_decode(jwk["n"]), "big")
    e_int = int.from_bytes(_b64url_decode(jwk["e"]), "big")
    return rsa.RSAPublicNumbers(e_int, n_int).public_key()


def verify_entra_id_token_claims(
    id_token: str,
    *,
    jwks_keys: list[dict[str, Any]],
    tenant_id: str,
    client_id: str,
    expected_nonce: str,
    allowed_group_id: str = "",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Kryptografisk verifiering av Entra ID id_token (RS256-signatur, iss, tid, aud, exp, nbf, nonce, grupp)."""
    parts = id_token.split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Ogiltig id_token från Entra ID.")
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        signature = _b64url_decode(parts[2])
    except Exception:
        raise HTTPException(status_code=401, detail="Kunde inte tolka id_token från Entra ID.")

    if header.get("alg") != "RS256":
        raise HTTPException(status_code=401, detail="Endast RS256 stöds för Entra ID id_token.")
    kid = header.get("kid")
    jwk = next((k for k in jwks_keys if k.get("kid") == kid and k.get("kty") == "RSA"), None)
    if not jwk:
        raise HTTPException(status_code=401, detail="Okänd signeringsnyckel (kid) i Entra ID id_token.")

    pub = _rsa_public_key_from_jwk(jwk)
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    try:
        pub.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise HTTPException(status_code=401, detail="Ogiltig kryptografisk signatur på Entra ID id_token.")

    now = time.time() if now_ts is None else now_ts
    leeway = 60.0
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or float(exp) + leeway < now:
        raise HTTPException(status_code=401, detail="Entra ID id_token har gått ut.")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and float(nbf) - leeway > now:
        raise HTTPException(status_code=401, detail="Entra ID id_token är ännu inte giltig.")

    expected_iss = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
    if claims.get("iss") != expected_iss or claims.get("tid") != tenant_id:
        raise HTTPException(status_code=401, detail="OIDC-utfärdare (iss/tid) matchar inte Foyen-tenanten.")
    if claims.get("aud") != client_id:
        raise HTTPException(status_code=401, detail="OIDC-mottagare (aud) matchar inte.")
    if not hmac.compare_digest(str(claims.get("nonce") or ""), expected_nonce):
        raise HTTPException(status_code=401, detail="OIDC-nonce matchar inte.")

    if allowed_group_id:
        if "_claim_names" in claims and "groups" in (claims.get("_claim_names") or {}):
            raise HTTPException(
                status_code=403,
                detail="Kontot har grupp-overage (>200 grupper). Konfigurera Entra App-specifika säkerhetsgrupper.",
            )
        groups = claims.get("groups") or []
        if allowed_group_id not in groups:
            raise HTTPException(status_code=403, detail="Kontot ingår inte i behörig Foyen-grupp.")
    return claims


async def _fetch_entra_jwks(client: httpx.AsyncClient, tenant_id: str, *, force_refresh: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    cached = _JWKS_CACHE.get(tenant_id)
    if cached and not force_refresh and (now - cached[0]) < _JWKS_TTL_S:
        return cached[1]
    jwks_url = f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"
    resp = await client.get(jwks_url)
    if resp.status_code != 200:
        raise HTTPException(status_code=503, detail="Kunde inte hämta Entra ID JWKS-nycklar.")
    keys = resp.json().get("keys") or []
    _JWKS_CACHE[tenant_id] = (now, keys)
    return keys


def ensure_dev_users(db: Database, settings: Settings) -> None:
    if not settings.dev_auth:
        return
    with db.transaction(write=True) as cur:
        for u in DEV_USERS:
            existing = cur.fetchone("SELECT id FROM users WHERE id = %s", (u["id"],))
            if not existing:
                cur.execute(
                    """
                    INSERT INTO users (id, email, display_name, role, suspended, policy_epoch)
                    VALUES (%s, %s, %s, %s, %s, 1)
                    """,
                    (u["id"], u["email"], u["display_name"], u["role"], False),
                )


def create_session(cur: CursorWrapper, user: dict[str, Any], *, method: str | None = None) -> tuple[str, str]:
    sid = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    expires = (datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    cur.execute(
        """
        INSERT INTO sessions (id, user_id, csrf_token, policy_epoch, expires_at)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (sid, user["id"], csrf, int(user.get("policy_epoch", 1)), expires),
    )
    login_method = method or ("dev" if user["id"].startswith("dev-") else "entra_oidc")
    log_security_event(
        cur,
        action="login",
        actor_id=user["id"],
        actor_name=user["display_name"],
        detail={"method": login_method},
    )
    return sid, csrf


def set_session_cookie(response: Response, settings: Settings, session_id: str) -> None:
    response.set_cookie(
        key=settings.cookie_name,
        value=session_id,
        max_age=SESSION_TTL_HOURS * 3600,
        path=settings.cookie_path,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(key=settings.cookie_name, path=settings.cookie_path)


def get_current_session(request: Request, db: Database, settings: Settings) -> tuple[dict[str, Any], dict[str, Any]]:
    sid = request.cookies.get(settings.cookie_name)
    if not sid:
        raise HTTPException(status_code=401, detail="Ej inloggad.")
    now = utcnow_iso()
    with db.transaction(write=False) as cur:
        row = cur.fetchone(
            """
            SELECT s.id AS sid, s.csrf_token, s.policy_epoch AS sess_epoch, s.expires_at,
                   u.id, u.email, u.display_name, u.role, u.suspended, u.policy_epoch AS user_epoch
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.id = %s
            """,
            (sid,),
        )
    if not row:
        raise HTTPException(status_code=401, detail="Ogiltig session.")
    if str(row["expires_at"]) <= now:
        with db.transaction(write=True) as cur:
            cur.execute("DELETE FROM sessions WHERE id = %s", (sid,))
        raise HTTPException(status_code=401, detail="Sessionen har gått ut.")
    if row["suspended"] or int(row["sess_epoch"]) != int(row["user_epoch"]) or row["role"] not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Kontot är inaktiverat eller saknar behörighet.")
    user = {
        "id": row["id"],
        "email": row["email"],
        "display_name": row["display_name"],
        "role": row["role"],
        "suspended": bool(row["suspended"]),
        "policy_epoch": int(row["user_epoch"]),
    }
    session = {"id": row["sid"], "csrf_token": row["csrf_token"]}
    return user, session


def verify_csrf_and_origin(request: Request, settings: Settings, session: dict[str, Any]) -> None:
    """Strikt CSRF- och Origin-kontroll på alla tillståndsändrande anrop."""
    origin = request.headers.get("origin")
    if origin:
        expected = urllib.parse.urlparse(settings.base_url)
        got = urllib.parse.urlparse(origin)
        if (got.scheme, got.netloc) != (expected.scheme, expected.netloc):
            raise HTTPException(status_code=403, detail="Ogiltigt Origin-huvud.")
    sec_fetch = request.headers.get("sec-fetch-site")
    if sec_fetch and sec_fetch not in ("same-origin", "same-site", "none"):
        raise HTTPException(status_code=403, detail="Cross-site anrop blockerat.")
    csrf_hdr = request.headers.get("x-csrf-token", "")
    if not hmac.compare_digest(csrf_hdr, session["csrf_token"]):
        raise HTTPException(status_code=403, detail="Ogiltig CSRF-token.")


def verify_same_origin_logout(request: Request, settings: Settings) -> None:
    """Strict same-origin validation for federated logout triggered by Foynet on the same origin."""
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        raise HTTPException(status_code=403, detail="Saknar Origin-huvud för same-origin utloggning.")
    expected = urllib.parse.urlparse(settings.base_url)
    got = urllib.parse.urlparse(origin)
    if (got.scheme, got.netloc) != (expected.scheme, expected.netloc):
        raise HTTPException(status_code=403, detail="Ogiltigt Origin-huvud.")
    sec_fetch = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch and sec_fetch != "same-origin":
        raise HTTPException(status_code=403, detail="Cross-site anrop blockerat.")


def start_entra_oidc(settings: Settings, response: Response) -> str:
    if not (settings.entra_tenant_id and settings.entra_client_id):
        raise HTTPException(status_code=503, detail="Entra ID OIDC är inte konfigurerat.")
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")

    signed = _sign_blob(
        settings.session_secret,
        {"state": state, "nonce": nonce, "verifier": verifier, "exp": int(time.time()) + 600},
    )
    response.set_cookie(
        key=OIDC_COOKIE,
        value=signed,
        max_age=600,
        path=f"{settings.base_path}/api/auth/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )
    params = urllib.parse.urlencode(
        {
            "client_id": settings.entra_client_id,
            "response_type": "code",
            "redirect_uri": f"{settings.base_url}/api/auth/callback",
            "response_mode": "query",
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"https://login.microsoftonline.com/{settings.entra_tenant_id}/oauth2/v2.0/authorize?{params}"


async def complete_entra_oidc(request: Request, response: Response, db: Database, settings: Settings, code: str, state: str) -> dict[str, Any]:
    raw_cookie = request.cookies.get(OIDC_COOKIE)
    data = _verify_blob(settings.session_secret, raw_cookie) if raw_cookie else None
    response.delete_cookie(OIDC_COOKIE, path=f"{settings.base_path}/api/auth/")
    if not data or data.get("exp", 0) < int(time.time()) or not hmac.compare_digest(str(data.get("state", "")), state):
        raise HTTPException(status_code=400, detail="Ogiltigt OIDC-tillstånd (state). Försök logga in igen.")

    token_url = f"https://login.microsoftonline.com/{settings.entra_tenant_id}/oauth2/v2.0/token"
    async with httpx.AsyncClient(timeout=15.0) as client:
        tok_resp = await client.post(
            token_url,
            data={
                "client_id": settings.entra_client_id,
                "client_secret": settings.entra_client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": f"{settings.base_url}/api/auth/callback",
                "code_verifier": data["verifier"],
            },
        )
        if tok_resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Kunde inte verifiera inloggningen mot Entra ID.")
        id_token = str(tok_resp.json().get("id_token") or "")
        jwks_keys = await _fetch_entra_jwks(client, settings.entra_tenant_id)
        try:
            claims = verify_entra_id_token_claims(
                id_token,
                jwks_keys=jwks_keys,
                tenant_id=settings.entra_tenant_id,
                client_id=settings.entra_client_id,
                expected_nonce=str(data.get("nonce") or ""),
                allowed_group_id=settings.entra_allowed_group_id,
            )
        except HTTPException as exc:
            if exc.status_code == 401 and "Okänd signeringsnyckel" in str(exc.detail):
                jwks_keys = await _fetch_entra_jwks(client, settings.entra_tenant_id, force_refresh=True)
                claims = verify_entra_id_token_claims(
                    id_token,
                    jwks_keys=jwks_keys,
                    tenant_id=settings.entra_tenant_id,
                    client_id=settings.entra_client_id,
                    expected_nonce=str(data.get("nonce") or ""),
                    allowed_group_id=settings.entra_allowed_group_id,
                )
            else:
                raise

    oid = str(claims.get("oid") or claims.get("sub") or "").strip()
    email = str(claims.get("preferred_username") or claims.get("email") or "").strip().lower()
    display_name = str(claims.get("name") or email).strip()
    if not oid or not email:
        raise HTTPException(status_code=401, detail="Entra ID saknade oid/email.")

    user_id = f"entra-{oid}"
    with db.transaction(write=True) as cur:
        existing = cur.fetchone("SELECT * FROM users WHERE id = %s", (user_id,))
        if existing:
            if existing["suspended"]:
                raise HTTPException(status_code=403, detail="Kontot är inaktiverat.")
            cur.execute(
                "UPDATE users SET email = %s, display_name = %s, updated_at = %s WHERE id = %s",
                (email, display_name, utcnow_iso(), user_id),
            )
            user = cur.fetchone("SELECT * FROM users WHERE id = %s", (user_id,))
        else:
            cur.execute(
                "INSERT INTO users (id, email, display_name, role, suspended, policy_epoch) VALUES (%s, %s, %s, 'staff', %s, 1)",
                (user_id, email, display_name, False),
            )
            user = cur.fetchone("SELECT * FROM users WHERE id = %s", (user_id,))
        assert user is not None
        sid, _ = create_session(cur, user)
    set_session_cookie(response, settings, sid)
    return user


# ---------------- Foynet Microsoft SSO (befintlig verifierad Foyen Entra ID via www.foynet.se) ----------------

def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def display_name_from_email(email: str) -> str:
    local = email.split("@", 1)[0].strip()
    if not local:
        return email
    parts = [p for p in local.replace("_", ".").split(".") if p]
    formatted: list[str] = []
    for p in parts:
        sub = "-".join(seg[:1].upper() + seg[1:] if seg else "" for seg in p.split("-"))
        formatted.append(sub)
    return " ".join(formatted) or email


def _is_allowed_email(email: str, allowed_domains: tuple[str, ...]) -> bool:
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1].strip().lower()
    if not domain:
        return False
    if not allowed_domains:
        return False
    return domain in allowed_domains


def verify_foynet_oauth_jwt(token: str, secret: str, *, now_ts: float | None = None) -> dict[str, Any]:
    """Strikt kryptografisk verifiering av kortlivad HS256-JWT från Foynets Microsoft SSO."""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Ogiltig inloggningstoken från Foynet.")
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=401, detail="Kunde inte tolka inloggningstoken från Foynet.")

    if not isinstance(header, dict) or not isinstance(payload, dict) or header.get("alg") != "HS256":
        raise HTTPException(status_code=401, detail="Endast HS256 stöds för Foynet-inloggning.")

    signing_input = f"{parts[0]}.{parts[1]}".encode("utf-8")
    expected_sig = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(parts[2], expected_sig):
        raise HTTPException(status_code=401, detail="Ogiltig kryptografisk signatur på inloggningstoken.")

    # Block cross-purpose token confusion: reject direct transcription (tp_direct),
    # MFA challenge (scope), MCP OAuth (type), and single-user (p) JWTs.
    if (
        "purpose" in payload
        or "aud" in payload
        or "scope" in payload
        or "type" in payload
        or "p" in payload
    ):
        raise HTTPException(status_code=401, detail="Fel tokentyp för Foynet-inloggning.")

    now = time.time() if now_ts is None else now_ts
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or float(exp) <= now:
        raise HTTPException(status_code=401, detail="Inloggningstoken har gått ut.")
    iat = payload.get("iat")
    if isinstance(iat, bool) or not isinstance(iat, (int, float)) or float(iat) > now + 60 or (now - float(iat)) > 300:
        raise HTTPException(status_code=401, detail="Inloggningstoken är inte färsk. Försök logga in igen.")
    uid = payload.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid < 1:
        raise HTTPException(status_code=401, detail="Ogiltigt användar-ID i inloggningstoken.")
    return payload


_JWT_SECRET_CACHE: dict[str, tuple[int, str]] = {}


def _read_foynet_jwt_secret(settings: Settings) -> str:
    if not settings.foynet_jwt_secret_file:
        raise HTTPException(status_code=503, detail="Signeringsnyckel för Foynet direkttranskribering saknas.")
    p = Path(settings.foynet_jwt_secret_file)
    if not p.is_file():
        raise HTTPException(status_code=503, detail="Signeringsnyckel för Foynet direkttranskribering saknas.")
    mtime_ns = p.stat().st_mtime_ns
    key = str(p)
    cached = _JWT_SECRET_CACHE.get(key)
    if cached and cached[0] == mtime_ns:
        return cached[1]
    secret = p.read_text(encoding="utf-8").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Tom signeringsnyckel för Foynet direkttranskribering.")
    _JWT_SECRET_CACHE[key] = (mtime_ns, secret)
    return secret


def verify_foynet_direct_jwt(token: str, secret: str, *, now_ts: float | None = None) -> dict[str, Any]:
    """Strict verification for purpose-scoped Foynet direct transcription tokens (blocks MFA/MCP token confusion)."""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Ogiltig bearer-token.")
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=401, detail="Kunde inte tolka bearer-token.")

    if not isinstance(header, dict) or not isinstance(payload, dict) or header.get("alg") != "HS256":
        raise HTTPException(status_code=401, detail="Endast HS256-tokens stöds.")

    signing_input = f"{parts[0]}.{parts[1]}".encode("utf-8")
    expected_sig = _b64url_encode(hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(parts[2], expected_sig):
        raise HTTPException(status_code=401, detail="Ogiltig signatur på bearer-token.")

    # Reject other token types signed with the same Foynet JWT_SECRET (MFA challenges, MCP OAuth, single-user)
    if "scope" in payload or "type" in payload or "p" in payload:
        raise HTTPException(status_code=401, detail="Fel tokentyp för direkttranskribering.")
    if payload.get("purpose") != "tp_direct" or payload.get("aud") != "tp-direct":
        raise HTTPException(status_code=401, detail="Token saknar behörighet för direkttranskribering (tp_direct).")

    now = time.time() if now_ts is None else now_ts
    exp = payload.get("exp")
    iat = payload.get("iat")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or float(exp) <= now:
        raise HTTPException(status_code=401, detail="Bearer-token har gått ut.")
    if isinstance(iat, bool) or not isinstance(iat, (int, float)) or float(iat) > now + 60:
        raise HTTPException(status_code=401, detail="Ogiltig utfärdandetid i bearer-token.")
    if float(exp) - float(iat) > 1800:
        raise HTTPException(status_code=401, detail="Bearer-token har för lång livslängd (max 30 min).")
    nbf = payload.get("nbf")
    if nbf is not None:
        if isinstance(nbf, bool) or not isinstance(nbf, (int, float)) or float(nbf) - 30 > now:
            raise HTTPException(status_code=401, detail="Bearer-token är ännu inte giltig.")

    jti = payload.get("jti")
    if not isinstance(jti, str) or len(jti.strip()) < 8:
        raise HTTPException(status_code=401, detail="Saknar giltigt jti i bearer-token.")

    uid = payload.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid < 1:
        raise HTTPException(status_code=401, detail="Ogiltigt användar-ID i bearer-token.")
    return payload


def authenticate_direct_bearer(request: Request, db: Database, settings: Settings) -> dict[str, Any]:
    """Bearer-only auth for /api/direct/* (never accepts cookies; enforces active internal @foyen.se)."""
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if not auth_hdr.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Kräver Authorization: Bearer-token.")
    token = auth_hdr[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Tom bearer-token.")

    # Local development shortcut ONLY when dev_auth is explicitly enabled and not in production
    if settings.dev_auth and settings.env != "production" and token.startswith("dev:"):
        dev_uid = token[4:].strip()
        with db.transaction(write=False) as cur:
            user = cur.fetchone("SELECT * FROM users WHERE id = %s", (dev_uid,))
        if not user or bool(user["suspended"]):
            raise HTTPException(status_code=403, detail="Ogiltigt dev-konto.")
        return {
            "id": user["id"],
            "email": user["email"],
            "display_name": user["display_name"],
            "role": user["role"],
        }

    secret = _read_foynet_jwt_secret(settings)
    payload = verify_foynet_direct_jwt(token, secret)

    if settings.foynet_directory_file:
        sync_foynet_directory(db, settings)
    elif settings.env == "production":
        raise HTTPException(status_code=503, detail="Foynet-användarkatalog är inte konfigurerad.")

    user_id = f"foynet:{int(payload['id'])}"
    with db.transaction(write=False) as cur:
        user = cur.fetchone("SELECT * FROM users WHERE id = %s", (user_id,))
    if not user or bool(user["suspended"]) or user["role"] not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Kontot saknar behörighet för direkttranskribering.")
    email = str(user["email"] or "").strip().lower()
    if not _is_allowed_email(email, settings.allowed_email_domains):
        raise HTTPException(status_code=403, detail="Endast aktiva Foyen-konton har åtkomst.")
    tok_username = payload.get("username")
    if tok_username is not None and str(tok_username).strip().lower() != email:
        raise HTTPException(status_code=401, detail="Användarnamnet i token matchar inte kontot.")
    return {
        "id": user["id"],
        "email": email,
        "display_name": user["display_name"],
        "role": user["role"],
    }


def sync_foynet_directory(db: Database, settings: Settings, *, force: bool = False) -> int:
    """Synkar aktiva medarbetare från Foynets läsbara katalogfil (inga lösenordshashar).

    Avstängda eller borttagna användare i Foynet inaktiveras automatiskt även här och får
    sin policy_epoch höjd så att aktiva sessioner och SSE-strömmar bryts direkt.
    """
    if not settings.foynet_directory_file:
        return 0
    path = Path(settings.foynet_directory_file)
    if not path.is_file():
        return 0
    mtime_ns = path.stat().st_mtime_ns
    cache_key = str(path)
    if not force and _DIR_MTIME_CACHE.get(cache_key) == mtime_ns:
        return 0

    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = raw.get("users", []) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return 0

    active: dict[str, dict[str, Any]] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        foynet_id = item.get("id")
        if isinstance(foynet_id, bool) or not isinstance(foynet_id, int) or foynet_id < 1:
            continue
        if int(item.get("suspended") or 0) != 0:
            continue
        raw_role = str(item.get("role") or "default").strip().lower()
        if raw_role == "external":
            continue
        email = str(item.get("email") or item.get("username") or "").strip().lower()
        if not _is_allowed_email(email, settings.allowed_email_domains):
            continue
        display_name = str(item.get("display_name") or "").strip() or display_name_from_email(email)
        uid = f"foynet:{foynet_id}"
        active[uid] = {
            "id": uid,
            "email": email,
            "display_name": display_name,
            "role": "admin" if raw_role == "admin" else "staff",
            "foynet_role": raw_role,
        }

    # Skydda mot korrupt/tom katalogfil så att inte alla konton avstängs av misstag
    if not active:
        return 0

    for uid, info in active.items():
        _FOYNET_ROLE_BY_UID[uid] = info["foynet_role"]

    now = utcnow_iso()
    with db.transaction(write=True) as cur:
        existing_rows = cur.fetchall("SELECT id, email, display_name, role, suspended FROM users WHERE id LIKE %s", ("foynet:%",))
        existing_map = {r["id"]: r for r in existing_rows}

        for uid, info in active.items():
            prev = existing_map.get(uid)
            if not prev:
                cur.execute(
                    """
                    INSERT INTO users (id, email, display_name, role, suspended, policy_epoch, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, 1, %s, %s)
                    """,
                    (uid, info["email"], info["display_name"], info["role"], False, now, now),
                )
            elif (
                prev["email"] != info["email"]
                or prev["display_name"] != info["display_name"]
                or prev["role"] != info["role"]
                or bool(prev["suspended"])
            ):
                cur.execute(
                    """
                    UPDATE users
                    SET email = %s, display_name = %s, role = %s, suspended = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (info["email"], info["display_name"], info["role"], False, now, uid),
                )

        # Inaktivera användare som inte längre är aktiva i Foynet
        for uid, prev in existing_map.items():
            if uid not in active and not bool(prev["suspended"]):
                cur.execute(
                    """
                    UPDATE users
                    SET suspended = %s, policy_epoch = policy_epoch + 1, updated_at = %s
                    WHERE id = %s
                    """,
                    (True, now, uid),
                )
                cur.execute("DELETE FROM sessions WHERE user_id = %s", (uid,))

    _DIR_MTIME_CACHE[cache_key] = mtime_ns
    return len(active)


def start_foynet_microsoft_sso(db: Database, settings: Settings, response: Response) -> str:
    if settings.auth_mode != "foynet_microsoft":
        raise HTTPException(status_code=503, detail="Foynet Microsoft SSO är inte konfigurerat.")
    sso_id = secrets.token_hex(18)
    cookie_nonce = secrets.token_hex(18)
    now_iso = utcnow_iso()
    exp_iso = (datetime.now(timezone.utc) + timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    with db.transaction(write=True) as cur:
        cur.execute("DELETE FROM sso_pending WHERE expires_at <= %s", (now_iso,))
        cur.execute(
            "INSERT INTO sso_pending (id, cookie_nonce, expires_at) VALUES (%s, %s, %s)",
            (sso_id, cookie_nonce, exp_iso),
        )

    response.set_cookie(
        key=FOYNET_SSO_COOKIE,
        value=cookie_nonce,
        max_age=300,
        path=f"{settings.base_path}/api/auth/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )
    return_path = f"{settings.base_path}/api/auth/callback?sso_id={sso_id}"
    return f"{settings.foynet_sso_login_url}?redirectPath={urllib.parse.quote(return_path, safe='')}"


def complete_foynet_microsoft_sso(
    request: Request,
    response: Response,
    db: Database,
    settings: Settings,
    sso_id: str,
    oauth_token: str,
) -> dict[str, Any]:
    cookie_nonce = request.cookies.get(FOYNET_SSO_COOKIE) or ""
    response.delete_cookie(FOYNET_SSO_COOKIE, path=f"{settings.base_path}/api/auth/")
    if not sso_id or not oauth_token or not cookie_nonce:
        raise HTTPException(status_code=400, detail="Inloggningssessionen saknar nödvändiga uppgifter. Försök igen.")

    now_iso = utcnow_iso()
    with db.transaction(write=True) as cur:
        pending = cur.fetchone("SELECT id, cookie_nonce, expires_at FROM sso_pending WHERE id = %s", (sso_id,))
        cur.execute("DELETE FROM sso_pending WHERE id = %s", (sso_id,))
    if not pending or str(pending["expires_at"]) <= now_iso:
        raise HTTPException(status_code=400, detail="Inloggningssessionen har gått ut. Försök logga in igen.")
    if not hmac.compare_digest(cookie_nonce, str(pending["cookie_nonce"])):
        raise HTTPException(status_code=400, detail="Ogiltig inloggningssession. Försök logga in igen.")

    secret_path = Path(settings.foynet_jwt_secret_file)
    if not secret_path.is_file():
        raise HTTPException(status_code=503, detail="Signeringsnyckel för Foynet SSO saknas.")
    jwt_secret = secret_path.read_text(encoding="utf-8").strip()
    payload = verify_foynet_oauth_jwt(oauth_token, jwt_secret)

    # Synka färsk katalog innan vi godkänner användaren
    sync_foynet_directory(db, settings)
    user_id = f"foynet:{int(payload['id'])}"

    with db.transaction(write=True) as cur:
        user = cur.fetchone("SELECT * FROM users WHERE id = %s", (user_id,))
        if not user or bool(user["suspended"]):
            raise HTTPException(
                status_code=403,
                detail="Kontot är inte behörigt i Transkriberingsportalen (kräver aktivt @foyen.se-konto).",
            )
        if not _is_allowed_email(str(user["email"]), settings.allowed_email_domains):
            raise HTTPException(status_code=403, detail="Endast behöriga Foyen-konton har åtkomst.")
        sid, _ = create_session(cur, user, method="foynet_microsoft_sso")

    set_session_cookie(response, settings, sid)
    return user
