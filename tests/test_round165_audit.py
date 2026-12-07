# -*- coding: utf-8 -*-
"""第一百六十五轮审查修复的回归测试。"""
import copy
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import (
    SessionStore,
    parse_frequency_doses_per_day,
)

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


def _rem(rid, profile, title, note, advance=0):
    return {"id": rid, "profile": profile, "title": title,
            "due_at": "2026-12-20", "session_id": "", "note": note,
            "advance_days": advance, "repeat_days": 0, "repeat_until": "",
            "medication_id": 0, "vaccination_id": 0, "appointment_id": 0,
            "done": 0, "created_at": T, "updated_at": T}


def _med(rid, profile, name, note, dose="100mg"):
    item = {"profile": profile, "name": name, "dose": dose,
            "frequency": "每日1次", "note": note, "active": 1,
            "stock": None, "stock_unit": "", "low_stock_threshold": 0,
            "expiry_date": "", "started_at": "2026-05-01",
            "stopped_at": "", "stop_reason": "", "resumed_at": "",
            "created_at": T, "updated_at": T}
    if rid is not None:
        item["id"] = rid
    return item


# ---------------------------------------------------------------- [1]
_COAG = {"history": "华法林每天一片"}


@pytest.mark.parametrize(
    "text",
    [
        "今天头给撞了",
        "脑袋让门给撞了",
        "头让人撞了",
        "头叫门撞了",
        "头给磕破了",
    ],
)
def test_head_trauma_passive_variants(text):
    # 给/让/叫 口语被动同样是头部外伤（第一百六十五轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(text, _COAG), text


def test_head_trauma_passive_control():
    assert "抗凝治疗期间头部外伤" in _matches("今天头被门撞了", _COAG)


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("我前两天感冒了，能解释一下抽搐是什么病吗", "抽搐"),
        ("手脚发麻，能解释一下说话不清是什么病吗", "言语不清"),
        ("孕8周，胸痛见于什么病", "胸痛"),
        ("停经45天，胸痛见于什么病", "胸痛"),
    ],
)
def test_definition_question_with_patient_context(text, match):
    # 前文患者语境下，情态前缀/见于什么病问句里的红旗是新症状
    # （第一百六十五轮 [2]）
    assert match in _matches(text), text


def test_definition_question_context_controls():
    assert _red("能解释一下抽搐是什么病吗")["level"] == "none"
    assert "抽搐" in _matches("我前两天感冒了，抽搐是什么病")


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(("text", "context"), [
    ("怀孕8周，有褐色分泌物是什么病", {}),
    ("有褐色分泌物是什么病", {"history": "怀孕8周"}),
    ("有褐色分泌物是怎么回事", {"history": "怀孕8周"}),
    (
        "能解释一下有褐色分泌物是怎么回事吗",
        {"history": "怀孕8周"},
    ),
])
def test_discharge_definition_question(text, context):
    # 颜色分泌物不是纯定义问句（第一百六十五轮 [3]）
    assert "孕产期出血" in _matches(text, context), text


# ---------------------------------------------------------------- [4][6]
@pytest.mark.parametrize("history", [
    "I have not been taking warfarin for two days",
    "I have not taken warfarin for 3 days",
])
def test_english_recent_stop_keeps_anticoagulation(history):
    # 英文否定用药带近期时长仍按在用（第一百六十五轮 [4][6]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "今天头撞到门框", {"history": history}
    ), history


def test_english_stop_duration_boundary():
    assert _red(
        "今天头撞到门框",
        {"history": "I have not taken warfarin for 15 days"},
    )["level"] == "none"


@pytest.mark.parametrize("suffix,expected", [
    ("for two days", "warning"),
    ("for 3 days", "warning"),
    ("for two weeks", "warning"),
    ("for two years", "none"),
])
def test_english_stop_medication_safety_window(suffix, expected):
    question = (
        f"I have not been taking warfarin {suffix}. "
        "Can I take ibuprofen?"
    )
    assert check_medication_safety(question).get("level") == expected


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize("text", [
    "华法林停药不到15天，今天头撞到门框",
    "华法林停药不足15天，今天头撞到门框",
    "华法林停药没到两周半，今天头撞到门框",
])
def test_long_stop_below_threshold_modifiers(text):
    # 不到/不足/没到 15 天仍是近期停药（第一百六十五轮 [5]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_long_stop_threshold_controls():
    assert _red("华法林停了15天，今天头撞到门框")["level"] == "none"
    safety = check_medication_safety("华法林停药不到15天，能吃布洛芬吗")
    assert safety.get("level") == "warning"


# ---------------------------------------------------------------- [7]
_BASE = "半年前停华法林后服用利伐沙班"


