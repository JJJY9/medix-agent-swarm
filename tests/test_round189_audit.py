# -*- coding: utf-8 -*-
"""第一百八十九轮审查修复的回归测试。"""
import copy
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
    store = SessionStore(str(tmp_path / "round189.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，被我妈不小心撞到头",
        "我吃华法林，被我妈用手机砸到头",
        "我吃华法林，被我妈从后面撞到头",
        "我吃华法林，被我妈猛地撞到头",
        "我吃华法林，被我妈不小心推倒撞到头",
    ],
)
def test_family_passive_injury_with_modifier_flags_anticoagulant(
    text,
):
    # 第189轮 [1]：家属施事后带状语/工具成分仍算患者头部外伤
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"age": "40岁"}
    ), text


def test_family_passive_injury_family_victim_still_excluded():
    assert _matches(
        "我爸被我妈不小心撞到头", {"age": "40岁"}
    ) == []


# ---------------------------------------------------------------- [2]
def test_twin_delete_one_edit_one_reimport_restores_deleted_appointment(
    tmp_path,
):
    src = _store(tmp_path, "r189_2s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_appointment(
            "A", "检查", "外科", "李", "",
            "2026-06-09 10:00", "upcoming", "",
        )
        src.add_appointment(
            "A", "复诊", "内科", "张", "",
            "2026-06-09 10:00", "upcoming", "n1",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r189_2t")
    try:
        assert tgt.import_data(copy.deepcopy(payload))[
            "appointments"
        ] == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        tgt.delete_appointment(2)
        tgt.update_appointment_partial(
            1, profile="B", title="复诊", department="内科",
            doctor="张", scheduled_at="2026-06-08 09:00", note="n1",
        )
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["appointments"] == 1, again
        rows = sorted(
            (
                str(r["profile"]), str(r["title"]),
                str(r["department"]), str(r["scheduled_at"]),
                str(r["note"]),
            )
            for r in tgt._conn.execute(
                "SELECT profile, title, department, scheduled_at, note"
                " FROM appointments"
            ).fetchall()
        )
        # 编辑后的存活行保留 + 被删的 R2 原始内容补回
        assert rows == [
            ("A", "复诊", "内科", "2026-06-09T10:00", "n1"),
            ("B", "复诊", "内科", "2026-06-08T09:00", "n1"),
        ], rows
        third = tgt.import_data(copy.deepcopy(payload))
        assert third["appointments"] in (0, None), third
    finally:
        tgt.close()


@pytest.mark.parametrize("kind", ["allergy", "condition"])
def test_twin_delete_one_edit_one_reimport_restores_deleted_other_tables(
    tmp_path, kind
):
    src = _store(tmp_path, f"r189_2s_{kind}")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        if kind == "allergy":
            src.add_allergy(
                "A", "青霉素", reaction="皮疹",
                noted_at="2026-02-01", note="",
            )
            src.add_allergy(
                "B", "花粉", reaction="皮疹",
                noted_at="2026-02-01", note="n1",
            )
        else:
            src.add_condition(
                "A", "高血压", icd10="I10",
                diagnosed_at="2025-01-01", note="",
            )
            src.add_condition(
                "B", "糖尿病", icd10="E11",
                diagnosed_at="2025-01-01", note="n1",
            )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, f"r189_2t_{kind}")
    try:
        first = tgt.import_data(copy.deepcopy(payload))
        assert (first.get("allergies") or first.get("conditions")) == 2
        tgt._now = lambda: "2026-01-04T08:00:00"
        if kind == "allergy":
            tgt.delete_allergy(2)
            tgt.update_allergy(
                1, profile="C", substance="花粉",
                noted_at="2026-01-01", note="n1",
            )
        else:
            tgt.delete_condition(2)
            tgt.update_condition(
                1, profile="C", name="糖尿病",
                diagnosed_at="2024-01-01", note="n1",
            )
        again = tgt.import_data(copy.deepcopy(payload))
        assert (again.get("allergies") or again.get("conditions")) == 1
        table = "allergies" if kind == "allergy" else "conditions"
        profs = sorted(
            str(r["profile"])
            for r in tgt._conn.execute(
                f"SELECT profile FROM {table}"
            ).fetchall()
        )
        # 被删的 B 记录按原内容补回 + 改挂并编辑到 C 的存活行保留
        assert profs == ["B", "C"], profs
        third = tgt.import_data(copy.deepcopy(payload))
        assert (third.get("allergies") or third.get("conditions")) in (
            0, None
        )
    finally:
        tgt.close()


