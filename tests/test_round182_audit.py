# -*- coding: utf-8 -*-
"""第一百八十二轮审查修复的回归测试。"""
import asyncio
import copy
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.ratelimit import SlidingWindowLimiter
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import (
    SessionStore,
    _previous_backup_checksum,
)

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:00:00"
TOKEN = "r182-secret-token-0123456789"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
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
    raise AssertionError(f"unclosed function {start_marker}")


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
        "吃华法林，磕了一下额头",
        "吃华法林，撞了一下后脑勺",
        "吃华法林，滑倒磕了下后脑勺",
        "吃华法林，碰了一下额头",
        "吃华法林，磕了一下脑袋",
        "吃华法林，轻轻撞了一下额头",
    ],
)
def test_anticoagulant_head_trauma_quantifier(text):
    # 第182轮 [1]：动词与头部词之间允许「了一下/了下」量词槽
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦了有点粉",
        "孕8周，擦完有点粉",
        "孕8周，内裤上有点粉",
        "孕8周，上完厕所擦了一下有点粉",
        "孕8周，擦了偏粉",
        "孕8周，擦了发粉",
    ],
)
def test_pregnancy_wipe_pale_pink(text):
    # 第182轮 [2]：擦拭/内裤分支补「有点粉/偏粉/发粉」且连接词可选
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_wipe_pale_pink_no_false_positive():
    assert _matches("孕8周，擦了粉底") == []
    # 连接词可选后窗口不能把「口红/腮红」拆成裸「红」颜色
    assert _matches("孕8周，用纸巾擦到口红") == []
    assert _matches("孕8周，擦了腮红") == []


# ---------------------------------------------------------------- [3][7]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，肚子疼擦拭了一下有点粉色",
        "孕8周，腰酸擦拭了一下有点粉色",
        "孕8周，肚子疼擦拭了有点粉色",
        "孕8周，肚子不舒服擦拭了一下有点粉色",
    ],
)
def test_wiping_done_forms_not_excluded(text):
    # 第182轮 [3]：擦拭了/擦拭了一下/擦拭过 同样按擦拭检查保留
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，额头擦了有点红",
        "孕8周，手臂擦了有点红",
        "孕8周，额头擦了一下有点红",
        "孕8周，肚皮擦了有点红",
        "孕8周，脸上擦了有点红",
    ],
)
def test_wipe_site_direct_object_still_excluded(text):
    # 第182轮 [7]：部位词直接作「擦了」宾语仍是擦伤场景
    assert _matches(text) == [], text


def test_wipe_symptom_before_anchor_still_kept():
    assert "孕产期出血" in _matches("孕8周，肚子疼擦了有点粉色")


# ---------------------------------------------------------------- [4]
def test_moved_soft_foreign_backup_row_restores_deleted(tmp_path):
    # 第182轮 [4]：moved_soft 候选命中另一成员改挂行时不能吞掉，
    # 被删的 爸爸 A/n1 必须补回
    st = _store(tmp_path, "s4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        st.save_profile("爸爸", {"age": "52"})
        st.add_reminder("C", "2026-12-08", note="n1", profile="爸爸")
        st.add_reminder("A", "2026-12-08", note="n1", profile="爸爸")
        st.add_reminder("X", "2026-12-08", note="nX", profile="妈妈")
        st.add_reminder("A", "2026-12-08", note="n3", profile="妈妈")
        st.delete_reminder(3)
        backup = st.export_data()
        st._now = lambda: T2
        st.update_reminder(1, profile="妈妈")
        st.delete_reminder(2)
        st.update_reminder(4, note="n1")
        st.import_data(backup)
        rows = [
            (r["profile"], r["title"], r["note"])
            for r in st._conn.execute(
                "SELECT profile, title, note FROM reminders ORDER BY id"
            )
        ]
        assert ("爸爸", "A", "n1") in rows, rows
        assert ("妈妈", "C", "n1") in rows, rows
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def test_aggregate_gate_shared_backoff_interval(monkeypatch):
    # 第182轮 [5]：聚合桶退避冷却扩散到整道闸门，轮换同 /64 来源
    # 不能绕过退避间隔
    key = "ip:2001:db8:9::/64"
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)
    loop_key = {}

    async def scenario():
        loop_key["k"] = (id(asyncio.get_running_loop()), key)
        handle = await api_server._auth_compare_enter(
            key, source="2001:db8:9::1"
        )
        handle["cooldown"] = 0.25
        handle["shared_interval"] = 0.25
        api_server._auth_compare_exit(handle)
        started = time.monotonic()
        other = await api_server._auth_compare_enter(
            key, source="2001:db8:9::2"
        )
        elapsed = time.monotonic() - started
        api_server._auth_compare_exit(other)
        return elapsed

    try:
        elapsed = asyncio.run(scenario())
    finally:
        api_server._auth_compare_gates.pop(loop_key.get("k"), None)
    assert elapsed >= 0.2, elapsed


