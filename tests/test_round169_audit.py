# -*- coding: utf-8 -*-
"""第一百六十九轮审查修复的回归测试。"""
import copy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

ROOT = Path(__file__).resolve().parent.parent
T = "2026-06-01T08:00:00"
T2 = "2026-06-01T09:30:00"


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    store = SessionStore(str(tmp_path / "s169api.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    monkeypatch.setattr(
        api_server, "get_session_store", lambda: store, raising=False
    )
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


def _day(offset):
    return (
        datetime.now() + timedelta(days=offset)
    ).strftime("%Y-%m-%d")


def _attention(client, name):
    data = client.get("/api/family/overview", params={"days": 7}).json()
    return next(
        item for item in data["profiles"] if item["name"] == name
    )["attention"]


def _insight_keys(client, profile=None):
    params = {"days": 7}
    if profile is not None:
        params["profile"] = profile
    data = client.get("/api/health/insights", params=params).json()
    return [item["key"] for item in data.get("insights") or []]


def _base(**kw):
    row = {"profile": "妈妈", "created_at": T, "updated_at": T}
    row.update(kw)
    return row


# ------------------------------------------------------------ [1]
@pytest.mark.parametrize(
    "text",
    [
        "孕8周，小便后有粉色分泌物",
        "孕8周，小便后擦的时候有点粉色",
        "怀孕3个月，小便后有粉色分泌物",
    ],
)
def test_pregnancy_discharge_after_urine_not_suppressed(text):
    # 孕早期措辞 + 小便后粉色分泌物同样是孕产期出血
    # （第一百六十九轮 [1]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_discharge_history_context():
    assert "孕产期出血" in _matches(
        "小便后有粉色分泌物", {"history": "孕8周"}
    )


@pytest.mark.parametrize(
    ("text", "level"),
    [
        ("孕8周，小便带血", "none"),
        ("孕8周，尿里有血", "none"),
        ("孕8周，大便出血", "none"),
        ("孕妇小便后擦到血", "emergency"),
    ],
)
def test_pregnancy_bleeding_site_controls(text, level):
    # 便/尿路出血仍不是孕产期出血（round69 契约保留）
    assert _red(text)["level"] == level, text


# ------------------------------------------------------------ [2]
@pytest.mark.parametrize(
    "text",
    ["胸口有压迫感", "胸口有明显压迫感", "心口有紧缩感"],
)
def test_chest_pressure_with_bare_you(text):
    assert "胸痛" in _matches(text), text


def test_chest_pressure_negation_control():
    assert _red("胸口没有压迫感")["level"] == "none"


# ------------------------------------------------------------ [3]
@pytest.mark.parametrize(
    "text",
    ["没来大姨妈，有点粉色分泌物", "没来例假，今天有褐色分泌物"],
)
def test_amenorrhea_nickname_verb_first(text):
    assert "孕产期出血" in _matches(text), text


# ------------------------------------------------------------ [4]
@pytest.mark.parametrize(
    "text",
    [
        "我周一起就没吃华法林了，今天头撞到门框",
        "我大前天没吃华法林，今天摔到头了",
        "我星期二开始没吃华法林了，今天头磕到桌角",
    ],
)
def test_weekday_missed_dose_keeps_anticoagulation(text):
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_weekday_missed_dose_medication_safety():
    assert check_medication_safety(
        "我周一起就没吃华法林了。能吃布洛芬吗"
    ).get("level") == "warning"


# ------------------------------------------------------------ [5]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("我爸嘴角忍不住歪了", "口角歪斜"),
        ("半边身子不自主地动不了", "单侧肢体无力"),
        ("半边身子不由自主地麻木", "单侧肢体无力"),
    ],
)
def test_stroke_gap_infix_not_negation(text, label):
    # 忍不住/不自主/不由自主 不是否定（第一百六十九轮 [5]）
    assert label in _matches(text), text


@pytest.mark.parametrize(
    "text", ["嘴角没歪", "半边身子没有麻木", "说话不含糊"]
)
def test_stroke_gap_negation_controls(text):
    assert _red(text)["level"] == "none", text


# ------------------------------------------------------------ [6]
def test_completed_duplicate_key_reminder_not_resurrected(tmp_path):
    st = _store(tmp_path, "s169a")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        backup = {"reminders": [
            _base(id=1, title="吃药", note="n1", due_at="2026-12-20",
                  session_id="", advance_days=0, repeat_days=0,
                  repeat_until="", medication_id=0, vaccination_id=0,
                  appointment_id=0, done=0),
            _base(id=1, title="吃药", note="n2", due_at="2026-12-20",
                  session_id="", advance_days=1, repeat_days=0,
                  repeat_until="", medication_id=0, vaccination_id=0,
                  appointment_id=0, done=0),
        ]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note, done FROM reminders ORDER BY id"
        ).fetchall()
        n2_id = [int(r["id"]) for r in rows if r["note"] == "n2"][0]
        st._now = lambda: T2
        st.complete_reminder(n2_id)
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note, done FROM reminders ORDER BY id"
        ).fetchall()
        assert len(rows) == 2, [dict(r) for r in rows]
        assert any(
            r["note"] == "n2" and int(r["done"]) == 1 for r in rows
        )
    finally:
        st.close()


