# -*- coding: utf-8 -*-
"""第一百三十五轮审查修复的回归测试。"""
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


def _notes(store, table, where="1=1"):
    return sorted(
        str(r["note"]) for r in store._conn.execute(
            f"SELECT note FROM {table} WHERE {where}"
        ).fetchall()
    )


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
        "咯血一个礼拜了是什么病",
        "胸痛一个礼拜了是什么病",
        "抽搐两个礼拜了是什么病",
        "胸痛是什么病，一个礼拜了",
    ],
)
def test_course_unit_week_colloquial(text):
    # 「礼拜」是口语周单位，病程不能因单位不识被当成定义问句
    # （第一百三十五轮 [1]）
    assert _red(text)["level"] == "emergency", text


def test_course_unit_week_control():
    assert _red("咯血一周了是什么病")["level"] == "emergency"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我给孩子喂药时吃了布洛芬",
        "我给孩子喂药后吃了布洛芬",
        "我给孩子吃药时吃了布洛芬",
        "我给孩子服药时自己吃了布洛芬",
    ],
)
def test_child_medication_time_clause_is_patient(text):
    # 「给孩子喂药/吃药时」是患者自己的时间状语（第一百三十五轮 [2]）
    ctx = {"age": "65", "medications": "华法林 3mg 每日一次"}
    result = check_medication_safety(text, ctx)
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "试纸两条杠，血糖偏高，今天阴道出血",
        "试纸两条杠，上周打了流感疫苗，今天见红",
        "试纸两条杠，最近大便有点干，今天阴道出血",
    ],
)
def test_pregnancy_strip_own_condition_not_stripped(text):
    # 试纸后文提及自身血糖/疫苗/大便不改变验孕语境
    # （第一百三十五轮 [3]）
    assert _red(text)["level"] == "emergency", text


@pytest.mark.parametrize(
    "text",
    [
        "试纸两条杠，测的是新冠，今天阴道出血",
        "新冠抗原检测结果昨天就出来了，试纸两条杠，今天阴道出血",
    ],
)
def test_pregnancy_strip_non_pregnancy_test(text):
    # 紧贴「测的是新冠」仍按非孕检测语境排除（第一百三十五轮 [3]）
    assert _red(text)["level"] != "emergency", text


# ---------------------------------------------------------------- [4][13]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，我又开始跑步了",
        "胸痛没有了，又复查了心电图一切正常",
        "胸痛已经没有了，他又去上班了",
        "呼吸困难没有了，又能正常走路了",
    ],
)
def test_later_you_is_not_recurrence(text):
    # 只有紧接复发类谓语的「又」才撤销否定（第一百三十五轮 [4][13]）
    assert _red(text)["level"] != "emergency", text


@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在又疼了",
        "胸痛没有了，今天又疼起来了",
        "胸痛没有了，今天又犯了",
    ],
)
def test_real_recurrence_still_positive(text):
    assert _red(text)["level"] == "emergency", text


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "今天抽了一点血",
        "产检抽了一点血",
        "今天打针出了一点点血",
    ],
)
def test_blood_draw_is_not_bleeding(text):
    # 采血/打针场景的「一点血」不是出血主诉（第一百三十五轮 [5]）
    assert _red(text, {"history": "孕6周"})["level"] != "emergency", text


def test_blood_draw_control():
    assert _red("怀孕6周，一点点血")["level"] == "emergency"


# ---------------------------------------------------------------- [6]
def test_drifted_twin_note_edit_is_idempotent(tmp_path):
    # 主键漂移的库里，同秒前缀备注被编辑后重复导入不能补插旧副本
    # （第一百三十五轮 [6]）
    src = _store(tmp_path, "s6")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-01", note="a", profile="妈妈")
        src.add_reminder("复查", "2026-12-01", note="n1e", profile="妈妈")
        src.add_reminder("复查", "2026-12-01", note="n1", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "d6")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_reminder("无关提醒", "2026-12-09", profile="妈妈")
        st.import_data(backup)
        rows = st._conn.execute(
            "SELECT id, note FROM reminders WHERE title='复查'"
        ).fetchall()
        target = next(int(r["id"]) for r in rows if str(r["note"]) == "n1e")
        st._now = lambda: T2
        st.update_reminder(target, note="n1ex")
        st._now = lambda: T
        assert st.import_data(backup)["reminders"] == 0
        assert st.import_data(backup)["reminders"] == 0
        assert _notes(st, "reminders", "title='复查'") == [
            "a", "n1", "n1ex",
        ]
    finally:
        st.close()


