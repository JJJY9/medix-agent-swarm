# -*- coding: utf-8 -*-
"""第一百三十六轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import (
    _patient_medication_text,
    check_medication_safety,
)
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore, _backup_checksum

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"
WARFARIN = {"age": "35", "medications": "华法林 3mg 每日一次"}


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _titles(result):
    return [a.get("title") for a in result.get("alerts") or []]


def _warned(text, ctx=None):
    result = check_medication_safety(text, ctx or WARFARIN)
    return "华法林与非甾体抗炎药" in _titles(result)


@pytest.fixture
def patched_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("MEDIX_SKIP_WARMUP", "1")
    st = _store(tmp_path, "st")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    try:
        yield st
    finally:
        st.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在又有点疼了",
        "呼吸困难没有了，刚才又有点喘",
        "胸痛没有了，后来又隐隐作痛",
        "胸痛没有了，现在又稍微有点疼",
        "胸痛没有了，现在又开始有点疼了",
    ],
)
def test_recurrence_with_degree_adverb(text):
    # 复发词与症状谓语之间允许程度副词（第一百三十六轮 [1]）
    assert _red(text)["level"] == "emergency", text


@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，我又开始跑步了",
        "胸痛没有了，又复查了心电图一切正常",
        "胸痛已经没有了，他又去上班了",
    ],
)
def test_unrelated_you_still_not_recurrence(text):
    assert _red(text)["level"] != "emergency", text


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，要预防复发",
        "胸痛没有了，现在没有复发",
        "胸痛没有了，别复发就行",
    ],
)
def test_negated_relapse_keeps_resolved(text):
    # 「没有复发/预防复发」是已缓解，不撤销后置否定
    # （第一百三十六轮 [12]）
    assert _red(text)["level"] != "emergency", text


def test_relapse_without_negation_still_recurrence():
    assert _red("胸痛没有了，今天又犯了")["level"] == "emergency"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "咯血了是什么病",
        "抽搐了是什么病",
        "吐血了是什么病",
        "胸口疼了是什么病",
        "黑便了是什么病",
        "呼吸困难了是什么病",
    ],
)
def test_bare_le_definition_is_complaint(text):
    # 症状词 + 裸「了」是事件已发生，不是纯术语解释
    # （第一百三十六轮 [2]）
    assert _red(text)["level"] == "emergency", text


def test_pure_definition_term_control():
    assert _red("胸痛是什么病")["level"] != "emergency"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "我胸口还疼",
        "胸口还是很疼",
        "心口还是疼",
        "胸口又疼了",
        "胸口反复疼",
    ],
)
def test_chest_pain_modifier_variants(text):
    # 插入修饰补 还/又/再/反复 等口语副词（第一百三十六轮 [3]）
    assert _red(text)["level"] == "emergency", text


def test_chest_pain_control():
    assert _red("胸口有点疼")["level"] == "emergency"


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "最近大便有点干，试纸两条杠，今天阴道出血",
        "血糖偏高，试纸两条杠，今天阴道出血",
        "上周打了流感疫苗，试纸两条杠，今天见红",
    ],
)
def test_pregnancy_strip_pre_clause_own_condition(text):
    # 试纸前置跨分句的自身状况不是非孕语境（第一百三十六轮 [5]）
    assert _red(text)["level"] == "emergency", text


@pytest.mark.parametrize(
    "text",
    [
        "新冠抗原检测结果昨天就出来了，试纸两条杠，今天阴道出血",
        "排卵试纸两条杠，今天阴道出血",
        "测了血糖，试纸两条杠，今天阴道出血",
    ],
)
def test_pregnancy_strip_pre_clause_test_object(text):
    assert _red(text)["level"] != "emergency", text


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "两礼拜前做了剖宫产，今天阴道出血",
        "剖宫产两礼拜了，今天阴道出血",
        "两个礼拜前做了剖宫产，今天阴道出血",
    ],
)
def test_caesarean_week_colloquial_unit(text):
    # 剖宫产近期状态的周单位同样识别「礼拜」
    # （第一百三十六轮 [6]）
    assert _red(text)["level"] == "emergency", text


def test_caesarean_week_control():
    assert _red("两星期前做了剖宫产，今天阴道出血")["level"] == "emergency"


# ---------------------------------------------------------------- [7][11]
@pytest.mark.parametrize(
    "text",
    [
        "我给孩子洗完澡后吃了布洛芬",
        "我给宝宝冲奶粉时吃了布洛芬",
        "我给孩子做完饭吃了布洛芬",
        "我给孩子换完尿布吃了布洛芬",
        "我接孩子放学后吃了布洛芬",
        "我送孩子上学后吃了布洛芬",
        "我把孩子送到学校后吃了布洛芬",
        "我送孩子去医院时自己吃了布洛芬",
    ],
)
def test_child_care_time_clause_self_medication(text):
    # 照护孩子的时间状语按患者时间处理（第一百三十六轮 [7][11]）
    assert _warned(text), text


def test_child_care_time_clause_controls():
    assert _warned("我给孩子喂完奶后吃了布洛芬")
    assert _warned("我带孩子去医院后吃了布洛芬")
    assert not _warned("哄孩子吃了布洛芬")


def test_patient_medication_text_keeps_care_clause():
    text = _patient_medication_text(
        "华法林；我接孩子放学后吃了布洛芬", {"age": "35"}
    )
    assert "布洛芬" in text, text


# ---------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "text",
    [
        "我给我家宝宝吃布洛芬了",
        "我给我家娃吃布洛芬了",
        "我给我家小孩吃布洛芬了",
        "我让我的孩子吃布洛芬了",
    ],
)
def test_family_relay_capture_head_stripped(text):
    # 捕获段先剥离「我/家/的」定语再匹配家属称谓
    # （第一百三十六轮 [13]）
    assert not _warned(text), text


def test_family_relay_controls():
    assert not _warned("我给我孩子吃布洛芬了")
    assert _warned("我老婆给我吃了华法林，能吃布洛芬吗", {"age": "52"})


# ---------------------------------------------------------------- [4]
def test_import_followup_reminder_not_cross_linked(tmp_path):
    # 导入回填就诊链接时，提醒属于另一条预约则不改写就诊链接
    # （第一百三十六轮 [4]）
    st = _store(tmp_path, "d4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        a9 = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-31T09:00",
            status="upcoming",
        )
        a5 = st.add_appointment(
            "妈妈", "复诊：复查", scheduled_at="2026-12-20T09:00",
            status="upcoming",
        )
        visit = st.add_visit_record(
            "妈妈", visit_date="2026-05-01", diagnosis="高血压",
        )
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE visit_records SET followup_appointment_id = ?"
                " WHERE id = ?", (int(a9["id"]), int(visit["id"])),
            )
        backup = {
            "visit_records": [{
                "id": 1, "profile": "妈妈", "visit_date": "2026-05-01",
                "diagnosis": "高血压", "department": "", "doctor": "",
                "next_followup_date": "2026-12-31",
                "followup_appointment_id": int(a5["id"]),
                "followup_reminder_id": 2,
                "created_at": T, "updated_at": T,
            }],
            "appointments": [{
                "id": 2, "profile": "妈妈", "title": "复诊：复查",
                "scheduled_at": "2026-12-20T09:00",
                "status": "upcoming", "note": "", "department": "",
                "doctor": "", "location": "", "owner_visit_id": 0,
                "created_at": T, "updated_at": T,
            }],
            "reminders": [{
                "id": 2, "profile": "妈妈", "title": "复诊：复查",
                "due_at": "2026-12-19", "note": "复诊 2026-12-20",
                "advance_days": 0, "repeat_days": 0,
                "repeat_until": "", "done": 0, "appointment_id": 2,
                "created_at": T, "updated_at": T,
            }],
        }
        backup["checksum"] = _backup_checksum(backup)
        st.import_data(backup)
        row = st._conn.execute(
            "SELECT followup_appointment_id, followup_reminder_id"
            " FROM visit_records WHERE id = ?", (int(visit["id"]),),
        ).fetchone()
        assert int(row["followup_appointment_id"]) == int(a9["id"])
        assert int(row["followup_reminder_id"]) == 0
        reminder = st._conn.execute(
            "SELECT appointment_id FROM reminders WHERE title = ?",
            ("复诊：复查",),
        ).fetchone()
        assert int(reminder["appointment_id"]) == int(a5["id"])
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_duplicate_ids_import_idempotent(tmp_path):
    # 同备份重复主键去重后的合成行二次导入必须幂等
    # （第一百三十六轮 [8]）
    src = _store(tmp_path, "s8")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-01", note="", profile="妈妈",
                         advance_days=0)
        src.add_reminder("复查", "2026-12-01", note="", profile="妈妈",
                         advance_days=1)
        src.add_reminder("复查", "2026-12-01", note="n1", profile="妈妈",
                         advance_days=1)
        backup = src.export_data()
    finally:
        src.close()
    rem = backup["reminders"]
    rem[0]["id"] = 1
    rem[1]["id"] = 2
    rem[2]["id"] = 2
    backup["checksum"] = _backup_checksum(backup)
    st = _store(tmp_path, "d8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        counts = [
            st.import_data(copy.deepcopy(backup))["reminders"]
            for _ in range(3)
        ]
        assert counts == [3, 0, 0], counts
    finally:
        st.close()


def test_duplicate_ids_medications_idempotent(tmp_path):
    src = _store(tmp_path, "s8m")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        for note in ("", "", "n1"):
            src.add_medication(
                "妈妈", "阿司匹林", "50mg", "每日两次", note=note
            )
        backup = src.export_data()
    finally:
        src.close()
    meds = backup["medications"]
    meds[0]["id"] = 1
    meds[1]["id"] = 2
    meds[2]["id"] = 2
    backup["checksum"] = _backup_checksum(backup)
    st = _store(tmp_path, "d8m")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        assert st.import_data(copy.deepcopy(backup))["medications"] == 3
        assert st.import_data(copy.deepcopy(backup))["medications"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_reactivated_medication_restore_idempotent(tmp_path):
    # 重新启用改写 started_at 后，二次恢复旧备份不补插停药副本
    # （第一百三十六轮 [9]）
    st = _store(tmp_path, "d9")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        m1 = st.add_medication("妈妈", "阿司匹林", "50mg", "每日两次",
                               note="n1e", active=False)
        m2 = st.add_medication("妈妈", "阿司匹林", "50mg", "每日两次",
                               note="n1ex", active=True)
        m3 = st.add_medication("妈妈", "阿司匹林", "50mg", "每日一次",
                               note="n1", active=False)
        backup = st.export_data()
        st._now = lambda: T2
        st.update_medication(int(m1["id"]), active=True)
        st.update_medication(int(m3["id"]), profile="爸爸")
        st.delete_medication(int(m2["id"]))
        st._now = lambda: T
        counts = [
            st.import_data(copy.deepcopy(backup))["medications"]
            for _ in range(3)
        ]
        assert counts == [1, 0, 0], counts
        rows = st._conn.execute(
            "SELECT note FROM medications"
        ).fetchall()
        assert sorted(str(r["note"]) for r in rows) == [
            "n1", "n1e", "n1ex",
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_unassigned_metric_target_counts_as_record(tmp_path):
    # 仅设置「未指定」指标目标时家庭档案导出不应报暂无档案
    # （第一百三十六轮 [14]）
    st = _store(tmp_path, "d14")
    try:
        st.set_metric_target("", "steps", 8000)
        assert st.has_unassigned_records(30) is True
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_schedule_followup_skips_foreign_linked_appointment(
    tmp_path, monkeypatch
):
    # 已被其它就诊链接的无归属共享预约不能被复用改期
    # （第一百三十六轮 [10]）
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    st = _store(tmp_path, "d10")
    monkeypatch.setattr(memory, "get_session_store", lambda: st)
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        visit1 = st.add_visit_record(
            "妈妈", visit_date="2026-05-01", diagnosis="高血压",
            next_followup_date="2027-01-10",
        )
        visit2 = st.add_visit_record(
            "妈妈", visit_date="2026-05-02", diagnosis="糖尿病",
        )
        shared = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-31T09:00",
            status="upcoming",
        )
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE appointments SET note = ?, owner_visit_id = 0"
                " WHERE id = ?",
                (
                    f"由就诊记录 #{int(visit1['id'])} 自动创建",
                    int(shared["id"]),
                ),
            )
            st._conn.execute(
                "UPDATE visit_records SET followup_appointment_id = ?"
                " WHERE id = ?",
                (int(shared["id"]), int(visit2["id"])),
            )
        client = TestClient(api_server.app)
        response = client.post(
            f"/api/visits/{int(visit1['id'])}/schedule-followup"
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert int(data["appointment"]["id"]) != int(shared["id"])
        row = st._conn.execute(
            "SELECT scheduled_at FROM appointments WHERE id = ?",
            (int(shared["id"]),),
        ).fetchone()
        assert str(row["scheduled_at"]).startswith("2026-12-31")
        other = st.get_visit_record(int(visit2["id"]))
        assert not str(other.get("next_followup_date") or "")
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def test_web_deleted_draft_branch_before_generic_guard():
    # 已删除档案哨兵有专用分支，不再当患者名回显
    # （第一百三十六轮 [15]）
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("async function send(")
    block = source[start:source.index(
        "async function retryAfterReconnect", start
    )]
    deleted = block.index("draftProfile === DELETED_DRAFT_PROFILE")
    generic = block.index("draftProfile !== currentProfile")
    assert deleted < generic
    assert "原档案已删除" in block
    assert "改挂到当前档案" in block
