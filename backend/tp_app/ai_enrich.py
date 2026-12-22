"""100 % lokal talaridentifiering och korrekturförslag (noll moln-egress).

Två samverkande lager som ALDRIG ändrar ett enda ord i transkriptets brödtext:
  1. Deterministisk svensk förhörsanalys (`identify_speakers_heuristically`): 0 ms,
     identifierar säkra ordförandefraser, namngivna ombud som får ordet och förhörsperson
     från filnamn + tilltal/taltid (kan aldrig tajma ut).
  2. Lokal LLM via Foyens AI-gateway (`identify_speakers_with_local_ai`): använder korta
     T1/T2-ID:n och `/no_think` för att komplettera med fler namngivna talare och roller.
  3. `enrich_transcript_with_local_ai`: föreslår enbart uppenbara felhörningar på egennamn
     och facktermer (✓/✕ i portalen); rör aldrig grammatik eller fyllnadsord.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from .config import Settings

log = logging.getLogger(__name__)
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)
_GENERIC_SPEAKER_RE = re.compile(
    r"^(?:talare\s*\d+|speaker\s*\d+|okänd.*|unknown.*|röst\s*\d+)$",
    re.IGNORECASE,
)

_CHAIR_PHRASE_RE = re.compile(
    r"\b(?:vi sätter igång en inspelning|sätter igång inspelningen|sanningsförsäkran|lämnar ordet till|"
    r"då avslutar vi|då antecknar vi|jag är rådman|som är ordförande|jag heter .{2,40} och är rådman)\b",
    re.IGNORECASE,
)
_CHAIR_NAME_RE = re.compile(
    r"\b(?:rådman|ordförande)\s+([A-ZÅÄÖ][a-zåäöé-]+(?:\s+[A-ZÅÄÖ][a-zåäöé-]+)?)\b"
)
_HANDOFF_RE = re.compile(
    r"\blämnar\s+ordet\s+till\s+(?:(advokat|jurist|biträdande jurist)\s+)?([A-ZÅÄÖ][a-zåäöé-]+(?:[\s-][A-ZÅÄÖ][a-zåäöé-]+){0,2})",
    re.IGNORECASE,
)


def _extract_json(raw: str) -> dict[str, Any]:
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        m = _JSON_OBJ_RE.search(s)
        if not m:
            raise
        return json.loads(m.group(0))


def _speaker_order_and_stats(
    speakers: list[dict[str, Any]],
    segments: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]]]:
    first_seen: dict[str, int] = {}
    stats: dict[str, dict[str, float]] = {str(sp["id"]): {"count": 0.0, "dur_s": 0.0, "q_count": 0.0} for sp in speakers}
    for idx, seg in enumerate(segments):
        sid = str(seg.get("speaker_id") or "")
        if sid not in stats:
            continue
        if sid not in first_seen:
            first_seen[sid] = idx
        stats[sid]["count"] += 1.0
        stats[sid]["dur_s"] += max(0.0, (int(seg.get("end_ms") or 0) - int(seg.get("start_ms") or 0)) / 1000.0)
        if "?" in str(seg.get("text") or ""):
            stats[sid]["q_count"] += 1.0
    ordered = sorted(speakers, key=lambda sp: (first_seen.get(str(sp["id"]), 10**9), str(sp["name"])))
    return ordered, stats


def identify_speakers_heuristically(
    *,
    person: str,
    role: str,
    speakers: list[dict[str, Any]],
    segments: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Deterministisk, 0-ms identifiering för tydliga svenska förhörsmönster (gissar aldrig)."""
    if not speakers or not segments:
        return []

    ordered, stats = _speaker_order_and_stats(speakers, segments)
    valid_ids = {str(sp["id"]) for sp in ordered}
    total_dur = sum(v["dur_s"] for v in stats.values()) or 1.0
    assigned: dict[str, dict[str, str]] = {}
    used_names: set[str] = set()

    def _assign(sid: str, name: str, sp_role: str = "") -> None:
        clean_name = " ".join(name.split()).strip(" .,:;")[:80]
        if not sid or sid not in valid_ids or sid in assigned:
            return
        if not clean_name or _GENERIC_SPEAKER_RE.match(clean_name):
            return
        if clean_name.lower() in used_names:
            return
        assigned[sid] = {"id": sid, "name": clean_name, "role": sp_role.strip()[:60]}
        used_names.add(clean_name.lower())

    # 1. Ordförande + eventuellt namngivet ombud som får ordet i inledningen/avslutningen
    scan_segs = list(enumerate(segments[:25]))
    if len(segments) > 25:
        base_tail = max(25, len(segments) - 10)
        scan_segs.extend((base_tail + i, s) for i, s in enumerate(segments[base_tail:]))

    chair_sid: str | None = None
    for idx, seg in scan_segs:
        sid = str(seg.get("speaker_id") or "")
        txt = str(seg.get("text") or "")
        if sid and sid in valid_ids and _CHAIR_PHRASE_RE.search(txt):
            if chair_sid is None:
                chair_sid = sid
                nm = _CHAIR_NAME_RE.search(txt)
                if nm:
                    _assign(sid, nm.group(1), "Ordförande")
                else:
                    _assign(sid, "Ordförande", "Ordförande")
            hm = _HANDOFF_RE.search(txt)
            if hm:
                title_word = (hm.group(1) or "").strip()
                target_name = hm.group(2).strip(" .,:;")
                if target_name and target_name.lower() not in ("käranden", "svaranden", "ombudet", "åklagaren"):
                    full_name = f"{title_word.capitalize()} {target_name}".strip() if title_word else target_name
                    # Hitta nästa andra talare som tar vid inom 4 segment
                    for nxt in segments[idx + 1 : idx + 6]:
                        nsid = str(nxt.get("speaker_id") or "")
                        if nsid and nsid in valid_ids and nsid != sid and nsid not in assigned:
                            _assign(nsid, full_name, "Ombud")
                            break

    # 2. Förhörsperson från filnamnet (t.ex. "Daniel Carman", "Ställföreträdare")
    clean_person = " ".join((person or "").split()).strip()
    person_parts = [p for p in clean_person.split() if len(p) >= 2]
    has_real_person = len(person_parts) >= 2 and bool(role or len(ordered) >= 2)
    if has_real_person:
        first_name = person_parts[0]
        fn_re = re.compile(rf"\b{re.escape(first_name)}\b", re.IGNORECASE)
        interviewer_sid: str | None = None
        witness_candidates: list[str] = []

        for idx, seg in enumerate(segments[:25]):
            sid = str(seg.get("speaker_id") or "")
            txt = str(seg.get("text") or "")
            if not sid or sid not in valid_ids:
                continue
            if fn_re.search(txt) and (
                "?" in txt
                or re.search(r"\b(?:förhör|partsförhör|berätta|inleda|fråga|hört|varsågod)\b", txt, re.IGNORECASE)
            ):
                if sid != chair_sid:
                    interviewer_sid = sid
                for nxt in segments[idx + 1 : idx + 6]:
                    nsid = str(nxt.get("speaker_id") or "")
                    if nsid and nsid in valid_ids and nsid != sid and nsid != chair_sid:
                        witness_candidates.append(nsid)
                        break

        # Välj den kandidat (eller mest talande o-tilldelade talare) som bäst motsvarar förhörspersonen
        chosen_witness: str | None = None
        unassigned_by_dur = sorted(
            (sid for sid in valid_ids if sid not in assigned and sid != interviewer_sid),
            key=lambda s: -stats[s]["dur_s"],
        )
        if unassigned_by_dur:
            top_sid = unassigned_by_dur[0]
            top_share = stats[top_sid]["dur_s"] / total_dur
            if top_sid in witness_candidates or top_share >= 0.30:
                chosen_witness = top_sid
            elif witness_candidates:
                cand = max(
                    (c for c in witness_candidates if c not in assigned),
                    key=lambda s: stats[s]["dur_s"],
                    default=None,
                )
                if cand:
                    chosen_witness = cand

        if chosen_witness:
            _assign(chosen_witness, clean_person, role or "")

        # Om en annan talare tydligt leder förhöret (ställer frågor och tilltalar förhörspersonen) men saknar namn -> Ombud
        if interviewer_sid and interviewer_sid not in assigned and interviewer_sid != chosen_witness:
            if stats[interviewer_sid]["dur_s"] >= 15.0 and stats[interviewer_sid]["q_count"] >= 2:
                _assign(interviewer_sid, "Ombud", "Ombud")

    return [assigned[str(sp["id"])] for sp in ordered if str(sp["id"]) in assigned]


