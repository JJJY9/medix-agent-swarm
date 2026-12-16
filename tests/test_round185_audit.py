# -*- coding: utf-8 -*-
"""第一百八十五轮审查修复的回归测试。"""
import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import (
    _patient_self_mentioned,
    check_medication_safety,
)
from core.ratelimit import SlidingWindowLimiter
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:00:00"
TOKEN = "r185-secret-token-0123456789"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx=None):
    result = check_medication_safety(text, ctx or {})
    return [a.get("title") for a in result.get("alerts") or []]


def _store(tmp_path, tag="s"):
    return SessionStore(str(tmp_path / f"{tag}.db"))


def _rows(store, sql, params=()):
    return [dict(r) for r in store._conn.execute(sql, params).fetchall()]


def _app_js():
    return (ROOT / "web" / "app.js").read_text(encoding="utf-8")


def _func_slice(source, start_marker):
    start = source.index(start_marker)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"函数未闭合：{start_marker}")


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False)
    store = SessionStore(str(tmp_path / "round185.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text,label",
    [
        ("胸口闷痛会不会心梗", "胸痛"),
        ("胸部闷痛会不会心梗", "胸痛"),
        ("心口窝疼会不会心梗", "胸痛"),
        ("说话含糊会不会中风", "言语不清"),
        ("嘴角有点歪会不会中风", "口角歪斜"),
        ("一侧手脚发麻会不会中风", "单侧肢体无力"),
        ("半边身子发麻会不会中风", "单侧肢体无力"),
        ("吐了一口血会不会是肺癌", "呕血"),
    ],
)
def test_worry_subject_variants_kept(text, label):
    # 第185轮 [1]：裸「会不会+急症」担忧问句的症状主语表漏掉插入修饰
    # 同义写法，真实急症主诉被科普过滤整句丢弃
    assert patient_complaint_text(text) != "", text
    assert label in _matches(text), text


def test_worry_subject_sputum_blood_not_dropped():
    # 痰中带血作为症状主语同样不能按科普整句丢弃
    assert patient_complaint_text("痰中带血会不会肺癌") == (
        "痰中带血会不会肺癌"
    )


def test_worry_subject_variants_controls():
    # 病名+病名科普仍丢弃
    assert patient_complaint_text("高血压会不会脑出血") == ""
    assert _matches("高血压会不会脑出血") == []


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text,label",
    [
        ("冒冷汗，胸痛是什么病", "胸痛"),
        ("出冷汗，胸痛是什么病", "胸痛"),
        ("冒冷汗，胸痛见于什么病", "胸痛"),
        ("冒冷汗，胸痛的原因有哪些", "胸痛"),
        ("拉肚子，抽搐是什么病", "抽搐"),
        ("拉肚子，咯血是什么病", "咯血"),
    ],
)
def test_colloquial_symptom_context_keeps_definition(text, label):
    # 第185轮 [2]：冒冷汗/拉肚子等口语症状同样建立患者症状语境，
    # 后置定义问句中的急症症状不能当科普丢弃
    assert label in _matches(text), text


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "什么是高血压，会不会脑出血",
        "高血压是什么病，会脑出血吗",
        "什么是高血压，会不会是脑出血",
        "什么是糖尿病，会不会中风",
    ],
)
def test_bare_worry_after_disease_definition_dropped(text):
    # 第185轮 [3]：纯病名定义问句后的裸担忧续句是科普，不触发急症
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


@pytest.mark.parametrize(
    "text,label",
    [
        ("胸痛是什么病，会不会心梗", "胸痛"),
        ("什么是胸痛，会不会心梗", "胸痛"),
        ("胸痛是什么病，会心梗吗", "胸痛"),
    ],
)
def test_bare_worry_after_symptom_definition_kept(text, label):
    assert label in _matches(text), text


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停药有风险吗，我现在能吃布洛芬吗",
        "华法林停药可以吃布洛芬吗",
        "停用华法林有风险吗，能吃布洛芬吗",
        "华法林停用需要注意什么，我现在能吃布洛芬吗",
        "华法林停用注意事项有哪些，能吃布洛芬吗",
    ],
)
def test_stop_verb_question_predicate_still_in_use(text):
    # 第185轮 [4]：停药动词后接疑问/担忧谓语是询问而非已停药
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_stop_verb_question_controls():
    # 明确陈述已停药仍按停药处理
    assert not any(
        "华法林" in title
        for title in _alerts("华法林停用两年了，能吃布洛芬吗")
    )
    # 一个分句陈述停药、下一分句询问另一药时不误判
    assert not any(
        "华法林" in title
        for title in _alerts("华法林停药了，能吃布洛芬吗")
    )


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "华法林改成了氯吡格雷，能吃布洛芬吗",
        "华法林换成了利伐沙班，能吃布洛芬吗",
        "华法林改吃氯吡格雷，能吃布洛芬吗",
        "I switched from warfarin to clopidogrel, can I take ibuprofen?",
        "I changed from warfarin to rivaroxaban, can I take ibuprofen?",
    ],
)
def test_switch_verb_forms_drop_old_drug(text):
    # 第185轮 [5]：换药动词备选顺序/覆盖与英文换药语序
    assert not any("华法林" in title for title in _alerts(text)), text


