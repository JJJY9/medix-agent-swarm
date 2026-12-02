# -*- coding: utf-8 -*-
"""第一百五十二轮审查修复的回归测试。"""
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


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text",
    [
        "无发热、昨夜胸痛",
        "无发热、今晨胸痛",
        "无发热、凌晨胸痛",
        "无发热、前几天胸痛",
        "无发热、这段时间胸痛",
        "无发热、傍晚胸痛",
        "无发热、每天胸痛",
    ],
)
def test_enum_negation_time_words(text):
    # 枚举否定的时间词表补全（第一百五十二轮 [1]）
    assert "胸痛" in _matches(text), text


def test_enum_negation_time_fever():
    assert "3 个月以下婴儿发热" in _matches(
        "无发热、今晨发烧了", {"age": "2个月"}
    )
    assert "咯血" in _matches("无咳嗽、今晨咯血")


def test_enum_negation_plain_still_negated():
    assert _red("无发热、咳嗽、胸痛")["level"] == "none"


# ---------------------------------------------------------------- [2]
def test_quote_continuation_speech_symptom():
    # 「说话不清」是卒中红旗，不是引述谓词（第一百五十二轮 [2]）
    assert "言语不清" in _matches(
        "看了篇文章，说脑梗要警惕，说话不清了"
    )
    assert "言语不清" in _matches(
        "刷到一个视频，说脑梗前兆要警惕，说话不清了"
    )


def test_quote_continuation_science_still_dropped():
    assert _red("看了篇文章，说胸痛要警惕")["level"] == "none"


# ---------------------------------------------------------------- [3]
def test_reminder_drift_twin_reimport_keeps_owner(tmp_path):
    # 主键漂移+预置行时同秒孪生重导由行级来源确定归属
    # （第一百五十二轮 [3][11]）
    src = _store(tmp_path, "src3")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("买药", "2026-12-04", note="n0", profile="妈妈")
        src.add_reminder("喝水", "2026-12-03", note="n1", profile="妈妈")
        src.add_reminder("喝水", "2026-12-03", note="n2", profile="妈妈")
        src.delete_reminder(1)
        backup = src.export_data()
    finally:
        src.close()
    dst = _store(tmp_path, "dst3")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        assert dst.import_data(copy.deepcopy(backup))["reminders"] == 2
        rows = [
            (int(r["id"]), str(r["note"]))
            for r in dst._conn.execute(
                "SELECT id, note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        n1 = next(r for r in rows if r[1] == "n1")
        n2 = next(r for r in rows if r[1] == "n2")
        dst._now = lambda: T2
        dst.delete_reminder(n1[0])
        dst.update_reminder(n2[0], note="brandnew", advance_days=3)
        assert dst.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = [
            str(r["note"])
            for r in dst._conn.execute(
                "SELECT note FROM reminders ORDER BY id"
            ).fetchall()
        ]
        assert "n1" in notes, notes
        assert "brandnew" in notes, notes
        assert dst.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        dst.close()


# ---------------------------------------------------------------- [4]
@pytest.mark.parametrize(
    "text",
    [
        "无咳嗽、我今天抽搐了",
        "无咳嗽、从今天开始抽搐了",
        "无咳嗽、一大早抽搐了",
        "无咳嗽、过了一会儿抽搐了",
        "无咳嗽、宝宝今天抽搐了",
    ],
)
def test_enum_negation_subject_time(text):
    # 主语+时间词同样是新分句（第一百五十二轮 [4]）
    assert "抽搐" in _matches(text), text


def test_enum_negation_subject_time_fever():
    assert "3 个月以下婴儿发热" in _matches(
        "无发热、宝宝今天发烧了", {"age": "2个月"}
    )


# ---------------------------------------------------------------- [5]
@pytest.mark.parametrize(
    "text",
    [
        "以为怀孕了，结果没有成功保住，现在阴道出血",
        "以为怀孕了，结果没有能够保住，现在阴道出血",
        "以为怀孕了，结果没能成功保住，现在阴道出血",
    ],
)
def test_pregnancy_modal_stack(text):
    # 情态词可叠加（第一百五十二轮 [5]）
    assert "孕产期出血" in _matches(text), text


def test_pregnancy_plain_negation_control():
    assert _red("之前以为自己怀上了，结果没有，现在阴道出血")[
        "level"
    ] == "none"


# ---------------------------------------------------------------- [6]
def test_restart_times_dose_triage():
    # 「一次」是次数剂量不是他药（第一百五十二轮 [6]）
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停了半年，现在每天吃一次，今天头撞到门框"
    )
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停了半年，昨天吃了一次，今天头撞到门框"
    )


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了半年，现在隔天吃一片，今天头撞到门框",
        "华法林停了半年，现在隔日吃一片，今天头撞到门框",
    ],
)
def test_restart_every_other_day_triage(text):
    # 隔天/隔日频次续用（第一百五十二轮 [7]）
    assert "抗凝治疗期间头部外伤" in _matches(text), text


