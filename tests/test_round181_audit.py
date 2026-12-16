# -*- coding: utf-8 -*-
"""第一百八十一轮审查修复的回归测试。"""
import asyncio
import copy
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.ratelimit import SlidingWindowLimiter
from core.triage import (
    _normalize_menstrual_nicknames,
    detect_red_flags,
    patient_complaint_text,
)
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:00:00"
TOKEN = "r181-secret-token-0123456789"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _d(days):
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    store = SessionStore(str(tmp_path / "api.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "刚发生的胸痛是什么病",
        "刚开始的胸痛是什么病",
        "才发生的胸痛是什么病",
        "胸痛是什么病，刚发生的",
    ],
)
def test_new_onset_complaint_definition_kept(text):
    # 第181轮 [1] 及复核 [2]：明确的新发时间词是新发线索，
    # 定义问句不能整句按科普丢弃，胸痛急症必须触发
    assert "胸痛" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病",
        "最新发布的胸痛是什么病",
        "最新发现的胸痛是什么病",
        "最新发现：胸痛是什么病",
        "新发脑出血是什么病",
    ],
)
def test_definition_pure_term_or_media_still_dropped(text):
    # 对照：纯术语定义问句与含「最新发布/新发病例」的媒体科普仍丢弃
    # （第181轮复核 [2]：不把裸「新发」加入子串词表）
    assert patient_complaint_text(text) == ""
    assert _red(text)["level"] == "none"


def test_new_case_media_phrase_not_course_context():
    assert _red("新发病例，胸痛是什么病")["level"] == "none"
    assert _red("新发的胸痛是什么病")["level"] == "none"


# ---------------------------------------------------------------- [2][7]
@pytest.mark.parametrize(
    ("text", "context"),
    [
        ("孕8周，肚子疼上完厕所擦完有点粉色", None),
        ("孕8周，肚子疼擦了有点粉色", None),
        ("孕8周，腰酸擦完有点粉色", {"history": "孕20周"}),
        ("孕8周，肚子疼擦了一下有点粉色", None),
        ("孕8周，肚子疼擦了下有点粉色", None),
        ("孕8周，肚子疼擦了擦有点粉色", None),
        ("孕8周，肚子疼擦拭后有点粉色", None),
        ("孕20周，手腕疼擦过后有点褐色", None),
    ],
)
def test_wipe_result_verbs_not_excluded_by_prior_symptom_site(
    text, context
):
    # 第181轮 [2][7]：裸「擦完/擦了/擦过/擦了一下/擦了擦/擦拭后」
    # 同样是擦拭检查，不能按擦伤部位把孕产期出血排除
    assert "孕产期出血" in _matches(text, context), text


@pytest.mark.parametrize(
    "text",
    [
        "孕20周，额头擦出来有点粉色",
        "孕8周，擦伤手臂后纸上有点粉色",
        "孕8周，擦到额头有点红",
        "孕8周，肚皮擦到发红",
        "孕8周，擦破皮有点红",
        "孕8周，擦伤的地方有点红",
        "孕8周，肚皮擦了药有点红",
        # 第181轮复核 [1]：外用药/化妆品名首字不是颜色结果补语
        "孕8周，额头擦了红霉素有点红",
        "孕8周，肚皮擦了红花油有点红",
        "孕8周，脸上擦了粉底有点红",
    ],
)
def test_wipe_result_verbs_keep_real_abrasion_excluded(text):
    # 对照：真擦伤/用药发红仍按擦伤部位排除
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，头轻轻撞了一下",
        "吃华法林期间头稍微撞了一下墙",
        "头略微磕到了门框",
        "头微微碰了一下",
    ],
)
def test_anticoagulant_gentle_head_bump(text):
    # 第181轮 [3]：轻/微程度副词不阻断头部外伤识别
    matches = _matches(text, {"history": "服用华法林"})
    assert "抗凝治疗期间头部外伤" in matches, text


