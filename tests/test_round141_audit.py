# -*- coding: utf-8 -*-
"""第一百四十一轮审查修复的回归测试。"""
import copy
from datetime import date, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

import api_server
from core.medication_safety import check_medication_safety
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


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


# ---------------------------------------------------------------- [1][4]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，头上挨了重重的一拳",
        "我在吃华法林，头上挨了一闷棍",
        "我在吃华法林，脑袋上挨了狠狠的一棍",
        "我吃华法林，头挨了一记",
        "我吃华法林，头挨了一板砖",
        "我吃华法林，后脑勺挨了一记闷棍",
    ],
)
def test_head_trauma_strike_modifiers(text):
    # 「挨了重重的一拳/一闷棍/一记」等修饰语序仍是头部外伤
    # （第一百四十一轮 [1][4]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_head_trauma_strike_controls():
    for text in (
        "我吃华法林，头挨了雨淋",
        "我吃华法林，头挨了冻",
        "我吃华法林，头挨了一下",
        "我吃华法林，头挨了一拳",
    ):
        result = "抗凝治疗期间头部外伤" in _matches(text)
        assert result == ("挨了一下" in text or "挨了一拳" in text), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病，我含了硝酸甘油才缓解",
        "胸痛是什么病，含服硝酸甘油后缓解",
        "胸痛是什么病，舌下含服速效救心丸后好转",
    ],
)
def test_definition_rescue_cue_keeps_chest_pain(text):
    # 定义问句后的自救服药/缓解是患者病程证据
    # （第一百四十一轮 [2]）
    assert _red(text)["level"] == "emergency", text


def test_definition_rescue_control():
    assert _red("胸痛是什么病")["level"] != "emergency"


# ---------------------------------------------------------------- [3]
INFANT = {"age": "2个月"}


@pytest.mark.parametrize(
    "text",
    [
        "宝宝两个月，耳温39",
        "宝宝两个月，腋温38.2",
        "宝宝两个月，额温38.4",
        "宝宝两个月，肛温38.5",
    ],
)
def test_infant_site_temperature_shorthand(text):
    # 部位温度缩写省略「度」仍是发热读数
    # （第一百四十一轮 [3]）
    assert "3 个月以下婴儿发热" in _matches(text, INFANT), text


def test_infant_site_temperature_control():
    assert "3 个月以下婴儿发热" not in _matches(
        "宝宝两个月，体温36.8", INFANT
    )


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，内裤上有褐色分泌物",
        "孕8周，粉色分泌物",
        "孕8周，咖啡色分泌物",
        "孕8周，有褐色血丝",
    ],
)
def test_pregnancy_bleeding_discolored_discharge(text):
    # 褐色/粉色/咖啡色分泌物是孕产期出血
    # （第一百四十一轮 [5]）
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，没出血",
        "孕8周，没有流血",
        "孕8周，未见血丝",
        "孕8周，没有血块，也没有出血",
    ],
)
def test_pregnancy_bleeding_negation_controls(text):
    # 否定分句不能被当作孕产期出血
    # （第一百四十一轮 [14]）
    assert "孕产期出血" not in _matches(text), text


# ---------------------------------------------------------------- [15]
@pytest.mark.parametrize(
    "text",
    [
        "我孙子吃华法林，今天头撞到门框",
        "我孙女在化疗，今天发烧了",
        "我嫂子在化疗，今天发烧了",
        "老爷子吃华法林，今天头撞到门框",
        "我外甥吃华法林，今天头撞到门框",
        "我对象吃华法林，今天头撞到门框",
    ],
)
def test_family_medication_markers_no_patient_emergency(text):
    # 家属用药/病史不能算到患者头上
    # （第一百四十一轮 [15]）
    matches = _matches(text)
    assert "抗凝治疗期间头部外伤" not in matches, text
    assert "免疫抑制患者发热" not in matches, text


def test_patient_own_medication_still_positive():
    assert "抗凝治疗期间头部外伤" in _matches(
        "我吃华法林，今天头撞到门框"
    )


# ---------------------------------------------------------------- [6]
def test_twin_note_prefix_reimport_single_restore(tmp_path):
    # 同秒同内容提醒删一条、另一条改成被删备注的前缀：
    # 被删行按原备注恢复，存活行保留编辑，不复制旧版本
    # （第一百四十一轮 [6]）
    src = _store(tmp_path, "s6src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        a = src.add_reminder(
            "复诊：高血压", "2026-12-02",
            note="复诊 2026-12-02", profile="妈妈", advance_days=0,
        )
        b = src.add_reminder(
            "复诊：高血压", "2026-12-02",
            note="", profile="妈妈", advance_days=0,
        )
        backup = src.export_data()
        ida, idb = int(a["id"]), int(b["id"])
    finally:
        src.close()
    st = _store(tmp_path, "d6")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(backup))
        st.delete_reminder(ida, False)
        st._now = lambda: T2
        st.update_reminder(idb, note="复诊")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        )
        assert notes == ["复诊", "复诊 2026-12-02"], notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
