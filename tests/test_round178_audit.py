# -*- coding: utf-8 -*-
"""第一百七十八轮审查修复的回归测试。"""
import copy
import json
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
        "现在已经不出血了",
        "现在没有出血了",
        "没再流血了",
        "已经不流血了",
    ],
)
def test_history_pregnancy_stopped_bleeding(text):
    # 妊娠只写在档案病史时，曾出血已停仍需排查（第一百七十八轮 [1]）
    assert "孕产期出血" in _matches(text, {"history": "孕8周"}), text


@pytest.mark.parametrize(
    "text",
    ["现在没有出血", "不再流血了", "目前未出血"],
)
def test_history_pregnancy_bleeding_negation_control(text):
    assert _red(text, {"history": "孕8周"})["level"] == "none", text


@pytest.mark.parametrize(
    "text",
    [
        "牙龈现在已经不出血了",
        "鼻子现在已经不出血了",
        "嘴巴现在已经不出血了",
        "牙刷/刷牙时出血了，现在已经不出血了",
    ],
)
def test_history_pregnancy_gum_stopped_bleeding_control(text):
    # 牙龈/鼻等非妊娠部位已止血不能误报（第178轮复核 [3]）
    assert _red(text, {"history": "孕8周"})["level"] == "none", text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    ("question", "title"),
    [
        ("姨妈期间吃华法林，能吃布洛芬吗", "华法林与非甾体抗炎药"),
        ("姨妈期间吃阿司匹林，能吃布洛芬吗", "重复使用非甾体抗炎药"),
    ],
)
def test_bare_yima_medication_safety(question, title):
    assert title in _alerts(question, {}), question


def test_bare_yima_medication_controls():
    assert _patient_medication_text(
        "姨妈期间吃华法林，能吃布洛芬吗"
    ) == "月经期间吃华法林，能吃布洛芬吗"
    # 亲戚义不归一，仍按家属用药过滤
    assert check_medication_safety(
        "姨妈在吃华法林，我能吃布洛芬吗", {}
    )["level"] == "none"


# ---------------------------------------------------------------- [3]
def test_twin_edited_deleted_reimport_no_resurrect(tmp_path):
    # 同秒孪生尾字段相同，改一删一后重导不能抢错行/复活旧内容
    # （第一百七十八轮 [3]）
    src = _store(tmp_path, "s178a-src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {"age": "30"})
        src.add_symptom("妈妈", "咳嗽", 3, "2026-05-01T09:00", "")
        src.add_symptom("妈妈", "发热", 3, "2026-05-01T09:00", "")
        backup = src.export_data()
    finally:
        src.close()
    dst = _store(tmp_path, "s178a-dst")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {"age": "30"})
        assert dst.import_data(copy.deepcopy(backup))["symptoms"] == 2
        dst._now = lambda: "2026-06-01T09:00:00"
        dst._conn.execute(
            "UPDATE symptoms SET symptom='发热',"
            " updated_at='2026-06-01T09:00:00' WHERE id=1"
        )
        dst._conn.execute("DELETE FROM symptoms WHERE id=2")
        dst._conn.commit()
        assert dst.import_data(copy.deepcopy(backup))["symptoms"] == 1
        rows = [
            (int(r["id"]), str(r["symptom"]))
            for r in dst._conn.execute(
                "SELECT id, symptom FROM symptoms ORDER BY id"
            ).fetchall()
        ]
        assert rows[0] == (1, "发热"), rows
        assert [symptom for _, symptom in rows] == ["发热", "发热"]
        assert dst.import_data(copy.deepcopy(backup))["symptoms"] == 0
        count = dst._conn.execute(
            "SELECT COUNT(*) FROM symptoms"
        ).fetchone()[0]
        assert int(count) == 2
    finally:
        dst.close()


