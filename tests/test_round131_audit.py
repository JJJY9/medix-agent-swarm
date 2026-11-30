# -*- coding: utf-8 -*-
"""第一百三十一轮审查修复的回归测试。"""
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
        "宝宝发烧了网上说要多喝水",
        "孩子发烧了网上说要多喝水",
        "新生儿发烧了网上说要多喝水",
        "我宝宝发烧了网上说要多喝水",
    ],
)
def test_baby_fever_quote_kept(text):
    # 患儿发热 + 引述短语不能把病情一并剥掉（第一百三十一轮 [1]）
    assert _red(text, {"age": "2个月"})["level"] == "emergency", text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胎心胎芽都有了，今天出血",
        "试纸两条杠，阴道出血",
        "可见胎心搏动及胎芽，阴道流血",
        "胎停，阴道出血",
    ],
)
def test_pregnancy_evidence_ultrasound_and_strip(text):
    # 胎心/胎芽/胎停/裸试纸同样构成孕产证据（第一百三十一轮 [2]）
    result = _red(text)
    assert result["level"] == "emergency", result
    assert "孕产期出血" in (result.get("matches") or [])


def test_pregnancy_evidence_ovulation_control():
    assert _red("排卵试纸两条杠，今天出血")["level"] != "emergency"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "胸口痛是什么病啊，我疼了一整天了",
        "咯血是什么病，咳了一整天了",
        "呼吸困难是什么病，喘了一晚上",
    ],
)
def test_whole_day_course_markers(text):
    # 整日/整晚病程词同样是真实病程（第一百三十一轮 [3]）
    assert _red(text)["level"] == "emergency", text


def test_whole_day_course_definition_control():
    assert _red("胸痛怎么预防")["level"] != "emergency"


# ---------------------------------------------------------------- [4]
def test_visit_tail_differs_not_swallowed(tmp_path, patched_store):
    # 尾字段（advice）不同的孪生：编辑+删除后重导入，被删行的
    # advice 必须恢复，存活行不能复制（第一百三十一轮 [4]）
    src = _store(tmp_path, "v4src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_visit_record(
            "妈妈", visit_date="2026-01-01", diagnosis="高血压",
            department="内科", doctor="王医生", advice="a1", note="n1",
        )
        src.add_visit_record(
            "妈妈", visit_date="2026-01-01", diagnosis="高血压",
            department="内科", doctor="王医生", advice="a2", note="",
        )
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("爸爸", {})
    with st._lock, st._conn:
        for _ in range(3):
            st._conn.execute(
                "INSERT INTO visit_records(profile, visit_date, diagnosis,"
                " department, doctor, note, created_at, updated_at)"
                " VALUES ('爸爸','2026-02-02','x','y','z','',?,?)",
                (T, T),
            )
    st.import_data(backup)
    rows = st._conn.execute(
        "SELECT id, note FROM visit_records WHERE profile='妈妈'"
    ).fetchall()
    edited_id = next(int(r["id"]) for r in rows if not r["note"])
    deleted_id = next(int(r["id"]) for r in rows if r["note"] == "n1")
    st._now = lambda: T2
    st.update_visit_record_partial(edited_id, advice="a2c")
    st.delete_visit_record(deleted_id)
    st._now = lambda: T
    st.import_data(backup)
    pairs = sorted(
        (str(r["advice"]), str(r["note"]))
        for r in st._conn.execute(
            "SELECT advice, note FROM visit_records WHERE profile='妈妈'"
        ).fetchall()
    )
    assert pairs == [("a1", "n1"), ("a2c", "")], pairs


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "孩子吃华法林，我也在吃，今天头撞到门框",
        "我爸吃华法林，我也在吃，今天头撞到门框",
    ],
)
def test_family_drug_with_self_continuation(text):
    # 家属用药后接「我也在吃」：患者本人在用药（第一百三十一轮 [5]）
    assert _red(text, {"age": "50"})["level"] == "emergency", text


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text,ctx",
    [
        ("今天早上孩子头磕到桌角",
         {"age": "50", "medications": "华法林 3mg 每日一次"}),
        ("昨天晚上孩子头磕到桌角",
         {"age": "50", "medications": "华法林 3mg 每日一次"}),
        ("今天早上孩子发烧39度", {"age": "50", "history": "正在化疗"}),
        ("前天孩子发烧39度", {"age": "50", "history": "正在化疗"}),
    ],
)
def test_time_prefix_family_child_is_family(text, ctx):
    # 时间状语前缀不改变「孩子」主语是家属（第一百三十一轮 [6]）
    assert _red(text, ctx)["level"] != "emergency", text


