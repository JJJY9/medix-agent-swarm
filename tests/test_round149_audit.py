# -*- coding: utf-8 -*-
"""第一百四十九轮审查修复的回归测试。"""
import copy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-02T10:00:00"
WARFARIN = {"age": "35", "medications": "华法林 3mg 每日一次"}


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _d(days):
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了半年，现在每天早上吃一片，今天头撞到门框",
        "华法林停了半年，现在每天一片，今天头撞到门框",
        "华法林停了半年，现在一天两片，今天头撞到门框",
        "华法林停了半年，现在每晚吃一片，今天头撞到门框",
    ],
)
def test_restart_with_time_or_dose(text):
    # 时段词/纯剂量的当前续用不能丢抗凝状态（第一百四十九轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_restart_dose_medication_safety():
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在每天一片，能吃布洛芬吗", {}
    )
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在每天早上吃一片，能吃布洛芬吗", {}
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "怀孕了，分泌物是咖啡色的",
        "怀孕了，分泌物呈褐色",
        "孕7周，分泌物有点粉色",
        "孕7周，分泌物为暗红色",
    ],
)
def test_discharge_inverted_word_order(text):
    # 分泌物倒装语序同样是孕产期出血（第一百四十九轮 [2]）
    assert "孕产期出血" in _matches(text), text


def test_discharge_control():
    assert "孕产期出血" in _matches("怀孕8周，有褐色分泌物")


# ---------------------------------------------------------------- [3]
def _rem_record(rid, profile, title, due="2026-12-02", note="",
                advance=0, done=0, created=T, session_id=""):
    return {
        "id": rid, "profile": profile, "title": title, "due_at": due,
        "session_id": session_id, "note": note, "advance_days": advance,
        "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
        "medication_id": 0, "vaccination_id": 0, "appointment_id": 0,
        "done": done, "created_at": created, "updated_at": created,
    }


def test_foreign_backup_local_edited_row_not_claimed(tmp_path):
    # 外来源备份导入时，本地新建的编辑同秒行不能认领备份记录
    # （第一百四十九轮 [3]）
    src = _store(tmp_path, "src3")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-09", note="n1",
                         profile="妈妈", advance_days=1)
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst3")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st._now = lambda: "2026-05-01T08:00:00"
        st.add_reminder("无关", "2026-05-01", note="x", profile="妈妈")
        st._now = lambda: T
        st.add_reminder("喝水", "2026-12-09", note="n1", profile="爸爸",
                        advance_days=1)
        st._now = lambda: T2
        rid = st._conn.execute(
            "SELECT id FROM reminders WHERE title='喝水'"
        ).fetchone()[0]
        st.update_reminder(int(rid), note="zz")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            (str(r["profile"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT profile, note FROM reminders").fetchall()
        )
        assert ("妈妈", "n1") in notes, notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，后脑勺被楼上掉下来的花盆砸得直流血",
        "我在吃华法林，后脑勺被楼上掉下来的花盆砸出血了",
        "我在吃华法林，后脑勺被楼上掉下来的花盆砸晕了",
        "我在吃华法林，脑袋被楼上掉下来的砖头撞得嗡嗡响",
        "我在吃华法林，后脑勺被小巷里冲出来的电动车撞翻",
    ],
)
def test_head_trauma_long_agent_result_complement(text):
    # 长施事+结果补语不能漏检（第一百四十九轮 [4]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "I no longer take warfarin, 今天头撞到门框",
        "I stopped warfarin last month, 今天头撞到门框",
        "I stopped warfarin last year, 今天头撞到门框",
    ],
)
def test_english_stop_phrases(text):
    # 英文 no longer take / last month 与中文同口径
    # （第一百四十九轮 [5]）
    assert _red(text)["level"] == "none", text


def test_english_no_longer_take_medication_safety():
    assert _alerts(
        "I no longer take warfarin, can I take ibuprofen?", {}
    ) == []


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    ["发烧是什么病", "发热是什么原因", "发烧是一种症状吗"],
)
def test_fever_science_question_not_patient(text):
    # 无主体/读数的发热科普问句不是患者主诉（第一百四十九轮 [6]）
    assert _red(text, {"age": "2个月"})["level"] == "none", text
    assert _red(text, {"history": "白血病，化疗中"})["level"] == "none"


