# -*- coding: utf-8 -*-
"""第一百九十二轮审查修复的回归测试。"""
import copy
import csv
import io
import threading
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import api_server
import memory
from core.medication_safety import check_medication_safety
from core.triage import detect_red_flags, patient_complaint_text
from memory.session_store import SessionStore

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx=None):
    result = check_medication_safety(text, ctx or {})
    return [a.get("title") for a in result.get("alerts") or []]


def _store(tmp_path, tag="s"):
    return SessionStore(str(tmp_path / f"{tag}.db"))


def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("MEDIX_RATE_LIMIT", raising=False)
    store = SessionStore(str(tmp_path / "round192.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "剖腹产手术后出血",
        "产后手术切口出血",
        "产后手术伤口出血",
        "孕38周，剖宫产手术后出血",
        "产后玩手机后出血",
        "产后下床腿软后出血",
    ],
)
def test_obstetric_surgery_bleeding_not_limb_site(text):
    # 第192轮 [1]：手术/手机/腿软不能被当成肢体出血部位，产科术后出血
    # 仍按孕产期出血急症处理
    assert "孕产期出血" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "产后手臂出血",
        "产后切菜切到手",
        "产后手指割破",
        "产后打针处出血",
        "产后手被刀划伤",
    ],
)
def test_pregnancy_limb_injury_still_not_obstetric(text):
    assert "孕产期出血" not in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、胸痛、大汗淋漓",
        "无发热、胸痛，大汗淋漓",
        "无发热、咳嗽、胸痛，放射到左肩",
        "无发热、咳嗽、胸痛，持续两小时",
        "无发热、咳嗽、胸痛，加重",
        "无发热、胸痛、冷汗",
        "无发热、胸痛、晕倒",
        "无发热、咳嗽、胸痛加重",
    ],
)
def test_enum_negation_trailing_positive_modifier(text):
    # 第192轮 [2]：顿号/逗号后的阳性修饰不能被枚举否定吞掉
    assert "胸痛" in _matches(text), (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    ["无发热、咳嗽、胸痛", "无发热、咳嗽及胸痛"],
)
def test_plain_enum_negation_kept(text):
    assert _matches(text) == [], (text, _matches(text))


