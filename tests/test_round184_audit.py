# -*- coding: utf-8 -*-
"""第一百八十四轮审查修复的回归测试。"""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.ratelimit import SlidingWindowLimiter
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:00:00"
T0 = "2026-05-01T08:00:00"
TOKEN = "r184-secret-token-0123456789"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx=None):
    result = check_medication_safety(text, ctx or {})
    return [a.get("title") for a in result.get("alerts") or []]


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def _func_slice(source, start_marker):
    start = source.index(start_marker)
    depth = 0
    started = False
    for index in range(start, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
            started = True
        elif char == "}":
            depth -= 1
            if started and depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"函数未闭合：{start_marker}")


def _rows(store, sql, params=()):
    return [dict(r) for r in store._conn.execute(sql, params).fetchall()]


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False)
    store = SessionStore(str(tmp_path / "round184.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text,symptom",
    [
        ("胸痛是什么病，会不会心梗", "胸痛"),
        ("胸痛是什么病，会心梗吗", "胸痛"),
        ("咯血是什么病，会不会肺癌", "咯血"),
        ("抽搐是什么病，会不会癫痫", "抽搐"),
        ("呼吸困难是什么病，会不会心衰", "呼吸困难"),
    ],
)
def test_definition_question_followed_by_bare_worry(text, symptom):
    # 第184轮 [1]：定义问句后的裸「会不会+危急诊断」保留主诉
    assert symptom in _matches(text), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text,label",
    [
        ("胸部疼痛会心梗吗", "胸痛"),
        ("胸前区疼痛会心梗吗", "胸痛"),
        ("心前区疼痛会心梗吗", "胸痛"),
        ("胸疼会心梗吗", "胸痛"),
        ("心口疼会心梗吗", "胸痛"),
        ("意识不清会脑出血吗", "意识改变"),
        ("说话不清会中风吗", "言语不清"),
        ("口角歪斜会脑梗吗", "口角歪斜"),
        ("半身不遂会脑梗吗", "单侧肢体无力"),
        ("偏瘫会中风吗", "单侧肢体无力"),
    ],
)
def test_symptom_worry_subject_synonyms(text, label):
    # 第184轮 [2]：担忧问句的症状主语同义表与 RED_FLAG_PHRASES 对齐
    assert label in _matches(text), text
    assert _matches("高血压会脑出血吗") == []


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "我停了华法林，两天了，能吃布洛芬吗",
        "华法林停了，两天了，能吃布洛芬吗",
        "I stopped taking warfarin, two days ago. Can I take ibuprofen?",
        "I stopped warfarin, yesterday. Can I take ibuprofen?",
    ],
)
def test_recent_stop_across_comma(text):
    # 第184轮 [3]：停药动词与近期时长被逗号隔开仍按近期停药处理
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [4]
def test_claim_rejection_falls_through_not_duplicate(tmp_path):
    # 第184轮 [4]：单候选漂移分支 _claim 被拒后不能直接返回 None 补插
    src = _store(tmp_path, "s4src")
    try:
        src._now = lambda: T0
        src.save_profile("爸爸", {})
        src.add_reminder("B", "2026-12-08", note="n2", profile="爸爸")
        src._now = lambda: T
        src.add_reminder("复查", "2026-12-09", note="n1", profile="爸爸")
        src.add_reminder("复查", "2026-12-09", note="n2", profile="爸爸")
        src.complete_reminder(3)
        backup = src.export_data()
    finally:
        src.close()
    dst = _store(tmp_path, "s4dst")
    try:
        dst._now = lambda: T
        assert dst.import_data(backup)["reminders"] == 3
        dst._now = lambda: T2
        dst.update_reminder(2, due_at="2026-12-08", advance_days=1)
        dst.update_reminder(3, note="n3")
        dst.reopen_reminder(3)
        counts = [dst.import_data(backup)["reminders"] for _ in range(3)]
        assert counts == [1, 0, 0], counts
        assert len(_rows(dst, "SELECT id FROM reminders")) == 4
    finally:
        dst.close()


# ---------------------------------------------------------------- [5][6]
def test_family_overview_attention_uses_30_day_window(client_and_store):
    # 第184轮 [5][6]：8–30 天前的危急化验/重度症状进入家庭关注，
    # 未指定档案成员不再先加入名单再被 7 天窗口过滤
    client, _store_obj = client_and_store
    d10 = (
        (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        + "T09:00:00"
    )
    client.post("/api/lab-results", json={
        "profile": "", "item": "血钾", "value": 6.8,
        "unit": "mmol/L", "tested_at": d10,
    })
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    unassigned = [
        item for item in data["profiles"] if item["name"] == ""
    ]
    assert unassigned, data["profiles"]
    assert unassigned[0]["attention"]["level"] == "danger"

    client.post("/api/profiles", json={
        "name": "妈妈", "context": {"sex": "女"},
    })
    client.post("/api/lab-results", json={
        "profile": "妈妈", "item": "血钾", "value": 6.8,
        "unit": "mmol/L", "tested_at": d10,
    })
    client.post("/api/symptoms", json={
        "profile": "妈妈", "symptom": "胸痛", "severity": 9,
        "recorded_at": d10,
    })
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        item for item in data["profiles"] if item["name"] == "妈妈"
    )
    assert mom["attention"]["level"] == "danger"
    assert mom["labs"]["count"] == 0

    d100 = (
        (datetime.now() - timedelta(days=100)).strftime("%Y-%m-%d")
        + "T09:00:00"
    )
    client.post("/api/profiles", json={
        "name": "爸爸", "context": {"sex": "男"},
    })
    client.post("/api/lab-results", json={
        "profile": "爸爸", "item": "LDL", "value": 4.9,
        "ref_high": 3.4, "tested_at": d100,
    })
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    dad = next(
        item for item in data["profiles"] if item["name"] == "爸爸"
    )
    assert dad["attention"]["level"] == "ok"


# ---------------------------------------------------------------- [7]
def test_rename_save_guard_against_inflight_open_session():
    # 第184轮 [7]：改名/保存与在途 openSession 竞态按会话 id 识别接管
    source = _app_js()
    rename_func = _func_slice(
        source, "async function renamePatientProfile("
    )
    assert "const opSession = sessionId;" in rename_func
    assert (
        "String(sessionId || '') !== String(opSession || '')"
        in rename_func
    )
    save_func = _func_slice(source, "async function savePatientProfile(")
    assert "const opSession = sessionId;" in save_func
    assert (
        "String(sessionId || '') !== String(opSession || '')" in save_func
    )
    refresh = _func_slice(source, "function refreshProfileOptions(")
    assert "String(renamedSession || '') === String(sessionId || '')" in refresh
    assert "let pendingRenamedProfileSession = '';" in source


