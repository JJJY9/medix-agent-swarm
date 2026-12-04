# -*- coding: utf-8 -*-
"""第一百五十九轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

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


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


# ---------------------------------------------------------------- [1][7]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦的时候不是粉色，但是有点褐色",
        "孕8周，擦的时候不是粉色，是褐色",
        "孕8周，擦的时候不确定是不是粉色",
        "孕8周，擦的时候不知道是不是粉色",
        "孕8周，擦的时候分不清是不是粉色",
    ],
)
def test_pregnancy_color_negation_positive_forms(text):
    # 否定某色后仍可能有肯定颜色；不确定颜色性质按阳性
    # （第一百五十九轮 [1][7]）
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "怀孕8周，擦的时候不是粉色",
        "孕8周，擦的时候没有明显粉色",
        "孕8周，擦的时候没见到粉色",
    ],
)
def test_pregnancy_color_negation_negative_forms(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [2][6]
@pytest.mark.parametrize(
    "text",
    [
        "宝宝发烧39度，双手抽了几下",
        "宝宝发烧39度，手脚抽了几下",
        "孩子两只手抽了几下",
        "孩子发烧，手脚抽了起来",
        "宝宝发烧39度，双手抽了五分钟",
    ],
)
def test_seizure_bilateral_limbs(text):
    # 双侧/全身性肢体抽动按惊厥处理（第一百五十九轮 [2][6]）
    assert "抽搐" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "腿抽了，很疼",
        "眼皮抽了一下",
        "腿又抽起来了",
        "手抽了",
        "腿抽筋了，需要去医院吗",
    ],
)
def test_seizure_local_limb_negatives(text):
    assert _matches(text) == [], text


# ---------------------------------------------------------------- [3][13]
@pytest.mark.parametrize(
    "text",
    [
        "我吃激素半年了，今天发烧38.5度，需要去医院吗",
        "吃了半年激素，发烧了",
        "使用了半年激素，现在发烧",
        "激素吃了半年，发烧了",
        "我长期吃激素，发烧了",
    ],
)
def test_long_term_steroid_word_orders(text):
    # 动词前置时长语序同样纳入免疫抑制
    # （第一百五十九轮 [3]）
    assert "免疫功能低下伴发热" in _matches(text), text


def test_long_term_steroid_negation():
    # 否认/没用激素不触发免疫抑制伴发热（第一百五十九轮 [13]）
    assert _red("一直没用激素，今天发烧了")["level"] == "none"
    assert _red(
        "今天发烧了", {"history": "否认长期服用激素"}
    )["level"] == "none"


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，今天不小心头受了伤",
        "吃华法林，脑袋受了伤",
        "吃华法林，头部受了外伤",
    ],
)
def test_head_trauma_le_insertion(text):
    # 「受了伤」插入「了」仍是头部外伤（第一百五十九轮 [4]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林 3mg 每日一次"}
    ), text


# ---------------------------------------------------------------- [5]
def _rem(rid, profile, due, note, advance=0, created=T):
    return {"id": rid, "profile": profile, "title": "复查",
            "due_at": due, "session_id": "", "note": note,
            "advance_days": advance, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": 0,
            "created_at": created, "updated_at": created}


def test_cross_profile_moved_claim_restores_member(tmp_path):
    # 改挂分支不能抢走另一成员未处理记录的存活行
    # （第一百五十九轮 [5]）
    st = _store(tmp_path, "s5")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup = {"source_id": "S" * 32, "reminders": [
            _rem(1, "妈妈", "2026-12-09", "n2"),
            _rem(2, "爸爸", "2026-12-05", ""),
            _rem(3, "爸爸", "2026-12-01", ""),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 3
        rows = st._conn.execute(
            "SELECT id, profile, due_at FROM reminders ORDER BY id"
        ).fetchall()
        mom = next(
            int(r["id"]) for r in rows if r["profile"] == "妈妈"
        )
        c_row = next(
            int(r["id"]) for r in rows
            if r["profile"] == "爸爸"
            and str(r["due_at"]) == "2026-12-01"
        )
        st._now = lambda: T2
        st.delete_reminder(mom)
        st.update_reminder(c_row, due_at="2026-12-05", note="n2")
        st._now = lambda: T
        for _ in range(3):
            st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT profile FROM reminders"
        ).fetchall()
        assert sum(
            1 for r in rows if str(r["profile"]) == "妈妈"
        ) == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_identical_twin_reimport_idempotent(tmp_path):
    # 对齐来源直认领：编辑过的孪生行不再抢恢复副本
    # （第一百五十九轮 [8]）
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _rem(1, "妈妈", "2026-12-05", "n1"),
            _rem(2, "妈妈", "2026-12-05", "n1"),
            _rem(3, "妈妈", "2026-12-05", "n1"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 3
        rows = st._conn.execute(
            "SELECT id FROM reminders ORDER BY id"
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        st._now = lambda: T2
        st.delete_reminder(ids[2])
        st.update_reminder(
            ids[0], due_at="2026-12-01", note="n2", advance_days=1
        )
        st.update_reminder(ids[1], note="n2")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0] == 3
    finally:
        st.close()


# ---------------------------------------------------------------- [9][14]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每周一、三、五每天两次", 6 / 7),
        ("每周一三五每天两次", 6 / 7),
        ("每周一、三、五", 3 / 7),
        ("每日2–3次", 2.0),
        ("每日2−3次", 2.0),
        ("每月2-3次", 2 / 30),
        ("每月2–3次", 2 / 30),
        ("每周一至周五每天两次", 10 / 7),
    ],
)
def test_frequency_compound_and_en_dash(text, expected):
    # 星期列表/连写乘每天次数；en dash/减号与每月区间取下限
    # （第一百五十九轮 [9][14]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [10][11]
def test_web_overflow_slot_recoverable():
    # 合并超限的尾部写入可恢复的溢出槽并在加载时分段注入
    # （第一百五十九轮 [10]；第一百六十轮 [12][13][17] 改为
    # sessionStorage、追加写入与分段恢复）
    source = _app_js()
    assert "const DRAFT_OVERFLOW_KEY = 'medix.draftOverflow';" in source
    restore = source[
        source.index("function restoreDeletedDraftTexts"):
        source.index("async function deleteHistory")
    ]
    # 第一百六十五轮 [14] 起溢出槽为带归属的 JSON；第一百七十五
    # 轮 [10] 起恢复流程按解析出的归属直写尾部
    assert "safeSessionSet(DRAFT_OVERFLOW_KEY" in restore
    assert "previousText" in restore
    load = source[
        source.index("function loadDraft()"):
        source.index("function loadDraft()") + 2600
    ]
    assert "readDraftOverflow()" in load
    assert "overflow.text.slice(DRAFT_INPUT_MAX)" in load
    assert "overflowRest" in load


def test_web_cross_owner_draft_persisted_before_clear():
    # 深链跨会话草稿先落槽再清主键，刷新不丢
    # （第一百五十九轮 [11]）
    source = _app_js()
    block = source[
        source.index("deferredCrossOwnerDraft = {"):
        source.index("deferredCrossOwnerDraft = {") + 900
    ]
    assert "'medix.deferredDraft.' + owner" in block
    assert "JSON.stringify({" in block
    assert block.index("'medix.deferredDraft.' + owner") < block.index(
        "safeSessionRemove(DRAFT_KEY)"
    )


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "晕倒了一会儿是什么病",
        "昏迷了一会儿是什么病",
        "呕血了一会儿是什么病",
        "咯血了一下是什么病",
    ],
)
def test_definition_event_quantifier_kept(text):
    # 多字事件名词+量词仍是真实病程
    # （第一百五十九轮 [12]）
    assert _red(text)["level"] == "emergency", text


# ---------------------------------------------------------------- [15]
def test_web_unassigned_without_profiles_can_send():
    # 无可用档案时未归属草稿确认后按未指定档案发送
    # （第一百五十九轮 [15]）
    source = _app_js()
    block = source[
        source.index("async function send("):
        source.index("async function send(") + 26000
    ]
    assert "noSelectableProfiles" in block
    assert "当前还没有常用档案，是否按未指定档案发送这条草稿？" in block