def test_fever_with_subject_still_kept():
    assert "3 个月以下婴儿发热" in _matches(
        "婴儿发烧是什么病", {"age": "2个月"}
    )
    assert "免疫功能低下伴发热" in _matches(
        "我在吃甲氨蝶呤，发烧是什么病", {"history": "化疗中"}
    )


# ---------------------------------------------------------------- [7]
def test_foreign_backup_reimport_restores_deleted(tmp_path):
    # 外来源备份重导必须恢复被删记录（第一百四十九轮 [7]）
    src = _store(tmp_path, "src7")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        r = src.add_reminder("喝水", "2026-12-03", note="",
                             profile="妈妈")
        src.complete_reminder(int(r["id"]))
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst7")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_reminder("喝水", "2026-12-02", note="", profile="妈妈",
                        advance_days=1)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rid2 = st._conn.execute(
            "SELECT id FROM reminders WHERE due_at='2026-12-03'"
        ).fetchone()[0]
        st.delete_reminder(int(rid2), False)
        st._now = lambda: T2
        rid1 = st._conn.execute(
            "SELECT id FROM reminders WHERE due_at='2026-12-02'"
        ).fetchone()[0]
        st.update_reminder(int(rid1), title="改名")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        due = sorted(
            str(r["due_at"])
            for r in st._conn.execute(
                "SELECT due_at FROM reminders").fetchall()
        )
        assert "2026-12-03" in due, due
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    store = SessionStore(str(tmp_path / "api.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


def test_restore_tombstone_applies_when_plan_is_current(client_and_store):
    # 墓碑计划日等于当前计划日时墓碑生效，不能保留旧计划提醒
    # （第一百四十九轮 [8]）
    _client, st = client_and_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    day = "2027-01-01"
    old_day = "2026-12-07"
    v = st.add_visit_record("妈妈", visit_date="2026-12-01",
                            diagnosis="高血压", next_followup_date=day)
    vid = int(v["id"])
    appt = st.add_appointment(
        "妈妈", "复诊：高血压", scheduled_at=day + "T09:00",
        note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=vid)
    aid = int(appt["id"])
    r2 = st.add_reminder("复诊：高血压", day, note=f"复诊 {day} 内科",
                         profile="妈妈", appointment_id=aid)
    st.set_visit_followup_links(vid, aid, int(r2["id"]))
    st.delete_reminder(int(r2["id"]))
    assert st.get_app_state(f"reminder_deleted_plan_{aid}") == day
    st.update_appointment_partial(aid, status="cancelled")
    rold = st.add_reminder("复诊：高血压", "2026-12-06",
                           note=f"复诊 {old_day}", profile="妈妈")
    st._conn.execute(
        "UPDATE visit_records SET followup_reminder_id = ?,"
        " followup_appointment_id = 0 WHERE id = ?",
        (int(rold["id"]), vid))
    st.update_appointment_partial(aid, status="upcoming")
    left = st._conn.execute(
        "SELECT id FROM reminders").fetchall()
    links = st._conn.execute(
        "SELECT followup_appointment_id, followup_reminder_id"
        " FROM visit_records WHERE id=?", (vid,)).fetchone()
    assert left == [], [tuple(r) for r in left]
    assert int(links["followup_appointment_id"] or 0) == 1
    assert int(links["followup_reminder_id"] or 0) == 0


# ---------------------------------------------------------------- [9]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_attempt_time_reconciliation():
    # 失败/停止重试携带尝试时刻，baseline=0 对账只认该时刻之后的
    # 同文本问答（第一百四十九轮 [9]）
    source = _app_js()
    send_block = source[
        source.index("async function send("):source.index(
            # 第195轮 [17]：send 新增多处 composerSubmit 守卫，窗口相应放宽
            "async function send(") + 46000
    ]
    assert "const attemptStartedAt = Date.now();" in send_block
    assert "startedAt: attemptStartedAt," in send_block
    restore_start = source.index("async function restoreCurrentSession(")
    restore_sig = source[restore_start:restore_start + 300]
    assert "notBeforeMs = 0" in restore_sig
    restore_block = source[restore_start:restore_start + 24000]
    assert "const attemptFresh = Boolean(" in restore_block
    assert "notBeforeMs - 5000" in restore_block
    assert "inflightCutoff = at - 5000" in source


# ---------------------------------------------------------------- [10]
def test_backup_reuse_never_deletes_preexisting_reminder(tmp_path):
    # 备份导入的复用映射不能把导入前既有提醒写进删除白名单
    # （第一百四十九轮 [10]）
    st = _store(tmp_path, "s10")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        day = "2027-02-01"
        v = st.add_visit_record("妈妈", visit_date="2026-12-01",
                                diagnosis="高血压", next_followup_date=day)
        vid = int(v["id"])
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=day + "T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=0)
        aid = int(a["id"])
        r = st.add_reminder("复诊：高血压", day, note=f"复诊 {day} 内科",
                            profile="妈妈", appointment_id=aid)
        rid = int(r["id"])
        forged = {
            "visit_records": [{
                "id": vid, "profile": "妈妈", "appointment_id": 0,
                "visit_date": "2026-12-01", "department": "",
                "doctor": "", "facility": "", "diagnosis": "高血压",
                "advice": "", "prescription": "",
                "next_followup_date": day,
                "followup_appointment_id": 0, "followup_reminder_id": 0,
                "note": "", "created_at": T, "updated_at": T,
            }],
            "appointments": [{
                "id": aid, "profile": "妈妈", "title": "复诊：高血压",
                "department": "", "doctor": "", "location": "",
                "scheduled_at": day + "T09:00", "status": "upcoming",
                "note": f"由就诊记录 #{vid} 自动创建",
                "owner_visit_id": 0, "created_at": T, "updated_at": T,
            }, {
                "id": 99, "profile": "妈妈", "title": "复诊：高血压",
                "department": "", "doctor": "", "location": "",
                "scheduled_at": day + "T09:00", "status": "upcoming",
                "note": f"由就诊记录 #{vid} 自动创建",
                "owner_visit_id": vid, "created_at": T, "updated_at": T,
            }],
            "reminders": [{
                "id": 999, "profile": "妈妈", "title": "复诊：高血压",
                "due_at": day, "session_id": "",
                "note": "复诊 " + day, "advance_days": 0,
                "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
                "medication_id": 0, "vaccination_id": 0,
                "appointment_id": aid, "done": 0,
                "created_at": "2026-06-01T09:00:00",
                "updated_at": "2026-06-01T09:00:00",
            }],
        }
        st.import_data(copy.deepcopy(forged))
        survived = st._conn.execute(
            "SELECT id FROM reminders WHERE id = ?", (rid,)
        ).fetchone()
        assert survived is not None, "导入前既有提醒被备份删除"
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "一直想怀上孩子，现在阴道出血",
        "备孕中，希望能怀上，现在阴道出血",
        "之前以为自己怀上了，结果没有，现在阴道出血",
        "之前以为怀上了，结果是月经，现在阴道出血",
    ],
)
def test_pregnancy_intent_or_assumption_not_current(text):
    # 备孕意图/假设-否定不是当前妊娠（第一百四十九轮 [11]）
    assert _red(text)["level"] == "none", text


