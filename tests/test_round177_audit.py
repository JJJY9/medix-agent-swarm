# -*- coding: utf-8 -*-
"""第一百七十七轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

import core.triage as triage
from core.medication_safety import (
    _RECENT_STOP_CONTEXT_EN, _RECENT_STOP_OFF_EN,
    check_medication_safety,
)
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import (
    SessionStore, parse_frequency_doses_per_day,
)

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "走快了胸痛是什么病",
        "快走时胸痛是什么病",
        "用力时胸痛是什么病",
        "走一段路就胸痛是什么病",
        "走几百米胸痛是什么病",
    ],
)
def test_definition_exertion_colloquial_cues(text):
    assert "胸痛" in _matches(text), text


def test_definition_exertion_controls():
    # 无发作条件的纯定义问句仍按科普语境处理
    assert _red("胸痛是什么病")["level"] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "姨妈推迟一周，有点褐色分泌物",
        "姨妈晚了一周，有点褐色分泌物",
    ],
)
def test_bare_yima_amenorrhea(text):
    assert "孕产期出血" in _matches(text), text


def test_bare_yima_controls():
    assert _red("姨妈来了，有点褐色分泌物")["level"] == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦出来粉色",
        "孕8周，擦到一点粉色",
        "孕8周，擦出粉色",
        "孕8周，内裤上有褐色",
    ],
)
def test_discharge_result_complement(text):
    assert "孕产期出血" in _matches(text), text


def test_discharge_body_site_control():
    # 结果补语不能把皮肤发红当成分泌物颜色
    assert _red("孕8周，擦到皮肤发红")["level"] == "none"


# ---------------------------------------------------------------- [4][6]
@pytest.mark.parametrize(
    "text",
    [
        "stopped warfarin a couple days ago",
        "stopped warfarin a couple of days ago",
        "came off warfarin a week ago",
        "came off warfarin a couple days ago",
    ],
)
def test_english_recent_stop_without_of(text):
    assert _RECENT_STOP_CONTEXT_EN.search(text) or (
        _RECENT_STOP_OFF_EN.search(text)
    ), text


@pytest.mark.parametrize(
    "text",
    [
        "can I take ibuprofen? I stopped warfarin a couple days ago",
        "can I take ibuprofen? I came off warfarin a week ago",
    ],
)
def test_english_recent_stop_interaction_warning(text):
    result = check_medication_safety(text, {"medications": "warfarin"})
    assert result["level"] == "warning", text


# ---------------------------------------------------------------- [5]
def test_child_relative_receiver_kept():
    kept = triage._active_medical_text(
        {"history": "孩子奶奶给他吃了华法林"}, True
    )
    assert "华法林" in kept


def test_child_relative_self_medication_dropped():
    assert triage._active_medical_text(
        {"history": "孩子爸爸在吃华法林"}, True
    ) == ""
    # 家属自身用药仍不能按患儿用药计入
    assert triage._active_medical_text(
        {"history": "孩子奶奶自己在吃华法林"}, True
    ) == ""


# ---------------------------------------------------------------- [7]
def test_twin_symptom_edited_kept_and_restored(tmp_path):
    st = _store(tmp_path, "s177a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        row = {
            "id": 1, "profile": "妈妈", "symptom": "咳嗽",
            "severity": 3, "note": "n0",
            "recorded_at": "2026-05-01T09:00",
            "created_at": T, "updated_at": T,
        }
        second = copy.deepcopy(row)
        second["id"] = 2
        second["recorded_at"] = "2026-05-09T09:00"
        backup = {"symptoms": [row, second]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id FROM symptoms ORDER BY id"
        ).fetchall()
        st.delete_symptom(int(rows[0]["id"]))
        kept_id = int(
            st._conn.execute(
                "SELECT id FROM symptoms"
            ).fetchone()["id"]
        )
        st._conn.execute(
            "UPDATE symptoms SET note = 'edited',"
            " recorded_at = '2026-05-20T09:00' WHERE id = ?",
            (kept_id,),
        )
        st._conn.commit()
        st.import_data(copy.deepcopy(backup))
        results = st._conn.execute(
            "SELECT note, recorded_at FROM symptoms ORDER BY id"
        ).fetchall()
        notes = {str(r["note"]) for r in results}
        recorded = {str(r["recorded_at"]) for r in results}
        # 被删记录补回，保留行的编辑不被吞掉
        assert "edited" in notes
        assert "2026-05-01T09:00" in recorded
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def _seed_shared_followup(st, two_zero):
    c = st._conn
    c.execute(
        "INSERT INTO appointments(id, title, scheduled_at, department,"
        " doctor, note, status, profile, owner_visit_id, created_at,"
        " updated_at) VALUES (10, '复诊', '2026-07-01T09:00', '', '',"
        " '由就诊记录 #1 自动创建，2026-07-01 复诊', 'upcoming',"
        " '妈妈', 0, ?, ?)",
        (T, T),
    )
    c.execute(
        "INSERT INTO reminders(id, title, note, due_at, session_id,"
        " profile, advance_days, repeat_days, repeat_until, repeats_from,"
        " medication_id, vaccination_id, appointment_id, done,"
        " created_at, updated_at) VALUES (50, '手工提醒', 'n',"
        " '2026-06-30', '', '妈妈', 0, 0, '', 0, 0, 0, 0, 0, ?, ?)",
        (T, T),
    )
    c.execute(
        "INSERT INTO visit_records(id, profile, visit_date, department,"
        " doctor, diagnosis, note, created_at, updated_at,"
        " followup_appointment_id, followup_reminder_id) VALUES"
        " (1, '妈妈', '2026-06-01', '', '', '', '', ?, ?, 10, 0)",
        (T, T),
    )
    c.execute(
        "INSERT INTO visit_records(id, profile, visit_date, department,"
        " doctor, diagnosis, note, created_at, updated_at,"
        " followup_appointment_id, followup_reminder_id) VALUES"
        " (2, '妈妈', '2026-06-01', '', '', '', '', ?, ?, 10, 0)",
        (T, T),
    )
    if not two_zero:
        c.execute(
            "UPDATE visit_records SET followup_reminder_id = 50"
            " WHERE id = 2"
        )
    c.commit()


def test_orphan_followup_keeps_independent_reminder(tmp_path):
    st = _store(tmp_path, "s177b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _seed_shared_followup(st, two_zero=False)
        st.import_data({"profiles": [{"name": "妈妈", "context": {}}]})
        visits = st._conn.execute(
            "SELECT id, followup_reminder_id FROM visit_records"
            " ORDER BY id"
        ).fetchall()
        links = {int(r["id"]): int(r["followup_reminder_id"]) for r in visits}
        # 另一就诊挂着的独立提醒不能被收尾扫描覆盖
        assert links[2] == 50
        assert links[1] != 0
    finally:
        st.close()


def test_orphan_followup_single_reminder_per_appointment(tmp_path):
    st = _store(tmp_path, "s177c")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _seed_shared_followup(st, two_zero=True)
        st.import_data({"profiles": [{"name": "妈妈", "context": {}}]})
        count = st._conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE appointment_id = 10"
        ).fetchone()[0]
        # 同一预约只补一条提醒（双就诊零链接不得插两条）
        assert int(count) == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [9][12]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日3餐后1片", 3.0),
        ("每天三顿饭后一片", 3.0),
        ("每日2餐后1片", 2.0),
        ("每日3餐，1片", 3.0),
        ("每日3餐，每餐各1片", 3.0),
        ("每日三餐饭前服1片", 3.0),
        ("每天三餐，每餐两片", 3.0),
        ("每日2片，分早晚各1片", 2.0),
    ],
)
def test_frequency_meals_connector_optional(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# ---------------------------------------------------------------- [10]
def test_web_overflow_sentinel_compatible():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    func = source[
        source.index("function appendDraftOverflow"):
        source.index("function restoreDeletedDraftTexts")
    ]
    # 哨兵档案不是另一位患者：同会话续写必须保留溢出尾部
    assert "__mixed_draft__" in func
    assert "__unassigned_draft__" in func
    assert "profileCompatible" in func
    # 真实档案不同时仍隔离
    assert "previousProfile === String(currentProfile)" in func


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "月经超过十天还没干净，有点褐色分泌物",
        "这个月没来复查，白带有点粉色",
        "这个月没来上班，白带有点褐色",
    ],
)
def test_amenorrhea_false_positive_controls(text):
    assert _red(text)["level"] == "none", text


@pytest.mark.parametrize(
    "text",
    [
        "上个月来月经，这个月没来，见红",
        "月经超了三天，有褐色分泌物",
        "月经推迟一周，有点褐色分泌物",
        "月经淋漓不尽",
    ],
)
def test_amenorrhea_true_still_positive(text):
    # 「见红/褐色分泌物」与停经同现的孕产期出血仍成立；
    # 淋漓不尽自身不构成停经，但不能反过来吞掉阳性写法
    if "见红" in text or "分泌物" in text:
        assert "孕产期出血" in _matches(text), text
    else:
        assert _red(text)["level"] != "emergency", text


# ============================================================ 复核回归
# ---------------------------------------------------------- 复核 [1]
@pytest.mark.parametrize(
    "text",
    [
        "月经推迟没完没了地担心，有点褐色分泌物",
        "月经推迟上班都没心思，有点褐色分泌物",
        "月经推迟考试都没考好，有点褐色分泌物",
        "月经推迟公司里都没心思，有点褐色分泌物",
    ],
)
def test_amenorrhea_tail_only_for_meilai(text):
    # 排除词只对「没来/未至」宾语生效，「推迟」后的谓语不吞停经
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------- 复核 [4]
@pytest.mark.parametrize(
    "text",
    [
        "姨妈没来吃饭，我今天有点褐色分泌物",
        "姨妈没来电话，我今天有点褐色分泌物",
        "姨妈昨天没来家里吃饭，我今天有点褐色分泌物",
        "姨妈没来上班，有点褐色分泌物",
    ],
)
def test_relative_yima_social_object(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------- 复核 [6]
def test_bare_yima_history_path():
    assert "孕产期出血" in _matches(
        "今天有点褐色分泌物", {"history": "姨妈推迟一周"}
    )
    assert "孕产期出血" in _matches(
        "小便后见红", {"history": "姨妈没来"}
    )
    kept = triage._active_medical_text({"history": "姨妈推迟一周"})
    assert "月经" in kept


# ---------------------------------------------------------- 复核 [5]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病？怎么尽快走出来",
        "胸痛是什么病？尽快走出误区",
        "胸痛是什么病？结果走快递",
    ],
)
def test_definition_exertion_cue_not_substring(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------- 复核 [2][11][12]
@pytest.mark.parametrize(
    "history",
    [
        "孩子奶奶让他父亲吃了华法林",
        "孩子奶奶给孩子他爸吃了华法林",
        "孩子爷爷哄他弟弟吃了华法林",
        "孩子姥姥给他舅舅吃了华法林",
        "孩子奶奶给他爸吃了华法林",
        "孩子奶奶不让他吃华法林",
        "孩子奶奶让他别吃华法林",
        "孩子奶奶自己吃华法林还给他喂了阿莫西林",
    ],
)
def test_child_receiver_not_family_self_medication(history):
    assert _red(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": history},
    )["level"] == "none", history


def test_child_receiver_positive_still_kept():
    assert _red(
        "孩子今天头撞到桌角了",
        {"age": "3岁", "history": "孩子奶奶给他吃了华法林"},
    )["level"] == "emergency"


@pytest.mark.parametrize(
    "question",
    [
        "孩子姥姥给他舅舅吃了华法林，能吃布洛芬吗",
        "孩子奶奶给他父亲吃了华法林，能吃布洛芬吗",
        "孩子奶奶自己吃华法林还给他喂了阿莫西林，能吃布洛芬吗",
        "孩子奶奶不让他吃华法林，能吃布洛芬吗",
    ],
)
def test_child_receiver_medication_safety_none(question):
    result = check_medication_safety(question, {"age": "3岁"})
    assert result["level"] == "none", question


# ---------------------------------------------------------- 复核 [3]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，肚皮擦到发红",
        "孕8周，用纸擦到手臂发红",
        "孕8周，擦到脖子发红",
        "孕8周，用纸巾擦到口红",
    ],
)
def test_discharge_body_site_or_lipstick(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------- 复核 [7]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日3餐，服药共1次", 1.0),
        ("每日3餐，吃药共1次", 1.0),
        ("每日2餐，服药共1次", 1.0),
        ("每日3餐服药2次", 2.0),
        ("每日3餐后服药共1次", 1.0),
    ],
)
def test_frequency_daily_total_not_per_meal(text, expected):
    assert parse_frequency_doses_per_day(text) == expected


# ---------------------------------------------------------- 复核 [8]
def test_orphan_followup_repairs_dangling_link(tmp_path):
    st = _store(tmp_path, "s177d")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        _seed_shared_followup(st, two_zero=True)
        st._conn.execute(
            "UPDATE visit_records SET followup_reminder_id = 777"
            " WHERE id = 2"
        )
        st._conn.commit()
        st.import_data({"profiles": [{"name": "妈妈", "context": {}}]})
        visits = st._conn.execute(
            "SELECT id, followup_reminder_id FROM visit_records"
            " ORDER BY id"
        ).fetchall()
        links = {
            int(r["id"]): int(r["followup_reminder_id"]) for r in visits
        }
        # 悬空链接改指新提醒
        assert links[2] != 0
        assert links[2] == links[1]
        count = st._conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE appointment_id = 10"
        ).fetchone()[0]
        assert int(count) == 1
    finally:
        st.close()


# ---------------------------------------------------------- 复核 [9][10]
def test_web_overflow_mixed_source_keeps_sentinel():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    func = source[
        source.index("function appendDraftOverflow"):
        source.index("function restoreDeletedDraftTexts")
    ]
    assert "const mergedProfile = sameOwner && !profilesEqual" in func
    assert "writeDraftOverflow(mergedText, mergedProfile)" in func
    writer = source[
        source.index("function writeDraftOverflow"):
        source.index("function readDraftOverflow")
    ]
    assert "profileOverride" in writer
    assert "hasOverride" in writer


# ---------------------------------------------------------- 复核 [13][14]
@pytest.mark.parametrize(
    "question",
    [
        "stopped warfarin 2 years ago, quit smoking a couple days ago."
        " Can I take ibuprofen?",
        "I was off a week ago and I stopped warfarin two years ago."
        " Can I take ibuprofen?",
        "My phone was off a week ago and I stopped warfarin two years ago."
        " Can I take ibuprofen?",
        "I was off work a week ago and I stopped warfarin two years ago."
        " Can I take ibuprofen?",
    ],
)
def test_english_stop_non_medication_object(question):
    result = check_medication_safety(question, {})
    assert result["level"] == "none", question


@pytest.mark.parametrize(
    "question",
    [
        "I came off warfarin a week ago. Can I take ibuprofen?",
        "I stopped warfarin a couple days ago, can I take ibuprofen?",
        "I stopped warfarin a couple of days ago, can I take ibuprofen?",
    ],
)
def test_english_off_alias_still_recent(question):
    result = check_medication_safety(question, {})
    assert result["level"] == "warning", question
