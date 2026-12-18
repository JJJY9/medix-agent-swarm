"""第197轮 [9][16]：风险等级解析（从 api_server 抽出，供 session_store
的 SQL 判定与 api_server 各接口共用同一口径）。"""
import re
import unicodedata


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
