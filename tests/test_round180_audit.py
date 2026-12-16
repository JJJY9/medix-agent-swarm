# -*- coding: utf-8 -*-
"""第一百八十轮审查修复的回归测试。"""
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
    _normalize_menstrual_nicknames,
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


# ---------------------------------------------------------------- [1][17]
@pytest.mark.parametrize(
    ("text", "context"),
    [
        ("孕20周，肚子疼擦纸有点粉色", None),
        ("腰酸擦纸有点粉色", {"history": "孕20周"}),
        ("手腕疼擦纸有点粉色", {"history": "孕20周"}),
        ("孕20周，肚子疼擦的时候有点粉色", None),
        ("孕8周，擦纸有点粉色", None),
    ],
)
def test_wipe_paper_anchor_not_blocked_by_prior_symptom_site(
    text, context
):
    # 第180轮 [1]：擦纸/擦的时候是擦拭检查，前面独立症状的部位词
    # （肚子疼/腰酸/手腕疼）不能按擦伤部位把孕产期出血排除
    assert "孕产期出血" in _matches(text, context), text


def test_wipe_paper_anchor_injury_controls():
    for text in (
        "孕20周，额头擦出来有点粉色",
        "孕8周，擦伤手臂后纸上有点粉色",
        "孕8周，擦到额头有点红",
        "孕8周，肚皮擦到发红",
    ):
        assert _red(text)["level"] == "none", text
    assert "孕产期出血" in _matches("孕8周，腰酸内裤有点粉色")


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦到左手有点红",
        "孕8周，擦到右手有点红",
        "孕8周，擦到颈部有点红",
        "孕8周，擦到腹部有点红",
        "孕8周，擦到肩部有点红",
        "孕8周，擦到面部有点红",
        "孕8周，擦到腋下有点红",
        "孕8周，擦到眼皮有点红",
        "孕8周，擦伤膝盖后过了一会儿纸上有点粉色",
    ],
)
def test_wipe_site_words_and_full_clause_window(text):
    # 第180轮 [17]：部位表补左手/颈部/腹部等；同分句前缀回看不再限 8 字
    assert _red(text)["level"] == "none", text


def test_wipe_site_controls_keep_discharge_positive():
    for text in (
        "孕8周，擦到额头有点红",
        "孕8周，擦伤膝盖后纸上有点粉色",
        "孕8周，擦破皮有点红",
        "孕8周，擦伤的地方有点红",
        "孕8周，腰部擦到发红",
    ):
        assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [2][18]
@pytest.mark.parametrize(
    "prefix",
    ["不得不先", "不能不直接", "不得不马上", "不能不先", "不得不赶紧"],
)
def test_child_receiver_double_negation_is_not_negated(prefix):
    # 第180轮 [2]：双重否定「不得不先/不能不直接」不是否定受益
    history = f"孩子奶奶{prefix}给他吃华法林"
    assert "抗凝治疗期间头部外伤" in _matches(
        "孩子今天头撞到桌角了", {"age": "3岁", "history": history}
    ), history
    assert "华法林与非甾体抗炎药" in _alerts(
        f"孩子奶奶{prefix}给他吃华法林，现在发烧了能吃布洛芬吗",
        {"age": "3岁"},
    )


@pytest.mark.parametrize(
    "prefix",
    ["没来得及", "还没来得及", "来不及", "没顾上", "顾不上", "没时间",
     "没想起来", "没空"],
)
def test_child_receiver_missed_dose_phrases_not_given(prefix):
    # 第180轮 [18]：没来得及/来不及/没顾上等未给药不算患儿服药
    history = f"孩子奶奶{prefix}给他吃华法林"
    assert _red(
        "孩子今天头撞到桌角了", {"age": "3岁", "history": history}
    )["level"] == "none", history
    assert _alerts(
        f"孩子奶奶{prefix}给他吃华法林，孩子发烧了能吃布洛芬吗",
        {"age": "3岁"},
    ) == [], prefix


