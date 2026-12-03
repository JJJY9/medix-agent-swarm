# -*- coding: utf-8 -*-
"""第一百六十一轮审查修复的回归测试。"""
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


def _rem(rid, profile, title, note, due, advance=0, done=0,
         created=T, updated=None):
    return {"id": rid, "profile": profile, "title": title,
            "due_at": due, "session_id": "", "note": note,
            "advance_days": advance, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": done,
            "created_at": created, "updated_at": updated or created}


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "怀孕8周，有粉红色分泌物",
        "怀孕8周，有鲜红色分泌物",
        "怀孕8周，白带呈褐色",
        "怀孕8周，有红色分泌物",
        "怀孕8周，有褐色白带",
    ],
)
def test_pregnancy_color_words_and_discharge(text):
    # 粉红色/鲜红色/红色与「白带」（第一百六十一轮 [1]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_discharge_history_context():
    assert "孕产期出血" in _matches(
        "今天白带呈褐色", {"history": "孕8周"}
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在还有点隐痛",
        "胸痛没有了，现在隐隐作痛",
        "胸痛没有了，现在还有点钝痛",
        "胸痛没有了，现在一阵一阵疼",
    ],
)
def test_trailing_negation_compound_pain(text):
    # 复合痛觉词撤销后置否定（第一百六十一轮 [2]）
    assert "胸痛" in _matches(text), text


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "华法林没吃，已经停了三天了，今天头撞到门框",
        "华法林没吃，停了三天了，今天头撞到门框",
        "华法林没吃，三天没吃了，今天头撞到门框",
    ],
)
def test_missed_dose_gap_stop_variants(text):
    # 跨分句近期停药时长同样按抗凝状态
    # （第一百六十一轮 [4]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "history",
    [
        "上次怀孕8周时内裤上有褐色分泌物",
        "孕8周，上次内裤上有褐色分泌物",
        "2025年怀孕期间擦的时候有点粉色，后来保住了",
    ],
)
def test_history_past_discharge_not_current(history):
    # 病史里的既往颜色分泌物描述不算本次出血
    # （第一百六十一轮 [5]）
    assert _red("今天有点头疼", {"history": history})["level"] == "none"


def test_history_past_discharge_current_complaint_control():
    assert "孕产期出血" in _matches(
        "今天内裤上有点粉色", {"history": "孕8周"}
    )


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "呼吸困难是什么病，不能平躺",
        "胸痛是什么病，不能平躺",
        "胸痛是什么病，不能平卧",
    ],
)
def test_definition_orthopnea_synonyms(text):
    # 不能平躺/不能平卧等同端坐呼吸（第一百六十一轮 [6]）
    assert _red(text)["level"] == "emergency", text


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "半年前就把华法林停了，今天头撞到门框",
        "半年前就停华法林了，今天头撞到门框",
        "两年前就停华法林了，今天头撞到门框",
    ],
)
def test_long_stop_time_preceding(text):
    # 时间前置的远期停药不按抗凝状态处理
    # （第一百六十一轮 [7]）
    assert _red(text)["level"] == "none", text


def test_long_stop_existing_control():
    assert _red("我停华法林已经两年了，今天头撞到门框")["level"] == "none"


