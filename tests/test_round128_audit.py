# -*- coding: utf-8 -*-
"""第一百二十八轮审查修复的回归测试。"""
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
CREATED = "2026-06-01T08:00:00"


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
        ("一侧肢体无力见于什么病", "单侧肢体无力"),
        ("活动后胸痛见于什么病", "胸痛"),
        ("夜间胸痛见于什么病", "胸痛"),
        ("突然晕厥见于什么病", "晕厥"),
        ("突然说话不清见于什么病", "言语不清"),
        ("压榨性胸痛的原因有哪些", "胸痛"),
    ],
)
def test_definition_mid_q_keep_cues(text, label):
    # 「见于什么病/的原因有哪些」与「是什么病」同口径保留场景修饰
    # （第一百二十八轮 [1]）
    r = _red(text)
    assert label in r["matches"], r


@pytest.mark.parametrize(
    "text", ["感冒会不会引起胸痛", "心梗会胸痛吗", "胸痛见于什么病"]
)
def test_definition_mid_q_controls(text):
    assert _red(text)["level"] == "none", _red(text)


# ---------------------------------------------------------------- [2]
def test_no_eat_suffix_duration_recent_stop():
    # 「不吃了N天(了)」是近期停药（第一百二十八轮 [2]）
    r = _red("华法林不吃了三天了，今天头撞到门框")
    assert "抗凝治疗期间头部外伤" in r["matches"], r
    result = check_medication_safety(
        "华法林不吃了两天了，能吃布洛芬吗", {}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result


def test_no_eat_bare_control():
    assert _red("华法林不吃了，今天头撞到门框")["level"] == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "meds,msg,label",
    [
        ("warfarin daily, aspirin was stopped 2 years ago",
         "今天头撞到门框", "抗凝治疗期间头部外伤"),
        ("华法林每天一片，阿司匹林已停两年",
         "今天头撞到门框", "抗凝治疗期间头部外伤"),
        ("methotrexate weekly, aspirin was stopped 2 years ago",
         "今天发烧39度", "免疫功能低下伴发热"),
    ],
)
def test_other_drug_stop_attribution(meds, msg, label):
    # 英文/裸「停N年」他药停药句同样按他药归属（第一百二十八轮 [3]）
    r = _red(msg, {"medications": meds})
    assert label in r["matches"], r


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了半年，昨天吃了一颗，今天头撞到门框",
        "华法林停了半年，昨天吃了两粒，今天头撞到门框",
        "华法林停了半年，昨天吃了一片药，今天头撞到门框",
        "华法林停了半年，昨天吃了点药，今天头撞到门框",
    ],
)
def test_restart_dose_noun_forms(text):
    # 一颗/点药等泛称宾语仍是本药续用（第一百二十八轮 [6]）
    r = _red(text, {"age": "40岁"})
    assert "抗凝治疗期间头部外伤" in r["matches"], r


def test_restart_dose_noun_medication():
    result = check_medication_safety(
        "华法林停了半年，昨天吃了一颗，能吃布洛芬吗", {}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病，得去医院看看吗",
        "胸痛是什么病，得去医院检查一下吗",
        "胸痛是什么病，得去医院检查吗",
    ],
)
def test_urgent_help_hospital_suffix(text):
    # 「得去医院看看/检查吗」是求助（第一百二十八轮 [7]）
    assert "胸痛" in _red(text)["matches"], _red(text)


# ---------------------------------------------------------------- [8][13]
@pytest.mark.parametrize(
    "meds",
    [
        "华法林 3mg qd 已停用两年",
        "华法林 3mg 每日一次 已停用两年",
        "华法林 每天一片 已停用两年",
        "华法林 1颗 已停用两年",
        "华法林 1枚 已停用两年",
        "华法林 1贴 已停用两年",
    ],
)
def test_space_dose_units_frequency(meds):
    # 颗/枚/贴 与频次写法同样按停药（第一百二十八轮 [8][13]）
    r = _red("今天头撞到门框", {"age": "40岁", "medications": meds})
    assert r["level"] == "none", (meds, r)
    result = check_medication_safety(
        "我头疼能吃布洛芬吗", {"medications": meds}
    )
    assert result["level"] == "none", (meds, result)


