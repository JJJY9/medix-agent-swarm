# -*- coding: utf-8 -*-
"""第一百八十七轮审查修复的回归测试。"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore, _backup_checksum

TOKEN = "r187-secret-token-0123456789"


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


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False)
    store = SessionStore(str(tmp_path / "round187.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text,label",
    [
        ("患者无法呼吸", "呼吸困难"),
        ("突然不能呼吸", "呼吸困难"),
        ("患者呼吸不了", "呼吸困难"),
        ("喘不了气", "呼吸困难"),
        ("我妈突然没有意识了", "意识改变"),
        ("无意识", "意识改变"),
        ("叫他没有反应", "意识改变"),
        ("我爸突然说不出话", "言语不清"),
        ("患者说不了话", "言语不清"),
        ("讲不出话", "言语不清"),
        ("患者不能说话", "言语不清"),
    ],
)
def test_negator_positive_acute_symptoms_detected(text, label):
    # 第187轮 [1]：含否定字面的阳性急症症状单独出现同样触发急症
    assert patient_complaint_text(text) != ""
    assert label in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    ["没有呼吸急促", "没有心跳加快", "没有反应迟钝", "没有意识模糊"],
)
def test_negator_acute_rules_keep_true_negation(text):
    # 第187轮 [1]：真否定（没有呼吸急促/没有反应迟钝）不误报
    assert _matches(text) == [], (text, _matches(text))


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "刚做完清宫，下面有点出血",
        "昨天做了清宫，现在下面出血",
        "昨天做人流，下面出血",
        "刚清宫，下面出血",
        "做了清宫，下面出血",
        "清了宫，下面出血",
    ],
)
def test_colloquial_curettage_or_abortion_with_bleeding(text):
    # 第187轮 [2]：做了清宫/刚清宫/清了宫/做人流同样是近期妊娠证据
    assert "孕产期出血" in _matches(text), (text, _matches(text))


def test_curettage_drama_still_not_pregnancy_evidence():
    # 第187轮 [2]：清宫剧不是妊娠
    assert _matches("清宫剧看多了，下面出血") == []


# ---------------------------------------------------------------- [21]
@pytest.mark.parametrize(
    "text",
    [
        "没有发烧会不会是脑出血",
        "没有头痛会不会是脑出血",
        "没有恶心会不会是脑出血",
    ],
)
def test_negated_symptom_worry_question_dropped(text):
    # 第187轮 [21]：常规症状词被否定时不保留科普问句、不误报急症
    assert patient_complaint_text(text) == ""
    assert _matches(text) == []


def test_positive_symptom_worry_question_kept():
    # 第187轮 [21]：阳性症状主语的担忧问句仍是真实主诉
    assert patient_complaint_text("胸痛会不会是脑出血") != ""
    assert "胸痛" in _matches("胸痛会不会是脑出血")


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "I'm worried about my warfarin and my father takes aspirin, "
        "can I take ibuprofen?",
        "My father takes warfarin and I am worried about my warfarin "
        "dose, can I take ibuprofen?",
        "I am worried about my warfarin, can I take ibuprofen?",
        "I've been worried about my warfarin and my mother takes "
        "aspirin, can I take ibuprofen?",
    ],
)
def test_english_worry_frame_keeps_own_warfarin(text):
    # 第187轮 [3]：I am/I've been 形态与后续 and 从句里的家属词
    # 不影响患者本人华法林参与相互作用检查
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_english_worry_about_family_war_keeps_family_frame():
    # 第187轮 [3]：担忧宾语确为家属用药时仍按家属问句过滤
    assert _alerts(
        "I'm worried about my father's warfarin, can I take ibuprofen?"
    ) == []


# ---------------------------------------------------------------- [9][12]
@pytest.mark.parametrize(
    "text",
    [
        "华法林改成氯吡格雷，但是还没有换，能吃布洛芬吗",
        "华法林本来要换成氯吡格雷，但还没换，能吃布洛芬吗",
        "华法林换成氯吡格雷，还没换，能吃布洛芬吗？",
        "华法林换成氯吡格雷，行不行？能吃布洛芬吗？",
        "华法林换成氯吡格雷，可以吗？能吃布洛芬吗？",
    ],
)
def test_switch_negation_or_question_across_comma_keeps_warfarin(text):
    # 第187轮 [9][12]：逗号后的否定续句/疑问尾说明并未真的换药
    assert "华法林与非甾体抗炎药" in _alerts(text), text


@pytest.mark.parametrize(
    "text",
    [
        "华法林两年前就改成氯吡格雷了，能吃布洛芬吗",
        "华法林换成氯吡格雷了，能吃布洛芬吗",
        "华法林换成氯吡格雷，现在能吃布洛芬吗？",
    ],
)
def test_actual_switch_across_comma_still_not_warfarin(text):
    # 对照组：确实已经换药时华法林不参与相互作用
    assert "华法林与非甾体抗炎药" not in _alerts(text), text


# ---------------------------------------------------------------- [4][8][11][13]
def test_profile_deletion_tombstone_survives_backup_round_trip(tmp_path):
    # 第187轮 [4][8]：删除墓碑随备份往返，恢复后同名重建仍归档隔离
    a = _store(tmp_path, "tomb_a")
    try:
        a._now = lambda: "2026-06-01T08:00:00"
        a.save_profile("妈妈", {"age": "60"})
        a.add_condition("妈妈", "高血压")
        a.save_exchange("S_old", "胸痛", "风险等级：高危", profile="妈妈")
        assert a.delete_profile("妈妈") is True
        payload = a.export_data()
        assert payload["profile_deletions"], payload["profile_deletions"]
        b = _store(tmp_path, "tomb_b")
        try:
            b.import_data(payload)
            assert b.profile_tombstone_exists("妈妈") is True
            assert b.set_session_profile("S_old", "妈妈") is False
            b.save_profile("妈妈", {"age": "60"})
            conds = sorted(
                (r["profile"], r["name"])
                for r in _rows(
                    b, "SELECT profile, name FROM conditions"
                )
            )
            assert conds == [("妈妈（已删除）", "高血压")]
        finally:
            b.close()
    finally:
        a.close()


def test_profile_tombstone_not_imported_over_older_local_profile(tmp_path):
    # 第187轮 [4][8]：本库同名在册档案创建早于外来墓碑时不被判已删除
    a = _store(tmp_path, "tomb_c")
    try:
        a._now = lambda: "2026-06-01T08:00:00"
        a.save_profile("妈妈", {"age": "60"})
        a.delete_profile("妈妈")
        payload = a.export_data()
        local = _store(tmp_path, "tomb_d")
        try:
            local._now = lambda: "2026-01-01T08:00:00"
            local.save_profile("妈妈", {"age": "50"})
            local.import_data(payload)
            assert local.profile_tombstone_exists("妈妈") is False
        finally:
            local.close()
    finally:
        a.close()


def test_deleted_live_sidecar_survives_backup_round_trip(tmp_path):
    # 第187轮 [8][11][13]：删档续聊截止时间侧车随备份往返，恢复后
    # 删档前消息/急症/反馈/用量不再重新计入统计
    a = _store(tmp_path, "live_a")
    try:
        today = datetime.now().date()
        day1 = f"{(today - timedelta(days=2)).isoformat()}T08:00:00"
        day2 = f"{(today - timedelta(days=1)).isoformat()}T08:00:00"
        a._now = lambda: day1
        a.save_profile("妈妈", {"age": "50"})
        a.save_exchange(
            "s_mom", "胸痛", "风险等级：高危",
            metadata={
                "triage": {"level": "emergency", "matches": ["胸痛"]},
                "usage": {"total_tokens": 100},
                "feedback": {"rating": -1, "comment": "妈妈私密反馈"},
            },
            profile="妈妈",
        )
        a.delete_profile("妈妈")
        a._now = lambda: day2
        a.save_exchange("s_mom", "今天有点头晕", "建议多喝水休息", profile="")
        assert a.get_app_state("deleted_live_at:s_mom") == day2
        payload = a.export_data()
        exported = next(
            item for item in payload["sessions"] if item["id"] == "s_mom"
        )
        assert exported.get("deleted_live_at") == day2
        b = _store(tmp_path, "live_b")
        try:
            b.import_data(payload)
            assert b.get_app_state("deleted_live_at:s_mom") == day2
            quality = b.quality_insights(30)
            assert quality["turns"] == 1, quality
            assert quality["emergency"] == 0, quality
            assert quality["feedback_total"] == 0, quality
            assert b.recent_feedback(10) == []
            usage = b.daily_usage(30)
            assert usage["totals"]["turns"] == 1, usage
            assert usage["totals"]["usage"]["total_tokens"] == 0, usage
            days = b.recorded_days("", 3650)
            assert day2[:10] in days
            assert day1[:10] not in days
            # SQL 层 fail closed：侧车缺失时回退会话更新时间
            b._conn.execute(
                "DELETE FROM app_state WHERE key = ?",
                ("deleted_live_at:s_mom",),
            )
            b._conn.commit()
            quality = b.quality_insights(30)
            assert quality["turns"] == 1, quality
            assert quality["emergency"] == 0, quality
            assert quality["feedback_total"] == 0, quality
        finally:
            b.close()
    finally:
        a.close()


def test_old_backup_without_sidecar_fails_closed_on_import(tmp_path):
    # 第187轮 [8][11][13]：旧备份缺少删档续聊侧车时，导入按会话最后
    # 更新时间回填截止时间，不能退化为空串放行全部历史消息
    a = _store(tmp_path, "old_a")
    try:
        today = datetime.now().date()
        day1 = f"{(today - timedelta(days=2)).isoformat()}T08:00:00"
        day2 = f"{(today - timedelta(days=1)).isoformat()}T08:00:00"
        a._now = lambda: day1
        a.save_profile("妈妈", {"age": "50"})
        a.save_exchange(
            "s_mom", "胸痛", "风险等级：高危",
            metadata={"triage": {"level": "emergency"}},
            profile="妈妈",
        )
        a.delete_profile("妈妈")
        a._now = lambda: day2
        a.save_exchange("s_mom", "今天有点头晕", "建议多喝水休息", profile="")
        payload = a.export_data()
        for item in payload["sessions"]:
            item.pop("deleted_live_at", None)
        payload["checksum"] = _backup_checksum(payload)
        b = _store(tmp_path, "old_b")
        try:
            b.import_data(payload)
            assert b.get_app_state("deleted_live_at:s_mom") == day2
            quality = b.quality_insights(30)
            assert quality["turns"] == 1, quality
            assert quality["emergency"] == 0, quality
        finally:
            b.close()
    finally:
        a.close()


# ---------------------------------------------------------------- [22]
def test_reminder_deleted_tombstone_survives_backup_round_trip(tmp_path):
    # 第187轮 [22]：用户已删除的复诊提醒在恢复备份后不再复活
    today = datetime.now().date()
    d1 = str(today + timedelta(days=24))
    d2 = str(today + timedelta(days=54))
    a = _store(tmp_path, "tomb_rem_a")
    try:
        a._now = lambda: "2026-06-01T08:00:00"
        a.save_profile("妈妈", {"age": "60"})
        appt = a.add_appointment(
            "妈妈", "复诊：高血压", department="心内科", doctor="张医生",
            scheduled_at=f"{d1}T09:00", note="由就诊记录 #1 自动创建",
            owner_visit_id=1,
        )
        visit = a.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=16)),
            diagnosis="高血压", next_followup_date=d1,
        )
        rem = a.add_reminder(
            "复诊：高血压", d1, note=f"复诊 {d1} 心内科 张医生",
            profile="妈妈", appointment_id=appt["id"],
        )
        a._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?,"
            " followup_reminder_id = ? WHERE id = ?",
            (appt["id"], rem["id"], visit["id"]),
        )
        a._conn.commit()
        assert a.delete_reminder(rem["id"]) is True
        a.update_appointment_partial(
            appt["id"], scheduled_at=f"{d2}T09:00"
        )
        assert a.list_reminders(True) == []
        payload = a.export_data()
        assert payload["reminder_tombstones"], (
            payload["reminder_tombstones"]
        )
        b = _store(tmp_path, "tomb_rem_b")
        try:
            b.import_data(payload)
            assert b.list_reminders(True) == []
            assert b.get_app_state("reminder_deleted_1")
            assert b.get_app_state("reminder_deleted_plan_1") == d1
            b.update_appointment_partial(
                1, scheduled_at=f"{today + timedelta(days=84)}T09:00"
            )
            assert b.list_reminders(True) == []
        finally:
            b.close()
    finally:
        a.close()


# ---------------------------------------------------------------- [6][19]
def test_deleted_profile_session_cannot_rebind_to_any_profile(
    tmp_path, client_and_store
):
    # 第187轮 [6][19]：已删档解绑会话不能自动改绑到任何非空档案，
    # 旧患者风险答复不会计入新成员
    _, store = client_and_store
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("妈妈", {"age": "60"})
    store.save_profile("爸爸", {"age": "65"})
    store.save_exchange(
        "S-mom", "妈妈胸痛", "风险等级：高危，请立即就医。", profile="妈妈"
    )
    store.delete_profile("妈妈")
    assert store.set_session_profile("S-mom", "爸爸") is False
    store._now = lambda: "2026-06-02T08:00:00"
    store.save_exchange("S-mom", "继续问", "答复", profile="爸爸")
    session = store.get_session("S-mom")
    assert session["profile"] == ""
    tags = store.get_session_tags("S-mom")
    assert "__deleted_profile__" in tags
    assert asyncio.run(
        api_server._resolve_memory_profile("S-mom", "爸爸")
    ) == ""
    risks = store.recent_risk_answers("2026-01-01")
    assert not any(
        r.get("profile") == "爸爸" for r in risks
    ), risks


# ---------------------------------------------------------------- [10][20]
def test_deleted_live_session_timeline_uses_continuation_only(tmp_path):
    # 第187轮 [10][20]：删档续聊会话只按删除后的新消息/日期/标题进入
    # 时间线、健康日历与档案导出
    today = datetime.now().date()
    day1 = f"{(today - timedelta(days=2)).isoformat()}T08:00:00"
    day2 = f"{today.isoformat()}T08:00:00"
    st = _store(tmp_path, "timeline")
    try:
        st._now = lambda: day1
        st.save_profile("小明", {"age": "30"})
        st.save_exchange(
            "s1", "胸痛怎么办", "风险等级：高危。建议立即就医。", profile="小明"
        )
        st.delete_profile("小明")
        st._now = lambda: day2
        st.save_exchange(
            "s1", "今天还有点不舒服", "多休息，注意观察。", profile=""
        )
        items = st.list_sessions_for_timeline(
            None,
            str(today - timedelta(days=30)),
            f"{today.isoformat()}T23:59:59",
            100,
            True,
        )
        item = next(i for i in items if i["id"] == "s1")
        assert item["created_at"].startswith(today.isoformat())
        assert item["title"] == "今天还有点不舒服"
        assert int(item["message_count"]) == 2
        assert "高危" not in item["risk_text"]
    finally:
        st.close()


# ---------------------------------------------------------------- [16]
def test_daily_usage_excludes_deleted_profile_events(tmp_path):
    # 第187轮 [16]：失败/中止调用流水同样排除已删档案与删档前事件
    st = _store(tmp_path, "usage")
    try:
        st.save_profile("妈妈", {"age": "50"})
        st.ensure_session("S1", "会话", "妈妈")
        st.record_usage_event(
            "S1", "妈妈",
            {"prompt_tokens": 800, "completion_tokens": 400,
             "total_tokens": 1200},
            1,
        )
        st.delete_profile("妈妈")
        totals = st.daily_usage(7)["totals"]
        assert totals["usage"]["total_tokens"] == 0, totals
        assert totals["llm_calls"] == 0, totals
        by_profile = st.daily_usage(7, False, "妈妈")["totals"]
        assert by_profile["usage"]["total_tokens"] == 0, by_profile
        assert st.month_usage()["usage"]["total_tokens"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def test_delete_reminder_half_linked_plan_day_uses_appointment_day(tmp_path):
    # 第187轮 [15]：半挂接遗留预约的墓碑计划日以预约自身日程为准，
    # 随后安排复诊改期不会被误判当前计划而吞掉提醒
    today = datetime.now().date()
    d1 = str(today + timedelta(days=10))
    d2 = str(today + timedelta(days=30))
    due = str(today + timedelta(days=9))
    unrelated = str(today - timedelta(days=3))
    st = _store(tmp_path, "half")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "60"})
        st._conn.execute(
            "INSERT INTO appointments(id, profile, title, department,"
            " doctor, location, scheduled_at, status, note,"
            " owner_visit_id, created_at, updated_at)"
            " VALUES (1,'妈妈','复诊：高血压','内科','王医生','',"
            " ?, 'upcoming', '由就诊记录 #1 自动创建', 0,"
            " '2026-06-01T00:00:00','2026-06-01T00:00:00')",
            (f"{d1}T09:00",),
        )
        st._conn.execute(
            "INSERT INTO visit_records(id, profile, appointment_id,"
            " visit_date, department, doctor, facility, diagnosis,"
            " advice, prescription, next_followup_date, note,"
            " followup_appointment_id, followup_reminder_id,"
            " created_at, updated_at)"
            " VALUES (1,'妈妈',0,'2026-06-01','内科','王医生','',"
            " '高血压','','', ?, '', 0, 1,"
            " '2026-06-01T00:00:00','2026-06-01T00:00:00')",
            (d2,),
        )
        st._conn.execute(
            "INSERT INTO reminders(id, title, note, due_at, session_id,"
            " profile, advance_days, repeat_days, repeat_until,"
            " repeats_from, medication_id, vaccination_id,"
            " appointment_id, done, created_at, updated_at)"
            " VALUES (1,'复诊：高血压', ?, ?, '', '妈妈', 0, 0, '', 0,"
            " 0, 0, 0, 0, '2026-06-01T00:00:00',"
            " '2026-06-01T00:00:00')",
            (f"带 {unrelated} 的化验单", due),
        )
        st._conn.commit()
        assert st.delete_reminder(1) is True
        assert st.get_app_state("reminder_deleted_plan_1") == d1
        result = api_server._schedule_followup_sync(st, 1)
        assert result.get("reminder_created") is True
        pending = st.list_reminders(False)
        assert len(pending) == 1
        assert pending[0]["due_at"].startswith(
            str(today + timedelta(days=29))
        )
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_no_id_twin_reminder_reimport_after_move_and_edit(tmp_path):
    # 第187轮 [14]：无 id 同秒孪生删一条、另一条改挂并改标题/到期日
    # 后重导，认领已编辑存活行而不是补插编辑前旧副本
    today = datetime.now().date()
    due1 = f"{today + timedelta(days=20)}T09:00"
    due2 = f"{today + timedelta(days=21)}T09:00"

    def _mk(title):
        return {
            "title": title, "due_at": due1, "profile": "A",
            "note": "n1", "advance_days": 0, "repeat_days": 0,
            "repeat_until": "", "done": 0,
            "created_at": "2026-01-01T08:00:00",
            "updated_at": "2026-01-01T08:00:00",
        }

    st = _store(tmp_path, "twin")
    try:
        backup = {
            "version": 1, "exported_at": "2026-01-02T00:00:00",
            "source_id": "s" * 32,
            "reminders": [_mk("X"), _mk("Y")],
            "sessions": [], "profiles": [],
        }
        first = st.import_data(backup)
        assert first["reminders"] == 2
        st._conn.execute("DELETE FROM reminders WHERE id = 1")
        st._conn.commit()
        st._now = lambda: "2026-01-03T00:00:00"
        st.update_reminder(
            2, title="Z", due_at=due2, profile="C"
        )
        second = st.import_data(backup)
        assert second["reminders"] == 1
        rows = sorted(
            (r["title"], r["profile"])
            for r in _rows(
                st, "SELECT title, profile FROM reminders"
            )
        )
        assert rows == [("X", "A"), ("Z", "C")]
        third = st.import_data(backup)
        assert third["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def _proxy_request(mapping):
    class _Headers:
        def __init__(self, values):
            self._m = {
                key.lower(): (
                    value if isinstance(value, list) else [value]
                )
                for key, value in values.items()
            }

        def getlist(self, name):
            return list(self._m.get(name.lower(), []))

        def get(self, name, default=None):
            values = self._m.get(name.lower())
            return values[0] if values else default

    class _Req:
        def __init__(self, values):
            self.headers = _Headers(values)

    return _Req(mapping)


def test_forwarded_bracket_truncation_and_x_real_ip_comma(monkeypatch):
    # 第187轮 [5]：方括号后夹带字符一律拒绝；X-Real-IP 按逗号拆分，
    # 不能借畸形前缀伪造回环来源或预锁定桶
    monkeypatch.setenv("MEDIX_TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("MEDIX_PROXY_SINGLE_HOP", "1")
    monkeypatch.setenv("MEDIX_PROXY_CLIENT_IP_HEADER", "x-real-ip")
    assert api_server._normalize_forwarded_address("[::1]") == "::1"
    assert api_server._normalize_forwarded_address("[::1]:8080") == "::1"
    assert api_server._normalize_forwarded_address("[::1]x") == ""
    assert api_server._normalize_forwarded_address(
        "[198.51.100.77]junk"
    ) == ""
    assert api_server._normalize_forwarded_address(
        "[::1]x, 203.0.113.5"
    ) == ""
    for header in ("[::1]x", "[198.51.100.77]junk"):
        request = _proxy_request({"x-real-ip": header})
        assert api_server._forwarded_client_address(request) == "", header
        assert api_server._forwarded_appended_address(request) == "", header
    for header in (
        "[::1]x, 203.0.113.5",
        "[198.51.100.77]junk, 203.0.113.5",
        ["[198.51.100.77]junk, 203.0.113.5"],
    ):
        request = _proxy_request({"x-real-ip": header})
        # 畸形前缀整体 fail closed；追加地址只取最右项（代理写入的
        # 真实地址），不再被方括号截断伪造成攻击者选定的地址
        assert api_server._forwarded_client_address(request) == "", header
        assert api_server._forwarded_appended_address(request) == (
            "203.0.113.5"
        ), header
    merged = _proxy_request(
        {"x-real-ip": ["198.51.100.77, 198.51.100.77"]}
    )
    assert api_server._forwarded_client_address(merged) == "198.51.100.77"
    assert api_server._forwarded_appended_address(merged) == (
        "198.51.100.77"
    )


# ---------------------------------------------------------------- [17]
def test_family_overview_csv_keeps_30_day_risk_when_count_zero(
    client_and_store,
):
    # 第187轮 [17]：近 7 天 0 次会诊但 10 天前有高危会诊时，CSV 仍
    # 输出「近 30 天最近风险：高危」
    client, store = client_and_store
    today = datetime.now().date()
    ten_days_ago = f"{(today - timedelta(days=10)).isoformat()}T08:00:00"
    store._now = lambda: ten_days_ago
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s-risk", "头痛", "风险等级：高危，请立即就医。", profile="妈妈"
    )
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    member = next(
        item for item in data["profiles"] if item["name"] == "妈妈"
    )
    assert member["consultations"]["count"] == 0
    assert member["consultations"]["risk"] == "high"
    assert member["consultations"]["risk_in_period"] is False
    csv_text = client.get(
        "/api/family/overview/export.csv", params={"days": 7}
    ).text
    assert "近 30 天最近风险：高危" in csv_text


# ---------------------------------------------------------------- [23]
def test_deleted_profile_with_only_skipped_logs_not_revived(
    client_and_store,
):
    # 第187轮 [23]：已删档案仅剩停用药物漏服日志时不复活成员卡
    client, store = client_and_store
    today = datetime.now().date()
    store.save_profile("奶奶", {"sex": "女"})
    med = store.add_medication("奶奶", "阿司匹林", "100mg", "每日一次")
    store.add_medication_log(
        med["id"], taken_at=f"{today}T08:00",
        skipped=True, skip_reason="forget",
    )
    store.update_medication(med["id"], active=False)
    assert store.delete_profile("奶奶") is True
    data = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    assert not any(
        item["name"] == "奶奶" for item in data["profiles"]
    ), data["profiles"]
    csv_text = client.get(
        "/api/family/overview/export.csv", params={"days": 7}
    ).text
    assert "奶奶" not in csv_text


# ---------------------------------------------------------------- [7][18]
def test_frontend_restore_race_and_open_session_seq_guards():
    # 第187轮 [7][18]：恢复/深链渲染有单调序号纳入保存/改名接管判定；
    # 删除当前会话不再无条件递增全局 openSessionSeq 作废其它打开请求
    source = (api_server.Path(__file__).resolve().parent.parent
              / "web" / "app.js").read_text(encoding="utf-8")
    assert "let sessionRenderSeq = 0;" in source
    assert "let pendingRenamedProfileRender = -1;" in source
    render_start = source.index("function renderStoredMessages(")
    render_block = source[render_start:render_start + 600]
    assert "sessionRenderSeq += 1;" in render_block
    restore_start = source.index("async function restoreCurrentSession(")
    restore_block = source[restore_start:restore_start + 6000]
    assert "sessionRenderSeq += 1;" in restore_block
    # 第187轮复核 [10]：未应用任何状态的 return false 路径之前不能推进
    # 渲染序号
    pre_messages = restore_block[
        restore_block.index("if (restoreOpenSeq !== openSessionSeq) return false;")
        :restore_block.index("const messages = data.messages")
    ]
    assert "sessionRenderSeq" not in pre_messages
    save_start = source.index("async function savePatientProfile(")
    save_block = source[save_start:save_start + 2500]
    assert "const opRender = sessionRenderSeq;" in save_block
    assert "sessionRenderSeq !== opRender" in save_block
    rename_start = source.index("async function renamePatientProfile(")
    rename_block = source[rename_start:rename_start + 6000]
    assert "const opRender = sessionRenderSeq;" in rename_block
    assert "sessionRenderSeq !== opRender" in rename_block
    assert "pendingRenamedProfileRender = sessionRenderSeq;" in rename_block
    refresh_start = source.index("function refreshProfileOptions(")
    refresh_block = source[refresh_start:refresh_start + 1800]
    assert "renamedRender === sessionRenderSeq" in refresh_block
    clear_start = source.index("function clearCurrentSession()")
    clear_block = source[clear_start:clear_start + 900]
    assert "pendingOpenTarget" in clear_block
    assert "pendingOpenTarget === String(abandonedSession" in clear_block
    deleted_start = source.index("function clearDeletedSession(")
    deleted_block = source[deleted_start:deleted_start + 700]
    assert "pendingOpenTarget" in deleted_block


# ================================================================ 复核 R1-R12
def test_review_api_import_round_trip_new_backup_fields(client_and_store):
    # 复核 [1][2][7]：新版备份（含 profile_deletions/reminder_tombstones）
    # 经 /api/sessions/import 导入必须透传字段并通过 checksum 校验
    client, store = client_and_store
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("妈妈", {"age": "60"})
    store.save_exchange("S-api", "胸痛", "答复", profile="妈妈")
    store.delete_profile("妈妈")
    exported = client.get("/api/sessions/export")
    assert exported.status_code == 200, exported.text
    payload = exported.json()
    assert "profile_deletions" in payload
    assert "reminder_tombstones" in payload
    resp = client.post("/api/sessions/import", json=payload)
    assert resp.status_code == 200, resp.text
    # 旧备份（不含新字段）仍能通过校验
    legacy = dict(payload)
    legacy.pop("profile_deletions", None)
    legacy.pop("reminder_tombstones", None)
    legacy["sessions"] = []
    legacy.pop("checksum", None)
    legacy_resp = client.post("/api/sessions/import", json=legacy)
    assert legacy_resp.status_code == 200, legacy_resp.text


@pytest.mark.parametrize(
    "text",
    [
        "我一开始没有意识到这么严重",
        "我都没有反应过来",
        "他无意识地抖了一下",
        "吃完退烧药没有反应，烧还没退",
        "孩子对退烧药没有反应",
        "他今天发消息没有回应",
    ],
)
def test_review_acute_rules_reject_daily_semantics(text):
    # 复核 [3][11]：意识到的叙述、无意识地、疗效/通讯语境的无反应
    # 不是意识或应答丧失，不触发急症
    assert _matches(text) == [], (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "最近在看清宫秘史，下面有点出血",
        "今天商场做活动人流很大，下面有点出血",
        "我最近在看《清宫档案》，内裤上有点褐色",
        "清宫表说怀男孩，下面有点出血",
        "做了人流统计，下面有点出血",
    ],
)
def test_review_pregnancy_evidence_rejects_non_medical_phrases(text):
    # 复核 [4]：清宫秘史/档案/表与客流义「人流」不是妊娠证据
    assert _matches(text) == [], (text, _matches(text))


def test_review_foreign_tombstone_does_not_mark_live_data_only_profile(
    tmp_path,
):
    # 复核 [5]：外来墓碑不能把本库仍存活的 data-only 档案判成已删除
    remote = _store(tmp_path, "rv5_remote")
    try:
        remote._now = lambda: "2026-06-01T08:00:00"
        remote.save_profile("妈妈", {"age": "60"})
        remote.delete_profile("妈妈")
        payload = remote.export_data()
    finally:
        remote.close()
    local = _store(tmp_path, "rv5_local")
    try:
        local._now = lambda: "2026-06-10T08:00:00"
        local.save_exchange("s1", "问题", "答复", profile="妈妈")
        local.import_data(payload)
        assert local.profile_tombstone_exists("妈妈") is False
        assert local.rename_profile("妈妈", "母亲") == "母亲"
    finally:
        local.close()


def test_review_csv_no_in_window_risk_label_when_count_zero(
    client_and_store,
):
    # 复核 [6]：近 N 天 0 次会诊且 risk_in_period 为真（会话更新时间
    # 在窗口外、风险消息在窗口内）时不能输出「近 7 天 0 次（高危）」
    client, store = client_and_store
    today = datetime.now().date()
    store._now = lambda: f"{today.isoformat()}T08:00:00"
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "old-risk", "最近头晕", "综合风险等级：高危，建议尽快就医。",
        profile="妈妈",
    )
    old_ts = f"{(today - timedelta(days=40)).isoformat()}T08:00:00"
    store._conn.execute(
        "UPDATE sessions SET created_at = ?, updated_at = ? WHERE id = ?",
        (old_ts, old_ts, "old-risk"),
    )
    store._conn.commit()
    csv_text = client.get(
        "/api/family/overview/export.csv", params={"days": 7}
    ).text
    assert "0 次（高危）" not in csv_text, csv_text


@pytest.mark.parametrize(
    "text",
    [
        "华法林已经换成氯吡格雷了，能不能吃布洛芬？",
        "华法林两年前就换成氯吡格雷了，是不是不能吃布洛芬？",
        "华法林换成氯吡格雷了，吗丁啉和布洛芬能一起吃吗？",
        "华法林换成氯吡格雷了，没有改变剂量，能吃布洛芬吗？",
    ],
)
def test_review_actual_switch_not_revived_by_next_question(text):
    # 复核 [8]：下一分句的能否/是不是/药名开头「吗丁啉」/剂量不变
    # 描述不是对换药本身的反问，已换掉的原药不再告警
    assert "华法林与非甾体抗炎药" not in _alerts(text), text


def test_review_half_linked_reminder_aligned_to_visit_day(tmp_path):
    # 复核 [9]：半挂接预约 scheduled_at 与就诊复诊日不一致、但提醒
    # 到期日对齐就诊当前复诊日时，删除墓碑写当前复诊日，安排复诊不复活
    today = datetime.now().date()
    d1 = str(today + timedelta(days=10))
    d2 = str(today + timedelta(days=30))
    due = str(today + timedelta(days=29))
    unrelated = str(today - timedelta(days=3))
    st = _store(tmp_path, "rv9")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "60"})
        st._conn.execute(
            "INSERT INTO appointments(id, profile, title, department,"
            " doctor, location, scheduled_at, status, note,"
            " owner_visit_id, created_at, updated_at)"
            " VALUES (1,'妈妈','复诊：高血压','内科','王医生','',"
            " ?, 'upcoming', '由就诊记录 #1 自动创建', 0,"
            " '2026-06-01T00:00:00','2026-06-01T00:00:00')",
            (f"{d1}T09:00",),
        )
        st._conn.execute(
            "INSERT INTO visit_records(id, profile, appointment_id,"
            " visit_date, department, doctor, facility, diagnosis,"
            " advice, prescription, next_followup_date, note,"
            " followup_appointment_id, followup_reminder_id,"
            " created_at, updated_at)"
            " VALUES (1,'妈妈',0,'2026-06-01','内科','王医生','',"
            " '高血压','','', ?, '', 0, 1,"
            " '2026-06-01T00:00:00','2026-06-01T00:00:00')",
            (d2,),
        )
        st._conn.execute(
            "INSERT INTO reminders(id, title, note, due_at, session_id,"
            " profile, advance_days, repeat_days, repeat_until,"
            " repeats_from, medication_id, vaccination_id,"
            " appointment_id, done, created_at, updated_at)"
            " VALUES (1,'复诊：高血压', ?, ?, '', '妈妈', 0, 0, '', 0,"
            " 0, 0, 0, 0, '2026-06-01T00:00:00',"
            " '2026-06-01T00:00:00')",
            (f"带 {unrelated} 的化验单", due),
        )
        st._conn.commit()
        assert st.delete_reminder(1) is True
        assert st.get_app_state("reminder_deleted_plan_1") == d2
        result = api_server._schedule_followup_sync(st, 1)
        assert result.get("reminder_created") is False
        assert st.list_reminders(False) == []
    finally:
        st.close()


def test_review_delete_session_clears_sidecar_and_reimport_overrides(
    tmp_path,
):
    # 复核 [12]：删除会话同步清理 deleted_live_at 侧车；重导含同编号
    # 活跃删档会话的备份时以备份截止时间为准，旧消息不重新计入
    today = datetime.now().date()
    day1 = f"{(today - timedelta(days=4)).isoformat()}T08:00:00"
    day2 = f"{(today - timedelta(days=2)).isoformat()}T08:00:00"
    b = _store(tmp_path, "rv12_b")
    try:
        b._now = lambda: day1
        b.save_profile("旧患者", {"age": "70"})
        b.save_exchange(
            "S", "胸痛", "风险等级：高危",
            metadata={"triage": {"level": "emergency"}},
            profile="旧患者",
        )
        b.delete_profile("旧患者")
        b._now = lambda: day2
        b.save_exchange("S", "今天有点头晕", "建议多喝水休息", profile="")
        payload = b.export_data()
    finally:
        b.close()
    a = _store(tmp_path, "rv12_a")
    try:
        a._now = lambda: f"{(today - timedelta(days=10)).isoformat()}T08:00:00"
        a.save_profile("妈妈", {"age": "50"})
        a.save_exchange("S", "问题", "答复", profile="妈妈")
        a.delete_profile("妈妈")
        a._now = lambda: f"{(today - timedelta(days=20)).isoformat()}T08:00:00"
        a.save_exchange("S", "续聊", "答复", profile="")
        assert a.get_app_state("deleted_live_at:S")
        assert a.delete_session("S") is True
        assert a.get_app_state("deleted_live_at:S") == ""
        # 模拟旧版本残留的过期侧车：重导应以备份携带的截止时间为准
        a._conn.execute(
            "INSERT INTO app_state(key, value) VALUES (?, ?)",
            ("deleted_live_at:S", "2026-01-01T00:00:00"),
        )
        a._conn.commit()
        a.import_data(payload)
        assert a.get_app_state("deleted_live_at:S") == day2
        quality = a.quality_insights(30)
        assert quality["turns"] == 1, quality
        assert quality["emergency"] == 0, quality
    finally:
        a.close()