def test_gentle_words_without_bump_not_trauma():
    assert _red(
        "头有点晕", {"history": "服用华法林"}
    )["level"] != "emergency"
    # 第181轮复核 [8]：伤感/伤风/伤神不是头部外伤
    for text in ("心里头微微伤感", "头轻微伤风了", "头稍微伤神"):
        assert _red(
            text, {"medications": "华法林"}
        )["level"] == "none", text


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "prefix", ["不得不", "不能不", "不会不", "不敢不", "不可不"]
)
def test_child_receiver_bare_double_negation_triage(prefix):
    # 第181轮 [8]：裸双否定「不得不给他/不能不喂孩子」必须算患儿受益
    history = f"孩子奶奶{prefix}给他吃华法林"
    assert "抗凝治疗期间头部外伤" in _matches(
        "孩子今天头撞到桌角了", {"age": "3岁", "history": history}
    ), history


@pytest.mark.parametrize(
    "prefix", ["不得不", "不能不", "不会不", "不敢不", "不可不"]
)
def test_child_receiver_bare_double_negation_medication(prefix):
    alerts = _alerts(
        f"孩子奶奶{prefix}给他喂华法林，现在发烧了能吃布洛芬吗",
        {"age": "3岁"},
    )
    assert "华法林与非甾体抗炎药" in alerts, prefix


@pytest.mark.parametrize("prefix", ["不能", "不要", "不敢", "没"])
def test_child_receiver_single_negation_still_excluded(prefix):
    # 对照：真实否定受益仍不算患儿服药
    assert _alerts(
        f"孩子奶奶{prefix}给他喂华法林，现在发烧了能吃布洛芬吗",
        {"age": "3岁"},
    ) == [], prefix


# ---------------------------------------------------------------- [9]
def test_past_negated_use_with_intent_still_checked():
    # 第181轮 [9]：「以前没吃过」是否认未用药，拟用询问仍提示相互作用
    alerts = _alerts(
        "以前没吃过布洛芬，现在能吃吗", {"medications": "华法林"}
    )
    assert "华法林与非甾体抗炎药" in alerts
    assert "华法林与非甾体抗炎药" in _alerts(
        "以前没吃过布洛芬，现在想吃一片可以吗", {"medications": "华法林"}
    )
    assert "华法林与非甾体抗炎药" in _alerts(
        "之前没吃过布洛芬，现在能吃吗", {"medications": "华法林"}
    )


def test_actual_past_use_still_skipped():
    # 对照：真实既往用药仍不按当前用药提示
    assert _alerts(
        "以前吃过布洛芬，现在能吃吗", {"medications": "华法林"}
    ) == []


@pytest.mark.parametrize(
    "text",
    [
        "以前没吃过布洛芬，现在可以怀孕吗",
        "以前没吃过布洛芬，现在可以打疫苗吗",
        "以前没吃过布洛芬，现在可以喂奶吗",
        "以前没吃过布洛芬，现在可以运动吗",
        "以前没吃过布洛芬，现在能吃柚子吗",
    ],
)
def test_past_negated_use_non_drug_intent_not_current_med(text):
    # 第181轮复核 [5]：意图词宾语是生活行为/非药物时不是在拟用本药
    assert _alerts(text, {"medications": "华法林"}) == [], text


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "text",
    [
        "我姨妈怀孕期间还在吃华法林",
        "我姨妈哺乳期间发烧",
        "我姨妈生病期间没人照顾",
        "姨妈感冒期间咳嗽",
    ],
)
def test_menstrual_nickname_relative_state_not_normalized(text):
    # 第181轮 [16]：亲戚自身孕育/患病状态不是患者经期线索
    assert _normalize_menstrual_nicknames(text) == text


def test_menstrual_nickname_own_period_still_normalized():
    assert _normalize_menstrual_nicknames(
        "大姨妈这次推迟了五天"
    ) == "月经这次推迟了五天"
    assert _normalize_menstrual_nicknames("姨妈期间肚子疼") == (
        "月经期间肚子疼"
    )


