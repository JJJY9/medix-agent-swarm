# -*- coding: utf-8 -*-
"""第一百三十轮审查修复的回归测试。"""
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore, _backup_checksum

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"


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


# ---------------------------------------------------------------- [1][5]
@pytest.mark.parametrize(
    "text,ctx",
    [
        ("哄孩子的时候头撞到柜子",
         {"age": "50", "medications": "华法林 3mg 每日一次"}),
        ("看孩子时头撞到门框",
         {"age": "50", "medications": "华法林 3mg 每日一次"}),
        ("抱宝宝时头撞到门框",
         {"age": "50", "medications": "华法林 3mg 每日一次"}),
        ("哄孩子时发烧39度", {"age": "50", "history": "正在化疗"}),
        ("给孩子喂奶时发烧39度", {"age": "50", "history": "正在化疗"}),
    ],
)
def test_care_context_keeps_patient(text, ctx):
    # 患者本人照料孩子时发病仍按患者处理（第一百三十轮 [1][5]）
    assert _red(text, ctx)["level"] == "emergency", _red(text, ctx)


@pytest.mark.parametrize(
    "text,ctx",
    [
        ("孩子头磕到桌角",
         {"age": "50", "medications": "华法林 3mg 每日一次"}),
        ("孩子发烧39度", {"age": "50", "history": "正在化疗"}),
        ("宝宝发烧39度", {"age": "50", "history": "正在化疗"}),
        ("我家孩子发烧39度", {"age": "50", "history": "正在化疗"}),
        ("娃头磕到桌角",
         {"age": "50", "medications": "华法林 3mg 每日一次"}),
    ],
)
def test_family_child_subject_control(text, ctx):
    # 孩子作主语的家属分句仍按家属过滤（第一百二十九轮 [6] 契约）
    assert _red(text, ctx)["level"] == "none", _red(text, ctx)


# ---------------------------------------------------------------- [15]
def test_my_child_possessive_is_family():
    assert _red(
        "我的宝宝发烧39度", {"age": "35岁", "history": "化疗中"}
    )["level"] == "none"
    assert _red(
        "我的宝宝吃华法林，今天头撞到门框", {"age": "35岁"}
    )["level"] == "none"
    # 患儿档案下仍是患者本人
    assert _red(
        "我的宝宝发烧39度", {"age": "8岁", "history": "化疗中"}
    )["level"] == "emergency"


# ---------------------------------------------------------------- [2][4]
@pytest.mark.parametrize("span", ["1周半", "半周", "两三天", "三四天", "七八天"])
def test_recent_no_eat_spans(span):
    # 一周半/半周与范围时长仍按近期停药（第一百三十轮 [2][4]）
    result = check_medication_safety(
        "牙疼，能吃布洛芬吗", {"medications": f"华法林不吃了{span}了"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), (span, result)
    r = _red(f"华法林不吃了{span}了，今天头撞到门框")
    assert "抗凝治疗期间头部外伤" in r["matches"], (span, r)


@pytest.mark.parametrize("span", ["两周半", "五周", "十五天"])
def test_recent_no_eat_long_control(span):
    result = check_medication_safety(
        "牙疼，能吃布洛芬吗", {"medications": f"华法林不吃了{span}了"}
    )
    assert result["level"] == "none", (span, result)


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    ["什么病会导致产后大出血", "什么病会引起孕妇抽搐",
     "什么病会引起孕早期出血"],
)
def test_lead_definition_pregnancy_control(text):
    # 前置定义问句仍按科普丢弃（第一百三十轮 [12]）
    assert _red(text)["level"] == "none", _red(text)


def test_mid_definition_pregnancy_kept():
    assert "孕产期出血" in _red("孕早期出血见于什么病")["matches"]


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "meds",
    [
        "华法林 每天半片（已停用两年）",
        "华法林 每天1.5片（已停用两年）",
        "华法林 隔天一次（已停用两年）",
        "华法林 每次半片（已停用两年）",
    ],
)
def test_bracket_half_dose_stop(meds):
    r = _red("头撞到门框", {"age": "40岁", "medications": meds})
    assert r["level"] == "none", (meds, r)
    result = check_medication_safety(
        "头撞到门框，能吃布洛芬吗", {"medications": meds}
    )
    assert result["level"] == "none", (meds, result)