def test_stopped_duplicate_key_medication_not_resurrected(tmp_path):
    st = _store(tmp_path, "s169b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})

        def med(note):
            return _base(
                id=1, name="华法林", dose="3mg", frequency="每日1次",
                note=note, active=1, stock=None, stock_unit="",
                low_stock_threshold=0, expiry_date="",
                started_at="2026-01-01", stopped_at="",
                stop_reason="", resumed_at="",
            )

        backup = {"medications": [med("m1"), med("m2")]}
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note, active FROM medications ORDER BY id"
        ).fetchall()
        m2_id = [int(r["id"]) for r in rows if r["note"] == "m2"][0]
        st._now = lambda: T2
        st.update_medication(
            m2_id, active=0, stopped_at=T2, stop_reason="无效"
        )
        st.import_data(copy.deepcopy(backup))
        rows = st._conn.execute(
            "SELECT id, note, active FROM medications ORDER BY id"
        ).fetchall()
        assert len(rows) == 2, [dict(r) for r in rows]
        assert any(
            r["note"] == "m2" and int(r["active"]) == 0 for r in rows
        )
    finally:
        st.close()


# ------------------------------------------------------------ [7]
def _followup_backup(status="completed", reminder_note=None,
                     followup="2026-11-20"):
    return {
        "visit_records": [_base(
            id=10, visit_date="2026-11-01", diagnosis="高血压",
            department="", doctor="", facility="", advice="",
            prescription="", next_followup_date=followup,
            followup_appointment_id=0, followup_reminder_id=40, note="",
        )],
        "appointments": [_base(
            id=1, title="复诊：高血压", department="", doctor="",
            location="", scheduled_at="2026-11-20T09:00",
            status=status, note="由就诊记录 #10 自动创建",
            owner_visit_id=10,
        )],
        "reminders": [_base(
            id=40, title="复诊：高血压", due_at=followup,
            session_id="", note=reminder_note or f"复诊 {followup}",
            advance_days=0, repeat_days=0, repeat_until="",
            medication_id=0, vaccination_id=0, appointment_id=0,
            done=0,
        )],
    }


def test_half_linked_completed_followup_cleared(tmp_path):
    st = _store(tmp_path, "s169c")
    try:
        st._now = lambda: T
        st.import_data(_followup_backup())
        reminders = st._conn.execute(
            "SELECT id FROM reminders"
        ).fetchall()
        visit = st._conn.execute(
            "SELECT followup_appointment_id, followup_reminder_id"
            " FROM visit_records"
        ).fetchone()
        assert reminders == []
        assert int(visit["followup_appointment_id"]) == 1
        assert int(visit["followup_reminder_id"]) == 0
    finally:
        st.close()


def test_half_linked_cancelled_followup_keeps_reminder(tmp_path):
    # 已取消预约仍可被恢复并接管脱钩提醒（r83/r84 契约），
    # 导入时保留提醒；只清理「已完成」复诊
    # （第一百六十九轮 [7]）
    st = _store(tmp_path, "s169d")
    try:
        st._now = lambda: T
        st.import_data(_followup_backup(status="cancelled"))
        reminders = st._conn.execute(
            "SELECT id FROM reminders"
        ).fetchall()
        visit = st._conn.execute(
            "SELECT followup_appointment_id, followup_reminder_id"
            " FROM visit_records"
        ).fetchone()
        assert len(reminders) == 1
        assert int(visit["followup_appointment_id"]) == 0
        assert int(visit["followup_reminder_id"]) > 0
    finally:
        st.close()


def test_half_linked_keeps_rescheduled_reminder(tmp_path):
    st = _store(tmp_path, "s169e")
    try:
        st._now = lambda: T
        backup = _followup_backup(
            followup="2027-01-15", reminder_note="复诊 2027-01-15"
        )
        st.import_data(backup)
        reminders = st._conn.execute(
            "SELECT id, due_at FROM reminders"
        ).fetchall()
        assert len(reminders) == 1
    finally:
        st.close()


