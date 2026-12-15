# -*- coding: utf-8 -*-
"""第一百四十三轮审查修复的回归测试。"""
import copy
import json
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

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


def _csv_record(title, note, appointment_id, profile="妈妈",
                rid=77, due="2026-12-20"):
    return {
        "id": rid, "title": title, "due_at": due,
        "session_id": "", "profile": profile, "note": note,
        "advance_days": 0, "repeat_days": 0, "repeat_until": "",
        "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
        "appointment_id": appointment_id, "done": False,
    }


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，没有腹痛但是血块多",
        "孕8周，没有腹痛但是血块很多",
        "孕8周，没有腹痛但是有血块",
        "孕8周，没有孕吐但是血块很多",
        "孕妇，没有腹痛但是血块很多",
        "孕8周，没有恶心但是鲜血直流",
    ],
)
def test_pregnancy_bleeding_unrelated_negation(text):
    # 否定的是腹痛/孕吐等其它症状时不能吞掉血块/鲜血
    # （第一百四十三轮 [1]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_bleeding_unrelated_negation_controls():
    assert "孕产期出血" not in _matches("孕8周，没有分泌物带血")
    assert "孕产期出血" not in _matches(
        "孕8周，没有血丝和褐色分泌物"
    )
    assert "孕产期出血" in _matches(
        "孕8周，没有出血，今天有褐色分泌物"
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "孕10周，无痛性血块",
        "孕10周，无明显诱因出现血丝",
        "孕10周，无痛性鲜血直流",
        "孕10周，未止住的血块",
        "孕10周，无痛的血块",
        "怀孕12周阴道无痛性出血",
    ],
)
def test_pregnancy_bleeding_positive_modifiers(text):
    # 「无痛性/无诱因/未止住」是阳性修饰而不是否认
    # （第一百四十三轮 [2]）
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [3][5]
@pytest.mark.parametrize(
    "text,context",
    [
        (
            "今天头撞到门框",
            {"medications": "华法林、阿司匹林，停了阿司匹林两年"},
        ),
        ("今天头撞到门框",
         {"medications": "华法林、阿司匹林，停用阿司匹林两年"}),
        ("我在吃华法林和阿司匹林，停了阿司匹林两年，今天头撞到门框", None),
        ("我在吃华法林和阿司匹林，停用阿司匹林两年了，今天头撞到门框",
         None),
    ],
)
def test_multi_drug_verb_first_stop_keeps_others(text, context):
    # 停药动词前置（停了阿司匹林两年）同样只剥离被停项
    # （第一百四十三轮 [3][5]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, context or {}
    ), (text, context)


def test_multi_drug_english_stop_keeps_others():
    assert "抗凝治疗期间头部外伤" in _matches(
        "I take warfarin and aspirin, stopped aspirin 2 years ago, "
        "今天头撞到门框"
    )


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，头上挨了好几拳",
        "我吃华法林，头上挨了好几下",
        "我吃华法林，头上挨了好多下",
        "我吃华法林，头上挨了好一顿毒打",
        "我吃华法林，头上挨了好一顿揍",
    ],
)
def test_head_trauma_hao_quantifier(text):
    # 「好几拳/好几下/好一顿毒打」同样是头部受击
    # （第一百四十三轮 [6]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_head_trauma_hao_quantifier_control():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "我吃华法林，头挨了雨淋"
    )


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "碰到个老同学，胸痛是什么病",
        "碰到堵车，抽搐是什么病",
    ],
)
def test_generic_verbs_not_symptom_context(text):
    # 「碰到」是日常动词，不能为定义问句背书成真实主诉
    # （第一百四十三轮 [7]）
    assert _red(text)["level"] != "emergency", text


def test_generic_verbs_enum_negation_still_works():
    assert "抗凝治疗期间头部外伤" not in _matches(
        "我吃华法林，没有摔倒和撞到头"
    )


# ---------------------------------------------------------------- [8]
def test_english_current_denial_not_anticoagulated():
    # 英文当前否认（not taking / no longer taking）不算正在抗凝
    # （第一百四十三轮 [8]）
    for text in (
        "I am not taking warfarin，今天头撞到门框",
        "I'm not taking warfarin anymore，今天头撞到门框",
        "no longer taking warfarin，今天头撞到门框",
        "我没在吃华法林，今天头撞到门框",
    ):
        assert "抗凝治疗期间头部外伤" not in _matches(text), text


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    [
        "我陪老丈人吃完饭吃了布洛芬",
        "我陪姐夫吃完饭吃了布洛芬",
        "我陪妹夫吃完饭吃了布洛芬",
        "我陪对象吃完饭吃了布洛芬",
        "我给外孙女喂完饭吃了布洛芬",
        "我给老丈人喂完饭吃了布洛芬",
    ],
)
def test_feeding_whitelist_remaining_relatives(text):
    # 进食/喂饭白名单与家属用药表保持一致
    # （第一百四十三轮 [11]）
    assert "华法林与非甾体抗炎药" in _alerts(text, WARFARIN), text


