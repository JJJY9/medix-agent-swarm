# -*- coding: utf-8 -*-
"""第一百四十四轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T0 = "2026-05-01T08:00:00"
T2 = "2026-06-02T10:00:00"
T3 = "2026-06-03T10:00:00"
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


def _reimport_record(title, note, appt_id, profile="妈妈", rid=77,
                     due="2026-12-20"):
    return {
        "id": rid, "title": title, "due_at": due,
        "session_id": "", "profile": profile, "note": note,
        "advance_days": 0, "repeat_days": 0, "repeat_until": "",
        "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
        "appointment_id": appt_id, "done": False,
    }


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "摔倒了，抽搐是什么病",
        "摔倒后抽搐是什么病",
        "摔倒，胸痛是什么病",
        "跌倒了，抽搐是什么病",
        "不小心摔倒了，抽搐是什么病",
        "撞到门框了，抽搐是什么病",
    ],
)
def test_fall_event_definition_follows(text):
    # 摔倒/跌倒等真实事件分句建立患者语境，后置定义问句不能被当科普
    # （第一百四十四轮 [1]）
    assert _red(text)["level"] == "emergency", text


def test_generic_touch_still_not_symptom_context():
    for text in (
        "碰到个老同学，胸痛是什么病",
        "碰到堵车，抽搐是什么病",
    ):
        assert _red(text)["level"] != "emergency", text
    assert "抗凝治疗期间头部外伤" not in _matches(
        "我吃华法林，没有摔倒和撞到头"
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我没有胃病能吃布洛芬吗",
        "没有发烧吃布洛芬可以吗",
        "我没有感冒能吃布洛芬吗",
    ],
)
def test_unrelated_negation_keeps_medication(text):
    # 「没有胃病/没有发烧」不是对用药的否认
    # （第一百四十四轮 [2]）
    assert "华法林与非甾体抗炎药" in _alerts(text, WARFARIN), text


def test_related_negation_still_works():
    assert _alerts("我没有吃过布洛芬", WARFARIN) == []
    assert _alerts("我有胃病能吃布洛芬吗", WARFARIN) == [
        "华法林与非甾体抗炎药"
    ]


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text,context",
    [
        (
            "今天头撞到门框",
            {"medications": "华法林、阿司匹林，停止饮酒两年了"},
        ),
        (
            "今天头撞到门框",
            {"medications": "华法林、阿司匹林，停止吸烟两年了"},
        ),
        ("我在吃华法林和阿司匹林，停阿司匹林两年了，今天头撞到门框",
         None),
    ],
)
def test_non_drug_or_bare_stop_keeps_anticoagulant(text, context):
    # 生活方式停药/裸停不能丢掉仍在服用的华法林
    # （第一百四十四轮 [3]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, context or {}
    ), (text, context)


def test_english_passive_stop_keeps_others():
    assert "抗凝治疗期间头部外伤" in _matches(
        "I take warfarin and aspirin, aspirin was stopped 2 years ago, "
        "今天头撞到门框"
    )


def test_long_stop_still_inactivates_drug():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "今天头撞到门框",
        {"medications": "华法林吃了三年，停了一年多了"},
    )


# ---------------------------------------------------------------- [7][14]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，没有看到血块",
        "孕8周，没看到血块",
        "孕8周，没有观察到血块",
        "孕8周，没有注意到血块",
        "孕8周，没有摸到血块",
        "孕8周，没有觉得有血块",
        "孕8周，没有感觉到出血",
        "孕8周，没有看到鲜红色的血",
        "孕8周，没有看到血丝",
    ],
)
def test_pregnancy_observation_negation(text):
    # 「没有看到血块/觉得有血块」是明确否认
    # （第一百四十四轮 [7][14]）
    assert "孕产期出血" not in _matches(text), text


def test_pregnancy_positive_modifiers_kept():
    assert "孕产期出血" in _matches("孕10周，无痛性血块")
    assert "孕产期出血" in _matches("孕8周，没有腹痛但是血块多")


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "drug",
    ["依托考昔", "艾瑞昔布", "尼美舒利", "氟比洛芬", "吡罗昔康",
     "酮洛芬", "安康信"],
)
def test_new_nsaids_trigger_interaction(drug):
    # 常见 NSAID 与华法林的相互作用不能静默漏报
    # （第一百四十四轮 [5]）
    assert "华法林与非甾体抗炎药" in _alerts(
        f"{drug} 1片 每日一次", WARFARIN
    ), drug


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "drug", ["希舒美", "克拉仙", "大扶康", "斯皮仁诺"]
)
def test_anti_infective_brands_normalized(drug):
    # 抗感染药商品名归一后仍触发 INR 升高警告
    # （第一百四十四轮 [12]）
    assert "华法林与部分抗感染药" in _alerts(
        f"{drug} 每日一次", WARFARIN
    ), drug


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "我大哥吃华法林，我刚吃了布洛芬",
        "我大姐吃华法林，我刚吃了布洛芬",
        "我大伯吃华法林，我刚吃了布洛芬",
        "我姑父吃华法林，我刚吃了布洛芬",
        "我姨夫吃华法林，我刚吃了布洛芬",
        "我表哥吃华法林，我刚吃了布洛芬",
        "我堂弟吃华法林，我刚吃了布洛芬",
        "我继父吃华法林，我刚吃了布洛芬",
        "我继母吃华法林，我刚吃了布洛芬",
        "my uncle takes warfarin, I just took ibuprofen",
    ],
)
def test_family_markers_extended(text):
    # 长幼/姻亲/表堂/继亲与英文称谓都按家属处理
    # （第一百四十四轮 [11]）
    assert _alerts(text, {}) == [], text


def test_family_markers_triage_extended():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "我大哥吃华法林，今天头撞到门框"
    )
    assert "抗凝治疗期间头部外伤" in _matches(
        "我吃华法林，今天头撞到门框"
    )


# ---------------------------------------------------------------- [4]
def test_same_origin_twin_delete_edit_restores_deleted(tmp_path):
    # 分散备份导入造成的主键漂移：删一条、改另一条备注后重导入，
    # 被删记录必须恢复，不复制编辑前旧副本
    # （第一百四十四轮 [4]）
    st = _store(tmp_path, "s4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        a_backup = {"reminders": [{
            "id": 1, "profile": "妈妈", "title": "复诊",
            "due_at": "2026-12-02", "note": "a1", "advance_days": 0,
            "done": 0, "created_at": T, "updated_at": T,
        }]}
        b_backup = {"reminders": [
            {"id": 1, "profile": "爸爸", "title": "复诊",
             "due_at": "2026-12-02", "note": "b1", "advance_days": 0,
             "done": 0, "created_at": T, "updated_at": T},
            {"id": 2, "profile": "爸爸", "title": "吃药",
             "due_at": "2026-12-02", "note": "b2", "advance_days": 0,
             "done": 0, "created_at": T, "updated_at": T},
        ]}
        st.import_data(copy.deepcopy(a_backup))
        st.import_data(copy.deepcopy(b_backup))
        rows = [tuple(r) for r in st._conn.execute(
            "SELECT id, profile, title, note FROM reminders"
            " ORDER BY id")]
        mom_id = next(r[0] for r in rows if r[1] == "妈妈")
        b2_id = next(r[0] for r in rows if r[3] == "b2")
        b1_id = next(r[0] for r in rows if r[3] == "b1")
        st.delete_reminder(mom_id, False)
        st.delete_reminder(b2_id, False)
        st._now = lambda: T2
        st.update_reminder(b1_id, note="zzz")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(b_backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders WHERE profile='爸爸'"
            ).fetchall()
        )
        assert notes == ["b2", "zzz"], notes
        assert st.import_data(copy.deepcopy(b_backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [8][10][16]
def test_cancel_without_reschedule_keeps_day_mismatch_reminder(
    tmp_path,
):
    # 取消本身会刷新 updated_at，不能当作「确实改期」
    # （第一百四十四轮 [8][10][16]）
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-11T09:00",
            status="upcoming",
        )
        st._now = lambda: T2
        st.update_appointment_partial(int(appt["id"]), status="cancelled")
        st._now = lambda: T
        record = _reimport_record(
            "复诊：高血压", "复诊 2026-12-31 内科 王医生",
            int(appt["id"]),
        )
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 1
    finally:
        st.close()


def test_rescheduled_then_cancelled_still_skipped(tmp_path):
    st = _store(tmp_path, "s8b")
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
        record = _reimport_record(
            rem["title"], rem.get("note") or "", int(appt["id"])
        )
        st._now = lambda: T2
        st.update_appointment_partial(
            int(appt["id"]), scheduled_at="2027-01-10T09:00"
        )
        st._now = lambda: T3
        st.update_appointment_partial(int(appt["id"]), status="cancelled")
        st._now = lambda: T
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [17]
def test_appointment_deleted_marker_follows_rename(tmp_path):
    # 档案改名后墓碑里的旧档案名仍能命中
    # （第一百四十四轮 [17]）
    st = _store(tmp_path, "s17")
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
        record = _reimport_record(
            rem["title"], rem.get("note") or "", int(appt["id"])
        )
        st.delete_appointment(int(appt["id"]))
        st.rename_profile("妈妈", "母亲")
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_rename_recreate_same_name_keeps_old_member_records(
    tmp_path,
):
    # 改名后重建同名档案：恢复旧备份不能把旧成员记录写进新成员
    # （第一百四十四轮 [9]）
    st = _store(tmp_path, "s9")
    try:
        st._now = lambda: T0
        st.save_profile("妈妈", {"age": "70"})
        st.add_reminder("复查", "2026-12-02", note="old-mama",
                        profile="妈妈", advance_days=0)
        st._now = lambda: T
        backup = st.export_data()
        st._now = lambda: T2
        st.rename_profile("妈妈", "婆婆")
        st._now = lambda: T3
        st.save_profile("妈妈", {"age": "35"})
        st.add_reminder("吃药", "2026-12-03", note="new-mama",
                        profile="妈妈", advance_days=0)
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        rows = sorted(
            (str(r["profile"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT profile, note FROM reminders"
            ).fetchall()
        )
        assert rows == [("妈妈", "new-mama"), ("婆婆", "old-mama")]
    finally:
        st.close()


# ---------------------------------------------------------------- [6][13][15]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_early_snapshot_preserves_other_session():
    # 极早快照前先归档其它会话的未落库主诉
    # （第一百四十四轮 [6][15]）
    source = _app_js()
    start = source.index("async function send(")
    head = source[start:start + 2400]
    assert "preserveOtherSessionInflight(earlyOwner, question);" in head
    assert head.index(
        "preserveOtherSessionInflight(earlyOwner, question);"
    ) < head.index("safeSessionSet(INFLIGHT_QUESTION_KEY")
    assert "&& !launchSendQueued" in head
    assert "&& !busy" in head and "&& !sendInFlight" in head


def test_web_early_snapshot_owner_for_pending_launch():
    # 建会话等待期的主诉不能记在上一会话名下
    # （第一百四十四轮 [13]）
    source = _app_js()
    start = source.index("async function send(")
    head = source[start:start + 2400]
    assert "pendingLaunchNewSession && !launchNewSessionSettled" in head
    assert "creatingSessionPromise" in head
