# -*- coding: utf-8 -*-
"""第一百三十三轮审查修复的回归测试。"""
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


# ---------------------------------------------------------------- [1][3]
@pytest.mark.parametrize(
    "text",
    [
        "我爸一直吃华法林，我还不舒服，今天头撞到门框",
        "我爸吃华法林，我还很不舒服，今天头撞到门框",
        "我爸吃华法林，我一直不太舒服，今天头撞到门框",
    ],
)
def test_uncomfortable_not_medication_continuation(text):
    # 「不舒服」里的「服」不是服药续用：家属抗凝药不能算到患者
    # 头上（第一百三十三轮 [1][3]）
    assert _red(text, {"age": "55"})["level"] != "emergency", text


def test_continuation_still_works_for_self_use():
    assert _red(
        "我爸吃华法林，我也在吃，今天头撞到门框",
        {"age": "55"},
    )["level"] == "emergency"


def test_uncomfortable_medication_no_warning():
    result = check_medication_safety(
        "我爸吃华法林，我还不舒服，能吃布洛芬吗", {"age": "55"}
    )
    assert result["level"] == "none", _titles(result)


# ---------------------------------------------------------------- [2]
def test_affinity_claim_requires_title_and_profile(tmp_path, patched_store):
    # 同秒改期行只凭到期日相同不能认领给被删的另一条提醒：
    # 被删行必须补回、改期行不能复制（第一百三十三轮 [2]）
    src = _store(tmp_path, "s2src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-01", note="", profile="妈妈")
        src.add_reminder("吃药", "2026-12-08", note="", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.import_data(backup)
    rows = st._conn.execute(
        "SELECT id, title FROM reminders"
    ).fetchall()
    a_id = next(int(r["id"]) for r in rows if str(r["title"]) == "复查")
    b_id = next(int(r["id"]) for r in rows if str(r["title"]) == "吃药")
    st._now = lambda: T2
    st.update_reminder(b_id, due_at="2026-12-01")
    st.delete_reminder(a_id)
    st._now = lambda: T
    assert st.import_data(backup)["reminders"] == 1
    pairs = sorted(
        (str(r["title"]), str(r["due_at"])[:10])
        for r in st._conn.execute(
            "SELECT title, due_at FROM reminders"
        ).fetchall()
    )
    assert set(pairs) == {("复查", "2026-12-01"), ("吃药", "2026-12-01")}, pairs
    assert st.import_data(backup)["reminders"] == 0


def test_affinity_claim_cross_profile(tmp_path, patched_store):
    # 跨档案同名提醒：改期行归爸爸，妈妈的被删行恢复
    # （第一百三十三轮 [2]）
    src = _store(tmp_path, "s2bsrc")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.save_profile("爸爸", {})
        src.add_reminder("复查", "2026-12-01", profile="妈妈")
        src.add_reminder("复查", "2026-12-08", profile="爸爸")
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.save_profile("爸爸", {})
    st.import_data(backup)
    rows = st._conn.execute(
        "SELECT id, profile FROM reminders"
    ).fetchall()
    mom = next(int(r["id"]) for r in rows if str(r["profile"]) == "妈妈")
    dad = next(int(r["id"]) for r in rows if str(r["profile"]) == "爸爸")
    st._now = lambda: T2
    st.update_reminder(dad, due_at="2026-12-01")
    st.delete_reminder(mom)
    st._now = lambda: T
    assert st.import_data(backup)["reminders"] == 1
    pairs = sorted(
        (str(r["profile"]), str(r["due_at"])[:10])
        for r in st._conn.execute(
            "SELECT profile, due_at FROM reminders"
        ).fetchall()
    )
    assert set(pairs) == {("妈妈", "2026-12-01"), ("爸爸", "2026-12-01")}, pairs
    assert st.import_data(backup)["reminders"] == 0


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "my mother is on warfarin. can i take ibuprofen?",
        "my father has diabetes. can i take ibuprofen?",
    ],
)
def test_english_period_is_clause_boundary(text):
    # 英文句点分句：家属分句只丢自身，患者提问仍参与用药检查
    # （第一百三十三轮 [4]）
    result = check_medication_safety(
        text, {"age": "52", "medications": "华法林 3mg 每日一次"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


# ---------------------------------------------------------------- [5][17]
@pytest.mark.parametrize(
    "text",
    [
        "新冠抗原检测试纸阳性，今天阴道出血",
        "艾滋试纸两条杠，阴道出血",
        "丙肝试纸两条杠，阴道出血",
        "核酸试纸显示阳性，阴道出血",
        "毒品试纸两条杠，阴道出血",
    ],
)
def test_non_pregnancy_strip_contexts(text):
    # 非妊娠检测试纸不是妊娠证据（第一百三十三轮 [5][17]）
    assert _red(text)["level"] != "emergency", text


def test_pregnancy_strip_still_evidence():
    assert _red("试纸两条杠，阴道出血")["level"] == "emergency"
    assert _red("验孕试纸两条杠，阴道出血")["level"] == "emergency"


# ---------------------------------------------------------------- [6][10]
@pytest.mark.parametrize(
    "text",
    [
        "我哄孩子吃了布洛芬，我感冒了能吃阿司匹林吗",
        "我看着孩子吃了布洛芬，我感冒了能吃阿司匹林吗",
        "我哄着孩子喝了布洛芬，我感冒了能吃阿司匹林吗",
    ],
)
def test_care_child_takes_medicine_not_patient(text):
    # 照护动词后紧跟服药动词是孩子服药，不能算患者重复用药
    # （第一百三十三轮 [6][10]）
    result = check_medication_safety(text, {"age": "40"})
    assert result["level"] == "none", _titles(result)


def test_care_patient_medicine_controls():
    ctx = {"age": "35", "medications": "华法林 3mg 每日一次"}
    assert "华法林与非甾体抗炎药" in _titles(
        check_medication_safety("我哄孩子睡了以后吃了布洛芬", ctx)
    )
    assert check_medication_safety("我给孩子喂了布洛芬", ctx)["level"] == "none"


# ---------------------------------------------------------------- [7]
def test_prefix_notes_do_not_swallow_survivor(tmp_path, patched_store):
    # 两条同秒备注互为前缀时，编辑后的长备注行仍是自己的存活行：
    # 重导入不能补插编辑前旧副本（第一百三十三轮 [7]）
    src = _store(tmp_path, "s7src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-01", note="复查", profile="妈妈")
        src.add_reminder("复查", "2026-12-01", note="复查血", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.import_data(backup)
    row = st._conn.execute(
        "SELECT id FROM reminders WHERE note = '复查'"
    ).fetchone()
    st._now = lambda: T2
    st.update_reminder(int(row["id"]), note="复查血常规")
    st._now = lambda: T
    assert st.import_data(backup)["reminders"] == 0
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM reminders"
        ).fetchall()
    )
    assert notes == ["复查血", "复查血常规"], notes
    assert st.import_data(backup)["reminders"] == 0


# ---------------------------------------------------------------- [8]
def test_noid_visit_note_final_fallback(tmp_path, patched_store):
    # 无 id 就诊备份的最终兜底认领同样核对备注归属
    # （第一百三十三轮 [8]）
    src = _store(tmp_path, "s8src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        for note in ("n1", "n2"):
            src.add_visit_record(
                "妈妈", visit_date="2026-01-01", diagnosis="高血压",
                department="内科", doctor="王医生", note=note,
            )
        backup = src.export_data()
        for row in backup["visit_records"]:
            row.pop("id", None)
        backup["checksum"] = _backup_checksum(backup)
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    assert st.import_data(backup)["visit_records"] == 2
    n1 = st._conn.execute(
        "SELECT id FROM visit_records WHERE note = 'n1'"
    ).fetchone()
    n2 = st._conn.execute(
        "SELECT id FROM visit_records WHERE note = 'n2'"
    ).fetchone()
    st._now = lambda: T2
    st.update_visit_record_partial(int(n1["id"]), note="n1e")
    st.delete_visit_record(int(n2["id"]))
    st._now = lambda: T
    assert st.import_data(backup)["visit_records"] == 1
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM visit_records"
        ).fetchall()
    )
    assert notes == ["n1e", "n2"], notes
    assert st.import_data(backup)["visit_records"] == 0


