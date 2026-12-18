# -*- coding: utf-8 -*-
"""第一百九十五轮审查修复的回归测试。"""
import copy
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import (
    detect_red_flags,
    patient_complaint_text,
)
from memory.session_store import SessionStore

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
    store = SessionStore(str(tmp_path / "round195.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "一边手脚无力",
        "一边手脚发麻",
        "一边身子动不了",
        "一边腿发软",
        "一边身子不听使唤",
        "偏侧肢体无力",
        "偏侧手脚麻木",
        "右边身体发麻",
        "左边身体无力",
    ],
)
def test_round195_stroke_side_variants(text):
    # 第195轮 [1]：「一边/偏侧/左边身体」等单侧口语同样命中单侧肢体无力
    assert "单侧肢体无力" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "问一下咯血需要就医吗",
        "问一下咯血需要看急诊吗",
        "问一下咯血要挂急诊吗",
        "问一下咯血需要就诊吗",
        "问一下咯血要紧不要紧",
        "问一下咯血有事吗",
        "医生，帮我看看胸痛",
        "医生，帮我看看咯血",
        "医生，帮我看看抽搐",
    ],
)
def test_round195_urgent_help_variants_kept(text):
    # 第195轮 [2]：求助问法（就医/看急诊/要紧不要紧/有事吗/帮我看看）
    # 不能按科普前缀整句丢弃
    assert _matches(text), (text, patient_complaint_text(text))


def test_round195_urgent_help_controls_unchanged():
    assert patient_complaint_text("问一下胸痛") == ""
    assert patient_complaint_text("帮我查一下什么是咯血") == ""
    assert _matches("科普一下咯血不需要就医吗") == []
    assert _matches("问一下咯血需要去医院吗")


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，疼痛已经三天",
        "无发热、胸痛，疼痛已经三天了",
        "无发热、胸痛，疼痛已经有三天",
        "无发热、胸痛，疼痛有明显加重",
        "无发热、胸痛，疼痛至今未缓解",
        "无发热、胸痛，疼痛仍未缓解",
    ],
)
def test_round195_enum_pain_continuation_extended(text):
    # 第195轮 [3]：已经+时长/已有/有明显加重/至今未缓解 撤销枚举否定
    assert "胸痛" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，反复腰疼三天",
        "无发热、胸痛，反复胃疼三天",
        "无发热、胸痛，阵发性腰疼",
        "无发热、胸痛，持续牙疼三天",
        "无发热、胸痛，反复腿疼三天",
        "无发热、胸痛，反复寒战三天",
        "无发热、胸痛，反复耳鸣三天",
        "无发热、胸痛，反复犯困三天",
    ],
)
def test_round195_enum_new_symptom_generic_not_chest_pain(text):
    # 第195轮 [7]：白名单外的新症状不能把前面被枚举否定的胸痛反转成急症
    assert "胸痛" not in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续疼痛两小时",
        "无发热、胸痛，剧烈疼痛",
        "无发热、胸痛，一直疼痛两小时",
        "无发热、胸痛，持续加重",
        "无发热、胸痛，反复发作",
    ],
)
def test_round195_enum_same_phrase_continuation_still_positive(text):
    # 同症状的疼痛病程/程度续写仍算阳性
    assert "胸痛" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "I stopped taking warfarin a week back, can I take ibuprofen?",
        "I stopped taking warfarin two weeks back, can I take ibuprofen?",
        "I stopped taking warfarin a couple of days back, can I take ibuprofen?",
        "I stopped taking warfarin several days back, can I take ibuprofen?",
        "I stopped taking warfarin a fortnight ago, can I take ibuprofen?",
        "I stopped taking warfarin over the weekend, can I take ibuprofen?",
    ],
)
def test_round195_en_recent_stop_back_forms_warn(text):
    # 第195轮 [8]：a week back/two weeks back/a fortnight ago/over the
    # weekend 等近期停药仍按当前用药，触发华法林+NSAID 相互作用
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_round195_en_far_stop_back_control():
    assert _alerts(
        "I stopped taking warfarin two years ago, can I take ibuprofen?"
    ) == []


# ---------------------------------------------------------------- [19]
@pytest.mark.parametrize(
    "text",
    [
        "I never take warfarin 5 mg daily without food, can I take ibuprofen?",
        "I never take warfarin in the morning without food, can I take ibuprofen?",
        "I never take warfarin every morning without food, can I take ibuprofen?",
        "I never take warfarin 5 mg, without food, can I take ibuprofen?",
    ],
)
def test_round195_en_habit_condition_adverbials_med_safety(text):
    # 第195轮 [19]：频次/时间状语与逗号后剂量槽在药安侧同样豁免否认
    assert "华法林与非甾体抗炎药" in _alerts(text), text


@pytest.mark.parametrize(
    "text",
    [
        "I never take warfarin 5 mg daily without food，今天头撞到门框",
        "I never take warfarin in the morning without food，今天头撞到门框",
        "I never take warfarin 5 mg, without food，今天头撞到门框",
    ],
)
def test_round195_en_habit_condition_adverbials_triage(text):
    # 第195轮 [19]：triage 与 medication_safety 共用同一条件正则
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_round195_en_habit_condition_history_and_negative():
    assert "抗凝治疗期间头部外伤" in _matches(
        "刚才撞到头了",
        {"history": "I never take warfarin in the morning without food"},
    )
    # 无条件从句的否认仍是停用，不告警
    assert _alerts("I never take warfarin daily, can I take ibuprofen?") == []
    assert "抗凝治疗期间头部外伤" not in _matches(
        "I never take warfarin daily，今天头撞到门框"
    )


# ---------------------------------------------------------------- [4]
def test_round195_claim_records_origin_self_backup_idempotent(tmp_path):
    # 第195轮 [4]：既有行被认领后也写入行级来源侧车；改挂+改名再导入
    # 本备份保持幂等，不插回旧版本
    a = _store(tmp_path, "r195_a")
    b = _store(tmp_path, "r195_b")
    try:
        a._now = lambda: "2026-01-01T08:00:00"
        a.save_profile("A", {})
        a.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        pay_a = a.export_data()
        b._now = lambda: "2026-01-01T08:00:00"
        b.save_profile("A", {})
        b.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        b._now = lambda: "2026-01-03T08:00:00"
        assert b.import_data(copy.deepcopy(pay_a))["allergies"] == 0
        assert str(
            b.get_app_state("import_raw_origin:allergies:1") or ""
        ) != ""
        b._now = lambda: "2026-01-04T08:00:00"
        b.update_allergy(
            1, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert b.import_data(copy.deepcopy(pay_a))["allergies"] == 0
        rows = b._conn.execute(
            "SELECT id, profile, substance FROM allergies"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["substance"]) for r in rows
        ] == [(1, "C", "花生酱")]
    finally:
        a.close()
        b.close()