# ---------------------------------------------------------------- [6]
def test_failure_retry_blocks_inflight_switch_and_keeps_owner():
    # 第182轮 [6]：重试对账入口拦截在途会话读取/新建会话；切到另一位
    # 患者的会话时同步写带原档案归属的草稿基线
    func = _func_slice(_app_js(), "function makeFailureRetry(")
    assert "|| sessionOpenInFlight || creatingSessionPromise" in func
    assert "safeSessionSet(DRAFT_KEY, restoredText);" in func
    assert "safeSessionSet(DRAFT_PROFILE_KEY, ownerProfile);" in func
    assert "detachedComposerText = '';" in func
    # 被删会话分支仍保持脱离态无归属落盘
    assert "detachedComposerText = restoredText;" in func
    assert "persistDeletedTakeoverDraft(true);" in func


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，以前没吃过布洛芬，现在能用吗",
        "我以前没用过布洛芬，今天能用吗",
    ],
)
def test_medication_intent_neng_yong(text):
    # 第182轮 [8]：「现在能用吗」与能吃同口径，不再漏报相互作用
    assert "华法林与非甾体抗炎药" in _alerts(
        text, {"medications": "华法林"} if "华法林" not in text else {}
    ), text


# ---------------------------------------------------------------- [9]
def test_note_fallback_does_not_claim_sibling_title(tmp_path):
    # 第182轮 [9]：备注回退不再认领软字段属于同秒另一条备份行的编辑行
    st = _store(tmp_path, "s9")
    try:
        st._now = lambda: T
        st.add_reminder("B", "2026-12-08", note="n1", profile="妈妈")
        st.add_reminder("A", "2026-12-08", note="", profile="爸爸")
        st.complete_reminder(2)
        st.add_reminder("A", "2026-12-09", note="n1", profile="妈妈")
        backup = st.export_data()
        st._now = lambda: T2
        st.update_reminder(1, due_at="2026-12-15")
        st.update_reminder(2, note="n2")
        st.update_reminder(3, note="")
        first = st.import_data(backup)
        second = st.import_data(backup)
        third = st.import_data(backup)
        # 第185轮 [10]：无关跨档案空备注不再把同档案同标题同到期日的
        # 编辑存活行判给兄弟备份行，raw3 正常认领本地编辑行、无需补插
        assert first.get("reminders") == 0, first
        assert second.get("reminders") == 0, second
        assert third.get("reminders") == 0, third
        row = st._conn.execute(
            "SELECT title, due_at FROM reminders WHERE id = 1"
        ).fetchone()
        assert row["title"] == "B" and row["due_at"] == "2026-12-15"
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_claim_rejected_continues_to_raw_id_claim(tmp_path):
    # 第182轮 [10]：唯一候选被来源守卫拒绝时不返回 None，
    # 第二次恢复同一备份不再补插重复读数
    st = _store(tmp_path, "s10")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        st.save_profile("爸爸", {"age": "52"})
        st.import_data({"health_metrics": [
            {"profile": "妈妈", "metric": "bp", "value1": 120,
             "value2": 90, "measured_at": "2026-06-01T08:00",
             "note": "n1", "context": ""},
            {"profile": "爸爸", "metric": "bp", "value1": 120,
             "value2": 80, "measured_at": "2026-06-01T08:00",
             "note": "", "context": ""},
            {"profile": "爸爸", "metric": "bp", "value1": 120,
             "value2": 80, "measured_at": "2026-06-01T08:00",
             "note": "", "context": ""},
        ]})
        backup = st.export_data()
        st.delete_metric(1)
        st.delete_metric(3)
        st._now = lambda: T2
        st.update_metric(2, value1=121)
        first = st.import_data(backup)
        second = st.import_data(backup)
        third = st.import_data(backup)
        assert first.get("metrics") == 2, first
        assert second.get("metrics") == 0, second
        assert third.get("metrics") == 0, third
        count = st._conn.execute(
            "SELECT COUNT(*) AS c FROM health_metrics"
        ).fetchone()["c"]
        assert int(count) == 3, count
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_completed_followup_not_recreated_on_restore(tmp_path):
    # 第182轮 [11]：已完成提醒挂在预约上时，恢复备份不再凭空补一条待办
    src = _store(tmp_path, "s11src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        visit = src.add_visit_record(
            "妈妈", visit_date="2026-06-01", diagnosis="高血压",
            next_followup_date="2026-06-20",
        )
        vid = int(visit["id"])
        appt = src.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=vid,
        )
        aid = int(appt["id"])
        rem = src.add_reminder(
            "复诊：高血压", "2026-06-20", note="复诊", profile="妈妈",
            appointment_id=aid,
        )
        rid = int(rem["id"])
        src.set_visit_followup_links(vid, aid, rid)
        src.complete_reminder(rid)
        backup = src.export_data()
    finally:
        src.close()
    dst = _store(tmp_path, "s11dst")
    try:
        dst._now = lambda: T2
        dst.save_profile("妈妈", {"age": "50"})
        dst.import_data(backup)
        reminders = [
            (r["done"], r["appointment_id"])
            for r in dst._conn.execute("SELECT * FROM reminders")
        ]
        assert len(reminders) == 1, reminders
        assert reminders[0][0] == 1, reminders
    finally:
        dst.close()