def test_child_receiver_negation_controls():
    assert _alerts(
        "孩子奶奶不给他吃华法林，能布洛芬吗", {"age": "3岁"}
    ) == []
    assert "华法林与非甾体抗炎药" in _alerts(
        "孩子奶奶不小心给他吃多了华法林，现在发烧了能吃布洛芬吗",
        {"age": "3岁"},
    )


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("姨妈化疗结束了", "姨妈化疗结束了"),
        ("姨妈华法林治疗结束了", "姨妈华法林治疗结束了"),
        ("姨妈化疗期间", "姨妈化疗期间"),
        ("姨妈手术前后", "姨妈手术前后"),
        ("姨妈住院这几天", "姨妈住院这几天"),
        ("姨妈刚结束了", "月经刚结束了"),
        ("姨妈已经结束了", "月经已经结束了"),
        ("姨妈推迟一周", "月经推迟一周"),
        ("姨妈昨天没来", "月经昨天没来"),
        ("大姨妈两个月没来", "月经两个月没来"),
    ],
)
def test_menstrual_nickname_modifier_window(text, expected):
    # 第180轮 [3]：只允许时间/程度修饰词，亲戚治疗事件不再改写成月经
    assert _normalize_menstrual_nicknames(text) == expected


def test_menstrual_relative_event_not_counted_as_patient():
    assert "抗凝" not in "".join(
        _matches("今天头撞到桌角了", {"history": "姨妈华法林治疗结束了"})
    )
    assert check_medication_safety(
        "我姨妈华法林治疗结束了，能吃布洛芬吗", {}
    )["level"] == "none"
    assert _patient_medication_text(
        "我姨妈华法林治疗结束了，能吃布洛芬吗"
    ) == "能吃布洛芬吗"


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "question",
    [
        "哪种病会胸痛",
        "啥病会引起胸痛",
        "哪种疾病会导致咯血",
        "什么情况下会大出血",
        "什么情况会脑出血",
        "什么情况下会晕倒",
        "什么情况下会产后出血",
    ],
)
def test_definition_question_synonyms(question):
    # 第180轮 [4]：哪种病/啥病 + 会大出血/脑出血/晕倒等科普问法不误报急症
    assert _red(question)["level"] == "none", question


def test_definition_question_patient_control():
    for question in ("什么病会胸痛", "哪些病会胸痛", "什么情况下会咯血"):
        assert _red(question)["level"] == "none", question
    assert "胸痛" in _matches("我胸痛了")