def test_round195_own_backup_claim_inherited_row_after_edit(tmp_path):
    # 第195轮 [4]：导入 A 备份→导出本安装备份→改挂改名→重导本备份
    a = _store(tmp_path, "r195_c")
    b = _store(tmp_path, "r195_d")
    try:
        a._now = lambda: "2026-01-01T08:00:00"
        a.save_profile("A", {})
        a.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        pay_a = a.export_data()
        b._now = lambda: "2026-01-02T08:00:00"
        assert b.import_data(copy.deepcopy(pay_a))["allergies"] == 1
        pay_b = b.export_data()
        b._now = lambda: "2026-01-05T08:00:00"
        b.update_allergy(
            1, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert b.import_data(copy.deepcopy(pay_b))["allergies"] == 0
        rows = b._conn.execute(
            "SELECT id, profile, substance FROM allergies"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["substance"]) for r in rows
        ] == [(1, "C", "花生酱")]
    finally:
        a.close()
        b.close()


# ---------------------------------------------------------------- [9]
def test_round195_empty_profile_moved_and_edited_metric_claim(tmp_path):
    # 第195轮 [9]：空档案读数改挂到成员并编辑后重导不重复插旧读数
    a = _store(tmp_path, "r195_e")
    b = _store(tmp_path, "r195_f")
    try:
        a._now = lambda: "2026-01-01T08:00:00"
        a.add_metric(
            "", "temperature", 36.5,
            measured_at="2026-01-01T08:00", note="n1",
        )
        pay_a = a.export_data()
        b._now = lambda: "2026-01-02T08:00:00"
        assert b.import_data(copy.deepcopy(pay_a))["metrics"] == 1
        pay_b = b.export_data()
        b._now = lambda: "2026-01-03T08:00:00"
        b.update_metric(1, profile="妈妈", value1=37.2)
        assert b.import_data(copy.deepcopy(pay_b))["metrics"] == 0
        rows = b._conn.execute(
            "SELECT id, profile, value1 FROM health_metrics"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["value1"]) for r in rows
        ] == [(1, "妈妈", 37.2)]
    finally:
        a.close()
        b.close()


# ---------------------------------------------------------------- [10]
def test_round195_cross_profile_sibling_not_claimed_as_same_row(tmp_path):
    # 第195轮 [10]：跨成员同秒备份行不参与本档案孪生归属；删一条、编辑
    # 本档案另一条后重导只补回被删记录
    t0 = "2026-01-01T08:00:00"
    src = _store(tmp_path, "r195_g")
    tgt = _store(tmp_path, "r195_h")
    try:
        src._now = lambda: t0
        src.add_metric(
            "A", "temperature", 36.5,
            measured_at="2026-06-09T08:00", note="a",
        )
        src.add_metric(
            "A", "temperature", 37.0,
            measured_at="2026-06-09T10:00", note="b",
        )
        src.add_metric(
            "B", "temperature", 36.5,
            measured_at="2026-06-09T09:00", note="a",
        )
        backup = src.export_data()
        for key in ("checksum", "source_id", "exported_at"):
            backup.pop(key, None)
        tgt._now = lambda: t0
        tgt.add_metric("Z", "weight", 50, measured_at="2026-05-01T09:00")
        tgt.add_metric(
            "A", "temperature", 36.5,
            measured_at="2026-06-09T08:00", note="a",
        )
        tgt.add_metric(
            "A", "temperature", 37.0,
            measured_at="2026-06-09T10:00", note="b",
        )
        tgt.add_metric(
            "B", "temperature", 36.5,
            measured_at="2026-06-09T09:00", note="a",
        )
        assert tgt.import_data(copy.deepcopy(backup))["metrics"] == 0
        # 模拟旧库无行级来源侧车的状态
        tgt._conn.execute(
            "DELETE FROM app_state"
            " WHERE key LIKE 'import_raw_origin:health_metrics:%'"
        )
        tgt._conn.commit()
        tgt.delete_metric(3)
        tgt._now = lambda: "2026-01-02T08:00:00"
        tgt.update_metric(2, measured_at="2026-06-09T08:30:00")
        assert tgt.import_data(copy.deepcopy(backup))["metrics"] == 1
        rows = tgt._conn.execute(
            "SELECT id, profile, value1, measured_at"
            " FROM health_metrics ORDER BY id"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["value1"], r["measured_at"])
            for r in rows
        ] == [
            (1, "Z", 50.0, "2026-05-01T09:00"),
            (2, "A", 36.5, "2026-06-09T08:30"),
            (4, "B", 36.5, "2026-06-09T09:00"),
            (5, "A", 37.0, "2026-06-09T10:00"),
        ]
    finally:
        src.close()
        tgt.close()


# ---------------------------------------------------------------- [11]
def _manual_followup_note_reminder(appt_id):
    return {
        "id": 1, "title": "带医保卡和既往检查单", "due_at": "2027-01-06",
        "session_id": "", "profile": "妈妈",
        "note": "复诊 2027-01-07 带医保卡",
        "advance_days": 0, "repeat_days": 0, "repeat_until": "",
        "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
        "appointment_id": appt_id, "done": False,
    }


@pytest.mark.parametrize("status", ["deleted", "cancelled", "completed"])
def test_round195_manual_reminder_note_not_skipped_by_appointment_state(
    tmp_path, status
):
    # 第195轮 [11]：备注写到复诊日期的手工待办不能按过期自动提醒跳过
    store = _store(tmp_path, f"r195_i_{status}")
    try:
        store._now = lambda: "2026-06-01T08:00:00"
        store.save_profile("妈妈", {"age": "50"})
        appt = store.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-07T09:00"
        )
        aid = int(appt["id"])
        if status == "deleted":
            store.delete_appointment(aid)
        else:
            store.update_appointment_partial(aid, status=status)
        raw = _manual_followup_note_reminder(aid)
        result = store.import_data({"reminders": [raw]})
        assert result["reminders"] == 1, result
        assert [
            r["title"] for r in store.list_reminders(False)
        ] == ["带医保卡和既往检查单"]
    finally:
        store.close()


def test_round195_auto_reminder_still_skipped_for_cancelled_appointment(
    tmp_path,
):
    store = _store(tmp_path, "r195_j")
    try:
        store._now = lambda: "2026-06-01T08:00:00"
        store.save_profile("妈妈", {"age": "50"})
        appt = store.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-07T09:00"
        )
        aid = int(appt["id"])
        store.update_appointment_partial(aid, status="cancelled")
        raw = _manual_followup_note_reminder(aid)
        raw["title"] = "复诊：高血压"
        raw["note"] = "复诊 2027-01-07"
        assert store.import_data({"reminders": [raw]})["reminders"] == 0
        assert store.list_reminders(False) == []
    finally:
        store.close()


