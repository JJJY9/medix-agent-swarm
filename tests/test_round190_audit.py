# -*- coding: utf-8 -*-
"""第一百九十轮审查修复的回归测试。"""
import copy
import time
from datetime import datetime, timedelta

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
    store = SessionStore(str(tmp_path / "round190.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("看视频时突然说不出话", "言语不清"),
        ("看视频时胸痛得说不出话", "胸痛"),
        ("看视频时胸痛得说不出话", "言语不清"),
        ("看文章时突然讲不出话", "言语不清"),
        ("看新闻时突然说不出话", "言语不清"),
        ("网上买的药吃了说不出话", "言语不清"),
    ],
)
def test_education_quote_does_not_swallow_speech_negator(text, label):
    assert label in _matches(text), (text, patient_complaint_text(text))


def test_education_quote_still_filters_topic_reference():
    assert patient_complaint_text("网上说胸痛要重视") == ""


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "和儿子打篮球时头撞到墙",
        "和我儿子打架时磕到头",
        "跟我妈吵了一架后头撞到门框",
        "被我妈拿手机不小心砸到头",
        "被我妈用手机不小心砸到头",
        "我吃华法林，被我妈拿手机不小心砸到头",
    ],
)
def test_anticoag_family_companion_and_tool_order_head_trauma(text):
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"age": "70岁", "medications": "华法林"}
    ), text


def test_family_passive_regex_bounded_no_redos():
    started = time.perf_counter()
    result = _red("被我妈" + "拿a" * 60 + "x")
    elapsed = time.perf_counter() - started
    assert result.get("level") == "none"
    assert elapsed < 1.0, elapsed


def test_family_passive_tool_not_swallow_second_family():
    assert _matches("我吃华法林，被我妈用手机后我爸撞到头", {"age": "40岁"}) == []


