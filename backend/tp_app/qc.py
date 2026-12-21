"""Automatisk kvalitetskontroll (motsvarar skillens kvalitetskontroll.py)."""
from __future__ import annotations

import re
from typing import Any

_NORM_RE = re.compile(r"[^\wåäö]+", re.IGNORECASE)


def _norm(text: str) -> str:
    return _NORM_RE.sub(" ", str(text or "").lower()).strip()


def evaluate_recording_qc(
    segments: list[dict[str, Any]],
    *,
    duration_ms: int,
    source_sha256: str = "",
) -> dict[str, Any]:
    """Kontrollera upprepningsloopar (>=5), tystnadsgap (>=15s), tidslinje och talartäckning."""
    repetition_warnings: list[dict[str, Any]] = []
    silence_gaps: list[dict[str, Any]] = []
    end_after_media = 0
    non_monotonic = 0
    with_speaker = 0
    word_count = 0

    prev_start = -1
    prev_end = 0
    run_norm = ""
    run_count = 0
    run_start_ms = 0
    run_sample = ""

    def flush_run() -> None:
        if run_count >= 5 and run_norm:
            repetition_warnings.append({
                "start_ms": run_start_ms,
                "count": run_count,
                "text": run_sample[:120],
            })

    for idx, seg in enumerate(segments):
        s_ms = int(seg.get("start_ms", 0))
        e_ms = int(seg.get("end_ms", s_ms))
        txt = str(seg.get("text") or "").strip()
        word_count += len(txt.split())
        if seg.get("speaker_id"):
            with_speaker += 1
        if s_ms < prev_start:
            non_monotonic += 1
        prev_start = s_ms
        if duration_ms > 0 and e_ms > duration_ms + 1500:
            end_after_media += 1
        if idx > 0 and s_ms - prev_end >= 15_000:
            silence_gaps.append({
                "start_ms": prev_end,
                "end_ms": s_ms,
                "duration_ms": s_ms - prev_end,
            })
        prev_end = max(prev_end, e_ms)

        nt = _norm(txt)
        if nt and nt == run_norm:
            run_count += 1
        else:
            flush_run()
            run_norm = nt
            run_count = 1
            run_start_ms = s_ms
            run_sample = txt
    flush_run()

    if duration_ms > 0 and segments and duration_ms - prev_end >= 15_000:
        silence_gaps.append({
            "start_ms": prev_end,
            "end_ms": duration_ms,
            "duration_ms": duration_ms - prev_end,
        })

    seg_count = len(segments)
    spk_cov = round(with_speaker * 100.0 / seg_count, 1) if seg_count else 0.0
    warnings: list[str] = []
    if repetition_warnings:
        warnings.append(f"{len(repetition_warnings)} möjlig upprepningsloop (Whisper-hallucination) upptäckt.")
    if end_after_media:
        warnings.append(f"{end_after_media} segment slutar efter inspelningens längd.")
    if non_monotonic:
        warnings.append(f"{non_monotonic} segment har ej stigande starttid.")
    if silence_gaps:
        warnings.append(f"{len(silence_gaps)} tysta avsnitt (>= 15 s) hittades.")

    return {
        "passed": len(repetition_warnings) == 0 and end_after_media == 0 and non_monotonic == 0 and seg_count > 0,
        "segment_count": seg_count,
        "word_count": word_count,
        "speaker_coverage_pct": spk_cov,
        "source_sha256_ok": len(source_sha256) == 64,
        "repetition_warnings": repetition_warnings,
        "silence_gaps": silence_gaps[:50],
        "end_after_media": end_after_media,
        "non_monotonic": non_monotonic,
        "warnings": warnings,
    }