# ---------------------------------------------------------------- [12][20]
def test_round195_manual_lookalike_not_dropped_by_reminder_tombstone(
    tmp_path,
):
    # 第195轮 [12][20]：本地墓碑只拦截系统自动复诊提醒，手工
    # 「复诊：带医保卡」照常导入
    src = _store(tmp_path, "r195_k_src")
    tgt = _store(tmp_path, "r195_k_tgt")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {})
        appt = src.add_appointment(
            "妈妈", "复查", scheduled_at="2026-06-20T09:00"
        )
        src.add_reminder(
            "复诊：带医保卡", "2026-06-19", note="复诊时带医保卡",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        payload = src.export_data()
        tgt._now = lambda: "2026-06-01T08:00:00"
        tgt.save_profile("妈妈", {})
        tgt.add_appointment("妈妈", "复查", scheduled_at="2026-06-20T09:00")
        tgt.set_app_state("reminder_deleted_1", "2026-06-02T08:00:00")
        result = tgt.import_data(copy.deepcopy(payload))
        assert result["reminders"] == 1, result
        assert [
            r["title"] for r in tgt.list_reminders(True)
        ] == ["复诊：带医保卡"]
    finally:
        src.close()
        tgt.close()


def test_round195_auto_followup_still_blocked_by_tombstone(tmp_path):
    src = _store(tmp_path, "r195_l_src")
    tgt = _store(tmp_path, "r195_l_tgt")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {})
        appt = src.add_appointment(
            "妈妈", "复查", scheduled_at="2026-06-20T09:00"
        )
        src.add_reminder(
            "复诊：复查", "2026-06-19", note="复诊 2026-06-20",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        tgt._now = lambda: "2026-06-01T08:00:00"
        tgt.save_profile("妈妈", {})
        tgt.add_appointment("妈妈", "复查", scheduled_at="2026-06-20T09:00")
        tgt.set_app_state("reminder_deleted_1", "2026-06-02T08:00:00")
        assert tgt.import_data(copy.deepcopy(src.export_data()))["reminders"] == 0
        assert tgt.list_reminders(True) == []
    finally:
        src.close()
        tgt.close()


# ---------------------------------------------------------------- [13]
def test_round195_tombstone_restored_with_manual_linked_reminder(tmp_path):
    # 第195轮 [13]：手工提醒经就诊链接挂接不阻止自动提醒删除墓碑恢复
    today = datetime.now().date()
    d = str(today + timedelta(days=30))
    dev1 = _store(tmp_path, "r195_m1")
    dev2 = _store(tmp_path, "r195_m2")
    try:
        dev1._now = lambda: "2026-06-01T08:00:00"
        dev1.save_profile("妈妈", {"age": "60"})
        visit = dev1.add_visit_record(
            "妈妈",
            visit_date=str(today - timedelta(days=16)),
            diagnosis="高血压",
            next_followup_date=d,
        )
        out = api_server._schedule_followup_sync(dev1, visit["id"])
        aid = int(out["appointment"]["id"])
        auto_id = int(out["reminder"]["id"])
        manual = dev1.add_reminder(
            "复诊：带医保卡", str(today + timedelta(days=28)),
            note="复诊时带医保卡", profile="妈妈", appointment_id=aid,
        )
        dev1._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?,"
            " followup_reminder_id = ? WHERE id = ?",
            (aid, int(manual["id"]), int(visit["id"])),
        )
        dev1._conn.commit()
        assert dev1.delete_reminder(auto_id) is True
        assert str(dev1.get_app_state(f"reminder_deleted_{aid}") or "") != ""
        payload = dev1.export_data()
        dev2._now = lambda: "2026-06-02T08:00:00"
        dev2.import_data(copy.deepcopy(payload))
        assert str(dev2.get_app_state(f"reminder_deleted_{aid}") or "") != ""
    finally:
        dev1.close()
        dev2.close()


# ---------------------------------------------------------------- [14][15]
def _insert_legacy_session(store, sid, profile, d40, d2):
    store._conn.execute(
        "INSERT INTO sessions(id, title, created_at, updated_at,"
        " favorite, archived, tags, profile)"
        " VALUES (?, ?, ?, ?, 0, 0, '[]', ?)",
        (sid, "头晕", d40 + "T08:00:00", d40 + "T08:00:00", profile),
    )
    store._conn.executemany(
        "INSERT INTO messages(session_id, role, content, metadata,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        [
            (sid, "user", "头晕", "{}", d40 + "T08:00:00"),
            (
                sid, "assistant",
                "综合风险等级：高危，请立即就医。", "{}",
                d2 + "T08:00:00",
            ),
        ],
    )


def test_round195_family_overview_message_date_consultations(client_and_store):
    # 第195轮 [14]：旧会话 updated_at 停在 40 天前但消息在窗口内时，
    # 总览会诊计数/最近活动/导出 CSV 按消息日期与风险口径一致
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "58"})
    d40 = (date.today() - timedelta(days=40)).isoformat()
    d2 = (date.today() - timedelta(days=2)).isoformat()
    _insert_legacy_session(store, "legacy-mom", "妈妈", d40, d2)
    store._conn.commit()
    overview = client.get("/api/family/overview", params={"days": 7}).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    assert mom["consultations"]["count"] == 1
    assert mom["consultations"]["risk"] == "high"
    assert mom["consultations"]["latest_at"] == d2 + "T08:00:00"
    assert mom["last_activity"] == d2 + "T08:00:00"
    csv_text = client.get(
        "/api/family/overview/export.csv", params={"days": 7}
    ).text
    row = next(
        line for line in csv_text.splitlines() if line.startswith("妈妈")
    )
    assert "近 7 天 1 次（高危）" in row, row


def test_round195_has_unassigned_old_session_recent_message(client_and_store):
    # 第195轮 [15]：未指定档案旧会话的近期消息让家庭总览/家庭档案可见
    client, store = client_and_store
    d40 = (date.today() - timedelta(days=40)).isoformat()
    d2 = (date.today() - timedelta(days=2)).isoformat()
    _insert_legacy_session(store, "legacy-u", "", d40, d2)
    store._conn.commit()
    assert store.has_unassigned_records(30) is True
    overview = client.get("/api/family/overview", params={"days": 30}).json()
    assert "" in [p["name"] for p in overview["profiles"]]
    resp = client.get("/api/health/dossier-family.md", params={"days": 30})
    assert resp.status_code == 200


# ---------------------------------------------------------------- [18]
def test_round195_delete_profile_clears_usage_events(client_and_store):
    # 第195轮 [18]：删档清理用量流水中的明文姓名，不再经 profile-names /
    # 家庭对比 / 家庭档案 / 导出泄露
    client, store = client_and_store
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_profile("李阿姨", {"age": "55"})
    store.record_usage_event("sess-18", "李阿姨", {"total_tokens": 100})
    assert store.delete_profile("李阿姨") is True
    assert store.list_usage_events() == []
    assert "李阿姨" not in client.get("/api/profile-names").json()["profiles"]
    compare = client.get(
        "/api/family/compare", params={"metric": "weight"}
    ).json()
    assert all(p["name"] != "李阿姨" for p in compare.get("profiles") or [])
    dossier = client.get("/api/health/dossier-family.md", params={"days": 30})
    assert "李阿姨" not in dossier.text
    assert "李阿姨" not in client.get("/api/sessions/export").text
    assert store.export_data().get("usage_events") == []


