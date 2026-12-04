# -*- coding: utf-8 -*-
"""第一百七十四轮审查修复的回归测试。"""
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


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("胸痛是什么病，会不会是心梗", "胸痛"),
        ("咯血是什么病，会不会是肺癌", "咯血"),
        ("抽搐是什么病，会不会是癫痫", "抽搐"),
    ],
)
def test_definition_with_worry_follow_kept(text, label):
    assert label in _matches(text), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    ["划伤了额头", "割破了额头", "擦伤额头", "额头划出一道口子"],
)
def test_verb_first_cut_forms(text):
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"history": "长期吃华法林"}
    ), text


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("神志不清", "意识改变"),
        ("意识障碍", "意识改变"),
        ("呼之不应", "意识改变"),
        ("人事不省", "意识丧失"),
    ],
)
def test_consciousness_synonyms(text, label):
    assert label in _matches(text), text


# ---------------------------------------------------------------- [4]
def test_english_stopped_couple_of_weeks():
    assert check_medication_safety(
        "I stopped warfarin for a couple of weeks. Can I take ibuprofen?"
    ).get("level") == "warning"


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    ["胸痛没有了，弯下腰又疼了", "胸痛没有了，一眨眼又疼了"],
)
def test_recurrence_action_guards_extended(text):
    assert _red(text)["level"] == "emergency", text


def test_recurrence_body_part_still_other():
    assert _red("胸痛没有了，腰又疼了")["level"] == "none"


# ---------------------------------------------------------------- [6][14]
@pytest.mark.parametrize(
    "text",
    ["额头没划伤", "针头划伤了手", "水龙头割伤了手", "头一回割破手"],
)
def test_head_cut_false_positive_controls(text):
    assert _red(text, {"history": "长期吃华法林"})["level"] == "none", text


# ---------------------------------------------------------------- [7][9][12]
def test_same_source_reimport_reminder_converges(tmp_path):
    st = _store(tmp_path, "s174a")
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
            "source_id": "a" * 32,
            "visit_records": [
                dict(visit, followup_appointment_id=70,
                     followup_reminder_id=80),
            ],
            "appointments": [
                dict(appointment, id=70,
                     note="由就诊记录 #10 自动创建"),
            ],
            "reminders": [
                dict(reminder, id=80, appointment_id=70),
            ],
        })
        notes = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
            " WHERE note = '复诊 2026-12-20'"
        ).fetchone()[0]
        assert notes == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_metric_drift_claim_when_group_full(tmp_path):
    st = _store(tmp_path, "s174b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        row = {
            "id": 1, "profile": "妈妈", "metric": "weight",
            "value1": 70.0, "value2": None, "context": "", "note": "",
            "measured_at": M, "created_at": T, "updated_at": T,
        }
        backup = {"health_metrics": [
            copy.deepcopy(row), dict(row, id=2, value1=71.0),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, value1 FROM health_metrics ORDER BY id"
        ).fetchall()
        edited = [
            int(r["id"]) for r in rows if float(r["value1"]) == 71.0
        ][0]
        st._now = lambda: T
        st.update_metric(edited, "妈妈", "weight", 72.0, None, M, "")
        st.import_data(copy.deepcopy(backup))
        vals = sorted(
            float(r["value1"]) for r in st._conn.execute(
                "SELECT value1 FROM health_metrics"
            ).fetchall()
        )
        assert vals == [70.0, 72.0], vals
    finally:
        st.close()


# ---------------------------------------------------------------- [10][15]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日3餐，每次2片", 3.0),
        ("每日早中晚各2片", 3.0),
        ("每日三餐后各1片", 3.0),
        ("每日3次，每次2片", 3.0),
        ("每日一剂，分三次服", 3.0),
    ],
)
def test_dose_units_not_multiplied(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# ---------------------------------------------------------------- [11][13]
def test_web_tombstone_recovery_after_session_null():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("function clearDeletedSession(")
    block = source[start:start + 2000]
    assert block.index("sessionId = null;") < block.index(
        "collectSessionDraftTexts([id])"
    )


# ---------------------------------------------------------------- [16]
def test_web_non_current_tombstone_recovers_drafts():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    open_start = source.index("async function openSession(")
    catch_start = source.index("    if (err && err.sessionDeleted) {",
                               open_start)
    block = source[catch_start:catch_start + 1800]
    assert "collectSessionDraftTexts([id])" in block


# ---------------------------------------------------------------- [17]
def test_web_inflight_marker_text_guard():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "text: els.input.value," in source
    settle = source[
        source.index("function settleDraftForSession("):
    ]
    settle = settle[:settle.index("function ", 10)]
    assert "inflightReadText" in settle
    assert (
        "els.input.value === inflightReadText" in settle
    )
