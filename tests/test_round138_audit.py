# -*- coding: utf-8 -*-
"""第一百三十八轮审查修复的回归测试。"""
import copy
from datetime import date, timedelta
from pathlib import Path

import pytest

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


def _warned(text, ctx=None):
    result = check_medication_safety(text, ctx or WARFARIN)
    return "华法林与非甾体抗炎药" in [
        a.get("title") for a in result.get("alerts") or []
    ]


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
    "text",
    [
        "我吃华法林，头当时就撞到桌角了",
        "我吃华法林，头就磕了一下",
        "我吃华法林，头一不留神撞到桌角",
        "我吃华法林，头一滑撞到门框",
    ],
)
def test_head_trauma_adverb_insertion(text):
    # 就/一不留神/一滑 插入同样是头部外伤（第一百三十八轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "抽搐了十几秒是什么病",
        "晕厥了几秒是什么病",
        "抽搐了几秒钟是什么病",
        "胸痛一刻钟是什么病",
    ],
)
def test_definition_seconds_course_unit(text):
    # 秒/秒钟/刻钟是真实病程单位（第一百三十八轮 [2]）
    assert _red(text)["level"] == "emergency", text


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "我陪我妈去医院后吃了布洛芬",
        "我带我妈去医院看病后吃了布洛芬",
        "我陪爸爸去医院复查后吃了布洛芬",
    ],
)
def test_care_for_parent_time_clause(text):
    # 陪父母就医同样是患者的时间状语（第一百三十八轮 [3]）
    assert _warned(text), text


def test_care_for_parent_control():
    assert not _warned("给我妈吃布洛芬")


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "没打算怀孕，却怀孕了，见红",
        "我已经怀孕了，本来没打算怀孕，阴道出血",
    ],
)
def test_pregnancy_intent_scoped_to_mention(text):
    # 意图抑制只作用于被修饰的那次「怀孕」
    # （第一百三十八轮 [4]）
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "打算怀孕，阴道出血",
        "不打算怀孕，阴道出血",
    ],
)
def test_pregnancy_intent_only_control(text):
    assert "孕产期出血" not in _matches(text), text


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "今天打了头孢",
        "打了头孢曲松，能吃华法林吗",
        "头挨着枕头",
    ],
)
def test_head_trauma_false_positive_controls(text):
    # 「打了头孢」「头挨着」不是头部外伤（第一百三十八轮 [5]）
    assert "抗凝治疗期间头部外伤" not in _matches(text, WARFARIN), text


def test_head_trauma_still_positive():
    assert "抗凝治疗期间头部外伤" in _matches(
        "我吃华法林，今天被人打了头"
    )


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "I stopped warfarin a week and a half ago, can I take ibuprofen?",
        "I stopped warfarin one and a half weeks ago, can I take ibuprofen?",
        "I stopped warfarin a couple of weeks ago, can I take ibuprofen?",
        "I stopped warfarin 1.5 weeks ago, can I take ibuprofen?",
    ],
)
def test_english_compound_recent_stop(text):
    # 英文复合周时长同样属近期停药（第一百三十八轮 [6]）
    assert _warned(text, {"age": "45"}), text


def test_english_compound_recent_stop_control():
    assert not _warned(
        "I stopped warfarin a year ago, can I take ibuprofen?",
        {"age": "45"},
    )


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "没觉得胸痛",
        "没感到胸痛",
        "没有觉得胸痛",
        "没觉得胸口疼",
        "胸痛倒是没有",
        "胸痛倒是没有，就是有点胸闷",
        "胸痛没觉得",
    ],
)
def test_colloquial_negation(text):
    # 觉得/感到/倒是没有 是口语否定（第一百三十八轮 [7]）
    assert _red(text)["level"] != "emergency", text


def test_colloquial_negation_controls():
    assert _red("没有胸痛")["level"] != "emergency"
    assert _red("胸痛")["level"] == "emergency"


