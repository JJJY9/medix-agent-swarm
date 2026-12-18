# -*- coding: utf-8 -*-
"""第一百九十六轮审查修复的回归测试。"""
import copy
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
TOKEN = "r196-secret-token-0123456789"


def _matches(text, context=None):
    return detect_red_flags(
        patient_complaint_text(text), context or {}
    ).get("matches") or []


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
    store = SessionStore(str(tmp_path / "round196.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "我一边吃饭一边走路，突然一边腿发软",
        "一边吃饭，突然一边手发麻",
        "一边走路一边看手机，突然一边手没力气",
    ],
)
def test_round196_stroke_sudden_after_yibian_conjunction(text):
    # 第196轮 [1]：连词「一边…」后出现突发新起句时不能按连词跳过
    assert "单侧肢体无力" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "一边吃饭，一边腿发软",
        "一边吃饭一边腿发软",
        "一边看视频一边手发麻",
    ],
)
def test_round196_stroke_plain_yibian_conjunction_still_skipped(text):
    assert "单侧肢体无力" not in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，有明显加重",
        "无发热、胸痛，至今未缓解",
        "无发热、胸痛，有加重",
        "无发热、胸痛，现在未缓解",
        "无发热、胸痛，已有明显加重",
    ],
)
def test_round196_enum_course_continuation_without_pain_noun(text):
    # 第196轮 [2]：省略「疼痛」谓语的病程续句同样撤销枚举否定
    assert "胸痛" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，无明显加重",
        "无发热、胸痛，有明显咳嗽",
    ],
)
def test_round196_enum_course_continuation_negatives(text):
    assert _matches(text) == [], (text, _matches(text))


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "问一下胸痛现在是什么情况需要就医吗",
        "问一下胸痛不知道什么情况需要就医吗",
        "问一下胸痛不知道怎么回事需要就医吗",
        "问一下胸痛怎么样需要就医吗",
    ],
)
def test_round196_urgent_help_patient_state_frames_kept(text):
    # 第196轮 [3]：患者自述当下状态/不确定的求助不是科普框架
    assert patient_complaint_text(text) != "", text
    assert "胸痛" in _matches(text), (text, _matches(text))


def test_round196_urgent_help_definition_frames_still_dropped():
    assert patient_complaint_text("问一下咯血什么情况需要就诊") == ""
    assert patient_complaint_text("科普一下胸痛什么情况需要就医") == ""


# ---------------------------------------------------------------- [4]
def test_round196_own_backup_restore_edit_reimport_allergy(tmp_path):
    # 第196轮 [4]：从本机备份恢复（换新本地 id）后再编辑重导本机备份，
    # 按本地 id 归一化后认领存活行，不再补插旧副本
    st = _store(tmp_path, "r196_4a")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        b0 = st.export_data()
        st.delete_allergy(1)
        assert st.import_data(copy.deepcopy(b0))["allergies"] == 1
        rows = st._conn.execute("SELECT id FROM allergies").fetchall()
        new_id = int(rows[0]["id"])
        assert new_id != 1
        b1 = st.export_data()
        st._now = lambda: "2026-01-02T08:00:00"
        st.update_allergy(
            new_id, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert st.import_data(copy.deepcopy(b1))["allergies"] == 0
        # 旧备份重导仍保持幂等
        assert st.import_data(copy.deepcopy(b0))["allergies"] == 0
        rows = st._conn.execute(
            "SELECT id, profile, substance FROM allergies"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["substance"]) for r in rows
        ] == [(new_id, "C", "花生酱")]
    finally:
        st.close()


