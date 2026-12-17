# -*- coding: utf-8 -*-
"""第一百九十一轮审查修复的回归测试。"""
import asyncio
import copy
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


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
    store = SessionStore(str(tmp_path / "round191.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("我爸突然讲话不清楚", "言语不清"),
        ("我爸说话不太清楚", "言语不清"),
        ("我突然说不清楚话", "言语不清"),
        ("讲话含糊", "言语不清"),
        ("我爸讲话不利索", "言语不清"),
        ("我左边胳膊抬不起来", "单侧肢体无力"),
        ("我左边腿抬不起来", "单侧肢体无力"),
        ("我左边手没知觉", "单侧肢体无力"),
        ("我爸突然说话不清楚", "言语不清"),
        ("我左胳膊抬不起来", "单侧肢体无力"),
    ],
)
def test_stroke_colloquial_variants(text, label):
    # 第191轮 [1]：讲话/说话不太清楚/说不清楚话/左边胳膊等口语变体
    assert label in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "华法林和布洛芬能跟娃娃菜一起吃吗",
        "华法林和布洛芬和老婆饼一起吃可以吗",
        "华法林布洛芬娃娃菜一起吃行吗",
        "我在吃华法林，能吃布洛芬和老婆饼吗",
        "华法林和布洛芬能跟婆婆丁一起吃吗",
        "华法林和布洛芬能跟妈咪爱一起吃吗",
        "华法林和布洛芬一起吃可以吗",
    ],
)
def test_medication_family_false_friends_keep_interaction(text):
    # 第191轮 [2]：食品/品牌名含家属称谓字样不能把整句药物互作丢弃
    assert "华法林与非甾体抗炎药" in _alerts(text), (
        text, _alerts(text)
    )


def test_medication_real_family_clause_still_filtered():
    assert _alerts("我妈吃华法林，能吃布洛芬吗") == []