# ---------------------------------------------------------------- [4]
def test_schedule_followup_stale_tombstone_creates_reminder(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    store.import_data({"visit_records": [{
        "id": 1, "profile": "妈妈", "appointment_id": 0,
        "visit_date": T[:10], "department": "内科", "doctor": "张医生",
        "facility": "", "diagnosis": "高血压", "advice": "",
        "prescription": "", "next_followup_date": d1,
        "followup_appointment_id": 0, "followup_reminder_id": 0,
        "note": "", "created_at": T, "updated_at": T,
    }]})
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    aid = int((resp.json().get("appointment") or {})["id"])
    rid = int((resp.json().get("reminder") or {})["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d2 + "T09:00"},
    ).status_code == 200
    resp3 = client.post("/api/visits/1/schedule-followup")
    assert resp3.status_code == 200, resp3.text
    body = resp3.json()
    assert body.get("reminder_created") is True
    reminder = body.get("reminder") or {}
    assert int(reminder.get("appointment_id") or 0) == aid
    due = (
        datetime.strptime(d2, "%Y-%m-%d") - timedelta(days=1)
    ).strftime("%Y-%m-%d")
    assert reminder.get("due_at") == due
    assert store.get_app_state(f"reminder_deleted_{aid}") == ""
    assert store.get_app_state(f"reminder_deleted_plan_{aid}") == ""


# ---------------------------------------------------------------- [5]
def test_proxy_appended_loopback_rotation_budget(monkeypatch, tmp_path):
    token = "r178-secret-token-0123456789"
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", token)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    store = _store(tmp_path, "s178p")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    monkeypatch.setattr(
        api_server, "auth_failure_limiter",
        SlidingWindowLimiter(10, window=300),
    )
    # 轮换总预算 11：伪造地址 A 用掉 10 次后，换 B 只能再比较 1 次
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(11, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_ipv6_global",
        SlidingWindowLimiter(100, window=300),
    )
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 56201),
    )

    def hit(xff):
        return client.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": "bad-guess",
                "X-Forwarded-For": xff,
            },
        ).status_code

    try:
        # 先让一个正确令牌客户端拿到短期凭证，验证预算耗尽后仍有凭证直通
        proof_headers = {
            "X-Medix-Token": token,
            "X-Forwarded-For": "198.51.100.9",
        }
        assert client.get(
            "/api/sessions", headers=proof_headers
        ).status_code == 200
        codes_a = [hit("198.51.100.1") for _ in range(11)]
        assert codes_a[:10] == [401] * 10
        assert codes_a[10] == 429
        codes_b = [hit("198.51.100.2") for _ in range(4)]
        assert codes_b[0] == 401
        assert codes_b[1:] == [429, 429, 429]
        # 轮换总预算耗尽：新来源的裸令牌比较被 429 挡住
        assert hit("198.51.100.3") == 429
        # 已持凭证的正确令牌客户端仍直通
        assert client.get(
            "/api/sessions", headers=proof_headers
        ).status_code == 200
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        store.close()


# ---------------------------------------------------------------- [6]
def test_web_external_deleted_profile_detaches_session():
    source = _app_js()
    func = _func_slice(source, "function refreshProfileOptions(")
    marker = func.index("所选档案已不存在")
    tail = func[marker:marker + 800]
    assert "sessionId && !pendingSessionReset && !deepLinkedSession" in tail
    assert "detachSessionForProfileChange()" in tail


# ---------------------------------------------------------------- [7][10]
@pytest.mark.parametrize(
    "neg",
    ["不能", "不要", "不可以", "千万别", "千万不要", "禁止", "拒绝",
     "不准", "不许"],
)
def test_child_receiver_multi_char_negation(neg):
    history = f"孩子奶奶{neg}让他吃华法林"
    assert _red(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": history},
    )["level"] == "none", history
    question = f"孩子奶奶{neg}让他吃华法林，能吃布洛芬吗"
    assert check_medication_safety(
        question, {"age": "3岁"}
    )["level"] == "none", question
    q2 = f"孩子奶奶{neg}给他吃华法林，孩子今天头撞到门框"
    assert _red(q2, {"age": "5岁"})["level"] == "none", q2
    q3 = f"孩子奶奶{neg}给他吃华法林，孩子今天发烧能吃布洛芬吗"
    assert check_medication_safety(
        q3, {"age": "5岁"}
    )["level"] == "none", q3


def test_child_receiver_positive_still_kept():
    assert _red(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": "孩子奶奶给他吃了华法林"},
    )["level"] == "emergency"
    assert "华法林与非甾体抗炎药" in _alerts(
        "孩子奶奶给他吃了华法林，能吃布洛芬吗", {"age": "3岁"}
    )


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦到腰部发红",
        "孕8周，擦到额头有点红",
        "孕8周，擦到下巴发红",
        "孕8周，擦到破皮有点红",
        "孕8周，擦到眼角发红",
        "孕8周，腰部擦到发红",
        "孕8周，额头擦出来有点粉色",
    ],
)
def test_wipe_body_site_not_pregnancy_bleeding(text):
    assert _red(text)["level"] == "none", text


