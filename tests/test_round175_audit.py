# -*- coding: utf-8 -*-
"""第一百七十五轮审查修复的回归测试。"""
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


# ---------------------------------------------------------------- [1][2]
@pytest.mark.parametrize(
    "text",
    [
        "我额头不小心划伤了",
        "额头不小心割破了",
        "额头无缘无故划伤了",
        "额头不知道怎么划伤了",
    ],
)
def test_cut_with_nonnegation_adverbs(text):
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


@pytest.mark.parametrize(
    "text", ["额头没划伤", "额头没有割破", "额头未划伤"]
)
def test_cut_negation_controls(text):
    assert _red(text, {"medications": "华法林"})["level"] == "none", text


# ---------------------------------------------------------------- [3][12]
@pytest.mark.parametrize(
    "text",
    ["割破了手指头", "划伤了枕头", "划伤了脚趾头", "划伤了木头"],
)
def test_compound_noun_head_not_trauma(text):
    assert _red(text, {"medications": "华法林"})["level"] == "none", text


# ---------------------------------------------------------------- [4]
def test_worry_follow_education_context():
    assert _red(
        "网上说胸痛是什么病，会不会是心梗"
    )["level"] == "none"
    assert "胸痛" in _matches(
        "我胸痛是什么病，会不会是心梗"
    )


# ---------------------------------------------------------------- [5][15]
@pytest.mark.parametrize(
    "text", ["胸痛没有了，坐下腰又疼了", "胸痛没有了，躺下腿又疼了"]
)
def test_lower_body_complement_not_action(text):
    assert _red(text)["level"] == "none", text


def test_bend_waist_still_action_control():
    assert _red("胸痛没有了，弯下腰又疼了")["level"] == "emergency"


# ---------------------------------------------------------------- [6]
def test_metric_delete_and_edit_no_stale_copy(tmp_path):
    st = _store(tmp_path, "s175a")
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
        first = int([
            r["id"] for r in rows if float(r["value1"]) == 70.0
        ][0])
        second = int([
            r["id"] for r in rows if float(r["value1"]) == 71.0
        ][0])
        st._now = lambda: T2
        st.delete_metric(first)
        st.update_metric(second, "妈妈", "weight", 72.0, None, M, "")
        st.import_data(copy.deepcopy(backup))
        vals = sorted(
            float(r["value1"]) for r in st._conn.execute(
                "SELECT value1 FROM health_metrics"
            ).fetchall()
        )
        assert vals == [70.0, 72.0], vals
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
def test_symptom_recorded_time_edit_claims_sidecar(tmp_path):
    st = _store(tmp_path, "s175b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"symptoms": [
            {"id": 1, "profile": "妈妈", "symptom": "咳嗽",
             "severity": 3, "note": "",
             "recorded_at": "2026-05-01T09:00",
             "created_at": T, "updated_at": T},
            {"id": 2, "profile": "妈妈", "symptom": "发热",
             "severity": 4, "note": "",
             "recorded_at": "2026-05-02T09:00",
             "created_at": T, "updated_at": T},
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, symptom FROM symptoms"
        ).fetchall()
        cough = int([
            r["id"] for r in rows if r["symptom"] == "咳嗽"
        ][0])
        fever = int([
            r["id"] for r in rows if r["symptom"] == "发热"
        ][0])
        st._now = lambda: T2
        st.delete_symptom(cough)
        st.update_symptom(
            fever, "妈妈", "发热", 4, "2026-05-09T09:00", ""
        )
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT symptom, recorded_at FROM symptoms"
        ).fetchall()
        assert len(rows) == 2, [dict(r) for r in rows]
        assert any(
            r["symptom"] == "发热"
            and str(r["recorded_at"]).startswith("2026-05-09")
            for r in rows
        )
        assert any(r["symptom"] == "咳嗽" for r in rows)
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_import_fills_pending_for_linked_auto_appointment(tmp_path):
    st = _store(tmp_path, "s175c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data({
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
                    followup_appointment_id=1, followup_reminder_id=0,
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
        appt = st.list_appointments(None, None)[0]
        pending = st._conn.execute(
            "SELECT id FROM reminders WHERE appointment_id = ?"
            " AND done = 0",
            (int(appt["id"]),),
        ).fetchone()
        assert pending is not None
        visit = st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records WHERE id = 1"
        ).fetchone()
        assert int(visit["followup_reminder_id"]) == int(pending["id"])
    finally:
        st.close()


# ---------------------------------------------------------------- [9][14]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每天三餐，每餐两片", 3.0),
        ("每日3餐，每次1服", 3.0),
        ("每日三餐，每次半片", 3.0),
        ("每日一剂，分早晚两次服", 2.0),
        ("每日一剂，分早中晚三次服", 3.0),
        ("每日3片，每次1片", 3.0),
    ],
)
def test_frequency_remaining_forms(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# ---------------------------------------------------------------- [10]
def test_web_restore_overflow_uses_parsed_profile():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    restore = source[
        source.index("function restoreDeletedDraftTexts"):
        source.index("async function deleteHistory")
    ]
    assert "const overflowTail = clamped" in restore
    assert "overflowProfile = mixed" in restore
    assert "'__mixed_draft__'" in restore


# ---------------------------------------------------------------- [11]
def test_backup_source_id_wildcards_escaped(tmp_path):
    st = _store(tmp_path, "s175d")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        n = st.import_data({
            "source_id": "%",
            "health_metrics": [_base(
                id=1, metric="weight", value1=70.0, value2=None,
                context="", note="", measured_at="2026-06-01T07:00",
            )],
        })
        assert n["metrics"] == 1
        rows = st._conn.execute(
            "SELECT COUNT(*) AS n FROM health_metrics"
        ).fetchone()[0]
        assert rows == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [13]
def test_english_negative_use_couple_of_weeks():
    assert check_medication_safety(
        "I haven't been taking warfarin for a couple of weeks, "
        "can I take ibuprofen?"
    ).get("level") == "warning"
