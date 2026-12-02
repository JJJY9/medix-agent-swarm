# -*- coding: utf-8 -*-
"""第一百五十三轮审查修复的回归测试。"""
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


# ---------------------------------------------------------------- [1][9]
@pytest.mark.parametrize(
    "text,label",
    [
        ("无发热、宝宝抽搐了", "抽搐"),
        ("无发热、我说话不清", "言语不清"),
        ("无发热、我胸痛了", "胸痛"),
        ("无发热、患者说话不清", "言语不清"),
        ("无咳嗽、孩子抽搐了", "抽搐"),
        ("无咳嗽、抽搐了", "抽搐"),
    ],
)
def test_enum_negation_subject_led_clause(text, label):
    # 末尾枚举项只是主语时，短语本身是新的阳性分句
    # （第一百五十三轮 [1][9]）
    assert label in _matches(text), text


def test_enum_negation_plain_still_negated():
    assert _red("无发热、咳嗽、胸痛")["level"] == "none"


# ---------------------------------------------------------------- [2]
def test_intracranial_hemorrhage_diagnosis():
    assert "颅内出血" in _matches(
        "摔了一跤，CT说脑出血", {"medications": "华法林 3mg 每日一次"}
    )
    assert "颅内出血" in _matches("我爸脑出血了")
    assert "颅内出血" in _matches("CT报硬膜下血肿")


def test_concussion_as_anticoag_head_trauma():
    assert "抗凝治疗期间头部外伤" in _matches(
        "摔了一跤，医生说是脑震荡",
        {"history": "房颤，长期服用利伐沙班"},
    )


def test_concussion_science_question_not_complaint():
    assert _red("什么是脑震荡")["level"] == "none"
    assert _red("没有脑出血")["level"] == "none"


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text,label",
    [
        ("我吐了一口血", "呕血"),
        ("我咳出一口血", "咯血"),
        ("我咯了一口血", "咯血"),
        ("我吐了两口血", "呕血"),
    ],
)
def test_hemorrhage_quantifier_variants(text, label):
    # 量词插入的呕血/咯血变体（第一百五十三轮 [3]）
    assert label in _matches(text), text


def test_hemorrhage_variant_negation():
    assert _red("没有吐血")["level"] == "none"


# ---------------------------------------------------------------- [4]
def test_restart_time_of_day_medication_safety():
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在早上吃一片，今天吃了布洛芬", {}
    )
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在早上一片，今天吃了布洛芬", {}
    )


# ---------------------------------------------------------------- [5]
def test_legacy_backup_origin_evidence(tmp_path):
    # 无 source_id 旧备份同样启用行级来源：删一改一重导恢复被删记录
    # （第一百五十三轮 [5]）
    src = _store(tmp_path, "src5")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        old = src.add_reminder("旧提醒", "2026-11-01", note="old",
                               profile="妈妈")
        src.delete_reminder(int(old["id"]))
        src.add_reminder("喝水", "2026-12-03", note="n1", profile="妈妈")
        src.add_reminder("喝水", "2026-12-03", note="n2", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    legacy = copy.deepcopy(backup)
    legacy.pop("source_id", None)
    legacy.pop("checksum", None)
    st = _store(tmp_path, "dst5")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        assert st.import_data(copy.deepcopy(legacy))["reminders"] == 2
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        n1 = next(int(r["id"]) for r in rows if str(r["note"]) == "n1")
        n2 = next(int(r["id"]) for r in rows if str(r["note"]) == "n2")
        st._now = lambda: T2
        st.delete_reminder(n1)
        st.update_reminder(n2, note="brandnew")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(legacy))["reminders"] == 1
        notes = sorted(
            str(r["note"])
            for r in st._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        )
        assert notes == ["brandnew", "n1"], notes
        assert st.import_data(copy.deepcopy(legacy))["reminders"] == 0
    finally:
        st.close()


