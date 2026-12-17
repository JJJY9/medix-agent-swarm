# -*- coding: utf-8 -*-
"""第一百九十四轮审查修复的回归测试。"""
import asyncio
import copy
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import (
    _active_medical_text,
    detect_red_flags,
    patient_complaint_text,
)
from memory.session_store import SessionStore
from memory.short_term import ShortTermMemory
from swarm.swarm_coordinator import SwarmCoordinator

ROOT = Path(__file__).resolve().parent.parent
UNASSIGNED_SENTINEL = "__unassigned_draft__"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx=None):
    result = check_medication_safety(text, ctx or {})
    return [a.get("title") for a in result.get("alerts") or []]


def _store(tmp_path, tag="s"):
    return SessionStore(str(tmp_path / f"{tag}.db"))


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False)
    store = SessionStore(str(tmp_path / "round194.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1][6]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，现在还疼",
        "无发热、胸痛，还是疼",
        "无发热、胸痛，现在还在疼",
        "无发热、胸痛，疼痛三天",
        "无发热、胸痛，疼痛两小时",
        "无发热、胸痛，疼痛剧烈",
    ],
)
def test_enum_pain_continuation_stacked_adverb_and_noun(text):
    # 第194轮 [1][6]：叠用副词与「疼痛+时长/程度」同属阳性续句
    assert "胸痛" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("无发热、胸痛，反复呕血三天", "呕血"),
        ("无发热、胸痛，反复晕厥三天", "晕厥"),
        ("无发热、胸痛，反复黑便三天", "消化道出血征象"),
    ],
)
def test_enum_new_symptom_whitelist_not_modify_previous(text, expected):
    # 第194轮 [6]：白名单外红旗新症状不再被当成胸痛的阳性修饰
    matches = _matches(text)
    assert expected in matches, (text, matches)
    assert "胸痛" not in matches, (text, matches)


def test_enum_new_symptom_epistaxis_not_false_chest_pain():
    result = _red("无发热、胸痛，反复鼻出血三天")
    assert "胸痛" not in (result.get("matches") or [])


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我去年吃过华法林，现在还在服，今天头撞到门框",
        "以前吃华法林，现在还在服，今天头撞到门框",
        "我去年吃过华法林，现在还在服它，今天头撞到门框",
        "去年吃过华法林，现在仍在服，今天头撞到门框",
        "去年吃过华法林，现在继续服，今天头撞到门框",
    ],
)
def test_bare_fu_continuation_keeps_anticoagulant(text):
    # 第194轮 [2]：裸「服」续用与服药/服用同口径
    assert "抗凝治疗期间头部外伤" in _matches(text), text
    assert "华法林" in _active_medical_text({"history": text})


def test_bare_fu_non_medication_words_not_continuation():
    # 服务/舒服/服气等复合词不能触发续用
    text = "我去年吃过华法林，现在还在服务，今天头撞到门框"
    assert "抗凝治疗期间头部外伤" not in _matches(text)


# ---------------------------------------------------------------- [7][8]
@pytest.mark.parametrize(
    "text",
    [
        "I never take warfarin without food, can I take ibuprofen?",
        "I never take warfarin on an empty stomach, can I take ibuprofen?",
        "I never take warfarin unless I eat first, can I take ibuprofen?",
        "Whenever taking warfarin, can I take ibuprofen?",
    ],
)
def test_en_never_condition_clause_warns_in_medication_safety(text):
    # 第194轮 [7][8]：习惯句/Whenever 不是否认当前用药
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_en_never_true_negation_still_excluded():
    assert (
        "华法林与非甾体抗炎药"
        not in _alerts("I never take warfarin, can I take ibuprofen?")
    )


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text, context",
    [
        ("下面有点粉色", {"history": "怀孕8周"}),
        ("孕8周，下面有点粉色", None),
        ("孕8周，下面有点褐色", None),
        ("孕8周，阴道有点粉色", None),
    ],
)
def test_pregnancy_site_color_discharge(text, context):
    # 第194轮 [9]：部位词 + 颜色（不带「分泌物」）同样按孕产期出血
    assert "孕产期出血" in _matches(text, context), text


def test_pregnancy_site_color_non_pregnancy_not_flagged():
    assert "孕产期出血" not in _matches("下面有点粉色")


# ---------------------------------------------------------------- [18]
def test_restart_object_before_fuyao_triage_and_medsafe():
    # 第194轮 [18]：宾语前置续用补「服药」，他药续用不能复活停用的华法林
    triage_text = "停了华法林三年，二甲双胍还在服药，今天头撞到门框"
    assert "抗凝治疗期间头部外伤" not in _matches(triage_text)
    med_text = "停了华法林三年，二甲双胍还在服药，能吃布洛芬吗"
    assert "华法林与非甾体抗炎药" not in _alerts(med_text)
    # 对照：仍是本药续用
    assert "华法林与非甾体抗炎药" in _alerts(
        "停了华法林三年，现在还在服药，能吃布洛芬吗"
    )


# ---------------------------------------------------------------- [19]
@pytest.mark.parametrize(
    "text",
    [
        "产后小腿中间磕破流血",
        "孕期小腿中间割伤出血",
        "产后大腿中间划伤出血",
        "产后膝盖中间擦伤出血",
    ],
)
def test_obstetric_mid_limb_injury_not_pregnancy_bleeding(text):
    # 第194轮 [19]：长部位词 + 中间 + 明确外伤动词是肢体伤情
    assert "孕产期出血" not in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "产后腿中间流血",
        "产后两腿之间流血",
        "产后大腿中间流血",
        "产后大腿根部出血",
    ],
)
def test_obstetric_intercrural_bleeding_still_flagged(text):
    # 会阴委婉描述（无外伤动词）仍按孕产期出血
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [3]
def test_import_blank_profile_row_not_claim_member_survivor(tmp_path):
    # 第194轮 [3]：空档案是有效档案域，不能把成员同秒未编辑行当已改挂吞掉
    src = _store(tmp_path, "s3")
    src._now = lambda: "2026-01-01T08:00:00"
    src.add_reminder("吃药", "2027-06-01", note="n1", profile="")
    backup = src.export_data()
    tgt = _store(tmp_path, "t3")
    tgt._now = lambda: "2026-01-02T08:00:00"
    tgt.add_reminder("占位", "2027-05-01", profile="Z")
    tgt._now = lambda: "2026-01-01T08:00:00"
    tgt.add_reminder("吃药", "2027-06-01", note="n1", profile="A")
    result = tgt.import_data(backup)
    assert result.get("reminders") == 1, result
    rows = [
        (r["id"], r["profile"], r["title"])
        for r in tgt.list_reminders(True)
    ]
    assert any(profile == "" for _, profile, _ in rows), rows
    assert any(profile == "A" for _, profile, _ in rows), rows


