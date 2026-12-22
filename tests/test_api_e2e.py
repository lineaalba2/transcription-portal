import array
import io
import math
import shutil
import sys
import uuid
import wave
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from tp_app.config import Settings
from tp_app.main import create_app


def _make_valid_wav_bytes(dur_s: float = 2.0) -> bytes:
    sr = 16000
    n = int(sr * dur_s)
    samples = array.array("h", (int(8000 * math.sin(2 * math.pi * 440 * i / sr)) for i in range(n)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _make_app(tmp_path: Path):
    storage = tmp_path / "storage"
    storage.mkdir()
    cfg = Settings(
        env="development",
        base_url="http://testserver",
        database_url=f"sqlite:///{tmp_path / 'e2e.db'}",
        storage_dir=storage,
        session_secret="test-secret-012345678901234567890123456789",
        worker_token="test-worker-012345678901234567890123456789",
        dev_auth=True,
        entra_tenant_id="",
        entra_client_id="",
        entra_client_secret="",
        entra_allowed_group_id="",
        use_x_accel_redirect=False,
        x_accel_prefix="/internal-audio",
        local_ai_base_url="",
        local_ai_token="",
        local_ai_model="",
        max_upload_bytes=1024 * 1024 * 100,
        cookie_secure=False,
        seed_demo_on_startup=False,
    )
    return create_app(cfg)


def test_chunked_upload_worker_pipeline_qc_search_and_exports(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        r = client.post("/api/auth/dev-login", json={"user_id": "dev-owner"})
        assert r.status_code == 200
        hdrs = {"X-CSRF-Token": r.json()["csrf_token"]}
        whdrs = {"Authorization": "Bearer test-worker-012345678901234567890123456789"}

        # 1. Skapa ärende med initial_prompt och språk
        c_res = client.post(
            "/api/cases",
            headers=hdrs,
            json={"title": "Mål T 111-26", "case_number": "T 111-26", "court": "Kalmar tingsrätt", "language": "sv", "initial_prompt": "ABT 06, fördelningsbrunn"},
        )
        assert c_res.status_code == 200
        case_id = c_res.json()["case"]["id"]

        # 2. Chunked uppladdning av giltig WAV-fil (2 delar) + status-endpoint för återupptagning
        valid_audio = _make_valid_wav_bytes(3.0)
        chunk_size = 65536
        init = client.post(
            f"/api/cases/{case_id}/uploads",
            headers=hdrs,
            json={"filename": "TRKLMR_T111-26_1.Anna-Test_Vittne_Inspelning-1_12345.wav", "total_size": len(valid_audio), "chunk_size": chunk_size},
        )
        assert init.status_code == 200
        up_id = init.json()["upload_id"]
        rec_id = init.json()["recording_id"]

        for idx in range(init.json()["total_chunks"]):
            chunk = valid_audio[idx * chunk_size : (idx + 1) * chunk_size]
            pr = client.put(f"/api/uploads/{up_id}/chunks/{idx}", headers=hdrs, content=chunk)
            assert pr.status_code == 200

        st = client.get(f"/api/uploads/{up_id}")
        assert st.status_code == 200
        assert len(st.json()["received_chunks"]) == init.json()["total_chunks"]

        comp = client.post(f"/api/uploads/{up_id}/complete", headers=hdrs)
        assert comp.status_code == 200
        sha64 = comp.json()["source_sha256"]
        assert len(sha64) == 64

        # 3. Sandlådad worker plockar jobb (inkl. initial_prompt & language) och slutför
        claimed = client.post("/internal/jobs/claim", headers=whdrs, json={"worker_id": "test-w1"})
        assert claimed.status_code == 200
        job = claimed.json()["job"]
        assert job["recording_id"] == rec_id
        assert job["initial_prompt"] == "ABT 06, fördelningsbrunn"
        assert job["language"] == "sv"

        prog = client.post(
            f"/internal/jobs/{job['job_id']}/progress",
            headers=whdrs,
            json={"worker_id": "test-w1", "stage": "transcribing", "progress_pct": 50, "progress_label": "Transkriberar…"},
        )
        assert prog.status_code == 200

        done = client.post(
            f"/internal/jobs/{job['job_id']}/complete",
            headers=whdrs,
            json={
                "worker_id": "test-w1",
                "playback_relpath": job["original_relpath"],
                "duration_ms": 35000,
                "model": "KBLab/kb-whisper-large",
                "engine": "faster-whisper",
                "speakers": [{"id": "d1", "name": "Talare 1", "role": "Vittne", "color_idx": 0, "source": "diarization"}],
                "segments": [
                    {"start_ms": 0, "end_ms": 5000, "text": "Ja, alltså, det ska ju inte vara någon fördelningsbrunn.", "speaker_id": "d1"},
                    {"start_ms": 24000, "end_ms": 30000, "text": "Nej, precis så var det väl.", "speaker_id": "d1"},
                ],
            },
        )
        assert done.status_code == 200
        assert done.json()["segment_count"] == 2
        # QC ska ha fångat 19s tystnadsgap mellan 5s och 24s
        assert len(done.json()["qc"]["silence_gaps"]) == 1

        # En sen duplicate-completion får INTE skriva över ett slutfört jobb (409)
        dup_done = client.post(
            f"/internal/jobs/{job['job_id']}/complete",
            headers=whdrs,
            json={
                "worker_id": "test-w1",
                "playback_relpath": job["original_relpath"],
                "duration_ms": 35000,
                "model": "KBLab/kb-whisper-large",
                "engine": "faster-whisper",
                "speakers": [],
                "segments": [{"start_ms": 0, "end_ms": 1000, "text": "överskrivning"}],
            },
        )
        assert dup_done.status_code == 409

        # 4. Sök i alla förhör + metadata-redigering + legal hold-spärr mot arkivering
        srch = client.get(f"/api/cases/{case_id}/search", params={"q": '"fördelningsbrunn"'})
        assert srch.status_code == 200
        assert srch.json()["total"] == 1

        upd_case = client.patch(f"/api/cases/{case_id}", headers=hdrs, json={"legal_hold": True})
        assert upd_case.status_code == 200
        assert client.delete(f"/api/recordings/{rec_id}", headers=hdrs).status_code == 409

        # 5. HTTP 206 Partial Content ljudströmning + ?download=1
        audio_resp = client.get(f"/api/recordings/{rec_id}/audio", headers={"Range": "bytes=0-1023"})
        assert audio_resp.status_code == 206
        assert len(audio_resp.content) == 1024
        dl_resp = client.get(f"/api/recordings/{rec_id}/audio?download=1")
        assert dl_resp.status_code == 200
        assert "attachment;" in dl_resp.headers["content-disposition"]

        # 6. Exportera A4 DOCX (full 64-char SHA-256 + Förhörsperson + roll), TXT, 10s-TXT, SRT, JSON (original_text)
        docx_resp = client.get(f"/api/recordings/{rec_id}/export/docx")
        assert docx_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(docx_resp.content)) as zf:
            assert zf.testzip() is None
            xml_txt = zf.read("word/document.xml").decode("utf-8")
            assert 'w:w="11906" w:h="16838"' in xml_txt
            assert sha64 in xml_txt
            assert "Förhörsperson: Anna Test (Vittne)" in xml_txt
            assert "Anna Test (Vittne)" in xml_txt
            assert "fördelningsbrunn" in xml_txt

        assert "Anna Test (Vittne)" in client.get(f"/api/recordings/{rec_id}/export/txt").text
        assert "[00:00:00]" in client.get(f"/api/recordings/{rec_id}/export/txt10s").text
        assert "00:00:00,000 --> 00:00:05,000" in client.get(f"/api/recordings/{rec_id}/export/srt").text
        js = client.get(f"/api/recordings/{rec_id}/export/json").json()
        assert js["schema_version"] == 2
        assert js["segments"][0]["original_text"].startswith("Ja, alltså")


def test_worker_ffmpeg_playback_m4a_with_ipod_muxer(tmp_path: Path):
    if not shutil.which("ffmpeg"):
        return
    worker_dir = str(Path(__file__).resolve().parents[1] / "worker")
    if worker_dir not in sys.path:
        sys.path.insert(0, worker_dir)
    from run_worker import _make_playback_m4a

    src = tmp_path / "sample.wav"
    dst = tmp_path / "playback.m4a"
    src.write_bytes(_make_valid_wav_bytes(1.5))
    dur_ms = _make_playback_m4a(src, dst)
    assert dst.is_file() and dst.stat().st_size > 100
    assert 1000 <= dur_ms <= 2200


def test_realtime_broker_subscribe_publish_and_revoke():
    from tp_app.realtime import RealtimeBroker

    broker = RealtimeBroker()
    sub = broker.subscribe("rec-1", "case-1", "user-a")
    broker.publish_recording_event("rec-1", "op", {"rev": 1}, event_id="1")
    msg = sub.queue.get_nowait()
    assert msg is not None and msg["event"] == "op" and msg["id"] == "1"
    broker.revoke_user_on_case("case-1", "user-a")
    assert sub.queue.get_nowait() is None
    broker.unsubscribe(sub)


def test_cancel_transcription_stops_worker_and_allows_retry(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        r_login = client.post("/api/auth/dev-login", json={"user_id": "dev-owner"})
        assert r_login.status_code == 200
        csrf = r_login.json()["csrf_token"]
        hdrs = {"X-CSRF-Token": csrf}

        case_id = client.post("/api/cases", json={"title": "Cancel Test"}, headers=hdrs).json()["case"]["id"]
        wav = _make_valid_wav_bytes(1.0)
        up = client.post(
            f"/api/cases/{case_id}/uploads",
            json={"filename": "avbryt_test.wav", "total_size": len(wav), "chunk_size": 65536},
            headers=hdrs,
        ).json()
        assert client.put(f"/api/uploads/{up['upload_id']}/chunks/0", content=wav, headers=hdrs).status_code == 200
        comp = client.post(f"/api/uploads/{up['upload_id']}/complete", headers=hdrs).json()
        rec_id = comp["recording_id"]

        wh = {"Authorization": "Bearer test-worker-012345678901234567890123456789"}
        claimed = client.post("/internal/jobs/claim", json={"worker_id": "w1"}, headers=wh).json()["job"]
        assert claimed is not None

        # Användaren avbryter transkriberingen
        r_cancel = client.post(f"/api/recordings/{rec_id}/cancel", headers=hdrs)
        assert r_cancel.status_code == 200

        # Workern nekas på progress (409) så den slutar direkt
        r_prog = client.post(
            f"/internal/jobs/{claimed['job_id']}/progress",
            json={"worker_id": "w1", "stage": "transcribing", "progress_pct": 50, "progress_label": "Halvvägs"},
            headers=wh,
        )
        assert r_prog.status_code == 409

        snap = client.get(f"/api/recordings/{rec_id}/snapshot").json()
        assert snap["recording"]["status"] == "failed"
        assert snap["recording"]["progress_label"] == "Avbruten"

        # Kan startas om igen
        r_retry = client.post(f"/api/recordings/{rec_id}/retry", headers=hdrs)
        assert r_retry.status_code == 200


def test_local_ai_speaker_identification_filters_low_confidence_and_duplicates(tmp_path: Path, monkeypatch):
    import asyncio
    import json
    import httpx
    from tp_app.ai_enrich import identify_speakers_with_local_ai
    from tp_app.config import Settings

    fake_payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "speakers": [
                                {"id": "s1", "name": "Ordförande", "role": "Ordförande", "confidence": "high", "evidence": "Vi sätter igång en inspelning"},
                                {"id": "s2", "name": "Advokat Jean-Louis", "role": "Ombud", "confidence": "high", "evidence": "Lämnar ordet till advokat Jean-Louis"},
                                {"id": "s3", "name": "Anna Test", "role": "Vittne", "confidence": "high", "evidence": "Filnamn + svarar på frågor"},
                                {"id": "s4", "name": "Kanske Kalle", "role": "", "confidence": "low", "evidence": "Osäker"},
                                {"id": "s5", "name": "Ordförande", "role": "", "confidence": "high", "evidence": "Dubblett ska ignoreras"},
                                {"id": "fake-id", "name": "Okänd", "role": "", "confidence": "high", "evidence": "Ogiltigt id"},
                            ]
                        }
                    )
                }
            }
        ]
    }

    class _FakeResp:
        status_code = 200

        def json(self):
            return fake_payload

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    cfg = Settings(
        env="test",
        base_url="https://www.foynet.se/transkribering",
        database_url=f"sqlite:///{tmp_path / 'id.db'}",
        storage_dir=tmp_path / "storage",
        session_secret="a" * 40,
        worker_token="b" * 40,
        dev_auth=False,
        entra_tenant_id="",
        entra_client_id="",
        entra_client_secret="",
        entra_allowed_group_id="",
        use_x_accel_redirect=False,
        x_accel_prefix="/internal-audio",
        local_ai_base_url="http://foyflow-local-ai-proxy:8080/local-ai/v1",
        local_ai_token="local-secret-token",
        local_ai_model="foyen-local-ai",
        max_upload_bytes=1024 * 1024,
        cookie_secure=True,
        seed_demo_on_startup=False,
    )
    speakers = [
        {"id": "s1", "name": "Talare 1", "role": ""},
        {"id": "s2", "name": "Talare 2", "role": ""},
        {"id": "s3", "name": "Talare 3", "role": ""},
        {"id": "s4", "name": "Talare 4", "role": ""},
        {"id": "s5", "name": "Talare 5", "role": ""},
    ]
    segments = [
        {"id": "seg1", "start_ms": 1000, "end_ms": 5000, "speaker_id": "s1", "text": "Vi sätter igång en inspelning. Lämnar ordet till advokat Jean-Louis."},
        {"id": "seg2", "start_ms": 6000, "end_ms": 12000, "speaker_id": "s2", "text": "Tack. Kan du berätta kort om din roll?"},
        {"id": "seg3", "start_ms": 13000, "end_ms": 20000, "speaker_id": "s3", "text": "Ja, jag är vittne i det här målet."},
    ]
    res = asyncio.run(
        identify_speakers_with_local_ai(
            cfg,
            title="Anna Test – Vittne",
            person="Anna Test",
            role="Vittne",
            original_filename="TR_Anna-Test_Vittne.webm",
            speakers=speakers,
            segments=segments,
        )
    )
    assert [r["id"] for r in res] == ["s1", "s2", "s3"]
    assert res[0]["name"] == "Ordförande"
    assert res[1]["name"] == "Advokat Jean-Louis"
    assert res[2]["name"] == "Anna Test"