def test_legacy_digit_sidecar_migration(tmp_path):
    # 第一百五十一轮写入的纯数字侧车在带 source 的重导中迁移采纳
    # （第一百五十三轮 [5]）
    src = _store(tmp_path, "src5b")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("喝水", "2026-12-03", note="n1", profile="妈妈")
        src.add_reminder("喝水", "2026-12-03", note="n2", profile="妈妈")
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst5b")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.import_data(copy.deepcopy(backup))
        st._conn.execute(
            "UPDATE app_state SET value = substr(value,"
            " instr(value, ':') + 1)"
            " WHERE key LIKE 'import_raw_origin:%'"
        )
        st._conn.commit()
        rows = st._conn.execute(
            "SELECT id, note FROM reminders ORDER BY id"
        ).fetchall()
        n1 = next(int(r["id"]) for r in rows if str(r["note"]) == "n1")
        n2 = next(int(r["id"]) for r in rows if str(r["note"]) == "n2")
        st._now = lambda: T2
        st.delete_reminder(n1)
        st.update_reminder(n2, note="brandnew")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"])
            for r in st._conn.execute(
                "SELECT note FROM reminders"
            ).fetchall()
        )
        assert notes == ["brandnew", "n1"], notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text,expected",
    [
        ("每周一天", 1 / 7),
        ("每周三天", 3 / 7),
        ("每周五天", 5 / 7),
        ("每周3天", 3 / 7),
    ],
)
def test_frequency_week_days(text, expected):
    # 「每周N天」按 N/7，不被连写星期误读成 2 天（第一百五十三轮 [6]）
    value = parse_frequency_doses_per_day(text)
    assert value is not None, text
    assert abs(value - expected) < 1e-9, (text, value, expected)


# ---------------------------------------------------------------- [7]
@pytest.mark.parametrize(
    "text,label",
    [
        ("无发热、今晚胸痛", "胸痛"),
        ("无发热、今晚咯血", "咯血"),
        ("无发热、晚间胸痛", "胸痛"),
        ("无发热、患儿今天抽搐了", "抽搐"),
    ],
)
def test_enum_negation_more_time_words(text, label):
    # 今晚/晚间/患儿等词形补全（第一百五十三轮 [7]）
    assert label in _matches(text), text


# ---------------------------------------------------------------- [8]
def test_dose_times_then_half_tablet():
    assert "抗凝治疗期间头部外伤" in _matches(
        "华法林停了半年，现在每天吃一次半片，今天头撞到门框"
    )
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在每天吃一次半片，能吃布洛芬吗", {}
    )


# ---------------------------------------------------------------- [10]
def test_cancelled_auto_appointment_keeps_owner(tmp_path):
    # 已取消自动预约在导入时保留归属与标记，恢复待就诊被重复校验拦截
    # （第一百五十三轮 [10]）
    src = _store(tmp_path, "src10")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        v = src.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-01-01",
        )
        vid = int(v["id"])
        a = src.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-01T09:00",
            status="upcoming", note=f"由就诊记录 #{vid} 自动创建",
            owner_visit_id=vid,
        )
        aid = int(a["id"])
        src.update_appointment_partial(aid, status="cancelled")
        src.update_visit_record_partial(
            vid, next_followup_date="2027-01-31"
        )
        backup = src.export_data()
    finally:
        src.close()
    dst = _store(tmp_path, "dst10")
    try:
        dst._now = lambda: T
        dst.save_profile("妈妈", {})
        dst.import_data(copy.deepcopy(backup))
        row = dst._conn.execute(
            "SELECT id, note, owner_visit_id FROM appointments"
        ).fetchone()
        assert "由就诊记录" in str(row["note"] or "")
        assert int(row["owner_visit_id"] or 0) > 0
        lv = dst._conn.execute(
            "SELECT id FROM visit_records ORDER BY id LIMIT 1"
        ).fetchone()
        lvid = int(lv["id"])
        new_a = dst.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-31T09:00",
            status="upcoming", note="复诊", owner_visit_id=lvid,
        )
        dst.set_visit_followup_links(lvid, int(new_a["id"]), 0)
        with pytest.raises(ValueError):
            dst.update_appointment_partial(
                int(row["id"]), status="upcoming"
            )
    finally:
        dst.close()