# ---------------------------------------------------------------- [3]
def test_same_profile_twin_deleted_other_edited_reimport(tmp_path):
    # 第192轮 [3]：同档案同秒孪生删一条、编辑另一条后重导，已编辑存活行
    # 按来源侧车认领，不再补插编辑前旧副本
    src = _store(tmp_path, "r192_3s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_appointment(
            "A", "抽血", "内科", "张", "",
            "2026-06-09T10:00", "cancelled", "n1",
        )
        src.add_appointment(
            "A", "抽血", "内科", "张", "",
            "2026-06-10T11:00", "completed", "n2",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r192_3t")
    try:
        tgt._now = lambda: "2026-01-02T08:00:00"
        tgt.add_appointment("Z", "占位", scheduled_at="2026-05-01T09:00")
        assert tgt.import_data(copy.deepcopy(payload))["appointments"] == 2
        rows = tgt._conn.execute(
            "SELECT id, scheduled_at FROM appointments ORDER BY id"
        ).fetchall()
        raw1_id = next(
            int(r["id"]) for r in rows
            if str(r["scheduled_at"]).startswith("2026-06-09")
        )
        raw2_id = next(
            int(r["id"]) for r in rows
            if str(r["scheduled_at"]).startswith("2026-06-10")
        )
        assert tgt.delete_appointment(raw2_id) is True
        tgt._now = lambda: "2026-01-03T08:00:00"
        assert tgt.update_appointment_partial(
            raw1_id, title="复诊"
        ) is not None
        result = tgt.import_data(copy.deepcopy(payload))
        assert result["appointments"] == 1, result
        rows = [
            (str(r["title"]), str(r["scheduled_at"])[:10])
            for r in tgt._conn.execute(
                "SELECT title, scheduled_at FROM appointments ORDER BY id"
            ).fetchall()
        ]
        assert ("复诊", "2026-06-09") in rows, rows
        assert ("抽血", "2026-06-10") in rows, rows
        assert rows.count(("抽血", "2026-06-09")) == 0, rows
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["appointments"] in (0, None), again
    finally:
        tgt.close()


# ---------------------------------------------------------------- [4]
def test_new_session_failure_registers_restored_inflight():
    # 第192轮 [4]：手动新建会诊失败后登记恢复来源，替换草稿时输入
    # 监听器才能清理无归属在途记录
    source = _app_js()
    assert "function noteInflightRestored(question) {" in source
    start = source.index("function noteInflightRestored(question) {")
    body = source[start:start + 900]
    # 复核 [7]：无归属记录登记 owner 为空串
    assert "inflightRestoredOwnerSession = '';" in body
    # 复核 [8]：备份槽恢复来源保留原文，不被新提交文本覆盖
    assert "if (inflightRestoredKeyName === INFLIGHT_QUESTION_OTHER_KEY)" in body
    assert "return;" in body
    for anchor in (
        "if (createdSessionOk === false) {",
        "if (!launchedNewSession) {",
    ):
        idx = source.index(anchor)
        block = source[idx:idx + 700]
        assert "noteInflightRestored(question);" in block, (anchor, block)


# ---------------------------------------------------------------- [5]
def test_explicit_empty_profile_hides_deleted_profile_history(
    client_and_store,
):
    # 第192轮 [5]：显式 profile="" 下列表/CSV/行内用量不泄露删档前
    # 标题、高危分级、消息数与 Token
    client, store = client_and_store
    store.save_profile("妈妈", {"age": "50"})
    store._now = lambda: "2026-06-01T08:00:00"
    store.save_exchange(
        "s1", "妈妈私密胸痛", "风险等级：高危。建议立即就医。",
        metadata={"usage": {"total_tokens": 1000}}, profile="妈妈",
    )
    assert store.delete_profile("妈妈") is True
    store._now = lambda: "2026-06-02T08:00:00"
    store.save_exchange(
        "s1", "今天还有点不舒服", "多休息，注意观察。",
        metadata={"usage": {"total_tokens": 10}}, profile="",
    )
    body = client.get("/api/sessions?profile=").json()
    item = next(s for s in body["sessions"] if s["id"] == "s1")
    assert "妈妈私密胸痛" not in str(item.get("title") or ""), item
    assert int(item.get("message_count") or 0) == 2, item
    assert "高危" not in str(item.get("risk_text") or ""), item
    assert int(item.get("risk") or 0) == 0, item
    assert int(
        (item.get("usage") or {}).get("total_tokens") or 0
    ) == 10, item
    csv_text = client.get("/api/sessions/export.csv?profile=").text
    assert "妈妈私密胸痛" not in csv_text
    assert "今天还有点不舒服" in csv_text


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "去年吃过华法林，现在能吃布洛芬吗",
        "上个月吃过华法林，现在能吃布洛芬吗",
        "前年吃过华法林，现在能吃布洛芬吗",
        "华法林去年吃过，现在能吃布洛芬吗",
        "I took warfarin last year, can I take ibuprofen?",
        "I took my last warfarin a year ago, can I take ibuprofen?",
        "I never took warfarin, can I take ibuprofen?",
        "I have never taken warfarin, can I take ibuprofen?",
        "I'm not on warfarin, can I take ibuprofen?",
        "I am not taking warfarin, can I take ibuprofen?",
    ],
)
def test_past_or_negated_medication_not_current(text):
    # 第192轮 [6]：去年/上个月/last year/never took/not on 不再按当前用药
    assert "华法林与非甾体抗炎药" not in _alerts(text), (text, _alerts(text))


