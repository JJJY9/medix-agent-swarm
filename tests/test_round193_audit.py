# -*- coding: utf-8 -*-
"""第一百九十三轮审查修复的回归测试。"""
import asyncio
import copy
import os
import json
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.long_term import LongTermMemory, _memory_timestamp_before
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
    store = SessionStore(str(tmp_path / "round193.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("问一下咯血需要去医院吗", "咯血"),
        ("请问咯血需要去医院吗", "咯血"),
        ("问一下抽搐要不要去急诊", "抽搐"),
        ("问一下吐血要不要叫救护车", "呕血"),
        ("什么是咯血需要去医院吗", "咯血"),
        ("解释一下咯血需要去医院吗", "咯血"),
        # 第193轮复核 [R2]：「分别/特别」尾字不能当否定
        ("问一下咯血和胸痛分别怎么办", "胸痛"),
        ("问一下咯血和胸痛分别要不要紧", "咯血"),
        ("问一下咯血特别需要去医院吗", "咯血"),
    ],
)
def test_educational_prefix_keeps_urgent_help(text, label):
    # 第193轮 [1]：科普/定义前缀后的求助语按 _URGENT_HELP_RE 同口径保留
    assert label in _matches(text), (text, patient_complaint_text(text))


def test_educational_prefix_negated_help_still_dropped():
    # 否定求助语不算求助；纯科普仍丢弃
    assert patient_complaint_text("科普一下咯血不需要去医院吗") == ""
    assert _matches("科普一下咯血不需要去医院吗") == []
    assert patient_complaint_text("问一下胸痛") == ""


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我去年吃过华法林，现在还在服药，能吃布洛芬吗？",
        "上个月吃了华法林，目前还在服药，可以吃布洛芬吗",
        "我去年吃过华法林，现在正在服药，能吃布洛芬吗？",
        "我去年吃过华法林，现在在服药，能吃布洛芬吗？",
        "我去年吃过华法林，现在继续服药，能吃布洛芬吗？",
    ],
)
def test_past_use_with_current_fuyao_still_warns(text):
    # 第193轮 [2]：续用词表补「服药」，既往吃过+现在还在服药仍是当前用药
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_past_use_fuyao_aspirin_still_warns():
    alerts = _alerts("我上个月吃过阿司匹林，现在还在服药，能吃布洛芬吗？")
    assert alerts, alerts
    # 真正的既往用药仍不报警
    assert "华法林与非甾体抗炎药" not in _alerts(
        "我去年吃过华法林，现在能吃布洛芬吗？"
    )


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "产后两腿之间出血",
        "剖宫产术后两腿之间流血",
        "产后腿间出血",
        "产后腿中间流血",
        "产后腿根部出血",
        "孕38周两腿之间出血",
        "剖宫产术后腿间出血",
        # 第193轮复核 [R1]：大腿根部/大腿之间同属会阴委婉描述
        "产后大腿根部出血",
        "剖宫产术后大腿之间流血",
    ],
)
def test_obstetric_intercrural_bleeding_not_limb_injury(text):
    # 第193轮 [3]：两腿之间/腿间/腿中间是会阴委婉描述，不能按肢体伤情排除
    assert "孕产期出血" in _matches(text), (text, _matches(text))


def test_obstetric_limb_injury_still_excluded():
    assert "孕产期出血" not in _matches("切菜切到手出血")
    assert "孕产期出血" not in _matches("产后腿磕破流血")


# ---------------------------------------------------------------- [4]
def test_failure_retry_rejects_profile_mismatch():
    # 第193轮 [4]：无会话失败卡切换档案后点重试必须按档案已切换拒绝
    source = _app_js()
    start = source.index("function makeFailureRetry(")
    end = source.index("function renderError", start)
    func = source[start:end]
    assert "retryProfileName !== currentRetryProfile" in func
    assert "resolveProfileAliasName(" in func
    assert "activeProfileName || readStoredProfile()" in func
    assert func.count("restoreComposer(retry.question);") == 1
    assert "档案已切换，请确认后再提交" in func


