# -*- coding: utf-8 -*-
"""第一百五十五轮审查修复的回归测试。"""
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


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def _rem(rid, note, profile="妈妈", due="2026-12-04", created=T, done=0,
         title="喝水"):
    return {"id": rid, "profile": profile, "title": title, "due_at": due,
            "session_id": "", "note": note, "advance_days": 0,
            "repeat_days": 0, "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": done,
            "created_at": created, "updated_at": created}


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "我脑干出血了",
        "脑室出血了",
        "基底节出血",
    ],
)
def test_intracranial_hemorrhage_variants(text):
    # 部位词变体同样命中颅内出血（第一百五十五轮 [1]）
    assert "颅内出血" in _matches(text), text


def test_intracranial_hemorrhage_with_modifier():
    assert "颅内出血" in _matches(
        "摔了一跤，CT报告硬膜下少量血肿", WARFARIN
    )
    assert "颅内出血" in _matches(
        "摔了一跤，CT说硬膜外血肿", WARFARIN
    )


def test_intracranial_hemorrhage_negation():
    assert _red("脑内没有出血")["level"] == "none"


def test_intracranial_hemorrhage_exact_control():
    assert "颅内出血" in _matches(
        "摔了一跤，CT说硬膜下血肿", WARFARIN
    )


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "没有发烧、外婆说胸口疼",
        "没有发烧、我爸说胸口疼",
        "无发热、姥姥胸痛",
        "没有发烧、女儿说抽搐",
    ],
)
def test_enum_negation_family_narration(text):
    # 亲属转述/裸亲属主语是新分句（第一百五十五轮 [2]）
    assert _red(text)["level"] == "emergency", text


def test_enum_negation_family_comma_control():
    assert "胸痛" in _matches("没有发烧，外婆说胸口疼")


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "抽搐是什么病，孩子抽了一会儿",
        "胸痛是什么病，疼了一会儿",
        "咯血是什么病，咯了一口",
    ],
)
def test_definition_with_event_quantity(text):
    # 事件量词构成患者病程（第一百五十五轮 [3]）
    assert _red(text)["level"] == "emergency", text


# ---------------------------------------------------------------- [4]
def test_negated_past_use_suffix_intent():
    # 药名后置的既往否定 + 拟用询问（第一百五十五轮 [4]）
    assert "华法林与非甾体抗炎药" in _alerts(
        "我在吃华法林，布洛芬没吃过，想吃一片可以吗", WARFARIN
    )


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、我女儿抽搐",
        "无发热、我宝宝抽搐",
        "无发热、舅舅抽搐",
        "无发热、媳妇抽搐",
    ],
)
def test_enum_negation_more_family_subjects(text):
    # 主语剥离表覆盖全部亲属称谓（第一百五十五轮 [5]）
    assert "抽搐" in _matches(text), text


# ---------------------------------------------------------------- [6]
def test_intent_bare_neng_chi():
    assert "华法林与非甾体抗炎药" in _alerts(
        "我在吃华法林，没吃过布洛芬，能吃吗", WARFARIN
    )


def test_intent_food_target_not_resurrected():
    assert _alerts(
        "我在吃华法林，没吃过布洛芬，今天想吃火锅可以吗", WARFARIN
    ) == []


def test_intent_other_drug_target_not_resurrected():
    assert _alerts(
        "没吃过布洛芬，想吃一片对乙酰氨基酚可以吗", WARFARIN
    ) == []


