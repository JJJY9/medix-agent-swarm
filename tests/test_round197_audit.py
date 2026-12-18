"""第197轮八维审查修复的回归测试。"""
import asyncio
import copy
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.ratelimit import SlidingWindowLimiter
from core.risk_level import parse_risk_level
from core.security import _AccessLogQueryFilter
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"


def _store(tmp_path, name):
    st = SessionStore(str(tmp_path / f"{name}.db"))
    return st


def _rows(st, sql, params=()):
    return [dict(r) for r in st._conn.execute(sql, params).fetchall()]


def _matches(text, ctx=None):
    return detect_red_flags(
        patient_complaint_text(text), ctx or {}
    ).get("matches") or []


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续两天，今天加重了",
        "无发热、胸痛，持续两天，现在未缓解",
        "无发热、胸痛，持续两天，至今未缓解",
    ],
)
def test_round197_enum_duration_course_continuation_restores_red_flag(text):
    # 第197轮 [1]：时长后时间词+病程变化/未缓解仍属同一短语续句
    assert "胸痛" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续两天腹泻",
        "无发热、胸痛，持续两天，今天腹泻了",
    ],
)
def test_round197_enum_duration_new_symptom_stays_negated(text):
    assert _matches(text) == [], text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize("phrase", ["前几天", "几天前", "前两天"])
def test_round197_restart_recent_time_words_restore_anticoag(phrase):
    text = f"华法林停了半年，{phrase}吃了，头撞到门框了"
    assert "抗凝治疗期间头部外伤" in _matches(text), text
    safety = check_medication_safety(
        f"华法林停了半年，{phrase}吃了，能吃布洛芬吗", {}
    )
    titles = [a.get("title") for a in safety.get("alerts") or []]
    assert any("华法林" in str(t) for t in titles), titles


def test_round197_restart_time_words_still_respect_other_drug_object():
    assert _matches("华法林停了半年，前几天吃了阿司匹林，头撞到门框了") == []


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text,ctx",
    [
        ("剖宫产术后10天，内裤上有点粉色", {}),
        ("内裤上有点粉色", {"history": "剖宫产术后10天"}),
        ("顺产2周，内裤上有点粉色", {}),
        ("内裤上有点粉色", {"history": "顺产2周"}),
    ],
)
def test_round197_recent_obstetric_surgery_discharge_is_bleeding(text, ctx):
    assert "孕产期出血" in _matches(text, ctx), (text, ctx)


@pytest.mark.parametrize(
    "text,ctx",
    [
        ("剖宫产5年了，内裤上有点粉色", {}),
        ("内裤上有点粉色", {"history": "剖宫产5年了"}),
    ],
)
def test_round197_far_past_caesarean_discharge_still_none(text, ctx):
    assert _matches(text, ctx) == [], (text, ctx)


# ---------------------------------------------------------------- [4]
def test_round197_cross_profile_twin_respects_owner_tails(tmp_path):
    src = _store(tmp_path, "r4_src")
    tgt = _store(tmp_path, "r4_tgt")
    try:
        for st in (src, tgt):
            st._now = lambda: "2026-01-01T08:00:00"
            st.save_profile("A", {})
            st.save_profile("B", {})
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_reminder("吃药", "2027-06-01", note="n2", profile="A")
        src.add_reminder("吃药", "2027-06-01", note="n1", profile="B")
        backup = src.export_data()
        tgt._now = lambda: "2026-01-01T08:00:00"
        tgt.add_reminder("吃药", "2027-06-01", note="n1", profile="A")
        result = tgt.import_data(backup)
        assert result["reminders"] == 2, result
        rows = _rows(
            tgt,
            "SELECT profile, note FROM reminders ORDER BY id",
        )
        assert ("B", "n1") in [(r["profile"], r["note"]) for r in rows]
        assert tgt.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        src.close()
        tgt.close()