# ---------------------------------------------------------------- [5]/[7]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，疼了三天",
        "无发热、胸痛，疼得直冒汗",
        "无发热、胸痛，一直疼",
        "无发热、胸痛，持续疼",
        "无发热、咳嗽、胸痛，一直疼",
        "无发热、胸痛，痛得厉害",
        "无发热、胸痛，大汗淋漓",
        # 第193轮复核 [R1]：名词「疼痛」续句（持续/剧烈+疼痛）仍是阳性
        "无发热、胸痛，持续疼痛两小时",
        "无发热、胸痛，剧烈疼痛",
        "无发热、胸痛，明显疼痛",
        "无发热、胸痛，一直疼痛两小时",
    ],
)
def test_enum_negation_pain_continuation_is_positive(text):
    # 第193轮 [5]：疼痛谓语+时长/程度/持续修饰是阳性病程
    assert "胸痛" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，反复咳嗽三天",
        "否认发热、胸痛，反复咳嗽三天",
        "无发热、胸痛，阵发性咳嗽",
        "无发热、胸痛，明显咳嗽",
        "无发热、咳嗽、胸痛，反复咳嗽三天",
        "无发热、胸痛，持续咳嗽三天",
        "无发热、胸痛，腹泻两天",
        # 第193轮复核 [R5]：「和腹痛/头痛/牙痛」的构词尾字不是阳性疼痛谓语
        "无发热、胸痛和腹痛",
        "否认发热、胸痛和头痛",
        "无发热、胸痛和牙痛",
        "无发热、胸痛、腹痛",
    ],
)
def test_enum_negation_new_symptom_clause_not_positive(text):
    # 第193轮 [7]：下一分句新症状不能被当成前一被否定症状的阳性修饰
    assert "胸痛" not in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [6][11]