# ---------------------------------------------------------------- [8]
def test_recreated_profile_does_not_inherit_deleted_patient_data(
    client_and_store,
):
    # 第184轮 [8]：删除档案后重建同名档案，旧患者健康数据归档隔离
    client, store = client_and_store
    store.save_profile("小明", {"age": "70", "sex": "男"})
    store.add_condition("小明", "高血压", status="active")
    store.add_medication(
        "小明", "华法林", "3 mg", frequency="每日一次",
    )
    resp = client.get(
        "/api/health/dossier.md", params={"profile": "小明"}
    )
    assert resp.status_code == 200
    assert "高血压" in resp.text

    assert client.delete("/api/profiles/小明").status_code == 200
    assert client.post("/api/profiles", json={
        "name": "小明", "context": {"age": "20", "sex": "女"},
    }).status_code == 200
    new_dossier = client.get(
        "/api/health/dossier.md", params={"profile": "小明"}
    )
    assert new_dossier.status_code == 200
    assert "高血压" not in new_dossier.text
    assert "华法林" not in new_dossier.text
    archived = client.get(
        "/api/health/dossier.md",
        params={"profile": "小明（已删除）"},
    )
    assert archived.status_code == 200
    assert "高血压" in archived.text
    used = store.list_used_profile_names()
    assert "小明（已删除）" in used
    assert store.profile_rebinding_blocked("小明") is False


# ---------------------------------------------------------------- [9]
def test_terminal_conflict_with_edited_local_medication(tmp_path):
    # 第184轮 [9]：本地已编辑的存活行不能绕过终态列冲突守卫吞掉备份
    src = _store(tmp_path, "s9src")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.save_profile("P", {})
        src.add_medication(
            "P", "阿司匹林", "100mg", frequency="每日1次",
            started_at="2026-01-01",
        )
        base_med = dict(src.export_data()["medications"][0])
    finally:
        src.close()
    st = _store(tmp_path, "s9dst")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("P", {})
        st.add_medication(
            "P", "阿司匹林", "100mg", frequency="每日1次",
            started_at="2026-01-01",
        )
        st._now = lambda: "2026-05-02T09:00:00"
        st.update_medication(
            1, active=0, stopped_at="2026-04-20", stop_reason="疗程结束",
        )
        backup_row = dict(base_med)
        backup_row.update({
            "id": 2, "profile": "P", "active": 0,
            "stopped_at": "2026-05-01", "stop_reason": "副作用",
            "created_at": "2026-01-01T08:00:00",
            "updated_at": "2026-01-01T08:00:00",
        })
        result = st.import_data({
            "source_id": "other-old-device-source",
            "medications": [backup_row],
        })
        assert result["medications"] == 1
        rows = _rows(st, "SELECT stop_reason FROM medications ORDER BY id")
        assert sorted(row["stop_reason"] for row in rows) == [
            "副作用", "疗程结束",
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    "text",
    [
        "My father takes warfarin and so do I. Can I take ibuprofen?",
        "My father is on warfarin and so am I. Can I take ibuprofen?",
        "My father takes warfarin and me too. Can I take ibuprofen?",
        "我和我爸一样吃华法林，能吃布洛芬吗",
        "我和我爸同样吃华法林，能吃布洛芬吗",
        "我跟爸一样吃华法林，能吃布洛芬吗",
    ],
)
def test_parallel_family_same_medication_continuation(text):
    # 第184轮 [10]：一样/同样、so do I / me too 同分句续用
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [11]
def test_no_id_visit_reimport_after_alias_remap_idempotent(tmp_path):
    # 第184轮 [11]：改名后重导无 id 就诊记录仍能凭来源侧车认领
    st = _store(tmp_path, "s11")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {})
        st.add_visit_record(
            "妈妈", visit_date="2026-01-01", diagnosis="高血压",
        )
        vr = dict(st.export_data()["visit_records"][0])
        vr.pop("id", None)
    finally:
        st.close()
    dst = _store(tmp_path, "s11b")
    try:
        dst._now = lambda: "2026-01-01T08:00:00"
        dst.save_profile("妈妈", {})
        backup = {
            "visit_records": [vr],
            "exported_at": "2026-01-01T09:00:00",
        }
        assert dst.import_data(backup)["visit_records"] == 1
        dst._now = lambda: "2026-01-02T08:00:00"
        dst.rename_profile("妈妈", "母亲")
        dst._now = lambda: "2026-01-03T08:00:00"
        dst.update_visit_record_partial(1, diagnosis="糖尿病")
        assert dst.import_data(backup)["visit_records"] == 0
        rows = _rows(dst, "SELECT diagnosis FROM visit_records")
        assert [row["diagnosis"] for row in rows] == ["糖尿病"]
    finally:
        dst.close()


# ---------------------------------------------------------------- [12]
def test_soft_sibling_guard_sees_sibling_survivor(tmp_path):
    # 第184轮 [12]：兄弟备份行主键对齐的本地存活行必须计入
    T_ = T
    def rrow(**kw):
        d = {
            "profile": "爸爸", "title": "A", "note": "",
            "due_at": "2026-12-08", "advance_days": 1, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 0, "created_at": T_,
            "updated_at": T0,
        }
        d.update(kw)
        return d

    backup = {
        "source_id": "src12",
        "reminders": [
            rrow(profile="爸爸", title="A", note="n2",
                 due_at="2026-12-08", advance_days=1),
            rrow(id=1, profile="爸爸", title="A", note="",
                 due_at="2026-12-09", advance_days=1, done=1),
            rrow(id=2, profile="妈妈", title="复查", note="n1",
                 due_at="2026-12-08", advance_days=1),
            rrow(id=4, profile="爸爸", title="复查", note="n2",
                 due_at="2026-12-08", advance_days=0),
        ],
    }
    st = _store(tmp_path, "s12")
    try:
        st._now = lambda: T
        st.save_profile("爸爸", {})
        st.save_profile("妈妈", {})
        assert st.import_data(backup)["reminders"] == 4
        st._now = lambda: T2
        st.update_reminder(1, title="复查", note="")
        st.delete_reminder(2)
        st.update_reminder(3, title="C")
        st._now = lambda: "2026-06-01T10:00:00"
        counts = [st.import_data(backup)["reminders"] for _ in range(3)]
        assert counts == [1, 0, 0], counts
        assert len(_rows(st, "SELECT id FROM reminders")) == 4
    finally:
        st.close()