# ---------------------------------------------------------------- [5]
def test_round197_import_keeps_current_followup_appointment(tmp_path):
    st = _store(tmp_path, "r5")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        backup = {
            "sessions": [],
            "visit_records": [{
                "id": 1, "profile": "妈妈", "appointment_id": 0,
                "visit_date": "2026-05-20", "department": "心内科",
                "doctor": "张医生", "facility": "", "diagnosis": "高血压",
                "advice": "", "prescription": "",
                "next_followup_date": "2027-01-17",
                "followup_appointment_id": 0, "followup_reminder_id": 0,
                "note": "",
                "created_at": "2026-06-01T08:00:00",
                "updated_at": "2026-06-01T08:00:00",
            }],
            "appointments": [
                {"id": 1, "profile": "妈妈", "title": "复诊：高血压",
                 "department": "", "doctor": "", "location": "",
                 "scheduled_at": "2027-01-07T09:00", "status": "upcoming",
                 "note": "由就诊记录 #1 自动创建", "owner_visit_id": 1,
                 "created_at": "2026-06-01T08:00:00",
                 "updated_at": "2026-06-01T08:00:00"},
                {"id": 2, "profile": "妈妈", "title": "复诊：高血压",
                 "department": "", "doctor": "", "location": "",
                 "scheduled_at": "2027-01-17T09:00", "status": "upcoming",
                 "note": "由就诊记录 #1 自动创建", "owner_visit_id": 1,
                 "created_at": "2026-06-01T08:00:00",
                 "updated_at": "2026-06-01T08:00:00"},
            ],
            "reminders": [
                {"id": 1, "title": "复诊：高血压", "due_at": "2027-01-06",
                 "session_id": "", "profile": "妈妈",
                 "note": "复诊 2027-01-07 心内科 张医生",
                 "advance_days": 0, "repeat_days": 0, "repeat_until": "",
                 "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
                 "appointment_id": 1, "done": False,
                 "created_at": "2026-06-01T08:00:00",
                 "updated_at": "2026-06-01T08:00:00"},
                {"id": 2, "title": "复诊：高血压", "due_at": "2027-01-16",
                 "session_id": "", "profile": "妈妈",
                 "note": "复诊 2027-01-17 心内科 张医生",
                 "advance_days": 0, "repeat_days": 0, "repeat_until": "",
                 "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
                 "appointment_id": 2, "done": False,
                 "created_at": "2026-06-01T08:00:00",
                 "updated_at": "2026-06-01T08:00:00"},
            ],
        }
        result = st.import_data(backup)
        assert result["visit_records"] == 1
        assert result["appointments"] == 2
        appts = _rows(
            st,
            "SELECT id, scheduled_at, owner_visit_id FROM"
            " appointments ORDER BY id",
        )
        keeper = [
            a for a in appts if a["owner_visit_id"]
        ]
        assert len(keeper) == 1, appts
        assert keeper[0]["scheduled_at"].startswith("2027-01-17"), appts
        keep_id = keeper[0]["id"]
        pending = _rows(
            st,
            "SELECT appointment_id FROM reminders WHERE done = 0",
        )
        assert [r["appointment_id"] for r in pending] == [keep_id]
        out = api_server._schedule_followup_sync(st, 1)
        assert out["appointment"]["id"] == keep_id
        assert out["appointment_created"] is False
        same_day = _rows(
            st,
            "SELECT id FROM appointments WHERE status = 'upcoming'"
            " AND substr(scheduled_at, 1, 10) = '2027-01-17'",
        )
        assert len(same_day) == 1, same_day
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
def test_round197_unprovable_single_source_cannot_fill_global_budget(
    monkeypatch, tmp_path
):
    token = "round197-token-0123456789abcdef"
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", token)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    monkeypatch.delenv("MEDIX_PROXY_SINGLE_HOP", raising=False)
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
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
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)
    api_server._known_token_proofs.clear()
    store = _store(tmp_path, "r6")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 56211),
    )
    try:
        codes = [
            client.get(
                "/api/sessions",
                headers={
                    "X-Medix-Token": "bad-guess",
                    "X-Forwarded-For": "198.51.100.7",
                },
            ).status_code
            for _ in range(60)
        ]
        assert set(codes) <= {401, 429}, codes
        blocked, _ = api_server.auth_failure_limiter_ipv6_global.is_blocked(
            "ipv6"
        )
        assert blocked is False
        response = client.get(
            "/api/auth/verify",
            headers={
                "X-Medix-Token": token,
                "X-Forwarded-For": "198.51.100.7",
            },
        )
        assert response.status_code == 200, response.text
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        store.close()


# ---------------------------------------------------------------- [7]
def test_round197_service_worker_shell_whitelist_blocks_encoded_api():
    sw = (WEB / "sw.js").read_text(encoding="utf-8")
    assert "function decodeShellPath(pathname)" in sw
    assert "decodeURIComponent(decoded)" in sw
    assert "SHELL_PATHS.has(shellPath)" in sw
    fetch = sw[sw.index("addEventListener('fetch'"):]
    assert fetch.index("shellPath.startsWith('/api/')") < fetch.index(
        "cache.put(request"
    )
    assert fetch.index("SHELL_PATHS.has(shellPath)") < fetch.index(
        "cache.put(request"
    )


# ---------------------------------------------------------------- [8][10]
@pytest.mark.parametrize(
    "text",
    [
        "请问胸痛现在是什么情况需要就医吗",
        "请问一下胸痛不知道什么情况需要就医吗",
        "请问胸痛现在是什么情况怎么办",
    ],
)
def test_round197_polite_patient_state_question_keeps_red_flag(text):
    assert "胸痛" in patient_complaint_text(text), text
    assert "胸痛" in _matches(text), text


def test_round197_science_prefix_still_drops_patient_state():
    assert patient_complaint_text("科普一下胸痛现在是什么情况需要就医吗") == ""
    assert _matches("科普一下胸痛现在是什么情况需要就医吗") == []


