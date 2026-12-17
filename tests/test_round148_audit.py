# -*- coding: utf-8 -*-
"""第一百四十八轮审查修复的回归测试。"""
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
T2 = "2026-06-02T10:00:00"


def _store(tmp_path, tag="s"):
    return SessionStore(str(Path(tmp_path) / f"{tag}.db"))


def _red(text, context=None):
    return detect_red_flags(patient_complaint_text(text), context or {})


def _matches(text, context=None):
    return _red(text, context).get("matches") or []


def _alerts(text, ctx):
    result = check_medication_safety(text, ctx)
    return [a.get("title") for a in result.get("alerts") or []]


def _d(days):
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- [1]
@pytest.mark.parametrize(
    "text,label",
    [
        ("胸口有点疼是什么病，现在还在疼", "胸痛"),
        ("胸口有点疼是什么病，还冒冷汗", "胸痛"),
        ("呼吸很困难是什么病，需要去医院吗", "呼吸困难"),
    ],
)
def test_definition_variant_red_flags_kept(text, label):
    # 插入修饰的胸痛/呼吸困难在定义问句里同样保留
    # （第一百四十八轮 [1]）
    assert label in _matches(text), (text, _matches(text))


def test_definition_variant_controls():
    assert "胸痛" in _matches("胸口疼是什么病，现在还在疼")
    assert "呼吸困难" in _matches("呼吸困难是什么病，需要去医院吗")


# ---------------------------------------------------------------- [2]
@pytest.mark.parametrize(
    "text",
    [
        "之前不知道怀孕了，现在阴道出血",
        "之前没发现怀孕，现在阴道出血",
        "之前没测出怀孕，今天见红了",
    ],
)
def test_discovered_pregnancy_is_current(text):
    # 刚发现妊娠的表述不是既往史（第一百四十八轮 [2]）
    assert "孕产期出血" in _matches(text), text


@pytest.mark.parametrize(
    "text",
    ["曾经怀孕，现在阴道出血", "去年怀孕过，现在阴道出血"],
)
def test_true_past_pregnancy_still_ignored(text):
    assert _red(text)["level"] == "none", text


# ---------------------------------------------------------------- [3]
@pytest.mark.parametrize(
    "text",
    ["我怀上了，下面出血", "怀上了二胎，出血", "怀二胎了，出血"],
)
def test_huai_shangle_is_pregnancy(text):
    # 「怀上了」同样是妊娠证据（第一百四十八轮 [3]）
    assert "孕产期出血" in _matches(text), text


def test_huai_erta_control():
    assert "孕产期出血" in _matches("怀二胎8个月，出血")


# ---------------------------------------------------------------- [4]
def test_restart_full_verb_wen():
    # 「又开始服用了」是原药重启不是换药（第一百四十八轮 [4]）
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在又开始服用了，今天牙疼能吃布洛芬吗",
        {},
    )
    assert "华法林与非甾体抗炎药" in _alerts(
        "华法林停了半年，现在又重新服用了，今天牙疼能吃布洛芬吗",
        {},
    )


# ---------------------------------------------------------------- [5]
def _rem_record(rid, profile, title, due="2026-12-02", note="",
                advance=0, done=0):
    return {
        "id": rid, "profile": profile, "title": title, "due_at": due,
        "session_id": "", "note": note, "advance_days": advance,
        "repeat_days": 0, "repeat_until": "", "repeats_from": 0,
        "medication_id": 0, "vaccination_id": 0, "appointment_id": 0,
        "done": done, "created_at": T, "updated_at": T,
    }


def test_merged_backup_local_edited_row_cannot_claim(tmp_path):
    # 合并外来源备份时，本地新建（无导入来源）的编辑行不能认领
    # 备份记录（第一百四十八轮 [5]）
    src = _store(tmp_path, "src5")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-09", note="n1",
                         profile="妈妈", advance_days=1)
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst5")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        st.save_profile("爸爸", {})
        st._now = lambda: "2026-05-01T08:00:00"
        st.add_reminder("无关", "2026-05-01", note="x", profile="妈妈")
        st._now = lambda: T
        st.import_data({"reminders": [
            _rem_record(9, "爸爸", "复查", "2026-12-09", "n1",
                        advance=1),
        ]})
        st._now = lambda: T2
        rid = st._conn.execute(
            "SELECT id FROM reminders WHERE profile='爸爸'").fetchone()[0]
        st.update_reminder(int(rid), note="zz")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            (str(r["profile"]), str(r["note"]))
            for r in st._conn.execute(
                "SELECT profile, note FROM reminders").fetchall()
        )
        assert ("妈妈", "n1") in notes, notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [6]