def test_round195_legacy_usage_residue_hidden_and_anonymized(tmp_path):
    # 第195轮 [18]：旧库/旧备份残留的已删档案用量流水在列表与导出中隐藏/匿名
    store = _store(tmp_path, "r195_n")
    try:
        store._now = lambda: "2026-06-01T08:00:00"
        store.save_profile("妈妈", {"age": "50"})
        store.record_usage_event("s1", "妈妈", {"total_tokens": 10})
        assert store.delete_profile("妈妈") is True
        store._conn.execute(
            "INSERT INTO usage_events(session_id, profile, prompt_tokens,"
            " completion_tokens, total_tokens, llm_calls, created_at)"
            " VALUES ('old', '妈妈', 1, 1, 2, 1, '2026-05-01T08:00:00')"
        )
        store._conn.commit()
        assert "妈妈" not in store.list_used_profile_names()
        exported = store.export_data()
        profiles = [
            item.get("profile") for item in exported.get("usage_events") or []
        ]
        assert all(not p for p in profiles), profiles
    finally:
        store.close()


# ---------------------------------------------------------------- 前端静态守卫
# ---------------------------------------------------------------- [5]
def test_round195_frontend_unrendered_deeplink_sentinel():
    source = _app_js()
    start = source.index("function adoptedSessionUnrenderedDraft()")
    end = source.index("function clearDeepLinkUnassignedDraft()", start)
    func = source[start:end]
    assert "deepLinkedSession" in func
    # 采纳会话分支仍可排除 initialSessionFromUrl，但深链返回块不能要求 URL
    assert "&& initialSessionFromUrl" not in func
    assert "renderedSessionId !== ownerSnapshot" in func
    tail = func[func.index("第195轮 [5]"):]
    assert "&& initialSessionFromUrl" not in tail
    rstart = source.index("function restoreInflightQuestion()")
    rend = source.index("\nfunction ", rstart + 10)
    block = source[rstart:rend]
    assert "(deepLinkedSession && renderedSessionId !== sessionId)" in block
    assert "(initialSessionFromUrl && deepLinkedSession)" not in block


# ---------------------------------------------------------------- [16]
def test_round195_frontend_action_new_queued_guards():
    source = _app_js()
    start = source.index("async function applySelectedProfile()")
    end = source.index("function autoGrow()", start)
    func = source[start:end]
    assert func.count("creatingSessionPromise || launchSendQueued") >= 2
    assert "|| creatingSessionPromise" in func
    sstart = source.index("async function startNewSession()")
    send_func = source[sstart:source.index("async function ", sstart + 10)]
    assert "creatingSessionPromise" in send_func
    # 第195轮复核 [2]：?action=new 启动流程自身不受排队状态拦截
    assert "launchSendQueued && !launchNewSessionRequested" in send_func
    assert "launchNewSessionRequested = true;" in source
    assert "created = await startNewSession();" in source
    assert "正在新建会诊，请稍候再操作。" in source


# ---------------------------------------------------------------- [17]
def test_round195_frontend_programmatic_send_preserves_composer():
    source = _app_js()
    start = source.index("async function send(question, composerSubmit = false)")
    end = source.index("\n  } catch (err) {", start)
    func = source[start:end]
    positions = []
    idx = func.find("restoreComposer(question);")
    while idx != -1:
        positions.append(idx)
        idx = func.find("restoreComposer(question);", idx + 1)
    assert positions
    for pos in positions:
        window = func[max(0, pos - 1500):pos]
        assert "composerSubmit" in window, window[-200:]
    assert "if (composerSubmit) {" in func


# ---------------------------------------------------------------- [21]
def test_round195_frontend_open_history_clears_unassigned():
    source = _app_js()
    assert "(inflightTypingUnassigned || deepLinkOpen)" in source
    start = source.index("async function openSession(id)")
    end = source.index("function ", start + 10)
    func = source[start:end]
    assert "(inflightTypingUnassigned || deepLinkOpen)" in func
    assert "clearDeepLinkUnassignedDraft();" in func


# ================================================================ 复核回归
# ---------------------------------------------------------------- 复核 [1]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，一直很厉害",
        "无发热、胸痛，持续难受得很",
        "无发热、胸痛，持续更厉害",
        "无发热、胸痛，持续非常严重",
        "无发热、胸痛，持续得厉害",
        "无发热、胸痛，持续特别严重",
    ],
)
def test_round195_review_enum_degree_continuation_positive(text):
    # 第195轮复核 [1]：省略「疼/痛」谓语的同症状程度续句仍属阳性
    assert "胸痛" in _matches(text), (text, _matches(text))


def test_round195_review_enum_degree_control_new_symptom():
    # 新症状仍按下一分句处理
    assert "胸痛" not in _matches("无发热、胸痛，反复很厉害咳嗽")
    assert "胸痛" not in _matches("无发热、胸痛，持续腰疼三天")


# ---------------------------------------------------------------- 复核 [3]
@pytest.mark.parametrize(
    "text",
    [
        "帮我找一下关于胸痛的资料",
        "帮我查一下咯血的原因",
        "帮我搜一下咯血的常见原因",
        "帮我查一下胸痛的资料",
        "帮我搜一下胸痛是什么病的资料",
    ],
)
def test_round195_review_help_prefix_educational_search_dropped(text):
    # 第195轮复核 [3]：检索/科普框架的「帮我查/找」问句不能误触发急症
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


def test_round195_review_help_prefix_bare_complaint_kept():
    assert _matches("帮我看看胸痛")
    assert _matches("医生，帮我看看咯血")


# ---------------------------------------------------------------- 复核 [4]
@pytest.mark.parametrize(
    "text",
    [
        "科普一下胸痛什么情况需要就医",
        "科普一下胸痛在什么情况下需要就医",
        "介绍一下咯血什么情况需要看急诊",
        "科普一下胸痛什么情况下需要挂急诊",
        "科普一下抽搐什么情况下需要就医",
        "问一下咯血什么情况需要就诊",
    ],
)
def test_round195_review_urgent_help_frames_not_help(text):
    # 第195轮复核 [4]：「什么情况需要就医」是科普框架，不算求助
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


def test_round195_review_urgent_help_real_request_still_kept():
    assert _matches("问一下咯血需要就医吗")
    assert _matches("问一下咯血需要看急诊吗")
    assert _matches("问一下咯血需要就诊吗")


# ---------------------------------------------------------------- 复核 [5]
@pytest.mark.parametrize(
    "text",
    [
        "一边手机看剧一边乏力",
        "一边手机看剧一边没劲",
        "一边手术一边说没力气",
        "一边吃饭一边腿发软",
        "一边看视频一边手发麻",
        "一边走路一边腿发软",
        "一边洗澡一边手发麻",
        "一边看手机一边手发麻",
    ],
)
def test_round195_review_stroke_yibian_conjunction_not_limb(text):
    # 第195轮复核 [5]：「一边…一边…」与手机/手术不按单侧肢体无力
    assert "单侧肢体无力" not in _matches(text), (text, _matches(text))


def test_round195_review_stroke_yibian_positive_kept():
    assert "单侧肢体无力" in _matches("一边手脚无力")
    assert "单侧肢体无力" in _matches("一边腿发软")
    assert "单侧肢体无力" in _matches("偏侧肢体无力")