# ---------------------------------------------------------------- [9][16]
def test_round197_risk_answer_parseable_not_covered_by_newer_keyword(
    tmp_path,
):
    st = _store(tmp_path, "r9")
    try:
        st._now = lambda: "2026-01-06T08:00:00"
        st.save_profile("妈妈", {})
        st.save_exchange(
            "s1", "头晕", "目前属于高风险，建议立即就医。", profile="妈妈"
        )
        st._now = lambda: "2026-01-08T08:00:00"
        st.save_exchange(
            "s1", "追问", "如出现胸痛、呼吸困难请紧急就医。", profile="妈妈"
        )
        items = st.sessions_with_messages_between(
            "2026-01-01", "2026-01-12", profile="妈妈"
        )
        assert parse_risk_level(items[0].get("risk_text") or "") == "high"
        timeline = st.list_sessions_for_timeline(
            profile="妈妈", start="2026-01-01", end="2026-01-12",
            include_answer=True,
        )
        assert parse_risk_level(
            timeline[0].get("risk_text") or ""
        ) == "high"
    finally:
        st.close()


def test_round197_risk_prefilter_covers_parse_variants(tmp_path):
    st = _store(tmp_path, "r16")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {})
        variants = {
            "s1": "综合评估风险为高，建议立即就医。",
            "s2": "目前属于高 危，建议立即就医。",
            "s3": "目前属于高​危，建议立即就医。",
            "s4": "风险等级高低需要结合后续检查判断，建议观察。",
        }
        for idx, (sid, answer) in enumerate(variants.items()):
            st._now = lambda idx=idx: f"2026-01-0{idx + 1}T08:00:00"
            st.save_exchange(sid, "头晕怎么办", answer, profile="妈妈")
        answers = st.recent_risk_answers(since_day="2026-01-01")
        by_session = {
            a["session_id"]: parse_risk_level(a["content"])
            for a in answers
        }
        assert by_session == {"s1": "high", "s2": "high", "s3": "high"}
        # 不可解析的宽关键词答复不会挤占候选或盖掉可解析分级
        # 让 s4 最新
        st._now = lambda: "2026-01-09T08:00:00"
        st.save_exchange(
            "s4", "追问", "风险等级高低需要结合后续检查判断，建议观察。",
            profile="妈妈",
        )
        answers = st.recent_risk_answers(since_day="2026-01-01")
        by_session = {
            a["session_id"]: parse_risk_level(a["content"])
            for a in answers
        }
        assert "s4" not in by_session
        assert by_session["s1"] == "high"
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_round197_same_source_raw_drift_reimport_claims_edited_row(
    tmp_path,
):
    src = _store(tmp_path, "r11_src")
    tgt = _store(tmp_path, "r11_tgt")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_allergy("A", "花生", reaction="肿胀", noted_at="2026-01-02")
        b0 = src.export_data()
        src.delete_allergy(1)
        assert src.import_data(copy.deepcopy(b0))["allergies"] == 1
        new_id = _rows(src, "SELECT id FROM allergies")[0]["id"]
        assert new_id != 1
        b1 = src.export_data()
        assert tgt.import_data(copy.deepcopy(b0))["allergies"] == 1
        assert tgt.import_data(copy.deepcopy(b1))["allergies"] == 0
        tgt._now = lambda: "2026-01-03T08:00:00"
        tgt.update_allergy(
            1, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert tgt.import_data(copy.deepcopy(b1))["allergies"] == 0
        rows = _rows(tgt, "SELECT profile, substance FROM allergies")
        assert rows == [{"profile": "C", "substance": "花生酱"}]
        # 旧备份仍可幂等认领同一行
        assert tgt.import_data(copy.deepcopy(b0))["allergies"] == 0
    finally:
        src.close()
        tgt.close()


# ---------------------------------------------------------------- [12]
def test_round197_multi_source_same_source_raw_drift_claims_edited_row(
    tmp_path,
):
    sa = _store(tmp_path, "r12_a")
    sb = _store(tmp_path, "r12_b")
    tgt = _store(tmp_path, "r12_t")
    try:
        sa._now = lambda: "2026-01-01T08:00:00"
        sa.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        a0 = sa.export_data()
        sa.delete_allergy(1)
        assert sa.import_data(copy.deepcopy(a0))["allergies"] == 1
        a1 = sa.export_data()
        sb._now = lambda: "2026-01-01T08:00:00"
        sb.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        bb = sb.export_data()
        assert tgt.import_data(copy.deepcopy(bb))["allergies"] == 1
        assert tgt.import_data(copy.deepcopy(a0))["allergies"] == 0
        assert tgt.import_data(copy.deepcopy(a1))["allergies"] == 0
        tgt._now = lambda: "2026-01-03T08:00:00"
        tgt.update_allergy(
            1, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert tgt.import_data(copy.deepcopy(a1))["allergies"] == 0
        rows = _rows(tgt, "SELECT profile, substance FROM allergies")
        assert rows == [{"profile": "C", "substance": "花生酱"}]
        assert tgt.import_data(copy.deepcopy(a0))["allergies"] == 0
    finally:
        sa.close()
        sb.close()
        tgt.close()


# ---------------------------------------------------------------- [13][21]
@pytest.mark.parametrize("variant", ["tomb", "cancel"])
def test_round197_shortened_appointment_title_blocks_old_reminder(
    tmp_path, variant
):
    st = _store(tmp_path, f"r13_{variant}")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压（调整）", scheduled_at="2027-01-17T09:00"
        )
        aid = int(appt["id"])
        rem = st.add_reminder(
            "复诊：高血压（调整）", "2027-01-16",
            note="复诊 2027-01-17 内科 张医生",
            profile="妈妈", appointment_id=aid,
        )
        rid = int(rem["id"])
        if variant == "tomb":
            st.delete_reminder(rid)
            st.update_appointment_partial(aid, title="复诊：高血压")
        else:
            st.update_appointment_partial(aid, status="cancelled")
            st.update_appointment_partial(aid, title="复诊：高血压")
        result = st.import_data({"reminders": [{
            "id": 1, "title": "复诊：高血压（调整）",
            "due_at": "2027-01-16", "session_id": "", "profile": "妈妈",
            "note": "复诊 2027-01-17 内科 张医生", "advance_days": 0,
            "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid, "done": 0,
        }]})
        assert result["reminders"] == 0, result
    finally:
        st.close()


@pytest.mark.parametrize("variant", ["tomb", "cancel"])
def test_round197_renamed_appt_rewritten_note_blocks_old_reminder(
    tmp_path, variant
):
    st = _store(tmp_path, f"r21_{variant}")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00"
        )
        aid = int(appt["id"])
        rem = st.add_reminder(
            "复诊：高血压", "2026-06-19", note="复诊 2026-06-20",
            profile="妈妈", appointment_id=aid,
        )
        rid = int(rem["id"])
        st.update_reminder(rid, note="手机提醒")
        if variant == "tomb":
            st.update_appointment_partial(aid, title="复诊：高血压（调整）")
            st.delete_reminder(rid)
        else:
            st.update_appointment_partial(aid, status="cancelled")
            st.update_appointment_partial(aid, title="复诊：高血压（调整）")
        result = st.import_data({"reminders": [{
            "id": 1, "title": "复诊：高血压", "due_at": "2026-06-19",
            "session_id": "", "profile": "妈妈", "note": "手机提醒",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid, "done": 0,
        }]})
        assert result["reminders"] == 0, result
        assert st.list_reminders(False, "妈妈") == []
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_round197_reopen_keeps_tombstone_when_detached(monkeypatch, tmp_path):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    st = _store(tmp_path, "r14")
    st.save_profile("妈妈", {})
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    client = TestClient(api_server.app)
    try:
        today = datetime.now().date()
        d = str(today + timedelta(days=30))
        visit = client.post("/api/visits", json={
            "profile": "妈妈",
            "visit_date": str(today - timedelta(days=1)),
            "diagnosis": "高血压", "next_followup_date": d,
        }).json()
        vid = visit.get("id") or (visit.get("visit") or {}).get("id")
        out1 = client.post(f"/api/visits/{vid}/schedule-followup").json()
        aid = out1["appointment"]["id"]
        rid = out1["reminder"]["id"]
        assert client.post(f"/api/reminders/{rid}/complete").status_code == 200
        out2 = client.post(f"/api/visits/{vid}/schedule-followup").json()
        r2 = out2["reminder"]["id"]
        assert r2 != rid
        manual = client.post("/api/reminders", json={
            "title": "带医保卡",
            "due_at": str(today + timedelta(days=29)),
            "note": "带医保卡", "profile": "妈妈", "appointment_id": aid,
        })
        assert manual.status_code == 200
        assert client.delete(f"/api/reminders/{r2}").status_code == 200
        before = st.get_app_state(f"reminder_deleted_{aid}")
        assert before
        assert client.post(f"/api/reminders/{rid}/reopen").status_code == 200
        assert st.get_app_state(f"reminder_deleted_{aid}") == before
        pending = [
            r for r in st.list_reminders(False, "妈妈") if not r["done"]
        ]
        reopened = next(r for r in pending if int(r["id"]) == int(rid))
        assert int(reopened.get("appointment_id") or 0) == 0
        out3 = client.post(f"/api/visits/{vid}/schedule-followup").json()
        assert out3.get("reminder_created") is False, out3
    finally:
        client.close()
        st.close()