def test_care_context_after_time_prefix_kept():
    assert _red(
        "哄孩子时发烧39度", {"age": "50", "history": "正在化疗"}
    )["level"] == "emergency"


# ---------------------------------------------------------------- [7][15]
def test_care_note_tail_restores_deleted(tmp_path, patched_store):
    # care_items 备注纳入尾字段：主键漂移下恢复被删备注且不复制
    # （第一百三十一轮 [7][15]）
    src = _store(tmp_path, "c7src")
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
    n1 = int(st._conn.execute(
        "SELECT id FROM care_items WHERE profile='妈妈' AND note='n1'"
    ).fetchone()["id"])
    st._now = lambda: T2
    st.delete_care_item(n1)
    st._now = lambda: T
    st.import_data(backup)
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM care_items WHERE profile='妈妈'"
        ).fetchall()
    )
    assert notes == ["", "", "n1", "n2"], notes
    assert st.import_data(backup)["care_items"] == 0


# ---------------------------------------------------------------- [8]
def test_noid_metric_restore_numeric_no_duplicate(tmp_path, patched_store):
    # 无 id 指标：数值归一化后删除一条重导入应只补回被删读数，
    # 存活读数不能复制（第一百三十一轮 [8]）
    src = _store(tmp_path, "m8src")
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
    mid = int(st._conn.execute(
        "SELECT id FROM health_metrics WHERE value1 = 110"
    ).fetchone()["id"])
    st._now = lambda: T2
    st.delete_metric(mid)
    st._now = lambda: T
    assert st.import_data(backup)["metrics"] == 1
    values = sorted(
        float(r["value1"]) for r in st._conn.execute(
            "SELECT value1 FROM health_metrics"
        ).fetchall()
    )
    assert values == [110.0, 120.0], values


# ---------------------------------------------------------------- [9]
def test_tombstone_blocks_attached_pending_reminder(patched_store):
    # 预约墓碑同样拦住直接挂在该预约上的 pending 提醒复活
    # （第一百三十一轮 [9]）
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    appt = st.add_appointment(
        "妈妈", "复查", scheduled_at=_day(20) + "T09:00",
        status="upcoming",
    )
    aid = int(appt["id"])
    rem, _ = st.ensure_reminder(
        "复诊：复查", _day(19), note="复诊 " + _day(20), profile="妈妈",
        appointment_id=aid, match_title=False,
    )
    rid = int(rem["id"])
    st._now = lambda: T2
    st.update_appointment_partial(aid, scheduled_at=_day(-3) + "T09:00")
    backup = st.export_data()
    st.delete_reminder(rid)
    assert st.get_app_state(f"reminder_deleted_{aid}")
    st._now = lambda: T
    st.import_data(backup)
    pending = st._conn.execute(
        "SELECT id FROM reminders WHERE appointment_id = ? AND done = 0",
        (aid,),
    ).fetchall()
    assert not pending, [dict(r) for r in pending]


def test_tombstone_blocks_detached_auto_reminder(patched_store):
    # 遗留形态（appointment_id=0、备注「复诊 日期」）的自动提醒
    # 同样被墓碑拦住（第一百三十一轮 [9]）
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    day = _day(14)
    backup = {
        "reminders": [
            {"id": 40, "title": "复诊：高血压", "note": "复诊 " + day,
             "due_at": _day(13), "session_id": "", "profile": "妈妈",
             "advance_days": 0, "repeat_days": 0, "repeat_until": "",
             "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
             "appointment_id": 0, "done": 0,
             "created_at": T, "updated_at": T},
        ],
        "appointments": [
            {"id": 30, "profile": "妈妈", "title": "复诊：高血压",
             "department": "内科", "doctor": "王医生", "location": "",
             "scheduled_at": day + "T09:00", "status": "upcoming",
             "owner_visit_id": 0, "note": "",
             "created_at": T, "updated_at": T},
        ],
    }
    st.import_data(backup)
    appt = int(st._conn.execute(
        "SELECT id FROM appointments WHERE profile='妈妈'"
    ).fetchone()["id"])
    rem = int(st._conn.execute(
        "SELECT id FROM reminders WHERE done = 0"
    ).fetchone()["id"])
    st.set_app_state(f"reminder_deleted_{appt}", st._now())
    st.delete_reminder(rem)
    st._now = lambda: T2
    st.import_data(backup)
    pending = st._conn.execute(
        "SELECT id FROM reminders WHERE done = 0"
    ).fetchall()
    assert not pending, [dict(r) for r in pending]


