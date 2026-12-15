# -*- coding: utf-8 -*-
"""第一百七十九轮审查修复的回归测试。"""
import copy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import (
    _patient_medication_text,
    check_medication_safety,
)
from core.ratelimit import SlidingWindowLimiter
from core.triage import (
    _active_medical_text,
    detect_red_flags,
    patient_complaint_text,
)
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:00:00"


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


def _func_slice(source, header):
    start = source.index(header)
    end = source.find("\n}\n", start)
    assert end != -1, header
    return source[start:end + 3]


def _rem(profile, title, note, created=T):
    return {
        "profile": profile, "title": title, "due_at": "2026-12-08",
        "note": note, "advance_days": 0, "done": 0,
        "created_at": created, "updated_at": created,
    }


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
    ("text", "expected"),
    [
        ("来姨妈了长期吃激素，现在发烧了", "免疫功能低下伴发热"),
        ("来大姨妈了长期吃激素，现在发烧了", "免疫功能低下伴发热"),
        ("姨妈期长期吃激素，现在发烧了", "免疫功能低下伴发热"),
        ("来姨妈了正在吃华法林，今天头撞到桌角",
         "抗凝治疗期间头部外伤"),
    ],
)
def test_laikua_yima_normalized_for_triage(text, expected):
    # 动词前置「来姨妈了」/「姨妈期」同样归一为月经，不能因「妈」
    # 被家属分句过滤丢弃（第一百七十九轮 [1]）
    assert expected in _matches(text), text


def test_laikua_yima_medication_and_relative_control():
    assert "华法林与非甾体抗炎药" in _alerts(
        "我来姨妈了吃华法林和布洛芬可以吗", {}
    )
    assert _patient_medication_text(
        "来大姨妈了吃华法林和布洛芬可以吗"
    ).startswith("来月经了")
    # 亲戚义保持原词（家属分句仍被过滤）
    assert "月经" not in _active_medical_text(
        {"history": "姨妈没来我家"}, False
    )
    assert check_medication_safety(
        "姨妈在吃华法林，我能吃布洛芬吗", {}
    )["level"] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，腰酸内裤有点粉色",
        "孕8周，腿肿内裤有点粉色",
        "孕8周，脚肿内裤上有点褐色",
    ],
)
def test_wipe_anchor_not_blocked_by_prior_symptom_site(text):
    # 内裤/护垫等分泌物锚点不应被前 8 字的独立症状词截断
    # （第一百七十九轮 [2]）
    assert "孕产期出血" in _matches(text), text


def test_wipe_anchor_history_pregnancy_and_site_controls():
    assert "孕产期出血" in _matches(
        "腰酸内裤有点粉色", {"history": "孕8周"}
    )
    assert _red("孕8周，腰部擦到发红")["level"] == "none"
    assert _red("孕8周，额头擦出来有点粉色")["level"] == "none"