def test_note_prefix_cross_profile_reimport_idempotent(tmp_path):
    # 备注回退认领不能跨档案：妈妈改备注不能认领爸爸的提醒
    # （第一百四十一轮 [7]）
    src = _store(tmp_path, "s7src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.save_profile("爸爸", {})
        r1 = src.add_reminder(
            "复查", "2026-12-02", note="", profile="妈妈", advance_days=0,
        )
        src.add_reminder(
            "复查", "2026-12-03", note="z", profile="妈妈", advance_days=0,
        )
        src.add_reminder(
            "复查", "2026-12-02", note="", profile="爸爸", advance_days=0,
        )
        src.add_reminder(
            "吃药", "2026-12-02", note="复诊 2026-12-02",
            profile="爸爸", advance_days=0,
        )
        backup = src.export_data()
        r1_id = int(r1["id"])
    finally:
        src.close()
    st = _store(tmp_path, "d7")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st.import_data(copy.deepcopy(backup))
        st._now = lambda: T2
        st.update_reminder(r1_id, note="复诊")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        dad_blank = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
            " WHERE profile = '爸爸' AND title = '复查' AND note = ''"
        ).fetchone()["n"]
        assert int(dad_blank) == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_noid_backup_second_import_idempotent(tmp_path):
    # 无 id 备份：删除一条 + 编辑另一条后连续导入保持幂等
    # （第一百四十一轮 [8]）
    src = _store(tmp_path, "s8src")
    try:
        src._now = lambda: T
        src.save_profile("P", {})
        a = src.add_reminder(
            "复查", "2026-12-02", note="n1e", profile="P", advance_days=0,
        )
        b = src.add_reminder(
            "复查", "2026-12-03", note="x", profile="P", advance_days=0,
        )
        backup = src.export_data()
        ida, idb = int(a["id"]), int(b["id"])
    finally:
        src.close()
    for item in backup.get("reminders") or []:
        if isinstance(item, dict):
            item.pop("id", None)
    backup.pop("checksum", None)
    st = _store(tmp_path, "d8")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        st.import_data(copy.deepcopy(backup))
        st.delete_reminder(ida, False)
        st._now = lambda: T2
        st.update_reminder(idb, note="n2")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        )
        assert notes == ["n1e", "n2"], notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9a][9b]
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


def _count_reminders(st):
    return int(
        st._conn.execute("SELECT COUNT(*) AS n FROM reminders")
        .fetchone()["n"]
    )


def test_csv_visit_reminder_cancelled_appointment_skipped(tmp_path):
    # 「就诊：」按钮文案（datetime 备注）在预约取消后导入必须跳过
    # （第一百四十一轮 [9a]）
    st = _store(tmp_path, "s9a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "心内科复查", scheduled_at="2026-12-21T09:00",
            status="upcoming",
        )
        rem = st.add_reminder(
            "就诊：心内科复查", "2026-12-20",
            note="2026-12-21 09:00 心内科 王医生 市医院",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        record = _csv_record(rem)
        st.update_appointment_partial(int(appt["id"]), status="cancelled")
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
        assert _count_reminders(st) == 0
    finally:
        st.close()


def test_csv_rescheduled_cancelled_followup_skipped(tmp_path):
    # 改期后取消：提醒计划日等于改期前记录过的日期时按过期跳过
    # （第一百四十一轮 [9b]；第一百四十六轮 [14] 收紧为只认改期
    # 前记录过的计划日，避免误杀跨安装同号预约的合法提醒）
    st = _store(tmp_path, "s9b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-30T09:00",
            status="upcoming",
        )
        rem = st.add_reminder(
            "复诊：高血压", "2026-12-29", note="复诊 2026-12-30",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        record = _csv_record(rem)
        # 改期/取消发生在导出之后（updated_at 与 created_at 不同）：
        # 标题相同但计划日不同才可归为同一预约的改期
        # （第一百四十三轮 [12] 收紧）
        st._now = lambda: T2
        st.update_appointment_partial(
            int(appt["id"]), scheduled_at="2027-01-10T09:00"
        )
        st.update_appointment_partial(int(appt["id"]), status="cancelled")
        st._now = lambda: T
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
        assert _count_reminders(st) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_csv_deleted_visit_reminder_tombstone_blocks(tmp_path):
    # 用户删除「就诊：」提醒后，墓碑必须拦截 CSV 恢复
    # （第一百四十一轮 [10]）
    st = _store(tmp_path, "s10")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "心内科复查", scheduled_at="2026-12-21T09:00",
            status="upcoming",
        )
        rem = st.add_reminder(
            "就诊：心内科复查", "2026-12-20",
            note="2026-12-21 09:00 心内科 王医生 市医院",
            profile="妈妈", appointment_id=int(appt["id"]),
        )
        record = _csv_record(rem)
        st.delete_reminder(int(rem["id"]))
        assert st.get_app_state(
            f"reminder_deleted_{int(appt['id'])}"
        )
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
        assert _count_reminders(st) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_csv_other_title_same_day_not_blocked(tmp_path):
    # 同日异标题预约不是墓碑证据：脱钩复诊提醒照常导入
    # （第一百四十一轮 [12]）
    st = _store(tmp_path, "s12")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_appointment(
            "妈妈", "复诊：糖尿病", scheduled_at="2026-12-11T10:00",
            status="upcoming",
        )
        record = {
            "id": 999, "title": "复诊：高血压", "due_at": "2026-12-10",
            "session_id": "", "profile": "妈妈",
            "note": "复诊 2026-12-11 心内科",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 999, "done": False,
        }
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 1
    finally:
        st.close()


# ---------------------------------------------------------------- [13]
def test_csv_twin_same_title_without_tombstone_restored(tmp_path):
    # 同日两条同标题预约且毫无墓碑：脱钩提醒不能被静默丢弃
    # （第一百四十一轮 [13]）
    st = _store(tmp_path, "s13a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00",
            status="upcoming",
        )
        st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T15:00",
            status="upcoming",
        )
        record = {
            "id": 7, "title": "复诊：高血压", "due_at": "2026-06-19",
            "session_id": "", "profile": "妈妈", "note": "复诊 2026-06-20",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": False,
        }
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 1
    finally:
        st.close()


