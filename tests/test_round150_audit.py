# -*- coding: utf-8 -*-
"""第一百五十轮审查修复的回归测试。"""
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
T2 = "2026-06-02T10:00:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "以为怀孕了，结果没有保住，现在阴道出血",
        "以为怀孕了，结果没有孕囊，现在肚子疼阴道出血",
        "怀疑自己怀孕了，结果没有保住，现在肚子疼阴道出血",
        "以为怀上了，结果没有保住，现在阴道出血",
    ],
)
def test_pregnancy_loss_outcome_not_negated(text):
    # 「没有保住/没有孕囊」是真实妊娠结局，不是假设-否定
    # （第一百五十轮 [1]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_loss_fetal_heart_control():
    assert "孕产期出血" in _matches(
        "以为怀孕了，结果没有胎心，现在阴道出血"
    )


def test_pregnancy_assumption_negation_still_negation():
    # 第十九轮 [11] 契约：假设-否定仍不是当前妊娠
    assert _red("之前以为自己怀上了，结果没有，现在阴道出血")[
        "level"
    ] == "none"
    assert _red("之前以为怀上了，结果是月经，现在阴道出血")[
        "level"
    ] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "dose",
    ["2.5mg", "3mg", "一片半", "1.5片", "1/4片", "四分之一片", "两片半"],
)
def test_restart_dose_forms_keep_anticoagulation(dose):
    # 小数/分数/半片剂量是续用本药，不能判成他药
    # （第一百五十轮 [2]）
    assert "华法林与非甾体抗炎药" in _alerts(
        f"华法林停了半年，现在每天吃{dose}，能吃布洛芬吗", {}
    ), dose


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text,ctx,alert",
    [
        ("我在化疗，发烧了是什么原因", {"history": "化疗中"},
         "免疫功能低下伴发热"),
        ("我在吃甲氨蝶呤，发烧了是什么原因", {}, "免疫功能低下伴发热"),
        ("发烧了是什么原因", {"age": "2个月"}, "3 个月以下婴儿发热"),
    ],
)
def test_fever_event_cue_keeps_patient_context(text, ctx, alert):
    # 「发烧了」是已发生事件，化疗/婴儿档案下不能当纯科普
    # （第一百五十轮 [3]）
    assert alert in _matches(text, ctx), text


# ---------------------------------------------------------------- [4]
def test_foreign_backup_reimport_idempotent_after_edit(tmp_path):
    # 外来源备份重复导入：上一轮补插的精确副本必须被认领，
    # 不能每次导入都补插（第一百五十轮 [4]）
    src = _store(tmp_path, "src4")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-09", note="n1",
                         profile="妈妈", advance_days=1)
        backup = src.export_data()
    finally:
        src.close()
    old_backup = copy.deepcopy(backup)
    old_backup.pop("source_id", None)
    old_backup.pop("checksum", None)
    st = _store(tmp_path, "dst4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        assert st.import_data(copy.deepcopy(old_backup))["reminders"] == 1
        rid = int(st._conn.execute(
            "SELECT id FROM reminders WHERE title='复查'"
        ).fetchone()[0])
        st._now = lambda: T2
        st.update_reminder(rid, note="已电话确认")
        counts = [
            st.import_data(copy.deepcopy(backup))["reminders"]
            for _ in range(3)
        ]
        assert counts[0] == 1
        assert counts[1] == 0, counts
        assert counts[2] == 0, counts
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def test_web_messages_read_timestamp_field():
    # 消息接口返回 timestamp；读取不存在的 created_at 会让已落库
    # 问答被判未落库而重复发送（第一百五十轮 [5]）
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert source.count(
        "message.timestamp || message.created_at"
    ) >= 2
    # 每一处读取都要带 timestamp 兜底，不能裸读 created_at
    assert source.count("message.created_at") == source.count(
        "message.timestamp || message.created_at"
    )


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text,ctx",
    [
        ("发烧是什么病，已经两天了", {"age": "2个月"}),
        ("发烧是什么原因，已经两天了", {"age": "2个月"}),
        ("发烧是什么病，要不要去医院", {"age": "2个月"}),
        ("发烧是什么原因，已经两天了", {"history": "白血病，化疗中"}),
    ],
)
def test_fever_definition_with_course_kept(text, ctx):
    # 定义问句后接病程/求助线索时仍建立患者语境（第一百五十轮 [6]）
    assert _red(text, ctx)["level"] == "emergency", text