# ------------------------------------------------------------ [8]
def test_web_overflow_removal_respects_owner():
    source = (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "function draftOverflowOwnedBySession(ownerValue)" in source
    assert "function draftOverflowOwnedByCurrentSession()" in source
    # 第196轮 [15]：页面加载后从未展示过的溢出尾部（draftOverflowHidden）
    # 不能因清空输入被静默删除，仅 else 分支移除
    assert (
        "if (draftOverflowOwnedBySession(ownerSnapshot)) {\n"
        "          if (draftOverflowHidden) {\n"
    ) in source
    assert (
        "          } else {\n"
        "            safeSessionRemove(DRAFT_OVERFLOW_KEY);\n"
        "          }\n"
        "        }"
    ) in source
    # 会话作用域守卫见第一百七十轮 [10]
    assert source.count(
        "draftOverflowAbandonedHere() "
        "&& draftOverflowOwnedByCurrentSession()"
    ) == 3


# ------------------------------------------------------------ [9]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了快25天了，今天摔到头了",
        "华法林停了将近30天了，今天摔到头了",
        "华法林停了差不多40天了，今天摔到头了",
    ],
)
def test_arabic_long_stop_with_kuai(text):
    assert _red(text)["level"] == "none", text


def test_arabic_recent_boundary_kept():
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停药快十五天了，今天头撞到门框"
    )
    assert check_medication_safety(
        "华法林停了快25天了。能吃布洛芬吗"
    ).get("level") == "none"
    assert check_medication_safety(
        "华法林停了快15天了。能吃布洛芬吗"
    ).get("level") == "warning"


# ------------------------------------------------------------ [10][13]
def test_info_target_does_not_hide_glucose_warning(client_and_store):
    client, _store = client_and_store
    client.post("/api/profiles", json={"name": "妈妈", "context": {}})
    client.put("/api/metric-targets", json={
        "profile": "妈妈", "metric": "bp", "value1": 130, "value2": 80,
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "bp", "value1": 145, "value2": 95,
        "measured_at": f"{_day(-2)}T08:00",
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "bp", "value1": 120, "value2": 78,
        "measured_at": f"{_day(0)}T08:00",
    })
    for off in (-3, -2, -1):
        client.post("/api/metrics", json={
            "profile": "妈妈", "metric": "glucose", "value1": 8.2,
            "context": "fasting", "measured_at": f"{_day(off)}T07:00",
        })
    attention = _attention(client, "妈妈")
    assert attention["level"] == "warning"
    assert "血糖" in attention["label"]


# ------------------------------------------------------------ [11]
def test_identical_duplicate_key_reminder_rows_all_imported(tmp_path):
    st = _store(tmp_path, "s169f")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        row = _base(id=1, title="吃药", note="n0", due_at="2026-12-20",
                    session_id="", advance_days=0, repeat_days=0,
                    repeat_until="", medication_id=0, vaccination_id=0,
                    appointment_id=0, done=0)
        backup = {"reminders": [copy.deepcopy(row) for _ in range(3)]}
        st.import_data(copy.deepcopy(backup))
        first = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
        ).fetchone()[0]
        st.import_data(copy.deepcopy(backup))
        again = st._conn.execute(
            "SELECT COUNT(*) AS n FROM reminders"
        ).fetchone()[0]
        assert first == 3
        assert again == 3
    finally:
        st.close()


# ------------------------------------------------------------ [12]
def _adopt_backup(own_pending=False):
    reminders = [_base(
        id=40, title="复诊：高血压", due_at="2026-12-20", session_id="",
        note="复诊 2026-12-20", advance_days=0, repeat_days=0,
        repeat_until="", medication_id=0, vaccination_id=0,
        appointment_id=0, done=0,
    )]
    if own_pending:
        reminders.append(_base(
            id=41, title="就诊：复诊：高血压", due_at="2026-12-19",
            session_id="", note="复核", advance_days=0, repeat_days=0,
            repeat_until="", medication_id=0, vaccination_id=0,
            appointment_id=1, done=0,
        ))
    return {
        "visit_records": [_base(
            id=10, visit_date="2026-12-01", diagnosis="高血压",
            department="", doctor="", facility="", advice="",
            prescription="", next_followup_date="2026-12-20",
            followup_appointment_id=1, followup_reminder_id=40, note="",
        )],
        "appointments": [_base(
            id=1, title="复诊：高血压", department="", doctor="",
            location="", scheduled_at="2026-12-20T09:00",
            status="upcoming", note="由就诊记录 #10 自动创建",
            owner_visit_id=10,
        )],
        "reminders": reminders,
    }