def test_round196_own_backup_restore_edit_reimport_metric_symptom(tmp_path):
    st = _store(tmp_path, "r196_4b")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.add_metric(
            "A", "temperature", 36.5,
            measured_at="2026-01-01T08:00", note="n1",
        )
        mb0 = st.export_data()
        row = st._conn.execute("SELECT id FROM health_metrics").fetchone()
        st.delete_metric(int(row["id"]))
        assert st.import_data(copy.deepcopy(mb0))["metrics"] == 1
        row = st._conn.execute("SELECT id FROM health_metrics").fetchone()
        mid = int(row["id"])
        mb1 = st.export_data()
        st._now = lambda: "2026-01-02T08:00:00"
        st.update_metric(mid, profile="C", value1=37.2)
        assert st.import_data(copy.deepcopy(mb1))["metrics"] == 0
        rows = st._conn.execute(
            "SELECT id, profile, value1 FROM health_metrics"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["value1"]) for r in rows
        ] == [(mid, "C", 37.2)]

        st._now = lambda: "2026-01-01T08:00:00"
        st.add_symptom("A", "咳嗽", 1, recorded_at="2026-01-02")
        sb0 = st.export_data()
        row = st._conn.execute("SELECT id FROM symptoms").fetchone()
        st.delete_symptom(int(row["id"]))
        assert st.import_data(copy.deepcopy(sb0))["symptoms"] == 1
        row = st._conn.execute("SELECT id FROM symptoms").fetchone()
        sid = int(row["id"])
        sb1 = st.export_data()
        st._now = lambda: "2026-01-02T08:00:00"
        st.update_symptom(
            sid, profile="C", symptom="咳嗽加重", severity=2,
            recorded_at="2026-01-02",
        )
        assert st.import_data(copy.deepcopy(sb1))["symptoms"] == 0
        rows = st._conn.execute(
            "SELECT id, profile, symptom FROM symptoms"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["symptom"]) for r in rows
        ] == [(sid, "C", "咳嗽加重")]
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def test_round196_recent_risk_answers_covers_parse_variants(tmp_path):
    # 第196轮 [5]：recent_risk_answers 预过滤覆盖「高风险/综合风险：高」
    # 等 parse_risk_level 支持的写法
    st = _store(tmp_path, "r196_5")
    try:
        st._now = lambda: "2026-01-10T08:00:00"
        st.save_exchange(
            "s1", "头晕怎么办", "目前属于高风险，建议立即就医。",
            profile="妈妈",
        )
        answers = st.recent_risk_answers(since_day="2026-01-01")
        assert any(
            "高风险" in str(a.get("content") or "") for a in answers
        ), answers
        latest = api_server._latest_parseable_risk(
            answers, "2026-01-01", "2026-01-31"
        )
        assert latest["妈妈"]["risk"] == "high"

        st._now = lambda: "2026-01-10T09:00:00"
        st.save_exchange(
            "s2", "头晕怎么办", "综合风险：高，建议尽快就诊。",
            profile="爸爸",
        )
        answers = st.recent_risk_answers(since_day="2026-01-01")
        latest = api_server._latest_parseable_risk(
            answers, "2026-01-01", "2026-01-31"
        )
        assert latest["爸爸"]["risk"] == "high"
        assert latest["妈妈"]["risk"] == "high"
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续两天腹泻",
        "无发热、胸痛，持续剧烈咳嗽",
        "无发热、胸痛，反复三天低烧",
        "无发热、胸痛，持续两天头晕",
        "无发热、胸痛，持续咳痰",
    ],
)
def test_round196_enum_negation_new_symptom_not_same_phrase(text):
    # 第196轮 [6]：时长/前导词后紧跟新症状属于下一分句，不能反转胸痛
    assert "胸痛" not in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续疼痛两小时",
        "无发热、胸痛，剧烈疼痛",
        "无发热、胸痛，持续两天了",
        "无发热、胸痛，持续两天未缓解",
        "无发热、胸痛，持续出冷汗",
        "无发热、胸痛，持续剧痛",
        "无发热、胸痛，持续不缓解",
        "无发热、胸痛，一直很厉害",
    ],
)
def test_round196_enum_negation_same_phrase_still_positive(text):
    assert "胸痛" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "右侧身体发麻",
        "左侧身体无力",
        "左侧身体没力气",
        "一侧身体发麻",
        "右半边身体发麻",
    ],
)
def test_round196_stroke_lateral_body_variants(text):
    assert "单侧肢体无力" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "I never take warfarin, on an empty stomach I feel nauseous, "
        "can I take ibuprofen?",
        "I never take warfarin, without food I get dizzy, "
        "can I take ibuprofen?",
        "I never take warfarin 5 mg, without food I get dizzy, "
        "can I take ibuprofen?",
    ],
)
def test_round196_en_never_habit_cross_clause_not_presumed(text):
    # 第196轮 [8]：条件短语后另起独立分句不是服药条件
    assert _alerts(text) == [], text