def test_switch_verb_aspirin_only_duplicate():
    titles = _alerts("华法林换成了阿司匹林，能吃布洛芬吗")
    assert "重复使用非甾体抗炎药" in titles
    assert "华法林与非甾体抗炎药" not in titles


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "My father takes warfarin and I'm wondering if he can take ibuprofen.",
        "My father takes warfarin and I'm asking whether he can take ibuprofen.",
        "My father takes warfarin and I've been wondering if he can take ibuprofen.",
        "My father takes warfarin and I was wondering if he can take ibuprofen.",
    ],
)
def test_english_family_questioning_frames_not_self(text):
    # 第185轮 [6]：负向前瞻作用于两个分支，I'm wondering/asking 不归患者本人
    assert _patient_self_mentioned(text.lower()) is False, text
    assert _alerts(text) == [], text


def test_english_self_medication_still_attributed():
    assert _patient_self_mentioned(
        "my father takes warfarin and i also take warfarin"
    ) is True
    assert _patient_self_mentioned("i'm taking warfarin") is True
    assert _patient_self_mentioned("i have been taking warfarin") is True


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "我停了华法林。两天了，还在咳嗽，能吃布洛芬吗",
        "我停了华法林。快半个月了，能吃布洛芬吗",
    ],
)
def test_recent_stop_does_not_cross_period(text):
    # 第185轮 [7]：中文跨逗号近期停药桥接不能跨过句号
    assert _alerts(text) == [], text


def test_recent_stop_comma_still_bridged():
    assert "华法林与非甾体抗炎药" in _alerts(
        "我停了华法林，两天了，能吃布洛芬吗"
    )


# ---------------------------------------------------------------- [8]
def test_moved_soft_foreign_guard_on_drift_and_no_id(tmp_path):
    # 第185轮 [8]：moved_soft 的跨成员归属守卫在无 id 备份/主键漂移时
    # 不能恒为假，否则被删成员记录丢失
    src = _store(tmp_path, "s8src")
    try:
        src._now = lambda: T
        src.save_profile("爸爸", {})
        src.save_profile("妈妈", {})
        src.add_reminder("C", "2026-12-08", note="n1", profile="爸爸")
        src.add_reminder("A", "2026-12-08", note="n1", profile="爸爸")
        src.add_reminder("tmp", "2026-12-08", note="ntmp", profile="妈妈")
        src.add_reminder("A", "2026-12-08", note="n3", profile="妈妈")
        src.delete_reminder(3)
        backup = src.export_data()
    finally:
        src.close()

    def _run(data, tag):
        dst = _store(tmp_path, tag)
        try:
            dst._now = lambda: T
            dst.save_profile("爸爸", {})
            dst.save_profile("妈妈", {})
            dst.add_reminder("C", "2026-12-08", note="n1", profile="爸爸")
            dst.add_reminder("A", "2026-12-08", note="n1", profile="爸爸")
            dst.add_reminder("A", "2026-12-08", note="n3", profile="妈妈")
            dst._now = lambda: T2
            dst.update_reminder(1, profile="妈妈")
            dst.delete_reminder(2)
            dst.update_reminder(3, note="n1")
            first = dst.import_data(data)
            second = dst.import_data(data)
            rows = [
                (r["profile"], r["title"], r["note"])
                for r in _rows(
                    dst,
                    "SELECT profile, title, note FROM reminders"
                    " ORDER BY id",
                )
            ]
            assert first["reminders"] == 2, first
            assert second["reminders"] == 0, second
            assert ("爸爸", "A", "n1") in rows, rows
            assert len(rows) == 4, rows
            return rows
        finally:
            dst.close()

    _run(backup, "s8dst_id")
    no_id = json.loads(json.dumps(backup))
    for item in no_id["reminders"]:
        item.pop("id", None)
    no_id.pop("checksum", None)
    _run(no_id, "s8dst_no_id")