# ---------------------------------------------------------------- [3]
def test_deep_link_memory_fallback_clears_previous_patient_context():
    source = _app_js()
    assert "const deepLinkMemoryFallback = Boolean(" in source
    assert "data.source === 'memory' && !deepLinkMemoryFallback" in source
    assert "skipContext: pendingReset" in source
    restore_start = source.index("async function restoreCurrentSession(")
    block = source[restore_start:restore_start + 12000]
    assert "if (deepLinkMemoryFallback) {" in block
    assert "markContextCleared();" in block
    assert "clearDeepLinkUnassignedDraft();" in block


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("患者没有呼吸了", "呼吸困难"),
        ("没有呼吸也没有心跳", "呼吸困难"),
        ("没有心跳", "意识改变"),
        ("他失去了意识", "意识改变"),
        ("我爸没有呼吸了怎么办？", "呼吸困难"),
        ("老人失去了意识怎么办", "意识改变"),
    ],
)
def test_acute_negator_vital_signs_and_lost_consciousness(text, label):
    assert label in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text", ["没有呼吸急促", "患者没有失去意识"]
)
def test_acute_negator_vital_signs_negation_controls(text):
    assert _matches(text) == [], (text, _matches(text))


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    ("text", "context", "label"),
    [
        (
            "宝宝两个月，和外婆玩时发烧了",
            {"age": "2个月"},
            "3 个月以下婴儿发热",
        ),
        (
            "正在化疗，和儿子玩时发烧了",
            {"age": "40岁", "history": "正在化疗"},
            "免疫功能低下伴发热",
        ),
        (
            "正在化疗，被儿子传染发烧了",
            {"age": "40岁", "history": "正在化疗"},
            "免疫功能低下伴发热",
        ),
    ],
)
def test_family_companion_clause_keeps_patient_fever_rule(
    text, context, label
):
    assert label in _matches(text, context), (text, _matches(text, context))


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "华法林改成氯吡格雷了，但我一直没换，能吃布洛芬吗",
        "华法林改成氯吡格雷了，但医生说不换，能吃布洛芬吗",
        "华法林改成氯吡格雷了，但我现在不换，能吃布洛芬吗",
        "华法林改成氯吡格雷了，但是我到现在还没换，能吃布洛芬吗",
        "华法林改成氯吡格雷了，但我还是没换，能吃布洛芬吗",
        "华法林改成氯吡格雷了，但我不打算换，能吃布洛芬吗",
    ],
)
def test_switch_trailing_negation_broader_adverbs_and_verbs(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "I'm worried because my father had a bleeding episode and "
        "my warfarin dose is too high, can I take ibuprofen?",
        "I'm worried about my father's warfarin and my warfarin dose "
        "is too high, can I take ibuprofen?",
    ],
)
def test_english_worry_family_reason_then_own_med_kept(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，没有阴道出血，会不会是宫外孕",
        "孕8周，没有阴道出血，是不是先兆流产",
        "停经40天，没有阴道出血，会不会是宫外孕",
    ],
)
def test_negated_vaginal_bleeding_with_worry_question_not_emergency(text):
    assert _red(text).get("level") == "none", (text, _red(text))


def test_uncertain_vaginal_bleeding_still_emergency():
    assert "孕产期出血" in _matches(
        "孕8周，不确定有没有阴道出血，会不会是宫外孕"
    )


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text",
    [
        "宝宝两岁还不能说话，没有发烧，正常吗",
        "宝宝两岁还不能说话，抽血检查都正常，正常吗",
        "宝宝两岁还不能说话，没有抽搐过，发育正常吗",
        "宝宝两岁还不能说话，没有摔过，正常吗",
    ],
)
def test_speech_dev_benign_ignores_negated_or_check_events(text):
    assert _matches(text) == [], (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "宝宝两岁从床上摔下来后不能说话",
        "孩子两岁吞了硬币后不能说话",
    ],
)
def test_speech_dev_real_acute_event_still_emergency(text):
    assert "言语不清" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [10]
