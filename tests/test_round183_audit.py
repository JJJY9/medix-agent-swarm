# -*- coding: utf-8 -*-
"""第一百八十三轮审查修复的回归测试。"""
import csv
import io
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
T2 = "2026-06-02T09:00:00"
TOKEN = "r183-secret-token-0123456789"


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
    "text, expected",
    [
        ("胸痛会不会心梗", "胸痛"),
        ("我爸咯血会是肺癌吗", "咯血"),
        ("我爸胸痛会不会心梗", "胸痛"),
        ("胸痛会心梗吗", "胸痛"),
        ("抽搐会癫痫吗", "抽搐"),
        ("呼吸困难会心衰吗", "呼吸困难"),
        ("胸痛会要命吗", "胸痛"),
        ("咯血会是肺癌吗", "咯血"),
        ("胸痛会是肺癌吗", "胸痛"),
    ],
)
def test_worry_question_keeps_complaint(text, expected):
    # 第183轮 [1]：口语担忧问句（裸会不会/会/会是+危急诊断或后果词）
    # 不再按无语境科普整句丢弃，急症不静默漏报
    assert expected in _matches(text), text


def test_educational_question_still_dropped():
    # 对照：科普问法仍按非主诉处理
    assert patient_complaint_text("感冒会不会引起胸痛") == ""
    assert patient_complaint_text("心梗会胸痛吗") == ""
    assert patient_complaint_text("胸痛会不会癌变") == ""


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "field, value",
    [("diagnosis", "糖尿病"), ("visit_date", "2026-06-05")],
)
def test_visit_record_noid_backup_edit_not_duplicated(tmp_path, field, value):
    # 第183轮 [2]：无 id 备份的就诊记录改诊断/就诊日期后重导认领存活行，
    # 不再补插改前旧副本
    st = _store(tmp_path, "s2")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        backup = {"visit_records": [{
            "profile": "妈妈", "visit_date": "2026-06-01",
            "diagnosis": "高血压", "department": "内科", "doctor": "张",
            "facility": "医院", "advice": "低盐", "prescription": "",
            "next_followup_date": "", "note": "", "appointment_id": 0,
            "created_at": T, "updated_at": T,
        }]}
        assert st.import_data(backup)["visit_records"] == 1
        st._now = lambda: T2
        st.update_visit_record_partial(1, **{field: value})
        assert st.import_data(backup)["visit_records"] == 0
        rows = st._conn.execute(
            "SELECT diagnosis, visit_date FROM visit_records ORDER BY id"
        ).fetchall()
        assert len(rows) == 1, [tuple(r) for r in rows]
        assert rows[0]["diagnosis"] == (
            "糖尿病" if field == "diagnosis" else "高血压"
        )
        assert rows[0]["visit_date"] == (
            "2026-06-05" if field == "visit_date" else "2026-06-01"
        )
    finally:
        st.close()


# ---------------------------------------------------------------- [3]
def test_ipv6_proxy_peer_same_prefix_does_not_hard_lock(
    monkeypatch, tmp_path
):
    # 第183轮 [3]：IPv6 受信代理与客户端同 /64 时，共享桶键用独立
    # 命名空间；同 /64 攻击者填满自己的聚合桶后，正确令牌新请求仍按
    # 聚合桶退避放行而不是全家硬 429
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    monkeypatch.setenv("MEDIX_TRUSTED_PROXY_ADDRS", "2001:db8:1::2")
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
    sleeps = []

    async def _fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(api_server, "_auth_sleep", _fake_sleep)
    api_server._known_token_proofs.clear()
    api_server._auth_compare_gates.clear()
    store = SessionStore(str(tmp_path / "s3.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    client = TestClient(
        api_server.app,
        base_url="http://[2001:db8:1::1]",
        client=("2001:db8:1::2", 50000),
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
            for _ in range(100)
        ]
        assert codes == [401] * 100, codes
        same_prefix = client.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": TOKEN,
                "X-Forwarded-For": "2001:db8:1::10",
            },
        )
        assert same_prefix.status_code == 200, same_prefix.text
        other_prefix = client.get(
            "/api/sessions",
            headers={
                "X-Medix-Token": TOKEN,
                "X-Forwarded-For": "2001:db8:9::10",
            },
        )
        assert other_prefix.status_code == 200, other_prefix.text
        no_header = client.get(
            "/api/sessions", headers={"X-Medix-Token": TOKEN}
        )
        assert no_header.status_code == 200, no_header.text
        # 同 /64 聚合桶满后走退避（最多 5 秒）再比较，不是硬 429
        assert sleeps and all(value <= 5.0 for value in sleeps), sleeps
    finally:
        api_server._known_token_proofs.clear()
        api_server._auth_compare_gates.clear()
        client.close()
        store.close()