# ---------------------------------------------------------------- [3]
def test_same_second_reminder_twin_soft_title_guard(tmp_path):
    # 第191轮 [3]：同秒仅标题不同的提醒不是可互换副本，重导不能
    # 让兄弟抢走已编辑存活行并丢失被删提醒
    src = _store(tmp_path, "r191_3s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_reminder("提醒甲", "2026-06-01", note="", profile="A")
        src.add_reminder("提醒乙", "2026-06-01", note="", profile="A")
        src._now = lambda: "2026-01-02T08:00:00"
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r191_3t")
    try:
        tgt._now = lambda: "2025-12-31T08:00:00"
        tgt.add_reminder("旧", "2026-05-01", profile="Z")
        assert tgt.import_data(copy.deepcopy(payload))["reminders"] == 2
        tgt._now = lambda: "2026-01-03T08:00:00"
        assert tgt.delete_reminder(3) is True
        tgt.update_reminder(2, title="改")
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["reminders"] == 1, again
        titles = [
            str(row["title"])
            for row in tgt._conn.execute(
                "SELECT title FROM reminders WHERE profile = 'A'"
            ).fetchall()
        ]
        assert sorted(titles) == sorted(["改", "提醒乙"]), titles
        third = tgt.import_data(copy.deepcopy(payload))
        assert third["reminders"] in (0, None), third
        titles = [
            str(row["title"])
            for row in tgt._conn.execute(
                "SELECT title FROM reminders WHERE profile = 'A'"
            ).fetchall()
        ]
        assert sorted(titles) == sorted(["改", "提醒乙"]), titles
    finally:
        tgt.close()


# ---------------------------------------------------------------- [4]
def test_visit_profile_change_keeps_other_visit_marked_appointment(
    tmp_path,
):
    # 第191轮 [4]：owner=0 的标记型预约属于另一条就诊时，改档案
    # 只解除本就诊的遗留共享链接，不迁移对方的预约与提醒
    st = _store(tmp_path, "r191_4")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        today = date.today()
        d = str(today + timedelta(days=7))
        v1 = st.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=2)),
            next_followup_date=d,
        )
        v2 = st.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=2)),
            next_followup_date=d,
        )
        appt = st.add_appointment(
            "妈妈", "复诊", scheduled_at=d + "T09:00",
            status="upcoming", owner_visit_id=0,
            note=f"由就诊记录 #{v1['id']} 自动创建",
        )
        rem = st.add_reminder(
            "复诊提醒", d, note="auto", appointment_id=appt["id"],
            profile="妈妈",
        )
        st._conn.execute(
            "UPDATE visit_records SET followup_appointment_id=?,"
            " followup_reminder_id=? WHERE id=?",
            (appt["id"], rem["id"], v1["id"]),
        )
        st._conn.execute(
            "UPDATE visit_records SET followup_appointment_id=?"
            " WHERE id=?",
            (appt["id"], v2["id"]),
        )
        st._conn.commit()
        st.update_visit_record_partial(v2["id"], profile="爸爸")
        rows = {
            int(r["id"]): (
                str(r["profile"]),
                int(r["followup_appointment_id"] or 0),
                int(r["followup_reminder_id"] or 0),
            )
            for r in st._conn.execute(
                "SELECT id, profile, followup_appointment_id,"
                " followup_reminder_id FROM visit_records"
            ).fetchall()
        }
        assert rows[v1["id"]] == ("妈妈", appt["id"], rem["id"]), rows
        assert rows[v2["id"]] == ("爸爸", 0, 0), rows
        a = st._conn.execute(
            "SELECT profile, owner_visit_id, note FROM appointments"
            " WHERE id = ?",
            (appt["id"],),
        ).fetchone()
        assert str(a["profile"]) == "妈妈", tuple(a)
        assert int(a["owner_visit_id"] or 0) == 0
        assert f"由就诊记录 #{v1['id']} 自动创建" in str(a["note"])
        r = st._conn.execute(
            "SELECT profile FROM reminders WHERE id = ?", (rem["id"],)
        ).fetchone()
        assert str(r["profile"]) == "妈妈"
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def test_programmatic_send_clears_inflight_persisted_marker():
    # 第191轮 [5]：程序化发送不消费已落库标记时必须先清掉
    source = _app_js()
    marker = (
        "if (!composerSubmit && inflightPersistedText) {\n"
        "    clearInflightPersisted();\n"
        "  }"
    )
    assert marker in source
    idx = source.index(marker)
    consume = source.index(
        "if (composerSubmit && inflightPersistedText"
        " && !pendingSessionReset) {"
    )
    assert idx < consume


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "I'm worried because my father has high blood pressure and "
        "my blood pressure medication is lisinopril; can I take "
        "ibuprofen?",
        "I'm worried because my father takes warfarin and "
        "my pain medication is ibuprofen; can I take aspirin?",
        "my blood pressure medication is verapamil; can I take digoxin?",
        "my pain medication is ibuprofen; can I take warfarin?",
    ],
)
def test_english_worry_own_medication_noun_kept(text):
    # 第191轮 [6]：my blood pressure/pain medication 是患者本人在用药
    alerts = _alerts(text)
    assert alerts, (text, alerts)


def test_english_worry_family_bp_not_patient_medication():
    assert _alerts(
        "I'm worried because my father has high blood pressure; "
        "can I take ibuprofen?"
    ) == []


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，和儿子打篮球时头撞到其他球员",
        "我吃华法林，和儿子打篮球时头撞到他的头",
        "我吃华法林，和儿子打篮球时磕到其他球员的头",
        "我吃华法林，和儿子打篮球时头撞到椅子",
    ],
)
def test_anticoagulant_companion_patient_head_trauma(text):
    # 第191轮 [7]：他/她只在作受伤主语时排除，其他球员/他的头不算
    ctx = {"age": "70岁", "medications": "华法林"}
    assert "抗凝治疗期间头部外伤" in _matches(text, ctx), (
        text, _matches(text, ctx)
    )