# ---------------------------------------------------------------- [10]
def test_import_three_row_same_second_soft_candidates_idempotent(tmp_path):
    # 第194轮 [10]：同秒三行删一改二后重导不得补插编辑前旧副本
    src = _store(tmp_path, "s10")
    src._now = lambda: "2026-01-01T08:00:00"
    src.add_appointment(
        "B", "抽血", "外科", "张", "", "2026-06-09T10:00", "upcoming", "n1"
    )
    src.add_appointment(
        "B", "抽血", "外科", "张", "", "2026-06-09T10:00", "upcoming", ""
    )
    src.add_appointment(
        "B", "抽血", "外科", "李", "", "2026-06-10T11:00", "completed", "n2"
    )
    payload = src.export_data()
    tgt = _store(tmp_path, "t10")
    tgt._now = lambda: "2026-01-02T08:00:00"
    tgt.add_appointment("Z", "占位", scheduled_at="2026-05-01T09:00")
    assert tgt.import_data(payload).get("appointments") == 3
    tgt._now = lambda: "2026-01-03T08:00:00"
    tgt.delete_appointment(2)
    tgt.update_appointment_partial(3, title="新")
    tgt.update_appointment_partial(
        4, scheduled_at="2026-06-09T10:00", status="cancelled", note=""
    )
    first = tgt.import_data(payload).get("appointments")
    second = tgt.import_data(payload).get("appointments")
    third = tgt.import_data(payload).get("appointments")
    assert (first, second, third) == (1, 0, 0), (first, second, third)
    rows = tgt.list_appointments(None, None, False, 100, 0)
    assert len(rows) == 4, rows
    edited = [r for r in rows if r["title"] == "新"]
    assert len(edited) == 1
    assert all(not (r["title"] == "抽血" and r["doctor"] == "张"
                    and r["status"] == "upcoming" and r["note"] == ""
                    and r["id"] != 1)
               for r in rows)


# ---------------------------------------------------------------- [11]
def test_import_tombstone_overrides_stale_local_plan(tmp_path):
    # 第194轮 [11]：本机已有旧墓碑时导入仍以备份删除时间/计划日覆盖
    def build(tag):
        st = _store(tmp_path, tag)
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {"age": "58"})
        visit = st.add_visit_record(
            "妈妈",
            diagnosis="高血压",
            visit_date="2026-01-01",
            next_followup_date="2027-01-11",
        )
        out = api_server._schedule_followup_sync(st, visit["id"])
        return st, visit, out

    store_a, _, out_a = build("t11a")
    appt_a = out_a["appointment"]["id"]
    store_a._now = lambda: "2026-06-01T08:00:00"
    store_a.delete_reminder(out_a["reminder"]["id"])
    store_a.update_appointment_partial(
        appt_a, scheduled_at="2027-02-10T09:00"
    )
    assert store_a.get_app_state(f"reminder_deleted_plan_{appt_a}") == (
        "2027-01-11"
    )
    store_b, _, out_b = build("t11b")
    store_b.update_appointment_partial(
        out_b["appointment"]["id"], scheduled_at="2027-02-10T09:00"
    )
    store_b._now = lambda: "2026-06-02T08:00:00"
    store_b.delete_reminder(out_b["reminder"]["id"])
    assert store_b.get_app_state(
        f"reminder_deleted_plan_{out_b['appointment']['id']}"
    ) == "2027-02-10"
    backup = store_b.export_data()
    store_a.import_data(backup)
    assert store_a.get_app_state(f"reminder_deleted_{appt_a}") == (
        "2026-06-02T08:00:00"
    )
    assert store_a.get_app_state(f"reminder_deleted_plan_{appt_a}") == (
        "2027-02-10"
    )
    store_a.update_appointment_partial(appt_a, status="cancelled")
    store_a.update_appointment_partial(appt_a, status="upcoming")
    assert store_a.list_reminders(False) == []


# ---------------------------------------------------------------- [15]
def test_import_session_updated_at_backfilled_from_messages(tmp_path):
    # 第194轮 [15]：会话 updated_at 不能早于最后一条消息时间
    store = _store(tmp_path, "t15")
    d40 = (date.today() - timedelta(days=40)).isoformat()
    d2 = (date.today() - timedelta(days=2)).isoformat()
    payload = {
        "version": 1,
        "sessions": [{
            "id": "legacy-sess",
            "title": "头晕",
            "profile": "妈妈",
            "created_at": d40 + "T08:00:00",
            "messages": [
                {"role": "user", "content": "头晕",
                 "created_at": d40 + "T08:00:00"},
                {"role": "assistant", "content": "**高危**，请立即就医。",
                 "created_at": d2 + "T08:00:00"},
            ],
        }],
    }
    store.import_data(payload)
    sessions = store.list_sessions(10, None, False, 0)
    assert len(sessions) == 1
    assert sessions[0]["updated_at"] == d2 + "T08:00:00", sessions[0]


