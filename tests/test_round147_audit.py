# -*- coding: utf-8 -*-
"""第一百四十七轮审查修复的回归测试。"""
import copy
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-02T10:00:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _d(days):
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，有人打了我头一下",
        "华法林，他打了我脑袋一拳",
        "华法林，敲了我脑袋一下",
        "华法林，砸了我头一下",
        "华法林，被人拍了脑袋一下",
    ],
)
def test_head_trauma_pronoun_word_order(text):
    # 「打了我头一下」类语序同样是头部外伤（第一百四十七轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


def test_head_trauma_daily_verbs_still_safe():
    assert _red(
        "我在吃华法林，后脑勺被枕头硌得有点疼",
        {"medications": "华法林"},
    )["level"] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text,label",
    [
        ("我爸突然晕倒了", "晕厥"),
        ("她晕过去了", "晕厥"),
        ("他昏过去了", "晕厥"),
        ("呼吸很困难", "呼吸困难"),
        ("呼吸越来越困难", "呼吸困难"),
        ("呼吸明显费力", "呼吸困难"),
        ("便血", "消化道出血征象"),
        ("大便发黑", "消化道出血征象"),
        ("柏油样便", "消化道出血征象"),
    ],
)
def test_colloquial_red_flags(text, label):
    # 常用口语同义/插入形态必须触发急症（第一百四十七轮 [2]）
    assert label in _matches(text), (text, _matches(text))


def test_faint_negation_not_red_flag():
    assert _red("没有晕倒")["level"] == "none"
    assert _red("没有晕过去")["level"] == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text,label",
    [
        ("还没从床上坐起来就抽搐了", "抽搐"),
        ("没从沙发上起来就晕厥了", "晕厥"),
        ("没从椅子上起来就晕厥了", "晕厥"),
    ],
)
def test_negation_not_swallow_connector(text, label):
    # 「没从…就<症状>」不是对症状的否认（第一百四十七轮 [3]）
    assert label in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "没有从楼梯上摔倒，抽搐是什么病",
        "没有从二楼阳台的栏杆上摔倒，抽搐是什么病",
        "没有被人撞到，抽搐是什么病",
    ],
)
def test_event_negation_long_source_phrase(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "后脑勺被楼上掉下来的花盆砸到",
        "额头被掉下来的广告牌砸到",
        "后脑勺被从后面跑来的小孩撞到",
        "脑袋被楼上扔下来的瓶子砸到",
    ],
)
def test_head_trauma_long_passive_agent(text):
    # 长施事的被动头部外伤不能因窗口过短漏检（第一百四十七轮 [4]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


def test_head_trauma_short_passive_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "后脑勺被门砸到", {"medications": "华法林"}
    )


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "曾经怀孕，现在阴道出血",
        "既往怀孕史：2次，今天阴道出血",
        "去年怀孕过，现在阴道出血",
    ],
)
def test_past_pregnancy_not_current(text):
    # 主诉里的既往怀孕史不是当前妊娠（第一百四十七轮 [5]）
    assert _red(text)["level"] == "none", text


def test_current_pregnancy_still_pregnancy_bleeding():
    assert "孕产期出血" in _matches("现在怀孕8周，阴道出血")


# ---------------------------------------------------------------- [6][10]
@pytest.mark.parametrize(
    "text,context",
    [
        ("我在吃泼尼松，胃里有点烧", {"medications": "泼尼松"}),
        ("孩子胃里有点烧", {"age": "2个月"}),
        ("我在化疗，嗓子有点烧", {"history": "化疗"}),
        ("宝宝2个月，手臂有点烧伤", {"age": "2个月"}),
        ("化疗期间，喉咙有点烧", {"history": "化疗"}),
    ],
)
def test_burn_context_not_fever(text, context):
    # 烧灼/烧伤语境不是发热（第一百四十七轮 [6][10]）
    assert _red(text, context)["level"] == "none", text


def test_colloquial_fever_controls_still_fire():
    assert "免疫功能低下伴发热" in _matches(
        "化疗期间，有点烧", {"history": "化疗"}
    )
    assert "3 个月以下婴儿发热" in _matches(
        "宝宝2个月，体温偏高", {"age": "2个月"}
    )