# ---------------------------------------------------------------- [4][14]
def test_rename_completion_yields_to_session_navigation():
    # 第183轮 [4]：改名 await 期间打开了其它会话，完成回调不得再切回
    source = _app_js()
    func = _func_slice(source, "async function renamePatientProfile(")
    assert "const opNav = openSessionSeq;" in func
    assert "const navigated = openSessionSeq !== opNav;" in func
    assert "if (!navigated && profileSelectionSeq === opSeq) {" in func
    assert "if (profileSelectionSeq !== opSeq || openSessionSeq !== opNav) {" in func
    # 第183轮复核 [6]：initProfiles 内部的 refreshProfileOptions 也要
    # 校验会话导航序号，resolveRenamedActiveProfile 晚到结果不覆盖
    assert "pendingRenamedProfileNav = openSessionSeq;" in func
    refresh = _func_slice(source, "function refreshProfileOptions(")
    assert "renamedNav === openSessionSeq" in refresh
    assert "openSessionSeq === resolveNavSeq" in source


def test_delete_completion_yields_to_session_navigation():
    # 第183轮 [14]：删除 await 期间打开其它会话时保留当前选择，
    # 不再 refreshProfileOptions('') 或新建会话作废刚打开的会话
    func = _func_slice(_app_js(), "async function deletePatientProfile(")
    assert "const opNav = openSessionSeq;" in func
    assert "if (profileSelectionSeq !== opSeq || openSessionSeq !== opNav) {" in func
    assert "const keepSelection = els.profileSelect.value || activeProfileName;" in func
    assert "refreshProfileOptions(keepSelection);" in func
    assert "setPendingSessionReset(true);" in func


# ---------------------------------------------------------------- [5]
def test_deeplink_inflight_empty_restore_clears_previous_patient():
    # 第183轮 [5]：提交瞬间的深链补恢复确认空会话时同样清空上一患者
    # 档案与补充信息，不把旧患者资料带进深链目标会话
    source = _app_js()
    func = _func_slice(source, "async function restoreCurrentSession(")
    marker = "} else if (!restoredInflightDraft && sendInFlight) {"
    branch = func[func.index(marker):func.index(marker) + 1100]
    assert "applyPatientContext({});" in branch
    assert "setActiveProfile(data.profile || '');" in branch
    assert "deepLinkClearedForSend = true;" in branch
    assert "markConfirmedEmptySession(expectedSession);" in branch
    # 第183轮复核 [10]：清空档案后 send 的换档守卫豁免一次，
    # 首问仍按未指定档案留在深链会话里，不把主诉退回
    assert "let clearedByDeepLinkRestore = false;" in source
    assert "!clearedByDeepLinkRestore\n    && submitProfile" in source


def test_open_session_keeps_pending_reset_set_during_open():
    # 第183轮复核 [11]：删除档案等待期间设置的待重置标记不能被在途
    # openSession 的旧快照清掉
    source = _app_js()
    assert "const pendingResetAtOpenStart = pendingSessionReset;" in source
    assert (
        "if (pendingSessionReset && !pendingResetAtOpenStart) {\n"
        "      keepPendingReset = true;\n    }"
        in source
    )
    assert "} else if (!keepPendingReset && !pendingNewDraft) {" in source


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，肚子疼擦拭有点粉色",
        "孕8周，外阴擦拭有点粉色",
        "孕8周，肚子疼擦拭有粉色",
        "孕8周，外阴擦拭有粉色",
        "孕8周，肚子疼擦拭一点粉色",
    ],
)
def test_bare_wiping_keeps_pregnancy_bleeding(text):
    # 第183轮 [6]：裸「擦拭/擦拭一下/擦拭一点粉色」是擦拭检查，
    # 不按擦伤部位排除，孕产期出血急症不静默漏报
    assert "孕产期出血" in _matches(text), text


