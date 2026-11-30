# -*- coding: utf-8 -*-
"""第一百二十七轮审查修复的回归测试。"""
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
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    st = _store(tmp_path, "api")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    try:
        yield TestClient(api_server.app), st
    finally:
        st.close()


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


def _backup(visit_fa, owner_visit, reminder_id=40):
    return {
        "version": 1,
        "source_id": "d" * 32,
        "sessions": [],
        "visit_records": [
            {"id": 10, "profile": "妈妈", "appointment_id": 0,
             "visit_date": _day(-20), "department": "内科",
             "doctor": "王医生", "facility": "", "diagnosis": "高血压",
             "advice": "", "prescription": "", "next_followup_date": _day(10),
             "followup_appointment_id": visit_fa,
             "followup_reminder_id": reminder_id, "note": "",
             "created_at": CREATED, "updated_at": CREATED},
        ],
        "appointments": [
            {"id": 30, "profile": "妈妈", "title": "复诊：高血压",
             "department": "内科", "doctor": "王医生", "location": "",
             "scheduled_at": _day(10) + "T09:00", "status": "upcoming",
             "owner_visit_id": owner_visit,
             "note": f"由就诊记录 #{owner_visit} 自动创建",
             "created_at": CREATED, "updated_at": CREATED},
        ],
        "reminders": [
            {"id": 40, "title": "复诊：高血压", "note": "复诊 " + _day(10),
             "due_at": _day(9), "session_id": "", "profile": "妈妈",
             "advance_days": 0, "repeat_days": 0, "repeat_until": "",
             "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
             "appointment_id": 0, "done": 0,
             "created_at": CREATED, "updated_at": CREATED},
        ],
    }


# ---------------------------------------------------------------- [1][5]
@pytest.mark.parametrize(
    "text,label",
    [
        ("胸痛伴大汗会不会是心梗", "胸痛"),
        ("胸闷胸痛会不会是心梗", "胸痛"),
        ("胸痛两天了会不会是心梗", "胸痛"),
        ("胸口疼会是心梗吗", "胸痛"),
        ("咯血会不会是肺癌", "咯血"),
        ("抽搐会不会是癫痫", "抽搐"),
        ("大出血会不会是宫外孕", "大量出血"),
        ("胸痛会自己好吗", "胸痛"),
        ("胸痛会缓解吗", "胸痛"),
    ],
)
def test_concern_question_not_educational(text, label):
    # 「会不会是X病/会自己好吗」是真实担忧主诉，不是科普
    # （第一百二十七轮 [1][5]）
    r = _red(text)
    assert label in r["matches"], r


@pytest.mark.parametrize(
    "text",
    ["感冒会不会引起胸痛", "心梗会胸痛吗", "胸痛怎么预防",
     "胸痛挂什么科", "哪些人容易胸痛"],
)
def test_concern_question_controls(text):
    assert _red(text)["level"] == "none", _red(text)


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病，得去医院吗",
        "胸痛是什么病，正在去医院的路上",
        "胸痛是什么病，已经叫救护车了",
        "胸痛是什么病，已经打了120",
        "胸痛是什么病，需要去医院吗",
        "胸痛是什么病，得看医生吗",
    ],
)
def test_urgent_help_hospital_forms(text):
    # 医院/急诊求助载体与进行/完成态（第一百二十七轮 [2]）
    r = _red(text)
    assert "胸痛" in r["matches"], r


def test_urgent_help_statement_control():
    # 陈述性的去医院体检不是求助，定义问句仍按科普丢弃
    assert _red("胸痛是什么病，明天要去医院体检")["level"] == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "I stopped warfarin for 2 days, can I take ibuprofen?",
        "I stopped warfarin on Monday, can I take ibuprofen?",
        "I stopped warfarin three days back, can I take ibuprofen?",
    ],
)
def test_english_recent_stop_forms(text):
    # stopped X for N days/on weekday/N days back 按近期停药
    # （第一百二十七轮 [3]）
    result = check_medication_safety(text, {})
    assert "华法林与非甾体抗炎药" in _titles(result), result


