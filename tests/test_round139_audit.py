# -*- coding: utf-8 -*-
"""第一百三十九轮审查修复的回归测试。"""
import copy
from datetime import date, timedelta
from pathlib import Path

import pytest

import api_server
import memory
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


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _warned(text, ctx=None):
    return "华法林与非甾体抗炎药" in _alerts(text, ctx or WARFARIN)


def _day(off):
    return (date.today() + timedelta(days=off)).isoformat()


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
    "text,context,match",
    [
        ("宝宝今天又烧起来了", {"age": "2个月"}, "3 个月以下婴儿发热"),
        ("孩子化疗中，今天又烧起来了", {"history": "化疗中"},
         "免疫功能低下伴发热"),
        ("昨晚突然烧起来了", {"history": "化疗中"}, "免疫功能低下伴发热"),
    ],
)
def test_fever_onset_colloquial(text, context, match):
    # 「烧起来了」是口语起热（第一百三十九轮 [1]）
    assert match in _matches(text, context), text


def test_fever_onset_controls():
    assert "3 个月以下婴儿发热" not in _matches(
        "宝宝今天很精神", {"age": "2个月"}
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，头刚刚撞到门框",
        "我吃华法林，头刚才碰了一下",
        "我吃华法林，头昨晚磕到床角",
        "我吃华法林，头今天早上撞到门框",
    ],
)
def test_head_trauma_time_adverbs(text):
    # 头部与撞击之间的时间副词不能丢失外伤证据
    # （第一百三十九轮 [2]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [3]
def test_continuation_still_use_triage():
    assert "抗凝治疗期间头部外伤" in _matches(
        "我爸吃华法林，我依然在吃，今天头撞到门框"
    )


@pytest.mark.parametrize(
    "text",
    [
        "我爸吃华法林，我依然在吃，能吃布洛芬吗",
        "my father takes warfarin, I am still taking it, "
        "can I take ibuprofen?",
        "my father takes warfarin, I'm still on it, "
        "can I take ibuprofen?",
        "my father takes warfarin, I take it too, "
        "can I take ibuprofen?",
    ],
)
def test_continuation_still_use_medication(text):
    # 依然/依旧/照常 与 I am still taking it 都是患者续用
    # （第一百三十九轮 [3]）
    assert _warned(text, {"age": "45"}), text


# ---------------------------------------------------------------- [4]
def test_care_items_note_only_record_not_swallowed(tmp_path):
    # 同内容仅备注不同的复查计划不能被当成存活行吞掉
    # （第一百三十九轮 [4]）
    src_b = _store(tmp_path, "s4b")
    try:
        src_b._now = lambda: T
        src_b.save_profile("妈妈", {})
        src_b.add_care_item("妈妈", "换药", 30, note="n1")
        src_b._conn.execute(
            "UPDATE care_items SET next_due_at = '2026-12-01'"
        )
        backup_b = src_b.export_data()
    finally:
        src_b.close()
    src_a = _store(tmp_path, "s4a")
    try:
        src_a._now = lambda: T
        src_a.save_profile("妈妈", {})
        src_a.add_care_item("妈妈", "换药", 30, note="")
        src_a._conn.execute(
            "UPDATE care_items SET next_due_at = '2026-12-01'"
        )
        backup_a = src_a.export_data()
    finally:
        src_a.close()
    st = _store(tmp_path, "d4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(backup_b))
        assert st.import_data(copy.deepcopy(backup_a))["care_items"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM care_items"
            ).fetchall()
        )
        assert notes == ["", "n1"], notes
        assert st.import_data(copy.deepcopy(backup_a))["care_items"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，头上挨了一下",
        "我吃华法林，头挨了一巴掌",
        "我吃华法林，后脑勺挨了一下",
        "我吃华法林，摔了头疼",
    ],
)
def test_head_trauma_ai_variants(text):
    # 「挨了一下/一巴掌」与「摔了头疼」仍是头部外伤
    # （第一百三十九轮 [5]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_head_trauma_ai_control():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "头挨着枕头", {"medications": "华法林 3mg 每日一次"}
    )


# ---------------------------------------------------------------- [6][14]
@pytest.mark.parametrize(
    "text",
    [
        "咳嗽、胸痛都没有了，现在还是咳嗽",
        "发烧、胸痛都没有了，现在还在烧",
        "发热、咳嗽、胸痛都没有了，又咳嗽了",
    ],
)
def test_enumeration_negation_not_cancelled_by_other_item(text):
    # 枚举里别项症状的持续描述不能撤销整组否定
    # （第一百三十九轮 [6][14]）
    assert _red(text)["level"] != "emergency", text


@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在还是疼",
        "胸痛没有了，还在疼",
        "呼吸困难没有了，刚才又有点喘",
    ],
)
def test_enumeration_same_symptom_still_cancels(text):
    assert _red(text)["level"] == "emergency", text