def test_same_second_twin_moved_edit_reimport_idempotent(tmp_path):
    src = _store(tmp_path, "r189_10s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_appointment(
            "A", "复诊", "外科", "张", "",
            "2026-06-10 11:00", "upcoming", "n1",
        )
        src.add_appointment(
            "A", "检查", "内科", "张", "",
            "2026-06-09 10:00", "upcoming", "",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r189_10t")
    try:
        first = tgt.import_data(copy.deepcopy(payload))
        assert first["appointments"] == 2
        tgt._now = lambda: "2026-01-02T09:00:00"
        tgt.update_appointment(
            1, "B", "复诊", "内科", "张", "",
            "2026-06-10 11:00", "upcoming", "",
        )
        tgt.update_appointment(
            2, "B", "复诊", "外科", "李", "",
            "2026-06-10 11:00", "upcoming", "n2",
        )
        for _ in range(2):
            again = tgt.import_data(copy.deepcopy(payload))
            assert again["appointments"] in (0, None), again
        count = tgt._conn.execute(
            "SELECT COUNT(*) FROM appointments"
        ).fetchone()[0]
        assert int(count) == 2
    finally:
        tgt.close()


# ---------------------------------------------------------------- [11]
def test_half_linked_followup_reminder_blocks_foreign_tombstone(
    tmp_path,
):
    today = datetime.now().date()
    d1 = str(today + timedelta(days=24))
    src = _store(tmp_path, "r189_11s")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {"age": "60"})
        src.add_appointment(
            "妈妈", "复诊：高血压", department="内科",
            doctor="张医生", scheduled_at=f"{d1}T09:00",
            note="由就诊记录 #1 自动创建", owner_visit_id=1,
        )
        visit = src.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=16)),
            diagnosis="高血压", next_followup_date=d1,
        )
        rem = src.add_reminder(
            "复诊：高血压", d1, note=f"复诊 {d1} 内科",
            profile="妈妈",
        )
        src._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = 0,"
            " followup_reminder_id = ? WHERE id = ?",
            (rem["id"], visit["id"]),
        )
        src._conn.commit()
        s1 = src.export_data()
    finally:
        src.close()
    local = _store(tmp_path, "r189_11l")
    try:
        local._now = lambda: "2026-06-02T08:00:00"
        assert local.import_data(copy.deepcopy(s1))[
            "reminders"
        ] == 1
        backup = copy.deepcopy(s1)
        backup["reminders"] = []
        for row in backup.get("visit_records", []):
            row["followup_reminder_id"] = 0
        backup["reminder_tombstones"] = {
            "1": {"deleted": "2026-06-03T08:00:00", "plan": d1}
        }
        backup.pop("checksum", None)
        local._now = lambda: "2026-06-04T08:00:00"
        local.import_data(backup)
        assert local.get_app_state("reminder_deleted_1") in (
            None, ""
        )
        assert len(local.list_reminders(False)) == 1
    finally:
        local.close()


# ---------------------------------------------------------------- [12]
def test_backup_pending_auto_reminder_not_blocked_by_tombstone(
    tmp_path,
):
    today = datetime.now().date()
    d1 = str(today + timedelta(days=24))
    src = _store(tmp_path, "r189_12s")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {"age": "60"})
        visit = src.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=16)),
            diagnosis="高血压", next_followup_date=d1,
        )
        appt = src.add_appointment(
            "妈妈", "复诊：高血压", department="心内科",
            doctor="张医生", scheduled_at=f"{d1}T09:00",
            note=f"由就诊记录 #{visit['id']} 自动创建",
            owner_visit_id=visit["id"],
        )
        r1 = src.add_reminder(
            "复诊：高血压", d1, note=f"复诊 {d1} 心内科",
            profile="妈妈", appointment_id=appt["id"],
        )
        src.add_reminder(
            "复诊：高血压", str(today + timedelta(days=20)),
            note=f"复诊 {today + timedelta(days=22)} 心内科",
            profile="妈妈", appointment_id=appt["id"],
        )
        src._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?,"
            " followup_reminder_id = ? WHERE id = ?",
            (appt["id"], r1["id"], visit["id"]),
        )
        src._conn.commit()
        src._now = lambda: "2026-06-02T08:00:00"
        src.delete_reminder(r1["id"])
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r189_12t")
    try:
        tgt._now = lambda: "2026-06-03T08:00:00"
        result = tgt.import_data(copy.deepcopy(payload))
        assert result["reminders"] == 1, result
        assert tgt.get_app_state("reminder_deleted_1") in (None, "")
        pending = tgt.list_reminders(False)
        assert len(pending) == 1 and pending[0]["title"] == "复诊：高血压"
    finally:
        tgt.close()