# ---------------------------------------------------------------- [9]
def test_negative_synthetic_claim_owner_reimport_idempotent(tmp_path):
    # 第185轮 [9]：无 id/去重行的负合成键 raw_id 同样记录 claim_owner，
    # 二次导入不再把兄弟已认领副本当未存活而重复补插
    st = _store(tmp_path, "s9")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("A", {})
        st.add_reminder(
            "复查", "2026-12-09", note="n1", advance_days=0, profile="A"
        )
        st.add_reminder(
            "X", "2026-12-08", note="n1", advance_days=1, profile="A"
        )
        backup = st.export_data()
        for item in backup["reminders"]:
            item.pop("id", None)
        backup.pop("checksum", None)
        st._now = lambda: "2026-01-01T09:00:00"
        st.update_reminder(1, title="X")
        st.delete_reminder(2)
        counts = [st.import_data(backup)["reminders"] for _ in range(3)]
        assert counts == [1, 0, 0], counts
        rows = _rows(
            st,
            "SELECT id, profile, title, note, due_at, advance_days"
            " FROM reminders ORDER BY id",
        )
        assert len(rows) == 2, rows
        assert any(
            row["title"] == "X" and row["advance_days"] == 1
            for row in rows
        ), rows
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_note_ownership_scope_and_claimed_survivor(tmp_path):
    # 第185轮 [10]：无关同秒备份行不能凭备注串认领候选；已认领改挂
    # 存活行仍算兄弟存活证据，二次导入不重复补插
    st = _store(tmp_path, "s10")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("A", {})
        st.save_profile("B", {})
        st.add_reminder(
            "X", "2026-12-09", note="n1", advance_days=0, profile="B"
        )
        st.add_reminder(
            "复查", "2026-12-08", note="n3", advance_days=1, profile="A"
        )
        st.add_reminder(
            "复查", "2026-12-08", note="n3", advance_days=1, profile="A"
        )
        backup = st.export_data()
        st._now = lambda: "2026-01-01T09:00:00"
        st.update_reminder(1, profile="A")
        st.update_reminder(2, note="n1")
        st.update_reminder(3, note="n1")
        counts = [st.import_data(backup)["reminders"] for _ in range(3)]
        assert counts[1:] == [0, 0], counts
        rows = _rows(st, "SELECT id FROM reminders")
        assert len(rows) == 3, counts
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_detached_followup_unrelated_note_date_writes_tombstone(tmp_path):
    # 第185轮 [11]：脱钩复诊提醒备注改成无关日期后删除仍要写墓碑，
    # 改期不能复活已删除提醒
    st = _store(tmp_path, "s11")
    try:
        st.save_profile("妈妈", {})
        due_day = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
        next_day = (datetime.now() + timedelta(days=20)).strftime("%Y-%m-%d")
        visit = st.add_visit_record(
            "妈妈", visit_date="2026-01-01", diagnosis="复查",
            next_followup_date=due_day,
        )
        vid = visit["id"]
        appt = st.add_appointment(
            "妈妈", "复诊", scheduled_at=f"{due_day}T09:00:00",
            owner_visit_id=vid,
            note=f"由就诊记录 #{vid} 自动创建",
        )
        aid = appt["id"]
        reminder, _created = st.ensure_reminder(
            "复诊", f"{due_day}T08:00:00", f"复诊 {due_day}", "",
            "妈妈", 1, 0, 0, 0, False,
        )
        rid = reminder["id"]
        st._conn.execute(
            "UPDATE visit_records SET followup_reminder_id = ?"
            " WHERE id = ?",
            (rid, vid),
        )
        st._conn.commit()
        st.update_reminder(rid, note="带 2026-12-11 的化验单")
        assert st.delete_reminder(rid) is True
        assert st.get_app_state(f"reminder_deleted_{aid}")
        assert st.get_app_state(f"reminder_deleted_plan_{aid}") == due_day
        st.update_appointment(
            aid, "妈妈", "复诊", scheduled_at=f"{next_day}T09:00:00"
        )
        pending = _rows(
            st, "SELECT id FROM reminders WHERE appointment_id = ?",
            (aid,),
        )
        assert pending == [], pending
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_restore_old_backup_after_delete_recreate_archives_rows(tmp_path):
    # 第185轮 [12]：删除并重建同名档案后，恢复删除前旧备份不能把
    # 已删除患者记录并进新患者档案
    st = _store(tmp_path, "s12")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {"age": "70"})
        st.add_condition("妈妈", "高血压", status="active")
        st.add_reminder("old-mama", "2026-12-08", profile="妈妈")
        st._now = lambda: "2026-01-02T08:00:00"
        backup = st.export_data()
        st._now = lambda: "2026-01-03T08:00:00"
        assert st.delete_profile("妈妈") is True
        st._now = lambda: "2026-01-04T08:00:00"
        st.save_profile("妈妈", {"age": "20"})
        result = st.import_data(backup)
        assert result["invalid"] == 0, result
        conds = _rows(st, "SELECT profile, name FROM conditions")
        rems = _rows(st, "SELECT profile, title FROM reminders")
        assert all(r["profile"] != "妈妈" for r in conds), conds
        assert all(r["profile"] != "妈妈" for r in rems), rems
        assert any(r["profile"].startswith("妈妈（已删除") for r in conds)
        live_conds = st.list_conditions("妈妈", True, None, 100)
        assert live_conds == []
    finally:
        st.close()


