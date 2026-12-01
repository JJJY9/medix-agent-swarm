# -*- coding: utf-8 -*-
"""第一百四十六轮审查修复的回归测试。"""
import copy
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
T2 = "2026-06-02T10:00:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text,label",
    [
        ("摔了一跤，抽搐是什么病", "抽搐"),
        ("摔了一跟头，抽搐是什么病", "抽搐"),
        ("从床上摔下来，抽搐是什么病", "抽搐"),
        ("跌了一跤，抽搐是什么病", "抽搐"),
        ("摔下来，抽搐是什么病", "抽搐"),
        ("摔了一跤，人抽搐是什么病", "抽搐"),
        ("摔了一跤之后抽搐是什么病", "抽搐"),
        ("摔了一跤，昏迷是什么病", "意识丧失"),
    ],
)
def test_fall_variants_establish_event(text, label):
    # 口语跌倒形态同样建立外伤事件语境（第一百四十六轮 [1]）
    assert label in _matches(text), (text, _matches(text))


def test_fall_variants_negative_controls():
    for text in ("没有摔了一跤，抽搐是什么病",
                 "差点摔了一跤，抽搐是什么病"):
        assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [2]
def _rem_record(rid, profile, title, due="2026-12-02", note="",
                advance=0, done=0):
    return {
        "id": rid, "profile": profile, "title": title, "due_at": due,
        "session_id": "", "note": note, "advance_days": advance,
        "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
        "medication_id": 0, "vaccination_id": 0, "appointment_id": 0,
        "done": done, "created_at": T, "updated_at": T,
    }


def _rem_rows(st):
    return sorted(
        (str(r["note"]), int(r["done"]), int(r["advance_days"]))
        for r in st._conn.execute(
            "SELECT note, done, advance_days FROM reminders"
        ).fetchall()
    )


def test_twin_edit_note_kept_restores_deleted_twin(tmp_path):
    # 存活行状态被编辑成兄弟行的值、备注不变：备注精确相等仍是
    # 本行证据，被删孪生按原文补回（第一百四十六轮 [2]）
    st = _store(tmp_path, "s2a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _rem_record(1, "妈妈", "复诊", note="n1", advance=0, done=0),
            _rem_record(2, "妈妈", "复诊", note="n2", advance=1, done=1),
        ]}
        st.import_data(copy.deepcopy(backup))
        st._now = lambda: T2
        st.update_reminder(1, advance_days=1)
        st.complete_reminder(1)
        st.delete_reminder(2, False)
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        assert _rem_rows(st) == [
            ("n1", 1, 1), ("n2", 1, 1),
        ], _rem_rows(st)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


def test_twin_note_rewritten_keeps_both_content(tmp_path):
    # 备注也被改写：归属无法判别，双方都不认领、各自补插自己的
    # 备份行（宁重复勿丢，第一百四十六轮 [2]）
    st = _store(tmp_path, "s2b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _rem_record(1, "妈妈", "复诊", note="n1", advance=0, done=0),
            _rem_record(2, "妈妈", "复诊", note="n2", advance=1, done=1),
        ]}
        st.import_data(copy.deepcopy(backup))
        st._now = lambda: T2
        st.update_reminder(1, advance_days=1)
        st.complete_reminder(1)
        st.update_reminder(1, note="zzz")
        st.delete_reminder(2, False)
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = _rem_rows(st)
        assert ("n1", 0, 0) in rows, rows
        assert ("n2", 1, 1) in rows, rows
        assert ("zzz", 1, 1) in rows, rows
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [3]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def _function_block(source, name, next_name):
    start = source.index(name)
    return source[start:source.index(next_name, start + len(name))]


