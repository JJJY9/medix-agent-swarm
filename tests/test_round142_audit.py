# -*- coding: utf-8 -*-
"""第一百四十二轮审查修复的回归测试。"""
import copy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"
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


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text,context",
    [
        (
            "今天头撞到门框",
            {"medications": "华法林、阿司匹林，阿司匹林停了两年"},
        ),
        ("我在吃华法林和阿司匹林，阿司匹林停了两年，今天头撞到门框", None),
    ],
)
def test_multi_drug_list_partial_long_stop_keeps_others(text, context):
    # 多药列表只停其中一项时，其余在用药物不能整句丢失
    # （第一百四十二轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, context or {}
    ), (text, context)


def test_multi_drug_list_partial_long_stop_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "今天头撞到门框", {"medications": "华法林、阿司匹林"}
    )
    assert _alerts(
        "华法林、阿司匹林，阿司匹林停了两年，能吃布洛芬吗", {}
    ) == ["华法林与非甾体抗炎药"]


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，没有摔倒和撞到头",
        "我吃华法林，没有撞到头和磕到头",
        "我吃华法林，今天没有摔倒和碰头",
        "我吃华法林，没磕到头或碰到头",
    ],
)
def test_head_trauma_enumeration_negation(text):
    # 「没有摔倒和撞到头」是明确的否认
    # （第一百四十二轮 [2]）
    assert "抗凝治疗期间头部外伤" not in _matches(text), text


def test_head_trauma_enumeration_positive_control():
    for text in (
        "我吃华法林，没摔到头也没撞到头",
        "我吃华法林，头和胳膊都没撞到",
    ):
        assert "抗凝治疗期间头部外伤" not in _matches(text), text
    assert "抗凝治疗期间头部外伤" in _matches(
        "我吃华法林，头撞到门框"
    )


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，没有血丝和褐色分泌物",
        "孕8周，没有褐色分泌物和血丝",
        "孕8周，未见血丝及褐色分泌物",
        "孕8周，没有分泌物带血",
    ],
)
def test_pregnancy_discharge_enumeration_negation(text):
    # 褐色分泌物/血丝的枚举否定不能误报孕产期出血
    # （第一百四十二轮 [3]）
    assert "孕产期出血" not in _matches(text), text


def test_pregnancy_discharge_positive_control():
    assert "孕产期出血" in _matches("孕8周，有褐色分泌物")
    assert "孕产期出血" in _matches("孕8周，没有血丝，今天有褐色分泌物")


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，没有出血，今天有褐色分泌物",
        "孕8周，没有见红，今天有褐色分泌物",
        "怀孕8周了，没有出血，今天发现褐色分泌物",
        "孕8周，没有出血，但是今天有褐色分泌物",
    ],
)
def test_pregnancy_discharge_after_negation(text):
    # 先否认出血、再报告新的褐色分泌物仍要评估
    # （第一百四十二轮 [8]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_discharge_negation_control():
    assert "孕产期出血" not in _matches("孕8周，没有褐色分泌物")


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text",
    [
        "我陪外婆吃完饭吃了布洛芬",
        "我陪婆婆吃完饭吃了布洛芬",
        "我陪哥哥吃完饭吃了布洛芬",
        "我陪姐姐吃完饭吃了布洛芬",
        "我陪妹妹吃完饭吃了布洛芬",
        "我陪姥爷吃完饭吃了布洛芬",
        "我陪公公吃完饭吃了布洛芬",
    ],
)
def test_feeding_whitelist_other_relatives(text):
    # 进食/喂饭时间状语白名单与「去医院」列表一致
    # （第一百四十二轮 [9]）
    assert "华法林与非甾体抗炎药" in _alerts(text, WARFARIN), text


def test_feeding_whitelist_control():
    assert "华法林与非甾体抗炎药" in _alerts(
        "我陪外婆去医院后吃了布洛芬", WARFARIN
    )


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，头上挨了两拳",
        "我吃华法林，头上挨了几拳",
        "我吃华法林，头上挨了一顿毒打",
        "我吃华法林，头上挨了两下",
    ],
)
def test_head_trauma_more_quantifiers(text):
    # 「挨了两拳/几拳/一顿毒打/两下」同样是头部受击
    # （第一百四十二轮 [10]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_head_trauma_quantifier_control():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "我吃华法林，头挨了雨淋"
    )


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "什么药会导致胸痛？",
        "哪些药物可能引起咯血",
        "什么运动会诱发胸痛",
        "哪些活动会引起胸痛",
    ],
)
def test_definition_question_non_disease_nouns(text):
    # 「什么药/哪些活动/什么运动」都是科普问句
    # （第一百四十二轮 [11]）
    assert _red(text)["level"] != "emergency", text


