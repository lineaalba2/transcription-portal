"""Noll-beroende exportmotor: A4 .docx (OOXML), stycke-.txt, 10 s-lästext (.txt), .srt och Schema v2 .json."""
from __future__ import annotations

import json
import re
import struct
import zlib
from datetime import datetime, timezone
from typing import Any
from xml.sax.saxutils import escape as xml_esc

_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F-\x84\x86-\x9F\uFFFE\uFFFF]")


def _xml_clean(text: str) -> str:
    return xml_esc(_XML_INVALID_RE.sub("", str(text or "")))


def hms(ms: int) -> str:
    sec = max(0, int(ms) // 1000)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def srt_time(ms: int) -> str:
    m_tot = max(0, int(ms))
    frac = m_tot % 1000
    s_tot = (m_tot - frac) // 1000
    s = s_tot % 60
    m = (s_tot // 60) % 60
    h = s_tot // 3600
    return f"{h:02d}:{m:02d}:{s:02d},{frac:03d}"


def group_paragraphs(segments: list[dict[str, Any]], speakers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    spk_map = {s["id"]: s for s in speakers}
    out: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for i, seg in enumerate(segments):
        sid = seg.get("speaker_id")
        prev_sid = segments[i - 1].get("speaker_id") if i > 0 else None
        is_new = i == 0 or bool(seg.get("new_paragraph")) or sid != prev_sid or sid is None
        if is_new or cur is None:
            sp = spk_map.get(sid) if sid else None
            cur = {
                "speaker_id": sid,
                "speaker_name": sp["name"] if sp else "",
                "speaker_role": sp.get("role", "") if sp else "",
                "start_ms": int(seg["start_ms"]),
                "end_ms": int(seg["end_ms"]),
                "split_interpolated": bool(seg.get("split_interpolated")),
                "texts": [seg["text"]],
            }
            out.append(cur)
        else:
            cur["texts"].append(seg["text"])
            cur["end_ms"] = max(cur["end_ms"], int(seg["end_ms"]))
    return out


def _speaker_heading_label(name: str, role: str) -> str:
    if not name:
        return ""
    return f"{name} ({role})" if (role and role.strip().lower() != name.strip().lower()) else name


def review_label(rs: dict[str, Any]) -> str:
    st = rs.get("state", "unreviewed")
    if st == "reviewed":
        bits = [x for x in (f"av {rs['reviewer']}" if rs.get("reviewer") else "", rs.get("reviewed_at") or "") if x]
        return "Korrekturläst" + (f" ({', '.join(bits)})" if bits else "")
    if st == "in_progress":
        return f"Under granskning (t.o.m. {hms(rs['reviewed_until_ms'])})" if rs.get("reviewed_until_ms") is not None else "Under granskning"
    return "Ogranskad maskintranskribering"


def build_paragraph_txt(snapshot: dict[str, Any], case_info: dict[str, Any]) -> str:
    rec = snapshot["recording"]
    lines = [rec["title"]]
    sub = " · ".join(x for x in (case_info.get("court"), case_info.get("case_number")) if x)
    if sub:
        lines.append(sub)
    if rec.get("person"):
        p_lbl = rec["person"] + (f" ({rec['role']})" if rec.get("role") else "")
        lines.append(f"Förhörsperson: {p_lbl}")
    lines.append(f"Granskningsstatus: {review_label(rec['review_status'])} · Revision: v{rec['rev']}")
    lines.append(f"Originalfil: {rec['original_filename']} (SHA-256: {rec['source_sha256']})")
    lines.append("Arbetsutskrift – originalljudet är primärt bevismedel. Kontrollera ordalydelsen mot ljudet före citat.")
    lines.append("")
    for p in group_paragraphs(snapshot["segments"], snapshot["speakers"]):
        tid = ("~" if p["split_interpolated"] else "") + hms(p["start_ms"])
        spk_lbl = _speaker_heading_label(p["speaker_name"], p["speaker_role"])
        body = " ".join(p["texts"])
        if spk_lbl:
            lines.append(f"{spk_lbl}  [{tid}]")
            lines.append(body)
        else:
            lines.append(f"[{tid}] {body}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def build_10s_txt(snapshot: dict[str, Any], case_info: dict[str, Any]) -> str:
    """10-sekunders lästext med löpande [HH:MM:SS]-markörer (som i skillens markorer.py)."""
    rec = snapshot["recording"]
    spk_map = {s["id"]: _speaker_heading_label(s["name"], s.get("role", "")) for s in snapshot["speakers"]}
    lines = [f"{rec['title']} (10 s-lästext)"]
    sub = " · ".join(x for x in (case_info.get("court"), case_info.get("case_number")) if x)
    if sub:
        lines.append(sub)
    lines.append(f"Granskningsstatus: {review_label(rec['review_status'])} · Revision: v{rec['rev']}")
    lines.append(f"Originalfil: {rec['original_filename']} (SHA-256: {rec['source_sha256']})")
    lines.append("Arbetsutskrift – originalljudet är primärt bevismedel. Kontrollera ordalydelsen mot ljudet före citat.")
    lines.append("")

    last_bucket = -1
    last_spk: str | None = None
    buf: list[str] = []
    for seg in snapshot["segments"]:
        s_ms = int(seg["start_ms"])
        bucket = s_ms // 10_000
        sid = seg.get("speaker_id")
        if bucket != last_bucket:
            if buf:
                lines.append(" ".join(buf))
                buf = []
            buf.append(f"[{hms(bucket * 10_000)}]")
            last_bucket = bucket
        if sid and sid in spk_map and sid != last_spk:
            buf.append(f"{spk_map[sid]}:")
        last_spk = sid
        buf.append(str(seg["text"]).strip())
    if buf:
        lines.append(" ".join(buf))
    return "\n".join(lines).rstrip() + "\n"


def build_srt(snapshot: dict[str, Any]) -> str:
    spk_map = {s["id"]: s["name"] for s in snapshot["speakers"]}
    lines: list[str] = []
    prev_sid = None
    for idx, seg in enumerate(snapshot["segments"], 1):
        sid = seg.get("speaker_id")
        prefix = f"{spk_map[sid]}: " if sid and sid in spk_map and sid != prev_sid else ""
        prev_sid = sid
        lines.append(str(idx))
        lines.append(f"{srt_time(seg['start_ms'])} --> {srt_time(seg['end_ms'])}")
        lines.append(prefix + seg["text"])
        lines.append("")
    return "\n".join(lines)


def build_schema_v2_json(snapshot: dict[str, Any], case_info: dict[str, Any]) -> str:
    rec = snapshot["recording"]
    clean_speakers = [
        {
            "id": sp["id"],
            "name": sp["name"],
            "role": sp.get("role", ""),
            "color_idx": sp.get("color_idx", 0),
            "source": sp.get("source", "diarization"),
        }
        for sp in snapshot["speakers"]
    ]
    clean_segments = [
        {
            "id": seg["id"],
            "start_ms": int(seg["start_ms"]),
            "end_ms": int(seg["end_ms"]),
            "locator": ("~" if seg.get("split_interpolated") else "") + hms(int(seg["start_ms"])),
            "text": seg["text"],
            "original_text": seg["raw_text"],
            "speaker_id": seg.get("speaker_id"),
            "new_paragraph": bool(seg.get("new_paragraph")),
            "edited": bool(seg.get("edited")),
            "split_interpolated": bool(seg.get("split_interpolated")),
            "merged": bool(seg.get("merged")),
        }
        for seg in snapshot["segments"]
    ]
    doc = {
        "schema_version": 2,
        "case": {
            "id": case_info["id"],
            "title": case_info["title"],
            "case_number": case_info["case_number"],
            "court": case_info["court"],
        },
        "recording_id": rec["id"],
        "slug": rec["slug"],
        "rev": rec["rev"],
        "titel": rec["title"],
        "person": rec.get("person", ""),
        "roll": rec.get("role", ""),
        "filnamn": rec["original_filename"],
        "source_sha256": rec["source_sha256"],
        "duration_ms": rec["duration_ms"],
        "model": rec["model"],
        "engine": rec["engine"],
        "summary": rec["summary"],
        "review_status": rec["review_status"],
        "qc": rec.get("qc") or {},
        "edit_meta": {
            "rev": rec["rev"],
            "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "speakers": clean_speakers,
        "suggestions": snapshot["suggestions"],
        "segments": clean_segments,
    }
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def _build_store_zip(entries: list[tuple[str, bytes]]) -> bytes:
    local_parts: list[bytes] = []
    cd_parts: list[bytes] = []
    offset = 0
    for name, data in entries:
        nb = name.encode("utf-8")
        crc = zlib.crc32(data) & 0xFFFFFFFF
        size = len(data)
        lh = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0x0800, 0, 0, 0, crc, size, size, len(nb), 0)
        local_parts.append(lh + nb + data)
        ch = struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0x0800, 0, 0, 0, crc, size, size, len(nb), 0, 0, 0, 0, 0, offset)
        cd_parts.append(ch + nb)
        offset += len(lh) + len(nb) + size
    cd = b"".join(cd_parts)
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(cd), offset, 0)
    return b"".join(local_parts) + cd + eocd


def _w_p(runs_xml: str, *, space_before: int = 0, space_after: int = 120, keep_next: bool = False) -> str:
    ppr = []
    if keep_next:
        ppr.append("<w:keepNext/>")
    ppr.append(f'<w:spacing w:before="{space_before}" w:after="{space_after}"/>')
    return f"<w:p><w:pPr>{''.join(ppr)}</w:pPr>{runs_xml}</w:p>"


def _w_r(text: str, *, bold: bool = False, italic: bool = False, size_hp: int = 21, color: str = "1C1E21") -> str:
    rpr = [
        '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/>',
        f'<w:sz w:val="{size_hp}"/>',
        f'<w:szCs w:val="{size_hp}"/>',
        f'<w:color w:val="{color}"/>',
    ]
    if bold:
        rpr.append("<w:b/>")
    if italic:
        rpr.append("<w:i/>")
    return f'<w:r><w:rPr>{"".join(rpr)}</w:rPr><w:t xml:space="preserve">{_xml_clean(text)}</w:t></w:r>'


def build_docx_bytes(snapshot: dict[str, Any], case_info: dict[str, Any]) -> bytes:
    rec = snapshot["recording"]
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    body: list[str] = [
        _w_p(_w_r(rec["title"], bold=True, size_hp=30, color="173F35"), space_after=80, keep_next=True),
    ]
    sub = " · ".join(x for x in (case_info.get("court"), case_info.get("case_number")) if x)
    if sub:
        body.append(_w_p(_w_r(sub, size_hp=20, color="5B6472"), space_after=50))
    if rec.get("person"):
        p_lbl = rec["person"] + (f" ({rec['role']})" if rec.get("role") else "")
        body.append(_w_p(_w_r(f"Förhörsperson: {p_lbl} · Datum: {today_str}", size_hp=18, color="5B6472"), space_after=40))
    else:
        body.append(_w_p(_w_r(f"Datum: {today_str}", size_hp=18, color="5B6472"), space_after=40))
    body.append(_w_p(_w_r(f"Granskningsstatus: {review_label(rec['review_status'])} · Revision: v{rec['rev']}", size_hp=18, color="5B6472"), space_after=40))
    body.append(_w_p(_w_r(f"Originalfil: {rec['original_filename']}", size_hp=17, color="5B6472"), space_after=25))
    body.append(_w_p(_w_r(f"Original SHA-256: {rec['source_sha256']}", size_hp=16, color="5B6472"), space_after=80))
    body.append(_w_p(_w_r("Arbetsutskrift – originalljudet är primärt bevismedel. Kontrollera ordalydelsen mot ljudet före citat.", italic=True, size_hp=18, color="7A2E1D"), space_after=200))

    for p in group_paragraphs(snapshot["segments"], snapshot["speakers"]):
        tid = ("~" if p["split_interpolated"] else "") + hms(p["start_ms"])
        spk_lbl = _speaker_heading_label(p["speaker_name"], p["speaker_role"])
        body_text = " ".join(p["texts"])
        if spk_lbl:
            head = _w_r(spk_lbl, bold=True, size_hp=21, color="173F35") + _w_r(f"  [{tid}]", size_hp=18, color="5B6472")
            body.append(_w_p(head, space_before=140, space_after=40, keep_next=True))
            body.append(_w_p(_w_r(body_text, size_hp=21), space_after=120))
        else:
            inline = _w_r(f"[{tid}] ", size_hp=18, color="5B6472") + _w_r(body_text, size_hp=21)
            body.append(_w_p(inline, space_before=80, space_after=120))

    # A4-sidformat (210 × 297 mm) + 1 tums marginaler
    sect_pr = (
        "<w:sectPr>"
        '<w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="708" w:footer="708" w:gutter="0"/>'
        "</w:sectPr>"
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body)}{sect_pr}</w:body></w:document>"
    ).encode("utf-8")

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    ).encode("utf-8")

    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    ).encode("utf-8")

    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
    ).encode("utf-8")

    return _build_store_zip([
        ("[Content_Types].xml", content_types),
        ("_rels/.rels", rels),
        ("word/_rels/document.xml.rels", doc_rels),
        ("word/document.xml", doc_xml),
    ])