# ---------------------------------------------------------------- 复核 [6]
def test_round195_review_edited_note_auto_reminder_tombstone_blocked(
    tmp_path,
):
    # 第195轮复核 [6]：只改过备注的自动提醒仍按系统提醒被墓碑/取消跳过
    st = _store(tmp_path, "r195_rev6")
    try:
        st._now = lambda: "2026-06-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00"
        )
        aid = int(appt["id"])
        rem = st.add_reminder(
            "复诊：高血压", "2026-06-19", note="复诊 2026-06-20",
            profile="妈妈", appointment_id=aid,
        )
        st.update_reminder(int(rem["id"]), note="手机提醒")
        backup = st.export_data()
        assert st.delete_reminder(int(rem["id"])) is True
        st._now = lambda: "2026-06-02T08:00:00"
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st.list_reminders(True) == []
        # 取消预约的 CSV 导入：备注被改写的自动提醒同样跳过
        st2 = _store(tmp_path, "r195_rev6b")
        st2._now = lambda: "2026-06-01T08:00:00"
        st2.save_profile("妈妈", {})
        ap2 = st2.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00"
        )
        aid2 = int(ap2["id"])
        st2.update_appointment_partial(aid2, status="cancelled")
        csv_row = {
            "id": 9, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": "2026-06-19", "session_id": "",
            "note": "记得空腹", "advance_days": 1,
            "repeat_days": 0, "repeat_until": "",
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid2, "done": 0,
        }
        assert st2.import_data({"reminders": [csv_row]})["reminders"] == 0
        assert st2.list_reminders(False) == []
        st2.close()
    finally:
        st.close()


# ---------------------------------------------------------------- 复核 [7]
def test_round195_review_inherited_metric_identity_edit_claim(tmp_path):
    # 第195轮复核 [7]：继承读数同档案同时改指标名与数值后重导本机备份
    # 仍认领存活行，不补插旧读数
    a = _store(tmp_path, "r195_rev7a")
    b = _store(tmp_path, "r195_rev7b")
    try:
        a._now = lambda: "2026-01-01T08:00:00"
        a.add_metric(
            "A", "temperature", 36.5,
            measured_at="2026-01-01T08:00", note="n1",
        )
        pay_a = a.export_data()
        b._now = lambda: "2026-01-02T08:00:00"
        assert b.import_data(copy.deepcopy(pay_a))["metrics"] == 1
        pay_b = b.export_data()
        b._now = lambda: "2026-01-03T08:00:00"
        b.update_metric(1, metric="weight", value1=37.2)
        assert b.import_data(copy.deepcopy(pay_b))["metrics"] == 0
        rows = b._conn.execute(
            "SELECT id, profile, metric, value1 FROM health_metrics"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["metric"], r["value1"])
            for r in rows
        ] == [(1, "A", "weight", 37.2)]
    finally:
        a.close()
        b.close()


# ---------------------------------------------------------------- 复核 [8]
def test_round195_review_dossier_timeline_calendar_message_dates(
    client_and_store,
):
    # 第195轮复核 [8]：档案导出/时间线/月历与总览同口径按消息日期
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "58"})
    today = date.today()
    d40 = (today - timedelta(days=40)).isoformat()
    d2 = (today - timedelta(days=2)).isoformat()
    _insert_legacy_session(store, "legacy-mom", "妈妈", d40, d2)
    store._conn.commit()
    dossier = client.get(
        "/api/health/dossier.md", params={"profile": "妈妈", "days": 30}
    ).text
    assert "暂无会诊记录" not in dossier
    assert "legacy" not in dossier and "头晕" in dossier
    timeline = client.get(
        "/api/timeline",
        params={"profile": "妈妈", "days": 30, "type": "consultation"},
    )
    assert timeline.status_code == 200
    events = timeline.json().get("events") or []
    assert any(
        e.get("type") == "consultation" and str(e.get("id")) == "legacy-mom"
        for e in events
    ), events
    month = today.strftime("%Y-%m")
    cal = client.get(
        "/api/health/calendar", params={"profile": "妈妈", "month": month}
    )
    assert cal.status_code == 200
    days_map = cal.json().get("days") or {}
    assert any(
        int((entry or {}).get("consultations") or 0) >= 1
        for entry in days_map.values()
    ), days_map


# ---------------------------------------------------------------- 复核 [9][10]
def test_round195_review_frontend_takeover_guarded_and_deeplink_helper():
    source = _app_js()
    # 复核 [9]：首屏恢复接管分支只对手工提交改写输入框/草稿
    start = source.index("const takeover = Boolean(\n      sessionId !== restoreSession")
    block = source[start:start + 2600]
    guard_pos = block.index("if (composerSubmit) {")
    input_pos = block.index("els.input.value = restoredText;")
    assert guard_pos < input_pos
    assert "if (takeover) {" in block
    # 复核 [10]：常用主诉深链放行与未渲染判定共享
    assert "function isUnrenderedDeepLink()" in source
    starters = source[source.index("els.starters.addEventListener('click'") :]
    starters = starters[:900]
    assert "!isUnrenderedDeepLink()" in starters


# ---------------------------------------------------------------- 复核 [11]
def test_round195_review_legacy_usage_export_import_idempotent(tmp_path):
    # 第195轮复核 [11]：旧库残留的已删档案用量流水在导出时清理，
    # 反复导出/导入自身备份保持幂等，不产生匿名重复流水
    store = _store(tmp_path, "r195_rev11")
    try:
        store._now = lambda: "2026-06-01T08:00:00"
        store.save_profile("妈妈", {"age": "50"})
        store.delete_profile("妈妈")
        store._conn.execute(
            "INSERT INTO usage_events(session_id, profile, prompt_tokens,"
            " completion_tokens, total_tokens, llm_calls, created_at)"
            " VALUES ('old', '妈妈', 1, 1, 2, 1, '2026-05-01T08:00:00')"
        )
        store._conn.commit()
        for _ in range(3):
            payload = store.export_data()
            assert payload.get("usage_events") == []
            result = store.import_data(copy.deepcopy(payload))
            assert result["usage_events"] == 0
        count = store._conn.execute(
            "SELECT COUNT(*) FROM usage_events"
        ).fetchone()[0]
        assert count == 0
    finally:
        store.close()


# ================================================================ 复核二回归
# ---------------------------------------------------------------- 复核二 [1]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续剧痛",
        "无发热、胸痛，持续剧痛三小时",
        "无发热、胸痛，一直剧痛",
        "无发热、胸痛，阵发性剧痛",
        "无发热、胸痛，偶尔剧痛",
        "无发热、胸痛，持续出冷汗",
        "无发热、胸痛，持续出汗",
        "无发热、胸痛，持续得非常厉害",
    ],
)
def test_round195_review2_enum_pain_degree_extra_positive(text):
    # 第195轮复核二 [1]：省略疼痛谓语的程度/出汗续句仍属阳性
    assert "胸痛" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- 复核二 [2]
def test_round195_review2_claim_sidecar_not_overwritten(tmp_path):
    # 第195轮复核二 [2]：认领不覆盖其它来源侧车，重导原来源备份仍幂等
    a = _store(tmp_path, "r195_r2a")
    b = _store(tmp_path, "r195_r2b")
    try:
        a._now = lambda: "2026-01-01T08:00:00"
        a.save_profile("A", {})
        a.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        pay_a = a.export_data()
        b._now = lambda: "2026-01-02T08:00:00"
        assert b.import_data(copy.deepcopy(pay_a))["allergies"] == 1
        pay_b = b.export_data()
        assert b.import_data(copy.deepcopy(pay_b))["allergies"] == 0
        b._now = lambda: "2026-01-03T08:00:00"
        b.update_allergy(
            1, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert b.import_data(copy.deepcopy(pay_a))["allergies"] == 0
        rows = b._conn.execute(
            "SELECT id, profile, substance FROM allergies"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["substance"]) for r in rows
        ] == [(1, "C", "花生酱")]
    finally:
        a.close()
        b.close()