# ---------------------------------------------------------------- [7]
def test_no_id_twin_completed_reimport_idempotent(tmp_path):
    # 无 id 孪生完成/改提前天数后重导不补插旧待办副本
    # （第一百五十五轮 [7]）
    st = _store(tmp_path, "s7")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [_rem(0, "n1"), _rem(0, "n2")]}
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        n2 = next(int(r["id"]) for r in rows if str(r["note"]) == "n2")
        st._now = lambda: T2
        st.complete_reminder(n2)
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
        total = st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0]
        assert total == 2, total
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_snoozed_detached_reminder_link_preserved(tmp_path):
    # 备注被改/snooze 过的仅提醒链接导入后保留（第一百五十五轮 [8]）
    src = _store(tmp_path, "src8")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        v = src.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-01-01",
        )
        vid = int(v["id"])
        r = src.add_reminder(
            "复诊：高血压", "2026-12-31", note="复诊 2027-01-01",
            profile="妈妈", appointment_id=0,
        )
        rid = int(r["id"])
        src.set_visit_followup_links(vid, 0, rid)
        src._now = lambda: T2
        src.update_reminder(
            rid, note="问医生要不要换药", due_at="2027-01-03"
        )
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        vrow = st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records"
        ).fetchone()
        assert int(vrow["followup_reminder_id"] or 0) > 0
        note = st._conn.execute(
            "SELECT note FROM reminders"
        ).fetchone()["note"]
        assert str(note) == "问医生要不要换药"
    finally:
        st.close()


# ---------------------------------------------------------------- [9][13]
def _backup_a():
    return {
        "source_id": "d" * 32,
        "visit_records": [{
            "id": 10, "profile": "妈妈", "visit_date": "2026-12-01",
            "diagnosis": "高血压", "department": "", "doctor": "",
            "facility": "", "advice": "", "prescription": "",
            "next_followup_date": "2026-12-20",
            "followup_appointment_id": 0, "followup_reminder_id": 40,
            "note": "", "created_at": T, "updated_at": T,
        }],
        "appointments": [{
            "id": 30, "profile": "妈妈", "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": "2026-12-20T09:00", "status": "upcoming",
            "note": "由就诊记录 #10 自动创建", "owner_visit_id": 10,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 40, "profile": "妈妈", "title": "复诊：高血压",
            "due_at": "2026-12-19", "session_id": "",
            "note": "复诊 2026-12-20", "advance_days": 1,
            "repeat_days": 0, "repeat_until": "", "medication_id": 0,
            "vaccination_id": 0, "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }],
    }


def test_manual_followup_reminder_survives_backup_import(tmp_path):
    # 标题带「复诊」的手工提醒不能被另一备份静默删除
    # （第一百五十五轮 [9][13]）
    st = _store(tmp_path, "s9")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(_backup_a()))
        e = st._conn.execute(
            "SELECT id FROM appointments ORDER BY id LIMIT 1"
        ).fetchone()
        st.add_reminder(
            "复诊前空腹抽血", "2026-12-15",
            note="2026-12-15 去门诊时带上", profile="妈妈",
            appointment_id=int(e["id"]),
        )
        backup_b = copy.deepcopy(_backup_a())
        backup_b["source_id"] = "e" * 32
        backup_b["visit_records"][0]["id"] = 50
        backup_b["visit_records"][0]["followup_appointment_id"] = 70
        backup_b["visit_records"][0]["followup_reminder_id"] = 80
        backup_b["appointments"][0]["id"] = 70
        backup_b["appointments"][0]["owner_visit_id"] = 50
        backup_b["appointments"][0]["note"] = "由就诊记录 #50 自动创建"
        backup_b["reminders"][0]["id"] = 80
        backup_b["reminders"][0]["appointment_id"] = 70
        st.import_data(copy.deepcopy(backup_b))
        manual = st._conn.execute(
            "SELECT 1 FROM reminders WHERE title='复诊前空腹抽血'"
        ).fetchone()
        assert manual is not None
    finally:
        st.close()


# ---------------------------------------------------------------- [10][11]
def test_web_inflight_marker_sets_unassigned():
    # 在途标记分支补齐未归属哨兵，重试提交需要确认
    # （第一百五十五轮 [10][11]）
    source = _app_js()
    settle = source[source.index("function settleDraftForSession"):]
    # 在途分支随轮次增长（第一百七十四轮 [17]），窗口放宽到 2200
    block = settle[:2200]
    assert "inflightReadTarget === target" in block
    assert "UNASSIGNED_DRAFT_PROFILE" in block


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "脑出血是怎么引起的",
        "脑出血的症状有哪些",
        "脑出血是什么原因",
        "最近头痛，脑出血是什么病",
        "脑出血是怎么回事",
    ],
)
def test_hemorrhage_diagnosis_science_variants(text):
    # 各种原因/症状语序的病名科普问句都不误报
    # （第一百五十五轮 [12]）
    assert _red(text)["level"] == "none", text


