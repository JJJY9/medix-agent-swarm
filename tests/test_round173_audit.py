# -*- coding: utf-8 -*-
"""第一百七十三轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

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


def _metric(rid, value):
    return {
        "id": rid, "profile": "妈妈", "metric": "weight",
        "value1": value, "value2": None, "context": "", "note": "",
        "measured_at": M, "created_at": T, "updated_at": T,
    }


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "头被玻璃划出血了",
        "头被玻璃划得流血了",
        "头被玻璃划得全是血",
        "额头被铁丝割出血了",
        "树枝把额头划出血了",
        "额头划伤了",
    ],
)
def test_head_trauma_cut_bleeding_forms(text):
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"history": "长期吃华法林"}
    ), text


def test_head_trauma_cut_controls():
    assert _red("头被玻璃划出血了")["level"] == "none"
    assert "抗凝治疗期间头部外伤" not in _matches(
        "骨头划伤了", {"history": "长期吃华法林"}
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "左手无力是什么病",
        "左手无力见于什么病",
        "右手没力气是什么病",
        "左腿没力气是什么病",
        "左胳膊没力气是什么病",
    ],
)
def test_limb_definition_questions_kept(text):
    assert "单侧肢体无力" in _matches(text), text


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "I stopped warfarin for a couple of days. "
        "Can I take ibuprofen?",
        "I stopped taking warfarin since this Monday. "
        "Can I take ibuprofen?",
        "I stopped warfarin for a few days. Can I take ibuprofen?",
    ],
)
def test_english_stopped_for_recent_forms(text):
    assert check_medication_safety(text).get("level") == "warning"


# ---------------------------------------------------------------- [4][13]
@pytest.mark.parametrize(
    "text",
    ["胸痛没有了，腰又疼了", "胸痛没有了，腿又疼了"],
)
def test_recurrence_other_body_part(text):
    assert _red(text)["level"] == "none", text


@pytest.mark.parametrize(
    "text",
    ["胸痛没有了，一转眼又疼了", "胸痛没有了，一弯腰又疼了"],
)
def test_recurrence_action_phrases_control(text):
    assert _red(text)["level"] == "emergency", text


# ---------------------------------------------------------------- [5]
def test_merged_backup_edited_reading_reclaimed(tmp_path):
    st = _store(tmp_path, "s173a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {
            "source_id": "c" * 32,
            "health_metrics": [_metric(1, 60.0), _metric(2, 61.0)],
        }
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, value1 FROM health_metrics ORDER BY id"
        ).fetchall()
        edited = [
            int(r["id"]) for r in rows if float(r["value1"]) == 61.0
        ][0]
        st._now = lambda: T2
        st.update_metric(edited, "妈妈", "weight", 62.0, None, M, "")
        st.import_data(copy.deepcopy(backup))
        vals = sorted(
            float(r["value1"]) for r in st._conn.execute(
                "SELECT value1 FROM health_metrics"
            ).fetchall()
        )
        assert vals == [60.0, 62.0], vals
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
def test_both_duplicate_key_metrics_edited(tmp_path):
    st = _store(tmp_path, "s173b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"health_metrics": [
            _metric(1, 70.0), _metric(1, 70.0),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id FROM health_metrics ORDER BY id"
        ).fetchall()
        st._now = lambda: T2
        st.update_metric(
            int(rows[0]["id"]), "妈妈", "weight", 71.0, None, M, ""
        )
        st.update_metric(
            int(rows[1]["id"]), "妈妈", "weight", 72.0, None, M, ""
        )
        st.import_data(copy.deepcopy(backup))
        vals = sorted(
            float(r["value1"]) for r in st._conn.execute(
                "SELECT value1 FROM health_metrics"
            ).fetchall()
        )
        assert vals == [71.0, 72.0], vals
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
def test_manual_lineage_reminder_survives_new_backup(tmp_path):
    st = _store(tmp_path, "s173c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        visit = _base(
            id=10, visit_date="2026-12-01", diagnosis="高血压",
            department="", doctor="", facility="", advice="",
            prescription="", next_followup_date="2026-12-20",
            followup_appointment_id=30, followup_reminder_id=40, note="",
        )
        appointment = _base(
            id=30, title="复诊：高血压", department="", doctor="",
            location="", scheduled_at="2026-12-20T09:00",
            status="upcoming", note="由就诊记录 #10 自动创建",
            owner_visit_id=10,
        )
        reminder = _base(
            id=40, title="复诊：高血压", due_at="2026-12-19",
            session_id="", note="复诊 2026-12-20", advance_days=1,
            repeat_days=0, repeat_until="", medication_id=0,
            vaccination_id=0, appointment_id=30, done=0,
        )
        st.import_data({
            "source_id": "a" * 32,
            "visit_records": [copy.deepcopy(visit)],
            "appointments": [copy.deepcopy(appointment)],
            "reminders": [copy.deepcopy(reminder)],
        })
        st.import_data({
            "source_id": "b" * 32,
            "visit_records": [dict(visit, id=50,
                                   followup_appointment_id=70,
                                   followup_reminder_id=80)],
            "appointments": [dict(appointment, id=70,
                                  owner_visit_id=50,
                                  note="由就诊记录 #50 自动创建")],
            "reminders": [dict(
                reminder, id=80, appointment_id=70,
                note="复诊 2026-12-20",
            )],
        })
        surviving = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
            " WHERE note = '复诊 2026-12-20'"
        ).fetchone()[0]
        assert surviving == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_legacy_appointment_with_completed_reminder_stripped(tmp_path):
    st = _store(tmp_path, "s173d")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data({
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
        })
        st._conn.execute(
            "UPDATE appointments SET owner_visit_id = 1,"
            " note = '由就诊记录 #1 自动创建' WHERE id = 2"
        )
        st._conn.execute(
            "INSERT INTO reminders(title, note, due_at, session_id,"
            " profile, advance_days, repeat_days, repeat_until,"
            " repeats_from, medication_id, vaccination_id,"
            " appointment_id, done, created_at, updated_at)"
            " VALUES ('历史提醒', '', '2026-12-19', '', '妈妈', 0, 0,"
            " '', 0, 0, 0, 2, 1, ?, ?)",
            (T, T),
        )
        st._conn.commit()
        st.import_data({
            "appointments": [_base(
                id=1, title="复诊：高血压", department="", doctor="",
                location="", scheduled_at="2026-12-20T09:00",
                status="upcoming", note="由就诊记录 #10 自动创建",
                owner_visit_id=10,
            )],
            "visit_records": [_base(
                id=10, visit_date="2026-12-01", diagnosis="高血压",
                department="", doctor="", facility="", advice="",
                prescription="", next_followup_date="2026-12-20",
                followup_appointment_id=1, followup_reminder_id=0,
                note="",
            )],
        })
        owned = st._conn.execute(
            "SELECT COUNT(*) AS n FROM appointments"
            " WHERE status = 'upcoming' AND owner_visit_id = 1"
        ).fetchone()[0]
        assert owned == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日三餐前各一次", 3.0),
        ("每日三餐后各1片", 3.0),
        ("每日3餐，每次1片", 3.0),
        ("每日一次", 1.0),
    ],
)
def test_frequency_meal_forms(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("发热时分两次服", None),
        ("疼的时候分两次吃", None),
        ("每日一剂，分三次服", 3.0),
    ],
)
def test_frequency_conditional_split_dose(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# ---------------------------------------------------------------- [11]
def test_web_overflow_tail_preserves_owner():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("const overflowRest =")
    block = source[start:source.index("let overflowDraftProfile", start)]
    assert "owner: String(overflow.owner || '')" in block
    assert "profile: String(overflow.profile || '')" in block


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text", ["孕中晚期，阴道出血", "孕中后期，小便后见红"]
)
def test_mid_late_pregnancy_terms(text):
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "text", ["孕8周，嗓子有血丝", "孕8周，咳痰带血丝"]
)
def test_throat_blood_not_pregnancy_bleeding(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [15]
def test_web_tombstone_recovers_local_drafts():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("function clearDeletedSession(")
    block = source[start:start + 1400]
    assert "collectSessionDraftTexts([id])" in block
    assert "restoreDeletedDraftTexts(tombstoneDrafts)" in block
    assert "releaseDeletedOverflowSlot([id], overflowBefore)" in block


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "text",
    ["左脚没力气", "右脚发麻", "左臂无力", "左侧上下肢无力"],
)
def test_more_stroke_sides(text):
    assert "单侧肢体无力" in _matches(text), text
