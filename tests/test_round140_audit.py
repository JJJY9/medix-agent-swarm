# -*- coding: utf-8 -*-
"""第一百四十轮审查修复的回归测试。"""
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
    "text",
    [
        "我吃华法林，头昨天早上撞到门框",
        "我吃华法林，头前天撞到门框",
        "我吃华法林，头大前天磕到桌角",
        "我吃华法林，头早上撞到门框",
        "我吃华法林，头周一撞到门框",
        "我吃华法林，头礼拜一撞到门框",
    ],
)
def test_head_trauma_more_time_adverbs(text):
    # 昨天早上/前天/周X 等时间副词不能丢失外伤证据
    # （第一百四十轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛是什么病，活动后加重",
        "呼吸困难是什么病，走路时加重",
        "抽搐是什么病，活动后发作",
    ],
)
def test_definition_follow_activity_worsening(text):
    # 省略症状名词的劳力/程度描述仍是患者病程
    # （第一百四十轮 [2]）
    assert _red(text)["level"] == "emergency", text


def test_definition_follow_activity_control():
    assert _red("胸痛是什么病")["level"] != "emergency"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，鲜血从阴道流出",
        "孕8周，鲜血直流",
        "孕8周，血是鲜红色的",
        "孕8周，有血块",
    ],
)
def test_pregnancy_fresh_blood_wording(text):
    # 鲜血/血块是明确的孕产期出血（第一百四十轮 [3]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_bleeding_control():
    assert "孕产期出血" in _matches("孕8周，出血")
    assert "孕产期出血" not in _matches("今天抽了一点血")


# ---------------------------------------------------------------- [4]
def test_twin_reminder_delete_restore_keeps_pending(tmp_path):
    # 同秒孪生删除恢复：被删的待办提醒必须补回，不复制存活行旧副本
    # （第一百四十轮 [4]）
    src = _store(tmp_path, "s4")
    try:
        src._now = lambda: T
        src.save_profile("P", {})
        src.add_reminder("复查", "2026-12-02", note="n1",
                         profile="P", advance_days=0)
        r2 = src.add_reminder("复查", "2026-12-02", note="n2",
                              profile="P", advance_days=0)
        src.complete_reminder(int(r2["id"]))
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "d4")
    try:
        st._now = lambda: T
        st.save_profile("P", {})
        st.import_data(copy.deepcopy(backup))
        row1 = st._conn.execute(
            "SELECT id FROM reminders WHERE note = 'n1'"
        ).fetchone()
        row2 = st._conn.execute(
            "SELECT id FROM reminders WHERE note = 'n2'"
        ).fetchone()
        st.delete_reminder(int(row1["id"]), False)
        st._now = lambda: T2
        st.update_reminder(int(row2["id"]), note="n1")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        rows = sorted(
            (str(r["note"]), int(r["done"]))
            for r in st._conn.execute(
                "SELECT note, done FROM reminders"
            ).fetchall()
        )
        assert rows == [("n1", 0), ("n1", 1)], rows
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
def test_reserved_name_import_allowed(tmp_path):
    # 升级前合法存在的「未指定」档案备份必须能恢复
    # （第一百四十轮 [5]）
    src = _store(tmp_path, "s5")
    try:
        src._now = lambda: T
        src.save_profile("未指定", {"age": "35"})
        src.add_metric("未指定", "steps", 8000, None,
                       "2026-06-01", "")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "d5")
    try:
        st._now = lambda: T
        result = st.import_data(copy.deepcopy(backup))
        assert result["profiles"] == 1, result
        assert result["metrics"] == 1, result
        assert result["invalid"] == 0, result
    finally:
        st.close()


def test_reserved_name_user_entry_still_rejected():
    with pytest.raises(ValueError):
        api_server._validate_profile_name_value("未指定")


# ---------------------------------------------------------------- [6][7][8]
@pytest.mark.parametrize(
    "text",
    [
        "我陪孙子去医院后吃了布洛芬",
        "我陪外婆去医院后吃了布洛芬",
        "我陪哥哥去医院后吃了布洛芬",
        "我陪婆婆去医院后吃了布洛芬",
        "我陪孙女去医院后吃了布洛芬",
    ],
)
def test_care_other_relatives_time_clause(text):
    # 其余家属称谓同样是照护时间状语（第一百四十轮 [6]）
    assert _warned(text), text


@pytest.mark.parametrize(
    "text",
    [
        "我女儿出生后吃了布洛芬",
        "我儿子出生后吃了布洛芬",
    ],
)
def test_birth_of_child_time_clause(text):
    # 「我女儿/儿子出生后」是患者自己的产后时间状语
    # （第一百四十轮 [7]）
    assert _warned(text), text


def test_birth_of_child_keeps_patient_medication():
    assert _warned(
        "我儿子出生后我一直吃华法林，现在头痛能吃布洛芬吗",
        {"age": "35"},
    )


@pytest.mark.parametrize(
    "text",
    [
        "我陪儿媳吃完饭后吃了布洛芬",
        "我陪女婿吃完饭后吃了布洛芬",
        "我喂孙子吃完饭后吃了布洛芬",
        "我陪闺女吃完饭后吃了布洛芬",
    ],
)
def test_food_time_clause_other_relatives(text):
    # 喂饭/进食白名单补齐其余家属称谓（第一百四十轮 [8]）
    assert _warned(text), text


# ---------------------------------------------------------------- [9]
def test_english_continuation_object_checked():
    # I'm still on <另一种药> 不是患者续用家属的药物
    # （第一百四十轮 [9]）
    text = "我爸吃华法林，I'm still on aspirin，今天头撞到门框"
    assert "抗凝治疗期间头部外伤" not in _matches(text), text
    result = check_medication_safety(
        "my father takes warfarin, I'm still on aspirin, "
        "can I take ibuprofen?",
        {"age": "45"},
    )
    assert "华法林与非甾体抗炎药" not in [
        a.get("title") for a in result.get("alerts") or []
    ]


