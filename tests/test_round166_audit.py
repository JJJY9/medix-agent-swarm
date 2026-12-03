# -*- coding: utf-8 -*-
"""第一百六十六轮审查修复的回归测试。"""
import copy
import json
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"
COAG = {"medications": "华法林"}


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


def _rem(rid, profile, note="n1", advance=0):
    return {"id": rid, "profile": profile, "title": "吃药",
            "due_at": "2026-12-20", "session_id": "", "note": note,
            "advance_days": advance, "repeat_days": 0, "repeat_until": "",
            "medication_id": 0, "vaccination_id": 0, "appointment_id": 0,
            "done": 0, "created_at": T, "updated_at": T}


def _med(rid, profile, name, note, dose="100mg"):
    item = {"profile": profile, "name": name, "dose": dose,
            "frequency": "每日1次", "note": note, "active": 1,
            "stock": None, "stock_unit": "", "low_stock_threshold": 0,
            "expiry_date": "", "started_at": "2026-05-01",
            "stopped_at": "", "stop_reason": "", "resumed_at": "",
            "created_at": T, "updated_at": T}
    if rid is not None:
        item["id"] = rid
    return item


# ---------------------------------------------------------------- [1][13]
@pytest.mark.parametrize(
    "text",
    [
        "今天头让人打了一拳",
        "今天头给门夹了",
        "今天头让人敲了一下",
        "今天头给门撞了",
        "头让人拍了一砖",
        "脑袋让人打了一拳",
    ],
)
def test_head_trauma_passive_hit_verbs(text):
    # 给/让/叫 被动同样接 打/夹/敲/拍/击（第一百六十六轮 [1][13]）
    assert "抗凝治疗期间头部外伤" in _matches(text, COAG), text


def test_head_trauma_passive_controls():
    assert "抗凝治疗期间头部外伤" in _matches("今天头被门夹了", COAG)
    assert _red("头在打转", COAG)["level"] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "怀孕8周，不确定白带有没有红",
        "怀孕8周，不确定白带有没有带点红",
        "怀孕8周，不确定白带有没有红了",
    ],
)
def test_bare_red_uncertainty(text):
    # 「有没有红」是不确定阳性，不是否定（第一百六十六轮 [2]）
    assert "孕产期出血" in _matches(text), text


def test_bare_red_uncertainty_controls():
    assert "孕产期出血" in _matches("怀孕8周，不确定白带有没有粉色")
    assert _red("怀孕8周，白带没有红")["level"] == "none"


# ---------------------------------------------------------------- [5][12]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停药快半个月了，今天头撞到门框",
        "华法林停药快15天了，今天头撞到门框",
        "华法林停药将近15天了，今天头撞到门框",
        "华法林停药接近15天了，今天头撞到门框",
    ],
)
def test_stop_window_almost_modifiers(text):
    # 快/将近/接近 threshold 仍是近期停药（第一百六十六轮 [5][12]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_stop_window_almost_controls():
    assert _red("华法林停了15天，今天头撞到门框")["level"] == "none"
    assert _red("华法林停药快一年了，今天头撞到门框")["level"] == "none"
    assert check_medication_safety(
        "华法林停药快半个月了，能吃布洛芬吗"
    ).get("level") == "warning"
    assert check_medication_safety(
        "华法林停药15天了，能吃布洛芬吗"
    ).get("level") == "none"


# ---------------------------------------------------------------- [6][14]
def test_english_since_last_year():
    # since last year 是远期停药，不当近期窗口（第一百六十六轮 [6][14]）
    assert _red(
        "今天头撞到门框",
        {"history": "I have not taken warfarin since last year"},
    )["level"] == "none"
    assert _red(
        "今天头撞到门框",
        {"history": "I have not taken warfarin since last week"},
    )["level"] != "none"


def test_english_since_medication_safety():
    assert check_medication_safety(
        "I have not taken warfarin since last year. "
        "Can I take ibuprofen?"
    ).get("level") == "none"
    assert check_medication_safety(
        "I have not taken warfarin since last week. "
        "Can I take ibuprofen?"
    ).get("level") == "warning"


# ---------------------------------------------------------------- [3]
def test_renamed_medication_log_restored_on_reimport(tmp_path):
    # 导出后改名再重导：打卡按旧药名仍恢复到同一行
    # （第一百六十六轮 [3]）
    st = _store(tmp_path, "s166a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        med = st.add_medication(
            "妈妈", "药A", dose="100mg", frequency="每日1次",
            started_at="2026-05-01",
        )
        log = st.add_medication_log(
            med["id"], taken_at="2026-06-01T07:00:00"
        )
        backup = st.export_data()
        st.update_medication(med["id"], name="药B")
        st.delete_medication_log(log["id"])
        res = st.import_data(copy.deepcopy(backup))
        assert res["medication_logs"] == 1
        assert res["invalid"] == 0
        count = st._conn.execute(
            "SELECT COUNT(*) AS n FROM medication_logs"
        ).fetchone()[0]
        assert count == 1
    finally:
        st.close()


