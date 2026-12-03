# -*- coding: utf-8 -*-
"""第一百五十七轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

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


def _alerts(text, ctx=WARFARIN):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "华法林不吃了才两天，今天头撞到门框",
        "华法林不吃了刚两天，今天头撞到门框",
        "华法林不吃了不到两天，今天头撞到门框",
        "华法林不再服用才两周，今天头撞到门框",
    ],
)
def test_recent_stop_adverb_head_trauma(text):
    # 「不吃了才/刚/不到N天」仍是近期停药（第一百五十七轮 [1]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "华法林不吃了才两天，能吃布洛芬吗",
        "华法林不吃了刚两天，能吃布洛芬吗",
        "华法林不再服用才两周，能吃布洛芬吗",
    ],
)
def test_recent_stop_adverb_medication(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), text


def test_recent_stop_adverb_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林不吃了两天，今天头撞到门框"
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "宝宝抽了，翻白眼，口吐白沫",
        "孩子抽风了怎么办",
        "孩子抽过去了",
        "孩子抽起来了",
        "我儿子抽了五分钟了，需要去医院吗",
        "孩子刚才抽了一下",
    ],
)
def test_colloquial_seizure_variants(text):
    # 口语惊厥表述不触发急症是漏报（第一百五十七轮 [2]）
    assert "抽搐" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    [
        "今天抽血检查了",
        "孩子没有抽风",
        "没有口吐白沫",
        "爸爸抽了根烟",
        "抽了一次血",
        "抽了张纸巾",
    ],
)
def test_colloquial_seizure_negative_controls(text):
    assert _matches(text) == [], text


def test_colloquial_seizure_definition_none():
    assert _red("口吐白沫是什么病")["level"] == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，粉色血，怎么办",
        "孕8周，擦的时候有点粉色",
        "孕8周，内裤上有点褐色",
    ],
)
def test_pregnancy_pink_discharge(text):
    # 粉色血/谓语式粉色描述同样是孕产期出血
    # （第一百五十七轮 [3]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_pink_negation():
    assert _red("孕8周，擦的时候没有粉色")["level"] == "none"


# ---------------------------------------------------------------- [4]
def test_condition_twin_note_edit_restores(tmp_path):
    # 同秒孪生删一改一：行级来源证据不能被备注豁免绕过
    # （第一百五十七轮 [4]）
    st = _store(tmp_path, "s4")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        c1 = st.add_condition("妈妈", "糖尿病")
        st.delete_condition(int(c1["id"]))
        st._now = lambda: T
        st.add_condition("妈妈", "糖尿病", note="早班记录")
        st.add_condition("妈妈", "糖尿病", note="晚班记录")
        backup = st.export_data()
    finally:
        st.close()
    dst = _store(tmp_path, "d4")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        assert dst.import_data(copy.deepcopy(backup))[
            "conditions"] == 2
        rows = dst._conn.execute(
            "SELECT id, note FROM conditions ORDER BY id"
        ).fetchall()
        early = next(
            int(r["id"]) for r in rows if str(r["note"]) == "早班记录"
        )
        late = next(
            int(r["id"]) for r in rows if str(r["note"]) == "晚班记录"
        )
        dst._now = lambda: T2
        dst.delete_condition(early)
        dst.update_condition(late, note="补充说明")
        dst._now = lambda: T
        assert dst.import_data(copy.deepcopy(backup))[
            "conditions"] == 1
        notes = sorted(
            str(r["note"]) for r in dst._conn.execute(
                "SELECT note FROM conditions"
            ).fetchall()
        )
        assert notes == ["早班记录", "补充说明"], notes
        assert dst.import_data(copy.deepcopy(backup))[
            "conditions"] == 0
    finally:
        dst.close()


# ---------------------------------------------------------------- [5][13]
@pytest.mark.parametrize(
    "text",
    [
        "没吃过布洛芬，和华法林一起吃能吃吗",
        "没吃过布洛芬，血糖高能吃吗",
        "没吃过布洛芬，肌肉痛能吃吗",
        "没吃过布洛芬，喝酒后能吃一片吗",
        "没吃过布洛芬，吃火锅时吃一片可以吗",
    ],
)
def test_intent_adverbial_not_other_target(text):
    # 症状/时间状语不是拟用宾语：告警不能被静默
    # （第一百五十七轮 [5][13]）
    assert "华法林与非甾体抗炎药" in _alerts(text), text


@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，没吃过布洛芬，吃火锅行吗",
        "我在吃华法林，没吃过布洛芬，能不能吃火锅",
        "我在吃华法林，没吃过布洛芬，可以吃火锅吗",
        "我在吃华法林，没吃过布洛芬，想吃点火锅可以吗",
        "我在吃华法林，没吃过布洛芬，今天想吃火锅可以吗",
        "我在吃华法林，没吃过布洛芬，喝茶行吗",
    ],
)
def test_intent_food_object_still_silent(text):
    assert _alerts(text) == [], text


def test_intent_drug_object_still_warns():
    assert "华法林与非甾体抗炎药" in _alerts(
        "我在吃华法林，布洛芬没吃过，想吃一片可以吗"
    )
    assert "华法林与非甾体抗炎药" in _alerts(
        "我在吃华法林，没吃过布洛芬，能吃吗"
    )
    assert _alerts("没吃过布洛芬，想吃一片对乙酰氨基酚可以吗") == []


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("吐出来好多血", "呕血"),
        ("咳出来一口血", "咯血"),
        ("咳出来血", "咯血"),
    ],
)
def test_hemorrhage_direction_complement(text, label):
    # 「出来」方向补语不能打断呕血/咯血识别
    # （第一百五十七轮 [6]）
    assert label in _matches(text), text


def test_hemorrhage_direction_negation():
    assert _red("吐不出来血")["level"] == "none"


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "脑出血是什么引起的",
        "脑出血是什么导致的",
        "脑出血是什么造成的",
        "脑出血是什么诱发的",
    ],
)
def test_cause_definition_question_none(text):
    # 「是什么引起的/导致的」纯病因问句是科普
    # （第一百五十七轮 [7]）
    assert _red(text)["level"] == "none", text


def test_cause_definition_patient_context_kept():
    assert _red("脑出血术后抽搐是怎么回事")["level"] == "emergency"


# ---------------------------------------------------------------- [8]
def test_duplicate_raw_id_note_edit_restores(tmp_path):
    # 重复主键备份：删真主键行、改无 id 孪生备注后重导要补回
    # （第一百五十七轮 [8]）
    def row(note):
        return {
            "id": 1, "profile": "妈妈", "title": "喝水",
            "due_at": "2026-12-03", "session_id": "", "note": note,
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }

    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [row("早上喝水"), row("晚上喝水")]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        morning = next(
            int(r["id"]) for r in rows
            if str(r["note"]) == "早上喝水"
        )
        evening = next(
            int(r["id"]) for r in rows
            if str(r["note"]) == "晚上喝水"
        )
        st._now = lambda: T2
        st.delete_reminder(morning)
        st.update_reminder(evening, note="临时加量")
        st._now = lambda: T
        # 被删的「早上喝水」补回；改备注的孪生行由来源侧车证明
        # 归属直接认领，不再复活改前的旧副本
        # （第一百七十一轮 [11] 取代原「宁重复勿丢」口径）
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        )
        assert "早上喝水" in notes, notes
        assert "临时加量" in notes, notes
        assert "晚上喝水" not in notes, notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_legacy_backup_rename_then_reimport(tmp_path):
    # 无 source_id 旧备份的合成来源与档案改名无关
    # （第一百五十七轮 [9]）
    src = _store(tmp_path, "src9")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        filler = src.add_reminder(
            "占位", "2026-11-01", note="filler", profile="妈妈"
        )
        src.delete_reminder(int(filler["id"]))
        src._now = lambda: T
        src.add_reminder("喝水", "2026-12-04", note="n1", profile="妈妈")
        src.add_reminder("喝水", "2026-12-04", note="n2", profile="妈妈")
        backup = src.export_data()
        backup.pop("source_id", None)
        backup.pop("checksum", None)
    finally:
        src.close()
    dst = _store(tmp_path, "dst9")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        assert dst.import_data(copy.deepcopy(backup))["reminders"] == 2
        dst.rename_profile("妈妈", "母亲")
        rows = dst._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        n1 = next(
            int(r["id"]) for r in rows if str(r["note"]) == "n1"
        )
        n2 = next(
            int(r["id"]) for r in rows if str(r["note"]) == "n2"
        )
        dst._now = lambda: T2
        dst.delete_reminder(n1)
        dst.update_reminder(n2, note="brandnew")
        dst._now = lambda: T
        assert dst.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in dst._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        )
        assert notes == ["brandnew", "n1"], notes
    finally:
        dst.close()


# ---------------------------------------------------------------- [10]
def test_edited_note_reminder_csv_blocked_by_tombstone(tmp_path):
    # 墓碑不能因备注被编辑而失效（第一百五十七轮 [10]）
    st = _store(tmp_path, "s10")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        v = st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2026-12-20",
        )
        vid = int(v["id"])
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2026-12-20T09:00",
            status="upcoming", note=f"由就诊记录 #{vid} 自动创建",
            owner_visit_id=vid,
        )
        aid = int(a["id"])
        r = st.add_reminder(
            "复诊：高血压", "2026-12-19",
            note="复诊 2026-12-20 内科 张医生",
            profile="妈妈", appointment_id=aid,
        )
        rid = int(r["id"])
        st.set_visit_followup_links(vid, aid, rid)
        st._now = lambda: T2
        st.update_reminder(rid, note="记得空腹")
        st._now = lambda: T
        st.delete_appointment(aid)
        csv = [{
            "id": 77, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": "2026-12-19", "session_id": "",
            "note": "记得空腹", "advance_days": 1,
            "repeat_days": 0, "repeat_until": "",
            "medication_id": 0, "vaccination_id": 0,
            "appointment_id": aid, "done": 0,
            "created_at": T, "updated_at": T,
        }]
        assert st.import_data({"reminders": csv})["reminders"] == 0
        assert st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [11][12][14]
def test_web_restored_draft_keeps_profile_and_mixed_sentinel():
    # 删除会话回填草稿必须保留档案归属；跨档案合并写混合哨兵
    # （第一百五十七轮 [11][12][14]）
    source = _app_js()
    collect = source[
        source.index("function collectSessionDraftTexts"):
        source.index("function dropSessionDraftSlots")
    ]
    assert "profile: parsed && parsed.profile" in collect
    restore = source[
        source.index("function restoreDeletedDraftTexts"):
        source.index("async function deleteHistory")
    ]
    assert "uniqueProfiles" in restore
    assert "'__mixed_draft__'" in restore
    assert "UNASSIGNED_DRAFT_PROFILE" in restore
    assert "safeSessionSet(DRAFT_KEY, els.input.value);" in restore


# ---------------------------------------------------------------- [15]
def test_web_open_session_inflight_marker_target():
    # 再次打开同一目标不能清掉绑定该目标的在途标记
    # （第一百五十七轮 [15]）
    source = _app_js()
    start = source.index("async function openSession(id)")
    end = source.index("async function toggleFavorite", start)
    block = source[start:end]
    assert "inflightMarkerTarget !== id" in block
    assert "if (seq === openSessionSeq) {" in block
    settle = source[
        source.index("function settleDraftForSession"):
        source.index("function restoreComposer", source.index(
            "function settleDraftForSession"))
    ]
    assert "safeSessionSet(DRAFT_OWNER_KEY, target);" in settle


# ---------------------------------------------------------------- [16]
@pytest.mark.parametrize(
    "text",
    [
        "脑溢血有哪些症状",
        "脑溢血有什么前兆",
        "脑溢血是怎么引起的",
        "脑溢血是什么原因",
        "脑溢血是怎么回事",
    ],
)
def test_cerebral_apoplexy_science_none(text):
    # 「脑溢血」同义词同样按病名科普过滤
    # （第一百五十七轮 [16]）
    assert _red(text)["level"] == "none", text


def test_cerebral_apoplexy_patient_context_kept():
    assert "颅内出血" in _matches("我爸脑溢血了")
    assert _red("脑溢血术后抽搐是怎么回事")["level"] == "emergency"