# ---------------------------------------------------------------- [5]
def test_same_second_twin_delete_edit_restore_converges(tmp_path):
    # 第180轮 [5]：删一改一恢复：首次导入必须补回被删行，再次导入 0
    st = _store(tmp_path, "s5")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "30"})
        a = st.add_reminder("A", "2026-12-08", note="n1", profile="妈妈")
        b = st.add_reminder("B", "2026-12-08", note="n2", profile="妈妈")
        backup = copy.deepcopy(st.export_data())
        st.delete_reminder(int(a["id"]))
        st._now = lambda: T2
        st.update_reminder(int(b["id"]), note="n1")
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = [
            (str(r["title"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT title, note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert ("A", "n1") in rows, rows
        assert ("B", "n1") in rows, rows
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
def test_no_id_backup_order_independent_reimport(tmp_path):
    # 第180轮 [6]：同秒三孪生编辑一条备注后重导，结果与数组顺序无关
    results = []
    for order in (["n1", "n2", "n3"], ["n1", "n3", "n2"],
                  ["n3", "n1", "n2"]):
        st = _store(tmp_path, "s6_" + "".join(order))
        try:
            st._now = lambda: T
            st.save_profile("妈妈", {"age": "30"})
            backup = {
                "source_id": "src-x",
                "reminders": [_rem("妈妈", "复查", n) for n in order],
            }
            assert st.import_data(copy.deepcopy(backup))["reminders"] == 3
            rid = st._conn.execute(
                "SELECT id FROM reminders WHERE note='n1'"
            ).fetchone()[0]
            st._now = lambda: T2
            st.update_reminder(int(rid), note="n3")
            added = st.import_data(copy.deepcopy(backup))["reminders"]
            notes = sorted(
                str(r["note"])
                for r in st._conn.execute(
                    "SELECT note FROM reminders"
                ).fetchall()
            )
            results.append((added, notes))
            assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        finally:
            st.close()
    assert len({(a, tuple(n)) for a, n in results}) == 1, results
    assert results[0][0] == 1, results


# ---------------------------------------------------------------- [7]
def test_old_tombstone_same_day_time_reschedule_no_resurrect(
    client_and_store,
):
    # 第180轮 [7]：旧墓碑缺计划日侧车键时，同日只改时间后取消→恢复
    # 不能复活用户删除过的复诊提醒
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
    aid = int(resp.json()["appointment"]["id"])
    rid = int(resp.json()["reminder"]["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "DELETE FROM app_state WHERE key = ?",
            (f"reminder_deleted_plan_{aid}",),
        )
    store.set_app_state(f"reminder_deleted_{aid}", T)
    store._now = lambda: T2
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d + "T10:00"},
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "upcoming"}
    ).status_code == 200
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert pending == []
    assert store.get_app_state(f"reminder_deleted_{aid}") == T
    visit = store.get_visit_record(1)
    assert int(visit.get("followup_reminder_id") or 0) == 0


def test_old_tombstone_cross_day_reschedule_still_recreates(
    client_and_store,
):
    # 对照：跨日改期后恢复待就诊仍重建提醒（只收紧同日只改时间）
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
    aid = int(resp.json()["appointment"]["id"])
    rid = int(resp.json()["reminder"]["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "DELETE FROM app_state WHERE key = ?",
            (f"reminder_deleted_plan_{aid}",),
        )
    store.set_app_state(f"reminder_deleted_{aid}", T)
    store._now = lambda: T2
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d2 + "T09:00"},
    ).status_code == 200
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
    visit = store.get_visit_record(1)
    assert int(visit.get("followup_reminder_id") or 0) == int(
        pending[0]["id"]
    )


# ---------------------------------------------------------------- [8]
def test_marker_appointment_adopts_detached_reminder(client_and_store):
    # 第180轮 [8]：owner_visit_id=0 的标记型遗留自动预约，点「提醒」
    # 按钮应接管就诊链接的脱钩待办，不再新建第二条同日提醒
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d = _d(30)
    store.import_data({
        "appointments": [{
            "id": 10, "profile": "妈妈", "title": "复诊：高血压",
            "scheduled_at": d + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": "妈妈", "appointment_id": 0,
            "visit_date": T[:10], "department": "内科",
            "doctor": "张医生", "facility": "", "diagnosis": "高血压",
            "advice": "", "prescription": "", "next_followup_date": d,
            "followup_appointment_id": 0, "followup_reminder_id": 20,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 20, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": d, "note": f"复诊 {d} 内科 张医生",
            "appointment_id": 0, "done": 0, "advance_days": 0,
            "created_at": T, "updated_at": T,
        }],
    })
    appts = store.list_appointments("妈妈")
    aid = int(appts[0]["id"])
    resp = client.post(f"/api/appointments/{aid}/reminder")
    assert resp.status_code == 200, resp.text
    assert resp.json().get("created") is False
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert len(pending) == 1, pending
    assert int(pending[0].get("appointment_id") or 0) == aid


# ---------------------------------------------------------------- [19]
@pytest.mark.parametrize(
    "created",
    [
        "__raw_origin_inverse__", "__raw_origins__", "__claim_owner__",
        "__moved__", "__matched__", "__reserved__", "__seen_raw__",
        "__same_origin__", "__ambiguous_contents__",
    ],
)
def test_reminder_created_at_internal_key_namespace(tmp_path, created):
    # 第180轮 [19]：created_at 与导入内部缓存键同名时不再混用状态
    st = _store(tmp_path, "s19")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "30"})
        backup = {"reminders": [
            _rem("妈妈", "复查", "n1", created=created),
            _rem("妈妈", "复查", "n2", created=created),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        count = st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0]
        assert int(count) == 2
    finally:
        st.close()


# ---------------------------------------------------------------- [20]
def test_visit_reschedule_cleans_extra_same_day_auto_appointments(
    client_and_store,
):
    # 第180轮 [20]：复诊日改到多条遗留同日自动预约的日期时只回挂
    # 第一条，其余 owned 预约与待办提醒同样清理
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    d1, d2 = _d(30), _d(40)
    v = store.add_visit_record(
        "妈妈", visit_date=T[:10], diagnosis="高血压",
        department="内科", doctor="张医生", next_followup_date=d1,
    )
    vid = int(v["id"])
    note = f"由就诊记录 #{vid} 自动创建"
    x = store.add_appointment(
        "妈妈", "复诊：高血压", scheduled_at=d1 + "T09:00",
        note=note, owner_visit_id=vid,
    )
    rx = store.add_reminder(
        "复诊：高血压", d1, note=f"复诊 {d1}", profile="妈妈",
        appointment_id=int(x["id"]),
    )
    assert store.set_visit_followup_links(
        vid, int(x["id"]), int(rx["id"])
    )
    for slot in ("T09:00", "T15:00"):
        extra = store.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=d2 + slot,
            note=note, owner_visit_id=vid,
        )
        store.add_reminder(
            "复诊：高血压", d2, note=f"复诊 {d2}", profile="妈妈",
            appointment_id=int(extra["id"]),
        )
    assert client.patch(
        f"/api/visits/{vid}", json={"next_followup_date": d2}
    ).status_code == 200
    upcoming = [
        a for a in store.list_appointments("妈妈")
        if a.get("status") == "upcoming"
    ]
    assert len(upcoming) == 1, upcoming
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert len(pending) == 1, pending
    assert int(pending[0].get("appointment_id") or 0) == int(
        upcoming[0]["id"]
    )
    visit = store.get_visit_record(vid)
    assert int(visit.get("followup_appointment_id") or 0) == int(
        upcoming[0]["id"]
    )