# ---------------------------------------------------------------- 复核二 [3]
def test_round195_review2_tombstone_prescan_edited_auto_reminder(tmp_path):
    # 第195轮复核二 [3]：同一预约两条自动提醒、其一备注被改写且另一条
    # 已删写墓碑时，存活的自动提醒不能被墓碑吞掉
    today = datetime.now().date()
    d = str(today + timedelta(days=30))
    src = _store(tmp_path, "r195_r3src")
    tgt = _store(tmp_path, "r195_r3tgt")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {"age": "60"})
        visit = src.add_visit_record(
            "妈妈",
            visit_date=str(today - timedelta(days=16)),
            diagnosis="高血压",
            next_followup_date=d,
        )
        out = api_server._schedule_followup_sync(src, visit["id"])
        aid = int(out["appointment"]["id"])
        r1 = int(out["reminder"]["id"])
        appt_row = src._conn.execute(
            "SELECT title, scheduled_at FROM appointments WHERE id = ?",
            (aid,),
        ).fetchone()
        r2 = src.add_reminder(
            appt_row["title"], d, note=str(appt_row["scheduled_at"])[:16],
            profile="妈妈", appointment_id=aid,
        )
        src.update_reminder(int(r2["id"]), note="手机提醒")
        assert src.delete_reminder(r1) is True
        assert str(src.get_app_state(f"reminder_deleted_{aid}") or "") != ""
        payload = src.export_data()
        tgt._now = lambda: "2026-06-02T08:00:00"
        tgt.import_data(copy.deepcopy(payload))
        pending = tgt.list_reminders(False)
        assert any(int(r["id"]) == int(r2["id"]) or r["note"] == "手机提醒"
                   for r in pending), pending
    finally:
        src.close()
        tgt.close()


# ---------------------------------------------------------------- 复核二 [4][10]
def test_round195_review2_deleted_live_title_and_risk_fields(client_and_store):
    # 第195轮复核二 [4][10]：补入的删档续聊会话脱敏标题；补入的旧会话
    # 保留 risk_text 供 only_risk/月历告警/档案导出使用
    client, store = client_and_store
    today = date.today()
    d40 = (today - timedelta(days=40)).isoformat()
    d2 = (today - timedelta(days=2)).isoformat()
    _insert_legacy_session(store, "legacy-mom", "妈妈", d40, d2)
    store.save_profile("小明", {"age": "30"})
    store._conn.commit()
    store._now = lambda: f"{(today - timedelta(days=30)).isoformat()}T08:00:00"
    store.save_exchange(
        "s-live", "抑郁症的药能和布洛芬一起吃吗",
        "风险等级：高危", profile="小明",
    )
    assert store.delete_profile("小明") is True
    store._now = lambda: f"{(today - timedelta(days=20)).isoformat()}T08:00:00"
    store.save_exchange("s-live", "最近睡眠不好", "风险等级：低危", profile="")
    store._now = lambda: f"{(today - timedelta(days=2)).isoformat()}T08:00:00"
    store.save_exchange("s-live", "今天还有点不舒服", "风险等级：低危", profile="")
    events = client.get(
        "/api/timeline", params={"days": 7, "type": "consultation"}
    ).json().get("events") or []
    titles = [str(e.get("title") or "") for e in events]
    assert not any("抑郁症" in title for title in titles), titles
    assert any("最近睡眠不好" in title for title in titles), titles
    risk_events = client.get(
        "/api/timeline",
        params={"profile": "妈妈", "days": 7, "only_risk": True},
    ).json().get("events") or []
    assert any(str(e.get("id")) == "legacy-mom" for e in risk_events), risk_events
    cal = client.get(
        "/api/health/calendar",
        params={"profile": "妈妈", "month": today.strftime("%Y-%m")},
    ).json()
    assert int((cal.get("totals") or {}).get("alerts") or 0) >= 1, cal.get("totals")
    dossier = client.get(
        "/api/health/dossier.md", params={"profile": "妈妈", "days": 7}
    ).text
    assert "高危" in dossier


# ---------------------------------------------------------------- 复核二 [5]
@pytest.mark.parametrize(
    "text",
    [
        "I never take warfarin at night, on an empty stomach I feel nauseous, can I take ibuprofen?",
        "I never take warfarin in the morning, without food I get dizzy, can I take ibuprofen?",
    ],
)
def test_round195_review2_en_habit_condition_no_cross_clause(text):
    # 第195轮复核二 [5]：时间状语后逗号接另一分句条件不能豁免否认
    assert _alerts(text) == [], text


def test_round195_review2_en_habit_condition_triage_no_cross_clause():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "I never take warfarin at night, on an empty stomach I feel nauseous，今天头撞到门框"
    )


# ---------------------------------------------------------------- 复核二 [6]
@pytest.mark.parametrize(
    "text",
    [
        "科普一下胸痛哪些症状需要就医呢",
        "科普一下胸痛什么病需要看急诊呢",
        "科普一下什么程度的胸痛需要就医呢",
        "科普一下哪几种胸痛需要就医呢",
        "科普一下胸痛哪些症状需不需要就医呢",
    ],
)
def test_round195_review2_urgent_help_frame_nouns_not_help(text):
    # 第195轮复核二 [6]：疑问词与情态动词间带名词的科普框架不算求助
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


# ---------------------------------------------------------------- 复核二 [7]
@pytest.mark.parametrize(
    "text",
    [
        "一边吃饭，一边腿发软",
        "一边看视频，一边手发麻",
        "一边刷视频，一边身子发麻",
        "一边看电视，一边身子发麻",
    ],
)
def test_round195_review2_stroke_yibian_comma_conjunction(text):
    # 第195轮复核二 [7]：逗号分隔的「一边…，一边…」连词句式不是单侧
    assert "单侧肢体无力" not in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- 复核二 [8]
def test_round195_review2_manual_lookalike_with_date_note_kept(tmp_path):
    # 第195轮复核二 [8]：手工「复诊：带医保卡」带日期备注且预约标题不同，
    # 不能被墓碑当自动提醒吞掉
    tgt = _store(tmp_path, "r195_r8")
    try:
        tgt._now = lambda: "2026-06-01T08:00:00"
        tgt.save_profile("妈妈", {})
        tgt.add_appointment("妈妈", "复查", scheduled_at="2026-06-20T09:00")
        tgt.set_app_state("reminder_deleted_1", "2026-06-02T08:00:00")
        raw = {
            "id": 77, "profile": "妈妈", "title": "复诊：带医保卡",
            "due_at": "2026-06-19", "session_id": "",
            "note": "复诊 2026-06-20 带医保卡", "advance_days": 0,
            "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 1, "done": 0,
        }
        assert tgt.import_data({"reminders": [raw]})["reminders"] == 1
        assert [r["title"] for r in tgt.list_reminders(False)] == [
            "复诊：带医保卡"
        ]
    finally:
        tgt.close()