# ---------------------------------------------------------------- [7]
def test_postpartum_medication_is_patient():
    result = check_medication_safety(
        "我生完孩子后一直吃华法林，能吃布洛芬吗", {"age": "45"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result
    r = _red(
        "头撞到门框", {"age": "45", "history": "生完孩子后开始吃华法林"}
    )
    assert "抗凝治疗期间头部外伤" in r["matches"], r


# ---------------------------------------------------------------- [3]
def test_metric_identity_empty_count_gate(tmp_path, patched_store):
    # 身份组为空的待恢复读数不被另一条编辑行的内容计数吞掉
    # （第一百三十轮 [3]）
    src = _store(tmp_path, "m3src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_metric("妈妈", "bp", 120, 80,
                       measured_at="2026-06-01T07:05", note="n2")
        src.add_metric("妈妈", "bp", 122, 80,
                       measured_at="2026-06-01T07:05", note="n2")
        with src._lock, src._conn:
            src._conn.execute(
                "UPDATE health_metrics SET created_at = ?"
                " WHERE value1 = 120",
                ("2026-06-02T09:30:00",),
            )
            src._conn.execute(
                "UPDATE health_metrics SET created_at = ?"
                " WHERE value1 = 122",
                ("2026-06-01T08:00:00",),
            )
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    assert st.import_data(backup)["metrics"] == 2
    m2 = int(
        st._conn.execute(
            "SELECT id FROM health_metrics WHERE value1 = 122"
        ).fetchone()["id"]
    )
    m1 = int(
        st._conn.execute(
            "SELECT id FROM health_metrics WHERE value1 = 120"
        ).fetchone()["id"]
    )
    st._now = lambda: T2
    st.update_metric(m2, value1=120)
    st.delete_metric(m1)
    st._now = lambda: T
    assert st.import_data(backup)["metrics"] == 1
    rows = st._conn.execute(
        "SELECT created_at FROM health_metrics WHERE value1 = 120"
    ).fetchall()
    created = {str(r["created_at"]) for r in rows}
    assert "2026-06-02T09:30:00" in created, created


# ---------------------------------------------------------------- [8]
def test_noid_metric_restore_keeps_deleted(tmp_path, patched_store):
    # 无 id 指标：删除一条后重导入恢复被删读数（允许重复副本，
    # 第一百三十轮 [8]）
    src = _store(tmp_path, "m8src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        for value in (120, 122, 124):
            src.add_metric("妈妈", "bp", value, 80,
                           measured_at="2026-06-01T07:05")
        backup = src.export_data()
        for row in backup["health_metrics"]:
            row.pop("id", None)
        backup["checksum"] = _backup_checksum(backup)
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    assert st.import_data(backup)["metrics"] == 3
    mid = int(
        st._conn.execute(
            "SELECT id FROM health_metrics WHERE value1 = 122"
        ).fetchone()["id"]
    )
    st._now = lambda: T2
    st.delete_metric(mid)
    st._now = lambda: T
    assert st.import_data(backup)["metrics"] >= 1
    values = [
        int(r["value1"]) for r in st._conn.execute(
            "SELECT value1 FROM health_metrics"
        ).fetchall()
    ]
    assert values.count(122) >= 1, values


# ---------------------------------------------------------------- [9]
def test_visit_note_tail_restores_deleted(tmp_path, patched_store):
    # 就诊备注纳入尾字段：主键漂移下恢复被删备注且不复制
    # （第一百三十轮 [9]）
    src = _store(tmp_path, "v9src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        for note in ("", "n1", "n2"):
            src.add_visit_record(
                "妈妈", visit_date="2026-01-01", diagnosis="高血压",
                department="内科", doctor="王医生", note=note,
            )
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("爸爸", {})
    with st._lock, st._conn:
        for _ in range(3):
            st._conn.execute(
                "INSERT INTO visit_records(profile, visit_date, diagnosis,"
                " department, doctor, note, created_at, updated_at)"
                " VALUES ('爸爸','2026-02-02','x','y','z','',?,?)",
                (T, T),
            )
    st.import_data(backup)
    n1 = int(
        st._conn.execute(
            "SELECT id FROM visit_records WHERE profile='妈妈'"
            " AND note='n1'"
        ).fetchone()["id"]
    )
    st._now = lambda: T2
    st.delete_visit_record(n1)
    st._now = lambda: T
    st.import_data(backup)
    notes = sorted(
        r["note"] for r in st._conn.execute(
            "SELECT note FROM visit_records WHERE profile='妈妈'"
        ).fetchall()
    )
    assert notes == ["", "n1", "n2"], notes


# ---------------------------------------------------------------- [10]
def _tombstone_backup():
    day = _day(14)
    return {
        "reminders": [
            {"id": 40, "title": "复诊：高血压", "note": "复诊 " + day,
             "due_at": _day(13), "session_id": "", "profile": "妈妈",
             "advance_days": 0, "repeat_days": 0, "repeat_until": "",
             "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
             "appointment_id": 0, "done": 0,
             "created_at": T, "updated_at": T},
        ],
        "appointments": [
            {"id": 30, "profile": "妈妈", "title": "复诊：高血压",
             "department": "内科", "doctor": "王医生", "location": "",
             "scheduled_at": day + "T09:00", "status": "upcoming",
             "owner_visit_id": 10, "note": "由就诊记录 #10 自动创建",
             "created_at": T, "updated_at": T},
        ],
        "visit_records": [
            {"id": 10, "profile": "妈妈", "appointment_id": 0,
             "visit_date": _day(-10), "department": "内科",
             "doctor": "王医生", "facility": "", "diagnosis": "高血压",
             "advice": "", "prescription": "",
             "next_followup_date": day,
             "followup_appointment_id": 30,
             "followup_reminder_id": 40, "note": "",
             "created_at": T, "updated_at": T},
        ],
    }


def test_tombstone_detached_reminder_no_ghost(patched_store):
    # 墓碑命中时脱钩的本次导入提醒同样删除，不留幽灵待办
    # （第一百三十轮 [10]）
    st = patched_store
    st.save_profile("妈妈", {})
    st._now = lambda: T
    backup = _tombstone_backup()
    st.import_data(backup)
    visit = st.get_visit_record(1)
    appt = int(visit["followup_appointment_id"])
    rem = int(visit["followup_reminder_id"])
    st.delete_reminder(rem)
    assert st.get_app_state(f"reminder_deleted_{appt}")
    st._now = lambda: T2
    st.update_appointment_partial(appt, scheduled_at=_day(-3) + "T09:00")
    st.update_appointment_partial(
        appt, scheduled_at=_day(14) + "T09:00"
    )
    st._now = lambda: T
    st.import_data(backup)
    linked = {
        int(v["followup_reminder_id"] or 0)
        for v in st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records"
        ).fetchall()
    }
    ghosts = [
        dict(r) for r in st._conn.execute(
            "SELECT id, appointment_id FROM reminders WHERE done = 0"
        ).fetchall()
        if int(r["id"]) not in linked
        and int(r["appointment_id"] or 0) == 0
    ]
    assert not ghosts, ghosts


# ---------------------------------------------------------------- [13]
def test_reschedule_due_no_clamp_drift(patched_store):
    # 过去日期往返后自动复诊提醒 due 按新预约日重算（第一百三十轮 [13]）
    st = patched_store
    st.save_profile("妈妈", {})
    st._now = lambda: T
    appt = st.add_appointment(
        "妈妈", "复查", scheduled_at=_day(20) + "T09:00",
        status="upcoming",
    )
    appt_id = int(appt["id"])
    rem, created = st.ensure_reminder(
        "复查", _day(19), note=f"复诊 {_day(20)}", profile="妈妈",
        appointment_id=appt_id, match_title=False,
    )
    assert created
    rid = int(rem["id"])
    st._now = lambda: T2
    st.update_appointment_partial(appt_id, scheduled_at=_day(-3) + "T09:00")
    st.update_appointment_partial(appt_id, scheduled_at=_day(20) + "T09:00")
    row = st.get_reminder(rid)
    assert str(row["due_at"])[:10] == _day(19), row


# ---------------------------------------------------------------- [11][14]
def test_web_rename_marker_seq_guard():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "let pendingRenamedProfileSeq = -1;" in source
    assert "pendingRenamedProfileSeq = opSeq;" in source
    assert "renamedSeq === profileSelectionSeq && profiles[renamed]" in source
    assert "pendingRenamedProfileSeq = -1;\n  noteComposerSwitchSnapshot();" not in source
    assert "pendingRenamedProfile = '';\n  pendingRenamedProfileSeq = -1;" in source


def test_web_cross_tab_rename_resolve():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "async function resolveRenamedActiveProfile()" in source
    assert "/api/profiles/resolve?name=" in source
    api = (
        ROOT / "api_server.py"
    ).read_text(encoding="utf-8")
    assert '"/api/profiles/resolve"' in api
    assert "resolve_profile_alias" in api