def test_round196_en_never_habit_triage_cross_clause():
    text = (
        "I never take warfarin, on an empty stomach I feel nauseous，"
        "今天头撞到门框"
    )
    assert _matches(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "I never take warfarin without food, can I take ibuprofen?",
        "I never take warfarin on an empty stomach, can I take ibuprofen?",
        "I never take warfarin unless I eat first, can I take ibuprofen?",
        "I never take warfarin, unless I have eaten, can I take ibuprofen?",
        "I never take warfarin 5mg on an empty stomach, "
        "can I take ibuprofen?",
        "I never take warfarin 5 mg, without food, can I take ibuprofen?",
    ],
)
def test_round196_en_never_habit_true_condition_still_alerts(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [9]
def test_round196_multi_source_merge_reimport_both_sources(tmp_path):
    # 第196轮 [9]：合并 B、A 两份备份认领同一行后编辑，重导 A 或 B
    # 都按行级来源认领，不再补插旧副本
    src_a = _store(tmp_path, "r196_9a")
    src_b = _store(tmp_path, "r196_9b")
    tgt = _store(tmp_path, "r196_9t")
    try:
        for src in (src_a, src_b):
            src._now = lambda: "2026-01-01T08:00:00"
            src.add_allergy(
                "A", "花生", reaction="肿胀", severity="severe",
                noted_at="2026-01-02",
            )
        pay_a = src_a.export_data()
        pay_b = src_b.export_data()
        tgt._now = lambda: "2026-01-03T08:00:00"
        assert tgt.import_data(copy.deepcopy(pay_b))["allergies"] == 1
        assert tgt.import_data(copy.deepcopy(pay_a))["allergies"] == 0
        tgt._now = lambda: "2026-01-04T08:00:00"
        tgt.update_allergy(
            1, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert tgt.import_data(copy.deepcopy(pay_a))["allergies"] == 0
        assert tgt.import_data(copy.deepcopy(pay_b))["allergies"] == 0
        rows = tgt._conn.execute(
            "SELECT id, profile, substance FROM allergies ORDER BY id"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["substance"]) for r in rows
        ] == [(1, "C", "花生酱")]
    finally:
        src_a.close()
        src_b.close()
        tgt.close()


# ---------------------------------------------------------------- [10]
def _csv_reminder_row(appt_id):
    return {
        "id": 1, "title": "复诊：高血压", "due_at": "2026-06-19",
        "session_id": "", "profile": "妈妈", "note": "复诊 2026-06-20",
        "advance_days": 0, "repeat_days": 0, "repeat_until": "",
        "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
        "appointment_id": appt_id, "done": 0,
    }


def test_round196_renamed_appointment_reminder_tombstone_applies(tmp_path):
    # 第196轮 [10]：预约改名 + 仅提醒 CSV 导入时旧自动提醒仍受墓碑拦截
    st = _store(tmp_path, "r196_10a")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压（调整）",
            scheduled_at="2026-06-20T09:00",
        )
        aid = int(appt["id"])
        st.set_app_state(f"reminder_deleted_{aid}", "2026-06-02T08:00:00")
        st.set_app_state(
            f"reminder_deleted_plan_{aid}", "2026-06-20"
        )
        result = st.import_data({"reminders": [_csv_reminder_row(aid)]})
        assert result["reminders"] == 0, result
        assert st.list_reminders(False) == []
    finally:
        st.close()


