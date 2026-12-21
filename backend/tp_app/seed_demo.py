"""Skapa ett syntetiskt svenskt demoförhör (noll klientdata) med spelbart ljud för lokal dev-testning."""
from __future__ import annotations

import array
import hashlib
import json
import math
import shutil
import subprocess
import wave
from pathlib import Path

from .config import Settings
from .db import Database, new_uuid7
from .fractional import initial_keys
from .qc import evaluate_recording_qc


def _write_demo_audio(target_dir: Path) -> tuple[str, str, int]:
    target_dir.mkdir(parents=True, exist_ok=True)
    wav_path = target_dir / "original.wav"
    dur_s = 36
    sr = 16000
    samples = array.array("h")
    two_pi = 2.0 * math.pi
    for i in range(sr * dur_s):
        t = i / sr
        base = 0.08 * math.sin(two_pi * 330.0 * t) * (0.5 + 0.5 * math.sin(two_pi * 0.25 * t))
        pulse = 0.14 * math.sin(two_pi * 520.0 * t) if (t % 5.0) < 0.15 else 0.0
        samples.append(int(max(-1.0, min(1.0, base + pulse)) * 32767))
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())

    m4a_path = target_dir / "playback.m4a"
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(wav_path), "-ac", "1", "-ar", "24000", "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", "-f", "ipod", str(m4a_path)],
            check=True,
            timeout=60,
        )
        playback = m4a_path
    else:
        playback = wav_path
    return wav_path.name, playback.name, dur_s * 1000


def seed_demo_data(db: Database, settings: Settings) -> None:
    """Skapa ett syntetiskt exempelärende om databasen saknar ärenden (endast i dev-läge)."""
    if not settings.dev_auth:
        return
    with db.transaction(write=False) as cur:
        existing = cur.fetchone("SELECT id FROM cases LIMIT 1")
        if existing:
            return

    case_id = new_uuid7()
    rec_id = new_uuid7()
    rec_dir = settings.storage_dir / "recordings" / rec_id
    orig_name, play_name, dur_ms = _write_demo_audio(rec_dir)
    sha = hashlib.sha256((rec_dir / orig_name).read_bytes()).hexdigest()

    sp1, sp2, sp3 = new_uuid7(), new_uuid7(), new_uuid7()
    demo_segs = [
        (500, 4800, sp1, "Då sätter vi igång inspelningen av vittnesförhöret med Anders Nyström. Varsågod."),
        (5200, 10800, sp2, "Tack så mycket. Kan du ju först berätta kort om din roll i projektet Kvartereteken?"),
        (11200, 18400, sp3, "Ja, alltså, jag var väl platschef under hela entreprenaden och skötte byggmötesprotokollen."),
        (18900, 25600, sp3, "Det ska ju inte vara någon fördelningsbrunn, utan alla slangar gick direkt in i teknikrummet."),
        (26100, 31500, sp2, "Skickade ni någon skriftligerta anmälan om de här ändringsarbetena?"),
        (31900, 35500, sp3, "Nej, vi tog upp det direkt på byggmötet i november."),
    ]
    keys = initial_keys(len(demo_segs))
    seg_ids = [new_uuid7() for _ in demo_segs]
    qc = evaluate_recording_qc(
        [{"start_ms": s, "end_ms": e, "speaker_id": spk, "text": t} for s, e, spk, t in demo_segs],
        duration_ms=dur_ms,
        source_sha256=sha,
    )

    with db.transaction(write=True) as cur:
        cur.execute(
            "INSERT INTO cases (id, title, case_number, court, language, initial_prompt, created_by) VALUES (%s, %s, %s, %s, 'sv', %s, %s)",
            (case_id, "Exempelmål – Totalentreprenad (Demo)", "T 9999-26", "Exempel tingsrätt", "Kvarteret Eken, ÄTA-anmälan, fördelningsbrunn, ABT 06", "dev-owner"),
        )
        # Anna (owner), Karin (editor), Erik (explicit jävsspärrad på demomålet)
        cur.execute(
            "INSERT INTO case_members (case_id, user_id, role, added_by) VALUES (%s, 'dev-owner', 'owner', 'dev-owner')",
            (case_id,),
        )
        cur.execute(
            "INSERT INTO case_members (case_id, user_id, role, added_by) VALUES (%s, 'dev-editor', 'editor', 'dev-owner')",
            (case_id,),
        )
        cur.execute(
            "INSERT INTO case_denies (case_id, user_id, reason, created_by) VALUES (%s, 'dev-blocked', 'Demospärr (etisk vägg mot motpart)', 'dev-owner')",
            (case_id,),
        )
        cur.execute(
            """
            INSERT INTO recordings
                (id, case_id, slug, title, person, role, recording_part, sort_order, original_filename,
                 original_relpath, playback_relpath, source_sha256, duration_ms, model, engine,
                 status, progress_pct, progress_label, summary, qc_json, review_state, rev, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 101, %s, %s, %s, %s, %s, %s, %s,
                    'ready', 100, 'Klar', %s, %s, 'unreviewed', 0, 'dev-owner')
            """,
            (
                rec_id,
                case_id,
                "anders-nystrom-demo",
                "Anders Nyström – Vittne (Inspelning 1)",
                "Anders Nyström",
                "Vittne",
                "Inspelning 1",
                "TREX_T9999-26_1.Anders-Nyström_Vittne_Inspelning-1_10000001.wav",
                f"recordings/{rec_id}/{orig_name}",
                f"recordings/{rec_id}/{play_name}",
                sha,
                dur_ms,
                "KBLab/kb-whisper-large",
                "kb-whisper",
                "Syntetiskt demoförhör med vittnet Anders Nyström om rollen som platschef, rördragning in i teknikrummet samt avisering av ändringsarbeten på byggmöte.",
                json.dumps(qc, ensure_ascii=False),
            ),
        )
        for sp_id, name, role, cidx, src in [
            (sp1, "Talare 1", "Ordförande", 0, "diarization"),
            (sp2, "Talare 2", "Ombud", 1, "diarization"),
            (sp3, "Anders Nyström", "Vittne", 2, "filename"),
        ]:
            cur.execute(
                "INSERT INTO speakers (id, recording_id, name, role, color_idx, source) VALUES (%s, %s, %s, %s, %s, %s)",
                (sp_id, rec_id, name, role, cidx, src),
            )
        for seg_id, okey, (s_ms, e_ms, spk, txt) in zip(seg_ids, keys, demo_segs):
            cur.execute(
                """
                INSERT INTO segments
                    (id, recording_id, order_key, start_ms, end_ms, raw_text, text, speaker_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (seg_id, rec_id, okey, s_ms, e_ms, txt, txt, spk),
            )
        cur.execute(
            "INSERT INTO suggestions (id, recording_id, segment_id, find_text, replace_text, reason) VALUES (%s, %s, %s, %s, %s, %s)",
            (new_uuid7(), rec_id, seg_ids[1], "Kvartereteken", "Kvarteret Eken", "Trolig sammanskrivning av kvartersnamn"),
        )
        cur.execute(
            "INSERT INTO suggestions (id, recording_id, segment_id, find_text, replace_text, reason) VALUES (%s, %s, %s, %s, %s, %s)",
            (new_uuid7(), rec_id, seg_ids[4], "skriftligerta", "skriftlig ÄTA-", "Trolig felhörning av ÄTA-anmälan"),
        )
