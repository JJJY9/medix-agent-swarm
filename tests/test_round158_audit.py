# -*- coding: utf-8 -*-
"""第一百五十八轮审查修复的回归测试。"""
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


# ---------------------------------------------------------------- [1][4]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，不确定擦的时候有没有粉色",
        "孕8周，擦的时候有没有粉色",
        "孕8周，擦的时候没有血，但有点粉色",
        "孕8周，内裤上没有血，只是有点粉色",
        "孕8周，擦的时候没见血但有点粉色",
    ],
)
def test_pregnancy_predicate_positive_forms(text):
    # 不确定阳性与「否定别的谓语」都不能吞掉颜色描述
    # （第一百五十八轮 [1][4]）
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "怀孕8周，擦的时候不是粉色",
        "怀孕8周，内裤上不是褐色",
        "孕8周，擦的时候没有粉色",
        "怀孕8周，不是粉色分泌物",
    ],
)
def test_pregnancy_predicate_negation_forms(text):
    # 明确否定颜色谓语不报急症（第一百五十八轮 [1]）
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "我长期吃激素，发烧了",
        "我长期服用激素，发烧了",
        "长期口服激素，发烧了",
        "激素吃了半年了，发烧了",
        "一直吃激素，发烧了",
        "长期应用激素，发烧了",
    ],
)
def test_long_term_steroid_verbs(text):
    # 长期激素的动词/时长形态同样是免疫抑制
    # （第一百五十八轮 [2]）
    assert "免疫功能低下伴发热" in _matches(text), text


def test_long_term_steroid_without_fever():
    assert _red("我长期吃激素")["level"] == "none"


# ---------------------------------------------------------------- [3]
def test_metric_group_budget_restores_deleted_reading(tmp_path):
    # 本次导入已补插副本计入组预算：被删读数必须补回
    # （第一百五十八轮 [3]）
    st = _store(tmp_path, "s3")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        payload = {"health_metrics": [
            {"profile": "妈妈", "metric": "weight", "value1": 60,
             "unit": "kg", "measured_at": "2026-12-01T09:00",
             "context": "", "note": "晨起"},
            {"profile": "妈妈", "metric": "weight", "value1": 60,
             "unit": "kg", "measured_at": "2026-12-01T10:00",
             "context": "", "note": ""},
        ]}
        assert st.import_data(copy.deepcopy(payload))["metrics"] == 2
        backup = st.export_data()
        rows = st._conn.execute(
            "SELECT id, measured_at FROM health_metrics ORDER BY id"
        ).fetchall()
        ten = next(
            int(r["id"]) for r in rows
            if str(r["measured_at"]).startswith("2026-12-01T10:00")
        )
        nine = next(
            int(r["id"]) for r in rows
            if str(r["measured_at"]).startswith("2026-12-01T09:00")
        )
        st._now = lambda: T2
        st.delete_metric(ten)
        st.update_metric(nine, note="")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["metrics"] == 2
        times = [
            str(r["measured_at"]) for r in st._conn.execute(
                "SELECT measured_at FROM health_metrics"
            ).fetchall()
        ]
        assert any(t.startswith("2026-12-01T10:00") for t in times)
        assert st.import_data(copy.deepcopy(backup))["metrics"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "华法林不吃了才刚两天，今天头撞到门框",
        "华法林不吃了才不到两天，今天头撞到门框",
    ],
)
def test_recent_stop_double_adverb_triage(text):
    # 副词叠加（才刚/才不到）仍是近期停药
    # （第一百五十八轮 [5]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "华法林不吃了才刚两天，能吃布洛芬吗",
        "华法林不吃了才不到两天，能吃布洛芬吗",
    ],
)
def test_recent_stop_double_adverb_medication(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "问一下什么是胸痛",
        "问一下什么是脑出血",
        "麻烦问一下什么是咯血",
        "顺便问一下什么是咯血",
        "问一下胸痛是什么病",
    ],
)
def test_plain_ask_prefix_definition(text):
    # 裸「问一下」科普前缀不能触发急症横幅
    # （第一百五十八轮 [6]）
    assert _red(text)["level"] == "none", text


def test_plain_ask_prefix_control():
    assert _red("我胸痛了")["level"] == "emergency"


# ---------------------------------------------------------------- [7][13]
@pytest.mark.parametrize(
    "text",
    [
        "腿抽了，很疼",
        "小腿抽了一下",
        "眼皮抽了一下",
        "手抽了",
        "腿又抽起来了",
        "我妈腿抽了一下筋，没事吧",
        "今天抽了几次奖都没中，有点头晕",
        "腿抽筋了，需要去医院吗",
    ],
)
def test_seizure_body_part_negatives(text):
    # 身体部位抽动/抽筋与抽奖不是惊厥
    # （第一百五十八轮 [7][13]）
    assert _matches(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "孩子刚才抽了一下",
        "孩子抽风了",
        "宝宝抽了，翻白眼，口吐白沫",
    ],
)
def test_seizure_child_positives(text):
    assert "抽搐" in _matches(text), text


def test_seizure_blood_draw_control():
    assert _red("抽血的时候晕了")["level"] == "none"