# ---------------------------------------------------------------- [7]
def test_claimed_sibling_note_is_survivor(tmp_path):
    # 兄弟行本轮自己认领的副本仍是它的存活证据：被删行应恢复、
    # 重复导入幂等（第一百三十五轮 [7]）
    src = _store(tmp_path, "s7")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-01", note="n1", profile="妈妈")
        src.add_reminder("复查", "2026-12-01", note="n1e", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "d7")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_reminder("无关提醒", "2026-12-09", profile="妈妈")
        st.import_data(backup)
        rows = st._conn.execute(
            "SELECT id, note FROM reminders WHERE title='复查'"
        ).fetchall()
        i_n1 = next(int(r["id"]) for r in rows if str(r["note"]) == "n1")
        i_n1e = next(int(r["id"]) for r in rows if str(r["note"]) == "n1e")
        st._now = lambda: T2
        st.update_reminder(i_n1e, note="n1")
        st.delete_reminder(i_n1)
        st._now = lambda: T
        assert st.import_data(backup)["reminders"] == 1
        assert st.import_data(backup)["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_drifted_move_and_edit_import_idempotent(tmp_path):
    # 漂移 + 改尾字段 + 改挂档案后重复导入不补插旧副本
    # （第一百三十五轮 [8]）
    src = _store(tmp_path, "s8")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("吃药", "2026-12-01", note="", profile="妈妈")
        src.add_reminder("吃药", "2026-12-01", note="n2", profile="妈妈")
        src.add_reminder("复查", "2026-12-08", note="n1", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "d8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st.add_reminder("无关提醒", "2026-12-09", profile="妈妈")
        st.import_data(backup)
        rows = st._conn.execute(
            "SELECT id, title, note FROM reminders"
        ).fetchall()
        a = next(
            int(r["id"]) for r in rows
            if str(r["title"]) == "吃药" and str(r["note"]) == ""
        )
        b = next(
            int(r["id"]) for r in rows
            if str(r["title"]) == "吃药" and str(r["note"]) == "n2"
        )
        st._now = lambda: T2
        st.update_reminder(a, advance_days=7)
        st.update_reminder(b, profile="爸爸")
        st._now = lambda: T
        assert st.import_data(backup)["reminders"] == 0
        assert st.import_data(backup)["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text",
    [
        "我把孩子哄睡后吃了布洛芬",
        "我给孩子喂完奶后吃了布洛芬",
        "我喂完孩子奶后吃了布洛芬",
        "我把孩子喂饱后吃了布洛芬",
    ],
)
def test_child_care_then_self_medication(text):
    # 「把孩子哄睡/喂完奶后」是患者自己的时间状语（第一百三十五轮 [9]）
    ctx = {"age": "65", "medications": "华法林 3mg 每日一次"}
    result = check_medication_safety(text, ctx)
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


# ---------------------------------------------------------------- [10]
def test_bare_baby_is_family_marker():
    # 裸「宝宝」/「我的宝宝」按家属称谓，不当作患者本人
    # （第一百三十五轮 [10]）
    ctx = {"age": "40", "medications": "华法林 3mg 每日一次"}
    result = check_medication_safety("华法林；我哄宝宝把布洛芬吃了", ctx)
    assert result["level"] == "none", _titles(result)
    for allergies in ("我的宝宝对青霉素过敏", "我宝宝对青霉素过敏"):
        result = check_medication_safety(
            "阿莫西林", {"age": "32", "allergies": allergies}
        )
        assert result["level"] == "none", _titles(result)


# ---------------------------------------------------------------- [11]
def test_web_inflight_profile_sanitized():
    # 在途记录不能写入哨兵档案，否则刷新后主诉无法恢复
    # （第一百三十五轮 [11]）
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("preserveOtherSessionInflight('', question);")
    block = source[start:start + 1200]
    assert "const inflightProfileRaw" in block
    assert "UNASSIGNED_DRAFT_PROFILE" in block
    assert "DELETED_DRAFT_PROFILE" in block
    assert "'__mixed_draft__'" in block
    assert "profile: inflightProfile," in block


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "上周孩子发烧39度",
        "去年孩子发烧39度",
        "上个月孩子发烧39度",
        "那天孩子发烧39度",
        "吃饭时孩子发烧39度",
    ],
)
def test_adult_time_prefix_child_subject(text):
    # 成人档案里「上周/去年/上个月/那天/吃饭时」的孩子是家属
    # （第一百三十五轮 [12]）
    ctx = {"age": "45", "history": "正在化疗"}
    assert _red(text, ctx)["level"] != "emergency", text