# ---------------------------------------------------------------- [13]
def test_unscoped_metric_summary_no_cross_member_daily_total(tmp_path):
    # 第185轮 [13]：无 profile 的全员 summary 不把成员步数相加成人均/今日累计
    st = _store(tmp_path, "s13")
    try:
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        today = datetime.now().strftime("%Y-%m-%d")
        st.add_metric("妈妈", "steps", 3000, measured_at=f"{today}T08:00")
        st.add_metric("爸爸", "steps", 2000, measured_at=f"{today}T09:00")
        unscoped = st.metric_summary(None, "steps", 7)
        assert unscoped["all_profiles"] is True
        assert unscoped["daily_total"] is None
        assert unscoped["daily_count"] == 0
        assert unscoped["daily_within_target"] is None
        mom = st.metric_summary("妈妈", "steps", 7)
        assert mom["all_profiles"] is False
        assert mom["daily_total"] == 3000.0
        assert mom["daily_count"] == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_update_vaccination_migrates_done_reminders(tmp_path):
    # 第185轮 [14]：疫苗改档案时已完成接种提醒同样迁移且不改 updated_at
    st = _store(tmp_path, "s14")
    try:
        today = datetime.now().date()
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        due = (today + timedelta(days=20)).isoformat()
        vac = st.add_vaccination(
            "妈妈", "流感疫苗", 1, vaccinated_at="2026-01-01", next_due=due
        )
        vid = vac["id"]
        reminder, _created = st.ensure_reminder(
            "接种：流感疫苗（第2剂）", due, "疫苗接种提醒", "",
            "妈妈", 7, 0, vid, 0, False,
        )
        rid = reminder["id"]
        st.complete_reminder(rid)
        before = _rows(
            st, "SELECT updated_at FROM reminders WHERE id = ?", (rid,)
        )[0]["updated_at"]
        st.update_vaccination(
            vid, "爸爸", "流感疫苗", 1, vaccinated_at="2026-01-01",
            next_due=due, note="",
        )
        row = _rows(
            st,
            "SELECT profile, done, updated_at FROM reminders WHERE id = ?",
            (rid,),
        )[0]
        assert row["profile"] == "爸爸", row
        assert int(row["done"]) == 1
        assert row["updated_at"] == before
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def _make_request(headers, client_host="127.0.0.1"):
    from starlette.requests import Request

    scope = {
        "type": "http", "method": "GET", "path": "/api/x",
        "headers": [
            (key.lower().encode(), value.encode())
            for key, value in headers
        ],
        "client": (client_host, 12345),
        "server": ("localhost", 8000),
        "scheme": "http", "query_string": b"",
    }
    return Request(scope)


def test_loose_forwarded_parse_rejects_unclosed_quote(monkeypatch):
    # 第185轮 [15]：宽松回退只解析最后一段的合法 for 参数，拒绝未闭合引号
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "forwarded")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    unclosed = _make_request([("forwarded", 'for="203.0.113.7')])
    assert api_server._forwarded_appended_address(unclosed) == ""
    trailing_ok = _make_request(
        [("forwarded", 'for="broken, for=203.0.113.9')]
    )
    assert api_server._forwarded_appended_address(trailing_ok) == (
        "203.0.113.9"
    )
    quoted_ok = _make_request(
        [("forwarded", 'proto=https; for="203.0.113.8"')]
    )
    assert api_server._forwarded_appended_address(quoted_ok) == (
        "203.0.113.8"
    )


def test_malformed_forwarded_rotation_capped(monkeypatch):
    # 第185轮 [15]：严格解析失败但宽松回退取得追加地址时走轮换预算分支；
    # 未闭合引号的畸形头同样被预算/闸门限制，不能无限比较令牌
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "forwarded")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    monkeypatch.setattr(
        api_server, "auth_failure_limiter",
        SlidingWindowLimiter(10, window=300),
    )
    monkeypatch.setattr(
        api_server, "auth_failure_limiter_loopback",
        SlidingWindowLimiter(100, window=300),
    )
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 53001),
    )
    try:
        codes = []
        for index in range(12):
            response = client.get(
                "/api/sessions",
                headers={
                    "X-Medix-Token": "bad",
                    "Forwarded": f'for="203.0.113.{index + 1}',
                },
            )
            codes.append(response.status_code)
        assert 429 in codes, codes
    finally:
        api_server._known_token_proofs.clear()


