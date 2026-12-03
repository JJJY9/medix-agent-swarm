# -*- coding: utf-8 -*-
"""第一百五十六轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"
WARFARIN = {"medications": "华法林 3mg 每日一次"}


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx=WARFARIN):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def _rem(rid, profile, title, note, due="2026-12-05", created=T, done=0,
         advance=1):
    return {"id": rid, "profile": profile, "title": title, "due_at": due,
            "session_id": "", "note": note, "advance_days": advance,
            "repeat_days": 0, "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": done,
            "created_at": created, "updated_at": created}


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "脑出血术后抽搐是怎么回事",
        "脑出血后一直抽搐是怎么回事",
        "突发脑出血是什么病",
        "刚刚脑出血是什么病",
        "脑出血术后抽搐是什么病",
        "硬膜下血肿术后抽搐怎么回事",
    ],
)
def test_hemorrhage_science_keeps_course_and_acute(text):
    # 词级病程/急性修饰/术后是患者语境，科普过滤不能整句删除
    # （第一百五十六轮 [1]）
    assert _red(text)["level"] == "emergency", text


def test_hemorrhage_science_pure_definition_stays_none():
    for text in (
        "脑出血是什么病",
        "脑出血是怎么回事",
        "脑出血的症状有哪些",
        "脑出血是怎么引起的",
    ):
        assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，脑袋出血是怎么回事",
        "吃华法林，脑门出血是怎么回事",
        "吃华法林，后脑勺出血是怎么回事",
    ],
)
def test_scalp_bleeding_kept_as_head_trauma(text):
    # 头皮部位词不是颅内病名：抗凝+头外伤急症不能丢
    # （第一百五十六轮 [2]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text
    assert "颅内出血" not in _matches(text), text


def test_scalp_bleeding_control():
    assert "抗凝治疗期间头部外伤" in _matches("吃华法林，脑袋出血了")


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("吐了好多血", "呕血"),
        ("咳出了好多血", "咯血"),
        ("咯了好多血", "咯血"),
        ("呕了好多血", "呕血"),
        ("吐了不少血", "呕血"),
        ("吐了一点点血", "呕血"),
        ("咳出一点点血", "咯血"),
    ],
)
def test_hemorrhage_colloquial_quantity(text, label):
    # 好/不少/一点点等口语量词同样构成呕血/咯血
    # （第一百五十六轮 [3]）
    assert label in _matches(text), text


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "CT说脑内没出血",
        "复查CT脑内没再出血",
        "脑内并未出血",
        "颅内没出血",
        "脑部没出血",
        "脑内没见出血",
        "硬膜外没血肿",
        "脑内没发现出血",
        "CT显示脑内未发现出血",
        "硬膜下未发现血肿",
        "脑内尚未出血",
        "脑部也未出血",
    ],
)
def test_intracranial_variant_negation_forms(text):
    # 裸「没/未」系列否认同为阴性报告（第一百五十六轮 [4]）
    assert _red(text)["level"] == "none", text


def test_intracranial_variant_positive_control():
    assert "颅内出血" in _matches("CT证实脑内出血")
    assert "颅内出血" in _matches("脑内少量出血")


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，没吃过布洛芬，吃火锅行吗",
        "我在吃华法林，没吃过布洛芬，吃火锅行不行",
        "我在吃华法林，没吃过布洛芬，能不能吃火锅",
        "我在吃华法林，没吃过布洛芬，可以吃火锅吗",
        "布洛芬没吃过，吃火锅行吗",
        "我在吃华法林，没吃过布洛芬，想吃点火锅可以吗",
    ],
)
def test_intent_food_target_word_orders(text):
    # 宾语在意图词之前或隔动词时同样是食物目标
    # （第一百五十六轮 [5]）
    assert _alerts(text) == [], text


def test_intent_medication_use_still_warns():
    for text in (
        "我在吃华法林，布洛芬没吃过，想吃一片可以吗",
        "我在吃华法林，没吃过布洛芬，能吃吗",
        "我在吃华法林，没吃过布洛芬，今天想吃火锅可以吗",
    ):
        expected = [] if "火锅" in text else ["华法林与非甾体抗炎药"]
        assert _alerts(text) == expected, text


def test_intent_other_drug_target_stays_silent():
    assert _alerts(
        "没吃过布洛芬，想吃一片对乙酰氨基酚可以吗"
    ) == []


# ---------------------------------------------------------------- [6]
def test_cross_profile_terminal_reminder_restores(tmp_path):
    # 另一成员的同秒终态提醒不能顶替被删记录
    # （第一百五十六轮 [6]）
    st = _store(tmp_path, "s6")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup_a = {"source_id": "A" * 32, "reminders": [
            _rem(1, "妈妈", "复查", "n2"),
        ]}
        backup_b = {"source_id": "B" * 32, "reminders": [
            _rem(1, "爸爸", "复查", "n2"),
        ]}
        assert st.import_data(copy.deepcopy(backup_a))["reminders"] == 1
        assert st.import_data(copy.deepcopy(backup_b))["reminders"] == 1
        rows = st._conn.execute(
            "SELECT id, profile FROM reminders ORDER BY id"
        ).fetchall()
        dad = next(int(r["id"]) for r in rows if r["profile"] == "爸爸")
        mom = next(int(r["id"]) for r in rows if r["profile"] == "妈妈")
        st._now = lambda: T2
        st.complete_reminder(dad)
        st.delete_reminder(mom)
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup_a))[
            "reminders"] == 1
        rows = st._conn.execute(
            "SELECT profile, done FROM reminders ORDER BY id"
        ).fetchall()
        assert sorted(
            (str(r["profile"]), int(r["done"])) for r in rows
        ) == [("妈妈", 0), ("爸爸", 1)]
    finally:
        st.close()


def test_cross_profile_terminal_medication_restores(tmp_path):
    st = _store(tmp_path, "s6b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})

        def med(profile, active):
            return {
                "id": 1, "profile": profile, "name": "阿司匹林",
                "dose": "100mg", "frequency": "每日一次", "note": "",
                "active": active,
                "stopped_at": "" if active else T,
                "stop_reason": "" if active else "医嘱停药",
                "created_at": T, "updated_at": T,
            }

        backup_a = {"source_id": "A" * 32, "medications": [
            med("妈妈", True),
        ]}
        backup_b = {"source_id": "B" * 32, "medications": [
            med("爸爸", False),
        ]}
        assert st.import_data(copy.deepcopy(backup_a))[
            "medications"] == 1
        assert st.import_data(copy.deepcopy(backup_b))[
            "medications"] == 1
        rows = st._conn.execute(
            "SELECT id, profile FROM medications ORDER BY id"
        ).fetchall()
        mom = next(int(r["id"]) for r in rows if r["profile"] == "妈妈")
        st.delete_medication(mom)
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup_a))[
            "medications"] == 1
        rows = st._conn.execute(
            "SELECT profile, active FROM medications ORDER BY id"
        ).fetchall()
        assert ("妈妈", 1) in [
            (str(r["profile"]), int(r["active"])) for r in rows
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
def test_duplicate_raw_id_reminder_restores(tmp_path):
    # 同备份重复主键：无 id 行不能借正主键兄弟的元数据认领
    # （第一百五十六轮 [7]）
    st = _store(tmp_path, "s7")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _rem(1, "妈妈", "喝水", "n1", due="2026-12-04", advance=0),
            _rem(1, "妈妈", "吃药", "n1", due="2026-12-04", advance=0),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, title FROM reminders ORDER BY id"
        ).fetchall()
        med = next(int(r["id"]) for r in rows if r["title"] == "吃药")
        st.delete_reminder(med)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        titles = sorted(
            str(r["title"]) for r in st._conn.execute(
                "SELECT title FROM reminders"
            ).fetchall()
        )
        assert titles == ["吃药", "喝水"], titles
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


def test_missing_id_reminder_restores(tmp_path):
    st = _store(tmp_path, "s7b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _rem(1, "妈妈", "喝水", "n1", due="2026-12-04", advance=0),
            {key: value for key, value in _rem(
                0, "妈妈", "吃药", "n1", due="2026-12-04", advance=0
            ).items() if key != "id"},
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, title FROM reminders ORDER BY id"
        ).fetchall()
        med = next(int(r["id"]) for r in rows if r["title"] == "吃药")
        st.delete_reminder(med)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        titles = sorted(
            str(r["title"]) for r in st._conn.execute(
                "SELECT title FROM reminders"
            ).fetchall()
        )
        assert titles == ["吃药", "喝水"], titles
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def _followup_backup(status):
    return {
        "source_id": "C" * 32,
        "visit_records": [{
            "id": 10, "profile": "妈妈", "visit_date": "2026-12-01",
            "diagnosis": "高血压", "department": "", "doctor": "",
            "facility": "", "advice": "", "prescription": "",
            "next_followup_date": "2026-12-20",
            "followup_appointment_id": 0, "followup_reminder_id": 40,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 30, "profile": "妈妈", "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": "2026-12-20T09:00", "status": status,
            "note": "由就诊记录 #10 自动创建", "owner_visit_id": 10,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 40, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": "2026-12-19", "session_id": "",
            "note": "复诊 2026-12-20", "advance_days": 1,
            "repeat_days": 0, "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }],
    }


@pytest.mark.parametrize("status", ["cancelled", "completed"])
def test_delete_historical_appointment_keeps_reminder(tmp_path, status):
    # 删除已取消/已完成的历史预约不是复诊计划变更
    # （第一百五十六轮 [8]）
    st = _store(tmp_path, f"s8-{status}")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = _followup_backup(status)
        if status == "completed":
            # 同日已完成的复诊在导入时清理脱钩 pending
            # （第一百六十九轮 [7]）；这里用不同日的历史预约
            # 验证删除历史预约本身不影响复诊提醒
            backup["appointments"][0]["scheduled_at"] = (
                "2026-11-01T09:00"
            )
        st.import_data(copy.deepcopy(backup))
        row = st._conn.execute(
            "SELECT id FROM appointments"
        ).fetchone()
        st.delete_appointment(int(row["id"]))
        reminders = st._conn.execute(
            "SELECT id FROM reminders"
        ).fetchall()
        assert len(reminders) == 1
        visit = st._conn.execute(
            "SELECT next_followup_date, followup_reminder_id"
            " FROM visit_records"
        ).fetchone()
        assert visit["next_followup_date"] == "2026-12-20"
        assert int(visit["followup_reminder_id"] or 0) > 0
    finally:
        st.close()


def test_delete_upcoming_plan_appointment_cleans_reminder(tmp_path):
    # 待就诊计划预约删除仍清理其脱钩复诊提醒（保留既有契约）
    st = _store(tmp_path, "s8c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(_followup_backup("upcoming")))
        row = st._conn.execute(
            "SELECT id FROM appointments"
        ).fetchone()
        st.delete_appointment(int(row["id"]))
        assert st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0] == 0
        visit = st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records"
        ).fetchone()
        assert int(visit["followup_reminder_id"] or 0) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9][11][13]
def test_web_delete_draft_kept_until_success():
    # DELETE 失败时暂存槽必须保留；成功后才移除并放回
    # （第一百五十六轮 [9][11]）
    source = _app_js()
    start = source.index("async function deleteHistory(item)")
    end = source.index("async function renameHistory", start)
    block = source[start:end]
    assert "collectSessionDraftTexts([item.id])" in block
    fetch_at = block.index("await fetch(")
    drop_at = block.index("dropSessionDraftSlots([item.id])")
    assert drop_at > fetch_at
    assert block.index("if (!res.ok) throw") < drop_at
    assert "restoreDeletedDraftTexts(deletedDrafts)" in block


def test_web_bulk_delete_recovers_deferred_drafts():
    # 批量删除同样保全各会话暂存草稿（第一百五十六轮 [13]）
    source = _app_js()
    start = source.index("async function bulkDelete(")
    end = source.index("/* ---------- 会诊对比", start)
    block = source[start:end]
    assert "collectSessionDraftTexts(ids)" in block
    assert "dropSessionDraftSlots(ids)" in block
    assert "restoreDeletedDraftTexts(deletedDrafts)" in block
    assert block.index(
        "postBulkSessions"
    ) < block.index("dropSessionDraftSlots(ids)")
    helpers = source[
        source.index("function collectSessionDraftTexts"):
        source.index("async function deleteHistory")
    ]
    assert "function restoreDeletedDraftTexts" in helpers
    assert "UNASSIGNED_DRAFT_PROFILE" in helpers
    assert "hadDraft" in helpers
