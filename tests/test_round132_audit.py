# -*- coding: utf-8 -*-
"""第一百三十二轮审查修复的回归测试。"""
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore, _backup_checksum

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _titles(result):
    return [a.get("title") for a in result.get("alerts") or []]


def _day(off):
    return (datetime.now().date() + timedelta(days=off)).strftime("%Y-%m-%d")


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
        "胸痛是什么病，压榨性的疼",
        "胸痛是什么病，闷痛",
        "胸痛是什么病，撕裂样的疼",
        "呼吸困难是什么病，躺不平",
        "呼吸困难是什么病，端坐呼吸",
    ],
)
def test_definition_follow_acute_cues(text):
    # 定义问句之后的 ACS 修饰同样保留为患者证据（第一百三十二轮 [1]）
    assert _red(text)["level"] == "emergency", text


def test_definition_follow_education_control():
    assert _red("胸痛怎么预防")["level"] != "emergency"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我爸吃华法林，我还在吃，今天头撞到门框",
        "我爸吃华法林，我仍一直在吃，今天头撞到门框",
        "我爸吃华法林，我继续吃，今天头撞到门框",
    ],
)
def test_patient_continuation_forms(text):
    # 「我还在吃/一直在吃/继续吃」是患者本人的续用
    # （第一百三十二轮 [2]）
    assert _red(text, {"age": "50"})["level"] == "emergency", text


def test_patient_continuation_vitamin_c_control():
    assert _red(
        "我爸吃华法林，我还在吃维生素C，今天头撞到门框",
        {"age": "50"},
    )["level"] != "emergency"


def test_patient_continuation_english_medication():
    result = check_medication_safety(
        "my father takes warfarin, I also take it, can I take ibuprofen?",
        {"age": "45"},
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


# ---------------------------------------------------------------- [3]
def test_visit_note_edit_and_twin_delete(tmp_path, patched_store):
    # 同秒就诊：改备注 + 删孪生后重导入，被删备注恢复、编辑版本保留
    # 且不补插编辑前旧副本（第一百三十二轮 [3]）
    src = _store(tmp_path, "v3src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        for note in ("n1", "n2"):
            src.add_visit_record(
                "妈妈", visit_date="2026-01-01", diagnosis="高血压",
                department="内科", doctor="王医生", advice="a", note=note,
            )
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.add_visit_record(
        "妈妈", visit_date="2026-05-01", diagnosis="其他",
        department="外科", doctor="李医生", note="",
    )
    st.import_data(backup)
    rows = st._conn.execute(
        "SELECT id, note FROM visit_records WHERE profile='妈妈'"
    ).fetchall()
    n1 = next(int(r["id"]) for r in rows if str(r["note"]) == "n1")
    n2 = next(int(r["id"]) for r in rows if str(r["note"]) == "n2")
    st._now = lambda: T2
    st.update_visit_record_partial(n1, note="n1e")
    st.delete_visit_record(n2)
    st._now = lambda: T
    assert st.import_data(backup)["visit_records"] == 1
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM visit_records WHERE profile='妈妈'"
        ).fetchall()
    )
    assert notes == ["", "n1e", "n2"], notes
    assert st.import_data(backup)["visit_records"] == 0


# ---------------------------------------------------------------- [4]
def test_care_note_edit_and_twin_delete(tmp_path, patched_store):
    # 同秒护理计划：改备注 + 删孪生后重导入只补回被删行
    # （第一百三十二轮 [4]）
    src = _store(tmp_path, "c4src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        for note in ("", "n1", "n2"):
            src.add_care_item("妈妈", "换药", 30, note=note)
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.add_care_item("妈妈", "别的", 7)
    st.import_data(backup)
    rows = st._conn.execute(
        "SELECT id, note FROM care_items WHERE profile='妈妈'"
    ).fetchall()
    n1 = next(int(r["id"]) for r in rows if str(r["note"]) == "n1")
    n2 = next(int(r["id"]) for r in rows if str(r["note"]) == "n2")
    st._now = lambda: T2
    st.update_care_item_partial(n1, note="n1e")
    st.delete_care_item(n2)
    st._now = lambda: T
    assert st.import_data(backup)["care_items"] == 1
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM care_items WHERE profile='妈妈'"
        ).fetchall()
    )
    assert notes == ["", "", "n1e", "n2"], notes
    assert st.import_data(backup)["care_items"] == 0


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "我带孩子去医院后吃了布洛芬",
        "我哄孩子睡了以后吃了布洛芬",
        "我照顾孩子一晚上后吃了布洛芬",
        "我陪孩子看病回来吃了布洛芬",
    ],
)
def test_care_context_patient_takes_medication(text):
    # 照护孩子是患者本人的时间状语，服药主体仍是患者
    # （第一百三十二轮 [5]）
    ctx = {"age": "35", "sex": "女", "medications": "华法林 3mg 每日一次"}
    result = check_medication_safety(text, ctx)
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