# ---------------------------------------------------------------- [12]
def _reset_auth_env(monkeypatch):
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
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


def test_rotation_hard_precheck_per_address(monkeypatch, tmp_path):
    # 第182轮 [12]：本机代理追加地址的硬预检按单个地址计，同 /64
    # 其它主机的正确令牌不被 429
    _reset_auth_env(monkeypatch)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    store = _store(tmp_path, "s12")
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
                    "X-Forwarded-For": "2001:db8:1::5",
                },
            ).status_code
            for _ in range(10)
        ]
        assert codes == [401] * 10, codes
        response = client.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": TOKEN,
                "X-Forwarded-For": "2001:db8:1::6",
            },
        )
        assert response.status_code == 200, response.text
        other = client.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": TOKEN,
                "X-Forwarded-For": "198.51.100.9",
            },
        )
        assert other.status_code == 200, other.text
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        store.close()


# ---------------------------------------------------------------- [13]
def test_family_overview_considers_30_day_consultation_risk(
    client_and_store,
):
    # 第182轮 [13]：8–30 天前的高危会诊与首页健康提示同窗口，
    # 家庭总览不再显示「暂无需要关注」
    client, store = client_and_store
    past = (datetime.now() - timedelta(days=10)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    store._now = lambda: past
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s-risk", "头痛", "风险等级：高危，请立即就医。",
        profile="妈妈",
    )
    resp = client.get("/api/family/overview?days=7")
    assert resp.status_code == 200, resp.text
    item = [
        p for p in resp.json()["profiles"] if p["name"] == "妈妈"
    ][0]
    assert item["consultations"]["risk"] == "high", item["consultations"]
    assert item["attention"]["level"] == "warning", item["attention"]


# ---------------------------------------------------------------- [14][20]
def test_recent_feedback_and_quality_profile_blank(client_and_store):
    # 第182轮 [14][20]：显式 profile="" 筛选未指定档案并排除删档会话
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s_mom", "妈妈头痛", "妈妈答复",
        metadata={
            "triage": {"level": "emergency"},
            "usage": {"total_tokens": 100},
            "feedback": {"rating": -1, "comment": "妈妈私密反馈",
                         "updated_at": T},
        },
        profile="妈妈",
    )
    store.save_exchange(
        "s_blank", "空白问题", "空白答复",
        metadata={
            "triage": {"level": "low"},
            "usage": {"total_tokens": 7},
            "feedback": {"rating": -1, "comment": "格式乱",
                         "updated_at": T},
        },
        profile="",
    )
    assert [f.get("session_id") for f in store.recent_feedback(10, -1, "")] \
        == ["s_blank"]
    assert sorted(
        f.get("session_id") for f in store.recent_feedback(10, -1, None)
    ) == ["s_blank", "s_mom"]
    resp = client.get("/api/insights/quality?days=365&profile=")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("sessions") == 1, body
    assert body.get("emergency") == 0, body
    resp = client.get("/api/feedback/export.csv?profile=")
    assert resp.status_code == 200
    assert "妈妈私密反馈" not in resp.text
    # 删档解绑后的会话同样不计入未指定档案
    assert store.delete_profile("妈妈") is True
    assert [f.get("session_id") for f in store.recent_feedback(10, -1, "")]         == ["s_blank"]