def test_web_inflight_flag_cleared_by_takeover():
    # 接管流程递增 openSessionSeq 时必须同步清位，避免提交被
    # 永久拒绝（第一百四十六轮 [3]）
    source = _app_js()
    assert source.count("sessionOpenInFlight = false;") >= 5
    for name, next_name in (
        ("async function startNewSession", "async function "),
        ("function clearCurrentSession", "function clearDeletedSession"),
        ("function clearDeletedSession", "function "),
    ):
        block = _function_block(source, name, next_name)
        assert "sessionOpenInFlight = false;" in block, name
    send_block = source[
        source.index("async function send("):source.index(
            "async function send(") + 40000
    ]
    guard = send_block.index("if (pendingSessionReset)")
    assert "sessionOpenInFlight = false;" in send_block[guard:guard + 300]


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    ["有点烧", "体温偏高", "体温有点偏高", "体温有点高", "有些烧"],
)
def test_colloquial_fever_infant_emergency(text):
    # 口语发热同样触发婴儿发热急症（第一百四十六轮 [4]）
    result = _red(f"宝宝2个月，{text}", {"age": "2个月"})
    assert "3 个月以下婴儿发热" in result["matches"], text


@pytest.mark.parametrize(
    "text", ["体温有点高", "体温偏高", "有点烧"],
)
def test_colloquial_fever_immunosuppressed(text):
    result = _red(f"化疗期间，{text}", {"history": "化疗"})
    assert "免疫功能低下伴发热" in result["matches"], text


def test_colloquial_fever_guards():
    assert _red("有点烧心")["level"] == "none"
    assert _red("没有发现体温偏高")["level"] == "none"


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "怀孕8周，没有发现阴道出血",
        "怀孕8周，没发现出血",
        "怀孕8周，未发现出血",
        "今天没发现出血",
    ],
)
def test_negation_fillers_observation(text):
    # 「发现/察觉」式否认与「看到」同口径（第一百四十六轮 [5]）
    context = {} if "怀孕" in text else {"history": "孕8周"}
    assert _red(text, context)["level"] == "none", text


def test_negation_fillers_chest_pain():
    assert _red("没有发现胸痛")["level"] == "none"


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，后脑勺被枕头硌得有点疼",
        "我吃华法林，最近脑袋被工作搞得晕乎乎的",
        "我吃着华法林，额头被太阳晒得疼",
        "吃华法林，头顶被空调吹得发凉",
        "华法林，前额被眼镜压出印子",
    ],
)
def test_bare_part_bei_not_head_trauma(text):
    # 裸「部位+被」不是头部外伤（第一百四十六轮 [6]）
    assert _red(text, {"medications": "华法林"})["level"] == "none", text


def test_real_head_trauma_positive_control():
    result = _red("华法林，后脑勺被磕了一下", {"medications": "华法林"})
    assert "抗凝治疗期间头部外伤" in result["matches"]


# ---------------------------------------------------------------- [7]
def _csv_record(rem, appointment_id):
    return {
        "id": int(rem["id"]),
        "title": rem["title"],
        "due_at": rem["due_at"],
        "session_id": rem.get("session_id") or "",
        "profile": rem["profile"],
        "note": rem.get("note") or "",
        "advance_days": int(rem.get("advance_days") or 0),
        "repeat_days": int(rem.get("repeat_days") or 0),
        "repeat_until": rem.get("repeat_until") or "",
        "repeats_from": 0,
        "medication_id": 0,
        "vaccination_id": 0,
        "appointment_id": int(appointment_id),
        "done": bool(rem.get("done")),
    }


def _auto_followup(st, day="2026-12-20", rem_title=None):
    visit = st.add_visit_record(
        "妈妈", visit_date="2026-06-01", diagnosis="高血压",
        next_followup_date=day,
    )
    vid = int(visit["id"])
    appt = st.add_appointment(
        "妈妈", "复诊：高血压", scheduled_at=day + "T09:00",
        status="upcoming", note=f"由就诊记录 #{vid} 自动创建",
        owner_visit_id=vid,
    )
    rem = st.add_reminder(
        rem_title or "复诊：高血压", day,
        note=f"复诊 {day} 内科 张医生", profile="妈妈",
        appointment_id=int(appt["id"]),
    )
    st.set_visit_followup_links(vid, int(appt["id"]), int(rem["id"]))
    return vid, appt, rem