@pytest.mark.parametrize("text", ["孕8周，擦出来粉色", "孕8周，擦到一点粉色"])
def test_wipe_discharge_result_complement_still_positive(text):
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "白带多，肚子不舒服，有点粉色",
        "白带有点多，腰酸，有点粉色",
        "白带多，腰酸，带点红",
    ],
)
def test_discharge_color_across_comma_with_symptom_clause(text):
    # 共享窗口不能因独立症状小句被截断（第178轮复核 [1]）
    assert "孕产期出血" in _matches(text, {"history": "孕8周"}), text


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "question",
    [
        "I have been off work for a week and I stopped warfarin"
        " two years ago. Can I take ibuprofen?",
        "I've been off sick for a week, stopped warfarin two years ago,"
        " can I take ibuprofen?",
        "I've been off school for a week and I stopped warfarin"
        " two years ago. Can I take ibuprofen?",
    ],
)
def test_english_off_non_medication_object(question):
    assert check_medication_safety(question, {})["level"] == "none"


@pytest.mark.parametrize(
    "question",
    [
        "I have been off warfarin for two days, can I take ibuprofen?",
        "I came off warfarin a week ago. Can I take ibuprofen?",
        "I've been off warfarin therapy for 3 days."
        " Can I take ibuprofen?",
        "I came off warfarin treatment a week ago."
        " Can I take ibuprofen?",
        "I've been off warfarin therapy since last week."
        " Can I take ibuprofen?",
    ],
)
def test_english_off_warfarin_still_recent(question):
    assert check_medication_safety(question, {})["level"] == "warning"


# ---------------------------------------------------------------- [11]
def test_import_origin_truncated_flag_not_reset(tmp_path):
    store = _store(tmp_path, "s178b")
    try:
        store._now = lambda: T
        store.save_profile("妈妈", {"age": "30"})
        meds = [
            {"id": i, "profile": "妈妈", "name": "药%d" % i,
             "dose": "1mg", "frequency": "每日一次", "note": "",
             "active": True, "created_at": T, "updated_at": T}
            for i in range(1, 4201)
        ]
        store.import_data({"source_id": "a" * 32, "medications": meds})
        assert "1" not in store._get_import_origin_map("medications")
        assert store.get_app_state(
            "import_origin_truncated:medications"
        ) == "1"
        # 后续未再触发裁剪的小导入不能把标记清回 0
        store.import_data({
            "source_id": "b" * 32,
            "medications": [],
            "profiles": [{"name": "妈妈", "context": {"age": "30"}}],
        })
        assert store.get_app_state(
            "import_origin_truncated:medications"
        ) == "1"
        with store._lock, store._conn:
            store._conn.execute(
                "UPDATE medications SET dose = '20mg',"
                " updated_at = '2026-06-02T09:00:00' WHERE id = 1"
            )
        backup = {
            "source_id": "c" * 32,
            "medications": [
                {"id": 1, "profile": "妈妈", "name": "药1",
                 "dose": "1mg", "frequency": "每日一次", "note": "",
                 "active": True, "created_at": T,
                 "updated_at": T},
            ],
        }
        added = store.import_data(backup).get("medications")
        rows = store._conn.execute(
            "SELECT dose FROM medications WHERE name = '药1'"
        ).fetchall()
        doses = sorted(str(r["dose"]) for r in rows)
        assert added == 1
        assert doses == ["1mg", "20mg"]
    finally:
        store.close()