def test_english_far_stop_control():
    result = check_medication_safety(
        "I stopped warfarin two years ago, can I take ibuprofen?", {}
    )
    assert result["level"] == "none", result


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了半年，昨天吃了，今天头撞到门框",
        "华法林停了半年，昨天服用了，今天头撞到门框",
        "华法林停了半年，三天前吃了，今天头撞到门框",
    ],
)
def test_restart_bare_eat_forms_triage(text):
    # 无宾语「昨天吃了/昨天服用了」恢复续用（第一百二十七轮 [6]）
    r = detect_red_flags(
        patient_complaint_text(text), {"age": "40岁"}
    )
    assert "抗凝治疗期间头部外伤" in r["matches"], r


@pytest.mark.parametrize(
    "text",
    ["华法林停了半年，昨天吃了，能吃布洛芬吗",
     "华法林停了半年，昨天服用了，能吃布洛芬吗"],
)
def test_restart_bare_eat_forms_medication(text):
    result = check_medication_safety(text, {})
    assert "华法林与非甾体抗炎药" in _titles(result), result


@pytest.mark.parametrize(
    "text",
    ["华法林停了半年，今天吃了火锅，今天头撞到门框",
     "华法林停了半年，今天吃了布洛芬，今天头撞到门框"],
)
def test_restart_food_and_other_drug_control(text):
    assert _red(text)["level"] == "none", _red(text)


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    ["华法林 3mg 已停用两年", "华法林 已停用两年", "华法林3mg已停用两年"],
)
def test_space_dose_long_stop_profile(text):
    # 空格分隔的「药名 剂量 已停用N年」按停药（第一百二十七轮 [7]）
    r = detect_red_flags(
        patient_complaint_text("今天头撞到门框"),
        {"age": "40岁", "medications": text},
    )
    assert r["level"] == "none", (text, r)
    result = check_medication_safety(
        "我头疼能吃布洛芬吗", {"medications": text}
    )
    assert result["level"] == "none", (text, result)