@pytest.mark.parametrize(
    "text",
    [
        "上个月开始吃华法林，现在能吃布洛芬吗",
        "去年一直吃华法林，现在能吃布洛芬吗",
        "I took warfarin this morning, can I take ibuprofen?",
        "华法林和布洛芬能跟老干妈一起吃吗",
    ],
)
def test_current_medication_controls_kept(text):
    assert "华法林与非甾体抗炎药" in _alerts(text), (text, _alerts(text))


@pytest.mark.parametrize(
    "text",
    [
        "去年吃过华法林，今天头撞到门框",
        "上个月吃过华法林，今天头撞到门框",
    ],
)
def test_past_anticoagulant_not_head_trauma_emergency(text):
    assert "抗凝治疗期间头部外伤" not in _matches(text), _matches(text)


def test_current_anticoagulant_head_trauma_still_emergency():
    assert "抗凝治疗期间头部外伤" in _matches(
        "去年开始吃华法林，今天头撞到门框"
    )


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "我吃华法林，今天撞到头？没有啊",
        "我吃华法林，今天撞到头，没有啊",
        "我吃华法林，今天磕到头了吗？没有",
    ],
)
def test_head_trauma_cross_clause_negation_answer(text):
    # 第192轮 [7]：问句后的纯否定答句不再报抗凝头外伤急症
    assert "抗凝治疗期间头部外伤" not in _matches(
        text, {"medications": "华法林"}
    ), _matches(text, {"medications": "华法林"})


def test_head_trauma_positive_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "我吃华法林，今天撞到头了", {"medications": "华法林"}
    )


# ---------------------------------------------------------------- [8]
@pytest.mark.parametrize(
    "text",
    [
        "帮我科普一下咯血",
        "科普一下脑出血",
        "我想了解一下胸痛",
        "问一下胸痛",
        "什么会引起胸痛",
        "什么会导致咯血",
        "为什么会胸痛",
        "为什么胸口疼",
        "啥原因引起的胸痛",
        "何种原因导致胸痛",
    ],
)
def test_science_question_not_complaint(text):
    # 第192轮 [8]：科普/定义问句不再被当作患者主诉触发急症
    assert _matches(text) == [], (text, _matches(text))


@pytest.mark.parametrize(
    "text",
    [
        "了解一下胸痛两天了",
        "了解一下我爸胸痛",
        "问一下胸痛怎么处理",
    ],
)
def test_educational_prefix_real_complaint_kept(text):
    assert _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- [9]