# ---------------------------------------------------------------- [14]
def test_single_profile_insights_risk_not_gated_by_session_updated(
    client_and_store
):
    # 第194轮 [14]：sessions 按 updated_at 为空时仍读取窗口内风险答复
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "58"})
    d40 = (date.today() - timedelta(days=40)).isoformat()
    d2 = (date.today() - timedelta(days=2)).isoformat()
    store._conn.execute(
        "INSERT INTO sessions(id, title, created_at, updated_at,"
        " favorite, archived, tags, profile)"
        " VALUES (?, ?, ?, ?, 0, 0, '[]', ?)",
        ("legacy", "头晕", d40 + "T08:00:00", d40 + "T08:00:00", "妈妈"),
    )
    store._conn.executemany(
        "INSERT INTO messages(session_id, role, content, metadata,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("legacy", "user", "头晕", "{}", d40 + "T08:00:00"),
            ("legacy", "assistant", "综合风险等级：高危，请立即就医。",
             "{}", d2 + "T08:00:00"),
        ],
    )
    store._conn.commit()
    resp = client.get(
        "/api/health/insights", params={"days": 30, "profile": "妈妈"}
    )
    assert resp.status_code == 200
    keys = [item.get("key") for item in resp.json().get("insights", [])]
    assert "consultation_risk" in keys, keys
    weekly = client.get(
        "/api/reports/weekly", params={"profile": "妈妈", "days": 7}
    )
    assert weekly.status_code == 200
    assert weekly.json()["consultations"]["risk"] == "high"
    # 第194轮复核 [R11]：窗口内会诊次数按消息日期补齐，不与风险答复矛盾
    assert weekly.json()["consultations"]["count"] >= 1


# ---------------------------------------------------------------- [17]
def test_deleted_profile_continuation_messages_truncated(
    tmp_path, monkeypatch
):
    # 第194轮 [17]：删档续聊会话的消息接口只返回删除之后的消息
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False)
    store = _store(tmp_path, "t17")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        store._now = lambda: "2026-06-01T08:00:00"
        store.save_profile("妈妈", {"age": "50"})
        store.save_exchange(
            "s1", "妈妈私密胸痛", "风险等级：高危。建议立即就医。",
            metadata={"usage": {"total_tokens": 1000}}, profile="妈妈",
        )
        store._now = lambda: "2026-06-02T08:00:00"
        store.delete_profile("妈妈")
        store._now = lambda: "2026-06-03T08:00:00"
        store.save_exchange("s1", "今天还有点不舒服", "多休息。", profile="")
        client = TestClient(api_server.app)
        resp = client.get(
            "/api/sessions/s1/messages", params={"limit": 0}
        )
        assert resp.status_code == 200
        contents = [m["content"] for m in resp.json()["messages"]]
        assert contents == ["今天还有点不舒服", "多休息。"], contents
    finally:
        store.close()


# ---------------------------------------------------------------- [20]
def test_old_deleted_profile_tags_stripped_on_continuation(tmp_path):
    # 第194轮 [20]：旧版本删档会话残留的用户标签在续聊时清除
    store = _store(tmp_path, "t20")
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange("s1", "胸痛", "风险等级：高危", profile="妈妈")
    store.set_tags("s1", ["抑郁", "化疗"])
    store.delete_profile("妈妈")
    # 模拟旧版本删档行：缺「标签已清洗」标记且残留用户标签
    store._conn.execute(
        "UPDATE sessions SET tags = ? WHERE id = 's1'",
        ('["抑郁","化疗","__deleted_profile__"]',),
    )
    store._conn.execute(
        "DELETE FROM app_state WHERE key LIKE 'deleted_tags_reset:%'"
    )
    store._conn.commit()
    store.save_exchange("s1", "今天还有点不舒服", "多休息。", profile="")
    rows = store.list_sessions(50, "", 0, False, 0, None, None, "")
    s1 = [r for r in rows if r["id"] == "s1"]
    assert s1, rows
    user_tags = [
        t for t in (s1[0].get("tags") or [])
        if t not in ("__deleted_profile__", "__deleted_live__")
    ]
    assert user_tags == [], s1[0]
    assert store.list_tags(False, "") == []


def test_old_backup_deleted_profile_tags_stripped_on_import(tmp_path):
    # 第194轮 [20]：旧备份恢复的删档会话只保留内部标记
    store = _store(tmp_path, "t20b")
    payload = {
        "version": 1,
        "sessions": [{
            "id": "old1",
            "title": "胸痛",
            "profile": "",
            "created_at": "2026-06-01T08:00:00",
            "updated_at": "2026-06-02T08:00:00",
            "tags": ["抑郁", "__deleted_profile__", "__deleted_live__"],
            "messages": [
                {"role": "user", "content": "胸痛",
                 "created_at": "2026-06-01T08:00:00"},
                {"role": "assistant", "content": "多休息。",
                 "created_at": "2026-06-02T08:00:00"},
            ],
        }],
    }
    store.import_data(payload)
    rows = store.list_sessions(50, "", 0, False, 0, None, None, "")
    item = [r for r in rows if r["id"] == "old1"]
    assert item, rows
    user_tags = [
        t for t in (item[0].get("tags") or [])
        if t not in ("__deleted_profile__", "__deleted_live__")
    ]
    assert user_tags == [], item[0]
    assert store.list_tags(False, "") == []