# ---------------------------------------------------------------- [12]
def test_duplicate_pk_equivalent_rows_imported(tmp_path):
    store = _store(tmp_path, "s178c-m")
    try:
        store._now = lambda: T
        store.save_profile("妈妈", {"age": "30"})
        base = {
            "id": 1, "profile": "妈妈", "metric": "weight",
            "value1": 60, "measured_at": "2026-05-01T09:00",
            "created_at": T, "updated_at": T,
        }
        dup = dict(base, value1=61)
        backup = {
            "health_metrics": [
                copy.deepcopy(base), copy.deepcopy(dup), copy.deepcopy(dup),
            ]
        }
        assert store.import_data(copy.deepcopy(backup))["metrics"] == 3
        first = store._conn.execute(
            "SELECT COUNT(*) FROM health_metrics"
        ).fetchone()[0]
        assert int(first) == 3
        assert store.import_data(copy.deepcopy(backup))["metrics"] == 0
        assert store.import_data(copy.deepcopy(backup))["metrics"] == 0
        count = store._conn.execute(
            "SELECT COUNT(*) FROM health_metrics"
        ).fetchone()[0]
        assert int(count) == 3
    finally:
        store.close()

    store = _store(tmp_path, "s178c-s")
    try:
        store._now = lambda: T
        store.save_profile("妈妈", {"age": "30"})
        cough = {
            "id": 1, "profile": "妈妈", "symptom": "咳嗽",
            "severity": 3, "note": "", "recorded_at": "2026-05-01T09:00",
            "created_at": T, "updated_at": T,
        }
        fever = dict(cough, symptom="发热")
        backup = {"symptoms": [
            copy.deepcopy(cough), copy.deepcopy(fever), copy.deepcopy(fever),
        ]}
        assert store.import_data(copy.deepcopy(backup))["symptoms"] == 3
        assert store.import_data(copy.deepcopy(backup))["symptoms"] == 0
        count = store._conn.execute(
            "SELECT COUNT(*) FROM symptoms"
        ).fetchone()[0]
        assert int(count) == 3
    finally:
        store.close()


# ---------------------------------------------------------------- [13]
def test_restore_cancelled_appointment_stale_tombstone_creates_reminder(
    client_and_store,
):
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    store.import_data({"visit_records": [{
        "id": 1, "profile": "妈妈", "appointment_id": 0,
        "visit_date": T[:10], "department": "内科", "doctor": "张医生",
        "facility": "", "diagnosis": "高血压", "advice": "",
        "prescription": "", "next_followup_date": d1,
        "followup_appointment_id": 0, "followup_reminder_id": 0,
        "note": "", "created_at": T, "updated_at": T,
    }]})
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    aid = int((resp.json().get("appointment") or {})["id"])
    rid = int((resp.json().get("reminder") or {})["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d2 + "T09:00"},
    ).status_code == 200
    assert client.patch(
        "/api/visits/1", json={"next_followup_date": d2}
    ).status_code == 200
    resp4 = client.patch(
        f"/api/appointments/{aid}", json={"status": "upcoming"}
    )
    assert resp4.status_code == 200, resp4.text
    pending = store._conn.execute(
        "SELECT id, appointment_id, due_at FROM reminders WHERE done=0"
    ).fetchall()
    assert len(pending) == 1, [tuple(r) for r in pending]
    assert int(pending[0]["appointment_id"] or 0) == aid
    due = (
        datetime.strptime(d2, "%Y-%m-%d") - timedelta(days=1)
    ).strftime("%Y-%m-%d")
    assert str(pending[0]["due_at"]) == due
    link = store._conn.execute(
        "SELECT followup_reminder_id FROM visit_records WHERE id=1"
    ).fetchone()
    assert int(link["followup_reminder_id"] or 0) == int(pending[0]["id"])


# ---------------------------------------------------------------- [14]
def test_bucket_address_aggregates_ipv4_loopback():
    assert api_server._bucket_address("127.0.0.2") == "127.0.0.1"
    assert api_server._bucket_address("127.0.0.5") == "127.0.0.1"
    assert api_server._bucket_address("::ffff:127.0.0.9") == "127.0.0.1"
    # 双栈回环 ::1 与 IPv4 回环聚合到同一键（第178轮复核 [8]）
    assert api_server._bucket_address("::1") == "127.0.0.1"
    assert api_server._bucket_address("192.168.1.5") == "192.168.1.5"


def test_proxy_rotation_key_dual_stack_loopback(monkeypatch):
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")

    class _Peer:
        def __init__(self, host):
            self.host = host

    class _Req:
        def __init__(self, host):
            self.client = _Peer(host)

    assert api_server._proxy_appended_rotation_key(
        _Req("::1")
    ) == api_server._proxy_appended_rotation_key(_Req("127.0.0.1"))


# ---------------------------------------------------------------- [15]
def test_family_overview_bp_uses_grade_window(client_and_store):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "60"})
    day50 = (datetime.now() - timedelta(days=50)).strftime("%Y-%m-%d")
    yday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    store.add_metric("妈妈", "bp", 150, 95, measured_at=day50 + "T09:00")
    store.add_metric("妈妈", "bp", 120, 78, measured_at=yday + "T09:00")
    data = client.get("/api/family/overview?days=7").json()
    labels = [
        (p.get("attention") or {}).get("label") or ""
        for p in data.get("profiles", [])
    ]
    assert all("血压偏高" not in label for label in labels), labels
    # 近 30 天内超标仍需提示
    day10 = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    store.add_metric("妈妈", "bp", 145, 92, measured_at=day10 + "T09:00")
    data2 = client.get("/api/family/overview?days=7").json()
    labels2 = [
        (p.get("attention") or {}).get("label") or ""
        for p in data2.get("profiles", [])
    ]
    assert any("血压偏高" in label for label in labels2), labels2