def test_adopt_detached_reminder_when_visit_linked(tmp_path):
    st = _store(tmp_path, "s169g")
    try:
        st._now = lambda: T
        st.import_data(_adopt_backup())
        appt = st.list_appointments()[0]
        adopted = st.adopt_detached_followup_reminder(
            int(appt["id"]), "妈妈", "就诊：复诊：高血压",
            "2026-12-19", "x",
        )
        rows = st._conn.execute(
            "SELECT id, appointment_id FROM reminders"
        ).fetchall()
        assert adopted is not None
        assert len(rows) == 1
        assert int(rows[0]["appointment_id"]) == int(appt["id"])
    finally:
        st.close()


def test_adopt_merges_duplicate_detached_pending(tmp_path):
    st = _store(tmp_path, "s169h")
    try:
        st._now = lambda: T
        st.import_data(_adopt_backup(own_pending=True))
        appt = st.list_appointments()[0]
        adopted = st.adopt_detached_followup_reminder(
            int(appt["id"]), "妈妈", "就诊：复诊：高血压",
            "2026-12-19", "x",
        )
        rows = st._conn.execute(
            "SELECT id, appointment_id FROM reminders ORDER BY id"
        ).fetchall()
        visit = st._conn.execute(
            "SELECT followup_reminder_id FROM visit_records"
        ).fetchone()
        assert adopted is None
        assert len(rows) == 1
        assert int(rows[0]["appointment_id"]) == int(appt["id"])
        assert int(visit["followup_reminder_id"]) == 0
    finally:
        st.close()


# ------------------------------------------------------------ [14]
def test_cross_metric_single_over_stays_info(client_and_store):
    client, _store = client_and_store
    client.post("/api/profiles", json={"name": "妈妈", "context": {}})
    client.put("/api/metric-targets", json={
        "profile": "妈妈", "metric": "bp", "value1": 140, "value2": 90,
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "bp", "value1": 145, "value2": 95,
        "measured_at": f"{_day(-2)}T08:00",
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "bp", "value1": 130, "value2": 85,
        "measured_at": f"{_day(0)}T08:00",
    })
    client.put("/api/metric-targets", json={
        "profile": "妈妈", "metric": "weight", "value1": 70,
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "weight", "value1": 71.5,
        "measured_at": f"{_day(-2)}T08:00",
    })
    client.post("/api/metrics", json={
        "profile": "妈妈", "metric": "weight", "value1": 69.5,
        "measured_at": f"{_day(0)}T08:00",
    })
    attention = _attention(client, "妈妈")
    assert attention["level"] == "info"


# ------------------------------------------------------------ [15]
def test_fasting_average_uses_unrounded_values(client_and_store):
    client, _store = client_and_store
    client.post("/api/profiles", json={"name": "妈妈", "context": {}})
    for off, value in ((-3, 6.99), (-2, 7.0), (-1, 7.0)):
        client.post("/api/metrics", json={
            "profile": "妈妈", "metric": "glucose", "value1": value,
            "context": "fasting", "measured_at": f"{_day(off)}T07:00",
        })
    assert "metric_glucose_fasting" not in _insight_keys(client, "妈妈")
    assert "metric_glucose_fasting" not in _insight_keys(client)
    attention = _attention(client, "妈妈")
    assert "血糖" not in (attention.get("label") or "")


def test_fasting_average_control_still_alerts(client_and_store):
    client, _store = client_and_store
    client.post("/api/profiles", json={"name": "妈妈", "context": {}})
    for off, value in ((-3, 7.02), (-2, 7.0), (-1, 7.0)):
        client.post("/api/metrics", json={
            "profile": "妈妈", "metric": "glucose", "value1": value,
            "context": "fasting", "measured_at": f"{_day(off)}T07:00",
        })
    assert "metric_glucose_fasting" in _insight_keys(client, "妈妈")


def test_postprandial_rounding_boundary_no_alert(client_and_store):
    client, _store = client_and_store
    client.post("/api/profiles", json={"name": "妈妈", "context": {}})
    for off, value in ((-3, 11.09), (-2, 11.09), (-1, 11.11)):
        client.post("/api/metrics", json={
            "profile": "妈妈", "metric": "glucose", "value1": value,
            "context": "postprandial", "measured_at": f"{_day(off)}T13:00",
        })
    assert "metric_glucose_postprandial" not in _insight_keys(
        client, "妈妈"
    )


# ------------------------------------------------------------ [16]
@pytest.mark.parametrize(
    "code",
    [0x200B, 0x2061, 0x2063, 0x202A, 0x2066, 0xFE0F, 0x3164, 0x2800,
     0x180B, 0x115F, 0x1160, 0xFFA0, 0xE0041, 0xE0100, 0x034F, 0x061C,
     0xFFF9, 0x1BCA0, 0x2065],
)
def test_risk_text_category_invisible_charset(code):
    assert api_server.parse_risk_level(
        "超声提示低危" + chr(code) + "结节，定期随访即可。"
    ) == "", hex(code)