# ---------------------------------------------------------------- [13]
def test_completed_sync_cleans_unlinked_followup_reminder(tmp_path):
    # 第184轮 [13]：完成预约同步日期清 followup_reminder_id 前清理脱钩待办
    D = "2026-06-20"
    D2 = "2026-06-22"
    st = _store(tmp_path, "s13")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {
            "visit_records": [{
                "id": 1, "profile": "妈妈", "visit_date": "2026-05-01",
                "department": "内科", "doctor": "张", "diagnosis": "",
                "next_followup_date": D, "followup_appointment_id": 0,
                "followup_reminder_id": 1, "created_at": T,
                "updated_at": T,
            }],
            "appointments": [{
                "id": 1, "profile": "妈妈", "title": "复诊：高血压",
                "scheduled_at": D + "T09:00:00", "status": "cancelled",
                "owner_visit_id": 1, "note": "由就诊记录 #1 自动创建",
                "created_at": T, "updated_at": T,
            }],
            "reminders": [{
                "id": 1, "profile": "妈妈", "title": "复诊", "due_at": D,
                "note": "复诊 D 内科 张", "done": 0, "appointment_id": 0,
                "created_at": T, "updated_at": T,
            }],
        }
        imported = st.import_data(backup)
        assert imported["visit_records"] == 1
        assert imported["appointments"] == 1
        assert imported["reminders"] == 1
        appt = st.get_appointment(1)
        st._now = lambda: T2
        st.update_appointment(
            1, appt["profile"], appt["title"], appt.get("department", ""),
            appt.get("doctor", ""), appt.get("location", ""),
            D2 + "T09:00:00", "completed", appt["note"],
        )
        assert _rows(st, "SELECT id FROM reminders") == []
        visit = _rows(st, "SELECT * FROM visit_records")[0]
        assert str(visit["next_followup_date"])[:10] == D2
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_schedule_followup_skips_appointment_linked_elsewhere(
    client_and_store,
):
    # 第184轮 [14]：兜底复用候选不能选已被其它就诊链接的 owner=0 预约
    _client, st = client_and_store
    D = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
    past = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    st._now = lambda: T
    st.save_profile("妈妈", {})
    v1 = st.add_visit_record(
        "妈妈", visit_date=past, diagnosis="高血压",
        next_followup_date=D,
    )
    v2 = st.add_visit_record(
        "妈妈", visit_date=past, diagnosis="高血压",
        next_followup_date=D,
    )
    a1 = st.add_appointment(
        "妈妈", "复诊：高血压", scheduled_at=D + "T09:00:00",
        status="upcoming", note="由就诊记录 #1 自动创建",
        owner_visit_id=0,
    )
    st.set_visit_followup_links(int(v2["id"]), int(a1["id"]), 0)
    out = api_server._schedule_followup_sync(st, int(v1["id"]))
    assert int(out["appointment"]["id"]) != int(a1["id"])
    assert out.get("appointment_created") is True


# ---------------------------------------------------------------- [15]
def test_source_capped_loopback_still_blocks_after_budget(
    monkeypatch, client_and_store
):
    # 第184轮 [15]：单源封顶后总尝试预算用尽必须 429，不能无限比较
    _client0, store = client_and_store
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "none")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    monkeypatch.setattr(
        api_server, "auth_failure_limiter",
        SlidingWindowLimiter(10, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(100, window=300),
    )
    # 避免真实等待退避
    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(api_server, "_auth_sleep", _no_sleep)
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 56403),
    )
    try:
        codes = [
            client.get(
                "/api/sessions", headers={"X-Medix-Token": "guess"},
            ).status_code
            for _ in range(115)
        ]
        assert codes[:10] == [401] * 10, codes[:12]
        assert 429 in codes, codes[-5:]
        with api_server.auth_failure_limiter_loopback._lock:
            loop_hits = len(
                api_server.auth_failure_limiter_loopback._hits.get(
                    "ip:127.0.0.1", []
                )
            )
            total_hits = len(
                api_server.auth_failure_limiter_loopback._hits.get(
                    "shared-src-total:ip:127.0.0.1", []
                )
            )
        assert loop_hits <= 10, loop_hits
        assert total_hits >= 100, total_hits
        assert store.list_profiles() == []
    finally:
        api_server._known_token_proofs.clear()


# ---------------------------------------------------------------- [16]
def test_delete_race_preserves_opened_or_opening_session_profile():
    # 第184轮 [16][18]：删除等待期间完成/开始的 openSession 不被清场
    source = _app_js()
    func = _func_slice(source, "async function deletePatientProfile(")
    assert "const opSession = sessionId;" in func
    assert "const sessionChanged = (" in func
    assert "const openingOtherSession = Boolean(" in func
    assert "if (keepSelection === name) {" in func
    assert "if (openingOtherSession) {" in func
    assert "pendingDeletedProfileCleanup = name;" in func


# ---------------------------------------------------------------- [17]
def test_deeplink_restore_exemption_only_for_empty_profile():
    # 第184轮 [17]：提交快照有档案时深链补恢复不能静默丢弃档案
    source = _app_js()
    assert "clearedByDeepLinkRestore = deepLinkClearedForSend && !sendProfile;" in source


# ---------------------------------------------------------------- [18]
def test_delete_race_static_contract_preserved():
    # 第183轮静态契约仍保留，且第184轮分支在其后
    source = _app_js()
    func = _func_slice(source, "async function deletePatientProfile(")
    assert "if (profileSelectionSeq !== opSeq || openSessionSeq !== opNav) {" in func
    nav = func.index(
        "if (profileSelectionSeq !== opSeq || openSessionSeq !== opNav) {"
    )
    ses = func.index("if (sessionChanged) {")
    assert nav < ses


# ---------------------------------------------------------------- [19]
@pytest.mark.parametrize(
    "text",
    [
        "My father takes warfarin and I want to know whether he can "
        "take ibuprofen.",
        "My mother is allergic to penicillin and I want to know if she "
        "can take amoxicillin.",
    ],
)
def test_english_family_question_not_attributed_to_patient(text):
    # 第184轮 [19]：为家属发问的框架不把家属用药/过敏归到患者本人
    assert _alerts(text) == [], text


# ---------------------------------------------------------------- [20]
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，头盔擦破了",
        "吃华法林，头巾刮破了",
        "吃华法林，碰了一下头纱",
        "吃华法林，磕了一下头花",
        "吃华法林，擦伤了头发",
        "吃华法林，刮破了头绳",
    ],
)
def test_head_trauma_non_head_compounds_excluded(text):
    # 第184轮 [20]：头纱/头花/头巾/头盔等非头部复合词不算头部外伤
    assert "抗凝治疗期间头部外伤" not in _matches(
        text, {"medications": "华法林"}
    ), text