def test_heuristic_speaker_identification_works_even_without_llm():
    from tp_app.ai_enrich import identify_speakers_heuristically

    # Fall 1: Daniel Carman-mönster (ombud tilltalar förhörspersonen vid namn, inget ordförande-intro)
    spks1 = [
        {"id": "a", "name": "Talare 1", "role": ""},
        {"id": "b", "name": "Talare 2", "role": ""},
        {"id": "c", "name": "Talare 3", "role": ""},
    ]
    segs1 = [
        {"id": "1", "start_ms": 4000, "end_ms": 6000, "speaker_id": "a", "text": "Ja,"},
        {"id": "2", "start_ms": 8000, "end_ms": 18000, "speaker_id": "b", "text": "Daniel. Nu är det dags för partsförhöret här. Vad är det för verksamhet?"},
        {"id": "3", "start_ms": 19000, "end_ms": 60000, "speaker_id": "c", "text": "Det kom egentligen till för att vi planerade att bygga en fastighet."},
        {"id": "4", "start_ms": 61000, "end_ms": 72000, "speaker_id": "b", "text": "Vad var då syftet med byggnaden?"},
        {"id": "5", "start_ms": 73000, "end_ms": 140000, "speaker_id": "c", "text": "Vi har legat på samma adress länge."},
    ]
    r1 = identify_speakers_heuristically(person="Daniel Carman", role="Ställföreträdare", speakers=spks1, segments=segs1)
    by_id1 = {x["id"]: x for x in r1}
    assert by_id1["c"]["name"] == "Daniel Carman"
    assert by_id1["c"]["role"] == "Ställföreträdare"
    assert by_id1["b"]["name"] == "Ombud"
    assert "a" not in by_id1

    # Fall 2: Alexander Juhlin-mönster (ordförande lämnar ordet till namngivet ombud)
    spks2 = [
        {"id": "x1", "name": "Talare 1", "role": ""},
        {"id": "x2", "name": "Talare 2", "role": ""},
        {"id": "x3", "name": "Talare 3", "role": ""},
    ]
    segs2 = [
        {"id": "1", "start_ms": 1000, "end_ms": 5000, "speaker_id": "x1", "text": "Vi sätter igång en inspelning av förhöret. Lämnar ordet till advokat Jean-Louis."},
        {"id": "2", "start_ms": 6000, "end_ms": 16000, "speaker_id": "x2", "text": "Varsågod. Kan du berätta lite kort om din bakgrund?"},
        {"id": "3", "start_ms": 17000, "end_ms": 95000, "speaker_id": "x3", "text": "Vi har funnits sedan 2010 och jobbar med industriella fastigheter."},
    ]
    r2 = identify_speakers_heuristically(person="Alexander Juhlin", role="Ställföreträdare", speakers=spks2, segments=segs2)
    by_id2 = {x["id"]: x for x in r2}
    assert by_id2["x1"]["name"] == "Ordförande"
    assert by_id2["x2"]["name"] == "Advokat Jean-Louis"
    assert by_id2["x3"]["name"] == "Alexander Juhlin"