# ---------------------------------------------------------------- [17]
def test_round197_profile_cache_refresh_reconciles_active_profile():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "function reconcileActiveProfileAfterCacheRefresh(" in app_js
    fetch = app_js[app_js.index("async function fetchUsedProfileNames()"):]
    fetch = fetch[:fetch.index("async function refreshHistoryProfileOptions")]
    assert "reconcileActiveProfileAfterCacheRefresh(" in fetch
    assert "previousProfilesCache" in fetch
    helper_start = app_js.index(
        "function reconcileActiveProfileAfterCacheRefresh("
    )
    helper = app_js[helper_start:helper_start + 2200]
    assert "previous.created_at" in helper
    assert "applyPatientContext({})" in helper
    assert "markContextCleared()" in helper
    assert "detachSessionForProfileChange()" in helper
    assert "所选档案已不存在" in helper
    assert "所选档案已重新创建" in helper


# ---------------------------------------------------------------- [18]
def test_round197_hidden_overflow_bound_to_slot_signature():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "function draftOverflowSlotSignature(" in app_js
    assert "function draftOverflowHiddenStillActive(" in app_js
    assert "draftOverflowHiddenSignature = draftOverflowSlotSignature(" in app_js
    save_start = app_js.index("function saveDraft() {")
    save = app_js[save_start:save_start + 6000]
    assert "draftOverflowHiddenStillActive()" in save
    load_start = app_js.index("function loadDraft() {")
    load = app_js[load_start:load_start + 8000]
    assert load.count("draftOverflowHiddenSignature = draftOverflowSlotSignature(") >= 2
    assert "draftOverflowHiddenSignature = '';" in load