def test_explicit_empty_profile_search_excludes_deleted_history(tmp_path):
    # 第193轮 [6][11]：未指定档案搜索与 match_snippet 不能命中/回显删档前消息
    st = _store(tmp_path, "r6")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.save_exchange(
            "s1", "妈妈私密胸痛", "风险等级：高危。建议立即就医。",
            profile="妈妈",
        )
        assert st.delete_profile("妈妈") is True
        st._now = lambda: "2026-06-02T08:00:00"
        st.save_exchange("s1", "今天还有点不舒服", "多休息。", profile="")
        assert st.list_sessions(50, "妈妈私密胸痛", 0, False, 0, None, None, "") == []
        assert st.list_sessions(50, "高危", 0, False, 0, None, None, "") == []
        assert st.count_sessions("妈妈私密胸痛", False, 0, None, None, "") == 0
        hits = st.list_sessions(50, "今天还有点不舒服", 0, False, 0, None, None, "")
        assert [h["id"] for h in hits] == ["s1"], hits
        assert hits[0]["match_snippet"] == "今天还有点不舒服"
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_same_second_twin_delete_edit_reimport_idempotent(tmp_path):
    # 第193轮 [8]：同秒孪生删一改一后连续重导不再补插被编辑行旧副本
    src = _store(tmp_path, "r8src")
    tgt = _store(tmp_path, "r8tgt")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_appointment(
            "A", "抽血", "内科", "张", "", "2026-06-09T11:00", "upcoming", "n1"
        )
        src.add_appointment(
            "A", "验尿", "内科", "张", "", "2026-06-10T11:00", "completed", "n2"
        )
        payload = src.export_data()
        tgt.add_appointment("Z", "占位", scheduled_at="2026-05-01T09:00")
        assert tgt.import_data(copy.deepcopy(payload))["appointments"] == 2
        assert tgt.delete_appointment(2) is True
        assert tgt.update_appointment_partial(
            3, title="抽血", status="upcoming", note="n1"
        ) is not None
        assert tgt.import_data(copy.deepcopy(payload))["appointments"] == 1
        assert tgt.import_data(copy.deepcopy(payload))["appointments"] in (0, None)
        assert tgt.import_data(copy.deepcopy(payload))["appointments"] in (0, None)
        rows = [
            (str(r["title"]), str(r["scheduled_at"])[:10], str(r["status"]))
            for r in tgt._conn.execute(
                "SELECT title, scheduled_at, status FROM appointments ORDER BY id"
            ).fetchall()
        ]
        # 被删的 raw1 已补回；被编辑的 raw2 存活行只保留一份，不再补插旧副本
        assert ("抽血", "2026-06-09", "upcoming") in rows, rows
        assert ("抽血", "2026-06-10", "upcoming") in rows, rows
        assert ("验尿", "2026-06-10", "completed") not in rows, rows
    finally:
        src.close()
        tgt.close()


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    ("title", "note"),
    [
        ("带医保卡", "自定义提醒"),
        ("带医保卡", "复诊时带医保卡"),
        # 第193轮复核 [R5]：裸日期开头备注/复诊标题前缀不算自动复诊文案
        ("带医保卡", "2026-12-20 带医保卡"),
        ("复诊：带医保卡", "2026-12-20 带医保卡"),
    ],
)
def test_deleting_manual_reminder_keeps_followup_tombstone_clean(
    tmp_path, title, note
):
    # 第193轮 [9]：删除预约上另建的手工提醒不写预约墓碑，取消→恢复后
    # 自动复诊提醒仍会重建；第193轮复核 [R9][R5]：复诊开头的手工备注、
    # 裸日期开头备注与手工标题都不能按自动复诊文案误判
    st = _store(tmp_path, "r9")
    try:
        st._now = lambda: "2026-12-01T08:00:00"
        st.save_profile("妈妈", {"age": "50"})
        d1 = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        d2 = (datetime.now() + timedelta(days=29)).strftime("%Y-%m-%d")
        vid = int(st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date=d1,
        )["id"])
        api_server._schedule_followup_sync(st, vid)
        visit = st.get_visit_record(vid)
        appt = int(visit["followup_appointment_id"])
        auto_rem = int(visit["followup_reminder_id"])
        assert auto_rem
        user_rem = int(st.add_reminder(
            title, d2, note=note, profile="妈妈",
            appointment_id=appt,
        )["id"])
        st._now = lambda: "2026-12-01T09:00:00"
        assert st.delete_reminder(user_rem) is True
        assert str(st.get_app_state(f"reminder_deleted_{appt}") or "") == ""
        assert str(st.get_app_state(f"reminder_deleted_plan_{appt}") or "") == ""
        st.update_appointment_partial(appt, status="cancelled")
        st.update_appointment_partial(appt, status="upcoming")
        visit2 = st.get_visit_record(vid)
        pending = [
            r for r in st.list_reminders(False, "妈妈")
            if int(r["appointment_id"] or 0) == appt
        ]
        assert len(pending) == 1 and pending[0]["title"].startswith("复诊："), pending
        assert int(visit2["followup_reminder_id"] or 0) == int(pending[0]["id"])
        # 对照：用户删除自动复诊提醒本身仍写墓碑
        assert st.delete_reminder(int(pending[0]["id"])) is True
        assert str(st.get_app_state(f"reminder_deleted_{appt}") or "")
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_shared_legacy_appointment_keeps_followup_reminder(tmp_path):
    # 第193轮 [10]：旧预约仍被其它就诊共享时不脱钩/迁走其提醒
    st = _store(tmp_path, "r10")
    try:
        st._now = lambda: "2026-12-01T08:00:00"
        st.save_profile("妈妈", {"age": "50"})
        d1 = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        d2 = (datetime.now() + timedelta(days=40)).strftime("%Y-%m-%d")
        v1 = int(st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date=d1,
        )["id"])
        v2 = int(st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date=d1,
        )["id"])
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=d1 + "T09:00",
            note=f"由就诊记录 #{v1} 自动创建", owner_visit_id=v1,
        )
        a_id = int(appt["id"])
        due = (datetime.now() + timedelta(days=29)).strftime("%Y-%m-%d")
        rem = st.add_reminder(
            "复诊：高血压", due, note="复诊 " + d1, profile="妈妈",
            appointment_id=a_id,
        )
        r_id = int(rem["id"])
        assert st.set_visit_followup_links(v1, a_id, r_id) is True
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE visit_records SET followup_appointment_id = ?"
                " WHERE id = ?",
                (a_id, v2),
            )
        extra = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=d2 + "T09:00",
            note=f"由就诊记录 #{v1} 自动创建", owner_visit_id=v1,
        )
        b_id = int(extra["id"])
        st.update_visit_record_partial(v1, next_followup_date=d2)
        visits = {x["id"]: x for x in st.list_visit_records("妈妈")}
        # V1 改期到新预约；V2 仍共享旧预约并保留提醒
        assert int(visits[v1]["followup_appointment_id"] or 0) == b_id
        assert int(visits[v2]["followup_appointment_id"] or 0) == a_id
        pending_a = [
            r for r in st.list_reminders(False, "妈妈")
            if int(r["appointment_id"] or 0) == a_id and not r.get("done")
        ]
        assert len(pending_a) == 1, pending_a
        assert int(pending_a[0]["id"]) == r_id
        assert str(pending_a[0]["note"]).startswith("复诊 " + d1)
        pending_b = [
            r for r in st.list_reminders(False, "妈妈")
            if int(r["appointment_id"] or 0) == b_id and not r.get("done")
        ]
        assert len(pending_b) == 1, pending_b
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
class _FakeMem0:
    def __init__(self, memories):
        self.memories = memories
        self.deleted = []
        self.delete_all_called = False

    def get_all(self, user_id=None, page=1, page_size=100):
        return {"results": list(self.memories)}

    def delete(self, memory_id):
        self.deleted.append(memory_id)
        self.memories = [m for m in self.memories if m["id"] != memory_id]

    def delete_all(self, user_id=None):
        self.delete_all_called = True
        count = len(self.memories)
        self.memories = []
        return {"deleted": count}