# ---------------------------------------------------------------- [4]
def test_reschedule_does_not_redirect_attached_auto_reminder(tmp_path):
    # 第194轮 [4]：改期时已挂预约的自动提醒不被当成脱钩旧提醒改指
    store = _store(tmp_path, "t4")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    d40 = (date.today() + timedelta(days=40)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    manual = store.add_reminder(
        "带医保卡", d28, note="自定义提醒", profile="妈妈",
        appointment_id=appt,
    )
    store.update_appointment_partial(
        appt, scheduled_at=f"{d40}T09:00"
    )
    view = store.get_visit_record(visit["id"])
    assert int(view["followup_reminder_id"]) == auto_id
    assert store.delete_reminder(manual["id"]) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") == ""
    store.update_appointment_partial(appt, status="cancelled")
    store.update_appointment_partial(appt, status="upcoming")
    pending = store.list_reminders(False, "妈妈")
    assert any(
        r["title"].startswith("复诊：") and int(r["appointment_id"]) == appt
        for r in pending
    ), pending


# ---------------------------------------------------------------- [12]
def test_delete_linked_manual_reminder_with_other_pending_no_tombstone(
    tmp_path,
):
    # 第194轮 [12]：手工提醒被旧链接写成 visit.followup_reminder_id 时，
    # 同预约仍有其它待办则删除它不写预约级墓碑
    store = _store(tmp_path, "t12")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d29 = (date.today() + timedelta(days=29)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    store.delete_reminder(out["reminder"]["id"])
    manual = store.add_reminder(
        "带医保卡", d28, note="自定义提醒", profile="妈妈",
        appointment_id=appt,
    )
    api_server._schedule_followup_sync(store, visit["id"])
    other_manual = store.add_reminder(
        "另一条手工", d29, note="x", profile="妈妈", appointment_id=appt
    )
    store.add_reminder(
        "复诊：高血压", d29, note=f"复诊 {d30}", profile="妈妈",
        appointment_id=appt,
    )
    assert store.set_visit_followup_links(
        visit["id"], appt, manual["id"]
    ) is True
    assert store.delete_reminder(manual["id"]) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") == ""
    store.update_appointment_partial(appt, status="cancelled")
    store.update_appointment_partial(appt, status="upcoming")
    pending = store.list_reminders(False, "妈妈")
    assert any(
        r["title"].startswith("复诊：") and int(r["appointment_id"]) == appt
        for r in pending
    ), (pending, other_manual)


# ---------------------------------------------------------------- [13]
def test_schedule_followup_fallback_prefers_auto_reminder(tmp_path):
    # 第194轮 [13]：后备扫描只认自动复诊文案，不选手工提醒
    store = _store(tmp_path, "t13")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    store.add_reminder(
        "带医保卡", d28, note="自定义提醒", profile="妈妈",
        appointment_id=appt,
    )
    store._conn.execute(
        "UPDATE visit_records SET followup_reminder_id = 0 WHERE id = ?",
        (visit["id"],),
    )
    store._conn.commit()
    again = api_server._schedule_followup_sync(store, visit["id"])
    assert again["reminder"]["id"] == auto_id, again
    assert again["reminder"]["title"].startswith("复诊：")
    assert int(
        store.get_visit_record(visit["id"])["followup_reminder_id"]
    ) == auto_id


# ---------------------------------------------------------------- [5][16]
def test_frontend_unassigned_confirmed_rechecks_after_restore():
    # 第194轮 [5]：确认按未指定档案发送后，恢复绑定到档案 P 时必须中止
    source = _app_js()
    assert "let unassignedConfirmed = false;" in source
    assert "unassignedConfirmed = true;" in source
    idx = source.find("if (unassignedConfirmed && sendProfile)")
    assert idx > 0
    block = source[idx: idx + 1800]
    assert "UNASSIGNED_DRAFT_PROFILE" in block
    assert "刚才的主诉未提交" in block
    # 第194轮复核 [R12]：程序化发送被拒绝时不得改写输入框与草稿
    assert "if (composerSubmit) {" in block


def test_frontend_profile_switch_guarded_without_session():
    # 第194轮 [16]：无会话在途提交期间换档必须被并发守卫拒绝
    source = _app_js()
    start = source.find("async function applySelectedProfile()")
    assert start > 0
    end = source.find("/* ---------- 事件绑定", start)
    assert end > start
    body = source[start:end]
    tail_idx = body.rfind("} else {\n    // 第194轮 [16]")
    assert tail_idx > 0
    tail = body[tail_idx: tail_idx + 600]
    assert "creatingSessionPromise" in tail
    assert "concurrencyBlockedHint()" in tail
    assert "els.profileSelect.value = previous;" in tail
    assert "profileSelectionSeq += 1;" in tail


# ================================================================ 复核回归
# ---------------------------------------------------------------- [R1]
def test_med_safety_bare_fu_forms_and_exclusions():
    # 第194轮复核 [R1]：med 侧裸「服」与 triage 同口径
    for text in (
        "我去年吃过华法林，现在仍在服，能吃布洛芬吗？",
        "我去年吃过华法林，现在继续服，能吃布洛芬吗？",
        "我去年吃过华法林，现在仍在服药，能吃布洛芬吗？",
    ):
        assert "华法林与非甾体抗炎药" in _alerts(text), text
    assert _alerts("我去年吃过华法林，现在还在服务，能吃布洛芬吗？") == []
    assert _alerts("我去年吃过华法林，现在还在服气，能吃布洛芬吗？") == []


# ---------------------------------------------------------------- [R2]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，下面没有粉色",
        "孕8周，下面没见粉色",
        "孕8周，下面不是粉色",
        "孕8周，下面的粉色药片能吃吗",
        "孕8周，下面这个粉色的药能吃吗",
        "孕8周，下面有点粉红色的疹子",
        "孕8周，下面有点褐色的斑",
        "孕8周，下面有点粉红色疹子",
    ],
)
def test_pregnancy_site_color_negation_and_non_bleeding_noun(text):
    # 第194轮复核 [R2]：否认/指代/药片/皮疹不算孕产期出血
    assert "孕产期出血" not in _matches(text), (text, _matches(text))


def test_pregnancy_site_color_still_positive():
    for text in (
        "孕8周，下面有点粉色",
        "孕8周，下面有点褐色",
        "孕8周，阴道有点粉色",
        "孕8周，下面有点淡粉色",
    ):
        assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [R5]
