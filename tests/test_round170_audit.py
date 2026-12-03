# -*- coding: utf-8 -*-
"""第一百七十轮审查修复的回归测试。"""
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
    ("text", "label"),
    [
        ("我爸半边身子没力气", "单侧肢体无力"),
        ("我爸半边身子使不上劲", "单侧肢体无力"),
        ("我爸半边身子不听使唤", "单侧肢体无力"),
        ("我爸一侧肢体没力气", "单侧肢体无力"),
        ("我爸半边身子发软", "单侧肢体无力"),
        ("我爸脸歪了", "口角歪斜"),
    ],
)
def test_stroke_weakness_descriptors(text, label):
    assert label in _matches(text), text


@pytest.mark.parametrize("text", ["我爸嘴角没歪", "我爸半边身子没有麻木"])
def test_stroke_weakness_negation_control(text):
    assert _red(text)["level"] == "none", text


# --------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    ["孕8周，小便后见红", "孕8周，小便后出血", "孕8周，小便时有血"],
)
def test_pregnancy_bleeding_timing_word_not_site(text):
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    ("text", "level"),
    [
        ("孕8周，小便带血", "none"),
        ("孕8周，尿里有血", "none"),
        ("孕8周，大便见红", "none"),
        ("孕8周，小便后有粉色分泌物", "emergency"),
    ],
)
def test_pregnancy_bleeding_site_controls(text, level):
    assert _red(text)["level"] == level, text


# --------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在又有了",
        "呼吸困难没有了，现在又有了",
        "抽搐没有了，现在又有了",
        "胸痛没有了，现在又开始了",
        "胸痛没有了，现在又有点压迫感",
    ],
)
def test_trailing_negation_generic_recurrence(text):
    assert _red(text)["level"] == "emergency", text


@pytest.mark.parametrize(
    "text", ["胸痛没有了，又咳嗽", "胸痛没有了，咳嗽又开始了"]
)
def test_trailing_negation_recurrence_controls(text):
    assert _red(text)["level"] == "none", text


# --------------------------------------------------------------- [4]
def test_risk_text_not_merged_across_newlines():
    # 换行两侧不能拼出「高危/低危」（第一百七十轮 [4]）
    assert api_server.parse_risk_level(
        "血压高\n危险分层为中危"
    ) == "medium"
    assert api_server.parse_risk_level("血糖低\n危害不大") == ""
    # 同一行内的中西文空白仍要合并
    assert api_server.parse_risk_level(
        "超声提示低危 结节，定期随访即可。"
    ) == ""
    assert api_server.parse_risk_level("超声提示高危") == "high"


# --------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "半边身子控制不住地动不了",
        "嘴角控制不住地歪了",
        "半边身子不受控制地麻木",
    ],
)
def test_stroke_gap_control_phrases(text):
    assert _red(text)["level"] == "emergency", text


# --------------------------------------------------------------- [6][7]
@pytest.mark.parametrize(
    "text",
    [
        "周一起就不吃华法林了。能吃布洛芬吗",
        "我周二就停了华法林。能吃布洛芬吗",
        "我周二停用华法林了。能吃布洛芬吗",
    ],
)
def test_medication_weekday_recent_stop(text):
    assert check_medication_safety(text).get("level") == "warning"


@pytest.mark.parametrize(
    "text",
    [
        "差不多15天前停了华法林。能吃布洛芬吗",
        "不到15天前停了华法林。能吃布洛芬吗",
    ],
)
def test_medication_threshold_before_stop_verb(text):
    assert check_medication_safety(text).get("level") == "warning"


def test_medication_long_stop_control():
    assert check_medication_safety(
        "两年前停了华法林。能吃布洛芬吗"
    ).get("level") == "none"


# --------------------------------------------------------------- [8]
def _dup_reminder(rid=1):
    return _base(
        id=rid, title="吃药", note="n0", due_at="2026-12-20",
        session_id="", advance_days=0, repeat_days=0,
        repeat_until="", medication_id=0, vaccination_id=0,
        appointment_id=0, done=0,
    )


def test_deleted_duplicate_key_reminder_restored(tmp_path):
    st = _store(tmp_path, "s170a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            copy.deepcopy(_dup_reminder()),
            copy.deepcopy(_dup_reminder()),
        ]}
        st.import_data(copy.deepcopy(backup))
        ids = [
            int(r["id"]) for r in st._conn.execute(
                "SELECT id FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert len(ids) == 2
        st.delete_reminder(ids[-1])
        st.import_data(copy.deepcopy(backup))
        restored = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
        ).fetchone()[0]
        assert restored == 2
        st.import_data(copy.deepcopy(backup))
        stable = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
        ).fetchone()[0]
        assert stable == 2
    finally:
        st.close()


# --------------------------------------------------------------- [9]
def test_dropping_visit_keeps_shared_reminder(tmp_path):
    st = _store(tmp_path, "s170b")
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
                vaccination_id=0, appointment_id=1, done=0,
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
        # 恢复历史库共享引用后删除就诊 1
        st._conn.execute(
            "UPDATE visit_records SET followup_reminder_id = 1"
            " WHERE id = 2"
        )
        st._conn.commit()
        assert st.delete_visit_record(1) is True
        reminders = st._conn.execute(
            "SELECT id, appointment_id FROM reminders"
        ).fetchall()
        assert len(reminders) == 1
        assert int(reminders[0]["appointment_id"]) == 0
        other = st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records WHERE id = 2"
        ).fetchone()
        assert int(other["followup_reminder_id"]) == 1
    finally:
        st.close()