@pytest.mark.parametrize("tail", [
    "，阿司匹林吃了三个月就停了",
    "，吃了三个月就停了二甲双胍",
    "，吃了三个月就停了阿司匹林",
    "，后来就不吃饭了",
])
def test_stop_object_attribution(tail):
    # 宾语前置/未知药名/不吃饭 都不能把续用抗凝药判为已停
    # （第一百六十五轮 [7]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "今天头撞到门框", {"history": _BASE + tail}
    ), tail


def test_stop_object_attribution_controls():
    assert _red(
        "今天头撞到门框",
        {"history": _BASE + "，吃了三个月就停了"},
    )["level"] == "none"
    assert _red(
        "今天头撞到门框",
        {"history": "半年前停甲氨蝶呤后吃泼尼松三个月也停了"},
    )["level"] == "none"


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize("text", [
    "怀孕8周，内裤上有点红",
    "怀孕8周，白带带点红",
    "怀孕8周，擦的时候有点红",
])
def test_bare_red_discharge(text):
    # 裸「红」谓语同样是孕产期出血（第一百六十五轮 [8]）
    assert "孕产期出血" in _matches(text), text


def test_bare_red_discharge_controls():
    assert "孕产期出血" in _matches(
        "今天内裤上有点红", {"history": "怀孕8周"}
    )
    assert _red("怀孕8周，白带多，想喝红糖水")["level"] == "none"
    assert "孕产期出血" in _matches("怀孕8周，内裤上有点红色")


