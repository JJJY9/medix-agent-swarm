# -*- coding: utf-8 -*-
"""第一百六十四轮审查修复的回归测试。"""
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


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def _med(rid, name, note, dose="100mg", freq="每日1次", started="2026-05-01"):
    return {"id": rid, "profile": "妈妈", "name": name, "dose": dose,
            "frequency": freq, "note": note, "active": 1,
            "stock": None, "stock_unit": "", "low_stock_threshold": 0,
            "expiry_date": "", "started_at": started,
            "stopped_at": "", "stop_reason": "", "resumed_at": "",
            "created_at": T, "updated_at": T}


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("能解释一下胸口疼是怎么回事吗", "胸痛"),
        ("可以解释一下咯血是怎么回事吗", "咯血"),
        ("能说明一下呕血是怎么回事吗", "呕血"),
        ("能解释一下黑便是怎么回事吗", "消化道出血征象"),
        ("能说明一下呼吸困难是怎么回事吗", "呼吸困难"),
        ("麻烦解释一下抽搐是怎么回事", "抽搐"),
        ("能解释一下一侧肢体无力是怎么回事吗", "单侧肢体无力"),
    ],
)
def test_modal_cause_question_keeps_symptom(text, match):
    # 情态前缀的原因问句不能把无主语的真实主诉整句滤掉
    # （第一百六十四轮 [1]）
    assert match in _matches(text), text


def test_modal_cause_question_controls():
    assert _red("能解释一下什么是胸痛吗")["level"] == "none"
    assert "胸痛" in _matches("胸口疼是怎么回事")
    assert "胸痛" in _matches("能解释一下我胸口疼是怎么回事吗")


# ---------------------------------------------------------------- [2][12]
@pytest.mark.parametrize(
    "text",
    [
        "怀孕8周，今天白带发红",
        "怀孕8周，今天白带有点粉",
        "怀孕8周，今天分泌物发红",
        "怀孕8周，今天分泌物有点粉",
        "怀孕8周，今天分泌物增多，呈淡红色",
    ],
)
def test_current_pregnancy_predicate_discharge(text):
    # 当前妊娠 + 谓语式颜色分泌物同样是孕产期出血
    # （第一百六十四轮 [2]）
    assert "孕产期出血" in _matches(text), text


def test_history_pregnancy_predicate_discharge():
    assert "孕产期出血" in _matches(
        "今天白带发红", {"history": "怀孕8周"}
    )


@pytest.mark.parametrize(
    "text",
    [
        "白带增多，外阴有点红",
        "分泌物多，外阴有点红，瘙痒",
        "白带多，阴道口发红",
        "分泌物有点多，外阴发红",
        "阴道分泌物多，外阴微红",
    ],
)
def test_discharge_window_stops_at_other_parts(text):
    # 外阴/阴道口/皮肤的颜色不属于分泌物：不报孕产期出血
    # （第一百六十四轮 [12]）
    context = {"history": "上次怀孕8周时内裤上有褐色分泌物"}
    assert _red(text, context)["level"] == "none", text


def test_discharge_negation_control():
    assert _red("怀孕8周，今天白带没有发红")["level"] == "none"
    assert "孕产期出血" in _matches("怀孕8周，今天白带是粉色的")


# ---------------------------------------------------------------- [6]
def test_unrelated_stop_not_attributed_to_continued_drug():
    # 停了阿司匹林不代表利伐沙班已停：仍报抗凝+头外伤
    # （第一百六十四轮 [6]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "今天头撞到门框",
        {"history": "半年前停华法林后服用利伐沙班，吃了三个月就停了阿司匹林"},
    )


def test_continued_drug_stop_control():
    assert _red(
        "今天头撞到门框",
        {"history": "半年前停华法林后服用利伐沙班，吃了三个月就停了"},
    )["level"] == "none"


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了30天，今天头撞到门框",
        "停用华法林20天，今天头撞到门框",
        "华法林停药100天，今天头撞到门框",
        "华法林停了两周半，今天头撞到门框",
        "华法林已经停用15天了，今天头撞到门框",
        "15天前停用华法林，今天头撞到门框",
        "停用华法林115天，今天头撞到门框",
    ],
)
def test_long_stop_days_beyond_recent_window(text):
    # 15 天以上/两周半的停药按远期停药处理，不复活抗凝状态
    # （第一百六十四轮 [7]）
    assert _red(text)["level"] == "none", text


def test_long_stop_immune_suppression_days():
    assert _red("甲氨蝶呤停了30天，今天发烧39度")["level"] == "none"


@pytest.mark.parametrize(
    "text",
    [
        "华法林停了10天，今天头撞到门框",
        "华法林停了14天，今天头撞到门框",
        "华法林停了两周，今天头撞到门框",
        "华法林停了一周半，今天头撞到门框",
        "华法林停了两天，今天头撞到门框",
    ],
)
def test_recent_stop_window_kept(text):
    # ≤14 天/≤两周仍按近期停药保守按在用处理（对照）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "history",
    [
        "I have not been taking warfarin for two years",
        "I haven't taken warfarin for two years",
        "warfarin has been off for two years",
    ],
)
def test_english_stop_forms(history):
    # have not been taking / haven't taken / 药名前置 been off
    # 都识别为已停用（第一百六十四轮 [8]）
    assert _red("今天头撞到门框", {"history": history})["level"] == "none"


def test_english_stop_forms_controls():
    assert _red(
        "今天头撞到门框",
        {"history": "I stopped taking warfarin two years ago"},
    )["level"] == "none"
    assert _red(
        "今天头撞到门框",
        {"history": "I have been off warfarin for two years"},
    )["level"] == "none"