# ---------------------------------------------------------------- [3]
def test_twin_claim_edited_survivor_not_reviving_old_active(tmp_path):
    src = _store(tmp_path, "r190_3s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_medication(
            "A", "阿司匹林", "100mg", "每日一次", active=False,
            stopped_at="2026-01-01", stop_reason="医生停用",
            started_at="2025-06-01",
        )
        src.add_medication(
            "A", "阿司匹林", "100mg", "每日一次", active=True,
            started_at="2025-06-01",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r190_3t")
    try:
        tgt._now = lambda: "2026-01-01T08:00:00"
        tgt.add_medication("B", "维生素C", "100mg", "每日一次")
        assert tgt.import_data(copy.deepcopy(payload))["medications"] == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        assert tgt.delete_medication(2) is True
        assert tgt.update_medication(
            3, active=False, stopped_at="2026-01-01",
            stop_reason="医生停用",
        ) is not None
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["medications"] == 1, again
        rows = [
            (int(r["id"]), int(r["active"]), str(r["stopped_at"]))
            for r in tgt._conn.execute(
                "SELECT id, active, stopped_at FROM medications"
                " WHERE name = '阿司匹林' ORDER BY id"
            ).fetchall()
        ]
        # 编辑后的存活行保留 + 被删的停用记录按原内容补回，
        # 不再复活 raw2 编辑前的 active=1 旧记录
        assert rows == [
            (3, 0, "2026-01-01"),
            (4, 0, "2026-01-01"),
        ], rows
        third = tgt.import_data(copy.deepcopy(payload))
        assert third["medications"] in (0, None), third
    finally:
        tgt.close()


def test_twin_claim_edited_survivor_appointment_note(tmp_path):
    src = _store(tmp_path, "r190_3bs")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_appointment(
            "A", "检查", "外科", "李", "",
            "2026-06-09 10:00", "upcoming", "n2",
        )
        src.add_appointment(
            "A", "检查", "外科", "李", "",
            "2026-06-09 10:00", "upcoming", "",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r190_3bt")
    try:
        tgt._now = lambda: "2026-01-01T08:00:00"
        tgt.add_appointment(
            "B", "复诊", "内科", "张", "",
            "2026-06-01 10:00", "upcoming", "x",
        )
        assert tgt.import_data(copy.deepcopy(payload))[
            "appointments"
        ] == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        tgt.delete_appointment(2)
        tgt.update_appointment_partial(3, note="n2")
        tgt.import_data(copy.deepcopy(payload))
        notes = sorted(
            str(r["note"])
            for r in tgt._conn.execute(
                "SELECT note FROM appointments WHERE profile = 'A'"
            ).fetchall()
        )
        assert notes == ["n2", "n2"], notes
    finally:
        tgt.close()


# ---------------------------------------------------------------- [4]
def test_health_insights_reports_fresh_window_critical_metric(
    client_and_store,
):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    d60 = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
    today = datetime.now().strftime("%Y-%m-%d")
    store.add_metric("妈妈", "bp", 190, 130, measured_at=d60 + "T09:00")
    store.add_metric("妈妈", "bp", 120, 80, measured_at=today + "T09:00")
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        p for p in overview["profiles"] if p["name"] == "妈妈"
    )
    assert (mom.get("attention") or {}).get("level") == "danger"
    insights = client.get(
        "/api/health/insights", params={"days": 30, "profile": "妈妈"}
    ).json()
    critical = [
        item for item in insights["insights"] if item["key"] == "critical"
    ]
    assert critical, insights
    assert critical[0]["level"] == "danger"
    assert "180" in critical[0]["title"], critical[0]
    assert "190/130" in critical[0]["detail"], critical[0]


def test_health_insights_no_today_reading_still_reports_critical(
    client_and_store,
):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    d100 = (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d")
    store.add_metric("妈妈", "bp", 190, 130, measured_at=d100 + "T09:00")
    insights = client.get(
        "/api/health/insights", params={"days": 90}
    ).json()
    keys = [item["key"] for item in insights["insights"]]
    assert "critical" in keys, insights
    assert "no_data" not in keys


# ---------------------------------------------------------------- [5]
def test_inflight_restored_on_bound_session_marked_unassigned():
    source = _app_js()
    start = source.index("function restoreInflightQuestion()")
    block = source[start:start + 5200]
    assert "adoptedSharedSession" in block
    assert "draftProfileMemory = UNASSIGNED_DRAFT_PROFILE;" in block
    # 第195轮 [5]：未消费深链丢掉 ?session= 后不再要求 URL 参数，
    # 以「深链未渲染」为准
    assert "deepLinkedSession && renderedSessionId !== sessionId" in block
    assert "(initialSessionFromUrl && deepLinkedSession)" not in block


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "患者没有意识改变，神志清楚",
        "喝了咖啡没有心跳加速",
        "运动后没有呼吸变快",
        "血气没有呼吸性酸中毒",
        "患者无意识改变",
        "患者没有意识水平下降",
    ],
)
def test_negator_complement_phrases_not_emergency(text):
    assert _matches(text) == [], (text, _matches(text))


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("患者没有意识，叫不醒", "意识改变"),
        ("没有呼吸了", "呼吸困难"),
        ("没有心跳了", "意识改变"),
    ],
)
def test_true_vital_absence_still_emergency(text, label):
    assert label in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "宝宝打完疫苗后没有反应",
        "接种疫苗后没有反应",
        "打完针后没有反应",
        "注射疫苗后没有反应",
        "打完预防针后没有反应",
        "刚打完疫苗没有反应正常吗",
    ],
)
def test_vaccine_no_reaction_not_emergency(text):
    assert _matches(text) == [], (text, _matches(text))


def test_vaccine_call_no_response_still_emergency():
    assert "意识改变" in _matches("打完疫苗后叫他没反应")


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "我爸吃华法林，我也吃上了，能吃布洛芬吗",
        "我爸吃华法林，我也用上了，能吃布洛芬吗",
        "我爸吃华法林，我也吃起来了，能吃布洛芬吗",
        "我爸吃华法林，我也跟着吃上了，能吃布洛芬吗",
        "我爸吃华法林，我也吃上药了，能吃布洛芬吗",
    ],
)
def test_continuation_directional_complement_keeps_warfarin(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有啊",
        "胸痛、呼吸困难都没有啊",
        "胸痛？没有啊",
        "胸痛没有呀",
        "胸痛没有哦",
        "没有胸痛啊",
    ],
)
def test_trailing_negation_modal_particles_not_emergency(text):
    assert _matches(text) == [], (text, _matches(text))


def test_comma_clause_with_content_still_emergency():
    assert "胸痛" in _matches("胸痛，没有发烧")