# ---------------------------------------------------------------- [9]
def test_cross_profile_duplicate_key_reminder_recovers(tmp_path):
    # 跨档案重复主键备份：改挂+删除后重导补回被删记录
    # （第一百六十五轮 [9]）
    st = _store(tmp_path, "s165a")
    try:
        st._now = lambda: T
        backup = {"reminders": [
            _rem(1, "爸爸", "吃药", "n1", advance=0),
            _rem(1, "妈妈", "复查", "n2", advance=1),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, title FROM reminders ORDER BY id"
        ).fetchall()
        mom = next(
            int(r["id"]) for r in rows if str(r["title"]) == "复查"
        )
        dad = next(
            int(r["id"]) for r in rows if str(r["title"]) == "吃药"
        )
        st._now = lambda: T2
        st.update_reminder(mom, profile="爸爸")
        st.delete_reminder(dad)
        st._now = lambda: T
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT title, note FROM reminders"
        ).fetchall()
        assert any(
            str(r["title"]) == "吃药" and str(r["note"]) == "n1"
            for r in rows
        )
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_cross_profile_no_id_backup_recovers(tmp_path):
    # 无 id 跨档案同内容备份：改挂+删除后重导补回被删用药
    # （第一百六十五轮 [10]）
    st = _store(tmp_path, "s165b")
    try:
        st._now = lambda: T
        backup = {"medications": [
            _med(None, "妈妈", "药A", "n0"),
            _med(None, "爸爸", "药A", "n1"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["medications"] == 2
        rows = st._conn.execute(
            "SELECT id, profile FROM medications ORDER BY id"
        ).fetchall()
        mom = next(
            int(r["id"]) for r in rows if str(r["profile"]) == "妈妈"
        )
        dad = next(
            int(r["id"]) for r in rows if str(r["profile"]) == "爸爸"
        )
        st._now = lambda: T2
        st.update_medication(mom, profile="爸爸")
        st.delete_medication(dad)
        st._now = lambda: T
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT profile, note FROM medications"
        ).fetchall()
        assert any(
            str(r["profile"]) == "爸爸" and str(r["note"]) == "n1"
            for r in rows
        )
        assert st.import_data(copy.deepcopy(backup))["medications"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_import_link_respects_existing_appointment_owner(tmp_path):
    # 导入就诊链接不能抢挂已属另一条就诊的预约，改期不连带改写
    # 无关就诊的复诊日期（第一百六十五轮 [11]）
    st = _store(tmp_path, "s165c")
    try:
        today = datetime.now().date()

        def d(k):
            return str(today + timedelta(days=k))

        st._now = lambda: T
        st.save_profile("妈妈", {})
        w = st.add_visit_record(
            "妈妈", visit_date=d(-20), diagnosis="甲",
            next_followup_date=d(30),
        )
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=d(30) + "T09:00",
            note="", owner_visit_id=w["id"],
        )
        payload = {
            "appointments": [{
                "id": 1, "profile": "妈妈", "title": "复诊：高血压",
                "department": "", "doctor": "", "location": "",
                "scheduled_at": d(30) + "T09:00", "status": "upcoming",
                "note": "", "owner_visit_id": 0,
                "created_at": T, "updated_at": T,
            }],
            "visit_records": [{
                "id": 7, "profile": "妈妈", "appointment_id": 0,
                "visit_date": d(-10), "department": "", "doctor": "",
                "facility": "", "diagnosis": "乙", "advice": "",
                "prescription": "", "next_followup_date": d(30),
                "followup_appointment_id": 1, "followup_reminder_id": 0,
                "note": "", "created_at": "2026-12-01T09:00:00",
                "updated_at": "2026-12-01T09:00:00",
            }],
        }
        st.import_data(json.loads(json.dumps(payload)))
        imported = next(
            v for v in st.list_visit_records()
            if str(v["diagnosis"]) == "乙"
        )
        assert int(imported["followup_appointment_id"] or 0) == 0
        # 改期被 W 拥有的预约：无关就诊的复诊日期与提醒不受影响
        st.update_appointment_partial(
            a["id"], status="completed", scheduled_at=d(-2) + "T09:00"
        )
        imported = next(
            v for v in st.list_visit_records()
            if str(v["diagnosis"]) == "乙"
        )
        assert int(imported["followup_appointment_id"] or 0) == 0
        assert int(imported["followup_reminder_id"] or 0) == 0
        assert str(imported["next_followup_date"]) == d(30)
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(("text", "expected"), [
    ("每周服5天，每天2次", 10 / 7),
    ("每周服用5天，每天2次", 10 / 7),
    ("每周服1、3、5", 3 / 7),
    ("每周服一三五", 3 / 7),
    ("每周服一至周五", 5 / 7),
    ("每周5天，每天2次", 10 / 7),
    ("每周1、3、5", 3 / 7),
    ("每周一三五", 3 / 7),
])
def test_weekday_verb_slot(text, expected):
    # 每周频次的具体分支同样允许夹动词（第一百六十五轮 [12]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [13]
def test_duplicate_key_logs_attribution(tmp_path):
    # 重复主键用药备份：打卡按日志自带档案/剂量挂到各自用药
    # （第一百六十五轮 [13]）
    st = _store(tmp_path, "s165d")
    try:
        st._now = lambda: T
        backup = {
            "medications": [
                _med(7, "爸爸", "药A", "", dose="200mg"),
                _med(7, "奶奶", "药A", "", dose="100mg"),
            ],
            "medication_logs": [
                {"medication_id": 7, "medication_name": "药A",
                 "medication_dose": "200mg", "profile": "爸爸",
                 "taken_at": "2026-06-01T07:00:00", "note": ""},
                {"medication_id": 7, "medication_name": "药A",
                 "medication_dose": "100mg", "profile": "奶奶",
                 "taken_at": "2026-06-01T08:00:00", "note": ""},
            ],
        }
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT l.profile, m.dose FROM medication_logs l"
            " JOIN medications m ON m.id = l.medication_id"
        ).fetchall()
        doses = {str(r["profile"]): str(r["dose"]) for r in rows}
        assert doses.get("爸爸") == "200mg"
        assert doses.get("奶奶") == "100mg"
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_web_overflow_slot_owner_binding():
    # 溢出槽带归属且恢复时校验（第一百六十五轮 [14]）
    source = _app_js()
    write_helper = source[
        source.index("function writeDraftOverflow("):
        source.index("function appendDraftOverflow(")
    ]
    assert "owner: pendingSessionReset" in write_helper
    # 合并两段不同来源时写混合哨兵（第一百七十七轮复核 [9][10]），
    # 其余情况按当前档案快照
    assert "profileOverride" in write_helper
    assert "draftProfileSnapshot() || ''" in write_helper
    read_helper = source[
        source.index("function readDraftOverflow("):
        source.index("function appendDraftOverflow(")
    ]
    assert "return { text: raw, owner: '', profile: '' };" in read_helper
    load = source[
        source.index("const overflow = readDraftOverflow();"):
        source.index("if (!draft) return;")
    ]
    assert "overflow.owner === (sessionId || '')" in load
    assert "'__mixed_draft__'" in load
    clear = source[
        source.index("function clearDraft()"):
        source.index("function settleDraftForSession(")
    ]
    # 第一百六十六轮 [4][10] 起提交/切换会话不清溢出槽（否则超长
    # 草稿尾部永久丢失），恢复时的归属校验决定是否注入
    assert "safeSessionRemove(DRAFT_OVERFLOW_KEY);" not in clear


# ---------------------------------------------------------------- [15]
def test_web_profile_rename_alias_wiring():
    # 重命名竞态按别名解析（第一百六十五轮 [15]）
    source = _app_js()
    assert "const profileAliasPairs = Object.create(null);" in source
    assert "function profilesAliasEqual(" in source
    assert "profileAliasPairs[name] = String(data.name);" in source
    assert source.count("profilesAliasEqual(") >= 4
