# -*- coding: utf-8 -*-
"""第一百七十二轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import (
    SessionStore, parse_frequency_doses_per_day,
)

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"
M = "2026-06-01T07:00:00"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _base(**kw):
    row = {"profile": "妈妈", "created_at": T, "updated_at": T}
    row.update(kw)
    return row


def _metric(rid, profile, value):
    return {
        "id": rid, "profile": profile, "metric": "weight",
        "value1": value, "value2": None, "context": "", "note": "",
        "measured_at": M, "created_at": T, "updated_at": T,
    }


# --------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，咳了两声又疼了",
        "胸痛没有了，一转眼又疼了",
        "胸痛没有了，一弯腰又疼了",
        "呼吸困难没有了，一转眼又喘了",
    ],
)
def test_recurrence_window_actions_not_symptoms(text):
    assert _red(text)["level"] == "emergency", text


@pytest.mark.parametrize(
    "text",
    ["胸痛没有了，胃病又犯了", "胸痛没有了，医生又来了"],
)
def test_recurrence_other_events_still_guarded(text):
    assert _red(text)["level"] == "none", text


# --------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "孕后期，阴道出血",
        "孕初期，阴道出血",
        "孕末期，小便后见红",
        "孕早中期，阴道出血",
    ],
)
def test_pregnancy_synonym_terms(text):
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_synonym_history():
    assert "孕产期出血" in _matches(
        "阴道出血", {"history": "孕后期"}
    )


# --------------------------------------------------------------- [3][6]
@pytest.mark.parametrize(
    "text",
    [
        "I've been off warfarin since Monday, can I take ibuprofen?",
        "I have been off warfarin since this morning. "
        "Can I take ibuprofen?",
        "I was off warfarin for a week. Can I take ibuprofen?",
    ],
)
def test_english_off_recent_forms(text):
    assert check_medication_safety(text).get("level") == "warning"


def test_english_off_long_stop_control():
    assert check_medication_safety(
        "I stopped warfarin two years ago. Can I take ibuprofen?"
    ).get("level") == "none"


# --------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    ["左腿没力气", "右手没力气", "左下肢无力", "左胳膊没力气"],
)
def test_stroke_legs_and_hands(text):
    assert "单侧肢体无力" in _matches(text), text


# --------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    ["头被玻璃划伤了", "额头被划了一道口子", "头被树枝刮伤了"],
)
def test_head_trauma_cut_wounds(text):
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"history": "长期吃华法林"}
    ), text


def test_head_trauma_cut_requires_anticoagulation():
    assert _red("头被玻璃划伤了")["level"] == "none"


# --------------------------------------------------------------- [4]
def test_merged_backup_edited_deleted_record(tmp_path):
    st = _store(tmp_path, "s172a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup = {"health_metrics": [
            _metric(1, "妈妈", 60.0), _metric(2, "爸爸", 61.0),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, profile FROM health_metrics"
        ).fetchall()
        mom = next(
            int(r["id"]) for r in rows if r["profile"] == "妈妈"
        )
        dad = next(
            int(r["id"]) for r in rows if r["profile"] == "爸爸"
        )
        st._now = lambda: T2
        st.update_metric(dad, "爸爸", "weight", 62.0, None, M, "")
        st.delete_metric(mom)
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT profile, value1 FROM health_metrics"
        ).fetchall()
        assert len(rows) == 2, [dict(r) for r in rows]
        assert any(
            r["profile"] == "妈妈" and float(r["value1"]) == 60.0
            for r in rows
        )
        assert any(
            r["profile"] == "爸爸" and float(r["value1"]) == 62.0
            for r in rows
        )
    finally:
        st.close()


# --------------------------------------------------------------- [8]
def test_duplicate_key_metric_edited_and_restored(tmp_path):
    st = _store(tmp_path, "s172b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        row = _base(
            id=1, metric="weight", value1=70.0, value2=None,
            context="", note="n0", measured_at=M,
        )
        backup = {"health_metrics": [
            copy.deepcopy(row), copy.deepcopy(row),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id FROM health_metrics ORDER BY id"
        ).fetchall()
        st._now = lambda: T2
        st.update_metric(
            int(rows[0]["id"]), "妈妈", "weight", 70.0, None, M,
            "edited",
        )
        st.delete_metric(int(rows[1]["id"]))
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT note FROM health_metrics"
        ).fetchall()
        assert len(rows) == 2, [dict(r) for r in rows]
        assert any(r["note"] == "edited" for r in rows)
    finally:
        st.close()


# --------------------------------------------------------------- [9]
def test_legacy_owned_same_day_duplicate_stripped(tmp_path):
    st = _store(tmp_path, "s172c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {
            "appointments": [
                _base(
                    id=1, title="复诊：高血压", department="", doctor="",
                    location="", scheduled_at="2026-12-20T09:00",
                    status="upcoming", note="由就诊记录 #10 自动创建",
                    owner_visit_id=10,
                ),
                _base(
                    id=2, title="复诊：高血压", department="", doctor="",
                    location="", scheduled_at="2026-12-20T09:00",
                    status="upcoming", note="由就诊记录 #10 自动创建",
                    owner_visit_id=10,
                ),
            ],
            "visit_records": [_base(
                id=10, visit_date="2026-12-01", diagnosis="高血压",
                department="", doctor="", facility="", advice="",
                prescription="", next_followup_date="2026-12-20",
                followup_appointment_id=1, followup_reminder_id=0,
                note="",
            )],
        }
        st.import_data(copy.deepcopy(backup))
        st._conn.execute(
            "UPDATE appointments SET owner_visit_id = 1,"
            " note = '由就诊记录 #1 自动创建' WHERE id = 2"
        )
        st._conn.commit()
        st.import_data(copy.deepcopy(backup))
        owned = st._conn.execute(
            "SELECT COUNT(*) AS n FROM appointments"
            " WHERE status = 'upcoming' AND owner_visit_id = 1"
        ).fetchone()[0]
        assert owned == 1
    finally:
        st.close()


# --------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日一剂，分三次服", 3.0),
        ("每日3餐后各1次", 3.0),
        ("每天三顿饭后各一次", 3.0),
        ("每日两餐后各一次", 2.0),
        ("每日一次", 1.0),
        ("每天", 1.0),
        ("每日2-3次", 2.0),
        ("必要时服用", None),
    ],
)
def test_frequency_meals_and_split_doses(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# --------------------------------------------------------------- [11]
def test_web_mixed_draft_memory_mirrors_sentinel():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "let overflowDraftProfile = UNASSIGNED_DRAFT_PROFILE;" in source
    assert "draftProfileMemory = overflowDraftProfile;" in source
    start = source.index("let overflowDraftProfile")
    block = source[
        start:source.index("draftOverflowAbandoned = false;", start)
    ]
    assert "'__mixed_draft__'" in block


# --------------------------------------------------------------- [12]
def test_metric_move_and_time_edit_reclaims(tmp_path):
    st = _store(tmp_path, "s172d")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup = {"health_metrics": [_metric(2, "妈妈", 70.0)]}
        st.import_data(copy.deepcopy(backup))
        mid = int(st._conn.execute(
            "SELECT id FROM health_metrics"
        ).fetchone()["id"])
        st._now = lambda: T2
        st.update_metric(
            mid, "爸爸", "weight", 72.0, None,
            "2026-06-01T08:15:00", "",
        )
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT profile, value1 FROM health_metrics"
        ).fetchall()
        assert len(rows) == 1, [dict(r) for r in rows]
        assert rows[0]["profile"] == "爸爸"
        assert float(rows[0]["value1"]) == 72.0
    finally:
        st.close()


# --------------------------------------------------------------- [13]
@pytest.mark.parametrize("text", ["气得脸都歪了", "笑得我嘴都歪了"])
def test_emotion_before_face_not_stroke(text):
    assert _red(text)["level"] == "none", text


def test_face_stroke_control():
    assert "口角歪斜" in _matches("脸歪了")


# --------------------------------------------------------------- [14]
def test_appointment_reminder_retargets_visit(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    store = _store(tmp_path, "s172e")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        store._now = lambda: T
        store.save_profile("妈妈", {})
        store.import_data({
            "appointments": [_base(
                id=1, title="复诊：高血压", department="", doctor="",
                location="", scheduled_at="2026-12-20T09:00",
                status="upcoming", note="由就诊记录 #10 自动创建",
                owner_visit_id=10,
            )],
            "reminders": [_base(
                id=40, title="复诊：高血压", due_at="2026-12-19",
                session_id="", note="复诊 2026-12-20", advance_days=0,
                repeat_days=0, repeat_until="", medication_id=0,
                vaccination_id=0, appointment_id=0, done=0,
            )],
            "visit_records": [
                _base(
                    id=10, visit_date="2026-12-01", diagnosis="高血压",
                    department="", doctor="", facility="", advice="",
                    prescription="", next_followup_date="2026-12-20",
                    followup_appointment_id=1, followup_reminder_id=40,
                    note="",
                ),
                _base(
                    id=11, visit_date="2026-11-01", diagnosis="高血压",
                    department="", doctor="", facility="", advice="",
                    prescription="", next_followup_date="2026-12-20",
                    followup_appointment_id=0, followup_reminder_id=40,
                    note="",
                ),
            ],
        })
        client = TestClient(api_server.app)
        appt = store.list_appointments(None, None)[0]
        resp = client.post(
            f"/api/appointments/{int(appt['id'])}/reminder"
        )
        assert resp.status_code == 200
        # 导入收尾已为「已安排复诊却无待办」的自动预约补建提醒
        # 并改指就诊链接（第一百七十五轮 [8]），按钮返回 created
        # False 也算达成目标：断言就诊链接与预约待办一致
        appointment_reminder = store._conn.execute(
            "SELECT id FROM reminders WHERE appointment_id = ?"
            " AND done = 0 ORDER BY id LIMIT 1",
            (int(appt["id"]),),
        ).fetchone()
        assert appointment_reminder is not None
        links = store._conn.execute(
            "SELECT id, followup_reminder_id FROM visit_records"
            " ORDER BY id"
        ).fetchall()
        assert int(links[0]["followup_reminder_id"]) == int(
            appointment_reminder["id"]
        )
        assert int(links[1]["followup_reminder_id"]) == 1
    finally:
        store.close()


# --------------------------------------------------------------- [15]
def test_web_open_failure_keeps_inflight_marker():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    open_start = source.index("async function openSession(")
    catch_start = source.index("  } catch (err) {", open_start)
    catch_block = source[
        catch_start:source.index(
            "    if (seq !== openSessionSeq || busy) return false;",
            catch_start,
        )
    ]
    assert "INFLIGHT_READ_DRAFT_KEY" not in catch_block