# ---------------------------------------------------------------- [5]
def test_adopt_backfills_links_and_profile_change_cleans_reminder(
    client_and_store,
):
    # 第181轮 [5]：接管脱钩提醒回写 visit.fa 与 appointment.owner_visit_id，
    # 改档案后取消预约不能留下跨成员无主 pending 提醒
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    store.save_profile("爸爸", {"age": "62"})
    dd = _d(30)
    store.import_data({
        "appointments": [{
            "id": 10, "profile": "妈妈", "title": "复诊：高血压",
            "scheduled_at": dd + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "", "next_followup_date": dd,
            "followup_appointment_id": 0, "followup_reminder_id": 20,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 20, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": dd, "note": f"复诊 {dd} 内科 张医生",
            "appointment_id": 0, "done": 0, "advance_days": 0,
            "created_at": T, "updated_at": T,
        }],
    })
    aid = int(store.list_appointments("妈妈")[0]["id"])
    resp = client.post(f"/api/appointments/{aid}/reminder")
    assert resp.status_code == 200, resp.text
    visit = store.get_visit_record(1)
    assert int(visit.get("followup_appointment_id") or 0) == aid
    pending_after_adopt = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert len(pending_after_adopt) == 1, pending_after_adopt
    reminder_id = int(pending_after_adopt[0]["id"])
    assert int(visit.get("followup_reminder_id") or 0) == reminder_id
    assert int(pending_after_adopt[0].get("appointment_id") or 0) == aid
    appt = store.get_appointment(aid)
    assert int(appt.get("owner_visit_id") or 0) == 1
    store._now = lambda: T2
    resp = client.patch(
        f"/api/appointments/{aid}",
        json={"profile": "爸爸", "status": "cancelled"},
    )
    assert resp.status_code == 200, resp.text
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert pending == [], pending
    visit = store.get_visit_record(1)
    assert int(visit.get("followup_appointment_id") or 0) == 0
    assert int(visit.get("followup_reminder_id") or 0) == 0


def test_legacy_half_linked_profile_change_cancel_cleans_reminder(
    client_and_store,
):
    # 第181轮 [5]：旧数据里 fa=0 但提醒已挂在预约上的半挂接，改档案
    # 并取消后同样清理，不留新成员名下无主待办
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    store.save_profile("爸爸", {"age": "62"})
    dd = _d(30)
    store.import_data({
        "appointments": [{
            "id": 10, "profile": "妈妈", "title": "复诊：高血压",
            "scheduled_at": dd + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "", "next_followup_date": dd,
            "followup_appointment_id": 0, "followup_reminder_id": 20,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 20, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": dd, "note": f"复诊 {dd} 内科 张医生",
            "appointment_id": 10, "done": 0, "advance_days": 0,
            "created_at": T, "updated_at": T,
        }],
    })
    aid = int(store.list_appointments("妈妈")[0]["id"])
    store._now = lambda: T2
    resp = client.patch(
        f"/api/appointments/{aid}",
        json={"profile": "爸爸", "status": "cancelled"},
    )
    assert resp.status_code == 200, resp.text
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert pending == [], pending
    visit = store.get_visit_record(1)
    assert int(visit.get("followup_reminder_id") or 0) == 0


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    "legacy_state",
    [
        "1",
        json.dumps({
            "previous": ["2027-01-01"],
            "last": T2,
            "legacy_day_changed": True,
        }),
    ],
)
def test_schedule_followup_legacy_reschedule_stale_tombstone(
    client_and_store, legacy_state
):
    # 第181轮 [10]：_schedule_followup_sync 识别旧版 "1"/legacy_day_changed，
    # 旧计划墓碑不能压制新计划提醒
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "50"})
    d2 = _d(40)
    store.import_data({
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "", "next_followup_date": d2,
            "followup_appointment_id": 0, "followup_reminder_id": 0,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "scheduled_at": d2 + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 1,
            "created_at": T, "updated_at": T,
        }],
    })
    store.set_app_state("reminder_deleted_1", T)
    store.set_app_state("appointment_rescheduled_1", legacy_state)
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    assert resp.json().get("reminder_created") is True


