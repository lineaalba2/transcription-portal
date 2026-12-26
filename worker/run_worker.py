"""Sandlådad ML-transkriberingsworker (noll DB-lösenord, noll AI-nycklar, noll internetegress i prod).

Pollar `POST /internal/jobs/claim` mot API-containern, konverterar till snabbströmmande
`playback.m4a (+faststart -f ipod)`, kör ordagrann `KBLab/kb-whisper-large` (faster-whisper) med
bakgrunds-heartbeat för jobblåset och lokal `sherpa-onnx`-diarisering (med 600 ms närhetsfallback
och flertrådad ONNX), samt skickar upp färdiga segment och talare.
"""
from __future__ import annotations

import logging
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s [worker] %(levelname)s %(message)s")
log = logging.getLogger("tp-worker")

_SPECIAL_TOKEN_RE = re.compile(r"<\|[^|]+\|>")
_WHISPER_CACHE: dict[tuple[str, str, str, int], tuple[Any, str, str]] = {}
_DIAR_CACHE: dict[str, Any] = {}


class _JobCancelled(Exception):
    """Signal om att användaren avbrutit transkriberingen."""


def _clean_text(text: str) -> str:
    return " ".join(_SPECIAL_TOKEN_RE.sub("", text).split()).strip()


def _probe_duration_ms(path: Path) -> int:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0
    res = subprocess.run(
        [ffprobe, "-protocol_whitelist", "file,pipe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path.resolve())],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return max(0, int(round(float(res.stdout.strip()) * 1000)))


def _make_playback_m4a(src: Path, dst: Path) -> int:
    """Konvertera till snabbströmmande mono AAC (+faststart) och verifiera längd mot original."""
    orig_dur = _probe_duration_ms(src)
    tmp = dst.with_suffix(".m4a.part")
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-i", str(src), "-map", "0:a:0", "-vn",
            "-ac", "1", "-ar", "24000", "-c:a", "aac", "-b:a", "64k",
            "-movflags", "+faststart", "-f", "ipod", str(tmp),
        ],
        check=True,
        timeout=1800,
    )
    if not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg producerade en tom playback.m4a.")
    new_dur = _probe_duration_ms(tmp)
    if orig_dur > 0 and new_dur > 0 and abs(new_dur - orig_dur) > 1500:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Transkodad längd ({new_dur} ms) avviker för mycket från original ({orig_dur} ms).")
    os.replace(tmp, dst)
    try:
        os.chmod(dst, 0o644)
    except OSError:
        pass
    return new_dur or orig_dur


def _decode_pcm16k(src: Path, wav_out: Path) -> Any:
    import numpy as np

    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-protocol_whitelist", "file,pipe", "-v", "error", "-y",
            "-i", str(src.resolve()), "-map", "0:a:0", "-vn",
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_out),
        ],
        check=True,
        timeout=1800,
    )
    with wave.open(str(wav_out), "rb") as wf:
        pcm = wf.readframes(wf.getnframes())
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def _rms_slice(audio: Any, start_ms: int, end_ms: int, sr: int = 16000) -> float:
    import numpy as np

    n = len(audio)
    if n == 0:
        return 0.0
    s_i = max(0, min(n, int(round(start_ms * sr / 1000.0))))
    e_i = max(s_i + 1, min(n, int(round(end_ms * sr / 1000.0))))
    sl = audio[s_i:e_i]
    if len(sl) == 0:
        return 0.0
    return float(np.sqrt(np.mean(sl * sl)))


def _norm_words(text: str) -> list[str]:
    return re.findall(r"[a-zåäöøæ0-9]+", (text or "").lower())


def _text_similarity(a: str, b: str) -> float:
    wa, wb = _norm_words(a), _norm_words(b)
    if not wa or not wb:
        return 0.0
    from difflib import SequenceMatcher

    return SequenceMatcher(None, wa, wb).ratio()