def test_english_continuation_pronoun_still_works():
    assert _warned(
        "my father takes warfarin, I am still taking it, "
        "can I take ibuprofen?",
        {"age": "45"},
    )


# ---------------------------------------------------------------- [10]
def test_tombstone_same_title_twin_keeps_block(tmp_path):
    # 同日两条同标题预约时，带墓碑那条的删除仍生效
    # （第一百四十轮 [10]）
    day = _day(15)
    due = _day(14)
    st = _store(tmp_path, "d10")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=f"{day}T09:00",
            status="upcoming",
        )
        b = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=f"{day}T15:00",
            status="upcoming",
        )
        reminder = st.add_reminder(
            "复诊：高血压", due, note=f"复诊 {day}",
            profile="妈妈", appointment_id=int(b["id"]),
        )
        st.delete_reminder(int(reminder["id"]))
        record = {
            "id": 7, "title": "复诊：高血压", "due_at": due,
            "session_id": "", "profile": "妈妈", "note": f"复诊 {day}",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": False,
        }
        assert st.import_data({"reminders": [record]})["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_csv_reminder_cancelled_appointment_not_resurrected(tmp_path):
    # CSV 导入不能把已取消预约的复诊提醒复活成无主 pending
    # （第一百四十轮 [11]）
    st = _store(tmp_path, "d11")
    try:
        st._now = lambda: T
        vis = st.add_visit_record(
            "张三", 0, _day(-5), department="心内科",
            diagnosis="高血压", next_followup_date=_day(10),
        )
        scheduled = api_server._schedule_followup_sync(st, int(vis["id"]))
        aid = int(scheduled["appointment"]["id"])
        reminder = st._conn.execute(
            "SELECT id, title, due_at, note, profile, advance_days,"
            " done FROM reminders WHERE appointment_id = ?", (aid,),
        ).fetchone()
        record = dict(reminder)
        record["appointment_id"] = aid
        record["session_id"] = ""
        record["repeat_days"] = 0
        record["repeat_until"] = ""
        record["repeats_from"] = 0
        record["medication_id"] = 0
        record["vaccination_id"] = 0
        st.update_appointment_partial(aid, status="cancelled")
        st.delete_reminder(int(record["id"]))
        result = st.import_data({"reminders": [record]})
        assert result["reminders"] == 0, result
        pending = st._conn.execute(
            "SELECT id FROM reminders WHERE done = 0"
        ).fetchall()
        assert not pending, [tuple(r) for r in pending]
    finally:
        st.close()


# ---------------------------------------------------------------- [12][13][14]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_adopted_early_submit_enters_confirmation():
    # 提前提交标志并入未归属/跨档案证据门（第一百四十轮 [12][14]）
    source = _app_js()
    start = source.index("async function send(")
    block = source[start:source.index(
        "async function retryAfterReconnect", start
    )]
    assert "const adoptedEarlySubmit = Boolean(" in block
    assert block.count("|| adoptedEarlySubmit") == 4


def test_web_starter_blocked_while_adopted_unrendered():
    # 欢迎页常用主诉在采纳会话未渲染时不得静默发送
    # （第一百四十轮 [13]）
    source = _app_js()
    start = source.index("els.starters.addEventListener('click'")
    block = source[start:start + 900]
    assert "adoptedSessionUnrenderedDraft()" in block
    assert "正在加载上次会话" in block
    assert block.index("adoptedSessionUnrenderedDraft()") < block.index(
        "send(btn.dataset.q)"
    )


# ---------------------------------------------------------------- [15]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，老头挨了骂，气得头疼",
        "我吃华法林，丫头挨了骂",
        "我吃华法林，头挨了雨淋",
        "我吃华法林，头挨了冻",
    ],
)
def test_head_trauma_endure_sense_not_injury(text):
    # 「挨」作忍受义（挨骂/挨淋/挨冻）不是头部外伤
    # （第一百四十轮 [15]）
    assert "抗凝治疗期间头部外伤" not in _matches(text), text


def test_head_trauma_hit_still_positive():
    for text in (
        "我吃华法林，头上挨了一下",
        "我吃华法林，头挨了一巴掌",
        "我吃华法林，后脑勺挨了一下",
    ):
        assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "text",
    [
        "咳嗽和胸痛都没有了，现在还在咳嗽",
        "咳嗽与胸痛都没有了，现在还在咳嗽",
        "咳嗽及胸痛都没有了，现在还在咳嗽",
        "咳嗽以及胸痛都没有了，现在还在咳嗽",
    ],
)
def test_enumeration_conjunction_split(text):
    # 并列连词分隔的枚举项不能被别项症状撤销否定
    # （第一百四十轮 [16]）
    assert _red(text)["level"] != "emergency", text


def test_enumeration_conjunction_positive_control():
    assert _red("胸痛没有了，现在还是疼")["level"] == "emergency"


# ---------------------------------------------------------------- [17]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，又犯恶心了",
        "胸痛没有了，又出现头晕",
        "呼吸困难没有了，又犯恶心",
    ],
)
def test_generic_relapse_with_named_symptom(text):
    # 「又犯恶心/又出现头晕」复发的是别项症状
    # （第一百四十轮 [17]）
    assert _red(text)["level"] != "emergency", text


def test_generic_relapse_bare_still_cancels():
    assert _red("胸痛没有了，今天又犯了")["level"] == "emergency"