def test_schedule_followup_current_tombstone_still_suppresses(
    client_and_store,
):
    # 对照：当前计划墓碑（无改期记录）仍压制提醒创建
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "50"})
    d2 = _d(40)
    store.import_data({
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "", "next_followup_date": d2,
            "followup_appointment_id": 0, "followup_reminder_id": 0,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "scheduled_at": d2 + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 1,
            "created_at": T, "updated_at": T,
        }],
    })
    store.set_app_state("reminder_deleted_1", T)
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    assert resp.json().get("reminder_created") is not True


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "legacy_state",
    [
        "1",
        json.dumps({
            "previous": ["2027-01-01"],
            "last": T2,
            "legacy_day_changed": True,
        }),
    ],
)
def test_restore_linked_tomb_legacy_marker_keeps_reminder(
    client_and_store, legacy_state
):
    # 第181轮 [11]：恢复首分支（就诊仍链接脱钩提醒）同样识别旧版
    # "1"/legacy_day_changed，旧计划墓碑失效并保留/回挂提醒
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "50"})
    d2 = _d(40)
    store.import_data({
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "", "next_followup_date": d2,
            "followup_appointment_id": 0, "followup_reminder_id": 1,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "scheduled_at": d2 + "T09:00", "status": "cancelled",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": d2, "note": f"复诊 {d2} 内科",
            "appointment_id": 0, "done": 0, "advance_days": 0,
            "created_at": T, "updated_at": T,
        }],
    })
    store.set_app_state("reminder_deleted_1", T)
    store.set_app_state("appointment_rescheduled_1", legacy_state)
    store._now = lambda: T2
    resp = client.patch("/api/appointments/1", json={"status": "upcoming"})
    assert resp.status_code == 200, resp.text
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert len(pending) == 1, pending
    visit = store.get_visit_record(1)
    assert int(visit.get("followup_appointment_id") or 0) == 1
    assert int(visit.get("followup_reminder_id") or 0) == 1
    assert store.get_app_state("reminder_deleted_1") == ""


# ---------------------------------------------------------------- [17]
def test_last_previous_takes_precedence_over_legacy_flag(
    client_and_store,
):
    # 第181轮 [17]：已知 last_previous 等于当前计划日（同日只改时间）时，
    # legacy_day_changed 不能强制判为跨日而复活已删提醒
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    dd = _d(40)
    st0 = {"id": 1, "profile": "妈妈", "appointment_id": 0,
           "visit_date": T[:10], "department": "内科",
           "doctor": "张医生", "facility": "", "diagnosis": "高血压",
           "advice": "", "prescription": "", "next_followup_date": dd,
           "followup_appointment_id": 0, "followup_reminder_id": 0,
           "note": "", "created_at": T, "updated_at": T}
    store.import_data({"visit_records": [st0]})
    resp = client.post("/api/visits/1/schedule-followup")
    aid = int(resp.json()["appointment"]["id"])
    rid = int(resp.json()["reminder"]["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "DELETE FROM app_state WHERE key = ?",
            (f"reminder_deleted_plan_{aid}",),
        )
    store.set_app_state(
        f"appointment_rescheduled_{aid}",
        json.dumps({
            "previous": [dd],
            "last": T2,
            "last_previous": dd,
            "legacy_day_changed": True,
        }),
    )
    store._now = lambda: T2
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "upcoming"}
    ).status_code == 200
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert pending == [], pending
    assert store.get_app_state(f"reminder_deleted_{aid}")


def test_last_previous_cross_day_still_stale(client_and_store):
    # 对照：last_previous 与当前计划日不同（真实跨日改期）时旧墓碑失效，
    # 恢复后提醒照常重建
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    st0 = {"id": 1, "profile": "妈妈", "appointment_id": 0,
           "visit_date": T[:10], "department": "内科",
           "doctor": "张医生", "facility": "", "diagnosis": "高血压",
           "advice": "", "prescription": "", "next_followup_date": d2,
           "followup_appointment_id": 0, "followup_reminder_id": 0,
           "note": "", "created_at": T, "updated_at": T}
    appt = store.add_appointment(
        "妈妈", "复诊：高血压", scheduled_at=d2 + "T09:00",
        status="upcoming",
    )
    aid = int(appt["id"])
    store.import_data({"visit_records": [dict(
        st0, followup_appointment_id=aid, followup_reminder_id=0
    )]})
    store.set_app_state(
        f"appointment_rescheduled_{aid}",
        json.dumps({
            "previous": [d1], "last": T2, "last_previous": d1,
        }),
    )
    store.set_app_state(f"reminder_deleted_{aid}", T)
    store._now = lambda: T2
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "upcoming"}
    ).status_code == 200
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert len(pending) == 1, pending