def test_space_dose_units_recent_control():
    r = _red("今天头撞到门框", {"age": "40岁",
                                "medications": "华法林 1颗 停用三天"})
    assert "抗凝治疗期间头部外伤" in r["matches"], r


def test_family_overview_unit_stop(patched_store, monkeypatch):
    st = patched_store
    st.save_profile("妈妈", {"medications": "华法林 1颗 已停用两年，布洛芬"})
    client = TestClient(api_server.app)
    data = client.get("/api/family/overview", params={"days": 7}).json()
    mom = next(m for m in data["profiles"] if m["name"] == "妈妈")
    safety = mom.get("medication_lab_safety") or {}
    assert int(safety.get("count") or 0) == 0, safety


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "meds",
    [
        "warfarin 3mg stopped two years ago",
        "warfarin 3mg was stopped two years ago",
        "warfarin 3mg discontinued 2 years ago",
    ],
)
def test_english_dose_stop(meds):
    # 英文药名与 stopped 之间夹剂量仍按停药（第一百二十八轮 [14]）
    r = _red("今天头撞到门框", {"medications": meds})
    assert r["level"] == "none", (meds, r)
    result = check_medication_safety(
        "我头疼能吃布洛芬吗", {"medications": meds}
    )
    assert result["level"] == "none", (meds, result)


# ---------------------------------------------------------------- [4][9]
def _med_xmember_backup(src):
    fixed = "2026-06-01T08:00:00"
    src._now = lambda: fixed
    src.save_profile("妈妈", {})
    src.save_profile("爸爸", {})
    rows = [
        src.add_medication(
            "爸爸", "二甲双胍", dose="500mg", frequency="qd", note="饭前",
        ),
        src.add_medication(
            "妈妈", "二甲双胍", dose="500mg", frequency="qd", note="饭后",
        ),
        src.add_medication("妈妈", "维生素D", dose="1粒", frequency="qd"),
        src.add_medication("妈妈", "氨氯地平", dose="5mg", frequency="qd"),
        src.add_medication("爸爸", "氨氯地平", dose="5mg", frequency="qd"),
    ]
    return rows


def test_metric_hole_edited_crossmember_idempotent(tmp_path, patched_store):
    # 主键带洞+编辑行，跨成员同秒孪生重复导入不丢不复制
    # （第一百二十八轮 [4]）
    src = _store(tmp_path, "m4src")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {})
        src.save_profile("爸爸", {})
        src.add_medication("爸爸", "二甲双胍", dose="500mg",
                           frequency="qd", note="饭前")
        src.add_medication("妈妈", "二甲双胍", dose="500mg",
                           frequency="qd", note="饭后")
        vitamin = src.add_medication("妈妈", "维生素D", dose="1粒",
                                     frequency="qd")
        src.add_medication("妈妈", "氨氯地平", dose="5mg", frequency="qd")
        src.add_medication("爸爸", "氨氯地平", dose="5mg", frequency="qd")
        src.delete_medication(int(vitamin["id"]))
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    first = st.import_data(backup)
    assert first.get("medications") == 4, first
    local = st._conn.execute(
        "SELECT id, profile FROM medications ORDER BY id"
    ).fetchall()
    ids = [int(r["id"]) for r in local]
    mom_id = int(
        st._conn.execute(
            "SELECT id FROM medications WHERE profile = '妈妈'"
            " AND name = '二甲双胍'"
        ).fetchone()["id"]
    )
    dad_id = int(
        st._conn.execute(
            "SELECT id FROM medications WHERE profile = '爸爸'"
            " AND name = '二甲双胍'"
        ).fetchone()["id"]
    )
    st.delete_medication(mom_id)
    with st._lock, st._conn:
        st._conn.execute(
            "UPDATE medications SET note = ?, updated_at = ? WHERE id = ?",
            ("改备注", "2026-06-01T11:00:00", dad_id),
        )
    second = st.import_data(backup)
    assert second.get("medications") == 1, second
    rows = st._conn.execute(
        "SELECT profile, name, note FROM medications ORDER BY id"
    ).fetchall()
    pairs = [(r["profile"], r["name"], r["note"]) for r in rows]
    assert pairs.count(("爸爸", "二甲双胍", "改备注")) == 1, pairs
    assert ("妈妈", "二甲双胍", "饭后") in pairs, pairs