def test_wipe_medicine_still_not_discharge():
    assert _matches("孕8周，擦了粉底") == []
    assert _matches("孕8周，擦拭药膏") == []


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "怀孕8周，白带偏粉",
        "怀孕8周，分泌物偏粉",
        "怀孕8周，分泌物微粉",
        "怀孕8周，白带有点偏粉",
    ],
)
def test_pink_discharge_pian_fen(text):
    # 第183轮 [7]：白带/分泌物 + 偏粉/微粉 与擦拭分支同口径
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "My father takes warfarin and I also take warfarin. "
        "Can I take ibuprofen?",
        "My father has diabetes and I currently take warfarin. "
        "Can I take ibuprofen?",
    ],
)
def test_english_parallel_subject_self_medication(text):
    # 第183轮 [8]：i 与动词间的 also/currently 等副词不再丢弃患者本人
    # 用药分句，华法林+布洛芬相互作用告警保持
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [9][15]
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，碰了一下头发",
        "吃华法林，撞了一下头绳",
        "吃华法林，磕了一下头灯",
        "吃华法林，碰了一下头盔",
        "吃华法林，撞了一下头像",
        "吃华法林，撞到了头盔",
        "吃华法林，磕了头绳",
        "吃华法林，碰了头灯",
    ],
)
def test_head_trauma_terms_exclude_compound_nouns(text):
    # 第183轮 [9][15]：词表与「撞到了头」分支同样排除 头发/头绳/
    # 头灯/头盔/头像 等非头部复合词，抗凝患者不再误报头部外伤
    assert _matches(text, {"medications": "华法林"}) == [], text


def test_real_head_hit_still_reported():
    assert "抗凝治疗期间头部外伤" in _matches(
        "吃华法林，碰了一下头", {"medications": "华法林"}
    )
    assert "抗凝治疗期间头部外伤" in _matches(
        "吃华法林，撞到了头", {"medications": "华法林"}
    )


