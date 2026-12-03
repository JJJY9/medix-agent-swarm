# -*- coding: utf-8 -*-
"""第一百六十二轮审查修复的回归测试。"""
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


def _rem(rid, profile, title, note, due="2026-12-20", advance=0,
         done=0, created=T):
    item = {"profile": profile, "title": title,
            "due_at": due, "session_id": "", "note": note,
            "advance_days": advance, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": done,
            "created_at": created, "updated_at": created}
    if rid is not None:
        item["id"] = rid
    return item


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "半年前停华法林后服用利伐沙班，今天头撞到门框",
        "去年停华法林后服用利伐沙班，今天头撞到门框",
    ],
)
def test_long_stop_keeps_new_anticoagulant(text):
    # 远期停药同句换用的新抗凝药仍按在用处理
    # （第一百六十二轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_long_stop_pure_stop_control():
    assert _red("半年前就停华法林了，今天头撞到门框")["level"] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "心口痛没有了，现在走路胸口就疼",
        "心口痛没有了，现在一活动胸口就疼",
        "心口痛没有了，现在一活动胸口也疼",
        "心口痛没有了，现在一活动胸口开始疼",
    ],
)
def test_chest_synonym_region_revokes_negation(text):
    # 心口/胸口/心前区同一胸痛族（第一百六十二轮 [2]）
    assert "胸痛" in _matches(text), text


def test_cross_region_scene_control():
    assert _red("胸痛没有了，走路腿疼")["level"] == "none"


# ---------------------------------------------------------------- [3][8]
_PAST_HISTORY = {"history": "上次怀孕8周时内裤上有褐色分泌物"}


@pytest.mark.parametrize(
    "text",
    [
        "今天做了白带常规检查",
        "今天白带有点多",
        "最近鼻子分泌物多",
        "今天穿了红色的裙子",
        "今天分泌物有点多",
        "今天肚子上起了红色疹子很痒",
    ],
)
def test_history_past_discharge_irrelevant_complaint(text):
    # 病史既往分泌物 + 无关白带/红色描述不报出血
    # （第一百六十二轮 [3][8]）
    assert _red(text, _PAST_HISTORY)["level"] == "none", text


def test_history_past_discharge_current_bleeding_control():
    assert "孕产期出血" in _matches(
        "今天内裤上有点粉色", {"history": "孕8周"}
    )
    assert "孕产期出血" in _matches(
        "今天白带呈褐色", {"history": "孕8周"}
    )


# ---------------------------------------------------------------- [4][9]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在腰酸痛",
        "胸痛没有了，现在腿刺痛",
        "胸痛没有了，现在牙一阵一阵疼",
        "胸痛没有了，但是膝盖隐隐作痛",
        "胸痛没有了，现在肩膀酸胀痛",
    ],
)
def test_compound_pain_cross_region_keeps_negation(text):
    # 复合痛觉词同样受部位约束（第一百六十二轮 [4][9]）
    assert _red(text)["level"] == "none", text


def test_compound_pain_same_region_control():
    assert "胸痛" in _matches("胸痛没有了，现在还有点隐痛")


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，今天没有一点点出血",
        "孕8周，没有发现一点粉色分泌物",
        "孕8周，没见到一丁点粉色分泌物",
    ],
)
def test_quantifier_negation_generic_bleeding(text):
    # 一点点/一丁点否定同样覆盖通用出血词
    # （第一百六十二轮 [10]）
    assert _red(text)["level"] == "none", text