# ---------------------------------------------------------------- [13][14][18][21]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # [13] 隔天/每N天/每周N天走逐段时段枚举
        ("每周5天，每天早一片晚一片", 5 / 7 * 2),
        ("隔天早一片晚一片", 1.0),
        ("每3天早一片晚一片", 2 / 3),
        # [14] 午饭/晚餐/睡前时段
        ("早饭后、午饭前、晚饭后各一次", 3.0),
        ("早饭后一次，晚饭后一次，睡前一次", 3.0),
        ("早饭后、晚饭后、睡前各一次", 3.0),
        ("早餐前一次、午餐前一次、晚餐后一次", 3.0),
        # [18] 无前后缀餐词与「中成药」里的裸字
        ("早饭、晚饭各一片", 2.0),
        ("早饭晚饭各一片", 2.0),
        ("早餐、晚餐各一片", 2.0),
        ("中成药早晚各一次", 2.0),
        ("中药早晚饭后各一片", 2.0),
        # [21] 各时段不同次数
        ("早1次，晚2次", 3.0),
        ("早1次、中1次、晚3次", 5.0),
        ("早2次晚1次", 3.0),
        ("每日晨晚各2次", 4.0),
        ("早2次晚3次", 5.0),
        ("早3次晚2次", 5.0),
        # 第189轮复核 [4][5][11]：时间单位不当作次数；晚上+睡前同一时段；
        # 无单位时段枚举保持原有口径
        ("每日上午8点服1片", 1.0),
        ("每日下午3点服1片", 1.0),
        ("每日午饭前20分钟服1片", 1.0),
        ("每日上午8点、下午3点各1片", 1.0),
        ("晚上睡前一片", 1.0),
        ("每晚睡前一片", 1.0),
        ("每天晚上睡前一片", 1.0),
        ("午睡前1片", 1.0),
        ("早饭后", 1.0),
        ("早饭后吃一片", 1.0),
        ("每日早晚饭后", 2.0),
        ("每日早中晚", 3.0),
        ("早晚饭后", 2.0),
        ("每日三餐后", 3.0),
    ],
)
def test_parts_of_day_enumeration_round189(text, expected):
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [15][16][17]
def test_inflight_read_draft_marker_written_on_typing():
    source = _app_js()
    input_start = source.index("els.input.addEventListener('input', () => {")
    block = source[input_start:input_start + 6500]
    assert "openingOtherSessionTyping" in block
    assert "INFLIGHT_READ_DRAFT_KEY" in block
    assert "target: openSessionTarget" in block
    assert "unassigned: true" in block
    # 第189轮复核 [7]：只刷新本次打开在途期间新键入的标记
    assert "parsedMarker.unassigned" in block
    # 第189轮复核 [8]：openSession 对未绑定档案目标清除未归属哨兵
    open_start = source.index("async function openSession(")
    open_block = source[open_start:open_start + 12000]
    assert "inflightTypingUnassigned" in open_block
    assert "clearDeepLinkUnassignedDraft();" in open_block


def test_persisted_inflight_restore_clears_persisted_marker():
    source = _app_js()
    start = source.index("function restoreInflightForOpenSession(")
    block = source[start:start + 6000]
    assert "if (!sendInFlight) {" in block
    assert "clearInflightPersisted();" in block


def test_restore_generation_default_and_reconnect_capture():
    source = _app_js()
    start = source.index("async function restoreCurrentSession(")
    block = source[start:start + 6000]
    assert ": currentSendGeneration" in block
    assert "restoreGeneration !== currentSendGeneration" in block
    reconnect_start = source.index("async function retryAfterReconnect(")
    reconnect_block = source[reconnect_start:reconnect_start + 800]
    assert "const reconnectGeneration = currentSendGeneration;" in (
        reconnect_block
    )
    assert (
        "restoreCurrentSession('', 0, true, 0, reconnectGeneration)"
        in reconnect_block
    )


# ---------------------------------------------------------------- [19]
def test_audit_log_missing_action_counted_invalid(tmp_path):
    store = _store(tmp_path, "r189_19")
    try:
        result = store.import_data({
            "sessions": [],
            "audit_log": [
                {"action": "", "target": "x", "detail": "d"},
                {"target": "x", "detail": "d"},
                42,
                {"action": "ok", "detail": "fine"},
            ],
        })
        assert result["invalid"] == 3, result
        assert result["audit_log"] == 1, result
    finally:
        store.close()