# ---------------------------------------------------------------- [10]
def test_completed_reminder_same_timestamp_not_duplicated(tmp_path):
    # 第183轮 [10]：本地已完成且 updated_at==created_at 的提醒在
    # 主键漂移恢复时被认领为终态版本，不再补插旧待办
    st = _store(tmp_path, "s10")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        own = {"reminders": [{
            "profile": "P", "title": "A", "note": "n1",
            "due_at": "2026-12-08", "advance_days": 0, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 0, "created_at": T,
            "updated_at": T,
        }]}
        assert st.import_data(own)["reminders"] == 1
        st._conn.execute("UPDATE reminders SET done = 1 WHERE id = 1")
        st._conn.commit()
        other = {"source_id": "other-src", "reminders": [{
            "id": 5, "profile": "P", "title": "A", "note": "n1",
            "due_at": "2026-12-08", "advance_days": 0, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 0, "created_at": T,
            "updated_at": T,
        }]}
        assert st.import_data(other)["reminders"] == 0
        rows = st._conn.execute(
            "SELECT done FROM reminders ORDER BY id"
        ).fetchall()
        assert [int(r["done"]) for r in rows] == [1], rows
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_completed_appointment_date_syncs_visit(tmp_path):
    # 第183轮 [11]：单次 PATCH 把复诊预约改期并标记完成，就诊复诊日
    # 跟随实际预约日；再次安排复诊不再新建第二条预约与提醒
    st = _store(tmp_path, "s11")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        yesterday = (
            datetime.now() - timedelta(days=1)
        ).strftime("%Y-%m-%d")
        day10 = (
            datetime.now() + timedelta(days=10)
        ).strftime("%Y-%m-%d")
        day12 = (
            datetime.now() + timedelta(days=12)
        ).strftime("%Y-%m-%d")
        visit = st.add_visit_record(
            "妈妈", visit_date=yesterday, diagnosis="高血压",
            department="内科", doctor="张", next_followup_date=day10,
        )
        vid = int(visit["id"])
        first = api_server._schedule_followup_sync(st, vid)
        appt = first["appointment"]
        aid = int(appt["id"])
        st._now = lambda: T2
        st.update_appointment(
            aid, appt["profile"], appt["title"], appt["department"],
            appt["doctor"], appt["location"], f"{day12}T09:00",
            "completed", appt["note"],
        )
        after = st.get_visit_record(vid)
        assert str(after["next_followup_date"])[:10] == day12
        assert int(after["followup_appointment_id"] or 0) == aid
        second = api_server._schedule_followup_sync(st, vid)
        assert second["appointment_created"] is False
        assert int(second["appointment"]["id"]) == aid
        appts = st.list_appointments("妈妈", None, False, 100, 0)
        assert len(appts) == 1, appts
        assert st._conn.execute(
            "SELECT COUNT(*) AS c FROM reminders WHERE done = 0"
        ).fetchone()["c"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_client_ip_key_falls_back_to_appended_address(monkeypatch):
    # 第183轮 [12]：严格解析失败但代理追加地址可证明时，端点限流键
    # 用追加地址而非代理共享桶
    from starlette.requests import Request

    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-real-ip")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    scope = {
        "type": "http", "method": "GET", "path": "/api/x",
        "headers": [
            (b"x-real-ip", b"198.51.100.7"),
            (b"x-real-ip", b"203.0.113.9"),
        ],
        "client": ("127.0.0.1", 12345), "server": ("localhost", 8000),
        "scheme": "http", "query_string": b"",
    }
    request = Request(scope)
    assert api_server._forwarded_client_address(request) == ""
    assert api_server._forwarded_appended_address(request) == "203.0.113.9"
    assert api_server._client_ip_key(request) == "ip:203.0.113.9"
    assert api_server._rate_limit_key(request) == "ip:203.0.113.9"
    assert api_server._budget_source_key(request) == "ip:203.0.113.9"


# ---------------------------------------------------------------- [13]
def test_family_overview_old_high_risk_not_labeled_recent(client_and_store):
    # 第183轮 [13]：8–30 天前的高危会诊不再拼成「近 7 天 N 次（高危）」
    client, store = client_and_store
    past = (datetime.now() - timedelta(days=10)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    store._now = lambda: past
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s-risk", "头痛", "风险等级：高危，请立即就医。", profile="妈妈"
    )
    store._now = lambda: datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    store.save_exchange(
        "s-now", "最近怎么样", "建议多休息、注意观察。", profile="妈妈"
    )
    data = client.get("/api/family/overview?days=7").json()
    mom = [p for p in data["profiles"] if p["name"] == "妈妈"][0]
    info = mom["consultations"]
    assert info["risk"] == "high"
    assert info["risk_in_period"] is False
    assert info["risk_window_days"] == 30
    assert info["risk_answered_at"] == past[:10]
    export = client.get("/api/family/overview/export.csv?days=7")
    rows = list(
        csv.reader(io.StringIO(export.content.decode("utf-8-sig")))
    )
    mom_row = next(row for row in rows[1:] if row[0] == "妈妈")
    assert "近 7 天 1 次（近 30 天最近风险：高危）" in mom_row[8]
    assert "近 7 天 1 次（高危）" not in mom_row[8]


def test_family_overview_recent_risk_stays_inline(client_and_store):
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s-risk", "头痛", "风险等级：高危，请立即就医。", profile="妈妈"
    )
    data = client.get("/api/family/overview?days=7").json()
    mom = [p for p in data["profiles"] if p["name"] == "妈妈"][0]
    assert mom["consultations"]["risk"] == "high"
    assert mom["consultations"]["risk_in_period"] is True
    export = client.get("/api/family/overview/export.csv?days=7")
    rows = list(
        csv.reader(io.StringIO(export.content.decode("utf-8-sig")))
    )
    mom_row = next(row for row in rows[1:] if row[0] == "妈妈")
    assert "（高危）" in mom_row[8]