def test_double_prefix_tombstone_deleted_branch(tmp_path):
    # 「就诊：复诊：X」双层前缀必须剥净，删除预约后旧 CSV 不复活
    # （第一百四十六轮 [7]）
    st = _store(tmp_path, "s7a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _, appt, rem = _auto_followup(st, rem_title="就诊：复诊：高血压")
        aid = int(appt["id"])
        csv = _csv_record(rem, aid)
        st.update_appointment_partial(aid, scheduled_at="2027-01-20T09:00")
        st.delete_appointment(aid)
        assert st.import_data(
            {"reminders": [copy.deepcopy(csv)]})["reminders"] == 0
    finally:
        st.close()


def test_double_prefix_reminder_deleted_branch(tmp_path):
    st = _store(tmp_path, "s7b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _, appt, rem = _auto_followup(st, rem_title="就诊：复诊：高血压")
        aid = int(appt["id"])
        csv = _csv_record(rem, aid)
        st.delete_reminder(int(rem["id"]))
        assert st.import_data(
            {"reminders": [copy.deepcopy(csv)]})["reminders"] == 0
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


def test_schedule_followup_reuse_keeps_owner_marker(client_and_store):
    # 安排复诊复用遗留自动预约时不能清掉 owner/备注标记
    # （第一百四十六轮 [8]）
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {})
    d_old = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    d_new = (datetime.now() + timedelta(days=60)).strftime("%Y-%m-%d")
    store.import_data({
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": d_old + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "", "doctor": "",
            "facility": "", "diagnosis": "高血压", "advice": "",
            "prescription": "", "next_followup_date": d_new,
            "followup_appointment_id": 0, "followup_reminder_id": 0,
            "note": "", "created_at": T, "updated_at": T,
        }],
    })
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    row = store._conn.execute(
        "SELECT note, scheduled_at FROM appointments WHERE id = 1"
    ).fetchone()
    assert "由就诊记录 #1 自动创建" in str(row["note"] or ""), row["note"]
    assert str(row["scheduled_at"] or "")[:10] == d_new
    links = store._conn.execute(
        "SELECT followup_appointment_id, followup_reminder_id"
        " FROM visit_records WHERE id = 1"
    ).fetchone()
    assert int(links["followup_appointment_id"] or 0) == 1
    assert int(links["followup_reminder_id"] or 0) > 0


# ---------------------------------------------------------------- [9]
def test_web_send_inflight_rejection_keeps_draft_profile():
    # 在途拒绝分支必须保住草稿档案归属（第一百四十六轮 [9]）
    source = _app_js()
    send_block = source[
        source.index("async function send("):source.index(
            "async function send(") + 9000
    ]
    start = send_block.index("busy || sendInFlight || sessionOpenInFlight")
    branch = send_block[start:start + 700]
    assert "preserveDraftProfile(submittedProfileSnapshot, question);" in (
        branch
    )


# ---------------------------------------------------------------- [10]
def test_web_consume_deferred_draft_sets_owner():
    # 暂存槽注入后必须写回草稿键与属主，避免下次切换被清空
    # （第一百四十六轮 [10]）
    source = _app_js()
    block = _function_block(
        source,
        "function consumeDeferredDraftForSession",
        "function setVoiceListening",
    )
    assert "safeSessionSet(DRAFT_KEY, payload.text);" in block
    assert "safeSessionSet(DRAFT_OWNER_KEY, targetId);" in block