def test_round196_renamed_cancelled_appointment_old_csv_not_revived(tmp_path):
    st = _store(tmp_path, "r196_10b")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压（调整）",
            scheduled_at="2026-06-20T09:00",
        )
        aid = int(appt["id"])
        st.update_appointment_partial(aid, status="cancelled")
        result = st.import_data({"reminders": [_csv_reminder_row(aid)]})
        assert result["reminders"] == 0, result
        assert st.list_reminders(False) == []
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_round196_schedule_followup_reuses_note_edited_auto_reminder(
    tmp_path,
):
    # 第196轮 [11]：备注被改写的自动复诊提醒即使预约另有手工待办也复用
    st = _store(tmp_path, "r196_11")
    try:
        today = datetime.now().date()
        d = str(today + timedelta(days=30))
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "60"})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=f"{d}T09:00"
        )
        aid = int(appt["id"])
        rem = st.add_reminder(
            "就诊：复诊：高血压",
            str(today + timedelta(days=29)),
            note=f"{d} 09:00",
            profile="妈妈",
            appointment_id=aid,
        )
        rid = int(rem["id"])
        st.update_reminder(rid, note="手机提醒")
        st.add_reminder(
            "带医保卡", str(today + timedelta(days=28)),
            note="手动", profile="妈妈", appointment_id=aid,
        )
        visit = st.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=16)),
            diagnosis="高血压", next_followup_date=d,
        )
        out = api_server._schedule_followup_sync(st, visit["id"])
        assert out["appointment_created"] is False
        assert out["reminder_created"] is False, out
        assert int(out["reminder"]["id"]) == rid
        pend = [
            r for r in st.list_reminders(False, "妈妈")
            if int(r.get("appointment_id") or 0)
            == int(out["appointment"]["id"])
        ]
        assert len(pend) == 2, pend
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "header_for",
    [
        pytest.param(
            lambda i: f"2001:db8:{i + 1}::1, 127.0.0.1", id="rotate64"
        ),
        pytest.param(
            lambda i: "2001:db8:1::1, 127.0.0.1", id="fixed64"
        ),
        pytest.param(
            lambda i: "unknown, 127.0.0.1", id="declared_unresolved"
        ),
    ],
)
def test_round196_gate_unprovable_counts_ipv6_global_budget(
    monkeypatch, tmp_path, header_for
):
    # 第196轮 [12]、复核 [4][5]：spoof-src 单源封顶用尽后仍累计 IPv6
    # 全局失败预算（含固定伪造地址与解析失败的声明头），预算用尽即
    # 前置 429 停止令牌比较
    monkeypatch.setenv("MEDIX_ACCESS_TOKEN", TOKEN)
    monkeypatch.delenv("MEDIX_TRUSTED_PROXY_ADDRS", raising=False)
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-forwarded-for")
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
        SlidingWindowLimiter(15, window=300),
    )
    # 第197轮 [6]：不可证明来源的单源贡献上限（默认 ceil(15/5)→10 次）
    # 改按可证明的代理对端计；本用例只验证全局预算记账与比较前置拦截，
    # 这里把单源额度放大到与全局阈值相同以隔离该维度
    source_budget = SlidingWindowLimiter(15, window=300)
    monkeypatch.setattr(
        api_server, "_ipv6_source_budget_limiter",
        lambda *args, **kwargs: source_budget,
    )
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)
    api_server._known_token_proofs.clear()
    calls = {"n": 0}
    real_authorized = api_server.is_authorized

    def spy(request):
        calls["n"] += 1
        return real_authorized(request)

    monkeypatch.setattr(api_server, "is_authorized", spy)
    store = _store(tmp_path, "r196_12")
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
                    "X-Forwarded-For": header_for(i),
                },
            ).status_code
            for i in range(25)
        ]
    finally:
        api_server._known_token_proofs.clear()
        client.close()
        store.close()
    assert all(code in (401, 429) for code in codes), codes
    # 全局预算 15 次用尽后不再执行令牌比较（旧实现会 25 次全比较）
    assert calls["n"] <= 16, calls


