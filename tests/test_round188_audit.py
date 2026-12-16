# -*- coding: utf-8 -*-
"""第一百八十八轮审查修复的回归测试。"""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import (
    SessionStore,
    parse_frequency_doses_per_day,
)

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
    store = SessionStore(str(tmp_path / "round188.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "context"),
    [
        ("我吃华法林，和儿子玩时头撞到墙", {"age": "40岁"}),
        ("吃华法林，被我妈撞到头", {"age": "40岁"}),
        ("吃华法林，被我妈撞到头", {}),
        ("吃华法林，被我妈撞到头", {"age": "8岁"}),
    ],
)
def test_anticoagulant_head_trauma_with_family_agent_or_companion(
    text, context
):
    # 第188轮 [1]：家属是被撞的施事/陪同者，受伤主体仍是患者本人
    assert "抗凝治疗期间头部外伤" in _matches(text, context), (
        text, context, _matches(text, context),
    )


def test_anticoagulant_head_trauma_family_victim_still_excluded():
    # 第188轮 [1]：施事之前已有家属主体（我爸被我妈撞到）不是患者受伤
    assert "抗凝治疗期间头部外伤" not in _matches(
        "我吃华法林，我爸被我妈撞到头", {"age": "40岁"}
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("没有胸痛、反而呼吸困难", "呼吸困难"),
        ("没有胸痛、同时呼吸困难", "呼吸困难"),
        ("没有发烧、可是胸痛", "胸痛"),
        ("没有发烧、然而胸痛", "胸痛"),
        ("没有胸痛、加上呼吸困难", "呼吸困难"),
        ("没有胸痛、却呼吸困难", "呼吸困难"),
        ("没有发烧、但是胸痛", "胸痛"),
    ],
)
def test_enum_negation_stops_at_turning_connectors(text, label):
    # 第188轮 [2]：反而/同时/可是/然而/加上终止枚举否定
    assert label in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    ["没有发烧、咳嗽、胸痛", "无发热、咳嗽及胸痛"],
)
def test_plain_enum_negation_still_negated(text):
    # 第188轮 [2]：纯枚举否定不受影响
    assert _matches(text) == [], (text, _matches(text))


