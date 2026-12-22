import sqlite3
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tp_app.config import Settings
from tp_app.main import create_app


def _make_app(tmp_path: Path):
    storage = tmp_path / "storage"
    storage.mkdir()
    cfg = Settings(
        env="development",
        base_url="http://testserver",
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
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
        seed_demo_on_startup=True,
    )
    return create_app(cfg)


def _login(client: TestClient, user_id: str) -> dict[str, str]:
    r = client.post("/api/auth/dev-login", json={"user_id": user_id})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def _get_demo_rec_id(client: TestClient) -> str:
    cases = client.get("/api/cases").json()["cases"]
    cid = cases[0]["id"]
    recs = client.get(f"/api/cases/{cid}").json()["recordings"]
    return recs[0]["id"]


def test_concurrent_split_vs_edit_conflict_and_idempotency(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own, TestClient(app) as c_ed:
        h_own = _login(c_own, "dev-owner")
        h_ed = _login(c_ed, "dev-editor")
        rec_id = _get_demo_rec_id(c_own)

        snap = c_own.get(f"/api/recordings/{rec_id}/snapshot").json()
        seg0 = snap["segments"][0]

        op_id = str(uuid.uuid4())
        r1 = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "split_segment", "client_op_id": op_id, "payload": {"segment_id": seg0["id"], "expected_rev": seg0["seg_rev"], "cursor_pos": 15}},
        )
        assert r1.status_code == 200
        r1_dup = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "split_segment", "client_op_id": op_id, "payload": {"segment_id": seg0["id"], "expected_rev": seg0["seg_rev"], "cursor_pos": 15}},
        )
        assert r1_dup.status_code == 200
        assert r1_dup.json()["rev"] == r1.json()["rev"]

        # Kollega försöker spara med gammal seg_rev -> 409 Conflict
        r2 = c_ed.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_ed,
            json={"op_type": "edit_text", "client_op_id": str(uuid.uuid4()), "payload": {"segment_id": seg0["id"], "expected_rev": seg0["seg_rev"], "text": "Annan text"}},
        )
        assert r2.status_code == 409
        assert r2.json()["detail"]["code"] == "STALE_SEGMENT"


def test_replace_all_skips_leased_segment_and_compensating_undo(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own, TestClient(app) as c_ed:
        h_own = _login(c_own, "dev-owner")
        h_ed = _login(c_ed, "dev-editor")
        rec_id = _get_demo_rec_id(c_own)
        snap = c_own.get(f"/api/recordings/{rec_id}/snapshot").json()
        seg1 = snap["segments"][1]

        lr = c_ed.post(f"/api/recordings/{rec_id}/leases", headers=h_ed, json={"segment_id": seg1["id"]})
        assert lr.status_code == 200

        rr = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "replace_all", "client_op_id": str(uuid.uuid4()), "payload": {"find": "projektet", "replace": "PROJEKTET", "all": True}},
        )
        assert rr.status_code == 200
        assert rr.json()["replaced_count"] == 0
        assert len(rr.json()["skipped_segments"]) == 1
        assert "Karin Holm" in rr.json()["skipped_segments"][0]["locked_by"]

        c_ed.delete(f"/api/recordings/{rec_id}/leases/{seg1['id']}", headers=h_ed)
        rr2 = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "replace_all", "client_op_id": str(uuid.uuid4()), "payload": {"find": "Kvartereteken", "replace": "Kvarteret Eken", "all": True}},
        )
        assert rr2.status_code == 200
        assert rr2.json()["replaced_count"] == 1

        ur = c_own.post(f"/api/recordings/{rec_id}/ops", headers=h_own, json={"op_type": "undo", "client_op_id": str(uuid.uuid4()), "payload": {}})
        assert ur.status_code == 200
        assert ur.json()["op_type"] == "undo"
        assert ur.json()["rev"] == rr2.json()["rev"] + 1

        snap2 = c_own.get(f"/api/recordings/{rec_id}/snapshot").json()
        restored = next(s for s in snap2["segments"] if s["id"] == seg1["id"])
        assert "Kvartereteken" in restored["text"]
        assert restored["edited"] is False

        with pytest.raises(sqlite3.IntegrityError):
            with app.state.db.transaction(write=True) as cur:
                cur.execute("DELETE FROM transcript_events")