# ---------------------------------------------------------------- [11]
def test_resumed_at_minute_precision(tmp_path):
    # 重新启用时间与默认打卡同为分钟精度，同分钟打卡不计入旧疗程
    # （第一百五十三轮 [11]）
    st = _store(tmp_path, "s11")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        med = st.add_medication(
            "妈妈", "二甲双胍", dose="0.5g", frequency="每日两次"
        )
        mid = int(med["id"])
        st._now = lambda: "2026-06-02T18:00:00"
        st.update_medication(mid, active=False)
        st._now = lambda: "2026-12-02T18:12:31"
        st.update_medication(mid, active=True)
        row = st._conn.execute(
            "SELECT resumed_at FROM medications WHERE id = ?", (mid,)
        ).fetchone()
        assert str(row["resumed_at"]) == "2026-12-02T18:12"
        log = st.add_medication_log(mid, taken_at="2026-12-02T18:12")
        assert log is not None
        assert str(log["taken_at"]) >= str(row["resumed_at"])
    finally:
        st.close()


# ---------------------------------------------------------------- [12]
def test_web_render_skips_second_draft_settle():
    # openSession 预结算后 renderStoredMessages 不再重复结算
    # （第一百五十三轮 [12]）
    source = _app_js()
    render = source[source.index("function renderStoredMessages"):]
    render_head = render[:600]
    assert "skipDraftSettle" in render_head
    assert source.count("skipDraftSettle: true") >= 2


# ---------------------------------------------------------------- [13]
def test_pregnancy_loss_banfa():
    assert "孕产期出血" in _matches(
        "以为怀孕了，结果没办法保住，现在阴道出血"
    )
    assert "孕产期出血" in _matches(
        "以为怀孕了，结果没有办法保住，现在阴道出血"
    )


# ---------------------------------------------------------------- [14]
def test_no_created_at_cancelled_appointment_idempotent(tmp_path):
    # 无 created_at 旧格式备份：已取消自动预约重复导入不补插
    # （第一百五十三轮 [14]）
    src = _store(tmp_path, "src14")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        v = src.add_visit_record(
            "妈妈", visit_date="2026-12-01", diagnosis="高血压",
            next_followup_date="2027-01-01",
        )
        vid = int(v["id"])
        a = src.add_appointment(
            "妈妈", "复诊：高血压", scheduled_at="2027-01-01T09:00",
            status="upcoming", note=f"由就诊记录 #{vid} 自动创建",
            owner_visit_id=vid,
        )
        aid = int(a["id"])
        src.update_appointment_partial(aid, status="cancelled")
        src.update_visit_record_partial(
            vid, next_followup_date="2027-01-31"
        )
        backup = src.export_data()
    finally:
        src.close()
    nod = copy.deepcopy(backup)
    for key in ("appointments", "visit_records"):
        for item in nod.get(key) or []:
            item.pop("created_at", None)
            item.pop("updated_at", None)
    nod.pop("checksum", None)
    st = _store(tmp_path, "dst14")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        counts = [
            st.import_data(copy.deepcopy(nod))["appointments"]
            for _ in range(3)
        ]
        assert counts == [1, 0, 0], counts
        total = st._conn.execute(
            "SELECT COUNT(*) FROM appointments"
        ).fetchone()[0]
        assert total == 1, total
    finally:
        st.close()


# ---------------------------------------------------------------- [15]
def test_web_inflight_restored_deeplink_ready():
    # 恢复出在途主诉的空深链会话同样标记已渲染（第一百五十三轮 [15]）
    source = _app_js()
    marker = "?session= 指定会话（第一百五十三轮 [15]）"
    idx = source.find(marker)
    assert idx >= 0
    window = source[idx: idx + 400]
    assert "renderedSessionId = expectedSession;" in window
    assert "deepLinkReady = true;" in window


# ---------------------------------------------------------------- [16]
def test_web_null_owner_draft_deferred_on_switch():
    # 防抖窗口内切换会话：无归属草稿按原会话暂存（第一百五十三轮 [16]；
    # 第一百五十四轮 [12] 在分支前部新增无会话保留块，窗口放宽）
    source = _app_js()
    settle = source[source.index("function settleDraftForSession"):]
    null_branch = settle[settle.index("if (owner === null) {"):]
    block = null_branch[:1600]
    assert "medix.deferredDraft.' + sessionId" in block, block
    assert "JSON.stringify({" in block
