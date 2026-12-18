"""急症红旗（red flag）预检。

在调用 LLM 之前做一次确定性的关键词筛查：命中胸痛、呼吸困难、意识改变、
卒中样表现等急症信号时，立即提示用户拨打 120 或前往急诊，不必等待模型回复。

这不是诊断，也不替代医生判断；它只是给高风险描述提供更快的安全出口。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from core.context import medication_context_text
from core.medication_safety import (
    DRUG_GROUPS as _DRUG_GROUPS,
    _AMBIGUOUS_SHORT_ALIASES,
    # 第195轮 [19]：与 medication_safety 共用英文习惯句条件正则，
    # 消除剂量/频次/时间状语与逗号槽位在两处的差异
    # 第196轮 [8]：改用带后续独立分句守卫的判定函数
    _en_never_habit_condition,
)
from core.medication_text import (
    BRAND_DRUG_NAME_RE as _BRAND_DRUG_NAME_RE,
    GENERIC_DRUG_NAME_RE as _GENERIC_DRUG_NAME_RE,
    MED_CATEGORY_RE as _MED_CATEGORY_RE,
    clause_mentions_drug_clause,
)

#: (匹配短语, 展示标签)。同一个标签只保留一次。
RED_FLAG_PHRASES = (
    ("胸痛", "胸痛"),
    ("胸疼", "胸痛"),
    ("胸口痛", "胸痛"),
    ("胸口疼", "胸痛"),
    ("心口痛", "胸痛"),
    ("心口疼", "胸痛"),
    ("心前区痛", "胸痛"),
    ("心前区疼痛", "胸痛"),
    # 常见口语/书面同义写法：直接子串无法由「胸痛」覆盖
    ("胸部疼痛", "胸痛"),
    ("胸部疼", "胸痛"),
    ("胸部痛", "胸痛"),
    ("胸骨后疼痛", "胸痛"),
    ("胸前区疼痛", "胸痛"),
    ("胸前区痛", "胸痛"),
    ("胸口压榨", "胸部压榨感"),
    ("胸部压榨", "胸部压榨感"),
    ("胸骨后压榨", "胸部压榨感"),
    ("呼吸困难", "呼吸困难"),
    ("喘不上气", "呼吸困难"),
    ("喘不过气", "呼吸困难"),
    ("喘不上来气", "呼吸困难"),
    ("窒息", "窒息感"),
    ("意识模糊", "意识改变"),
    ("意识不清", "意识改变"),
    # 意识改变的口语同义写法（第一百七十四轮 [3]）
    ("神志不清", "意识改变"),
    ("神志模糊", "意识改变"),
    ("意识障碍", "意识改变"),
    ("呼之不应", "意识改变"),
    ("叫不应", "意识改变"),
    ("叫不醒", "意识改变"),
    ("昏迷", "意识丧失"),
    ("意识丧失", "意识丧失"),
    ("不省人事", "意识丧失"),
    ("人事不省", "意识丧失"),
    ("晕厥", "晕厥"),
    ("昏厥", "晕厥"),
    ("昏倒", "晕厥"),
    ("晕倒", "晕厥"),
    ("晕过去", "晕厥"),
    ("昏过去", "晕厥"),
    ("抽搐", "抽搐"),
    ("惊厥", "抽搐"),
    ("言语不清", "言语不清"),
    ("说话不清", "言语不清"),
    ("口角歪斜", "口角歪斜"),
    ("嘴歪", "口角歪斜"),
    ("一侧肢体无力", "单侧肢体无力"),
    ("单侧无力", "单侧肢体无力"),
    ("半身不遂", "单侧肢体无力"),
    ("偏瘫", "单侧肢体无力"),
    ("剧烈头痛", "剧烈头痛"),
    ("爆炸样头痛", "剧烈头痛"),
    ("突然视力", "突发视力异常"),
    ("视力骤降", "突发视力异常"),
    ("失明", "视力丧失"),
    ("大量出血", "大量出血"),
    ("大出血", "大量出血"),
    ("呕血", "呕血"),
    ("吐血", "呕血"),
    ("咯血", "咯血"),
    ("咳血", "咯血"),
    # 颅内出血诊断表述本身就是急症（第一百五十三轮 [2]）
    ("脑出血", "颅内出血"),
    ("脑溢血", "颅内出血"),
    ("颅内出血", "颅内出血"),
    ("脑内出血", "颅内出血"),
    ("硬膜下血肿", "颅内出血"),
    ("蛛网膜下腔出血", "颅内出血"),
    ("脑挫裂伤", "颅内出血"),
    ("黑便", "消化道出血征象"),
    ("血便", "消化道出血征象"),
    ("便血", "消化道出血征象"),
    ("大便发黑", "消化道出血征象"),
    ("柏油样便", "消化道出血征象"),
    ("高热不退", "持续高热"),
    ("高烧不退", "持续高热"),
    ("颈部僵硬", "颈项强直"),
    ("颈项强直", "颈项强直"),
    ("过敏性休克", "过敏性休克"),
    ("喉头水肿", "气道梗阻风险"),
    ("服毒", "中毒/服药过量"),
    ("农药中毒", "中毒/服药过量"),
    ("药物过量", "中毒/服药过量"),
    ("自杀", "自伤风险"),
    ("自伤", "自伤风险"),
    ("无尿", "无尿/少尿"),
    ("没有小便", "无尿/少尿"),
    ("尿量明显减少", "无尿/少尿"),
    ("少尿", "无尿/少尿"),
    ("糖尿病酮症", "糖尿病急症"),
    ("酮症酸中毒", "糖尿病急症"),
    ("高渗性昏迷", "糖尿病急症"),
    ("产后出血", "孕产期出血"),
    ("孕期出血", "孕产期出血"),
    ("怀孕出血", "孕产期出血"),
    ("阴道大量出血", "大量阴道出血"),
)

#: 部分短语是常见词的子串（如「无尿痛」「减少尿蛋白」），匹配后需再校验
_PHRASE_GUARDS = {
    "无尿": re.compile(
        r"无尿(?!痛|急|频|路|道|意|失禁|常规|培养|检查|感染|液|袋|管|酮|糖|蛋|红|白)"
    ),
    "少尿": re.compile(r"(?<!减)少尿"),
    "孕期出血": re.compile(r"(?<![避备不待易非])孕期出血"),
}

#: 短语前 4 个字符内出现这些词时视为否定描述（"没有胸痛""无呼吸困难"）
NEGATIONS = ("没有", "没", "无", "不", "未", "否认")

#: 否定词与短语之间允许的填充词；普通否定与「排除/除外」双重否定共用
_NEGATION_FILLERS = (
    "再|再次|再发|出现|伴有|伴随|伴|觉得|感到|感觉到|觉|发觉|感|"
    "有|见|见到|发现|察觉|觉察|摸到|看到|看见|瞅见|瞧见|"
    "明显|任何|明确|发生|"
    # 量词否定：「没有一点点出血/没发现一点粉色」
    # （第一百六十二轮 [10]）
    "一点|一点点|一丁点|半点|"
    "诉说|诉|特殊|显著|疑似|表现|是|过|曾经|曾|为|存在|得了|会|"
    "可能|一定|肯定|真的|确实"
)

#: 否定结构必须紧贴短语，且排除「无诱因」「不能缓解」「不舒服」这类
#: 正常修饰语，否则真实的急症描述会被误判成否定
_NEGATION_PATTERN = re.compile(
    r"(?:没有|没|无|未|否认|不是|并非|非|排除|不考虑|不(?!过))"
    rf"(?:{_NEGATION_FILLERS})*"
    r"(?:的)?\s*$"
)
#: A 不 A 疑问（是不是/有没有/是否…）表示不确定，按阳性处理：
#: 「不知道是不是胸痛」不是否认胸痛，不能静默漏报
_UNCERTAIN_QUESTION_RE = re.compile(
    r"(?:是不是|有没有|要不要|会不会|能不能|可不可以|是否|有无)"
)
#: A 不 A 疑问（撞没撞到头/碰没碰到）：同属不确定，按阳性处理，
#: 不能被前缀末尾的裸「没」判成否认（第一百零二轮 [2]）
_A_NOT_A_PREFIX_RE = re.compile(
    r"(?:撞|磕|碰|砸|摔|打|吃|服|用|喝|吸|停)(?:没|不)$"
)
#: 「不是没有/并非没有」是双重否定，实际为阳性
_DOUBLE_NEGATION_SUFFIX_PATTERN = re.compile(
    r"(?:不是|并非|并非说|并不是说?|不能说|不代表|又不是)"
    r"(?:说|真的|完全|彻底|根本|任何|明显|绝对|会|可能|是)?\s*"
    r"(?:没有|没|无)"
    rf"(?:{_NEGATION_FILLERS})*\s*$"
)
#: 「差点没昏倒」是“几乎发生”，不是否定。
#: 近失词与句尾之间允许口语副词串（差点就/差点就要/差一点点就/
#: 几乎快要），否则「差点就要撞到头」会被当作真实撞击（第九十九
#: 轮 [17]、第一百轮 [11]）
_ALMOST_PATTERN = re.compile(
    r"(?:差点|险些|几乎|差一点|差些)\s*(?:就|都|要|快|点){0,3}\s*"
    r"(?:没有|没)?\s*$"
)
#: 「从未有过的胸痛」「前所未有的呼吸困难」是“从未如此”的最高级
#: 描述，实际为阳性，不能被否定填充词误判
_SUPERLATIVE_NOVELTY_RE = re.compile(
    r"(?:从未有过|从来没有过|从没有过|未曾有过|前所未有|"
    r"从未出现过|从未像这样|第一次出现|"
    # 「从来没出现过的胸痛」「好多年没出现的胸痛又来了」同为
    # 新发/复发阳性描述，不能被否定填充词吞掉（第八十轮）
    r"从(?:来)?没(?:有)?(?:再)?出现(?:过)?|"
    r"没(?:有)?(?:再)?出现(?:过)?|"
    r"(?:好)?多年(?:没(?:有)?|未见)(?:再)?(?:出现(?:过)?)?|"
    r"(?:好)?久没(?:有)?(?:再)?出现(?:过)?|"
    # 「以前没有过的胸痛」「之前没有过的呼吸困难」同为从未有过
    r"(?:以前|之前|过去|以往|此前|从(?:来)?)?没(?:有)?(?:再)?过)"
    r"[^，。；]{0,2}的\s*$"
)

#: 「不排除/不能排除 X」表示 X 仍有可能，不能当成否定
_DOUBLE_NEGATION_SUFFIXES = (
    "不排除", "不能排除", "无法排除", "未排除",
    "不除外", "不能除外", "无法除外", "未除外",
)
#: 「排除/除外」前还有否定词时同样是双重否定（"尚未完全排除""暂不除外"）
_RULED_OUT_SUFFIX_PATTERN = re.compile(
    r"(?:"
    r"(?:尚|还|暂|暂时|并|绝|从|也)?"
    r"(?:不|未|没|无)"
    r"(?:能|可以|可|有|法)?"
    r"(?:完全|彻底|明确|确切|轻易|地)*"
    r"|难以|不容易|不好"
    r")$"
)
#: 「排除/除外」及其后常见完成态/系词/填充词；双重否定判断需先定位这段。
#: 与 _NEGATION_PATTERN 共用填充词，「不排除有明显胸痛/有过晕厥」也能命中
_RULED_OUT_TAIL = re.compile(
    r"(?:排除|除外)(?:了|掉|啦)?\s*"
    rf"(?:(?:{_NEGATION_FILLERS})\s*)*"
    r"(?:的)?\s*$"
)
#: 短语之后的分句末否定：「胸痛没有了」「发烧、咳嗽、胸痛都没有」。
#: 否定词在短语之后同样覆盖前面的枚举症状（第九十九轮 [7]）；
#: 「不是没有了/并非没有」是双重否定，按阳性处理。否定词尾与前置
#: 否定填充词对齐：没有出现/未出现/没有再发作同样是否认
#: （第一百零三轮 [6]）
_TRAILING_NEGATION_RE = re.compile(
    r"^[、，]?(?P<pre>[^，。；！？,.!?;\n]{0,40}?)?"
    r"(?P<group>都|也|全都|全|均|倒(?:是)?)?"
    r"(?:已经|早已)?"
    r"(?:没有|没了|未|不(?:再)?有|没|无)"
    r"(?:再|再次)?"
    r"(?:出现|发生|发作|复发|觉得|感到|感觉到)?"
    # 第190轮 [9]：口语否认句末语气词（胸痛没有啊/没有呀/没有哦）
    r"(?:了)?[啊呀哦呢啦]?\s*$"
)
#: 第190轮 [9]：问句后另起分句的纯否定答句（「胸痛？没有啊」经
#: patient_complaint_text 归一为「胸痛，没有啊」）
_PURE_NEGATION_ANSWER_RE = re.compile(
    r"^\s*(?:都|也|全都|全|均)?(?:没有|没了|未|不(?:再)?有|没|无)"
    r"(?:再|再次)?(?:出现|发生|发作|复发|觉得|感到|感觉到)?"
    r"(?:了)?[啊呀哦呢啦]?\s*$"
)


def _trailing_negation_covers(tail: str) -> bool:
    """tail 是否以「（都）没有/没了」收尾（短语后的后置否定）。

    短语与否定词之间还有其它内容时，必须带群否定标记（都/也/
    全/均）才算整组否定，且中间不能有阳性修饰：「胸痛很厉害、
    呼吸困难没有」是胸痛阳性+否认呼吸困难（第一百轮 [5]）。
    短语后紧跟顿号时分隔的是其它枚举项，其中的修饰词不否决本
    短语的否定（「胸痛、出汗都没有」）（第一百零一轮 [5]）。
    """
    raw = str(tail or "")
    enum_tail = raw.lstrip().startswith(("、", "，"))
    trailing = _TRAILING_NEGATION_RE.match(raw)
    if trailing is None:
        return False
    pre = (trailing.group("pre") or "").rstrip()
    if re.search(r"(?:不是|并非|并不|不)$", pre):
        return False
    if pre:
        # 群否定标记（都/也/全/均）是整组否定的必要条件：
        # 「说话不清、手脚麻木没有」只否认手脚麻木
        if not trailing.group("group"):
            return False
        # 短语后紧跟顿号时分隔的是其它枚举项，其中的修饰词不否决
        # 本短语的否定（「胸痛、出汗都没有」）（第一百零一轮 [5]）
        if not enum_tail and any(
            cue in pre for cue in _TRAILING_NEGATION_POSITIVE_CUES
        ):
            return False
    return True


def _negated_phrase_item(text: str, end: int) -> str:
    """被否定短语所在的枚举项（最后一个顿号/逗号之后）。

    不能用短语前的原始窗口：枚举里排在前面的其它症状会污染比对，
    「咳嗽、胸痛都没有了，还在咳嗽」不能撤销胸痛的否定
    （第一百三十八轮 [14]、第一百三十九轮 [6][14]）。
    """
    return re.split(
        r"[、，,；;。！？!?\n]|以及|还有|和|与|及",
        str(text or "")[:end],
    )[-1]


def _same_negated_symptom(symptom: str, negated: str) -> bool:
    """后续分句的症状是否与被否定的短语同一症状（允许同义/泛指）。"""
    negated = str(negated or "")
    if symptom in ("疼", "痛"):
        return "疼" in negated or "痛" in negated
    if symptom in ("压迫感", "压榨感", "紧缩感", "胸闷"):
        # 胸部压迫感/压榨感与胸痛是同一症状族
        # （第一百七十轮 [3]）
        return (
            "胸" in negated or "痛" in negated or "疼" in negated
            or symptom in negated
        )
    if symptom == "喘":
        return "喘" in negated or "呼吸" in negated
    if symptom in ("烧", "发烧", "发热", "低烧", "高烧"):
        return (
            "烧" in negated or "发热" in negated or "体温" in negated
        )
    if symptom in ("抽", "抽搐", "惊厥"):
        # 抽搐/惊厥同义：「惊厥没有了，今天又抽了」是复发
        # （第一百五十四轮 [2]）
        return "抽" in negated or "惊厥" in negated
    if symptom in ("犯", "发作", "出现"):
        return True
    return symptom in negated


#: 复发归属：又/再次 前紧邻处点名的其它症状、人物或生理事件，
#: 不是本短语的复发（胃病又犯了/医生又来了/月经又来了）。
#: 单字 咳/喘/眼/腰/脚/牙 会误命中「咳了两声/一转眼/一弯腰」
#: 等动作状语，改用症状复合词（第一百七十二轮 [1]）
_OTHER_SYMPTOM_OR_EVENT_RE = re.compile(
    r"(?:咳嗽|气喘|哮喘|发烧|发热|头晕|头疼|头痛|恶心|呕吐|腹泻|"
    r"拉稀|皮疹|瘙痒|心慌|心悸|气短|胸闷|胃|肚子|腹|关节|"
    r"眼睛|眼疼|眼痛|耳朵|耳鸣|鼻塞|鼻涕|牙龈|牙疼|牙痛|"
    r"腰疼|腰痛|腰酸|腿疼|腿痛|脚疼|脚痛|出汗|抽搐|老毛病|"
    r"医生|大夫|护士|医院|月经|例假|大姨妈|孩子|宝宝|家里人|"
    # 「腰又疼了/腿又疼了」：单字部位在「又」前作主语时同样属于
    # 其它症状；动作状语（一弯腰/弯下腰/一转眼/一眨眼/一跺脚/
    # 一咬牙）排除，但「坐下腰疼/躺下腿疼」里的下是补语不是
    # 动作状语（第一百七十三轮 [4][13]、第一百七十四轮 [5]、
    # 第一百七十五轮 [5][15]）
    r"(?<![弯转跺咬闭睁眨低伸抬踢迈挺])(?<!弯下)腰|"
    r"(?<![弯转跺踢迈抬伸])腿|(?<![弯转跺踢迈])脚|"
    r"(?<![咬])牙|(?<![转眨闭睁揉])眼)"
)


def _recurrence_names_other(follow: str, start: int) -> bool:
    """复发词前 10 字内是否点名了别的症状/人物/生理事件。"""
    window = str(follow or "")[max(0, start - 10):start]
    return _OTHER_SYMPTOM_OR_EVENT_RE.search(window) is not None


def _trailing_negation_in_clause(
    text: str, end: int, prefix: str = ""
) -> bool:
    """短语之后、同一分句（顿号不截断）是否以整组后置否定收尾。

    「发烧、咳嗽、胸痛都没有」的最后一项才带否定后缀，前面的枚举
    症状同样按整组否定处理（第九十九轮 [7]）。阳性修饰只看短语
    自己的修饰窗口（最后一个顿号之后）：短语自身带阳性修饰
    （持续胸痛、呼吸困难都没有）时不按否定处理（第一百轮 [5]）；
    其它枚举项里的出汗/厉害不否决本短语（第一百零一轮 [5]）。
    """
    if prefix:
        own_prefix = re.split(r"[、，,]", prefix)[-1]
        if any(
            cue in own_prefix for cue in _TRAILING_NEGATION_POSITIVE_CUES
        ):
            return False
    boundary = end
    limit = len(text)
    while boundary < limit and text[boundary] not in "，。；！？,.!?;\n":
        boundary += 1
    covered = _trailing_negation_covers(text[end:boundary])
    if not covered and not text[end:boundary].strip() and boundary < limit:
        # 第190轮 [9]：「胸痛？没有啊」问句后另起分句的纯否定答句
        if text[boundary] in "，,":
            next_start = boundary + 1
            next_end = next_start
            while next_end < limit and text[next_end] not in "，。；！？,.!?;\n":
                next_end += 1
            covered = (
                _PURE_NEGATION_ANSWER_RE.match(
                    text[next_start:next_end]
                ) is not None
            )
    if not covered:
        return False
    # 后续分句的复发描述撤销后置否定：「胸痛没有了，现在又疼了」
    # （第一百三十四轮 [3]）
    follow_end = boundary
    sentences = 0
    while follow_end < limit and sentences < 2:
        if text[follow_end] in "。！？!?\n":
            sentences += 1
        follow_end += 1
    follow = text[boundary:follow_end]
    recurrence = re.search(
        r"(?:又|再次|重新|又开始|又出现|又发作)"
        # 复发词与症状谓语之间允许口语程度副词：
        # 「又有点疼/又隐隐作痛/又稍微有点喘」（第一百三十六轮 [1]）
        r"(?:\s|开始|有一点点|有点点|有点|有些|有一点|有点儿|稍微|略微|隐隐(?:地)?|"
        r"微微|似乎|好像|感觉|觉得|还是|依然|仍然|地)*"
        r"(?:作)?(?P<sym>疼|痛|压迫感|压榨感|紧缩感|胸闷|犯|发作|出现|"
        r"咳嗽|咳|喘|发烧|发热|"
        r"出血|晕|吐|拉稀|腹泻|肿|麻|抽搐|头疼|头痛|"
        # 「抽搐没有了，现在还在抽」：裸「抽」需排除抽血/抽烟
        # （第一百五十四轮 [2]）
        r"抽(?!血|烟|签|奖|查|身|空|时|动|屉|水))",
        follow,
    )
    if recurrence is not None and not _recurrence_names_other(
        follow, recurrence.start()
    ):
        # 只有紧接复发类谓语、且与被否定短语同一症状才算复发；
        # 「又复查/又去上班/又过了」等无关「又」不撤销否定
        # （第一百三十五轮 [4][13]、「胸痛没有了，又咳嗽」不是胸痛复发
        # 第一百三十八轮 [14]）
        negated_clause = _negated_phrase_item(text, end)
        symptom = recurrence.group("sym")
        if symptom in ("犯", "发作", "出现"):
            named = re.match(
                r"(?:了|着)?\s*(恶心|呕吐|头晕|头痛|头疼|咳嗽|咳|"
                r"发烧|发热|胸痛|胸闷|腹痛|腹泻|拉肚子|皮疹|瘙痒|"
                r"气短|喘息|心慌|心悸|乏力|麻木|抽搐)",
                follow[recurrence.end():recurrence.end() + 6],
            )
            if named is not None:
                # 「又犯恶心/又出现头晕」复发的是别项症状，不撤销
                # 本短语的否定（第一百四十轮 [17]）
                if (
                    named.group(1) in negated_clause
                    or negated_clause in named.group(1)
                ):
                    return False
            else:
                return False
        elif _same_negated_symptom(symptom, negated_clause):
            return False
    if recurrence is None:
        # 省略谓语的复发：「胸痛没有了，现在又有了/又开始了」
        # 同样是本症状复发（第一百七十轮 [3]）；紧邻处点名了
        # 别的症状（咳嗽又开始了）时不撤销本短语否定
        generic = re.search(
            r"(?:又|再次|重新)(?:开始|出现|犯|来|有)(?:了)?"
            r"(?=\s*(?:[，。；;！？!?]|$))",
            follow,
        )
        if generic is not None and not _recurrence_names_other(
            follow, generic.start()
        ):
            return False
    # 后续分句的持续症状同样撤销后置否定：「胸痛没有了」是过去时，
    # 「现在还是疼/还在烧/疼得厉害」是当前症状
    # （第一百三十七轮 [1]）
    continuous = re.search(
        r"(?:还|还是|仍然|依然|仍在|一直|持续|继续|现在|但是|但)\s*"
        r"(?:在)?\s*(?:有点|有些|隐隐|轻微|轻微地?)?\s*"
        r"(?P<sym>疼|痛|发烧|发热|低烧|高烧|烧|咳|喘|出血|晕|吐|肿|麻|"
        r"抽搐|抽(?!血|烟|签|奖|查|身|空|时|动|屉|水))"
        r"|(?:疼|痛)得(?:厉害|受不了|直冒汗|睡不着)"
        r"|越来越(?:疼|痛)"
        # 复合痛觉词与「隐隐作痛/一阵一阵疼」（第一百六十一轮 [2]）
        r"|隐隐?作痛|(?:隐|钝|刺|胀|酸|烧灼)痛|一阵一阵(?:疼|痛)"
        # 劳力/深呼吸/按压场景补语：「一活动就疼」「走路就疼」
        # （第一百六十轮 [2]）；[12] 用部位组约束跨部位误撤销
        r"|(?P<scene>一活动|一走路|一走动|走路|走动|活动|深呼吸|按压|"
        r"劳累|运动|上楼|爬楼)(?:时|的时候|后就?|就|后)?"
        r"(?P<scene_body>[^，。；,.!?！？\n]{0,5})"
        r"(?P<scene_pain>疼|痛)",
        follow,
    )
    if continuous is not None:
        negated_clause = _negated_phrase_item(text, end)
        symptom = continuous.group("sym")
        if symptom is None:
            scene_body = (
                continuous.groupdict().get("scene_body") or ""
            )
            # 场景分支已带部位组；复合痛觉词没有 scene_body，
            # 从匹配词附近补抓部位（腰酸痛/牙一阵一阵疼）
            # （第一百六十二轮 [4][9]）
            part_window = scene_body or follow[
                max(0, continuous.start() - 4):continuous.end() + 1
            ]
            scene_parts = re.findall(
                r"(?:腿|脚|腰|背|肚|腹|胃|膝|胳膊|手指|头|牙|肩|"
                r"脖子|脚踝|手腕|肌肉|胸|心口|胸骨)",
                part_window,
            )
            chest_tokens = (
                "胸", "胸口", "胸部", "心前区", "心口", "胸骨"
            )
            if scene_parts and not any(
                (
                    any(token in negated_clause for token in chest_tokens)
                    if part in ("胸", "心口", "胸骨")
                    else part in negated_clause
                )
                for part in scene_parts
            ):
                # 疼痛发生在别的部位（走路腿疼/脚刺痛）时不撤销
                # 否定；心口/胸口/心前区按同一胸痛族比较
                # （第一百六十一轮 [12]、第一百六十二轮 [2][4][9]）
                return True
            # 「疼得厉害/越来越疼/隐隐作痛」泛指疼痛：被否定短语
            # 是疼痛才撤销
            if "疼" in negated_clause or "痛" in negated_clause:
                return False
        elif _same_negated_symptom(symptom, negated_clause):
            return False
    for relapse in re.finditer("复发", follow):
        prefix = follow[max(0, relapse.start() - 6):relapse.start()]
        if re.search(
            r"(?:没有|没再|没|未再|未|不再|不|别|防止|预防|避免|"
            r"担心|怕|杜绝)\s*$",
            prefix,
        ) is None:
            # 否定/预防词必须紧邻「复发」：时间短语里的「没多久又/
            # 不过又/不知不觉又」不是否定（第一百三十七轮 [6]）
            return False
    return True


def _is_negated_with_trailing(prefix: str, suffix: str) -> bool:
    """_is_negated 加后置「（已经）没有了/没了」否定（发热词专用）。

    孕产期出血路径不能用后置否定（出血已停仍需排查宫外孕），但
    「发烧没有了」是明确的当前无发热（第一百轮 [1] 的取舍只应
    作用于出血路径，第一百零一轮 [6]）。
    """
    if _trailing_negation_covers(suffix):
        return True
    return _is_negated(prefix, suffix)

#: 胸痛族的插入修饰变体：胸口有点疼/胸前区隐隐作痛/心口一阵一阵疼。
#: 精确子串表无法覆盖部位词与疼/痛之间的副词，单独用受控正则兜底
#: （第一百零一轮 [1]）
_CHEST_PAIN_VARIANT_RE = re.compile(
    r"(?:胸腔|胸口|胸前区|心前区|心口|胸部|胸骨后|胸骨|胸)"
    r"(?:有一点点|有点点|有点|有些|有一点|一点点|一丝|轻微|隐隐|隐|中间|中部|"
    # 裸「有」：「胸口有压迫感/胸口有明显压迫感」是缺血等价主诉；
    # 「胸口没有压迫感」的「没」在「有」之前，不会命中
    # （第一百六十九轮 [2]）
    r"有|"
    # 中心性/正中部位写法与 X性/X样 后缀（胸部正中疼痛/胸骨中段疼
    # 痛/心前区压榨性疼痛/心口处疼/胸口压迫感）（第一百零三轮
    # [1][2]）
    r"正中|正中间|中央|正中央|中段|中下段|中线|处|位置|上方|"
    # 方向限定：胸部正中偏左/胸骨中段偏右疼痛同样是中心性胸痛
    # （第一百零四轮 [5]）
    r"偏左|偏右|偏上|偏下|左侧|右侧|左边|右边|"
    r"像被|跟被|像|跟|如|似|窝|压|了|块|石头|重物|大石|"
    r"压迫|压着|烧灼|绞窄|紧缩|"
    r"一阵一阵|一阵阵|一阵|持续性|阵发性|针刺样|针刺|针扎|"
    r"刀割样|刀割|撕裂样|撕裂|绞着|扯着|放射|特别|明显|一直|"
    r"持续|总是?|老是|经常|突然|剧烈|剧|很|好|较|稍微|略|发|"
    r"还(?:是)?|又|再|反复|常常|时不时|仍然|仍旧|依旧|"
    # 「一活动胸口就疼」「深呼吸时胸口就疼」「胸口又开始疼了」：
    # 部位与疼/痛之间的就/开始等副词同样是常见语序
    # （第一百六十三轮 [1]）
    r"就|便|开始|立刻|马上|"
    r"胀|闷|钝|刺|绞|压榨|揪着|作|地|得|一样|似的|性|样|的)*"
    # 压迫感/压榨感/紧缩感等无「疼/痛」的缺血等价主诉；
    # 「的/一样」修饰（胸口一阵阵的疼/撕裂样的疼痛）同样命中
    # （第一百零七轮 [2]）
    r"(?:疼|痛|压迫感|压榨感|紧缩感)"
)

#: 呼吸困难的插入修饰变体：呼吸很困难/呼吸越来越困难/呼吸明显费力
#: （第一百四十七轮 [2]）
_DYSPNEA_VARIANT_RE = re.compile(
    r"呼吸(?:很|非常|特别|越来越|有点|明显|极度|十分|比较|尤其|也|都|"
    r"有些|有点点)?\s*(?:困难|费力|吃力|费劲|急促|不畅)"
)

#: 第187轮 [1]：字面含否定字、实为阳性急症的表述（无法呼吸/说不出话/
#: 没有意识/没有反应…）。第186轮只把它们用于科普问句剥离，未接入
#: detect_red_flags，单独出现时呼吸衰竭/卒中/意识障碍主诉漏报急症。
#: 否定字在匹配区内表达的是「做不到」的阳性语义，不能再当作否定；
#: 第187轮复核 [3][11]：收紧日常语义——「没有意识到/无意识地/
#: 没有反应过来」是叙述表达，「吃药/退烧药没有反应」「发消息没有
#: 回应」是疗效/通讯语境，都不是意识或应答丧失。
_ACUTE_DYSPNEA_NEGATOR_RE = re.compile(
    r"无法(?:呼吸|喘气)|不能(?:呼吸|喘气)|呼吸不了|呼吸不过来|"
    r"呼吸不上来|喘不了气|喘不过来(?:气)?|"
    # 第189轮 [4]：生命体征缺失（没有呼吸/无呼吸/呼吸停止/骤停）
    # 第189轮复核 [3][10]：排除系统/道/衰竭/窘迫/音/机/暂停等
    # 复合词，避免「没有呼吸系统疾病」等真否定被当急症
    r"(?:没有?|无)呼吸(?!急促|加快|增快|过快|困难|费力|不畅|顺畅|"
    r"均匀|道|系统|衰竭|窘迫|音|机|暂停|感染|内科|科|功能|监测|"
    r"支持|症状|疾病|病史|问题|异常|不适|不舒服|障碍|"
    # 第190轮 [6]：常见阴性补语（没有呼吸变快/加速/性酸中毒）
    r"变快|加速|变慢|性|费力|慢)|"
    r"呼吸(?:已)?(?:停止|骤停)|呼吸心跳骤停"
)
_ACUTE_SPEECH_NEGATOR_RE = re.compile(
    r"说不出话来?|说不出话|说不了话|讲不出话|讲不了话|"
    r"说不出声|(?:无法|不能|没法)(?:说话|发声|出声|言语)|"
    r"不能言语"
)
_ACUTE_CONSCIOUSNESS_NEGATOR_RE = re.compile(
    # 第190轮 [6]：负向前瞻补齐常见阴性补语（意识改变/水平下降/混乱/受损）
    r"(?:没有?|无)意识(?!到|地|模糊|不清|障碍|丧失|异常|恢复|清醒|"
    r"改变|变化|水平|混乱|受损|下降|减退)|"
    r"失去(?:了)?意识|"
    # 第189轮 [4]：心跳/脉搏缺失与心跳骤停同属意识丧失类急症
    # 第189轮复核 [3][10]：排除血氧/仪/监测/感觉/骤停/病史等
    r"(?:没有?|无)(?:心跳|脉搏)(?!加快|增快|过快|过速|太快|快|慢|"
    r"加速|"
    r"过缓|不齐|不规则|有力|无力|血氧|仪|监测|设备|机器|感觉|"
    r"骤停|停止|疾病|病史|问题|异常|不适)|"
    r"摸不到(?:脉搏|心跳)|"
    r"心跳(?:已)?(?:停止|骤停)"
)
_ACUTE_RESPONSE_NEGATOR_RE = re.compile(
    r"(?:没有?|无)反应(?!迟钝|慢|减退|低下|变慢|变差|过)|"
    r"(?:没有?|无)回应"
)
#: 第187轮复核 [3][11]：「叫/喊/拍打…没有反应」是应答丧失语境；
#: 「吃/用退烧药…没有反应」是疗效描述，「发消息…没有回应」是通讯语境
_ACUTE_CALL_CONTEXT_RE = re.compile(
    r"(?:喊|叫|呼唤|呼叫|拍打?|摇|刺激)[^，。；]{0,6}$"
)
#: 第190轮复核 [1]：匹配前后窗口内出现叫应/疼痛刺激后无应答的线索，
#: 即使前缀命中原有治疗/接种语境也按意识改变急症处理
_ACUTE_UNRESPONSIVE_NEAR_RE = re.compile(
    r"(?:喊|叫|呼唤|呼叫|拍打?|摇|掐|弹足底|弹脚心|刺激|按压)"
    r"[^，。；]{0,6}?(?:没反应|没有反应|无反应|也不?应|不应|没应声|"
    r"没应|不醒|无应答)"
)
_ACUTE_TREATMENT_CONTEXT_RE = re.compile(
    r"(?:吃药|用药|服药|药物|退烧药|退热药|止痛药|抗生素|消炎药|"
    r"降压药|药|打针|输液|治疗|处理|冷敷|热敷|物理降温|雾化|"
    # 第190轮 [7]：接种/注射后的「没有反应」是疗效/接种反应语境
    r"疫苗|接种|预防针|打(?:完|过|了)?针|注射|"
    r"吃了|喝了|服了|用了|打了)[^，。；]{0,4}$"
)
_ACUTE_MESSAGE_CONTEXT_RE = re.compile(
    r"(?:发消息|消息|微信|短信|电话|邮件|联系|回复|发信息|发微信|"
    r"发邮件)[^，。；]{0,4}$"
)
#: 第188轮 [8]：句级通讯语境（「我给他发消息，他没回应」「他没回应
#: 我消息」），不再只看匹配前的同分句前缀
_ACUTE_MESSAGE_WORDS_RE = re.compile(
    r"发消息|消息|微信|短信|电话|邮件|联系|回复|发信息|发微信|发邮件|"
    r"朋友圈|语音通话|视频通话"
)
#: 第188轮 [8]：儿童发育语境的「还不能说话」不是急性言语不清；
#: 必须同时有儿童词与发育/年龄线索，且无急性起病修饰
_ACUTE_DEV_SPEECH_CONTEXT_RE = re.compile(
    r"(?:正常吗|正常不|正常么|正常嘛|还不会|不会说话?|说话晚|发育|"
    r"多大会|多大才|几岁|什么时候会|会不会说|语言迟缓|迟迟不)"
)
_ACUTE_CHILD_WORD_RE = re.compile(
    r"(?:宝宝|孩子|小孩|娃|儿子|女儿|婴儿|幼儿|患儿|儿童)"
)
_ACUTE_SHORT_AGE_RE = re.compile(
    r"(?:\d+|[一二两三四五六七八九十]+)\s*(?:岁|个月|月龄|周岁)"
)
#: 第190轮 [16]：成人失语主语只认紧接言语不能的「我（现在/也/…）」，
#: 「我担心/我一直在想宝宝…」中的「我」是家长叙述者
_ADULT_SPEECH_SUBJECT_RE = re.compile(
    r"我(?!家|们|的?(?:宝宝|孩子|儿子|女儿|娃))"
    # 第190轮复核 [5]：排除家长心理/转述动词（我担心宝宝不能说话），
    # 其余任意有界修饰语（今天/最近/一直不能说话）都算成人失语主语
    r"(?![^，。；]{0,4}?(?:担心|害怕|怕|觉得|以为|认为|怀疑|希望|"
    r"听说|发现|记得|知道|告诉|难过|焦虑|着急|纠结|想问|请教))"
    r"[^，。；]{0,6}?"
    r"(?:不能|无法|没法|不会|说不了|讲不了|说不出|讲不出)"
)
#: 第188轮复核 [1]：急性起病/外伤/异物等事件词——出现这些线索时
#: 儿童「不能说话」不是发育性良性语境（复核 [2][4]）
_ACUTE_SUDDEN_ONSET_RE = re.compile(
    r"(?:突然|忽然|刚刚|刚才|一下子|立刻|马上|突发|越来越|今早|今晨|"
    r"摔|跌|撞|磕|砸|掉下|坠落|坠床|烫|误吞|吞了|吞下|呛|卡住|卡到|"
    r"异物|受伤|被压|高热|发烧|发热|抽|惊厥|溺水|触电|中毒|车祸|"
    r"后不能|后无法|后说不出|以后不能|之后不能|病后)"
)
#: 第188轮 [8]：具体药名/剂型的疗效语境（吃布洛芬/喝美林/对青霉素
#: 没有反应）与「退烧药没有反应」同口径。
#: 第188轮复核 [1]：不再用任意拉丁词/裸「X片」通配，避免把
#: 「做CPR后没有反应」「拍片子后没有反应」误当疗效语境
_ACUTE_DRUG_NAME_RE = re.compile(
    r"(?:布洛芬|美林|泰诺林|对乙酰氨基酚|扑热息痛|阿司匹林|"
    r"青霉素|阿莫西林|头孢|阿奇霉素|红霉素|克林霉素|甲硝唑|"
    r"氯雷他定|西替利嗪|奥美拉唑|蒙脱石|益生菌|"
    r"片剂|胶囊|颗粒|口服液|糖浆|混悬液|滴剂|栓剂|注射液|软膏|"
    r"喷雾剂|散剂|药水|含片|滴丸)[^，。；]{0,4}$"
)
#: 第188轮复核 [1][3]：通讯语义豁免只认「回应」直接受消息宾语
#: 支配或「给患者发消息/联系」后的裸「没回应」分句；呼救电话、
#: 倒地/昏迷/拍打叫喊等体征语境仍按意识改变处理
_ACUTE_RESPONSE_SUFFIX_MSG_RE = re.compile(
    r"^\s*[我你他她]?\s*的?\s*(?:消息|信息|微信|短信|电话|邮件|"
    r"朋友圈|语音|视频|回执|回复)"
)
_ACUTE_DIRECTED_MESSAGE_RE = re.compile(
    r"发消息|发微信|发短信|发信息|发邮件|打电话|视频通话|语音通话|"
    r"联系|微信|短信|邮件"
)
_ACUTE_STATE_CUE_RE = re.compile(
    r"倒|躺|晕|昏|摔|跌|撞|抽|吐|喘|呼吸|叫不|喊不|拍|摇|掐|扶|"
    r"急救|120|救护车|CPR|意识|醒|没气|心跳"
)


def _clause_around(text: str, start: int, end: int) -> str:
    """第188轮复核：返回匹配所在分句（含匹配本身，逗号即分句边界）。"""
    left = start
    while left > 0 and text[left - 1] not in "，。；！？,.!?;\n":
        left -= 1
    right = end
    while right < len(text) and text[right] not in "，。；！？,.!?;\n":
        right += 1
    return text[left:right]


def _acute_message_exempt(raw: str, match, prefix: str) -> bool:
    """第188轮复核 [1][3]：「没回应」是否属于通讯语境。"""
    if "回应" not in match.group(0):
        return False
    # 1) 「没回应我消息」：后缀紧跟消息类宾语
    suffix = _clause_suffix(raw, match.end())
    if _ACUTE_RESPONSE_SUFFIX_MSG_RE.match(suffix):
        return True
    # 2) 同分句前缀直接是「发消息/微信…没有回应」
    if _ACUTE_MESSAGE_CONTEXT_RE.search(prefix):
        return True
    # 3) 「我给他发消息，他没回应」：前一分句是发消息且当前分句
    #    没有倒地/昏迷/呼救等体征语境
    clause = _clause_around(raw, match.start(), match.end())
    if _ACUTE_STATE_CUE_RE.search(clause):
        return False
    clause_left = match.start()
    while clause_left > 0 and raw[clause_left - 1] not in "，。；！？,.!?;\n":
        clause_left -= 1
    if clause_left <= 0:
        return False
    delim = raw[clause_left - 1]
    if delim not in "，,":
        return False
    prev_end = clause_left - 1
    prev_left = prev_end
    while prev_left > 0 and raw[prev_left - 1] not in "，。；！？,.!?;\n":
        prev_left -= 1
    prev_clause = raw[prev_left:prev_end]
    if not _ACUTE_DIRECTED_MESSAGE_RE.search(prev_clause):
        return False
    if _ACUTE_CALL_CONTEXT_RE.search(prev_clause) or re.search(
        r"喊|叫", prev_clause
    ):
        # 「我打电话叫他，他没回应」是呼叫语境
        return False
    return True


#: 第189轮 [9]：事件前的否定/劝阻词（没有发烧/没有抽搐过/没摔过…）
_ACUTE_ONSET_NEGATED_PREFIX_RE = re.compile(
    # 第189轮复核 [1]：「不小心」是正向前缀，不能把其中的「小心」
    # 当作劝阻词（不小心吞了硬币仍须取消发育豁免）
    r"(?:没有|没|无|未|不曾|不|否认|非|别|勿|避免|防止?|(?<!不)小心)\s*"
    r"(?:(?:再|曾|过|出现|发生|有|任何|明显)\s*)*$"
)


#: 第190轮 [16]：别分句里只有这些具体外伤/异物/中毒事件才取消儿童
#: 发育豁免；时间副词（刚才/突然）与「昨天发烧」等别句叙述不算
_ACUTE_CROSS_CLAUSE_EVENT_TERMS = frozenset({
    "摔", "跌", "撞", "磕", "砸", "掉下", "坠落", "坠床", "烫", "误吞",
    "吞了", "吞下", "呛", "卡住", "卡到", "异物", "受伤", "被压", "抽",
    "惊厥", "溺水", "触电", "中毒", "车祸",
    # 第190轮复核 [6]：急性功能丧失/进行性恶化线索跨分句同样取消豁免
    "后不能", "后无法", "后说不出", "以后不能", "之后不能", "病后",
    "越来越",
})


def _acute_onset_present(raw: str, clause: str = "") -> bool:
    """第189轮 [9]：文本中是否有真实（非否定、非检查）急性事件线索。

    第188轮的整段子串搜索会把「没有发烧」「抽血检查」「没有抽搐过」
    「没有摔过」误当急性起病事件并取消儿童发育豁免。
    第190轮 [16]：给出匹配所在分句时，别分句只认具体外伤/异物/中毒
    事件，家属担忧叙述里的「刚才」与别句「昨天发烧」不再取消豁免。"""
    for match in _ACUTE_SUDDEN_ONSET_RE.finditer(raw):
        term = match.group(0)
        if term == "抽":
            # 第191轮 [17]：窗口扩到 5 字符，覆盖「抽了个血/抽了一管血/
            # 抽了两管血」等抽血检查量词写法
            after = raw[match.end(): match.end() + 5]
            if re.match(
                r"^(?:血|(?:了|过|掉)?(?:[个支管针瓶]|"
                r"[0-9一二两三四五六七八九十半几]+[个支管针瓶]?)?"
                r"(?:个|支|管|针|瓶)?(?:的)?血)",
                after,
            ):
                # 抽血/抽个血/抽了血是检查不是抽搐
                continue
        prefix = raw[max(0, match.start() - 10): match.start()]
        cut = -1
        for ch in "，。；！？,.!?;\n":
            pos = prefix.rfind(ch)
            if pos > cut:
                cut = pos
        if cut >= 0:
            prefix = prefix[cut + 1:]
        if _ACUTE_ONSET_NEGATED_PREFIX_RE.search(prefix):
            continue
        if clause and term not in _ACUTE_CROSS_CLAUSE_EVENT_TERMS:
            onset_clause = _clause_around(raw, match.start(), match.end())
            if onset_clause != clause:
                continue
        return True
    return False


def _speech_dev_benign(raw: str, match) -> bool:
    """第188轮 [8]：儿童发育语境的「还不能说话」按非急症处理。

    第188轮复核 [2][4]：儿童词/年龄/发育线索必须与匹配同分句，
    分句内有成人主语「我」或急性外伤/异物/起病事件时不豁免。
    第190轮 [16]：「我担心/我觉得/我一直」等家长心理动词不是成人
    失语主语；急性事件线索按分句区分（见 _acute_onset_present）。"""
    matched = match.group(0)
    if not re.fullmatch(
        r"(?:无法|不能|没法)(?:说话|发声|出声|言语)", matched
    ):
        # 「说不出话/说不了话/讲不出话」等仍是急性失语
        return False
    clause = _clause_around(raw, match.start(), match.end())
    # 第189轮 [9]：只认真实（非否定、非检查）的急性事件线索
    if _acute_onset_present(raw, clause):
        return False
    if not _ACUTE_CHILD_WORD_RE.search(clause):
        return False
    # 第190轮 [16]：只有「我（现在/也/…）不能说话」这类成人失语才
    # 取消发育豁免；「我很担心宝宝两岁还不能说话」的「我」是家长
    if _ADULT_SPEECH_SUBJECT_RE.search(clause):
        return False
    return bool(
        _ACUTE_DEV_SPEECH_CONTEXT_RE.search(clause)
        or _ACUTE_SHORT_AGE_RE.search(clause)
    )


def _acute_negator_symptom_hits(text: str) -> List[str]:
    """第187轮 [1]：返回含否定字面的阳性急症表述对应的红旗标签。"""
    raw = str(text or "")
    if not raw:
        return []
    hits: List[str] = []

    def _positive(match) -> bool:
        prefix = _clause_prefix(raw, match.start())
        end = match.end()
        suffix = _clause_suffix(raw, end)
        return not _is_negated(prefix, suffix) and not (
            _trailing_negation_in_clause(raw, end, prefix)
        )

    for match in _ACUTE_DYSPNEA_NEGATOR_RE.finditer(raw):
        if _positive(match):
            hits.append("呼吸困难")
            break
    for match in _ACUTE_SPEECH_NEGATOR_RE.finditer(raw):
        if not _positive(match):
            continue
        if _speech_dev_benign(raw, match):
            # 第188轮 [8]：宝宝两岁还不能说话正常吗
            continue
        hits.append("言语不清")
        break
    for match in _ACUTE_CONSCIOUSNESS_NEGATOR_RE.finditer(raw):
        if _positive(match):
            hits.append("意识改变")
            break
    if "意识改变" not in hits:
        for match in _ACUTE_RESPONSE_NEGATOR_RE.finditer(raw):
            if not _positive(match):
                continue
            prefix = _clause_prefix(raw, match.start())
            if _ACUTE_CALL_CONTEXT_RE.search(prefix):
                hits.append("意识改变")
                break
            # 第190轮复核 [1]：接种/疗效语境只豁免单纯的「没有反应」，
            # 若附近有叫他也不应/掐他没反应等无应答证据仍按急症处理
            near_window = raw[
                max(0, match.start() - 8): match.end() + 24
            ]
            if _ACUTE_UNRESPONSIVE_NEAR_RE.search(near_window):
                hits.append("意识改变")
                break
            if (
                _ACUTE_TREATMENT_CONTEXT_RE.search(prefix)
                or _ACUTE_MESSAGE_CONTEXT_RE.search(prefix)
            ):
                continue
            # 第188轮 [8]：具体药名疗效语境与整句通讯语境同样豁免
            if _ACUTE_DRUG_NAME_RE.search(prefix):
                continue
            if _acute_message_exempt(raw, match, prefix):
                continue
            hits.append("意识改变")
            break
    return hits

#: 颅内出血诊断名的容错匹配：脑干/脑室/基底节/硬膜外/量词插入。
#: 裸「脑」排除头皮部位词（脑袋/脑门/后脑勺），否则抗凝+头外伤主诉
#: 会被误当颅内病名（第一百五十六轮 [2]）
_HEMORRHAGE_DIAGNOSIS_VARIANT_RE = re.compile(
    r"(?:脑(?!袋|门|勺|壳|皮)|脑内|颅内|脑干|脑室|小脑|基底节|丘脑|"
    r"硬膜下|硬膜外|硬膜|蛛网膜下腔)[^，。；,.!?！？\n]{0,4}(?:出血|血肿)"
)

#: 呕血/咯血的口语量词变体：吐了一口血/咳出一口血/咯了两口血。
#: 精确子串（呕血/吐血/咯血/咳血）无法覆盖中间插入的量词
#: （第一百五十三轮 [3]）
_HEMORRHAGE_VARIANT_RE = re.compile(
    r"(?P<verb>吐|呕|咯|咳)(?:(?:出|了|过)+(?:来)?|起来)?\s*"
    # 好/不少/一点点等口语量词同样是出血描述
    # （吐了好多血/咳出一点点血，第一百五十六轮 [3]；「出来」
    # 方向补语：吐出来好多血，第一百五十七轮 [6]）
    r"(?:[0-9一二两三四五六七八九十半]+|好几|好些|好多|很多|不少|"
    r"大量|一点点|一些|点)?\s*"
    r"(?:[大小]?口|次|点|些)?\s*"
    # 量词与「血」之间允许 鲜/大 等修饰（吐了一口鲜血/咳出两口鲜血
    # /吐了一大口血，第一百五十四轮 [4]）
    r"(?:鲜|大|红|暗|量|很多|大量)?\s*血"
)

#: 口语惊厥变体：抽风/抽过去了/抽起来了/抽了几分钟/孩子抽了，
#: 以及口吐白沫；翻白眼需与抽搐/意识语境共现才按惊厥
#: （第一百五十七轮 [2]）
_SEIZURE_VARIANT_RE = re.compile(
    r"抽风(?!机|扇|口|险|采)"
    r"|抽(?:了)?过去(?:了)?"
    r"|抽(?:了)?起来(?:了)?"
    r"|抽(?:了|过)(?=\s*(?:[0-9一二两三四五六七八九十半几]+|好几|几)"
    r"\s*(?:秒|分钟|分|小时|次|回|下|阵|会儿))"
    # 抽血/抽烟/抽奖/抽签/抽身/抽空/抽筋等非惊厥表述排除
    # （第一百五十七轮 [2]、第一百五十八轮 [7][13]）
    r"(?![^，。；\n]{0,4}(?:血|烟|纸|牌|签|奖|查|身|空|时|动|屉|水|筋))"
    r"|抽了(?=\s*(?:[，。；,.!?！？\n]|$))"
    r"|口吐白沫"
)

#: 卒中口语变体：嘴角歪/嘴巴有点歪/半边身子动不了/说话有点不清楚；
#: 精确短语表只有连续子串，插入修饰即失配（第一百六十七轮 [1]）；
#: 间隔单独成组，供匹配区内否定过滤（嘴角没歪/半边身子没有麻木）
#: （第一百六十八轮 [4][10]）
_STROKE_VARIANT_RE = re.compile(
    r"(?P<mouth>(?:口角|嘴角|嘴巴|嘴|脸)"
    r"(?P<mouth_gap>[^，。；,.!?！？\n]{0,5}?)(?:歪|偏斜|斜))"
    r"|(?P<limb>(?:半边身子|半身|一侧身子|半边身体|半个身子|半边手脚|"
    r"一侧肢体|单侧肢体|一侧手脚|单侧手脚|"
    # 左右侧写法：左侧肢体无力/右边身子发麻/左胳膊没力气；
    # 腿/手/下肢同样常见（第一百七十一轮 [4]、第一百七十二轮 [5]）
    r"左侧肢体|右侧肢体|左侧手脚|右侧手脚|左边身子|右边身子|"
    r"左胳膊|右胳膊|左腿|右腿|左手|右手|左下肢|右下肢|"
    r"左侧下肢|右侧下肢|左上肢|右上肢|单侧下肢|单侧上肢|"
    r"左脚|右脚|左臂|右臂|左侧上下肢|右侧上下肢|"
    # 第191轮 [1]：「左边胳膊/左边手/左边腿」等带「边/侧」的
    # 组合写法同样是最常见的卒中口语描述
    r"左边胳膊|右边胳膊|左边手臂|右边手臂|左边手|右边手|"
    r"左边腿|右边腿|左边脚|右边脚|左侧胳膊|右侧胳膊|"
    r"左侧手臂|右侧手臂|左侧手|右侧手|左侧腿|右侧腿|"
    r"左侧脚|右侧脚|左边臂|右边臂|"
    # 第195轮 [1]：「一边手脚无力/偏侧肢体无力/右边身体发麻」等常见
    # 口语的单侧写法同样按卒中样单侧肢体无力处理
    # 第195轮复核 [5]：「一边手」排除手机/手术等构词；「一边…一边…」
    # 连词句式在匹配循环中用 _stroke_conjunction_limb_skip 跳过
    r"一边手脚|一边手(?!机|术|洗|续|段|动(?!不了|弹不得|不动)|册|感|艺|表)|"
    r"一边脚|一边胳膊|一边手臂|一边腿|一边身子|一边身体|一边肢体|"
    r"偏侧肢体|偏侧手脚|偏侧身体|偏侧身子|左边身体|右边身体|"
    # 第196轮 [7]：「左/右侧身体」「一侧身体」等「侧」系单侧写法补齐
    r"左侧身体|右侧身体|一侧身体|单侧身体|左半边身体|右半边身体|"
    r"左侧身子|右侧身子)"
    r"(?P<limb_gap>[^，。；,.!?！？\n]{0,5}?)"
    # 口语描述词：无力/没力气/使不上劲/不听使唤（第一百七十轮 [1]）；
    # 「没有力气/不听使唤」自带否定字但这里是谓语而非间隔，不会被
    # _stroke_gap_negated 误判
    r"(?:动不了|不能动|动弹不得|没知觉|麻木|发麻|无力|没力气|"
    r"没有力气|乏力|没劲|发软|使不上劲|抬不起来|不好使|不听使唤))"
    # 第191轮 [1]：「讲话」同「说话」；「不太清楚/不很清楚/不太利索」
    # 的间隔不能把「不」当否定吞掉；「说不清楚话/讲不清楚话」口语
    # 同样按言语不清处理。第191轮复核 [2]：尾字「话」后必须是边界
    # 或语气/谓词续接，不能把「话费/话剧/话梅/话务员」等复合词
    # 前缀误判为言语不清
    # 第192轮 [19]：「不流利/不流畅/吐字不清」与「不利索/不清楚」同义
    r"|(?P<speech>(?:(?:说话|讲话|言语|口齿|吐字)"
    r"(?P<speech_gap>[^，。；,.!?！？\n]{0,5}?)"
    r"(?:不太清楚|不很清楚|不大清楚|不太利索|不太流利|不流利|"
    r"不太流畅|不流畅|不清楚|不清|含糊|"
    r"不利索|大舌头)"
    r"|(?:说|讲)(?:话|起话来?)?不(?:太|大|很)?清楚话"
    r"(?=$|[，。；,.!?！？\s]|[了啦呀啊呢吗得都也还已好])))"
)

#: 间隔里的「不/无」未必是否定：忍不住/不自主/无故是真实卒中描述
#: 的一部分（第一百六十九轮 [5]）
_STROKE_GAP_INFIX_RE = re.compile(
    r"(?:忍不住|不禁|不由得|不自主|不由自主|不自觉|不停(?:地)?|"
    r"不断|不听使唤|无缘无故|无故|毫无征兆|"
    # 控制不住/不受控制/无法控制/止不住 同样是真实描述
    # （第一百七十轮 [5]）
    r"控制不住|不受控制|无法控制|止不住)"
)
_STROKE_GAP_NEG_RE = re.compile(r"(?:没|未|无|不)")


def _stroke_gap_negated(gap: str) -> bool:
    """匹配区间隔是否含真实否定（先剥离描述性「不/无」短语）。"""
    if not gap:
        return False
    return _STROKE_GAP_NEG_RE.search(
        _STROKE_GAP_INFIX_RE.sub("", gap)
    ) is not None


#: 第196轮 [1]：连词「一边」与当前「一边」之间出现的新起句/突发线索
#: 第196轮复核 [6]：「结果」排除 检查/化验结果 等名词；「现在/目前」
#: 后接「的」不算；补 然后/接着/之后/过了一会 等顺承词
#: 第197轮 [22]：「结果」移出本正则，改由 _stroke_conjunction_new_event
#: 判断是否为句间转折（等结果/复查结果/CT结果 等名词短语不算新起句）
_STROKE_CONJUNCTION_NEW_EVENT_RE = re.compile(
    r"突然|忽然|猛然|骤然|猛地|突然之间|忽然间|刚刚|刚才|"
    r"这时|此时|那时|后来|现在(?!的)|目前(?!的)|随后|"
    r"然后|紧接着|接着|之后|过了一阵|过了一会儿|过了一会|"
    r"没过多久|没多久|下一秒|不久后"
)
#: 第197轮 [22]：「结果」前紧邻的名词修饰（等结果/复查结果/CT结果/出结果）
#: 第197轮复核 [7]：补 说/讲（听医生说结果等转述修饰）
_STROKE_RESULT_NOUN_PREFIX_RE = re.compile(
    r"(?:等|看|出|查|取|拿|测|验|检|听|问|说|讲|复查|检查|化验|"
    r"检测|报告|测试|筛查|体检|血检|孕检|产检|CT|ct|核磁|彩超|B超|"
    r"b超|心电图|胃镜|肠镜|胸片|血常规|尿常规|影像|病理|穿刺|基因|"
    r"结果)[^，。；,.!?！？\n]{0,2}$"
)


def _stroke_conjunction_new_event(segment: str) -> bool:
    """第197轮 [22]、复核 [7]：连词句段内是否出现新起句/突发线索。

    「结果」只在作句间转折顺承（前面不是 等/看/复查/CT 等名词修饰）
    时才算新事件；「一边等结果一边腿发软」是普通名词短语。
    扫描后续「结果」时前缀不跨过上一个「结果」：连续「等结果结果」
    的第二个「结果」按句间转折处理。
    """
    text = str(segment or "")
    if _STROKE_CONJUNCTION_NEW_EVENT_RE.search(text):
        return True
    start = 0
    last_end = 0
    while True:
        idx = text.find("结果", start)
        if idx == -1:
            return False
        prefix = text[max(last_end, idx - 6):idx]
        if _STROKE_RESULT_NOUN_PREFIX_RE.search(prefix) is None:
            return True
        last_end = idx + 2
        start = idx + 2


def _stroke_conjunction_limb_skip(text: str, variant, kind: str) -> bool:
    """第195轮复核 [5]：连词句式「一边…一边…」中的一侧不是单侧肢体。

    「一边吃饭一边腿发软」「一边看视频一边手发麻」命中的是后一个
    「一边」，同分句前面已有另一个「一边」时应跳过。
    第196轮 [1]：前一个「一边」与当前「一边」之间出现突发/新的时间
    线索（一边吃饭，突然一边手发麻）是新起句而非连词并列，不能跳过。
    """
    if kind != "limb":
        return False
    limb = variant.groupdict().get("limb") or ""
    if not limb.startswith("一边"):
        return False
    # 第195轮复核二 [7]：回看至句末标点（允许逗号/分号分隔的连词句式
    # 「一边吃饭，一边腿发软」），句内前文已有「一边」时跳过
    window = text[max(0, variant.start() - 40):variant.start()]
    boundary = max(
        (window.rfind(ch) for ch in "。！？!?\n"), default=-1
    )
    window = window[boundary + 1:]
    match = re.search(r"一边[^。！？!?]{0,20}$", window)
    if match is None:
        return False
    if _stroke_conjunction_new_event(window[match.start():]):
        return False
    return True

#: 胸部压榨感/闷痛的修饰变体（胸口像压了块石头）不在此处理：
#: 只兜底「部位+修饰+疼/痛」，避免与其它规则混淆
#: 出现这些词时，同一句里的「出血」按孕产期出血处理
PREGNANCY_TERMS = (
    "怀孕", "孕期", "妊娠", "产妇", "产后", "孕妇", "孕产妇",
    "早孕", "中孕", "晚孕", "孕早期", "孕中期", "孕晚期",
    # 同义常用写法（第一百七十二轮 [2]）
    "孕初期", "孕后期", "孕末期", "孕早中期",
    # 「孕中晚期」两个写法（第一百七十三轮 [12]）
    "孕中晚期", "孕中后期",
    "产前", "待产", "临产", "预产期", "足月",
    # 明确的妊娠相关表述：宫外孕/孕吐/产检等出现出血时同样是
    # 产科急症高风险场景
    "宫外孕", "异位妊娠", "孕吐", "孕检", "产检", "葡萄胎",
    "难免流产", "先兆流产", "胎停", "胎停育", "稽留流产",
    # IVF/人工授精语境：移植后出血同样是妊娠未确认状态，宫外孕
    # 风险按孕产期出血评估（第一百零三轮 [4]）；「试管婴儿移植」
    # 是同一场景的常见写法人称（第一百零四轮 [6]）
    "试管移植", "胚胎移植", "囊胚移植", "冻胚移植", "鲜胚移植",
    "胚胎植入", "囊胚植入", "人工授精", "试管婴儿移植",
    # 口语「怀上了/刚怀上/怀着孕」（第一百四十八轮 [3]）
    "怀上", "怀着孕",
)
#: 「剖宫产术后N天/剖宫产术后（无天数）/刚做完剖宫产」都是近期产科
#: 状态；「剖宫产5年了/剖宫产术后5年」是既往史，不算当前妊娠
_CAESAREAN_RECENT_RE = re.compile(
    r"(?:剖宫产|剖腹产)(?:术后)?\s*"
    r"(?:(?:第|已|已经|满|已满|刚|才|二胎|二宝|老二|双胞胎)\s*)*"
    r"(?:(?:[0-9一二两三四五六七八九十半几]+|几)\s*(?:多|来)?\s*"
    r"(?:个)?\s*(?:多|来|半)?\s*(?:天|周|星期|礼拜)|"
    r"(?:[1-9]|1[01]|[一二两三四五六七八九十半]|俩)\s*(?:个)?\s*"
    r"(?:多|来|半)?\s*个?\s*月|半年|(?:刚)?满月)"
    r"|(?:剖宫产|剖腹产)\s*(?:手术)?\s*"
    r"(?:之后|以后|术后|后|刚做完|做完|刚手术)"
    r"(?!\s*(?:(?:已|已经|都|快|近|将近|已有?|已?满(?:了)?)\s*)?"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年))"
    r"|(?:刚|刚刚|最近|前两天|前几天)\s*(?:做完|做了)?\s*(?:剖宫产|剖腹产)"
    # 时间前置语序：「今天/昨天/这周/半个月前/一个多月前/两周半前 +
    # 剖宫产」同样是近期产科状态（第一百零四轮 [2]、第一百零五轮
    # [4]）；年单位与 ≥12 个月属既往史，由 _PAST_OBSTETRIC_YEARS 剥离
    r"|(?:今天|昨天|昨晚|前天|大前天|这周|本周|上周|上星期|上上星期|"
    r"上礼拜|上上礼拜|这礼拜|本礼拜|"
    r"上(?:个)?月|这(?:个)?月|本(?:个)?月|"
    r"(?:[0-9一二两三四五六七八九十百半几]+|几)\s*(?:多|来|半)?\s*"
    r"(?:个)?\s*(?:多|来|半)?\s*(?:天|日|周|星期|礼拜)(?:半)?\s*前|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:十[一]?|[一二两三四五六七八九半]|1[01]|[1-9])\s*个?\s*"
    r"(?:多|来|半)?\s*月(?:\s*多)?\s*前)\s*"
    r"(?:做(?:了)?|做的)?\s*(?:剖宫产|剖腹产)"
)
#: 顺产/自然分娩/月子/生完孩子等近期产后表述：产后出血风险仍高；
#: 「顺产5年」等明确年数属于既往史，不算当前孕产状态。
#: 年数判断用函数逐个匹配触发词，避免可选后缀回溯绕过负向前瞻。
_POSTPARTUM_TRIGGER_RE = re.compile(
    r"(?:顺产|自然分娩|生完(?:孩子|宝宝|娃)?|刚生完|生了(?:孩子|宝宝)?|"
    r"(?:刚|刚刚)(?:生产|分娩)(?:完|了)?|"
    r"(?:生产|分娩)(?:的)?(?:时候|时(?!间)|完|了|后)|"
    r"(?:剖宫产|剖腹产)(?:手术)?(?:时|的时候)|"
    r"生(?:孩子|宝宝|娃)(?:的)?(?:时候|时(?!间))|"
    r"(?<![花陌医卫学究发出产人女男再养])生(?:的)?(?:时候|时(?!间))|"
    r"生下(?:孩子|宝宝|娃)?|"
    # 月子期间/出月子/生孩子后 等常见近期产后表述（第九十五轮 [2]）
    r"坐月子|月子里|月子(?:期间|期|中)|"
    r"出(?:了)?月子|刚出(?:了)?月子|"
    r"生(?:孩子|宝宝|娃)(?:以)?后|"
    r"产褥期)"
)
_POSTPARTUM_YEARS_AFTER_RE = re.compile(
    r"^\s*(?:(?:已|已经|都|快|近|将近|已有?|已?满(?:了)?)\s*)?"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年|"
    r"(?:1[2-9]|[2-9][0-9])\s*个?月|十二\s*个?月|"
    r"十[二三四五六七八九]\s*个?月|"
    r"[二三四五六七八九]十[一二三四五六七八九]?\s*个?月)"
)


#: 触发词之前明确年数/去年（「3年前分娩时/去年生孩子的时候」）：
#: 属于既往产科史，不是当前孕产状态
_PAST_YEARS_BEFORE_TRIGGER_RE = re.compile(
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年前|去年|前年|"
    r"多年前|以前|之前)[^，。；]{0,8}$"
)


def _postpartum_recent_positive(text: str) -> bool:
    """是否为近期产后表述（明确年数视为既往史）。"""
    for match in _POSTPARTUM_TRIGGER_RE.finditer(text):
        prefix = text[:match.start()]
        if _PAST_YEARS_BEFORE_TRIGGER_RE.search(prefix):
            continue
        tail = text[match.end():match.end() + 14]
        # 「生完二胎三年了/生了二宝三年」：序数/宝宝词插在触发词
        # 与时长之间，先剥掉再判年数（第一百二十五轮 [1]）
        tail = re.sub(
            r"^\s*(?:二胎|二宝|老二|三胎|双胞胎|孩子|宝宝|娃)",
            "",
            tail,
        )
        if _POSTPARTUM_YEARS_AFTER_RE.search(tail):
            continue
        return True
    return False
#: 近期停经/月经推迟：妊娠可疑证据（「停经45天，阴道出血」是异位
#: 妊娠/先兆流产的典型组合）；绝经/停经多年不是妊娠（第八十四轮）
_AMENORRHEA_BASE_RE = re.compile(
    r"停经|闭经|月经推迟|月经推后|月经没来|月经未至|没来月经|"
    # 「没来大姨妈/没来例假」是最常见的停经口语；昵称前置时
    # 归一化只在后接月经线索时生效，这里直接补动词前置语序
    # （第一百六十九轮 [3]）
    r"没来(?:大姨妈|例假|姨妈|生理期|经期)|"
    r"大姨妈推迟|大姨妈没来|例假推迟|例假没来|"
    r"经期推迟|经期推后|经期没来|经期未至|"
    r"生理期推迟|生理期推后|生理期没来|生理期未至|"
    # 数量词插入的语序：月经两个月没来/例假迟了十天/月经晚了十天；
    # 经期/生理期是同一停经语义的标准说法（第一百零六轮 [2]、
    # 第一百零七轮 [7]）
    r"(?:月经|例假|大姨妈|姨妈|经期|生理期)[^，。；;,.!?！？\n]{0,6}?"
    r"(?:没(?:有)?来|未至|推迟|推后|晚了|迟了|超(?:了|过))"
    # 「上个月来月经，这个月没来」承接前一分句；「月经超了三天」
    # 同样算停经（第一百七十六轮 [3]）
    r"|这个?月(?:没(?:有)?来|推迟|推后|晚了|未至)"
)
_AMENORRHEA_YEARS_RE = re.compile(
    r"^\s*(?:已|已经|都|快|近|将近|有|已有|长达)?\s*"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?|好?多)\s*年"
)
_AMENORRHEA_NEGATED_RE = re.compile(
    r"(?:未|没有?|无|不是|否认|排除)\s*$|"
    r"史\s*[:：]?\s*(?:无|阴性|-)|"
    r"没有?怀孕|未怀孕|排除怀孕|不是怀孕"
)
_AMENORRHEA_PAST_RE = re.compile(
    r"(?:去年|前年|以前|之前|曾经|过去|多年前)"
)
#: 「姨妈没来/未至」后的亲戚义宾语（没来我家/打牌/逛街…）：
#: 停经识别与昵称归一化共用同一张表，避免两处口径漂移
#: （第一百七十八轮 [20]）
_AMENORRHEA_RELATIVE_OBJECTS = (
    r"复查|复诊|上班|上学|上课|考试|加班|出差|"
    r"回来|回家|回去|公司|学校|单位|医院|开会|"
    r"电话|手机|短信|消息|微信|视频|吃饭|早饭|午饭|"
    r"晚饭|吃酒|吃席|家里|家吃饭|串门|过来|看我|接我|"
    r"送我|聚会|过节|旅游|出门|我家|我们家|我这儿|"
    r"来玩|打牌|逛街|做客|参加|玩"
)


def _recent_amenorrhea_positive(text: str) -> bool:
    """是否为近期的停经/月经推迟（否定/既往/绝经/未孕除外）。"""
    for match in _AMENORRHEA_BASE_RE.finditer(text):
        clause_start = max(
            text.rfind(ch, 0, match.start())
            for ch in "，。；;,.!?！？\n"
        ) + 1
        ends = [
            pos for pos in (
                text.find(ch, match.end())
                for ch in "，。；;,.!?！？\n"
            ) if pos != -1
        ]
        clause_end = min(ends) if ends else len(text)
        before = text[clause_start:match.start()]
        after = text[match.end():clause_end]
        if _AMENORRHEA_NEGATED_RE.search(before):
            continue
        if _AMENORRHEA_NEGATED_RE.search(
            text[clause_start:min(len(text), clause_end + 12)]
        ):
            continue
        if _AMENORRHEA_PAST_RE.search(before[-8:]):
            continue
        tail = text[match.end():match.end() + 10]
        if _AMENORRHEA_YEARS_RE.match(tail):
            continue
        # 「月经超过十天还没干净」是经期延长/淋漓不尽，不是停经；
        # 只对「超了/超过」匹配生效——「月经推迟上班都没心思」里的
        # 上班是下一句谓语（第一百七十七轮 [11]、复核 [1]）
        matched = match.group(0)
        if (
            re.search(r"超(?:了|过)$", matched)
            and re.search(
                r"没(?:有)?干净|淋漓|不尽",
                text[match.end():clause_end],
            )
        ):
            continue
        # 「这个月没来复查」的宾语是复查；「姨妈没来吃饭/电话/
        # 家里」是亲戚义（第一百七十七轮 [4][11]，复核 [4]）
        if re.search(r"(?:没(?:有)?来|未至)$", matched) and re.match(
            r"\s*(?:" + _AMENORRHEA_RELATIVE_OBJECTS + r")",
            tail,
        ):
            continue
        prefix = text[max(0, match.start() - 4):match.start()]
        if re.search(r"绝经|更年期", prefix):
            continue
        return True
    return False


#: 其它明确的妊娠证据：验孕阳性、自然流产/流产了；血/尿 HCG 阳性、
#: 「两道杠/一深一浅」等口语写法；「自然流产史」是既往史，不算当前妊娠
#: 裸「试纸+阳性」的妊娠证据（排除非妊娠检测试纸）
_BARE_STRIP_EVIDENCE_RE = re.compile(
    r"试纸(?:呈|显示)?(?:阳性|弱阳性|浅阳性|两条杠|两道杠|双杠|一深一浅)"
)
#: 试纸后置「测的是新冠/查的排卵」这类检验对象说明
_NON_PREG_STRIP_TEST_RE = re.compile(
    r"(?:测|查|检测|化验)(?:的|出来)?(?:是|为)?"
    r"[^，。；;！!？?\n]{0,6}?"
    r"(?:新冠|冠状病毒|抗原|排卵|血糖|尿糖|甲流|乙流|流感|乙肝|"
    r"艾滋|丙肝|戊肝|核酸|毒品|幽门|潜血|大便|梅毒|HIV)",
    re.IGNORECASE,
)
_NON_PREG_STRIP_CROSS_RE = re.compile(
    r"新冠|冠状病毒|抗原|核酸|排卵|艾滋|丙肝|戊肝|梅毒|HIV"
    r"|(?:测|查|检测|化验)(?:了|过|的)?[^，。；;,.!?！？\n]{0,6}?"
    r"(?:血糖|尿糖|甲流|乙流|流感|乙肝|潜血|大便|幽门)",
    re.IGNORECASE,
)
_NON_PREGNANCY_STRIP_CONTEXT_RE = re.compile(
    r"排卵|新冠|冠状病毒|抗原|血糖|尿糖|甲流|乙流|流感|乙肝|艾滋|"
    r"丙肝|戊肝|核酸|毒品|幽门螺杆菌|潜血|大便|梅毒|HIV",
    re.IGNORECASE,
)


def _pregnancy_evidence(text: str) -> bool:
    """是否含妊娠证据：裸试纸需排除新冠/血糖等非妊娠检测语境。"""
    text = re.sub(
        # 「以为怀上了，结果没有」是假设-否定，不是妊娠证据
        # （第一百四十九轮 [11]）
        r"(?:以为|怀疑|觉得|好像)(?:自己)?\s*(?:可能)?\s*"
        r"(?:怀上|怀孕)[^。；]{0,8}(?:结果|后来|其实)"
        # 只有否定词结束陈述才算假设-否定；「没有保住/没有孕囊」
        # 是真实的妊娠结局（第一百五十轮 [1]）。前瞻还要吃掉情态词
        # （没能保住/没能够保住/没保得住）与「有」：否则「没有保住」
        # 会回溯匹配单个「没」，整段仍被剥离（第一百五十一轮 [6]）
        r"(?:(?:没有|没)(?!\s*[^，。；]{0,8}"
        r"(?:保住|保得住|孕囊|胎囊|胎心|胎芽|看到|见|查出|宫外孕))"
        r"|不是|是月经|是例假)",
        "",
        str(text or ""),
    )
    if _PREGNANCY_EVIDENCE_RE.search(text):
        return True
    for match in _BARE_STRIP_EVIDENCE_RE.finditer(text):
        pre_window = text[max(0, match.start() - 20):match.start()]
        post_window = text[match.end():match.end() + 8]
        pre_clause = re.split(
            r"[，。；;,.!?！？\n]", pre_window
        )[-1]
        if _NON_PREGNANCY_STRIP_CONTEXT_RE.search(pre_clause):
            continue
        if _NON_PREG_STRIP_CROSS_RE.search(pre_window):
            # 跨分句的明确检测对象（新冠抗原检测…，试纸）仍是非孕
            # 语境；跨分句提及自身血糖/便秘/疫苗则不是
            # （第一百三十六轮 [5]）
            continue
        if _NON_PREG_STRIP_TEST_RE.search(post_window):
            # 后置只认「测的是新冠/查的排卵」这类检验对象说明；
            # 后续分句提及血糖/流感等自身状况不算非孕语境
            # （第一百三十五轮 [3]）
            continue
        return True
    return False


_PREGNANCY_EVIDENCE_RE = re.compile(
    r"(?:(?:(?:验孕|早孕)(?:棒|试纸)?)"
    r"(?:呈|显示)?"
    r"(?:阳性|弱阳性|浅阳性|两条杠|两道杠|双杠|一深一浅)|"
    r"胎心(?:搏动)?|胎芽|胎停|"
    r"(?:血|血清|尿|β-?|b-?)?\s*hcg\s*(?:呈|显示|为)?\s*(?:阳性|升高)|"
    r"(?:自然|不全|完全)流产(?!史)|流产了|"
    r"(?:药流|人流|引产)(?:后|完|了)|刚流产|"
    # 第186轮 [2]：动词在前的流产手术语序（刚做完人流/昨天做了人流/
    # 药流不干净/人流不全/清宫术后），与「人流后/药流后」同口径；
    # 一年以上的既往仍由 _PAST_OBSTETRIC_YEARS 剥离
    # 第187轮 [2]：补口语语序——做人流/做无痛人流；第187轮复核 [4]：
    # 裸「做」不允许任意间隔（做活动人流很大/做了人流统计是客流），
    # 清宫必须有医疗后缀或句读边界，并排除 秘史/档案/表/文物等非医疗
    # 词组（清宫秘史/清宫档案/清宫表）
    r"(?:刚?做完|刚做了?|做了个?|刚做个?|刚去做了|去做|做的)"
    r"[^，。；]{0,4}?(?:人流(?!统计|量|大|多|高峰|数据|分析|指数|"
    r"拥挤|密集)|药流|引产)|"
    r"做(?:无痛|可视|微创|的|个|过|一次|了)?"
    r"(?:人流(?!统计|量|大|多|高峰|数据|分析|指数|拥挤|密集)|"
    r"药流|引产)|"
    r"(?:人流|药流|引产)(?:术后|手术|不全|不干净|没流干净|没做干净|"
    r"没干净|有残留)|"
    # 第186轮复核 [5]：清宫必须有医疗后缀，清宫剧/清宫戏/清宫图不是妊娠
    r"清(?:了)?宫(?!剧|戏|图|秘|档|文|表|史|旧|建|医|电|小|漫|游|"
    r"装|话|词|曲|诗|书)"
    r"(?:手术|术|后|了|过|(?=[，。；、,;!?！？\s]|$))|"
    r"(?<!史)流产(?!史)|"
    r"怀(?:上|上了|着)?(?:二胎|二宝|第[二三四]胎)"
    # 「我怀上了」本身即妊娠证据（第一百四十八轮 [3]）
    r"|怀上了|怀着孕"
    # 「之前没发现/没测出怀孕」是刚发现妊娠，不是否认
    # （第一百四十八轮 [2]）
    r"|(?:之前|以前)[^，。；]{0,4}?"
    r"(?:没发现|没测出|没查出|不知道|不晓得)[^，。；]{0,2}?"
    r"(?:怀孕|妊娠|怀上))",
    re.IGNORECASE,
)
#: 「孕12周」「孕 28 周」「孕4个月」等写法（排除避孕/备孕等）；
#: 「孕周12 / 孕周：12+3」反向写法同样算，且单位可省略
#: （第一百一十一轮 [6]）
PREGNANCY_WEEK_PATTERN = re.compile(
    r"(?<![避备不待])(?:"
    # 反向写法：孕周[：]12+3
    r"(?:怀)?孕周\s*[:：]?\s*[0-9一二两三四五六七八九十]+\s*"
    r"(?:[+＋]\s*[0-9]+\s*(?:周|[wW])?"
    r"|(?:[-~～—至到]\s*[0-9一二两三四五六七八九十]+\s*)?"
    r"(?:周|[wW]|个[来多]?月|个半月|月|天)?)"
    r"|(?:怀)?孕\s*[0-9一二两三四五六七八九十]+\s*"
    r"(?:"
    # 产检简写「孕12+3」（=孕12周+3天）：+N 后天数可省略单位
    # （第一百零九轮 [2]）
    r"[+＋]\s*[0-9]+\s*(?:周|[wW])?"
    # 「孕12+周」（12 周多）、「孕12-14周」（筛查孕周范围）、
    # 「孕20w」「孕4个月」
    r"|[+＋]?\s*(?:[-~～—至到]\s*[0-9一二两三四五六七八九十]+\s*)?"
    r"\s*(?:周|[wW]|个[来多]?月|个半月|月|天)"
    r")"
    r")"
)

#: 询问/怀疑怀孕时同样属于需要按孕产期评估的情况
PREGNANCY_UNCERTAIN_PATTERN = re.compile(
    r"(?:有没有|是不是|有无|怀没)\s*怀孕"
    r"|(?:不确定|不知道|不清楚)(?:是否|是不是|有没有)?\s*怀孕"
)
PREGNANCY_UNCERTAIN_TERMS = (
    "有没有怀孕", "是否怀孕", "有无怀孕", "不知道有没有怀孕",
    "不确定是否怀孕", "可能怀孕", "怀疑怀孕", "会不会怀孕",
)

#: 孕产期出血只认与妊娠相关的出血部位，牙龈/鼻/皮肤出血不能算
PREGNANCY_BLEEDING_TERMS = (
    "阴道出血", "阴道流血", "阴道大量出血", "产道出血",
    "下体出血", "下面出血", "下面流血", "下身出血", "下身流血",
    "见红", "早孕出血", "孕早期出血", "孕中期出血",
    "孕晚期出血", "产前出血", "孕妇出血",
    # 与 RED_FLAG_PHRASES 对齐：这些短语以「是什么病」出现时同样
    # 不能被定义问句过滤
    "孕期出血", "怀孕出血", "产后出血",
)
#: 量词插入「阴道」与「出血」之间（阴道少量出血/阴道有点流血）仍属
#: 孕产期出血；牙龈/鼻/皮肤出血没有这些部位词，不会命中。妊娠词分支
#: 允许跨逗号并覆盖「孕8周」「产后/产妇」等常见简写
_PREGNANCY_BLEEDING_RE = re.compile(
    # 内裤/护垫/卫生巾上的血迹是明确的出血部位（第一百一十五轮 [17]）
    r"(?:阴道|产道|下体|下面|下身|内裤上?|护垫上?|卫生巾上?)"
    r"[^，。；,;！!？?\n]{0,4}(?:出血|流血|见红|见(?:到)?血)"
    r"|(?:孕妇|产妇|孕产妇|怀孕|(?<![避备不待易非])孕期|产前|产后|"
    r"早孕|(?<![备避不待])孕[早中晚初后末]期|孕早中期|"
    r"孕中晚期|孕中后期"
    r"|预产期|足月"
    r"|宫外孕|异位妊娠|孕吐|孕检|产检|葡萄胎|先兆流产|难免流产"
    r"|胎停育?|稽留流产"
    # 第186轮 [2]：人流/药流/引产/清宫术后出血同属孕产期出血
    r"|(?:人流|药流|引产|清宫(?!剧|戏|图))(?:手术|术)?后"
    r"|孕周\s*[:：]?\s*[0-9一二两三四五六七八九十]+"
    # 反向写法「孕周12/孕周：12+3」单位可省略（第一百一十一轮 [6]）
    r"\s*(?:[+＋]\s*[0-9]+\s*(?:周|[wW])?"
    r"|(?:[-~～—至到]\s*[0-9一二两三四五六七八九十]+\s*)?"
    r"(?:周|[wW]|个[来多]?月|个半月|月|天)?)"
    r"|孕\s*[0-9一二两三四五六七八九十]+"
    # 简写「孕12+3，出血」与「孕12+周」「孕12-14周」同口径
    # （第一百零九轮 [2]）
    r"\s*(?:[+＋]\s*[0-9]+\s*(?:周|[wW])?"
    r"|[+＋]?\s*(?:[-~～—至到]\s*[0-9一二两三四五六七八九十]+\s*)?"
    r"\s*(?:周|[wW]|个[来多]?月|个半月|月|天)))"
    r"[^。；;！!？?\n]{0,8}(?:出血|流血|见红|见(?:到)?血(?:了|啦)"
    r"|鲜血(?:直流|从[^。；;！!？?\n]{0,8}(?:流出|流下|渗出))?"
    r"|鲜红(?:色)?的?血(?!常规)|血块|血是鲜红"
    r"|(?:褐色|粉色|咖啡色|暗红色|血性|粉红色|鲜红色|红色)(?:的)?(?:分泌物|白带)"
    r"|(?:粉色|褐色|咖啡色|暗红色|红色)(?:的)?血(?!常规|压|糖|脂)"
    r"|(?:褐色|粉色|粉红色|红色)血丝|(?:分泌物|白带)带血)"
    # 第194轮 [9]：部位词 + 颜色（「下面有点粉色/褐色」「阴道有点粉色」）
    # 不要求带「分泌物/白带」，否则档案怀孕时口语主诉漏报孕产期出血。
    # 第194轮复核 [R2]：部位与颜色之间只允许固定连接词（拒绝「下面没有
    # 粉色」「下面的粉色药片」），颜色后的「的？」接疹/斑/药片等非出血
    # 名词同样不算
    # 第194轮复核 [S2][T5]：「舌头/指甲/眼睛/胸口/肚脐/小腹/乳房下面」
    # 等方位短语不能命中「下面」部位锚点；「肚子下面」仍允许
    r"|(?:阴道|产道|下体|(?<!舌头)(?<!鼻子)(?<!眼睛)(?<!指甲)(?<!膝盖)"
    r"(?<!胸口)(?<!肚脐)(?<!小腹)(?<!乳房)(?<!耳朵)(?<!嘴唇)(?<!牙齿)"
    r"(?<!额头)(?<!脸颊)(?<!肩膀)(?<!脚趾)(?<!手指)(?<!手背)(?<!脚背)"
    r"(?<!下巴)(?<!眼皮)(?<!嘴巴)(?<!脖子)"
    r"(?<![眼指甲盖头脚手腿膝腰背胸腹肩颈脸额耳嘴唇牙齿鼻舌])下面|下身)\s*"
    r"(?:有点|有些|一点|一点点|少许|少量|微微|略带|带点|带了点|"
    r"呈|偏|微|发|现|见|看到|擦到|擦出|擦出来|是|有)?\s*"
    r"(?:粉红色|淡粉色|粉色|粉红|褐色|咖啡色|暗红色|暗红|鲜红色|红色|"
    r"浅褐色|深褐色|偏粉|微粉)"
    r"(?!色|的?(?:小|细|微|点|红)*(?:疹|斑|药|片|粒|丸|胶囊|糖|枣|豆|"
    r"薯|烧|肿|酒|包|旗|茶|牛|霉|花|景))"
    r"|(?:出血|流血)[^，。；,;！!？?\n]{0,2}(?:阴道|产道|下面|下身)"
    # 裸「见血」必须带「了/啦」：一针见血/见血封喉/见血就晕不是
    # 出血描述（第一百一十五轮 [17]）
    r"|见红|见(?:到)?血(?:了|啦)"
)

#: 出血性病名中的「出血/血肿」是疾病名称，不是症状描述；部位词
#: 后允许少量插入（脑干出血/硬膜外血肿/硬膜下少量血肿）。裸「脑」
#: 排除头皮部位词（脑袋/脑门/后脑勺出血是头外伤证据）；「脑溢血」
#: 是脑出血的同义口语（第一百五十七轮 [16]）
#: （脑出血是什么病，第一百五十四轮 [8]、第一百五十五轮 [1]、
#: 第一百五十六轮 [2]）
_HEMORRHAGE_DIAGNOSIS_NAME_RE = re.compile(
    r"脑溢血|(?:脑(?!袋|门|勺|壳|皮)|脑内|颅内|脑干|脑室|小脑|基底节|丘脑|"
    r"硬膜下|硬膜外|硬膜|蛛网膜下腔)[^，。；,.!?！？\n]{0,4}(?:出血|血肿)|脑挫裂伤"
)

#: 谓语式粉色/褐色描述的颜色否定（仅作用于颜色谓语）：
#: 有没有/是不是/不确定 为不确定阳性；「没有血但有点粉色」是否定
#: 别的谓语；否定词与颜色之间允许明显/任何等修饰
#: （第一百五十八轮 [1][4]、第一百五十九轮 [7]）
_PREG_COLOR_NEGATION_RE = re.compile(
    r"(?<![有])(?<!是)(?:没有|没见|未见|没看到|看不到|没发现|未发现|"
    r"未出现|无|不是|并非|否认)"
    r"\s*(?:看见|看到|见到|发现|出现|见|到)?\s*"
    r"(?:任何|一点点|一丁点|一点|明显|啥|什么)?\s*"
    r"(?:看见|看到|见到|发现|出现|见|到)?\s*$"
)

#: 分泌物与颜色词之间允许的插入窗口：遇到其它身体部位名词即止，
#: 避免把「外阴有点红/皮肤发红」当成分泌物颜色
#: （第一百六十四轮 [2][12]）
_DISCHARGE_WINDOW = (
    r"(?:(?!外阴|阴道口|皮肤|尿道口|眼睛|嗓子|肛门|口角|嘴唇|脸颊|"
    r"脸上|嘴角)[^。；;！!？?\n]){0,12}"
)
#: 擦拭结果补语分支专用窗口：擦到腰部/额头/破皮等皮肤部位后的发红
#: 不是分泌物颜色（第一百七十八轮 [8]、复核 [1]）。只用于擦拭分支，
#: 不能放到共享的 _DISCHARGE_WINDOW：窗口可跨逗号，「白带多，肚子
#: 不舒服，有点粉色」里的独立症状小句不能被部位词截断
#: 擦拭部位词（第一百七十九轮 [2][18]）：窗口排除、补语排除与
#: pre_site 共用；末尾「伤」覆盖「擦伤的地方有点红」。第180轮 [17]
#: 补齐左手/颈部/腹部/肩部等常用部位词，避免「擦到左手有点红」被判
#: 为颜色分泌物。第180轮复核 [2]：部位词后紧跟「不疼/不痒/没感觉」
#: 等否定症状谓语时是独立症状小句，跨分句窗口不在此截断
#: （擦的时候腹部不疼但是有点粉色）
_WIPE_SITE_WORDS = (
    r"肚皮|手臂|胳膊|脖子|手腕|手掌|手指|后背|背部|头发|肚子|胸口|"
    r"肩膀|膝盖|口腔|牙龈|鼻子|耳朵|皮肤|外阴|阴道口|尿道口|眼睛|"
    r"嗓子|肛门|口角|嘴唇|脸颊|脸上|嘴角|腿|脚|腰|额头|下巴|下颌|"
    r"破皮|擦破|伤口|伤(?!心)|眼角|耳垂|手背|嘴巴|颧骨|太阳穴|"
    r"鼻梁|眉骨|头皮|指甲|脚踝|脚背|脚趾|后跟|臀部|锁骨|肋骨|"
    r"左手|右手|手部|手肘|手心|脚心|颈部|脖颈|腹部|肚脐|肩部|"
    r"面部|脸部|腋下|眼皮|鼻翼|鼻头|膝盖窝|腿根|腋窝|屁股|"
    # 第197轮复核 [8]：屁股/纸尿裤等婴童护理部位
    r"臀部|屁屁"
)
_WIPE_SITE_WINDOW_EXEMPT = (
    r"(?:不(?:疼|痛|痒|酸|胀|麻|肿|难受)"
    r"|没(?:有)?(?:疼|痛|痒|感觉|症状)|无症状)"
)
#: 擦拭分泌物锚点：「擦纸/擦完纸/擦的时候」是擦拭检查，不是擦伤
#: （第180轮 [1]）
_WIPE_WIPING_SPAN_RE = re.compile(
    r"^擦(?:了|完|过|一下|了擦|一擦)?(?:的?时候|时)?"
    r"(?:纸巾|纸|湿巾|卫生纸|手纸|内裤|护垫|卫生巾)"
    r"|^擦(?:的?时候|时)"
    # 第181轮 [2][7]：裸「擦完/擦了/擦过/擦了一下/擦了下/擦拭后」
    # 同样是擦拭检查结果，后接颜色分泌物结果补语时不能按擦伤部位
    # 排除；真擦伤（擦到/擦伤/擦破/擦出来/擦了药）不在此列
    # 第182轮 [3]：擦拭了/擦拭了一下/擦拭过 同样是擦拭检查
    # 第183轮 [6]：裸「擦拭/擦拭一下/擦拭一点粉色」同样是擦拭检查，
    # 后接结果补语时不能按擦伤部位排除；「擦拭药/擦拭伤」不满足
    # 下方结果提示词前瞻
    r"|^擦(?:完|了(?!伤|药)|过|了一下|了下|一擦|了擦|了又擦|"
    r"拭(?:后|之后|以后|完|了(?!伤|药)|过|时|的?时候)?)"
    r"(?:之后|以后|后)?(?:的|一下|过)?"
    r"(?:纸上|纸巾|纸|手纸|湿巾)?"
    # 第181轮复核 [1]：颜色词前必须有结果提示词（有点/有/带了点/出现/
    # 见/是/呈/发/偏/微 等），不能把「擦了红霉素/擦了红花油/擦了粉底」
    # 的药名首字当成颜色结果补语
    r"(?=有点|一点|有|带了?点?|出现|见|发现|看到|是|呈|发|偏|微|"
    r"[，。；;、！!？?\s]|$)"
)
_WIPE_DISCHARGE_WINDOW = (
    r"(?:(?!(?:" + _WIPE_SITE_WORDS + r")"
    r"(?!" + _WIPE_SITE_WINDOW_EXEMPT + r"))[^。；;！!？?\n]){0,12}"
)

#: 本次主诉自身的出血结构（颜色与分泌物/白带/擦纸内裤同现）：
#: 病史妊娠时只有主诉真的描述颜色分泌物才合并病史证据，
#: 「白带常规/分泌物有点多/红色疹子」不算（第一百六十二轮 [3][8]）。
#: 颜色与分泌物之间允许「多了一些，有点/增多，呈淡」等插入修饰，
#: 谓语式「发红/有点粉/微红」与擦纸内裤同样算数；颜色词后不能
#: 紧跟无关名词（红糖水/红色火龙果），插入窗口遇到其它身体部位
#: （外阴/阴道口/皮肤…）即止（第一百六十三轮 [9]、第一百六十四轮
#: [2][12]）
_COMPLAINT_DISCHARGE_RE = re.compile(
    r"(?:粉色|粉红色|褐色|咖啡色|暗红色|鲜红色|淡粉色|淡红色|红色)"
    r"[^。；;！!？?\n]{0,4}(?:分泌物|白带|血丝)"
    r"|(?:分泌物|白带)" + _DISCHARGE_WINDOW +
    r"(?:粉色|粉红色|褐色|咖啡色|暗红色|鲜红色|淡粉色|淡红色|红色|"
    r"发红|偏红|微红|有点粉|有点红|发粉|偏粉|微粉|带点红|带了点红|红了|"
    r"红(?!糖|枣|豆|薯|烧|肿|斑|疹|酒|包))(?:的)?"
    r"(?=$|[，。；;、！!？?\s]|分泌物|白带|血丝)"
    r"|(?:擦|纸|内裤|护垫|卫生巾)" + _WIPE_DISCHARGE_WINDOW +
    r"(?:粉色|粉红色|褐色|咖啡色|暗红色|鲜红色|淡粉色|淡红色|红色|"
    r"发红|有点红|有点粉|偏粉|微粉|发粉|带点红|红了|(?<![口腮])红(?!糖|枣|豆|"
    r"薯|烧|肿|斑|疹|酒|包|旗|茶|牛|霉|花|景))"
    r"(?:的)?(?=$|[，。；;、！!？?\s]|分泌物|白带|血丝|了)"
)


#: 第197轮复核 [8]：近期产后/剖宫产门单独触发时，宝宝护理主体
#: （给宝宝擦屁股/宝宝纸尿裤）不是产妇孕产期出血
_BABY_CARE_DISCHARGE_RE = re.compile(
    r"宝宝|婴儿|孩子|娃|闺女|儿子|女儿|大宝|二宝|纸尿裤|尿不湿|尿布|"
    r"换尿片|屁屁"
)
_OWN_DISCHARGE_CONTEXT_RE = re.compile(
    r"阴道|恶露|内裤|护垫|卫生巾|下面|下身|私处|我擦|我自己|我下面"
)


def _baby_care_discharge_context(text: str, start: int, end: int) -> bool:
    clause_start = max(
        (text.rfind(ch, 0, start) for ch in "，。；;,.!?！？\n"), default=-1
    ) + 1
    stops = [
        pos for pos in (
            text.find(ch, end) for ch in "，。；;,.!?！？\n"
        ) if pos != -1
    ]
    clause_end = min(stops) if stops else len(text)
    clause = text[clause_start:clause_end]
    return bool(_BABY_CARE_DISCHARGE_RE.search(clause)) and not (
        _OWN_DISCHARGE_CONTEXT_RE.search(clause)
    )


def _wipe_pre_site_excluded(text: str, start: int, span: str) -> bool:
    """擦拭/擦伤同分句前缀含身体部位词时不算分泌物颜色。

    锚点本身是「擦」时始终按部位排除（肚皮擦到发红）；锚点是纸/
    内裤/护垫等时，仅当同分句前缀还含擦/伤/破/创动作词（擦伤手臂后
    纸上有点粉色）才排除，避免「腰酸内裤有点粉色」被独立症状词
    截断（第一百七十九轮 [2] 及复核 [7]）。
    第180轮 [1][17]：回看整个同分句前缀（不再固定 8 字窗口），并
    区分擦拭语境：span 是「擦纸/擦纸的时候」等擦拭检查时不按擦伤
    部位排除（第180轮复核 [6]：不再用部位词+症状谓语豁免，避免
    「额头撞得肿了擦到有点红」被误判为分泌物颜色）。
    """
    pre_site = re.split(r"[，。；;,.!?！？\n]", text[:start])[-1]
    if not re.search(_WIPE_SITE_WORDS, pre_site):
        return False
    if span.startswith("擦"):
        if _WIPE_WIPING_SPAN_RE.match(span):
            # 第182轮 [7]：部位词直接作「擦了」的宾语（额头擦了有点红/
            # 手臂擦了有点红）仍是擦伤场景；只有部位词后带症状谓语
            # （肚子疼擦了有点粉色）才按擦拭检查放行。
            # 第182轮复核 [1]：外阴/阴道口等私密部位擦拭是分泌物检查，
            # 不是擦伤部位；复核 [3]：「手臂划伤了擦拭了一下」这类
            # 外伤谓语后的擦拭仍按擦伤排除
            if re.search(
                r"(?:" + _WIPE_SITE_WORDS + r")"
                r"[^，。；;,.!?！？\n]{0,4}"
                r"(?:划|割|刮|擦伤|擦破|撞|磕|碰|摔|砸|破|肿|裂|"
                r"流血|出血|伤)",
                pre_site,
            ):
                return True
            tail = re.search(
                r"(" + _WIPE_SITE_WORDS + r")\s*(?:上|上面|表面)?\s*$",
                pre_site,
            )
            if tail and not re.fullmatch(
                r"(?:外阴|阴道口|尿道口|肛门)", tail.group(1)
            ):
                return True
            return False
        return True
    return bool(re.search(r"擦|伤|破|创", pre_site))


def _complaint_discharge_positive(text: str) -> bool:
    """本次主诉是否真的描述颜色分泌物（第一百七十九轮 [19]）。

    擦拭分支与 _has_pregnancy_bleeding 同口径：锚点为「擦」时，
    同分句前缀里的身体部位词（额头/腰部…）说明是擦伤发红而不是
    分泌物颜色。
    """
    for match in _COMPLAINT_DISCHARGE_RE.finditer(text or ""):
        span = match.group(0)
        if _wipe_pre_site_excluded(text, match.start(), span):
            continue
        return True
    return False

#: 口语出血表述：「阴道流了一点血」「有少量血」「内裤上有点血」
#: 「擦到血」「血丝」；排除血常规/血压/血糖等非出血词
_COLLOQUIAL_BLEEDING_RE = re.compile(
    r"(?:阴道|产道|下体|下面|下身|内裤上?|护垫|卫生巾上?|纸巾上?|擦拭?)"
    r"[^，。；,;！!？?\n]{0,6}"
    r"(?<![贫缺抽验查化测尿])"
    r"血(?!常规|压|糖|脂|型|沉|氧|液|管|检|培养|友|蛋白|小板|栓|肿|红蛋白|红素|细胞|尿)"
    r"|(?:有一点|一点点|一点|一丁点|几滴|有一些|有点|有些|少量|少许|带有?|擦到|看到|见到|"
    r"流了?|出了?|有)"
    r"[^，。；,;！!？?\n]{0,3}"
    r"(?<![贫缺抽验查化测尿])"
    r"血(?!常规|压|糖|脂|型|沉|氧|液|管|检|培养|友|蛋白|小板|栓|肿|红蛋白|红素|细胞|尿)"
    r"|血丝"
)


def _has_pregnancy_bleeding(text: str) -> bool:
    for match in _PREGNANCY_BLEEDING_RE.finditer(text):
        span = match.group(0)
        prefix = _clause_prefix(text, match.start())
        if _bleeding_jianxue_idiom(text, match.start(), span):
            # 见血封喉/见血就晕/一针见血不是孕产期出血
            # （第一百一十五轮 [17]）
            continue
        # 匹配内部含紧邻出血词的否定（阴道没有出血/阴道未见出血/
        # 阴道不出血）或明确是牙龈/鼻/皮肤出血时不算孕产期出血。
        # 只认出血词之前的否定：「不规则/无痛性/非常」等修饰是阳性
        bleed_body = re.sub(
            r"(?:出血|流血|见红|见(?:到)?血"
            r"|鲜血(?:直流|从[^。；;！!？?\n]{0,8}(?:流出|流下|渗出))?"
            r"|鲜红(?:色)?的?血|血块|血是鲜红"
            r"|(?:褐色|粉色|咖啡色|暗红色|血性)(?:的)?分泌物"
            r"|(?:褐色|粉色)血丝|分泌物带血)\s*$",
            "",
            span,
        )
        internal_body = re.sub(
            r"(?:阴道|产道|下体|下面|下身)\s*$", "", bleed_body
        )
        uncertainty_window = (
            prefix[-10:]
            + span
            + text[match.end(): match.end() + 6]
        )
        if (
            _uncertain_bleeding_window(uncertainty_window)
            and "不再" not in internal_body
            and not _non_pregnancy_bleeding_site(span, prefix, text)
            and not any(
                word in span or word in prefix[-6:]
                for word in _GUM_BLEEDING_WORDS
            )
        ):
            # 「不确定/不知道有没有出血」「不确定下面有没有出血」
            # 「下面有没有出血不确定」都是待排查的出血主诉
            # （第一百一十七轮 [3]、第一百一十八轮 [1]）
            return True
        if (
            re.search(
                # 「不是/并不是阴道出血」：否认以「是」收尾，单独的
                # 「不」匹配不完整，必须显式包含（第九十四轮 [8]）
                r"(?:没有|没|无|未|不是|不|否认|非)"
                r"(?:(?:再|再次|明显|任何|见|看|瞅|瞧|见到|看到|"
                r"看见|瞅见|"
                r"瞧见|观察到|注意到|察觉|觉察|觉得|感觉|感觉到|"
                r"摸到|出现|发现|一点|一点点|一丁点|一丝|半点|有)\s*)*$",
                internal_body,
            )
            is not None
            # 「否认腹痛及阴道出血/无腹痛、阴道出血」：枚举否定覆盖
            # 到出血部位（第一百一十六轮 [6]）
            or _enum_negated(internal_body)
        ):
            # 出血词后紧贴的「了」说明曾经出血、现已停止（妊娠
            # 语境仍需排查宫外孕/先兆流产，第一百轮 [1] 口径、
            # 第一百一十二轮 [2]）；后续分句的「了」（做了B超/
            # 太累了）不算证据；「不再流血了」按 round55 契约仍为
            # 否认（第一百一十三轮 [4][5]、第一百一十四轮 [5][12]）
            tail_jump = text[match.end(): match.end() + 2]
            if (
                re.match(r"[，,、]?\s{0,2}(?:了|啦)", tail_jump)
                and "不再" not in internal_body
            ):
                return True
            continue
        # 部位明确的匹配（阴道出血/产道出血）只看匹配片段本身：
        # 前置枚举里的「牙龈出血、」不能吞掉后面的阴道出血
        location_match = span.startswith(
            ("阴道", "产道", "下体", "下面", "下身")
        ) or span.endswith(("阴道", "产道", "下面", "下身"))
        gum_words = _GUM_BLEEDING_WORDS
        if location_match:
            gum_hit = any(word in span for word in gum_words)
        else:
            # 非部位匹配只看顿号/逗号后的最后一个枚举项：前面的
            # 「牙龈出血、」不能吞掉后面的孕产期「见红」
            prefix_tail = re.split(
                r"[，。；;,.!?！？、\n]|和|及|与", prefix
            )[-1]
            gum_hit = any(
                word in span or word in prefix_tail[-6:]
                for word in gum_words
            )
        if gum_hit:
            continue
        if _non_pregnancy_bleeding_site(span, prefix, text):
            continue
        if not (
            _is_negated(prefix, _clause_suffix(text, match.end()))
            or _enum_negated(prefix)
        ):
            return True
    location_terms = (
        "阴道出血", "阴道流血", "阴道大量出血", "产道出血", "下体出血",
    )
    for term in PREGNANCY_BLEEDING_TERMS:
        start = text.find(term)
        while start != -1:
            prefix = _clause_prefix(text, start)
            if term in location_terms:
                gum_hit = any(
                    word in term for word in _GUM_BLEEDING_WORDS
                )
            else:
                prefix_tail = re.split(
                    r"[，。；;,.!?！？、\n]|和|及|与", prefix
                )[-1]
                gum_hit = any(
                    word in prefix_tail[-6:]
                    for word in _GUM_BLEEDING_WORDS
                )
            if (
                not gum_hit
                and not _non_pregnancy_bleeding_site(term, prefix, text)
                and not _is_negated(
                    prefix, _clause_suffix(text, start + len(term))
                )
            ):
                return True
            start = text.find(term, start + len(term))
    # 妊娠语境为正时，褐色/粉色分泌物等不论离孕周锚点多远都按
    # 出血评估（第一百四十二轮 [8]）
    if (
        PREGNANCY_WEEK_PATTERN.search(text)
        or any(
            _pregnancy_term_positive(text, term)
            for term in PREGNANCY_TERMS
        )
        # 停经/月经推迟/验孕阳性同样是妊娠语境：褐色/粉色分泌物
        # 在这类早孕/宫外孕场景同样是急症（第一百五十四轮 [1]）
        or _recent_amenorrhea_positive(text)
        or _pregnancy_evidence(text)
        # 第197轮 [3]：近期剖宫产/顺产/坐月子同样是产科语境（与
        # detect_red_flags 的 pregnancy_mentioned 同口径），色素分泌物
        # 主诉不能因缺「孕/产后」字样漏报；远期年数仍被正则排除
        or _CAESAREAN_RECENT_RE.search(text) is not None
        or _postpartum_recent_positive(text)
    ):
        # 第197轮复核 [8]：仅由近期产后/剖宫产病史触发时，宝宝护理场景
        # （给宝宝擦屁股有点红/宝宝纸尿裤上有点粉色）不算产妇出血
        postpartum_only_gate = (
            _CAESAREAN_RECENT_RE.search(text) is not None
            or _postpartum_recent_positive(text)
        ) and not (
            PREGNANCY_WEEK_PATTERN.search(text)
            or any(
                _pregnancy_term_positive(text, term)
                for term in PREGNANCY_TERMS
            )
            or _recent_amenorrhea_positive(text)
            or _pregnancy_evidence(text)
        )
        for discharge_pattern in (
            r"(?:褐色|粉色|咖啡色|暗红色|血性|粉红色|鲜红色|淡粉色|"
            r"淡红色|红色)(?:的)?(?:分泌物|白带)",
            # 倒装语序：分泌物是咖啡色的/呈褐色/有点粉色/发红/有点粉
            # （第一百四十九轮 [2]、第一百六十一轮 [1] 补白带、
            # 第一百六十四轮 [2] 谓语式发红与插入修饰）；插入窗口
            # 遇到其它身体部位（外阴/皮肤…）即止，外阴有点红不是
            # 分泌物颜色（第一百六十四轮 [12]）
            r"(?:分泌物|白带)" + _DISCHARGE_WINDOW +
            r"(?:是|呈|为|有点|有些|偏|发)?\s*"
            r"(?:褐色|粉色|咖啡色|暗红色|血性|粉红色|鲜红色|淡粉色|"
            r"淡红色|红色|发红|偏红|微红|有点粉|有点红|发粉|偏粉|微粉|"
            # 裸「红」口语谓语（内裤上有点红/白带带点红/白带红了）；
            # 饮食/药名/生活词排除，且颜色词后须为分句边界——
            # 「白带多，能喝红茶吗」不是出血
            # （第一百六十五轮 [8]、第一百六十七轮 [6]）
            r"带点红|带了点红|红了|"
            r"红(?!糖|枣|豆|薯|烧|肿|斑|疹|酒|包|旗|茶|牛|霉|花|景))"
            r"(?:的)?(?=$|[，。；;、！!？?\s]|分泌物|白带|血丝|了)",
            r"(?:褐色|粉色|粉红色|鲜红色|红色)血丝",
            r"(?:分泌物|白带)带血",
            # 谓语式描述：擦的时候有点粉色/内裤上有点褐色/内裤上有点红
            # （第一百五十七轮 [3]、第一百六十五轮 [8]）；窗口遇
            # 皮肤/外阴等部位即止且第二段不跨逗号：内裤上有点痒，
            # 皮肤发红不是分泌物颜色（第一百六十七轮 [10]）。
            # 结果补语「擦出来粉色/擦到一点粉色」同样是颜色谓语
            # （第一百七十七轮 [3]）
            r"(?:擦|纸|内裤|护垫|卫生巾)" + _WIPE_DISCHARGE_WINDOW +
            r"(?:出来|出来了|出了|出|到了|到|"
            r"有点|有些|有|见|是|呈|出现|看到|带点|带了点|"
            # 第183轮 [6]：「擦拭一点粉色」的「一点」同样作颜色谓语
            # 连接词，仅后接粉族颜色时放行（擦了药一点红不误判）
            r"一点(?=(?:偏|发|微)?粉色?)|"
            # 第182轮复核 [2]：只允许「偏/发/微+粉」作为颜色谓语前缀，
            # 不能把「发红」当连接词后缀导致擦了药膏发红误报
            r"(?:偏|发|微)(?=粉))"
            # 第182轮 [2]：[已取消可选连接词] 连接词仍必须出现，
            # 「擦了有点粉」由 有+点?+粉 或 有点+粉 命中；
            # 复核 [2]：避免任意窗口后裸颜色把外用药反应误判为分泌物
            # 第180轮 [17]：与 _WIPE_SITE_WORDS 共用部位表（补左手/颈部/
            # 腹部/肩部等），另加口红/腮红等非伤口红义词
            r"(?:(?!" + _WIPE_SITE_WORDS + r"|口红|腮红)"
            r"[^，。；;！!？?\n]){0,4}"
            r"(?:粉色|褐色|红色|咖啡色|暗红色|"
            r"粉红色|鲜红色|淡粉色|淡红色|发红|有点红|有点粉|偏粉|微粉|发粉|红了|"
            # 第183轮 [19]：裸「粉」须紧跟颜色连接语境（有点/偏/发…），
            # 爽身粉/痱子粉/滑石粉/面粉/奶粉/花粉等「X粉」名词不误判
            r"(?:(?<=点)|(?<=有)|(?<=些)|(?<=是)|(?<=呈)|(?<=为)|(?<=了)|"
            r"(?<=的)|(?<=见)|(?<=到)|(?<=偏)|(?<=发)|(?<=微)|(?<=淡)|"
            r"(?<=浅)|(?<=泛)|(?<=略)|(?<=稍)|(?<=较)|(?<=出)|(?<=来)|"
            r"(?<=变)|(?<=得)|(?<=显))粉(?!底|饼|扑|刷|刺|丝|末|状|红|"
            r"色|嫩|领|妆|晶|尘|屑|蜜|笔)|"
            r"(?<![口腮])红(?!糖|枣|豆|薯|烧|肿|斑|疹|酒|包|旗|茶|牛|霉|花|景))"
            r"(?:的)?(?=$|[，。；;、！!？?\s]|分泌物|白带|血丝|了)",
        ):
            for match in re.finditer(discharge_pattern, text):
                span = match.group(0)
                # 部位词在擦拭动词之前（肚皮擦到发红/手臂擦出粉色）
                # 不是分泌物颜色（第一百七十七轮复核 [3]）；只看
                # 同分句前缀，避免前一分句的部位词误伤。
                # 只在擦拭/擦伤动作语境下按部位排除（第一百七十九轮
                # [2]、复核 [7]）：「腰酸内裤有点粉色」里「腰酸」是独立
                # 症状词，不是擦拭对象，不能被部位表截断
                if _wipe_pre_site_excluded(text, match.start(), span):
                    continue
                if postpartum_only_gate and _baby_care_discharge_context(
                    text, match.start(), match.end()
                ):
                    # 第197轮复核 [8]：宝宝红屁股/纸尿裤颜色不是产妇出血
                    continue
                # 否定只作用于颜色谓语本身：「没有血，但有点粉色」是
                # 阳性；「有没有粉色」是不确定阳性；「不是/没有粉色」
                # 才是否认（第一百五十八轮 [1][4]）
                color_pos = -1
                color_end = -1
                for color_token in (
                    "粉色", "褐色", "红色", "咖啡色", "暗红色",
                    "粉红色", "鲜红色", "淡粉色", "淡红色",
                    # 谓语式颜色同样参与否定窗口（白带没有发红）
                    # （第一百六十四轮 [2]）；第182轮 [2] 补偏粉/发粉
                    "发红", "偏红", "微红", "有点粉", "有点红", "发粉",
                    "偏粉", "微粉",
                    # 裸红族同样参与不确定/否定窗口：白带有没有红
                    # 是不确定阳性（第一百六十六轮 [2]）
                    "带了点红", "带点红", "红了", "红",
                ):
                    pos = span.rfind(color_token)
                    if pos < 0:
                        continue
                    token_end = pos + len(color_token)
                    # 取最靠后的颜色，同时长度优先（粉红色不能被
                    # 「红色」截短导致否定窗口错位）
                    if token_end > color_end or (
                        token_end == color_end and pos < color_pos
                    ):
                        color_end = token_end
                        color_pos = pos
                if color_pos >= 0:
                    before_color = span[max(0, color_pos - 8):color_pos]
                    uncertain_color = re.search(
                        r"(?:不确定|不知道|分不清|不清楚|是不是|"
                        r"有没有|是否)",
                        before_color,
                    )
                    if (
                        not uncertain_color
                        and _PREG_COLOR_NEGATION_RE.search(before_color)
                    ):
                        # 被否定的颜色之后、同一分句内仍可能有肯定颜色：
                        # 「不是粉色，但是有点褐色」不能整句跳过
                        # （第一百五十九轮 [1]）
                        tail_start = match.end()
                        clause_stop = len(text)
                        for stop_ch in "。；;！!？?\n":
                            stop_pos = text.find(stop_ch, tail_start)
                            if stop_pos != -1:
                                clause_stop = min(clause_stop, stop_pos)
                        for later in re.finditer(
                            r"(?<![不没未])(?:有点|有些|有|见|是|呈|"
                            r"出现|看到)"
                            r"[^。；;！!？?\n]{0,4}"
                            r"(?:粉色|褐色|红色|咖啡色|暗红色)",
                            text[tail_start:clause_stop],
                        ):
                            later_span = later.group(0)
                            later_color = -1
                            later_end = -1
                            for color_token in (
                                "粉色", "褐色", "红色", "咖啡色", "暗红色",
                                "粉红色", "鲜红色",
                            ):
                                token_pos = later_span.rfind(color_token)
                                if token_pos < 0:
                                    continue
                                token_end = token_pos + len(color_token)
                                if token_end > later_end or (
                                    token_end == later_end
                                    and token_pos < later_color
                                ):
                                    later_end = token_end
                                    later_color = token_pos
                            later_before = later_span[
                                max(0, later_color - 8):later_color
                            ]
                            if re.search(
                                r"(?:不确定|不知道|分不清|不清楚|"
                                r"是不是|有没有|是否)",
                                later_before,
                            ):
                                return True
                            if _PREG_COLOR_NEGATION_RE.search(
                                later_before
                            ):
                                continue
                            later_start = tail_start + later.start()
                            if _is_negated(
                                _clause_prefix(text, later_start),
                                _clause_suffix(
                                    text, tail_start + later.end()
                                ),
                            ):
                                continue
                            return True
                        continue
                elif re.search(
                    r"(?:没有|没|未见|未|无)", span
                ):
                    # 非颜色谓语的模式沿用整体否定判定
                    continue
                prefix = _clause_prefix(text, match.start())
                if _non_pregnancy_bleeding_site(match.group(0), prefix, text):
                    continue
                if _is_negated(
                    prefix, _clause_suffix(text, match.end())
                ):
                    continue
                return True
    if _colloquial_bleeding_positive(text):
        return True
    return False


#: 非妊娠部位的出血：便/尿/痰/咳/呕等即使带孕周也不能按孕产期
#: 出血处理（大便出血、尿里有血、痰中带血）
_NON_PREG_BLEEDING_WORDS = (
    "大便", "便中", "便血", "解便", "肛门", "直肠", "痔疮",
    "小便", "尿液", "尿里", "尿血", "血尿", "排尿",
    "痰中", "痰里", "咳血", "咯血", "呕血", "吐血",
    "尿中", "咳出", "咯出", "呕出", "呕吐物",
    # 咽部/咳痰血丝不是孕产期出血（第一百七十三轮 [14]）
    "嗓子", "喉咙", "咽喉", "咽部", "咳痰", "痰液",
    "出血热", "出血性疾病", "伤口", "术后", "鼻腔", "牙龈",
)


def _non_pregnancy_bleeding_site(
    span: str, prefix: str, context: str = ""
) -> bool:
    """匹配片段/前缀是否明确指向非妊娠部位。"""
    head = span[:4]
    # 只看当前枚举项：前面的「牙龈出血和」/「牙龈出血、」不能把
    # 后面的孕产期「见红」豁免掉（第一百二十二轮 [3][15]）
    tail = re.split(
        r"[，。；;,.!?！？、\n]|和|及|与", str(prefix or "")
    )[-1][-6:]
    if any(
        # 裸「见红」本身不代表阴道部位：大便见红/痰里见红等由
        # 前缀的非妊娠部位词决定（第一百二十二轮 [15]）
        location in head or location in tail[-4:]
        for location in (
            "阴道", "产道", "下体", "下面", "下身", "内裤", "护垫",
            "卫生巾", "纸巾", "擦拭",
        )
    ):
        return False
    # 第193轮 [3]：产科语境前缀窗口放宽到 12 字：剖宫产术后两腿之间流血
    # 的 tail 只截 6 字会丢掉「剖宫产」，产科语境误判为非产科
    obstetric_head = str(prefix or "")[-12:]
    obstetric = any(
        word in span or word in tail or word in obstetric_head
        for word in (
            "剖宫产", "剖腹产", "产妇", "产后", "孕妇", "孕期", "产褥",
        )
    )
    if not obstetric:
        # 妊娠语境复用外层同一套证据：孕3个月/孕12+3/孕早期/孕晚期/
        # 剖宫产术后/月子期间 等写法都要算产科语境，否则「小便后
        # 见红」会被回退路径当泌尿部位（第一百七十一轮 [1]）。
        # 档案病史里的家属分句已由 _active_medical_text 过滤，
        # 这里不再按家属称谓整句丢弃（否则「我老婆怀孕32周，
        # 小便后见红」「孕8周孩子发育挺好」都会漏报，
        # 第一百七十一轮 [2][3]）
        source = re.sub(
            r"(?:没有?|未|不是|排除|否认)\s*(?:怀孕|妊娠)",
            "",
            str(context or ""),
        )
        # 停经口语含「妈」字，先归一为月经再判定
        # （与 _active_medical_text 同口径，第一百七十一轮 [2]、
        # 第一百七十九轮 [1]）
        source = _normalize_menstrual_nicknames(source)
        obstetric = bool(
            PREGNANCY_WEEK_PATTERN.search(source)
            or any(
                _pregnancy_term_positive(source, term)
                for term in PREGNANCY_TERMS
            )
            or _CAESAREAN_RECENT_RE.search(source)
            or _postpartum_recent_positive(source)
            # 近期停经/月经推迟同样是妊娠语境：小便后见红按孕产期
            # 出血处理（第一百七十轮 [11]）
            or _recent_amenorrhea_positive(source)
            # 第186轮 [2]：人流/药流/引产/清宫术后属于妊娠语境，
            # 「术后出血」不能按非妊娠部位排除
            or _pregnancy_evidence(source)
        )
    if obstetric:
        # 第191轮 [8]：孕期四肢/外伤部位出血（切菜切到手、手指割破、
        # 打针抽血处、手臂外伤）不是孕产期出血；只要同段未出现明确
        # 产科出血部位（阴道/产道/下面/见红等）即按非产科部位排除。
        # 第191轮复核 [1]：必须有明确的四肢部位紧邻出血/伤口，或
        # 针眼/打针的地方等局部标记；裸「外伤/打针/抽血/输液后
        # 出血」仍按孕产期出血（腹部外伤后出血/保胎打针后出血）
        if not any(
            word in span or word in tail
            for word in (
                "阴道", "产道", "下体", "下面", "下身", "内裤", "护垫",
                "卫生巾", "见红", "会阴", "缝线", "缝针", "产褥",
            )
        ) and re.search(
            # 第192轮 [1]：去掉裸单字「手/脚/腿」+ 间隔通配的写法——
            # 「手术/手机/腿软」会被吞成肢体部位，导致剖腹产后手术
            # 出血等孕产期急症被排除；裸单字只认紧邻或被动语态
            r"(?:手指头|手指|手上|手部|手背|手腕|手臂|手心|手掌|"
            r"胳膊|大腿|小腿|腿部|腿上|膝盖|脚上|脚部|脚背|脚踝|"
            r"脚跟|脚心|脚趾头|脚趾)"
            # 第194轮 [19]：会阴委婉排除——「大腿中间/小腿中间」只有
            # 带明确外伤动词（磕破/划伤/擦伤）时才算肢体伤情；无外伤
            # 动词仍按会阴委婉描述（大腿中间流血属孕产期出血）
            r"(?:"
            # 第194轮复核 [S1]：只认明确外伤动词组合；裸「伤口」与裸
            # 单字「割/切/划/刮」会把「中间侧切/切口/伤口流血」误判为
            # 肢体伤情，漏报产后会阴出血
            r"中(?:间|段|部|侧)?[^，。；;]{0,3}"
            r"(?:割破|划破|切破|磕破|摔破|磨破|扎破|擦破|"
            r"割伤|划伤|砍伤|切伤|擦伤|摔伤|磕伤|碰伤|撞伤|烫伤|扭伤|"
            r"崴伤|砸伤|扎伤|刺伤|咬伤|夹伤|压伤|挫伤|受伤|伤了|破了|"
            r"破皮)"
            r"|(?!之|间|根|缝|中)[^，。；;]{0,3}"
            r"(?:出血|流血|伤口|割|切|划|破|伤)"
            r")"
            r"|(?:手|脚|腿)(?:出血|流血|伤口|破了|受伤|伤了)"
            # 复核 [5]：裸单字仍允许受控短间隔伤情动词（手割伤/手不小
            # 心划伤/腿磕破），同时排除手术/手机/腿软等非肢体复合词
            # 第193轮 [3]：裸「腿」后排除之间/间/中/根/缝等会阴委婉描述
            # （两腿之间出血/腿间流血/腿根部出血），否则阴道出血被当成
            # 四肢伤情排除，产后出血漏报
            r"|(?:手|脚|腿)(?!术|机|段|续|法|艺|套|表|环|软|麻|疼|痛|"
            r"酸|抽筋|之|间|中|根|缝)[^，。；;]{0,3}(?:出血|流血|伤口|割伤|划伤|砍伤|"
            r"擦伤|摔伤|磕伤|碰伤|烫伤|扭伤|崴伤|砸伤|扎伤|刺伤|咬伤|"
            r"夹伤|压伤|挫伤|割破|划破|切破|磕破|摔破|磨破|扎破|"
            r"割到|切到|划到|受伤|伤了)"
            r"|(?:手|脚|腿)(?:被|给)[^，。；;]{0,3}"
            r"(?:割|切|划|刮|擦|碰|撞|伤|破)"
            r"|针眼|打针的地方|打针处|打针部位|注射部位|注射处|输液部位"
            r"|创可贴|创口贴"
            r"|(?:切菜|割|切|划|包扎|消毒)[^，。；;]{0,3}"
            r"(?:手指|手上|手臂|胳膊|腿|脚|手)",
            tail + span,
        ):
            return True
        # 会阴/伤口出血（产后常在便溺时发现）仍按孕产期出血处理
        if any(
            word in span or word in tail
            for word in ("伤口", "会阴", "缝线", "缝针")
        ):
            return False
        # 便/尿/痰等只有紧邻出血词时才是「非妊娠部位出血」；
        # 「产后小便时会阴伤口出血」里的「小便时」只是时机
        combined = tail + span
        for word in _NON_PREG_BLEEDING_WORDS:
            if word in ("术后", "伤口"):
                continue
            # 小便/尿：纯时机词（后/完/时）不是泌尿部位——
            # 「小便后见红/出血」是孕产期出血（第一百七十轮 [2]）；
            # 便/痰/呕等其它部位词维持原邻接窗口
            strict_timing = word in (
                "小便", "尿液", "尿里", "尿中", "排尿",
            )
            for match in re.finditer(re.escape(word), combined):
                after = combined[match.end(): match.end() + 4]
                gap = (
                    r"(?:(?![后完时])[^，。；]){0,2}"
                    if strict_timing
                    else r"[^，。；]{0,2}"
                )
                if re.match(gap + r"(?:出血|流血|见红|血)", after):
                    return True
        return False
    return any(
        word in span or word in tail
        for word in _NON_PREG_BLEEDING_WORDS
    )


_GUM_BLEEDING_WORDS = (
    "牙龈", "鼻腔", "鼻子", "鼻", "耳", "皮肤", "痔", "口腔", "嘴巴",
    # 牙科/口唇出血同样不是孕产期出血（第九十二轮 [8]）；
    # 「唇」不用裸单字，避免「阴唇」被误豁免（第九十三轮 [5]）
    "牙齿", "牙", "嘴唇", "口唇", "唇部", "唇周", "舌头", "舌",
    "口腔黏膜",
    # 口腔动作：刷牙/漱口/吐口水带血同样是牙龈或口腔黏膜出血
    "刷牙", "牙刷", "漱口", "吐口水", "剔牙", "牙缝", "泡沫带血",
)


def _uncertain_bleeding_window(window: str) -> bool:
    """窗口内的不确定问句是否真的指向出血。

    「不确定有没有出血」是待排查；「不知道有没有怀孕，现在没有
    出血」里不确定的是怀孕，出血被明确否认；「不确定是不是羊水
    阴道没有出血」同理（第一百一十九轮 [5][11]）。
    """
    sample = str(window or "")
    tokens = re.search(
        r"不确定|不知道|不清楚|没法确定|无法确定|说不好|有没有|是不是|"
        r"会不会|是否",
        sample,
    )
    if tokens is None:
        return False
    bleeding_re = re.compile(
        r"出血|流血|见红|见(?:到)?血"
        r"|(?<![贫缺抽验查化测尿])血"
        r"(?!(?:常规|压|糖|脂|型|沉|氧|液|管|检|培养|友|蛋白|小板|栓|肿"
        r"|红蛋白|红素|细胞|尿))"
    )
    for blood in bleeding_re.finditer(sample):
        before_blood = sample[: blood.start()][-10:]
        before_blood = re.sub(
            r"(?:见|见到|出现|发现)\s*$", "", before_blood
        )
        # 第189轮 [8]：否定词与出血词之间可隔部位词（没有阴道出血）
        # 或量词，先剥离部位词再判否定；「有没有阴道出血」仍非否定
        before_blood = re.sub(
            r"(?:阴道|产道|下体|下面|下身)(?:的)?\s*$", "", before_blood
        )
        if re.search(
            # 「有没有」里的「没有」不是否定
            r"(?<!有)(?:没有|没|无|未|不|否认|非)\s*"
            r"(?:(?:任何|一点|一点点|一丁点|半点|见|出现|发现|明显)\s*)*$",
            before_blood,
        ) is None:
            # 存在未被否认的出血词：按待排查处理
            # （第一百一十九轮 [5][11]、第一百二十轮 [6]）
            return True
    return False


def _bleeding_jianxue_idiom(text: str, start: int, term: str) -> bool:
    """「一针见血/见血封喉/见血就晕」不是出血描述。

    只在无出血部位、且后接晕血类反应时判定（第一百一十五轮 [17]、
    第一百一十六轮 [4]）：「下面/内裤上见血」「见血我就赶紧去了
    医院」「见血都两天了」都是真实出血。
    """
    if "见" not in term or "血" not in term:
        return False
    if "出血" in term or "流血" in term or "见红" in term:
        return False
    if any(
        location in term
        for location in (
            "阴道", "产道", "下体", "下面", "下身", "内裤", "护垫",
            "卫生巾", "上厕所", "擦拭", "擦到",
        )
    ):
        return False
    prefix = text[max(0, start - 4): start]
    suffix = text[start + len(term): start + len(term) + 10]
    if prefix.endswith("一针"):
        return True
    if suffix.startswith("封喉"):
        return True
    return re.match(
        r"\s*(?:我|他|她|人|都|也|会|就|便){0,2}\s*"
        r"(?:就|便)?\s*(?:会|我|他|她|有点|有些)?\s*"
        r"(?:头晕|头昏|晕倒|晕血|晕|害怕|紧张|心慌|发慌|恶心|想吐|"
        r"吐|发抖|发软|腿软|眼花|冒冷汗|出汗)",
        suffix,
    ) is not None


#: 妊娠语境下「已经不出血了/没再流血了」：否认词 + 出血词 + 了/啦
#: 表示曾经出血已停，仍需排查宫外孕/先兆流产（第一百七十八轮 [1]）
_PREG_STOPPED_BLEEDING_RE = re.compile(
    r"(?:没有|没|无|未|不)"
    r"(?:再|已经|明显|任何|一点|一点点|半点|见|看|瞅|瞧|"
    r"看见|看到|见到|发现|出现|有|\s){0,4}"
    r"(?:出血|流血)(?:了|啦)"
)


def _pregnancy_stopped_bleeding_positive(text: str) -> bool:
    """病史妊娠时「现在已经不出血了」同样是曾出血主诉（第178轮 [1]）。

    与 _has_pregnancy_bleeding 里的「了」判据同口径：妊娠语境下
    否认词 + 出血词 + 了/啦 视为曾经出血已停；「不再」仍按否认
    （round55 契约），牙龈/鼻等非妊娠部位不报。
    """
    for match in _PREG_STOPPED_BLEEDING_RE.finditer(text):
        span = match.group(0)
        if "不再" in span:
            continue
        term = "流血" if "流血" in span else "出血"
        term_start = match.start() + span.rfind(term)
        prefix = _clause_prefix(text, term_start)
        # 同分句完整前缀（不截断末 6 字）：牙龈现在已经不出血了
        # 的部位词离出血词较远也需识别（第178轮复核 [3]）
        prefix_tail = re.split(
            r"[，。；;,.!?！？、\n]|和|及|与", prefix
        )[-1]
        if any(word in prefix_tail for word in _GUM_BLEEDING_WORDS):
            # 牙龈/鼻子/嘴巴/皮肤/嗓子等非妊娠部位不报
            continue
        # 前方的出血部位语境：沿同一句向前扫描，跳过「漱了口」这类
        # 中间非出血短分句；遇到最近一条含出血字样的分句，若是牙龈/
        # 鼻腔等非妊娠部位则不报（第一百七十九轮 [6]）
        sentence_start = 0
        for ch in "。；;.!?！？\n":
            sentence_start = max(
                sentence_start, text.rfind(ch, 0, match.start()) + 1
            )
        prior_clauses = re.split(
            r"[，,、]", text[sentence_start:match.start()]
        )[:-1]
        skip_gum = False
        found_prior_bleeding = False
        for previous_clause in reversed(prior_clauses):
            if not re.search(r"出血|流血|见红|血", previous_clause):
                continue
            found_prior_bleeding = True
            if any(
                word in previous_clause
                for word in _GUM_BLEEDING_WORDS
            ):
                skip_gum = True
            break
        if not found_prior_bleeding and sentence_start > 0:
            # 上一句的牙龈出血语境同样有效（「牙龈出血。现在已经不
            # 出血了」，第一百七十九轮复核 [12]）
            earlier_clauses = re.split(
                r"[，,、。；;.!?！？\n]",
                text[:sentence_start],
            )
            for previous_clause in reversed(earlier_clauses):
                if not re.search(r"出血|流血|见红|血", previous_clause):
                    continue
                if any(
                    word in previous_clause
                    for word in _GUM_BLEEDING_WORDS
                ):
                    skip_gum = True
                break
        if skip_gum:
            continue
        if _non_pregnancy_bleeding_site(term, prefix, text):
            continue
        return True
    return False


def _generic_bleeding_positive(text: str) -> bool:
    """孕产妇主诉里任何未否定的出血/流血/见红（牙鼻皮肤除外）。

    妊娠状态可能只在档案病史里，主诉只说「今天出血了」：此时不能
    要求出血前必须出现妊娠词。
    """
    for term in ("出血", "流血", "见红", "见血"):
        start = text.find(term)
        while start != -1:
            prefix = _clause_prefix(text, start)

            def _bleeding_negated(value: str, suffix: str = "") -> bool:
                return (
                    re.search(
                        r"(?:没有|没|无|未|不|否认|非)"
                        r"(?:(?:明显|任何|一点|一点点|一丁点|半点|"
                        r"见|看|瞅|瞧|见到|看到|看见|"
                        r"瞅见|瞧见|观察到|注意到|摸到|出现|发现)\s*)*$",
                        value,
                    ) is not None
                    or _is_negated(value, suffix)
                )

            location_stripped = re.sub(
                r"(?:阴道|产道|下体)\s*$", "", prefix
            )
            prefix_item = re.split(
                r"[，。；;,.!?！？、\n]|和|及|与", prefix
            )[-1]
            behind_vaginal = prefix.rstrip().endswith(
                ("阴道", "产道", "下体", "下面", "下身")
            )
            if (
                (
                    not behind_vaginal
                    and any(
                        word in prefix_item[-6:]
                        for word in _GUM_BLEEDING_WORDS
                    )
                )
                or _non_pregnancy_bleeding_site(term, prefix, text)
                or _bleeding_jianxue_idiom(text, start, term)
                or _bleeding_negated(
                    prefix, _clause_suffix(text, start + len(term))
                )
                or (
                    location_stripped != prefix
                    and _bleeding_negated(location_stripped)
                )
            ):
                start = text.find(term, start + len(term))
                continue
            return True
    if _colloquial_bleeding_positive(text):
        return True
    return False


def _colloquial_bleeding_positive(text: str) -> bool:
    """口语出血表述（流了一点血/有少量血/血丝等）是否阳性。"""
    text = _HEMORRHAGE_DIAGNOSIS_NAME_RE.sub("", str(text or ""))
    for match in _COLLOQUIAL_BLEEDING_RE.finditer(text):
        span = match.group(0)
        if _bleeding_jianxue_idiom(text, match.start(), span):
            # 「抽血时见到血我就紧张」不是出血描述
            # （第一百一十五轮 [17]）
            continue
        draw_prefix = text[max(0, match.start() - 8):match.start()]
        bleeding_site = span.startswith(
            ("阴道", "产道", "下体", "下面", "下身", "内裤", "护垫",
             "卫生巾", "纸巾", "擦拭")
        )
        if not bleeding_site and re.search(
            r"(?:抽|验|查|化|测|采)(?:了|过|个)?"
            r"[^，。；;,.!?！？\n]{0,4}$"
            r"|(?:打针|针眼|输液|体检)[^，。；;,.!?！？\n]{0,6}$",
            draw_prefix,
        ):
            # 「抽了一点血/打针出了一点点血」是采血场景；但匹配串
            # 已明确写出出血部位时（抽血后阴道出了一点点血）不能
            # 跳过（第一百三十五轮 [5]、第一百三十七轮 [5]）
            continue
        prefix = _clause_prefix(text, match.start())
        prefix_item = re.split(
            r"[，。；;,.!?！？、\n]|和|及|与", prefix
        )[-1]
        behind_vaginal = span.startswith(
            ("阴道", "产道", "下体", "下面", "下身", "内裤", "护垫",
             "卫生巾", "纸巾", "擦拭")
        )
        gum_hit = (not behind_vaginal) and any(
            word in span or word in prefix_item[-6:]
            for word in _GUM_BLEEDING_WORDS
        )
        if (
            _uncertain_bleeding_window(
                prefix[-10:]
                + span
                + text[match.end(): match.end() + 6]
            )
            and not _non_pregnancy_bleeding_site(span, prefix, text)
            and not gum_hit
        ):
            # 「不确定内裤上有没有血」（第一百一十八轮 [1]）
            return True
        body = re.sub(r"血丝?$", "", span)
        # 模式只在「血」前停住：先剥离残留的出血动词（出/流/见/了），
        # 才能看见紧贴其前的否定（阴道没有出血/阴道没有流血）
        body = re.sub(r"(?:出|流|见|了)+$", "", body)
        body = re.sub(
            r"(?:阴道|产道|下体|下面|下身|内裤上?|护垫|卫生巾上?|"
            r"纸巾上?|擦拭?)\s*$",
            "", body,
        )
        if re.search(
            r"(?:没有|没|无|未|不|否认|非)"
            r"(?:(?:再|再次|明显|任何|见|看|瞅|瞧|见到|看到|看见|"
            r"瞅见|瞧见|观察到|注意到|摸到|出现|发现|一点|"
            r"一些|少量)\s*)*$",
            body,
        ) is not None:
            continue
        if gum_hit:
            continue
        if _non_pregnancy_bleeding_site(span, prefix, text):
            continue
        if not (
            _is_negated(prefix, _clause_suffix(text, match.end()))
            # 「没有分泌物带血」：否定词后只允许分泌物类名词宾语，
            # 「无痛性/未止住」等阳性修饰不算否认
            # （第一百四十二轮 [3]、第一百四十三轮 [1][2]）
            or re.search(
                r"(?:没有|没|无|未|否认)(?:任何|明显)?"
                r"(?:(?:看到|看见|瞅见|瞧见|见到|观察到|注意到|"
                r"发现|摸到|觉得|感觉|感觉到)\s*)*"
                r"(?:分泌物|血丝|阴道分泌物|血性分泌物)$",
                prefix,
            )
        ):
            return True
    return False


#: 无患者语境的科普问句形态（哪些人容易胸痛/胸痛会遗传吗/
#: 感冒会引起胸痛吗/胸痛怎么预防/挂什么科）：不按主诉处理
#: （第一百二十五轮 [5]）
_EDUCATIONAL_NO_CONTEXT_RE = re.compile(
    r"^(?:哪些人|什么人|哪类人|什么样的人)(?:容易|易患|易得|会|更易)"
    r"|^[^，。；]{1,12}(?:会|容易)(?:遗传|传染)(?:吗|么)?[？?]?$"
    r"|^[^，。；]{1,12}会(?:引起|导致|造成)[^，。；]{1,12}?(?:吗|么)"
    r"[？?]?$"
    r"|^[^，。；]{1,12}会不会[^，。；]{1,10}?[？?]?$"
    r"|^[^，。；]{1,12}会[^，。；]{1,10}?(?:吗|么)[？?]?$"
    r"|^[^，。；]{1,12}(?:怎么|如何)预防"
    r"|^[^，。；]{1,12}(?:挂|看)(?:什么|哪个)科"
)
#: 第186轮复核 [5]：显式过去公历年（2024年做了人流/清宫）同样是既往史；
#: 当年与未来年份不算（当年可能是近期手术）
_PAST_YEAR_ALTERNATION = "|".join(
    [str(year) for year in range(2000, datetime.now().year)]
    + [r"19\d{2}"]
)
#: 主诉中带明确年数的产后/流产后表述：已不是当前妊娠，不能据此
#: 把阴道出血判为孕产期出血（「产后2年，阴道出血」）
_PAST_OBSTETRIC_YEARS = re.compile(
    r"(?:产后|流产后|胎停后?|顺产后|引产后|"
    r"剖宫产(?:手术)?(?:术后|之后|以后|后)?|"
    r"剖腹产(?:手术)?(?:术后|之后|以后|后)?)\s*"
    r"(?:(?:已|已经|都|快|近|将近|差不多|已?满(?:了)?)\s*)?"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年|"
    r"(?:1[2-9]|[2-9][0-9])\s*个?月|十二\s*个?月|"
    r"十[二三四五六七八九]\s*个?月|"
    r"[二三四五六七八九]十[一二三四五六七八九]?\s*个?月)"
    # 「三年前流产过」「两年前胎停过一次」「N年前人流」
    r"|(?:[0-9一二两三四五六七八九十半几]+(?:多|几)?|好?多)"
    r"\s*年前[^，。；]{0,6}?(?:流产|胎停|人流|药流|引产|清宫)(?:过|了)?"
    # 第186轮复核 [5]：显式过去公历年（2024年做了人流/清宫）
    r"|(?:" + _PAST_YEAR_ALTERNATION + r")\s*年[^，。；]{0,8}?"
    r"(?:流产|胎停|人流|药流|引产|清宫)"
    # 「人流后一年」「药流后两年」「清宫术后一年」
    r"|(?:流产|人流|药流|引产|胎停|清宫)(?:手术|术)?(?:后|完|了|过)?\s*"
    r"(?:(?:已|已经|都|快|近|将近|差不多|已?满(?:了)?)\s*)?"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年)"
    # 「去年/前年/以前/曾经流产过」
    r"|(?:去年|前年|上年|以前|之前|曾经|既往)[^，。；]{0,6}?"
    r"(?:流产|胎停|人流|药流|引产|清宫)(?:过|了)?"
    # 「3年前分娩时/去年生孩子的时候」
    r"|(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年前|去年|前年|"
    r"多年前|以前|之前)[^，。；]{0,8}?"
    r"(?:分娩|生产|剖宫产|剖腹产|生孩子)"
    # 「曾经怀孕/去年怀孕过/既往怀孕史：2次」是既往史，不是当前
    # 妊娠（第一百四十七轮 [5]）
    # 「去年怀着孕的时候」同样是既往怀孕状态
    # （第一百四十九轮 [12]）
    r"|(?:去年|前年|早先|曾经|以前|之前)[^，。；]{0,4}?"
    r"怀着孕"
    # 「去年/前年没发现或不知道怀孕」是跨年既往发现语，
    # 不属于刚发现妊娠（第一百四十九轮 [12]）
    r"|(?:去年|前年|早先|多年前|前几年)[^，。；]{0,4}?"
    r"(?:没发现|没测出|没查出|不知道|不晓得)[^，。；]{0,2}?"
    r"(?:怀孕|妊娠|怀上)"
    r"|(?:曾经|以前|之前|去年|前年|既往|早些年|多年前)"
    # 认知/否定成分（之前不知道怀孕了/没发现怀孕）是刚发现妊娠，
    # 不是既往史（第一百四十八轮 [2]）
    r"(?:(?!不知道|不晓得|没发现|没测出|没查出|不确定|以为|"
    r"以为没)[^，。；]){0,4}?"
    r"(?:怀孕|妊娠|孕史|孕产史)"
    r"(?:史(?:[:：]\s*[0-9一二两三四五六七八九十]+(?:次|胎)?)?)?"
    r"(?:过|了)?"
)
#: 病史里的既往产科史（不再代表当前妊娠）。注意不要包含
#: 「已控制/妊娠期糖尿病」这类与当前妊娠并存的诊断/治疗状态
_HISTORY_PAST_OBSTETRIC = re.compile(
    r"(?:曾经|以前|去年|前年|多年前|既往|已流产|已结束|"
    # 产后/流产后/顺产后/引产后/胎停后的多年表述同样是既往史，
    # 与主诉路径的 _PAST_OBSTETRIC_YEARS 同口径
    r"(?:产后|流产后|顺产后|引产后|胎停后)\s*"
    r"(?:(?:已|已经|都|快|近|将近|差不多|已?满(?:了)?)\s*)?"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年|"
    r"(?:1[2-9]|[2-9][0-9])\s*个?月|十二\s*个?月)|"
    r"产后抑郁|"
    r"剖宫产(?:手术)?(?:术后|之后|以后|后)?\s*"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年|"
    r"(?:1[2-9]|[2-9][0-9])\s*个?月|十二\s*个?月)|"
    r"剖腹产(?:手术)?(?:术后|之后|以后|后)?\s*"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年|"
    r"(?:1[2-9]|[2-9][0-9])\s*个?月|十二\s*个?月)"
    r"|(?:[0-9一二两三四五六七八九十半几]+(?:多|几)?|好?多)"
    r"\s*年前[^，。；]{0,6}?(?:流产|胎停|人流|药流|引产|清宫)(?:过|了)?"
    r"|(?:" + _PAST_YEAR_ALTERNATION + r")\s*年[^，。；]{0,8}?"
    r"(?:流产|胎停|人流|药流|引产|清宫)"
    r"|(?:流产|人流|药流|引产|胎停|清宫)(?:手术|术)?(?:后|完|了|过)?\s*"
    r"(?:(?:已|已经|都|快|近|将近|差不多|已?满(?:了)?)\s*)?"
    r"(?:[0-9一二两三四五六七八九十]+(?:多|几)?\s*年|好?多年))"
)


def _current_history_text(history: str) -> str:
    """过滤掉病史中的既往产科记录，只保留可能代表当前妊娠的分句。"""
    kept = []
    for clause in re.split(r"[，。；;,.!?！？\n]", history):
        if _HISTORY_PAST_OBSTETRIC.search(clause):
            # 同一分句可能并存当前妊娠（「剖宫产术后3年现在怀孕8周」
            # 「产后两年又怀孕了」）：只剥离具体的既往产科短语，不能
            # 整句丢弃，否则同句的当前妊娠证据会一起消失。
            # 「曾经怀孕/去年孕早期出血/已流产」等泛化既往表述没有
            # 可剥离的具体短语（residue 不变），仍整句丢弃，避免把
            # 既往孕史当成当前妊娠
            residue = _PAST_OBSTETRIC_YEARS.sub("", clause)
            if residue == clause:
                continue
            residue = residue.strip(" ，,；;、")
            if residue:
                kept.append(residue)
            continue
        kept.append(clause)
    return "；".join(kept)


def _is_negated(prefix: str, suffix: str = "") -> bool:
    """前缀是否以否定结构结束（"没有"、"未见"、"无"…）。

    suffix 为短语之后、同一分句内的有限文本：枚举否定后面若跟着
    「加重/伴大汗/放射/不缓解」等阳性修饰（「无发热、咳嗽、胸痛加重」），
    说明最后一项其实是阳性描述，不能整组按否定处理。
    """
    if _ALMOST_PATTERN.search(prefix):
        return False
    stripped = prefix.rstrip()
    if _SUPERLATIVE_NOVELTY_RE.search(stripped):
        # 「从未有过的胸痛」是新发阳性描述，不是否定
        return False
    if _UNCERTAIN_QUESTION_RE.search(stripped):
        # 「不知道是不是胸痛」「有没有胸痛」「是否呼吸困难」是疑似，
        # 与妊娠不确定的既有口径一致：按阳性处理，不能漏报
        return False
    if _A_NOT_A_PREFIX_RE.search(stripped):
        # 「不确定撞没撞到头」：A 不 A 疑问同样按不确定阳性处理
        # （第一百零二轮 [2]）
        return False
    double_negation = _DOUBLE_NEGATION_SUFFIX_PATTERN.search(stripped)
    if double_negation is not None:
        # 转述否定「你不是说没有胸痛吗」：不是+说+没有+疑问语气
        # 是引用他人的否认，不是阳性（第九十七轮 [17]）
        if re.search(
            r"(?:不是|并非|并不是)说",
            double_negation.group(0),
        ) and re.match(r"[吗么嘛]", suffix.lstrip()):
            return True
        # 「不是没有胸痛」「并非没有呼吸困难」实际是阳性
        return False
    if re.search(
        r"(?:不|不能|无法|没有|未|难以)\s*(?:否认|隐瞒)(?:有)?\s*$",
        stripped,
    ):
        # 「不否认胸痛/不能否认有胸痛」是阳性描述
        # （第一百二十轮 [7]）
        return False
    if any(
        stripped.endswith(term) for term in _DOUBLE_NEGATION_SUFFIXES
    ):
        # 「不排除酮症酸中毒」是阳性警示，不是否定
        return False
    ruled_out = _RULED_OUT_TAIL.search(stripped)
    if ruled_out:
        stem = stripped[:ruled_out.start()].rstrip()
        if _RULED_OUT_SUFFIX_PATTERN.search(stem):
            # 「尚未完全排除是…」「暂时不除外为…」同样表示仍有可能
            return False
        # 「医生排除了酮症酸中毒」是已完成排除，按否定处理
        return True
    if re.search(
        r"(?:不|未|没|尚未|暂未|不能|无法|难以|别)"
        r"[^，。；,.!?！？\n]{0,4}(?:排除|除外)",
        stripped,
    ):
        # 「未排除发热和胸痛」：枚举项里的双重否定同样是阳性，
        # 不能按枚举否定吞掉后续症状
        return False
    # 「这不是胸痛吗/我不是胸痛吗」是反问而非否认：否定词后紧跟
    # 句尾疑问语气词时按阳性处理（第九十五轮 [1]）。否定词与短语
    # 之间允许填充词（不是有/不是明显的），转述框架（说不是/称不是）
    # 仍是否认（第九十六轮 [4]）
    rhetorical = re.search(
        rf"(?:不是|并非|并不是)(?:{_NEGATION_FILLERS})*(?:的)?\s*$",
        stripped,
    )
    if rhetorical is not None and re.match(r"[吗么嘛]", suffix.lstrip()):
        if re.search(
            r"(?:说|称|表示|认为|告诉|问)\s*$",
            stripped[: rhetorical.start()],
        ) is None:
            return False
    # 后置否定（「胸痛没有了」「发烧、咳嗽、胸痛都没有」）只作用于
    # 红旗症状主循环（_trailing_negation_in_clause）：孕产期出血等
    # 独立路径不能用「出血已经没有了」当作否认——早期妊娠出血已停
    # 仍需排查宫外孕/先兆流产（第一百轮 [1]）
    if _NEGATION_PATTERN.search(prefix):
        return True
    enum_negated = _enum_negated(prefix, suffix)
    if enum_negated and suffix:
        if _post_modifier_positive(suffix):
            return False
        if re.match(r"\s*(?:了|过|啦|起来了|起来)", suffix):
            # 短语自身带完成体（「无发热、宝宝抽搐了」「无咳嗽、
            # 说话不清了」）：被否定的枚举项之后是新的阳性事件
            # （第一百五十三轮 [1][9]）
            return False
    return enum_negated

#: 分句标点：否定判断只在同一分句内进行，避免上一句的「不」误伤下一句
CLAUSE_DELIMITERS = "，。；！？、,.!?;\n"
#: 前缀回溯允许跨过顿号：否定常以枚举形式覆盖整组症状
#: （「无发热、咳嗽、胸痛」），顿号不应截断否定范围
_PREFIX_DELIMITERS = CLAUSE_DELIMITERS.replace("、", "")

#: 枚举否定：「没有发烧和胸痛」「无发热、咳嗽及胸痛」「否认胸痛和呼吸困难」。
#: 只允许否定词 + 短症状项 + 枚举连接词，最后一项可以以连接词收尾
#: （短语本身就是最后一项）。含谓词/转折词（突发、加重、但…）时不匹配，
#: 避免把「无诱因、突发胸痛」误判为否定。
#: 只用完整否定词：裸「不」常出现在「说话不清/不适」等形容词里
_ENUM_NEGATION_PATTERN = re.compile(
    r"(?:没有|没|无|未|否认)"
    r"(?:出现|伴有|伴随|感|有|见|见到|任何|明显|明确|特殊|显著)?"
    r"[^，。；！？,.!?;\n但|只就仅]{1,8}?"
    r"(?:(?:、|和|及|与|或者|以及|或)"
    r"[^，。；！？,.!?;\n但|只就仅]{0,8}?)*"
    r"(?:、|和|及|与|或者|以及|或)?\s*$"
)
#: 枚举项里出现这些词时按阳性处理（症状修饰/转折/加重）
_ENUM_POSITIVE_CUES = (
    "突发", "剧烈", "加重", "持续", "缓解", "出现", "但", "却",
    "越来越", "不能", "无法", "伴有", "伴随", "放射", "撕裂",
    # 「咳嗽并有/还有/同时有胸痛」：并列引出的是新增阳性症状
    # （第一百一十一轮 [2]）
    "并有", "还有", "同时有", "并伴有", "并出现",
    "压榨", "难忍", "明显", "反复",
    # 转折词后的症状是真实主诉（没有呕吐、只是胸痛）
    "只是", "就是", "仅仅", "只为", "仅为", "不过",
    # 第188轮 [2]：双字转折/追加连接词同样终止枚举否定
    # （没有胸痛、反而呼吸困难；没有发烧、可是胸痛）
    "反而", "同时", "可是", "然而", "加上", "而且", "并且", "而是",
    "冷汗", "冒冷汗", "偶发", "偶尔", "偶感", "偶见", "间或",
    # 第192轮 [2]：晕倒/昏倒是事件性阳性体征，与冷汗同口径
    "晕倒",
)


def _clause_prefix(text: str, start: int, lookback: int = 64) -> str:
    """返回短语之前、同一分句内的有限长度前缀。

    窗口需容纳「尚未能完全排除」这类较长的双重否定结构；顿号不截断
    前缀，让枚举否定（「无发热、咳嗽、胸痛」）能看到整组症状。
    """
    boundary = start
    while boundary > 0 and text[boundary - 1] not in _PREFIX_DELIMITERS:
        boundary -= 1
    return text[max(boundary, start - lookback):start]


#: 短语之后的阳性修饰：枚举否定不能吞掉「胸痛加重/伴大汗/放射…」。
#: 持续时间同样是阳性证据：「无发热、胸痛已持续2小时」是真实胸痛
_POST_POSITIVE_CUES = (
    "加重", "加剧", "恶化", "难忍", "剧痛", "大汗", "出汗",
    "冷汗", "冒冷汗", "虚汗",
    "放射", "越来越", "不缓解", "不能缓解", "持续不缓解",
    "没缓解", "没有缓解", "无缓解", "未缓解", "未见缓解",
    "没好转", "没有好转", "无好转", "未见好转",
    # 常见程度修饰同样是阳性证据（无发热、胸痛剧烈/得厉害）
    "剧烈", "明显", "严重", "厉害", "得很", "得厉害", "难忍",
    # 偶发/阵发性描述是真实发作而不是否认
    "偶发", "偶尔", "偶感", "偶见", "间或", "间发", "阵发",
    "好几次", "多次", "反复",
)
#: 第192轮 [2]：枚举否定后缀专用阳性线索（在 _POST_POSITIVE_CUES 之上
#: 补「晕倒」；不能直接并入 _POST_POSITIVE_CUES——定义问句剥离前缀后
#: 的 symptom_course 也用它，「什么情况下会晕倒」会被当成真实主诉）
_ENUM_POST_POSITIVE_CUES = tuple(_POST_POSITIVE_CUES) + ("晕倒",)
#: 后置否定旁若出现这些持续/程度修饰，说明前面的症状是阳性主诉
#: （「持续胸痛、呼吸困难都没有」）（第一百轮 [5]）
_TRAILING_NEGATION_POSITIVE_CUES = tuple(_POST_POSITIVE_CUES) + (
    "持续", "一直", "反复", "频繁", "经常", "总是", "老是", "越来越",
)
#: 患者本人当前病程线索：科普引用分支专用，不复用为枚举否定服务的
#: 偶发/冷汗等阳性词（「文章说偶尔胸痛没事」不是本人病程）
_CURRENT_COURSE_CUES = (
    "加重", "加剧", "恶化", "难忍", "剧痛", "大汗", "出汗",
    "冷汗", "冒冷汗", "虚汗",
    "放射", "越来越", "不缓解", "不能缓解", "持续不缓解",
    "剧烈", "明显", "严重", "厉害", "得很", "得厉害",
    # 「现在还疼/还在痛/仍然疼/还喘」是当前持续病程而非定义
    # （第一百零八轮 [2]）
    "还疼", "还在疼", "还在痛", "还痛", "仍然疼", "仍然痛", "仍疼",
    "一直疼", "一直痛", "还喘", "还在喘", "还在发烧", "还发烧",
    "还烧", "还在出血",
    # 未带固定严重度词的口语当前症状（我有点疼/现在还在抽/还有血）
    # （第一百零九轮 [6]）
    "有点疼", "有点痛", "还有点疼", "还有点痛", "还是疼", "还是痛",
    "现在疼", "现在痛", "还在抽", "现在还在抽", "还有血", "有点血",
    "还有点血",
    # 口语严重度/躯体反应（疼得受不了/很疼/疼得直冒汗）同样是
    # 当前病程证据（第一百一十二轮 [1]）
    "受不了", "难以忍受", "很疼", "很痛", "特别疼", "特别痛",
    "好疼", "好痛", "太疼", "疼死了", "疼得直冒汗", "直冒汗",
    "疼得打滚", "很难受",
)
#: 强度出汗的常见语序：出汗得厉害（补语）/汗出得厉害（倒装）/
#: 出了好多汗、浑身是汗、汗很多（量化）。紧贴形态由第九十八轮
#: [1] 引入，补语与量化形态是同一语义的漏改（第九十九轮 [3][13]）
_SWEAT_INTENSITY_RE = re.compile(
    r"出汗\s*(?:得|的|到)?\s*"
    r"(?:特别|很|非常|明显|厉害|严重|不止|大量|较多|好多|很多|挺多)"
    r"|汗\s*(?:出|流|冒)?\s*(?:得|的)?\s*"
    r"(?:特别|很|非常|明显|厉害|严重|多)"
    r"|(?:出了?|流了?|冒了?)\s*"
    r"(?:好多|很多|大量|不少|一身|满头|满身)(?:的)?汗"
    r"|(?:浑身|全身|满头|一身)(?:都|全)?(?:是|的)?汗"
    r"|汗如雨下|大汗淋漓"
)


def _sweat_intensity_positive(text: str) -> bool:
    """文本是否含未被否定的强度出汗（「没有出很多汗」不算）。

    匹配位置前同一分句若紧邻否定词（没有/没/未/无/不再），该次
    匹配是患者的否认表述，不能当作阳性证据（第一百轮 [12]）。
    """
    text = str(text or "")
    for match in _SWEAT_INTENSITY_RE.finditer(text):
        before = text[max(0, match.start() - 8):match.start()]
        clause_tail = re.split(r"[，。；！？,.!?;\n]", before)[-1]
        if re.search(
            r"(?:没有|没|未|无|不再|不)[^，。；！？,.!?;\n]{0,3}$",
            clause_tail,
        ):
            continue
        return True
    return False
_POST_DURATION_RE = re.compile(
    r"(?:已|已经|有)?\s*(?:持续|发作|反复)?\s*"
    r"[0-9一二两三四五六七八九十半几]+\s*"
    r"(?:个)?(?:多|来)?\s*"
    r"(?:秒钟|秒|刻钟|分钟|小时|天|日|周|星期|礼拜|个?月|年)"
)
#: 出血量/发作次数也是阳性证据（无发热、咯血约50毫升/咯血一口）
_POST_QUANTITY_RE = re.compile(
    r"(?:约|大约|差不多)?\s*[0-9一二两三四五六七八九十半几]+"
    r"(?:\.\d+)?\s*(?:毫升|ml|mL|口|次|阵)"
)


#: 第192轮 [2]：枚举否定之后紧跟顿号/逗号时，只有后续片段以这些
#: 阳性修饰/伴随词开头才跨标点纳入修饰窗口（无发热、胸痛，大汗淋漓）；
#: 下一分句的其它症状病程（胸痛，腹泻两天）不能算到本短语上（复核 [4]）
_ENUM_MODIFIER_FOLLOW_LEADS = (
    "伴", "且", "并", "还有", "同时", "加重", "加剧", "恶化", "越来越",
    "放射", "大汗", "冷汗", "冒冷汗", "直冒汗", "虚汗", "晕倒", "剧烈",
    "明显", "严重", "厉害", "得很", "难忍", "不缓解", "未缓解",
    "没缓解", "没有缓解", "无缓解", "未见缓解", "没好转", "没有好转",
    "无好转", "未见好转", "持续", "一直", "反复", "频繁", "经常",
    "总是", "老是", "偶发", "偶尔", "阵发", "间或", "好几次", "多次",
)


#: 第193轮 [7]：这些前导词既能修饰原短语，也能修饰下一分句的新症状
#: （无发热、胸痛，反复咳嗽三天）：后接新症状词时按新分句处理，不能
#: 跨逗号当成前一被否定症状的阳性修饰
_ENUM_MODIFIER_NEW_SYMPTOM_LEADS = (
    "明显", "严重", "剧烈", "反复", "频繁", "经常", "总是", "老是",
    "偶发", "偶尔", "偶感", "偶见", "阵发", "间或", "间发",
    "好几次", "多次", "持续", "一直",
)
_ENUM_NEW_SYMPTOM_TERMS = (
    "咳嗽", "咳痰", "咯血", "咳血", "发烧", "发热", "低烧", "高烧",
    "腹泻", "拉肚子", "呕吐", "恶心", "腹痛", "肚子痛", "肚子疼",
    "头疼", "头痛", "头晕", "眩晕", "胸闷", "气短", "呼吸困难",
    "喘息", "气喘", "心悸", "心慌", "水肿", "浮肿", "皮疹", "疹子",
    "瘙痒", "盗汗", "乏力", "疲劳", "抽搐", "惊厥", "麻木",
    "发麻", "咽痛", "嗓子疼", "鼻塞", "流鼻涕", "打喷嚏",
    # 第193轮复核 [R1]：泛称「疼痛」指向前一被否定症状本身
    # （持续疼痛两小时/剧烈疼痛），不是下一分句的新症状
    "胸痛", "背痛", "腰痛", "关节痛", "肌肉痛", "抽筋", "打嗝",
    "反酸", "烧心", "便秘", "便血", "尿频", "尿痛", "血尿", "晕倒",
    # 第194轮 [6]：白名单外的红旗新症状（呕血/晕厥/黑便/鼻出血等）
    # 同样按新分句处理，不能被「反复/持续」当成本短语的阳性修饰
    "呕血", "吐血", "晕厥", "昏厥", "黑便", "柏油便", "血便", "便黑",
    "鼻出血", "流鼻血", "鼻衄", "尿血", "血尿", "咯血", "咳血",
    "喷射性呕吐", "意识模糊", "昏迷", "休克", "抽搐",
)
#: 第193轮 [5]：枚举否定后以疼痛谓语开头的续句（疼了三天/疼得直冒汗/
#: 一直疼/持续疼）同样是阳性病程，不能当作空后缀继续否定
#: 第194轮 [1][6]：允许叠用副词（现在还疼/现在还在疼/还是疼）与
#: 「疼痛+时长/程度」（疼痛三天/疼痛两小时/疼痛剧烈）
_ENUM_PAIN_ADVERB = (
    r"(?:一直|持续|还|还是|仍然|仍|现在|目前|正在|已经|已|有点|有些|"
    r"很|特别|非常|太|好|在|也|都)"
)
_ENUM_PAIN_CONTINUATION_RE = re.compile(
    _ENUM_PAIN_ADVERB + r"{0,3}\s*(?:在)?\s*(?:疼(?:痛)?|痛)"
    r"(?=$|了|得|的|着|起来|呢|啊|呀|很|剧烈|明显|严重|厉害|难忍|"
    r"受不了|不止|不停|"
    r"不断|直冒汗|冒汗|打滚|死了|极了|[0-9一二两三四五六七八九十半几]|"
    # 第194轮复核 [T1]：疼痛名词后的病程/时长变体（疼痛持续三天/
    # 已持续两小时/加重/加剧/恶化/越来越重/一直/有三天）
    # 第195轮 [3]：已经三天/已经有三天/有明显加重/至今未缓解/仍未缓解
    r"持续|一直|加重|加剧|恶化|越来越|更|"
    r"已(?:经)?(?:持续|有|[0-9一二两三四五六七八九十半几])|"
    r"已(?:经)?(?:明显|持续)?(?:加重|加剧|恶化)|"
    r"有(?:明显)?(?:加重|加剧|恶化|缓解|好转)|"
    r"有[0-9一二两三四五六七八九十半几]|"
    r"至今(?:仍|还)?(?:未|没有?)(?:明显)?(?:缓解|好转)|"
    r"(?:仍|还|均)(?:然)?(?:未|没有?|不)(?:明显)?(?:缓解|好转))"
)
#: 第196轮 [2]：省略「疼痛/疼」谓语的同症状病程变化与未缓解续句
#: （无发热、胸痛，有明显加重/至今未缓解/现在未缓解）同样撤销枚举否定
#: 第197轮复核 [1]：与 _enum_negated 新分句时间词表同源的时间词
_ENUM_COURSE_TIME_PREFIXES = (
    "昨天晚上", "昨天早上", "今天早上", "今天上午", "今天中午",
    "今天下午", "今天晚上", "今天早晨", "今天傍晚", "一大早",
    "过了一会儿", "过了会儿", "过了一阵", "这段时间", "这阵子",
    "今天", "今日", "今儿", "今早", "今晨", "今夜", "今晚",
    "昨夜", "昨晚", "昨儿", "昨天", "前天", "刚才", "刚刚", "现在",
    "目前", "最近", "这两天", "这几天", "前两天", "前几天",
    "前些天", "上个月", "上周", "这周", "后来", "之后", "此后",
    "随后", "然后", "接着", "早上", "早晨", "清晨", "上午", "中午",
    "下午", "晚上", "傍晚", "半夜", "夜里", "深夜", "凌晨", "白天",
    "每天", "每晚", "每早", "当天", "当晚",
)
_ENUM_COURSE_CONTINUATION_RE = re.compile(
    r"^(?:现在|目前|至今|如今|目前来看|一直|还|还是|仍|仍然|依然|"
    r"均|尚|已|已经|"
    # 第197轮 [1] 及复核 [1]：病程续句前的时间词（持续两天，今天加重了/
    # 今晚未缓解）与 _enum_negated 词表同步
    + "|".join(
        sorted(_ENUM_COURSE_TIME_PREFIXES, key=len, reverse=True)
    )
    + r")*\s*"
    r"(?:"
    r"有(?:明显|持续)?(?:加重|加剧|恶化|缓解|好转)"
    r"|(?:未|没有?|不)(?:明显)?(?:缓解|好转)"
    r"|(?:明显|持续)?(?:加重|加剧|恶化)"
    r")"
    r"(?=$|[了啦呀啊呢吧嘛，。；、,.!?！？\s]|而|反|并|且|还|"
    r"趋势|倾向|迹象|表现)"
)
_ENUM_PAIN_POSITIVE_RE = re.compile(
    r"(?:一直|持续|还|还是|仍然|仍|现在|目前|正在|在)\s*(?:在)?\s*"
    r"(?:疼|痛)"
    # 第193轮复核 [R5]：裸「疼/痛」必须位于后缀开头/标点或程度副词之后，
    # 不能把「和腹痛/牙痛」的构词尾字当成阳性疼痛谓语
    r"|(?:(?:^|(?<=[，。；,.!?！？\s])|(?<=[很太特别好都非常有点些都还也仍更最挺]))"
    r"(?:疼|痛)\s*(?:了|得|着|起来|呢|死了|极了|厉害|难忍|受不了|"
    r"不止|不停|不断|直冒汗|打滚))"
    r"|(?:(?:^|(?<=[，。；,.!?！？\s])|(?<=[很太特别好都非常有点些还也仍更最挺]))"
    r"(?:疼|痛)(?=$|[，。；,.!?！？\s]))"
)


#: 第195轮复核 [1]：省略「疼痛/疼」谓语的同症状程度续句（一直很厉害/
#: 持续难受得很/持续更厉害/持续非常严重）仍属本短语的阳性修饰，
#: 改默认新分句后不能把这类程度描述吞成下一分句
_ENUM_DEGREE_CONTINUATION_RE = re.compile(
    r"^(?:(?:很|非常|特别|太|更|更加|异常|格外|极其|十分|比较|越发|愈发)"
    r"\s*(?:厉害|剧烈|严重|明显|难忍|难受|重)"
    r"|难受(?:得很)?|得(?:厉害|要命|很))"
)


#: 第195轮复核二 [1]、复核三 [3]：省略「疼痛/疼」谓语的程度/出汗续句
#: （持续剧痛/持续出冷汗/持续出虚汗/冒虚汗/流冷汗/持续得非常厉害）
#: 同样属本短语的阳性修饰
_ENUM_SAME_PHRASE_EXTRA_RE = re.compile(
    r"^(?:剧痛|剧疼|(?:出|冒|流)?(?:虚汗|冷汗|大汗)|出汗|"
    r"全身冷汗|满身(?:大)?汗|直冒汗|冒冷汗|冷汗|大汗|大汗淋漓|"
    r"得(?:非常|特别|格外|很)?(?:厉害|严重|剧烈|难受))"
)


def _enum_tail_new_symptom(rest: str) -> bool:
    """第196轮 [6]：片段剥掉嵌套修饰前导词后是否以新症状开头。"""
    text = str(rest or "").lstrip(" \t，,、；;")
    for _ in range(6):
        if not text:
            return False
        # 第197轮 [1]：先剥前导时间词（持续两天，今天腹泻了仍是新症状）
        stripped_time = False
        for time_word in _ENUM_COURSE_TIME_PREFIXES:
            if text.startswith(time_word):
                text = text[len(time_word):].lstrip(" \t，,、；;")
                stripped_time = True
                break
        if stripped_time:
            continue
        if text.startswith(_ENUM_NEW_SYMPTOM_TERMS):
            return True
        matched = None
        for lead in _ENUM_MODIFIER_FOLLOW_LEADS:
            if text.startswith(lead):
                matched = lead
                break
        if matched is None:
            particle = re.match(r"^(?:了|的|啊|呀|呢|吧|嘛|啦|哦)+", text)
            if particle:
                text = text[particle.end():].lstrip(" \t，,、；;")
                continue
            return False
        text = text[len(matched):].lstrip(" \t，,、；;")
    return text.startswith(_ENUM_NEW_SYMPTOM_TERMS)


def _enum_same_phrase_continuation(remainder: str) -> bool:
    """第195轮 [7]：前导修饰词后的片段是否仍是同一症状的续写。

    仅疼痛病程（持续疼痛两小时/剧烈疼痛）、程度续句（一直很厉害）、
    同词程度/时长续写或「发作」算同一短语；腰疼/寒战/耳鸣等其它
    症状一律视为下一分句。
    第196轮 [6]：时长/前导词后紧跟新症状（持续两天腹泻/持续剧烈
    咳嗽/反复三天低烧）属于下一分句，不能仅凭时长或前导词开头并回。
    """
    text = str(remainder or "").lstrip()
    if not text:
        return True
    if re.fullmatch(r"(?:了|的|啊|呀|呢|吧|嘛|啦|哦)+", text):
        return True
    # 第197轮 [1]：递归回来的片段仍是同症状病程续句（今天加重了/现在未缓解）
    if _ENUM_COURSE_CONTINUATION_RE.match(text):
        return True
    if _ENUM_PAIN_CONTINUATION_RE.match(text):
        return True
    extra_match = _ENUM_SAME_PHRASE_EXTRA_RE.match(text)
    if extra_match:
        rest = text[extra_match.end():].lstrip()
        return not rest.startswith(_ENUM_NEW_SYMPTOM_TERMS)
    degree_match = _ENUM_DEGREE_CONTINUATION_RE.match(text)
    if degree_match:
        # 第195轮复核 [1]：程度续句后不能再接其它症状名词
        rest = text[degree_match.end():].lstrip()
        if not rest or rest.startswith(("了", "的", "啊", "呀", "呢")):
            return True
        if rest.startswith(_ENUM_NEW_SYMPTOM_TERMS):
            return False
        return _POST_DURATION_RE.match(rest) is not None
    if text.startswith(("发作", "发作性")):
        return True
    dur_match = _POST_DURATION_RE.match(text)
    if dur_match:
        rest = text[dur_match.end():].lstrip(" \t，,、；;")
        # 第197轮 [1]：时长后接时间词+病程变化/未缓解仍属同一短语续句
        # （持续两天，今天加重了/现在未缓解/至今未缓解不能吞掉胸痛）
        if _ENUM_COURSE_CONTINUATION_RE.match(rest):
            return True
        if _enum_tail_new_symptom(rest):
            return False
        return _enum_same_phrase_continuation(rest)
    for lead in _ENUM_MODIFIER_FOLLOW_LEADS:
        if text.startswith(lead):
            rest = text[len(lead):].lstrip(" \t，,、；;")
            if not rest:
                return True
            if _ENUM_COURSE_CONTINUATION_RE.match(rest):
                return True
            if _enum_tail_new_symptom(rest):
                return False
            dur = _POST_DURATION_RE.match(rest)
            if dur:
                tail = rest[dur.end():].lstrip(" \t，,、；;")
                if _enum_tail_new_symptom(tail):
                    return False
            return True
    return False


def _enum_modifier_continuation(rest: str) -> bool:
    """跨过顿号/逗号后的片段是否是紧邻的阳性修饰短语。"""
    text = str(rest or "").lstrip()
    if not text:
        return False
    # 第194轮 [1][6]：先直接匹配疼痛续句正则（"还是疼" 不会被
    # 先剥「还」变成「是疼」而漏判），再尝试剥前导词后匹配
    if _ENUM_PAIN_CONTINUATION_RE.match(text):
        return True
    # 第196轮 [2]：省略疼痛谓语的病程变化/未缓解续句
    if _ENUM_COURSE_CONTINUATION_RE.match(text):
        return True
    stripped = text
    for prefix in ("已经", "还在", "仍然", "还是", "目前", "已", "还", "仍"):
        if stripped.startswith(prefix):
            stripped = stripped[len(prefix):].lstrip()
            break
    if _ENUM_PAIN_CONTINUATION_RE.match(stripped):
        return True
    if _ENUM_COURSE_CONTINUATION_RE.match(stripped):
        return True
    text = stripped
    matched_lead = None
    for lead in _ENUM_MODIFIER_FOLLOW_LEADS:
        if text.startswith(lead):
            matched_lead = lead
            break
    if matched_lead is not None:
        if matched_lead in _ENUM_MODIFIER_NEW_SYMPTOM_LEADS:
            # 第193轮 [7]：前导词后紧跟新症状（反复咳嗽三天/阵发性咳嗽），
            # 是下一分句而非本短语的修饰
            # 第195轮 [7]：有限症状白名单改为默认新分句——只有确为同一
            # 症状的病程/程度续写才并回本短语，腰疼/寒战/耳鸣等白名单外
            # 新症状不再把前面被枚举否定的胸痛反转成阳性急症
            remainder = text[len(matched_lead):].lstrip()
            remainder = re.sub(r"^(?:性|的|地)", "", remainder)
            if not _enum_same_phrase_continuation(remainder):
                return False
        return True
    return _POST_DURATION_RE.match(text) is not None


def _clause_suffix(text: str, start: int, lookahead: int = 12) -> str:
    """返回短语之后、同一分句内的有限长度文本（顿号/逗号即截断）。

    第192轮 [2]：若顿号/逗号后紧邻的是阳性修饰短语（大汗淋漓/放射到
    左肩/持续两小时/加重），再跨过该标点把它纳入修饰窗口；其它分句
    （腹泻两天/打了两次喷嚏）不纳入（复核 [4]）。
    """
    boundary = start
    while (
        boundary < len(text)
        and text[boundary] not in CLAUSE_DELIMITERS
    ):
        boundary += 1
    primary = text[start:min(boundary, start + lookahead)]
    if len(primary) >= lookahead or boundary >= len(text):
        return primary
    if text[boundary] not in "、，,":
        return primary
    after = text[boundary:]
    stripped_after = re.sub(r"^[、，,\s]+", "", after)
    if not _enum_modifier_continuation(stripped_after):
        return primary
    extra = lookahead - len(primary)
    return primary + text[boundary:boundary + extra]


#: 静态程度描述：被否定时说明症状被否认（胸痛不明显）
_STATIC_DEGREE_CUES = (
    "剧烈", "明显", "严重", "厉害", "得很", "得厉害", "难忍",
)


def _post_modifier_positive(suffix: str) -> bool:
    # 「胸痛不明显/不剧烈」：静态程度词前的否定说明症状被否认；
    # 但「胸痛没加重/未恶化」只是否认变化，胸痛本身仍是主诉，
    # 变化类线索（加重/恶化/放射/大汗…）不受否定语缀影响
    if suffix.lstrip().startswith(
        ("伴", "且", "并有", "还有", "同时有", "并出现", "并伴有")
    ):
        # 「无发热、胸痛伴冷汗」「咳嗽并有胸痛」：伴随/并列成分是新增
        # 阳性描述（第一百一十一轮 [2]）
        return True
    for cue in _ENUM_POST_POSITIVE_CUES:
        for match in re.finditer(re.escape(cue), suffix):
            start = match.start()
            if (
                cue in _STATIC_DEGREE_CUES
                and start > 0
                and suffix[start - 1] in "不没无未"
            ):
                continue
            return True
    # 第193轮 [5]：疼痛谓语+时长/程度/持续修饰（疼了三天/疼得直冒汗/
    # 一直疼/持续疼）是阳性病程，不能继续按枚举否定吞掉
    if _ENUM_PAIN_POSITIVE_RE.search(suffix) is not None:
        return True
    if _POST_DURATION_RE.search(suffix) is not None:
        return True
    return _POST_QUANTITY_RE.search(suffix) is not None


def _enum_negated(prefix: str, suffix: str = "") -> bool:
    """否定词是否以枚举形式覆盖到前缀末尾（含「和/、/及」连接）。"""
    match = _ENUM_NEGATION_PATTERN.search(prefix)
    if not match:
        return False
    span = match.group(0)
    # 必须存在显式枚举连接词，否则交给 _NEGATION_PATTERN 判断，
    # 避免把「无明显诱因的」这类普通修饰当成枚举否定
    if not any(sep in span for sep in ('、', '和', '及', '与', '以及', '或', '或者')):
        return False
    # 否定词后的第一项必须是常见症状/体征词：「全身无力、」「没有
    # 力气、」「无诱因、」「未婚、」里的无/没/未是词的一部分，不能
    # 让它否定后面的真实症状
    neg_word = re.match(r"(?:没有|没|无|未|否认)", span)
    body = span[neg_word.end():] if neg_word else span
    body = re.sub(
        r"^(?:出现|伴有|伴随|感|有|见|见到|任何|明显|明确|特殊|显著)",
        "",
        body,
    )
    first_item = re.split(r"、|和|及|与|以及|或|或者", body, maxsplit=1)[0]
    if not any(term in first_item for term in _ENUM_NEGATED_FIRST_TERMS):
        return False
    # 显式肯定项（有/偶有/时有/少量/有痰…）或急性修饰（突然/突发）
    # 会终止否定范围：「无发热、有咯血」「无发热、突然胸痛」不是
    # 在否认咯血/胸痛；裸症状枚举（无发热、咳嗽、胸痛）仍整体否定
    items = re.split(r"或者|以及|或|和|及|与|、", body)
    for item in items[1:]:
        text_item = item.strip()
        if not text_item:
            continue
        if text_item.startswith(
            ("有", "偶有", "时有", "稍有", "少量", "有痰", "出现",
             "伴有", "伴随", "偶发", "偶尔", "偶感", "偶见", "间或",
             "间发", "阵发", "反复", "多次")
        ):
            return False
        # 断句判定前先剥离可选主语与「从/自」前缀：「无咳嗽、我今
        # 天抽搐了」「无发热、宝宝今晨发烧了」同样是新分句
        # （第一百五十二轮 [4]）
        subject_stripped = _ENUM_SUBJECT_STRIP_RE.sub("", text_item)
        subject_stripped = re.sub(
            r"^(?:从|自)\s*", "", subject_stripped
        )
        if subject_stripped != text_item and re.match(
            r"^(?:说|讲|称|喊|表示|反映|告诉|嚷|哭诉)",
            subject_stripped,
        ):
            # 亲属转述自己的症状是新分句：「没有发烧、外婆说胸口疼」
            # （第一百五十五轮 [2]）
            return False
        if subject_stripped != text_item and not subject_stripped.strip():
            # 末尾枚举项只有主语（「无发热、宝宝」）：主语之后就是
            # 被匹配的短语本身，属于新的分句（第一百五十三轮 [1]）；
            # 短语后紧跟明确否认（已排除/未见）时仍按否定
            # （第一百五十四轮 [5]）
            if suffix and re.match(
                r"\s*(?:已|已经|均)?\s*(?:排除|除外|未见|未出现|"
                r"没发现|不存在|不明显|阴性|缓解|好了|停了|没有了)",
                suffix,
            ):
                return True
            return False
        if subject_stripped.startswith(
            # 顿号后接时间/顺序词是新分句：「无咳嗽、今天抽搐了」
            # 不是在否认抽搐（第一百五十一轮 [1]；词表补全见
            # 第一百五十二轮 [1]、第一百五十三轮 [7]）
            ("今天", "今日", "今早", "今晨", "今夜", "今晚", "昨夜",
             "昨晚", "晚间", "昨天", "昨儿", "今儿",
             "前天", "刚才", "刚刚", "现在", "目前", "最近",
             "这两天", "这几天", "前两天", "前几天", "上周", "这周",
             "上个月", "这段时间", "这阵子", "然后", "接着", "后来",
             "随后", "之后", "此后", "早上", "早晨", "清晨", "上午",
             "中午", "下午", "晚上", "傍晚", "半夜", "夜里", "深夜",
             "凌晨", "白天", "每天", "每晚", "每早", "当天", "当晚",
             "一大早", "过了一会儿", "过了会儿", "过了一阵")
        ):
            return False
        if subject_stripped != text_item and re.search(
            # 主语后接完成体事件（我抽搐了/宝宝发烧了）是新的阳性
            # 描述，不是被否定的枚举项（第一百五十二轮 [4]）
            r"(?:抽搐|发烧|发热|咯血|胸痛|呼吸困难|晕倒|昏迷|"
            r"出血|头痛|头晕|呕吐|心慌|胸闷|腹痛)(?:了|过|起来)",
            subject_stripped,
        ) is not None:
            return False
        if text_item.endswith(("伴", "并", "且")):
            # 「无发热、咳嗽伴胸痛」：伴发成分是新的阳性描述
            return False
        if any(
            cue in text_item
            for cue in ("突然", "突发", "偶发", "偶尔", "偶感", "偶见",
                        "间或", "阵发", "反复发作", "好几次")
        ):
            return False
    # 阳性线索只在剥离否定词与填充词后的枚举正文上判断：
    # 「没有出现胸痛和呼吸困难」里紧跟否定词的「出现」不是阳性线索
    return not any(cue in body for cue in _ENUM_POSITIVE_CUES)


def _positive_mention(text: str, phrase: str) -> bool:
    """短语是否在同一分句内以非否定形式出现。"""
    start = text.find(phrase)
    while start != -1:
        prefix = _clause_prefix(text, start)
        suffix = _clause_suffix(text, start + len(phrase))
        if not _is_negated(prefix, suffix):
            return True
        start = text.find(phrase, start + len(phrase))
    return False


def has_positive_mention(text: str, phrase: str) -> bool:
    """公开的否定感知匹配：短语是否以患者当前状态出现。

    供风险评估等 Skill 复用，避免「没有胸痛」「不严重」被当作阳性症状。
    """
    return _positive_mention(text, phrase)

#: 回答中出现这些词可能构成就医建议
VISIT_ADVICE_TERMS = ("就医", "就诊", "看医生", "急诊", "医院", "救护车")
#: 紧邻就医建议前的否定表达（"不建议您现在立刻去医院"）
_VISIT_NEGATIONS = (
    "不建议", "不推荐", "不主张", "无需", "不用", "不必", "不需要",
    "没有必要", "并非", "不是", "暂不", "先不", "不急着", "不必要",
    "不应", "不应该", "不要", "别", "不宜",
    "可以不去", "没必要", "用不着", "无需去", "不必去", "不用去",
    "不去", "先不去", "暂时不去", "目前不去", "不打算去",
)
#: 就医短语前的否定窗口：否定词出现在前 12 字内，且其后到短语之间
#: 不能有建议提示词（"没有明显诱因也应去医院"是建议）。
#: 长词优先匹配，覆盖「没能及时/没来得及/没办法/没人送我去」等自然语序
_VISIT_NEGATION_WORD = re.compile(
    r"(?:没来得及|没有及时|没能及时|未能及时|没有能|没有办法|没办法"
    r"|没时间|没有时间|来不及|尚未|还没|并未|未曾|从未|并无|无法|不能"
    r"|没|未|无)"
)
#: 「没严重到必须/未到需要……的程度」式阈值否定（含拨打 120 的劝阻）
_VISIT_NOT_SEVERE_PATTERN = re.compile(
    r"(?:没有|没|未)(?:有)?(?:严重|厉害)?到"
    r"(?:必须|需要|要|非得|一定|该|得)?"
    r"(?:去|到|送|再|赶|带|叫|打|拨)?\s*$"
)
#: 否定词之后出现这些词说明是在给建议，不是否定描述
_VISIT_CUE_IN_TAIL = re.compile(
    r"(?:建议|推荐|请|需要|需|必须|务必|尽快|立即|马上|及时|最好|可以"
    r"|前往|应(?:该|当)?|尽早|必要时|赶快)"
)

#: 就医词之后的后置否定：「医院就别去了」「医院不用去了」「急诊别去了」。
#: 句首就是「医院/急诊」时前缀为空，只有检查后缀才能识别劝阻。
_VISIT_POST_NEGATION = re.compile(
    r"^\s*(?:就|还是|也|都|最好|先|暂时|以后再)?\s*"
    r"(?:别|不用|不必|不需要|没必要|无需|用不着|不要|不能|不可以)"
    r"\s*(?:再|先|急着|着急)?\s*(?:去|到|跑|折腾)?\s*(?:了)?"
)
#: 「去医院也没用/医院去了也白去」式劝阻
_VISIT_USELESS_NEGATION = re.compile(
    r"^\s*(?:去|到|再)?\s*(?:了)?\s*(?:也|都)?\s*"
    r"(?:没用|没有用|没意义|没有意义|白去|白搭|来不及)"
)


def _visit_suffix_negated(sentence: str, end: int) -> bool:
    """就医词之后是否紧跟劝阻语（且其后没有再给出建议）。"""
    tail = sentence[end:end + 16]
    match = None
    for pattern in (_VISIT_POST_NEGATION, _VISIT_USELESS_NEGATION):
        found = pattern.search(tail)
        if found and (match is None or found.end() > match.end()):
            match = found
    if match is None:
        return False
    rest = sentence[end + match.end():end + match.end() + 12]
    return not _VISIT_CUE_IN_TAIL.search(rest)


def _visit_prefix_negated(prefix: str) -> bool:
    """就医短语前的分句是否是否定描述（就医建议与 120 呼救共用）。"""
    tail = prefix.rstrip()[-12:]
    if _VISIT_NOT_SEVERE_PATTERN.search(tail):
        return True
    match = _VISIT_NEGATION_WORD.search(tail)
    if not match:
        return False
    between = tail[match.end():]
    return not _VISIT_CUE_IN_TAIL.search(between)
_VISIT_CLAUSE_PATTERN = re.compile(r"[。；;！!？?，,\n]")
_QUESTION_MARKERS = ("是否", "要不要", "需不需要", "该不该", "用不用")
#: 就医建议通常带有这些祈使/建议词；仅有「医院」等名词不够
_VISIT_ADVICE_CUES = (
    "建议", "推荐", "请", "需要", "需", "必须", "务必",
    "尽快", "立即", "及时", "马上", "最好", "可以", "前往",
    "应", "应该", "应当", "尽早", "必要时",
)
#: 紧贴就医建议前的祈使动词
_VISIT_ENDING_CUES = ("去", "到", "送", "再")
#: 描述既往检查/就诊经历的分句，不是对当前患者的就医建议
_VISIT_DESCRIPTIVE_MARKERS = (
    "看到", "听到", "发现", "检查", "记录", "结果",
    "之前", "既往", "曾经", "到过", "去过", "住过", "做过",
)
#: “120”只有出现在呼救语境中才算就医建议，避免血压 120/80 误判
_CALL_120_PATTERN = re.compile(
    r"(?:拨打|打|叫|呼叫|致电)\s*(?:急救电话|急救中心|救护车)?\s*120"
    r"|120\s*(?:急救|救护车)"
)
#: 科普性描述里的红旗词不表示该患者正处于急症
EDUCATIONAL_MARKERS = (
    "可导致", "可能导致", "可引起", "多见于", "多发生于", "好发于",
    "常见于", "属于常见", "属常见", "典型表现", "临床表现",
    # 定义/科普句式：解释疾病是什么，不等于患者当前处于该状态
    "是指", "是一种", "称为", "也叫", "定义为", "表现为",
    "典型症状", "主要表现", "常见症状", "症状包括",
)


def clinical_statement_text(text: str) -> str:
    """去掉科普性分句，只保留描述患者当前情况的文本。"""
    text = (text or "").strip()
    if not text:
        return ""
    clauses = re.split(r"[。；;！!？?\n]", text)
    kept = [
        clause for clause in clauses
        if clause and not any(marker in clause for marker in EDUCATIONAL_MARKERS)
    ]
    return "。".join(kept)


#: 出现这些词说明在描述本人/家人当前情况，不能当科普问句过滤
_PATIENT_CONTEXT_MARKERS = (
    "我", "本人", "孩子", "儿子", "女儿", "父亲", "母亲", "爸", "妈",
    "爷爷", "奶奶", "外公", "外婆", "姥姥", "姥爷", "家人", "老人",
    "宝宝", "大宝", "二宝", "小孩", "患儿", "患者", "病患",
    "婴儿", "幼儿", "儿童", "新生儿", "小儿",
    "老婆", "老公", "爱人", "对象", "丈夫", "妻子", "配偶", "老伴",
    "哥哥", "姐姐", "弟弟", "妹妹", "兄弟", "姐妹",
    "阿姨", "叔叔", "舅舅", "姑姑", "婶婶", "侄子", "外甥",
    "孙子", "孙女",
    # 常见亲属/口语称谓（第九十三轮 [2]）
    "岳父", "岳母", "公公", "婆婆", "女婿", "儿媳", "闺女",
    "老爷子", "老太太", "娃",
    # 媳妇/丈母娘/老丈人/病人/家属同样是患者主语或家属主语
    # （第一百一十五轮 [5]）
    "媳妇", "媳妇儿", "丈母娘", "老丈人", "岳丈", "病人", "家属",
    "亲人",
    "最近", "这两天", "今天", "昨天", "前天", "持续", "伴有",
    "突然", "出现", "发作", "测得", "体温", "吃了", "服了", "正在吃",
    "现在", "目前", "这几天",
)
#: 真正的患者主语（不含「今天/最近/持续」等时间副词）：
#: 只有这些词或正向红旗症状才把后置定义问句当作新症状保留
_PATIENT_SUBJECT_MARKERS = (
    "我", "本人", "孩子", "儿子", "女儿", "父亲", "母亲", "爸", "妈",
    "爷爷", "奶奶", "外公", "外婆", "姥姥", "姥爷", "家人", "老人",
    "宝宝", "大宝", "二宝", "小孩", "患儿", "患者", "病患",
    "老婆", "老公", "爱人", "对象", "丈夫", "妻子", "配偶", "老伴",
    "哥哥", "姐姐", "弟弟", "妹妹", "兄弟", "姐妹",
    "阿姨", "叔叔", "舅舅", "姑姑", "婶婶", "侄子", "外甥",
    "孙子", "孙女",
    # 第一百一十五轮 [5]：定义问句前的患者/家属称谓
    "媳妇", "媳妇儿", "丈母娘", "老丈人", "岳丈", "病人", "家属",
    "亲人",
)

#: 纯定义引导词开头的分句：整句丢弃（什么是X / 请解释X）。
#: 允许情态/客套前缀（能解释一下什么是胸痛吗/请教一下什么是胸痛/
#: 帮我介绍一下脑出血）——剥离后按剩余内容重新判断患者语境
#: （第一百六十三轮 [4]）
_DEFINITION_PREFIX_RE = re.compile(
    r"^(?:(?:能|可以|可不可以|能不能|帮我|帮忙|麻烦你?|请问)\s*)?"
    r"(?:给我)?\s*"
    r"(?:什么是|啥是|什么叫|啥叫|何谓|何为|请解释|解释|介绍|说明|"
    r"讲讲|说说|请教|求教)(?:一下|下)?"
)
#: 特征/信息型问句：X有哪些症状（前缀是症状时保留）
_FEATURE_QUESTION_RE = re.compile(
    r"(?:有哪些(?:症状|表现|原因|危害|前兆|征兆|先兆)|"
    r"有什么(?:症状|表现|危害|前兆|征兆|先兆)|"
    # 名词前置语序：脑出血的症状有哪些（第一百五十五轮 [12]）
    r"(?:症状|表现|原因|危害|前兆|征兆|先兆)(?:都|又|一般|通常)?"
    r"(?:有哪些|有什么))"
)
#: 「X是什么原因/怎么回事」只去掉疑问尾巴，保留症状描述
_CAUSE_TAIL_RE = re.compile(
    r"是?(?:什么原因|什么(?:引起|导致|造成|诱发)的?|怎么回事|咋回事|"
    r"怎么(?:引起|导致|造成|诱发|得)的|"
    r"如何(?:引起|导致|造成|诱发)的|是怎么(?:引起|导致|造成|诱发)的)"
    r"(?:造成的|引起的|导致的)?\s*[呢呀啊吧嘛吗]?\s*[？?]?$"
)
#: 「X是什么」纯定义问句（含「是什么病/是指什么/是啥」等变体）
#: 第一组是定义尾巴之前的描述，用于保留「发烧、咳嗽三天了是什么病」
_DEFINITION_SUFFIX_RE = re.compile(
    r"^([^，,；;。！？!?\n]*)(?:是什么感觉|什么感觉|是什么样的感觉|"
    r"是什么样感觉|什么样的感觉|是啥感觉|是啥样的感觉|啥感觉|"
    r"是什么样的|是什么样子|是什么症状|有什么症状|会有什么感觉|"
    r"是什么|啥是|是什么意思|什么意思|"
    r"是指什么|指什么|是啥|"
    r"是什么病的?(?:症状|表现|征兆|前兆|早期症状|早期表现)|"
    r"是什么(?:病|疾病)(?:引起|导致)的?|"
    r"是啥病|是什么病|是什么疾病|是啥疾病)"
    r"\s*[呢呀啊吧嘛吗]?\s*[？?]?$"
)
#: 疑问词前置的定义问句：「什么病会引起胸痛」「哪些疾病会导致咯血」
#: 是在问科普，不是患者主诉（第八十九轮）；「什么病会胸痛/什么情况
#: 下会咯血」情态词直接接红旗症状同样是科普提问（第一百零六轮 [7]）
_DEFINITION_LEAD_Q_RE = re.compile(
    r"^(?:请问)?(?:什么病|什么疾病|哪些病|哪些疾病|何种疾病|什么原因|"
    r"什么情况|哪些原因|哪类疾病|哪类病|哪种病|哪种疾病|哪一种病|"
    r"哪一种疾病|何种病|啥病|哪个病|"
    # 第192轮 [8]：裸「什么/为什么/啥原因/何种原因/什么时候」+ 引起
    # 类谓语同样是定义问句（什么会引起胸痛/为什么会胸痛）
    r"什么(?=会|能|可以|可能|容易)|为什么(?=会|能|可以|可能|容易)|"
    r"啥原因|何种原因|什么时候|"
    r"什么药|什么药物|哪些药|"
    r"哪些药物|哪种药|哪种药物|什么食物|哪些食物|什么运动|"
    r"哪些运动|什么活动|哪些活动|哪种运动|哪种活动|什么习惯|"
    r"哪些习惯)"
    r"[^，。；]{0,10}?(?:会|能|可以|可能|容易)?\s*"
    r"(?:引起|引发|导致|造成|诱发|出现)"
    r"|^(?:请问)?(?:什么病|什么疾病|哪些病|哪些疾病|何种疾病|"
    r"什么原因|什么情况|哪些原因|哪类疾病|哪类病|哪种病|"
    r"哪种疾病|哪一种病|哪一种疾病|何种病|啥病|哪个病|"
    r"为什么|啥原因|何种原因|什么时候|"
    r"什么药|什么药物|"
    r"哪些药|哪些药物|哪种药|哪种药物|什么食物|哪些食物|"
    r"什么运动|哪些运动|什么活动|哪些活动|哪种运动|哪种活动|"
    r"什么习惯|哪些习惯)"
    r"[^，。；]{0,10}?(?:会|能|可以|可能|容易)\s*"
    r"(?=(?:胸痛|胸疼|胸口|心口|心前区|胸部|胸骨|咯血|咳血|抽搐|惊厥|"
    r"呼吸困难|喘不上气|晕厥|昏迷|呕血|吐血|黑便|血便|剧烈头痛|"
    r"大出血|脑出血|产后出血|阴道出血|晕倒|昏倒|大咯血))"
    # 第192轮 [8]：无模态词的「为什么胸口疼/为什么会胸痛」定义问句
    r"|^(?:请问)?(?:为什么|为啥)(?:会|总是?|经常|老是|一直|容易|可能)?\s*"
    r"(?=(?:胸痛|胸疼|胸口|心口|心前区|胸部|胸骨|咯血|咳血|抽搐|惊厥|"
    r"呼吸困难|喘不上气|晕厥|昏迷|呕血|吐血|黑便|血便|剧烈头痛|"
    r"大出血|脑出血|产后出血|阴道出血|晕倒|昏倒|大咯血))"
)
#: 症状在前的科普问句：「X见于什么病」「X的原因有哪些」
_DEFINITION_MID_RE = re.compile(
    r"(?:见于|可见于|常见于)\s*(?:哪些|什么|何种)"
    r"|的(?:原因|病因|诱因)\s*(?:有哪些|是什么|是啥)"
)

#: 口语化「提问前缀」：去掉后按剩余内容重新判断，避免「我想知道什么是
#: 咯血」因含「我」被当成患者主诉而触发急症横幅
_EDUCATIONAL_PREFIX_RE = re.compile(
    # 第188轮 [11]：补全「请问下/麻烦问下/想问下/咨询下/想知道/请告诉我」
    r"^(?:请问(?:一下|下)?|"
    # 「科普一下什么是胸痛」同样是科普提问前缀
    # （第一百六十二轮 [11]）；第191轮 [9]：必须带「一下/下」才按
    # 前缀剥离——「科普说/科普里说/科普：」是引述来源，剥掉后来源词
    # 消失会让科普陈述被当患者主诉触发急症，保留给后面的引述分支处理
    r"(?:麻烦|能|可以|帮我)?科普(?:一下|下)|"
    # 裸「问一下/麻烦问一下」同样是科普提问前缀
    # （第一百五十八轮 [6]）；情态词（能问一下什么是胸痛吗）与
    # 「请教一下」同类（第一百六十三轮 [4]）
    r"(?:能|可以|可不可以|能不能|麻烦|顺便|再|请问|想问|想|帮我)?"
    r"问一下|"
    r"(?:能|可以|可不可以|能不能|麻烦|顺便|再|请问|想问|想|帮我)?"
    r"问下|"
    r"(?:能|可以|可不可以|能不能|麻烦)?请教(?:一下|下)?|"
    r"(?:能|可以|可不可以|能不能|麻烦)?求教(?:一下|下)?|"
    r"我想知道(?:一下)?|想知道(?:一下)?|"
    r"我想问下|我想问问|我想问个问题|"
    # 「问个问题：什么是咯血」「我想问个问题」：长框架必须先匹配，
    # 否则被「我想问」截断留下「个问题」（第一百零九轮 [7]）
    r"问个问题|有个问题|我想问(?:一下|下)?|"
    r"(?:麻烦)?想问(?:问|一下|下|个问题)?|借问(?:一下|下)?|"
    # 「帮我查一下什么是咯血」：帮查类框架同样是科普提问；叠词
    # （帮我看看/查查）与「帮忙」同口径（第一百零九轮 [7]、
    # 第一百一十轮 [15]）
    r"(?:帮我|帮忙)(?:查|看|搜|找)(?:查|看|搜|找)?(?:一下|下)?|"
    r"帮我了解(?:一下|下)?|"
    r"咨询(?:一下|下)?|想咨询(?:一下|下)?|"
    r"我想了解(?:一下|下)?|想了解(?:一下)?|了解一下|"
    r"请告诉我|告诉我|"
    r"听说|我听说|据说)"
)
#: 媒体词作为症状发生的时间语境（看视频时胸痛/看了个视频后胸痛）：
#: 不是被引用的科普内容，不能按科普丢弃（第八十三轮）
_EDUCATION_MEDIA_TIME_CONTEXT_RE = re.compile(
    r"(?:看|刷|听|读|浏览)(?:了|过|着)?"
    r"(?:[0-9一二两三四五六七八九十]+)?"
    r"(?:个|段|篇|条|集|一会儿|会儿)?\s*"
    r"(?:短视频|小视频|视频|文章|新闻|帖子|百科|电视|报纸|讲座|广播)"
    r"[^，。；]{0,6}?(?:的时候|时|以后|之后|后|就|便|即|看得|看着)"
    r"|(?:一边|边)(?:看|刷|听)[^，。；]{0,6}一边"
)

#: 发热话题结构（「关于发烧的文章」「发烧的护理」）：被引用的
#: 内容标题，不是患者本人发热（第八十八轮）
_FEVER_TOPIC_RE = re.compile(
    r"(?:关于|讲|介绍|怎么处理|怎么办|如何|科普)[^，。；]{0,12}?"
    r"(?:发烧|发热)"
    r"|(?:发烧|发热)[^，。；]{0,6}?的(?:护理|处理|文章|视频|科普|"
    r"新闻|帖子|百科|内容|问题)"
    r"|(?:发烧|发热)(?:护理|处理|文章|视频|科普|新闻|帖子|百科|内容|"
    r"问题)"
)

#: 媒体名词之后才出现症状：真实伴随症状（「看视频胸痛」）而非
#: 内容标题（「讲抽搐的视频」「关于胸痛的文章」）
def _media_then_symptom(clause: str) -> bool:
    noun = re.search(
        r"(?:短视频|小视频|视频|文章|新闻|帖子|百科|电视|报纸|讲座|广播)",
        str(clause or ""),
    )
    if noun is None:
        return False
    rest = str(clause)[noun.end():]
    return _is_red_flag_text(rest) or any(
        term in rest for term in _COLLOQUIAL_SYMPTOM_WORDS
    )


#: 传闻式语句整句按科普处理，不构成患者本人当前主诉
_HEARSAY_PREFIX_RE = re.compile(r"^(?:听说|我听说|据说)")
#: 病程/数量线索：定义问句前缀含这些词时按真实主诉保留
_COURSE_MARKER_RE = re.compile(
    # 「十分钟/一个小时/十几分钟/三个月」：中文数字+可选个/来/多
    # +分钟等短时程单位，与阿拉伯数字写法同口径（急性胸痛/抽搐
    # 在一小时内最需要急诊，不能因写法不同整句丢弃）
    r"[0-9一二两三四五六七八九十半几]+\s*"
    r"(?:个[来多]?|来|多|余)?\s*"
    r"(?:秒钟|秒|刻钟|分钟|小时|钟头|天|日|周|星期|礼拜|个月|月|年)"
)
#: 首人称自救服药与休息后缓解：同样是后续分句里的真实病程证据
#: （硝酸甘油/速效救心丸→劳力性胸痛的典型描述，第一百四十一轮 [2]）
_DEFINITION_RESCUE_CUES = (
    "硝酸甘油", "速效救心丸", "含服", "舌下含服", "含了",
    "缓解", "好转",
)
#: 定义问句前缀里出现这些场景/程度修饰时按真实主诉保留
#: （「活动后胸痛是什么病」「胸痛越来越重是什么病」「一侧肢体
#: 无力是什么病」都在描述患者的当前症状组合，不是纯术语询问）
_DEFINITION_KEEP_CUES = (
    "活动后", "活动时", "活动", "劳累", "走路", "行走", "爬楼",
    # 运动/搬抬等劳力场景同样是真实主诉（运动后胸痛是什么病，
    # 第一百轮 [6]）
    "运动", "跑步", "打球", "健身", "游泳", "锻炼", "上楼", "爬坡",
    "搬东西", "搬重物", "干活", "体力活动", "劳作",
    # 口语劳力写法同样是真实主诉（第一百七十六轮 [1]）；
    # 走快了/用力等写法同理。快走/走快要带上下文，避免
    # 「尽快走/走快递」按子串命中（第一百七十七轮 [1]、复核 [5]）
    "累的时候", "一累", "累了", "走两步", "走几步", "提重物",
    "使劲", "爬两层楼", "走快了", "走得太快", "走快一点",
    "快走时", "快走的时候", "快走的", "走路快",
    "用力", "走一段路", "走一段", "走几百米", "走几十米",
    "夜间", "夜里", "半夜", "睡前", "晨起", "早上",
    # 晚上/白天/深夜/清晨同样是真实发作时段（第一百一十七轮 [2]）
    "晚上", "白天", "深夜", "清晨",
    "深呼吸", "呼吸时", "按压", "触碰",
    "一侧", "单侧", "半边", "偏侧", "肢体",
    # 左右侧肢体写法同样是真实卒中主诉（左手无力是什么病）
    # （第一百七十三轮 [2]）
    "左手", "右手", "左腿", "右腿", "左臂", "右臂", "左脚", "右脚",
    "左胳膊", "右胳膊", "左下肢", "右下肢", "左上肢", "右上肢",
    "左侧上下肢", "右侧上下肢",
    "加剧", "越来越", "加重",
)
#: 定义问句里出现即按真实主诉保留的急性修饰：后缀「是什么病」与
#: 「见于什么病/的原因有哪些」两个分支共用（第一百二十八轮 [1]）
_DEFINITION_ACUTE_CUES = (
    "突发", "突然", "剧烈", "加重", "无法", "不能",
    "大量", "持续", "反复",
    "放射", "压榨", "撕裂", "大汗", "冷汗", "冒汗",
    "难忍", "濒死", "躺不平", "不能平卧", "端坐呼吸",
    # 端坐呼吸的口语同义写法与 _severity_follow_clause 的
    # hard_sign 同步（第一百六十三轮 [10]）
    "不能平躺", "无法平躺", "没法平躺", "躺不下",
    # 体位性呼吸困难与意识口语证据（第一百七十六轮 [1]）
    "躺下就喘", "平躺就喘", "躺下憋", "躺下就憋",
    "叫他没反应", "叫他没有反应", "没有反应", "叫不醒",
    "闷痛", "绞痛", "刀割", "难以忍受", "受不了",
    "像石头", "像刀割", "针扎", "压着", "翻白眼",
    "左侧", "右侧", "左边", "右边", "左胸", "右胸",
    "左肩", "右肩", "胸前区",
    # 口语放射与夜间痛醒同样是高危 ACS 描述
    # （第一百三十四轮 [2]）
    "到后背", "后背", "连着", "牵扯", "窜",
    "疼醒", "痛醒", "疼得睡不着", "痛得睡不着",
    "不敢大口喘气",
)


_COURSE_MARKERS = (
    "持续", "反复", "最近", "今天", "昨天", "前天", "这几天", "刚才",
    "经常", "常常", "时常", "总是", "老是", "一直", "长期", "多年",
    "很久", "好久", "很长时间", "好几天", "数天", "数周", "数月",
    "近来", "这段时间",
    # 时段词同样是近期病程线索（昨晚/今早/凌晨胸痛是什么病）
    "昨晚", "昨夜", "今晚", "今早", "今晨", "凌晨", "早晨", "早上",
    "上午", "中午", "下午", "傍晚", "刚刚", "上周",
    # 晚上/白天/深夜/清晨与频次词同样是真实病程线索
    # （第一百一十七轮 [2]）
    "晚上", "白天", "深夜", "清晨", "每天", "每日", "天天", "每晚",
    "频繁", "时不时", "间断",
    # 发作/频次形态同样是真实病程线索（胸痛一阵一阵的是什么病）
    "一阵一阵", "一阵阵", "一阵子", "一段时间", "时好时坏",
    "反反复复", "好几次", "好几回", "好多次",
    # 「疼了一整天了/咳了一晚上」：整日/整晚病程
    # （第一百三十一轮 [3]）
    "一整天", "整天", "一晚上", "一整晚", "整晚", "一夜", "一宿",
    "一整夜", "整宿",
    # 第181轮 [1]：裸「刚发生/刚开始/新发/才发生」同样是新发时间线索，
    # 「刚发生的胸痛是什么病」「胸痛是什么病，刚发生的」不能按科普丢弃
    # 第181轮复核 [2]：不加裸「新发」——「最新发布/最新发现/新发病例/
    # 新发脑出血」都含该子串，会把科普问句误当患者主诉
    "刚发生", "刚开始", "刚出现", "刚发作", "刚疼", "刚痛",
    "刚难受", "刚不舒服", "才发生",
    # 「礼拜」是口语周单位（第一百三十五轮 [1]）
    "上礼拜", "这礼拜", "前礼拜", "下礼拜",
)


def _is_red_flag_text(text: str) -> bool:
    if any(term in text for term, _ in RED_FLAG_PHRASES):
        return True
    if _has_head_trauma(text):
        return True
    if _has_pregnancy_bleeding(text):
        # 孕产期出血同样是确定性急症信号（阴道出血/见红）
        return True
    # 插入修饰的胸痛/呼吸困难/卒中/惊厥变体同样是红旗：定义问句
    # 的保留条件必须与 detect_red_flags 同口径
    # （第一百四十八轮 [1]、第一百六十八轮 [1]）
    return bool(
        _CHEST_PAIN_VARIANT_RE.search(text)
        or _DYSPNEA_VARIANT_RE.search(text)
        or _STROKE_VARIANT_RE.search(text)
        or _SEIZURE_VARIANT_RE.search(text)
        # 第187轮 [1]：无法呼吸/说不出话/没有意识同样是急症主诉
        or bool(_acute_negator_symptom_hits(text))
    )


def _definition_multi_symptom(prefix: str) -> bool:
    """定义问句前缀是否含≥2 个不同症状词（无标点并写）。"""
    tokens = set()
    for phrase, _label in RED_FLAG_PHRASES:
        tokens.add(phrase)
    tokens.update(FEVER_TERMS)
    tokens.update(_NEGATED_SYMPTOM_TERMS)
    tokens.update(_COLLOQUIAL_SYMPTOM_WORDS)
    tokens.update(("白沫", "口唇发紫", "口唇青紫", "发绀", "吐白沫"))
    matched: list = []
    for token in sorted(
        (t for t in tokens if len(t) >= 2 and t in prefix),
        key=len,
        reverse=True,
    ):
        if all(token not in chosen for chosen in matched):
            matched.append(token)
            if len(matched) >= 2:
                return True
    # 外伤事件 + 单个症状词（撞到门框了，抽搐是什么病）同样是
    # 患者本人的病程描述（第一百四十四轮 [1]）
    return bool(matched) and _patient_event_mention(prefix)


#: 第三人称代词主语（他抽搐是什么病/请解释一下她胸痛）：代词在
#: 分句开头且后接症状时是在描述真实主诉；「他们/其他/他汀/吉他」
#: 等不是人称主语
_THIRD_PERSON_SUBJECT_RE = re.compile(
    r"^\s*(?:一下)?\s*(?:他|她)(?!们|汀|俩|乡|人|处|杀|自己)"
)


def _third_person_symptom_subject(text: str) -> bool:
    """分句是否以「他/她 + 症状」描述第三方（含患者本人）主诉。"""
    if _THIRD_PERSON_SUBJECT_RE.match(text) is None:
        return False
    return _is_red_flag_text(text) or any(
        term in text for term in _COLLOQUIAL_SYMPTOM_WORDS
    )


_URGENT_HELP_RE = re.compile(
    r"(?:怎么办|怎么办啊|怎么处理|如何处理|该怎[么样]办|我该怎么办|"
    r"要不要紧|要紧吗|严重吗|严不严重|严重不严重|危险吗|"
    r"有没有事|会不会有事|"
    # A-not-A 求助形式可省略疑问尾；「需要/要去/要/应该+医院」
    # 的肯定形式必须带疑问标记，避免把「我明天要去医院体检」这类
    # 陈述当作求助（第一百一十轮 [3]、第一百一十一轮 [14]）
    r"(?:要不要|用不用|需不需要|该不该)"
    r"\s*(?:马上|立刻|立即|赶紧|尽快|现在就|现在|就)?\s*"
    r"(?:去|到|送|上|叫|打)?\s*"
    r"(?:医院|急诊|就医|就诊|(?:看|挂)急诊|看(?:一下)?医生|看大夫|医生|救护车|急救|120)"
    r"(?:看看|检查|就诊|瞧一瞧)?\s*[吗嘛呢]?|"
    # 第195轮 [2]：「需要就医吗/需要看急诊吗/要紧不要紧/有事吗」同属
    # 真实求助，不能再被科普前缀剥离当纯科普丢弃
    r"要紧不要紧|有事(?:吗|么|呢|不)|"
    # 紧迫副词（马上/赶紧…）+ 医院：自述需要立即就医，可省略疑问
    # 标记（第一百一十二轮 [5]）
    r"(?:需要|要|应该)\s*(?:马上|立刻|立即|赶紧|尽快|现在就)\s*"
    r"(?:去|到)?\s*(?:医院|急诊)(?:看看|检查|就诊|瞧一瞧)?|"
    # 一般肯定式：疑问标记可以在同分句稍后出现（检查一下吗/
    # 去医院么），但计划陈述「明天要去医院体检」不算求助
    # （第一百一十一轮 [14]、第一百一十二轮 [3]）
    r"(?:需要|要去|要|应该|该)"
    r"\s*(?:马上|立刻|立即|赶紧|尽快|现在就|现在|就)?\s*"
    r"(?:去|到)?\s*(?:医院|急诊|就医|就诊|看急诊|挂急诊)(?:看看|检查|就诊|瞧一瞧)?"
    r"(?=[^，。；,.!?！？\n]{0,12}(?:吗(?!丁啉|啡)|嘛|呢)"
    r"|[^，。；,.!?！？\n]{0,12}(?<![什怎那这多要甚])么\s*$)|"
    # 常见求助载体：看医生/看大夫/送医院/叫救护车/打120
    # （第一百一十五轮 [1]）
    # 第195轮复核 [4]：就医/就诊/看急诊/挂急诊 不放无提问约束的分支，
    # 否则「科普一下胸痛什么情况需要就医」被误判为求助
    r"(?:需要|要|应该|得|该)\s*(?:去|到|送|上|叫|打)?\s*"
    r"(?:看(?:一下)?医生|看大夫|医生|救护车|急救|120)"
    # 「得去医院吗/要去急诊吗」必须是疑问形态；「明天要去医院
    # 体检/拿药」是计划陈述，不算求助（第一百二十七轮 [2] 修订）
    r"|(?:需要|要|应该|得|该)\s*(?:马上|立刻|立即|赶紧|尽快|现在就)?\s*"
    r"(?:去|到)?\s*(?:医院|急诊)\s*"
    r"(?:看看|检查(?:一下)?|就诊|瞧一瞧|一趟)?\s*(?:吗|嘛|呢|么)"
    # 进行/完成态求助：正在去医院的路上、已经叫救护车了、打了120
    # （第一百二十七轮 [2]）
    r"|(?:正在|已经|在)?\s*(?:去|送|前往)?\s*医院(?:的)?路上"
    r"|(?:已经)?\s*叫了?\s*(?:救护车|120)"
    r"|(?:已经)?\s*打了?\s*120"
    r"|(?:正在)?\s*送(?:去)?\s*急诊"
    r"|怎么缓解|怎么治疗)"
)


_URGENT_HELP_NEGATED_PREFIX_RE = re.compile(
    # 第193轮复核 [R2]：裸「别」需排除「特别/分别/区别…」构词尾字
    r"(?:不|不用|不必|无需|无须|没必要|用不着|不需要|"
    r"(?<![特分区别级类性识离告送辨个])别)\s*$"
)


_URGENT_HELP_FRAME_BEFORE_RE = re.compile(
    # 第195轮复核 [4]、复核二 [6]：「什么情况需要就医」「哪些症状需要
    # 看急诊」「什么程度的胸痛需要就医」是科普框架而非患者求助；
    # 疑问词与情态动词之间允许短名词（症状/胸痛/病/程度）
    r"(?:什么(?:程度)?|哪些|何种|哪种|哪几种|什么时候|何时|如何|怎么|怎样)"
    r"[^，。；,.!?！？\n]{0,10}$"
)

#: 第196轮 [3]：患者自述当下状态/不确定（胸痛现在是什么情况需要就医吗、
#: 不知道什么情况需要就医吗、胸痛怎么样需要就医吗）不是科普定义框架
_URGENT_HELP_PATIENT_STATE_RE = re.compile(
    r"(?:现在|目前|此刻|这会儿|今天|刚才|刚刚|突然|一直|还是|到底|究竟)"
    r"[^，。；,.!?！？\n]{0,4}(?:什么情况|什么病|怎么回事|怎么样|啥情况|咋回事|怎样)"
    r"|(?:不知道|不知|不确定|不清楚|说不清|搞不清|分不清|没弄清|没搞清|"
    r"说不好|不懂)"
    r"[^，。；,.!?！？\n]{0,4}(?:什么|怎么|怎样|咋|啥|是怎么回事|回事)"
    r"|怎么样\s*$"
)


#: 第196轮复核 [7]：科普/了解类前缀下的患者状态短语不推翻科普框架
#: 第197轮 [8][10]：「请问/请问一下」只是礼貌前缀，不等于科普/了解，
#: 不能据此关闭患者状态豁免（请问胸痛现在是什么情况需要就医吗仍是急症）
_POPULAR_SCIENCE_PREFIX_RE = re.compile(
    r"^(?:(?:麻烦|能|可以|帮我)?科普(?:一下|下)|"
    r"(?:我想|想|帮我)?了解(?:一下|下)?)"
)


def _urgent_help_positive(
    text: str, allow_patient_state: bool = True
) -> bool:
    """第193轮 [1]：文本是否含未被前置否定的求助语。

    「问一下咯血需要去医院吗」是明确求助；「科普一下咯血不需要去医院吗」
    中「需要去医院吗」被「不」否定，不算求助。
    第195轮复核 [4]：「什么情况需要就医」这类科普框架前的匹配不算求助。
    第196轮 [3]：患者自述当下状态/不知道什么情况（胸痛现在是什么情况
    需要就医吗）不是科普框架，仍按求助保留；第196轮复核 [7]：科普/
    了解前缀下不启用该豁免。
    """
    source = str(text or "")
    for match in _URGENT_HELP_RE.finditer(source):
        before = source[max(0, match.start() - 5):match.start()]
        if _URGENT_HELP_NEGATED_PREFIX_RE.search(before):
            continue
        frame_before = source[max(0, match.start() - 16):match.start()]
        if (
            _URGENT_HELP_FRAME_BEFORE_RE.search(frame_before)
            and not (
                allow_patient_state
                and _URGENT_HELP_PATIENT_STATE_RE.search(frame_before)
            )
        ):
            continue
        return True
    return False


def _pregnancy_term_positive(text: str, term: str) -> bool:
    """妊娠词是否以当前（非既往）语义出现；预产期也可能是往年。"""
    text = str(text or "")
    # 备孕/避孕/待孕/不孕 里的「孕」不是妊娠：避免「备孕初期」
    # 被当成孕初期（第一百七十二轮 [2]）
    text = re.sub(r"(?:备|避|待|不)孕", "", text)
    if re.search(
        r"(?:以为|怀疑|觉得|好像)(?:自己)?\s*(?:可能)?\s*"
        r"(?:怀上|怀孕)[^。；]{0,8}(?:结果|后来|其实)"
        # 只有否定词结束陈述才算假设-否定；「没有保住/没有孕囊」
        # 是真实的妊娠结局（第一百五十轮 [1]）。前瞻还要吃掉情态词
        # （没能保住/没能够保住/没保得住）与「有」：否则「没有保住」
        # 会回溯匹配单个「没」，整段仍被剥离（第一百五十一轮 [6]）
        r"(?:(?:没有|没)(?!\s*[^，。；]{0,8}"
        r"(?:保住|保得住|孕囊|胎囊|胎心|胎芽|看到|见|查出|宫外孕))"
        r"|不是|是月经|是例假)",
        text,
    ):
        # 「以为怀上了，结果没有」是假设-否定（第一百四十九轮 [11]）
        return False
    if term in ("怀孕", "孕期", "怀上", "怀着孕"):
        scrubbed_text = re.sub(
            r"(?:不打算|没打算|没有打算|不准备|暂不|打算|准备|计划|"
            r"想要?|想|希望)\s*(?:要|再要|能|可以)?\s*(?:怀孕|"
            r"怀上(?:孩子|宝宝)?|怀孩子|要孩子|要宝宝|生孩子)",
            "",
            text,
        )
        if term not in scrubbed_text:
            # 只剩孕前计划表述：不是当前妊娠；同一句另有明确
            # 当前妊娠（却怀孕了/已经怀孕了）时仍按阳性
            # （第一百三十七轮 [8]、第一百三十八轮 [4]）
            return False
        text = scrubbed_text
    if not _positive_mention(text, term):
        return False
    if term == "孕期" and re.search(
        r"(?<![避备不待易非])孕期", str(text or "")
    ) is None:
        # 「备孕期」「避孕期间」里的孕期子串不是妊娠
        # （第一百二十四轮 [6]）
        return False
    if term in ("预产期", "足月"):
        if re.search(
            rf"{term}[^，。；]{{0,6}}(?:去年|前年|多年前)|"
            rf"(?:去年|前年|多年前)[^，。；]{{0,4}}{term}",
            text,
        ):
            return False
    return True


_VITALS_READING_RE = re.compile(
    r"(?:体温|血压|收缩压|舒张压|高压|低压|血氧(?:饱和度)?|"
    r"血糖|心率|脉搏|呼吸)"
    r"\s*(?:高到|低到|只有|降到|升到|达到|测到|高达|飙到|"
    r"掉到|冲到|窜到|烧到|都|也|已经|已)?\s*"
    r"(?:[0-9]|[一二两三四五六七八九十百半点])"
)


#: 第183轮 [1]：无患者语境的担忧问句「会不会/会是/会 + 危急诊断」。
#: 仅当担忧动词前有症状主语（胸痛/咯血/抽搐/呼吸困难…）时才是真实
#: 主诉；「高血压会脑出血吗/脑出血会癫痫吗」这类病名+病名的病因科普
#: 仍按 _EDUCATIONAL_NO_CONTEXT_RE 丢弃（第183轮复核 [7]）
#: 第184轮 [2]：与 RED_FLAG_PHRASES 的症状同义写法对齐（胸部疼痛/
#: 胸疼/心口疼/心前区疼痛、意识不清/神志不清、说话不清/言语不清/
#: 口角歪斜、偏瘫/半身不遂、大出血/大量出血 等）；病名（高血压/
#: 脑出血/脑梗…）不在表内，病名+病名科普继续丢弃
_SYMPTOM_WORRY_SUBJECT_RE = re.compile(
    r"胸痛|胸疼|胸口(?:疼|痛|压榨)|胸闷|胸部(?:疼|痛|疼痛|压榨)|"
    r"胸前区(?:疼痛|痛)|心前区(?:疼痛|痛)|心口(?:疼|痛)|"
    r"胸骨后(?:疼痛)?|背痛|背疼|心悸|心慌|咯血|咳血|吐血|呕血|"
    # 第186轮复核 [1]：产科出血词改走否定感知的单独正则（见
    # _OBSTETRIC_WORRY_SUBJECT_RE），明确否认的「没有阴道出血」不再
    # 被当症状主语保留
    r"大(?:量)?出血|抽搐|抽风|惊厥|"
    r"呼吸困难|喘不上(?:来)?气|"
    r"喘不过气|气短|气促|窒息|头晕|头疼|头痛|剧烈头痛|爆炸样头痛|"
    r"腹痛|肚子疼|胃疼|恶心|呕吐|发热|发烧|高烧|高热不退|"
    r"高烧不退|咳嗽|咯痰|黑便|血便|便血|大便发黑|柏油样便|"
    r"血尿|无尿|少尿|没有小便|尿量明显减少|晕倒|晕厥|昏厥|昏倒|"
    r"晕过去|昏过去|意识不清|意识模糊|意识障碍|意识丧失|"
    r"神志不清|神志模糊|呼之不应|叫不应|叫不醒|不省人事|"
    r"人事不省|昏迷|乏力|腰痛|说话不清|言语不清|口齿不清|"
    r"口角歪斜|嘴歪|一侧肢体无力|单侧无力|半身不遂|偏瘫|"
    r"突然视力|视力骤降|失明|颈部僵硬|颈项强直"
)
_WORRY_DIAGNOSIS_RE = re.compile(
    r"(?:会不会|会是|会)(?:是|得)?(?:急性)?(?:心梗|心肌梗|心绞痛|"
    r"冠心病|主动脉夹层|夹层|肺栓塞|卒中|中风|脑梗|脑出血|癫痫|"
    r"哮喘|慢阻肺|肺结核|心衰|宫外孕|肺癌|胃癌|肝癌|肠癌|食管癌|"
    r"胰腺癌|肿瘤|白血病|淋巴瘤|癌(?!变))"
)

# 第185轮 [1]：担忧问句的症状主语与 detect_red_flags 同口径：精确短语表
# 之外，插入修饰/口语变体（胸口闷痛/心口窝疼/说话含糊/嘴角有点歪/一侧
# 手脚发麻/半边身子发麻/吐了一口血/痰中带血）同样是症状主语，不能因为
# 不在短语表里就把整句急症主诉当科普丢弃
_SPUTUM_BLOOD_RE = re.compile(
    r"痰(?:中|里|里面|内)(?:带|有|混有|带点|有点|夹)?血"
)


def _variant_positive_mention(text: str, start: int, end: int) -> bool:
    """第185轮复核 [5]：变体匹配是否未被否定（复用红旗否定判定）。"""
    prefix = _clause_prefix(text, start)
    suffix = _clause_suffix(text, end)
    return (
        not _is_negated(prefix, suffix)
        and not _trailing_negation_in_clause(text, end, prefix)
    )


def _worry_variant_positive(text: str, pattern) -> bool:
    for match in pattern.finditer(text):
        if _variant_positive_mention(text, match.start(), match.end()):
            return True
    return False


def _worry_stroke_variant_positive(text: str) -> bool:
    stroke_labels = {
        "mouth": "mouth_gap",
        "limb": "limb_gap",
        "speech": "speech_gap",
    }
    for variant in _STROKE_VARIANT_RE.finditer(text):
        groups = variant.groupdict()
        for kind, gap_name in stroke_labels.items():
            if groups.get(kind) is None:
                continue
            gap = groups.get(gap_name) or ""
            if _stroke_gap_negated(gap):
                continue
            if kind == "mouth" and (
                re.search(r"(?:气|笑|吓|惊|冻)", gap)
                or re.search(
                    r"(?:气|笑|吓|惊|冻)"
                    r"[^，。；,.!?！？\n]{0,3}得"
                    r"[^，。；,.!?！？\n]{0,2}$",
                    text[max(0, variant.start() - 8):variant.start()],
                )
            ):
                continue
            if _stroke_conjunction_limb_skip(text, variant, kind):
                continue
            if _variant_positive_mention(
                text, variant.start(), variant.end()
            ):
                return True
    return False


#: 第186轮 [1]：产科出血是急症症状主语（孕早期出血/阴道出血/
#: 产后出血/见红），不因前缀带「不多/不止/不规则/无痛性」被当科普丢；
#: 第186轮复核 [1]：必须否定感知——「没有阴道出血」是明确否认
_OBSTETRIC_WORRY_SUBJECT_RE = re.compile(
    r"孕早[期中晚]?期?出血|孕[初中晚期]出血|产后出血|"
    r"阴道出血|阴道流血|下体出血|下身出血|见红"
)


def _obstetric_worry_subject_positive(text: str) -> bool:
    for match in _OBSTETRIC_WORRY_SUBJECT_RE.finditer(text):
        prefix = _NEGATION_DEGREE_MODIFIER_RE.sub(
            "", text[:match.start()]
        )
        if re.search(
            r"(?:没有|没|无|未|未见|否认|排除|不是|并非)\s*"
            r"(?:明显|任何|一点|再|出现|发现|见到|有)?\s*$",
            prefix,
        ) is None:
            return True
    return False


def _worry_subject_has_symptom(prefix: str) -> bool:
    text = str(prefix or "")
    if not text:
        return False
    # 第187轮 [21]：常规症状词同样要否定感知——「没有发烧会不会是脑
    # 出血」是被否认症状的科普问句，不能因命中症状词表就保留主诉；
    # 呼吸困难/说话不清等含否定字的阳性症状由 _is_negated 不看匹配
    # 区内部，仍按阳性
    for match in _SYMPTOM_WORRY_SUBJECT_RE.finditer(text):
        if _variant_positive_mention(text, match.start(), match.end()):
            return True
    if _obstetric_worry_subject_positive(text):
        return True
    return bool(
        _worry_variant_positive(text, _CHEST_PAIN_VARIANT_RE)
        or _worry_stroke_variant_positive(text)
        or _worry_variant_positive(text, _DYSPNEA_VARIANT_RE)
        or _worry_variant_positive(text, _SEIZURE_VARIANT_RE)
        or _worry_variant_positive(text, _HEMORRHAGE_VARIANT_RE)
        or _worry_variant_positive(text, _SPUTUM_BLOOD_RE)
    )


_BARE_WORRY_DIAGNOSIS_LEAD_RE = re.compile(
    r"^\s*(?:会不会|会是|会|是不是)(?:是|得)?(?:急性)?(?:心梗|心肌梗|"
    r"心绞痛|冠心病|主动脉夹层|夹层|肺栓塞|卒中|中风|脑梗|脑出血|"
    r"癫痫|哮喘|慢阻肺|肺结核|心衰|宫外孕|肺癌|胃癌|肝癌|肠癌|"
    r"食管癌|胰腺癌|肿瘤|白血病|淋巴瘤|癌(?!变))"
)


def _bare_worry_diagnosis_clause(clause: str) -> bool:
    """第184轮复核 [1]：跨分句担忧续句必须是「会不会/会/会是 + 危急
    诊断」的担忧句式本身或同分句带症状主语；「高血压会脑出血吗」这类
    病名+病名科普不当作患者担忧问句。"""
    text = str(clause or "").strip()
    if not text:
        return False
    match = _BARE_WORRY_DIAGNOSIS_LEAD_RE.match(text)
    if match is not None:
        if not text.startswith("会") or text.startswith("会不会") or (
            text.startswith("会是")
        ):
            return True
        # 第184轮复核 [7]：裸「会+诊断」后接「的人/者/患者/人群」
        # 是关系从句科普（会中风的人有什么前兆/会得癌症的人多吗）
        tail = text[match.end():].strip()
        if tail.startswith(("的", "者", "人", "患者", "病人", "症")):
            return False
        return True
    return _symptom_worry_subject(text)


def _symptom_worry_subject(clause: str) -> bool:
    match = _WORRY_DIAGNOSIS_RE.search(clause)
    if match is None:
        return False
    return _worry_subject_has_symptom(clause[:match.start()])


#: 第186轮 [1][11]：字面含否定字的阳性急症症状短语（没有意识/无意识/
#: 无法呼吸/说不出话/没有反应…），其中的「没/无/不」不是对症状的否定，
#: 不能把整句当成「被否认的症状 + 会不会是」科普问句丢弃
_NEGATOR_POSITIVE_SYMPTOM_RE = re.compile(
    # 第186轮复核 [3]：右侧边界——「没有呼吸急促/没有心跳加快/没有
    # 反应迟钝」是真否定，不能把「没有呼吸/没有心跳/没有反应」剥掉
    r"没有?(?:意识(?!模糊|不清|障碍|丧失)"
    r"|反应(?!迟钝|慢|减退|低下|变慢|变差)"
    r"|知觉(?!减退|障碍|异常|下降|丧失|模糊)"
    r"|心跳(?!加快|过速|过快|加速|不齐|异常|骤停)"
    r"|脉搏(?!细弱|微弱|减弱|加快|增强|异常)"
    r"|呼吸(?!急促|加快|困难|不畅|不齐|细弱|浅慢|费力|暂停|异常)"
    r"|力气)|无意识|"
    r"无法(?:呼吸|说话|走路|行走|站立|吞咽|活动|动弹|翻身|发声)|"
    r"不能(?:呼吸|说话|走路|行走|站立|吞咽|活动|动弹|翻身|发声)|"
    r"呼吸不了|喘不了气|说不出话|说不了话|讲不出话|"
    r"走不了路|吞咽不了|动不了|没反应|叫不醒"
)
#: 第186轮 [1]：否定字作程度/修饰而非否定症状（出血不多/不止/
#: 不规则/无痛性/不明显/不畅）
_NEGATION_DEGREE_MODIFIER_RE = re.compile(
    r"(?:出血量?|流血量?|量)?不多|不止|不规则|不规律|无痛性|不明显|不畅"
)


def _negated_worry_prefix_only(clause: str) -> bool:
    """第185轮复核 [5]：担忧诊断前只有被否定的症状前缀（嘴角没歪/
    半边身子没有麻木）时不享受「会不会是」担忧问句豁免。
    第186轮 [1][11]：先剥掉含否定字面的阳性症状短语（没有意识/
    无意识/无法呼吸/说不出话）与程度修饰（出血不多/不规则/无痛性），
    剩余否定字才算对症状的否定。"""
    match = _WORRY_DIAGNOSIS_RE.search(clause)
    if match is None:
        return False
    prefix = clause[:match.start()]
    if not prefix:
        return False
    residue = _NEGATOR_POSITIVE_SYMPTOM_RE.sub("", prefix)
    residue = _NEGATION_DEGREE_MODIFIER_RE.sub("", residue)
    return re.search(r"(?:没|未|无|不|否认|排除)", residue) is not None


def _worry_follow_clause_has_symptom(clause: str) -> bool:
    """第185轮 [4]：裸担忧续句的前一分句是否有症状证据（不是纯病名
    定义问句）。「胸痛是什么病」有；「什么是高血压/高血压是什么病」无。"""
    text = str(clause or "")
    if not text:
        return False
    return _is_red_flag_text(text) or any(
        word in text for word in _COLLOQUIAL_SYMPTOM_WORDS
    )


def _definition_rest_keeps_patient(
    rest: str, patient_context_seen: bool = False,
    help_follows: bool = False, course_follows: bool = False,
    educational_prefix: bool = False,
) -> bool:
    """第192轮 [8]：剥离科普/定义前缀后的剩余文本是否仍是真实主诉。

    与「什么是…」定义分支的门槛同口径：患者主语、家属/称谓 + 红旗、
    求助语、急性修饰、多症状、头外伤、后置病程线索、原因问句、
    前文患者语境或颜色分泌物；裸症状（科普一下咯血/了解一下胸痛）
    返回 False，整句按纯科普提问丢弃。
    """
    text = str(rest or "")
    if not text:
        return False
    return bool(
        _has_patient_subject(text)
        or _third_person_symptom_subject(text)
        or any(term in text for term in PREGNANCY_BLEEDING_TERMS)
        or (
            any(
                marker in text
                for marker in (
                    *_FAMILY_HISTORY_MARKERS,
                    *_PATIENT_SUBJECT_MARKERS,
                    "老爷子", "老太太", "闺女", "娃", "老人",
                )
            )
            and _is_red_flag_text(text)
        )
        # 第193轮 [1]：与全局求助语 _URGENT_HELP_RE 同口径（需要去医院吗/
        # 要不要去急诊/要叫救护车等），之前的窄正则漏掉「需要去医院吗」
        # 等求助，导致「问一下咯血需要去医院吗」整句被当科普丢弃
        # 第196轮复核 [7]：科普/了解前缀下不启用患者状态豁免
        or _urgent_help_positive(
            text, allow_patient_state=not educational_prefix
        )
        or any(
            word in text
            for word in (
                "突发", "突然", "剧烈", "加重", "无法", "不能",
                "大汗", "冷汗",
            )
        )
        or (
            _definition_multi_symptom(text)
            and re.search(r"和|及|与|、|或者|以及", text) is None
        )
        or _has_head_trauma(text)
        or (help_follows and _is_red_flag_text(text))
        or (course_follows and _is_red_flag_text(text))
        or _CAUSE_TAIL_RE.search(text) is not None
        or (patient_context_seen and _is_red_flag_text(text))
        or _COMPLAINT_DISCHARGE_RE.search(text) is not None
        or _course_context_clause(text)
        or _COURSE_MARKER_RE.search(text) is not None
        or _POST_DURATION_RE.search(text) is not None
        or _POST_QUANTITY_RE.search(text) is not None
        or any(cue in text for cue in _POST_POSITIVE_CUES)
    )


def _clean_complaint_clause(
    clause: str, patient_context_seen: bool = False,
    help_follows: bool = False, course_follows: bool = False,
    symptom_context_seen: bool = False,
) -> str:
    """清洗单个分句：有患者语境的保留；纯定义问句丢弃。

    patient_context_seen 表示前面已有明确患者主语的症状分句
    （「宝宝发烧，抽搐是什么病」）：此时后置定义问句的前缀是
    患者本人的新症状，不能当成纯定义丢弃。
    """
    educational = _EDUCATIONAL_PREFIX_RE.match(clause)
    if educational:
        # 前缀后的冒号/逗号一并剥掉：「问个问题：什么是咯血」
        # （第一百零九轮 [7]）
        rest = clause[educational.end():].strip(" ，,、：:")
        if not rest:
            return ""
        if _HEARSAY_PREFIX_RE.match(clause):
            # 「听说我爸今天胸痛得厉害」是家属急症：剥掉传闻前缀后
            # 仍按主体/红旗判断；「听说咯血是肺癌的症状」才是科普
            if (
                any(
                    marker in rest
                    for marker in _FAMILY_HISTORY_MARKERS
                )
                and _is_red_flag_text(rest)
            ) or _has_patient_subject(rest) or _course_context_clause(rest):
                return _clean_complaint_clause(
                    rest, patient_context_seen, help_follows,
                    course_follows, symptom_context_seen,
                )
            return ""
        # 去掉「请问/我想知道」后按剩余内容重新判断：「什么是咯血」仍是
        # 纯定义问句，而「胸痛两天了是什么病」仍按病程主诉保留
        # 第192轮 [8]：裸红旗词（科普一下咯血/了解一下胸痛/问一下胸痛）
        # 是纯科普提问，须与「什么是…」定义分支同口径要求患者/病程/
        # 求助/急症修饰等证据，否则整句丢弃
        # 第195轮 [2]：「帮我看看胸痛/医生，帮我看看咯血」是求助查看而非
        # 科普提问：剥离前缀后的裸红旗不按纯科普丢弃；定义问句仍由递归
        # 分支（什么是…）判为科普
        # 第195轮复核二 [5]：含检索/科普框架（资料/原因/指南/论文…）时不
        # 放行，继续走下方科普丢弃门槛
        if re.match(r"^(?:帮我|帮忙)(?:看|查|搜|找)", clause) and not re.search(
            r"资料|文章|原因|科普|知识|介绍|是什么|有哪些|怎么|如何|为什么|"
            r"症状|定义|意思|区别|指南|论文|文献|诊疗|饮食|禁忌|护理|方法|"
            r"为啥|是啥|咋回事|能不能|可以吗",
            rest,
        ):
            return _clean_complaint_clause(
                rest, patient_context_seen, help_follows,
                course_follows, symptom_context_seen,
            )
        if (
            _is_red_flag_text(rest)
            and not _definition_rest_keeps_patient(
                rest, patient_context_seen, help_follows, course_follows,
                educational_prefix=bool(
                    _POPULAR_SCIENCE_PREFIX_RE.match(clause)
                ),
            )
        ):
            return ""
        return _clean_complaint_clause(
            rest, patient_context_seen, help_follows,
            course_follows, symptom_context_seen,
        )
    definition_lead = _DEFINITION_PREFIX_RE.match(clause)
    if definition_lead:
        # 句首定义引导词（什么是/什么叫/请解释一下…）：剥掉前缀后
        # 若剩余内容含患者主体或病程线索，按真实主诉继续判断
        rest = clause[definition_lead.end():].strip(" ，,、")
        if not rest:
            return ""
        if (
            _has_patient_subject(rest)
            # 第三人称代词主语 + 症状：描述的是真实患者主诉
            or _third_person_symptom_subject(rest)
            # 孕产期出血无论是否有主语都是真实急症描述
            or any(term in rest for term in PREGNANCY_BLEEDING_TERMS)
            # 家属语境 + 红旗（请解释一下我爸胸痛是什么原因）；
            # 称谓表与 keep_context 同源：外甥/孙子/叔叔/老爷子等
            # 同样按真实患者语境保留（第一百零六轮 [15]）
            or (
                any(
                    marker in rest
                    for marker in (
                        *_FAMILY_HISTORY_MARKERS,
                        *_PATIENT_SUBJECT_MARKERS,
                        "老爷子", "老太太", "闺女", "娃", "老人",
                    )
                )
                and _is_red_flag_text(rest)
            )
            # 急性求助/突发修饰/多症状/头外伤：即使没有主语也是
            # 真实主诉描述（解释一下抽搐怎么办、突发胸痛是什么病、
            # 抽搐吐白沫是什么病）；纯术语问句（介绍一下呼吸困难、
            # 什么是持续性胸痛）仍按科普丢弃
            or _urgent_help_positive(rest)
            or any(
                word in rest
                for word in (
                    # 只保留修饰词：「什么是抽搐/昏迷」是纯术语查询，
                    # 必须靠「怎么办」或多症状等线索才按主诉保留
                    "突发", "突然", "剧烈", "加重", "无法", "不能",
                    "大汗", "冷汗",
                )
            )
            or (
                # 并写多症状（抽搐吐白沫）是真实病程描述；带并列连接
                # 词的多症状是科普罗列（什么是胸痛和呼吸困难）
                # （第一百五十一轮 [8] 与 round67 契约）
                _definition_multi_symptom(rest)
                and re.search(r"和|及|与|、|或者|以及", rest) is None
            )
            or _has_head_trauma(rest)
            or (help_follows and _is_red_flag_text(rest))
            # 「什么是抽搐？已经抽了五分钟了」：后置分句的病程/严重度
            # 线索说明这是在描述真实主诉（与后缀定义分支同口径，
            # 第一百零五轮 [1]）
            or (course_follows and _is_red_flag_text(rest))
            # 省略主语的原因问句：「能解释一下胸口疼是怎么回事吗」
            # 剥离前缀后是真实症状的原因提问，按 _CAUSE_TAIL_RE
            # 分支保留症状描述（第一百六十四轮 [1]）
            or (
                _is_red_flag_text(rest)
                and _CAUSE_TAIL_RE.search(rest) is not None
            )
            # 前文已有患者症状/妊娠语境：前缀后的定义问句是新症状，
            # 与后缀分支同口径（我前两天感冒了，能解释一下抽搐是
            # 什么病吗）（第一百六十五轮 [2]）
            or (patient_context_seen and _is_red_flag_text(rest))
            # 颜色分泌物主诉不是纯定义问句：孕产期出血在
            # detect_red_flags 按妊娠语境判定（第一百六十五轮 [3]）
            or _COMPLAINT_DISCHARGE_RE.search(rest) is not None
        ):
            return _clean_complaint_clause(
                rest, patient_context_seen, help_follows,
                course_follows, symptom_context_seen,
            )
        # 纯术语解释（介绍一下呼吸困难/什么是咯血）仍按科普丢弃
        return ""
    blocker_clause = str(clause).replace("说明书", "")
    if any(word in blocker_clause for word in _EDUCATION_BLOCKERS_STRONG):
        # 引用科普/文章/网上内容的叙述不是患者当前主诉：忽略
        # 「我在网上看到胸痛要重视」这类分句，避免把科普当急症；
        # 同一分句仍明确描述当前病程（今天/持续/越来越重）或
        # 家属急症时保留
        # 纯引述内容（网上说/文章讲…）没有患者主语时，其中的
        # 时长/频次/程度线索属于被引用的科普内容（网上说胸痛持续
        # 十分钟要就医），不能据此保留分句
        quote_lead = _EDUCATION_QUOTE_LEAD_RE.search(clause)
        # 「我+网上看到/刷到+说」里的「我」是读者（我在网上看到说
        # 胸痛很严重），不能当作患者主语；照教程吃药等本人动作仍算
        # 患者语境（第九十六轮 [5]）
        quote_reader_only = False
        if quote_lead is not None:
            before_quote = clause[: quote_lead.start()]
            after_quote = clause[quote_lead.end():]
            # 「我」在引述词之前且引述词后没有本人动作（吃药/跳操/运动）
            # 时只是读者；「我照网上教程吃药后呼吸困难」这类本人动作
            # 仍按患者语境处理（第九十六轮 [5]）
            patient_action_after = re.search(
                r"(?:吃了?|服药|服用|吃药|喝了?|跳操|运动|锻炼|"
                r"跑步?|走路?|干活|搬东西|洗澡|工作|上班)",
                after_quote,
            ) is not None
            if (
                re.match(r"\s*(?:我|本人)[^，。；]{0,8}$", before_quote)
                is not None
                and not patient_action_after
            ):
                quote_reader_only = True
        quote_subject_region = (
            clause[quote_lead.end():]
            if quote_reader_only else clause
        )
        quote_only = bool(
            quote_lead is not None
            and not _has_patient_subject(quote_subject_region)
            and _EDUCATION_CURRENT_RE.search(clause) is None
            # 省略主语的「这几天胸痛在网上查了」同样是患者主诉
            and not _patient_course_before_quote(clause)
        )
        current_course = _patient_course_after_quote(clause) or (
            (not quote_only) and (
            # 「网上说胸痛持续十分钟」里的时长属于引用内容；只有
            # 明确「我今天/我现在胸痛」才是本人当前病程
            any(word in clause for word in _CURRENT_COURSE_CUES)
            # 「我这几天胸痛在网上查了」：症状出现在引用词之前且带
            # 患者病程线索时，症状本身不是被引用的科普内容
            or _patient_course_before_quote(clause)
            # 「网上买的药吃了胸痛/跟着视频跳操后胸痛」：本人服药的
            # 动作线索说明这不是科普引用；但纯引述内容里的动作词
            # （网上说吃完药后胸痛）没有患者主语，不能据此保留
            or (
                any(cue in clause for cue in _EDUCATION_CURRENT_CUES)
                and (
                    _has_patient_subject(clause)
                    or _EDUCATION_CURRENT_RE.search(clause) is not None
                    or _EDUCATION_QUOTE_LEAD_RE.search(clause) is None
                )
            )
            # 「网上看到胸痛要重视我现在胸痛」：引用之后同分句仍在
            # 描述本人当前症状
            or _EDUCATION_CURRENT_RE.search(clause) is not None
            # 「网上说胸痛要重视我胸口痛」：引述词后出现患者主语
            # 与红旗症状（第一百一十九轮 [1]）
            # 「看视频时/看了个视频后胸痛」：媒体词只是症状发生的
            # 时间语境，不是科普引用（第八十三轮）
            or (
                _EDUCATION_MEDIA_TIME_CONTEXT_RE.search(clause)
                is not None
                and _is_red_flag_text(clause)
                and _EDUCATION_QUOTE_LEAD_RE.search(clause) is None
            )
            # 「我昨天看视频胸痛」「最近刷视频胸痛」「我看视频胸痛
            # 已经两天了」：媒体词后没有连接词，但时间/病程线索表明
            # 是本人症状而非科普引用（第八十五轮）
            or (
                _is_red_flag_text(clause)
                and _EDUCATION_QUOTE_LEAD_RE.search(clause) is None
                and _media_then_symptom(clause)
                and (
                    _COURSE_MARKER_RE.search(clause) is not None
                    or any(
                        cue in clause
                        for cue in (
                            "昨天", "昨晚", "今天", "最近", "这两天",
                            "这几天", "刚才", "刚刚", "现在",
                        )
                    )
                )
            )
            # 「宝宝发烧38.5度看了文章」：发热不在红旗表，但婴儿/
            # 免疫抑制伴发热规则依赖它，未被否定的发热必须保留
            # （第八十七轮）
            or (
                _has_fever(clause)
                and _EDUCATION_QUOTE_LEAD_RE.search(clause) is None
                and _FEVER_TOPIC_RE.search(clause) is None
            )
            # 「网上查了胸痛怎么办」：检索词之后是患者本人的红旗
            # 症状（胸痛/阴道出血/头外伤），不能当科普丢弃；引述
            # 引导词（网上说/文章讲）仍按科普处理（第九十七轮 [2]）
            or (
                _EDUCATION_QUOTE_LEAD_RE.search(clause) is None
                and _EDUCATION_TOPIC_REFERENCE_RE.search(clause) is None
                and (
                    _is_red_flag_text(clause)
                    or _has_pregnancy_bleeding(clause)
                    or _has_head_trauma(clause)
                )
            )
            )
        )
        family_redflag = any(
            marker in clause for marker in _FAMILY_HISTORY_MARKERS
        ) and _is_red_flag_text(clause)
        mentions_symptom = _is_red_flag_text(clause) or any(
            term in clause for term in _COLLOQUIAL_SYMPTOM_WORDS
        )
        if not (current_course or family_redflag) and mentions_symptom:
            # 只丢弃把症状写进科普/文章引用的分句；「我在网上查了
            # 资料」这类无症状的铺垫保持原样
            return ""
    lead_q = _DEFINITION_LEAD_Q_RE.match(clause)
    mid_q = _DEFINITION_MID_RE.search(clause)
    if (
        (lead_q is not None or mid_q is not None)
        and not _has_patient_subject(clause)
        and not _course_context_clause(clause)
        and not _has_head_trauma(clause)
    ):
        if mid_q is not None:
            stripped = clause[: mid_q.start()].strip(" ，,、的")
        else:
            stripped = clause[lead_q.end():].strip(" ，,、的")
        if stripped == clause:
            stripped = ""
        # 剥掉问句框架后仍带病程/严重度（胸痛持续两小时了见于什么病、
        # 胸痛剧烈见于什么病）：问句里的症状是真实主诉，不能因整句
        # 超过 _course_context_clause 的 10 字门槛被当成纯科普丢弃
        # （第九十四轮 [1]）
        symptom_course = bool(stripped) and (
            _COURSE_MARKER_RE.search(stripped) is not None
            or any(marker in stripped for marker in _COURSE_MARKERS)
            or _POST_DURATION_RE.search(stripped) is not None
            # 「咯血了一口见于什么病」「抽搐了一会儿的原因有哪些」
            # （第一百二十一轮 [3]）
            or _POST_QUANTITY_RE.search(stripped) is not None
            or re.search(
                r"(?:一下|一会儿|好一会儿|一阵子)", stripped
            ) is not None
            or any(cue in stripped for cue in _POST_POSITIVE_CUES)
        )
        # 「什么病会引起胸痛」「胸痛见于什么病」等科普提问默认整句
        # 丢弃；但分句含求助语、后续分句有求助/病程线索、或家属+
        # 红旗时，它是在描述真实主诉：剥掉问句框架保留症状，不能
        # 把胸痛/咯血急症一并吞掉（第九十轮 [1]）
        keep_context = bool(
            _URGENT_HELP_RE.search(clause)
            or help_follows
            or course_follows
            or symptom_course
            or (
                any(
                    marker in clause
                    for marker in _FAMILY_HISTORY_MARKERS
                )
                and _is_red_flag_text(clause)
            )
            # 家属/患儿称谓与 _FAMILY_HISTORY_MARKERS 不同步：
            # 孙子/外甥/叔叔/阿姨/老爷子/老太太/闺女/娃 等同样是
            # 真实患者语境（「孙子抽搐见于什么病」）（第一百零五轮 [7]）
            or (
                any(
                    marker in clause
                    for marker in _PATIENT_SUBJECT_MARKERS
                    + ("老爷子", "老太太", "闺女", "娃", "老人")
                )
                and _is_red_flag_text(clause)
            )
            # 「我爸咳嗽三天了，咯血见于什么病」：前文已有症状级
            # 语境，后置定义问句里的红旗是新症状；仅有主体/生活
            # 叙述（我正在准备考试）不算（第九十二/九十三轮 [14]）
            or (symptom_context_seen and _is_red_flag_text(clause))
            # 前文已有患者症状/妊娠语境（孕8周，胸痛见于什么病）：
            # 后置定义问句里的红旗是新症状，与后缀分支同口径
            # （第一百六十五轮 [2]）
            or (patient_context_seen and _is_red_flag_text(clause))
            # 颜色分泌物主诉同样不是纯科普（有褐色分泌物见于什么病）
            # （第一百六十五轮 [3]）
            or _COMPLAINT_DISCHARGE_RE.search(stripped) is not None
            # 孕产期出血：前文妊娠语境 + 出血性主诉
            # （第一百二十三轮 [1]）
            or (
                patient_context_seen
                and (
                    any(
                        term in stripped
                        for term in PREGNANCY_BLEEDING_TERMS
                    )
                    or _PREGNANCY_BLEEDING_RE.search(stripped)
                    is not None
                    or _colloquial_bleeding_positive(stripped)
                )
            )
            # 孕产相关主诉（症状在先）无论是否有前文语境都按真实
            # 主诉保留；前置定义问句「什么病会引起/导致…」仍按
            # 科普丢弃（第一百二十九轮 [1]、第一百三十轮 [12]）
            or (
                mid_q is not None
                and (
                    any(term in stripped for term in PREGNANCY_TERMS)
                    or any(
                        term in stripped
                        for term in PREGNANCY_BLEEDING_TERMS
                    )
                    or _PREGNANCY_BLEEDING_RE.search(stripped)
                    is not None
                    or _colloquial_bleeding_positive(stripped)
                )
            )
            # 多症状并列与客观读数不是纯科普：与「是什么病」后缀
            # 分支同口径（第一百二十三轮 [1]）
            or _definition_multi_symptom(stripped)
            or re.search(
                r"[、和及与]|伴|合并|并发", stripped
            ) is not None
            or re.search(r"\d", stripped) is not None
            # 场景/急性修饰与「是什么病」后缀分支同口径：一侧肢体无力
            # 见于什么病、活动后胸痛的原因有哪些是真实主诉
            # （第一百二十八轮 [1]）
            or any(cue in stripped for cue in _DEFINITION_KEEP_CUES)
            or any(cue in stripped for cue in _DEFINITION_ACUTE_CUES)
            or any(cue in stripped for cue in _POST_POSITIVE_CUES)
        )
        if not keep_context:
            return ""
        if stripped:
            return _clean_complaint_clause(
                stripped, patient_context_seen, help_follows,
                course_follows,
            )
        return ""
    if (
        not patient_context_seen
        and not course_follows
        and not help_follows
        and not _has_patient_subject(clause)
        and _URGENT_HELP_RE.search(clause) is None
        and re.search(
            r"死|要命|有事|要紧|严重|危险|猝死|救命|急诊|去医院|"
            r"不管用|没用|没效果|无效|加重|止不住|"
            # 重症病名/ACS 修饰与担忧问句：胸痛伴大汗会不会是心梗、
            # 咯血会不会是肺癌、抽搐会不会是癫痫（第一百二十七轮 [1][5]）
            r"大汗|冷汗|放射|压榨|"
            r"(?:自己)?(?:好|缓解|恢复)",
            clause,
        ) is None
        # 第185轮复核 [5]：被否认的症状前缀（嘴角没歪会不会是脑出血）
        # 不再享受「会不会是」担忧问句豁免，按科普问句丢弃
        and (
            _negated_worry_prefix_only(clause)
            or re.search(
                r"会不会是|会不会得|会是(?:心梗|心绞痛|心肌梗|夹层|"
                r"肺栓塞|卒中|中风|脑梗|癌|癫痫|哮喘|心衰|宫外孕)",
                clause,
            ) is None
        )
        # 第183轮 [1]：有症状主语的担忧问句（胸痛会不会心梗/我爸咯血会是
        # 肺癌吗/抽搐会癫痫吗）是真实主诉；病名+病名的病因科普（高血压会
        # 脑出血吗）不豁免（第183轮复核 [7]）
        and not _symptom_worry_subject(clause)
        and _EDUCATIONAL_NO_CONTEXT_RE.search(clause) is not None
    ):
        # 同分句的求助/治疗失败语义优先：胸痛会不会有事/胸口疼会死吗/
        # 咯血怎么治疗/怎么缓解都不管用都是真实主诉
        # （第一百二十六轮 [1][3]）
        return ""
    if any(marker in clause for marker in _PATIENT_CONTEXT_MARKERS):
        if not any(
            word in clause for word in _EDUCATION_BLOCKERS_STRONG
        ):
            return clause
    if any(marker in clause for marker in EDUCATIONAL_MARKERS):
        # 「表现为/症状包括」既可能是科普也可能是真实主诉：含红旗
        # 且不是定义问句时必须保留，否则 ACS/呼吸困难会静默漏报
        if (
            (
                _is_red_flag_text(clause)
                and not _DEFINITION_PREFIX_RE.match(clause)
                and not _DEFINITION_SUFFIX_RE.match(clause)
                and not _FEATURE_QUESTION_RE.search(clause)
            )
            # 「主要表现是发烧39度」「症状包括发烧38.5度」：发热不在
            # 红旗表，但婴儿/免疫抑制伴发热规则依赖它，未被否定的
            # 发热必须保留（第八十九轮，与引述分支同口径）
            or (
                _has_fever(clause)
                and _EDUCATION_QUOTE_LEAD_RE.search(clause) is None
                and _FEVER_TOPIC_RE.search(clause) is None
                and _fever_patient_evidence(clause)
            )
        ):
            return clause
        return ""
    feature = _FEATURE_QUESTION_RE.search(clause)
    if feature:
        prefix = clause[: feature.start()].strip(" ，,、")
        # 病名 + 问句是科普（脑出血有哪些症状/有什么前兆），
        # 不是患者主诉（第一百五十四轮 [8]）
        diagnosis_science = _hemorrhage_diagnosis_science(prefix)
        if (
            _is_red_flag_text(prefix) and not diagnosis_science
        ) or (
            _has_fever(prefix)
            and (
                _fever_patient_evidence(prefix)
                or course_follows or help_follows
                or patient_context_seen
            )
        ):
            # 发热读数由 _has_fever（温度正则）覆盖；任意数字
            # （1型糖尿病/高血压2级）是科普术语的一部分，不能
            # 保留成患者主诉（第一百四十五轮 [5]、第一百四十八轮
            # [10]）
            return prefix
        return ""
    cause = _CAUSE_TAIL_RE.search(clause)
    if cause:
        cause_prefix = (
            clause[: cause.start()].strip(" ，,、").rstrip("是").strip()
        )
        if _hemorrhage_diagnosis_science(cause_prefix):
            # 「脑出血是什么原因/是怎么引起的」是病名科普
            # （第一百五十五轮 [12]）
            return ""
        if (
            _has_fever(cause_prefix)
            and not _is_red_flag_text(cause_prefix)
            and not _fever_patient_evidence(cause_prefix)
            and not (course_follows or help_follows or patient_context_seen)
        ):
            # 「发热是什么原因」是纯科普（第一百四十九轮 [6]）；
            # 后续分句有病程/求助或前文已有患者语境时仍保留
            # （第一百五十轮 [3][6]）
            return ""
        return cause_prefix
    definition = _DEFINITION_SUFFIX_RE.match(clause)
    if definition:
        prefix = definition.group(1).strip(" ，,、")
        if _hemorrhage_diagnosis_science(prefix):
            # 「脑出血是什么病」是病名科普，即使前文有患者语境
            # （第一百五十五轮 [12]）
            return ""
        experiential_definition = re.search(
            r"(?:是什么感觉|什么感觉|是什么样的感觉|是什么样感觉|"
            r"什么样的感觉|是啥感觉|是啥样的感觉|啥感觉|"
            r"是什么样的|是什么样子|是什么症状|"
            r"有什么症状|会有什么感觉)\s*[呢呀啊吧嘛吗]?\s*[？?]?\s*$",
            clause,
        ) is not None
        if any(word in prefix for word in _EDUCATION_BLOCKERS_STRONG):
            media_time = bool(
                _EDUCATION_MEDIA_TIME_CONTEXT_RE.search(prefix)
                and _is_red_flag_text(prefix)
                and _EDUCATION_QUOTE_LEAD_RE.search(prefix) is None
            )
            if media_time:
                # 「看视频时胸痛是什么病」：媒体词是症状发生的时间
                # 语境，不是被引用的科普内容（第九十二轮 [7]）
                return prefix
            # 「在网上看到胸痛是什么病」引用的是科普内容，不是主诉
            return ""
        # 「X是什么病」：X 是带病程的症状描述时按真实主诉保留，
        # 只有单一术语的纯定义问句才整句丢弃
        if prefix and (
            # 问候语里的「早上/晚上」不是患者病程（早上好胸痛是什么病）
            not _is_greeting_clause(prefix)
            and (
                _COURSE_MARKER_RE.search(prefix) is not None
                or any(marker in prefix for marker in _COURSE_MARKERS)
            )
            # 多症状枚举、客观测量值、头外伤或急性修饰都是真实主诉，
            # 不能因为带「是什么病」就整句丢弃；「伴/伴随/合并」
            # 与顿号/和/及/与同属多症状连接词
            or re.search(
                r"[、和及与]|伴|合并|并发", prefix
            ) is not None
            or re.search(r"\d", prefix) is not None
            # 「咯血了一口」「抽搐了一会儿」：量词/短时程同样是
            # 真实病程而非术语解释（第一百二十轮 [1]）
            or _POST_QUANTITY_RE.search(prefix) is not None
            # 「抽搐了一会儿」：量词/短时程必须是症状/动作词的直接
            # 补语；「问一下胸痛」的礼貌词不是病程证据
            # （第一百五十八轮 [6]）
            or re.search(
                r"(?:抽搐|抽|晕倒|晕厥|晕过去|昏倒|昏厥|昏过去|昏迷|"
                r"意识丧失|意识不清|"
                r"咯血|咳血|呕血|吐血|疼|痛|咳嗽|咳|嗽|吐|咯|烧|晕|"
                r"喘|呼吸|困难|呕|泻|麻|抖|痒|肿)"
                r"(?:了)?(?:一下|一会儿|好一会儿|一阵子)",
                prefix,
            ) is not None
            # 发作频次（抽搐了两次/咳嗽好几回）是真实病程而非术语解释
            or re.search(
                r"(?:[0-9一二两三四五六七八九十半几]+|好|多|数)"
                r"\s*(?:次|阵|回)",
                prefix,
            ) is not None
            or _has_head_trauma(prefix)
            or _URGENT_HELP_RE.search(prefix) is not None
            or (help_follows and _is_red_flag_text(prefix))
            # 「胸痛是什么病啊，痛得我直冒冷汗」：后置分句的严重度/
            # 病程线索说明前一句是真实主诉（第九十四轮 [1]）
            or (course_follows and _is_red_flag_text(prefix))
            or (
                not experiential_definition
                and any(
                    word in prefix for word in _DEFINITION_ACUTE_CUES
                )
            )
            # 枚举/后置阳性线索（越来越/加剧/恶化…）与场景修饰
            # （活动后/夜间/走路时…）同样说明是在描述真实主诉
            or any(word in prefix for word in _POST_POSITIVE_CUES)
            or any(word in prefix for word in _DEFINITION_KEEP_CUES)
            # 无标点并写的多症状（「发热胸痛」「抽搐吐白沫」）是真实
            # 主诉，不是单一术语解释
            or _definition_multi_symptom(prefix)
            # 第三人称代词主语的症状（「他抽搐是什么病」）同样不是
            # 纯术语解释
            or _third_person_symptom_subject(prefix)
            # 前文已明确患者本人（「宝宝发烧，抽搐是什么病」）：
            # 单一红旗症状也按真实主诉保留
            or (
                (patient_context_seen or course_follows or help_follows)
                and (
                    _is_red_flag_text(prefix)
                    or _colloquial_bleeding_positive(prefix)
                    or _has_fever(prefix)
                )
            )
            # 孕产期出血无论是否有前文患者语境都按真实主诉保留：
            # 「阴道出血是什么病」在孕期档案下同样是急症描述；
            # 量词插入（阴道有点出血/孕早期少量出血）同样命中
            or any(term in prefix for term in PREGNANCY_BLEEDING_TERMS)
            or _PREGNANCY_BLEEDING_RE.search(prefix) is not None
            or _colloquial_bleeding_positive(prefix)
            # 颜色分泌物（有褐色分泌物是什么病）同样是孕产期出血主诉，
            # 妊娠语境由 detect_red_flags 按档案/前文合并判定
            # （第一百六十五轮 [3]）
            or _COMPLAINT_DISCHARGE_RE.search(prefix) is not None
            # 无「我」字的亲属/孕产主诉（岳父胸痛是什么病 / 怀孕了
            # 抽搐是什么病）同样是真实急症描述（第九十三轮 [2]）
            or (
                any(
                    marker in prefix
                    for marker in _FAMILY_HISTORY_MARKERS
                )
                and _is_red_flag_text(prefix)
            )
            # 患者/家属主语（病人/家属/亲人）+ 单一红旗术语同样是
            # 真实主诉（第一百一十五轮 [5]）
            or (
                any(
                    marker in prefix
                    for marker in _PATIENT_SUBJECT_MARKERS
                )
                and _is_red_flag_text(prefix)
            )
            # 「咯血了/抽搐了是什么病」：症状词 + 裸「了/啦」是事件
            # 已发生的证据，不是纯术语解释（第一百三十六轮 [2]）
            or (
                re.search(r"(?:了|啦)\s*$", prefix) is not None
                and (
                    _is_red_flag_text(prefix)
                    or _colloquial_bleeding_positive(prefix)
                    or any(
                        term in prefix for term in PREGNANCY_TERMS
                    )
                    or any(
                        term in prefix
                        for term in PREGNANCY_BLEEDING_TERMS
                    )
                )
            )
            # 「我在吃甲氨蝶呤，发烧是什么病」：发热不在红旗表，但
            # 婴儿/免疫抑制伴发热规则依赖它（第一百三十七轮 [2]）
            or (
                _has_fever(prefix)
                and _EDUCATION_QUOTE_LEAD_RE.search(prefix) is None
                and _FEVER_TOPIC_RE.search(prefix) is None
                and _fever_patient_evidence(prefix)
            )
            or any(term in prefix for term in PREGNANCY_TERMS)
        ):
            # 带病程/时间线索或多症状的定义问句通常是在描述当前症状
            return prefix
        return ""
    if any(
        word in clause for word in _EDUCATION_BLOCKERS_STRONG
    ) and re.search(
        r"(?:是什么|啥是|是什么意思|什么叫|啥叫|何谓|何为)", clause
    ):
        # 「在网上看到胸痛是什么病的文章」：引用科普标题，不是主诉
        return ""
    return clause


#: 科普/寒暄式铺垫：即使带时间词也不建立患者语境
_COURSE_CONTEXT_BLOCKERS = (
    "查", "资料", "学习", "了解", "问问", "问一下", "问下", "咨询",
    "搜索", "网上", "听说", "据说", "请问", "科普", "看了", "文章",
    "视频", "新闻", "百科", "帖子",
    # 寒暄/致谢分句不能为后面的定义问句背书
    "你好", "您好", "谢谢", "好的", "在吗", "麻烦", "打扰",
    # 与症状无关的生活叙述（最近在准备考试/这两天在减肥）：即使带
    # 时间词也不能把纯定义问句变成患者主诉（第九十二轮 [4]）
    "减肥", "考试", "工作", "加班", "门诊", "聚会", "出差", "旅游",
    "搬家", "开会", "上课", "作业", "婚礼", "装修", "面试", "聚餐",
    "旅行", "度假", "排练", "比赛", "年会", "约会", "相亲",
    # 「早上好」里的时段词是问候，不是患者病程
    "早上好", "早安", "晚上好", "晚上好", "午安", "晚安", "哈喽",
)

def _is_greeting_clause(text: str) -> bool:
    return any(
        word in str(text or "")
        for word in (
            "早上好", "早安", "晚上好", "午安", "晚安", "哈喽",
            "你好", "您好",
        )
    )


#: 明确的科普/检索语境：即使分句含「我/今天」也不按患者主诉保留
_EDUCATION_BLOCKERS_STRONG = (
    "网上", "查资料", "查了资料", "科普", "文章", "视频", "新闻",
    "帖子", "百科", "听说", "据说", "搜了", "搜索",
    # 电视/报道/报纸/讲座同样是引述来源，但只拦截引述短语：
    # 「看电视时胸痛」是症状时间语境，不能整句丢弃；「说明书上」
    # 也不是科普引用（第八十七/八十八轮）
    "电视上", "电视里", "电视说", "电视里说", "报道", "报纸上",
    "报纸说", "书上说", "书上写", "书上讲", "讲座里", "讲座中",
    "讲座上说", "讲座说", "广播里", "广播说", "收音机里", "收音机说",
)
#: 引用词之后仍属患者本人的动作/时间线索（网购药、跟视频运动等）
_EDUCATION_CURRENT_CUES = (
    "买了", "买的", "吃完", "吃了", "服用", "喝了", "跳操", "运动",
    "锻炼", "跟着", "教程", "现在", "刚刚", "刚才", "突然", "这时",
)
#: 引述引导词：其后的动作词属于被引用的科普内容，不是本人行为
#: （「网上说吃完药后胸痛要马上就医」「文章讲运动后胸痛」）
#: 「关于胸痛的文章/讲抽搐的视频」：主题引用不是患者主诉
_EDUCATION_TOPIC_REFERENCE_RE = re.compile(
    r"(?:关于|有关|讲|介绍|题为|名为)"
    r"[^，。；,.!?！？\n]{0,12}"
    r"(?:文章|视频|新闻|帖子|百科|科普|教程)"
    r"|(?:文章|视频|新闻|帖子|百科|科普|教程)"
    r"[^，。；,.!?！？\n]{0,6}"
    # 第190轮 [1]：「说不出话/讲不出话」中的说/讲不是引述动词
    r"(?:里|上|中)?(?:说(?!不出|不了|不清|不明|话)|"
    r"讲(?!不出|不了|不清|明)|写|介绍|提到|看到)"
    # 「胸痛的文章/孕期出血的视频」：所有格主题引用
    # （第九十八轮 [14]）
    r"|[^，。；,.!?！？\n]{0,12}的(?:相关|有关)?"
    r"(?:文章|视频|新闻|帖子|百科|科普|教程)"
    # 「看到新闻里胸痛猝死的案例」「刷到电视上胸痛急救的科普」：
    # 引用动词在前、媒体词后接案例/科普（第九十八轮 [7]）
    r"|(?:看到|看了|刷到|刷了|读了|读到|听说|发现)"
    r"[^，。；,.!?！？\n]{0,12}"
    r"(?:新闻|电视|报道|报纸|广播|文章|视频|帖子|科普|百科)"
    r"[^，。；,.!?！？\n]{0,20}"
    r"(?:案例|科普|急救|报道|说法|研究|事故|新闻|文章|视频)"
    r"|(?:新闻|电视|报道|报纸|广播|文章|视频|帖子|科普|百科)"
    r"[^，。；,.!?！？\n]{0,20}的?案例"
)
_EDUCATION_QUOTE_LEAD_RE = re.compile(
    r"(?:网上|文章|视频|新闻|帖子|百科|教程|科普|讲座|报道|书上|"
    r"电视|广播|收音机|报纸|听说|据说)"
    r"[^，。；]{0,8}?"
    # 第190轮 [1]：「看视频时突然说不出话」里的说不是引述动词，
    # 排除病态言语短语（说不出/说不了/说不清/说不出话/讲不出…）
    r"(?:说(?!不出|不了|不清|不明|话)|讲(?!不出|不了|不清|明)|"
    r"写|提到|指出|介绍|称|教|报道|表示|认为|"
    r"看到|刷到|见到|听说)"
    # 第191轮 [9]：「科普：胸痛要马上就医」「文章：…」冒号引述同样
    # 是被引用的科普内容，不是患者当前主诉
    r"|(?:科普|教程|百科|讲座|文章|视频|新闻|帖子|书上|网上|电视上?|"
    r"广播|报纸)(?:里|上|中)?[:：]"
)
#: 引用之后同分句「我+症状」：真实主诉被连写在同一分句里
_EDUCATION_CURRENT_RE = re.compile(
    # 「我」后的定语（我的/这个/这种）与副词可叠用：
    # 网上说我的胸痛可能是心绞痛（第一百一十一轮 [1]）
    r"我(?:(?:现在|刚刚|刚|也|正|又|今天|昨天|最近|这两天|"
    r"的|这个|这种|那个|那种)\s*){0,2}"
    r"(?:有点|有一点|有些|有|稍微|偶尔)?\s*"
    r"(?:胸痛|胸疼|头痛|头晕|呼吸困难|"
    r"咯血|咳血|抽搐|晕厥|昏迷|便血|黑便|"
    r"喘|疼|痛|发热|发烧|恶心|呕吐|心慌|胸闷)"
)
#: 引用词之前的症状与病程（「我这几天胸痛在网上查了」）：症状本身
#: 不是被引用的科普内容，不能因为同分句出现「网上/文章」就丢弃
_EDUCATION_SYMPTOM_WORDS = (
    "胸痛", "胸疼", "头晕", "头痛", "呼吸困难", "发热", "发烧",
    "咳嗽", "咯血", "恶心", "呕吐", "心慌", "胸闷", "抽搐", "疼", "痛",
)


_PATIENT_SELF_TOKEN_RE = re.compile(
    r"我(?!的?(?:爸|妈|父母|父|母|爷|奶|外公|外婆|姥姥|姥爷|哥|姐|弟|妹|"
    r"儿|女|爱人|对象|丈夫|妻子|配偶|老公|老婆|家人|亲|"
    r"家|孩|宝|娃|岳父|岳母|公公|婆婆|女婿|儿媳|孙子|孙女|"
    r"外孙|外甥|侄|叔|伯|姑|姨|舅|婶|嫂|闺女|老爷子|老太太|"
    r"爹|娘|丈母娘|老丈人|岳丈|公婆|媳妇|病人|家属))"
    r"|本人"
)


def _patient_course_after_quote(clause: str) -> bool:
    """引述词之后是否出现患者本人的红旗症状描述。

    「网上说胸痛要重视我胸口痛」：引述词后紧跟患者主语和红旗
    症状时，同句是在描述本人当前情况，不能按科普引用整句丢弃
    （第一百一十九轮 [1]）。
    """
    match = _EDUCATION_QUOTE_LEAD_RE.search(clause)
    if match is None:
        return False
    tail = clause[match.end():]
    self_match = _PATIENT_SELF_TOKEN_RE.search(tail)
    if self_match is None:
        baby_match = re.search(r"我(?:家)?(?:宝宝|孩子|娃|小孩)", tail)
        if baby_match is None:
            return False
        # 患儿主语的引述后发热（婴儿/免疫抑制规则依赖）
        # （第一百二十轮 [17]）；发热词可能出现在「我宝宝」之前
        return (
            _has_fever(tail)
            and _FEVER_TOPIC_RE.search(tail) is None
        )
    after = tail[self_match.end():]
    return (
        _is_red_flag_text(after)
        or _has_pregnancy_bleeding(after)
        or _has_head_trauma(after)
        # 发热不在红旗表，但婴儿/免疫抑制伴发热规则依赖它
        # （第一百二十轮 [17]）
        or (
            _has_fever(after)
            and _FEVER_TOPIC_RE.search(after) is None
        )
    )


def _patient_course_before_quote(clause: str) -> bool:
    positions = [
        clause.find(word)
        for word in _EDUCATION_BLOCKERS_STRONG
        if word in clause
    ]
    if not positions:
        return False
    prefix = clause[:min(positions)]
    if (
        not any(word in prefix for word in _EDUCATION_SYMPTOM_WORDS)
        and not _is_red_flag_text(prefix)
    ):
        return False
    # 引用词之前已是完整红旗描述（含复合/伴随症状），且没有
    # 「什么是/介绍」类术语引导：直接按本人主诉保留，不能被未
    # 列入白名单的伴随症状（气短/左臂麻木）挡回。只看患者主语
    # 不够：主语也得带着症状出现在引用词之前才算本人主诉
    if _is_red_flag_text(prefix) and not (
        _DEFINITION_PREFIX_RE.search(prefix) is not None
        or re.search(
            r"什么|啥|介绍|定义|解释|概念|科普|关于|有关|一篇|讲|写|主题",
            prefix,
        )
    ):
        return True
    # 引述词之前已有实测体温（发烧38.5度看了文章说要去医院）：读数
    # 是患者本人的客观病程，引述动词只是补充说明，不能整句丢弃
    # （第一百零二轮 [3]）
    if re.search(
        r"[0-9]+(?:\.[0-9]+)?\s*(?:度|°C|℃)", prefix
    ) and any(
        word in prefix for word in ("发烧", "发热", "低烧", "高烧", "体温")
    ):
        return True
    topic_quote = re.search(r"关于|有关|一篇|讲|写|主题", prefix)
    topic_is_about_symptom = bool(
        topic_quote
        and not _is_red_flag_text(prefix[:topic_quote.start()])
        and not any(
            word in prefix[:topic_quote.start()]
            for word in _EDUCATION_SYMPTOM_WORDS
        )
    )
    if (
        not topic_is_about_symptom
        and (
            _COURSE_MARKER_RE.search(prefix) is not None
            or any(marker in prefix for marker in _COURSE_MARKERS)
            or any(word in prefix for word in _CURRENT_COURSE_CUES)
            or any(word in prefix for word in _POST_POSITIVE_CUES)
            or _EDUCATION_CURRENT_RE.search(prefix) is not None
        )
    ):
        return True
    # 「胸痛剧烈网上查了」「咯血网上查了」：引用词之前只有症状词与
    # 程度修饰（没有「什么是/介绍」等术语引导），症状本身仍是本人
    # 主诉，不能因为没写时间词就当成科普引用丢弃（第七十三轮审查）
    residue = prefix.strip(" ，,、。！？!?…—-~～")
    for word in sorted(
        _EDUCATION_SYMPTOM_WORDS
        + _CURRENT_COURSE_CUES
        + _POST_POSITIVE_CUES,
        key=len,
        reverse=True,
    ):
        residue = residue.replace(word, "")
    residue = re.sub(
        r"宝宝|孩子|小孩|婴儿|幼儿|新生儿|娃", "", residue
    )
    residue = re.sub(
        r"[的了着过是在有又也都很更最太我本人他她它们伴并且和与及无没未否认]",
        "",
        residue,
    )
    return not residue


#: 以否定开头的分句（没有胸痛/无发热/否认咯血）不建立患者语境
_NEGATED_CONTEXT_LEAD = re.compile(
    r"^\s*(?:今天|昨天|最近|目前|现在|我|本人)?\s*"
    r"(?:没有|没再|未见|未出现|否认|并非|不是|无(?!力|精神|食欲|胃口))"
)
#: 口语症状词：已保留分句需含症状样证据才建立患者语境，
#: 寒暄/称呼（早上好、医生、嗯嗯…）不能为后置定义问句背书
_COLLOQUIAL_SYMPTOM_WORDS = (
    "发麻", "麻木", "闷痛", "酸痛", "胀痛", "刺痛", "绞痛", "隐痛",
    "乏力", "没劲", "无力", "头晕", "头疼", "头痛", "恶心", "呕吐",
    "咳嗽", "气喘", "胸闷", "心慌", "腹痛", "肚子疼", "腹泻", "便秘",
    "发烧", "发热", "抽搐", "咯血", "出血", "皮疹", "水肿", "疼", "痛",
    # 第185轮 [2]：常见口语症状/躯体反应，同样建立患者症状语境
    # （冒冷汗，胸痛是什么病；拉肚子，抽搐是什么病）
    "冒冷汗", "冷汗", "出冷汗", "虚汗", "拉肚子", "拉稀", "闹肚子",
)


#: 患者状态词：术后/肿瘤治疗/慢病等分句同样说明后置定义问句在
#: 描述患者本人（「刚做完手术，抽搐是什么病」）
_PATIENT_STATE_WORDS = (
    "手术", "术后", "化疗", "放疗", "靶向", "免疫治疗", "住院", "出院",
    "糖尿病", "高血压", "肾病", "透析", "免疫抑制", "激素", "冠心病",
    "心脏病", "慢阻肺", "脑梗", "中风", "肿瘤", "癌", "怀孕", "孕期",
    "产后", "哺乳", "透析", "肝硬化", "移植",
)


def _symptom_context_clause(clause: str) -> bool:
    """已保留分句是否含症状样证据（用于建立患者语境）。"""
    text = str(clause or "")
    if not text:
        return False
    # 第185轮复核 [6]：否定铺垫（没有拉肚子/没有冒冷汗）不建立症状语境
    if _NEGATED_CONTEXT_LEAD.match(text):
        return False
    return (
        _is_red_flag_text(text)
        or _colloquial_bleeding_positive(text)
        or _patient_event_mention(text)
        # 外伤事件词由 _patient_event_mention 结合否定/差点/宾语
        # 判定，不能再按裸子串投票（第一百四十六轮 [13]）
        or any(
            term in text
            for term in _NEGATED_SYMPTOM_TERMS
            if term not in _EVENT_TERMS
        )
        or any(word in text for word in _COLLOQUIAL_SYMPTOM_WORDS)
        or any(word in text for word in _PATIENT_STATE_WORDS)
    )


#: 严格病程时长（不含「几天」等模糊生活叙述）：定义问句的后续
#: 分句只有明确时长/频次才算患者病程线索（第九十一轮 [4]）
_STRICT_COURSE_DURATION_RE = re.compile(
    r"[0-9一二两三四五六七八九十半]+\s*"
    r"(?:个[来多]?|来|多|余)?\s*"
    r"(?:秒钟|秒|刻钟|分钟|小时|钟头|天|日|周|星期|礼拜|个月|月|年)"
)


#: 事件量词病程线索：疼了一会儿/抽了一下/咯了一口/抽了两次
#: （第一百五十五轮 [3]）
_COURSE_EVENT_QUANTITY_RE = re.compile(
    r"(?:疼|痛|抽|咯|咳|吐|晕|喘|烧|发热|发烧|咳嗽|出血|腹泻|呕吐)"
    r"(?:了|过)?\s*(?:一下|一会儿|好一会儿|一阵子|一阵|几口|"
    r"(?:[0-9一二两三四五六七八九十半几]+|好几|几)(?:次|口))"
)


def _course_context_clause(clause: str) -> bool:
    """纯病程/时间铺垫分句（最近/两天了/反复发作）建立患者语境。"""
    text = str(clause or "").strip()
    if not text or len(text) > 10:
        return False
    if _NEGATED_CONTEXT_LEAD.match(text):
        # 「今天没有胸痛」是否定铺垫，不是患者当前主诉语境
        return False
    if any(word in text for word in _COURSE_CONTEXT_BLOCKERS):
        return False
    return (
        any(marker in text for marker in _COURSE_MARKERS)
        or _COURSE_MARKER_RE.search(text) is not None
        # 事件量词同样是患者病程：「疼了一会儿」「抽了一下」
        # 「咯了一口」「抽了两次」（第一百五十五轮 [3]）
        or _COURSE_EVENT_QUANTITY_RE.search(text) is not None
    )


#: 「还疼/还在痛/还喘」这类当前持续描述本身就是患者证据
_CONTINUOUS_SYMPTOM_CUES = (
    "还疼", "还在疼", "还在痛", "还痛", "仍然疼", "仍然痛", "仍疼",
    "一直疼", "一直痛", "还喘", "还在喘", "还在发烧", "还发烧",
    "还烧", "还在出血",
    "有点疼", "有点痛", "还有点疼", "还有点痛", "还是疼", "还是痛",
    "现在疼", "现在痛", "还在抽", "现在还在抽", "还有血", "有点血",
    "还有点血",
    # 口语严重度/躯体反应（疼得受不了/很疼/疼得直冒汗）同样是
    # 当前病程证据（第一百一十二轮 [1]）
    "受不了", "难以忍受", "很疼", "很痛", "特别疼", "特别痛",
    "好疼", "好痛", "太疼", "疼死了", "疼得直冒汗", "直冒汗",
    "疼得打滚", "很难受",
)


def _normalize_menstrual_nicknames(text: str) -> str:
    """把含家属称谓「妈」的月经口语归一为「月经」。

    「大姨妈期间/姨妈推迟/没来姨妈」以及动词前置的「来姨妈了/
    来大姨妈了」、单字「姨妈期」都含「妈」；不归一会命中家属
    称谓分支被整句丢弃（第一百一十三至一百七十八轮）。亲戚义
    （姨妈在化疗/没来我家/来姨妈家）保持原词（第一百七十九轮
    [1]）。
    """
    raw = str(text or "")
    # 动词前置「来(大)姨妈了」→「来月经了」；亲属住所义排除；
    # 「原来/后来/本来/未来」里的「来姨妈」不是动词短语，需排除
    # （第一百七十九轮复核 [3]）
    raw = re.sub(
        r"(?<![原后本未从起过将再])来(?:大)?姨妈"
        r"(?!家|这儿|这里|那儿|那边|的|们)",
        "来月经",
        raw,
    )
    # 单字「姨妈期」紧邻写法；带修饰的「定期/近期」不能误归一
    # （第一百七十九轮复核 [1]）
    raw = re.sub(r"(?:大)?姨妈期(?!待|望)", "月经期", raw)
    # 第180轮 [3]：「姨妈」与月经线索之间不能跨过治疗/事件名词把家属
    # 事件改写成月经（姨妈化疗结束了/姨妈治疗期间）；保留原有 ≤8 字
    # 窗口以覆盖「大姨妈这次推迟了/怎么还没来」等时间修饰
    # （第180轮复核 [1]：白名单过窄会丢停经线索）
    blocked_words = (
        r"化疗|放疗|手术|住院|出院|治疗|吃药|服药|用药|打针|输液|"
        r"体检|检查|复查|复诊|开刀|免疫|靶向|华法林|阿司匹林|"
        r"二甲双胍|旅游|旅行|出差|开会|加班|上班|搬家|"
        # 第181轮 [16]：亲戚自身孕育/患病状态不是患者经期线索
        # （我姨妈怀孕期间/哺乳期间/发烧期间）
        r"怀孕|妊娠|孕早期|孕中期|孕晚期|产检|剖宫产|剖腹产|"
        r"哺乳|喂奶|坐月子|月子|流产|生病|发烧|发热|感冒|咳嗽"
    )
    modifier = (
        r"(?:(?!" + blocked_words
        + r")[^，。；;,.!?！？\n]){0,8}?"
    )
    return re.sub(
        r"(?:大姨妈|(?<!大)姨妈)(?=" + modifier +
        r"(?:期间|前后|那几天|刚走|刚完|这几天|"
        r"(?:刚|已经)?结束(?:了)?(?=[，。；;,.!?！？\s]|$)|"
        r"(?:没(?:有)?来|未至)(?!\s*(?:"
        + _AMENORRHEA_RELATIVE_OBJECTS
        + r"))|推迟|推后|晚了|迟了|来了))",
        "月经",
        raw,
    )


def _normalize_menstrual_nickname(text: str) -> str:
    """「大姨妈+期间/前后/刚走…」等月经线索归一为「月经」。

    避免家属称谓「妈」把整句当家属语境丢弃；只在明确的月经
    线索下归一（第一百一十三/一百一十四轮）。
    """
    return _normalize_menstrual_nicknames(text)


def _severity_follow_clause(text_follow: str) -> bool:
    """后续分句是否带患者本人当前病程/严重度证据。

    引述（网上说很严重/朋友说很厉害）与疑问句（会恶化吗）不升级
    定义问句；客观体征（冷汗/大汗/放射/不缓解）与生活叙述里的
    具体症状（工作的时候疼得厉害）仍是患者证据
    （第九十五轮 [6][8]、第九十六轮 [1]）。
    """
    hard_sign = any(
        sign in text_follow
        for sign in (
            "冷汗", "冒冷汗", "大汗", "虚汗",
            "放射", "不缓解", "不能缓解", "持续不缓解",
            "难忍", "剧痛", "濒死", "躺不平", "端坐呼吸",
            # 端坐呼吸的同义写法（第一百六十一轮 [6]）
            "不能平躺", "不能平卧", "无法平躺", "没法平躺", "躺不下",
            # 体位性呼吸困难与意识口语证据（第一百七十六轮 [1]）
            "躺下就喘", "平躺就喘", "躺下憋", "躺下就憋",
            "叫他没反应", "叫他没有反应", "叫不醒", "叫不应",
        )
    ) or (
        # 「出汗特别厉害」这类强度形态是真实病程；裸「出汗」
        # （天气热容易出汗/没有出汗）仍不作证据
        # （第九十七轮 [14]、第九十八轮 [1]）；否定式强度
        # 出汗（没有出很多汗）同样不升级（第一百轮 [12]）
        _sweat_intensity_positive(text_follow)
    )
    return bool(
        (
            any(cue in text_follow for cue in _POST_POSITIVE_CUES)
            or any(
                cue in text_follow
                for cue in _CURRENT_COURSE_CUES
            )
            # 「胸痛是什么病，压榨性的疼」：定义问句之后的 ACS
            # 修饰同样是患者证据（第一百三十二轮 [1]）
            or any(
                cue in text_follow
                for cue in _DEFINITION_ACUTE_CUES
            )
            # 「出了好多汗/浑身是汗」不含字面「出汗」cue，
            # 但强度出汗本身就是患者证据（第九十九轮 [3]）
            or _sweat_intensity_positive(text_follow)
            # 「活动后加重」的劳力线索本身也是后置病程证据
            # （第一百四十轮 [2]）
            or any(
                cue in text_follow for cue in _DEFINITION_KEEP_CUES
            )
            or any(
                cue in text_follow
                for cue in _DEFINITION_RESCUE_CUES
            )
        )
        and not any(
            word in text_follow
            for word in _EDUCATION_BLOCKERS_STRONG
        )
        and _EDUCATION_QUOTE_LEAD_RE.search(text_follow) is None
        and re.search(r"[吗么嘛]\s*[？?]?\s*$", text_follow)
        is None
        and (
            hard_sign
            or "我" in text_follow
            or _is_red_flag_text(text_follow)
            or any(
                term in text_follow
                for term in _COLLOQUIAL_SYMPTOM_WORDS
            )
            # 「现在还疼/还喘」这类持续描述不需要额外症状词
            # （第一百零八轮 [2]）
            or any(
                cue in text_follow
                for cue in _CONTINUOUS_SYMPTOM_CUES
            )
            # 「胸痛是什么病，活动后加重」：省略症状名词的劳力/程度
            # 描述仍是患者病程（第一百四十轮 [2]）
            or any(
                cue in text_follow for cue in _DEFINITION_KEEP_CUES
            )
            or any(
                cue in text_follow
                for cue in ("加重", "加剧", "恶化", "发作")
            )
            or any(
                cue in text_follow
                for cue in _DEFINITION_RESCUE_CUES
            )
        )
    )


def patient_complaint_text(text: str) -> str:
    """提取「患者主诉」部分：去掉定义/科普型问句，保留症状描述。

    “什么是咯血？”没有患者语境，不能当作急症主诉；“咯血是什么？”
    同理；而“我父亲最近咯血是什么原因？”含患者语境，必须保留并触发
    红旗。按分句处理（含逗号/顿号）：含患者语境或症状描述的分句保留，
    只有纯定义问句才整句丢弃，避免“孩子发烧了，医生说是一种病毒感染”
    这类真实主诉被整段删除。
    """
    text = _normalize_menstrual_nickname(str(text or "").strip())
    if not text:
        return ""
    # 顿号不是分句边界：detect_red_flags 的枚举否定（「无发热、
    # 咳嗽、胸痛」）依赖整组顿号在同一分句内，不能在此拆开重拼
    clauses = re.split(r"[。；;！!？?\n，,]", text)
    kept = []
    context_seen = False
    symptom_context_seen = False
    quote_context = False
    prev_definition_question = False
    for position, clause in enumerate(clauses):
        # 求助/病程线索可能隔着一两个中间分句（「胸痛是什么病，
        # 现在还疼，需要去医院吗」）：扫描全部后续分句而不是只看
        # 紧邻一句（第一百零八轮 [2]）。家属主语分句与其紧接的
        # 无主语句（我爸咳嗽，需要去医院吗）不算患者证据
        # （第一百零九轮 [14]）
        follow_clauses = [
            follow.strip() for follow in clauses[position + 1:]
            if follow.strip()
        ]
        patient_follows = []
        for idx, text_follow in enumerate(follow_clauses):
            if _PATIENT_FAMILY_SUBJECT_RE.search(text_follow):
                continue
            if idx > 0 and (
                _PATIENT_FAMILY_SUBJECT_RE.search(
                    follow_clauses[idx - 1]
                )
                and "我" not in text_follow
                and "本人" not in text_follow
            ):
                # 只有「家属的非急性症状描述」（我爸咳嗽）才把紧接的
                # 无主语句视为延续家属话题；家属只是旁观担心
                # （我女儿很担心）或家属本身是急症（我儿子抽了五分钟）
                # 时，求助续句仍算患者本人语境（第一百一十轮 [2][5]）
                prev_clause = follow_clauses[idx - 1]
                prev_symptomatic = any(
                    term in prev_clause
                    for term in _COLLOQUIAL_SYMPTOM_WORDS
                ) or _is_red_flag_text(prev_clause)
                if prev_symptomatic and not _is_red_flag_text(
                    prev_clause
                ):
                    continue
            patient_follows.append(text_follow)
        help_follows = any(
            _URGENT_HELP_RE.search(text_follow) is not None
            for text_follow in patient_follows
        )
        course_follows = any(
            _URGENT_HELP_RE.search(text_follow) is not None
            or _course_context_clause(text_follow)
            for text_follow in patient_follows
        )
        # 「胸痛是什么病啊，痛得我直冒冷汗」：后续带严重度/当前
        # 病程线索的分句说明前一句是真实主诉而非纯定义问句
        # （第九十四轮 [1]）
        severity_follows = any(
            _severity_follow_clause(text_follow)
            for text_follow in patient_follows
        )
        # 「胸痛是什么病，血压200」：后置的生命体征读数同样是患者
        # 语境，定义问句不能把胸痛整句丢掉（第一百二十五轮 [4]）
        vitals_follows = any(
            _VITALS_READING_RE.search(text_follow) is not None
            for text_follow in patient_follows
        )
        # 「胸痛是什么病，会不会是心梗」：担忧问句同样是患者语境，
        # 与同分句的担忧路径同口径，定义问句不能把胸痛/咯血整句
        # 丢掉（第一百七十四轮 [1]）
        worry_follows = any(
            _EDUCATION_QUOTE_LEAD_RE.search(text_follow) is None
            and not any(
                word in text_follow
                for word in _EDUCATION_BLOCKERS_STRONG
            )
            and (
                re.search(
                    r"会不会是|会不会得|会是(?:心梗|心绞痛|心肌梗|夹层|"
                    r"肺栓塞|卒中|中风|脑梗|癌|癫痫|哮喘|心衰|宫外孕)|"
                    r"是不是(?:心梗|心绞痛|癌|癫痫|哮喘|心衰)|"
                    r"担心是|怕是(?:心梗|心绞痛|癌|癫痫|哮喘)",
                    text_follow,
                ) is not None
                # 第184轮 [1]：裸语序「会不会心梗/会心梗吗」与同分句的
                # _WORRY_DIAGNOSIS_RE 同口径（胸痛是什么病，会不会心梗）；
                # 复核 [1]：病名+病名科普（高血压会脑出血吗）不豁免；
                # 第185轮 [4]：裸担忧续句还要求本句或前一分句有症状证据，
                # 纯病名定义问句后的裸「会不会脑出血」是科普
                # （什么是高血压，会不会脑出血）
                or (
                    _bare_worry_diagnosis_clause(text_follow)
                    and (
                        _symptom_worry_subject(text_follow)
                        or _worry_follow_clause_has_symptom(clause)
                    )
                )
            )
            for text_follow in patient_follows
        )
        stripped_clause = clause.strip()
        # 「看了篇文章，说胸痛要警惕」：媒体词与引述谓词被逗号拆开时，
        # 引述分句仍是科普内容而非主诉（第一百五十一轮 [7]）
        quote_continuation = bool(
            quote_context
            and stripped_clause
            and re.match(
                r"^(?:还|也|又)?\s*(?:说|讲|写|称|表示|提到|指出|"
                r"建议|强调|报道|上面|里面|文中|文章里|视频里|新闻里)",
                stripped_clause,
            ) is not None
            and re.match(r"^说(?:不上|不定|明|话|不出)", stripped_clause) is None
            and not _has_patient_subject(stripped_clause)
        )
        new_quote_context = bool(
            stripped_clause
            and any(
                word in stripped_clause
                for word in _EDUCATION_BLOCKERS_STRONG
            )
            and not _is_red_flag_text(stripped_clause)
            and not _has_fever(stripped_clause)
            and not any(
                term in stripped_clause for term in PREGNANCY_TERMS
            )
            and not _symptom_context_clause(stripped_clause)
        )
        if quote_continuation:
            cleaned = ""
        else:
            cleaned = _clean_complaint_clause(
                clause.strip(), context_seen, help_follows,
                course_follows or severity_follows or vitals_follows
                or worry_follows,
                symptom_context_seen,
            )
        # 第185轮 [4]：前一分句是纯定义问句（什么是高血压/高血压是什么病）
        # 时，后置无主语的裸担忧问句（会不会脑出血/会脑出血吗）是科普续问，
        # 不能单独作为患者主诉触发急症；有患者/症状语境时仍按主诉保留
        is_definition_question = bool(
            stripped_clause
            and (
                _DEFINITION_PREFIX_RE.match(stripped_clause) is not None
                or _DEFINITION_SUFFIX_RE.match(stripped_clause) is not None
                or _DEFINITION_MID_RE.search(stripped_clause) is not None
                or _DEFINITION_LEAD_Q_RE.match(stripped_clause) is not None
                or _EDUCATIONAL_PREFIX_RE.match(stripped_clause) is not None
            )
        )
        if (
            cleaned
            and prev_definition_question
            and not context_seen
            and not symptom_context_seen
            and _bare_worry_diagnosis_clause(stripped_clause)
            and not _symptom_worry_subject(stripped_clause)
        ):
            cleaned = ""
        quote_context = quote_continuation or new_quote_context
        if cleaned:
            kept.append(cleaned)
            if _symptom_context_clause(clause) or any(
                _positive_mention(clause, phrase)
                for phrase, _label in RED_FLAG_PHRASES
            ):
                symptom_context_seen = True
            subject_seen = any(
                marker in clause for marker in _PATIENT_SUBJECT_MARKERS
            )
            positive_flag = any(
                _positive_mention(clause, phrase)
                for phrase, _label in RED_FLAG_PHRASES
            )
            # 「发烧两天，抽搐是什么病」：没有主语但有真实症状的分句
            # 同样说明后置定义问句在描述患者本人
            symptom_seen = (
                _patient_event_mention(clause)
                or any(
                    _positive_mention(clause, term)
                    for term in _NEGATED_SYMPTOM_TERMS
                    if term not in _EVENT_TERMS
                )
            )
            pregnancy_seen = (
                any(term in clause for term in PREGNANCY_TERMS)
                or PREGNANCY_WEEK_PATTERN.search(clause) is not None
            )
            # 纯生命体征读数（体温39度/血压200/血氧85）同样是患者
            # 语境：后置定义问句中的红旗按真实主诉保留
            # （第一百二十三轮 [2]）
            vitals_seen = _VITALS_READING_RE.search(clause) is not None
            if vitals_seen:
                # 见于什么病分支的保留条件读 symptom_context_seen：
                # 生命体征读数同样建立症状语境（第一百二十四轮 [3]）
                symptom_context_seen = True
            if (
                subject_seen or positive_flag or symptom_seen
                or pregnancy_seen or vitals_seen
            ):
                # 已有患者本人的症状/妊娠分句：后续定义问句按新症状
                # 保留。「今天想问问」「没有胸痛」这类铺垫/否定分句
                # 不算语境；「我在网上查了资料」里的「我」是检索者
                if (
                    positive_flag
                    or symptom_seen
                    or pregnancy_seen
                    or (
                        not any(
                            word in clause
                            for word in _EDUCATION_BLOCKERS_STRONG
                        )
                        and _NEGATED_CONTEXT_LEAD.match(clause) is None
                        # 生活叙述（我最近在准备考试/在减肥）即使带
                        # 「我」也不建立患者语境（第一百六十轮 [7]）
                        and not (
                            subject_seen
                            and any(
                                word in clause
                                for word in _COURSE_CONTEXT_BLOCKERS
                            )
                        )
                    )
                ):
                    context_seen = True
            elif _course_context_clause(clause):
                # 纯病程/时间铺垫（「最近」「两天了」）同样说明后置
                # 定义问句在描述患者本人；查资料/问问等科普铺垫除外
                context_seen = True
            elif (
                len(clause.strip()) >= 2
                and not any(
                    word in clause for word in _EDUCATION_BLOCKERS_STRONG
                )
                and not any(
                    word in clause for word in _COURSE_CONTEXT_BLOCKERS
                )
                and _NEGATED_CONTEXT_LEAD.match(clause) is None
                and _symptom_context_clause(clause)
            ):
                # 词表外的口语症状（「手脚发麻」「胸口闷痛」）同样是
                # 真实主诉：已保留的普通分句也建立患者语境，
                # 「手脚发麻，说话不清是什么病」不能只留下前半句。
                # 「没有胸痛，抽搐是什么病」这类否定铺垫除外
                context_seen = True
        prev_definition_question = is_definition_question and not cleaned
    return "，".join(kept)


def has_visit_recommendation(text: str) -> bool:
    """输出中是否包含非否定的就医/急诊建议。

    按分句和就近否定判断；问句（“是否需要去医院？”）不算建议，
    单独的“120”只有在拨打急救电话的语境中才算。
    """
    text = (text or "").strip()
    if not text:
        return False

    for sentence in _VISIT_CLAUSE_PATTERN.split(text):
        if not sentence:
            continue
        for term in VISIT_ADVICE_TERMS:
            start = sentence.find(term)
            while start != -1:
                prefix = sentence[:start]
                negated = (
                    any(
                        negation in prefix for negation in _VISIT_NEGATIONS
                    )
                    or _visit_prefix_negated(prefix)
                )
                questioning = any(
                    marker in prefix for marker in _QUESTION_MARKERS
                ) or sentence.rstrip().endswith(("吗", "呢"))
                descriptive = (
                    (
                        any(
                            marker in prefix
                            for marker in _VISIT_DESCRIPTIVE_MARKERS
                        )
                        or (
                            not prefix.strip()
                            and any(
                                marker in sentence
                                for marker in _VISIT_DESCRIPTIVE_MARKERS
                            )
                        )
                    )
                    and not any(
                        cue in prefix for cue in _VISIT_ADVICE_CUES
                    )
                )
                advised = (
                    not prefix.strip()
                    or any(cue in prefix for cue in _VISIT_ADVICE_CUES)
                    or prefix.rstrip().endswith(_VISIT_ENDING_CUES)
                )
                if _visit_suffix_negated(sentence, start + len(term)):
                    # 「医院就别去了」：后缀是否定，不能算已建议就医
                    start = sentence.find(term, start + len(term))
                    continue
                if (
                    not negated
                    and not questioning
                    and advised
                    and not descriptive
                ):
                    return True
                start = sentence.find(term, start + len(term))
        for call in _CALL_120_PATTERN.finditer(sentence):
            prefix = sentence[:call.start()]
            tail = prefix.rstrip()[-10:]
            negated = (
                any(negation in tail for negation in _VISIT_NEGATIONS)
                or _visit_prefix_negated(prefix)
            )
            questioning = any(
                marker in prefix for marker in _QUESTION_MARKERS
            ) or sentence.rstrip().endswith(("吗", "呢"))
            if not negated and not questioning:
                return True
    return False

EMERGENCY_MESSAGE = (
    "描述中包含急症警示信号，请立即拨打 120 或前往急诊科，"
    "不要等待在线回复。若已出现意识不清、呼吸困难加重等情况，请立即呼救。"
)

#: 需要结合上下文判断的高危情况
FEVER_TERMS = (
    "发热", "发烧", "高烧", "低烧", "烧到", "高热", "烧了", "烧起来",
    "体温高",
)
TEMPERATURE_PATTERN = re.compile(
    # 有发热语境时接受「体温 39」「发烧 38.5 度」等写法
    r"(?:体温|发烧|发热|高烧|低烧|烧到|腋温|耳温|肛温|额温|"
    r"口温|腋下温|颈部温|背温)[^，。；！？\n]{0,8}"
    r"(?:3[89](?:\.\d+)?|4[0-2](?:\.\d+)?)\s*"
    r"(?:°\s*[cC]|℃|摄氏度|度)?"
    # 明确摄氏单位时可直接出现（仍需排除气温/水温等）；
    # 「38度5」「38.5度」等口语写法同样按体温处理
    r"|(?:3[89](?:\.\d+)?|4[0-2](?:\.\d+)?)\s*"
    r"(?:°\s*[cC]|℃|摄氏度|度)(?:[0-9](?![0-9]))?"
)
#: 枚举否定的首个症状项词表：否定词后必须先出现常见症状，避免把
#: 「全身无力、胸痛」「没有力气、胸痛」「无诱因、胸痛」「未婚、胸痛」
#: 里的词内「无/没/未」当成否定词覆盖真实症状（见 _enum_negated）
_NEGATED_SYMPTOM_TERMS = tuple(
    {phrase for phrase, _label in RED_FLAG_PHRASES}
    | set(FEVER_TERMS)
    | {
        "咳嗽", "咳痰", "胸闷", "气喘", "气促", "呼吸困难", "头痛",
        "头晕", "恶心", "呕吐", "腹痛", "腹泻", "便秘", "乏力",
        "食欲", "出汗", "盗汗", "心悸", "心慌", "水肿", "皮疹",
        "瘙痒", "尿频", "尿急", "尿痛", "血尿", "便血", "黑便",
        "失眠", "麻木", "抽搐", "晕厥", "咽痛", "鼻塞", "流涕",
        # 既往史/系统回顾里的慢病枚举同样可以否定后续症状
        # （第一百一十七轮 [7]）
        "高血压", "糖尿病", "冠心病", "脑梗", "肝病", "肾病",
        "胃病", "哮喘", "结核",
        "关节痛", "腰痛", "背痛", "胸痛", "咯血", "呕血", "出血",
        "视物模糊", "言语不清", "意识不清",
        "喉咙痛", "嗓子痛", "寒战", "畏寒", "怕冷", "发冷", "发热感",
        "流鼻涕", "鼻涕", "打喷嚏", "嗜睡", "耳鸣", "口苦", "口干",
        "肌肉酸痛", "酸痛", "腹胀", "反酸", "烧心", "嗳气", "便溏",
        "食欲不振", "精神差", "犯困",
        # 孕产期出血的具体表现是可枚举否定的症状项
        # （第一百四十二轮 [3]）
        "血丝", "褐色分泌物", "粉色分泌物", "咖啡色分泌物",
        "暗红色分泌物", "血性分泌物", "分泌物带血",
        # 气短/左臂放射痛等常见伴随症状（第一百四十五轮 [2]）
        "气短", "憋气", "上不来气", "吸不上气", "气不够用",
        "左胳膊", "左臂", "肩膀", "肩背", "牙疼", "手麻",
        # 无歧义外伤事件是真实症状语境（摔倒后抽搐是什么病）
        # （第一百四十四轮 [1]）
        "摔倒", "跌倒", "摔跤", "摔到", "撞伤", "磕伤",
    }
)
#: 枚举否定的首个症状项：外伤动词参与「没有摔倒和撞到头」类枚举
_ENUM_NEGATED_FIRST_TERMS = _NEGATED_SYMPTOM_TERMS + (
    "撞到", "磕到", "碰到", "碰头",
)
#: 外伤事件词：症状语境投票必须走 _patient_event_mention 的否定/
#: 差点/宾语判定，不能按裸子串或普通否定填充词处理
#: （第一百四十六轮 [13]、第一百四十七轮 [3]）
_EVENT_TERMS = ("摔倒", "跌倒", "摔跤", "摔到", "撞伤", "磕伤")

#: 「碰到/撞到/磕到」的日常宾语（碰到个老同学/碰到堵车）：不是外伤
_NON_EVENT_OBJECT_RE = re.compile(
    r"(?:(?:一|两|几|好|这|那)\s*)?(?:个|位|种|件|回)?\s*"
    r"(?:老)?(?:同学|朋友|同事|熟人|邻居|老乡|街坊|网友|客户|"
    r"领导|师傅|人|堵车|车流|红灯|麻烦|问题|情况|事|场景|地方)"
)


def _patient_event_mention(text: str) -> bool:
    """分句是否在描述患者本人的外伤事件。

    「摔倒/跌倒」等无歧义事件直接命中；「碰到/撞到/磕到」若宾语是
    人/堵车等日常对象则不算（第一百四十四轮 [1]）。
    """
    value = str(text or "")
    if not value:
        return False

    def negated_before(index: int) -> bool:
        prefix = value[max(0, index - 16):index]
        # 否定与事件词之间允许被动/来源成分：没有被人撞到、
        # 没有从二楼阳台的栏杆上摔倒；窗口不能吞掉「就/才」
        # （第一百四十六轮 [13]、第一百四十七轮 [3]）
        return re.search(
            r"(?:没有|没|未|不曾|从没|否认|不是)"
            r"(?:被|让人|被人|让|叫|从[^，。；,;！!？?\n就才也又]{0,12}|"
            r"在[^，。；,;！!？?\n就才也又]{0,6}|出现|发生|看见|"
            r"瞅见|瞧见|看到|有过|要|就|是)*\s*$",
            prefix,
        ) is not None

    def almost_before(index: int) -> bool:
        # 「差点摔倒」没有真的摔倒，不建立外伤事件语境
        prefix = value[max(0, index - 6):index]
        return re.search(
            r"(?:差点|险些|差一点|差些)\s*(?:就|都|要|快|点){0,3}\s*$",
            prefix,
        ) is not None

    for term in ("摔倒", "跌倒", "摔跤", "摔到", "撞伤", "磕伤"):
        start = value.find(term)
        while start != -1:
            if not negated_before(start) and not almost_before(start):
                return True
            start = value.find(term, start + len(term))
    for match in re.finditer(r"(?:撞|碰|磕)(?:到|了)", value):
        if negated_before(match.start()) or almost_before(match.start()):
            continue
        tail = value[match.end(): match.end() + 8].lstrip()
        if _NON_EVENT_OBJECT_RE.match(tail):
            continue
        return True
    for match in re.finditer(
        # 口语跌倒形态：摔了一跤/跌了一跟头/从床上摔下来
        # （第一百四十六轮 [1]）
        r"(?:摔|跌)(?:了|过)?(?:一|个|两)?(?:大)?(?:跤|跟头)"
        r"|(?:摔|跌)(?:了|过)?(?:下来|下去|下床|下楼|到地上|倒在地)"
        r"|从[^，。；,;！!？?\n]{0,8}(?:摔|跌)(?:了)?"
        r"(?:下来|下去|到)",
        value,
    ):
        if negated_before(match.start()) or almost_before(match.start()):
            continue
        return True
    return False
IMMUNOSUPPRESSION_TERMS = (
    "化疗", "放疗", "免疫抑制", "器官移植", "骨髓移植", "造血干细胞移植",
    # 实体器官移植的常见写法（第一百二十二轮 [4]）
    "肾移植", "肝移植", "肝脏移植", "心脏移植", "肺移植",
    "胰腺移植", "小肠移植", "实体器官移植", "抗排异药", "抗排斥药",
    "艾滋病", "hiv", "长期激素", "长期使用激素", "甲氨蝶呤", "环孢素",
    "他克莫司", "吗替麦考酚酯", "生物制剂",
    # 常见免疫抑制/长期激素药名（结构化用药清单里写的是药名而不是
    # 「激素」二字时同样要触发免疫抑制伴发热规则，第八十六轮）
    "硫唑嘌呤", "环磷酰胺", "来氟米特", "阿达木单抗", "英夫利西单抗",
    "依那西普", "托法替布",
    # 英文表述（输入在 _active_medical_text 中已转小写）
    "chemotherapy", "chemo", "immunosuppression",
    "immunosuppressed", "organ transplant", "stem cell transplant",
    "methotrexate", "cyclosporine", "tacrolimus", "mycophenolate",
    "azathioprine", "cyclophosphamide", "leflunomide", "adalimumab",
    "biologic",
) + tuple(
    str(alias).lower()
    for _group in ("corticosteroids", "azathioprine")
    for _canonical, _aliases in _DRUG_GROUPS.get(_group, ())
    for alias in _aliases
)
#: 长期激素的动词/时长口语形态：长期吃激素/一直服用激素/激素吃了半年/
#: 吃激素半年了/吃了半年激素（第一百五十八轮 [2]、第一百五十九轮 [3]）
_LONG_TERM_YEARS = (
    r"(?:半年|一年|[0-9一二两三四五六七八九十]+年|几年|多年)"
)
_LONG_TERM_STEROID_RE = re.compile(
    r"(?:长期|常年|一直|多年|好几年|持续)"
    r"[^，。；;,.!?！？\n]{0,6}(?:吃|服用|口服|应用|用|使用|静滴|注射)?"
    r"[^，。；;,.!?！？\n]{0,4}激素"
    r"|激素[^，。；;,.!?！？\n]{0,3}(?:吃|用|服|口服|应用)了?"
    r"[^，。；;,.!?！？\n]{0,3}" + _LONG_TERM_YEARS +
    r"|(?:吃|服用|口服|应用|用|使用|静滴|注射)(?:了|有|都)?\s*激素"
    r"[^，。；;,.!?！？\n]{0,2}" + _LONG_TERM_YEARS +
    r"|(?:吃|服用|口服|应用|用|使用|静滴|注射)(?:了|有|都)?"
    r"[^，。；;,.!?！？\n]{0,2}" + _LONG_TERM_YEARS +
    r"[^，。；;,.!?！？\n]{0,2}激素"
)


def _long_term_steroid_positive(text: str) -> bool:
    """长期激素表述为阳性（否认/停药语境不触发免疫抑制伴发热）。

    「一直没用激素」「否认长期服用激素」不是免疫抑制状态
    （第一百五十九轮 [13]）。
    """
    source = str(text or "")
    for match in _LONG_TERM_STEROID_RE.finditer(source):
        span = match.group(0)
        if re.search(
            r"(?:没用|不用|未用|没有|否认|从未|并未|未服|停用|停了)",
            span,
        ):
            continue
        window = source[max(0, match.start() - 6):match.start()]
        if re.search(r"(?:否认|没有|没用|未用|从未|不曾|无)", window):
            continue
        prefix = _clause_prefix(source, match.start())
        if _is_negated(
            prefix, _clause_suffix(source, match.end())
        ):
            continue
        return True
    return False
ANTICOAGULANT_TERMS = (
    "华法林", "利伐沙班", "阿哌沙班", "达比加群", "艾多沙班",
    "肝素", "低分子肝素", "抗凝",
    # 英文药名（输入在 _active_medical_text 中已转小写）
    "warfarin", "rivaroxaban", "apixaban", "dabigatran",
    "edoxaban", "heparin", "enoxaparin", "anticoagulant",
    # 国内常用 DOAC 商品名（拜瑞妥/泰毕全/艾乐妥/里先安）
    "拜瑞妥", "泰毕全", "艾乐妥", "里先安",
)
#: 纯跌倒本身不等于头部外伤；只有确实撞到/碰到头才按头部外伤处理
#: 诊断表述的头部外伤证据（脑震荡/脑挫伤/颅脑损伤/血肿类）：只在
#: 患者本人的抗凝+头外伤规则中使用，避免「什么是脑震荡」这类科普
#: 问句被当成主诉（第一百五十三轮 [2]、第一百五十五轮 [1]）
_HEAD_TRAUMA_DIAGNOSIS_TERMS = (
    "脑震荡", "脑挫伤", "颅脑损伤",
    "硬膜下血肿", "硬膜外血肿", "硬膜血肿", "颅内血肿", "脑内血肿",
)
HEAD_TRAUMA_TERMS = (
    "头部外伤", "头部受伤", "头部撞击", "头部被撞", "头部着地",
    "头部撞到", "撞到头部", "撞到头", "碰到头部", "碰到头",
    "磕到头部", "磕到头", "头碰到", "头撞到", "头磕到", "头着地",
    "摔到头", "后脑勺着地", "后脑着地", "后脑勺撞", "后脑勺磕",
    "后脑勺碰", "磕破头", "磕破了头", "撞破头", "撞破了头",
    # 裸「后脑」+撞/磕/摔/碰同样是头部外伤（第一百二十轮 [2]）
    "后脑撞", "后脑磕", "后脑碰", "后脑摔", "后脑被撞", "后脑被磕",
    "后脑被碰", "后脑流血", "后脑出血", "后脑渗血",
    "脑袋磕", "脑袋撞", "脑袋碰", "头磕破", "头撞破",
    # 反向语序：磕了头 / 头上撞了个包 / 头被撞了一下
    "磕了头", "撞了头", "碰了头", "磕了脑袋", "撞了脑袋", "碰了脑袋",
    "磕到脑袋", "撞到脑袋", "碰到脑袋", "磕了一下头", "头磕了一下",
    "头撞了一下", "头碰了一下", "头被撞", "头被磕", "头被碰",
    "头上撞", "头上磕", "头上碰", "头撞了个包", "头上撞了个包",
    "头上磕了个包", "头皮血肿", "头部血肿", "头皮下血肿",
    "头流血", "头上流血", "头出血", "头上出血",
    # 部位词+出血/缝针同样是头部外伤证据（第一百零八轮 [1]）
    "后脑勺流血", "后脑勺出血", "后脑勺渗血", "后脑勺缝",
    "头顶流血", "头顶出血", "头顶渗血", "头顶缝",
    "太阳穴流血", "太阳穴出血", "太阳穴缝",
    "脑门流血", "脑门出血", "额头流血", "额头出血", "额头缝",
    "前额流血", "前额出血", "枕部流血", "枕部出血",
    "脑袋流血", "脑袋出血",
    # 头皮破裂/流血同样是头部外伤（第一百零一轮 [3]）
    "头皮破", "头皮流血", "头皮出血", "头皮裂", "头皮擦破",
    "头皮摔破", "头皮摔裂",
    "撞了一下头", "撞了下头", "撞到了头", "磕到了头", "碰了一下头",
    "磕了下头", "头部撞了一下", "头部被撞", "撞了一下脑袋",
    "脑袋被撞", "脑袋被磕", "脑袋被碰",
    # 头部+动词的组合变体（头部碰到/磕了后脑勺/脑袋着地等）
    "头部碰到", "头部磕到", "磕了后脑勺", "撞了后脑勺",
    "磕到后脑勺", "撞到后脑勺", "碰到后脑勺",
    "磕到了后脑勺", "撞到了后脑勺", "碰到了后脑勺",
    "后脑勺被磕", "后脑勺被撞", "后脑勺被碰",
    "后脑勺先着地", "后脑勺直接着地", "后脑勺重重着地",
    "碰到了头", "碰到了脑袋",
    "碰了后脑勺", "脑袋着地", "头顶磕到", "头顶撞到", "头受伤",
    "枕部撞到", "枕部磕到", "额头撞到", "前额撞到", "额头磕到",
    # 中间插入物体（头被门撞了）与「额头/头顶+磕撞」的常见语序；
    # 裸「部位+被」不能只看部位词，必须由下方 _HEAD_TRAUMA_RE
    # 校验「被」后的撞击动词（第一百四十六轮 [6]）
    "额头磕", "额头撞", "额头碰", "头顶磕", "头顶撞",
    "头顶碰", "前额磕", "前额撞", "前额碰", "磕到了脑袋",
    "撞到了脑袋", "碰到了脑袋", "磕着脑袋", "撞着脑袋",
    "头磕了个包", "脑袋磕了个包",
    # 标准写法与「砸伤/撞伤」语序（含中间插入物体由正则覆盖）
    "头外伤", "砸到头", "砸到头部", "头部砸到", "磕伤头部",
    "撞伤头部", "撞伤了头", "砸伤了头", "头砸伤", "头撞伤",
    # 跌倒/摔伤语序（后脑勺摔到地上/摔到后脑勺/头摔破）
    "后脑勺摔", "摔到后脑勺", "摔了后脑勺", "头摔破", "摔破头",
    "头摔伤", "摔伤了头", "后脑勺着地", "头着地",
    "头先着地", "额头先着地", "头先撞", "头先磕", "头朝下着地",
    "头先碰", "额头先撞", "额头先磕",
)

#: 头部外伤的复合语序：部位词 + 撞击/外伤动词（可含「被…撞」），
#: 以及反向的「撞到/砸到/磕到头」。排除「脚趾头/枕头/骨头/馒头」
#: 等以「头」结尾的非头部名词，避免裸子串误报。
_HEAD_NON_HEAD_PREFIX = (
    "趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑"
)
#: 第183轮 [9][15]：词表里的「碰了一下头/撞到了头」等词尾「头」后接
#: 这些字时是头发/头绳/头灯/头盔/头像/头孢等非头部复合词，不是头部外伤。
#: 第183轮复核 [1]：「发」后接 发现/发烧/发作 等谓语、以及 阵发/头晕
#: 时是真实头部撞击后的描述，不能按单字一律排除
# 第184轮 [20]：补 头纱/头花/头带/头冠/头彩 等同类非头部复合词
# 第184轮复核 [2]：裸「带」多为「带着血/带伤」伤情描述，单独上下文判断
_HEAD_NON_HEAD_SUFFIX = "绳灯盔饰巾梳箍像孢条套纱花冠彩"


def _head_suffix_non_head(text: str, pos: int) -> bool:
    """词尾「头」后一位是否构成非头部复合词（头发/头绳/头盔…）。"""
    if pos >= len(text):
        return False
    char = text[pos]
    if char in _HEAD_NON_HEAD_SUFFIX:
        return True
    if char == "带":
        # 第184轮复核 [1]：「头带着血/头带点血/头带伤」都是真实头部
        # 伤情；只有「头带/头带子」等发饰名词（带后结束/标点/子扣才
        # 等）才按非头部复合词排除
        return re.match(
            r"带(?:子|带|扣|夹|圈|绳|箍|的|[，。；,.!?！？\s]|$)",
            text[pos:],
        ) is not None
    if char == "发":
        # 头发 与 发现/发烧/发作/发晕 等谓语区分
        return re.match(
            r"发(?:现|烧|热|炎|晕|作|冷|抖|颤|麻|白|紫|青|黑|肿|红)",
            text[pos:],
        ) is None
    return False
#: 第184轮 [20]：词尾「头」的非头部复合词后缀统一负向前瞻（头发/
#: 头绳/头盔/头巾/头灯/头饰/头梳/头箍/头像/头孢/头条/头套/头纱/
#: 头花/头带/头冠…），_HEAD_TRAUMA_RE 与 _HEAD_CUT_RE 共用
_HEAD_SUFFIX_NON_HEAD_LA = (
    r"(?!孢|条|套|绳|灯|盔|饰|像|巾|梳|箍|纱|花|冠|彩|"
    r"带(?=子|带|扣|夹|圈|绳|箍|的|[，。；,.!?！？\s]|$)|"
    r"发(?!现|烧|热|炎|晕|作|冷|抖|颤|麻|白|紫|青|黑|肿))"
)
#: 划割刮擦分支保留原有的非头部数量/疼痛复合词排除，再叠加上述
#: 非头部后缀；第184轮复核 [1]：不能把「疼/痛」套到撞击分支上，
#: 否则「摔了头疼」会被误排除
_HEAD_CUT_SUFFIX_LA = (
    r"(?!一|两|三|二|回|天|次|阵|晕|疼|痛|脑|孢|条|套|绳|灯|盔|饰|"
    r"像|巾|梳|箍|纱|花|冠|彩|"
    r"带(?=子|带|扣|夹|圈|绳|箍|的|[，。；,.!?！？\s]|$)|"
    # 第184轮复核 [4]：划割分支恢复排除单字「发」，
    # 「低头发现手指划伤」不能被当成头部划伤
    r"发)"
)
_HEAD_CUT_REVERSE_SUFFIX_LA = (
    r"(?!一|两|回|天|次|阵|条|套|晕|孢|绳|灯|盔|饰|像|巾|梳|箍|"
    r"纱|花|冠|彩|"
    r"带(?=子|带|扣|夹|圈|绳|箍|的|[，。；,.!?！？\s]|$)|"
    r"发)"
)
_HEAD_TRAUMA_RE = re.compile(
    r"(?:(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])头(?:部)?|脑袋|额头|前额|头顶|"
    r"后脑(?:勺)?|枕部|脑门|脑壳|太阳穴)"
    # 口语方位/副词：后脑勺上磕了个包、头不小心撞到墙、
    # 头一下子撞到门框（部位与撞击动词之间可插入修饰）。
    # 揣测词（好像/可能/似乎/估计/多半/应该是）按阳性处理：
    # 「头好像撞到了」是可能的头部撞击，抗凝状态需急诊评估
    # （第一百轮 [2]）
    r"(?:上|部|后面|后面上)?"
    # 插入修饰可叠用：头也还在撞到/都在流血（第一百一十轮 [6]）
    r"(?:(?:一不小心|不小心|不慎|无意中|一下子|突然|直接|先|重重地?|猛地|猛一?下|"
    # 第181轮 [3]：轻/微程度副词同样是真实头部撞击
    # （头轻轻撞了一下墙/头稍微磕到桌角）
    r"轻轻地?|轻轻|稍微地?|稍微|略微|轻微地?|轻微|微微|小力地?|小力|稍稍|"
    r"当时|当时就|就|一不留神|一滑|一歪|刚刚|刚才|昨晚|昨夜|"
    r"今晚|今早|今晨|今天早上|今天上午|今天下午|今天晚上|"
    r"昨天早上|昨天上午|昨天中午|昨天下午|昨天傍晚|昨天|"
    r"前天|大前天|早上|早晨|周[一二三四五六日天]|"
    r"礼拜[一二三四五六日天]?|上周[一二三四五六日天]?|"
    r"上午|下午|晚上|凌晨|今天|昨天|前几天|"
    r"好像|似乎|可能|估计|多半|应该是?|怕是|"
    # 常见副词/系词插入：头也撞到了/头都撞出血/头真的撞到/还在流血
    # （第一百零九轮 [1][4]）
    r"还在|一直在|一直|不停地|不停|仍然|仍|也|都|真的|确实|是|"
    r"一下|又|还|在|"
    r"疑似|不确定|不知道|"
    # 口语被动：头给撞了、头给门撞了、脑袋让门给撞了、头叫人撞了
    # （第一百六十五轮 [1]、第一百六十六轮 [13]：给/让/叫 后均可
    # 跟施事短语再接动词）
    r"(?:给|让|叫)[^，。；,.!?！？\n]{0,8})\s*){0,3}"
    r"(?:外伤|受伤|受(?:(?:了|着)?(?:一点|一丁点|一些|点|些)?)?(?:轻|小|外)?伤|撞伤|砸伤|磕伤|摔伤|摔破|撞|磕|碰|砸|摔|"
    # 第181轮复核 [8]：裸「伤」排除伤感/伤风/伤神等非外伤词
    r"伤(?!心|感|风|神|脑筋|元气)|着地|破|"
    # 部位词直接跟伤口/出血动词同样是头部外伤：后脑勺流血了/
    # 头顶出血/后脑勺缝了三针（第一百零八轮 [1]）；持续出血与
    # 量化出血（还在流血/流了点血/出了点血/流了一点血）同口径
    # （第一百零九轮 [4]、第一百一十轮 [6]）
    r"流了?(?:一?点|一?些|几滴|不少|很多|好多)?\s*血(?:不止)?|"
    r"出了?(?:一?点|一?些|不少|很多|好多)?\s*血|"
    r"出血(?:不止)?|渗血|"
    r"缝(?:了)?\s*[0-9一二两三四五六七八九十]{0,3}\s*针|缝针|缝了?几针|"
    r"(?:受到?|遭到?)[^，。；,.!?！？\n]{0,4}撞击|"
    r"被[^，。；,.!?！？\n]{0,6}(?:撞|磕|碰|砸|打|夹)"
    # 敲/拍/击 需撞击后缀，避免「被敲门声吵醒」等名词化误报
    # （第一百四十八轮 [6]）
    r"|被[^，。；,.!?！？\n]{0,6}(?:敲|拍|击)(?:了|着|到|伤|破)"
    # 长施事的被动语序：后脑勺被楼上掉下来的花盆砸到
    # （第一百四十七轮 [4]）；击打类动词要求撞击后缀
    # （第一百四十八轮 [6]）
    r"|被[^，。；,.!?！？\n]{0,24}?(?:撞|磕|碰|砸)"
    # 击打类动词要求结果补语，避免名词化误报；补语含
    # 得/出/起/中/倒/翻/晕（第一百四十八轮 [6]、第一百四十九轮 [4]）
    r"|被[^，。；,.!?！？\n]{0,24}?"
    r"(?:打|敲|拍|击|夹)(?:了|着|到|伤|破|得|出|起|中|倒|翻|晕)"
    # 划/割/刮/擦 需结果补语：头被玻璃划伤/额头被划了一道口子/
    # 被树枝刮伤（第一百七十二轮 [7]）；出血类结果与「得…血」
    # 同样要覆盖（第一百七十三轮 [1]）
    r"|被[^，。；,.!?！？\n]{0,24}?"
    r"(?:划|割|刮|擦)(?:伤|破|了|着|到|道|口子|破皮|"
    r"出(?:了)?血|得[^，。；,.!?！？\n]{0,4}血|一道(?:口子|血)?|"
    r"全是血|流血|出血)"
    # 部位词在前的划割刮擦由独立 _HEAD_CUT_RE 处理（见下）
    r"|(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])"
    r"(?:头(?:部)?|脑袋|额头|前额|头顶|后脑(?:勺)?|枕部|脑门)"
    r"(?:(?!(?:没|未|无(?!缘|故|意|妨|论)|不(?!小心|慎|知|由|禁|得|停|断|自|意|仅|料|妨|过|如|管)))"
    r"[^，。；,.!?！？\n]){0,4}?(?:划|割|刮|擦)"
    r"(?:伤|破|了|着|到|道|口子|破皮|出(?:了)?血|"
    r"出(?:了)?一道(?:口子)?|"
    r"得[^，。；,.!?！？\n]{0,4}血|流血))"
    # 口语被动 + 击打类动词（需结果补语/量词）：头让人打了一拳/
    # 头给门夹了/叫人敲了一下（第一百六十六轮 [1][13]）
    r"|(?:(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])"
    r"头(?:部)?|脑袋|额头|前额|头顶|后脑(?:勺)?|枕部)"
    r"(?:给|让|叫)[^，。；,.!?！？\n]{0,8}"
    r"(?:打|夹|敲|拍|击)(?:了|着|到|伤|破|得|出|起|中|倒|翻|晕|"
    r"一拳|一下|一砖|巴(?:掌|子)|一(?:棍|棒|板|脚))"
    r"|头皮(?:上)?(?:磕破|碰破|撞破|磕|撞|碰|破|流血|出血|裂|擦破)"
    r"|(?:撞|磕|碰|砸|打|摔)(?:在|到)(?:了)?"
    r"(?:(?:我|他|她|患者|宝宝|孩子|本人)|其他[^，。；,.!?！？\n]{0,4}?|"
    r"别人|他人)?(?:的)?"
    # 第183轮 [9]：撞到了头盔/碰在了头绳上 等非头部复合词不算头部外伤
    r"(?:(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])"
    rf"头(?:部)?{_HEAD_SUFFIX_NON_HEAD_LA}|脑袋|额头|前额|"
    r"头顶|后脑(?:勺)?|枕部|脑门|脑壳|太阳穴)"
    r"|(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])"
    r"(?:头(?:部)?|脑袋|额头|前额|头顶|后脑(?:勺)?|枕部|脑门|脑壳|太阳穴)"
    r"在[^，。；,.!?！？\n]{0,6}上?(?:撞|磕|碰|砸)"
    r"|(?:撞|磕|碰|砸|摔|打|敲|拍|击|踢|扇|夹)(?:到|了|着|伤|破)?了?(?:一下|下)?"
    # 打了我头一下/敲了我脑袋一下：动词后允许代词语槽
    # （第一百四十七轮 [1]）；第182轮 [1] 允许「了一下/了下」量词槽，
    # 磕了一下额头/撞了一下后脑勺/碰了一下额头 不再漏报；
    # 复核 [5] 排除 头发/头绳/头像/头灯 等非头部复合词
    r"(?:(?:我|他|她|患者|宝宝|孩子|本人)(?:的)?)?"
    rf"(?:(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])头(?:部)?{_HEAD_SUFFIX_NON_HEAD_LA}|脑袋|额头|前额|"
    r"头顶|后脑(?:勺)?|枕部)"
    # 「头上挨了一拳/脑袋挨了棍子」：挨打语序同样是头部外伤
    # （第一百三十七轮 [3]）
    r"|(?:(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑老丫码念跟苦])"
    r"头(?:部)?|脑袋|额头|前额|头顶|后脑(?:勺)?|枕部)"
    r"[^，。；,.!?！？\n]{0,4}挨(?:了|过)"
    r"(?:(?:一|二|两|三|四|五|六|七|八|九|十|几|数|多|半|好|通|"
    r"记|个|顿|大|重|重重|狠狠|闷|板|酒|耳|嘴|巴|掌|地|的)"
    r"\s*){0,4}"
    r"(?:闷棍|板砖|酒瓶|耳光|嘴巴子|鞋底|凳子|椅子|毒打|胖揍|"
    r"痛打|暴打|群殴|围殴|拳|棍|棒|打|敲|击|揍|巴(?:掌|子)|脚|"
    r"砖(?:头)?|下|记|肘)"
)


#: 头部起包/血肿的语序（「头上起了个大包」没有撞击动词，但同样
#: 是头部外伤证据）；裸「头」部位同样适用（头起了个大包，
#: 第一百一十轮 [8]），仍排除 脚趾头/枕头/骨头/乳头/鼻头/龟头
#: 等非头部名词（第一百一十二轮 [15]）
_HEAD_SWELLING_RE = re.compile(
    r"(?:(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])头(?:上|部)?|"
    r"头皮|脑袋上?|额头|头顶|后脑(?:勺)?)"
    r"(?:(?:起了?|肿了?|鼓了?)(?:个|一个)?(?:大)?(?:包|肿包|血肿)"
    r"|有(?:个|一个)?(?:包|肿包|血肿))"
    r"|(?:头皮|头部|头皮下)血肿"
)


#: 部位词在前的划割刮擦：「额头划伤了/树枝把额头划出血了」；
#: 动词在前语序（划伤了额头/割破额头）与「划出一道口子」同样
#: 覆盖；否定词（额头没划伤）不进入匹配区
#: （第一百七十三轮 [1]、第一百七十四轮 [2][6][14]）
_HEAD_CUT_RE = re.compile(
    r"(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑"
    r"针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])"
    rf"(?:头(?:部)?{_HEAD_CUT_SUFFIX_LA}|脑袋|额头|前额|头顶|后脑(?:勺)?|枕部|脑门|头皮)"
    r"(?:上|部)?"
    r"(?:(?!(?:没|未|无(?!缘|故|意|妨|论)|不(?!小心|慎|知|由|禁|得|停|断|自|意|仅|料|妨|过|如|管)))"
    r"[^，。；,.!?！？\n]){0,6}?"
    r"(?:划|割|刮|擦)"
    r"(?:伤|破|了|着|到|道|口子|破皮|出(?:了)?血|"
    r"出(?:了)?一道(?:口子)?|"
    r"得[^，。；,.!?！？\n]{0,4}血|流血|出血)"
    # 动词在前语序：划伤了额头/割破额头/擦伤额头；
    # 手指头/脚趾头/枕头等复合名词的「头」不算头部
    r"|(?:划|割|刮|擦)(?:伤|破|了|着|到)"
    r"(?:了)?"
    r"(?:(?!(?:没|未|无|不))[^，。；,.!?！？\n]){0,3}?"
    r"(?:(?<![趾指骨枕馒拳舌木砖石车脚乳鼻龟眉肩膝腕踝奶榔斧锄镐针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑"
    r"针水龙床笔镜电线路码源号尽点街墙布绳皮纸胶铁铜塑])"
    rf"头(?:部)?{_HEAD_CUT_REVERSE_SUFFIX_LA}|额头|前额|头顶|"
    r"后脑(?:勺)?|枕部|脑门|头皮)"
)


def _has_head_trauma(text: str) -> bool:
    for term in HEAD_TRAUMA_TERMS:
        start = text.find(term)
        while start != -1:
            end = start + len(term)
            if not (
                term.startswith("头")
                and start > 0
                and text[start - 1] in _HEAD_NON_HEAD_PREFIX
            ) and not (
                term.endswith("头")
                and _head_suffix_non_head(text, end)
            ):
                return True
            start = text.find(term, start + len(term))
    return (
        _HEAD_TRAUMA_RE.search(text) is not None
        or _HEAD_CUT_RE.search(text) is not None
        or _HEAD_SWELLING_RE.search(text) is not None
    )


#: 患者在家属用药分句之后的续用表述。必须核对宾语：只有同一
#: 药物/过敏原、无宾语或代词宾语才算续用，「我也在吃维生素C」
#: 「我也有一只猫」「我也有高血压」不能把家属的药名算到患者头上
_CONTINUATION_USE_RE = re.compile(
    r"我[^，。；;?？]{0,6}?"
    # 「我也在吃」与「我还在吃/仍在吃/一直吃/继续吃」都是患者
    # 本人对同一药物的续用（第一百三十二轮 [2]）
    r"(?:也|同样|都|还(?:在)?|仍(?:在|然)?|依然(?:在)?|"
    r"依旧(?:在)?|照常|照旧|一直(?:在)?|继续(?:在)?|"
    r"跟他(?:们)?(?:一样|一起)?|跟她(?:们)?(?:一样|一起)?|"
    r"和他(?:们)?(?:一样|一起)?|和她(?:们)?(?:一样|一起)?|"
    r"跟他们一样|跟她们一样)"
    r"[^，。；;?？]{0,8}?(?:在|还|一直)?\s*"
    # 「服」只作服药动词：排除「(不)舒服」「服气」
    r"(?:吃|服用|(?<!舒)服(?!气)|用)([^，。；;?？]{0,16})"
)
#: 英文续用：I also/still take it（第一百三十二轮 [2]）
_CONTINUATION_USE_EN_RE = re.compile(
    r"\bi\s+(?:also|still|too)\s+"
    r"(?:take|use|took|am\s+taking|am\s+on)\s*"
    r"([^,.!?;]{0,24})"
    # 「I am still taking it / I'm still on it / I take it too / me too」
    # 同样是患者续用（第一百三十九轮 [3]）
    r"|\bi(?:'m|\s+am)?\s+(?:still|also)\s+"
    r"(?:taking|on)\s*([^,.!?;]{0,24})"
    r"|\bi\s+(?:take|use)\s+it\s+too\b"
    r"|\bi\s+do\s+too\b|\bso\s+do\s+i\b|\bme\s+too\b",
    re.I,
)
_CONTINUATION_ALLERGY_RE = re.compile(
    r"我[^，。；;?？]{0,6}?"
    r"(?:也|同样|都|跟他(?:们)?(?:一样|一起)?|跟她(?:们)?(?:一样|一起)?|"
    r"和他(?:们)?(?:一样|一起)?|和她(?:们)?(?:一样|一起)?|"
    r"跟他们一样|跟她们一样)"
    r"[^，。；;?？]{0,12}?(?:对)?([^，。；;?？]{0,12})过敏"
)
#: 跨分句否定：「我也没在吃/我最近不吃/我也没服用」不是患者续用
_CONTINUATION_NEGATED_RE = re.compile(
    r"(?:没|没有|未|不再|没再|别|不)\s*"
    r"(?:敢|想|愿|愿意|能|会|要)?\s*(?:在|再|继续)?\s*"
    r"(?:吃|服用|服|用|过敏)"
)
_CONTINUATION_SAME_RE = re.compile(
    # 「我也一样」单独成句/后接服药才是同药续用；
    # 「我也一样头晕」是症状修饰（第一百三十三轮 [11]）
    r"我(?:也|跟他|跟她|跟他们|和他|和她|和他们)?一样"
    r"(?=\s*(?:[，。；;?？!！]|$|在\s*(?:吃|服)|吃|服用))"
    r"|我也是(?:[，。；;?？]|$)"
)
_PRONOUN_OBJECTS = (
    "这个药", "这种药", "那个药", "那种药", "一样的药",
    "同一种药", "同样的药", "相同的药", "同一种", "同样的", "相同的",
    "这个", "那个", "它",
)


def continuation_object_matches(obj: str, clause: str) -> bool:
    """续用宾语是否指向前一分句中的同一药物/过敏原。"""
    obj = str(obj or "").strip(" 　")
    # 「我也在吃了/我也在吃药」：剥离助词与数量词后无宾语或只剩
    # 泛指名词，都是对前药的指代
    obj = re.sub(r"(?:了|啦|着|过|呢|啊|呀|吧|的)+$", "", obj)
    # 第190轮 [8]：「吃上了/用上了/吃起来了」的趋向补语不是宾语
    # （「我也吃上药了」的「上药」剥成泛指「药」）
    obj = re.sub(r"^(?:上|起来|下去|起)(?=药|药物|$)", "", obj)
    obj = re.sub(r"^[一两二三四五六七八九十几半]+[片粒袋包支瓶]", "", obj)
    obj = obj.strip(" 　")
    if (
        not obj
        or obj in ("药", "药物", "这种", "那种", "这些", "那些")
        # 英文代词宾语（I also take it/them/the same）同样指向前药
        # （第一百三十二轮 [2]）
        or obj.lower() in (
            "it", "them", "this", "that", "the same", "same", "one",
        )
        or any(word in obj for word in _PRONOUN_OBJECTS)
    ):
        return True
    lowered_clause = str(clause or "").lower()
    if obj.lower() in lowered_clause:
        return True
    tokens = {
        token
        for token in (obj[i:i + 2] for i in range(len(obj) - 1))
        if len(token) == 2
    }
    if not tokens:
        return False
    hits = sum(1 for token in tokens if token in lowered_clause)
    # 二元组容易碰撞（aspirin 的 ri/in 命中 warfarin）：要求
    # 至少两个且覆盖率过半才算同一药物（第一百四十轮 [9]）
    return hits >= 2 and hits * 2 >= len(tokens)


def continuation_same_as_clause(follow: str, clause: str) -> bool:
    """续用分句是否描述患者本人的同一药物/过敏原。"""
    if _CONTINUATION_NEGATED_RE.search(follow):
        return False
    # 「我妈也吃/我岳母也在吃/我家孩子也吃」：家属做主语，
    # 不是患者本人的续用。复用 _FAMILY_HISTORY_MARKERS，避免漏称谓
    if _PATIENT_FAMILY_SUBJECT_RE.match(follow):
        return False
    if _CONTINUATION_SAME_RE.search(follow):
        return True
    for pattern in (
        _CONTINUATION_USE_RE, _CONTINUATION_ALLERGY_RE,
        _CONTINUATION_USE_EN_RE,
    ):
        match = pattern.search(follow)
        if match:
            obj = next(
                (group for group in match.groups() if group is not None),
                None,
            )
            if continuation_object_matches(obj, clause):
                return True
    return False


def _patient_continuation_ahead(
    clauses: list, index: int, clause: str
) -> bool:
    """家属分句之后 1-2 句是否为患者本人的同一药物续用/过敏。"""
    for follow in clauses[index + 1:index + 3]:
        follow = str(follow or "").strip()
        if not follow:
            continue
        if continuation_same_as_clause(follow, clause):
            return True
    return False


#: 家族史/他人病史不能当作患者本人的当前状态
_FAMILY_HISTORY_MARKERS = (
    "父亲", "母亲", "父母", "家人", "家族", "爷爷", "奶奶", "外公", "外婆",
    "丈夫", "妻子", "配偶", "哥哥", "姐姐", "弟弟", "妹妹", "儿子", "女儿",
    # 口语称谓：家人服药不能算患者本人抗凝
    "爸爸", "妈妈", "爸", "妈", "老公", "老婆", "爱人", "老伴",
    "岳父", "岳母", "公公", "婆婆", "女婿", "儿媳", "姥姥", "姥爷",
    "闺女",
    # 裸家属称谓与 triage 用药口径保持一致（第一百一十五轮 [12]）：
    # 家属的药不能算患者本人抗凝/免疫抑制
    "媳妇", "媳妇儿", "丈母娘", "老丈人", "岳丈", "公婆",
    "孙子", "孙女", "外孙", "外孙女", "我对象", "男朋友", "女朋友",
    "嫂子", "弟妹", "姐夫", "妹夫", "亲家", "侄子", "侄女",
    "外甥", "外甥女", "老爷子", "老太太",
    # 长幼/姻亲/表堂/继亲称谓（第一百四十四轮 [11]）
    "大哥", "大姐", "小弟", "小妹", "大嫂", "大伯", "伯父",
    "姑父", "姨夫", "表哥", "表姐", "堂哥", "堂弟", "大姨",
    "小姨", "婶婶", "继父", "继母",
    "表弟", "表妹", "堂姐", "堂妹", "表嫂", "堂嫂",
    "孩子", "小孩", "娃", "大宝", "二宝", "爹", "娘",
    "叔叔", "阿姨", "舅舅", "姑姑",
    "家里老人", "家中老人", "家里长辈",
    # 主语位置的家属表述（成人档案下不把家属用药算到患者头上）
    "家里人", "我家孩子", "我家宝宝", "我家娃", "我家老人",
    "我孩子", "我宝宝", "我娃",
)

#: 「我爸也吃/我岳母也在吃/我家孩子也吃」——家属做主语
_FAMILY_SUBJECT_NAMES = "|".join(
    re.escape(marker)
    for marker in sorted(_FAMILY_HISTORY_MARKERS, key=len, reverse=True)
)
_PATIENT_FAMILY_SUBJECT_RE = re.compile(
    r"我(?:的)?(?:"
    r"家(?:里)?(?:的)?(?:人|孩子|宝宝|娃|老人|"
    + _FAMILY_SUBJECT_NAMES
    + r")|"
    + _FAMILY_SUBJECT_NAMES
    + r")"
)

#: 枚举否定末项的亲属/患者主语（由亲属称谓表统一生成，长词优先）：
#: 「无发热、外婆说胸口疼」「无发热、我女儿抽搐」
#: （第一百五十五轮 [2][5]）
_ENUM_SUBJECT_STRIP_RE = re.compile(
    r"^(?:(?:我(?:的)?)?(?:"
    + _FAMILY_SUBJECT_NAMES
    + r")|(?:我|本人|患者|病人|患儿|宝宝|孩子|小孩|娃|老人|"
    r"老爷子|老太太|他|她))\s*"
)


def _hemorrhage_diagnosis_science(text: str) -> bool:
    """出血性病名 + 问句且无患者语境时按科普处理。

    「脑出血是什么病/是怎么引起的/有哪些症状」是定义问句；
    「我爸脑出血了」「最近头痛，脑出血怎么办」有患者/病程语境，
    仍按真实主诉保留（第一百五十四轮 [8]、第一百五十五轮 [12]）。
    """
    source = str(text or "")
    if not _HEMORRHAGE_DIAGNOSIS_NAME_RE.search(source):
        return False
    if _has_head_trauma(source):
        # 头皮外伤描述（脑袋/脑门/后脑勺出血）是患者语境，
        # 不是颅内病名科普（第一百五十六轮 [2]）
        return False
    if _has_patient_subject(source):
        return False
    if any(marker in source for marker in _FAMILY_HISTORY_MARKERS):
        return False
    if _COURSE_MARKER_RE.search(source) is not None:
        return False
    if any(marker in source for marker in _COURSE_MARKERS):
        # 词级病程线索（刚刚/一直/反复…）同样是患者语境
        # （第一百五十六轮 [1]）
        return False
    if any(cue in source for cue in _DEFINITION_ACUTE_CUES):
        # 急性修饰（突发/剧烈/大量…）不是病名科普
        # （第一百五十六轮 [1]）
        return False
    if re.search(r"(?:术后|手术后|以后|之后)", source) is not None:
        # 术后/病程先后表述同样是患者语境
        # （第一百五十六轮 [1]）
        return False
    if re.search(r"(?:了|啦)\s*$", source) is not None:
        return False
    return True

#: 已经结束、停用、否认或仅为过敏的病史/用药不属于当前高危状态
_CONTEXT_INACTIVE_MARKERS = (
    "已结束", "结束后", "已停", "停用", "停药", "停了", "停的", "已完成",
    # 停服/停止服用与停用同义，远期停药同样退出当前用药状态
    # （第一百零三轮 [5]）
    "停服", "停止服用",
    "不再", "未使用", "没有使用", "未服用", "没有服用", "未吃", "没有吃",
    "没吃", "不吃", "不吃了", "不再吃", "不用吃", "无需吃", "没再吃", "停掉", "停掉了",
    "否认", "未曾", "从未", "过敏史", "过敏原", "过敏反应",
)

#: 「不吃辛辣/不吃菠菜」是饮食限制，不影响同分句药名的在用状态
_DIET_RESTRICTION_RE = re.compile(
    r"不吃(?:辛辣|辣|海鲜|菠菜|柚子|葡萄柚|生冷|油腻|刺激性?|"
    r"高[钾磷]|含[钾磷]|酒|咖啡|浓茶|牛奶|绿叶菜|豆制品|动物内脏)"
)

#: 双重否定表示仍在用药：「不得不吃华法林/不能不吃华法林」
_TRIAGE_DOUBLE_NEGATION = re.compile(
    r"(?:不得不|不能不|没法不|无法不|忍不住|不是不|并非不|"
    r"(?:不是|并非|并不是)(?:没|没有|未))"
    r"(?:再|继续)?(?:吃|服用|服|用|口服|注射|打|喝|饮)?"
)
#: 「药还没吃完/没有吃完」只是说明剩余药量：仍在用药
_FINISHED_DOSE_RE = re.compile(
    r"(?:还|仍|尚未|没有|没|未)?\s*没(?:有)?\s*吃(?:完|够|满)|"
    r"没(?:有)?\s*(?:服用|服)完"
)
#: 单次漏服（今天没吃/漏服了一次/N 天没吃）仍处于用药/抗凝状态
_DOSE_MISSED_PATTERN = re.compile(
    r"(?:今天|今早|今晨|早上|中午|晚上|今晚|昨天|昨晚|昨夜|"
    r"大前天|大前晚|(?<!大)前天|(?<!大)前晚|刚才|这次|这一顿|这顿|"
    # 「周一起就没吃」：星期语序与英文 since Monday 同口径
    # （第一百六十九轮 [4]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"[0-9一二两三四五六七八九十]+(?:天|日)来?|几天|数天|两三天|"
    r"[0-9一二两三四五六七八九十]+周来?|几周)"
    r"[^，。；,.!?！？\n]{0,8}"
    r"(?:没吃|未吃|没有吃|没服用|未服用|没有服用|没服|未服|没有服|"
    r"没口服|漏服用?|忘(?:记)?服用?|少吃)"
)
#: 宾语前置的近期漏服（没吃华法林三天了/未服用华法林两周）：时长
#: 落在否定动词之后，仍是「仍在用药、抗凝状态成立」（第九十四轮 [7]）。
#: 中间片段是漏服宾语，用于核对漏的到底是不是本行药（第九十五轮 [16]）
_DOSE_MISSED_OBJECT_FIRST_RE = re.compile(
    r"(?:没吃|未吃|没有吃|没服用|未服用|没有服用|没服|未服|没有服|"
    r"没口服|漏服用?|忘(?:记)?服用?)"
    r"([^，。；,.!?！？\n]{0,12}?)"
    # 时长也可能落在下一分句（华法林没有吃，已经三天了；
    # 活动文本用「；」连接分句）（第一百六十轮 [3]）
    r"(?:[，,；;]\s*(?:已经|已|有|都|差不多|大概|大约)?\s*)?"
    r"[0-9一二两三四五六七八九十]+(?:天|日|周)"
)
#: 漏服时长落在下一分句（华法林没有吃，已经三天了）：
#: 纯时长分句或近期停药时长分句（已经停了三天了/三天没吃了）
#: （第一百六十轮 [3]、第一百六十一轮 [4]）
_DOSE_GAP_CLAUSE_RE = re.compile(
    r"^(?:已经|已|有|都|差不多|大概|大约)?\s*"
    r"(?:(?:停了|停用|停服|停药|不吃了|没吃了|不再吃)\s*)?"
    r"(?:[0-9一二两三四五六七八九十半几]+|好几)\s*多?\s*"
    r"(?:天|日|周)(?:了|多)?\s*$"
    r"|^(?:已经|已|有)?\s*"
    r"(?:[0-9一二两三四五六七八九十半几]+|好几)\s*多?\s*"
    r"(?:天|日|周)\s*(?:没吃|没服用|未服用|没吃药|没服药)(?:了)?\s*$"
)


def _continued_after_long_stop(clause: str) -> str:
    """远期停药同句里换用/继续服用其它抗凝或免疫抑制药的片段。

    「半年前停华法林后服用利伐沙班」：只有被停的药该退出在用
    状态，同句的利伐沙班仍在服用（第一百六十二轮 [1]）。
    """
    match = re.search(
        r"(?:后|之后|然后|现在|目前|已改为?|改|换)"
        r"[^，。；;,.!?！？\n]{0,8}?"
        # 改服/换服/换为 与 medication_safety 的换药动词同口径
        # （第一百六十三轮 [2]）
        r"(?:开始服用|改服|换服|换为|服用|口服|吃了?|用上了?|使用|吃上)"
        r"[^，。；;,.!?！？\n]{0,10}",
        clause,
    )
    if match is None:
        return ""
    fragment = match.group(0)
    if any(
        term in fragment
        for term in (*ANTICOAGULANT_TERMS, *IMMUNOSUPPRESSION_TERMS)
    ):
        return fragment
    return ""


#: 续用之后再次停药：「吃了三个月就停了」「三个月后就停了」
#: （第一百六十三轮 [11]）；连接词补 后/以后，第二分支不再整窗
#: 锚定（按分句检索），纯停药分句（后来就停了）同样命中
#: （第一百六十四轮 [13]）；「不吃饭/不吃菜」不是停药
#: （第一百六十五轮 [7]）
_NEW_DRUG_STOPPED_AFTER_RE = re.compile(
    r"(?:吃|服用|吃药|服|用|使用)(?:了|过)?"
    r"[^，。；;,.!?！？\n]{0,10}?"
    r"(?:就|便|也|都|后来|之后|然后|随即|以后|后)\s*"
    r"(?:停(?:了|药|用|服|掉)|不吃(?!饭|菜|东西|主食|零食)(?:了)?|"
    r"没再吃|不再吃|没吃了)"
    r"|(?:已经|已)?\s*(?:吃了?|服用了?|用了?)?"
    r"[0-9一二两三四五六七八九十半几]+\s*(?:个)?(?:月|年|周|天)"
    r"[^，。；;,.!?！？\n]{0,4}?"
    r"(?:就|也|便|都|后来|之后|然后|以后|后)\s*"
    r"(?:停(?:了|药|用|服|掉)|不吃(?!饭|菜|东西|主食|零食)(?:了)?|"
    r"没再吃)"
    r"|(?:后来|之后|然后)\s*(?:就|也|便|都)?\s*"
    r"(?:停(?:了|药|用|服|掉)|不吃(?!饭|菜|东西|主食|零食)(?:了)?)"
)


#: 前置宾语判断时排除的「远期停药的被停药」：间隔里有停药动词时，
#: 前置药名不属于本次停药
_STOP_VERB_HINT_RE = re.compile(
    r"(?:停用|停药|停了|停的|停掉|停服|停止服用)"
)
#: 时间/语气词宾语形态：「停了一个月了」「一段时间」不是点名他药
_STOP_OBJECT_TIME_RE = re.compile(
    r"^(?:半|几|好|数|多|[0-9一二两三四五六七八九十百]+)?\s*(?:个)?"
    r"(?:月|年|周|星期|礼拜|天|日)(?:半|多|了|左右)?$"
    r"|^(?:一段时间|了一段时间|好久|很久|一会儿|一阵子)(?:了)?$"
)


def _stop_after_use_names_other_drug(
    part: str, match: "re.Match[str]", fragment: str
) -> bool:
    """「吃了三个月就停了X」的停药宾语是否点名了别的药。

    被停宾语是续用片段药名之外的已知药物（后置或前置语序）或
    未识别的非时间宾语时，停的不是片段里的药，片段不能因此被判
    为已停（第一百六十四轮 [6]、第一百六十五轮 [7]，宁可不认领）。
    """
    fragment_text = str(fragment or "")
    text = str(part or "")
    before = text[max(0, match.start() - 10): match.start()]
    after = text[match.end(): match.end() + 12]
    for term in _OTHER_STOP_DRUG_TAILS:
        if term in fragment_text:
            continue
        if term in after:
            return True
        # 宾语前置（阿司匹林吃了三个月就停了）：前置词不含停药动词
        # 时才把药名算作本次停药宾语——「半年前停华法林后吃…」的
        # 华法林是被停的他药，与本次停药无关
        if term in before and _STOP_VERB_HINT_RE.search(before) is None:
            return True
    # 未识别的非空宾语默认按他药（宁可不认领）
    obj_match = re.match(
        r"^\s*(?:了|啦|的|啊|呀|吧|呢)*\s*([一-龥]{2,8})",
        after,
    )
    if obj_match is not None:
        obj = obj_match.group(1)
        if (
            obj not in fragment_text
            and _STOP_OBJECT_TIME_RE.match(obj) is None
            and obj not in (
                "这个", "这种", "那个", "那种", "这个药", "那种药",
            )
        ):
            return True
    return False


def _continued_fragment_stopped(
    fragment: str, clauses: List[str], index: int
) -> bool:
    """换药续用片段随后又被停用。

    第一百六十二轮 [1] 只保留远期停药同句的续用片段；新药在同
    分句或紧跟分句里再次停药（吃了三个月就停了/三个月后就停药/
    后来就停了）时，片段不能把已停药物当成当前用药
    （第一百六十三轮 [11]、第一百六十四轮 [6][13]）。按分句
    逐段检索，停药宾语明确是别的药时不算。
    """
    parts = [str(fragment or "")]
    parts.extend(
        str(clause or "").strip()
        for clause in clauses[index + 1:index + 3]
        if str(clause or "").strip()
    )
    for part in parts:
        for match in _NEW_DRUG_STOPPED_AFTER_RE.finditer(part):
            if _stop_after_use_names_other_drug(
                part, match, fragment
            ):
                continue
            return True
    return False


def _dose_missed_object_first(text: str) -> str:
    """漏服动词之后的宾语片段（没吃华法林三天了→华法林）。"""
    match = _DOSE_MISSED_OBJECT_FIRST_RE.search(str(text or ""))
    if match is None:
        return ""
    return (match.group(1) or "").strip()


def _dose_missed_object_before(text: str) -> str:
    """漏服动词之前的主体（阿司匹林没吃三天了→阿司匹林）。"""
    text = str(text or "")
    for match in _DOSE_MISSED_OBJECT_FIRST_RE.finditer(text):
        last = re.split(r"[，。；、但而]", text[: match.start()])[-1]
        last = re.sub(
            r"(?:已经|已|都|快|近|将近|有|已有)?\s*"
            r"(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:多)?"
            r"(?:天|日|周|个月|月|年))(?:了|多)?$",
            "",
            last,
        ).strip()
        last = re.sub(r"(?:了|啦|啊|呀)$", "", last).strip()
        candidate = re.search(
            r"([一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})$", last
        )
        if candidate is None:
            continue
        obj = re.sub(
            r"^(?:也|都|还|仍|和|及|与|但|而)+", "",
            candidate.group(1),
        ).strip()
        if len(obj) >= 2:
            return obj
    return ""


def _missed_dose_names_high_risk_drug(text: str) -> bool:
    """宾语前置漏服点名的是否抗凝/免疫抑制等高风险药。"""
    obj = (
        _dose_missed_object_first(text)
        or _dose_missed_object_before(text)
    )
    if not obj:
        return True
    return (
        any(term in obj for term in ANTICOAGULANT_TERMS)
        or any(term in obj for term in IMMUNOSUPPRESSION_TERMS)
    )


def _missed_dose_names_term(text: str, term: str) -> bool:
    """宾语前置漏服的对象是否就是 term 这个药。"""
    obj = (
        _dose_missed_object_first(text)
        or _dose_missed_object_before(text)
    )
    if not obj or not term:
        return False
    return term in obj or obj in term

#: 时间前置漏服、宾語在动词之后（今天没吃华法林）
_DOSE_MISSED_TIME_OBJ_AFTER_RE = re.compile(
    r"(?P<time>今天|今早|今晨|早上|中午|晚上|今晚|昨天|昨晚|昨夜|"
    r"前天|前晚|刚才|这次|这一顿|这顿|"
    r"[0-9一二两三四五六七八九十]+天来?|"
    r"[0-9一二两三四五六七八九十]+周来?|几天|数天|两三天|几周)"
    r"[^，。；,.!?！？\n]{0,8}?"
    r"(?P<verb>没吃|未吃|没有吃|没服用|未服用|没有服用|没服|未服|漏服用?)"
    r"\s*(?P<obj>[一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})"
)
#: 时间前置漏服、宾語在时间词之前（华法林今天没吃）
_DOSE_MISSED_TIME_OBJ_BEFORE_RE = re.compile(
    r"(?P<obj>[一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})\s*(?:也|都|还|仍)?\s*"
    r"(?P<time>今天|今早|今晨|早上|中午|晚上|今晚|昨天|昨晚|昨夜|"
    r"前天|前晚|刚才|"
    r"[0-9一二两三四五六七八九十]+天来?|"
    r"[0-9一二两三四五六七八九十]+周来?)"
    r"[^，。；,.!?！？\n]{0,4}?"
    r"(?P<verb>没吃|未吃|没有吃|没服用|未服用|没有服用|漏服用?)"
)


#: 漏服宾语的首尾语气/连接词：宾语两侧的词不是药名
_DOSE_OBJ_EDGE_RE = re.compile(r"^[了啦啊呀但而和及与或的着\s]+|[了啦啊呀但而和及与或的着\s]+$")
#: 纯代词/副词宾语（「我已经」「都」）：整项只是主语或助词
#: 而不是药名。不能做裸子串过滤：他汀/他克莫司/他达拉非等药名
#: 本身含「他」（第九十九轮 [2][5]）
_DOSE_OBJ_PURE_STOP_RE = re.compile(
    r"^(?:(?:我们|我|你|他|她|本人|已经|已|还|也|都|仍|刚|才|就|又|再)"
    r"\s*)+$"
)


def _clean_missed_dose_obj(raw: str) -> str:
    items = _missed_dose_obj_items(raw)
    return items[0] if items else ""


def _missed_dose_obj_items(raw: str) -> list:
    """漏服宾语的药名项：转折词取末项，并列词逐项拆分。

    「停用两年了但利伐沙班」→[利伐沙班]；「华法林和二甲双胍」
    →[华法林, 二甲双胍]（第九十八轮 [5]）。
    """
    raw = str(raw or "").strip()
    if any(word in raw for word in ("但", "而")):
        raw = re.split(r"[但而]", raw)[-1]
    items = []
    for piece in re.split(r"[和及与或]", raw):
        obj = _DOSE_OBJ_EDGE_RE.sub("", piece.strip())
        if len(obj) < 2:
            continue
        if _DOSE_OBJ_PURE_STOP_RE.match(obj):
            continue
        if any(
            word in obj
            for word in (
                "停用", "停药", "停了", "停的", "没吃", "未吃", "漏服",
            )
        ):
            continue
        items.append(obj)
    return items


#: 时间词在主语之前的漏服（今天华法林没吃）
_DOSE_MISSED_TIME_LEAD_RE = re.compile(
    r"(?P<time>今天|今早|今晨|早上|中午|晚上|今晚|昨天|昨晚|昨夜|"
    r"前天|前晚|刚才|"
    r"[0-9一二两三四五六七八九十]+天来?|"
    r"[0-9一二两三四五六七八九十]+周来?)"
    r"\s*(?P<obj>[一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})\s*"
    r"(?:也|都|还|仍)?\s*"
    r"(?P<verb>没吃|未吃|没有吃|没服用|未服用|没有服用|漏服用?)"
)


#: 纯时间词宾语：「今天早上/昨天晚上」被拆分出的「今天」不是药名，
#: 也不是低风险药，不能据此把整句按低风险漏服丢弃（第九十九轮 [6]）
_MISSED_DOSE_TIME_TOKEN_RE = re.compile(
    r"^(?:今天|今早|今晨|今日|昨天|昨晚|昨夜|前天|前晚|刚才|刚刚|"
    r"现在|最近|这几天|这两天|那天|这天|早上|上午|中午|下午|晚上|"
    r"今晚|晚|早|这次|这一顿|这顿|"
    r"[0-9一二两三四五六七八九十]+天来?|几天|数天|两三天|"
    r"[0-9一二两三四五六七八九十]+周来?|几周)$"
)


def _missed_dose_time_first_fragment(text: str) -> str:
    """时间前置漏服的高风险药片段（华法林今天没吃→华法林今天没吃）。

    宾语在时间词之前的形态优先（「二甲双胍今天没吃」指向二甲双胍）；
    该形态指向非高风险药时整句不保留，避免把句尾他药误绑给漏服。
    """
    text = str(text or "")

    def high_risk(obj: str) -> bool:
        return any(
            term in obj for term in ANTICOAGULANT_TERMS
        ) or any(term in obj for term in IMMUNOSUPPRESSION_TERMS)

    for match in _DOSE_MISSED_TIME_OBJ_BEFORE_RE.finditer(text):
        items = _missed_dose_obj_items(match.group("obj"))
        if not items:
            continue
        for obj in items:
            if high_risk(obj):
                return f"{obj}{match.group('time')}{match.group('verb')}"
        if all(_MISSED_DOSE_TIME_TOKEN_RE.match(obj) for obj in items):
            # 宾语只是时间词拆分（「今天早上」→今天+早上）：继续
            # 尝试宾语在动词后的形态，不能整句丢弃（第九十九轮 [6]）
            continue
        # 宾语在时间词之前且全是非高风险药：不保留本句，
        # 避免把句尾他药误绑给漏服（第九十八轮 [5]）
        return ""
    for match in _DOSE_MISSED_TIME_OBJ_AFTER_RE.finditer(text):
        items = _missed_dose_obj_items(match.group("obj"))
        if not items:
            continue
        for obj in items:
            if high_risk(obj):
                return f"{obj}{match.group('time')}{match.group('verb')}"
        return ""
    for match in _DOSE_MISSED_TIME_LEAD_RE.finditer(text):
        items = _missed_dose_obj_items(match.group("obj"))
        for obj in items:
            if high_risk(obj):
                return f"{obj}{match.group('time')}{match.group('verb')}"
    return ""


def _missed_dose_high_risk_fragment(text: str) -> str:
    """同分句有远期停药时，只保留漏服高风险药的片段。

    「甲氨蝶呤停用两年了但华法林没吃三天了」→「华法林没吃三天」：
    漏服对象是高风险药时保留其用药状态，同时剔除同句远期停药的
    他药；漏服对象不是高风险药时返回空串（整句丢弃）。时间前置
    形态（今天没吃华法林/华法林今天没吃）同样按对象归属
    （第九十七轮 [1][7]）。
    """
    text = str(text or "")
    match = _DOSE_MISSED_OBJECT_FIRST_RE.search(text)
    if match is None:
        return _missed_dose_time_first_fragment(text)
    obj = (match.group(1) or "").strip()
    if not obj:
        obj = _dose_missed_object_before(text)
    if not obj:
        return _missed_dose_time_first_fragment(text)
    if not (
        any(term in obj for term in ANTICOAGULANT_TERMS)
        or any(term in obj for term in IMMUNOSUPPRESSION_TERMS)
    ):
        return ""
    tail = text[match.start(): match.end()]
    if obj in tail:
        tail = tail.replace(obj, "", 1)
    return f"{obj}{tail}".strip(" ，,、但而")
#: 未来停药计划（明天就停/下周就不吃了/等这盒吃完就停）：当前仍在用药
_FUTURE_STOP_PATTERN = re.compile(
    r"(?:明天|后天|下周|下个?月|下星期|明年|月底|年底|"
    r"过[0-9一二两三四五六七八九十]+(?:天|周|个月|月|年)|"
    r"[0-9一二两三四五六七八九十]+\s*(?:天|周|个月|月|年)\s*(?:后|以后)|"
    r"等[^，。；]{0,12}(?:就|再))"
    r"[^，。；]{0,6}"
    r"(?:停用|停药|停服|停了|停掉|停止服用|不吃|不再吃|不用吃|不服|"
    r"不喝|不服用|不再服用|不用服用|不再服|不口服|"
    r"不做化疗|不化疗|不再化疗|停止化疗|暂停化疗)"
)
#: 「未停用/不能停药」表示仍在用药，不能按“已停用”过滤
_NEGATED_STOP_PATTERN = re.compile(
    r"(?:未|没|没有|不能|不可|不宜|不让|不应|不要|别|无需|不必|"
    r"并非|不想|不打算|不准备)"
    r"[^，。；]{0,4}(?:停用|停药|停服|停了|停止服用|停过|间断|中断)"
)
#: 「打算/准备停用华法林」「打算不吃华法林」都是意图，当前仍在用药
_STOP_INTENT_PATTERN = re.compile(
    r"(?:想|打算|准备|计划|考虑|要不要|是否)"
    r"[^，。；]{0,6}"
    r"(?:停用|停药|停服|停了|停止服用|不吃|不再吃|不用吃|不服|不喝|"
    r"不服用|不再服用|不用服用|不再服|不口服|"
    r"不做化疗|不化疗|不再化疗|停止化疗|暂停化疗)"
)
#: 「华法林停用可以吗」是询问，不能按已停药处理
_STOP_QUESTION_PATTERN = re.compile(
    r"(?:停用|停药|停服|停了)[^，。；]{0,4}"
    r"(?:可以吗|行吗|好吗|行不行|可以么|是否|吗)"
)
#: 换药/续用线索：同一分句里「停用旧药改用新药」仍是当前用药
_SWITCH_MEDICATION_PATTERN = re.compile(
    # 只保留真正的换药表述；续用词（还在吃/仍在服用…）交由
    # _restart_names_other_medication 归属判定（第九十三轮 [13]）；
    # 改服/换服/换为与 medication_safety 的换药动词同口径
    # （第一百六十三轮 [2]）
    r"(?:改用|换成|改吃|换用|改为|改服|换服|换为|重新吃|又吃上|恢复服用)"
)
#: 近期停药仍有抗凝作用：「停用两天/昨天停药/刚停用」按当前用药处理。
#: 天数 ≤14、周数 ≤2（含一周半），15 天以上/两周半按远期停药处理，
#: 与 medication_safety 的 _LONG_STOP_DAYS_WEEKS 同口径
#: （第一百六十四轮 [7]）
_RECENT_STOP_PATTERN = re.compile(
    r"(?:停用|停药|停了|停掉|停掉了)[^，。；;,.!?！？\n]{0,3}"
    r"(?:今天|昨天|前天|"
    # 前一位不能是数字/中文数字：间隔里的任意字符不能让
    # 「停用15天/停药12周」被拆成 停用1|5天、停药1|2周 绕过上限
    # （第一百六十四轮 [7]）
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:1[0-4]|[1-9]|[一二三四五六七八九]|十[一二三四]?|几)天|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:一|1)\s*(?:个)?\s*(?:周|星期|礼拜)(?:半)?|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半))"
    r"|(?:刚刚?|今天|昨天|前天|前几天|前几周|几周|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:1[0-4]|[1-9]|[一二三四五六七八九]|十[一二三四]?)\s*天前|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:一|1)\s*(?:个)?\s*(?:周|星期|礼拜)前|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)前)"
    r"[^，。；;,.!?！？\n]{0,4}(?:已|刚|才)?\s*"
    r"(?:停用|停药|停了|停掉|停掉了|停服|停止服用)"
)
#: 近期「开始不吃…了」同样是近期停药（停药 1–2 天内 INR 仍偏高）：
#: 「昨天开始不吃华法林了」不能整句丢弃。裸「不吃了」仍按已停处理
_RECENT_NO_EAT_PATTERN = re.compile(
    r"(?:今天|昨天|前天|刚才|刚刚|今早|昨晚|凌晨|前几天|"
    # 「周一起就不吃了」同样按近期停药（第一百六十九轮 [4]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"最近|近来|近期|"
    # 前置时长同样只认 ≤14 天/≤2 周（第一百六十四轮 [7]）
    r"(?:1[0-4]|[1-9]|[一二三四五六七八九]|十[一二三四]?)\s*天前|"
    r"(?:一|1)\s*个?\s*周前|(?:2|两|二)\s*个?\s*周前|"
    r"(?:1[0-4]|[1-9]|[一二三四五六七八九]|十[一二三四]?)\s*天)"
    r"[^，。；;,.!?！？\n]{0,6}?(?:开始|就|才|已经?)?\s*"
    r"(?:不吃|不吃了|不再吃|不再服用)"
    # 后置时长：华法林不吃了三天了（第一百二十八轮 [2]）；
    # 天/日只认 ≤14 天（含两三天/三四天范围）、周只认 ≤2 周
    # （含一周半/半周），更久按远期停药（第一百二十九/一百三十轮）
    r"|(?:不吃|不吃了|不再吃|不再服用)(?:了)?\s*"
    # 口语副词不能打断近期停药判定：不吃了才两天/刚两天/不到两天
    # （第一百五十七轮 [1]）
    r"(?:(?:才|刚刚?|只|仅|不到|将近|快|就)\s*)*"
    r"(?:1[0-4]|[1-9]|[一二两三四五六七八九十]|十[一二三四]?|"
    r"[一二两三四五六七八九][一二两三四五六七八九]|半|几|好几)"
    r"\s*(?:天|日)(?:了)?"
    r"|(?:不吃|不吃了|不再吃|不再服用)(?:了)?\s*"
    r"(?:(?:才|刚刚?|只|仅|不到|将近|快|就)\s*)*"
    r"(?:(?:1|一)\s*(?:个)?\s*(?:周|星期|礼拜)\s*(?:半)?"
    r"|半\s*(?:个)?\s*(?:周|星期|礼拜)"
    r"|(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半))(?:了)?"
)
#: 剂量片段（3mg/10毫升/每日一次等）：停药片挂在剂量后时归前药
_TRIAGE_DOSE_FRAGMENT_RE = re.compile(
    r"^(?:"
    r"[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?\s*"
    r"(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|mg|毫克|克|g|单位|iu|"
    r"颗|枚|贴|吸)"
    r"(?:\s*/\s*(?:日|天|次))?"
    r"(?:\s*(?:每日|每天|每晚|每早|每周|每次|隔天|隔日|每两天|"
    r"一天|一日)\s*"
    r"(?:[一二两三四五六七八九十0-9]+(?:\.[0-9]+)?|半)\s*"
    r"(?:次|片|粒|颗)?"
    r"|qd|bid|tid|qn)?"
    r"|(?:每日|每天|每晚|每早|每周|每次|隔天|隔日|每两天|"
    r"一天|一日)\s*"
    r"(?:[一二两三四五六七八九十0-9]+(?:\.[0-9]+)?|半)\s*"
    r"(?:次|片|粒|颗)"
    r"|qd|bid|tid|qn"
    r")$",
    re.IGNORECASE,
)
#: 动词在前的停药片（已停用两年/停用三天/已停用），可单独成片
_VERB_FIRST_STOP_TAIL_RE = re.compile(
    r"^(?:已|已经)?(?:停用|停药|停服|停了|"
    r"停的(?!时间|时候|日子|那天|话)|停掉|停掉了|停止了|停止服用|"
    r"停止使用|不吃了|不再吃了)"
    r"\s*(?:已经|已有|已|有)?\s*"
    r"(?:[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*"
    r"(?:多|半|来)?\s*(?:天|日|周|星期|个月|月|年)(?:半|多|来)?|"
    r"大半年|半年(?:\s*多)?|好几年|好久|很久|数月|几个?月|"
    r"一段时间|去年|前年|上个月|上周|最近)?\s*(?:了|啦)?$"
)
#: 明确远期停药（月/年量级）才按已结束处理；裸「停用/停了」保守
#: 视为仍有抗凝作用（停药 1–2 天内 INR 仍可能偏高）
_LONG_STOP_PATTERN = re.compile(
    r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|"
    # 裸「停」：紧跟时长（停三年了）或「停+药名+时长」（停华法林
    # 两年了）（第一百零五轮 [8]）；「停经两个月」是月经史，
    # 「停车/停机/停工」等非药物宾语也不是停药（第九十四轮 [6]）
    r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|航|手|留|靠|放|歇)))"
    # 间隔不能跨越「不到/不足/没到/未满」：停药不到15天/不到两周半
    # 是近期停药（第一百六十五轮 [5]）
    # 「差三天」是不到三天，但「差不多」是约数：后面跟 20 天
    # 以上仍按远期停药（第一百六十九轮 [9]）
    r"(?:(?!不到|不足|没到|未满|不满|没满|差(?!不多))[^，。；;,.!?！？\n]){0,6}"
    r"(?:(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)半个月|[0-9一二两三四五六七八九十几]+(?:个)?(?:月|年)|多月|多年|"
    r"半年|去年|前年|上年|上个月|上月|很久|好久|"
    # 15 天以上/两周半的停药同样已超过近期窗口，按远期停药处理
    # （与 medication_safety._LONG_STOP_DAYS_WEEKS 同口径，
    # 第一百六十四轮 [7]）；「快/将近/接近 15 天」尚未到线，
    # 仍按近期停药（第一百六十六轮 [5][12]）
    r"(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    r"1[5-9]\s*天|"
    # 快/将近/差不多 + 20 天以上同样按远期停药：与中文数词
    # 二十系列同口径，二者不能因数字写法不同结论相反
    # （第一百六十九轮 [9]）
    r"(?:[2-9][0-9]|[1-9][0-9]{2,})\s*天|"
    r"(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)十[五六七八九]\s*天|"
    r"[二三四五六七八九]十[一二三四五六七八九]?\s*天|"
    r"[一二三四五六七八九]百(?:零?[一二三四五六七八九十]+)?\s*天|"
    r"(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    r"(?:2|两|二)\s*个?\s*(?:周|星期|礼拜)半|"
    # 明确的 3 周以上同样是远期停药（12 周≈3 个月）
    # （第一百二十轮 [16]）
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:[3-9三四五六七八九十]|十[一二三四五六七八九]?|"
    r"[1-9][0-9]+)\s*(?:个)?\s*(?:周|星期)(?:半)?"
    r"(?![0-9一二三四五六七八九十]))"
    r"|(?:(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)半个月|[0-9一二两三四五六七八九十几]+(?:个)?(?:月|年)|半年|多年|"
    r"去年|前年|上年|上个月|上月|很久|好久|"
    # 时长前置的 15 天以上/两周半同样是远期停药
    # （第一百六十四轮 [7]）；快/将近 15 天尚未到线
    # （第一百六十六轮 [5][12]）；3 周以上前置时长同样是远期停药
    # （第一百七十六轮 [4]）
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:[3-9三四五六七八九十]|十[一二三四五六七八九]?|"
    r"[1-9][0-9]+)\s*(?:个)?\s*(?:周|星期)(?:半)?"
    r"(?![0-9一二三四五六七八九十])|"
    r"(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    r"1[5-9]\s*天|"
    # 快/将近/差不多 + 20 天以上同样按远期停药：与中文数词
    # 二十系列同口径，二者不能因数字写法不同结论相反
    # （第一百六十九轮 [9]）
    r"(?:[2-9][0-9]|[1-9][0-9]{2,})\s*天|"
    r"(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)十[五六七八九]\s*天|"
    r"[二三四五六七八九]十[一二三四五六七八九]?\s*天|"
    r"[一二三四五六七八九]百(?:零?[一二三四五六七八九十]+)?\s*天|"
    r"(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    r"(?:2|两|二)\s*个?\s*(?:周|星期|礼拜)半)"
    r"\s*(?:前|以来)?[^，。；;,.!?！？\n]{0,8}"
    r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|"
    # 裸「停」在药名后（半年前就停华法林了；把华法林停了）
    # （第一百六十一轮 [7]）
    r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|航|手|留|靠|放|歇)))"
    # 英文停药表述（warfarin was stopped 2 years ago / no longer
    # taking / discontinued ... for years）
    r"|(?:stopped|discontinued|ceased|quit|been\s+off)\s+"
    r"(?:taking\s+|using\s+)?"
    r"[^,.;!?\n]{0,24}?"
    r"(?:(?:[0-9]+|a|one|two|three|four|five|several|many|few)"
    r"\s+(?:years?|months?)"
    r"|last\s+(?:year|month)"
    r"|(?:years?|months?)\s+ago"
    # 天/周量级同样按阈值区分远期与近期（15 天以上/2.5 周以上/
    # 3 周以上）（第一百六十七轮 [5]）
    # almost/nearly 15 days 尚未到线（约 14 天）：仍按近期停药
    # （第一百六十八轮 [3]）
    r"|(?<!almost )(?<!nearly )(?:1[5-9]|[2-9][0-9]|[1-9][0-9]{2,})\s*days?"
    r"|(?:3|three|[4-9]|1[0-9]|[2-9][0-9]|[1-9][0-9]{2,})"
    r"\s*weeks?(?:\s+and\s+a\s+half)?"
    r"|(?:2|two)\s*(?:and\s*a\s*half|\.5)\s*weeks?"
    r"|(?<!almost )(?<!nearly )fifteen\s+days?)"
    r"\s*(?:ago|for)?"
    r"|(?:not\s+(?:on|taking|take|using)"
    r"|no\s+longer\s+(?:taking|take|on|using|use))"
)
#: 英文远期停药分句（warfarin was stopped 2 years ago）与重启线索
_ENGLISH_STOP_RE = re.compile(
    r"\b(?:stopped|discontinued|ceased|quit|"
    r"no\s+longer\s+(?:taking|on)|not\s+(?:on|taking))\b",
    re.IGNORECASE,
)
#: 英文已知抗凝/免疫抑制药名（用于停药/续用的宾语归属判定）
_ENGLISH_KNOWN_DRUG_TERMS = tuple(
    term.lower()
    for term in ANTICOAGULANT_TERMS + IMMUNOSUPPRESSION_TERMS
    if term.isascii()
)
#: 「have been off warfarin for two years」：been off 必须指向已知
#: 药名；「been off work/alcohol」不是停药。限定词（off my warfarin）
#: 同样接受（第九十/九十一轮）
_ENGLISH_BEEN_OFF_RE = re.compile(
    r"\b(?:been|have\s+been|has\s+been|had\s+been)\s+off\s+"
    r"(?:of\s+)?(?:(?:my|his|her|their|the)\s+)?"
    r"([A-Za-z][A-Za-z\-]{2,})\b",
    re.IGNORECASE,
)
#: 药名前置的 been off 语序：「warfarin has been off for two years」
#: （第一百六十四轮 [8]）
_ENGLISH_DRUG_BEEN_OFF_RE = re.compile(
    r"\b([A-Za-z][A-Za-z\-]{2,})\s+"
    r"(?:has|have|had)\s+been\s+off\b",
    re.IGNORECASE,
)


def _english_known_drug(obj: str) -> bool:
    obj = str(obj or "").lower()
    if not obj:
        return False
    return obj in _ENGLISH_KNOWN_DRUG_TERMS or any(
        obj in term for term in _ENGLISH_KNOWN_DRUG_TERMS
    )


def _english_been_off_drug(text: str) -> bool:
    for pattern in (_ENGLISH_BEEN_OFF_RE, _ENGLISH_DRUG_BEEN_OFF_RE):
        for match in pattern.finditer(str(text or "")):
            if _english_known_drug(match.group(1)):
                return True
    return False


#: stopped/discontinued/ceased/quit 的宾语必须是已知药名才算远期
#: 停药：戒酒/戒烟（stopped drinking alcohol）不能抹掉在用药物
#: （第九十一轮 [6]）
_ENGLISH_STOP_ACTIVE_RE = re.compile(
    r"\b(?:stopped|discontinued|ceased|quit)\s+"
    r"(?:(?:drinking|smoking|using|taking|the|my|his|her|their)\s+)*"
    r"([A-Za-z][A-Za-z\-]{2,})\b",
    re.IGNORECASE,
)
_ENGLISH_STOP_PASSIVE_RE = re.compile(
    r"\b([A-Za-z][A-Za-z\-]{2,})\s+"
    # 药名与 stopped 之间可夹剂量：warfarin 3mg stopped（第一百二十八轮 [14]）
    r"(?:[0-9.]+\s*(?:mg|g|mcg|μg|µg|iu|units?|tablets?|pills?)\s+)?"
    r"(?:(?:was|is|are|has\s+been|"
    r"have\s+been|had\s+been|got)\s+)?"
    r"(?:stopped(?!\s+working)|discontinued|ceased|quit)\b",
    re.IGNORECASE,
)
#: 英文当前否认服药：「I am not taking warfarin」「no longer on aspirin」；
#: 与 medication_safety._NEGATED_USE_PREFIX_EN 同口径（第一百四十三轮 [8]）；
#: have/has/had not been taking 与 haven't taken 同样是明确停用
#: （第一百六十四轮 [8]）
_EN_ACTIVE_NEGATION_RE = re.compile(
    r"(?:do(?:es)? not|don't|doesn't|didn't|am not|is not|are not|not)"
    r"\s+(?:currently\s+)?(?:taking|take|using|use)\s*$"
    # no longer take/use 与 taking/on 同口径（第一百四十九轮 [5]）
    r"|no longer\s+(?:taking|take|on|using|use)\s*$"
    r"|not\s+on\s*$"
    r"|(?:have|has|had)(?:\s+not|\s*n't)\s+"
    r"(?:been\s+(?:taking|using)|taken|used)\s*$"
    # 第193轮 [14]：never took/taken/used 与 used to take/use 同样是否认
    # 当前用药（与 medication_safety._NEGATED_USE_PREFIX_EN 同口径）；
    # never 与动词之间只允许无动作副词，避免把 never forget to take 误判
    # 第193轮复核 [R3]：加词边界，避免 Whenever 中的 never 被当成否定
    r"|\b(?:never|not\s+ever)\s+(?:(?:really|actually|even|ever|once)\s+){0,2}"
    r"(?:took|taken|take|taking|used|use|using|been\s+on|had)\s*$"
    r"|\bused\s+to\s+(?:take|taking|use|using)\s*$",
    re.I,
)
#: 第193轮 [14]：英文远期既往用药（took warfarin last year / a year ago）
#: 需配合过去式动词前缀才算既往，与 medication_safety 的英文既往口径一致
_EN_PAST_USE_VERB_PREFIX_RE = re.compile(
    r"\b(?:took|taken|used|was\s+on|were\s+on)\s+"
    r"(?:my\s+|the\s+)?(?:last\s+)?\s*$",
    re.I,
)
_EN_PAST_USE_SUFFIX_RE = re.compile(
    r"^\s*(?:last\s+(?:year|month)|"
    r"(?:(?:a|one|two|three|\d+|a\s+few|few|several)\s+"
    r"(?:years?|months?)|years?|months?)\s+ago)\b",
    re.I,
)
#: 第193轮复核 [R2]：never + 现在时习惯句带条件从句（never take
#: warfarin without food/unless…）预设正在用药，不是否认
#: 第194轮复核 [S3][T2]：与 medication_safety 的 _EN_NEVER_HABIT_PREFIX_RE
#: 对齐（覆盖 not taking / have never taken 等完成体与进行体）
_EN_NEVER_HABIT_PREFIX_RE = re.compile(
    r"\b(?:"
    r"(?:never|not\s+ever|do\s+not|don't|does\s+not|doesn't)\s+"
    r"(?:(?:really|actually)\s+){0,2}"
    r"(?:took|taken|take|taking|used|use|using|been\s+on|had)"
    r"|(?:am\s+not|is\s+not|are\s+not|not)\s+(?:currently\s+)?"
    r"(?:taking|use|using)"
    r"|(?:have|has|had)(?:\s+not|\s*n't)\s+"
    r"(?:been\s+(?:taking|using)|taken|used|been\s+on|had)"
    r")\s*$",
    re.I,
)
#: 第194轮复核 [S3]：与 medication_safety 统一收窄为真正预设服药的条件，
#: when/if/after/except/before 等不豁免
#: 第195轮 [19]：正则直接复用 medication_safety._EN_NEVER_HABIT_CONDITION_RE
#: （见文件顶部 import），两模块不再各维护一份


def _english_current_use_after_past(window: str) -> bool:
    """第193轮复核 [R3][R4]：英文否认/既往后是否明确续用本药。

    只认与本药绑定的续用线索（still take it / still taking <本药> /
    take it now|daily）；裸 daily/every day 与对他药的续用
    （but I still take metformin）不算，避免绕过否认用药守卫。
    """
    text = str(window or "")
    if not text:
        return False
    if _english_still_names_self(text):
        return True
    return re.search(
        r"\b(?:currently|now)\s+(?:taking|using|on)\s+it\b"
        r"|\b(?:take|takes|taking|use|uses|using)\s+it\s+"
        r"(?:now|daily|every\s*day|regularly)\b"
        r"|\bi\s*(?:'m|am)\s+on\s+it\s+now\b",
        text,
        re.I,
    ) is not None
_ENGLISH_NO_LONGER_RE = re.compile(
    r"\b(?:no\s+longer\s+(?:taking|take|on|using|use)"
    r"|not\s+(?:on|taking|take|using))\b",
    re.IGNORECASE,
)
#: 英文否定用药之后的近期时长：≤14 天/≤2 周、today/since yesterday
#: 等仍在抗凝窗口，与中文「停了两天」同口径
#: （第一百六十五轮 [4][6]）
_EN_RECENT_STOP_WINDOW = re.compile(
    r"^[^.;!?\n]{0,30}?(?:"
    r"(?:for\s+)?(?:(?:a\s+)?(?:couple(?:\s+of)?|few|several)\s+days?"
    # 前一位不能是数字：「for 15 days」不能被拆成 1|5 days
    # （第一百六十五轮 [4]）
    # almost/nearly 15 days（约 14 天）同样在近期窗口
    # （第一百六十八轮 [3]）
    r"|(?:almost|nearly)\s+(?:15|fourteen|fifteen)\s+days?"
    r"|(?<![0-9])(?:1[0-4]|[1-9]|one|two|three|four|five|six|seven|"
    r"eight|nine|ten|eleven|twelve|thirteen|fourteen)\s+days?"
    r"|(?:a|one|two|a\s+couple(?:\s+of)?|couple(?:\s+of)?|a\s+few|few|several)\s+weeks?"
    r"|today|tonight|this\s+(?:morning|afternoon|evening)"
    r"|yesterday|last\s+night"
    # last week/weekend/星期几 算近期；last month/year 交给
    # 远期停药（第一百六十六轮 [6][14]、第一百六十七轮 [4]）
    r"|since\s+(?:yesterday|last\s+(?:week|weekend|night|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|"
    r"monday|tuesday|wednesday|"
    r"thursday|friday|saturday|sunday)))",
    re.IGNORECASE,
)


def _english_stop_names_drug(text: str) -> bool:
    text = str(text or "")
    for pattern in (
        _ENGLISH_STOP_ACTIVE_RE, _ENGLISH_STOP_PASSIVE_RE,
    ):
        for match in pattern.finditer(text):
            if _english_known_drug(match.group(1)):
                return True
    return False
_ENGLISH_RESTART_RE = re.compile(
    r"\b(?:restarted|restarting|started\s+again|back\s+on|"
    r"resumed|currently\s+taking|"
    r"(?:take|taking|started|using)\s+it\s+again|on\s+it\s+again|"
    # now I am using it again / currently using：进行式续用
    # （第一百零二轮 [13]）
    r"now\s+(?:i\s*(?:'m|am)\s+)?(?:using|taking)\b|"
    r"currently\s+using|"
    # kept/continued/continue (to) take/use it：代词宾语续用
    # （第九十四轮 [2]）
    r"(?:kept|keeps?|kept\s+on|continued|continues?|continuing|"
    r"have\s+continued|has\s+continued|have\s+kept|has\s+kept)\s+"
    r"(?:on\s+)?(?:taking|to\s+take|using|to\s+use)?\s*"
    r"(?:it|the\s+same|this)\b"
    # I am taking it now / now I take it daily / started taking it
    # last month：代词宾语的一般现在时/进行式续用
    # （第一百一十六轮 [7][15]）
    r"|i\s*(?:'m|am)\s+(?:taking|using)\s+it\s+now"
    r"|now\s+(?:i\s+)?(?:take|use)\s+it\b"
    r"|started\s+(?:taking|using)\s+it\s+"
    r"(?:last|this|in|at|on|since|yesterday|today)"
    # I take it now / I have been taking it since last year
    # （第一百一十七轮 [13]）
    r"|i\s+(?:take|use)\s+it\s+(?:now|daily|every\s+day)"
    r"|i\s*(?:'m|am)\s+on\s+it\s+now"
    r"|(?:i\s+)?(?:'ve|have)\s+been\s+(?:taking|using)\s+it)\b",
    re.IGNORECASE,
)
#: 英文停药必须有明确时长才算远期停药（not on/not taking 裸分支不算）
_ENGLISH_STOP_DURATION_RE = re.compile(
    r"\b(?:[0-9]+|a|one|two|three|several)\s+(?:years?|months?)\b"
    r"|\blast\s+(?:year|month)\b"
    r"|\b(?:years?|months?)\s+ago\b"
    # 天/周阈值：15 天以上、两周半以上、3 周以上为远期停药
    # （第一百六十七轮 [5]）
    r"|(?<!almost )(?<!nearly )\b(?:1[5-9]|[2-9][0-9]|[1-9][0-9]{2,})\s*days?\b"
    r"|\b(?:3|three|[4-9])\s+weeks?\b"
    r"|\b(?:2|two)\s+(?:and\s+a\s*half|\.5)\s*weeks?\b",
    re.IGNORECASE,
)
#: 「除本药外没吃别的」：不是停用本药。裸 daily/every day 可能
#: 描述别的药或运动，不能取消远期停药（第八十八轮）
_ENGLISH_STOP_CONTINUATION_RE = re.compile(
    r"\b(?:besides|other\s+than|except|anything\s+else)\b",
    re.IGNORECASE,
)
#: 「still taking/on X」：代词宾语直接算续用；具名宾语必须在本
#: 分句前文出现过（warfarin was stopped … still taking warfarin），
#: 换用其它药（amlodipine/aspirin/methotrexate/泼尼松）不能复活
#: 本药（第九十轮 [3][17]）
_ENGLISH_STILL_RE = re.compile(
    r"\bstill\s+(?:take|taking|use|using|on)\s+"
    r"(?:(it|the\s+same|this)\b|"
    r"(?:(?:my|his|her|their|the)\s+)?([A-Za-z][A-Za-z\-]{2,})\b)",
    re.IGNORECASE,
)


def _english_still_names_self(text: str) -> bool:
    """「still taking/on X」的宾语是否指回本分句正在讨论的药。"""
    text = str(text or "")
    for match in _ENGLISH_STILL_RE.finditer(text):
        if (match.group(1) or "").strip():
            return True
        obj = (match.group(2) or "").strip()
        if not obj:
            continue
        earlier = text[: match.start()].lower()
        if re.search(
            rf"(?<![a-z]){re.escape(obj.lower())}(?![a-z])",
            earlier,
        ):
            return True
    return False


#: 「…and I take warfarin / I am on warfarin」：同一药名复述=续用
#: （第九十一轮 [7]）
_ENGLISH_RESUME_OBJ_RE = re.compile(
    r"\b(?:take|taking|use|using|am\s+on)\s+"
    r"(?:(?:my|the|his|her|their)\s+)?([A-Za-z][A-Za-z\-]{2,})\b",
    re.IGNORECASE,
)


def _english_resumes_named_drug(text: str) -> bool:
    """无 still 的同药复述（…and I take warfarin）是否指回前文的药。"""
    text = str(text or "")
    for match in _ENGLISH_RESUME_OBJ_RE.finditer(text):
        obj = (match.group(1) or "").strip().lower()
        if not _english_known_drug(obj):
            continue
        earlier = text[: match.start()].lower()
        if re.search(
            rf"(?<![a-z]){re.escape(obj)}(?![a-z])", earlier
        ):
            return True
    return False


def _english_stop_continuation(text: str) -> bool:
    text = str(text or "")
    return (
        bool(_ENGLISH_STOP_CONTINUATION_RE.search(text))
        or _english_still_names_self(text)
        or _english_resumes_named_drug(text)
    )


def _english_still_known_drug_fragment(text: str) -> str:
    """提取停药分句里「still taking/on <已知药名>」的药名片段。

    远期停药短语只否定被停的药；同分句点名另一种仍在服用的抗凝/
    免疫抑制药时，该药必须进入当前用药文本（第九十一轮 [1][2]）。
    """
    text = str(text or "")
    parts = []
    for match in _ENGLISH_STILL_RE.finditer(text):
        if (match.group(1) or "").strip():
            continue
        obj = (match.group(2) or "").strip()
        if _english_known_drug(obj):
            parts.append(f"still taking {obj}")
    return "；".join(parts)
#: 英文否定停药（has not been stopped / never discontinued）
_ENGLISH_NEGATED_STOP_RE = re.compile(
    r"\b(?:not|never|n't)\s+(?:been\s+|have\s+|has\s+|had\s+|"
    r"yet\s+)?(?:stopped|discontinued|ceased|quit|off)\b",
    re.IGNORECASE,
)
#: 明确结束的长期治疗时间线（化疗结束五年/放疗完成多年）：与远期
#: 停药一样，可以否定同段消息里的「没吃完」
_LONG_ENDED_TREATMENT_RE = re.compile(
    # 必须点名化疗/放疗等肿瘤治疗：阑尾/骨科手术或牙科治疗「结束
    # 三个月」与当前抗凝/免疫抑制语境无关，不能据此丢弃「没吃完」
    r"(?:(?:化疗|放疗|靶向治疗|免疫治疗|抗肿瘤治疗)"
    r"[^，。；]{0,8}?(?:结束|完成|做完|停止)|"
    r"(?:finished|completed|done\s+with)\s+(?:the\s+)?"
    r"(?:chemo|chemotherapy|radiotherapy)[^,.;!?\n]{0,16}?|"
    r"(?:结束|完成|做完|停止)[^，。；]{0,8}?"
    r"(?:化疗|放疗|靶向治疗|免疫治疗|抗肿瘤治疗))"
    r"[^，。；]{0,6}?"
    r"(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:年|月)|半年|多年)"
)


#: 停药宾语前后的辅助词（剥离后再判断是否点名了他药）
_LONG_STOP_AUX_SUFFIXES = (
    "已经", "已", "早就", "现在", "之前", "以前", "目前", "都",
)
_LONG_STOP_AUX_PREFIXES = (
    "已经", "已", "早就", "都", "快", "目前", "现在", "之前", "以前",
    "医生", "医嘱", "自行", "我们", "我", "他", "她", "本人",
    "让", "叫", "劝",
)
#: 指代当前药物的宾语
_STOP_SELF_REFERENCES = (
    "这个药", "该药", "此药", "这种药", "那种药", "它", "这个", "该",
)
#: 停药动词后的纯时长/时间宾语（停用一年了/去年停了/上个月停了）：
#: 不是药名，也不能判成「另一种药」（第一百零一轮 [7]）
_STOP_TIME_OBJECT_RE = re.compile(
    r"^(?:"
    r"[0-9一二两三四五六七八九十半几]+(?:个)?(?:多)?"
    r"(?:年|月|天|周|日|星期)(?:前|以前)?"
    r"|半年(?:多)?(?:前|以前)?|大半年(?:前|以前)?|"
    r"多月(?:前|以前)?|多年(?:前|以前)?|很久|好久"
    r"|去年|前年|上年|上一年|上个月|上月|上周|上上个月|"
    r"前几个月|前几年|近几年|近年|年初|年底"
    r")(?:多|了|左右|就|才|已经|已)*$"
    r"|^[了前以来]$"
)
#: 药物类别词 → 当前语境中的同类药名线索（类别一致才算自指）
_STOP_CATEGORY_HINTS = {
    "抗凝药": (
        "华法林", "肝素", "利伐沙班", "达比加群", "阿哌沙班",
        "依诺肝素", "氯吡格雷", "阿司匹林", "抗凝",
    ),
    "抗凝药物": (
        "华法林", "肝素", "利伐沙班", "达比加群", "阿哌沙班",
        "依诺肝素", "氯吡格雷", "阿司匹林", "抗凝",
    ),
    "化疗药": (
        "甲氨蝶呤", "顺铂", "氟尿嘧啶", "紫杉醇", "环磷酰胺",
        "多柔比星", "化疗",
    ),
    "化疗药物": (
        "甲氨蝶呤", "顺铂", "氟尿嘧啶", "紫杉醇", "环磷酰胺",
        "多柔比星", "化疗",
    ),
    "免疫抑制剂": (
        "甲氨蝶呤", "环孢素", "他克莫司", "硫唑嘌呤", "免疫抑制",
    ),
    "激素": (
        "泼尼松", "强的松", "地塞米松", "甲泼尼龙", "氢化可的松",
        "激素", "糖皮质激素",
    ),
    "糖皮质激素": (
        "泼尼松", "强的松", "地塞米松", "甲泼尼龙", "氢化可的松",
        "激素", "糖皮质激素",
    ),
}


#: 停药分句前一分句若以这些药名结尾，归属判定要把两段合看
_OTHER_STOP_DRUG_TAILS = tuple(ANTICOAGULANT_TERMS) + tuple(
    IMMUNOSUPPRESSION_TERMS
) + (
    "阿司匹林", "布洛芬", "双氯芬酸", "萘普生", "对乙酰氨基酚",
    "氯吡格雷", "他汀", "激素", "抗凝药", "化疗药", "免疫抑制剂",
)


def _normalize_stop_token(token: str) -> str:
    """剥离停药宾语前后的时间/辅助词，保留真正的药名。"""
    token = str(token or "").strip()
    changed = True
    while changed and token:
        changed = False
        for word in _LONG_STOP_AUX_SUFFIXES:
            if token.endswith(word) and len(token) - len(word) >= 2:
                token = token[: -len(word)]
                changed = True
        for word in _LONG_STOP_AUX_PREFIXES:
            if token.startswith(word) and len(token) - len(word) >= 2:
                token = token[len(word):]
                changed = True
    return token.strip()


def _stop_token_is_determiner(token: str) -> bool:
    """宾语是否只是辅助词/代词（没有点名任何药名）。"""
    token = str(token or "").strip()
    changed = True
    while changed and token:
        changed = False
        if token in _STOP_SELF_REFERENCES:
            return True
        for word in _LONG_STOP_AUX_SUFFIXES:
            if token == word:
                return True
            if token.endswith(word) and len(token) > len(word):
                token = token[: -len(word)]
                changed = True
        for word in _LONG_STOP_AUX_PREFIXES:
            if token == word:
                return True
            if token.startswith(word) and len(token) > len(word):
                token = token[len(word):]
                changed = True
    return not token or token in _STOP_SELF_REFERENCES


def _stop_clause_names_other_drug(
    clause: str, current_clause: str
) -> bool:
    """远期停药分句是否点名了另一种药（而非当前分句的药）。"""
    if (
        re.match(
            r"^(?:他们|她们|他|她|ta|TA)\s*"
            r"(?:已经|已|早就|早|都|快|目前|现在|之前|以前)?\s*"
            r"(?:去年|前年|上年|上个月|上月|上周|上上个月|前几年|"
            r"近几年|近年|"
            r"[0-9一二两三四五六七八九十半几]+(?:个)?(?:多)?"
            r"(?:年|月|天|周|日|星期))?",
            str(clause or "").strip(),
        )
        is not None
        and not any(
            marker in current_clause
            for marker in _FAMILY_HISTORY_MARKERS
        )
    ):
        # 第三人称停药说的是家属：患者本人第一人称在用的药不能
        # 因此被判停药（第一百二十二轮 [2]）；当前分句本身就是
        # 家属用药时仍按家属停药处理
        return True
    clause = re.sub(
        r"[，,](?=\s*(?:已经?|已|早就)?\s*"
        r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|不吃了?))",
        "",
        str(clause or ""),
    )
    match = re.search(
        r"([一-龥A-Za-z0-9]{2,10})\s*"
        r"(?:[（(【「『][^）)】」』]{0,20}[）)】」』]\s*)?"
        r"(?:已经?|已)?\s*"
        r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|不吃了?)",
        clause,
    )
    if match is None:
        # 「阿司匹林（已停用两年）」：停药动词在括号内，宾语在括号前
        # （第一百零七轮 [1][6]）
        match = re.search(
            r"([一-龥A-Za-z0-9]{2,10})\s*[（(][^）)]{0,20}"
            r"(?:已停用|已停药|已停服|停用|停药|停了|停的|停服|"
            r"停止服用|不吃了)[^）)]{0,20}[）)]",
            clause,
        )
    if match is None:
        # 「停用阿司匹林一年了」：药名在停药动词之后的语序同样
        # 点名了另一种药，不能归因到前一分句的药（第九十九轮 [1]）
        after = re.search(
            r"(?:已经?|已|早就|早|都|快)?\s*"
            r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|不吃了?)"
            r"\s*(?:了)?\s*"
            r"([一-龥A-Za-z]{2,8}?)"
            r"(?=\s*(?:[0-9一二两三四五六七八九十半几零]+(?:个)?"
            r"(?:多)?(?:年|月|天|周|日|星期)|半年(?:多)?|大半年|多月|"
            r"多年|很久|好久|了|，|。|；|$))",
            clause,
        )
        if after is None:
            # 英文停药分句：aspirin was stopped 2 years ago 同样点名
            # 了另一种药（第一百二十八轮 [3]）
            if _ENGLISH_STOP_RE.search(clause):
                for pattern in (
                    _ENGLISH_STOP_PASSIVE_RE, _ENGLISH_STOP_ACTIVE_RE,
                ):
                    for em in pattern.finditer(clause):
                        obj = str(em.group(1) or "").lower()
                        if obj in (
                            "work", "working", "smoking", "drinking",
                            "alcohol", "coffee", "sugar", "meat",
                            "salt", "diet", "exercising", "it",
                        ):
                            continue
                        if obj and obj not in str(
                            current_clause or ""
                        ).lower():
                            return True
                return False
            # 裸「阿司匹林已停两年」（第一百二十八轮 [3]）
            bare = re.search(
                r"([一-龥A-Za-z0-9]{2,10}?)\s*"
                r"(?:已经?|已|早就|早|都)?\s*"
                r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|"
                r"航|手|留|靠|放|歇))\s*(?:了)?\s*"
                r"(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:多)?"
                r"(?:年|月|天|周|日|星期)|半年(?:多)?|大半年|多年|"
                r"很久|好久)",
                clause,
            )
            if bare is None:
                return False
            raw_token = bare.group(1).strip()
            if _stop_token_is_determiner(raw_token):
                return False
            token = _normalize_stop_token(raw_token)
            if _STOP_TIME_OBJECT_RE.match(token or raw_token):
                return False
            if len(token) < 2 or token in _STOP_SELF_REFERENCES:
                return False
            hints = _STOP_CATEGORY_HINTS.get(token)
            if hints is not None:
                return not any(
                    hint in current_clause for hint in hints
                )
            return token not in current_clause
        raw_token = after.group(1).strip()
        if _stop_token_is_determiner(raw_token):
            return False
        token = _normalize_stop_token(raw_token)
        if _STOP_TIME_OBJECT_RE.match(token or raw_token):
            return False
    else:
        raw_token = match.group(1).strip()
        token = ""
        if not _stop_token_is_determiner(raw_token):
            token = _normalize_stop_token(raw_token)
            if _STOP_TIME_OBJECT_RE.match(token or raw_token):
                # 「去年停了/上个月停了」：时间词不是药名宾语
                token = ""
        if not token:
            # 前置词只是时间/辅助词（去年停的阿司匹林）：真正的药名
            # 宾语在停药动词之后（第一百零七轮 [1]）
            after = re.search(
                r"(?:已经?|已|早就|早|都|快)?\s*"
                r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|"
                r"不吃了?)"
                r"\s*(?:了)?\s*"
                r"([一-龥A-Za-z]{2,8}?)"
                r"(?=\s*(?:[0-9一二两三四五六七八九十半几]+(?:个)?"
                r"(?:多)?(?:年|月|天|周|日|星期)|半年(?:多)?|大半年|"
                r"多月|多年|很久|好久|了|，|。|；|$))",
                clause,
            )
            if after is not None:
                after_raw = after.group(1).strip()
                if not _stop_token_is_determiner(after_raw):
                    after_token = _normalize_stop_token(after_raw)
                    if len(after_token) >= 2 and not (
                        _STOP_TIME_OBJECT_RE.match(
                            after_token or after_raw
                        )
                    ):
                        token = after_token
    if len(token) < 2:
        return False
    if token in _STOP_SELF_REFERENCES:
        return False
    # 「华法林这个药停了半年」：指代词前的药名与当前分句一致才算自指；
    # 「阿司匹林这个药停了半年」点名的是另一种药
    for reference in ("这个药", "该药", "此药", "这种药", "那种药"):
        if reference in token:
            head = token.split(reference)[0].strip()
            return bool(head) and head not in current_clause
    hints = _STOP_CATEGORY_HINTS.get(token)
    if hints is not None:
        # 「激素停了半年」只有当前语境确属激素类才等价于本药
        return not any(hint in current_clause for hint in hints)
    return token not in current_clause


#: 见 core/medication_text.py：分诊与用药安全共用同一套药名/类别词；
#: medication_safety 的 DRUG_GROUPS 还维护着大量非后缀通用名
#: （呋塞米/格列美脲/螺内酯等），停药归因同样要认出来（第八十五轮）
_DRUG_GROUP_ALIASES = tuple(sorted(
    {
        str(alias).lower()
        for group, items in _DRUG_GROUPS.items()
        if group not in ("grapefruit", "contrast", "alcohol")
        for _canonical, aliases in items
        for alias in aliases
        if len(str(alias)) >= 2
        and str(alias).lower() not in _AMBIGUOUS_SHORT_ALIASES
    },
    key=len,
    reverse=True,
))


def _names_known_group_drug(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(alias in lowered for alias in _DRUG_GROUP_ALIASES)


def _clause_names_other_drug(clause: str) -> bool:
    """分句是否点名/描述了一条用药（停药归因的「最近药名分句」）。

    药名后缀/类别词来自 core/medication_text 共享定义；不再使用
    「用药动作+任意宾语」判定（「吃药不规律/打了疫苗/吃了两年」
    不是另一条药，第八十三轮）。
    """
    text = str(clause or "")
    return bool(
        any(term in text for term in _OTHER_STOP_DRUG_TAILS)
        or clause_mentions_drug_clause(text)
        or _names_known_group_drug(text)
    )


#: 明确表示当前仍在用药/仍在治疗：远期停药不能抹掉这些分句
_LONG_STOP_CURRENT_USE_RE = re.compile(
    r"(?:现在|目前|当前|正在|仍在|还在)"
    r"[^，。；;?？]{0,8}?"
    r"(?:吃|服用|服|用|注射|打|化疗|放疗|抗凝|免疫抑制|激素)"
    r"|(?:化疗|放疗|抗凝|激素治疗|免疫抑制治疗)(?:中|期间)"
    r"|(?:刚|刚刚)(?:做完|结束)?(?:化疗|放疗)"
)
#: 结构化用药清单行（name=华法林；active=True）：权威在用数据，
#: 不按自由文本里的远期停药整行抹掉
_STRUCTURED_MED_LINE_RE = re.compile(r"(?:name|active|status)\s*=", re.I)


def _long_stop_targets_clause(clause: str) -> bool:
    """紧邻远期停药的前一分句是否就是被停的药。

    「华法林吃了三年，停了一年多了」：停药主体是华法林，药名不能
    继续算作当前用药。但「怀孕39周」「正在化疗」「现在吃利伐沙班」
    以及结构化用药清单行不属于停药主体，必须保留（第七十八轮）。
    """
    if not (
        any(term in clause for term in _OTHER_STOP_DRUG_TAILS)
        or _GENERIC_DRUG_NAME_RE.search(clause)
        or _MED_CATEGORY_RE.search(clause)
        or _BRAND_DRUG_NAME_RE.search(clause)
        or _names_known_group_drug(clause)
    ):
        return False
    if _STRUCTURED_MED_LINE_RE.search(clause):
        return False
    if _LONG_STOP_CURRENT_USE_RE.search(clause):
        return False
    return True


def _stop_clause_drug_token(stop_clause: str) -> str:
    """远期停药分句点名的药名（无法确定时返回空串）。"""
    text_value = re.sub(
        r"[，,](?=\s*(?:已经?|已|早就)?\s*"
        r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|不吃了?))",
        "",
        str(stop_clause or ""),
    )
    match = re.search(
        r"([\u4e00-\u9fa5A-Za-z0-9]{2,10})\s*"
        r"(?:[（(【「『][^）)】」』]{0,20}[）)】」』]\s*)?"
        r"(?:已经?|已)?\s*"
        r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|不吃了?)",
        text_value,
    )
    if match is not None:
        raw_token = match.group(1).strip()
    else:
        # 动词在前：「停了阿司匹林两年」「停用阿司匹林两年了」
        # （第一百四十三轮 [3][5]）
        after = re.search(
            r"(?:已经?|已|早就|刚|刚刚)?\s*"
            r"(?:停止服用|停止|停用|停药|停了|停的|停掉|停掉了|停服|"
            r"戒了|戒掉|不吃了?|"
            r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|航|手|"
            r"留|靠|放|歇)))"
            r"\s*(?:了)?\s*"
            r"([\u4e00-\u9fa5A-Za-z]{2,8}?)"
            r"(?=\s*(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:多)?"
            r"(?:年|月|天|周|日|星期)|半年(?:多)?|大半年|多月|多年|"
            r"很久|好久|了|$))",
            text_value,
        )
        if after is not None:
            raw_token = after.group(1).strip()
            candidate_norm = _normalize_stop_token(raw_token)
            if _STOP_TIME_OBJECT_RE.match(
                candidate_norm or raw_token
            ):
                # 「阿司匹林已停两年」：动词后捕获的是时长，
                # 药名在动词之前（第一百四十五轮 [1]）
                raw_token = ""
        else:
            raw_token = ""
        if not raw_token:
            bare_pre = re.search(
                r"([\u4e00-\u9fa5A-Za-z0-9]{2,10}?)\s*"
                r"(?:已经?|已|早就|早|都)?\s*"
                r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|航|"
                r"手|留|靠|放|歇))\s*(?:了)?\s*"
                r"(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:多)?"
                r"(?:年|月|天|周|日|星期)|半年(?:多)?|大半年|多月|"
                r"多年|很久|好久)",
                text_value,
            )
            if bare_pre is not None:
                raw_token = bare_pre.group(1).strip()
        if not raw_token:
            # 英文停药：「stopped aspirin 2 years ago」
            passive = re.search(
                r"([A-Za-z][A-Za-z\-]{2,30})\s+"
                r"(?:was|were|has been|had been)\s+"
                r"(?:stopped|discontinued)",
                text_value,
                re.I,
            )
            english = passive or re.search(
                r"(?:stopped|discontinued|quit)\s+"
                r"(?:taking\s+|using\s+)?([A-Za-z][A-Za-z\-]{2,30})",
                text_value,
                re.I,
            )
            if english is None:
                return ""
            raw_token = english.group(1).strip()
    if _stop_token_is_determiner(raw_token):
        return ""
    token = _normalize_stop_token(raw_token)
    if _STOP_TIME_OBJECT_RE.match(token or raw_token):
        return ""
    if len(token) < 2 or token in _STOP_SELF_REFERENCES:
        return ""
    return token


#: 停药分句点的是生活方式对象（停止饮酒/戒烟）而不是药名
_NON_DRUG_STOP_RE = re.compile(
    r"(?:停止|停了|停用|停掉|停服|戒了|戒掉|戒)?\s*"
    r"(?:饮酒|喝酒|抽烟|吸烟|烟|酒|咖啡|茶|运动|锻炼|熬夜|"
    r"drinking|smoking|alcohol|coffee|exercising)",
    re.I,
)


def _residual_active_clause(clause: str, stop_token: str) -> str:
    """多药列表分句中剔除被远期停药的单项后保留的在用药物。"""
    if not stop_token:
        return ""
    pieces = [
        piece.strip()
        for piece in re.split(r"[、,，和与及跟/＋]|\s+", clause)
    ]
    residual = []
    stopped_seen = False
    for piece in pieces:
        if not piece:
            continue
        if stop_token.lower() in piece.lower():
            stopped_seen = True
            continue
        if (
            any(term in piece for term in _OTHER_STOP_DRUG_TAILS)
            or _GENERIC_DRUG_NAME_RE.search(piece)
            or _MED_CATEGORY_RE.search(piece)
            or _BRAND_DRUG_NAME_RE.search(piece)
            or _names_known_group_drug(piece)
        ):
            residual.append(piece)
    if not stopped_seen:
        return ""
    return "、".join(residual)


def _ended_treatment_targets_clause(clause: str) -> bool:
    """「化疗结束N年」是否归因到本分句的药名（化疗/免疫抑制类）。

    结束化疗/放疗只说明该类治疗结束，不能把同段无关的抗凝药等
    在用药物一起抹掉（第七十九轮）。
    """
    if not _long_stop_targets_clause(clause):
        return False
    hints = tuple(_STOP_CATEGORY_HINTS.get("化疗药", ())) + tuple(
        _STOP_CATEGORY_HINTS.get("免疫抑制剂", ())
    )
    return (
        any(term in clause for term in IMMUNOSUPPRESSION_TERMS)
        or any(hint in clause for hint in hints)
    )


def _clause_ends_with_drug_name(clause: str) -> bool:
    """分句是否以药名结尾（「阿司匹林」「阿司匹林（肠溶片）」）。"""
    tail = re.sub(
        r"[（(【「『][^）)】」』]{0,20}[）)】」』]\s*$", "",
        str(clause or "").strip(),
    ).rstrip("，,、;； \t")
    if not tail:
        return False
    tail = tail[-16:]
    return any(
        tail.endswith(term)
        for term in _OTHER_STOP_DRUG_TAILS
    )


def _intervening_other_drug_clause(
    clauses: List[str], start: int, stop: int
) -> bool:
    """停药分句前（start 与 stop 之间）是否还有另一条药名/用药分句。"""
    for pos in range(start + 1, stop):
        candidate = clauses[pos].strip()
        if not candidate:
            continue
        if _clause_names_other_drug(candidate):
            return True
    return False


def _long_stop_near(clauses: List[str], index: int) -> bool:
    """同段消息是否另有明确远期停药/结束治疗证据。

    「华法林没吃完，最近睡眠不好，胃口也差，已经停药半年了」
    「甲氨蝶呤没吃完，……，化疗结束五年了」：远期停用说明当前
    并不在用药，「没吃完」只是回顾剩余药量，不能据此恢复抗凝/
    免疫抑制语境；即使停药分句离得较远也必须生效（按整段消息
    扫描，家属用药分句不参与判断）。
    """
    current_clause = clauses[index] if 0 <= index < len(clauses) else ""
    for pos, clause in enumerate(clauses):
        if any(
            marker in clause for marker in _FAMILY_HISTORY_MARKERS
        ):
            continue
        if _LONG_STOP_PATTERN.search(clause):
            if pos > index and _intervening_other_drug_clause(
                clauses, index, pos
            ):
                # 「华法林没吃完，二甲双胍吃了两年，停了一年多了」/
                # 「…我爸吃阿司匹林，停了一年多了」：停药更可能指中间
                # 那条药名分句，不能抹掉本药的抗凝语境（第八十一轮）
                continue
            # 「阿司匹林，停了半年」：药名与停药动词落在相邻分句时，
            # 归属判定要把前一分句一起算上，否则会被当成本药停药
            attribution_clause = clause
            if (
                pos > 0
                and re.match(
                    r"^\s*(?:已经?|已|早就)?\s*"
                    r"(?:停用|停药|停了|停掉|停掉了|停服|停止服用|不吃了?)",
                    clause,
                )
                and not any(
                    marker in clauses[pos - 1]
                    for marker in _FAMILY_HISTORY_MARKERS
                )
                and _clause_ends_with_drug_name(clauses[pos - 1])
            ):
                attribution_clause = clauses[pos - 1] + "，" + clause
            if _stop_clause_names_other_drug(
                attribution_clause, current_clause
            ):
                # 「华法林没吃完，阿司匹林停药一年了」：另一种药的
                # 远期停用不能抹掉本药的抗凝语境
                continue
            return True
        if _LONG_ENDED_TREATMENT_RE.search(clause):
            # 结束化疗/放疗只能否定化疗/免疫抑制类在用药物：
            # 「华法林没吃完，化疗结束5年了」的抗凝状态仍成立
            if _ended_treatment_targets_clause(current_clause):
                return True
    return False
#: 停药动词：只有真正的停药表述才做「无时长保守保留」
_STOP_VERB_PATTERN = re.compile(
    r"(?:停用|停药|停了|停的|停掉|停掉了|停服|停止服用|已停|停过|间断|中断|"
    r"停(?=[0-9一二两三四五六七八九十半几]+(?:个)?(?:年|月)))"
)
#: 时长前的裸「停」（停三年了）：同样进入停药分句判定
#: 裸「停」+（药名）+ 月/年时长（停三年了/停华法林两年了）：
#: 「停经/停车/停机」等非药物宾语不算（第一百零五轮 [8]）
_BARE_STOP_DURATION_RE = re.compile(
    r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|航|手|留|靠|放|歇))"
    r"[^，。；;,.!?！？\n]{0,6}"
    r"(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:年|月))"
)
#: 停药后又重新服用（可跨一个分句）：抗凝状态仍然成立
_RESTART_TEXT_RE = re.compile(
    r"(?:又吃上|又用上|又服上|又在吃|又在服用|又在用|又重新吃|"
    r"又重新服用|重新开始吃|重新开始服用|恢复吃了|恢复用药|"
    r"恢复吃药|恢复服药|接着吃|接着服|接着用|又吃起来了|又用起来了|"
    r"重新吃|重新服用|重新用|恢复服用|恢复吃"
    r"|又开始吃|又开始服|再次服用|继续服用|继续吃|还在吃|还在服用"
    r"|仍在吃|仍在服用|仍然服用|还在用|仍在用|继续用|还用|仍用"
    # 第193轮 [2] 同步：「还在服药/仍在服药/继续服药」与服用同口径
    r"|还在服药|仍在服药|仍然服药|继续服药|还服药|仍服药"
    # 第194轮 [2]：裸「服」续用（还在服/仍在服/继续服）与 medication_safety
    # 同口径；排除服务/服气/舒服/服装等非服药复合词
    r"|还在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍然服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|继续服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|还服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|仍然用|一直在用|仍在使用|继续使用|还在使用"
    r"|还吃|还服用|仍吃|没停过|没间断过|未停过|从未停过|从没停过"
    r"|一直没停|吃到现在|用到现在|吃到今天|用到今天"
    # 进行式续用：「停了半年，现在在吃/目前在用/正在服用」（第一百
    # 零一轮 [2]）；必须带「在/正在」，避免「现在吃5mg阿司匹林」
    # 这类换药后的剂量延续被当成原药续用（round88）；排除吃饭/菜。
    # 「现在吃着/目前用着」持续体同样是续用（第一百零二轮 [7][13]）
    r"|(?:现在|目前|当前)在(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服药|用)"
    r"|正在(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服药|用)"
    r"|(?:现在|目前|当前)(?:吃着|用着|服用着|口服着|服药着)"
    # 口语「又吃了/又服用了」同样是重启；排除吃饭/吃东西
    r"|又吃了(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])"
    r"|又服用了|又用了(?!别)"
    # 「最近在吃/近来一直服用/现在吃上了」同样是续用
    # （第一百零四轮 [1]）；「吃上」分支必须在前，否则
    # 「最近吃上了」会被「最近吃」先吃掉后半句。「一直在」
    # 与 近期/这几天/这些天 等词形同样收录（第一百零五轮 [5]）
    r"|(?:现在|最近|目前|当前)(?:吃上|用上|服上)(?:了)?"
    r"|(?:最近|近来|近期|这段时间|这阵子|这几天|这些天|前段时间|前阵子|"
    # 第197轮 [2]：前几天/几天前/前两天同样算近期续用
    r"前几天|几天前|前两天)"
    r"(?:一直在|在|一直)?(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服|用)"
    # 「停了半年，现在每天吃」「上个月开始吃了」同样是续用
    # （第一百一十五轮 [2]）
    r"|(?:现在|目前|最近|近来|近期|当前|这段时间|这阵子|这几天|"
    r"这些天)(?:都|也|还|在)?(?:每天|每日|天天|长期|一直|持续|"
    r"规律|常年|隔天|隔日|每两天|每二天|每三天|每周|每星期|每礼拜)"
    r"(?:都|也|还|在|坚持|按医嘱|遵医嘱|按时)?"
    # 时段词：现在每天早上吃一片（第一百四十九轮 [1]）
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前|饭前|饭后)?"
    r"(?:都|也|还|在)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面)"
    r"|服用|口服|用)"
    # 纯剂量续用：现在每天一片/一天两片（第一百四十九轮 [1]）
    r"|(?:现在|目前|当前|如今)(?:都|也|还|在)?"
    # 隔天/隔周等频次同样是纯剂量续用（第一百五十二轮 [7]）
    r"(?:每天|每日|天天|一天|一日|每晚|每早|隔天|隔日|"
    r"每两天|每二天|每周|每星期|每礼拜)"
    r"[^，。；,.!?！？\n]{0,4}?(?:吃|服用|口服|用)?\s*"
    r"(?:[0-9一二两三四五六七八九十半]+(?:\.[0-9]+)?\s*"
    r"(?:mg|毫克|g|克|片|粒|单位|iu|ug)|一片半?|半片|一片)"
    r"|(?:上个月|上月|去年|今年|后来|出院后|术后|那之后|之后|"
    r"前几天|几天前|前两天|"
    r"现在|目前|最近|今天|今日|昨天|前天|昨晚|昨天晚上|今晚|今夜|"
    r"今晨|今早|今天早上|今天上午|今天中午|今天下午|今天晚上|"
    r"昨天早上|刚才|刚刚|刚|上周|"
    r"这周|本周|"
    r"周[一二三四五六日天]|礼拜[一二三四五六日天]?|"
    # 第186轮 [3]：时间词后允许「刚/才/就」副词再接服药动词
    r"(?:[0-9一二两三四五六七八九十]+)\s*天前)(?:才|就|刚)?开始"
    r"(?:吃(?!饭|菜|东西|水果|零食|早餐|午餐|晚餐|汤|粥|面)"
    r"|服用|口服)(?:了)?"
    # 「我以前吃华法林，现在也吃/也在吃/目前也吃着」（第一百一十七
    # 轮 [1]）：宾语归属仍由 _restart_names_other_medication 校验
    r"|(?:现在|目前|当前|如今)(?:也|都|又)?(?:在|还)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面)"
    r"|服用|口服|服药|用)(?:着|呢)?"
    # 「孩子出生后吃上了」「生完孩子后又吃上了」：产后时间从句后
    # 省略主语的续用（第一百一十八轮 [5]）
    r"|(?:出生后|出生以后|生完|生了|生下|满月|产后)"
    r"[^，。；不没未别]{0,6}"
    r"(?:又|也|才|就)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"奶|粉)|服用|口服|用)(?:上|着)?(?:了)?"
    # 「昨天吃上了/昨天才开始吃」：近期时间词 + 吃上（第一百二十四轮 [1]）
    # 第186轮 [3]：补 昨晚/今天晚上/今天早上/刚才/刚刚/刚 等近期时间词，
    # 时间词后可接 刚/才/就 副词（今晚刚吃了一片、刚才吃了一片）
    # 第197轮 [2]：补 前几天/几天前/前两天
    r"|(?:今天|今日|昨天|前天|昨晚|昨天晚上|今晚|今夜|今晨|今早|"
    r"今天早上|今天上午|今天中午|今天下午|今天晚上|昨天早上|"
    r"前几天|几天前|前两天|"
    r"刚才|刚刚|刚|上周|这周|本周|"
    r"周[一二三四五六日天]|礼拜[一二三四五六日天]?|"
    r"(?:[0-9一二两三四五六七八九十]+)\s*天前)(?:才|就|刚)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])"
    r"|服用|口服)(?:上了|了))"
)
#: 续用线索的宾语（还在吃阿司匹林）：换药后不能复活既往药
_RESTART_OBJECT_RE = re.compile(
    r"(?:又吃上|又用上|又服上|又在吃|又在服用|又在用|又重新吃|"
    r"又重新服用|重新开始吃|重新开始服用|恢复吃了|恢复用药|"
    r"恢复吃药|恢复服药|接着吃|接着服|接着用|又吃起来了|又用起来了|"
    r"重新吃|重新服用|重新用|恢复服用|恢复吃"
    r"|又开始吃|又开始服|再次服用|继续服用|继续吃|还在吃|还在服用"
    r"|仍在吃|仍在服用|仍然服用|还在用|仍在用|继续用|还用|仍用"
    # 第193轮 [2] 同步：「还在服药/仍在服药/继续服药」与服用同口径
    r"|还在服药|仍在服药|仍然服药|继续服药|还服药|仍服药"
    # 第194轮 [2]：裸「服」续用（还在服/仍在服/继续服）与 medication_safety
    # 同口径；排除服务/服气/舒服/服装等非服药复合词
    r"|还在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍然服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|继续服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|还服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|仍然用|一直在用|仍在使用|继续使用|还在使用"
    r"|还吃|还服用|仍吃|没停过|没间断过|未停过|从未停过|从没停过"
    r"|一直没停|吃到现在|用到现在|吃到今天|用到今天"
    r"|又吃了(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])"
    r"|又服用了|又用了(?!别)"
    # 进行式续用：「现在在吃阿司匹林」「目前在用中药调理」：宾语
    # 用于他药归属，换药后不能复活既往药（第一百零二轮 [7][13]）
    r"|(?:现在|目前|当前)在(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服药|用)"
    r"|正在(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服药|用)"
    r"|(?:现在|最近|目前|当前)(?:吃着|用着|服用着|口服着)"
    # 最近在吃/现在吃上了：宾语同样参与他药归属（第一百零四轮 [1]）；
    # 「吃上」分支必须在前，否则宾语会从「上了…」开始截取
    r"|(?:现在|最近|目前|当前)(?:吃上|用上|服上)"
    # 第197轮 [2]：补 前几天/几天前/前两天
    r"|(?:最近|近来|近期|这段时间|这阵子|这几天|这些天|前段时间|前阵子|"
    r"前几天|几天前|前两天)"
    r"(?:一直在|在|一直)?(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服|用)"
    r"|(?:现在|目前|当前|如今)(?:也|都|又)?(?:在|还)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面)"
    r"|服用|口服|服药|用)(?:着|呢)?"
    r"|(?:出生后|出生以后|生完|生了|生下|满月|产后)"
    r"[^，。；不没未别]{0,6}(?:又|也|才|就)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"奶|粉)|服用|口服|用)(?:上|着)?(?:了)?"
    r"|(?:每天|每日|天天|一直|持续|规律|长期|常年)"
    r"(?:都|也|还|在|坚持)?"
    r"(?:吃|服用|口服|服|用)"
    r"(?!饭|菜|水果|东西|零食|早餐|午餐|晚餐|汤|粥|面)"
    # 近期时间词 + 开始吃/吃上了：宾语同样参与他药/非药物归属
    # （第一百二十五轮 [3][12]）
    # 第186轮复核 [2]：时间词/副词必须与 _RESTART_TEXT_RE 同步，
    # 否则新时间词命中的他药/食物宾语取不到对象而被当本药复活
    # 第197轮 [2]：补 前几天/几天前/前两天
    r"|(?:今天|今日|昨天|前天|昨晚|昨天晚上|今晚|今夜|今晨|今早|"
    r"今天早上|今天上午|今天中午|今天下午|今天晚上|昨天早上|"
    r"前几天|几天前|前两天|"
    r"刚才|刚刚|刚|上周|这周|本周|"
    r"周[一二三四五六日天]|礼拜[一二三四五六日天]?|"
    r"(?:[0-9一二两三四五六七八九十]+)\s*天前)(?:才|就|刚)?"
    r"(?:开始(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|"
    r"汤|粥|面|零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服)(?:了)?"
    r"|(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服)(?:上了|了))"
    # 时段词/纯剂量的无动词续用：宾语同样参与他药归属
    # （第一百五十轮 [7][12]）
    r"|(?:现在|目前|当前|如今)(?:都|也|还)?"
    # 频次头或时段词后的纯剂量续用（时段词独立成立见
    # 第一百五十二轮 [12]；隔天/隔周见 [7]）
    r"(?:(?:每天|每日|天天|一天|一日|每晚|每早|隔天|隔日|"
    r"每两天|每二天|每周|每星期|每礼拜)|"
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前))"
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前|饭前|饭后)?"
    r"(?:都|也|还|在)?\s*(?:吃|服用|口服|用)?\s*"
    r"(?:[0-9一二两三四五六七八九十半]+(?:\.[0-9]+)?\s*"
    r"(?:mg|毫克|g|克|片|粒|单位|iu|ug)|一片半?|半片|一片)?"
    # 「现在每日一次」是频次不是他药宾语：捕获前排除频次词；
    # 动词可被跳过时（吃一次）前瞻也要吃掉动词（第一百五十二轮 [7]）
    r"(?!(?:(?:吃|服用|口服|用)\s*)?(?:一次|两次|三次|四次|五次|六次|"
    r"七次|八次|九次|十次|[0-9一二两三四五六七八九十半]+次)))"
    r"(?:了)?\s*([一-龥A-Za-z0-9]{1,10})"
)
#: 代词/泛称宾语（还在吃这个/那种药）仍指同一药物
_RESTART_OBJECT_IGNORE = (
    "这个", "那个", "这种", "那种", "这些", "那些", "同样", "原来",
    "之前", "它", "药",
    # 泛称宾语：吃了点药/些药/片药（第一百二十八轮 [6]）
    "点药", "些药", "片药", "颗药", "点", "些",
    "一些药", "一点药",
)
#: 剥掉尾部「药/药物/药片」后的代词宾语：这药/该药/此药/一样的药
#: 同样指本药（第一百零六轮 [13]，与 medication_safety 口径一致）
_RESTART_SELF_PRONOUNS = (
    "这", "该", "此", "一样", "相同", "同一种", "同样", "原来", "之前",
    "它", "药",
)
#: 宾语前置的续用：「阿司匹林还在吃」
_RESTART_OBJECT_BEFORE_RE = re.compile(
    r"([一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})\s*(?:也|还|仍|都)?\s*"
    r"(?:还在吃|还在服用|仍在吃|仍在服用|仍然服用|继续吃|继续服用|"
    # 第194轮 [18]：同步「服药」续用形式，否则「二甲双胍还在服药」的
    # 他药宾语识别不出，续用线索会误归到已停用的本药
    r"还在服药|仍在服药|仍然服药|继续服药|正在服药|还服药|仍服药|(?<![还仍正])在服药|"
    # 第194轮复核 [R6]：裸「服」宾语前置续用（二甲双胍还在服）
    r"还在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|"
    r"仍然服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|继续服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|"
    r"还服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|"
    # 词表与 _RESTART_TEXT_RE / medication_safety 保持一致
    # （第九十五轮 [14]、第九十六轮 [14]）
    r"还在用|仍在用|继续用|还用|仍用|仍在使用|一直在用|"
    r"继续使用|还在使用|还吃|还服用|仍吃|接着吃|接着服|接着用|"
    r"仍然用)"
)
#: 分句里的用药宾语（以前吃华法林）
_MED_OBJECT_IN_CLAUSE = re.compile(
    r"(?:吃|服用|口服|服|用|注射|打)(?:过|了)?\s*([一-龥A-Za-z0-9]{1,10})"
)


def _strip_restart_dose_prefix(obj: str) -> str:
    """剥掉续用宾语前的剂量（中文分数优先，与 medication_safety 同口径）。"""
    obj = re.sub(
        r"^[一二两三四五六七八九十]+分之[一二三四五六七八九十]+"
        r"\s*(?:片|粒|丸)?\s*",
        "",
        obj,
    )
    obj = re.sub(
        # 次数剂量先剥：「一次半片」先去掉「一次」再按剂量剥离
        # （第一百五十三轮 [8]）
        r"^[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?\s*次\s*",
        "",
        obj,
    )
    obj = re.sub(
        r"^[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?"
        r"(?:\s*[/／]\s*[0-9一二三四五六七八九十]+)?\s*"
        r"(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|mg|毫克|克|g|单位|iu|"
        r"颗|枚|贴|吸)\s*",
        "",
        obj,
        flags=re.IGNORECASE,
    )
    obj = re.sub(
        # 次数剂量不是药名：「现在每天吃一次/昨天吃了一次」
        # （第一百五十二轮 [6]）
        r"^[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?\s*次\s*",
        "",
        obj,
    )
    obj = re.sub(r"^(?:一|两|二|三)?片半\s*", "", obj)
    return obj


#: 第197轮复核 [2]：宾语前的口语量词/完成体（吃了点水果/吃了些药）
_RESTART_OBJECT_LEAD_RE = re.compile(
    r"^(?:了|一点儿|一点|一些|点儿|点|些)+"
)
#: 第197轮复核 [2]：明确的非药物单字/多字宾语（吃了饭/吃了点水果）
_RESTART_OBJECT_NON_MED = (
    "饭", "菜", "汤", "粥", "面", "奶", "肉", "鱼", "果", "茶", "酒",
    "水", "蛋", "米", "糖", "烟", "药膳", "素食", "食疗", "素菜",
    "水果", "早餐", "午餐", "晚餐", "早饭", "午饭", "晚饭", "海鲜",
    "火锅", "烧烤", "零食", "米饭", "面条", "馒头", "包子", "咖啡",
    "饮料", "瓜子", "糖果", "蔬菜", "点心", "甜品", "蛋糕", "牛奶",
)


def _strip_restart_object_lead(obj: str) -> str:
    """第197轮复核 [2]：剥掉宾语前的「了/点/些/一点」等口语前缀。"""
    return _RESTART_OBJECT_LEAD_RE.sub("", str(obj or "")).strip()


def _restart_names_other_medication(follow: str, clause: str) -> bool:
    """续用分句是否在说另一种药（「还在吃阿司匹林」）。

    续用线索必须与既往分句的药名一致；换用其它药、家属用药都不能
    把已停用的药复活成当前用药。无宾语或代词宾语（还在吃这个）保持
    原来的续用语义。
    """
    match = _RESTART_OBJECT_RE.search(follow)
    if match is not None:
        first_text = _RESTART_TEXT_RE.search(follow)
        if (
            first_text is not None
            and first_text.end() <= match.start()
        ):
            # 更早出现了不带宾语的无重叠续用（昨天吃了，今天吃了布洛芬）：
            # 无宾语续用指回本药，后分句他药宾语不覆盖
            # （第一百二十七轮 [2]）
            match = None
    if match is None:
        # 宾语前置：「阿司匹林还在吃」说的是另一种药，不能复活
        # 既往分句的药（第八十九轮）。只有宾语确为已知药名时才
        # 算他药：时间/频率副词（现在还在吃/一直还在用）不是药名
        before = _RESTART_OBJECT_BEFORE_RE.search(follow)
        if before is None:
            return False
        obj = re.split(
            r"[，。；,.!?！？\n和及与、]", before.group(1)
        )[0]
        obj = re.sub(
            r"(?:这|那|个|种|些|药)+$", "", obj
        ).strip()
        if len(obj) < 2:
            return False
        drug_terms = [
            term for term in _OTHER_STOP_DRUG_TAILS if term in obj
        ]
        generic = _GENERIC_DRUG_NAME_RE.search(obj)
        if not drug_terms and generic is None:
            return False
        past = _MED_OBJECT_IN_CLAUSE.search(clause)
        past_obj = past.group(1) if past else ""
        if past_obj and (past_obj in obj or obj in past_obj):
            return False
        return True
    obj = re.split(r"[，。；,.!?！？\n和及与、]", match.group(1))[0]
    # 先剥离剂量再看宾语：「每天吃一片阿司匹林」是换药，
    # 「又吃了两片/四分之一片」才是同一药物的剂量续用
    # （中文分数与小数同口径，第一百五十一轮 [5]）
    obj = _strip_restart_dose_prefix(obj)
    # 时间补语/语气助词不是药名宾语：「一直吃到现在/现在还吃着呢」
    obj = re.sub(
        r"(?:到现在|到今天|至今|到现在为止|以来|为止|一直)$", "", obj
    ).strip()
    obj = re.sub(r"(?:着|呢|啊|呀|吧|了|啦)+$", "", obj).strip()
    obj = re.sub(
        r"(?:起来|下去|上来|下来|上去|上|下)$", "", obj
    ).strip()
    # 第197轮复核 [2]：「吃了点阿司匹林/吃了点水果」先剥掉量词前缀，
    # 否则「点阿司匹林」被 startswith('点') 当成本药自指
    obj = _strip_restart_object_lead(obj)
    if not obj:
        return False
    if len(obj) < 2:
        if obj in _RESTART_OBJECT_IGNORE or obj in _RESTART_SELF_PRONOUNS:
            return False
        if obj in _RESTART_OBJECT_NON_MED or _GENERIC_DRUG_NAME_RE.search(
            obj
        ):
            return True
        # 其余单字宾语（服用的「用」/吃的「吃」等动词残字）按自指
        return False
    if any(obj.startswith(word) for word in _RESTART_OBJECT_IGNORE):
        return False
    # 剥掉尾部「药/药物/药片」后仍为代词：这药/该药/此药/一样的药
    # 指的还是本药（第一百零六轮 [13]）
    pronoun = re.sub(r"(?:的?药[物片品剂]?)+$", "", obj).strip()
    if pronoun in _RESTART_SELF_PRONOUNS:
        return False
    past = _MED_OBJECT_IN_CLAUSE.search(clause)
    past_obj = past.group(1) if past else ""
    if past_obj and (past_obj in obj or obj in past_obj):
        return False
    return True


def _restart_object_non_medication(follow: str, clause: str) -> bool:
    """续用线索的显式宾语是否明显不是药物（在吃电脑/火锅/中药调理）。

    这种句子不是本药续用：被停药仍是停用，不能因为「在用X」而
    把已停用药物复活（第一百零二轮 [7][13]）。
    """
    match = _RESTART_OBJECT_RE.search(str(follow or ""))
    if match is None:
        return False
    obj = re.split(r"[，。；,.!?！？\n和及与、]", match.group(1))[0]
    obj = _strip_restart_dose_prefix(obj)
    obj = re.sub(r"(?:着|呢|啊|呀|吧|了|啦)+$", "", obj).strip()
    obj = re.sub(
        r"(?:起来|下去|上来|下来|上去|上|下)$", "", obj
    ).strip()
    # 第197轮复核 [2]：剥掉「点/些/一点」量词前缀再判非药物对象
    obj = _strip_restart_object_lead(obj)
    if obj in _RESTART_OBJECT_NON_MED:
        return True
    if obj in ("素", "斋") or obj.startswith(
        ("药膳", "素食", "食疗", "素菜")
    ):
        # 「现在用药膳调理/现在也吃素」不是药物续用
        # （第一百一十八轮 [15]）
        return True
    if obj in (
        "到现在", "到今天", "至今", "到现在为止", "以来", "为止", "一直"
    ) or obj.endswith(("到现在", "到今天", "至今", "以来", "为止")):
        # 时间补语不是药物宾语（一直吃到现在）
        return False
    if not obj or len(obj) < 2:
        return False
    if any(obj.startswith(word) for word in _RESTART_OBJECT_IGNORE):
        return False
    # 这药/该药/此药/一样的药是自指代词，不是非药物对象（第一百零六轮 [13]）
    pronoun = re.sub(r"(?:的?药[物片品剂]?)+$", "", obj).strip()
    if pronoun in _RESTART_SELF_PRONOUNS:
        return False
    past = _MED_OBJECT_IN_CLAUSE.search(clause)
    past_obj = past.group(1) if past else ""
    if past_obj and (past_obj in obj or obj in past_obj):
        return False
    if any(term in obj for term in _OTHER_STOP_DRUG_TAILS):
        return False
    if _GENERIC_DRUG_NAME_RE.search(obj) is not None:
        return False
    if re.fullmatch(
        r"(?:[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*"
        r"(?:多)?\s*(?:天|日|周|星期|个月|月|年)"
        r"|半年|几天|一段时间|一阵子|长期|好久|很久)"
        r"(?:的疗程|疗程|左右)?",
        obj,
    ):
        # 疗程/时长不是另一种药（继续吃两周）
        return False
    return True


#: 已结束的肿瘤治疗（化疗/放疗）：结束多年不再是当前免疫抑制。
#: 第二分支必须带完成体（过/了），且间隔里不能出现「开始/至今/一直」：
#: 「3个月前开始化疗」是进行中的治疗，不能按已结束处理
_CHEMO_ENDED_RE = re.compile(
    r"(?:finished|completed|done\s+with)\s+(?:the\s+)?"
    r"(?:chemo|chemotherapy|radiotherapy|radiation)[^,.;!?\n]{0,12}|"
    r"(?:化疗|放疗|靶向治疗|免疫治疗)(?:已经?|已)?\s*"
    r"(?:结束|完成|做完|停止)(?:了|后)?"
    r"|[0-9一二两三四五六七八九十半几]+\s*(?:年|个月)\s*前"
    r"(?:(?!开始|至今|一直)[^，。；]){0,6}?"
    r"(?:化疗|放疗)(?:过|了)"
    # 「五年前做过/结束/做完化疗」：完成动词在名词之前
    r"|[0-9一二两三四五六七八九十半几]+\s*(?:年|个月)\s*前"
    r"(?:(?!开始|至今|一直)[^，。；]){0,4}?"
    r"(?:做过|接受过|进行过|打完|做完|完成|结束|停止|停用)(?:了|过)?"
    r"[^，。；]{0,2}?(?:化疗|放疗)"
)
#: 刚结束不久的化疗（结束才一周/结束后一个月）：免疫抑制仍可能存在
_CHEMO_RECENT_END_RE = re.compile(
    r"(?:结束|完成|做完)(?:才|刚|不到|后|已经?有?|快|将近|差不多|约|大概)?\s*"
    # 「结束后第5天」「结束后5-14天」「结束后十来天」「快两周」
    # 「好几周」：出院宣教常用（第九十八轮 [6]）
    r"(?:第\s*)?(?:好几|[0-9一二两三四五六七八九十半几]+"
    r"(?:\s*[-~～—至到]\s*[0-9一二两三四五六七八九十]+)?|几)\s*"
    r"(?:来|多)?\s*(?:天|日|周|星期|个?月)"
)
#: 时间词写在完成动词之前（上周化疗结束/昨天化疗结束/两周前化疗结束）
#: 英文近期结束：finished/completed + yesterday/last week/N days ago
#: 仍按近期处理（免疫抑制窗口内），不能剥离化疗词
#: （第九十七轮 [3]）
_CHEMO_RECENT_END_EN_RE = re.compile(
    r"\b(?:just|recently)\s+(?:finished|completed)\b"
    r"|\b(?:finished|completed|done\s+with)\s+(?:the\s+)?"
    r"(?:chemo(?:therapy)?|radiotherapy|radiation)\b"
    r"[^,.;!?\n]{0,20}?"
    r"\b(?:today|yesterday|last\s+(?:night|week|month)|this\s+week|"
    r"(?:[0-9]+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|several|many|a\s+few|a\s+couple(?:\s+of)?)\s+"
    r"(?:days?|weeks?|months?)\s+ago)\b",
    re.IGNORECASE,
)
_CHEMO_RECENT_END_LEAD_RE = re.compile(
    r"(?:今天|昨天|前天|上周|本周|这周|最近|前几天|刚|刚刚"
    r"|[一二两三四五六1-6]\s*(?:天|周|个月)\s*前)"
    r"[^，。；]{0,6}?(?:化疗|放疗|靶向治疗|免疫治疗)(?:已经?|已)?\s*"
    r"(?:结束|完成|做完|停止)"
)
#: 既往用药（不含每天/长期等持续线索时）不是当前用药
_PAST_MEDICATION_PATTERN = re.compile(
    r"(?:以前|之前|曾经|曾|既往|过去)"
    r"[^，。；]{0,8}(?:服用|口服|吃|用|注射|打)"
    # 「十年前吃过/几年前服用过」：完成体语缀才按既往处理，
    # 「两年前开始吃」仍是当前用药
    r"|[0-9一二两三四五六七八九十半几]+\s*(?:天|周|个月|月|年)前"
    r"[^，。；]{0,8}(?:服用|口服|吃|用|注射|打)(?:过|了)"
    # 第192轮 [6]：去年/前年/上个月吃过华法林同样是既往用药，
    # 必须带完成体（去年开始吃仍是当前用药）
    r"|(?:去年|前年|上年|上个月|上月|上上个月)"
    r"[^，。；]{0,8}(?:服用|口服|吃|用|注射|打)(?:过|了)"
)
_CONTINUOUS_MEDICATION_PATTERN = re.compile(
    r"(?:每天|每日|天天|长期|一直|持续|规律|常年|多年|这半年|近半年|"
    r"几天|几日|几周|数天|数周|近期|这几天|最近|"
    r"一周|两周|[一二两三四五六七八九十0-9]+(?:天|周|个月)来?)"
)
#: 同一分句出现这些词时仍属当前用药（即使前半句提到以前）
_CURRENT_MEDICATION_CUE = re.compile(
    r"(?:现在|目前|还在|仍在|仍|继续|改为|换成)"
)
#: 「以前吃过，现在每天吃/目前一直服用」：药名之后的持续用药表述。
#: 吃饭类宾语排除；明确的其它药名由 _restart_names_other_medication 处理
_CONTINUATION_AFTER_PAST = re.compile(
    # 第194轮 [2]：裸「服」续用（还在服/仍在服/继续服）
    r"(?:还在服|仍在服|仍然服|继续服|还服|仍服)(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|(?:每天|每日|天天|一直|持续|规律|长期|常年|隔天|隔日|"
    r"每两天|每二天|每三天|每周|每星期|每礼拜)"
    r"(?:都|也|还|在|坚持|按医嘱|遵医嘱|按时)?"
    # 时段词（第一百四十九轮 [1]）
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前|饭前|饭后)?"
    r"(?:都|也|还|在)?"
    r"(?:吃|服用|口服|服|用)"
    r"(?!饭|菜|水果|东西|零食|早餐|午餐|晚餐|汤|粥|面)"
    # 「以前吃2mg，现在吃5mg/一片/改吃5mg/调到5mg」：剂量变更
    # 同样是当前续用；变更词本身可充当动词（第八十八轮）
    r"|(?:现在|目前|当前|如今)(?:也|都|又)?(?:在|还)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面)"
    r"|服用|口服|服药|用)(?:着|呢)?"
    r"|(?:现在|目前|如今)(?:每天|每日|仍|还)?\s*"
    r"(?:(?:改吃|改成|改为|改服|换吃|换成|换为|换服|调到|调成|加到|增加到|"
    r"减到)\s*)?"
    r"(?:(?:每天|每日|一天|一日|每晚|每早)(?:一次|1次)?\s*"
    r"(?:[，,；;]\s*每次)?\s*)?"
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前)?\s*"
    r"(?:(?:吃|服用|口服|用)\s*)?"
    r"(?:[0-9一二两三四五六七八九十半]+(?:\.[0-9]+)?"
    r"\s*(?:mg|毫克|g|克|片|粒|单位|iu|ug)|一片半?|半片|一片)"
)

def _chinese_restart_known_drug_fragment(text: str) -> str:
    """提取续用分句里点名的已知药名（还在用华法林）。

    远期停药短语只否定被停的药；同一分句里「还在用/继续吃 <另一种
    已知药>」时，该药名要保留为当前用药（第九十二轮 [3]）。
    """
    text = str(text or "")
    parts = []
    for match in _RESTART_OBJECT_RE.finditer(text):
        obj = re.split(
            r"[，。；,.!?！？\n和及与、]", match.group(1) or ""
        )[0].strip()
        obj = _strip_restart_dose_prefix(
            re.split(r"[，。；,.!?！？\n和及与、]", match.group(1) or "")[0]
        )
        obj = re.sub(r"(?:着|呢|啊|呀|吧|了|啦)+$", "", obj).strip()
        if not obj:
            continue
        tail_terms = [
            term for term in _OTHER_STOP_DRUG_TAILS if term in obj
        ]
        generic = _GENERIC_DRUG_NAME_RE.search(obj)
        if tail_terms or generic is not None:
            parts.append(obj)
    return "；".join(parts)


def _continuation_names_other_drug(
    text: str, current_clause: str
) -> bool:
    """剂量延续语（现在吃5mg…）的宾语是否是另一种药。

    延续语直接指向另一药（「现在吃5mg阿司匹林」）时不能据此把
    本分句的既往药判为仍在用；宾语是本分句的药名（「现在吃5mg
    华法林」）时仍算续用。
    """
    text = str(text or "")
    current = str(current_clause or "")
    for match in _CONTINUATION_AFTER_PAST.finditer(text):
        tail = re.split(
            r"[，。；,.!?！？\n]", text[match.end():], maxsplit=1
        )[0][:16]
        if not tail.strip():
            continue
        tail_terms = [
            term for term in _OTHER_STOP_DRUG_TAILS if term in tail
        ]
        if tail_terms and not any(term in current for term in tail_terms):
            return True
        generic = _GENERIC_DRUG_NAME_RE.search(tail)
        if generic and generic.group(0) not in current:
            return True
    return False


#: 「HIV 阴性」「艾滋病抗体阴性」是阴性结果，不代表当前免疫抑制
_NEGATIVE_TEST_SUFFIX = re.compile(
    r"\s*(?:抗体|抗原|检测|筛查|检查|结果)?\s*(?:为|呈|是)?\s*"
    r"(?:阴性|[（(]\s*[-－—]\s*[）)])"
)


_MED_USE_NEGATION_RE = re.compile(
    r"(?:没|没有|未|不|无需|不用)(?:再|在)?"
    r"(?:吃|服用|服|用|喝|注射|打|做|接受|进行|感染|得)(?:过|了)?"
    r"\s*$"
)
_MED_USE_STOP_SUFFIX_RE = re.compile(
    r"^[^，。；]{0,3}(?:我|本人)?(?:已经|已|刚|才)?"
    r"(?:不吃了|不再吃了|不用吃了"
    # 药名后置的否定：「华法林我没在吃/我没有在吃/没吃过」
    r"|没在吃|没在服用|没在吃药|不在吃|未在服用|未服用"
    r"|没有在吃|没有在服用|没有吃|没有服用|没吃过(?!量)"
    r"|没有用过|没用过|未服用过)"
    # 「还没吃完/没吃够」表示仍在服用，不是停药
    r"(?![完够满])"
)
#: 药名之后的既往用药：「华法林以前吃过」
_MED_USE_PAST_SUFFIX_RE = re.compile(
    r"^[^，。；]{0,3}(?:以前|之前|曾经|曾|既往|过去)\s*"
    r"(?:吃过|服用过|服过|用过)(?!量)"
)


def _active_term_mention(text: str, term: str) -> bool:
    """术语是否以非否定形式出现（"无化疗史""HIV阴性"不算当前状态）。"""
    start = text.find(term)
    while start != -1:
        prefix = _clause_prefix(text, start)
        suffix = text[start + len(term):start + len(term) + 16]
        # 单次漏服（我今天没吃 X）、未来停药计划（下周就不吃 X 了）
        # 与意图停药（打算不吃 X/准备不再化疗）仍处于用药状态：
        # 不能被「没吃/不吃/不再」当作否定
        window = text[max(0, start - 12):start + len(term) + 4]
        # 「华法林以前吃过，现在还在吃/每天吃」：药名之后的续用/持续
        # 用药分句说明仍是当前用药，不能被「以前吃过」判为既往
        continuation_window = text[start:start + len(term) + 40]
        after_term_window = text[start + len(term):start + len(term) + 40]
        continuation = bool(
            _RESTART_TEXT_RE.search(continuation_window)
            or _CONTINUATION_AFTER_PAST.search(continuation_window)
            # 「华法林，昨天停药了」：近期停药仍有抗凝作用
            or _RECENT_STOP_PATTERN.search(continuation_window)
            or _RECENT_NO_EAT_PATTERN.search(continuation_window)
        )
        if continuation and _restart_names_other_medication(
            continuation_window, text[max(0, start - 30):start]
        ):
            # 续用线索指向另一种药（以前吃华法林，现在每天吃阿司匹林）
            continuation = False
        continued_use = (
            _DOSE_MISSED_PATTERN.search(prefix) is not None
            # 「华法林今天没有吃」：漏服时间词写在药名之后同样是
            # 单次漏服，当前抗凝状态仍成立
            or _DOSE_MISSED_PATTERN.search(suffix) is not None
            # 「没吃华法林三天了」：漏服时长写在药名之后同样是
            # 单次漏服，当前抗凝状态仍成立（第九十四轮 [7]）；
            # 漏服宾语必须是本药，别药漏服不能复活本药
            # （第九十五轮 [16]）
            or _missed_dose_names_term(prefix + term + suffix, term)
            # 「昨天开始不吃华法林了」：近期停药仍按当前抗凝状态处理
            or _RECENT_NO_EAT_PATTERN.search(prefix) is not None
            or _RECENT_NO_EAT_PATTERN.search(suffix) is not None
            or _RECENT_NO_EAT_PATTERN.search(window) is not None
            or _FUTURE_STOP_PATTERN.search(prefix) is not None
            or _FUTURE_STOP_PATTERN.search(suffix) is not None
            or _FUTURE_STOP_PATTERN.search(window) is not None
            or _STOP_INTENT_PATTERN.search(window) is not None
            or continuation
            # 英文近期停药（I have not been taking warfarin for two
            # days）仍在抗凝窗口，与中文「停了两天」同口径
            # （第一百六十五轮 [4][6]）
            or (
                _EN_ACTIVE_NEGATION_RE.search(prefix) is not None
                and _EN_RECENT_STOP_WINDOW.search(
                    text[start + len(term): start + len(term) + 60]
                ) is not None
            )
        )
        negated = (
            not _TRIAGE_DOUBLE_NEGATION.search(prefix)
            and not continued_use
            and (
                _is_negated(prefix, suffix)
                or bool(
                    _NEGATIVE_TEST_SUFFIX.match(
                        text, start + len(term)
                    )
                )
                or _MED_USE_NEGATION_RE.search(prefix) is not None
                # 第193轮复核 [R3][R4]：英文否认/既往后同句出现绑定本药的
                # 明确续用（still take it now / still on it）仍按当前用药；
                # 对他药/裸 daily 的续用不算
                or (
                    _EN_ACTIVE_NEGATION_RE.search(prefix) is not None
                    and not _english_current_use_after_past(
                        continuation_window
                    )
                    and not (
                        _EN_NEVER_HABIT_PREFIX_RE.search(prefix) is not None
                        and _en_never_habit_condition(after_term_window)
                    )
                )
                # 第193轮 [14]：took warfarin last year / a year ago
                or (
                    _EN_PAST_USE_VERB_PREFIX_RE.search(prefix) is not None
                    and _EN_PAST_USE_SUFFIX_RE.search(suffix) is not None
                    and not _english_current_use_after_past(
                        continuation_window
                    )
                )
                or _MED_USE_STOP_SUFFIX_RE.search(suffix) is not None
                or _MED_USE_PAST_SUFFIX_RE.search(suffix) is not None
            )
        )
        if not negated:
            return True
        start = text.find(term, start + len(term))
    return False

_AGE_YEARS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:岁|周岁|years?|yrs?|y)", re.I)
_AGE_MONTHS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:个?月|months?|mos?)", re.I)
_AGE_DAYS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:天|日|days?)", re.I)
_AGE_BARE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")


def _flatten(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return "；".join(_flatten(item) for item in value)
    if isinstance(value, dict):
        return "；".join(f"{key}={_flatten(item)}" for key, item in value.items())
    return str(value).strip()


def _parse_age_months(age: Any) -> Optional[float]:
    """把常见年龄写法换算成月龄；无法识别时返回 None。"""
    text = _flatten(age).lower()
    if not text:
        return None
    if "新生儿" in text:
        return 0.0

    years = _AGE_YEARS.search(text)
    months = _AGE_MONTHS.search(text)
    days = _AGE_DAYS.search(text)
    total = 0.0
    if years:
        total += float(years.group(1)) * 12
    if months:
        total += float(months.group(1))
    if not years and not months and days:
        total += float(days.group(1)) / 30.44
    if not years and not months and not days:
        bare = _AGE_BARE.match(text)
        if bare:
            total = float(bare.group(1)) * 12
    return total if (years or months or days or _AGE_BARE.match(text)) else None


#: 「气温/水温/酒精度 38 度」不是体温
_NON_BODY_TEMPERATURE_WORDS = (
    "气温", "水温", "室温", "油温", "酒精度", "环境温度",
    "室外温度", "天气温度", "洗澡水", "洗澡", "房间", "空调",
    "白酒", "啤酒", "红酒", "喝酒",
)


def _burn_sense_near(text: str, start: int, end: int) -> bool:
    """「烧」是否烧灼/烧伤/烧煮语境而非发热。

    第一百四十七轮 [6][10] 只在「有点烧」分支排除了胃/咽喉等部位；
    持续发热（一直烧）与「烧起来」必须同口径（第一百四十八轮
    [11]）。
    """
    following = text[end:end + 1]
    if following in (
        "心", "灼", "烤", "开", "水", "油", "伤", "焦",
        "喉", "嗓", "菜", "饭", "纸", "煤", "热", "火", "香",
    ):
        return True
    before = text[max(0, start - 4):start]
    return re.search(
        r"(?:胃里|胃|食道|食管|上腹部|肚子|心口|咽部|剑突下|嗓子|"
        r"喉咙|喉|胸口|嘴里|舌|手臂|皮肤|伤口|菜|饭)$",
        before,
    ) is not None


def _fever_patient_evidence(text: str) -> bool:
    """发热词是否有患者语境/客观读数支撑（纯科普问句不算）。

    「发烧是什么病」「发烧是一种症状吗」在没有主体、读数或病程
    线索时按科普丢弃（第一百四十九轮 [6]）。
    """
    value = str(text or "")
    if _has_patient_subject(value):
        return True
    if TEMPERATURE_PATTERN.search(value) is not None:
        return True
    if any(marker in value for marker in _PATIENT_SUBJECT_MARKERS):
        return True
    if re.search(
        r"(?:婴儿|宝宝|孩子|小孩|新生儿|老人|患者)", value
    ) is not None:
        return True
    if re.search(
        r"(?:发烧|发热|低烧|高烧|烧)(?:了|啦)", value
    ) is not None:
        # 「发烧了是什么原因」是已发生事件（第一百五十轮 [3]）
        return True
    if re.search(
        # 治疗/病程线索：化疗后发烧/术后发热（第一百三十七轮 [2]、
        # 第一百四十九轮 [6]）
        r"(?:化疗|放疗|移植|手术|术后|出院|退烧|发热|发烧)"
        r"(?:后|之后|期间|中|第[0-9一二两三四五六七八九十]+天)",
        value,
    ) is not None:
        return True
    if _COURSE_MARKER_RE.search(value) is not None:
        return True
    if any(marker in value for marker in _COURSE_MARKERS):
        return True
    return False


def _has_fever(text: str) -> bool:
    # 持续发热口语形态：发热短语被后置否定后，「现在还在烧/一直没退」
    # 仍是当前发热（第一百三十七轮 [1]）
    for match in re.finditer(
        r"(?:还|还是|仍然|依然|一直|持续|继续)(?:在)?\s*"
        r"(?:发烧|发热|低烧|高烧|"
        r"烧(?!水|饭|菜|开|热|火|油|香|纸|煤|心|灼))"
        r"|(?:还|一直|持续|仍然|依然)没(?:有)?退(?:烧)?",
        text,
    ):
        if match.group(0).endswith("烧") and _burn_sense_near(
            text, match.start(), match.end()
        ):
            continue
        return True
    for match in re.finditer(
        # 口语发热：有点烧/体温偏高/体温有点高（排除烧心/烧灼等）
        r"体温\s*(?:有点|稍微|略微|比较)?\s*偏\s*高"
        r"|体温\s*(?:有点|稍微|略微|比较)\s*高"
        r"|(?:有点|稍微|有些|略微)\s*烧",
        text,
    ):
        if match.group(0).endswith("烧") and _burn_sense_near(
            text, match.start(), match.end()
        ):
            continue
        prefix = _clause_prefix(text, match.start())
        if _is_negated_with_trailing(
            prefix, _clause_suffix(text, match.end())
        ) or _trailing_negation_in_clause(text, match.end(), prefix):
            continue
        return True
    for term in FEVER_TERMS:
        start = text.find(term)
        while start != -1:
            prefix = _clause_prefix(text, start)
            stripped = prefix.rstrip()
            if stripped.endswith(
                ("不发", "没发", "没有发", "未发",
                 "也没有发", "也没有再发")
            ):
                # 「没有发烧，也没有发高烧」：同一分句里对其它发热词
                # 的否认同样生效
                start = text.find(term, start + len(term))
                continue
            if term == "烧起来" and _burn_sense_near(
                text, start, start + len(term)
            ):
                # 「胃里烧起来了」是烧灼感（第一百四十八轮 [11]）
                start = text.find(term, start + len(term))
                continue
            if term == "烧了" and (
                stripped.endswith("退")
                or stripped.endswith(("火", "燃烧"))
            ):
                # 「已经退烧了」「不发烧了」不是发热
                start = text.find(term, start + len(term))
                continue
            if term == "高热":
                following = text[start + len(term):start + len(term) + 1]
                if following in ("量", "能", "卡", "食", "饮", "效", "烹"):
                    # 「高热量/高热能」不是发热
                    start = text.find(term, start + len(term))
                    continue
            after = text[start + len(term):start + len(term) + 12]
            negative_prefix = (
                r"[^，。；！？\n]{0,4}?"
                r"(?:不到|没到|未到|没有?到|不足|未达|差一点|差点)"
            )
            duration_after = re.match(
                negative_prefix
                + r"\s*[0-9一二两三四五六七八九十]+\s*"
                r"(?:天|日|小时|周|个?月|年)",
                after,
            )
            if not duration_after:
                low_threshold = re.match(
                    negative_prefix
                    + r"\s*(?:3[0-7](?:\.\d+)?|38(?:\.0+)?)"
                    r"\s*(?:度|℃)?",
                    after,
                )
                if low_threshold:
                    # 「体温/发烧不到38度」：读数低于发热界才算无发热；
                    # 「没到39度/不到40度」仍可能是 38.x 的真实发热，
                    # 「不到一天/48小时」是病程时长（第八十三轮）
                    start = text.find(term, start + len(term))
                    continue
            if not _is_negated_with_trailing(
                prefix, _clause_suffix(text, start + len(term))
            ) and not _trailing_negation_in_clause(
                # 「发烧、咳嗽、胸痛都没有」：顿号枚举的整组后置否定
                # 同样覆盖发热词，与红旗短语路径同口径
                # （第一百零八轮 [6]）
                text, start + len(term), prefix,
            ):
                return True
            start = text.find(term, start + len(term))

    for match in TEMPERATURE_PATTERN.finditer(text):
        # 显式摄氏温度分支从数字开始；有发热语境的分支由上下文保证
        if match.group(0)[:1].isdigit():
            window = text[max(0, match.start() - 8):match.end() + 8]
            if any(word in window for word in _NON_BODY_TEMPERATURE_WORDS):
                continue
            recent = text[max(0, match.start() - 6):match.start()]
            if re.search(
                r"(?:不到|没到|未到|没有?到|不足|未达|差一点|差点)\s*$",
                recent,
            ):
                # 「没有到38度」：数字前紧跟阈值否定；读数本身 ≥38
                # 时（「没到39度」）仍是真实发热，不能跳过
                try:
                    reading_value = float(re.match(
                        r"[0-9]+(?:\.[0-9]+)?", match.group(0)
                    ).group(0))
                except (AttributeError, ValueError):
                    reading_value = 0.0
                if reading_value <= 38:
                    continue
        else:
            keyword = re.match(
                r"(?:体温|发烧|发热|高烧|低烧|烧到)", match.group(0)
            )
            bridge = match.group(0)[keyword.end():] if keyword else ""
            if re.search(
                r"(?:不到|没到|未到|没有?到|不足|未达|不是|差一点|差点)",
                bridge,
            ):
                # 「体温不到38度」：读数低于发热阈值才跳过；界限
                # ≥38（「没到39度」）仍按发热处理（第八十三轮）
                bridge_values = re.findall(
                    r"[0-9]+(?:\.[0-9]+)?", bridge
                )
                if not bridge_values or float(bridge_values[0]) <= 38:
                    continue
        prefix = _clause_prefix(text, match.start(), lookback=8)
        if not _is_negated_with_trailing(
            prefix, _clause_suffix(text, match.end())
        ):
            return True
    return False


def _active_medical_text(
    context: Dict[str, Any], child_patient: bool = False
) -> str:
    """拼接当前仍生效的病史与用药。

    按分句过滤家族史、他人病史、否定表述、过敏史以及已结束/已停用的
    治疗，避免把「父亲化疗」「未使用抗凝药」当作患者本人的高危状态。
    """
    raw = "；".join(
        part for part in (
            _flatten(context.get("history")).lower(),
            medication_context_text(context).lower(),
        ) if part
    )
    # 「大姨妈/姨妈」含家属称谓子串「妈」，会被家属分支整句丢弃；
    # 只在明确的月经线索下归一，亲戚义（姨妈在化疗/没来我家/打牌）
    # 保持原词让家属分句过滤生效（第一百零六/一百零七轮、第一百七十七
    # 轮 [2]、第一百七十八轮 [20]、第一百七十九轮 [1]）
    raw = _normalize_menstrual_nicknames(raw)
    # 小数剂量（2.5mg）里的句点不是分句边界：切断后剂量续用
    # 识别不到单位，会把当前用药误判为既往（第八十九轮）
    clauses = re.split(r"[，。；;,!?！？\n]|(?<!\d)\.|\.(?!\d)", raw)
    kept = []
    for index, clause in enumerate(clauses):
        clause = clause.strip()
        if not clause:
            continue
        if (
            not child_patient
            and _adult_bare_child_clause(clause)
            and not re.search(r"(?:出生|生下|产后|生完|生了)", clause)
            # 「孩子吃华法林，我也在吃」：后续分句的患者续用仍要
            # 计入本人用药（第一百三十一轮 [5]）
            and not _patient_continuation_ahead(clauses, index, clause)
        ):
            # 成人档案下「我的宝宝吃华法林/宝宝停药」是家属用药
            # （第一百三十轮 [15]）
            continue
        if any(marker in clause for marker in _FAMILY_HISTORY_MARKERS):
            receiver = (
                _search_child_patient_receiver(clause)
                if child_patient else None
            )
            if (
                child_patient
                and _CHILD_RELATIVE_RE.search(clause)
                and receiver is None
            ):
                # 「孩子爸爸/孩子奶奶」是家属定语，不是患儿本人
                # （第一百七十六轮 [11]）
                continue
            if receiver is not None:
                # 只保留受益动作之后的文本：受益动作之前的家属
                # 自身用药不能计入患儿（第一百七十七轮 [5]、
                # 复核 [11]）
                clause = clause[receiver.start():]
            # 病史提取不做宾语剥离：「陪我妈化疗/照顾我爸吃药」不是
            # 患者本人在用药
            stripped = _strip_family_narration(
                clause, allow_object=False
            ).strip()
            if stripped and not any(
                marker in stripped for marker in _FAMILY_HISTORY_MARKERS
            ):
                clause = stripped
            elif _FAMILY_CARE_RE.search(clause):
                # 「我陪我妈去化疗/我照顾我爸吃药」：治疗属于家属
                continue
            elif _has_patient_subject(clause) and not (
                not child_patient
                and _adult_bare_child_clause(clause)
            ):
                # 「我和我爸都吃华法林/都在化疗」：患者是并列主语，
                # 不能因为家属称谓整句丢弃；成人档案下「孩子在吃
                # 华法林」是家属，患儿档案由上方 child_patient 兜底
                # （第一百一十五轮 [12]）
                pass
            elif child_patient and not _CHILD_RELATIVE_RE.search(
                clause
            ) and any(
                term in clause for term in (
                    "儿子", "女儿", "我儿", "我女", "孩子", "宝宝", "娃",
                    "闺女",
                )
            ):
                # 患儿档案下家长口述「我儿子正在化疗/在吃华法林」：
                # 儿子/女儿指的就是当前患者本人
                pass
            elif _patient_continuation_ahead(clauses, index, clause):
                # 「我爸吃华法林，我也在吃」：后一分句患者本人续用
                # 同一药物/过敏原，家属分句里的药名不能整句丢弃
                pass
            else:
                continue
            # 家属宾语剥离后的「买/拿/取/配 + 药名」是替家人购药，
            # 不能当作患者本人在用
            if re.match(
                r"^\s*(?:去?药[店房])?(?:买|购买|拿|取|配|代买|帮买|购)",
                clause,
            ):
                continue
        if re.search(r"(?<!抗)过敏", clause):
            # 「肝素过敏/对华法林过敏」是过敏陈述，不是正在用药；
            # 只剥离过敏短语本身：同一分句里的其它状态（华法林每天
            # 一片/化疗期间/怀孕中期）继续参与判断，不能整句丢弃
            residue = re.sub(
                r"对[^，。；]{0,10}?(?:过敏|过敏史|过敏原|过敏反应)",
                "",
                clause,
            )
            if residue == clause:
                residue = re.sub(
                    r"[^，。；]{0,6}?(?:过敏|过敏史|过敏原|过敏反应)",
                    "",
                    clause,
                )
            residue = residue.strip(" ，,；")
            if not residue:
                continue
            clause = residue
        if _CHEMO_ENDED_RE.search(clause) and not _CURRENT_MEDICATION_CUE.search(
            clause
        ) and not re.search(
            r"(?:刚|刚刚|最近|这两天|这几天)\s*(?:结束|完成|做完)", clause
        ) and not _CHEMO_RECENT_END_RE.search(clause) and not (
            _CHEMO_RECENT_END_LEAD_RE.search(clause)
        ) and not _CHEMO_RECENT_END_EN_RE.search(clause):
            # 「化疗结束5年了/化疗已经结束了」不是当前免疫抑制；
            # 只剥离结束短语，同分句的其它当前状态（每天吃华法林/
            # 怀孕/长期激素）继续参与判断
            residue = _CHEMO_ENDED_RE.sub("", clause).strip(" ，,；")
            if not residue:
                continue
            clause = residue
        # 续用线索可能落在下一个分句（「华法林停了半年，最近又吃上了」）
        # 家属用药或换用其它药物的分句不能复活本句的既往药：
        # 「以前吃华法林，我爸还在吃华法林」「…现在还在吃阿司匹林」
        restart_parts = []
        # 「停了一年多，后来医生说可以吃，现在又吃上了」：续用
        # 可能隔着一两个原因/事件分句（第一百一十六轮 [2]）
        for follow in clauses[index + 1:index + 5]:
            follow = follow.strip()
            if not follow:
                continue
            if any(
                marker in follow
                for marker in _FAMILY_HISTORY_MARKERS
            ):
                explicit_family = re.search(
                    r"我(?:的)?(?:家(?:里)?(?:的)?)?(?:"
                    + _FAMILY_SUBJECT_NAMES
                    + r")",
                    follow,
                ) is not None
                postpartum_clause = re.search(
                    r"(?:生完|生了|生下|出生以后|出生后|满月|产后)",
                    follow,
                ) is not None
                if explicit_family or not (
                    postpartum_clause
                    or re.search(r"我|本人|患者|患儿", follow)
                ):
                    # 显式家属主语（我妈目前还在吃）跳过；「孩子出生后
                    # 吃上了」「生完孩子后又吃上了」是患者产后续用
                    # （第一百一十七轮 [6]、第一百一十八轮 [5][7]）
                    continue
            if _restart_names_other_medication(follow, clause):
                continue
            if _restart_object_non_medication(follow, clause):
                # 「现在用药膳调理」「现在也吃素」不是本药续用
                # （第一百一十八轮 [15]）
                continue
            restart_parts.append(follow)
        restart_window = "；".join(restart_parts)[:40]
        english_stopped = bool(
            _ENGLISH_NO_LONGER_RE.search(clause) is not None
            or _english_been_off_drug(clause)
            or (
                _ENGLISH_STOP_ACTIVE_RE.search(clause) is not None
                and _english_stop_names_drug(clause)
            )
            or (
                _ENGLISH_STOP_PASSIVE_RE.search(clause) is not None
                and _english_stop_names_drug(clause)
            )
        )
        if (
            english_stopped
            and _LONG_STOP_PATTERN.search(clause)
            and _ENGLISH_STOP_DURATION_RE.search(clause)
            and not _ENGLISH_RESTART_RE.search(clause)
            and not _ENGLISH_RESTART_RE.search(restart_window)
            and not _english_stop_continuation(clause)
            # 跨分句「…stopped, still taking it」：续用分句没有药名，
            # 但停药分句必须保留（第九十三轮 [1]）
            and not _english_stop_continuation(restart_window)
            and not _ENGLISH_NEGATED_STOP_RE.search(clause)
        ):
            # 英文远期停药（warfarin was stopped 2 years ago）与
            # 中文口径一致：要求明确时长，且「除华法林外没吃别的」
            # 「没有停用」仍按当前用药（第八十六/八十七轮）。停药
            # 只作用于被停的药：同分句「still taking 另一种在用药」
            # 的药名必须保留（第九十一轮 [1][2]）
            preserved = _english_still_known_drug_fragment(clause)
            if preserved:
                kept.append(preserved)
            continue
        if (
            _NEGATED_STOP_PATTERN.search(clause)
            or _STOP_INTENT_PATTERN.search(clause)
            or _STOP_QUESTION_PATTERN.search(clause)
            or _SWITCH_MEDICATION_PATTERN.search(clause)
            or _RECENT_STOP_PATTERN.search(clause)
            or _RECENT_NO_EAT_PATTERN.search(clause)
        ):
            # 「未停用华法林」「打算停用华法林」「停用旧药改用新药」
            # 「昨天停药」都表示当前仍有用药/抗凝作用，不能整句丢弃
            kept.append(clause)
            continue
        if _TRIAGE_DOUBLE_NEGATION.search(clause):
            # 「不得不吃/不能不吃华法林」= 仍在用药，不能被
            # 「不吃」子串当作停药
            kept.append(clause)
            continue
        dose_missed = bool(
            _DOSE_MISSED_PATTERN.search(clause)
            or _DOSE_MISSED_OBJECT_FIRST_RE.search(clause)
        )
        if (
            not dose_missed
            and re.search(
                r"(?:没吃|没有吃|未吃|没服用|未服用|没有服用|没服|未服|"
                r"没有服)",
                clause,
            )
        ):
            # 漏服时长落在下一分句（华法林没有吃，已经三天了）：
            # 仍处于用药/抗凝状态（第一百六十轮 [3]）
            for follow_clause in clauses[index + 1:index + 3]:
                if _DOSE_GAP_CLAUSE_RE.match(follow_clause.strip()):
                    dose_missed = True
                    break
        if dose_missed and _LONG_STOP_PATTERN.search(clause):
            # 同分句同时有远期停药与漏服：只有漏服对象是高风险药
            # 才保留，并且只保留漏服片段，不能把同句远期停药的
            # 他药一起复活（第九十五轮 [16]、第九十六轮 [6][11]）
            fragment = _missed_dose_high_risk_fragment(clause)
            if fragment:
                kept.append(fragment)
            continue
        if dose_missed:
            # 「华法林今天没吃」「没吃华法林三天了」是漏服：仍处于
            # 抗凝状态，不能按「没吃」整句丢弃
            kept.append(clause)
            continue
        if _FUTURE_STOP_PATTERN.search(clause):
            # 「下周就不吃华法林了」是未来的停药计划，当前仍在用药
            kept.append(clause)
            continue
        chinese_long_stop = bool(
            re.search(r"[一-鿿]", clause) is not None
            and _LONG_STOP_PATTERN.search(clause) is not None
            and not _RECENT_STOP_PATTERN.search(clause)
            and not _RECENT_NO_EAT_PATTERN.search(clause)
        )
        if (
            any(
                marker in clause
                for marker in _CONTEXT_INACTIVE_MARKERS
            )
            or _BARE_STOP_DURATION_RE.search(clause)
            or chinese_long_stop
        ):
            if chinese_long_stop:
                continued_fragment = _continued_after_long_stop(clause)
                if continued_fragment and not _continued_fragment_stopped(
                    continued_fragment, clauses, index
                ):
                    # 同句换用新抗凝/免疫抑制药：停药部分丢弃，
                    # 续用片段保留（第一百六十二轮 [1]）；新药随后
                    # 再次停用时不能复活（第一百六十三轮 [11]）
                    kept.append(continued_fragment)
                    continue
            diet_match = re.search(
                r"(?:不吃|没吃|没有吃|未吃|不再吃|没再吃)"
                r"([^，。；,.!?！？\n]{0,10})",
                clause,
            )
            diet_object = (
                diet_match.group(1).strip() if diet_match else ""
            )
            if (
                diet_object
                and not diet_object.startswith(
                    ("了", "啦", "啊", "呀", "完", "够", "满")
                )
                and not any(
                    word in diet_object
                    for word in (
                        "这个药", "这种药", "那种药", "那个药", "它",
                        *ANTICOAGULANT_TERMS, *IMMUNOSUPPRESSION_TERMS,
                    )
                )
                # 「半年前停华法林后没再吃药」：远期停药同句里的
                # 裸「药/药物/任何药/什么药」是停药而不是饮食忌口，
                # 不能按忌口剥掉否定词、把已停药物复活成在用
                # （第一百六十三轮 [3]）；「服用华法林期间不吃
                # 其他药」没有停药语境，仍按忌口剥离保留药名
                and not (chinese_long_stop and "药" in diet_object)
                and not _STOP_VERB_PATTERN.search(clause)
            ):
                # 「服用华法林期间不吃青菜」：否定的宾语是食物，
                # 不是药物本身，同句药名仍是当前用药。用「宾语里
                # 没有已知药名」判定，避免食物白名单永远漏项；
                # 同时剥离饮食限制短语，避免「华法林…没有吃青菜」
                # 被药名级否定规则当成停用
                cleaned_diet = (
                    clause[:diet_match.start()]
                    + clause[diet_match.end():]
                ).strip(" ，,；")
                if cleaned_diet:
                    kept.append(cleaned_diet)
                continue
            if _FINISHED_DOSE_RE.search(clause) and not (
                _long_stop_near(clauses, index)
                and not (
                    _RESTART_TEXT_RE.search(clause)
                    or _RESTART_TEXT_RE.search(restart_window)
                    or _CONTINUATION_AFTER_PAST.search(clause)
                    or _CONTINUATION_AFTER_PAST.search(restart_window)
                )
            ):
                # 「华法林还没吃完」说明仍在用药，不是停药；但同段
                # 消息已明确远期停药/结束治疗（停药半年、化疗结束
                # 五年）时，「没吃完」只是回顾药量，不能恢复用药语境；
                # 明确的续用表述（现在又在吃）仍优先保留
                kept.append(clause)
                continue
            if (
                _RESTART_TEXT_RE.search(clause)
                or _RESTART_TEXT_RE.search(restart_window)
                or _CONTINUATION_AFTER_PAST.search(clause)
                or _CONTINUATION_AFTER_PAST.search(restart_window)
                or _CHEMO_RECENT_END_RE.search(clause)
                or _CHEMO_RECENT_END_LEAD_RE.search(clause)
            ):
                # 「停了半年，最近又吃上了」：跨分句续用线索；
                # 「化疗结束后一周」：结束后仍处免疫抑制窗口。
                # 续用指向另一种已知药时只保留该药名，不能把整个
                # 停药分句（含被停药）当成当前用药（第九十二轮 [3]）
                if _restart_names_other_medication(
                    clause, clause
                ) or _restart_names_other_medication(
                    restart_window, clause
                ):
                    if _restart_object_non_medication(
                        clause, clause
                    ) or _restart_object_non_medication(
                        restart_window, clause
                    ):
                        # 明确在吃非药物对象（电脑/火锅/中药调理）：
                        # 不是本药续用，被停药仍是停用
                        # （第一百零二轮 [7][13]）
                        continue
                    fragment = _chinese_restart_known_drug_fragment(
                        clause + "；" + restart_window
                    )
                    if not fragment:
                        # 宾语前置（甲氨蝶呤还在服用）：补充提取；
                        # 仍无法归属时保留原分句，宁可误保留被停药
                        # 名也不能丢掉仍在服用的药物（第九十三轮 [4]）
                        before_text = clause + "；" + restart_window
                        for before in _RESTART_OBJECT_BEFORE_RE.finditer(
                            before_text
                        ):
                            obj = re.sub(
                                r"(?:这|那|个|种|些|药)+$", "",
                                before.group(1),
                            ).strip()
                            if not obj:
                                continue
                            if (
                                any(
                                    term in obj
                                    for term in _OTHER_STOP_DRUG_TAILS
                                )
                                or _GENERIC_DRUG_NAME_RE.search(obj)
                                is not None
                            ):
                                fragment = obj
                                break
                    if fragment:
                        kept.append(fragment)
                    else:
                        kept.append(clause)
                    continue
                kept.append(clause)
                continue
            # 数字与单位之间可能有空格（已停用 2 个月）：比对前去掉，
            # 避免同一语义因空格写法不同而整句丢弃（第一百零六轮 [1]）
            stop_clause_text = re.sub(
                r"(?<=[0-9])\s+(?=[个年月天周日])", "", clause
            )
            if (
                _STOP_VERB_PATTERN.search(clause)
                and not _LONG_STOP_PATTERN.search(stop_clause_text)
            ):
                # 没有明确远期时长的停药保守按仍有抗凝作用处理
                kept.append(clause)
            elif _LONG_STOP_PATTERN.search(stop_clause_text):
                # 同一分句里既有在用药物又有远期停药标注
                # （华法林 3mg 每日一次、阿司匹林（已停用两年））：
                # 只剔除被标注停药的分项，保留其余在用药物
                # （第一百零六轮 [1]）。
                # 「A、B都停了两年」是共享停药：动词作用于整个列表，
                # 首个药名不能按在用保留（第一百零七轮 [17]）
                shared_stop = re.search(
                    # 群标记必须带枚举/总括词（都/也/均/全都/都已…）：
                    # 裸「已停用」只是括号内单药标注，不是列表共享
                    r"(?:都|也|均|全都|都已|均已|也都)(?:已经)?\s*"
                    r"(?:停用了|停用|停药|停服|停止了|停掉了|停了|"
                    r"不吃了|不再吃了|不再服用了?|停止服用了?|"
                    r"停止使用了?)",
                    clause,
                )
                if shared_stop and re.search(
                    r"(?:还在|仍在|没停|未停|尚未|不能停)", clause
                ):
                    shared_stop = None
                if shared_stop is None:
                    residual_parts = []
                    pieces = [
                        piece.strip()
                        for piece in re.split(
                            r"[、,，和与及跟/＋]|\s+", clause
                        )
                    ]
                    bare_time_stop = re.compile(
                        r"^(?:[0-9一二两三四五六七八九十半几]+\s*"
                        r"(?:个)?\s*(?:多|半|来)?\s*"
                        r"(?:天|日|周|星期|个月|月|年)|半年|大半年|"
                        r"多年|好几年|好久|很久|数月|几个?月|"
                        r"一段时间|去年|前年|上个月|上周|最近)"
                        r"\s*(?:前|以来)?\s*(?:已|已经|都|早就)?\s*"
                        r"(?:停用了|停用|停药|停的|停了|停服|"
                        r"停止服用|不吃了)"
                    )
                    for piece_index, item in enumerate(pieces):
                        if not item:
                            continue
                        piece_stop = re.search(
                            r"[（(][^）)]{0,24}(?:已停用|已停药|已停服|"
                            r"停用|停药|停了|停的|停服|停止服用|不吃了)",
                            item,
                        )
                        if piece_stop is not None:
                            leading = item[: piece_stop.start()].strip()
                            if (
                                not leading
                                or _TRIAGE_DOSE_FRAGMENT_RE.match(
                                    leading
                                )
                                is not None
                                or re.match(
                                r"^[0-9一二两三四五六七八九十半几./]*"
                                r"\s*(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|"
                                r"mg|毫克|克|g|单位|iu|日|天|次|晚)?"
                                r"\s*(?:/\s*(?:日|天|次))?"
                                r"\s*(?:(?:每晚|每日|每天|一天|一日|每早|"
                                r"睡前|饭前|饭后|早上|晚上)"
                                r"(?:一次|两次|三次|1次|2次|3次)?|"
                                r"(?:qd|bid|tid|qn))?$",
                                leading,
                                re.IGNORECASE,
                                )
                            ):
                                # 「华法林 3mg（已停用两年）」：标注挂在
                                # 剂量片段上，剔除前一药名
                                # （第一百一十九轮 [4]）
                                if residual_parts:
                                    residual_parts.pop()
                                continue
                        if (
                            _STOP_VERB_PATTERN.search(item)
                            or _LONG_STOP_PATTERN.search(item)
                        ):
                            if (
                                _VERB_FIRST_STOP_TAIL_RE.match(item)
                                and not _RECENT_STOP_PATTERN.search(item)
                                and not _RECENT_NO_EAT_PATTERN.search(item)
                                and residual_parts
                            ):
                                prev_piece = (
                                    pieces[piece_index - 1]
                                    if piece_index else ""
                                )
                                if _TRIAGE_DOSE_FRAGMENT_RE.match(
                                    prev_piece
                                ) or any(
                                    term in prev_piece
                                    for term in _OTHER_STOP_DRUG_TAILS
                                ):
                                    # 「华法林 已停用两年」：停药片归属
                                    # 前一项药名（第一百二十七轮 [3]）
                                    residual_parts.pop()
                            continue
                        following = (
                            pieces[piece_index + 1]
                            if piece_index + 1 < len(pieces) else ""
                        )
                        if following and bare_time_stop.match(following):
                            # 「阿司匹林 两个月前已停用」：空格后的
                            # 时长+停药归属于前一项药名，一起剔除
                            continue
                        if (
                            following
                            and _VERB_FIRST_STOP_TAIL_RE.match(following)
                            and not _RECENT_STOP_PATTERN.search(following)
                            and not _RECENT_NO_EAT_PATTERN.search(following)
                            and _TRIAGE_DOSE_FRAGMENT_RE.match(item)
                        ):
                            # 「华法林 3mg 已停用两年」：剂量片后的停药
                            # 归属于前一项药名（第一百二十七轮 [3]）
                            if residual_parts:
                                residual_parts.pop()
                            continue
                        # 只有确含药名证据的分项才保留
                        # （「和/与/空格」连接与剂量片段拆分后的
                        # 碎词不进入在用药物文本）（第一百零七轮 [6]）
                        if not (
                            any(
                                term in item
                                for term in _OTHER_STOP_DRUG_TAILS
                            )
                            or _GENERIC_DRUG_NAME_RE.search(item)
                            or _MED_CATEGORY_RE.search(item)
                            or _BRAND_DRUG_NAME_RE.search(item)
                            or _names_known_group_drug(item)
                        ):
                            continue
                        residual_parts.append(item)
                    if residual_parts:
                        kept.append("、".join(residual_parts))
                    tail_after_stop = re.search(
                        r"(?:周|星期|个月|月|年)"
                        r"[^，。；]{0,6}?(?:后|以后|之后)(.+)$",
                        clause,
                    )
                    if tail_after_stop is not None:
                        tail_text = tail_after_stop.group(1).strip(
                            " ，,、"
                        )
                        if (
                            tail_text
                            and not _STOP_VERB_PATTERN.search(tail_text)
                            and (
                                any(
                                    term in tail_text
                                    for term in PREGNANCY_TERMS
                                )
                                or "怀孕" in tail_text
                                or any(
                                    term in tail_text
                                    for term in IMMUNOSUPPRESSION_TERMS
                                )
                                or re.search(
                                    r"(?:改成|改为|换成|换用|换吃|改用|"
                                    # 改服/换服/换为与换药动词同口径
                                    # （第一百六十三轮 [2]）
                                    r"改服|换服|换为|"
                                    r"开始吃|开始服|加用)",
                                    tail_text,
                                ) is not None
                            )
                        ):
                            # 停药标注只移除被停药名：同句的现孕/换用新药
                            # 仍是当前状态（第一百二十一轮 [1]）
                            kept.append(tail_text)
            continue
        if (
            _PAST_MEDICATION_PATTERN.search(clause)
            and not _CONTINUOUS_MEDICATION_PATTERN.search(clause)
            and not _CURRENT_MEDICATION_CUE.search(clause)
        ):
            # 「以前吃华法林」是既往用药；含近期时长、「现在还在吃」
            # 或后续分句出现续用/持续用药线索（现在每天吃）时仍属
            # 当前用药
            follow_stop_window = "；".join(
                candidate.strip()
                for candidate in clauses[index + 1:index + 3]
                if candidate.strip()
                and not any(
                    marker in candidate
                    for marker in _FAMILY_HISTORY_MARKERS
                )
            )[:60]
            if (
                (
                    _RESTART_TEXT_RE.search(clause)
                    and not _continuation_names_other_drug(
                        clause, clause
                    )
                )
                or (
                    _RESTART_TEXT_RE.search(restart_window)
                    and not _continuation_names_other_drug(
                        restart_window, clause
                    )
                )
                or (
                    _CONTINUATION_AFTER_PAST.search(clause)
                    and not _continuation_names_other_drug(
                        clause, clause
                    )
                )
                or (
                    _CONTINUATION_AFTER_PAST.search(restart_window)
                    and not _continuation_names_other_drug(
                        restart_window, clause
                    )
                )
                # 「我之前吃华法林，昨天停药了」：近期停药仍处抗凝状态，
                # 保留药名分句供 _active_term_mention 关联
                or _RECENT_STOP_PATTERN.search(follow_stop_window)
                or _RECENT_NO_EAT_PATTERN.search(follow_stop_window)
            ):
                kept.append(clause)
            continue
        next_stop_index = 0
        for pos in range(index + 1, len(clauses)):
            candidate_clause = clauses[pos].strip()
            if not candidate_clause:
                continue
            if (
                _LONG_STOP_PATTERN.search(candidate_clause)
                or _LONG_ENDED_TREATMENT_RE.search(candidate_clause)
            ):
                next_stop_index = pos
                break
            if _clause_names_other_drug(candidate_clause):
                # 中间还有另一条用药分句（含家属的药分句/类别词/
                # 「奥美拉唑吃了两年」式动作宾语）：远期停药更可能指
                # 它，本分句必须先于那条记录处理。裸动词（胃不舒服/
                # 打了点滴/用着不舒服）不算（第八十一/八十二轮）
                break
        if next_stop_index:
            stop_clause = clauses[next_stop_index].strip()
            if _LONG_STOP_PATTERN.search(stop_clause):
                attributable = _long_stop_targets_clause(clause)
            else:
                # 「化疗结束5年了」只能归因到化疗/免疫抑制类药名，
                # 华法林等无关在用药物必须保留（第七十九轮）
                attributable = _ended_treatment_targets_clause(clause)
            if (
                attributable
                and not _stop_clause_names_other_drug(
                    stop_clause, clause
                )
                and not _RESTART_TEXT_RE.search(clause)
                and not _RESTART_TEXT_RE.search(restart_window)
            ):
                residual_clause = _residual_active_clause(
                    clause, _stop_clause_drug_token(stop_clause)
                )
                if residual_clause:
                    # 多药列表只停其中一项时保留其余在用药物
                    # （第一百四十二轮 [1]）
                    kept.append(residual_clause)
                elif _NON_DRUG_STOP_RE.search(stop_clause):
                    # 停药分句点的是饮酒/吸烟等生活方式对象：保守保留
                    # 整句在用药物，宁误保留勿丢掉抗凝状态
                    # （第一百四十四轮 [3]）
                    kept.append(clause)
                # 「华法林吃了三年，去年胃出血，停了一年多了」：本句
                # 是停药分句之前最近的一条药名分句时，药名不能继续
                # 算作当前用药。只看最近一条药名分句，避免把孕期/
                # 免疫状态/结构化在用药物等无关分句删掉（第七十八/
                # 七十九轮）
                continue
        kept.append(clause)
    # 用分句标点拼接：术语匹配的前缀不能跨过分句边界，
    # 否则上一个分句结尾的「无」会否定下一段的真实病史
    return "；".join(kept)


#: 家属只是叙述者/提醒者时的框架（「我妈说我头撞到门框」
#: 「我爸让我吃华法林」）：剥离后仍是患者本人的表述
_FAMILY_NARRATION_RE = re.compile(
    r"(?:他|她)?\s*(?:刚才|刚刚|当时|今天|昨天|在旁)?\s*"
    r"(?:说|告诉|讲|提醒|让|叫|喊|看到|看见|发现|扶着?|带着?|"
    r"陪着?|送|抱|背)"
)
#: 家属作宾语的动作（「我扶我爸起来时头撞到」「照顾我妈时摔到头」
#: 「给我爸拿药时头撞到柜子」）：患者是动作主语，家属只是宾语
_FAMILY_OBJECT_RE = re.compile(
    r"(?:照顾|搀扶|扶着?|带着?|陪着?|送|背|抱|帮|给|替|喂|接|"
    r"看望|看看|叫醒|抱起|搀着?)\s*(?:了|着)?\s*(?:我|本人|自己)?\s*$"
)
#: 叙述框架后的患者主体（家属转述患者/宝宝的症状）
_PATIENT_SUBJECT_SAFE = (
    "本人", "宝宝", "孩子", "婴儿", "幼儿", "患儿", "患者",
    "小孩", "儿童", "新生儿", "小儿",
)


_ADULT_CHILD_TERMS = (
    "孩子", "小孩", "宝宝", "娃", "大宝", "二宝",
)
#: 孩子称谓前允许的时间/程度铺垫（「今天孩子发烧」「最近宝宝咳嗽」）
_ADULT_CHILD_SUBJECT_PREFIX_RE = re.compile(
    r"^\s*(?:(?:今天|今日|昨天|昨晚|昨夜|前天|大前天|明天|"
    r"(?:上|这|本)?周[一二三四五六日天]|周末|上周末|"
    r"早上|上午|中午|下午|晚上|夜里|半夜|深夜|傍晚|清晨|"
    r"凌晨|一大早|睡前|今早|今晨|"
    r"[0-9一二两三四五六七八九十]+点(?:多|半)?|"
    r"(?:上|这|本)周|去年|前年|上个月|上月|"
    r"那天(?:晚上)?|吃饭时|吃早饭|吃午饭|吃晚饭|"
    r"(?:[0-9一二两三四五六七八九十]+|多|几)(?:个)?(?:多)?(?:月|年)(?:前)?|"
    r"[0-9一二两三四五六七八九十半几]+(?:个)?"
    r"(?:分钟|小时|钟头|天|周|星期)(?:以前|前)?|"
    r"刚起床|刚醒|醒来|"
    r"(?:早|午|晚)?饭(?:后|前)|"
    r"刚才|刚刚|最近|近来|近期|这几天|这两天|最近几天)"
    r"(?:起来|醒来)?(?:发现|看到|看见)?"
    r"(?:的|这|那)?\s*[，,]?\s*)*$"
)
#: 「我的宝宝/我家孩子」等定语前缀同样是家属
_ADULT_CHILD_POSSESSIVE_RE = re.compile(
    r"(?:我|俺)(?:的)?(?:家(?:里)?(?:的)?)?\s*$"
)


def _adult_bare_child_clause(clause: str) -> bool:
    """成人档案下以「孩子/孩子」为主语的家属分句。

    只在孩子称谓作分句主语（「孩子发烧」「我的宝宝咳嗽」
    「今天孩子头磕到桌角」）时成立；「哄孩子时头撞到柜子」
    「带孩子/给孩子喂奶」这类患者本人作动作主语的照护语境
    仍属于患者（第一百三十轮 [1][5][15]）。
    """
    text = clause.strip()
    if not text:
        return False
    if any(term in text for term in ("本人", "患者", "患儿")):
        return False
    # 剥离「我的宝宝/我家孩子/我孩子」等定语前缀后，句子里仍有独立
    # 的「我」则是并列/患者主语（我和孩子都吃华法林）
    text = re.sub(
        r"(?:我|俺)(?:的)?(?:家(?:里)?(?:的)?)?\s*"
        r"(?=(?:孩子|小孩|宝宝|娃|大宝|二宝))",
        "",
        text,
    )
    if "我" in text:
        return False
    for term in _ADULT_CHILD_TERMS:
        start = text.find(term)
        while start != -1:
            before = text[:start]
            if _ADULT_CHILD_SUBJECT_PREFIX_RE.match(before) or (
                _ADULT_CHILD_POSSESSIVE_RE.search(before)
            ):
                return True
            start = text.find(term, start + len(term))
    return False


def _strip_family_narration(
    clause: str, allow_object: bool = True
) -> str:
    """家属称谓只是叙述者时剥离框架，保留患者本人的表述。

    「我妈说我今天头撞到门框」→「今天头撞到门框」；
    「我爸让我吃华法林」→「吃华法林」。家属本人作主语
    （「我爸吃华法林」「我爸撞到头」）时原样返回，由调用方过滤。
    """
    if not any(marker in clause for marker in _FAMILY_HISTORY_MARKERS):
        return clause
    for marker in _FAMILY_HISTORY_MARKERS:
        start = clause.find(marker)
        while start != -1:
            tail = clause[start + len(marker):]
            verb = _FAMILY_NARRATION_RE.match(tail)
            if verb:
                rest = tail[verb.end():]
                pos = rest.find("我")
                if pos != -1:
                    remainder = rest[pos + 1:].lstrip("，,、 的")
                    if remainder:
                        return remainder
                # 家属转述的宾语是宝宝/孩子/患者本人
                for subject in _PATIENT_SUBJECT_SAFE:
                    pos = rest.find(subject)
                    if pos != -1:
                        remainder = rest[pos:].lstrip("，,、 的")
                        if remainder:
                            return remainder
            prefix = clause[:start]
            if allow_object and _FAMILY_OBJECT_RE.search(prefix):
                remainder = clause[start + len(marker):]
                # 宾语结构后若出现「他/她」另一主体，不能算到患者头上
                if remainder and "他" not in remainder and "她" not in remainder:
                    return remainder.lstrip("，,、 的")
            start = clause.find(marker, start + len(marker))
    return clause


#: 第188轮 [1]：家属是施事（被我妈撞到头）或陪同者（和儿子玩时头撞到墙）
#: 而受伤主体仍是患者本人的分句。施事/陪同者前不得另有家属称谓
#: （「我爸被我妈撞到头」受伤的是爸爸）。
_FAMILY_NAME_ALT = "|".join(
    re.escape(marker)
    for marker in sorted(_FAMILY_HISTORY_MARKERS, key=len, reverse=True)
)
_FAMILY_PASSIVE_INJURY_RE = re.compile(
    r"被(?:我|俺)?(?:的)?(?:" + _FAMILY_NAME_ALT + r")(?:给|把)?\s*"
    # 第189轮 [1]：家属称谓与撞击动词之间允许常见状语/工具成分
    # （被我妈不小心撞到头/用手机砸到头/从后面撞到头/猛地撞到头）；
    # 第189轮 [5]：被儿子传染/感染同样把症状算到患者本人
    # 第189轮复核 [2][9]：修饰语改为定长可选、工具窗排除用/拿并限
    # 4 字，避免吞入后文家属主语与嵌套量词回溯（ReDoS）
    # 第190轮 [2]：状语与工具可任意顺序最多 3 段（被我妈拿手机
    # 不小心砸到头），每段仍定长，工具窗仍限 4 字
    r"(?:(?:不小心|一下|猛地|狠狠地?|从后面|从侧面|从旁边|推倒|"
    r"(?:用|拿)[^，。；用拿]{0,4})\s*){0,3}"
    r"(?:撞|磕|砸|打|推|踢|碰|扇|抡|揍|踩|踹|抓|挠|传染|感染)"
)
_FAMILY_COMPANION_RE = re.compile(
    r"(?:和|跟|与)(?:我|俺)?(?:的)?(?:" + _FAMILY_NAME_ALT + r")"
    r"(?:一起|一块儿?|一块)?\s*"
    # 第190轮 [2]：补齐打篮球/打架/摔跤/吵了一架等陪同活动
    r"(?:玩|玩闹|玩耍|打闹|打架|打篮球|打羽毛球|打乒乓球|打排球|"
    r"打网球|打牌|打球|踢足球|踢球|摔跤|吵架|吵了一?架|争执|"
    r"追逐|追跑|跑步|散步|骑车|运动|锻炼|健身|游泳|爬山|跳舞|"
    r"聊天|说话|吃饭|睡觉|走路)"
)


def _family_injury_patient_clause(clause: str) -> bool:
    """第188轮 [1]：家属作施事/陪同者、患者本人（或省略主语）受伤的分句。"""
    for pattern in (_FAMILY_PASSIVE_INJURY_RE, _FAMILY_COMPANION_RE):
        for match in pattern.finditer(clause):
            before = clause[:match.start()]
            if any(marker in before for marker in _FAMILY_HISTORY_MARKERS):
                # 施事/陪同者之前已有家属主体（我爸被我妈撞到）
                continue
            # 第189轮复核 [2]：匹配段内部（除施事/陪同家属本身）不得
            # 再出现另一家属称谓（被我妈拿走手机后我爸撞到头）
            matched_text = match.group(0)
            earliest_pos = -1
            earliest_marker = ""
            for marker in _FAMILY_HISTORY_MARKERS:
                pos = matched_text.find(marker)
                if pos != -1 and (
                    earliest_pos == -1
                    or pos < earliest_pos
                    or (pos == earliest_pos and len(marker) > len(earliest_marker))
                ):
                    earliest_pos = pos
                    earliest_marker = marker
            if earliest_pos != -1:
                stripped_match = (
                    matched_text[:earliest_pos]
                    + matched_text[earliest_pos + len(earliest_marker):]
                )
                if any(
                    marker in stripped_match
                    for marker in _FAMILY_HISTORY_MARKERS
                ):
                    continue
            rest = clause[match.end():]
            if not any(marker in rest for marker in _FAMILY_HISTORY_MARKERS):
                # 第190轮复核 [7][12]：匹配后的受伤主语是第三人称
                # 「他/她」且没有患者主语时，受伤的是家属而不是患者；
                # 第191轮 [7]：必须是他/她作受伤主语（「时他头撞到墙/
                # 她摔到头」），不能命中间段的「其他球员/他的头」等
                # 非主语用法，否则患者本人受伤分句被整句丢弃
                if re.match(
                    r"^[，,、\s]*(?:(?:的?时候|时|以后|之后|后|"
                    r"不小心|一下|猛地|突然)\s*)*"
                    r"(?<!其)[他她](?!们|人|俩)"
                    r"(?=[^，。；,.!?！？\n]{0,8}?(?:撞|磕|砸|打|推|"
                    r"踢|碰|扇|抡|揍|踩|踹|抓|挠|摔|跌|倒|滑|伤|"
                    r"破|肿|出血|起|包|挨|夹|晕|昏|吐|青|淤))",
                    rest,
                ) and not re.search(
                    r"(?:我|本人|患者|自己|宝宝|孩子)", rest
                ):
                    continue
                return True
    return False


def _context_child_patient(context: Any) -> bool:
    """当前档案是否是儿童/婴幼儿（家属称谓在此语境下指患者本人）。

    档案未填年龄时按未知处理：宁可把「我儿子发烧」算到患者头上
    触发安全网，也不能在患儿档案下静默丢弃急症描述；明确成年
    （≥18 岁）的档案仍保持「我爸/我妈」等家属分句的排除口径。
    """
    if not isinstance(context, dict):
        return True
    months = _parse_age_months(context.get("age"))
    return months is None or months < 216


def _patient_only_text(
    text: str, child_patient: bool = False
) -> str:
    """拼接只属于患者本人的分句（家属作主语的分句丢弃）。"""
    kept = []
    # 小数点不是分句边界：「38.5度」不能被拆成「38」「5度」，
    # 否则体温规则看不到完整读数
    for clause in re.split(
        r"[，。；;！!？?\n]|,(?![0-9])|[.](?![0-9])|(?<![0-9])[.]",
        str(text or ""),
    ):
        clause = clause.strip()
        if not clause:
            continue
        if any(marker in clause for marker in _FAMILY_HISTORY_MARKERS):
            stripped = _strip_family_narration(
                clause, allow_object=False
            ).strip()
            if stripped and not any(
                marker in stripped for marker in _FAMILY_HISTORY_MARKERS
            ):
                clause = stripped
            elif _FAMILY_CARE_RE.search(clause):
                # 「我陪我妈去化疗」：不是患者本人的治疗；但同一分句
                # 若在描述患者本人的发热/症状（我照顾我爸时发烧），
                # 不能整句丢弃
                if not (
                    _has_fever(clause)
                    or TEMPERATURE_PATTERN.search(clause) is not None
                    or any(
                        term in clause for term in _NEGATED_SYMPTOM_TERMS
                    )
                ):
                    continue
            elif _has_patient_subject(clause):
                # 「我妈说宝宝发烧」「我和我爸都发烧」：句中有明确的
                # 患者主体，不能因为家属称谓整句丢弃
                pass
            elif _family_injury_patient_clause(clause):
                # 第189轮 [5]：家属是施事/陪同者（和外婆玩时发烧了 /
                # 被儿子传染发烧了），患者本人仍是症状主体
                pass
            elif child_patient and not _CHILD_RELATIVE_RE.search(
                clause
            ) and any(
                term in clause for term in (
                    "儿子", "女儿", "我儿", "我女", "孩子", "宝宝", "娃",
                    "闺女",
                )
            ):
                # 患儿档案下家长口述「我儿子今天发烧」：儿子/女儿
                # 指的就是当前患者本人
                pass
            else:
                continue
        if not child_patient and _adult_bare_child_clause(clause):
            # 成人档案下「孩子头磕到桌角/孩子发烧」是家属描述
            # （第一百二十九轮 [6]）
            continue
        kept.append(clause)
    return "；".join(kept)


_FAMILY_POSSESSIVE_RE = re.compile(
    r"(?:爸|妈|父亲|母亲|老公|老婆|爱人|老伴|爷爷|奶奶|外公|外婆|"
    r"姥姥|姥爷|哥哥|姐姐|弟弟|妹妹|儿子|女儿|家人|亲属)"
    r"[^，。；]{0,4}(?:是|作为|当|这个|那个|一位|一名)"
    r"[^，。；]{0,6}\s*$"
)
#: 「陪/照顾/送/喂家属」结构：治疗属于家属，不能算患者本人
_FAMILY_CARE_RE = re.compile(
    r"(?:陪|送|照顾|搀扶|扶着?|带着?|喂|帮|替|给)(?:着|了)?"
    r"(?:我|他|她)?"
    r"(?:爸|妈|父亲|母亲|老公|老婆|爱人|老伴|爷爷|奶奶|外公|外婆|"
    r"姥姥|姥爷|哥哥|姐姐|弟弟|妹妹|儿子|女儿|家人|亲属)"
)


#: 「孩子爸爸/孩子他爸/孩子奶奶」是家属定语，不是患儿本人
#: （第一百七十六轮 [11]）
_CHILD_RELATIVE_RE = re.compile(
    r"孩子(?:他)?(?:爸|妈)|孩子的(?:爸爸|妈妈)|"
    r"孩子(?:爷爷|奶奶|外婆|外公|姥爷|姥姥)"
)


#: 家属分句里的「给他/喂孩子」结构：药是喂给患儿本人的，
#: 不能按家属自身用药整句丢弃。否定受益（不让他吃/让他别吃）
#: 与家属称谓宾语（给他爸/让他父亲/哄他弟弟）不算患儿服药
#: （第一百七十七轮 [5]、复核 [2][12]）
_CHILD_PATIENT_RECEIVER_RE = re.compile(
    # 第181轮 [8]：单字「不」否定改在 _search_child_patient_receiver 中
    # 按「裸双否定（不得不/不能不/不会不/不敢不/不可不/不是不）放行」
    # 判断，原定长 (?<!不) 会把「不得不给他/不能不喂孩子」直接挡掉
    r"(?<!没)(?<!没有)(?<!别)(?<!未)"
    # 两字及以上否定前缀（不能/不要/不可以/不准/禁止/拒绝…）同样
    # 是「否定受益」，不能把家属不让孩子吃药的句子算成患儿用药
    # （第一百七十八轮 [7][10]）
    r"(?<!不能)(?<!不要)(?<!不可)(?<!不可以)(?<!不准)(?<!不许)"
    r"(?<!禁止)(?<!拒绝)(?<!没法)(?<!无法)(?<!不会)(?<!不肯)"
    r"(?<!不愿)(?<!无须)(?<!不用)(?<!不需要)"
    r"(?:给|喂|让|叫|哄|帮)(?:他|她|孩子|宝宝|娃|患儿|"
    r"儿子|女儿|我儿|我女)"
    r"(?!别|不要|不能|不可以|不准|莫|勿|"
    r"[爸妈]|他[爸妈]|爷爷|奶奶|外婆|外公|姥爷|姥姥|"
    r"父亲|母亲|爹|娘|舅舅|舅妈|姑姑|姑父|叔叔|婶|阿姨|"
    r"哥哥|姐姐|弟弟|妹妹|孙子|孙女|外孙|"
    r"的?(?:爸爸|妈妈|父亲|母亲))"
)
#: 受益动词之前的否定短语（兼顾情态/短修饰插入）：不能/不要/不应该/
#: 不建议/没必要/没敢/不同意…（第一百七十九轮 [5][20]）。
#: 「不」「没」「别」只与闭集搭配：不能把「不小心/好不容易/不停地/
#: 不得已/特别」误当否定（第一百七十九轮复核 [2]）。
#: 第180轮 [2][18]：双重否定（不得不先/不能不直接）不算否定受益；
#: 补「没来得及/来不及/没顾上/顾不上/没时间/没想起来/暂停」等
_CHILD_RECEIVER_NEG_PREFIX_RE = re.compile(
    r"(?<!不得)(?<!不能)(?<!不会)(?<!不敢)(?<!不可)(?<!不是)(?<!并非)"
    r"(?<!未必)(?<!决不)(?<!绝不)"
    r"(?:"
    r"不(?:能|要|可(?:以)?|准|许|应(?:该|当)?|该|必(?:要|须)?|"
    r"用|需|会|肯|愿|同意|建议|适(?:宜|合)|让|给|喂|叫|哄|帮|"
    r"打算|准备|愿意|敢|想)?"
    r"|没(?:有|必?要|法|敢|让|给|喂|叫|哄|帮|想|打算|准备|用|"
    r"来得及|顾上|时间|空|想起来)?"
    r"|来不及|顾不上|暂停|(?<!特)别|勿|未|莫|禁止|拒绝|无法|没法|"
    r"无须|无需|忘记|忘了|懒得|舍不得|请勿|不必"
    r")"
    # 第182轮 [18]：否定短语与受益动词之间可插入短时间/频次副词
    # （不要今天给他喂/不建议现在给他吃/不敢今晚给他喂）
    r"(?:(?:随便|赶紧|马上|立刻|急着|着急|轻易|擅自|私自|直接|"
    r"强行|硬要|自己|愿意|准备|打算|乱|再|先|"
    r"今天|今晚|今早|今晨|明天|现在|目前|眼下|这次|这回|暂时|临时|"
    r"平时|平常|一直|一会儿|等会|待会)){0,3}$"
)


#: 第181轮 [8]：紧邻受益动词的单字「不」只有在裸双否定（不得不/
#: 不能不/不会不/不敢不/不可不/不是不/并非不）结尾时才不算否定受益
_CHILD_RECEIVER_DOUBLE_NEG_RE = re.compile(
    r"(?:不得不|不能不|不会不|不敢不|不可不|不是不|并非不)$"
)


def _search_child_patient_receiver(text: str):
    """找到患儿受益动词，且其前没有整段否定短语。"""
    for match in _CHILD_PATIENT_RECEIVER_RE.finditer(text):
        before = text[:match.start()]
        if before.endswith("不") and not (
            _CHILD_RECEIVER_DOUBLE_NEG_RE.search(before)
        ):
            continue
        if _CHILD_RECEIVER_NEG_PREFIX_RE.search(before):
            continue
        return match
    return None


def _has_patient_subject(clause: str) -> bool:
    """分句里是否有不依附家属称谓的患者主体。"""
    for subject in _PATIENT_SUBJECT_SAFE:
        start = clause.find(subject)
        while start != -1:
            before = clause[:start]
            if _FAMILY_POSSESSIVE_RE.search(before):
                # 「我爸是化疗患者」：患者一词修饰的是家属
                start = clause.find(subject, start + len(subject))
                continue
            if subject in ("孩子", "宝宝", "娃", "老人") and re.search(
                r"(?:我|他|她)(?:的)?(?:家(?:里)?(?:的)?)?\s*$",
                before,
            ):
                # 「我家孩子/我家宝宝」是家属，不是档案患者本人
                start = clause.find(subject, start + len(subject))
                continue
            return True
    # 裸「我」不能是家属称谓的一部分（我爸/我妈/我儿子…）；
    # 「的」同样要检查（我的父亲/我的妈妈）：父亲等词在「的」之后
    # 时仍是家属，整句不能按患者本人用药（第一百零四轮 [7]）。
    # 称谓表与 _FAMILY_HISTORY_MARKERS/_PATIENT_SUBJECT_MARKERS 对齐：
    # 岳父/岳母/公公/婆婆/孙子/外甥/闺女等同样是家属（第一百零五轮 [6]）
    return re.search(
        r"我(?!的?(?:爸|妈|父母|父|母|爷|奶|外公|外婆|姥姥|姥爷|哥|姐|弟|妹|"
        r"大哥|大姐|小弟|小妹|大嫂|大伯|伯父|姑父|姨夫|表哥|表姐|"
        r"堂哥|堂弟|表弟|表妹|堂姐|堂妹|表嫂|堂嫂|"
        r"大姨|小姨|婶婶|继父|继母|"
        r"儿|女|爱人|对象|丈夫|妻子|配偶|老公|老婆|家人|亲|"
        r"家|孩|宝|娃|岳父|岳母|公公|婆婆|女婿|儿媳|孙子|孙女|"
        r"外孙|外甥|侄|叔|伯|姑|姨|舅|婶|嫂|闺女|老爷子|老太太|"
        r"爹|娘|丈母娘|老丈人|岳丈|公婆|媳妇|病人|家属))",
        clause,
    ) is not None


def _patient_pattern_mention(
    text: str, pattern, child_patient: bool = False,
    negate_almost: bool = False,
) -> bool:
    """正则版本的患者本人匹配：分句过滤家属叙述后按正则判断。"""
    for clause_match in re.finditer(r"[^，。；;,.!?！？\n]+", text):
        clause = clause_match.group(0)
        clause_offset = clause_match.start()
        offset_valid = True
        if any(marker in clause for marker in _FAMILY_HISTORY_MARKERS):
            stripped = _strip_family_narration(clause)
            if stripped and not any(
                marker in stripped for marker in _FAMILY_HISTORY_MARKERS
            ):
                clause = stripped
                offset_valid = False
            elif _has_patient_subject(clause):
                pass
            elif _family_injury_patient_clause(clause):
                # 第188轮 [1]：被我妈撞到头 / 和儿子玩时头撞到墙
                pass
            elif child_patient and not _CHILD_RELATIVE_RE.search(
                clause
            ) and any(
                term in clause for term in (
                    "儿子", "女儿", "我儿", "我女", "孩子", "宝宝", "娃",
                    "闺女",
                )
            ):
                # 患儿档案下家长口述「我儿子头被门撞了」指患者本人
                pass
            else:
                continue
        if not child_patient and _adult_bare_child_clause(clause):
            # 成人档案下裸「孩子」分句属于家属（第一百二十九轮 [6]）
            continue
        for match in pattern.finditer(clause):
            prefix = _clause_prefix(clause, match.start())
            suffix = _clause_suffix(clause, match.end())
            if negate_almost and _ALMOST_PATTERN.search(prefix):
                # 「差点撞到头」= 撞击未发生（第九十七轮 [8]）
                continue
            if not _is_negated(prefix, suffix) and not (
                offset_valid
                and _head_trauma_negated(
                    "", "", text, clause_offset + match.end()
                )
            ):
                return True
    return False


def _head_trauma_negated(
    prefix: str, suffix: str = "", text: str = "", end: int = -1
) -> bool:
    """头部外伤否定：差点/险些/几乎撞到头=撞击未发生（第九十七轮 [8]）。

    第192轮 [7]：支持问句后另起分句的纯否定答句（今天撞到头？没有啊）
    与后置否定（撞到头都没有），与普通红旗同口径。
    """
    if _ALMOST_PATTERN.search(prefix):
        return True
    if _is_negated(prefix, suffix):
        return True
    if text and end >= 0:
        if _trailing_negation_in_clause(text, end, prefix):
            return True
        # 第192轮 [7]：问句尾语气词（撞到头了吗？）后的纯否定答句
        boundary = end
        limit = len(text)
        while boundary < limit and text[boundary] not in "，。；！？,.!?;\n":
            boundary += 1
        if (
            re.fullmatch(r"[了吗么嘛呢啊呀吧\s]*", text[end:boundary])
            and boundary < limit
            and text[boundary] in "，,"
        ):
            next_start = boundary + 1
            next_end = next_start
            while (
                next_end < limit
                and text[next_end] not in "，。；！？,.!?;\n"
            ):
                next_end += 1
            if _PURE_NEGATION_ANSWER_RE.match(text[next_start:next_end]):
                return True
    return False


def _patient_head_trauma_mention(
    text: str, child_patient: bool = False
) -> bool:
    """患者本人的头部外伤：词表按词边界（排除脚趾头/手指头）与否定过滤。"""
    for clause_match in re.finditer(r"[^，。；;,.!?！？\n]+", text):
        clause = clause_match.group(0)
        clause_offset = clause_match.start()
        offset_valid = True
        if any(marker in clause for marker in _FAMILY_HISTORY_MARKERS):
            stripped = _strip_family_narration(clause)
            if stripped and not any(
                marker in stripped for marker in _FAMILY_HISTORY_MARKERS
            ):
                clause = stripped
                offset_valid = False
            elif _has_patient_subject(clause):
                pass
            elif _family_injury_patient_clause(clause):
                # 第188轮 [1]：被我妈撞到头 / 和儿子玩时头撞到墙
                pass
            elif child_patient and not _CHILD_RELATIVE_RE.search(
                clause
            ) and any(
                term in clause for term in (
                    "儿子", "女儿", "我儿", "我女", "孩子", "宝宝", "娃",
                    "闺女",
                )
            ):
                pass
            else:
                continue
        if not child_patient and _adult_bare_child_clause(clause):
            # 成人档案下裸「孩子」分句属于家属（第一百二十九轮 [6]）
            continue
        def _trauma_text() -> str:
            return text if offset_valid else ""

        def _trauma_end(pos: int) -> int:
            return clause_offset + pos if offset_valid else -1

        swell = _HEAD_SWELLING_RE.search(clause)
        if swell is not None:
            prefix = _clause_prefix(clause, swell.start())
            suffix = _clause_suffix(clause, swell.end())
            if not _head_trauma_negated(
                prefix, suffix, _trauma_text(), _trauma_end(swell.end())
            ):
                return True
        for term in (
            HEAD_TRAUMA_TERMS + _HEAD_TRAUMA_DIAGNOSIS_TERMS
        ):
            start = clause.find(term)
            while start != -1:
                term_end = start + len(term)
                if not (
                    term.startswith("头")
                    and start > 0
                    and clause[start - 1] in _HEAD_NON_HEAD_PREFIX
                ) and not (
                    # 第183轮 [9]：词表命中同样排除「头发/头绳/头灯/
                    # 头盔/头像」等非头部复合词（发现/发烧等谓语除外）
                    term.endswith("头")
                    and _head_suffix_non_head(clause, term_end)
                ):
                    prefix = _clause_prefix(clause, start)
                    suffix = _clause_suffix(
                        clause, start + len(term)
                    )
                    if not _head_trauma_negated(
                        prefix, suffix, _trauma_text(),
                        _trauma_end(term_end),
                    ):
                        return True
                start = clause.find(term, start + len(term))
    return _patient_pattern_mention(
        text, _HEAD_TRAUMA_RE, child_patient, True
    ) or _patient_pattern_mention(
        text, _HEAD_CUT_RE, child_patient, True
    )


def _patient_term_mention(text: str, term: str) -> bool:
    """只匹配患者本人的表述：同一分句出现家属称谓时跳过。

    避免「我吃华法林，我爸撞到头」把家人的外伤拼到患者身上。
    """
    for clause in re.split(r"[，。；;,.!?！？\n]", text):
        if not clause:
            continue
        if any(marker in clause for marker in _FAMILY_HISTORY_MARKERS):
            stripped = _strip_family_narration(clause)
            if stripped and not any(
                marker in stripped for marker in _FAMILY_HISTORY_MARKERS
            ):
                clause = stripped
            elif _has_patient_subject(clause):
                # 「我和我爸都撞到头」：患者是并列主语
                pass
            else:
                continue
        if _positive_mention(clause, term):
            return True
    return False


def _context_flags(text: str, context: Any) -> List[Tuple[str, str]]:
    """结合年龄、免疫状态与抗凝用药补充高危提示。"""
    if not isinstance(context, dict):
        return []

    flags: List[Tuple[str, str]] = []
    child_patient = _context_child_patient(context)
    patient_text = _patient_only_text(text, child_patient)
    age_months = _parse_age_months(context.get("age"))
    if age_months is not None and age_months < 3 and _has_fever(patient_text):
        flags.append((
            "3 个月以下婴儿发热",
            "3 个月以下婴儿出现发热需要尽快由儿科或急诊医生评估，"
            "请不要自行用药，立即前往医院。",
        ))

    medical_text = _active_medical_text(context, child_patient)
    # 用户可能只在本次主诉里自述化疗/抗凝（档案/用药清单未录入）：
    # 免疫抑制与抗凝判断都并入主诉文本，过滤规则与结构化文本一致
    complaint_medical = _active_medical_text(
        {"history": text}, child_patient
    )
    active_text = medical_text
    if complaint_medical:
        active_text = f"{medical_text}；{complaint_medical}"
    if (
        (
            any(
                _active_term_mention(active_text, term)
                for term in IMMUNOSUPPRESSION_TERMS
            )
            # 长期吃/服用激素等动词形态同样按免疫抑制处理
            # （第一百五十八轮 [2]）；否认/停药语境除外
            # （第一百五十九轮 [13]）
            or _long_term_steroid_positive(active_text)
        )
        and _has_fever(patient_text)
    ):
        flags.append((
            "免疫功能低下伴发热",
            "免疫功能低下的患者出现发热可能是严重感染的表现，"
            "请尽快联系主诊医生或前往急诊，不要自行服用退烧药掩盖病情。",
        ))

    anticoag_text = active_text
    if (
        any(
            _active_term_mention(anticoag_text, term)
            for term in ANTICOAGULANT_TERMS
        )
        and _patient_head_trauma_mention(text, child_patient)
    ):
        flags.append((
            "抗凝治疗期间头部外伤",
            "正在使用抗凝药物时发生头部外伤，颅内出血风险更高，"
            "请立即前往急诊评估，即使当时没有明显不适。",
        ))

    return flags


def detect_red_flags(text: str, context: Any = None) -> Dict[str, Any]:
    """筛查文本中的急症红旗。

    Args:
        text: 用户主诉
        context: 可选的结构化补充信息；用于年龄、免疫状态与抗凝用药的
            高危规则（例如 3 个月以下婴儿发热）。

    Returns:
        {
            "level": "emergency" | "none",
            "matches": [展示标签...],
            "message": 提示语（无命中时为空字符串）
        }
    """
    text = (text or "").strip()
    if not text:
        return {"level": "none", "matches": [], "message": ""}

    matches: List[str] = []
    for phrase, label in RED_FLAG_PHRASES:
        guard = _PHRASE_GUARDS.get(phrase)
        start = text.find(phrase)
        while start != -1:
            if guard is not None and not guard.match(text, start):
                start = text.find(phrase, start + len(phrase))
                continue
            prefix = _clause_prefix(text, start)
            phrase_end = start + len(phrase)
            suffix = _clause_suffix(text, phrase_end)
            if not _is_negated(
                prefix, suffix
            ) and not _trailing_negation_in_clause(
                text, phrase_end, prefix
            ):
                if label not in matches:
                    matches.append(label)
                break
            start = text.find(phrase, start + len(phrase))

    # 胸痛族的插入修饰变体：「胸疼」「胸口有点疼」「胸前区隐隐作痛」
    # 「心口一阵一阵疼」：部位词与疼/痛之间的副词让精确子串失配，
    # 用受控正则兜底并复用同一套否定判定（第一百零一轮 [1]）
    if "胸痛" not in matches:
        for variant in _CHEST_PAIN_VARIANT_RE.finditer(text):
            prefix = _clause_prefix(text, variant.start())
            variant_end = variant.end()
            suffix = _clause_suffix(text, variant_end)
            if not _is_negated(
                prefix, suffix
            ) and not _trailing_negation_in_clause(
                text, variant_end, prefix
            ):
                matches.append("胸痛")
                break

    # 呼吸困难的插入修饰变体：「呼吸很困难」「呼吸越来越困难」
    # 同样按呼吸困难处理（第一百四十七轮 [2]）
    if "呼吸困难" not in matches:
        for variant in _DYSPNEA_VARIANT_RE.finditer(text):
            prefix = _clause_prefix(text, variant.start())
            variant_end = variant.end()
            suffix = _clause_suffix(text, variant_end)
            if not _is_negated(
                prefix, suffix
            ) and not _trailing_negation_in_clause(
                text, variant_end, prefix
            ):
                matches.append("呼吸困难")
                break

    # 第187轮 [1]：含否定字面的阳性急症表述（无法呼吸/说不出话/
    # 没有意识/没有反应…）单独出现同样是确定性急症信号
    for acute_label in _acute_negator_symptom_hits(text):
        if acute_label not in matches:
            matches.append(acute_label)

    # 颅内出血诊断名的容错匹配：脑干出血/硬膜外血肿/硬膜下少量血肿
    # （第一百五十五轮 [1]）
    if "颅内出血" not in matches:
        for variant in _HEMORRHAGE_DIAGNOSIS_VARIANT_RE.finditer(text):
            if re.search(
                # 裸「没/未」与「没再/没见/未发现/尚未」都是阴性表述：
                # 否定词会被匹配区吞掉，必须在区内过滤
                # （第一百五十六轮 [4]）
                r"(?:没|未|无|排除|除外|不是|否认)",
                variant.group(0),
            ):
                # 「脑内没有出血」「脑内未发现出血」是否认，不是诊断
                continue
            prefix = _clause_prefix(text, variant.start())
            variant_end = variant.end()
            suffix = _clause_suffix(text, variant_end)
            if not _is_negated(
                prefix, suffix
            ) and not _trailing_negation_in_clause(
                text, variant_end, prefix
            ):
                matches.append("颅内出血")
                break

    # 呕血/咯血的量词变体：「吐了一口血」「咳出一口血」
    # （第一百五十三轮 [3]）
    for variant in _HEMORRHAGE_VARIANT_RE.finditer(text):
        label = (
            "呕血" if variant.group("verb") in ("吐", "呕") else "咯血"
        )
        if label in matches:
            continue
        prefix = _clause_prefix(text, variant.start())
        variant_end = variant.end()
        suffix = _clause_suffix(text, variant_end)
        if not _is_negated(
            prefix, suffix
        ) and not _trailing_negation_in_clause(
            text, variant_end, prefix
        ):
            matches.append(label)

    # 口语惊厥变体：抽风/抽过去了/抽了几分钟/孩子抽了/口吐白沫
    # （第一百五十七轮 [2]）
    if "抽搐" not in matches:
        seizure_hit = False
        for variant in _SEIZURE_VARIANT_RE.finditer(text):
            prefix = _clause_prefix(text, variant.start())
            systemic = re.search(
                # 双侧/全身性肢体抽动不是局部抽筋：双手/手脚/两腿/
                # 两只胳膊等都要按惊厥处理
                # （第一百五十九轮 [2][6]、第一百六十轮 [5]）
                r"(?:双[手脚腿臂]|两[手脚腿臂]|两手|两腿|双臂|两臂|"
                r"两侧肢体|双上肢|双下肢|"
                r"两只[手脚腿]|两只(?:胳膊|手臂)|"
                r"两条(?:腿|胳膊|手臂)|两个(?:胳膊|手臂)|"
                r"手脚|四肢|全身|浑身)"
                r"[^，。；,.!?！？\n]{0,2}$",
                prefix,
            )
            if not systemic and re.search(
                # 单肢抽动/抽筋（眼皮跳、腿抽筋）不是惊厥
                # （第一百五十八轮 [7][13]）
                r"(?:小腿|大腿|腿|脚|手指|手|胳膊|眼皮|嘴角|肌肉)"
                r"[^，。；,.!?！？\n]{0,2}$",
                prefix,
            ):
                continue
            variant_end = variant.end()
            suffix = _clause_suffix(text, variant_end)
            if not _is_negated(
                prefix, suffix
            ) and not _trailing_negation_in_clause(
                text, variant_end, prefix
            ):
                seizure_hit = True
                break
        if not seizure_hit and "翻白眼" in text and re.search(
            r"抽|惊厥|意识|昏迷|叫不醒", text
        ):
            start = text.index("翻白眼")
            if not _is_negated(
                _clause_prefix(text, start),
                _clause_suffix(text, start + 3),
            ):
                seizure_hit = True
        if seizure_hit:
            matches.append("抽搐")

    # 卒中口语变体：「我爸突然嘴角歪了」「说话有点不清楚」
    # 「半边身子动不了」按卒中红旗处理（第一百六十七轮 [1]）
    stroke_labels = {
        "mouth": ("口角歪斜", "mouth_gap"),
        "limb": ("单侧肢体无力", "limb_gap"),
        "speech": ("言语不清", "speech_gap"),
    }
    for variant in _STROKE_VARIANT_RE.finditer(text):
        groups = variant.groupdict()
        for kind, (label, gap_name) in stroke_labels.items():
            if groups.get(kind) is None:
                continue
            gap = groups.get(gap_name) or ""
            if _stroke_gap_negated(gap):
                # 否定词被匹配区吞掉：嘴角没歪/半边身子没有麻木/
                # 说话不含糊不是红旗（第一百六十八轮 [4][10]）；
                # 忍不住/不自主/无故不是否定（第一百六十九轮 [5]）
                continue
            if _stroke_conjunction_limb_skip(text, variant, kind):
                continue
            if kind == "mouth" and (
                re.search(r"(?:气|笑|吓|惊|冻)", gap)
                or re.search(
                    r"(?:气|笑|吓|惊|冻)"
                    r"[^，。；,.!?！？\n]{0,3}得"
                    r"[^，。；,.!?！？\n]{0,2}$",
                    text[max(0, variant.start() - 8):variant.start()],
                )
            ):
                # 「脸都气歪了/笑歪了」「气得脸都歪了」是情绪夸张
                # 口语，不是面瘫（第一百七十一轮 [15]、第一百七十
                # 二轮 [13]）
                continue
            if label in matches:
                continue
            prefix = _clause_prefix(text, variant.start())
            variant_end = variant.end()
            suffix = _clause_suffix(text, variant_end)
            if not _is_negated(
                prefix, suffix
            ) and not _trailing_negation_in_clause(
                text, variant_end, prefix
            ):
                matches.append(label)

    # 孕期状态可能只写在档案病史里（本次主诉只描述出血）：
    # 复用 _active_medical_text 的分句过滤把患者本人的现症/妊娠
    # 表述并入判定，家族史/否认表述会被过滤掉
    history_text = ""
    if isinstance(context, dict):
        try:
            history_text = _current_history_text(
                _active_medical_text(
                    context, _context_child_patient(context)
                )
            )
        except Exception:
            history_text = ""
    history_text = re.sub(
        r"妊娠期(?:糖尿病|高血压|肝内胆汁淤积症?|贫血|甲减|甲亢"
        r"|血小板减少)",
        "",
        history_text,
    )
    pregnancy_text = _PAST_OBSTETRIC_YEARS.sub("；", text)
    if history_text and history_text not in text:
        pregnancy_text = f"{pregnancy_text}；{history_text}"
    pregnancy_weeks = False
    for match in PREGNANCY_WEEK_PATTERN.finditer(pregnancy_text):
        if not _is_negated(
            _clause_prefix(pregnancy_text, match.start())
        ):
            pregnancy_weeks = True
            break
    pregnancy_mentioned = (
        PREGNANCY_UNCERTAIN_PATTERN.search(pregnancy_text) is not None
        or pregnancy_weeks
        or any(
            _positive_mention(pregnancy_text, term)
            for term in PREGNANCY_UNCERTAIN_TERMS
        )
        or any(
            _pregnancy_term_positive(pregnancy_text, term)
            for term in PREGNANCY_TERMS
        )
        or _pregnancy_evidence(pregnancy_text)
        or _recent_amenorrhea_positive(pregnancy_text)
        or _CAESAREAN_RECENT_RE.search(pregnancy_text) is not None
        or _postpartum_recent_positive(pregnancy_text)
    )
    if (
        pregnancy_mentioned
        and (
            _has_pregnancy_bleeding(text)
            or _generic_bleeding_positive(text)
            # 妊娠只写在档案病史时，裸「现在已经不出血了」没有部位词/
            # 妊娠词可命中 _PREGNANCY_BLEEDING_RE，单独按「了」判据
            # 识别曾出血已停（第一百七十八轮 [1]）
            or _pregnancy_stopped_bleeding_positive(text)
            # 妊娠语境只写在档案病史时，颜色分泌物判定用合并文本；
            # 但本次主诉自身必须描述颜色分泌物（排除白带常规/
            # 分泌物多/红色疹子等无关词）
            # （第一百六十轮 [1]、第一百六十一轮 [5]、第一百六十二轮
            # [3][8]）
            or (
                _has_pregnancy_bleeding(pregnancy_text)
                and (
                    _complaint_discharge_positive(text)
                    # 「见红」本身就是产科出血词：停经写病史时
                    # 「小便后见红」同样是孕产期出血
                    # （第一百七十轮 [11]）
                    or "见红" in text
                )
            )
        )
        and "孕产期出血" not in matches
    ):
        matches.append("孕产期出血")

    context_flags = _context_flags(text, context)
    for label, _ in context_flags:
        if label not in matches:
            matches.append(label)

    if not matches:
        return {"level": "none", "matches": [], "message": ""}

    message_parts = [message for _, message in context_flags]
    message_parts.append(EMERGENCY_MESSAGE)
    return {
        "level": "emergency",
        "matches": matches,
        "message": " ".join(message_parts),
    }
