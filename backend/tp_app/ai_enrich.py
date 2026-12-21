"""Valfri, icke-blockerande lokal AI-berikning (sammanfattning + rena felhörningsförslag).

Anropar Foyens Local AI Gateway i små fönster (< 16 KB per anrop) för att hålla sig under
Gigatrons 32 KB- och 512 output-tokens-gräns. Ändrar ALDRIG brödtexten i transkriptet.
Validerar alltid segment_id och att `find` faktiskt förekommer i segmentet innan lagring.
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


async def enrich_transcript_with_local_ai(
    settings: Settings,
    *,
    title: str,
    segments: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Returnerar (summary, validated_suggestions[]). Returnerar ('', []) om Local AI Gateway ej konfigurerats."""
    if not (settings.local_ai_base_url and settings.local_ai_token and segments):
        return "", []

    seg_text_by_id = {str(s["id"]): str(s["text"]) for s in segments}

    # Dela upp i <15 KB-fönster så vi aldrig överstiger Gigatrons 32 KB request-tak
    windows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_bytes = 0
    for s in segments:
        line = f"[{s['id']}] {s['text']}\n"
        b = len(line.encode("utf-8"))
        if cur and cur_bytes + b > 15_000:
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
    part_summaries: list[str] = []

    async with httpx.AsyncClient(timeout=60.0) as client:
        for w in windows:
            block = "\n".join(f"[{s['id']}] {s['text']}" for s in w)
            prompt = (
                "Du granskar ett svenskt domstolsförhör. Svara ENDAST med giltig JSON: "
                '{"summary": "<1-2 sakliga meningar>", "suggestions": [{"segment_id": "...", "find": "...", "replace": "...", "reason": "..."}]}. '
                "REGEL: Föreslå ENDAST uppenbara taligenkänningsfel på egennamn och facktermer (t.ex. felstavade namn/bolag/sammanskrivningar). "
                "Föreslå ALDRIG grammatik-, stil- eller talspråksändringar (rör aldrig ord som ja, nej, ju, väl, liksom). Max 5 förslag.\n\n"
                f"Förhör: {title}\n\n{block}"
            )
            try:
                r = await client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": settings.local_ai_model,
                        "temperature": 0.1,
                        "max_tokens": 480,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                )
                if r.status_code != 200:
                    continue
                content = r.json()["choices"][0]["message"]["content"]
                parsed = _extract_json(content)
                if parsed.get("summary"):
                    part_summaries.append(str(parsed["summary"]).strip())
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
                        # Försök hitta exakt matchande segment i samma fönster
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

        # Syntetisera en helhetssammanfattning om förhöret hade flera fönster
        summary = ""
        if len(part_summaries) == 1:
            summary = part_summaries[0]
        elif len(part_summaries) > 1:
            joined = "\n".join(f"- {p}" for p in part_summaries)[:14_000]
            try:
                r = await client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": settings.local_ai_model,
                        "temperature": 0.1,
                        "max_tokens": 360,
                        "messages": [
                            {
                                "role": "user",
                                "content": (
                                    "Sammanfatta hela förhöret neutralt och sakligt på svenska i 3–5 korta meningar "
                                    "utifrån dessa delsammanfattningar. Svara med ren text (ingen rubrik).\n\n"
                                    f"Förhör: {title}\n{joined}"
                                ),
                            }
                        ],
                    },
                )
                if r.status_code == 200:
                    summary = r.json()["choices"][0]["message"]["content"].strip()
            except Exception as err:
                log.warning("Sammanfattningssyntes misslyckades: %s", err)
            if not summary:
                summary = " ".join(part_summaries[:4]).strip()

    return summary, suggestions[:40]
