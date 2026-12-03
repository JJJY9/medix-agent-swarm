# -*- coding: utf-8 -*-
"""第一百六十三轮审查修复的回归测试。"""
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


def _rem(rid, title, note, advance=0, due="2026-12-20", created=T):
    item = {"profile": "妈妈", "title": title, "due_at": due,
            "session_id": "", "note": note, "advance_days": advance,
            "repeat_days": 0, "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": 0,
            "created_at": created, "updated_at": created}
    if rid is not None:
        item["id"] = rid
    return item


def _med(rid, name, note, created=T):
    item = {"profile": "妈妈", "name": name, "dose": "100mg",
            "frequency": "每日1次", "note": note, "active": 1,
            "stock": None, "stock_unit": "", "low_stock_threshold": 0,
            "expiry_date": "", "started_at": "2026-05-01",
            "stopped_at": "", "stop_reason": "", "resumed_at": "",
            "created_at": created, "updated_at": created}
    if rid is not None:
        item["id"] = rid
    return item


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "一活动胸口就疼",
        "深呼吸时胸口就疼",
        "胸口又开始疼了",
        "我这两天一活动胸口就疼",
        "胸口马上疼",
        "胸口开始疼",
    ],
)
def test_chest_adverb_variants(text):
    # 部位与疼/痛之间的就/开始/马上等副词同样命中胸痛
    # （第一百六十三轮 [1]）
    assert "胸痛" in _matches(text), text


def test_chest_adverb_negative_control():
    assert _red("胸口不疼")["level"] == "none"
    assert _red("胸口没疼")["level"] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize("verb", ["改服", "换服", "换为"])
def test_switch_medication_verbs(verb):
    # 换药动词改服/换服/换为与 medication_safety 同口径
    # （第一百六十三轮 [2]）
    text = f"停用华法林半年后{verb}利伐沙班，今天头撞到门框"
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_switch_medication_verbs_context_route():
    assert "抗凝治疗期间头部外伤" in _matches(
        "今天头撞到门框",
        {"medications": "半年前停华法林后改服利伐沙班"},
    )


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "半年前停华法林后没再吃药，今天头撞到门框",
        "半年前停华法林后没吃任何药，今天头撞到门框",
        "半年前停华法林后没吃什么药，今天头撞到门框",
    ],
)
def test_long_stop_then_no_medicine_not_diet(text):
    # 远期停药后的「没再吃药」是停药而不是忌口
    # （第一百六十三轮 [3]）
    assert _red(text)["level"] == "none", text


def test_long_stop_no_medicine_history_route():
    assert _red(
        "今天头撞到门框",
        {"history": "半年前停华法林后没再吃药"},
    )["level"] == "none"


@pytest.mark.parametrize(
    "text",
    [
        "服用华法林期间不吃其他药，今天头撞到门框",
        "服用华法林期间不吃青菜，今天头撞到门框",
    ],
)
def test_diet_restriction_keeps_drug_active(text):
    # 没有停药语境的忌口（不吃其他药/青菜）不否定同句在用药物
    # （第一百六十三轮 [3] 对照）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "能解释一下什么是胸痛吗",
        "能介绍一下脑出血吗",
        "请教一下什么是胸痛",
        "能问一下什么是胸痛吗",
        "帮我介绍一下脑出血",
    ],
)
def test_educational_modal_prefixes(text):
    # 情态/客套前缀后的定义问句仍是科普提问
    # （第一百六十三轮 [4]）
    assert _red(text)["level"] == "none", text


def test_educational_modal_keeps_patient_description():
    assert "胸痛" in _matches("能解释一下我胸口疼是怎么回事吗")
    assert "胸痛" in _matches("介绍一下我爸胸痛的情况")


# ---------------------------------------------------------------- [9]
_PREGNANCY_HISTORY = {"history": "上次怀孕8周时内裤上有褐色分泌物"}