def test_soft_branch_origin_owned_restore_idempotent(tmp_path):
    # 第192轮 [9]：soft 条件不满足时按来源侧车认领已改挂+编辑存活行，
    # 重复恢复幂等
    src = _store(tmp_path, "r192_9s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_appointment(
            "A", "抽血", "外科", "李", "",
            "2026-06-10T11:00", "upcoming", "n1",
        )
        src.add_appointment(
            "B", "抽血", "内科", "张", "",
            "2026-06-09T10:00", "upcoming", "n1",
        )
        src.add_appointment(
            "A", "抽血", "内科", "张", "",
            "2026-06-09T10:00", "completed", "n2",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r192_9t")
    try:
        tgt._now = lambda: "2026-01-02T08:00:00"
        tgt.add_appointment("Z", "占位", scheduled_at="2026-05-01T09:00")
        assert tgt.import_data(copy.deepcopy(payload))["appointments"] == 3
        rows = tgt._conn.execute(
            "SELECT id, profile, title, scheduled_at FROM appointments"
            " ORDER BY id"
        ).fetchall()
        raw1_id = next(
            int(r["id"]) for r in rows
            if str(r["profile"]) == "A" and str(r["title"]) == "抽血"
            and str(r["scheduled_at"]).startswith("2026-06-10")
        )
        raw3_id = next(
            int(r["id"]) for r in rows
            if str(r["profile"]) == "A"
            and str(r["scheduled_at"]).startswith("2026-06-09")
            and str(r["id"]) != raw1_id
        )
        assert tgt.delete_appointment(raw1_id) is True
        tgt._now = lambda: "2026-01-03T08:00:00"
        assert tgt.update_appointment_partial(
            raw3_id, profile="B", title="复诊",
            status="completed", note="n3",
        ) is not None
        first = tgt.import_data(copy.deepcopy(payload))
        assert first["appointments"] == 1, first
        second = tgt.import_data(copy.deepcopy(payload))
        assert second["appointments"] in (0, None), second
        total = tgt._conn.execute(
            "SELECT COUNT(*) AS c FROM appointments"
        ).fetchone()["c"]
        assert int(total) == 4, total
    finally:
        tgt.close()


# ---------------------------------------------------------------- [10]
def test_primary_key_collision_claims_own_survivor(tmp_path):
    # 第192轮 [10]：主键撞号检查计入本轮兄弟行自己认领的存活行
    src = _store(tmp_path, "r192_10s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        for freq, note in (("每日", "n1"), ("隔日", "n2")):
            src.add_medication(
                "B", "阿司匹林", "10mg", freq, note=note,
                active=False, started_at="2025-06-01",
                stopped_at="2026-01-01", stop_reason="停用",
            )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r192_10t")
    try:
        tgt._now = lambda: "2026-01-02T08:00:00"
        tgt.add_medication("Z", "占位", "5mg", "每日")
        assert tgt.import_data(copy.deepcopy(payload))["medications"] == 2
        rows = tgt._conn.execute(
            "SELECT id, frequency FROM medications ORDER BY id"
        ).fetchall()
        raw1_id = next(
            int(r["id"]) for r in rows if str(r["frequency"]) == "每日"
        )
        tgt._now = lambda: "2026-01-03T08:00:00"
        assert tgt.update_medication(
            raw1_id, frequency="隔日"
        ) is not None
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["medications"] in (0, None), again
        total = tgt._conn.execute(
            "SELECT COUNT(*) AS c FROM medications"
        ).fetchone()["c"]
        assert int(total) == 3, total
    finally:
        tgt.close()


# ---------------------------------------------------------------- [11]
def test_import_completed_appointment_before_visit_not_relinked(tmp_path):
    # 第192轮 [11]：早于就诊日期的已完成预约导入时不重新挂回就诊，
    # 逾期复诊提示不会被永久抑制
    today = date.today()
    d_visit = str(today - timedelta(days=2))
    d_next = str(today - timedelta(days=1))
    d_appt = str(today - timedelta(days=3))
    src = _store(tmp_path, "r192_11s")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        visit = src.add_visit_record(
            "妈妈", visit_date=d_visit, next_followup_date=d_next
        )
        appt = src.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=d_appt + "T09:00",
            status="completed", owner_visit_id=visit["id"],
            note=f"由就诊记录 #{visit['id']} 自动创建",
        )
        src._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?"
            " WHERE id = ?",
            (appt["id"], visit["id"]),
        )
        src._conn.commit()
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r192_11t")
    try:
        tgt._now = lambda: "2026-01-02T08:00:00"
        tgt.import_data(copy.deepcopy(payload))
        visit_row = tgt._conn.execute(
            "SELECT followup_appointment_id, followup_reminder_id"
            " FROM visit_records"
        ).fetchone()
        assert int(visit_row["followup_appointment_id"] or 0) == 0
        v = tgt.get_visit_record(1)
        assert not v.get("followup_scheduled"), v
    finally:
        tgt.close()