# ---------------------------------------------------------------- [3][4]
def test_no_id_twin_reminder_edit_move_reimport_no_duplicate(tmp_path):
    # 第188轮 [3]：无 id 同秒同档案孪生改挂并编辑后重导，来源侧车认领
    # 已编辑存活行，不再补插编辑前旧副本
    src = _store(tmp_path, "r188_3src")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_reminder(
            "X", "2026-06-08T09:00:00", profile="M", note="n1"
        )
        src.add_reminder(
            "Y", "2026-06-08T09:00:00", profile="M", note="n2"
        )
        payload = src.export_data()
    finally:
        src.close()
    for item in payload.get("reminders", []):
        item.pop("id", None)
    payload.pop("checksum", None)
    tgt = _store(tmp_path, "r188_3tgt")
    try:
        first = tgt.import_data(payload)
        assert first.get("reminders") == 2, first
        xid = int(
            tgt._conn.execute(
                "SELECT id FROM reminders WHERE title = 'X'"
            ).fetchone()["id"]
        )
        tgt._now = lambda: "2026-01-02T09:00:00"
        tgt.update_reminder(
            xid, title="Z", due_at="2026-06-09T12:00:00", profile="C"
        )
        again = tgt.import_data(payload)
        assert again.get("reminders") in (0, None), again
        rows = tgt._conn.execute(
            "SELECT title, profile FROM reminders ORDER BY id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("Z", "C"), ("Y", "M")]
        third = tgt.import_data(payload)
        assert third.get("reminders") in (0, None), third
    finally:
        tgt.close()


def test_positive_id_twin_reminder_edit_move_reimport_no_duplicate(
    tmp_path,
):
    # 第188轮 [4]：同秒跨档案正主键孪生改挂并编辑后重导旧备份，
    # 行级来源侧车（正主键）认领已编辑存活行
    src = _store(tmp_path, "r188_4src")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_reminder(
            "X", "2026-06-08T09:00:00", profile="A", note="n1"
        )
        src.add_reminder(
            "Y", "2026-06-08T10:00:00", profile="B", note="n2"
        )
        payload = src.export_data()
    finally:
        src.close()
    payload.pop("checksum", None)
    tgt = _store(tmp_path, "r188_4tgt")
    try:
        first = tgt.import_data(payload)
        assert first.get("reminders") == 2, first
        tgt._now = lambda: "2026-01-02T09:00:00"
        tgt.update_reminder(
            2, title="Z", due_at="2026-06-08T11:00:00",
            profile="C", note="nz",
        )
        again = tgt.import_data(payload)
        assert again.get("reminders") in (0, None), again
        rows = tgt._conn.execute(
            "SELECT title, profile FROM reminders ORDER BY id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("X", "A"), ("Z", "C")]
    finally:
        tgt.close()


# ---------------------------------------------------------------- [5][15]
def test_deep_link_conflict_keeps_unassigned_draft_sentinel():
    # 第188轮 [5]：空深链冲突分支（待重置）不能清掉未归属草稿哨兵
    source = _app_js()
    start = source.index("async function restoreCurrentSession(")
    block = source[start:start + 8000]
    assert (
        "if (deepLinkReady && !String(data.profile || '').trim()) {"
        in block
    )
    assert "clearDeepLinkUnassignedDraft();" in block


def test_abort_reconcile_generation_guard():
    # 第188轮 [15]：停止对账/重连恢复校验发送代际，旧快照不覆盖新答复
    source = _app_js()
    assert "let currentSendGeneration = 0;" in source
    send_start = source.index("async function send(")
    increment_pos = source.index(
        "currentSendGeneration += 1;", send_start
    )
    busy_pos = source.index("  busy = true;", send_start)
    # 复核 [9]：只在真正发起会诊（busy=true 之前）时推进代际，
    # 被拒绝/早退的提交不得误杀停止/失败对账的自动恢复
    assert send_start < increment_pos < busy_pos
    assert increment_pos - send_start > 400
    reconcile_start = source.index("function scheduleAbortReconcile(")
    reconcile_block = source[reconcile_start:reconcile_start + 1300]
    assert "const reconcileGeneration = currentSendGeneration;" in (
        reconcile_block
    )
    assert reconcile_block.count("reconcileGeneration") >= 3
    restore_start = source.index("async function restoreCurrentSession(")
    restore_block = source[restore_start:restore_start + 6000]
    assert "restoreGeneration !== currentSendGeneration" in restore_block


# ---------------------------------------------------------------- [7][12][16]
@pytest.mark.parametrize("kind", ["condition", "metric", "medication"])
def test_foreign_tombstone_skips_live_data_only_health_profile(
    tmp_path, kind
):
    # 第188轮 [7][12][16]：仅有健康记录的本地 data-only 档案仍是存活，
    # 外来删除墓碑不能把它判为已删除
    remote = _store(tmp_path, f"r188_7r_{kind}")
    try:
        remote._now = lambda: "2026-06-01T08:00:00"
        remote.save_profile("妈妈", {"age": "60"})
        remote.delete_profile("妈妈")
        payload = remote.export_data()
    finally:
        remote.close()
    local = _store(tmp_path, f"r188_7l_{kind}")
    try:
        if kind == "condition":
            local.add_condition("妈妈", "高血压")
        elif kind == "metric":
            local.add_metric("妈妈", "bp", 120, 80)
        else:
            local.add_medication("妈妈", "氨氯地平", "5mg", "每日一次")
        local.import_data(payload)
        assert local.profile_tombstone_exists("妈妈") is False
        assert local.rename_profile("妈妈", "母亲") == "母亲"
    finally:
        local.close()


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "宝宝两岁还不能说话正常吗",
        "吃布洛芬没有反应",
        "宝宝喝美林没有反应，烧还没退",
        "对青霉素没有反应",
        "我给他发消息，他没回应",
        "他没回应我消息",
    ],
)
def test_acute_negator_daily_and_treatment_context_not_emergency(text):
    # 第188轮 [8]：发育语境/具体药疗效/整句通讯语境不误报急症
    assert _matches(text) == [], (text, _matches(text))


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("叫他没有反应", "意识改变"),
        ("患者不能说话", "言语不清"),
        ("孩子突然不能说话", "言语不清"),
        ("我爸突然说不出话", "言语不清"),
        # 第188轮复核 [1][2][3][4]：外伤/异物后不能说话、呼救电话、
        # CPR 后无反应、倒地无回应仍是急症
        ("我爸摔倒后没回应，我打电话叫了救护车", "意识改变"),
        ("做CPR后没有反应", "意识改变"),
        ("我给他发消息，他倒在地上没有回应", "意识改变"),
        ("我打电话叫他，他没回应", "意识改变"),
        ("宝宝两岁从床上摔下来后不能说话", "言语不清"),
        ("孩子两岁吞了硬币后不能说话", "言语不清"),
        ("宝宝两岁，我现在不能说话了", "言语不清"),
    ],
)
def test_acute_negator_true_emergencies_still_detected(text, label):
    # 第188轮 [8]：真实急症语义仍触发
    assert label in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text",
    [
        "华法林改成氯吡格雷了，但我还没有换，能吃布洛芬吗",
        "华法林换成氯吡格雷，我还没换，能吃布洛芬吗",
    ],
)
def test_switch_negation_allows_subject_pronoun(text):
    # 第188轮 [9]：转折词后允许主语代词插入的否定续句
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_switch_without_dose_change_still_switched():
    # 第188轮 [9]：没有改变剂量仍是已换药，不误报
    assert "华法林与非甾体抗炎药" not in _alerts(
        "华法林改成氯吡格雷了，但没有改变剂量，能吃布洛芬吗"
    )


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    "text",
    [
        "我想停止服用华法林，能吃布洛芬吗",
        "我打算停止服用华法林，能吃布洛芬吗",
    ],
)
def test_intent_stop_with_stop_taking_keeps_warfarin(text):
    # 第188轮 [10]：停止服用是意向动词，不能按已停药处理
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_stopped_taking_long_ago_still_stopped():
    assert "华法林与非甾体抗炎药" not in _alerts(
        "华法林停止服用半年了，能吃布洛芬吗"
    )


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "麻烦问下什么是咯血",
        "请问下什么是咯血",
        "请问下什么是脑出血",
        "想问下什么是胸痛",
        "咨询下什么是胸痛",
        "想知道什么是咯血",
        "请告诉我什么是咯血",
    ],
)
def test_polite_definition_question_prefixes(text):
    # 第188轮 [11]：礼貌前缀+定义问句不是患者主诉，不触发急症
    assert patient_complaint_text(text) == ""
    assert _matches(text) == []