# ---------------------------------------------------------------- [13][17]
def test_round196_between_sessions_risk_prefers_explicit_tag(tmp_path):
    # 第196轮 [13][17]：旧会话按消息日期补入时间线/月历时，风险答复
    # 与 list_sessions_for_timeline 同口径优先显式「风险等级」
    st = _store(tmp_path, "r196_13")
    try:
        st._now = lambda: "2025-11-08T08:00:00"
        st.save_exchange(
            "old13", "第一天", "请多喝水注意休息。", profile="妈妈"
        )
        st._now = lambda: "2026-01-06T08:00:00"
        st.save_exchange(
            "old13", "复诊", "综合风险等级：高危，请立即就医。",
            profile="妈妈",
        )
        st._now = lambda: "2026-01-08T08:00:00"
        st.save_exchange(
            "old13", "追问", "如出现胸痛、呼吸困难请紧急就医。",
            profile="妈妈",
        )
        items = st.sessions_with_messages_between(
            "2026-01-01", "2026-01-12", profile="妈妈"
        )
        risk_text = str(items[0].get("risk_text") or "")
        assert api_server.parse_risk_level(risk_text) == "high", risk_text

        st._now = lambda: "2025-11-08T08:00:00"
        st.save_exchange(
            "old17", "第一天", "请多喝水注意休息。", profile="爸爸"
        )
        st._now = lambda: "2026-01-06T08:00:00"
        st.save_exchange(
            "old17", "复诊", "综合风险等级：低危，建议居家观察。",
            profile="爸爸",
        )
        st._now = lambda: "2026-01-08T08:00:00"
        st.save_exchange(
            "old17", "追问", "若胸痛加重可能属于高危，请立即就医。",
            profile="爸爸",
        )
        items = st.sessions_with_messages_between(
            "2026-01-01", "2026-01-12", profile="爸爸"
        )
        risk_text = str(items[0].get("risk_text") or "")
        assert api_server.parse_risk_level(risk_text) == "low", risk_text
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_round196_dossier_old_session_continued_uses_window_date(
    client_and_store,
):
    # 第196轮 [14]：续聊旧会话在档案「近 N 天会诊」中按窗口内活动日期
    # 与窗口内风险答复展示，不输出旧创建日期和窗口外旧高危
    client, store = client_and_store
    today = datetime.now().date()
    d40 = str(today - timedelta(days=40))
    d0 = today.isoformat()
    store.save_profile("妈妈", {})
    store._conn.execute(
        "INSERT INTO sessions(id, title, created_at, updated_at,"
        " favorite, archived, tags, profile)"
        " VALUES (?, ?, ?, ?, 0, 0, '[]', ?)",
        ("old14", "头晕", d40 + "T08:00:00", d40 + "T08:00:00", "妈妈"),
    )
    store._conn.executemany(
        "INSERT INTO messages(session_id, role, content, metadata,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("old14", "user", "头晕", "{}", d40 + "T08:00:00"),
            ("old14", "assistant", "风险等级：高危", "{}", d40 + "T08:05:00"),
        ],
    )
    store._conn.commit()
    store._now = lambda: d0 + "T09:00:00"
    store.save_exchange(
        "old14", "今天还是头晕", "多喝水，注意休息。", profile="妈妈"
    )
    store._conn.execute(
        "UPDATE sessions SET updated_at = ? WHERE id = ?",
        (d0 + "T09:00:00", "old14"),
    )
    store._conn.commit()
    response = client.get(
        "/api/health/dossier.md", params={"profile": "妈妈", "days": 7}
    )
    assert response.status_code == 200, response.text
    text = response.text
    idx = text.find("## 近 7 天会诊")
    assert idx >= 0, text
    section = text[idx:idx + 200]
    assert d0 in section, section
    assert d40 not in section, section
    assert "（高危）" not in section, section