def test_real_head_trauma_still_alert():
    assert "抗凝治疗期间头部外伤" in _matches(
        "吃华法林，头撞破了", {"medications": "华法林"}
    )


# ---------------------------------------------------------------- [21]
def test_rename_profile_serialized_with_followup_lock():
    # 第184轮 [21]：改名与复诊排程/预约提醒写操作共用排程锁
    source = (ROOT / "api_server.py").read_text(encoding="utf-8")
    assert (
        "_with_visit_followup_lock,\n"
        "            get_session_store().rename_profile,"
    ) in source.replace("\r\n", "\n")


# ---------------------------------------------------------------- [22]
def test_ipv6_endpoint_rate_limit_has_prefix_budget(monkeypatch):
    # 第184轮 [22]：同一 /48 内轮换 /64 不能成倍获得端点限流额度
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_RATE_LIMIT", "3")
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False) if False else None
    old = api_server.chat_limiter
    old_env = api_server.os.environ.get("MEDIX_RATE_LIMIT")
    api_server.chat_limiter = SlidingWindowLimiter(3, window=60)
    api_server._known_token_proofs.clear()
    client_a = TestClient(
        api_server.app, base_url="http://[2001:db8:aa00:1::1]",
        client=("2001:db8:aa00:1::1", 50001),
    )
    client_b = TestClient(
        api_server.app, base_url="http://[2001:db8:aa00:2::1]",
        client=("2001:db8:aa00:2::1", 50002),
    )
    try:
        codes_a = [
            client_a.post(
                "/api/chat", json={"message": "hi"},
                headers={"X-Medix-Token": TOKEN},
            ).status_code
            for _ in range(3)
        ]
        assert 429 not in codes_a, codes_a
        resp_b = client_b.post(
            "/api/chat", json={"message": "hi"},
            headers={"X-Medix-Token": TOKEN},
        )
        assert resp_b.status_code == 429, resp_b.text
    finally:
        api_server.chat_limiter = old
        api_server._known_token_proofs.clear()
        if old_env is None:
            api_server.os.environ.pop("MEDIX_RATE_LIMIT", None)
        else:
            api_server.os.environ["MEDIX_RATE_LIMIT"] = old_env


# ---------------------------------------------------------------- [8] 前端
def test_deleted_archive_label_not_doubled():
    # 第184轮 [8]：归档标识已带「（已删除）」时前端不再叠加后缀
    source = _app_js()
    assert source.count("（已删除 \\d+）$") >= 3


# ================================================================ 复核回归
# 以下为第184轮复核工作流（4 视角 finder + 对抗验证）确认的回归用例

# ---------------------------------------------------------------- 复核 [1]
@pytest.mark.parametrize(
    "text",
    [
        "什么是胸痛，高血压会脑出血吗",
        "什么是咯血，高血压会脑出血吗",
        "什么是抽搐，高血压会脑出血吗",
    ],
)
def test_review_disease_disease_follow_not_worry_subject(text):
    # 复核 [1]：定义问句 + 病名+病名科普不能保留为主诉触发红旗
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


# ---------------------------------------------------------------- 复核 [2]
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，撞到了头带着血",
        "吃华法林，磕到头带着血",
        "吃华法林，碰了一下头带着血",
        "吃华法林，撞到头带伤",
    ],
)
def test_review_head_trauma_with_dai_kept(text):
    # 复核 [2]：「头带着血/头带伤」是真实头部外伤，不能按头带发饰排除
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


# ---------------------------------------------------------------- 复核 [3]
@pytest.mark.parametrize(
    "text",
    [
        "My father and I both take warfarin. Can I take ibuprofen?",
        "My father and I are taking warfarin. Can I take ibuprofen?",
    ],
)
def test_review_english_parallel_both_and_progressive(text):
    # 复核 [3]：both / are taking 并列主语仍识别为患者本人用药
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- 复核 [4]
@pytest.mark.parametrize("backup_id", [1, None])
def test_review_terminal_conflict_aligned_and_no_id(tmp_path, backup_id):
    # 复核 [4]：主键对齐与无 id 行的终态冲突同样必须补插
    src = _store(tmp_path, f"s4r_src_{backup_id}")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.save_profile("P", {})
        src.add_medication(
            "P", "阿司匹林", "100mg", frequency="每日1次",
            started_at="2026-01-01",
        )
        base_med = dict(src.export_data()["medications"][0])
    finally:
        src.close()
    st = _store(tmp_path, f"s4r_dst_{backup_id}")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("P", {})
        st.add_medication(
            "P", "阿司匹林", "100mg", frequency="每日1次",
            started_at="2026-01-01",
        )
        st._now = lambda: "2026-05-02T09:00:00"
        st.update_medication(
            1, active=0, stopped_at="2026-04-20", stop_reason="疗程结束",
        )
        backup_row = dict(base_med)
        backup_row.update({
            "profile": "P", "active": 0,
            "stopped_at": "2026-05-01", "stop_reason": "副作用",
            "created_at": "2026-01-01T08:00:00",
            "updated_at": "2026-01-01T08:00:00",
        })
        if backup_id is None:
            backup_row.pop("id", None)
        else:
            backup_row["id"] = backup_id
        result = st.import_data({
            "source_id": "other-old-device-source",
            "medications": [backup_row],
        })
        assert result["medications"] == 1
        rows = _rows(st, "SELECT stop_reason FROM medications ORDER BY id")
        assert sorted(row["stop_reason"] for row in rows) == [
            "副作用", "疗程结束",
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [5][9]
def test_review_shared_budget_backoff_keeps_correct_token(
    monkeypatch, client_and_store
):
    # 复核 [5][9]：预算用尽后退避再比较：错误令牌 429，正确令牌仍可进入
    _client0, store = client_and_store
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "none")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    monkeypatch.setattr(
        api_server, "auth_failure_limiter",
        SlidingWindowLimiter(10, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(100, window=300),
    )
    sleeps = []

    async def _fake_sleep(seconds):
        sleeps.append(float(seconds))

    monkeypatch.setattr(api_server, "_auth_sleep", _fake_sleep)
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 56503),
    )
    try:
        codes = [
            client.get(
                "/api/sessions", headers={"X-Medix-Token": "guess"},
            ).status_code
            for _ in range(112)
        ]
        assert codes[:10] == [401] * 10
        assert codes[-1] == 429, codes[-5:]
        assert any(value > 0 for value in sleeps), sleeps
        fresh = TestClient(
            api_server.app, base_url="http://localhost",
            client=("127.0.0.1", 56504),
        )
        assert fresh.get(
            "/api/auth/verify", headers={"X-Medix-Token": TOKEN}
        ).status_code == 200
        assert store.list_profiles() == []
    finally:
        api_server._known_token_proofs.clear()


