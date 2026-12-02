# -*- coding: utf-8 -*-
"""第一百四十五轮审查修复的回归测试。"""
import copy
from datetime import datetime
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
WARFARIN = {"age": "35", "medications": "华法林 3mg 每日一次"}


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
    "meds",
    [
        "华法林、阿司匹林，阿司匹林已停两年",
        "华法林、阿司匹林，阿司匹林停两年了",
        "华法林、阿司匹林，阿司匹林停一年多了",
    ],
)
def test_multi_drug_bare_stop_keeps_warfarin(meds):
    # 多药列表＋裸「停＋时长」不能丢弃仍在用的华法林
    # （第一百四十五轮 [1]）
    result = _red("今天头撞到门框", {"medications": meds})
    assert "抗凝治疗期间头部外伤" in result["matches"], result


def test_multi_drug_bare_stop_complaint_path():
    text = patient_complaint_text(
        "华法林、阿司匹林，阿司匹林停一年多了，今天头撞到门框"
    )
    result = detect_red_flags(text, {})
    assert "抗凝治疗期间头部外伤" in result["matches"]


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛气短是什么病",
        "胸痛上不来气是什么病",
        "胸痛憋气是什么病",
        "胸痛左胳膊疼是什么病",
        "胸痛牙疼是什么病",
    ],
)
def test_definition_multi_symptom_keeps_acs_companions(text):
    # 定义问句保留真实双症状主诉（第一百四十五轮 [2]）
    assert "胸痛" in _matches(text), text


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "我没有贫血能吃布洛芬吗",
        "我没有高血压吃布洛芬可以吗",
        "我没有失眠能吃布洛芬吗",
        "没有血糖高吃布洛芬可以吗",
    ],
)
def test_unrelated_noun_negation_keeps_warning(text):
    # 否定的是无关症状而非用药：相互作用告警不能静默
    # （第一百四十五轮 [4]）
    assert "华法林与非甾体抗炎药" in _alerts(text, WARFARIN), text


def test_real_drug_negation_stays_silent():
    for text in (
        "我没吃过布洛芬",
        "我没有吃过布洛芬",
        "我不吃布洛芬",
        "无法服用布洛芬",
        "不再吃布洛芬了",
        "没在吃布洛芬",
    ):
        assert _alerts(text, WARFARIN) == [], text
    # 否认曾经用过华法林、档案又没有该用药记录时不应给出警戒；
    # 「今天没服用」是漏服一剂，仍按在用药处理（round58 契约）
    for text in (
        "我没用过华法林，现在能吃布洛芬吗",
        "未使用过华法林，能吃布洛芬吗",
    ):
        result = check_medication_safety(text, {})
        assert result["level"] != "warning", (text, result)


# ---------------------------------------------------------------- [5]
def test_feature_question_keeps_fever_reading():
    # 特征型问句保留发热读数：婴儿/免疫抑制发热急症不能漏报
    # （第一百四十五轮 [5]）
    result = _red("发烧39度有什么危害", {"age": "2个月"})
    assert "3 个月以下婴儿发热" in result["matches"]
    result = _red("化疗中，发烧39度有什么危害")
    assert "免疫功能低下伴发热" in result["matches"]


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，没有看见血块",
        "孕8周，没看见血块",
        "孕8周，下面没有看见血",
        "孕8周，内裤上没有看到血",
        "孕8周，擦拭时没有看到血",
    ],
)
def test_pregnancy_bleeding_observation_negation(text):
    # 「看见/瞅见/瞧见」与部位内否定同口径（第一百四十五轮 [6]）
    assert _red(text)["level"] == "none", text


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，看见血块",
        "孕8周，下面看见血",
        "孕8周，内裤上有血",
        "孕8周，出血了",
    ],
)
def test_pregnancy_bleeding_positive_controls(text):
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [7]
def _rem_record(rid, profile, title, due="2026-12-02", note="",
                advance=0, repeat_days=0, repeat_until="", done=0):
    return {
        "id": rid, "profile": profile, "title": title, "due_at": due,
        "session_id": "", "note": note, "advance_days": advance,
        "repeat_days": repeat_days, "repeat_until": repeat_until,
        "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
        "appointment_id": 0, "done": done, "created_at": T,
        "updated_at": T,
    }