# ---------------------------------------------------------------- 鉴权 [9][10][16]
def _reset_auth_env(monkeypatch):
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", "r180-secret-token-0123456789")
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


def test_trust_enabled_undeclared_peer_hard_prelocked(monkeypatch):
    # 第180轮 [9]：开启信任但对端未声明：按直连客户端 10 次硬预锁定，
    # 不再因共享桶源封顶而 5 次/秒无限比较
    _reset_auth_env(monkeypatch)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("203.0.113.5", 50000),
    )
    try:
        codes = [
            client.get(
                "/api/sessions", headers={"X-Medix-Token": "bad"}
            ).status_code
            for _ in range(12)
        ]
        assert codes[:10] == [401] * 10, codes
        assert codes[10:] == [429, 429], codes
    finally:
        api_server._known_token_proofs.clear()
        client.close()


def test_trust_enabled_undeclared_peer_forged_header_prelocked(
    monkeypatch,
):
    _reset_auth_env(monkeypatch)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("203.0.113.10", 50000),
    )
    try:
        codes = [
            client.get(
                "/api/sessions",
                headers={
                    "X-Medix-Token": "bad",
                    "X-Forwarded-For": "10.1.2.3",
                },
            ).status_code
            for _ in range(12)
        ]
        assert codes[:10] == [401] * 10, codes
        assert codes[10:] == [429, 429], codes
    finally:
        api_server._known_token_proofs.clear()
        client.close()


def test_loopback_forwarded_header_uses_loopback_bucket(monkeypatch):
    # 第180轮 [10]：未开启代理信任的本机对端带伪造地址头仍按回环
    # 高阈值桶计数并在满额后 429，不能借头转进永不锁定的共享闸门
    _reset_auth_env(monkeypatch)
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(5, window=300),
    )
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 50000),
    )
    try:
        codes = [
            client.get(
                "/api/sessions",
                headers={
                    "X-Medix-Token": "bad",
                    "X-Forwarded-For": "203.0.113.7",
                },
            ).status_code
            for _ in range(7)
        ]
        assert codes[:5] == [401] * 5, codes
        assert codes[5:] == [429, 429], codes
    finally:
        api_server._known_token_proofs.clear()
        client.close()