def test_review_untrusted_forwarded_budget_backoff(
    monkeypatch, client_and_store
):
    # 复核 [5]：未开启代理头信任但受信代理透传地址头时预算同样生效
    _client0, _store_obj = client_and_store
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setenv("MEDIX_TRUSTED_PROXY_ADDRS", "172.18.0.2")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "none")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setattr(
        api_server, "auth_failure_limiter",
        SlidingWindowLimiter(10, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(100, window=300),
    )
    sleeps = []

    async def _fake_sleep(seconds):
        sleeps.append(float(seconds))

    monkeypatch.setattr(api_server, "_auth_sleep", _fake_sleep)
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("172.18.0.2", 58001),
    )
    try:
        codes = [
            client.get(
                "/api/sessions",
                headers={
                    "X-Medix-Token": "bad",
                    "X-Forwarded-For": f"198.51.100.{i % 200 + 1}",
                },
            ).status_code
            for i in range(112)
        ]
        assert 429 in codes, codes[-5:]
        assert any(value > 0 for value in sleeps), sleeps
        fresh = TestClient(
            api_server.app, base_url="http://localhost",
            client=("172.18.0.2", 58002),
        )
        assert fresh.get(
            "/api/auth/verify",
            headers={
                "X-Medix-Token": TOKEN,
                "X-Forwarded-For": "198.51.100.99",
            },
        ).status_code == 200
    finally:
        api_server._known_token_proofs.clear()


# ---------------------------------------------------------------- 复核 [6]
@pytest.mark.parametrize(
    "text",
    [
        "warfarin 3mg stopped, two days ago. Can I take ibuprofen?",
        "warfarin 3mg stopped, yesterday. Can I take ibuprofen?",
        "warfarin stopped, yesterday. Can I take ibuprofen?",
    ],
)
def test_review_english_dose_stopped_across_comma(text):
    # 复核 [6]：英文药名+剂量后置 stopped 与逗号后时长桥接
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- 复核 [7]
def test_review_duplicate_pk_dedupe_after_rename_reimport(tmp_path):
    # 复核 [7]：重复主键去重行在改名后仍按重映射前档案名计算合成键
    st = _store(tmp_path, "s7a")
    try:
        st._now = lambda: "2026-05-01T08:00:00"
        st.save_profile("妈妈", {})
        st._now = lambda: T
        st.add_visit_record(
            "妈妈", visit_date="2026-05-01", diagnosis="高血压",
            next_followup_date="2026-07-01",
        )
        st.add_visit_record(
            "妈妈", visit_date="2026-05-02", diagnosis="糖尿病",
            next_followup_date="2026-07-02",
        )
        exp = st.export_data()["visit_records"]
    finally:
        st.close()
    dup1 = dict(exp[0])
    dup2 = dict(exp[1])
    dup1["id"] = 1
    dup2["id"] = 1
    for key in ("followup_appointment_id", "followup_reminder_id",
                "appointment_id"):
        dup1[key] = 0
        dup2[key] = 0
    backup = {
        "visit_records": [dup1, dup2],
        "source_id": "dup-source-r7",
        "exported_at": "2026-06-01T09:00:00",
    }
    dst = _store(tmp_path, "s7b")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        assert dst.import_data(backup)["visit_records"] == 2
        dst._now = lambda: "2026-06-02T08:00:00"
        dst.rename_profile("妈妈", "母亲")
        dst._now = lambda: "2026-06-03T08:00:00"
        for row in _rows(dst, "SELECT id FROM visit_records ORDER BY id"):
            dst.update_visit_record_partial(
                row["id"], diagnosis="edited"
            )
        assert dst.import_data(backup)["visit_records"] == 0
        assert len(_rows(dst, "SELECT id FROM visit_records")) == 2
    finally:
        dst.close()


# ---------------------------------------------------------------- 复核 [8][11]
@pytest.mark.parametrize("length", [36, 39, 40])
def test_review_long_profile_name_archive_key_normalized(tmp_path, length):
    # 复核 [8][11]：长档案名归档键不超过 40 字且读路径可精确访问
    from memory.session_store import _normalize_profile_name

    name = "甲" * length
    st = _store(tmp_path, f"sl{length}")
    try:
        st.save_profile(name, {"age": "70"})
        st.add_condition(name, "高血压", status="active")
        assert st.delete_profile(name) is True
        st.save_profile(name, {"age": "20"})
        st.add_condition(name, "糖尿病", status="active")
        used = st.list_used_profile_names()
        archives = [item for item in used if "（已删除" in item]
        assert len(archives) == 1, used
        archive_key = archives[0]
        assert len(archive_key) <= 40
        assert _normalize_profile_name(archive_key) == archive_key
        new_names = [
            item["name"] for item in st.list_conditions(
                name, True, None, 100
            )
        ]
        old_names = [
            item["name"] for item in st.list_conditions(
                archive_key, True, None, 100
            )
        ]
        assert new_names == ["糖尿病"], new_names
        assert old_names == ["高血压"], old_names
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [12]
def test_review_import_profiles_archives_deleted_data(tmp_path):
    # 复核 [12]：备份导入重建同名档案同样归档隔离旧患者数据
    st = _store(tmp_path, "s12r")
    try:
        st.save_profile("小明", {"age": "70"})
        st.add_condition("小明", "高血压", status="active")
        assert st.delete_profile("小明") is True
        st.import_data({"profiles": [{
            "name": "小明", "context": {"age": "20"},
            "created_at": T,
        }]})
        rows = _rows(st, "SELECT profile, name FROM conditions")
        assert [(r["profile"], r["name"]) for r in rows] == [
            ("小明（已删除）", "高血压")
        ], rows
        assert st.list_conditions("小明", True, None, 100) == []
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [13]
def test_review_normal_30d_record_no_ghost_card(client_and_store):
    # 复核 [13]：8–30 天前正常化验不生成无展示数据的幽灵成员卡
    client, _store_obj = client_and_store
    d10 = (
        (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        + "T09:00:00"
    )
    client.post("/api/lab-results", json={
        "profile": "访客", "item": "血糖", "value": 5.0,
        "unit": "mmol/L", "tested_at": d10,
    })
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    assert data["profiles"] == [], data["profiles"]
    client.post("/api/lab-results", json={
        "profile": "访客2", "item": "血钾", "value": 6.8,
        "unit": "mmol/L", "tested_at": d10,
    })
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    names = [item["name"] for item in data["profiles"]]
    assert names == ["访客2"], data["profiles"]


# ---------------------------------------------------------------- 复核 [14]
def test_review_endpoint_rate_peek_does_not_consume():
    # 复核 [14]：被 /48 聚合桶拒绝的请求不消耗客户端自身 /64 桶额度
    limiter = SlidingWindowLimiter(1, window=60)
    key_a = "ip:2001:db8:aa00:1::/64"
    key_b = "ip:2001:db8:aa00:2::/64"
    allowed, _retry = api_server._endpoint_rate_check(limiter, key_a)
    assert allowed is True
    allowed, _retry = api_server._endpoint_rate_check(limiter, key_b)
    assert allowed is False
    with limiter._lock:
        assert len(limiter._hits.get(key_b, [])) == 0


# ---------------------------------------------------------------- 复核 [10][15]
def test_review_delete_cleanup_settled_after_open_session():
    # 复核 [10][15]：删除竞态被抑制的清理在 openSession 落定后补做，
    # sessionChanged 分支在下拉仍是被删档案时也清理上下文
    source = _app_js()
    assert "let pendingDeletedProfileCleanup = '';" in source
    func = _func_slice(source, "async function deletePatientProfile(")
    assert "pendingDeletedProfileCleanup = name;" in func
    assert "if (!keepSelection || keepSelection === name) {" in func
    open_func = _func_slice(source, "async function openSession(")
    assert "finalizePendingDeletedProfileCleanup();" in open_func
    finalize = _func_slice(
        source, "function finalizePendingDeletedProfileCleanup("
    )
    assert "const targetAlive = Boolean(" in finalize


# ================================================================ 复核第二轮
# 第二轮复核工作流确认的回归与边界用例

# ---------------------------------------------------------------- 复核二 [1]
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，撞到头带点血",
        "吃华法林，撞到头带一点血",
        "吃华法林，磕到头带点血",
        "吃华法林，撞到头带个包",
    ],
)
def test_review2_head_trauma_dai_dian_kept(text):
    # 复核二 [1]：带点血/带一点血/带个包仍是头部伤情描述
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