# ---------------------------------------------------------------- [3]
def test_noid_twin_edited_soft_field_reimport_idempotent(tmp_path):
    st = _store(tmp_path, "s3")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "30"})
        backup = {"reminders": [
            _rem("妈妈", "复查", "n1"),
            _rem("妈妈", "复查", "n2"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        st._now = lambda: T2
        st.update_reminder(1, title="取药提醒")
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        rows = [
            (int(r["id"]), str(r["title"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT id, title, note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert rows == [(1, "取药提醒", "n1"), (2, "复查", "n2")], rows
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [4]
def test_noid_moved_renamed_reimport_no_old_copy(tmp_path):
    st = _store(tmp_path, "s4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "30"})
        st.save_profile("爸爸", {"age": "40"})
        backup = {"reminders": [
            _rem("妈妈", "复查", "n1"),
            _rem("爸爸", "复查", "n2"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        st._now = lambda: T2
        st.update_reminder(1, profile="爸爸", title="改标题")
        st.delete_reminder(2)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = [
            (str(r["profile"]), str(r["title"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT profile, title, note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert ("妈妈", "复查", "n1") not in rows, rows
        assert len(rows) == 2, rows
        assert ("爸爸", "改标题", "n1") in rows, rows
    finally:
        st.close()


# ---------------------------------------------------------------- [5][20]
@pytest.mark.parametrize(
    "neg",
    ["一直没敢", "不能随便", "不愿意", "不同意", "不应该", "不该",
     "不建议", "没必要", "无需", "勿", "请勿", "不必", "不适宜",
     "不适合"],
)
def test_child_receiver_negation_phrase_before_benefit_verb(neg):
    history = f"孩子奶奶{neg}给孩子吃华法林"
    assert _red(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": history},
    )["level"] == "none", history
    question = f"孩子奶奶{neg}给他吃华法林，孩子发烧了能吃布洛芬吗"
    assert check_medication_safety(
        question, {"age": "3岁"}
    )["level"] == "none", question


def test_child_receiver_positive_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": "孩子奶奶给他吃了华法林"},
    )


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，牙龈出血了，漱了口，现在已经不出血了",
        "孕8周，鼻子出血了，躺了一会儿，现在不出血了",
        "孕8周，刷牙出血了，漱了口，现在已经不出血了",
    ],
)
def test_stopped_gum_bleeding_across_middle_clause(text):
    # 中间插入非出血短分句仍识别前序牙龈/鼻腔出血（第179轮 [6]）
    assert _red(text)["level"] == "none", text


def test_stopped_bleeding_middle_clause_controls():
    assert _red(
        "牙龈出血了，漱了口，现在已经不出血了",
        {"history": "孕8周"},
    )["level"] == "none"
    assert "孕产期出血" in _matches(
        "孕8周，牙龈出血了，后来阴道出血了，现在不出血了"
    )


# ---------------------------------------------------------------- [7]
def test_cross_profile_twin_note_edit_reimport(tmp_path):
    st = _store(tmp_path, "s7")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "30"})
        st.save_profile("爸爸", {"age": "40"})
        backup = {"reminders": [
            _rem("妈妈", "复查", "n1"),
            _rem("爸爸", "复查", "n2"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        st._now = lambda: T2
        st._conn.execute("DELETE FROM reminders WHERE id = 1")
        st._conn.execute(
            "UPDATE reminders SET note = 'n1', updated_at = ? WHERE id = 2",
            (T2,),
        )
        st._conn.commit()
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = [
            (str(r["profile"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT profile, note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert len(rows) == 2, rows
        assert ("爸爸", "n1") in rows and ("妈妈", "n1") in rows, rows
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_csv_no_created_at_fallback_compares_full_fields(tmp_path):
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "30"})
        cond = st.import_data({"conditions": [
            {
                "profile": "妈妈", "name": "高血压", "icd10": "I10",
                "diagnosed_at": "2026-01-01", "status": "active",
                "severity": "moderate", "note": "首次确诊",
            },
            {
                "profile": "妈妈", "name": "高血压", "icd10": "I10",
                "diagnosed_at": "2026-01-01", "status": "active",
                "severity": "moderate", "note": "复查确认",
            },
        ]})
        assert cond["conditions"] == 2
        base = {
            "profile": "妈妈", "visit_date": "2026-12-01",
            "diagnosis": "高血压", "department": "内科",
            "doctor": "张医生", "facility": "医院", "advice": "低盐",
            "prescription": "氨氯地平", "note": "首次",
        }
        visits = st.import_data({"visit_records": [
            dict(base, next_followup_date="2026-12-20"),
            dict(base, next_followup_date="2027-01-20"),
        ]})
        assert visits["visit_records"] == 2
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_restore_old_tombstone_keeps_detached_reminder(client_and_store):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    store.import_data({
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "",
            "next_followup_date": d2, "followup_appointment_id": 0,
            "followup_reminder_id": 1, "note": "",
            "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊",
            "scheduled_at": d1 + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": d2, "note": f"复诊 {d2}", "appointment_id": 0,
            "done": 0, "advance_days": 0,
            "created_at": T, "updated_at": T,
        }],
    })
    assert client.patch(
        "/api/appointments/1", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        "/api/appointments/1", json={"scheduled_at": d2 + "T09:00"}
    ).status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "INSERT OR REPLACE INTO app_state(key, value) VALUES(?, ?)",
            ("reminder_deleted_1", "2026-05-01T00:00:00"),
        )
    store._now = lambda: T2
    assert client.patch(
        "/api/appointments/1", json={"status": "upcoming"}
    ).status_code == 200
    visit = store.get_visit_record(1)
    assert int(visit.get("followup_appointment_id") or 0) == 1
    assert int(visit.get("followup_reminder_id") or 0) == 1
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert len(pending) == 1
    assert store.get_app_state("reminder_deleted_1") == ""


# ---------------------------------------------------------------- [10]
def test_schedule_followup_old_tombstone_with_reschedule(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    store.import_data({"visit_records": [{
        "id": 1, "profile": "妈妈", "appointment_id": 0,
        "visit_date": T[:10], "department": "内科",
        "doctor": "张医生", "facility": "", "diagnosis": "高血压",
        "advice": "", "prescription": "", "next_followup_date": d1,
        "followup_appointment_id": 0, "followup_reminder_id": 0,
        "note": "", "created_at": T, "updated_at": T,
    }]})
    resp = client.post("/api/visits/1/schedule-followup")
    aid = int((resp.json().get("appointment") or {})["id"])
    rid = int((resp.json().get("reminder") or {})["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "DELETE FROM app_state WHERE key = ?",
            (f"reminder_deleted_plan_{aid}",),
        )
    store.set_app_state(f"reminder_deleted_{aid}", "2026-06-01T08:00:00")
    store._now = lambda: T2
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d2 + "T09:00"},
    ).status_code == 200
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("reminder_created") is True
    reminder = body.get("reminder") or {}
    assert int(reminder.get("appointment_id") or 0) == aid


# ---------------------------------------------------------------- [11]
def test_delete_detached_reminder_with_unrelated_note_date_writes_tomb(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d, dp, earlier = _d(30), _d(40), _d(5)
    store.import_data({
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "", "next_followup_date": d,
            "followup_appointment_id": 0, "followup_reminder_id": 1,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊",
            "scheduled_at": d + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": d, "note": f"复诊 {d}", "appointment_id": 0,
            "done": 0, "advance_days": 0,
            "created_at": T, "updated_at": T,
        }],
    })
    assert client.patch(
        "/api/reminders/1",
        json={"note": f"带 {earlier} 的化验单，复诊 {d}"},
    ).status_code == 200
    assert client.delete("/api/reminders/1").status_code == 200
    assert store.get_app_state("reminder_deleted_1") != ""
    assert store.get_app_state("reminder_deleted_plan_1") == d
    store._now = lambda: T2
    assert client.patch(
        "/api/appointments/1",
        json={"scheduled_at": dp + "T09:00"},
    ).status_code == 200
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert pending == []


# ---------------------------------------------------------------- [12]
def test_ipv6_aggregate_bucket_slows_compare_without_locking_neighbor(
    monkeypatch, tmp_path
):
    token = "r179-secret-token-0123456789"
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", token)
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.delenv("MEDIX_PROXY_CLIENT_IP_HEADER", raising=False)
    store = _store(tmp_path, "s12")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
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
    sleeps = []

    async def _fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(api_server.asyncio, "sleep", _fake_sleep)
    client = TestClient(
        api_server.app,
        base_url="http://[2001:db8:1::1]",
        client=("2001:db8:1::5", 50000),
    )
    neighbor = TestClient(
        api_server.app,
        base_url="http://[2001:db8:1::2]",
        client=("2001:db8:1::6", 50001),
    )
    try:
        codes = [
            client.get(
                "/api/sessions",
                headers={"X-Medix-Token": "bad-guess"},
            ).status_code
            for _ in range(104)
        ]
        assert codes[:100] == [401] * 100
        assert codes[100:] == [429] * 4
        # /64 桶满后每次比较前退避 5 秒（≈60 次/5 分钟），猜解速率
        # 被压回设计量级（第一百七十九轮 [12]）
        assert len(sleeps) == 4
        assert all(value == 5.0 for value in sleeps), sleeps
        # 同 /64 未持凭证的正确令牌用户不被硬预锁定，仍可通过
        # （第一百七十九轮复核 [5]）
        response = neighbor.get(
            "/api/sessions", headers={"X-Medix-Token": token}
        )
        assert response.status_code == 200, response.text
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        neighbor.close()
        store.close()


# ---------------------------------------------------------------- [13]
def test_family_insight_limit_scales_with_members(client_and_store):
    client, store = client_and_store
    store._now = lambda: T
    for i in range(1, 6):
        name = f"a{i}"
        store.save_profile(name, {"age": "40"})
        store.set_metric_target(name, "bp", 130, 85)
        store.set_metric_target(name, "glucose", 6.0)
        store.set_metric_target(name, "weight", 70)
        store.set_metric_target(name, "sleep", 7)
        for offset in (1, 2):
            day = _d(-offset) + "T08:00"
            store.add_metric(name, "bp", 146, 93, measured_at=day)
            store.add_metric(name, "glucose", 7.5, measured_at=day)
            store.add_metric(name, "weight", 76, measured_at=day)
            store.add_metric(name, "sleep", 5.5, measured_at=day)
    data = client.get("/api/health/insights?days=30").json()
    insights = data["insights"]
    assert any("a5" in item["title"] for item in insights)
    a5_metric_titles = [
        item["title"] for item in insights if "a5" in item["title"]
    ]
    assert len(a5_metric_titles) >= 4, a5_metric_titles
    # 关键指标告警不能被固定 24 条上限整位截掉
    assert data["counts"]["warning"] + data["counts"]["info"] >= 25


# ---------------------------------------------------------------- [14]
def test_family_weekly_report_has_no_cross_member_averages(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("爸爸", {"age": "60"})
    store.save_profile("妈妈", {"age": "55"})
    client.post("/api/metrics", json={
        "profile": "爸爸", "metric": "bp", "value1": 160,
        "value2": 100, "context": "morning",
        "measured_at": _d(-2) + "T07:30",
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "bp", "value1": 110,
        "value2": 70, "context": "morning",
        "measured_at": _d(-1) + "T07:30",
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "bp", "value1": 105,
        "value2": 65, "context": "evening",
        "measured_at": _d(-1) + "T21:30",
    })
    family = client.get("/api/reports/weekly?days=7").json()
    row = next(
        item for item in family["metrics"]["by_metric"]
        if item["metric"] == "bp"
    )
    assert row["count"] == 3
    assert row["avg_value1"] is None
    assert row["avg_value2"] is None
    assert row["prev_avg_value1"] is None
    assert family["metric_contexts"] == {}
    single = client.get(
        "/api/reports/weekly?days=7&profile=妈妈"
    ).json()
    row_mom = next(
        item for item in single["metrics"]["by_metric"]
        if item["metric"] == "bp"
    )
    assert row_mom["avg_value1"] is not None
    assert single["metric_contexts"].get("bp")


# ---------------------------------------------------------------- [15]
def test_open_session_respects_profile_selection_seq():
    source = _app_js()
    func = _func_slice(source, "async function openSession(")
    assert "const openProfileSeq = profileSelectionSeq;" in func
    assert func.count("openProfileSeq !== profileSelectionSeq") >= 2


# ---------------------------------------------------------------- [16]
def test_rename_profile_audit_exact_and_chain(client_and_store):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈", {"age": "60"})
    store.save_profile("妈妈", {"age": "50"})
    with store._lock, store._conn:
        for action, target, detail in (
            ("profile.save", "妈妈", ""),
            ("profile.rename", "妈妈", "老妈"),
        ):
            store._conn.execute(
                "INSERT INTO audit_log(action, target, detail, created_at)"
                " VALUES (?, ?, ?, ?)",
                (action, target, detail, T),
            )
    assert client.patch(
        "/api/profiles/妈", json={"new_name": "母亲"}
    ).status_code == 200
    rows = [
        (str(r["action"]), str(r["target"]), str(r["detail"]))
        for r in store._conn.execute(
            "SELECT action, target, detail FROM audit_log"
        ).fetchall()
    ]
    # 同前缀档案「妈妈」的旧审计行不被误改
    assert ("profile.save", "妈妈", "") in rows, rows
    assert ("profile.rename", "妈妈", "老妈") in rows, rows


def test_rename_profile_cleans_legacy_chain(client_and_store):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("外祖母", {"age": "70"})
    store.rename_profile("外祖母", "妈妈")
    with store._lock, store._conn:
        for action, target, detail in (
            ("profile.rename", "外祖母", "妈妈"),
            ("metric_target.set", "外祖母·bp", "120/80"),
            ("profile.save", "外祖母", ""),
        ):
            store._conn.execute(
                "INSERT INTO audit_log(action, target, detail, created_at)"
                " VALUES (?, ?, ?, ?)",
                (action, target, detail, T),
            )
    assert client.patch(
        "/api/profiles/妈妈", json={"new_name": "妈妈2"}
    ).status_code == 200
    assert client.delete("/api/profiles/妈妈2").status_code == 200
    text = (
        str(client.get("/api/audit").json())
        + client.get("/api/audit/export.csv").text
        + str(store.export_data())
    )
    assert "外祖母" not in text


# ---------------------------------------------------------------- [17]
def test_delete_short_named_profile_keeps_long_chain(client_and_store):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈", {"age": "60"})
    store.save_profile("外祖母", {"age": "70"})
    store.rename_profile("外祖母", "妈妈")
    with store._lock, store._conn:
        for action, target, detail in (
            ("profile.rename", "外祖母", "妈妈"),
            ("profile.save", "外祖母", ""),
            ("metric_target.set", "外祖母·bp", "120/80"),
        ):
            store._conn.execute(
                "INSERT INTO audit_log(action, target, detail, created_at)"
                " VALUES (?, ?, ?, ?)",
                (action, target, detail, T),
            )
    assert client.delete("/api/profiles/妈").status_code == 200
    assert client.delete("/api/profiles/妈妈").status_code == 200
    text = (
        str(client.get("/api/audit").json())
        + client.get("/api/audit/export.csv").text
        + str(store.export_data())
    )
    assert "外祖母" not in text


# ---------------------------------------------------------------- [18]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦到后背有点红",
        "孕8周，擦到后跟有点红",
        "孕8周，擦到锁骨有点红",
        "孕8周，擦到指甲有点红",
        "孕8周，擦到臀部有点红",
        "孕8周，擦到肋骨有点红",
        "孕8周，擦到背部有点红",
        "孕8周，擦到头发有点红",
        "孕8周，擦伤的地方有点红",
    ],
)
def test_wipe_window_site_words_complete(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [19]
@pytest.mark.parametrize("text", [
    "擦到额头有点红",
    "擦到腰部发红",
    "擦到后背有点红",
])
def test_complaint_discharge_wipe_site_not_bleeding_in_history(text):
    assert _red(
        text, {"history": "孕20周，之前有褐色分泌物"}
    )["level"] == "none", text


def test_complaint_discharge_positive_control():
    assert "孕产期出血" in _matches(
        "内裤有点粉色", {"history": "孕20周，之前有褐色分泌物"}
    )


# ---------------------------------------------------------------- [21]
def test_individual_bp_target_overview_matches_insights(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("old", {"age": "70"})
    store.set_metric_target("old", "bp", 150, 100)
    client.post("/api/metrics", json={
        "profile": "old", "metric": "bp", "value1": 151,
        "value2": 90, "measured_at": _d(-2) + "T08:00",
    })
    client.post("/api/metrics", json={
        "profile": "old", "metric": "bp", "value1": 149,
        "value2": 100, "measured_at": _d(-1) + "T08:00",
    })
    overview = client.get("/api/family/overview?days=7").json()
    member = next(
        p for p in overview["profiles"] if p["name"] == "old"
    )
    attention = member.get("attention") or {}
    assert attention.get("level") == "warning", attention
    insights = client.get(
        "/api/health/insights?days=30&profile=old"
    ).json()["insights"]
    bp_item = next(
        i for i in insights if i["key"] == "metric_bp"
    )
    assert bp_item["level"] == "warning"


# ---------------------------------------------------------------- [22]
def test_family_severe_symptom_insight_lists_all_members(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    for name, symptom, severity in (
        ("m1", "severe1", 8),
        ("m2", "severe2", 9),
        ("m3", "severe3", 7),
        ("m4", "severe4", 8),
    ):
        store.save_profile(name, {"age": "40"})
        store.add_symptom(
            name, symptom, severity, _d(-1) + "T08:00", ""
        )
    insights = client.get("/api/health/insights?days=30").json()[
        "insights"
    ]
    severe = next(
        i for i in insights if i["key"] == "symptoms_severe"
    )
    for member in ("m1", "m2", "m3", "m4"):
        assert member in severe["detail"], severe["detail"]
    report = client.get("/api/reports/weekly?days=30").json()
    assert len(report["symptoms"]["severe_items"]) == 4


# ---------------------------------------------------------------- [23]
def test_handle_launch_action_detects_open_session_takeover():
    source = _app_js()
    func = _func_slice(source, "async function handleLaunchAction(")
    assert "pendingSessionCreateMeta = createMeta;" in func
    assert "launchHandled" in func
    assert "&& !launchHandled" in func


# ---------------------------------------------------------------- [24]
def test_delete_metric_target_normalizes_profile_for_audit(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    store.set_metric_target("妈妈", "bp", 130, 85)
    with store._lock, store._conn:
        store._conn.execute(
            "INSERT INTO audit_log(action, target, detail, created_at)"
            " VALUES (?, ?, ?, ?)",
            ("metric_target.set", "妈妈·bp", "130/85", T),
        )
    resp = client.delete("/api/metric-targets/bp?profile=%20妈妈%20")
    assert resp.status_code == 200, resp.text
    targets = [
        str(r["target"])
        for r in store._conn.execute(
            "SELECT target FROM audit_log WHERE action = 'metric_target.set'"
        ).fetchall()
    ]
    assert "妈妈·bp" not in targets, targets


# ---------------------------------------------------------- 复核回归用例
def test_review_menstrual_cues_do_not_normalize_relative_events():
    # 复核 [1][3]：「姨妈刚结束化疗/的华法林吃完了/定期复查」不能
    # 因新线索被归一为月经而放过家属分句
    assert _red(
        "发烧了", {"history": "姨妈刚结束化疗"}
    )["level"] == "none"
    assert check_medication_safety(
        "姨妈的华法林吃完了，我能吃布洛芬吗", {}
    )["level"] == "none"
    assert "化疗" not in _active_medical_text(
        {"history": "姨妈刚结束化疗"}, False
    )
    from core.triage import _normalize_menstrual_nicknames
    assert _normalize_menstrual_nicknames("姨妈定期复查") == "姨妈定期复查"
    assert _normalize_menstrual_nicknames("姨妈近期住院") == "姨妈近期住院"
    # 真正的月经短语仍归一
    assert _normalize_menstrual_nicknames("姨妈刚结束") == "月经刚结束"
    assert _normalize_menstrual_nicknames("姨妈期") == "月经期"


def test_review_laikua_yima_left_boundary():
    # 复核 [3]：「原来/后来/本来」中的「来姨妈」不是动词短语
    for text in (
        "我后来姨妈一直在吃华法林，我能吃布洛芬吗",
        "原来姨妈在吃阿司匹林，我能吃布洛芬吗",
    ):
        assert check_medication_safety(text, {})["level"] == "none", text
    assert "月经" not in _patient_medication_text("原来姨妈在吃阿司匹林")
    assert "华法林" not in _active_medical_text(
        {"history": "后来姨妈一直在吃华法林"}, False
    )


def test_review_child_negation_does_not_eat_adverbs():
    # 复核 [2]：不小心/不停地/不得已/特别不是否定受益
    assert "华法林与非甾体抗炎药" in _alerts(
        "孩子奶奶不小心给孩子吃多了华法林，现在发烧了能吃布洛芬吗",
        {"age": "3岁"},
    )
    assert "抗凝治疗期间头部外伤" in _matches(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": "孩子奶奶不小心给他吃多了华法林"},
    )
    assert "华法林与非甾体抗炎药" in _alerts(
        "孩子奶奶不停地给孩子喂华法林，能吃布洛芬吗",
        {"age": "3岁"},
    )


def test_review_auto_followup_moved_copy_restored(tmp_path):
    # 复核 [4]：自动复诊预约改挂后重导备份仍须在原档案补回恢复副本
    src = _store(tmp_path, "s4src")
    try:
        src._now = lambda: T
        src.save_profile("Bob", {"age": "60"})
        src.save_profile("Alice", {"age": "30"})
        d = _d(20)
        visit = src.add_visit_record(
            "Bob", visit_date=T[:10], diagnosis="高血压",
            next_followup_date=d,
        )
        vid = int(visit["id"])
        appt = src.add_appointment(
            "Bob", "复诊：高血压", scheduled_at=d + "T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=vid,
        )
        aid = int(appt["id"])
        rem = src.add_reminder(
            "复诊：高血压", d, note=f"复诊 {d} 内科",
            profile="Bob", appointment_id=aid,
        )
        rid = int(rem["id"])
        src.set_visit_followup_links(vid, aid, rid)
        backup = src.export_data()
    finally:
        src.close()
    dst = _store(tmp_path, "s4dst")
    try:
        dst._now = lambda: T
        dst.import_data(copy.deepcopy(backup))
        dst._now = lambda: T2
        dst.update_appointment_partial(
            int(appt["id"]), profile="Alice"
        )
        result = dst.import_data(copy.deepcopy(backup))
        assert result["appointments"] == 1
        restored_visit = dst.get_visit_record(int(visit["id"]))
        assert int(restored_visit["followup_appointment_id"]) != 0
        assert int(restored_visit["followup_reminder_id"]) != 0
        bobs = [
            item for item in dst.list_appointments("Bob")
            if item.get("status") == "upcoming"
        ]
        assert len(bobs) == 1, bobs
    finally:
        dst.close()


def test_review_wipe_pre_site_injury_context():
    # 复核 [7]：擦伤部位在前、后面接纸上/内裤时仍按擦伤排除
    for text in (
        "孕8周，擦伤手臂后纸上有点粉色",
        "孕8周，擦伤膝盖后纸上有点粉色",
        "孕8周，擦伤额头后纸上有点粉色",
        "孕8周，擦破手背后纸上有点粉色",
        "孕8周，擦伤手臂后内裤有点粉色",
    ):
        assert _red(text)["level"] == "none", text
    assert "孕产期出血" in _matches("孕8周，腰酸内裤有点粉色")


def test_review_edited_into_other_content_sibling_twin(tmp_path):
    # 复核 [8]：候选被编辑成内容不同兄弟的完全孪生时仍宁重复勿丢
    st = _store(tmp_path, "s8rev")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "30"})
        backup = {"reminders": [
            dict(_rem("妈妈", "复查", "n1"), id=10, due_at="2026-12-01"),
            dict(_rem("妈妈", "复查", "n2"), id=11, due_at="2026-12-02"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        st._now = lambda: T2
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        aid = next(int(r["id"]) for r in rows if r["note"] == "n1")
        st.update_reminder(aid, due_at="2026-12-02", note="n2")
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = [
            (str(r["due_at"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT due_at, note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert len(rows) == 3, rows
        assert ("2026-12-01", "n1") in rows, rows
    finally:
        st.close()


def test_review_same_day_time_reschedule_keeps_tombstone(
    client_and_store,
):
    # 复核 [9]：同日只改时间不是跨日改期，旧墓碑不能复活已删提醒
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d = _d(30)
    store.import_data({"visit_records": [{
        "id": 1, "profile": "妈妈", "appointment_id": 0,
        "visit_date": T[:10], "department": "内科",
        "doctor": "张医生", "facility": "", "diagnosis": "高血压",
        "advice": "", "prescription": "", "next_followup_date": d,
        "followup_appointment_id": 0, "followup_reminder_id": 0,
        "note": "", "created_at": T, "updated_at": T,
    }]})
    resp = client.post("/api/visits/1/schedule-followup")
    aid = int((resp.json().get("appointment") or {})["id"])
    rid = int((resp.json().get("reminder") or {})["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "DELETE FROM app_state WHERE key = ?",
            (f"reminder_deleted_plan_{aid}",),
        )
    store.set_app_state(f"reminder_deleted_{aid}", "2026-06-01T08:00:00")
    store._now = lambda: T2
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d + "T10:00"},
    ).status_code == 200
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    assert resp.json().get("reminder_created") is False
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert pending == []


def test_review_profile_chain_skips_rebuilt_existing_profile(
    client_and_store,
):
    # 复核 [10]：旧名被重建为现存档案时，改名/删除当前档案不能误清
    # 同名旧链另一端的现存档案审计
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    store.rename_profile("妈妈", "母亲")
    with store._lock, store._conn:
        for action, target, detail in (
            ("profile.rename", "妈妈", "母亲"),
            ("metric_target.set", "母亲·bp", "130/85"),
            ("profile.save", "母亲", ""),
        ):
            store._conn.execute(
                "INSERT INTO audit_log(action, target, detail, created_at)"
                " VALUES (?, ?, ?, ?)",
                (action, target, detail, T),
            )
    store.save_profile("妈妈", {"age": "40"})
    assert client.patch(
        "/api/profiles/妈妈", json={"new_name": "外婆"}
    ).status_code == 200
    rows = [
        (str(r["action"]), str(r["target"]), str(r["detail"]))
        for r in store._conn.execute(
            "SELECT action, target, detail FROM audit_log"
        ).fetchall()
    ]
    assert ("metric_target.set", "母亲·bp", "130/85") in rows, rows
    assert ("profile.save", "母亲", "") in rows, rows


def test_review_family_insight_limit_counts_bp_peak_members(
    client_and_store,
):
    # 复核 [11]：只产生 metric_bp_single 的成员同样计入家庭动态上限
    client, store = client_and_store
    store._now = lambda: T
    for i in range(1, 26):
        name = f"m{i:02d}"
        store.save_profile(name, {"age": "50"})
        store.add_metric(
            name, "bp", 175, 105, measured_at=_d(-1) + "T08:00"
        )
    store.save_profile("sym", {"age": "50"})
    store.add_symptom("sym", "胸痛", 9, _d(-1) + "T08:00", "")
    insights = client.get("/api/health/insights?days=30").json()[
        "insights"
    ]
    assert len(insights) > 24
    assert any(i["key"] == "symptoms_severe" for i in insights)
    assert any("m25" in i["title"] for i in insights)


def test_review_stopped_bleeding_previous_sentence_gum_context():
    # 复核 [12]：上一句的牙龈出血语境在句号/分号后仍有效
    assert detect_red_flags(
        "孕8周，牙龈出血。现在已经不出血了", {}
    )["level"] == "none"
    assert detect_red_flags(
        "孕8周，牙龈出血；现在已经不出血了", {}
    )["level"] == "none"
    assert "孕产期出血" in (
        detect_red_flags(
            "孕8周，阴道出血。现在已经不出血了", {}
        ).get("matches") or []
    )