# ---------------------------------------------------------------- [18]
def test_import_tombstone_recognizes_legacy_day_changed(tmp_path):
    # 第181轮 [18]：旧 CSV 提醒 + 已迁移 legacy_day_changed 标记的
    # 墓碑兜底与原始 "1" 同义，不能落成无主 pending 幽灵待办
    st = _store(tmp_path, "s18")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        d1, d2 = _d(30), _d(40)
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=d1 + "T09:00",
            status="upcoming",
        )
        aid = int(appt["id"])
        st.add_reminder(
            "复诊：高血压", d1, note=f"复诊 {d1} 内科",
            profile="妈妈", appointment_id=aid,
        )
        st.update_appointment_partial(aid, scheduled_at=d2 + "T09:00")
        st.set_app_state(
            f"appointment_rescheduled_{aid}",
            json.dumps({
                "previous": [d2], "last": T2,
                "legacy_day_changed": True,
            }),
        )
        st.delete_appointment(aid)
        csv = {
            "id": 77, "title": "复诊：高血压", "due_at": d1,
            "session_id": "", "profile": "妈妈",
            "note": f"复诊 {d1} 内科", "advance_days": 0,
            "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid, "done": False,
        }
        assert st.import_data({"reminders": [copy.deepcopy(csv)]})[
            "reminders"] == 0
    finally:
        st.close()