# ---------------------------------------------------------------- [13]
def test_imported_reminder_tombstone_keeps_live_local_reminder(tmp_path):
    # 第188轮 [13]：本库仍有未完成待办提醒时，外来墓碑不压制它，
    # 取消→恢复预约后仍能重建复诊提醒
    today = datetime.now().date()
    d1 = str(today + timedelta(days=24))
    b = _store(tmp_path, "r188_13b")
    try:
        b._now = lambda: "2026-06-01T08:00:00"
        b.save_profile("妈妈", {"age": "60"})
        appt = b.add_appointment(
            "妈妈", "复诊：高血压", department="心内科",
            doctor="张医生", scheduled_at=f"{d1}T09:00",
            note="由就诊记录 #1 自动创建", owner_visit_id=1,
        )
        visit = b.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=16)),
            diagnosis="高血压", next_followup_date=d1,
        )
        rem = b.add_reminder(
            "复诊：高血压", d1, note=f"复诊 {d1} 心内科 张医生",
            profile="妈妈", appointment_id=appt["id"],
        )
        b._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?,"
            " followup_reminder_id = ? WHERE id = ?",
            (appt["id"], rem["id"], visit["id"]),
        )
        b._conn.commit()
        b1 = b.export_data()
        local = _store(tmp_path, "r188_13l")
        try:
            local._now = lambda: "2026-06-02T08:00:00"
            local.import_data(b1)
            assert len(local.list_reminders(False)) == 1
            b._now = lambda: "2026-06-03T08:00:00"
            b.delete_reminder(rem["id"])
            b2 = b.export_data()
            assert b2.get("reminder_tombstones")
            local._now = lambda: "2026-06-04T08:00:00"
            local.import_data(b2)
            assert local.get_app_state("reminder_deleted_1") in (
                None, ""
            )
            assert len(local.list_reminders(False)) == 1
            local.update_appointment_partial(1, status="cancelled")
            local.update_appointment_partial(1, status="upcoming")
            pending = local.list_reminders(False)
            assert len(pending) == 1, pending
        finally:
            local.close()
    finally:
        b.close()


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("早晚各一次", 2.0),
        ("早中晚各一次", 3.0),
        ("早晚各一片", 2.0),
        ("每日早饭前、晚饭后各一次", 2.0),
        ("早一片晚一片", 2.0),
        ("每日一剂，分早中晚三次服", 3.0),
        ("每日早晚各一次", 2.0),
        ("每日早中晚各2片", 3.0),
        # 第188轮复核 [7][10]：中午参与枚举；独立「晨」归一为早
        ("中午一片、晚上一片", 2.0),
        ("早上、中午、晚上各一次", 3.0),
        ("每日晨晚各一次", 2.0),
        ("每日晨晚各2次", 4.0),
    ],
)
def test_bare_parts_of_day_frequency(text, expected):
    # 第188轮 [14]：不带「每日」前缀的时段枚举同样解析为每日次数
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [18]
@pytest.mark.parametrize(
    "text",
    [
        "I'm worried because my father takes warfarin, "
        "can I take ibuprofen?",
        "I'm worried and my mother takes warfarin, "
        "can I take ibuprofen?",
        "I am worried since my father is on warfarin, "
        "can I take ibuprofen?",
    ],
)
def test_english_worry_reason_clause_family_not_patient(text):
    # 第188轮 [18]：担忧原因/并列从句里的家属用药不算患者本人
    assert _alerts(text) == [], text