# ---------------------------------------------------------------- [8]
def test_no_id_soft_twin_restore(tmp_path):
    # 无 id 备份的软字段孪生：删除恢复必须补回被删行、不复制存活行
    # （第一百三十八轮 [8]）
    backup = {
        "reminders": [
            {"profile": "奶奶", "title": "吃药",
             "due_at": "2026-12-02", "note": "n1", "advance_days": 0,
             "done": 0, "created_at": T, "updated_at": T},
            {"profile": "奶奶", "title": "复查",
             "due_at": "2026-12-02", "note": "n1", "advance_days": 0,
             "done": 0, "created_at": T, "updated_at": T},
        ],
    }
    backup["checksum"] = _backup_checksum(backup)
    st = _store(tmp_path, "d8")
    try:
        st._now = lambda: T
        st.save_profile("奶奶", {})
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        row = st._conn.execute(
            "SELECT id FROM reminders WHERE title = ?", ("吃药",)
        ).fetchone()
        st.delete_reminder(int(row["id"]), True)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        titles = sorted(
            str(r["title"]) for r in st._conn.execute(
                "SELECT title FROM reminders"
            ).fetchall()
        )
        assert titles == ["吃药", "复查"], titles
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_same_second_export_not_same_origin(tmp_path):
    # 导出与写入同秒时，内容不符的未编辑行仍判不同源：
    # 删除副本后恢复必须补回正确记录（第一百三十八轮 [9]）
    src = _store(tmp_path, "s9")
    try:
        src.save_profile("爸爸", {})
        src._now = lambda: T2
        src.add_reminder("吃药", "2026-12-02", note="n1e", profile="爸爸",
                         advance_days=1)
        src._now = lambda: T
        src.add_reminder("复查", "2026-12-01", note="", profile="爸爸",
                         advance_days=1)
        src._conn.execute("UPDATE reminders SET done = 1 WHERE id = 2")
        src._now = lambda: T2
        src.add_reminder("吃药", "2026-12-02", note="n1", profile="爸爸",
                         advance_days=0)
        src._conn.execute("UPDATE reminders SET done = 1 WHERE id = 3")
        src._now = lambda: T2
        src.add_reminder("吃药", "2026-12-01", note="", profile="爸爸",
                         advance_days=1)
        src._conn.execute("UPDATE reminders SET done = 1 WHERE id = 4")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "d9")
    try:
        st._now = lambda: T2
        st.save_profile("X爸爸", {})
        st.add_reminder("X吃药", "2026-12-02", note="x", profile="X爸爸")
        st._now = lambda: T
        st.add_reminder("X复查", "2026-12-01", note="x", profile="X爸爸")
        st._now = lambda: T2
        st.add_reminder("X吃药", "2026-12-02", note="x", profile="X妈妈")
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 4
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        victim = st._conn.execute(
            "SELECT id FROM reminders WHERE due_at = '2026-12-01'"
            " AND note = '' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        st._conn.execute(
            "DELETE FROM reminders WHERE id = ?", (int(victim["id"]),)
        )
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        restored = st._conn.execute(
            "SELECT title FROM reminders WHERE due_at = '2026-12-01'"
            " AND note = '' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert str(restored["title"]) == "吃药"
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_import_shared_reminder_tombstone_no_dangling(tmp_path):
    # 删除共享提醒后再导入：墓碑不能留下悬空 followup_reminder_id
    # （第一百三十八轮 [10]）
    def build_source():
        src = _store(tmp_path, "s10")
        try:
            src._now = lambda: T
            src.save_profile("P", {})
            v2 = src.add_visit_record(
                "P", visit_date="2026-11-02", diagnosis="乙",
                next_followup_date="2027-07-01",
            )
            v1 = src.add_visit_record(
                "P", visit_date="2026-11-01", diagnosis="甲",
                next_followup_date="2027-06-01",
            )
            src.add_appointment(
                "P", "复查甲", scheduled_at="2027-06-01T09:00",
                status="upcoming",
                note=f"由就诊记录 #{int(v1['id'])} 自动创建",
                owner_visit_id=int(v1["id"]),
            )
            r = src.add_reminder(
                "复查甲", "2027-05-31", note="复查 2027-06-01",
                profile="P",
            )
            assert src.set_visit_followup_links(
                int(v2["id"]), 0, int(r["id"])
            )
            assert src.set_visit_followup_links(
                int(v1["id"]), 0, int(r["id"])
            )
            return src.export_data()
        finally:
            src.close()

    backup = build_source()
    st = _store(tmp_path, "d10b")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        st.import_data(copy.deepcopy(backup))
        rid = int(st._conn.execute(
            "SELECT id FROM reminders WHERE done = 0"
            " ORDER BY id LIMIT 1"
        ).fetchone()["id"])
        st.delete_reminder(rid, True)
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT v.id AS vid, v.followup_reminder_id AS fr"
            " FROM visit_records v"
            " LEFT JOIN reminders r ON r.id = v.followup_reminder_id"
            " WHERE v.followup_reminder_id != 0 AND r.id IS NULL"
        ).fetchall()
        assert not rows, [tuple(r) for r in rows]
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "我喂孩子吃完饭给他吃了布洛芬",
        "我陪孩子吃完饭给他吃了布洛芬",
        "我喂孩子喝完水给她吃了布洛芬",
        "我给孩子喂完饭后他吃了布洛芬",
        "我给孩子洗完澡后给他吃了布洛芬",
    ],
)
def test_pronoun_child_medication_not_patient(text):
    # 归一化擦掉家属称谓后，余句仍是给他人服药
    # （第一百三十八轮 [11]）
    assert not _warned(text), text


def test_pronoun_child_medication_controls():
    assert _warned("我给孩子喂完奶后吃了布洛芬")
    assert not _warned("我喂孩子吃了布洛芬")


# ---------------------------------------------------------------- [12]
def test_web_adopted_draft_marked_unassigned():
    # 采纳会话尚未渲染时输入的草稿必须标记未归属
    # （第一百三十八轮 [12]）
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    # 第一百三十九轮 [10] 起判定抽成公共函数，saveDraft 与 flushDraftNow
    # 共用；saveDraft 仍须在未渲染采纳会话期间写未归属哨兵
    helper = source[source.index("function adoptedSessionUnrenderedDraft()"):]
    assert "safeSessionGet(ADOPTED_SESSION_KEY) === ownerSnapshot" in helper[:600]
    assert "renderedSessionId !== ownerSnapshot" in helper[:600]
    start = source.index("function saveDraft() {")
    block = source[start:start + 2600]
    assert "adoptedSessionUnrenderedDraft()" in block
    assert "UNASSIGNED_DRAFT_PROFILE" in block