# ---------------------------------------------------------------- [8]
def test_moved_renamed_reimport_idempotent(tmp_path):
    # 改挂+改名提醒连续两次重导保持幂等（第一百六十一轮 [8]）
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st.add_reminder("占位一", "2025-12-01", note="f1",
                        profile="妈妈")
        st.add_reminder("占位二", "2025-12-02", note="f2",
                        profile="妈妈")
        st._now = lambda: T
        backup = {"reminders": [
            _rem(1, "妈妈", "用药：阿司匹林", "n1", "2026-12-01"),
            _rem(2, "妈妈", "用药：阿司匹林", "n3", "2026-12-02",
                 advance=1),
            _rem(3, "妈妈", "复查", "", "2026-12-03", advance=1),
            _rem(4, "妈妈", "用药：阿司匹林", "n2", "2026-12-02",
                 advance=2),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 4
        rows = st._conn.execute(
            "SELECT id, note, due_at FROM reminders WHERE created_at = ?"
            " ORDER BY id", (T,)
        ).fetchall()
        raw2 = next(
            int(r["id"]) for r in rows
            if str(r["note"]) == "n3"
            and str(r["due_at"]) == "2026-12-02"
        )
        raw4 = next(
            int(r["id"]) for r in rows if str(r["note"]) == "n2"
        )
        st._now = lambda: T2
        st.update_reminder(raw2, profile="爸爸", title="改标题")
        st.delete_reminder(raw4)
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        count1 = st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0]
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        count2 = st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0]
        assert count1 == count2
        moved = st._conn.execute(
            "SELECT title, profile FROM reminders"
            " WHERE due_at = '2026-12-02' AND note = 'n3'"
        ).fetchall()
        assert any(
            str(r["title"]) == "改标题" and str(r["profile"]) == "爸爸"
            for r in moved
        )
    finally:
        st.close()


# ---------------------------------------------------------------- [3]
def test_twin_moved_rescheduled_restores_original(tmp_path):
    # 同秒孪生改挂+改期后被删记录在原档案恢复
    # （第一百六十一轮 [3]）
    st = _store(tmp_path, "s3")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup = {"source_id": "S" * 32, "reminders": [
            _rem(1, "爸爸", "用药：阿司匹林", "n2", "2026-12-02"),
            _rem(2, "爸爸", "复查", "n3", "2026-12-02"),
            _rem(3, "妈妈", "复查", "n3", "2026-12-02"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 3
        rows = st._conn.execute(
            "SELECT id, profile, title FROM reminders ORDER BY id"
        ).fetchall()
        mom = next(
            int(r["id"]) for r in rows
            if r["profile"] == "妈妈" and str(r["title"]) == "复查"
        )
        dad_review = next(
            int(r["id"]) for r in rows
            if r["profile"] == "爸爸" and str(r["title"]) == "复查"
        )
        st._now = lambda: T2
        st.update_reminder(mom, profile="爸爸", due_at="2026-12-25")
        st.delete_reminder(dad_review)
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = st._conn.execute(
            "SELECT profile, title, due_at, note FROM reminders"
        ).fetchall()
        assert any(
            str(r["profile"]) == "爸爸"
            and str(r["due_at"]) == "2026-12-02"
            and str(r["note"]) == "n3"
            for r in rows
        )
        assert not any(
            str(r["profile"]) == "妈妈" for r in rows
        )
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9][10][14]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每周5-6天，每天2次", 10 / 7),
        ("每周2~3天每天2次", 4 / 7),
        ("每周1至5天每天2次", 2 / 7),
        ("隔天两次", 1.0),
        ("每隔一天两次", 1.0),
        ("每两天三次", 1.5),
        ("每3天两次", 2 / 3),
        ("隔天一次", 0.5),
        ("每3天一次", 1 / 3),
        ("隔一天一次", 0.5),
        ("隔一天吃一次", 0.5),
    ],
)
def test_frequency_ranges_and_alternate_days(text, expected):
    # 天数区间/隔天/隔一天保留明确次数
    # （第一百六十一轮 [9][10][14]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [11][15]
def test_web_restore_composer_saves_truncated_tail():
    # 启动/失败恢复截断的尾部写回溢出槽（第一百六十一轮 [11]）
    source = _app_js()
    block = source[
        source.index("function restoreComposer(question)"):
        source.index("function restoreComposer(question)") + 1500
    ]
    assert "DRAFT_OVERFLOW_KEY" in block
    assert "merged.slice(limit)" in block


def test_web_cleared_input_discards_overflow():
    # 用户主动清空输入时丢弃溢出草稿尾部（第一百六十一轮 [15]）
    source = _app_js()
    start = source.index("function saveDraft()")
    block = source[start:start + 2600]
    assert "safeSessionRemove(DRAFT_OVERFLOW_KEY);" in block
    assert block.index(
        "safeSessionRemove(DRAFT_OWNER_KEY);"
    ) < block.index("safeSessionRemove(DRAFT_OVERFLOW_KEY);")