def test_space_dose_recent_stop_control():
    r = detect_red_flags(
        patient_complaint_text("今天头撞到门框"),
        {"age": "40岁", "medications": "华法林 3mg 停用三天"},
    )
    assert "抗凝治疗期间头部外伤" in r["matches"], r
    result = check_medication_safety(
        "我头疼能吃布洛芬吗", {"medications": "华法林 3mg 停用三天"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize("word", ["最近", "近来", "近期"])
def test_recent_no_eat_channels(word):
    # 「最近不吃了」按近期停药，聊天/分诊/档案三通道一致
    # （第一百二十七轮 [11]）
    result = check_medication_safety(
        f"华法林{word}不吃了，能吃布洛芬吗", {}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result
    r = _red(f"华法林{word}不吃了，今天头撞到门框")
    assert "抗凝治疗期间头部外伤" in r["matches"], r


def test_recent_no_eat_family_profile(client_and_store):
    client, st = client_and_store
    st.save_profile("妈妈", {"medications": "华法林最近不吃了，布洛芬"})
    data = client.get("/api/family/overview", params={"days": 7}).json()
    mom = next(m for m in data["profiles"] if m["name"] == "妈妈")
    safety = mom.get("medication_lab_safety") or {}
    assert int(safety.get("count") or 0) >= 1, safety


# ---------------------------------------------------------------- [8]
def _seed_hole_backup(src):
    fixed = "2026-06-01T08:00:00"
    src._now = lambda: fixed
    src.save_profile("妈妈", {})
    src.add_metric("妈妈", "bp", 120, 80,
                   measured_at="2026-06-01T09:00")
    src.add_metric("妈妈", "bp", 125, 80,
                   measured_at="2026-06-01T09:05")
    src.add_metric("妈妈", "bp", 130, 80,
                   measured_at="2026-06-01T09:10")
    src._now = lambda: "2026-06-01T09:30:00"
    src.update_metric(3, note="复查")
    src.delete_metric(2)
    return src.export_data()


def test_metric_hole_edited_reimport_idempotent(tmp_path, patched_store):
    # 主键带洞且同秒读数被保存过：重复导入不补插重复读数
    # （第一百二十七轮 [8]）
    src = _store(tmp_path, "msrc")
    try:
        backup = _seed_hole_backup(src)
    finally:
        src.close()
    first = patched_store.import_data(backup)
    second = patched_store.import_data(backup)
    third = patched_store.import_data(backup)
    assert first.get("metrics") == 2, first
    assert second.get("metrics") == 0, second
    assert third.get("metrics") == 0, third
    rows = patched_store._conn.execute(
        "SELECT id, value1, measured_at FROM health_metrics ORDER BY id"
    ).fetchall()
    assert [(r["value1"], r["measured_at"]) for r in rows] == [
        (120.0, "2026-06-01T09:00"),
        (130.0, "2026-06-01T09:10"),
    ], rows


# ---------------------------------------------------------------- [9]
def test_shared_followup_keeps_detached_reminder(patched_store):
    # 非归属就诊的脱钩提醒链接不能被清零成孤儿
    # （第一百二十七轮 [9]）
    st = patched_store
    st.save_profile("妈妈", {})
    res = st.import_data(_backup(30, 11))
    assert res.get("visit_records") == 1, res
    visit = st._conn.execute(
        "SELECT followup_appointment_id, followup_reminder_id"
        " FROM visit_records WHERE id = 1"
    ).fetchone()
    assert int(visit["followup_reminder_id"] or 0) == 1, dict(visit)
    reminder = st.get_reminder(1)
    assert reminder is not None and not int(reminder["done"] or 0)

    out = api_server._schedule_followup_sync(st, 1)
    assert out["reminder"] is not None, out
    pending = st._conn.execute(
        "SELECT id, appointment_id FROM reminders WHERE done = 0"
    ).fetchall()
    assert len(pending) == 1, [dict(r) for r in pending]
    assert int(pending[0]["appointment_id"] or 0) != 0
    st.delete_visit_record(1)
    for appt in st._conn.execute("SELECT id FROM appointments").fetchall():
        st.delete_appointment(int(appt["id"]))
    left = st._conn.execute(
        "SELECT id FROM reminders WHERE done = 0"
    ).fetchall()
    assert not left, [dict(r) for r in left]


# ---------------------------------------------------------------- [10]
def _ghost_reminders(st):
    visits = st._conn.execute(
        "SELECT followup_reminder_id FROM visit_records"
    ).fetchall()
    linked = {int(v["followup_reminder_id"] or 0) for v in visits}
    return [
        dict(r) for r in st._conn.execute(
            "SELECT id, appointment_id, due_at FROM reminders"
            " WHERE done = 0 AND IFNULL(appointment_id, 0) = 0"
        ).fetchall()
        if int(r["id"]) not in linked
    ]


def test_tombstone_import_no_ghost_reminder(patched_store):
    # 重复导入命中墓碑时清理既有脱钩提醒，不留永久幽灵
    # （第一百二十七轮 [10]）
    st = patched_store
    st.save_profile("妈妈", {})
    st.import_data(_backup(0, 10))
    attached, created = st.ensure_reminder(
        "复诊：高血压", _day(9), note="复诊 " + _day(10),
        profile="妈妈", appointment_id=1, match_title=False,
    )
    assert created, attached
    st.delete_reminder(int(attached["id"]))
    assert st.get_app_state("reminder_deleted_1")
    second = st.import_data(_backup(0, 10))
    assert second.get("reminders") == 0, second
    assert not _ghost_reminders(st), _ghost_reminders(st)
    visit = st._conn.execute(
        "SELECT followup_reminder_id FROM visit_records WHERE id = 1"
    ).fetchone()
    assert int(visit["followup_reminder_id"] or 0) == 0, dict(visit)
    st.delete_visit_record(1)
    for appt in st._conn.execute("SELECT id FROM appointments").fetchall():
        st.delete_appointment(int(appt["id"]))
    assert not _ghost_reminders(st), _ghost_reminders(st)


# ---------------------------------------------------------------- [12]
def test_reopen_reminder_refreshes_due_and_note(patched_store):
    # 恢复旧完成提醒时按预约当前日期重算 due/note
    # （第一百二十七轮 [12]）
    st = patched_store
    st.save_profile("妈妈", {"age": "60"})
    visit = st.add_visit_record(
        "妈妈", visit_date=_day(-10), diagnosis="高血压",
        next_followup_date=_day(7),
    )
    first = api_server._schedule_followup_sync(st, int(visit["id"]))
    r1 = int(first["reminder"]["id"])
    appt = int(first["appointment"]["id"])
    assert first["appointment"]["scheduled_at"][:10] == _day(7)
    st.complete_reminder_with_repeat(r1)
    st.update_appointment_partial(appt, scheduled_at=_day(17) + "T09:00")
    visit_row = st.get_visit_record(int(visit["id"]))
    r2 = int(visit_row["followup_reminder_id"] or 0)
    assert r2 and r2 != r1, visit_row
    st.complete_reminder_with_repeat(r2)
    assert st.reopen_reminder(r1)
    row = st.get_reminder(r1)
    assert int(row["appointment_id"] or 0) == appt, row
    assert str(row["due_at"])[:10] == _day(16), row
    assert str(row["note"]).startswith("复诊 " + _day(17)), row
    st.update_appointment_partial(appt, scheduled_at=_day(27) + "T09:00")
    row = st.get_reminder(r1)
    assert str(row["due_at"])[:10] == _day(26), row
    assert str(row["note"]).startswith("复诊 " + _day(27)), row
    out = api_server._schedule_followup_sync(st, int(visit["id"]))
    assert out["reminder"] is not None, out
    assert out["reminder_created"] is False, out
    assert str(out["reminder"]["due_at"])[:10] == _day(26), out


# ---------------------------------------------------------------- [13]
def test_family_preview_resumed_with_info_alert(tmp_path, monkeypatch):
    # 恢复用药 <40% 必须是 warning，不能被 info 级用药安全降级
    # （第一百二十七轮 [13]）
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    st = _store(tmp_path, "s13")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    try:
        client = TestClient(api_server.app)
        st.save_profile("爷爷", {"medications": "头孢克肟，偶尔饮酒"})
        old = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        med = st.add_medication(
            "爷爷", "二甲双胍", dose="500mg", frequency="每日两次",
            started_at=old,
        )
        st.update_medication(int(med["id"]), active=False)
        st.update_medication(int(med["id"]), active=True)
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE medications SET resumed_at = ?, started_at = ?"
                " WHERE id = ?",
                (
                    old + "T08:00:00",
                    datetime.now().strftime("%Y-%m-%d"),
                    int(med["id"]),
                ),
            )
        overview = client.get(
            "/api/family/overview", params={"days": 7}
        ).json()
        grandpa = next(
            m for m in overview["profiles"] if m["name"] == "爷爷"
        )
        insights = client.get(
            "/api/health/insights", params={"profile": "爷爷"}
        ).json()["insights"]
        fam = (grandpa.get("attention") or {}).get("level")
        ins = next(
            i["level"] for i in insights if i.get("key") == "adherence"
        )
        assert fam == "warning", (fam, grandpa.get("attention"))
        assert ins == "warning", ins
    finally:
        st.close()


# ---------------------------------------------------------------- [4][14]
def test_restart_bare_eat_then_other_drug_keeps_restart():
    # 先有无宾语续用、后句才点他药：本药仍按已续用（第一百二十七轮 [2]）
    r = detect_red_flags(
        patient_complaint_text(
            "华法林停了半年，昨天吃了，今天吃了布洛芬，今天头撞到门框"
        ),
        {"age": "40岁"},
    )
    assert "抗凝治疗期间头部外伤" in r["matches"], r
    result = check_medication_safety(
        "华法林停了半年，昨天吃了，今天吃了布洛芬，能吃布洛芬吗", {}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), result


def test_web_mixed_draft_keeps_text_and_specific_alert():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "混合草稿的文本、归属与哨兵都不能在脱离清理时丢失" in source
    assert "existingOwner === '__mixed_draft__' && !previousDraft" in source
    assert "输入框混有两位患者的文本，请整体改写后再发送。" in source
    assert "safeSessionSet(DRAFT_OWNER_KEY, ownerSnapshot);" in source


def test_web_empty_session_keeps_profile_for_restored_inflight():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "restoredInflightDraft = Boolean(" in source
    # 第一百二十八轮 [5]：保留草稿时改用 else-if 分支并保留补充信息
    assert "else if (!restoredInflightDraft)" in source
    assert "刚恢复出在途主诉：保留同一患者的补充信息、档案与下拉" in source
