# -*- coding: utf-8 -*-
"""第一百五十一轮审查修复的回归测试。"""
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


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "无咳嗽、今天抽搐了",
        "无胸痛、然后呼吸困难",
        "无胸痛、今天咯血",
    ],
)
def test_enum_negation_time_clause_positive(text):
    # 顿号后接时间/顺序词是新分句，不是被否定的枚举项
    # （第一百五十一轮 [1]）
    assert _red(text)["level"] == "emergency", text


def test_enum_negation_fever_time_clause():
    assert "3 个月以下婴儿发热" in _matches(
        "无发热、今天发烧了", {"age": "2个月"}
    )
    assert "免疫功能低下伴发热" in _matches(
        "无发热、今天发烧了", {"history": "化疗后"}
    )


def test_enum_negation_plain_still_negated():
    # 裸症状枚举仍整体否定（既有契约）
    assert _red("无发热、咳嗽、胸痛")["level"] == "none"
    assert "3 个月以下婴儿发热" not in _matches(
        "无发热、咳嗽、胸痛", {"age": "2个月"}
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text,title",
    [
        ("华法林停了半年，现在每天吃一片（2.5mg），能吃布洛芬吗",
         "华法林与非甾体抗炎药"),
        ("华法林停了半年，现在每天吃一片/次，能吃布洛芬吗",
         "华法林与非甾体抗炎药"),
        ("甲氨蝶呤停了半年，现在每天吃一片（10mg），能吃布洛芬吗",
         "甲氨蝶呤与非甾体抗炎药"),
        ("华法林停了半年，现在每天吃一片（2.5mg）抗凝药，能吃布洛芬吗",
         "华法林与非甾体抗炎药"),
    ],
)
def test_restart_bracket_dose_or_category(text, title):
    # 括号剂量/片次后缀/类别词不是他药宾语（第一百五十一轮 [2]）
    assert title in _alerts(text, {}), text


# ---------------------------------------------------------------- [3]
def test_twin_delete_edit_reimport_restores_deleted(tmp_path):
    # 同秒孪生「删一改一」重导：被删记录必须补回，且之后幂等
    # （第一百五十一轮 [3]）
    src = _store(tmp_path, "src3")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("买药", "2026-12-04", note="n0", profile="妈妈")
        src.add_reminder("喝水", "2026-12-03", note="n1", profile="妈妈")
        src.add_reminder("喝水", "2026-12-03", note="n2", profile="妈妈")
        src.delete_reminder(1)
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst3")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rid = int(st._conn.execute(
            "SELECT id FROM reminders WHERE note='n1'"
        ).fetchone()[0])
        st._now = lambda: T2
        st.delete_reminder(rid)
        n2id = int(st._conn.execute(
            "SELECT id FROM reminders WHERE note='n2'"
        ).fetchone()[0])
        st.update_reminder(n2id, note="brandnew", advance_days=3)
        st.import_data(copy.deepcopy(backup))
        notes = [
            str(row["note"])
            for row in st._conn.execute(
                "SELECT note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert "n1" in notes, notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [4]
def test_fever_feature_question_with_course_kept():
    # 特征问句同样接入病程/求助/患者语境（第一百五十一轮 [4]）
    assert "3 个月以下婴儿发热" in _matches(
        "发烧有哪些原因，已经两天了", {"age": "2个月"}
    )
    assert "免疫功能低下伴发热" in _matches(
        "我在化疗，发烧有哪些症状", {"history": "化疗中"}
    )


def test_fever_feature_question_plain_science():
    assert _red("发烧有哪些症状", {"age": "2个月"})["level"] == "none"


# ---------------------------------------------------------------- [5]
def test_restart_fraction_dose_triage():
    # 分诊续用宾语剥离同样支持中文分数（第一百五十一轮 [5]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停了半年，现在每天吃四分之一片，今天头撞到门框"
    )
    assert "免疫功能低下伴发热" in _matches(
        "甲氨蝶呤停了半年，现在每天吃四分之一片，发烧了"
    )


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "以为怀孕了，结果没能保住，现在阴道出血",
        "以为怀孕了，结果没能够保住，现在阴道出血",
        "以为怀孕了，结果没保得住，现在阴道出血",
    ],
)
def test_pregnancy_loss_modal_not_negated(text):
    # 情态/得字补语的真实妊娠结局不是假设-否定
    # （第一百五十一轮 [6]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_assumption_negation_control():
    assert _red("之前以为自己怀上了，结果没有，现在阴道出血")[
        "level"
    ] == "none"


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "看了篇文章，说胸痛要警惕",
        "刷到一个视频，讲抽搐要马上送医院",
        "网上看到一条新闻，说咯血可能是肺癌",
    ],
)
def test_media_quote_across_comma_dropped(text):
    # 媒体词与引述谓词被逗号拆开时仍是科普内容
    # （第一百五十一轮 [7]）
    assert _red(text)["level"] == "none", text