@pytest.mark.parametrize(
    "text",
    [
        "我在吃华法林，后脑勺被棍子敲了一下",
        "我在吃华法林，后脑勺被人从后面用棍子打了一下",
        "脑袋被人从后面用棍子敲了一下",
        "后脑勺被楼道里的防盗门夹了一下",
    ],
)
def test_head_trauma_passive_hit_verbs(text):
    # 被动击打类动词（敲/长施事打/夹）同样是头部外伤
    # （第一百四十八轮 [6]）
    assert "抗凝治疗期间头部外伤" in _matches(
        text, {"medications": "华法林"}
    ), text


def test_knock_sound_not_head_trauma():
    assert _red(
        "我在吃华法林，被敲门声吵醒", {"medications": "华法林"}
    )["level"] == "none"


# ---------------------------------------------------------------- [7]
def test_merged_backup_unedited_twin_cannot_claim(tmp_path):
    # 合并外来源备份时，本地未编辑的同秒孪生也不能凭「仅备注不同」
    # 认领备份记录（第一百四十八轮 [7]）
    src = _store(tmp_path, "src7")
    try:
        src._now = lambda: T
        src.save_profile("爸爸", {})
        src.add_reminder("喝水", "2026-12-09", note="n3",
                         profile="爸爸", advance_days=0)
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst7")
    try:
        st._now = lambda: T
        st.save_profile("爸爸", {})
        st._now = lambda: "2026-05-01T08:00:00"
        st.add_reminder("无关", "2026-05-01", note="x", profile="爸爸")
        st._now = lambda: T
        st.import_data({"reminders": [
            _rem_record(8, "爸爸", "喝水", "2026-12-09", "n2"),
            _rem_record(9, "爸爸", "喝水", "2026-12-09", "n2",
                        advance=1),
        ]})
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders").fetchall()
        )
        assert "n3" in notes, notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()