def test_restart_every_other_day_fever():
    assert "免疫功能低下伴发热" in _matches(
        "甲氨蝶呤停了半年，现在隔天吃一次，今天发烧了"
    )


def test_restart_every_other_day_medication_safety():
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在隔天吃一片，今天吃了布洛芬", {}
    )


# ---------------------------------------------------------------- [8]
def test_sibling_tail_ignores_different_content(tmp_path):
    # 同秒不同内容的记录不构成孪生归属证据（第一百五十二轮 [8]）
    st = _store(tmp_path, "s8")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})

        def sym(rid, symptom, sev, note):
            return {"id": rid, "profile": "妈妈", "symptom": symptom,
                    "severity": sev, "note": note, "recorded_at": T,
                    "created_at": T, "updated_at": T}

        backup = {"source_id": "b" * 32, "symptoms": [
            sym(1, "咳嗽", 1, "decoy"),
            sym(2, "头痛", 2, "n0"),
            sym(3, "头痛", 3, "n1"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["symptoms"] == 3
        # 模拟历史库：无行级来源记录
        st._conn.execute(
            "DELETE FROM app_state WHERE key LIKE 'import_raw_origin:%'"
        )
        st._conn.commit()
        rows = st._conn.execute(
            "SELECT id FROM symptoms ORDER BY id"
        ).fetchall()
        n0_id = int(rows[1]["id"])
        n1_id = int(rows[2]["id"])
        st._now = lambda: T2
        st._conn.execute("DELETE FROM symptoms WHERE id = ?", (n0_id,))
        st._conn.execute(
            "UPDATE symptoms SET note='brandnew', severity=1,"
            " updated_at=? WHERE id=?",
            (T2, n1_id),
        )
        st._conn.commit()
        st.import_data(copy.deepcopy(backup))
        notes = [
            str(r["note"])
            for r in st._conn.execute(
                "SELECT note FROM symptoms ORDER BY id"
            ).fetchall()
        ]
        assert "n1" not in notes, notes
        assert "n0" in notes and "brandnew" in notes, notes
        assert st.import_data(copy.deepcopy(backup))["symptoms"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [9]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("每周1-2次", 1 / 7),
        ("每周1至2次", 1 / 7),
        ("每周1-5次", 1 / 7),
        ("每周4-6次", 4 / 7),
        ("每周1-5", 5 / 7),
        ("每周一至周五", 5 / 7),
    ],
)
def test_frequency_range_with_times(text, expected):
    # 区间后接「次」是次数区间（第一百五十二轮 [9]）
    value = parse_frequency_doses_per_day(text)
    assert value is not None, text
    assert abs(value - expected) < 1e-9, (text, value, expected)


# ---------------------------------------------------------------- [10]
def test_web_inflight_read_draft_marker():
    # 历史会话读取在途时输入的主诉不能暂存进旧患者会话
    # （第一百五十二轮 [10]）
    source = _app_js()
    assert "INFLIGHT_READ_DRAFT_KEY" in source
    settle = source[source.index("function settleDraftForSession"):]
    settle_block = settle[:600]
    assert "INFLIGHT_READ_DRAFT_KEY" in settle_block
    send_start = source.index("async function send(")
    send_block = source[send_start: send_start + 30000]
    assert "INFLIGHT_READ_DRAFT_KEY" in send_block
    clear = source[source.index("function clearDraft"):]
    assert "INFLIGHT_READ_DRAFT_KEY" in clear[:400]


# ---------------------------------------------------------------- [11]
def test_symptom_twin_gap_reimport_restores_deleted(tmp_path):
    # 症状表同秒孪生删一改一重导：被删恢复、编辑行归属确定
    # （第一百五十二轮 [11]）
    st = _store(tmp_path, "s11")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})

        def sym(rid, symptom, sev, note):
            return {"id": rid, "profile": "妈妈", "symptom": symptom,
                    "severity": sev, "note": note, "recorded_at": T,
                    "created_at": T, "updated_at": T}

        backup = {"source_id": "a" * 32, "symptoms": [
            sym(2, "头痛", 2, "n0"),
            sym(3, "头痛", 3, "n1"),
        ]}
        assert st.import_data(copy.deepcopy(backup))["symptoms"] == 2
        rows = st._conn.execute(
            "SELECT id FROM symptoms ORDER BY id"
        ).fetchall()
        n0_id = int(rows[0]["id"])
        n1_id = int(rows[1]["id"])
        st._now = lambda: T2
        st._conn.execute("DELETE FROM symptoms WHERE id = ?", (n0_id,))
        st._conn.execute(
            "UPDATE symptoms SET note='brandnew', severity=1,"
            " updated_at=? WHERE id=?",
            (T2, n1_id),
        )
        st._conn.commit()
        assert st.import_data(copy.deepcopy(backup))["symptoms"] == 1
        notes = [
            str(r["note"])
            for r in st._conn.execute(
                "SELECT note FROM symptoms ORDER BY id"
            ).fetchall()
        ]
        assert "n0" in notes and "brandnew" in notes, notes
        assert "n1" not in notes, notes
        assert st.import_data(copy.deepcopy(backup))["symptoms"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
@pytest.mark.parametrize(
    "text",
    [
        "华法林停了半年，现在早上一片阿司匹林，今天头撞到门框",
        "华法林停了半年，现在早上一片维生素C，今天头撞到门框",
    ],
)
def test_restart_time_word_other_drug(text):
    # 「现在早上一片他药」不能复活已停药物（第一百五十二轮 [12]）
    assert _red(text)["level"] == "none", text


def test_restart_time_word_own_drug_control():
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停了半年，现在早上一片，今天头撞到门框"
    )