def _filter_mic_bleed(
    mic_segments: list[dict[str, Any]],
    sys_segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Conservative acoustic bleed guard: drop echoed mic duplicate only when overlap >= 75%,
    normalized word similarity >= 0.82, and mic RMS is >= 12 dB quieter than system RMS."""
    if not mic_segments or not sys_segments:
        return mic_segments
    kept: list[dict[str, Any]] = []
    for ms in mic_segments:
        ms_dur = max(1, int(ms["end_ms"]) - int(ms["start_ms"]))
        ms_rms = float(ms.get("_rms", 0.0))
        is_bleed = False
        for ss in sys_segments:
            ov = min(int(ms["end_ms"]), int(ss["end_ms"])) - max(int(ms["start_ms"]), int(ss["start_ms"]))
            if ov <= 0 or (ov / ms_dur) < 0.75:
                continue
            ss_rms = float(ss.get("_rms", 0.0))
            if ss_rms <= 1e-6:
                continue
            # >= 12 dB quieter means mic_rms <= sys_rms / 4
            if ms_rms > ss_rms * 0.2512:
                continue
            if _text_similarity(str(ms.get("text", "")), str(ss.get("text", ""))) >= 0.82:
                is_bleed = True
                break
        if not is_bleed:
            kept.append(ms)
    return kept


def _resolve_whisper_runtime() -> tuple[str, str, int]:
    device = os.environ.get("TP_WHISPER_DEVICE", "auto").strip()
    if device == "auto":
        device = "mps" if (platform.system() == "Darwin" and platform.machine() == "arm64") else "cpu"
    compute_type = os.environ.get("TP_COMPUTE_TYPE", "").strip() or ("float16" if device in ("mps", "cuda") else "int8")
    cpu_threads = int(os.environ.get("TP_CPU_THREADS", str(max(1, min(8, os.cpu_count() or 4)))))
    return device, compute_type, cpu_threads


def _select_model_for_language(language: str) -> tuple[str, str]:
    """Return (model_ref, model_display_name) for requested language with offline-safe fallback."""
    sv_dir = os.environ.get("TP_WHISPER_MODEL_DIR", "").strip()
    sv_id = os.environ.get("TP_WHISPER_MODEL", "KBLab/kb-whisper-large").strip()
    sv_ref = sv_dir if (sv_dir and Path(sv_dir).is_dir()) else sv_id

    lang = (language or "sv").strip().lower()
    if lang == "sv":
        return sv_ref, sv_id

    multi_dir = os.environ.get("TP_MULTILINGUAL_WHISPER_MODEL_DIR", "").strip()
    multi_id = os.environ.get("TP_MULTILINGUAL_WHISPER_MODEL", "Systran/faster-whisper-large-v3").strip()
    if multi_dir and Path(multi_dir).is_dir():
        return multi_dir, multi_id
    log.warning("Flerspråkig modell saknas lokalt för språk=%s – faller tillbaka till %s.", lang, sv_id)
    return sv_ref, sv_id


def _pick_speaker_for_span(s_ms: int, e_ms: int, intervals: list[dict[str, int]]) -> int | None:
    """Välj talare för ett tidsintervall via störst överlapp, annars närmaste inom 600 ms."""
    if not intervals:
        return None
    overlaps: dict[int, int] = {}
    for iv in intervals:
        ov = min(e_ms, iv["end_ms"]) - max(s_ms, iv["start_ms"])
        if ov > 0:
            overlaps[iv["spk"]] = overlaps.get(iv["spk"], 0) + ov
    if overlaps:
        return max(overlaps, key=lambda k: overlaps[k])
    mid = (s_ms + e_ms) // 2
    best_dist = 601
    chosen: int | None = None
    for iv in intervals:
        if iv["start_ms"] <= mid <= iv["end_ms"]:
            dist = 0
        else:
            dist = min(abs(mid - iv["start_ms"]), abs(mid - iv["end_ms"]))
        if dist < best_dist:
            best_dist = dist
            chosen = iv["spk"]
    return chosen


def _split_words_to_segments(
    raw_segments: list[dict[str, Any]],
    duration_ms: int,
    diar_intervals: list[dict[str, int]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Delar upp ord till naturliga segment MED talarmedvetna gränser.

    1. Bygger atomära meningar/yttranden (inkl. korta 1-ordsmeningar som "Varsågod.", "Ja.", "Nej.").
    2. Matchar varje atomär mening mot diariseringsintervallen innan hopslagning.
    3. Slår ihop korta intilliggande meningar ENDAST när de tillhör samma talare – så
       snabba talarbyten ("Varsågod." -> nästa talares fråga) aldrig blandas i samma stycke.
    """
    words: list[dict[str, Any]] = []
    for seg in raw_segments:
        if seg.get("words"):
            words.extend(seg["words"])
        elif seg.get("text", "").strip():
            words.append({"start": float(seg["start"]), "end": float(seg["end"]), "word": " " + seg["text"].strip()})
    if not words:
        return [], []

    intervals = diar_intervals or []

    # Steg 1: Atomära meningar/fraser (klipp alltid vid .?! även för 1-ordsmeningar som "Varsågod.")
    clauses: list[dict[str, Any]] = []
    buf: list[dict[str, Any]] = []

    def flush_clause() -> None:
        nonlocal buf
        if not buf:
            return
        txt = _clean_text("".join(w["word"] for w in buf))
        if txt:
            s_ms = max(0, round(float(buf[0]["start"]) * 1000))
            e_ms = max(s_ms + 80, round(float(buf[-1]["end"]) * 1000))
            if duration_ms > 0:
                s_ms = min(s_ms, max(0, duration_ms - 80))
                e_ms = min(max(e_ms, s_ms + 50), duration_ms)
            spk = _pick_speaker_for_span(s_ms, e_ms, intervals) if intervals else None
            clauses.append({"start_ms": s_ms, "end_ms": e_ms, "text": txt, "word_count": len(buf), "spk": spk})
        buf = []

    for w in words:
        if not math.isfinite(float(w["start"])) or not math.isfinite(float(w["end"])):
            continue
        if buf:
            gap = float(w["start"]) - float(buf[-1]["end"])
            dur = float(w["end"]) - float(buf[0]["start"])
            next_tok = str(w["word"]).strip()
            starts_new_sentence = bool(next_tok and next_tok[0].isupper())
            pause_limit = 0.75 if starts_new_sentence else 1.50
            if gap >= pause_limit or dur >= 16.0 or len(buf) >= 38:
                flush_clause()
            elif intervals and gap >= 0.30 and starts_new_sentence:
                prev_spk = _pick_speaker_for_span(round(float(buf[-1]["start"]) * 1000), round(float(buf[-1]["end"]) * 1000), intervals)
                next_spk = _pick_speaker_for_span(round(float(w["start"]) * 1000), round(float(w["end"]) * 1000), intervals)
                if prev_spk is not None and next_spk is not None and prev_spk != next_spk:
                    flush_clause()
        buf.append(w)
        tok = str(w["word"]).strip()
        if tok and tok[-1] in ".?!" and not tok.endswith("..."):
            flush_clause()
    flush_clause()

    # Steg 2: Slå ihop intilliggande korta meningar ENDAST om talaren är densamma
    merged: list[dict[str, Any]] = []
    for cl in clauses:
        if merged:
            prev = merged[-1]
            same_spk = prev["spk"] == cl["spk"]
            gap_ms = cl["start_ms"] - prev["end_ms"]
            combined_dur_ms = cl["end_ms"] - prev["start_ms"]
            combined_words = prev["word_count"] + cl["word_count"]
            if same_spk and gap_ms < 850 and combined_dur_ms <= 14_000 and combined_words <= 34:
                prev["text"] = f"{prev['text']} {cl['text']}".strip()
                prev["end_ms"] = max(prev["end_ms"], cl["end_ms"])
                prev["word_count"] = combined_words
                continue
        if merged and cl["start_ms"] < merged[-1]["start_ms"]:
            cl["start_ms"] = merged[-1]["start_ms"]
            cl["end_ms"] = max(cl["end_ms"], cl["start_ms"] + 50)
        merged.append(dict(cl))

    # Steg 3: Bygg talarlista i ordning av första framträdande
    seen: dict[int, str] = {}
    speakers: list[dict[str, Any]] = []
    out_segments: list[dict[str, Any]] = []
    for m in merged:
        spk_id: str | None = None
        if m["spk"] is not None:
            raw_spk = int(m["spk"])
            if raw_spk not in seen:
                idx = len(speakers)
                sid = f"diar-{idx + 1}"
                seen[raw_spk] = sid
                speakers.append({"id": sid, "name": f"Talare {idx + 1}", "role": "", "color_idx": idx % 8, "source": "diarization"})
            spk_id = seen[raw_spk]
        out_segments.append({"start_ms": m["start_ms"], "end_ms": m["end_ms"], "text": m["text"], "speaker_id": spk_id})

    return out_segments, speakers


def _get_whisper_model(model_ref: str, device: str, compute_type: str, cpu_threads: int) -> tuple[Any, str, str]:
    key = (model_ref, device, compute_type, cpu_threads)
    if key in _WHISPER_CACHE:
        return _WHISPER_CACHE[key]
    from faster_whisper import WhisperModel

    try:
        model = WhisperModel(model_ref, device=device, compute_type=compute_type, cpu_threads=cpu_threads)
        actual_dev, actual_ct = device, compute_type
        log.info("Laddade Whisper (%s) på %s (%s)", model_ref, actual_dev, actual_ct)
    except Exception as err:
        log.warning("Kunde inte ladda Whisper på %s (%s): %s – faller tillbaka till cpu (int8)", device, compute_type, err)
        actual_dev, actual_ct = "cpu", "int8"
        model = WhisperModel(model_ref, device=actual_dev, compute_type=actual_ct, cpu_threads=cpu_threads)
    _WHISPER_CACHE[key] = (model, actual_dev, actual_ct)
    return model, actual_dev, actual_ct


def _get_diarizer(diar_dir: Path) -> Any | None:
    seg_model = diar_dir / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx"
    titanet = diar_dir / "nemo_en_titanet_large.onnx"
    wespeaker = diar_dir / "wespeaker_en_voxceleb_resnet34.onnx"
    emb_model = titanet if titanet.is_file() else wespeaker
    if not (seg_model.is_file() and emb_model.is_file()):
        log.warning("Diariseringsmodeller saknas i %s – hoppar över talaruppdelning.", diar_dir)
        return None
    cache_key = f"{diar_dir.resolve()}::{emb_model.name}"
    if cache_key in _DIAR_CACHE:
        return _DIAR_CACHE[cache_key]
    import sherpa_onnx

    onnx_threads = int(os.environ.get("TP_DIAR_THREADS", str(max(1, min(12, os.cpu_count() or 4)))))
    default_thr = "0.83" if emb_model.name == titanet.name else "0.75"
    diar_threshold = float(os.environ.get("TP_DIAR_THRESHOLD", default_thr))
    log.info("Laddar diarisering (%s, threshold=%.2f, threads=%d)", emb_model.name, diar_threshold, onnx_threads)
    cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(seg_model)),
            num_threads=onnx_threads,
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(emb_model),
            num_threads=onnx_threads,
        ),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=diar_threshold),
        min_duration_on=0.5,
        min_duration_off=0.5,
    )
    if not cfg.validate():
        raise RuntimeError("Ogiltig sherpa-onnx diariseringskonfiguration.")
    sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
    _DIAR_CACHE[cache_key] = sd
    return sd