# ---------------------------------------------------------------- [16]
def test_weekly_report_earliest_same_minute(client_and_store):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "30"})
    day = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    r1 = client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "weight", "value1": 60,
        "measured_at": day + "T09:00",
    })
    r2 = client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "weight", "value1": 63,
        "measured_at": day + "T09:00",
    })
    assert r1.status_code == 200 and r2.status_code == 200
    insights = client.get(
        "/api/health/insights?profile=妈妈&days=30"
    ).json()
    keys = [item.get("key") for item in insights.get("insights", [])]
    assert "metric_weight_change" in keys, insights
    rep = client.get("/api/reports/weekly?profile=妈妈&days=7").json()
    rows = [
        m for m in (rep.get("metrics") or {}).get("by_metric", [])
        if m.get("metric") == "weight"
    ]
    assert rows, rep.get("metrics")
    earliest = rows[0].get("earliest") or {}
    latest = rows[0].get("latest") or {}
    assert float(earliest.get("value1")) == 60.0
    assert float(latest.get("value1")) == 63.0


# ---------------------------------------------------------------- [17]
def test_web_new_session_takeover_keeps_profile():
    source = _app_js()
    assert "async function startNewSession() {" in source
    assert "let pendingSessionCreateMeta = null;" in source
    start_func = _func_slice(source, "async function startNewSession()")
    assert "pendingSessionCreateMeta = createMeta;" not in start_func
    assert "createMeta.seq = seq;" in start_func
    detach_func = _func_slice(
        source, "async function detachSessionForProfileChange()"
    )
    assert "await startNewSession();" in detach_func
    apply_func = _func_slice(source, "async function applySelectedProfile(")
    assert "const createMeta = {};" in apply_func
    assert "const detachMeta = {};" in apply_func
    assert "pendingSessionCreateMeta = createMeta;" in apply_func
    assert "pendingSessionCreateMeta = detachMeta;" in apply_func
    assert "typeof createMeta.seq === 'number'" in apply_func
    assert "typeof detachMeta.seq === 'number'" in apply_func


# ---------------------------------------------------------------- [18]
def test_web_update_draft_profile_syncs_overflow():
    source = _app_js()
    func = _func_slice(source, "function updateDraftProfile(")
    assert "readDraftOverflow()" in func
    assert "DRAFT_OVERFLOW_KEY" in func
    assert "DELETED_DRAFT_PROFILE" in func
    assert "overflow.profile === oldName" in func


# ---------------------------------------------------------------- [19]
def test_delete_renamed_profile_redacts_old_audit_names(client_and_store):
    client, store = client_and_store
    store._now = lambda: T
    assert store.save_profile("旧名字", {"age": "60"})
    assert store.rename_profile("旧名字", "新名字")
    with store._lock, store._conn:
        for action, target, detail in (
            ("profile.save", "旧名字", ""),
            ("profile.delete", "旧名字", ""),
            ("profile.rename", "旧名字", "新名字"),
        ):
            store._conn.execute(
                "INSERT INTO audit_log(action, target, detail, created_at)"
                " VALUES (?, ?, ?, ?)",
                (action, target, detail, T),
            )
    assert client.delete("/api/profiles/新名字").status_code == 200
    audit = str(client.get("/api/audit").json())
    csv_text = client.get("/api/audit/export.csv").text
    exported = str(store.export_data())
    assert "旧名字" not in audit
    assert "旧名字" not in csv_text
    assert "旧名字" not in exported


# ---------------------------------------------------------------- [20]
@pytest.mark.parametrize(
    "text",
    [
        "姨妈昨天没来我家吃饭，我今天有点褐色分泌物",
        "姨妈没来我家，我今天有点褐色分泌物",
        "姨妈没来打牌，我今天有点褐色分泌物",
    ],
)
def test_bare_yima_relative_sense_not_amenorrhea(text):
    assert _red(text)["level"] == "none", text