def test_quantifier_positive_control():
    assert "孕产期出血" in _matches("孕8周，擦的时候有一点点粉色")


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "科普一下什么是胸痛",
        "能科普一下什么是咯血吗",
        "麻烦科普一下什么是胸痛",
    ],
)
def test_plain_popular_science_prefix(text):
    # 「科普一下」纯定义问句不触发急症（第一百六十二轮 [11]）
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [5]
def test_no_id_twin_move_delete_restores(tmp_path):
    # 无 id 同秒孪生改挂+删除：被删记录恢复且再次导入 0
    # （第一百六十二轮 [5]）
    st = _store(tmp_path, "s5")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup = {"reminders": [
            _rem(None, "妈妈", "吃药", "n1", advance=0),
            _rem(None, "爸爸", "吃药", "n2", advance=1),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, profile FROM reminders ORDER BY id"
        ).fetchall()
        mom = next(
            int(r["id"]) for r in rows if r["profile"] == "妈妈"
        )
        dad = next(
            int(r["id"]) for r in rows if r["profile"] == "爸爸"
        )
        st._now = lambda: T2
        st.update_reminder(mom, profile="爸爸")
        st.delete_reminder(dad)
        st._now = lambda: T
        # 第一百六十六轮 [7] 起无 id 行的行级来源侧车可认领改挂的
        # 存活行：被删记录补回且不再产生重复副本（此前歧义下补插 2 条）
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = st._conn.execute(
            "SELECT profile, note, advance_days FROM reminders"
        ).fetchall()
        assert any(
            str(r["profile"]) == "爸爸" and str(r["note"]) == "n2"
            and int(r["advance_days"]) == 1
            for r in rows
        )
        assert any(str(r["note"]) == "n1" for r in rows)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_no_id_twin_rename_delete_converges(tmp_path):
    # 无 id 同秒孪生改名+删除：被删记录恢复；无 id 歧义下
    # 允许一次重复副本（宁重复勿丢）并应迅速收敛
    # （第一百六十二轮 [12]）
    st = _store(tmp_path, "s12")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _rem(None, "妈妈", "吃药", "n1", advance=0),
            _rem(None, "妈妈", "吃药", "n2", advance=1),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id FROM reminders ORDER BY id"
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        st._now = lambda: T2
        st.update_reminder(ids[0], title="改标题")
        st.delete_reminder(ids[1])
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = st._conn.execute(
            "SELECT note, advance_days FROM reminders"
        ).fetchall()
        assert any(
            str(r["note"]) == "n2" and int(r["advance_days"]) == 1
            for r in rows
        )
        st.import_data(copy.deepcopy(backup))
        count1 = st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0]
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        count2 = st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0]
        assert count1 == count2
    finally:
        st.close()


# ---------------------------------------------------------------- [6][7][13]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每周五到六天，每天2次", 10 / 7),
        ("每周五至六天，每天2次", 10 / 7),
        ("每周四到五天，每天两次", 8 / 7),
        ("每周三到四次", 3 / 7),
        ("每周5-6天，每天2次", 10 / 7),
        ("每日早中晚各一次", 3.0),
        ("每日早晚各一次", 2.0),
        ("每日早中晚各服一次", 3.0),
        ("每日两次（早晚各一次）", 2.0),
        ("一周三天，每天两次", 6 / 7),
        ("一周5天，每天2次", 10 / 7),
        ("一周五天，每天两次", 10 / 7),
        ("每周三天，每天两次", 6 / 7),
    ],
)
def test_frequency_chinese_ranges_and_parts_of_day(text, expected):
    # 中文天数区间/时段枚举/裸一周N天（第一百六十二轮 [6][7][13]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [14][15]
def test_web_overflow_discard_flag():
    # 清空输入标记+flush/reassign 同步清理溢出槽
    # （第一百六十二轮 [14]）
    source = _app_js()
    assert "let draftOverflowAbandoned = false;" in source
    assert "draftOverflowAbandoned = !els.input.value.trim();" in source
    flush = source[
        source.index("function flushDraftNow()"):
        source.index("window.addEventListener('pagehide'")
    ]
    # 归属守卫见第一百六十九轮 [8]：只清理属于当前会话的槽
    assert "draftOverflowAbandoned" in flush
    assert "draftOverflowOwnedByCurrentSession()" in flush
    assert "safeSessionRemove(DRAFT_OVERFLOW_KEY);" in flush
    reassign = source[
        source.index("function reassignDraftToCurrentSession()"):
        source.index("function clearDraft()")
    ]
    assert "draftOverflowAbandoned" in reassign
    assert "draftOverflowOwnedByCurrentSession()" in reassign


def test_web_send_takeover_saves_truncated_tail():
    # 接管分支截断的尾部写回溢出槽（第一百六十二轮 [15]）
    source = _app_js()
    start = source.index("async function send(")
    block = source[start:start + 30000]
    assert block.count("restoredText.slice(2000)") >= 2
    # 第一百六十五轮 [14] 起尾部写入收敛到 appendDraftOverflow
    assert block.count("appendDraftOverflow(") >= 2
    assert block.count(
        "输入内容超过 2000 字，已截断，请确认后发送"
    ) >= 2
