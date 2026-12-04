# -*- coding: utf-8 -*-
"""第一百三十七轮审查修复的回归测试。"""
import copy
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


def _warned(text, ctx=None):
    result = check_medication_safety(text, ctx or WARFARIN)
    return "华法林与非甾体抗炎药" in [
        a.get("title") for a in result.get("alerts") or []
    ]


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
        "胸痛没有了，现在还是疼",
        "胸痛没有了，还在疼",
        "胸痛没有了，疼得厉害",
        "胸痛没有了，疼得受不了",
    ],
)
def test_continuous_symptom_cancels_negation(text):
    # 后续分句的持续症状撤销后置否定（第一百三十七轮 [1]）
    assert _red(text)["level"] == "emergency", text


def test_continuous_symptom_controls():
    assert _red("胸痛没有了")["level"] != "emergency"


def test_infant_continuous_fever():
    result = _red("宝宝发烧没有了，现在还在烧", {"age": "2个月"})
    assert "3 个月以下婴儿发热" in (result.get("matches") or [])


def test_immunosuppressed_continuous_fever():
    result = _red("发烧没有了，现在还在烧", {"history": "化疗中"})
    assert "免疫功能低下伴发热" in (result.get("matches") or [])


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text,context",
    [
        ("我在吃甲氨蝶呤，发烧是什么病", None),
        ("我在做化疗，发烧是什么病", None),
        ("化疗后发烧是什么病", {"history": "化疗中"}),
    ],
)
def test_definition_fever_kept(text, context):
    # 定义问句清洗不能丢掉免疫抑制规则依赖的发热
    # （第一百三十七轮 [2]）
    assert _red(text, context)["level"] == "emergency", text


def test_fever_topic_control():
    assert _red("什么是发烧")["level"] != "emergency"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，今天被人打了头",
        "我在吃华法林，今天被棍子敲了头",
        "我在吃华法林，今天头上挨了一拳",
    ],
)
def test_head_trauma_word_order(text):
    # 打/敲/挨 语序同样是头部外伤（第一百三十七轮 [3]）
    result = _red(text)
    assert "抗凝治疗期间头部外伤" in (result.get("matches") or []), text


def test_head_trauma_control():
    result = _red("我在吃华法林，今天头被人打了")
    assert "抗凝治疗期间头部外伤" in (result.get("matches") or [])


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "我喂孩子吃饭后吃了布洛芬",
        "我喂孩子喝水后吃了布洛芬",
        "我陪孩子吃完饭吃了布洛芬",
        "我给孩子喂完饭吃了布洛芬",
        "我看孩子吃完药后吃了布洛芬",
        "我给妈妈喂饭后吃了布洛芬",
        "我陪妈妈吃完饭吃了布洛芬",
        "我爸住院我陪床后吃了布洛芬",
    ],
)
def test_care_feeding_time_clause(text):
    # 照护吃饭/陪护的时间状语按患者处理（第一百三十七轮 [4]）
    assert _warned(text), text


def test_care_feeding_controls():
    assert not _warned("我喂孩子吃了布洛芬")
    assert not _warned("孩子吃布洛芬")


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，抽血后阴道出了一点点血",
        "孕8周，打针后阴道出了一点血",
        "孕8周，抽血后内裤上有点血",
    ],
)
def test_blood_draw_guard_respects_site(text):
    # 匹配串带出血部位时采血守卫不能跳过（第一百三十七轮 [5]）
    assert _red(text)["level"] == "emergency", text


def test_blood_draw_guard_context():
    assert _red(
        "抽血后阴道出了一点点血", {"history": "孕6周"}
    )["level"] == "emergency"
    assert _red("今天抽了一点血", {"history": "孕6周"})["level"] != "emergency"
    assert _red("产检抽了一点血", {"history": "孕6周"})["level"] != "emergency"


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，没多久又复发了",
        "胸痛没有了，过了没几天又复发了",
        "胸痛没有了，不到一周又复发了",
        "胸痛没有了，不过又复发了",
        "胸痛没有了，不知不觉又复发了",
    ],
)
def test_relapse_negation_anchored(text):
    # 时间短语里的没/不不是否定（第一百三十七轮 [6]）
    assert _red(text)["level"] == "emergency", text


@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在没有复发",
        "胸痛没有了，要预防复发",
    ],
)
def test_relapse_real_negation_kept(text):
    assert _red(text)["level"] != "emergency", text


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "胸口有一点点疼，出汗",
        "胸口有一点点疼",
        "心口有一点点疼",
        "胸口有一点点压榨感",
    ],
)
def test_chest_pain_tiny_modifier(text):
    # 「有一点点」是常见口语修饰（第一百三十七轮 [7]）
    assert _red(text)["level"] == "emergency", text