# ---------------------------------------------------------------- 复核二 [9]
def test_round195_review2_legacy_backup_row_edit_own_reimport(tmp_path):
    # 第195轮复核二 [9]：legacy 备份导入的行改挂+编辑后重导本机备份幂等
    a = _store(tmp_path, "r195_r9a")
    b = _store(tmp_path, "r195_r9b")
    try:
        a._now = lambda: "2026-01-01T08:00:00"
        a.save_profile("A", {})
        a.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        legacy = a.export_data()
        for key in ("source_id", "exported_at", "checksum"):
            legacy.pop(key, None)
        b._now = lambda: "2026-01-02T08:00:00"
        assert b.import_data(copy.deepcopy(legacy))["allergies"] == 1
        pay_b = b.export_data()
        b._now = lambda: "2026-01-03T08:00:00"
        b.update_allergy(
            1, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert b.import_data(copy.deepcopy(pay_b))["allergies"] == 0
        rows = b._conn.execute(
            "SELECT id, profile, substance FROM allergies"
        ).fetchall()
        assert [
            (int(r["id"]), r["profile"], r["substance"]) for r in rows
        ] == [(1, "C", "花生酱")]
    finally:
        a.close()
        b.close()


# ---------------------------------------------------------------- 复核二 [11]
def test_round195_review2_family_overview_latest_activity_consistent(
    client_and_store
):
    # 第195轮复核二 [11]：latest_at 与 last_activity 按全历史最新消息
    # 时间一致，不随 days 窗口变化而反转
    client, store = client_and_store
    today = datetime.now().date()
    d8 = (today - timedelta(days=8)).isoformat()
    d2 = (today - timedelta(days=2)).isoformat()
    d40 = (today - timedelta(days=40)).isoformat()
    store.save_profile("妈妈", {"age": "58"})
    store._conn.execute(
        "INSERT INTO sessions(id, title, created_at, updated_at,"
        " favorite, archived, tags, profile)"
        " VALUES (?, ?, ?, ?, 0, 0, '[]', ?)",
        ("s-8", "头晕", d8 + "T08:00:00", d8 + "T08:00:00", "妈妈"),
    )
    store._conn.execute(
        "INSERT INTO sessions(id, title, created_at, updated_at,"
        " favorite, archived, tags, profile)"
        " VALUES (?, ?, ?, ?, 0, 0, '[]', ?)",
        ("s-40", "咳嗽", d40 + "T08:00:00", d40 + "T08:00:00", "妈妈"),
    )
    store._conn.executemany(
        "INSERT INTO messages(session_id, role, content, metadata,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("s-8", "user", "头晕", "{}", d8 + "T08:00:00"),
            ("s-8", "assistant", "低危", "{}", d2 + "T08:00:00"),
            ("s-40", "user", "咳嗽", "{}", d40 + "T08:00:00"),
            ("s-40", "assistant", "低危", "{}", d8 + "T08:00:00"),
        ],
    )
    store._conn.commit()
    for days in (7, 30):
        mom = next(
            p for p in client.get(
                "/api/family/overview", params={"days": days}
            ).json()["profiles"] if p["name"] == "妈妈"
        )
        assert mom["last_activity"] == d2 + "T08:00:00", (days, mom)
        if days == 30:
            assert (
                mom["consultations"]["latest_at"] == d2 + "T08:00:00"
            ), mom["consultations"]
        else:
            assert mom["consultations"]["count"] == 1
    # 窗口外旧消息仍作为最近活动（days=7 时 8 天前消息）
    mom7 = next(
        p for p in client.get(
            "/api/family/overview", params={"days": 7}
        ).json()["profiles"] if p["name"] == "妈妈"
    )
    assert mom7["last_activity"] == d2 + "T08:00:00"


# ---------------------------------------------------------------- 复核二 [12]
def test_round195_review2_frontend_rejection_restores_empty_state():
    source = _app_js()
    assert "function restoreEmptyStateIfBlank()" in source
    start = source.index("async function send(question, composerSubmit = false)")
    end = source.index("\n  } catch (err) {", start)
    func = source[start:end]
    assert func.count("restoreEmptyStateIfBlank();") >= 5
    block_start = source.index(
        "if (deepLinkedSession || busy || takenOver) {"
    )
    block = source[block_start:block_start + 3000]
    restore_pos = block.index("restoreEmptyStateIfBlank();")
    # 空态恢复位于 composerSubmit 分支之后，程序化拒绝同样执行
    assert block.index("if (composerSubmit) {") < restore_pos
    assert "} else {" in block[:restore_pos]


# ================================================================ 复核三回归
# ---------------------------------------------------------------- 复核三 [1]
@pytest.mark.parametrize(
    "text",
    [
        "一边手动不了",
        "一边手动弹不得",
        "一边手突然动不了",
        "一边手已经动不了",
    ],
)
def test_round195_review3_yibian_hand_motion_positive(text):
    # 第195轮复核三 [1]：一边手 + 动不了/动弹不得 不能因排除词失配漏报
    assert "单侧肢体无力" in _matches(text), (text, _matches(text))


def test_round195_review3_yibian_hand_word_exclusions_kept():
    for text in ("一边手机看剧一边乏力", "一边手术一边说没力气"):
        assert "单侧肢体无力" not in _matches(text), text


# ---------------------------------------------------------------- 复核三 [2]
def test_round195_review3_renamed_appointment_tombstone_blocks(tmp_path):
    # 第195轮复核三 [2]：预约改名后旧备份里的自动提醒仍按备份原标题
    # 识别为自动提醒，删除墓碑继续拦截
    src = _store(tmp_path, "r195_r3_2src")
    tgt = _store(tmp_path, "r195_r3_2tgt")
    try:
        src._now = lambda: "2026-06-01T08:00:00"
        src.save_profile("妈妈", {})
        appt = src.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00"
        )
        src.add_reminder(
            "复诊：高血压", "2026-06-19", note="复诊 2026-06-20",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        backup = src.export_data()
        tgt._now = lambda: "2026-06-01T09:00:00"
        assert tgt.import_data(copy.deepcopy(backup))["reminders"] == 1
        tgt.update_appointment_partial(1, title="复诊：高血压（调整）")
        assert tgt.delete_reminder(1) is True
        assert str(tgt.get_app_state("reminder_deleted_1") or "") != ""
        assert tgt.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert tgt.list_reminders(False) == []
    finally:
        src.close()
        tgt.close()


# ---------------------------------------------------------------- 复核三 [3]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛，持续出虚汗",
        "无发热、胸痛，持续冒虚汗",
        "无发热、胸痛，持续流冷汗",
        "无发热、胸痛，持续全身冷汗",
        "无发热、胸痛，持续出大汗",
    ],
)
def test_round195_review3_enum_sweat_variants_positive(text):
    # 第195轮复核三 [3]：出汗类变体续句仍属阳性修饰
    assert "胸痛" in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- 复核三 [4]