def test_moved_medication_log_restored_on_reimport(tmp_path):
    st = _store(tmp_path, "s166b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        med = st.add_medication(
            "妈妈", "药A", dose="100mg", frequency="每日1次",
            started_at="2026-05-01",
        )
        st.add_medication_log(med["id"], taken_at="2026-06-01T07:00:00")
        backup = st.export_data()
        st.update_medication(med["id"], profile="爸爸")
        res = st.import_data(copy.deepcopy(backup))
        assert res["invalid"] == 0
        # 打卡跟随备份记录恢复（原行或补插副本均可）
        count = st._conn.execute(
            "SELECT COUNT(*) AS n FROM medication_logs"
        ).fetchone()[0]
        assert count >= 1
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def test_duplicate_key_history_attaches(tmp_path):
    # 重复主键备份的被去重用药也进入候选表，历史行首次导入即挂接
    # （第一百六十六轮 [15]）
    st = _store(tmp_path, "s166c")
    try:
        st._now = lambda: T
        backup = {
            "source_id": "install-A",
            "exported_at": "2026-06-01T08:00:00",
            "medications": [
                _med(7, "爸爸", "药A", ""),
                _med(7, "妈妈", "药B", ""),
            ],
            "medication_history": [
                {"medication_id": 7, "profile": "妈妈",
                 "action": "update", "detail": "剂量 50mg → 100mg",
                 "changed_at": "2026-06-01T07:30:00"},
            ],
        }
        res = st.import_data(copy.deepcopy(backup))
        assert res["medication_history"] == 1
        assert res["invalid"] == 0
        row = st._conn.execute(
            "SELECT h.profile FROM medication_history h"
            " JOIN medications m ON m.id = h.medication_id"
        ).fetchone()
        assert row is not None and str(row["profile"]) == "妈妈"
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
def test_identical_duplicate_key_converges(tmp_path):
    # 跨档案完全同内容的重复主键孪生：改挂+删除后重导不无界增长
    # （第一百六十六轮 [7]）
    st = _store(tmp_path, "s166d")
    try:
        st._now = lambda: T
        backup = {"reminders": [
            _rem(1, "妈妈"),
            _rem(1, "爸爸"),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, profile FROM reminders ORDER BY id"
        ).fetchall()
        mom = next(
            int(r["id"]) for r in rows if str(r["profile"]) == "妈妈"
        )
        dad = next(
            int(r["id"]) for r in rows if str(r["profile"]) == "爸爸"
        )
        st._now = lambda: T2
        st.update_reminder(mom, profile="爸爸")
        st.delete_reminder(dad)
        st._now = lambda: T
        counts = []
        for _ in range(6):
            st.import_data(copy.deepcopy(backup))
            counts.append(st._conn.execute(
                "SELECT COUNT(*) AS n FROM reminders"
            ).fetchone()[0])
        assert counts[1:] == [counts[1]] * 5, counts
        assert counts[-1] <= counts[0] + 1, counts
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_risk_text_newline_normalization():
    # 换行/零宽空格不能绕过风险等级对象名词守卫
    # （第一百六十六轮 [8]）
    from api_server import parse_risk_level

    assert parse_risk_level("超声提示低危\n结节，定期随访即可。") == ""
    assert parse_risk_level("属于高危\n行为，建议检测。") == ""
    assert parse_risk_level(
        "超声提示低危" + chr(0x200B) + "结节，定期随访即可。"
    ) == ""
    assert parse_risk_level("风险等级：高危。请立即前往急诊。") == "high"


# ---------------------------------------------------------------- [4][10]
def test_web_clear_draft_keeps_overflow():
    # 提交/切换会话不清溢出槽，超长草稿尾部仍可恢复
    # （第一百六十六轮 [4][10]）
    source = _app_js()
    clear = source[
        source.index("function clearDraft()"):
        source.index("function settleDraftForSession(")
    ]
    assert "safeSessionRemove(DRAFT_OVERFLOW_KEY);" not in clear
    assert "draftOverflowAbandoned" in clear


# ---------------------------------------------------------------- [9][11]
def test_web_profile_alias_reuse_invalidated():
    # 旧名被新档案复用时别名解析失效，跨档案守卫不放行
    # （第一百六十六轮 [9][11]）
    source = _app_js()
    assert "const realProfileNames = new Set();" in source
    resolve = source[
        source.index("function resolveProfileAliasName("):
        source.index("function profilesAliasEqual(")
    ]
    assert "realProfileNames.has(value)" in resolve
    refresh = source[
        source.index("function refreshProfileOptions("):
        source.index("function refreshProfileOptions(") + 600
    ]
    assert "realProfileNames.clear();" in refresh
    assert "realProfileNames.add(String(profileName));" in refresh