# ---------------------------------------------------------------- [15]
def test_round196_web_hidden_overflow_not_silently_deleted():
    source = _app_js()
    assert "let draftOverflowHidden = 0;" in source
    start = source.index("function loadDraft() {")
    end = source.index("/* ---------- 语音输入", start)
    load = source[start:end]
    assert "draftOverflowHidden = overflow.text.length;" in load
    assert "字草稿尾部超出单次上限未显示" in load
    assert "if (draftOverflowHidden) return false;" in source
    save_start = source.index("function saveDraft() {")
    save = source[save_start:save_start + 6000]
    assert (
        "if (draftOverflowOwnedBySession(ownerSnapshot)) {\n"
        "          if (draftOverflowHidden) {\n"
    ) in save
    assert (
        "          } else {\n"
        "            safeSessionRemove(DRAFT_OVERFLOW_KEY);\n"
        "          }\n"
        "        }"
    ) in save


# ---------------------------------------------------------------- [16]
def test_round196_web_set_active_profile_adds_missing_option():
    source = _app_js()
    start = source.index("function setActiveProfile(name) {")
    block = source[start:start + 1200]
    assert "missingProfileOption" in block
    assert "option.value === activeProfileName" in block
    assert block.index(
        "els.profileSelect.appendChild(missingProfileOption)"
    ) < block.index("els.profileSelect.value = activeProfileName")


# ---------------------------------------------------------------- [19]
def test_round196_web_start_new_session_void_marks_failed():
    source = _app_js()
    start = source.index("async function startNewSession() {")
    end = source.index("/* ---------- 历史会诊 ----------", start)
    body = source[start:end]
    marker = "if (seq !== openSessionSeq || busy) {"
    assert marker in body
    seg = body[body.index(marker):body.index(marker) + 220]
    assert "createFailed = true;" in seg
    assert "return false;" in seg


# ------------------------------------------------- 复核轮 [1][2][6][7]
def test_round196_review_en_never_habit_subordinate_clause():
    # 第196轮复核 [1]：because/but 引导的分句不是独立主句，仍是服药条件
    for text in (
        "I never take warfarin on an empty stomach because I get dizzy, "
        "can I take ibuprofen?",
        "I never take warfarin on an empty stomach, but I take it with "
        "food, can I take ibuprofen?",
    ):
        assert "华法林与非甾体抗炎药" in _alerts(text), text
    triage_text = (
        "I never take warfarin on an empty stomach because I get dizzy，"
        "今天头撞到门框"
    )
    assert "抗凝治疗期间头部外伤" in _matches(triage_text)


@pytest.mark.parametrize(
    "text",
    [
        "warfarin stopped two days ago, can I take ibuprofen?",
        "I used to take warfarin, stopped two days ago, "
        "can I take ibuprofen?",
        "warfarin was stopped two days ago, can I take ibuprofen?",
        "I used to take warfarin, stopped ten days ago, "
        "can I take ibuprofen?",
        "I used to take warfarin, stopped it two days ago, "
        "can I take ibuprofen?",
    ],
)
def test_round196_review_recent_stop_number_words(text):
    # 第196轮复核 [2]：拼写数词是时长起点，不是 stopped 的宾语
    assert "华法林与非甾体抗炎药" in _alerts(text), text