# ---------------------------------------------------------------- [16]
def test_endpoint_rate_limit_rotation_budget_loopback_proxy(monkeypatch):
    # 第185轮 [16]：受信回环代理伪装追加地址逐请求轮换不能无限获得
    # 端点限流额度（chat/diagnose/knowledge/附件等的聚合预算）
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    old_limiter = api_server.diagnose_limiter
    monkeypatch.setattr(
        api_server, "diagnose_limiter", SlidingWindowLimiter(5, window=60)
    )
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 53002),
    )
    try:
        same = [
            client.get(
                "/api/diagnose/llm",
                headers={
                    "X-Medix-Token": TOKEN,
                    "X-Forwarded-For": "198.51.100.1",
                },
            ).status_code
            for _ in range(7)
        ]
        assert 429 not in same[:5], same
        assert same[5] == 429, same

        monkeypatch.setattr(
            api_server, "diagnose_limiter",
            SlidingWindowLimiter(5, window=60),
        )
        rotating = [
            client.get(
                "/api/diagnose/llm",
                headers={
                    "X-Medix-Token": TOKEN,
                    "X-Forwarded-For": f"198.51.100.{30 + index}",
                },
            ).status_code
            for index in range(20)
        ]
        assert 429 in rotating, rotating
        assert rotating.index(429) <= 12, rotating
    finally:
        api_server.diagnose_limiter = old_limiter
        api_server._known_token_proofs.clear()


# ---------------------------------------------------------------- [17]
def test_family_health_insights_lists_all_low_adherence(client_and_store):
    # 第185轮 [17]：家庭健康提示依从性告警列出每位低打卡成员而非仅最差一条
    client, store = client_and_store
    today = datetime.now().date()
    start = (today - timedelta(days=6)).isoformat()
    store.save_profile("妈妈", {})
    store.save_profile("爸爸", {})
    for profile in ("妈妈", "爸爸"):
        med = store.add_medication(
            profile, "氨氯地平", "5mg", frequency="每日2次",
            started_at=start,
        )
        if profile == "爸爸":
            for offset in (2, 1, 0):
                day = (today - timedelta(days=offset)).isoformat()
                store.add_medication_log(med["id"], taken_at=f"{day}T08:00")
    data = client.get(
        "/api/health/insights", params={"days": 30}
    ).json()
    titles = [
        item["title"] for item in data["insights"]
        if item.get("key") == "adherence"
    ]
    assert any("妈妈" in title and "氨氯地平" in title for title in titles), titles
    assert any("爸爸" in title and "氨氯地平" in title for title in titles), titles


# ---------------------------------------------------------------- [18]
def test_family_weekly_streak_per_member_not_union(client_and_store):
    # 第185轮 [18]：家庭周报 streak 不能把不同成员记录日期并集当连续天数
    client, store = client_and_store
    today = datetime.now().date()
    yesterday = (today - timedelta(days=1)).isoformat()
    store.save_profile("妈妈", {})
    store.save_profile("爸爸", {})
    store.add_metric("妈妈", "weight", 60, measured_at=f"{yesterday}T08:00")
    store.add_metric(
        "爸爸", "weight", 70, measured_at=f"{today.isoformat()}T08:00"
    )
    report = client.get(
        "/api/reports/weekly", params={"include_previous": "false"}
    ).json()
    streak = report["streak"]
    assert streak["current"] == 1, streak
    assert streak["best"] == 1, streak
    assert streak["member"] in ("妈妈", "爸爸"), streak
    assert set(streak["by_member"]) == {"妈妈", "爸爸"}, streak
    mom_report = client.get(
        "/api/reports/weekly", params={"profile": "妈妈"}
    ).json()
    assert mom_report["streak"]["current"] == 1