# ---------------------------------------------------------------- [7]
def test_merged_drift_twin_restore_no_duplicate(tmp_path):
    # 合并库删除同秒孪生后重导入：只补回被删行，不复制存活行
    # （第一百三十九轮 [7]）
    def build_b(tag):
        st = _store(tmp_path, tag)
        try:
            st._now = lambda: T
            st.save_profile("P", {})
            r1 = st.add_reminder("复查", "2026-12-03", note="n2",
                                 profile="P", advance_days=0)
            st.add_reminder("复查", "2026-12-02", note="n1",
                            profile="P", advance_days=1)
            r3 = st.add_reminder("复查", "2026-12-02", note="n1",
                                 profile="P", advance_days=1)
            st._conn.execute(
                "UPDATE reminders SET done = 1 WHERE id IN (?, ?)",
                (int(r1["id"]), int(r3["id"])),
            )
            st._now = lambda: T2
            return st.export_data()
        finally:
            st.close()

    def build_a(tag):
        st = _store(tmp_path, tag)
        try:
            st._now = lambda: T
            st.save_profile("P", {})
            r1 = st.add_reminder("复查", "2026-12-03", note="n1",
                                 profile="P", advance_days=0)
            st.add_reminder("复查", "2026-12-02", note="n2",
                            profile="P", advance_days=1)
            st.add_reminder("吃药", "2026-12-02", note="n2",
                            profile="P", advance_days=1)
            r4 = st.add_reminder("复查", "2026-12-03", note="n2",
                                 profile="P", advance_days=1)
            st._conn.execute(
                "UPDATE reminders SET done = 1 WHERE id IN (?, ?)",
                (int(r1["id"]), int(r4["id"])),
            )
            st._now = lambda: T2
            return st.export_data()
        finally:
            st.close()

    backup_a = build_a("s7a")
    backup_b = build_b("s7b")
    st = _store(tmp_path, "d7")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        st.import_data(copy.deepcopy(backup_b))
        st._now = lambda: T2
        st.import_data(copy.deepcopy(backup_a))
        row = st._conn.execute(
            "SELECT id FROM reminders WHERE title='复查'"
            " AND due_at='2026-12-03' AND note='n2'"
            " AND advance_days=1 AND done=1"
        ).fetchone()
        st.delete_reminder(int(row["id"]), False)
        before = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
        ).fetchone()["n"]
        assert st.import_data(copy.deepcopy(backup_a))["reminders"] == 1
        after = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
        ).fetchone()["n"]
        assert int(after) == int(before) + 1, (before, after)
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_no_id_backup_cross_source_not_dropped(tmp_path):
    # 无 id 备份跨来源首次导入不能丢记录（第一百三十九轮 [8]）
    def build_b():
        st = _store(tmp_path, "s8b")
        try:
            st._now = lambda: T
            st.save_profile("P", {})
            st.add_reminder("复查", "2026-12-02", note="n2",
                            profile="P", advance_days=0)
            st._now = lambda: T2
            return st.export_data()
        finally:
            st.close()

    def build_a_no_ids():
        st = _store(tmp_path, "s8a")
        try:
            st._now = lambda: T
            st.save_profile("P", {})
            r1 = st.add_reminder("复查", "2026-12-03", note="n2",
                                 profile="P", advance_days=0)
            r2 = st.add_reminder("吃药", "2026-12-03", note="n2",
                                 profile="P", advance_days=0)
            st.add_reminder("复查", "2026-12-02", note="n1",
                            profile="P", advance_days=0)
            st.add_reminder("吃药", "2026-12-01", note="",
                            profile="P", advance_days=0)
            st._conn.execute(
                "UPDATE reminders SET done = 1 WHERE id IN (?, ?)",
                (int(r1["id"]), int(r2["id"])),
            )
            st._now = lambda: T2
            backup = st.export_data()
            for row in backup["reminders"]:
                row.pop("id", None)
            backup["checksum"] = _backup_checksum(backup)
            return backup
        finally:
            st.close()

    backup_a = build_a_no_ids()
    backup_b = build_b()
    st = _store(tmp_path, "d8")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        st.import_data(copy.deepcopy(backup_b))
        st._now = lambda: T2
        assert st.import_data(copy.deepcopy(backup_a))["reminders"] == 4
        assert st.import_data(copy.deepcopy(backup_a))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_import_cancelled_appointment_keeps_local_recovery(tmp_path):
    # 已取消预约的归属不能写回本地待就诊预约（半挂接）
    # （第一百三十九轮 [9]）
    d1 = _day(20)
    d2 = _day(25)
    st = _store(tmp_path, "d9")
    try:
        st._now = lambda: T
        vis = st.add_visit_record(
            "张三", 0, _day(-5), department="心内科",
            diagnosis="高血脂", next_followup_date=d1,
        )
        scheduled = api_server._schedule_followup_sync(st, int(vis["id"]))
        aid = int(scheduled["appointment"]["id"])
        st.update_appointment_partial(aid, status="cancelled")
        backup = st.export_data()
        backup.pop("checksum", None)
        st.delete_visit_record(int(vis["id"]))
        st.update_appointment_partial(aid, status="upcoming")
        st.import_data(backup)
        row = st._conn.execute(
            "SELECT owner_visit_id, note FROM appointments WHERE id = ?",
            (aid,),
        ).fetchone()
        assert int(row["owner_visit_id"]) == 0
        assert "自动创建" not in str(row["note"] or "")
        new_vis = st.list_visit_records("张三")[0]
        st.update_visit_record_partial(
            int(new_vis["id"]), next_followup_date=d2
        )
        still = st._conn.execute(
            "SELECT id FROM appointments WHERE id = ?", (aid,)
        ).fetchone()
        assert still is not None
        reminders = st.list_reminders(True, "张三")
        assert reminders, reminders
    finally:
        st.close()


