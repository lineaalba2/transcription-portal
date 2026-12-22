"""100 % lokal AI-berikning mot Foyens lokala AI-gateway (noll moln-egress).

Två uppgifter, som ALDRIG ändrar ett enda ord i transkriptets brödtext:
  1. `identify_speakers_with_local_ai`: identifierar talarnamn/roller utifrån presentationer,
     tilltal och filnamnets förhörsperson – enbart när stödet i texten är tydligt (`high`).
  2. `enrich_transcript_with_local_ai`: föreslår enbart uppenbara felhörningar på egennamn
     och facktermer (✓/✕ i portalen) i små fönster; rör aldrig grammatik eller fyllnadsord.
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


def _fmt_mmss(ms: int) -> str:
    sec = max(0, int(ms) // 1000)
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _build_speaker_identification_excerpt(
    speakers: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    *,
    max_chars: int = 9_000,
) -> str:
    spk_name = {str(sp["id"]): str(sp["name"]) for sp in speakers}
    total = len(segments)
    chosen_indices: set[int] = set(range(min(30, total)))
    if total > 30:
        chosen_indices.update(range(max(30, total - 10), total))

    # Se till att även talare som bara pratar mitt i inspelningen får minst 3 repliker med i utdraget
    counts_in_chosen: dict[str, int] = {}
    for idx in chosen_indices:
        sid = str(segments[idx].get("speaker_id") or "")
        if sid:
            counts_in_chosen[sid] = counts_in_chosen.get(sid, 0) + 1

    for idx, seg in enumerate(segments):
        sid = str(seg.get("speaker_id") or "")
        if sid and counts_in_chosen.get(sid, 0) < 3:
            chosen_indices.add(idx)
            counts_in_chosen[sid] = counts_in_chosen.get(sid, 0) + 1

    lines: list[str] = []
    prev_idx = -1
    cur_len = 0
    for idx in sorted(chosen_indices):
        if prev_idx >= 0 and idx > prev_idx + 1:
            lines.append("...")
        prev_idx = idx
        seg = segments[idx]
        sid = str(seg.get("speaker_id") or "")
        label = spk_name.get(sid, "Okänd")
        line = f"[{_fmt_mmss(int(seg.get('start_ms') or 0))}] {label} ({sid or 'okand'}): {str(seg.get('text') or '').strip()}"
        if cur_len + len(line) + 1 > max_chars:
            break
        lines.append(line)
        cur_len += len(line) + 1
    return "\n".join(lines)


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
    """Identifierar talare som har tydligt stöd i ljudutskriften/filnamnet.

    Returnerar lista av validerade `{id, name, role}` (endast `confidence == 'high'`).
    """
    if not (settings.local_ai_base_url and settings.local_ai_token and speakers and segments):
        return []

    valid_by_id = {str(sp["id"]): sp for sp in speakers}
    seg_stats: dict[str, list[float]] = {sid: [0, 0.0] for sid in valid_by_id}
    for seg in segments:
        sid = str(seg.get("speaker_id") or "")
        if sid in seg_stats:
            seg_stats[sid][0] += 1
            seg_stats[sid][1] += max(0.0, (int(seg.get("end_ms") or 0) - int(seg.get("start_ms") or 0)) / 1000.0)

    spk_summary = "\n".join(
        f"- id=\"{sid}\" | nuvarande=\"{sp['name']}\" | antal_repliker={int(seg_stats[sid][0])} | taltid={seg_stats[sid][1]:.0f}s"
        for sid, sp in valid_by_id.items()
    )
    excerpt = _build_speaker_identification_excerpt(speakers, segments)

    meta_parts = [f"Titel: {title}"]
    if person:
        meta_parts.append(f"Förhörsperson (från filnamn): {person}" + (f" ({role})" if role else ""))
    if original_filename:
        meta_parts.append(f"Filnamn: {original_filename}")

    prompt = (
        "Du identifierar talare i en svensk inspelning (t.ex. domstolsförhör eller möte) utifrån utskriften.\n"
        "Svara ENDAST med giltig JSON i exakt detta format (använd inga citattecken inuti textvärden):\n"
        '{"speakers": [{"id": "<exakt speaker-id>", "name": "<namn eller tydlig roll>", "role": "<valfri kort roll eller tom sträng>", "confidence": "high|medium|low"}]}\n\n'
        "STRIKTA REGLER:\n"
        "1. Sätt confidence=\"high\" BARA när det finns tydligt stöd i vad som sägs i utskriften (t.ex. presentation, tilltal, ordförandefraser som Vi sätter igång en inspelning / Lämnar ordet till / Sanningsförsäkran gäller) eller tydlig koppling till förhörspersonen i filnamnet.\n"
        "2. Den som leder förhöret (öppnar inspelningen, påminner om sanningsförsäkran, lämnar ordet, avslutar) ska heta Ordförande (eller sitt riktiga namn med role=Ordförande om namnet sägs tydligt).\n"
        "3. När ordföranden lämnar ordet till ett namngivet ombud (t.ex. Lämnar ordet till advokat Jean-Louis) och nästa talare direkt ställer frågor, namnge den talaren med det namnet (t.ex. Advokat Jean-Louis). Gissa INTE vilken sida ombudet företräder om det inte sägs rakt ut.\n"
        "4. Den som besvarar förhörsfrågorna om sin roll/sitt bolag/sina iakttagelser och motsvarar förhörspersonen i filnamnet ska få förhörspersonens namn (och roll från filnamnet, t.ex. Ställföreträdare eller Vittne).\n"
        "5. Gissa ALDRIG och skriv ALDRIG ordet Okänd i name. Om du känner igen en tydlig roll (t.ex. Ordförande eller Ombud) men inget namn sägs, skriv bara rollen (t.ex. Ombud), annars utelämna talaren så den behåller Talare X.\n"
        "6. Sätt aldrig samma namn på två olika speaker-id:n.\n\n"
        + "\n".join(meta_parts)
        + f"\n\nTalare att bedöma:\n{spk_summary}\n\nUtdrag ur utskriften:\n{excerpt}"
    )

    headers = {"Authorization": f"Bearer {settings.local_ai_token}", "Content-Type": "application/json"}
    endpoint = f"{settings.local_ai_base_url}/chat/completions"

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.post(
                endpoint,
                headers=headers,
                json={
                    "model": settings.local_ai_model,
                    "temperature": 0.0,
                    "max_tokens": 6144,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
        if r.status_code != 200:
            log.warning("Lokal talaridentifiering gav HTTP %s", r.status_code)
            return []
        msg = (r.json().get("choices") or [{}])[0].get("message") or {}
        content = str(msg.get("content") or "")
        if not content.strip():
            log.warning("Lokal talaridentifiering gav tomt content-svar.")
            return []
        parsed = _extract_json(content)
    except Exception as err:
        log.warning("Lokal talaridentifiering misslyckades (behåller Talare 1, 2…): %s", err)
        return []

    results: list[dict[str, str]] = []
    used_ids: set[str] = set()
    used_names: set[str] = set()
    for item in parsed.get("speakers") or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        name = " ".join(str(item.get("name") or "").split()).strip()[:80]
        sp_role = " ".join(str(item.get("role") or "").split()).strip()[:60]
        conf = str(item.get("confidence") or "").strip().lower()
        if conf != "high":
            continue
        if sid not in valid_by_id or sid in used_ids:
            continue
        if not name or _GENERIC_SPEAKER_RE.match(name):
            continue
        if name.lower() in used_names:
            continue
        used_ids.add(sid)
        used_names.add(name.lower())
        results.append({"id": sid, "name": name, "role": sp_role})

    return results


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

    # Dela upp i <8 KB-fönster så reasoning-modellen alltid hinner färdigt inom max_tokens
    windows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_bytes = 0
    for s in segments:
        line = f"[{s['id']}] {s['text']}\n"
        b = len(line.encode("utf-8"))
        if cur and cur_bytes + b > 8_000:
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

    async with httpx.AsyncClient(timeout=60.0) as client:
        for w in windows:
            block = "\n".join(f"[{s['id']}] {s['text']}" for s in w)
            prompt = (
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
                        "max_tokens": 6144,
                        "response_format": {"type": "json_object"},
                        "messages": [{"role": "user", "content": prompt}],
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