def test_ipv6_aggregate_backoff_releases_gate_before_sleep(
    monkeypatch, tmp_path
):
    # 第180轮 [16]：IPv6 /64 聚合桶退避睡眠前先释放比较闸门，
    # 睡眠结束后再重新进入，不把同 /64 正确令牌用户挤成 429
    _reset_auth_env(monkeypatch)
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    store = _store(tmp_path, "s16")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)
    events = []
    orig_enter = api_server._auth_compare_enter
    orig_exit = api_server._auth_compare_exit

    async def spy_enter(key, source=""):
        events.append("enter")
        return await orig_enter(key, source=source)

    def spy_exit(handle):
        events.append("exit")
        return orig_exit(handle)

    async def fake_sleep(seconds):
        events.append("sleep")

    monkeypatch.setattr(api_server, "_auth_compare_enter", spy_enter)
    monkeypatch.setattr(api_server, "_auth_compare_exit", spy_exit)
    # 第181轮复核 [CI]：只替换认证睡眠包装 _auth_sleep，不替换全局
    # asyncio.sleep（会打乱 TestClient 事件循环内部等待）；第181轮起
    # 退避后同来源有冷却，4 次退避请求各用 /64 内不同来源地址，避免
    # 无时间推进的假睡眠在冷却等待上空转
    monkeypatch.setattr(api_server, "_auth_sleep", fake_sleep)
    client = TestClient(
        api_server.app,
        base_url="http://[2001:db8:1::1]",
        client=("2001:db8:1::5", 50000),
    )
    backoff_clients = [
        client,
        TestClient(
            api_server.app,
            base_url="http://[2001:db8:1::1]",
            client=("2001:db8:1::7", 50007),
        ),
        TestClient(
            api_server.app,
            base_url="http://[2001:db8:1::1]",
            client=("2001:db8:1::8", 50008),
        ),
        TestClient(
            api_server.app,
            base_url="http://[2001:db8:1::1]",
            client=("2001:db8:1::9", 50009),
        ),
    ]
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
            for _ in range(100)
        ]
        assert codes == [401] * 100
        for backoff_client in backoff_clients:
            codes.append(
                backoff_client.get(
                    "/api/sessions",
                    headers={"X-Medix-Token": "bad-guess"},
                ).status_code
            )
        assert codes[100:] == [429] * 4
        sleeps = [
            index for index, event in enumerate(events)
            if event == "sleep"
        ]
        assert len(sleeps) == 4, events
        for index in sleeps:
            assert events[index - 1] == "exit", events
            assert events[index + 1] == "enter", events
        response = neighbor.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": "r180-secret-token-0123456789"
            },
        )
        assert response.status_code == 200, response.text
    finally:
        api_server._known_token_proofs.clear()
        for backoff_client in backoff_clients:
            backoff_client.close()
        neighbor.close()
        store.close()


# ---------------------------------------------------------------- 报表 [11][12][21][22]
def test_family_overview_bp_peak_only_upgrades_bp_alerts(
    client_and_store,
):
    # 第180轮 [11]：达标血压读数（149/100）不能让血糖的 info 告警升级
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    store.set_metric_target("妈妈", "bp", 150, 100)
    store.set_metric_target("妈妈", "glucose", 6.0)
    store.add_metric("妈妈", "bp", 149, 100, measured_at=_d(-2) + "T08:00")
    store.add_metric("妈妈", "glucose", 7.0, measured_at=_d(-2) + "T08:00")
    store.add_metric("妈妈", "glucose", 5.5, measured_at=_d(-1) + "T08:00")
    overview = client.get("/api/family/overview?days=7").json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("level") == "info", attention
    assert "血糖" in attention.get("label", "")
    insights = client.get(
        "/api/health/insights?profile=妈妈&days=30"
    ).json()["insights"]
    glucose = next(
        i for i in insights if i["key"] == "metric_glucose"
    )
    assert glucose["level"] == "info"


