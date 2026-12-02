# -*- coding: utf-8 -*-
"""第一百三十四轮审查修复的回归测试。"""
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
        "怀孕6周，一点点血",
        "怀孕6周，一点血",
        "怀孕6周，就一点点血",
        "怀孕6周，一丁点血",
        "怀孕6周，几滴血",
    ],
)
def test_small_amount_bleeding_is_emergency(text):
    # 少量出血的口语写法同样是孕产期出血急症（第一百三十四轮 [1]）
    assert _red(text)["level"] == "emergency", text


def test_small_amount_bleeding_history_context():
    assert _red("今天一点点血", {"history": "孕6周"})["level"] == "emergency"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛到后背了是什么病",
        "胸痛疼醒了是什么病",
        "胸痛连着后背是什么病",
        "胸痛往肩膀窜是什么病",
        "胸痛疼得睡不着是什么病",
    ],
)
def test_definition_suffix_colloquial_acs(text):
    # 口语放射/痛醒描述不能被定义问句清洗整句丢弃
    # （第一百三十四轮 [2]）
    assert _red(text)["level"] == "emergency", text


def test_definition_pure_term_control():
    assert _red("胸痛是什么病")["level"] != "emergency"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在又疼了",
        "最近胸痛没有了，今天又疼起来了",
        "胸痛、呼吸困难都没有了，今天又犯了",
    ],
)
def test_recurrence_after_negation(text):
    # 后续分句的复发描述撤销后置否定（第一百三十四轮 [3]）
    assert _red(text)["level"] == "emergency", text


def test_recurrence_after_negation_control():
    assert _red("胸痛没有了，我最近开始跑步了")["level"] != "emergency"


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "我老婆给我吃了华法林，能吃布洛芬吗",
        "我老妈给我吃了华法林，能吃布洛芬吗",
        "我老公喂我吃了华法林，能吃布洛芬吗",
        "在我老婆的督促下吃了华法林，能吃布洛芬吗",
    ],
)
def test_family_gave_patient_medication(text):
    # 家属给患者服药是患者已摄入（第一百三十四轮 [4]）
    result = check_medication_safety(text, {"age": "52"})
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


def test_family_takes_medication_control():
    result = check_medication_safety(
        "我老婆吃华法林，能吃布洛芬吗", {"age": "52"}
    )
    assert result["level"] == "none", _titles(result)