# ---------------------------------------------------------------- [8]
def test_cross_profile_note_prefix_restore(tmp_path):
    # 跨成员同秒备注前缀不是归属证据：重导不复制存活行
    # （第一百五十八轮 [8]）
    def rem(rid, profile, note, due):
        return {"id": rid, "profile": profile, "title": "复查",
                "due_at": due, "session_id": "", "note": note,
                "advance_days": 0, "repeat_days": 0,
                "repeat_until": "", "medication_id": 0,
                "vaccination_id": 0, "appointment_id": 0, "done": 0,
                "created_at": T, "updated_at": T}

    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup = {"source_id": "S" * 32, "reminders": [
            rem(1, "爸爸", "n1", "2026-12-19"),
            rem(2, "妈妈", "n2", "2026-12-20"),
            rem(3, "妈妈", "n2", "2026-12-21"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 3
        rows = st._conn.execute(
            "SELECT id, profile, due_at FROM reminders ORDER BY id"
        ).fetchall()
        dad = next(
            int(r["id"]) for r in rows if r["profile"] == "爸爸"
        )
        mom_late = next(
            int(r["id"]) for r in rows
            if r["profile"] == "妈妈"
            and str(r["due_at"]) == "2026-12-21"
        )
        st._now = lambda: T2
        st.update_reminder(dad, title="复查调整")
        st.update_reminder(mom_late, note="n1e")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        assert st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0] == 3
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_origin_id_drift_after_restore(tmp_path):
    # 恢复重插后旧备份 raw id 不该被当成兄弟来源
    # （第一百五十八轮 [9]）
    src = _store(tmp_path, "src9")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        v = src.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2026-12-20",
        )
        backup_a = src.export_data()
        src.delete_visit_record(int(v["id"]))
    finally:
        src.close()
    dst = _store(tmp_path, "dst9")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        assert dst.import_data(copy.deepcopy(backup_a))[
            "visit_records"] == 1
        row = dst._conn.execute(
            "SELECT id FROM visit_records"
        ).fetchone()
        vid = int(row["id"])
        backup_b = dst.export_data()
        dst._now = lambda: T2
        dst.update_visit_record_partial(vid, note="编辑后的备注")
        dst._now = lambda: T
        assert dst.import_data(copy.deepcopy(backup_b))[
            "visit_records"] == 0
        rows = dst._conn.execute(
            "SELECT note FROM visit_records"
        ).fetchall()
        assert len(rows) == 1
        assert str(rows[0]["note"]) == "编辑后的备注"
        assert dst.import_data(copy.deepcopy(backup_b))[
            "visit_records"] == 0
    finally:
        dst.close()


# ---------------------------------------------------------------- [10][11]
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("每日2-3次", 2.0),
        ("每日两到三次", 2.0),
        ("每天2~3次", 2.0),
        ("每日两次", 2.0),
        ("每月两次", 2 / 30),
        ("每月一次", 1 / 30),
        ("每两周三次", 3 / 14),
        ("每两周", 1 / 14),
        ("每周一至周五每天两次", 10 / 7),
    ],
)
def test_frequency_compound_counts(text, expected):
    # 复合频次与区间次数不能丢弃明确次数
    # （第一百五十八轮 [10][11]）
    got = parse_frequency_doses_per_day(text)
    assert got is not None and abs(got - expected) < 1e-9, (text, got)


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，没吃过布洛芬，火锅能吃吗",
        "我在吃华法林，没吃过布洛芬，火锅行吗",
        "我在吃华法林，没吃过布洛芬，咖啡可以喝吗",
        "我在吃华法林，没吃过布洛芬，对乙酰氨基酚能吃吗",
        "我在吃华法林，没吃过布洛芬，泰诺能吃吗",
        "我在吃华法林，没吃过布洛芬，可以少喝点酒吗",
    ],
)
def test_intent_topic_fronted_targets(text):
    # 话题前置宾语与情态词后副词：食物/他药目标不报相互作用
    # （第一百五十八轮 [12]）
    assert _alerts(text) == [], text


@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，没吃过布洛芬，血糖高能吃吗",
        "我在吃华法林，没吃过布洛芬，肌肉痛能吃吗",
        "我在吃华法林，没吃过布洛芬，和华法林一起吃能吃吗",
        "我在吃华法林，没吃过布洛芬，喝酒后能吃一片吗",
        "我在吃华法林，没吃过布洛芬，吃火锅时吃一片可以吗",
        "我在吃华法林，没吃过布洛芬，能吃吗",
    ],
)
def test_intent_adverbial_still_warns(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


# ---------------------------------------------------------------- [14][15]
def test_web_draft_unknown_profile_not_folded():
    # 未指定档案草稿并入唯一已知档案时必须保持未归属
    # （第一百五十八轮 [14]）
    source = _app_js()
    restore = source[
        source.index("function restoreDeletedDraftTexts"):
        source.index("async function deleteHistory")
    ]
    assert "hasUnknown" in restore
    assert "targetProfile = hasUnknown ? '' : single" in restore
    assert "UNASSIGNED_DRAFT_PROFILE" in restore


def test_web_draft_merge_clamped_to_input_limit():
    # 合并草稿超 2000 字时截断并保留暂存槽（第一百五十八轮 [15]）
    source = _app_js()
    assert "const DRAFT_INPUT_MAX = 2000;" in source
    restore = source[
        source.index("function restoreDeletedDraftTexts"):
        source.index("async function deleteHistory")
    ]
    assert "merged.length > DRAFT_INPUT_MAX" in restore
    assert "return !clamped;" in restore
    start = source.index("async function deleteHistory(item)")
    end = source.index("async function renameHistory", start)
    block = source[start:end]
    assert "if (restoreDeletedDraftTexts(deletedDrafts)) {" in block
    assert "dropSessionDraftSlots([item.id])" in block
    bulk = source[
        source.index("async function bulkDelete("):
        source.index("/* ---------- 会诊对比")
    ]
    assert "if (restoreDeletedDraftTexts(deletedDrafts)) {" in bulk
    assert "dropSessionDraftSlots(ids)" in bulk