def test_family_weekly_report_no_cross_member_adherence_or_avg(
    client_and_store,
):
    # 第180轮 [12]：家庭周报不输出跨成员合并依从率与症状平均严重度
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "60"})
    store.save_profile("爸爸", {"age": "55"})
    now = datetime.now()
    m1 = client.post("/api/medications", json={
        "profile": "妈妈", "name": "氨氯地平", "frequency": "每日一次",
    }).json()["medication"]
    m2 = client.post("/api/medications", json={
        "profile": "爸爸", "name": "二甲双胍", "frequency": "每日一次",
    }).json()["medication"]
    started = (now - timedelta(days=6)).isoformat(timespec="seconds")
    with store._lock, store._conn:
        for mid in (m1["id"], m2["id"]):
            store._conn.execute(
                "UPDATE medications SET created_at = ? WHERE id = ?",
                (started, mid),
            )
    for offset in range(7):
        client.post(
            f"/api/medications/{m1['id']}/logs",
            json={
                "taken_at": (
                    now - timedelta(days=offset)
                ).isoformat(timespec="minutes")
            },
        )
    store.add_symptom("妈妈", "头疼", 2, _d(-2) + "T08:00", "")
    store.add_symptom("爸爸", "胸痛", 9, _d(-2) + "T08:00", "")
    family = client.get("/api/reports/weekly?days=7").json()
    assert family["medications"]["adherence"] is None
    rates = {
        row["name"]: row["rate"]
        for row in family["medications"]["by_medication"]
    }
    assert rates["氨氯地平"] == 100
    assert rates["二甲双胍"] == 0
    assert family["symptoms"]["avg_severity"] is None
    assert family["symptoms"]["prev_avg_severity"] is None
    assert family["symptoms"]["max_severity"] == 9
    single = client.get(
        "/api/reports/weekly?days=7&profile=妈妈"
    ).json()
    assert single["medications"]["adherence"] is not None
    assert single["symptoms"]["avg_severity"] == 2.0


def test_family_consultation_risk_lists_all_high_risk_members(
    client_and_store,
):
    # 第180轮 [21]：家庭健康提示列出全部高危会诊成员，不再静默截断前 3
    client, store = client_and_store
    for index, name in enumerate(["甲", "乙", "丙", "丁"]):
        store.save_profile(name, {"age": "50"})
        sid = f"risk-{index}"
        store.save_exchange(
            sid, f"{name}头晕怎么办", "综合风险：高危，请立即就医。"
        )
        store.set_session_profile(sid, name)
    insights = client.get("/api/health/insights?days=30").json()[
        "insights"
    ]
    risk = next(i for i in insights if i["key"] == "consultation_risk")
    for member in ("甲", "乙", "丙", "丁"):
        assert member in risk["detail"], risk["detail"]


def test_family_consultation_risk_truncation_marks_total(
    client_and_store,
):
    client, store = client_and_store
    names = [f"家庭成员编号{i:02d}号" for i in range(20)]
    for index, name in enumerate(names):
        store.save_profile(name, {"age": "50"})
        sid = f"risk-{index}"
        store.save_exchange(
            sid, f"{name}头晕怎么办", "综合风险：高危，请立即就医。"
        )
        store.set_session_profile(sid, name)
    insights = client.get("/api/health/insights?days=30").json()[
        "insights"
    ]
    risk = next(i for i in insights if i["key"] == "consultation_risk")
    assert len(risk["detail"]) <= 200
    assert risk["detail"].endswith("等 20 人"), risk["detail"]


def test_family_severe_symptom_suffix_counts_unassigned(
    client_and_store,
):
    # 第180轮 [22]：未指定档案计入重度症状成员数与「等 N 位成员」后缀
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "50"})
    long_mom = "妈妈症状描述很长" * 14
    long_other = "未指定症状描述很长" * 13
    store.add_symptom("妈妈", long_mom[:110], 9, _d(-1) + "T08:00", "")
    store.add_symptom("", long_other[:110], 8, _d(-1) + "T08:00", "")
    insights = client.get("/api/health/insights?days=30").json()[
        "insights"
    ]
    severe = next(i for i in insights if i["key"] == "symptoms_severe")
    assert severe["detail"].endswith("等 2 位成员"), severe["detail"]


# ---------------------------------------------------------------- 复核回归
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("大姨妈这次推迟了五天", "月经这次推迟了五天"),
        ("大姨妈这两天没来", "月经这两天没来"),
        ("大姨妈怎么还没来", "月经怎么还没来"),
        ("大姨妈每次推迟", "月经每次推迟"),
        ("大姨妈经常推迟", "月经经常推迟"),
        ("大姨妈前几天没来", "月经前几天没来"),
    ],
)
def test_menstrual_modifier_common_time_words(text, expected):
    # 第180轮复核 [1]：常见时间/频率副词仍归一，不丢停经线索
    assert _normalize_menstrual_nicknames(text) == expected