def _memory_with(fake):
    mem = object.__new__(LongTermMemory)
    mem.enabled = True
    mem.last_error = ""
    mem.mem0 = fake
    return mem


def test_memory_cutoff_compares_parsed_timestamps():
    # 第193轮 [12]：秒精度 cutoff 覆盖整秒，微秒时间戳按 datetime 比较
    assert _memory_timestamp_before(
        "2026-06-17T10:00:00.500000", "2026-06-17T10:00:00"
    ) is True
    assert _memory_timestamp_before(
        "2026-06-17T10:00:01.500000", "2026-06-17T10:00:00"
    ) is False
    assert _memory_timestamp_before(
        "2026-06-17T10:00:00.500000", "2026-06-17T10:00:00.700000"
    ) is True
    assert _memory_timestamp_before(
        "2026-06-17T10:00:00.800000", "2026-06-17T10:00:00.700000"
    ) is False
    assert _memory_timestamp_before("", "2026-06-17T10:00:00") is True


def test_memory_delete_scope_before_removes_same_second_microsecond():
    fake = _FakeMem0([
        {"id": "old", "metadata": {"timestamp": "2026-06-17T10:00:00.500000"}},
        {"id": "new", "metadata": {"timestamp": "2026-06-17T10:00:05.000000"}},
        {"id": "nots", "metadata": {}},
    ])
    mem = _memory_with(fake)
    deleted = mem.delete_scope_before("scope", "2026-06-17T10:00:00")
    assert deleted == 2, fake.deleted
    assert [m["id"] for m in fake.memories] == ["new"]


def test_cleanup_target_recreated_keeps_window_path_for_existing(tmp_path):
    # 第193轮复核 [R4][R6][R7]：仍存在的旧会话行与保留数据的档案继续走
    # 时间窗清理（同秒旧摘要由解析式时间比较删除，续聊新记忆保留）
    st = _store(tmp_path, "r12")
    try:
        st._now = lambda: "2026-06-17T09:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.add_metric("妈妈", "weight", 60, measured_at="2026-06-16T09:00:00")
        st.save_exchange("s1", "胸痛", "风险等级：高危", profile="妈妈")
        st._now = lambda: "2026-06-17T10:00:00"
        assert st.delete_profile("妈妈") is True
        since = "2026-06-17T10:00:00"
        assert api_server._cleanup_target_recreated(st, "妈妈", "", since) is True
        assert api_server._cleanup_target_recreated(st, "妈妈", "s1", since) is True
        assert api_server._cleanup_target_recreated(st, "无名", "", since) is False
        st.save_profile("妈妈", {"age": "50"})
        assert api_server._cleanup_target_recreated(st, "妈妈", "", since) is True
    finally:
        st.close()