@pytest.mark.parametrize(
    "text",
    [
        "今天分泌物多了一些，有点粉色",
        "今天阴道分泌物增多，呈淡粉色",
        "今天白带有点粉",
        "今天白带发红",
    ],
)
def test_pregnancy_discharge_gate_loosened(text):
    # 颜色与分泌物之间允许插入修饰，谓语式发红/有点粉同样算数
    # （第一百六十三轮 [9]）
    assert "孕产期出血" in _matches(text, _PREGNANCY_HISTORY), text


@pytest.mark.parametrize(
    "text",
    [
        "今天做了白带常规检查",
        "今天白带有点多",
        "今天分泌物有点多",
        "今天肚子上起了红色疹子很痒",
        "今天穿了红色的裙子",
        "今天分泌物有点多，吃了红色火龙果",
        "今天白带有点多，想喝红糖水",
    ],
)
def test_pregnancy_discharge_gate_negative_controls(text):
    # 无关白带/红色词与饮食词不报孕产期出血（第一百六十三轮 [9]）
    assert _red(text, _PREGNANCY_HISTORY)["level"] == "none", text


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病，躺不下",
        "胸痛是什么病，没法平躺",
        "胸痛躺不下是什么病",
        "胸痛是什么病，无法平躺",
    ],
)
def test_orthopnea_synonyms_revoke_definition(text):
    # 端坐呼吸口语同义词在定义问句同一口径下保留主诉
    # （第一百六十三轮 [10]）
    assert "胸痛" in _matches(text), text


def test_orthopnea_synonym_existing_control():
    assert "胸痛" in _matches("胸痛是什么病，不能平躺")


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    ("complaint", "history"),
    [
        ("今天头撞到门框", "半年前停华法林后吃利伐沙班，吃了三个月就停了"),
        ("今天发烧38度", "半年前停甲氨蝶呤后吃泼尼松三个月也停了"),
    ],
)
def test_continued_fragment_honors_later_stop(complaint, history):
    # 换药续用片段随后再次停药时不复活抗凝/免疫抑制状态
    # （第一百六十三轮 [11]）
    assert _red(complaint, {"history": history})["level"] == "none"


def test_continued_fragment_inline_later_stop():
    text = (
        "半年前停华法林后吃利伐沙班，"
        "吃了三个月就停了，今天头撞到门框"
    )
    assert _red(text)["level"] == "none"


def test_continued_fragment_without_stop_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "半年前停华法林后服用利伐沙班，今天头撞到门框"
    )


# ---------------------------------------------------------------- [5]
def test_duplicate_key_backup_recovers_reminder(tmp_path):
    # 重复主键备份去重后：删真主键行、改被去重行，重导必须补回
    # 被删记录，且后续导入收敛为 0（第一百六十三轮 [5]）
    st = _store(tmp_path, "s51")
    try:
        st._now = lambda: T
        backup = {"reminders": [
            _rem(1, "吃药", "n1", advance=0),
            _rem(1, "复查", "n2", advance=1),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, title FROM reminders ORDER BY id"
        ).fetchall()
        deduped = next(
            int(r["id"]) for r in rows if str(r["title"]) == "复查"
        )
        true_row = next(
            int(r["id"]) for r in rows if str(r["title"]) == "吃药"
        )
        st._now = lambda: T2
        st.update_reminder(deduped, note="nx")
        st.delete_reminder(true_row)
        st._now = lambda: T
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT title, note, advance_days FROM reminders"
        ).fetchall()
        assert any(
            str(r["title"]) == "吃药" and str(r["note"]) == "n1"
            and int(r["advance_days"]) == 0
            for r in rows
        )
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


