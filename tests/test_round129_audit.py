# -*- coding: utf-8 -*-
"""第一百二十九轮审查修复的回归测试。"""
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:00:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _titles(result):
    return [a.get("title") for a in result.get("alerts") or []]


def _day(off):
    return (datetime.now().date() + timedelta(days=off)).strftime("%Y-%m-%d")


@pytest.fixture
def patched_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("MEDIX_SKIP_WARMUP", "1")
    st = _store(tmp_path, "st")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    try:
        yield st
    finally:
        st.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text,label",
    [
        ("孕妇抽搐见于什么病", "抽搐"),
        ("孕早期出血见于什么病", "孕产期出血"),
        ("产后出血见于什么病", "孕产期出血"),
        ("孕早期出血的原因有哪些", "孕产期出血"),
    ],
)
def test_mid_q_pregnancy_unconditional(text, label):
    # 「见于什么病」与「是什么病」同口径保留孕产主诉（第一百二十九轮 [1]）
    r = _red(text)
    assert label in r["matches"], r


def test_mid_q_plain_control():
    assert _red("胸痛见于什么病")["level"] == "none"


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病，该去医院看看吗",
        "咯血是什么病，该去医院检查吗",
        "胸痛是什么病，该看医生吗",
    ],
)
def test_help_verb_gai(text):
    # 「该去医院看看吗」是求助（第一百二十九轮 [4]）
    assert _red(text)["matches"], _red(text)


def test_help_gai_statement_control():
    assert _red("胸痛是什么病，明天该去医院体检")["level"] == "none"


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "meds",
    [
        "warfarin stopped last Monday",
        "warfarin stopped this week",
        "warfarin stopped this Monday",
    ],
)
def test_english_weekday_recent(meds):
    # stopped last Monday/this week 按近期停药（第一百二十九轮 [5]）
    result = check_medication_safety("牙疼，能吃布洛芬吗", {"medications": meds})
    assert "华法林与非甾体抗炎药" in _titles(result), result


def test_english_weekday_far_control():
    result = check_medication_safety(
        "牙疼，能吃布洛芬吗",
        {"medications": "warfarin stopped two years ago"},
    )
    assert result["level"] == "none", result


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text,ctx",
    [
        ("孩子头磕到桌角", {"age": "35岁", "medications": "华法林"}),
        ("孩子发烧39度", {"age": "35岁", "history": "化疗中"}),
        ("宝宝发烧39度", {"age": "35岁", "history": "化疗中"}),
        ("娃头磕到桌角", {"age": "35岁", "medications": "华法林"}),
        ("我家孩子发烧39度", {"age": "35岁", "history": "化疗中"}),
    ],
)
def test_adult_bare_child_is_family(text, ctx):
    # 成人档案下裸「孩子/宝宝」是家属（第一百二十九轮 [6]）
    assert _red(text, ctx)["level"] == "none", _red(text, ctx)


def test_child_profile_bare_child_is_patient():
    ctx = {"age": "8岁", "history": "化疗中"}
    assert _red("孩子发烧39度", ctx)["level"] == "emergency"
    assert _red("宝宝发烧39度", ctx)["level"] == "emergency"


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "meds",
    [
        "华法林 1颗（已停用两年）",
        "华法林 每天一片（已停用两年）",
        "华法林 每周一次（已停用两年）",
    ],
)
def test_bracket_dose_frequency_stop(meds):
    # 括号停药标注的内联剂量补新单位/频次（第一百二十九轮 [11]）
    r = _red("今天头撞到门框", {"age": "40岁", "medications": meds})
    assert r["level"] == "none", (meds, r)
    result = check_medication_safety(
        "我头疼能吃布洛芬吗", {"medications": meds}
    )
    assert result["level"] == "none", (meds, result)


def test_bracket_dose_frequency_other_drug_control():
    # 他药分句的停药标注不能抹掉本药
    result = check_medication_safety(
        "华法林没吃完，阿司匹林 每天一片（已停用两年），能吃布洛芬吗",
        {},
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result


# ---------------------------------------------------------------- [13][14]
@pytest.mark.parametrize("days", ["30天", "15天", "五周", "四周"])
def test_no_eat_suffix_long_stop(days):
    # 超过 14 天/2 周的「不吃了」按远期停药（第一百二十九轮 [13][14]）
    result = check_medication_safety(
        "牙疼，能吃布洛芬吗", {"medications": f"华法林不吃了{days}了"}
    )
    assert result["level"] == "none", (days, result)
    r = _red(f"华法林不吃了{days}了，今天头撞到门框")
    assert r["level"] == "none", (days, r)


@pytest.mark.parametrize("days", ["两天", "14天", "两周"])
def test_no_eat_suffix_recent_control(days):
    result = check_medication_safety(
        "牙疼，能吃布洛芬吗", {"medications": f"华法林不吃了{days}了"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result


# ---------------------------------------------------------------- [10]
def test_reopen_repeat_chain_mixed_descendants(patched_store):
    # 链含已完成中间后代+待办末代：恢复不 500，已完成保留、
    # 待办删除（第一百二十九轮 [10]）
    st = patched_store
    st.save_profile("妈妈", {"age": "60"})
    r1 = st.add_reminder(
        "吃药", "2027-07-01", note="每日", profile="妈妈", repeat_days=1,
    )
    r1_id = int(r1["id"])
    st.complete_reminder_with_repeat(r1_id)
    mid_id = int(
        st._conn.execute(
            "SELECT id FROM reminders WHERE repeats_from = ?", (r1_id,)
        ).fetchone()["id"]
    )
    st.complete_reminder_with_repeat(mid_id)
    tail_id = int(
        st._conn.execute(
            "SELECT id FROM reminders WHERE repeats_from = ?", (mid_id,)
        ).fetchone()["id"]
    )
    client = TestClient(api_server.app)
    resp = client.post(f"/api/reminders/{r1_id}/reopen")
    assert resp.status_code == 200, resp.text
    assert int(st.get_reminder(r1_id)["done"]) == 0
    assert st.get_reminder(mid_id) is not None
    assert int(st.get_reminder(mid_id)["done"]) == 1
    assert st.get_reminder(tail_id) is None
    assert client.post(f"/api/reminders/{r1_id}/reopen").status_code == 200


# ---------------------------------------------------------------- [2]
# ---------------------------------------------------------------- [3]
# ---------------------------------------------------------------- [7]
# 设计取舍（第一百二十九轮 [2][3][7]）：同秒提醒的尾字段打平归属、
# 漂移库改挂认领与「完成+改期」链接清理存在互斥契约（round50/62/83/96
# 已固定相反语义），保留既有契约，不在本轮修复。

# ---------------------------------------------------------------- [8][12][9]
def test_web_rename_keeps_context():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "let pendingRenamedProfile = '';" in source
    assert "pendingRenamedProfile = data.name;" in source
    assert "if (desired === undefined && current && !profiles[current]) {" in source
    assert "if (desired === undefined && pendingRenamedProfile) {" in source


def test_web_send_deeplink_keeps_context():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    # 第一百五十二轮 [16]：提交瞬间补恢复的空深链会话单独成支，
    # 不再落入「清空上下文」分支
    assert "else if (!restoredInflightDraft && sendInFlight) {" in source
    assert "else if (!restoredInflightDraft) {" in source
    assert "提交瞬间的" in source
