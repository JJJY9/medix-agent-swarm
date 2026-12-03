# -*- coding: utf-8 -*-
"""第一百七十一轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

import api_server
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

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


# --------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "孕3个月，小便后见红",
        "孕早期，小便后见红",
        "孕12+3，小便后见红",
        "孕10w+3，小便后见红",
        "剖宫产术后一个月，小便后见红",
        "月子期间，小便后见红",
        "孕3个月，小便后出血",
    ],
)
def test_broad_pregnancy_evidence(text):
    assert "孕产期出血" in _matches(text), text


# --------------------------------------------------------------- [2][3]
@pytest.mark.parametrize(
    "text",
    [
        "我老婆怀孕32周，今天小便后见红",
        "孕8周孩子发育挺好，今天小便后见红",
        "怀孕8周了家里人都不知道，今天小便后见红",
        "没来大姨妈，小便后见红",
        "没来例假，小便后见红",
    ],
)
def test_pregnancy_subject_clauses_kept(text):
    assert "孕产期出血" in _matches(text), text


def test_family_history_pregnancy_still_filtered():
    # 档案病史里的家属妊娠仍不算患者语境（第一百七十轮 [12]）
    assert _red(
        "便后擦纸带血", {"history": "我妈怀孕8周"}
    )["level"] == "none"
    assert "孕产期出血" in _matches(
        "便后擦纸带血", {"history": "怀孕8周"}
    )


# --------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "左侧肢体无力",
        "右侧肢体麻木",
        "左边身子发软",
        "左胳膊没力气",
        "右侧手脚动不了",
    ],
)
def test_stroke_left_right_limbs(text):
    assert "单侧肢体无力" in _matches(text), text


# --------------------------------------------------------------- [5][10]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，胃病又犯了",
        "胸痛没有了，医生又来了",
        "胸痛没有了，月经又来了",
    ],
)
def test_recurrence_other_symptom_or_event(text):
    assert _red(text)["level"] == "none", text


def test_recurrence_same_symptom_control():
    assert _red("胸痛没有了，现在又有了")["level"] == "emergency"
    assert _red("胸痛没有了，现在又有点压迫感")["level"] == "emergency"


# --------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "I've been off warfarin since last Monday, "
        "can I take ibuprofen?",
        "I have been off warfarin since last Friday. "
        "Can I take ibuprofen?",
        "I was off warfarin last Tuesday. Can I take ibuprofen?",
    ],
)
def test_english_since_last_weekday(text):
    assert check_medication_safety(text).get("level") == "warning"


# --------------------------------------------------------------- [7]
def test_metric_moved_and_edited_reclaims_row(tmp_path):
    st = _store(tmp_path, "s171a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        metric = {
            "id": 2, "profile": "妈妈", "metric": "weight",
            "value1": 70.0, "value2": None, "context": "", "note": "",
            "measured_at": M, "created_at": T, "updated_at": T,
        }
        backup = {"health_metrics": [copy.deepcopy(metric)]}
        st.import_data(copy.deepcopy(backup))
        row = st._conn.execute(
            "SELECT id FROM health_metrics"
        ).fetchone()
        st._now = lambda: T2
        st.update_metric(
            int(row["id"]), "爸爸", "weight", 72.0, None, M, ""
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


# --------------------------------------------------------------- [8]
def test_shared_detached_reminder_not_attached_on_import(tmp_path):
    st = _store(tmp_path, "s171b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {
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
        }
        st.import_data(backup)
        reminders = st._conn.execute(
            "SELECT id, appointment_id FROM reminders"
        ).fetchall()
        visits = st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records ORDER BY id"
        ).fetchall()
        assert len(reminders) == 1
        assert int(reminders[0]["appointment_id"]) == 0
        assert [int(v["followup_reminder_id"]) for v in visits] == [1, 1]
    finally:
        st.close()


# --------------------------------------------------------------- [9]
def test_web_settle_draft_cancels_debounce():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    settle = source[
        source.index("function settleDraftForSession("):
        source.index("function ", source.index(
            "function settleDraftForSession(") + 10)
    ]
    branch = settle[
        settle.index("if (inflightReadTarget"
                     " && inflightReadTarget === target) {"):
    ]
    assert "clearTimeout(draftTimer);" in branch
    assert branch.index("safeSessionRemove(INFLIGHT_READ_DRAFT_KEY);") < (
        branch.index("clearTimeout(draftTimer);")
    )


# --------------------------------------------------------------- [11]
def test_duplicate_reminders_edit_and_delete_restore(tmp_path):
    st = _store(tmp_path, "s171c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})

        def rem():
            return _base(
                id=1, title="吃药", note="n0", due_at="2026-12-20",
                session_id="", advance_days=0, repeat_days=0,
                repeat_until="", medication_id=0, vaccination_id=0,
                appointment_id=0, done=0,
            )

        backup = {"reminders": [rem(), rem(), rem()]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id FROM reminders ORDER BY id"
        ).fetchall()
        assert len(rows) == 3
        st._now = lambda: T2
        st.update_reminder(int(rows[0]["id"]), note="edited")
        st.delete_reminder(int(rows[1]["id"]))
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        assert len(rows) == 3, [dict(r) for r in rows]
        assert any(r["note"] == "edited" for r in rows)
    finally:
        st.close()


# --------------------------------------------------------------- [12]
def test_kept_legacy_appointment_reminder_note_format(tmp_path):
    st = _store(tmp_path, "s171d")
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
                    id=2, title="复诊：高血压", department="心内科",
                    doctor="王医生", location="",
                    scheduled_at="2026-12-27T09:00", status="upcoming",
                    note="由就诊记录 #10 自动创建", owner_visit_id=10,
                ),
            ],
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
        }
        st.import_data(backup)
        # 模拟旧版遗留状态：保留的预约仍带归属与标记
        st._conn.execute(
            "UPDATE appointments SET owner_visit_id = 1,"
            " note = '由就诊记录 #1 自动创建' WHERE id = 2"
        )
        st._conn.commit()
        st.update_visit_record(
            1, "妈妈", appointment_id=1, visit_date="2026-12-01",
            next_followup_date="2026-12-27",
        )
        notes = [
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        ]
        assert any(
            note.startswith("复诊 2026-12-27 心内科 王医生")
            for note in notes
        ), notes
    finally:
        st.close()


# --------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "separator",
    ["\n", "\r", "\x0b", "\x0c", "\u0085", "\u2028", "\u2029"],
)
def test_risk_text_all_line_separators(separator):
    assert api_server.parse_risk_level(
        "血压高" + separator + "危险分层为中危"
    ) == "medium"
    # 等级词紧邻行尾时仍要合并后命中对象名词守卫
    assert api_server.parse_risk_level(
        "超声提示低危" + separator + "结节，定期随访即可。"
    ) == ""


# --------------------------------------------------------------- [14]
def test_web_overflow_release_skips_rewritten_slot():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "function releaseDeletedOverflowSlot(ids, overflowBefore)" in source
    assert (
        "safeSessionGet(DRAFT_OVERFLOW_KEY) !== overflowBefore"
        in source
    )
    assert "releaseDeletedOverflowSlot([item.id], overflowBeforeDelete);" in source
    assert "releaseDeletedOverflowSlot(ids, overflowBeforeDelete);" in source


# --------------------------------------------------------------- [15]
@pytest.mark.parametrize("text", ["脸都气歪了", "脸都笑歪了"])
def test_facial_emotional_idiom_not_stroke(text):
    assert _red(text)["level"] == "none", text


def test_facial_stroke_controls():
    assert "口角歪斜" in _matches("脸歪了")
    assert "口角歪斜" in _matches("嘴角歪了")