# ---------------------------------------------------------------- [19]
def test_round197_import_fractional_future_message_time_filtered(tmp_path):
    st = _store(tmp_path, "r19")
    try:
        payload = {
            "profiles": [{"name": "小明", "context": {"age": "30", "sex": "男"}}],
            "sessions": [{
                "id": "s1", "profile": "小明", "title": "秘密",
                "created_at": "2026-01-01T00:00:00",
                "updated_at": "2026-01-01T00:00:00",
                "messages": [
                    {"role": "user", "content": "删除前秘密症状",
                     "created_at": "9999-12-31T23:59:59.999"},
                    {"role": "assistant", "content": "删除前回答",
                     "created_at": "9999-12-31T23:59:59.999"},
                ],
            }],
        }
        assert st.import_data(payload)["imported"] == 1
        times = [r["created_at"] for r in _rows(
            st, "SELECT created_at FROM messages"
        )]
        assert times == ["9999-12-31T23:59:59", "9999-12-31T23:59:59"]
        assert st.delete_profile("小明") is True
        cutoff = st.deleted_profile_restore_cutoff("s1")
        assert all(t < cutoff for t in times), (times, cutoff)
    finally:
        st.close()


def test_round197_import_forged_early_deleted_live_at_fails_closed(
    tmp_path,
):
    st = _store(tmp_path, "r19b")
    try:
        payload = {
            "profiles": [{"name": "小明", "context": {"age": "30", "sex": "男"}}],
            "sessions": [{
                "id": "s2", "profile": "", "title": "旧",
                "created_at": "2026-01-01T00:00:00",
                "updated_at": "2026-01-01T10:00:00",
                "tags": ["__deleted_profile__", "__deleted_live__"],
                "deleted_live_at": "0001-01-01T00:00:00",
                "messages": [{
                    "role": "assistant", "content": "旧消息",
                    "created_at": "2026-01-01T10:00:00",
                }],
            }],
        }
        assert st.import_data(payload)["imported"] == 1
        cutoff = st.deleted_profile_message_cutoff("s2")
        assert cutoff > "2026-01-01T10:00:00", cutoff
    finally:
        st.close()


def test_round197_import_legit_deleted_live_at_preserved(tmp_path):
    st = _store(tmp_path, "r19c")
    try:
        payload = {
            "profiles": [{"name": "妈妈", "context": {"age": "50"}}],
            "sessions": [{
                "id": "s3", "profile": "", "title": "旧",
                "created_at": "2026-01-01T08:00:00",
                "updated_at": "2026-01-02T08:00:00",
                "tags": ["__deleted_profile__", "__deleted_live__"],
                "deleted_live_at": "2026-01-02T08:00:00",
                "messages": [
                    {"role": "assistant", "content": "旧",
                     "created_at": "2026-01-01T08:00:00"},
                    {"role": "assistant", "content": "新",
                     "created_at": "2026-01-02T08:00:00"},
                ],
            }],
        }
        assert st.import_data(payload)["imported"] == 1
        assert st.get_app_state("deleted_live_at:s3") == "2026-01-02T08:00:00"
        assert st.deleted_profile_message_cutoff("s3") == "2026-01-02T08:00:00"
    finally:
        st.close()