# ---------------------------------------------------------------- [15]
def test_apply_selected_profile_resolves_renamed_target():
    # 第182轮 [15]：await 期间目标档案被改名时按别名解析新名字
    func = _func_slice(_app_js(), "async function applySelectedProfile(")
    assert "resolveProfileAliasName(name)" in func
    assert "setActiveProfile(resolvedName);" in func
    assert "els.profileSelect.value = resolvedName;" in func


# ---------------------------------------------------------------- [16]
def test_medication_profile_move_migrates_history_and_done_reminders(
    client_and_store,
):
    # 第182轮 [16]：用药改档案时已完成提醒与变更历史随药物迁移，
    # 旧档案导出不再出现新档案的药名
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "50"})
    store.save_profile("爸爸", {"age": "52"})
    med = store.add_medication("妈妈", "华法林", dose="3mg")
    mid = int(med["id"])
    rem = store.add_reminder(
        "用药：华法林", "2026-11-10", profile="妈妈", medication_id=mid
    )
    rid = int(rem["id"])
    store.complete_reminder(rid)
    resp = client.patch(
        f"/api/medications/{mid}",
        json={"profile": "爸爸", "name": "多替拉韦"},
    )
    assert resp.status_code == 200, resp.text
    done_row = store._conn.execute(
        "SELECT profile FROM reminders WHERE id = ?", (rid,)
    ).fetchone()
    assert done_row["profile"] == "爸爸"
    history_profiles = [
        r["profile"] for r in store._conn.execute(
            "SELECT profile FROM medication_history WHERE medication_id = ?",
            (mid,),
        )
    ]
    assert history_profiles and all(
        p == "爸爸" for p in history_profiles
    ), history_profiles
    resp = client.get(
        "/api/reminders/export.csv?profile=妈妈&include_done=true"
    )
    assert resp.status_code == 200
    assert "多替拉韦" not in resp.text


# ---------------------------------------------------------------- [17]
def test_deleted_profile_first_session_tagged(client_and_store):
    # 第182轮 [17]：请求档案已删除时首轮会话打 __deleted_profile__ 标记
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange("s-del", "问题", "答复", profile="")
    assert store.delete_profile("妈妈") is True
    resp = client.get("/api/family/overview?days=7")
    assert resp.status_code == 200
    asyncio.run(
        api_server._link_patient_profile("s-del", "妈妈", since=T)
    )
    session = store.get_session("s-del")
    assert session["profile"] == ""
    tags_row = store._conn.execute(
        "SELECT tags FROM sessions WHERE id = ?", ("s-del",)
    ).fetchone()
    assert "__deleted_profile__" in json.loads(tags_row["tags"] or "[]")
    assert not store.has_unassigned_records(7)
    # 对照：未删除档案的绑定正常写入
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange("s-ok", "问题", "答复", profile="")
    asyncio.run(
        api_server._link_patient_profile("s-ok", "妈妈")
    )
    assert store.get_session("s-ok")["profile"] == "妈妈"


# ---------------------------------------------------------------- [18]
@pytest.mark.parametrize(
    "history_text",
    [
        "孩子奶奶不要今天给他喂华法林",
        "孩子奶奶不建议今天给他吃华法林",
        "孩子奶奶不打算今天给他喂华法林",
        "孩子奶奶不敢今晚给他喂华法林",
        "孩子奶奶不愿意现在给他喂华法林",
    ],
)
def test_child_negation_with_time_adverb(history_text):
    # 第182轮 [18]：否定短语与受益动词之间允许时间副词
    assert _matches(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": history_text},
    ) == [], history_text
    assert _alerts(
        f"{history_text}，现在发烧了能吃布洛芬吗", {"age": "3岁"}
    ) == [], history_text