def test_pregnancy_intent_control():
    assert _red("打算怀孕，阴道出血")["level"] == "none"
    assert "孕产期出血" in _matches("我现在怀孕了，下面出血")


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "去年没发现怀孕，现在阴道出血",
        "前年不知道怀孕，后来才知道，现在见红",
        "早先不知道自己怀孕，现在阴道出血",
    ],
)
def test_long_ago_discovery_not_current_pregnancy(text):
    # 跨年发现语按既往史处理（第一百四十九轮 [12]）
    assert _red(text)["level"] == "none", text


def test_recent_discovery_still_pregnancy():
    assert "孕产期出血" in _matches("之前没发现怀孕，现在阴道出血")


# ---------------------------------------------------------------- [13]
def test_duplicate_auto_appointment_reimport_idempotent(tmp_path):
    # 同一就诊两条自动预约（一条备注被改写）：重导不得补插重复
    # （第一百四十九轮 [13]）
    backup = {
        "visit_records": [{
            "id": 2, "profile": "妈妈", "appointment_id": 0,
            "visit_date": "2026-12-01", "department": "", "doctor": "",
            "facility": "", "diagnosis": "高血压", "advice": "",
            "prescription": "", "next_followup_date": "2026-12-12",
            "followup_appointment_id": 4, "followup_reminder_id": 4,
            "note": "", "created_at": "2026-12-01T10:00:00",
            "updated_at": "2026-12-01T10:00:00",
        }],
        "appointments": [
            {"id": 1, "profile": "妈妈", "title": "复诊：高血压",
             "department": "", "doctor": "", "location": "",
             "scheduled_at": "2026-12-12T09:00", "status": "upcoming",
             "note": "由就诊记录 #2 自动创建", "owner_visit_id": 2,
             "created_at": "2026-12-01T10:00:03",
             "updated_at": "2026-12-01T10:00:03"},
            {"id": 4, "profile": "妈妈", "title": "复诊：高血压",
             "department": "", "doctor": "", "location": "",
             "scheduled_at": "2026-12-12T09:00", "status": "upcoming",
             "note": "备注A", "owner_visit_id": 2,
             "created_at": "2026-12-01T10:00:18",
             "updated_at": "2026-12-01T10:00:18"},
        ],
        "reminders": [{
            "id": 4, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": "2026-12-11", "session_id": "",
            "note": "复诊 2026-12-12", "advance_days": 0,
            "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 4, "done": 0,
            "created_at": "2026-12-01T10:00:18",
            "updated_at": "2026-12-01T10:00:18",
        }],
    }
    st = _store(tmp_path, "s13")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        first = st.import_data(copy.deepcopy(backup))["appointments"]
        assert first == 2
        second = st.import_data(copy.deepcopy(backup))["appointments"]
        assert second == 0
        count = st._conn.execute(
            "SELECT COUNT(*) FROM appointments").fetchone()[0]
        assert count == 2
        upcoming = [
            tuple(r) for r in st._conn.execute(
                "SELECT id, note FROM appointments"
                " WHERE status = 'upcoming'"
            ).fetchall()
        ]
        assert len(upcoming) == 2, upcoming
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_future_vaccination_keeps_overdue(client_and_store):
    # 明天日期的接种不能清掉前一剂真实逾期（第一百四十九轮 [14]）
    client, st = client_and_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    assert client.post("/api/vaccinations", json={
        "profile": "妈妈", "vaccine_name": "流感疫苗", "dose_number": 1,
        "vaccinated_at": "2025-12-01", "next_due": "2026-11-01",
    }).status_code in (200, 201)
    first = client.get("/api/family/overview", params={"days": 7})
    assert "疫苗逾期" in first.json()["profiles"][0]["attention"]["label"]
    assert client.post("/api/vaccinations", json={
        "profile": "妈妈", "vaccine_name": "流感疫苗", "dose_number": 2,
        "vaccinated_at": _d(1),
    }).status_code in (200, 201)
    second = client.get("/api/family/overview", params={"days": 7})
    member = second.json()["profiles"][0]
    assert "疫苗逾期" in member["attention"]["label"]
    assert int(member["vaccinations"]["count"]) == 1
    assert int(member["vaccinations"]["overdue"]) == 1


def test_future_only_vaccination_no_member_card(client_and_store):
    client, _st = client_and_store
    assert client.post("/api/vaccinations", json={
        "profile": "", "vaccine_name": "流感疫苗", "dose_number": 1,
        "vaccinated_at": _d(1),
    }).status_code in (200, 201)
    overview = client.get("/api/family/overview", params={"days": 7})
    assert overview.json()["profiles"] == []


# ---------------------------------------------------------------- [15]
@pytest.mark.parametrize(
    "text",
    [
        "我在化疗，食管烧起来了",
        "我在化疗，肚子一直烧",
        "我在化疗，上腹部一直烧",
        "我在化疗，咽部一直在烧",
    ],
)
def test_burn_sites_not_fever(text):
    # 食管/肚子等烧灼语境同样不是发热（第一百四十九轮 [15]）
    assert _red(text, {"history": "化疗"})["level"] == "none", text
