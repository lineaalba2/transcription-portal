#!/usr/bin/env python3
"""Read-only export av aktiva Foyen-medarbetare (utan lösenordshashar/TOTP) för Transkriberingsportalen.

Läser enbart `file:/home/rigg/istlegal/istlegal.db?mode=ro`, filtrerar strikt till
aktiva interna medarbetare inom tillåtna e-postdomäner och skriver atomiskt en ren
JSON-fil utan lösenord eller hemligheter.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

DB_PATH = os.environ.get("FOYNET_DB_PATH", "/home/rigg/istlegal/istlegal.db")
OUT_PATH = Path(os.environ.get("TP_DIRECTORY_OUT", "/home/rigg/transcription-portal/secrets/foynet-directory.json"))
ALLOWED_DOMAINS = tuple(
    d.strip().lower().lstrip("@")
    for d in os.environ.get("TP_ALLOWED_EMAIL_DOMAINS", "foyen.se").split(",")
    if d.strip()
)
TARGET_GID = int(os.environ.get("TP_SECRETS_GID", "10001"))


def _display_name(email: str) -> str:
    local = email.split("@", 1)[0].strip()
    parts = [p for p in local.replace("_", ".").split(".") if p]
    out: list[str] = []
    for p in parts:
        out.append("-".join(seg[:1].upper() + seg[1:] if seg else "" for seg in p.split("-")))
    return " ".join(out) or email


def main() -> int:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5.0)
    try:
        rows = con.execute(
            """
            SELECT id, lower(trim(username)), role, suspended, is_client_portal_user
            FROM users
            WHERE username IS NOT NULL AND trim(username) != ''
            ORDER BY id ASC
            """
        ).fetchall()
    finally:
        con.close()

    users: list[dict[str, object]] = []
    for uid, username, role, suspended, is_client in rows:
        if int(suspended or 0) != 0:
            continue
        if int(is_client or 0) != 0:
            continue
        role_norm = str(role or "default").strip().lower()
        if role_norm == "external":
            continue
        if "@" not in username:
            continue
        domain = username.rsplit("@", 1)[1].strip().lower()
        if domain not in ALLOWED_DOMAINS:
            continue
        users.append(
            {
                "id": int(uid),
                "email": username,
                "display_name": _display_name(username),
                "role": role_norm,
                "suspended": 0,
            }
        )

    if not users:
        print("ERROR: empty Foyen directory export refused", file=sys.stderr)
        return 1

    payload = json.dumps(
        {"source": "foynet:istlegal.db:ro", "allowed_domains": list(ALLOWED_DOMAINS), "users": users},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    old = OUT_PATH.read_bytes() if OUT_PATH.exists() else b""
    changed = payload != old
    if changed:
        tmp = OUT_PATH.with_suffix(".json.tmp")
        tmp.write_bytes(payload)
        os.chmod(tmp, 0o640)
        try:
            os.chown(tmp, -1, TARGET_GID)
        except PermissionError:
            pass
        os.replace(tmp, OUT_PATH)

    print(f"TP_FOYNET_DIRECTORY_SYNC active={len(users)} updated={changed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