def test_sentence_level_diarization_keeps_short_varsagod_on_chair():
    worker_dir = str(Path(__file__).resolve().parents[1] / "worker")
    if worker_dir not in sys.path:
        sys.path.insert(0, worker_dir)
    from run_worker import _split_words_to_segments

    raw_segments = [
        {
            "start": 1.0,
            "end": 12.0,
            "text": "Lämnar ordet till advokat Jean-Louis. Varsågod. Jag tänkte först fråga lite om din roll.",
            "words": [
                {"start": 1.0, "end": 1.6, "word": " Lämnar"},
                {"start": 1.6, "end": 2.2, "word": " ordet"},
                {"start": 2.2, "end": 2.6, "word": " till"},
                {"start": 2.6, "end": 3.4, "word": " advokat"},
                {"start": 3.4, "end": 4.4, "word": " Jean-Louis."},
                {"start": 5.8, "end": 6.5, "word": " Varsågod."},
                {"start": 6.8, "end": 7.2, "word": " Jag"},
                {"start": 7.2, "end": 7.8, "word": " tänkte"},
                {"start": 7.8, "end": 8.4, "word": " först"},
                {"start": 8.4, "end": 9.1, "word": " fråga"},
                {"start": 9.1, "end": 9.6, "word": " lite"},
                {"start": 9.6, "end": 10.0, "word": " om"},
                {"start": 10.0, "end": 10.5, "word": " din"},
                {"start": 10.5, "end": 11.2, "word": " roll."},
            ],
        }
    ]
    intervals = [
        {"start_ms": 1000, "end_ms": 6600, "spk": 0},   # Ordförande inkl. "Varsågod."
        {"start_ms": 6700, "end_ms": 12000, "spk": 1},  # Advokat Jean-Louis
    ]
    segs, spks = _split_words_to_segments(raw_segments, 12000, intervals)
    assert len(spks) == 2
    assert len(segs) == 3
    assert segs[0]["speaker_id"] == "diar-1"
    assert segs[1]["speaker_id"] == "diar-1" and segs[1]["text"] == "Varsågod."
    assert segs[2]["speaker_id"] == "diar-2" and segs[2]["text"].startswith("Jag tänkte först fråga")