def test_en_dont_take_condition_clause_warns():
    # 第194轮复核 [R5]：don't/do not + 条件从句同样豁免否认
    for text in (
        "I don't take warfarin unless I eat first, can I take ibuprofen?",
        "I don't take warfarin on an empty stomach, can I take ibuprofen?",
        "I do not take warfarin without food, can I take ibuprofen?",
    ):
        assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_en_never_emphatic_when_not_exempted():
    # 第194轮复核 [R5]：never even/when 等强调否认不得误当在用
    for text in (
        "I never even take warfarin when I feel dizzy, can I take ibuprofen?",
        "I never take warfarin when I am pregnant, can I take ibuprofen?",
    ):
        assert _alerts(text) == [], (text, _alerts(text))


# ---------------------------------------------------------------- [R6]
def test_restart_object_before_bare_fu_other_drug():
    # 第194轮复核 [R6]：宾语前置裸「服」续用归给他药，不复活停用本药
    for text in (
        "停了华法林三年，二甲双胍还在服，今天头撞到门框",
        "停了华法林三年，二甲双胍仍在服，今天头撞到门框",
        "停了华法林三年，二甲双胍继续服，今天头撞到门框",
        "停了华法林三年，阿司匹林还在服，今天头撞到门框",
    ):
        assert "抗凝治疗期间头部外伤" not in _matches(text), text
    # 本药裸「服」续用仍按当前用药
    assert "抗凝治疗期间头部外伤" in _matches(
        "停了华法林三年，现在还在服，今天头撞到门框"
    )


# ---------------------------------------------------------------- [R3]
def test_blank_profile_twins_edit_titles_reimport_no_stale(tmp_path):
    # 第194轮复核 [R3]：空档案/成员同秒行互改标题后重导不得补插旧副本
    src = _store(tmp_path, "r3src")
    src._now = lambda: "2026-01-01T08:00:00"
    src.add_appointment(
        "B", "复查", "外科", "张", "", "2026-06-09T10:00", "upcoming", "n2"
    )
    src.add_appointment(
        "", "复查", "外科", "张", "", "2026-06-09T10:00", "upcoming", "n2"
    )
    src.add_appointment(
        "B", "抽血", "外科", "张", "", "2026-06-09T10:00", "upcoming", "n1"
    )
    payload = src.export_data()
    tgt = _store(tmp_path, "r3tgt")
    tgt._now = lambda: "2026-01-02T08:00:00"
    tgt.add_appointment("Z", "占位", scheduled_at="2026-05-01T09:00")
    tgt._now = lambda: "2026-01-01T08:00:00"
    assert tgt.import_data(copy.deepcopy(payload)).get("appointments") == 3
    tgt._now = lambda: "2026-01-03T08:00:00"
    tgt.update_appointment_partial(3, title="抽血")
    tgt.update_appointment_partial(4, title="复查")
    assert tgt.import_data(copy.deepcopy(payload)).get("appointments") in (
        0, None
    )
    assert tgt.import_data(copy.deepcopy(payload)).get("appointments") in (
        0, None
    )
    rows = tgt.list_appointments(None, None, False, 100, 0)
    assert len(rows) == 4, rows


# ---------------------------------------------------------------- [R4]
def test_deleted_profile_restore_truncates_context_and_clears_stm(
    tmp_path, monkeypatch
):
    # 第194轮复核 [R4]：删档续聊的模型上下文不恢复删档前消息，
    # 同进程遗留 STM 也要被清空重建
    store = _store(tmp_path, "r4")
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s1", "妈妈私密胸痛", "风险等级：高危。建议立即就医。",
        profile="妈妈",
    )
    store._now = lambda: "2026-06-02T08:00:00"
    store.delete_profile("妈妈")

    def _run(stm):
        dummy = type(
            "D", (), {"short_term_memory": stm, "session_store": store}
        )()
        asyncio.run(SwarmCoordinator._restore_short_term_context(dummy, "s1"))
        session = stm.get_session("s1")
        raw = session.messages if session else []
        out = []
        for item in raw:
            if isinstance(item, dict):
                out.append((item.get("role"), item.get("content")))
            else:
                out.append((item.role, item.content))
        return out

    # A：同进程 STM 仍含删档前消息
    stm_a = ShortTermMemory()
    stm_a.add_message(
        session_id="s1", role="user", content="妈妈私密胸痛"
    )
    stm_a.add_message(
        session_id="s1", role="assistant", content="风险等级：高危。"
    )
    assert _run(stm_a) == []
    # B：首次续聊（尚无活跃标记），库内消息全部属于已删档案
    assert _run(ShortTermMemory()) == []
    # C：续聊落库后仅恢复删除之后的消息
    store._now = lambda: "2026-06-03T08:00:00"
    store.save_exchange("s1", "今天还有点不舒服", "多休息。", profile="")
    assert _run(ShortTermMemory()) == [
        ("user", "今天还有点不舒服"),
        ("assistant", "多休息。"),
    ]