def test_undo_never_jams_after_add_speaker_review_status_or_accept_all(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own:
        h_own = _login(c_own, "dev-owner")
        rec_id = _get_demo_rec_id(c_own)

        # 1. Godkänn alla förslag -> ångra -> båda förslagen tillbaka till pending
        r_all = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "accept_all_suggestions", "client_op_id": str(uuid.uuid4()), "payload": {}},
        )
        assert r_all.status_code == 200
        assert r_all.json()["accepted_count"] == 2
        snap_mid = c_own.get(f"/api/recordings/{rec_id}/snapshot").json()
        assert all(s["status"] == "accepted" for s in snap_mid["suggestions"])

        u1 = c_own.post(f"/api/recordings/{rec_id}/ops", headers=h_own, json={"op_type": "undo", "client_op_id": str(uuid.uuid4()), "payload": {}})
        assert u1.status_code == 200
        snap_after_u1 = c_own.get(f"/api/recordings/{rec_id}/snapshot").json()
        assert all(s["status"] == "pending" for s in snap_after_u1["suggestions"])

        # 2. Ändra granskningsstatus -> ångra -> tillbaka till unreviewed
        r_rs = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "set_review_status", "client_op_id": str(uuid.uuid4()), "payload": {"state": "reviewed"}},
        )
        assert r_rs.status_code == 200
        u2 = c_own.post(f"/api/recordings/{rec_id}/ops", headers=h_own, json={"op_type": "undo", "client_op_id": str(uuid.uuid4()), "payload": {}})
        assert u2.status_code == 200
        assert c_own.get(f"/api/recordings/{rec_id}/snapshot").json()["recording"]["review_status"]["state"] == "unreviewed"

        # 3. Lägg till ny talare -> ångra -> talaren tas bort rent utan 400-låsning
        r_sp = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "add_speaker", "client_op_id": str(uuid.uuid4()), "payload": {"name": "Svarandeombud", "role": ""}},
        )
        assert r_sp.status_code == 200
        u3 = c_own.post(f"/api/recordings/{rec_id}/ops", headers=h_own, json={"op_type": "undo", "client_op_id": str(uuid.uuid4()), "payload": {}})
        assert u3.status_code == 200
        names = [s["name"] for s in c_own.get(f"/api/recordings/{rec_id}/snapshot").json()["speakers"]]
        assert "Svarandeombud" not in names


def test_merge_speakers_and_stale_assign_conflict(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own:
        h_own = _login(c_own, "dev-owner")
        rec_id = _get_demo_rec_id(c_own)
        snap = c_own.get(f"/api/recordings/{rec_id}/snapshot").json()
        sp0, sp1 = snap["speakers"][0], snap["speakers"][1]
        seg0 = snap["segments"][0]

        mr = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "merge_speakers", "client_op_id": str(uuid.uuid4()), "payload": {"source_speaker_id": sp0["id"], "target_speaker_id": sp1["id"]}},
        )
        assert mr.status_code == 200

        ar = c_own.post(
            f"/api/recordings/{rec_id}/ops",
            headers=h_own,
            json={"op_type": "assign_speaker", "client_op_id": str(uuid.uuid4()), "payload": {"segment_ids": [seg0["id"]], "speaker_id": sp0["id"]}},
        )
        assert ar.status_code == 409
        assert ar.json()["detail"]["code"] == "SPEAKER_MERGED"