def test_bare_yima_relative_sense_history_not_normalized():
    kept = _active_medical_text({"history": "姨妈没来我家"}, False)
    # 亲戚义保持原词（随后按家属分句过滤），不归一成停经
    assert "月经" not in kept
    # 真实停经语境仍归一
    assert "月经" in _active_medical_text(
        {"history": "姨妈推迟一周"}, False
    )


# ---------------------------------------------------------------- [21]
def test_web_restore_deleted_drafts_keeps_mixed_overflow_profile():
    source = _app_js()
    func = _func_slice(source, "function restoreDeletedDraftTexts(")
    assert "previousOverflowProfile" in func
    assert "writtenOverflowProfile" in func
    assert "__mixed_draft__" in func


# ---------------------------------------------------------------- [22]
def test_family_overview_daily_totals_grade_window(client_and_store):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "62"})
    store.set_metric_target("妈妈", "steps", 8000)
    day20 = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d")
    store.add_metric("妈妈", "steps", 3000, measured_at=day20 + "T10:00")
    data = client.get("/api/family/overview?days=7").json()
    members = [
        p for p in data.get("profiles", []) if p.get("name") == "妈妈"
    ]
    assert members, data.get("profiles")
    attention = members[0].get("attention") or {}
    assert attention.get("level") == "warning", attention
    steps = [
        m for m in members[0].get("metrics", [])
        if m.get("metric") == "steps"
    ]
    assert steps
    assert steps[0].get("over_target") is True
    assert float(steps[0].get("daily_judged_total")) == 3000.0


# ---------------------------------------------------------------- [23]
def test_weekly_report_include_previous_false_ignores_continued(
    client_and_store,
):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "30"})
    ten_days_ago = (
        datetime.now() - timedelta(days=10)
    ).strftime("%Y-%m-%dT09:00:00")
    store._now = lambda: ten_days_ago
    store.ensure_session("S-OLD", "旧会话", "妈妈")
    store.save_exchange("S-OLD", "头晕", "建议休息", {}, "妈妈")
    store._now = lambda: datetime.now().strftime("%Y-%m-%dT10:00:00")
    store.save_exchange("S-OLD", "还是头晕", "复诊", {}, "妈妈")
    rep = client.get(
        "/api/reports/weekly?profile=妈妈&days=7&include_previous=false"
    ).json()
    consultations = rep.get("consultations") or {}
    assert consultations.get("count") == 1
    assert consultations.get("prev_count") == 0
    rep2 = client.get(
        "/api/reports/weekly?profile=妈妈&days=7&include_previous=true"
    ).json()
    assert (rep2.get("consultations") or {}).get("prev_count") == 1


# ---------------------------------------------------------------- [24]
def test_web_deep_link_empty_restore_marks_rendered():
    source = _app_js()
    func = _func_slice(
        source, "async function restoreCurrentSession("
    )
    marker = func.index("深链指向空会话：清掉本标签页上一患者的草稿")
    tail = func[marker:marker + 900]
    assert "renderedSessionId = expectedSession;" in tail


# ------------------------------------------------------- 第178轮复核回归
def test_synthetic_no_id_twin_reimport_no_duplicate(tmp_path):
    # 无 id 合成负键同秒孪生重导不得留下逐字段重复提醒
    # （第178轮复核 [4]）
    store = _store(tmp_path, "s178r4")
    try:
        store._now = lambda: T
        store.save_profile("妈妈", {"age": "30"})
        r1 = {
            "profile": "妈妈", "title": "复查", "due_at": "2026-12-08",
            "note": "n1", "advance_days": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }
        r2 = dict(r1, note="n2")
        backup = {"reminders": [copy.deepcopy(r1), copy.deepcopy(r2)]}
        assert store.import_data(copy.deepcopy(backup))["reminders"] == 2
        store._now = lambda: "2026-06-02T10:00:00"
        store.update_reminder(1, note="n2")
        store.update_reminder(2, due_at="2026-12-01")
        store._now = lambda: T
        assert store.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = [
            (str(r["note"]), str(r["due_at"]), int(r["advance_days"]))
            for r in store._conn.execute(
                "SELECT note, due_at, advance_days FROM reminders"
            ).fetchall()
        ]
        assert len(rows) == 3
        assert len(set(rows)) == 3, rows
        assert store.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        store.close()