def test_reschedule_after_legacy_keeps_legacy_for_csv_tombstone(
    tmp_path,
):
    # 第181轮复核 [3]：旧版 "1" 经后续真实改期覆盖为 JSON 后仍保留
    # legacy_day_changed（更早的跨日日期无法从 previous 回溯），
    # 旧 CSV 提醒仍随已删预约墓碑跳过；同日判定则优先 last_previous
    st = _store(tmp_path, "s18b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        d0, d1, d2 = _d(20), _d(30), _d(40)
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=d0 + "T09:00",
            status="upcoming",
        )
        aid = int(appt["id"])
        st.add_reminder(
            "复诊：高血压", d0, note=f"复诊 {d0} 内科",
            profile="妈妈", appointment_id=aid,
        )
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE appointments SET scheduled_at = ? WHERE id = ?",
                (d1 + "T09:00", aid),
            )
        st.set_app_state(f"appointment_rescheduled_{aid}", "1")
        st.update_appointment_partial(
            aid, scheduled_at=d2 + "T09:00"
        )
        marker = json.loads(
            st.get_app_state(f"appointment_rescheduled_{aid}")
        )
        assert marker.get("legacy_day_changed") is True
        assert marker.get("last_previous") == d1
        st.delete_appointment(aid)
        csv = {
            "id": 78, "title": "复诊：高血压", "due_at": d0,
            "session_id": "", "profile": "妈妈",
            "note": f"复诊 {d0} 内科", "advance_days": 0,
            "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid, "done": False,
        }
        assert st.import_data({"reminders": [copy.deepcopy(csv)]})[
            "reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_daily_usage_explicit_blank_profile_filters_unassigned(tmp_path):
    # 第181轮 [14]：显式 profile="" 只统计未指定档案，不是全部成员
    st = _store(tmp_path, "s14")
    try:
        st.record_usage_event(
            "s1", "妈妈", {"total_tokens": 100}, 1
        )
        st.record_usage_event(
            "s2", "爸爸", {"total_tokens": 40}, 1
        )
        st.record_usage_event(
            "s3", "", {"total_tokens": 7}, 1
        )
        # 消息分支：未指定档案会话的 assistant 用量同样要按 "" 命中
        st.ensure_session("s4", "未指定", "")
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        with st._lock, st._conn:
            st._conn.execute(
                "INSERT INTO messages(session_id, role, content, metadata,"
                " created_at) VALUES (?, 'assistant', 'a', ?, ?)",
                (
                    "s4",
                    json.dumps({
                        "usage": {"total_tokens": 5}, "llm_calls": 1,
                    }),
                    now,
                ),
            )
        blank = st.daily_usage(7, False, "")
        assert blank["totals"]["usage"]["total_tokens"] == 12
        assert blank["totals"]["turns"] == 1
        everything = st.daily_usage(7)
        assert everything["totals"]["usage"]["total_tokens"] == 152
        mom = st.daily_usage(7, False, "妈妈")
        assert mom["totals"]["usage"]["total_tokens"] == 100
    finally:
        st.close()


def test_list_tags_explicit_blank_profile_filters_unassigned(tmp_path):
    # 第181轮 [14]：list_tags 同口径
    st = _store(tmp_path, "s14t")
    try:
        st.ensure_session("t1", "a", "妈妈")
        st.ensure_session("t2", "b", "")
        st.set_tags("t1", ["复诊"])
        st.set_tags("t2", ["未指定标签"])
        blank = st.list_tags(False, "")
        assert [t["name"] for t in blank] == ["未指定标签"]
        everything = st.list_tags(False)
        assert {t["name"] for t in everything} == {"复诊", "未指定标签"}
    finally:
        st.close()


def test_blank_profile_usage_and_tags_exclude_deleted_profile(tmp_path):
    # 第181轮复核 [6]：删档解绑的会话（profile='' + 内部标记）不能
    # 计入未指定档案的用量与标签
    st = _store(tmp_path, "s6d")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        st.ensure_session("s_mom", "妈妈会话", "妈妈")
        st.ensure_session("s_blank", "未指定会话", "")
        st.set_tags("s_mom", ["旧标签"])
        st.set_tags("s_blank", ["未指定标签"])
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        with st._lock, st._conn:
            for sid, tokens in (("s_mom", 100), ("s_blank", 7)):
                st._conn.execute(
                    "INSERT INTO messages(session_id, role, content,"
                    " metadata, created_at)"
                    " VALUES (?, 'assistant', 'a', ?, ?)",
                    (
                        sid,
                        json.dumps({
                            "usage": {"total_tokens": tokens},
                            "llm_calls": 1,
                        }),
                        now,
                    ),
                )
        assert st.delete_profile("妈妈") is True
        blank = st.daily_usage(7, False, "")
        assert blank["totals"]["usage"]["total_tokens"] == 7
        tags = st.list_tags(False, "")
        assert [t["name"] for t in tags] == ["未指定标签"], tags
    finally:
        st.close()


# ---------------------------------------------------------------- [6][12][13]
def _reset_auth_env(monkeypatch):
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    monkeypatch.delenv("MEDIX_PROXY_CLIENT_IP_HEADER", raising=False)
    monkeypatch.delenv("MEDIX_PROXY_SINGLE_HOP", raising=False)
    monkeypatch.setattr(
        api_server, "auth_failure_limiter",
        SlidingWindowLimiter(10, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(100, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_ipv6_global",
        SlidingWindowLimiter(60, window=300),
    )
    api_server._known_token_proofs.clear()


def test_single_ipv6_source_cannot_exhaust_rotation_budget(
    monkeypatch, tmp_path
):
    # 第181轮 [6] 及复核 [7]：单个 IPv6 /64 聚合桶最多失败 10 次，
    # 且只向本机代理轮换总预算贡献 10 次，其它前缀正确令牌首次
    # 请求不被 429
    _reset_auth_env(monkeypatch)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    store = _store(tmp_path, "s6")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 56201),
    )
    try:
        codes = [
            client.get(
                "/api/sessions",
                headers={
                    "X-Medix-Token": "bad-guess",
                    "X-Forwarded-For": "2001:db8:1::5",
                },
            ).status_code
            for _ in range(102)
        ]
        assert codes[:10] == [401] * 10, codes[:12]
        assert codes[10:] == [429] * 92, codes[8:14]
        response = client.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": TOKEN,
                "X-Forwarded-For": "198.51.100.9",
            },
        )
        assert response.status_code == 200, response.text
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        store.close()