# ---------------------------------------------------------------- [12]
def test_detached_followup_methods_hold_store_lock(tmp_path):
    # 第192轮 [12]：公开写方法必须持 store._lock，串行化共享连接
    st = _store(tmp_path, "r192_12")
    try:
        st.save_profile("P", {})
        outcome = {}

        def _run_adopt():
            try:
                outcome["adopt"] = st.adopt_detached_followup_reminder(1)
            except Exception as exc:  # pragma: no cover
                outcome["adopt_err"] = exc

        def _run_retarget():
            try:
                st.retarget_visit_followup_reminder(1, 2)
                outcome["retarget"] = "done"
            except Exception as exc:  # pragma: no cover
                outcome["retarget_err"] = exc

        st._lock.acquire()
        try:
            t1 = threading.Thread(target=_run_adopt)
            t2 = threading.Thread(target=_run_retarget)
            t1.start()
            t2.start()
            t1.join(0.4)
            t2.join(0.4)
            assert t1.is_alive(), "adopt 未等待 store._lock"
            assert t2.is_alive(), "retarget 未等待 store._lock"
        finally:
            st._lock.release()
        t1.join(5)
        t2.join(5)
        assert "adopt_err" not in outcome, outcome
        assert "retarget_err" not in outcome, outcome
        assert not t1.is_alive() and not t2.is_alive()
    finally:
        st.close()