def test_menstrual_modifier_history_triggers_pregnancy_bleeding():
    for history in (
        "大姨妈这次推迟了五天",
        "大姨妈这两天没来",
        "大姨妈怎么还没来",
    ):
        assert "孕产期出血" in _matches(
            "今天有点褐色分泌物", {"history": history}
        ), history


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦的时候腹部不疼但是有点粉色",
        "孕8周，擦的时候，腹部不疼，但是有点粉色",
        "孕8周，擦完纸腹部不疼但有点粉色",
    ],
)
def test_wipe_window_exempts_negated_symptom_site_clause(text):
    # 第180轮复核 [2]：独立症状小句「腹部不疼」不截断跨分句擦拭窗口
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，额头撞得肿了擦到有点红",
        "孕8周，手臂擦伤肿了擦到有点红",
        "孕8周，膝盖摔肿了擦到有点红",
        "孕8周，肚皮痒擦到有点红",
        "孕8周，手腕痒擦到有点红",
    ],
)
def test_wipe_injury_or_itch_site_still_excluded(text):
    # 第180轮复核 [6]：外伤/抓挠部位的发红仍按擦伤部位排除
    assert _red(text)["level"] == "none", text


@pytest.mark.parametrize(
    "prefix",
    ["吓得不敢", "困得不想", "精神不好不敢", "身体不好不想"],
)
def test_child_receiver_result_complement_negation(prefix):
    # 第180轮复核 [5]：得补语/「不好」后的真实否定不能算患儿已服药
    history = f"孩子奶奶{prefix}给他吃华法林"
    assert _red(
        "孩子今天头撞到桌角了", {"age": "3岁", "history": history}
    )["level"] == "none", history
    assert _alerts(
        f"孩子奶奶{prefix}给他喂华法林，现在发烧了能吃布洛芬吗",
        {"age": "3岁"},
    ) == [], prefix


def test_legacy_reschedule_marker_same_day_edit_keeps_tombstone(
    client_and_store,
):
    # 第181轮 [17] 更新契约：旧版「1」在任何 scheduled_at 变更（含
    # 同日只改时间）都会写入，不能证明跨日；迁移保留 legacy 标记供
    # 旧 CSV 导入墓碑兜底（第181轮复核 [3]），但判定以精确的
    # last_previous 为准，同日只改时间不复活已删提醒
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
    aid = int(resp.json()["appointment"]["id"])
    rid = int(resp.json()["reminder"]["id"])
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "DELETE FROM app_state WHERE key = ?",
            (f"reminder_deleted_plan_{aid}",),
        )
        store._conn.execute(
            "UPDATE appointments SET scheduled_at = ? WHERE id = ?",
            (d2 + "T09:00", aid),
        )
        store._conn.execute(
            "UPDATE visit_records SET next_followup_date = ?"
            " WHERE id = 1",
            (d2,),
        )
    store.set_app_state(f"appointment_rescheduled_{aid}", "1")
    store._now = lambda: T2
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d2 + "T10:00"},
    ).status_code == 200
    marker = json.loads(
        store.get_app_state(f"appointment_rescheduled_{aid}")
    )
    assert marker.get("last_previous") == d2
    assert marker.get("legacy_day_changed") is True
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


def test_reschedule_history_cumulative_same_day_edit_keeps_tombstone(
    client_and_store,
):
    # 第180轮复核 [7]：曾跨日改期后再同日只改时间，最近一次改期
    # 未跨日，不能复活已删除提醒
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
    aid = int(resp.json()["appointment"]["id"])
    rid = int(resp.json()["reminder"]["id"])
    # 先跨日改期 d1 → d2（历史 previous 累积 d1）
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d2 + "T09:00"},
    ).status_code == 200
    store._now = lambda: T2
    assert client.delete(f"/api/reminders/{rid}").status_code == 200
    with store._lock, store._conn:
        store._conn.execute(
            "DELETE FROM app_state WHERE key = ?",
            (f"reminder_deleted_plan_{aid}",),
        )
    store._now = lambda: "2026-06-01T10:00:00"
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": d2 + "T10:00"},
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}", json={"status": "upcoming"}
    ).status_code == 200
    pending = [
        r for r in store.list_reminders(False) if not r.get("done")
    ]
    assert pending == []
    assert store.get_app_state(f"reminder_deleted_{aid}") == T2