def test_detached_empty_note_reminder_stale_tombstone(client_and_store):
    # 无日期备注的脱钩提醒删除也要记录计划日；改期恢复后旧计划
    # 墓碑不能压制新计划提醒（第178轮复核 [5]）
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    store.import_data({
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": d1 + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 1, "profile": "妈妈", "title": "带上医保卡",
            "due_at": d1, "session_id": "", "note": "",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "", "doctor": "",
            "facility": "", "diagnosis": "高血压", "advice": "",
            "prescription": "", "next_followup_date": d1,
            "followup_appointment_id": 1, "followup_reminder_id": 1,
            "note": "", "created_at": T, "updated_at": T,
        }],
    })
    assert client.delete("/api/reminders/1").status_code == 200
    assert store.get_app_state("reminder_deleted_1") != ""
    assert store.get_app_state("reminder_deleted_plan_1") == d1
    assert client.patch(
        "/api/appointments/1", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        "/api/appointments/1",
        json={"scheduled_at": d2 + "T09:00"},
    ).status_code == 200
    assert client.patch(
        "/api/visits/1", json={"next_followup_date": d2}
    ).status_code == 200
    resp = client.patch(
        "/api/appointments/1", json={"status": "upcoming"}
    )
    assert resp.status_code == 200, resp.text
    pending = store._conn.execute(
        "SELECT id, appointment_id, due_at FROM reminders WHERE done=0"
    ).fetchall()
    assert len(pending) == 1, [tuple(r) for r in pending]
    assert int(pending[0]["appointment_id"] or 0) == 1
    due = (
        datetime.strptime(d2, "%Y-%m-%d") - timedelta(days=1)
    ).strftime("%Y-%m-%d")
    assert str(pending[0]["due_at"]) == due


def test_legacy_missing_plan_tombstone_after_reschedule(client_and_store):
    # 升级前缺少计划日侧车键的旧墓碑：改期晚于墓碑写入时视为旧计划
    # 墓碑，恢复时应重建新计划提醒（第178轮复核 [5]）
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    store.import_data({
        "appointments": [{
            "id": 1, "profile": "妈妈", "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": d2 + "T09:00", "status": "cancelled",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 1,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "", "doctor": "",
            "facility": "", "diagnosis": "高血压", "advice": "",
            "prescription": "", "next_followup_date": d2,
            "followup_appointment_id": 1, "followup_reminder_id": 0,
            "note": "", "created_at": T, "updated_at": T,
        }],
    })
    store.set_app_state("reminder_deleted_1", "2026-06-01T08:00:00")
    store.set_app_state(
        "appointment_rescheduled_1",
        json.dumps({
            "previous": [d1], "last": "2026-06-02T08:00:00",
        }),
    )
    resp = client.patch(
        "/api/appointments/1", json={"status": "upcoming"}
    )
    assert resp.status_code == 200, resp.text
    pending = store._conn.execute(
        "SELECT appointment_id FROM reminders WHERE done=0"
    ).fetchall()
    assert len(pending) == 1, [tuple(r) for r in pending]
    assert int(pending[0]["appointment_id"] or 0) == 1


def test_delete_profile_audit_old_name_exact_match(client_and_store):
    # 旧档案名是另一现存档案名前缀时不能误改其审计行
    # （第178轮复核 [6]）
    client, store = client_and_store
    store._now = lambda: T
    assert store.save_profile("妈", {"age": "60"})
    assert store.save_profile("妈妈", {"age": "50"})
    assert store.rename_profile("妈", "母亲")
    with store._lock, store._conn:
        for action, target, detail in (
            ("profile.rename", "妈", "母亲"),
            ("profile.save", "妈", ""),
            ("profile.save", "妈妈", ""),
        ):
            store._conn.execute(
                "INSERT INTO audit_log(action, target, detail, created_at)"
                " VALUES (?, ?, ?, ?)",
                (action, target, detail, T),
            )
    assert client.delete("/api/profiles/母亲").status_code == 200
    rows = store._conn.execute(
        "SELECT action, target, detail FROM audit_log"
    ).fetchall()
    save_targets = [
        str(r["target"]) for r in rows if str(r["action"]) == "profile.save"
    ]
    # 现存档案「妈妈」的审计行保持原样，不被旧名「妈」前缀误伤
    assert "妈妈" in save_targets
    # 旧名「妈」的明文 target 已被清理
    assert "妈" not in [
        str(r["target"]) for r in rows
        if str(r["action"]) in ("profile.save", "profile.rename")
    ]