# ---------------------------------------------------------------- [9]
def test_long_appointment_delete_marker_not_truncated(tmp_path):
    # 长档案名 + 长标题的删除标记 JSON 不能被 200 字符截断
    # （第一百四十三轮 [9]）
    st = _store(tmp_path, "s9")
    try:
        st._now = lambda: T
        profile = "妈妈的慢性病长期随访专用家庭档案名称很长的家庭健康管理档案"
        title = ("复诊：" + "高血压合并糖尿病定期随访" * 13)[:120]
        st.save_profile(profile, {})
        appt = st.add_appointment(
            profile, title, scheduled_at="2026-12-11T09:00",
            status="upcoming",
        )
        rem = st.add_reminder(
            title, "2026-12-10", note="复诊 2026-12-11",
            profile=profile, appointment_id=int(appt["id"]),
        )
        record = _csv_record(
            rem["title"], rem.get("note") or "", int(appt["id"]),
            profile=profile, rid=int(rem["id"]),
        )
        st.delete_appointment(int(appt["id"]))
        marker = st.get_app_state(
            f"appointment_deleted_{int(appt['id'])}"
        )
        assert len(marker) > 200, len(marker)
        assert isinstance(json.loads(marker), dict)
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_cross_install_same_title_different_day_imports(tmp_path):
    # 同标题但计划日矛盾的跨安装预约删除标记不能误杀
    # （第一百四十三轮 [12]）
    st = _store(tmp_path, "s12a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-11T09:00",
            status="upcoming",
        )
        st.delete_appointment(int(appt["id"]))
        record = _csv_record(
            "复诊：高血压", "复诊 2026-12-31 内科 王医生",
            int(appt["id"]),
        )
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 1
    finally:
        st.close()


def test_cancelled_never_rescheduled_day_mismatch_imports(tmp_path):
    st = _store(tmp_path, "s12b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-11T09:00",
            status="upcoming",
        )
        # 取消发生在创建之后的另一秒：updated_at 变化不代表改期
        # （第一百四十四轮 [8][10][16]）
        st._now = lambda: T2
        st.update_appointment_partial(int(appt["id"]), status="cancelled")
        st._now = lambda: T
        record = _csv_record(
            "复诊：高血压", "复诊 2026-12-31 内科 王医生",
            int(appt["id"]),
        )
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 1
    finally:
        st.close()


def test_cancelled_after_reschedule_still_skipped(tmp_path):
    st = _store(tmp_path, "s12c")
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
        record = _csv_record(
            rem["title"], rem.get("note") or "", int(appt["id"])
        )
        st._now = lambda: T2
        st.update_appointment_partial(
            int(appt["id"]), scheduled_at="2027-01-10T09:00"
        )
        st.update_appointment_partial(int(appt["id"]), status="cancelled")
        st._now = lambda: T
        assert st.import_data(
            {"reminders": [copy.deepcopy(record)]}
        )["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [4]
def test_drift_twin_backup_ids_keep_deleted_record(tmp_path):
    # 漂移库（备份主键 2/3）：删一条、改另一条后重导入必须保留
    # 被删记录的原始内容；第一百五十二轮 [3] 起行级来源确定
    # 编辑行归属，不再补插编辑前旧副本
    src = _store(tmp_path, "s4src")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        old = src.add_reminder("旧提醒", "2026-11-01", note="old",
                               profile="妈妈", advance_days=0)
        src.add_reminder("复查", "2026-12-02", note="n1",
                         profile="妈妈", advance_days=0)
        src.add_reminder("复查", "2026-12-02", note="n2",
                         profile="妈妈", advance_days=0)
        src.delete_reminder(int(old["id"]), False)
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "s4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(backup))
        row_n2 = st._conn.execute(
            "SELECT id FROM reminders WHERE note='n2'"
        ).fetchone()["id"]
        row_n1 = st._conn.execute(
            "SELECT id FROM reminders WHERE note='n1'"
        ).fetchone()["id"]
        st.delete_reminder(int(row_n2), False)
        st._now = lambda: T2
        st.update_reminder(int(row_n1), note="zzz")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders WHERE title='复查'"
            ).fetchall()
        )
        assert notes == ["n2", "zzz"], notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [10][13]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_launch_takeover_not_marked_pending_reset():
    # 被用户打开/新建会话接管时不标记待重置
    # （第一百四十三轮 [10]）
    source = _app_js()
    start = source.index("async function handleLaunchAction()")
    block = source[start:start + 1600]
    assert "const launchSessionId = sessionId;" in block
    # 第一百七十九轮 [23] 改为分行条件并追加 !launchHandled 接管判定
    assert "created === false" in block
    assert "&& sessionId === launchSessionId" in block
    assert "&& !launchHandled" in block


def test_web_submit_snapshots_inflight_before_confirmation():
    # send 开头、确认框之前先落一份在途记录
    # （第一百四十三轮 [13]）
    source = _app_js()
    start = source.index("async function send(")
    head = source[start:start + 2600]
    assert "INFLIGHT_QUESTION_KEY" in head
    inflight_at = head.index("INFLIGHT_QUESTION_KEY")
    launch_gate = head.index(
        "if (pendingLaunchNewSession && !launchNewSessionSettled)"
    )
    assert inflight_at < launch_gate