# ---------------------------------------------------------------- [13]
@pytest.mark.parametrize(
    "text",
    [
        "化疗期间最近一直烧心",
        "胸口一直烧灼感",
    ],
)
def test_heartburn_not_fever(text):
    # 烧心/烧灼不是发热（第一百三十八轮 [13]）
    assert "免疫功能低下伴发热" not in _matches(
        text, {"history": "化疗中"}
    ), text


# ---------------------------------------------------------------- [14]
@pytest.mark.parametrize(
    "text",
    [
        "呼吸困难没有了，但还是咳嗽",
        "胸痛没有了，但还在喘",
        "抽搐没有了，不过还是持续发烧",
    ],
)
def test_cross_symptom_does_not_cancel_negation(text):
    # 不同症状的持续描述不撤销否定（第一百三十八轮 [14]）
    assert _red(text)["level"] != "emergency", text


@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在还是疼",
        "胸痛没有了，疼得厉害",
        "呼吸困难没有了，刚才又有点喘",
        "胸痛没有了，现在又疼了",
    ],
)
def test_same_symptom_still_cancels_negation(text):
    assert _red(text)["level"] == "emergency", text


def test_same_symptom_infant_fever():
    assert "3 个月以下婴儿发热" in _matches(
        "宝宝发烧没有了，现在还在烧", {"age": "2个月"}
    )


# ---------------------------------------------------------------- [15]
def test_tombstone_keeps_shared_reminder_any_order(tmp_path):
    # 墓碑对共享提醒的处理不能依赖备份内就诊顺序
    # （第一百三十八轮 [15]）
    c = "2026-11-01T10:00:00"
    da, db = _day(20), _day(30)

    def build_backup(order):
        visits = {
            "A": {"id": 5, "profile": "P", "appointment_id": 0,
                  "visit_date": _day(-10), "department": "",
                  "doctor": "", "facility": "", "diagnosis": "VA",
                  "advice": "", "prescription": "",
                  "next_followup_date": da,
                  "followup_appointment_id": 1,
                  "followup_reminder_id": 3, "note": "",
                  "created_at": c, "updated_at": c},
            "B": {"id": 4, "profile": "P", "appointment_id": 0,
                  "visit_date": _day(-11), "department": "",
                  "doctor": "", "facility": "", "diagnosis": "VB",
                  "advice": "", "prescription": "",
                  "next_followup_date": db,
                  "followup_appointment_id": 2,
                  "followup_reminder_id": 3, "note": "",
                  "created_at": c, "updated_at": c},
        }
        backup = {
            "profiles": [{"name": "P", "created_at": c,
                          "updated_at": c}],
            "appointments": [
                {"id": 1, "profile": "P", "title": "FUP-A",
                 "department": "", "doctor": "", "location": "",
                 "status": "upcoming", "scheduled_at": f"{da}T09:00",
                 "note": "", "owner_visit_id": 0, "created_at": c,
                 "updated_at": c},
                {"id": 2, "profile": "P", "title": "FUP-B",
                 "department": "", "doctor": "", "location": "",
                 "status": "upcoming", "scheduled_at": f"{db}T09:00",
                 "note": "", "owner_visit_id": 0, "created_at": c,
                 "updated_at": c},
            ],
            "reminders": [
                {"id": 3, "profile": "P", "title": "FUP-A",
                 "note": f"FUP {da}", "due_at": _day(19),
                 "session_id": "", "advance_days": 0, "repeat_days": 0,
                 "repeat_until": "", "medication_id": 0,
                 "vaccination_id": 0, "appointment_id": 0, "done": 0,
                 "created_at": c, "updated_at": c},
            ],
            "visit_records": [visits[k] for k in order],
        }
        backup["checksum"] = _backup_checksum(backup)
        return backup

    for order in (["A", "B"], ["B", "A"]):
        tag = "d15_" + "".join(order)
        st = _store(tmp_path, tag)
        try:
            st._now = lambda: c
            st.save_profile("P", {})
            b = st.add_appointment(
                "P", "FUP-B", "", "", "", f"{db}T09:00", "upcoming", ""
            )
            r = st.add_reminder(
                "FUP-B", _day(29), "", "", "P", 0, 0, "", 0, 0,
                int(b["id"]),
            )
            st.delete_reminder(r["id"], True)
            st._now = lambda: "2026-11-02T10:00:00"
            st.import_data(build_backup(order))
            visits = {
                str(v["diagnosis"]): v for v in st.list_visit_records(
                    None, 0, "", 100000
                )
            }
            reminders = {
                int(rr["id"]): rr for rr in st.list_reminders(True, None)
            }
            va = visits["VA"]
            fr = int(va["followup_reminder_id"])
            assert fr in reminders, (order, fr, list(reminders))
        finally:
            st.close()