def test_media_quote_then_patient_symptom_kept():
    assert "胸痛" in _matches("看了篇文章，说胸痛要警惕，我现在胸痛")


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "什么是胸痛和呼吸困难",
        "什么是咯血和呕血",
        "请解释一下胸痛和呼吸困难",
    ],
)
def test_definition_prefix_multi_symptom_science(text):
    # 定义引导问句不因多症状并列变成主诉（第一百五十一轮 [8]）
    assert _red(text)["level"] == "none", text


def test_definition_prefix_patient_context_kept():
    assert "胸痛" in _matches("请解释一下我爸胸痛怎么办")


# ---------------------------------------------------------------- [9]
def test_twin_updated_sibling_reimport_idempotent(tmp_path):
    # 备份自身含更新痕迹的孪生不触发保留集重复补插
    # （第一百五十一轮 [9]）
    src = _store(tmp_path, "src9")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_appointment(
            "妈妈", "拿药", scheduled_at="2026-12-03T09:00",
            status="upcoming", note="old",
        )
        src.add_appointment(
            "妈妈", "拿药", scheduled_at="2026-12-03T09:00",
            status="completed", note="",
        )
        src._now = lambda: T2
        src.update_appointment_partial(1, note="edited-later")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst9")
    try:
        st._now = lambda: T
        st.add_appointment(
            "妈妈", "本地备忘", scheduled_at="2027-01-01T09:00"
        )
        assert st.import_data(copy.deepcopy(backup))["appointments"] == 2
        assert st.import_data(copy.deepcopy(backup))["appointments"] == 0
        assert st.import_data(copy.deepcopy(backup))["appointments"] == 0
        total = st._conn.execute(
            "SELECT COUNT(*) FROM appointments"
        ).fetchone()[0]
        assert total == 3, total
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_half_linked_reminder_delete_writes_tombstone(tmp_path):
    # 半挂接就诊（fa=0）的当前计划提醒删除必须写墓碑，安排复诊
    # 不能复活（第一百五十一轮 [10]）
    st = _store(tmp_path, "s10")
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
        r = st.add_reminder(
            "复诊：高血压", "2027-01-01", note="复诊 2027-01-01",
            profile="妈妈", appointment_id=0,
        )
        rid = int(r["id"])
        st.set_visit_followup_links(vid, 0, rid)
        st.delete_reminder(rid)
        assert str(st.get_app_state(f"reminder_deleted_{aid}") or "")
        assert str(
            st.get_app_state(f"reminder_deleted_plan_{aid}") or ""
        ) == "2027-01-01"
    finally:
        st.close()


def test_stale_detached_reminder_no_tombstone(tmp_path):
    # 真正的旧计划提醒（计划日既非预约日也非就诊复诊日）不写墓碑
    # （round121 [10] 契约）
    st = _store(tmp_path, "s10b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        v = st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-02-01",
        )
        vid = int(v["id"])
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-12T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=0,
        )
        aid = int(a["id"])
        r = st.add_reminder(
            "复诊：高血压", "2027-01-05", note="复诊 2027-01-05",
            profile="妈妈", appointment_id=0,
        )
        rid = int(r["id"])
        st.set_visit_followup_links(vid, 0, rid)
        st.delete_reminder(rid)
        assert not str(st.get_app_state(f"reminder_deleted_{aid}") or "")
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("每周一至周五", 5 / 7),
        ("每周1-5", 5 / 7),
        ("每周1、3、5", 3 / 7),
        ("每周2、4、6", 3 / 7),
        ("每周一、周四", 2 / 7),
    ],
)
def test_frequency_weekday_range_and_numeric_list(text, expected):
    # 工作日区间与数字星期列表不再被截成一天
    # （第一百五十一轮 [11]）
    value = parse_frequency_doses_per_day(text)
    assert value is not None, text
    assert abs(value - expected) < 1e-9, (text, value, expected)


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("隔周一次", 1 / 14),
        ("每隔周一次", 1 / 14),
        ("隔一周一次", 1 / 14),
        ("隔周两次", 2 / 14),
        ("两周一次", 1 / 14),
    ],
)
def test_frequency_every_other_week(text, expected):
    # 隔周 != 每周（第一百五十一轮 [12]）
    value = parse_frequency_doses_per_day(text)
    assert value is not None, text
    assert abs(value - expected) < 1e-9, (text, value, expected)


# ---------------------------------------------------------------- [13]
def test_web_guard_branches_write_draft_owner():
    # 档案守卫回写草稿时保留归属，切换历史会话不再清空主诉
    # （第一百五十一轮 [13]）
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    markers = (
        "输入框混有两位患者的文本",
        "输入框草稿尚未选择档案，请先选择档案后再发送",
        "取消确认后保留未归属哨兵",
        "原档案已删除，是否把这段草稿改挂到当前档案",
        "原档案已删除：请先选择档案并整体改写",
        "保留草稿及档案归属：再次回车仍要被拦截",
        "已跳过刚完成的重复问题，其余内容已放回输入框",
    )
    for marker in markers:
        idx = source.find(marker)
        assert idx >= 0, marker
        window = source[max(0, idx - 700): idx + 700]
        assert "DRAFT_OWNER_KEY" in window, (marker, window[-200:])


def test_web_draft_owner_writes_present():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert source.count("DRAFT_OWNER_KEY") >= 29