# ---------------------------------------------------------------- [19]
def test_family_compare_daily_keeps_empty_member_and_day_count(
    client_and_store
):
    # 第185轮 [19]：家庭指标对比每日累计分支保留无记录成员，count 为
    # 记录条数、day_count 为天数；CSV 对每日累计指标按天/日均展示
    client, store = client_and_store
    today = datetime.now().date()
    t = today.isoformat()
    y = (today - timedelta(days=1)).isoformat()
    store.save_profile("妈妈", {"age": "50"})
    store.save_profile("爸爸", {"age": "55"})
    store.add_metric("妈妈", "steps", 3000, measured_at=f"{t}T08:00")
    store.add_metric("妈妈", "steps", 4000, measured_at=f"{t}T09:00")
    store.add_metric("妈妈", "steps", 5000, measured_at=f"{y}T08:00")
    data = client.get(
        "/api/family/compare", params={"metric": "steps", "days": 7}
    ).json()
    by_name = {row["name"]: row for row in data["profiles"]}
    assert "爸爸" in by_name, data["profiles"]
    dad = by_name["爸爸"]
    assert dad["count"] == 0 and dad["day_count"] == 0
    assert dad["avg_value1"] is None and dad["latest"] is None
    mom = by_name["妈妈"]
    assert mom["count"] == 3
    assert mom["day_count"] == 2
    assert mom["avg_value1"] == 6000.0
    csv_resp = client.get(
        "/api/family/compare/export.csv",
        params={"metric": "steps", "days": 7},
    )
    csv_rows = csv_resp.text.lstrip("﻿").splitlines()
    assert csv_rows[0].startswith("档案,指标,单位,天数,日均")
    assert "记录天数" in csv_rows[0]
    mom_line = next(line for line in csv_rows[1:] if line.startswith("妈妈"))
    cols = mom_line.split(",")
    assert cols[4] == "6000"
    assert cols[7] == "2"


# ---------------------------------------------------------------- [20]
def test_start_new_session_finally_finalizes_pending_cleanup():
    # 第185轮 [20]：新建会话失败/被接管后 finally 结算挂起的删除清理
    source = _app_js()
    start = _func_slice(source, "async function startNewSession(")
    finally_block = start[start.index("} finally {"):]
    assert "finalizePendingDeletedProfileCleanup();" in finally_block
    assert "if (seq === openSessionSeq)" in finally_block


# ---------------------------------------------------------------- [21]
def test_open_session_resolves_alias_and_refreshes_stale_profiles():
    # 第185轮 [21]：openSession 先按别名解析服务端档案名，缓存缺档时刷新
    source = _app_js()
    open_func = _func_slice(source, "async function openSession(")
    assert "resolveProfileAliasName(" in open_func
    assert "await fetchProfiles();" in open_func
    assert "profileCacheRefreshed = true;" in open_func
    assert "resolveProfileAliasName(rawSessionProfile);" in open_func
    assert "refreshProfileOptions(" in open_func
    render_start = source.index("function renderStoredMessages(")
    render_end = source.index("\nlet openSessionSeq = 0;", render_start)
    render_block = source[render_start:render_end]
    assert "const resolvedSessionProfile = resolveProfileAliasName(profile || '');" in render_block
    assert "setActiveProfile(resolvedSessionProfile);" in render_block


# ---------------------------------------------------------------- [22]
def test_preserve_draft_profile_uses_deleted_sentinel():
    # 第185轮 [22]：档案已删除时恢复路径写已删除哨兵而非旧档案名
    source = _app_js()
    func = _func_slice(source, "function preserveDraftProfile(")
    assert "profile = DELETED_DRAFT_PROFILE;" in func
    assert "DELETED_DRAFT_PROFILE" in func


# ---------------------------------------------------------------- [23]
def test_delete_profile_404_recheck_fails_closed():
    # 第185轮 [23]：删除 404 的列表复核在非 2xx/异常 JSON 时 fail closed
    source = _app_js()
    func = _func_slice(source, "async function deletePatientProfile(")
    assert "listingOk" in func
    assert "Array.isArray(listingData.profiles)" in func
    assert "无法确认删除结果，请刷新页面后重试" in func
    assert "if (!res.ok) {" in func


# ================================================================ 复核回归
# 以下为第185轮复核工作流（4 视角 finder + 对抗验证）确认的回归用例

# ---------------------------------------------------------------- 复核 [0]
@pytest.mark.parametrize(
    "text",
    [
        "华法林能否改服氯吡格雷，能吃布洛芬吗",
        "华法林可以改用阿司匹林吗，能吃布洛芬吗",
        "华法林能不能换用氯吡格雷，能吃布洛芬吗",
        "华法林想改用氯吡格雷，能吃布洛芬吗",
    ],
)
def test_review_switch_intent_question_keeps_current_drug(text):
    # 复核 [0]：换药疑问/意向句仍在服用原药，不能按已换药停用
    assert "华法林与非甾体抗炎药" in _alerts(text), text