def test_review2_headband_accessory_still_excluded():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "吃华法林，碰了一下头带", {"medications": "华法林"}
    )
    assert "抗凝治疗期间头部外伤" not in _matches(
        "吃华法林，碰了一下头带子", {"medications": "华法林"}
    )


# ---------------------------------------------------------------- 复核二 [2]
@pytest.mark.parametrize(
    "text",
    [
        "I stopped taking warfarin years ago, started amoxicillin two "
        "days ago. Can I take ibuprofen?",
        "I stopped taking warfarin a year ago. Started amoxicillin two "
        "days ago. Can I take ibuprofen?",
    ],
)
def test_review2_far_stop_not_bound_to_other_drug_duration(text):
    # 复核二 [2]：远期停药不能被后续他药/后句时长误判为近期停药
    assert _alerts(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "我停了华法林，快半个月了，能吃布洛芬吗",
        "华法林停了，不到15天，能吃布洛芬吗",
    ],
)
def test_review2_comma_recent_half_month_zh(text):
    # 复核二 [2]：中文跨逗号快半个月/不到15天近窗口补齐
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- 复核二 [3]
def test_review2_reactivated_medication_restore_idempotent(tmp_path):
    # 复核二 [3]：备份终态 → 本地重新启用属合法本地演进，重导幂等
    st = _store(tmp_path, "s3r")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        backup = {"source_id": "s" * 32, "medications": [{
            "id": 1, "profile": "P", "name": "阿司匹林", "dose": "100mg",
            "frequency": "每日1次", "note": "", "active": 0,
            "stopped_at": "2026-05-01", "stop_reason": "副作用",
            "started_at": "2026-01-01", "created_at": T, "updated_at": T,
        }]}
        assert st.import_data(backup)["medications"] == 1
        st._now = lambda: T2
        st.update_medication(1, active=1, stopped_at="", stop_reason="")
        counts = [st.import_data(backup)["medications"] for _ in range(2)]
        assert counts == [0, 0], counts
        assert len(_rows(st, "SELECT id FROM medications")) == 1
    finally:
        st.close()


def test_review2_reopened_reminder_restore_idempotent(tmp_path):
    # 复核二 [3]：备份已完成提醒被本地重新打开后重导幂等
    st = _store(tmp_path, "s3r2")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        backup = {"source_id": "s" * 32, "reminders": [{
            "id": 1, "profile": "P", "title": "复查", "note": "",
            "due_at": "2026-12-08", "advance_days": 0, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 1, "created_at": T,
            "updated_at": T,
        }]}
        assert st.import_data(backup)["reminders"] == 1
        st._now = lambda: T2
        assert st.reopen_reminder(1) is True
        counts = [st.import_data(backup)["reminders"] for _ in range(2)]
        assert counts == [0, 0], counts
        assert len(_rows(st, "SELECT id FROM reminders")) == 1
    finally:
        st.close()


# ---------------------------------------------------------------- 复核二 [4][5][13]
def test_review2_delete_cleanup_and_rename_restore_static():
    # 复核二 [4][5][13]：删除清理不依赖 wasSelected、新建/清空会话结算
    # 挂起清理、改名竞态按渲染会话档案名恢复选择
    source = _app_js()
    assert "function finalizePendingDeletedProfileCleanup() {" in source
    assert "let openedSessionProfile = '';" in source
    start = _func_slice(source, "async function startNewSession(")
    assert "finalizePendingDeletedProfileCleanup();" in start
    clear_current = _func_slice(source, "function clearCurrentSession(")
    assert "finalizePendingDeletedProfileCleanup();" in clear_current
    clear_deleted = _func_slice(source, "function clearDeletedSession(")
    assert "finalizePendingDeletedProfileCleanup();" in clear_deleted
    delete_func = _func_slice(
        source, "async function deletePatientProfile("
    )
    assert "if (!keepSelection || keepSelection === name) {" in delete_func
    assert "wasSelected && (!keepSelection" not in delete_func
    render_start = source.index("function renderStoredMessages(")
    render_end = source.index("\nlet openSessionSeq = 0;", render_start)
    assert "openedSessionProfile = String(profile || '');" in source[
        render_start:render_end
    ]
    rename_func = _func_slice(
        source, "async function renamePatientProfile("
    )
    assert "const openedProfile = String(openedSessionProfile || '');" in rename_func
    assert "profilesAliasEqual(openedProfile, data.name)" in rename_func


