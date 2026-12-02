# -*- coding: utf-8 -*-
"""第一百五十四轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import (
    SessionStore,
    parse_frequency_doses_per_day,
)

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "停经40天，少量褐色分泌物",
        "验孕阳性，褐色分泌物",
        "验孕棒两条杠，有褐色分泌物",
        "HCG阳性，褐色分泌物",
        "月经推迟15天，褐色分泌物",
    ],
)
def test_pregnancy_evidence_discharge_bleeding(text):
    # 停经/验孕阳性同样是妊娠语境（第一百五十四轮 [1]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_week_discharge_control():
    assert "孕产期出血" in _matches("怀孕8周，褐色分泌物")


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "抽搐没有了，现在还在抽",
        "抽搐没有了，今天又抽了",
        "惊厥没有了，今天又抽了",
    ],
)
def test_seizure_trailing_negation_recurrence(text):
    # 抽搐/惊厥同义的复发与持续撤销后置否定（第一百五十四轮 [2]）
    assert "抽搐" in _matches(text), text


def test_chest_pain_trailing_negation_control():
    assert "胸痛" in _matches("胸痛没有了，现在还是疼")


# ---------------------------------------------------------------- [3]
def test_reminder_moved_profile_reimport_no_old_copy(tmp_path):
    # 改挂到另一成员的提醒由行级来源认领，旧档案不复活副本
    # （第一百五十四轮 [3]）
    src = _store(tmp_path, "src3")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.save_profile("爸爸", {})
        src.add_reminder("事项1", "2026-12-10", note="u1", profile="妈妈")
        src.add_reminder("事项2", "2026-12-11", note="u2", profile="爸爸")
        src.add_reminder("事项3", "2026-12-12", note="u3", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst3")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st.add_reminder("无关提醒", "2026-12-20", note="x", profile="爸爸")
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 3
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        local1 = next(int(r["id"]) for r in rows if str(r["note"]) == "u1")
        local2 = next(int(r["id"]) for r in rows if str(r["note"]) == "u2")
        local3 = next(int(r["id"]) for r in rows if str(r["note"]) == "u3")
        st._now = lambda: T2
        st.update_reminder(local1, profile="爸爸")
        st.delete_reminder(local2)
        st.update_reminder(local3, due_at="2027-02-12")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = st._conn.execute(
            "SELECT profile, note FROM reminders ORDER BY id"
        ).fetchall()
        notes = sorted(
            (str(r["profile"]), str(r["note"])) for r in rows
        )
        assert ("爸爸", "u1") in notes, notes
        assert ("爸爸", "u2") in notes, notes
        assert ("妈妈", "u1") not in notes, notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text,label",
    [
        ("我吐了一口鲜血", "呕血"),
        ("我咳出两口鲜血", "咯血"),
        ("我吐了一大口血", "呕血"),
        ("我吐了两大口血", "呕血"),
    ],
)
def test_hemorrhage_modifier_variants(text, label):
    # 量词与血之间的修饰（鲜/大口）（第一百五十四轮 [4]）
    assert label in _matches(text), text


def test_hemorrhage_clot_control():
    assert "呕血" in _matches("我吐了两口血块")


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、宝宝抽搐已排除",
        "无发热、宝宝抽搐未见",
        "无发热、宝宝抽搐不明显",
        "无咳嗽、宝宝咯血未见",
        "无发热、宝宝抽搐已缓解",
    ],
)
def test_subject_enum_explicit_denial_stays_negative(text):
    # 主语枚举后紧跟明确否认仍按否定（第一百五十四轮 [5]）
    assert _red(text)["level"] == "none", text


def test_subject_enum_completed_event_positive():
    assert "抽搐" in _matches("无发热、宝宝抽搐了")


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text,label",
    [
        ("无发热、我妈吐了一口血", "呕血"),
        ("无发热、我妈咯血", "咯血"),
        ("无发热、我妈妈胸痛", "胸痛"),
        ("无发热、患儿吐了一口血", "呕血"),
        ("无发热、奶奶胸痛", "胸痛"),
    ],
)
def test_enum_subject_family_forms(text, label):
    # 亲属/所有格主语同样断开枚举否定（第一百五十四轮 [6]）
    assert label in _matches(text), text


# ---------------------------------------------------------------- [7]
def test_negated_past_use_with_intent_query():
    # 「没吃过布洛芬，想吃一片可以吗」按拟用参与相互作用
    # （第一百五十四轮 [7]）
    assert "华法林与非甾体抗炎药" in _alerts(
        "我在吃华法林，没吃过布洛芬，想吃一片可以吗",
        {"medications": "华法林 3mg 每日一次"},
    )


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "脑出血是什么病",
        "脑出血是什么",
        "颅内出血是什么",
        "脑出血有哪些症状",
        "脑出血有什么前兆",
    ],
)
def test_hemorrhage_diagnosis_science_question(text):
    # 病名 + 问句是科普，不是患者主诉（第一百五十四轮 [8]）
    assert _red(text)["level"] == "none", text


def test_hemorrhage_diagnosis_patient_kept():
    assert "颅内出血" in _matches("我爸脑出血了")
    assert "颅内出血" in _matches("宝宝脑出血有什么症状")


# ---------------------------------------------------------------- [9]
def test_digit_sidecar_migration_consistency(tmp_path):
    # 纯数字侧车迁移需内容一致，不能采纳另一备份的 raw id
    # （第一百五十四轮 [9]）
    def legacy_rem(rid, note, due):
        return {"id": rid, "profile": "妈妈", "title": "喝水",
                "due_at": due, "session_id": "", "note": note,
                "advance_days": 0, "repeat_days": 0, "repeat_until": "",
                "medication_id": 0, "vaccination_id": 0,
                "appointment_id": 0, "done": 0,
                "created_at": T, "updated_at": T}

    dst = _store(tmp_path, "dst9")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        dst.import_data({"reminders": [
            legacy_rem(1, "nA", "2026-12-10"),
            legacy_rem(2, "nB", "2026-12-11"),
            legacy_rem(3, "nC", "2026-12-12"),
        ]})
        for local_id, raw_value in ((1, "1"), (2, "2"), (3, "3")):
            dst._conn.execute(
                "UPDATE app_state SET value = ? WHERE key = ?",
                (
                    raw_value,
                    f"import_raw_origin:reminders:{local_id}",
                ),
            )
        dst._conn.commit()
        src_s = _store(tmp_path, "src9")
        try:
            src_s._now = lambda: T
            src_s.save_profile("妈妈", {})
            src_s.import_data({"reminders": [
                legacy_rem(1, "nC", "2026-12-12"),
                legacy_rem(2, "nA", "2026-12-10"),
                legacy_rem(3, "nB", "2026-12-11"),
            ]})
            backup_s = src_s.export_data()
        finally:
            src_s.close()
        dst.import_data(copy.deepcopy(backup_s))
        rows = dst._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        local_a = next(int(r["id"]) for r in rows
                       if str(r["note"]) == "nA")
        local_b = next(int(r["id"]) for r in rows
                       if str(r["note"]) == "nB")
        dst._now = lambda: T2
        dst.update_reminder(local_a, note="editedA")
        dst.delete_reminder(local_b)
        dst._now = lambda: T
        assert dst.import_data(copy.deepcopy(backup_s))["reminders"] == 1
        notes = sorted(
            str(r["note"])
            for r in dst._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        )
        assert "nA" not in notes, notes
        assert "editedA" in notes and "nB" in notes, notes
        assert dst.import_data(copy.deepcopy(backup_s))["reminders"] == 0
    finally:
        dst.close()


# ---------------------------------------------------------------- [10]
def _plan_backup():
    return {
        "source_id": "c" * 32,
        "visit_records": [{
            "id": 1, "profile": "妈妈", "visit_date": "2026-12-01",
            "diagnosis": "高血压", "department": "", "doctor": "",
            "facility": "", "advice": "", "prescription": "",
            "next_followup_date": "2026-12-12",
            "followup_appointment_id": 0, "followup_reminder_id": 1,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": "2026-12-11", "session_id": "",
            "note": "复诊 2026-12-12", "advance_days": 1,
            "repeat_days": 0, "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }],
    }


def test_reminder_only_link_stale_plan_not_reattached(tmp_path):
    # 本地已改期后重导旧备份：旧计划提醒不能重新挂回
    # （第一百五十四轮 [10]）
    st = _store(tmp_path, "s10")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(_plan_backup()))
        v = st._conn.execute(
            "SELECT id FROM visit_records"
        ).fetchone()
        st._now = lambda: T2
        st.update_visit_record_partial(
            int(v["id"]), next_followup_date="2027-01-11"
        )
        st._now = lambda: T
        st.import_data(copy.deepcopy(_plan_backup()))
        v2 = st._conn.execute(
            "SELECT next_followup_date, followup_reminder_id"
            " FROM visit_records"
        ).fetchone()
        assert str(v2["next_followup_date"]) == "2027-01-11"
        assert int(v2["followup_reminder_id"] or 0) == 0
    finally:
        st.close()


def test_reminder_only_link_same_plan_reattached(tmp_path):
    st = _store(tmp_path, "s10b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(_plan_backup()))
        st.import_data(copy.deepcopy(_plan_backup()))
        v = st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records"
        ).fetchone()
        assert int(v["followup_reminder_id"] or 0) == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("每周5-6天", 5 / 7),
        ("每周3-4天", 3 / 7),
        ("每周1-5天", 1 / 7),
        ("每周5天", 5 / 7),
        ("每周1-5", 5 / 7),
        ("每周一至周五", 5 / 7),
    ],
)
def test_frequency_week_day_ranges(text, expected):
    # 「每周N-M天」按天数下限解析，不当星期跨度（第一百五十四轮 [11]）
    value = parse_frequency_doses_per_day(text)
    assert value is not None, text
    assert abs(value - expected) < 1e-9, (text, value, expected)


# ---------------------------------------------------------------- [12]
def test_web_null_owner_no_session_keeps_draft():
    # 无当前会话时不清空唯一草稿副本（第一百五十四轮 [12]）
    source = _app_js()
    settle = source[source.index("function settleDraftForSession"):]
    null_branch = settle[settle.index("if (owner === null) {"):]
    block = null_branch[:900]
    assert "els.input.value.trim() && !sessionId" in block, block


# ---------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "text",
    [
        "以为怀孕了，结果没有好办法保住，现在阴道出血",
        "以为怀孕了，结果没有更好的办法保住，现在阴道出血",
        "以为怀孕了，结果没别的办法保住，现在阴道出血",
    ],
)
def test_pregnancy_modal_filler(text):
    # 情态词与结局词之间允许少量修饰（第一百五十四轮 [13]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_plain_denial_control():
    assert _red("之前以为自己怀上了，结果没有，现在阴道出血")[
        "level"
    ] == "none"


# ---------------------------------------------------------------- [14]
def test_import_dedupe_keeps_manual_reminder(tmp_path):
    # 导入去重只删本次导入/谱系提醒，不改写备份外的既有预约
    # （第一百五十四轮 [14]）
    backup_a = {
        "source_id": "d" * 32,
        "visit_records": [{
            "id": 10, "profile": "妈妈", "visit_date": "2026-12-01",
            "diagnosis": "高血压", "department": "", "doctor": "",
            "facility": "", "advice": "", "prescription": "",
            "next_followup_date": "2026-12-20",
            "followup_appointment_id": 0, "followup_reminder_id": 40,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 30, "profile": "妈妈", "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": "2026-12-20T09:00", "status": "upcoming",
            "note": "由就诊记录 #10 自动创建", "owner_visit_id": 10,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 40, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": "2026-12-19", "session_id": "",
            "note": "复诊 2026-12-20", "advance_days": 1,
            "repeat_days": 0, "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }],
    }
    st = _store(tmp_path, "s14")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(backup_a))
        e = st._conn.execute(
            "SELECT id FROM appointments ORDER BY id LIMIT 1"
        ).fetchone()
        eid = int(e["id"])
        st.add_reminder(
            "带医保卡和既往报告", "2026-12-15", note="", profile="妈妈",
            appointment_id=eid,
        )
        backup_b = {
            "source_id": "e" * 32,
            "visit_records": [{
                "id": 50, "profile": "妈妈", "visit_date": "2026-12-01",
                "diagnosis": "高血压", "department": "", "doctor": "",
                "facility": "", "advice": "", "prescription": "",
                "next_followup_date": "2026-12-20",
                "followup_appointment_id": 70, "followup_reminder_id": 80,
                "note": "", "created_at": T, "updated_at": T,
            }],
            "appointments": [{
                "id": 70, "profile": "妈妈", "title": "复诊：高血压",
                "department": "", "doctor": "", "location": "",
                "scheduled_at": "2026-12-20T09:00", "status": "upcoming",
                "note": "由就诊记录 #50 自动创建", "owner_visit_id": 50,
                "created_at": T, "updated_at": T,
            }],
            "reminders": [{
                "id": 80, "profile": "妈妈", "title": "复诊：高血压",
                "due_at": "2026-12-19", "session_id": "",
                "note": "复诊 2026-12-20", "advance_days": 1,
                "repeat_days": 0, "repeat_until": "", "medication_id": 0,
                "vaccination_id": 0, "appointment_id": 70, "done": 0,
                "created_at": T, "updated_at": T,
            }],
        }
        st.import_data(copy.deepcopy(backup_b))
        manual = st._conn.execute(
            "SELECT 1 FROM reminders WHERE title = '带医保卡和既往报告'"
        ).fetchone()
        assert manual is not None
        dup = st._conn.execute(
            "SELECT note, owner_visit_id FROM appointments WHERE id = ?",
            (eid,),
        ).fetchone()
        assert "由就诊记录" in str(dup["note"] or "")
        assert int(dup["owner_visit_id"] or 0) > 0
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def test_web_inflight_read_marker_lifecycle():
    # 在途草稿标记在新打开/失败/重置时清除（第一百五十四轮 [15]）
    source = _app_js()
    assert source.count(
        "safeSessionRemove(INFLIGHT_READ_DRAFT_KEY)"
    ) >= 5
    start = source.index("async function startNewSession()")
    assert "INFLIGHT_READ_DRAFT_KEY" in source[start:start + 1200]
    clear = source.index("function clearCurrentSession()")
    assert "INFLIGHT_READ_DRAFT_KEY" in source[clear:clear + 600]