# ---------------------------------------------------------------- [11]
def test_ankangxin_allergy_cross_reactivity():
    # 安康信过敏史同样触发 NSAID 交叉过敏警示
    # （第一百四十六轮 [11]）
    result = _alerts("能吃布洛芬吗", {"allergies": "安康信"})
    assert "非甾体抗炎药过敏史与布洛芬" in result, result


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "meds",
    [
        "华法林吃了三年，半年前就停了",
        "华法林吃了三年，两年前停了",
        "华法林吃了三年，去年就停了",
        "华法林吃了三年，上个月就停了",
    ],
)
def test_long_stop_time_object(meds):
    # 「半年前/两年前/去年就」是时间宾语不是他药名
    # （第一百四十六轮 [12]）
    result = _red("今天头撞到门框", {"medications": meds})
    assert result["level"] == "none", result


# ---------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "text",
    [
        "没有被人撞到，抽搐是什么病",
        "没有从楼梯上摔倒，抽搐是什么病",
        "碰到老邻居，胸痛是什么病",
        "碰到老乡，胸痛是什么病",
    ],
)
def test_event_negation_and_daily_object(text):
    # 非紧邻否定与日常宾语不再建立外伤事件语境
    # （第一百四十六轮 [13]）
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [14]
def test_foreign_same_id_reminder_not_skipped(tmp_path):
    # 跨安装同号预约的合法提醒不能被改期标记误杀
    # （第一百四十六轮 [14]）
    st = _store(tmp_path, "s14")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _, appt, rem = _auto_followup(st, day="2026-11-11")
        aid = int(appt["id"])
        st.update_appointment_partial(
            aid, scheduled_at="2026-12-01T09:00")
        st.delete_appointment(aid)
        foreign = _csv_record(rem, aid)
        foreign["id"] = 777
        foreign["due_at"] = "2026-11-20"
        foreign["note"] = "复诊 2026-11-20 内科 张医生"
        assert st.import_data(
            {"reminders": [copy.deepcopy(foreign)]})["reminders"] == 1
    finally:
        st.close()


def test_same_install_rescheduled_delete_still_skips(tmp_path):
    # 同安装改期后删除：改期前导出的旧 CSV 仍按过期跳过
    # （第一百四十五轮 [15]、第一百四十六轮 [14]）
    st = _store(tmp_path, "s14b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _, appt, rem = _auto_followup(st, day="2026-11-11")
        aid = int(appt["id"])
        csv = _csv_record(rem, aid)
        st.update_appointment_partial(
            aid, scheduled_at="2026-12-01T09:00")
        state = st.get_app_state(f"appointment_rescheduled_{aid}")
        assert state and state != "1"
        st.delete_appointment(aid)
        assert st.import_data(
            {"reminders": [copy.deepcopy(csv)]})["reminders"] == 0
    finally:
        st.close()


def test_cancelled_foreign_same_id_reminder_not_skipped(tmp_path):
    # 已取消预约的跨安装同号提醒：计划日不在本机改期历史时保留
    # （第一百四十六轮 [14]）
    st = _store(tmp_path, "s14c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _, appt, rem = _auto_followup(st, day="2026-12-30")
        aid = int(appt["id"])
        st.update_appointment_partial(
            aid, scheduled_at="2027-01-10T09:00")
        st.update_appointment_partial(aid, status="cancelled")
        foreign = _csv_record(rem, aid)
        foreign["id"] = 888
        foreign["due_at"] = "2026-12-10"
        foreign["note"] = "复诊 2026-12-11 内科 张医生"
        assert st.import_data(
            {"reminders": [copy.deepcopy(foreign)]})["reminders"] == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def test_future_care_completion_no_ghost_card(client_and_store):
    # 未来完成日期不能凭空生成成员卡（第一百四十六轮 [15]）
    client, _store_ = client_and_store
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    created = client.post("/api/care-items", json={
        "profile": "", "title": "糖化血红蛋白复查",
        "interval_days": 90, "last_done_at": tomorrow, "active": False,
    })
    assert created.status_code in (200, 201), created.text
    overview = client.get("/api/family/overview", params={"days": 7})
    assert overview.status_code == 200
    assert overview.json()["profiles"] == []
