# -*- coding: utf-8 -*-
"""第一百六十轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import (
    SessionStore,
    parse_frequency_doses_per_day,
)

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"
WARFARIN = {"medications": "华法林 3mg 每日一次"}


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx=None):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def _rem(rid, profile, note, due="2026-12-05", advance=0, done=0,
         title="复查", created=T, updated=None):
    return {"id": rid, "profile": profile, "title": title,
            "due_at": due, "session_id": "", "note": note,
            "advance_days": advance, "repeat_days": 0,
            "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": done,
            "created_at": created, "updated_at": updated or created}


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "今天内裤上有点粉色",
        "今天擦的时候有点粉色",
        "今天有点粉色分泌物",
        "今天内裤上有点褐色",
    ],
)
def test_pregnancy_history_only_color_discharge(text):
    # 妊娠只在档案病史时，颜色分泌物仍按孕产期出血
    # （第一百六十轮 [1]）
    assert "孕产期出血" in _matches(text, {"history": "孕8周"}), text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "胸痛没有了，现在还有点疼",
        "胸痛没有了，但是还有点疼",
        "胸痛没有了，但是一活动就疼",
        "胸痛没有了，但是一走路就疼",
        "胸痛没有了，但是深呼吸时疼",
    ],
)
def test_trailing_negation_revoked_by_partial_pain(text):
    # 后置否定后仍有轻度/劳力性疼痛描述是当前症状
    # （第一百六十轮 [2]）
    assert "胸痛" in _matches(text), text


def test_trailing_negation_control():
    assert _red("胸痛没有了，但是还是疼")["level"] == "emergency"


# ---------------------------------------------------------------- [3]
def test_missed_dose_next_clause_triage():
    # 漏服时长落在下一分句仍按当前抗凝状态
    # （第一百六十轮 [3]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林没有吃，已经三天了，今天头撞到门框"
    )


def test_missed_dose_next_clause_medication():
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林没有吃，已经三天了，能吃布洛芬吗"
    )


def test_missed_dose_same_clause_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林没吃三天了，今天头撞到门框"
    )


# ---------------------------------------------------------------- [4]
def test_twin_moved_claim_restores_member(tmp_path):
    # 同秒双胞胎下改挂直认领不能抢另一成员未处理记录
    # （第一百六十轮 [4]）
    st = _store(tmp_path, "s4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st.add_reminder("占位", "2026-11-01", note="filler",
                        profile="妈妈")
        backup = {"source_id": "S" * 32, "reminders": [
            _rem(1, "妈妈", "n1", updated=T2),
            _rem(2, "爸爸", "n1"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, profile FROM reminders ORDER BY id"
        ).fetchall()
        dad = next(
            int(r["id"]) for r in rows if r["profile"] == "爸爸"
        )
        mom_before = sum(
            1 for r in rows if r["profile"] == "妈妈"
        )
        st._now = lambda: T2
        st.delete_reminder(dad)
        st._now = lambda: T
        for _ in range(2):
            st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT profile FROM reminders"
        ).fetchall()
        assert sum(
            1 for r in rows if str(r["profile"]) == "爸爸"
        ) == 1
        assert sum(
            1 for r in rows if str(r["profile"]) == "妈妈"
        ) == mom_before
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "宝宝发烧39度，双腿抽了几下",
        "宝宝发烧39度，两条腿抽了几下",
        "宝宝发烧39度，两只胳膊抽了几下",
    ],
)
def test_seizure_bilateral_legs_arms(text):
    # 双腿/两条腿/两只胳膊同样是双侧肢体抽动
    # （第一百六十轮 [5]）
    assert "抽搐" in _matches(text), text


def test_seizure_single_leg_control():
    assert _matches("腿抽了，很疼") == []


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，擦的时候有一点点粉色",
        "孕8周，内裤上有一点点褐色",
        "孕8周，擦的时候不是粉色，但是有一点点褐色",
    ],
)
def test_pregnancy_predicate_quantity_variant(text):
    # 「有一点点」量词变体（第一百六十轮 [6]）
    assert "孕产期出血" in _matches(text), text


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "我最近在准备考试。胸痛是什么病？",
        "我这两天在减肥。咯血是什么病？",
    ],
)
def test_life_narration_not_patient_context(text):
    # 生活叙述即使带「我」也不建立患者语境
    # （第一百六十轮 [7]）
    assert _red(text)["level"] == "none", text


def test_life_narration_medication_control():
    assert "免疫功能低下伴发热" in _matches(
        "我在吃甲氨蝶呤，发烧是什么病"
    )


# ---------------------------------------------------------------- [8]
def test_no_id_renamed_soft_restores_deleted(tmp_path):
    # 无 id 行改名后不能提前认领被删记录的软字段唯一候选
    # （第一百六十轮 [8]）
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _rem(0, "妈妈", "B", done=1),
            _rem(0, "妈妈", "B", advance=1,
                 title="用药：阿司匹林"),
            _rem(0, "妈妈", "A"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 3
        rows = st._conn.execute(
            "SELECT id, title, note FROM reminders ORDER BY id"
        ).fetchall()
        kill = next(
            int(r["id"]) for r in rows
            if str(r["title"]) == "用药：阿司匹林"
        )
        rename = next(
            int(r["id"]) for r in rows if str(r["note"]) == "A"
        )
        st._now = lambda: T2
        st.delete_reminder(kill)
        st.update_reminder(rename, title="用药：阿司匹林")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT note, advance_days FROM reminders"
        ).fetchall()
        assert any(
            str(r["note"]) == "B" and int(r["advance_days"]) == 1
            for r in rows
        )
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_merged_backup_moved_pool_cross_source(tmp_path):
    # 改挂池不能认领另一份备份来源的编辑行
    # （第一百六十轮 [9]）
    st = _store(tmp_path, "s9")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup_a = {"source_id": "SA" * 16, "reminders": [
            _rem(1, "妈妈", "B", due="2026-12-09", advance=1,
                 updated=T2),
        ]}
        backup_b = {"source_id": "SB" * 16, "reminders": [
            _rem(1, "爸爸", ""),
            _rem(2, "爸爸", "A", advance=1,
                 title="用药：阿司匹林"),
        ]}
        assert st.import_data(copy.deepcopy(backup_a))[
            "reminders"] == 1
        assert st.import_data(copy.deepcopy(backup_b))[
            "reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, profile, title FROM reminders ORDER BY id"
        ).fetchall()
        b1 = next(
            int(r["id"]) for r in rows
            if r["profile"] == "爸爸" and str(r["title"]) == "复查"
        )
        b2 = next(
            int(r["id"]) for r in rows
            if str(r["title"]) == "用药：阿司匹林"
        )
        st._now = lambda: T2
        st.delete_reminder(b1)
        st.update_reminder(b2, title="复查")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup_a))[
            "reminders"] == 0
        assert st.import_data(copy.deepcopy(backup_b))[
            "reminders"] == 1
        rows = st._conn.execute(
            "SELECT profile, title, note, advance_days FROM reminders"
        ).fetchall()
        assert any(
            str(r["profile"]) == "爸爸" and str(r["title"]) == "复查"
            and str(r["note"]) == "" and int(r["advance_days"]) == 0
            for r in rows
        )
    finally:
        st.close()


# ---------------------------------------------------------------- [10][11]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每周1、3、5每天2次", 6 / 7),
        ("每周5天每天2次", 10 / 7),
        ("每周一至周五，一天两次", 10 / 7),
        ("每周一、三、五，一天两次", 6 / 7),
        ("每周一、三、五每天两次", 6 / 7),
        ("每周一至周五每天两次", 10 / 7),
    ],
)
def test_frequency_weekday_and_day_forms(text, expected):
    # 数字星期/每周N天乘每天次数；一天/一日同样识别
    # （第一百六十轮 [10][11]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [12][13][17]
def test_web_overflow_uses_session_storage_and_appends():
    # 溢出槽按标签页隔离且追加写入
    # （第一百六十轮 [13][17]）
    source = _app_js()
    restore = source[
        source.index("function restoreDeletedDraftTexts"):
        source.index("async function deleteHistory")
    ]
    # 第一百七十五轮 [10] 起溢出尾部按解析出的归属直写，兼容
    # 同归属追加语义
    assert "safeSessionSet(DRAFT_OVERFLOW_KEY" in restore
    assert "previousText" in restore
    assert "safeStorageSet(" not in restore
    assert "safeStorageGet(" not in restore


def test_web_overflow_restore_is_chunked():
    # 溢出恢复只注入前 2000 字，其余写回
    # （第一百六十轮 [12]）
    source = _app_js()
    load = source[
        source.index("function loadDraft()"):
        source.index("function loadDraft()") + 3000
    ]
    assert "overflow.text.slice(0, DRAFT_INPUT_MAX)" in load
    assert "overflow.text.slice(DRAFT_INPUT_MAX)" in load
    # 尾部回写改为保留原归属的直写（第一百七十三轮 [11]）
    assert "owner: String(overflow.owner || '')" in load
    assert "profile: String(overflow.profile || '')" in load


# ---------------------------------------------------------------- [14]
def test_web_consume_clears_cross_owner_copy():
    # 消费槽内草稿后清掉内存副本，避免启动恢复二次写回复活
    # （第一百六十轮 [14]）
    source = _app_js()
    block = source[
        source.index("function consumeDeferredDraftForSession("):
        source.index("function consumeDeferredDraftForSession(") + 900
    ]
    assert "deferredCrossOwnerDraft.owner === targetId" in block
    assert "deferredCrossOwnerDraft = null;" in block


# ---------------------------------------------------------------- [15]
@pytest.mark.parametrize(
    "text",
    [
        "吃华法林，头部受了一点伤",
        "吃华法林，头顶受了点轻伤",
        "吃华法林，头受了点伤",
    ],
)
def test_head_trauma_quantity_variants(text):
    # 受了一点伤/受了点轻伤（第一百六十轮 [15]）
    assert "抗凝治疗期间头部外伤" in _matches(text, WARFARIN), text


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "text",
    [
        "晕过去了一会儿是什么病",
        "昏倒了一会儿是什么病",
        "昏厥了一会儿是什么病",
    ],
)
def test_definition_syncope_synonyms(text):
    # 晕过去/昏倒/昏厥的定义问句保留真实病程
    # （第一百六十轮 [16]）
    assert _red(text)["level"] == "emergency", text