@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，和爸爸打篮球时他头撞到墙",
        "我吃华法林，和儿子游泳时她摔到头",
    ],
)
def test_anticoagulant_companion_third_person_still_excluded(text):
    ctx = {"age": "70岁", "medications": "华法林"}
    assert _matches(text, ctx) == [], (text, _matches(text, ctx))


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，今天切菜切到手出血了",
        "怀孕8周，手指割破了流血",
        "孕8周，手臂出血",
        "孕8周，抽血后手臂出血",
        "孕8周，打针的地方出血",
        "孕8周，手指伤口出血",
    ],
)
def test_pregnancy_limb_trauma_bleeding_not_obstetric(text):
    # 第191轮 [8]：孕期四肢/外伤部位出血不是孕产期出血急症
    assert "孕产期出血" not in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，下面出血",
        "孕8周，阴道少量出血",
        "产后，会阴伤口出血",
        "孕8周，手脚发软，流血了",
        "孕8周，手麻，然后阴道出血",
    ],
)
def test_pregnancy_obstetric_bleeding_controls(text):
    assert "孕产期出血" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text",
    [
        "科普说胸痛要马上就医，是真的吗",
        "科普说脑出血很危险",
        "科普说咯血是肺癌的症状",
        "科普里说胸痛很危险",
        "科普：胸痛要马上就医",
        "请问科普说胸痛要马上就医",
        "科普一下什么是胸痛",
        "能科普一下什么是咯血吗",
    ],
)
def test_science_quote_not_complaint(text):
    # 第191轮 [9]：科普说/科普里说/科普：是引述来源，不是患者主诉
    assert _red(text)["level"] == "none", (text, _red(text))


# ---------------------------------------------------------------- [10]
def test_identical_medication_twin_moved_edited_no_duplicate(tmp_path):
    # 第191轮 [10]：同秒完全相同孪生被改挂+编辑后重导应幂等，
    # 不跨来源认领兄弟存活行，也不插入重复用药
    src = _store(tmp_path, "r191_10s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_medication(
            "A", "药", "10mg", "每日", note="n1",
            started_at="2025-06-01",
        )
        src.add_medication(
            "A", "药", "10mg", "每日", note="n1",
            started_at="2025-06-01",
        )
        src._now = lambda: "2026-01-02T08:00:00"
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r191_10t")
    try:
        tgt._now = lambda: "2026-01-03T08:00:00"
        tgt.add_medication("Z", "旧药", "5mg", "每日")
        assert tgt.import_data(copy.deepcopy(payload))["medications"] == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        assert tgt.update_medication(
            2, profile="B", name="改名"
        ) is not None
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["medications"] in (0, None), again
        rows = [
            (int(r["id"]), str(r["profile"]), str(r["name"]))
            for r in tgt._conn.execute(
                "SELECT id, profile, name FROM medications ORDER BY id"
            ).fetchall()
        ]
        assert rows == [
            (1, "Z", "旧药"),
            (2, "B", "改名"),
            (3, "A", "药"),
        ], rows
        third = tgt.import_data(copy.deepcopy(payload))
        assert third["medications"] in (0, None), third
    finally:
        tgt.close()