# ---------------------------------------------------------------- [20]
def test_reschedule_syncs_drifted_auto_followup_reminder_text(
    client_and_store,
):
    client, store = client_and_store
    today = datetime.now().date()
    d1 = str(today + timedelta(days=14))
    d2 = str(today + timedelta(days=21))
    store.save_profile("妈妈", {"age": "60"})
    resp = client.post("/api/visits", json={
        "profile": "妈妈",
        "visit_date": str(today),
        "department": "内科",
        "diagnosis": "高血压",
        "next_followup_date": d1,
    })
    assert resp.status_code == 200, resp.text
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    aid = int(body["appointment"]["id"])
    rid1 = int(body["reminder"]["id"])
    assert client.post(
        f"/api/reminders/{rid1}/complete"
    ).status_code == 200
    assert client.patch(
        f"/api/appointments/{aid}",
        json={"department": "外科", "title": "复诊：糖尿病"},
    ).status_code == 200
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    rid2 = int(resp.json()["reminder"]["id"])
    resp = client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": f"{d2}T09:00"},
    )
    assert resp.status_code == 200, resp.text
    row = store._conn.execute(
        "SELECT title, note, due_at FROM reminders WHERE id = ?",
        (rid2,),
    ).fetchone()
    assert d2 in str(row["note"]), dict(row)
    assert str(row["title"]) == "复诊：糖尿病", dict(row)

# ---------------------------------------------------------------- 复核回归
def test_review_acute_onset_ignores_buxiaoxin_as_negation():
    # 第189轮复核 [1]：「不小心」不是劝阻词「小心」
    for text in (
        "宝宝两岁还不能说话，不小心吞了硬币，正常吗",
        "宝宝两岁还不能说话，不小心摔了一跤，正常吗",
        "宝宝两岁还不能说话，不小心烫伤了，正常吗",
    ):
        assert "言语不清" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，被我妈拿走手机后我爸撞到头",
        "我吃华法林，被我妈用手机后我爸撞到头",
    ],
)
def test_review_family_passive_tool_not_swallow_second_family(text):
    # 第189轮复核 [2]：修饰段不能吞掉后文的另一家属主体
    assert _matches(text, {"age": "40岁"}) == [], (
        text, _matches(text, {"age": "40岁"})
    )


def test_review_family_passive_regex_no_redos():
    # 第189轮复核 [9]：嵌套量词 ReDoS 回归（应远小于 1 秒）
    import time

    started = time.perf_counter()
    result = _red("被我妈" + "用a" * 60 + "x")
    elapsed = time.perf_counter() - started
    assert result.get("level") == "none"
    assert elapsed < 1.0, elapsed


@pytest.mark.parametrize(
    "text",
    [
        "没有呼吸系统疾病，咳嗽三天",
        "无呼吸道症状，咳嗽三天",
        "没有呼吸衰竭，只是咳嗽",
        "没有呼吸窘迫",
        "无呼吸音",
        "家里没有呼吸机怎么办",
        "没有呼吸暂停",
        "没有脉搏血氧仪",
        "没有心跳骤停病史",
        "没有心跳骤停",
        "无呼吸道感染史",
        "没有心跳感觉",
        "没有脉搏监测",
    ],
)
def test_review_vital_negation_composite_words_not_emergency(text):
    # 第189轮复核 [3][10]：复合词/设备/既往史否定不触发急症
    assert _matches(text) == [], (text, _matches(text))


def test_review_reschedule_keeps_user_edited_reminder_title(
    client_and_store,
):
    # 第189轮复核 [6]：用户手写的提醒标题不被改期覆盖
    client, store = client_and_store
    today = datetime.now().date()
    d1 = str(today + timedelta(days=14))
    d2 = str(today + timedelta(days=21))
    store.save_profile("妈妈", {"age": "60"})
    resp = client.post("/api/visits", json={
        "profile": "妈妈", "visit_date": str(today),
        "department": "内科", "diagnosis": "高血压",
        "next_followup_date": d1,
    })
    assert resp.status_code == 200, resp.text
    visit_id = int(resp.json()["visit"]["id"])
    resp = client.post(f"/api/visits/{visit_id}/schedule-followup")
    assert resp.status_code == 200, resp.text
    aid = int(resp.json()["appointment"]["id"])
    rid = int(resp.json()["reminder"]["id"])
    resp = client.patch(
        f"/api/reminders/{rid}",
        json={"title": "复诊：高血压（带病历本）"},
    )
    assert resp.status_code == 200, resp.text
    resp = client.patch(
        f"/api/appointments/{aid}",
        json={"scheduled_at": f"{d2}T09:00"},
    )
    assert resp.status_code == 200, resp.text
    row = store._conn.execute(
        "SELECT title, note FROM reminders WHERE id = ?", (rid,)
    ).fetchone()
    assert str(row["title"]) == "复诊：高血压（带病历本）", dict(row)
    assert d2 in str(row["note"]), dict(row)
