# -*- coding: utf-8 -*-
"""第一百七十六轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

import core.triage as triage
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
        ("累的时候胸痛是什么病", "胸痛"),
        ("胸痛是什么病，走两步就疼", "胸痛"),
        ("呼吸困难是什么病，躺下就喘", "呼吸困难"),
        ("昏迷是什么病，叫他没反应", "意识丧失"),
    ],
)
def test_definition_colloquial_exertion_cues(text, label):
    assert label in _matches(text), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    ["额头不慎划伤了", "额头无意中划伤了", "头不慎撞到了门框"],
)
def test_nonnegation_adverbs_extended(text):
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


def test_nonnegation_controls():
    assert _red(
        "额头没划伤", {"medications": "华法林"}
    )["level"] == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "上个月来月经，这个月没来，见红",
        "月经超了三天，有褐色分泌物",
    ],
)
def test_amenorrhea_colloquial_cross_clause(text):
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    ["三周前停了华法林，今天头撞到门框", "停了三周，今天头撞到门框"],
)
def test_long_stop_weeks_before_verb(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [5]
def test_same_second_twin_symptom_restores_deleted(tmp_path):
    st = _store(tmp_path, "s176a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        row = {
            "id": 1, "profile": "妈妈", "symptom": "咳嗽",
            "severity": 3, "note": "n0",
            "recorded_at": "2026-05-01T09:00",
            "created_at": T, "updated_at": T,
        }
        backup = {"symptoms": [
            copy.deepcopy(row), copy.deepcopy(row),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id FROM symptoms ORDER BY id"
        ).fetchall()
        assert len(rows) == 2
        st.delete_symptom(int(rows[0]["id"]))
        st.import_data(copy.deepcopy(backup))
        count = st._conn.execute(
            "SELECT COUNT(*) AS n FROM symptoms"
        ).fetchone()[0]
        assert count == 2
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
def test_half_link_picks_same_day_completed_appointment(tmp_path):
    st = _store(tmp_path, "s176b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data({
            "appointments": [
                _base(
                    id=1, title="复诊：高血压", department="", doctor="",
                    location="", scheduled_at="2026-12-19T09:00",
                    status="completed", note="由就诊记录 #10 自动创建",
                    owner_visit_id=10,
                ),
                _base(
                    id=2, title="复诊：高血压", department="", doctor="",
                    location="", scheduled_at="2026-12-20T09:00",
                    status="completed", note="由就诊记录 #10 自动创建",
                    owner_visit_id=10,
                ),
            ],
            "reminders": [_base(
                id=40, title="复诊：高血压", due_at="2026-12-19",
                session_id="", note="复诊 2026-12-20", advance_days=1,
                repeat_days=0, repeat_until="", medication_id=0,
                vaccination_id=0, appointment_id=0, done=0,
            )],
            "visit_records": [_base(
                id=10, visit_date="2026-12-01", diagnosis="高血压",
                department="", doctor="", facility="", advice="",
                prescription="", next_followup_date="2026-12-20",
                followup_appointment_id=0, followup_reminder_id=40,
                note="",
            )],
        })
        reminders = st._conn.execute(
            "SELECT id FROM reminders"
        ).fetchall()
        visit = st._conn.execute(
            "SELECT followup_appointment_id FROM visit_records"
        ).fetchone()
        assert len(reminders) == 0
        assert int(visit["followup_appointment_id"]) == 2
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日2片，分早晚各1片", 2.0),
        ("每日3餐，每餐各1片", 3.0),
        ("每日总量3片，每次1片", 3.0),
    ],
)
def test_frequency_more_forms(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# ---------------------------------------------------------------- [8][10]
def test_web_restore_overflow_resets_abandoned():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    restore = source[
        source.index("function restoreDeletedDraftTexts"):
        source.index("async function deleteHistory")
    ]
    assert "draftOverflowAbandoned = false;" in restore


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text", ["针头撞到了手指", "镜头撞到了鼻子", "床头砸到了脚"]
)
def test_compound_noun_head_impact_not_trauma(text):
    assert _red(text, {"medications": "华法林"})["level"] == "none", text


# ---------------------------------------------------------------- [11]
def test_child_relative_clause_not_child_patient():
    kept = triage._active_medical_text(
        {"history": "孩子爸爸在吃华法林"}, True
    )
    assert "华法林" not in kept
    kept_self = triage._active_medical_text(
        {"history": "孩子在吃华法林"}, True
    )
    assert "华法林" in kept_self


# ---------------------------------------------------------------- [12]
def test_import_survives_date_min_overflow(tmp_path):
    st = _store(tmp_path, "s176c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        # 预置「就诊链接到 0001-01-01 自动预约、无待办」的遗留状态：
        # 收尾扫描计算 due=日-1 会触发 OverflowError，必须被兜住
        st._conn.execute(
            "INSERT INTO visit_records(profile, visit_date, diagnosis,"
            " department, doctor, facility, advice, prescription,"
            " next_followup_date, followup_appointment_id,"
            " followup_reminder_id, note, created_at, updated_at)"
            " VALUES ('妈妈','2026-12-01','高血压','','','','','',"
            " '2026-12-20',1,0,'',?,?)",
            (T, T),
        )
        st._conn.execute(
            "INSERT INTO appointments(profile, title, department, doctor,"
            " location, scheduled_at, status, note, owner_visit_id,"
            " created_at, updated_at)"
            " VALUES ('妈妈','复诊：高血压','','','','0001-01-01T09:00',"
            " 'upcoming','由就诊记录 #1 自动创建',1,?,?)",
            (T, T),
        )
        st._conn.commit()
        # 触发一次导入收尾（空备份也会跑收尾清理）
        st.import_data({"profiles": [{"name": "妈妈", "context": {}}]})
        reminders = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
        ).fetchone()[0]
        assert reminders >= 1
    finally:
        st.close()


# ---------------------------------------------------------------- [13]
def test_web_overflow_keeps_same_owner_previous():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("const overflowTail = clamped")
    block = source[start:start + 1200]
    assert "previous.profile" not in block.split(
        "safeSessionSet(DRAFT_OVERFLOW_KEY"
    )[0]


# ---------------------------------------------------------------- [14]
def test_english_couple_weeks_without_of():
    assert check_medication_safety(
        "I stopped warfarin a couple weeks ago. Can I take ibuprofen?"
    ).get("level") == "warning"