def test_cleanup_queue_preserves_post_delete_continuation_memory(
    tmp_path, monkeypatch
):
    # 第193轮 [12] + 复核 [R4][R6]：删档续聊会话的新记忆按时间窗保留，
    # 同秒写入的旧摘要被删除
    from core.session_context import session_memory_scope

    st = _store(tmp_path, "r12q")
    try:
        st._now = lambda: "2026-06-17T09:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.add_metric("妈妈", "weight", 60, measured_at="2026-06-16T09:00:00")
        st.save_exchange("s1", "胸痛", "风险等级：高危", profile="妈妈")
        st._now = lambda: "2026-06-17T10:00:00"
        assert st.delete_profile("妈妈") is True
        st.queue_memory_cleanup([("妈妈", ""), ("妈妈", "s1")])
        scope = session_memory_scope("s1")
        fake = _FakeMem0([
            {
                "id": "old",
                "metadata": {
                    "session_id": scope,
                    "timestamp": "2026-06-17T10:00:00.500000",
                    "type": "session_summary",
                },
            },
            {
                "id": "new",
                "metadata": {
                    "session_id": scope,
                    "timestamp": "2026-06-17T10:05:00.000000",
                    "type": "session_summary",
                },
            },
        ])
        mem = _memory_with(fake)
        monkeypatch.setattr(memory, "get_session_store", lambda: st)
        monkeypatch.setattr(
            api_server, "_get_long_term_memory", lambda: mem
        )
        api_server._process_memory_cleanup_queue()
        assert [m["id"] for m in fake.memories] == ["new"], fake.memories
        assert st.list_memory_cleanup() == []
    finally:
        st.close()


def test_cleanup_queue_bare_deleted_profile_erases_scope(
    tmp_path, monkeypatch
):
    # 无保留数据的普通删档：整段清理该档案命名空间
    st = _store(tmp_path, "r12b")
    try:
        st._now = lambda: "2026-06-17T09:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.save_exchange("s1", "胸痛", "风险等级：高危", profile="妈妈")
        st._now = lambda: "2026-06-17T10:00:00"
        assert st.delete_profile("妈妈") is True
        st.queue_memory_cleanup([("妈妈", "")])
        fake = _FakeMem0([{
            "id": "m1",
            "metadata": {
                "session_id": "x",
                "timestamp": "2026-06-17T10:00:00.500000",
            },
        }])
        mem = _memory_with(fake)
        monkeypatch.setattr(memory, "get_session_store", lambda: st)
        monkeypatch.setattr(
            api_server, "_get_long_term_memory", lambda: mem
        )
        api_server._process_memory_cleanup_queue()
        assert fake.memories == [], fake.memories
        assert st.list_memory_cleanup() == []
    finally:
        st.close()


# ---------------------------------------------------------------- [13]
def test_deleted_profile_session_tags_hidden_after_continue(tmp_path):
    # 第193轮 [13]：删档时清除会话用户标签，删档续聊后不再经未指定档案
    # 列表/标签统计泄露
    st = _store(tmp_path, "r13")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.save_exchange("s1", "妈妈私密胸痛", "风险等级：高危", profile="妈妈")
        st.set_tags("s1", ["抑郁", "化疗"])
        assert st.delete_profile("妈妈") is True
        st._now = lambda: "2026-06-02T08:00:00"
        st.save_exchange("s1", "今天还有点不舒服", "多休息。", profile="")
        items = st.list_sessions(50, "", 0, False, 0, None, None, "")
        s1 = next(i for i in items if i["id"] == "s1")
        assert "抑郁" not in s1["tags"] and "化疗" not in s1["tags"], s1["tags"]
        assert "__deleted_profile__" in s1["tags"]
        assert "__deleted_live__" in s1["tags"]
        assert st.list_tags(False, "") == []
        assert st.list_tags(False) == []
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "text",
    [
        "I never took warfarin，今天头撞到门框",
        "I have never taken warfarin，今天头撞到门框",
        "I took warfarin last year，今天头撞到门框",
        "I used to take warfarin，今天头撞到门框",
        "去年吃过华法林，今天头撞到门框",
        # 第193轮复核 [R4]：对他药续用/裸 daily 不能绕过否认用药
        "I am not taking warfarin, but I still take metformin，今天头撞到门框",
        "I am not taking warfarin, I take metformin daily，今天头撞到门框",
        "I never took warfarin when I was young，今天头撞到门框",
    ],
)
def test_english_past_or_negated_anticoag_not_active(text):
    # 第193轮 [14]：英文 never/used to/过去式远期时间不是当前抗凝
    assert "抗凝治疗期间头部外伤" not in _matches(text, {}), text


@pytest.mark.parametrize(
    "text",
    [
        "I take warfarin every day，今天头撞到门框",
        "I am taking warfarin，今天头撞到门框",
        "正在吃华法林，今天头撞到门框",
        # 第193轮复核 [R3]：Whenever 不是 never；既往后明确续用仍是当前用药
        "Whenever taking warfarin，今天头撞到门框",
        "I took warfarin last year and still take it now，今天头撞到门框",
        "I was on warfarin last month and still on it，今天头撞到门框",
        # 第193轮复核 [R2]：never + 条件从句预设正在用药
        "I never take warfarin without food，今天头撞到门框",
        "I never take warfarin on an empty stomach，今天头撞到门框",
        "I never take warfarin unless I eat，今天头撞到门框",
    ],
)
def test_english_current_anticoag_still_flags(text):
    assert "抗凝治疗期间头部外伤" in _matches(text, {}), text


