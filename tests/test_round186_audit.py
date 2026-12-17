# -*- coding: utf-8 -*-
"""第一百八十六轮审查修复的回归测试。"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.ratelimit import SlidingWindowLimiter
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

T = "2026-06-01T08:00:00"
TOKEN = "r186-secret-token-0123456789"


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


def _tags(store, session_id):
    row = _rows(
        store, "SELECT tags FROM sessions WHERE id = ?", (session_id,)
    )[0]
    return json.loads(row["tags"] or "[]")


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False)
    store = SessionStore(str(tmp_path / "round186.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "孕早期出血不多会不会是宫外孕",
        "不规则阴道出血会不会是宫外孕",
        "阴道出血不止会不会是宫外孕",
        "无痛性阴道出血会不会是宫外孕",
        "产后出血不止会不会是宫外孕",
        "出血量不多会不会是宫外孕",
        "我老婆孕早期出血不多会不会是宫外孕",
    ],
)
def test_worry_prefix_degree_modifier_keeps_obstetric_bleeding(text):
    # 第186轮 [1]：前缀里的「不多/不止/不规则/无痛性」不是对症状的
    # 否定，孕产期出血担忧问句不能被整句丢弃
    assert patient_complaint_text(text) != "", text
    assert "孕产期出血" in _matches(text), text


def test_worry_prefix_real_negation_still_dropped():
    # 第185轮复核 [5] 契约保持：真否定的症状前缀仍按科普丢弃
    assert patient_complaint_text("嘴角没歪会不会是脑出血") == ""


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text,label",
    [
        ("没有意识会不会是脑出血", "颅内出血"),
        ("无意识会不会是脑出血", "颅内出血"),
        ("说不出话会不会是脑出血", "颅内出血"),
        ("无法呼吸会不会是脑出血", "颅内出血"),
        ("没有反应会不会是脑出血", "颅内出血"),
        ("不能呼吸会不会是脑出血", "颅内出血"),
        ("呼吸不了会不会是脑出血", "颅内出血"),
        ("不能说话会不会是脑出血", "颅内出血"),
        ("无法走路会不会是脑出血", "颅内出血"),
        ("没有知觉会不会是脑出血", "颅内出血"),
    ],
)
def test_worry_prefix_positive_negator_symptom_not_dropped(text, label):
    # 第186轮 [11]：含否定字面的阳性急症短语不是「被否认的症状」，
    # 真实急症主诉不能被当科普丢弃
    assert patient_complaint_text(text) != "", text
    assert label in _matches(text), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "刚做完人流，阴道出血",
        "昨天做了人流，今天阴道出血",
        "药流不干净，阴道出血",
        "人流不全，阴道出血",
        "清宫术后出血",
        "人流术后阴道出血",
    ],
)
def test_post_abortion_phrase_orders_report_pregnancy_bleeding(text):
    # 第186轮 [2]：动词在前的流产手术语序与「人流后/药流后」同口径
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "人流后一年，阴道出血",
        "去年做了人流，今天阴道出血",
        "两年前人流后，现在阴道出血",
    ],
)
def test_post_abortion_past_years_still_excluded(text):
    # 一年以上的既往流产手术不属于当前妊娠语境
    assert "孕产期出血" not in _matches(text), text


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "word",
    ["昨晚", "今天早上", "刚才", "刚刚", "今晨", "昨天晚上", "今天上午"],
)
def test_recent_restart_time_words_anticoagulant_head_trauma(word):
    # 第186轮 [3]：近期重启用药时间词补全，抗凝+头外伤不能漏报
    text = f"华法林停了两年，{word}吃了一片，今天头撞到门框"
    matches = detect_red_flags(text, {}).get("matches") or []
    assert "抗凝治疗期间头部外伤" in matches, (word, matches)


@pytest.mark.parametrize(
    "word",
    ["昨晚", "今天早上", "刚才", "今晚刚"],
)
def test_recent_restart_time_words_warfarin_nsaid(word):
    # 第186轮 [3]：medication_safety 同词表同步
    text = f"华法林停了两年，{word}吃了一片，牙疼能吃布洛芬吗"
    assert "华法林与非甾体抗炎药" in _alerts(text), word


def test_recent_restart_time_word_food_object_not_restart():
    # 非药物宾语仍不能把停药复活
    text = "华法林停了两年，刚才吃了一顿火锅，牙疼能吃布洛芬吗"
    assert _alerts(text) == []


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "华法林还没换成氯吡格雷，能吃布洛芬吗",
        "华法林没有换成氯吡格雷，能吃布洛芬吗",
        "华法林换成氯吡格雷行不行，能吃布洛芬吗",
        "华法林换成氯吡格雷好不好，能吃布洛芬吗",
        "华法林换成氯吡格雷但还没换，能吃布洛芬吗",
        "I haven't switched from warfarin to clopidogrel, "
        "can I take ibuprofen?",
        "Should I switch from warfarin to clopidogrel, "
        "can I take ibuprofen?",
    ],
)
def test_switch_negation_and_question_keeps_current_drug(text):
    # 第186轮 [12]：换药否定/疑问句仍在服用原药，不能漏报相互作用
    assert "华法林与非甾体抗炎药" in _alerts(text), text


@pytest.mark.parametrize(
    "text",
    [
        "华法林两年前就改成氯吡格雷了，能吃布洛芬吗",
        "I switched from warfarin to clopidogrel, can I take ibuprofen?",
    ],
)
def test_confirmed_switch_still_drops_old_drug(text):
    assert not any("华法林" in title for title in _alerts(text)), text


# ---------------------------------------------------------------- [22]
@pytest.mark.parametrize(
    "text,titles",
    [
        (
            "My father takes warfarin and I'm worried about my warfarin "
            "dose, can I take ibuprofen?",
            ["华法林与非甾体抗炎药"],
        ),
        (
            "My mother takes aspirin and I'm worried about my own warfarin, "
            "can I take ibuprofen?",
            ["华法林与非甾体抗炎药", "重复使用非甾体抗炎药"],
        ),
    ],
)
def test_english_worried_about_self_keeps_patient_drug(text, titles):
    # 第186轮 [22]：I'm worried about 自己的药是患者本人语境，不能
    # 被当作家属发问框架整句丢弃
    alerts = _alerts(text)
    for title in titles:
        assert title in alerts, (text, alerts)


def test_english_worried_about_family_still_family_question():
    # 家属宾语仍是家属发问框架，不归到患者本人
    text = (
        "My father takes warfarin and I'm worried about his warfarin, "
        "can he take ibuprofen?"
    )
    assert _alerts(text) == []


# ---------------------------------------------------------------- [4]
def test_same_second_export_archive_isolation(tmp_path):
    # 第186轮 [4]：同秒创建并导出的旧备份在删除重建后仍归档隔离
    st = _store(tmp_path, "r4")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {"age": "70"})
        st.add_condition("妈妈", "旧患者病")
        backup = st.export_data()
        assert backup["exported_at"] == backup["profiles"][0]["created_at"]
        st._now = lambda: "2026-01-03T08:00:00"
        st.delete_profile("妈妈")
        st._now = lambda: "2026-01-04T08:00:00"
        st.save_profile("妈妈", {"age": "20"})
        st.import_data(backup)
        conds = _rows(st, "SELECT profile, name FROM conditions")
        assert [(c["profile"], c["name"]) for c in conds] == [
            ("妈妈（已删除）", "旧患者病")
        ]
        assert st.list_conditions("妈妈", True, None, 100) == []
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_data_only_profile_backup_archived_after_rebuild(tmp_path):
    # 第186轮 [10]：data-only 档案（备份无 profiles 行）的旧记录同样
    # 不能并入重建的同名档案
    st = _store(tmp_path, "r10")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.add_metric("小明", "bp", 150, 95, measured_at="2026-01-01T07:00")
        st._now = lambda: "2026-01-02T08:00:00"
        backup = st.export_data()
        assert backup["profiles"] == []
        st._now = lambda: "2026-01-03T08:00:00"
        st.save_profile("小明", {"age": "70"})
        st._now = lambda: "2026-01-04T08:00:00"
        st.delete_profile("小明")
        st._now = lambda: "2026-01-05T08:00:00"
        st.save_profile("小明", {"age": "20"})
        result = st.import_data(backup)
        assert result.get("metrics", 0) == 0
        metrics = _rows(st, "SELECT profile FROM health_metrics")
        assert [m["profile"] for m in metrics] == ["小明（已删除）"]
        assert st.list_metrics("小明") == []
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_same_second_export_then_rename_follows_rename(tmp_path):
    # 第186轮 [14]：同秒创建并导出的备份在改名后恢复应跟随新名，
    # 不能复活旧档案名并复制记录
    st = _store(tmp_path, "r14")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {"age": "70"})
        st.add_condition("妈妈", "旧患者病")
        backup = st.export_data()
        assert backup["exported_at"] == backup["profiles"][0]["created_at"]
        st._now = lambda: "2026-01-02T10:00:00"
        st.rename_profile("妈妈", "母亲")
        st.import_data(backup)
        assert [p["name"] for p in st.list_profiles()] == ["母亲"]
        conds = _rows(st, "SELECT profile, name FROM conditions")
        assert [(c["profile"], c["name"]) for c in conds] == [
            ("母亲", "旧患者病")
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- [13][23]
def test_multi_generation_rebuild_restores_into_own_archive_bucket(tmp_path):
    # 第186轮 [13][23]：同一档案名多次删除重建后，旧代备份映射回备份
    # 所属那一代的归档桶（首次删除后），不混入最新归档桶且保持幂等
    st = _store(tmp_path, "r13")
    try:
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {"age": "70"})
        st.add_condition("妈妈", "旧患者病")
        st.add_reminder("old-mama", "2026-12-08", profile="妈妈")
        st._now = lambda: "2026-01-02T08:00:00"
        backup1 = st.export_data()
        st._now = lambda: "2026-01-03T08:00:00"
        st.delete_profile("妈妈")
        st._now = lambda: "2026-01-04T08:00:00"
        st.save_profile("妈妈", {"age": "60"})
        st.add_condition("妈妈", "第二代病")
        st.add_reminder("new-mama", "2026-12-09", profile="妈妈")
        st._now = lambda: "2026-01-05T08:00:00"
        st.delete_profile("妈妈")
        st._now = lambda: "2026-01-06T08:00:00"
        st.save_profile("妈妈", {"age": "30"})
        st.add_condition("妈妈", "第三代病")
        for _ in range(2):
            result = st.import_data(backup1)
            assert result.get("conditions", 0) == 0
            assert result.get("reminders", 0) == 0
        conds = sorted(
            (c["profile"], c["name"])
            for c in _rows(st, "SELECT profile, name FROM conditions")
        )
        assert conds == [
            ("妈妈", "第三代病"),
            ("妈妈（已删除 2）", "第二代病"),
            ("妈妈（已删除）", "旧患者病"),
        ]
        rems = sorted(
            (r["profile"], r["title"])
            for r in _rows(st, "SELECT profile, title FROM reminders")
        )
        assert rems == [
            ("妈妈（已删除 2）", "new-mama"),
            ("妈妈（已删除）", "old-mama"),
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def _no_id_reminder(title):
    return {
        "title": title,
        "due_at": "2026-12-08T09:00",
        "profile": "A",
        "note": "n1",
        "advance_days": 0,
        "repeat_days": 0,
        "repeat_until": "",
        "done": 0,
        "session_id": "",
        "created_at": "2026-01-01T08:00:00",
        "updated_at": "2026-01-01T08:00:00",
    }


@pytest.mark.parametrize("order", [("X", "Y"), ("Y", "X")])
def test_no_id_same_second_twins_delete_one_edit_one(tmp_path, order):
    # 第186轮 [5]：无 id 同秒孪生删一改一后重导，被删记录必须补回，
    # 编辑后的存活行保留，结果与备份顺序无关且后续导入幂等
    first, second = order
    st = _store(tmp_path, f"r5-{first}{second}")
    try:
        backup = {
            "exported_at": "2026-01-02T00:00:00",
            "reminders": [
                _no_id_reminder(first), _no_id_reminder(second)
            ],
        }
        st.import_data(backup)
        rows = _rows(st, "SELECT id, title FROM reminders ORDER BY id")
        doomed_id, edited_id = rows[0]["id"], rows[1]["id"]
        st._conn.execute("DELETE FROM reminders WHERE id = ?", (doomed_id,))
        st._conn.execute(
            "UPDATE reminders SET title = 'Z',"
            " updated_at = '2026-01-03T00:00:00' WHERE id = ?",
            (edited_id,),
        )
        st._conn.commit()
        result = st.import_data(backup)
        assert result.get("reminders") == 1
        titles = sorted(
            r["title"]
            for r in _rows(st, "SELECT title FROM reminders")
        )
        assert titles == sorted([first, "Z"])
        again = st.import_data(backup)
        assert again.get("reminders", 0) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
def test_deleted_profile_session_continued_counts_for_unassigned(tmp_path):
    # 第186轮 [7]：已删档解绑的会话继续提问时新问答不能继承删除标记
    # 而从未指定/家庭统计消失
    st = _store(tmp_path, "r7")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("小明", {"age": "5"})
        st.save_exchange(
            "s1", "头晕", "风险等级：低危。建议观察。", profile="小明"
        )
        st.delete_profile("小明")
        assert st.recorded_days("", 3650) == []
        st._now = lambda: "2026-06-02T08:00:00"
        st.save_exchange("s1", "今天新胸痛", "风险等级：高危", profile="")
        row = _rows(
            st, "SELECT profile, tags FROM sessions WHERE id = 's1'"
        )[0]
        assert row["profile"] == ""
        tags = json.loads(row["tags"])
        assert "__deleted_profile__" in tags
        assert "__deleted_live__" in tags
        assert "2026-06-02" in st.recorded_days("", 3650)
        risk = st.recent_risk_answers("2026-01-01")
        assert any("风险等级：高危" in r["content"] for r in risk), risk
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_deleted_profile_session_cannot_rebind_rebuilt_profile(
    tmp_path, monkeypatch
):
    # 第186轮 [9]：已删档解绑的旧会话不能被同名重建档案重新认领
    st = _store(tmp_path, "r9")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "70"})
        st.save_exchange("S-old", "旧问题", "旧答复", profile="妈妈")
        st._now = lambda: "2026-06-02T08:00:00"
        st.delete_profile("妈妈")
        st._now = lambda: "2026-06-03T08:00:00"
        st.save_profile("妈妈", {"age": "20"})
        assert st.set_session_profile("S-old", "妈妈") is False
        st._now = lambda: "2026-06-04T08:00:00"
        st.save_exchange("S-old", "继续问", "答复", profile="妈妈")
        row = _rows(
            st, "SELECT profile, tags FROM sessions WHERE id = 'S-old'"
        )[0]
        assert row["profile"] == ""
        tags = json.loads(row["tags"])
        assert "__deleted_profile__" in tags
        monkeypatch.setattr(memory, "get_session_store", lambda: st)
        claimed = asyncio.run(
            api_server._resolve_memory_profile("S-old", "妈妈")
        )
        assert claimed == ""
    finally:
        st.close()


# ---------------------------------------------------------------- [16]
def test_detached_followup_reminder_note_with_due_date_writes_tombstone(
    tmp_path
):
    # 第186轮 [16]：备注改成含到期日（计划日前一天）的无关日期后删除，
    # 仍按当前计划写墓碑，安排复诊/改期不能复活已删提醒
    st = _store(tmp_path, "r16")
    try:
        today = datetime.now().date()
        plan = (today + timedelta(days=10)).isoformat()
        due = (today + timedelta(days=9)).isoformat()
        st.save_profile("妈妈", {"age": "60"})
        visit = st.add_visit_record(
            "妈妈", visit_date=today.isoformat(), diagnosis="高血压",
            next_followup_date=plan,
        )
        vid = visit["id"]
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=f"{plan}T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=vid,
        )
        aid = appt["id"]
        reminder = st.add_reminder(
            "复查", due, note=f"复诊 {plan} 内科",
            profile="妈妈", appointment_id=0,
        )
        rid = reminder["id"]
        assert st.set_visit_followup_links(vid, 0, rid) is True
        st.update_reminder(rid, note=f"带 {due} 的化验单")
        assert st.delete_reminder(rid) is True
        assert str(st.get_app_state(f"reminder_deleted_{aid}") or "")
        assert str(st.get_app_state(f"reminder_deleted_plan_{aid}") or "") == plan
    finally:
        st.close()


# ---------------------------------------------------------------- [17]
def test_forwarded_param_split_respects_quotes():
    # 第186轮 [17]：quoted-string 内的 ;for= 不是真实参数
    assert api_server._forwarded_for_values(
        'by="x;for=127.0.0.1;z"; for=203.0.113.9'
    ) == ["203.0.113.9"]
    assert api_server._parse_forwarded_header(
        'by="x;for=127.0.0.1;z"; for=203.0.113.9'
    ) == "203.0.113.9"
    assert api_server._forwarded_for_values(
        'by="x;for=198.51.100.7;z"; for=203.0.113.9'
    ) == ["203.0.113.9"]
    # quoted-pair 转义的引号不结束引号状态
    assert api_server._forwarded_for_values(
        'by="a\\";for=9.9.9.9"; for=5.6.7.8'
    ) == ["5.6.7.8"]
    # 引号未闭合 fail closed
    assert api_server._forwarded_for_values(
        'by="unterminated; for=1.2.3.4'
    ) == []


# ---------------------------------------------------------------- [18]
def test_health_streak_family_is_per_member(client_and_store):
    # 第186轮 [18]：健康连续天数不传 profile 时按成员分别计算取最长，
    # 不再把全家的记录日期并集当成同一个人的连续天数
    client, store = client_and_store
    today = datetime.now().date()
    yesterday = (today - timedelta(days=1)).isoformat()
    store.save_profile("妈妈", {})
    store.save_profile("爸爸", {})
    store.add_metric("妈妈", "weight", 60, measured_at=f"{yesterday}T08:00")
    store.add_metric(
        "爸爸", "weight", 70, measured_at=f"{today.isoformat()}T08:00"
    )
    data = client.get("/api/health/streak").json()
    assert data["current"] == 1, data
    assert data["best"] == 1, data
    assert data["member"] in ("妈妈", "爸爸"), data
    assert set(data["by_member"]) == {"妈妈", "爸爸"}, data
    mom = client.get(
        "/api/health/streak", params={"profile": "妈妈"}
    ).json()
    assert mom["current"] == 1 and "by_member" not in mom


# ---------------------------------------------------------------- [19]
def test_deleted_profile_stats_excluded_in_all_profile_views(tmp_path):
    # 第186轮 [19]：删档解绑会话在全部视野（profile=None）同样排除，
    # 内部标记不再出现在标签列表
    st = _store(tmp_path, "r19")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.save_exchange(
            "s_mom", "胸痛", "风险等级：高危",
            metadata={
                "triage": {"level": "emergency", "matches": ["胸痛"]},
                "medication_safety": {
                    "alerts": [{"title": "华法林与非甾体抗炎药"}]
                },
                "usage": {"total_tokens": 100},
                "feedback": {"rating": -1, "comment": "妈妈私密反馈"},
            },
            profile="妈妈",
        )
        st.set_tags("s_mom", ["复诊"])
        st.delete_profile("妈妈")
        quality = st.quality_insights(30)
        assert quality["sessions"] == 0, quality
        assert quality["emergency"] == 0
        assert quality["medication_alerts"] == 0
        assert quality["feedback_total"] == 0
        assert st.recent_feedback(10) == []
        usage = st.daily_usage(30)
        assert usage["totals"]["turns"] == 0, usage
        assert usage["totals"]["usage"]["total_tokens"] == 0, usage
        assert st.list_tags() == []
    finally:
        st.close()


# ---------------------------------------------------------------- [21]
def test_care_item_profile_change_migrates_done_reminder(tmp_path):
    # 第186轮 [21]：复查计划改档案时已完成复查提醒随档迁移（只迁移
    # 档案，不留在旧成员导出/统计中）
    st = _store(tmp_path, "r21")
    try:
        due = (datetime.now().date() + timedelta(days=10)).isoformat()
        st.save_profile("妈妈", {"age": "50"})
        st.save_profile("爸爸", {"age": "52"})
        care = st.add_care_item(
            "妈妈", "乳腺超声", interval_days=365, next_due_at=due
        )
        rem = st.add_reminder(
            "复查：乳腺超声", due, note=f"下次复查 {due}", profile="妈妈"
        )
        assert st.complete_reminder(rem["id"]) is True
        updated = st.update_care_item(
            care["id"], "爸爸", "乳腺超声", interval_days=365,
            next_due_at=due,
        )
        assert updated["profile"] == "爸爸"
        assert st.list_reminders(True, "妈妈") == []
        dad_done = st.list_reminders(True, "爸爸")
        assert any(r["id"] == rem["id"] and r["done"] for r in dad_done)
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
def test_endpoint_rotation_budget_counts_every_request(monkeypatch):
    # 第186轮 [6]：聚合预算按请求记账——10 个地址各用满 5 次额度
    # 不再放大到 50 次；diagnose limit=5 → 预算 10 个请求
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
        client=("127.0.0.1", 53004),
    )
    try:
        codes = []
        for offset in range(10):
            xff = f"198.51.100.{1 + offset}"
            for _ in range(5):
                codes.append(client.get(
                    "/api/diagnose/llm",
                    headers={
                        "X-Medix-Token": TOKEN,
                        "X-Forwarded-For": xff,
                    },
                ).status_code)
        assert 429 not in codes[:10], codes
        assert all(code == 429 for code in codes[10:]), codes
    finally:
        api_server.diagnose_limiter = old_limiter
        api_server._known_token_proofs.clear()


# ---------------------------------------------------------------- [8]
def test_web_cleared_launch_action_settles_pending_launch():
    # 第186轮 [8]：action 被手动新建/ensureSession 清除后，启动快捷
    # 方式的等待者必须落定，不能永久挂起导致之后提交每次等 8 秒失败
    source = (api_server.Path(__file__).resolve().parent.parent
              / "web" / "app.js").read_text(encoding="utf-8")
    start = source.index("function clearLaunchActionParam()")
    block = source[start:start + 900]
    assert "pendingLaunchNewSession && !launchNewSessionSettled" in block
    assert "resolveLaunchNewSession(Boolean(sessionId))" in block
    handler = source[source.index("async function handleLaunchAction()"):]
    handler_head = handler[:600]
    assert "if (!action) {" in handler_head
    assert "resolveLaunchNewSession" in handler_head


# ---------------------------------------------------------------- [20]
def test_web_deeplink_unrendered_draft_marked_unassigned():
    # 第186轮 [20]：深链会话恢复渲染完成前键入的草稿按未归属处理
    source = (api_server.Path(__file__).resolve().parent.parent
              / "web" / "app.js").read_text(encoding="utf-8")
    start = source.index("function adoptedSessionUnrenderedDraft()")
    func = source[start:start + 1400]
    assert "safeSessionGet(ADOPTED_SESSION_KEY) === ownerSnapshot" in func
    assert "renderedSessionId !== ownerSnapshot" in func
    assert "initialSessionFromUrl" in func
    assert "deepLinkedSession" in func


# ================================================================ 复核回归
# 以下为第186轮复核工作流（4 视角 finder + 对抗验证）确认的回归用例

# ---------------------------------------------------------------- 复核 [1]
@pytest.mark.parametrize(
    "text",
    [
        "没有阴道出血会不会是宫外孕",
        "没有阴道流血会不会是宫外孕",
        "没有下体出血会不会是宫外孕",
        "没有产后出血会不会是宫外孕",
        "没有孕早期出血会不会是宫外孕",
    ],
)
def test_review_negated_obstetric_bleeding_not_worry_subject(text):
    # 复核 [1]：明确否认的产科出血不是症状主语，按否定前缀科普丢弃
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


# ---------------------------------------------------------------- 复核 [2]
@pytest.mark.parametrize(
    "text",
    [
        "昨晚吃了一片布洛芬",
        "昨晚吃了一片钙片",
        "昨晚吃了火锅",
        "刚才吃了一块蛋糕",
        "刚刚吃了一片布洛芬",
        "今晚吃了一片布洛芬",
    ],
)
def test_review_new_time_words_other_object_not_restart(text):
    # 复核 [2]：新时间词命中的他药/食物宾语不能复活已停华法林
    full = f"华法林停了两年，{text}，今天头撞到门框"
    matches = detect_red_flags(full, {}).get("matches") or []
    assert "抗凝治疗期间头部外伤" not in matches, (text, matches)


def test_review_new_time_words_self_object_still_restart():
    full = "华法林停了两年，昨晚吃了一片，今天头撞到门框"
    matches = detect_red_flags(full, {}).get("matches") or []
    assert "抗凝治疗期间头部外伤" in matches, matches


def test_review_med_safety_food_tail_after_chi_le_not_restart():
    # 复核 [2]：medication_safety 吃了饭 食物单字宾语不是本药续用
    text = "华法林停了两年，刚才吃了饭，牙疼能吃布洛芬吗"
    assert _alerts(text) == []


# ---------------------------------------------------------------- 复核 [3]
@pytest.mark.parametrize(
    "text",
    [
        "没有呼吸急促会不会是脑出血",
        "没有心跳加快会不会是脑出血",
        "没有反应迟钝会不会是脑出血",
        "没有知觉减退会不会是脑出血",
        "没有脉搏细弱会不会是脑出血",
    ],
)
def test_review_negated_symptom_with_continuation_dropped(text):
    # 复核 [3]：没有呼吸急促/没有心跳加快是真否定，不能剥成阳性短语
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


# ---------------------------------------------------------------- 复核 [4]
def test_review_internal_tags_survive_max_user_tags(tmp_path):
    # 复核 [4]：内部删档标记不占用户标签配额，4-5 个用户标签的会话
    # 上改绑守卫与活跃标记同样生效
    st = _store(tmp_path, "rv4")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {"age": "70"})
        st.save_exchange("S-old", "旧问题", "旧答复", profile="妈妈")
        st.set_tags("S-old", ["a", "b", "c", "d", "e"])
        st.delete_profile("妈妈")
        assert "__deleted_profile__" in st.get_session_tags("S-old")
        st._now = lambda: "2026-06-02T08:00:00"
        st.save_profile("妈妈", {"age": "20"})
        assert st.set_session_profile("S-old", "妈妈") is False
        st.save_exchange("S4", "旧问题", "旧答复", profile="妈妈")
        st.set_tags("S4", ["a", "b", "c", "d"])
        st.delete_profile("妈妈")
        st._now = lambda: "2026-06-03T08:00:00"
        st.save_exchange("S4", "今天新胸痛", "风险等级：高危", profile="")
        tags = st.get_session_tags("S4")
        assert "__deleted_live__" in tags, tags
        assert "2026-06-03" in st.recorded_days("", 3650)
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [6]
def test_review_continued_deleted_session_only_counts_new_messages(tmp_path):
    # 复核 [6]：删档后继续提问的会话只纳入删除后的消息/元数据，
    # 已删档案时期的历史急症/反馈/用量不再重新计入未指定统计
    st = _store(tmp_path, "rv6")
    try:
        today = datetime.now().date()
        day1 = f"{(today - timedelta(days=2)).isoformat()}T08:00:00"
        day2 = f"{(today - timedelta(days=1)).isoformat()}T08:00:00"
        st._now = lambda: day1
        st.save_profile("妈妈", {"age": "50"})
        st.save_exchange(
            "s_mom", "胸痛", "风险等级：高危",
            metadata={
                "triage": {"level": "emergency", "matches": ["胸痛"]},
                "medication_safety": {
                    "alerts": [{"title": "华法林与非甾体抗炎药"}]
                },
                "usage": {"total_tokens": 100},
                "feedback": {"rating": -1, "comment": "妈妈私密反馈"},
            },
            profile="妈妈",
        )
        st.delete_profile("妈妈")
        assert st.quality_insights(30)["sessions"] == 0
        st._now = lambda: day2
        st.save_exchange("s_mom", "今天有点头晕", "风险等级：低危", profile="")
        quality = st.quality_insights(30)
        assert quality["sessions"] == 1, quality
        assert quality["turns"] == 1, quality
        assert quality["emergency"] == 0, quality
        assert quality["medication_alerts"] == 0, quality
        assert quality["feedback_total"] == 0, quality
        assert st.recent_feedback(10) == []
        risk = st.recent_risk_answers(
            (today - timedelta(days=30)).isoformat()
        )
        contents = [r["content"] for r in risk]
        assert any("低危" in c for c in contents), contents
        assert not any("高危" in c for c in contents), contents
        usage = st.daily_usage(30)
        assert usage["totals"]["turns"] == 1, usage
        assert usage["totals"]["usage"]["total_tokens"] == 0, usage
        days = st.recorded_days("", 3650)
        assert day2[:10] in days
        assert day1[:10] not in days
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [7]
def test_review_same_second_prior_tombstone_not_selected_as_era(tmp_path):
    # 复核 [7]：同秒删除旧代+重建+导出，后续再删重建，旧备份应映射到
    # 快照那一代对应的归档桶（（已删除 2）），而不是上一代同秒墓碑
    st = _store(tmp_path, "rv7")
    try:
        st._now = lambda: "2026-01-01T07:00:00"
        st.save_profile("妈妈", {"age": "50"})
        st.add_condition("妈妈", "gen1病")
        st._now = lambda: "2026-01-01T08:00:00"
        st.delete_profile("妈妈")
        st.save_profile("妈妈", {"age": "60"})
        st.add_condition("妈妈", "gen2病")
        backup = st.export_data()
        st._now = lambda: "2026-01-03T08:00:00"
        st.delete_profile("妈妈")
        st._now = lambda: "2026-01-04T08:00:00"
        st.save_profile("妈妈", {"age": "30"})
        st.add_condition("妈妈", "gen3病")
        st.import_data(backup)
        conds = sorted(
            (c["profile"], c["name"])
            for c in _rows(st, "SELECT profile, name FROM conditions")
        )
        assert conds == [
            ("妈妈", "gen3病"),
            ("妈妈（已删除 2）", "gen2病"),
            ("妈妈（已删除）", "gen1病"),
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [8]
def test_review_starters_do_not_block_deep_link_restore(tmp_path):
    # 复核 [8]：常用主诉守卫不拦截深链会话，交给 send() 的补恢复重试
    source = (api_server.Path(__file__).resolve().parent.parent
              / "web" / "app.js").read_text(encoding="utf-8")
    start = source.index("els.starters.addEventListener('click'")
    block = source[start:start + 900]
    # 第195轮复核 [10]：改用共享判定，未消费深链丢失 ?session= 后同样放行
    assert "!isUnrenderedDeepLink()" in block


# ---------------------------------------------------------------- 复核 [9]
def test_review_empty_deeplink_clears_unassigned_draft_sentinel():
    # 复核 [9]：未绑定档案的空深链会话恢复后清除恢复前键入草稿的
    # 未归属哨兵
    source = (api_server.Path(__file__).resolve().parent.parent
              / "web" / "app.js").read_text(encoding="utf-8")
    assert "function clearDeepLinkUnassignedDraft()" in source
    assert "clearDeepLinkUnassignedDraft();" in source
    start = source.index("function clearDeepLinkUnassignedDraft()")
    block = source[start:start + 700]
    assert "UNASSIGNED_DRAFT_PROFILE" in block
    assert "safeSessionSet(DRAFT_PROFILE_KEY, '')" in block


# ---------------------------------------------------------------- 复核 [10]
def test_review_internal_tags_hidden_from_session_api(client_and_store):
    # 复核 [10]：内部删档标记不通过会话接口泄露到历史/标签编辑界面
    client, store = client_and_store
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange("S-old", "旧问题", "旧答复", profile="妈妈")
    store.delete_profile("妈妈")
    store._now = lambda: "2026-06-02T08:00:00"
    store.save_exchange("S-old", "继续问", "答复", profile="")
    assert "__deleted_live__" in store.get_session_tags("S-old")
    data = client.get("/api/sessions", params={"limit": 50}).json()
    item = next(s for s in data["sessions"] if s["id"] == "S-old")
    assert item["tags"] == []
    resp = client.patch(
        "/api/sessions/S-old/tags", json={"tags": ["复诊"]}
    ).json()
    assert resp["tags"] == ["复诊"]