# ---------------------------------------------------------------- [10][11]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_flush_draft_marks_unassigned():
    # 切后台/刷新落盘时同样写未归属哨兵（第一百三十九轮 [10]）
    source = _app_js()
    assert "function adoptedSessionUnrenderedDraft()" in source
    start = source.index("function flushDraftNow(")
    block = source[start:start + 2000]
    assert "adoptedSessionUnrenderedDraft()" in block
    assert "UNASSIGNED_DRAFT_PROFILE" in block


def test_web_send_early_submit_marks_unassigned():
    # 200ms 内提交也按未归属处理（第一百三十九轮 [11]）；
    # send() 随轮次增长，窗口放宽到 9000（第190轮复核 [8] 新增早退
    # 标记保留块后又下移）仍限于同一函数
    source = _app_js()
    start = source.index("async function send(")
    block = source[start:start + 9000]
    assert "adoptedSessionUnrenderedDraft()" in block
    assert "draftProfile = UNASSIGNED_DRAFT_PROFILE;" in block


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "It's been 1.5 weeks since I stopped warfarin, "
        "can I take ibuprofen?",
        "I have been off warfarin for a week and a half, "
        "can I take ibuprofen?",
        "A week and a half ago I stopped warfarin, "
        "can I take ibuprofen?",
    ],
)
def test_english_compound_weeks_off_since(text):
    # off/since 入口同样识别复合周时长（第一百三十九轮 [12]）
    assert _warned(text, {"age": "45"}), text


# ---------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "text",
    [
        "我陪老婆去医院后吃了布洛芬",
        "我带我女儿去医院后吃了布洛芬",
        "我陪儿子去医院后吃了布洛芬",
    ],
)
def test_care_time_clause_spouse_children(text):
    # 配偶与儿女同样是照护时间状语（第一百三十九轮 [13]）
    assert _warned(text), text


# ---------------------------------------------------------------- [15]
def test_csv_reminder_other_appointment_tombstone_not_wildcard(tmp_path):
    # 同日其它预约的墓碑不能误杀标题匹配另一预约的提醒
    # （第一百三十九轮 [15]）
    due = _day(14)
    day = _day(15)
    record = {
        "id": 7, "title": "复诊：高血压", "due_at": due,
        "session_id": "", "profile": "妈妈", "note": f"复诊 {day}",
        "advance_days": 0, "repeat_days": 0, "repeat_until": "",
        "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
        "appointment_id": 0, "done": False,
    }
    st = _store(tmp_path, "d15")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        a1 = st.add_appointment(
            "妈妈", "体检", scheduled_at=f"{day}T08:00",
            status="upcoming",
        )
        st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=f"{day}T09:00",
            status="upcoming",
        )
        reminder = st.add_reminder(
            "体检提醒", due, note="体检", profile="妈妈",
            appointment_id=int(a1["id"]),
        )
        st.delete_reminder(int(reminder["id"]))
        result = st.import_data({"reminders": [record]})
        assert result.get("reminders") == 1, result
    finally:
        st.close()


# ---------------------------------------------------------------- [16]
def test_reserved_profile_name_rejected():
    # 「未指定」只在用户入口拦截；导入/恢复历史同名档案必须放行
    # （第一百三十九轮 [16]、第一百四十轮 [5]）
    with pytest.raises(ValueError):
        api_server._validate_profile_name_value("未指定")
    assert memory.session_store._normalize_profile_name(
        "未指定", strict=True
    ) == "未指定"
    assert api_server._validate_profile_name_value("妈妈") == "妈妈"