def test_diarization_never_splits_mid_sentence_before_lowercase_word():
    worker_dir = str(Path(__file__).resolve().parents[1] / "worker")
    if worker_dir not in sys.path:
        sys.path.insert(0, worker_dir)
    from run_worker import _split_words_to_segments

    raw_segments = [
        {
            "start": 30.0,
            "end": 36.0,
            "text": "Er dialog i entreprenaden? Till att börja med, FLVVS är en entreprenör.",
            "words": [
                {"start": 30.0, "end": 30.3, "word": " Er"},
                {"start": 30.3, "end": 30.9, "word": " dialog"},
                {"start": 30.9, "end": 31.1, "word": " i"},
                {"start": 31.3, "end": 32.0, "word": " entreprenaden?"},
                {"start": 32.3, "end": 32.6, "word": " Till"},
                {"start": 32.6, "end": 32.8, "word": " att"},
                {"start": 32.8, "end": 33.2, "word": " börja"},
                {"start": 33.2, "end": 33.5, "word": " med,"},
                {"start": 33.6, "end": 34.4, "word": " FLVVS"},
                {"start": 34.4, "end": 34.6, "word": " är"},
                {"start": 34.6, "end": 34.8, "word": " en"},
                {"start": 34.8, "end": 35.6, "word": " entreprenör."},
            ],
        }
    ]
    # Pyannote lägger talarbytet 0,2 s för tidigt (mitt över sista ordet "entreprenaden?")
    intervals = [
        {"start_ms": 30000, "end_ms": 31400, "spk": 0},  # Ombud
        {"start_ms": 31400, "end_ms": 36000, "spk": 1},  # Daniel Carman
    ]
    segs, spks = _split_words_to_segments(raw_segments, 36000, intervals)
    assert len(spks) == 2
    assert len(segs) == 2
    assert segs[0]["speaker_id"] == "diar-1"
    assert segs[0]["text"] == "Er dialog i entreprenaden?"
    assert segs[1]["speaker_id"] == "diar-2"
    assert segs[1]["text"].startswith("Till att börja med")