# ---------------------------------------------------------------- [13]
def test_reopen_revokes_appointment_tombstone(tmp_path):
    # 恢复已完成复诊提醒同样撤销墓碑（第一百五十二轮 [13]）
    st = _store(tmp_path, "s13")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        v = st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-01-01",
        )
        vid = int(v["id"])
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-01T09:00",
            note=f"由就诊记录 #{vid} 自动创建", owner_visit_id=vid,
        )
        aid = int(a["id"])
        r = st.add_reminder(
            "复诊：高血压", "2026-12-31", note="复诊 2027-01-01",
            profile="妈妈", appointment_id=aid,
        )
        rid = int(r["id"])
        st.set_visit_followup_links(vid, aid, rid)
        st.complete_reminder(rid)
        p = st.add_reminder(
            "复诊：高血压", "2026-12-30", note="手机提醒",
            profile="妈妈", appointment_id=aid,
        )
        st.delete_reminder(int(p["id"]))
        assert str(st.get_app_state(f"reminder_deleted_{aid}") or "")
        st.reopen_reminder(rid)
        assert not str(st.get_app_state(f"reminder_deleted_{aid}") or "")
        st.update_appointment_partial(aid, status="cancelled")
        st.update_appointment_partial(aid, status="upcoming")
        pending = st._conn.execute(
            "SELECT id FROM reminders WHERE done = 0"
        ).fetchall()
        assert pending
    finally:
        st.close()


# ---------------------------------------------------------------- [14]
def test_cancelled_auto_appointment_reimport_idempotent(tmp_path):
    # 已取消自动预约日期不一致重复导入不补插（第一百五十二轮 [14]）
    st = _store(tmp_path, "src14")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        v = st.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-01-01",
        )
        vid = int(v["id"])
        a = st.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-01T09:00",
            status="upcoming", note=f"由就诊记录 #{vid} 自动创建",
            owner_visit_id=vid,
        )
        aid = int(a["id"])
        st.update_appointment_partial(aid, status="cancelled")
        st.update_visit_record_partial(
            vid, next_followup_date="2027-02-01"
        )
        backup = st.export_data()
    finally:
        st.close()
    dst = _store(tmp_path, "dst14")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        counts = [
            dst.import_data(copy.deepcopy(backup))["appointments"]
            for _ in range(3)
        ]
        assert counts == [1, 0, 0], counts
        total = dst._conn.execute(
            "SELECT COUNT(*) FROM appointments"
        ).fetchone()[0]
        assert total == 1, total
    finally:
        dst.close()


# ---------------------------------------------------------------- [15]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("每周一、三、五次", 3 / 7),
        ("每周一三五", 3 / 7),
        ("每周三次", 3 / 7),
        ("每周三", 1 / 7),
        ("每周一、周四", 2 / 7),
    ],
)
def test_frequency_weekday_list_variants(text, expected):
    # 列表尾「次」与连写星期不截断（第一百五十二轮 [15]）
    value = parse_frequency_doses_per_day(text)
    assert value is not None, text
    assert abs(value - expected) < 1e-9, (text, value, expected)


# ---------------------------------------------------------------- [16]
def test_web_deep_link_empty_session_after_failed_restore():
    # 首屏恢复失败后补恢复确认的空深链会话：首问留在指定会话
    # （第一百五十二轮 [16]）
    source = _app_js()
    marker = "首问留在 ?session= 指定会话里"
    idx = source.find(marker)
    assert idx >= 0
    window = source[max(0, idx - 400): idx + 400]
    assert "renderedSessionId = expectedSession;" in window, window