def test_rotation_budget_caps_multi_ipv6_prefix_rotation(
    monkeypatch, tmp_path
):
    # 第181轮复核 [7]：伪造多个 IPv6 /64 轮换时，单源 10 次硬上限
    # × 轮换总预算 100 次，总计约 100 次失败比较后即 429，不能放大到
    # 数百次；同时保留单源上限不耗尽总预算
    _reset_auth_env(monkeypatch)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    # 放大全局 IPv6 预算以单独验证轮换总预算的硬上限
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_ipv6_global",
        SlidingWindowLimiter(1000, window=300),
    )
    store = _store(tmp_path, "s7")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 56202),
    )
    try:
        statuses = []
        for prefix in range(10):
            xff = f"2001:db8:{prefix + 1}::1"
            for _ in range(10):
                statuses.append(client.get(
                    "/api/sessions",
                    headers={
                        "X-Medix-Token": "bad-guess",
                        "X-Forwarded-For": xff,
                    },
                ).status_code)
        assert statuses == [401] * 100, statuses[-12:]
        for code in (
            client.get(
                "/api/sessions",
                headers={
                    "X-Medix-Token": "bad-guess",
                    "X-Forwarded-For": "2001:db8:63::1",
                },
            ).status_code
            for _ in range(3)
        ):
            assert code == 429, code
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        store.close()


def test_gate_source_distinguishes_ipv6_hosts_in_same_prefix(monkeypatch):
    # 第181轮 [12]：单源闸门槽位按单个客户端地址，不按 IPv6 /64 合并
    _reset_auth_env(monkeypatch)
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    sources = []

    async def fake_enter(key, source=""):
        sources.append((key, source))
        return None

    monkeypatch.setattr(api_server, "_auth_compare_enter", fake_enter)
    clients = []
    try:
        for addr in ("2001:db8:2::5", "2001:db8:2::6"):
            c = TestClient(
                api_server.app,
                base_url=f"http://[{addr}]",
                client=(addr, 50000),
            )
            clients.append(c)
            c.get("/api/sessions", headers={"X-Medix-Token": "bad"})
    finally:
        api_server._known_token_proofs.clear()
        for c in clients:
            c.close()
    assert len(sources) == 2, sources
    assert sources[0][0] == sources[1][0]
    assert sources[0][1] == "2001:db8:2::5", sources
    assert sources[1][1] == "2001:db8:2::6", sources


def test_compare_gate_cooldown_serializes_backoff(monkeypatch):
    # 第181轮 [13] 及复核 [4]：退避冷却按来源记账——同一攻击来源
    # 下次比较在闸门内等待冷却（锁外等待不阻塞其它来源），同 /64
    # 其它来源此刻可立即进入比较，不被排在攻击者冷却之后
    key = "ip:round181-cooldown-probe"
    # 第181轮复核 [CI]：关掉常规比较间隔，避免其它来源的 0.2 秒间隔
    # 消耗掉部分冷却时间使断言依赖机器快慢
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)
    recorded = []
    map_keys = []
    real_sleep = asyncio.sleep

    # 第181轮复核 [CI]：只替换 _auth_sleep，冷却时间取 0.3 秒并真实等待，
    # 避免替换全局 asyncio.sleep 后假睡眠不推进时钟在冷却循环里空转
    async def fake_sleep(seconds):
        recorded.append(seconds)
        await real_sleep(seconds)

    async def scenario():
        handle = await api_server._auth_compare_enter(
            key, source="2001:db8::1"
        )
        handle["cooldown"] = 0.3
        api_server._auth_compare_exit(handle)
        map_key = (id(asyncio.get_running_loop()), key)
        map_keys.append(map_key)
        gate = api_server._auth_compare_gates[map_key]
        assert gate.get("cooldowns", {}).get("2001:db8::1", 0) > 0
        monkeypatch.setattr(api_server, "_auth_sleep", fake_sleep)
        try:
            # 同 /64 另一来源不被冷却阻塞
            before = len(recorded)
            other = await api_server._auth_compare_enter(
                key, source="2001:db8::2"
            )
            api_server._auth_compare_exit(other)
            other_sleeps = recorded[before:]
            assert other_sleeps == [], other_sleeps
            # 同一攻击来源再次进入需要等待约 0.3 秒冷却
            before = len(recorded)
            reentered = await api_server._auth_compare_enter(
                key, source="2001:db8::1"
            )
            api_server._auth_compare_exit(reentered)
            attacker_sleeps = recorded[before:]
        finally:
            monkeypatch.setattr(api_server, "_auth_sleep", real_sleep)
        assert any(sec > 0.25 for sec in attacker_sleeps), attacker_sleeps

    try:
        asyncio.run(scenario())
    finally:
        for map_key in map_keys:
            api_server._auth_compare_gates.pop(map_key, None)
    assert recorded