# ---------------------------------------------------------------- [13]
def test_schedule_followup_respects_marker_owned_appointment(tmp_path):
    # 第192轮 [13]：owner_visit_id=0 的标记型预约归属另一条就诊时，
    # 非归属就诊点击「安排复诊」不能抢占并释放其链接
    st = _store(tmp_path, "r192_13")
    try:
        tomorrow = str(date.today() + timedelta(days=1))
        st.save_profile("妈妈", {})
        v1 = st.add_visit_record(
            "妈妈", visit_date=str(date.today() - timedelta(days=1)),
            next_followup_date=tomorrow, diagnosis="高血压",
        )
        v2 = st.add_visit_record(
            "妈妈", visit_date=str(date.today() - timedelta(days=1)),
            next_followup_date=tomorrow, diagnosis="糖尿病",
        )
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at=tomorrow + "T09:00",
            status="upcoming", owner_visit_id=0,
            note=f"由就诊记录 #{v1['id']} 自动创建",
        )
        rem = st.add_reminder(
            "复诊：高血压", tomorrow, profile="妈妈",
            appointment_id=appt["id"],
        )
        assert st.set_visit_followup_links(
            v1["id"], appt["id"], rem["id"]
        ) is True
        st._conn.execute(
            "UPDATE visit_records SET followup_appointment_id = ?"
            " WHERE id = ?",
            (appt["id"], v2["id"]),
        )
        st._conn.commit()
        api_server._schedule_followup_sync(st, v2["id"])
        a = st.get_appointment(appt["id"])
        assert int(a.get("owner_visit_id") or 0) != int(v2["id"]), a
        v1_row = st.get_visit_record(v1["id"])
        assert int(v1_row.get("followup_appointment_id") or 0) == int(
            appt["id"]
        ), v1_row
        assert int(v1_row.get("followup_reminder_id") or 0) == int(
            rem["id"]
        ), v1_row
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_family_overview_old_latest_critical_labeled_180_days(
    client_and_store,
):
    # 第192轮 [14]：30 天窗口外的最新危急读数带日期并标注近 180 天
    client, store = client_and_store
    today = date.today()
    d60 = str(today - timedelta(days=60))
    store.save_profile("妈妈", {"age": "62"})
    store.add_metric("妈妈", "bp", 190, 130, measured_at=d60 + "T09:00")
    store.add_metric(
        "妈妈", "weight", 60, measured_at=str(today) + "T09:00"
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("level") == "danger", attention
    assert attention.get("label", "").startswith("近 180 天"), attention
    assert "危急值" in attention.get("label", ""), attention
    assert "（" in attention.get("detail", ""), attention
    assert attention.get("window_days") == 180
    assert attention.get("in_period") is False


# ---------------------------------------------------------------- [15]
def test_family_overview_mixed_over_target_marks_30_days(
    client_and_store,
):
    # 第192轮 [15]：部分未达标读数来自 days 窗口外时整条告警标注窗口
    client, store = client_and_store
    today = date.today()
    d10 = str(today - timedelta(days=10))
    store.save_profile("妈妈", {"age": "62"})
    store.set_metric_target("妈妈", "weight", 60)
    store.set_metric_target("妈妈", "bp", 120, 80)
    store.add_metric("妈妈", "weight", 70, measured_at=d10 + "T09:00")
    store.add_metric(
        "妈妈", "bp", 150, 95, measured_at=str(today) + "T09:00"
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert "指标未达标" in attention.get("label", ""), attention
    assert attention.get("window_days") == 30
    assert attention.get("in_period") is False


# ---------------------------------------------------------------- [16]
def test_family_overview_bp_old_peak_marks_30_days(client_and_store):
    # 第192轮 [16]：窗口内触线但详情峰值来自窗口外时同样标注近 30 天
    client, store = client_and_store
    today = date.today()
    d10 = str(today - timedelta(days=10))
    store.save_profile("妈妈", {"age": "62"})
    store.add_metric("妈妈", "bp", 145, 95, measured_at=d10 + "T09:00")
    store.add_metric(
        "妈妈", "bp", 150, 85, measured_at=str(today) + "T09:00"
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert "血压偏高" in attention.get("label", ""), attention
    assert attention.get("in_period") is False


def test_family_overview_glucose_old_group_marks_30_days(
    client_and_store,
):
    # 第192轮 [16]：旧空腹均值胜出而窗口内无空腹读数时标注近 30 天
    client, store = client_and_store
    today = date.today()
    d10 = str(today - timedelta(days=10))
    store.save_profile("爸爸", {"age": "66"})
    store.add_metric(
        "爸爸", "glucose", 7.5, context="fasting",
        measured_at=d10 + "T07:00",
    )
    store.add_metric(
        "爸爸", "glucose", 12.0, context="postprandial",
        measured_at=str(today) + "T13:00",
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    dad = next(p for p in overview["profiles"] if p["name"] == "爸爸")
    attention = dad.get("attention") or {}
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert "血糖偏高" in attention.get("label", ""), attention


# ---------------------------------------------------------------- [17]
def test_deep_link_memory_fallback_keeps_pending_reset_context():
    # 第192轮 [17]：待重置保留分支不再按短期记忆回退清空上下文与哨兵
    source = _app_js()
    start = source.index("if (deepLinkMemoryFallback) {")
    block = source[start:start + 700]
    inner = block.index("if (!pendingReset) {")
    cleared = block.index("markContextCleared();")
    sentinel = block.index("clearDeepLinkUnassignedDraft();")
    assert inner < cleared < sentinel, block
    # 两个清理调用必须都在 !pendingReset 内层块里（缩进在 if 之内）
    assert block[inner:cleared].count("{") >= 1, block


# ---------------------------------------------------------------- [18]
@pytest.mark.parametrize(
    "text",
    [
        "华法林和布洛芬能跟老干妈一起吃吗",
        "华法林和布洛芬能跟老干妈辣椒酱一起吃吗",
    ],
)
def test_medication_laoganma_false_friend_keeps_interaction(text):
    # 第192轮 [18]：老干妈等食品品牌不是家属主语
    assert "华法林与非甾体抗炎药" in _alerts(text), (text, _alerts(text))


# ---------------------------------------------------------------- [19]
@pytest.mark.parametrize(
    "text",
    [
        "我爸突然说话不流利",
        "突然讲话不流利",
        "吐字不清",
        "我爸说话不太流利",
        "我妈妈吐字不清楚",
    ],
)
def test_stroke_speech_variants_fluent_and_diction(text):
    # 第192轮 [19]：说话不流利/吐字不清按言语不清急症处理
    assert "言语不清" in _matches(text), (text, _matches(text))


def test_foreign_language_fluency_not_stroke():
    assert _matches("英语说得不流利") == []


# ---------------------------------------------------------------- [20]
def test_reschedule_syncs_detached_followup_reminder_texts(tmp_path):
    # 第192轮 [20]：改标题/科室/医生/日期时脱钩复诊提醒同步自动文案
    st = _store(tmp_path, "r192_20")
    try:
        today = date.today()
        d1 = str(today + timedelta(days=10))
        d2 = str(today + timedelta(days=15))
        st._now = lambda: "2026-01-01T08:00:00"
        st.save_profile("妈妈", {})
        appt = st.add_appointment(
            "妈妈", "复诊：高血压", department="内科", doctor="张医生",
            scheduled_at=d1 + "T09:00", status="upcoming",
        )
        visit = st.add_visit_record(
            "妈妈", visit_date=str(today - timedelta(days=1)),
            diagnosis="高血压", next_followup_date=d1,
        )
        rem = st.add_reminder(
            "复诊：高血压", d1, note=f"复诊 {d1} 内科 张医生",
            profile="妈妈", appointment_id=0,
        )
        assert st.set_visit_followup_links(
            visit["id"], appt["id"], rem["id"]
        ) is True
        st._now = lambda: "2026-01-02T08:00:00"
        assert st.update_appointment_partial(
            appt["id"], title="复诊：糖尿病", department="外科",
            doctor="李医生", scheduled_at=d2 + "T09:00",
        ) is not None
        r = st.get_reminder(rem["id"])
        assert r["title"] == "复诊：糖尿病", r
        assert f"复诊 {d2}" in r["note"], r
        assert "外科" in r["note"] and "李医生" in r["note"], r
    finally:
        st.close()


# ---------------------------------------------------------------- [21]
def test_family_overview_old_high_risk_consult_labeled_30_days(
    client_and_store,
):
    # 第192轮 [21]：仅来自 8–30 天前的高危会诊在关注中标注近 30 天
    client, store = client_and_store
    past = (datetime.now() - timedelta(days=10)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    store._now = lambda: past
    store.save_profile("妈妈", {"age": "50"})
    store.save_exchange(
        "s-risk", "头痛", "风险等级：高危，请立即就医。", profile="妈妈"
    )
    store._now = lambda: datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("label", "").startswith("近 30 天"), attention
    assert "最近会诊提示高风险" in attention.get("label", ""), attention
    assert attention.get("window_days") == 30
    assert attention.get("in_period") is False


# ---------------------------------------------------------------- 复核 [1]
@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("什么也没做就突然出现胸痛", "胸痛"),
        ("什么都没吃就出现抽搐", "抽搐"),
        ("什么也没做就出现胸痛", "胸痛"),
    ],
)
def test_indefinite_pronoun_complaint_kept(text, label):
    # 第192轮复核 [1]：不定代词句式不是定义问句，急症主诉不能被吞
    assert label in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- 复核 [2]
@pytest.mark.parametrize(
    "text",
    [
        "I never forget to take warfarin, can I take ibuprofen?",
        "I never miss taking warfarin, can I take ibuprofen?",
        "I never fail to take warfarin, can I take ibuprofen?",
    ],
)
def test_never_adherence_phrase_still_current(text):
    # 第192轮复核 [2]：never forget/miss/fail to take 是依从用药
    assert "华法林与非甾体抗炎药" in _alerts(text), (text, _alerts(text))


# ---------------------------------------------------------------- 复核 [4]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、咳嗽、胸痛，腹泻两天",
        "无发热、咳嗽、胸痛，打了两次喷嚏",
        "无发热、胸痛，出汗多",
    ],
)
def test_enum_negation_other_clause_not_positive(text):
    # 第192轮复核 [4]：下一分句的其它症状病程不算胸痛阳性修饰
    assert "胸痛" not in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- 复核 [5]
@pytest.mark.parametrize(
    "text",
    [
        "产后手割伤出血",
        "产后手不小心划伤出血",
        "产后腿磕破出血",
        "产后手烫伤出血",
        "产后手划伤流血",
        "产后脚崴伤出血",
    ],
)
def test_pregnancy_limb_injury_short_gap_not_obstetric(text):
    # 第192轮复核 [5]：手割伤/腿磕破等真实四肢伤口不按孕产期出血
    assert "孕产期出血" not in _matches(text), (text, _matches(text))


# ---------------------------------------------------------------- 复核 [6]
def test_family_overview_backtracked_old_critical_marks_180_days(
    client_and_store,
):
    # 第192轮复核 [6]：180 天回溯扫描出的旧危急读数同样标注近 180 天
    client, store = client_and_store
    today = date.today()
    d60 = str(today - timedelta(days=60))
    d10 = str(today - timedelta(days=10))
    store.save_profile("妈妈", {"age": "62"})
    store.add_metric("妈妈", "bp", 190, 130, measured_at=d60 + "T09:00")
    store.add_metric(
        "妈妈", "bp", 120, 80, measured_at=str(today) + "T09:00"
    )
    store.add_metric("妈妈", "spo2", 85, measured_at=d10 + "T09:00")
    store.add_metric(
        "妈妈", "spo2", 98, measured_at=str(today) + "T09:00"
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("level") == "danger", attention
    assert attention.get("label", "").startswith("近 180 天"), attention
    assert "危急值" in attention.get("label", ""), attention
    assert attention.get("window_days") == 180
    assert attention.get("in_period") is False


def test_family_overview_mixed_old_and_recent_critical_marks_180_days(
    client_and_store,
):
    # 第192轮复核 [6]：新旧危急读数混合时也统一按近 180 天窗口标注
    client, store = client_and_store
    today = date.today()
    d60 = str(today - timedelta(days=60))
    d2 = str(today - timedelta(days=2))
    store.save_profile("妈妈", {"age": "62"})
    store.add_metric("妈妈", "bp", 190, 130, measured_at=d60 + "T09:00")
    store.add_metric(
        "妈妈", "glucose", 17.5, measured_at=d2 + "T09:00"
    )
    store.add_metric(
        "妈妈", "glucose", 5.6, measured_at=str(today) + "T09:00"
    )
    overview = client.get(
        "/api/family/overview", params={"days": 7}
    ).json()
    mom = next(p for p in overview["profiles"] if p["name"] == "妈妈")
    attention = mom.get("attention") or {}
    assert attention.get("label", "").startswith("近 180 天"), attention
    assert attention.get("window_days") == 180


def test_same_profile_med_twin_edit_only_no_old_copy(tmp_path):
    # 第192轮 [3]：无删除的纯编辑（同秒同药孪生改频次）重导幂等，
    # 不补插编辑前旧副本
    src = _store(tmp_path, "r192_3bs")
    try:
        src._now = lambda: "2026-01-01T08:00:00"
        src.add_medication(
            "B", "阿司匹林", "10mg", "每日", note="n1",
            started_at="2025-06-01",
        )
        src.add_medication(
            "B", "阿司匹林", "10mg", "隔日", note="n2",
            started_at="2025-06-01",
        )
        payload = src.export_data()
    finally:
        src.close()
    tgt = _store(tmp_path, "r192_3bt")
    try:
        tgt._now = lambda: "2026-01-02T08:00:00"
        tgt.add_medication("Z", "占位", "5mg", "每日")
        assert tgt.import_data(copy.deepcopy(payload))["medications"] == 2
        rows = tgt._conn.execute(
            "SELECT id, frequency FROM medications ORDER BY id"
        ).fetchall()
        raw1_id = next(
            int(r["id"]) for r in rows
            if str(r["frequency"]) == "每日" and int(r["id"]) != 1
        )
        tgt._now = lambda: "2026-01-03T08:00:00"
        assert tgt.update_medication(raw1_id, frequency="隔日") is not None
        again = tgt.import_data(copy.deepcopy(payload))
        assert again["medications"] in (0, None), again
        rows = tgt._conn.execute(
            "SELECT id, frequency, note FROM medications ORDER BY id"
        ).fetchall()
        assert len(rows) == 3, [tuple(r) for r in rows]
        assert not any(
            str(r["frequency"]) == "每日" and int(r["id"]) != 1
            for r in rows
        ), [tuple(r) for r in rows]
    finally:
        tgt.close()