def test_frontend_risk_window_label():
    source = _app_js()
    assert "consultations.risk_in_period === false" in source
    assert "天最近风险 ${riskLabel}" in source


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，以前没吃过布洛芬，现在能用这个血压计吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用这种创可贴吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用一点退热贴吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用一片退热贴吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用它测血压吗",
        "我在吃华法林，以前没吃过布洛芬，现在能使用一点退热贴吗",
    ],
)
def test_neng_yong_device_object_no_false_alert(text):
    # 第183轮 [16]：能用+指示词/量词仍接非药物宾语时不判成拟用本药
    assert _alerts(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，以前没吃过布洛芬，现在能用吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用这个吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用一点吗",
    ],
)
def test_neng_yong_bare_still_alerts(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [17][18]
def test_family_weekly_no_cross_member_top_and_latest_has_profile(
    client_and_store
):
    # 第183轮 [17][18]：家庭周报最近就诊带成员归属；跨成员合并的
    # 慢病名单/症状 Top 不再下发，单档案视图保持原样
    client, store = client_and_store
    now = datetime.now()
    store.save_profile("妈妈", {"age": "50"})
    store.save_profile("爸爸", {"age": "52"})
    store.add_visit_record(
        "妈妈",
        visit_date=(now - timedelta(days=400)).strftime("%Y-%m-%d"),
        diagnosis="高血压", next_followup_date="",
    )
    store.add_visit_record(
        "爸爸", visit_date=now.strftime("%Y-%m-%d"),
        diagnosis="感冒", next_followup_date="",
    )
    store.add_condition("妈妈", "高血压")
    store.add_condition("爸爸", "糖尿病")
    store.add_symptom("妈妈", "头痛", 3)
    store.add_symptom("妈妈", "头痛", 3)
    store.add_symptom("爸爸", "头痛", 3)
    family = client.get("/api/reports/weekly?days=30").json()
    assert family["visits"]["latest"]["diagnosis"] == "感冒"
    assert family["visits"]["latest"]["profile"] == "爸爸"
    assert family["conditions"]["names"] == []
    assert family["symptoms"]["top"] == []
    mom = client.get(
        "/api/reports/weekly?days=30&profile=妈妈"
    ).json()
    assert mom["visits"]["latest"]["profile"] == "妈妈"
    assert mom["conditions"]["names"] == ["高血压"]
    assert mom["symptoms"]["top"] == [{"symptom": "头痛", "count": 2}]


# ---------------------------------------------------------------- [19]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，内裤上有爽身粉",
        "孕8周，内裤上有点痱子粉",
        "孕8周，护垫上有滑石粉",
        "孕8周，内裤上有面粉",
        "孕8周，内裤上有奶粉",
        "孕8周，内裤上有花粉",
    ],
)
def test_powder_nouns_not_pregnancy_bleeding(text):
    # 第183轮 [19]：裸「粉」须处于颜色连接语境，爽身粉/痱子粉/滑石粉/
    # 面粉/奶粉/花粉等 X粉 名词不误报孕产期出血
    assert _matches(text) == [], text


def test_pale_pink_still_detected():
    assert "孕产期出血" in _matches("孕8周，内裤上有点粉")
    assert "孕产期出血" in _matches("孕8周，擦了偏粉")


# ---------------------------------------------------------------- 复核回归
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，撞到了头发现肿了个包",
        "吃华法林，撞到了头发现流血了",
        "吃华法林，磕了头晕",
        "吃华法林，碰了一下头阵发头晕",
    ],
)
def test_head_trauma_predicate_after_tou_kept(text):
    # 第183轮复核 [1]：「发现/发烧/阵发/头晕」是后续谓语不是头发类
    # 复合词，抗凝患者真实头部外伤不能漏报
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，以前没吃过布洛芬，现在能用这个退烧药吗",
        "我在吃华法林，以前没吃过布洛芬，现在能用一点退烧药吗",
        "我在吃华法林，以前没吃过布洛芬，现在能使用这个退烧药吗",
        "我在吃华法林，以前没吃过布洛芬，现在用一片好吗",
    ],
)
def test_neng_yong_drug_object_still_alerts(text):
    # 第183轮复核 [2]：带药名宾语的拟用问句仍按拟用本药告警
    assert "华法林与非甾体抗炎药" in _alerts(text), text