# ---------------------------------------------------------------- [R7]
def test_api_generated_reminder_delete_writes_tombstone(tmp_path):
    # 第194轮复核 [R7]：API「提醒」按钮生成的「就诊：…」+预约时间备注
    # 属于系统自动提醒，删除时同预约另有 pending 也要写墓碑
    store = _store(tmp_path, "r7")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d29 = (date.today() + timedelta(days=29)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    store.delete_reminder(out["reminder"]["id"])
    api_rem = store.add_reminder(
        "就诊：复诊：高血压", d29, f"{d30} 09:00 内科 张",
        profile="妈妈", appointment_id=appt,
    )
    store.set_visit_followup_links(visit["id"], appt, api_rem["id"])
    store.add_reminder(
        "带医保卡", d28, note="自定义提醒", profile="妈妈",
        appointment_id=appt,
    )
    assert store.delete_reminder(api_rem["id"]) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") != ""


# ---------------------------------------------------------------- [R8]
def test_detached_manual_reminder_linked_with_other_pending_no_tombstone(
    tmp_path,
):
    # 第194轮复核 [R8]：脱钩手工提醒经就诊链接指向仍有自动待办的预约，
    # 删除时不写预约墓碑
    store = _store(tmp_path, "r8")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    manual = store.add_reminder(
        "带医保卡", d28, note="自定义提醒", profile="妈妈",
        appointment_id=0,
    )
    assert store.set_visit_followup_links(
        visit["id"], appt, manual["id"]
    ) is True
    assert store.delete_reminder(manual["id"]) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") == ""
    store.update_appointment_partial(appt, status="cancelled")
    store.update_appointment_partial(appt, status="upcoming")
    pending = store.list_reminders(False, "妈妈")
    assert any(
        r["title"].startswith("复诊：") and int(r["appointment_id"]) == appt
        for r in pending
    ), pending


# ---------------------------------------------------------------- [R9]
def test_user_tags_added_after_continuation_survive(tmp_path):
    # 第194轮复核 [R9]：删档续聊后用户新增标签在后续续聊与导出导入中保留
    store = _store(tmp_path, "r9")
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange("s1", "胸痛", "风险等级：高危", profile="妈妈")
    store.delete_profile("妈妈")
    store.save_exchange("s1", "继续问", "多休息。", profile="")
    store.set_tags("s1", ["复诊", "重要"])
    store.save_exchange("s1", "再问", "多喝水。", profile="")
    rows = store.list_sessions(50, "", 0, False, 0, None, None, "")
    item = [r for r in rows if r["id"] == "s1"][0]
    assert "复诊" in item["tags"] and "重要" in item["tags"], item
    backup = store.export_data()
    other = _store(tmp_path, "r9b")
    other.import_data(copy.deepcopy(backup))
    rows2 = other.list_sessions(50, "", 0, False, 0, None, None, "")
    item2 = [r for r in rows2 if r["id"] == "s1"][0]
    assert "复诊" in item2["tags"] and "重要" in item2["tags"], item2
    assert other.list_tags(False, "")


# ---------------------------------------------------------------- [R10]
def test_followup_fallback_skips_lookalike_manual_reminder(tmp_path):
    # 第194轮复核 [R10]：标题「复诊：带医保卡」/备注「复诊时带医保卡」
    # 这类手工提醒不能被后备扫描当成自动复诊提醒
    store = _store(tmp_path, "r10")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d29 = (date.today() + timedelta(days=29)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    store.add_reminder(
        "复诊：带医保卡", d28, f"{d30} 带医保卡", profile="妈妈",
        appointment_id=appt,
    )
    store.add_reminder(
        "带医保卡", d29, "复诊时带医保卡", profile="妈妈",
        appointment_id=appt,
    )
    store.set_visit_followup_links(visit["id"], appt, 0)
    again = api_server._schedule_followup_sync(store, visit["id"])
    assert again["reminder"]["id"] == auto_id, again
    assert again["reminder"]["title"].startswith("复诊：")


def test_followup_fallback_accepts_legacy_auto_note(tmp_path):
    # 第194轮复核 [R10]：旧版系统提醒备注仅为「复诊」仍属自动提醒
    store = _store(tmp_path, "r10b")
    store.save_profile("妈妈", {"age": "58"})
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    store.update_reminder(
        auto_id, note="复诊"
    )
    store.set_visit_followup_links(visit["id"], appt, 0)
    again = api_server._schedule_followup_sync(store, visit["id"])
    assert again["reminder"]["id"] == auto_id, again


# ================================================================ 第二轮复核回归
# ---------------------------------------------------------------- [S1]
@pytest.mark.parametrize(
    "text",
    [
        "产后大腿中间侧切流血",
        "产后大腿中间伤口流血",
        "产后大腿中间切口流血",
        "产后大腿中间侧切出血",
    ],
)
def test_obstetric_mid_limb_episiotomy_still_pregnancy_bleeding(text):
    # 第194轮复核 [S1]：侧切/切口/伤口不是明确外伤动词
    assert "孕产期出血" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [S2]
@pytest.mark.parametrize(
    "text",
    [
        "我怀孕8周，舌头下面呈粉红色",
        "我怀孕8周，指甲下面有点暗红色",
        "我怀孕8周，眼睛下面有点粉色",
    ],
)
def test_pregnancy_color_body_part_below_not_bleeding(text):
    # 第194轮复核 [S2]：舌头/指甲/眼睛「下面」是方位词，不是部位锚点
    assert "孕产期出血" not in _matches(text), (text, _matches(text))


def test_pregnancy_color_below_history_not_bleeding():
    result = _red("舌头下面呈粉红色", {"history": "怀孕8周"})
    assert "孕产期出血" not in (result.get("matches") or [])
    assert "孕产期出血" in _matches("下面有点粉色", {"history": "怀孕8周"})


# ---------------------------------------------------------------- [S3]
@pytest.mark.parametrize(
    "text",
    [
        "I'm not taking warfarin without food, can I take ibuprofen?",
        "I never take warfarin 5mg on an empty stomach, can I take ibuprofen?",
        "I never take warfarin, unless I have eaten, can I take ibuprofen?",
        "I have never taken warfarin on an empty stomach, can I take ibuprofen?",
    ],
)
def test_en_habit_condition_expanded_prefix_and_dose(text):
    # 第194轮复核 [S3]：裸 not/完成体/剂量/逗号都应豁免否认
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_en_never_when_not_exempt_in_triage():
    # 第194轮复核 [S3]：triage 与 med 统一收窄，when 不豁免
    result = red("刚才撞到头了", {"history": "I never take warfarin when I am pregnant"})
    assert "抗凝治疗期间头部外伤" not in (result.get("matches") or [])
    assert "抗凝治疗期间头部外伤" in _matches(
        "I never take warfarin without food，今天头撞到门框"
    )


# ---------------------------------------------------------------- [S4]
def test_bare_fu_non_drug_compounds_excluded():
    # 第194轮复核 [S4]：服役/服侍等复合词不算服药续用
    for phrase in ("还在服役", "还在服侍"):
        assert _alerts(f"停了华法林三年，现在{phrase}，能吃布洛芬吗") == []
        result = red(
            "刚才撞到头了", {"history": f"停了华法林三年，现在{phrase}"}
        )
        assert "抗凝治疗期间头部外伤" not in (result.get("matches") or [])


def test_restart_object_before_captures_drug_name_without_adverb():
    # 第194轮复核 [S4]：捕获组不能吞掉副词
    from core.medication_safety import _RESTART_OBJECT_BEFORE_RE

    match = _RESTART_OBJECT_BEFORE_RE.search("二甲双胍还在服药")
    assert match is not None and match.group(1) == "二甲双胍"


# ---------------------------------------------------------------- [S5]
def test_system_reminder_helper_requires_system_title():
    # 第194轮复核 [S5]：手工标题 + 备注「复诊」不算系统提醒
    from memory.session_store import _system_followup_reminder

    assert _system_followup_reminder({"title": "带医保卡", "note": "复诊"}) is False
    assert _system_followup_reminder(
        {"title": "带医保卡", "note": "复诊 2026-12-20"}
    ) is False
    assert _system_followup_reminder(
        {"title": "复诊：高血压", "note": "复诊"}
    ) is True
    assert _system_followup_reminder(
        {"title": "复诊：高血压", "note": "复诊 2026-12-20"}
    ) is True
    assert _system_followup_reminder(
        {"title": "就诊：复诊：高血压", "note": "2027-01-17 09:00 内科 张"}
    ) is True


def test_delete_manual_reminder_with_fuzhen_note_no_tombstone(tmp_path):
    # 第194轮复核 [S5]：手工提醒备注写成「复诊」也不写预约墓碑
    store = _store(tmp_path, "s5")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    manual = store.add_reminder(
        "带医保卡", d28, note="复诊", profile="妈妈", appointment_id=appt
    )
    assert store.delete_reminder(manual["id"]) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") == ""


# ---------------------------------------------------------------- [S6]
def test_delete_manual_with_linked_detached_pending_no_tombstone(tmp_path):
    # 第194轮复核 [S6]：经就诊链接指向的脱钩待办同样算「其它待办」
    store = _store(tmp_path, "s6")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    # 直接挂在预约上的待办为空；改为经就诊链接的脱钩待办
    store._conn.execute(
        "UPDATE reminders SET appointment_id = 0 WHERE id = ?",
        (auto_id,),
    )
    store._conn.commit()
    manual = store.add_reminder(
        "带医保卡", d28, note="自定义提醒", profile="妈妈",
        appointment_id=appt,
    )
    assert store.delete_reminder(manual["id"]) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") == ""


# ---------------------------------------------------------------- [S8]
def test_frontend_confirmed_unassigned_keeps_sentinel():
    # 第194轮复核 [S8]：确认按未指定档案发送时保留哨兵，程序化中止后仍会拦截
    source = _app_js()
    idx = source.find("const confirmedBeforeProfile = draftProfile;")
    assert idx > 0
    block = source[idx: idx + 700]
    assert "confirmedBeforeProfile === UNASSIGNED_DRAFT_PROFILE" in block
    assert "safeSessionSet(DRAFT_PROFILE_KEY, UNASSIGNED_DRAFT_PROFILE)" in block
    assert "draftProfileMemory = UNASSIGNED_DRAFT_PROFILE" in block


# ---------------------------------------------------------------- [S9]
def test_set_tags_on_legacy_deleted_session_survives_continuation(tmp_path):
    # 第194轮复核 [S9]：升级后首次续聊前显式设置的标签不被误清
    store = _store(tmp_path, "s9")
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange("s1", "胸痛", "风险等级：高危", profile="妈妈")
    store.delete_profile("妈妈")
    store._conn.execute(
        "UPDATE sessions SET tags = ? WHERE id = 's1'",
        ('["抑郁","__deleted_profile__"]',),
    )
    store._conn.execute(
        "DELETE FROM app_state WHERE key LIKE 'deleted_tags_reset:%'"
    )
    store._conn.commit()
    store.set_tags("s1", ["复诊"])
    store.save_exchange("s1", "继续问", "多喝水", profile="")
    rows = store.list_sessions(50, "", 0, False, 0, None, None, "")
    item = [r for r in rows if r["id"] == "s1"][0]
    assert "复诊" in item["tags"] and "抑郁" not in item["tags"], item


# ---------------------------------------------------------------- [S10]
def test_fallback_reuses_single_edited_auto_reminder(tmp_path):
    # 第194轮复核 [S10]：备注被改写的唯一系统前缀提醒在链接缺失时仍复用
    store = _store(tmp_path, "s10")
    store.save_profile("妈妈", {"age": "58"})
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    store.update_reminder(auto_id, note="复诊：带医保卡")
    store.set_visit_followup_links(visit["id"], appt, 0)
    again = api_server._schedule_followup_sync(store, visit["id"])
    assert again["reminder"]["id"] == auto_id, again
    assert again["reminder_created"] is False


# ---------------------------------------------------------------- [S11]
def test_coordinator_restore_fail_closed_on_cutoff_error():
    # 第194轮复核 [S11]：删档状态查询异常时清空 STM 且不恢复历史
    class _BrokenStore:
        def deleted_profile_restore_cutoff(self, session_id):
            raise RuntimeError("database is locked")

    stm = ShortTermMemory()
    stm.add_message(session_id="s1", role="user", content="secret")
    dummy = type(
        "D", (), {"short_term_memory": stm, "session_store": _BrokenStore()}
    )()
    asyncio.run(SwarmCoordinator._restore_short_term_context(dummy, "s1"))
    assert stm.get_session("s1") is None


# ---------------------------------------------------------------- [S12]
def test_weekly_risk_query_gated_by_sessions():
    # 第194轮复核 [S12]：保留 sessions 门控（R11 已按消息日期补齐会话）
    source = (ROOT / "api_server.py").read_text(encoding="utf-8")
    assert "if profile is not None and sessions:" in source


def red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def test_delete_same_title_attached_reminder_writes_tombstone(tmp_path):
    # 第194轮复核 [S5] 兼容：与预约同名的附着提醒（备注被改写）删除仍写
    # 墓碑（round150 契约）
    store = _store(tmp_path, "s5b")
    store.save_profile("妈妈", {"age": "58"})
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    store._conn.execute(
        "UPDATE reminders SET note = '手机提醒' WHERE id = ?", (auto_id,)
    )
    store._conn.commit()
    assert store.delete_reminder(auto_id) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") != ""


# ================================================================ 第三轮复核回归
# ---------------------------------------------------------------- [T1]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，疼痛持续三天",
        "无发热、胸痛，疼痛已持续两小时",
        "无发热、胸痛，疼痛已经持续两小时",
        "无发热、胸痛，疼痛有三天了",
        "无发热、胸痛，疼痛加重",
        "无发热、胸痛，疼痛加剧",
        "无发热、胸痛，疼痛恶化",
        "无发热、胸痛，疼痛越来越重",
        "无发热、胸痛，疼痛更厉害了",
        "无发热、胸痛，疼痛已三天",
    ],
)
def test_enum_pain_continuation_prolonged_and_worsening(text):
    # 第194轮复核 [T1]：疼痛名词后的病程/时长变体同样是阳性续句
    assert "胸痛" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [T2]