def test_fever_definition_plain_still_science():
    assert _red("发烧是什么原因", {"age": "2个月"})["level"] == "none"
    assert _red(
        "发烧是什么病", {"history": "白血病，化疗中"}
    )["level"] == "none"


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "以前吃华法林，现在每天早上吃一片阿司匹林，今天头撞到门框",
        "以前吃华法林，现在每天吃一片阿司匹林，今天头撞到门框",
        "华法林停了半年，现在每天一片维生素C，今天头撞到门框",
        "以前吃华法林，现在每天一片阿司匹林，今天头撞到门框",
    ],
)
def test_restart_object_other_drug_not_anticoag(text):
    # 续用宾语是另一种药时不能复活已停药物（第一百五十轮 [7]）
    assert _red(text)["level"] == "none", text


def test_restart_other_drug_object_medication_safety():
    assert _alerts(
        "华法林停了半年，现在每天一片维生素C，能吃布洛芬吗", {}
    ) == []


def test_restart_own_drug_still_anticoagulation():
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停了半年，现在每天吃一片，今天头撞到门框"
    )


# ---------------------------------------------------------------- [8]
def test_same_second_twins_reimport_idempotent(tmp_path):
    # 同秒同内容孪生的主键自认领不能偷走兄弟存活行
    # （第一百五十轮 [8]）
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st.add_reminder("喝水", "2026-12-10", note="x", profile="妈妈")
        rid = int(st._conn.execute(
            "SELECT id FROM reminders WHERE title='喝水'"
        ).fetchone()[0])
        st._now = lambda: T2
        st.update_reminder(rid, note="zz")
        st._now = lambda: T
        twins = {
            "source_id": "f" * 32,
            "profiles": [{"name": "妈妈"}, {"name": "爸爸"}],
            "reminders": [
                {"id": 1, "profile": "爸爸", "title": "吃药",
                 "due_at": "2026-12-09T09:00", "session_id": "",
                 "note": "", "advance_days": 1, "repeat_days": 0,
                 "repeat_until": "", "medication_id": 0,
                 "vaccination_id": 0, "appointment_id": 0, "done": 1,
                 "created_at": T, "updated_at": T},
                {"id": 2, "profile": "爸爸", "title": "吃药",
                 "due_at": "2026-12-09T09:00", "session_id": "",
                 "note": "", "advance_days": 2, "repeat_days": 0,
                 "repeat_until": "", "medication_id": 0,
                 "vaccination_id": 0, "appointment_id": 0, "done": 0,
                 "created_at": T, "updated_at": T},
            ],
        }
        assert st.import_data(copy.deepcopy(twins))["reminders"] == 2
        assert st.import_data(copy.deepcopy(twins))["reminders"] == 0
        assert st.import_data(copy.deepcopy(twins))["reminders"] == 0
        rows = [
            (int(row["advance_days"]), int(row["done"]))
            for row in st._conn.execute(
                "SELECT advance_days, done FROM reminders"
                " WHERE title = '吃药' ORDER BY advance_days"
            ).fetchall()
        ]
        assert rows == [(1, 1), (2, 0)], rows
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("一周一次", 1 / 7),
        ("一周三次", 3 / 7),
        ("两周一次", 1 / 14),
        ("每周一、周四", 2 / 7),
        ("每周一和周四", 2 / 7),
        ("每周一次", 1 / 7),
    ],
)
def test_frequency_bare_week_forms(text, expected):
    # 无「每」写法与周字重复的星期列表同样可解析
    # （第一百五十轮 [9]）
    value = parse_frequency_doses_per_day(text)
    assert value is not None, text
    assert abs(value - expected) < 1e-9, (text, value, expected)


def test_frequency_daily_unchanged():
    assert parse_frequency_doses_per_day("每天一次") == 1.0


# ---------------------------------------------------------------- [10]
def test_abort_reconcile_passes_started_at():
    # 自动对账必须与重试按钮同窗口，且第二次对账等待完成
    # （第一百五十轮 [10]）
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("function scheduleAbortReconcile(")
    block = source[start:start + 1200]
    assert block.count("false, startedAt") >= 2, block
    assert "secondTimer = setTimeout(async () => {" in block