# ---------------------------------------------------------------- [5][6][10]
@pytest.mark.parametrize(
    "text",
    [
        "我哄孩子吃药时吃了布洛芬",
        "我喂孩子吃药时吃了布洛芬",
        "我哄孩子吃药的时候吃了布洛芬",
        "我哄孩子吃了药后自己吃了布洛芬",
        "我哄孩子吃了布洛芬后自己吃了对乙酰氨基酚",
    ],
)
def test_care_context_patient_takes_own_medicine(text):
    # 照护孩子是时间状语，患者本人服药仍要告警
    # （第一百三十四轮 [5][6]）
    result = check_medication_safety(
        text, {"age": "65", "medications": "华法林 3mg 每日一次"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


@pytest.mark.parametrize(
    "text",
    [
        "我哄孩子吃了布洛芬",
        "我看着孩子把布洛芬吃了",
        "我哄孩子把药吃了",
    ],
)
def test_child_takes_medicine_still_family(text):
    # 孩子服下具体药物仍按家属（第一百三十四轮 [10]）
    result = check_medication_safety(text, {"age": "40"})
    assert result["level"] == "none", _titles(result)


# ---------------------------------------------------------------- [7]
def test_move_and_tail_edit_no_phantom_missing(tmp_path, patched_store):
    # 同秒改档案 + 改尾字段后重导入：不得因幻影缺行补插旧副本
    # （第一百三十四轮 [7]）
    src = _store(tmp_path, "s7src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("吃药", "2026-12-01", note="", profile="妈妈")
        src.add_reminder("吃药", "2026-12-01", note="n2", profile="妈妈")
        src.add_reminder("复查", "2026-12-08", note="n1", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.save_profile("爸爸", {})
    st.add_reminder("无关提醒", "2026-12-09", profile="妈妈")
    st.import_data(backup)
    rows = st._conn.execute(
        "SELECT id, title, note FROM reminders"
    ).fetchall()
    a_id = next(int(r["id"]) for r in rows
                if str(r["title"]) == "吃药" and str(r["note"]) == "")
    b_id = next(int(r["id"]) for r in rows
                if str(r["title"]) == "吃药" and str(r["note"]) == "n2")
    st._now = lambda: T2
    st.update_reminder(a_id, advance_days=7)
    st.update_reminder(b_id, profile="爸爸")
    st._now = lambda: T
    assert st.import_data(backup)["reminders"] == 0
    rows = st._conn.execute(
        "SELECT title, note, profile, advance_days FROM reminders"
    ).fetchall()
    pairs = sorted(
        (str(r["title"]), str(r["note"]), str(r["profile"]),
         int(r["advance_days"] or 0))
        for r in rows
    )
    assert pairs == [
        ("吃药", "", "妈妈", 7),
        ("吃药", "n2", "爸爸", 0),
        ("复查", "n1", "妈妈", 0),
        ("无关提醒", "", "妈妈", 0),
    ], pairs
    assert st.import_data(backup)["reminders"] == 0


# ---------------------------------------------------------------- [8]
def test_prefix_note_deleted_twin_restored(tmp_path, patched_store):
    # 前缀备注的孪生被删后：编辑行保留、被删行恢复、重复导入幂等
    # （第一百三十四轮 [8]）
    src = _store(tmp_path, "s8src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-01", note="n1", profile="妈妈")
        src.add_reminder("复查", "2026-12-01", note="n1e", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.import_data(backup)
    row1 = st._conn.execute(
        "SELECT id FROM reminders WHERE note = 'n1'"
    ).fetchone()
    row2 = st._conn.execute(
        "SELECT id FROM reminders WHERE note = 'n1e'"
    ).fetchone()
    st._now = lambda: T2
    st.update_reminder(int(row1["id"]), note="n1ex")
    st.delete_reminder(int(row2["id"]))
    st._now = lambda: T
    assert st.import_data(backup)["reminders"] == 1
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM reminders"
        ).fetchall()
    )
    assert notes == ["n1e", "n1ex"], notes
    assert st.import_data(backup)["reminders"] == 0


# ---------------------------------------------------------------- [9]
def test_fa0_reminder_link_tombstone_not_wildcard(patched_store):
    # fa=0 仅提醒链接的脱钩提醒：不能按同日其它预约的墓碑误杀
    # （第一百三十四轮 [9]）
    d = _day(14)
    backup = {
        "visit_records": [
            {"id": 10, "profile": "妈妈", "appointment_id": 0,
             "visit_date": _day(-10), "department": "内科",
             "doctor": "王医生", "facility": "", "diagnosis": "高血压",
             "advice": "", "prescription": "",
             "next_followup_date": d,
             "followup_appointment_id": 0,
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
        ],
    }
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    a1 = st.add_appointment(
        "妈妈", "体检", scheduled_at=d + "T08:00", status="upcoming",
    )
    tmp = st.add_reminder(
        "体检", d, note=d + " 08:00", profile="妈妈",
        appointment_id=int(a1["id"]),
    )
    st.delete_reminder(int(tmp["id"]))
    assert st.import_data(backup)["reminders"] == 1
    pending = st._conn.execute(
        "SELECT title FROM reminders WHERE done = 0"
    ).fetchall()
    assert [str(r["title"]) for r in pending] == ["复诊：高血压"]
    visit = st._conn.execute(
        "SELECT followup_reminder_id FROM visit_records"
    ).fetchone()
    assert int(visit["followup_reminder_id"]) != 0


# ---------------------------------------------------------------- [11][13][16]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_unassigned_cancel_keeps_sentinel():
    source = _app_js()
    start = source.index("async function send(")
    block = source[
        start:source.index("async function retryAfterReconnect", start)
    ]
    # 两个提前返回分支都回写未归属哨兵（第一百三十四轮 [11]）
    assert block.count(
        "safeSessionSet(DRAFT_PROFILE_KEY, UNASSIGNED_DRAFT_PROFILE);"
    ) >= 2
    # 确认后本地判定值同步，跨档案守卫不再用陈旧哨兵拦截
    # （第一百三十四轮 [13]）
    assert "let draftProfile = (" in block
    assert "draftProfile = currentProfile;" in block


def test_web_adopted_session_writes_sentinel():
    source = _app_js()
    start = source.index("function settleDraftForSession(")
    # 第一百五十五轮 [10][11] 函数首部新增在途读取标记块，窗口放宽
    body = source[start:start + 2800]
    assert "safeSessionGet(ADOPTED_SESSION_KEY) === target" in body
    assert "if (sessionProfile && !safeSessionGet(DRAFT_PROFILE_KEY))" in body
    assert body.count("UNASSIGNED_DRAFT_PROFILE") >= 2


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "试纸两条杠，测的是新冠，今天阴道出血",
        "新冠抗原检测结果昨天就出来了，试纸两条杠，今天阴道出血",
    ],
)
def test_non_pregnancy_strip_post_context(text):
    # 非孕语境出现在试纸之后同样排除（第一百三十四轮 [12]）
    assert _red(text)["level"] != "emergency", text


def test_pregnancy_strip_post_context_control():
    assert _red("试纸两条杠，阴道出血")["level"] == "emergency"


# ---------------------------------------------------------------- [14]
def test_noid_care_twins_reimport_idempotent(tmp_path, patched_store):
    # 无 id 备份的备注孪生重复导入不得补插旧副本
    # （第一百三十四轮 [14]）
    src = _store(tmp_path, "s14src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_care_item("妈妈", "换药", 30, note="n1")
        src.add_care_item("妈妈", "换药", 30, note="n2")
        backup = src.export_data()
        for row in backup["care_items"]:
            row.pop("id", None)
        backup["checksum"] = _backup_checksum(backup)
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    assert st.import_data(backup)["care_items"] == 2
    rows = st._conn.execute(
        "SELECT id, note FROM care_items"
    ).fetchall()
    target = next(int(r["id"]) for r in rows if str(r["note"]) == "n2")
    st._now = lambda: T2
    st.update_care_item_partial(target, note="n1e")
    st._now = lambda: T
    assert st.import_data(backup)["care_items"] == 0
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM care_items"
        ).fetchall()
    )
    assert notes == ["n1", "n1e"], notes
    assert st.import_data(backup)["care_items"] == 0


# ---------------------------------------------------------------- [15]
def test_visit_profile_move_clears_shared_link(patched_store):
    # 就诊改档案时清理其它就诊指向被迁移预约的遗留共享链接
    # （第一百三十四轮 [15]）
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.save_profile("爸爸", {})
    v1 = st.add_visit_record(
        "妈妈", visit_date=_day(-10), diagnosis="高血压",
        next_followup_date=_day(14),
    )
    v2 = st.add_visit_record(
        "妈妈", visit_date=_day(-20), diagnosis="糖尿病",
    )
    appt = st.add_appointment(
        "妈妈", "复诊：高血压", scheduled_at=_day(14) + "T09:00",
        status="upcoming",
    )
    with st._lock, st._conn:
        st._conn.execute(
            "UPDATE appointments SET owner_visit_id = ?, note = ?"
            " WHERE id = ?",
            (int(v1["id"]), f"由就诊记录 #{int(v1['id'])} 自动创建",
             int(appt["id"])),
        )
        st._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?"
            " WHERE id = ?",
            (int(appt["id"]), int(v2["id"])),
        )
    st._now = lambda: T2
    st.update_visit_record_partial(int(v1["id"]), profile="爸爸")
    v2_row = st._conn.execute(
        "SELECT followup_appointment_id FROM visit_records WHERE id = ?",
        (int(v2["id"]),),
    ).fetchone()
    assert int(v2_row["followup_appointment_id"]) == 0
    appt_row = st._conn.execute(
        "SELECT profile FROM appointments WHERE id = ?",
        (int(appt["id"]),),
    ).fetchone()
    assert str(appt_row["profile"]) == "爸爸"