@pytest.mark.parametrize(
    "text",
    [
        "I'm not taking warfarin without food，今天头撞到门框",
        "I have never taken warfarin on an empty stomach，今天头撞到门框",
    ],
)
def test_triage_en_habit_prefix_matches_progressive_and_perfect(text):
    # 第194轮复核 [T2]：triage 与 med 习惯句前缀口径对齐
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_triage_en_habit_history_haven_taken():
    result = _red(
        "刚才撞到头了", {"history": "I haven't taken warfarin without food"}
    )
    assert "抗凝治疗期间头部外伤" in (result.get("matches") or [])


# ---------------------------------------------------------------- [T4][T5]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，下面有点粉红色的小疹子",
        "孕8周，下面有点红色小疹子",
        "孕8周，下面有点粉红色的细小疹子",
        "孕8周，胸口下面有点粉色",
        "孕8周，肚脐下面有点粉色",
        "孕8周，小腹下面有点粉色",
        "孕8周，乳房下面有点粉色",
    ],
)
def test_pregnancy_color_modified_rash_and_body_parts(text):
    # 第194轮复核 [T4][T5]：带修饰皮疹与更多身体部位方位词不误报
    assert "孕产期出血" not in _matches(text), (text, _matches(text))


def test_pregnancy_color_belly_below_still_flagged():
    assert "孕产期出血" in _matches("孕8周，肚子下面有点粉色")