def test_english_stop_medication_safety():
    for question in (
        "I have not been taking warfarin for two years. "
        "Can I take ibuprofen?",
        "I haven't taken warfarin for two years. Can I take ibuprofen?",
        "warfarin has been off for two years. Can I take ibuprofen?",
    ):
        assert check_medication_safety(question).get("level") == "none"
    assert check_medication_safety(
        "I am taking warfarin. Can I take ibuprofen?"
    ).get("level") == "warning"


# ---------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "history",
    [
        "半年前停华法林后吃利伐沙班，吃了三个月后停药了",
        "半年前停华法林后吃利伐沙班，三个月后就停药了",
        "半年前停华法林后吃利伐沙班，吃了三个月，后来就停了",
    ],
)
def test_stop_after_use_connectors(history):
    # 吃了三个月后停药/三个月后就停药/后来就停了都算已停
    # （第一百六十四轮 [13]）
    assert _red("今天头撞到门框", {"history": history})["level"] == "none"


def test_stop_after_use_control():
    assert _red(
        "今天头撞到门框",
        {"history": "半年前停华法林后吃利伐沙班，吃了三个月就停了"},
    )["level"] == "none"


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日三餐后各一次", 3.0),
        ("每日三餐饭后各一次", 3.0),
        ("每日早晚饭后各一次", 2.0),
        ("每日早、晚各一次", 2.0),
        ("每日早和晚各一次", 2.0),
        ("每日三餐各一次", 3.0),
        ("每日早晚各一次", 2.0),
    ],
)
def test_parts_of_day_with_meal_suffix_and_connectors(text, expected):
    # 时段枚举可带 饭后/餐后 尾缀与连接符（第一百六十四轮 [4]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [5][14]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每周服用三次", 3 / 7),
        ("每周服三次", 3 / 7),
        ("隔天服两次", 1.0),
        ("每两天服三次", 1.5),
        ("每3天服两次", 2 / 3),
        ("每周5天，每天服2次", 10 / 7),
        ("每周三次", 3 / 7),
        ("隔天两次", 1.0),
        ("每3天两次", 2 / 3),
    ],
)
def test_frequency_verb_slot_in_all_branches(text, expected):
    # 频次词与次数之间夹动词在每周/隔天/每N天分支同样解析
    # （第一百六十四轮 [5][14]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("隔一日一次", 0.5),
        ("每隔一日一次", 0.5),
        ("每隔1日一次", 0.5),
        ("隔日一次", 0.5),
        ("一日一次", 1.0),
    ],
)
def test_bi_daily_variants(text, expected):
    # 隔一日/每隔一日 是隔日频次而不是每日一次
    # （第一百六十四轮 [9]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [3]
def test_duplicate_key_backup_restores_deleted_medication_and_logs(
    tmp_path,
):
    # 三条用药（含重复主键）：改被去重行+删另一条后重导，被删用药
    # 必须补回，打卡历史不能改挂到被编辑的另一条用药
    # （第一百六十四轮 [3]）
    st = _store(tmp_path, "s164")
    try:
        st._now = lambda: T
        backup = {
            "source_id": "install-A",
            "exported_at": "2026-06-01T08:00:30",
            "medications": [
                _med(1, "药A", "m1"),
                _med(1, "药B", "m2", dose="200mg", freq="每日2次",
                     started="2026-05-02"),
                _med(2, "药C", "m3", dose="50mg", started="2026-05-03"),
            ],
            "medication_logs": [
                {"medication_id": 2, "taken_at": "2026-12-01T08:00:00",
                 "note": "吃C"},
            ],
        }
        assert st.import_data(copy.deepcopy(backup))["medications"] == 3
        rows = st._conn.execute(
            "SELECT id, name FROM medications ORDER BY id"
        ).fetchall()
        name_to_id = {str(r["name"]): int(r["id"]) for r in rows}
        st._now = lambda: T2
        st.update_medication(name_to_id["药B"], name="X", note="nx")
        st.delete_medication(name_to_id["药C"])
        st._now = lambda: T
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, name, note FROM medications"
        ).fetchall()
        assert any(
            str(r["name"]) == "药C" and str(r["note"]) == "m3"
            for r in rows
        )
        target = st._conn.execute(
            "SELECT m.name FROM medication_logs l"
            " JOIN medications m ON m.id = l.medication_id"
            " WHERE l.note = '吃C'"
        ).fetchone()
        assert target is not None and str(target["name"]) == "药C"
        assert st.import_data(copy.deepcopy(backup))["medications"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_web_rejected_guard_discards_inflight():
    # 草稿档案守卫拒绝后必须撤销本次的 INFLIGHT 快照
    # （第一百六十四轮 [10]）
    source = _app_js()
    helper = source[
        source.index("function discardRejectedInflightQuestion(question)"):
        source.index("function flushDraftNow()")
    ]
    assert "safeSessionRemove(INFLIGHT_QUESTION_KEY);" in helper
    assert "data.question" in helper
    send = source[source.index("async function send("):]
    assert send[:70000].count(
        "discardRejectedInflightQuestion(question);"
    ) >= 7


# ---------------------------------------------------------------- [11]
def test_web_launch_failure_forces_draft_persist():
    # 新建会诊失败分支强制落盘无归属草稿，刷新不丢等待期草稿
    # （第一百六十四轮 [11]）
    source = _app_js()
    helper = source[
        source.index("function persistDeletedTakeoverDraft(force = false)"):
        source.index("function adoptedSessionUnrenderedDraft()")
    ]
    assert "if (sessionId && !force) return;" in helper
    send = source[source.index("async function send("):]
    assert "persistDeletedTakeoverDraft(true);" in send[:8000]