def test_adult_time_prefix_controls():
    ctx = {"age": "45", "history": "正在化疗"}
    assert _red("哄孩子时发烧39度", ctx)["level"] == "emergency"


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "text",
    [
        "我给我孩子吃布洛芬了",
        "我给我娃吃布洛芬了",
        "我喂我孩子吃布洛芬",
    ],
)
def test_gave_my_child_medication(text):
    # 「给我孩子吃」是家属服药，不是患者本人（第一百三十五轮 [14]）
    ctx = {"age": "65", "medications": "华法林 3mg 每日一次"}
    result = check_medication_safety(text, ctx)
    assert result["level"] == "none", _titles(result)


def test_gave_my_child_relay_control():
    result = check_medication_safety(
        "我老婆给我吃了华法林，能吃布洛芬吗", {"age": "52"}
    )
    assert "华法林与非甾体抗炎药" in _titles(result), _titles(result)


# ---------------------------------------------------------------- [15]
def test_duplicate_backup_ids_keep_both(tmp_path):
    # 同一备份内重复主键时后续行按无 id 处理，不能静默丢一条
    # （第一百三十五轮 [15]）
    st = _store(tmp_path, "d15")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_care_item("妈妈", "换药", 30, note="n2")
        backup = {
            "care_items": [
                {"id": 1, "profile": "妈妈", "title": "换药",
                 "interval_days": 30, "last_done_at": "",
                 "next_due_at": "", "note": "n1", "active": 1,
                 "created_at": T, "updated_at": T},
                {"id": 1, "profile": "妈妈", "title": "换药",
                 "interval_days": 30, "last_done_at": "",
                 "next_due_at": "", "note": "n2", "active": 1,
                 "created_at": T, "updated_at": T},
            ],
        }
        backup["checksum"] = _backup_checksum(backup)
        st.import_data(backup)
        notes = _notes(st, "care_items")
        assert "n1" in notes and "n2" in notes, notes
    finally:
        st.close()


# ---------------------------------------------------------------- [16]
def test_released_reminder_cleanup_after_relink(tmp_path):
    # 共享脱钩提醒在链接改写完成后才清理，不留幽灵提醒
    # （第一百三十五轮 [16]）
    st = _store(tmp_path, "d16")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        v1 = st.add_visit_record(
            "妈妈", visit_date=_day(-10), diagnosis="高血压",
            next_followup_date=_day(14),
        )
        v2 = st.add_visit_record(
            "妈妈", visit_date=_day(-20), diagnosis="糖尿病",
        )
        x = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=_day(14) + "T09:00",
            status="upcoming",
        )
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE appointments SET owner_visit_id = ? WHERE id = ?",
                (int(v1["id"]), int(x["id"])),
            )
        rem = st.ensure_reminder(
            "复诊：高血压", _day(13), note="复诊 " + _day(14),
            profile="妈妈", appointment_id=0, match_title=False,
        )
        rid = int(rem[0]["id"])
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE visit_records SET followup_appointment_id = ?,"
                " followup_reminder_id = ? WHERE id IN (?, ?)",
                (int(x["id"]), rid, int(v1["id"]), int(v2["id"])),
            )
        r2 = st.ensure_reminder(
            "复诊：高血压", _day(13), note="复诊 " + _day(14),
            profile="妈妈", appointment_id=int(x["id"]),
            match_title=False,
        )
        r2id = int(r2[0]["id"])
        st._now = lambda: T2
        assert st.set_visit_followup_links(
            int(v1["id"]), int(x["id"]), r2id
        )
        alive = st._conn.execute(
            "SELECT id FROM reminders WHERE id = ?", (rid,)
        ).fetchone()
        assert alive is None
        v2_row = st._conn.execute(
            "SELECT followup_appointment_id, followup_reminder_id"
            " FROM visit_records WHERE id = ?", (int(v2["id"]),),
        ).fetchone()
        assert int(v2_row["followup_appointment_id"]) == 0
        assert int(v2_row["followup_reminder_id"]) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [17]
def test_web_launch_send_queued_keeps_draft_profile():
    # 第二次提交被排队拦截时，恢复的草稿仍保留提交时的档案归属
    # （第一百三十五轮 [17]）
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    start = source.index("if (launchSendQueued) {")
    block = source[start:start + 600]
    assert "restoreComposer(question);" in block
    assert (
        "preserveDraftProfile(submittedProfileSnapshot, question);"
        in block
    )