# ---------------------------------------------------------------- [T6][T7]
def test_delete_same_title_manual_with_auto_pending_no_tombstone(tmp_path):
    # 第194轮复核 [T6]：同预约仍有直接待办时，同名手工提醒不写墓碑
    store = _store(tmp_path, "t6")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    manual = store.add_reminder(
        "复诊：高血压", d28, note="带医保卡", profile="妈妈",
        appointment_id=appt,
    )
    assert store.delete_reminder(manual["id"]) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") == ""


def test_delete_title_edited_linked_auto_reminder_writes_tombstone(tmp_path):
    # 第194轮复核 [T7]：标题被改但经就诊链接指向本预约的自动提醒仍写墓碑
    store = _store(tmp_path, "t7")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    auto_id = out["reminder"]["id"]
    store.update_reminder(auto_id, title="高血压复查")
    store.add_reminder(
        "带医保卡", d28, note="自定义提醒", profile="妈妈",
        appointment_id=appt,
    )
    assert store.delete_reminder(auto_id) is True
    assert str(store.get_app_state(f"reminder_deleted_{appt}") or "") != ""


# ---------------------------------------------------------------- [T9]
def test_fallback_does_not_claim_lookalike_manual_title(tmp_path):
    # 第194轮复核 [T9]：手工标题「复诊：带医保卡」与预约标题不符，
    # 后备扫描不认领并新建自动复诊提醒
    store = _store(tmp_path, "t9")
    store.save_profile("妈妈", {"age": "58"})
    d28 = (date.today() + timedelta(days=28)).strftime("%Y-%m-%d")
    d30 = (date.today() + timedelta(days=30)).strftime("%Y-%m-%d")
    visit = store.add_visit_record(
        "妈妈",
        diagnosis="高血压",
        visit_date=date.today().isoformat(),
        next_followup_date=d30,
    )
    out = api_server._schedule_followup_sync(store, visit["id"])
    appt = out["appointment"]["id"]
    store.delete_reminder(out["reminder"]["id"])
    store.add_reminder(
        "复诊：带医保卡", d28, note="带医保卡", profile="妈妈",
        appointment_id=appt,
    )
    store.set_visit_followup_links(visit["id"], appt, 0)
    again = api_server._schedule_followup_sync(store, visit["id"])
    assert again["reminder"]["title"].startswith("复诊："), again
    assert again["reminder"]["title"] != "复诊：带医保卡", again


# ---------------------------------------------------------------- [T11]
def test_frontend_sentinel_cleared_after_successful_send():
    # 第194轮复核 [T11]：已消费的未归属哨兵在发送成功后清理
    source = _app_js()
    assert "let unassignedSentinelPending = false;" in source
    assert "unassignedSentinelPending = true;" in source
    idx = source.find("if (unassignedSentinelPending) {")
    assert idx > 0
    block = source[idx: idx + 700]
    assert "safeSessionRemove(DRAFT_PROFILE_KEY)" in block
    assert "draftProfileMemory = null" in block