# ---------------------------------------------------------------- [20]
def test_round197_session_id_redacted_from_audit_and_access_logs(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    st = _store(tmp_path, "r20")
    st.save_exchange("张三-抑郁", "最近失眠", "建议就诊")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    client = TestClient(api_server.app)
    try:
        assert client.delete("/api/sessions/张三-抑郁").status_code == 200
        actions = client.get("/api/audit").json()["actions"]
        assert actions and actions[0]["action"] == "session.delete"
        assert "张三" not in str(actions)
        assert actions[0]["target"].startswith("session:")
        archive = client.get("/api/audit/export.csv").text
        assert "张三" not in archive
    finally:
        client.close()
        st.close()
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "DELETE",
         "/api/sessions/%E5%BC%A0%E4%B8%89-%E6%8A%91%E9%83%81", "1.1", 200),
        None,
    )
    assert _AccessLogQueryFilter().filter(record) is True
    message = record.getMessage()
    assert "%E5%BC%A0" not in message
    assert "/api/sessions/<redacted>" in message
    summary_src = (
        ROOT / "memory" / "session_summary.py"
    ).read_text(encoding="utf-8")
    assert "Deleted session summary: {session_id}" not in summary_src
    assert "Saved session summary: {summary.session_id}" not in summary_src


# ---------------------------------------------------------------- [22]
@pytest.mark.parametrize(
    "text",
    [
        "一边等结果一边腿发软",
        "一边看复查结果一边腿发软",
        "一边看CT结果一边腿发软",
        "一边看检查结果一边腿发软",
    ],
)
def test_round197_result_noun_phrase_not_stroke_new_event(text):
    assert "单侧肢体无力" not in _matches(text), text


def test_round197_result_as_clause_connector_still_new_event():
    assert "单侧肢体无力" in _matches("一边吃饭，结果一边手发麻")


# ---------------------------------------------------------------- [23]
def test_round197_ipv6_prefix_compare_gate_slot_cap(monkeypatch):
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)
    api_server._auth_compare_gates.clear()

    async def scenario():
        key = "ip:2001:db8:197::/64"
        first = await api_server._auth_compare_enter(
            key, source="2001:db8:197::1"
        )
        assert first is not None
        tasks = [
            asyncio.create_task(
                api_server._auth_compare_enter(
                    key, source="2001:db8:197::1"
                )
            )
            for _ in range(31)
        ]
        await asyncio.sleep(0)
        tasks += [
            asyncio.create_task(
                api_server._auth_compare_enter(
                    key, source="2001:db8:197::2"
                )
            )
            for _ in range(16)
        ]
        await asyncio.sleep(0)
        same_prefix_other = await api_server._auth_compare_enter(
            key, source="2001:db8:197::3"
        )
        assert same_prefix_other is None
        other_prefix = asyncio.create_task(
            api_server._auth_compare_enter(
                key, source="2001:db8:198::9"
            )
        )
        await asyncio.sleep(0)
        assert not other_prefix.done()
        for task in tasks + [other_prefix]:
            task.cancel()
        await asyncio.gather(*tasks, other_prefix, return_exceptions=True)
        api_server._auth_compare_exit(first)

    try:
        asyncio.run(scenario())
    finally:
        api_server._auth_compare_gates.clear()


# ---------------------------------------------------------------- [24]
def test_round197_home_glance_streak_shows_member_owner():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    block = app_js[app_js.index("const streakDays = Number("):]
    block = block[:1600]
    assert "weekly.streak.member" in block
    assert "连续记录 ${streakDays} 天" in block
    assert "未指定档案" in block


# ================================================================
# 四视角 diff 复核确认的回归（第197轮复核 [1]-[14]）
# ================================================================

# ---------------------------------------------------------------- 复核 [1]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续两天，今晚加重了",
        "无发热、胸痛，持续两天，今晚未缓解",
        "无发热、胸痛，持续两天，今夜加重了",
        "无发热、胸痛，持续两天，昨夜未缓解",
        "无发热、胸痛，持续两天，凌晨加重了",
        "无发热、胸痛，持续两天，今天早晨加重了",
        "无发热、胸痛，持续两天，傍晚加重了",
        "无发热、胸痛，持续两天，前两天加重了",
    ],
)
def test_round197_review_enum_time_words_complete(text):
    assert "胸痛" in _matches(text), text


# ---------------------------------------------------------------- 复核 [2]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了半年，前几天吃了点水果，头撞到门框了",
        "华法林停了半年，前几天吃了点阿司匹林，头撞到门框了",
        "华法林停了半年，前几天吃了饭，头撞到门框了",
        "华法林停了半年，前几天吃了点饭，头撞到门框了",
        "华法林停了半年，前几天吃了点感冒药，头撞到门框了",
    ],
)
def test_round197_review_restart_quantifier_object_not_self(text):
    assert _matches(text) == [], text