# ---------------------------------------------------------------- 复核二 [6]
@pytest.mark.parametrize(
    "text",
    [
        "My father takes warfarin and I need to know if he can take "
        "ibuprofen.",
        "My father takes warfarin and I was wondering if he can take "
        "ibuprofen.",
    ],
)
def test_review2_english_family_questioning_frames(text):
    # 复核二 [6]：need to know / was wondering 为家属发问框架，不误报告警
    assert _alerts(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "My father takes warfarin and I, too, take it. Can I take "
        "ibuprofen?",
        "My father takes warfarin and I also. Can I take ibuprofen?",
        "My father takes warfarin and I as well. Can I take ibuprofen?",
    ],
)
def test_review2_english_elliptical_parallel_continuation(text):
    # 复核二 [6]：省略谓语/逗号插入的 and I too / also / as well 续用
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- 复核二 [7]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病，会中风的人有什么前兆",
        "胸痛是什么病，会得癌症的人多吗",
    ],
)
def test_review2_relative_clause_not_worry_subject(text):
    # 复核二 [7]：「会…的人」关系从句科普不保留前句主诉、不触发红旗
    kept = patient_complaint_text(text)
    assert "胸痛" not in kept, kept
    assert _matches(text) == [], text


# ---------------------------------------------------------------- 复核二 [8][12]
def test_review2_archived_profile_name_reserved(client_and_store):
    # 复核二 [8][12]：真实档案不能占用「（已删除）」归档命名空间
    client, store = client_and_store
    store.save_profile("小明", {"age": "70"})
    store.add_condition("小明", "高血压", status="active")
    assert store.delete_profile("小明") is True
    store.save_profile("小明", {"age": "20"})
    # 直接存储层拒绝
    assert store.save_profile("小明（已删除）", {}) is None
    # API 入口拒绝（422 校验错误或 400）
    resp = client.post("/api/profiles", json={
        "name": "小明（已删除）", "context": {"age": "30"},
    })
    assert resp.status_code in (400, 422), resp.text
    # 备份导入不插入归档名档案
    imported = store.import_data({"profiles": [{
        "name": "小明（已删除）", "context": {"age": "30"},
        "created_at": T,
    }]})
    assert imported["profiles"] == 0
    # 归档数据仍只属于归档标识，未被新档案接管
    assert [row["profile"] for row in _rows(
        store, "SELECT profile FROM conditions"
    )] == ["小明（已删除）"]
    assert store.list_conditions("小明", True, None, 100) == []


# ---------------------------------------------------------------- 复核二 [10]
def test_review2_untrusted_proxy_no_header_budget_backoff(
    monkeypatch, client_and_store
):
    # 复核二 [10]：未开启代理头信任的受信代理且不带地址头时预检查同样生效
    _client0, _store_obj = client_and_store
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setenv("MEDIX_TRUSTED_PROXY_ADDRS", "172.18.0.2")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "none")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setattr(
        api_server, "auth_failure_limiter",
        SlidingWindowLimiter(10, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(100, window=300),
    )
    sleeps = []

    async def _fake_sleep(seconds):
        sleeps.append(float(seconds))

    monkeypatch.setattr(api_server, "_auth_sleep", _fake_sleep)
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("172.18.0.2", 58101),
    )
    try:
        codes = [
            client.get(
                "/api/sessions", headers={"X-Medix-Token": "bad"},
            ).status_code
            for _ in range(112)
        ]
        assert 429 in codes, codes[-5:]
        assert any(value > 0 for value in sleeps), sleeps
        fresh = TestClient(
            api_server.app, base_url="http://localhost",
            client=("172.18.0.2", 58102),
        )
        assert fresh.get(
            "/api/auth/verify", headers={"X-Medix-Token": TOKEN}
        ).status_code == 200
    finally:
        api_server._known_token_proofs.clear()


# ---------------------------------------------------------------- 复核二 [11]
def test_review2_attention_window_label_when_outside_days(
    client_and_store,
):
    # 复核二 [11]：关注来自 30 天窗口（超出 days）时标注近 N 天窗口
    client, _store_obj = client_and_store
    client.post("/api/profiles", json={
        "name": "妈妈", "context": {"sex": "女"},
    })
    d10 = (
        (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        + "T09:00:00"
    )
    client.post("/api/lab-results", json={
        "profile": "妈妈", "item": "血钾", "value": 6.8,
        "unit": "mmol/L", "tested_at": d10,
    })
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        item for item in data["profiles"] if item["name"] == "妈妈"
    )
    assert mom["attention"]["level"] == "danger"
    assert "近 30 天" in mom["attention"]["label"], mom["attention"]
    assert mom["attention"].get("window_days") == 30
    assert mom["attention"].get("in_period") is False
    assert mom["labs"]["count"] == 0


# ---------------------------------------------------------------- 复核二 [14]
def test_review2_metric_targets_archived_on_recreate(tmp_path):
    # 复核二 [14]：墓碑期设置的指标目标不能由同名重建档案继承
    st = _store(tmp_path, "s14r")
    try:
        st.save_profile("小明", {"age": "70"})
        st.add_condition("小明", "高血压", status="active")
        assert st.delete_profile("小明") is True
        st.set_metric_target("小明", "bp", 120, 80)
        st.save_profile("小明", {"age": "20"})
        assert st.list_metric_targets("小明") == []
        archived = st.list_metric_targets("小明（已删除）")
        assert len(archived) == 1, archived
    finally:
        st.close()


# ================================================================ 复核第三轮

# ---------------------------------------------------------------- 复核三 [1]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("My father and I are both taking warfarin. Can I take ibuprofen?",
         "华法林与非甾体抗炎药"),
        ("My father and I are both on warfarin. Can I take ibuprofen?",
         "华法林与非甾体抗炎药"),
        ("My father and I are both allergic to penicillin. Can I take "
         "amoxicillin?", "青霉素类过敏史与阿莫西林"),
    ],
)
def test_review3_are_both_parallel_subject(text, expected):
    # 复核三 [1]：be 动词后 both 仍识别为患者本人用药/过敏
    assert expected in _alerts(text), text


# ---------------------------------------------------------------- 复核三 [2]
def test_review3_save_profile_serialized_with_followup_lock():
    # 复核三 [2]：同名重建归档与复诊排程/预约提醒写操作共用排程锁
    raw = (ROOT / "api_server.py").read_text(encoding="utf-8")
    source = raw.replace("\r\n", "\n")
    assert (
        "_with_visit_followup_lock,\n"
        "        get_session_store().save_profile,\n"
        "        request.name, request.context,"
    ) in source


# ---------------------------------------------------------------- 复核三 [4]
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，低头发现手指划伤了",
        "吃华法林，抬头发现胳膊擦破皮了",
        "吃华法林，回头发现腿被刮伤了",
    ],
)
def test_review3_low_head_discover_not_head_trauma(text):
    # 复核三 [4]：低头/抬头发现四肢划伤不是头部外伤
    assert "抗凝治疗期间头部外伤" not in _matches(
        text, {"medications": "华法林"}
    ), text