# ---------------------------------------------------------------- [10]
def test_triple_reimport_after_moved_edit_no_stale_copy(tmp_path):
    src = _store(tmp_path, "r190_10s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_appointment(
            "A", "检查", "内科", "张", "",
            "2026-06-09 11:00", "upcoming", "",
        )
        src.add_appointment(
            "A", "检查", "内科", "张", "",
            "2026-06-09 11:00", "upcoming", "n2",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r190_10t")
    try:
        assert tgt.import_data(copy.deepcopy(payload))[
            "appointments"
        ] == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        assert tgt.delete_appointment(2) is True
        assert tgt.update_appointment_partial(
            1, profile="B", title="复诊"
        ) is not None
        assert tgt.import_data(copy.deepcopy(payload))[
            "appointments"
        ] == 1
        assert tgt.import_data(copy.deepcopy(payload))[
            "appointments"
        ] in (0, None)
        rows = tgt._conn.execute(
            "SELECT profile, title, note FROM appointments ORDER BY id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [
            ("B", "复诊", ""),
            ("A", "检查", "n2"),
        ]
    finally:
        tgt.close()


# ---------------------------------------------------------------- [11]
def _followup_devices(tmp_path, tag, d1, d2, delete_second_on_d2):
    st = _store(tmp_path, tag)
    today = datetime.now().date()
    st._now = lambda: "2026-06-01T08:00:00"
    st.save_profile("妈妈", {"age": "60"})
    visit = st.add_visit_record(
        "妈妈", visit_date=str(today),
        diagnosis="高血压", next_followup_date=d1,
    )
    vid = int(visit["id"])
    res = api_server._schedule_followup_sync(st, vid)
    aid = int(res["appointment"]["id"])
    rid = int(res["reminder"]["id"])
    assert st.delete_reminder(rid) is True
    appt = st.get_appointment(aid)
    rem2, created = st.ensure_reminder(
        f"就诊：{appt['title']}", d1, "", "", "妈妈",
        0, 0, 0, aid, False,
    )
    assert created is True
    # 第190轮 [11]：点「提醒」重建后旧计划日侧车必须一并清除
    assert st.get_app_state(f"reminder_deleted_plan_{aid}") in (None, "")
    st.update_appointment_partial(aid, scheduled_at=f"{d2}T09:00")
    if delete_second_on_d2:
        assert st.delete_reminder(rem2["id"]) is True
        payload = st.export_data()
        st.close()
        return None, None, payload
    assert st.complete_reminder(rem2["id"]) is True
    return st, aid, None


def test_reminder_plan_sidecar_cleared_and_import_overwrites(
    tmp_path,
):
    today = datetime.now().date()
    d1 = str(today + timedelta(days=24))
    d2 = str(today + timedelta(days=54))
    st_a, aid, _ = _followup_devices(
        tmp_path, "r190_11a", d1, d2, False
    )
    try:
        _, _, payload = _followup_devices(
            tmp_path, "r190_11b", d1, d2, True
        )
        assert payload.get("reminder_tombstones"), payload
        st_a.import_data(copy.deepcopy(payload))
        assert st_a.get_app_state(
            f"reminder_deleted_plan_{aid}"
        ) == d2
        st_a.update_appointment_partial(aid, status="cancelled")
        st_a.update_appointment_partial(aid, status="upcoming")
        pending = [
            r for r in st_a.list_reminders(False)
            if not int(r.get("done") or 0)
        ]
        assert pending == [], pending
    finally:
        st_a.close()


def test_export_skips_orphan_plan_sidecar(tmp_path):
    st = _store(tmp_path, "r190_11c")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        appt = st.add_appointment(
            "妈妈", "复查", "内科", "张", "",
            "2026-07-01 09:00", "upcoming", "",
        )
        st._conn.execute(
            "INSERT INTO app_state(key, value) VALUES (?, ?)",
            (f"reminder_deleted_plan_{int(appt['id'])}", "2026-07-01"),
        )
        st._conn.commit()
        payload = st.export_data()
        assert not payload.get("reminder_tombstones")
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_merged_medication_safety_keeps_all_base_alerts(
    client_and_store,
):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62", "sex": "女"})
    for name in [
        "哮喘", "胃溃疡", "慢性肾脏病", "心力衰竭",
        "肝硬化", "青光眼", "前列腺增生", "糖尿病",
    ]:
        store.add_condition("妈妈", name)
    for name in [
        "普萘洛尔", "布洛芬", "华法林", "地西泮", "阿托品", "泼尼松",
        "氯沙坦", "螺内酯", "二甲双胍", "阿托伐他汀", "地高辛",
        "呋塞米", "阿莫西林",
    ]:
        store.add_medication("妈妈", name, "常规", "每日一次", active=True)
    store.add_allergy("妈妈", "青霉素", reaction="皮疹")
    today = datetime.now().strftime("%Y-%m-%d")
    for item, val, low, high, unit in [
        ("钾", 5.8, 3.5, 5.3, "mmol/L"),
        ("钠", 130, 137, 147, "mmol/L"),
        ("eGFR", 35, 90, None, "mL/min"),
        ("ALT", 200, 0, 40, "U/L"),
        ("INR", 4.0, 0.8, 1.2, ""),
        ("地高辛浓度", 3.0, 0.5, 2.0, "ng/mL"),
    ]:
        store.add_lab_result(
            "妈妈", item, val, unit=unit,
            ref_low=low, ref_high=high, tested_at=today + "T09:00",
        )
    insights = client.get(
        "/api/health/insights", params={"days": 30, "profile": "妈妈"}
    ).json()
    safety_item = next(
        item for item in insights["insights"]
        if item["key"] == "medication_safety"
    )
    assert "18 条安全提示" in safety_item["title"], safety_item
    assert "过敏/相互作用 5 条" in safety_item["detail"], safety_item
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        p for p in overview["profiles"] if p["name"] == "妈妈"
    )
    assert int(
        (mom.get("medication_lab_safety") or {}).get("count") or 0
    ) == 18