# --------------------------------------------------------------- [10]
def test_web_abandoned_flag_scoped_by_session():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "let draftOverflowAbandonedSession = null;" in source
    assert (
        "draftOverflowAbandonedSession = sessionId || '';" in source
    )
    assert "function draftOverflowAbandonedHere()" in source
    assert source.count(
        "draftOverflowAbandonedHere() "
        "&& draftOverflowOwnedByCurrentSession()"
    ) == 3


# --------------------------------------------------------------- [11]
def test_history_amenorrhea_nickname():
    assert "孕产期出血" in _matches(
        "有点粉色分泌物", {"history": "没来大姨妈"}
    )
    assert "孕产期出血" in _matches(
        "小便后见红", {"history": "没来姨妈"}
    )


def test_history_amenorrhea_menopause_control():
    assert _red(
        "小便后见红", {"history": "绝经3年了"}
    )["level"] == "none"
    assert _red(
        "小便带血", {"history": "没来大姨妈"}
    )["level"] == "none"


# --------------------------------------------------------------- [12]
def test_family_pregnancy_not_patient_context():
    assert _red(
        "便后擦纸带血", {"history": "我妈怀孕8周"}
    )["level"] == "none"
    assert "孕产期出血" in _matches(
        "便后擦纸带血", {"history": "怀孕8周"}
    )


# --------------------------------------------------------------- [13]
def test_duplicate_key_metric_reimport_converges(tmp_path):
    st = _store(tmp_path, "s170c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        metric = {
            "id": 2, "profile": "妈妈", "metric": "weight",
            "value1": 70.0, "value2": None, "context": "", "note": "",
            "measured_at": "2026-06-01T07:00:00",
            "created_at": T, "updated_at": T,
        }
        backup = {"health_metrics": [
            copy.deepcopy(metric), copy.deepcopy(metric),
        ]}
        counts = []
        for _ in range(4):
            st.import_data(copy.deepcopy(backup))
            counts.append(st._conn.execute(
                "SELECT COUNT(*) AS n FROM health_metrics"
            ).fetchone()[0])
        assert counts == [2, 2, 2, 2]
    finally:
        st.close()


# --------------------------------------------------------------- [14]
def test_half_linked_due_day_fallback_removed(tmp_path):
    # 计划日 D2 的提醒 due=D2-1，不能与 D1 的已完成预约兜底匹配
    # （第一百七十轮 [14]）
    st = _store(tmp_path, "s170d")
    try:
        st._now = lambda: T
        backup = {
            "visit_records": [_base(
                id=10, visit_date="2026-11-01", diagnosis="高血压",
                department="", doctor="", facility="", advice="",
                prescription="", next_followup_date="2026-12-20",
                followup_appointment_id=0, followup_reminder_id=40,
                note="",
            )],
            "appointments": [_base(
                id=1, title="复诊：高血压", department="", doctor="",
                location="", scheduled_at="2026-12-19T09:00",
                status="completed", note="由就诊记录 #10 自动创建",
                owner_visit_id=10,
            )],
            "reminders": [_base(
                id=40, title="复诊：高血压", due_at="2026-12-19",
                session_id="", note="复诊 2026-12-20", advance_days=1,
                repeat_days=0, repeat_until="", medication_id=0,
                vaccination_id=0, appointment_id=0, done=0,
            )],
        }
        st.import_data(backup)
        reminders = st._conn.execute(
            "SELECT id FROM reminders"
        ).fetchall()
        visit = st._conn.execute(
            "SELECT followup_appointment_id, followup_reminder_id"
            " FROM visit_records"
        ).fetchone()
        assert len(reminders) == 1
        assert int(visit["followup_appointment_id"]) == 0
        assert int(visit["followup_reminder_id"]) > 0
    finally:
        st.close()


# --------------------------------------------------------------- [15]
def test_note_edited_synth_reminder_not_duplicated(tmp_path):
    st = _store(tmp_path, "s170e")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _base(id=1, title="吃药", note="n1", due_at="2026-12-20",
                  session_id="", advance_days=0, repeat_days=0,
                  repeat_until="", medication_id=0, vaccination_id=0,
                  appointment_id=0, done=0),
            _base(id=1, title="吃药", note="n2", due_at="2026-12-20",
                  session_id="", advance_days=0, repeat_days=0,
                  repeat_until="", medication_id=0, vaccination_id=0,
                  appointment_id=0, done=0),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        n2_id = [int(r["id"]) for r in rows if r["note"] == "n2"][0]
        st._now = lambda: T2
        st.update_reminder(n2_id, note="n2-edited")
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        assert len(rows) == 2, [dict(r) for r in rows]
        assert any(r["note"] == "n2-edited" for r in rows)
    finally:
        st.close()


# --------------------------------------------------------------- [16]
def test_web_restore_composer_timer_cancelled():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    branch = source[
        source.index("if (busy || sendInFlight || sessionOpenInFlight) {"):
        source.index("if (!question.trim()) return;")
    ]
    assert "restoreComposer(question);" in branch
    assert "clearTimeout(draftTimer);" in branch
    assert branch.index("restoreComposer(question);") < branch.index(
        "clearTimeout(draftTimer);"
    )