def test_recurrence_tiny_modifier():
    assert _red(
        "胸痛没有了，现在又有一点点疼了"
    )["level"] == "emergency"


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "打算怀孕，阴道出血",
        "准备怀孕，下面出血",
        "不打算怀孕，阴道出血",
        "计划怀孕，内裤上有血",
    ],
)
def test_pregnancy_intent_not_current(text):
    # 孕前计划不是当前妊娠（第一百三十七轮 [8]）
    result = _red(text)
    assert "孕产期出血" not in (result.get("matches") or []), text


def test_pregnancy_intent_controls():
    assert _red("备孕期，阴道出血")["level"] != "emergency"
    assert "孕产期出血" in (
        _red("怀孕6周，阴道出血").get("matches") or []
    )


# ---------------------------------------------------------------- [9]
def test_drift_twin_note_exact_not_misclaimed(tmp_path):
    # 漂移库里兄弟行被改成被删行备注后，不能把 B 的存活行认领给 A
    # （第一百三十七轮 [9]）
    src = _store(tmp_path, "s9")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_medication(
            "妈妈", "阿司匹林", dose="50mg", frequency="每日两次",
            note="n1", active=True,
        )
        src.add_medication(
            "妈妈", "阿司匹林", dose="50mg", frequency="每日两次",
            note="n1x", active=False,
        )
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "d9")
    try:
        st._now = lambda: T2
        st.save_profile("妈妈", {})
        st.add_medication(
            "妈妈", "维生素C", dose="100mg", frequency="每日一次",
            note="filler", active=True,
        )
        assert st.import_data(copy.deepcopy(backup))["medications"] == 2
        row_a = st._conn.execute(
            "SELECT id FROM medications WHERE note='n1' AND active=1"
        ).fetchone()
        row_b = st._conn.execute(
            "SELECT id FROM medications WHERE note='n1x'"
        ).fetchone()
        st.update_medication(int(row_b["id"]), note="n1")
        st.delete_medication(int(row_a["id"]))
        assert st.import_data(copy.deepcopy(backup))["medications"] == 1
        rows = st._conn.execute(
            "SELECT note, active FROM medications"
        ).fetchall()
        pairs = sorted(
            (str(r["note"]), int(r["active"])) for r in rows
        )
        assert pairs == [("filler", 1), ("n1", 0), ("n1", 1)], pairs
        assert st.import_data(copy.deepcopy(backup))["medications"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [10]
def test_import_keeps_detached_reminder_when_adopt_skipped(tmp_path):
    # 备份提醒属于另一条预约时，不能先删本地脱钩复诊提醒
    # （第一百三十七轮 [10]）
    st = _store(tmp_path, "d10")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        visit = st.add_visit_record(
            "妈妈", visit_date="2026-05-01", diagnosis="高血压",
            next_followup_date="2026-12-21",
        )
        a2 = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-21T09:00",
            status="upcoming",
        )
        st.add_appointment(
            "妈妈", "复诊：复查", scheduled_at="2026-12-20T09:00",
            status="upcoming",
        )
        r2 = st.ensure_reminder(
            "复诊：高血压", "2026-12-20", note="复诊 2026-12-21",
            profile="妈妈", appointment_id=0, match_title=False,
        )
        rid = int(r2[0]["id"])
        with st._lock, st._conn:
            st._conn.execute(
                "UPDATE appointments SET note = ?, owner_visit_id = ?"
                " WHERE id = ?",
                (
                    f"由就诊记录 #{int(visit['id'])} 自动创建",
                    int(visit["id"]), int(a2["id"]),
                ),
            )
            st._conn.execute(
                "UPDATE visit_records SET followup_appointment_id = ?,"
                " followup_reminder_id = ? WHERE id = ?",
                (int(a2["id"]), rid, int(visit["id"])),
            )
        backup = {
            "visit_records": [{
                "id": 1, "profile": "妈妈", "visit_date": "2026-05-01",
                "department": "", "doctor": "", "facility": "",
                "diagnosis": "高血压", "advice": "", "prescription": "",
                "next_followup_date": "2026-12-21",
                "followup_appointment_id": 2,
                "followup_reminder_id": 1,
                "note": "", "created_at": T, "updated_at": T,
            }],
            "appointments": [{
                "id": 2, "profile": "妈妈", "title": "复诊：复查",
                "scheduled_at": "2026-12-20T09:00",
                "status": "upcoming", "note": "", "department": "",
                "doctor": "", "location": "", "owner_visit_id": 0,
                "created_at": T, "updated_at": T,
            }],
            "reminders": [{
                "id": 1, "profile": "妈妈", "title": "复诊：复查",
                "due_at": "2026-12-19", "note": "复诊 2026-12-20",
                "advance_days": 0, "repeat_days": 0,
                "repeat_until": "", "done": 0, "appointment_id": 2,
                "created_at": T, "updated_at": T,
            }],
        }
        backup["checksum"] = _backup_checksum(backup)
        st.import_data(copy.deepcopy(backup))
        row = st._conn.execute(
            "SELECT followup_appointment_id, followup_reminder_id"
            " FROM visit_records WHERE id = ?", (int(visit["id"]),),
        ).fetchone()
        assert int(row["followup_appointment_id"]) == int(a2["id"])
        assert int(row["followup_reminder_id"]) == rid
        alive = st._conn.execute(
            "SELECT done, appointment_id FROM reminders WHERE id = ?",
            (rid,),
        ).fetchone()
        assert alive is not None
        assert int(alive["done"]) == 0
        assert int(alive["appointment_id"]) == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_tombstone_keeps_shared_reminder_for_other_visit(tmp_path):
    # 墓碑只对本预约生效，不能删其它就诊仍在引用的共享提醒
    # （第一百三十七轮 [14]）
    def day(off):
        from datetime import date, timedelta
        return (date.today() + timedelta(days=off)).isoformat()

    c = "2026-11-01T10:00:00"
    da, db = day(20), day(30)
    backup = {
        "profiles": [{"name": "P", "created_at": c, "updated_at": c}],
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
             "note": f"FUP {da}", "due_at": day(19), "session_id": "",
             "advance_days": 0, "repeat_days": 0, "repeat_until": "",
             "medication_id": 0, "vaccination_id": 0,
             "appointment_id": 0, "done": 0, "created_at": c,
             "updated_at": c},
        ],
        "visit_records": [
            {"id": 4, "profile": "P", "appointment_id": 0,
             "visit_date": day(-10), "department": "", "doctor": "",
             "facility": "", "diagnosis": "VA", "advice": "",
             "prescription": "", "next_followup_date": da,
             "followup_appointment_id": 1, "followup_reminder_id": 3,
             "note": "", "created_at": c, "updated_at": c},
            {"id": 5, "profile": "P", "appointment_id": 0,
             "visit_date": day(-11), "department": "", "doctor": "",
             "facility": "", "diagnosis": "VB", "advice": "",
             "prescription": "", "next_followup_date": db,
             "followup_appointment_id": 2, "followup_reminder_id": 3,
             "note": "", "created_at": c, "updated_at": c},
        ],
    }
    backup["checksum"] = _backup_checksum(backup)
    st = _store(tmp_path, "d14")
    try:
        st._now = lambda: c
        st.save_profile("P", {})
        b = st.add_appointment(
            "P", "FUP-B", "", "", "", f"{db}T09:00", "upcoming", ""
        )
        r = st.add_reminder(
            "FUP-B", day(29), "", "", "P", 0, 0, "", 0, 0, int(b["id"])
        )
        st.delete_reminder(r["id"], True)
        st._now = lambda: "2026-11-02T10:00:00"
        st.import_data(copy.deepcopy(backup))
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
        assert fr in reminders, reminders
        assert int(va["followup_appointment_id"]) != 0
    finally:
        st.close()


# ---------------------------------------------------------------- [11][12]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_settle_keeps_real_draft_profile():
    # owner==='' 分支不得用未归属哨兵覆盖真实档案归属
    # （第一百三十七轮 [11]）
    source = _app_js()
    start = source.index("function settleDraftForSession(")
    # 在途分支随轮次增长（第一百七十四轮 [17]），窗口放宽到 2700
    body = source[start:start + 2700]
    assert "if (sessionProfile && !safeSessionGet(DRAFT_PROFILE_KEY))" in body
    # 采纳分支与普通分支都保留真实归属
    assert body.count("UNASSIGNED_DRAFT_PROFILE") >= 2


def test_web_stale_reconcile_keeps_new_inflight():
    # 过期对账只用本轮主诉匹配，且不误清新主诉的在途记录
    # （第一百三十七轮 [12]）
    source = _app_js()
    start = source.index("async function restoreCurrentSession(")
    block = source[start:start + 16000]
    assert "const matchedInflight = inflightInputMatchesRestored(" in block
    assert "restoredForSession" not in block
    assert "let inflightOwnedByThisRound = true;" in block
    assert "if (inflightOwnedByThisRound) {" in block
    assert "if (inflightOwnedByThisRound && !sendInFlight)" in block