# ---------------------------------------------------------------- [10][11][14]
def test_care_child_medication_ownership():
    ctx = {"age": "35", "medications": "华法林 3mg 每日一次"}
    # 「我喂孩子吃了布洛芬」是家属用药：不能报本人相互作用
    result = check_medication_safety(
        "华法林 3mg 每日一次；我喂孩子吃了布洛芬", ctx
    )
    assert result["level"] == "none", _titles(result)
    # 哺乳时间状语说明是患者本人在吃
    result = check_medication_safety(
        "华法林 3mg 每日一次；我给孩子喂奶时吃了布洛芬", ctx
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)
    # 生完小孩后的用药属于患者本人
    result = check_medication_safety(
        "我生完小孩后一直吃华法林，能吃布洛芬吗", {"age": "45"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


# ---------------------------------------------------------------- [12]
def test_web_resolve_rename_syncs_draft_and_inflight():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("async function resolveRenamedActiveProfile()")
    end = source.index("async function initProfiles()", start)
    body = source[start:end]
    assert "updateInflightQuestionProfile(name, data.name);" in body
    assert "updateDraftProfile(name, data.name);" in body
    assert body.index(
        "updateInflightQuestionProfile(name, data.name);"
    ) < body.index("setActiveProfile(data.name)")


# ---------------------------------------------------------------- [13]
def test_web_launch_queue_second_submit_blocked():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index(
        "if (pendingLaunchNewSession && !launchNewSessionSettled) {"
    )
    launch_guard = source.index("if (launchSendQueued) {", start)
    inflight_write = source.index(
        "preserveOtherSessionInflight('', question);", start
    )
    assert launch_guard < inflight_write
    assert "launchSendQueued = true;" in source


# ---------------------------------------------------------------- [17]
def test_web_shared_session_pointer_conditional_clear():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "function clearPersistedSessionId(target) {" in source
    assert "safeStorageGet('medix.session') === abandoned" in source
    assert "clearPersistedSessionId(abandonedSession);" in source
    assert "clearPersistedSessionId(id);" in source
    assert "clearPersistedSessionId(resetSession);" in source
    assert (
        "if (sessionId && safeStorageGet('medix.session') === sessionId)"
        in source
    )


# ---------------------------------------------------------------- [16]
def test_reschedule_api_note_due_recompute(patched_store):
    # API「创建提醒」生成的「YYYY-MM-DD HH:MM …」文案同样按预约日
    # 重算 due，过去日期往返后不能漂移（第一百三十一轮 [16]）
    st = patched_store
    st._now = lambda: T2
    st.save_profile("妈妈", {})
    appt = st.add_appointment(
        "妈妈", "复查", scheduled_at=_day(20) + "T09:00",
        status="upcoming",
    )
    aid = int(appt["id"])
    note = _day(20) + " 09:00 内科 王医生"
    with st._lock, st._conn:
        st._conn.execute(
            "INSERT INTO reminders(title, note, due_at, session_id,"
            " profile, advance_days, appointment_id, done,"
            " created_at, updated_at)"
            " VALUES ('复查', ?, ?, '', '妈妈', 0, ?, 0, ?, ?)",
            (note, _day(19), aid, T, T),
        )
    st._now = lambda: T
    st.update_appointment_partial(aid, scheduled_at=_day(-3) + "T09:00")
    st.update_appointment_partial(aid, scheduled_at=_day(20) + "T09:00")
    due = st._conn.execute(
        "SELECT due_at FROM reminders WHERE appointment_id = ?", (aid,)
    ).fetchone()["due_at"]
    assert str(due)[:10] == _day(19), due