# ---------------------------------------------------------------- [7]
def test_reserved_candidate_reimport_is_idempotent(tmp_path):
    # 保留集候选不能让唯一候选路径提前返回（第一百四十七轮 [7]）
    src = _store(tmp_path, "src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        r1 = src.add_reminder(
            "复查", "2026-12-08", note="n1", profile="妈妈",
            advance_days=0,
        )
        r2 = src.add_reminder(
            "复查", "2026-12-08", note="n2", profile="妈妈",
            advance_days=1,
        )
        src.complete_reminder(int(r1["id"]))
        src.complete_reminder(int(r2["id"]))
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        st._now = lambda: T2
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id").fetchall()
        ids = {str(r["note"]): int(r["id"]) for r in rows}
        st.update_reminder(ids["n1"], note="n2", advance_days=1)
        st.update_reminder(ids["n2"], due_at="2026-12-01", title="吃药")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        before = st._conn.execute(
            "SELECT COUNT(*) FROM reminders").fetchone()[0]
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        after = st._conn.execute(
            "SELECT COUNT(*) FROM reminders").fetchone()[0]
        assert after == before, (before, after)
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    store = SessionStore(str(tmp_path / "api.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


def _auto_backup(profile="妈妈", d_old=None, d_new=None):
    d_old = d_old or _d(10)
    d_new = d_new or _d(30)
    return {
        "appointments": [{
            "id": 1, "profile": profile, "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": d_old + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 1, "profile": profile, "title": "复诊：高血压",
            "due_at": d_new, "session_id": "",
            "note": "复诊 " + d_new + " 内科 张医生",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": profile, "appointment_id": 0,
            "visit_date": T[:10], "department": "", "doctor": "",
            "facility": "", "diagnosis": "高血压", "advice": "",
            "prescription": "", "next_followup_date": d_new,
            "followup_appointment_id": 0, "followup_reminder_id": 1,
            "note": "", "created_at": T, "updated_at": T,
        }],
    }


def test_schedule_followup_old_plan_tombstone_keeps_current_reminder(
    client_and_store,
):
    # 旧计划的提醒删除墓碑不能删掉当前计划的脱钩待办
    # （第一百四十七轮 [8]）
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {})
    store.import_data(_auto_backup())
    resp = client.post("/api/appointments/1/reminder")
    assert resp.status_code == 200, resp.text
    rows = store._conn.execute(
        "SELECT id, appointment_id FROM reminders ORDER BY id").fetchall()
    pid = next(
        int(r["id"]) for r in rows if int(r["appointment_id"] or 0) == 1
    )
    assert client.delete(f"/api/reminders/{pid}").status_code == 200
    assert store.get_app_state("reminder_deleted_1")
    assert store.get_app_state("reminder_deleted_plan_1")
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    left = store._conn.execute(
        "SELECT id, appointment_id, done FROM reminders").fetchall()
    assert len(left) == 1, [tuple(r) for r in left]
    assert int(left[0]["appointment_id"] or 0) == 1
    assert int(left[0]["done"] or 0) == 0
    links = store._conn.execute(
        "SELECT followup_appointment_id, followup_reminder_id"
        " FROM visit_records WHERE id = 1"
    ).fetchone()
    assert int(links["followup_appointment_id"] or 0) == 1
    assert int(links["followup_reminder_id"] or 0) == int(left[0]["id"])


# ---------------------------------------------------------------- [9]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_rejection_persists_draft_synchronously():
    # 在途拒绝分支立即落盘草稿，防抖窗口内被 settle 清空的风险
    # （第一百四十七轮 [9]）
    source = _app_js()
    send_block = source[
        source.index("async function send("):source.index(
            "async function send(") + 6000
    ]
    start = send_block.index("busy || sendInFlight || sessionOpenInFlight")
    branch = send_block[start:start + 1600]
    assert "safeSessionSet(DRAFT_KEY, els.input.value || question);" in (
        branch
    )
    assert "DRAFT_OWNER_KEY" in branch
    assert "pendingSessionReset ? '' : (sessionId || '')" in branch


# ---------------------------------------------------------------- [11]
def test_legacy_reschedule_marker_still_skips_csv(tmp_path):
    # 旧格式 '1' 改期标记升级后仍保护旧 CSV 不复活幽灵提醒
    # （第一百四十七轮 [11]）
    st = _store(tmp_path, "s11")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-10T09:00",
            status="upcoming",
        )
        aid = int(appt["id"])
        st.add_reminder(
            "复诊：高血压", "2026-12-09",
            note="复诊 2026-12-10 内科", profile="妈妈",
            appointment_id=aid,
        )
        st.update_appointment_partial(
            aid, scheduled_at="2026-12-20T09:00")
        st.set_app_state(f"appointment_rescheduled_{aid}", "1")
        st.delete_appointment(aid)
        csv = {
            "id": 77, "title": "复诊：高血压", "due_at": "2026-12-09",
            "session_id": "", "profile": "妈妈",
            "note": "复诊 2026-12-10 内科", "advance_days": 0,
            "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid, "done": False,
        }
        assert st.import_data({"reminders": [copy.deepcopy(csv)]})[
            "reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_future_care_does_not_shadow_window_completion(client_and_store):
    # 未来完成日期不能遮蔽窗口内真实完成（第一百四十七轮 [12]）
    client, _store_ = client_and_store
    yesterday = _d(-1)
    tomorrow = _d(1)
    for title, day, interval in (
        ("糖化血红蛋白复查", yesterday, 90),
        ("眼底检查", tomorrow, 180),
    ):
        resp = client.post("/api/care-items", json={
            "profile": "", "title": title, "interval_days": interval,
            "last_done_at": day, "active": False,
        })
        assert resp.status_code in (200, 201), resp.text
    overview = client.get("/api/family/overview", params={"days": 7})
    assert overview.status_code == 200
    profiles = overview.json()["profiles"]
    assert profiles, profiles
    member = next(p for p in profiles if str(p.get("name") or "") == "")
    assert str(member.get("last_activity") or "")[:10] == yesterday