def test_round197_review_restart_quantifier_generic_drug_still_restart():
    text = "华法林停了半年，前几天吃了点药，头撞到门框了"
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- 复核 [3]
@pytest.mark.parametrize(
    "ts_fmt,old_ts,new_ts,live_ts",
    [
        (
            "space",
            "2026-01-01 08:00:00",
            "2026-01-02 08:00:00",
            "2026-01-02 08:00:00",
        ),
        (
            "tz",
            "2026-01-01T08:00:00+08:00",
            "2026-01-02T08:00:00+08:00",
            "2026-01-02T08:00:00+08:00",
        ),
        ("date", "2026-01-01", "2026-01-02", "2026-01-02"),
    ],
)
def test_round197_review_import_time_formats_consistent(
    tmp_path, ts_fmt, old_ts, new_ts, live_ts
):
    st = _store(tmp_path, f"r3_{ts_fmt}")
    try:
        payload = {
            "sessions": [{
                "id": "s1", "profile": "", "title": "旧标题",
                "created_at": old_ts, "updated_at": new_ts,
                "tags": ["__deleted_profile__", "__deleted_live__"],
                "deleted_live_at": live_ts,
                "messages": [
                    {"role": "user", "content": "旧问题", "created_at": old_ts},
                    {"role": "assistant", "content": "旧回答", "created_at": old_ts},
                    {"role": "user", "content": "续聊新问", "created_at": new_ts},
                    {"role": "assistant", "content": "续聊新答", "created_at": new_ts},
                ],
            }],
        }
        assert st.import_data(payload)["imported"] == 1
        items = st.list_sessions(profile="")
        assert len(items) == 1
        assert items[0]["message_count"] == 2, items
        assert items[0]["title"] != "旧标题", items
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [4]
def test_round197_review_short_session_delete_does_not_rewrite_others(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    st = _store(tmp_path, "r4")
    st.save_exchange("s", "短会话", "答")
    st.save_exchange("alice", "问题", "答")
    st.save_exchange("bob", "问题", "答")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    client = TestClient(api_server.app)
    try:
        assert client.patch(
            "/api/sessions/alice/archive", json={"archived": True}
        ).status_code == 200
        assert client.delete("/api/sessions/bob").status_code == 200
        before_actions = client.get("/api/audit").json()["actions"]
        alice_target = next(
            a["target"] for a in before_actions
            if a["action"] == "session.archive"
        )
        bob_target = next(
            a["target"] for a in before_actions
            if a["action"] == "session.delete"
        )
        assert alice_target == api_server._session_audit_key("alice")
        assert bob_target == api_server._session_audit_key("bob")
        assert client.delete("/api/sessions/s").status_code == 200
        after_actions = client.get("/api/audit").json()["actions"]
        assert any(
            a["action"] == "session.archive" and a["target"] == alice_target
            for a in after_actions
        ), after_actions
        assert any(
            a["action"] == "session.delete" and a["target"] == bob_target
            for a in after_actions
        ), after_actions
    finally:
        client.close()
        st.close()


# ---------------------------------------------------------------- 复核 [5]
def test_round197_review_profile_rename_not_treated_as_deleted():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "async function resolveRenamedProfileForReconcile(" in app_js
    assert "/api/profiles/resolve?name=" in app_js
    helper = app_js[app_js.index(
        "async function reconcileActiveProfileAfterCacheRefresh("
    ):]
    helper = helper[:helper.index("let profilesRefreshSeq")]
    resolve_pos = helper.index("resolveRenamedProfileForReconcile")
    missing_pos = helper.index("所选档案已不存在")
    assert resolve_pos < missing_pos
    assert "updateDraftProfile(currentName, renamedTo)" in helper
    assert "setActiveProfile(renamedTo)" in helper
    assert "markContextCleared" not in helper[:resolve_pos]


# ---------------------------------------------------------------- 复核 [6]
def test_round197_review_hidden_overflow_preserved_on_app_rewrite():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    sig_start = app_js.index("function draftOverflowSlotSignature(")
    sig_block = app_js[sig_start:sig_start + 420]
    assert "${overflow.text}" in sig_block
    assert "overflow.profile" not in sig_block
    append_start = app_js.index("function appendDraftOverflow(")
    append_block = app_js[append_start:append_start + 2600]
    assert "hiddenActiveBefore" in append_block
    assert "draftOverflowHiddenSignature = draftOverflowSlotSignature(" in append_block
    restore_start = app_js.index("function restoreDeletedDraftTexts(")
    restore_block = app_js[restore_start:restore_start + 5200]
    assert "hiddenActiveBefore" in restore_block


# ---------------------------------------------------------------- 复核 [7]
@pytest.mark.parametrize(
    "text",
    [
        "一边等结果结果一边腿发软",
        "一边看结果结果一边手发麻",
        "一边等检查结果结果一边腿发软",
    ],
)
def test_round197_review_consecutive_result_as_connector(text):
    assert "单侧肢体无力" in _matches(text), text


def test_round197_review_doctor_said_result_is_noun():
    assert _matches("一边听医生说结果一边腿发软") == []


# ---------------------------------------------------------------- 复核 [8]
@pytest.mark.parametrize(
    "text,ctx",
    [
        ("剖宫产10天，给宝宝擦屁股有点红", {}),
        ("顺产2周，给宝宝擦屁股有点红", {}),
        ("坐月子，宝宝纸尿裤上有点粉色", {}),
        ("给宝宝擦屁股有点红", {"history": "剖宫产10天"}),
    ],
)
def test_round197_review_baby_care_red_not_postpartum_bleeding(text, ctx):
    assert "孕产期出血" not in _matches(text, ctx), (text, ctx)


def test_round197_review_mother_own_discharge_still_positive():
    assert "孕产期出血" in _matches("剖宫产10天，给宝宝喂奶时内裤上有点粉色")
    assert "孕产期出血" in _matches("剖宫产术后10天，内裤上有点粉色")


# ---------------------------------------------------------------- 复核 [9]
@pytest.mark.parametrize("variant", ["tomb", "cancel"])
def test_round197_review_manual_suffixed_title_not_swallowed(
    tmp_path, variant
):
    st = _store(tmp_path, f"r9_{variant}")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-16T09:00"
        )
        aid = int(appt["id"])
        if variant == "tomb":
            rem = st.add_reminder(
                "复诊：高血压", "2027-01-15", note="复诊 2027-01-16",
                profile="妈妈", appointment_id=aid,
            )
            st.delete_reminder(int(rem["id"]))
        else:
            st.update_appointment_partial(aid, status="cancelled")
        result = st.import_data({"reminders": [{
            "id": 77, "title": "复诊：高血压 带医保卡",
            "due_at": "2027-01-15", "profile": "妈妈",
            "note": "复诊当天带医保卡", "appointment_id": aid, "done": 0,
        }]})
        assert result["reminders"] == 1, result
        pending = st.list_reminders(False, "妈妈")
        assert [r["title"] for r in pending] == ["复诊：高血压 带医保卡"]
        assert int(pending[0].get("appointment_id") or 0) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [10]