@pytest.mark.parametrize(
    "text",
    [
        "我上个月吃了华法林，现在在服药，今天头撞到门框",
        "我上个月吃了华法林，目前正在服药，今天头撞到门框",
        "我上个月吃了华法林，现在服药着，今天头撞到门框",
        "我上个月吃了华法林，仍服药，今天头撞到门框",
        "我上个月吃了华法林，现在还在服药，今天头撞到门框",
    ],
)
def test_triage_fuyao_continuation_after_past(text):
    # 第193轮复核 [R3]：分诊续用词表与 medication_safety 的「服药」同口径
    assert "抗凝治疗期间头部外伤" in _matches(text, {}), text


# ---------------------------------------------------------------- [15]
def test_deep_link_and_initial_restore_register_inflight_source():
    # 第193轮 [15]：深链恢复失败/首屏接管分支同样登记在途恢复来源
    # 第193轮复核 [R8]：归属取分支结束时的当前会话（与 detach 后记录一致）
    source = _app_js()
    assert "earlyInflightOwner" not in source
    deep_start = source.index("if (deepLinkedSession || busy || takenOver) {")
    deep_end = source.index("// 首屏恢复尚未完成时先等它结束", deep_start)
    deep_block = source[deep_start:deep_end]
    assert "inflightRestoredText = question;" in deep_block
    assert "inflightRestoredOwnerSession = String(sessionId || '');" in deep_block
    init_start = source.index("// 首屏恢复尚未完成时先等它结束")
    takeover_start = source.index("if (takeover) {", init_start)
    takeover_end = source.index(
        "if (\n      !initialRestoreOk", takeover_start
    )
    takeover_block = source[takeover_start:takeover_end]
    assert "inflightRestoredText = question;" in takeover_block
    assert (
        "inflightRestoredOwnerSession = String(sessionId || '');"
        in takeover_block
    )
    # 第193轮复核 [R10]：跨标签页改名同步别名映射，失败卡重试不误判换档
    resolve_start = source.index("async function resolveRenamedActiveProfile(")
    resolve_block = source[resolve_start:resolve_start + 2500]
    assert "profileAliasPairs[String(name)] = String(data.name);" in resolve_block


# ---------------------------------------------------------------- [16]
def test_family_overview_target_bp_old_peak_marks_30_days(
    client_and_store,
):
    # 第193轮 [16]：目标告警详情峰值含窗口外达标读数高值时标注近 30 天
    client, store = client_and_store
    today = date.today()
    d10 = str(today - timedelta(days=10))
    d2 = str(today - timedelta(days=2))
    store.save_profile("妈妈", {"age": "62"})
    store.set_metric_target("妈妈", "bp", 140, 95)
    store.add_metric("妈妈", "bp", 140, 80, measured_at=d10 + "T09:00")
    store.add_metric("妈妈", "bp", 130, 98, measured_at=d2 + "T09:00")
    store.add_metric("妈妈", "bp", 120, 80, measured_at=str(today) + "T09:00")
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert "超出目标" in attention.get("label", ""), attention
    assert attention.get("window_days") == 30
    assert attention.get("in_period") is False
    assert "最高收缩压 140" in attention.get("detail", ""), attention


def test_family_overview_target_bp_within_window_not_labeled(
    client_and_store,
):
    client, store = client_and_store
    today = date.today()
    d2 = str(today - timedelta(days=2))
    store.save_profile("妈妈", {"age": "62"})
    store.set_metric_target("妈妈", "bp", 140, 95)
    store.add_metric("妈妈", "bp", 130, 98, measured_at=d2 + "T09:00")
    store.add_metric("妈妈", "bp", 120, 80, measured_at=str(today) + "T09:00")
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("label") == "血压 1 次超出目标", attention
    assert "window_days" not in attention