@pytest.mark.parametrize(
    "text",
    [
        "我停用华法林两年了呢，能吃布洛芬吗",
        "停用华法林两年了呢，能吃布洛芬吗",
        "停用华法林两年后可以吃布洛芬吗",
    ],
)
def test_review_stop_statement_with_duration_not_question(text):
    # 复核 [8]：明确远期停药陈述（含语气词/对另一药的能吃）仍按已停药
    assert not any("华法林" in title for title in _alerts(text)), text


def test_review_dropped_family_clause_keeps_sentence_boundary():
    # 复核 [7]：丢弃中间家属分句时保留句号边界，不跨句桥接近期停药
    from core.medication_safety import _patient_medication_text

    text = "我停了华法林，我爸也吃阿司匹林。两天了，能吃布洛芬吗"
    cleaned = _patient_medication_text(text, {})
    assert "。" in cleaned, cleaned
    assert _alerts(text) == [], text
    english = (
        "I stopped taking warfarin, my father takes aspirin. "
        "two days ago, can I take ibuprofen?"
    )
    assert _alerts(english) == [], english


# ---------------------------------------------------------------- 复核 [5][6]
@pytest.mark.parametrize(
    "text",
    [
        "嘴角没歪会不会是脑出血",
        "半边身子没有麻木会不会脑出血",
        "说话不含糊会不会脑出血",
        "一侧手脚没有发麻会不会脑出血",
    ],
)
def test_review_negated_variant_not_worry_subject(text):
    # 复核 [5]：被否定的症状变体不能作为担忧问句的症状主语
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


def test_review_positive_variant_worry_still_kept():
    assert "口角歪斜" in _matches("嘴角有点歪会不会中风")


@pytest.mark.parametrize(
    "text",
    [
        "没有拉肚子，抽搐见于什么病",
        "没有冒冷汗，胸痛见于什么病",
    ],
)
def test_review_negated_colloquial_context_no_red_flag(text):
    # 复核 [6]：否定铺垫不建立症状语境，后置定义问句不触发急症
    assert _matches(text) == [], text


# ---------------------------------------------------------------- 复核 [1]
def test_review_restore_old_backup_repeated_import_idempotent(tmp_path):
    # 复核 [1]：删除重建同名档案后重复导入同一旧备份保持幂等，
    # 归档标识稳定且不再整批复制记录
    st = _store(tmp_path, "r1")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {"age": "70"})
        st.add_condition("妈妈", "高血压", status="active")
        st.add_reminder("old-mama", "2026-12-08", profile="妈妈")
        st._now = lambda: "2026-01-02T08:00:00"
        backup = st.export_data()
        st._now = lambda: "2026-01-03T08:00:00"
        assert st.delete_profile("妈妈") is True
        st._now = lambda: "2026-01-04T08:00:00"
        st.save_profile("妈妈", {"age": "20"})
        for _ in range(3):
            result = st.import_data(backup)
            assert result["conditions"] == 0 and result["reminders"] == 0
        conds = _rows(st, "SELECT profile, name FROM conditions")
        rems = _rows(st, "SELECT profile, title FROM reminders")
        assert [r["profile"] for r in conds] == ["妈妈（已删除）"], conds
        assert [r["profile"] for r in rems] == ["妈妈（已删除）"], rems
        assert len(conds) == 1 and len(rems) == 1
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [9]
def test_review_noid_moved_survivor_not_blocked_by_foreign_guard(tmp_path):
    # 复核 [9]：兄弟备份行已有独立存活行时，改挂存活行仍可被本行认领
    st = _store(tmp_path, "r9")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {"age": "50"})
        st.save_profile("爸爸", {"age": "52"})
        st.add_reminder("复诊", "2026-12-09", note="n1", profile="妈妈")
        st.add_reminder("复诊", "2026-12-09", note="n2", profile="爸爸")
        st._now = lambda: T2
        st.update_reminder(1, profile="爸爸")
        backup = st.export_data()
        for item in backup["reminders"]:
            item.pop("id", None)
        backup.pop("checksum", None)
        first = st.import_data(backup)
        assert first["reminders"] == 0, first
        rows = _rows(st, "SELECT id, profile, title, note FROM reminders")
        assert len(rows) == 2, rows
        assert st.import_data(backup)["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [10]
def test_review_custom_note_old_plan_no_tombstone(tmp_path):
    # 复核 [10]：自定义文案「复查 <日期>」与提醒自身到期日一致的旧计划
    # 提醒删除时不写当前预约墓碑
    st = _store(tmp_path, "r10")
    try:
        st.save_profile("妈妈", {"age": "60"})
        visit = st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-02-01",
        )
        vid = visit["id"]
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-12T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=0,
        )
        aid = appt["id"]
        reminder = st.add_reminder(
            "复查", "2026-11-30", note="复查 2026-11-30",
            profile="妈妈", appointment_id=0,
        )
        rid = reminder["id"]
        st.set_visit_followup_links(vid, 0, rid)
        st.delete_reminder(rid)
        assert not str(
            st.get_app_state(f"reminder_deleted_{aid}") or ""
        )
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [2][11]
def test_review_endpoint_rotation_budget_only_counts_new_addresses(
    monkeypatch,
):
    # 第186轮 [6] 契约调整：聚合预算改为按请求记账（不再只按新地址
    # 记 1 次），否则先播种 2×limit 个地址再各自用满每地址额度会把
    # 总请求量放大到 limit×地址数。diagnose limit=5 → 预算上限
    # max(10, 5*2)=10 个请求；3 个地址合计前 10 个放行、其余 429
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    old_limiter = api_server.diagnose_limiter
    monkeypatch.setattr(
        api_server, "diagnose_limiter", SlidingWindowLimiter(5, window=60)
    )
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 53003),
    )
    try:
        codes = []
        for offset in range(3):
            xff = f"198.51.100.{10 + offset}"
            for _ in range(4):
                codes.append(client.get(
                    "/api/diagnose/llm",
                    headers={
                        "X-Medix-Token": TOKEN,
                        "X-Forwarded-For": xff,
                    },
                ).status_code)
        assert 429 not in codes[:10], codes
        assert codes[10:] == [429, 429], codes
    finally:
        api_server.diagnose_limiter = old_limiter
        api_server._known_token_proofs.clear()


