"""Återupptagningsbar chunk-uppladdning (8–16 MB/del) + SHA-256 + svensk domstolsfilnamnstolk."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .config import Settings
from .db import CursorWrapper, new_uuid7, utcnow_iso

ALLOWED_EXTS = {
    ".m4a", ".mp3", ".wav", ".webm", ".ogg", ".opus", ".flac", ".aac", ".wma",
    ".mp4", ".mov", ".mkv", ".avi", ".m4v", ".ts", ".wmv", ".mxf",
}

DOMSTOL_RE = re.compile(
    r"^(?P<domstol>[A-Za-zÅÄÖåäö0-9]+)_(?P<mal>[A-Za-zÅÄÖåäö0-9-]+)_(?:(?P<ord>\d+)\.)?(?P<person>[^_]+)_(?P<roll>[^_]+)_(?P<del>[^_]+?)(?:_(?P<id>\d+))?$"
)


def slugify(text: str) -> str:
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:64] or "inspelning"


def parse_court_filename(filename: str) -> dict[str, Any]:
    stem = unicodedata.normalize("NFC", Path(filename).stem)
    m = DOMSTOL_RE.match(stem)
    if m:
        person = m.group("person").replace("-", " ").strip()
        roll = m.group("roll").replace("-", " ").strip()
        del_str = m.group("del").replace("-", " ").strip()
        ext_id = (m.group("id") or "").strip()
        ord_raw = m.group("ord")
        sort_order = int(ord_raw) * 100 if ord_raw else 50000
        if "fortsatt" in del_str.lower():
            sort_order += 50
        else:
            dm = re.search(r"(\d+)", del_str)
            if dm:
                sort_order += min(49, int(dm.group(1)))
        title = f"{person} – {roll}" + (f" ({del_str})" if del_str else "")
        return {
            "title": title,
            "person": person,
            "role": roll,
            "part": del_str,
            "ext_id": ext_id,
            "sort_order": sort_order,
            "court_code": m.group("domstol"),
            "case_code": m.group("mal"),
        }
    clean = re.sub(r"_+", " ", stem).strip() or "Inspelning"
    return {
        "title": clean,
        "person": clean,
        "role": "",
        "part": "",
        "ext_id": "",
        "sort_order": 90000,
        "court_code": "",
        "case_code": "",
    }


UNSAFE_FFPROBE_DEMUXERS = frozenset({"hls", "applehttp", "concat", "sdp", "rtsp", "rtp", "dash"})


def probe_audio_media(media_path: Path) -> tuple[bool, int]:
    """Verifiera att filen innehåller ett giltigt ljudspår och returnera (ok, duration_ms)."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return True, 0
    try:
        res = subprocess.run(
            [
                ffprobe, "-protocol_whitelist", "file,pipe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_type:format=duration,format_name",
                "-of", "json", str(media_path.resolve()),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        info = json.loads(res.stdout or "{}")
        fmt_names = {
            part.strip().lower()
            for part in str((info.get("format") or {}).get("format_name") or "").split(",")
            if part.strip()
        }
        if fmt_names & UNSAFE_FFPROBE_DEMUXERS:
            return False, 0
        streams = info.get("streams") or []
        if not streams:
            return False, 0
        dur_raw = (info.get("format") or {}).get("duration")
        dur_ms = max(0, int(round(float(dur_raw) * 1000))) if dur_raw else 0
        return True, dur_ms
    except Exception:
        return False, 0


def init_chunked_upload(
    cur: CursorWrapper,
    settings: Settings,
    *,
    case_id: str,
    user: dict[str, Any],
    filename: str,
    total_size: int,
    chunk_size: int = 8 * 1024 * 1024,
) -> dict[str, Any]:
    safe_name = unicodedata.normalize("NFC", Path(filename).name)
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise HTTPException(status_code=400, detail=f"Filformatet '{ext}' stöds inte.")
    if total_size <= 0 or total_size > settings.max_upload_bytes:
        raise HTTPException(status_code=400, detail="Ogiltig filstorlek (max 4 GB).")

    usage = shutil.disk_usage(settings.storage_dir)
    if usage.free < total_size * 2 + 256 * 1024 * 1024:
        raise HTTPException(status_code=507, detail="Otillräckligt diskutrymme på servern.")

    upload_id = new_uuid7()
    recording_id = new_uuid7()
    meta = parse_court_filename(safe_name)
    slug = slugify(f"{meta['person']} {meta['part']} {recording_id[-6:]}")
    temp_dir = settings.storage_dir / "tmp_uploads" / upload_id
    temp_dir.mkdir(parents=True, exist_ok=True)

    cur.execute(
        """
        INSERT INTO recordings
            (id, case_id, slug, title, person, role, recording_part, recording_ext_id, sort_order,
             original_filename, status, progress_pct, progress_label, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'uploading', 0, 'Laddar upp ljudfil…', %s)
        """,
        (
            recording_id,
            case_id,
            slug,
            meta["title"],
            meta["person"],
            meta["role"],
            meta["part"],
            meta["ext_id"],
            int(meta["sort_order"]),
            safe_name,
            user["id"],
        ),
    )
    cur.execute(
        """
        INSERT INTO uploads (id, case_id, recording_id, filename, total_size, chunk_size, received_chunks, temp_dir, status, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, '[]', %s, 'active', %s)
        """,
        (upload_id, case_id, recording_id, safe_name, total_size, chunk_size, str(temp_dir), user["id"]),
    )
    return {
        "upload_id": upload_id,
        "recording_id": recording_id,
        "chunk_size": chunk_size,
        "total_chunks": max(1, (total_size + chunk_size - 1) // chunk_size),
    }


def get_upload_status(cur: CursorWrapper, *, upload_id: str) -> dict[str, Any]:
    up = cur.fetchone("SELECT * FROM uploads WHERE id = %s", (upload_id,))
    if not up:
        raise HTTPException(status_code=404, detail="Uppladdningen hittades inte.")
    total_chunks = max(1, (int(up["total_size"]) + int(up["chunk_size"]) - 1) // int(up["chunk_size"]))
    return {
        "upload_id": up["id"],
        "recording_id": up["recording_id"],
        "filename": up["filename"],
        "status": up["status"],
        "chunk_size": int(up["chunk_size"]),
        "total_chunks": total_chunks,
        "received_chunks": json.loads(up["received_chunks"]),
    }


def write_upload_chunk(
    cur: CursorWrapper,
    *,
    upload_id: str,
    chunk_index: int,
    data: bytes,
) -> dict[str, Any]:
    up = cur.fetchone("SELECT * FROM uploads WHERE id = %s", (upload_id,))
    if not up or up["status"] != "active":
        raise HTTPException(status_code=404, detail="Uppladdningen hittades inte eller är redan avslutad.")
    total_chunks = max(1, (int(up["total_size"]) + int(up["chunk_size"]) - 1) // int(up["chunk_size"]))
    if chunk_index < 0 or chunk_index >= total_chunks:
        raise HTTPException(status_code=400, detail="Ogiltigt chunk-index.")
    if len(data) > int(up["chunk_size"]) + 1024:
        raise HTTPException(status_code=413, detail="Chunk överskrider maxstorlek.")

    part_file = Path(up["temp_dir"]) / f"chunk_{chunk_index:06d}.part"
    tmp_file = part_file.with_suffix(".tmp")
    tmp_file.write_bytes(data)
    os.replace(tmp_file, part_file)

    received = sorted(set(json.loads(up["received_chunks"])) | {chunk_index})
    pct = min(99, int(round(len(received) * 100 / total_chunks)))
    cur.execute("UPDATE uploads SET received_chunks = %s WHERE id = %s", (json.dumps(received), upload_id))
    cur.execute(
        "UPDATE recordings SET progress_pct = %s, progress_label = %s, updated_at = %s WHERE id = %s",
        (pct, f"Laddar upp ({pct} %)…", utcnow_iso(), up["recording_id"]),
    )
    return {"upload_id": upload_id, "received_chunks": len(received), "total_chunks": total_chunks, "progress_pct": pct}


def complete_chunked_upload(
    cur: CursorWrapper,
    settings: Settings,
    *,
    upload_id: str,
) -> dict[str, Any]:
    up = cur.fetchone("SELECT * FROM uploads WHERE id = %s", (upload_id,))
    if not up or up["status"] != "active":
        raise HTTPException(status_code=404, detail="Uppladdningen är inte aktiv.")
    total_chunks = max(1, (int(up["total_size"]) + int(up["chunk_size"]) - 1) // int(up["chunk_size"]))
    received = set(json.loads(up["received_chunks"]))
    missing = [i for i in range(total_chunks) if i not in received]
    if missing:
        raise HTTPException(status_code=400, detail=f"Saknar {len(missing)} uppladdningsdelar (första: {missing[0]}).")

    rec_id = up["recording_id"]
    ext = Path(up["filename"]).suffix.lower()
    rec_dir = settings.storage_dir / "recordings" / rec_id
    rec_dir.mkdir(parents=True, exist_ok=True)
    try:
        # Grupp-skrivbar katalog (delad GID tpdata i Docker) så workern kan skriva playback.m4a
        os.chmod(rec_dir, 0o775)
    except OSError:
        pass
    final_path = rec_dir / f"original{ext}"
    tmp_final = final_path.with_suffix(ext + ".assembling")

    hasher = hashlib.sha256()
    written = 0
    with tmp_final.open("wb") as out_f:
        for idx in range(total_chunks):
            cpath = Path(up["temp_dir"]) / f"chunk_{idx:06d}.part"
            with cpath.open("rb") as in_f:
                while True:
                    buf = in_f.read(1 << 20)
                    if not buf:
                        break
                    out_f.write(buf)
                    hasher.update(buf)
                    written += len(buf)
    if written != int(up["total_size"]):
        tmp_final.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Storleksavvikelse efter sammanslagning ({written} != {up['total_size']}).")

    media_ok, dur_ms = probe_audio_media(tmp_final)
    if not media_ok:
        tmp_final.unlink(missing_ok=True)
        shutil.rmtree(up["temp_dir"], ignore_errors=True)
        cur.execute("UPDATE uploads SET status = 'aborted' WHERE id = %s", (upload_id,))
        cur.execute(
            "UPDATE recordings SET status = 'failed', error_message = 'Filen saknar giltigt ljudspår.', updated_at = %s WHERE id = %s",
            (utcnow_iso(), rec_id),
        )
        raise HTTPException(status_code=400, detail="Filen kunde inte tolkas som en giltig ljud- eller videofil med ljudspår.")

    os.replace(tmp_final, final_path)
    # Skrivskydda originalljudfilen (write-once, läsbar av delad grupp tpdata)
    try:
        os.chmod(final_path, 0o440)
    except OSError:
        pass
    shutil.rmtree(up["temp_dir"], ignore_errors=True)

    sha256_hex = hasher.hexdigest()
    rel_orig = str(final_path.relative_to(settings.storage_dir))
    now = utcnow_iso()

    cur.execute("UPDATE uploads SET status = 'completed' WHERE id = %s", (upload_id,))
    cur.execute(
        """
        UPDATE recordings
        SET original_relpath = %s, source_sha256 = %s, duration_ms = %s,
            status = 'queued', progress_pct = 0, progress_label = 'I kö för transkribering…', updated_at = %s
        WHERE id = %s
        """,
        (rel_orig, sha256_hex, dur_ms, now, rec_id),
    )
    job_id = new_uuid7()
    cur.execute(
        "INSERT INTO transcription_jobs (id, recording_id, stage, status) VALUES (%s, %s, 'queued', 'queued')",
        (job_id, rec_id),
    )
    return {"recording_id": rec_id, "job_id": job_id, "source_sha256": sha256_hex, "duration_ms": dur_ms}