# ---------------------------------------------------------------- [11]
def test_lineage_reminder_not_deleted_without_replacement(tmp_path):
    # 谱系提醒不能在无替代提醒时被后续任意备份删除，本地既有
    # 自动预约的备注/归属也不能被改写（第一百五十轮 [11]）
    st = _store(tmp_path, "s11")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        v = st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-02-01",
        )
        vid = int(v["id"])
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-02-01T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=0,
        )
        aid = int(a["id"])
        r = st.add_reminder(
            "复诊：高血压", "2027-02-01", note="复诊 2027-02-01",
            profile="妈妈", appointment_id=aid,
        )
        rid = int(r["id"])
        # 用户导出并原样导入自己的备份：提醒进入导入谱系
        own = st.export_data()
        st.import_data(copy.deepcopy(own))
        assert str(rid) in st._get_import_origin_map("reminders")
        # 外来源备份：同一就诊 + 一条无提醒的新自动预约
        evil = {
            "source_id": "evil-source-0001",
            "visit_records": [{
                "id": vid, "profile": "妈妈", "appointment_id": 0,
                "visit_date": "2026-12-01", "department": "",
                "doctor": "", "facility": "", "diagnosis": "高血压",
                "advice": "", "prescription": "",
                "next_followup_date": "2027-02-01",
                "followup_appointment_id": 0,
                "followup_reminder_id": 0, "note": "",
                "created_at": T, "updated_at": T,
            }],
            "appointments": [{
                "id": 99, "profile": "妈妈", "title": "复诊：高血压",
                "department": "", "doctor": "", "location": "",
                "scheduled_at": "2027-02-01T09:00", "status": "upcoming",
                "note": f"由就诊记录 #{vid} 自动创建",
                "owner_visit_id": vid,
                "created_at": "2026-06-01T08:00:05",
                "updated_at": "2026-06-01T08:00:05",
            }],
        }
        st.import_data(copy.deepcopy(evil))
        still = st._conn.execute(
            "SELECT id FROM reminders WHERE id = ?", (rid,)
        ).fetchone()
        assert still is not None
        kept = st._conn.execute(
            "SELECT note, owner_visit_id FROM appointments WHERE id = ?",
            (aid,),
        ).fetchone()
        assert "由就诊记录" in str(kept["note"] or "")
        assert int(kept["owner_visit_id"] or 0) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_restart_no_verb_dose_other_drug_triage():
    # 无动词剂量续用同样参与他药归属（第一百五十轮 [12]）
    assert _red("甲氨蝶呤停了半年，现在每天一片维生素C，发烧了")[
        "level"
    ] == "none"


def test_restart_no_verb_own_drug_still_fever_flag():
    assert "免疫功能低下伴发热" in _matches(
        "甲氨蝶呤停了半年，现在每天一片，发烧了"
    )


def test_restart_dose_frequency_synonym_not_other_drug():
    # 「现在每日一次，每次一片」是频次不是他药宾语，
    # 不能被无动词剂量分支当成另一种药（round90 契约）
    assert "抗凝治疗期间头部外伤" in _matches(
        "我以前吃华法林，现在每日一次，每次一片，今天头撞到门框",
        {"age": "40岁"},
    )


# ---------------------------------------------------------------- [13]
def test_adopt_followup_revokes_deletion_tombstone(tmp_path):
    # 系统接管脱钩复诊提醒后必须撤销墓碑，取消→恢复才能重建
    # （第一百五十轮 [13]）
    st = _store(tmp_path, "s13")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        v = st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-01-01",
        )
        vid = int(v["id"])
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-12T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=0,
        )
        aid = int(a["id"])
        r1 = st.add_reminder(
            "复诊：高血压", "2027-01-01", note="复诊 2027-01-01",
            profile="妈妈", appointment_id=0,
        )
        r1id = int(r1["id"])
        st.set_visit_followup_links(vid, 0, r1id)
        r2 = st.add_reminder(
            "复诊：高血压", "2026-12-11", note="手机提醒",
            profile="妈妈", appointment_id=aid,
        )
        st.delete_reminder(int(r2["id"]))
        assert str(
            st.get_app_state(f"reminder_deleted_{aid}") or ""
        )
        assert st.adopt_orphan_followup_reminder(
            r1id, aid, "2027-01-01", "复诊 2027-01-01", "妈妈",
            owner_visit_id=vid,
        )
        assert not str(
            st.get_app_state(f"reminder_deleted_{aid}") or ""
        )
        assert not str(
            st.get_app_state(f"reminder_deleted_plan_{aid}") or ""
        )
        st.update_appointment_partial(
            aid, scheduled_at="2027-01-01T09:00"
        )
        st.update_appointment_partial(aid, status="cancelled")
        st.update_appointment_partial(aid, status="upcoming")
        pending = st._conn.execute(
            "SELECT id FROM reminders WHERE done = 0"
            " AND title LIKE '复诊%'"
        ).fetchall()
        assert pending, "取消→恢复后复诊提醒必须有待办"
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "text",
    ["发烧有哪些症状", "发烧有什么表现", "发烧有哪些原因", "发热有什么危害"],
)
def test_fever_feature_question_science_none(text):
    # 特征问句与 149 科普问句同口径（第一百五十轮 [14]）
    assert _red(text, {"age": "2个月"})["level"] == "none", text
    assert _red(text, {"history": "化疗中"})["level"] == "none", text


def test_fever_feature_question_patient_kept():
    assert "3 个月以下婴儿发热" in _matches(
        "宝宝发烧有哪些症状", {"age": "2个月"}
    )