def test_csv_twin_same_title_with_tombstone_blocked(tmp_path):
    # 同标题双子中一条确有墓碑时仍拦截（保留第一百四十轮 [10] 语义）
    st = _store(tmp_path, "s13b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T09:00",
            status="upcoming",
        )
        b = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-06-20T15:00",
            status="upcoming",
        )
        st.set_app_state(f"reminder_deleted_{int(b['id'])}", "妈妈")
        record = {
            "id": 7, "title": "复诊：高血压", "due_at": "2026-06-19",
            "session_id": "", "profile": "妈妈", "note": "复诊 2026-06-20",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": False,
        }
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [18]
def test_csv_deleted_appointment_marker_skips(tmp_path):
    # 删除预约后（无墓碑）导入旧提醒 CSV 不得复活无主 pending
    # （第一百四十一轮 [18]）
    st = _store(tmp_path, "s18")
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
        assert st.get_app_state(
            f"appointment_deleted_{int(appt['id'])}"
        )
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
        assert _count_reminders(st) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [11][17]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_input_marks_unassigned_during_adoption():
    # 采纳会话未渲染期间键入：输入发生时即固化未归属哨兵
    # （第一百四十一轮 [11]）
    source = _app_js()
    start = source.index("els.input.addEventListener('input'")
    # 第189轮复核：输入监听补在途草稿标记/注释后静态窗口放宽
    block = source[start:start + 4200]
    assert "adoptedSessionUnrenderedDraft()" in block
    assert (
        "safeSessionSet(DRAFT_PROFILE_KEY, UNASSIGNED_DRAFT_PROFILE);"
        in block
    )
    assert block.index(
        "adoptedSessionUnrenderedDraft()"
    ) < block.index("activeProfileName || readStoredProfile()")


def test_web_unassigned_sentinel_sticky():
    # 未归属哨兵在渲染完成后的继续键入中保持粘性
    # （第一百四十一轮 [11]）
    source = _app_js()
    start = source.index("els.input.addEventListener('input'")
    block = source[start:start + 3200]
    assert (
        "existingOwner === UNASSIGNED_DRAFT_PROFILE" in block
    )


def test_web_empty_adopted_session_resolved():
    # 取回成功的空采纳会话结束「未渲染」状态
    # （第一百四十一轮 [17]）
    source = _app_js()
    start = source.index("async function restoreCurrentSession")
    block = source[start:start + 10000]
    assert "safeSessionRemove(ADOPTED_SESSION_KEY);" in block
    assert "safeSessionGet(ADOPTED_SESSION_KEY) === expectedSession" in block


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "factory",
    [
        lambda p: api_server.SymptomRequest(
            profile=p, symptom="头痛", severity=3
        ),
        lambda p: api_server.ReminderRequest(
            profile=p, title="复诊", due_at="2026-12-02"
        ),
        lambda p: api_server.MetricRequest(
            profile=p, metric="bp", value1=120, value2=80
        ),
        lambda p: api_server.ConditionRequest(profile=p, name="高血压"),
        lambda p: api_server.MedicationRequest(
            profile=p, name="阿司匹林"
        ),
        lambda p: api_server.VisitRecordRequest(
            profile=p, visit_date="2026-06-01"
        ),
        lambda p: api_server.SymptomUpdateRequest(profile=p),
        lambda p: api_server.ReminderUpdateRequest(profile=p),
    ],
)
def test_record_models_reject_reserved_profile(factory):
    # 记录类 API 入口与 ChatRequest 同规则拒绝保留档案名
    # （第一百四十一轮 [16]）
    for reserved in ("未指定", "未指定档案"):
        with pytest.raises(ValidationError) as exc:
            factory(reserved)
        assert "保留名" in str(exc.value)


def test_record_models_allow_empty_profile():
    request = api_server.SymptomRequest(
        profile="", symptom="头痛", severity=3
    )
    assert request.profile == ""
    update = api_server.SymptomUpdateRequest(profile=None)
    assert update.profile is None