# ---------------------------------------------------------------- [13]
def test_overview_marks_30_day_bp_glucose_target_attention(
    client_and_store,
):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    today = datetime.now().date()
    d10 = str(today - timedelta(days=10))
    today_s = str(today)
    store.add_metric("妈妈", "bp", 150, 95, measured_at=d10 + "T09:00")
    store.add_metric("妈妈", "bp", 120, 80, measured_at=today_s + "T09:00")
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        p for p in overview["profiles"] if p["name"] == "妈妈"
    )
    attention = mom.get("attention") or {}
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert attention.get("window_days") == 30
    assert attention.get("in_period") is False
    # 7 天内的读数不应被标成 30 天窗口
    store2_overview = client.get(
        "/api/family/overview", params={"days": 30}
    ).json()
    mom30 = next(
        p for p in store2_overview["profiles"] if p["name"] == "妈妈"
    )
    assert (mom30.get("attention") or {}).get("label") == "血压偏高"


def test_overview_marks_30_day_target_alert(client_and_store):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    today = datetime.now().date()
    d10 = str(today - timedelta(days=10))
    d9 = str(today - timedelta(days=9))
    today_s = str(today)
    store.set_metric_target("妈妈", "bp", 120, 80)
    store.add_metric("妈妈", "bp", 150, 95, measured_at=d10 + "T09:00")
    store.add_metric("妈妈", "bp", 151, 96, measured_at=d9 + "T09:00")
    store.add_metric("妈妈", "bp", 118, 78, measured_at=today_s + "T09:00")
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        p for p in overview["profiles"] if p["name"] == "妈妈"
    )
    attention = mom.get("attention") or {}
    assert attention.get("window_days") == 30, attention
    assert attention.get("in_period") is False


# ---------------------------------------------------------------- [14]
def test_open_session_rereads_inflight_marker_after_fetch():
    source = _app_js()
    start = source.index("async function openSession(")
    block = source[start:start + 12000]
    settle_pos = block.index("settleDraftForSession(id, data.profile || '');")
    reread_pos = block.index("const latestInflightMarker =")
    assert reread_pos < settle_pos
    assert "inflightTypingUnassigned = true;" in block
    # 早退覆写保留 unassigned
    assert "keepMarkerUnassigned" in source


# ---------------------------------------------------------------- [15]
def test_store_deep_link_empty_profile_clears_unassigned_sentinel():
    source = _app_js()
    start = source.index("async function restoreCurrentSession(")
    block = source[start:start + 16000]
    marker = "深链/采纳会话未绑定档案"
    assert marker in block
    pos = block.index(marker)
    window = block[pos - 500:pos + 900]
    assert "clearDeepLinkUnassignedDraft();" in window
    assert "adoptedSession" in window


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "text",
    [
        "我很担心宝宝两岁还不能说话",
        "我担心孩子两岁还不能说话正常吗",
        "我一直觉得宝宝两岁还不能说话",
        "孩子两岁还不能说话，刚才我一直很担心",
        "宝宝两岁还不能说话，昨天他发烧了",
    ],
)
def test_speech_dev_parental_worry_not_emergency(text):
    assert _matches(text) == [], (text, _matches(text))
    assert _matches(text, {"age": "2岁"}) == []