def _extract_diarization_intervals(wav_path: Path, diar_dir: Path) -> list[dict[str, int]]:
    """Kör 100 % lokal sherpa-onnx-diarisering och returnerar tidsstämplade röstintervall."""
    try:
        sd = _get_diarizer(diar_dir)
        if sd is None:
            return []
        import numpy as np

        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            pcm = wf.readframes(wf.getnframes())
        if hasattr(sd, "sample_rate") and sr != sd.sample_rate:
            raise RuntimeError(f"Fel samplingsfrekvens för diarisering: {sr} != {sd.sample_rate}")
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        return [
            {"start_ms": int(round(s.start * 1000)), "end_ms": int(round(s.end * 1000)), "spk": int(s.speaker)}
            for s in sd.process(samples).sort_by_start_time()
            if s.end > s.start
        ]
    except Exception as err:
        log.warning("Diarisering misslyckades (fortsätter utan talare): %s", err)
        return []


def _process_job(client: httpx.Client, storage_dir: Path, worker_id: str, job: dict[str, Any]) -> None:
    job_id = job["job_id"]
    rec_id = job["recording_id"]
    orig_path = (storage_dir / job["original_relpath"]).resolve()
    if not orig_path.is_file():
        raise FileNotFoundError(f"Originalljud saknas: {orig_path}")

    state = {"stage": "preparing_audio", "pct": 10, "label": "Konverterar ljud för snabb uppspelning…"}
    state_lock = threading.Lock()
    stop_hb = threading.Event()
    cancelled = threading.Event()

    def report(stage: str, pct: int, label: str) -> None:
        if cancelled.is_set():
            raise _JobCancelled()
        with state_lock:
            state["stage"] = stage
            state["pct"] = pct
            state["label"] = label
        r = client.post(
            f"/internal/jobs/{job_id}/progress",
            json={"worker_id": worker_id, "stage": stage, "progress_pct": pct, "progress_label": label},
            timeout=15.0,
        )
        if r.status_code == 409:
            cancelled.set()
            raise _JobCancelled()
        r.raise_for_status()

    def heartbeat_loop() -> None:
        while not stop_hb.wait(15.0):
            with state_lock:
                st = dict(state)
            try:
                r = client.post(
                    f"/internal/jobs/{job_id}/progress",
                    json={"worker_id": worker_id, "stage": st["stage"], "progress_pct": st["pct"], "progress_label": st["label"]},
                    timeout=15.0,
                )
                if r.status_code == 409:
                    cancelled.set()
                    return
            except Exception as err:
                log.warning("Heartbeat misslyckades för jobb %s: %s", job_id, err)

    hb_thread = threading.Thread(target=heartbeat_loop, daemon=True)
    hb_thread.start()
    try:
        # 1. Förbered playback.m4a (+faststart -f ipod) + längdkontroll
        report("preparing_audio", 10, "Konverterar ljud för snabb uppspelning…")
        rec_dir = storage_dir / "recordings" / rec_id
        playback_path = rec_dir / "playback.m4a"
        duration_ms = _make_playback_m4a(orig_path, playback_path)
        duration_s = max(1.0, duration_ms / 1000.0)

        # 2. Kör KBLab/kb-whisper-large direkt (100 % ordagrann, exakta ordtidsstämplar utan Batched VAD-glidning)
        model_dir = os.environ.get("TP_WHISPER_MODEL_DIR", "").strip()
        model_id = os.environ.get("TP_WHISPER_MODEL", "KBLab/kb-whisper-large").strip()
        device = os.environ.get("TP_WHISPER_DEVICE", "auto").strip()
        if device == "auto":
            device = "mps" if (platform.system() == "Darwin" and platform.machine() == "arm64") else "cpu"
        compute_type = os.environ.get("TP_COMPUTE_TYPE", "").strip() or ("float16" if device in ("mps", "cuda") else "int8")
        cpu_threads = int(os.environ.get("TP_CPU_THREADS", str(max(1, min(8, os.cpu_count() or 4)))))

        report("transcribing", 15, f"Laddar {model_id}…")
        model_ref = model_dir if (model_dir and Path(model_dir).is_dir()) else model_id
        model, actual_dev, actual_ct = _get_whisper_model(model_ref, device, compute_type, cpu_threads)

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "audio16k.wav"
            audio = _decode_pcm16k(orig_path, wav_path)

            lang = str(job.get("language") or "sv").strip() or "sv"
            initial_prompt = str(job.get("initial_prompt") or "").strip()
            kw: dict[str, Any] = {
                "language": lang if lang != "auto" else None,
                "beam_size": 5,
                "vad_filter": False,
                "word_timestamps": True,
                "condition_on_previous_text": False,
                "no_speech_threshold": 0.6,
                "hallucination_silence_threshold": 2.0,
            }
            if initial_prompt:
                kw["initial_prompt"] = initial_prompt
            segs_iter, _ = model.transcribe(audio, **kw)

            raw_segments: list[dict[str, Any]] = []
            last_ping = time.time()
            for s in segs_iter:
                if cancelled.is_set():
                    raise _JobCancelled()
                words = [
                    {"start": round(float(w.start), 3), "end": round(float(w.end), 3), "word": str(w.word)}
                    for w in (s.words or [])
                ]
                raw_segments.append({"start": float(s.start), "end": float(s.end), "text": str(s.text).strip(), "words": words})
                if time.time() - last_ping >= 4.0:
                    pct = min(85, 15 + int(round(min(1.0, float(s.end) / duration_s) * 70)))
                    report("transcribing", pct, f"Transkriberar ({int(s.end)}s / {int(duration_s)}s)…")
                    last_ping = time.time()

            if cancelled.is_set():
                raise _JobCancelled()

            # 3. Lokal röst-diarisering (sherpa-onnx) + menings-/ordnivå-matchning så korta
            #    talarbyten (t.ex. "Varsågod." -> nästa talares fråga) hamnar på rätt talare.
            report("diarizing", 90, "Identifierar talare lokalt…")
            diar_dir = Path(os.environ.get("TP_DIAR_MODEL_DIR", str(Path.home() / ".cache" / "transkriptportal" / "diarisering")))
            diar_intervals = _extract_diarization_intervals(wav_path, diar_dir)
            if cancelled.is_set():
                raise _JobCancelled()
            segments, speakers = _split_words_to_segments(raw_segments, duration_ms, diar_intervals)
            if not segments:
                raise RuntimeError("Transkriberingen gav inga talade segment.")

        # Skicka färdigt resultat till API (temp WAV raderas automatiskt av TemporaryDirectory)
        rel_playback = str(playback_path.relative_to(storage_dir))
        done_resp = client.post(
            f"/internal/jobs/{job_id}/complete",
            json={
                "worker_id": worker_id,
                "playback_relpath": rel_playback,
                "duration_ms": duration_ms,
                "model": model_id,
                "engine": f"faster-whisper ({actual_dev}/{actual_ct})",
                "speakers": speakers,
                "segments": segments,
            },
            timeout=60.0,
        )
        if done_resp.status_code == 409:
            raise _JobCancelled()
        done_resp.raise_for_status()
        log.info("Jobb %s klart: %d segment, %d talare.", job_id, len(segments), len(speakers))
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)