def test_definition_question_control():
    assert _red("什么病会导致胸痛")["level"] != "emergency"
    assert _red("什么情况下会胸痛")["level"] != "emergency"


# ---------------------------------------------------------------- [14]
def test_medication_family_marker_niece():
    # 侄女服华法林不能算到患者头上
    # （第一百四十二轮 [14]）
    assert _alerts("我侄女吃华法林，我刚吃了布洛芬", {}) == []
    assert _alerts("我侄子吃华法林，我刚吃了布洛芬", {}) == []


# ---------------------------------------------------------------- [4][6]
def _csv_record(rem, appointment_id=None):
    return {
        "id": int(rem["id"]),
        "title": rem["title"],
        "due_at": rem["due_at"],
        "session_id": rem.get("session_id") or "",
        "profile": rem["profile"],
        "note": rem.get("note") or "",
        "advance_days": int(rem.get("advance_days") or 0),
        "repeat_days": int(rem.get("repeat_days") or 0),
        "repeat_until": rem.get("repeat_until") or "",
        "repeats_from": 0,
        "medication_id": 0,
        "vaccination_id": 0,
        "appointment_id": int(
            appointment_id
            if appointment_id is not None
            else (rem.get("appointment_id") or 0)
        ),
        "done": bool(rem.get("done")),
    }


def test_csv_manual_reminder_survives_cancelled_appointment(tmp_path):
    # 手工提醒（裸日期备注）不因同号预约取消/完成/删除而静默丢弃
    # （第一百四十二轮 [6]）
    for status in ("cancelled", "completed"):
        st = _store(tmp_path, "s6" + status)
        try:
            st._now = lambda: T
            st.save_profile("妈妈", {})
            appt = st.add_appointment(
                "妈妈", "心内科复查", scheduled_at="2026-06-20T09:00",
                status="upcoming",
            )
            rem = st.add_reminder(
                "复查", "2026-06-09",
                note="2026-06-10 空腹抽血带医保卡",
                profile="妈妈", appointment_id=int(appt["id"]),
            )
            record = _csv_record(rem)
            st.update_appointment_partial(
                int(appt["id"]), status=status
            )
            assert st.import_data(
                {"reminders": [copy.deepcopy(record)]}
            )["reminders"] == 1
        finally:
            st.close()


