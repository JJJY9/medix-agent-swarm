# -*- coding: utf-8 -*-
"""第一百六十七轮审查修复的回归测试。"""
import copy
from pathlib import Path

import pytest

from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("我爸突然嘴角歪了，右手抬不起来", "口角歪斜"),
        ("我嘴巴歪了", "口角歪斜"),
        ("嘴有点歪", "口角歪斜"),
        ("我爸半边身子动不了", "单侧肢体无力"),
        ("我爸说话有点不清楚", "言语不清"),
        ("说话含糊", "言语不清"),
        ("口齿不清", "言语不清"),
    ],
)
def test_stroke_colloquial_variants(text, label):
    # 卒中口语变体的插入修饰写法同样触发红旗（第一百六十七轮 [1]）
    assert label in _matches(text), text


def test_stroke_variants_controls():
    assert "口角歪斜" in _matches("嘴歪了")
    assert _red("我爸没有嘴角歪")["level"] == "none"


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "question",
    [
        "华法林停了不到15天，能吃布洛芬吗",
        "我停了华法林快半个月了，能吃布洛芬吗",
        "停药华法林不到15天，能吃布洛芬吗",
        "停用华法林不到15天，能吃布洛芬吗",
    ],
)
def test_medication_safety_verb_first_recent_window(question):
    # 停药动词在药名前的近期停药仍按在用（第一百六十七轮 [2]）
    assert check_medication_safety(question).get("level") == "warning"


def test_medication_safety_verb_first_long_control():
    assert check_medication_safety(
        "华法林停了3个月了，能吃布洛芬吗"
    ).get("level") == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停药快十五天了，今天头撞到门框",
        "华法林停药将近十五天了，今天头撞到门框",
    ],
)
def test_chinese_numeral_almost_threshold(text):
    # 中文数字十五天同样受快/将近守卫（第一百六十七轮 [3]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_chinese_numeral_almost_controls():
    assert _red("华法林停了十五天了，今天头撞到门框")["level"] == "none"
    assert check_medication_safety(
        "华法林，停药快十五天了，能吃布洛芬吗"
    ).get("level") == "warning"


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "history",
    [
        "I have not taken warfarin since last Tuesday",
        "I have not taken warfarin since last Friday",
    ],
)
def test_since_last_weekday_recent(history):
    # since last <星期几> 是近期停药（第一百六十七轮 [4]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "今天头撞到门框", {"history": history}
    ), history


def test_since_last_year_month_still_long():
    assert _red(
        "今天头撞到门框",
        {"history": "I have not taken warfarin since last year"},
    )["level"] == "none"
    assert _red(
        "今天头撞到门框",
        {"history": "I have not taken warfarin since last month"},
    )["level"] == "none"


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "I stopped taking warfarin 3 weeks ago，今天头撞到门框",
        "I stopped taking warfarin 15 days ago，今天头撞到门框",
        "I stopped taking warfarin for 20 days，今天头撞到门框",
    ],
)
def test_english_days_weeks_long_stop(text):
    # 英文天/周量级远期停药（第一百六十七轮 [5]）
    assert _red(text)["level"] == "none", text


@pytest.mark.parametrize(
    "text",
    [
        "I stopped taking warfarin 10 days ago，今天头撞到门框",
        "I stopped taking warfarin a week ago，今天头撞到门框",
    ],
)
def test_english_recent_days_control(text):
    assert "抗凝治疗期间头部外伤" in _matches(text), text


# ---------------------------------------------------------------- [6][10]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，白带多，能喝红茶吗",
        "怀孕8周，白带多，能吃红霉素吗",
        "孕8周，分泌物多，可以吃红霉素吗",
        "孕8周，白带多，家里有红花油",
        "怀孕8周，内裤上有点痒，皮肤发红",
        "怀孕8周，内裤有点湿，皮肤有点红",
        "怀孕8周，护垫上有分泌物，皮肤有点红",
    ],
)
def test_discharge_window_negatives(text):
    # 颜色词右边界/身体部位停窗：生活词与皮肤发红不是出血
    # （第一百六十七轮 [6][10]）
    assert _red(text)["level"] == "none", text


def test_discharge_window_positives():
    assert "孕产期出血" in _matches("怀孕8周，白带带点红")
    assert "孕产期出血" in _matches("怀孕8周，内裤上有点红")
    assert _red("孕8周，白带多，想喝红糖水")["level"] == "none"