def _process_direct_job(client: httpx.Client, storage_dir: Path, worker_id: str, job: dict[str, Any]) -> None:
    """Process an ephemeral Foyflow direct job (single or dual_track) without writing playback.m4a."""
    job_id = str(job["job_id"])
    mode = str(job.get("mode") or "single")
    req_lang = str(job.get("language") or "sv").strip().lower() or "sv"
    diarize_flag = bool(job.get("diarize", True))
    initial_prompt = str(job.get("initial_prompt") or "").strip()
    tracks = list(job.get("tracks") or [])
    if not tracks:
        raise ValueError("Direktjobbet saknar ljudspår.")

    state = {"stage": "preparing_audio", "pct": 5, "label": "Förbereder ljud…"}
    state_lock = threading.Lock()
    stop_hb = threading.Event()
    cancelled = threading.Event()

    def report(stage: str, pct: int, label: str) -> None:
        if cancelled.is_set():
            raise _JobCancelled()
        with state_lock:
            state["stage"] = stage
            state["pct"] = pct
            state["label"] = label
        r = client.post(
            f"/internal/direct-jobs/{job_id}/progress",
            json={"worker_id": worker_id, "stage": stage, "progress_pct": pct, "progress_label": label},
            timeout=15.0,
        )
        if r.status_code == 409:
            cancelled.set()
            raise _JobCancelled()
        r.raise_for_status()

    def heartbeat_loop() -> None:
        while not stop_hb.wait(15.0):
            with state_lock:
                st = dict(state)
            try:
                r = client.post(
                    f"/internal/direct-jobs/{job_id}/progress",
                    json={"worker_id": worker_id, "stage": st["stage"], "progress_pct": st["pct"], "progress_label": st["label"]},
                    timeout=15.0,
                )
                if r.status_code == 409:
                    cancelled.set()
                    return
            except Exception as err:
                log.warning("Heartbeat misslyckades för direktjobb %s: %s", job_id, err)

    hb_thread = threading.Thread(target=heartbeat_loop, daemon=True)
    hb_thread.start()
    try:
        device, compute_type, cpu_threads = _resolve_whisper_runtime()
        diar_dir = Path(os.environ.get("TP_DIAR_MODEL_DIR", str(Path.home() / ".cache" / "transkriptportal" / "diarisering")))

        def transcribe_track(
            track: dict[str, Any],
            *,
            pct_start: int,
            pct_end: int,
            label_prefix: str,
            run_diarization: bool,
            deterministic_speaker: dict[str, Any] | None,
            lang_hint: str,
        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, str, float | None, str, str]:
            resolved_storage = storage_dir.resolve()
            src_path = (resolved_storage / str(track["relpath"])).resolve()
            if not src_path.is_relative_to(resolved_storage) or not src_path.is_file():
                raise FileNotFoundError(f"Ljudspår saknas eller ogiltig sökväg: {track.get('relpath')}")
            offset_ms = int(track.get("offset_ms") or 0)
            dur_ms = int(track.get("duration_ms") or 0) or _probe_duration_ms(src_path)

            with tempfile.TemporaryDirectory() as tmp:
                import numpy as np

                wav_path = Path(tmp) / f"{track['role']}_16k.wav"
                audio = _decode_pcm16k(src_path, wav_path)
                if len(audio) > 0:
                    dur_ms = max(dur_ms, int(round(len(audio) * 1000.0 / 16000.0)))
                if len(audio) == 0 or float(np.max(np.abs(audio))) < 1e-4:
                    return [], [], dur_ms, lang_hint if lang_hint != "auto" else "sv", None, "", ""

                eff_lang = lang_hint
                det_lang = eff_lang
                det_prob: float | None = None
                multi_dir = os.environ.get("TP_MULTILINGUAL_WHISPER_MODEL_DIR", "").strip()
                if eff_lang == "auto":
                    if multi_dir and Path(multi_dir).is_dir():
                        m_det, _, _ = _get_whisper_model(multi_dir, device, compute_type, cpu_threads)
                        try:
                            lang_code, prob, _ = m_det.detect_language(audio[: 30 * 16000])
                            det_lang = str(lang_code or "sv").lower()
                            det_prob = round(float(prob), 4)
                            if float(prob) >= 0.60:
                                eff_lang = "sv" if det_lang == "sv" else det_lang
                        except Exception:
                            eff_lang = "auto"

                if eff_lang == "auto" and multi_dir and Path(multi_dir).is_dir():
                    model_ref, model_display = multi_dir, Path(multi_dir).name
                else:
                    model_ref, model_display = _select_model_for_language("sv" if eff_lang == "auto" else eff_lang)
                model, actual_dev, actual_ct = _get_whisper_model(model_ref, device, compute_type, cpu_threads)

                kw: dict[str, Any] = {
                    "language": None if eff_lang == "auto" else eff_lang,
                    "beam_size": 5,
                    "vad_filter": False,
                    "word_timestamps": True,
                    "condition_on_previous_text": False,
                    "no_speech_threshold": 0.6,
                    "hallucination_silence_threshold": 2.0,
                }
                if initial_prompt:
                    kw["initial_prompt"] = initial_prompt
                segs_iter, info = model.transcribe(audio, **kw)
                if getattr(info, "language", None):
                    det_lang = str(info.language).lower()
                if getattr(info, "language_probability", None) is not None and det_prob is None:
                    det_prob = round(float(info.language_probability), 4)

                duration_s = max(1.0, dur_ms / 1000.0)
                raw_segments: list[dict[str, Any]] = []
                last_ping = time.time()
                for s in segs_iter:
                    if cancelled.is_set():
                        raise _JobCancelled()
                    s_ms = int(round(float(s.start) * 1000))
                    e_ms = int(round(float(s.end) * 1000))
                    if _rms_slice(audio, s_ms, e_ms) < 1.5e-4:
                        continue
                    words = [
                        {"start": round(float(w.start), 3), "end": round(float(w.end), 3), "word": str(w.word)}
                        for w in (s.words or [])
                    ]
                    raw_segments.append({"start": float(s.start), "end": float(s.end), "text": str(s.text).strip(), "words": words})
                    if time.time() - last_ping >= 3.0:
                        frac = min(1.0, float(s.end) / duration_s)
                        pct = min(pct_end, pct_start + int(round(frac * (pct_end - pct_start))))
                        report("transcribing", pct, f"{label_prefix} ({int(s.end)}s / {int(duration_s)}s)…")
                        last_ping = time.time()

                if cancelled.is_set():
                    raise _JobCancelled()

                diar_intervals: list[dict[str, int]] = []
                if run_diarization:
                    report("diarizing", min(95, pct_end + 5), "Identifierar talare lokalt…")
                    diar_intervals = _extract_diarization_intervals(wav_path, diar_dir)
                    if cancelled.is_set():
                        raise _JobCancelled()

                segs, spks = _split_words_to_segments(raw_segments, dur_ms, diar_intervals)
                out_segs: list[dict[str, Any]] = []
                for seg in segs:
                    rms_val = _rms_slice(audio, int(seg["start_ms"]), int(seg["end_ms"]))
                    spk_id = deterministic_speaker["id"] if deterministic_speaker else seg.get("speaker_id")
                    out_segs.append(
                        {
                            "start_ms": max(0, int(seg["start_ms"]) + offset_ms),
                            "end_ms": max(50, int(seg["end_ms"]) + offset_ms),
                            "text": seg["text"],
                            "speaker_id": spk_id,
                            "track": track["role"],
                            "_rms": rms_val,
                        }
                    )

                if deterministic_speaker:
                    out_spks = [deterministic_speaker] if out_segs else []
                else:
                    # Remap diar-1..N to speaker-1..N (Foyflow SpeakerId contract)
                    id_map: dict[str, str] = {}
                    out_spks = []
                    for i, sp in enumerate(spks):
                        new_id = f"speaker-{i + 1}"
                        id_map[sp["id"]] = new_id
                        out_spks.append(
                            {
                                "id": new_id,
                                "name": sp["name"],
                                "track": track["role"],
                                "source": "diarization",
                            }
                        )
                    for seg in out_segs:
                        if seg["speaker_id"] in id_map:
                            seg["speaker_id"] = id_map[seg["speaker_id"]]

                return out_segs, out_spks, dur_ms + max(0, offset_ms), det_lang, det_prob, model_display, f"faster-whisper ({actual_dev}/{actual_ct})"

        report("preparing_audio", 5, "Förbereder ljud…")
        all_segments: list[dict[str, Any]] = []
        all_speakers: list[dict[str, Any]] = []
        total_dur_ms = 0
        final_lang = req_lang
        final_prob: float | None = None
        final_model = os.environ.get("TP_WHISPER_MODEL", "KBLab/kb-whisper-large")
        final_engine = f"faster-whisper ({device}/{compute_type})"

        if mode == "dual_track":
            by_role = {str(t["role"]): t for t in tracks}
            mic_track = by_role.get("microphone")
            sys_track = by_role.get("system")
            mic_segs: list[dict[str, Any]] = []
            sys_segs: list[dict[str, Any]] = []

            if mic_track:
                report("transcribing", 10, "Transkriberar mikrofon…")
                mic_spk = {
                    "id": "you",
                    "name": str(mic_track.get("speaker_label") or "").strip() or "Jag",
                    "track": "microphone",
                    "source": "track",
                }
                mic_segs, mic_spks, d1, l1, p1, m1, e1 = transcribe_track(
                    mic_track,
                    pct_start=10,
                    pct_end=45,
                    label_prefix="Transkriberar mikrofon",
                    run_diarization=False,
                    deterministic_speaker=mic_spk,
                    lang_hint=req_lang,
                )
                total_dur_ms = max(total_dur_ms, d1)
                if m1:
                    final_lang, final_prob, final_model, final_engine = l1, p1, m1, e1
                all_speakers.extend(mic_spks)

            if sys_track:
                report("transcribing", 45, "Transkriberar systemljud…")
                sys_det_spk = (
                    None
                    if diarize_flag
                    else {
                        "id": "them",
                        "name": str(sys_track.get("speaker_label") or "").strip() or "Motpart",
                        "track": "system",
                        "source": "track",
                    }
                )
                sys_segs, sys_spks, d2, l2, p2, m2, e2 = transcribe_track(
                    sys_track,
                    pct_start=45,
                    pct_end=85,
                    label_prefix="Transkriberar systemljud",
                    run_diarization=diarize_flag,
                    deterministic_speaker=sys_det_spk,
                    lang_hint=req_lang,
                )
                total_dur_ms = max(total_dur_ms, d2)
                if m2:
                    final_lang, final_prob, final_model, final_engine = l2, p2, m2, e2
                all_speakers.extend(sys_spks)

            mic_segs = _filter_mic_bleed(mic_segs, sys_segs)
            merged = mic_segs + sys_segs
            merged.sort(key=lambda s: (int(s["start_ms"]), int(s["end_ms"]), 0 if s.get("track") == "microphone" else 1))
            all_segments = [
                {
                    "start_ms": int(s["start_ms"]),
                    "end_ms": int(s["end_ms"]),
                    "text": str(s["text"]),
                    "speaker_id": s.get("speaker_id") or "unknown",
                    "track": str(s.get("track") or "mono"),
                }
                for s in merged
            ]
        else:
            tr = tracks[0]
            report("transcribing", 10, "Transkriberar ljud…")
            segs, spks, d0, l0, p0, m0, e0 = transcribe_track(
                tr,
                pct_start=10,
                pct_end=85,
                label_prefix="Transkriberar",
                run_diarization=diarize_flag,
                deterministic_speaker=None,
                lang_hint=req_lang,
            )
            total_dur_ms = d0
            if m0:
                final_lang, final_prob, final_model, final_engine = l0, p0, m0, e0
            all_speakers = spks
            all_segments = [
                {
                    "start_ms": int(s["start_ms"]),
                    "end_ms": int(s["end_ms"]),
                    "text": str(s["text"]),
                    "speaker_id": s.get("speaker_id") or "unknown",
                    "track": "mono",
                }
                for s in segs
            ]

        report("diarizing", 97, "Slutför transkript…")
        done_resp = client.post(
            f"/internal/direct-jobs/{job_id}/complete",
            json={
                "worker_id": worker_id,
                "duration_ms": total_dur_ms,
                "detected_language": final_lang,
                "detected_language_probability": final_prob,
                "model": final_model,
                "engine": final_engine,
                "speakers": all_speakers,
                "segments": all_segments,
            },
            timeout=60.0,
        )
        if done_resp.status_code == 409:
            raise _JobCancelled()
        done_resp.raise_for_status()
        log.info("Direktjobb %s klart (%s): %d segment, %d talare.", job_id, mode, len(all_segments), len(all_speakers))
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)