# ---------------------------------------------------------------- [19]
def test_same_second_twin_rename_idempotent(tmp_path):
    # 第182轮 [19]：同秒孪生中仅把一行改成兄弟标题后重导不再补插旧副本
    st = _store(tmp_path, "s19")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        backup = {"source_id": "s" * 32, "reminders": [
            {"profile": "妈妈", "title": "复查A", "note": "n1",
             "due_at": "2026-12-08", "created_at": T,
             "updated_at": T},
            {"profile": "妈妈", "title": "复查B", "note": "n2",
             "due_at": "2026-12-08", "created_at": T,
             "updated_at": T},
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        st._now = lambda: T2
        st.update_reminder(1, title="复查B")
        first = st.import_data(copy.deepcopy(backup))
        second = st.import_data(copy.deepcopy(backup))
        assert first.get("reminders") == 0, first
        assert second.get("reminders") == 0, second
        rows = [
            (r["id"], r["title"], r["note"])
            for r in st._conn.execute(
                "SELECT id, title, note FROM reminders ORDER BY id"
            )
        ]
        assert rows == [(1, "复查B", "n1"), (2, "复查B", "n2")], rows
    finally:
        st.close()


# ---------------------------------------------------------------- [21]
def test_backup_checksum_covers_source_and_export_time(tmp_path):
    # 第182轮 [21]：source_id/exported_at 纳入校验和，篡改被拒绝；
    # 上一版摘要仍兼容
    st = _store(tmp_path, "s21")
    try:
        st._now = lambda: T
        st.add_reminder("复查", "2026-12-08", note="n1")
        data = st.export_data()
        st.update_reminder(1, title="复查改", note="n2")
        tampered = json.loads(json.dumps(data))
        tampered["source_id"] = "tampered-source"
        with pytest.raises(ValueError):
            st.import_data(tampered)
        tampered_time = json.loads(json.dumps(data))
        tampered_time["exported_at"] = "2099-01-01T00:00:00"
        with pytest.raises(ValueError):
            st.import_data(tampered_time)
        # 旧版（第181轮）摘要：导入仍被接受
        legacy = json.loads(json.dumps(data))
        legacy["checksum"] = _previous_backup_checksum(legacy)
        st.import_data(legacy)
        count = st._conn.execute(
            "SELECT COUNT(*) AS c FROM reminders"
        ).fetchone()["c"]
        assert int(count) == 1, count
    finally:
        st.close()


# ---------------------------------------------------------------- 复核
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，外阴擦的时候有点粉色",
        "孕8周，阴道口擦拭的时候有点粉色",
        "孕8周，外阴擦了有点粉色",
        "孕8周，阴道口擦纸的时候有点粉色",
        "孕8周，外阴擦完有点粉色",
    ],
)
def test_review_private_site_wiping_still_bleeding(text):
    # 复核 [1]：私密部位擦拭是分泌物检查，不按擦伤部位排除
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦了红霉素软膏后发红",
        "孕8周，擦了药膏发红",
        "孕8周，擦了手发红",
        "孕8周，外用药擦了发红",
        "孕8周，擦了红",
    ],
)
def test_review_ointment_redness_not_discharge(text):
    # 复核 [2]：外用药后发红不再被可选连接词误判为颜色分泌物
    assert _matches(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，手臂划伤了擦拭了一下有点红",
        "孕8周，肚皮擦伤了擦拭了一下有点粉",
        "孕8周，手臂划伤了擦拭过有点红",
    ],
)
def test_review_injury_wiping_still_excluded(text):
    # 复核 [3]：外伤谓语后的擦拭仍按擦伤排除
    assert _matches(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，以前没吃过布洛芬，现在能用退热贴吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用血压计吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用医保吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用创可贴吗",
    ],
)
def test_review_neng_yong_non_drug_object_no_alert(text):
    # 复核 [4]：「能用+非药物宾语」不再误触发布洛芬相互作用
    assert _alerts(text, {}) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，夹了一下头发",
        "吃华法林，拍了一下头发上的灰",
        "吃华法林，打了一下头绳",
        "吃华法林，拍了一下头像",
    ],
)
def test_review_review_quantifier_non_head_nouns(text):
    # 复核 [5]：量词槽不能把头发/头绳/头像当头部外伤
    assert _matches(text, {"medications": "华法林"}) == [], text


def test_review_legacy_origin_uses_previous_checksum(tmp_path):
    # 复核 [6]：无 source_id 旧备份的行级来源作用域沿用旧字段集摘要
    st = _store(tmp_path, "s6r")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        payload = {
            "exported_at": T,
            "reminders": [{
                "profile": "妈妈", "title": "复查",
                "due_at": "2026-12-08", "note": "n1",
                "created_at": T, "updated_at": T,
            }],
        }
        st.import_data(copy.deepcopy(payload))
        row = st._conn.execute(
            "SELECT value FROM app_state"
            " WHERE key LIKE 'import_raw_origin:reminders:%'"
        ).fetchone()
        assert row is not None
        expected = _previous_backup_checksum(payload)
        assert str(row["value"]).startswith(f"legacy:{expected}:"), row["value"]
    finally:
        st.close()


