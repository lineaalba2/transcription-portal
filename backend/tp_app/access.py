"""Ärendesäkerhet (VRGA §§ 2.2.3 & 7.12.2): skapare-enbart, etiska väggar (deny > allow) och policy_epoch."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from .db import CursorWrapper

ROLE_RANK = {"viewer": 1, "editor": 2, "owner": 3}


class AccessDeniedError(Exception):
    """Kastas inuti DB-transaktion så att 403-händelsen kan committas i en egen audit-transaktion."""

    def __init__(
        self,
        *,
        detail: str,
        action: str,
        actor_id: str | None = None,
        actor_name: str | None = None,
        case_id: str | None = None,
        recording_id: str | None = None,
        audit_detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.action = action
        self.actor_id = actor_id
        self.actor_name = actor_name
        self.case_id = case_id
        self.recording_id = recording_id
        self.audit_detail = audit_detail or {}


@dataclass(frozen=True)
class AccessDecision:
    case_id: str
    role: str


def check_case_access(
    cur: CursorWrapper,
    *,
    case_id: str,
    user: dict[str, Any],
    min_role: str = "viewer",
    recording_id: str | None = None,
    audit_denial: bool = True,
) -> AccessDecision:
    """Fail-closed åtkomstkontroll:
    1. Avstängd eller extern användare nekas alltid.
    2. Etisk vägg (`case_denies`) slår ALLTID över medlemskap (`deny overrides allow`).
    3. Explicit medlemskap i `case_members` med minst `min_role` krävs (inga implicita admin-läsrättigheter, SEC-D005).
    """
    uid = user["id"]
    if user.get("suspended") or user.get("role") not in ("staff", "admin"):
        if audit_denial:
            raise AccessDeniedError(
                detail="Åtkomst nekad.",
                action="access_denied",
                actor_id=uid,
                actor_name=user.get("display_name"),
                case_id=case_id,
                recording_id=recording_id,
                audit_detail={"reason": "suspended_or_non_staff"},
            )
        raise HTTPException(status_code=403, detail="Åtkomst nekad.")

    deny = cur.fetchone(
        "SELECT reason FROM case_denies WHERE case_id = %s AND user_id = %s",
        (case_id, uid),
    )
    if deny is not None:
        if audit_denial:
            raise AccessDeniedError(
                detail="Åtkomst blockerad av etisk vägg (jävsspärr).",
                action="ethical_wall_denied",
                actor_id=uid,
                actor_name=user.get("display_name"),
                case_id=case_id,
                recording_id=recording_id,
                audit_detail={"reason": "ethical_wall"},
            )
        raise HTTPException(status_code=403, detail="Åtkomst blockerad av etisk vägg (jävsspärr).")

    member = cur.fetchone(
        "SELECT role FROM case_members WHERE case_id = %s AND user_id = %s",
        (case_id, uid),
    )
    if not member:
        if audit_denial:
            raise AccessDeniedError(
                detail="Du saknar behörighet till detta ärende.",
                action="access_denied",
                actor_id=uid,
                actor_name=user.get("display_name"),
                case_id=case_id,
                recording_id=recording_id,
                audit_detail={"reason": "not_member"},
            )
        raise HTTPException(status_code=403, detail="Du saknar behörighet till detta ärende.")

    role = str(member["role"])
    if ROLE_RANK.get(role, 0) < ROLE_RANK.get(min_role, 1):
        if audit_denial:
            raise AccessDeniedError(
                detail=f"Åtgärden kräver rollen {min_role}.",
                action="access_denied",
                actor_id=uid,
                actor_name=user.get("display_name"),
                case_id=case_id,
                recording_id=recording_id,
                audit_detail={"reason": f"requires_{min_role}", "actual": role},
            )
        raise HTTPException(status_code=403, detail=f"Åtgärden kräver rollen {min_role}.")

    return AccessDecision(case_id=case_id, role=role)


def check_recording_access(
    cur: CursorWrapper,
    *,
    recording_id: str,
    user: dict[str, Any],
    min_role: str = "viewer",
) -> tuple[dict[str, Any], AccessDecision]:
    rec = cur.fetchone("SELECT * FROM recordings WHERE id = %s AND archived_at IS NULL", (recording_id,))
    if not rec:
        raise HTTPException(status_code=404, detail="Inspelningen hittades inte.")
    decision = check_case_access(
        cur,
        case_id=rec["case_id"],
        user=user,
        min_role=min_role,
        recording_id=recording_id,
    )
    return rec, decision