@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦拭有点泛粉",
        "孕8周，纸上有点泛粉",
        "孕8周，内裤上有点泛粉",
        "孕8周，擦出粉",
    ],
)
def test_pink_discharge_fan_pink(text):
    # 第183轮复核 [3]：泛粉/擦出粉等口语粉色分泌物仍判孕产期出血
    assert "孕产期出血" in _matches(text), text


def test_noid_other_backup_same_second_edit_not_swallowed(tmp_path):
    # 第183轮复核 [4]：另一份无 id 旧备份的同秒不同记录不能被已编辑
    # 的本行（来源侧车属于另一备份）认领吞掉
    st = _store(tmp_path, "s2b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        base = {
            "profile": "妈妈", "visit_date": "2026-06-01",
            "department": "内科", "doctor": "张", "facility": "医院",
            "advice": "低盐", "prescription": "", "next_followup_date": "",
            "note": "", "appointment_id": 0, "created_at": T,
            "updated_at": T,
        }
        backup_a = {"visit_records": [{**base, "diagnosis": "高血压"}]}
        assert st.import_data(backup_a)["visit_records"] == 1
        st._now = lambda: T2
        st.update_visit_record_partial(1, diagnosis="糖尿病")
        backup_b = {"visit_records": [{**base, "diagnosis": "冠心病"}]}
        assert st.import_data(backup_b)["visit_records"] == 1
        rows = st._conn.execute(
            "SELECT diagnosis FROM visit_records ORDER BY id"
        ).fetchall()
        assert sorted(r["diagnosis"] for r in rows) == ["冠心病", "糖尿病"]
        # 同一备份 A 重导仍认领已编辑行，不补插旧副本
        assert st.import_data(backup_a)["visit_records"] == 0
    finally:
        st.close()


def test_disease_subject_educational_question_dropped():
    # 第183轮复核 [7]：病名/危险因素 + 会 + 危急病名 是科普问法，
    # 不按担忧主诉保留、不误报颅内出血急症
    for text in (
        "高血压会脑出血吗",
        "脑出血会癫痫吗",
        "中风会脑出血吗",
        "高血压会不会脑出血",
        "高血压会是脑出血吗",
        "糖尿病会脑出血吗",
    ):
        assert patient_complaint_text(text) == "", text
        assert _matches(text) == [], text


def test_terminal_conflict_not_swallowed_medications(tmp_path):
    # 第183轮复核 [8]：本地与备份都已是终态但停药原因/日期不同时
    # 不能借终态豁免吞掉备份记录
    src = _store(tmp_path, "s8src")
    try:
        src._now = lambda: T
        src.save_profile("P", {})
        src.add_medication(
            "P", "阿司匹林", "100mg", frequency="每日1次",
            started_at="2026-01-01",
        )
        base = dict(src.export_data()["medications"][0])
    finally:
        src.close()
    base.update({
        "id": 1, "active": 0, "stopped_at": "2026-04-20",
        "stop_reason": "疗程结束", "created_at": T, "updated_at": T,
    })
    other = dict(base)
    other.update({
        "id": 2, "stopped_at": "2026-05-01", "stop_reason": "副作用",
    })
    st = _store(tmp_path, "s8dst")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        assert st.import_data({"medications": [base]})["medications"] == 1
        assert st.import_data({"medications": [other]})["medications"] == 1
        rows = st._conn.execute(
            "SELECT stop_reason FROM medications ORDER BY id"
        ).fetchall()
        assert sorted(r["stop_reason"] for r in rows) == [
            "副作用", "疗程结束",
        ]
    finally:
        st.close()