@pytest.mark.parametrize(
    "text",
    [
        "一边等检查结果一边腿发软",
        "一边看化验结果一边手发麻",
        "一边听现在的工作汇报一边腿发软",
    ],
)
def test_round196_review_stroke_conjunction_noun_result_not_new_event(text):
    # 第196轮复核 [6]：检查结果/现在的工作不是新起句，仍是连词句式
    assert "单侧肢体无力" not in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "一边吃饭，然后一边手发麻",
        "一边吃饭，接着一边手发麻",
        "一边吃饭，之后一边手发麻",
        "一边吃饭，过了一会一边手发麻",
    ],
)
def test_round196_review_stroke_conjunction_sequential_words(text):
    # 第196轮复核 [6]：然后/接着/之后等顺承词是新起句
    assert "单侧肢体无力" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "科普一下胸痛现在是什么情况需要就医吗",
        "科普一下胸痛现在是什么情况怎么办",
        "科普一下胸痛怎么样需要就医吗",
    ],
)
def test_round196_review_popular_science_patient_state_dropped(text):
    # 第196轮复核 [7]：科普前缀下患者状态短语不推翻科普框架
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


# ------------------------------------------------- 复核轮 [3][8][9][10]
def _save_answer(store, sid, answer, profile, when):
    store._now = lambda: when
    store.save_exchange(sid, "问题", answer, profile=profile)


def test_round196_review_between_risk_ignores_unparseable_mention(tmp_path):
    # 第196轮复核 [3]：仅提及「风险等级」但无等级词的旧答复不能盖掉
    # 更新的可解析高风险答复
    st = _store(tmp_path, "r196_r3")
    try:
        _save_answer(st, "s3", "初始答复", "妈妈", "2025-11-08T08:00:00")
        _save_answer(
            st, "s3", "风险等级需要结合后续检查判断，建议观察。",
            "妈妈", "2026-01-06T08:00:00",
        )
        _save_answer(
            st, "s3", "目前属于高风险，建议立即就医。",
            "妈妈", "2026-01-08T08:00:00",
        )
        items = st.sessions_with_messages_between(
            "2026-01-01", "2026-01-12", profile="妈妈"
        )
        risk_text = str(items[0].get("risk_text") or "")
        assert api_server.parse_risk_level(risk_text) == "high", risk_text
    finally:
        st.close()


def test_round196_review_between_risk_high_followed_by_plain(tmp_path):
    # 第196轮复核 [8]：高风险答复之后接普通答复仍保留高风险
    st = _store(tmp_path, "r196_r8")
    try:
        _save_answer(st, "s8", "初始", "爷爷", "2025-12-01T08:00:00")
        _save_answer(
            st, "s8", "目前属于高风险，建议立即就医。",
            "爷爷", "2026-01-06T08:00:00",
        )
        _save_answer(
            st, "s8", "建议多喝水注意休息。", "爷爷", "2026-01-08T08:00:00"
        )
        items = st.sessions_with_messages_between(
            "2026-01-01", "2026-01-12", profile="爷爷"
        )
        risk_text = str(items[0].get("risk_text") or "")
        assert api_server.parse_risk_level(risk_text) == "high", risk_text
        timeline = st.list_sessions_for_timeline(
            profile="爷爷", start="2025-11-01", end="2026-01-12",
            include_answer=True,
        )
        assert [
            api_server.parse_risk_level(str(x.get("risk_text") or ""))
            for x in timeline
        ] == ["high"]
    finally:
        st.close()


def test_round196_review_noise_answers_do_not_mask_risk(tmp_path):
    # 第196轮复核 [9]：普通「风险/危险」措辞答复不会挤占候选窗口掩盖
    # 更早的高风险分级
    st = _store(tmp_path, "r196_r9")
    try:
        _save_answer(
            st, "n0", "目前属于高风险，建议立即就医。",
            "妈妈", "2026-01-01T08:00:00",
        )
        for i in range(200):
            _save_answer(
                st, f"n{i + 1}",
                "低盐饮食可降低复发风险，如出现危险症状请及时联系医生。",
                "妈妈", f"2026-01-02T08:{i % 60:02d}:{i % 60:02d}",
            )
        answers = st.recent_risk_answers(
            since_day="2026-01-01", per_profile=200
        )
        assert any(
            "高风险" in str(a.get("content") or "") for a in answers
        ), len(answers)
        latest = api_server._latest_parseable_risk(
            answers, "2026-01-01", "2026-01-31"
        )
        assert latest["妈妈"]["risk"] == "high"
    finally:
        st.close()