def test_gate_cooldown_does_not_hold_lock_while_waiting():
    # 第181轮复核 [4]：攻击来源在锁外等待冷却时，同 /64 另一来源
    # 仍能尽快通过闸门完成比较
    key = "ip:round181-cooldown-lockfree"

    async def scenario():
        handle = await api_server._auth_compare_enter(
            key, source="2001:db8::9"
        )
        handle["cooldown"] = 0.4
        api_server._auth_compare_exit(handle)

        async def attacker():
            h = await api_server._auth_compare_enter(
                key, source="2001:db8::9"
            )
            api_server._auth_compare_exit(h)

        task = asyncio.create_task(attacker())
        await asyncio.sleep(0.05)
        started = asyncio.get_running_loop().time()
        neighbor = await asyncio.wait_for(
            api_server._auth_compare_enter(key, source="2001:db8::10"),
            timeout=0.25,
        )
        elapsed = asyncio.get_running_loop().time() - started
        api_server._auth_compare_exit(neighbor)
        assert elapsed < 0.25
        assert not task.done()
        await task

    loop_key_holder = {}
    try:
        async def runner():
            loop_key_holder["key"] = (
                id(asyncio.get_running_loop()), key
            )
            await scenario()

        asyncio.run(runner())
    finally:
        api_server._auth_compare_gates.pop(
            loop_key_holder.get("key"), None
        )


# ---------------------------------------------------------------- [15]
def test_profile_switch_rollback_restores_context_cleared_marker():
    # 第181轮 [15]：切换档案失败回滚恢复「补充信息已清空」标记
    source = _app_js()
    start = source.index("async function applySelectedProfile(")
    end = source.index("\n}\n", start)
    body = source[start:end + 3]
    assert body.count("previousContextCleared") >= 4
    assert body.count("markContextCleared();") == 2
    assert body.count("const previousFormContext = readPatientContext();") == 2


# ---------------------------------------------------------------- [19]
def test_startup_pending_reset_keeps_other_tab_shared_pointer():
    # 第181轮 [19]：URL 指回待重置放弃的会话时只写本标签页指针，
    # 不先覆盖共享 medix.session 再误删其它标签页的新指针
    source = _app_js()
    assert (
        "const startupPendingResetFor = safeSessionGet(PENDING_RESET_KEY);"
        in source
    )
    assert (
        "const startupSharedSessionBefore = "
        "safeStorageGet('medix.session');" in source
    )
    block = source[
        source.index("const startupPendingResetFor"):source.index(
            "const startupPendingResetFor"
        ) + 1200
    ]
    cond = block.index("startupPendingResetFor === initialSessionFromUrl")
    tab_write = block.index(
        "safeSessionSet('medix.session.tab', initialSessionFromUrl);"
    )
    persist = block.index("persistSessionId(initialSessionFromUrl);")
    assert cond < tab_write < persist