def test_review_endpoint_rotation_budget_disabled_when_rate_limit_off(
    monkeypatch,
):
    # 复核 [11]：MEDIX_RATE_LIMIT=0（limit=0 关闭限流）时轮换预算不生效
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    old_limiter = api_server.diagnose_limiter
    monkeypatch.setattr(
        api_server, "diagnose_limiter", SlidingWindowLimiter(0, window=60)
    )
    api_server._known_token_proofs.clear()
    client = TestClient(
        api_server.app, base_url="http://localhost",
        client=("127.0.0.1", 53004),
    )
    try:
        codes = [
            client.get(
                "/api/diagnose/llm",
                headers={
                    "X-Medix-Token": TOKEN,
                    "X-Forwarded-For": f"198.51.100.{50 + index}",
                },
            ).status_code
            for index in range(15)
        ]
        assert 429 not in codes, codes
    finally:
        api_server.diagnose_limiter = old_limiter
        api_server._known_token_proofs.clear()


# ---------------------------------------------------------------- 复核 [13]
def test_review_family_adherence_insights_not_truncated(client_and_store):
    # 复核 [13]：家庭逐药依从性告警数量计入动态上限，不被截断
    client, store = client_and_store
    today = datetime.now().date()
    start = (today - timedelta(days=25)).isoformat()
    for profile in ("甲", "乙", "丙"):
        store.save_profile(profile, {"age": "50"})
        for index in range(9):
            store.add_medication(
                profile, f"药物{index}", "5mg", frequency="每日1次",
                started_at=start,
            )
    data = client.get(
        "/api/health/insights", params={"days": 30}
    ).json()
    adherence = [
        item for item in data["insights"] if item.get("key") == "adherence"
    ]
    assert len(adherence) == 27, len(adherence)
    profiles_seen = {item["title"].split("·")[0] for item in adherence}
    assert profiles_seen == {"甲", "乙", "丙"}, profiles_seen


# ---------------------------------------------------------------- 复核 [3][4][12]
def test_review_open_session_guard_before_refresh_options():
    # 复核 [3][4]：fetchProfiles 后先校验序号再产生 UI/存储副作用，
    # 刷新后按原始档案名重新解析
    source = _app_js()
    open_func = _func_slice(source, "async function openSession(")
    fetch_at = open_func.index("await fetchProfiles();")
    refresh_at = open_func.index("refreshProfileOptions(")
    assert fetch_at < refresh_at
    between = open_func[fetch_at:refresh_at]
    assert "seq !== openSessionSeq" in between
    assert "const rawSessionProfile = String(data.profile || '');" in open_func
    assert "resolveProfileAliasName(rawSessionProfile)" in open_func
    assert "profileCacheRefreshed = true;" in open_func


def test_review_preserve_draft_profile_mixed_sentinel_guard():
    # 复核 [12]：已删除哨兵例外仅限同一已删档案旧名，混合哨兵仍硬拦截
    source = _app_js()
    func = _func_slice(source, "function preserveDraftProfile(")
    assert "const originalProfile = resolveProfileAliasName(profile);" in func
    assert "existingOwner === originalProfile" in func