# ---------------------------------------------------------------- [8]
@pytest.fixture
def client_and_store(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIX_ACCESS_TOKEN", raising=False)
    store = SessionStore(str(tmp_path / "api.db"))
    monkeypatch.setattr(memory, "get_session_store", lambda: store)
    try:
        yield TestClient(api_server.app), store
    finally:
        store.close()


def _auto_backup(profile="妈妈", d_old=None, d_new=None):
    d_old = d_old or _d(30)
    d_new = d_new or _d(60)
    return {
        "appointments": [{
            "id": 1, "profile": profile, "title": "复诊：高血压",
            "department": "", "doctor": "", "location": "",
            "scheduled_at": d_old + "T09:00", "status": "upcoming",
            "note": "由就诊记录 #1 自动创建", "owner_visit_id": 0,
            "created_at": T, "updated_at": T,
        }],
        "reminders": [{
            "id": 1, "profile": profile, "title": "复诊：高血压",
            "due_at": d_new, "session_id": "",
            "note": "复诊 " + d_new + " 内科 张医生",
            "advance_days": 0, "repeat_days": 0, "repeat_until": "",
            "repeats_from": 0, "medication_id": 0, "vaccination_id": 0,
            "appointment_id": 0, "done": 0,
            "created_at": T, "updated_at": T,
        }],
        "visit_records": [{
            "id": 1, "profile": profile, "appointment_id": 0,
            "visit_date": T[:10], "department": "", "doctor": "",
            "facility": "", "diagnosis": "高血压", "advice": "",
            "prescription": "", "next_followup_date": d_new,
            "followup_appointment_id": 0, "followup_reminder_id": 1,
            "note": "", "created_at": T, "updated_at": T,
        }],
    }


def test_restore_keeps_current_plan_reminder_after_stale_tombstone(
    client_and_store,
):
    # 恢复待就诊时旧计划墓碑不能删掉当前计划的脱钩提醒
    # （第一百四十八轮 [8]）
    client, store = client_and_store
    store._now = lambda: T
    store.save_profile("妈妈", {})
    store.import_data(_auto_backup())
    d_new = _d(60)
    assert client.post("/api/appointments/1/reminder").status_code == 200
    pid = store._conn.execute(
        "SELECT id FROM reminders WHERE appointment_id = 1"
    ).fetchone()["id"]
    assert client.delete(f"/api/reminders/{int(pid)}").status_code == 200
    assert client.patch(
        "/api/appointments/1", json={"status": "cancelled"}
    ).status_code == 200
    assert client.patch(
        "/api/appointments/1",
        json={"scheduled_at": d_new + "T09:00"},
    ).status_code == 200
    assert client.patch(
        "/api/appointments/1", json={"status": "upcoming"}
    ).status_code == 200
    left = store._conn.execute(
        "SELECT id, appointment_id, done FROM reminders").fetchall()
    assert len(left) == 1, [tuple(r) for r in left]
    assert int(left[0]["done"] or 0) == 0
    links = store._conn.execute(
        "SELECT followup_appointment_id, followup_reminder_id"
        " FROM visit_records WHERE id = 1"
    ).fetchone()
    assert int(links["followup_appointment_id"] or 0) == 1
    assert int(links["followup_reminder_id"] or 0) == int(left[0]["id"])
    resp = client.post("/api/visits/1/schedule-followup")
    assert resp.status_code == 200, resp.text
    assert resp.json().get("reminder") is not None


# ---------------------------------------------------------------- [9]
def _app_js():
    return (
        ROOT / "web" / "app.js"
    ).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_web_fresh_mark_invalidated_on_persist():
    # 落库成功后 fresh 标记必须失效，避免同文本重试被旧历史误判
    # （第一百四十八轮 [9]）
    source = _app_js()
    # 第193轮：send() 增加在途恢复登记后 if (sendPersisted) 超过 40000 字，
    # 窗口放宽到 44000（仅窗口长度调整，断言不变）
    send_block = source[
        source.index("async function send("):source.index(
            "async function send(") + 44000
    ]
    start = send_block.index("if (sendPersisted)")
    branch = send_block[start:start + 700]
    assert "safeSessionRemove(freshSessionMarkKey(sessionId));" in branch


# ---------------------------------------------------------------- [10]
@pytest.mark.parametrize(
    "text",
    [
        "1型糖尿病有哪些症状，酮症酸中毒是什么病",
        "高血压2级有哪些症状，胸痛是什么病",
    ],
)
def test_numbered_disease_definition_not_emergency(text):
    # 带编号的科普术语不是患者主诉（第一百四十八轮 [10]）
    assert _red(text)["level"] == "none", text


def test_fever_reading_feature_question_still_kept():
    assert "3 个月以下婴儿发热" in _matches(
        "发烧39度有什么危害", {"age": "2个月"}
    )


# ---------------------------------------------------------------- [11]
@pytest.mark.parametrize(
    "text",
    ["我在化疗，胃一直烧", "我在化疗，胃里还在烧",
     "我在化疗，胃里烧起来了"],
)
def test_persistent_burn_not_fever(text):
    # 持续体烧灼语境同样不是发热（第一百四十八轮 [11]）
    assert _red(text, {"history": "化疗"})["level"] == "none", text


def test_persistent_fever_control():
    assert "免疫功能低下伴发热" in _matches(
        "我在化疗，一直发烧", {"history": "化疗"}
    )
    assert _red("孩子2个月，胃里一直烧", {"age": "2个月"})["level"] == "none"


# ---------------------------------------------------------------- [12]
def test_reserved_twin_reimport_without_title_edit(tmp_path):
    # 仅改到期日的孪生变体：第二次导入补插后必须收敛
    # （第一百四十八轮 [12]）
    src = _store(tmp_path, "src12")
    try:
        src._now = lambda: T
        src.save_profile("妈妈", {})
        src.add_reminder("复查", "2026-12-08", note="n1",
                         profile="妈妈", advance_days=0)
        src.add_reminder("复查", "2026-12-08", note="n2",
                         profile="妈妈", advance_days=1)
        backup = src.export_data()
    finally:
        src.close()
    st = _store(tmp_path, "dst12")
    try:
        st._now = lambda: T
        st.save_profile("妈妈", {})
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 2
        st._now = lambda: T2
        rid1 = st._conn.execute(
            "SELECT id FROM reminders WHERE note='n1'").fetchone()[0]
        rid2 = st._conn.execute(
            "SELECT id FROM reminders WHERE note='n2'").fetchone()[0]
        st.update_reminder(int(rid1), note="n2", advance_days=1)
        st.update_reminder(int(rid2), due_at="2026-12-01")
        st._now = lambda: T
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 1
        notes = sorted(
            str(r["note"]) for r in st._conn.execute(
                "SELECT note FROM reminders").fetchall()
        )
        assert "n1" in notes, notes
        assert st.import_data(copy.deepcopy(backup))["reminders"] == 0
    finally:
        st.close()