def test_round196_review_manual_lookalike_substring_not_swallowed(tmp_path):
    # 第196轮复核 [10]：手工「复诊：血压」不是「复诊：高血压」的改名
    # 自动提醒，不能被墓碑吞掉；改名后的真自动提醒仍被拦截
    st = _store(tmp_path, "r196_r10")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00"
        )
        aid = int(appt["id"])
        st.set_app_state(f"reminder_deleted_{aid}", "2026-06-02T08:00:00")
        manual = {
            "id": 1, "title": "复诊：血压", "due_at": "2026-06-19",
            "session_id": "", "profile": "妈妈", "note": "复诊 2026-06-20",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid, "done": 0,
        }
        result = st.import_data({"reminders": [manual]})
        assert result["reminders"] == 1, result
        assert [r["title"] for r in st.list_reminders(False)] == [
            "复诊：血压"
        ]
        renamed_auto = dict(manual, id=2, title="复诊：高血压")
        result = st.import_data({"reminders": [renamed_auto]})
        assert result["reminders"] == 0, result
    finally:
        st.close()


# ------------------------------------------------- 复核轮 [11][12]
def test_round196_review_dossier_no_stale_risk_without_reply(
    client_and_store,
):
    # 第196轮复核 [11]：窗口内只有用户提问（无助手答复）时不能回退到
    # 全历史旧答复显示窗口外旧高危
    client, store = client_and_store
    today = datetime.now().date()
    d40 = str(today - timedelta(days=40))
    d0 = today.isoformat()
    store.save_profile("妈妈", {})
    store._conn.execute(
        "INSERT INTO sessions(id, title, created_at, updated_at,"
        " favorite, archived, tags, profile)"
        " VALUES (?, ?, ?, ?, 0, 0, '[]', ?)",
        ("oldX", "头晕", d40 + "T08:00:00", d40 + "T08:00:00", "妈妈"),
    )
    store._conn.executemany(
        "INSERT INTO messages(session_id, role, content, metadata,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("oldX", "user", "头晕", "{}", d40 + "T08:00:00"),
            (
                "oldX", "assistant", "风险等级：高危，请立即就医。",
                "{}", d40 + "T08:05:00",
            ),
        ],
    )
    store._conn.commit()
    store._now = lambda: d0 + "T09:00:00"
    store.save_exchange("oldX", "今天还是头晕", "", profile="妈妈")
    store._conn.execute(
        "UPDATE sessions SET updated_at = ? WHERE id = ?",
        (d0 + "T09:00:00", "oldX"),
    )
    store._conn.commit()
    response = client.get(
        "/api/health/dossier.md", params={"profile": "妈妈", "days": 7}
    )
    assert response.status_code == 200, response.text
    text = response.text
    idx = text.find("## 近 7 天会诊")
    assert idx >= 0, text
    section = text[idx:idx + 200]
    assert d0 in section, section
    assert "（高危）" not in section, section


def test_round196_review_web_overflow_only_rest_marks_hidden():
    # 第196轮复核 [12]：overflow-only 分段注入回写的剩余尾部同样登记
    # 为隐藏尾部
    source = _app_js()
    start = source.index("function loadDraft() {")
    end = source.index("/* ---------- 语音输入", start)
    load = source[start:end]
    assert "draftOverflowHidden = overflowRest.length;" in load
    assert "字尾部保存在本地" in load