def test_review_shared_interval_wait_lock_free(monkeypatch):
    # 复核 [7]：共享退避等待释放闸门锁，不阻塞同 /64 其它请求
    key = "ip:2001:db8:a::/64"
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)
    loop_key = {}

    async def scenario():
        loop = asyncio.get_running_loop()
        loop_key["k"] = (id(loop), key)
        handle = await api_server._auth_compare_enter(
            key, source="2001:db8:a::1"
        )
        handle["cooldown"] = 0.3
        handle["shared_interval"] = 0.3
        api_server._auth_compare_exit(handle)
        waiter = asyncio.create_task(
            api_server._auth_compare_enter(key, source="2001:db8:a::2")
        )
        await asyncio.sleep(0.05)
        gate = api_server._auth_compare_gates[loop_key["k"]]
        locked_during_wait = gate["lock"].locked()
        pending_during_wait = not waiter.done()
        other = await waiter
        api_server._auth_compare_exit(other)
        return locked_during_wait, pending_during_wait

    try:
        locked, pending = asyncio.run(scenario())
    finally:
        api_server._auth_compare_gates.pop(loop_key.get("k"), None)
    assert locked is False
    assert pending is True


def test_review_single_prefix_rotation_capped_at_budget(monkeypatch, tmp_path):
    # 复核 [8]：同一 /64 轮换地址的失败仍计入轮换总预算，100 次后 429
    _reset_auth_env(monkeypatch)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    store = _store(tmp_path, "s8r")
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 56221),
    )
    try:
        codes = []
        for index in range(1, 11):
            xff = f"2001:db8:1::{index:x}"
            for _ in range(10):
                codes.append(client.get(
                    "/api/sessions",
                    headers={
                        "X-Medix-Token": "bad-guess",
                        "X-Forwarded-For": xff,
                    },
                ).status_code)
        assert codes == [401] * 100, codes[-12:]
        blocked = client.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": TOKEN,
                "X-Forwarded-For": "198.51.100.9",
            },
        )
        assert blocked.status_code == 429, blocked.status_code
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        store.close()


def test_review_csv_blank_profile_not_wildcard(client_and_store):
    # 复核 [9]：提醒档案为空而药物属于其它成员时，CSV 不回填药名
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {"age": "50"})
    med = store.add_medication("妈妈", "华法林", dose="3mg")
    mid = int(med["id"])
    rem = store.add_reminder(
        "用药：华法林", "2026-11-10", profile="", medication_id=mid
    )
    store.complete_reminder(int(rem["id"]))
    resp = client.get("/api/reminders/export.csv?profile=&include_done=true")
    assert resp.status_code == 200
    assert "用药：华法林" in resp.text
    assert "华法林" not in resp.text.replace("用药：华法林", "")


def test_review_overview_unassigned_30d_risk(client_and_store):
    # 复核 [10]：只有 10 天前未指定档案高危会诊时家庭总览仍展示
    client, store = client_and_store
    past = (datetime.now() - timedelta(days=10)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    store._now = lambda: past
    store.save_exchange(
        "s-risk", "头痛", "风险等级：高危，请立即就医。", profile=""
    )
    store._now = lambda: datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    resp = client.get("/api/family/overview?days=7")
    assert resp.status_code == 200, resp.text
    profiles = resp.json()["profiles"]
    assert len(profiles) == 1, profiles
    item = profiles[0]
    assert item["name"] == ""
    assert item["consultations"]["risk"] == "high"
    assert item["attention"]["level"] == "warning"


def test_review_profile_alias_invalidation_wiring():
    # 复核 [11][12]：真实档案名与缓存同步、同名复用使旧别名失效
    source = _app_js()
    setter = source[
        source.index("function setProfiles("):
        source.index("async function fetchProfiles(")
    ]
    assert "realProfileNames.clear();" in setter
    assert "realProfileNames.add(key);" in setter
    assert "delete profileAliasPairs[key];" in setter
    refresh = source[
        source.index("function refreshProfileOptions("):
        source.index("function refreshProfileOptions(") + 900
    ]
    assert "delete profileAliasPairs[String(profileName)];" in refresh
    used = source[
        source.index("async function fetchUsedProfileNames("):
        source.index("async function fetchUsedProfileNames(") + 1400
    ]
    assert "delete profileAliasPairs[String(profileName)];" in used