# ---------------------------------------------------------------- 复核三 [5]
@pytest.mark.parametrize(
    "text",
    [
        "I stopped taking warfarin 6 weeks ago. Yesterday I started "
        "aspirin. Can I take clopidogrel?",
        "I stopped taking warfarin 6 weeks ago, yesterday I started "
        "aspirin. Can I take clopidogrel?",
        "I stopped taking warfarin, restarted aspirin two days ago. "
        "Can I take clopidogrel?",
        "I stopped taking warfarin, yesterday I started aspirin. "
        "Can I take clopidogrel?",
    ],
)
def test_review3_far_stop_not_rebound_to_other_drug(text):
    # 复核三 [5]：后分句含其它动作/主语或 6 周以上远期停药不桥接
    assert _alerts(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "我停了华法林，半个月了，能吃布洛芬吗",
        "华法林停了，15天了，能吃布洛芬吗",
        "华法林停了，两周半了，能吃布洛芬吗",
    ],
)
def test_review3_bare_over_14_days_not_recent(text):
    # 复核三 [12]：裸半个月/15天/两周半超过 14 天阈值按已停处理
    assert _alerts(text) == [], text


# ---------------------------------------------------------------- 复核三 [6]
def test_review3_own_backup_restore_after_local_stop_edit(tmp_path):
    # 复核三 [6]：本机导出→本地更正停药信息→恢复本机备份保持幂等
    st = _store(tmp_path, "s6r")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("P", {})
        st.add_medication(
            "P", "阿司匹林", "100mg", frequency="每日1次",
            started_at="2026-01-01",
        )
        st._now = lambda: "2026-05-02T09:00:00"
        st.update_medication(
            1, active=0, stopped_at="2026-05-01", stop_reason="副作用",
        )
        backup = st.export_data()
        st._now = lambda: "2026-05-03T09:00:00"
        st.update_medication(
            1, active=0, stopped_at="2026-04-20", stop_reason="疗程结束",
        )
        assert st.import_data(backup)["medications"] == 0
        rows = _rows(st, "SELECT stop_reason FROM medications ORDER BY id")
        assert [row["stop_reason"] for row in rows] == ["疗程结束"], rows
    finally:
        st.close()


# ---------------------------------------------------------------- 复核三 [7]
def test_review3_rename_rejects_deleted_and_archived(tmp_path):
    # 复核三 [7]：已删除档案保留数据与归档标识不能改名绕过隔离
    st = _store(tmp_path, "s7r")
    try:
        st.save_profile("小明", {"age": "70"})
        st.add_condition("小明", "高血压", status="active")
        assert st.delete_profile("小明") is True
        with pytest.raises(ValueError):
            st.rename_profile("小明", "新成员")
        st.save_profile("小明", {"age": "20"})
        with pytest.raises(ValueError):
            st.rename_profile("小明", "新成员（已删除）")
        with pytest.raises(ValueError):
            st.rename_profile("小明（已删除）", "新成员")
    finally:
        st.close()


# ---------------------------------------------------------------- 复核三 [8][11]
def test_review3_archived_profile_records_still_editable(client_and_store):
    # 复核三 [8][11]：归档命名空间只限制档案命名，记录写入仍允许归档键
    client, store = client_and_store
    store.save_profile("小明", {"age": "70"})
    store.add_condition("小明", "高血压", status="active")
    assert store.delete_profile("小明") is True
    store.save_profile("小明", {"age": "20"})
    resp = client.post("/api/symptoms", json={
        "profile": "小明（已删除）", "symptom": "咳嗽", "severity": 2,
        "recorded_at": "2026-06-01T09:00:00",
    })
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------- 复核三 [9]
def test_review3_attention_window_label_only_for_actual_trigger(
    client_and_store,
):
    # 复核三 [9]：days 窗口内的危急值不能被 30 天窗口其它类别误标注
    client, _store_obj = client_and_store
    client.post("/api/profiles", json={
        "name": "妈妈", "context": {"sex": "女"},
    })
    day2 = (
        (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
        + "T09:00:00"
    )
    day10 = (
        (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        + "T09:00:00"
    )
    client.post("/api/lab-results", json={
        "profile": "妈妈", "item": "血钾", "value": 6.8,
        "unit": "mmol/L", "tested_at": day2,
    })
    client.post("/api/lab-results", json={
        "profile": "妈妈", "item": "LDL", "value": 4.9,
        "ref_high": 3.4, "tested_at": day10,
    })
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(
        item for item in data["profiles"] if item["name"] == "妈妈"
    )
    assert mom["attention"]["label"].startswith("化验危急值"), mom["attention"]
    assert "近 30 天" not in mom["attention"]["label"]
    assert "window_days" not in mom["attention"]


# ---------------------------------------------------------------- 复核三 [10][3][14]
def test_review3_rename_restore_and_selection_guards_static():
    # 复核三 [3][10][14]：改名恢复前复核序号/渲染档案；换档成功才清标记
    source = _app_js()
    rename_func = _func_slice(
        source, "async function renamePatientProfile("
    )
    assert rename_func.count("String(openedSessionProfile || '') === ") >= 2
    assert rename_func.count("profileSelectionSeq === opSeq") >= 2
    apply_func = _func_slice(
        source, "async function applySelectedProfile("
    )
    reset_idx = apply_func.find("pendingDeletedProfileCleanup = '';")
    assert reset_idx > 0
    assert reset_idx > apply_func.find("const resolvedName")


# ---------------------------------------------------------------- 复核三 [13]
def test_review3_family_overview_30d_reuses_query(
    monkeypatch, client_and_store
):
    # 复核三 [13]：days>=30 时不再重复执行相同的症状/化验全量查询
    client, store = client_and_store
    client.post("/api/profiles", json={
        "name": "妈妈", "context": {"sex": "女"},
    })
    calls = {"symptoms": [], "labs": []}
    orig_symptoms = store.list_symptoms
    orig_labs = store.list_lab_results

    def _count_symptoms(*args, **kwargs):
        calls["symptoms"].append(args)
        return orig_symptoms(*args, **kwargs)

    def _count_labs(*args, **kwargs):
        calls["labs"].append(args)
        return orig_labs(*args, **kwargs)

    monkeypatch.setattr(store, "list_symptoms", _count_symptoms)
    monkeypatch.setattr(store, "list_lab_results", _count_labs)
    resp = client.get("/api/family/overview", params={"days": 30})
    assert resp.status_code == 200
    symptom_windows = [args[2] for args in calls["symptoms"]]
    assert symptom_windows.count(30) == 1, symptom_windows
    lab_windows = [args[3] for args in calls["labs"]]
    assert lab_windows.count(30) == 1, lab_windows