def test_foreign_claim_edited_row_idempotent(tmp_path, patched_store):
    # 编辑行的内容属于另一条备份记录时不被判成改挂副本
    # （第一百二十八轮 [9]）
    src = _store(tmp_path, "m9src")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {})
        src.save_profile("爸爸", {})
        first = src.add_medication(
            "妈妈", "二甲双胍", dose="500mg", frequency="bid", note="饭前",
            active=False, stopped_at="2026-05-20",
        )
        src.add_medication("爸爸", "氨氯地平", dose="5mg", frequency="qd",
                           note="饭后")
        src.add_medication("妈妈", "阿司匹林", dose="100mg", frequency="qd")
        src.delete_medication(int(first["id"]))
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    assert st.import_data(backup).get("medications") == 2
    local = st._conn.execute(
        "SELECT id, profile, name FROM medications ORDER BY id"
    ).fetchall()
    dad_id = int(
        st._conn.execute(
            "SELECT id FROM medications WHERE profile = '爸爸'"
        ).fetchone()["id"]
    )
    mom_aspirin = int(
        st._conn.execute(
            "SELECT id FROM medications WHERE profile = '妈妈'"
            " AND name = '阿司匹林'"
        ).fetchone()["id"]
    )
    st.delete_medication(dad_id)
    with st._lock, st._conn:
        st._conn.execute(
            "UPDATE medications SET note = ?, updated_at = ? WHERE id = ?",
            ("本地编辑备注", "2026-06-01T11:00:00", mom_aspirin),
        )
    second = st.import_data(backup)
    assert second.get("medications") == 1, second
    rows = st._conn.execute(
        "SELECT profile, name, note FROM medications ORDER BY id"
    ).fetchall()
    pairs = [(r["profile"], r["name"], r["note"]) for r in rows]
    assert pairs.count(("妈妈", "阿司匹林", "本地编辑备注")) == 1, pairs
    assert ("妈妈", "阿司匹林", "") not in pairs, pairs
    assert ("爸爸", "氨氯地平", "饭后") in pairs, pairs


# ---------------------------------------------------------------- [10]
def test_conditions_twin_note_restore(tmp_path, patched_store):
    # 同秒同内容仅备注不同的 conditions 孪生：删除一条后恢复
    # 还原被删记录且不复制（第一百二十八轮 [10]）
    src = _store(tmp_path, "c10src")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {})
        src.save_profile("爸爸", {})
        first = src.add_condition(
            "妈妈", "冠心病", diagnosed_at="2026-01-01",
            status="active", severity="mild", note="",
        )
        src.add_condition(
            "妈妈", "糖尿病", diagnosed_at="2026-02-02",
            status="resolved", severity="severe", note="",
        )
        src.add_condition(
            "爸爸", "糖尿病", diagnosed_at="2026-02-02",
            status="active", severity="severe", note="",
        )
        src.add_condition(
            "妈妈", "糖尿病", diagnosed_at="2026-02-02",
            status="active", severity="severe", note="备注",
        )
        src.add_condition(
            "妈妈", "糖尿病", diagnosed_at="2026-02-02",
            status="resolved", severity="severe", note="备注",
        )
        src.add_condition(
            "妈妈", "高血压", diagnosed_at="2026-02-02",
            status="resolved", severity="mild", note="",
        )
        src.delete_condition(int(first["id"]))
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    assert st.import_data(backup).get("conditions") == 5
    victim = st._conn.execute(
        "SELECT id FROM conditions WHERE profile = '妈妈'"
        " AND name = '糖尿病' AND status = 'resolved' AND note = ''"
    ).fetchone()
    assert victim is not None, "初始导入缺少被删目标"
    st.delete_condition(int(victim["id"]))
    second = st.import_data(backup)
    assert second.get("conditions") == 1, second
    rows = st._conn.execute(
        "SELECT name, status, note FROM conditions"
    ).fetchall()
    pairs = [(r["name"], r["status"], r["note"]) for r in rows]
    assert pairs.count(("糖尿病", "resolved", "")) == 1, pairs
    assert pairs.count(("糖尿病", "resolved", "备注")) == 1, pairs
    assert pairs.count(("糖尿病", "active", "备注")) == 1, pairs