def test_twin_sibling_tail_signature_restores_deleted(tmp_path):
    # 候选带着异签名兄弟的完整尾签名时不能按撞号认领
    # （第一百四十五轮 [7]）
    st = _store(tmp_path, "s7")
    try:
        st._now = lambda: T
        st.save_profile("爸爸", {})
        st.add_reminder("占位", "2026-11-01", note="filler",
                        profile="爸爸", advance_days=0)
        backup = {"reminders": [
            _rem_record(1, "爸爸", "复诊", note="b1", advance=0),
            _rem_record(2, "爸爸", "吃药", note="b2", advance=1),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st.list_reminders(True, None)
        filler = next(r["id"] for r in rows if r["note"] == "filler")
        b2_id = next(r["id"] for r in rows if r["note"] == "b2")
        b1_id = next(r["id"] for r in rows if r["note"] == "b1")
        st.delete_reminder(filler, False)
        st.delete_reminder(b2_id, False)
        st._now = lambda: T2
        st.update_reminder(b1_id, note="zzz")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st.list_reminders(True, None)
        )
        assert notes == ["b2", "zzz"], notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


def test_twin_sibling_signature_appointment_variant(tmp_path):
    # 同标题 upcoming/completed 孪生：删 completed 后重导必须补回
    # （第一百四十五轮 [7]）。同标题且备注被改写时归属无法判别：
    # 双方都不认领、各自补插自己的备份行（宁重复勿丢，
    # 第一百四十六轮 [2]）
    st = _store(tmp_path, "s7a")
    try:
        st._now = lambda: T
        st.save_profile("爸爸", {})
        st.add_appointment("爸爸", "占位", scheduled_at="2026-11-01T09:00")
        backup = {"appointments": [
            {"id": 1, "profile": "爸爸", "title": "复诊", "note": "u",
             "scheduled_at": "2026-12-02T09:00", "status": "upcoming",
             "created_at": T, "updated_at": T},
            {"id": 2, "profile": "爸爸", "title": "复诊", "note": "c",
             "scheduled_at": "2026-12-02T09:00", "status": "completed",
             "created_at": T, "updated_at": T},
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note FROM appointments ORDER BY id").fetchall()
        filler = next(r["id"] for r in rows if r["note"] == "")
        c_id = next(r["id"] for r in rows if r["note"] == "c")
        u_id = next(r["id"] for r in rows if r["note"] == "u")
        st.delete_appointment(filler)
        st.delete_appointment(c_id)
        st._now = lambda: T2
        st.update_appointment_partial(u_id, note="zzz")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["appointments"] == 2
        final = sorted(
            (str(r["note"]), str(r["status"])) for r in st._conn.execute(
                "SELECT note, status FROM appointments"
            ).fetchall()
        )
        assert final == [
            ("c", "completed"), ("u", "upcoming"), ("zzz", "upcoming"),
        ], final
        assert st.import_data(copy.deepcopy(backup))["appointments"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def _csv_reminder(rid, done, note="n1", title="测血糖"):
    return {
        "id": rid, "title": title, "due_at": "2026-12-02T09:00",
        "session_id": "", "profile": "妈妈", "note": note,
        "advance_days": 0, "repeat_days": 0, "repeat_until": "",
        "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
        "appointment_id": 0, "done": done,
    }


def test_csv_completed_then_pending_both_imported(tmp_path):
    # 已完成行先处理不能把同身份待办行当重复吞掉
    # （第一百四十五轮 [8]）
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        rows = [_csv_reminder(5, True), _csv_reminder(6, False)]
        assert st.import_data({"reminders": copy.deepcopy(rows)})[
            "reminders"] == 2
        stored = sorted(
            (int(r["done"]), str(r["title"]))
            for r in st._conn.execute(
                "SELECT title, done FROM reminders").fetchall()
        )
        assert stored == [(0, "测血糖"), (1, "测血糖")]
        assert st.import_data({"reminders": copy.deepcopy(rows)})[
            "reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def _auto_followup(st, profile="妈妈", day="2026-11-11",
                   visit_date="2026-10-01"):
    visit = st.add_visit_record(
        profile, visit_date=visit_date, diagnosis="高血压",
        next_followup_date=day,
    )
    vid = int(visit["id"])
    appt = st.add_appointment(
        profile, "复诊：高血压", scheduled_at=day + "T09:00",
        status="upcoming", note=f"由就诊记录 #{vid} 自动创建",
        owner_visit_id=vid,
    )
    rem = st.add_reminder(
        "复诊：高血压", day, note=f"复诊 {day} 内科 张医生",
        profile=profile, appointment_id=int(appt["id"]),
    )
    st.set_visit_followup_links(vid, int(appt["id"]), int(rem["id"]))
    return vid, appt, rem


def test_expired_followup_restore_rolls_back(tmp_path):
    # 过期自动复诊恢复失败时预约不能落库（改期标记不得提前提交）
    # （第一百四十五轮 [9]）
    st = _store(tmp_path, "s9")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        vid, appt, _ = _auto_followup(
            st, day="2026-05-20", visit_date="2026-05-01")
        aid = int(appt["id"])
        st.update_appointment_partial(aid, status="cancelled")
        st._now = lambda: T
        with pytest.raises(ValueError):
            st.update_appointment(
                aid, "妈妈", "复诊：高血压",
                scheduled_at="2026-05-20T09:00", status="upcoming",
                note=f"由就诊记录 #{vid} 自动创建",
            )
        row = st.get_appointment(aid)
        assert row["status"] == "cancelled"
        assert row["scheduled_at"] == "2026-05-20T09:00"
        assert not st.get_app_state(
            f"appointment_rescheduled_{aid}"
        )
        link = st._conn.execute(
            "SELECT followup_appointment_id FROM visit_records"
            " WHERE id = ?", (vid,),
        ).fetchone()[0]
        assert int(link or 0) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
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


def test_rescheduled_then_deleted_appointment_skips_csv(tmp_path):
    # 改期后删除的自动预约：改期前的旧提醒 CSV 不能复活
    # （第一百四十五轮 [15]）
    st = _store(tmp_path, "s15")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _, appt, rem = _auto_followup(st, day="2026-11-11")
        aid = int(appt["id"])
        csv = _csv_record(rem, aid)
        st.update_appointment_partial(aid, scheduled_at="2026-12-01T09:00")
        assert st.get_app_state(f"appointment_rescheduled_{aid}")
        st.delete_appointment(aid)
        assert st.import_data(
            {"reminders": [copy.deepcopy(csv)]})["reminders"] == 0
        assert st._conn.execute(
            "SELECT COUNT(*) FROM reminders").fetchone()[0] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [16]
def test_visit_cascade_delete_writes_appointment_tombstone(tmp_path):
    # 删除就诊级联删除自动预约时也要写删除墓碑
    # （第一百四十五轮 [16]）
    st = _store(tmp_path, "s16")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        vid, appt, rem = _auto_followup(st, day="2026-11-11")
        aid = int(appt["id"])
        csv = _csv_record(rem, aid)
        st.delete_visit_record(vid)
        assert st.get_app_state(f"appointment_deleted_{aid}")
        assert st.import_data(
            {"reminders": [copy.deepcopy(csv)]})["reminders"] == 0
        assert st._conn.execute(
            "SELECT COUNT(*) FROM reminders").fetchone()[0] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "brand,generic,title",
    [
        ("拜复乐", "莫西沙星", "华法林与氟喹诺酮类"),
        ("可乐必妥", "左氧氟沙星", "华法林与氟喹诺酮类"),
        ("泰利必妥", "氧氟沙星", "华法林与氟喹诺酮类"),
        ("威凡", "伏立康唑", "华法林与部分抗感染药"),
        ("灭滴灵", "甲硝唑", "华法林与部分抗感染药"),
    ],
)
def test_antiinfective_brands_normalized(brand, generic, title):
    # 常见抗感染药商品名必须与通用名同样触发华法林警戒
    # （第一百四十五轮 [12]）
    brand_ctx = {"medications": f"华法林 3mg 每日一次；{brand} 每日一次"}
    generic_ctx = {"medications": f"华法林 3mg 每日一次；{generic} 每日一次"}
    assert title in _alerts("能一起吃吗", brand_ctx), brand
    assert _alerts("能一起吃吗", brand_ctx) == _alerts(
        "能一起吃吗", generic_ctx)


# ---------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "kin", ["表弟", "表妹", "堂姐", "堂妹", "表嫂", "堂嫂"]
)
def test_family_title_twin_markers(kin):
    # 表堂称谓整族都不能算作患者本人（第一百四十五轮 [13]）
    assert _red(f"我{kin}吃华法林，今天头撞到门框")["level"] == "none"
    assert _alerts(f"我{kin}吃华法林，我刚吃了布洛芬", {"age": "35岁"}) == []


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "text",
    [
        "碰到一位老同学，抽搐是什么病",
        "碰到一个朋友，抽搐是什么病",
        "碰到这种情况，抽搐是什么病",
        "没有摔倒，抽搐是什么病",
    ],
)
def test_event_mention_negation_and_object(text):
    # 否定与口语宾语不能把定义问句重新误报成急症
    # （第一百四十五轮 [14]）
    assert _red(text)["level"] == "none", text


def test_event_mention_positive_control():
    assert _red("摔倒后抽搐是什么病")["level"] == "emergency"


# ---------------------------------------------------------------- [17]
@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    store = SessionStore(str(tmp_path / "api.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


def test_family_overview_keeps_completed_care_only_member(
    client_and_store,
):
    # 未指定档案仅有停用复查的当日完成记录：家庭总览不能丢卡
    # （第一百四十五轮 [17]）
    client, _store = client_and_store
    today = datetime.now().strftime("%Y-%m-%d")
    created = client.post("/api/care-items", json={
        "profile": "",
        "title": "糖化血红蛋白复查",
        "interval_days": 90,
        "last_done_at": today,
        "active": False,
    })
    assert created.status_code in (200, 201), created.text
    overview = client.get("/api/family/overview", params={"days": 7})
    assert overview.status_code == 200
    profiles = overview.json()["profiles"]
    assert any(
        str(item.get("name") or "") == "" for item in profiles
    ), profiles


# ---------------------------------------------------------------- [10][11][18]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_open_session_inflight_blocks_send():
    source = _app_js()
    assert "let sessionOpenInFlight = false;" in source
    start = source.index("async function openSession(id)")
    end = source.index("async function toggleFavorite", start)
    block = source[start:end]
    assert "sessionOpenInFlight = true;" in block
    # 第一百五十五轮 [15] 在原清位分支里同步清理打开目标
    assert "if (seq === openSessionSeq) {" in block
    assert "sessionOpenInFlight = false;" in block
    send_block = source[
        source.index("async function send("):source.index(
            "async function send(") + 6000
    ]
    assert "busy || sendInFlight || sessionOpenInFlight" in send_block


def test_web_settle_draft_defers_before_clearing():
    # 打开其它会话前把草稿按属主暂存（第一百四十五轮 [11]）
    source = _app_js()
    start = source.index("function settleDraftForSession(")
    end = source.index("function restoreComposer(", start)
    block = source[start:end]
    assert "'medix.deferredDraft.' + owner" in block
    assert "text: els.input.value" in block
    tail = block[block.index("if (owner === target) return;"):]
    assert tail.index("'medix.deferredDraft.' + owner") < tail.index(
        "els.input.value = '';"
    )


def test_web_deep_link_empty_session_sendable():
    # 深链空会话成功消费后首问留在原会话（第一百四十五轮 [18]）
    source = _app_js()
    start = source.index("async function restoreCurrentSession")
    block = source[start:start + 12000]
    assert "deepLinkReady = true;" in block
    assert "return deepLinkReady;" in block
    assert block.index("deepLinkReady = true;") < block.index(
        "return deepLinkReady;")