def test_speech_dev_cross_clause_injury_still_emergency():
    for text in (
        "宝宝两岁还不能说话，不小心吞了硬币，正常吗",
        "宝宝两岁还不能说话，不小心摔了一跤，正常吗",
        "宝宝两岁还不能说话，不小心烫伤了，正常吗",
    ):
        assert "言语不清" in _matches(text), (text, _matches(text))


def test_speech_dev_adult_speech_subject_still_emergency():
    assert "言语不清" in _matches("宝宝两岁，我现在不能说话了")


# ---------------------------------------------------------------- [17]
@pytest.mark.parametrize(
    "text",
    [
        "I'm worried because my father takes warfarin and "
        "my doctor said it's okay, can I take ibuprofen?",
        "I'm worried because my father takes warfarin and "
        "my friend said warfarin is dangerous, can I take ibuprofen?",
        "I'm worried because my father takes warfarin and "
        "my neighbor takes warfarin, can I take ibuprofen?",
        "I'm worried because my father takes warfarin and "
        "my blood pressure is high, can I take ibuprofen?",
        "I'm worried because my father takes warfarin and "
        "my test results are normal, can I take ibuprofen?",
    ],
)
def test_english_worry_my_doctor_not_patient_own_med(text):
    assert _alerts(text) == [], text


def test_english_worry_my_own_med_still_detected():
    assert "华法林与非甾体抗炎药" in _alerts(
        "I'm worried because my father had a bleeding episode and "
        "my warfarin dose is too high, can I take ibuprofen?"
    )


# ---------------------------------------------------------------- 复核回归
@pytest.mark.parametrize(
    "text",
    [
        "打完疫苗后宝宝没有反应，叫他也不应",
        "打完疫苗后掐他没反应",
        "打完疫苗后叫他没反应",
    ],
)
def test_review_vaccine_unresponsive_still_emergency(text):
    # 第190轮复核 [1]：叫应/疼痛刺激无应答仍按意识改变急症
    assert "意识改变" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    ("text", "title"),
    [
        (
            "I'm worried because my mother is sick and "
            "my methotrexate dose is too high, can I take ibuprofen?",
            "甲氨蝶呤与非甾体抗炎药",
        ),
        (
            "I'm worried because my mother is sick and "
            "my lithium dose is too high, can I take ibuprofen?",
            "锂盐与非甾体抗炎药",
        ),
        (
            "I'm worried because my mother is sick and "
            "my sertraline dose is too high, can I take ibuprofen?",
            "SSRI 与非甾体抗炎药",
        ),
        (
            "I'm worried because my father takes warfarin and "
            "my omeprazole is for reflux, can I take clopidogrel?",
            "氯吡格雷与奥美拉唑",
        ),
        (
            "I'm worried because my father takes warfarin and "
            "my digoxin is low, can I take amiodarone?",
            "地高辛与胺碘酮/维拉帕米",
        ),
    ],
)
def test_review_english_worry_generic_drug_names_kept(text, title):
    # 第190轮复核 [2][4]：my+药名不限定固定白名单
    assert title in _alerts(text), (text, _alerts(text))