# ---------------------------------------------------------------- [11]
def test_completed_appointment_early_date_downgrades_visit_link(
    tmp_path,
):
    # 第191轮 [11]：已完成预约改期早于就诊日期时降级为独立预约，
    # 切断就诊链接，避免逾期提示被永久抑制
    st = _store(tmp_path, "r191_11")
    try:
        today = date.today()
        d0 = str(today - timedelta(days=5))
        dvisit = str(today - timedelta(days=3))
        d1 = str(today + timedelta(days=10))
        visit = st.add_visit_record(
            "妈妈", visit_date=dvisit, next_followup_date=d1
        )
        vid = visit["id"]
        res = api_server._schedule_followup_sync(st, vid)
        appt = res.get("appointment") or {}
        aid = appt["id"]
        st.update_appointment_partial(
            aid, status="completed", scheduled_at=d0 + "T09:00"
        )
        v = st.get_visit_record(vid)
        assert int(v.get("followup_appointment_id") or 0) == 0, v
        assert not v.get("followup_scheduled"), v
        a = st.get_appointment(aid)
        assert a["status"] == "completed"
        assert int(a.get("owner_visit_id") or 0) == 0, a
        assert "自动创建" not in str(a.get("note") or ""), a
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_visit_reattach_completed_appointment_respects_owner(tmp_path):
    # 第191轮 [12]：持久 owner 属于另一条就诊的已完成预约不能被
    # 备注残留标记挂到本就诊
    src = _store(tmp_path, "r191_12s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        today = date.today()
        d1 = str(today + timedelta(days=5))
        d2 = str(today + timedelta(days=10))
        v1 = src.add_visit_record(
            "A", visit_date=str(today - timedelta(days=2)),
            next_followup_date=d1,
        )
        v2 = src.add_visit_record(
            "A", visit_date=str(today - timedelta(days=2)),
            next_followup_date=d2,
        )
        src.add_appointment(
            "A", "复诊", scheduled_at=d2 + "T09:00",
            status="completed", owner_visit_id=v2["id"],
            note=f"由就诊记录 #{v1['id']} 自动创建",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r191_12t")
    try:
        tgt._now = lambda: "2026-01-02T08:00:00"
        tgt.import_data(copy.deepcopy(payload))
        visits = tgt._conn.execute(
            "SELECT id, next_followup_date FROM visit_records"
            " ORDER BY id"
        ).fetchall()
        vid1 = int(visits[0]["id"])
        tgt.update_visit_record_partial(vid1, next_followup_date=d2)
        row = tgt._conn.execute(
            "SELECT followup_appointment_id FROM visit_records"
            " WHERE id = ?",
            (vid1,),
        ).fetchone()
        assert int(row["followup_appointment_id"] or 0) == 0
    finally:
        tgt.close()


# ---------------------------------------------------------------- [13]
def test_new_session_failure_aborts_queued_send():
    # 第191轮 [13]：手动新建会诊失败时等待中的主诉不能发进旧会话
    source = _app_js()
    assert "createFailed = true;" in source
    assert "markCreateDone(!createFailed);" in source
    assert "createdSessionOk = await creatingSessionPromise;" in source
    assert "if (createdSessionOk === false) {" in source
    block_start = source.index("if (createdSessionOk === false) {")
    block = source[block_start:block_start + 500]
    assert "restoreComposer(question);" in block
    assert "return;" in block


# ---------------------------------------------------------------- [14]
def test_delete_profile_tracks_session_render_seq():
    # 第191轮 [14]：删除档案的接管判断并入 sessionRenderSeq
    source = _app_js()
    start = source.index("async function deletePatientProfile()")
    end = source.index("async function applySelectedProfile()")
    block = source[start:end]
    assert "const opRender = sessionRenderSeq;" in block
    assert "sessionRenderSeq !== opRender" in block


# ---------------------------------------------------------------- [15]
def test_explicit_empty_profile_filter_only_matches_unassigned(
    client_and_store,
):
    # 第191轮 [15]：profile="" 只筛选未指定档案，不当作全部档案
    client, store = client_and_store
    store.ensure_session("s_mom", title="妈妈的偏头痛", profile="妈妈")
    store.ensure_session(
        "s_blank", title="未指定成员的问题", profile=""
    )
    all_ids = {
        s["id"] for s in client.get("/api/sessions").json()["sessions"]
    }
    assert all_ids == {"s_mom", "s_blank"}
    for query in ("/api/sessions?profile=", "/api/sessions?profile=%20"):
        ids = {s["id"] for s in client.get(query).json()["sessions"]}
        assert ids == {"s_blank"}, (query, ids)
    csv_text = client.get("/api/sessions/export.csv?profile=").text
    assert "妈妈的偏头痛" not in csv_text
    assert "未指定成员的问题" in csv_text


# ---------------------------------------------------------------- [16]
def test_family_overview_180_day_boundary_critical_metric(
    client_and_store,
):
    # 第191轮 [16][18]：180 天新鲜期含 age==180 边界日
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    today = datetime.now().date()
    d180 = str(today - timedelta(days=180))
    store.add_metric(
        "妈妈", "bp", 190, 130, measured_at=d180 + "T09:00"
    )
    store.add_metric(
        "妈妈", "bp", 120, 80,
        measured_at=str(today) + "T09:00",
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("level") == "danger", attention
    assert int(
        (mom.get("critical_alerts") or {}).get("count") or 0
    ) >= 1, mom.get("critical_alerts")


# ---------------------------------------------------------------- [17]
@pytest.mark.parametrize(
    "text",
    [
        "宝宝两岁还不能说话正常吗，抽了个血",
        "宝宝两岁还不能说话正常吗，今天抽了一管血",
        "宝宝两岁还不能说话正常吗，抽了两管血",
        "宝宝两岁还不能说话正常吗，抽了一管血检查都正常",
    ],
)
def test_developmental_speech_blood_draw_variants_not_emergency(text):
    # 第191轮 [17]：抽了个血/抽了一管血/抽了两管血是检查不是抽搐
    r = _red(text, {"age": "2岁"})
    assert r["level"] == "none", (text, r)


@pytest.mark.parametrize(
    "text",
    [
        "宝宝两岁还不能说话正常吗，今天抽了一次",
        "宝宝两岁还不能说话，抽了几分钟",
    ],
)
def test_developmental_speech_seizure_positive_control(text):
    assert "抽搐" in _matches(text, {"age": "2岁"}), (
        text, _matches(text, {"age": "2岁"})
    )


# ---------------------------------------------------------------- [18]
def test_180_day_boundary_lab_safety_included(client_and_store):
    # 第191轮 [18]：恰好 180 天前的化验仍纳入用药安全 180 天窗口
    client, store = client_and_store
    store.save_profile("爷爷", {"age": "72"})
    store.add_medication("爷爷", "华法林", "3mg", "每日一次", active=True)
    d180 = (datetime.now() - timedelta(days=180)).strftime("%Y-%m-%d")
    store.add_lab_result(
        "爷爷", "INR", 4.0, unit="", ref_low=0.8, ref_high=1.2,
        tested_at=d180 + "T09:00",
    )
    insights = client.get(
        "/api/health/insights", params={"days": 30, "profile": "爷爷"}
    ).json()
    safety_item = next(
        item for item in insights["insights"]
        if item["key"] == "medication_safety"
    )
    assert "华法林与 INR 升高" in safety_item["detail"], safety_item
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    gp = next(p for p in overview["profiles"] if p["name"] == "爷爷")
    assert int(
        (gp.get("medication_lab_safety") or {}).get("count") or 0
    ) >= 1, gp.get("medication_lab_safety")


# ---------------------------------------------------------------- [19]
def test_mixed_target_window_marks_30_day_window(client_and_store):
    # 第191轮 [19]：部分指标超标只来自 days 窗口外时整条目标告警
    # 标注近 30 天窗口
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    today = datetime.now().date()
    d10 = str(today - timedelta(days=10))
    d2 = str(today - timedelta(days=2))
    store.set_metric_target("妈妈", "bp", 120, 80)
    store.set_metric_target("妈妈", "weight", 60)
    store.add_metric("妈妈", "bp", 150, 95, measured_at=d10 + "T09:00")
    store.add_metric(
        "妈妈", "bp", 118, 78, measured_at=str(today) + "T09:00"
    )
    store.add_metric(
        "妈妈", "weight", 65, measured_at=d2 + "T09:00"
    )
    store.add_metric(
        "妈妈", "weight", 59, measured_at=str(today) + "T09:00"
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert attention.get("window_days") == 30
    assert attention.get("in_period") is False


# ---------------------------------------------------------------- [20]
def test_chat_stream_cache_control_no_store(client_and_store, monkeypatch):
    # 第191轮 [20]：流式会诊响应同样禁止缓存
    client, _store_obj = client_and_store

    class _FakeCoordinator:
        worker_pool = []

        async def process(
            self, question, context=None, session_id=None,
            on_token=None, **kwargs,
        ):
            if on_token:
                on_token("答")
            return {
                "answer": "答",
                "swarm_enabled": True,
                "session_id": session_id,
                "agents_involved": [],
                "subtasks_completed": 1,
                "subtasks_failed": 0,
                "total_time": 0.1,
                "timeout_occurred": False,
                "suggestions": [],
                "disclaimer": "仅供参考",
                "triage": {
                    "level": "none", "matches": [], "message": "",
                },
                "agent_contributions": [],
                "sources": [],
            }

    api_server.state.lock = asyncio.Lock()
    api_server.chat_limiter.clear()
    monkeypatch.setattr(
        api_server.state, "coordinator", _FakeCoordinator(),
        raising=False,
    )
    response = client.post(
        "/api/chat/stream",
        json={"question": "我头痛怎么办", "session_id": "r191-stream"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


# ================================================================ 复核回归
# ---------------------------------------------------------------- 复核 [1]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，腹部外伤后出血",
        "孕8周，保胎打针后出血",
        "孕12周，抽血后出血",
        "孕8周，输液后出血",
    ],
)
def test_review_pregnancy_unlocated_trauma_bleeding_stays_obstetric(
    text,
):
    # 第191轮复核 [1]：无四肢/注射点证据的外伤/打针后出血仍按
    # 孕产期出血处理
    assert "孕产期出血" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- 复核 [2]
@pytest.mark.parametrize(
    "text",
    [
        "我讲不清楚话费怎么算",
        "我说不清楚话剧讲了什么",
        "我讲不清楚话梅是什么",
        "我讲不清楚话务员说什么",
        "我说不清楚话筒怎么用",
    ],
)
def test_review_speech_compound_words_not_stroke(text):
    # 第191轮复核 [2]：话费/话剧/话梅等复合词前缀不是「说不清楚话」
    assert _red(text)["level"] == "none", (text, _red(text))


# ---------------------------------------------------------------- 复核 [3]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，和儿子玩时他头上起了个大包",
        "我吃华法林，和儿子玩时他头上挨了一拳",
        "我吃华法林，和儿子玩时他头被门夹了",
    ],
)
def test_review_third_person_swelling_and_hit_excluded(text):
    # 第191轮复核 [3]：家属主语的头部起包/挨打/被夹同样不算患者本人
    ctx = {"age": "70岁", "medications": "华法林"}
    assert _matches(text, ctx) == [], (text, _matches(text, ctx))


# ---------------------------------------------------------------- 复核 [4][7]
def test_review_blank_profile_filter_excludes_deleted_profile_sessions(
    client_and_store,
):
    # 第191轮复核 [4][7]：显式 profile="" 不把已删档解绑会话归入
    # 未指定档案列表/统计/CSV
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s_mom", "妈妈私密头痛", "答复",
        metadata={
            "usage": {"total_tokens": 100},
            "feedback": {"rating": -1, "comment": "私密反馈"},
        },
        profile="妈妈",
    )
    store.save_exchange(
        "s_blank", "一般问题", "答复",
        metadata={"usage": {"total_tokens": 7}},
        profile="",
    )
    assert store.delete_profile("妈妈") is True
    body = client.get("/api/sessions?profile=").json()
    ids = {item["id"] for item in body["sessions"]}
    assert ids == {"s_blank"}, body
    assert int(body["summary"]["sessions"]) == 1, body["summary"]
    assert int(
        (body["summary"]["usage"] or {}).get("total_tokens") or 0
    ) == 7, body["summary"]
    assert int(
        (body["summary"]["feedback"] or {}).get("total") or 0
    ) == 0, body["summary"]
    csv_text = client.get("/api/sessions/export.csv?profile=").text
    assert "妈妈私密头痛" not in csv_text
    assert "一般问题" in csv_text
    # 全部档案（未提供 profile）仍能看到删档会话
    all_ids = {
        item["id"]
        for item in client.get("/api/sessions").json()["sessions"]
    }
    assert all_ids == {"s_mom", "s_blank"}


# ---------------------------------------------------------------- 复核 [5]
def test_review_shared_link_early_completed_appointment_downgraded(
    tmp_path,
):
    # 第191轮复核 [5]：共享遗留链接下，已完成预约改期早于任一关联就诊
    # 日期同样降级并清空全部链接
    st = _store(tmp_path, "r191_r5")
    try:
        today = date.today()
        d0 = str(today - timedelta(days=5))
        d1 = str(today + timedelta(days=10))
        v1 = st.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=3)),
            next_followup_date=d1,
        )
        v2 = st.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=20)),
            next_followup_date=d1,
        )
        appt = st.add_appointment(
            "妈妈", "复诊", scheduled_at=d1 + "T09:00",
            status="completed", owner_visit_id=v1["id"],
            note=f"由就诊记录 #{v1['id']} 自动创建",
        )
        st._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?"
            " WHERE id IN (?, ?)",
            (appt["id"], v1["id"], v2["id"]),
        )
        st._conn.commit()
        st.update_appointment_partial(
            appt["id"], scheduled_at=d0 + "T09:00"
        )
        a = st.get_appointment(appt["id"])
        assert int(a.get("owner_visit_id") or 0) == 0, a
        assert "自动创建" not in str(a.get("note") or ""), a
        linked = [
            int(row["followup_appointment_id"] or 0)
            for row in st._conn.execute(
                "SELECT followup_appointment_id FROM visit_records"
            ).fetchall()
        ]
        assert linked == [0, 0], linked
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [6]
def test_review_blank_profile_twin_moved_edited_no_duplicate(tmp_path):
    # 第191轮复核 [6]：未指定档案（profile=""）备份行的同秒孪生改挂
    # 编辑后重导同样幂等，不补插重复用药
    src = _store(tmp_path, "r191_r6s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_medication(
            "", "药", "10mg", "每日", note="n1",
            started_at="2025-06-01",
        )
        src.add_medication(
            "", "药", "10mg", "每日", note="n1",
            started_at="2025-06-01",
        )
        src._now = lambda: "2026-01-02T08:00:00"
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r191_r6t")
    try:
        tgt._now = lambda: "2026-01-03T08:00:00"
        tgt.add_medication("Z", "旧药", "5mg", "每日")
        assert tgt.import_data(copy.deepcopy(payload))["medications"] == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        assert tgt.update_medication(
            2, profile="B", name="改名"
        ) is not None
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["medications"] in (0, None), again
        rows = [
            (int(r["id"]), str(r["profile"]), str(r["name"]))
            for r in tgt._conn.execute(
                "SELECT id, profile, name FROM medications ORDER BY id"
            ).fetchall()
        ]
        assert rows == [
            (1, "Z", "旧药"),
            (2, "B", "改名"),
            (3, "", "药"),
        ], rows
    finally:
        tgt.close()


# ---------------------------------------------------------------- 复核 [8]
def test_review_delete_render_takeover_only_for_other_profile():
    # 第191轮复核 [8]：同会话恢复渲染且仍是被删档案时不算接管
    source = _app_js()
    start = source.index("async function deletePatientProfile()")
    end = source.index("async function applySelectedProfile()")
    block = source[start:end]
    assert "const renderTakeover = (" in block
    assert (
        "(els.profileSelect.value || activeProfileName) !== name"
        in block
    )
    assert "const opRender = sessionRenderSeq;" in block
    assert "void detachSessionForProfileChange();" in block