def test_english_worry_about_own_still_checked():
    assert "华法林与非甾体抗炎药" in _alerts(
        "I'm worried about my own warfarin dose, can I take ibuprofen?"
    )


@pytest.mark.parametrize(
    "text",
    [
        "I'm worried my warfarin dose is too high because my father "
        "had a bleeding episode, can I take ibuprofen?",
        "I'm worried my warfarin is interacting with something because "
        "my father takes warfarin, can I take ibuprofen?",
    ],
)
def test_english_worry_main_clause_own_med_kept_despite_family_reason(
    text,
):
    # 第188轮复核 [6]：主句提到患者本人用药时，原因从句的家属词
    # 不能把患者分句整句丢弃
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [19]
def test_empty_note_half_linked_delete_aligns_visit_plan_day(tmp_path):
    # 第188轮 [19]：空/无日期备注的半挂接脱钩提醒删除时，
    # 墓碑计划日按就诊当前复诊日对齐，安排复诊不复活已删提醒
    today = datetime.now().date()
    d_old = str(today + timedelta(days=10))
    d_visit = str(today + timedelta(days=30))
    due = str(today + timedelta(days=29))
    st = _store(tmp_path, "r188_19")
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
            (f"{d_old}T09:00",),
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
            (d_visit,),
        )
        st._conn.execute(
            "INSERT INTO reminders(id, title, note, due_at, session_id,"
            " profile, advance_days, repeat_days, repeat_until,"
            " repeats_from, medication_id, vaccination_id,"
            " appointment_id, done, created_at, updated_at)"
            " VALUES (1,'复诊：高血压','手机提醒', ?, '', '妈妈', 0, 0,"
            " '', 0, 0, 0, 0, 0, '2026-06-01T00:00:00',"
            " '2026-06-01T00:00:00')",
            (due,),
        )
        st._conn.commit()
        assert st.delete_reminder(1) is True
        assert st.get_app_state("reminder_deleted_plan_1") == d_visit
        result = api_server._schedule_followup_sync(st, 1)
        assert result.get("reminder_created") is False
        assert st.list_reminders(False) == []
    finally:
        st.close()


# ---------------------------------------------------------------- [20]
def test_weekly_report_and_overview_exclude_pre_resume_logs(
    client_and_store,
):
    # 第188轮 [20]：恢复用药前的旧疗程打卡不计入周报总次数与
    # 家庭总览今日打卡/依从率，统计口径一致
    client, store = client_and_store
    today = datetime.now().date()
    store._now = lambda: f"{(today - timedelta(days=10)).isoformat()}T08:00:00"
    store.save_profile("妈妈", {"age": "60"})
    med = store.add_medication("妈妈", "二甲双胍", "500mg", "每日两次")
    for back in (5, 4, 3):
        store._now = lambda b=back: (
            f"{(today - timedelta(days=b)).isoformat()}T08:00:00"
        )
        store.add_medication_log(
            med["id"],
            taken_at=f"{(today - timedelta(days=back)).isoformat()}T08:00",
        )
    store._now = lambda: (
        f"{(today - timedelta(days=3)).isoformat()}T20:00:00"
    )
    store.update_medication(med["id"], active=False)
    store._now = lambda: (
        f"{(today - timedelta(days=1)).isoformat()}T08:00:00"
    )
    store.update_medication(med["id"], active=True)
    store._now = lambda: f"{today.isoformat()}T08:00:00"
    store.add_medication_log(
        med["id"], taken_at=f"{today.isoformat()}T08:00"
    )
    store._now = lambda: f"{today.isoformat()}T10:00:00"
    weekly = client.get(
        "/api/reports/weekly", params={"profile": "妈妈", "days": 7}
    ).json()
    meds = weekly["medications"]
    assert meds["doses"] == 1, meds
    assert meds["by_medication"][0]["doses"] == 1
    assert meds["adherence"]["taken"] == 1
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    member = next(
        item for item in overview["profiles"] if item["name"] == "妈妈"
    )
    assert member["medications"]["taken_today"] == 1
    assert member["medications"]["adherence"]["taken"] == 1