def test_review_twin_reactivated_survivor_no_stale_copy(tmp_path):
    # 第190轮复核 [3]：删活跃孪生 + 把停用孪生改活跃后重导，
    # 只补回被删的 1 条，不插入编辑前旧停药副本
    src = _store(tmp_path, "r190_r3s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_medication(
            "A", "阿司匹林", "100mg", "每日一次", active=True,
            started_at="2025-06-01",
        )
        src.add_medication(
            "A", "阿司匹林", "100mg", "每日一次", active=False,
            stopped_at="2026-01-01", stop_reason="医生停用",
            started_at="2025-06-01",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r190_r3t")
    try:
        tgt._now = lambda: "2026-01-01T08:00:00"
        tgt.add_medication("B", "维生素C", "100mg", "每日一次")
        assert tgt.import_data(copy.deepcopy(payload))["medications"] == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        assert tgt.delete_medication(2) is True
        assert tgt.update_medication(3, active=True) is not None
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["medications"] == 1, again
        rows = [
            (int(r["id"]), int(r["active"]), str(r["stopped_at"]))
            for r in tgt._conn.execute(
                "SELECT id, active, stopped_at FROM medications"
                " WHERE name = '阿司匹林' ORDER BY id"
            ).fetchall()
        ]
        assert rows == [(3, 1, ""), (4, 1, "")], rows
        third = tgt.import_data(copy.deepcopy(payload))
        assert third["medications"] in (0, None), third
    finally:
        tgt.close()


@pytest.mark.parametrize(
    "text",
    [
        "宝宝两岁我今天不能说话了",
        "宝宝两岁我最近不能说话了",
        "宝宝两岁我一直不能说话了",
    ],
)
def test_review_adult_speech_subject_time_adverbs_emergency(text):
    # 第190轮复核 [5]：无逗号同分句成人失语主语不因副词白名单漏报
    assert "言语不清" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "宝宝两岁还不能说话，发烧后无法站立",
        "宝宝两岁还不能说话，生病后不能走路了",
        "宝宝两岁还不能说话，最近越来越坐不稳",
    ],
)
def test_review_cross_clause_functional_loss_still_emergency(text):
    # 第190轮复核 [6]：别分句急性功能丧失/进展线索取消发育豁免
    assert "言语不清" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，和爸爸打篮球时他头撞到墙",
        "我吃华法林，和儿子游泳时她摔到头",
        "我吃华法林，和儿子打羽毛球时他磕到头",
    ],
)
def test_review_companion_third_party_pronoun_not_patient(text):
    # 第190轮复核 [7][12]：受伤主语是「他/她」时不算患者本人
    assert _matches(
        text, {"age": "70岁", "medications": "华法林"}
    ) == [], text


def test_review_companion_new_activity_patient_still_detected():
    assert "抗凝治疗期间头部外伤" in _matches(
        "我吃华法林，和儿子打篮球时头撞到墙",
        {"age": "70岁", "medications": "华法林"},
    )


def test_review_inflight_submit_keeps_unassigned_marker():
    # 第190轮复核 [8]：提交路径 clearDraft 删标记后，早退分支依据
    # submittedProfileSnapshot 保留 unassigned
    source = _app_js()
    assert "String(submittedProfileSnapshot || '')" in source
    assert "=== UNASSIGNED_DRAFT_PROFILE" in source
    start = source.index("let keepMarkerUnassigned =")
    block = source[start:start + 700]
    assert "UNASSIGNED_DRAFT_PROFILE" in block


def test_review_overview_marks_over_target_older_window(
    client_and_store,
):
    # 第190轮复核 [9][11]：「指标未达标 N 项」标签以 startswith 命中
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    today = datetime.now().date()
    d10 = str(today - timedelta(days=10))
    store.set_metric_target("妈妈", "weight", 60)
    store.add_metric(
        "妈妈", "weight", 70, measured_at=d10 + "T09:00",
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        p for p in overview["profiles"] if p["name"] == "妈妈"
    )
    attention = mom.get("attention") or {}
    assert "指标未达标" in str(attention.get("label") or ""), attention
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert attention.get("window_days") == 30
    assert attention.get("in_period") is False


def test_review_health_insights_includes_180_day_boundary(
    client_and_store,
):
    # 第190轮复核 [10]：age == 180 天读数与总览同口径报危急
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    d180 = (datetime.now() - timedelta(days=180)).strftime("%Y-%m-%d")
    store.add_metric("妈妈", "bp", 190, 130, measured_at=d180 + "T09:00")
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        p for p in overview["profiles"] if p["name"] == "妈妈"
    )
    assert (mom.get("attention") or {}).get("level") == "danger"
    insights = client.get(
        "/api/health/insights", params={"days": 30, "profile": "妈妈"}
    ).json()
    keys = [item["key"] for item in insights["insights"]]
    assert "critical" in keys, insights


def test_review_restore_inflight_keeps_existing_draft_profile():
    # 第190轮复核 [13]：已有真实档案归属的草稿不被未归属哨兵覆盖
    source = _app_js()
    start = source.index("第190轮复核 [13]")
    window = source[start - 900:start + 500]
    assert "!safeSessionGet(DRAFT_PROFILE_KEY)" in window
    assert "!draftProfileMemory" in window