@pytest.mark.parametrize(
    "header",
    [("X-Forwarded-For", " "), ("X-Forwarded-Proto", "https")],
)
def test_loopback_blank_or_proto_header_uses_loopback_bucket(
    monkeypatch, header
):
    # 第180轮复核 [8]：空白地址头/非地址代理头同样按回环桶 429
    _reset_auth_env(monkeypatch)
    monkeypatch.delenv("MEDIX_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(5, window=300),
    )
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 50000),
    )
    try:
        codes = [
            client.get(
                "/api/sessions",
                headers={"X-Medix-Token": "bad", header[0]: header[1]},
            ).status_code
            for _ in range(7)
        ]
        assert codes[:5] == [401] * 5, codes
        assert codes[5:] == [429, 429], codes
    finally:
        api_server._known_token_proofs.clear()
        client.close()


# ---------------------------------------------------------------- 前端 [13][14][15][23]
def test_failure_retry_reconcile_guard():
    source = _app_js()
    func = _func_slice(source, "function makeFailureRetry(")
    # 第182轮 [6]：重试对账入口同时拦截在途会话读取与在建会话
    assert "busy || sendInFlight || retryReconcileInFlight" in func
    assert "|| sessionOpenInFlight || creatingSessionPromise" in func
    assert "retryReconcileInFlight = true;" in func
    assert "retryReconcileInFlight = false;" in func
    assert "if (busy || sendInFlight) return;\n    send(retry.question);" in func
    # 保留 web-round3 契约：重试对账仍以 const restored = await ... 形式
    assert "const restored = await restoreCurrentSession(\n" in func
    # 会话已切换：放回输入框时用脱离态文本并与等待期新输入合并，
    # 不写成新会话持久化草稿；原会话已删除时按无归属草稿落盘
    assert "detachedComposerText = restoredText;" in func
    assert "pendingDraft.includes(retry.question)" in func
    assert "persistDeletedTakeoverDraft(true);" in func
    assert func.count("restoreComposer(retry.question);") == 1
    submit_idx = source.index("els.composer.addEventListener('submit'")
    submit = source[submit_idx:submit_idx + 900]
    assert "sendInFlight || retryReconcileInFlight" in submit
    new_session = _func_slice(source, "async function startNewSession(")
    assert "busy || sendInFlight || retryReconcileInFlight" in new_session
    open_session = _func_slice(source, "async function openSession(")
    assert "sendInFlight || retryReconcileInFlight" in open_session
    profile = _func_slice(source, "async function applySelectedProfile(")
    assert profile.count(
        "busy || sendInFlight || retryReconcileInFlight"
    ) >= 2


def test_profile_switch_keeps_user_context_edits():
    source = _app_js()
    func = _func_slice(source, "async function applySelectedProfile(")
    assert func.count(
        "appliedContextSnapshot = JSON.stringify(readPatientContext());"
    ) == 2
    assert "JSON.stringify(readPatientContext())\n        === appliedContextSnapshot" in func
    assert "let appliedContextSnapshot = null;" in func
    # 第180轮复核 [10]：清空档案/档案消失的 else 分支同样有快照守卫
    assert func.count("appliedContextSnapshot === null") >= 2


def test_confirmed_empty_deeplink_session_persisted():
    source = _app_js()
    assert "const CONFIRMED_EMPTY_SESSION_PREFIX = 'medix.confirmedEmpty.';" in source
    assert "function markConfirmedEmptySession(id)" in source
    assert "function isConfirmedEmptySession(id)" in source
    assert source.count("markConfirmedEmptySession(expectedSession);") >= 3
    assert "!isConfirmedEmptySession(sessionId)" in source
    # 删除会话时清理确认标记
    assert "safeSessionRemove(CONFIRMED_EMPTY_SESSION_PREFIX + id);" in source