# ---------------------------------------------------------------- [7]
def test_metric_duplicate_key_converges(tmp_path):
    # 重复主键读数被编辑/删除后重导不再无界增长
    # （第一百六十七轮 [7]）
    st = _store(tmp_path, "s167a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        row = {"id": 1, "profile": "妈妈", "metric": "weight",
               "value1": 70.0, "value2": None, "context": "", "note": "",
               "measured_at": "2026-06-01T07:00:00",
               "created_at": T, "updated_at": T}
        backup = {"health_metrics": [copy.deepcopy(row),
                                     copy.deepcopy(row)]}
        assert st.import_data(copy.deepcopy(backup))["metrics"] == 2
        rows = st._conn.execute(
            "SELECT id FROM health_metrics ORDER BY id"
        ).fetchall()
        st._now = lambda: T2
        st.update_metric(int(rows[0]["id"]), value1=80.0)
        st._now = lambda: T
        counts = []
        for _ in range(5):
            st.import_data(copy.deepcopy(backup))
            counts.append(st._conn.execute(
                "SELECT COUNT(*) AS n FROM health_metrics"
            ).fetchone()[0])
        assert counts == [2] * 5, counts
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
def test_merged_duplicate_key_history_attaches(tmp_path):
    # 同档案重复主键（合并两次导出）的历史按确定顺序挂接
    # （第一百六十七轮 [8]）
    st = _store(tmp_path, "s167b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})

        def med(dose):
            return {"id": 1, "profile": "妈妈", "name": "药A",
                    "dose": dose, "frequency": "每日1次", "note": "",
                    "active": 1, "stock": None, "stock_unit": "",
                    "low_stock_threshold": 0, "expiry_date": "",
                    "started_at": "2026-05-01", "stopped_at": "",
                    "stop_reason": "", "resumed_at": "",
                    "created_at": T, "updated_at": T}

        backup = {
            "source_id": "install-A",
            "exported_at": "2026-06-01T08:00:00",
            "medications": [med("100mg"), med("50mg")],
            "medication_history": [
                {"medication_id": 1, "profile": "妈妈",
                 "action": "create", "detail": "创建",
                 "changed_at": "2026-06-01T06:00:00"},
                {"medication_id": 1, "profile": "妈妈",
                 "action": "update", "detail": "剂量 100mg → 50mg",
                 "changed_at": "2026-06-01T07:00:00"},
            ],
        }
        res = st.import_data(copy.deepcopy(backup))
        assert res["medication_history"] == 2
        assert res["invalid"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [11]
def test_detached_followup_reminder_adopted(tmp_path):
    # 「提醒」按钮接管就诊仍挂着的脱钩复诊提醒（第一百六十七轮 [11]）
    st = _store(tmp_path, "s167c")
    try:
        st._now = lambda: T
        backup = {
            "source_id": "C" * 32,
            "visit_records": [{
                "id": 10, "profile": "妈妈", "visit_date": "2026-12-01",
                "diagnosis": "高血压", "department": "", "doctor": "",
                "facility": "", "advice": "", "prescription": "",
                "next_followup_date": "2026-12-20",
                "followup_appointment_id": 0,
                "followup_reminder_id": 40,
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
                "repeat_days": 0, "repeat_until": "",
                "medication_id": 0, "vaccination_id": 0,
                "appointment_id": 0, "done": 0,
                "created_at": T, "updated_at": T,
            }],
        }
        st.import_data(copy.deepcopy(backup))
        appts = st.list_appointments()
        appt = next(
            a for a in appts if str(a["title"]) == "复诊：高血压"
        )
        pending_before = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders WHERE done = 0"
        ).fetchone()[0]
        adopted = st.adopt_detached_followup_reminder(
            int(appt["id"]), "妈妈", "就诊：复诊：高血压",
            "2026-12-19", "详情",
        )
        assert adopted is not None
        assert int(adopted["appointment_id"]) == int(appt["id"])
        pending_after = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders WHERE done = 0"
        ).fetchone()[0]
        assert pending_after == pending_before
        # 面板接线：端点在建新提醒前调用接管
        api_source = (
            ROOT / "api_server.py"
        ).read_text(encoding="utf-8")
        assert "store.adopt_detached_followup_reminder(" in api_source
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
def test_web_used_profile_names_sync_aliases():
    # 历史/指标/提醒抽屉的档案刷新同样同步真实档案名集合
    # （第一百六十七轮 [9]）
    source = _app_js()
    block = source[
        source.index("async function fetchUsedProfileNames("):
        source.index("async function fetchUsedProfileNames(") + 1200
    ]
    assert "realProfileNames.clear();" in block
    assert "realProfileNames.add(String(profileName));" in block


# ---------------------------------------------------------------- [12]
def test_web_deleted_session_overflow_released():
    # 被删会话的溢出草稿槽随草稿一并放回输入框
    # （第一百六十七轮 [12]）
    source = _app_js()
    block = source[
        source.index("function collectSessionDraftTexts("):
        source.index("function dropSessionDraftSlots(")
    ]
    assert "readDraftOverflow()" in block
    assert "ids.indexOf(overflow.owner) !== -1" in block
    assert "safeSessionRemove(DRAFT_OVERFLOW_KEY);" in block


# ---------------------------------------------------------------- [13]
def test_risk_text_full_invisible_charset():
    # 完整不可见字符集都不能绕过风险等级守卫
    # （第一百六十七轮 [13]）
    from api_server import parse_risk_level

    for code in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x00AD, 0x180E):
        ch = chr(code)
        assert parse_risk_level(
            "超声提示低危" + ch + "结节，定期随访即可。"
        ) == "", hex(code)