def test_multistep_undo_and_redo_roundtrip_and_branching(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own, TestClient(app) as c_ed:
        h_own = _login(c_own, "dev-owner")
        h_ed = _login(c_ed, "dev-editor")
        rec_id = _get_demo_rec_id(c_own)

        def snap():
            return c_own.get(f"/api/recordings/{rec_id}/snapshot").json()

        def op(client, hdrs, op_type, payload):
            return client.post(
                f"/api/recordings/{rec_id}/ops",
                headers=hdrs,
                json={"op_type": op_type, "client_op_id": str(uuid.uuid4()), "payload": payload},
            )

        s0 = snap()
        assert s0["undo_redo"]["can_undo"] is False
        assert s0["undo_redo"]["can_redo"] is False
        seg0 = s0["segments"][0]
        seg1 = s0["segments"][1]
        sp0 = s0["speakers"][0]
        orig_seg0_text = seg0["text"]
        orig_sp0_name = sp0["name"]
        orig_seg_count = len(s0["segments"])

        # Steg 1: Redigera text
        r1 = op(c_own, h_own, "edit_text", {"segment_id": seg0["id"], "expected_rev": seg0["seg_rev"], "text": "Första ändringen."})
        assert r1.status_code == 200
        # Steg 2: Döp om talare
        r2 = op(c_own, h_own, "rename_speaker", {"speaker_id": sp0["id"], "expected_speaker_rev": sp0["speaker_rev"], "name": "Rådman Ekström"})
        assert r2.status_code == 200
        # Steg 3: Dela stycke
        s_mid = snap()
        cur_seg1 = next(s for s in s_mid["segments"] if s["id"] == seg1["id"])
        r3 = op(c_own, h_own, "split_segment", {"segment_id": cur_seg1["id"], "expected_rev": cur_seg1["seg_rev"], "cursor_pos": 15})
        assert r3.status_code == 200
        # Steg 4: Lägg till ny talare + byt talare på seg0
        r4 = op(c_own, h_own, "add_speaker", {"name": "Svarandeombud", "role": "Ombud"})
        assert r4.status_code == 200
        new_sp_id = r4.json()["after"]["speaker"]["id"]
        r5 = op(c_own, h_own, "assign_speaker", {"segment_ids": [seg0["id"]], "speaker_id": new_sp_id})
        assert r5.status_code == 200
        # Steg 6: Granskningsstatus
        r6 = op(c_own, h_own, "set_review_status", {"state": "reviewed"})
        assert r6.status_code == 200

        s_full = snap()
        assert s_full["undo_redo"]["undo_count"] == 6
        assert s_full["undo_redo"]["redo_count"] == 0
        assert len(s_full["segments"]) == orig_seg_count + 1
        assert s_full["recording"]["review_status"]["state"] == "reviewed"

        # Ångra ALLA 6 steg ett i taget
        for step in range(6):
            ru = op(c_own, h_own, "undo", {})
            assert ru.status_code == 200, f"undo step {step} failed: {ru.text}"

        s_undone = snap()
        assert s_undone["undo_redo"]["can_undo"] is False
        assert s_undone["undo_redo"]["undo_count"] == 0
        assert s_undone["undo_redo"]["can_redo"] is True
        assert s_undone["undo_redo"]["redo_count"] == 6
        assert next(s for s in s_undone["segments"] if s["id"] == seg0["id"])["text"] == orig_seg0_text
        assert next(sp for sp in s_undone["speakers"] if sp["id"] == sp0["id"])["name"] == orig_sp0_name
        assert len(s_undone["segments"]) == orig_seg_count
        assert all(sp["id"] != new_sp_id for sp in s_undone["speakers"])
        assert s_undone["recording"]["review_status"]["state"] == "unreviewed"

        # Gör om ALLA 6 steg ett i taget
        for step in range(6):
            rr = op(c_own, h_own, "redo", {})
            assert rr.status_code == 200, f"redo step {step} failed: {rr.text}"

        s_redone = snap()
        assert s_redone["undo_redo"]["can_undo"] is True
        assert s_redone["undo_redo"]["undo_count"] == 6
        assert s_redone["undo_redo"]["can_redo"] is False
        assert s_redone["undo_redo"]["redo_count"] == 0
        assert next(s for s in s_redone["segments"] if s["id"] == seg0["id"])["text"] == "Första ändringen."
        assert next(s for s in s_redone["segments"] if s["id"] == seg0["id"])["speaker_id"] == new_sp_id
        assert next(sp for sp in s_redone["speakers"] if sp["id"] == sp0["id"])["name"] == "Rådman Ekström"
        assert len(s_redone["segments"]) == orig_seg_count + 1
        assert s_redone["recording"]["review_status"]["state"] == "reviewed"

        # Ångra 2 steg på nytt (ångrar redo-händelser!), gör sen en ny ändring -> rensar redo-stacken
        assert op(c_own, h_own, "undo", {}).status_code == 200  # ångrar review_status
        assert op(c_own, h_own, "undo", {}).status_code == 200  # ångrar assign_speaker
        s_branch_pre = snap()
        assert s_branch_pre["undo_redo"]["undo_count"] == 4
        assert s_branch_pre["undo_redo"]["redo_count"] == 2

        cur_seg0 = next(s for s in s_branch_pre["segments"] if s["id"] == seg0["id"])
        assert op(c_own, h_own, "edit_text", {"segment_id": seg0["id"], "expected_rev": cur_seg0["seg_rev"], "text": "Ny gren."}).status_code == 200
        s_branch_post = snap()
        assert s_branch_post["undo_redo"]["can_redo"] is False
        assert s_branch_post["undo_redo"]["redo_count"] == 0
        assert s_branch_post["undo_redo"]["undo_count"] == 5

        # Konfliktskydd vid Gör om: ångra "Ny gren.", låt kollega ändra samma segment -> redo ska ge 409 REDO_CONFLICT
        assert op(c_own, h_own, "undo", {}).status_code == 200
        cur_seg0_after_undo = next(s for s in snap()["segments"] if s["id"] == seg0["id"])
        assert op(c_ed, h_ed, "edit_text", {"segment_id": seg0["id"], "expected_rev": cur_seg0_after_undo["seg_rev"], "text": "Kollegans text."}).status_code == 200
        rc = op(c_own, h_own, "redo", {})
        assert rc.status_code == 409
        assert rc.json()["detail"]["code"] == "REDO_CONFLICT"


def test_merge_and_delete_undo_redo_roundtrip(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as c_own:
        h_own = _login(c_own, "dev-owner")
        rec_id = _get_demo_rec_id(c_own)

        def snap():
            return c_own.get(f"/api/recordings/{rec_id}/snapshot").json()

        def op(op_type, payload):
            return c_own.post(
                f"/api/recordings/{rec_id}/ops",
                headers=h_own,
                json={"op_type": op_type, "client_op_id": str(uuid.uuid4()), "payload": payload},
            )

        s0 = snap()
        orig_count = len(s0["segments"])
        a, b = s0["segments"][0], s0["segments"][1]

        # Slå ihop A + B -> Ångra -> Gör om -> Ångra
        assert op("merge_segments", {"segment_a_id": a["id"], "expected_rev_a": a["seg_rev"], "segment_b_id": b["id"], "expected_rev_b": b["seg_rev"]}).status_code == 200
        assert len(snap()["segments"]) == orig_count - 1
        assert op("undo", {}).status_code == 200
        assert len(snap()["segments"]) == orig_count
        assert op("redo", {}).status_code == 200
        assert len(snap()["segments"]) == orig_count - 1
        assert op("undo", {}).status_code == 200
        assert len(snap()["segments"]) == orig_count

        # Ta bort B -> Ångra -> Gör om
        cur_b = next(s for s in snap()["segments"] if s["id"] == b["id"])
        assert op("delete_segment", {"segment_id": cur_b["id"], "expected_rev": cur_b["seg_rev"]}).status_code == 200
        assert len(snap()["segments"]) == orig_count - 1
        assert op("undo", {}).status_code == 200
        assert len(snap()["segments"]) == orig_count
        assert op("redo", {}).status_code == 200
        assert len(snap()["segments"]) == orig_count - 1