def test_pre_deletion_usage_does_not_block_foreign_tombstone(tmp_path):
    # 第188轮复核 [5]：删除时间之前的残留用量流水不是本地存活证据，
    # 外来删除墓碑仍可恢复；删除时间之后仍有用量才阻止墓碑
    remote = _store(tmp_path, "r188_5_remote")
    try:
        remote._now = lambda: "2026-06-01T08:00:00"
        remote.save_profile("妈妈", {"age": "60"})
        remote.delete_profile("妈妈")
        payload = remote.export_data()
    finally:
        remote.close()
    local = _store(tmp_path, "r188_5_old_usage")
    try:
        local._now = lambda: "2026-05-01T08:00:00"
        local.record_usage_event("old-session", "妈妈", {"total_tokens": 100})
        local.import_data(payload)
        assert local.profile_tombstone_exists("妈妈") is True
    finally:
        local.close()
    recent = _store(tmp_path, "r188_5_recent_usage")
    try:
        recent._now = lambda: "2026-06-10T08:00:00"
        recent.record_usage_event("new-session", "妈妈", {"total_tokens": 100})
        recent.import_data(payload)
        assert recent.profile_tombstone_exists("妈妈") is False
    finally:
        recent.close()


def test_weekly_report_prev_doses_not_zeroed_by_resumed_at(client_and_store):
    # 第188轮复核 [8]：恢复用药后上一周期打卡数仍按原始日志计数，
    # 不被当前 resumed_at 回溯裁剪
    client, store = client_and_store
    today = datetime.now().date()
    store._now = lambda: (
        f"{(today - timedelta(days=30)).isoformat()}T08:00:00"
    )
    store.save_profile("妈妈", {"age": "60"})
    med = store.add_medication("妈妈", "氨氯地平", "5mg", "每日一次")
    for back in (10, 9, 8):
        store._now = lambda b=back: (
            f"{(today - timedelta(days=b)).isoformat()}T08:00:00"
        )
        store.add_medication_log(
            med["id"],
            taken_at=f"{(today - timedelta(days=back)).isoformat()}T08:00",
        )
    store._now = lambda: (
        f"{(today - timedelta(days=6)).isoformat()}T20:00:00"
    )
    store.update_medication(med["id"], active=False)
    store._now = lambda: (
        f"{(today - timedelta(days=1)).isoformat()}T08:00:00"
    )
    store.update_medication(med["id"], active=True)
    store._now = lambda: f"{today.isoformat()}T08:00:00"
    store.add_medication_log(
        med["id"], taken_at=f"{today.isoformat()}T08:00"
    )
    store._now = lambda: f"{today.isoformat()}T10:00:00"
    weekly = client.get(
        "/api/reports/weekly", params={"profile": "妈妈", "days": 7}
    ).json()
    meds = weekly["medications"]
    assert meds["doses"] == 1, meds
    assert meds["prev_doses"] == 3, meds


def test_weekly_report_skips_exclude_pre_resume_logs(client_and_store):
    # 第188轮复核 [11]：恢复用药前的旧疗程漏服日志不计入周报未服
    client, store = client_and_store
    today = datetime.now().date()
    store._now = lambda: (
        f"{(today - timedelta(days=10)).isoformat()}T08:00:00"
    )
    store.save_profile("妈妈", {"age": "60"})
    med = store.add_medication("妈妈", "二甲双胍", "500mg", "每日两次")
    for back in (5, 4, 3):
        store._now = lambda b=back: (
            f"{(today - timedelta(days=b)).isoformat()}T08:00:00"
        )
        store.add_medication_log(
            med["id"],
            taken_at=f"{(today - timedelta(days=back)).isoformat()}T08:00",
            skipped=True, skip_reason="forget",
        )
    store._now = lambda: (
        f"{(today - timedelta(days=3)).isoformat()}T20:00:00"
    )
    store.update_medication(med["id"], active=False)
    store._now = lambda: (
        f"{(today - timedelta(days=1)).isoformat()}T08:00:00"
    )
    store.update_medication(med["id"], active=True)
    store._now = lambda: f"{today.isoformat()}T10:00:00"
    weekly = client.get(
        "/api/reports/weekly", params={"profile": "妈妈", "days": 7}
    ).json()
    assert weekly["medications"]["skips"] == 0, weekly["medications"]
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    member = next(
        item for item in overview["profiles"] if item["name"] == "妈妈"
    )
    assert member["medications"]["skipped_week"] == 0