def test_round197_review_tags_redaction_and_bulk_cleanup(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    st = _store(tmp_path, "r10")
    st.save_exchange("s1", "问题", "回答")
    st.save_exchange("张三-抑郁", "问题", "回答")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    client = TestClient(api_server.app)
    try:
        assert client.patch(
            "/api/sessions/s1/tags", json={"tags": ["化疗"]}
        ).status_code == 200
        assert client.patch(
            "/api/sessions/s1/tags", json={"tags": ["随访"]}
        ).status_code == 200
        tag_rows = [
            a for a in client.get("/api/audit").json()["actions"]
            if a["action"] == "session.tags"
        ]
        assert any(a["detail"] == "tags=redacted" for a in tag_rows), tag_rows
        # 旧版明文归档目标在批量删除时被精确替换为带盐摘要
        st.log_action("session.archive", "张三-抑郁", "old")
        result = client.post(
            "/api/bulk/sessions/delete", json={"ids": ["张三-抑郁"]}
        )
        assert result.status_code == 200
        actions = client.get("/api/audit").json()["actions"]
        assert not any(
            a["target"] == "张三-抑郁" for a in actions
        ), actions
    finally:
        client.close()
        st.close()


# ---------------------------------------------------------------- 复核 [11]
def test_round197_review_profile_refresh_generation_guard():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    block = app_js[app_js.index("async function fetchUsedProfileNames()"):]
    block = block[:block.index("async function refreshHistoryProfileOptions")]
    assert "const requestSeq = ++profilesRefreshSeq;" in block
    seq_pos = block.index("const requestSeq = ++profilesRefreshSeq;")
    prev_pos = block.index("const previousProfilesCache = profilesCache;")
    await_pos = block.index("await Promise.all(")
    assert seq_pos < await_pos and prev_pos < await_pos
    assert "requestSeq === profilesRefreshSeq" in block


# ---------------------------------------------------------------- 复核 [12]
def test_round197_review_profile_baseline_persisted_for_reload():
    app_js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "const PROFILE_BASELINE_KEY = 'medix.profileBaseline';" in app_js
    assert "function readProfileBaseline()" in app_js
    assert "function writeProfileBaseline(" in app_js
    set_active = app_js[app_js.index("function setActiveProfile(name)"):]
    set_active = set_active[:1800]
    assert "writeProfileBaseline(" in set_active
    refresh = app_js[app_js.index("function refreshProfileOptions("):]
    refresh = refresh[:3600]
    assert "readProfileBaseline()" in refresh
    assert "所选档案已重新创建" in refresh


# ---------------------------------------------------------------- 复核 [13]
def test_round197_review_access_log_keeps_fixed_session_endpoints():
    filt = _AccessLogQueryFilter()
    for path in ("/api/sessions/import", "/api/sessions/export",
                 "/api/sessions/export.csv"):
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, "", 0,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "POST", path, "1.1", 200), None,
        )
        filt.filter(record)
        assert path in record.getMessage(), record.getMessage()
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "DELETE", "/api/sessions/张三/tags", "1.1", 200),
        None,
    )
    filt.filter(record)
    assert "/api/sessions/<redacted>/tags" in record.getMessage()


# ---------------------------------------------------------------- 复核 [14]
def test_round197_review_summary_log_uses_loguru_format():
    src = (
        ROOT / "memory" / "session_summary.py"
    ).read_text(encoding="utf-8")
    assert "Deleted session summary: {}" in src
    assert "Saved session summary: {}" in src
    assert "session summary: %s" not in src
