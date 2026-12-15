# -*- coding: utf-8 -*-
"""第一百六十八轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def _metric(rid, value=70.0):
    return {"id": rid, "profile": "妈妈", "metric": "weight",
            "value1": value, "value2": None, "context": "", "note": "",
            "measured_at": "2026-06-01T07:00:00",
            "created_at": T, "updated_at": T}


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("嘴角歪了是什么病", "口角歪斜"),
        ("嘴巴歪了是什么病", "口角歪斜"),
        ("口齿不清了是什么病", "言语不清"),
        ("抽风了是什么病", "抽搐"),
    ],
)
def test_stroke_seizure_variant_definition_question(text, label):
    # 卒中/惊厥变体的「了+是什么病」同样保留为急症主诉
    # （第一百六十八轮 [1]）
    assert label in _matches(text), text


def test_variant_definition_controls():
    assert "口角歪斜" in _matches("嘴歪了是什么病")
    assert "抽搐" in _matches("抽搐了是什么病")


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "history",
    [
        "I stopped warfarin almost 15 days ago",
        "I stopped warfarin nearly 15 days ago",
    ],
)
def test_english_almost_fifteen_days_recent(history):
    # almost/nearly 15 days 尚未到线（约 14 天）仍按近期停药
    # （第一百六十八轮 [3]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "今天头撞到门框", {"history": history}
    ), history


def test_english_almost_controls():
    assert _red(
        "今天头撞到门框",
        {"history": "I stopped warfarin 15 days ago"},
    )["level"] == "none"
    assert check_medication_safety(
        "I stopped warfarin almost 15 days ago. Can I take ibuprofen?"
    ).get("level") == "warning"
    assert check_medication_safety(
        "I stopped warfarin 15 days ago. Can I take ibuprofen?"
    ).get("level") == "none"


@pytest.mark.parametrize("phrase", ["about", "around"])
def test_english_about_fifteen_days_consistent_long(phrase):
    # about/around 15 天语义模糊，两模块口径一致按远期停药
    # （第一百六十八轮 [3] 修正）
    history = f"I stopped warfarin {phrase} 15 days ago"
    assert _red("今天头撞到门框", {"history": history})["level"] == "none"
    assert check_medication_safety(
        history + ". Can I take ibuprofen?"
    ).get("level") == "none"


# ---------------------------------------------------------------- [4][10]
@pytest.mark.parametrize(
    "text",
    [
        "我爸嘴角没歪，说话也清楚，手脚也不麻",
        "我爸嘴角没有歪",
        "嘴不歪",
        "半边身子没有麻木",
        "半边身子不发麻",
        "我爸说话不含糊",
        "我爸说话没有不清楚",
    ],
)
def test_stroke_variant_in_match_negation(text):
    # 否定词被匹配区吞掉也不能报卒中红旗（第一百六十八轮 [4][10]）
    assert _red(text)["level"] == "none", text


def test_stroke_variant_positives():
    assert "口角歪斜" in _matches("我爸突然嘴角歪了，右手抬不起来")
    assert "单侧肢体无力" in _matches("我爸半边身子动不了")
    assert "言语不清" in _matches("我爸说话有点不清楚")


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了快二十天了，今天摔到头了",
        "华法林停了将近二十天了，今天摔到头了",
    ],
)
def test_twenty_days_still_long_stop(text):
    # 快/将近 二十天仍 ≥15 天按远期停药（第一百六十八轮 [5]）
    assert _red(text)["level"] == "none", text


def test_fifteen_days_contract_kept():
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停药快十五天了，今天头撞到门框"
    )
    assert _red("华法林停了二十天了，今天摔到头了")["level"] == "none"


# ---------------------------------------------------------------- [2]
def test_duplicate_key_reminder_medication_attaches_by_name(tmp_path):
    # 重复主键用药的提醒按提醒自带药名唯一匹配，不挂到首条候选
    # （第一百六十八轮 [2]）
    st = _store(tmp_path, "s168a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})

        def med(name):
            return {"id": 1, "profile": "妈妈", "name": name,
                    "dose": "100mg", "frequency": "每日1次", "note": "",
                    "active": 1, "stock": None, "stock_unit": "",
                    "low_stock_threshold": 0, "expiry_date": "",
                    "started_at": "2026-05-01", "stopped_at": "",
                    "stop_reason": "", "resumed_at": "",
                    "created_at": T, "updated_at": T}

        def rem(title, med_name):
            return {"id": 1, "profile": "妈妈", "title": title,
                    "due_at": "2026-12-20", "session_id": "", "note": "",
                    "advance_days": 0, "repeat_days": 0,
                    "repeat_until": "", "medication_id": 1,
                    "medication_name": med_name, "vaccination_id": 0,
                    "appointment_id": 0, "done": 0,
                    "created_at": T, "updated_at": T}

        backup = {
            "medications": [med("药A"), med("药B")],
            "reminders": [
                rem("用药：药A", "药A"),
                rem("用药：药B", "药B"),
            ],
        }
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT r.title, m.name FROM reminders r"
            " JOIN medications m ON m.id = r.medication_id"
        ).fetchall()
        mapping = {
            str(r["title"]): str(r["name"]) for r in rows
        }
        assert mapping.get("用药：药A") == "药A", mapping
        assert mapping.get("用药：药B") == "药B", mapping
    finally:
        st.close()


# ---------------------------------------------------------------- [6][12]
def test_merged_identical_metric_rows_converge(tmp_path):
    # 合并备份中两条同内容重复主键读数不再每次重导多插一条
    # （第一百六十八轮 [6]）
    st = _store(tmp_path, "s168b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"health_metrics": [
            _metric(1), _metric(2), _metric(1), _metric(2),
        ]}
        counts = []
        for _ in range(5):
            st.import_data(copy.deepcopy(backup))
            counts.append(st._conn.execute(
                "SELECT COUNT(*) AS n FROM health_metrics"
            ).fetchone()[0])
        assert counts == [4] * 5, counts
    finally:
        st.close()


def test_deleted_true_key_metric_copy_restores_once(tmp_path):
    # 无尾字段表删除正主键副本后重导补回且收敛
    # （第一百六十八轮 [12]）
    st = _store(tmp_path, "s168c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"health_metrics": [_metric(1), _metric(1)]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id FROM health_metrics ORDER BY id"
        ).fetchall()
        st.delete_metric(int(rows[0]["id"]))
        counts = []
        for _ in range(4):
            st.import_data(copy.deepcopy(backup))
            counts.append(st._conn.execute(
                "SELECT COUNT(*) AS n FROM health_metrics"
            ).fetchone()[0])
        assert counts == [2] * 4, counts
    finally:
        st.close()


# ---------------------------------------------------------------- [7][13][14]
def _followup_backup(extra_reminder=None, followup=None):
    reminders = [{
        "id": 40, "profile": "妈妈", "title": "复诊：高血压",
        "due_at": "2026-12-19", "session_id": "",
        "note": "复诊 2026-12-20", "advance_days": 1,
        "repeat_days": 0, "repeat_until": "", "medication_id": 0,
        "vaccination_id": 0, "appointment_id": 0, "done": 0,
        "created_at": T, "updated_at": T,
    }]
    if extra_reminder:
        reminders.append(extra_reminder)
    return {
        "source_id": "C" * 32,
        "visit_records": [{
            "id": 10, "profile": "妈妈", "visit_date": "2026-12-01",
            "diagnosis": "高血压", "department": "", "doctor": "",
            "facility": "", "advice": "", "prescription": "",
            "next_followup_date": followup or "2026-12-20",
            "followup_appointment_id": 0,
            "followup_reminder_id": 40,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 30, "profile": "妈妈", "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": "2026-12-20T09:00", "status": "upcoming",
            "note": "由就诊记录 #10 自动创建", "owner_visit_id": 10,
            "created_at": T, "updated_at": T,
        }],
        "reminders": reminders,
    }


def test_adopt_skips_when_appointment_has_pending(tmp_path):
    # 预约已有自己的待办提醒时不接管（第一百六十八轮 [7]）
    st = _store(tmp_path, "s168d")
    try:
        st._now = lambda: T
        own = {
            "id": 41, "profile": "妈妈", "title": "就诊：复诊：高血压",
            "due_at": "2026-12-19", "session_id": "", "note": "复核",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 30, "done": 0,
            "created_at": T, "updated_at": T,
        }
        st.import_data(_followup_backup(extra_reminder=own))
        appt = st.list_appointments()[0]
        adopted = st.adopt_detached_followup_reminder(
            int(appt["id"]), "妈妈", "就诊：复诊：高血压",
            "2026-12-19", "x",
        )
        assert adopted is None
        pending = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders WHERE done = 0"
            " AND appointment_id = ?", (int(appt["id"]),),
        ).fetchone()[0]
        assert pending == 1
    finally:
        st.close()


def test_adopt_requires_matching_followup_date(tmp_path):
    # 就诊复诊日与预约日期不一致时不接管（第一百六十八轮 [13]）
    st = _store(tmp_path, "s168e")
    try:
        st._now = lambda: T
        st.import_data(_followup_backup(followup="2027-01-15"))
        appt = st.list_appointments()[0]
        adopted = st.adopt_detached_followup_reminder(
            int(appt["id"]), "妈妈", "就诊：复诊", "2026-12-19", "x",
        )
        assert adopted is None
    finally:
        st.close()


def test_adopt_clears_reminder_tombstone(tmp_path):
    # 接管时撤销「不再提醒」墓碑（第一百六十八轮 [14]）
    st = _store(tmp_path, "s168f")
    try:
        st._now = lambda: T
        st.import_data(_followup_backup())
        appt = st.list_appointments()[0]
        st._conn.execute(
            "INSERT INTO app_state(key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"reminder_deleted_{int(appt['id'])}", "1"),
        )
        st._conn.commit()
        adopted = st.adopt_detached_followup_reminder(
            int(appt["id"]), "妈妈", "就诊：复诊：高血压",
            "2026-12-19", "x",
        )
        assert adopted is not None
        tombstone = st._conn.execute(
            "SELECT 1 FROM app_state WHERE key = ?",
            (f"reminder_deleted_{int(appt['id'])}",),
        ).fetchone()
        assert tombstone is None
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_web_overflow_append_owner_isolated():
    # 不同归属的溢出尾部不拼接改挂（第一百六十八轮 [8]）
    source = _app_js()
    block = source[
        source.index("function appendDraftOverflow("):
        source.index("function restoreDeletedDraftTexts(")
    ]
    assert "const sameOwner = Boolean(previous)" in block
    assert "previous.owner || ''" in block
    # 档案比较经 profileCompatible 归一：哨兵/空档案视为未知归属，
    # 真实档案不同仍隔离（第一百七十七轮 [10]）
    assert "previousProfile === String(currentProfile)" in block
    assert "!previousProfile || !currentProfile" in block
    assert "sameOwner && previousText" in block


# ---------------------------------------------------------------- [9][11]
def test_web_overflow_slot_released_only_after_delete():
    # 溢出槽在 DELETE 成功后才移除（第一百六十八轮 [9][11]）
    source = _app_js()
    collect = source[
        source.index("function collectSessionDraftTexts("):
        source.index("function releaseDeletedOverflowSlot(")
    ]
    assert "safeSessionRemove(DRAFT_OVERFLOW_KEY);" not in collect
    release = source[
        source.index("function releaseDeletedOverflowSlot("):
        source.index("function dropSessionDraftSlots(")
    ]
    assert "ids.indexOf(overflow.owner) !== -1" in release
    assert "safeSessionRemove(DRAFT_OVERFLOW_KEY);" in release
    history = source[
        source.index("async function deleteHistory(item)"):
        source.index("async function renameHistory(")
    ]
    # 旧槽值一并传入：恢复草稿重写后的新槽不能删
    # （第一百七十一轮 [14]）
    assert (
        "releaseDeletedOverflowSlot([item.id], overflowBeforeDelete);"
        in history
    )
    assert history.index("dropSessionDraftSlots") < history.index(
        "releaseDeletedOverflowSlot([item.id], overflowBeforeDelete);"
    )


# ---------------------------------------------------------------- [15]
def test_family_attention_glucose_after_target_alert():
    # 血糖提示排在 warning 级个体化目标告警之后、info 级目标提示之前
    # （第一百六十八轮 [15]；分级排序见第一百六十九轮 [10][13]）
    source = (
        ROOT / "api_server.py"
    ).read_text(encoding="utf-8")
    warning_target = source.index(
        'if target_alert and str('
    )
    glucose = source.index("if glucose_alert:")
    info_target = source.index("if target_alert:", glucose)
    assert warning_target < glucose < info_target


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "code",
    [0x200B, 0x2061, 0x2063, 0x202A, 0x2066, 0xFE0F, 0x3164, 0x2800,
     0x180B, 0x115F],
)
def test_risk_text_extended_invisible_charset(code):
    # 扩展不可见字符集不能绕过风险等级守卫（第一百六十八轮 [16]）
    from api_server import parse_risk_level

    assert parse_risk_level(
        "超声提示低危" + chr(code) + "结节，定期随访即可。"
    ) == "", hex(code)