# ---------------------------------------------------------------- [11]
def test_reopen_repeat_chain_keeps_appointment_pending(patched_store):
    # 恢复设了重复规则的复诊提醒：链后代含预约当前待办时
    # 保留链接并重算日期，不留悬空/无提醒（第一百二十八轮 [11]）
    st = patched_store
    st.save_profile("妈妈", {"age": "60"})
    visit = st.add_visit_record(
        "妈妈", visit_date=_day(-10), diagnosis="高血压",
        next_followup_date=_day(12),
    )
    first = api_server._schedule_followup_sync(st, int(visit["id"]))
    appt = int(first["appointment"]["id"])
    r1 = int(first["reminder"]["id"])
    st.update_reminder(r1, repeat_days=1, repeat_until=_day(60))
    st.complete_reminder_with_repeat(r1)
    r2_row = st._conn.execute(
        "SELECT id FROM reminders WHERE repeats_from = ?", (r1,)
    ).fetchone()
    assert r2_row is not None
    r2 = int(r2_row["id"])
    st.update_appointment_partial(appt, scheduled_at=_day(22) + "T09:00")
    visit_row = st.get_visit_record(int(visit["id"]))
    assert int(visit_row["followup_reminder_id"] or 0) == r2, visit_row
    assert st.reopen_reminder(r1)
    assert st.get_reminder(r2) is None, "链后代应被删除"
    row = st.get_reminder(r1)
    assert row is not None and int(row["appointment_id"] or 0) == appt, row
    assert str(row["due_at"])[:10] == _day(21), row
    assert str(row["note"]).startswith("复诊 " + _day(22)), row
    visit_row = st.get_visit_record(int(visit["id"]))
    assert int(visit_row["followup_reminder_id"] or 0) == r1, visit_row
    pending = st._conn.execute(
        "SELECT id FROM reminders WHERE appointment_id = ? AND done = 0",
        (appt,),
    ).fetchall()
    assert [int(p["id"]) for p in pending] == [r1]
    out = api_server._schedule_followup_sync(st, int(visit["id"]))
    assert out["reminder"] is not None, out
    assert out["reminder_created"] is False, out


# ---------------------------------------------------------------- [15]
def test_family_bp_target_alert_dedup(patched_store, monkeypatch):
    # 已设血压目标且已产出 warning 级目标告警：家庭洞察不再重复
    # 输出单次峰值条目（第一百二十八轮 [15]）
    st = patched_store
    st.save_profile("妈妈", {"age": "60"})
    st.set_metric_target("妈妈", "bp", 130, 85)
    now = datetime.now().strftime("%Y-%m-%dT%H:%M")
    st.add_metric("妈妈", "bp", 165, 105, measured_at=now)
    client = TestClient(api_server.app)
    fam = client.get("/api/health/insights", params={"days": 30}).json()
    keys = [
        i.get("key") for i in fam["insights"]
        if str(i.get("key") or "").startswith("metric_bp")
    ]
    assert keys == ["metric_bp"], keys
    level = next(
        i["level"] for i in fam["insights"]
        if i.get("key") == "metric_bp"
    )
    assert level == "warning"


# ---------------------------------------------------------------- [5][12]
def test_web_deeplink_keeps_patient_context():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "applyPatientContext(readPatientContext());" in source
    assert "刚恢复出在途主诉：保留同一患者的补充信息、档案与下拉" in source


def test_web_deleted_profile_clears_context():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "所选档案已不存在，已清空补充信息，请重新选择档案" in source
    start = source.index("function refreshProfileOptions(")
    # round132 在外删分支增加了草稿/在途哨兵同步：窗口相应放宽
    # 第184轮 [7] 在 refreshProfileOptions 增加改名会话校验：窗口再放宽
    seg = source[start:start + 2800]
    assert "markContextCleared();" in seg
    assert "applyPatientContext({});" in seg