async def identify_speakers_with_local_ai(
    settings: Settings,
    *,
    title: str,
    person: str,
    role: str,
    original_filename: str,
    speakers: list[dict[str, Any]],
    segments: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Kombinerar snabb deterministisk förhörsanalys med Foyens 100 % lokala LLM (korta T1/T2-ID:n + /no_think).

    Returnerar lista av validerade `{id, name, role}`. Ändrar aldrig transkripttexten.
    """
    if not speakers or not segments:
        return []

    ordered, stats = _speaker_order_and_stats(speakers, segments)
    base_list = identify_speakers_heuristically(person=person, role=role, speakers=ordered, segments=segments)
    merged: dict[str, dict[str, str]] = {item["id"]: dict(item) for item in base_list}

    if not (settings.local_ai_base_url and settings.local_ai_token):
        return [merged[str(sp["id"])] for sp in ordered if str(sp["id"]) in merged]

    # Använd korta ID:n (T1, T2, ...) så lokal LLM inte slösar tokens på 36-teckens UUID:n
    short_to_real = {f"T{i + 1}": str(sp["id"]) for i, sp in enumerate(ordered)}
    real_to_short = {v: k for k, v in short_to_real.items()}

    stat_line = ", ".join(f"{sk}={round(stats[sid]['dur_s'])}s" for sk, sid in short_to_real.items())

    chosen_idx: set[int] = set(range(min(20, len(segments))))
    if len(segments) > 20:
        chosen_idx.update(range(max(20, len(segments) - 6), len(segments)))
    seen_short: dict[str, int] = {}
    for idx in chosen_idx:
        sk = real_to_short.get(str(segments[idx].get("speaker_id") or ""))
        if sk:
            seen_short[sk] = seen_short.get(sk, 0) + 1
    for idx, seg in enumerate(segments):
        sk = real_to_short.get(str(seg.get("speaker_id") or ""))
        if sk and seen_short.get(sk, 0) < 2:
            chosen_idx.add(idx)
            seen_short[sk] = seen_short.get(sk, 0) + 1

    lines: list[str] = []
    cur_len = 0
    for idx in sorted(chosen_idx):
        seg = segments[idx]
        sk = real_to_short.get(str(seg.get("speaker_id") or ""), "?")
        line = f"{sk}: {str(seg.get('text') or '').strip()[:220]}"
        if cur_len + len(line) + 1 > 3_400:
            break
        lines.append(line)
        cur_len += len(line) + 1
    excerpt = "\n".join(lines)

    meta = f"Titel: {title}"
    if person:
        meta += f" | Förhörsperson (filnamn): {person}" + (f" ({role})" if role else "")

    prompt = (
        "/no_think\n"
        f"{meta}\n"
        f"Taltid: {stat_line}\n\n"
        "Identifiera enbart talare med tydligt stöd i texten/filnamnet (confidence=high). "
        "Skriv ALDRIG ordet Okänd. Om en talare tydligt är Ordförande eller Ombud utan nämnt namn, använd rollen. "
        "Utelämna osäkra talare. Samma namn får aldrig sättas på två olika ID:n.\n"
        'Svara enbart med JSON: {"speakers": [{"id": "T1", "name": "...", "role": "...", "confidence": "high"}]}\n\n'
        + excerpt
    )

    headers = {"Authorization": f"Bearer {settings.local_ai_token}", "Content-Type": "application/json"}
    endpoint = f"{settings.local_ai_base_url}/chat/completions"

    try:
        async with httpx.AsyncClient(timeout=35.0) as client:
            r = await client.post(
                endpoint,
                headers=headers,
                json={
                    "model": settings.local_ai_model,
                    "temperature": 0.0,
                    "max_tokens": 3072,
                    "messages": [
                        {"role": "system", "content": "/no_think\nSvara mycket kortfattat och enbart med giltig JSON."},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
        if r.status_code == 200:
            msg = (r.json().get("choices") or [{}])[0].get("message") or {}
            content = str(msg.get("content") or "")
            if content.strip():
                parsed = _extract_json(content)
                generic_roles = {"ombud", "ordförande", "förhörsledare"}
                used_names = {v["name"].lower() for v in merged.values()}
                for item in parsed.get("speakers") or []:
                    if not isinstance(item, dict):
                        continue
                    raw_id = str(item.get("id") or "").strip()
                    real_sid = short_to_real.get(raw_id) or (raw_id if raw_id in real_to_short else None)
                    name = " ".join(str(item.get("name") or "").split()).strip(" .,:;")[:80]
                    sp_role = " ".join(str(item.get("role") or "").split()).strip()[:60]
                    conf = str(item.get("confidence") or "").strip().lower()
                    if conf != "high" or not real_sid or not name or _GENERIC_SPEAKER_RE.match(name):
                        continue
                    existing = merged.get(real_sid)
                    if existing:
                        # Tillåt lokal LLM att förfina generell roll (t.ex. "Ombud") till ett riktigt namn
                        if existing["name"].lower() in generic_roles and name.lower() not in generic_roles and name.lower() not in used_names:
                            used_names.discard(existing["name"].lower())
                            merged[real_sid] = {"id": real_sid, "name": name, "role": sp_role or existing["role"]}
                            used_names.add(name.lower())
                        continue
                    if name.lower() in used_names:
                        continue
                    merged[real_sid] = {"id": real_sid, "name": name, "role": sp_role}
                    used_names.add(name.lower())
        else:
            log.warning("Lokal talaridentifiering (LLM) gav HTTP %s – använder deterministisk matchning.", r.status_code)
    except Exception as err:
        log.warning("Lokal talaridentifiering (LLM) hoppades över (använder deterministisk matchning): %s", err)

    return [merged[str(sp["id"])] for sp in ordered if str(sp["id"]) in merged]


async def enrich_transcript_with_local_ai(
    settings: Settings,
    *,
    title: str,
    segments: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Returnerar ('', validated_suggestions[]). Returnerar ('', []) om Local AI Gateway ej konfigurerats."""
    if not (settings.local_ai_base_url and settings.local_ai_token and segments):
        return "", []

    seg_text_by_id = {str(s["id"]): str(s["text"]) for s in segments}

    # Begränsa till max 6 fönster (<6 KB st) med /no_think så vi aldrig mättar den delade AI-gatewayen
    windows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_bytes = 0
    for s in segments:
        line = f"[{s['id']}] {s['text']}\n"
        b = len(line.encode("utf-8"))
        if cur and cur_bytes + b > 6_000:
            windows.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(s)
        cur_bytes += b
    if cur:
        windows.append(cur)

    headers = {"Authorization": f"Bearer {settings.local_ai_token}", "Content-Type": "application/json"}
    endpoint = f"{settings.local_ai_base_url}/chat/completions"

    suggestions: list[dict[str, Any]] = []
    seen_sugs: set[tuple[str | None, str, str]] = set()

    async with httpx.AsyncClient(timeout=45.0) as client:
        for w in windows[:6]:
            block = "\n".join(f"[{s['id']}] {s['text']}" for s in w)
            prompt = (
                "/no_think\n"
                "Du granskar ett svenskt förhör/möte. Svara ENDAST med giltig JSON: "
                '{"suggestions": [{"segment_id": "...", "find": "...", "replace": "...", "reason": "..."}]}. '
                "REGEL: Föreslå ENDAST uppenbara taligenkänningsfel på egennamn, bolagsnamn och facktermer "
                "(t.ex. felstavade namn eller sammanskrivningar). "
                "Föreslå ALDRIG grammatik-, stil- eller talspråksändringar och rör ALDRIG fyllnadsord som ja, nej, jo, ju, väl, alltså, liksom, va. Max 5 förslag.\n\n"
                f"Inspelning: {title}\n\n{block}"
            )
            try:
                r = await client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": settings.local_ai_model,
                        "temperature": 0.1,
                        "max_tokens": 3072,
                        "messages": [
                            {"role": "system", "content": "/no_think\nSvara mycket kortfattat och enbart med giltig JSON."},
                            {"role": "user", "content": prompt},
                        ],
                    },
                )
                if r.status_code != 200:
                    continue
                msg = (r.json().get("choices") or [{}])[0].get("message") or {}
                content = str(msg.get("content") or "")
                if not content.strip():
                    continue
                parsed = _extract_json(content)
                for sg in parsed.get("suggestions") or []:
                    f_txt = str(sg.get("find") or "").strip()
                    r_txt = str(sg.get("replace") or "").strip()
                    if not (f_txt and r_txt and f_txt != r_txt):
                        continue
                    cand_sid = str(sg.get("segment_id") or "").strip()
                    valid_sid: str | None = None
                    if cand_sid in seg_text_by_id and f_txt in seg_text_by_id[cand_sid]:
                        valid_sid = cand_sid
                    else:
                        match = next((s["id"] for s in w if f_txt in str(s["text"])), None)
                        if match:
                            valid_sid = str(match)
                        else:
                            continue  # Hallucinerat förslag som inte finns i texten -> kassera
                    key = (valid_sid, f_txt, r_txt)
                    if key in seen_sugs:
                        continue
                    seen_sugs.add(key)
                    suggestions.append({
                        "segment_id": valid_sid,
                        "find": f_txt,
                        "replace": r_txt,
                        "reason": str(sg.get("reason") or "Trolig felhörning").strip()[:200],
                    })
            except Exception as err:
                log.warning("Local AI-fönster hoppades över: %s", err)

    return "", suggestions[:40]