def test_csv_manual_reminder_survives_deleted_appointment(tmp_path):
    st = _store(tmp_path, "s6d")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "心内科复查", scheduled_at="2026-06-20T09:00",
            status="upcoming",
        )
        rem = st.add_reminder(
            "复查", "2026-06-09", note="2026-06-10 空腹抽血带医保卡",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        record = _csv_record(rem)
        st.delete_appointment(int(appt["id"]))
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 1
    finally:
        st.close()


def test_appointment_delete_marker_cross_install_not_misfire(tmp_path):
    # 其他安装同号预约的删除标记不能误杀本备份的合法提醒
    # （第一百四十二轮 [4]）
    st = _store(tmp_path, "s4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        local = st.add_appointment(
            "妈妈", "皮肤科复查", scheduled_at="2026-07-01T09:00",
            status="upcoming",
        )
        st.delete_appointment(int(local["id"]))
        record = {
            "id": 5, "title": "就诊：心内科复查", "due_at": "2026-12-20",
            "session_id": "", "profile": "妈妈",
            "note": "2026-12-21 09:00 心内科 王医生 市医院",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": int(local["id"]), "done": False,
        }
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 1
    finally:
        st.close()


def test_appointment_delete_marker_same_install_still_skips(tmp_path):
    st = _store(tmp_path, "s4b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-11T09:00",
            status="upcoming",
        )
        rem = st.add_reminder(
            "复诊：高血压", "2026-12-10", note="复诊 2026-12-11",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        record = _csv_record(rem)
        st.delete_appointment(int(appt["id"]))
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
    finally:
        st.close()


def test_appointment_delete_marker_legacy_profile_still_skips(tmp_path):
    # 早期只记档案名的删除标记按完全匹配处理
    st = _store(tmp_path, "s4c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.set_app_state("appointment_deleted_9", "妈妈")
        record = {
            "id": 5, "title": "就诊：心内科复查", "due_at": "2026-12-20",
            "session_id": "", "profile": "妈妈",
            "note": "2026-12-21 09:00 心内科 王医生 市医院",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 9, "done": False,
        }
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def test_drift_twin_delete_edit_reimport_restores_deleted(tmp_path):
    # 主键漂移库：孪生删一条、改另一条备注后重导入必须补回被删行；
    # 第一百五十二轮 [3] 起行级来源记录确定编辑行归属，不再补插
    # 编辑前旧副本（round143 [4] 的「允许旧副本」语义随之收敛）
    src = _store(tmp_path, "s5src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-02", note="n1",
                         profile="妈妈", advance_days=0)
        src.add_reminder("复查", "2026-12-02", note="n2",
                         profile="妈妈", advance_days=0)
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "s5")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_reminder("无关", "2026-12-09", note="filler",
                        profile="妈妈", advance_days=0)
        st.import_data(copy.deepcopy(backup))
        local_a = st._conn.execute(
            "SELECT id FROM reminders WHERE note='n1'"
        ).fetchone()["id"]
        local_b = st._conn.execute(
            "SELECT id FROM reminders WHERE note='n2'"
        ).fetchone()["id"]
        st.delete_reminder(int(local_a), False)
        st._now = lambda: T2
        st.update_reminder(int(local_b), note="zzz")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders WHERE title='复查'"
            ).fetchall()
        )
        assert notes == ["n1", "zzz"], notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_restored_parent_remaps_repeats_from_chain(tmp_path):
    # 被删父提醒恢复后，子提醒的 repeats_from 必须指向新主键
    # （第一百四十二轮 [12]）
    # 固定日期随日历过期，改用相对未来的日期（第一百七十八轮）
    d0 = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
    d1 = (datetime.now() + timedelta(days=17)).strftime("%Y-%m-%d")
    src = _store(tmp_path, "s12src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        parent = src.add_reminder(
            "吃药", d0, note="", profile="妈妈",
            advance_days=0, repeat_days=7,
        )
        src.complete_reminder(int(parent["id"]))
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "s12")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(backup))
        st.delete_reminder(1, False)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        parent_row = st._conn.execute(
            "SELECT id FROM reminders WHERE due_at = ?", (d0,)
        ).fetchone()
        parent_id = int(parent_row["id"])
        child = st._conn.execute(
            "SELECT repeats_from FROM reminders WHERE due_at = ?", (d1,)
        ).fetchone()
        assert int(child["repeats_from"]) == parent_id
        assert st.reopen_reminder(parent_id) is True
        remaining = [
            tuple(r) for r in st._conn.execute(
                "SELECT due_at FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert remaining == [(d0,)], remaining
        result = st.complete_reminder_with_repeat(parent_id)
        assert result and result.get("next"), result
        nexts = st._conn.execute(
            "SELECT repeats_from FROM reminders WHERE due_at = ?", (d1,)
        ).fetchall()
        assert len(nexts) == 1, [tuple(r) for r in nexts]
        assert int(nexts[0]["repeats_from"]) == parent_id
    finally:
        st.close()


# ---------------------------------------------------------------- [7][13]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_launch_failure_clears_action_param():
    # 新建失败后移除一次性快捷方式参数并标记下次提交换新会话
    # （第一百四十二轮 [7][13]）
    source = _app_js()
    assert "function clearLaunchActionParam()" in source
    start = source.index("async function handleLaunchAction()")
    block = source[start:start + 1400]
    assert "setPendingSessionReset(true)" in block
    assert "clearActionParam()" in block
    assert "created === false" in block


def test_web_session_creation_clears_action_param():
    source = _app_js()
    start = source.index("async function ensureSession(")
    ensure_block = source[start:start + 900]
    assert "clearLaunchActionParam();" in ensure_block
    start = source.index("async function startNewSession(")
    start_block = source[start:start + 2600]
    assert "clearLaunchActionParam();" in start_block
