#!/usr/bin/env python3
"""
MediX 多智能体医疗助手 - Web API 服务

在 SwarmCoordinator 之上包一层 HTTP 接口，并托管前端页面（web/ 目录）。

启动：
    python api_server.py
    python api_server.py --port 8080 --host 127.0.0.1

浏览器打开 http://127.0.0.1:8000
"""
import argparse
import asyncio
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
import hashlib
import hmac
import secrets
import ipaddress
import uuid
import weakref
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Dict, List, Literal, Optional, Tuple
from urllib.parse import quote, urlsplit

from fastapi import (
    FastAPI, File, Form, HTTPException, Query, Request, UploadFile,
)
from fastapi import Path as ApiPath
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

# Windows 上 stdout 被重定向时默认用 GBK，日志里的 emoji 会抛 UnicodeEncodeError
from core.console import ensure_utf8_stdio

ensure_utf8_stdio()

from core.security import (
    configure_server_logging,
    install_log_redaction,
    redact_secrets,
    redact_url_queries,
    sanitize_base_url,
)
install_log_redaction()
configure_server_logging()

from core.auth import get_access_token, is_authorized, request_token
from core.retention import get_auto_archive_days
from core.triage import detect_red_flags
from core.medication_safety import (
    _patient_medication_text,
    _strip_allergy_statements,
    _switch_target_is_known_drug,
    check_medication_safety,
)
from core.llm_client import LLMError
from core.ratelimit import SlidingWindowLimiter, get_rate_limit
from core.fs_permissions import restrict_permissions
from core.pricing import get_pricing
from core.budget import get_token_budget
from core.serialization import (
    contains_lone_surrogate,
    sanitize_json,
    strip_lone_surrogates,
)
from core.session_context import session_memory_scope
from core.backup import MAX_BACKUP_FILE_BYTES

WEB_DIR = project_root / "web"


def _compute_web_build_id() -> str:
    """用前端资源内容生成构建号，供缓存版本与更新提示使用。"""
    digest = hashlib.sha256()
    for name in (
        "index.html", "app.js", "lab-prefill-core.js", "styles.css",
        "theme-init.js", "sw.js", "manifest.webmanifest",
        # 图标也在 Service Worker 的 SHELL 中，替换图标必须更换缓存名
        "icons/icon-192.png", "icons/icon-512.png",
    ):
        path = WEB_DIR / name
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
    return digest.hexdigest()[:12]


WEB_BUILD_ID = _compute_web_build_id()

# Agent 展示名，供前端协作面板使用
AGENT_LABELS = {
    "consultation_agent": "健康咨询",
    "diagnostic_agent": "症状诊断",
    "research_agent": "医学研究",
    "lead_agent": "任务协调",
}


# ===== 请求 / 响应模型 =====

# SQLite INTEGER 是有符号 64 位；超出范围的值在绑定参数时抛 OverflowError
MAX_SQLITE_INT = 2**63 - 1
#: 路径里的数据库 ID：必须是正整数且落在 SQLite 可绑定范围内
SafeIntPath = Annotated[int, ApiPath(ge=1, le=MAX_SQLITE_INT)]


#: 请求体允许的最大嵌套深度；正常表单与备份远低于此值
MAX_REQUEST_JSON_DEPTH = 64


def _reject_lone_surrogates(value: Any, path: str = "输入") -> None:
    """迭代拒绝含孤立 UTF-16 代理码位的字符串，并限制嵌套深度。

    JSON 允许 ``\\ud800`` 这样的转义，但孤立代理码位无法编码成 UTF-8，
    会在哈希命名空间或写入 SQLite 时抛 UnicodeEncodeError（HTTP 500）。
    递归遍历在近千层嵌套时会触发 RecursionError，同样变成 500，因此
    改为显式栈并限制深度。
    """
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_REQUEST_JSON_DEPTH:
            raise ValueError(f"{path}嵌套过深")
        if isinstance(item, str):
            if contains_lone_surrogate(item):
                raise ValueError(f"{path}包含无效的 Unicode 字符")
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str) and contains_lone_surrogate(key):
                    raise ValueError(f"{path}包含无效的 Unicode 字符")
                stack.append((child, depth + 1))
        elif isinstance(item, (list, tuple)):
            for child in item:
                stack.append((child, depth + 1))


class StrictRequestModel(BaseModel):
    """请求体基类：在进入业务逻辑前拒绝孤立代理码位。"""

    @model_validator(mode="before")
    @classmethod
    def _validate_strings(cls, data):
        _reject_lone_surrogates(data)
        return data


def _bounded_offset(offset: Any) -> int:
    """把分页偏移限制在 SQLite 可绑定范围内，避免超大整数触发 500。"""
    return max(0, min(int(offset or 0), MAX_SQLITE_INT))


class ChatRequest(StrictRequestModel):
    question: str = Field(
        ..., min_length=1, max_length=2000, description="用户健康问题"
    )
    session_id: Optional[str] = Field(None, description="会话ID，不传则自动生成")
    context: Optional[Dict[str, Any]] = Field(None, description="额外上下文（年龄、既往史等）")
    enable_swarm: bool = Field(True, description="是否允许群体智能协作")
    patient_profile: str = Field(
        "", max_length=40, description="关联的常用患者档案名称"
    )

    @field_validator("patient_profile")
    @classmethod
    def _check_patient_profile(cls, value: str) -> str:
        # 失败/中止路径会把该名字写进用量统计并长期出现在档案
        # 下拉/家庭档案导出里，必须在入口按同一规则拒绝
        if not str(value or "").strip():
            return ""
        return _validate_profile_name_value(value)

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value):
        if value is None:
            return value
        text = str(value).strip()
        if (
            len(text) > 120
            or "/" in text
            or "\\" in text
            or ".." in text
            or any(ord(ch) < 32 for ch in text)
        ):
            raise ValueError("会话 ID 不合法")
        return text

    @model_validator(mode="after")
    def _validate_context_size(self):
        """限制追问上下文体积，避免同一段文本被多次拼进提示词。"""
        if self.context is None:
            return self
        if len(self.context) > 50:
            raise ValueError("上下文项过多")
        try:
            serialized = json.dumps(
                self.context, ensure_ascii=False, default=str
            )
        except (TypeError, ValueError):
            raise ValueError("上下文包含无法序列化的内容")
        if len(serialized) > 8000:
            raise ValueError("上下文内容过长")
        return self


class SessionResponse(BaseModel):
    session_id: str


class RenameSessionRequest(StrictRequestModel):
    title: str = Field(..., min_length=1, max_length=40, description="新的会话标题")


class ImportSessionsRequest(StrictRequestModel):
    version: Optional[int] = None
    exported_at: Optional[str] = None
    #: 备份来源标识（第一百零九轮新增的合并备份归属保护依赖它；
    #: 缺省时按无来源的旧备份处理，第一百一十轮 [4]）
    source_id: Optional[str] = None
    session_count: Optional[int] = None
    profile_renames: Optional[List[Dict[str, Any]]] = None
    sessions: List[Dict[str, Any]] = Field(default_factory=list)
    profiles: Optional[List[Dict[str, Any]]] = None
    health_metrics: Optional[List[Dict[str, Any]]] = None
    metric_targets: Optional[List[Dict[str, Any]]] = None
    reminders: Optional[List[Dict[str, Any]]] = None
    symptoms: Optional[List[Dict[str, Any]]] = None
    medications: Optional[List[Dict[str, Any]]] = None
    medication_logs: Optional[List[Dict[str, Any]]] = None
    medication_history: Optional[List[Dict[str, Any]]] = None
    vaccinations: Optional[List[Dict[str, Any]]] = None
    appointments: Optional[List[Dict[str, Any]]] = None
    lab_results: Optional[List[Dict[str, Any]]] = None
    allergies: Optional[List[Dict[str, Any]]] = None
    care_items: Optional[List[Dict[str, Any]]] = None
    visit_records: Optional[List[Dict[str, Any]]] = None
    conditions: Optional[List[Dict[str, Any]]] = None
    audit_log: Optional[List[Dict[str, Any]]] = None
    usage_events: Optional[List[Dict[str, Any]]] = None
    # 第187轮复核 [1][2][7]：删除墓碑与提醒墓碑随备份导入透传；缺字段
    # 会被 Pydantic 静默丢弃并导致 checksum 校验失配
    profile_deletions: Optional[List[Dict[str, Any]]] = None
    reminder_tombstones: Optional[Dict[str, Any]] = None
    checksum: Optional[str] = None


class FavoriteRequest(StrictRequestModel):
    favorite: bool


class ArchiveRequest(StrictRequestModel):
    archived: bool


class TagsRequest(StrictRequestModel):
    tags: List[str] = Field(default_factory=list)


class PurgeRequest(StrictRequestModel):
    days: int = Field(..., ge=1, le=3650, description="删除多少天以前的会诊")


class ConfirmRequest(StrictRequestModel):
    confirm: bool = Field(False, description="确认执行该操作")


class AttachmentCleanupRequest(StrictRequestModel):
    confirm: bool = Field(False, description="确认清理孤儿文件")
    expected_orphans: int = Field(
        ..., ge=0, description="预检时看到的孤儿文件数量"
    )


class AttachmentLinkRequest(StrictRequestModel):
    ids: List[int] = Field(
        ..., min_length=1, max_length=200, description="附件 ID 列表"
    )
    ref_id: int = Field(
        0,
        ge=0,
        le=MAX_SQLITE_INT,
        description="关联的就诊/化验记录 ID，0 表示取消关联",
    )


class AttachmentNoteRequest(StrictRequestModel):
    note: Optional[str] = Field(
        None, max_length=300, description="附件备注；空字符串表示清空"
    )


class BulkSessionsRequest(StrictRequestModel):
    ids: List[str] = Field(..., min_length=1, max_length=200)


class BulkIdsRequest(StrictRequestModel):
    ids: List[int] = Field(..., min_length=1, max_length=2000)


class BulkArchiveRequest(BulkSessionsRequest):
    archived: bool


class BulkTagsRequest(BulkSessionsRequest):
    tags: List[str] = Field(default_factory=list)


class FeedbackRequest(StrictRequestModel):
    message_id: int = Field(
        ..., ge=1, le=MAX_SQLITE_INT, description="会诊答复的消息 id"
    )
    rating: int = Field(
        ...,
        ge=-1,
        le=1,
        description="1 有用，-1 待改进，0 清除反馈",
    )
    comment: str = Field("", max_length=500, description="可选反馈备注")


def _validate_profile_name_value(value: str) -> str:
    """档案名不能含路径分隔符/控制字符：'/' 会让删除、改名路由
    无法匹配，档案永久残留且界面删除被 404 当成成功。"""
    name = str(value or "").strip()
    if (
        not name
        or name in {".", ".."}
        or any(ch in name for ch in "/\\")
        # 与存储层 strict 规范化同一规则：拒绝一切不可打印字符
        # （零宽连接符/空格、BOM 等会让该档案此后无法写入）
        or any(not ch.isprintable() for ch in name)
    ):
        raise ValueError("档案名称不能包含路径分隔符或控制字符")
    if name in ("未指定", "未指定档案"):
        # 家庭视图用「未指定」表示未归档案记录：真实档案重名会让
        # 高危归因出现「未指定、未指定」（第一百三十九轮 [16]）
        raise ValueError("档案名称不能使用「未指定」等系统保留名")
    return name


def _validate_new_profile_name_value(value: str) -> str:
    """新建/改名真实档案入口：额外保留归档命名空间后缀。"""
    name = _validate_profile_name_value(value)
    if name.endswith("（已删除）") or re.search(r"（已删除 \d+）$", name):
        # 第184轮复核 [8][12]：该后缀是已删除档案旧数据的归档标识，
        # 真实档案占用会继承旧患者健康记录；复核三 [8][11]：
        # 只限档案命名入口，记录编辑仍可保留既有归档 profile
        raise ValueError("该名称属于已删除档案的归档标识，请换一个名称")
    return name


class ProfileScopedRequestModel(StrictRequestModel):
    """带 profile 字段的记录请求体。

    与 ChatRequest.patient_profile 同一入口规则：拒绝「未指定」等系统
    保留名与路径分隔符，避免用户入口写入保留档案名（第一百四十一轮 [16]）。
    """

    @field_validator("profile", check_fields=False)
    @classmethod
    def _check_record_profile(cls, value):
        if value is None:
            return value
        if not str(value or "").strip():
            return ""
        return _validate_profile_name_value(value)


class ProfileRequest(StrictRequestModel):
    name: str = Field(..., min_length=1, max_length=40, description="档案名称")
    context: Dict[str, Any] = Field(
        default_factory=dict,
        description="年龄、性别、病程、既往史、用药与过敏史",
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _validate_new_profile_name_value(value)


class ProfileRenameRequest(StrictRequestModel):
    new_name: str = Field(..., min_length=1, max_length=40)

    @field_validator("new_name")
    @classmethod
    def _check_new_name(cls, value: str) -> str:
        return _validate_new_profile_name_value(value)


class ReminderRequest(ProfileScopedRequestModel):
    title: str = Field(..., min_length=1, max_length=120, description="提醒内容")
    due_at: str = Field(
        ..., min_length=8, max_length=32, description="YYYY-MM-DD 或 ISO 时间"
    )
    note: str = Field("", max_length=300, description="可选备注")
    session_id: str = Field("", max_length=64, description="关联的会诊编号")
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    advance_days: int = Field(
        0, ge=0, le=30, description="提前提醒天数，0 表示仅到期当天提醒"
    )
    repeat_days: int = Field(
        0, ge=0, le=365, description="重复间隔天数，0 表示不重复"
    )
    repeat_until: str = Field("", max_length=32, description="重复截止日期")
    medication_id: int = Field(
        0, ge=0, le=MAX_SQLITE_INT, description="关联的用药记录 ID（用药提醒）"
    )
    vaccination_id: int = Field(
        0, ge=0, le=MAX_SQLITE_INT, description="关联的疫苗接种记录 ID"
    )
    appointment_id: int = Field(
        0, ge=0, le=MAX_SQLITE_INT, description="关联的就诊预约 ID"
    )


class ReminderUpdateRequest(ProfileScopedRequestModel):
    title: Optional[str] = Field(None, max_length=120)
    due_at: Optional[str] = Field(None, max_length=32)
    note: Optional[str] = Field(None, max_length=300)
    advance_days: Optional[int] = Field(None, ge=0, le=30)
    profile: Optional[str] = Field(None, max_length=40)
    repeat_days: Optional[int] = Field(None, ge=0, le=365)
    repeat_until: Optional[str] = Field(None, max_length=32)


class BmiRequest(StrictRequestModel):
    height_cm: float = Field(..., gt=50, lt=260, description="身高（厘米）")
    weight_kg: float = Field(..., gt=10, lt=400, description="体重（千克）")


class EgfrRequest(StrictRequestModel):
    age: int = Field(..., ge=18, le=120, description="年龄（岁）")
    sex: Literal["male", "female"]
    creatinine: float = Field(..., gt=0, lt=3000, description="血肌酐")
    unit: Literal["mg/dL", "umol/L", "μmol/L", "µmol/L"] = "mg/dL"


class ChadsVascRequest(StrictRequestModel):
    age: int = Field(..., ge=18, le=120, description="年龄（岁）")
    sex: Literal["male", "female"]
    chf: bool = False
    hypertension: bool = False
    diabetes: bool = False
    stroke_tia: bool = False
    vascular_disease: bool = False


class Curb65Request(StrictRequestModel):
    age: int = Field(..., ge=18, le=120, description="年龄（岁）")
    confusion: bool = False
    urea: float = Field(..., ge=0, le=100, description="尿素氮（mmol/L）")
    respiratory_rate: float = Field(..., ge=0, le=100, description="呼吸频率（次/分）")
    systolic_bp: float = Field(..., ge=0, le=300, description="收缩压（mmHg）")
    diastolic_bp: float = Field(..., ge=0, le=200, description="舒张压（mmHg）")


class ChildPughRequest(StrictRequestModel):
    bilirubin: int = Field(..., ge=1, le=3)
    albumin: int = Field(..., ge=1, le=3)
    inr: int = Field(..., ge=1, le=3)
    ascites: int = Field(..., ge=1, le=3)
    encephalopathy: int = Field(..., ge=1, le=3)


class Phq9Request(StrictRequestModel):
    answers: List[int] = Field(..., min_length=9, max_length=9)


class Gad7Request(StrictRequestModel):
    answers: List[int] = Field(..., min_length=7, max_length=7)


class AuditCRequest(StrictRequestModel):
    q1: Literal[0, 1, 2, 3, 4]
    q2: Literal[0, 1, 2, 3, 4]
    q3: Literal[0, 1, 2, 3, 4]
    sex: Literal["", "male", "female"] = ""


class MmrcRequest(StrictRequestModel):
    grade: Literal[0, 1, 2, 3, 4]


class CatRequest(StrictRequestModel):
    answers: List[int] = Field(..., min_length=8, max_length=8)


class EssRequest(StrictRequestModel):
    answers: List[int] = Field(..., min_length=8, max_length=8)


class HasBledRequest(StrictRequestModel):
    age: int = Field(..., ge=18, le=120, description="年龄（岁）")
    hypertension: bool = False
    abnormal_renal: bool = False
    abnormal_liver: bool = False
    stroke_history: bool = False
    bleeding_history: bool = False
    labile_inr: bool = False
    drugs: bool = False
    alcohol: bool = False


class GcsRequest(StrictRequestModel):
    eye: int = Field(..., ge=1, le=4, description="睁眼反应")
    verbal: int = Field(..., ge=1, le=5, description="语言反应")
    motor: int = Field(..., ge=1, le=6, description="运动反应")


class WellsDvtRequest(StrictRequestModel):
    active_cancer: bool = False
    paralysis_or_immobilization: bool = False
    bedridden_or_surgery: bool = False
    deep_vein_tenderness: bool = False
    entire_leg_swelling: bool = False
    calf_swelling: bool = False
    pitting_edema: bool = False
    collateral_veins: bool = False
    previous_dvt: bool = False
    alternative_diagnosis: bool = False


class WellsPeRequest(StrictRequestModel):
    clinical_signs_dvt: bool = False
    pe_more_likely: bool = False
    heart_rate_gt_100: bool = False
    immobilization_or_surgery: bool = False
    previous_dvt_pe: bool = False
    hemoptysis: bool = False
    malignancy: bool = False


class InteractionsRequest(StrictRequestModel):
    drugs: str = Field(
        ..., min_length=1, max_length=1000, description="药物列表，可换行或顿号分隔"
    )
    allergies: str = Field("", max_length=200, description="可选过敏史")


class QsofaRequest(StrictRequestModel):
    respiratory_rate: float = Field(..., gt=0, le=80, description="呼吸频率（次/分）")
    systolic_bp: float = Field(..., gt=0, le=300, description="收缩压（mmHg）")
    altered_mentation: bool = False


class Fib4Request(StrictRequestModel):
    age: int = Field(..., ge=18, le=120, description="年龄（岁）")
    ast: float = Field(..., gt=0, le=10000, description="AST（U/L）")
    alt: float = Field(..., gt=0, le=10000, description="ALT（U/L）")
    platelets: float = Field(..., gt=0, le=2000, description="血小板（×10⁹/L）")


class MeldRequest(StrictRequestModel):
    bilirubin: float = Field(..., gt=0, le=100, description="总胆红素（mg/dL）")
    inr: float = Field(..., gt=0, le=20, description="INR")
    creatinine: float = Field(..., gt=0, le=30, description="血肌酐（mg/dL）")
    dialysis: bool = False


class ApriRequest(StrictRequestModel):
    ast: float = Field(..., gt=0, le=10000, description="AST（U/L）")
    platelets: float = Field(..., gt=0, le=2000, description="血小板（×10⁹/L）")
    ast_uln: float = Field(40, gt=0, le=1000, description="AST 正常上限（U/L）")


class EagRequest(StrictRequestModel):
    hba1c: float = Field(..., ge=3, le=20, description="HbA1c（%）")


class StopBangRequest(StrictRequestModel):
    snoring: bool = False
    tired: bool = False
    observed_apnea: bool = False
    hypertension: bool = False
    bmi_gt_35: bool = False
    age_gt_50: bool = False
    neck_gt_40cm: bool = False
    male: bool = False


class PaduaRequest(StrictRequestModel):
    active_cancer: bool = False
    previous_vte: bool = False
    reduced_mobility: bool = False
    thrombophilia: bool = False
    recent_trauma_surgery: bool = False
    age_ge_70: bool = False
    heart_respiratory_failure: bool = False
    acute_mi_stroke: bool = False
    acute_infection_rheumatologic: bool = False
    bmi_ge_30: bool = False
    hormonal_treatment: bool = False


class Abcd2Request(StrictRequestModel):
    age_ge_60: bool = False
    bp_ge_140_90: bool = False
    unilateral_weakness: bool = False
    speech_disturbance: bool = False
    duration_ge_60: bool = False
    duration_10_59: bool = False
    diabetes: bool = False


class MorseFallRequest(StrictRequestModel):
    history_of_falling: Literal[0, 25] = 0
    secondary_diagnosis: Literal[0, 15] = 0
    ambulatory_aid: Literal[0, 15, 30] = 0
    intravenous: Literal[0, 20] = 0
    gait: Literal[0, 10, 20] = 0
    mental_status: Literal[0, 15] = 0


class MetricRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    metric: Literal[
        "bp", "weight", "glucose", "temperature", "heart_rate", "spo2",
        "waist", "sleep", "steps", "water", "phq9", "gad7", "cat", "ess",
        "auditc", "mmrc"
    ]
    value1: float
    value2: Optional[float] = None
    measured_at: str = Field("", max_length=40, description="测量时间（ISO）")
    context: str = Field(
        "", max_length=20,
        description="测量情境：bp=morning/evening，glucose=fasting/postprandial/bedtime/random",
    )
    note: str = Field("", max_length=300)


class QuickParseRequest(StrictRequestModel):
    text: str = Field(
        ..., min_length=1, max_length=120,
        description="一句话健康记录，如：血压 150/95 早上",
    )


class MetricUpdateRequest(ProfileScopedRequestModel):
    """部分更新健康指标：只修改请求里显式给出的字段。"""

    profile: Optional[str] = Field(None, max_length=40)
    metric: Optional[Literal[
        "bp", "weight", "glucose", "temperature", "heart_rate", "spo2",
        "waist", "sleep", "steps", "water", "phq9", "gad7", "cat", "ess",
        "auditc", "mmrc"
    ]] = None
    value1: Optional[float] = None
    value2: Optional[float] = None
    measured_at: Optional[str] = Field(None, max_length=40)
    context: Optional[str] = Field(None, max_length=20)
    note: Optional[str] = Field(None, max_length=300)






class MedicationRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    name: str = Field(..., min_length=1, max_length=120)
    dose: str = Field("", max_length=60, description="剂量，如 5 mg")
    frequency: str = Field("", max_length=60, description="频次，如 每日一次")
    note: str = Field("", max_length=300)
    active: bool = True
    stock: Optional[float] = Field(
        None, ge=0, le=1000000, description="剩余库存；空表示不管理库存"
    )
    stock_unit: str = Field("", max_length=10, description="库存单位，如 片")
    low_stock_threshold: float = Field(
        0, ge=0, le=1000000, description="低库存阈值"
    )
    expiry_date: str = Field(
        "", max_length=40, description="有效期 YYYY-MM-DD"
    )
    started_at: str = Field("", max_length=40, description="开始用药日期")
    stopped_at: str = Field("", max_length=40, description="停药日期")
    stop_reason: str = Field("", max_length=200, description="停药原因")


class MedicationLogRequest(StrictRequestModel):
    taken_at: str = Field("", max_length=40, description="服用时间（ISO），默认当前时间")
    note: str = Field("", max_length=300)


class MedicationSkipRequest(StrictRequestModel):
    reason: Literal[
        "forget", "side_effect", "worry_side_effect",
        "cost", "inconvenient", "other",
    ] = Field(..., description="未服原因")
    skipped_at: str = Field(
        "", max_length=40, description="未服时间（ISO），默认当前时间"
    )
    note: str = Field("", max_length=300)


class MedicationUpdateRequest(ProfileScopedRequestModel):
    """部分更新用药记录：未给出的字段保持原值。"""

    profile: Optional[str] = Field(None, max_length=40)
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    dose: Optional[str] = Field(None, max_length=60)
    frequency: Optional[str] = Field(None, max_length=60)
    note: Optional[str] = Field(None, max_length=300)
    active: Optional[bool] = None
    stock: Optional[float] = Field(None, ge=0, le=1000000)
    stock_unit: Optional[str] = Field(None, max_length=10)
    low_stock_threshold: Optional[float] = Field(None, ge=0, le=1000000)
    expiry_date: Optional[str] = Field(None, max_length=40)
    started_at: Optional[str] = Field(None, max_length=40)
    stopped_at: Optional[str] = Field(None, max_length=40)
    stop_reason: Optional[str] = Field(None, max_length=200)


class VaccinationRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    vaccine_name: str = Field(..., min_length=1, max_length=80)
    dose_number: int = Field(1, ge=1, le=20, description="第几剂")
    vaccinated_at: str = Field("", max_length=40, description="接种日期")
    next_due: str = Field("", max_length=40, description="下一剂应种日期")
    note: str = Field("", max_length=300)


class VaccinationUpdateRequest(ProfileScopedRequestModel):
    """部分更新疫苗接种记录：未给出的字段保持原值。"""

    profile: Optional[str] = Field(None, max_length=40)
    vaccine_name: Optional[str] = Field(None, min_length=1, max_length=80)
    dose_number: Optional[int] = Field(None, ge=1, le=20)
    vaccinated_at: Optional[str] = Field(None, max_length=40)
    next_due: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=300)


class AppointmentRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    title: str = Field(..., min_length=1, max_length=120)
    department: str = Field("", max_length=60, description="科室")
    doctor: str = Field("", max_length=60, description="医生")
    location: str = Field("", max_length=60, description="就诊地点")
    scheduled_at: str = Field(
        ..., min_length=8, max_length=40, description="就诊时间"
    )
    status: str = Field("upcoming", max_length=20)
    note: str = Field("", max_length=300)


class AppointmentUpdateRequest(ProfileScopedRequestModel):
    """部分更新就诊预约：未给出的字段保持原值。"""

    profile: Optional[str] = Field(None, max_length=40)
    title: Optional[str] = Field(None, min_length=1, max_length=120)
    department: Optional[str] = Field(None, max_length=60)
    doctor: Optional[str] = Field(None, max_length=60)
    location: Optional[str] = Field(None, max_length=60)
    scheduled_at: Optional[str] = Field(None, min_length=8, max_length=40)
    status: Optional[str] = Field(None, max_length=20)
    note: Optional[str] = Field(None, max_length=300)


class LabResultRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    panel: str = Field("", max_length=60, description="化验分组，如肝功能")
    item: str = Field(..., min_length=1, max_length=80, description="化验项目")
    value: float = Field(..., ge=-1000000000, le=1000000000)
    unit: str = Field("", max_length=20)
    ref_low: Optional[float] = Field(None, ge=-1000000000, le=1000000000)
    ref_high: Optional[float] = Field(None, ge=-1000000000, le=1000000000)
    tested_at: str = Field("", max_length=40, description="检测时间")
    lab_name: str = Field("", max_length=80, description="化验机构")
    note: str = Field("", max_length=300)


class LabResultUpdateRequest(ProfileScopedRequestModel):
    """部分更新化验结果：未给出的字段保持原值。"""

    profile: Optional[str] = Field(None, max_length=40)
    panel: Optional[str] = Field(None, max_length=60)
    item: Optional[str] = Field(None, min_length=1, max_length=80)
    value: Optional[float] = Field(None, ge=-1000000000, le=1000000000)
    unit: Optional[str] = Field(None, max_length=20)
    ref_low: Optional[float] = Field(None, ge=-1000000000, le=1000000000)
    ref_high: Optional[float] = Field(None, ge=-1000000000, le=1000000000)
    tested_at: Optional[str] = Field(None, max_length=40)
    lab_name: Optional[str] = Field(None, max_length=80)
    note: Optional[str] = Field(None, max_length=300)


class AllergyRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    substance: str = Field(..., min_length=1, max_length=80, description="过敏原")
    reaction: str = Field("", max_length=120, description="过敏反应")
    severity: str = Field("moderate", max_length=20)
    kind: str = Field("drug", max_length=20)
    active: bool = True
    noted_at: str = Field("", max_length=40, description="发现时间")
    note: str = Field("", max_length=300)


class AllergyUpdateRequest(ProfileScopedRequestModel):
    """部分更新过敏史：未给出的字段保持原值。"""

    profile: Optional[str] = Field(None, max_length=40)
    substance: Optional[str] = Field(None, min_length=1, max_length=80)
    reaction: Optional[str] = Field(None, max_length=120)
    severity: Optional[str] = Field(None, max_length=20)
    kind: Optional[str] = Field(None, max_length=20)
    active: Optional[bool] = None
    noted_at: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=300)


class CareItemRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    title: str = Field(..., min_length=1, max_length=120)
    interval_days: int = Field(30, ge=1, le=3650)
    last_done_at: str = Field("", max_length=40)
    next_due_at: str = Field("", max_length=40)
    note: str = Field("", max_length=300)
    active: bool = True


class CareItemUpdateRequest(ProfileScopedRequestModel):
    """部分更新复查计划：未给出的字段保持原值。"""

    profile: Optional[str] = Field(None, max_length=40)
    title: Optional[str] = Field(None, min_length=1, max_length=120)
    interval_days: Optional[int] = Field(None, ge=1, le=3650)
    last_done_at: Optional[str] = Field(None, max_length=40)
    next_due_at: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=300)
    active: Optional[bool] = None


class CareDoneRequest(StrictRequestModel):
    done_at: str = Field("", max_length=40)


class VisitRecordRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40)
    appointment_id: int = Field(0, ge=0, le=MAX_SQLITE_INT)
    visit_date: str = Field("", max_length=40)
    department: str = Field("", max_length=60)
    doctor: str = Field("", max_length=60)
    facility: str = Field("", max_length=80)
    diagnosis: str = Field("", max_length=300)
    advice: str = Field("", max_length=1000)
    prescription: str = Field("", max_length=1000)
    next_followup_date: str = Field("", max_length=40)
    note: str = Field("", max_length=300)


class VisitRecordUpdateRequest(ProfileScopedRequestModel):
    profile: Optional[str] = Field(None, max_length=40)
    appointment_id: Optional[int] = Field(None, ge=0, le=MAX_SQLITE_INT)
    visit_date: Optional[str] = Field(None, max_length=40)
    department: Optional[str] = Field(None, max_length=60)
    doctor: Optional[str] = Field(None, max_length=60)
    facility: Optional[str] = Field(None, max_length=80)
    diagnosis: Optional[str] = Field(None, max_length=300)
    advice: Optional[str] = Field(None, max_length=1000)
    prescription: Optional[str] = Field(None, max_length=1000)
    next_followup_date: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=300)


class ConditionRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40)
    name: str = Field(..., min_length=1, max_length=120)
    icd10: str = Field("", max_length=20)
    diagnosed_at: str = Field("", max_length=40)
    status: str = Field("active", max_length=20)
    severity: str = Field("moderate", max_length=20)
    note: str = Field("", max_length=300)


class ConditionUpdateRequest(ProfileScopedRequestModel):
    profile: Optional[str] = Field(None, max_length=40)
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    icd10: Optional[str] = Field(None, max_length=20)
    diagnosed_at: Optional[str] = Field(None, max_length=40)
    status: Optional[str] = Field(None, max_length=20)
    severity: Optional[str] = Field(None, max_length=20)
    note: Optional[str] = Field(None, max_length=300)


class SymptomRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    symptom: str = Field(..., min_length=1, max_length=120)
    severity: int = Field(..., ge=0, le=10, description="严重程度 0–10")
    recorded_at: str = Field("", max_length=40, description="记录时间（ISO）")
    note: str = Field("", max_length=300)


class SymptomUpdateRequest(ProfileScopedRequestModel):
    """部分更新症状记录：未给出的字段保持原值。"""

    profile: Optional[str] = Field(None, max_length=40)
    symptom: Optional[str] = Field(None, min_length=1, max_length=120)
    severity: Optional[int] = Field(None, ge=0, le=10)
    recorded_at: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=300)


class MetricTargetRequest(ProfileScopedRequestModel):
    profile: str = Field("", max_length=40, description="关联的患者档案名称")
    metric: Literal[
        "bp", "weight", "glucose", "temperature", "heart_rate", "spo2",
        "waist", "sleep", "steps", "water", "phq9", "gad7", "cat", "ess",
        "auditc", "mmrc"
    ]
    value1: float = Field(
        ...,
        description=(
            "目标值（默认上限；血氧/睡眠/步数/饮水量为下限，血压为收缩压）"
        ),
    )
    value2: Optional[float] = Field(None, description="血压目标舒张压")


class UpdateDocumentRequest(StrictRequestModel):
    content: str = Field(..., min_length=1)


# ===== 应用状态 =====

class AppState:
    """持有全局单例，避免每个请求重复初始化 Agent 和向量库。"""

    def __init__(self):
        self.coordinator = None
        self.lock = asyncio.Lock()  # Swarm 复用 Worker 实例，请求串行化
        # 知识库读写/重建单独一把锁：重建可能耗时数十秒，
        # 不应阻塞正在进行或排队的会诊
        self.kb_lock = asyncio.Lock()
        self.kb_status = "pending"  # pending | loading | ready | failed
        self.kb_error: Optional[str] = None
        self.startup_error: Optional[str] = None
        self.warmup_task = None

    def get_coordinator(self):
        if self.coordinator is None:
            from swarm import SwarmCoordinator
            coordinator = SwarmCoordinator(enable_swarm=True)
            self.coordinator = coordinator
            # 启动时失败、后续懒加载成功：清除错误状态，/api/status 恢复 ok
            self.startup_error = None
        return self.coordinator

    def set_kb_ready(self) -> None:
        """知识库可用：清除历史错误，/api/status 不再提示失败。"""
        self.kb_status = "ready"
        self.kb_error = None

    def set_kb_failed(self, error: Any) -> None:
        """知识库不可用：记录脱敏后的错误供 /api/status 展示。"""
        self.kb_status = "failed"
        self.kb_error = redact_secrets(str(error))[:300]

    async def warm_up(self):
        """预加载 embedding 模型和知识库，避免第一条提问等待过久。"""
        self.kb_status = "loading"
        try:
            await asyncio.to_thread(self._load_kb_sync)
            self.set_kb_ready()
            logger.info("知识库预热完成")
        except Exception as e:
            self.set_kb_failed(e)
            logger.error(f"知识库预热失败: {e}")

    @staticmethod
    def _load_kb_sync():
        from knowledge.milvus_kb import MedicalKnowledgeBase
        kb = MedicalKnowledgeBase()
        kb.count_documents()
        return kb


state = AppState()

#: SSE 等锁：单次等待切片与总等待上限
STREAM_LOCK_ACQUIRE_SECONDS = 10
STREAM_LOCK_TIMEOUT_SECONDS = 300


async def auto_archive_sessions() -> None:
    """按 MEDIX_AUTO_ARCHIVE_DAYS 自动归档旧会话（不删除）。"""
    days = get_auto_archive_days()
    if days <= 0:
        return
    try:
        from memory import get_session_store

        count = await asyncio.to_thread(
            get_session_store().archive_older_than, days
        )
        if count:
            logger.info(f"自动归档 {count} 个超过 {days} 天的会话")
    except Exception as e:
        logger.warning(f"自动归档旧会话失败: {e}")


AUTO_ARCHIVE_INTERVAL_SECONDS = 6 * 60 * 60


async def auto_archive_loop() -> None:
    """定期执行自动归档；只在启动时执行一次会让长期运行的实例漏掉归档。"""
    while True:
        await auto_archive_sessions()
        await asyncio.sleep(AUTO_ARCHIVE_INTERVAL_SECONDS)


#: 备份导出与写文件共用的进程内互斥：两个手动/自动备份并发时，
#: 各自持有一份完整 payload 与编码缓冲，内存峰值会翻倍
_backup_job_lock = threading.Lock()

#: 自动备份最近一次运行状态，供 /api/status 展示失败告警
_auto_backup_state: Dict[str, Any] = {
    "last_attempt_at": "",
    "last_success_at": "",
    "last_error": "",
    "consecutive_failures": 0,
}


def _run_backup_job():
    """在备份互斥内完成「目录预检 + 整库导出 + 原子写入」。"""
    from core.backup import create_backup, ensure_backup_target_ready
    from memory import get_session_store

    with _backup_job_lock:
        # 先确认目录可写：不可写时不要先做整库导出（会长时间占住
        # 数据库全局锁），移动盘断开/只读目录/磁盘满都应快速失败
        ensure_backup_target_ready()
        payload = get_session_store().export_data()
        return create_backup(payload)


def _run_export_locked():
    """导出整库；与备份共用互斥，避免两个大导出同时占满内存。"""
    from memory import get_session_store

    with _backup_job_lock:
        return get_session_store().export_data()


def _backup_retry_delay(failures: int, interval: float) -> float:
    """自动备份失败后的重试间隔：指数退避，最长 24 小时。"""
    delay = 3600.0 * (2 ** min(max(failures - 1, 0), 5))
    return max(3600.0, min(delay, min(interval, 24 * 3600)))


async def auto_backup_once():
    """执行一次本地备份；未配置间隔时返回 None。"""
    from core.backup import get_auto_backup_hours

    if get_auto_backup_hours() <= 0:
        return None
    return await asyncio.to_thread(_run_backup_job)


def auto_backup_wait_seconds(hours: int) -> float:
    """距下一份自动备份还需等待的秒数；没有备份或已到期返回 0。"""
    from core.backup import (
        FUTURE_MTIME_TOLERANCE_SECONDS,
        list_backups,
    )

    now = time.time()
    interval = hours * 3600
    future_count = 0
    usable_mtimes = []
    for path in list_backups():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime - now > FUTURE_MTIME_TOLERANCE_SECONDS:
            # 时钟回拨或备份来自快时钟机器：这类时间戳不能当作
            # 「刚备份过」，否则循环会一直空转到墙钟追平（可长达数月）
            future_count += 1
            continue
        usable_mtimes.append(mtime)
    if not usable_mtimes:
        if future_count:
            logger.warning(
                "检测到备份文件时间戳晚于系统时钟，立即执行一次自动备份"
            )
        return 0.0
    age = now - max(usable_mtimes)
    # 文件时间戳精度可能让 age 略小于 0，等待时间不应超过一个间隔
    return min(interval, max(0.0, interval - age))


async def auto_backup_loop() -> None:
    """按 MEDIX_AUTO_BACKUP_HOURS 定期备份；关闭时每小时检查一次配置。"""
    from core.backup import get_auto_backup_hours

    while True:
        try:
            hours = get_auto_backup_hours()
            if hours <= 0:
                await asyncio.sleep(3600)
                continue
            interval = hours * 3600
            wait = await asyncio.to_thread(
                auto_backup_wait_seconds, hours
            )
            if wait > 0:
                # 进程重启不应额外生成备份，否则连续重启会把历史快照
                # 按份数挤出保留窗口，只剩同一天的重复文件
                await asyncio.sleep(wait)
                continue
            _auto_backup_state["last_attempt_at"] = datetime.now().isoformat(
                timespec="seconds"
            )
            failed = False
            try:
                path = await auto_backup_once()
                if path:
                    _auto_backup_state["last_success_at"] = (
                        datetime.now().isoformat(timespec="seconds")
                    )
                    _auto_backup_state["last_error"] = ""
                    _auto_backup_state["consecutive_failures"] = 0
                    logger.info(f"本地自动备份完成: {path}")
            except Exception as e:
                failed = True
                _auto_backup_state["consecutive_failures"] += 1
                _auto_backup_state["last_error"] = redact_secrets(
                    str(e)
                )[:300]
                logger.warning(f"本地自动备份失败: {e}")
            if failed:
                # 永久性失败（目录不可写、快照超限）若按小时无限重试，
                # 每次都会重新导出整库；改为指数退避，最长 24 小时
                await asyncio.sleep(_backup_retry_delay(
                    _auto_backup_state["consecutive_failures"], interval
                ))
            else:
                await asyncio.sleep(interval)
        except Exception as e:
            # 备份目录不可访问/配置异常不应让任务永久退出
            logger.warning(f"自动备份循环异常，稍后重试: {e}")
            await asyncio.sleep(3600)


async def record_audit(action: str, target: str = "", detail: str = "") -> None:
    """记录操作审计；审计失败不影响主流程。"""
    try:
        from memory import get_session_store

        await asyncio.to_thread(
            get_session_store().log_action, action, target, detail
        )
    except Exception as e:
        logger.warning(f"记录操作审计失败: {e}")


async def _link_patient_profile(
    session_id: str, raw_profile: str, since: str = ""
) -> None:
    """把已有会话关联到患者档案；失败只记日志，不影响会诊结果。

    since 为本次请求开始时间：档案在会诊进行中被删除时跳过绑定，
    避免把会话重新挂回已删除的患者。
    """
    profile = " ".join(str(raw_profile or "").split())
    if not profile:
        return
    try:
        from memory import get_session_store

        store = get_session_store()
        try:
            resolved = await asyncio.to_thread(
                store.resolve_profile_alias, profile
            )
            profile = resolved or profile
        except Exception:
            pass
        if since and await asyncio.to_thread(
            store.profile_deleted_since, profile, since
        ):
            # 认领也要释放：否则同一会话的下一轮会被残留认领解析回
            # 已删除档案，并重新绑定
            _release_profile_claim(session_id, profile)
            # 第182轮 [17]：会诊中途被删档的首轮会话按未指定档案落库，
            # 补打删除标记避免计入家庭总览/未指定用量
            await asyncio.to_thread(
                store.mark_session_deleted_profile, session_id
            )
            return
        # 删除之后才到达的请求：档案留有墓碑且未被真正重建时同样
        # 不能绑定（删除时按约定保留的健康数据不算重建）
        if await asyncio.to_thread(
            store.profile_rebinding_blocked, profile
        ):
            _release_profile_claim(session_id, profile)
            await asyncio.to_thread(
                store.mark_session_deleted_profile, session_id
            )
            return
        await asyncio.to_thread(
            store.set_session_profile, session_id, profile
        )
    except Exception as e:
        logger.warning(f"关联患者档案失败（忽略）: {redact_secrets(str(e))}")


_CSV_DANGEROUS_LEADING = ("=", "+", "-", "@", "\t", "\r")


def csv_safe_cell(value: Any) -> str:
    """防止 CSV 单元格被表格软件当作公式执行。

    以撇号开头的真实数据同样加一层撇号，保证导出→导入可无损还原。
    """
    text = str(value if value is not None else "")
    if text[:1] in _CSV_DANGEROUS_LEADING or text[:1] == "'":
        return "'" + text
    return text


def csv_restore_cell(value: Any) -> str:
    """还原导出时为防止公式执行而加上的前导撇号。"""
    text = str(value if value is not None else "")
    if text[:1] == "'" and (
        text[1:2] == "'" or text[1:2] in _CSV_DANGEROUS_LEADING
    ):
        return text[1:]
    return text


def _markdown_safe_line(value: Any) -> str:
    """把用户文本压成单行并转义 HTML，防止伪造章节或注入原始标签。"""
    line = str(value if value is not None else "")
    line = line.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return (
        line.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def csv_number(value: Any) -> str:
    """导出浮点数时保留可往返的精度（:g 会把大数/小数截成 6 位）。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return ""
    if not math.isfinite(number):
        return ""
    text = repr(number)
    if text.endswith(".0"):
        text = text[:-2]
    return text


#: CSV 状态列中明确表示"停用"的写法；空值与其他未知值按在用处理，
#: 避免把用户手写的变体（已停药/暂停等）误导入为在用药物
_CSV_INACTIVE_STATUS = {
    "停用", "已停用", "停用中", "已停药", "停药", "暂停", "已暂停",
    "停服", "已停服", "0", "false", "no", "否",
}


def csv_active_status(value: Any) -> bool:
    """解析 CSV 状态列：只有明确的停用值才视为停用，空值默认为在用。"""
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return True
    return text not in _CSV_INACTIVE_STATUS


#: CSV 导入模板：列名与导出文件保持一致，示例行帮助用户直接开始录入
CSV_IMPORT_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "metrics": {
        "headers": ["测量时间", "患者档案", "指标", "数值1", "数值2", "单位", "情境", "备注"],
        "example": [
            "2026-01-01T08:00", "妈妈", "血压", "130", "85", "mmHg", "晨起", "晨起测量",
        ],
    },
    "symptoms": {
        "headers": ["记录时间", "患者档案", "症状", "程度", "备注"],
        "example": [
            "2026-01-01T09:00", "妈妈", "头痛", "4", "休息后缓解",
        ],
    },
    "medications": {
        "headers": [
            "药物名称", "剂量", "频次", "患者档案", "状态", "备注",
            "库存", "库存单位", "低库存阈值", "有效期",
            "开始日期", "停药日期", "停药原因",
        ],
        "example": [
            "氨氯地平", "5 mg", "每日一次", "妈妈", "在用", "早餐后",
            "30", "片", "7", "2027-01-01", "2026-01-01", "", "",
        ],
    },
    "reminders": {
        "headers": ["到期日", "内容", "档案", "状态", "提前天数", "重复天数", "备注"],
        "example": [
            "2026-01-10", "复查血压", "妈妈", "待完成", "1", "0", "带上次化验单",
        ],
    },
    "lab-results": {
        "headers": [
            "检测时间", "患者档案", "分组", "项目", "数值", "单位",
            "参考下限", "参考上限", "化验机构", "备注",
        ],
        "example": [
            "2026-01-01T08:00", "妈妈", "肝功能", "ALT", "28", "U/L",
            "7", "40", "市医院检验科", "空腹",
        ],
    },
    "allergies": {
        "headers": [
            "过敏原", "患者档案", "过敏反应", "严重程度", "类型",
            "状态", "发现时间", "备注",
        ],
        "example": [
            "青霉素", "妈妈", "皮疹", "重度", "药物", "在用",
            "2020-05-01", "曾出现全身荨麻疹",
        ],
    },
}


def _convert_import_metric(
    metric: str, unit: str, value1: float, value2: Optional[float]
) -> Optional[Tuple[float, Optional[float]]]:
    """把导入行的单位换算为系统规范单位；未知单位返回 None。"""
    from memory.session_store import METRIC_TYPES

    canonical = METRIC_TYPES.get(metric, (None, "", None))[1]
    text = (
        str(unit or "")
        .strip()
        .lower()
        .replace(" ", "")
        .replace("℃", "°c")
        .replace("℉", "°f")
    )
    if not text or text == canonical.lower():
        return value1, value2

    identity = {
        "weight": {"kg", "千克", "公斤"},
        "waist": {"cm", "厘米"},
        "steps": {"步"},
        "water": {"ml", "毫升"},
        "temperature": {"°c", "c", "摄氏", "摄氏度", "celsius"},
        "glucose": {"mmol/l", "mmol", "毫摩尔/升"},
        "bp": {"mmhg", "毫米汞柱"},
        "heart_rate": {"次/分", "bpm", "/min", "次每分"},
        "spo2": {"%", "percent", "百分比"},
        "phq9": {"分"}, "gad7": {"分"}, "cat": {"分"},
        "ess": {"分"}, "auditc": {"分"}, "mmrc": {"级"},
    }
    if text in identity.get(metric, set()):
        return value1, value2

    if metric == "water":
        factor = {"l": 1000.0, "升": 1000.0, "公升": 1000.0}.get(text)
        if factor is None:
            return None
        return value1 * factor, value2

    if metric == "weight":
        factor = {
            "lb": 0.45359237, "lbs": 0.45359237, "磅": 0.45359237,
            "斤": 0.5, "g": 0.001, "克": 0.001,
        }.get(text)
        if factor is None:
            return None
        return (
            value1 * factor,
            value2 * factor if value2 is not None else None,
        )

    if metric == "waist":
        factor = {"in": 2.54, "inch": 2.54, "英寸": 2.54, "吋": 2.54}.get(
            text
        )
        if factor is None:
            return None
        return value1 * factor, value2

    if metric == "temperature":
        if text in {"°f", "f", "华氏", "华氏度", "fahrenheit"}:
            def to_celsius(value: float) -> float:
                return (value - 32) * 5 / 9

            return (
                to_celsius(value1),
                to_celsius(value2) if value2 is not None else None,
            )
        return None

    if metric == "glucose":
        if text in {"mg/dl", "mgdl", "毫克/分升"}:
            return value1 / 18.0182, value2
        return None

    if metric == "bp":
        if text in {"kpa", "千帕"}:
            factor = 7.50062
            return (
                value1 * factor,
                value2 * factor if value2 is not None else None,
            )
        return None

    return None


_RISK_LEVEL_WORD = (
    r"(中等风险|中等|中风险|紧急|高危|中危|低危"
    r"|高(?!血压|风险|危)|中(?!等|风险|危)|低(?!危|风险))"
)
_RISK_TAG_PATTERN = re.compile(
    r"(?:风险等级|风险程度|风险评级|综合风险|综合评估?风险|整体风险)"
    r"\s*[：:为是]\s*[\*「【\s]*" + _RISK_LEVEL_WORD
)
#: 无标签的「风险：X」只在句首/标点后成立，不能命中「出血风险：低」
_RISK_TAG_PATTERN_WEAK = re.compile(
    r"(?<![\u4e00-\u9fa5])风险\s*[：:]\s*[\*「【\s]*"
    + _RISK_LEVEL_WORD
)
_RISK_KEYWORD_PATTERNS = (
    (
        "high",
        re.compile(
            r"高风险(?!人群|因素|行为|职业|活动|运动|食物|饮食|地区"
            r"|场所|场景|暴露|接触|结节|病灶|病变|药物|药品|用药|操作"
            r"|手术|妊娠|孕|分级|治疗|科室|门诊|筛查|检查|新生儿|症状"
            r"|信号|表现|征象|指征|因素|性?(?:行为|接触|伴侣|活动))"
            r"|高度风险(?!人群|因素|行为|职业|活动|食物|饮食|药物|药品"
            r"|用药|操作|手术|妊娠|孕|分级|治疗|科室|门诊|筛查|检查"
            r"|新生儿|症状|信号|表现|征象|指征|性?(?:行为|接触|伴侣|活动))"
            r"|高危(?!人群|因素|型|妊娠|儿|药品|操作|筛查|病变|HPV|hpv"
            r"|产科|孕|分级|药物|治疗|科室|门诊|新生儿"
            # 对象名词后缀不是等级判定（第一百一十七轮 [5]）
            r"|行为|职业|活动|运动|食物|饮食|地区|场所|场景|暴露|接触"
            r"|结节|病灶|症状|信号|征象|指征|性?(?:行为|接触|伴侣|活动))"
        ),
    ),
    (
        "medium",
        re.compile(
            r"中风险(?!人群|因素|行为|食物|饮食|结节|病灶|病变"
            r"|性?(?:行为|接触|伴侣|活动))"
            r"|中等风险(?!人群|因素|行为|食物|饮食|结节|病灶|病变"
            r"|性?(?:行为|接触|伴侣|活动))"
            r"|中危(?!人群|因素|行为|食物|饮食|结节|病灶|病变|症状"
            r"|信号|表现|征象|指征|性?(?:行为|接触|伴侣|活动))"
        ),
    ),
    (
        "low",
        re.compile(
            r"低风险(?!人群|因素|行为|食物|饮食|结节|病灶|病变|型"
            r"|HPV|hpv|性?(?:行为|接触|伴侣|活动))"
            r"|风险较低|风险不高"
            r"|低危(?!人群|因素|行为|食物|饮食|结节|病灶|病变|操作"
            r"|型|HPV|hpv"
            r"|症状|信号|表现|征象|指征|性?(?:行为|接触|伴侣|活动))"
        ),
    ),
)
_RISK_NEGATION_PATTERN = re.compile(
    r"(?:不属于|不是|并非|排除|未见|没有|无明显|无|非|不)"
    r"(?:明显|任何|明确|相关|特殊)?\s*$"
)
#: 谓词间隔否定：「未发现高危表现」「未达到高危标准」「不符合高危特征」
#: 「不支持高危诊断」都是安抚表述；「不能排除高危」仍按高危处理
_RISK_PREDICATE_NEGATION = re.compile(
    r"(?:未|没有?|不|无|无法|不能)"
    r"(?:发现|出现|达到|符合|支持|满足|存在)"
    # 允许「任何/明显」等填充词，但窗口内不能出现其它等级词：
    # 「未发现任何高危表现」按否定，「不符合低危标准属于高危」仍
    # 按高危（等级词阻断窗口）
    r"(?:(?!(?:高危|中危|低危|紧急|风险|等级))"
    r"[^，。；,;\n]){0,6}$"
)
#: 「不排除/不能排除/未排除高危」是双重否定，表示风险仍然存在
_RISK_RULE_OUT_PATTERN = re.compile(
    r"(?:不|不能|无法|难以|未能|未|没有?)\s*(?:完全|明确|彻底)?\s*排除\s*$"
)
_RISK_TAG_LEVELS = {
    "紧急": "emergency",
    "高危": "high",
    "高": "high",
    "中危": "medium",
    "中等风险": "medium",
    "中等": "medium",
    "中风险": "medium",
    "中": "medium",
    "低危": "low",
    "低": "low",
}
RISK_LEVEL_LABELS = {
    "emergency": "紧急",
    "high": "高危",
    "medium": "中危",
    "low": "低危",
}

#: 风险从低到高的排序，用于「中危及以上」等筛选
RISK_LEVEL_ORDER = {"": 0, "low": 1, "medium": 2, "high": 3, "emergency": 4}
RISK_FILTER_VALUES = {"medium", "high", "emergency"}


def _risk_at_least(level: str, threshold: str) -> bool:
    return RISK_LEVEL_ORDER.get(level, 0) >= RISK_LEVEL_ORDER[threshold]


def _risk_invisible_char(ch: str) -> bool:
    """风险文本中的不可见/零宽字符（按 Unicode 类别判定）。

    枚举黑名单永远漏字：tag 字符、变体选择符、组合符、双向控制
    都属于 Cf/Mn/Me/Cs/Co 等类别，这里按类别整族剥离，另补
    Cn 区间（U+2065 等）与 Hangul/盲文填充符
    （第一百六十九轮 [16]）。
    """
    category = unicodedata.category(ch)
    if category in ("Cf", "Cs", "Co", "Mn", "Me"):
        return True
    if category == "Cc":
        return ch != "\n"
    code = ord(ch)
    return (
        ch in "\u3164\uffa0\u2800\u115f\u1160"
        or 0x2060 <= code <= 0x206F
        or 0xE0000 <= code <= 0xE0FFF
        or 0xFFF0 <= code <= 0xFFFF
    )


def _normalize_risk_text(content: str) -> str:
    """归一风险文本：全角转半角，去掉等级词与对象词之间的空白。

    「低危 HPV」「低危 结节」「高危ＨＰＶ」都要能命中对象名词
    守卫（第一百二十一轮 [11]、第一百二十二轮 [12]）。
    """
    text = unicodedata.normalize("NFKC", str(content or ""))
    # 各种 Unicode 行分隔符先统一成 \n：裸 CR/VT/FF/NEL 原本会被
    # 当作控制字符删除、U+2028/U+2029 被当作普通空白合并，跨行
    # 仍会拼出「高危/低危」（第一百七十一轮 [13]）
    text = re.sub(r"[\r\v\f\u0085\u2028\u2029]", "\n", text)
    # 零宽/不可见字符同样不能隔开等级词与对象名词：按 Unicode
    # 类别整族剥离（第一百六十六轮 [8]、第一百六十九轮 [16]）
    text = "".join(
        ch for ch in text if not _risk_invisible_char(ch)
    )
    # 换行只在等级词紧邻行尾时合并：「低危\n结节」的对象名词
    # 守卫仍要命中；普通词跨行不合并，避免「血压高\n危险分层」
    # 拼出「高危」（第一百六十六轮 [8]、第一百七十轮 [4]）
    text = re.sub(
        r"(低危|中危|高危|极高危|低风险|中风险|高风险)"
        r"[^\S\n]*\n+[^\S\n]*(?=[一-鿿A-Za-z])",
        r"\1",
        text,
    )
    # 只合并同一行内的中西文间隔
    text = re.sub(
        r"(?<=[一-鿿])[^\S\n]+(?=[A-Za-z])"
        r"|(?<=[A-Za-z])[^\S\n]+(?=[一-鿿])",
        "",
        text,
    )
    return re.sub(
        r"(?<=[一-鿿])[^\S\n]+(?=[一-鿿])",
        "",
        text,
    )


def _risk_tag_level(content: str) -> str:
    """带「风险等级：X」标签的显式分级；无标签返回空字符串。"""
    content = _normalize_risk_text(content)
    if re.search(r"风险等级\s*[：:]\s*[\s*「【]*不确定", content):
        return ""
    tagged = _RISK_TAG_PATTERN.search(content)
    if tagged:
        return _RISK_TAG_LEVELS.get(tagged.group(1), "")
    weak = _RISK_TAG_PATTERN_WEAK.search(content)
    if weak:
        return _RISK_TAG_LEVELS.get(weak.group(1), "")
    return ""


def parse_risk_level(text: str) -> str:
    """从会诊意见中提取风险等级；无法判断时返回空字符串。"""
    content = _normalize_risk_text(text)
    if not content:
        return ""
    # 「风险等级：**不确定**」先于标签解析：不能把后面的具体风险
    # （低血糖风险：低）当成整体分级（第一百二十轮 [5]）
    if re.search(r"风险等级\s*[：:]\s*[\s*「【]*不确定", content):
        return ""
    tagged = _risk_tag_level(content)
    if tagged:
        return tagged
    for level, pattern in _RISK_KEYWORD_PATTERNS:
        for match in pattern.finditer(content):
            prefix = content[max(0, match.start() - 12):match.start()]
            # 「不排除高危」= 高危仍有可能，不能按否定跳过
            if _RISK_RULE_OUT_PATTERN.search(prefix):
                return level
            if _RISK_NEGATION_PATTERN.search(prefix):
                continue
            if _RISK_PREDICATE_NEGATION.search(prefix):
                continue
            return level
    return ""


def _latest_parseable_risk(
    answers: Any, start: str = "", end: str = ""
) -> Dict[str, Dict[str, Any]]:
    """按档案取窗口内最近一条能解析出等级的风险答复。

    普通追问里的「请紧急就医」「高危人群」解析不出等级，不能因此
    丢弃更早一条真正的分级答复；同一档案按消息时间取最新一条。
    """
    result: Dict[str, Dict[str, Any]] = {}
    for item in answers or []:
        if not isinstance(item, dict):
            continue
        profile_key = str(item.get("profile") or "")
        day = str(item.get("answered_at") or "")[:10]
        if not day or (start and day < start) or (end and day > end):
            continue
        content = str(item.get("content") or "")
        level = parse_risk_level(content)
        if not level:
            continue
        # 良性/科普答复里的「低危结节/高危行为」已被关键词守卫
        # 解析为空，不会参与比较；仍按最新一条可解析答复取级
        # （第一百一十七轮 [5]）
        message_id = int(item.get("message_id") or 0)
        stamp = str(item.get("answered_at") or "")
        best = result.get(profile_key)
        if best is None or (stamp, message_id) > (
            best.get("_stamp", ""),
            best["message_id"],
        ):
            # 恢复备份后 message_id 与时间顺序可能相反：按完整时间
            # 比较，id 只作同秒兜底（第一百二十二轮 [7]）
            result[profile_key] = {
                "risk": level,
                "answered_at": day,
                "message_id": message_id,
                "_stamp": stamp,
            }
    return result


def _normalized_profile_key(value: Any) -> str:
    """与写入侧一致地规范化档案名，避免首尾/连续空格导致过滤丢数据。"""
    from memory.session_store import _normalize_profile_name

    return _normalize_profile_name(value)


def _patch_payload(
    model: Any, nullable: Tuple[str, ...] = ()
) -> Dict[str, Any]:
    """PATCH 请求体：显式 null 视为未提供，除非字段本身允许清空。

    客户端把可选字段统一序列化为 null 很常见（如 {"active": null}），
    直接合并会静默停用过敏/用药，或把日期重置为今天。确需清空的字段
    用空字符串表达；库存等允许置空的数值字段列在 nullable 中。
    """
    allowed = set(nullable)
    return {
        key: value
        for key, value in model.model_dump(exclude_unset=True).items()
        if value is not None or key in allowed
    }


def _streak_info(days: List[str]) -> Dict[str, Any]:
    """按有记录的日期列表计算连续记录信息。"""
    from datetime import date

    today = datetime.now().date()
    today_key = today.isoformat()
    day_set = {
        str(day) for day in days
        if day and str(day) <= today_key
    }
    recorded_today = today_key in day_set
    cursor = today if recorded_today else today - timedelta(days=1)
    current = 0
    while cursor.isoformat() in day_set:
        current += 1
        cursor -= timedelta(days=1)
    best = 0
    run = 0
    prev = None
    for day in sorted(day_set):
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            continue
        if prev is not None and (parsed - prev).days == 1:
            run += 1
        else:
            run = 1
        best = max(best, run)
        prev = parsed
    cutoff = (today - timedelta(days=29)).isoformat()
    days_last_30 = sum(1 for day in day_set if day >= cutoff)
    return {
        "current": current,
        "best": best,
        "recorded_today": recorded_today,
        "days_last_30": days_last_30,
    }


MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_UPLOAD_BATCH_BYTES = MAX_UPLOAD_BYTES * 10
#: 就医资料附件：本机目录与允许的扩展名
ATTACHMENT_DIR = project_root / "data" / "attachments"


def _attachment_dir() -> Path:
    """附件目录跟随当前会话库：默认库仍使用 data/attachments。

    使用 MEDIX_SESSION_DB 切换数据库时，附件也必须跟随，否则孤儿清理
    会把另一数据库仍在引用的文件当成无主文件删除。
    """
    from core.storage_paths import attachment_dir_for_db
    from memory import get_session_store

    try:
        db_path = get_session_store().db_path
    except Exception:
        return ATTACHMENT_DIR
    try:
        return attachment_dir_for_db(Path(db_path))
    except Exception:
        return Path(db_path).parent / "attachments"


#: 复查模板与复诊安排都需要“检查后插入”，用进程内锁把整段串行化，
#: 避免两个标签页同时操作生成重复预约/计划
_TEMPLATE_APPLY_LOCK = threading.Lock()
_VISIT_FOLLOWUP_LOCK = threading.Lock()


def _with_visit_followup_lock(func, *args, **kwargs):
    """与「安排复诊」共用排程锁执行提醒写操作。

    排程流程在读取提醒与写回链接之间会复查提醒状态；提醒的完成/
    删除/改期若不入同一把锁，复查失败会被误判成「就诊不存在」并
    返回 404，链接也不写回。
    """
    with _VISIT_FOLLOWUP_LOCK:
        return func(*args, **kwargs)


def _import_data_locked(store: Any, payload: Any) -> Any:
    """导入与复诊排程/预约写操作串行，避免覆盖导入写回的复诊链接。"""
    with _VISIT_FOLLOWUP_LOCK:
        return store.import_data(payload)
MAX_ATTACHMENT_UPLOAD_BYTES = 10 * 1024 * 1024
# 图片在浏览器中解码后才占内存；限制像素规模，避免小文件解压炸弹
MAX_ATTACHMENT_PIXELS = 40_000_000
MAX_ATTACHMENT_EDGE = 20_000
# 导出附件包时的总字节上限，避免一次请求占用过多内存
MAX_ATTACHMENT_EXPORT_BYTES = 200 * 1024 * 1024


class AttachmentExportTooLarge(Exception):
    """附件包超出导出上限。"""
ATTACHMENT_MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}


def _request_content_length(request: Request) -> int:
    try:
        return max(0, int(request.headers.get("content-length") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _public_base_url(value: Any) -> Any:
    """去掉服务地址中可能携带的账号密码与查询参数后再对外展示。"""
    text = str(value or "")
    if not text:
        return value
    return sanitize_base_url(text)


def reminder_audit_target(reminder: Dict[str, Any]) -> str:
    """审计 target 只保留提醒 id，不写入提醒标题。"""
    return str(reminder.get("id") or "")


def _audit_profile_salt() -> str:
    """每安装独立的审计哈希盐，持久化在 app_state（不参与导出）。"""
    cached = str(getattr(state, "audit_profile_salt", "") or "")
    if cached:
        return cached
    stored = ""
    try:
        from memory import get_session_store

        store = get_session_store()
        stored = str(store.get_app_state("audit_profile_salt") or "")
        if not stored:
            stored = secrets.token_hex(32)
            store.set_app_state("audit_profile_salt", stored)
    except Exception:  # noqa: BLE001
        # 存储不可用时退回进程内随机盐：审计哈希仍不可反查，
        # 只是重启后同安装的摘要会变化
        stored = stored or secrets.token_hex(32)
    state.audit_profile_salt = stored
    return stored


def _profile_audit_key(profile: str) -> str:
    """档案审计目标用带盐短哈希：既不含姓名，也无法被字典反查。

    无盐 SHA-256 对中文姓名可离线穷举（家庭成员候选名有限），
    拿到导出文件即可还原姓名与对应操作；改用每安装独立随机盐，
    同一姓名在所有安装的摘要互不相同，导出间也无法关联。
    """
    from memory.session_store import _normalize_profile_name

    normalized = _normalize_profile_name(profile)
    if not normalized:
        return "未指定"
    digest = hmac.new(
        _audit_profile_salt().encode("utf-8"),
        normalized.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]
    return f"profile:{digest}"


class NoCacheStaticFiles(StaticFiles):
    """静态资源每次用 ETag 校验，避免升级后浏览器继续用旧 CSS/JS。"""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("MediX API 服务启动中...")
    # 只要导入不报错就说明依赖完整；真正的 LLM 调用失败会在请求时反馈
    try:
        state.get_coordinator()
    except Exception as e:
        state.startup_error = redact_secrets(str(e))
        # 不直接退出：首次请求会懒加载重试，后台维护任务也应继续运行
        logger.error(f"初始化失败（将在首次请求时重试）: {e}")
    # 只要启动时观察到 Mem0 key 就持久化「曾启用」：移除/吊销 key 后
    # 删除会话或档案仍需继续云端清理，不能依赖删除路径作为唯一写入点
    try:
        _coordinator = state.coordinator
        _memory = (
            getattr(_coordinator, "long_term_memory", None)
            if _coordinator is not None else None
        )
        if _memory is not None:
            _mark_memory_configured(_memory)
        elif (os.environ.get("MEM0_API_KEY") or "").strip():
            from memory import get_session_store

            get_session_store().set_app_state("mem0_configured", "1")
    except Exception as e:
        logger.warning(
            "记录长期记忆启用标记失败（忽略）: "
            f"{redact_secrets(str(e))}"
        )
    # 后台预热知识库，不阻塞服务启动；测试环境可跳过真实模型加载
    if str(os.environ.get("MEDIX_SKIP_WARMUP", "")).strip().lower() not in {
        "1", "true", "yes", "on"
    }:
        state.warmup_task = asyncio.create_task(state.warm_up())
    archive_task = asyncio.create_task(auto_archive_loop())
    backup_task = asyncio.create_task(auto_backup_loop())
    cleanup_task = asyncio.create_task(memory_cleanup_loop())
    try:
        yield
    finally:
        if state.warmup_task is not None:
            state.warmup_task.cancel()
            with suppress(asyncio.CancelledError):
                await state.warmup_task
            state.warmup_task = None
        archive_task.cancel()
        backup_task.cancel()
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await archive_task
        with suppress(asyncio.CancelledError, Exception):
            await backup_task
        with suppress(asyncio.CancelledError, Exception):
            await cleanup_task
        logger.info("MediX API 服务已停止")


_AUTH_ENABLED = bool((os.getenv("MEDIX_ACCESS_TOKEN") or "").strip())

app = FastAPI(
    title="MediX 多智能体医疗助手",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if _AUTH_ENABLED else "/docs",
    redoc_url=None if _AUTH_ENABLED else "/redoc",
    openapi_url=None if _AUTH_ENABLED else "/openapi.json",
)

# 前端加载和健康检查必须保持公开，其余 /api/* 在设置令牌后统一校验
PUBLIC_API_PATHS = {"/api/status"}
DOC_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
CHAT_PATHS = {"/api/chat", "/api/chat/stream"}
DIAGNOSE_PATHS = {"/api/diagnose/llm"}
KNOWLEDGE_WRITE_PATHS = {
    "/api/knowledge/rebuild",
    "/api/knowledge/upload",
    "/api/knowledge/upload-batch",
}
chat_limiter = SlidingWindowLimiter(get_rate_limit())
# 访问令牌错误尝试限制，避免局域网内暴力猜测
auth_failure_limiter = SlidingWindowLimiter(10, window=300)
#: 回环来源（含 ssh -R/socat 透明隧道）的令牌失败桶：不能完全豁免，
#: 否则隧道外的远程攻击者可无限在线猜解；阈值高于局域网以避免误伤
auth_failure_limiter_loopback = SlidingWindowLimiter(100, window=300)
#: IPv6 /64 轮换会把每 /64 的失败预算成倍放大（控制 /48 可获得
#: 数百个独立桶与独立闸门）：再加一道不按前缀分桶的全局预算，
#: 把在线猜解总数压回设计量级
auth_failure_limiter_ipv6_global = SlidingWindowLimiter(60, window=300)
#: 单个来源最多向 IPv6 全局预算贡献的失败数：一个 /64（或 ::1）
#: 打满自己的份额后不再累计，不能独占整份预算锁死其它 IPv6
#: 客户端的正确令牌；多源轮换仍受全局 60 次/5 分钟约束（第七十九轮）。
#: 计数挂在全局限量器实例上：测试替换全局限量器时单源额度同样重置，
#: 不会因模块级状态跨用例累计而改变计数
_AUTH_IPV6_SOURCE_BUDGET_LIMIT = 10


def _ipv6_source_budget_limiter(global_limiter=None):
    limiter_obj = (
        global_limiter
        if global_limiter is not None
        else auth_failure_limiter_ipv6_global
    )
    budget = getattr(limiter_obj, "_ipv6_source_budget", None)
    if budget is None:
        # 单源上限至少 10，并随全局阈值缩放为约 1/5：5 个 /64 的
        # 失败合计能触发全局预算，单个 /64 仍无法独占（第八十五轮）
        global_limit = getattr(limiter_obj, "limit", 0) or 0
        budget_limit = max(
            _AUTH_IPV6_SOURCE_BUDGET_LIMIT,
            int(math.ceil(global_limit / 5.0)),
        )
        budget = SlidingWindowLimiter(
            budget_limit, window=300
        )
        try:
            limiter_obj._ipv6_source_budget = budget
        except AttributeError:
            pass
    return budget
#: 第181轮 [6]：单个追加来源最多向「本机代理轮换总预算」贡献的失败数：
#: 单个 IPv6 /64 聚合桶（100 次失败）不能独占整份轮换预算，把其它
#: 前缀正确令牌的首次请求 429；多源轮换（伪造不同 IPv4）仍受总预算约束
_AUTH_ROTATION_SOURCE_BUDGET_LIMIT = 10


def _rotation_source_budget_limiter(loopback_limiter=None):
    limiter_obj = (
        loopback_limiter
        if loopback_limiter is not None
        else auth_failure_limiter_loopback
    )
    budget = getattr(limiter_obj, "_rotation_source_budget", None)
    if budget is None:
        global_limit = getattr(limiter_obj, "limit", 0) or 0
        budget_limit = max(
            _AUTH_ROTATION_SOURCE_BUDGET_LIMIT,
            int(math.ceil(global_limit / 10.0)),
        )
        budget = SlidingWindowLimiter(budget_limit, window=300)
        try:
            limiter_obj._rotation_source_budget = budget
        except AttributeError:
            pass
    return budget
#: 无法证明客户端地址时的令牌比较闸门：同一键用互斥锁真正串行，
#: 并发请求不能并行比较令牌；排队过深直接拒绝，避免锁被当 DoS 放大器
_AUTH_COMPARE_GATE_SECONDS = 0.2
_AUTH_COMPARE_GATE_MAX_KEYS = 4096
_AUTH_COMPARE_GATE_MAX_WAITING = 64
#: 单一来源最多占用的闸门槽位：共享 IPv6 /64 前缀内的一台设备不能
#: 用并发洪泛占满整条队列，让同前缀其它客户端的正确令牌被 429
#: 浏览器页面一次并发约 6–12 个请求：单源槽位留足余量，只有
#: 真正的洪水才会触发 429（总队列 64 仍是硬上限）
_AUTH_COMPARE_GATE_MAX_PER_SOURCE = 32
_auth_compare_gates: Dict[tuple, Dict[str, Any]] = {}
_auth_compare_gates_lock = threading.Lock()

#: 认证成功后的短期内存凭证：同一来源 + 同一令牌在有效期内免闸门。
#: 预锁定/失败桶锁定时只放行持有凭证的会话；新请求必须先经闸门完成
#: 一次（被限速的）令牌比较，避免「先比较再限流」形成全速在线猜解。
_KNOWN_TOKEN_PROOF_TTL = 300.0
_KNOWN_TOKEN_PROOF_MAX = 2048
_known_token_proofs: "OrderedDict[Tuple[str, str], float]" = OrderedDict()
_known_token_proofs_lock = threading.Lock()


def _token_proof_key(request: Request) -> Tuple[str, str]:
    token = request_token(request) or ""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return (_budget_source_key(request), digest)


def _token_proof_valid(request: Request) -> bool:
    """该来源最近是否已用同一令牌通过认证。"""
    if not get_access_token():
        return False
    key = _token_proof_key(request)
    now = time.monotonic()
    with _known_token_proofs_lock:
        expiry = _known_token_proofs.get(key)
        if expiry is None:
            return False
        if expiry <= now:
            _known_token_proofs.pop(key, None)
            return False
        _known_token_proofs.move_to_end(key)
        return True


def _remember_token_proof(request: Request) -> None:
    key = _token_proof_key(request)
    now = time.monotonic()
    with _known_token_proofs_lock:
        _known_token_proofs[key] = now + _KNOWN_TOKEN_PROOF_TTL
        _known_token_proofs.move_to_end(key)
        while len(_known_token_proofs) > _KNOWN_TOKEN_PROOF_MAX:
            _known_token_proofs.popitem(last=False)


async def _auth_sleep(seconds):
    # 第181轮复核 [CI]：认证闸门/退避统一睡眠入口。测试替换本函数即可
    # 观察睡眠时序，不必替换全局 asyncio.sleep（那会打乱 TestClient
    # 所在事件循环的内部等待，Linux Python 3.12 上空转刷出千万次调用）
    await asyncio.sleep(seconds)


async def _auth_compare_enter(key: str, source: str = ""):
    """进入同键比较闸门；排队过深返回 None（调用方回 429）。"""
    loop = asyncio.get_running_loop()
    map_key = (id(loop), key)
    with _auth_compare_gates_lock:
        if len(_auth_compare_gates) > _AUTH_COMPARE_GATE_MAX_KEYS:
            _auth_compare_gates.clear()
        gate = _auth_compare_gates.get(map_key)
        # 第193轮 CI：闸门以 id(loop) 为键，旧事件循环关闭后 id 可能
        # 被新循环复用（TestClient 未进入上下文时每个请求新建事件
        # 循环）；必须确认闸门属于当前存活的循环，否则新循环会继承
        # 残留的冷却/最小间隔并在冷却等待上空转
        if gate is not None:
            gate_loop_ref = gate.get("loop_ref")
            if gate_loop_ref is None or gate_loop_ref() is not loop:
                gate = None
        if gate is None:
            gate = {
                "lock": asyncio.Lock(),
                "waiting": 0,
                "loop_ref": weakref.ref(loop),
            }
            _auth_compare_gates[map_key] = gate
        if gate["waiting"] >= _AUTH_COMPARE_GATE_MAX_WAITING:
            return None
        if source:
            sources = gate.setdefault("sources", {})
            if sources.get(source, 0) >= (
                _AUTH_COMPARE_GATE_MAX_PER_SOURCE
            ):
                return None
            sources[source] = sources.get(source, 0) + 1
        gate["waiting"] += 1
    acquired = False
    handle = {"gate": gate, "source": source}

    def _release_source() -> None:
        if not source:
            return
        with _auth_compare_gates_lock:
            sources = gate.get("sources") or {}
            remaining = sources.get(source, 1) - 1
            if remaining > 0:
                sources[source] = remaining
            else:
                # 归零即删除：未认证请求轮换源地址不能无限撑大内存
                sources.pop(source, None)

    try:
        while True:
            await gate["lock"].acquire()
            acquired = True
            # 第181轮 [13] 及复核 [4]：聚合桶退避冷却按「触发退避的
            # 来源」记账，只延后同一攻击来源的下一次比较；等待在锁外
            # 进行，避免持锁睡眠阻塞同 /64 其它来源（例如持正确令牌
            # 但尚无凭证的新设备）
            if source:
                cooldowns = gate.get("cooldowns") or {}
                cooldown_until = cooldowns.get(source)
                if cooldown_until is not None:
                    cooldown_delay = cooldown_until - time.monotonic()
                    if cooldown_delay > 0:
                        gate["lock"].release()
                        acquired = False
                        await _auth_sleep(cooldown_delay)
                        continue
                    cooldowns.pop(source, None)
            # 与上一次比较至少间隔 0.2 秒；长时间空闲后的单个请求无需
            # 等待（round51 语义），并发/连续猜解被真正限速。
            # 第182轮 [5]：IPv6 /64 聚合桶退避期间同一闸门的所有来源
            # 共享退避间隔（min_interval），轮换 /64 内地址不能绕过
            # 5 秒冷却并行猜解；已持凭证的正确令牌用户不进闸门
            last = gate.get("last")
            min_interval = gate.get("min_interval") or 0.0
            interval_until = gate.get("interval_until")
            shared_interval = 0.0
            if min_interval:
                if interval_until is not None and (
                    time.monotonic() < interval_until
                ):
                    shared_interval = float(min_interval)
                elif interval_until is not None:
                    gate.pop("interval_until", None)
            compare_interval = max(
                _AUTH_COMPARE_GATE_SECONDS, shared_interval
            )
            if last is not None:
                delay = compare_interval - (
                    time.monotonic() - last
                )
                if delay > 0:
                    if shared_interval > _AUTH_COMPARE_GATE_SECONDS:
                        # 第182轮复核 [7]：共享退避等待在锁外进行，
                        # 不长期占用闸门与等待槽位，同 /64 其它请求
                        # （正确令牌新设备）可尽快进入比较；取消/异常
                        # 由外层 except 统一释放来源槽位与等待计数
                        gate["lock"].release()
                        acquired = False
                        await asyncio.sleep(delay)
                        continue
                    try:
                        await _auth_sleep(delay)
                    except BaseException:
                        # 客户端断开/任务取消时 sleep 会被取消：锁已获得，
                        # 必须释放，否则该来源键的后续请求会永久排队。
                        # 来源槽位由外层 except 统一释放一次，这里不能
                        # 重复释放（否则单源 32 槽上限会被绕过）
                        gate["lock"].release()
                        acquired = False
                        raise
            return handle
    except BaseException:
        if acquired:
            try:
                gate["lock"].release()
            except RuntimeError:
                pass
        else:
            _release_source()
        with _auth_compare_gates_lock:
            gate["waiting"] = max(0, gate["waiting"] - 1)
        raise


def _auth_compare_exit(handle) -> None:
    gate = (
        handle.get("gate")
        if isinstance(handle, dict) and "gate" in handle else handle
    )
    source = (
        handle.get("source", "")
        if isinstance(handle, dict) and "gate" in handle else ""
    )
    try:
        gate["lock"].release()
    finally:
        released_at = time.monotonic()
        gate["last"] = released_at
        shared_interval = (
            handle.get("shared_interval")
            if isinstance(handle, dict) and "gate" in handle
            else None
        )
        if shared_interval:
            # 第182轮 [5]：聚合桶退避冷却同时作用于整道闸门（同 /64
            # 所有来源），轮换地址不能并行化退避
            gate["min_interval"] = max(
                float(gate.get("min_interval") or 0.0),
                float(shared_interval),
            )
            gate["interval_until"] = released_at + float(shared_interval)
        if (
            isinstance(handle, dict)
            and handle.get("cooldown")
            and source
        ):
            # 第181轮 [13] 及复核 [4]：退避模式下的比较结束后只推进
            # 该来源的冷却时间，下次比较在闸门内等待冷却结束
            cooldowns = gate.setdefault("cooldowns", {})
            for stale_source in [
                key for key, until in cooldowns.items()
                if until <= released_at
            ]:
                cooldowns.pop(stale_source, None)
            if len(cooldowns) >= 256 and source not in cooldowns:
                cooldowns.clear()
            cooldowns[source] = released_at + float(handle["cooldown"])
        if source:
            with _auth_compare_gates_lock:
                sources = gate.get("sources") or {}
                remaining = sources.get(source, 1) - 1
                if remaining > 0:
                    sources[source] = remaining
                else:
                    sources.pop(source, None)
        with _auth_compare_gates_lock:
            gate["waiting"] = max(0, gate["waiting"] - 1)
_short_access_token_warned = False


def _warn_if_short_access_token() -> None:
    """令牌过短时提醒一次；不拒绝启动，避免影响已有部署。"""
    global _short_access_token_warned
    token = get_access_token()
    if (
        token
        and len(token) < 16
        and not _short_access_token_warned
    ):
        _short_access_token_warned = True
        logger.warning(
            "MEDIX_ACCESS_TOKEN 长度不足 16 个字符，容易被猜测，"
            "建议更换更长的随机令牌。"
        )


INSECURE_LAN_ENV = "MEDIX_ALLOW_INSECURE_LAN"


def _insecure_lan_allowed() -> bool:
    """是否显式允许在无访问令牌时暴露给非本机客户端。"""
    return (os.getenv(INSECURE_LAN_ENV) or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _is_loopback_host(host: str) -> bool:
    text = str(host or "").strip().lower()
    if text in ("localhost", "::1"):
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def check_bind_security(
    host: str, token: str, allow_insecure_lan: bool = False
) -> Optional[str]:
    """绑定非本机地址且未设置访问令牌时返回错误消息；可启动时返回 None。"""
    if token or allow_insecure_lan or _is_loopback_host(host):
        return None
    return (
        f"拒绝启动：绑定到 {host} 会向局域网暴露服务，但未设置 "
        "MEDIX_ACCESS_TOKEN。请设置访问令牌；仅在完全可信的内网使用时，"
        "可用 --allow-insecure-lan 或 MEDIX_ALLOW_INSECURE_LAN=1 显式放行。"
    )


# 自检端点会真实调用一次付费模型，单独限制频率
diagnose_limiter = SlidingWindowLimiter(5)
# 重建/上传会触发全量索引，限制频率避免放大资源消耗
knowledge_limiter = SlidingWindowLimiter(20)
# 附件单文件可达 10 MB，限制上传频率避免磁盘与内存被快速填满
attachment_limiter = SlidingWindowLimiter(30)
# 导出附件包可能读取大量文件，限制并发/频率
attachment_export_limiter = SlidingWindowLimiter(6)

SECURITY_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "frame-src 'self' blob:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


class _BodyTooLarge(Exception):
    """请求体超过路径允许的上限。"""


def _scope_route_path(scope: Dict[str, Any]) -> str:
    """去掉 root_path 后的路由路径（子路径部署时鉴权与限流仍能匹配）。

    必须与 Starlette 的 get_route_path 逐字一致：只有恰好等于 root
    或下一个字符是 "/" 时才截断，且不对 root 做任何归一化——
    uvicorn --root-path /medix/ 会把 path 拼成 "/medix//api/..."，
    若先把 root 裁成 "/medix"，截断后得到 "//api/..."，鉴权、CSRF
    与全部限流都会被跳过，而路由层仍按 Starlette 语义命中接口。
    root "/" 时 "/api/sessions" 不截断（Starlette 相同），
    "//api/sessions"（uvicorn 拼接产物）截一层后恢复为 "/api/..."。
    """
    path = str(scope.get("path") or "")
    root = str(scope.get("root_path") or "")
    if (
        root
        and path.startswith(root)
        and (path == root or path[len(root)] == "/")
    ):
        path = path[len(root):]
    return path or "/"


def _body_limit_for_path(path: str) -> int:
    if path == "/api/sessions/import":
        # 整库备份需要可恢复；仍设上限防止超大导入长期占住数据库锁
        return MAX_BACKUP_FILE_BYTES
    if path == "/api/knowledge/upload-batch":
        return MAX_UPLOAD_BATCH_BYTES + 1024 * 1024
    if path.startswith("/api/knowledge/upload"):
        return MAX_UPLOAD_BYTES + 1024 * 1024
    if path == "/api/attachments":
        return MAX_ATTACHMENT_UPLOAD_BYTES + 1024 * 1024
    if path.startswith("/api/knowledge/documents/"):
        # 在线编辑按 update_document 的 5MB 上限，额外预留 JSON 转义开销
        return MAX_UPLOAD_BYTES + 1024 * 1024
    if path.endswith("/import"):
        return MAX_UPLOAD_BYTES + 1024 * 1024
    if path in ("/api/chat", "/api/chat/stream"):
        # 问题上限 2000 字、上下文上限 8000 字，64KB 足够且能挡住灌入
        return 64 * 1024
    return 2 * 1024 * 1024


class BodySizeLimitMiddleware:
    """限制请求体大小：先看 Content-Length，再按实际接收字节兜底。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        limit = _body_limit_for_path(_scope_route_path(scope))
        headers = {
            key.decode("latin-1").lower(): value
            for key, value in (scope.get("headers") or [])
        }
        raw_length = headers.get("content-length")
        if raw_length:
            try:
                declared = int(raw_length)
            except (TypeError, ValueError):
                declared = 0
            if declared > limit:
                response = JSONResponse(
                    status_code=413, content={"detail": "请求体过大"}
                )
                return await response(scope, receive, send)

        received = 0
        too_large = False

        async def limited_receive():
            nonlocal received, too_large
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    too_large = True
                    raise _BodyTooLarge()
            return message

        response_sent = False

        async def guarded_send(message):
            nonlocal response_sent
            if too_large:
                # FastAPI 会把 receive 里的异常转成 400「解析请求体失败」，
                # 客户端无法区分超限与坏请求；这里统一改写为 413
                if response_sent:
                    return
                response_sent = True
                response = JSONResponse(
                    status_code=413, content={"detail": "请求体过大"}
                )
                await response(scope, receive, send)
                return
            if message.get("type") == "http.response.start":
                response_sent = True
            await send(message)

        try:
            return await self.app(scope, limited_receive, guarded_send)
        except _BodyTooLarge:
            if response_sent:
                return
            response_sent = True
            response = JSONResponse(
                status_code=413, content={"detail": "请求体过大"}
            )
            return await response(scope, receive, send)


app.add_middleware(BodySizeLimitMiddleware)


def _auth_global_budget_retry(request: Request) -> float:
    """闸门取得后复核 IPv6 全局失败预算。

    预算的检查发生在 ``await _auth_compare_enter`` 之前、计数在令牌
    比较之后：并发请求可以在计数落库前全部通过检查。这里在真正
    比较前再查一次（同一任务内无 await，检查与比较原子），把并发
    放大压回预算上限。
    """
    if not (
        _is_ipv6_source_key(_budget_source_key(request))
        or _forwarded_budget_unprovable(request)
    ):
        return 0.0
    blocked, retry = auth_failure_limiter_ipv6_global.is_blocked("ipv6")
    return retry if blocked else 0.0


def _auth_rate_limited_response(retry: float) -> JSONResponse:
    return add_security_headers(JSONResponse(
        status_code=429,
        content={
            "detail": "访问令牌错误次数过多，请稍后再试。",
            "code": "auth_rate_limited",
            "retry_after": round(retry, 1),
        },
        headers={"Retry-After": str(max(1, math.ceil(retry)))},
    ))


def add_security_headers(
    response: Response, include_csp: bool = True
) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if include_csp:
        response.headers.setdefault("Content-Security-Policy", SECURITY_CSP)
    return response


def _forwarded_address_unprovable(request: Request) -> bool:
    """受信代理解析出的地址是否来自客户端可影响的更左转发项。

    只有代理自己追加的最右地址才可证明归属；多级本机代理/L4 隧道
    下解析到的是客户端自带的左项，可逐请求轮换（第七十九轮）。
    """
    peer = request.client.host if request.client else ""
    return bool(
        _trust_proxy_headers()
        and _is_trusted_proxy_peer(peer)
        and _forwarded_client_address(request)
        and not _forwarded_appended_address(request)
    )


def _forwarded_address_declared_unresolved(request: Request) -> bool:
    """第196轮复核 [5]：受信代理声明了地址头但解析失败（unknown/畸形）
    且代理追加项不可证明；与「可解析但来自客户端左项」同属不可证明来源，
    同样计入 IPv6 全局失败预算。"""
    peer = request.client.host if request.client else ""
    return bool(
        _trust_proxy_headers()
        and _is_trusted_proxy_peer(peer)
        and not _forwarded_client_address(request)
        and not _forwarded_appended_address(request)
        and _has_forwarded_address_header(request)
    )


def _forwarded_budget_unprovable(request: Request) -> bool:
    """第196轮复核 [4][5]：全局失败预算需覆盖的来源不可证明情形。"""
    return (
        _forwarded_address_unprovable(request)
        or _forwarded_address_declared_unresolved(request)
    )


def _provable_client_key(request: Request) -> str:
    """限流分桶用的可证明来源键。

    地址不可证明时轮换它不能获得新的限流额度：退回可证明的 TCP
    对端桶（第七十九轮）。
    """
    if _forwarded_address_unprovable(request):
        peer = request.client.host if request.client else ""
        return f"ip:{_bucket_address(peer or 'unknown')}"
    key = _client_ip_key(request)
    if key in ("ip:untrusted-proxy", "ip:unknown"):
        # 未受信地址头返回的是全局哨兵键：拿它做端点限流键会让
        # 同一客户端靠「带/不带地址头」拿到两份额度（第八十七轮）
        peer = request.client.host if request.client else ""
        return f"ip:{_bucket_address(peer or 'unknown')}"
    return key


def _rate_limit_key(request: Request) -> str:
    """优先按访问令牌限流；匿名请求按可信客户端地址限流。"""
    token = request_token(request) if get_access_token() else None
    if token:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        # 部署只有一个全局令牌：只按令牌分键会让全家共享同一份
        # 额度；错误令牌在鉴权阶段已被拒绝，附加可证明的客户端
        # 地址不会被用来轮换额度
        return f"token:{digest}:{_provable_client_key(request)}"
    # 与令牌失败限流同源：只有显式信任代理头且对端是本机代理时
    # 才按转发地址分桶，避免代理后全家共用 127.0.0.1 的桶
    return _provable_client_key(request)


def _ipv6_prefix_budget_key(client_key: str) -> str:
    """第184轮 [22]：IPv6 端点限流的次级 /48 聚合预算键。

    端点限流按 /64 分桶，同一委派前缀（/56、/48 等）内轮换 /64 可
    成倍获得会诊/自检/知识库/附件额度：对 IPv6 来源追加按 /48 聚合
    的同一限流器计数。NAT64 单地址键与 IPv4 不做二次计数。
    """
    text = str(client_key or "")
    marker = "ip:"
    idx = text.find(marker)
    if idx < 0:
        return ""
    prefix_part = text[:idx]
    address = text[idx + len(marker):]
    if address.endswith("/64"):
        address = address[:-3]
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return ""
    if parsed.version != 6 or parsed.is_loopback:
        return ""
    if parsed.ipv4_mapped is not None:
        return ""
    if parsed in ipaddress.ip_network("64:ff9b::/96"):
        return ""
    network = ipaddress.ip_network(f"{parsed}/48", strict=False)
    return f"{prefix_part}ip48:{network}"


def _endpoint_rotation_budget(limiter):
    """第185轮 [16]：端点限流器挂接的本机代理轮换聚合预算。

    第185轮复核 [11]：每次按当前 limiter.limit 同步预算上限（运行中
    修改 MEDIX_RATE_LIMIT 后不失真）；预算与已见地址表挂在限流器上，
    clear() 时一并清空。
    """
    base_limit = int(getattr(limiter, "limit", 0) or 0)
    base_window = float(getattr(limiter, "window", 60.0) or 60.0)
    budget_limit = max(10, base_limit * 2)
    budget = getattr(limiter, "_loopback_rotate_budget", None)
    if (
        budget is None
        or float(getattr(budget, "window", 0.0) or 0.0) != base_window
    ):
        budget = SlidingWindowLimiter(budget_limit, window=base_window)
        try:
            limiter._loopback_rotate_budget = budget
            limiter._loopback_rotate_seen = {}
        except AttributeError:
            pass
    else:
        budget.limit = budget_limit
    return budget


def _endpoint_rate_check(limiter, client_key: str, request=None):
    """端点限流检查：IPv6 来源同时累计 /48 聚合次级预算。

    第185轮 [16]：受信本机代理（回环对端）下转发地址可被同机进程/
    隧道伪造逐请求轮换；除按转发地址分外再按代理对端聚合预算，轮换
    地址不能无限获得新额度。第186轮 [6]：聚合预算按请求记账（不再只
    在窗口内首次见到地址时记 1 次）——否则先播种 2×limit 个地址再
    各用满每地址额度，总请求量会放大到 limit×地址数；限流关闭
    （limit<=0）时不启用该预算。
    """
    rotation_key = ""
    rotation_budget = None
    rotation_addr = ""
    rotation_seen = None
    rotation_new = False
    window = float(getattr(limiter, "window", 60.0) or 60.0)
    if (
        request is not None
        and int(getattr(limiter, "limit", 0) or 0) > 0
    ):
        rotation_key = _proxy_appended_rotation_key(request)
        if rotation_key:
            peer = request.client.host if request.client else ""
            peer_bucket = f"ip:{_bucket_address(peer or '127.0.0.1')}"
            raw_key = _client_ip_key(request)
            if not raw_key or raw_key == peer_bucket:
                rotation_key = ""
            else:
                rotation_budget = _endpoint_rotation_budget(limiter)
                rotation_addr = raw_key
                rotation_seen = getattr(
                    limiter, "_loopback_rotate_seen", None
                )
                if not isinstance(rotation_seen, dict):
                    rotation_seen = {}
                    try:
                        limiter._loopback_rotate_seen = rotation_seen
                    except AttributeError:
                        pass
    if rotation_budget is not None:
        moment = time.monotonic()
        last_seen = rotation_seen.get(rotation_addr)
        rotation_new = last_seen is None or (moment - last_seen) >= window
        # 第186轮 [6]：聚合预算每个请求都预检并记账，轮换地址不能把
        # 总请求量放大到「地址数 × 每地址额度」
        blocked, retry = rotation_budget.is_blocked(
            f"rotate-endpoint:{rotation_key}"
        )
        if blocked:
            return False, retry

    def _finish(allowed, retry_after):
        if allowed and rotation_budget is not None:
            rot_ok, rot_retry = rotation_budget.check(
                f"rotate-endpoint:{rotation_key}"
            )
            if not rot_ok:
                return rot_ok, rot_retry
            moment_now = time.monotonic()
            rotation_seen[rotation_addr] = moment_now
            if len(rotation_seen) > 1000:
                cutoff = moment_now - window
                for stale_addr in [
                    addr_key
                    for addr_key, seen_at in rotation_seen.items()
                    if seen_at < cutoff
                ]:
                    rotation_seen.pop(stale_addr, None)
        return allowed, retry_after

    ipv6_key = _ipv6_prefix_budget_key(client_key)
    if not ipv6_key:
        allowed, retry_after = limiter.check(client_key)
        return _finish(allowed, retry_after)
    # 第184轮复核 [14]：先只读预检两个桶，任一枚拒都不消耗另一桶额度；
    # 否则被 /48 拒绝的请求会白白填满客户端自己的 /64 桶
    for check_key in (client_key, ipv6_key):
        blocked, retry = limiter.is_blocked(check_key)
        if blocked:
            return False, retry
    allowed, retry_after = limiter.check(client_key)
    if not allowed:
        return allowed, retry_after
    allowed, retry_after = limiter.check(ipv6_key)
    if not allowed:
        return allowed, retry_after
    return _finish(allowed, retry_after)


_PROXY_HEADER_NAMES = ("x-forwarded-for", "forwarded", "x-real-ip")
_PROXY_FORWARDED_FOR_RE = re.compile(
    r"(?:^|;)\s*for\s*=\s*([^;]+)", re.IGNORECASE
)


def _proxy_header_values(request: Request, name: str) -> List[str]:
    """返回同名代理头的所有非空字段（重复字段必须全部看到）。"""
    try:
        values = list(request.headers.getlist(name))
    except AttributeError:
        value = request.headers.get(name)
        values = [value] if value is not None else []
    return [str(value) for value in values if str(value).strip()]


def _proxy_header_raw_values(request: Request, name: str) -> List[str]:
    """返回同名代理头的原始字段（不过滤空白行）。"""
    try:
        values = list(request.headers.getlist(name))
    except AttributeError:
        value = request.headers.get(name)
        values = [value] if value is not None else []
    return [str(value) for value in values]


def _proxy_header_unprovable(request: Request, name: str) -> bool:
    """最后一跳代理追加的地址行是否为空白（无法证明来源）。

    追加式代理保留客户端自带的地址行、在其后追加自己的地址行：
    末尾原始行为空/纯空白说明该跳地址不可得，必须 fail closed，
    不能把客户端更早的行当成代理写入（第一百零六轮 [10]）。
    """
    raw = _proxy_header_raw_values(request, name)
    if not raw:
        return False
    joined = ",".join(raw)
    return not joined.rsplit(",", 1)[-1].strip()


def _has_forwarded_address_header(request: Request) -> bool:
    """请求是否带了部署声明的客户端地址类代理头。

    与 _forwarded_client_address 配合：MEDIX_PROXY_CLIENT_IP_HEADER=none
    时一律返回 False（不采信客户端自带地址头，回到共享限流桶）；声明
    了具体头时，只要该头部出现非空值就算「有地址头」——值本身解析
    失败（unknown/矛盾）时按 fail closed 预锁定，不能变成免限流。
    """
    source = _allowed_proxy_address_source()
    if source == "none":
        return False
    names = (
        [source] if source in ("x-forwarded-for", "x-real-ip", "forwarded")
        else ["x-forwarded-for", "forwarded", "x-real-ip"]
    )
    for name in names:
        # 头出现即算「声明了地址头」：空白值同样是地址不可得，
        # 必须进入 fail-closed 预锁定而不是当作未声明
        # （第一百零八轮 [10]）
        # 用原始值判断（空白行也算声明）：_proxy_header_values 过滤
        # 空白，会把「地址未知」当作未声明（第一百零八轮 [10]）
        if _proxy_header_raw_values(request, name):
            return True
    return False


def _needs_auth_source_cap(request: Request, peer_host: str) -> bool:
    """共享鉴权桶是否需要对单源贡献封顶。

    封顶场景：带地址头的共享来源（未受信/代理无地址头）、非本机
    对端（Docker/跨机已声明代理、开启信任但未声明对端），以及开启
    信任代理且对端受信（含本机反代，第四十五/七十五轮）。只有在
    「本机对端 + 未开启代理信任 + 无地址头」时保持原有回环高阈值
    桶契约（第四十五/四十六/六十五轮）：此时同机代理与本地直连
    无法区分，单源上限会让回环桶永不触发（第九十轮 [12]）。
    """
    if _has_proxy_headers(request):
        return True
    host = _peer_key(peer_host)
    if host and not _is_loopback_address(host):
        return True
    return bool(_trust_proxy_headers() and _is_trusted_proxy_peer(peer_host))


def _has_proxy_headers(request: Request) -> bool:
    """请求是否带代理地址/协议头（单次遍历）。

    重复的同名头不能逐名调用 getlist 全表扫描：上千条空 X-Forwarded-*
    会把无凭证请求放大成 O(H²) 的 CPU 消耗（第八十二轮）。
    """
    try:
        items = list(request.headers.items())
    except Exception:
        return False
    for name, value in items:
        lower = str(name).lower()
        if lower in ("forwarded", "x-real-ip", "x-forwarded-for"):
            # 地址类代理头出现即算代理证据：值为空白说明该跳地址
            # 不可得，同样必须按远程请求 fail closed，不能当作
            # 本机直连（第一百零八轮 [10]）
            return True
        if lower.startswith("x-forwarded-") and str(value).strip():
            return True
    return False


def _trust_proxy_headers() -> bool:
    return (os.getenv("MEDIX_TRUST_PROXY_HEADERS") or "").strip() == "1"


def _peer_key(value: str) -> str:
    """把主机/对端写法归一化为可比较的键（去端口/括号、映射 IPv4）。"""
    text = str(value or "").strip()
    if text.startswith("["):
        end = text.find("]")
        text = text[1:end].strip() if end != -1 else text
    if text.count(":") == 1:
        host, _sep, port = text.partition(":")
        if port.strip().isdigit():
            text = host.strip()
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return text.lower()
    mapped = getattr(parsed, "ipv4_mapped", None)
    return str(mapped or parsed)


def _trusted_proxy_peers() -> set:
    """显式声明的受信反向代理对端地址（非 loopback 反代需配置）。

    IPv6/端口写法经 ipaddress 归一化，避免同一个代理因写法不同
    被当成两个地址。
    """
    peers = set()
    for value in os.getenv("MEDIX_TRUSTED_PROXY_ADDRS", "").split(","):
        value = value.strip()
        if value:
            peers.add(_peer_key(value))
    return peers


_WARNED_UNTRUSTED_PROXY_PEERS: set = set()
_WARNED_UNTRUSTED_PROXY_LOCK = threading.Lock()


def _warn_untrusted_proxy_peer(peer_host: str) -> None:
    """信任代理已开启但对端未声明时告警一次（每个对端）。"""
    key = _peer_key(peer_host)
    with _WARNED_UNTRUSTED_PROXY_LOCK:
        if key in _WARNED_UNTRUSTED_PROXY_PEERS:
            return
        if len(_WARNED_UNTRUSTED_PROXY_PEERS) >= 32:
            return
        _WARNED_UNTRUSTED_PROXY_PEERS.add(key)
    logger.warning(
        f"已开启 MEDIX_TRUST_PROXY_HEADERS，但反向代理对端 {key} 不在 "
        "MEDIX_TRUSTED_PROXY_ADDRS 中：地址头不会被采信，该对端的"
        "令牌失败共用一个限流桶。请把代理对端地址加入 "
        "MEDIX_TRUSTED_PROXY_ADDRS。"
    )


def _is_trusted_proxy_peer(host: str) -> bool:
    """TCP 对端是否可证明是本机/显式声明的反向代理。

    Unix 套接字部署没有对端地址（request.client 为 None）：套接字
    只能由本机进程/同机反向代理连接，按受信代理处理。
    """
    if not host:
        return True
    key = _peer_key(host)
    return _is_loopback_address(key) or key in _trusted_proxy_peers()


def _normalize_forwarded_address(value: str) -> str:
    """归一化代理头里的地址：去引号/端口，`[v6]:port` 取方括号内容。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        text = text[1:-1].strip()
    if not text or text.lower() == "unknown":
        return ""
    if text.startswith("["):
        # 第187轮 [5]：方括号写法必须严格是 `[地址]` 或 `[地址]:端口`；
        # 括号后夹带其它字符（[::1]x / [198.51.100.77]junk）一律拒绝，
        # 不能截取括号内文本丢弃尾部
        bracket_match = re.fullmatch(
            r"\[([^\[\]]+)\](?::(\d{1,5}))?", text
        )
        if bracket_match is None:
            return ""
        text = bracket_match.group(1).strip()
    if text.count(":") == 1:
        host, _sep, port = text.partition(":")
        if port.strip().isdigit():
            text = host.strip()
    text = text.strip()
    try:
        # RFC 7239 的混淆标识符（for=_hidden）、unknown 变体等都不是
        # 地址：只有合法 IP 才可用于本机判定与限流分桶
        return str(ipaddress.ip_address(text))
    except ValueError:
        return ""


def _forwarded_for_values(header: str) -> List[Optional[str]]:
    """按 RFC 7239 拆出每个元素的 for= 值。

    返回 None 表示该元素没有 for 参数；空串表示显式 for= 但值
    不可解析（unknown/混淆标识），两者在信任跳扫描中语义不同。
    """
    elements: List[str] = []
    current: List[str] = []
    in_quotes = False
    escaped = False
    for char in str(header or ""):
        if escaped:
            escaped = False
            current.append(char)
            continue
        if char == "\\" and in_quotes:
            # RFC 7239 quoted-pair：反斜杠后的引号不改变引号状态
            escaped = True
            current.append(char)
            continue
        if char == '"':
            in_quotes = not in_quotes
        if char == "," and not in_quotes:
            elements.append("".join(current))
            current = []
        else:
            current.append(char)
    if in_quotes:
        # 引号未闭合：字段被客户端截断，代理追加的元素无法区分，
        # 整条 Forwarded 不可信，fail closed
        return []
    if current:
        elements.append("".join(current))
    values: List[Optional[str]] = []
    for element in elements:
        # 第186轮 [17]：参数分隔必须尊重 quoted-string 与 quoted-pair，
        # 引号内的 ;for=... 不是真实参数；引号未闭合 fail closed
        parts = _forwarded_element_params(element)
        if parts is None:
            return []
        value: Optional[str] = None
        for part in parts:
            key, _sep, raw_value = part.strip().partition("=")
            if key.strip().lower() == "for" and raw_value.strip():
                value = _normalize_forwarded_address(raw_value)
                break
        values.append(value)
    return values


def _forwarded_element_params(element: str) -> Optional[List[str]]:
    """按 RFC 7239 拆分一个 Forwarded 元素的参数。

    只在引号外遇到分号才切分；quoted-pair（反斜杠转义）不改变引号
    状态。引号未闭合返回 None（元素不可解析，调用方 fail closed）。
    """
    parts: List[str] = []
    current: List[str] = []
    in_quotes = False
    escaped = False
    for char in str(element or ""):
        if escaped:
            escaped = False
            current.append(char)
            continue
        if char == "\\" and in_quotes:
            escaped = True
            current.append(char)
            continue
        if char == '"':
            in_quotes = not in_quotes
            current.append(char)
            continue
        if char == ";" and not in_quotes:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    if in_quotes or escaped:
        return None
    parts.append("".join(current))
    return parts


def _parse_forwarded_header(header: str) -> str:
    """按 RFC 7239 解析 Forwarded，取最右侧非本机信任跳的 for=。

    与 XFF 分支一致：多级本机代理会把自己的 127.0.0.1 追加在最右，
    真实客户端只出现在更左元素；此时从右向左跳过 loopback 信任跳。
    最右元素存在但没有可解析的 for 时必须 fail closed，不能回退到
    客户端自带的更早元素；信任跳左侧显式 for=unknown 同样 fail closed。
    """
    values = _forwarded_for_values(header)
    if not values:
        return ""
    rightmost = values[-1]
    if not rightmost:
        return ""
    trusted_hops = _trusted_proxy_peers()
    rightmost_key = _peer_key(rightmost)
    if (
        _is_loopback_address(rightmost_key)
        or rightmost_key in trusted_hops
    ):
        for value in reversed(values[:-1]):
            if value is None:
                # 该元素没有 for 参数（如只有 proto=https），跳过
                continue
            if not value:
                # 显式 for=unknown/不可解析：无地址不等于本机
                return ""
            if not (
                _is_loopback_address(value)
                or _peer_key(value) in trusted_hops
            ):
                return value
    return rightmost


def _same_forwarded_address(first: str, second: str) -> bool:
    try:
        return ipaddress.ip_address(first) == ipaddress.ip_address(second)
    except ValueError:
        return first == second


def _proxy_single_hop() -> bool:
    """部署显式声明「最后一跳代理覆盖/追加真实客户端地址」。

    多元素地址头默认不做令牌预锁定；声明单跳后信任最右元素。
    """
    return (os.getenv("MEDIX_PROXY_SINGLE_HOP") or "").strip() == "1"


def _allowed_proxy_address_source() -> str:
    """部署声明代理实际覆盖/追加的地址头。

    默认 none（fail closed）：代理若不覆盖客户端自带的 XFF/Forwarded，
    这些头可被伪造为 127.0.0.1 冒充本机；升级后的既有部署必须显式
    设置 MEDIX_PROXY_CLIENT_IP_HEADER 指向代理真正写入的头。
    """
    return (
        os.environ.get("MEDIX_PROXY_CLIENT_IP_HEADER") or "none"
    ).strip().lower() or "none"


def _forwarded_client_address(request: Request) -> str:
    """从代理头解析原始客户端地址（XFF / X-Real-IP / RFC 7239）。

    多个转发头同时存在且互相矛盾时返回空串（fail closed）：说明代理
    配置不一致，客户端可能自带了一个头，不能据此判定本机或分配限流桶。
    MEDIX_PROXY_CLIENT_IP_HEADER 可指定唯一可信的地址头；设为 none
    表示代理不提供地址（客户端自带地址头一律不采信）。
    """
    allowed_source = _allowed_proxy_address_source()
    if allowed_source == "none":
        return ""
    use_xff = allowed_source in ("", "x-forwarded-for")
    use_real = allowed_source in ("", "x-real-ip")
    use_forwarded = allowed_source in ("", "forwarded")
    if not (use_xff or use_real or use_forwarded):
        return ""
    # 代理追加的地址行为空白时无法证明来源：不能回退到客户端
    # 更早的地址行（第一百零六轮 [10]）
    if use_xff and _proxy_header_unprovable(request, "x-forwarded-for"):
        return ""
    if use_real and _proxy_header_unprovable(request, "x-real-ip"):
        return ""
    if use_forwarded and _proxy_header_unprovable(request, "forwarded"):
        return ""
    if use_real:
        raw_real = _proxy_header_raw_values(request, "x-real-ip")
        if raw_real:
            # 第187轮 [5]：代理可能把 X-Real-IP 追加合并为单行逗号值，
            # 最右逗号项才是代理写入的地址
            last_real = str(raw_real[-1]).rsplit(",", 1)[-1].strip()
            if last_real and not _normalize_forwarded_address(last_real):
                # 追加行不可解析（unknown/unix:）：代理地址不可证明，
                # 不能回退到客户端自带的更早行（第一百零七轮 [11]）
                return ""
    forwarded_for = (
        ",".join(_proxy_header_values(request, "x-forwarded-for")).strip()
        if use_xff else ""
    )
    xff_value = ""
    if forwarded_for:
        parts = [
            part.strip() for part in forwarded_for.split(",")
            if part.strip()
        ]
        if parts:
            # 最右项存在但无法解析（unknown/空）时必须 fail closed
            rightmost = _normalize_forwarded_address(parts[-1])
            if not rightmost:
                return ""
            xff_value = rightmost
            # 只有最右项是本机信任跳时才继续向左找真实客户端；
            # append 型代理追加的真实非本机地址不能被客户端自带的
            # 更左项覆盖，否则伪造前缀即可轮换限流桶
            trusted_hops = _trusted_proxy_peers()
            if (
                _is_loopback_address(rightmost)
                or _peer_key(rightmost) in trusted_hops
            ):
                for part in reversed(parts[:-1]):
                    candidate = _normalize_forwarded_address(part)
                    if not candidate:
                        # 信任跳左侧是 unknown/无法解析的客户端条目：
                        # 无地址不能等同于本机，fail closed 按远端处理
                        return ""
                    if not (
                        _is_loopback_address(candidate)
                        or _peer_key(candidate) in trusted_hops
                    ):
                        xff_value = candidate
                        break
    real_value = ""
    if use_real:
        # 第187轮 [5]：X-Real-IP 与 XFF 一样按逗号拆分（追加合并的
        # 单行值不能被当成一个整体地址），任何一项不可解析都 fail
        # closed，所有项归一化后必须一致
        real_parts = [
            part.strip()
            for item in _proxy_header_raw_values(request, "x-real-ip")
            for part in str(item).split(",")
            if part.strip()
        ]
        real_values = [
            _normalize_forwarded_address(part) for part in real_parts
        ]
        if any(not value for value in real_values):
            return ""
        if len(set(real_values)) > 1:
            # 重复/合并的 X-Real-IP 给出互相矛盾的地址：fail closed
            return ""
        real_value = real_values[-1] if real_values else ""
    forwarded_header = ""
    if use_forwarded:
        try:
            forwarded_header = ", ".join(
                request.headers.getlist("forwarded")
            )
        except AttributeError:
            forwarded_header = request.headers.get("forwarded") or ""
    forwarded_value = _parse_forwarded_header(forwarded_header)
    values = [value for value in (
        xff_value, real_value, forwarded_value
    ) if value]
    if not values:
        return ""
    first = values[0]
    for other in values[1:]:
        if not _same_forwarded_address(first, other):
            return ""
    return first


def _forwarded_appended_address(request: Request) -> str:
    """代理追加写入的最右地址（客户端不可控制的部分）。

    仅用于令牌失败预锁定：最右项必须是可解析、非信任跳的 IP，说明
    它是最后一跳代理写入的真实客户端地址（单跳 $remote_addr 覆盖或
    append 场景），客户端无法伪造。多级本机代理会把信任跳追加在最右，
    更左项可能来自客户端，此时返回空串，不用于预锁定。
    """
    allowed_source = _allowed_proxy_address_source()
    if allowed_source == "none":
        return ""
    # 末尾追加行为空白：代理地址不可证明，不能把客户端自带的更早
    # 行当成「代理追加地址」用于预锁定（第一百零六轮 [10]）
    if allowed_source in ("", "x-forwarded-for") and (
        _proxy_header_unprovable(request, "x-forwarded-for")
    ):
        return ""
    if allowed_source in ("", "x-real-ip") and (
        _proxy_header_unprovable(request, "x-real-ip")
    ):
        return ""
    if allowed_source in ("", "forwarded") and (
        _proxy_header_unprovable(request, "forwarded")
    ):
        return ""
    trusted_peers = _trusted_proxy_peers()

    def _usable(candidate: str) -> str:
        if (
            candidate
            and not _is_loopback_address(candidate)
            and _peer_key(candidate) not in trusted_peers
        ):
            return candidate
        return ""

    if allowed_source in ("", "x-forwarded-for"):
        forwarded_for = ",".join(
            _proxy_header_values(request, "x-forwarded-for")
        ).strip()
        if forwarded_for:
            parts = [
                part.strip()
                for part in forwarded_for.split(",")
                if part.strip()
            ]
            if parts:
                # 单元素也只代表单跳写法，不证明代理真的覆盖/追加过：
                # 透传代理（nginx 未配 proxy_set_header X-Forwarded-For）
                # 会把客户端自带的头原样转发，攻击者可逐请求轮换伪造
                # 地址绕开预锁定。只有部署显式声明单跳追加时才信任
                # 最右项，否则与多元素一样按客户端可影响处理
                if not _proxy_single_hop():
                    return ""
                return _usable(_normalize_forwarded_address(parts[-1]))
    if allowed_source in ("", "x-real-ip"):
        real_values = _proxy_header_values(request, "x-real-ip")
        if real_values:
            # 同 XFF：未声明单跳代理时不采信客户端可自带的单元素头
            if not _proxy_single_hop():
                return ""
            # 第187轮 [5]：追加模式下代理最后写入，按逗号拆分后取最右
            # 项（重复行/合并单行值都不能把最右项之外的客户端前缀当
            # 成代理追加地址），不可解析即 fail closed
            real_parts = [
                part.strip()
                for item in real_values
                for part in str(item).split(",")
                if part.strip()
            ]
            if not real_parts:
                return ""
            return _usable(
                _normalize_forwarded_address(real_parts[-1])
            )
    if allowed_source in ("", "forwarded"):
        header = ",".join(
            _proxy_header_values(request, "forwarded")
        ).strip()
        if header:
            # RFC 7239 Forwarded 同样是透传代理可原样转发的内容：
            # 仅在显式声明单跳时采信
            if not _proxy_single_hop():
                return ""
            values = _forwarded_for_values(header)
            if values:
                return _usable(values[-1] or "")
            # 客户端左侧未闭合引号会让严格解析整体失败：单跳声明下
            # 代理追加项在末尾，只解析最后一个顶层逗号之后的片段。
            # 该片段没有可解析的 for= 时（For= 大小写、unknown/unix:
            # 等不可解析值）必须 fail closed，不能向左回退到客户端
            # 可控的 for=（否则可伪造预锁定地址/绕过 10 次锁定）
            # （第八十三/八十四轮）
            last_segment = header.rsplit(",", 1)[-1]
            # 第185轮 [15]：最后一段自身引号未闭合时不是合法的代理追加
            # 项，不能从畸形头里宽松提取伪造地址
            unclosed = False
            escaped_quote = False
            for quote_char in last_segment:
                if escaped_quote:
                    escaped_quote = False
                    continue
                if quote_char == "\\" and unclosed:
                    escaped_quote = True
                    continue
                if quote_char == '"':
                    unclosed = not unclosed
            if unclosed:
                return ""
            loose = re.search(
                r'(?:^|[;,\s])for\s*=\s*"?([^;,"\s]+)(?:"|\s*;|\s*$)',
                last_segment,
                re.IGNORECASE,
            )
            if loose is not None:
                return _usable(
                    _normalize_forwarded_address(loose.group(1))
                )
    return ""


def _is_loopback_address(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in {"testclient", "localhost"}


def _is_loopback_client(request: Request) -> bool:
    """本机请求不参与令牌错误限流（本机进程本身已可信）。

    携带 Forwarded / X-Forwarded-For / X-Real-IP 的请求默认不信任
    （视为远端）；只有显式设置 MEDIX_TRUST_PROXY_HEADERS=1 且 TCP
    对端确实是本机代理时，才采信头里的原始客户端地址判定是否本机。

    注意：ssh -R/socat/frp 等透明 TCP 隧道不会添加任何代理头，服务端
    无法与真正的本机请求区分；隧道外露前必须设置 MEDIX_ACCESS_TOKEN。
    """
    peer = request.client.host if request.client else ""
    if not peer and not _has_proxy_headers(request):
        # Unix 套接字部署：没有对端地址，请求来自本机套接字
        return True
    if _has_proxy_headers(request):
        if not (_trust_proxy_headers() and _is_trusted_proxy_peer(peer)):
            return False
        if not _proxy_single_hop():
            # 透传代理可能把客户端自带的 XFF 原样转发（含 127.0.0.1）：
            # 未显式声明单跳覆盖时不能据此把请求当成本机
            return False
        forwarded = _forwarded_client_address(request)
        if not forwarded:
            return False
        return _is_loopback_address(forwarded)
    return _is_loopback_address(peer)


def _bucket_address(address: str) -> str:
    """限流桶地址：IPv6 按 /64 聚合，避免同一前缀内轮换地址绕开限流。"""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.is_loopback:
        # IPv4 127.0.0.0/8 与 IPv6 ::1 双栈回环统一聚合到同一键：
        # 回环别名/双栈来源不能各自获得独立共享桶、比较闸门与轮换
        # 预算（第一百七十八轮 [14]、复核 [8]）
        return "127.0.0.1"
    if parsed.version == 6:
        mapped = parsed.ipv4_mapped
        if mapped is not None:
            # ::ffff:a.b.c.d 是 IPv4 客户端：按真实 IPv4 分开计数，
            # 否则所有 IPv4 客户端会落进同一个 ::/64 桶
            return _bucket_address(str(mapped))
        # NAT64 well-known 前缀（64:ff9b::/96）跨用户：按单地址计数，
        # 避免一人输错令牌锁死所有 NAT64 用户；链路本地地址仍按 /64
        # 聚合（同一链路可任意轮换 fe80 地址，按单地址会被绕过）
        if parsed in ipaddress.ip_network("64:ff9b::/96"):
            return str(parsed)
        return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return str(parsed)


def _single_address_key(address: str) -> str:
    """单个来源地址的规范化键（不按 /64 聚合）。

    第182轮 [12]：硬预检必须按单个追加地址计，否则一个 IPv6 /64 内
    一台设备输错 10 次令牌就会在比较前 429 同 /64 内其它主机的正确
    令牌；/64 维度只用于限制向总预算的贡献次数。
    """
    try:
        parsed = ipaddress.ip_address(str(address or ""))
    except ValueError:
        return str(address or "")
    if parsed.is_loopback:
        return "127.0.0.1"
    if parsed.version == 6:
        mapped = parsed.ipv4_mapped
        if mapped is not None:
            return str(mapped)
    return str(parsed)


def _is_ipv6_aggregate_key(key: str) -> bool:
    """限流键是否为 IPv6 /64 聚合桶（这类桶不参与硬预锁定）。"""
    text = str(key or "")
    return (
        text.startswith("ip:")
        and ":" in text
        and text.rstrip().endswith("/64")
    )


def _is_ipv6_source_key(key: str) -> bool:
    """限流键是否来自 IPv6 来源（/64 聚合桶或 NAT64 单地址桶）。

    NAT64（64:ff9b::/96）按单地址分桶避免跨用户误锁，但它同样是
    IPv6 来源：必须计入不按前缀分桶的全局失败预算，否则轮换
    NAT64 映射地址就能成倍放大在线令牌猜解。
    """
    text = str(key or "")
    if not text.startswith("ip:"):
        return False
    return ":" in text[3:]


def _budget_source_key(request: Request) -> str:
    """IPv6 全局失败预算的来源键：受信代理后的解析地址。

    限流分桶可能因未声明单跳代理而退回共享地址，但轮换 /64 的
    在线猜解仍必须计入全局失败预算，不能被按 /64 分桶绕过。
    """
    peer = request.client.host if request.client else ""
    if (
        _trust_proxy_headers()
        and _is_trusted_proxy_peer(peer)
        and _proxy_single_hop()
    ):
        forwarded = _forwarded_client_address(request)
        if not forwarded:
            # 严格解析失败但代理追加项可证明（宽松回退）：同样按该
            # 地址计入全局/单源失败预算，否则畸形引号可绕过预算
            # （第八十六轮）
            forwarded = _forwarded_appended_address(request)
        if forwarded:
            return f"ip:{_bucket_address(forwarded)}"
    key = _client_ip_key(request)
    if key in ("ip:untrusted-proxy", "ip:unknown"):
        # 转发头不可信时来源键是哨兵值，不含地址族：全局预算对
        # IPv6 来源会失效，攻击者加一个地址头即可绕过。退回 TCP
        # 对端地址聚合，IPv6 对端仍计入全局预算
        return f"ip:{_bucket_address(peer or 'unknown')}"
    return key


def _client_ip_key(request: Request) -> str:
    """令牌错误尝试必须按来源 IP 计数，不能按猜测值分散。

    只有显式信任代理头、且 TCP 对端确实是本机代理时才采用头里的
    客户端地址；直连客户端伪造转发头无法更换计数桶。
    """
    peer = request.client.host if request.client else ""
    # 受信代理包括 loopback 与显式声明的非 loopback 对端：这类请求
    # 才可以采信转发地址，让每个真实客户端独立分桶
    if (
        _trust_proxy_headers()
        and _is_trusted_proxy_peer(peer)
        and _proxy_single_hop()
    ):
        # 单跳未声明时不采信转发地址按客户端分桶：透传代理下
        # 客户端可逐请求轮换自带的 XFF 绕过限流键
        forwarded = _forwarded_client_address(request)
        if not forwarded:
            # 第183轮 [12]：严格解析失败但代理追加项可证明（宽松回退）
            # 与 _budget_source_key 同口径，端点限流按真实客户端分桶，
            # 不再退回代理共享桶（可绕过每客户端限流并污染共享桶）
            forwarded = _forwarded_appended_address(request)
        if forwarded:
            return f"ip:{_bucket_address(forwarded)}"
    if (
        not (
            _trust_proxy_headers()
            and _is_trusted_proxy_peer(peer)
        )
        and any(
            _proxy_header_values(request, name)
            for name in ("x-forwarded-for", "forwarded", "x-real-ip")
        )
    ):
        # 转发头不可信（未开启信任，或开启了但当前对端不是已声明的
        # 受信代理）：request.client 可能已被 uvicorn/gunicorn 的
        # proxy_headers 中间件按客户端伪造值改写，不能当作可信来源
        # 轮换限流桶，统一落 fail-closed 桶
        return "ip:untrusted-proxy"
    return f"ip:{_bucket_address(peer or 'unknown')}"


def _proxy_appended_rotation_key(request: Request) -> str:
    """受信本机代理追加地址的跨地址轮换预算键（第一百七十八轮 [5]）。

    只有 TCP 对端是回环地址（或 Unix 套接字）的本机代理，才可能被
    同机非特权进程/透明隧道直连并伪造 X-Forwarded-For 逐请求轮换
    追加地址；非本机受信代理（MEDIX_TRUSTED_PROXY_ADDRS）的追加项
    由代理自身写入，客户端无法伪造。返回空串表示不启用轮换预算。
    """
    if not _trust_proxy_headers():
        return ""
    peer = request.client.host if request.client else ""
    if peer and not _is_loopback_address(_peer_key(peer)):
        return ""
    return f"proxy-rotate:ip:{_bucket_address(peer or '127.0.0.1')}"


def _check_shared_capped_total(loopback_bucket_key: str):
    """第184轮复核三 [9]：单源封顶后的总尝试预算按回环桶同阈值计数。"""
    return auth_failure_limiter_loopback.check(
        f"shared-src-total:{loopback_bucket_key}"
    )


def _shared_failure_auth_key(request: Request, peer_host: str) -> str:
    """共享鉴权桶的失败计数键：未声明代理由真实 TCP 对端聚合。

    `_client_ip_key` 对「未受信代理 + 带地址头」返回全局哨兵
    ip:untrusted-proxy：作为失败计数键时，任一未声明代理的错误尝试
    会把同一份配额填满，连带锁死其它代理后的正确令牌用户
    （第一百一十轮 [17]）。单源封顶仍由全局 shared-src 键承担，
    攻击者换 peer 值也不能扩大总配额。
    """
    raw_peer_bucket = f"ip:{_bucket_address(peer_host or 'unknown')}"
    peer_bucket = raw_peer_bucket
    if (
        peer_host
        and not _is_loopback_address(_peer_key(peer_host))
        and _is_trusted_proxy_peer(peer_host)
        and _is_ipv6_aggregate_key(raw_peer_bucket)
    ):
        # 第183轮 [3]：IPv6 受信代理对端的共享桶用独立命名空间，
        # 不能与同 /64 客户端的聚合桶同键（否则一名攻击者填满自己
        # 的 /64 桶就把共享桶/全家新请求锁死）；只限受信代理对端，
        # 直连/未受信 IPv6 客户端仍按自身 /64 聚合桶（复核 [5]）
        peer_bucket = f"proxy-peer:{raw_peer_bucket}"
    key = _client_ip_key(request)
    if key == "ip:untrusted-proxy":
        return peer_bucket
    if (
        key == raw_peer_bucket
        # 只有受信代理后的共享请求才用代理对端命名空间；直连的 IPv6
        # 客户端按自身 /64 聚合桶计数，不能被改键
        and _is_trusted_proxy_peer(peer_host)
    ):
        # 无可用地址头的共享请求：与 loopback_bucket_key 保持同键
        return peer_bucket
    return key


@app.exception_handler(StarletteHTTPException)
async def redacting_http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> Response:
    """统一对 HTTP 错误详情脱敏，避免任何端点把密钥带回前端。"""
    detail = exc.detail
    if isinstance(detail, str):
        exc.detail = redact_secrets(detail)
    elif isinstance(detail, dict):
        exc.detail = {
            key: redact_secrets(value) if isinstance(value, str) else value
            for key, value in detail.items()
        }
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def sanitized_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> Response:
    """422 详情会回显原始输入，先清洗再渲染。

    孤立代理码位会让 UTF-8 编码失败；NaN/Infinity 会让 JSON 编码
    失败（Python 的 json.loads 接受这两个字面量）。两者都会把本应
    422 的请求变成 500，因此这里统一替换掉。
    """
    try:
        detail = sanitize_json(
            strip_lone_surrogates(jsonable_encoder(exc.errors()))
        )
    except RecursionError:
        # 原始输入嵌套极深时错误回显本身也会爆栈，降级为通用提示
        detail = [{
            "type": "value_error",
            "loc": [],
            "msg": "请求体嵌套过深",
            "input": None,
        }]
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(ValueError)
async def unsafe_value_error_handler(
    request: Request, exc: ValueError
) -> Response:
    """存储层校验错误（如非法档案名）按 400 返回给用户。

    档案名含路径分隔符/控制字符会让记录挂在无法经 /api/profiles
    管理的伪成员上：记录写入边界统一抛错，这里转成可读的 400，
    其余未捕获的 ValueError 保持通用 500，不回显内部细节。
    """
    message = str(exc or "")
    if message.startswith("档案名"):
        return add_security_headers(JSONResponse(
            status_code=400,
            content={
                "detail": message,
                "code": "invalid_profile_name",
            },
        ))
    logger.error(f"未处理的 ValueError: {redact_url_queries(message)}")
    return add_security_headers(JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误"},
    ))


@app.exception_handler(RecursionError)
async def recursion_error_handler(
    request: Request, exc: RecursionError
) -> Response:
    """请求体嵌套极深时，json 解析本身就可能爆栈，统一回 422。

    Python 3.10 的 json 解码器在约千层嵌套即抛 RecursionError，早于
    Pydantic 校验，必须在这里兜底，否则表现为 500。
    """
    logger.warning(
        f"请求处理递归过深: {request.method} {request.url.path}"
    )
    return JSONResponse(
        status_code=422,
        content={"detail": [{
            "type": "value_error",
            "loc": [],
            "msg": "请求体嵌套过深",
            "input": None,
        }]},
    )


_UNSAFE_HTTP_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _host_header_parts(value: str) -> tuple:
    """拆分 Host 头（含 IPv6 方括号）为 (hostname, 显式端口)。"""
    text = str(value or "").strip()
    if not text:
        return "", None
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return "", None
        hostname = text[1:end].lower()
        rest = text[end + 1:]
        if rest.startswith(":"):
            try:
                return hostname, int(rest[1:])
            except (TypeError, ValueError):
                return hostname, None
        return hostname, None
    hostname, sep, port_text = text.rpartition(":")
    if not sep:
        return text.lower(), None
    try:
        port = int(port_text)
    except (TypeError, ValueError):
        # 多冒号是未加括号的 IPv6，按整段主机处理
        return text.lower(), None
    return hostname.lower(), port


def _same_origin(request: Request, value: str) -> bool:
    """判断 Origin/Referer 是否与当前请求同源。

    只比较主机与端口，不比较 scheme：HTTPS 由反向代理终止时 uvicorn
    看到的仍是 http，按 scheme 比较会把所有写请求误判为跨站。攻击者
    无法通过浏览器伪造 Origin 的主机名，安全性仍由 Host 白名单保证。
    """
    try:
        parsed = urlsplit(str(value or ""))
        if not parsed.scheme or parsed.hostname is None:
            return False
        origin_host = parsed.hostname.lower().rstrip(".")
        origin_port = parsed.port
    except (TypeError, ValueError):
        return False
    request_host, request_port = _host_header_parts(
        request.headers.get("host") or ""
    )
    if not request_host:
        request_host = str(request.url.hostname or "").lower()
        request_port = request.url.port
    if origin_host != request_host.rstrip("."):
        return False
    if request_port is not None:
        origin_effective = origin_port
        if origin_effective is None:
            origin_effective = {
                "http": 80, "https": 443,
            }.get(str(parsed.scheme or "").lower())
        return (
            origin_effective is not None
            and origin_effective == request_port
        )
    # Host 未带端口：只有 Origin 也未显式带端口时才按同源放行，
    # 避免同主机其它端口的页面跨源写操作被误判为同源
    return origin_port is None


def _is_cross_site_request(request: Request) -> bool:
    """拒绝带跨站来源的请求；无 Origin/Referer 的脚本客户端不受影响。"""
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site == "cross-site":
        return True
    if site == "same-origin":
        # 浏览器生成、页面脚本无法伪造；反向代理改写 Host/端口时仍准确
        return False
    origin = request.headers.get("origin")
    if origin:
        return not _same_origin(request, origin)
    referer = request.headers.get("referer")
    if referer:
        return not _same_origin(request, referer)
    return False


def _host_header_hostname(request: Request) -> str:
    host = str(request.headers.get("host") or "").strip()
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        hostname = host[1:end] if end != -1 else ""
    else:
        hostname = host.split(":", 1)[0]
    return hostname.strip().lower().rstrip(".")


def _local_ui_host_allowed(request: Request) -> bool:
    """无令牌兜底的本机界面判定：回环对端 + Host 为本机。

    Host 是客户端可完全控制的数据，这里不是认证边界：只能拦下如实
    携带局域网 Host 的浏览器。同机反代无论保留客户端 Host 还是改写
    为回环上游地址，都无法与真正本机请求区分，部署反代必须设置
    MEDIX_ACCESS_TOKEN（或显式 MEDIX_ALLOW_INSECURE_LAN=1）。
    """
    hostname = _host_header_hostname(request)
    if not hostname:
        return False
    if hostname in {"localhost", "testserver"}:
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _host_header_allowed(request: Request) -> bool:
    """校验 Host 头，防止 DNS rebinding 把恶意域名解析到本机。

    IP 字面量（含局域网地址）默认允许；localhost 放行；testserver 只在
    Starlette TestClient 的对端名下放行（生产环境该单标签名可被局域网
    解析劫持，不能作为 rebinding 的合法 Host）。其它域名需要在
    MEDIX_ALLOWED_HOSTS 中显式配置（逗号分隔）。
    """
    host = str(request.headers.get("host") or "").strip()
    if not host:
        return False
    if host.startswith("["):
        end = host.find("]")
        hostname = host[1:end] if end != -1 else ""
    else:
        hostname = host.split(":", 1)[0]
    hostname = hostname.strip().lower().rstrip(".")
    if not hostname:
        return False
    if hostname == "localhost":
        return True
    if hostname == "testserver":
        peer = request.client.host if request.client else ""
        return peer == "testclient"
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    allowed = {
        value.strip().lower()
        for value in os.environ.get("MEDIX_ALLOWED_HOSTS", "").split(",")
        if value.strip()
    }
    return hostname in allowed


@app.middleware("http")
async def require_access_token(request: Request, call_next):
    """设置 MEDIX_ACCESS_TOKEN 后，为 API 增加可选的访问令牌校验。"""
    # 子路径部署时 request.url.path 会带 root_path 前缀，
    # 直接匹配 /api/ 会整体跳过鉴权与限流
    path = _scope_route_path(request.scope)
    if not _host_header_allowed(request):
        return add_security_headers(JSONResponse(
            status_code=421,
            content={"detail": "Host 头不受信任", "code": "host_rejected"},
        ))
    if path.startswith("/api/") and _is_cross_site_request(request):
        return add_security_headers(JSONResponse(
            status_code=403,
            content={"detail": "跨站请求被拒绝", "code": "csrf_rejected"},
        ))
    if (
        path.startswith("/api/")
        and not get_access_token()
        and not _insecure_lan_allowed()
        and not (
            _is_loopback_client(request)
            and _local_ui_host_allowed(request)
        )
    ):
        # main() 里的绑定检查只覆盖 python api_server.py 启动方式；
        # uvicorn/gunicorn 直接导入 app 时在这里兜底，避免无鉴权裸奔
        return add_security_headers(JSONResponse(
            status_code=403,
            content={
                "detail": (
                    "未设置 MEDIX_ACCESS_TOKEN 且非本机访问被拒绝。"
                    "请设置访问令牌，或在可信内网显式设置 "
                    "MEDIX_ALLOW_INSECURE_LAN=1。"
                ),
                "code": "insecure_lan_rejected",
            },
        ))

    if (
        get_access_token()
        and path.startswith("/api/")
        and path not in PUBLIC_API_PATHS
    ):
        _warn_if_short_access_token()
        peer_host = request.client.host if request.client else ""
        # 共享桶 = 可证明的代理对端（loopback 或显式声明的代理地址）
        # + 请求没带可用的地址头：此时所有用户共用一个键，不能因
        # 某个人的错误尝试把全家 429。直连远程客户端伪造
        # X-Forwarded-* 不满足对端条件，仍按自身地址预锁定；声明了
        # 地址头却解析失败（unknown/矛盾）同样继续预锁定
        loopback_bucket_key = (
            f"ip:{_bucket_address(peer_host or 'unknown')}"
        )
        if (
            peer_host
            and not _is_loopback_address(_peer_key(peer_host))
            and _is_trusted_proxy_peer(peer_host)
            and _is_ipv6_aggregate_key(loopback_bucket_key)
        ):
            # 第183轮 [3]：IPv6 受信代理对端的 /64 聚合桶与同 /64 客户端
            # 的聚合桶同键：共享桶检查会被该 /64 内攻击者的错误令牌填满，
            # 100 次后把所有正确令牌新请求硬 429。共享桶键改用独立命名
            # 空间，客户端聚合桶继续按 5 秒退避逻辑处理（复核 [5]：
            # 直连/未受信 IPv6 对端不改键）
            loopback_bucket_key = f"proxy-peer:{loopback_bucket_key}"
        untrusted_forwarded = bool(
            any(
                _proxy_header_values(request, name)
                for name in ("x-forwarded-for", "forwarded", "x-real-ip")
            )
            and (
                # 未开启代理信任但 TCP 对端是可证明的代理（已写入
                # MEDIX_TRUSTED_PROXY_ADDRS 的跨机/Docker 反代）：
                # 地址头只可能由代理透传/追加。回退共享桶语义
                # （100 次/5 分钟 + 令牌比较闸门），不能按 10 次硬
                # 预锁定把全家正确令牌一起 429（第七十八/八十一轮）。
                # 第180轮 [9][10]：开启信任却对端未声明、以及未开启
                # 信任的本机对端，一律按各自地址/回环高阈值桶直连
                # 计数（与 docs/deployment.md 一致），伪造地址头不能
                # 把请求转进 5 次/秒永不锁定的共享闸门
                _is_trusted_proxy_peer(peer_host)
                and not _trust_proxy_headers()
                and not _is_loopback_address(
                    _peer_key(peer_host or "")
                )
            )
        )
        # 第180轮复核 [8]：未开启代理信任时，本机回环/无对端来源只要
        # 带任意代理头（含空白 X-Forwarded-For、X-Forwarded-Proto 等
        # 非地址头）同样按回环/直连桶计数与预锁定，不能借头落进共享桶
        # 被 10 次单源封顶后永不 429
        loopback_header_direct = bool(
            not _trust_proxy_headers()
            and _has_proxy_headers(request)
            and (
                not peer_host
                or _is_loopback_address(_peer_key(peer_host))
            )
        )
        if loopback_header_direct:
            untrusted_forwarded = False
        if (
            _trust_proxy_headers()
            and peer_host
            and not _is_trusted_proxy_peer(peer_host)
            and _has_proxy_headers(request)
        ):
            # 常见误配置：开启信任代理但漏设 MEDIX_TRUSTED_PROXY_ADDRS
            _warn_untrusted_proxy_peer(peer_host)
        # 第180轮 [9]：不再把「开启信任但对端未声明」的请求无条件并入
        # 共享桶。未声明的对端一律按直连客户端计数与预锁定（与
        # docs/deployment.md 一致），否则 10 次源封顶后错误令牌会以
        # 5 次/秒持续被比较且永不 429
        # 受信代理已解析出真实客户端地址时，键可能来自客户端可影响的
        # 更左转发项：不能据此做令牌比较前的预锁定（否则可伪造他人 IP
        # 把正确令牌用户锁死）。只有代理追加写入的最右地址可用于预锁定
        forwarded_resolved = bool(
            _trust_proxy_headers()
            and _is_trusted_proxy_peer(peer_host)
            and _forwarded_client_address(request)
        )
        appended_address = (
            _forwarded_appended_address(request)
            if (
                _trust_proxy_headers()
                and _is_trusted_proxy_peer(peer_host)
            )
            else ""
        )
        shared_bucket = (
            # Unix 套接字部署没有对端地址；但若代理追加地址可证明
            # （单跳声明 + 最右可解析），应按该地址预锁定/分桶，而不是
            # 因无对端就并入无比较闸门的共享桶（第八十三轮）
            (not peer_host and not (forwarded_resolved and appended_address))
            or untrusted_forwarded
            or (
                _is_trusted_proxy_peer(peer_host)
                and _client_ip_key(request)
                == f"ip:{_bucket_address(peer_host or 'unknown')}"
            )
        )
        if loopback_header_direct:
            # 第180轮复核 [8]：未开启信任的本机/空对端带任意代理头
            # 走直连预锁定分支（回环桶 100 次/5 分钟硬 429）
            shared_bucket = False
        # 与当前令牌一致的请求不是猜测：只有已通过一次受闸门限制的
        # 完整比较并取得短期凭证的会话才能直通；绝不能在限流前先做
        # 原始令牌比较，否则锁定期间每个请求仍比较一次，命中即 200，
        # 形成按请求速率在线穷举的 oracle
        known_token = _token_proof_valid(request)
        gate_handle = None
        # 第180轮 [16]：记录闸门键与来源键，退避睡眠前释放闸门、睡眠后
        # 用相同参数重新进入，避免持锁睡眠把同 /64 正确令牌用户挤成 429
        gate_key = ""
        gate_source = ""
        # 地址只来自客户端可影响的更左转发项（代理追加项为空）：
        # 该地址无法证明属于请求方，失败计数与预锁定都必须用独立的
        # spoof 桶，否则任何人可伪造受害者的地址、用错误令牌把它
        # 的真实地址桶塞满，使其正确令牌也被硬预锁定 429
        # 声明了地址头却解析失败（未闭合引号/unknown）：来源同样
        # 不可证明，不能落进无单源上限的共享桶，否则任意客户端
        # 100 次错误令牌即可锁死全家
        forwarded_declared = bool(
            _trust_proxy_headers()
            and _is_trusted_proxy_peer(peer_host)
            and not forwarded_resolved
            and _has_forwarded_address_header(request)
        )
        gate_unprovable = bool(
            (forwarded_resolved and not appended_address)
            # 严格解析失败但宽松提取到代理追加项（单跳声明）时，
            # 地址仍可证明，不降级为 spoof 闸门（第八十三轮）
            or (forwarded_declared and not appended_address)
        )
        if (
            not _is_loopback_client(request)
            and not shared_bucket
            and not forwarded_resolved
            # 第185轮 [15]：严格解析失败但宽松回退取得代理追加地址时，
            # 必须走 appended_address 分支的轮换预算/单源预检查，不能
            # 落进只按单个地址 10 次预锁定的直连分支
            and not appended_address
        ):
            prelock_key = _client_ip_key(request)
            if (
                _has_proxy_headers(request)
                and not (
                    _trust_proxy_headers()
                    and _is_trusted_proxy_peer(peer_host)
                )
            ):
                # 未受信代理时地址头不可证明：预锁定按真实 TCP 对端计，
                # 不能用全局哨兵键把所有人锁在同一个桶里
                prelock_key = f"ip:{_bucket_address(peer_host or 'unknown')}"
            if _is_ipv6_aggregate_key(prelock_key):
                # IPv6 /64 常由同一家庭/局域网共享：聚合桶不做硬
                # 预锁定（否则一人输错令牌全家正确令牌也 429），
                # 改用同键闸门串行比较并限制单源占槽，正确令牌仍可通过
                global_blocked, global_retry = (
                    auth_failure_limiter_ipv6_global.is_blocked("ipv6")
                )
                if global_blocked and not known_token:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(global_retry, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(global_retry))
                            )
                        },
                    ))
                if not known_token:
                    gate_key = prelock_key
                    # 第181轮 [12]：单源槽位按真实单个客户端地址计，不合并
                    # IPv6 /64——同前缀内一台设备 32 并发不能 429 另一台
                    gate_source = _peer_key(
                        request.client.host if request.client else ""
                    )
                    gate_handle = await _auth_compare_enter(
                        prelock_key,
                        source=gate_source,
                    )
                    if gate_handle is not None:
                        global_retry = _auth_global_budget_retry(request)
                        if global_retry > 0:
                            _auth_compare_exit(gate_handle)
                            gate_handle = None
                            return _auth_rate_limited_response(global_retry)
                if gate_handle is None and not known_token:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌校验排队过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": 1.0,
                        },
                        headers={"Retry-After": "1"},
                    ))
            else:
                # 直连远程来源：前置检查已锁定的来源不再执行令牌比较，
                # 限流才真正降低猜测速率（而不是只把 401 改成 429）
                if _is_ipv6_source_key(prelock_key):
                    # NAT64 等单地址 IPv6 桶：保留每键硬预锁定，同时
                    # 受全局失败预算约束，轮换映射地址不能绕过
                    global_blocked, global_retry = (
                        auth_failure_limiter_ipv6_global.is_blocked("ipv6")
                    )
                    if global_blocked and not known_token:
                        return add_security_headers(JSONResponse(
                            status_code=429,
                            content={
                                "detail": "访问令牌错误次数过多，请稍后再试。",
                                "code": "auth_rate_limited",
                                "retry_after": round(global_retry, 1),
                            },
                            headers={
                                "Retry-After": str(
                                    max(1, math.ceil(global_retry))
                                )
                            },
                        ))
                # 第180轮 [10]：未开启代理信任的本机对端带伪造地址头时
                # 按回环高阈值桶（100 次/5 分钟）计数与硬预锁定，不能借
                # 一个地址头转进 5 次/秒永不锁定的共享闸门
                prelock_limiter = auth_failure_limiter
                if (
                    not _trust_proxy_headers()
                    and (
                        not peer_host
                        or _is_loopback_address(
                            _peer_key(peer_host)
                        )
                    )
                    and prelock_key == loopback_bucket_key
                ):
                    prelock_limiter = auth_failure_limiter_loopback
                blocked, retry_after = prelock_limiter.is_blocked(
                    prelock_key
                )
                if blocked and not known_token:
                    # 正确令牌只多做一次常量时间比较：预锁定用于挡住
                    # 错误令牌，不能把共享跳/NAT 后的正确令牌用户
                    # 一并 429（否则 10 次错误令牌即可全家 DoS）
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(retry_after, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(retry_after))
                            )
                        },
                    ))
        elif appended_address:
            # 受信代理追加写入的真实客户端地址：预锁定其自身桶，
            # 命中后不再逐次比较令牌，在线猜解被真正降速
            rotation_key = _proxy_appended_rotation_key(request)
            if rotation_key and not known_token:
                # 本机代理可被同机进程/隧道伪造地址头：追加地址轮换
                # 必须受按代理对端聚合的总失败预算约束，否则每次换
                # 一个伪造 IPv4 就能获得新的 10 次额度（第一百七十八轮
                # [5]）
                rotation_blocked, rotation_retry = (
                    auth_failure_limiter_loopback.is_blocked(rotation_key)
                )
                if rotation_blocked:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(rotation_retry, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(rotation_retry))
                            )
                        },
                    ))
                # 第181轮复核 [7]：单源同时受 10 次硬上限约束——IPv6 /64
                # 聚合桶本身允许 100 次失败，若不在此预检拦截，伪造多个
                # /64 前缀可利用单源上限绕过轮换总预算（412 次才 429）。
                # 第182轮 [12]：硬预检按单个追加地址计，同 /64 其它主机
                # 的正确令牌不在比较前被 429（/64 贡献上限仍由下方计数键约束）
                rotation_source_key = (
                    f"rotation-src-addr:{rotation_key}:"
                    f"ip:{_single_address_key(appended_address)}"
                )
                source_blocked, source_retry = (
                    _rotation_source_budget_limiter().is_blocked(
                        rotation_source_key
                    )
                )
                if source_blocked:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(source_retry, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(source_retry))
                            )
                        },
                    ))
            prelock_key = f"ip:{_bucket_address(appended_address)}"
            if _is_ipv6_aggregate_key(prelock_key):
                global_blocked, global_retry = (
                    auth_failure_limiter_ipv6_global.is_blocked("ipv6")
                )
                if global_blocked and not known_token:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(global_retry, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(global_retry))
                            )
                        },
                    ))
                if not known_token:
                    gate_key = prelock_key
                    # 第181轮 [12]：单源槽位按单个客户端地址计，不按 /64
                    gate_source = _peer_key(appended_address)
                    gate_handle = await _auth_compare_enter(
                        prelock_key,
                        source=gate_source,
                    )
                    if gate_handle is not None:
                        global_retry = _auth_global_budget_retry(request)
                        if global_retry > 0:
                            _auth_compare_exit(gate_handle)
                            gate_handle = None
                            return _auth_rate_limited_response(global_retry)
                if gate_handle is None and not known_token:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌校验排队过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": 1.0,
                        },
                        headers={"Retry-After": "1"},
                    ))
            else:
                if _is_ipv6_source_key(prelock_key):
                    # NAT64 单地址桶同样计入全局失败预算（见上）
                    global_blocked, global_retry = (
                        auth_failure_limiter_ipv6_global.is_blocked("ipv6")
                    )
                    if global_blocked and not known_token:
                        return add_security_headers(JSONResponse(
                            status_code=429,
                            content={
                                "detail": "访问令牌错误次数过多，请稍后再试。",
                                "code": "auth_rate_limited",
                                "retry_after": round(global_retry, 1),
                            },
                            headers={
                                "Retry-After": str(
                                    max(1, math.ceil(global_retry))
                                )
                            },
                        ))
                blocked, retry_after = auth_failure_limiter.is_blocked(
                    prelock_key
                )
                if blocked and not known_token:
                    # 正确令牌只多做一次常量时间比较：预锁定用于挡住
                    # 错误令牌，不能把共享跳/NAT 后的正确令牌用户
                    # 一并 429（否则 10 次错误令牌即可全家 DoS）
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(retry_after, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(retry_after))
                            )
                        },
                    ))
        else:
            # 无法证明客户端地址（本机直连/共享桶/多级代理）：不能
            # 预锁定共享键，否则任何人的错误尝试都会误锁全家；改为
            # 同键互斥闸门——并发请求串行比较令牌、相邻比较至少间隔
            # 0.2s，在线猜解被真正限速；已知正确令牌直通。单源槽位
            # 按已解析的真实客户端地址计；地址不可解析时只保留总
            # 队列上限，攻击者占满自己的槽位不能把全家挡在 429
            if not known_token:
                if (
                    _is_ipv6_source_key(_budget_source_key(request))
                    or _forwarded_budget_unprovable(request)
                ):
                    # 闸门分支同样受「不按前缀分桶」的 IPv6 全局失败
                    # 预算约束：多级/多元素代理头下轮换 /64 不能靠每次
                    # 新桶绕过硬上限；正确令牌仍直通
                    # 第196轮复核 [5]：解析失败的声明头同样是不可证明来源
                    global_blocked, global_retry = (
                        auth_failure_limiter_ipv6_global.is_blocked("ipv6")
                    )
                    if global_blocked:
                        return add_security_headers(JSONResponse(
                            status_code=429,
                            content={
                                "detail": "访问令牌错误次数过多，请稍后再试。",
                                "code": "auth_rate_limited",
                                "retry_after": round(global_retry, 1),
                            },
                            headers={
                                "Retry-After": str(
                                    max(1, math.ceil(global_retry))
                                )
                            },
                        ))
                # 地址不可证明（共享桶/多级代理/解析失败）：分槽键只能
                # 落到代理对端本身，等于全家共用同一份「单源」额度，
                # 单个未认证客户端即可占满 32 槽把全家挡在 429。这里
                # 统一改用总队列（64 槽 + 0.2s 串行间隔）；按真实客户端
                # 分槽需要 MEDIX_PROXY_CLIENT_IP_HEADER 且代理保证覆盖
                # 写入（MEDIX_PROXY_SINGLE_HOP）（第七十八轮）
                gate_key = loopback_bucket_key
                gate_source = ""
                gate_handle = await _auth_compare_enter(
                    loopback_bucket_key,
                    source="",
                )
                if gate_handle is not None:
                    global_retry = _auth_global_budget_retry(request)
                    if global_retry > 0:
                        _auth_compare_exit(gate_handle)
                        gate_handle = None
                        return _auth_rate_limited_response(global_retry)
            if gate_handle is None and not known_token:
                return add_security_headers(JSONResponse(
                    status_code=429,
                    content={
                        "detail": "访问令牌校验排队过多，请稍后再试。",
                        "code": "auth_rate_limited",
                        "retry_after": 1.0,
                    },
                    headers={"Retry-After": "1"},
                ))
        try:
            if gate_handle is not None:
                pre_loopback = _is_loopback_client(request)
                pre_trusted_proxy = bool(
                    _trust_proxy_headers()
                    and _is_trusted_proxy_peer(peer_host)
                )
                pre_limiter = (
                    auth_failure_limiter_loopback
                    if pre_loopback
                    else auth_failure_limiter
                )
                pre_key = (
                    loopback_bucket_key
                    if pre_loopback and pre_trusted_proxy
                    else _shared_failure_auth_key(request, peer_host)
                )
                if gate_unprovable:
                    pre_key = f"spoof:{loopback_bucket_key}"
                # 共享键（共享桶/spoof/IPv6 /64 聚合）不是可证明的
                # 独立客户端：不能用每来源 10 次桶做比较前硬预锁定，
                # 否则任何一个人输错 10 次令牌就锁住整片用户；统一按
                # 回环共享桶的高阈值计数。聚合桶满后同样必须先前置
                # 429 停止令牌比较，否则 /64 桶满只是把 401 换成 429，
                # 仍可持续逐次猜解（第一百七十九轮 [12]）
                pre_shared = bool(shared_bucket or gate_unprovable)
                if appended_address:
                    # 代理追加地址可证明：失败计数必须落在与预锁定
                    # 相同的桶与限流器上，不能被共享桶键拆开导致
                    # 「10 次后仍逐次比较」（第八十三轮）
                    pre_shared = False
                    pre_limiter = auth_failure_limiter
                    pre_key = f"ip:{_bucket_address(appended_address)}"
                pre_aggregate = _is_ipv6_aggregate_key(pre_key)
                if pre_shared or pre_aggregate:
                    pre_limiter = auth_failure_limiter_loopback
                if pre_shared and not gate_unprovable:
                    pre_key = (
                        loopback_bucket_key
                        if pre_loopback
                        else _shared_failure_auth_key(request, peer_host)
                    )
                pre_blocked, pre_retry = pre_limiter.is_blocked(pre_key)
                if pre_blocked and pre_retry > 0:
                    if pre_aggregate:
                        # 第179轮复核 [5]：IPv6 /64 聚合桶不做硬预锁定，
                        # 否则一人输错令牌全家正确令牌被锁 429；桶满后
                        # 每次比较前退避最多 5 秒（≈全局 60 次/5 分钟），
                        # 既不锁死同 /64 的正确令牌，也把猜解速率压回
                        # 设计量级（第一百七十九轮 [12]）
                        # 第180轮 [16]：睡眠前先释放比较闸门与来源槽位
                        # （与下方非聚合分支同口径），否则持锁睡 5 秒
                        # 会把同 /64 的正确令牌新客户端挤成 429；退避后
                        # 用同一闸门键/来源重新进入再执行令牌比较
                        _auth_compare_exit(gate_handle)
                        gate_handle = None
                        backoff_seconds = min(pre_retry, 5.0)
                        await _auth_sleep(backoff_seconds)
                        gate_handle = await _auth_compare_enter(
                            gate_key or loopback_bucket_key,
                            source=gate_source,
                        )
                        if gate_handle is None:
                            return add_security_headers(JSONResponse(
                                status_code=429,
                                content={
                                    "detail": "访问令牌校验排队过多，请稍后再试。",
                                    "code": "auth_rate_limited",
                                    "retry_after": 1.0,
                                },
                                headers={"Retry-After": "1"},
                            ))
                        if isinstance(gate_handle, dict):
                            # 第181轮 [13]：本次比较结束后把闸门下轮可比较
                            # 时间推进 backoff 秒，并发/后续重入请求在闸门
                            # 内等待该冷却时间，不能并行睡醒后继续 5 次/秒
                            gate_handle["cooldown"] = backoff_seconds
                            # 第182轮 [5]：同 /64 内所有来源共享该退避间隔
                            gate_handle["shared_interval"] = backoff_seconds
                        global_retry = _auth_global_budget_retry(
                            request
                        )
                        if global_retry > 0:
                            _auth_compare_exit(gate_handle)
                            gate_handle = None
                            return _auth_rate_limited_response(
                                global_retry
                            )
                    else:
                        # 失败桶已满：先释放比较闸门再退避（最多 5 秒），
                        # 错误令牌的睡眠不能占着共享锁把全家的请求拖慢；
                        # 退避结束直接 429，不再执行令牌比较
                        _auth_compare_exit(gate_handle)
                        gate_handle = None
                        await _auth_sleep(min(pre_retry, 5.0))
                        return add_security_headers(JSONResponse(
                            status_code=429,
                            content={
                                "detail": "访问令牌错误次数过多，请稍后再试。",
                                "code": "auth_rate_limited",
                                "retry_after": round(pre_retry, 1),
                            },
                            headers={
                                "Retry-After": str(
                                    max(1, math.ceil(pre_retry))
                                )
                            },
                        ))
            if (
                not known_token
                and (
                    (
                        _trust_proxy_headers()
                        and _is_trusted_proxy_peer(peer_host)
                    )
                    # 第184轮复核 [5]：未开启代理头信任但受信代理透传地址头
                    # 时同样走单源封顶计数，预检查口径必须一致
                    or untrusted_forwarded
                    # 第184轮复核 [10]：未开启代理头信任的受信代理且
                    # 不带地址头时同样走共享桶单源封顶
                    or (
                        _is_trusted_proxy_peer(peer_host)
                        and not _trust_proxy_headers()
                        and shared_bucket
                        and not _is_ipv6_aggregate_key(
                            loopback_bucket_key
                        )
                        and _needs_auth_source_cap(request, peer_host)
                    )
                )
            ):
                # 共享回环桶已满时直接 429，不再执行令牌比较：桶满
                # 之后比较仍会继续，轮换地址按请求速率在线猜解的
                # 成本不升反降（.check 的计数留在比较之后）
                shared_blocked, shared_retry = (
                    auth_failure_limiter_loopback.is_blocked(
                        loopback_bucket_key
                    )
                )
                total_blocked, total_retry = (False, 0.0)
                if not shared_blocked:
                    # 第184轮 [15]：单源封顶后的总尝试预算
                    total_blocked, total_retry = (
                        auth_failure_limiter_loopback.is_blocked(
                            f"shared-src-total:{loopback_bucket_key}"
                        )
                    )
                if shared_blocked:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(shared_retry, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(shared_retry))
                            )
                        },
                    ))
                if total_blocked:
                    # 第184轮复核 [9]：预算用尽后先释放闸门退避再比较：
                    # 错误令牌失败后仍 429，持正确令牌的新会话经短暂
                    # 退避即可进入，不把全家新会话硬锁死
                    backoff_seconds = min(total_retry, 5.0)
                    if gate_handle is not None:
                        _auth_compare_exit(gate_handle)
                        gate_handle = None
                    await _auth_sleep(backoff_seconds)
                    gate_handle = await _auth_compare_enter(
                        gate_key or loopback_bucket_key,
                        source=gate_source,
                    )
                    if gate_handle is None:
                        return add_security_headers(JSONResponse(
                            status_code=429,
                            content={
                                "detail": "访问令牌校验排队过多，请稍后再试。",
                                "code": "auth_rate_limited",
                                "retry_after": 1.0,
                            },
                            headers={"Retry-After": "1"},
                        ))
                    if isinstance(gate_handle, dict):
                        gate_handle["cooldown"] = backoff_seconds
                        gate_handle["shared_interval"] = backoff_seconds
            if not is_authorized(request):
                loopback_source = _is_loopback_client(request)
                trusted_proxy_request = bool(
                    _trust_proxy_headers()
                    and _is_trusted_proxy_peer(peer_host)
                )
                # 第180轮 [10]：未开启代理信任的本机对端（含带地址头
                # 的伪造/隧道请求）同样按回环限流桶计数
                peer_loopback_direct = bool(
                    not _trust_proxy_headers()
                    and (
                        not peer_host
                        or _is_loopback_address(
                            _peer_key(peer_host)
                        )
                    )
                )
                limiter = (
                    auth_failure_limiter_loopback
                    if (loopback_source or peer_loopback_direct)
                    else auth_failure_limiter
                )
                limiter_key = _client_ip_key(request)
                if (
                    _has_proxy_headers(request)
                    and not trusted_proxy_request
                ):
                    # 地址头不可信：失败按真实 TCP 对端计数，避免所有
                    # 带头的客户端共用 ip:untrusted-proxy 哨兵桶
                    limiter_key = (
                        f"ip:{_bucket_address(peer_host or 'unknown')}"
                    )
                # IPv6 全局失败预算按解析出的来源地址计：即使失败计数
                # 落进 spoof/共享桶，轮换 /64 的在线猜解也不能绕过它
                budget_key = _budget_source_key(request)
                if loopback_source and trusted_proxy_request:
                    # 受信代理改写出的回环别名（127.0.0.2…）不能各自开
                    # 新桶：回环来源的失败统一按代理对端计数
                    limiter_key = loopback_bucket_key
                # 第196轮 [12]、复核 [4][5]：IPv6 全局失败预算记账提前到
                # spoof-src 单源封顶之前——不可证明来源的失败同样计入全局
                # 预算，不能被提前 429 截断（否则全局 60 次/5 分钟上限
                # 永不触发、比较闸门前的全局预检形同虚设）
                if (
                    _is_ipv6_source_key(budget_key)
                    or _forwarded_budget_unprovable(request)
                ):
                    # 跨 /64 轮换源地址：全局预算同样计数，超过后
                    # 整段 IPv6 比较被限速，而不是每 /64 各有一份额度；
                    # NAT64 单地址桶同样计入，否则轮换映射地址放大猜解。
                    # 单源贡献上限：同一 /64 最多消耗 10 次，不能一家
                    # 打满整份预算（第七十九轮）
                    if _forwarded_budget_unprovable(request):
                        # 第196轮复核 [4]：不可证明来源的「单源」键来自
                        # 客户端可伪造的左项，固定伪造地址也会被单源上限
                        # 截断而永远到不了全局上限；每次失败都计入全局
                        auth_failure_limiter_ipv6_global.check("ipv6")
                    else:
                        source_budget_ok, _source_retry = (
                            _ipv6_source_budget_limiter().check(
                                f"ipv6-src:{budget_key}"
                            )
                        )
                        if source_budget_ok:
                            auth_failure_limiter_ipv6_global.check("ipv6")
                if gate_unprovable:
                    # 来源地址不可证明（仅来自客户端可影响的左项）：
                    # 失败记入独立 spoof 桶，绝不写进被害者真实地址桶
                    limiter_key = f"spoof:{loopback_bucket_key}"
                    # 单源贡献上限：每个不可证明来源同样按自身键计
                    # 10 次/5 分钟，用尽后不再累计共享 spoof 桶。否则
                    # 一个客户端 100 次错误令牌即可填满 spoof 桶，经
                    # 同一代理、未持短期凭证的正确令牌用户全部在比较
                    # 前被 429，且可被持续维持（第七十三轮审查）
                    # 来源地址不可证明时 budget_key 仍来自客户端可写
                    # 的左项：轮换伪造地址即可重置贡献额度。单源额度
                    # 必须按服务端可证明的对端（代理自身）计
                    source_key = f"spoof-src:{loopback_bucket_key}"
                    source_allowed, source_retry = (
                        auth_failure_limiter.check(source_key)
                    )
                    if not source_allowed:
                        return add_security_headers(JSONResponse(
                            status_code=429,
                            content={
                                "detail": "访问令牌错误次数过多，请稍后再试。",
                                "code": "auth_rate_limited",
                                "retry_after": round(source_retry, 1),
                            },
                            headers={
                                "Retry-After": str(
                                    max(1, math.ceil(source_retry))
                                )
                            },
                        ))
                # 共享键（共享桶/spoof/IPv6 /64 聚合）不是可证明的
                # 独立客户端：按 100 次/5 分钟的回环共享桶计数，不用
                # 每来源 10 次阈值（一人输错就锁整片用户）
                shared_scope = bool(shared_bucket or gate_unprovable)
                if appended_address:
                    # 代理追加地址可证明：失败必须记入与预锁定相同的
                    # 独立桶，否则共享桶把计数吞掉，10 次错误令牌后仍
                    # 逐次比较（第八十三轮 [6]/[11]）
                    limiter = auth_failure_limiter
                    limiter_key = f"ip:{_bucket_address(appended_address)}"
                    shared_scope = False
                aggregate_scope = _is_ipv6_aggregate_key(limiter_key)
                if shared_scope or aggregate_scope:
                    limiter = auth_failure_limiter_loopback
                source_capped = False
                if (
                    shared_scope
                    and not gate_unprovable
                    and _needs_auth_source_cap(request, peer_host)
                ):
                    limiter_key = (
                        loopback_bucket_key
                        if loopback_source
                        else _shared_failure_auth_key(request, peer_host)
                    )
                    # 共享桶同样需要单源贡献上限：受信代理无可用地址
                    # 头时一个客户端 100 次错误令牌即可填满整桶并
                    # 持续锁死全家。额度按可证明的代理对端计；用尽后
                    # 不再向共享桶累计，错误令牌仍按 401 返回（比较
                    # 经闸门串行限速），正确令牌用户不受影响
                    source_allowed, _source_retry = (
                        auth_failure_limiter.check(
                            f"shared-src:{loopback_bucket_key}"
                        )
                    )
                    source_capped = not source_allowed
                if source_capped:
                    # 第184轮 [15]：单源封顶只限制对共享桶的贡献；用
                    # 独立总尝试键按回环桶同阈值计数，额度用尽后 429
                    # 停止无限在线猜解，且不污染共享桶计数
                    total_allowed, total_retry = (
                        _check_shared_capped_total(loopback_bucket_key)
                    )
                    allowed, retry_after = (
                        (True, 0.0) if total_allowed
                        else (False, total_retry)
                    )
                else:
                    allowed, retry_after = limiter.check(limiter_key)
                if not allowed:
                    return add_security_headers(JSONResponse(
                        status_code=429,
                        content={
                            "detail": "访问令牌错误次数过多，请稍后再试。",
                            "code": "auth_rate_limited",
                            "retry_after": round(retry_after, 1),
                        },
                        headers={
                            "Retry-After": str(
                                max(1, math.ceil(retry_after))
                            )
                        },
                    ))
                if (
                    limiter is not auth_failure_limiter_loopback
                    and _trust_proxy_headers()
                    and _is_trusted_proxy_peer(peer_host)
                ):
                    # 共享桶只统计「尚未被自身限流挡住」的失败：攻击者
                    # 单键满载后不再继续累积共享桶，避免拖慢本机用户；
                    # 轮换地址的攻击每个新键仍会为共享桶计数。
                    # 单源贡献上限按可证明的 TCP 对端计：轮换伪造
                    # X-Forwarded-For 不能把共享回环桶填满
                    source_allowed, _source_retry = (
                        auth_failure_limiter.check(
                            f"shared-src:{loopback_bucket_key}"
                        )
                    )
                    shared_allowed = True
                    shared_retry = 0.0
                    if source_allowed:
                        shared_allowed, shared_retry = (
                            auth_failure_limiter_loopback.check(
                                loopback_bucket_key
                            )
                        )
                    if not shared_allowed:
                        return add_security_headers(JSONResponse(
                            status_code=429,
                            content={
                                "detail": "访问令牌错误次数过多，请稍后再试。",
                                "code": "auth_rate_limited",
                                "retry_after": round(shared_retry, 1),
                            },
                            headers={
                                "Retry-After": str(
                                    max(1, math.ceil(shared_retry))
                                )
                            },
                        ))
                if appended_address:
                    rotation_budget_key = _proxy_appended_rotation_key(
                        request
                    )
                    if rotation_budget_key:
                        # 第178轮 [5]：本机代理追加地址的跨地址总失败预算
                        # （100 次/5 分钟）；轮换伪造 XFF 不能无限开新桶
                        # 第181轮 [6]：单源贡献上限，避免单个 IPv6 /64
                        # 聚合桶打满共享轮换预算 429 其它前缀正确令牌
                        # 第182轮 [12]：单地址硬预检键同步计数（仅阻断
                        # 超过 10 次失败的单个地址，不波及同 /64 其它主机）
                        _rotation_source_budget_limiter().check(
                            f"rotation-src-addr:{rotation_budget_key}:"
                            f"ip:{_single_address_key(appended_address)}"
                        )
                        # 第182轮复核 [8]：即使 /64 贡献上限用尽，本次失败
                        # 仍计入本机代理轮换总预算，避免同一 /64 轮换地址
                        # 把失败比较放大到数百次
                        _rotation_source_budget_limiter().check(
                            f"rotation-src:{rotation_budget_key}:"
                            f"ip:{_bucket_address(appended_address)}"
                        )
                        auth_failure_limiter_loopback.check(
                            rotation_budget_key
                        )
                return add_security_headers(JSONResponse(
                    status_code=401,
                    content={"detail": "需要访问令牌", "code": "auth_required"},
                ))
            elif get_access_token():
                # 认证成功：签发短期内存凭证，后续请求经凭证直通闸门，
                # 不必每次重复比较原始令牌
                _remember_token_proof(request)

        finally:
            if gate_handle is not None:
                _auth_compare_exit(gate_handle)
    if path in CHAT_PATHS:
        chat_limiter.limit = get_rate_limit()
        client_key = _rate_limit_key(request)
        allowed, retry_after = _endpoint_rate_check(chat_limiter, client_key, request)
        if not allowed:
            return add_security_headers(JSONResponse(
                status_code=429,
                content={
                    "detail": "会诊请求过于频繁，请稍后再试。",
                    "code": "rate_limited",
                    "retry_after": round(retry_after, 1),
                },
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            ))

    if path in DIAGNOSE_PATHS:
        client_key = _rate_limit_key(request)
        allowed, retry_after = _endpoint_rate_check(diagnose_limiter, client_key, request)
        if not allowed:
            return add_security_headers(JSONResponse(
                status_code=429,
                content={
                    "detail": "自检请求过于频繁，请稍后再试。",
                    "code": "rate_limited",
                    "retry_after": round(retry_after, 1),
                },
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            ))

    knowledge_write = path in KNOWLEDGE_WRITE_PATHS or (
        path.startswith("/api/knowledge/documents/")
        and request.method in ("PUT", "DELETE")
    )
    if knowledge_write:
        client_key = _rate_limit_key(request)
        allowed, retry_after = _endpoint_rate_check(knowledge_limiter, client_key, request)
        if not allowed:
            return add_security_headers(JSONResponse(
                status_code=429,
                content={
                    "detail": "知识库操作过于频繁，请稍后再试。",
                    "code": "rate_limited",
                    "retry_after": round(retry_after, 1),
                },
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            ))

    if path == "/api/attachments/export.zip":
        client_key = _rate_limit_key(request)
        allowed, retry_after = _endpoint_rate_check(attachment_export_limiter, client_key, request)
        if not allowed:
            return add_security_headers(JSONResponse(
                status_code=429,
                content={
                    "detail": "附件导出过于频繁，请稍后再试。",
                    "code": "rate_limited",
                    "retry_after": round(retry_after, 1),
                },
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            ))

    if path == "/api/attachments" and request.method == "POST":
        client_key = _rate_limit_key(request)
        allowed, retry_after = _endpoint_rate_check(attachment_limiter, client_key, request)
        if not allowed:
            return add_security_headers(JSONResponse(
                status_code=429,
                content={
                    "detail": "附件上传过于频繁，请稍后再试。",
                    "code": "rate_limited",
                    "retry_after": round(retry_after, 1),
                },
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            ))

    response = add_security_headers(
        await call_next(request),
        include_csp=path not in DOC_PATHS,
    )
    if path.startswith("/api/"):
        # 会诊与健康数据不应被浏览器或中间代理缓存
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# ===== API =====

@app.get("/api/auth/verify")
async def verify_access_token():
    """受保护的轻量接口，供前端确认访问令牌是否有效。"""
    return {"ok": True}


@app.get("/api/templates/{kind}")
async def download_csv_template(kind: str):
    """下载健康数据导入模板（带 BOM，列名与导入器一致）。"""
    import csv
    import io

    template = CSV_IMPORT_TEMPLATES.get(str(kind or "").strip().lower())
    if template is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(
        [template["headers"], template["example"]]
    )
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition":
                f'attachment; filename="medix-{kind}-template.csv"',
            "Cache-Control": "no-store",
        },
    )


AUDIT_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?$")


def audit_date_param(name: str, value: Optional[str]) -> Optional[str]:
    """校验审计筛选日期：接受 YYYY-MM-DD 或 ISO 时间。"""
    value = (value or "").strip()
    if not value:
        return None
    if not AUDIT_DATE_PATTERN.match(value):
        raise HTTPException(
            status_code=400,
            detail=f"{name} 格式应为 YYYY-MM-DD 或 ISO 时间",
        )
    return value


def audit_filter_kwargs(
    action: Optional[str],
    start: Optional[str],
    end: Optional[str],
    keyword: Optional[str],
) -> Dict[str, Any]:
    return {
        "action": action or None,
        "start": audit_date_param("start", start),
        "end": audit_date_param("end", end),
        "keyword": keyword or None,
    }


@app.get("/api/audit")
async def audit_log(
    limit: int = 50,
    action: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    q: Optional[str] = None,
):
    """最近的操作审计（删除、归档、导入导出等），支持筛选。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 50), 500))
    kwargs = audit_filter_kwargs(action, start, end, q)
    store = get_session_store()
    actions = await asyncio.to_thread(
        store.list_audit_log, limit, **kwargs
    )
    available = await asyncio.to_thread(store.list_audit_actions)
    return {"actions": actions, "available_actions": available}


@app.get("/api/audit/export.csv")
async def export_audit_csv(
    action: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    q: Optional[str] = None,
):
    """导出操作审计 CSV（带 BOM），筛选条件与列表一致。"""
    import csv
    import io

    from memory import get_session_store

    kwargs = audit_filter_kwargs(action, start, end, q)
    items = await asyncio.to_thread(
        get_session_store().list_audit_log, 100000, **kwargs
    )
    rows = [["时间", "动作", "对象", "说明"]]
    for item in reversed(items):
        rows.append([
            csv_safe_cell(item.get("created_at", "")),
            csv_safe_cell(item.get("action", "")),
            csv_safe_cell(item.get("target", "")),
            csv_safe_cell(item.get("detail", "")),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = f"medix-audit-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/status")
async def get_status(request: Request):
    """健康检查 + 配置状态，前端用它决定是否显示警告。"""
    from core.backup import get_auto_backup_hours
    from core.llm_client import LLM_CONFIG

    api_key = (LLM_CONFIG.get("api_key") or "").strip()
    mem0_enabled = False
    if state.coordinator is not None:
        # 测试或自定义协调器可能没有长期记忆字段，逐级 getattr
        long_term = getattr(state.coordinator, "long_term_memory", None)
        mem0_enabled = bool(getattr(long_term, "enabled", False))

    # 状态接口保持公开供登录页探活。启用访问令牌后，响应不能随请求
    # 携带的令牌是否有效而变化，否则会变成不受限流的令牌爆破预言机：
    # 模型配置与原始异常只在未启用令牌时返回。
    token_required = bool(get_access_token())
    privileged = not token_required
    startup_error = state.startup_error
    kb_error = state.kb_error
    if not privileged:
        startup_error = "服务初始化失败，请查看服务端日志。" if startup_error else None
        kb_error = "知识库加载失败，请查看服务端日志。" if kb_error else None

    return {
        "ok": state.startup_error is None,
        "web_build": WEB_BUILD_ID,
        "startup_error": startup_error,
        "auth_required": token_required,
        "llm_configured": bool(api_key),
        "pricing": get_pricing(),
        "monthly_token_budget": get_token_budget(),
        "auto_archive_days": get_auto_archive_days(),
        "model_name": LLM_CONFIG.get("model_name") if privileged else None,
        "base_url": (
            _public_base_url(LLM_CONFIG.get("base_url")) if privileged else None
        ),
        "mem0_enabled": mem0_enabled,
        "knowledge_base": {
            "status": state.kb_status,
            "error": kb_error,
        },
        "auto_backup": {
            "enabled": get_auto_backup_hours() > 0,
            "last_attempt_at": _auto_backup_state["last_attempt_at"],
            "last_success_at": _auto_backup_state["last_success_at"],
            "last_error": (
                _auto_backup_state["last_error"]
                if privileged
                else (
                    "自动备份失败，请查看服务端日志。"
                    if _auto_backup_state["last_error"]
                    else ""
                )
            ),
            "consecutive_failures": _auto_backup_state[
                "consecutive_failures"
            ],
        },
        "agents": [
            {"id": agent_id, "name": name}
            for agent_id, name in AGENT_LABELS.items()
            if agent_id != "lead_agent"
        ],
    }


@app.post("/api/diagnose/llm")
async def diagnose_llm():
    """用一次最小请求验证模型连通性，供系统自检抽屉使用。"""
    from core.llm_client import LLMClient, LLMError

    try:
        client = LLMClient()
        text, usage = await client.chat_with_usage_retry(
            [{"role": "user", "content": "只回复：OK"}],
            max_retries=1,
            max_tokens=8,
            temperature=0,
        )
    except LLMError as e:
        return {"ok": False, "code": e.code, "error": e.user_message}
    except Exception as e:
        return {"ok": False, "error": redact_secrets(str(e))}

    return {
        "ok": True,
        "reply": (text or "").strip()[:50],
        "usage": usage or {},
    }


@app.get("/api/diagnose")
async def diagnose():
    """轻量环境自检：Python、依赖、配置与知识库文件。"""
    from core.diagnostics import collect_report

    try:
        return await asyncio.to_thread(collect_report)
    except Exception as e:
        logger.exception("系统自检失败")
        raise HTTPException(status_code=500, detail="系统自检失败，请稍后重试。")


@app.post("/api/sessions", response_model=SessionResponse)
async def create_session():
    session_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{str(uuid.uuid4())[:8]}"
    return SessionResponse(session_id=session_id)


def _public_session_tags(tags: Any) -> List[str]:
    """第186轮复核 [10]：面向用户展示/导出的会话标签去掉内部删档标记。"""
    from memory.session_store import public_session_tags

    return public_session_tags(tags or [])


def _public_session_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """第186轮复核 [10]：会话列表返回给前端的标签去掉内部删档标记。"""
    for item in items:
        if "tags" in item:
            item["tags"] = _public_session_tags(item.get("tags"))
    return items


@app.get("/api/sessions")
async def list_sessions(
    limit: int = 50,
    offset: int = 0,
    q: Optional[str] = None,
    favorite: Optional[bool] = None,
    days: int = 0,
    archived: bool = False,
    tag: Optional[str] = None,
    profile: Optional[str] = None,
    risk: Optional[str] = None,
):
    """历史会诊列表（按最近更新时间倒序，支持搜索、分页、收藏、时间范围、归档、标签、档案与风险筛选）。

    archived=false（默认）只返回未归档会话；archived=true 只返回已归档会话。
    summary 汇总所有匹配会话的 Token 用量、模型调用次数与反馈，
    不受当前分页影响；每条会话附带自身用量。
    risk 取 medium/high/emergency 时按「该等级及以上」筛选。
    """
    from memory import get_session_store

    limit = max(1, min(int(limit or 50), 200))
    offset = _bounded_offset(offset)
    days = max(0, min(int(days or 0), 365))
    query = q or ""
    favorites_only = bool(favorite)
    # 第191轮 [15]：显式空档案筛选（profile=""）区分于 None（全部档案）
    risk = str(risk or "").strip().lower()
    if risk and risk not in RISK_FILTER_VALUES:
        raise HTTPException(status_code=400, detail="不支持的风险筛选")
    # 第192轮 [5]：显式空档案筛选下按删除时间截断删档续聊会话用量
    explicit_empty_profile = (
        profile is not None and not _normalized_profile_key(profile)
    )

    store = get_session_store()
    if risk:
        matched: List[Dict[str, Any]] = []
        matched_stats: Dict[str, Dict[str, Any]] = {}
        total_turns = 0
        total_calls = 0
        totals_usage: Dict[str, int] = {}
        helpful = 0
        unhelpful = 0
        scan_offset = 0
        seen_ids: set = set()
        # 逐页扫描到结束：固定 2000 条上限会让后面的高危会话被静默忽略
        while True:
            batch = await asyncio.to_thread(
                store.list_sessions,
                200,
                query,
                scan_offset,
                favorites_only,
                days,
                archived,
                tag,
                profile,
            )
            if not batch:
                break
            batch_matched = []
            for item in batch:
                level = parse_risk_level(item.pop("risk_text", ""))
                if not _risk_at_least(level, risk):
                    continue
                if item["id"] in seen_ids:
                    # 上一批之后被更新的会话会漂到下一批，不能重复计数
                    continue
                seen_ids.add(item["id"])
                item["risk"] = level
                batch_matched.append(item)
            if batch_matched:
                stats_batch = await asyncio.to_thread(
                    store.usage_by_session,
                    [item["id"] for item in batch_matched],
                    deleted_live_cutoff=explicit_empty_profile,
                )
                matched_stats.update(stats_batch)
                for stat in stats_batch.values():
                    for key, value in (stat.get("usage") or {}).items():
                        totals_usage[key] = (
                            totals_usage.get(key, 0) + int(value or 0)
                        )
                    total_turns += int(stat.get("turns") or 0)
                    total_calls += int(stat.get("llm_calls") or 0)
                    feedback = stat.get("feedback") or {}
                    helpful += int(feedback.get("helpful") or 0)
                    unhelpful += int(feedback.get("unhelpful") or 0)
                matched.extend(batch_matched)
            if len(batch) < 200:
                break
            scan_offset += len(batch)

        total = len(matched)
        sessions = matched[offset:offset + limit]
        for item in sessions:
            stat = matched_stats.get(item["id"])
            if not stat:
                continue
            item["usage"] = stat["usage"]
            item["llm_calls"] = stat["llm_calls"]
            item["turns"] = stat["turns"]
        summary: Dict[str, Any] = {
            "sessions": total,
            "loaded": len(sessions),
            "offset": offset,
            "limit": limit,
            "turns": total_turns,
            "llm_calls": total_calls,
            "usage": totals_usage,
            "feedback": {
                "total": helpful + unhelpful,
                "helpful": helpful,
                "unhelpful": unhelpful,
                "rate": round(helpful / (helpful + unhelpful) * 100, 1)
                if helpful + unhelpful else None,
            },
        }
        return {
            "sessions": _public_session_items(sessions),
            "summary": summary,
        }
    sessions, total, combined = await asyncio.gather(
        asyncio.to_thread(
            store.list_sessions,
            limit,
            query,
            offset,
            favorites_only,
            days,
            archived,
            tag,
            profile,
        ),
        asyncio.to_thread(
            store.count_sessions,
            query,
            favorites_only,
            days,
            archived,
            tag,
            profile,
        ),
        asyncio.to_thread(
            store.session_totals,
            query,
            favorites_only,
            days,
            archived,
            tag,
            profile,
        ),
    )
    totals = {
        "usage": combined["usage"],
        "llm_calls": combined["llm_calls"],
        "turns": combined["turns"],
    }
    feedback = combined["feedback"]
    stats = await asyncio.to_thread(
        store.usage_by_session, [item["id"] for item in sessions],
        deleted_live_cutoff=explicit_empty_profile,
    )

    summary: Dict[str, Any] = {
        "sessions": total,
        "loaded": len(sessions),
        "offset": offset,
        "limit": limit,
        "turns": totals["turns"],
        "llm_calls": totals["llm_calls"],
        "usage": totals["usage"],
        "feedback": feedback,
    }
    for item in sessions:
        item["risk"] = parse_risk_level(item.pop("risk_text", ""))
        stat = stats.get(item["id"])
        if not stat:
            continue
        item["usage"] = stat["usage"]
        item["llm_calls"] = stat["llm_calls"]
        item["turns"] = stat["turns"]

    return {
        "sessions": _public_session_items(sessions),
        "summary": summary,
    }


@app.get("/api/usage/daily")
async def usage_daily(
    days: int = 7,
    favorite: Optional[bool] = None,
    profile: Optional[str] = None,
):
    """按自然日汇总最近 N 天的 Token 用量与调用次数。"""
    from memory import get_session_store

    days = max(1, min(int(days or 7), 30))
    return await asyncio.to_thread(
        get_session_store().daily_usage, days, bool(favorite), profile
    )


@app.get("/api/usage/month")
async def usage_month():
    """本月 Token 用量与预算进度。"""
    from memory import get_session_store

    data = await asyncio.to_thread(
        get_session_store().month_usage
    )
    budget = get_token_budget()
    total = int(data["usage"].get("total_tokens") or 0)
    percent = round(total / budget * 100, 1) if budget > 0 else None
    exceeded = bool(budget > 0 and total >= budget)
    if percent is not None and not exceeded and percent >= 100:
        # 99.95% 不应显示成 100.0%，与 exceeded 字段保持一致
        percent = 99.9

    return {
        **data,
        "budget": budget,
        "percent": percent,
        "exceeded": exceeded,
    }


@app.get("/api/usage/export.csv")
async def usage_export_csv(
    days: int = 7,
    favorite: Optional[bool] = None,
    profile: Optional[str] = None,
):
    """导出按日用量 CSV（带 BOM，Excel 可直接打开）。"""
    import csv
    import io

    from memory import get_session_store

    days = max(1, min(int(days or 7), 30))
    data = await asyncio.to_thread(
        get_session_store().daily_usage, days, bool(favorite), profile
    )
    pricing = get_pricing()

    header = ["日期", "输入tokens", "输出tokens", "总tokens", "模型调用次数", "会诊轮次"]
    if pricing:
        header.append(f"预估费用({pricing['currency']})")

    rows = [header]
    for day in data["days"]:
        usage = day["usage"]
        row = [
            day["date"],
            usage["prompt_tokens"],
            usage["completion_tokens"],
            usage["total_tokens"],
            day["llm_calls"],
            day["turns"],
        ]
        if pricing:
            cost = (
                usage["prompt_tokens"] / 1_000_000 * pricing["input_per_million"]
                + usage["completion_tokens"] / 1_000_000 * pricing["output_per_million"]
            )
            row.append(f"{cost:.6f}")
        rows.append(row)

    totals = data["totals"]
    total_row = [
        "合计",
        totals["usage"]["prompt_tokens"],
        totals["usage"]["completion_tokens"],
        totals["usage"]["total_tokens"],
        totals["llm_calls"],
        totals["turns"],
    ]
    if pricing:
        cost = (
            totals["usage"]["prompt_tokens"] / 1_000_000 * pricing["input_per_million"]
            + totals["usage"]["completion_tokens"] / 1_000_000 * pricing["output_per_million"]
        )
        total_row.append(f"{cost:.6f}")
    rows.append(total_row)

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = f"medix-usage-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/sessions/export")
async def export_sessions():
    """导出全部会话与消息（JSON），用于本地备份或迁移。"""
    try:
        data = await asyncio.to_thread(_run_export_locked)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("导出会话失败")
        raise HTTPException(status_code=500, detail="导出会话失败，请稍后重试。")
    await record_audit(
        "session.export",
        detail=f"sessions={data.get('session_count', 0)}",
    )
    return data


@app.get("/api/sessions/export.csv")
async def export_sessions_csv(
    q: Optional[str] = None,
    favorite: Optional[bool] = None,
    days: int = 0,
    archived: bool = False,
    tag: Optional[str] = None,
    profile: Optional[str] = None,
    risk: Optional[str] = None,
):
    """按当前筛选导出会话列表 CSV（带 BOM），用于表格分析。"""
    import csv
    import io

    from memory import get_session_store

    store = get_session_store()
    query = q or ""
    favorites_only = bool(favorite)
    days = max(0, min(int(days or 0), 365))
    # 第191轮 [15]：显式空档案筛选（profile=""）区分于 None（全部档案）
    risk_filter = str(risk or "").strip().lower()
    if risk_filter and risk_filter not in RISK_FILTER_VALUES:
        raise HTTPException(status_code=400, detail="不支持的风险筛选")

    # 一次查询读取全部结果：分页 OFFSET 期间若有会话被更新，
    # updated_at 排序会让同一行跨页漂移，导致导出漏行或重复
    items = await asyncio.to_thread(
        store.list_sessions,
        100000,
        query,
        0,
        favorites_only,
        days,
        archived,
        tag,
        profile,
    )

    if risk_filter:
        filtered = []
        for item in items:
            level = parse_risk_level(item.pop("risk_text", ""))
            if _risk_at_least(level, risk_filter):
                item["risk"] = level
                filtered.append(item)
        items = filtered

    usage = await asyncio.to_thread(
        store.usage_by_session, [item["id"] for item in items],
        deleted_live_cutoff=(
            profile is not None and not _normalized_profile_key(profile)
        ),
    )
    rows = [[
        "会话编号", "标题", "档案", "标签", "收藏", "归档",
        "消息数", "轮次", "Token", "模型调用", "创建时间", "更新时间",
        "风险",
    ]]
    for item in items:
        stats = usage.get(item["id"], {})
        if "risk" in item:
            risk_level = item["risk"]
        else:
            risk_level = parse_risk_level(item.pop("risk_text", ""))
        rows.append([
            csv_safe_cell(item.get("id", "")),
            csv_safe_cell(item.get("title", "")),
            csv_safe_cell(item.get("profile", "")),
            csv_safe_cell(
                "、".join(_public_session_tags(item.get("tags")))
            ),
            "是" if item.get("favorite") else "否",
            "是" if item.get("archived") else "否",
            item.get("message_count", 0),
            stats.get("turns", 0),
            (stats.get("usage") or {}).get("total_tokens", 0),
            stats.get("llm_calls", 0),
            csv_safe_cell(item.get("created_at", "")),
            csv_safe_cell(item.get("updated_at", "")),
            csv_safe_cell(RISK_LEVEL_LABELS.get(risk_level, "")),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    await record_audit(
        "session.export.csv",
        detail=f"count={len(items)}",
    )
    filename = f"medix-sessions-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/sessions/import")
async def import_sessions(request: ImportSessionsRequest):
    """导入备份文件；已存在的会话编号会跳过，不覆盖现有记录。"""
    from memory import get_session_store

    # 只回传请求中实际出现的字段：历史备份可能没有后续新增的列表，
    # 若补成 None 参与校验和计算，会让原本有效的旧备份被判为篡改。
    payload = request.model_dump(exclude_unset=True)
    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), payload
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("导入会话失败")
        raise HTTPException(status_code=500, detail="导入会话失败，请稍后重试。")

    await asyncio.to_thread(
        _clear_short_term_tombstones,
        [
            item.get("id") for item in request.sessions
            if isinstance(item, dict)
        ],
    )
    await record_audit("session.import", detail=_import_result_detail(result))
    return {"ok": True, **result}


def _import_result_detail(result: Dict[str, Any]) -> str:
    keys = (
        "imported", "skipped", "profiles", "metrics", "targets",
        "reminders", "symptoms", "medications", "medication_logs",
        "medication_history", "vaccinations", "appointments",
        "lab_results", "allergies", "care_items", "visit_records",
        "conditions", "audit_log", "usage_events",
    )
    return " ".join(f"{key}={result.get(key, 0)}" for key in keys)


@app.get("/api/backups")
async def list_local_backups():
    """列出本地自动备份，供恢复入口选择。"""
    from core.backup import (
        FUTURE_MTIME_TOLERANCE_SECONDS, MAX_BACKUP_KEEP, list_backups,
    )

    items = []
    for path in await asyncio.to_thread(list_backups):
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append({
            "name": path.name,
            "size": stat.st_size,
            "modified_at": datetime.fromtimestamp(
                stat.st_mtime
            ).isoformat(timespec="seconds"),
            # 时间戳在未来的备份（时钟回拨/快时钟机器）标记出来，
            # 恢复入口不应默认选中这类快照
            "clock_anomaly": (
                stat.st_mtime - time.time()
                > FUTURE_MTIME_TOLERANCE_SECONDS
            ),
        })
        if len(items) >= MAX_BACKUP_KEEP:
            break
    return {"backups": items}


@app.post("/api/backups")
async def create_local_backup(request: ConfirmRequest):
    """立即创建一份本地备份，不受自动备份间隔限制。"""
    if not request.confirm:
        raise HTTPException(status_code=400, detail="请确认创建本地备份。")

    try:
        path = await asyncio.to_thread(_run_backup_job)
    except OSError as e:
        # 目录不可写/移动盘断开：预检已提前失败，不再先导出整库
        raise HTTPException(status_code=500, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("创建本地备份失败")
        raise HTTPException(
            status_code=500, detail="创建本地备份失败，请稍后重试。"
        )

    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    await record_audit(
        "session.export",
        detail=f"source=manual-backup name={path.name}",
    )
    return {"ok": True, "backup": path.name, "size": size}


@app.get("/api/backups/{name}/inspect")
async def inspect_local_backup(name: str):
    """恢复前预检：校验备份完整性并汇总各类记录数量。"""
    from core.backup import resolve_backup
    from memory.session_store import (
        _backup_checksum,
        _import_payload_problems,
        _legacy_backup_checksum,
        _previous_backup_checksum,
    )

    try:
        path = await asyncio.to_thread(resolve_backup, name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(
            status_code=404, detail="备份不存在或已被清理。"
        )
    try:
        stat = await asyncio.to_thread(path.stat)
    except OSError:
        raise HTTPException(
            status_code=404, detail="备份不存在或已被清理。"
        )
    if stat.st_size > MAX_BACKUP_FILE_BYTES:
        raise HTTPException(
            status_code=413, detail="备份文件过大，无法预检。"
        )
    try:
        text = await asyncio.to_thread(path.read_text, encoding="utf-8")
        payload = await asyncio.to_thread(json.loads, text)
    except (OSError, ValueError, UnicodeError):
        raise HTTPException(
            status_code=400, detail="备份文件无法读取或已损坏。"
        )
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="备份文件格式不正确。")

    checksum = payload.get("checksum")
    checksum_present = isinstance(checksum, str) and bool(checksum.strip())
    checksum_ok = None
    checksum_error = ""
    if checksum_present:
        try:
            expected = await asyncio.to_thread(_backup_checksum, payload)
            previous = await asyncio.to_thread(
                _previous_backup_checksum, payload
            )
            legacy = await asyncio.to_thread(
                _legacy_backup_checksum, payload
            )
        except (UnicodeError, ValueError, TypeError):
            checksum_ok = False
            checksum_error = "备份包含无法编码的字符，恢复会失败。"
        else:
            # 第182轮 [21]：接受新（含 source_id/exported_at）、
            # 上一版（第181轮）与首个校验版本三种摘要
            checksum_ok = checksum.strip() in {
                expected, previous, legacy
            }

    count_keys = (
        "profiles", "health_metrics", "metric_targets", "reminders",
        "symptoms", "medications", "medication_logs",
        "medication_history", "vaccinations", "appointments",
        "lab_results", "allergies", "care_items", "visit_records",
        "conditions", "audit_log", "usage_events",
    )
    counts = {}
    for key in count_keys:
        value = payload.get(key)
        counts[key] = len(value) if isinstance(value, list) else 0
    sessions_value = payload.get("sessions")
    sessions_type_error = (
        sessions_value is not None and not isinstance(sessions_value, list)
    )
    sessions = sessions_value if isinstance(sessions_value, list) else []
    valid_sessions = 0
    invalid_sessions = 0
    message_count = 0
    for session in sessions:
        if not isinstance(session, dict):
            invalid_sessions += 1
            continue
        if not str(session.get("id") or "").strip():
            invalid_sessions += 1
            continue
        messages = session.get("messages")
        if not isinstance(messages, list):
            invalid_sessions += 1
            continue
        valid_messages = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = message.get("content")
            if role not in ("user", "assistant"):
                continue
            if not isinstance(content, str) or not content.strip():
                continue
            valid_messages += 1
        if not valid_messages:
            invalid_sessions += 1
            continue
        valid_sessions += 1
        message_count += valid_messages
    counts["sessions"] = valid_sessions
    counts["messages"] = message_count
    # 与导入共用同一份上限规则：预检通过却恢复失败会让用户空等一次。
    # 已存在的会话整段跳过，其消息条数不受导入上限约束
    from memory import get_session_store

    existing_session_ids = await asyncio.to_thread(
        get_session_store().filter_existing_session_ids,
        [
            item.get("id") for item in sessions
            if isinstance(item, dict)
        ],
    )
    limit_problems = await asyncio.to_thread(
        _import_payload_problems,
        payload,
        100000,
        existing_session_ids,
    )
    total_records = sum(
        value for key, value in counts.items() if key != "messages"
    )

    attachment_kinds = await asyncio.to_thread(
        get_session_store().attachment_kind_stats
    )
    attachment_count = sum(
        int(item.get("count") or 0) for item in attachment_kinds
    )
    attachment_size = sum(
        int(item.get("size") or 0) for item in attachment_kinds
    )

    warnings = []
    if checksum_error:
        warnings.append(checksum_error)
    elif checksum_ok is False:
        warnings.append("校验失败，备份可能已损坏或被修改。")
    elif not checksum_present:
        warnings.append("备份没有校验信息，请确认来源可靠。")
    if sessions_type_error:
        warnings.append("会话列表格式不正确，恢复会失败。")
    if invalid_sessions:
        warnings.append(
            f"{invalid_sessions} 个会话缺少编号或有效消息，恢复时会跳过。"
        )
    if not isinstance(payload.get("version"), int):
        warnings.append("备份缺少版本号。")
    warnings.extend(limit_problems)
    if attachment_count:
        if attachment_size >= 1024 * 1024:
            size_text = f"{attachment_size / (1024 * 1024):.1f} MB"
        elif attachment_size >= 1024:
            size_text = f"{round(attachment_size / 1024)} KB"
        else:
            size_text = f"{attachment_size} 字节"
        warnings.append(
            f"本备份不包含附件文件；本机现有 {attachment_count} 份附件"
            f"（{size_text}）不会随备份恢复，请另行导出附件包。"
        )
    else:
        # 换机灾备时本机没有附件，但备份同样不含附件，必须提示
        warnings.append(
            "本备份不包含附件文件；换机恢复时请另行备份 "
            "data/attachments 目录。"
        )
    if total_records == 0:
        warnings.append("备份中没有可恢复记录。")
    has_backup_arrays = isinstance(sessions_value, list) or any(
        isinstance(payload.get(key), list) for key in count_keys
    )
    restore_ready = (
        checksum_ok is not False
        and not sessions_type_error
        and not limit_problems
        and has_backup_arrays
        and total_records > 0
    )

    raw_version = payload.get("version")
    version = (
        strip_lone_surrogates(raw_version)
        if isinstance(raw_version, str) else raw_version
    )
    if isinstance(version, float) and not math.isfinite(version):
        version = None
    exported_at = payload.get("exported_at")
    if exported_at is not None:
        exported_at = strip_lone_surrogates(str(exported_at))[:40]

    return {
        "name": path.name,
        "size": stat.st_size,
        "modified_at": datetime.fromtimestamp(
            stat.st_mtime
        ).isoformat(timespec="seconds"),
        "version": version,
        "exported_at": exported_at,
        "checksum_present": checksum_present,
        "checksum_ok": checksum_ok,
        "counts": counts,
        "attachment_summary": {
            "count": attachment_count,
            "size": attachment_size,
        },
        "invalid_sessions": invalid_sessions,
        "total_records": total_records,
        "restore_ready": restore_ready,
        "warnings": warnings,
    }


@app.post("/api/backups/{name}/restore")
async def restore_local_backup(name: str, request: ConfirmRequest):
    """恢复指定本地备份；与导入一样只合并、跳过已有记录。"""
    from core.backup import resolve_backup
    from memory import get_session_store

    if not request.confirm:
        raise HTTPException(status_code=400, detail="请确认恢复本地备份。")

    try:
        path = await asyncio.to_thread(resolve_backup, name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(
            status_code=404, detail="备份不存在或已被清理。"
        )

    try:
        if path.stat().st_size > MAX_BACKUP_FILE_BYTES:
            raise HTTPException(
                status_code=413, detail="备份文件过大，无法直接恢复。"
            )
        text = await asyncio.to_thread(path.read_text, encoding="utf-8")
        # 超大备份的 JSON 解析不能占住事件循环（会冻结流式会诊）
        payload = await asyncio.to_thread(json.loads, text)
    except HTTPException:
        raise
    except (OSError, ValueError, UnicodeError):
        raise HTTPException(
            status_code=400, detail="备份文件无法读取或已损坏。"
        )
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="备份文件格式不正确。")

    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), payload
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("恢复本地备份失败")
        raise HTTPException(
            status_code=500, detail="恢复备份失败，请稍后重试。"
        )

    await asyncio.to_thread(
        _clear_short_term_tombstones,
        [
            item.get("id") for item in (payload.get("sessions") or [])
            if isinstance(item, dict)
        ],
    )
    await record_audit(
        "session.import",
        detail=f"source=backup:{name} {_import_result_detail(result)}",
    )
    return {"ok": True, "backup": name, **result}


@app.delete("/api/backups/{name}")
async def delete_local_backup(name: str, request: ConfirmRequest):
    """删除指定的本地备份文件。"""
    from core.backup import delete_backup

    if not request.confirm:
        raise HTTPException(status_code=400, detail="请确认删除本地备份。")

    try:
        await asyncio.to_thread(delete_backup, name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(
            status_code=404, detail="备份不存在或已被清理。"
        )
    except OSError:
        logger.exception("删除本地备份失败")
        raise HTTPException(
            status_code=500, detail="删除本地备份失败，请稍后重试。"
        )

    await record_audit("backup.delete", name)
    return {"ok": True, "backup": name}


@app.post("/api/maintenance/purge")
async def purge_old_sessions(request: PurgeRequest):
    """删除指定天数以前的会诊及其消息（不可恢复）。"""
    from datetime import timedelta

    from memory import ShortTermMemory, get_session_store

    cutoff = (
        datetime.now() - timedelta(days=request.days)
    ).isoformat(timespec="seconds")
    result = await asyncio.to_thread(
        get_session_store().purge_sessions_before, cutoff
    )
    session_ids = result.pop("session_ids", [])
    session_profiles = result.pop("session_profiles", {})
    if session_ids:
        def clear_short_term() -> None:
            memory = ShortTermMemory()
            for session_id in session_ids:
                # 先登记墓碑再清空，避免清空后的并发恢复把已删会话写回
                memory.seal_session(session_id)
                memory.clear_session(session_id)

        await asyncio.to_thread(clear_short_term)
        entries = [
            (str(session_profiles.get(session_id) or ""), session_id)
            for session_id in session_ids
        ]
        store = get_session_store()
        await asyncio.to_thread(store.queue_memory_cleanup, entries)
        if await asyncio.to_thread(_erase_long_term_entries, entries):
            await asyncio.to_thread(
                store.complete_memory_cleanup, entries
            )
        await asyncio.to_thread(_erase_session_summaries, session_ids)
        for session_id in session_ids:
            await asyncio.to_thread(
                store.redact_audit_targets,
                ["session.tags"], session_id, "tags=redacted",
                "tags=redacted",
            )
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["session.bulk_tags"], "", "tags=redacted",
            "tags=redacted", True,
        )
    await record_audit(
        "maintenance.purge",
        f"days={request.days}",
        f"sessions={result['sessions']} messages={result['messages']}",
    )
    return {"ok": True, **result, "cutoff": cutoff}


@app.get("/api/feedback/recent")
async def recent_feedback(
    limit: int = 10,
    rating: int = -1,
    profile: Optional[str] = None,
):
    """最近的会诊反馈（默认待改进），用于质量复核。"""
    from memory import get_session_store

    if rating not in (-1, 1):
        raise HTTPException(status_code=400, detail="rating 只能是 1 或 -1")
    limit = max(1, min(int(limit or 10), 50))
    items = await asyncio.to_thread(
        get_session_store().recent_feedback, limit, rating, profile
    )
    return {"feedback": items}


@app.get("/api/feedback/export.csv")
async def export_feedback_csv(
    rating: int = -1, profile: Optional[str] = None
):
    """导出会诊反馈 CSV（默认待改进），带 BOM。"""
    import csv
    import io

    from memory import get_session_store

    if rating not in (-1, 1):
        raise HTTPException(status_code=400, detail="rating 只能是 1 或 -1")

    items = await asyncio.to_thread(
        get_session_store().recent_feedback, 100000, rating, profile
    )
    rows = [["更新时间", "会话编号", "会话标题", "评分", "反馈原因"]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("updated_at", "")),
            csv_safe_cell(item.get("session_id", "")),
            csv_safe_cell(item.get("session_title", "")),
            "有用" if item.get("rating") == 1 else "待改进",
            csv_safe_cell(item.get("comment", "")),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    await record_audit(
        "feedback.export.csv",
        detail=f"count={len(items)} rating={rating}",
    )
    filename = f"medix-feedback-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/insights/quality")
async def quality_insights(
    days: int = 30, profile: Optional[str] = None
):
    """最近一段时间的会诊质量概览（急症、用药提示、反馈与平均用量）。"""
    from memory import get_session_store

    days = max(1, min(int(days or 30), 365))
    return await asyncio.to_thread(
        get_session_store().quality_insights, days, profile
    )


@app.get("/api/metrics")
async def list_metrics(
    profile: Optional[str] = None,
    metric: Optional[str] = None,
    limit: int = 100,
    days: int = 0,
    offset: int = 0,
    q: str = "",
):
    """健康指标记录（默认最近 100 条，可按最近天数与关键字筛选）。"""
    from memory import get_session_store

    if metric and metric not in (
        "bp", "weight", "glucose", "temperature", "heart_rate", "spo2",
        "waist", "sleep", "steps", "water", "phq9", "gad7", "cat", "ess",
        "auditc", "mmrc"
    ):
        raise HTTPException(status_code=400, detail="不支持的健康指标类型")
    limit = max(1, min(int(limit or 100), 500))
    days = max(0, min(int(days or 0), 3650))
    offset = _bounded_offset(offset)
    items = await asyncio.to_thread(
        get_session_store().list_metrics,
        profile, metric, limit, days, offset, q,
    )
    from memory.session_store import critical_metric_alerts

    for item in items:
        item["critical_alerts"] = critical_metric_alerts(
            item.get("metric"), item.get("value1"), item.get("value2")
        )
    return {"metrics": items}


@app.get("/api/metrics/summary")
async def metric_summary(
    metric: str,
    profile: Optional[str] = None,
    days: int = 0,
):
    """所选范围内的指标统计（平均/最高/最低，以及与上一周期的差值）。"""
    from memory import get_session_store

    if metric not in (
        "bp", "weight", "glucose", "temperature", "heart_rate", "spo2",
        "waist", "sleep", "steps", "water", "phq9", "gad7", "cat", "ess",
        "auditc", "mmrc"
    ):
        raise HTTPException(status_code=400, detail="不支持的健康指标类型")
    days = max(0, min(int(days or 0), 3650))
    data = await asyncio.to_thread(
        get_session_store().metric_summary, profile, metric, days
    )
    return data


@app.get("/api/medications")
async def list_medications(
    profile: Optional[str] = None,
    active_only: bool = False,
    limit: int = 1000,
    offset: int = 0,
    days: int = 7,
):
    """用药清单（可按档案、在用状态与最近天数筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 1000), 100000))
    offset = _bounded_offset(offset)
    days = max(1, min(int(days or 7), 365))
    items = await asyncio.to_thread(
        get_session_store().list_medications,
        profile, active_only, limit, offset, days,
    )
    return {"medications": items}


@app.get("/api/medications/export.csv")
async def export_medications_csv(
    profile: Optional[str] = None,
    active_only: bool = False,
    status: Optional[str] = None,
    q: Optional[str] = None,
):
    """导出用药清单 CSV（带 BOM），支持档案、在用状态与关键字筛选。"""
    import csv
    import io

    from memory import get_session_store
    from memory.session_store import adherence_rate

    items = await asyncio.to_thread(
        get_session_store().list_medications,
        profile, active_only, 100000,
    )
    status = str(status or "").strip().lower()
    if status == "active":
        items = [item for item in items if item.get("active")]
    elif status == "inactive":
        items = [item for item in items if not item.get("active")]
    query = str(q or "").strip().lower()
    if query:
        items = [
            item for item in items
            if query in " ".join(
                str(item.get(key) or "")
                for key in ("name", "dose", "frequency", "note", "profile")
            ).lower()
        ]
    rows = [[
        "药物名称", "剂量", "频次", "患者档案", "状态", "备注",
        "今日次数", "近7天次数", "最近服用", "近7天应服", "依从率",
        "剩余库存", "库存单位", "低库存阈值", "有效期", "库存与效期提示",
        "开始日期", "停药日期", "停药原因",
    ]]
    for item in items:
        expected = int(item.get("expected_week_doses") or 0)
        taken = int(item.get("week_count") or 0)
        skip_rate = bool(
            str(
                item.get("started_at") or item.get("created_at") or ""
            )[:10]
            == datetime.now().strftime("%Y-%m-%d")
            and not str(item.get("resumed_at") or "")
        )
        alerts = []
        if item.get("out_of_stock"):
            alerts.append("缺货")
        elif item.get("low_stock"):
            alerts.append("库存偏低")
        if item.get("expired"):
            alerts.append("已过期")
        elif item.get("expiring_soon"):
            alerts.append("即将过期")
        rows.append([
            csv_safe_cell(item.get("name", "")),
            csv_safe_cell(item.get("dose", "")),
            csv_safe_cell(item.get("frequency", "")),
            csv_safe_cell(item.get("profile", "")),
            "在用" if item.get("active") else "停用",
            csv_safe_cell(item.get("note", "")),
            str(int(item.get("today_count") or 0)),
            str(taken),
            csv_safe_cell(item.get("last_taken_at") or ""),
            str(expected) if expected and not skip_rate else "",
            str(adherence_rate(taken, expected))
            if expected and not skip_rate else "",
            "" if item.get("stock") is None else csv_number(item["stock"]),
            csv_safe_cell(item.get("stock_unit", "")),
            csv_number(item.get("low_stock_threshold") or 0),
            csv_safe_cell(item.get("expiry_date", "")),
            csv_safe_cell("、".join(alerts)),
            csv_safe_cell(item.get("started_at", "")),
            csv_safe_cell(item.get("stopped_at", "")),
            csv_safe_cell(item.get("stop_reason", "")),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "\ufeff" + buffer.getvalue()
    filename = f"medix-medications-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/medications/logs/export.csv")
async def export_medication_logs_csv(
    profile: Optional[str] = None,
    days: int = 0,
):
    """导出用药打卡记录 CSV（带 BOM），可按档案与最近天数筛选。"""
    import csv
    import io

    from memory import get_session_store

    days = max(0, min(int(days or 0), 3650))
    logs = await asyncio.to_thread(
        get_session_store().list_medication_logs,
        None,
        profile,
        100000,
        0,
        days,
    )
    rows = [[
        "药物名称", "剂量", "服用时间", "患者档案",
        "状态", "未服原因", "备注",
    ]]
    for item in logs:
        skipped = bool(item.get("skipped"))
        rows.append([
            csv_safe_cell(item.get("medication_name", "")),
            csv_safe_cell(item.get("medication_dose", "")),
            csv_safe_cell(item.get("taken_at", "")),
            csv_safe_cell(item.get("profile", "")),
            "未服" if skipped else "已服",
            csv_safe_cell(
                item.get("skip_reason_label", "") if skipped else ""
            ),
            csv_safe_cell(item.get("note", "")),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "\ufeff" + buffer.getvalue()
    filename = (
        f"medix-medication-logs-{datetime.now().strftime('%Y%m%d')}.csv"
    )

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/medications/import")
async def import_medications_csv(request: Request, file: UploadFile = File(...)):
    """从导出的 CSV 格式导入用药清单，重复记录自动跳过。"""
    import csv
    import io

    from memory import get_session_store

    if _request_content_length(request) > 5 * 1024 * 1024 + 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="CSV 文件为空")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV 编码无法识别")

    reader = csv.DictReader(io.StringIO(text))
    try:
        fieldnames = reader.fieldnames
    except csv.Error as e:
        logger.warning(f"CSV 表头解析失败: {e}")
        raise HTTPException(
            status_code=400, detail="CSV 格式错误，请检查表头。"
        )
    if not fieldnames:
        raise HTTPException(status_code=400, detail="CSV 缺少表头")

    field_alias = {
        "药物名称": "name",
        "名称": "name",
        "药名": "name",
        "剂量": "dose",
        "频次": "frequency",
        "频率": "frequency",
        "患者档案": "profile",
        "档案": "profile",
        "状态": "active",
        "备注": "note",
        "库存": "stock",
        "剩余库存": "stock",
        "库存单位": "stock_unit",
        "低库存阈值": "low_stock_threshold",
        "有效期": "expiry_date",
        "开始日期": "started_at",
        "开始用药": "started_at",
        "停药日期": "stopped_at",
        "停药原因": "stop_reason",
    }

    records = []
    invalid = 0
    try:
        csv_rows = list(reader)
    except csv.Error as e:
        logger.warning(f"CSV 解析失败: {e}")
        raise HTTPException(status_code=400, detail="CSV 格式错误，请检查文件内容。")

    for row in csv_rows:
        mapped = {}
        for key, value in row.items():
            if not key:
                continue
            name = key.strip()
            mapped[field_alias.get(name, name)] = csv_restore_cell(value).strip()

        name = mapped.get("name", "")
        if not name:
            invalid += 1
            continue
        active = mapped.get("active", "")
        records.append({
            "profile": mapped.get("profile", ""),
            "name": name,
            "dose": mapped.get("dose", ""),
            "frequency": mapped.get("frequency", ""),
            "note": mapped.get("note", ""),
            "active": csv_active_status(active),
            "stock": mapped.get("stock") or None,
            "stock_unit": mapped.get("stock_unit", ""),
            "low_stock_threshold": mapped.get("low_stock_threshold") or 0,
            "expiry_date": mapped.get("expiry_date", ""),
            "started_at": mapped.get("started_at", ""),
            "stopped_at": mapped.get("stopped_at", ""),
            "stop_reason": mapped.get("stop_reason", ""),
        })

    if not records:
        raise HTTPException(
            status_code=400,
            detail=f"没有可导入的用药记录（无效 {invalid} 行）",
        )

    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), {"medications": records}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    imported = int(result.get("medications", 0))
    store_invalid = int(result.get("invalid", 0))
    invalid += store_invalid
    await record_audit(
        "medication.import",
        detail=f"imported={imported} invalid={invalid}",
    )
    return {
        "ok": True,
        "imported": imported,
        "skipped": max(0, len(records) - imported - store_invalid),
        "invalid": invalid,
    }


def _evaluate_medication_safety(
    names: List[str],
    allergy_parts: List[str],
    context_age: str,
    context_sex: str,
    lab_rows: List[Dict[str, Any]],
    condition_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """根据已加载的数据计算单个成员的用药安全提示。"""
    from core.medication_safety import check_medication_safety
    from core.medication_lab_safety import check_medication_lab_safety
    from core.condition_drug_safety import check_condition_drug_safety

    # 与 family_overview 同口径把药名文本作为 question 传入：
    # 「正在使用的药物」里写的过敏陈述（对青霉素过敏）也要参与
    # 过敏检查，否则家庭总览与健康提示结论互相矛盾
    # （第一百零五轮 [12]）
    # 用「；」保留档案分句边界：家属分句（我爸对青霉素过敏）不能
    # 与本人分句合并而吞掉过敏陈述（第一百一十一轮 [11]）。
    # 年龄/性别影响患儿语义：成年档案的「我女儿…」不再当本人
    # （第一百一十一轮 [16]）
    drug_text = "；".join(names)
    # 家属用药分句（我爸吃布洛芬）不能算患者在用：与 question 通道
    # 同口径过滤后再进入上下文与化验/慢病通道
    # （第一百一十三轮 [10]）；纯过敏陈述同样剔除
    # （第一百一十二轮 [8]）
    patient_names = [
        filtered_name
        for name in names
        for filtered_name in [
            _patient_medication_text(
                str(name or ""),
                {"age": context_age, "sex": context_sex},
            ).strip()
        ]
        if filtered_name
    ]
    channel_names = [
        name for name in patient_names
        if _strip_allergy_statements(name).strip()
    ]
    safety = check_medication_safety(
        drug_text,
        {
            "medications": "；".join(channel_names),
            "allergies": "；".join(allergy_parts),
            "age": context_age,
            "sex": context_sex,
        },
    )
    # 化验/慢病通道使用过滤后的药名（家属分句与过敏陈述剔除）
    lab_alerts = check_medication_lab_safety(
        channel_names, lab_rows, {"age": context_age, "sex": context_sex}
    ).get("alerts") or []
    condition_alerts = check_condition_drug_safety(
        channel_names, condition_rows
    ).get("alerts") or []
    if lab_alerts or condition_alerts:
        # 化验与慢病提示在前，既有过敏/相互作用提示全部保留
        merged = (
            [
                {**alert, "source": "lab"}
                for alert in lab_alerts
            ]
            + [
                {**alert, "source": "condition"}
                for alert in condition_alerts
            ]
            + [
                {**alert, "source": "base"}
                for alert in (safety.get("alerts") or [])
            ]
        )
        # 第190轮 [12]：三类模块上限合计最多 18 条，不再截断到 15 条
        # 丢弃末尾基础相互作用/过敏告警；count 与 by_source 按全量统计，
        # 与家庭总览 medication_lab_safety 口径一致
        source_counts: Dict[str, int] = {}
        for alert in merged:
            source_key = str(alert.get("source") or "base")
            source_counts[source_key] = source_counts.get(source_key, 0) + 1
        safety = {
            "level": "warning",
            "alerts": merged,
            "count": len(merged),
            "by_source": source_counts,
        }
    return safety


#: 群标记停药片段：「华法林、阿司匹林，都停了」：作用于本段
#: 已枚举的全部药名（第一百零七轮 [13]）
_STOP_ALL_ANNOTATION_RE = re.compile(
    r"^(?:都|也|均|全都|都已|均已|也都|都已经?)\s*"
    r"(?:停用了|停用|停药|停服|停止了|停掉了|停了|不吃了|不再吃了|"
    r"不再服用了?|停止服用了?|停止使用了?)"
    # 时长尾缀：「，都停了两年」「，都已经停了两年」「，都停药很
    # 久了」同样作用于本句枚举（第一百零八轮 [14][16]）。只认远期
    # 时长：天/周级近期停药仍按在用处理，与 check_medication_safety
    # 的 _RECENT_STOP_* 口径一致（第一百零九轮 [13]）
    r"(?:\s*(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:多|半|来)?"
    r"(?:个月|月|年)(?:半|多|来)?"
    r"(?:\s*(?:左右|前后|以上|以内))?"
    r"|大半年|半年(?:多)?|好几年|好久|很久|多年|数月|几个月|"
    r"一段时间))?"
    r"(?:了)?$"
)
#: 纯停药标注片段：「华法林，已停用」的「已停用」不是独立药名
_STOP_ANNOTATION_ONLY_RE = re.compile(
    r"^(?:已停用|已停药|已停服|停用中|已停了|已停|停药中|"
    r"已停止使用|已停止|已停用中|停掉了|已停掉了|停止了|已停止了|"
    r"停了|停用了|停掉|"
    # 裸「不吃了/停止服用」与括号版同义（第一百零四轮 [17]）
    r"不吃了|不再吃了|停止服用|停止服用了|停止使用了|停止使用|"
    r"不再服用|不再服用了)$"
)
#: 括号形式的停药标注：「X（已停用）」
_STOP_ANNOTATION_INLINE_RE = re.compile(
    # 裸「停用/停药/停服」与英文 stopped/discontinued 同样是停药
    # 标注（第九十五轮 [18]）；裸「停了/不吃了」与括号内时长
    # （停了两个月/已停用两个月）同样让该药退出名单（第一百轮 [14][15]）
    r"[（(]\s*(?:已停用|已停药|已停服|停用中|已停了|已停止使用|"
    r"已停止|已停|停掉了|已停掉了|停止了|停药|停服|停用|停了|不吃了|"
    r"不再吃了|停止服用|不再服用|stopped|discontinued|stopping|"
    r"no longer (?:taking|on))了?"
    # 时长允许空白（「停用 2 个月」「停了 2 个月」）（第一百零一轮 [13]）；
    # 复合时长（半年多/两年半/两周半/两年左右）同样是停药标注
    # （第一百零三轮 [10][12]）
    r"\s*(?:[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*(?:多|半|来)?\s*"
    r"(?:天|日|周|星期|个月|月|年)(?:半|多|来)?"
    r"(?:\s*(?:左右|前后|以上|以内))?"
    r"(?:\s*零\s*[0-9一二三四五六七八九十]+\s*(?:天|日))?"
    r"|大半年|半年(?:\s*多)?|好几年|好久|很久)?"
    r"了?\s*[）)]",
    re.IGNORECASE,
)
#: 剂量/频次/时间等非药名片段（pop 前跳过）
_NON_DRUG_SEGMENT_RE = re.compile(
    r"^(?:"
    # 「3mg/日」「10毫升/次」：带斜杠的剂量/频次片段不是药名
    # （第一百二十一轮 [16]）
    r"[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?\s*"
    r"(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|"
    r"mg|毫克|克|g|单位|iu|颗|枚|贴|吸)\s*[／/]\s*(?:日|天|次)"
    # 「3片每日一次」「两粒每晚一次」：剂量与频次粘连同样
    # 不是药名（第一百二十三轮 [17]）
    r"|[0-9一二两三四五六七八九十半几]+\s*"
    r"(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|mg|毫克|克|g|单位|iu|"
    r"颗|枚|贴|吸)"
    r"\s*(?:每天|每日|一天|一日|每晚|每早|每周|隔日)"
    r"\s*(?:一次|两次|三次|一片|两片|半片|"
    r"[0-9一二两三四五六七八九十]+\s*(?:次|片|粒|颗))?"
    # 小数/分数剂量（0.5g/1／2片）与裸单位同样不是药名
    r"|[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?"
    r"(?:[／/][0-9]+)?\s*"
    r"(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|mg|毫克|克|g|单位|iu|"
    r"颗|枚|贴|吸)?"
    r"|(?:mg|毫克|g|克|ml|毫升|单位|iu)"
    r"|(?:每天|每日|一天|一日|每晚|每早|每周|隔日|qd|bid|tid|qn)"
    r"(?:一次|两次|三次|1次|2次|3次|一片|两片|半片|"
    r"[0-9一二两三四五六七八九十]+\s*(?:片|粒|颗))?"
    r"|(?:早上|上午|中午|下午|晚上|睡前|饭前|饭后|随餐|空腹)"
    # 相对时长（两个月前/半年前）与被空格拆开的裸剂型片段同样是
    # 非药名说明（阿司匹林 两个月前已停用/1 片已停用）
    # （第一百零二轮 [12]）
    # 相对复合时长（一年多前/两年半前/三个月左右前）同样是非药名
    # 片段（第一百零四轮 [12][16]）
    r"|[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*(?:多|半|来)?\s*"
    r"(?:天|日|周|星期|个月|月|年)(?:半|多|来)?"
    r"(?:\s*(?:左右|前后|以上|以内))?"
    r"(?:\s*零\s*[0-9一二三四五六七八九十]+\s*(?:天|日))?"
    r"\s*(?:前|后|以前|以后|左右)"
    r"|(?:半年|大半年|好几年|好久|很久|数月|几个月|一段时间)"
    r"(?:多)?(?:前|以前)?"
    r"|(?:个月|月|天|日|周|星期|年)(?:前|后|以前|以后|左右)"
    r"|(?:片|粒|丸|袋|包|支|瓶|滴|颗|枚|贴|吸)"
    r"|[0-9]{4}\s*年(?:[0-9一二]{1,2}\s*月)?"
    r")$",
    re.IGNORECASE,
)
#: 停药标注后的时长/日期说明（已停药两个月/已停用（2025年10月））：
#: 余下内容是时长时才剔除前一条药名；余下是药名（已停用阿司匹林）
#: 说明该药已停用，同样剔除但不能 pop 上一条在用药物（第九十四轮）
_STOP_REMAINDER_TIME_RE = re.compile(
    r"^(?:[（(]?\s*(?:"
    # 快一年/将近半年/约两年/好几年/至今 等修饰时长同样是停药
    # 说明（第九十五轮 [11][15]）。整段必须全是时长/日期：否则
    # 「两个月的阿司匹林」会被误当纯时长而 pop 掉前一条在用药物
    # （第一百零二轮 [11]）。复合时长（两年半/半年多/两周半/
    # 两年左右/两个月零五天）与尾随括号日期同样是纯时长
    # （第一百零三轮 [10][12]）
    r"(?:快|将近|差不多|大约|约|大概|近|超过|满|已有?|有)?\s*"
    r"(?:[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*(?:多|半|来)?\s*"
    r"(?:天|日|周|星期|个月|月|年)(?:半|多|来)?"
    r"(?:\s*(?:左右|前后|以上|以内))?"
    r"(?:\s*零\s*[0-9一二三四五六七八九十]+\s*(?:天|日))?"
    r"|半年(?:\s*多)?|大半年|多年|好几年|好久|数月|几个月|一段时间|很久|"
    r"好些?天|几天)"
    r"|[0-9]{4}\s*年(?:\s*[0-9一二三四五六七八九十]{1,2}\s*月)?"
    r"(?:\s*[0-9一二三四五六七八九十]{1,2}\s*日)?"
    r"|至今|到现在"
    r")\s*"
    r"(?:[（(]\s*[0-9]{4}\s*年"
    r"(?:\s*[0-9一二三四五六七八九十]{1,2}\s*月)?"
    r"(?:\s*[0-9一二三四五六七八九十]{1,2}\s*(?:日|号))?\s*[）)])?"
    r"[）)]?\s*(?:了)?$)"
)


#: 停药标注里的近期时长（天/周级）：抗凝作用仍在，按当前用药处理
_STOP_RECENT_DURATION_RE = re.compile(
    # 只认 ≤14 天、≤2 周：更久按已停药处理（第一百二十二轮 [16]）
    r"(?:(?<![零半0-9一二三四五六七八九十])"
    r"(?:[1-9]|1[0-4]|[一二两三四五六七八九]|十[一二三四]?|十\s*来)"
    r"\s*(?:个)?\s*(?:天|日)"
    r"|几天|几日|几周|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:1|一)\s*(?:个)?\s*(?:周|星期|礼拜)(?:半)?"
    r"|半\s*(?:个)?\s*(?:周|星期|礼拜)"
    # 时间点写法与 core _RECENT_STOP_* 对齐（第一百一十六轮 [11][14]）
    r"|今天|今早|今晨|昨天|昨晚|昨夜|前天|前晚|"
    r"上周|上星期|上周末|上礼拜|最近|近来|近期|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半)|"
    r"(?<![零半0-9一二三四五六七八九十])"
    r"(?:[1-9]|1[0-4]|[一二两三四五六七八九]|十[一二三四]?|十\s*来)"
    r"\s*(?:天|日)前"
    r"|(?<![0-9一二两三四五六七八九十])"
    r"(?:1|2|一|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)前)"
)
#: 停药标注里的远期时长（月/年级）：药物已停用，退出检查名单
_STOP_LONG_DURATION_RE = re.compile(
    r"(?:个月|月|年|半年|大半年|好几年|好久|很久|多年|数月)"
)


def _stop_annotation_is_recent(value: str) -> bool:
    """停药标注是否只是天/周级近期停药（仍按当前用药处理）。

    与 check_medication_safety 的 _RECENT_STOP_* 口径一致：停药
    1–2 周内仍可能有抗凝作用，不能因为「停了三天」把药名剔出
    家庭总览/健康提示的用药安全通道（第一百零九轮 [13]、
    第一百一十五轮 [9]）。
    """
    sample = str(value or "")
    return (
        _STOP_RECENT_DURATION_RE.search(sample) is not None
        and _STOP_LONG_DURATION_RE.search(sample) is None
    )


def _pop_last_medication_name(names: List[str]) -> None:
    """移除最近一个药名片段（跳过剂量/频次/时间等非药名说明）。"""
    while names:
        last = str(names.pop()).strip()
        if last and not _NON_DRUG_SEGMENT_RE.match(last):
            return


def _context_medication_names(context: Any) -> List[str]:
    """从档案补充信息的「正在使用的药物」提取可检查的药名片段。

    档案文本里的停药标注（「X，已停用」「X（已停用）」「已停用的X」）
    必须让被标注的药退出检查名单：否则已停药物仍参与碱基/化验/
    合并症安全通道，家庭总览与健康提示会误报（第九十二轮 [14]）。
    标注与药名之间可能隔着剂量/频次片段、同一片段里也可能还有
    其它在用药物，不能整段丢弃（第九十三轮 [3][11][15]）。
    """
    from core.context import medication_context_text

    text = medication_context_text(context)
    if not text:
        return []
    names: List[str] = []
    # 「3mg/日」「10毫升/次」的剂量/频次斜杠不是分隔符：先保护
    # 为全角，避免停药标注与药名被切到不同片段
    # （第一百二十一轮 [16]）
    text = re.sub(
        r"(?<=[0-9A-Za-z毫克毫升克片粒丸袋包支瓶滴])"
        r"[ \t]*/[ \t]*(?=(?:日|天|次))",
        "／",
        text,
    )
    # 分数剂量（1/2片、3/4粒）不是药名分隔：先整体保护再切分
    text = re.sub(r"(?<=[0-9])\s*/\s*(?=[0-9])", "／", text)

    def _rewrite_drug_switch(match: "re.Match[str]") -> str:
        source, target = match.group(1), match.group(2)
        # 只认两侧都像药名的换药；「把华法林改为5mg」「改为饭后吃」
        # 「换成原来的药」是剂量/服法/同药复述，保持原样
        if not (
            re.fullmatch(r"[一-龥A-Za-z][一-龥A-Za-z0-9\-]{0,15}", source)
            and re.fullmatch(
                r"[一-龥A-Za-z][一-龥A-Za-z0-9\-]{0,15}", target
            )
        ):
            return match.group(0)
        if source == target:
            return match.group(0)
        if not _switch_target_is_known_drug(target):
            # 目标是剂量/服法/剂型描述（吃半片/隔天一次/肠溶片）：
            # 仍在服用，不能改写为已停用（第一百一十轮 [1][7][11]）
            return match.group(0)
        return f"，已停用{source}，改用{target}"

    # 「两年前把华法林改为氯吡格雷」：源药已停用（第一百零九轮 [16]）
    text = re.sub(
        r"(?:把|将)\s*([^\s，。；、]{2,16}?)\s*"
        r"(?:改为|改成|换成|换为|换成了|改成了)\s*"
        r"([^\s，。；、]{1,16})",
        _rewrite_drug_switch,
        text,
    )
    # 「已停用阿司匹林、氯吡格雷」的顿号并列共享停药动词：
    # 展开为「已停用阿司匹林，已停用氯吡格雷」再切分，否则
    # 后一个药被当成在用药物（第一百零五轮 [14]）；余文含
    # 换药/继续用药语序时不展开（停用A后吃B、C）
    def _expand_shared_stop(match: "re.Match[str]") -> str:
        verb, segment = match.group(1), match.group(2)
        if "、" not in segment:
            return match.group(0)
        # 共享停药动词必须是本段开头（或紧跟分隔符）：括号内标注
        # 「阿司匹林（已停用）、二甲双胍」与「已停用两个月、布洛芬」
        # 的顿号不是共享停药的并列
        if match.start() > 0 and (
            text[match.start() - 1] not in "；;，,。！？"
            and text[match.start() - 1] != chr(10)
        ):
            return match.group(0)
        first_item = segment.split("、")[0].strip()
        if _STOP_REMAINDER_TIME_RE.match(first_item):
            # 「，已停用两个月、布洛芬」：时长余文说明布洛芬不是共享
            # 停药的并列（round98/99 契约、第一百零七轮 [12]）
            return match.group(0)
        if re.search(
            r"(?:后(?:服用|吃|服|用|加用|改用|换用)|改用|换用|"
            r"换成|改吃|换吃|继续|现在|目前|一直|长期|"
            # 「华法林每天吃、阿司匹林停了」里前一项带服药频率，
            # 是在用药而非共享停药（第一百零八轮 [4]）；每晚/隔天/
            # 一天三次 等频次表达同口径（第一百一十轮 [12]）
            r"每天|每日|天天|每晚|每早|睡前|早上|晚上|下午|"
            r"饭前|饭后|随餐|空腹|一天|一日|隔日|隔天|按时|规律|"
            r"照常|常规|持续|常年|"
            # 「A、B还在吃/仍在服用」说明 B 仍在用：不能把停药
            # 动词分发到 B（第一百零六轮 [4][14]）
            r"还在|仍在|仍吃|仍用|仍服|没停|未停|尚未|不能停|照旧)",
            segment,
        ):
            return match.group(0)
        return verb + segment.replace("、", "，" + verb)

    text = re.sub(
        r"(已停用|已停药|已停服|已停止使用|已停止了|已停止|已停|"
        r"停掉了|停止了|停止服用了|停止服用|停止使用|停用中|停用|"
        r"停药|停服|停了)"
        r"([^；;，,。！？/\n]+)",
        _expand_shared_stop,
        text,
    )
    # 后缀共享停药：「阿司匹林、布洛芬都停了」「A、B已经停用」：
    # 把停药词分发到每个顿号项，否则前一个药仍留在在用名单
    # （第一百零六轮 [11]）
    def _expand_shared_stop_suffix(match: "re.Match[str]") -> str:
        items = match.group(1)
        verb = match.group(2)
        if "、" not in items:
            return match.group(0)
        if match.start() > 0 and (
            text[match.start() - 1] not in "；;，,。！？"
            and text[match.start() - 1] != chr(10)
        ):
            return match.group(0)
        if re.search(
            # 「华法林每天吃、阿司匹林停了」：日常服药频率说明前一
            # 项仍在用，不能共享停药（第一百零八轮 [4]）
            r"(?:每天|每日|天天|每晚|每早|睡前|早上|晚上|下午|"
            r"饭前|饭后|随餐|空腹|一天|一日|隔日|隔天|按时|规律|"
            r"照常|常规|持续|常年|"
            r"还在|仍在|仍吃|仍用|仍服|没停|未停|尚未|不能停|照旧|"
            r"停用|停药|停了|停服|停止服用|前|以来|"
            # 「阿司匹林 1 片已停用」是单药+剂量+停药，不是顿号
            # 并列共享停药（round97/102 契约）
            r"[0-9]|片|粒|丸|袋|包|滴|mg|毫克)",
            items,
        ):
            return match.group(0)
        stripped_items = items.rstrip()
        if stripped_items.endswith(("、", "，", ",", "（", "(")):
            # 停药动词挂在最后一项自己的标注上（「A、停了两个月的B」
            # 「A、B（停用两个月）」），不是并列共享停药
            # （round101/102/103/104 契约）
            return match.group(0)
        tail_after = text[match.end(): match.end() + 30]
        tail_lead = tail_after.lstrip(" \t")[:1]
        if tail_lead and tail_lead not in "；;，,。！？/\n":
            # 动词后直接跟时长：只有群标记（都/也/均/均已/都已/也都）
            # 才把停药分发到全部并列项；「A、B停用半年多」只停最后
            # 一项（round103 契约），保留「都停了两年」共享
            # （第一百零七轮 [17]）
            marker = match.group(0)[
                len(items): len(match.group(0)) - len(verb)
            ].strip()
            if not (
                "都" in marker or "均" in marker
                or marker in ("也", "也已", "也已经")
            ):
                return match.group(0)
        if re.search(
            r"(?:还在|仍在|又在|现在又|继续吃|继续服用|仍吃)", tail_after
        ):
            # 「都停了两年但现在又在吃」：共享停药被续用覆盖，
            # 不能把列表项按已停用抹掉（第一百零七轮 [17]）
            return match.group(0)
        return "，".join(
            item.strip() + verb
            for item in items.split("、")
            if item.strip()
        )

    text = re.sub(
        r"([^；;，,。！？/\n]+?)(?:都|也|均|全都|已经?|早已|已都)*\s*"
        r"(停用了|停用|停药|停服|停止服用了|停止服用|停止了|停掉了|"
        r"停了|不吃了|不再吃了|不再服用了|不再服用)"
        r"(?=\s*(?:[0-9一二两三四五六七八九十半几]+(?:个)?\s*"
        # 只把远期时长当作共享停药的时距（第一百零九轮 [13]）
        r"(?:多|半|来)?\s*(?:个月|月|年)"
        r"|[；;，,。！？/\n]|$))",
        _expand_shared_stop_suffix,
        text,
    )
    tokens = re.split(r"([；;，,、。！？/\n]+)", text)
    clause_names_start = 0
    prev_clause_start = 0
    for token in tokens:
        if token and re.fullmatch(r"[；;，,、。！？/\n]+", token):
            if any(ch in token for ch in "。；;！？\n"):
                # 强分句边界：群标记停药只作用于本句枚举的药名，
                # 前面句子/另一个键里仍在用的药物不能被一起清掉
                # （第一百零八轮 [12]）
                prev_clause_start = clause_names_start
                clause_names_start = len(names)
            continue
        part = token.strip()
        if not part:
            continue
        if _STOP_ALL_ANNOTATION_RE.match(part):
            # 「华法林、阿司匹林，都停了」：群标记作用于本句已枚举
            # 的全部药名，不能只 pop 最后一条（第一百零七轮 [13]）；
            # 只删除本句起点之后加入的药名（第一百零八轮 [12]）。
            # 句号把枚举与「都停了」隔开时本句没有药名，标记指向前
            # 一句的枚举（第一百零九轮 [11]）
            stop_start = clause_names_start
            if stop_start == len(names) and names:
                stop_start = prev_clause_start
            del names[stop_start:]
            continue
        if _STOP_ANNOTATION_ONLY_RE.match(part):
            # 紧跟药名的纯停药标注：剔除最近的药名（跳过剂量片段）
            _pop_last_medication_name(names)
            continue
        inline = _STOP_ANNOTATION_INLINE_RE.search(part)
        if inline is not None:
            # 「阿司匹林（已停用）华法林」：只剔除被标注的药名，
            # 同一片段里的其它在用药名继续进入检查名单
            head_text = part[: inline.start()]
            tail_text = part[inline.end():]
            head_pieces = [
                piece.strip()
                for piece in re.split(r"[\s和与及]+", head_text)
                if piece.strip()
            ]
            # 药名与标注之间可能隔着剂量/频次（阿司匹林 100mg
            # （已停用））：先从尾部跳过非药名片段，再剔除被标注
            # 的药名，不能把 100mg 当成被停药物留下药名
            # （第九十四轮 [11][13]）
            while head_pieces and _NON_DRUG_SEGMENT_RE.match(
                head_pieces[-1]
            ):
                head_pieces.pop()
            # 「华法林（停用三天）」是天/周级近期停药：保留药名，
            # 与聊天预检同口径（第一百一十六轮 [11]）
            inline_recent = _stop_annotation_is_recent(
                inline.group(0)
            )
            if head_pieces and not inline_recent:
                head_pieces.pop()
            keep_pieces = head_pieces
            keep_pieces += [
                piece.strip()
                for piece in re.split(r"[\s和与及]+", tail_text)
                if piece.strip()
            ]
            for piece in keep_pieces:
                piece = piece.strip()
                if not piece or _STOP_ANNOTATION_ONLY_RE.match(piece):
                    continue
                if _NON_DRUG_SEGMENT_RE.match(piece):
                    # 剂量/频次片段不是药名，不能进入检查名单
                    continue
                if piece not in names:
                    names.append(piece)
            continue
        prefix_match = re.match(
            r"^(?:已停用|已停药|已停服|已停止使用|已停止了|已停止|"
            r"停止服用了|停止服用|停止使用|已停|停用中|停药|停服|停用|"
            r"停了|停掉|停掉了|停止了)(.*)$",
            part,
        )
        if prefix_match:
            remainder = prefix_match.group(1).strip()
            if remainder.startswith("的"):
                # 「已停用的阿司匹林」：定语形式，整段为停药标注
                continue
            switch = re.search(
                r"(?:改用|换用|换成|改吃|换吃|换服|改为|"
                r"现在在?(?:吃|用|服用)|目前在?(?:吃|用|服用)|"
                # 「停用X后吃Y」是最常见的换药语序（第一百零四轮 [11]）；
                # 「后继续/一直/长期/开始服用」同样是换药
                # （第一百零五轮 [11]）
                r"后(?:又|仍|继续|一直|长期|开始|恢复|坚持)?"
                r"(?:服用|加用|改用|换用|换吃|改吃|吃|服|用)(?:了)?)",
                remainder,
            )
            if switch is not None:
                # 「已停用阿司匹林改用氯吡格雷」：被停药退出名单，
                # 换用后的药继续解析，不能整段丢弃（第九十五轮 [5]）
                switched = remainder[switch.end():].strip(" ，,、")
                if (
                    switched
                    # 「停药后的复查」不是换用药名
                    and not switched.startswith("的")
                    and not _STOP_ANNOTATION_ONLY_RE.match(switched)
                    and not _NON_DRUG_SEGMENT_RE.match(switched)
                    and switched not in names
                ):
                    names.append(switched)
                continue
            # 语气词后的余文可能是药名（停用了阿司匹林）：不能按
            # 纯标注剔除前一条在用药物（第九十七轮 [5]）
            annotation_tail = remainder.lstrip("了啦啊呀").strip()
            if (
                not annotation_tail
                or (
                    _STOP_REMAINDER_TIME_RE.match(annotation_tail)
                    and not _stop_annotation_is_recent(annotation_tail)
                )
            ):
                # 「已停药两个月/（2025年10月）」：远期停药标注带时长，
                # 剔除前一条药名（pop 会跳过剂量/频次片段）；天/周级
                # 近期停药仍按当前用药处理（第一百一十五轮 [9]）
                _pop_last_medication_name(names)
            # 余下内容本身是药名（已停用阿司匹林）：该药已停用，
            # 既不能 pop 上一条在用药物，也不能把它加入检查名单
            # （第九十四轮 [5][13]）
            continue
        suffix_stop = re.search(
            # 「已停用两个月」「停了」「停用了」同样是后缀停药标注
            # （第九十八轮 [12]）；「停掉了/停止了」与尾部「了」
            # （停了两个月了）同样是停药标注（第九十九轮 [11]）
            r"(?:已停用|已停药|已停服|停药|停用|停服|停了|停掉了|"
            r"停用了|停止了|停掉|已停|已停掉了|已停止了|"
            # 「半年前停的」：停的（时间/时候/日子/那天/话 除外）
            r"停的(?!时间|时候|日子|那天|话))"
            # 时长允许空白（「阿司匹林停用 2 个月」）（第一百零一轮 [13]）；
            # 复合时长与尾随括号日期同样让该药退出名单
            # （第一百零三轮 [10][12]）
            r"(?:\s*[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*(?:多|半|来)?\s*"
            r"(?:天|日|周|星期|个月|月|年)(?:半|多|来)?"
            r"(?:\s*(?:左右|前后|以上|以内))?"
            r"(?:\s*零\s*[0-9一二三四五六七八九十]+\s*(?:天|日))?"
            r"|大半年|半年(?:\s*多)?|好几年|好久|很久)?"
            r"(?:[（(]\s*[0-9]{4}\s*年"
            r"(?:\s*[0-9一二三四五六七八九十]{1,2}\s*月)?"
            r"(?:\s*[0-9一二三四五六七八九十]{1,2}\s*(?:日|号))?\s*[）)])?"
            r"了?$",
            part,
        )
        if suffix_stop is not None:
            # 「阿司匹林已停用」：后缀标注同样让该药退出名单；
            # 同段头部其它药名（华法林 阿司匹林已停用）继续解析
            # （第九十六轮 [16]）
            head = part[: suffix_stop.start()].strip(" ，,、")
            head_original = head
            # 停药修饰词/时间词不是药名（「已经停了两个月」「去年就
            # 停了」）：先剥离再判断头部是否还有真实药名
            # （第一百一十五轮 [14]）
            head = re.sub(
                r"(?:(?:已经|早就|早已|现已|目前|当前|就|才|刚|刚刚|"
                r"之前|去年|前年|今年|上个月|上月|上周|上星期|上周末|上礼拜|"
                r"底|初)\s*)+$",
                "",
                head,
            ).strip(" ，,、")
            stop_span_text = head_original + " " + part[
                suffix_stop.start():
            ]
            group_marker = re.search(
                r"(?:都|也|均|全都|均已|都已|也都)", head_original
            ) is not None
            recent_stop = (
                _stop_annotation_is_recent(stop_span_text)
                and not group_marker
            )
            head_pieces = [
                piece.strip()
                for piece in re.split(r"[\s和与及]+", head)
                if piece.strip()
            ]
            # 药名与标注之间可能隔着剂量/频次（阿司匹林 100mg 已停用）：
            # 先跳过非药名片段再剔除被标注的药名（第九十七轮 [12]）
            while head_pieces and _NON_DRUG_SEGMENT_RE.match(
                head_pieces[-1]
            ):
                head_pieces.pop()
            # 「氯吡格雷尚未停用/华法林没有停用」：否定式停药标注
            # 说明仍在用药，不能按已停用剔除（第一百零六轮 [4]）
            negated_stop = re.search(
                r"(?:尚未|暂未|还未|还没有|还没|没有|未|没|不)$", head
            ) is not None
            if head_pieces and not negated_stop and not recent_stop:
                head_pieces.pop()
            elif (
                not head_pieces
                and head_original
                and not negated_stop
                and not recent_stop
            ):
                # 头部只剩相对时长或停药修饰词（「布洛芬，两个月前
                # 停了」「华法林，已经停了两个月」）：这是前一个片段
                # 的停药标注，剔除最近药名；天/周级近期停药保留药名
                # （第一百一十四轮 [9]、第一百一十五轮 [9][14]）
                _pop_last_medication_name(names)
            elif negated_stop:
                head_pieces = [
                    re.sub(
                        r"(?:尚未|暂未|还未|还没有|还没|没有|未|没|不)$",
                        "", piece,
                    ).strip()
                    for piece in head_pieces
                ]
                head_pieces = [piece for piece in head_pieces if piece]
            for piece in head_pieces:
                if not piece or _STOP_ANNOTATION_ONLY_RE.match(piece):
                    continue
                if _NON_DRUG_SEGMENT_RE.match(piece):
                    continue
                if piece not in names:
                    names.append(piece)
            continue
        if part not in names:
            names.append(part)
    return names[:50]


async def _medication_safety_for_profile(
    store: Any, profile: str
) -> Dict[str, Any]:
    """按当前档案的在用药物与过敏史检查新增/修改后的用药安全。"""
    active = await asyncio.to_thread(
        store.list_medications, profile, True, 1000
    )
    names = [
        str(item.get("name") or "").strip()
        for item in active
        if item.get("name")
    ]
    allergies = await asyncio.to_thread(
        store.list_allergies, profile, True, None, "", 1000
    )
    allergy_parts = []
    for item in allergies:
        substance = str(item.get("substance") or "").strip()
        if substance:
            allergy_parts.append(substance)
    profiles = await asyncio.to_thread(store.list_profiles)
    profile_key = _normalized_profile_key(profile)
    context_age = ""
    context_sex = ""
    for saved in profiles:
        if saved.get("name") == profile_key:
            saved_context = saved.get("context") or {}
            context_allergies = str(
                saved_context.get("allergies") or ""
            ).strip()
            if context_allergies:
                allergy_parts.append(context_allergies)
            context_age = str(saved_context.get("age") or "")
            context_sex = str(saved_context.get("sex") or "")
            for name in _context_medication_names(saved_context):
                if name not in names:
                    names.append(name)
            break
    lab_rows = []
    if names:
        # 第191轮 [18]：180 天新鲜期含 age==180 边界日，多取一天
        lab_rows = await asyncio.to_thread(
            store.list_lab_results, profile, None, None, 181, 100000, 0
        )
    condition_rows: List[Dict[str, Any]] = []
    if names:
        condition_rows = await asyncio.to_thread(
            store.list_conditions, profile, True, None, 1000
        )
    return _evaluate_medication_safety(
        names, allergy_parts, context_age, context_sex,
        lab_rows, condition_rows,
    )


async def _family_medication_safety(store: Any) -> Optional[Dict[str, Any]]:
    """一次性加载全部成员数据，再按档案分组计算用药安全提示。"""
    active = await asyncio.to_thread(
        store.list_medications, None, True, 100000
    )
    allergies = await asyncio.to_thread(
        store.list_allergies, None, True, None, "", 100000
    )
    saved_profiles = await asyncio.to_thread(store.list_profiles)
    used_names = await asyncio.to_thread(store.list_used_profile_names)

    candidates = {
        _normalized_profile_key(item.get("name") or "")
        for item in saved_profiles
        if item.get("name")
    }
    candidates.update(
        _normalized_profile_key(name) for name in used_names if name
    )
    candidates.update(
        _normalized_profile_key(item.get("profile") or "")
        for item in active
    )
    candidates.update(
        _normalized_profile_key(item.get("profile") or "")
        for item in allergies
    )
    candidates.add("")

    meds_by: Dict[str, List[Dict[str, Any]]] = {}
    for item in active:
        meds_by.setdefault(
            _normalized_profile_key(item.get("profile") or ""), []
        ).append(item)
    allergies_by: Dict[str, List[Dict[str, Any]]] = {}
    for item in allergies:
        allergies_by.setdefault(
            _normalized_profile_key(item.get("profile") or ""), []
        ).append(item)
    contexts = {
        _normalized_profile_key(item.get("name") or ""): (
            item.get("context") or {}
        )
        for item in saved_profiles
        if item.get("name")
    }

    lab_rows: List[Dict[str, Any]] = []
    condition_rows: List[Dict[str, Any]] = []
    has_context_medications = any(
        _context_medication_names(context)
        for context in contexts.values()
    )
    if active or has_context_medications:
        # 第191轮 [18]：180 天新鲜期含 age==180 边界日，多取一天
        lab_rows = await asyncio.to_thread(
            store.list_lab_results, None, None, None, 181, 100000, 0
        )
        condition_rows = await asyncio.to_thread(
            store.list_conditions, None, True, None, 100000
        )
    labs_by: Dict[str, List[Dict[str, Any]]] = {}
    for item in lab_rows:
        labs_by.setdefault(
            _normalized_profile_key(item.get("profile") or ""), []
        ).append(item)
    conditions_by: Dict[str, List[Dict[str, Any]]] = {}
    for item in condition_rows:
        conditions_by.setdefault(
            _normalized_profile_key(item.get("profile") or ""), []
        ).append(item)

    family_alerts: List[Dict[str, Any]] = []
    for name in sorted(candidates):
        context = contexts.get(name) or {}
        allergy_parts = [
            str(item.get("substance") or "").strip()
            for item in allergies_by.get(name, [])
            if item.get("substance")
        ]
        context_allergies = str(
            context.get("allergies") or ""
        ).strip()
        if context_allergies:
            allergy_parts.append(context_allergies)
        names = [
            str(item.get("name") or "").strip()
            for item in meds_by.get(name, [])
            if item.get("name")
        ]
        for medication_name in _context_medication_names(context):
            if medication_name not in names:
                names.append(medication_name)
        member_safety = _evaluate_medication_safety(
            names,
            allergy_parts,
            str(context.get("age") or ""),
            str(context.get("sex") or ""),
            labs_by.get(name, []),
            conditions_by.get(name, []),
        )
        # info 级告警（如头孢类与酒精）同样属于需要用户核对的
        # 用药安全提示，不能因为级别被静默丢弃（第七十九轮）
        member_alerts = member_safety.get("alerts") or []
        if not member_alerts:
            continue
        for alert in member_alerts:
            family_alerts.append({
                **alert,
                "title": (
                    f"{name or '未指定档案'}："
                    f"{alert.get('title') or ''}"
                )[:160],
            })
    if not family_alerts:
        return None
    by_source: Dict[str, int] = {}
    for alert in family_alerts:
        source_key = str(alert.get("source") or "base")
        by_source[source_key] = by_source.get(source_key, 0) + 1
    overall_level = "warning" if any(
        str(alert.get("severity") or "warning") != "info"
        for alert in family_alerts
    ) else "info"
    return {
        "level": overall_level,
        "alerts": family_alerts[:5],
        # 展示只截前 5 条，但总数与来源计数必须是全部成员的告警
        "count": len(family_alerts),
        "by_source": by_source,
    }


@app.post("/api/medications")
async def add_medication(request: MedicationRequest):
    """新增一条用药记录。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(
        store.add_medication,
        request.profile,
        request.name,
        request.dose,
        request.frequency,
        request.note,
        request.active,
        request.stock,
        request.stock_unit,
        request.low_stock_threshold,
        request.expiry_date,
        request.started_at,
        request.stopped_at,
        request.stop_reason,
    )
    if item is None:
        raise HTTPException(
            status_code=400, detail="药物名称、库存或有效期不正确"
        )
    await record_audit(
        "medication.create", str(item["id"])
    )
    safety = await _medication_safety_for_profile(
        store, item.get("profile") or ""
    )
    return {"ok": True, "medication": item, "safety": safety}


@app.patch("/api/medications/{medication_id}")
async def update_medication(
    medication_id: SafeIntPath, request: MedicationUpdateRequest
):
    """部分更新一条用药记录；未提供的字段保持原值。"""
    from memory import get_session_store

    store = get_session_store()
    existing = await asyncio.to_thread(store.get_medication, medication_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="记录不存在")

    # 只把请求实际给出的字段交给存储层，未给出的字段在事务内沿用当前值，
    # 避免锁外快照覆盖其它设备刚提交的修改；库存相关字段允许显式置空
    fields = _patch_payload(
        request,
        nullable=("stock", "stock_unit", "low_stock_threshold", "expiry_date"),
    )
    item = await asyncio.to_thread(
        store.update_medication, medication_id, **fields
    )
    if item is None:
        if await asyncio.to_thread(
            store.get_medication, medication_id
        ) is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        raise HTTPException(
            status_code=400,
            detail="用药内容不正确，请检查剂量、日期等字段",
        )
    await record_audit(
        "medication.update", str(item["id"])
    )
    safety = await _medication_safety_for_profile(
        store, item.get("profile") or ""
    )
    return {"ok": True, "medication": item, "safety": safety}


@app.delete("/api/medications/{medication_id}")
async def delete_medication(medication_id: SafeIntPath):
    """删除一条用药记录。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_medication, medication_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(store.delete_medication, medication_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await asyncio.to_thread(
        store.redact_audit_targets,
        [
            "medication.create", "medication.update", "medication.delete",
            "medication.log", "medication.log_delete", "medication.skip",
        ],
        f"{item['id']}·",
        str(item["id"]),
    )
    await record_audit(
        "medication.delete", str(item["id"])
    )
    return {"ok": True, "id": medication_id}


@app.get("/api/medications/skip-reasons")
async def list_medication_skip_reasons():
    """未服原因选项（键与中文名）。"""
    from memory.session_store import MEDICATION_SKIP_REASONS

    return {
        "reasons": [
            {"key": key, "label": label}
            for key, label in MEDICATION_SKIP_REASONS.items()
        ]
    }


@app.get("/api/medications/{medication_id}/logs")
async def list_medication_logs(
    medication_id: SafeIntPath,
    limit: int = 100,
    offset: int = 0,
    days: int = 0,
):
    """某个药物的到药记录（按服用时间倒序）。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_medication, medication_id)
    if item is None:
        raise HTTPException(status_code=404, detail="药物不存在")
    limit = max(1, min(int(limit or 100), 1000))
    offset = _bounded_offset(offset)
    days = max(0, min(int(days or 0), 3650))
    logs = await asyncio.to_thread(
        store.list_medication_logs,
        medication_id,
        None,
        limit,
        offset,
        days,
    )
    return {"logs": logs}


@app.get("/api/medications/{medication_id}/history")
async def list_medication_history(
    medication_id: SafeIntPath, limit: int = 100
):
    """某个药物的变更历史（创建、剂量/频次调整、启停等，按时间倒序）。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_medication, medication_id)
    if item is None:
        raise HTTPException(status_code=404, detail="药物不存在")
    limit = max(1, min(int(limit or 100), 100000))
    history = await asyncio.to_thread(
        store.list_medication_history, medication_id, limit
    )
    return {"medication_id": medication_id, "history": history}


@app.post("/api/medications/{medication_id}/logs")
async def add_medication_log(
    medication_id: SafeIntPath,
    request: MedicationLogRequest,
):
    """记录一次用药（打卡）。"""
    from memory import get_session_store

    store = get_session_store()
    medication = await asyncio.to_thread(
        store.get_medication, medication_id
    )
    if medication is None:
        raise HTTPException(status_code=404, detail="药物不存在")
    log = await asyncio.to_thread(
        store.add_medication_log,
        medication_id,
        request.taken_at,
        request.note,
    )
    if log is None:
        raise HTTPException(
            status_code=400, detail="服用时间或备注不正确"
        )
    await record_audit(
        "medication.log",
        f"{log['medication_id']}·{log['taken_at']}",
    )
    return {"ok": True, "log": log}


@app.post("/api/medications/{medication_id}/skip")
async def skip_medication(
    medication_id: SafeIntPath,
    request: MedicationSkipRequest,
):
    """记录一次未服及原因；不计入已服次数，也不扣减库存。"""
    from memory import get_session_store

    store = get_session_store()
    medication = await asyncio.to_thread(
        store.get_medication, medication_id
    )
    if medication is None:
        raise HTTPException(status_code=404, detail="药物不存在")
    log = await asyncio.to_thread(
        store.add_medication_log,
        medication_id,
        request.skipped_at,
        request.note,
        True,
        request.reason,
    )
    if log is None:
        raise HTTPException(
            status_code=400, detail="未服时间或原因不正确"
        )
    await record_audit(
        "medication.skip",
        f"{log['medication_id']}·{log['taken_at']}·{log['skip_reason']}",
    )
    return {"ok": True, "log": log}


@app.post("/api/medications/{medication_id}/reminder")
async def create_medication_alert_reminder(
    medication_id: SafeIntPath, kind: str = "stock"
):
    """为低库存或临期药物创建一次性提醒；已有未完成提醒时直接返回。"""
    from memory import get_session_store

    kind = str(kind or "").strip().lower()
    if kind not in {"stock", "expiry"}:
        raise HTTPException(status_code=400, detail="不支持的提醒类型")
    store = get_session_store()
    item = await asyncio.to_thread(store.get_medication, medication_id)
    if item is None:
        raise HTTPException(status_code=404, detail="药物不存在")

    today = datetime.now().date()
    if kind == "stock":
        if item.get("stock") is None:
            raise HTTPException(status_code=400, detail="该药物未登记库存")
        title = f"补货：{item.get('name') or '药物'}"[:120]
        due_at = today.strftime("%Y-%m-%d")
        note = "库存偏低，请及时补货"
    else:
        expiry = str(item.get("expiry_date") or "")[:10]
        if not expiry:
            raise HTTPException(status_code=400, detail="该药物未登记有效期")
        try:
            expiry_date = datetime.strptime(expiry, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="有效期格式不正确")
        title = f"药物到期：{item.get('name') or '药物'}"[:120]
        try:
            reminder_date = expiry_date - timedelta(days=30)
        except OverflowError:
            reminder_date = today
        due_at = max(reminder_date, today).strftime("%Y-%m-%d")
        note = f"有效期至 {expiry}，请检查并更换"

    reminder, created = await asyncio.to_thread(
        store.ensure_reminder,
        title,
        due_at,
        note,
        "",
        item.get("profile") or "",
        0,
        int(medication_id),
    )
    if reminder is None:
        raise HTTPException(status_code=400, detail="提醒日期不正确")
    if created:
        await record_audit("medication.reminder", str(medication_id))
    return {"ok": True, "created": created, "reminder": reminder}


@app.get("/api/medication-logs")
async def list_all_medication_logs(
    profile: Optional[str] = None,
    days: int = 0,
    limit: int = 100,
    offset: int = 0,
):
    """用药打卡记录（跨药物，按服用时间倒序）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 100), 1000))
    offset = _bounded_offset(offset)
    days = max(0, min(int(days or 0), 3650))
    logs = await asyncio.to_thread(
        get_session_store().list_medication_logs,
        None,
        profile,
        limit,
        offset,
        days,
    )
    return {"logs": logs}


@app.delete("/api/medication-logs/{log_id}")
async def delete_medication_log(log_id: SafeIntPath):
    """撤销一条用药记录。"""
    from memory import get_session_store

    store = get_session_store()
    log = await asyncio.to_thread(store.get_medication_log, log_id)
    if log is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(store.delete_medication_log, log_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit(
        "medication.log_delete",
        f"{log['medication_id']}·{log['taken_at']}",
    )
    return {"ok": True, "id": log_id}


@app.get("/api/vaccinations")
async def list_vaccinations(
    profile: Optional[str] = None, limit: int = 1000
):
    """疫苗接种记录（按接种日期倒序，可按档案筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 1000), 100000))
    items = await asyncio.to_thread(
        get_session_store().list_vaccinations, profile, limit
    )
    return {"vaccinations": items}


@app.post("/api/vaccinations")
async def add_vaccination(request: VaccinationRequest):
    """新增一条疫苗接种记录。"""
    from memory import get_session_store

    try:
        item = await asyncio.to_thread(
            get_session_store().add_vaccination,
            request.profile,
            request.vaccine_name,
            request.dose_number,
            request.vaccinated_at,
            request.next_due,
            request.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit("vaccination.create", str(item["id"]))
    return {"ok": True, "vaccination": item}


@app.patch("/api/vaccinations/{vaccination_id}")
async def update_vaccination(
    vaccination_id: SafeIntPath,
    request: VaccinationUpdateRequest,
):
    """部分更新一条疫苗接种记录。"""
    from memory import get_session_store

    store = get_session_store()
    # 读-改-写放在存储层事务内完成，避免两个标签页同时编辑时互相覆盖
    try:
        item = await asyncio.to_thread(
            store.update_vaccination_partial,
            vaccination_id,
            **_patch_payload(request),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("vaccination.update", str(item["id"]))
    return {"ok": True, "vaccination": item}


@app.delete("/api/vaccinations/{vaccination_id}")
async def delete_vaccination(vaccination_id: SafeIntPath):
    """删除一条疫苗接种记录。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_vaccination, vaccination_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(
        store.delete_vaccination, vaccination_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("vaccination.delete", str(vaccination_id))
    return {"ok": True, "id": vaccination_id}


@app.get("/api/vaccinations/export.csv")
async def export_vaccinations_csv(profile: Optional[str] = None):
    """导出疫苗接种记录 CSV（带 BOM），可按档案筛选。"""
    import csv
    import io

    from memory import get_session_store

    items = await asyncio.to_thread(
        get_session_store().list_vaccinations, profile, 100000
    )
    rows = [[
        "接种日期", "患者档案", "疫苗名称", "剂次", "下一剂", "备注", "ID",
    ]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("vaccinated_at", "")),
            csv_safe_cell(item.get("profile", "")),
            csv_safe_cell(item.get("vaccine_name", "")),
            int(item.get("dose_number") or 0),
            csv_safe_cell(item.get("next_due", "")),
            csv_safe_cell(item.get("note", "")),
            int(item.get("id") or 0),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = f"medix-vaccinations-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/vaccinations/{vaccination_id}/reminder")
async def create_vaccination_reminder(vaccination_id: SafeIntPath):
    """为下一剂接种创建提前 7 天的提醒；已有未完成提醒时直接返回。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_vaccination, vaccination_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    due_at = str(item.get("next_due") or "").strip()
    if not due_at:
        raise HTTPException(status_code=400, detail="请先填写下一剂日期")
    title = (
        f"接种：{item.get('vaccine_name') or '疫苗'}"
        # 提醒的是下一剂；dose_number 是已接种的那一剂
        f"（第{int(item.get('dose_number') or 1) + 1}剂）"
    )[:120]
    reminder, created = await asyncio.to_thread(
        store.ensure_reminder,
        title,
        due_at,
        "疫苗接种提醒",
        "",
        item.get("profile") or "",
        7,
        0,
        int(vaccination_id),
        0,
        False,
    )
    if reminder is None:
        raise HTTPException(status_code=400, detail="下一剂日期格式不正确")
    if created:
        await record_audit(
            "vaccination.reminder", str(item["id"])
        )
    return {"ok": True, "created": created, "reminder": reminder}


@app.get("/api/appointments")
async def list_appointments(
    profile: Optional[str] = None,
    status: Optional[str] = None,
    upcoming: bool = False,
    limit: int = 1000,
    offset: int = 0,
    q: str = "",
):
    """就诊预约列表（可按档案、状态与是否只看待就诊筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 1000), 100000))
    offset = _bounded_offset(offset)
    try:
        items = await asyncio.to_thread(
            get_session_store().list_appointments,
            profile, status, upcoming, limit, offset, q=q,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"appointments": items}


@app.post("/api/appointments")
async def add_appointment(request: AppointmentRequest):
    """新增一条就诊预约。"""
    from memory import get_session_store

    try:
        item = await asyncio.to_thread(
            get_session_store().add_appointment,
            request.profile,
            request.title,
            request.department,
            request.doctor,
            request.location,
            request.scheduled_at,
            request.status,
            request.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit("appointment.create", str(item["id"]))
    return {"ok": True, "appointment": item}


@app.patch("/api/appointments/{appointment_id}")
async def update_appointment(
    appointment_id: SafeIntPath,
    request: AppointmentUpdateRequest,
):
    """部分更新一条就诊预约。"""
    from memory import get_session_store

    store = get_session_store()
    payload = _patch_payload(request)
    # 读-改-写放在存储层事务内完成，避免两个标签页同时编辑时互相覆盖；
    # 与「安排复诊」共用锁，避免链接写回与取消/删除交错
    def _locked_update():
        with _VISIT_FOLLOWUP_LOCK:
            return store.update_appointment_partial(
                appointment_id, **payload
            )

    try:
        item = await asyncio.to_thread(_locked_update)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("appointment.update", str(item["id"]))
    return {"ok": True, "appointment": item}


@app.delete("/api/appointments/{appointment_id}")
async def delete_appointment(appointment_id: SafeIntPath):
    """删除一条就诊预约。"""
    from memory import get_session_store

    store = get_session_store()

    def _locked_delete():
        with _VISIT_FOLLOWUP_LOCK:
            if store.get_appointment(appointment_id) is None:
                return False
            return store.delete_appointment(appointment_id)

    ok = await asyncio.to_thread(_locked_delete)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("appointment.delete", str(appointment_id))
    return {"ok": True, "id": appointment_id}


@app.get("/api/appointments/export.csv")
async def export_appointments_csv(
    profile: Optional[str] = None,
    status: Optional[str] = None,
    upcoming: bool = False,
    q: str = "",
):
    """导出就诊预约 CSV（带 BOM），支持档案、状态与关键字筛选。"""
    import csv
    import io

    from memory import get_session_store

    try:
        items = await asyncio.to_thread(
            get_session_store().list_appointments,
            profile, status, upcoming, 100000, 0, q=q,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    status_labels = {
        "upcoming": "待就诊",
        "completed": "已完成",
        "cancelled": "已取消",
    }
    rows = [[
        "就诊时间", "患者档案", "主题", "科室", "医生", "地点",
        "状态", "备注", "ID",
    ]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("scheduled_at", "")),
            csv_safe_cell(item.get("profile", "")),
            csv_safe_cell(item.get("title", "")),
            csv_safe_cell(item.get("department", "")),
            csv_safe_cell(item.get("doctor", "")),
            csv_safe_cell(item.get("location", "")),
            status_labels.get(item.get("status") or "", ""),
            csv_safe_cell(item.get("note", "")),
            int(item.get("id") or 0),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = f"medix-appointments-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/appointments/{appointment_id}/reminder")
async def create_appointment_reminder(appointment_id: SafeIntPath):
    """为待就诊预约创建提前 1 天的提醒；已有未完成提醒时直接返回。"""
    from memory import get_session_store

    store = get_session_store()

    def _create_locked():
        # 与取消/改期/删除预约共用排程锁：否则状态校验通过后、提醒插入
        # 前预约可能已被取消，留下挂在已取消预约上的待办提醒
        with _VISIT_FOLLOWUP_LOCK:
            item = store.get_appointment(appointment_id)
            if item is None:
                return "missing", None, False
            if item.get("status") != "upcoming":
                return "status", None, False
            scheduled = str(item.get("scheduled_at") or "")
            try:
                scheduled_dt = datetime.fromisoformat(scheduled)
            except ValueError:
                return "bad_date", None, False
            today = datetime.now().date()
            try:
                reminder_date = scheduled_dt.date() - timedelta(days=1)
            except OverflowError:
                reminder_date = today
            due_at = max(reminder_date, today).strftime("%Y-%m-%d")
            title = f"就诊：{item.get('title') or '就诊'}"[:120]
            detail_parts = [
                scheduled.replace("T", " ")[:16],
                item.get("department") or "",
                item.get("doctor") or "",
                item.get("location") or "",
            ]
            note = " ".join(part for part in detail_parts if part)[:300]
            adopted = store.adopt_detached_followup_reminder(
                int(appointment_id),
                item.get("profile") or "",
                title,
                due_at,
                note,
            )
            if adopted is not None:
                # 就诊仍挂着脱钩复诊提醒：接管它而不是再建一条
                # （第一百六十七轮 [11]）
                return "ok", adopted, False
            reminder, created = store.ensure_reminder(
                title,
                due_at,
                note,
                "",
                item.get("profile") or "",
                0,
                0,
                0,
                int(appointment_id),
                False,
            )
            if created and reminder is not None:
                # 共享脱钩提醒无法接管时新建了预约提醒：就诊链接
                # 改指新提醒，避免改期后仍指向旧日期的共享提醒
                # （第一百七十二轮 [14]）
                store.retarget_visit_followup_reminder(
                    int(appointment_id), int(reminder["id"])
                )
            return "ok", reminder, created

    state, reminder, created = await asyncio.to_thread(_create_locked)
    if state == "missing":
        raise HTTPException(status_code=404, detail="记录不存在")
    if state == "status":
        raise HTTPException(status_code=400, detail="只能为待就诊预约创建提醒")
    if state == "bad_date":
        raise HTTPException(status_code=400, detail="就诊时间格式不正确")
    if reminder is None:
        raise HTTPException(status_code=400, detail="提醒日期格式不正确")
    if created:
        await record_audit("appointment.reminder", str(appointment_id))
    return {"ok": True, "created": created, "reminder": reminder}


@app.get("/api/lab-results")
async def list_lab_results(
    profile: Optional[str] = None,
    item: Optional[str] = None,
    panel: Optional[str] = None,
    days: int = 0,
    limit: int = 1000,
    offset: int = 0,
):
    """化验结果列表（可按档案、项目、分组与最近天数筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 1000), 100000))
    offset = _bounded_offset(offset)
    days = max(0, min(int(days or 0), 3650))
    items = await asyncio.to_thread(
        get_session_store().list_lab_results,
        profile, item, panel, days, limit, offset,
    )
    return {"lab_results": items}


@app.get("/api/lab-results/latest")
async def latest_lab_results(profile: Optional[str] = None):
    """每个化验项目最近一次结果，用于计算器预填与摘要。"""
    from memory import get_session_store

    items = await asyncio.to_thread(
        get_session_store().latest_lab_results, profile
    )
    return {"lab_results": items}


@app.post("/api/lab-results")
async def add_lab_result(request: LabResultRequest):
    """新增一条化验结果。"""
    from memory import get_session_store

    try:
        item = await asyncio.to_thread(
            get_session_store().add_lab_result,
            request.profile,
            request.item,
            request.value,
            request.unit,
            request.ref_low,
            request.ref_high,
            request.tested_at,
            request.panel,
            request.lab_name,
            request.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit("lab.create", str(item["id"]))
    return {"ok": True, "lab_result": item}


@app.patch("/api/lab-results/{lab_id}")
async def update_lab_result(
    lab_id: SafeIntPath, request: LabResultUpdateRequest
):
    """部分更新一条化验结果。"""
    from memory import get_session_store

    store = get_session_store()
    # 读-改-写放在存储层事务内；参考范围允许显式置空（清除参考区间）
    try:
        item = await asyncio.to_thread(
            store.update_lab_result_partial,
            lab_id,
            **_patch_payload(request, nullable=("ref_low", "ref_high")),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("lab.update", str(item["id"]))
    return {"ok": True, "lab_result": item}


@app.delete("/api/lab-results/{lab_id}")
async def delete_lab_result(lab_id: SafeIntPath):
    """删除一条化验结果。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_lab_result, lab_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(store.delete_lab_result, lab_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await asyncio.to_thread(store.detach_attachments, "lab", lab_id)
    await record_audit("lab.delete", str(lab_id))
    return {"ok": True, "id": lab_id}


@app.get("/api/lab-results/export.csv")
async def export_lab_results_csv(
    profile: Optional[str] = None,
    item: Optional[str] = None,
    panel: Optional[str] = None,
    days: int = 0,
):
    """导出化验结果 CSV（带 BOM）。"""
    import csv
    import io

    from memory import get_session_store

    days = max(0, min(int(days or 0), 3650))
    items = await asyncio.to_thread(
        get_session_store().list_lab_results,
        profile, item, panel, days, 100000, 0,
    )
    rows = [[
        "检测时间", "患者档案", "分组", "项目", "数值", "单位",
        "参考下限", "参考上限", "结果提示", "危急值", "化验机构",
        "备注", "ID",
    ]]
    for row in items:
        if row.get("abnormal_low"):
            flag = "偏低"
        elif row.get("abnormal_high"):
            flag = "偏高"
        else:
            flag = ""
        rows.append([
            csv_safe_cell(row.get("tested_at", "")),
            csv_safe_cell(row.get("profile", "")),
            csv_safe_cell(row.get("panel", "")),
            csv_safe_cell(row.get("item", "")),
            csv_number(row.get('value') or 0),
            csv_safe_cell(row.get("unit", "")),
            "" if row.get("ref_low") is None
            else csv_number(row["ref_low"]),
            "" if row.get("ref_high") is None
            else csv_number(row["ref_high"]),
            flag,
            "是" if row.get("critical") else "",
            csv_safe_cell(row.get("lab_name", "")),
            csv_safe_cell(row.get("note", "")),
            int(row.get("id") or 0),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = f"medix-lab-results-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/lab-results/import")
async def import_lab_results_csv(
    request: Request, file: UploadFile = File(...)
):
    """从导出的 CSV 格式导入化验结果，重复记录自动跳过。"""
    import csv
    import io

    from memory import get_session_store

    if _request_content_length(request) > 5 * 1024 * 1024 + 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="CSV 文件为空")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV 编码无法识别")

    reader = csv.DictReader(io.StringIO(text))
    try:
        fieldnames = reader.fieldnames
    except csv.Error as e:
        logger.warning(f"CSV 表头解析失败: {e}")
        raise HTTPException(
            status_code=400, detail="CSV 格式错误，请检查表头。"
        )
    if not fieldnames:
        raise HTTPException(status_code=400, detail="CSV 缺少表头")
    field_alias = {
        "检测时间": "tested_at",
        "日期": "tested_at",
        "时间": "tested_at",
        "患者档案": "profile",
        "档案": "profile",
        "分组": "panel",
        "化验分组": "panel",
        "项目": "item",
        "化验项目": "item",
        "数值": "value",
        "结果": "value",
        "单位": "unit",
        "参考下限": "ref_low",
        "下限": "ref_low",
        "参考上限": "ref_high",
        "上限": "ref_high",
        "化验机构": "lab_name",
        "机构": "lab_name",
        "备注": "note",
    }
    records = []
    invalid = 0
    try:
        csv_rows = list(reader)
    except csv.Error as e:
        logger.warning(f"CSV 解析失败: {e}")
        raise HTTPException(status_code=400, detail="CSV 格式错误，请检查文件内容。")
    for row in csv_rows:
        mapped = {}
        for key, value in row.items():
            if not key:
                continue
            mapped[field_alias.get(key.strip(), key.strip())] = (
                csv_restore_cell(value).strip()
            )
        item_name = mapped.get("item", "")
        if not item_name:
            invalid += 1
            continue
        records.append({
            "profile": mapped.get("profile", ""),
            "panel": mapped.get("panel", ""),
            "item": item_name,
            "value": mapped.get("value", ""),
            "unit": mapped.get("unit", ""),
            "ref_low": mapped.get("ref_low") or None,
            "ref_high": mapped.get("ref_high") or None,
            "tested_at": mapped.get("tested_at", ""),
            "lab_name": mapped.get("lab_name", ""),
            "note": mapped.get("note", ""),
        })
    if not records:
        raise HTTPException(
            status_code=400,
            detail=f"没有可导入的化验结果（无效 {invalid} 行）",
        )
    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), {"lab_results": records}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    imported = int(result.get("lab_results", 0))
    store_invalid = int(result.get("invalid", 0))
    invalid += store_invalid
    await record_audit(
        "lab.import", detail=f"imported={imported} invalid={invalid}"
    )
    return {
        "ok": True,
        "imported": imported,
        "skipped": max(0, len(records) - imported - store_invalid),
        "invalid": invalid,
    }


@app.get("/api/allergies")
async def list_allergies(
    profile: Optional[str] = None,
    active_only: bool = False,
    kind: Optional[str] = None,
    q: str = "",
    limit: int = 1000,
):
    """过敏史列表（可按档案、类型、状态与关键字筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 1000), 100000))
    try:
        items = await asyncio.to_thread(
            get_session_store().list_allergies,
            profile, active_only, kind, q, limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"allergies": items}


@app.post("/api/allergies")
async def add_allergy(request: AllergyRequest):
    """新增一条过敏史。"""
    from memory import get_session_store

    try:
        item = await asyncio.to_thread(
            get_session_store().add_allergy,
            request.profile,
            request.substance,
            request.reaction,
            request.severity,
            request.kind,
            request.active,
            request.noted_at,
            request.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit("allergy.create", str(item["id"]))
    return {"ok": True, "allergy": item}


@app.patch("/api/allergies/{allergy_id}")
async def update_allergy(
    allergy_id: SafeIntPath, request: AllergyUpdateRequest
):
    """部分更新一条过敏史。"""
    from memory import get_session_store

    store = get_session_store()
    existing = await asyncio.to_thread(store.get_allergy, allergy_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    fields = _patch_payload(request)
    try:
        item = await asyncio.to_thread(
            store.update_allergy, allergy_id, **fields
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("allergy.update", str(item["id"]))
    return {"ok": True, "allergy": item}


@app.delete("/api/allergies/{allergy_id}")
async def delete_allergy(allergy_id: SafeIntPath):
    """删除一条过敏史。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_allergy, allergy_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(store.delete_allergy, allergy_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("allergy.delete", str(allergy_id))
    return {"ok": True, "id": allergy_id}


@app.get("/api/allergies/export.csv")
async def export_allergies_csv(
    profile: Optional[str] = None,
    active_only: bool = False,
    kind: Optional[str] = None,
    q: str = "",
):
    """导出过敏史 CSV（带 BOM），支持档案、类型、状态与关键字筛选。"""
    import csv
    import io

    from memory import get_session_store

    try:
        items = await asyncio.to_thread(
            get_session_store().list_allergies,
            profile, active_only, kind, q, 100000,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    severity_labels = {
        "mild": "轻度",
        "moderate": "中度",
        "severe": "重度",
    }
    kind_labels = {
        "drug": "药物",
        "food": "食物",
        "environment": "环境",
        "other": "其他",
    }
    rows = [[
        "过敏原", "患者档案", "过敏反应", "严重程度", "类型",
        "状态", "发现时间", "备注", "ID",
    ]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("substance", "")),
            csv_safe_cell(item.get("profile", "")),
            csv_safe_cell(item.get("reaction", "")),
            severity_labels.get(item.get("severity") or "", ""),
            kind_labels.get(item.get("kind") or "", ""),
            "在用" if item.get("active") else "已停用",
            csv_safe_cell(item.get("noted_at", "")),
            csv_safe_cell(item.get("note", "")),
            int(item.get("id") or 0),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = f"medix-allergies-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/allergies/import")
async def import_allergies_csv(
    request: Request, file: UploadFile = File(...)
):
    """从导出的 CSV 格式导入过敏史，重复记录自动跳过。"""
    import csv
    import io

    from memory import get_session_store

    if _request_content_length(request) > 5 * 1024 * 1024 + 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="CSV 文件为空")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV 编码无法识别")
    reader = csv.DictReader(io.StringIO(text))
    try:
        fieldnames = reader.fieldnames
    except csv.Error as e:
        logger.warning(f"CSV 表头解析失败: {e}")
        raise HTTPException(
            status_code=400, detail="CSV 格式错误，请检查表头。"
        )
    if not fieldnames:
        raise HTTPException(status_code=400, detail="CSV 缺少表头")
    field_alias = {
        "过敏原": "substance",
        "物质": "substance",
        "患者档案": "profile",
        "档案": "profile",
        "过敏反应": "reaction",
        "反应": "reaction",
        "严重程度": "severity",
        "程度": "severity",
        "类型": "kind",
        "状态": "active",
        "发现时间": "noted_at",
        "备注": "note",
    }
    severity_map = {"轻度": "mild", "中度": "moderate", "重度": "severe"}
    kind_map = {"药物": "drug", "食物": "food", "环境": "environment", "其他": "other"}
    records = []
    invalid = 0
    try:
        csv_rows = list(reader)
    except csv.Error as e:
        logger.warning(f"CSV 解析失败: {e}")
        raise HTTPException(status_code=400, detail="CSV 格式错误，请检查文件内容。")
    for row in csv_rows:
        mapped = {}
        for key, value in row.items():
            if not key:
                continue
            mapped[field_alias.get(key.strip(), key.strip())] = (
                csv_restore_cell(value).strip()
            )
        substance = mapped.get("substance", "")
        if not substance:
            invalid += 1
            continue
        severity = mapped.get("severity", "")
        kind = mapped.get("kind", "")
        active = mapped.get("active", "")
        records.append({
            "profile": mapped.get("profile", ""),
            "substance": substance,
            "reaction": mapped.get("reaction", ""),
            "severity": severity_map.get(severity, severity or "moderate"),
            "kind": kind_map.get(kind, kind or "drug"),
            "active": csv_active_status(active),
            "noted_at": mapped.get("noted_at", ""),
            "note": mapped.get("note", ""),
        })
    if not records:
        raise HTTPException(
            status_code=400,
            detail=f"没有可导入的过敏史（无效 {invalid} 行）",
        )
    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), {"allergies": records}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    imported = int(result.get("allergies", 0))
    store_invalid = int(result.get("invalid", 0))
    invalid += store_invalid
    await record_audit(
        "allergy.import", detail=f"imported={imported} invalid={invalid}"
    )
    return {
        "ok": True,
        "imported": imported,
        "skipped": max(0, len(records) - imported - store_invalid),
        "invalid": invalid,
    }


async def _complete_care_item_old_reminders(
    store, reminders, title: str, keep_id: int = 0
) -> None:
    """完成同一复查计划下旧的未完成提醒，避免完成后仍显示逾期。"""
    for reminder in reminders:
        if reminder.get("done") or reminder.get("title") != title:
            continue
        try:
            reminder_id = int(reminder.get("id"))
        except (TypeError, ValueError, OverflowError):
            continue
        if keep_id and reminder_id == keep_id:
            continue
        # 用 finish_reminder：该旧提醒若被用户编辑过 repeat_days，
        # 普通完成会额外生成一条与复查计划脱节的重复提醒
        await asyncio.to_thread(store.finish_reminder, reminder_id)


async def _care_title_shared(store, item) -> bool:
    """同一档案下是否还有另一个启用中的同名复查计划。

    复查提醒按标题匹配；标题撞名时无法判断归属，保守跳过清理，
    避免创建/完成一条计划时完成另一条计划的待办。
    """
    profile = item.get("profile") or ""
    title = item.get("title") or ""
    item_id = int(item.get("id") or 0)
    try:
        rows = await asyncio.to_thread(
            store.list_care_items, profile, True, False, 1000
        )
    except Exception:
        return True
    return any(
        int(row.get("id") or 0) != item_id
        and (row.get("title") or "") == title
        for row in rows
    )


async def _ensure_care_item_reminder(store, item):
    """按复查计划的下次日期创建提前 7 天的提醒；已有提醒时复用。

    返回 (reminder, created)；下次日期缺失或格式不正确时返回 (None, False)。
    """
    due = str(item.get("next_due_at") or "")[:10]
    if not due:
        return None, False
    try:
        due_date = datetime.strptime(due, "%Y-%m-%d").date()
    except ValueError:
        return None, False
    today = datetime.now().date()
    try:
        lead_date = due_date - timedelta(days=7)
    except OverflowError:
        lead_date = today
    reminder_due = max(lead_date, today)
    title = f"复查：{item.get('title') or '复查'}"[:120]
    note = f"下次复查 {due}"
    reminder, created = await asyncio.to_thread(
        store.ensure_reminder,
        title,
        reminder_due.strftime("%Y-%m-%d"),
        note,
        "",
        item.get("profile") or "",
        0,
        0,
        0,
        0,
        True,
        True,
    )
    if reminder is None:
        return None, False
    if await _care_title_shared(store, item):
        # 同名计划共存时无法区分提醒归属，保留全部提醒
        return reminder, created
    reminders = await asyncio.to_thread(
        store.list_reminders, True, item.get("profile") or ""
    )
    await _complete_care_item_old_reminders(
        store, reminders, title, keep_id=int(reminder["id"])
    )
    return reminder, created


@app.get("/api/care-items")
async def list_care_items(
    profile: Optional[str] = None,
    active_only: bool = False,
    overdue: bool = False,
    limit: int = 1000,
    q: str = "",
):
    """复查计划列表（可按档案、状态与逾期筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 1000), 100000))
    items = await asyncio.to_thread(
        get_session_store().list_care_items,
        profile, active_only, overdue, limit, q=q,
    )
    return {"care_items": items}


@app.post("/api/care-items")
async def add_care_item(request: CareItemRequest):
    """新增一条复查计划。"""
    from memory import get_session_store

    try:
        item = await asyncio.to_thread(
            get_session_store().add_care_item,
            request.profile,
            request.title,
            request.interval_days,
            request.last_done_at,
            request.next_due_at,
            request.note,
            request.active,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit("care.create", str(item["id"]))
    return {"ok": True, "care_item": item}


@app.patch("/api/care-items/{care_id}")
async def update_care_item(
    care_id: SafeIntPath, request: CareItemUpdateRequest
):
    """部分更新一条复查计划。"""
    from memory import get_session_store

    store = get_session_store()
    # 读-改-写放在存储层事务内完成，避免两个标签页同时编辑时互相覆盖
    try:
        item = await asyncio.to_thread(
            store.update_care_item_partial,
            care_id,
            **_patch_payload(request),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("care.update", str(item["id"]))
    return {"ok": True, "care_item": item}


@app.post("/api/care-items/{care_id}/done")
async def done_care_item(
    care_id: SafeIntPath, request: CareDoneRequest
):
    """记录一次复查完成、顺延下次日期，并自动创建下次复查提醒。"""
    from memory import get_session_store

    store = get_session_store()
    try:
        item = await asyncio.to_thread(
            store.mark_care_item_done,
            care_id,
            request.done_at,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    reminder = None
    reminder_created = False
    if item.get("active"):
        reminder, reminder_created = await _ensure_care_item_reminder(
            store, item
        )
    await record_audit("care.done", str(care_id))
    return {
        "ok": True,
        "care_item": item,
        "reminder": reminder,
        "reminder_created": reminder_created,
    }


@app.delete("/api/care-items/{care_id}")
async def delete_care_item(care_id: SafeIntPath):
    """删除一条复查计划。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_care_item, care_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(store.delete_care_item, care_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("care.delete", str(care_id))
    return {"ok": True, "id": care_id}


@app.get("/api/care-items/export.csv")
async def export_care_items_csv(
    profile: Optional[str] = None,
    active_only: bool = False,
    overdue: bool = False,
    q: str = "",
):
    """导出复查计划 CSV（带 BOM），支持状态与关键字筛选。"""
    import csv
    import io

    from memory import get_session_store

    items = await asyncio.to_thread(
        get_session_store().list_care_items,
        profile, active_only, overdue, 100000, q=q,
    )
    rows = [[
        "复查项目", "患者档案", "间隔天数", "上次完成", "下次复查",
        "状态", "备注", "ID",
    ]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("title", "")),
            csv_safe_cell(item.get("profile", "")),
            int(item.get("interval_days") or 0),
            csv_safe_cell(item.get("last_done_at", "")),
            csv_safe_cell(item.get("next_due_at", "")),
            "启用" if item.get("active") else "停用",
            csv_safe_cell(item.get("note", "")),
            int(item.get("id") or 0),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = f"medix-care-plan-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/care-items/{care_id}/reminder")
async def create_care_item_reminder(care_id: SafeIntPath):
    """为复查计划创建提前 7 天的提醒；已有未完成提醒时直接返回。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_care_item, care_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    due = str(item.get("next_due_at") or "")[:10]
    if not due:
        raise HTTPException(status_code=400, detail="请先填写下次复查日期")
    try:
        datetime.strptime(due, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="下次复查日期格式不正确")
    reminder, created = await _ensure_care_item_reminder(store, item)
    if reminder is None:
        raise HTTPException(status_code=400, detail="下次复查日期格式不正确")
    if created:
        await record_audit("care.reminder", str(care_id))
    return {"ok": True, "created": created, "reminder": reminder}


@app.get("/api/visits")
async def list_visits(
    profile: Optional[str] = None,
    days: int = 0,
    q: str = "",
    limit: int = 1000,
):
    """就诊记录列表（可按档案、最近天数与关键字筛选）。"""
    from memory import get_session_store

    days = max(0, min(int(days or 0), 3650))
    limit = max(1, min(int(limit or 1000), 100000))
    items = await asyncio.to_thread(
        get_session_store().list_visit_records,
        profile, days, q, limit,
    )
    return {"visits": items}


@app.post("/api/visits")
async def add_visit(request: VisitRecordRequest):
    """新增一条就诊记录。"""
    from memory import get_session_store

    try:
        item = await asyncio.to_thread(
            get_session_store().add_visit_record,
            request.profile,
            request.appointment_id,
            request.visit_date,
            request.department,
            request.doctor,
            request.facility,
            request.diagnosis,
            request.advice,
            request.prescription,
            request.next_followup_date,
            request.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit("visit.create", str(item["id"]))
    return {"ok": True, "visit": item}


@app.patch("/api/visits/{visit_id}")
async def update_visit(
    visit_id: SafeIntPath, request: VisitRecordUpdateRequest
):
    """部分更新一条就诊记录。"""
    from memory import get_session_store

    store = get_session_store()
    # 读-改-写放在存储层事务内完成，避免两个标签页同时编辑时互相覆盖；
    # 与「安排复诊」共用锁，避免并发下写入与旧复诊日期不一致的链接
    payload = _patch_payload(request)

    def _locked_update():
        with _VISIT_FOLLOWUP_LOCK:
            return store.update_visit_record_partial(
                visit_id, **payload
            )

    try:
        item = await asyncio.to_thread(_locked_update)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("visit.update", str(item["id"]))
    return {"ok": True, "visit": item}


def _schedule_followup_sync(store, visit_id: int) -> Dict[str, Any]:
    """在一个线程内串行完成“读就诊→建预约→建提醒→写回关联”。"""
    with _VISIT_FOLLOWUP_LOCK:
        visit = store.get_visit_record(visit_id)
        if visit is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        followup_date = str(visit.get("next_followup_date") or "")[:10]
        if not followup_date:
            raise HTTPException(
                status_code=400, detail="该就诊记录没有填写下次复诊日期"
            )
        try:
            followup_day = datetime.strptime(
                followup_date, "%Y-%m-%d"
            ).date()
        except ValueError:
            raise HTTPException(
                status_code=400, detail="下次复诊日期格式不正确"
            )
        if followup_day.year < 1900 or followup_day.year > 9998:
            # 边界年份会让“提前一天”的减法溢出，也会在创建预约后
            # 才在提醒环节 500，留下无关联的孤儿预约
            raise HTTPException(
                status_code=400, detail="下次复诊日期超出支持范围"
            )
        if followup_day < datetime.now().date():
            # HTTP 预检查在锁外：并发改期可能在预检查之后把复诊日
            # 改到过去。锁内再校验一次，避免创建过去日期的待就诊
            # 预约（不出现在待就诊列表，却抑制逾期复诊提示）
            raise HTTPException(
                status_code=400,
                detail="下次复诊日期已过期，请先更新复诊日期",
            )

        appointment = None
        appointment_created = False
        linked_appointment_id = int(visit.get("followup_appointment_id") or 0)
        if linked_appointment_id:
            appointment = store.get_appointment(linked_appointment_id)
            linked_owner = int(
                appointment.get("owner_visit_id") or 0
            ) if appointment else 0
            if appointment and linked_owner == 0:
                # 第192轮 [13]：遗留标记型预约按备注标记解析归属，
                # 标记属于另一条就诊时不能抢占/释放其链接
                try:
                    linked_owner = int(
                        store._appointment_owner_visit(
                            appointment.get("note"),
                            0,
                            _normalized_profile_key(
                                appointment.get("profile") or ""
                            ),
                            str(appointment.get("scheduled_at") or ""),
                        ) or 0
                    )
                except Exception:
                    linked_owner = 0
            if appointment and linked_owner not in (
                0, int(visit.get("id") or 0)
            ):
                # 遗留共享链接：预约 owner 属于另一条就诊，不能复用；
                # 按未安排处理走新建/接管流程。否则后续写链接会因
                # owner 校验失败，端点误报 404「记录不存在」
                appointment = None
            if appointment and (
                appointment.get("status") == "completed"
                and str(appointment.get("scheduled_at") or "")[:10]
                == followup_date
                and _normalized_profile_key(
                    appointment.get("profile") or ""
                ) == _normalized_profile_key(visit.get("profile") or "")
            ):
                # 已完成复诊预约就是这次复诊的历史：再次点击「复诊已
                # 安排」不能给同一天新建第二条预约（第八十轮）
                existing_reminder = None
                linked_reminder_id = int(
                    visit.get("followup_reminder_id") or 0
                )
                if linked_reminder_id:
                    # 复诊已完成：仍挂在本就诊的脱钩待办提醒不再有
                    # 意义，无其它引用时清理（第九十九轮 [15]）
                    store.release_completed_followup_reminder(
                        visit.get("id"), linked_reminder_id
                    )
                    existing_reminder = store.get_reminder(
                        linked_reminder_id
                    )
                return {
                    "appointment": appointment,
                    "appointment_created": False,
                    "reminder": existing_reminder,
                    "reminder_created": False,
                }
            if appointment and (
                appointment.get("status") != "upcoming"
                or str(appointment.get("scheduled_at") or "")[:10]
                != followup_date
                or _normalized_profile_key(
                    appointment.get("profile") or ""
                ) != _normalized_profile_key(visit.get("profile") or "")
            ):
                # completed/cancelled 的预约不能复用（否则会给已完成预约
                # 新建待办提醒）；复诊日期/档案已改时旧预约不算已安排
                appointment = None
        profile = visit.get("profile") or ""
        title = (
            f"复诊：{visit.get('diagnosis') or visit.get('department') or '复诊'}"
        )[:120]
        if appointment is None:
            ownership = (
                f"由就诊记录 #{int(visit.get('id') or 0)} 自动创建"
            )
            owned_upcoming = []
            for candidate in store.list_appointments(
                profile, None, False, 100000, 0
            ):
                if candidate.get("status") != "upcoming":
                    continue
                candidate_owner = int(
                    candidate.get("owner_visit_id") or 0
                )
                if candidate_owner not in (
                    0, int(visit.get("id") or 0)
                ):
                    # 备注标记可能残留指向本就诊、但预约已归属另一条
                    # 就诊：不能把它改期/共享给两条就诊
                    continue
                if (
                    ownership in str(candidate.get("note") or "")
                    or candidate_owner == int(visit.get("id") or 0)
                ):
                    if candidate_owner == 0 and any(
                        int(
                            other.get("followup_appointment_id") or 0
                        )
                        == int(candidate.get("id") or 0)
                        and int(other.get("id") or 0)
                        != int(visit.get("id") or 0)
                        for other in store.list_visit_records(
                            profile, 0, "", 100000
                        )
                    ):
                        # owner=0 但已被其它就诊链接的预约是那条就诊的
                        # 计划：复用它会把别的就诊计划静默改期，随后
                        # set_visit_followup_links 失败报 404
                        # （第一百三十六轮 [10]）
                        continue
                    owned_upcoming.append(candidate)
            if owned_upcoming:
                # 导入恢复常留下「owner/备注指向本就诊、但链接未写回、
                # 日期与复诊日不同」的自动预约：复用并改期，不能新建
                # 第二条同名预约与待办提醒
                appointment = sorted(
                    owned_upcoming,
                    key=lambda row: str(row.get("scheduled_at") or ""),
                )[0]
                if str(
                    appointment.get("scheduled_at") or ""
                )[:10] != followup_date:
                    updated = store.update_appointment_partial(
                        int(appointment["id"]),
                        scheduled_at=f"{followup_date}T09:00",
                    )
                    if updated:
                        appointment = updated
            if appointment is None:
                # 没有可复用的归属待就诊预约时才回挂同日已完成遗留
                # 预约（第一百一十三轮 [9]）：先处理可复用预约，
                # 避免跳过往返处理其预约与提醒
                completed_owned = None
                for candidate in store.list_appointments(
                    profile, None, False, 100000, 0
                ):
                    if candidate.get("status") != "completed":
                        continue
                    if str(
                        candidate.get("scheduled_at") or ""
                    )[:10] != followup_date:
                        continue
                    candidate_owner = int(
                        candidate.get("owner_visit_id") or 0
                    )
                    if candidate_owner not in (
                        0, int(visit.get("id") or 0)
                    ):
                        continue
                    if not (
                        ownership in str(candidate.get("note") or "")
                        or candidate_owner == int(visit.get("id") or 0)
                    ):
                        continue
                    if candidate_owner == 0:
                        linked_elsewhere = any(
                            int(
                                other.get("followup_appointment_id") or 0
                            )
                            == int(candidate.get("id") or 0)
                            and int(other.get("id") or 0)
                            != int(visit.get("id") or 0)
                            for other in store.list_visit_records(
                                profile, 0, "", 100000
                            )
                        )
                        if linked_elsewhere:
                            continue
                    completed_owned = candidate
                    break
                if completed_owned is not None:
                    # 导入遗留的同日已完成预约（owner/备注归属但链接
                    # 未写回）就是这次复诊的历史：回挂并清理脱钩待办，
                    # 不能再建同日第二条预约（第一百一十二轮 [7]）
                    existing_reminder = None
                    completed_reminder_id = int(
                        visit.get("followup_reminder_id") or 0
                    )
                    if completed_reminder_id:
                        store.release_completed_followup_reminder(
                            visit.get("id"), completed_reminder_id
                        )
                        existing_reminder = store.get_reminder(
                            completed_reminder_id
                        )
                    store.set_visit_followup_links(
                        int(visit.get("id") or 0),
                        int(completed_owned["id"]),
                        0,
                    )
                    return {
                        "appointment": completed_owned,
                        "appointment_created": False,
                        "reminder": existing_reminder,
                        "reminder_created": False,
                    }
        if appointment is None:
            # 并发重试时复用同一就诊已创建的同名预约：必须校验归属
            # 标记，避免另一条同诊断同日期的就诊共享并连带删除预约
            ownership = (
                f"由就诊记录 #{int(visit.get('id') or 0)} 自动创建"
            )
            unowned_candidates = []
            for candidate in store.list_appointments(
                profile, None, False, 100000, 0
            ):
                if (
                    candidate.get("title") != title
                    or str(candidate.get("scheduled_at") or "")[:10]
                    != followup_date
                    or candidate.get("status") != "upcoming"
                ):
                    continue
                candidate_owner = int(
                    candidate.get("owner_visit_id") or 0
                )
                if candidate_owner not in (
                    0, int(visit.get("id") or 0)
                ):
                    continue
                if (
                    ownership in str(candidate.get("note") or "")
                    or candidate_owner == int(visit.get("id") or 0)
                ):
                    if candidate_owner == 0 and any(
                        int(
                            other.get("followup_appointment_id") or 0
                        )
                        == int(candidate.get("id") or 0)
                        and int(other.get("id") or 0)
                        != int(visit.get("id") or 0)
                        for other in store.list_visit_records(
                            profile, 0, "", 100000
                        )
                    ):
                        # 第184轮 [14]：owner=0 但已被其它就诊链接的预约
                        # 属于那条就诊，不能复用（复现 404 路径）
                        continue
                    appointment = candidate
                    break
                if (
                    int(candidate.get("owner_visit_id") or 0) == 0
                    and "由就诊记录 #" not in str(
                        candidate.get("note") or ""
                    )
                ):
                    unowned_candidates.append(candidate)
            if appointment is None and len(unowned_candidates) == 1:
                candidate_row = unowned_candidates[0]
                linked_elsewhere = any(
                    int(other.get("followup_appointment_id") or 0)
                    == int(candidate_row.get("id") or 0)
                    and int(other.get("id") or 0)
                    != int(visit.get("id") or 0)
                    for other in store.list_visit_records(
                        profile, 0, "", 100000
                    )
                )
                if not linked_elsewhere:
                    # 恢复旧备份留下的无归属同日预约：唯一候选视为本
                    # 就诊的复诊安排，直接接管而不是再建一条；仍被
                    # 其它就诊链接的预约是人家的计划，不能抢
                    # （第一百一十四轮 [8]）
                    appointment = candidate_row
                    store.adopt_visit_appointment(
                        int(visit.get("id") or 0),
                        int(appointment["id"]),
                    )
        if appointment is None:
            appointment = store.add_appointment(
                profile,
                title,
                visit.get("department") or "",
                visit.get("doctor") or "",
                visit.get("facility") or "",
                f"{followup_date}T09:00",
                "upcoming",
                f"由就诊记录 #{visit_id} 自动创建",
                owner_visit_id=visit_id,
            )
            appointment_created = True

        reminder = None
        reminder_created = False
        linked_reminder_id = int(visit.get("followup_reminder_id") or 0)
        # 导入保留的「仅提醒链接」脱钩待办：后续无论是本预约已有
        # 自己的提醒、还是存在删除墓碑，都必须合并/清理它，不能
        # 让 followup_reminder_id 被覆盖后留下无引用的幽灵（第八十五轮）
        orphan_reminder = None
        if linked_reminder_id:
            orphan_candidate = store.get_reminder(linked_reminder_id)
            if (
                orphan_candidate
                and not orphan_candidate.get("done")
                and int(orphan_candidate.get("appointment_id") or 0) == 0
                and _normalized_profile_key(
                    orphan_candidate.get("profile") or ""
                ) == _normalized_profile_key(visit.get("profile") or "")
            ):
                orphan_reminder = orphan_candidate
        if linked_reminder_id:
            reminder = store.get_reminder(linked_reminder_id)
            if reminder and (
                reminder.get("done")
                or int(reminder.get("appointment_id") or 0)
                != int(appointment["id"])
                or _normalized_profile_key(
                    reminder.get("profile") or ""
                ) != _normalized_profile_key(visit.get("profile") or "")
            ):
                # 已完成的提醒不是待办：改期/再次安排时必须重建，
                # 否则该复诊永远没有提醒
                reminder = None
        if reminder is None:
            # 后备扫描只看未完成提醒：include_done=True 会把已完成
            # 提醒当成安排结果返回
            # 第194轮 [13]：只认自动复诊/就诊文案的提醒——手工提醒
            # （如「带医保卡」）可能更早到期，不能写成就诊的
            # followup_reminder_id，否则删除手工提醒会误写预约墓碑。
            # 第194轮复核 [R10]：用严格系统文案口径，手工标题/备注
            # （「复诊：带医保卡」「复诊时带医保卡」）不算自动提醒
            from memory.session_store import (
                _reminder_auto_for_appointment,
                _system_followup_reminder,
            )

            reminders = store.list_reminders(False, profile)
            appt_reminders = [
                candidate for candidate in reminders
                if int(candidate.get("appointment_id") or 0) == int(
                    appointment["id"]
                )
            ]
            for candidate in appt_reminders:
                if _system_followup_reminder(candidate):
                    reminder = candidate
                    break
            appt_title_text = str(
                appointment.get("title") or ""
            ).strip()
            if reminder is None and appt_title_text:
                # 第196轮 [11]：备注被改写的自动复诊提醒（标题仍是系统
                # 「复诊：/就诊：+预约标题」文案）即使预约上另有手工待办
                # 也按标题识别复用，不受唯一待办数量限制
                auto_matched = [
                    candidate for candidate in appt_reminders
                    if _reminder_auto_for_appointment(
                        candidate, appt_title_text
                    )
                ]
                if len(auto_matched) == 1:
                    reminder = auto_matched[0]
            if reminder is None and len(appt_reminders) == 1:
                # 第194轮复核 [S10]：唯一的待办标题仍是系统按预约标题
                # 生成的文案（备注被用户改写过）时复用，避免重复新建
                # 提醒；第194轮复核 [T9]：手工标题「复诊：带医保卡」与
                # 预约标题不一致，不能仅凭前缀被当成自动提醒
                only_title = str(
                    appt_reminders[0].get("title") or ""
                ).strip()
                if appt_title_text and only_title in (
                    appt_title_text,
                    f"复诊：{appt_title_text}",
                    f"就诊：{appt_title_text}",
                ):
                    reminder = appt_reminders[0]
        if (
            orphan_reminder is not None
            and reminder is not None
            and int(reminder.get("id") or 0)
            != int(orphan_reminder["id"])
        ):
            # 预约已有自己的待办：合并重复的脱钩旧提醒，避免两条
            # 同日 pending 与删除就诊后的幽灵。系统合并不是用户
            # opt-out，不能写「不再提醒」墓碑（第八十九轮 [9]）；
            # 被其它就诊共享的提醒不能删，否则会丢掉别人的复诊
            # 待办（第九十轮 [15][16]）
            shared_orphan = store.reminder_shared_by_other_visit(
                int(orphan_reminder["id"]), int(visit_id)
            )
            if not shared_orphan:
                store.delete_reminder(
                    int(orphan_reminder["id"]), record_tombstone=False
                )
                orphan_reminder = None
        if reminder is None:
            deleted_marker = ""
            try:
                deleted_marker = str(
                    store.get_app_state(
                        "reminder_deleted_"
                        f"{int(appointment['id'])}"
                    ) or ""
                )
            except Exception:
                deleted_marker = ""
        tomb_plan_stale = False
        if reminder is None and deleted_marker:
            # 墓碑计划日与本次安排的计划日不一致（改期前旧计划的
            # opt-out）：不能套到当前计划上（第一百四十七轮 [8]）。
            # 比较对象必须是当前计划日，而不是脱钩提醒的旧计划日
            # （第一百四十九轮 [8]）
            try:
                tomb_plan_day = str(
                    store.get_app_state(
                        "reminder_deleted_plan_"
                        f"{int(appointment['id'])}"
                    ) or ""
                )[:10]
            except Exception:
                tomb_plan_day = ""
            current_plan_day = str(
                followup_date
                or appointment.get("scheduled_at")
                or ""
            )[:10]
            tomb_plan_stale = bool(
                tomb_plan_day
                and current_plan_day
                and tomb_plan_day != current_plan_day
            )
            if not tomb_plan_day and not tomb_plan_stale:
                # 第179轮 [10]：升级前旧墓碑缺计划日侧车键；预约在
                # 墓碑之后改期过（或旧版改期态无时间戳）时按旧计划
                # 墓碑处理，新计划照常创建提醒
                try:
                    resched_raw = str(
                        store.get_app_state(
                            "appointment_rescheduled_"
                            f"{int(appointment['id'])}"
                        ) or ""
                    )
                except Exception:
                    resched_raw = ""
                # 第181轮 [10]：与 session_store.update_appointment 共用
                # 判定——旧版 "1"/legacy_day_changed 仅缺 last_previous
                # 时兜底；同日只改时间不复活用户已删除的提醒
                from memory.session_store import _reschedule_tomb_decision

                (
                    _has_resched,
                    plan_day_changed,
                    resched_last,
                    _resched_previous,
                ) = _reschedule_tomb_decision(
                    resched_raw, current_plan_day
                )
                if _has_resched and plan_day_changed and (
                    not resched_last
                    or not deleted_marker
                    or deleted_marker < resched_last
                ):
                    tomb_plan_stale = True
        if (
            reminder is None
            and orphan_reminder is not None
            and deleted_marker
            and not tomb_plan_stale
        ):
            # 用户删除过该预约的提醒：匿名脱钩待办同样不能继续触发；
            # 仍被其它就诊共享时保留（第九十轮 [15]）
            if not store.reminder_shared_by_other_visit(
                int(orphan_reminder["id"]), int(visit_id)
            ):
                store.delete_reminder(
                    int(orphan_reminder["id"]), record_tombstone=False
                )
                orphan_reminder = None
        if reminder is None and (not deleted_marker or tomb_plan_stale):
            # 导入恢复的「仅提醒链接」待办（appointment_id=0）：接管它，
            # 否则会再建一条同名提醒，删就诊后留下幽灵（第八十轮）
            orphan_id = (
                int(orphan_reminder["id"])
                if orphan_reminder is not None else 0
            )
            if orphan_id:
                today = datetime.now().date()
                orphan_due = max(
                    followup_day - timedelta(days=1), today
                )
                orphan_note = " ".join(
                    part for part in (
                        f"复诊 {followup_date}",
                        visit.get("department") or "",
                        visit.get("doctor") or "",
                    ) if part
                )[:300]
                if store.adopt_orphan_followup_reminder(
                    orphan_id,
                    int(appointment["id"]),
                    orphan_due.strftime("%Y-%m-%d"),
                    orphan_note,
                    profile,
                    owner_visit_id=visit_id,
                ):
                    reminder = store.get_reminder(orphan_id)
        if reminder is None and deleted_marker and not tomb_plan_stale:
            # 用户主动删除过该预约的提醒：再次安排复诊不能绕过墓碑
            # 复活（与改期重建的墓碑口径一致），只恢复预约链接；
            # 旧计划墓碑已失效（tomb_plan_stale）时必须走新建分支，
            # 否则新计划会永久缺少待办提醒（第一百七十八轮 [4]）
            pass
        elif reminder is None:
            today = datetime.now().date()
            reminder_due = max(followup_day - timedelta(days=1), today)
            note = " ".join(
                part for part in (
                    f"复诊 {followup_date}",
                    visit.get("department") or "",
                    visit.get("doctor") or "",
                ) if part
            )[:300]
            reminder = store.add_reminder(
                title,
                reminder_due.strftime("%Y-%m-%d"),
                note,
                "",
                profile,
                0,
                0,
                "",
                0,
                0,
                int(appointment["id"]),
            )
            reminder_created = True

        linked = store.set_visit_followup_links(
            visit_id, appointment["id"],
            reminder["id"] if reminder is not None else 0,
        )
        if not linked:
            # 就诊在安排期间被删除：回滚本次新建的预约/提醒，
            # 避免留下无主预约与待办提醒
            if reminder_created:
                # 回滚本次新建提醒：系统清理不能写成用户 opt-out
                store.delete_reminder(
                    reminder["id"], record_tombstone=False
                )
            if appointment_created:
                store.delete_appointment(appointment["id"])
            raise HTTPException(status_code=404, detail="记录不存在")
        return {
            "appointment": appointment,
            "appointment_created": appointment_created,
            "reminder": reminder,
            "reminder_created": reminder_created,
        }


@app.post("/api/visits/{visit_id}/schedule-followup")
async def schedule_visit_followup(visit_id: SafeIntPath):
    """按就诊记录的下次复诊日期创建预约，并生成提前 1 天提醒。"""
    from memory import get_session_store

    store = get_session_store()
    visit = await asyncio.to_thread(store.get_visit_record, int(visit_id))
    if visit is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    followup_date = str(visit.get("next_followup_date") or "")[:10]
    if followup_date:
        try:
            followup_day = datetime.strptime(
                followup_date, "%Y-%m-%d"
            ).date()
        except ValueError:
            followup_day = None
        if followup_day is not None and followup_day < datetime.now().date():
            # 过去日期的「待就诊」预约不会出现在待就诊列表，却会
            # 抑制逾期复诊提示：先请用户更新复诊日期
            raise HTTPException(
                status_code=400,
                detail="下次复诊日期已过期，请先更新复诊日期",
            )
    result = await asyncio.to_thread(
        _schedule_followup_sync, store, int(visit_id)
    )
    await record_audit("visit.followup", str(visit_id))
    return {"ok": True, **result}


@app.delete("/api/visits/{visit_id}")
async def delete_visit(visit_id: SafeIntPath):
    """删除一条就诊记录。"""
    from memory import get_session_store

    store = get_session_store()

    def _locked_delete():
        with _VISIT_FOLLOWUP_LOCK:
            current = store.get_visit_record(visit_id)
            if current is None:
                return False
            return store.delete_visit_record(visit_id)

    ok = await asyncio.to_thread(_locked_delete)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await asyncio.to_thread(store.detach_attachments, "visit", visit_id)
    await record_audit("visit.delete", str(visit_id))
    return {"ok": True, "id": visit_id}


@app.get("/api/visits/export.csv")
async def export_visits_csv(
    profile: Optional[str] = None,
    days: int = 0,
    q: str = "",
):
    """导出就诊记录 CSV（带 BOM）。"""
    import csv
    import io

    from memory import get_session_store

    days = max(0, min(int(days or 0), 3650))
    items = await asyncio.to_thread(
        get_session_store().list_visit_records,
        profile, days, q, 100000,
    )
    rows = [[
        "就诊日期", "患者档案", "科室", "医生", "机构", "诊断",
        "医嘱", "处方", "下次复诊", "备注", "ID",
    ]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("visit_date", "")),
            csv_safe_cell(item.get("profile", "")),
            csv_safe_cell(item.get("department", "")),
            csv_safe_cell(item.get("doctor", "")),
            csv_safe_cell(item.get("facility", "")),
            csv_safe_cell(item.get("diagnosis", "")),
            csv_safe_cell(item.get("advice", "")),
            csv_safe_cell(item.get("prescription", "")),
            csv_safe_cell(item.get("next_followup_date", "")),
            csv_safe_cell(item.get("note", "")),
            int(item.get("id") or 0),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = f"medix-visits-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


#: 慢病模板：匹配疾病后一键生成复查计划与指标目标
CHRONIC_CARE_TEMPLATES = (
    {
        "key": "hypertension",
        "name": "高血压",
        "keywords": ("高血压",),
        "icd10_prefixes": ("I10", "I11", "I12", "I13", "I15"),
        "care_items": (
            ("血脂", 180),
            ("肾功能与电解质", 180),
            ("尿常规", 180),
            ("眼底检查", 365),
        ),
        "targets": (("bp", 130, 80),),
    },
    {
        "key": "diabetes",
        "name": "糖尿病",
        "keywords": ("糖尿病",),
        "icd10_prefixes": ("E10", "E11", "E13", "E14"),
        "care_items": (
            ("糖化血红蛋白", 90),
            ("尿微量白蛋白/肌酐比", 180),
            ("血脂", 180),
            ("眼底检查", 365),
            ("足部检查", 365),
        ),
        # 不创建无情境区分的血糖目标：空腹 7.0 会把正常餐后血糖判为
        # 超标，并屏蔽分情境的血糖提示；由健康提示按情境判定
        "targets": (),
    },
    {
        "key": "ckd",
        "name": "慢性肾脏病",
        "keywords": ("慢性肾脏病", "肾功能不全", "CKD"),
        "icd10_prefixes": ("N18",),
        "care_items": (
            ("血肌酐与 eGFR", 90),
            ("尿蛋白定量", 90),
            ("电解质", 90),
            ("血脂", 180),
        ),
        "targets": (("bp", 130, 80),),
    },
    {
        "key": "dyslipidemia",
        "name": "血脂异常",
        "keywords": ("血脂异常", "高脂血症", "高血脂"),
        "icd10_prefixes": ("E78",),
        "care_items": (
            ("血脂", 180),
            ("肝功能", 180),
        ),
        "targets": (),
    },
)


def _condition_template(
    condition: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """按疾病名称关键字或 ICD-10 前缀匹配慢病模板。"""
    name = str(condition.get("name") or "")
    icd10 = str(condition.get("icd10") or "").strip().upper()
    for template in CHRONIC_CARE_TEMPLATES:
        if any(word in name for word in template["keywords"]):
            return template
        if icd10 and any(
            icd10.startswith(prefix)
            for prefix in template["icd10_prefixes"]
        ):
            return template
    return None


def _annotate_condition_template(
    item: Dict[str, Any],
) -> Dict[str, Any]:
    """为慢病记录补充前端识别模板用的字段。"""
    template = _condition_template(item)
    item["template_key"] = template["key"] if template else ""
    item["template_name"] = template["name"] if template else ""
    return item


@app.get("/api/conditions")
async def list_conditions(
    profile: Optional[str] = None,
    active_only: bool = False,
    status: Optional[str] = None,
    limit: int = 1000,
    q: str = "",
):
    """慢病/健康问题清单（可按档案、状态筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 1000), 100000))
    try:
        items = await asyncio.to_thread(
            get_session_store().list_conditions,
            profile, active_only, status, limit, q=q,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    items = [_annotate_condition_template(item) for item in items]
    return {"conditions": items}


@app.post("/api/conditions")
async def add_condition(request: ConditionRequest):
    """新增一条慢病/健康问题。"""
    from memory import get_session_store

    try:
        item = await asyncio.to_thread(
            get_session_store().add_condition,
            request.profile,
            request.name,
            request.icd10,
            request.diagnosed_at,
            request.status,
            request.severity,
            request.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit("condition.create", str(item["id"]))
    return {
        "ok": True,
        "condition": _annotate_condition_template(item),
    }


@app.patch("/api/conditions/{condition_id}")
async def update_condition(
    condition_id: SafeIntPath, request: ConditionUpdateRequest
):
    """部分更新一条慢病/健康问题。"""
    from memory import get_session_store

    store = get_session_store()
    existing = await asyncio.to_thread(store.get_condition, condition_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    fields = _patch_payload(request)
    try:
        item = await asyncio.to_thread(
            store.update_condition, condition_id, **fields
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("condition.update", str(item["id"]))
    return {
        "ok": True,
        "condition": _annotate_condition_template(item),
    }


def _apply_condition_template_sync(
    store, condition_id: int
) -> Dict[str, Any]:
    """串行完成模板检查与插入，避免并发重复生成复查计划。"""
    with _TEMPLATE_APPLY_LOCK:
        condition = store.get_condition(condition_id)
        if condition is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        template = _condition_template(condition)
        if template is None:
            raise HTTPException(
                status_code=400, detail="该慢病暂无可用模板"
            )
        profile = condition.get("profile") or ""

        existing = store.list_care_items(
            profile, True, False, 100000
        )
        existing_titles = {
            str(row.get("title") or "") for row in existing
        }
        today = datetime.now().date()
        created_items = []
        skipped_titles = []
        for title, interval in template["care_items"]:
            if title in existing_titles:
                skipped_titles.append(title)
                continue
            item = store.add_care_item(
                profile,
                title,
                interval,
                "",
                (today + timedelta(days=interval)).strftime("%Y-%m-%d"),
                f"慢病模板：{condition.get('name') or template['name']}",
                True,
            )
            created_items.append(item)
            existing_titles.add(title)

        targets = store.list_metric_targets(profile)
        existing_metrics = {row.get("metric") for row in targets}
        created_targets = []
        skipped_targets = []
        for metric, value1, value2 in template["targets"]:
            if metric in existing_metrics:
                skipped_targets.append(metric)
                continue
            target = store.set_metric_target(
                profile, metric, value1, value2
            )
            if target is not None:
                created_targets.append(target)

        return {
            "template": template["name"],
            "care_items_created": created_items,
            "care_items_skipped": skipped_titles,
            "targets_created": created_targets,
            "targets_skipped": skipped_targets,
        }


@app.post("/api/conditions/{condition_id}/apply-template")
async def apply_condition_template(condition_id: SafeIntPath):
    """按慢病类型一键生成复查计划与指标目标；已有项目自动跳过。"""
    from memory import get_session_store

    result = await asyncio.to_thread(
        _apply_condition_template_sync,
        get_session_store(),
        int(condition_id),
    )
    await record_audit("condition.template", str(condition_id))
    return {"ok": True, **result}


@app.delete("/api/conditions/{condition_id}")
async def delete_condition(condition_id: SafeIntPath):
    """删除一条慢病/健康问题。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_condition, condition_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(store.delete_condition, condition_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("condition.delete", str(condition_id))
    return {"ok": True, "id": condition_id}


@app.get("/api/conditions/export.csv")
async def export_conditions_csv(
    profile: Optional[str] = None,
    active_only: bool = False,
    status: Optional[str] = None,
    q: str = "",
):
    """导出慢病/健康问题 CSV（带 BOM），支持状态与关键字筛选。"""
    import csv
    import io

    from memory import get_session_store

    try:
        items = await asyncio.to_thread(
            get_session_store().list_conditions,
            profile, active_only, status, 100000, q=q,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    status_labels = {
        "active": "管理中",
        "controlled": "已控制",
        "resolved": "已痊愈",
    }
    severity_labels = {
        "mild": "轻度",
        "moderate": "中度",
        "severe": "重度",
    }
    rows = [[
        "疾病/健康问题", "患者档案", "ICD-10", "确诊日期",
        "状态", "严重程度", "备注", "ID",
    ]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("name", "")),
            csv_safe_cell(item.get("profile", "")),
            csv_safe_cell(item.get("icd10", "")),
            csv_safe_cell(item.get("diagnosed_at", "")),
            status_labels.get(item.get("status") or "", ""),
            severity_labels.get(item.get("severity") or "", ""),
            csv_safe_cell(item.get("note", "")),
            int(item.get("id") or 0),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = f"medix-conditions-{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/symptoms")
async def list_symptoms(
    profile: Optional[str] = None,
    limit: int = 100,
    days: int = 0,
    offset: int = 0,
):
    """症状记录（按记录时间倒序，可按档案与最近天数筛选）。"""
    from memory import get_session_store

    limit = max(1, min(int(limit or 100), 100000))
    days = max(0, min(int(days or 0), 3650))
    offset = _bounded_offset(offset)
    items = await asyncio.to_thread(
        get_session_store().list_symptoms, profile, limit, days, offset
    )
    return {"symptoms": items}


@app.get("/api/symptoms/export.csv")
async def export_symptoms_csv(
    profile: Optional[str] = None,
    days: int = 0,
):
    """导出症状日记 CSV（带 BOM），可按档案与最近天数筛选。"""
    import csv
    import io

    from memory import get_session_store

    days = max(0, min(int(days or 0), 3650))
    items = await asyncio.to_thread(
        get_session_store().list_symptoms, profile, 100000, days
    )

    rows = [["记录时间", "患者档案", "症状", "程度", "备注"]]
    for item in reversed(items):
        rows.append([
            item.get("recorded_at", ""),
            csv_safe_cell(item.get("profile", "")),
            csv_safe_cell(item.get("symptom", "")),
            int(item.get("severity") or 0),
            csv_safe_cell(item.get("note", "")),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "\ufeff" + buffer.getvalue()
    filename = f"medix-symptoms-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/symptoms/import")
async def import_symptoms_csv(request: Request, file: UploadFile = File(...)):
    """从导出的 CSV 格式导入症状记录，重复记录自动跳过。"""
    import csv
    import io

    from memory import get_session_store

    if _request_content_length(request) > 5 * 1024 * 1024 + 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="CSV 文件为空")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV 编码无法识别")

    reader = csv.DictReader(io.StringIO(text))
    try:
        fieldnames = reader.fieldnames
    except csv.Error as e:
        logger.warning(f"CSV 表头解析失败: {e}")
        raise HTTPException(
            status_code=400, detail="CSV 格式错误，请检查表头。"
        )
    if not fieldnames:
        raise HTTPException(status_code=400, detail="CSV 缺少表头")

    field_alias = {
        "记录时间": "recorded_at",
        "时间": "recorded_at",
        "患者档案": "profile",
        "档案": "profile",
        "症状": "symptom",
        "程度": "severity",
        "严重程度": "severity",
        "备注": "note",
    }

    records = []
    invalid = 0
    try:
        csv_rows = list(reader)
    except csv.Error as e:
        logger.warning(f"CSV 解析失败: {e}")
        raise HTTPException(status_code=400, detail="CSV 格式错误，请检查文件内容。")

    for row in csv_rows:
        mapped = {}
        for key, value in row.items():
            if not key:
                continue
            name = key.strip()
            mapped[field_alias.get(name, name)] = csv_restore_cell(value).strip()

        symptom = mapped.get("symptom", "")
        if not symptom:
            invalid += 1
            continue
        severity_text = mapped.get("severity", "")
        if severity_text == "":
            invalid += 1
            continue
        try:
            severity = int(severity_text)
        except (TypeError, ValueError):
            invalid += 1
            continue
        if severity < 0 or severity > 10:
            invalid += 1
            continue
        recorded_at = mapped.get("recorded_at", "")
        if not recorded_at:
            invalid += 1
            continue

        records.append({
            "profile": mapped.get("profile", ""),
            "symptom": symptom,
            "severity": severity,
            "recorded_at": recorded_at,
            "note": mapped.get("note", ""),
        })

    if not records:
        raise HTTPException(
            status_code=400,
            detail=f"没有可导入的症状记录（无效 {invalid} 行）",
        )

    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), {"symptoms": records}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    imported = int(result.get("symptoms", 0))
    store_invalid = int(result.get("invalid", 0))
    invalid += store_invalid
    await record_audit(
        "symptom.import",
        detail=f"imported={imported} invalid={invalid}",
    )
    return {
        "ok": True,
        "imported": imported,
        "skipped": max(0, len(records) - imported - store_invalid),
        "invalid": invalid,
    }


@app.post("/api/symptoms")
async def add_symptom(request: SymptomRequest):
    """新增一条症状记录。"""
    from memory import get_session_store

    item = await asyncio.to_thread(
        get_session_store().add_symptom,
        request.profile,
        request.symptom,
        request.severity,
        request.recorded_at,
        request.note,
    )
    if item is None:
        raise HTTPException(status_code=400, detail="症状内容或程度不正确")
    await record_audit(
        "symptom.create", str(item["id"]), item["recorded_at"]
    )
    return {"ok": True, "symptom": item}


@app.patch("/api/symptoms/{symptom_id}")
async def update_symptom(symptom_id: SafeIntPath, request: SymptomUpdateRequest):
    """部分更新一条症状记录；未提供的字段保持原值。"""
    from memory import get_session_store

    store = get_session_store()
    if (
        "recorded_at" in request.model_fields_set
        and not str(request.recorded_at or "").strip()
    ):
        raise HTTPException(status_code=400, detail="记录时间不能为空")

    # 读-改-写放在存储层事务内完成，避免两个标签页同时编辑时互相覆盖
    item = await asyncio.to_thread(
        store.update_symptom_partial,
        symptom_id,
        **_patch_payload(request),
    )
    if item is None:
        if await asyncio.to_thread(store.get_symptom, symptom_id) is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        raise HTTPException(status_code=400, detail="症状内容或时间不正确")
    await record_audit(
        "symptom.update", str(item["id"])
    )
    return {"ok": True, "symptom": item}


@app.delete("/api/symptoms/{symptom_id}")
async def delete_symptom(symptom_id: SafeIntPath):
    """删除一条症状记录。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(store.get_symptom, symptom_id)
    if item is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    ok = await asyncio.to_thread(store.delete_symptom, symptom_id)
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    # 旧版本审计 target 形如「id·症状」，删除时清理症状文本
    await asyncio.to_thread(
        store.redact_audit_targets,
        ["symptom.create", "symptom.update", "symptom.delete"],
        f"{item['id']}·",
        str(item["id"]),
    )
    await record_audit("symptom.delete", str(item["id"]))
    return {"ok": True, "id": symptom_id}


@app.get("/api/metrics/latest")
async def latest_metrics(profile: Optional[str] = None, days: int = 0):
    """每种指标类型最新的一条记录（可按档案与最近天数筛选）。"""
    from memory import get_session_store

    days = max(0, min(int(days or 0), 3650))
    items = await asyncio.to_thread(
        get_session_store().latest_metrics, profile, days
    )
    from memory.session_store import critical_metric_alerts

    for item in items:
        item["critical_alerts"] = critical_metric_alerts(
            item.get("metric"), item.get("value1"), item.get("value2")
        )
    return {"metrics": items}


def _latest_vaccination_ids(vaccinations: List[Dict[str, Any]]) -> set:
    """返回每个 (档案, 疫苗) 最新一剂的记录 id。

    多剂次疫苗完成后，旧剂次的 next_due 不代表仍需补种；逾期与下一剂
    只应看最新一剂。
    """
    latest: Dict[tuple, tuple] = {}
    today_key = datetime.now().strftime("%Y-%m-%d")
    for item in vaccinations:
        if str(item.get("vaccinated_at") or "")[:10] > today_key:
            # 未来接种不能成为最新一剂（第一百四十九轮 [14]）
            continue
        name = str(item.get("vaccine_name") or "")
        if not name:
            continue
        key = (item.get("profile") or "", name)
        try:
            item_id = int(item.get("id") or 0)
        except (TypeError, ValueError, OverflowError):
            item_id = 0
        rank = (str(item.get("vaccinated_at") or ""), item_id)
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, item_id)
    return {entry[1] for entry in latest.values()}


async def _weekly_report_impl(
    profile: Optional[str] = None,
    days: int = 7,
    max_days: int = 90,
    include_previous: bool = True,
):
    """近 N 天健康小结：指标、症状、用药打卡、会诊与待办提醒汇总。

    include_previous=False 时只加载本期数据，供 insights/dossier 等
    不展示环比的使用方减少查询与聚合开销。
    """
    from datetime import timedelta

    from memory import get_session_store

    days = max(1, min(int(days or 7), int(max_days or 90)))
    window_days = days * 2 if include_previous else days
    store = get_session_store()
    now = datetime.now()
    end = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    raw_metrics = await asyncio.to_thread(
        store.list_metrics, profile, None, 100000, window_days
    )
    metrics = [
        item for item in raw_metrics
        if start <= str(item.get("measured_at") or "")[:10] <= end
    ]
    prev_start = (
        now - timedelta(days=days * 2 - 1)
    ).strftime("%Y-%m-%d")
    previous_metrics = [
        item for item in raw_metrics
        if prev_start <= str(item.get("measured_at") or "")[:10] < start
    ]
    raw_symptoms = await asyncio.to_thread(
        store.list_symptoms, profile, 100000, window_days
    )
    symptoms = [
        item for item in raw_symptoms
        if start <= str(item.get("recorded_at") or "")[:10] <= end
    ]
    previous_symptoms = [
        item for item in raw_symptoms
        if prev_start <= str(item.get("recorded_at") or "")[:10] < start
    ]
    previous_severity_total = sum(
        int(item.get("severity") or 0) for item in previous_symptoms
    )
    medications = await asyncio.to_thread(
        store.list_medications, profile, False, 100000
    )
    raw_logs = await asyncio.to_thread(
        store.list_medication_logs, None, profile, 100000, 0, window_days
    )
    logs = [
        item for item in raw_logs
        if start <= str(item.get("taken_at") or "")[:10] <= end
    ]
    previous_logs = [
        item for item in raw_logs
        if prev_start <= str(item.get("taken_at") or "")[:10] < start
    ]
    taken_logs = [item for item in logs if not item.get("skipped")]
    skip_logs = [item for item in logs if item.get("skipped")]
    previous_taken_logs = [
        item for item in previous_logs if not item.get("skipped")
    ]
    previous_skip_logs = [
        item for item in previous_logs if item.get("skipped")
    ]
    session_window_start = prev_start if include_previous else start
    raw_sessions = await asyncio.to_thread(
        store.list_sessions_for_timeline,
        profile, session_window_start, f"{end}T23:59:59", 100000,
        by_updated=True,
    )
    from memory.session_store import is_deleted_profile_session

    raw_sessions = [
        item for item in raw_sessions
        if not is_deleted_profile_session(item.get("tags") or [])
    ]
    sessions = [
        item for item in raw_sessions
        if int(item.get("message_count") or 0) > 0
        and start <= str(
            item.get("updated_at") or item.get("created_at") or ""
        )[:10] <= end
    ]
    previous_sessions = [
        item for item in raw_sessions
        if int(item.get("message_count") or 0) > 0
        # 上一周期归属：创建于上期的会话计入上期；创建更早、仅在
        # 上期内续聊过的会话同样计入（按本次取数窗口的活动时间），
        # 否则续聊会被算作凭空新增，环比结论失真。
        # include_previous=False 时不读取上一周期数据，续聊会话
        # 不能因 created_at 在上期而被计入 prev_count
        # （第一百七十八轮 [23]）
        and (
            prev_start <= str(
                item.get("created_at") or item.get("updated_at") or ""
            )[:10] < start
            or (
                str(item.get("created_at") or "")[:10] < prev_start
                and prev_start <= str(
                    item.get("updated_at") or ""
                )[:10] < start
            )
        )
    ] if include_previous else []
    if include_previous:
        # 上一周期真实会诊活动还可能是「创建更早的会话在本期续聊过」：
        # updated_at 被刷新到本期后 created/updated 判断看不到上期消息，
        # 按消息日期补一层，避免长期会话每周都被当成凭空新增
        previous_session_ids = await asyncio.to_thread(
            store.session_ids_with_messages, prev_start, start, profile
        )
        known_previous_ids = {
            str(item.get("id") or "") for item in previous_sessions
        }
        previous_session_ids -= known_previous_ids
        previous_sessions.extend(
            {"id": session_id} for session_id in previous_session_ids
        )
    # 第194轮复核 [R11]：当前周期同样按消息日期补齐会诊计数——旧备份
    # 导入的会话 updated_at 可能停在旧日期而消息在窗口内，否则会出现
    # consultations.count=0 与 risk=high 自相矛盾
    try:
        end_next_day = (
            datetime.strptime(end, "%Y-%m-%d").date()
            + timedelta(days=1)
        ).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        end_next_day = f"{end}~"
    message_session_ids = await asyncio.to_thread(
        store.session_ids_with_messages, start, end_next_day, profile
    )
    known_session_ids = {
        str(item.get("id") or "") for item in sessions
    }
    for message_session_id in message_session_ids:
        if message_session_id not in known_session_ids:
            sessions.append({"id": message_session_id})
    risk_level = ""
    risk_profiles: List[Dict[str, str]] = []
    # 第194轮 [14]：风险答复按消息 created_at 取窗口，旧备份导入的会话
    # 可能 updated_at 在窗口外而风险答复在窗口内；R11 已按消息日期把
    # 这些会话补进 sessions，这里保留 sessions 门控既覆盖该场景又避免
    # 无任何会诊时为单档案跑全历史风险查询（第194轮复核 [S12]）
    if profile is not None and sessions:
        profile_key = _normalized_profile_key(profile)
        risk_answers = await asyncio.to_thread(
            store.recent_risk_answers, start
        )
        # 取窗口内最近一条可解析的分级答复：普通追问里的「紧急
        # 就医」不能把同窗口内真正的高危评估整体掩盖
        risk_level = str(
            _latest_parseable_risk(risk_answers, start, end)
            .get(profile_key, {})
            .get("risk")
            or ""
        )
    elif profile is None:
        # 家庭范围：汇总每位成员最近一次会诊的风险，健康提示不能漏报
        risk_answers = await asyncio.to_thread(
            store.recent_risk_answers, start
        )
        risk_order = {"low": 1, "medium": 2, "high": 3, "emergency": 4}
        for member_key, info in _latest_parseable_risk(
            risk_answers, start, end
        ).items():
            level = str(info.get("risk") or "")
            if not level:
                continue
            member = member_key or "未指定"
            risk_profiles.append({"profile": member, "risk": level})
            if risk_order.get(level, 0) > risk_order.get(risk_level, 0):
                risk_level = level
    pending_reminders = await asyncio.to_thread(
        store.list_reminders, False, None
    )
    if profile is not None:
        profile_key = _normalized_profile_key(profile)
        reminders = [
            item for item in pending_reminders
            if (item.get("profile") or "") == profile_key
        ]
    else:
        reminders = pending_reminders

    raw_targets = await asyncio.to_thread(store.list_metric_targets, None)
    target_map: dict = {}
    if profile is not None:
        profile_key = _normalized_profile_key(profile)
        target_map = {
            (item.get("profile") or "", item["metric"]): item
            for item in raw_targets
            if (item.get("profile") or "") == profile_key
            and isinstance(item, dict)
            and item.get("metric")
        }

    from memory.session_store import (
        DAILY_ACCUMULATING_METRICS,
        METRIC_TYPES,
        adherence_rate,
        critical_metric_alerts,
        expected_doses_for_period,
        metric_context_label,
        metric_over_target,
    )

    # 家庭范围不能因“跨成员不可合并”就整体丢弃目标/血糖判断：
    # 按成员分别与各自目标比较，避免家庭首页显示虚假的 all_clear
    member_metric_alerts: List[Dict[str, Any]] = []
    member_glucose_alerts: List[Dict[str, Any]] = []
    member_metric_targets: List[Dict[str, Any]] = []
    if profile is None:
        family_target_map = {
            (item.get("profile") or "", item["metric"]): item
            for item in raw_targets
            if isinstance(item, dict) and item.get("metric")
        }
        member_metric_targets = [
            {
                "profile": member,
                "metric": metric,
                "value1": target.get("value1"),
                "value2": target.get("value2"),
            }
            for (member, metric), target in family_target_map.items()
        ]
        member_groups: Dict[tuple, Dict[str, Any]] = {}
        glucose_groups: Dict[str, Dict[str, Any]] = {}
        family_daily: Dict[tuple, Dict[str, list]] = {}
        for item in metrics:
            member = str(item.get("profile") or "")
            metric = str(item.get("metric") or "")
            target = family_target_map.get((member, metric))
            if (
                target is not None
                and metric in DAILY_ACCUMULATING_METRICS
            ):
                day = str(item.get("measured_at") or "")[:10]
                if day:
                    day_entry = family_daily.setdefault(
                        (member, metric), {}
                    ).setdefault(day, [0.0, 0])
                    try:
                        day_entry[0] += float(item.get("value1") or 0)
                    except (TypeError, ValueError):
                        pass
                    day_entry[1] += 1
            if (
                target is not None
                and metric not in DAILY_ACCUMULATING_METRICS
            ):
                entry = member_groups.setdefault(
                    (member, metric),
                    {
                        "count": 0, "over": 0,
                        "target": target, "latest": item,
                        "peak1": 0.0, "peak2": 0.0,
                        "min1": None,
                    },
                )
                entry["count"] += 1
                try:
                    peak1 = float(item.get("value1") or 0)
                except (TypeError, ValueError):
                    peak1 = 0.0
                entry["peak1"] = max(entry["peak1"], peak1)
                entry["min1"] = (
                    peak1
                    if entry.get("min1") is None
                    else min(float(entry["min1"]), peak1)
                )
                if item.get("value2") is not None:
                    try:
                        peak2 = float(item["value2"])
                    except (TypeError, ValueError):
                        peak2 = 0.0
                    entry["peak2"] = max(entry["peak2"], peak2)
                try:
                    over_target = metric_over_target(
                        metric, item.get("value1"),
                        item.get("value2"), target,
                    )
                except (TypeError, ValueError):
                    over_target = False
                if over_target:
                    entry["over"] += 1
            if metric == "glucose":
                group = glucose_groups.setdefault(
                    member, {
                        "fasting": [0.0, 0],
                        "postprandial": [0.0, 0],
                        "random": [0.0, 0],
                    },
                )
                try:
                    value = float(item.get("value1") or 0)
                except (TypeError, ValueError):
                    value = 0.0
                context = str(item.get("context") or "unspecified")
                if context in ("fasting", "unspecified"):
                    group["fasting"][0] += value
                    group["fasting"][1] += 1
                elif context == "postprandial":
                    group["postprandial"][0] += value
                    group["postprandial"][1] += 1
                elif context in ("bedtime", "random"):
                    group["random"][0] += value
                    group["random"][1] += 1
        for (member, metric), entry in sorted(member_groups.items()):
            if not entry["over"]:
                continue
            target = entry["target"]
            latest = entry["latest"]
            label, default_unit, _ = METRIC_TYPES.get(
                metric, (metric, "", (0, 0))
            )
            member_metric_alerts.append({
                "profile": member,
                "metric": metric,
                "over": entry["over"],
                "count": entry["count"],
                "unit": latest.get("unit") or default_unit,
                "latest1": latest.get("value1"),
                "latest2": latest.get("value2"),
                "peak1": entry.get("peak1"),
                "peak2": entry.get("peak2"),
                "min1": entry.get("min1"),
                "target1": target.get("value1"),
                "target2": target.get("value2"),
            })
        today_key = now.strftime("%Y-%m-%d")
        for (member, metric), days_map in sorted(family_daily.items()):
            target = family_target_map.get((member, metric))
            if target is None or not days_map:
                continue
            day_key = (
                today_key if today_key in days_map else max(days_map)
            )
            total, day_count = days_map[day_key]
            try:
                target_value = float(target.get("value1") or 0)
            except (TypeError, ValueError):
                continue
            if round(total, 1) >= target_value:
                continue
            label, default_unit, _ = METRIC_TYPES.get(
                metric, (metric, "", (0, 0))
            )
            member_metric_alerts.append({
                "profile": member,
                "metric": metric,
                "over": 1,
                "count": day_count,
                "unit": default_unit,
                "daily": True,
                "day": day_key,
                "total": round(total, 1),
                "target1": target.get("value1"),
                "target2": None,
                "latest1": None,
                "latest2": None,
            })
        for member, group in sorted(glucose_groups.items()):
            if family_target_map.get((member, "glucose")) is not None:
                over_entry = member_groups.get((member, "glucose"))
                if over_entry is not None and not over_entry["over"]:
                    # 已设置血糖目标且窗口内全部达标：达标情况由目标
                    # 卡片展示，通用阈值不能在同一首页再标「偏高」
                    # （与 family_overview 的 over_target 口径一致）；
                    # 有超标读数时保留目标告警与通用提示并存
                    continue
            fasting = group["fasting"]
            postprandial = group["postprandial"]
            random_group = group["random"]
            if fasting[1] and fasting[0] / fasting[1] >= 7:
                member_glucose_alerts.append({
                    "profile": member,
                    "kind": "fasting",
                    "avg": round(fasting[0] / fasting[1], 2),
                    "count": fasting[1],
                })
            elif postprandial[1] and (
                postprandial[0] / postprandial[1] >= 11.1
            ):
                member_glucose_alerts.append({
                    "profile": member,
                    "kind": "postprandial",
                    "avg": round(
                        postprandial[0] / postprandial[1], 2
                    ),
                    "count": postprandial[1],
                })
            elif random_group[1] and (
                random_group[0] / random_group[1] >= 11.1
            ):
                # 随机/睡前血糖同样按通用上限提示，不能静默为 all_clear
                member_glucose_alerts.append({
                    "profile": member,
                    "kind": "random",
                    "avg": round(
                        random_group[0] / random_group[1], 2
                    ),
                    "count": random_group[1],
                })

    member_bp_peaks: Dict[str, Dict[str, Any]] = {}
    grouped: dict = {}
    for item in metrics:
        entry = grouped.setdefault(item["metric"], {
            "metric": item["metric"],
            "unit": item.get("unit", ""),
            "count": 0,
            "sum1": 0.0,
            "sum2": 0.0,
            "with_second": 0,
            "max1": None,
            "max2": None,
            "peak": None,
            "peak2": None,
            "lowest": None,
            "latest": None,
            "earliest": None,
            "target": None,
            "within": 0,
        })
        entry["count"] += 1
        first_value = float(item["value1"])
        entry["sum1"] += first_value
        if entry["max1"] is None or first_value > entry["max1"]:
            entry["max1"] = first_value
            entry["peak"] = item
        if entry["lowest"] is None or first_value < float(
            entry["lowest"]["value1"]
        ):
            entry["lowest"] = item
        if item.get("value2") is not None:
            second_value = float(item["value2"])
            entry["sum2"] += second_value
            entry["with_second"] += 1
            if entry["max2"] is None or second_value > entry["max2"]:
                entry["max2"] = second_value
                entry["peak2"] = item
        if item["metric"] == "bp":
            member_key = str(item.get("profile") or "")
            member = member_bp_peaks.setdefault(
                member_key, {"peak": None, "peak2": None}
            )
            if (
                member["peak"] is None
                or first_value > float(member["peak"]["value1"])
            ):
                member["peak"] = item
            if item.get("value2") is not None:
                second_value = float(item["value2"])
                if (
                    member["peak2"] is None
                    or second_value
                    > float(member["peak2"]["value2"])
                ):
                    member["peak2"] = item
        if entry["latest"] is None:
            entry["latest"] = item
        measured_at = str(item.get("measured_at") or "")
        earliest_current = entry["earliest"]
        earliest_at = (
            str(earliest_current.get("measured_at") or "")
            if earliest_current is not None else ""
        )
        if earliest_current is None or (
            measured_at
            and (
                measured_at < earliest_at
                or (
                    # 同分钟多条记录：按自增 id 取较早一条，避免
                    # measured_at 严格小于判断把最新一条留作 earliest
                    # （第一百七十八轮 [16]）
                    measured_at == earliest_at
                    and int(item.get("id") or 0)
                    < int(earliest_current.get("id") or 0)
                )
            )
        ):
            entry["earliest"] = item
        target = target_map.get(
            (item.get("profile") or "", item["metric"])
        )
        if target is not None:
            entry["target"] = target
            if not metric_over_target(
                item["metric"], item["value1"], item.get("value2"), target
            ):
                entry["within"] += 1

    previous_grouped: dict = {}
    for item in previous_metrics:
        entry = previous_grouped.setdefault(item["metric"], {
            "count": 0,
            "sum1": 0.0,
            "sum2": 0.0,
            "with_second": 0,
        })
        entry["count"] += 1
        entry["sum1"] += float(item["value1"])
        if item.get("value2") is not None:
            entry["sum2"] += float(item["value2"])
            entry["with_second"] += 1
    previous_rows = {
        metric: {
            "prev_avg_value1": round(entry["sum1"] / entry["count"], 2),
            "prev_avg_value2": (
                round(entry["sum2"] / entry["with_second"], 2)
                if entry["with_second"] else None
            ),
        }
        for metric, entry in previous_grouped.items()
    }
    # 步数/饮水按自然日累计：两周的记录条数不同时，逐条均值差异
    # 不代表趋势（每天 2 次 3000 vs 1 次 6000 是同一总量），不输出
    # 「较上期」，避免误导
    for daily_metric in DAILY_ACCUMULATING_METRICS:
        if daily_metric in previous_rows:
            previous_rows[daily_metric]["prev_avg_value1"] = None
            previous_rows[daily_metric]["prev_avg_value2"] = None

    # 步数/饮水按自然日累计：给出今日累计与每日目标判定，
    # 单条记录不再直接与每日目标比较（家庭范围跨成员累计无意义）
    from memory.session_store import DAILY_ACCUMULATING_METRICS

    daily_metric_today: dict = {}
    daily_metric_days: dict = {}
    if profile is not None:
        today_key = now.strftime("%Y-%m-%d")
        for item in metrics:
            metric = item.get("metric") or ""
            if metric not in DAILY_ACCUMULATING_METRICS:
                continue
            day = str(item.get("measured_at") or "")[:10]
            amount = float(item.get("value1") or 0)
            if day:
                day_entry = daily_metric_days.setdefault(
                    metric, {}
                ).setdefault(day, {"total": 0.0, "count": 0})
                day_entry["total"] += amount
                day_entry["count"] += 1
            if day == today_key:
                daily = daily_metric_today.setdefault(
                    metric, {"total": 0.0, "count": 0}
                )
                daily["total"] += amount
                daily["count"] += 1

    latest_daily: dict = {}
    daily_metric_stats: dict = {}
    for metric, days_map in daily_metric_days.items():
        if not days_map:
            continue
        latest_day = max(days_map)
        latest_daily[metric] = {
            "day": latest_day,
            "total": round(days_map[latest_day]["total"], 1),
            "count": days_map[latest_day]["count"],
        }

    # 步数/饮水的平均/最高/最低按自然日合计口径：同日 4000+5000
    # 不能显示成「平均 4500」而当日累计 9000
    for metric, days_map in daily_metric_days.items():
        totals = [entry["total"] for entry in days_map.values()]
        if not totals:
            continue
        latest_day = max(days_map)
        daily_metric_stats[metric] = {
            "avg": round(sum(totals) / len(totals), 2),
            "max": round(max(totals), 1),
            "day_count": len(totals),
            "latest": {
                "value1": round(days_map[latest_day]["total"], 1),
                "value2": None,
                "measured_at": latest_day,
            },
        }

    metric_rows = [
        {
            "metric": entry["metric"],
            "unit": entry["unit"],
            "count": entry["count"],
            "avg_value1": (
                daily_metric_stats[entry["metric"]]["avg"]
                if entry["metric"] in daily_metric_stats
                else round(entry["sum1"] / entry["count"], 2)
            ),
            "avg_value2": (
                None if entry["metric"] in daily_metric_stats
                else (
                    round(entry["sum2"] / entry["with_second"], 2)
                    if entry["with_second"] else None
                )
            ),
            "max_value1": (
                daily_metric_stats[entry["metric"]]["max"]
                if entry["metric"] in daily_metric_stats
                else entry["max1"]
            ),
            "max_value2": (
                None if entry["metric"] in daily_metric_stats
                else entry["max2"]
            ),
            "lowest": (
                None if entry["metric"] in daily_metric_stats
                else entry["lowest"]
            ),
            "peak": (
                None if entry["metric"] in daily_metric_stats
                else entry["peak"]
            ),
            "peak2": (
                None if entry["metric"] in daily_metric_stats
                else entry["peak2"]
            ),
            "day_count": (
                daily_metric_stats[entry["metric"]]["day_count"]
                if entry["metric"] in daily_metric_stats
                else None
            ),
            "avg_basis": (
                "day" if entry["metric"] in daily_metric_stats
                else "record"
            ),
            "latest": (
                daily_metric_stats[entry["metric"]]["latest"]
                if entry["metric"] in daily_metric_stats
                else entry["latest"]
            ),
            "earliest": entry["earliest"],
            "target": entry["target"],
            "within_target": (
                entry["within"] if entry["target"] is not None else None
            ),
            "daily_total": (
                round(daily_metric_today[entry["metric"]]["total"], 1)
                if entry["metric"] in daily_metric_today
                and daily_metric_today[entry["metric"]]["count"]
                else None
            ),
            "daily_count": (
                daily_metric_today[entry["metric"]]["count"]
                if entry["metric"] in daily_metric_today else 0
            ),
            "daily_within_target": (
                round(
                    daily_metric_today[entry["metric"]]["total"], 1
                )
                >= float(entry["target"]["value1"])
                if entry["metric"] in daily_metric_today
                and daily_metric_today[entry["metric"]]["count"]
                and entry["target"] is not None
                else None
            ),
            "latest_daily_total": (
                latest_daily[entry["metric"]]["total"]
                if entry["metric"] in latest_daily else None
            ),
            "latest_daily_day": (
                latest_daily[entry["metric"]]["day"]
                if entry["metric"] in latest_daily else ""
            ),
            "latest_daily_count": (
                latest_daily[entry["metric"]]["count"]
                if entry["metric"] in latest_daily else 0
            ),
            "prev_avg_value1": previous_rows.get(
                entry["metric"], {}
            ).get("prev_avg_value1"),
            "prev_avg_value2": previous_rows.get(
                entry["metric"], {}
            ).get("prev_avg_value2"),
        }
        for entry in grouped.values()
    ]
    metric_rows.sort(key=lambda row: row["metric"])
    if profile is None:
        # 第179轮 [14]：家庭范围跨成员合并的平均/峰值/环比没有意义
        # （爸爸 160/100 会被妈妈正常读数稀释），只保留计数与
        # 成员级告警；均值类字段显式置空
        for row in metric_rows:
            for aggregate_key in (
                "avg_value1", "avg_value2", "max_value1", "max_value2",
                "lowest", "peak", "peak2", "latest", "earliest",
                "prev_avg_value1", "prev_avg_value2",
            ):
                if aggregate_key in row:
                    row[aggregate_key] = None

    symptom_counts: dict = {}
    severity_total = 0
    max_severity = 0
    for item in symptoms:
        name = item["symptom"]
        symptom_counts[name] = symptom_counts.get(name, 0) + 1
        severity = int(item.get("severity") or 0)
        severity_total += severity
        max_severity = max(max_severity, severity)
    symptom_top = [
        {"symptom": name, "count": count}
        for name, count in sorted(
            symptom_counts.items(), key=lambda pair: (-pair[1], pair[0])
        )[:5]
    ]
    severe_items = []
    seen_severe = set()
    family_severe_scope = profile is None
    severe_candidates = []
    for item in sorted(
        symptoms,
        key=lambda row: (
            int(row.get("severity") or 0),
            str(row.get("recorded_at") or ""),
        ),
        reverse=True,
    ):
        severity = int(item.get("severity") or 0)
        name = str(item.get("symptom") or "")
        dedupe_key = (
            (str(item.get("profile") or ""), name)
            if family_severe_scope else name
        )
        if severity < 7 or not name or dedupe_key in seen_severe:
            continue
        seen_severe.add(dedupe_key)
        severe_candidates.append({
            "symptom": name,
            "severity": severity,
            "profile": item.get("profile") or "",
        })
    if family_severe_scope:
        # 家庭范围先保证每位成员至少一条重度症状，再用剩余按严重度补足：
        # 单个成员多条重度症状不能挤掉其他成员唯一的一条
        per_profile = {}
        for item in severe_candidates:
            profile_key = str(item.get("profile") or "")
            per_profile.setdefault(profile_key, item)
        ordered = list(per_profile.values())
        for item in severe_candidates:
            if item not in ordered:
                ordered.append(item)
        # 第179轮 [22]：家庭范围保留所有成员的重度症状，不在周报
        # 层硬截断 3 条；展示预算由健康提示按详情长度控制
        severe_items = ordered
    else:
        severe_items = severe_candidates[:3]

    active_meds = [item for item in medications if item.get("active")]
    meds_by_id = {item["id"]: item for item in medications}
    # 只有重新启用过的药物才需要剔除停用区间的旧打卡；
    # 普通药物允许补录早于开始日期的打卡
    med_start_by_id = {
        item["id"]: str(item.get("resumed_at") or "")[:40]
        for item in medications
    }
    doses_by_medication: dict = {}
    total_taken_doses = 0
    for log in taken_logs:
        start_text = med_start_by_id.get(log["medication_id"], "")
        if start_text and str(log.get("taken_at") or "") < start_text:
            # 旧疗程打卡不计入当前疗程依从率（完整时间戳，与家庭总览
            # 的 SQL 口径一致）
            continue
        # 第188轮 [20]：周报总打卡次数与逐药次数/依从率同口径，
        # 不再计入恢复用药前的旧疗程打卡
        total_taken_doses += 1
        key = log["medication_id"]
        entry = doses_by_medication.setdefault(key, {
            "medication_id": key,
            "name": log.get("medication_name") or "已删除药物",
            "dose": log.get("medication_dose") or "",
            "doses": 0,
        })
        entry["doses"] += 1
    for item in active_meds:
        if item["id"] not in doses_by_medication:
            doses_by_medication[item["id"]] = {
                "medication_id": item["id"],
                "name": item.get("name") or "",
                "dose": item.get("dose") or "",
                "doses": 0,
            }
    adherence_expected = 0
    adherence_taken = 0
    adherence_med_ids = set()
    today_stamp = now.strftime("%Y-%m-%d")
    for item in active_meds:
        started_text = str(
            item.get("started_at") or item.get("created_at") or ""
        )
        if (
            started_text[:10] == today_stamp
            and not str(item.get("resumed_at") or "")
        ):
            # 当天新开药不计入依从率与逐药期望：与家庭总览/健康提示
            # 同口径；当天重新启用的药按治疗窗照常计入
            # （第一百二十四轮 [10][15][16]）
            continue
        expected = expected_doses_for_period(
            item.get("frequency", ""),
            item.get("started_at") or item.get("created_at", ""),
            now,
            days,
            item.get("stopped_at") or "",
        )
        if expected:
            adherence_expected += expected
            adherence_med_ids.add(item["id"])
    for log in taken_logs:
        # 必要时/无法估算频次的药物只展示打卡，不进入依从率分子，
        # 否则会出现“按时药一次没吃但依从率 100%”的假象
        if log["medication_id"] not in adherence_med_ids:
            continue
        start_text = med_start_by_id.get(log["medication_id"], "")
        if start_text and str(log.get("taken_at") or "") < start_text:
            continue
        adherence_taken += 1
    # 第188轮复核 [11]：恢复用药前的旧疗程漏服日志与打卡日志同口径
    # 剔除，周报未服统计与家庭总览/用药接口一致
    skip_logs = [
        log for log in skip_logs
        if not (
            med_start_by_id.get(log["medication_id"], "")
            and str(log.get("taken_at") or "")
            < med_start_by_id.get(log["medication_id"], "")
        )
    ]
    skip_reason_counts: dict = {}
    for log in skip_logs:
        reason = str(log.get("skip_reason") or "other")
        skip_reason_counts[reason] = skip_reason_counts.get(reason, 0) + 1
    from memory.session_store import MEDICATION_SKIP_REASONS

    skip_reasons = [
        {
            "reason": reason,
            "label": MEDICATION_SKIP_REASONS.get(reason, reason),
            "count": count,
        }
        for reason, count in sorted(
            skip_reason_counts.items(), key=lambda pair: (-pair[1], pair[0])
        )[:3]
    ]
    skip_members: List[str] = []
    for item in sorted(
        skip_logs,
        key=lambda row: str(row.get("taken_at") or ""),
        reverse=True,
    ):
        display = str(item.get("profile") or "") or "未指定档案"
        if display not in skip_members:
            skip_members.append(display)
    skip_items = [
        {
            "medication_name": item.get("medication_name") or "已删除药物",
            "profile": item.get("profile") or "",
            "taken_at": item.get("taken_at") or "",
            "skip_reason": item.get("skip_reason") or "",
            "skip_reason_label": item.get("skip_reason_label") or "",
            "note": item.get("note") or "",
        }
        for item in sorted(
            skip_logs,
            key=lambda row: str(row.get("taken_at") or ""),
            reverse=True,
        )[:5]
    ]
    medication_rows = []
    for row in doses_by_medication.values():
        medication = meds_by_id.get(row["medication_id"])
        expected = None
        row_started = (
            str(
                medication.get("started_at")
                or medication.get("created_at") or ""
            )
            if medication is not None else ""
        )
        row_resumed = (
            str(medication.get("resumed_at") or "")
            if medication is not None else ""
        )
        skip_sample = bool(
            medication is not None
            and medication.get("active")
            and row_started[:10] == today_stamp
            and not row_resumed
        )
        if medication is not None and medication.get("active") and (
            not skip_sample
        ):
            expected = expected_doses_for_period(
                medication.get("frequency", ""),
                medication.get("started_at")
                or medication.get("created_at", ""),
                now,
                days,
                medication.get("stopped_at") or "",
            )
        row["expected"] = expected
        row["rate"] = (
            adherence_rate(row["doses"], expected) if expected else None
        )
        row["started_at"] = row_started
        row["resumed_at"] = row_resumed
        row["profile"] = (
            medication.get("profile") or "" if medication else ""
        )
        medication_rows.append(row)
    medication_rows.sort(key=lambda row: (-row["doses"], row["name"]))

    today = end
    horizon = (now + timedelta(days=7)).strftime("%Y-%m-%d")
    overdue = 0
    due_soon = 0
    for item in reminders:
        due = str(item.get("due_at") or "")[:10]
        if not due:
            continue
        if due < today:
            overdue += 1
        elif due <= horizon:
            due_soon += 1

    raw_labs = await asyncio.to_thread(
        store.list_lab_results, profile, None, None, window_days, 100000, 0
    )
    lab_results = [
        item for item in raw_labs
        if start <= str(item.get("tested_at") or "")[:10] <= end
    ]
    previous_labs = [
        item for item in raw_labs
        if prev_start <= str(item.get("tested_at") or "")[:10] < start
    ]
    abnormal_labs = [item for item in lab_results if item.get("abnormal")]
    from core.lab_values import STALE_AFTER_DAYS
    lab_stale_cutoff = (
        now - timedelta(days=STALE_AFTER_DAYS)
    ).strftime("%Y-%m-%d")
    critical_labs = [
        item for item in lab_results
        if item.get("critical")
        and (
            not str(item.get("tested_at") or "")[:10]
            or str(item.get("tested_at") or "")[:10] >= lab_stale_cutoff
        )
    ]
    previous_abnormal = [
        item for item in previous_labs if item.get("abnormal")
    ]
    lab_rows = [
        {
            "item": item.get("item", ""),
            "value": item.get("value"),
            "unit": item.get("unit", ""),
            "tested_at": item.get("tested_at", ""),
            "profile": item.get("profile", ""),
            "abnormal_low": bool(item.get("abnormal_low")),
            "abnormal_high": bool(item.get("abnormal_high")),
        }
        for item in sorted(
            abnormal_labs,
            key=lambda row: str(row.get("tested_at") or ""),
            reverse=True,
        )[:8]
    ]
    critical_lab_items = []
    for item in sorted(
        critical_labs,
        key=lambda row: str(row.get("tested_at") or ""),
        reverse=True,
    )[:5]:
        alert = (item.get("critical_alerts") or [{}])[0]
        critical_lab_items.append({
            "item": item.get("item", ""),
            "value": item.get("value"),
            "unit": item.get("unit", ""),
            "tested_at": item.get("tested_at", ""),
            "profile": item.get("profile", ""),
            "stale": bool(alert.get("stale")),
            "message": alert.get("message") or "",
        })

    vaccinations = await asyncio.to_thread(
        store.list_vaccinations, profile, 100000
    )
    vaccinations_in_period = [
        item for item in vaccinations
        if start <= str(item.get("vaccinated_at") or "")[:10] <= end
    ]
    latest_vaccination_ids = _latest_vaccination_ids(vaccinations)
    vaccine_overdue = [
        item for item in vaccinations
        if int(item.get("id") or 0) in latest_vaccination_ids
        and str(item.get("next_due") or "")[:10]
        and str(item.get("next_due") or "")[:10] < today
    ]
    vaccine_upcoming = [
        item for item in vaccinations
        if int(item.get("id") or 0) in latest_vaccination_ids
        and today <= str(item.get("next_due") or "")[:10] <= horizon
    ]

    appointments = await asyncio.to_thread(
        store.list_appointments, profile, None, False, 100000, 0
    )
    appointments_in_period = [
        item for item in appointments
        if start <= str(item.get("scheduled_at") or "")[:10] <= end
    ]
    appointments_done = [
        item for item in appointments_in_period
        if item.get("status") == "completed"
    ]
    appointments_upcoming = [
        item for item in appointments
        if item.get("status") == "upcoming"
        and today <= str(item.get("scheduled_at") or "")[:10] <= horizon
    ]
    appointments_overdue = [
        item for item in appointments
        if item.get("status") == "upcoming"
        and str(item.get("scheduled_at") or "")[:10] < today
    ]

    care_items = await asyncio.to_thread(
        store.list_care_items, profile, False, False, 100000
    )
    care_active = [item for item in care_items if item.get("active")]
    care_due_period = [
        item for item in care_active
        if start <= str(item.get("next_due_at") or "")[:10] <= end
    ]
    care_overdue = [
        item for item in care_active
        if str(item.get("next_due_at") or "")[:10] < today
    ]
    care_due_soon = [
        item for item in care_active
        if today <= str(item.get("next_due_at") or "")[:10] <= horizon
    ]
    care_completed = [
        item for item in care_items
        if start <= str(item.get("last_done_at") or "")[:10] <= end
    ]

    raw_visits = await asyncio.to_thread(
        store.list_visit_records, profile, window_days, "", 100000
    )
    # 复诊日期可能晚于就诊日期很多，统计复诊不能只看近 2×days 天的就诊
    followup_visits = await asyncio.to_thread(
        store.list_visit_records, profile, 0, "", 100000
    )
    visits = [
        item for item in raw_visits
        if start <= str(item.get("visit_date") or "")[:10] <= end
    ]
    previous_visits = [
        item for item in raw_visits
        if prev_start <= str(item.get("visit_date") or "")[:10] < start
    ]
    upcoming_followups = [
        item for item in followup_visits
        if today <= str(item.get("next_followup_date") or "")[:10]
        <= horizon
        and not item.get("followup_scheduled")
    ]
    overdue_followups = [
        item for item in followup_visits
        if str(item.get("next_followup_date") or "")[:10]
        and str(item.get("next_followup_date") or "")[:10] < today
        and not item.get("followup_scheduled")
    ]
    # “最近就诊”不能受 2×days 窗口限制：稍旧的记录也应作为最近一次展示
    latest_visit = next(
        (
            item for item in followup_visits
            if str(item.get("visit_date") or "")[:10] <= today
        ),
        None,
    )

    active_conditions = await asyncio.to_thread(
        store.list_conditions, profile, True, None, 100000
    )

    context_groups: dict = {}
    for item in metrics:
        metric = item.get("metric") or ""
        if metric not in ("bp", "glucose"):
            continue
        context_key = str(item.get("context") or "")
        entry = context_groups.setdefault(metric, {}).setdefault(
            context_key or "unspecified",
            {
                "context": context_key or "unspecified",
                "label": metric_context_label(metric, context_key) or "未指定",
                "count": 0,
                "sum1": 0.0,
                "sum2": 0.0,
                "with_second": 0,
            },
        )
        entry["count"] += 1
        entry["sum1"] += float(item.get("value1") or 0)
        if item.get("value2") is not None:
            entry["sum2"] += float(item.get("value2") or 0)
            entry["with_second"] += 1
    metric_contexts = {
        metric: [
            {
                "context": row["context"],
                "label": row["label"],
                "count": row["count"],
                "avg_value1": round(row["sum1"] / row["count"], 2),
                # 原始和随分组下发：阈值判定必须用未舍入均值，
                # 否则 6.99/7.0/7.0 会因 2 位舍入在单档案与家庭
                # 视图之间给出相反结论（第一百六十九轮 [15]）
                "sum_value1": row["sum1"],
                "avg_value2": (
                    round(row["sum2"] / row["with_second"], 2)
                    if row["with_second"] else None
                ),
            }
            for row in sorted(
                groups.values(), key=lambda row: row["context"]
            )
        ]
        for metric, groups in context_groups.items()
    }
    if profile is None:
        # 第179轮 [14]：分情境均值同样是跨成员混算，家庭范围不提供
        metric_contexts = {}

    critical_count = 0
    critical_items = []
    # 只有不指定档案（None）才是家庭范围；profile="" 是「未指定档案」
    # 这一独立视图，不能套用家庭成员文案与家庭专属逻辑
    family_scope = profile is None
    from core.lab_values import STALE_AFTER_DAYS

    stale_cutoff = (now - timedelta(days=STALE_AFTER_DAYS)).strftime(
        "%Y-%m-%d"
    )
    for item in metrics:
        measured_day = str(item.get("measured_at") or "")[:10]
        if measured_day and measured_day < stale_cutoff:
            # 超过有效期的陈旧读数不能当作当前危急值（与家庭总览/
            # 化验「结果较旧」口径一致）
            continue
        alerts = critical_metric_alerts(
            item.get("metric"), item.get("value1"), item.get("value2")
        )
        if not alerts:
            continue
        critical_count += 1
        if len(critical_items) < 5:
            label = METRIC_TYPES.get(
                item.get("metric"), (item.get("metric"), "", (0, 0))
            )[0]
            value = f"{float(item.get('value1') or 0):g}"
            if item.get("value2") is not None:
                value += f"/{float(item['value2']):g}"
            unit = item.get("unit") or ""
            text = f"{label} {value} {unit}".strip()
            if family_scope:
                member = str(item.get("profile") or "") or "未指定档案"
                text = f"{member}：{text}"
            critical_items.append(text)

    if family_scope:
        # 第185轮 [18]：家庭范围的连续记录不能把不同成员的记录日期并集
        # 当成同一个人的连续天数——逐成员计算后取当前连续最长的成员
        # 并附 by_member 明细
        recorded_by_profile = await asyncio.to_thread(
            store.recorded_days_by_profile, 3650
        )
        streaks_by_member = {
            str(name): _streak_info(list(days or []))
            for name, days in (recorded_by_profile or {}).items()
        }
        unassigned_days = await asyncio.to_thread(
            store.recorded_days, "", 3650
        )
        if unassigned_days:
            streaks_by_member[""] = _streak_info(list(unassigned_days))
        if streaks_by_member:
            best_name, best_streak = max(
                streaks_by_member.items(),
                key=lambda item: (
                    item[1]["current"],
                    item[1]["best"],
                    item[1]["days_last_30"],
                ),
            )
            streak = {
                **best_streak,
                "member": best_name,
                "by_member": streaks_by_member,
            }
        else:
            streak = _streak_info([])
    else:
        streak = _streak_info(
            await asyncio.to_thread(store.recorded_days, profile, 3650)
        )

    return {
        "profile": profile or "",
        "days": days,
        "start": start,
        "end": end,
        "metrics": {"count": len(metrics), "by_metric": metric_rows},
        "member_metric_alerts": member_metric_alerts,
        "member_glucose_alerts": member_glucose_alerts,
        "member_metric_targets": member_metric_targets,
        "member_bp_peaks": member_bp_peaks,
        "symptoms": {
            "count": len(symptoms),
            # 第180轮 [12]：家庭范围跨成员平均严重度会掩盖重度症状
            # 成员（与 metrics.by_metric 同策略），只保留计数与成员级
            # 派生；单档案视图照常返回均值
            "avg_severity": (
                None if family_scope else (
                    round(severity_total / len(symptoms), 1)
                    if symptoms else None
                )
            ),
            "max_severity": max_severity,
            # 第183轮 [18]：家庭范围跨成员合并的症状 Top 会把不同成员的
            # 次数算到同一个人头上，与平均严重度同策略不下发
            "top": [] if family_scope else symptom_top,
            "severe_items": severe_items,
            "prev_count": len(previous_symptoms),
            "prev_avg_severity": (
                None if family_scope else (
                    round(
                        previous_severity_total / len(previous_symptoms), 1
                    )
                    if previous_symptoms else None
                )
            ),
        },
        "medications": {
            "active": len(active_meds),
            "doses": total_taken_doses,
            "by_medication": medication_rows,
            # 第188轮复核 [8]：上期打卡数仍按上一窗口原始日志计数，
            # 不能用当前疗程 resumed_at 回溯裁剪（上期趋势会被清零）
            "prev_doses": len(previous_taken_logs),
            "skips": len(skip_logs),
            "prev_skips": len(previous_skip_logs),
            "skip_reasons": skip_reasons,
            "skip_members": skip_members,
            "skip_items": skip_items,
            "expired": sum(
                1 for item in active_meds if item.get("expired")
            ),
            "low_stock": sum(
                1 for item in active_meds if item.get("low_stock")
            ),
            "expiring": sum(
                1 for item in active_meds
                if item.get("expiring_soon") and not item.get("expired")
            ),
            "stock_items": [
                {
                    "profile": item.get("profile", ""),
                    "name": item.get("name", ""),
                    "expired": bool(item.get("expired")),
                    "low_stock": bool(item.get("low_stock")),
                }
                for item in active_meds
                if item.get("expired") or item.get("low_stock")
            ][:5],
            # 同一药物可同时过期且缺货：标题按药种去重计数
            "stock_alert_count": sum(
                1 for item in active_meds
                if item.get("expired") or item.get("low_stock")
            ),
            # 第180轮 [12]：家庭范围合计依从率会被高打卡成员稀释
            # （掩盖完全漏服的成员），只保留 by_medication 成员级明细
            "adherence": (
                None if family_scope else (
                    {
                        "expected": adherence_expected,
                        "taken": adherence_taken,
                        "rate": adherence_rate(
                            adherence_taken, adherence_expected
                        ),
                    }
                    if adherence_expected else None
                )
            ),
        },
        "reminders": {
            "pending": len(reminders),
            "overdue": overdue,
            "due_in_7_days": due_soon,
        },
        "consultations": {
            "count": len(sessions),
            "prev_count": len(previous_sessions),
            "risk": risk_level,
            "risk_profiles": risk_profiles,
        },
        "labs": {
            "count": len(lab_results),
            "abnormal": len(abnormal_labs),
            "critical": len(critical_labs),
            "critical_items": critical_lab_items,
            "prev_count": len(previous_labs),
            "prev_abnormal": len(previous_abnormal),
            "items": lab_rows,
        },
        "vaccinations": {
            "count": len(vaccinations_in_period),
            "overdue": len(vaccine_overdue),
            "overdue_items": [
                {
                    "vaccine_name": item.get("vaccine_name", ""),
                    "next_due": item.get("next_due", ""),
                    "profile": item.get("profile", ""),
                }
                for item in sorted(
                    vaccine_overdue,
                    key=lambda row: str(row.get("next_due") or ""),
                )[:5]
            ],
            "upcoming": [
                {
                    "vaccine_name": item.get("vaccine_name", ""),
                    # dose_number 是已接种的剂次；即将到期的是下一剂
                    "dose_number": item.get("dose_number"),
                    "next_dose_number": (
                        int(item.get("dose_number") or 1) + 1
                    ),
                    "next_due": item.get("next_due", ""),
                    "profile": item.get("profile", ""),
                }
                for item in sorted(
                    vaccine_upcoming,
                    key=lambda row: str(row.get("next_due") or ""),
                )[:5]
            ],
        },
        "care_plan": {
            "due_in_period": len(care_due_period),
            "completed": len(care_completed),
            "overdue": len(care_overdue),
            "due_in_7_days": len(care_due_soon),
            "items": [
                {
                    "title": item.get("title", ""),
                    "next_due_at": item.get("next_due_at", ""),
                    "profile": item.get("profile", ""),
                    "overdue": bool(item.get("overdue")),
                }
                for item in sorted(
                    care_overdue + care_due_soon,
                    key=lambda row: str(row.get("next_due_at") or ""),
                )[:5]
            ],
        },
        "appointments": {
            "in_period": len(appointments_in_period),
            "total": len(appointments),
            "completed": len(appointments_done),
            "overdue": len(appointments_overdue),
            "overdue_items": [
                {
                    "title": item.get("title", ""),
                    "scheduled_at": item.get("scheduled_at", ""),
                    "profile": item.get("profile", ""),
                }
                for item in sorted(
                    appointments_overdue,
                    key=lambda row: str(row.get("scheduled_at") or ""),
                )[:5]
            ],
            "upcoming": [
                {
                    "title": item.get("title", ""),
                    "scheduled_at": item.get("scheduled_at", ""),
                    "department": item.get("department", ""),
                    "doctor": item.get("doctor", ""),
                    "profile": item.get("profile", ""),
                }
                for item in sorted(
                    appointments_upcoming,
                    key=lambda row: str(row.get("scheduled_at") or ""),
                )[:5]
            ],
        },
        "visits": {
            "count": len(visits),
            "prev_count": len(previous_visits),
            "latest": (
                {
                    "visit_date": latest_visit.get("visit_date", ""),
                    "diagnosis": latest_visit.get("diagnosis", ""),
                    "department": latest_visit.get("department", ""),
                    "doctor": latest_visit.get("doctor", ""),
                    "next_followup_date": latest_visit.get(
                        "next_followup_date", ""
                    ),
                    "followup_scheduled": bool(
                        latest_visit.get("followup_scheduled")
                    ),
                    # 第183轮 [17]：家庭范围最近就诊来自哪一位成员
                    "profile": latest_visit.get("profile", ""),
                }
                if latest_visit else None
            ),
            # 展示列表截断为 5 条，但总数必须完整：健康提示按该计数
            # 生成「N 项」，不能让第 6 项及之后的成员静默消失
            "overdue_followup_count": len(overdue_followups),
            "overdue_followups": [
                {
                    "diagnosis": item.get("diagnosis", ""),
                    "profile": item.get("profile", ""),
                    "next_followup_date": item.get(
                        "next_followup_date", ""
                    ),
                }
                for item in sorted(
                    overdue_followups,
                    key=lambda row: str(
                        row.get("next_followup_date") or ""
                    ),
                )[:5]
            ],
            "upcoming_followups": [
                {
                    "diagnosis": item.get("diagnosis", ""),
                    "profile": item.get("profile", ""),
                    "next_followup_date": item.get(
                        "next_followup_date", ""
                    ),
                }
                for item in sorted(
                    upcoming_followups,
                    key=lambda row: str(row.get("next_followup_date") or ""),
                )[:5]
            ],
        },
        "conditions": {
            "active": len(active_conditions),
            # 第183轮 [18]：家庭范围慢病名单按成员混在一起会被读成同一人
            # 同时患多种病，仅保留总数（成员级提示在健康提示里按成员给出）
            "names": [] if family_scope else [
                item.get("name") for item in active_conditions[:5]
                if item.get("name")
            ],
        },
        "metric_contexts": metric_contexts,
        "critical_alerts": {
            "count": critical_count,
            "items": critical_items,
        },
        "streak": streak,
    }


HEALTH_INSIGHT_LEVEL_ORDER = {"danger": 0, "warning": 1, "info": 2, "ok": 3}


def _health_insight(
    key: str,
    level: str,
    title: str,
    detail: str = "",
    action: str = "",
    section: str = "",
    metric: str = "",
) -> Dict[str, str]:
    return {
        "key": key,
        "level": level,
        "title": str(title)[:120],
        "detail": str(detail)[:200],
        "action": str(action)[:160],
        "section": section,
        "metric": metric,
    }


def _build_health_insights(
    report: Dict[str, Any],
    safety: Optional[Dict[str, Any]] = None,
    allow_trends: bool = True,
    family_scope: Optional[bool] = None,
) -> List[Dict[str, str]]:
    """把近 N 天健康汇总转成按优先级排序的可执行提示。"""
    from memory.session_store import (
        DAILY_ACCUMULATING_METRICS,
        LOWER_BOUND_TARGET_METRICS,
        METRIC_TYPES,
        adherence_rate,
    )

    days = int(report.get("days") or 7)
    insights: List[Dict[str, str]] = []
    if family_scope is None:
        family_scope = not str(report.get("profile") or "").strip()

    critical = report.get("critical_alerts") or {}
    if critical.get("count"):
        # 第190轮 [4]：危急值回溯含 180 天新鲜期内记录时，标题窗口
        # 用 window_days 而不是 days，避免「近 30 天」与日期标注矛盾
        critical_window = int(critical.get("window_days") or days)
        insights.append(_health_insight(
            "critical",
            "danger",
            f"近 {critical_window} 天出现 {critical['count']} 次危急值",
            "、".join(critical.get("items") or [])[:200],
            "请立即复测；如仍异常，联系医生或前往急诊。",
            "metric",
        ))

    if safety and safety.get("alerts"):
        alerts = safety.get("alerts") or []
        total_alerts = int(safety.get("count") or len(alerts))
        source_labels = (
            ("lab", "化验"),
            ("condition", "慢病用药"),
            ("base", "过敏/相互作用"),
        )
        source_counts: Dict[str, int] = {
            str(key): int(value)
            for key, value in (
                safety.get("by_source") or {}
            ).items()
        }
        if not source_counts:
            for item in alerts:
                source_key = str(item.get("source") or "base")
                source_counts[source_key] = (
                    source_counts.get(source_key, 0) + 1
                )
        summary = "、".join(
            f"{label} {source_counts[key]} 条"
            for key, label in source_labels
            if source_counts.get(key)
        )
        titles = "；".join(
            str(item.get("title") or "") for item in alerts[:3]
        )
        insights.append(_health_insight(
            "medication_safety",
            "warning" if safety.get("level") == "warning" else "info",
            f"在用药物存在 {total_alerts} 条安全提示",
            (summary + (f"；{titles}" if titles else ""))[:200],
            "请让医生或药师确认后再调整用药。",
            "medication",
        ))

    for row in (report.get("metrics") or {}).get("by_metric") or []:
        metric = str(row.get("metric") or "")
        label, unit, _ = METRIC_TYPES.get(metric, (metric, "", (0, 0)))
        count = int(row.get("count") or 0)
        if count <= 0:
            continue
        target = row.get("target") or None
        within = row.get("within_target")
        avg1 = float(row.get("avg_value1") or 0)
        avg2 = float(row.get("avg_value2") or 0)
        if target and metric in DAILY_ACCUMULATING_METRICS:
            if int(row.get("daily_count") or 0) <= 0:
                # 今天尚未记录：回退到最近一个记录日的自然日合计，
                # 不能拿单条记录与每日目标比较（会误报“N 次低于目标”）
                latest_total = row.get("latest_daily_total")
                if latest_total is not None:
                    latest_day = str(row.get("latest_daily_day") or "")
                    latest_count = int(row.get("latest_daily_count") or 0)
                    unit_text = f" {unit}" if unit else ""
                    target_text = f"{float(target['value1']):g}"
                    total_value = float(latest_total)
                    gap = float(target["value1"]) - total_value
                    within_latest = total_value >= float(target["value1"])
                    day_text = (
                        f"最近一日（{latest_day[5:]}）" if latest_day
                        else "最近一日"
                    )
                    insights.append(_health_insight(
                        f"metric_{metric}",
                        "ok" if within_latest else "warning",
                        f"{label} {day_text}累计 {total_value:g}{unit_text}",
                        (
                            f"目标 ≥ {target_text}{unit_text}，"
                            f"{day_text}累计 {total_value:g}{unit_text}"
                            + (
                                f"（{latest_count} 次记录）"
                                if latest_count else ""
                            )
                            + (
                                ""
                                if within_latest
                                else f"，还差 {max(gap, 0):g}{unit_text}"
                            )
                        ).strip(),
                        (
                            ""
                            if within_latest
                            else "继续记录到每日累计达标；"
                                 "单条记录不与每日目标比较。"
                        ),
                        "metric",
                        metric=metric,
                    ))
                continue
            # 步数/饮水的目标是每日累计：单条记录不参与达标判定
            daily_total = float(row.get("daily_total") or 0)
            daily_count = int(row.get("daily_count") or 0)
            unit_text = f" {unit}" if unit else ""
            target_text = f"{float(target['value1']):g}"
            gap = float(target["value1"]) - daily_total
            if row.get("daily_within_target") or gap <= 0:
                # 展示用四舍五入后的累计：还差 0 绝不能进未达标分支
                insights.append(_health_insight(
                    f"metric_{metric}",
                    "ok",
                    f"{label} 今日累计 {daily_total:g}{unit_text}",
                    (
                        f"目标 ≥ {target_text}{unit_text}，今日累计 "
                        f"{daily_total:g}{unit_text}"
                        f"（{daily_count} 次记录）"
                    ).strip(),
                    "",
                    "metric",
                    metric=metric,
                ))
            else:
                insights.append(_health_insight(
                    f"metric_{metric}",
                    "warning",
                    f"{label} 今日累计 {daily_total:g}{unit_text}",
                    (
                        f"目标 ≥ {target_text}{unit_text}，今日累计 "
                        f"{daily_total:g}{unit_text}，还差 "
                        f"{max(gap, 0):g}{unit_text}"
                    ).strip(),
                    "继续记录到今日累计达标；单条记录不与每日目标比较。",
                    "metric",
                    metric=metric,
                ))
            continue
        target_alert_emitted = False
        target_alert_level = ""
        if (
            target
            and within is not None
            and metric not in DAILY_ACCUMULATING_METRICS
        ):
            over = count - int(within)
            if over > 0:
                target_alert_emitted = True
                target_alert_level = "warning" if over >= 2 else "info"
                if metric == "bp":
                    # 单次重度峰值（≥160/100）即使只超目标一次也按
                    # warning 提示，与家庭范围目标提醒同口径
                    peak_row = row.get("peak") or {}
                    peak2_row = row.get("peak2") or {}
                    try:
                        peak_sys = float(peak_row.get("value1") or 0)
                        peak_dia = float(peak2_row.get("value2") or 0)
                    except (TypeError, ValueError):
                        peak_sys = peak_dia = 0.0
                    if peak_sys >= 160 or peak_dia >= 100:
                        target_alert_level = "warning"
                target_text = f"{float(target['value1']):g}"
                if target.get("value2") is not None:
                    target_text += f"/{float(target['value2']):g}"
                latest_text = ""
                if metric in LOWER_BOUND_TARGET_METRICS:
                    lowest = row.get("lowest") or {}
                    if lowest.get("value1") is not None:
                        latest_text = (
                            "，最低 "
                            + _health_search_number(lowest.get("value1"))
                            + (f" {unit}" if unit else "")
                        )
                elif metric == "bp":
                    peak_row = row.get("peak") or {}
                    peak2_row = row.get("peak2") or {}
                    try:
                        peak_sys = float(peak_row.get("value1") or 0)
                        peak_dia = float(peak2_row.get("value2") or 0)
                    except (TypeError, ValueError):
                        peak_sys = peak_dia = 0.0
                    if peak_sys or peak_dia:
                        latest_text = (
                            "，最高收缩压 "
                            + _health_search_number(peak_sys)
                            + "、最高舒张压 "
                            + _health_search_number(peak_dia)
                            + " mmHg"
                        )
                else:
                    peak_row = row.get("peak") or {}
                    if peak_row.get("value1") is not None:
                        latest_text = (
                            "，最高 "
                            + _health_search_number(peak_row.get("value1"))
                            + (f" {unit}" if unit else "")
                        )
                insights.append(_health_insight(
                    f"metric_{metric}",
                    target_alert_level or "info",
                    f"{label} {over} 次"
                    + ("低于目标" if metric in LOWER_BOUND_TARGET_METRICS
                       else "超出目标")
                    + f"（共 {count} 次）",
                    (
                        f"目标"
                        + ("≥" if metric in LOWER_BOUND_TARGET_METRICS
                           else "≤")
                        + f" {target_text} {unit}{latest_text}"
                    ).strip(),
                    (
                        "复测后仍低于目标时，与医生确认是否需要调整方案。"
                        if metric in LOWER_BOUND_TARGET_METRICS
                        else "复测后仍超标时，与医生确认是否需要调整方案。"
                    ),
                    "metric",
                    metric=metric,
                ))
        if metric == "bp" and not (
            target_alert_emitted and target_alert_level == "warning"
        ):
            # 目标告警只有 info（1 次超标）时仍要按单次峰值定级：
            # 一条 175/105 不能被降级成「提示」
            def _bp_safety_floor(peaks):
                """个体化目标达标时仍要提示的危急级读数（严格高于标准

                160/100）：宽松目标不能让 165/100、175/115 这类重度
                读数完全消失在健康提示里（第四十九/六十三轮安全契约），
                但恰好压在 160/100 内的达标读数不再按通用阈值报警
                （第八十一轮）。
                """
                for row in (
                    peaks.get("peak") or {}, peaks.get("peak2") or {},
                ):
                    try:
                        value1 = float(row.get("value1") or 0)
                        value2 = float(row.get("value2") or 0)
                    except (TypeError, ValueError):
                        continue
                    if value1 > 160 or value2 > 100:
                        return True
                return False

            def _bp_peak_reading(peaks):
                """血压峰值判定：分别取最高收缩压与最高舒张压。

                两个峰值可能来自不同记录，展示时不能拼成一条「最高
                X/Y」读数，否则数字低于实际记录甚至漏掉更严重的分量。
                """
                sys_peak = peaks.get("peak") or {}
                dia_peak = peaks.get("peak2") or {}
                sys_high = float(sys_peak.get("value1") or 0)
                sys_low = (
                    float(sys_peak["value2"])
                    if sys_peak.get("value2") is not None else 0.0
                )
                dia_high = (
                    float(dia_peak.get("value1"))
                    if dia_peak.get("value1") is not None else 0.0
                )
                dia_low = float(dia_peak.get("value2") or 0)
                level = None
                for high_limit, low_limit, grade in (
                    (160, 100, "warning"), (140, 90, "info"),
                ):
                    if sys_high >= high_limit or sys_low >= low_limit:
                        level = grade
                        break
                    if dia_high >= high_limit or dia_low >= low_limit:
                        level = grade
                        break
                if level is None:
                    return None
                return level, sys_high, dia_low

            member_peaks = (
                report.get("member_bp_peaks") if family_scope else None
            )
            if family_scope and member_peaks:
                # 家庭范围必须按成员分别判定：某成员更高的收缩压
                # 不能掩盖另一位成员的高舒张压读数
                bp_target_members = {
                    str(item.get("profile") or "")
                    for item in report.get("member_metric_targets") or []
                    if str(item.get("metric") or "") == "bp"
                }
                bp_over_members = {
                    str(item.get("profile") or "")
                    for item in report.get("member_metric_alerts") or []
                    if str(item.get("metric") or "") == "bp"
                    and int(item.get("over") or 0) > 0
                }
                # 已产出 warning 级血压目标告警的成员：单次峰值提示
                # 不再重复输出（与单档案分支同级抑制同口径，
                # 第一百二十八轮 [15]）
                bp_warning_members = set()
                for item in report.get("member_metric_alerts") or []:
                    if str(item.get("metric") or "") != "bp":
                        continue
                    try:
                        over_n = int(item.get("over") or 0)
                    except (TypeError, ValueError):
                        over_n = 0
                    peak1 = item.get("peak1") or {}
                    peak2 = item.get("peak2") or {}
                    try:
                        sys_peak = float(
                            peak1.get("value1")
                            if isinstance(peak1, dict) else peak1 or 0
                        )
                        dia_peak = float(
                            peak2.get("value2")
                            if isinstance(peak2, dict) else peak2 or 0
                        )
                    except (TypeError, ValueError):
                        sys_peak = dia_peak = 0.0
                    if over_n >= 2 or sys_peak >= 160 or dia_peak >= 100:
                        bp_warning_members.add(
                            str(item.get("profile") or "")
                        )
                for member_key in sorted(member_peaks):
                    if (
                        member_key in bp_target_members
                        and member_key not in bp_over_members
                        and not _bp_safety_floor(member_peaks[member_key])
                    ):
                        # 已设个体化血压目标且窗口内全部达标：与家庭
                        # 总览/目标卡片同口径，不再按通用阈值发
                        # warning；严格高于标准 160/100 的重度读数
                        # 仍保留提示（第八十一轮）
                        continue
                    if member_key in bp_warning_members:
                        # 该成员的血压已由目标告警按 warning 提示：
                        # 家庭洞察不再重复输出单次峰值条目
                        # （第一百二十八轮 [15]）
                        continue
                    reading = _bp_peak_reading(member_peaks[member_key])
                    if reading is None:
                        continue
                    level, high, low = reading
                    member = member_key or "未指定档案"
                    insights.append(_health_insight(
                        "metric_bp_single",
                        level,
                        (
                            f"{member}最高收缩压 {high:g}、"
                            f"最高舒张压 {low:g} mmHg"
                        ),
                        f"家庭范围内该成员近 {days} 天的最高收缩压/"
                        "最高舒张压（可能来自不同测量）。",
                        (
                            "单次明显升高也需要复测；持续偏高请咨询医生。"
                            if level == "warning"
                            else "建议按成员分别复测并记录。"
                        ),
                        "metric",
                        metric="bp",
                    ))
            else:
                bp_target = row.get("target") or None
                bp_target_met = bool(
                    bp_target
                    and within is not None
                    and count - int(within) <= 0
                )
                reading = _bp_peak_reading(row)
                if (
                    reading is not None
                    and bp_target_met
                    and not _bp_safety_floor(row)
                ):
                    reading = None
                if reading is not None:
                    level, high, low = reading
                    insights.append(_health_insight(
                        "metric_bp_single",
                        level,
                        (
                            f"最高收缩压 {high:g}、最高舒张压 "
                            f"{low:g} mmHg"
                        ),
                        f"近 {days} 天平均 {avg1:g}/{avg2:g} mmHg；"
                        "最高收缩压与最高舒张压可能来自不同测量。",
                        (
                            "单次明显升高也需要复测；持续偏高请咨询医生。"
                            if level == "warning"
                            else "建议早晚测量并记录。"
                        ),
                        "metric",
                        metric="bp",
                    ))
        if metric == "glucose" and not family_scope:
            contexts = {
                str(item.get("context") or "unspecified"): item
                for item in (report.get("metric_contexts") or {})
                .get("glucose", [])
            }

            def _context_raw_avg(group: Dict[str, Any]) -> float:
                # 阈值比较用未舍入均值：metric_contexts 的
                # avg_value1 已四舍五入到 2 位（第一百六十九轮 [15]）
                raw_sum = group.get("sum_value1")
                raw_count = int(group.get("count") or 0)
                if raw_sum is not None and raw_count:
                    return float(raw_sum) / raw_count
                return float(group.get("avg_value1") or 0)

            fasting_groups = [
                contexts[key]
                for key in ("fasting", "unspecified")
                if contexts.get(key)
            ]
            fasting_count = sum(
                int(group.get("count") or 0) for group in fasting_groups
            )
            fasting_avg = (
                sum(
                    _context_raw_avg(group)
                    * int(group.get("count") or 0)
                    for group in fasting_groups
                ) / fasting_count
                if fasting_count else 0.0
            )
            postprandial = contexts.get("postprandial")
            random_groups = [
                contexts[key]
                for key in ("bedtime", "random")
                if contexts.get(key)
            ]
            random_count = sum(
                int(group.get("count") or 0) for group in random_groups
            )
            random_avg = (
                sum(
                    _context_raw_avg(group)
                    * int(group.get("count") or 0)
                    for group in random_groups
                ) / random_count
                if random_count else 0.0
            )
            glucose_target = row.get("target") or None
            glucose_target_met = bool(
                glucose_target
                and within is not None
                and count - int(within) <= 0
            )
            # 已设置个体化血糖目标且窗口内全部达标：与家庭总览
            # over_target 口径一致，不再按通用阈值提示「偏高」；
            # 有超标读数时保留目标告警与通用提示并存
            if glucose_target_met:
                pass
            elif fasting_count and fasting_avg >= 7:
                insights.append(_health_insight(
                    "metric_glucose_fasting",
                    "info",
                    f"空腹/未分情境血糖平均 "
                    f"{fasting_avg:g} mmol/L 偏高",
                    f"共 {fasting_count} 次；"
                    "建议按空腹与餐后分别记录。",
                    "如多次偏高，请咨询医生。",
                    "metric",
                    metric="glucose",
                ))
            elif (
                postprandial
                and _context_raw_avg(postprandial) >= 11.1
            ):
                insights.append(_health_insight(
                    "metric_glucose_postprandial",
                    "info",
                    f"餐后血糖平均 "
                    f"{_context_raw_avg(postprandial):g} mmol/L 明显偏高",
                    f"共 {postprandial.get('count')} 次。",
                    "如多次偏高，请咨询医生。",
                    "metric",
                    metric="glucose",
                ))
            elif random_count and random_avg >= 11.1:
                # 随机/睡前血糖同样有通用上限：11.1 以上不能 all_clear
                insights.append(_health_insight(
                    "metric_glucose_random",
                    "info",
                    f"随机/睡前血糖平均 {random_avg:g} mmol/L 明显偏高",
                    f"共 {random_count} 次。",
                    "如多次偏高，请咨询医生。",
                    "metric",
                    metric="glucose",
                ))
        if allow_trends and metric == "weight" and count >= 2:
            earliest = row.get("earliest") or {}
            latest = row.get("latest") or {}
            try:
                first_value = float(earliest.get("value1"))
                last_value = float(latest.get("value1"))
            except (TypeError, ValueError):
                first_value = last_value = None
            if first_value and last_value and first_value > 0:
                change = last_value - first_value
                pct = round(abs(change) / first_value * 100, 2)
                direction = "下降" if change < 0 else "增加"
                if pct >= 5:
                    insights.append(_health_insight(
                        "metric_weight_change",
                        "warning",
                        f"体重近 {days} 天{direction} {pct:.1f}%"
                        f"（{first_value:g}→{last_value:g} kg）",
                        "非刻意的明显体重变化建议关注饮食、活动与"
                        "基础疾病。",
                        "如持续变化或伴随其他症状，请咨询医生。",
                        "metric",
                        metric="weight",
                    ))
                elif pct >= 2:
                    insights.append(_health_insight(
                        "metric_weight_change",
                        "info",
                        f"体重近 {days} 天{direction} {pct:.1f}%",
                        f"{first_value:g}→{last_value:g} kg。",
                        "",
                        "metric",
                        metric="weight",
                    ))

    bp_contexts = {
        str(item.get("context") or ""): item
        for item in (report.get("metric_contexts") or {}).get("bp", [])
    }
    morning = bp_contexts.get("morning")
    evening = bp_contexts.get("evening")
    if (
        allow_trends
        and morning
        and evening
        and int(morning.get("count") or 0) >= 2
        and int(evening.get("count") or 0) >= 2
    ):
        morning_sys = float(morning.get("avg_value1") or 0)
        evening_sys = float(evening.get("avg_value1") or 0)
        delta = morning_sys - evening_sys
        if delta >= 10:
            insights.append(_health_insight(
                "metric_bp_morning_evening",
                "info" if delta < 20 else "warning",
                f"晨间收缩压平均比睡前高 {delta:.0f} mmHg",
                f"晨间 {morning_sys:g}/"
                f"{float(morning.get('avg_value2') or 0):g}，"
                f"睡前 {evening_sys:g}/"
                f"{float(evening.get('avg_value2') or 0):g}。",
                "晨峰明显时可与医生讨论测量与用药时间。",
                "metric",
                metric="bp",
            ))

    symptoms = report.get("symptoms") or {}
    max_severity = int(symptoms.get("max_severity") or 0)
    if max_severity >= 7:
        severe_source = symptoms.get("severe_items") or []
        # 第180轮 [22]：未指定档案（profile=""）同样计入成员数与后缀，
        # 不能把唯一被截掉的未指定档案成员静默漏掉
        severe_member_keys = {
            str(item.get("profile") or "")
            for item in severe_source
        }
        if not family_scope:
            severe_source = severe_source[:3]
        severe_parts = [
            (
                f"{item.get('profile') or '未指定档案'}："
                if family_scope else ""
            )
            + f"{item.get('symptom')} "
            f"{int(item.get('severity') or 0)}/10"
            for item in severe_source
        ]
        if not severe_parts:
            severe_parts = [
                str(item.get("symptom") or "")
                for item in (symptoms.get("top") or [])[:3]
            ]
        severe_detail = "、".join(severe_parts)
        if family_scope and len(severe_detail) > 200:
            # 详情上限 200 字：截到最后一个完整条目并标注总人数
            kept = []
            used = 0
            for part in severe_parts:
                if used + len(part) + (1 if kept else 0) > 185:
                    break
                used += len(part) + (1 if kept else 0)
                kept.append(part)
            suffix = (
                f" 等 {len(severe_member_keys)} 位成员"
                if (
                    len(kept) < len(severe_parts)
                    and len(severe_member_keys) > 1
                ) else ""
            )
            severe_detail = "、".join(kept) + suffix
        insights.append(_health_insight(
            "symptoms_severe",
            "warning",
            f"近 {days} 天出现重度症状（最高 {max_severity}/10）",
            severe_detail,
            "若症状持续或加重，请及时就医。",
            "symptom",
        ))

    consultations = report.get("consultations") or {}
    if consultations.get("risk") in {"high", "emergency"}:
        risky_members = [
            str(item.get("profile") or "未指定")
            for item in (consultations.get("risk_profiles") or [])
            if item.get("risk") in {"high", "emergency"}
        ]
        if family_scope and risky_members:
            title = "家庭成员最近会诊提示较高风险"
            # 第180轮 [21]：列出全部高危成员（200 字预算内），
            # 截断时明确标注「等 N 人」，不能静默只显示前 3 人
            shown_members = []
            used = 0
            for member in risky_members:
                extra = len(member) + (1 if shown_members else 0)
                if used + extra > 180 and shown_members:
                    break
                if used + extra > 200:
                    break
                shown_members.append(member)
                used += extra
            detail = "、".join(shown_members)
            if len(shown_members) < len(risky_members):
                detail += f" 等 {len(risky_members)} 人"
        else:
            title = "最近一次会诊提示较高风险"
            detail = f"近 {days} 天会诊 {consultations.get('count', 0)} 次。"
        insights.append(_health_insight(
            "consultation_risk",
            "warning",
            title,
            detail,
            "请按会诊建议尽快线下就医或复诊。",
            "",
        ))

    adherence = (report.get("medications") or {}).get("adherence") or {}
    # 合并依从率会把一种从未打卡的药稀释到 60% 以上：家庭与单档案
    # 都按「每种药单独判断」取最差打卡率
    worst = None
    low_rows = []
    exempt_expected = 0
    exempt_doses = 0
    for row in (report.get("medications") or {}).get(
        "by_medication"
    ) or []:
        expected = row.get("expected")
        rate = row.get("rate")
        if expected and expected > 0 and rate is not None:
            # 当天新开的药当天未打卡不算依从问题
            # （第一百一十九轮 [13]）
            if (
                str(row.get("started_at") or "")[:10]
                == datetime.now().strftime("%Y-%m-%d")
                and not str(row.get("resumed_at") or "")
            ):
                # 当天新开药（含高频）一律豁免；当天重新启用的药
                # 照常按治疗窗评估（第一百二十四轮 [15][16]）
                exempt_expected += int(expected or 0)
                exempt_doses += int(row.get("doses") or 0)
                continue
            # 每周一次的低频药完全没打卡同样是 0%，不能被 >=3 阈值
            # 过滤后返回 all_clear
            # 第185轮 [17]：家庭范围保留全部低依从成员（每药一条），
            # 不能只显示全员最差一条而静默丢弃其他成员
            if family_scope and rate < 60:
                low_rows.append((rate, row))
            if worst is None or rate < worst[0]:
                worst = (rate, row)
    if family_scope and low_rows:
        for low_rate, low_row in sorted(
            low_rows, key=lambda item: item[0]
        ):
            rate = int(low_rate)
            member = low_row.get("profile") or ""
            label = "·".join(
                part for part in (
                    member, low_row.get("name") or ""
                ) if part
            ) or "药物"
            if not member:
                label = f"未指定档案 · {low_row.get('name') or '药物'}"
            insights.append(_health_insight(
                "adherence",
                "warning" if rate < 40 else "info",
                f"{label} 近 {days} 天打卡 {rate}%",
                f"应服 {low_row.get('expected')} 次，"
                f"已打卡 {low_row.get('doses')} 次。",
                "漏服较多时可调整用药提醒或与医生确认服药方案。",
                "medication",
            ))
    elif worst is not None and worst[0] < 60:
        rate = int(worst[0])
        row = worst[1]
        label = row.get("name") or "药物"
        insights.append(_health_insight(
            "adherence",
            "warning" if rate < 40 else "info",
            f"{label} 近 {days} 天打卡 {rate}%",
            f"应服 {row.get('expected')} 次，"
            f"已打卡 {row.get('doses')} 次。",
            "漏服较多时可调整用药提醒或与医生确认服药方案。",
            "medication",
        ))
    elif (
        not family_scope
        and (
            remaining_expected := int(adherence.get("expected") or 0)
            - exempt_expected
        ) > 0
        and (
            remaining_rate := adherence_rate(
                int(adherence.get("taken") or 0) - exempt_doses,
                remaining_expected,
            )
        ) is not None
        and remaining_rate < 60
    ):
        rate = int(remaining_rate)
        insights.append(_health_insight(
            "adherence",
            "warning" if rate < 40 else "info",
            f"近 {days} 天用药打卡 {rate}%",
            f"应服 {adherence.get('expected')} 次，"
            f"已打卡 {adherence.get('taken')} 次。",
            "漏服较多时可调整用药提醒或与医生确认服药方案。",
            "medication",
        ))

    medication_skips = int(
        (report.get("medications") or {}).get("skips") or 0
    )
    if medication_skips:
        medications_report = report.get("medications") or {}
        skip_reasons = medications_report.get("skip_reasons") or []
        detail_parts = [
            f"{item.get('label') or item.get('reason')} "
            f"{int(item.get('count') or 0)} 次"
            for item in skip_reasons
        ]
        if family_scope:
            members = [
                str(name)
                for name in medications_report.get("skip_members") or []
                if name
            ]
            if members:
                shown = "、".join(members[:3])
                if len(members) > 3:
                    shown += f" 等 {len(members)} 人"
                detail_parts.append(f"涉及 {shown}")
        insights.append(_health_insight(
            "medication_skips",
            "warning" if medication_skips >= 3 else "info",
            f"近 {days} 天登记未服 {medication_skips} 次",
            "；".join(detail_parts)[:200],
            "反复未服可与医生或药师讨论服药方案，不要自行停药。",
            "medication",
        ))

    medications_stock = report.get("medications") or {}
    stock_count = int(
        medications_stock.get("stock_alert_count")
        or medications_stock.get("expired") or 0
    )
    if stock_count:
        stock_items = medications_stock.get("stock_items") or []
        stock_parts = []
        for item in stock_items[:5]:
            prefix = ""
            if family_scope:
                prefix = f"{item.get('profile') or '未指定档案'}："
            flags = "、".join(
                label for label, hit in (
                    ("已过期", item.get("expired")),
                    ("库存不足", item.get("low_stock")),
                ) if hit
            )
            stock_parts.append(
                f"{prefix}{item.get('name') or '药物'}（{flags}）"
            )
        insights.append(_health_insight(
            "medication_stock",
            "warning",
            f"{stock_count} 种在用药物过期或缺货",
            "、".join(stock_parts)[:200],
            "请及时补药或更换，过期药物不要继续服用。",
            "medication",
        ))
    elif int(medications_stock.get("expiring") or 0):
        insights.append(_health_insight(
            "medication_expiring",
            "info",
            f"{medications_stock['expiring']} 种药物即将过期",
            "",
            "请核对有效期并提前补药。",
            "medication",
        ))

    labs = report.get("labs") or {}
    if labs.get("critical"):
        critical_labs = labs.get("critical_items") or []
        scope_profile = str(report.get("profile") or "")
        detail_parts = []
        for item in critical_labs[:5]:
            prefix = ""
            if not scope_profile:
                # 家庭范围逐项标注成员；未指定档案也要显式标注，
                # 不能让它拼在某个成员项后面被误读
                prefix = f"{item.get('profile') or '未指定档案'}："
            text = (
                f"{prefix}{item.get('item', '')} "
                f"{_health_search_number(item.get('value'))}"
                f"{item.get('unit') or ''}"
            )
            if item.get("stale"):
                text += "（结果较旧）"
            detail_parts.append(text)
        insights.append(_health_insight(
            "lab_critical",
            "danger",
            f"近 {days} 天 {labs['critical']} 项化验达到危急值",
            "、".join(detail_parts)[:200],
            "请立即复测并联系医生或前往急诊；以检验报告标注与本机构标准为准。",
            "lab",
        ))
    if labs.get("abnormal"):
        items = labs.get("items") or []
        detail = "、".join(
            (
                f"{item.get('profile') or '未指定档案'}："
                if family_scope else ""
            )
            + f"{item.get('item', '')} "
            f"{_health_search_number(item.get('value'))}"
            f"{item.get('unit') or ''}"
            for item in items[:5]
        )
        insights.append(_health_insight(
            "labs",
            "warning",
            f"近 {days} 天 {labs['abnormal']} 项化验异常",
            detail,
            "请结合参考范围复查，必要时咨询医生。",
            "lab",
        ))

    care = report.get("care_plan") or {}
    if care.get("overdue"):
        overdue_items = [
            item for item in care.get("items") or []
            if item.get("overdue")
        ]
        insights.append(_health_insight(
            "care_overdue",
            "warning",
            f"{care['overdue']} 项复查已逾期",
            "、".join(
                (
                    f"{item.get('profile') or '未指定档案'}："
                    if family_scope else ""
                )
                + f"{item.get('title', '')}"
                f"（{item.get('next_due_at', '')}）"
                for item in overdue_items[:5]
            ),
            "请尽快安排复查并记录结果。",
            "care",
        ))
    elif care.get("due_in_7_days"):
        insights.append(_health_insight(
            "care_due_soon",
            "info",
            f"未来 7 天有 {care['due_in_7_days']} 项复查到期",
            "、".join(
                (
                    f"{item.get('profile') or '未指定档案'}："
                    if family_scope else ""
                )
                + item.get("title", "")
                for item in (care.get("items") or [])[:5]
            ),
            "可提前预约检查。",
            "care",
        ))

    vaccines = report.get("vaccinations") or {}
    if vaccines.get("overdue"):
        insights.append(_health_insight(
            "vaccine_overdue",
            "info",
            f"{vaccines['overdue']} 剂疫苗已逾期",
            "、".join(
                (
                    f"{item.get('profile') or '未指定档案'}："
                    if family_scope else ""
                )
                + f"{item.get('vaccine_name', '')}"
                f"（{item.get('next_due', '')}）"
                for item in (vaccines.get("overdue_items") or [])[:5]
            ),
            "请核对接种记录并咨询接种点。",
            "vaccination",
        ))
    elif vaccines.get("upcoming"):
        first = vaccines["upcoming"][0]
        insights.append(_health_insight(
            "vaccine_upcoming",
            "info",
            (
                f"疫苗 {first.get('profile') or '未指定档案'} · "
                if family_scope
                else "疫苗 "
            )
            + f"{first.get('vaccine_name')} 将在 "
            f"{first.get('next_due')} 到期",
            # dose_number 是已接种剂次，到期的是下一剂
            f"第 {int(first.get('dose_number') or 1) + 1} 剂",
            "",
            "vaccination",
        ))

    appointments = report.get("appointments") or {}
    if appointments.get("overdue"):
        insights.append(_health_insight(
            "appointment_overdue",
            "info",
            f"{appointments['overdue']} 个就诊预约已过期未更新",
            "、".join(
                (
                    f"{item.get('profile') or '未指定档案'}："
                    if family_scope else ""
                )
                + f"{item.get('title', '')}"
                f"（{str(item.get('scheduled_at') or '')[:16].replace('T', ' ')}）"
                for item in (appointments.get("overdue_items") or [])[:5]
            ),
            "请确认实际就诊情况并更新状态。",
            "appointment",
        ))
    if appointments.get("upcoming"):
        first = appointments["upcoming"][0]
        insights.append(_health_insight(
            "appointment_upcoming",
            "info",
            (
                f"下一次就诊：{first.get('profile') or '未指定档案'} · "
                if family_scope
                else "下一次就诊："
            )
            + f"{first.get('title') or '就诊'}",
            " · ".join(part for part in (
                str(first.get("scheduled_at") or "")
                .replace("T", " ")[:16],
                first.get("department") or "",
                first.get("doctor") or "",
            ) if part),
            "可提前一天创建就诊提醒。",
            "appointment",
        ))

    visits = report.get("visits") or {}
    followups = visits.get("upcoming_followups") or []
    overdue_followups = visits.get("overdue_followups") or []
    overdue_total = int(
        visits.get("overdue_followup_count") or len(overdue_followups)
    )
    if overdue_followups:
        first = overdue_followups[0]
        if overdue_total > 1:
            # 家庭范围要把每位成员的逾期复诊都列出来：只取第一条会
            # 让其他成员的逾期复诊在任何位置都不可见
            shown = overdue_followups[:5]
            title = (
                f"{overdue_total} 项复诊已逾期"
                f"（最早 {first.get('next_followup_date')}）"
            )
            detail = "；".join(
                f"{item.get('profile') or '未指定档案'}："
                f"{item.get('diagnosis') or '复诊'}"
                f"（{item.get('next_followup_date') or ''}）"
                for item in shown
            )
            if overdue_total > len(shown):
                detail += f" 等 {overdue_total} 项"
        else:
            title = f"复诊已逾期（{first.get('next_followup_date')}）"
            detail = (
                f"{first.get('profile') or '未指定档案'}："
                if family_scope else ""
            ) + (first.get("diagnosis") or "")
        insights.append(_health_insight(
            "followup_overdue",
            "warning",
            title,
            detail,
            "请尽快联系医院安排复诊。",
            "visit",
        ))
    elif followups:
        first = followups[0]
        insights.append(_health_insight(
            "followup_upcoming",
            "info",
            f"下次复诊：{first.get('next_followup_date')}",
            (
                f"{first.get('profile') or '未指定档案'}："
                if family_scope else ""
            ) + (first.get("diagnosis") or ""),
            "可一键安排复诊预约与提醒。",
            "visit",
        ))

    reminders = report.get("reminders") or {}
    if reminders.get("overdue"):
        insights.append(_health_insight(
            "reminder_overdue",
            "warning",
            f"{reminders['overdue']} 条提醒已逾期",
            "请处理后标记完成或调整时间。",
            "",
            "reminder",
        ))
    elif reminders.get("due_in_7_days"):
        insights.append(_health_insight(
            "reminder_due_soon",
            "info",
            f"未来 7 天有 {reminders['due_in_7_days']} 条提醒到期",
            "",
            "",
            "reminder",
        ))

    for alert in report.get("member_metric_alerts") or []:
        metric = str(alert.get("metric") or "")
        label, default_unit, _ = METRIC_TYPES.get(
            metric, (metric, "", (0, 0))
        )
        unit = str(alert.get("unit") or default_unit)
        unit_text = f" {unit}" if unit else ""
        member = str(alert.get("profile") or "") or "未指定档案"
        if alert.get("daily"):
            day = str(alert.get("day") or "")
            day_text = (
                "今日" if day == datetime.now().strftime("%Y-%m-%d")
                else (f"最近一日（{day[5:]}）" if day else "最近一日")
            )
            total = float(alert.get("total") or 0)
            target_text = f"{float(alert.get('target1') or 0):g}"
            insights.append(_health_insight(
                f"metric_{metric}",
                "warning",
                f"{member}的{label} {day_text}累计 {total:g}{unit_text}",
                (
                    f"目标 ≥ {target_text}{unit_text}，{day_text}累计 "
                    f"{total:g}{unit_text}"
                    f"（{int(alert.get('count') or 0)} 次记录）"
                ).strip(),
                "继续记录到今日累计达标；单条记录不与每日目标比较。",
                "metric",
                metric=metric,
            ))
            continue
        target_text = f"{float(alert.get('target1') or 0):g}"
        if alert.get("target2") is not None:
            target_text += f"/{float(alert['target2']):g}"
        member = str(alert.get("profile") or "") or "未指定档案"
        over = int(alert.get("over") or 0)
        lower = metric in LOWER_BOUND_TARGET_METRICS
        peak1 = float(alert.get("peak1") or 0)
        peak2 = float(alert.get("peak2") or 0)
        severe = (
            metric == "bp" and (peak1 >= 160 or peak2 >= 100)
        )
        if lower:
            min1 = alert.get("min1")
            worst_text = (
                "，最低 " + _health_search_number(min1) + unit_text
                if min1 is not None else ""
            )
        elif metric == "bp":
            worst_text = (
                "，最高收缩压 " + _health_search_number(peak1)
                + "、最高舒张压 " + _health_search_number(peak2)
                + " mmHg"
            )
        else:
            worst_text = (
                "，最高 " + _health_search_number(peak1) + unit_text
            )
        insights.append(_health_insight(
            f"metric_{metric}",
            "warning" if (over >= 2 or severe) else "info",
            f"{member}的{label} {over} 次"
            + ("低于目标" if lower else "超出目标")
            + f"（共 {int(alert.get('count') or 0)} 次）",
            (
                ("目标≥" if lower else "目标≤")
                + f" {target_text}{unit_text}{worst_text}"
            ).strip(),
            (
                "复测后仍低于目标时，与医生确认是否需要调整方案。"
                if lower else
                "复测后仍超标时，与医生确认是否需要调整方案。"
            ),
            "metric",
            metric=metric,
        ))

    for alert in report.get("member_glucose_alerts") or []:
        member = str(alert.get("profile") or "") or "未指定档案"
        avg = float(alert.get("avg") or 0)
        count = int(alert.get("count") or 0)
        if alert.get("kind") == "postprandial":
            insights.append(_health_insight(
                "metric_glucose_postprandial",
                "info",
                f"{member}的餐后血糖平均 {avg:g} mmol/L 明显偏高",
                f"共 {count} 次。",
                "如多次偏高，请咨询医生。",
                "metric",
                metric="glucose",
            ))
        elif alert.get("kind") == "random":
            insights.append(_health_insight(
                "metric_glucose_random",
                "info",
                f"{member}的随机/睡前血糖平均 {avg:g} mmol/L 明显偏高",
                f"共 {count} 次。",
                "如多次偏高，请咨询医生。",
                "metric",
                metric="glucose",
            ))
        else:
            insights.append(_health_insight(
                "metric_glucose_fasting",
                "info",
                f"{member}的空腹/未分情境血糖平均 {avg:g} mmol/L 偏高",
                f"共 {count} 次；建议按空腹与餐后分别记录。",
                "如多次偏高，请咨询医生。",
                "metric",
                metric="glucose",
            ))

    if not insights:
        record_count = (
            int((report.get("metrics") or {}).get("count") or 0)
            + int((report.get("symptoms") or {}).get("count") or 0)
            + int((report.get("labs") or {}).get("count") or 0)
            + int((report.get("visits") or {}).get("count") or 0)
            + int((report.get("appointments") or {}).get("total") or 0)
            + int((report.get("care_plan") or {}).get("due_in_period") or 0)
            + int((report.get("vaccinations") or {}).get("count") or 0)
            + int((report.get("medications") or {}).get("active") or 0)
            + int((report.get("medications") or {}).get("doses") or 0)
            + int((report.get("medications") or {}).get("skips") or 0)
            + int((report.get("care_plan") or {}).get("completed") or 0)
            + int((report.get("reminders") or {}).get("pending") or 0)
            + int((report.get("consultations") or {}).get("count") or 0)
        )
        if record_count == 0:
            insights.append(_health_insight(
                "no_data",
                "info",
                f"近 {days} 天还没有健康记录",
                "可以从记录一次血压、血糖或症状开始。",
                "",
                "metric",
            ))
        else:
            insights.append(_health_insight(
                "all_clear",
                "ok",
                "暂未发现需要特别关注的问题",
                "继续保持记录，提示会随数据自动更新。",
                "",
                "",
            ))

    insights.sort(
        key=lambda item: HEALTH_INSIGHT_LEVEL_ORDER.get(item["level"], 9)
    )
    # 家庭范围逐成员告警数量随成员数增长：固定 24 条会把靠后成员的
    # 目标/血糖告警整体截掉。上限按实际成员数与成员级告警总数动态
    # 放宽，并给全局提示预留 24 条额度（第一百七十九轮 [13]）
    if family_scope:
        family_members = {
            str(alert.get("profile") or "")
            for alert in (
                (report.get("member_metric_alerts") or [])
                + (report.get("member_glucose_alerts") or [])
            )
        }
        # 仅产生 metric_bp_single 的成员（member_bp_peaks）同样计入
        # 家庭上限，否则成员多时末尾 warning 会被截断
        # （第一百七十九轮复核 [11]）
        family_members |= {
            str(member or "")
            for member in (report.get("member_bp_peaks") or {})
        }
        member_alert_total = (
            len(report.get("member_metric_alerts") or [])
            + len(report.get("member_glucose_alerts") or [])
        )
        limit = max(
            24,
            8 * max(len(family_members), 1) + member_alert_total,
            member_alert_total + 24,
            # 第185轮复核 [13]：逐药依从性告警同样计入上限，不能被截断
            member_alert_total + len(low_rows) + 24,
        )
    else:
        limit = 8
    return insights[:limit]


@app.get("/api/health/insights")
async def health_insights(profile: Optional[str] = None, days: int = 30):
    """基于近 N 天健康数据的规则化提示。"""
    from memory import get_session_store

    store = get_session_store()
    safety = None
    if profile is not None:
        safety = await _medication_safety_for_profile(store, profile)
    else:
        # 家庭范围一次加载全部成员数据后分组计算，避免每个成员重复查询
        safety = await _family_medication_safety(store)
    report = await _weekly_report_impl(
        profile=profile, days=days, include_previous=False
    )
    # 第190轮 [4]：危急值回溯与家庭总览同口径，扫描 180 天新鲜期内
    # days 窗口之外的读数，避免同页「总览报危急、健康提示报正常」
    from core.lab_values import STALE_AFTER_DAYS
    from memory.session_store import METRIC_TYPES, critical_metric_alerts

    critical = dict(report.get("critical_alerts") or {})
    window_start = str(report.get("start") or "")
    window_end = str(report.get("end") or "")
    # 第190轮复核 [10]：list_metrics 的 days 含今天共 N 天，180 天新鲜期
    # 边界（age == 180）需要取 181 天再按日期过滤，与总览口径一致
    fresh_cutoff_day = (
        datetime.now() - timedelta(days=STALE_AFTER_DAYS)
    ).strftime("%Y-%m-%d")
    fresh_metrics = await asyncio.to_thread(
        store.list_metrics, profile, None, 100000, STALE_AFTER_DAYS + 1
    )
    extra_count = 0
    critical_items = list(critical.get("items") or [])
    family_scope = profile is None
    for item in fresh_metrics or []:
        day = str(item.get("measured_at") or "")[:10]
        if day and day < fresh_cutoff_day:
            continue
        if window_start and window_end and (
            window_start <= day <= window_end
        ):
            # 已由周报窗口计数
            continue
        alerts = critical_metric_alerts(
            item.get("metric"), item.get("value1"),
            item.get("value2"),
        )
        if not alerts:
            continue
        extra_count += 1
        if len(critical_items) < 5:
            label = METRIC_TYPES.get(
                item.get("metric"), (item.get("metric"), "", (0, 0))
            )[0]
            value = f"{float(item.get('value1') or 0):g}"
            if item.get("value2") is not None:
                value += f"/{float(item['value2']):g}"
            unit = item.get("unit") or ""
            text = f"{label} {value} {unit}".strip()
            if family_scope:
                member = (
                    str(item.get("profile") or "") or "未指定档案"
                )
                text = f"{member}：{text}"
            suffix = f"（{day[5:]}）" if day else ""
            critical_items.append(f"{text}{suffix}")
    if extra_count:
        critical["count"] = int(critical.get("count") or 0) + extra_count
        critical["items"] = critical_items[:5]
        critical["window_days"] = STALE_AFTER_DAYS
    report["critical_alerts"] = critical
    insights = _build_health_insights(
        report,
        safety=safety,
        # 家庭范围下记录来自不同成员，跨成员的趋势没有意义；
        # 「未指定档案」（profile=""）是独立视图，可以看趋势
        allow_trends=profile is not None,
        family_scope=profile is None,
    )
    counts = {"danger": 0, "warning": 0, "info": 0, "ok": 0}
    for item in insights:
        counts[item["level"]] = counts.get(item["level"], 0) + 1
    return {
        "profile": report.get("profile") or "",
        "days": report.get("days"),
        "start": report.get("start"),
        "end": report.get("end"),
        "counts": counts,
        "insights": insights,
    }


@app.get("/api/reports/weekly")
async def weekly_report(
    profile: Optional[str] = None,
    days: int = 7,
    include_previous: bool = True,
):
    """近 N 天健康小结：指标、症状、用药打卡、会诊与待办提醒汇总。

    include_previous=false 供首页概览等不展示环比的调用方使用，避免额外
    加载上一周期数据。
    """
    return await _weekly_report_impl(
        profile=profile, days=days, include_previous=include_previous
    )


DATA_QUALITY_LEVEL_ORDER = {"warning": 0, "info": 1}

#: 化验名中按字母边界匹配的无单位项目，兼容 PT-INR、INR（PT）、尿 pH、HOMA-IR 等写法
_LAB_UNITLESS_PATTERN = re.compile(
    r"(?<![a-z])(?:inr|ph|homa[\s\-]?ir)(?![a-z])"
)
#: 以浓度比表示、实际带单位的「比值」项目（如尿白蛋白/肌酐比值，单位 mg/g）
_LAB_RATIO_WITH_UNIT = re.compile(
    r"(白蛋白.*肌酐|肌酐.*白蛋白|蛋白.*肌酐|"
    r"albumin.*creatinine|creatinine.*albumin|uacr)"
)


def _lab_item_unitless(name: Any) -> bool:
    text = " ".join(str(name or "").lower().split())
    if not text:
        return False
    if _LAB_UNITLESS_PATTERN.search(text):
        return True
    if _LAB_RATIO_WITH_UNIT.search(text):
        return False
    return any(
        token in text
        for token in (
            "国际标准化", "比值", "ratio", "指数", "评分", "滴度",
        )
    )


@app.get("/api/health/data-quality")
async def health_data_quality(profile: Optional[str] = None):
    """健康数据完整性检查：重复记录、缺失单位、过期用药与逾期提醒。"""
    from memory import get_session_store

    store = get_session_store()
    (
        labs, medications, vaccinations, care_items, reminders,
        attachments, attachment_files,
    ) = await asyncio.gather(
        asyncio.to_thread(
            store.list_lab_results, profile, None, None, 0, 100000, 0
        ),
        asyncio.to_thread(
            store.list_medications, profile, True, 100000, 0, 7
        ),
        asyncio.to_thread(store.list_vaccinations, profile, 100000),
        asyncio.to_thread(
            store.list_care_items, profile, True, False, 100000
        ),
        asyncio.to_thread(store.list_reminders, False, profile),
        asyncio.to_thread(
            store.list_all_attachments,
        ),
        asyncio.to_thread(_attachment_dir_files),
    )
    if profile is not None:
        profile_key = _normalized_profile_key(profile)
        attachments = [
            item for item in attachments
            if _normalized_profile_key(item.get("profile")) == profile_key
        ]

    issues: List[Dict[str, Any]] = []

    def add(
        key: str,
        level: str,
        title: str,
        detail: str,
        hint: str,
        section: str,
        count: int,
        query: str = "",
    ) -> None:
        if count <= 0:
            return
        issues.append({
            "key": key,
            "level": level,
            "title": title,
            "detail": str(detail or "")[:200],
            "hint": str(hint or "")[:160],
            "section": section,
            "count": int(count),
            "query": str(query or "")[:80],
        })

    missing_unit = [
        item for item in labs
        if not str(item.get("unit") or "").strip()
        and not _lab_item_unitless(item.get("item"))
    ]
    if missing_unit:
        names: List[str] = []
        for item in missing_unit:
            name = str(item.get("item") or "").strip()
            if name and name not in names:
                names.append(name)
        add(
            "lab_missing_unit", "warning",
            f"{len(missing_unit)} 条化验缺少单位",
            "、".join(names[:5]),
            "补全单位后才能正确换算与对比趋势。",
            "lab", len(missing_unit),
        )

    medication_groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for item in medications:
        # 停用记录属于历史疗程，与再次启用的同药记录不算重复登记
        if not item.get("active"):
            continue
        key = (
            item.get("profile") or "",
            str(item.get("name") or "").strip().lower(),
            str(item.get("dose") or "").strip().lower(),
            str(item.get("frequency") or "").strip().lower(),
        )
        if not key[1]:
            continue
        medication_groups.setdefault(key, []).append(item)
    duplicate_meds = [
        rows for rows in medication_groups.values() if len(rows) > 1
    ]
    if duplicate_meds:
        names = [
            f"{rows[0].get('name') or '药物'} ×{len(rows)}"
            for rows in duplicate_meds[:5]
        ]
        add(
            "medication_duplicate", "warning",
            f"{len(duplicate_meds)} 组重复用药",
            "、".join(names),
            "确认是否为重复登记，保留一条即可。",
            "medication", len(duplicate_meds),
        )

    vaccination_groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for item in vaccinations:
        key = (
            item.get("profile") or "",
            str(item.get("vaccine_name") or "").strip().lower(),
            int(item.get("dose_number") or 1),
            str(item.get("vaccinated_at") or "")[:10],
        )
        if not key[1]:
            continue
        vaccination_groups.setdefault(key, []).append(item)
    duplicate_vaccines = [
        rows for rows in vaccination_groups.values() if len(rows) > 1
    ]
    if duplicate_vaccines:
        names = [
            f"{rows[0].get('vaccine_name')} "
            f"第{rows[0].get('dose_number') or 1}剂"
            for rows in duplicate_vaccines[:5]
        ]
        add(
            "vaccination_duplicate", "warning",
            f"{len(duplicate_vaccines)} 组重复疫苗记录",
            "、".join(names),
            "核对接种记录后删除重复条目。",
            "vaccination", len(duplicate_vaccines),
        )

    care_groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for item in care_items:
        if not item.get("active"):
            continue
        key = (
            item.get("profile") or "",
            str(item.get("title") or "").strip().lower(),
        )
        if not key[1]:
            continue
        care_groups.setdefault(key, []).append(item)
    duplicate_care = [
        rows for rows in care_groups.values() if len(rows) > 1
    ]
    if duplicate_care:
        add(
            "care_duplicate", "warning",
            f"{len(duplicate_care)} 组重复复查计划",
            "、".join(
                f"{rows[0].get('title') or '复查'} ×{len(rows)}"
                for rows in duplicate_care[:5]
            ),
            "确认是否重复登记，保留或停用其中一条。",
            "care", len(duplicate_care),
        )

    today = datetime.now().strftime("%Y-%m-%d")
    # 今天到期不算逾期：提醒抽屉里「已逾期」与「今天到期」是分开的两组
    overdue_reminders = [
        item for item in reminders
        if str(item.get("due_at") or "")[:10] < today
    ]
    if overdue_reminders:
        add(
            "reminder_overdue", "info",
            f"{len(overdue_reminders)} 条提醒已逾期",
            "",
            "处理后标记完成或调整日期，避免长期堆积。",
            "reminder", len(overdue_reminders),
        )

    stock_issues = [
        item for item in medications
        if item.get("active")
        and (item.get("expired") or item.get("out_of_stock"))
    ]
    if stock_issues:
        add(
            "medication_stock", "warning",
            f"{len(stock_issues)} 种在用药物已过期或缺货",
            "、".join(
                str(item.get("name") or "")
                for item in stock_issues[:5]
            ),
            "及时补货或更新用药清单。",
            "medication", len(stock_issues),
        )

    file_names = {
        os.path.normcase(name) for name in attachment_files
    }
    file_sizes = {
        os.path.normcase(name): int(info.get("size") or 0)
        for name, info in attachment_files.items()
    }
    missing_attachments = [
        item for item in attachments
        if os.path.normcase(str(item.get("stored_name") or ""))
        not in file_names
    ]
    size_mismatched = []
    for item in attachments:
        key = os.path.normcase(str(item.get("stored_name") or ""))
        if key not in file_sizes:
            continue
        try:
            db_size = int(item.get("size") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if db_size != file_sizes[key]:
            size_mismatched.append(item)
    if missing_attachments:
        add(
            "attachment_missing", "warning",
            f"{len(missing_attachments)} 份附件文件缺失",
            "、".join(
                str(item.get("original_name") or "附件")
                for item in missing_attachments[:5]
            ),
            "在就医资料中运行完整性检查，必要时删除缺失登记。",
            "attachment", len(missing_attachments),
        )
    if size_mismatched:
        add(
            "attachment_size_mismatch", "warning",
            f"{len(size_mismatched)} 份附件文件大小与登记不一致",
            "、".join(
                str(item.get("original_name") or "附件")
                for item in size_mismatched[:5]
            ),
            "文件可能被截断或替换，建议重新上传或删除后重试。",
            "attachment", len(size_mismatched),
        )

    attachment_groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for item in attachments:
        name = str(item.get("original_name") or "").strip().lower()
        if not name:
            continue
        key = (
            item.get("profile") or "",
            name,
            int(item.get("size") or 0),
        )
        attachment_groups.setdefault(key, []).append(item)
    duplicate_attachments = [
        rows for rows in attachment_groups.values() if len(rows) > 1
    ]
    if duplicate_attachments:
        names = [
            f"{rows[0].get('original_name') or '附件'} ×{len(rows)}"
            for rows in duplicate_attachments[:5]
        ]
        add(
            "attachment_duplicate", "warning",
            f"{len(duplicate_attachments)} 组附件可能重复",
            "、".join(names),
            "核对文件名与大小，确认后可删除多余附件。",
            "attachment", len(duplicate_attachments),
            duplicate_attachments[0][0].get("original_name") or "",
        )

    issues.sort(
        key=lambda item: (
            DATA_QUALITY_LEVEL_ORDER.get(item["level"], 9),
            -item["count"],
        )
    )
    return {
        "profile": profile or "",
        "total": len(issues),
        "issues": issues,
    }


async def _list_attachments_paged(
    store,
    profile: Optional[str] = None,
    start: str = "",
    end: str = "",
) -> List[Dict[str, Any]]:
    """一次读取附件登记（时间线与健康搜索只需轻量字段）。"""
    return await asyncio.to_thread(
        store.list_all_attachments, profile, start, end
    )


@app.get("/api/timeline")
async def health_timeline(
    profile: Optional[str] = None,
    days: int = 30,
    limit: int = 100,
    date: Optional[str] = None,
    type: Optional[str] = None,
    only_alert: bool = False,
    only_risk: bool = False,
    q: str = "",
):
    """健康时间线：指标、症状、用药打卡与会诊按时间倒序合并。"""
    from memory import get_session_store
    from memory.session_store import (
        DAILY_ACCUMULATING_METRICS,
        LOWER_BOUND_TARGET_METRICS, METRIC_TYPES,
        metric_context_label, metric_over_target,
    )

    day = str(date or "").strip()
    if day:
        try:
            day = datetime.strptime(day, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise HTTPException(
                status_code=400, detail="日期格式应为 YYYY-MM-DD"
            )
    days = max(1, min(int(days or 30), 365))
    limit = max(1, min(int(limit or 100), 100000))
    timeline_types = {
        "metric", "symptom", "medication", "vaccination",
        "appointment", "lab", "care", "visit", "consultation",
        "attachment",
    }
    type_key = str(type or "").strip().lower()
    if type_key not in timeline_types:
        # 未知类型按未筛选处理，避免所有来源被误截到 1 条
        type_key = ""

    def source_limit(kind: str) -> int:
        """单个数据源最多读取多少行。

        每类都按时间倒序返回，5×limit（至少 1000）足够覆盖全局前 limit 条
        与“加载更多”分页，同时避免把 10 万行全部物化成事件字典。
        q/alert/risk 是合并后的后置过滤，命中行可能落在截断之外，
        因此带筛选时放宽读取上限。type 指定时其余来源只取 1 条。
        """
        if type_key and type_key != kind:
            return 1
        if str(q or "").strip() or only_alert or only_risk:
            return min(max(limit * 20, 5000), 20000)
        return max(limit * 5, 1000)

    store = get_session_store()
    if day:
        start = day
        window_days = 0
    else:
        start = (
            datetime.now() - timedelta(days=days - 1)
        ).strftime("%Y-%m-%d")
        window_days = days
    window_end = day or ""
    attachment_end = day or datetime.now().strftime("%Y-%m-%d")
    raw_metrics = await asyncio.to_thread(
        store.list_metrics,
        profile, None, source_limit("metric"), window_days, 0, "",
        start, window_end,
    )
    raw_symptoms = await asyncio.to_thread(
        store.list_symptoms,
        profile, source_limit("symptom"), window_days, 0,
        start, window_end,
    )
    raw_logs = await asyncio.to_thread(
        store.list_medication_logs,
        None, profile, source_limit("medication"), 0, window_days,
        start, window_end,
    )
    all_vaccinations = await asyncio.to_thread(
        store.list_vaccinations, profile, 100000
    )
    vaccination_end = day or datetime.now().strftime("%Y-%m-%d")
    raw_vaccinations = [
        item for item in all_vaccinations
        if start <= str(item.get("vaccinated_at") or "")[:10]
        <= vaccination_end
    ]
    latest_vaccination_ids = _latest_vaccination_ids(all_vaccinations)
    raw_appointments = await asyncio.to_thread(
        store.list_appointments,
        profile, None, False, source_limit("appointment"), 0,
        start, window_end,
    )
    raw_lab_results = await asyncio.to_thread(
        store.list_lab_results,
        profile, None, None, 0, source_limit("lab"), 0,
        start, window_end,
    )
    raw_care_items = await asyncio.to_thread(
        store.list_care_items,
        profile, False, False, source_limit("care"), start, window_end,
    )
    raw_visit_records = await asyncio.to_thread(
        store.list_visit_records,
        profile, 0, "", source_limit("visit"), start, window_end,
    )
    raw_attachments = await _list_attachments_paged(
        store, profile, start, attachment_end
    )
    session_end = (
        f"{day}T23:59:59" if day
        else datetime.now().replace(
            hour=23, minute=59, second=59
        ).isoformat(timespec="seconds")
    )
    raw_sessions = await asyncio.to_thread(
        store.list_sessions_for_timeline,
        profile, start, session_end, source_limit("consultation"), True,
    )
    from memory.session_store import is_deleted_profile_session

    raw_sessions = [
        item for item in raw_sessions
        if not is_deleted_profile_session(item.get("tags") or [])
    ]
    # 第195轮复核 [8]：与总览/周报同口径，按消息日期补入 created_at 在
    # 窗口外但窗口内有消息的旧会话
    try:
        timeline_msg_end = (
            (
                datetime.strptime(day, "%Y-%m-%d").date()
                + timedelta(days=1)
            ).isoformat()
            if day
            else (datetime.now().date() + timedelta(days=1)).isoformat()
        )
    except (ValueError, OverflowError):
        timeline_msg_end = f"{day}~" if day else "9999-12-31~"
    try:
        raw_msg_sessions = await asyncio.to_thread(
            store.sessions_with_messages_between,
            start, timeline_msg_end, profile,
        )
    except Exception:
        raw_msg_sessions = []
    timeline_known_ids = {
        str(item.get("id") or "") for item in raw_sessions
    }
    for msg_session in raw_msg_sessions:
        sid = str(msg_session.get("id") or "")
        if not sid or sid in timeline_known_ids:
            continue
        timeline_known_ids.add(sid)
        last_at = str(msg_session.get("last_at") or "")
        raw_sessions.append({
            "id": sid,
            "profile": msg_session.get("profile") or "",
            "title": msg_session.get("title") or "",
            "created_at": last_at,
            "updated_at": last_at,
            "message_count": int(msg_session.get("message_count") or 0),
            "tags": msg_session.get("tags") or [],
            "risk_text": msg_session.get("risk_text") or "",
        })
    targets = await asyncio.to_thread(store.list_metric_targets, None)
    target_map = {
        (item.get("profile") or "", item.get("metric")): item
        for item in targets
        if item.get("metric")
    }

    events: List[Dict[str, Any]] = []
    now_window = datetime.now()
    today_key = now_window.strftime("%Y-%m-%d")
    # 保留一周内的预约/复查，但不让几个月后的远期事件排在最前
    future_limit = (
        now_window + timedelta(days=7)
    ).strftime("%Y-%m-%d")

    def in_window(at: str, allow_future: bool = False) -> bool:
        if not at:
            return False
        if day:
            return at[:10] == day
        # 只有预约与复查允许展示未来一周内的事件；
        # 化验/就诊记录等的未来时间戳不应出现在“今天/近 N 天”
        end = future_limit if allow_future else today_key
        return start <= at[:10] <= end

    def format_value(value: Any) -> str:
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:g}"

    # 步数/饮水按自然日累计判定，单条记录只用于展示
    metric_day_totals: Dict[tuple, float] = {}
    for item in raw_metrics:
        metric = str(item.get("metric") or "")
        if metric not in DAILY_ACCUMULATING_METRICS:
            continue
        day_key = str(item.get("measured_at") or "")[:10]
        if not day_key:
            continue
        key = (str(item.get("profile") or ""), metric, day_key)
        metric_day_totals[key] = (
            metric_day_totals.get(key, 0.0)
            + float(item.get("value1") or 0)
        )

    for item in raw_metrics:
        at = str(item.get("measured_at") or "")
        if not in_window(at):
            continue
        label = METRIC_TYPES.get(
            item["metric"], (item["metric"], "", (0, 0))
        )[0]
        if (
            item["metric"] == "bp"
            and item.get("value2") is not None
        ):
            value = (
                f"{format_value(item['value1'])}/"
                f"{format_value(item['value2'])}"
            )
        else:
            value = format_value(item["value1"])
        unit = str(item.get("unit") or "").strip()
        context_label = metric_context_label(
            item["metric"], item.get("context")
        )
        value_text = f"{value} {unit}".strip()
        if context_label:
            value_text += f"（{context_label}）"
        target = target_map.get(
            (item.get("profile") or "", item["metric"])
        )
        if target is not None and item["metric"] in DAILY_ACCUMULATING_METRICS:
            day_total = metric_day_totals.get(
                (item.get("profile") or "", item["metric"], at[:10])
            )
            alert = bool(
                day_total is not None
                and metric_over_target(item["metric"], day_total, None, target)
            )
        else:
            alert = bool(
                target is not None
                and metric_over_target(
                    item["metric"], item["value1"], item.get("value2"), target
                )
            )
        from memory.session_store import critical_metric_alerts

        critical_alerts = critical_metric_alerts(
            item["metric"], item["value1"], item.get("value2")
        )
        if critical_alerts:
            alert = True
        events.append({
            "type": "metric",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": label,
            "value": value_text,
            "note": item.get("note", ""),
            "alert": alert,
            "critical": bool(critical_alerts),
            "critical_message": (
                critical_alerts[0]["message"] if critical_alerts else ""
            ),
            "target_direction": (
                "low"
                if item["metric"] in LOWER_BOUND_TARGET_METRICS
                else "high"
            ),
        })
    for item in raw_symptoms:
        at = str(item.get("recorded_at") or "")
        if not in_window(at):
            continue
        events.append({
            "type": "symptom",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("symptom", ""),
            "value": f"{int(item.get('severity') or 0)}/10",
            "note": item.get("note", ""),
            "alert": False,
        })
    for item in raw_logs:
        at = str(item.get("taken_at") or "")
        if not in_window(at):
            continue
        skipped = bool(item.get("skipped"))
        details = [
            str(item.get("medication_dose") or "").strip(),
            "未服" if skipped else "打卡",
        ]
        if skipped and item.get("skip_reason_label"):
            details.append(str(item["skip_reason_label"]))
        events.append({
            "type": "medication",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("medication_name") or "用药打卡",
            "value": " · ".join(part for part in details if part),
            "note": item.get("note", ""),
            "alert": False,
        })

    for item in raw_vaccinations:
        at = str(item.get("vaccinated_at") or "")
        if not in_window(at):
            continue
        next_due = str(item.get("next_due") or "")[:10]
        today = datetime.now().strftime("%Y-%m-%d")
        events.append({
            "type": "vaccination",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("vaccine_name") or "疫苗接种",
            "value": f"第 {int(item.get('dose_number') or 1)} 剂"
            + (f" · 下一剂 {next_due}" if next_due else ""),
            "note": item.get("note", ""),
            "alert": bool(
                int(item.get("id") or 0) in latest_vaccination_ids
                and next_due
                and next_due <= today
            ),
        })

    for item in raw_appointments:
        at = str(item.get("scheduled_at") or "")
        if not in_window(at, allow_future=True):
            continue
        status_labels = {
            "upcoming": "待就诊",
            "completed": "已完成",
            "cancelled": "已取消",
        }
        details = [
            item.get("department") or "",
            item.get("doctor") or "",
            item.get("location") or "",
        ]
        details = [part for part in details if part]
        value = " · ".join(details)
        label = status_labels.get(item.get("status") or "", "")
        if label:
            value = f"{label} · {value}" if value else label
        events.append({
            "type": "appointment",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("title") or "就诊预约",
            "value": value,
            "note": item.get("note", ""),
            "alert": bool(
                item.get("status") == "upcoming"
                and (item.get("soon") or item.get("is_past"))
            ),
        })

    for item in raw_lab_results:
        at = str(item.get("tested_at") or "")
        if not in_window(at):
            continue
        value = f"{float(item.get('value') or 0):g}"
        unit = str(item.get("unit") or "")
        if unit:
            value += f" {unit}"
        ref_text = str(item.get("ref_text") or "")
        if ref_text:
            value += f"（参考 {ref_text}）"
        events.append({
            "type": "lab",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("item") or "化验结果",
            "value": value,
            "note": item.get("note", ""),
            "critical": bool(item.get("critical")),
            "critical_message": (
                ((item.get("critical_alerts") or [{}])[0]).get("message") or ""
            ),
            "alert": bool(item.get("abnormal") or item.get("critical")),
        })

    for item in raw_care_items:
        if not item.get("active"):
            continue
        at = str(item.get("next_due_at") or "")
        if not in_window(at, allow_future=True):
            continue
        days_until = item.get("days_until")
        value_parts = []
        if item.get("interval_days"):
            value_parts.append(f"每 {int(item['interval_days'])} 天")
        if days_until is not None:
            if item.get("overdue"):
                value_parts.append(f"已逾期 {abs(int(days_until))} 天")
            elif days_until == 0:
                value_parts.append("今天到期")
            else:
                value_parts.append(f"{int(days_until)} 天后")
        events.append({
            "type": "care",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("title") or "复查计划",
            "value": " · ".join(value_parts),
            "note": item.get("note", ""),
            "alert": bool(item.get("overdue") or item.get("due_soon")),
        })

    for item in raw_visit_records:
        at = str(item.get("visit_date") or "")
        if not in_window(at):
            continue
        details = [
            item.get("department") or "",
            item.get("doctor") or "",
            item.get("facility") or "",
        ]
        details = [part for part in details if part]
        value = " · ".join(details)
        if item.get("next_followup_date"):
            followup = f"下次复诊 {item['next_followup_date']}"
            value = f"{value} · {followup}" if value else followup
        events.append({
            "type": "visit",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("diagnosis") or "就诊记录",
            "value": value,
            "note": item.get("note", ""),
            "alert": False,
        })

    for item in raw_attachments:
        at = str(item.get("created_at") or "")
        if not in_window(at):
            continue
        value = " · ".join(part for part in (
            item.get("kind_label") or "",
            item.get("note") or "",
        ) if part)
        events.append({
            "type": "attachment",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": item.get("original_name") or "附件",
            "value": value,
            "note": "",
            "alert": False,
            "kind": item.get("kind") or "other",
            "ref_id": int(item.get("ref_id") or 0),
            "mime": item.get("mime") or "",
        })

    for item in raw_sessions:
        at = str(item.get("created_at") or "")
        if not in_window(at):
            continue
        message_count = int(item.get("message_count") or 0)
        if message_count <= 0:
            continue
        risk = parse_risk_level(item.get("risk_text") or item.get("last_answer"))
        risk_label = RISK_LEVEL_LABELS.get(risk, "")
        events.append({
            "type": "consultation",
            "at": at,
            "id": item.get("id"),
            "profile": item.get("profile", ""),
            "title": str(item.get("title") or "").strip() or "会诊记录",
            "value": f"会诊 · {message_count} 条消息"
            + (f" · {risk_label}" if risk_label else ""),
            "note": "",
            "alert": False,
            "risk": risk,
        })

    def sort_key(event: Dict[str, Any]):
        event_id = event.get("id")
        if isinstance(event_id, int):
            return (event["at"], 0, event_id)
        return (event["at"], 1, str(event_id or ""))

    events.sort(key=sort_key, reverse=True)
    if type_key:
        events = [
            event for event in events if event.get("type") == type_key
        ]
    if only_alert:
        events = [event for event in events if event.get("alert")]
    if only_risk:
        events = [
            event for event in events
            if event.get("type") == "consultation"
            and event.get("risk") in ("high", "emergency")
        ]
    query = str(q or "").strip().lower()
    if query:
        events = [
            event for event in events
            if query in " ".join(
                str(event.get(key) or "")
                for key in ("title", "value", "note", "profile")
            ).lower()
        ]
    return {
        "events": events[:limit],
        "total": len(events),
        "days": days,
        "start": start,
        "date": day,
    }


@app.get("/api/timeline/export.csv")
async def export_timeline_csv(
    profile: Optional[str] = None,
    days: int = 30,
    type: Optional[str] = None,
    only_alert: bool = False,
    only_risk: bool = False,
    q: str = "",
    date: Optional[str] = None,
):
    """导出健康时间线 CSV（带 BOM），可按档案、天数、类型、异常、高危会诊与关键字筛选。"""
    import csv
    import io

    data = await health_timeline(
        profile=profile, days=days, limit=100000, date=date,
        type=type, only_alert=only_alert, only_risk=only_risk, q=q,
    )
    if data["total"] > len(data["events"]):
        raise HTTPException(
            status_code=400,
            detail="时间线事件过多，请缩小时间范围或增加筛选条件后重试。",
        )
    type_labels = {
        "metric": "指标",
        "symptom": "症状",
        "medication": "用药",
        "vaccination": "疫苗",
        "appointment": "就诊",
        "lab": "化验",
        "care": "复查",
        "visit": "就诊记录",
        "consultation": "会诊",
        "attachment": "资料",
    }
    events = data["events"]
    rows = [["时间", "类型", "项目", "数值", "患者档案", "备注", "异常"]]
    for event in events:
        rows.append([
            csv_safe_cell(event.get("at", "")),
            type_labels.get(event.get("type"), event.get("type", "")),
            csv_safe_cell(event.get("title", "")),
            csv_safe_cell(event.get("value", "")),
            csv_safe_cell(event.get("profile", "")),
            csv_safe_cell(event.get("note", "")),
            "是" if event.get("alert") else "",
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = f"medix-timeline-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


HEALTH_SEARCH_TYPE_LABELS = {
    "metric": "指标",
    "symptom": "症状",
    "medication": "用药",
    "lab": "化验",
    "vaccination": "疫苗",
    "appointment": "预约",
    "care": "复查",
    "visit": "就诊",
    "allergy": "过敏",
    "condition": "慢病",
    "reminder": "提醒",
    "attachment": "资料",
}
HEALTH_SEARCH_TYPE_ORDER = tuple(HEALTH_SEARCH_TYPE_LABELS)
HEALTH_SEARCH_MAX_QUERY_CHARS = 80
HEALTH_SEARCH_PER_TYPE_LIMIT = 20


def _health_search_text(*fields: Any) -> str:
    return " ".join(str(field or "") for field in fields).lower()


def _health_search_number(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return f"{value:g}"
    return str(value)


def _health_search_prefilter(type_key: str, key: str) -> str:
    """返回可安全下推到 SQL 的预过滤词；空串表示不能下推。

    只有查询不可能命中 Python 侧拼出的派生文本（指标中文名、状态标签、
    化验参考范围等）时才下推，确保 SQL 结果是最终结果的超集。
    """
    if not key:
        return ""
    if " " in key:
        # 多词查询需要跨字段匹配，单列 LIKE 会把“症状 + 备注”这类
        # 命中整串丢掉，因此不下推，交给 Python 侧合并文本匹配
        return ""
    if type_key == "metric":
        # 中文指标名/情境名由调用方翻译成存储代码后并入 SQL；
        # 此处仍返回原始查询用于匹配备注、单位等存储文本
        return key
    if type_key == "medication":
        return "" if key in "在用" or key in "停用" else key
    if type_key == "lab":
        if "–" in key or "≥" in key or "≤" in key:
            return ""
        if any(character.isdigit() for character in key):
            return ""
        return "" if any(
            key in label for label in ("偏高", "偏低", "危急值")
        ) else key
    if type_key == "vaccination":
        if any(character.isdigit() for character in key):
            return ""
        return "" if "第" in key or "剂" in key else key
    if type_key == "appointment":
        return "" if any(
            key in label for label in ("待就诊", "已完成", "已取消")
        ) else key
    if type_key == "care":
        return "" if key in "已停用" else key
    if type_key == "allergy":
        return "" if any(
            key in label
            for label in ("轻度", "中度", "重度", "药物", "食物",
                          "环境", "其他", "已停用")
        ) else key
    if type_key == "condition":
        return "" if any(
            key in label
            for label in ("管理中", "已控制", "已痊愈", "轻度", "中度",
                          "重度")
        ) else key
    if type_key == "reminder":
        return "" if key in "已完成" or key in "待处理" else key
    if type_key == "symptom" or type_key == "visit":
        return key
    # 附件与其余类型的匹配依赖关联记录或派生文本，不做 SQL 预过滤
    return ""


def _health_search_metric_filters(key: str):
    """把中文指标名/情境名翻译为存储代码，供 SQL 预过滤使用。"""
    from memory.session_store import METRIC_CONTEXT_LABELS, METRIC_TYPES

    codes = [
        code for code, (label, _unit, _range) in METRIC_TYPES.items()
        if key in str(label or "").lower()
    ]
    contexts = [
        code for code, label in METRIC_CONTEXT_LABELS.items()
        if key in str(label or "").lower()
    ]
    return codes, contexts


@app.get("/api/health/search")
async def health_search(
    q: str = "",
    profile: Optional[str] = None,
    limit: int = 50,
    per_type_limit: int = Query(
        HEALTH_SEARCH_PER_TYPE_LIMIT, include_in_schema=False
    ),
    only_type: str = Query("", alias="type", include_in_schema=False),
):
    """跨健康记录搜索：指标、症状、用药、化验、疫苗、预约、复查、就诊、过敏、慢病、提醒与就医资料。"""
    from memory import get_session_store
    from memory.session_store import METRIC_TYPES, metric_context_label

    per_type_limit = max(
        1, min(int(per_type_limit or HEALTH_SEARCH_PER_TYPE_LIMIT), 200)
    )
    only_type = str(only_type or "").strip()
    if only_type and only_type not in HEALTH_SEARCH_TYPE_ORDER:
        raise HTTPException(status_code=400, detail="未知的搜索类型")

    query = " ".join(str(q or "").split())[:HEALTH_SEARCH_MAX_QUERY_CHARS]
    if not query:
        raise HTTPException(status_code=400, detail="请输入搜索关键字")
    key = query.lower()
    limit = max(1, min(int(limit or 50), 200))
    store = get_session_store()

    sql_queries = {
        type_key: _health_search_prefilter(type_key, key)
        for type_key in HEALTH_SEARCH_TYPE_ORDER
    }
    metric_codes: List[str] = []
    metric_contexts: List[str] = []
    if sql_queries["metric"]:
        # 只有 LIKE 预过滤生效时才附加指标代码；多词查询关闭下推后，
        # 单靠 metric IN (...) 会丢掉备注命中其它指标的记录
        metric_codes, metric_contexts = _health_search_metric_filters(key)

    (
        metrics, symptoms, medications, labs, vaccinations,
        appointments, care_items, visits, allergies, conditions,
        reminders, attachments,
    ) = await asyncio.gather(
        asyncio.to_thread(
            store.list_metrics, profile, None, 100000, 0, 0, "",
            search_q=sql_queries["metric"],
            search_metric_codes=metric_codes,
            search_contexts=metric_contexts,
        ),
        asyncio.to_thread(
            store.list_symptoms, profile, 100000, 0, 0,
            search_q=sql_queries["symptom"],
        ),
        asyncio.to_thread(
            store.list_medications, profile, False, 100000, 0, 7,
            search_q=sql_queries["medication"],
        ),
        asyncio.to_thread(
            store.list_lab_results, profile, None, None, 0, 100000, 0,
            search_q=sql_queries["lab"],
        ),
        asyncio.to_thread(
            store.list_vaccinations, profile, 100000,
            search_q=sql_queries["vaccination"],
        ),
        asyncio.to_thread(
            store.list_appointments, profile, None, False, 100000, 0,
            q=sql_queries["appointment"],
        ),
        asyncio.to_thread(
            store.list_care_items, profile, False, False, 100000,
            q=sql_queries["care"],
        ),
        asyncio.to_thread(
            store.list_visit_records, profile, 0, "", 100000,
            search_q=sql_queries["visit"],
        ),
        asyncio.to_thread(
            store.list_allergies, profile, False, None,
            sql_queries["allergy"], 100000,
        ),
        asyncio.to_thread(
            store.list_conditions, profile, False, None, 100000,
            sql_queries["condition"],
        ),
        asyncio.to_thread(
            store.list_reminders, True, profile,
            search_q=sql_queries["reminder"],
        ),
        _list_attachments_paged(store, profile),
    )

    buckets: Dict[str, List[Dict[str, Any]]] = {
        type_key: [] for type_key in HEALTH_SEARCH_TYPE_ORDER
    }

    def add(
        type_key: str,
        row: Dict[str, Any],
        matched: bool,
        title: str,
        detail: str,
        at: Any,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not matched:
            return
        item = {
            "type": type_key,
            "label": HEALTH_SEARCH_TYPE_LABELS[type_key],
            "id": int(row.get("id") or 0),
            "profile": row.get("profile") or "",
            "title": str(title)[:120],
            "detail": str(detail)[:200],
            "at": str(at or "")[:19],
        }
        if extra:
            item.update(extra)
        buckets[type_key].append(item)

    for row in metrics:
        metric = str(row.get("metric") or "")
        label, unit, _ = METRIC_TYPES.get(metric, (metric, "", None))
        context = metric_context_label(metric, row.get("context"))
        value1 = _health_search_number(row.get("value1"))
        value2 = _health_search_number(row.get("value2"))
        value_text = f"{value1}/{value2}" if value2 else value1
        matched = key in _health_search_text(
            label, metric, unit, context, row.get("note")
        )
        add(
            "metric", row, matched,
            f"{label} {value_text} {unit}".strip(),
            " · ".join(part for part in (
                row.get("profile") or "",
                context,
                row.get("note") or "",
            ) if part),
            row.get("measured_at"),
            {"metric": metric},
        )

    for row in symptoms:
        severity = _health_search_number(row.get("severity"))
        matched = key in _health_search_text(
            row.get("symptom"), row.get("note")
        )
        add(
            "symptom", row, matched,
            f"{row.get('symptom') or '症状'} {severity}/10",
            " · ".join(part for part in (
                row.get("profile") or "",
                row.get("note") or "",
            ) if part),
            row.get("recorded_at"),
        )

    for row in medications:
        active = bool(row.get("active"))
        matched = key in _health_search_text(
            row.get("name"), row.get("dose"), row.get("frequency"),
            "在用" if active else "停用", row.get("note"),
        )
        add(
            "medication", row, matched,
            f"{row.get('name') or '药物'} {row.get('dose') or ''}".strip(),
            " · ".join(part for part in (
                row.get("profile") or "",
                row.get("frequency") or "",
                "在用" if active else "停用",
                row.get("note") or "",
            ) if part),
            row.get("updated_at") or row.get("started_at")
            or row.get("created_at"),
        )

    for row in labs:
        abnormal = (
            "偏高" if row.get("abnormal_high")
            else "偏低" if row.get("abnormal_low") else ""
        )
        if row.get("critical"):
            abnormal = f"{abnormal} 危急值".strip()
        value = _health_search_number(row.get("value"))
        matched = key in _health_search_text(
            row.get("item"), row.get("panel"), row.get("lab_name"),
            row.get("unit"), row.get("ref_text"), abnormal, row.get("note"),
        )
        add(
            "lab", row, matched,
            f"{row.get('item') or '化验'} {value} "
            f"{row.get('unit') or ''}".strip(),
            " · ".join(part for part in (
                row.get("profile") or "",
                row.get("panel") or "",
                row.get("lab_name") or "",
                abnormal,
                f"参考 {row.get('ref_text')}" if row.get("ref_text") else "",
                row.get("note") or "",
            ) if part),
            row.get("tested_at"),
        )

    for row in vaccinations:
        dose = _health_search_number(row.get("dose_number")) or "1"
        matched = key in _health_search_text(
            row.get("vaccine_name"), row.get("note")
        )
        add(
            "vaccination", row, matched,
            f"{row.get('vaccine_name') or '疫苗'} 第{dose}剂",
            " · ".join(part for part in (
                row.get("profile") or "",
                f"下一剂 {row.get('next_due')}" if row.get("next_due") else "",
                row.get("note") or "",
            ) if part),
            row.get("vaccinated_at"),
        )

    for row in appointments:
        status = {
            "upcoming": "待就诊",
            "completed": "已完成",
            "cancelled": "已取消",
        }.get(str(row.get("status") or ""), str(row.get("status") or ""))
        matched = key in _health_search_text(
            row.get("title"), row.get("department"), row.get("doctor"),
            row.get("location"), status, row.get("note"),
        )
        add(
            "appointment", row, matched,
            row.get("title") or "就诊预约",
            " · ".join(part for part in (
                row.get("profile") or "",
                status,
                row.get("department") or "",
                row.get("doctor") or "",
                row.get("location") or "",
                row.get("scheduled_at") or "",
                row.get("note") or "",
            ) if part),
            row.get("scheduled_at"),
        )

    for row in care_items:
        interval = _health_search_number(row.get("interval_days"))
        matched = key in _health_search_text(
            row.get("title"),
            "已停用" if not row.get("active") else "",
            row.get("note"),
        )
        add(
            "care", row, matched,
            row.get("title") or "复查",
            " · ".join(part for part in (
                row.get("profile") or "",
                f"每 {interval} 天" if interval else "",
                f"下次 {row.get('next_due_at')}"
                if row.get("next_due_at") else "",
                "已停用" if not row.get("active") else "",
                row.get("note") or "",
            ) if part),
            row.get("next_due_at"),
        )

    for row in visits:
        matched = key in _health_search_text(
            row.get("diagnosis"), row.get("department"), row.get("doctor"),
            row.get("facility"), row.get("advice"),
            row.get("prescription"), row.get("note"),
        )
        add(
            "visit", row, matched,
            row.get("diagnosis") or "就诊记录",
            " · ".join(part for part in (
                row.get("profile") or "",
                row.get("visit_date") or "",
                row.get("department") or "",
                row.get("doctor") or "",
                row.get("facility") or "",
                row.get("advice") or "",
                row.get("prescription") or "",
                row.get("note") or "",
            ) if part),
            row.get("visit_date"),
        )

    visit_map = {
        int(row["id"]): row for row in visits if row.get("id")
    }
    lab_map = {
        int(row["id"]): row for row in labs if row.get("id")
    }
    for row in attachments:
        ref_id = int(row.get("ref_id") or 0)
        ref_label = ""
        if row.get("kind") == "visit" and ref_id in visit_map:
            visit = visit_map[ref_id]
            ref_label = " · ".join(part for part in (
                str(visit.get("visit_date") or "")[:10],
                visit.get("department") or "",
                visit.get("diagnosis") or "",
            ) if part)
        elif row.get("kind") == "lab" and ref_id in lab_map:
            lab = lab_map[ref_id]
            try:
                value = f"{float(lab.get('value')):g}"
            except (TypeError, ValueError, OverflowError):
                value = str(lab.get("value") or "")
            result = f"{lab.get('item') or '化验'} {value}".strip()
            if lab.get("unit"):
                result += f" {lab['unit']}"
            ref_label = " · ".join(part for part in (
                str(lab.get("tested_at") or "")[:10],
                result,
                lab.get("panel") or "",
            ) if part)
        matched = key in _health_search_text(
            row.get("original_name"), row.get("note"),
            row.get("kind_label"), row.get("profile"), ref_label,
        )
        add(
            "attachment", row, matched,
            row.get("original_name") or "附件",
            " · ".join(part for part in (
                row.get("profile") or "",
                row.get("kind_label") or "",
                ref_label,
                row.get("note") or "",
            ) if part),
            row.get("created_at"),
            {
                "kind": row.get("kind") or "other",
                "ref_id": ref_id,
                "mime": row.get("mime") or "",
            },
        )

    severity_labels = {"mild": "轻度", "moderate": "中度", "severe": "重度"}
    kind_labels = {
        "drug": "药物",
        "food": "食物",
        "environment": "环境",
        "other": "其他",
    }
    for row in allergies:
        severity = severity_labels.get(str(row.get("severity") or ""), "")
        kind = kind_labels.get(str(row.get("kind") or ""), "")
        matched = key in _health_search_text(
            row.get("substance"), row.get("reaction"), severity, kind,
            "已停用" if not row.get("active") else "",
            row.get("note"),
        )
        add(
            "allergy", row, matched,
            row.get("substance") or "过敏原",
            " · ".join(part for part in (
                row.get("profile") or "",
                kind,
                severity,
                row.get("reaction") or "",
                "已停用" if not row.get("active") else "",
                row.get("note") or "",
            ) if part),
            row.get("noted_at"),
        )

    status_labels = {
        "active": "管理中",
        "controlled": "已控制",
        "resolved": "已痊愈",
    }
    for row in conditions:
        status = status_labels.get(str(row.get("status") or ""), "")
        severity = severity_labels.get(str(row.get("severity") or ""), "")
        matched = key in _health_search_text(
            row.get("name"), row.get("icd10"), status, severity,
            row.get("note"),
        )
        add(
            "condition", row, matched,
            row.get("name") or "慢病",
            " · ".join(part for part in (
                row.get("profile") or "",
                status,
                severity,
                row.get("icd10") or "",
                row.get("note") or "",
            ) if part),
            row.get("diagnosed_at") or row.get("updated_at"),
        )

    for row in reminders:
        done = bool(row.get("done"))
        matched = key in _health_search_text(
            row.get("title"),
            "已完成" if done else "待处理",
            row.get("note"),
        )
        add(
            "reminder", row, matched,
            row.get("title") or "提醒",
            " · ".join(part for part in (
                row.get("profile") or "",
                f"到期 {row.get('due_at')}" if row.get("due_at") else "",
                "已完成" if done else "待处理",
                row.get("note") or "",
            ) if part),
            row.get("due_at"),
        )

    counts = {
        type_key: len(items) for type_key, items in buckets.items()
    }
    if only_type:
        # 按类型导出时先收窄类型再套全局上限，避免其它类型占满 200 条
        counts = {only_type: counts.get(only_type, 0)}
    results: List[Dict[str, Any]] = []
    for type_key in (
        (only_type,) if only_type else HEALTH_SEARCH_TYPE_ORDER
    ):
        items = sorted(
            buckets[type_key], key=lambda item: item["at"], reverse=True
        )
        results.extend(items[:per_type_limit])
    results.sort(key=lambda item: (item["at"], item["id"]), reverse=True)
    shown = results[:limit]
    return {
        "query": query,
        "total": sum(counts.values()),
        "returned": len(shown),
        "truncated": sum(counts.values()) > len(shown),
        "counts": counts,
        "results": shown,
    }


@app.get("/api/health/search/export.csv")
async def export_health_search_csv(
    q: str = "",
    profile: Optional[str] = None,
    type_: str = Query("", alias="type"),
):
    """导出全局健康搜索结果 CSV（带 BOM，最多 200 条）。"""
    import csv
    import io

    type_key = str(type_ or "").strip()
    if type_key and type_key not in HEALTH_SEARCH_TYPE_ORDER:
        raise HTTPException(status_code=400, detail="未知的搜索类型")
    data = await health_search(
        q=q,
        profile=profile,
        limit=200,
        per_type_limit=200,
        only_type=type_key,
    )
    items = data.get("results") or []
    rows = [["类型", "时间", "患者档案", "标题", "详情"]]
    for item in items:
        rows.append([
            csv_safe_cell(item.get("label") or ""),
            csv_safe_cell(str(item.get("at") or "")),
            csv_safe_cell(item.get("profile") or ""),
            csv_safe_cell(item.get("title") or ""),
            csv_safe_cell(item.get("detail") or ""),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    filename = (
        "medix-health-search-"
        + datetime.now().strftime("%Y%m%d")
        + ".csv"
    )
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/health/bp-monitoring")
async def health_bp_monitoring(
    profile: Optional[str] = None,
    days: int = 7,
    start: Optional[str] = None,
):
    """家庭血压监测：统计晨起/睡前时段完成度与均值，不判断是否达标。"""
    from memory import get_session_store

    days = max(1, min(int(days or 7), 30))
    today = datetime.now().date()
    start_text = str(start or "").strip()
    if start_text:
        try:
            start_date = datetime.strptime(start_text, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(
                status_code=400, detail="开始日期格式应为 YYYY-MM-DD"
            )
    else:
        start_date = today - timedelta(days=days - 1)
    if start_date > today:
        raise HTTPException(status_code=400, detail="开始日期不能晚于今天")
    if (today - start_date).days > 90:
        raise HTTPException(
            status_code=400, detail="开始日期距今天不能超过 90 天"
        )
    planned_end = start_date + timedelta(days=days - 1)
    end_date = min(planned_end, today)
    start_key = start_date.isoformat()
    end_key = end_date.isoformat()
    window_days = (today - start_date).days + 1
    store = get_session_store()
    raw = await asyncio.to_thread(
        store.list_metrics, profile, "bp", 100000, window_days, 0, ""
    )
    records = [
        item for item in raw
        if start_key <= str(item.get("measured_at") or "")[:10] <= end_key
    ]

    def _analyze(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        slots: Dict[str, set] = {}
        per_day_counts: Dict[str, int] = {}
        morning: List[Tuple[float, float]] = []
        evening: List[Tuple[float, float]] = []
        all_values: List[Tuple[float, float]] = []
        unlabeled = 0
        for item in rows:
            day = str(item.get("measured_at") or "")[:10]
            try:
                systolic = float(item.get("value1"))
                raw_diastolic = item.get("value2")
                diastolic = (
                    float(raw_diastolic)
                    if raw_diastolic is not None else 0.0
                )
            except (TypeError, ValueError, OverflowError):
                continue
            per_day_counts[day] = per_day_counts.get(day, 0) + 1
            all_values.append((systolic, diastolic))
            context = str(item.get("context") or "").strip().lower()
            if context == "morning":
                morning.append((systolic, diastolic))
                slots.setdefault(day, set()).add("morning")
            elif context == "evening":
                evening.append((systolic, diastolic))
                slots.setdefault(day, set()).add("evening")
            else:
                unlabeled += 1

        labels = {"morning": "晨起", "evening": "睡前"}
        daily: List[Dict[str, Any]] = []
        missing: List[Dict[str, Any]] = []
        completed_slots = 0
        expected_slots = 0
        current = start_date
        while current <= end_date:
            key = current.isoformat()
            done = slots.get(key, set())
            expected_slots += 2
            completed_slots += len(done)
            missing_contexts = [
                context for context in ("morning", "evening")
                if context not in done
            ]
            daily.append({
                "date": key,
                "morning": "morning" in done,
                "evening": "evening" in done,
                "readings": per_day_counts.get(key, 0),
            })
            if missing_contexts:
                missing.append({
                    "date": key,
                    "missing": missing_contexts,
                    "labels": [
                        labels[context] for context in missing_contexts
                    ],
                })
            current += timedelta(days=1)

        def _average(rows_in: List[Tuple[float, float]]) -> Dict[str, Any]:
            if not rows_in:
                return {
                    "count": 0,
                    "avg_systolic": None,
                    "avg_diastolic": None,
                }
            return {
                "count": len(rows_in),
                "avg_systolic": round(
                    sum(row[0] for row in rows_in) / len(rows_in), 1
                ),
                "avg_diastolic": round(
                    sum(row[1] for row in rows_in) / len(rows_in), 1
                ),
            }

        diff = None
        if morning and evening:
            raw_morning = sum(row[0] for row in morning) / len(morning)
            raw_evening = sum(row[0] for row in evening) / len(evening)
            diff = round(raw_morning - raw_evening + 1e-9, 1)
        return {
            "expected_slots": expected_slots,
            "completed_slots": completed_slots,
            "completion_rate": (
                round(
                    completed_slots / expected_slots * 100 + 1e-9
                )
                if expected_slots else 0
            ),
            "days_completed": sum(
                1 for row in daily
                if row["morning"] and row["evening"]
            ),
            "readings": len(rows),
            "unlabeled": unlabeled,
            "average": _average(all_values),
            "morning": _average(morning),
            "evening": _average(evening),
            "morning_evening_systolic_diff": diff,
            "daily": daily,
            "missing": missing,
        }

    analysis = _analyze(records)
    result: Dict[str, Any] = {
        "profile": profile or "",
        "start": start_key,
        "end": end_key,
        "days": days,
        "planned_end": planned_end.isoformat(),
        "is_future_plan": planned_end > today,
        **analysis,
    }
    if profile is None:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for item in records:
            grouped.setdefault(
                str(item.get("profile") or ""), []
            ).append(item)
        members = []
        for member_key in sorted(grouped):
            stats = _analyze(grouped[member_key])
            members.append({
                "profile": member_key,
                "display_name": member_key or "未指定档案",
                "readings": stats["readings"],
                "completed_slots": stats["completed_slots"],
                "expected_slots": stats["expected_slots"],
                "completion_rate": stats["completion_rate"],
                "days_completed": stats["days_completed"],
                "average": stats["average"],
                "morning": stats["morning"],
                "evening": stats["evening"],
                "morning_evening_systolic_diff": stats[
                    "morning_evening_systolic_diff"
                ],
            })
        result["members"] = members
        if len(members) > 1:
            # 家庭范围按成员分别判定：不能把一位成员的晨起收缩压
            # 减去另一位成员的睡前收缩压
            result["morning"] = {
                "count": 0, "avg_systolic": None, "avg_diastolic": None,
            }
            result["evening"] = {
                "count": 0, "avg_systolic": None, "avg_diastolic": None,
            }
            result["morning_evening_systolic_diff"] = None
    return result


@app.get("/api/health/calendar")
async def health_calendar(profile: Optional[str] = None, month: str = ""):
    """健康月历：按天汇总指标、症状、用药打卡、会诊与提醒。"""
    import calendar as calendar_module

    from memory import get_session_store
    from memory.session_store import (
        DAILY_ACCUMULATING_METRICS, metric_over_target,
    )

    now = datetime.now()
    month_key = str(month or "").strip()
    if month_key:
        try:
            parsed = datetime.strptime(month_key, "%Y-%m")
        except ValueError:
            raise HTTPException(
                status_code=400, detail="月份格式应为 YYYY-MM"
            )
        if not 2000 <= parsed.year <= 2100:
            raise HTTPException(status_code=400, detail="月份超出支持范围")
        month_key = parsed.strftime("%Y-%m")
    else:
        month_key = now.strftime("%Y-%m")
    year, month_number = int(month_key[:4]), int(month_key[5:7])
    last_day = calendar_module.monthrange(year, month_number)[1]
    start = f"{month_key}-01"
    end = f"{month_key}-{last_day:02d}"

    store = get_session_store()
    raw_metrics = await asyncio.to_thread(
        store.list_metrics,
        profile, None, 100000, 0, 0, "", start, end,
    )
    raw_symptoms = await asyncio.to_thread(
        store.list_symptoms, profile, 100000, 0, 0, start, end
    )
    raw_logs = await asyncio.to_thread(
        store.list_medication_logs,
        None, profile, 100000, 0, 0, start, end,
    )
    raw_sessions = await asyncio.to_thread(
        store.list_sessions_for_timeline,
        profile, start, f"{end}T23:59:59", 100000, True,
    )
    from memory.session_store import is_deleted_profile_session

    raw_sessions = [
        item for item in raw_sessions
        if not is_deleted_profile_session(item.get("tags") or [])
    ]
    # 第195轮复核 [8]：月历同样补入按消息日期落在本月、创建时间在
    # 月外的旧会话
    try:
        calendar_msg_end = (
            datetime.strptime(end, "%Y-%m-%d").date()
            + timedelta(days=1)
        ).isoformat()
        calendar_msg_sessions = await asyncio.to_thread(
            store.sessions_with_messages_between,
            start, calendar_msg_end, profile,
        )
    except Exception:
        calendar_msg_sessions = []
    calendar_known_ids = {
        str(item.get("id") or "") for item in raw_sessions
    }
    for msg_session in calendar_msg_sessions:
        sid = str(msg_session.get("id") or "")
        if not sid or sid in calendar_known_ids:
            continue
        calendar_known_ids.add(sid)
        last_at = str(msg_session.get("last_at") or "")
        raw_sessions.append({
            "id": sid,
            "profile": msg_session.get("profile") or "",
            "title": msg_session.get("title") or "",
            "created_at": last_at,
            "updated_at": last_at,
            "message_count": int(msg_session.get("message_count") or 0),
            "tags": msg_session.get("tags") or [],
            "risk_text": msg_session.get("risk_text") or "",
        })
    targets = await asyncio.to_thread(store.list_metric_targets, None)
    target_map = {
        (item.get("profile") or "", item.get("metric")): item
        for item in targets
        if item.get("metric")
    }
    reminders = await asyncio.to_thread(store.list_reminders, True, None)
    if profile is not None:
        profile_key = _normalized_profile_key(profile)
        reminders = [
            item for item in reminders
            if (item.get("profile") or "") == profile_key
        ]
    vaccinations = await asyncio.to_thread(
        store.list_vaccinations, profile, 100000, start, end
    )
    appointments = await asyncio.to_thread(
        store.list_appointments,
        profile, None, False, 100000, 0, start, end,
    )
    lab_results = await asyncio.to_thread(
        store.list_lab_results,
        profile, None, None, 0, 100000, 0, start, end,
    )
    care_items = await asyncio.to_thread(
        store.list_care_items,
        profile, False, False, 100000, start, end,
    )
    visits = await asyncio.to_thread(
        store.list_visit_records, profile, 0, "", 100000, start, end
    )
    attachment_daily = await asyncio.to_thread(
        store.count_attachments_by_day, profile, start, end
    )

    days: Dict[str, Dict[str, int]] = {}

    def bucket(day_key: str) -> Dict[str, int]:
        return days.setdefault(day_key, {
            "metrics": 0, "symptoms": 0, "doses": 0,
            "consultations": 0, "reminders_due": 0, "reminders_done": 0,
            "vaccinations": 0, "appointments": 0, "labs": 0,
            "care_due": 0, "visits": 0, "attachments": 0, "alerts": 0,
        })

    def in_month(value: Any) -> bool:
        key = str(value or "")[:10]
        return start <= key <= end

    # 步数/饮水先按天合计，再与每日目标比较
    metric_day_totals: Dict[tuple, float] = {}
    for item in raw_metrics:
        metric = str(item.get("metric") or "")
        if metric not in DAILY_ACCUMULATING_METRICS:
            continue
        day_key = str(item.get("measured_at") or "")[:10]
        if not in_month(day_key):
            continue
        key = (str(item.get("profile") or ""), metric, day_key)
        metric_day_totals[key] = (
            metric_day_totals.get(key, 0.0)
            + float(item.get("value1") or 0)
        )

    for item in raw_metrics:
        at = str(item.get("measured_at") or "")
        if in_month(at):
            entry = bucket(at[:10])
            entry["metrics"] += 1
            target = target_map.get(
                (item.get("profile") or "", item.get("metric"))
            )
            if (
                target is not None
                and item["metric"] in DAILY_ACCUMULATING_METRICS
            ):
                # 日累计指标在下面的按天循环中统一判定
                continue
            if target is not None and metric_over_target(
                item["metric"],
                item.get("value1"),
                item.get("value2"),
                target,
            ):
                entry["alerts"] += 1
            else:
                from memory.session_store import critical_metric_alerts

                if critical_metric_alerts(
                    item["metric"],
                    item.get("value1"),
                    item.get("value2"),
                ):
                    entry["alerts"] += 1

    for (member, metric, day_key), total in metric_day_totals.items():
        target = target_map.get((member, metric))
        if target is None:
            continue
        try:
            over = metric_over_target(metric, total, None, target)
        except (TypeError, ValueError, OverflowError):
            over = False
        if over:
            bucket(day_key)["alerts"] += 1
    for item in raw_symptoms:
        at = str(item.get("recorded_at") or "")
        if in_month(at):
            entry = bucket(at[:10])
            entry["symptoms"] += 1
            if int(item.get("severity") or 0) >= 7:
                entry["alerts"] += 1
    for item in raw_logs:
        at = str(item.get("taken_at") or "")
        if in_month(at) and not item.get("skipped"):
            bucket(at[:10])["doses"] += 1
    for item in raw_sessions:
        at = str(item.get("created_at") or "")
        if in_month(at) and int(item.get("message_count") or 0) > 0:
            entry = bucket(at[:10])
            entry["consultations"] += 1
            risk = parse_risk_level(item.get("risk_text") or item.get("last_answer"))
            if risk in ("high", "emergency"):
                entry["alerts"] += 1
    for item in reminders:
        at = str(item.get("due_at") or "")
        if not in_month(at):
            continue
        entry = bucket(at[:10])
        if item.get("done"):
            entry["reminders_done"] += 1
        else:
            entry["reminders_due"] += 1
    for item in vaccinations:
        at = str(item.get("vaccinated_at") or "")
        if in_month(at):
            bucket(at[:10])["vaccinations"] += 1
    for item in appointments:
        at = str(item.get("scheduled_at") or "")
        if in_month(at):
            bucket(at[:10])["appointments"] += 1
    for item in lab_results:
        at = str(item.get("tested_at") or "")
        if not in_month(at):
            continue
        entry = bucket(at[:10])
        entry["labs"] += 1
        if item.get("abnormal") or item.get("critical"):
            entry["alerts"] += 1
    for item in care_items:
        if not item.get("active"):
            continue
        at = str(item.get("next_due_at") or "")
        if in_month(at):
            bucket(at[:10])["care_due"] += 1
    for item in visits:
        at = str(item.get("visit_date") or "")
        if in_month(at):
            bucket(at[:10])["visits"] += 1
    for day_key, total in attachment_daily.items():
        if in_month(day_key):
            bucket(day_key)["attachments"] += int(total)

    totals = {
        key: sum(entry[key] for entry in days.values())
        for key in (
            "metrics", "symptoms", "doses",
            "consultations", "reminders_due", "reminders_done",
            "vaccinations", "appointments", "labs", "care_due",
            "visits", "attachments", "alerts",
        )
    }
    return {
        "month": month_key,
        "profile": profile or "",
        "start": start,
        "end": end,
        "days": days,
        "totals": totals,
    }


@app.get("/api/health/calendar/export.csv")
async def export_health_calendar_csv(
    profile: Optional[str] = None, month: str = ""
):
    """导出健康月历 CSV（带 BOM），按天列出指标、症状、用药、会诊与提醒。"""
    import calendar as calendar_module
    import csv
    import io

    data = await health_calendar(profile=profile, month=month)
    month_key = data["month"]
    year, month_number = int(month_key[:4]), int(month_key[5:7])
    last_day = calendar_module.monthrange(year, month_number)[1]
    rows = [[
        "日期", "指标", "症状", "用药打卡", "会诊",
        "待办提醒", "已完成提醒", "异常",
        "疫苗", "预约", "化验", "复查", "就诊", "就医资料",
    ]]
    for day in range(1, last_day + 1):
        key = f"{month_key}-{day:02d}"
        entry = data["days"].get(key) or {}
        rows.append([
            key,
            str(int(entry.get("metrics") or 0)),
            str(int(entry.get("symptoms") or 0)),
            str(int(entry.get("doses") or 0)),
            str(int(entry.get("consultations") or 0)),
            str(int(entry.get("reminders_due") or 0)),
            str(int(entry.get("reminders_done") or 0)),
            str(int(entry.get("alerts") or 0)),
            str(int(entry.get("vaccinations") or 0)),
            str(int(entry.get("appointments") or 0)),
            str(int(entry.get("labs") or 0)),
            str(int(entry.get("care_due") or 0)),
            str(int(entry.get("visits") or 0)),
            str(int(entry.get("attachments") or 0)),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = f"medix-calendar-{month_key}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/health/streak")
async def health_streak(profile: Optional[str] = None):
    """健康记录连续天数：当前连续、最长连续与近 30 天记录天数。

    第186轮 [18]：不传 profile（家庭范围）时逐成员计算后取当前连续
    最长的成员并附 by_member，与家庭周报/family_overview 同口径，
    不再把全家成员记录日期的并集当成同一个人的连续天数。
    """
    from memory import get_session_store

    store = get_session_store()
    if profile is None:
        recorded_by_profile = await asyncio.to_thread(
            store.recorded_days_by_profile, 3650
        )
        streaks_by_member = {
            str(name): _streak_info(list(days or []))
            for name, days in (recorded_by_profile or {}).items()
        }
        unassigned_days = await asyncio.to_thread(
            store.recorded_days, "", 3650
        )
        if unassigned_days:
            streaks_by_member[""] = _streak_info(list(unassigned_days))
        if streaks_by_member:
            best_name, best_streak = max(
                streaks_by_member.items(),
                key=lambda item: (
                    item[1]["current"],
                    item[1]["best"],
                    item[1]["days_last_30"],
                ),
            )
            info = {
                **best_streak,
                "member": best_name,
                "by_member": streaks_by_member,
            }
        else:
            info = _streak_info([])
        info["profile"] = ""
        return info
    days = await asyncio.to_thread(store.recorded_days, profile, 3650)
    info = _streak_info(days)
    info["profile"] = profile or ""
    return info


@app.post("/api/metrics/quick-parse")
async def quick_parse_metric(request: QuickParseRequest):
    """解析一句话健康记录，只返回预览，不写入数据库。"""
    from core.quick_entry import QuickEntryError, parse_quick_metric

    try:
        preview = parse_quick_metric(request.text)
    except QuickEntryError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "code": exc.code,
                "detail": exc.message,
            },
        )
    return {"ok": True, "preview": preview}


@app.post("/api/metrics")
async def add_metric(request: MetricRequest):
    """新增血压、体重、血糖或体温记录。"""
    from memory import get_session_store

    item = await asyncio.to_thread(
        get_session_store().add_metric,
        request.profile,
        request.metric,
        request.value1,
        request.value2,
        request.measured_at,
        request.note,
        request.context,
    )
    if item is None:
        raise HTTPException(status_code=400, detail="健康指标内容或范围不正确")
    from memory.session_store import critical_metric_alerts

    alerts = critical_metric_alerts(
        item.get("metric"), item.get("value1"), item.get("value2")
    )
    await record_audit("metric.create", f"{item['id']}·{item['metric']}")
    return {"ok": True, "metric": item, "critical_alerts": alerts}


@app.patch("/api/metrics/{metric_id}")
async def update_metric(metric_id: SafeIntPath, request: MetricUpdateRequest):
    """部分更新一条健康指标记录；未提供的字段保持原值。"""
    from memory import get_session_store

    store = get_session_store()
    existing = await asyncio.to_thread(store.get_metric, metric_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    if (
        "measured_at" in request.model_fields_set
        and not str(request.measured_at or "").strip()
    ):
        raise HTTPException(status_code=400, detail="测量时间不能为空")

    # 只更新请求实际给出的字段，未给出的字段在事务内沿用当前值
    fields = _patch_payload(request)
    item = await asyncio.to_thread(
        store.update_metric, metric_id, **fields
    )
    if item is None:
        if await asyncio.to_thread(store.get_metric, metric_id) is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        raise HTTPException(
            status_code=400, detail="健康指标内容或范围不正确"
        )
    from memory.session_store import critical_metric_alerts

    alerts = critical_metric_alerts(
        item.get("metric"), item.get("value1"), item.get("value2")
    )
    await record_audit("metric.update", f"{item['id']}·{item['metric']}")
    return {"ok": True, "metric": item, "critical_alerts": alerts}


@app.delete("/api/metrics/{metric_id}")
async def delete_metric(metric_id: SafeIntPath):
    from memory import get_session_store

    ok = await asyncio.to_thread(
        get_session_store().delete_metric, metric_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在")
    await record_audit("metric.delete", str(metric_id))
    return {"ok": True, "id": metric_id}


@app.get("/api/metrics/export.csv")
async def export_metrics_csv(
    profile: Optional[str] = None,
    metric: Optional[str] = None,
    days: int = 0,
    q: str = "",
):
    """导出健康指标 CSV（带 BOM，Excel 可直接打开）。"""
    import csv
    import io

    from memory import get_session_store

    if metric and metric not in (
        "bp", "weight", "glucose", "temperature", "heart_rate", "spo2",
        "waist", "sleep", "steps", "water", "phq9", "gad7", "cat", "ess",
        "auditc", "mmrc"
    ):
        raise HTTPException(status_code=400, detail="不支持的健康指标类型")

    days = max(0, min(int(days or 0), 3650))
    items = await asyncio.to_thread(
        get_session_store().list_metrics,
        profile, metric, 100000, days, 0, q,
    )
    labels = {
        "bp": "血压",
        "weight": "体重",
        "glucose": "血糖",
        "temperature": "体温",
        "heart_rate": "心率",
        "spo2": "血氧饱和度",
        "waist": "腰围",
        "sleep": "睡眠时长",
        "steps": "步数",
        "water": "饮水量",
        "phq9": "PHQ-9 评分",
        "gad7": "GAD-7 评分",
        "cat": "CAT 评分",
        "ess": "ESS 评分",
        "auditc": "AUDIT-C 评分",
        "mmrc": "mMRC 分级",
    }

    rows = [[
        "测量时间", "患者档案", "指标", "数值1", "数值2", "单位",
        "情境", "备注",
    ]]
    from memory.session_store import metric_context_label

    for item in reversed(items):
        rows.append([
            item.get("measured_at", ""),
            csv_safe_cell(item.get("profile", "")),
            labels.get(item.get("metric"), item.get("metric", "")),
            item.get("value1", ""),
            item.get("value2", "") if item.get("value2") is not None else "",
            item.get("unit", ""),
            csv_safe_cell(
                metric_context_label(
                    item.get("metric", ""), item.get("context")
                )
            ),
            csv_safe_cell(item.get("note", "")),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = f"medix-metrics-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/metrics/import")
async def import_metrics_csv(
    request: Request,
    file: UploadFile = File(...),
    profile: str = Form(""),
):
    """从导出的 CSV 格式导入健康指标，重复记录自动跳过。"""
    import csv
    import io

    from memory import get_session_store

    if _request_content_length(request) > 5 * 1024 * 1024 + 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="CSV 文件为空")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV 编码无法识别")

    reader = csv.DictReader(io.StringIO(text))
    try:
        fieldnames = reader.fieldnames
    except csv.Error as e:
        logger.warning(f"CSV 表头解析失败: {e}")
        raise HTTPException(
            status_code=400, detail="CSV 格式错误，请检查表头。"
        )
    if not fieldnames:
        raise HTTPException(status_code=400, detail="CSV 缺少表头")

    field_alias = {
        "测量时间": "measured_at",
        "时间": "measured_at",
        "患者档案": "profile",
        "档案": "profile",
        "指标": "metric",
        "数值1": "value1",
        "数值2": "value2",
        "单位": "unit",
        "情境": "context",
        "备注": "note",
    }
    metric_alias = {
        "血压": "bp",
        "体重": "weight",
        "血糖": "glucose",
        "体温": "temperature",
        "PHQ-9 评分": "phq9",
        "PHQ-9评分": "phq9",
        "GAD-7 评分": "gad7",
        "GAD-7评分": "gad7",
        "CAT 评分": "cat",
        "CAT评分": "cat",
        "ESS 评分": "ess",
        "ESS评分": "ess",
        "AUDIT-C 评分": "auditc",
        "AUDIT-C评分": "auditc",
        "mMRC 分级": "mmrc",
        "mMRC分级": "mmrc",
        "心率": "heart_rate",
        "血氧": "spo2",
        "血氧饱和度": "spo2",
        "腰围": "waist",
        "心率": "heart_rate",
        "血氧": "spo2",
        "血氧饱和度": "spo2",
        "腰围": "waist",
        "睡眠时长": "sleep",
        "睡眠": "sleep",
        "步数": "steps",
        "步行": "steps",
        "饮水量": "water",
        "饮水": "water",
        "喝水": "water",
    }
    allowed = {
        "bp", "weight", "glucose", "temperature", "heart_rate", "spo2",
        "waist", "sleep", "steps", "water", "phq9", "gad7", "cat", "ess",
        "auditc", "mmrc"
    }

    from memory.session_store import METRIC_CONTEXTS

    records = []
    invalid = 0
    context_ignored = 0
    try:
        csv_rows = list(reader)
    except csv.Error as e:
        logger.warning(f"CSV 解析失败: {e}")
        raise HTTPException(status_code=400, detail="CSV 格式错误，请检查文件内容。")

    for row in csv_rows:
        mapped = {}
        for key, value in row.items():
            if not key:
                continue
            name = key.strip()
            mapped[field_alias.get(name, name)] = csv_restore_cell(value).strip()

        metric = mapped.get("metric", "")
        metric = metric_alias.get(metric, metric)
        if metric not in allowed:
            invalid += 1
            continue

        try:
            value1 = float(mapped.get("value1", ""))
        except (TypeError, ValueError):
            invalid += 1
            continue

        value2 = None
        if mapped.get("value2"):
            try:
                value2 = float(mapped["value2"])
            except (TypeError, ValueError):
                invalid += 1
                continue

        converted = _convert_import_metric(
            metric, mapped.get("unit", ""), value1, value2
        )
        if converted is None:
            # 未知单位不能静默按规范单位入库
            invalid += 1
            continue
        value1, value2 = converted

        context_text = mapped.get("context", "")
        context_map = {
            "晨起": "morning",
            "睡前": "bedtime",
            "空腹": "fasting",
            "餐后": "postprandial",
            "随机": "random",
        }
        context = context_map.get(context_text, context_text)
        if metric == "bp" and context == "bedtime":
            context = "evening"
        elif metric == "glucose" and context == "evening":
            context = "bedtime"
        allowed_contexts = METRIC_CONTEXTS.get(metric, ())
        if context and allowed_contexts and context not in allowed_contexts:
            # 情境只是可选标签；不适用于该指标时忽略标签而不是丢弃整条读数
            context = ""
            context_ignored += 1

        records.append({
            "profile": mapped.get("profile", "") or profile,
            "metric": metric,
            "value1": value1,
            "value2": value2,
            "measured_at": mapped.get("measured_at", ""),
            "context": context,
            "note": mapped.get("note", ""),
        })

    if not records:
        raise HTTPException(
            status_code=400,
            detail=f"没有可导入的健康记录（无效 {invalid} 行）",
        )

    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), {"health_metrics": records}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    imported = int(result.get("metrics", 0))
    store_invalid = int(result.get("invalid", 0))
    invalid += store_invalid
    await record_audit(
        "metric.import",
        detail=(
            f"imported={imported} invalid={invalid} "
            f"context_ignored={context_ignored}"
        ),
    )
    return {
        "ok": True,
        "imported": imported,
        "skipped": max(0, len(records) - imported - store_invalid),
        "invalid": invalid,
        "context_ignored": context_ignored,
    }


@app.get("/api/metric-targets")
async def list_metric_targets(profile: Optional[str] = None):
    """自定义健康指标目标（默认全部档案）。"""
    from memory import get_session_store

    targets = await asyncio.to_thread(
        get_session_store().list_metric_targets, profile
    )
    return {"targets": targets}


@app.put("/api/metric-targets")
async def set_metric_target(request: MetricTargetRequest):
    """设置或覆盖某档案某指标的目标上限。"""
    from memory import get_session_store

    target = await asyncio.to_thread(
        get_session_store().set_metric_target,
        request.profile,
        request.metric,
        request.value1,
        request.value2,
    )
    if target is None:
        raise HTTPException(status_code=400, detail="目标数值无效")
    await record_audit(
        "metric_target.set",
        f"{_profile_audit_key(request.profile)}·{target['metric']}",
        f"{target['value1']:g}"
        + (f"/{target['value2']:g}" if target["value2"] is not None else ""),
    )
    return {"ok": True, "target": target}


@app.delete("/api/metric-targets/{metric}")
async def delete_metric_target(metric: str, profile: str = ""):
    """删除某档案某指标的自定义目标。"""
    from memory import get_session_store
    from memory.session_store import _normalize_profile_name

    ok = await asyncio.to_thread(
        get_session_store().delete_metric_target, profile, metric
    )
    if not ok:
        raise HTTPException(status_code=404, detail="目标不存在")
    store = get_session_store()
    # 第179轮 [24]：清理前缀与存储层/审计键同用规范化档案名，
    # 查询参数带首尾空白时旧明文审计同样要清掉
    normalized = _normalize_profile_name(profile)
    await asyncio.to_thread(
        store.redact_audit_targets,
        ["metric_target.set", "metric_target.delete"],
        f"{normalized or '未指定'}·",
        metric,
    )
    await record_audit(
        "metric_target.delete",
        f"{_profile_audit_key(profile)}·{metric}",
    )
    return {"ok": True, "metric": metric}


@app.get("/api/profiles")
async def list_profiles():
    """常用患者档案（服务端持久化，可跨浏览器使用）。"""
    from memory import get_session_store

    profiles = await asyncio.to_thread(get_session_store().list_profiles)
    return {"profiles": profiles}


@app.post("/api/profiles")
async def save_profile(request: ProfileRequest):
    """新增或覆盖常用患者档案。"""
    from memory import get_session_store

    # 第184轮复核三 [2]：同名重建归档会改写各表 profile，必须与
    # 复诊排程/预约提醒写操作共用排程锁，避免陈旧快照写入新档案
    profile = await asyncio.to_thread(
        _with_visit_followup_lock,
        get_session_store().save_profile,
        request.name, request.context,
    )
    if profile is None:
        raise HTTPException(status_code=400, detail="档案名称或内容为空")
    await record_audit("profile.save", _profile_audit_key(profile["name"]))
    return {"ok": True, "profile": profile}


@app.delete("/api/profiles/{name}")
async def delete_profile(name: str):
    from memory import get_session_store
    from memory.session_store import _normalize_profile_name

    store = get_session_store()
    # 删除前先收集该档案的会话 ID：旧版本把摘要写进共享命名空间
    # （medix_user/medix_local/medix_session_<原始ID>），只有按会话
    # 精确删除才能兑现「删除档案时清理长期记忆」的承诺
    profile_sessions = await asyncio.to_thread(
        store.list_sessions, 100000, "", 0, False, 0, None, None, name
    )
    profile_session_ids = [
        str(item.get("id") or "") for item in profile_sessions
        if item.get("id")
    ]
    ok = await asyncio.to_thread(store.delete_profile, name)
    if not ok:
        raise HTTPException(status_code=404, detail="档案不存在")
    normalized_name = _normalize_profile_name(name)
    # 进程内首轮认领立刻失效：Mem0 清理带重试可能耗时数十秒，
    # 期间到达的下一轮请求不能继续解析到已删除档案并重新绑定
    with _PROFILE_CLAIMS_LOCK:
        stale_claims = [
            session_key
            for session_key, claimed in _PROFILE_CLAIMS.items()
            if _normalize_profile_name(claimed) == normalized_name
        ]
        for session_key in stale_claims:
            _PROFILE_CLAIMS.pop(session_key, None)
    # 档案作用域是档案名的哈希；删除档案必须清空对应命名空间，
    # 否则重建同名档案会召回旧患者的病史对话
    cleanup_entries = [(name, "")] + [
        (name, session_id) for session_id in profile_session_ids
    ]
    await asyncio.to_thread(
        store.queue_memory_cleanup, cleanup_entries
    )
    if await asyncio.to_thread(
        _erase_long_term_entries, cleanup_entries
    ):
        await asyncio.to_thread(
            store.complete_memory_cleanup, cleanup_entries
        )
    audit_key = _profile_audit_key(name)
    # 旧版本把改名前的名字留在审计里：detail 为当前名的 profile.rename
    # 行、target 是旧名。先收集旧名，连同其指标目标审计一起清理，
    # 避免删除档案后旧姓名仍出现在审计/CSV/备份中
    audit_entries = await asyncio.to_thread(
        store.list_audit_log, 100000
    )
    # 现有其它档案名：旧名可能已被重建为独立新档案，双向遍历改名链
    # 不能把现存档案的审计一并清理（第一百七十九轮复核 [10]）
    other_existing_names = {
        _normalize_profile_name(str(item.get("name") or ""))
        for item in await asyncio.to_thread(store.list_profiles)
        if str(item.get("name") or "")
    }
    other_existing_names.discard(normalized_name)
    chain_names = {normalized_name}
    growing = True
    while growing:
        growing = False
        for entry in audit_entries:
            if str(entry.get("action") or "") != "profile.rename":
                continue
            target = str(entry.get("target") or "").strip()
            detail = str(entry.get("detail") or "").strip()
            if (
                detail in chain_names
                and target
                and target not in chain_names
                and _normalize_profile_name(target)
                not in other_existing_names
            ):
                chain_names.add(target)
                growing = True
            if (
                target in chain_names
                and detail
                and detail not in chain_names
                and _normalize_profile_name(detail)
                not in other_existing_names
            ):
                chain_names.add(detail)
                growing = True
    old_names = chain_names - {normalized_name}
    for old_name in sorted(old_names):
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["metric_target.set", "metric_target.delete"],
            f"{old_name}·",
            "metric_target",
        )
    # 清理历史审计中的档案名
    await asyncio.to_thread(
        store.redact_audit_targets,
        ["profile.rename"],
        normalized_name,
        audit_key,
        "renamed",
        exact=True,
    )
    await asyncio.to_thread(
        store.redact_audit_targets,
        ["profile.save", "profile.delete"],
        normalized_name,
        audit_key,
        exact=True,
    )
    # 旧版本把指标目标写成「档案名·指标」，且 rename 的新名字存在
    # detail 里：删除档案时一并清理，避免审计/备份继续残留姓名
    for chain_name in sorted(chain_names):
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["metric_target.set", "metric_target.delete"],
            f"{chain_name}·",
            "metric_target",
        )
        await asyncio.to_thread(
            store.redact_audit_details,
            ["profile.rename"],
            chain_name,
            "renamed",
            exact=True,
        )
        # 旧版本写入的 profile.save/profile.delete 明文 target 与
        # profile.rename target 同样按改名链逐一名清理，避免旧姓名
        # 经审计/CSV/备份外泄（第一百七十八轮 [19]）
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["profile.save", "profile.delete"],
            chain_name,
            audit_key,
            exact=True,
        )
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["profile.rename"],
            chain_name,
            audit_key,
            "renamed",
            exact=True,
        )
    await record_audit("profile.delete", audit_key)
    return {"ok": True, "name": name}


@app.patch("/api/profiles/{name}")
async def rename_profile(name: str, request: ProfileRenameRequest):
    """重命名患者档案，并同步健康指标中的档案名。"""
    from memory import get_session_store
    from memory.session_store import _normalize_profile_name

    # 改名会把这些会话的 profile 迁到新名字：旧版共享命名空间里的
    # 摘要只能按会话 ID 精确清理，先收集 ID
    renaming_store = get_session_store()
    old_profile_sessions = await asyncio.to_thread(
        renaming_store.list_sessions,
        100000, "", 0, False, 0, None, None, name,
    )
    old_profile_session_ids = [
        str(item.get("id") or "") for item in old_profile_sessions
        if item.get("id")
    ]
    try:
        # 第184轮 [21]：改名与复诊排程/预约提醒写操作共用排程锁，
        # 避免快照后改名导致旧档案名重复提醒
        new_name = await asyncio.to_thread(
            _with_visit_followup_lock,
            get_session_store().rename_profile,
            name, request.new_name,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if new_name is None:
        raise HTTPException(status_code=404, detail="档案不存在")
    # 路径里的旧名称可能含多余空格；只有规范化后确实改名才清理旧命名空间
    if new_name != _normalize_profile_name(name):
        # 旧命名空间无法原地改名；删除它，避免旧患者病史在新名字下被召回
        cleanup_entries = [(name, "")] + [
            (name, session_id)
            for session_id in old_profile_session_ids
        ]
        await asyncio.to_thread(
            get_session_store().queue_memory_cleanup,
            cleanup_entries,
        )
        if await asyncio.to_thread(
            _erase_long_term_entries, cleanup_entries
        ):
            await asyncio.to_thread(
                get_session_store().complete_memory_cleanup,
                cleanup_entries,
            )
    store = get_session_store()
    old_key = _profile_audit_key(name)
    # 第179轮 [16]：档案名无分隔符，清理历史审计必须精确匹配，不能
    # 按前缀误伤同前缀档案（改名「妈」不能改「妈妈」的审计行）；同时
    # 沿旧格式改名链收集旧名，一次性清理旧名明文与其指标目标审计
    normalized_old = _normalize_profile_name(name)
    rename_entries = await asyncio.to_thread(
        store.list_audit_log, 100000
    )
    # 现有其它档案名（改名后新名字也算现存）：旧名可能已被重建为
    # 独立新档案，双向遍历改名链不能把现存档案的审计一并清理
    # （第一百七十九轮复核 [10]）
    other_existing_names = {
        _normalize_profile_name(str(item.get("name") or ""))
        for item in await asyncio.to_thread(store.list_profiles)
        if str(item.get("name") or "")
    }
    other_existing_names -= {
        normalized_old, _normalize_profile_name(new_name)
    }
    rename_chain = {normalized_old, name}
    rename_chain.discard("")
    growing = True
    while growing:
        growing = False
        for entry in rename_entries:
            if str(entry.get("action") or "") != "profile.rename":
                continue
            target = str(entry.get("target") or "").strip()
            detail = str(entry.get("detail") or "").strip()
            if (
                detail in rename_chain
                and target
                and target not in rename_chain
                and _normalize_profile_name(target)
                not in other_existing_names
            ):
                rename_chain.add(target)
                growing = True
            if (
                target in rename_chain
                and detail
                and detail not in rename_chain
                and _normalize_profile_name(detail)
                not in other_existing_names
            ):
                rename_chain.add(detail)
                growing = True
    rename_chain = {
        chain_name for chain_name in rename_chain
        if _normalize_profile_name(chain_name)
        not in other_existing_names
    }
    for chain_name in sorted(rename_chain):
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["metric_target.set", "metric_target.delete"],
            f"{chain_name}·",
            "metric_target",
        )
        await asyncio.to_thread(
            store.redact_audit_details,
            ["profile.rename"],
            chain_name,
            "renamed",
            exact=True,
        )
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["profile.rename"],
            chain_name,
            old_key,
            "renamed",
            exact=True,
        )
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["profile.save", "profile.delete"],
            chain_name,
            old_key,
            exact=True,
        )
    await record_audit("profile.rename", _profile_audit_key(new_name))
    return {"ok": True, "old_name": name, "name": new_name}


FAMILY_ATTENTION_ORDER = {"danger": 0, "warning": 1, "info": 2, "ok": 3}


def _family_attention(
    *,
    critical: Dict[str, Any],
    consultation_risk: str,
    labs: Dict[str, Any],
    reminders: Dict[str, Any],
    care: Dict[str, Any],
    symptoms: Dict[str, Any],
    medications: Dict[str, Any],
    medication_lab: Dict[str, Any],
    vaccinations: Dict[str, Any],
    appointments: Dict[str, Any],
    visits: Optional[Dict[str, Any]] = None,
    glucose_alert: str = "",
    bp_alert: Optional[Dict[str, str]] = None,
    target_alert: Optional[Dict[str, str]] = None,
    metrics: Optional[List[Dict[str, Any]]] = None,
    stale_critical: Optional[List[str]] = None,
) -> Dict[str, str]:
    """从家庭总览已聚合的数据中提取最需要关注的一条提示。"""
    if critical.get("count"):
        return {
            "level": "danger",
            "label": f"危急值 {critical['count']} 项",
            "detail": "、".join(critical.get("items") or [])[:120],
        }
    if labs.get("critical"):
        return {
            "level": "danger",
            "label": f"化验危急值 {labs['critical']} 项",
            "detail": "、".join(labs.get("critical_items") or [])[:120],
        }
    if medication_lab.get("count") and (
        str(medication_lab.get("level") or "warning") != "info"
    ):
        return {
            "level": str(medication_lab.get("level") or "warning"),
            "label": f"用药安全需核对 {medication_lab['count']} 条",
            "detail": "、".join(
                str(item.get("title") or "")
                for item in (medication_lab.get("alerts") or [])
                if item.get("title")
            )[:120],
        }
    if consultation_risk in {"high", "emergency"}:
        return {
            "level": "warning",
            "label": "最近会诊提示高风险",
            "detail": "",
        }
    max_severity = int(symptoms.get("max_severity") or 0)
    if max_severity >= 7:
        # 重度症状比一条逾期提醒更需要关注：前端每张卡片只显示一条
        return {
            "level": "warning",
            "label": "近期重度症状",
            "detail": f"{symptoms.get('severe_symptom') or ''} "
            f"{max_severity}/10".strip(),
        }
    if reminders.get("overdue"):
        return {
            "level": "warning",
            "label": f"逾期提醒 {reminders['overdue']} 条",
            "detail": "",
        }
    if care.get("overdue"):
        return {
            "level": "warning",
            "label": f"复查逾期 {care['overdue']} 项",
            "detail": "、".join(
                care.get("overdue_items")
                or care.get("items") or []
            )[:120],
        }
    if visits and visits.get("overdue_followup"):
        # 与健康提示 followup_overdue 同口径：复诊已逾期不能显示
        # 「暂无需要关注」
        return {
            "level": "warning",
            "label": f"复诊已逾期（{visits['overdue_followup']}）",
            "detail": "请尽快联系医院安排复诊",
        }
    if labs.get("abnormal"):
        return {
            "level": "warning",
            "label": f"化验异常 {labs['abnormal']} 项",
            "detail": "、".join(labs.get("items") or [])[:120],
        }
    if bp_alert and bp_alert.get("level") == "warning":
        # 无目标设置的 2 级高血压：与健康提示血压分级同口径；
        # 更重的血压 warning 不能被血糖提示遮蔽（第九十七轮 [15]）
        return {
            "level": "warning",
            "label": "血压偏高",
            "detail": str(bp_alert.get("detail") or "")[:120],
        }
    over_target = [
        item for item in (metrics or [])
        if item.get("over_target") and not item.get("stale")
    ]
    if over_target:
        def _metric_attention_text(item: Dict[str, Any]) -> str:
            value_text = str(item.get("value", ""))
            judged_total = item.get("daily_judged_total")
            if judged_total is not None:
                day = str(item.get("daily_judged_day") or "")
                prefix = (
                    "今日" if day == datetime.now().strftime("%Y-%m-%d")
                    else (f"{day[5:]}" if day else "当日")
                )
                value_text = f"{prefix}累计 {float(judged_total):g}"
            return (
                f"{item.get('label', '')} {value_text}"
                f"{item.get('unit') or ''}"
            )

        return {
            "level": "warning",
            "label": f"指标未达标 {len(over_target)} 项",
            "detail": "、".join(
                _metric_attention_text(item)
                for item in over_target[:3]
            )[:120],
        }
    if medications.get("expired") or medications.get("low_stock"):
        parts = []
        if medications.get("expired"):
            parts.append(f"过期 {medications['expired']} 种")
        if medications.get("low_stock"):
            parts.append(f"低库存 {medications['low_stock']} 种")
        return {
            "level": "warning",
            "label": "用药库存提醒",
            "detail": "、".join(parts),
        }
    skipped_week = int(medications.get("skipped_week") or 0)
    if skipped_week >= 3:
        # 与健康提示 medication_skips 同阈值：近 7 天多次漏服
        return {
            "level": "warning",
            "label": f"近 7 天漏服 {skipped_week} 次",
            "detail": "",
        }
    adherence_preview = medications.get("adherence") or {}
    preview_rate = medications.get("worst_rate")
    preview_expected = int(adherence_preview.get("expected") or 0)
    preview_worst_started = str(
        medications.get("worst_started_at") or ""
    )
    preview_started = str(
        preview_worst_started
        or medications.get("oldest_started_at") or ""
    )
    preview_today = datetime.now().strftime("%Y-%m-%d")
    if preview_worst_started:
        # 产生最差打卡率的药当天新开：样本不足
        # （第一百二十轮 [19]）；恢复用药当天重启（started_at 被
        # 重置为今天）仍按历史疗程照常评估，不能被当成新药
        # （第一百二十七轮 [13]）
        preview_sample_ok = (
            preview_worst_started[:10] < preview_today
            or bool(medications.get("worst_resumed"))
            or bool(medications.get("resumed_today"))
        )
    else:
        preview_sample_ok = (
            (
                bool(preview_started)
                and preview_started[:10] < preview_today
            )
            or preview_expected >= 7
        )
    preview_shown = None
    if preview_sample_ok and preview_rate is not None:
        if preview_rate < 40:
            preview_shown = preview_rate
    elif (
        preview_sample_ok
        and preview_rate is None
        and adherence_preview.get("rate", 100) < 40
    ):
        preview_shown = adherence_preview.get("rate", 0)
    if preview_shown is not None:
        # <40% 依从是 warning：不能被后面的 info 级用药安全/目标
        # 提示降级（第一百一十八轮 [12]）
        return {
            "level": "warning",
            "label": f"用药打卡 {int(preview_shown)}%",
            "detail": "",
        }
    if target_alert and str(
        target_alert.get("level") or "info"
    ) == "warning":
        # 已配置个体化目标的成员：窗口内更早的超标读数同样要提示，
        # 不能只看最新一条（两天前的 165/100 不能被今天的正常读数
        # 掩盖成「暂无需要关注」）。warning 级目标提示先于血糖；
        # info 级目标提示不能盖掉 warning 级血糖或库存/漏服等
        # （第一百六十八轮 [15]、第一百六十九轮 [10][13]）
        return {
            "level": "warning",
            "label": str(target_alert.get("label") or "指标超出目标"),
            "detail": str(target_alert.get("detail") or "")[:120],
        }
    if glucose_alert:
        # 无目标设置的偏高血糖：与健康提示 member_glucose_alerts
        # 同口径；只排在 warning 级目标告警之后
        # （第一百六十八轮 [15]）
        return {
            "level": "warning",
            "label": "血糖偏高",
            "detail": glucose_alert[:120],
        }
    if target_alert:
        # info 级目标提示（窗口内仅 1 次超标等）：warning 级血糖
        # 已经返回，这里再给 info 提示（第一百六十九轮 [10][13]）
        return {
            "level": str(target_alert.get("level") or "info"),
            "label": str(target_alert.get("label") or "指标超出目标"),
            "detail": str(target_alert.get("detail") or "")[:120],
        }
    if medication_lab.get("count"):
        # info 级用药安全提示（如头孢类与酒精）：延后到高危会诊、
        # 重度症状、逾期提醒、化验异常、指标未达标等 warning 之后，
        # 不能抢在最需要关注的位置盖掉警告（第八十一轮）
        return {
            "level": "info",
            "label": f"用药安全需核对 {medication_lab['count']} 条",
            "detail": "、".join(
                str(item.get("title") or "")
                for item in (medication_lab.get("alerts") or [])
                if item.get("title")
            )[:120],
        }
    adherence = medications.get("adherence") or {}
    worst_rate = medications.get("worst_rate")
    sample_worst = str(medications.get("worst_started_at") or "")
    sample_started = str(
        sample_worst or medications.get("oldest_started_at") or ""
    )
    sample_today = datetime.now().strftime("%Y-%m-%d")
    if sample_worst:
        sample_ok = sample_worst[:10] < sample_today
    else:
        sample_ok = (
            (
                bool(sample_started)
                and sample_started[:10] < sample_today
            )
            or int(adherence.get("expected") or 0) >= 7
        )
    if (
        (
            worst_rate is not None
            and worst_rate < 60
        )
        or (
            worst_rate is None
            and adherence.get("expected", 0) >= 3
            and adherence.get("rate", 100) < 60
            # 仅由当天新开药贡献的打卡率没有样本，不再显示
            # 用药打卡提示（第一百二十二轮 [13]）
            and sample_ok
        )
    ):
        shown_rate = (
            worst_rate if worst_rate is not None
            else adherence.get("rate", 0)
        )
        return {
            # 与 _build_health_insights 的 <40 阈值一致（第一百一十七
            # 轮 [17]）；当天新开的药不给 warning
            # （round80/81、第一百一十九轮 [13][15]）
            "level": (
                "warning"
                if shown_rate < 40
                and (
                    sample_ok
                    or medications.get("resumed_today")
                    or medications.get("worst_resumed")
                )
                else "info"
            ),
            "label": f"用药打卡 {int(shown_rate)}%",
            "detail": "",
        }
    if 1 <= skipped_week < 3:
        return {
            "level": "info",
            "label": f"近 7 天漏服 {skipped_week} 次",
            "detail": "",
        }
    if vaccinations.get("overdue"):
        return {
            "level": "info",
            "label": f"疫苗逾期 {vaccinations['overdue']} 剂",
            "detail": "、".join(
                vaccinations.get("overdue_items") or []
            )[:120],
        }
    if reminders.get("due_today"):
        return {
            "level": "info",
            "label": f"今天有 {reminders['due_today']} 条提醒",
            "detail": "",
        }
    if care.get("due_soon"):
        return {
            "level": "info",
            "label": f"复查临近 {care['due_soon']} 项",
            "detail": "、".join(care.get("items") or [])[:120],
        }
    if bp_alert and bp_alert.get("level") == "info":
        return {
            "level": "info",
            "label": "血压偏高",
            "detail": str(bp_alert.get("detail") or "")[:120],
        }
    if appointments.get("overdue"):
        return {
            "level": "info",
            "label": f"就诊预约已过期 {appointments['overdue']} 个",
            "detail": "请确认实际就诊情况并更新状态",
        }
    next_appointment = appointments.get("next") or {}
    days_until = next_appointment.get("days_until")
    if (
        next_appointment.get("title")
        and isinstance(days_until, int)
        and 0 <= days_until <= 7
    ):
        when = str(next_appointment.get("scheduled_at") or "")
        return {
            "level": "info",
            "label": "有近期就诊预约",
            "detail": " ".join(
                part for part in (
                    next_appointment.get("title") or "",
                    when[:16].replace("T", " "),
                ) if part
            )[:120],
        }
    if medications.get("expiring"):
        return {
            "level": "info",
            "label": f"药物即将过期 {medications['expiring']} 种",
            "detail": "",
        }
    if stale_critical:
        return {
            "level": "info",
            "label": f"陈旧危急读数 {len(stale_critical)} 项",
            "detail": (
                "、".join(stale_critical)[:120]
                + "；超过 180 天，请复测确认"
            ),
        }
    return {"level": "ok", "label": "暂无需要关注", "detail": ""}


@app.get("/api/family/overview")
async def family_overview(days: int = 7):
    """家庭健康总览：按档案汇总最近指标、用药、提醒、症状与会诊。"""
    from memory import get_session_store
    from memory.session_store import (
        LOWER_BOUND_TARGET_METRICS,
        adherence_rate,
        METRIC_TYPES,
        metric_over_target,
    )

    days = max(1, min(int(days or 7), 90))
    store = get_session_store()
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    cutoff = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    #: 目标分级窗口：与健康提示一致的近 max(days, 30) 天；窗口外的
    #: 旧读数只在卡片展示数值，不再标「超标/未达标」（第八十九轮 [12]）
    grade_cutoff = (
        now - timedelta(days=max(days, 30) - 1)
    ).strftime("%Y-%m-%d")

    saved_profiles = await asyncio.to_thread(store.list_profiles)
    used_names = await asyncio.to_thread(store.list_used_profile_names)
    contexts = {
        item["name"]: item.get("context") or {} for item in saved_profiles
    }
    # 第182轮 [13]：会诊风险与分级/健康提示同用 max(days, 30) 天窗口，
    # 8–30 天前的高危会诊不能只在首页健康提示里出现、却在家庭总览消失
    risk_by_profile: Dict[str, str] = {}
    # 第183轮 [13]：风险答复的实际日期与是否落在本视图 days 窗口内：
    # 30 天窗口的旧高危不能拼到「近 N 天 N 次」后面冒充近期结论
    risk_answered_at: Dict[str, str] = {}
    risk_in_period: Dict[str, bool] = {}
    risk_answers = await asyncio.to_thread(
        store.recent_risk_answers, grade_cutoff
    )
    for profile_name, info in _latest_parseable_risk(
        risk_answers, grade_cutoff, today
    ).items():
        # 最近的普通答复不再掩盖同窗口内真正的分级答复；
        # 「未指定档案」的会诊同样要参与家庭风险提示
        risk_by_profile[profile_name] = str(info.get("risk") or "")
        answered_day = str(info.get("answered_at") or "")[:10]
        risk_answered_at[profile_name] = answered_day
        risk_in_period[profile_name] = bool(
            answered_day and answered_day >= cutoff
        )
    names = sorted(set(contexts) | set(used_names))
    # 第182轮复核 [10]：30 天内高/紧急风险的档案（含未指定档案与未
    # 保存档案名）也进入总览名单，与首页健康提示口径一致
    risk_names = {
        name for name, risk in risk_by_profile.items()
        if risk in {"high", "emergency"}
    }
    if risk_names:
        names = sorted(set(names) | risk_names)
    # 「未指定档案」的记录也要出现在家庭总览（与家庭档案导出口径一致）
    if await asyncio.to_thread(
        store.has_unassigned_records, max(days, 30)
    ):
        names = sorted(set(names) | {""})
    if not names:
        return {"days": days, "profiles": []}

    latest_metrics = await asyncio.to_thread(store.latest_metrics_by_profile)
    medications = await asyncio.to_thread(
        store.list_medications, None, False, 100000
    )
    reminders = await asyncio.to_thread(store.list_reminders, False, None)
    symptoms = await asyncio.to_thread(
        store.list_symptoms, None, 100000, days
    )
    # 第184轮 [5][6]：家庭关注/未指定成员存在性与健康提示同用
    # max(days, 30) 天窗口（展示计数仍按本视图 days 口径）
    attention_days = max(days, 30)
    attention_symptoms = symptoms
    if attention_days != days:
        attention_symptoms = await asyncio.to_thread(
            store.list_symptoms, None, 100000, attention_days
        )
    vaccinations = await asyncio.to_thread(
        store.list_vaccinations, None, 100000
    )
    appointments = await asyncio.to_thread(
        store.list_appointments, None, None, False, 100000, 0
    )
    lab_results = await asyncio.to_thread(
        store.list_lab_results, None, None, None, days, 100000, 0
    )
    # 第184轮复核三 [13]：days>=30 时复用展示窗口查询，避免重复全扫
    attention_lab_results = lab_results
    if attention_days != days:
        attention_lab_results = await asyncio.to_thread(
            store.list_lab_results, None, None, None, attention_days,
            100000, 0,
        )
    # 第191轮 [18]：180 天新鲜期含 age==180 边界日，多取一天
    lab_history = await asyncio.to_thread(
        store.list_lab_results, None, None, None, 181, 100000, 0
    )
    care_items = await asyncio.to_thread(
        store.list_care_items, None, False, False, 100000
    )
    visit_records = await asyncio.to_thread(
        store.list_visit_records, None, 0, "", 100000
    )
    condition_items = await asyncio.to_thread(
        store.list_conditions, None, True, None, 100000
    )
    targets = await asyncio.to_thread(store.list_metric_targets, None)
    sessions = await asyncio.to_thread(
        store.list_sessions_for_timeline,
        None, cutoff, f"{today}T23:59:59", 100000,
        by_updated=True,
    )
    from memory.session_store import is_deleted_profile_session

    sessions = [
        item for item in sessions
        if not is_deleted_profile_session(item.get("tags") or [])
    ]
    # 第195轮 [14]：旧备份导入的会话 updated_at 可能停在旧日期而消息在
    # 窗口内；与周报同口径按消息日期补入近期会诊，避免总览 count=0 与
    # risk=high 自相矛盾、CSV 丢掉风险标注
    try:
        day_end = (
            datetime.strptime(today, "%Y-%m-%d").date()
            + timedelta(days=1)
        ).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        day_end = f"{today}~"
    message_sessions = await asyncio.to_thread(
        store.sessions_with_messages_between, cutoff, day_end, None
    )
    known_session_ids = {
        str(item.get("id") or "") for item in sessions
    }
    session_by_id = {
        str(item.get("id") or ""): item for item in sessions
    }
    for msg_session in message_sessions:
        sid = str(msg_session.get("id") or "")
        last_at = str(msg_session.get("last_at") or "")
        if not sid:
            continue
        if sid in known_session_ids:
            # 第195轮复核二 [11]：已在窗口列表里的旧会话同样把最近活动
            # 提升到窗口内最新消息时间，latest_at 不随 days 窗口反转
            existing = session_by_id.get(sid)
            if (
                existing is not None
                and last_at
                and last_at[:10] <= today
            ):
                cur_at = str(
                    existing.get("updated_at")
                    or existing.get("created_at") or ""
                )
                if last_at > cur_at:
                    existing["updated_at"] = last_at
            continue
        known_session_ids.add(sid)
        sessions.append({
            "id": sid,
            "profile": msg_session.get("profile") or "",
            "title": msg_session.get("title") or "",
            "created_at": last_at,
            "updated_at": last_at,
            "message_count": int(msg_session.get("message_count") or 1),
            "tags": msg_session.get("tags") or [],
            # 第195轮复核二 [10]：与原始列表对象的 risk_text 契约一致
            "risk_text": msg_session.get("risk_text") or "",
        })
    # 「最近活动」不能只看窗口内列表：窗口外的症状/化验/会诊才是
    # 成员的真正最近记录
    latest_symptom_at: Dict[str, str] = {}
    for item in await asyncio.to_thread(
        store.list_symptoms, None, 100000, 0
    ):
        profile = item.get("profile") or ""
        at = str(item.get("recorded_at") or "")
        if at[:10] > today:
            # 未来时间的记录（允许 24h 偏差/导入）不是「最近活动」
            continue
        if at and at > latest_symptom_at.get(profile, ""):
            latest_symptom_at[profile] = at
    latest_lab_at: Dict[str, str] = {}
    for item in await asyncio.to_thread(
        store.list_lab_results, None, None, None, 0, 100000, 0
    ):
        profile = item.get("profile") or ""
        at = str(item.get("tested_at") or "")
        if at[:10] > today:
            continue
        if at and at > latest_lab_at.get(profile, ""):
            latest_lab_at[profile] = at
    latest_session_at: Dict[str, str] = {}
    for item in await asyncio.to_thread(
        store.list_sessions_for_timeline,
        None, "", f"{today}T23:59:59", 100000,
        by_updated=True,
    ):
        if int(item.get("message_count") or 0) <= 0:
            continue
        from memory.session_store import is_deleted_profile_session

        if is_deleted_profile_session(item.get("tags") or []):
            continue
        profile = item.get("profile") or ""
        at = str(item.get("updated_at") or item.get("created_at") or "")
        if at[:10] > today:
            continue
        if at and at > latest_session_at.get(profile, ""):
            latest_session_at[profile] = at
    # 第195轮 [14]、复核二 [11]：最近活动按全历史消息时间补齐，
    # 不随 days 窗口收窄而回退到旧 updated_at
    try:
        all_msg_sessions = await asyncio.to_thread(
            store.sessions_with_messages_between, "", day_end, None
        )
    except Exception:
        all_msg_sessions = []
    for msg_session in all_msg_sessions:
        profile = msg_session.get("profile") or ""
        at = str(msg_session.get("last_at") or "")
        if at[:10] > today:
            continue
        if at and at > latest_session_at.get(profile, ""):
            latest_session_at[profile] = at
    recorded_days = await asyncio.to_thread(
        store.recorded_days_by_profile, 3650
    )
    if "" in names and "" not in recorded_days:
        # recorded_days_by_profile 只统计已命名档案：未指定行单独查询，
        # 否则 recorded_today/连续天数恒为 false/0
        recorded_days = dict(recorded_days)
        recorded_days[""] = await asyncio.to_thread(
            store.recorded_days, "", 3650
        )
    recorded_day_sets = {
        name: set(days) for name, days in recorded_days.items()
    }

    target_map = {
        (item.get("profile") or "", item.get("metric")): item
        for item in targets
        if item.get("metric")
    }
    from memory.session_store import DAILY_ACCUMULATING_METRICS

    daily_totals = await asyncio.to_thread(store.metric_daily_totals)
    today_key = now.strftime("%Y-%m-%d")
    # 今天还没记录步数/饮水时，用最新一天的自然日合计判定达标：
    # 昨天累计 9000 不能因为最后一条是 3000 就报“低于目标”
    extra_daily: Dict[tuple, Dict[str, Any]] = {}
    extra_days = {
        str(item.get("measured_at") or "")[:10]
        for item in latest_metrics
        if str(item.get("metric") or "") in DAILY_ACCUMULATING_METRICS
        and str(item.get("measured_at") or "")[:10]
        and str(item.get("measured_at") or "")[:10] >= grade_cutoff
        and str(item.get("measured_at") or "")[:10] != today_key
    }
    for day_key in sorted(extra_days):
        day_map = await asyncio.to_thread(
            store.metric_daily_totals, day_key
        )
        for key, value in day_map.items():
            extra_daily[key] = {**value, "day": day_key}

    def format_metric_value(item: Dict[str, Any]) -> str:
        text = f"{float(item.get('value1') or 0):g}"
        if item.get("value2") is not None:
            return f"{text}/{float(item['value2']):g}"
        return text

    metrics_by_profile: Dict[str, List[Dict[str, Any]]] = {}
    critical_by_profile: Dict[str, Dict[str, Any]] = {}
    # 第192轮复核 [6]：记录实际计入危急值的全部读数日期（最新 + 回溯）
    critical_days_by_profile: Dict[str, List[str]] = {}
    stale_critical_by_profile: Dict[str, List[str]] = {}
    from core.lab_values import STALE_AFTER_DAYS as METRIC_STALE_DAYS
    from memory.session_store import critical_metric_alerts

    for item in latest_metrics:
        profile = item.get("profile") or ""
        metric = item.get("metric") or ""
        label, default_unit, _ = METRIC_TYPES.get(metric, (metric, "", (0, 0)))
        target = target_map.get((profile, metric))
        daily = daily_totals.get((profile, metric))
        daily_total = daily["total"] if daily else None
        day_total = daily_total
        if metric in DAILY_ACCUMULATING_METRICS and day_total is None:
            extra = extra_daily.get((profile, metric))
            if extra is not None:
                day_total = extra["total"]
        judged_day = ""
        if metric in DAILY_ACCUMULATING_METRICS and day_total is not None:
            judged_day = (
                today_key if daily_total is not None
                else str(
                    (extra_daily.get((profile, metric)) or {}).get(
                        "day", ""
                    )
                )
            )
        over_target: Optional[bool] = None
        if target is not None:
            if metric in DAILY_ACCUMULATING_METRICS:
                # 步数/饮水的目标是每日累计：窗口内没有该日合计时
                # 不能拿一条旧记录比较（停记后不再持续报「未达标」）
                # （第八十六轮）
                if day_total is not None:
                    over_target = day_total < float(target["value1"])
            elif str(item.get("measured_at") or "")[:10] >= grade_cutoff:
                # 窗口外的旧读数不能作为当前「超标/未达标」：与
                # grade_metrics 目标计数及健康提示窗口一致
                over_target = metric_over_target(
                    metric, item.get("value1"), item.get("value2"), target
                )
        alerts = critical_metric_alerts(
            metric, item.get("value1"), item.get("value2")
        )
        measured_day = str(item.get("measured_at") or "")[:10]
        stale = False
        if measured_day:
            try:
                stale = (
                    datetime.now().date()
                    - datetime.strptime(measured_day, "%Y-%m-%d").date()
                ).days > METRIC_STALE_DAYS
            except ValueError:
                stale = False
        if alerts and stale:
            # 几百天前的单次危急读数不能永久置顶为 danger
            stale_critical_by_profile.setdefault(profile, []).append(
                f"{label} {format_metric_value(item)}"
            )
            alerts = []
        if over_target and stale:
            # 陈旧读数不能继续以「超标/低于目标」标红返回：
            # 卡片与 CSV 会把它当成当前状态，和「暂无需要关注」矛盾。
            # 每日累计同样处理——day_total 就来自这条陈旧最新记录
            # 所在自然日，今日有记录时 stale 必为 False
            over_target = None
        elif alerts:
            entry = critical_by_profile.setdefault(profile, {
                "count": 0, "items": [],
            })
            entry["count"] += 1
            if len(entry["items"]) < 3:
                # 第192轮 [14]：最新危急读数不是今天时带日期，与窗口内
                # 回溯条目同口径，避免旧读数被当成当前危急值
                today_str = datetime.now().strftime("%Y-%m-%d")
                crit_suffix = (
                    f"（{measured_day[5:]}）"
                    if measured_day and measured_day != today_str else ""
                )
                entry["items"].append(
                    f"{label} {format_metric_value(item)}{crit_suffix}"
                )
            if measured_day:
                critical_days_by_profile.setdefault(
                    profile, []
                ).append(measured_day)
        metrics_by_profile.setdefault(profile, []).append({
            "metric": metric,
            "label": label,
            "value": format_metric_value(item),
            "unit": item.get("unit") or default_unit,
            "measured_at": item.get("measured_at", ""),
            "over_target": over_target,
            "target_direction": (
                "low" if metric in LOWER_BOUND_TARGET_METRICS else "high"
            ),
            "daily_total": daily_total,
            "daily_judged_total": (
                day_total
                if metric in DAILY_ACCUMULATING_METRICS
                and day_total is not None else None
            ),
            "daily_judged_day": judged_day,
            "stale": stale,
            "critical_alerts": alerts,
        })

    # 最新一条恢复正常不能掩盖窗口内更早的危急读数：与周报/复诊准备
    # 单同口径，扫描窗口内指标并把未被最新值覆盖的危急读数并入
    window_metrics = await asyncio.to_thread(
        store.list_metrics, None, None, 100000, days
    )
    from core.lab_values import STALE_AFTER_DAYS as METRIC_STALE_DAYS
    # 第191轮 [16][18]：list_metrics 的 days 含今天共 N 天，180 天新鲜期
    # 边界（age == 180）需要取 181 天，与 health_insights 口径一致
    fresh_metrics = await asyncio.to_thread(
        store.list_metrics, None, None, 100000, METRIC_STALE_DAYS + 1
    )
    attention_metrics: List[Dict[str, Any]] = []
    attention_keys: set = set()
    for item in list(window_metrics) + list(fresh_metrics):
        key = (
            item.get("profile") or "",
            item.get("metric") or "",
            str(item.get("measured_at") or ""),
            item.get("value1"),
            item.get("value2"),
        )
        if key in attention_keys:
            continue
        measured_day = str(item.get("measured_at") or "")[:10]
        if measured_day:
            try:
                age_days = (
                    datetime.now().date()
                    - datetime.strptime(measured_day, "%Y-%m-%d").date()
                ).days
            except ValueError:
                age_days = 0
            if age_days > METRIC_STALE_DAYS:
                continue
        attention_keys.add(key)
        attention_metrics.append(item)
    latest_metric_keys = {
        (
            item.get("profile") or "",
            item.get("metric") or "",
            str(item.get("measured_at") or ""),
            item.get("value1"),
            item.get("value2"),
        )
        for item in latest_metrics
    }
    # 血糖均值与目标计数使用与健康提示一致的近 max(days, 30) 天读数：
    # 180 天新鲜读数只参与危急值回溯扫描（必要时也用于血压峰值），
    # 不能稀释最近的高血糖均值，也不能把旧超标读数算进当前关注，
    # 否则家庭关注与健康提示结论互相矛盾（第八十八轮 [12]）
    grade_metrics = await asyncio.to_thread(
        store.list_metrics, None, None, 100000, max(days, 30)
    )
    seen_window_critical: set = set()
    for item in attention_metrics:
        profile = item.get("profile") or ""
        metric = item.get("metric") or ""
        key = (
            profile, metric,
            str(item.get("measured_at") or ""),
            item.get("value1"), item.get("value2"),
        )
        if key in latest_metric_keys or key in seen_window_critical:
            continue
        alerts = critical_metric_alerts(
            metric, item.get("value1"), item.get("value2")
        )
        if not alerts:
            continue
        seen_window_critical.add(key)
        label, _default_unit, _ = METRIC_TYPES.get(metric, (metric, "", (0, 0)))
        day = str(item.get("measured_at") or "")[:10]
        entry = critical_by_profile.setdefault(profile, {
            "count": 0, "items": [],
        })
        entry["count"] += 1
        if day:
            critical_days_by_profile.setdefault(profile, []).append(day)
        if len(entry["items"]) < 3:
            suffix = f"（{day[5:]}）" if day else ""
            entry["items"].append(
                f"{label} {format_metric_value(item)}{suffix}"
            )

    # 无目标设置的偏高血糖：与健康提示 member_glucose_alerts 同口径
    # （空腹/未分情境均值 ≥7、餐后/随机/睡前均值 ≥11.1 mmol/L）
    glucose_alert_by_profile: Dict[str, str] = {}
    glucose_groups: Dict[str, Dict[str, List[float]]] = {}
    for item in grade_metrics:
        if item.get("metric") != "glucose":
            continue
        if (item.get("profile") or "", "glucose") in target_map:
            # 已设置个体化血糖目标：达标情况由目标卡片展示，
            # 家庭关注不能再用通用阈值标红，与 over_target 口径一致
            continue
        try:
            value = float(item.get("value1") or 0)
        except (TypeError, ValueError):
            continue
        group = glucose_groups.setdefault(
            item.get("profile") or "",
            {"fasting": [0.0, 0], "postprandial": [0.0, 0],
             "random": [0.0, 0]},
        )
        context = str(item.get("context") or "unspecified")
        if context in ("fasting", "unspecified"):
            group["fasting"][0] += value
            group["fasting"][1] += 1
        elif context == "postprandial":
            group["postprandial"][0] += value
            group["postprandial"][1] += 1
        elif context in ("bedtime", "random"):
            # 睡前/随机血糖同样有通用上限：11.1 mmol/L 以上不能静默
            group["random"][0] += value
            group["random"][1] += 1
    for member, group in glucose_groups.items():
        fasting = group["fasting"]
        postprandial = group["postprandial"]
        random_group = group["random"]
        if fasting[1] and fasting[0] / fasting[1] >= 7:
            glucose_alert_by_profile[member] = (
                "空腹/未分情境血糖平均 "
                f"{round(fasting[0] / fasting[1], 2):g} mmol/L 偏高"
            )
        elif postprandial[1] and postprandial[0] / postprandial[1] >= 11.1:
            glucose_alert_by_profile[member] = (
                "餐后血糖平均 "
                f"{round(postprandial[0] / postprandial[1], 2):g}"
                " mmol/L 明显偏高"
            )
        elif random_group[1] and (
            random_group[0] / random_group[1] >= 11.1
        ):
            glucose_alert_by_profile[member] = (
                "随机/睡前血糖平均 "
                f"{round(random_group[0] / random_group[1], 2):g}"
                " mmol/L 明显偏高"
            )

    # 未设置目标时的血压分级：与健康提示 _bp_peak_reading 同阈值
    # （≥160/100 warning、≥140/90 info），家庭关注与健康提示同口径。
    # 分级只看近 max(days,30) 天读数（grade_metrics）：180 天新鲜期内
    # 的旧超标读数不能抵消近期正常读数（第一百七十八轮 [15]）
    bp_alert_by_profile: Dict[str, Dict[str, str]] = {}
    bp_peaks: Dict[str, List[float]] = {}
    for item in grade_metrics:
        if item.get("metric") != "bp":
            continue
        if (item.get("profile") or "", "bp") in target_map:
            # 已设置个体化血压目标：家庭关注与目标卡片口径一致
            # （第四十九/六十三轮契约：关注徽标保持目标口径，
            # 安全底线由健康提示面板呈现）
            continue
        try:
            systolic = float(item.get("value1") or 0)
            diastolic = float(item.get("value2") or 0)
        except (TypeError, ValueError):
            continue
        profile_key = item.get("profile") or ""
        peak = bp_peaks.setdefault(profile_key, [0.0, 0.0])
        # 与健康提示 _bp_peak_reading 同口径：分别取最高收缩压与
        # 最高舒张压，孤立舒张压≥100 不能被更高收缩压的读数掩盖
        peak[0] = max(peak[0], systolic)
        peak[1] = max(peak[1], diastolic)
    for member, peak in bp_peaks.items():
        systolic, diastolic = peak
        if systolic >= 160 or diastolic >= 100:
            level = "warning"
        elif systolic >= 140 or diastolic >= 90:
            level = "info"
        else:
            continue
        bp_alert_by_profile[member] = {
            "level": level,
            "detail": (
                f"最高收缩压 {systolic:g}、最高舒张压 {diastolic:g} mmHg"
            ),
        }

    # 已设置个体化目标的成员：家庭关注不能只看最新一条读数（上面
    # 已把这类成员从通用阈值告警整体排除），窗口内更早的超标读数
    # 按目标逐条统计，避免被今天正常的读数掩盖
    target_alert_by_profile: Dict[str, Dict[str, str]] = {}
    target_over_counts: Dict[str, Dict[str, int]] = {}
    target_peaks: Dict[str, Dict[str, float]] = {}
    #: 血压展示峰值按全部读数统计（与周报/健康提示同口径）；
    #: 超标计数与预警升级仍只看超标读数
    bp_show_peaks: Dict[str, Dict[str, float]] = {}
    for item in grade_metrics:
        metric = str(item.get("metric") or "")
        if metric == "bp":
            show_key = item.get("profile") or ""
            try:
                show_sys = float(item.get("value1") or 0)
                show_dia = float(item.get("value2") or 0)
            except (TypeError, ValueError):
                show_sys = show_dia = 0.0
            show = bp_show_peaks.setdefault(
                show_key, {"sys": 0.0, "dia": 0.0}
            )
            show["sys"] = max(show["sys"], show_sys)
            show["dia"] = max(show["dia"], show_dia)
        if not metric or metric in DAILY_ACCUMULATING_METRICS:
            # 步数/饮水按自然日累计另行判定
            continue
        profile_key = item.get("profile") or ""
        target = target_map.get((profile_key, metric))
        if target is None:
            continue
        try:
            value1 = float(item.get("value1") or 0)
            value2 = (
                float(item["value2"])
                if item.get("value2") is not None else None
            )
        except (TypeError, ValueError):
            continue
        if not metric_over_target(metric, value1, value2, target):
            continue
        counts = target_over_counts.setdefault(profile_key, {})
        counts[metric] = counts.get(metric, 0) + 1
        peak = target_peaks.setdefault(profile_key, {})
        if metric == "bp":
            peak["bp_sys"] = max(peak.get("bp_sys", 0.0), value1)
            peak["bp_dia"] = max(peak.get("bp_dia", 0.0), value2 or 0.0)
        else:
            peak_key = f"m:{metric}"
            if metric in LOWER_BOUND_TARGET_METRICS:
                # 睡眠/血氧等「不低于目标」的指标：数值越低越严重，
                # 详情必须展示最低值，最大值会掩盖最差读数
                current = peak.get(peak_key)
                peak[peak_key] = (
                    value1 if current is None else min(current, value1)
                )
            else:
                peak[peak_key] = max(peak.get(peak_key, 0.0), value1)
    for member, counts in target_over_counts.items():
        peak = target_peaks.get(member) or {}
        parts = []
        details = []
        # 等级按「单指标」超标次数判定：两种指标各 1 次只是 info，
        # 与健康提示 member_metric_alerts 的 over>=2 同口径
        # （第一百六十九轮 [14]）
        max_over = max(counts.values()) if counts else 0
        level = "info"
        for metric, over_count in sorted(counts.items()):
            label, default_unit, _ = METRIC_TYPES.get(
                metric, (metric, "", (0, 0))
            )
            lower = metric in LOWER_BOUND_TARGET_METRICS
            short = {"bp": "血压", "glucose": "血糖"}.get(metric, label)
            parts.append(
                f"{short} {over_count} 次"
                + ("低于目标" if lower else "超出目标")
            )
            if metric == "bp":
                show = bp_show_peaks.get(member) or {}
                details.append(
                    f"最高收缩压 {show.get('sys', peak['bp_sys']):g}、"
                    f"最高舒张压 {show.get('dia', peak['bp_dia']):g} mmHg"
                )
            else:
                peak_value = peak.get(f"m:{metric}")
                if peak_value is not None:
                    unit_text = f" {default_unit}" if default_unit else ""
                    details.append(
                        ("最低 " if lower else "最高 ")
                        + f"{peak_value:g}{unit_text}"
                    )
        # 第180轮 [11]：成员级血压峰值只在该成员本次目标告警确实
        # 含血压超标时才能升级等级；达标读数达到 160/100 不能让
        # 血糖等其它指标的告警被错误显示为 warning
        bp_heavy_peak = bool(
            "bp" in counts
            and (
                (bp_show_peaks.get(member) or {}).get(
                    "sys", peak.get("bp_sys", 0.0)
                ) >= 160
                or (bp_show_peaks.get(member) or {}).get(
                    "dia", peak.get("bp_dia", 0.0)
                ) >= 100
            )
        )
        if max_over >= 2 or bp_heavy_peak:
            # 与健康提示 member_metric_alerts 同口径：单指标多次超标
            # 或重度峰值按 warning 展示，不因最新一条正常而降级；
            # 重度峰值取全部读数（与健康提示/详情展示的峰值同源），
            # 达标读数上的 ≥160/100 同样按 warning（第一百七十九轮 [21]）
            level = "warning"
        detail = "、".join(parts)
        if details:
            detail += "（" + "；".join(details) + "）"
        target_alert_by_profile[member] = {
            "level": level,
            "label": "、".join(parts) if parts else "指标超出目标",
            "detail": detail,
        }

    medications_by_profile: Dict[str, Dict[str, Any]] = {}
    medication_names_by_profile: Dict[str, List[str]] = {}
    for item in medications:
        profile = item.get("profile") or ""
        entry = medications_by_profile.setdefault(profile, {
            "active": 0,
            "taken_today": 0,
            "skipped_today": 0,
            "names": [],
            "last_taken_at": "",
            "last_skip_at": "",
            "week_count": 0,
            "expected_week_doses": 0,
            "assessable_expected": 0,
            "assessable_taken": 0,
            "low_stock": 0,
            "expiring": 0,
            "expired": 0,
            "stock_alerts": [],
            "skipped_week": 0,
            "worst_rate": None,
            "taken_today_active": 0,
            "skipped_today_active": 0,
            "oldest_started_at": "",
            "worst_started_at": "",
            "resumed_today": False,
            "worst_resumed": False,
        })
        # 打卡/未服活动对已停用药物同样聚合：停药当天的打卡仍是
        # 今天的健康记录（与 recorded_today/streak 口径一致）
        entry["taken_today"] += int(item.get("today_count") or 0)
        entry["skipped_today"] += int(item.get("skipped_today") or 0)
        if item.get("active"):
            # 卡片/CSV 的「今日 N 次」与依从率并排展示，只能用在用
            # 药物的打卡，不能用已停用药物凑数（第八十轮）
            entry["taken_today_active"] += int(
                item.get("today_count") or 0
            )
            entry["skipped_today_active"] += int(
                item.get("skipped_today") or 0
            )
        last_taken = str(item.get("last_taken_at") or "")
        if last_taken > entry["last_taken_at"]:
            entry["last_taken_at"] = last_taken
        last_skip = str(item.get("last_skip_at") or "")
        if last_skip > entry["last_skip_at"]:
            entry["last_skip_at"] = last_skip
        # 近 7 天漏服对已停用药物同样聚合：停药当周的历史漏服仍是
        # 健康记录，与 skipped_today/健康提示口径一致
        entry["skipped_week"] += int(item.get("skipped_range") or 0)
        if not item.get("active"):
            continue
        if item.get("name"):
            medication_names_by_profile.setdefault(
                profile, []
            ).append(str(item["name"]))
        entry["active"] += 1
        if item.get("low_stock"):
            entry["low_stock"] += 1
        if item.get("expired"):
            entry["expired"] += 1
        elif item.get("expiring_soon"):
            entry["expiring"] += 1
        if (
            item.get("low_stock")
            or item.get("expired")
            or item.get("expiring_soon")
        ) and len(entry["stock_alerts"]) < 3:
            entry["stock_alerts"].append(item.get("name") or "")
        expected_week = int(item.get("expected_week_doses") or 0)
        # 无明确频次（必要时/每月一次等）的药物只展示次数，不进入
        # 家庭依从率的分子
        if expected_week > 0:
            entry["week_count"] += int(item.get("week_count") or 0)
        entry["expected_week_doses"] += expected_week
        started_text = str(
            item.get("started_at") or item.get("created_at") or ""
        )
        if str(item.get("resumed_at") or "")[:10] == datetime.now().strftime(
            "%Y-%m-%d"
        ):
            entry["resumed_today"] = True
        skip_worst_sample = (
            started_text[:10] == datetime.now().strftime("%Y-%m-%d")
            # 当天重新启用的药不是「新开」：按治疗窗继续计入依从
            # （第一百二十三-轮 round77 口径）；高频新药同样豁免
            # （第一百二十四轮 [16]）
            and not item.get("resumed_at")
        )
        if expected_week > 0 and not skip_worst_sample:
            # 当天新开的药整周应服次数同样不计入家庭依从率：
            # 「当天新开药不算依从问题」与健康提示同口径
            # （第一百二十三轮 [10]）
            entry["assessable_expected"] += expected_week
            entry["assessable_taken"] += int(
                item.get("week_count") or 0
            )
        if expected_week > 0 and started_text and (
            not entry["oldest_started_at"]
            or started_text < entry["oldest_started_at"]
        ):
            # 「必要时」等无需计算依从的药不提供样本门槛：只有
            # 真正贡献应服次数的药才开始计样本（第一百二十二轮 [13]）
            entry["oldest_started_at"] = started_text
        if expected_week > 0:
            # 每周一次的低频药完全没吃同样是 0%：不能因为
            # expected_week<3 就被其它药的高打卡率掩盖
            week_rate = adherence_rate(
                int(item.get("week_count") or 0), expected_week
            )
            if week_rate is not None and not skip_worst_sample and (
                entry["worst_rate"] is None
                or week_rate < entry["worst_rate"]
            ):
                # 家庭/单成员卡片都用单药最差打卡率：一种药完全
                # 没吃不能被其它药的高打卡率稀释成「正常」
                entry["worst_rate"] = week_rate
                entry["worst_started_at"] = started_text
                entry["worst_resumed"] = bool(
                    item.get("resumed_at")
                )
        if len(entry["names"]) < 3:
            entry["names"].append(item.get("name") or "")

    for entry in medications_by_profile.values():
        entry.pop("expected_week_doses")
        entry.pop("week_count")
        expected = entry.pop("assessable_expected")
        taken = entry.pop("assessable_taken")
        entry["adherence"] = (
            {
                "expected": expected,
                "taken": taken,
                "rate": adherence_rate(taken, expected),
            }
            if expected else None
        )

    reminders_by_profile: Dict[str, Dict[str, int]] = {}
    for item in reminders:
        profile = item.get("profile") or ""
        entry = reminders_by_profile.setdefault(profile, {
            "pending": 0, "overdue": 0, "due_today": 0,
        })
        entry["pending"] += 1
        due = str(item.get("due_at") or "")[:10]
        if due and due < today:
            entry["overdue"] += 1
        elif due == today:
            entry["due_today"] += 1

    symptoms_by_profile: Dict[str, Dict[str, Any]] = {}
    for item in symptoms:
        profile = item.get("profile") or ""
        entry = symptoms_by_profile.setdefault(profile, {
            "count": 0, "latest": None, "max_severity": 0,
            "severe_symptom": "",
        })
        entry["count"] += 1
        severity = int(item.get("severity") or 0)
        if severity > int(entry["max_severity"] or 0):
            entry["max_severity"] = severity
            entry["severe_symptom"] = item.get("symptom", "")
        if entry["latest"] is None:
            entry["latest"] = {
                "symptom": item.get("symptom", ""),
                "severity": severity,
                "recorded_at": item.get("recorded_at", ""),
            }

    vaccinations_by_profile: Dict[str, Dict[str, Any]] = {}
    # 未来日期的接种尚未发生（24h 容差允许的明天）：不能作为
    # 「最近接种」清掉前一剂真实逾期（第一百四十九轮 [14]）
    past_vaccinations = [
        item for item in vaccinations
        if str(item.get("vaccinated_at") or "")[:10] <= today
    ]
    latest_vaccination_ids = _latest_vaccination_ids(past_vaccinations)
    for item in past_vaccinations:
        profile = item.get("profile") or ""
        entry = vaccinations_by_profile.setdefault(profile, {
            "count": 0, "latest": None, "next_due": "",
            # 下一剂所属疫苗：各疫苗各自的最新剂里取最早到期日，
            # 可能与「最近接种」不是同一种疫苗，导出时必须带上名字
            "next_due_vaccine": "", "overdue": 0,
            "overdue_items": [],
        })
        entry["count"] += 1
        if entry["latest"] is None:
            entry["latest"] = {
                "vaccine_name": item.get("vaccine_name", ""),
                "dose_number": int(item.get("dose_number") or 0),
                "vaccinated_at": item.get("vaccinated_at", ""),
            }
        if int(item.get("id") or 0) not in latest_vaccination_ids:
            continue
        due = str(item.get("next_due") or "")[:10]
        if due:
            if due < today:
                entry["overdue"] += 1
                if len(entry["overdue_items"]) < 3:
                    entry["overdue_items"].append(
                        f"{item.get('vaccine_name') or '疫苗'}"
                        f" 应于 {due}"
                    )
            elif not entry["next_due"] or due < entry["next_due"]:
                entry["next_due"] = due
                entry["next_due_vaccine"] = str(
                    item.get("vaccine_name") or ""
                )

    labs_by_profile: Dict[str, Dict[str, Any]] = {}
    for item in lab_results:
        profile = item.get("profile") or ""
        entry = labs_by_profile.setdefault(profile, {
            "count": 0, "abnormal": 0, "critical": 0,
            "items": [], "critical_items": [], "latest_at": "",
        })
        entry["count"] += 1
        tested_at = str(item.get("tested_at") or "")
        if tested_at > str(entry["latest_at"] or ""):
            entry["latest_at"] = tested_at
        if item.get("critical"):
            entry["critical"] += 1
            if len(entry["critical_items"]) < 3:
                value = f"{float(item.get('value') or 0):g}"
                unit = str(item.get("unit") or "")
                if unit:
                    value += f" {unit}"
                entry["critical_items"].append(
                    f"{item.get('item') or '化验'} {value}".strip()
                )
        if item.get("abnormal"):
            entry["abnormal"] += 1
            if len(entry["items"]) < 3:
                value = f"{float(item.get('value') or 0):g}"
                unit = str(item.get("unit") or "")
                if unit:
                    value += f" {unit}"
                entry["items"].append(
                    f"{item.get('item') or '化验'} {value}".strip()
                )

    # 第184轮 [5][6]：关注窗口（max(days,30) 天）内的症状/化验摘要，
    # 只用于 _family_attention 与未保存成员卡的存在性判定
    attention_symptoms_by_profile: Dict[str, Dict[str, Any]] = {}
    attention_labs_by_profile: Dict[str, Dict[str, Any]] = {}
    if attention_days == days:
        # 第184轮复核三 [13]：同窗口直接复用已聚合摘要
        attention_symptoms_by_profile = symptoms_by_profile
        attention_labs_by_profile = labs_by_profile
    for item in (() if attention_days == days else attention_symptoms):
        profile = item.get("profile") or ""
        entry = attention_symptoms_by_profile.setdefault(profile, {
            "count": 0, "max_severity": 0, "severe_symptom": "",
        })
        entry["count"] += 1
        severity = int(item.get("severity") or 0)
        if severity > int(entry["max_severity"] or 0):
            entry["max_severity"] = severity
            entry["severe_symptom"] = item.get("symptom", "")
    for item in (() if attention_days == days else attention_lab_results):
        profile = item.get("profile") or ""
        entry = attention_labs_by_profile.setdefault(profile, {
            "count": 0, "abnormal": 0, "critical": 0,
            "items": [], "critical_items": [],
        })
        entry["count"] += 1
        if item.get("critical"):
            entry["critical"] += 1
            if len(entry["critical_items"]) < 3:
                value = f"{float(item.get('value') or 0):g}"
                unit = str(item.get("unit") or "")
                if unit:
                    value += f" {unit}"
                entry["critical_items"].append(
                    f"{item.get('item') or '化验'} {value}".strip()
                )
        if item.get("abnormal"):
            entry["abnormal"] += 1
            if len(entry["items"]) < 3:
                value = f"{float(item.get('value') or 0):g}"
                unit = str(item.get("unit") or "")
                if unit:
                    value += f" {unit}"
                entry["items"].append(
                    f"{item.get('item') or '化验'} {value}".strip()
                )

    labs_history_by_profile: Dict[str, List[Dict[str, Any]]] = {}
    for item in lab_history:
        profile = item.get("profile") or ""
        # 「未指定档案」的化验/慢病同样参与用药安全核对（与 insights 一致）
        labs_history_by_profile.setdefault(profile, []).append(item)
    condition_names_by_profile: Dict[str, List[str]] = {}
    for item in condition_items:
        profile = item.get("profile") or ""
        name = str(item.get("name") or "").strip()
        if name:
            condition_names_by_profile.setdefault(
                profile, []
            ).append(name)
    allergy_items = await asyncio.to_thread(
        store.list_allergies, None, True, None, "", 100000
    )
    allergy_parts_by_profile: Dict[str, List[str]] = {}
    for item in allergy_items:
        profile = item.get("profile") or ""
        substance = str(item.get("substance") or "").strip()
        if substance:
            allergy_parts_by_profile.setdefault(
                profile, []
            ).append(substance)
    for profile, context in contexts.items():
        context_allergies = str(
            (context or {}).get("allergies") or ""
        ).strip()
        if context_allergies:
            allergy_parts_by_profile.setdefault(
                profile, []
            ).append(context_allergies)
    from core.medication_lab_safety import check_medication_lab_safety
    from core.condition_drug_safety import check_condition_drug_safety
    from core.medication_safety import check_medication_safety

    # 档案补充信息里的「正在使用的药物」与用药清单同等参与检查
    safety_names_by_profile: Dict[str, List[str]] = {
        profile: list(names)
        for profile, names in medication_names_by_profile.items()
    }
    for profile, context in contexts.items():
        for medication_name in _context_medication_names(context):
            bucket = safety_names_by_profile.setdefault(profile, [])
            if medication_name not in bucket:
                bucket.append(medication_name)
    medication_lab_by_profile: Dict[str, Dict[str, Any]] = {}
    for profile, med_names in safety_names_by_profile.items():
        # 「；」保留档案分句边界（第一百一十一轮 [11]）；家属用药
        # 分句与过敏陈述不能作为在用药物参与相互作用
        # （第一百一十二轮 [8]、第一百一十三轮 [10]）
        patient_ctx = contexts.get(profile) or {}
        patient_names = [
            filtered_name
            for name in med_names
            for filtered_name in [
                _patient_medication_text(
                    str(name or ""),
                    {
                        "age": str(patient_ctx.get("age") or ""),
                        "sex": str(patient_ctx.get("sex") or ""),
                    },
                ).strip()
            ]
            if filtered_name
        ]
        channel_names = [
            name for name in patient_names
            if _strip_allergy_statements(name).strip()
        ]
        base_safety = check_medication_safety(
            "；".join(med_names),
            {
                "medications": "；".join(channel_names),
                # 与 _evaluate_medication_safety/健康提示同口径用「；」：
                # 补充过敏史里的「无药物过敏/否认X过敏」只能否定它自己
                # 那一句，不能吞掉前面的结构化过敏原（第七十八轮）
                "allergies": "；".join(
                    allergy_parts_by_profile.get(profile, [])
                ),
                "age": str((contexts.get(profile) or {}).get("age") or ""),
                "sex": str((contexts.get(profile) or {}).get("sex") or ""),
            },
        )
        base_alerts = base_safety.get("alerts") or []
        # 纯过敏陈述不是在用药物，化验/慢病通道剔除
        # （第一百一十一轮 [15]）
        lab_safety_alerts = check_medication_lab_safety(
            channel_names,
            labs_history_by_profile.get(profile, []),
            contexts.get(profile) or {},
        ).get("alerts") or []
        condition_safety_alerts = check_condition_drug_safety(
            channel_names,
            condition_names_by_profile.get(profile, []),
        ).get("alerts") or []
        combined = base_alerts + lab_safety_alerts + condition_safety_alerts
        if combined:
            combined_level = "warning" if any(
                str(alert.get("severity") or "warning") != "info"
                for alert in combined
            ) else "info"
            medication_lab_by_profile[profile] = {
                "count": len(combined),
                "alerts": combined[:3],
                "lab_count": len(lab_safety_alerts),
                "condition_count": len(condition_safety_alerts),
                "base_count": len(base_alerts),
                # 与健康提示/用药表单同口径：info 级提示不标成警告
                "level": combined_level,
            }

    conditions_by_profile: Dict[str, Dict[str, Any]] = {}
    for item in condition_items:
        profile = item.get("profile") or ""
        entry = conditions_by_profile.setdefault(profile, {
            "count": 0, "names": [],
        })
        entry["count"] += 1
        if len(entry["names"]) < 5:
            entry["names"].append(item.get("name") or "")

    visits_by_profile: Dict[str, Dict[str, Any]] = {}
    for item in visit_records:
        profile = item.get("profile") or ""
        entry = visits_by_profile.setdefault(profile, {
            "count": 0, "latest": None, "overdue_followup": "",
        })
        entry["count"] += 1
        followup_day = str(item.get("next_followup_date") or "")[:10]
        if (
            followup_day
            and followup_day < today
            and not item.get("followup_scheduled")
        ):
            # 逾期待复诊：与健康提示 followup_overdue 同口径
            if (
                not entry["overdue_followup"]
                or followup_day < entry["overdue_followup"]
            ):
                entry["overdue_followup"] = followup_day
        if (
            entry["latest"] is None
            and str(item.get("visit_date") or "")[:10] <= today
        ):
            entry["latest"] = {
                "id": item.get("id"),
                "visit_date": item.get("visit_date", ""),
                "diagnosis": item.get("diagnosis", ""),
                "department": item.get("department", ""),
                "doctor": item.get("doctor", ""),
                "next_followup_date": item.get("next_followup_date", ""),
            }

    care_by_profile: Dict[str, Dict[str, Any]] = {}
    care_latest_done: Dict[str, str] = {}
    for item in care_items:
        profile = item.get("profile") or ""
        done_at = str(item.get("last_done_at") or "")
        # 完成复查计划同样是一次健康记录：与 recorded_days 口径一致，
        # 「最近活动」不能漏掉它（停用计划的完成历史也算）。未来
        # 日期（24 小时容差允许的明天）不能遮蔽窗口内真实完成，
        # 也不能凭空生成成员卡（第一百四十七轮 [12]）
        if (
            done_at
            and done_at[:10] <= today
            and done_at > care_latest_done.get(profile, "")
        ):
            care_latest_done[profile] = done_at
        if not item.get("active"):
            continue
        entry = care_by_profile.setdefault(profile, {
            "overdue": 0, "due_soon": 0, "next": None, "items": [],
            "overdue_items": [],
        })
        if item.get("overdue"):
            entry["overdue"] += 1
            if len(entry["overdue_items"]) < 3:
                entry["overdue_items"].append(
                    item.get("title") or ""
                )
        if item.get("due_soon"):
            entry["due_soon"] += 1
        due = str(item.get("next_due_at") or "")
        if due and (
            entry["next"] is None
            or due < str(entry["next"].get("next_due_at") or "")
        ):
            entry["next"] = {
                "id": item.get("id"),
                "title": item.get("title", ""),
                "next_due_at": due,
                "days_until": item.get("days_until"),
            }
        if (
            item.get("overdue") or item.get("due_soon")
        ) and len(entry["items"]) < 3:
            entry["items"].append(item.get("title") or "")

    appointments_by_profile: Dict[str, Dict[str, Any]] = {}
    for item in appointments:
        profile = item.get("profile") or ""
        entry = appointments_by_profile.setdefault(profile, {
            "upcoming": 0, "next": None, "overdue": 0,
        })
        if item.get("status") != "upcoming":
            continue
        if item.get("is_past"):
            # 已过期未处理的预约：家庭关注与健康提示必须同口径
            entry["overdue"] += 1
            continue
        entry["upcoming"] += 1
        current = entry["next"]
        if current is None or str(item.get("scheduled_at") or "") < str(
            current.get("scheduled_at") or ""
        ):
            entry["next"] = {
                "id": item.get("id"),
                "title": item.get("title", ""),
                "scheduled_at": item.get("scheduled_at", ""),
                "department": item.get("department", ""),
                "doctor": item.get("doctor", ""),
                "days_until": item.get("days_until"),
            }

    sessions_by_profile: Dict[str, Dict[str, Any]] = {}
    for item in sessions:
        profile = item.get("profile") or ""
        if int(item.get("message_count") or 0) <= 0:
            continue
        at = str(
            item.get("updated_at") or item.get("created_at") or ""
        )
        if not at or at[:10] < cutoff:
            continue
        entry = sessions_by_profile.setdefault(profile, {
            "count": 0, "latest_at": "",
        })
        entry["count"] += 1
        if at > entry["latest_at"]:
            entry["latest_at"] = at

    # 第190轮 [13]：近 max(days,30) 天分级告警是否由 days 窗口外的
    # 旧读数触发（血压/血糖/目标超标/指标未达标），供 attention 标注窗口
    window_bp_peaks: Dict[str, List[float]] = {}
    window_glucose_groups: Dict[str, Dict[str, List[float]]] = {}
    window_target_over_counts: Dict[str, Dict[str, int]] = {}
    for item in window_metrics:
        profile_key = item.get("profile") or ""
        metric = str(item.get("metric") or "")
        try:
            value1 = float(item.get("value1") or 0)
            value2 = (
                float(item["value2"])
                if item.get("value2") is not None else None
            )
        except (TypeError, ValueError):
            continue
        if metric == "bp":
            peak = window_bp_peaks.setdefault(profile_key, [0.0, 0.0])
            peak[0] = max(peak[0], value1)
            peak[1] = max(peak[1], value2 or 0.0)
        if metric == "glucose" and (
            profile_key, "glucose"
        ) not in target_map:
            group = window_glucose_groups.setdefault(profile_key, {
                "fasting": [0.0, 0], "postprandial": [0.0, 0],
                "random": [0.0, 0],
            })
            context = str(item.get("context") or "unspecified")
            if context in ("fasting", "unspecified"):
                group["fasting"][0] += value1
                group["fasting"][1] += 1
            elif context == "postprandial":
                group["postprandial"][0] += value1
                group["postprandial"][1] += 1
            elif context in ("bedtime", "random"):
                group["random"][0] += value1
                group["random"][1] += 1
        target = target_map.get((profile_key, metric))
        if (
            target is not None
            and metric
            and metric not in DAILY_ACCUMULATING_METRICS
            and metric_over_target(metric, value1, value2, target)
        ):
            counts = window_target_over_counts.setdefault(profile_key, {})
            counts[metric] = counts.get(metric, 0) + 1

    def _window_glucose_alert(profile_key: str) -> bool:
        group = window_glucose_groups.get(profile_key)
        if not group:
            return False
        fasting = group["fasting"]
        postprandial = group["postprandial"]
        random_group = group["random"]
        return bool(
            (fasting[1] and fasting[0] / fasting[1] >= 7)
            or (postprandial[1] and postprandial[0] / postprandial[1] >= 11.1)
            or (random_group[1] and random_group[0] / random_group[1] >= 11.1)
        )

    profiles = []
    attention_window_names: set = set()
    for name in names:
        metrics = sorted(
            metrics_by_profile.get(name, []),
            key=lambda row: str(row.get("measured_at") or ""),
            reverse=True,
        )
        medication = medications_by_profile.get(name, {
            "active": 0, "taken_today": 0, "skipped_today": 0,
            "names": [], "last_taken_at": "", "last_skip_at": "",
            "adherence": None,
            "low_stock": 0, "expiring": 0, "expired": 0,
            "stock_alerts": [],
        })
        reminder = reminders_by_profile.get(name, {
            "pending": 0, "overdue": 0, "due_today": 0,
        })
        symptom = symptoms_by_profile.get(name, {
            "count": 0, "latest": None, "max_severity": 0,
            "severe_symptom": "",
        })
        vaccination = vaccinations_by_profile.get(name, {
            "count": 0, "latest": None, "next_due": "", "overdue": 0,
            "overdue_items": [],
        })
        appointment = appointments_by_profile.get(name, {
            "upcoming": 0, "next": None, "overdue": 0,
        })
        labs = labs_by_profile.get(name, {
            "count": 0, "abnormal": 0, "critical": 0,
            "items": [], "critical_items": [],
        })
        attention_symptom = attention_symptoms_by_profile.get(name, {
            "count": 0, "max_severity": 0, "severe_symptom": "",
        })
        attention_labs = attention_labs_by_profile.get(name, {
            "count": 0, "abnormal": 0, "critical": 0,
            "items": [], "critical_items": [],
        })
        if (
            int(attention_symptom.get("max_severity") or 0) >= 7
            or int(attention_labs.get("abnormal") or 0)
            or int(attention_labs.get("critical") or 0)
        ):
            # 第184轮复核 [13]：只有 30 天窗口内真正产生关注告警的
            # 症状/化验才保留成员卡，避免 8–30 天的正常记录复活
            # 没有任何展示数据的幽灵卡片
            attention_window_names.add(name)
        medication_lab = medication_lab_by_profile.get(name, {
            "count": 0, "alerts": [],
        })
        critical = critical_by_profile.get(name, {
            "count": 0, "items": [],
        })
        care = care_by_profile.get(name, {
            "overdue": 0, "due_soon": 0, "next": None, "items": [],
            "overdue_items": [],
        })
        visits = visits_by_profile.get(name, {
            "count": 0, "latest": None,
        })
        conditions_info = conditions_by_profile.get(name, {
            "count": 0, "names": [],
        })
        consultation = sessions_by_profile.get(name, {
            "count": 0, "latest_at": "",
        })
        def _past_or_today(value: Any) -> str:
            text = str(value or "")
            return text if text and text[:10] <= today else ""

        activity_candidates = [
            _past_or_today(metrics[0]["measured_at"]) if metrics else "",
            _past_or_today(latest_symptom_at.get(name, "")),
            _past_or_today(
                (vaccination.get("latest") or {}).get("vaccinated_at")
                or ""
            ),
            _past_or_today(
                latest_session_at.get(name, "")
                or consultation.get("latest_at") or ""
            ),
            _past_or_today(medication.get("last_taken_at") or ""),
            _past_or_today(medication.get("last_skip_at") or ""),
            _past_or_today(
                latest_lab_at.get(name, "") or (labs.get("latest_at") or "")
            ),
            _past_or_today(
                (visits.get("latest") or {}).get("visit_date") or ""
            ),
            _past_or_today(care_latest_done.get(name, "")),
        ]
        last_activity = max(activity_candidates)
        # 停药后当天的打卡日志仍属于健康记录，统一按 store 的
        # recorded_days 判断；接种/化验/就诊记录需单独补充。
        recorded_today = (
            today in recorded_day_sets.get(name, set())
            or str(
                (vaccination.get("latest") or {}).get("vaccinated_at") or ""
            )[:10] == today
            or str(labs.get("latest_at") or "")[:10] == today
            or str(
                (visits.get("latest") or {}).get("visit_date") or ""
            )[:10] == today
        )
        attention = _family_attention(
            critical=critical,
            # 第182轮 [13]：风险来自 30 天窗口，不能再被 7 天会诊计数门控
            consultation_risk=risk_by_profile.get(name, ""),
            # 第184轮 [6]：关注告警与健康提示同用 30 天窗口
            labs=attention_labs,
            reminders=reminder,
            care=care,
            symptoms=attention_symptom,
            medications=medication,
            medication_lab=medication_lab,
            vaccinations=vaccination,
            appointments=appointment,
            visits=visits,
            glucose_alert=glucose_alert_by_profile.get(name, ""),
            bp_alert=bp_alert_by_profile.get(name),
            target_alert=target_alert_by_profile.get(name),
            metrics=metrics,
            stale_critical=stale_critical_by_profile.get(name, []),
        )
        def _attention_from_older_window() -> bool:
            # 第184轮复核三 [9]：只判断最终胜出的触发来源是否来自
            # days 窗口之外，不能因其它类别的计数差异误标注
            attention_label = str(attention.get("label") or "")
            if attention_label.startswith("危急值"):
                # 第192轮 [14]：危急读数来自 180 天新鲜期但超出 days
                # 窗口时按近 180 天窗口标注；复核 [6] 改为使用完整
                # 危急值日期集合（最新 + 180 天回溯扫描），任一读数
                # 在窗口外即统一标注「近 180 天」（与 [15] 同口径）
                crit_days = [
                    day for day in critical_days_by_profile.get(name, [])
                    if day
                ]
                return any(day < cutoff for day in crit_days)
            if attention_label.startswith("化验危急值"):
                return int(attention_labs.get("critical") or 0) > int(
                    labs.get("critical") or 0
                )
            if attention_label.startswith("化验异常"):
                return int(attention_labs.get("abnormal") or 0) > int(
                    labs.get("abnormal") or 0
                )
            if "重度症状" in attention_label:
                return int(attention_symptom.get("max_severity") or 0) > int(
                    symptom.get("max_severity") or 0
                )
            # 第190轮 [13]：30 天分级产生的血压/血糖/目标/未达标告警
            # 若 days 窗口内没有达标触发读数，同样标注「近 30 天」
            if attention_label == "血压偏高":
                peak = window_bp_peaks.get(name) or [0.0, 0.0]
                # 第192轮 [16]：详情峰值取自近 30 天聚合，窗口内峰值
                # 更小说明详情含窗口外旧值，同样按近 30 天标注
                full_peak = bp_peaks.get(name) or [0.0, 0.0]
                if peak[0] < full_peak[0] or peak[1] < full_peak[1]:
                    return True
                if attention.get("level") == "warning":
                    return not (peak[0] >= 160 or peak[1] >= 100)
                return not (peak[0] >= 140 or peak[1] >= 90)
            if attention_label == "血糖偏高":
                # 第192轮 [16]：详情均值按血糖组优先级取自近 30 天，
                # 胜出组含窗口外读数时同样标注近 30 天
                full_group = glucose_groups.get(name) or {}
                win_group = window_glucose_groups.get(name) or {}
                winner = ""
                for group_key, threshold in (
                    ("fasting", 7),
                    ("postprandial", 11.1),
                    ("random", 11.1),
                ):
                    bucket = full_group.get(group_key)
                    if bucket and bucket[1] and (
                        bucket[0] / bucket[1] >= threshold
                    ):
                        winner = group_key
                        break
                if not winner:
                    return not _window_glucose_alert(name)
                win_bucket = win_group.get(winner)
                win_count = int(win_bucket[1]) if win_bucket else 0
                full_count = int(full_group[winner][1])
                return full_count > win_count
            if attention_label.startswith("指标未达标"):
                # 第192轮 [15]：任一未达标读数来自 days 窗口外时整条
                # 告警按 max(days,30) 窗口标注，不把旧读数当近 N 天结论
                return any(
                    item.get("over_target")
                    and not item.get("stale")
                    and str(item.get("measured_at") or "")[:10] < cutoff
                    for item in (metrics or [])
                )
            if attention_label == "最近会诊提示高风险":
                # 第192轮 [21]：高危会诊来自 30 天窗口而超出 days 窗口
                return not bool(risk_in_period.get(name, False))
            member_target_alert = target_alert_by_profile.get(name)
            if member_target_alert and attention_label == str(
                member_target_alert.get("label") or ""
            ):
                counts = window_target_over_counts.get(name) or {}
                full_counts = target_over_counts.get(name) or {}
                # 第191轮 [19]：任一指标的超标次数只来自 days 窗口外时，
                # 整条目标告警按近 30 天标注，不把窗口外次数当本视图结论
                if any(
                    int(counts.get(metric) or 0) < int(full_count or 0)
                    for metric, full_count in full_counts.items()
                ):
                    return True
                # 第193轮 [16]：目标告警详情的血压峰值取自近 30 天聚合
                # （bp_show_peaks），窗口内峰值更小说明详情含窗口外达标
                # 读数的高值，同样按近 30 天标注
                if "bp" in full_counts:
                    show = bp_show_peaks.get(name) or {}
                    win_peak = window_bp_peaks.get(name) or [0.0, 0.0]
                    if (
                        float(show.get("sys", 0.0) or 0.0) > win_peak[0]
                        or float(show.get("dia", 0.0) or 0.0) > win_peak[1]
                    ):
                        return True
                wmax = max(counts.values()) if counts else 0
                peak = window_bp_peaks.get(name) or [0.0, 0.0]
                w_heavy = bool(
                    "bp" in counts and (peak[0] >= 160 or peak[1] >= 100)
                )
                if str(member_target_alert.get("level") or "info") == "warning":
                    return not (wmax >= 2 or w_heavy)
                return wmax == 0
            return False

        if attention.get("level") != "ok" and _attention_from_older_window():
            # 第184轮复核 [11]：触发关注的是超出本视图 days 窗口的
            # 8–30 天记录时，明确标注近 N 天窗口，避免与 days 展示
            # 计数/CSV 化验列互相矛盾
            # 第192轮 [14]：危急值来自 180 天新鲜期，窗口按 180 天标注
            older_window_days = (
                METRIC_STALE_DAYS
                if str(attention.get("label") or "").startswith("危急值")
                else max(days, 30)
            )
            attention = {
                **attention,
                "label": f"近 {older_window_days} 天"
                f"{attention.get('label') or ''}",
                "window_days": older_window_days,
                "in_period": False,
            }
        profiles.append({
            "name": name,
            "display_name": name or "未指定",
            "context": contexts.get(name) or {},
            "metrics": metrics,
            "medications": medication,
            "medication_lab_safety": medication_lab,
            "reminders": reminder,
            "symptoms": symptom,
            "vaccinations": vaccination,
            "appointments": appointment,
            "labs": labs,
            "critical_alerts": critical,
            "care_plan": care,
            "visits": visits,
            "conditions": conditions_info,
            "consultations": {
                **consultation,
                "risk": risk_by_profile.get(name, ""),
                "risk_answered_at": risk_answered_at.get(name, ""),
                "risk_in_period": bool(risk_in_period.get(name, False)),
                "risk_window_days": max(days, 30),
            },
            "attention": attention,
            "last_activity": last_activity,
            "recorded_today": recorded_today,
            "streak": _streak_info(
                recorded_days.get(name, [])
            )["current"],
        })

    profiles.sort(
        key=lambda item: (item["last_activity"], item["name"]),
        reverse=True,
    )
    # 稳定排序：需要关注的成员排在前面，同级别内保持最近活动顺序
    saved_name_set = set(contexts)

    def _has_displayable_data(member: Dict[str, Any]) -> bool:
        """成员卡是否有任何会渲染的数据（与前端卡片口径一致）。

        仅剩用量流水（已删档案）、未指定附件、已完成预约、已解决
        慢病或已停用过敏的遗留名字不再生成空白成员卡。
        """
        if member.get("name") in saved_name_set:
            return True
        if member.get("name") in attention_window_names:
            # 第184轮 [5]：关注窗口（max(days,30) 天）内仍有症状/化验
            # 的未保存/未指定成员不能被展示窗口过滤掉
            return True
        if member.get("metrics"):
            return True
        med = member.get("medications") or {}
        if (
            int(med.get("active") or 0)
            or med.get("names")
            # 停药药物的近 7 天漏服会在家庭关注与 CSV 展示，
            # 不能生成空白卡时把这条警告一起过滤掉
            # 第187轮 [23]：漏服日志与 taken_today 同口径——仅对未指定
            # 档案或仍在保存的成员展示，已删档案仅剩停用药物的漏服
            # 流水时不复活成员卡
            or (
                (
                    int(med.get("skipped_week") or 0)
                    or int(med.get("skipped_today") or 0)
                    # 停药当天的打卡仍是今天的健康记录；仅对未指定
                    # 档案或仍在保存的成员展示（已删档案仅剩停药流水
                    # 时不复活卡片，与 round57 契约一致）
                    or int(med.get("taken_today") or 0)
                )
                and (
                    member.get("name") in saved_name_set
                    or not member.get("name")
                )
            )
        ):
            return True
        reminder = member.get("reminders") or {}
        if (
            int(reminder.get("pending") or 0)
            or int(reminder.get("overdue") or 0)
            or int(reminder.get("due_today") or 0)
        ):
            return True
        if int((member.get("symptoms") or {}).get("count") or 0):
            return True
        vaccination = member.get("vaccinations") or {}
        if (
            int(vaccination.get("count") or 0)
            or int(vaccination.get("overdue") or 0)
        ):
            # 疫苗记录会随卡片疫苗 chip 与 CSV 展示（含未指定档案），
            # 逾期疫苗不能因为未选档案而从家庭页消失
            return True
        if int((member.get("labs") or {}).get("count") or 0):
            return True
        care = member.get("care_plan") or {}
        care_done_at = care_latest_done.get(member.get("name", ""), "")
        if (
            int(care.get("overdue") or 0)
            or int(care.get("due_soon") or 0)
            or care.get("next")
            # 完成复查计划同样是窗口内的健康记录：仅有停用计划完成
            # 历史的未指定/已删档案也要保留成员卡，与连续天数/周报
            # 口径一致（第一百四十五轮 [17]）。未来日期不能凭空
            # 生成成员卡：与 last_activity/recorded_today 同口径
            # （第一百四十六轮 [15]）
            or (
                care_done_at
                and cutoff <= care_done_at[:10] <= today
            )
        ):
            return True
        if (member.get("visits") or {}).get("latest"):
            # 只有可展示的（非未来）最近就诊才算：未来日期的遗留
            # 就诊记录前端不渲染
            return True
        appointment_info = member.get("appointments") or {}
        if (
            int(appointment_info.get("upcoming") or 0)
            or int(appointment_info.get("overdue") or 0)
        ):
            return True
        if int((member.get("conditions") or {}).get("count") or 0):
            return True
        if int((member.get("consultations") or {}).get("count") or 0):
            return True
        # 第182轮复核 [10]：8–30 天窗口内的高/紧急会诊风险同样可展示
        if (member.get("consultations") or {}).get("risk") in {
            "high", "emergency"
        }:
            return True
        return False

    profiles = [
        item for item in profiles if _has_displayable_data(item)
    ]
    profiles.sort(
        key=lambda item: FAMILY_ATTENTION_ORDER.get(
            (item.get("attention") or {}).get("level"), 9
        )
    )
    return {"days": days, "profiles": profiles}


@app.get("/api/family/overview/export.csv")
async def export_family_overview_csv(days: int = 7):
    """导出家庭健康总览 CSV（带 BOM），每位成员一行。"""
    import csv
    import io

    data = await family_overview(days=days)
    days = data["days"]
    await record_audit(
        "family.overview.export.csv",
        detail=f"days={days} count={len(data['profiles'])}",
    )
    rows = [[
        "成员", "年龄", "性别", "最近指标", "用药", "近7天依从率",
        "待办提醒", f"近{days}天症状", f"近{days}天会诊", "最近活动",
        "疫苗接种", "用药库存", "下次就诊", "化验异常", "危急值",
        "复查计划", "最近就诊", "慢病", "关注提示",
    ]]
    for item in data["profiles"]:
        context = item.get("context") or {}
        metric_parts = []
        for metric in (item.get("metrics") or [])[:3]:
            unit = metric.get("unit") or ""
            direction = metric.get("target_direction")
            suffix = ""
            if metric.get("over_target"):
                suffix = (
                    "（低于目标）" if direction == "low" else "（超标）"
                )
            if metric.get("daily_total") is not None:
                # 今日有记录：展示当日累计并按同一数字判定方向
                text = (
                    f"{metric['label']} 今日累计 "
                    f"{metric['daily_total']:g}{unit}{suffix}"
                )
            elif metric.get("daily_judged_total") is not None:
                # 今天没记录：明确标注判定所用的是哪一天的累计，
                # 不能与「最近单条读数」混成同一行的两个数字
                judged_day = str(
                    metric.get("daily_judged_day") or ""
                )[5:]
                day_prefix = f"{judged_day}累计 " if judged_day else "累计 "
                text = (
                    f"{metric['label']} {day_prefix}"
                    f"{metric['daily_judged_total']:g}{unit}{suffix}"
                )
            else:
                text = f"{metric['label']} {metric['value']} ".strip()
                text = (text + unit).strip()
                text += suffix
            metric_parts.append(text)
        metric_text = "；".join(metric_parts)
        medications = item.get("medications") or {}
        medication_text = ""
        adherence_text = ""
        if medications.get("active"):
            active_taken_today = medications.get(
                "taken_today_active", medications.get("taken_today", 0)
            )
            medication_text = (
                f"{medications['active']} 种，"
                f"今日 {active_taken_today} 次"
            )
            skipped_week = int(medications.get("skipped_week") or 0)
            if skipped_week:
                medication_text += f"，近 7 天未服 {skipped_week} 次"
        elif (
            int(medications.get("taken_today") or 0) > 0
            or int(medications.get("skipped_week") or 0)
        ):
            # 已停用药物：停药当天的打卡与当周漏服同样是健康记录，
            # 与卡片/复制文本口径一致
            stopped_parts = []
            taken_today = int(medications.get("taken_today") or 0)
            if taken_today:
                stopped_parts.append(f"今日 {taken_today} 次")
            skipped_week = int(medications.get("skipped_week") or 0)
            if skipped_week:
                stopped_parts.append(f"近 7 天未服 {skipped_week} 次")
            medication_text = "已停用，" + "，".join(stopped_parts)
        # 近 7 天依从率与药物启停状态无关：在用药物同样要有该列，
        # 不能只在已停用分支里赋值
        adherence = medications.get("adherence")
        if adherence:
            csv_rate = medications.get("worst_rate")
            if csv_rate is None:
                csv_rate = adherence["rate"]
            adherence_text = f"{csv_rate}%"
        reminders = item.get("reminders") or {}
        reminder_text = (
            f"待办 {reminders.get('pending', 0)}，"
            f"逾期 {reminders.get('overdue', 0)}，"
            f"今天 {reminders.get('due_today', 0)}"
        )
        symptoms = item.get("symptoms") or {}
        symptom_text = str(symptoms.get("count") or 0)
        latest = symptoms.get("latest") or {}
        if latest.get("symptom"):
            symptom_text += (
                f"（最近 {latest['symptom']} {latest['severity']}/10）"
            )
        consultations = item.get("consultations") or {}
        # 风险等级来自不限窗口的最近一次会诊：窗口内 0 次会诊时
        # 不能写成「近 N 天 0 次（高危）」
        # 第187轮 [17]：risk_label 不受 count 门控——近 N 天 0 次但
        # 30 天窗口内有高危会诊时，风险标注走「近 30 天最近风险」分支
        risk_label = {
            "emergency": "紧急",
            "high": "高危",
            "medium": "中危",
            "low": "低危",
        }.get(consultations.get("risk") or "", "")
        vaccinations_info = item.get("vaccinations") or {}
        vaccination_text = ""
        if vaccinations_info.get("count"):
            vaccination_text = str(vaccinations_info.get("count"))
            latest_vaccination = vaccinations_info.get("latest") or {}
            if latest_vaccination.get("vaccine_name"):
                vaccination_text += (
                    f"（最近 {latest_vaccination['vaccine_name']}"
                    f" 第{int(latest_vaccination.get('dose_number') or 1)}剂）"
                )
            if vaccinations_info.get("overdue"):
                vaccination_text += (
                    f"，逾期 {int(vaccinations_info['overdue'])}"
                )
            elif vaccinations_info.get("next_due"):
                next_due_vaccine = str(
                    vaccinations_info.get("next_due_vaccine") or ""
                )
                latest_name = str(
                    latest_vaccination.get("vaccine_name") or ""
                )
                if next_due_vaccine and next_due_vaccine != latest_name:
                    # 下一剂属于另一种疫苗：紧跟「最近 X 第n剂」后
                    # 直接写日期会被误读为 X 的下一剂（第七十三轮）
                    vaccination_text += (
                        f"，下一剂 {next_due_vaccine}"
                        f" {vaccinations_info['next_due']}"
                    )
                else:
                    vaccination_text += (
                        f"，下一剂 {vaccinations_info['next_due']}"
                    )
        stock_parts = []
        if medications.get("low_stock"):
            stock_parts.append(f"库存偏低 {medications['low_stock']} 种")
        if medications.get("expired"):
            stock_parts.append(f"已过期 {medications['expired']} 种")
        elif medications.get("expiring"):
            stock_parts.append(f"即将过期 {medications['expiring']} 种")
        names = [
            name for name in (medications.get("stock_alerts") or []) if name
        ]
        if names:
            stock_parts.append("；".join(names))
        stock_text = "，".join(stock_parts)
        appointment_info = item.get("appointments") or {}
        next_visit = appointment_info.get("next") or {}
        if next_visit:
            visit_text = (
                f"{str(next_visit.get('scheduled_at') or '')[:16]} "
                f"{next_visit.get('title') or '就诊'}"
            )
            if next_visit.get("department"):
                visit_text += f"（{next_visit['department']}）"
            days_until = next_visit.get("days_until")
            if days_until == 0:
                visit_text += " · 今天"
            elif isinstance(days_until, int) and days_until > 0:
                visit_text += f" · {days_until} 天后"
            if int(appointment_info.get("upcoming") or 0) > 1:
                visit_text += (
                    f"；共 {int(appointment_info['upcoming'])} 个待就诊"
                )
        else:
            visit_text = ""
        labs_info = item.get("labs") or {}
        lab_text = ""
        if labs_info.get("count"):
            lab_text = f"近 {days} 天 {int(labs_info['count'])} 条"
            if labs_info.get("critical"):
                lab_text += f"，危急值 {int(labs_info['critical'])} 项"
            if labs_info.get("abnormal"):
                lab_text += f"，异常 {int(labs_info['abnormal'])} 项"
            names = [name for name in (labs_info.get("items") or []) if name]
            if names:
                lab_text += "（" + "；".join(names) + "）"
        medication_lab_info = item.get("medication_lab_safety") or {}
        if medication_lab_info.get("count"):
            medication_note = (
                f"用药安全需核对 {int(medication_lab_info['count'])} 条"
            )
            # 没有化验结果时不能留下悬空分隔符，误导为化验异常
            lab_text = (
                f"{lab_text}；{medication_note}" if lab_text
                else medication_note
            )
        critical_info = item.get("critical_alerts") or {}
        critical_text = ""
        if critical_info.get("count"):
            critical_text = f"{int(critical_info['count'])} 项"
            names = [
                name for name in (critical_info.get("items") or []) if name
            ]
            if names:
                critical_text += "（" + "；".join(names) + "）"
        care_info = item.get("care_plan") or {}
        care_parts = []
        if care_info.get("overdue"):
            care_parts.append(f"逾期 {int(care_info['overdue'])} 项")
        if care_info.get("due_soon"):
            care_parts.append(f"近 7 天 {int(care_info['due_soon'])} 项")
        next_care = care_info.get("next") or {}
        if next_care.get("title"):
            care_parts.append(
                f"{next_care['title']} {next_care.get('next_due_at', '')}"
            )
        care_text = "，".join(care_parts)
        visit_info = item.get("visits") or {}
        latest_visit = visit_info.get("latest") or {}
        if latest_visit:
            visit_record_text = (
                f"{latest_visit.get('visit_date') or ''} "
                f"{latest_visit.get('diagnosis') or '就诊'}"
            )
            details = [
                latest_visit.get("department") or "",
                latest_visit.get("doctor") or "",
            ]
            details = [part for part in details if part]
            if details:
                visit_record_text += f"（{' · '.join(details)}）"
            if latest_visit.get("next_followup_date"):
                visit_record_text += (
                    f"，下次复诊 {latest_visit['next_followup_date']}"
                )
        else:
            visit_record_text = ""
        conditions_info = item.get("conditions") or {}
        condition_text = ""
        if conditions_info.get("count"):
            condition_text = f"{int(conditions_info['count'])} 项"
            names = [
                name for name in (conditions_info.get("names") or [])
                if name
            ]
            if names:
                condition_text += "（" + "；".join(names) + "）"
        attention_info = item.get("attention") or {}
        attention_text = attention_info.get("label") or ""
        if attention_info.get("detail"):
            attention_text += f"（{attention_info['detail']}）"
        rows.append([
            csv_safe_cell(
                item.get("display_name") or item.get("name", "")
            ),
            csv_safe_cell(context.get("age", "")),
            csv_safe_cell(context.get("sex", "")),
            csv_safe_cell(metric_text),
            csv_safe_cell(medication_text),
            csv_safe_cell(adherence_text),
            csv_safe_cell(reminder_text),
            csv_safe_cell(symptom_text),
            csv_safe_cell(
                f"近 {days} 天 {consultations.get('count', 0)} 次"
                + (
                    f"（{risk_label}）"
                    if risk_label
                    and consultations.get("risk_in_period")
                    and int(consultations.get("count") or 0) > 0
                    else (
                        f"（近 {int(consultations.get('risk_window_days') or 30)}"
                        f" 天最近风险：{risk_label}）"
                        if risk_label
                        and consultations.get("risk_answered_at")
                        and (
                            consultations.get("risk_in_period") is False
                            # 第195轮 [14]：窗口内有分级答复但计数为 0 时
                            # 不能静默省略风险
                            or int(consultations.get("count") or 0) <= 0
                        )
                        else ""
                    )
                )
            ),
            csv_safe_cell(item.get("last_activity", "")),
            csv_safe_cell(vaccination_text),
            csv_safe_cell(stock_text),
            csv_safe_cell(visit_text),
            csv_safe_cell(lab_text),
            csv_safe_cell(critical_text),
            csv_safe_cell(care_text),
            csv_safe_cell(visit_record_text),
            csv_safe_cell(condition_text),
            csv_safe_cell(attention_text),
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = f"medix-family-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/family/compare")
async def family_compare(metric: str = "weight", days: int = 30):
    """家庭指标对比：按档案统计指定指标的平均值与最近记录。"""
    from memory import get_session_store
    from memory.session_store import METRIC_TYPES

    metric = str(metric or "").strip()
    if metric not in METRIC_TYPES:
        raise HTTPException(status_code=400, detail="不支持的指标类型")
    days = max(1, min(int(days or 30), 365))
    store = get_session_store()
    from memory.session_store import DAILY_ACCUMULATING_METRICS

    names = await asyncio.to_thread(store.list_used_profile_names)
    # 未指定档案但已有该指标记录时也要参与对比，避免“全家都看不到”
    unassigned_summary = await asyncio.to_thread(
        store.metric_summary, "", metric, days
    )
    if unassigned_summary and int(unassigned_summary.get("count") or 0):
        names = list(names) + [""]
    rows = []
    for name in names:
        summary = await asyncio.to_thread(
            store.metric_summary, name, metric, days
        )
        if summary is None:
            continue
        latest = summary.get("latest") or {}
        value1 = summary.get("value1") or {}
        value2 = summary.get("value2") or {}
        if metric in DAILY_ACCUMULATING_METRICS:
            # 每日累计指标按“天”统计：平均/极值/达标次数都用当日合计
            series = await asyncio.to_thread(
                store.metric_daily_series, name, metric, days
            )
            target = summary.get("target")
            target_lb = summary.get("target_lower_bound")
            if not series:
                # 第185轮 [20]：无记录成员同样保留一行（count=0），
                # 与非每日分支一致，不能从家庭对比里消失
                rows.append({
                    "name": name,
                    "count": 0,
                    "day_count": 0,
                    "avg_value1": None,
                    "avg_value2": None,
                    "min_value1": None,
                    "max_value1": None,
                    "latest": None,
                    "within_target": None,
                    "target_lower_bound": target_lb,
                    "target": target,
                    "daily_total": summary.get("daily_total"),
                    "daily_count": summary.get("daily_count"),
                    "daily_within_target": summary.get(
                        "daily_within_target"
                    ),
                    "daily_metric": True,
                })
                continue
            totals = [row["total"] for row in series]
            within = None
            if target is not None:
                try:
                    threshold = float(target["value1"])
                except (TypeError, ValueError, KeyError):
                    threshold = None
                if threshold is not None:
                    within = sum(
                        1 for total in totals
                        if (total >= threshold if target_lb
                            else total <= threshold)
                    )
            latest_day = series[-1]
            rows.append({
                "name": name,
                # 第185轮 [20]：count 为记录条数（与非每日指标语义一致），
                # 天数单独放在 day_count（前端/CSV 对每日累计指标按天展示）
                "count": int(summary.get("count") or 0),
                "day_count": len(series),
                "avg_value1": round(sum(totals) / len(totals), 1),
                "avg_value2": None,
                "min_value1": min(totals),
                "max_value1": max(totals),
                "latest": {
                    "value1": latest_day["total"],
                    "value2": None,
                    "unit": summary.get("latest", {}).get("unit", "")
                    if summary.get("latest") else "",
                    "measured_at": latest_day["day"],
                },
                "within_target": within,
                "target_lower_bound": target_lb,
                "target": target,
                "daily_total": summary.get("daily_total"),
                "daily_count": summary.get("daily_count"),
                "daily_within_target": summary.get("daily_within_target"),
                "daily_metric": True,
            })
            continue
        rows.append({
            "name": name,
            "count": int(summary.get("count") or 0),
            "avg_value1": value1.get("avg"),
            "avg_value2": value2.get("avg"),
            "min_value1": value1.get("min"),
            "max_value1": value1.get("max"),
            "latest": {
                "value1": latest.get("value1"),
                "value2": latest.get("value2"),
                "unit": latest.get("unit", ""),
                "measured_at": latest.get("measured_at", ""),
            } if latest else None,
            "within_target": summary.get("within_target"),
            "target_lower_bound": summary.get("target_lower_bound"),
            "target": summary.get("target"),
            "daily_total": summary.get("daily_total"),
            "daily_count": summary.get("daily_count"),
            "daily_within_target": summary.get("daily_within_target"),
        })
    rows.sort(
        key=lambda row: (
            row["avg_value1"] is None,
            -(row["avg_value1"] or 0),
            row["name"],
        )
    )
    label, unit, _ = METRIC_TYPES[metric]
    return {
        "metric": metric,
        "metric": metric,
        "label": label,
        "unit": unit,
        "days": days,
        "profiles": rows,
    }


@app.get("/api/family/compare/export.csv")
async def export_family_compare_csv(metric: str = "weight", days: int = 30):
    """导出家庭指标对比 CSV（带 BOM）。"""
    import csv
    import io

    data = await family_compare(metric=metric, days=days)
    await record_audit(
        "family.compare.export.csv",
        detail=f"metric={metric} days={data['days']} "
        f"count={len(data['profiles'])}",
    )

    def fmt(value: Any) -> str:
        if value is None:
            return ""
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return str(value)
        return str(int(number)) if number.is_integer() else f"{number:g}"

    from memory.session_store import DAILY_ACCUMULATING_METRICS

    daily_metric = (
        str(data.get("metric") or "") in DAILY_ACCUMULATING_METRICS
    )
    if daily_metric:
        # 第185轮 [20]：每日累计指标按天展示（记录天数/日均），
        # 不再把天数标成「次数」
        rows = [[
            "档案", "指标", "单位", "天数", "日均", "最低日均",
            "最高日均", "记录天数", "达标天数", "最近日期",
            "最近日均", "今日累计",
        ]]
    else:
        rows = [[
            "档案", "指标", "单位", "天数", "平均", "最低", "最高",
            "次数", "达标次数", "最近日期", "最近值", "今日累计",
        ]]
    for item in data["profiles"]:
        avg = fmt(item.get("avg_value1"))
        if item.get("avg_value2") is not None:
            avg += f"/{fmt(item.get('avg_value2'))}"
        latest = item.get("latest") or {}
        latest_value = fmt(latest.get("value1"))
        if latest.get("value2") is not None:
            latest_value += f"/{fmt(latest.get('value2'))}"
        rows.append([
            csv_safe_cell(item.get("name") or "未指定档案"),
            csv_safe_cell(data["label"]),
            csv_safe_cell(data["unit"]),
            str(data["days"]),
            csv_safe_cell(avg),
            csv_safe_cell(fmt(item.get("min_value1"))),
            csv_safe_cell(fmt(item.get("max_value1"))),
            str(int(
                (item.get("day_count") if daily_metric
                 else item.get("count")) or 0
            )),
            csv_safe_cell(fmt(item.get("within_target"))),
            csv_safe_cell(latest.get("measured_at", "")),
            csv_safe_cell(latest_value),
            csv_safe_cell(fmt(item.get("daily_total"))),
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = (
        "medix-family-compare-"
        + datetime.now().strftime("%Y%m%d")
        + ".csv"
    )
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _attachment_dir_files() -> Dict[str, Dict[str, Any]]:
    """扫描附件目录中的文件，返回文件名到大小/修改时间的映射。"""
    base = _attachment_dir().resolve()
    files: Dict[str, Dict[str, Any]] = {}
    if not base.is_dir():
        return files
    try:
        entries = list(base.iterdir())
    except OSError:
        return files
    for path in entries:
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            files[path.name] = {
                "name": path.name,
                "size": 0,
                "modified_at": "",
                "mtime": 0.0,
                "stat_error": True,
            }
            continue
        try:
            modified_at = datetime.fromtimestamp(
                stat.st_mtime
            ).isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            modified_at = ""
        files[path.name] = {
            "name": path.name,
            "size": stat.st_size,
            "modified_at": modified_at,
            "mtime": stat.st_mtime,
        }
    return files


def _safe_attachment_name(name: Any) -> str:
    text = str(name or "").replace("\\", "/").split("/")[-1]
    text = "".join(char for char in text if char.isprintable())
    text = " ".join(text.split())
    if not text:
        return "附件"
    if len(text) <= 120:
        return text
    suffix = Path(text).suffix
    if suffix and len(suffix) < 120:
        return text[: 120 - len(suffix)].rstrip() + suffix
    return text[:120]


def _attachment_content_matches(mime: str, content: bytes) -> bool:
    """校验文件头，避免把其他内容伪装成图片或 PDF。"""
    if mime == "application/pdf":
        return content.startswith(b"%PDF-")
    if mime == "image/jpeg":
        return content.startswith(b"\xff\xd8\xff")
    if mime == "image/png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/webp":
        return (
            len(content) >= 12
            and content[:4] == b"RIFF"
            and content[8:12] == b"WEBP"
        )
    return False


def _png_dimensions(content: bytes) -> Optional[tuple]:
    if len(content) < 24 or content[12:16] != b"IHDR":
        return None
    return (
        int.from_bytes(content[16:20], "big"),
        int.from_bytes(content[20:24], "big"),
    )


def _jpeg_dimensions(content: bytes) -> Optional[tuple]:
    size = len(content)
    pos = 2
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while pos + 3 < size:
        if content[pos] != 0xFF:
            pos += 1
            continue
        marker = content[pos + 1]
        pos += 2
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker in (0xD9, 0xDA):
            return None
        if pos + 2 > size:
            return None
        length = int.from_bytes(content[pos:pos + 2], "big")
        if length < 2 or pos + length > size:
            return None
        if marker in sof_markers:
            if length < 7:
                return None
            return (
                int.from_bytes(content[pos + 5:pos + 7], "big"),
                int.from_bytes(content[pos + 3:pos + 5], "big"),
            )
        pos += length
    return None


def _webp_dimensions(content: bytes) -> Optional[tuple]:
    if len(content) < 30:
        return None
    chunk = content[12:16]
    if chunk == b"VP8X":
        return (
            1 + int.from_bytes(content[24:27], "little"),
            1 + int.from_bytes(content[27:30], "little"),
        )
    if chunk == b"VP8 ":
        if content[23:26] != b"\x9d\x01\x2a":
            return None
        return (
            int.from_bytes(content[26:28], "little") & 0x3FFF,
            int.from_bytes(content[28:30], "little") & 0x3FFF,
        )
    if chunk == b"VP8L":
        if content[20] != 0x2F:
            return None
        bits = int.from_bytes(content[21:25], "little")
        return (
            1 + (bits & 0x3FFF),
            1 + ((bits >> 14) & 0x3FFF),
        )
    return None


def _attachment_dimensions_allowed(mime: str, content: bytes) -> bool:
    """拒绝解码后规模过大的图片；无法解析尺寸时放行。"""
    if mime == "image/png":
        dimensions = _png_dimensions(content)
    elif mime == "image/jpeg":
        dimensions = _jpeg_dimensions(content)
    elif mime == "image/webp":
        dimensions = _webp_dimensions(content)
    else:
        return True
    if dimensions is None:
        return True
    width, height = dimensions
    if width <= 0 or height <= 0:
        return False
    return (
        width <= MAX_ATTACHMENT_EDGE
        and height <= MAX_ATTACHMENT_EDGE
        and width * height <= MAX_ATTACHMENT_PIXELS
    )


@app.post("/api/attachments")
async def upload_attachment(
    request: Request,
    file: UploadFile = File(...),
    profile: str = Form(""),
    kind: str = Form("other"),
    ref_id: int = Form(0),
    note: str = Form(""),
):
    """上传本地就医资料（JPG/PNG/WebP/PDF，单文件不超过 10 MB）。"""
    from memory import get_session_store
    from memory.session_store import ATTACHMENT_KINDS

    if (
        _request_content_length(request)
        > MAX_ATTACHMENT_UPLOAD_BYTES + 1024 * 1024
    ):
        raise HTTPException(status_code=413, detail="附件超过 10 MB")
    if ref_id < 0 or ref_id > MAX_SQLITE_INT:
        raise HTTPException(status_code=400, detail="关联记录编号不正确")
    raw_name = str(file.filename or "").replace("\\", "/").split("/")[-1]
    # 扩展名从原始文件名读取，避免超长名称被截断后再取后缀
    suffix = Path(raw_name).suffix.lower()
    original_name = _safe_attachment_name(raw_name)
    mime = ATTACHMENT_MIME_BY_EXT.get(suffix)
    if mime is None:
        raise HTTPException(
            status_code=400, detail="仅支持 JPG/PNG/WebP/PDF 附件"
        )
    declared = str(file.content_type or "").split(";")[0].strip().lower()
    if declared in {"image/jpg", "image/pjpeg"}:
        declared = "image/jpeg"
    elif declared == "application/x-pdf":
        declared = "application/pdf"
    if (
        declared
        and declared != "application/octet-stream"
        and declared != mime
    ):
        raise HTTPException(
            status_code=400, detail="附件类型与扩展名不一致"
        )
    content = await file.read(MAX_ATTACHMENT_UPLOAD_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="附件内容为空")
    if len(content) > MAX_ATTACHMENT_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="附件超过 10 MB")
    if not _attachment_content_matches(mime, content):
        raise HTTPException(
            status_code=400, detail="附件内容与文件类型不一致"
        )
    if not _attachment_dimensions_allowed(mime, content):
        raise HTTPException(
            status_code=400, detail="图片尺寸过大，请压缩后再上传"
        )

    store = get_session_store()
    kind_key = str(kind or "other").strip().lower()
    if kind_key not in ATTACHMENT_KINDS:
        kind_key = "other"
    if ref_id:
        if kind_key not in {"visit", "lab"}:
            raise HTTPException(
                status_code=400, detail="该资料类型不支持关联记录"
            )
        getter = (
            store.get_visit_record if kind_key == "visit"
            else store.get_lab_result
        )
        record = await asyncio.to_thread(getter, ref_id)
        if record is None:
            raise HTTPException(
                status_code=400, detail="关联的就诊/化验记录不存在"
            )
        if (
            _normalized_profile_key(record.get("profile"))
            != _normalized_profile_key(profile)
        ):
            raise HTTPException(
                status_code=400, detail="关联记录不属于该患者档案"
            )

    attachment_dir = _attachment_dir().resolve()
    attachment_dir.mkdir(parents=True, exist_ok=True)
    restrict_permissions(attachment_dir, 0o700)
    stored_name = f"{uuid.uuid4().hex}{suffix}"
    target = (attachment_dir / stored_name).resolve()
    if target.parent != attachment_dir:
        raise HTTPException(status_code=400, detail="附件名称不正确")
    try:
        target.write_bytes(content)
        restrict_permissions(target, 0o600)
    except OSError:
        logger.warning("附件写入失败")
        raise HTTPException(status_code=500, detail="附件保存失败")

    try:
        item = await asyncio.to_thread(
            store.add_attachment,
            profile,
            kind_key,
            ref_id,
            original_name,
            stored_name,
            mime,
            len(content),
            note,
        )
    except Exception:
        try:
            target.unlink()
        except OSError:
            pass
        logger.exception("附件登记失败")
        raise HTTPException(status_code=500, detail="附件保存失败")
    if item is None:
        try:
            target.unlink()
        except OSError:
            pass
        raise HTTPException(status_code=400, detail="附件信息不正确")
    await record_audit("attachment.create", str(item["id"]))
    return {"ok": True, "attachment": item}


@app.get("/api/attachments")
async def list_attachments(
    profile: Optional[str] = None,
    kind: Optional[str] = None,
    ref_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0,
    q: str = "",
    linked: Optional[bool] = None,
    start: str = "",
    end: str = "",
    sort: str = "",
    snapshot: bool = False,
):
    """附件列表（不含文件内容）；可按档案、类型、关联、日期与关键字筛选。"""
    from memory import get_session_store
    from memory.session_store import ATTACHMENT_KINDS

    # snapshot=True 供 CSV 导出一致性快照使用（一次性读取全部匹配行）
    limit = max(1, min(int(limit or 100), 100000 if snapshot else 1000))
    offset = _bounded_offset(offset)
    q = " ".join(str(q or "").split())[:80]
    kind_key = str(kind or "").strip().lower()
    if kind_key and kind_key not in ATTACHMENT_KINDS:
        raise HTTPException(status_code=400, detail="资料类型不正确")
    if ref_id is not None and (ref_id < 0 or ref_id > MAX_SQLITE_INT):
        raise HTTPException(status_code=400, detail="关联记录编号不正确")

    def _day(value: str, label: str) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"{label}格式应为 YYYY-MM-DD"
            )

    start_day = _day(start, "开始日期")
    end_day = _day(end, "结束日期")
    if start_day and end_day and start_day > end_day:
        raise HTTPException(
            status_code=400, detail="开始日期不能晚于结束日期"
        )
    sort_key = str(sort or "").strip().lower()
    if sort_key not in {
        "", "created_asc", "size_desc", "size_asc", "name_asc",
    }:
        raise HTTPException(status_code=400, detail="排序方式不正确")
    store = get_session_store()
    items = await asyncio.to_thread(
        store.list_attachments,
        profile,
        kind_key or None,
        ref_id,
        limit,
        offset,
        q,
        linked,
        start_day,
        end_day,
        sort_key,
    )
    visit_ids = {
        int(item.get("ref_id") or 0)
        for item in items
        if item.get("kind") == "visit" and item.get("ref_id")
    }
    lab_ids = {
        int(item.get("ref_id") or 0)
        for item in items
        if item.get("kind") == "lab" and item.get("ref_id")
    }
    visit_map: Dict[int, Dict[str, Any]] = {}
    lab_map: Dict[int, Dict[str, Any]] = {}
    if visit_ids:
        visits = await asyncio.to_thread(
            store.list_visit_records_by_ids, visit_ids
        )
        visit_map = {
            int(row["id"]): row for row in visits
            if int(row.get("id") or 0) in visit_ids
        }
    if lab_ids:
        labs = await asyncio.to_thread(
            store.list_lab_results_by_ids, lab_ids
        )
        lab_map = {
            int(row["id"]): row for row in labs
            if int(row.get("id") or 0) in lab_ids
        }
    for item in items:
        reference = int(item.get("ref_id") or 0)
        label = ""
        if item.get("kind") == "visit" and reference in visit_map:
            visit = visit_map[reference]
            label = " · ".join(part for part in (
                str(visit.get("visit_date") or "")[:10],
                visit.get("department") or "",
                visit.get("diagnosis") or "",
            ) if part)
        elif item.get("kind") == "lab" and reference in lab_map:
            lab = lab_map[reference]
            try:
                value = f"{float(lab.get('value')):g}"
            except (TypeError, ValueError, OverflowError):
                value = str(lab.get("value") or "")
            result = f"{lab.get('item') or '化验'} {value}".strip()
            if lab.get("unit"):
                result += f" {lab['unit']}"
            label = " · ".join(part for part in (
                str(lab.get("tested_at") or "")[:10],
                result,
                lab.get("panel") or "",
            ) if part)
        item["ref_label"] = label[:100]
    attachment_dir = _attachment_dir().resolve()
    for item in items:
        stored_name = str(item.get("stored_name") or "")
        target = None
        if stored_name:
            try:
                target = (attachment_dir / stored_name).resolve()
            except (OSError, ValueError):
                target = None
        item["file_missing"] = not bool(
            target
            and target.parent == attachment_dir
            and target.is_file()
        )
    total_count = 0
    total_size = 0
    if items:
        total_count = int(items[0].pop("_total_count", len(items)))
        total_size = int(items[0].pop("_total_size", 0))
    elif offset:
        # 翻页越过末页时列表为空，但总数仍应按筛选条件返回
        probe = await asyncio.to_thread(
            store.list_attachments,
            profile,
            kind_key or None,
            ref_id,
            1,
            0,
            q,
            linked,
            start_day,
            end_day,
            sort_key,
        )
        if probe:
            total_count = int(probe[0].get("_total_count") or 0)
            total_size = int(probe[0].get("_total_size") or 0)
    for item in items:
        item.pop("_total_count", None)
        item.pop("_total_size", None)
    return {
        "attachments": items,
        "total_count": total_count,
        "total_size": total_size,
    }


@app.get("/api/attachments/counts")
async def attachment_ref_counts(profile: Optional[str] = None):
    """按就诊/化验记录统计已关联附件数量，并返回类型分布。"""
    from memory import get_session_store

    store = get_session_store()
    visit_counts, lab_counts, kinds = await asyncio.gather(
        asyncio.to_thread(
            store.count_attachments_by_ref, "visit", profile
        ),
        asyncio.to_thread(
            store.count_attachments_by_ref, "lab", profile
        ),
        asyncio.to_thread(store.attachment_kind_stats, profile),
    )
    return {
        "counts": {"visit": visit_counts, "lab": lab_counts},
        "kinds": kinds,
        "total_count": sum(item["count"] for item in kinds),
        "total_size": sum(item["size"] for item in kinds),
    }


@app.get("/api/attachments/export.csv")
async def export_attachments_csv(
    profile: Optional[str] = None,
    kind: str = "",
    ref_id: Optional[int] = None,
    start: str = "",
    end: str = "",
    q: str = "",
    linked: Optional[bool] = None,
    sort: str = "",
):
    """导出附件清单 CSV（带 BOM，不含文件内容）。"""
    import csv
    import io

    rows = [[
        "上传日期", "文件名", "类型", "大小(字节)", "备注",
        "关联状态", "关联编号", "关联摘要", "文件状态",
    ]]
    # 一次性读取快照：分页 OFFSET 在导出期间增删附件时会错位
    data = await list_attachments(
        profile=profile,
        kind=kind,
        ref_id=ref_id,
        limit=100000,
        offset=0,
        q=q,
        linked=linked,
        start=start,
        end=end,
        sort=sort,
        snapshot=True,
    )
    for item in data.get("attachments") or []:
        rows.append([
            csv_safe_cell(str(item.get("created_at") or "")[:10]),
            csv_safe_cell(item.get("original_name") or "附件"),
            csv_safe_cell(item.get("kind_label") or "其他"),
            str(int(item.get("size") or 0)),
            csv_safe_cell(item.get("note") or ""),
            "已关联" if item.get("ref_id") else "未关联",
            str(int(item.get("ref_id") or 0)),
            csv_safe_cell(item.get("ref_label") or ""),
            "缺失" if item.get("file_missing") else "正常",
        ])
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = (
        "medix-attachments-"
        + datetime.now().strftime("%Y%m%d")
        + ".csv"
    )
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/attachments/link")
async def link_attachments(payload: AttachmentLinkRequest):
    """批量关联附件到同档案的就诊/化验记录，ref_id=0 表示取消关联。"""
    from memory import get_session_store

    store = get_session_store()
    ids = list(dict.fromkeys(payload.ids))
    if not ids or any(value <= 0 or value > MAX_SQLITE_INT for value in ids):
        raise HTTPException(status_code=400, detail="附件编号不正确")
    items = await asyncio.gather(*(
        asyncio.to_thread(store.get_attachment, value) for value in ids
    ))
    if any(item is None for item in items):
        raise HTTPException(
            status_code=404, detail="部分附件不存在，请刷新后重试"
        )
    profile_keys = {
        _normalized_profile_key(item.get("profile")) for item in items
    }
    kind_key = ""
    if payload.ref_id:
        kinds = {str(item.get("kind") or "") for item in items}
        if len(kinds) != 1 or next(iter(kinds)) not in {"visit", "lab"}:
            raise HTTPException(
                status_code=400,
                detail="只能将同类型的就诊资料或化验单关联到记录",
            )
        kind_key = next(iter(kinds))
        getter = (
            store.get_visit_record if kind_key == "visit"
            else store.get_lab_result
        )
        record = await asyncio.to_thread(getter, payload.ref_id)
        if record is None:
            raise HTTPException(
                status_code=400, detail="关联的就诊/化验记录不存在"
            )
        if (
            len(profile_keys) != 1
            or next(iter(profile_keys))
            != _normalized_profile_key(record.get("profile"))
        ):
            raise HTTPException(
                status_code=400, detail="关联记录不属于该患者档案"
            )
        updated = await asyncio.to_thread(
            store.set_attachment_refs,
            ids,
            payload.ref_id,
            kind_key,
            next(iter(profile_keys)),
        )
    else:
        updated = await asyncio.to_thread(
            store.set_attachment_refs, ids, 0
        )
    if updated != len(ids):
        raise HTTPException(
            status_code=409, detail="部分附件已变化，请刷新后重试"
        )
    await record_audit(
        "attachment.link" if payload.ref_id else "attachment.unlink",
        str(payload.ref_id),
        ",".join(str(value) for value in ids),
    )
    return {"ok": True, "updated": updated, "ref_id": payload.ref_id}


@app.patch("/api/attachments/{attachment_id}")
async def update_attachment_note(
    attachment_id: SafeIntPath, payload: AttachmentNoteRequest
):
    """更新附件备注；备注为空表示清空。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(
        store.get_attachment, attachment_id
    )
    if item is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    fields = _patch_payload(payload)
    if "note" not in fields:
        # 与其它 PATCH 端点一致：未给出字段保持原值
        return {"ok": True, "attachment": item}
    updated = await asyncio.to_thread(
        store.update_attachment_note, attachment_id, fields["note"]
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    await record_audit("attachment.note", str(attachment_id))
    return {"ok": True, "attachment": updated}


@app.get("/api/attachments/{attachment_id}/file")
async def download_attachment(attachment_id: SafeIntPath):
    """读取附件原文件；文件只保存在本机数据目录。"""
    from memory import get_session_store

    item = await asyncio.to_thread(
        get_session_store().get_attachment, attachment_id
    )
    if item is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    attachment_dir = _attachment_dir().resolve()
    target = (attachment_dir / str(item.get("stored_name") or "")).resolve()
    if target.parent != attachment_dir or not target.is_file():
        raise HTTPException(status_code=404, detail="附件文件不存在")
    try:
        handle = open(target, "rb")
    except OSError:
        raise HTTPException(status_code=404, detail="附件文件不存在")
    try:
        size = os.fstat(handle.fileno()).st_size
    except OSError:
        handle.close()
        raise HTTPException(status_code=404, detail="附件文件不存在")
    filename = str(item.get("original_name") or "附件")

    def chunks():
        try:
            while True:
                data = handle.read(64 * 1024)
                if not data:
                    break
                yield data
        finally:
            handle.close()

    return StreamingResponse(
        chunks(),
        media_type=item.get("mime") or "application/octet-stream",
        headers={
            "Content-Disposition":
                f"inline; filename*=utf-8''{quote(filename)}",
            "Content-Length": str(size),
            "Cache-Control": "no-store",
        },
    )


@app.delete("/api/attachments/{attachment_id}")
async def delete_attachment(attachment_id: SafeIntPath):
    """删除附件登记并清理本机文件。"""
    from memory import get_session_store

    store = get_session_store()
    item = await asyncio.to_thread(
        store.get_attachment, attachment_id
    )
    if item is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    attachment_dir = _attachment_dir().resolve()
    target = (
        attachment_dir / str(item.get("stored_name") or "")
    ).resolve()
    if target.parent == attachment_dir:
        try:
            # 先删文件再删登记：文件被占用时保留登记，避免留下无法清理的孤儿文件
            target.unlink(missing_ok=True)
        except OSError:
            logger.warning("附件文件删除失败")
            raise HTTPException(
                status_code=409,
                detail="附件文件正被占用，请稍后重试",
            )
    removed = await asyncio.to_thread(
        store.delete_attachment, attachment_id
    )
    if removed is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    await record_audit("attachment.delete", str(attachment_id))
    return {"ok": True, "id": attachment_id}


@app.post("/api/attachments/bulk_delete")
async def bulk_delete_attachments(request: BulkIdsRequest):
    """批量删除附件；文件逐份清理，登记一次事务删除。"""
    from memory import get_session_store

    store = get_session_store()
    attachment_dir = _attachment_dir().resolve()
    ids = sorted(set(request.ids))
    # 先在删除任何文件前校验编号范围，超出 SQLite 整数范围会导致
    # 查询抛 OverflowError，还会留下「文件已删、登记还在」的孤儿记录
    if any(value <= 0 or value > MAX_SQLITE_INT for value in ids):
        raise HTTPException(status_code=400, detail="附件编号不正确")
    removable = []
    skipped = []
    for attachment_id in ids:
        item = await asyncio.to_thread(
            store.get_attachment, attachment_id
        )
        if item is None:
            skipped.append(attachment_id)
            continue
        target = (
            attachment_dir / str(item.get("stored_name") or "")
        ).resolve()
        if target.parent == attachment_dir:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                # 文件被占用时保留登记，避免留下无法清理的孤儿文件
                skipped.append(attachment_id)
                continue
        removable.append(item)
    removed = await asyncio.to_thread(
        store.delete_attachments_bulk,
        [item["id"] for item in removable],
    )
    await record_audit("attachment.bulk_delete", str(len(removed)))
    return {
        "ok": True,
        "deleted": len(removed),
        "skipped": skipped,
    }


@app.get("/api/attachments/integrity")
async def attachment_integrity(profile: Optional[str] = None):
    """检查附件登记与本地文件是否一致：缺失、孤儿与大小不一致。"""
    from time import time

    from memory import get_session_store
    from memory.session_store import _normalize_profile_name

    all_items = await asyncio.to_thread(
        get_session_store().list_all_attachments
    )
    items = all_items
    if profile is not None:
        # 档案视图只展示该档案（空串=未指定档案）的附件名，
        # 其他成员的缺失文件名不能出现在当前患者状态行里
        wanted_profile = _normalize_profile_name(profile)
        items = [
            item for item in items
            if _normalize_profile_name(
                str(item.get("profile") or "")
            ) == wanted_profile
        ]
    files = await asyncio.to_thread(_attachment_dir_files)
    db_names = {
        os.path.normcase(str(item.get("stored_name"))): item
        for item in items
        if item.get("stored_name")
    }
    # 孤儿判定必须用未过滤的全量登记：其他成员已登记的文件不是孤儿，
    # 否则档案视图会显示不存在的孤儿、清理接口又按全量计算而永远 409
    all_db_names = {
        os.path.normcase(str(item.get("stored_name"))): item
        for item in all_items
        if item.get("stored_name")
    }
    files_norm = {os.path.normcase(name): name for name in files}
    missing = [
        {
            "id": item.get("id"),
            "profile": item.get("profile") or "",
            "kind": item.get("kind") or "",
            "kind_label": item.get("kind_label") or "",
            "original_name": item.get("original_name") or "",
            "stored_name": str(item.get("stored_name") or ""),
        }
        for key, item in db_names.items()
        if key not in files_norm
    ]
    size_mismatch = []
    for key, item in db_names.items():
        file_name = files_norm.get(key)
        if file_name is None:
            continue
        try:
            db_size = int(item.get("size") or 0)
            file_size = int(files[file_name]["size"])
        except (TypeError, ValueError, KeyError, OverflowError):
            continue
        if db_size != file_size:
            size_mismatch.append({
                "id": item.get("id"),
                "profile": item.get("profile") or "",
                "kind": item.get("kind") or "",
                "kind_label": item.get("kind_label") or "",
                "original_name": item.get("original_name") or "",
                "stored_name": str(item.get("stored_name") or ""),
                "db_size": db_size,
                "file_size": file_size,
            })
    size_mismatch.sort(key=lambda item: item["stored_name"])
    now = time()
    orphans = []
    for name, info in files.items():
        if os.path.normcase(name) in all_db_names:
            continue
        orphans.append({
            "name": name,
            "size": info["size"],
            "modified_at": info["modified_at"],
            "recent": now - float(info["mtime"]) < 600,
        })
    orphans.sort(key=lambda item: item["name"])
    return {
        "db_count": len(items),
        "db_total_count": len(all_items),
        "file_count": len(files),
        "missing_count": len(missing),
        "size_mismatch_count": len(size_mismatch),
        "orphan_count": len(orphans),
        "recent_orphan_count": sum(
            1 for item in orphans if item["recent"]
        ),
        "missing": missing[:100],
        "size_mismatch": size_mismatch[:100],
        "orphans": orphans[:100],
    }


@app.get("/api/attachments/export.zip")
async def export_attachments_zip(
    ids: Optional[List[int]] = Query(None)
):
    """把本机附件与清单打包为 ZIP；传 ids 时只导出选中附件。"""
    import hashlib
    import io
    import zipfile

    from memory import get_session_store

    items = await asyncio.to_thread(
        get_session_store().list_all_attachments
    )
    if ids is not None:
        selected_ids = list(dict.fromkeys(ids))
        if (
            not selected_ids
            or len(selected_ids) > 200
            or any(
                value <= 0 or value > MAX_SQLITE_INT
                for value in selected_ids
            )
        ):
            raise HTTPException(
                status_code=400, detail="附件编号应为 1–200 个"
            )
        by_id = {int(item["id"]): item for item in items}
        if any(value not in by_id for value in selected_ids):
            raise HTTPException(
                status_code=404, detail="部分附件不存在"
            )
        items = [by_id[value] for value in selected_ids]

    def _build() -> Tuple[Any, int, int]:
        base = _attachment_dir().resolve()
        manifest = {
            "version": 1,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "count": len(items),
            "items": [],
        }
        total_bytes = 0
        missing_count = 0
        buffer = tempfile.SpooledTemporaryFile(
            max_size=8 * 1024 * 1024, mode="w+b"
        )
        with zipfile.ZipFile(
            buffer, "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for item in items:
                row = {
                    key: item.get(key)
                    for key in (
                        "id", "profile", "kind", "kind_label", "ref_id",
                        "original_name", "stored_name", "mime", "size",
                        "note", "created_at",
                    )
                }
                stored_name = str(item.get("stored_name") or "")
                row["file_error"] = ""
                row["sha256"] = ""
                target = None
                if stored_name:
                    try:
                        target = (base / stored_name).resolve()
                    except (OSError, ValueError):
                        row["file_error"] = "路径不合法"
                if target and target.parent != base:
                    row["file_error"] = "路径不在附件目录"
                present = bool(
                    target
                    and target.parent == base
                    and target.is_file()
                )
                if present:
                    try:
                        file_size = target.stat().st_size
                    except FileNotFoundError:
                        present = False
                    except OSError:
                        present = False
                        row["file_error"] = "无法读取文件信息"
                    else:
                        if (
                            total_bytes + file_size
                            > MAX_ATTACHMENT_EXPORT_BYTES
                        ):
                            raise AttachmentExportTooLarge(
                                "附件总大小超过上限，无法一次导出。"
                            )
                        try:
                            with target.open("rb") as source, archive.open(
                                f"files/{target.name}", "w"
                            ) as destination:
                                hasher = hashlib.sha256()
                                archived_size = 0
                                while True:
                                    chunk = source.read(1024 * 1024)
                                    if not chunk:
                                        break
                                    archived_size += len(chunk)
                                    total_bytes += len(chunk)
                                    if (
                                        total_bytes
                                        > MAX_ATTACHMENT_EXPORT_BYTES
                                    ):
                                        raise AttachmentExportTooLarge(
                                            "附件总大小超过上限，无法一次导出。"
                                        )
                                    hasher.update(chunk)
                                    destination.write(chunk)
                        except FileNotFoundError:
                            present = False
                        except OSError:
                            present = False
                            row["file_error"] = "无法读取文件"
                        else:
                            row["sha256"] = hasher.hexdigest()
                            archive_name = target.name
                            row["archive_name"] = archive_name
                            row["archived_size"] = archived_size
                row["file_present"] = present
                if not present:
                    missing_count += 1
                manifest["items"].append(row)
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
        total_size = buffer.tell()
        buffer.seek(0)
        return buffer, total_size, missing_count

    try:
        buffer, total_size, missing_count = await asyncio.to_thread(_build)
    except AttachmentExportTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    await record_audit(
        "attachment.export",
        detail=(
            f"count={len(items)} missing={missing_count} "
            f"bytes={total_size}"
        ),
    )
    filename = (
        "medix-attachments-"
        + datetime.now().strftime("%Y%m%d")
        + ".zip"
    )

    def _stream():
        try:
            while True:
                chunk = buffer.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            buffer.close()

    return StreamingResponse(
        _stream(),
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{filename}"'
            ),
            "Cache-Control": "no-store",
            "X-Medix-Attachment-Count": str(len(items)),
            "X-Medix-Attachment-Missing": str(missing_count),
        },
    )


@app.post("/api/attachments/cleanup")
async def cleanup_attachment_orphans(request: AttachmentCleanupRequest):
    """清理附件目录中没有数据库登记的孤儿文件。"""
    from time import time

    from memory import get_session_store

    if not request.confirm:
        raise HTTPException(status_code=400, detail="请确认清理孤儿文件。")
    store = get_session_store()
    items = await asyncio.to_thread(store.list_all_attachments)
    db_names = {
        os.path.normcase(str(item.get("stored_name")))
        for item in items
        if item.get("stored_name")
    }
    files = await asyncio.to_thread(_attachment_dir_files)
    orphan_names = [
        name for name in files
        if os.path.normcase(name) not in db_names
    ]
    if request.expected_orphans != len(orphan_names):
        raise HTTPException(
            status_code=409,
            detail=(
                "孤儿文件数量已变化（当前 "
                f"{len(orphan_names)} 个），请重新检查后再清理。"
            ),
        )

    def _remove(names: List[str]) -> tuple:
        base = _attachment_dir().resolve()
        removed = 0
        failed = 0
        skipped = 0
        if not base.is_dir():
            return removed, failed, skipped
        now = time()
        for name in names:
            path = base / name
            if not path.is_file():
                skipped += 1
                continue
            try:
                modified = path.stat().st_mtime
            except OSError:
                failed += 1
                continue
            # 刚写入但尚未登记的文件可能处于上传过程中，保留 10 分钟
            if now - modified < 600:
                skipped += 1
                continue
            # 删除前再确认一次，避免检查后完成的登记被误删
            fresh_names = {
                os.path.normcase(stored)
                for stored in store.list_attachment_stored_names()
            }
            if os.path.normcase(name) in fresh_names:
                continue
            try:
                path.unlink()
            except OSError:
                failed += 1
            else:
                removed += 1
        return removed, failed, skipped

    removed, failed, skipped = await asyncio.to_thread(
        _remove, orphan_names
    )
    await record_audit(
        "attachment.cleanup",
        detail=f"removed={removed} failed={failed} skipped={skipped}",
    )
    return {
        "ok": True,
        "removed": removed,
        "failed": failed,
        "skipped": skipped,
    }


@app.get("/api/health/emergency-card")
async def health_emergency_card(profile: str = ""):
    """急救信息卡：单页可打印 HTML，汇总血型、过敏、用药、慢病与联系人。"""
    import html as html_module

    from memory import get_session_store

    profile_key = _normalized_profile_key(profile)
    if not profile_key:
        raise HTTPException(status_code=400, detail="请先选择患者档案")
    store = get_session_store()
    profiles = await asyncio.to_thread(store.list_profiles)
    context: Dict[str, Any] = {}
    profile_found = False
    for item in profiles:
        if item.get("name") == profile_key:
            context = item.get("context") or {}
            profile_found = True
            break
    allergies, conditions, medications = await asyncio.gather(
        asyncio.to_thread(
            store.list_allergies, profile_key, True, None, "", 1000
        ),
        asyncio.to_thread(
            store.list_conditions, profile_key, True, None, 1000
        ),
        asyncio.to_thread(
            store.list_medications, profile_key, True, 1000
        ),
    )

    escape = html_module.escape
    blood_type = str(context.get("blood_type") or "不详")[:10]
    meta_parts = [f"档案：{profile_key}"]
    age = str(context.get("age") or "").strip()[:10]
    sex = str(context.get("sex") or "").strip()[:10]
    if age:
        meta_parts.append(f"{age} 岁")
    if sex:
        meta_parts.append(sex)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    profile_warning = ""
    if not profile_found:
        profile_warning = (
            '<div class="warning">未找到该档案的保存信息（可能已删除），'
            "血型与紧急联系人可能缺失，请核对后再使用。</div>"
        )

    severity_labels = {
        "mild": "轻度", "moderate": "中度", "severe": "重度",
    }
    allergy_lines = []
    for item in allergies:
        substance = str(item.get("substance") or "").strip()
        if not substance:
            continue
        severity = severity_labels.get(
            str(item.get("severity") or ""), ""
        )
        reaction = str(item.get("reaction") or "").strip()
        parts = [substance]
        if severity:
            parts.append(f"（{severity}）")
        if reaction:
            parts.append(f"：{reaction}")
        allergy_lines.append("".join(parts))

    anticoagulant_keywords = (
        "华法林", "阿司匹林", "氯吡格雷", "替格瑞洛", "利伐沙班",
        "阿哌沙班", "艾多沙班", "达比加群", "肝素", "依诺肝素",
        "warfarin", "aspirin", "clopidogrel", "rivaroxaban", "apixaban",
    )
    medication_lines = []
    medication_text = str(context.get("medications") or "").strip()
    if medication_text:
        suffix = ""
        if any(
            keyword.lower() in medication_text.lower()
            for keyword in anticoagulant_keywords
        ):
            suffix = "（含抗凝/抗血小板记录，注意出血风险）"
        medication_lines.append(f"自述：{medication_text}{suffix}")
    for item in medications:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        dose = str(item.get("dose") or "").strip()
        frequency = str(item.get("frequency") or "").strip()
        line = " ".join(part for part in (name, dose, frequency) if part)
        if any(
            keyword.lower() in name.lower()
            for keyword in anticoagulant_keywords
        ):
            line += "（抗凝/抗血小板，注意出血风险）"
        medication_lines.append(line)

    allergy_text = str(context.get("allergies") or "").strip()
    if allergy_text:
        allergy_lines.append(f"自述：{allergy_text}")

    condition_lines = []
    history_text = str(context.get("history") or "").strip()
    if history_text:
        condition_lines.append(f"自述：{history_text}")
    condition_lines.extend(
        str(item.get("name") or "").strip()
        for item in conditions
        if str(item.get("name") or "").strip()
    )

    contacts_raw = context.get("emergency_contacts") or []
    if isinstance(contacts_raw, str):
        contacts_source = contacts_raw.split("；")
    elif isinstance(contacts_raw, list):
        contacts_source = contacts_raw
    else:
        contacts_source = []
    contacts = [
        str(item).strip()[:60]
        for item in contacts_source
        if str(item).strip()
    ][:2]

    def section(title: str, lines: List[str], empty: str) -> str:
        if lines:
            body = "".join(
                f"<li>{escape(line)}</li>" for line in lines
            )
        else:
            body = f'<li class="empty">{escape(empty)}</li>'
        return (
            f"<section><h2>{escape(title)}</h2>"
            f"<ul>{body}</ul></section>"
        )

    html_content = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>急救信息卡 · {escape(profile_key)}</title>
<style>
  :root {{ --ink:#10202a; --muted:#5b6776; --rule:#d8dee6; --red:#b42318; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:#f3f5f8; color:var(--ink);
         font-family:"Microsoft YaHei", system-ui, sans-serif; }}
  .card {{ max-width:720px; margin:24px auto; background:#fff;
          padding:28px 32px; border-radius:12px;
          border:1px solid var(--rule); }}
  header {{ display:flex; justify-content:space-between;
           align-items:flex-start; gap:16px; padding-bottom:12px;
           border-bottom:3px solid var(--red); }}
  h1 {{ margin:0; font-size:26px; }}
  .meta {{ margin:6px 0 0; color:var(--muted); font-size:13px; }}
  .blood {{ font-size:26px; font-weight:700; color:var(--red);
           text-align:center; line-height:1.2; white-space:nowrap; }}
  .blood small {{ display:block; font-size:12px; font-weight:400;
                 color:var(--muted); }}
  .emergency {{ margin:14px 0; padding:10px 14px; background:#fdf0ef;
               border:1px solid #f0cfc9; color:var(--red);
               font-weight:600; border-radius:8px; }}
  .warning {{ margin:0 0 14px; padding:10px 14px; background:#fff7e6;
             border:1px solid #f0d9a8; color:#8a5a00;
             border-radius:8px; font-size:13px; }}
  section {{ margin-top:16px; }}
  h2 {{ font-size:14px; margin:0 0 6px; color:var(--muted);
       letter-spacing:.08em; }}
  ul {{ margin:0; padding-left:18px; line-height:1.7; }}
  .empty {{ color:var(--muted); }}
  footer {{ margin-top:20px; border-top:1px solid var(--rule);
           padding-top:10px; font-size:12px; color:var(--muted);
           line-height:1.6; }}
  .print-hint {{ margin:0 auto 32px; text-align:center;
                font-size:12px; color:var(--muted); }}
  @media print {{
    body {{ background:#fff; }}
    .card {{ margin:0; border:none; max-width:none; }}
    .print-hint {{ display:none; }}
  }}
</style>
</head>
<body>
<main class="card">
  <header>
    <div>
      <h1>急救信息卡</h1>
      <p class="meta">{escape(" · ".join(meta_parts))} ·
        更新 {escape(generated)}</p>
    </div>
    <div class="blood"><small>血型</small>{escape(blood_type)}</div>
  </header>
  <div class="emergency">
    紧急情况请立即拨打 120。本卡仅整理本机健康记录，不构成诊断或用药建议。
  </div>
  {profile_warning}
  {section("紧急联系人", contacts, "未登记紧急联系人")}
  {section("过敏史", allergy_lines, "未登记活动过敏史")}
  {section("在用药物", medication_lines, "未登记在用药物")}
  {section("慢病与既往问题", condition_lines, "未登记活动慢病")}
  <footer>
    数据来源：MediX 本机档案「{escape(profile_key)}」，生成于
    {escape(generated)}。请定期核对血型、过敏、用药与联系人信息；
    就医时以医院记录和医生判断为准。
  </footer>
</main>
<p class="print-hint">可使用浏览器菜单打印或另存为 PDF。</p>
</body>
</html>"""
    return HTMLResponse(
        content=html_content,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/health/visit-prep")
async def health_visit_prep(
    profile: str = "", days: int = 30, since_last_visit: bool = False
):
    """复诊准备单：汇总近期异常、用药、症状并生成想问医生的问题。"""
    from collections import Counter
    from datetime import timedelta

    from memory import get_session_store
    from memory.session_store import (
        DAILY_ACCUMULATING_METRICS,
        LOWER_BOUND_TARGET_METRICS,
        METRIC_TYPES,
        critical_metric_alerts,
        metric_context_label,
        metric_over_target,
    )

    profile_key = _normalized_profile_key(profile)
    if not profile_key:
        raise HTTPException(status_code=400, detail="请先选择患者档案")
    now = datetime.now()
    store = get_session_store()
    window_from_last_visit = False
    if since_last_visit:
        recent_visits = await asyncio.to_thread(
            store.list_visit_records, profile_key, 0, "", 50
        )
        today_text = now.strftime("%Y-%m-%d")
        recent_visits = [
            item for item in recent_visits
            if str(item.get("visit_date") or "")[:10] <= today_text
        ]
        if recent_visits:
            visit_date = str(
                recent_visits[0].get("visit_date") or ""
            )[:10]
            try:
                parsed_visit = datetime.strptime(
                    visit_date, "%Y-%m-%d"
                ).date()
            except ValueError:
                parsed_visit = None
            if parsed_visit is not None:
                days = max(
                    1,
                    min((now.date() - parsed_visit).days + 1, 180),
                )
                window_from_last_visit = True
    if not window_from_last_visit:
        try:
            days = max(1, min(int(days or 30), 180))
        except (TypeError, ValueError, OverflowError):
            days = 30
    start = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    end = now.strftime("%Y-%m-%d")

    (
        raw_metrics, raw_labs, symptoms, medications, logs,
        allergies, conditions, reminders, visits, care_items, targets,
        attachments,
    ) = await asyncio.gather(
        asyncio.to_thread(
            store.list_metrics, profile_key, None, 100000, days
        ),
        asyncio.to_thread(
            store.list_lab_results, profile_key, None, None, days,
            100000, 0,
        ),
        asyncio.to_thread(
            store.list_symptoms, profile_key, 100000, days
        ),
        asyncio.to_thread(
            store.list_medications, profile_key, True, 1000, 0, days
        ),
        asyncio.to_thread(
            store.list_medication_logs, None, profile_key, 100000, 0, days
        ),
        asyncio.to_thread(
            store.list_allergies, profile_key, True, None, "", 1000
        ),
        asyncio.to_thread(
            store.list_conditions, profile_key, True, None, 1000
        ),
        asyncio.to_thread(store.list_reminders, False, profile_key),
        asyncio.to_thread(store.list_visit_records, profile_key, 0, "", 5),
        asyncio.to_thread(
            store.list_care_items, profile_key, True, False, 1000
        ),
        asyncio.to_thread(store.list_metric_targets, profile_key),
        asyncio.to_thread(
            store.list_attachments, profile_key, None, None, 100, 0
        ),
    )
    attachment_stats = await asyncio.to_thread(
        store.attachment_kind_stats, profile_key
    )

    # “目前用药”只统计仍在用的药物；停用药物在窗口内的旧打卡
    # 不应让准备单出现没有对应药物条目的依从数字
    active_medication_ids = {
        item.get("id") for item in medications if item.get("id") is not None
    }
    logs = [
        item for item in logs
        if item.get("medication_id") in active_medication_ids
    ]

    def format_metric(item: Dict[str, Any]) -> str:
        try:
            first = float(item.get("value1"))
        except (TypeError, ValueError, OverflowError):
            return ""
        second = item.get("value2")
        if item.get("metric") == "bp" and second not in (None, ""):
            try:
                return f"{first:g}/{float(second):g}"
            except (TypeError, ValueError, OverflowError):
                return f"{first:g}"
        return f"{first:g}"

    target_map = {
        item["metric"]: item for item in targets if item.get("metric")
    }
    latest_metrics: Dict[str, Dict[str, Any]] = {}
    critical_metrics: Dict[str, Dict[str, Any]] = {}
    for item in raw_metrics:
        metric = str(item.get("metric") or "")
        if (
            not metric
            or str(item.get("measured_at") or "")[:10] > end
        ):
            continue
        if metric not in latest_metrics:
            latest_metrics[metric] = item
        if metric not in critical_metrics and critical_metric_alerts(
            metric, item.get("value1"), item.get("value2")
        ):
            critical_metrics[metric] = item

    # 步数/饮水按自然日累计：用最近一天的合计与每日目标比较，
    # 单条记录只用于展示
    day_totals: Dict[tuple, Dict[str, Any]] = {}
    for item in raw_metrics:
        metric = str(item.get("metric") or "")
        if metric not in DAILY_ACCUMULATING_METRICS:
            continue
        day_key = str(item.get("measured_at") or "")[:10]
        if not day_key or day_key > end:
            continue
        entry = day_totals.setdefault((metric, day_key), {
            "total": 0.0, "count": 0, "item": item,
        })
        entry["total"] += float(item.get("value1") or 0)
        entry["count"] += 1
        if str(item.get("measured_at") or "") > str(
            entry["item"].get("measured_at") or ""
        ):
            entry["item"] = item
    for metric in DAILY_ACCUMULATING_METRICS:
        if metric not in latest_metrics:
            continue
        candidate = max(
            (
                (day_key, entry)
                for (name, day_key), entry in day_totals.items()
                if name == metric
            ),
            key=lambda pair: pair[0],
            default=None,
        )
        if candidate is None:
            continue
        day_key, entry = candidate
        merged = dict(entry["item"])
        merged.update({
            "value1": round(entry["total"], 1),
            "value2": None,
            "measured_at": f"{day_key}T00:00",
            "context": "",
            "note": f"当日累计（{entry['count']} 次记录）",
        })
        latest_metrics[metric] = merged
        critical_metrics.pop(metric, None)
    abnormal_metrics = []
    for metric, latest in latest_metrics.items():
        # 最新一次恢复正常也不能漏掉窗口内更早的危急值
        item = critical_metrics.get(metric, latest)
        target = target_map.get(metric)
        over_target = False
        if target is not None:
            try:
                over_target = metric_over_target(
                    metric, item.get("value1"), item.get("value2"), target
                )
            except (TypeError, ValueError, OverflowError):
                over_target = False
        alerts = critical_metric_alerts(
            metric, item.get("value1"), item.get("value2")
        )
        if not over_target and not alerts:
            continue
        label, unit, _ = METRIC_TYPES.get(metric, (metric, "", (0, 0)))
        abnormal_metrics.append({
            "metric": metric,
            "label": label,
            "value": format_metric(item),
            "unit": unit,
            "measured_at": str(item.get("measured_at") or "")[:16],
            "context": metric_context_label(
                metric, item.get("context")
            ),
            "over_target": over_target,
            "target_direction": (
                "low" if metric in LOWER_BOUND_TARGET_METRICS else "high"
            ),
            "critical": bool(alerts),
            "notes": [alert.get("message") for alert in alerts][:3],
        })
    abnormal_metrics.sort(
        key=lambda item: str(item.get("measured_at") or ""), reverse=True
    )
    abnormal_metrics.sort(key=lambda item: 0 if item["critical"] else 1)

    abnormal_labs = [
        item for item in raw_labs
        if str(item.get("tested_at") or "")[:10] <= end
        and (item.get("abnormal") or item.get("critical"))
    ]
    abnormal_labs.sort(
        key=lambda item: str(item.get("tested_at") or ""), reverse=True
    )
    abnormal_labs.sort(key=lambda item: 0 if item.get("critical") else 1)
    lab_rows = []
    for item in abnormal_labs[:10]:
        try:
            value_text = f"{float(item.get('value')):g}"
        except (TypeError, ValueError, OverflowError):
            value_text = str(item.get("value") or "")
        lab_rows.append({
            "item": str(item.get("item") or ""),
            "panel": str(item.get("panel") or ""),
            "value": value_text,
            "unit": str(item.get("unit") or ""),
            "ref_text": str(item.get("ref_text") or ""),
            "tested_at": str(item.get("tested_at") or "")[:16],
            "abnormal_high": bool(item.get("abnormal_high")),
            "abnormal_low": bool(item.get("abnormal_low")),
            "critical": bool(item.get("critical")),
            "notes": [
                alert.get("message")
                for alert in (item.get("critical_alerts") or [])
            ][:3],
        })

    symptom_buckets: Dict[str, Dict[str, Any]] = {}
    for item in symptoms:
        name = str(item.get("symptom") or "").strip()
        if not name:
            continue
        try:
            severity = int(item.get("severity") or 0)
        except (TypeError, ValueError, OverflowError):
            severity = 0
        if severity <= 0:
            continue
        bucket = symptom_buckets.setdefault(name, {
            "symptom": name,
            "count": 0,
            "max_severity": 0,
            "last_at": "",
        })
        bucket["count"] += 1
        bucket["max_severity"] = max(bucket["max_severity"], severity)
        bucket["last_at"] = max(
            bucket["last_at"], str(item.get("recorded_at") or "")[:16]
        )
    top_symptoms = sorted(
        symptom_buckets.values(),
        key=lambda item: (
            -int(item["max_severity"]), -int(item["count"]), item["symptom"]
        ),
    )[:5]

    skip_logs = [item for item in logs if item.get("skipped")]
    reason_counter = Counter(
        str(item.get("skip_reason_label") or "未说明") for item in skip_logs
    )
    skip_reasons = [
        {"reason": reason, "count": count}
        for reason, count in reason_counter.most_common(3)
    ]
    taken_count = len(logs) - len(skip_logs)

    latest_visit = next(
        (
            item for item in visits
            if str(item.get("visit_date") or "")[:10]
            <= datetime.now().strftime("%Y-%m-%d")
        ),
        None,
    )
    last_visit = None
    if latest_visit:
        last_visit = {
            "visit_date": str(latest_visit.get("visit_date") or "")[:10],
            "department": str(latest_visit.get("department") or ""),
            "doctor": str(latest_visit.get("doctor") or ""),
            "diagnosis": str(latest_visit.get("diagnosis") or ""),
            "advice": str(latest_visit.get("advice") or "")[:300],
            "next_followup_date": str(
                latest_visit.get("next_followup_date") or ""
            )[:10],
        }

    severity_labels = {"mild": "轻度", "moderate": "中度", "severe": "重度"}
    kind_labels = {
        "drug": "药物", "food": "食物",
        "environment": "环境", "other": "其他",
    }
    status_labels = {
        "active": "活动", "controlled": "已控制", "resolved": "已痊愈",
    }
    allergy_rows = [
        {
            "substance": str(item.get("substance") or ""),
            "kind": kind_labels.get(
                str(item.get("kind") or ""), str(item.get("kind") or "")
            ),
            "severity": severity_labels.get(
                str(item.get("severity") or ""),
                str(item.get("severity") or ""),
            ),
            "reaction": str(item.get("reaction") or "")[:120],
        }
        for item in allergies[:8]
    ]
    condition_rows = [
        {
            "name": str(item.get("name") or ""),
            "status": status_labels.get(
                str(item.get("status") or ""),
                str(item.get("status") or ""),
            ),
            "severity": severity_labels.get(
                str(item.get("severity") or ""),
                str(item.get("severity") or ""),
            ),
        }
        for item in conditions[:10]
    ]

    today = end
    reminder_rows = []
    overdue_reminders = 0
    overdue_medication_reminders = 0
    for item in reminders:
        due = str(item.get("due_at") or "")
        overdue = due[:10] < today
        if overdue:
            overdue_reminders += 1
            if item.get("medication_id"):
                overdue_medication_reminders += 1
        if len(reminder_rows) < 5:
            reminder_rows.append({
                "title": str(item.get("title") or "")[:120],
                "due_at": due[:16],
                "overdue": overdue,
            })

    care_due = [
        {
            "title": str(item.get("title") or ""),
            "next_due_at": str(item.get("next_due_at") or "")[:10],
            "days_until": item.get("days_until"),
            "overdue": bool(item.get("overdue")),
        }
        for item in care_items
        if item.get("overdue") or item.get("due_today") or item.get("due_soon")
    ][:5]

    attachment_count = sum(
        int(item.get("count") or 0) for item in attachment_stats
    )
    visit_ref_map = {
        int(row["id"]): row for row in visits if row.get("id")
    }
    lab_ref_map = {
        int(row["id"]): row for row in raw_labs if row.get("id")
    }
    attachment_rows = []
    for item in attachments[:10]:
        ref_id = int(item.get("ref_id") or 0)
        ref_label = ""
        if item.get("kind") == "visit" and ref_id in visit_ref_map:
            visit_ref = visit_ref_map[ref_id]
            ref_label = " · ".join(part for part in (
                str(visit_ref.get("visit_date") or "")[:10],
                visit_ref.get("department") or "",
                visit_ref.get("diagnosis") or "",
            ) if part)
        elif item.get("kind") == "lab" and ref_id in lab_ref_map:
            lab_ref = lab_ref_map[ref_id]
            try:
                value = f"{float(lab_ref.get('value')):g}"
            except (TypeError, ValueError, OverflowError):
                value = str(lab_ref.get("value") or "")
            result = f"{lab_ref.get('item') or '化验'} {value}".strip()
            if lab_ref.get("unit"):
                result += f" {lab_ref['unit']}"
            ref_label = " · ".join(part for part in (
                str(lab_ref.get("tested_at") or "")[:10],
                result,
                lab_ref.get("panel") or "",
            ) if part)
        attachment_rows.append({
            "name": str(item.get("original_name") or "附件")[:120],
            "kind": str(item.get("kind_label") or ""),
            "created_at": str(item.get("created_at") or "")[:10],
            "linked": bool(item.get("ref_id")),
            "ref_label": ref_label[:100],
        })

    active_medications = [
        {
            "name": str(item.get("name") or ""),
            "dose": str(item.get("dose") or ""),
            "frequency": str(item.get("frequency") or ""),
        }
        for item in medications[:20]
    ]

    questions: List[str] = []
    critical_labs = [item for item in lab_rows if item["critical"]]
    other_labs = [item for item in lab_rows if not item["critical"]]
    if critical_labs:
        first = critical_labs[0]
        questions.append(
            f"化验「{first['item']}」达到危急值（{first['value']}"
            f"{first['unit']}，{first['tested_at'][:10]}），"
            "是否需要立即处理或复查？"
        )
    if other_labs:
        critical_names = {item["item"] for item in critical_labs}
        names: List[str] = []
        for item in other_labs:
            name = item["item"]
            if name and name not in names and name not in critical_names:
                names.append(name)
        if names:
            questions.append(
                f"化验 {'、'.join(names[:3])} 异常，"
                "是否需要复查或调整治疗？"
            )
    critical_metrics = [
        item for item in abnormal_metrics if item["critical"]
    ]
    over_target_metrics = [
        item for item in abnormal_metrics
        if item["over_target"] and not item["critical"]
    ]
    if critical_metrics:
        first = critical_metrics[0]
        questions.append(
            f"{first['label']} {first['measured_at'][:10]} 为 "
            f"{first['value']} {first['unit']}（危急值），"
            "需要立即就医还是调整用药？"
        )
    if over_target_metrics:
        parts = []
        for item in over_target_metrics[:3]:
            direction = (
                "低于目标"
                if item.get("target_direction") == "low"
                else "超出目标"
            )
            parts.append(f"{item['label']} {item['value']} {direction}")
        questions.append(
            "、".join(parts) + "，是否需要调整方案？"
        )
    if skip_logs:
        reason_text = (
            f"，主要原因：{skip_reasons[0]['reason']}"
            if skip_reasons else ""
        )
        questions.append(
            f"近 {days} 天有 {len(skip_logs)} 次未服药{reason_text}，"
            "是否需要调整服药方式？"
        )
    if top_symptoms:
        first = top_symptoms[0]
        symptom_prefix = (
            f"近 {days} 天反复出现{first['symptom']}"
            if first["count"] > 1
            else f"近 {days} 天出现{first['symptom']}"
        )
        questions.append(
            f"{symptom_prefix}"
            f"（{first['count']} 次，最高 {first['max_severity']}/10），"
            "是否需要进一步检查？"
        )
    if allergy_rows:
        names = "、".join(item["substance"] for item in allergy_rows[:3])
        kinds = {item["kind"] for item in allergy_rows}
        if kinds == {"药物"}:
            suffix = "用药时需要避开吗？"
        elif kinds == {"食物"}:
            suffix = "饮食上需要避开吗？"
        elif kinds == {"环境"}:
            suffix = "日常生活中需要避开吗？"
        else:
            suffix = "需要如何避开？"
        questions.append(f"目前记录对 {names} 过敏，{suffix}")
    planning_parts: List[str] = []
    if overdue_reminders:
        if overdue_medication_reminders == overdue_reminders:
            planning_parts.append(
                f"{overdue_reminders} 项用药提醒已逾期"
            )
        elif overdue_medication_reminders:
            planning_parts.append(
                f"{overdue_reminders} 项提醒已逾期（含用药提醒）"
            )
        else:
            planning_parts.append(
                f"{overdue_reminders} 项待办提醒已逾期"
            )
    if care_due:
        names = "、".join(
            f"{item['title']}（{item['next_due_at']}）"
            for item in care_due[:3]
        )
        planning_parts.append(f"复查计划 {names} 已临近或逾期")
    if last_visit and last_visit["next_followup_date"]:
        planning_parts.append(
            f"上次就诊建议 {last_visit['next_followup_date']} 复诊"
        )
    if planning_parts:
        questions.append(
            "；".join(planning_parts) + "，本次就诊需要一并安排吗？"
        )
    if not questions:
        questions.append(
            "近期记录较少，请向医生补充描述症状、用药与检查结果。"
        )
    questions = questions[:8]

    lines = [f"复诊准备单（{profile_key} · {start} 至 {end}）", ""]
    if last_visit:
        visit_text = " ".join(part for part in (
            last_visit["visit_date"],
            last_visit["department"],
            last_visit["doctor"],
        ) if part)
        lines.append(f"上次就诊：{visit_text or '已记录'}")
        if last_visit["diagnosis"]:
            lines.append(f"诊断：{last_visit['diagnosis']}")
        if last_visit["advice"]:
            lines.append(f"医嘱：{last_visit['advice']}")
    if abnormal_metrics or lab_rows:
        lines.append("")
        lines.append("一、需要告知医生的异常")
        for item in abnormal_metrics[:8]:
            context = f"（{item['context']}）" if item["context"] else ""
            if item["critical"]:
                flag = "危急值"
            elif item.get("target_direction") == "low":
                flag = "低于目标"
            else:
                flag = "超标"
            lines.append(
                f"- {item['label']} {item['value']} {item['unit']}"
                f" · {item['measured_at'][:10]}{context} · {flag}"
            )
        for item in lab_rows:
            flag = "危急值" if item["critical"] else (
                "偏高" if item["abnormal_high"] else "偏低"
            )
            ref = f"，参考 {item['ref_text']}" if item["ref_text"] else ""
            lines.append(
                f"- 化验 {item['item']} {item['value']} {item['unit']}"
                f" · {item['tested_at'][:10]}{ref} · {flag}"
            )
    if top_symptoms:
        lines.append("")
        lines.append(f"二、近 {days} 天症状")
        for item in top_symptoms:
            lines.append(
                f"- {item['symptom']}：{item['count']} 次，"
                f"最高 {item['max_severity']}/10，最近 {item['last_at'][:10]}"
            )
    if active_medications or logs:
        lines.append("")
        lines.append(f"三、目前用药（{len(medications)} 种）")
        for item in active_medications:
            detail = " ".join(part for part in (
                item["dose"], item["frequency"]
            ) if part)
            lines.append(
                f"- {item['name']}{f'（{detail}）' if detail else ''}"
            )
        lines.append(
            f"- 近 {days} 天打卡：已服 {taken_count} 次，"
            f"未服 {len(skip_logs)} 次"
        )
        if skip_reasons:
            lines.append(
                "- 未服原因："
                + "、".join(
                    f"{item['reason']} {item['count']} 次"
                    for item in skip_reasons
                )
            )
    if allergy_rows or condition_rows:
        lines.append("")
        lines.append("四、过敏与慢病")
        for item in allergy_rows:
            reaction = f"，反应：{item['reaction']}" if item["reaction"] else ""
            lines.append(
                f"- 过敏：{item['substance']}（{item['kind']}，"
                f"{item['severity']}{reaction}）"
            )
        for item in condition_rows:
            lines.append(
                f"- 慢病：{item['name']}（{item['status']}）"
            )
    if reminder_rows or care_due:
        lines.append("")
        lines.append("五、待办与复查")
        for item in reminder_rows:
            flag = "已逾期" if item["overdue"] else "待完成"
            lines.append(f"- 提醒：{item['title']}（{item['due_at'][:10]}，{flag}）")
        for item in care_due:
            flag = "已逾期" if item["overdue"] else "临近"
            lines.append(
                f"- 复查：{item['title']}（{item['next_due_at']}，{flag}）"
            )
    if attachment_rows:
        lines.append("")
        lines.append(f"六、携带资料（{attachment_count} 份）")
        for item in attachment_rows:
            linked = "，已关联" if item["linked"] else ""
            ref_text = (
                f" · {item['ref_label']}" if item.get("ref_label") else ""
            )
            lines.append(
                f"- {item['name']}（{item['kind']}{linked}{ref_text}）"
            )
        omitted = attachment_count - len(attachment_rows)
        if omitted > 0:
            lines.append(f"- 另有 {omitted} 份未列出")
    lines.append("")
    lines.append("建议询问医生：")
    for index, question in enumerate(questions, 1):
        lines.append(f"{index}. {question}")
    lines.append("")
    lines.append(
        "本准备单由 MediX 根据本机健康记录生成，"
        "仅供与医生沟通参考，不构成医疗建议。"
    )

    return {
        "profile": profile_key,
        "start": start,
        "end": end,
        "days": days,
        "since_last_visit": window_from_last_visit,
        "last_visit": last_visit,
        "abnormal_metrics": abnormal_metrics[:8],
        "abnormal_labs": lab_rows,
        "symptoms": top_symptoms,
        "medications": active_medications,
        "medication_summary": {
            "active_count": len(medications),
            "taken_count": taken_count,
            "skipped_count": len(skip_logs),
            "skip_reasons": skip_reasons,
        },
        "allergies": allergy_rows,
        "conditions": condition_rows,
        "reminders": {
            "pending_count": len(reminders),
            "overdue_count": overdue_reminders,
            "items": reminder_rows,
        },
        "care_items": care_due,
        "attachments": attachment_rows,
        "attachment_count": attachment_count,
        "questions": questions,
        "text": "\n".join(lines),
    }


@app.get("/api/health/visit-prep/print")
async def health_visit_prep_print(
    profile: str = "", days: int = 30, since_last_visit: bool = False
):
    """复诊准备单打印版：单页 HTML，可另存为 PDF。"""
    import html as html_module

    data = await health_visit_prep(
        profile=profile, days=days,
        since_last_visit=since_last_visit,
    )
    escape = html_module.escape
    profile_name = escape(str(data.get("profile") or ""))
    range_text = escape(
        f"{data.get('start') or ''} 至 {data.get('end') or ''}"
    )
    generated = escape(datetime.now().strftime("%Y-%m-%d %H:%M"))
    title = escape(f"复诊准备单 · {data.get('profile') or ''}")
    body_text = escape(str(data.get("text") or ""))
    html_content = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{ --ink:#1f2933; --muted:#5b6770; --rule:#d7dde2;
          --accent:#1f6feb; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:#f5f7f9; color:var(--ink);
          font-family: -apple-system, BlinkMacSystemFont, "Segoe UI",
          "PingFang SC", "Microsoft YaHei", sans-serif; }}
  .sheet {{ max-width:820px; margin:24px auto; background:#fff;
            padding:32px 36px; border:1px solid var(--rule);
            border-radius:12px; }}
  header {{ display:flex; justify-content:space-between;
            align-items:flex-start; gap:16px; padding-bottom:12px;
            border-bottom:2px solid var(--accent); }}
  h1 {{ margin:0; font-size:22px; }}
  .meta {{ margin:6px 0 0; color:var(--muted); font-size:13px; }}
  pre {{ white-space:pre-wrap; overflow-wrap:anywhere;
         font-family:inherit; font-size:14px; line-height:1.75;
         margin:18px 0 0; }}
  footer {{ margin-top:20px; border-top:1px solid var(--rule);
            padding-top:10px; font-size:12px; color:var(--muted);
            line-height:1.6; }}
  .print-hint {{ margin:0 auto 32px; text-align:center;
                 font-size:12px; color:var(--muted); }}
  @media print {{
    body {{ background:#fff; }}
    .sheet {{ margin:0; border:none; max-width:none; padding:0; }}
    .print-hint {{ display:none; }}
  }}
  @page {{ margin:16mm; }}
</style>
</head>
<body>
<main class="sheet">
  <header>
    <div>
      <h1>复诊准备单</h1>
      <p class="meta">档案：{profile_name} · {range_text}</p>
    </div>
  </header>
  <pre>{body_text}</pre>
  <footer>
    本准备单由 MediX 根据本机健康记录生成于 {generated}，
    仅供与医生沟通参考，不构成医疗建议。
  </footer>
</main>
<p class="print-hint">可使用浏览器菜单打印或另存为 PDF。</p>
</body>
</html>"""
    return HTMLResponse(
        content=html_content,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/health/dossier.md")
async def export_health_dossier(
    profile: str = "", days: int = 30, allow_unassigned: bool = False
):
    """导出单个患者的健康档案 Markdown（指标、症状、用药、提醒与会诊）。"""
    from memory import get_session_store
    from memory.session_store import (
        DAILY_ACCUMULATING_METRICS,
        LOWER_BOUND_TARGET_METRICS,
        METRIC_TYPES,
        adherence_rate,
        metric_context_label,
        metric_over_target,
    )

    profile_key = _normalized_profile_key(profile)
    # 空档案名表示「未指定档案」的记录；单独导出接口仍要求先选择档案，
    # 家庭导出通过 allow_unassigned=True 附带这部分记录
    if not profile_key and not allow_unassigned:
        raise HTTPException(status_code=400, detail="请先选择患者档案")
    days = max(1, min(int(days or 30), 365))
    store = get_session_store()
    now = datetime.now()
    cutoff = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")

    profiles = await asyncio.to_thread(store.list_profiles)
    context: Dict[str, Any] = {}
    for item in profiles:
        if item.get("name") == profile_key:
            context = item.get("context") or {}
            break
    targets = await asyncio.to_thread(
        store.list_metric_targets, profile_key
    )
    target_map = {
        item["metric"]: item
        for item in targets
        if isinstance(item, dict) and item.get("metric")
    }
    latest_metrics = await asyncio.to_thread(store.latest_metrics, profile_key)
    symptoms = await asyncio.to_thread(
        store.list_symptoms, profile_key, 100000, days
    )
    medications = await asyncio.to_thread(
        store.list_medications, profile_key, False, 100000
    )
    vaccinations = await asyncio.to_thread(
        store.list_vaccinations, profile_key, 100000
    )
    appointments = await asyncio.to_thread(
        store.list_appointments, profile_key, None, False, 100000, 0
    )
    lab_results = await asyncio.to_thread(
        store.list_lab_results, profile_key, None, None, days, 300, 0
    )
    allergies = await asyncio.to_thread(
        store.list_allergies, profile_key, False, None, "", 1000
    )
    condition_items = await asyncio.to_thread(
        store.list_conditions, profile_key, False, None, 1000
    )
    care_items = await asyncio.to_thread(
        store.list_care_items, profile_key, False, False, 1000
    )
    visit_records = await asyncio.to_thread(
        store.list_visit_records, profile_key, 0, "", 1000
    )
    attachments = await asyncio.to_thread(
        store.list_attachments, profile_key, None, None, 1000, 0
    )
    if profile_key:
        reminders = await asyncio.to_thread(
            store.list_reminders, False, profile_key
        )
    else:
        all_reminders = await asyncio.to_thread(
            store.list_reminders, False, None
        )
        reminders = [
            item for item in all_reminders
            if not (item.get("profile") or "")
        ]
    sessions = await asyncio.to_thread(
        store.list_sessions_for_timeline,
        profile_key, cutoff,
        now.replace(
            hour=23, minute=59, second=59
        ).isoformat(timespec="seconds"),
        100000, True,
        by_updated=True,
    )
    from memory.session_store import is_deleted_profile_session

    sessions = [
        item for item in sessions
        if not is_deleted_profile_session(item.get("tags") or [])
    ]
    # 第195轮复核 [8]：与家庭总览/周报同口径，按消息日期补入旧会话，
    # 避免档案同文出现「近 N 天会诊 1 次」与「暂无会诊记录」矛盾
    try:
        dossier_end = (
            datetime.strptime(cutoff, "%Y-%m-%d").date()
            + timedelta(days=days)
        ).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        dossier_end = (
            now.date() + timedelta(days=1)
        ).strftime("%Y-%m-%d")
    try:
        dossier_msg_sessions = await asyncio.to_thread(
            store.sessions_with_messages_between,
            cutoff, dossier_end, profile_key,
        )
    except Exception:
        dossier_msg_sessions = []
    dossier_known_ids = {
        str(item.get("id") or "") for item in sessions
    }
    dossier_msg_by_id = {
        str(item.get("id") or ""): item
        for item in dossier_msg_sessions
        if str(item.get("id") or "")
    }
    for item in sessions:
        # 第196轮 [14]：by_updated 命中的续聊旧会话按窗口内活动日期与
        # 窗口内风险答复展示，与时间线/月历口径一致，不把几十天前的
        # 创建日期和窗口外旧风险放进「近 N 天会诊」
        msg_item = dossier_msg_by_id.get(str(item.get("id") or ""))
        if msg_item is None:
            continue
        if str(item.get("created_at") or "")[:10] < str(cutoff)[:10]:
            last_at = str(msg_item.get("last_at") or "")
            if last_at:
                item["created_at"] = last_at
                item["updated_at"] = last_at
            window_risk = msg_item.get("risk_text") or ""
            item["risk_text"] = window_risk
            # 第196轮复核 [11]：同时覆盖 last_answer，避免窗口内没有
            # 助手答复时渲染回退到全历史旧答复显示窗口外旧风险
            item["last_answer"] = window_risk
    for msg_session in dossier_msg_sessions:
        sid = str(msg_session.get("id") or "")
        if not sid or sid in dossier_known_ids:
            continue
        dossier_known_ids.add(sid)
        last_at = str(msg_session.get("last_at") or "")
        sessions.append({
            "id": sid,
            "profile": msg_session.get("profile") or "",
            "title": msg_session.get("title") or "",
            "created_at": last_at,
            "updated_at": last_at,
            "message_count": int(msg_session.get("message_count") or 1),
            "tags": msg_session.get("tags") or [],
            "risk_text": msg_session.get("risk_text") or "",
        })
    streak = _streak_info(
        await asyncio.to_thread(store.recorded_days, profile_key, 3650)
    )

    lines: List[str] = [
        f"# 健康档案：{profile_key or '未指定'}", ""
    ]
    lines.append(f"- 生成时间：{now.strftime('%Y-%m-%d %H:%M')}")
    context_parts = []
    if context.get("age"):
        context_parts.append(f"{context['age']} 岁")
    if context.get("sex"):
        context_parts.append(str(context["sex"]))
    if context.get("duration"):
        context_parts.append(f"病程：{context['duration']}")
    if context.get("history"):
        context_parts.append(f"既往史：{context['history']}")
    if context.get("medications"):
        context_parts.append(f"长期用药：{context['medications']}")
    if context.get("allergies"):
        context_parts.append(f"过敏史：{context['allergies']}")
    if context_parts:
        lines.append("- 档案信息：" + " · ".join(context_parts))
    lines.append(
        f"- 连续记录：已连续 {streak['current']} 天"
        f"（近 30 天记录 {streak['days_last_30']} 天）"
    )
    lines.append("")

    report = await _weekly_report_impl(
        profile=profile_key, days=days, max_days=365,
        include_previous=False,
    )
    safety = await _medication_safety_for_profile(store, profile_key)
    insights = [
        item for item in _build_health_insights(
            report, safety=safety, family_scope=False
        )
        if item["level"] != "ok"
    ]
    lines.append("## 健康提示")
    if insights:
        level_labels = {
            "danger": "危急",
            "warning": "需关注",
            "info": "提示",
        }
        for item in insights:
            lines.append(
                f"- [{level_labels.get(item['level'], item['level'])}] "
                f"{item['title']}"
                + (f"：{item['detail']}" if item["detail"] else "")
            )
    else:
        lines.append(
            f"- 近 {report.get('days')} 天暂未发现需要特别关注的问题。"
        )
    lines.append("")

    lines.append("## 过敏史")
    if allergies:
        severity_labels = {
            "mild": "轻度",
            "moderate": "中度",
            "severe": "重度",
        }
        kind_labels = {
            "drug": "药物",
            "food": "食物",
            "environment": "环境",
            "other": "其他",
        }
        for item in allergies:
            detail = f"- {item.get('substance') or '过敏原'}"
            extras = [
                item.get("reaction") or "",
                severity_labels.get(item.get("severity") or "", ""),
                kind_labels.get(item.get("kind") or "", ""),
            ]
            extras = [part for part in extras if part]
            if extras:
                detail += f"（{'，'.join(extras)}）"
            if not item.get("active"):
                detail += "（已停用）"
            if item.get("noted_at"):
                detail += f"，发现于 {item['noted_at']}"
            if item.get("note"):
                detail += f"（{item['note']}）"
            lines.append(detail)
    else:
        lines.append("- 暂未记录过敏史")
    lines.append("")

    lines.append("## 慢病清单")
    if condition_items:
        status_labels = {
            "active": "管理中",
            "controlled": "已控制",
            "resolved": "已痊愈",
        }
        severity_labels = {
            "mild": "轻度",
            "moderate": "中度",
            "severe": "重度",
        }
        for item in condition_items:
            detail = f"- {item.get('name') or '健康问题'}"
            extras = []
            if item.get("icd10"):
                extras.append(str(item["icd10"]))
            if item.get("diagnosed_at"):
                extras.append(f"确诊 {item['diagnosed_at']}")
            status_label = status_labels.get(item.get("status") or "", "")
            if status_label:
                extras.append(status_label)
            severity_label = severity_labels.get(
                item.get("severity") or "", ""
            )
            if severity_label:
                extras.append(severity_label)
            if extras:
                detail += f"（{'，'.join(extras)}）"
            if item.get("note"):
                detail += f"（{item['note']}）"
            lines.append(detail)
    else:
        lines.append("- 暂未记录慢病/健康问题")
    lines.append("")

    lines.append("## 复查计划")
    if care_items:
        for item in care_items:
            status = "启用" if item.get("active") else "停用"
            detail = (
                f"- {item.get('title') or '复查'}"
                f"（每 {int(item.get('interval_days') or 0)} 天"
                f"，下次 {item.get('next_due_at') or '—'}"
                f"，{status}）"
            )
            if item.get("last_done_at"):
                detail += f"，上次 {item['last_done_at']}"
            if item.get("note"):
                detail += f"（{item['note']}）"
            lines.append(detail)
    else:
        lines.append("- 暂未设置复查计划")
    lines.append("")

    lines.append("## 近期就诊")
    if visit_records:
        for item in visit_records:
            detail = (
                f"- {item.get('visit_date') or ''} "
                f"{item.get('diagnosis') or '就诊'}"
            )
            extras = [
                item.get("department") or "",
                item.get("doctor") or "",
                item.get("facility") or "",
            ]
            extras = [part for part in extras if part]
            if extras:
                detail += f"（{' · '.join(extras)}）"
            if item.get("advice"):
                detail += f"；医嘱：{item['advice']}"
            if item.get("prescription"):
                detail += f"；处方：{item['prescription']}"
            if item.get("next_followup_date"):
                detail += f"；下次复诊 {item['next_followup_date']}"
            if item.get("note"):
                detail += f"（{item['note']}）"
            lines.append(detail)
    else:
        lines.append("- 暂未记录就诊记录")
    lines.append("")

    lines.append("## 指标目标")
    if target_map:
        for metric, target in sorted(target_map.items()):
            label, unit, _ = METRIC_TYPES.get(metric, (metric, "", (0, 0)))
            unit = f" {unit}" if unit else ""
            if metric == "bp" and target.get("value2") is not None:
                text = f"≤ {target['value1']:g}/{target['value2']:g}{unit}"
            elif metric in LOWER_BOUND_TARGET_METRICS:
                text = f"≥ {target['value1']:g}{unit}"
            else:
                text = f"≤ {target['value1']:g}{unit}"
            lines.append(f"- {label}：{text}")
    else:
        lines.append("- 暂未设置指标目标")
    lines.append("")

    lines.append("## 最近指标")
    # 步数/饮水按自然日累计判定：单条记录只是当日的一部分
    dossier_daily_totals: Dict[tuple, float] = {}
    # 每个 (档案, 指标) 的当日合计必须来自该指标最新记录自己的日期：
    # 不能把其他指标/其他日期返回的合计 map 全量覆盖进来
    latest_daily_items: Dict[tuple, Dict[str, Any]] = {}
    for item in latest_metrics or []:
        metric = str(item.get("metric") or "")
        if metric not in DAILY_ACCUMULATING_METRICS:
            continue
        day_key = str(item.get("measured_at") or "")[:10]
        if not day_key:
            continue
        total_key = (item.get("profile") or "", metric)
        current = latest_daily_items.get(total_key)
        if current is None or str(item.get("measured_at") or "") > str(
            current.get("measured_at") or ""
        ):
            latest_daily_items[total_key] = item
    for total_key, item in latest_daily_items.items():
        day_key = str(item.get("measured_at") or "")[:10]
        day_totals = await asyncio.to_thread(
            store.metric_daily_totals, day_key
        )
        value = day_totals.get(total_key)
        if value is not None:
            dossier_daily_totals[total_key] = value["total"]
    if latest_metrics:
        for item in sorted(
            latest_metrics,
            key=lambda row: str(row.get("measured_at") or ""),
            reverse=True,
        ):
            metric = item["metric"]
            label, default_unit, _ = METRIC_TYPES.get(
                metric, (metric, "", (0, 0))
            )
            unit = item.get("unit") or default_unit
            value = f"{float(item['value1']):g}"
            if item.get("value2") is not None:
                value += f"/{float(item['value2']):g}"
            target = target_map.get(metric)
            details = [str(item.get("measured_at") or "").replace("T", " ")[:16]]
            context_label = metric_context_label(
                metric, item.get("context")
            )
            if context_label:
                details.append(context_label)
            day_total = dossier_daily_totals.get(
                (item.get("profile") or "", metric)
            )
            over_target = False
            if target is not None:
                if metric in DAILY_ACCUMULATING_METRICS:
                    if day_total is not None:
                        over_target = (
                            day_total < float(target["value1"])
                        )
                else:
                    over_target = metric_over_target(
                        metric, item["value1"], item.get("value2"), target
                    )
            if over_target:
                details.append(
                    "低于目标"
                    if metric in LOWER_BOUND_TARGET_METRICS
                    else "超标"
                )
            if (
                metric in DAILY_ACCUMULATING_METRICS
                and day_total is not None
            ):
                details.append(f"当日累计 {day_total:g}{unit}")
            from memory.session_store import critical_metric_alerts

            if critical_metric_alerts(
                metric, item["value1"], item.get("value2")
            ):
                details.append("危急值")
            details = [part for part in details if part]
            suffix = f"（{'，'.join(details)}）" if details else ""
            lines.append(f"- {label}：{value} {unit}{suffix}")
    else:
        lines.append("- 暂无健康指标记录")
    lines.append("")

    lines.append("## 最近化验")
    if lab_results:
        if len(lab_results) >= 300:
            lines.append(
                f"- 化验记录较多，仅显示近 {days} 天内最近 300 条"
            )
        for item in lab_results:
            value = f"{float(item.get('value') or 0):g}"
            unit = str(item.get("unit") or "")
            if unit:
                value += f" {unit}"
            suffix = ""
            if item.get("abnormal_low"):
                suffix = "（偏低）"
            elif item.get("abnormal_high"):
                suffix = "（偏高）"
            if item.get("critical"):
                alert = (item.get("critical_alerts") or [{}])[0]
                suffix += "（危急值）"
                if alert.get("stale"):
                    suffix += "（结果较旧）"
            ref_text = str(item.get("ref_text") or "")
            details = [
                str(item.get("tested_at") or "").replace("T", " ")[:16],
            ]
            if ref_text:
                details.append(f"参考 {ref_text}")
            if item.get("lab_name"):
                details.append(str(item["lab_name"]))
            detail = f"- {item.get('item') or '化验'}：{value}{suffix}"
            detail += f"（{'，'.join(part for part in details if part)}）"
            if item.get("note"):
                detail += f"（{item['note']}）"
            lines.append(detail)
    else:
        lines.append("- 暂未记录化验结果")
    lines.append("")

    lines.append(f"## 近 {days} 天症状")
    if symptoms:
        for item in symptoms:
            note = f"（{item['note']}）" if item.get("note") else ""
            lines.append(
                f"- {str(item.get('recorded_at') or '').replace('T', ' ')[:16]} "
                f"{item.get('symptom', '')} "
                f"{int(item.get('severity') or 0)}/10{note}"
            )
    else:
        lines.append("- 暂无症状记录")
    lines.append("")

    lines.append("## 用药清单")
    if medications:
        for item in medications:
            status = "在用" if item.get("active") else "停用"
            detail = f"- {item.get('name') or ''}"
            if item.get("dose"):
                detail += f" {item['dose']}"
            if item.get("frequency"):
                detail += f"，{item['frequency']}"
            detail += f"（{status}"
            if item.get("active"):
                detail += (
                    f"；今日 {int(item.get('today_count') or 0)} 次，"
                    f"近 7 天 {int(item.get('week_count') or 0)} 次"
                )
                if int(item.get("skipped_range") or 0):
                    detail += (
                        f"，未服 {int(item['skipped_range'])} 次"
                    )
                expected = item.get("expected_week_doses")
                skip_rate = bool(
                    str(
                        item.get("started_at")
                        or item.get("created_at") or ""
                    )[:10]
                    == datetime.now().strftime("%Y-%m-%d")
                    and not str(item.get("resumed_at") or "")
                )
                if expected and not skip_rate:
                    # 当天新开药未打卡不算漏服：与家庭总览/健康提示
                    # 同口径（第一百二十四轮 [10]）
                    rate = adherence_rate(item.get("week_count"), expected)
                    detail += f"，依从率 {rate}%"
            if item.get("stock") is not None:
                unit = item.get("stock_unit") or ""
                detail += f"；库存 {item['stock']:g}{unit}"
                if item.get("out_of_stock"):
                    detail += "（缺货）"
                elif item.get("low_stock"):
                    detail += "（偏低）"
            if item.get("expiry_date"):
                detail += f"；有效期 {item['expiry_date']}"
                if item.get("expired"):
                    detail += "（已过期）"
                elif item.get("expiring_soon"):
                    detail += "（即将过期）"
            if item.get("started_at"):
                detail += f"；开始 {item['started_at']}"
            if item.get("stopped_at"):
                detail += f"；停药 {item['stopped_at']}"
                if item.get("stop_reason"):
                    detail += f"（{item['stop_reason']}）"
            detail += "）"
            lines.append(detail)
    else:
        lines.append("- 暂无用药记录")
    lines.append("")

    lines.append("## 疫苗接种")
    if vaccinations:
        for item in vaccinations:
            detail = (
                f"- {str(item.get('vaccinated_at') or '')[:10]} "
                f"{item.get('vaccine_name') or '疫苗'} "
                f"第{int(item.get('dose_number') or 1)}剂"
            )
            if item.get("next_due"):
                detail += f"，下一剂 {item['next_due']}"
            if item.get("note"):
                detail += f"（{item['note']}）"
            lines.append(detail)
    else:
        lines.append("- 暂无疫苗接种记录")
    lines.append("")

    lines.append("## 就诊预约")
    if appointments:
        status_labels = {
            "upcoming": "待就诊",
            "completed": "已完成",
            "cancelled": "已取消",
        }
        for item in appointments:
            detail = (
                f"- {str(item.get('scheduled_at') or '').replace('T', ' ')[:16]} "
                f"{item.get('title') or '就诊'}"
                f"（{status_labels.get(item.get('status') or '', '')}"
            )
            extras = [
                item.get("department") or "",
                item.get("doctor") or "",
                item.get("location") or "",
            ]
            extras = [part for part in extras if part]
            if extras:
                detail += "，" + " · ".join(extras)
            detail += "）"
            if item.get("note"):
                detail += f"（{item['note']}）"
            lines.append(detail)
    else:
        lines.append("- 暂无就诊预约")
    lines.append("")

    lines.append("## 待办提醒")
    today = now.strftime("%Y-%m-%d")
    if reminders:
        for item in reminders:
            due = str(item.get("due_at") or "")
            overdue = "（已逾期）" if due[:10] < today else ""
            lines.append(
                f"- {due} {item.get('title') or '随访提醒'}{overdue}"
            )
    else:
        lines.append("- 暂无待办提醒")
    lines.append("")

    lines.append("## 就医资料")
    if attachments:
        for item in attachments[:100]:
            linked = "已关联" if item.get("ref_id") else "未关联"
            note = str(item.get("note") or "").strip()
            note_text = f"，{note}" if note else ""
            lines.append(
                f"- {str(item.get('created_at') or '')[:10]} "
                f"{item.get('original_name') or '附件'}"
                f"（{item.get('kind_label') or '其他'}，{linked}{note_text}）"
            )
        if len(attachments) > 100:
            lines.append(
                f"- 另有 {len(attachments) - 100} 份附件未列出，"
                "请在「就医资料」中查看。"
            )
    else:
        lines.append("- 暂无就医资料")
    lines.append("")

    lines.append(f"## 近 {days} 天会诊")
    visible_sessions = [
        item for item in sessions
        if int(item.get("message_count") or 0) > 0
    ]
    if visible_sessions:
        for item in visible_sessions:
            risk = parse_risk_level(item.get("risk_text") or item.get("last_answer"))
            risk_text = (
                f"（{RISK_LEVEL_LABELS[risk]}）" if risk else ""
            )
            lines.append(
                f"- {str(item.get('created_at') or '').replace('T', ' ')[:16]} "
                f"{str(item.get('title') or '').strip() or '会诊记录'}"
                f"{risk_text}"
            )
    else:
        lines.append("- 暂无会诊记录")
    lines.append("")
    lines.append("---")
    lines.append(
        "本档案由 MediX 生成，仅供个人健康记录参考，不构成医疗建议。"
    )

    content = "\n".join(_markdown_safe_line(line) for line in lines) + "\n"
    await record_audit(
        "health.export.dossier", detail=f"days={days}"
    )
    filename = f"medix-dossier-{now.strftime('%Y%m%d')}.md"
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/health/dossier-family.md")
async def export_family_dossier(days: int = 30):
    """导出所有患者档案的健康档案 Markdown（含未指定档案的记录）。"""
    from memory import get_session_store

    store = get_session_store()
    names = await asyncio.to_thread(store.list_used_profile_names)
    unassigned = await asyncio.to_thread(
        store.has_unassigned_records, days
    )
    if not names and not unassigned:
        raise HTTPException(status_code=400, detail="暂无患者档案")
    parts = []
    if unassigned:
        response = await export_health_dossier(
            profile="", days=days, allow_unassigned=True
        )
        parts.append(response.body.decode("utf-8").rstrip() + "\n")
    for name in names:
        response = await export_health_dossier(profile=name, days=days)
        parts.append(response.body.decode("utf-8").rstrip() + "\n")
    content = "\n".join(parts)
    filename = f"medix-family-dossier-{datetime.now().strftime('%Y%m%d')}.md"
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/reminders")
async def list_reminders(
    include_done: bool = False, profile: Optional[str] = None
):
    """随访提醒列表，默认只返回未完成的，可按档案筛选。"""
    from memory import get_session_store

    reminders = await asyncio.to_thread(
        get_session_store().list_reminders, include_done, profile
    )
    return {"reminders": reminders}


@app.get("/api/reminders/stats")
async def reminder_stats(profile: Optional[str] = None, days: int = 30):
    """近 N 天到期提醒的完成情况统计。"""
    from memory import get_session_store

    days = max(1, min(int(days or 30), 365))
    now = datetime.now()
    end = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    store = get_session_store()
    reminders = await asyncio.to_thread(store.list_reminders, True, None)
    if profile is not None:
        profile_key = _normalized_profile_key(profile)
        reminders = [
            item for item in reminders
            if (item.get("profile") or "") == profile_key
        ]
    due = [
        item for item in reminders
        if start <= str(item.get("due_at") or "")[:10] <= end
    ]
    done_total = sum(1 for item in due if item.get("done"))
    pending_total = len(due) - done_total
    overdue_total = sum(
        1 for item in due
        if not item.get("done")
        and str(item.get("due_at") or "")[:10] < end
    )
    completion_rate = (
        round(done_total / len(due) * 100 + 1e-9) if due else None
    )
    return {
        "days": days,
        "start": start,
        "end": end,
        "due_total": len(due),
        "done_total": done_total,
        "pending_total": pending_total,
        "overdue_total": overdue_total,
        "completion_rate": completion_rate,
    }


@app.post("/api/reminders")
async def add_reminder(request: ReminderRequest):
    """新增随访提醒。"""
    from memory import get_session_store

    try:
        reminder = await asyncio.to_thread(
            get_session_store().add_reminder,
            request.title,
            request.due_at,
            request.note,
            request.session_id,
            request.profile,
            request.advance_days,
            request.repeat_days,
            request.repeat_until,
            request.medication_id,
            request.vaccination_id,
            request.appointment_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await record_audit(
        "reminder.create", reminder_audit_target(reminder), reminder["due_at"]
    )
    return {"ok": True, "reminder": reminder}


@app.get("/api/reminders/export.csv")
async def export_reminders_csv(
    profile: Optional[str] = None,
    include_done: bool = True,
    q: Optional[str] = None,
    overdue: bool = False,
    date: Optional[str] = None,
):
    """导出随访提醒 CSV（带 BOM），支持档案、完成状态、关键字、逾期与日期筛选。"""
    import csv
    import io

    from memory import get_session_store

    store = get_session_store()
    items = await asyncio.to_thread(
        store.list_reminders, include_done, profile
    )
    query = str(q or "").strip().lower()
    if query:
        items = [
            item for item in items
            if query in " ".join(
                str(item.get(key) or "")
                for key in ("title", "note", "profile")
            ).lower()
        ]
    if overdue:
        today = datetime.now().strftime("%Y-%m-%d")
        items = [
            item for item in items
            if not item.get("done")
            and str(item.get("due_at") or "")[:10] < today
        ]
    day = str(date or "").strip()[:10]
    if day:
        items = [
            item for item in items
            if str(item.get("due_at") or "")[:10] == day
        ]
    medications = await asyncio.to_thread(
        store.list_medications, None, False, 100000
    )
    # 第182轮 [16]：关联药物名只在药物与提醒同档案时回填，避免旧数据
    # 里提醒仍挂旧档案而把另一位成员的药名导出到本成员 CSV
    medication_info = {
        int(item["id"]): (
            str(item.get("profile") or ""), item.get("name", "")
        )
        for item in medications
    }
    rows = [[
        "到期日", "内容", "档案", "状态", "提前天数", "重复天数",
        "重复截止", "重复来源ID", "备注", "关联药物ID", "关联药物",
        "关联疫苗ID", "关联预约ID", "关联会话ID", "ID",
    ]]
    for item in items:
        medication_id = int(item.get("medication_id") or 0)
        med_entry = medication_info.get(medication_id)
        medication_name = ""
        if med_entry is not None:
            med_profile, med_name = med_entry
            reminder_profile = str(item.get("profile") or "")
            # 第182轮复核 [9]：空串是「未指定档案」的合法值，必须严格
            # 相等才回填药名，不能让单侧为空充当通配泄露另一位成员药名
            if med_profile.strip() == reminder_profile.strip():
                medication_name = med_name
        rows.append([
            item.get("due_at", ""),
            csv_safe_cell(item.get("title", "")),
            csv_safe_cell(item.get("profile", "")),
            "已完成" if item.get("done") else "待完成",
            int(item.get("advance_days") or 0),
            int(item.get("repeat_days") or 0),
            item.get("repeat_until", "") or "",
            int(item.get("repeats_from") or 0) or "",
            csv_safe_cell(item.get("note", "")),
            medication_id or "",
            csv_safe_cell(medication_name),
            int(item.get("vaccination_id") or 0) or "",
            int(item.get("appointment_id") or 0) or "",
            csv_safe_cell(item.get("session_id", "")),
            int(item.get("id") or 0) or "",
        ])

    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerows(rows)
    content = "﻿" + buffer.getvalue()
    filename = f"medix-reminders-{datetime.now().strftime('%Y%m%d')}.csv"

    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/reminders/export.ics")
async def export_reminders_ics(
    profile: Optional[str] = None,
    include_done: bool = False,
):
    """导出随访提醒为 iCalendar（.ics），可导入手机/桌面日历。"""
    from datetime import timedelta, time, timezone

    from memory import get_session_store

    items = await asyncio.to_thread(
        get_session_store().list_reminders, include_done, profile
    )

    def parse_repeat_until(value: Any) -> Optional[datetime]:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            # 与 complete_reminder_with_repeat 一致：解析完整值并转成本地
            # naive 时间；截断到 19 位会丢掉 Z/时区偏移
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone().replace(tzinfo=None)
            if len(text) == 10:
                parsed = datetime.combine(parsed.date(), time(23, 59, 59))
            return parsed
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    def escape_ics(value: str) -> str:
        text = str(value or "")
        return (
            text.replace("\\", "\\\\")
            .replace(";", "\\;")
            .replace(",", "\\,")
            .replace("\r\n", "\\n")
            .replace("\n", "\\n")
        )

    def fold_line(line: str) -> str:
        """按 RFC 5545 将超过 75 字节的行折行（不拆分 UTF-8 字符）。"""
        if len(line.encode("utf-8")) <= 75:
            return line
        parts = []
        current = []
        current_len = 0
        for char in line:
            char_len = len(char.encode("utf-8"))
            if current_len + char_len > 75:
                parts.append("".join(current))
                current = [" "]
                current_len = 1
            current.append(char)
            current_len += char_len
        if current:
            parts.append("".join(current))
        return "\r\n".join(parts)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MediX//Reminders//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    for item in items:
        due_text = str(item.get("due_at") or "").strip()
        try:
            start = datetime.fromisoformat(due_text[:19])
        except ValueError:
            continue
        timed = "T" in due_text[:19]
        if timed:
            try:
                end = start + timedelta(minutes=30)
            except OverflowError:
                end = start
            start_line = f"DTSTART:{start.strftime('%Y%m%dT%H%M%S')}"
            end_line = f"DTEND:{end.strftime('%Y%m%dT%H%M%S')}"
        else:
            try:
                end = start + timedelta(days=1)
            except OverflowError:
                end = start
            start_line = f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}"
            end_line = f"DTEND;VALUE=DATE:{end.strftime('%Y%m%d')}"
        description = item.get("note") or ""
        if item.get("profile"):
            description = f"档案：{item['profile']}。{description}".strip()
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:medix-reminder-{item['id']}@medix.local",
            f"DTSTAMP:{stamp}",
            start_line,
            end_line,
            f"SUMMARY:{escape_ics(item.get('title') or '随访提醒')}",
            f"DESCRIPTION:{escape_ics(description)}",
            # RFC 5545 的 VEVENT STATUS 只允许 TENTATIVE/CONFIRMED/CANCELLED
            "STATUS:CONFIRMED",
        ])
        if item.get("done"):
            # 已完成的提醒用透明事件表示，避免日历客户端解析失败
            lines.append("TRANSP:TRANSPARENT")
        repeat_days = int(item.get("repeat_days") or 0)
        if repeat_days > 0 and not item.get("done"):
            until_text = str(item.get("repeat_until") or "").strip()
            until_dt = parse_repeat_until(until_text)
            next_start = start + timedelta(days=repeat_days)
            # 第一次顺延已晚于截止时间时不应导出 RRULE，避免日历里出现
            # 应用自身不会创建的幽灵日程
            if until_dt is None or next_start <= until_dt:
                rule = f"RRULE:FREQ=DAILY;INTERVAL={repeat_days}"
                if until_text:
                    if timed and "T" in until_text[:19] and until_dt is not None:
                        rule += f";UNTIL={until_dt.strftime('%Y%m%dT%H%M%S')}"
                    else:
                        until_date = until_text[:10].replace("-", "")
                        rule += (
                            f";UNTIL={until_date}T235959"
                            if timed else f";UNTIL={until_date}"
                        )
                lines.append(rule)
        advance = int(item.get("advance_days") or 0)
        if advance > 0 and not item.get("done"):
            lines.extend([
                "BEGIN:VALARM",
                f"TRIGGER:-P{advance}D",
                "ACTION:DISPLAY",
                "DESCRIPTION:随访提醒",
                "END:VALARM",
            ])
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")

    content = "\r\n".join(fold_line(line) for line in lines) + "\r\n"
    filename = f"medix-reminders-{datetime.now().strftime('%Y%m%d')}.ics"

    return Response(
        content=content,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/reminders/import")
async def import_reminders_csv(request: Request, file: UploadFile = File(...)):
    """从导出的 CSV 格式导入随访提醒，重复提醒自动跳过。"""
    import csv
    import io

    from memory import get_session_store

    if _request_content_length(request) > 5 * 1024 * 1024 + 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="CSV 文件为空")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="CSV 文件超过 5 MB")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV 编码无法识别")

    reader = csv.DictReader(io.StringIO(text))
    try:
        fieldnames = reader.fieldnames
    except csv.Error as e:
        logger.warning(f"CSV 表头解析失败: {e}")
        raise HTTPException(
            status_code=400, detail="CSV 格式错误，请检查表头。"
        )
    if not fieldnames:
        raise HTTPException(status_code=400, detail="CSV 缺少表头")

    field_alias = {
        "到期日": "due_at",
        "日期": "due_at",
        "提醒日期": "due_at",
        "内容": "title",
        "提醒内容": "title",
        "标题": "title",
        "档案": "profile",
        "患者档案": "profile",
        "状态": "done",
        "提前天数": "advance_days",
        "重复天数": "repeat_days",
        "重复截止": "repeat_until",
        "重复来源ID": "repeats_from",
        "备注": "note",
        "关联药物ID": "medication_id",
        "关联药物": "medication_name",
        "关联疫苗ID": "vaccination_id",
        "关联预约ID": "appointment_id",
        "关联会话ID": "session_id",
        "ID": "id",
    }

    try:
        csv_rows = list(reader)
    except csv.Error as e:
        logger.warning(f"提醒 CSV 解析失败: {e}")
        raise HTTPException(status_code=400, detail="CSV 格式错误，请检查文件内容。")

    records = []
    invalid = 0
    for row in csv_rows:
        mapped = {}
        for key, value in row.items():
            if not key:
                continue
            name = key.strip()
            mapped[field_alias.get(name, name)] = csv_restore_cell(value).strip()

        title = mapped.get("title", "")
        due_at = mapped.get("due_at", "")
        if not title or not due_at:
            invalid += 1
            continue

        status = mapped.get("done", "")
        try:
            advance_days = max(
                0, min(int(mapped.get("advance_days") or 0), 30)
            )
        except (TypeError, ValueError):
            advance_days = 0
        try:
            repeat_days = max(
                0, min(int(mapped.get("repeat_days") or 0), 365)
            )
        except (TypeError, ValueError):
            repeat_days = 0
        try:
            repeats_from = max(0, int(mapped.get("repeats_from") or 0))
        except (TypeError, ValueError):
            repeats_from = 0
        try:
            medication_id = max(0, int(mapped.get("medication_id") or 0))
        except (TypeError, ValueError):
            medication_id = 0
        try:
            vaccination_id = max(
                0, int(mapped.get("vaccination_id") or 0)
            )
        except (TypeError, ValueError):
            vaccination_id = 0
        try:
            appointment_id = max(
                0, int(mapped.get("appointment_id") or 0)
            )
        except (TypeError, ValueError):
            appointment_id = 0
        try:
            reminder_id = max(0, int(mapped.get("id") or 0))
        except (TypeError, ValueError):
            reminder_id = 0
        records.append({
            "id": reminder_id,
            "title": title,
            "due_at": due_at,
            "session_id": mapped.get("session_id", ""),
            "profile": mapped.get("profile", ""),
            "note": mapped.get("note", ""),
            "advance_days": advance_days,
            "repeat_days": repeat_days,
            "repeat_until": mapped.get("repeat_until", ""),
            "repeats_from": repeats_from,
            "medication_id": medication_id,
            "medication_name": mapped.get("medication_name", ""),
            "vaccination_id": vaccination_id,
            "appointment_id": appointment_id,
            "done": status in ("已完成", "完成", "done", "1", "true", "True"),
        })

    if not records:
        raise HTTPException(
            status_code=400,
            detail=f"没有可导入的提醒（无效 {invalid} 行）",
        )

    try:
        result = await asyncio.to_thread(
            _import_data_locked, get_session_store(), {"reminders": records}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    imported = int(result.get("reminders", 0))
    store_invalid = int(result.get("invalid", 0))
    invalid += store_invalid
    await record_audit(
        "reminder.import",
        detail=f"imported={imported} invalid={invalid}",
    )
    return {
        "ok": True,
        "imported": imported,
        "skipped": max(0, len(records) - imported - store_invalid),
        "invalid": invalid,
    }


@app.post("/api/reminders/{reminder_id}/complete")
async def complete_reminder(reminder_id: SafeIntPath):
    """把随访提醒标记为已完成。"""
    from memory import get_session_store

    store = get_session_store()
    reminder = await asyncio.to_thread(store.get_reminder, reminder_id)
    if reminder is None:
        raise HTTPException(status_code=404, detail="提醒不存在")
    result = await asyncio.to_thread(
        _with_visit_followup_lock,
        store.complete_reminder_with_repeat,
        reminder_id,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="提醒不存在")
    await record_audit("reminder.complete", reminder_audit_target(reminder))
    return {"ok": True, "id": reminder_id, "next": result.get("next")}


@app.post("/api/reminders/{reminder_id}/reopen")
async def reopen_reminder(reminder_id: SafeIntPath):
    """把已完成的随访提醒恢复为待完成。"""
    from memory import get_session_store

    store = get_session_store()
    reminder = await asyncio.to_thread(store.get_reminder, reminder_id)
    if reminder is None:
        raise HTTPException(status_code=404, detail="提醒不存在")
    ok = await asyncio.to_thread(
        _with_visit_followup_lock, store.reopen_reminder, reminder_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="提醒不存在")
    await record_audit("reminder.reopen", reminder_audit_target(reminder))
    return {"ok": True, "id": reminder_id}


@app.patch("/api/reminders/{reminder_id}")
async def update_reminder(reminder_id: SafeIntPath, request: ReminderUpdateRequest):
    """修改随访提醒的内容、日期或备注。"""
    from memory import get_session_store

    if (
        request.title is None
        and request.due_at is None
        and request.note is None
        and request.advance_days is None
        and request.profile is None
        and request.repeat_days is None
        and request.repeat_until is None
    ):
        raise HTTPException(status_code=400, detail="没有需要修改的字段")
    try:
        reminder = await asyncio.to_thread(
            _with_visit_followup_lock,
            get_session_store().update_reminder,
            reminder_id,
            request.title,
            request.due_at,
            request.note,
            request.advance_days,
            request.profile,
            request.repeat_days,
            request.repeat_until,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if reminder is None:
        raise HTTPException(status_code=404, detail="提醒不存在")
    await record_audit("reminder.update", reminder_audit_target(reminder))
    return {"ok": True, "reminder": reminder}


@app.post("/api/reminders/{reminder_id}/snooze")
async def snooze_reminder(reminder_id: SafeIntPath, days: int = 7):
    """把随访提醒推迟若干天（默认 7 天）。"""
    from memory import get_session_store

    days = max(1, min(int(days or 7), 365))
    reminder = await asyncio.to_thread(
        _with_visit_followup_lock,
        get_session_store().snooze_reminder, reminder_id, days,
    )
    if reminder is None:
        raise HTTPException(
            status_code=404, detail="提醒不存在或已完成，无法推迟"
        )
    await record_audit(
        "reminder.snooze", reminder_audit_target(reminder), f"days={days}"
    )
    return {"ok": True, "reminder": reminder}


@app.delete("/api/reminders/{reminder_id}")
async def delete_reminder(reminder_id: SafeIntPath):
    """删除随访提醒。"""
    from memory import get_session_store

    store = get_session_store()
    reminder = await asyncio.to_thread(store.get_reminder, reminder_id)
    if reminder is None:
        raise HTTPException(status_code=404, detail="提醒不存在")
    ok = await asyncio.to_thread(
        _with_visit_followup_lock, store.delete_reminder, reminder_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="提醒不存在")
    await asyncio.to_thread(
        store.redact_audit_targets,
        [
            "reminder.create", "reminder.update", "reminder.complete",
            "reminder.reopen", "reminder.snooze", "reminder.delete",
        ],
        f"{reminder['id']}·",
        str(reminder["id"]),
    )
    await record_audit("reminder.delete", reminder_audit_target(reminder))
    return {"ok": True, "id": reminder_id}


@app.post("/api/reminders/bulk_delete")
async def bulk_delete_reminders(request: BulkIdsRequest):
    """批量删除提醒；一次事务与 checkpoint，供「清理已完成」使用。"""
    from memory import get_session_store

    # 只删除服务端当前仍为已完成的提醒：前端缓存可能过期，其它
    # 标签页/设备期间恢复（reopen）的提醒不能被「清理已完成」误删
    store = get_session_store()
    deleted_ids = await asyncio.to_thread(
        _with_visit_followup_lock,
        store.delete_reminders_bulk_with_ids, request.ids, True,
    )
    for reminder_id in deleted_ids:
        await asyncio.to_thread(
            store.redact_audit_targets,
            [
                "reminder.create", "reminder.update", "reminder.complete",
                "reminder.reopen", "reminder.snooze", "reminder.delete",
            ],
            f"{reminder_id}·",
            str(reminder_id),
        )
    await record_audit("reminder.bulk_delete", str(len(deleted_ids)))
    return {"ok": True, "deleted": len(deleted_ids)}


@app.post("/api/tools/bmi")
async def tool_bmi(request: BmiRequest):
    """BMI 计算（中国成人分类）。"""
    from core.clinical_tools import calculate_bmi

    return {
        "ok": True,
        **calculate_bmi(request.height_cm, request.weight_kg),
    }


@app.post("/api/tools/egfr")
async def tool_egfr(request: EgfrRequest):
    """CKD-EPI 2021 估算肾小球滤过率。"""
    from core.clinical_tools import calculate_egfr

    return {
        "ok": True,
        **calculate_egfr(
            request.age,
            request.sex,
            request.creatinine,
            unit=request.unit,
        ),
    }


@app.post("/api/tools/chads-vasc")
async def tool_chads_vasc(request: ChadsVascRequest):
    """CHA₂DS₂-VASc 房颤卒中风险评分。"""
    from core.clinical_tools import calculate_chads_vasc

    return {
        "ok": True,
        **calculate_chads_vasc(
            request.age,
            request.sex,
            chf=request.chf,
            hypertension=request.hypertension,
            diabetes=request.diabetes,
            stroke_tia=request.stroke_tia,
            vascular_disease=request.vascular_disease,
        ),
    }


@app.post("/api/tools/curb65")
async def tool_curb65(request: Curb65Request):
    """CURB-65 社区获得性肺炎严重程度评分。"""
    from core.clinical_tools import calculate_curb65

    return {
        "ok": True,
        **calculate_curb65(
            request.age,
            request.confusion,
            request.urea,
            request.respiratory_rate,
            request.systolic_bp,
            request.diastolic_bp,
        ),
    }


@app.post("/api/tools/child-pugh")
async def tool_child_pugh(request: ChildPughRequest):
    """Child-Pugh 肝硬化严重程度评分。"""
    from core.clinical_tools import calculate_child_pugh

    try:
        result = calculate_child_pugh(
            request.bilirubin,
            request.albumin,
            request.inr,
            request.ascites,
            request.encephalopathy,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/phq9")
async def tool_phq9(request: Phq9Request):
    """PHQ-9 抑郁筛查评分；第 9 题阳性时标记 urgent。"""
    from core.clinical_tools import calculate_phq9

    try:
        result = calculate_phq9(request.answers)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/cat")
async def tool_cat(request: CatRequest):
    """CAT 慢阻肺评估测试评分。"""
    from core.clinical_tools import calculate_cat

    try:
        result = calculate_cat(request.answers)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/ess")
async def tool_ess(request: EssRequest):
    """Epworth 嗜睡量表评分。"""
    from core.clinical_tools import calculate_ess

    try:
        result = calculate_ess(request.answers)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/mmrc")
async def tool_mmrc(request: MmrcRequest):
    """mMRC 呼吸困难量表分级。"""
    from core.clinical_tools import calculate_mmrc

    try:
        result = calculate_mmrc(request.grade)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/audit-c")
async def tool_audit_c(request: AuditCRequest):
    """AUDIT-C 酒精使用筛查评分。"""
    from core.clinical_tools import calculate_audit_c

    try:
        result = calculate_audit_c(
            request.q1, request.q2, request.q3, request.sex
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/gad7")
async def tool_gad7(request: Gad7Request):
    """GAD-7 焦虑筛查评分。"""
    from core.clinical_tools import calculate_gad7

    try:
        result = calculate_gad7(request.answers)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/has-bled")
async def tool_has_bled(request: HasBledRequest):
    """HAS-BLED 房颤抗凝出血风险评分。"""
    from core.clinical_tools import calculate_has_bled

    return {
        "ok": True,
        **calculate_has_bled(
            request.age,
            hypertension=request.hypertension,
            abnormal_renal=request.abnormal_renal,
            abnormal_liver=request.abnormal_liver,
            stroke_history=request.stroke_history,
            bleeding_history=request.bleeding_history,
            labile_inr=request.labile_inr,
            drugs=request.drugs,
            alcohol=request.alcohol,
        ),
    }


@app.post("/api/tools/gcs")
async def tool_gcs(request: GcsRequest):
    """GCS 格拉斯哥昏迷评分。"""
    from core.clinical_tools import calculate_gcs

    try:
        result = calculate_gcs(
            request.eye, request.verbal, request.motor
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/wells-dvt")
async def tool_wells_dvt(request: WellsDvtRequest):
    """Wells 评分（DVT 概率分层）。"""
    from core.clinical_tools import calculate_wells_dvt

    return {
        "ok": True,
        **calculate_wells_dvt(
            active_cancer=request.active_cancer,
            paralysis_or_immobilization=request.paralysis_or_immobilization,
            bedridden_or_surgery=request.bedridden_or_surgery,
            deep_vein_tenderness=request.deep_vein_tenderness,
            entire_leg_swelling=request.entire_leg_swelling,
            calf_swelling=request.calf_swelling,
            pitting_edema=request.pitting_edema,
            collateral_veins=request.collateral_veins,
            previous_dvt=request.previous_dvt,
            alternative_diagnosis=request.alternative_diagnosis,
        ),
    }


@app.post("/api/tools/wells-pe")
async def tool_wells_pe(request: WellsPeRequest):
    """Wells 评分（PE 概率分层）。"""
    from core.clinical_tools import calculate_wells_pe

    return {
        "ok": True,
        **calculate_wells_pe(
            clinical_signs_dvt=request.clinical_signs_dvt,
            pe_more_likely=request.pe_more_likely,
            heart_rate_gt_100=request.heart_rate_gt_100,
            immobilization_or_surgery=request.immobilization_or_surgery,
            previous_dvt_pe=request.previous_dvt_pe,
            hemoptysis=request.hemoptysis,
            malignancy=request.malignancy,
        ),
    }


@app.post("/api/tools/interactions")
async def tool_interactions(request: InteractionsRequest):
    """药物相互作用检查（确定性规则，仅提示常见明确风险）。"""
    from core.medication_safety import check_medication_safety

    drugs = "、".join(
        part.strip()
        for part in re.split(r"[\n,，、;；]+", request.drugs)
        if part.strip()
    )
    if not drugs:
        raise HTTPException(status_code=400, detail="请至少填写一种药物")
    if len(drugs) > 500:
        raise HTTPException(
            status_code=400, detail="药物列表过长，请控制在 500 字以内"
        )

    result = check_medication_safety(
        "", {"medications": drugs, "allergies": request.allergies}
    )
    return {
        "ok": True,
        "drugs": drugs,
        "level": result.get("level", "none"),
        "alerts": result.get("alerts", []),
    }


@app.post("/api/tools/qsofa")
async def tool_qsofa(request: QsofaRequest):
    """qSOFA 脓毒症风险筛查。"""
    from core.clinical_tools import calculate_qsofa

    return {
        "ok": True,
        **calculate_qsofa(
            request.respiratory_rate,
            request.systolic_bp,
            request.altered_mentation,
        ),
    }


@app.post("/api/tools/fib-4")
async def tool_fib4(request: Fib4Request):
    """FIB-4 肝纤维化指数。"""
    from core.clinical_tools import calculate_fib4

    return {
        "ok": True,
        **calculate_fib4(
            request.age,
            request.ast,
            request.alt,
            request.platelets,
        ),
    }


@app.post("/api/tools/meld")
async def tool_meld(request: MeldRequest):
    """经典 MELD 终末期肝病评分。"""
    from core.clinical_tools import calculate_meld

    return {
        "ok": True,
        **calculate_meld(
            request.bilirubin,
            request.inr,
            request.creatinine,
            request.dialysis,
        ),
    }


@app.post("/api/tools/apri")
async def tool_apri(request: ApriRequest):
    """APRI 肝纤维化指数。"""
    from core.clinical_tools import calculate_apri

    try:
        result = calculate_apri(
            request.ast, request.platelets, request.ast_uln
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/eag")
async def tool_eag(request: EagRequest):
    """由 HbA1c 估算平均血糖（eAG）。"""
    from core.clinical_tools import calculate_eag

    try:
        result = calculate_eag(request.hba1c)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/tools/stop-bang")
async def tool_stop_bang(request: StopBangRequest):
    """STOP-BANG 阻塞性睡眠呼吸暂停筛查。"""
    from core.clinical_tools import calculate_stop_bang

    return {
        "ok": True,
        **calculate_stop_bang(
            request.snoring,
            request.tired,
            request.observed_apnea,
            request.hypertension,
            request.bmi_gt_35,
            request.age_gt_50,
            request.neck_gt_40cm,
            request.male,
        ),
    }


@app.post("/api/tools/padua")
async def tool_padua(request: PaduaRequest):
    """Padua 内科住院患者静脉血栓风险评分。"""
    from core.clinical_tools import calculate_padua

    return {
        "ok": True,
        **calculate_padua(
            request.active_cancer,
            request.previous_vte,
            request.reduced_mobility,
            request.thrombophilia,
            request.recent_trauma_surgery,
            request.age_ge_70,
            request.heart_respiratory_failure,
            request.acute_mi_stroke,
            request.acute_infection_rheumatologic,
            request.bmi_ge_30,
            request.hormonal_treatment,
        ),
    }


@app.post("/api/tools/abcd2")
async def tool_abcd2(request: Abcd2Request):
    """ABCD2 TIA 后短期卒中风险评分。"""
    from core.clinical_tools import calculate_abcd2

    return {
        "ok": True,
        **calculate_abcd2(
            request.age_ge_60,
            request.bp_ge_140_90,
            request.unilateral_weakness,
            request.speech_disturbance,
            request.duration_ge_60,
            request.duration_10_59,
            request.diabetes,
        ),
    }


@app.post("/api/tools/morse-fall")
async def tool_morse_fall(request: MorseFallRequest):
    """Morse 跌倒风险评分。"""
    from core.clinical_tools import calculate_morse_fall

    return {
        "ok": True,
        **calculate_morse_fall(
            request.history_of_falling,
            request.secondary_diagnosis,
            request.ambulatory_aid,
            request.intravenous,
            request.gait,
            request.mental_status,
        ),
    }


@app.get("/api/sessions/{session_id}/messages")
async def get_session_messages(session_id: str, limit: int = 50):
    from memory import ShortTermMemory, get_session_store

    store = get_session_store()
    if await asyncio.to_thread(store.is_session_deleted, session_id):
        raise HTTPException(
            status_code=404,
            detail={"code": "session_deleted", "message": "会话已删除。"},
        )
    # limit<=0 是导出/对比用的“全部”语义，使用不受 500 条限制的读取，
    # 但仍设 10000 条硬上限防止超大响应
    if limit <= 0:
        stored = await asyncio.to_thread(
            store.get_all_messages, session_id, 10000
        )
    else:
        stored = await asyncio.to_thread(
            store.get_messages, session_id, max(1, min(limit, 500))
        )
    if stored:
        session = await asyncio.to_thread(store.get_session, session_id)
        # 第194轮 [17]：删档后被续聊的会话只返回删除之后的消息，
        # 删除前属于已删档案的对话/元数据不能在未指定视图重新读出
        cutoff_getter = getattr(
            store, "deleted_profile_message_cutoff", None
        )
        cutoff = (
            await asyncio.to_thread(cutoff_getter, session_id)
            if cutoff_getter is not None else None
        )
        if cutoff is not None:
            stored = [
                m for m in stored
                if str(m.get("created_at") or "") >= cutoff
            ]
        return {
            "session_id": session_id,
            "profile": (session or {}).get("profile", ""),
            "messages": [
                {
                    "id": m.get("id"),
                    "role": m["role"],
                    "content": m["content"],
                    "timestamp": m["created_at"],
                    "metadata": m.get("metadata") or {},
                    "feedback": (m.get("metadata") or {}).get("feedback"),
                }
                for m in stored
                if m["role"] in ("user", "assistant")
            ],
            "source": "store",
        }

    memory = ShortTermMemory()
    deleted = await asyncio.to_thread(store.is_session_deleted, session_id)
    # 已删除会话即使短期记忆里有迟到写入，也不能再通过回退接口返回
    messages = [] if deleted else memory.get_recent_messages(
        session_id=session_id, limit=limit
    )
    if messages:
        # 读取期间会话可能刚被删除：返回前再复核一次墓碑
        if await asyncio.to_thread(store.is_session_deleted, session_id):
            messages = []
    return {
        "session_id": session_id,
        "profile": "",
        "messages": [
            {
                "id": None,
                "role": m.get("role"),
                "content": m.get("content"),
                "timestamp": m.get("timestamp"),
                "metadata": {},
                "feedback": None,
            }
            for m in messages
        ],
        "source": "memory",
    }


@app.get("/api/tags")
async def list_tags(profile: Optional[str] = None):
    """未归档会话的标签及数量，供历史筛选；可按档案筛选。"""
    from memory import get_session_store

    tags = await asyncio.to_thread(
        get_session_store().list_tags, False, profile
    )
    return {"tags": tags}


@app.get("/api/session-profiles")
async def list_session_profiles():
    """会话中出现过的档案名及数量（含已删除档案留下的历史名字）。"""
    from memory import get_session_store

    profiles = await asyncio.to_thread(
        get_session_store().list_session_profiles
    )
    return {"profiles": profiles}


@app.get("/api/profile-names")
async def list_profile_names():
    """所有数据表中出现过的档案名（含已删除档案留下的历史名字）。"""
    from memory import get_session_store

    names = await asyncio.to_thread(
        get_session_store().list_used_profile_names
    )
    return {"profiles": names}


@app.get("/api/profiles/resolve")
async def resolve_profile_name(name: str = ""):
    """把已改名档案的旧名称解析到新名称（跨标签页改名识别）。"""
    from memory import get_session_store

    raw = str(name or "").strip()
    if not raw or len(raw) > 40:
        return {"name": "", "renamed": False}
    store = get_session_store()
    resolved = await asyncio.to_thread(
        store.resolve_profile_alias, raw
    )
    if not resolved or resolved == raw:
        return {"name": resolved or "", "renamed": False}
    return {"name": resolved, "renamed": True}


@app.patch("/api/sessions/{session_id}/tags")
async def set_session_tags(session_id: str, request: TagsRequest):
    """覆盖会话标签（最多 5 个，每个最长 20 字）。"""
    from memory import get_session_store

    store = get_session_store()
    tags = await asyncio.to_thread(store.set_tags, session_id, request.tags)
    if tags is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    try:
        # 标签可能含“抑郁”“化疗”等健康信息：清理该会话历史审计中的原文
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["session.tags"], session_id, session_id, "tags=redacted",
        )
    except Exception as e:
        logger.warning(f"清理历史标签审计失败: {e}")
    await record_audit("session.tags", session_id, f"count={len(tags)}")
    return {
        "ok": True,
        "session_id": session_id,
        "tags": _public_session_tags(tags),
    }


@app.patch("/api/sessions/{session_id}")
async def rename_session(session_id: str, request: RenameSessionRequest):
    from memory import get_session_store

    title = request.title.strip()
    ok = await asyncio.to_thread(
        get_session_store().rename_session, session_id, title
    )
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"ok": True, "session_id": session_id, "title": title}


@app.patch("/api/sessions/{session_id}/favorite")
async def favorite_session(session_id: str, request: FavoriteRequest):
    from memory import get_session_store

    ok = await asyncio.to_thread(
        get_session_store().set_favorite, session_id, request.favorite
    )
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"ok": True, "session_id": session_id, "favorite": request.favorite}


@app.patch("/api/bulk/sessions/archive")
async def bulk_archive_sessions(request: BulkArchiveRequest):
    """批量归档或移出归档，返回成功与缺失数量。"""
    from memory import get_session_store

    store = get_session_store()
    result = await asyncio.to_thread(
        store.set_archived_many, request.ids, request.archived
    )
    updated = len(result["updated"])
    missing = result["missing"]

    await record_audit(
        "session.bulk_archive",
        detail=(
            f"archived={int(request.archived)} "
            f"updated={updated} missing={len(missing)}"
        ),
    )
    return {
        "ok": True,
        "updated": updated,
        "missing": missing,
        "archived": request.archived,
    }


@app.post("/api/bulk/sessions/delete")
async def bulk_delete_sessions(request: BulkSessionsRequest):
    """批量删除会诊；返回删除与缺失数量。"""
    from memory import ShortTermMemory, get_session_store

    store = get_session_store()
    memory = ShortTermMemory()
    ids = list(dict.fromkeys(request.ids))
    result = await asyncio.to_thread(store.delete_sessions_many, ids)
    deleted = len(result["deleted"])
    missing = result["missing"]
    for session_id in ids:
        memory.seal_session(session_id)
        memory.clear_session(session_id)
    entries = [
        (result["profiles"].get(session_id, ""), session_id)
        for session_id in ids
    ]

    await asyncio.to_thread(store.queue_memory_cleanup, entries)
    if await asyncio.to_thread(_erase_long_term_entries, entries):
        await asyncio.to_thread(store.complete_memory_cleanup, entries)
    await asyncio.to_thread(_erase_session_summaries, ids)
    for session_id in ids:
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["session.tags"], session_id, "tags=redacted",
            "tags=redacted",
        )
    if deleted:
        # 批量标签审计没有单条 target：任一被删会话都要清理历史原文
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["session.bulk_tags"], "", "tags=redacted",
            "tags=redacted", True,
        )
    await record_audit(
        "session.bulk_delete",
        detail=f"deleted={deleted} missing={len(missing)}",
    )
    return {"ok": True, "deleted": deleted, "missing": missing}


@app.patch("/api/bulk/sessions/tags")
async def bulk_tag_sessions(request: BulkTagsRequest):
    """批量覆盖会话标签。"""
    from memory import get_session_store

    store = get_session_store()
    updated = 0
    missing = []
    normalized = []
    for session_id in dict.fromkeys(request.ids):
        tags = await asyncio.to_thread(
            store.set_tags, session_id, request.tags
        )
        if tags is None:
            missing.append(session_id)
        else:
            updated += 1
            normalized = tags

    try:
        # 批量审计没有单条 target，按 action 清理全部历史标签原文
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["session.bulk_tags"], "", "", "tags=redacted",
            match_all=True,
        )
    except Exception as e:
        logger.warning(f"清理批量标签审计失败: {e}")
    await record_audit(
        "session.bulk_tags",
        detail=(
            f"updated={updated} missing={len(missing)} "
            f"count={len(normalized)}"
        ),
    )
    return {
        "ok": True,
        "updated": updated,
        "missing": missing,
        "tags": normalized,
    }


@app.patch("/api/sessions/{session_id}/archive")
async def archive_session(session_id: str, request: ArchiveRequest):
    """归档或移出归档；归档不会删除会话与用量记录。"""
    from memory import get_session_store

    ok = await asyncio.to_thread(
        get_session_store().set_archived, session_id, request.archived
    )
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在")
    await record_audit(
        "session.archive" if request.archived else "session.unarchive",
        session_id,
    )
    return {"ok": True, "session_id": session_id, "archived": request.archived}


@app.post("/api/sessions/{session_id}/feedback")
async def submit_feedback(session_id: str, request: FeedbackRequest):
    """记录会诊答复的「有用 / 待改进」反馈，rating=0 时清除。"""
    from memory import get_session_store

    result = await asyncio.to_thread(
        get_session_store().set_message_feedback,
        session_id,
        request.message_id,
        request.rating,
        request.comment,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="消息不存在或不是会诊答复")
    return {"ok": True, "session_id": session_id, **result}


@app.delete("/api/sessions/{session_id}")
async def clear_session(session_id: str):
    from memory import ShortTermMemory, get_session_store

    store = get_session_store()
    existing = await asyncio.to_thread(store.get_session, session_id)
    # 先登记删除墓碑，避免短期记忆在清空前被并发恢复
    await asyncio.to_thread(store.mark_session_deleted, session_id)
    short_term = ShortTermMemory()
    short_term.seal_session(session_id)
    short_term.clear_session(session_id)
    deleted = await asyncio.to_thread(store.delete_session, session_id)
    profile = str((existing or {}).get("profile") or "")
    entries = [(profile, session_id)]
    # 先登记清理队列：进程在删除后崩溃也能在下次启动重试
    await asyncio.to_thread(store.queue_memory_cleanup, entries)
    # SQLite 删除后同步清理外部长期记忆与会诊总结明文，
    # 兑现「删除后不可恢复」的承诺
    if await asyncio.to_thread(_erase_long_term_entries, entries):
        await asyncio.to_thread(store.complete_memory_cleanup, entries)
    await asyncio.to_thread(_erase_session_summaries, [session_id])
    if deleted:
        # 旧版本审计里可能留有标签原文：删除会话时一并擦除
        await asyncio.to_thread(
            store.redact_audit_targets,
            ["session.tags"], session_id, "tags=redacted",
            "tags=redacted",
        )
        try:
            # 旧版批量标签审计把标签原文写在 detail 里且没有单条
            # target：单条删除同样整体擦除，与批量删除/维护清理一致
            await asyncio.to_thread(
                store.redact_audit_targets,
                ["session.bulk_tags"], "", "tags=redacted",
                "tags=redacted", True,
            )
        except Exception as e:
            logger.warning(f"清理批量标签审计失败: {e}")
        await record_audit("session.delete", session_id)
    return {"ok": True, "session_id": session_id}


# ===== 知识库管理 =====

@app.get("/api/knowledge")
async def knowledge_overview():
    """知识库文档、向量块数量与目录信息。"""
    from knowledge.service import get_knowledge_service

    service = get_knowledge_service()
    try:
        async with state.kb_lock:
            return await asyncio.to_thread(service.list_documents)
    except Exception as e:
        logger.exception("读取知识库失败")
        raise HTTPException(status_code=500, detail="读取知识库失败，请稍后重试。")


@app.post("/api/knowledge/rebuild")
async def knowledge_rebuild():
    """重建知识库索引（先删除旧 collection，避免重复导入）。"""
    from knowledge.service import get_knowledge_service

    service = get_knowledge_service()
    async with state.kb_lock:
        try:
            result = await asyncio.to_thread(service.rebuild)
        except ValueError as e:
            state.set_kb_failed(e)
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            state.set_kb_failed(e)
            logger.exception("重建知识库失败")
            raise HTTPException(status_code=500, detail="重建知识库失败，请稍后重试。")

    # 重建成功后状态必须立即恢复：否则启动预热失败的实例会一直
    # 显示「知识库加载失败」，直到重启进程
    state.set_kb_ready()
    return {"ok": True, **result}


@app.post("/api/knowledge/upload")
async def knowledge_upload(
    request: Request,
    file: UploadFile = File(...),
    rebuild: bool = True
):
    """上传 TXT / Markdown / PDF 文档，可选立即重建索引。"""
    from knowledge.service import get_knowledge_service

    if _request_content_length(request) > MAX_UPLOAD_BYTES + 1024 * 1024:
        raise HTTPException(status_code=413, detail="文件过大（最大 5 MB）")
    service = get_knowledge_service()
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件过大（最大 5 MB）")
    try:
        saved = await asyncio.to_thread(service.save_upload, file.filename, content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("保存知识库文档失败")
        raise HTTPException(status_code=500, detail="保存文档失败，请稍后重试。")

    result = None
    if rebuild:
        async with state.kb_lock:
            try:
                result = await asyncio.to_thread(service.rebuild)
            except Exception as e:
                state.set_kb_failed(e)
                logger.exception("上传后重建知识库失败")
                raise HTTPException(
                    status_code=500,
                    detail="文档已保存，但重建索引失败，请稍后重试。",
                )
        state.set_kb_ready()

    return {"ok": True, "document": saved, "rebuild": result}


@app.post("/api/knowledge/upload-batch")
async def knowledge_upload_batch(
    request: Request,
    files: List[UploadFile] = File(...),
    rebuild: bool = True
):
    """一次上传多个 TXT / Markdown / PDF 文档，全部保存后只重建一次索引。"""
    from knowledge.service import get_knowledge_service

    if not files:
        raise HTTPException(status_code=400, detail="请选择要上传的文件")
    if len(files) > 10:
        raise HTTPException(status_code=400, detail="一次最多上传 10 个文件")
    if _request_content_length(request) > MAX_UPLOAD_BATCH_BYTES + 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="上传内容过大")

    service = get_knowledge_service()
    saved: List[Dict[str, Any]] = []
    failed: List[Dict[str, str]] = []

    for file in files:
        try:
            content = await file.read(MAX_UPLOAD_BYTES + 1)
            if len(content) > MAX_UPLOAD_BYTES:
                raise ValueError("文件过大（最大 5 MB）")
            document = await asyncio.to_thread(
                service.save_upload, file.filename, content
            )
            saved.append(document)
        except ValueError as e:
            failed.append({
                "filename": file.filename or "未命名文件",
                "error": str(e),
            })
        except Exception as e:
            logger.exception("批量保存知识库文档失败")
            failed.append({
                "filename": file.filename or "未命名文件",
                "error": "保存失败，请稍后重试。",
            })

    if not saved:
        raise HTTPException(
            status_code=400,
            detail="所有文件均未上传成功，请检查文件格式与大小后重试。",
        )

    result = None
    if rebuild:
        async with state.kb_lock:
            try:
                result = await asyncio.to_thread(service.rebuild)
            except Exception as e:
                state.set_kb_failed(e)
                logger.exception("批量上传后重建知识库失败")
                raise HTTPException(
                    status_code=500,
                    detail="文档已保存，但重建索引失败，请稍后重试。",
                )
        state.set_kb_ready()

    return {
        "ok": True,
        "documents": saved,
        "failed": failed,
        "rebuild": result,
    }


@app.get("/api/knowledge/search")
async def knowledge_search(
    q: str = "",
    top_k: int = 5,
    filter_type: Optional[str] = None,
):
    """知识库检索测试：返回来源、相关度与原文片段，可按文档类型过滤。"""
    from knowledge.service import get_knowledge_service

    allowed_types = {
        "lifestyle",
        "symptoms",
        "disease_classification",
        "clinical_guideline",
        "general",
    }
    if filter_type and filter_type not in allowed_types:
        raise HTTPException(status_code=400, detail="不支持的文档类型")

    service = get_knowledge_service()
    try:
        result = await asyncio.to_thread(
            service.search, q, top_k, filter_type
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("知识库检索失败")
        raise HTTPException(status_code=500, detail="检索失败，请稍后重试。")
    return result


@app.get("/api/knowledge/documents/{filename}/preview")
async def knowledge_preview(filename: str, full: bool = False):
    """预览内置或上传文档；full=1 时返回全文供编辑。"""
    from knowledge.service import get_knowledge_service

    service = get_knowledge_service()
    try:
        result = await asyncio.to_thread(
            service.preview_document,
            filename,
            None if full else 4000,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("预览知识库文档失败")
        raise HTTPException(status_code=500, detail="读取文档失败，请稍后重试。")

    if not result:
        raise HTTPException(status_code=404, detail="文档不存在")
    return result


@app.put("/api/knowledge/documents/{filename}")
async def knowledge_update(
    filename: str,
    request: UpdateDocumentRequest,
    rebuild: bool = True
):
    """在线更新上传的 TXT / Markdown 文档，可选立即重建索引。"""
    from knowledge.service import get_knowledge_service

    service = get_knowledge_service()
    content = request.content.encode("utf-8")
    try:
        saved = await asyncio.to_thread(
            service.update_document, filename, content
        )
    except ValueError as e:
        message = str(e)
        status_code = 404 if message.startswith("文档不存在") else 400
        raise HTTPException(status_code=status_code, detail=message)
    except Exception as e:
        logger.exception("更新知识库文档失败")
        raise HTTPException(status_code=500, detail="保存文档失败，请稍后重试。")

    result = None
    if rebuild:
        async with state.kb_lock:
            try:
                result = await asyncio.to_thread(service.rebuild)
            except Exception as e:
                state.set_kb_failed(e)
                logger.exception("更新后重建知识库失败")
                raise HTTPException(
                    status_code=500,
                    detail="文档已保存，但重建索引失败，请稍后重试。",
                )
        state.set_kb_ready()

    return {"ok": True, "document": saved, "rebuild": result}


@app.delete("/api/knowledge/documents/{filename}")
async def knowledge_delete(filename: str, rebuild: bool = True):
    """删除用户上传的文档（内置文档不可删除）。"""
    from knowledge.service import get_knowledge_service

    service = get_knowledge_service()
    try:
        deleted = await asyncio.to_thread(service.delete_document, filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not deleted:
        raise HTTPException(status_code=404, detail="文档不存在")

    result = None
    if rebuild:
        async with state.kb_lock:
            try:
                result = await asyncio.to_thread(service.rebuild)
            except Exception as e:
                state.set_kb_failed(e)
                logger.exception("删除后重建知识库失败")
                raise HTTPException(
                    status_code=500,
                    detail="文档已删除，但重建索引失败，请稍后重试。",
                )
        state.set_kb_ready()

    return {"ok": True, "filename": filename, "rebuild": result}


def _clear_short_term_tombstones(session_ids: List[Any]) -> None:
    """导入/恢复会话后解除短期记忆墓碑，允许恢复后的会话继续写入。"""
    try:
        from memory import ShortTermMemory

        memory = ShortTermMemory()
        for raw in session_ids:
            session_id = str(raw or "").strip()
            if session_id:
                memory.clear_tombstone(session_id)
    except Exception as e:
        logger.warning(f"解除短期记忆墓碑失败（忽略）: {e}")


def _memory_scope(patient_profile: str, session_id: str) -> str:
    """长期记忆命名空间：只发送不可逆哈希。

    外部记忆服务（Mem0 等）会持久化 user_id，档案姓名属于敏感信息，
    不能出现在命名空间里；同一档案仍共享作用域，不同档案不会碰撞。
    旧版本以可读姓名写入的历史记忆不会自动迁移到新命名空间。
    """
    from core.session_context import profile_memory_scope
    from memory.session_store import _normalize_profile_name

    raw_profile = _normalize_profile_name(patient_profile)
    if raw_profile:
        return profile_memory_scope(raw_profile)
    return session_memory_scope(session_id)


def _legacy_memory_cleanup_enabled() -> bool:
    """是否允许向 Mem0 发送旧版可读命名空间（含档案姓名/原始会话 ID）。

    默认关闭：新版只写 SHA-256 哈希命名空间，常规删除不应把患者
    姓名原文发给外部记忆服务。只有从旧版本升级、确需清理云端遗留
    条目时，显式设置 MEDIX_MEM0_LEGACY_CLEANUP=1 才执行。
    """
    return (
        os.getenv("MEDIX_MEM0_LEGACY_CLEANUP") or ""
    ).strip() == "1"


def _legacy_memory_scopes(profile: str, session_id: str) -> List[str]:
    """旧版本写入过的可读命名空间，删除会话时需一并清理。

    会话作用域哈希之前，摘要写入 medix_user / medix_local 或可读的
    medix_profile_<原名>、medix_session_<原始ID>，metadata.session_id
    也是原始会话 ID；只按新命名空间删除会永远漏掉这些云端数据。
    默认不发送明文作用域，需显式开启旧数据清理。
    """
    if not _legacy_memory_cleanup_enabled():
        return []
    scopes = ["medix_user", "medix_local"]
    if profile:
        scopes.append(f"medix_profile_{profile}"[:120])
    if session_id:
        scopes.append(f"medix_session_{session_id}"[:120])
    return scopes


_standalone_long_term_memory = None
#: 初始化失败后的重试冷却时间（秒），避免每次请求都重建客户端
_LONG_TERM_RETRY_INTERVAL = 300.0
_standalone_long_term_retry_at = 0.0
_memory_configured_marked = False


def _mark_memory_configured(memory) -> None:
    """持久化「本安装曾启用 Mem0」：移除 key 后删除档案仍需保留清理队列。"""
    global _memory_configured_marked
    try:
        if _memory_configured_marked:
            return
        if getattr(memory, "api_key_configured", False):
            from memory import get_session_store

            get_session_store().set_app_state("mem0_configured", "1")
            _memory_configured_marked = True
    except Exception:
        # 标记失败不影响主流程；清理侧会保守保留队列
        return


def _get_long_term_memory():
    """优先复用协调器已初始化的 Mem0 客户端，否则按需创建。

    已配置 API key 但初始化因网络/鉴权瞬时失败而禁用时，冷却期过后
    重建实例，让清理队列无需重启进程即可继续排空。
    """
    global _standalone_long_term_memory, _standalone_long_term_retry_at
    coordinator = state.coordinator
    if coordinator is not None:
        memory = getattr(coordinator, "long_term_memory", None)
        if memory is not None:
            # 协调器常驻且不会重建：启动时 Mem0 初始化失败会让长期记忆
            # 永久禁用、清理队列一直排不空。这里按冷却时间原地重连
            ensure = getattr(memory, "ensure_available", None)
            if callable(ensure):
                try:
                    ensure()
                except Exception as e:
                    logger.warning(
                        "长期记忆重连失败（忽略）: "
                        f"{redact_secrets(str(e))}"
                    )
            _mark_memory_configured(memory)
            return memory
    now = time.monotonic()
    should_build = _standalone_long_term_memory is None
    if not should_build:
        cached = _standalone_long_term_memory
        should_build = bool(
            not getattr(cached, "enabled", False)
            and getattr(cached, "api_key_configured", False)
            and now >= _standalone_long_term_retry_at
        )
    if should_build:
        if _standalone_long_term_memory is not None:
            _standalone_long_term_retry_at = now + _LONG_TERM_RETRY_INTERVAL
        from memory.long_term import LongTermMemory

        _standalone_long_term_memory = LongTermMemory()
    _mark_memory_configured(_standalone_long_term_memory)
    return _standalone_long_term_memory


def _get_session_summary_manager():
    coordinator = state.coordinator
    if coordinator is not None:
        manager = getattr(coordinator, "session_manager", None)
        if manager is not None:
            return manager
    from memory import SessionSummaryManager

    return SessionSummaryManager()


def _memory_cleanup_possible(memory) -> bool:
    """当前禁用 Mem0 时，能否确认云端没有需要清理的数据。

    只有本安装从未启用过 Mem0（无 app_state 标记）才能当作无云端
    数据；曾启用过则保留队列，等重新配置后按时间窗清理。
    """
    if getattr(memory, "api_key_configured", False):
        return False
    try:
        from memory import get_session_store

        return get_session_store().get_app_state("mem0_configured") != "1"
    except Exception:
        return False


def _erase_long_term_entries(entries: List[Any]) -> bool:
    """清理会话对应的 Mem0 长期记忆，返回是否全部成功。

    entries 为 ``(患者档案, 会话 ID)`` 列表。档案作用域由多个会话共享，
    只能按 metadata.session_id 精确删除；无档案的会话独占自己的命名空间。
    失败时调用方应把条目留在清理队列中重试。
    """
    try:
        memory = _get_long_term_memory()
    except Exception as e:
        logger.warning(
            f"初始化长期记忆失败（跳过清理）: {redact_secrets(str(e))}"
        )
        return False
    if not getattr(memory, "enabled", False):
        # 未配置 Mem0 时，只有从未启用过才能认为没有云端数据；曾启用
        # 过（或已配置但初始化失败）必须保留队列稍后重试
        return _memory_cleanup_possible(memory)
    from memory.session_store import _normalize_profile_name

    def _retry(action) -> bool:
        # Mem0 是远端服务：瞬时网络错误不应让已删除会话永久留在云端
        for attempt in range(3):
            try:
                action()
                last_error = getattr(memory, "last_error", "")
                if last_error:
                    raise RuntimeError(last_error)
                return True
            except Exception as e:
                if attempt == 2:
                    logger.warning(
                        "清理会话记忆失败（已重试）: "
                        f"{redact_secrets(str(e))}"
                    )
                    return False
                time.sleep(0.5 * (attempt + 1))
        return False

    all_ok = True
    for profile, session_id in entries:
        profile = _normalize_profile_name(profile)
        session_id = str(session_id or "").strip()
        if session_id:
            if not _retry(lambda: memory.delete_scope(
                session_memory_scope(session_id)
            )):
                all_ok = False
            if profile and not _retry(lambda: memory.delete_session_summary(
                session_id, user_id=_memory_scope(profile, session_id)
            )):
                all_ok = False
            if (
                not profile
                and _legacy_memory_cleanup_enabled()
                and not _retry(
                    lambda: memory.delete_session_summary(
                        session_id, user_id="medix_local"
                    )
                )
            ):
                # 旧版本单科会诊可能把摘要写入共享的 medix_local：
                # 按 metadata.session_id 精确删除该会话残留
                all_ok = False
            for legacy_scope in _legacy_memory_scopes(profile, session_id):
                if not _retry(
                    lambda scope=legacy_scope: memory.delete_session_summary(
                        session_id, user_id=scope
                    )
                ):
                    # 旧格式条目（可读命名空间 + 原始 session_id）同样
                    # 必须删除成功，否则不能把清理队列标记完成
                    all_ok = False
        elif profile:
            if not _retry(lambda: memory.delete_scope(
                _memory_scope(profile, "")
            )):
                all_ok = False
            # 旧版可读档案命名空间（medix_profile_<原名>）中的病史
            # 摘要也必须随档案删除；但发送明文姓名属于旧数据迁移，
            # 需显式开启
            if _legacy_memory_cleanup_enabled() and not _retry(
                lambda: memory.delete_scope(
                    f"medix_profile_{profile}"[:120]
                )
            ):
                all_ok = False
    return all_ok


def _erase_long_term_before(
    profile: str, session_id: str, cutoff: str
) -> bool:
    """目标已重建时，只删除删除动作之前写入的旧记忆。

    同名档案/同号会话重建后，按整段命名空间清空会误删新写入的长期
    记忆；按 metadata.timestamp 过滤，旧患者的摘要仍会被删除，
    重建后新写入的记忆保留。
    """
    try:
        memory = _get_long_term_memory()
    except Exception as e:
        logger.warning(
            f"初始化长期记忆失败（跳过清理）: {redact_secrets(str(e))}"
        )
        return False
    if not getattr(memory, "enabled", False):
        return _memory_cleanup_possible(memory)
    from memory.session_store import _normalize_profile_name

    def _retry(action) -> bool:
        for attempt in range(3):
            try:
                action()
                last_error = getattr(memory, "last_error", "")
                if last_error:
                    raise RuntimeError(last_error)
                return True
            except Exception as e:
                if attempt == 2:
                    logger.warning(
                        "按时间清理长期记忆失败（已重试）: "
                        f"{redact_secrets(str(e))}"
                    )
                    return False
                time.sleep(0.5 * (attempt + 1))
        return False

    profile = _normalize_profile_name(profile)
    session_id = str(session_id or "").strip()
    all_ok = True
    if session_id:
        if not _retry(lambda: memory.delete_scope_before(
            session_memory_scope(session_id), cutoff
        )):
            all_ok = False
        if profile and not _retry(
            lambda: memory.delete_session_summary(
                session_id,
                user_id=_memory_scope(profile, session_id),
                before=cutoff,
            )
        ):
            all_ok = False
        for legacy_scope in _legacy_memory_scopes(profile, session_id):
            if not _retry(
                lambda scope=legacy_scope: memory.delete_session_summary(
                    session_id, user_id=scope, before=cutoff
                )
            ):
                all_ok = False
    elif profile:
        if not _retry(lambda: memory.delete_scope_before(
            _memory_scope(profile, ""), cutoff
        )):
            all_ok = False
        # 旧版可读档案命名空间按时间窗清理（目标已重建时保留新数据；
        # 发送明文姓名需显式开启旧数据清理）
        if _legacy_memory_cleanup_enabled():
            if not _retry(lambda: memory.delete_scope_before(
                f"medix_profile_{profile}"[:120], cutoff
            )):
                all_ok = False
    return all_ok


def _cleanup_target_recreated(
    store: Any, profile: str, session_id: str, since: str
) -> bool:
    """删除后同名档案/同号会话是否已重建。

    第193轮复核 [R4][R6][R7]：删档时旧会话行只解绑不删除、data-only 档案
    按约定保留健康数据——把它们判为「未重建」会走无时间窗的整段清理，
    误删删档后续聊/新建 data-only 数据写入的新记忆。同秒写入的旧摘要
    改由 long_term._memory_timestamp_before 的解析式比较（秒级 cutoff
    覆盖整秒）删除，所以仍存在目标继续走时间窗清理即可。
    """
    if not since:
        return False
    try:
        if session_id:
            session = store.get_session(session_id)
            created = str((session or {}).get("created_at") or "")
        elif profile:
            created = store.profile_created_at(profile)
            if not created:
                # data-only 档案：任一名下数据仍在即视为在使用
                created = profile if store.profile_name_exists(profile) else ""
        else:
            return False
    except Exception:
        return False
    # 只要目标当前仍在（包括改名后改回原名：created_at 早于删除时间），
    # 就不能整段清空其命名空间，必须按删除时间窗清理旧记忆
    return bool(created)


def _process_memory_cleanup_queue() -> None:
    """重试删除时未完成的 Mem0 清理；启动与后台循环调用。"""
    from memory import get_session_store

    store = get_session_store()
    rows = store.list_memory_cleanup(50)
    for row in rows:
        profile = str(row.get("profile") or "")
        session_id = str(row.get("session_id") or "")
        deleted_at = str(row.get("created_at") or "")
        entries = [(profile, session_id)]
        if _cleanup_target_recreated(
            store, profile, session_id, deleted_at
        ):
            # 目标已重建：按删除时间窗清理旧记忆，新写入的保留；
            # 直接作废会泄漏已删除患者的旧摘要（同名档案共享哈希）
            logger.info(
                "记忆清理目标已重建，按时间窗清理旧记忆"
                "（profile_hash={} session_length={}）",
                _profile_audit_key(profile),
                len(session_id),
            )
            if _erase_long_term_before(profile, session_id, deleted_at):
                store.complete_memory_cleanup(entries)
            else:
                store.fail_memory_cleanup(
                    int(row.get("id") or 0),
                    "cleanup before recreation failed",
                )
            continue
        if _erase_long_term_entries(entries):
            store.complete_memory_cleanup(entries)
        else:
            store.fail_memory_cleanup(
                int(row.get("id") or 0), "cleanup failed"
            )


async def memory_cleanup_loop(interval_seconds: int = 600) -> None:
    """周期重试长期记忆清理队列，避免云端残留已删除会话。"""
    while True:
        try:
            await asyncio.to_thread(_process_memory_cleanup_queue)
        except Exception as e:
            logger.warning(f"重试长期记忆清理失败: {redact_secrets(str(e))}")
        await asyncio.sleep(max(60, int(interval_seconds)))


def _erase_session_summaries(session_ids: List[str]) -> None:
    """删除会话总结明文文件；失败只记日志。"""
    try:
        manager = _get_session_summary_manager()
    except Exception as e:
        logger.warning(
            f"初始化会话总结管理器失败（跳过清理）: {redact_secrets(str(e))}"
        )
        return
    for session_id in session_ids:
        try:
            manager.delete_summary(session_id)
        except Exception as e:
            logger.warning(f"删除会话总结失败（忽略）: {redact_secrets(str(e))}")


#: 首轮会诊在 sessions 行创建前也要固定档案归属：同一会话的并发请求
#: 必须在进程内认领同一档案，避免各用各的过敏/慢病上下文
_PROFILE_CLAIMS: Dict[str, str] = {}
_PROFILE_CLAIMS_LOCK = threading.Lock()


def _release_profile_claim(session_id: str, profile: str) -> None:
    """请求失败/取消且未生成会话时释放首轮认领，允许用户改选档案。"""
    with _PROFILE_CLAIMS_LOCK:
        if _PROFILE_CLAIMS.get(session_id) == profile:
            _PROFILE_CLAIMS.pop(session_id, None)


async def _record_failed_usage(
    store: Any,
    session_id: str,
    profile: str,
    error: Any = None,
    usage: Optional[Dict[str, Any]] = None,
    llm_calls: Any = 0,
) -> None:
    """记录失败/中止会诊已消耗的 token，避免月预算漏记。"""
    if error is not None:
        usage = getattr(error, "usage", None) or usage
        llm_calls = getattr(error, "llm_calls", None) or llm_calls
    if not usage and not llm_calls:
        return
    try:
        await asyncio.to_thread(
            store.record_usage_event,
            session_id,
            profile,
            usage or {},
            llm_calls,
        )
    except Exception as e:
        logger.warning(f"记录失败用量出错（忽略）: {redact_secrets(str(e))}")


_CANCEL_USAGE_KEY = "usage"
_CANCEL_CALLS_KEY = "llm_calls"


def _cancelled_usage_payload(exc: BaseException) -> Dict[str, Any]:
    """从 CancelledError 上取出已消耗的用量（没有则为空）。"""
    usage = getattr(exc, "usage", None)
    try:
        calls = int(getattr(exc, "llm_calls", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        calls = 0
    if not usage and not calls:
        return {}
    return {"usage": usage or {}, "llm_calls": calls}


def _record_cancelled_usage(
    session_id: str, profile: str, payload: Dict[str, Any]
) -> None:
    """把取消时已消耗的用量写入流水。

    当前任务已经被取消，不能在其内部再 await 落库，改派独立任务完成。
    """
    if not payload:
        return
    from memory import get_session_store

    try:
        asyncio.create_task(_record_failed_usage(
            get_session_store(),
            session_id,
            profile,
            usage=payload.get(_CANCEL_USAGE_KEY),
            llm_calls=payload.get(_CANCEL_CALLS_KEY, 0),
        ))
    except RuntimeError:
        # 事件循环已关闭（进程退出中），放弃记录
        pass


async def _resolve_memory_profile(session_id: str, requested: str) -> str:
    """会话已绑定的档案优先，避免客户端用请求字段切换到其他患者。

    sessions 行由会诊完成时写入；首轮并发请求在行创建前先按会话 ID
    认领档案，保证同一会话的所有请求使用同一个患者的上下文。
    """
    from memory import get_session_store

    requested = " ".join(str(requested or "").split())
    store = get_session_store()
    if requested:
        # 客户端可能还在用改名前的档案名：解析到当前名称
        try:
            resolved = await asyncio.to_thread(
                store.resolve_profile_alias, requested
            )
            requested = resolved or requested
        except Exception:
            pass
    try:
        session = await asyncio.to_thread(store.get_session, session_id)
    except Exception:
        session = None
    bound = str((session or {}).get("profile") or "").strip()
    if bound:
        try:
            resolved = await asyncio.to_thread(
                store.resolve_profile_alias, bound
            )
            bound = resolved or bound
        except Exception:
            pass
        with _PROFILE_CLAIMS_LOCK:
            _PROFILE_CLAIMS.pop(session_id, None)
        return bound
    if requested:
        # 第186轮 [9]：删除档案时解绑的旧会话（带删除标记）不能改绑到
        # 同名重建（或曾删除过）的档案，避免旧患者病史并入新患者
        # 第187轮 [6][19]：目标为任何非空档案都不自动改绑
        try:
            from memory.session_store import DELETED_PROFILE_SESSION_TAG

            tags = await asyncio.to_thread(
                store.get_session_tags, session_id
            )
            if DELETED_PROFILE_SESSION_TAG in tags:
                with _PROFILE_CLAIMS_LOCK:
                    _PROFILE_CLAIMS.pop(session_id, None)
                return ""
        except Exception:
            pass
    with _PROFILE_CLAIMS_LOCK:
        claimed = _PROFILE_CLAIMS.get(session_id) or ""
        if claimed:
            return claimed
        if requested:
            if len(_PROFILE_CLAIMS) >= 10000:
                # 大量失败会话可能留下未落库的认领，极端情况下重置，
                # 最坏退化为旧行为而不是无限增长
                _PROFILE_CLAIMS.clear()
            _PROFILE_CLAIMS[session_id] = requested
        return requested


def _empty_answer_reason() -> str:
    """
    空答复几乎总是上游 LLM 调用失败导致的。
    对客户端只返回可操作的安全提示，不暴露 .env/config.py/base_url 等部署细节。
    """
    return (
        "模型没有返回任何内容，请稍后重试；"
        "若持续出现，请打开系统自检检查 API Key 与模型配置。"
    )


def _serialize_result(result: Dict[str, Any], agent_labels: Dict[str, str]) -> Dict[str, Any]:
    """把 coordinator 的原始返回值整理成前端直接可用的结构。"""
    raw_agents = result.get("agents_involved") or []
    payload = {
        "answer": result.get("answer", ""),
        "degraded": bool(result.get("degraded")),
        "disclaimer": result.get("disclaimer", ""),
        "suggestions": result.get("suggestions") or [],
        "mode": "swarm" if result.get("swarm_enabled") else "single",
        "agents_involved": [
            {"id": aid, "name": agent_labels.get(aid, aid)} for aid in raw_agents
        ],
        "agent_contributions": [
            {
                **contribution,
                "agent_name": agent_labels.get(
                    contribution.get("agent_id"), contribution.get("agent_id")
                ),
            }
            for contribution in result.get("agent_contributions") or []
        ],
        "sources": result.get("sources") or [],
        "subtasks_completed": result.get("subtasks_completed", 0),
        "subtasks_failed": result.get("subtasks_failed", 0),
        "triage": result.get("triage") or {"level": "none", "matches": [], "message": ""},
        "medication_safety": result.get("medication_safety")
        or {"level": "none", "alerts": []},
        "usage": result.get("usage") or {},
        "llm_calls": result.get("llm_calls", 0),
        "patient_context": result.get("patient_context") or {},
        "total_time": result.get("total_time"),
        "timeout_occurred": result.get("timeout_occurred", False),
        "session_id": result.get("session_id"),
        "assistant_message_id": result.get("assistant_message_id"),
        "route_reason": result.get("route_reason"),
    }
    return sanitize_json(strip_lone_surrogates(payload))


def _allergy_text_for_context(items: List[Dict[str, Any]]) -> str:
    severity_labels = {
        "mild": "轻度",
        "moderate": "中度",
        "severe": "重度",
    }
    parts = []
    for item in items:
        substance = str(item.get("substance") or "").strip()
        if not substance:
            continue
        detail = []
        if item.get("reaction"):
            detail.append(str(item["reaction"]))
        label = severity_labels.get(item.get("severity") or "", "")
        if label:
            detail.append(label)
        parts.append(
            substance + (f"（{'，'.join(detail)}）" if detail else "")
        )
    return "；".join(parts)


async def _attach_structured_allergies(
    context: Dict[str, Any], profile: str
) -> Dict[str, Any]:
    """把结构化过敏史并入会诊上下文；失败时保留原上下文。"""
    from memory import get_session_store

    if not profile:
        return context
    try:
        items = await asyncio.to_thread(
            get_session_store().list_allergies,
            profile, True, None, "", 1000,
        )
    except Exception:
        return context
    if not items:
        return context
    merged = dict(context)
    existing = str(merged.get("allergies") or "").strip()
    if existing:
        extra_items = [
            item for item in items
            if item.get("substance")
            and str(item["substance"]) not in existing
        ]
        extra_text = _allergy_text_for_context(extra_items)
        if not extra_text:
            return merged
        merged["allergies"] = f"{existing}；{extra_text}"
    else:
        merged["allergies"] = _allergy_text_for_context(items)
    return merged


def _condition_context_text(items: List[Dict[str, Any]]) -> str:
    status_labels = {
        "active": "管理中",
        "controlled": "已控制",
        "resolved": "已痊愈",
    }
    parts = []
    for item in items:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        details = []
        if item.get("diagnosed_at"):
            details.append(str(item["diagnosed_at"]))
        label = status_labels.get(item.get("status") or "", "")
        if label:
            details.append(label)
        if item.get("icd10"):
            details.append(str(item["icd10"]))
        parts.append(
            name + (f"（{'，'.join(details)}）" if details else "")
        )
    return "；".join(parts)


async def _attach_structured_conditions(
    context: Dict[str, Any], profile: str
) -> Dict[str, Any]:
    """把未痊愈的慢病清单并入会诊既往史；失败时保留原上下文。"""
    from memory import get_session_store

    if not profile:
        return context
    try:
        items = await asyncio.to_thread(
            get_session_store().list_conditions,
            profile, True, None, 1000,
        )
    except Exception:
        return context
    text = _condition_context_text(items)
    if not text:
        return context
    merged = dict(context)
    existing = str(merged.get("history") or "").strip()
    merged["history"] = (
        f"{existing}；慢病：{text}" if existing else f"慢病：{text}"
    )
    return merged


async def _reject_deleted_session(requested_id: Optional[str]) -> None:
    """请求携带的会话已有删除墓碑时，明确返回 404。

    删除后复用同一编号的问答会被 save_exchange 静默丢弃，前端却
    正常显示答案；提前报错让客户端清理本地会话，而不是每轮白耗 token。
    """
    session_id = str(requested_id or "").strip()
    if not session_id:
        return
    from memory import get_session_store

    deleted = await asyncio.to_thread(
        get_session_store().is_session_deleted, session_id
    )
    if deleted:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "session_deleted",
                "message": "该会诊已删除，请开启新会话后重试。",
            },
        )


@app.post("/api/chat")
async def chat(request: ChatRequest):
    """同步接口：等 Swarm 全部跑完再返回。"""
    request_started = datetime.now().isoformat(timespec="seconds")
    await _reject_deleted_session(request.session_id)
    session_id = request.session_id or f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{str(uuid.uuid4())[:8]}"
    memory_profile = await _resolve_memory_profile(
        session_id, request.patient_profile
    )
    memory_context = dict(request.context or {})
    # 紧急联系人属于本机急救卡信息，不发送给模型或写入会诊上下文
    memory_context.pop("emergency_contacts", None)
    memory_context["memory_scope"] = _memory_scope(
        memory_profile, session_id
    )
    memory_context = await _attach_structured_allergies(
        memory_context, memory_profile
    )
    memory_context = await _attach_structured_conditions(
        memory_context, memory_profile
    )

    async with state.lock:
        try:
            coordinator = state.get_coordinator()
            process_kwargs = {
                "question": request.question,
                "context": memory_context,
                "session_id": session_id,
                "patient_profile": memory_profile,
                # 排队期间被删除的档案/会话也要按请求开始时间识别
                "request_started": request_started,
            }
            if not request.enable_swarm:
                process_kwargs["enable_swarm"] = False
            try:
                result = await coordinator.process(**process_kwargs)
            except asyncio.CancelledError as exc:
                # 客户端断开时任务被取消，但已消耗的 token 仍要计费
                _record_cancelled_usage(
                    session_id,
                    memory_profile,
                    _cancelled_usage_payload(exc),
                )
                raise
        except LLMError as e:
            logger.error(f"模型调用失败: {e.code} - {e.user_message}")
            from memory import get_session_store

            await _record_failed_usage(
                get_session_store(), session_id, memory_profile, e
            )
            _release_profile_claim(session_id, memory_profile)
            raise HTTPException(
                status_code=502,
                detail={"code": e.code, "message": e.user_message},
            )
        except Exception as e:
            logger.exception("处理请求失败")
            _release_profile_claim(session_id, memory_profile)
            raise HTTPException(
                status_code=500,
                detail="处理失败，请稍后重试；若持续出现，请打开系统自检。",
            )

    payload = _serialize_result(result, AGENT_LABELS)
    if payload.get("degraded"):
        from memory import get_session_store

        await _record_failed_usage(
            get_session_store(),
            session_id,
            memory_profile,
            usage=payload.get("usage"),
            llm_calls=payload.get("llm_calls", 0),
        )
        _release_profile_claim(session_id, memory_profile)
        raise HTTPException(
            status_code=502,
            detail={
                "code": "degraded",
                "message": (
                    "会诊未能生成有效结论，请稍后重试；"
                    "若持续出现，请打开系统自检。"
                ),
            },
        )
    if not (payload["answer"] or "").strip():
        from memory import get_session_store

        await _record_failed_usage(
            get_session_store(),
            session_id,
            memory_profile,
            usage=payload.get("usage"),
            llm_calls=payload.get("llm_calls", 0),
        )
        _release_profile_claim(session_id, memory_profile)
        raise HTTPException(status_code=502, detail=_empty_answer_reason())

    await _link_patient_profile(
        session_id, memory_profile, since=request_started
    )

    return payload

@app.post("/api/chat/stream")
async def chat_stream(request: ChatRequest, http_request: Request):
    """
    SSE 流式接口。

    两路事件：
    - 轮询 worker 的 shared_context，播报「哪个 Agent 已完成」；
    - Swarm 汇总阶段通过 on_token 回调把增量文本推成 token 事件，
      前端据此渐进渲染会诊意见。
    """
    request_started = datetime.now().isoformat(timespec="seconds")
    await _reject_deleted_session(request.session_id)
    session_id = request.session_id or f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{str(uuid.uuid4())[:8]}"
    memory_profile = await _resolve_memory_profile(
        session_id, request.patient_profile
    )
    memory_context = dict(request.context or {})
    # 紧急联系人属于本机急救卡信息，不发送给模型或写入会诊上下文
    memory_context.pop("emergency_contacts", None)
    memory_context["memory_scope"] = _memory_scope(
        memory_profile, session_id
    )
    memory_context = await _attach_structured_allergies(
        memory_context, memory_profile
    )
    memory_context = await _attach_structured_conditions(
        memory_context, memory_profile
    )
    from core.triage import patient_complaint_text

    # 科普/定义型提问（“什么是咯血？”）不是患者主诉，不能触发急症横幅
    triage = detect_red_flags(
        patient_complaint_text(request.question), memory_context
    )
    medication_safety = check_medication_safety(
        request.question, memory_context
    )

    # 任务创建后由 done 回调负责关联/释放认领；在此之前断开则在外层释放
    claim_state = {"handled": False}

    async def event_stream_inner() -> AsyncIterator[str]:
        def sse(payload: Dict[str, Any]) -> str:
            # 模型输出可能包含孤立代理码位，直接 encode 会让流中断
            safe_payload = strip_lone_surrogates(payload)
            return (
                "data: "
                + json.dumps(safe_payload, ensure_ascii=False, default=str)
                + "\n\n"
            )

        yield sse({"type": "stage", "stage": "routing", "session_id": session_id})

        # 急症红旗在调用模型之前就推给前端，不必等待会诊结果
        if triage["level"] != "none":
            yield sse({"type": "triage", **triage})

        # 用药安全提示同样先行推送，让用户在等待模型时就能看到
        if medication_safety["alerts"]:
            yield sse({"type": "medication_safety", **medication_safety})

        # 等待会诊锁期间也要保持心跳：另一次会诊可能运行数十秒，
        # 期间静默会让代理/浏览器读超时断流。设置总等待上限并按
        # 客户端断开及时退出，避免锁泄漏时无限排队。
        deadline = asyncio.get_event_loop().time() + STREAM_LOCK_TIMEOUT_SECONDS
        while True:
            if await http_request.is_disconnected():
                _release_profile_claim(session_id, memory_profile)
                return
            try:
                await asyncio.wait_for(
                    state.lock.acquire(), timeout=STREAM_LOCK_ACQUIRE_SECONDS
                )
                break
            except asyncio.TimeoutError:
                if asyncio.get_event_loop().time() >= deadline:
                    _release_profile_claim(session_id, memory_profile)
                    yield sse({
                        "type": "error",
                        "code": "busy",
                        "message": "当前会诊较多，请稍后重试。",
                    })
                    return
                yield ": keep-alive\n\n"
        lock_released = False

        def release_lock(_task=None):
            nonlocal lock_released
            if lock_released:
                return
            lock_released = True
            state.lock.release()

        try:
            coordinator = state.get_coordinator()
        except Exception as e:
            release_lock()
            _release_profile_claim(session_id, memory_profile)
            yield sse({
                "type": "error",
                "message": "初始化失败，请稍后重试；若持续出现，请打开系统自检。",
            })
            return

        # 记下请求开始前 worker 上挂着的 SharedContext。
        # 只有本次请求真的走进 swarm 分支，_process_with_swarm 才会新建 SharedContext；
        # 否则读到的会是上一次会诊的残留，播报出根本没参与的科室。
        stale_contexts = {
            id(getattr(w, "shared_context", None))
            for w in getattr(coordinator, "worker_pool", [])
        }

        token_queue: asyncio.Queue[str] = asyncio.Queue()

        def on_token(delta: str) -> None:
            token_queue.put_nowait(delta)

        stream_kwargs = {
            "question": request.question,
            "context": memory_context,
            "session_id": session_id,
            "on_token": on_token,
            "patient_profile": memory_profile,
            # 排队期间被删除的档案/会话也要按请求开始时间识别
            "request_started": request_started,
        }
        if not request.enable_swarm:
            stream_kwargs["enable_swarm"] = False

        cancelled_usage: Dict[str, Any] = {}

        async def run_process():
            try:
                return await coordinator.process(**stream_kwargs)
            except asyncio.CancelledError as exc:
                # 取消后无法再从任务上取用量，先拷到可变字典里
                cancelled_usage.update(_cancelled_usage_payload(exc))
                raise

        try:
            task = asyncio.create_task(run_process())
        except Exception:
            release_lock()
            raise

        def link_profile_when_done(done_task):
            # 客户端在 result 事件前断开时，已消耗用量仍要记账；
            # 档案已由 save_exchange 在落库时一并绑定，这里只需释放认领
            if done_task.cancelled():
                _record_cancelled_usage(
                    session_id, memory_profile, dict(cancelled_usage)
                )
                _release_profile_claim(session_id, memory_profile)
                return
            try:
                done_task.result()
            except Exception:
                _release_profile_claim(session_id, memory_profile)
                return
            asyncio.create_task(
                _link_patient_profile(
                    session_id, memory_profile, since=request_started
                )
            )

        task.add_done_callback(link_profile_when_done)
        claim_state["handled"] = True

        def finish_task(done_task):
            # 锁必须等子任务真正结束才释放：仅 cancel() 后立刻 release
            # 会让下一个请求与仍在收尾的 consultation 并发
            if not done_task.cancelled():
                try:
                    done_task.exception()
                except Exception:
                    pass
            for worker in getattr(coordinator, "worker_pool", []):
                sc = getattr(worker, "shared_context", None)
                if sc is None or id(sc) in stale_contexts:
                    continue
                detach = getattr(worker, "attach_shared_context", None)
                if callable(detach):
                    detach(None)
                else:
                    try:
                        worker.shared_context = None
                    except Exception:
                        pass
            release_lock()

        task.add_done_callback(finish_task)
        # 锁只在会诊执行与事件排空期间持有；任务结束后由 finally
        # 在客户端断开/尾帧发送完成后统一释放

        seen_agents = set()
        started_agents = set()
        last_keepalive = asyncio.get_event_loop().time()
        try:
            while not task.done() or not token_queue.empty():
                # worker 在 swarm 模式下会被挂上 SharedContext，据此读取进展
                for worker in getattr(coordinator, "worker_pool", []):
                    sc = getattr(worker, "shared_context", None)
                    if sc is None or id(sc) in stale_contexts:
                        continue

                    agent_subtasks: Dict[str, List[str]] = {}
                    for subtask in list(
                        getattr(sc, "task_decomposition", {}).values()
                    ):
                        agent_id = getattr(subtask, "assigned_agent", None)
                        status = getattr(
                            getattr(subtask, "status", None), "value", ""
                        )
                        if not agent_id:
                            continue
                        agent_subtasks.setdefault(agent_id, []).append(status)
                        if (
                            status == "in_progress"
                            and agent_id not in started_agents
                        ):
                            started_agents.add(agent_id)
                            yield sse({
                                "type": "agent_started",
                                "agent_id": agent_id,
                                "name": AGENT_LABELS.get(agent_id, agent_id),
                            })

                    # 同一 Agent 的全部子任务都结束后再推 agent_done；
                    # 多子任务时不能在第一个完成就点亮，快速任务也补发开始事件
                    for agent_id, statuses in agent_subtasks.items():
                        if agent_id in seen_agents:
                            continue
                        if not statuses or not all(
                            status in ("completed", "failed")
                            for status in statuses
                        ):
                            continue
                        if agent_id not in started_agents:
                            started_agents.add(agent_id)
                            yield sse({
                                "type": "agent_started",
                                "agent_id": agent_id,
                                "name": AGENT_LABELS.get(agent_id, agent_id),
                            })
                        seen_agents.add(agent_id)
                        yield sse({
                            "type": "agent_done",
                            "agent_id": agent_id,
                            "name": AGENT_LABELS.get(agent_id, agent_id),
                            "failed": any(
                                status == "failed" for status in statuses
                            ),
                        })

                # 进展事件之后再推送汇总阶段已经产生的增量文本
                while not token_queue.empty():
                    yield sse({
                        "type": "token",
                        "delta": token_queue.get_nowait(),
                    })

                now = asyncio.get_event_loop().time()
                if now - last_keepalive >= 15:
                    # SSE 注释行，前端解析器会忽略；防止长时间无事件被代理断开
                    yield ": keep-alive\n\n"
                    last_keepalive = now

                if not task.done():
                    await asyncio.sleep(0.1)

            try:
                result = await task
            except LLMError as e:
                logger.error(f"流式模型调用失败: {e.code} - {e.user_message}")
                from memory import get_session_store

                await _record_failed_usage(
                    get_session_store(), session_id, memory_profile, e
                )
                yield sse({
                    "type": "error",
                    "code": e.code,
                    "message": e.user_message,
                })
                return
            except Exception as e:
                logger.exception("流式处理失败")
                yield sse({
                    "type": "error",
                    "message": "处理失败，请稍后重试；若持续出现，请打开系统自检。",
                })
                return
        finally:
            # 客户端断开时取消子任务；锁、Worker 解绑与异常取走
            # 都交给 finish_task 在任务真正结束后执行
            if task is not None and not task.done():
                task.cancel()

        payload = _serialize_result(result, AGENT_LABELS)
        if payload.get("degraded"):
            from memory import get_session_store

            await _record_failed_usage(
                get_session_store(),
                session_id,
                memory_profile,
                usage=payload.get("usage"),
                llm_calls=payload.get("llm_calls", 0),
            )
            _release_profile_claim(session_id, memory_profile)
            yield sse({
                "type": "error",
                "code": "degraded",
                "message": (
                    "会诊未能生成有效结论，请稍后重试；"
                    "若持续出现，请打开系统自检。"
                ),
            })
            return
        if not (payload["answer"] or "").strip():
            from memory import get_session_store

            await _record_failed_usage(
                get_session_store(),
                session_id,
                memory_profile,
                usage=payload.get("usage"),
                llm_calls=payload.get("llm_calls", 0),
            )
            _release_profile_claim(session_id, memory_profile)
            yield sse({
                "type": "error",
                "code": "empty_answer",
                "message": _empty_answer_reason(),
            })
            return

        await _link_patient_profile(
            session_id, memory_profile, since=request_started
        )

        yield sse({"type": "result", **payload})

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for chunk in event_stream_inner():
                yield chunk
        finally:
            # 客户端在任务创建前断开时，GeneratorExit 也要释放首轮认领
            if not claim_state["handled"]:
                _release_profile_claim(session_id, memory_profile)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            # 第191轮 [20]：流式会诊含患者主诉/答复/分诊信息，与全局
            # /api no-store 策略一致，禁止浏览器与中间缓存落盘
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ===== 前端静态资源 =====

@app.get("/")
async def index():
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="前端页面不存在，请检查 web/ 目录")
    return FileResponse(index_file, headers={"Cache-Control": "no-cache"})


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    sw_file = WEB_DIR / "sw.js"
    if not sw_file.exists():
        raise HTTPException(status_code=404, detail="Service Worker 不存在")
    content = sw_file.read_text(encoding="utf-8").replace(
        "__MEDIX_BUILD__", WEB_BUILD_ID
    )
    return Response(
        content=content,
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )


if WEB_DIR.exists():
    app.mount("/static", NoCacheStaticFiles(directory=str(WEB_DIR)), name="static")


if (os.getenv("MEDIX_SERVER_PROXY_HEADERS_DISABLED") or "").strip() != "1":
    # uvicorn/gunicorn 的服务器级代理头信任会先于应用重写
    # request.client（uvicorn 默认信任本机代理的 X-Forwarded-For），
    # 客户端可借此轮换限流键；应用层无法察觉，只能在启动时提示必须
    # 关闭服务器级 proxy headers。用 python api_server.py 启动时可设置
    # MEDIX_SERVER_PROXY_HEADERS_DISABLED=1 关闭本提示。
    logger.warning(
        "用 uvicorn/gunicorn 直接托管时必须加 --no-proxy-headers"
        "（gunicorn 设 FORWARDED_ALLOW_IPS=''）：服务器级代理头信任会先于"
        "应用重写 request.client，客户端可借此轮换限流键；代理头信任只由 "
        "MEDIX_TRUST_PROXY_HEADERS 控制。python api_server.py 启动可设 "
        "MEDIX_SERVER_PROXY_HEADERS_DISABLED=1 关闭本提示。"
    )


def main():
    parser = argparse.ArgumentParser(description="MediX 多智能体医疗助手 Web 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="开发模式，代码变更自动重载")
    parser.add_argument(
        "--allow-insecure-lan",
        action="store_true",
        help="未设置访问令牌时仍允许绑定非本机地址（仅限完全可信的内网）",
    )
    args = parser.parse_args()

    if args.allow_insecure_lan:
        # 请求中间件只读环境变量：命令行开关必须同步写入，否则绑定
        # 放行后所有非本机请求仍会被 403 insecure_lan_rejected
        os.environ[INSECURE_LAN_ENV] = "1"

    if not str(args.host or "").strip():
        parser.error("--host 不能为空")
    if not 1 <= args.port <= 65535:
        parser.error("--port 必须在 1-65535 之间")

    allow_insecure = args.allow_insecure_lan or (
        (os.getenv(INSECURE_LAN_ENV) or "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    bind_error = check_bind_security(
        args.host, get_access_token(), allow_insecure
    )
    if bind_error:
        logger.error(bind_error)
        raise SystemExit(2)
    if not get_access_token() and _is_loopback_host(args.host):
        logger.warning(
            "未设置 MEDIX_ACCESS_TOKEN：同机反向代理保留局域网 Host 时，"
            "转发来的请求会按远程拒绝（403）；若代理把 Host 改写为回环"
            "上游地址（如 nginx 默认），请求与本机请求无法区分。"
            "「反代 + 无令牌」部署请设置访问令牌，或显式 "
            "MEDIX_ALLOW_INSECURE_LAN=1。"
        )
    if (
        allow_insecure
        and not get_access_token()
        and not _is_loopback_host(args.host)
    ):
        logger.warning(
            "已按显式配置在没有访问令牌的情况下绑定 "
            f"{args.host}：局域网内任何设备都可读写健康数据，请确认网络可信。"
        )

    import uvicorn

    logger.info(f"启动服务：http://{args.host}:{args.port}")
    try:
        uvicorn.run(
            "api_server:app" if args.reload else app,
            host=args.host,
            port=args.port,
            reload=args.reload,
            log_level="info",
            # 代理头信任必须由 MEDIX_TRUST_PROXY_HEADERS 统一控制：
            # uvicorn 默认会把本机对端的 X-Forwarded-For 写进
            # request.client，使应用层的限流桶被客户端自选值替换
            proxy_headers=False,
        )
    except OSError as e:
        # 无效端口/主机名或端口被占用时给可读提示，而不是裸 traceback
        logger.error(f"无法启动服务（{args.host}:{args.port}）：{e}")
        raise SystemExit(2)


if __name__ == "__main__":
    main()