@pytest.mark.parametrize("form", ["twice daily", "once daily", "three times daily"])
def test_round195_review3_en_habit_condition_daily_forms(form):
    # 第195轮复核三 [4]：twice daily/once daily 等频次同样豁免否认
    med = (
        f"I never take warfarin {form} without food,"
        " can I take ibuprofen?"
    )
    assert "华法林与非甾体抗炎药" in _alerts(med), med
    triage = (
        f"I never take warfarin {form} without food，今天头撞到门框"
    )
    assert "抗凝治疗期间头部外伤" in _matches(triage), triage


# ---------------------------------------------------------------- 复核三 [5]
@pytest.mark.parametrize(
    "text",
    [
        "帮我查一下胸痛诊疗指南",
        "帮我搜一下胸痛的最新指南",
        "帮我找一下胸痛相关的论文",
        "帮我查一下胸痛饮食禁忌",
        "帮我查一下胸痛护理方法",
        "帮我看看胸痛为啥",
    ],
)
def test_round195_review3_help_prefix_search_frames_dropped(text):
    # 第195轮复核三 [5]：指南/论文/饮食禁忌/护理方法等检索框架不触发急症
    assert patient_complaint_text(text) == "", text
    assert _matches(text) == [], text


# ---------------------------------------------------------------- 复核三 [6]
def test_round195_review3_legacy_sidecar_nonaligned_local_id(tmp_path):
    # 第195轮复核三 [6]：旧备份导入落在非对齐本地主键后，改挂+改名
    # 再重导本机备份仍认领存活行
    a = _store(tmp_path, "r195_r3_6a")
    b = _store(tmp_path, "r195_r3_6b")
    try:
        a._now = lambda: "2026-01-01T08:00:00"
        a.save_profile("A", {})
        a.add_allergy(
            "A", "花生", reaction="肿胀", severity="severe",
            noted_at="2026-01-02",
        )
        legacy = a.export_data()
        for key in ("source_id", "exported_at", "checksum"):
            legacy.pop(key, None)
        b._now = lambda: "2025-12-01T08:00:00"
        b.save_profile("A", {})
        b.add_allergy("A", "青霉素", noted_at="2025-12-01")
        b.add_allergy("A", "头孢", noted_at="2025-12-01")
        b._now = lambda: "2026-01-02T08:00:00"
        assert b.import_data(copy.deepcopy(legacy))["allergies"] == 1
        rows = b._conn.execute(
            "SELECT id, substance FROM allergies ORDER BY id"
        ).fetchall()
        new_id = next(
            int(r["id"]) for r in rows if r["substance"] == "花生"
        )
        assert new_id == 3, rows
        pay_b = b.export_data()
        b._now = lambda: "2026-01-03T08:00:00"
        b.update_allergy(
            new_id, profile="C", substance="花生酱", noted_at="2026-01-03"
        )
        assert b.import_data(copy.deepcopy(pay_b))["allergies"] == 0
        row = b._conn.execute(
            "SELECT profile, substance FROM allergies WHERE id = ?",
            (new_id,),
        ).fetchone()
        assert (row["profile"], row["substance"]) == ("C", "花生酱")
        count = b._conn.execute(
            "SELECT COUNT(*) FROM allergies"
        ).fetchone()[0]
        assert count == 3
    finally:
        a.close()
        b.close()


# ---------------------------------------------------------------- 复核三 [7]
def test_round195_review3_rename_chain_usage_cleanup(tmp_path):
    # 第195轮复核三 [7]：改名链旧名残留的用量流水随删档清理
    store = _store(tmp_path, "r195_r3_7")
    try:
        store._now = lambda: "2026-06-01T08:00:00"
        store.save_profile("妈妈", {"age": "50"})
        store.record_usage_event("s1", "妈妈", {"total_tokens": 30})
        assert store.rename_profile("妈妈", "母亲") == "母亲"
        store._now = lambda: "2026-06-02T08:00:00"
        store.record_usage_event("s2", "妈妈", {"total_tokens": 20})
        assert store.delete_profile("母亲") is True
        assert "妈妈" not in store.list_used_profile_names()
        exported = store.export_data()
        profiles = [
            item.get("profile") for item in exported.get("usage_events") or []
        ]
        assert "妈妈" not in profiles and "母亲" not in profiles, profiles
    finally:
        store.close()


# ---------------------------------------------------------------- 复核三 [8]
def test_round195_review3_message_between_risk_respects_window(
    client_and_store,
):
    # 第195轮复核三 [8]：补入会话的 risk_text 只取窗口内最新答复，
    # 不把窗口外旧高危答复当成近期风险
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "58"})
    today = date.today()
    d40 = (today - timedelta(days=40)).isoformat()
    d2 = (today - timedelta(days=2)).isoformat()
    store._conn.execute(
        "INSERT INTO sessions(id, title, created_at, updated_at,"
        " favorite, archived, tags, profile)"
        " VALUES (?, ?, ?, ?, 0, 0, '[]', ?)",
        ("legacy-risk", "头晕", d40 + "T08:00:00", d40 + "T08:00:00", "妈妈"),
    )
    store._conn.executemany(
        "INSERT INTO messages(session_id, role, content, metadata,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        [
            ("legacy-risk", "user", "头晕", "{}", d40 + "T08:00:00"),
            (
                "legacy-risk", "assistant",
                "综合风险等级：高危，请立即就医。", "{}",
                d40 + "T09:00:00",
            ),
            ("legacy-risk", "user", "今天有点流鼻涕", "{}", d2 + "T08:00:00"),
            (
                "legacy-risk", "assistant", "多喝水，注意休息。", "{}",
                d2 + "T09:00:00",
            ),
        ],
    )
    store._conn.commit()
    events = client.get(
        "/api/timeline",
        params={"profile": "妈妈", "days": 7, "only_risk": True},
    ).json().get("events") or []
    assert all(str(e.get("id")) != "legacy-risk" for e in events), events
    dossier = client.get(
        "/api/health/dossier.md", params={"profile": "妈妈", "days": 7}
    ).text
    assert "（高危）" not in dossier
    cal = client.get(
        "/api/health/calendar",
        params={"profile": "妈妈", "month": today.strftime("%Y-%m")},
    ).json()
    d2_day = (today - timedelta(days=2)).day
    days_map = cal.get("days") or {}
    entry = days_map.get(d2) or days_map.get(str(d2_day)) or {}
    assert int(entry.get("alerts") or 0) == 0, entry


# ---------------------------------------------------------------- 复核三 [9][10]
def test_round195_review3_frontend_launch_reuse_and_empty_state_helper():
    source = _app_js()
    sstart = source.index("async function startNewSession()")
    func = source[sstart:sstart + 900]
    assert "launchNewSessionRequested && creatingSessionPromise" in func
    assert "return Boolean(await creatingSessionPromise);" in func
    dstart = source.index("function discardRejectedInflightQuestion(question)")
    dblock = source[dstart:dstart + 600]
    assert "restoreEmptyStateIfBlank();" in dblock
    ustart = source.index("会话已绑定档案「")
    ublock = source[ustart:ustart + 1200]
    assert "restoreEmptyStateIfBlank();" in ublock