# ---------------------------------------------------------------- [9]
def test_reminder_csv_attaches_same_title_appointment(patched_store):
    # CSV 提醒的关联 ID 指向同号无关预约时，优先挂到同日同标题预约；
    # 取消无关预约不能删除提醒（第一百三十三轮 [9]）
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    a1 = st.add_appointment(
        "妈妈", "体检", scheduled_at=_day(5) + "T09:00",
        status="upcoming",
    )
    a2 = st.add_appointment(
        "妈妈", "复诊：高血压", scheduled_at=_day(5) + "T09:00",
        status="upcoming",
    )
    backup = {"reminders": [
        {"id": 40, "title": "复诊：高血压", "note": "复诊 " + _day(5),
         "due_at": _day(4), "session_id": "", "profile": "妈妈",
         "advance_days": 0, "repeat_days": 0, "repeat_until": "",
         "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
         "appointment_id": int(a1["id"]), "done": 0,
         "created_at": T, "updated_at": T},
    ]}
    assert st.import_data(backup)["reminders"] == 1
    linked = int(st._conn.execute(
        "SELECT appointment_id FROM reminders"
    ).fetchone()["appointment_id"])
    assert linked == int(a2["id"])
    st.update_appointment_partial(int(a1["id"]), status="cancelled")
    assert st._conn.execute(
        "SELECT COUNT(*) AS n FROM reminders"
    ).fetchone()["n"] == 1
    st.update_appointment_partial(int(a2["id"]), status="cancelled")
    assert st._conn.execute(
        "SELECT COUNT(*) AS n FROM reminders"
    ).fetchone()["n"] == 0