def test_feeding_child_medicine_still_family():
    ctx = {"age": "35", "medications": "华法林 3mg 每日一次"}
    result = check_medication_safety("我喂孩子吃了布洛芬", ctx)
    assert result["level"] == "none", _titles(result)


# ---------------------------------------------------------------- [6]
def test_implicit_postpartum_medication_kept():
    result = check_medication_safety(
        "生完孩子后一直吃华法林，能吃布洛芬吗", {"age": "45"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


def test_implicit_nursing_medication_kept():
    result = check_medication_safety(
        "给孩子喂奶时吃了布洛芬，头疼",
        {"age": "45", "medications": "华法林 3mg 每日一次"},
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，停药两个月零五天，今天头撞到门框",
        "我吃华法林，停药一年零三个月，今天头撞到门框",
    ],
)
def test_zero_duration_long_stop_not_flagged(text):
    # 零头时长同样是远期停药，不能按「停他药」误报抗凝 +
    # 头外伤（第一百三十二轮 [7]）
    assert _red(text, {"age": "50"})["level"] != "emergency", text


def test_short_stop_still_flagged():
    assert _red(
        "我吃华法林，停药五天，今天头撞到门框", {"age": "50"}
    )["level"] == "emergency"


def test_zero_duration_long_stop_medication():
    result = check_medication_safety(
        "我吃华法林，停药两个月零五天，能吃布洛芬吗", {"age": "45"}
    )
    assert result["level"] == "none", _titles(result)


# ---------------------------------------------------------------- [8][14]
@pytest.mark.parametrize(
    "text,ctx",
    [
        ("早上起来发现孩子头磕到桌角",
         {"age": "45", "medications": "华法林 3mg 每日一次"}),
        ("半夜孩子头磕到桌角",
         {"age": "45", "medications": "华法林 3mg 每日一次"}),
        ("上周三孩子头磕到桌角",
         {"age": "45", "medications": "华法林 3mg 每日一次"}),
        ("昨晚8点孩子头磕到桌角",
         {"age": "45", "medications": "华法林 3mg 每日一次"}),
        ("上周五孩子发烧39度", {"age": "45", "history": "正在化疗"}),
    ],
)
def test_extended_time_prefix_family_child(text, ctx):
    # 更丰富的时段前缀（起来发现/半夜/上周三/昨晚8点）不改变
    # 「孩子」主语是家属（第一百三十二轮 [8][14]）
    assert _red(text, ctx)["level"] != "emergency", text


def test_care_time_prefix_control():
    assert _red(
        "哄孩子时发烧39度", {"age": "45", "history": "正在化疗"}
    )["level"] == "emergency"


# ---------------------------------------------------------------- [9]
def test_reminder_reschedule_and_twin_delete(tmp_path, patched_store):
    # 同秒提醒：本地改期 + 删孪生后重导入，改期版本认领、
    # 被删行补回，不产生重复待办（第一百三十二轮 [9]）
    src = _store(tmp_path, "r9src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-01", note="n1", profile="妈妈")
        src.add_reminder("复查", "2026-12-01", note="n2", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.add_reminder("无关提醒", "2026-12-09", profile="妈妈")
    st.import_data(backup)
    rows = st._conn.execute(
        "SELECT id, note FROM reminders WHERE title='复查'"
    ).fetchall()
    n1 = next(int(r["id"]) for r in rows if str(r["note"]) == "n1")
    n2 = next(int(r["id"]) for r in rows if str(r["note"]) == "n2")
    st._now = lambda: T2
    st.update_reminder(n1, due_at="2026-12-05")
    st.delete_reminder(n2)
    st._now = lambda: T
    assert st.import_data(backup)["reminders"] == 1
    rows = st._conn.execute(
        "SELECT due_at, note FROM reminders WHERE title='复查'"
    ).fetchall()
    pairs = sorted((str(r["due_at"])[:10], str(r["note"])) for r in rows)
    assert pairs == [("2026-12-01", "n2"), ("2026-12-05", "n1")], pairs
    assert st.import_data(backup)["reminders"] == 0


# ---------------------------------------------------------------- [10]
def test_noid_metric_edit_and_twin_delete(tmp_path, patched_store):
    # 无 id 指标：改读数 + 删孪生后重导入补回被删读数，
    # 不复制已被编辑的存活读数（第一百三十二轮 [10]）
    src = _store(tmp_path, "m10src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_metric("妈妈", "bp", 110, 80,
                       measured_at="2026-06-01T07:05", note="")
        src.add_metric("妈妈", "bp", 120, 80,
                       measured_at="2026-06-01T07:05", note="n2")
        backup = src.export_data()
        for row in backup["health_metrics"]:
            row.pop("id", None)
        backup["checksum"] = _backup_checksum(backup)
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    assert st.import_data(backup)["metrics"] == 2
    v110 = int(st._conn.execute(
        "SELECT id FROM health_metrics WHERE value1 = 110"
    ).fetchone()["id"])
    v120 = int(st._conn.execute(
        "SELECT id FROM health_metrics WHERE value1 = 120"
    ).fetchone()["id"])
    st._now = lambda: T2
    st.update_metric(v110, value1=115)
    st.delete_metric(v120)
    st._now = lambda: T
    assert st.import_data(backup)["metrics"] == 1
    values = sorted(
        float(r["value1"]) for r in st._conn.execute(
            "SELECT value1 FROM health_metrics"
        ).fetchall()
    )
    assert values == [115.0, 120.0], values
    assert st.import_data(backup)["metrics"] == 0


# ---------------------------------------------------------------- [11]
def test_tombstone_other_same_day_appointment_not_killed(patched_store):
    # 脱钩自动提醒的墓碑核对只认就诊链接指明的预约：同档案同日
    # 其它预约的墓碑不能误杀（第一百三十二轮 [11]）
    d = _day(14)
    backup = {
        "visit_records": [
            {"id": 10, "profile": "妈妈", "appointment_id": 0,
             "visit_date": _day(-10), "department": "内科",
             "doctor": "王医生", "facility": "", "diagnosis": "高血压",
             "advice": "", "prescription": "",
             "next_followup_date": d,
             "followup_appointment_id": 30,
             "followup_reminder_id": 40, "note": "",
             "created_at": T, "updated_at": T},
        ],
        "appointments": [
            {"id": 30, "profile": "妈妈", "title": "复诊：高血压",
             "department": "内科", "doctor": "王医生", "location": "",
             "scheduled_at": d + "T09:00", "status": "upcoming",
             "owner_visit_id": 10, "note": "由就诊记录 #10 自动创建",
             "created_at": T, "updated_at": T},
        ],
        "reminders": [
            {"id": 40, "title": "复诊：高血压", "note": "复诊 " + d,
             "due_at": d, "session_id": "", "profile": "妈妈",
             "advance_days": 0, "repeat_days": 0, "repeat_until": "",
             "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
             "appointment_id": 0, "done": 0,
             "created_at": T, "updated_at": T},
            {"id": 41, "title": "复诊：高血压", "note": "复诊 " + d,
             "due_at": d, "session_id": "", "profile": "妈妈",
             "advance_days": 0, "repeat_days": 0, "repeat_until": "",
             "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
             "appointment_id": 30, "done": 0,
             "created_at": T2, "updated_at": T2},
        ],
    }
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    a2 = st.add_appointment(
        "妈妈", "复诊", scheduled_at=d + "T08:00", status="upcoming",
    )
    a2_id = int(a2["id"])
    tmp_rem = st.add_reminder(
        "复诊", d, note=d + " 08:00", profile="妈妈",
        appointment_id=a2_id,
    )
    st.delete_reminder(int(tmp_rem["id"]))
    assert st.get_app_state(f"reminder_deleted_{a2_id}")
    assert st.import_data(backup)["reminders"] == 2
    pending = st._conn.execute(
        "SELECT title FROM reminders WHERE done = 0"
    ).fetchall()
    assert sorted(str(r["title"]) for r in pending) == [
        "复诊：高血压", "复诊：高血压",
    ], [dict(r) for r in pending]


# ---------------------------------------------------------------- [12]
def test_web_external_delete_writes_draft_sentinel():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index(
        "if (desired === undefined && current && !profiles[current]) {"
    )
    branch = source[start:start + 600]
    assert "updateDraftProfile(current, '');" in branch
    assert "updateInflightQuestionProfile(current, '');" in branch


# ---------------------------------------------------------------- [13]
def test_web_resolve_covers_draft_and_deferred():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("async function resolveRenamedActiveProfile()")
    end = source.index("async function initProfiles()", start)
    body = source[start:end]
    assert "addCandidate(safeSessionGet(DRAFT_PROFILE_KEY));" in body
    assert "readOtherInflightRecords()" in body
    assert "deferredDraftStorageKeys()" in body
    assert "for (const name of candidates)" in body
    assert "updateInflightQuestionProfile(name, data.name);" in body


# ---------------------------------------------------------------- [16]
def test_web_deferred_draft_profile_sync():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "function updateDeferredDraftProfiles(oldName, newName) {" in source
    assert "function deferredDraftStorageKeys() {" in source
    profile_start = source.index("function updateDraftProfile(oldName, newName) {")
    profile_body = source[profile_start:profile_start + 400]
    assert "updateDeferredDraftProfiles(oldName, newName);" in profile_body
    consume_start = source.index("function consumeDeferredDraftForSession(")
    # 第一百六十轮 [14] 函数首部新增内存副本清理，窗口放宽
    consume_body = source[consume_start:consume_start + 1800]
    assert "safeSessionSet(DRAFT_PROFILE_KEY, payload.profile);" in consume_body


# ---------------------------------------------------------------- [15]
def test_custom_note_due_keeps_offset(patched_store):
    # 自定义文案提醒：预约移到过去的日期再改回来，due 保持
    # 原来的「预约日-1」偏移（第一百三十二轮 [15]）
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    appt = st.add_appointment(
        "妈妈", "复查", scheduled_at=_day(20) + "T09:00",
        status="upcoming",
    )
    aid = int(appt["id"])
    with st._lock, st._conn:
        st._conn.execute(
            "INSERT INTO reminders(title, note, due_at, session_id,"
            " profile, advance_days, appointment_id, done,"
            " created_at, updated_at)"
            " VALUES ('复查', '上次会诊单', ?, '', '妈妈', 0, ?, 0, ?, ?)",
            (_day(19), aid, T, T),
        )
    st._now = lambda: T2
    st.update_appointment_partial(aid, scheduled_at=_day(-3) + "T09:00")
    st.update_appointment_partial(aid, scheduled_at=_day(20) + "T09:00")
    due = st._conn.execute(
        "SELECT due_at FROM reminders WHERE appointment_id = ?", (aid,)
    ).fetchone()["due_at"]
    assert str(due)[:10] == _day(19), due


# ---------------------------------------------------------------- [17]
@pytest.mark.parametrize(
    "text",
    [
        "新冠抗原试纸两条杠，阴道出血",
        "血糖试纸显示阳性，阴道出血",
        "甲流试纸两条杠，阴道出血",
    ],
)
def test_non_pregnancy_test_strip_not_evidence(text):
    # 新冠/血糖/甲流试纸不是妊娠证据（第一百三十二轮 [17]）
    assert _red(text)["level"] != "emergency", text


def test_pregnancy_test_strip_still_evidence():
    assert _red("验孕试纸两条杠，阴道出血")["level"] == "emergency"
    assert _red("试纸两条杠，阴道出血")["level"] == "emergency"