def test_hemorrhage_diagnosis_patient_control():
    assert "颅内出血" in _matches("我爸脑出血了")
    assert "颅内出血" in _matches("宝宝脑出血有什么症状")


# ---------------------------------------------------------------- [14]
def test_merged_backup_drift_reimport_converges(tmp_path):
    # 同秒合并备份 + 主键漂移：重导收敛且不残留改期前旧副本
    # （第一百五十五轮 [14]）
    st = _store(tmp_path, "s14")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        backup_b = {"source_id": "B" * 32, "reminders": [
            _rem(1, "n1", title="吃药", due="2026-12-03"),
        ]}
        backup_a = {"source_id": "A" * 32, "reminders": [
            _rem(1, "n2", title="吃药", due="2026-12-03"),
            _rem(2, "n2", title="喝水", due="2026-12-03"),
            _rem(3, "n2", profile="爸爸", title="喝水",
                 due="2026-12-03"),
        ]}
        assert st.import_data(copy.deepcopy(backup_b))["reminders"] == 1
        assert st.import_data(copy.deepcopy(backup_a))["reminders"] == 3
        st._now = lambda: T2
        st.delete_reminder(2)
        st.update_reminder(3, due_at="2027-03-03")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup_a))["reminders"] == 1
        rows = st._conn.execute(
            "SELECT due_at FROM reminders ORDER BY id"
        ).fetchall()
        dues = [str(r["due_at"]) for r in rows]
        # 被删行按「宁重复勿丢」补回一份；改期行不重复补旧到期日副本
        assert dues.count("2026-12-03") == 3, dues
        assert dues.count("2027-03-03") == 1, dues
        assert st.import_data(copy.deepcopy(backup_a))["reminders"] == 0
        total = st._conn.execute(
            "SELECT COUNT(*) FROM reminders"
        ).fetchone()[0]
        assert total == 4, total
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def test_web_inflight_marker_bound_to_open_target():
    # 在途标记绑定打开目标，无关对账不消费（第一百五十五轮 [15]）
    source = _app_js()
    assert "let openSessionTarget = '';" in source
    start = source.index("async function openSession(id)")
    end = source.index("async function toggleFavorite", start)
    block = source[start:end]
    assert "openSessionTarget = id;" in block
    assert "openSessionTarget = '';" in block
    send_block = source[
        source.index("async function send("):
        source.index("async function send(") + 32000
    ]
    assert "target: openSessionTarget || ''," in send_block
    # 在途标记同时记录提交文本，失败后继续编辑的草稿不被改挂
    # （第一百七十四轮 [17]）
    assert "text: els.input.value," in send_block
    settle = source[source.index("function settleDraftForSession"):]
    assert "inflightReadTarget === target" in settle[:2200]


# ---------------------------------------------------------------- [16]
def test_web_delete_session_recovers_deferred_draft():
    # 删除会话时取回其暂存草稿（第一百五十五轮 [16]）；
    # 第一百五十六轮 [9][13] 起收集/移除/放回抽成共用助手
    source = _app_js()
    helpers = source[
        source.index("function collectSessionDraftTexts"):
        source.index("async function deleteHistory")
    ]
    assert "'medix.deferredDraft.' + id" in helpers
    assert "function restoreDeletedDraftTexts" in helpers
    assert "UNASSIGNED_DRAFT_PROFILE" in helpers
    start = source.index("async function deleteHistory(item)")
    end = source.index("async function renameHistory", start)
    block = source[start:end]
    assert "collectSessionDraftTexts([item.id])" in block
    assert "dropSessionDraftSlots([item.id])" in block
    assert "restoreDeletedDraftTexts(deletedDrafts)" in block