def test_duplicate_key_backup_recovers_medication(tmp_path):
    st = _store(tmp_path, "s52")
    try:
        st._now = lambda: T
        backup = {"medications": [
            _med(1, "药A", "m1"),
            _med(1, "药B", "m2"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["medications"] == 2
        rows = st._conn.execute(
            "SELECT id, name FROM medications ORDER BY id"
        ).fetchall()
        deduped = next(
            int(r["id"]) for r in rows if str(r["name"]) == "药B"
        )
        true_row = next(
            int(r["id"]) for r in rows if str(r["name"]) == "药A"
        )
        st._now = lambda: T2
        st.update_medication(deduped, name="改药名")
        st.delete_medication(true_row)
        st._now = lambda: T
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT name, note FROM medications"
        ).fetchall()
        assert any(
            str(r["name"]) == "药A" and str(r["note"]) == "m1"
            for r in rows
        )
        assert st.import_data(copy.deepcopy(backup))["medications"] == 0
    finally:
        st.close()


def test_unique_key_backup_control(tmp_path):
    # 唯一主键备份（对照组）同样恢复且收敛
    st = _store(tmp_path, "s53")
    try:
        st._now = lambda: T
        backup = {"reminders": [
            _rem(1, "吃药", "n1", advance=0),
            _rem(2, "复查", "n2", advance=1),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, title FROM reminders ORDER BY id"
        ).fetchall()
        deduped = next(
            int(r["id"]) for r in rows if str(r["title"]) == "复查"
        )
        true_row = next(
            int(r["id"]) for r in rows if str(r["title"]) == "吃药"
        )
        st._now = lambda: T2
        st.update_reminder(deduped, note="nx")
        st.delete_reminder(true_row)
        st._now = lambda: T
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT title, note FROM reminders"
        ).fetchall()
        assert any(
            str(r["title"]) == "吃药" and str(r["note"]) == "n1"
            for r in rows
        )
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日服三次", 3.0),
        ("每日服用三次", 3.0),
        ("每天吃三次", 3.0),
        ("每日服2次", 2.0),
        ("每天吃药三次", 3.0),
        ("每日三次", 3.0),
        ("每日一次", 1.0),
        ("每日一片", 1.0),
    ],
)
def test_daily_frequency_with_embedded_verb(text, expected):
    # 每日频次夹动词仍按次数解析，不回落成每日一次
    # （第一百六十三轮 [6]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每周5天，每天早晚各一次", 10 / 7),
        ("每周一三五，每天早晚各一次", 6 / 7),
        ("隔天早晚各一次", 1.0),
        ("每3天早晚各一次", 2 / 3),
        ("隔天两次", 1.0),
        ("每3天两次", 2 / 3),
        ("每周三次", 3 / 7),
    ],
)
def test_parts_of_day_in_combined_frequency(text, expected):
    # 时段枚举在每周/隔天组合频次中同样乘每日次数
    # （第一百六十三轮 [7]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [12][13]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日早晨晚上各一次", 2.0),
        ("每天早晨晚上各服一次", 2.0),
        ("每日早上晚上各一次", 2.0),
        ("每日早中晚各一次", 3.0),
        ("每日早晚各一次", 2.0),
        ("每日三餐各一次", 3.0),
    ],
)
def test_parts_of_day_slot_counts(text, expected):
    # 早晨+晚上是两个时段，不能按字符集合数成三个
    # （第一百六十三轮 [12][13]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [8]
def test_web_deleted_takeover_persists_draft():
    # 删除会话接管后的合并文本必须落盘为无归属草稿并解除脱离态，
    # 否则 pagehide 清理会把它连同草稿一起删掉
    # （第一百六十三轮 [8]；第一百六十四轮 [11] 增加 force 参数，
    # 会话已删除时的默认落盘语义不变）
    source = _app_js()
    helper = source[
        source.index("function persistDeletedTakeoverDraft("):
        source.index("function adoptedSessionUnrenderedDraft()")
    ]
    assert "if (sessionId && !force) return;" in helper
    assert "safeSessionSet(DRAFT_KEY, els.input.value);" in helper
    assert "safeSessionSet(DRAFT_OWNER_KEY, '');" in helper
    assert "detachedComposerText = '';" in helper
    send = source[source.index("async function send("):]
    assert send[:70000].count("persistDeletedTakeoverDraft(") >= 3