def main() -> int:
    api_url = os.environ.get("TP_API_URL", "http://127.0.0.1:8040").rstrip("/")
    token = os.environ.get("TP_WORKER_TOKEN", "dev-worker-token-change-me").strip()
    storage_dir = Path(os.environ.get("TP_STORAGE_DIR", "local-data/storage")).resolve()
    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    poll_interval = float(os.environ.get("TP_WORKER_POLL_S", "3.0"))

    log.info("Startar transkriberingsworker %s mot %s (lagring: %s)", worker_id, api_url, storage_dir)
    headers = {"Authorization": f"Bearer {token}"}
    prefer_direct = False
    with httpx.Client(base_url=api_url, headers=headers, timeout=30.0) as client:
        while True:
            try:
                order = ("direct", "portal") if prefer_direct else ("portal", "direct")
                claimed_kind: str | None = None
                claimed_job: dict[str, Any] | None = None
                for kind in order:
                    endpoint = "/internal/direct-jobs/claim" if kind == "direct" else "/internal/jobs/claim"
                    r = client.post(endpoint, json={"worker_id": worker_id})
                    if r.status_code != 200:
                        log.warning("Claim (%s) gav HTTP %s – försöker igen.", kind, r.status_code)
                        continue
                    job = r.json().get("job")
                    if job:
                        claimed_kind = kind
                        claimed_job = job
                        break

                if not claimed_job or not claimed_kind:
                    time.sleep(poll_interval)
                    continue

                # Alternating fair queue between portal and direct jobs
                prefer_direct = claimed_kind == "portal"
                if claimed_kind == "direct":
                    log.info("Tog direktjobb %s (%s, språk=%s)", claimed_job["job_id"], claimed_job["mode"], claimed_job["language"])
                    try:
                        _process_direct_job(client, storage_dir, worker_id, claimed_job)
                    except _JobCancelled:
                        log.info("Direktjobb %s avbröts av användare.", claimed_job["job_id"])
                    except Exception as err:
                        log.exception("Direktjobb %s misslyckades", claimed_job["job_id"])
                        err_msg = (str(err).strip() or type(err).__name__)[:2000]
                        try:
                            fail_resp = client.post(
                                f"/internal/direct-jobs/{claimed_job['job_id']}/fail",
                                json={"worker_id": worker_id, "error_message": err_msg},
                                timeout=15.0,
                            )
                            if fail_resp.status_code >= 300:
                                log.warning(
                                    "Kunde inte rapportera fel för direktjobb %s (HTTP %s): %s",
                                    claimed_job["job_id"],
                                    fail_resp.status_code,
                                    fail_resp.text[:300],
                                )
                        except Exception as report_err:
                            log.warning(
                                "Misslyckades med att rapportera fel för direktjobb %s: %s",
                                claimed_job["job_id"],
                                report_err,
                            )
                else:
                    log.info("Tog jobb %s för inspelning %s (%s)", claimed_job["job_id"], claimed_job["recording_id"], claimed_job["original_filename"])
                    try:
                        _process_job(client, storage_dir, worker_id, claimed_job)
                    except _JobCancelled:
                        log.info("Jobb %s avbröts av användare.", claimed_job["job_id"])
                    except Exception as err:
                        log.exception("Jobb %s misslyckades", claimed_job["job_id"])
                        try:
                            client.post(f"/internal/jobs/{claimed_job['job_id']}/fail", json={"error_message": str(err)}, timeout=15.0)
                        except Exception:
                            pass
            except KeyboardInterrupt:
                log.info("Avslutar worker.")
                return 0
            except Exception as err:
                log.warning("Pollningsfel: %s", err)
                time.sleep(poll_interval)


if __name__ == "__main__":
    raise SystemExit(main())