# ---------------------------------------------------------------- [17]
def test_starter_click_and_send_early_return_do_not_pollute_draft():
    # 第193轮 [17]：会话打开在途/会诊中常用主诉直接拒绝；send 早退只在
    # 手工提交时恢复输入框，程序化发送不改写草稿
    source = _app_js()
    start = source.index("els.starters.addEventListener('click'")
    block = source[start:start + 900]
    assert "if (busy || sessionOpenInFlight)" in block
    assert block.index("if (busy || sessionOpenInFlight)") < block.index(
        "send(btn.dataset.q)"
    )
    branch_start = source.index(
        "if (busy || sendInFlight || sessionOpenInFlight) {"
    )
    branch_end = source.index("if (!question.trim()) return;", branch_start)
    branch = source[branch_start:branch_end]
    submit_guard = branch.index("if (composerSubmit) {")
    restore_pos = branch.index("restoreComposer(question);")
    timer_pos = branch.index("clearTimeout(draftTimer);")
    assert submit_guard < restore_pos < timer_pos
    # 第193轮复核 [R6]：程序化发送被拒不能取消未落盘的草稿防抖
    assert timer_pos < branch.index("pendingComposerProfile = null;")
    assert branch.index("clearTimeout(draftTimer);") < branch.index(
        "pendingComposerProfile = null;"
    )


# ---------------------------------------------------------------- [18]
def test_recent_feedback_uses_live_title_for_deleted_profile_session(
    tmp_path,
):
    # 第193轮 [18]：删档续聊会话的新反馈不再返回删除前患者主诉标题
    st = _store(tmp_path, "r18")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.save_exchange("s1", "妈妈私密胸痛", "旧回答", profile="妈妈")
        assert st.delete_profile("妈妈") is True
        st._now = lambda: "2026-06-02T08:00:00"
        st.save_exchange("s1", "今天有点头晕", "风险等级：低危", profile="")
        new_id = int(st._conn.execute(
            "SELECT id FROM messages WHERE session_id = 's1'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()["id"])
        st.set_message_feedback("s1", new_id, -1, "新反馈")
        for profile in ("", None):
            items = st.recent_feedback(10, -1, profile)
            assert len(items) == 1, items
            assert items[0]["session_title"] == "今天有点头晕", items
    finally:
        st.close()


# ---------------------------------------------------------------- CI
def test_auth_compare_gate_ignores_stale_gate_from_closed_loop(monkeypatch):
    # 第193轮 CI：_auth_compare_gates 以 id(loop) 为键，旧事件循环关闭后
    # id 可能被新循环复用；若不校验闸门归属循环，新循环会继承残留的
    # 冷却/最小间隔。第180轮 test_ipv6_aggregate_backoff_releases_gate_
    # before_sleep 在 CI 上复用到旧闸门冷却，假睡眠不推进时钟导致空转
    # 540 万次。新循环进入同键必须拿到全新闸门。
    key = "ip:2001:db8:1::/64"
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(api_server, "_auth_sleep", fake_sleep)
    monkeypatch.setattr(api_server, "_AUTH_COMPARE_GATE_SECONDS", 0)

    async def stale_loop():
        handle = await api_server._auth_compare_enter(
            key, source="2001:db8:1::5"
        )
        handle["cooldown"] = 0.5
        handle["shared_interval"] = 0.5
        api_server._auth_compare_exit(handle)
        return (id(asyncio.get_running_loop()), key)

    stale_map_key = asyncio.run(stale_loop())
    cleanup_keys = []
    try:
        async def fresh_loop():
            stale_gate = api_server._auth_compare_gates.pop(stale_map_key)
            assert stale_gate.get("cooldowns"), stale_gate
            current_key = (id(asyncio.get_running_loop()), key)
            cleanup_keys.append(current_key)
            # 模拟 id 复用：把旧循环的闸门挂到新循环的键上
            api_server._auth_compare_gates[current_key] = stale_gate
            before = len(sleeps)
            handle = await api_server._auth_compare_enter(
                key, source="2001:db8:1::5"
            )
            api_server._auth_compare_exit(handle)
            gate = api_server._auth_compare_gates[current_key]
            assert gate is not stale_gate
            assert sleeps[before:] == [], sleeps[before:]
            assert gate["waiting"] == 0
            assert "cooldowns" not in gate or not gate["cooldowns"]

        asyncio.run(fresh_loop())
    finally:
        for cleanup_key in cleanup_keys:
            api_server._auth_compare_gates.pop(cleanup_key, None)
        api_server._auth_compare_gates.pop(stale_map_key, None)