# ---------------------------------------------------------------- [11]
def test_same_phrase_not_symptom_modifier():
    # 「我也一样头晕」修饰症状，不是同药续用；单独的「我也一样」
    # 仍是续用（第一百三十三轮 [11]）
    result = check_medication_safety(
        "布洛芬；我爸吃华法林；我也一样头晕", {"age": "60"}
    )
    assert result["level"] == "none", _titles(result)
    assert _red(
        "我爸吃华法林，我也一样，今天头撞到门框",
        {"age": "55"},
    )["level"] == "emergency"
    assert _red(
        "我爸吃华法林，我跟他一样的头晕，今天头撞到门框",
        {"age": "55"},
    )["level"] != "emergency"


# ---------------------------------------------------------------- [12]
def test_web_launch_timeout_restores_composer():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("async function send(")
    block = source[
        start:source.index("async function retryAfterReconnect", start)
    ]
    assert "if (!launchedNewSession) {" in block
    assert "新建会诊仍在准备中，刚才的主诉未提交" in block
    assert "会话已切换，刚才的主诉未提交。" not in block


# ---------------------------------------------------------------- [13]
def test_web_unassigned_draft_needs_confirmation():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "const UNASSIGNED_DRAFT_PROFILE = '__unassigned_draft__';" in source
    assert "function settleDraftForSession(targetId, sessionProfile = '') {" in source
    assert "settleDraftForSession(activeSessionId, profile);" in source
    assert "settleDraftForSession(id, data.profile || '');" in source
    assert "draftProfile === UNASSIGNED_DRAFT_PROFILE" in source
    assert "是否按当前档案" in source


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "meds",
    ["华法林（已停用半周）", "华法林停用了半周了"],
)
def test_half_week_recent_stop(meds):
    # 停用半周仍在抗凝风险窗口：按当前用药处理
    # （第一百三十三轮 [14]）
    result = check_medication_safety("牙疼，能吃布洛芬吗", {
        "medications": meds,
    })
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


def test_two_half_weeks_is_long_stop():
    result = check_medication_safety("牙疼，能吃布洛芬吗", {
        "medications": "华法林（已停用两周半）",
    })
    assert result["level"] == "none", _titles(result)


# ---------------------------------------------------------------- [15]
@pytest.mark.parametrize(
    "text",
    [
        "半小时前孩子发烧39度",
        "一小时前孩子发烧39度",
        "几分钟前孩子发烧39度",
        "刚起床孩子发烧39度",
        "晚饭后孩子发烧39度",
    ],
)
def test_minutes_hours_time_prefix_family_child(text):
    # 分钟/小时前、刚起床、饭后 同样是家属孩子的时间前缀
    # （第一百三十三轮 [15]）
    assert _red(
        text, {"age": "45", "history": "正在化疗"}
    )["level"] != "emergency", text


def test_time_prefix_control():
    assert _red(
        "哄孩子时发烧39度", {"age": "45", "history": "正在化疗"}
    )["level"] == "emergency"


# ---------------------------------------------------------------- [16]
def test_shared_prefix_note_restores_deleted_twin(tmp_path, patched_store):
    # 两条备注共享前缀 + 删孪生：编辑行保留、被删行补回、重复导入幂等
    # （第一百三十三轮 [16]）
    src = _store(tmp_path, "s16src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_care_item("妈妈", "换药", 30, note="空腹")
        src.add_care_item("妈妈", "换药", 30, note="空腹，带报告")
        backup = src.export_data()
    finally:
        src.close()
    st = patched_store
    st._now = lambda: T
    st.save_profile("妈妈", {})
    st.import_data(backup)
    long_row = st._conn.execute(
        "SELECT id FROM care_items WHERE note = '空腹，带报告'"
    ).fetchone()
    short_row = st._conn.execute(
        "SELECT id FROM care_items WHERE note = '空腹'"
    ).fetchone()
    st._now = lambda: T2
    st.update_care_item_partial(
        int(long_row["id"]), note="空腹，带报告，加急"
    )
    st.delete_care_item(int(short_row["id"]))
    st._now = lambda: T
    assert st.import_data(backup)["care_items"] == 1
    notes = sorted(
        str(r["note"]) for r in st._conn.execute(
            "SELECT note FROM care_items WHERE profile='妈妈'"
        ).fetchall()
    )
    assert notes == ["空腹", "空腹，带报告，加急"], notes
    assert st.import_data(backup)["care_items"] == 0
