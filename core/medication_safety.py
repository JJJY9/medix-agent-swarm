"""用药安全提示（确定性规则）。

在模型回答之前，根据主诉、正在使用的药物和过敏史做一次规则筛查：
命中明确的重复用药、药物相互作用或过敏交叉风险时，给出可读提示。

规则只覆盖说明书/指南中常见的明确风险，不提供剂量调整或停药建议，
也不能替代医生或药师的判断。宁可少报，也不制造无依据的恐慌。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Tuple

from core.context import medication_context_text
#: 药名 → 组内规范名。别名用于匹配主诉和用药记录里的不同写法。
DRUG_GROUPS: Dict[str, Tuple[Tuple[str, Tuple[str, ...]], ...]] = {
    "warfarin": (
        ("华法林", ("华法林", "warfarin")),
    ),
    "nsaids": (
        ("阿司匹林", ("阿司匹林", "aspirin")),
        ("布洛芬", ("布洛芬", "ibuprofen")),
        ("双氯芬酸", ("双氯芬酸", "diclofenac")),
        ("萘普生", ("萘普生", "naproxen")),
        ("洛索洛芬", ("洛索洛芬", "loxoprofen")),
        ("美洛昔康", ("美洛昔康", "meloxicam")),
        ("塞来昔布", ("塞来昔布", "celecoxib")),
        ("吲哚美辛", ("吲哚美辛", "indomethacin")),
        ("依托考昔", ("依托考昔", "etoricoxib", "安康信")),
        ("艾瑞昔布", ("艾瑞昔布", "imrecoxib")),
        ("尼美舒利", ("尼美舒利", "nimesulide")),
        ("氟比洛芬", ("氟比洛芬", "flurbiprofen")),
        ("吡罗昔康", ("吡罗昔康", "piroxicam")),
        ("酮洛芬", ("酮洛芬", "ketoprofen")),
    ),
    "inr_raisers": (
        ("阿奇霉素", ("阿奇霉素", "azithromycin")),
        ("克拉霉素", ("克拉霉素", "clarithromycin")),
        ("红霉素", ("红霉素", "erythromycin")),
        ("氟康唑", ("氟康唑", "fluconazole")),
        ("伊曲康唑", ("伊曲康唑", "itraconazole")),
        ("伏立康唑", ("伏立康唑", "voriconazole")),
        ("甲硝唑", ("甲硝唑", "metronidazole")),
        ("复方磺胺甲噁唑", ("复方磺胺甲噁唑", "复方新诺明", "磺胺甲噁唑", "sulfamethoxazole")),
    ),
    "raas_blockers": (
        ("卡托普利", ("卡托普利", "captopril")),
        ("依那普利", ("依那普利", "enalapril")),
        ("贝那普利", ("贝那普利", "benazepril")),
        ("培哚普利", ("培哚普利", "perindopril")),
        ("雷米普利", ("雷米普利", "ramipril")),
        ("赖诺普利", ("赖诺普利", "lisinopril")),
        ("氯沙坦", ("氯沙坦", "losartan")),
        ("缬沙坦", ("缬沙坦", "valsartan")),
        ("厄贝沙坦", ("厄贝沙坦", "irbesartan")),
        ("替米沙坦", ("替米沙坦", "telmisartan")),
        ("坎地沙坦", ("坎地沙坦", "candesartan")),
        ("奥美沙坦", ("奥美沙坦", "olmesartan")),
    ),
    "potassium_sparing": (
        ("螺内酯", ("螺内酯", "spironolactone")),
        ("氨苯蝶啶", ("氨苯蝶啶", "triamterene")),
        ("阿米洛利", ("阿米洛利", "amiloride")),
        ("依普利酮", ("依普利酮", "eplerenone")),
        ("非奈利酮", ("非奈利酮", "finerenone")),
    ),
    "nitrates": (
        ("硝酸甘油", ("硝酸甘油", "nitroglycerin")),
        ("硝酸异山梨酯", ("硝酸异山梨酯", "isosorbide")),
        ("单硝酸异山梨酯", ("单硝酸异山梨酯", "isosorbide mononitrate")),
    ),
    "pde5": (
        ("西地那非", ("西地那非", "sildenafil")),
        ("他达拉非", ("他达拉非", "tadalafil")),
        ("伐地那非", ("伐地那非", "vardenafil")),
    ),
    "digoxin": (
        ("地高辛", ("地高辛", "digoxin")),
    ),
    "digoxin_toxicity": (
        ("胺碘酮", ("胺碘酮", "amiodarone")),
        ("维拉帕米", ("维拉帕米", "verapamil")),
    ),
    "amiodarone": (
        ("胺碘酮", ("胺碘酮", "amiodarone")),
    ),
    "fluoroquinolones": (
        ("左氧氟沙星", ("左氧氟沙星", "levofloxacin")),
        ("环丙沙星", ("环丙沙星", "ciprofloxacin")),
    ),
    "clopidogrel": (
        ("氯吡格雷", ("氯吡格雷", "clopidogrel")),
    ),
    "omeprazole": (
        ("奥美拉唑", ("奥美拉唑", "omeprazole")),
        ("埃索美拉唑", ("埃索美拉唑", "esomeprazole")),
    ),
    "metformin": (
        ("二甲双胍", ("二甲双胍", "metformin")),
    ),
    "contrast": (
        ("含碘造影剂", (
            "含碘造影剂", "碘造影", "造影剂", "增强ct", "增强 ct",
            "iodinated contrast",
        )),
    ),
    "cephalosporins": (
        ("头孢类抗菌药", ("头孢", "cephalosporin", "cef")),
    ),
    "acetaminophen": (
        ("对乙酰氨基酚", ("对乙酰氨基酚", "扑热息痛", "泰诺", "必理通", "散利痛", "paracetamol", "acetaminophen")),
    ),
    "corticosteroids": (
        ("泼尼松", ("泼尼松", "强的松", "prednisone")),
        ("地塞米松", ("地塞米松", "dexamethasone")),
        ("甲泼尼龙", ("甲泼尼龙", "methylprednisolone")),
        ("氢化可的松", ("氢化可的松", "hydrocortisone")),
        ("倍他米松", ("倍他米松", "betamethasone")),
    ),
    "statins": (
        ("阿托伐他汀", ("阿托伐他汀", "atorvastatin")),
        ("辛伐他汀", ("辛伐他汀", "simvastatin")),
        ("洛伐他汀", ("洛伐他汀", "lovastatin")),
        ("瑞舒伐他汀", ("瑞舒伐他汀", "rosuvastatin")),
        ("普伐他汀", ("普伐他汀", "pravastatin")),
        ("氟伐他汀", ("氟伐他汀", "fluvastatin")),
        ("匹伐他汀", ("匹伐他汀", "pitavastatin")),
    ),
    #: 主要经 CYP3A4 代谢的他汀；瑞舒伐他汀不在此列
    "cyp3a4_statins": (
        ("阿托伐他汀", ("阿托伐他汀", "atorvastatin")),
        ("辛伐他汀", ("辛伐他汀", "simvastatin")),
        ("洛伐他汀", ("洛伐他汀", "lovastatin")),
    ),
    "cyp3a4_inhibitors": (
        ("克拉霉素", ("克拉霉素", "clarithromycin")),
        ("红霉素", ("红霉素", "erythromycin")),
        ("伊曲康唑", ("伊曲康唑", "itraconazole")),
        ("伏立康唑", ("伏立康唑", "voriconazole")),
    ),
    "grapefruit": (
        ("西柚/葡萄柚", ("西柚", "葡萄柚", "grapefruit")),
    ),
    "levothyroxine": (
        ("左甲状腺素", ("左甲状腺素", "优甲乐", "levothyroxine")),
    ),
    "calcium": (
        ("钙剂", ("钙片", "碳酸钙", "葡萄糖酸钙", "枸橼酸钙", "calcium")),
    ),
    "iron": (
        ("铁剂", ("铁剂", "硫酸亚铁", "琥珀酸亚铁", "富马酸亚铁", "多糖铁", "iron")),
    ),
    "fluoroquinolones": (
        ("左氧氟沙星", ("左氧氟沙星", "levofloxacin")),
        ("莫西沙星", ("莫西沙星", "moxifloxacin")),
        ("环丙沙星", ("环丙沙星", "ciprofloxacin")),
        ("氧氟沙星", ("氧氟沙星", "ofloxacin")),
    ),
    "tetracyclines": (
        ("四环素", ("四环素", "tetracycline")),
        ("多西环素", ("多西环素", "doxycycline")),
        ("米诺环素", ("米诺环素", "minocycline")),
    ),
    "minerals": (
        ("钙剂", (
            "钙片", "碳酸钙", "葡萄糖酸钙", "枸橼酸钙",
            "calcium", "calcium carbonate", "calcium citrate",
        )),
        ("铁剂", (
            "铁剂", "硫酸亚铁", "琥珀酸亚铁", "富马酸亚铁", "多糖铁",
            "iron", "ferrous sulfate", "ferrous fumarate",
        )),
        ("铝碳酸镁", ("铝碳酸镁", "aluminum", "aluminium")),
        ("氢氧化铝", ("氢氧化铝", "aluminum hydroxide")),
    ),
    "ssris": (
        ("舍曲林", ("舍曲林", "sertraline")),
        ("帕罗西汀", ("帕罗西汀", "paroxetine")),
        ("氟西汀", ("氟西汀", "fluoxetine")),
        ("西酞普兰", ("西酞普兰", "citalopram")),
        ("艾司西酞普兰", ("艾司西酞普兰", "escitalopram")),
    ),
    "methotrexate": (
        ("甲氨蝶呤", ("甲氨蝶呤", "methotrexate")),
    ),
    "allopurinol": (
        ("别嘌醇", ("别嘌醇", "allopurinol")),
    ),
    "azathioprine": (
        ("硫唑嘌呤", ("硫唑嘌呤", "azathioprine")),
    ),
    "opioids": (
        ("吗啡", ("吗啡", "morphine")),
        ("羟考酮", ("羟考酮", "oxycodone")),
        ("可待因", ("可待因", "codeine")),
        ("曲马多", ("曲马多", "tramadol")),
    ),
    "benzodiazepines": (
        ("地西泮", ("地西泮", "安定", "diazepam")),
        ("阿普唑仑", ("阿普唑仑", "alprazolam")),
        ("劳拉西泮", ("劳拉西泮", "lorazepam")),
        ("氯硝西泮", ("氯硝西泮", "clonazepam")),
        ("艾司唑仑", ("艾司唑仑", "estazolam")),
        ("咪达唑仑", ("咪达唑仑", "midazolam")),
    ),
    "sulfonylureas": (
        ("格列本脲", ("格列本脲", "glibenclamide")),
        ("格列美脲", ("格列美脲", "glimepiride")),
        ("格列齐特", ("格列齐特", "gliclazide")),
    ),
    "insulin": (
        ("胰岛素", ("胰岛素", "insulin")),
    ),
    "lithium": (
        ("碳酸锂", ("碳酸锂", "锂盐", "lithium")),
    ),
    "thiazides": (
        ("氢氯噻嗪", ("氢氯噻嗪", "hydrochlorothiazide")),
        ("吲达帕胺", ("吲达帕胺", "indapamide")),
    ),
    "alcohol": (
        ("酒精", ("喝酒", "饮酒", "喝了酒", "啤酒", "白酒", "红酒", "药酒",
                  "alcohol", "beer", "wine")),
    ),
}

#: 明确的相互作用：两组药物同时出现时提示。
INTERACTION_RULES: Tuple[Tuple[str, str, str, str], ...] = (
    (
        "华法林与非甾体抗炎药",
        "warfarin",
        "nsaids",
        "两者合用会明显增加出血风险，尤其是消化道出血。请让开药医生或药师确认是否需要调整用药或加用保护措施。",
    ),
    (
        "华法林与部分抗感染药",
        "warfarin",
        "inr_raisers",
        "大环内酯类、唑类抗真菌药、甲硝唑或磺胺类药物可能增强华法林作用，合用期间通常需要监测凝血指标。",
    ),
    (
        "降压药与保钾利尿剂",
        "raas_blockers",
        "potassium_sparing",
        "ACEI/ARB 类降压药与螺内酯等保钾利尿剂合用可能升高血钾，肾功能不全者风险更高，请医生评估并监测血钾。",
    ),
    (
        "硝酸酯与 PDE5 抑制剂",
        "nitrates",
        "pde5",
        "硝酸酯类药物与西地那非、他达拉非等合用可能引起严重低血压，属于需要避免的常见组合，请立即咨询医生或药师。",
    ),
    (
        "地高辛与胺碘酮/维拉帕米",
        "digoxin",
        "digoxin_toxicity",
        "合用可能升高地高辛血药浓度，增加中毒风险（恶心、心悸、视力异常等），通常需要监测血药浓度并调整剂量。",
    ),
    (
        "华法林与胺碘酮",
        "warfarin",
        "amiodarone",
        "胺碘酮会抑制华法林代谢，可能显著升高 INR 并增加出血风险；合用或调整剂量时请医生监测凝血指标。",
    ),
    (
        "华法林与氟喹诺酮类",
        "warfarin",
        "fluoroquinolones",
        "左氧氟沙星、环丙沙星等氟喹诺酮类可能增强华法林作用，合用期间请医生监测 INR 和出血迹象。",
    ),
    (
        "氯吡格雷与奥美拉唑",
        "clopidogrel",
        "omeprazole",
        "奥美拉唑/埃索美拉唑可能降低氯吡格雷的抗血小板作用；如需要胃黏膜保护，请让医生选择其他质子泵抑制剂。",
    ),
    (
        "二甲双胍与含碘造影剂",
        "metformin",
        "contrast",
        "使用含碘造影剂前后通常需要暂停二甲双胍并复查肾功能，请提前告知影像科和开药医生。",
    ),
    (
        "非甾体抗炎药与糖皮质激素",
        "nsaids",
        "corticosteroids",
        "两者合用会增加胃肠道溃疡和出血风险，请医生评估是否需要胃黏膜保护。",
    ),
    (
        "他汀与部分抗感染药",
        "cyp3a4_statins",
        "cyp3a4_inhibitors",
        "克拉霉素、红霉素、伊曲康唑等强效 CYP3A4 抑制剂会升高部分他汀的血药浓度，增加肌痛和横纹肌溶解风险；请让医生评估是否换药或暂停。",
    ),
    (
        "他汀与西柚",
        "cyp3a4_statins",
        "grapefruit",
        "西柚/葡萄柚会抑制 CYP3A4，可能升高部分他汀的血药浓度，增加肌肉损伤风险；服药期间请避免大量饮用西柚汁。",
    ),
    (
        "左甲状腺素与钙/铁/铝剂",
        "levothyroxine",
        "minerals",
        "钙剂、铁剂和含铝抗酸药会影响左甲状腺素吸收；通常需要间隔至少 4 小时服用，具体请遵医嘱。",
    ),
    (
        "喹诺酮类与矿物质",
        "fluoroquinolones",
        "minerals",
        "钙、铁、镁、铝会与喹诺酮类抗菌药结合，降低吸收；两者通常需要间隔 2 小时以上，请按说明书或医嘱服用。",
    ),
    (
        "四环素类与矿物质",
        "tetracyclines",
        "minerals",
        "钙、铁、镁、铝会降低四环素类抗菌药的吸收；两者通常需要间隔 2 小时以上，请按说明书或医嘱服用。",
    ),
    (
        "SSRI 与非甾体抗炎药",
        "ssris",
        "nsaids",
        "SSRI 类抗抑郁药与阿司匹林/布洛芬等合用会增加消化道出血风险，尤其是老年人；请医生评估是否需要胃黏膜保护。",
    ),
    (
        "甲氨蝶呤与非甾体抗炎药",
        "methotrexate",
        "nsaids",
        "非甾体抗炎药可能减少甲氨蝶呤排泄，增加骨髓抑制和肝肾毒性风险；合用需要医生密切监测。",
    ),
    (
        "甲氨蝶呤与磺胺类",
        "methotrexate",
        "sulfonamides",
        "磺胺类药物可能增强甲氨蝶呤毒性，属于需要谨慎避免的组合；请让开药医生确认。",
    ),
    (
        "别嘌醇与硫唑嘌呤",
        "allopurinol",
        "azathioprine",
        "别嘌醇会显著升高硫唑嘌呤活性代谢物，可能导致严重骨髓抑制；通常需要避免合用或大幅减量并由专科医生管理。",
    ),
    (
        "阿片类与苯二氮䓬类",
        "opioids",
        "benzodiazepines",
        "阿片类镇痛药与地西泮等苯二氮䓬类合用会加重镇静和呼吸抑制，属于高风险组合；请让医生评估并避免自行加量。",
    ),
    (
        "磺脲类降糖药与酒精",
        "sulfonylureas",
        "alcohol",
        "酒精可能增强磺脲类降糖药的作用，引起低血糖；用药期间请限制饮酒并注意监测血糖。",
    ),
    (
        "胰岛素与酒精",
        "insulin",
        "alcohol",
        "酒精可能掩盖低血糖症状并增加低血糖风险；用药期间请限制饮酒，并随身携带含糖食品。",
    ),
    (
        "降压药与非甾体抗炎药",
        "raas_blockers",
        "nsaids",
        "ACEI/ARB 类降压药与阿司匹林/布洛芬等合用可能削弱降压效果并增加肾功能损害风险，尤其在脱水或老年人中；请医生评估。",
    ),
    (
        "锂盐与非甾体抗炎药",
        "lithium",
        "nsaids",
        "非甾体抗炎药可能升高锂盐血药浓度，增加锂中毒风险；合用需要监测血锂浓度。",
    ),
    (
        "锂盐与 ACEI/ARB",
        "lithium",
        "raas_blockers",
        "ACEI/ARB 类降压药可能升高锂盐血药浓度，增加锂中毒风险；请医生评估并监测。",
    ),
    (
        "锂盐与噻嗪类利尿剂",
        "lithium",
        "thiazides",
        "噻嗪类利尿剂会减少锂的肾脏排泄，可能引起锂中毒；"
        "合用或调整剂量时请医生监测血锂浓度和中毒症状。",
    ),
)

ALCOHOL_TERMS = (
    "喝酒", "喝了酒", "喝了点酒", "喝点酒", "少量饮酒", "饮酒",
    "啤酒", "白酒", "红酒", "药酒",
    "alcohol", "beer", "wine",
)

#: 紧贴酒类词前的否定/戒断表达（「不喝酒」「不喝啤酒」「已经戒酒」）
_ALCOHOL_NEGATIONS = re.compile(
    r"(?:不|没|没有|无|未|不再|已经?戒|戒了|忌|从不|别|勿|禁止)"
    r"(?:再|怎么|太|会|能|想|敢|喝|饮)?\s*$"
)


#: 「不得不喝白酒」「不能不喝红酒」表示实际会喝，不是戒酒
_ALCOHOL_DOUBLE_NEGATIONS = re.compile(
    r"(?:不得不|不能不|忍不住|没法不|无法不)(?:喝|饮)?\s*$"
)
#: A 不 A 疑问（「能不能喝酒」「可不可以喝」）不是否定，按饮酒语境处理
_ALCOHOL_UNCERTAIN_QUESTION = re.compile(
    r"(?:能|可)不能(?:喝|饮)?\s*$|可不可以(?:喝|饮)?\s*$|"
    r"要不要(?:喝|饮)?\s*$|会不会(?:喝|饮)?\s*$|"
    r"是否可以(?:喝|饮)?\s*$|是否(?:喝|饮)?\s*$|敢不敢(?:喝|饮)?\s*$"
)

#: 「不喝酒就难受/睡不着」是在描述饮酒依赖，仍视为饮酒语境
_ALCOHOL_DEPENDENCE_WORDS = (
    "难受", "睡不着", "头痛", "失眠", "焦虑", "手抖", "心慌",
)


def _has_alcohol_use(text: str) -> bool:
    """文本是否提到当前饮酒；否定或戒酒表述不算。"""
    for term in ALCOHOL_TERMS:
        if term.isascii():
            # 英文按单词边界匹配，避免 wine 命中 swine
            pattern = re.compile(
                rf"(?<![a-z0-9_]){re.escape(term)}s?(?![a-z0-9_])"
            )
            matches = [match.start() for match in pattern.finditer(text)]
        else:
            matches = []
            start = text.find(term)
            while start != -1:
                matches.append(start)
                start = text.find(term, start + len(term))
        for position in matches:
            prefix = text[max(0, position - 8):position]
            if _ALCOHOL_DOUBLE_NEGATIONS.search(prefix):
                return True
            if _ALCOHOL_UNCERTAIN_QUESTION.search(prefix):
                # 「能不能喝酒」是疑问，不是「不能喝酒」
                return True
            if not _ALCOHOL_NEGATIONS.search(prefix):
                return True
            suffix = text[position + len(term):position + len(term) + 8]
            if "就" in suffix and any(
                word in suffix for word in _ALCOHOL_DEPENDENCE_WORDS
            ):
                return True
    return False

#: 过敏史 → (展示名, 过敏词, 需要警惕的药物组)
ALLERGY_RULES: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...]], ...] = (
    (
        "青霉素类",
        (
            "青霉素", "阿莫西林", "氨苄西林", "哌拉西林",
            "penicillin", "amoxicillin", "ampicillin", "piperacillin",
        ),
        ("penicillins", "cephalosporins"),
    ),
    (
        "头孢类",
        ("头孢", "cephalosporin"),
        ("cephalosporins",),
    ),
    (
        "磺胺类",
        ("磺胺", "复方新诺明", "sulfa", "sulfonamide"),
        ("sulfonamides",),
    ),
    (
        "非甾体抗炎药",
        (
            "非甾体抗炎药", "非甾体类抗炎药", "非甾体消炎药",
            "阿司匹林", "布洛芬", "双氯芬酸", "萘普生",
            "依托考昔", "艾瑞昔布", "尼美舒利", "氟比洛芬",
            "吡罗昔康", "酮洛芬",
            "nsaid", "nsaids",
            "etoricoxib", "imrecoxib", "nimesulide", "flurbiprofen",
            "piroxicam", "ketoprofen",
            "aspirin", "ibuprofen", "diclofenac",
        ),
        ("nsaids",),
    ),
)

#: 青霉素/头孢需要单独的组，避免与 inr_raisers 中的磺胺混在一起。
DRUG_GROUPS["penicillins"] = (
    ("青霉素", ("青霉素", "penicillin")),
    ("阿莫西林", ("阿莫西林", "amoxicillin")),
    ("氨苄西林", ("氨苄西林", "ampicillin")),
    ("哌拉西林", ("哌拉西林", "piperacillin")),
)
DRUG_GROUPS["sulfonamides"] = (
    ("复方磺胺甲噁唑", ("复方磺胺甲噁唑", "复方新诺明", "磺胺甲噁唑", "sulfamethoxazole")),
    ("磺胺类", ("磺胺", "sulfonamide", "sulfonamides")),
)
DRUG_GROUPS["loop_diuretics"] = (
    ("呋塞米", ("呋塞米", "速尿", "furosemide")),
    ("托拉塞米", ("托拉塞米", "torasemide")),
    ("布美他尼", ("布美他尼", "bumetanide")),
)
#: 慢病相关药物组（供慢病-用药规则复用；不参与药物相互作用判断）
DRUG_GROUPS["beta_blockers_nonselective"] = (
    ("普萘洛尔", ("普萘洛尔", "心得安", "propranolol")),
    ("卡维地洛", ("卡维地洛", "carvedilol")),
    ("拉贝洛尔", ("拉贝洛尔", "labetalol")),
    ("噻吗洛尔", ("噻吗洛尔", "timolol")),
    ("纳多洛尔", ("纳多洛尔", "nadolol")),
    ("索他洛尔", ("索他洛尔", "sotalol")),
)
DRUG_GROUPS["anticholinergics"] = (
    ("阿托品", ("阿托品", "atropine")),
    ("山莨菪碱", ("山莨菪碱", "654-2", "anisodamine")),
    ("东莨菪碱", ("东莨菪碱", "scopolamine")),
    ("奥昔布宁", ("奥昔布宁", "oxybutynin")),
    ("托特罗定", ("托特罗定", "tolterodine")),
    ("索利那新", ("索利那新", "solifenacin")),
    ("苯海索", ("苯海索", "trihexyphenidyl")),
    ("苯海拉明", ("苯海拉明", "diphenhydramine")),
    ("氯苯那敏", ("氯苯那敏", "扑尔敏", "chlorphenamine", "chlorpheniramine")),
    ("异丙嗪", ("异丙嗪", "promethazine")),
    ("颠茄", ("颠茄", "belladonna")),
    ("阿米替林", ("阿米替林", "amitriptyline")),
    ("多塞平", ("多塞平", "doxepin")),
)
DRUG_GROUPS["anticoagulants_antiplatelets"] = (
    ("华法林", ("华法林", "warfarin")),
    ("阿司匹林", ("阿司匹林", "aspirin")),
    ("氯吡格雷", ("氯吡格雷", "clopidogrel")),
    ("替格瑞洛", ("替格瑞洛", "ticagrelor")),
    ("利伐沙班", ("利伐沙班", "rivaroxaban")),
    ("阿哌沙班", ("阿哌沙班", "apixaban")),
    ("艾多沙班", ("艾多沙班", "edoxaban")),
    ("达比加群", ("达比加群", "dabigatran")),
    ("肝素", ("肝素", "heparin")),
    ("依诺肝素", ("依诺肝素", "enoxaparin")),
)

#: 同时使用两种不同 NSAID 属于重复用药。
DUPLICATE_GROUPS: Tuple[Tuple[str, str, str, str], ...] = (
    (
        "重复使用非甾体抗炎药",
        "nsaids",
        "同时使用两种不同的非甾体抗炎药（如布洛芬与双氯芬酸）不会增强疗效，反而会增加胃肠道出血和肾损伤风险。请只保留一种，并先咨询医生或药师。",
        "warning",
    ),
)

MAX_ALERTS = 5


def _flatten(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return "；".join(_flatten(item) for item in value)
    if isinstance(value, dict):
        return "；".join(f"{key}={_flatten(item)}" for key, item in value.items())
    return str(value).strip()


_MEDICATION_VERBS = (
    "服用", "口服", "吃", "用", "注射", "打", "含服", "滴", "喷", "喝", "饮",
)
#: 本身也是普通词语的药名，短别名需要用药语境才认定
_AMBIGUOUS_SHORT_ALIASES = {"安定"}
#: 否定既往用药后同句/邻句的拟用询问（没吃过布洛芬，想吃一片
#: 可以吗）：按拟用参与相互作用（第一百五十四轮 [7]）
_INTENT_USE_SUFFIX = re.compile(
    r"(?:能不能|可以|可不可以|能否|可否|想吃|想用|准备吃|打算吃|"
    r"要吃|今天吃|吃一次|吃一片|吃一颗|用一片|需要吃|该不该吃|"
    r"是否能吃|能服用|(?<![不别未])能吃|"
    # 第182轮 [8]：「现在能用吗/能用一点吗」与能吃同口径
    # 复核 [4]：限定后接语气词/量词/本药意图词，避免「能用退热贴/
    # 血压计/医保吗」这类非药物宾语误触发相互作用告警
    # 第183轮 [16]：非药物直接宾语（血压计/退热贴/创可贴等，含
    # 「这个/一点/一片/它」修饰语）统一由 _INTENT_OTHER_ACTIVITY_RE
    # 识别排除，保留「能用这个退烧药吗/用一片好吗」等真实拟用问句
    r"(?<![不别未])能用(?=$|[吗么嘛呢啊的，。？！?!\s]|一点|一次|一片|一颗|"
    r"这|它|该药|此药|来)|"
    r"能使用(?=$|[吗么嘛呢啊的，。？！?!\s]|一点|一次|这|它|来)|行不行|行吗)"
)
_NEGATED_USE_PREFIX = re.compile(
    r"(?:没有|没吃|没喝|没在吃|没再吃|未用|未服|未|否认|并非|无需|"
    # 「要不要/用不用/需不需要/吃不吃」是 A-not-A 问句：不能把后半
    # 截当成否定用药，否则相互作用/过敏提示被静默跳过（第七十九轮）
    r"(?<!用)不用|(?<!要)不要|(?<!需)不需要|不必|无|(?<!吃)不吃|"
    r"(?<!服)不服用|不再吃|不在吃|没吃了?"
    # 带谓词/完成体的否定：「没用过/没做过化疗/没有感染过HIV」
    r"|没(?:有)?(?:再|在)?(?:吃|服用|口服|服|用|喝|注射|打|做|接受|"
    r"进行|感染|得)(?:过|了)?)"
    r"[^，。；,.!?！？\n]{0,4}$"
)
#: 否定词之后必须是纯粹的用药动词短语，才算否认用药；
#: 「没有胃病/没有贫血/没有高血压能吃」否定的是无关症状，
#: 药物仍按在用作相互作用检查（第一百四十五轮 [4]）
_NEGATED_USE_VERB_RE = re.compile(
    r"^(?:法|办法)?"
    r"(?:再|在|有|已经?|正在|目前|这几天)?"
    r"(?:吃|服用|口服|服|使用|用|喝|饮|注射|打|做|接受|进行|"
    r"感染|得|含服|滴|喷)"
    r"(?:过|了)?"
    r"(?:任何|一点|这个药|这种药|那种药)?$"
)


def _negated_use_prefix_matches(prefix: str) -> bool:
    """否定前缀是否确在否认用药（而不是否认无关症状）。"""
    match = _NEGATED_USE_PREFIX.search(str(prefix or ""))
    if match is None:
        return False
    tail = match.group(0)
    body = re.sub(
        r"^(?:不需要|不必|无需|不用|不要|没有|没|未|无|否认|并非|"
        r"不再|不在|不)",
        "",
        tail,
    )
    if not body:
        return True
    return _NEGATED_USE_VERB_RE.match(body) is not None


#: 双重否定表示仍在用药：「不得不吃华法林/不能不吃华法林」
_USE_DOUBLE_NEGATION = re.compile(
    r"(?:不得不|不能不|没法不|无法不|忍不住|不是不|并非不|"
    r"(?:不是|并非|并不是)(?:没|没有|未))"
    r"(?:再|继续)?(?:吃|服用|服|用|口服|注射|打|喝|饮)?\s*$"
)
#: 英文双重否定：「can't stop taking warfarin」
_USE_DOUBLE_NEGATION_EN = re.compile(
    r"(?:can'?t|cannot|can not|won'?t|will not|unable to)\s+"
    r"(?:stop|quit|cease)\s+(?:taking|using)\s*$",
    re.IGNORECASE,
)
#: 单次漏服（今天没吃/漏服了一次）仍属当前用药，不是未用药
_DOSE_MISSED_PREFIX = re.compile(
    r"(?:今天|今早|今晨|早上|中午|晚上|今晚|昨天|昨晚|昨夜|"
    r"大前天|大前晚|(?<!大)前天|(?<!大)前晚|刚才|这次|这一顿|这顿|"
    # 「周一起就没吃」：星期语序与 triage 同口径
    # （第一百六十九轮 [4]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"[0-9一二两三四五六七八九十]+(?:天|日)来?|几天|数天|两三天|"
    r"[0-9一二两三四五六七八九十]+周来?|几周)"
    r"[^，。；,.!?！？\n]{0,6}"
    r"(?:没吃|未吃|没有吃|没服用|未服用|没有服用|没服|未服|没有服|"
    r"没口服|漏服用?|忘(?:记)?服用?|少吃)"
)
#: 宾语前置的近期漏服（没吃华法林三天了/未服用华法林两周）：时长
#: 在药名之后同样按当前用药处理（第九十四轮 [7]）。中间片段是
#: 漏服宾语，用于核对漏的是不是本药（第九十五轮 [16]）
_DOSE_MISSED_OBJECT_FIRST = re.compile(
    r"(?:没吃|未吃|没有吃|没服用|未服用|没有服用|没服|未服|没有服|"
    r"没口服|漏服用?|忘(?:记)?服用?)"
    r"([^，。；,.!?！？\n]{0,12}?)"
    # 时长也可能落在下一分句（华法林没有吃，已经三天了）
    # （第一百六十轮 [3]）
    r"(?:[，,]\s*(?:已经|已|有|都|差不多|大概|大约)?\s*)?"
    r"[0-9一二两三四五六七八九十]+(?:天|日|周)"
)


_DOSE_MISSED_TIME_OBJ_AFTER = re.compile(
    r"(?:今天|今早|今晨|早上|中午|晚上|今晚|昨天|昨晚|"
    r"昨夜|大前天|大前晚|(?<!大)前天|(?<!大)前晚|刚才|这次|这一顿|这顿|"
    # 「周一起没吃华法林」与 triage 同口径（第一百六十九轮 [4]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"[0-9一二两三四五六七八九十]+天来?|"
    r"[0-9一二两三四五六七八九十]+周来?|几天|数天|两三天|几周)"
    r"[^，。；,.!?！？\n]{0,8}?"
    r"(?:没吃|未吃|没有吃|没服用|未服用|没有服用|"
    r"没服|未服|漏服用?)"
    r"\s*([一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})"
)
_DOSE_MISSED_TIME_OBJ_BEFORE = re.compile(
    r"([一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})\s*(?:也|都|还|仍)?\s*"
    r"(?:今天|今早|今晨|早上|中午|晚上|今晚|昨天|"
    r"昨晚|昨夜|大前天|大前晚|(?<!大)前天|(?<!大)前晚|刚才|"
    # 星期语序同样参与「他说周一没吃」式宾语归属
    # （第一百六十九轮 [4]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"[0-9一二两三四五六七八九十]+天来?|"
    r"[0-9一二两三四五六七八九十]+周来?)"
    r"[^，。；,.!?！？\n]{0,4}?"
    r"(?:没吃|未吃|没有吃|没服用|未服用|没有服用|漏服用?)"
)

#: 纯代词/副词宾语（「我已经」「都」）：整项只是主语或助词而不是
#: 药名；不能对整项做裸子串过滤，否则他汀/他克莫司/他达拉非会被
#: 「他」误删（第九十九轮 [2][5]）
_DOSE_OBJ_PURE_STOP_RE = re.compile(
    r"^(?:(?:我们|我|你|他|她|本人|已经|已|还|也|都|仍|刚|才|就|又|再|"
    # 主语/介词片段（我从/我大）不是药名宾语（第一百六十九轮 [4]）
    r"从|自|打|在)\s*)+$"
)


def _missed_dose_obj_items(raw: str) -> list:
    """漏服宾语的药名项：转折词取末项，并列词逐项拆分。

    「华法林和二甲双胍」→[华法林, 二甲双胍]：任一命中本药都算
    本药漏服（第九十八轮 [4]）。只有整项都是代词/副词（「我已经」）
    才丢弃；不能做裸子串过滤，否则含「他」的药名（他汀/他克莫司/
    他达拉非）会被整项误删（第九十九轮 [2][5]）。
    """
    raw = str(raw or "").strip()
    if any(word in raw for word in ("但", "而")):
        raw = re.split(r"[但而]", raw)[-1]
    items = []
    for piece in re.split(r"[和及与或]", raw):
        obj = re.sub(
            r"^[了啦啊呀但而和及与或的着]+|[了啦啊呀但而和及与或的着]+$",
            "",
            piece.strip(),
        )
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


def _clean_missed_dose_obj(raw: str) -> str:
    items = _missed_dose_obj_items(raw)
    return items[0] if items else ""


#: 时间词在主语之前的漏服（今天华法林没吃）
_DOSE_MISSED_TIME_LEAD = re.compile(
    r"(?:今天|今早|今晨|早上|中午|晚上|今晚|昨天|昨晚|昨夜|"
    r"大前天|大前晚|(?<!大)前天|(?<!大)前晚|刚才|"
    # 「周一华法林没吃」同样按时间前置处理（第一百六十九轮 [4]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"[0-9一二两三四五六七八九十]+天来?|"
    r"[0-9一二两三四五六七八九十]+周来?)"
    r"\s*([一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})\s*"
    r"(?:也|都|还|仍)?\s*"
    r"(?:没吃|未吃|没有吃|没服用|未服用|没有服用|漏服用?)"
)


def _missed_dose_time_names_term(text: str, alias_lower: str) -> bool:
    """时间前置漏服的对象是否本药（今天没吃华法林/华法林今天没吃）。"""
    text = str(text or "")

    def names(alias: str, items) -> bool:
        return any(
            alias in item.lower() or item.lower() in alias
            for item in items
        )

    # 宾语在时间词之前（华法林今天没吃）：该形态独占判定，
    # 非本药时不回退去绑定句尾他药（第九十八轮 [4]）
    for match in _DOSE_MISSED_TIME_OBJ_BEFORE.finditer(text):
        items = _missed_dose_obj_items(match.group(1))
        if not items:
            continue
        return names(alias_lower, items)
    # 宾语在动词之后（今天没吃华法林和二甲双胍）
    for match in _DOSE_MISSED_TIME_OBJ_AFTER.finditer(text):
        items = _missed_dose_obj_items(match.group(1))
        if not items:
            continue
        return names(alias_lower, items)
    # 时间词在主语之前（今天华法林没吃）
    for match in _DOSE_MISSED_TIME_LEAD.finditer(text):
        items = _missed_dose_obj_items(match.group(1))
        if items and names(alias_lower, items):
            return True
    return False


def _missed_dose_names_term(text: str, alias_lower: str) -> bool:
    """宾语前置漏服的对象是否就是本药（阿司匹林没吃三天了→否）。"""
    text = str(text or "")
    alias_lower = str(alias_lower or "").lower()
    if not alias_lower:
        return False
    for match in _DOSE_MISSED_OBJECT_FIRST.finditer(text):
        obj = (match.group(1) or "").strip().lower()
        if obj and (alias_lower in obj or obj in alias_lower):
            return True
        if obj:
            continue
        # 「没吃三天了」：宾语在动词之前（华法林没吃三天了）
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
        ).strip().lower()
        if obj and (alias_lower in obj or obj in alias_lower):
            return True
    return _missed_dose_time_names_term(text, alias_lower)
#: 依从性限定词：「没有按时吃/未规律服用」仍是当前用药，不是未用药
_ADHERENCE_USE_PREFIX = re.compile(
    r"(?:按时|规律|按医嘱|遵医嘱|每天|天天|坚持|准时|定点|按顿|按需)"
)
#: 「没有停用」「不要停药」表示仍在用药，不能当作未用药
_NEGATED_STOP_PREFIX = re.compile(
    r"(?:没有|没|未|无|不要|不用|不必|不需要|无需|避免|并非"
    r"|不能|不可|不宜|不让|不应|不准|别"
    # 医嘱式否定：「不擅自/请勿/切勿/不得停用华法林」= 仍在用药
    r"|不擅自|不自行|不随意|不轻易|不随便|不推荐|不主张"
    r"|请勿|切勿|切忌|不得(?!不)|不允许|禁止)"
    # 裸「停」也要覆盖：「没有停华法林」「不要停」都是仍在用药
    r"[^，。；,.!?！？\n]{0,4}(?:停用|停药|停服|停止服用|不再服用|停过|间断|中断|停)\s*$"
)
#: 明确停药/停服的表述才算当前未用药
_STOPPED_USE_PREFIX = re.compile(
    r"(?:已经|已|刚刚|刚|最近|早就|现已|目前)?\s*"
    r"(?:停用了|停用|停药|停服|停止服用|不再服用|停了|停掉|已停)\s*$"
)
#: 药名之后的停药表述：「华法林已经停用两个月了」
#: 只允许时间表达式出现在药名与停药动词之间，避免「准备停药/头痛停了」
_STOPPED_USE_SUFFIX = re.compile(
    r"^(?:前段时间|前阵子|前一阵|上个月|上周|上上个月|昨天|前天|"
    r"去年|前年|上年|"
    r"前几天|前几周|前几个月|前几年|最近|目前|现在|"
    r"[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*(?:月|天|周|年)"
    r"\s*(?:多)?(?:前|以来)?)?"
    r"\s*(?:我|本人|现在|目前)?\s*"
    r"(?:已经|已|刚刚|刚|早就|就|才|后来|之后)*\s*"
    r"(?:停用了|停用(?!时间|时候|日子|那天|没|不)"
    r"|停药(?!时间|时候|日子|那天|没|不)"
    r"|停服(?!时间|时候|日子|那天|没|不)"
    r"|停止服用(?!时间|时候|日子|那天|没|不)|不再服用|停了"
    # 「停的时间不长/停药没多久/停药不长时间」不是已停药：近期
    # 停药仍按当前用药检查（第九十四/九十五轮）
    r"|停的(?!时间|时候|日子|那天|话)|停掉"
    r"|已停药(?!时间|时候|日子|那天|没|不)"
    r"|已停用(?!时间|时候|日子|那天|没|不)"
    r"|已停服(?!时间|时候|日子|那天|没|不)"
    r"|已停止(?!时间|时候|日子|那天|没|不)"
    r"|已停(?!用|药|服|止|时间|时候|日子|那天)"
    # 药名后的完成体否定同样是停药：「华法林我不吃了」
    r"|不吃了|不再吃了|不用吃了"
    # 药名后置的否定：「阿司匹林我没在吃/我没有在吃/没吃过」
    r"|没在吃|没在服用|没在吃药|不在吃|未在服用|未服用"
    r"|没有在吃|没有在服用|没有吃|没有服用|没吃过(?!量)"
    r"|没有用过|没用过|未服用过|没吃了?)"
    # 「还没吃完/没吃够」表示仍在服用，不是停药
    r"(?![完够满])"
    r"(?!\s*(?:可以吗|行吗|好吗|行不行|可以么|可不可以|好不好|"
    r"能停吗|可以吧|是否|吗|不行|会怎样))"
)
#: 药名前的意图/计划词（我想把华法林停掉）：药名后的停药动词
#: 仍属意向，当前仍在用药（第一百一十四轮 [6]）
_INTENT_BEFORE_OBJECT = re.compile(
    r"(?:想|打算|准备|计划|考虑|要不要|是否|能|能否|能不能|可以|可否|"
    r"该不该|需不需要|应不应该)\s*(?:把|将)?\s*$"
)
#: 药名之后的疑问尾：「停用华法林可以吗/行吗/好吗」是意向询问，
#: 当前仍在用药（第一百零一轮 [11]）。只在药名前已有停药动词时
#: 参与判断，避免把「吃华法林吗」这类普通问句误当意向
_STOP_QUESTION_SUFFIX = re.compile(
    r"^\s*(?:可以吗|行吗|好吗|行不行|可以么|能行吗|能不能|可不可以|"
    r"好不好|能停吗|可以吧|可以停药吗|是否|吗|么)"
)
# 第185轮 [3]：停药动词后接疑问/担忧谓语（停药有风险吗/停用需要注意
# 什么/停药可以吃布洛芬吗/停用注意事项有哪些）是询问而非陈述已停药，
# 按仍在用药处理
_STOP_QUERY_PREDICATE_RE = re.compile(
    r"(?:有(?:什么|啥)?风险|有哪些风险|风险大吗|有危险|危险吗|"
    r"有影响|会影响|要紧吗|需要注意|注意(?:什么|哪些|事项)|要注意|"
    r"有什么(?:危害|影响|副作用)|怎么办|怎么停|"
    r"可以吃|可以服|能吃|能服|能不能吃|可不可以吃|能否吃|"
    r"会不会|是否)"
    r"|[吗么][？?]?\s*$|[？?]\s*$"
)
#: 第185轮复核 [8]：分句内含明确停药时长（两年了呢/两年后可以吃）
#: 时是已停药的陈述，不能把语气词或对另一药的「能吃」当停药疑问
_STOP_DURATION_IN_CLAUSE_RE = re.compile(
    r"(?:半年|大半年|好几年|好久|很久|"
    r"[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*"
    r"(?:月|天|日|周|星期|年))"
)


def _stop_suffix_asks_question(suffix: str) -> bool:
    clause = re.split(
        r"[，。；;,.!?！？\n]", str(suffix or ""), maxsplit=1
    )[0]
    if not clause:
        return False
    if _STOP_DURATION_IN_CLAUSE_RE.search(clause) is not None:
        return False
    return _STOP_QUERY_PREDICATE_RE.search(clause) is not None

#: 药名之后的换药语序：「华法林两年前就改成氯吡格雷了」：本药已被
#: 换掉，不应按在用药物参与相互作用检查（第一百零九轮 [16]）。
#: 只有换药目标确实是另一种已知药物时才算换药：剂量/频次/剂型/
#: 服法变化（改成吃半片、改为隔天一次、换成肠溶片）仍在服用
#: （第一百一十轮 [1][7][11]）。
#: 第185轮 [7]：长备选（换成了/改成了）必须排在短备选（换成/改成）
#: 之前，否则 group(1) 会多出「了」；补齐改用/改吃/改服/换用/换吃/换服
_SWITCH_VERB_SUFFIX_RE = re.compile(
    r"^[^，。；,.!?！？\n]{0,12}?(?:换成了|改成了|换为了|改为了|"
    r"改用|改吃|改服|换用|换吃|换服|改为|改成|换成|换为)"
    r"\s*(.{1,20})"
)
#: 换药目标里可先剥掉的口语服法/程度前缀
_SWITCH_TARGET_PREFIX_RE = re.compile(
    r"^(?:了|为|吃了?|服用|口服|含服|嚼服|继续|仍|还|只|每次|每天|"
    r"改吃|改用|改服|换吃|换用|换服)\s*"
)
#: 第185轮 [7]：英文换药语序（switched/changed from X to Y）
_EN_SWITCH_VERB_PREFIX_RE = re.compile(
    r"\b(?:switched|changed|moved|transitioned)\s+from\s+[^.;,!?]{0,30}?$",
    re.IGNORECASE,
)
_EN_SWITCH_TO_SUFFIX_RE = re.compile(
    r"^\s*(?:over\s+)?to\s+(.{1,40})",
    re.IGNORECASE,
)


def _switch_target_is_known_drug(target: str) -> bool:
    """换药目标是否以已知药物别名开头（剥掉口语服法前缀后）。"""
    text = str(target or "").strip()
    for _ in range(3):
        stripped = _SWITCH_TARGET_PREFIX_RE.sub("", text)
        if stripped == text:
            break
        text = stripped
    text = text[:16].lower()
    if len(text) < 2:
        return False
    for group_items in DRUG_GROUPS.values():
        for _canonical, aliases in group_items:
            for alias in aliases:
                lowered = alias.lower()
                if len(lowered) >= 2 and text.startswith(lowered):
                    # 第186轮 [12]：药名后紧跟转折/否定/问尾（但还没换、
                    # 行不行、吗）说明并未真的换到该药
                    rest = text[len(lowered):]
                    if _SWITCH_TARGET_NEGATED_TAIL_RE.match(rest):
                        continue
                    return True
    return False


#: 第185轮复核 [0]：换药疑问/意向语境（能否改服/可以改用/打算换成…）
#: 仍是询问，当前仍在服用原药，不能按已换药停用
#: 第186轮 [12]：补 A-not-A 疑问尾（行不行/好不好/对不对…）
_SWITCH_INTENT_MARKER_RE = re.compile(
    r"能否|能不能|可不可以|可以|可否|要不要|该不该|应不应该|是否|"
    r"行不行|好不好|对不对|成不成|稳妥不稳妥|安全不安全|合适不合适|"
    r"打算|准备|计划|考虑|想|怎么|如何|何时|什么时候|"
    r"吗|么|[？?]"
)
#: 第186轮 [12]：换药目标后紧跟转折/否定/问尾说明没有真的换药
_SWITCH_TARGET_NEGATED_TAIL_RE = re.compile(
    r"^(?:但|但是|可是|不过|然而|却|而是|结果|还?没|尚未|未|没|"
    r"行不行|好不好|对不对|成不成|吗|么|[？?])"
)
#: 第186轮 [12]：换药动词前的否定（还没换成/没有改为/不建议换）
_SWITCH_NEGATED_BEFORE_RE = re.compile(
    r"(?:还没|还没有|没有|没|未|尚未|不曾|不易|不好|不应|不宜|不用|"
    r"不要|不想|不打算|不考虑|不准备|不|别|勿|否认|排除)\s*"
    r"(?:有)?\s*(?:打算|准备|计划|考虑|想|能|要|再)?\s*$"
)
#: 第187轮 [9]：换药目标所在分句之后（同句内跨逗号）的转折/否定续句
#: （「改成氯吡格雷，但是还没有换」「换成氯吡格雷，但还没换」）
#: 第187轮复核 [8]：否定必须指向换药动作本身，「没有改变剂量/
#: 没有改动服法」这类剂量不变描述不算
_SWITCH_TRAILING_NEGATION_RE = re.compile(
    r"^[\s，,、]*(?:(?:但是|但|可是|不过|然而|却|只是|结果|其实|"
    r"实际上)\s*)?"
    # 第188轮 [9]：连接词与否定词之间允许插入主语/时间副词
    # （但我还没有换 / 我还没换 / 医生说不换）
    # 第189轮 [6]：补持续/转折副词（一直/还是/到现在/仍然）与
    # 转述动词（医生说不换/建议别换），并支持裸「不换」（现在不换/
    # 不打算换/不建议换）
    r"(?:(?:我|我们|本人|患者|医生|大夫|药师|护士|目前|现在|暂时|"
    r"至今|真的|其实|一直|还是|仍然|仍|仍旧|到现在|直到现在|"
    r"实际|实际上|并|也|都)\s*){0,3}"
    r"(?:(?:说|建议|嘱咐|叮嘱|让|叫|要求|表示|认为|"
    r"告诉(?:我|我们|患者)?)\s*)?"
    r"(?:还没有?|还没|尚未|未曾|没有|没|未|不曾|并未|并没有|先不|"
    r"暂时不|别|不要|不)\s*"
    r"(?:有)?\s*(?:开始|去|实际|真正|真的|来得及|再|换过|换药|"
    r"建议|打算|准备|计划|考虑|想|能|要)?\s*"
    r"(?:换|改)(?!变|动|善|进)"
    r"(?![^，。；,.!?！？]{0,4}(?:剂量|用法|服法|吃法|用量|频次|"
    r"次数|时间|片|毫克|mg))"
)
#: 第187轮 [12]：换药目标所在分句之后（同句内跨逗号）的纯疑问尾
#: （「换成氯吡格雷，行不行？」「可以吗」）。复核 [8]：只认紧跟
#: 标点/句尾的反问尾——「能不能吃布洛芬/是不是不能吃/要不要加/
#: 吗丁啉…」是询问下一药或另一事项，不是对换药本身的反问
_SWITCH_TRAILING_QUESTION_RE = re.compile(
    r"^[\s，,、]*(?:(?:这样|这么|那样)\s*)?(?:行不行|好不好|对不对|"
    r"成不成|可以不可以|可不可以|可以吗|能行吗|行吗|好吗|合适吗|"
    r"稳妥吗|安全吗)(?:\s*[啊呀呢么])?(?![^，。；,.!?！？])"
)
#: 第186轮 [12]：英文换药前的否定/疑问框架
_EN_SWITCH_NEGATION_RE = re.compile(
    r"\b(?:haven'?t|hasn'?t|hadn'?t|didn'?t|don'?t|doesn'?t|won'?t|"
    r"wasn'?t|weren'?t|not|never|no)\b",
    re.IGNORECASE,
)
_EN_SWITCH_INTENT_RE = re.compile(
    r"\b(?:should|can|could|would|may|might|shall|will|do|did|am|is|are|"
    r"whether|if)\b[^.;,!?]{0,30}?\b(?:switch(?:ed)?|change(?:d)?|"
    r"move(?:d)?|transition(?:ed)?)\b"
    r"|\b(?:think(?:ing)?\s+(?:about|of)|plan(?:ning)?\s+to|consider(?:ing)?)"
    r"\s+(?:switch|chang)",
    re.IGNORECASE,
)
_SWITCH_VERB_CORE_RE = re.compile(
    r"(?:换成了|改成了|换为了|改为了|改用|改吃|改服|换用|换吃|换服|"
    r"改为|改成|换成|换为)"
)


def _switched_away_to_drug(
    suffix: str, prefix: str = "", follow: str = ""
) -> bool:
    """suffix 是否以「改为/换成 <另一已知药物>」表示已换药。

    第187轮 [9][12]：follow 为换药目标所在分句之后、同一句内的文本；
    逗号后的「但是还没有换/但还没换」否定续句与「行不行/可以吗」
    疑问尾同样说明并未真的换药，仍按在服原药处理。"""
    text = str(suffix or "")
    match = _SWITCH_VERB_SUFFIX_RE.match(text)
    if match is None:
        return False
    # 第186轮 [12]：换药动词前的否定（还没换成/没有改为）不是已换药
    verb = _SWITCH_VERB_CORE_RE.search(match.group(0))
    if verb is not None:
        pre_verb = (
            str(prefix or "")
            + text[:match.start()]
            + match.group(0)[:verb.start()]
        )[-16:]
        if _SWITCH_NEGATED_BEFORE_RE.search(pre_verb) is not None:
            return False
    if _SWITCH_INTENT_MARKER_RE.search(text) is not None:
        return False
    if _SWITCH_INTENT_MARKER_RE.search(str(prefix or "")) is not None:
        return False
    follow_text = str(follow or "")
    if follow_text and (
        _SWITCH_TRAILING_NEGATION_RE.match(follow_text) is not None
        or _SWITCH_TRAILING_QUESTION_RE.match(follow_text) is not None
    ):
        return False
    return _switch_target_is_known_drug(match.group(1))


def _switched_away_to_drug_en(prefix: str, suffix: str) -> bool:
    """第185轮 [7]：英文「switched/changed from X to Y」换药。
    第186轮 [12]：换药前的否定（haven't switched）与疑问/意向
    （should I switch）按仍在服用原药处理。"""
    prefix_text = str(prefix or "")
    if _EN_SWITCH_VERB_PREFIX_RE.search(prefix_text) is None:
        return False
    if _EN_SWITCH_NEGATION_RE.search(prefix_text) is not None:
        return False
    if _EN_SWITCH_INTENT_RE.search(prefix_text) is not None:
        return False
    match = _EN_SWITCH_TO_SUFFIX_RE.match(str(suffix or ""))
    if match is None:
        return False
    return _switch_target_is_known_drug(match.group(1))
#: 药名后的括号停药标注：「阿司匹林（已停用）」「（停用 2 个月）」：
#: 括号内容只说明停药，药名退出在用名单（第一百零二轮 [18]）。
#: 时长与 api_server 的停药时长同口径：复合时长（两周半/半年多/
#: 两个月零五天）同样是停药（第一百零四轮 [15]）
_BRACKET_STOP_SUFFIX = re.compile(
    r"^\s*[（(]\s*(?:已停用|已停药|已停服|停用中|已停了|已停止使用|"
    r"已停止|已停|停掉了|已停掉了|停止了|停药|停服|停用|停了|不吃了|"
    r"不再吃了|停止服用|不再服用|stopped|discontinued)了?"
    r"(?:\s*(?:[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*"
    r"(?:多|半|来)?\s*(?:天|日|周|星期|个月|月|年)(?:半|多|来)?"
    r"(?:\s*(?:左右|前后|以上|以内))?"
    r"(?:\s*零\s*[0-9一二三四五六七八九十]+\s*(?:天|日))?"
    r"|大半年|半年(?:\s*多)?|好几年|好久|很久))?"
    r"\s*[）)]",
    re.IGNORECASE,
)
def _bracket_stop_is_recent(suffix: str) -> bool:
    """括号式停药是否只是 ≤2 周/时间点近期停药（仍按当前用药）。

    与 api_server._context_medication_names 的近期口径一致：
    「华法林（停药2周）」仍参与相互作用检查，「（停药两个月）」
    才退出在用名单（第一百一十八轮 [6]）。
    """
    import re as _re

    for bracket in _re.finditer(
        r"[（(]([^）)]{0,60})[）)]", str(suffix or "")
    ):
        content = bracket.group(1)
        if _re.search(
            r"(?:今天|今早|今晨|昨晚|昨天|前天|上周|上星期|上周末|上礼拜|几天|"
            r"(?<![0-9一二两三四五六七八九十])"
            r"(?:1|一)\s*(?:个)?\s*(?:周|星期)(?:半)?|"
            r"(?<![0-9一二两三四五六七八九十])"
            r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期)(?!半)|"
            r"[0-9一二两三四五六七八九十]+\s*(?:天|周)前)",
            content,
        ) and not _re.search(
            r"(?:个月|月|年|半年|大半年|好久|很久)", content
        ):
            return True
    return False


#: 药名之后的既往用药：「阿司匹林以前吃过」「阿司匹林之前用过」。
#: 必须带明确的既往时间词：裸「吃过了」是今天已服药（依从），不是停药
_PAST_USE_SUFFIX = re.compile(
    r"^(?:\s*(?:我|本人))?\s*(?:以前|之前|曾经|曾|既往|过去)\s*"
    r"(?:吃过|服用过|服过|用过)(?!量)"
    # 第192轮 [6]：相对时间词（去年/上个月…）同样可是既往用药
    r"|^(?:\s*(?:我|本人))?\s*(?:去年|前年|上年|上个月|上月|"
    r"上上个月)\s*(?:吃过|服用过|服过|用过)(?!量)"
)
#: 「想/打算/准备停用华法林」「打算不吃华法林」是意图，当前仍在用药
_INTENT_STOP_PREFIX = re.compile(
    r"(?:想|打算|准备|计划|考虑|要不要|是否|让|叫我|建议|嘱咐|叮嘱|要求|医嘱"
    # 情态疑问「能/可以/可否停用X吗」是意向询问，当前仍在用药：
    # 与药名后语序的 _INTENT_STOP_SUFFIX 对齐（第一百轮 [3]）
    r"|能|能否|能不能|可以|可否|该不该|需不需要|应不应该)"
    r"[^，。；,.!?！？\n]{0,4}"
    # 第188轮 [10]：停药动词表与 _STOPPED_USE_PREFIX 对齐，
    # 「想/打算停止服用华法林」是意向而非已停药
    r"(?:停用|停药|停服|停了|停掉|不吃了|不吃|不再吃|不用吃了|不用吃|"
    r"不服|不喝|不服用|不再服用|不用服用|不再服|不口服|"
    r"停止服用|停止使用|停止服药|停止吃药|停止|暂停服用|暂停|"
    r"不做化疗|不化疗|不再化疗|停止化疗|暂停化疗)\s*$"
)
#: 「准备停药/能停药吗」是意向或疑问，不能当作已停药
_INTENT_STOP_SUFFIX = re.compile(
    r"^[^，。；,.!?！？\n]{0,4}"
    r"(?:准备|打算|计划|想要|想|考虑|能|能否|能不能|可以|可否|"
    r"是否|要不要|该不该|何时|什么时候)\s*"
    r"(?:停用|停药|停服|停了|停掉|不吃了|不吃|不再吃|不用吃了|"
    r"不服用|不再服用|不用服用|不再服|"
    r"停止服用|停止使用|停止服药|停止吃药|停止|暂停服用|暂停|"
    r"不做化疗|不化疗|不再化疗|停止化疗|暂停化疗)"
)
#: 药名之前带时长的停药表述：「我已经停用两个月的华法林」
_STOPPED_USE_PREFIX_LONG = re.compile(
    r"(?:已经|已|早就|刚刚|刚)?\s*(?:停用|停药|停服|停止服用|不再服用|停了)"
    # 间隔不能跨越「快/将近/接近」：停药快半个月还没到 15 天
    # （第一百六十六轮 [5][12]）
    r"(?:(?!快|将要|即将|将近|接近|马上|就要|差不多)[^，。；,.!?！？]){0,6}?"
    r"(?:月|天|周|年)(?:了|多)?\s*的?\s*$"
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
_LONG_STOP_SELF_REFERENCES = (
    "这个药", "该药", "此药", "这种药", "那种药", "它", "这个", "该",
)
#: 药物类别词 → 同类药名线索（只有类别一致才算自指）
_LONG_STOP_CATEGORY_HINTS = {
    "抗凝药": (
        "warfarin", "heparin", "rivaroxaban", "dabigatran",
        "apixaban", "edoxaban", "enoxaparin", "clopidogrel",
        "aspirin", "抗凝", "华法林", "肝素", "利伐沙班", "达比加群",
        "阿哌沙班", "依诺肝素", "氯吡格雷", "阿司匹林",
    ),
    "抗凝药物": (
        "warfarin", "heparin", "rivaroxaban", "dabigatran",
        "apixaban", "edoxaban", "enoxaparin", "clopidogrel",
        "aspirin", "抗凝", "华法林", "肝素", "利伐沙班", "达比加群",
        "阿哌沙班", "依诺肝素", "氯吡格雷", "阿司匹林",
    ),
    "化疗药": (
        "methotrexate", "cisplatin", "fluorouracil", "paclitaxel",
        "cyclophosphamide", "doxorubicin", "化疗", "甲氨蝶呤", "顺铂",
        "氟尿嘧啶", "紫杉醇", "环磷酰胺", "多柔比星",
    ),
    "化疗药物": (
        "methotrexate", "cisplatin", "fluorouracil", "paclitaxel",
        "cyclophosphamide", "doxorubicin", "化疗", "甲氨蝶呤", "顺铂",
        "氟尿嘧啶", "紫杉醇", "环磷酰胺", "多柔比星",
    ),
    "免疫抑制剂": (
        "methotrexate", "cyclosporine", "tacrolimus", "azathioprine",
        "免疫抑制", "甲氨蝶呤", "环孢素", "他克莫司", "硫唑嘌呤",
    ),
    "激素": (
        "prednisone", "prednisolone", "dexamethasone",
        "methylprednisolone", "hydrocortisone", "激素", "泼尼松",
        "强的松", "地塞米松", "甲泼尼龙", "氢化可的松", "糖皮质激素",
    ),
    "糖皮质激素": (
        "prednisone", "prednisolone", "dexamethasone",
        "methylprednisolone", "hydrocortisone", "激素", "泼尼松",
        "强的松", "地塞米松", "甲泼尼龙", "氢化可的松", "糖皮质激素",
    ),
}


def _normalize_long_stop_token(token: str) -> str:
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


def _long_stop_token_is_determiner(token: str) -> bool:
    """宾语是否只是辅助词/代词（没有点名任何药名）。"""
    token = str(token or "").strip()
    changed = True
    while changed and token:
        changed = False
        if token in _LONG_STOP_SELF_REFERENCES:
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
    return not token or token in _LONG_STOP_SELF_REFERENCES


def _segment_ends_with_drug_name(segment: str) -> bool:
    """分句是否以药名结尾（「阿司匹林，停了半年」）。"""
    tail = re.sub(
        r"[（(【「『][^）)】」』]{0,20}[）)】」』]\s*$", "",
        str(segment or "").strip(),
    ).rstrip("，,、;； \t")
    if not tail:
        return False
    tail = tail[-16:]
    for group_items in DRUG_GROUPS.values():
        for _canonical, aliases in group_items:
            if any(
                tail.endswith(alias.lower()) for alias in aliases
            ):
                return True
    return False


#: 当前药自身的剂型后缀（「阿司匹林肠溶片」的「肠溶片」）：窗口从
#: 药名之后开始，首段残留的剂型词不是第二种药（第八十四轮）
_DRUG_FORM_SUFFIX_RE = re.compile(
    r"^(?:肠溶|缓释|控释|分散|咀嚼|泡腾|软|硬)?"
    r"(?:片剂|胶囊剂|胶囊|颗粒|片|丸|散|口服液|滴剂|喷雾剂|贴剂|"
    r"注射液|混悬液|糖浆)"
)


def _window_mentions_other_drug(prefix: str, alias_lower: str) -> bool:
    """停药动词前的文本是否点名了另一种药（不是当前药）。"""
    segments = re.split(
        r"[，。；;,.!?！？\n]",
        normalize_brand_drug_names(str(prefix or "")),
    )
    for index, segment in enumerate(segments):
        # 剂量/频次片段（每天一片/3mg bid）不是药名（第一百二十九轮 [11]）
        segment = re.sub(
            r"(?:每天|每日|每晚|每早|每周|一天|一日)\s*"
            r"[一二两三四五六七八九十0-9]*\s*(?:次|片|粒|颗)"
            r"|[0-9一二两三四五六七八九十半几]+\s*"
            r"(?:mg|毫克|克|g|片|粒|丸|袋|包|支|瓶|滴|毫升|ml|单位|iu|"
            r"颗|枚|贴|吸)",
            "",
            segment,
        )
        lowered = segment.lower()
        if not lowered.strip():
            continue
        if index == 0:
            # 首段紧接当前药别名：剥掉本身的剂型词再判断
            stripped = _DRUG_FORM_SUFFIX_RE.sub("", segment.strip())
            if not stripped:
                continue
            segment = stripped
            lowered = segment.lower()
        if clause_mentions_drug_clause(segment):
            return True
        for group_items in DRUG_GROUPS.values():
            for _canonical, aliases in group_items:
                for alias in aliases:
                    alias_l = str(alias).lower()
                    if len(alias_l) < 2 or alias_l in alias_lower:
                        continue
                    if alias_l in lowered:
                        return True
    return False


#: 顿号列表共享停药：「华法林、阿司匹林都停了两年」：群标记动词
#: 作用于整个列表，列表中的每种药都按已停用（第一百零七轮 [17]）。
#: 允许列表与群标记之间隔一个逗号（「A、B，都停了两年」，
#: 第一百零八轮 [16]）
_LIST_SHARED_STOP_RE = re.compile(
    r"^[^。；.!?！？\n]{0,24}?"
    r"(?:都|也|均|全都|都已|均已|也都)(?:已经)?\s*"
    r"(?:停用了|停用|停药|停服|停止了|停掉了|停了|"
    r"不吃了|不再吃了|不再服用了?|停止服用了?|停止使用了?)"
)


def _list_shared_stop_matches(suffix: str, prefix: str = "") -> bool:
    """药名后的顿号列表（或列表末项）是否以共享停药动词收尾。"""
    text = str(suffix or "")
    list_prefix = bool(
        re.search(r"[、,，/＋和与及跟]$", str(prefix or "").rstrip())
    )
    if not list_prefix and not re.match(r"^[、,，/＋和与及跟]", text):
        return False
    if re.search(
        r"(?:还在|仍在|在用|在吃|在服用|没停|未停|尚未|不能停)", text
    ):
        return False
    match = _LIST_SHARED_STOP_RE.match(text)
    if match is None:
        return False
    span = match.group(0)
    if not list_prefix:
        comma_at = min(
            (pos for pos in (span.find("，"), span.find(",")) if pos >= 0),
            default=-1,
        )
        list_at = span.find("、")
        if comma_at >= 0 and (list_at < 0 or comma_at < list_at):
            # 共享停药窗口以逗号分句边界开头：群标记作用于逗号后的
            # 列表，不能把前一句的在用药也判停
            # （「今天吃了华法林，阿司匹林、氯吡格雷都停了两年」；
            # 第一百零九轮 [5]）
            return False
    tail = text[match.end():]
    if _STOP_QUESTION_SUFFIX.match(tail) is not None:
        # 「都停用吗/都停了可以吗/都停了是否安全」是意向询问，仍在
        # 用药（与单药 _STOPPED_USE_SUFFIX 的疑问尾同口径）
        # （第一百零八轮 [5][13]）
        return False
    return True


def _third_person_stop_subject(text: str) -> bool:
    """停药分句前最后一段是否只是第三人称主语（他/她去年…）。"""
    tail = str(text or "")
    if any(
        marker in _mask_family_marker_false_friends(tail[-16:])
        for marker in _FAMILY_MEDICATION_MARKERS
    ):
        # 「我儿子在吃华法林，他上个月停了」：第三人称指代前文的
        # 家属主语，停药属于该家属的药（第一百二十二轮 [2]）
        return False
    return re.search(
        r"(?:^|[，。；;,.!?！？\n])\s*(?:他们|她们|他|她|ta|TA)\s*"
        r"(?:已经|已|早就|都|快|目前|现在|之前|以前)?\s*"
        r"(?:去年|前年|上年|上个月|上月|上周|上上个月|前几年|近几年|近年|"
        r"[0-9一二两三四五六七八九十半几]+(?:个)?(?:多)?"
        r"(?:年|月|天|周|日|星期))?\s*$",
        tail,
    ) is not None


#: 停药动词前的剂量/频次片段（1颗/每天一片/3mg bid）：不是药名宾语
_DOSE_FREQ_OBJECT_RE = re.compile(
    r"^(?:"
    r"[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?\s*"
    r"(?:mg|毫克|克|g|片|粒|丸|袋|包|支|瓶|滴|毫升|ml|单位|iu|"
    r"颗|枚|贴|吸)"
    r"|(?:每天|每日|每晚|每早|每周|每次|隔天|隔日|每两天|"
    r"一天|一日)\s*"
    r"(?:[一二两三四五六七八九十0-9]+(?:\.[0-9]+)?|半)\s*"
    r"(?:次|片|粒|颗)"
    r"|qd|bid|tid|qn"
    r")$",
    re.IGNORECASE,
)


def _long_stop_applies_to_alias(window: str, alias_lower: str) -> bool:
    """长窗口里的远期停药是否指向当前药（而不是另一种药）。

    「华法林没吃完，阿司匹林停药一年了」：窗口扫到后一分句的停药，
    但停药动词前点名的是阿司匹林，不能据此把华法林判为已停用。
    """
    window = window or ""
    alias_lower = str(alias_lower or "").lower()
    for match in _LONG_STOP_CONTEXT.finditer(window):
        if _third_person_stop_subject(window[: match.start()]):
            # 「我在吃华法林，他去年停了」：家属的停药不适用于患者
            # 本人在用药物（第一百二十二轮 [2]）
            continue
        # 停药动词后可能紧跟药名宾语（去年停的阿司匹林）：
        # 宾语归属窗口向动词后多取 8 字（第一百零七轮 [1]）
        after_span = window[match.start(): match.end() + 8]
        after = _STOP_VERB_AFTER_OBJECT_RE.search(after_span)
        if after is not None:
            after_raw = after.group(1).strip()
            if not _long_stop_token_is_determiner(after_raw):
                after_token = _normalize_long_stop_token(after_raw)
                if (
                    len(after_token) >= 2
                    and not _STOP_TIME_OBJECT_RE.match(after_token)
                    and after_token not in _LONG_STOP_SELF_REFERENCES
                ):
                    if (
                        after_token in alias_lower
                        or alias_lower in after_token
                    ):
                        # 「停用华法林一年了」：停药宾语就是本药
                        return True
                    # 「停用阿司匹林一年了」：停药属于宾语点名的
                    # 另一种药，不能把当前药判为已停用（第九十九轮 [1]）
                    continue
        segments = re.split(
            r"[，。；;,.!?！？\n]", window[: match.start()]
        )
        before = segments[-1]
        if not before.strip() and len(segments) >= 2:
            # 「阿司匹林，停了半年」：药名在逗号前的分句；
            # 「大小便正常，已经停药」里的普通描述不是药名
            if _segment_ends_with_drug_name(segments[-2]):
                before = segments[-2]
        # 药名后带规格括号（阿司匹林（肠溶片）停了）：剥离括号再取药名
        before = re.sub(
            r"[（(【「『][^）)】」』]{0,20}[）)】」』]\s*$", "", before
        )
        before = re.sub(
            r"[（(【「『][^）)】」』（(]*$", "", before
        )
        before = before.rstrip("，,、;； \t")
        token_match = re.search(r"([一-龥A-Za-z0-9]{2,10})\s*$", before)
        raw_token = token_match.group(1).strip() if token_match else ""
        if _long_stop_token_is_determiner(raw_token) or re.match(
            r"(?:没有|没|未)(?:有)?\s*(?:吃|喝|服|用)", raw_token
        ):
            # 「已经停药半年」「没吃完，已经停药」：没有点名其他药。
            # 但「华法林没吃完，二甲双胍吃了两年，停了一年多了」的
            # 停药属于中间那条药名分句，不能归因到当前药（第八十二轮）
            if _window_mentions_other_drug(
                window[: match.start()], alias_lower
            ):
                continue
            return True
        if raw_token and _DOSE_FREQ_OBJECT_RE.match(raw_token):
            # 「华法林 每天一片（已停用两年）」：频次/剂量不是药名宾语；
            # 但窗口里点名了其它药时停药属于那条分句
            # （第一百二十九轮 [11]）
            if _window_mentions_other_drug(
                window[: match.start()], alias_lower
            ):
                continue
            return True
        token = _normalize_long_stop_token(raw_token)
        if len(token) < 2:
            # 无药名宾语：就是当前药
            return True
        if token in _LONG_STOP_SELF_REFERENCES:
            return True
        matched_reference = False
        for reference in ("这个药", "该药", "此药", "这种药", "那种药"):
            if reference in token:
                head = token.split(reference)[0].strip()
                matched_reference = True
                if (
                    not head
                    or head in alias_lower
                    or alias_lower in head
                ):
                    return True
                break
        if matched_reference:
            continue
        hints = _LONG_STOP_CATEGORY_HINTS.get(token)
        if hints is not None:
            # 「激素停了半年」只有当前药确属激素类才等价于本药
            if any(hint in alias_lower for hint in hints):
                return True
            continue
        if token in alias_lower or alias_lower in token:
            return True
        continue
    for match in _LONG_STOP_DAYS_WEEKS.finditer(window):
        if _third_person_stop_subject(window[: match.start()]):
            continue
        if _window_mentions_other_drug(
            window[: match.start()], alias_lower
        ):
            # 停药分句前点名了其它药：这次远期停药不属于当前药
            continue
        return True
    return False


#: 远期停药（周/天）：3 周以上、两周半、15 天以上的停药同样
#: 已超过近期窗口，按已停处理（第一百二十一轮 [6]）
_LONG_STOP_DAYS_WEEKS = re.compile(
    r"(?<![零半0-9一二三四五六七八九十])"
    r"(?:"
    # 时间在前：「两周半前停了」「30天前停的」
    r"(?:"
    r"(?:[3-9]|[1-9][0-9]+)\s*(?:个)?\s*(?:周|星期)"
    r"|(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期)半"
    r"|十[一二三四五六七八九]?\s*(?:个)?\s*(?:周|星期)"
    r"|[二三四五六七八九]十[一二三四五六七八九]?\s*(?:个)?\s*(?:周|星期)"
    r"|(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    # 快/将近/差不多 + 20 天以上按远期停药：与中文数词
    # 二十系列同口径（第一百六十九轮 [9]）
    r"1[5-9]\s*天"
    r"|(?:[2-9][0-9]|[1-9][0-9]{2,})\s*天"
    r"|(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)十[五六七八九]\s*天"
    r"|[二三四五六七八九]十[一二三四五六七八九]?\s*天"
    r")"
    r"\s*(?:前|以前|之前)?\s*(?:已经|已|早就|早|都)?\s*"
    r"(?:停了|停用|停药|停的(?!时间|时候|日子|那天|话)|停服|停止服用)"
    r"|"
    # 停药动词在前：「停药12周」「停了30天了」「已经停药十五天」
    r"(?:已经|已|早就|早|都|快|刚)?\s*"
    r"(?:停用|停药|停了|停的(?!时间|时候|日子|那天|话)|停服|"
    r"停止服用|停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|"
    r"航|手|留|靠|放|歇)))"
    # 间隔不能跨越「不到/不足/没到/未满」：停药不到15天是近期停药
    # （第一百六十五轮 [5]）
    # 「差三天」是不到三天，但「差不多」是约数（第一百六十九轮 [9]）
    r"(?:(?!不到|不足|没到|未满|不满|没满|差(?!不多))[^，。；,.!?！？\n]){0,4}?"
    r"(?:"
    r"(?:[3-9]|[1-9][0-9]+)\s*(?:个)?\s*(?:周|星期)"
    r"|(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期)半"
    r"|十[一二三四五六七八九]?\s*(?:个)?\s*(?:周|星期)"
    r"|[二三四五六七八九]十[一二三四五六七八九]?\s*(?:个)?\s*(?:周|星期)"
    r"|(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)"
    r"(?<!将要)(?<!就要)(?<!差不多)"
    # 快/将近/差不多 + 20 天以上按远期停药：与中文数词
    # 二十系列同口径（第一百六十九轮 [9]）
    r"1[5-9]\s*天"
    r"|(?:[2-9][0-9]|[1-9][0-9]{2,})\s*天"
    r"|(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)十[五六七八九]\s*天"
    r"|[二三四五六七八九]十[一二三四五六七八九]?\s*天"
    r")"
    r"(?:了|多|左右)?"
    r")"
)
#: 明确远期停药（月/年）：即使同句还提到「没吃完」也按已停用。
#: 时长允许空白（停用 2 个月/（停了 2 个月））（第一百零二轮 [18]）
_LONG_STOP_CONTEXT = re.compile(
    r"(?:已经|已|早就|早|都|快)?\s*"
    r"(?:停用|停药|停了|停的|停服|停止服用|"
    # 裸「停」：紧跟时长（停三年了/停两个多月），或「停+药名+
    # 时长」（停华法林两年了）（第一百零五轮 [8]）；
    # 「停经两个月」是月经史、「停车/停机/停工」非药物宾语，
    # 都不是停药（第九十四轮 [6]）
    r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|航|手|留|靠|放|歇))"
    r"|不吃了?)"
    r"[^，。；,.!?！？\n]{0,6}?"
    r"(?:(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)半\s*(?:个)?\s*(?:多)?\s*月|"
    r"[0-9一二两三四五六七八九十几]+\s*(?:个)?\s*(?:多)?\s*(?:年|月)|半\s*年|多月|多年|"
    r"去年|前年|上年|很久|好久)"
    r"|(?:(?<!快)(?<!快要)(?<!将近)(?<!接近)(?<!马上)(?<!即将)(?<!将要)(?<!就要)(?<!差不多)半\s*(?:个)?\s*(?:多)?\s*月|"
    r"[0-9一二两三四五六七八九十几]+\s*(?:个)?\s*(?:多)?\s*(?:年|月)|半\s*年|多月|多年|"
    r"去年|前年|上年|很久|好久)"
    r"\s*(?:前|以来)?[^，。；,.!?！？\n]{0,4}"
    r"(?:停用|停药|停了|停的|停服|停止服用)"
)
#: 药名之后的「不能停药/未停药」= 仍在服用
_NEGATED_STOP_SUFFIX = re.compile(
    r"^[^，。；,.!?！？\n]{0,4}(?:不能|不可|不宜|不让|不应|不要|别|"
    r"未|没有|没)\s*(?:停用|停药|停服|停止服用)"
)
#: 停药动词后直接跟药名的语序（停用阿司匹林一年了/停掉了布洛芬）：
#: 宾语是另一种药时，这次停药不能归因到当前药（第九十九轮 [1]）；
#: 裸「停」同样提取宾语（停华法林两年了），「停下来」等非药物
#: 宾语由随后的 token 校验排除（第一百零五轮 [8]）
_STOP_VERB_AFTER_OBJECT_RE = re.compile(
    r"(?:停用|停药|停了|停的(?!时间|时候|日子|那天|话)|停掉|"
    r"停掉了|停服|停止服用|停止|"
    r"停(?!(?:经|机|工|课|业|车|电|水|职|赛|战|学|产|航|手|留|靠|放|歇))"
    r"|不吃了?)"
    r"\s*(?:了)?\s*"
    r"([一-龥A-Za-z]{2,8}?)"
    r"(?=\s*(?:[0-9一二两三四五六七八九十半几零]+(?:个)?(?:多)?"
    r"(?:年|月|天|周|日|星期)|半年|大半年|多月|多年|很久|好久|"
    r"了|，|。|；|$))"
)
#: 停药动词后的纯时长宾语（停用一年了/停了两个月了）：不是药名
_STOP_TIME_OBJECT_RE = re.compile(
    r"^(?:"
    r"[0-9一二两三四五六七八九十半几零]+(?:个)?(?:多)?"
    r"(?:年|月|天|周|日|星期)"
    # 「两个月零五天/一年零三个月」：零头同样是时长
    # （第一百三十二轮 [7]）
    r"(?:零[0-9一二两三四五六七八九十半几]+(?:个)?"
    r"(?:年|月|天|周|日|星期))*"
    r"|半年|大半年|多月|多年|很久|好久"
    r")(?:多|了|左右)?$"
    r"|^[了前以来]$"
)
#: 既往用药：「我以前吃阿司匹林」「以前吃过华法林」「十年前用过」。
#: 数字时长分支必须带完成体（过/了），「两年前开始吃」仍是当前用药
_PAST_USE_PREFIX = re.compile(
    r"(?:以前|之前|曾经|曾|既往|过去)"
    r"[^，。；,.!?！？\n]{0,4}"
    r"(?:服用|口服|吃|用|注射|打|含服|滴|喷|喝|饮)"
    r"(?:过|了|过几次|过几次了)?\s*(?:的)?\s*$"
    r"|[0-9一二两三四五六七八九十半几]+\s*(?:天|周|个月|月|年)前"
    r"[^，。；,.!?！？\n]{0,4}"
    r"(?:服用|口服|吃|用|注射|打|含服|滴|喷|喝|饮)"
    r"(?:过|了|过几次|过几次了)\s*(?:的)?\s*$"
    # 第192轮 [6]：去年/前年/上个月吃过华法林仍是既往用药；
    # 必须带完成体「过/了」，「上个月开始吃/去年一直吃」仍是当前用药
    r"|(?:去年|前年|上年|上个月|上月|上上个月)"
    r"[^，。；,.!?！？\n]{0,4}"
    r"(?:服用|口服|吃|用|注射|打|含服|滴|喷|喝|饮)"
    r"(?:过|了)(?!开始|到现在|至今)\s*(?:的)?\s*$"
)
#: 既往用药后的剂量延续（「以前吃2mg，现在吃5mg/一片」）：
#: 仍是当前用药，不能按既往史跳过药名
_DOSE_CHANGE_CONTINUATION = re.compile(
    r"(?:现在|目前|如今)(?:每天|每日|仍|还)?\s*"
    r"(?:(?:改吃|改成|改为|改服|换吃|换成|换为|换服|调到|调成|加到|增加到|"
    r"减到)\s*)?"
    r"(?:(?:每天|每日|一天|一日|每晚|每早)(?:一次|1次)?\s*"
    r"(?:[，,；;]\s*每次)?\s*)?(?:(?:吃|服用|口服|用)\s*)?"
    r"(?:[0-9一二两三四五六七八九十半]+(?:\.[0-9]+)?"
    r"\s*(?:mg|毫克|g|克|片|粒|单位|iu|ug)|一片半?|半片|一片)"
)
def _mentions_other_drug_alias(
    text: str, alias_lower: str, include_generic: bool = True
) -> bool:
    """文本是否点名了另一种药（用于剂量延续语的归属判断）。"""
    lowered = normalize_brand_drug_names(str(text or "")).lower()
    alias_lower = str(alias_lower or "").lower()
    for group_items in DRUG_GROUPS.values():
        for _canonical, aliases in group_items:
            for alias in aliases:
                alias_text = str(alias).lower()
                if len(alias_text) < 2 or alias_text in alias_lower:
                    continue
                if alias_text in lowered:
                    return True
    if not include_generic:
        # 拟用宾语判定只认显式药名：通用名正则会把「想吃一片」
        # 这类动词+剂量当成药名（第一百五十六轮 [5]）
        return False
    generic = GENERIC_DRUG_NAME_RE.search(lowered)
    if (
        generic is not None
        and generic.group(0) not in alias_lower
        and alias_lower not in generic.group(0)
    ):
        return True
    return False


#: 拟用问句宾语只有作为意图动词的直接宾语时才豁免：宾语可在
#: 意图词之后（能不能吃火锅/可以吃火锅吗），也可前置并以情态词
#: 收尾（吃火锅行吗）；分句其它位置的食物状语（喝酒后）与症状
#: （血糖高）不是拟用宾语（第一百五十五轮 [6]、第一百五十七轮
#: [5][13]）
_INTENT_OBJECT_VERB_RE = re.compile(
    r"^\s*(?:少|多|再|先|稍|稍微|适量|少量)?\s*"
    r"(?:吃|喝|服|用|点|来)?\s*"
    r"(?:点|些|一点|一些|一片|一颗|一口|一杯|一瓶|一碗)?\s*"
)
_INTENT_OTHER_TARGET_RE = re.compile(
    r"^(?:火锅|烧烤|酒(?!店|精)|啤酒|白酒|红酒|咖啡|茶(?!叶)|"
    r"奶茶|饮料|饭(?!后|前|店|量)|菜(?!刀|市场)|水果|零食|"
    r"牛奶|豆浆|肉(?!眼)|海鲜|辣条|冷饮|冰淇淋|蛋糕|糖(?!尿))"
)
_INTENT_FOOD_BEFORE_RE = re.compile(
    r"(?:吃|喝|服|用|点)(?:点|些|一点|一些)?\s*"
    r"(?:火锅|烧烤|酒(?!店|精)|啤酒|白酒|红酒|咖啡|茶(?!叶)|"
    r"奶茶|饮料|饭(?!后|前|店|量)|菜(?!刀|市场)|水果|零食|"
    r"牛奶|豆浆|肉(?!眼)|海鲜|辣条|冷饮|冰淇淋|蛋糕|糖(?!尿))\s*$"
)
#: 宾语作话题前置于情态词的语序：火锅能吃吗/咖啡可以喝吗
#: （第一百五十八轮 [12]）
_INTENT_TOPIC_FOOD_RE = re.compile(
    r"(?:火锅|烧烤|酒(?!店|精)|啤酒|白酒|红酒|咖啡|茶(?!叶)|"
    r"奶茶|饮料|饭(?!后|前|店|量)|菜(?!刀|市场)|水果|零食|"
    r"牛奶|豆浆|肉(?!眼)|海鲜|辣条|冷饮|冰淇淋|蛋糕|糖(?!尿))\s*$"
)
#: 第181轮复核 [5]：意图词后的直接宾语是生活行为/非药物事项时，
#: 「以前没吃过布洛芬，现在可以怀孕吗」不是在拟用布洛芬
#: 第183轮 [16]：同口径覆盖「这个血压计/一点退热贴/一片创可贴/
#: 它测血压」等带指示词或量词的非药物宾语；带药名宾语（这个退烧药）
#: 不在此列，仍按拟用本药参与相互作用
_INTENT_OTHER_ACTIVITY_RE = re.compile(
    r"^(?:(?:这|那)(?:个|种|些|款|台|支|瓶|盒|片|贴|只)|它|它们|"
    r"一点|一些|一片|一颗|一粒|一次|半片)?\s*"
    r"(?:怀孕|备孕|要孩子|生孩子|生宝宝|打疫苗|疫苗|喂奶|哺乳|"
    r"运动|锻炼|健身|跑步|游泳|跳绳|打球|减肥|节食|熬夜|喝酒|"
    r"饮酒|手术|拔牙|体检|检查|献血|开车|驾驶|坐飞机|旅行|出差|"
    r"柚子|西柚|葡萄柚|"
    r"血压计|血压表|体温计|体温枪|血糖仪|血氧仪|耳温枪|退热贴|"
    r"创可贴|创口贴|口罩|医保|药箱|消毒|测血压|量血压|测体温|"
    r"量体温|测血糖|测血氧|测温)"
)


def _intent_topic_target(text: str, alias_lower: str) -> bool:
    """意图词前的话题是否是食物/其它药名（火锅能吃吗/泰诺能吃吗）。"""
    lowered = normalize_brand_drug_names(str(text or "")).strip().lower()
    if not lowered:
        return False
    alias_lower = str(alias_lower or "").lower()
    for group_items in DRUG_GROUPS.values():
        for _canonical, aliases in group_items:
            for alias in aliases:
                alias_text = str(alias).lower()
                if len(alias_text) < 2 or alias_text in alias_lower:
                    continue
                if lowered.endswith(alias_text):
                    return True
    return _INTENT_TOPIC_FOOD_RE.search(lowered) is not None


def _intent_targets_other(text: str, alias_lower: str) -> bool:
    """拟用询问的直接宾语是否指向其它药物或食物。

    只检查意图词附近的直接宾语：宾语在意图词之后
    （能不能吃火锅/可以吃火锅吗/想吃点火锅可以吗），或以情态词
    收尾时紧邻其前（吃火锅行吗）；分句其它位置的症状、时间状语
    不是拟用宾语（第一百五十五轮 [6]、第一百五十七轮 [5][13]）。
    """
    source = str(text or "")
    match = _INTENT_USE_SUFFIX.search(source)
    if match is None:
        return False
    after = re.split(
        r"[；;，,。.！!？?\n]",
        source[match.end():match.end() + 16],
        maxsplit=1,
    )[0]
    after = _INTENT_OBJECT_VERB_RE.sub("", after, count=1)
    if _mentions_other_drug_alias(
        after, alias_lower, include_generic=False
    ):
        return True
    if _INTENT_OTHER_TARGET_RE.match(after) is not None:
        return True
    if _INTENT_OTHER_ACTIVITY_RE.match(after) is not None:
        return True
    before_seg = re.split(
        r"[；;，,。.！!？?\n]", source[:match.start()]
    )[-1]
    if _INTENT_FOOD_BEFORE_RE.search(before_seg) is not None:
        return True
    return _intent_topic_target(before_seg, alias_lower)


def _dose_continuation_names_other(text: str, alias_lower: str) -> bool:
    """剂量延续语的直接宾语是否是另一种药。

    「现在每天吃一片阿司匹林」的剂量属于阿司匹林，不能据此把
    华法林判为仍在用；「现在吃一片，能吃布洛芬吗」中的布洛芬是
    提问对象，不算剂量宾语。
    """
    match = _DOSE_CHANGE_CONTINUATION.search(str(text or ""))
    if match is None:
        return False
    tail = re.split(
        r"[，。；,.!?！？\n]", str(text)[match.end():], maxsplit=1
    )[0][:16]
    return _mentions_other_drug_alias(tail, alias_lower)


#: 未来停药意图（明天/下周停用）当前仍在用药
_FUTURE_STOP_PREFIX = re.compile(
    r"(?:明天|后天|下周|下个?月|下星期|过两天|过几天|以后|将来|"
    r"月底|"
    r"[0-9一二两三四五六七八九十]+\s*(?:天|周|个月|月|年)\s*后|"
    r"等[^，。；,.!?！？\n]{0,10}(?:就|再))"
    r"[^，。；,.!?！？\n]{0,10}"
    r"(?:停用|停药|停服|停了|停掉|不吃了?|不再吃|不用吃(?:了)?|"
    r"不吃|不服|不喝|不服用|不再服用|不用服用)\s*$"
)
#: 未来停药的任意语序（「下周就不吃华法林了」「华法林下周就不吃了」）：
#: 停药计划落实之前仍按当前用药处理
_FUTURE_STOP_CONTEXT = re.compile(
    r"(?:明天|后天|下周|下个?月|下星期|明年|月底|年底|"
    r"过[0-9一二两三四五六七八九十]+(?:天|周|个月|月|年)|"
    r"[0-9一二两三四五六七八九十]+\s*(?:天|周|个月|月|年)\s*(?:后|以后)|"
    r"等[^，。；,.!?！？\n]{0,12}(?:就|再))"
    r"[^，。；,.!?！？\n]{0,6}"
    r"(?:停用|停药|停服|停了|停掉|不吃|不再吃|不用吃|不服|不喝|"
    r"不服用|不再服用|不用服用)"
)
#: 近期停药（1–2 周内）仍有抗凝作用：按当前用药处理；
#: 「昨天停的」与「昨天停了」同口径（第一百零六轮 [6]）
_RECENT_STOP_PREFIX = re.compile(
    r"(?:刚刚?|今天|今早|今晨|今晚|今夜|昨天|昨天晚上|昨晚|昨夜|前晚|"
    r"前天|晚上|前几天|几天|几周|上周|上星期|上周末|上礼拜|"
    # 裸星期语序：「我周二就停了华法林」（第一百七十轮 [6][7]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"最近|近来|近期|"
    # 只认 ≤14 天、≤2 周（含一周半）；更久交给远期停药
    # （第一百二十一轮 [6]、第一百二十四轮 [2]）
    r"(?<![零半0-9一二三四五六七八九十])(?:"
    r"(?:[1-9]|1[0-4]|[一二两三四五六七八九]|十[一二三四]?|十\s*来)\s*(?:天|日)"
    r"|(?:1|一)\s*(?:个)?\s*(?:周|星期|礼拜)(?:半)?"
    r"|半\s*(?:个)?\s*(?:周|星期|礼拜)"
    r"|(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半))\s*前)"
    r"[^，。；,.!?！？\n]{0,4}(?:已|刚|才)?\s*"
    r"(?:停用|停药|停了|停的(?!时间|时候|日子|那天|话)|停掉|停服|停止服用)\s*$"
)
_RECENT_STOP_SUFFIX = re.compile(
    r"^\s*(?:停用|停药|停了|停的(?!时间|时候|日子|那天|话)|停掉|停服|停止服用)"
    r"[^，。；,.!?！？\n]{0,4}"
    r"(?:今天|今早|今晨|昨天|前天|几天|几天前|一周|上周|上星期|上周末|上礼拜|"
    r"(?<![零半0-9一二三四五六七八九十])"
    r"(?:[1-9]|1[0-4]|[一二两三四五六七八九]|十[一二三四]?|十\s*来)\s*(?:天|日)|"
    # 1–2 周仍在抗凝风险窗口；「两周半」按已停（round103/104）；
    # 两周写法带「了」才算近期停药，「停用华法林两周」是已停；
    # 左边界防 12/22 周被当成 2 周（第一百一十九轮 [12]）
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:1|2|一|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半)|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半)了|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:1|一)\s*(?:个)?\s*(?:周|星期|礼拜)(?:半)?(?:了)?|"
    r"半\s*(?:个)?\s*(?:周|星期|礼拜)(?:了)?|"
    # 「快/将近 半个月/15 天」尚未到远期窗口，仍按近期停药
    # （第一百六十六轮 [5][12]）
    r"(?:快|快要|将要|即将|将近|接近|马上|就要|差不多)\s*(?:半步|半个月|半\s*月|15\s*天|十五天|两周半))"
)
#: 近期「开始不吃…了」仍按当前用药保守处理（停药 1–2 天内 INR 偏高）
_RECENT_NO_EAT_CONTEXT = re.compile(
    r"(?:今天|昨天|前天|刚才|刚刚|今早|昨晚|凌晨|前几天|"
    # 星期语序：「周一起就不吃了」（第一百七十轮 [6]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    r"最近|近来|近期|"
    r"[0-9一二两三四五六七八九十]+\s*(?:天|周)前|"
    r"[0-9一二两三四五六七八九十]+\s*天)"
    r"[^，。；,.!?！？\n]{0,6}?(?:开始|就|才|已经?)?\s*"
    r"(?:不吃|不吃了|不再吃|不再服用)"
    # 后置时长：华法林不吃了两天了（第一百二十八轮 [2]）；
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
#: 近期停药的任意语序（药名前/后的文本拼接后判断）：
#: 「停了华法林三天了」「华法林昨天停了」「刚把华法林停了」
_RECENT_STOP_CONTEXT = re.compile(
    r"(?:刚刚?|今天|今早|今晨|今晚|今夜|昨天|昨晚|昨夜|前晚|前天|"
    r"晚上|前几天|几天|几周|上周|上星期|上周末|上礼拜|最近|近来|近期|"
    # 「周二就停了华法林」（第一百七十轮 [6][7]）
    r"(?<![每])(?:周|星期|礼拜)[一二三四五六日天](?:起|开始)?|"
    # 时间在停药动词前的近期阈值措辞：差不多15天前停了/不到15天前
    # 停药（第一百七十轮 [7]）
    r"(?:快|快要|将要|即将|将近|接近|马上|就要|差不多|"
    r"不到|不足|没到|未满|不满|没满|差)\s*"
    r"(?:半步|半个月|半\s*月|15\s*天|十五天|两周半)\s*前?|"
    r"(?<![零半0-9一二三四五六七八九十])(?:"
    r"(?:[1-9]|1[0-4]|[一二两三四五六七八九]|十[一二三四]?|十\s*来)\s*(?:天|日)"
    r"|(?:1|一)\s*(?:个)?\s*(?:周|星期|礼拜)(?:半)?"
    r"|半\s*(?:个)?\s*(?:周|星期|礼拜)"
    r"|(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半))\s*前?)"
    r"[^，。；,.!?！？\n]{0,4}(?:停用|停药|停了|停的(?!时间|时候|日子|那天|话)|停掉|停服|停止服用)"
    r"|(?:停用|停药|停了|停的(?!时间|时候|日子|那天|话)|停掉|停服|停止服用)"
    r"[^，。；,.!?！？\n]{0,4}"
    # 动词在前的近期阈值措辞：停了华法林不到15天/快半个月了
    # （第一百六十七轮 [2][3]）；必须并入同一分组，否则裸
    # 「今天」会成为顶层备选
    r"(?:"
    r"(?:快|快要|将要|即将|将近|接近|马上|就要|差不多|"
    r"不到|不足|没到|未满|不满|没满|差)\s*"
    r"(?:半步|半个月|半\s*月|15\s*天|十五天|两周半)|"
    r"今天|今早|今晨|昨天|昨晚|昨夜|前晚|前天|几天|一周|上周|"
    r"上星期|上周末|"
    r"(?<![0-9一二两三四五六七八九十])"
    r"(?:2|两|二)\s*(?:个)?\s*(?:周|星期|礼拜)(?!半)了|"
    # 「两个月零五天」中的「五天」是复合时长的一部分，不是近期停药
    # （第一百零四轮 [15]）
    r"(?<![零半0-9一二三四五六七八九十])"
    r"(?:[1-9]|1[0-4]|[一二两三四五六七八九]|十[一二三四]?|十\s*来)\s*(?:天|日)|"
    r"(?:1|一)\s*(?:个)?\s*(?:周|星期|礼拜)(?:半)?(?:了)?|"
    r"半\s*(?:个)?\s*(?:周|星期|礼拜)(?:了)?)"
)
_RECENT_STOP_PREFIX_EN = re.compile(
    # 「Last night I stopped taking warfarin」：时间词在前、中间可带
    # 主语（第一百一十五轮 [11]）
    r"(?:just|recently|yesterday|today|this morning|last night|"
    r"last week)\s+(?:\w+\s+){0,2}"
    r"(?:stopped|discontinued|quit|ceased)"
    r"(?:\s+(?:taking|using))?\s*$",
    re.IGNORECASE,
)
_RECENT_STOP_SUFFIX_EN = re.compile(
    r"^\s*(?:was\s+|has\s+been\s+|had\s+been\s+)?"
    r"(?:stopped|discontinued|quit|ceased)\s+"
    r"(?:(?:(?:[1-9]|1[0-4])\s+)?days?\s+ago"
    r"|(?:1|2|a|an|one|two)\s*weeks?\s+ago"
    r"|yesterday|today|last night|last week)",
    re.IGNORECASE,
)
#: 英文否定停药：「I have not stopped warfarin」「never stopped」
#: 「I am not off warfarin」都表示仍在用药
_NEGATED_STOP_PREFIX_EN = re.compile(
    r"(?:not|never|n't|no\s+longer)\s+"
    r"(?:yet\s+|ever\s+|really\s+)?"
    r"(?:stopped|discontinued|quit|ceased)\b"
    r"|(?:not|never)\s+off\b",
    re.IGNORECASE,
)
#: 英文药名前的停药表述：「I stopped warfarin two years ago」
_STOPPED_USE_PREFIX_EN = re.compile(
    r"(?:i\s+|he\s+|she\s+|they\s+|patient\s+)?"
    r"(?:have\s+|had\s+|has\s+)?"
    r"(?:stopped|discontinued|quit|ceased)\s+"
    r"(?:taking\s+|using\s+)?$"
    r"|(?:i\s+am\s+|i'm\s+)?off\s+$",
    re.IGNORECASE,
)
#: 英文近期停药（天/周内）仍有抗凝作用：按当前用药处理
_RECENT_STOP_CONTEXT_EN = re.compile(
    # almost/nearly 15 days 约 14 天：仍按近期停药
    # （第一百六十八轮 [3]）
    r"(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"(?:almost|nearly)\s+(?:15|fourteen|fifteen)\s+days?\s+ago"
    r"|(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"(?:(?:[1-9]|1[0-4]|a|an|one|two|three|four|five|six|seven|"
    r"eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"few|several|many|a\s+few|a\s+couple(?:\s+of)?|couple(?:\s+of)?)"
    r"\s+days?\s+ago"
    r"|(?:a\s+week\s+and\s+a\s+half|one\s+and\s+a\s+half\s+weeks?|"
    r"1\.5\s*weeks?|two\s+and\s+a\s+half\s+weeks?|a\s+couple(?:\s+of)?\s+weeks?|"
    r"a\s+few\s+weeks?)\s+ago"
    r"|(?:1|2|a|an|one|two)\s*weeks?\s+ago)"
    r"|(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"(?:yesterday|today|last night|last week|this week|"
    r"this morning|tonight|"
    r"the day before yesterday|a couple of days ago)"
    # stopped X for N days/1-2 weeks、on (last) Monday、N days back
    # 与中文「停了 N 天」同口径（第一百二十七轮 [3]）
    r"|(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"for\s+(?:[1-9]|1[0-4]|one|two|three|four|five|six|seven|eight|"
    r"nine|ten|eleven|twelve|thirteen|fourteen|a|an|a\s+couple(?:\s+of)?|"
    r"couple(?:\s+of)?|a\s+few|few|several)\s+days?"
    r"|(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"for\s+(?:1|2|a|an|one|two|a\s+couple(?:\s+of)?|couple(?:\s+of)?|"
    r"a\s+few|few|several)\s*weeks?"
    r"|(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"(?:(?:on|since)\s+)?(?:last\s+|this\s+)?(?:monday|tuesday|"
    r"wednesday|thursday|friday|saturday|sunday)\b"
    r"|(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"(?:[1-9]|1[0-4]|a|one|two|three|four|five|six|seven|eight|nine|"
    r"ten|eleven|twelve|thirteen|fourteen)\s+days?\s+back",
    re.IGNORECASE,
)
#: 第195轮 [8]：英文近期停药补充口语时长（a week back/two weeks back/
#: a couple of days back/a fortnight ago/over the weekend）仍按当前用药
_RECENT_STOP_BACK_EN = re.compile(
    r"(?:stopped|discontinued|quit|ceased)\s+(?!(?:\w+\s+){0,2}(?:smoking|drinking|cigarettes?|alcohol|coffee|caffeine|job|jobs|work|working|school|exercising)\b)(?:\w+\s+){0,2}"
    r"(?:(?:a|one|two|three|four|[1-9]|1[0-4]|a\s+couple(?:\s+of)?|couple(?:\s+of)?|a\s+few|few|several)\s+weeks?\s+back"
    r"|(?:a\s+couple(?:\s+of)?|couple(?:\s+of)?|a\s+few|few|several)\s+days?\s+back"
    r"|(?:a|one)\s+fortnights?\s+(?:ago|back)"
    r"|(?:over|at|on)\s+the\s+weekend\b)",
    re.IGNORECASE,
)
#: 第196轮 [18]：far 窗口里 stopped…近期时长的宾语判定词表
_EN_RECENT_STOP_TAKING_VERBS = frozenset((
    "taking", "take", "took", "taken", "using", "use", "used",
))
_EN_RECENT_STOP_OBJECT_FILLERS = frozenset((
    "the", "a", "an", "my", "of", "some", "any", "all", "his", "her",
))
_EN_RECENT_STOP_TIME_WORDS = frozenset((
    "over", "at", "on", "in", "for", "since", "last", "this", "that",
    "weekend", "weekends", "yesterday", "today", "tonight", "night",
    "morning", "afternoon", "evening", "week", "weeks", "day", "days",
    "ago", "back", "almost", "nearly", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday",
    "before", "few", "several", "couple", "fortnight", "fortnights",
    # 第196轮复核 [2]：拼写数词是时长起点而非 stopped 的宾语
    # （warfarin stopped two days ago）
    "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
    "many", "half",
))
_EN_RECENT_STOP_ANAPHORS = frozenset((
    "it", "them", "this", "that", "these", "those",
    "drug", "drugs", "medication", "medications", "meds",
    "medicine", "medicines", "tablet", "tablets", "pill", "pills",
))


def _recent_stop_far_targets_alias(
    pattern, window: str, alias_lower: str, join_pos: int = -1
) -> bool:
    """第196轮 [18]：far 窗口里 stopped…近期时长分句的宾语是否本药。

    「I stopped taking warfarin two years ago and stopped taking vitamins
    over the weekend」里的 stopped 宾语是 vitamins（无关药品/活动），
    不能把已停两年的华法林重新判为在用；宾语为药名、it/them/the drug
    等回指，或分句直接紧跟药名（空宾语）时才算本药的近期停药。
    join_pos 是 prefix+suffix / prefix+far_suffix 拼接窗口里药名所在的
    边界位置：跨越该位置的分句就是「stopped … <药名> … 时长」。
    """
    source = str(window or "")
    for match in pattern.finditer(source):
        if join_pos >= 0 and match.start() < join_pos <= match.end():
            return True
        span = str(match.group(0) or "")
        verb = re.match(
            r"(?:stopped|discontinued|quit|ceased)\s+", span, re.I
        )
        body = span[verb.end():] if verb else span
        object_words = []
        for word in re.findall(r"[a-z']+", body.lower())[:5]:
            if word in _EN_RECENT_STOP_TAKING_VERBS:
                continue
            if word in _EN_RECENT_STOP_OBJECT_FILLERS:
                continue
            if word in _EN_RECENT_STOP_TIME_WORDS:
                break
            object_words.append(word)
        if not object_words:
            # 空宾语（stopped two days ago / was stopped）：只有紧贴药名
            # 或被动语态的 was/been stopped 分句才视为本药停药，前面另有
            # 动作时（my brother stopped over the weekend）不算
            before = source[:match.start()].strip(" \t,;.")
            if not before or re.search(
                r"\b(?:was|is|are|were|been|got|be)\s*$", before, re.I
            ):
                return True
            continue
        joined = " ".join(object_words)
        if alias_lower and alias_lower in joined:
            return True
        if any(word in _EN_RECENT_STOP_ANAPHORS for word in object_words):
            return True
    return False
#: 英文「off X for N days/until yesterday」：近期停药仍有抗凝作用
_RECENT_STOP_OFF_EN = re.compile(
    r"\boff\s+(?:of\s+)?"
    # 与停药无关的对象（off work/smoking）不能算近期停药
    # （第一百七十七轮复核 [13][14]）
    r"(?!(?:\w+\s+){0,2}(?:smoking|drinking|work|working|job|"
    r"school|duty|shift|sick|leave)\b)"
    r"(?:[\w'-]+\s+){0,3}(?:for\s+)?"
    r"(?:(?:[1-9]|1[0-4]|one|two|three|four|five|six|seven|eight|"
    r"nine|ten|eleven|twelve|thirteen|fourteen|a\s+few|several|"
    r"a\s+couple(?:\s+of)?|couple(?:\s+of)?)"
    r"\s+days?|(?:1|2|one|two)\s+weeks?\b"
    # 裸 a week 前必须有停药对象（came off warfarin a week ago）：
    # 「off a week ago / off a weekend」与停药无关
    # （第一百七十七轮复核 [14]）
    r"|(?:[\w'-]+\s+){1,3}a\s+weeks?\b"
    r"|(?:a\s+week\s+and\s+a\s+half|one\s+and\s+a\s+half\s+weeks?|1\.5\s*weeks?|two\s+and\s+a\s+half\s+weeks?|a\s+couple(?:\s+of)?\s+weeks?|a\s+few\s+weeks?)\b"
    r"|yesterday|today|last\s+week"
    # since (last/this) Monday / last Friday / as of last week / since
    # this morning 同样是近期停药（第一百七十一轮 [6]、第一百七十二轮
    # [3][6]）
    r"|since\s+(?:last\s+|this\s+)?(?:monday|tuesday|wednesday|"
    r"thursday|friday|saturday|sunday)"
    r"|last\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|as\s+of\s+last\s+week"
    r"|since\s+this\s+(?:morning|afternoon|evening)"
    r"|for\s+(?:a|one)\s+week"
    r"|for\s+(?:a|one)\s+day"
    r"|for\s+(?:a\s+)?couple(?:\s+of)?\s+days)",
    re.IGNORECASE,
)
#: 英文 since/ago 语序的近期停药（第一百二十二轮 [9]）：
#: It's been 3 days since I stopped / A week ago I stopped /
#: I've been off warfarin since last week
_RECENT_SINCE_EN = re.compile(
    r"(?:it'?s|it\s+has)\s+been\s+"
    r"(?:[1-9]|1[0-4])\s+days?\s+since\s+(?:i\s+|he\s+|she\s+)?"
    r"(?:stopped|discontinued|quit|ceased)"
    r"|(?:it'?s|it\s+has)\s+been\s+(?:(?:1|2|one|two)\s+weeks?|(?:a\s+week\s+and\s+a\s+half|one\s+and\s+a\s+half\s+weeks?|1\.5\s*weeks?|two\s+and\s+a\s+half\s+weeks?|a\s+couple(?:\s+of)?\s+weeks?|a\s+few\s+weeks?))\s+"
    r"since\s+(?:i\s+|he\s+|she\s+)?"
    r"(?:stopped|discontinued|quit|ceased)"
    r"|(?:(?:a|one|two|a\s+couple(?:\s+of)?|couple(?:\s+of)?|a\s+few|few|several)\s+weeks?|(?:a\s+week\s+and\s+a\s+half|one\s+and\s+a\s+half\s+weeks?|1\.5\s*weeks?|two\s+and\s+a\s+half\s+weeks?|a\s+couple(?:\s+of)?\s+weeks?|a\s+few\s+weeks?))\s+ago\s+(?:i\s+)?"
    r"(?:stopped|discontinued|quit|ceased)"
    r"|(?:i'?ve\s+been|i\s+have\s+been|i\s+was|i\s+came)\s+off\s+"
    # off 后接工作/上学/病假/烟酒等非药物对象不算近期停药
    # （第一百七十八轮 [9]）
    r"(?:of\s+)?(?!(?:work|working|job|jobs|school|sick|leave|"
    r"duty|shift|smoking|drinking|alcohol|cigarettes?|coffee|"
    r"caffeine|exercising)\b)(?:\w+[-']?\w*\s+){0,3}"
    r"(?:since\s+)?(?:last\s+week|last\s+night|yesterday|today|"
    r"since\s+(?:last\s+|this\s+)?(?:monday|tuesday|wednesday|"
    r"thursday|friday|saturday|sunday)|"
    r"last\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"as\s+of\s+last\s+week|"
    r"since\s+this\s+(?:morning|afternoon|evening)|"
    r"for\s+(?:a|one)\s+weeks?|"
    r"for\s+(?:a|one)\s+days?|"
    r"for\s+(?:a\s+)?couple(?:\s+of)?\s+days)",
    re.IGNORECASE,
)
#: 英文单次漏服（today/yesterday + didn't take）仍属当前用药
_DOSE_MISSED_PREFIX_EN = re.compile(
    r"(?:today|yesterday|last\s+night|this\s+morning|tonight)"
    r"[^,.;!?\n]{0,24}"
    r"(?:didn't|did\s+not|haven't|have\s+not|missed)"
    r"\s+(?:take|taking|use|using|my\s+dose)"
    r"|(?:didn't|did\s+not|haven't|have\s+not|missed)"
    r"\s+(?:take|taking|use|using|my\s+dose)"
    r"[^,.;!?\n]{0,24}(?:today|yesterday|last\s+night|this\s+morning)",
    re.IGNORECASE,
)
#: 英文明确未用药：「I do not take warfarin」；have/has/had not been
#: taking 与 haven't taken 同样是明确停用（第一百六十四轮 [8]）
_NEGATED_USE_PREFIX_EN = re.compile(
    r"(?:do not|don't|didn't|does not|not)\s+(?:take|taking|use|using)"
    r"\s*$|no longer\s+(?:taking|take|on|using|use)\s*$"
    r"|(?:have|has|had)(?:\s+not|\s*n't)\s+"
    r"(?:been\s+(?:taking|using)|taken|used)\s*$"
    # 第192轮 [6]：never took/taken/used 与 not on 同样是否认用药；
    # 复核 [2]：never 与动词之间只允许无动作副词，避免把
    # never forget to take / never miss taking 误判为否认用药
    # 第194轮 [8]：加词边界，避免 Whenever 中的 never 被当成否定
    r"|\b(?:never|not\s+ever)\s+(?:(?:really|actually|even|ever|once)\s+){0,2}"
    r"(?:took|taken|take|taking|used|use|using|been\s+on|had)\s*$"
    r"|not\s+on\s*$",
    re.IGNORECASE,
)
#: 第194轮 [7][8]：现在时否认 + 条件从句（never/don't take warfarin
#: without food/unless…/on an empty stomach）预设正在用药，不是否认。
#: 第194轮复核 [R5]：覆盖 don't/do not/does not；副词只允许
#: really/actually（even/ever 等强调否定不豁免）；条件词收窄为真正
#: 预设服药的条件，when/if/after 等不豁免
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
#: 第194轮复核 [S3]：条件前允许剂量/频次与可选逗号（5mg, unless…）
#: 第195轮 [19]：剂量、频次（daily/every day/once a day/twice daily）与
#: 时间状语（in the morning/at night/before bed）可任意叠用，triage 共用
#: 第195轮复核二 [5]：只有数值剂量槽后允许逗号/分号（5 mg, without food）；
#: 频次/时间状语后必须直接接条件词，避免「at night, on an empty stomach
#: I feel nauseous」这类跨分句被误当同一条件
_EN_NEVER_HABIT_CONDITION_RE = re.compile(
    r"^\s*(?:[,，;；]\s*)?(?:"
    r"[\d.]+\s*(?:mg|mcg|ug|g|克|毫克|微克|iu|单位|片|粒)?\s*[,，;；]?\s*"
    r"|(?:daily|every\s+(?:day|morning|night|evening|afternoon)"
    r"|once\s+(?:a|per)\s+day|twice\s+(?:a|per)\s+day"
    r"|(?:once|twice)\s+daily|(?:three|four)\s+times?\s+daily"
    r"|(?:one|two|three)\s+times?\s+(?:a|per)\s+day"
    r"|in\s+the\s+(?:morning|afternoon|evening)|at\s+night"
    r"|before\s+bed(?:time)?|on\s+weekends?)\s+"
    r"){0,5}"
    r"(?:without|unless|on\s+an\s+empty\s+stomach)\b",
    re.I,
)
#: 第196轮 [8]：条件短语后另起声明主句的主语代词（on an empty stomach
#: I feel nauseous / without food I get dizzy）；疑问倒装（can I take…）
#: 与 unless 引导的条件从句不算
_EN_AFTER_CONDITION_CLAUSE_RE = re.compile(
    r"(?<!\bcan )(?<!\bshould )(?<!\bdo )(?<!\bdid )(?<!\bmay )"
    r"(?<!\bcould )(?<!\bwould )(?<!\bwill )(?<!\bhave )(?<!\bhas )"
    r"(?<!\bhad )(?<!\bmust )(?<!\bnot )(?<!\bnever )"
    r"\b(?:I|you|we|they|he|she)\s+"
    r"(?:get|gets|got|feel|feels|felt|have|has|had|am|are|is|was|were|"
    r"become|became|take|took|eat|ate|don't|didn't|doesn't|always|"
    r"usually|often|sometimes|never)\b",
    re.I,
)


#: 第196轮复核 [1]：because/but/and 等从属或并列引导词开头的分句不是
#: 独立主句（on an empty stomach because I get dizzy 仍是服药条件）
_EN_AFTER_CONDITION_SUBORDINATOR_RE = re.compile(
    r"^\s*(?:because|since|if|when|whenever|while|although|though|"
    r"even|but|and|so|or|yet|however|as|once|until|before|after|"
    r"which|who|that)\b",
    re.I,
)


def _en_never_habit_condition(text: str) -> bool:
    """第196轮 [8]：英文 never/don't + 条件从句是否预设当前正在用药。

    条件词之后另起声明主句（I never take warfarin, on an empty stomach
    I feel nauseous / without food I get dizzy）时，该条件修饰的是下一个
    独立分句，不是服药条件，不能把明确否认的 never 当作习惯性用药。
    第196轮复核 [1]：because/but/and/since 等从属或并列引导的分句不算
    独立主句，仍是服药条件。
    """
    source = str(text or "")
    match = _EN_NEVER_HABIT_CONDITION_RE.match(source)
    if match is None:
        return False
    if str(match.group(0) or "").strip().lower().endswith("unless"):
        return True
    rest = re.split(
        r"[.。;；!?！？\n]", source[match.end():], maxsplit=1
    )[0]
    for segment in re.split(r"[,，]", rest):
        if _EN_AFTER_CONDITION_SUBORDINATOR_RE.match(segment):
            continue
        if _EN_AFTER_CONDITION_CLAUSE_RE.search(segment):
            return False
    return True
#: 英文否定用药后的近期时长：≤14 天/≤2 周、today/since yesterday
#: 等仍在抗凝窗口（与 triage._EN_RECENT_STOP_WINDOW 同口径）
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
#: 持续用药：「过去半年每天吃」「既往长期服用」不是既往用药
_CONTINUOUS_USE_PREFIX = re.compile(
    r"(?:过去|之前|以前|近|最近|这|既往|曾经?|现在|目前|还在|仍在|仍|继续)"
    r"[^，。；,.!?！？\n]{0,6}"
    r"(?:每天|每日|天天|长期|一直|持续|规律|常年|多年|半年|"
    r"几天|几日|几周|数天|数周|近期|这几天|"
    r"一周|两周|[一二两三四五六七八九十0-9]+(?:天|周|个月))"
    r"[^，。；,.!?！？\n]{0,4}"
    r"(?:服用|口服|吃|用|注射|打|喝|饮)\s*$"
)
_STOPPED_USE_SUFFIX_EN = re.compile(
    r"^\s*(?:has been |had been |was |is |been )?"
    r"(?:stopped(?!\s*working)|discontinued|no longer taking)"
    # 药名前置的 been off 语序：warfarin has been off for two years
    # （第一百六十四轮 [8]）
    r"|^\s*(?:has|had)\s+been\s+off\b",
    re.IGNORECASE,
)
#: 药名之后跨分句出现的续用/重启表述：「停了半年，最近又吃上了」；
#: 续用分句点名另一种药（还在吃阿司匹林）不算本药重启（第八十九轮）
_RESTART_USE_SUFFIX = re.compile(
    r"^[^。；;！!？?\n]{0,24}"
    r"(?:又重新吃上|又重新用上|又重新服上|重新吃上|重新用上|"
    r"又开始吃上|又开始服上|又吃上|又用上|又服上|又在吃|又在服用|"
    r"又在用|又重新吃|"
    r"又重新服用|重新开始吃|重新开始服用|恢复吃了|恢复用药|"
    r"恢复吃药|恢复服药|接着吃|接着服|接着用|又吃起来了|又用起来了|"
    r"又重新吃起来了|重新吃起来了|重新吃|重新服用|重新用|恢复服用|恢复吃"
    r"|又开始吃|又开始服用|又开始服|再次服用|继续服用|继续吃|"
    # 第193轮 [2]：补齐「服药」续用（还在服药/仍在服药/继续服药）；
    # 单字「服」已有 接着服，这里只补「服药」复合词避免误伤舒服/服气
    r"还在吃|还在服用|还在服药|还在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|仍在吃|仍在服用|仍在服药|仍然服用|仍然服药|还在用|仍在用|继续用|还用|仍用"
    r"|继续服药|一直服药|仍服药"
    # 第194轮复核 [R1]：裸「服」续用与 triage 同口径（含排除词）
    r"|仍在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍然服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|继续服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|还服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|仍服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)"
    r"|一直在用|仍在使用|继续使用|还在使用"
    r"|还吃|还服用|还服药|仍吃|没停过|没间断过|未停过|从未停过|从没停过"
    r"|一直没停|吃到现在|用到现在|吃到今天|用到今天"
    # 进行式续用：「停了半年，现在在吃/目前在用/正在服用」（第一百
    # 零一轮 [2]）；必须带「在/正在」，避免「现在吃5mg阿司匹林」
    # 这类换药后的剂量延续被当成原药续用；排除吃饭/菜等食物宾语
    r"|(?:现在|目前|当前)在(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服药|用)"
    r"|正在(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服药|用)"
    # 持续体「现在吃着/目前用着」（第一百零二轮 [13]）
    r"|(?:现在|目前|当前)(?:吃着|用着|服用着|口服着|服药着)"
    # 口语「又吃了/又服用了」同样是重启；排除吃饭/吃东西（含量词）
    r"|又吃了(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])"
    r"|又服用了|又用了(?!别)"
    # 「最近在吃/近来一直服用/现在吃上了」同样是续用
    # （第一百零四轮 [1]）；「吃上」分支必须在前，否则
    # 「最近吃上了」会被「最近吃」先吃掉后半句。「一直在」与
    # 近期/这几天/这些天等词形同样收录（第一百零五轮 [5]）
    r"|(?:现在|最近|目前|当前)(?:吃上|用上|服上)(?:了)?"
    # 第197轮 [2]：补 前几天/几天前/前两天
    r"|(?:最近|近来|近期|这段时间|这阵子|这几天|这些天|前段时间|前阵子|"
    r"前几天|几天前|前两天)"
    r"(?:一直在|在|一直)?(?:"
    r"吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"零|点|些|口|(?:两|几|一|半)[口块碗])|服用|口服|服|用)"
    # 「停了半年，现在每天吃」「上个月开始吃了」同样是续用
    # （第一百一十五轮 [2]）
    r"|(?:现在|目前|最近|近来|近期|当前|这段时间|这阵子|这几天|"
    r"这些天)(?:都|也|还|在)?(?:每天|每日|天天|长期|一直|持续|"
    r"规律|常年)(?:都|也|还|在|坚持|按医嘱|遵医嘱|按时)?"
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前|饭前|饭后)?"
    r"(?:都|也|还|在)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面)"
    r"|服用|口服|服药|用)"
    # 纯剂量续用：现在每天一片/一天两片（第一百四十九轮 [1]）
    r"|(?:现在|目前|当前|如今)(?:都|也|还)?"
    # 隔天/隔周频次与纯时段词同样是续用（第一百五十二轮 [7]、
    # 第一百五十三轮 [4]）
    r"(?:(?:每天|每日|天天|一天|一日|每晚|每早|隔天|隔日|"
    r"每两天|每二天|每周|每星期|每礼拜)|"
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前))"
    r"[^，。；,.!?！？\n]{0,4}?(?:吃|服用|口服|用)?\s*"
    r"(?:[0-9一二两三四五六七八九十半]+(?:\.[0-9]+)?\s*"
    r"(?:mg|毫克|g|克|片|粒|单位|iu|ug)|一片半?|半片|一片)"
    r"|(?:上个月|上月|去年|今年|后来|出院后|术后|那之后|之后|"
    r"前几天|几天前|前两天|"
    r"现在|目前|最近|今天|今日|昨天|前天|昨晚|昨天晚上|今晚|今夜|"
    r"今晨|今早|今天早上|今天上午|今天中午|今天下午|今天晚上|"
    r"昨天早上|刚才|刚刚|刚|上周|这周|本周|"
    r"周[一二三四五六日天]|礼拜[一二三四五六日天]?|"
    # 第186轮 [3]：时间词后允许「刚/才/就」副词再接服药动词
    r"(?:[0-9一二两三四五六七八九十]+)\s*天前)(?:才|就|刚)?开始"
    r"(?:吃(?!饭|菜|东西|水果|零食|早餐|午餐|晚餐|汤|粥|面)"
    r"|服用|口服)(?:了)?"
    # 产后续用（与 triage 口径一致）：否定/食物宾语不算
    # （第一百一十九轮 [3][10]）
    r"|(?:出生后|出生以后|生完|生了|生下|满月|产后)"
    r"[^，。；不没未别]{0,6}(?:又|也|才|就)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面|"
    r"奶|粉)|服用|口服|用)(?:上|着)?(?:了)?"
    # 「昨天吃上了/昨天才开始吃」（第一百二十四轮 [1]）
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
    r"|服用|口服)(?:上了|了)"
    # 「我以前吃华法林，现在也吃/也在吃/目前也吃着」（第一百一十七
    # 轮 [1]）
    r"|(?:现在|目前|当前|如今)(?:也|都|又)?(?:在|还)?"
    r"(?:吃(?!饭|菜|东西|水果|早餐|午餐|晚餐|零食|面包|鸡蛋|汤|粥|面)"
    r"|服用|口服|服药|用)(?:着|呢)?)"
)
#: 续用核心模式（去掉「^[^。；;！!？?\n]{0,24}」前导窗口）：
#: 逐个匹配判断每个续用宾语归属，避免整个搜索被最长前导窗口
#: 带到后面的「今天吃了X」而误判（第一百二十七轮 [2]）
_RESTART_USE_CORE = re.compile(
    _RESTART_USE_SUFFIX.pattern[len(r"^[^。；;！!？?\n]{0,24}"):],
    re.IGNORECASE,
)


def _restart_tail_is_other(tail: str, alias_lower: str) -> bool:
    """续用宾语是否是另一种药/非药物对象（True=他药）。"""
    # 中文分数必须最先剥离：否则通用剂量分支先吃掉「四」，
    # 只剩「分之一片」被当成他药（第一百五十轮 [2]）
    tail = re.sub(
        r"^[一二两三四五六七八九十]+分之[一二三四五六七八九十]+"
        r"\s*(?:片|粒|丸)?\s*",
        "",
        tail,
    )
    # 次数剂量先剥：「一次半片」先去掉「一次」再按剂量剥离
    # （第一百五十三轮 [8]）
    tail = re.sub(
        r"^[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?\s*次\s*",
        "",
        tail,
    )
    tail = re.sub(
        r"^[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?"
        r"(?:\s*[/／]\s*[0-9一二三四五六七八九十]+)?\s*"
        r"(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|mg|毫克|克|g|单位|iu|"
        r"颗|枚|贴|吸)?\s*",
        "",
        tail,
        flags=re.IGNORECASE,
    )
    tail = re.sub(r"^(?:一|两|二|三)?片半\s*", "", tail)
    tail = re.sub(r"^半\s*", "", tail)
    # 括号残留（被截断的规格）与「/次」「/日」续用后缀不是药名
    # （第一百五十一轮 [2]）
    tail = re.sub(r"^[（(][^）)]*[）)]?\s*", "", tail)
    tail = re.sub(r"^[/／]\s*(?:次|日|天|晚|早|周|月)\s*", "", tail)
    tail = re.sub(r"(?:着|呢|啊|呀|吧|了|啦)+$", "", tail).strip()
    tail = re.sub(
        r"(?:起来|下去|上来|下来|上去|上|下)$", "", tail
    ).strip()
    if tail in (
        "饭", "菜", "汤", "粥", "面", "奶", "肉", "鱼", "果", "茶",
        "酒", "水", "早餐", "午餐", "晚餐", "零食",
    ):
        # 第186轮复核 [2]：吃了饭/吃了菜这类食物单字宾语不是本药续用
        return True
    if len(tail) < 2:
        # 剥离剂量后只剩「半/了/用」等动词残留：是本药续用
        # （第一百五十轮 [2]）
        return False
    lowered = tail.lower()
    pronoun = re.sub(r"(?:的?药[物片品剂]?)+$", "", lowered).strip()
    if lowered in (
        "这个", "那个", "它", "这种", "那种", "这些", "那些", "药",
        "同样的药", "一样的药",
        # 泛称宾语：吃了点药/些药/片药（第一百二十八轮 [6]）
        "点药", "些药", "片药", "颗药", "点", "些",
        "一些药", "一点药",
    ) or pronoun in (
        "这个", "那个", "它", "这种", "那种", "这些", "那些",
        "同样的", "一样的", "同样", "一样", "这", "该", "此",
        "原来", "之前",
    ):
        return False
    if lowered in _LONG_STOP_CATEGORY_HINTS:
        # 类别词（抗凝药/化疗药/免疫抑制剂）是同类自指，不是他药
        # （第一百五十一轮 [2]）
        return False
    if alias_lower in lowered or lowered in alias_lower:
        return False
    if re.fullmatch(
        r"(?:[0-9一二两三四五六七八九十半几]+\s*(?:个)?\s*"
        r"(?:多)?\s*(?:天|日|周|星期|个月|月|年)"
        r"|半年|几天|一段时间|一阵子|长期|好久|很久)"
        r"(?:的疗程|疗程|左右)?",
        lowered,
    ):
        return False
    return True


#: 宾语前置的续用：「阿司匹林还在吃」。词表与 triage 的
#: _RESTART_OBJECT_BEFORE_RE 保持同一来源（第九十五/九十六轮）
_RESTART_OBJECT_BEFORE_RE = re.compile(
    r"([一-龥A-Za-z][一-龥A-Za-z0-9]{1,9})\s*(?:也|还|仍|都)?\s*"
    r"(?:还在吃|还在服用|仍在吃|仍在服用|仍然服用|继续吃|继续服用|"
    # 第194轮 [18]：与 _RESTART_USE_CORE 同步「服药」续用形式
    r"还在服药|仍在服药|仍然服药|继续服药|正在服药|还服药|仍服药|(?<![还仍正])在服药|"
    # 第194轮复核 [R6]：裸「服」宾语前置续用（二甲双胍还在服）
    r"还在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍在服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|"
    r"仍然服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|继续服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|"
    r"还服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|仍服(?!务|气|装|从|用|药|侍|役|刑|丧|软|老|输|毒|帖|罪|法|勤|饰)|"
    r"还在用|仍在用|继续用|还用|仍用|仍在使用|一直在用|"
    r"继续使用|还在使用|还吃|还服用|仍吃|接着吃|接着服|接着用|"
    r"仍然用)"
)


def _restart_names_other_medication(
    follow: str, alias_lower: str
) -> bool:
    """续用分句是否在说另一种药（还在吃阿司匹林/阿司匹林还在吃）。

    续用线索必须指回本药；换用其它药不能把已停用的药复活成当前
    用药（第八十九轮）。
    """
    text = str(follow or "")
    match = _RESTART_USE_CORE.search(text)
    if match is not None:
        # 括号规格（一片（2.5mg））不是他药宾语：先剔除括号内容，
        # 否则其中的小数点会把截断点提前（第一百五十一轮 [2]）
        remainder = re.sub(
            r"[（(][^）)]*[）)]",
            "",
            text[match.end():],
        )
        tail = re.split(
            r"[，。；,.!?！？\n]", remainder, maxsplit=1
        )[0][:12]
        if _restart_tail_is_other(tail, alias_lower):
            # 首个续用说的是另一种药（还在吃阿司匹林/在吃布洛芬）：
            # 不能复活本药；无宾语续用（昨天吃了/今天开始吃了）仍指
            # 本药，后一分句的他药宾语不覆盖本药续用
            # （第一百二十七轮 [2]）
            return True
    for before in _RESTART_OBJECT_BEFORE_RE.finditer(text):
        obj = re.sub(
            r"(?:这|那|个|种|些|药)+$", "", before.group(1)
        ).strip()
        if len(obj) < 2:
            continue
        if _mentions_other_drug_alias(obj, alias_lower):
            return True
    return False


#: 英文续用宾语：「still on aspirin」点名他药时不算本药重启
_ENGLISH_STILL_OBJ_RE = re.compile(
    r"\bstill\s+(?:take|taking|use|using|on)\s+"
    r"(?:(it|the\s+same|this)\b|"
    r"(?:(?:my|his|her|their|the)\s+)?([A-Za-z][A-Za-z\-]{2,})\b)",
    re.IGNORECASE,
)


#: 英文进行式续用宾语：「now I am on aspirin」（第一百零二轮 [7]）
_ENGLISH_NOW_OBJ_RE = re.compile(
    r"\bnow\s+(?:i\s*(?:'m|am)\s+)?(?:back\s+)?(?:on|taking|using)\s+"
    r"(?:(it|the\s+same|this)\b|"
    r"(?:(?:my|his|her|their|the)\s+)?([A-Za-z][A-Za-z\-]{2,})\b)",
    re.IGNORECASE,
)


def _english_resumed_false_positive(
    text: str, alias_lower: str
) -> bool:
    """resumed 用法是否其实不是本药续用。

    「never resumed it」是否定；「resumed aspirin instead」宾语是另一种
    药（第一百一十二轮 [11]）。
    """
    raw = str(text or "")
    if re.search(
        r"(?:never|not|n't)\s+(?:\w+\s+){0,3}resumed\b",
        raw,
        re.IGNORECASE,
    ):
        return True
    for match in re.finditer(
        r"resumed\s+(?:(?:taking|using)\s+)?([A-Za-z][A-Za-z-]*)",
        raw,
        re.IGNORECASE,
    ):
        obj = match.group(1).strip().lower()
        if obj in (
            "it", "the", "this", "again", "my", "some", "a", "an",
        ):
            continue
        if alias_lower.lower() in obj or obj in alias_lower.lower():
            continue
        # 「resumed taking aspirin」的宾语是 aspirin：另一药续用
        # （第一百一十三轮 [17]）
        return True
    return False


def _english_restart_names_other(
    follow: str, alias_lower: str
) -> bool:
    """英文续用分句是否点名另一种药（still on aspirin）。"""
    text = str(follow or "")
    for match in _ENGLISH_STILL_OBJ_RE.finditer(text):
        if (match.group(1) or "").strip():
            continue
        obj = (match.group(2) or "").strip()
        if not obj:
            continue
        if _mentions_other_drug_alias(obj, alias_lower):
            return True
    for match in _ENGLISH_NOW_OBJ_RE.finditer(text):
        if (match.group(1) or "").strip():
            # 代词宾语仍指本药
            continue
        obj = (match.group(2) or "").strip()
        if not obj:
            continue
        lowered = obj.lower()
        if alias_lower.lower() in lowered or lowered in alias_lower.lower():
            continue
        # 显式宾语不是本药（now I am on aspirin/vitamins）：不是本药续用
        return True
    # 第184轮复核三 [5]：restarted/resumed 后跟显式他药宾语
    # （restarted aspirin two days ago）不是本药续用
    for match in re.finditer(
        r"\b(?:restarted|resumed)\s+"
        r"(?!(?:it|this|the\s+same|them)\b)([a-z][a-z0-9 -]{1,30})",
        text,
        re.IGNORECASE,
    ):
        obj = match.group(1)
        if _mentions_other_drug_alias(obj, alias_lower):
            return True
    return False


_RESTART_USE_SUFFIX_EN = re.compile(
    r"\b(?:restarted|started (?:it )?again|taking (?:it )?again"
    # still take/use/using it 与 still taking/on 同为续用
    # （第九十八轮 [2]）
    r"|back on (?:it )?(?:again)?|still\s+(?:taking|on|take|use|using)"
    r"|continuing (?:it|to take)"
    # now I am on it again / now taking it again：进行式续用
    # （第一百零一轮 [2]）
    r"|now\s+(?:i\s*(?:'m|am)\s+)?(?:back\s+)?(?:on|taking|using)"
    r"\s+(?:it\s+)?(?:again)?"
    # kept/continued/continue (to) take/use it：代词宾语续用
    # （第九十四轮 [2]）
    r"|(?:kept|keeps?|continued|continues?|have continued"
    r"|has continued|have kept|has kept)\s+(?:on\s+)?"
    r"(?:taking|to take|using|to use)?\s*(?:it|the same|this)"
    # resumed (it) / now I take it again / started taking it again：
    # 明确恢复用药（第一百一十一轮 [7]）
    r"|resumed(?:\s+it)?"
    r"|now\s+(?:i\s+)?(?:take|use)\s+(?:it\s+)?again"
    r"|started\s+(?:taking|using)\s+(?:it\s+)?again"
    # I am taking it now / now I take it daily / started taking it
    # last month：代词宾语的一般现在时/后进行式续用
    # （第一百一十六轮 [7][15]）
    r"|i\s*(?:'m|am)\s+(?:taking|using)\s+it\s+now"
    r"|now\s+(?:i\s+)?(?:take|use)\s+it\b"
    r"|started\s+(?:taking|using)\s+it\s+"
    r"(?:last|this|in|at|on|since|yesterday|today)"
    # I take it now / take it daily now / I have been taking it
    # since last year（第一百一十七轮 [13]）
    r"|i\s+(?:take|use)\s+it\s+(?:now|daily|every\s+day)"
    r"|i\s*(?:'m|am)\s+on\s+it\s+now"
    r"|(?:i\s+)?(?:'ve|have)\s+been\s+(?:taking|using)\s+it)\b",
    re.IGNORECASE,
)
#: 持续用药形态：「以前吃过，现在每天吃一片」仍是当前用药；
#: 宾语是另一种药（每天吃阿司匹林）时不算本药续用
_CONTINUOUS_USE_AFTER_RE = re.compile(
    r"(?:每天|每日|天天|一直|持续|规律|长期|常年|隔天|隔日|"
    r"每两天|每二天|每三天|每周|每星期|每礼拜|"
    r"早上|早晨|上午|中午|下午|晚上|晚间|睡前)"
    r"(?:都|也|还|在|坚持)?"
    # 时段词（第一百四十九轮 [1]）
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前|饭前|饭后)?"
    r"(?:吃|服用|口服|服|用)"
    r"(?!饭|菜|水果|东西|零食|早餐|午餐|晚餐|汤|粥|面)"
    r"\s*([一-龥A-Za-z0-9]{0,12})"
    # 纯剂量续用：现在每天一片（第一百四十九轮 [1]）
    r"|(?:现在|目前|当前|如今)(?:都|也|还)?"
    # 隔天/隔周频次与纯时段词同样是续用（第一百五十二轮 [7]、
    # 第一百五十三轮 [4]）
    r"(?:(?:每天|每日|天天|一天|一日|每晚|每早|隔天|隔日|"
    r"每两天|每二天|每周|每星期|每礼拜)|"
    r"(?:早上|早晨|上午|中午|下午|晚上|晚间|睡前))"
    r"[^，。；,.!?！？\n]{0,4}?(?:吃|服用|口服|用)?\s*"
    r"(?:[0-9一二两三四五六七八九十半]+(?:\.[0-9]+)?\s*"
    r"(?:mg|毫克|g|克|片|粒|单位|iu|ug)|一片半?|半片|一片)?"
)


def _continuous_restart_matches(follow: str, alias_lower: str) -> bool:
    """持续用药分句是否指当前药（空/数量/同药宾语）。"""
    for match in _CONTINUOUS_USE_AFTER_RE.finditer(follow or ""):
        obj = re.split(
            r"[，。；,.!?！？\n和及与、]", match.group(1) or ""
        )[0].strip()
        # 先剥离数量+单位：「每天吃一片阿司匹林」是另一种药，
        # 「每天吃一片」才是本药的剂量续用
        obj = re.sub(
            r"^[0-9一二两三四五六七八九十半几]+\s*"
            r"(?:片|粒|丸|袋|包|支|瓶|滴|毫升|ml|mg|毫克|克|g|单位|iu)\s*",
            "",
            obj,
            flags=re.IGNORECASE,
        )
        # 时间补语/语气助词不是药名宾语
        obj = re.sub(
            r"(?:到现在|到今天|至今|到现在为止|以来|为止|一直)$", "", obj
        ).strip()
        obj = re.sub(r"(?:着|呢|啊|呀|吧|了|啦)+$", "", obj).strip()
        if not obj:
            return True
        if re.match(r"^[0-9一二两三四五六七八九十半几]+", obj):
            return True
        obj_lower = obj.lower()
        if alias_lower and (
            alias_lower in obj_lower or obj_lower in alias_lower
        ):
            return True
    return False
_PAST_USE_PREFIX_EN = re.compile(
    r"(?:used to|previously|formerly)\s+(?:take|taking|use|using)?\s*$"
    # 第192轮 [6]：Last year I took warfarin / A year ago I took warfarin
    r"|(?:last\s+(?:year|month)|(?:(?:a|one|two|three|\d+|a\s+few|few|"
    r"several)\s+(?:years?|months?)|years?|months?)\s+ago)"
    r"\s*(?:i\s+|he\s+|she\s+|they\s+)?(?:took|taken|used)"
    r"\s+(?:my\s+)?(?:last\s+)?\s*$",
    re.IGNORECASE,
)
#: 第192轮 [6]：英文药名后的远期时间语（took warfarin last year /
#: a year ago）必须配合过去式动词前缀才按既往用药（I took warfarin
#: this morning 仍是今天服药）
_PAST_USE_VERB_PREFIX_EN = re.compile(
    r"\b(?:took|taken|used|was\s+on|were\s+on)\s+"
    r"(?:my\s+|the\s+)?(?:last\s+)?\s*$",
    re.IGNORECASE,
)
_PAST_USE_SUFFIX_EN = re.compile(
    r"^\s*(?:last\s+(?:year|month)|"
    r"(?:(?:a|one|two|three|\d+|a\s+few|few|several)\s+"
    r"(?:years?|months?)|years?|months?)\s+ago)\b",
    re.IGNORECASE,
)


def _clause_bounds(text: str, start: int, end: int) -> tuple:
    """药名所在分句的起止位置。"""
    left = 0
    for index in range(start - 1, -1, -1):
        if text[index] in "，。；,.!?！？\n":
            left = index + 1
            break
    right = len(text)
    for index in range(end, len(text)):
        if text[index] in "，。；,.!?！？\n":
            right = index
            break
    return left, right


_DOSE_BEFORE_STOP_RE = re.compile(
    r"^\s*(?:"
    r"[0-9一二两三四五六七八九十半几]+(?:\.[0-9]+)?\s*"
    r"(?:mg|毫克|克|g|片|粒|丸|袋|包|支|瓶|滴|毫升|ml|单位|iu|"
    r"颗|枚|贴|吸)"
    r"\s*(?:(?:每日|每天|每晚|每早|每次|隔天|隔日|每两天|"
    r"一天|一日)\s*"
    r"(?:[一二两三四五六七八九十0-9]+(?:\.[0-9]+)?|半)\s*"
    r"(?:次|片|粒|颗)?|"
    r"qd|bid|tid|qn)?"
    # 频次在前：华法林 每天一片 已停用两年（第一百二十八轮 [13]）
    r"|(?:每日|每天|每晚|每早|每次|隔天|隔日|每两天|"
    r"一天|一日)\s*"
    r"(?:[一二两三四五六七八九十0-9]+(?:\.[0-9]+)?|半)\s*"
    r"(?:次|片|粒|颗)"
    r"|qd|bid|tid|qn"
    r")\s*(?:已|已经)?\s*"
    r"(?:停用|停药|停服|停了|停止服用|停止使用|不吃了)",
    re.IGNORECASE,
)
#: 英文「药名 剂量 stopped」：warfarin 3mg stopped two years ago
#: （第一百二十八轮 [14]）
_EN_DOSE_STOP_RE = re.compile(
    r"^\s*[0-9.]+\s*(?:mg|g|mcg|μg|µg|iu|units?|tablets?|pills?)\s*"
    r"(?:(?:daily|bid|tid|qd|once\s+(?:a\s+)?day|"
    r"twice\s+(?:a\s+)?day)\s*)?"
    r"(?:(?:was|is|are|has\s+been|have\s+been|had\s+been|been)\s+)?"
    r"(?:stopped|discontinued|ceased|quit)\b",
    re.IGNORECASE,
)


def _dose_stop_suffix(
    suffix: str, alias_lower: str = ""
) -> str:
    """「药名 3mg 已停用两年/停用三天」中剂量片后的停药等级。

    返回 "recent"/"stopped"/""（未命中）；近期与远期口径与
    _RECENT_STOP_* 一致（第一百二十七轮 [3]）。
    """
    match = _DOSE_BEFORE_STOP_RE.match(str(suffix or ""))
    if match is None:
        return ""
    rest = str(suffix or "")[match.end():]
    tail = re.split(r"[，。；,.!?！？\n]", rest, maxsplit=1)[0][:16]
    if not tail.strip():
        # 裸「已停用」时长未知：保持未决，沿用其他条件的保守判定
        return ""
    probe = "停用" + tail
    if (
        _RECENT_STOP_SUFFIX.search(probe) is not None
        or _RECENT_STOP_CONTEXT.search(probe) is not None
        or _RECENT_NO_EAT_CONTEXT.search(probe) is not None
    ):
        return "recent"
    return "stopped"


_RECENT_STOP_FOLLOW_ZH_RE = re.compile(
    r"^(?:已经?|才|都|就|刚好?|刚刚?)?\s*"
    r"(?:昨天|昨晚|前天|今天|今早|今晨|前几天(?:了)?|几天(?:了)?|"
    r"(?<![零半0-9一二三四五六七八九十])(?:[1-9]|1[0-4]|"
    r"[一二两三四五六七八九]|十[一二三四]?|十\s*来)\s*(?:天|日)(?:了)?|"
    r"(?<![0-9一二两三四五六七八九十])(?:1|一)\s*(?:个)?\s*"
    r"(?:周|星期|礼拜)(?:半)?(?:了)?|"
    r"(?<![0-9一二两三四五六七八九十])(?:2|两|二)\s*(?:个)?\s*"
    r"(?:周|星期|礼拜)(?!半)(?:了)?|"
    r"半\s*(?:个)?\s*(?:周|星期|礼拜)(?:了)?|"
    # 第184轮复核三 [12]：裸半个月/15天/两周半超过 14 天阈值按已停，
    # 只有带「快/将近/不到」等阈值修饰才算近期停药
    r"(?:快|快要|将要|即将|将近|接近|差不多|不到|不足|没到|未满|"
    r"不满|没满|差)\s*(?:半步|半个月|半\s*月|15\s*天|十五天|"
    r"两周半)(?:了)?)\s*$"
)


def _recent_stop_across_comma_zh(prefix: str, suffix: str, long_suffix: str) -> bool:
    """第184轮 [3]：停药动词与近期时长被逗号隔开
    （我停了华法林，两天了 / 华法林停了，快半个月了）。"""
    if not (
        _STOPPED_USE_PREFIX.search(prefix)
        or _STOPPED_USE_SUFFIX.match(suffix)
    ):
        return False
    # long_suffix 从药名末尾开始，含本分句的 suffix（停了）与后续分句
    rest = long_suffix or ""
    if suffix and rest.startswith(suffix):
        rest = rest[len(suffix):]
    # 第185轮 [6]：只跨逗号边界，不跨句号；句号后的时长属于下一句
    if re.match(r"\s*[。；;！!？?.]", rest or "") is not None:
        return False
    tail = re.sub(r"^[，,\s]+", "", rest)
    first = re.split(r"[，。；,.!?！？\n]", tail, maxsplit=1)[0]
    return _RECENT_STOP_FOLLOW_ZH_RE.match(first.strip()) is not None


def _recent_stop_across_comma_en(prefix: str, suffix: str, far_suffix: str) -> bool:
    """第184轮 [3]：英文停药动词与时长被逗号隔开
    （I stopped taking warfarin, two days ago / warfarin 3mg stopped, yesterday）。"""
    if not (
        _STOPPED_USE_PREFIX_EN.search(prefix)
        or _EN_DOSE_STOP_RE.match(suffix or "")
        or _STOPPED_USE_SUFFIX_EN.match(suffix or "")
    ):
        return False
    # 第184轮复核 [6]：far_suffix 从药名末尾开始、含本分句 suffix
    # （3mg stopped），须先剥离本分句再取逗号后的时长
    rest = far_suffix or ""
    if suffix and rest.startswith(suffix):
        rest = rest[len(suffix):]
    # 第184轮复核 [2]：只跨逗号边界，不跨句号；本分句已有
    # years/months ago 等远期停药时不再桥接
    if re.match(r"\s*[.。!?！？;；]", rest or "") is not None:
        return False
    if re.search(
        r"(?:\b(?:[3-9]|\d{2,}|three|four|five|six|seven|eight|nine|"
        r"ten|eleven|twelve|eighteen|twenty)\s+weeks?\s+ago\b|"
        r"\b(?:\d+|a|an|one)\s*(?:months?|years?|decades?)\s+ago\b|"
        r"\bmonths?\s+ago\b|\byears?\s+ago\b)",
        suffix or "",
        re.IGNORECASE,
    ):
        # 第184轮复核三 [5]：6 周及以上/月/年前的停药属远期
        return False
    if re.match(r"^[，,]", rest or "") is None:
        return False
    tail = re.sub(r"^[，,：:\s]+", "", rest)
    first = re.split(r"[，。；,.;!?！？\n]", tail, maxsplit=1)[0].strip()
    if re.search(
        r"\b(?:started|start|began|begin|restarted|restart|resumed|"
        r"resume|took|taking|take|switched|changed|increased|decreased|"
        r"added|prescribed|using|use|i|he|she|they|patient|we)\b",
        first,
        re.IGNORECASE,
    ):
        # 第184轮复核三 [5]：后分句含另一动作/另一药/另一主语
        # （yesterday I started aspirin / restarted aspirin two days ago）
        return False
    stopped_probe = "stopped " + first
    matched = _RECENT_STOP_CONTEXT_EN.match(stopped_probe)
    if matched is None:
        # 第195轮 [8]：a week back/two weeks back/fortnight 等口语时长
        matched = _RECENT_STOP_BACK_EN.match(stopped_probe)
    if matched is None or matched.end() != len(stopped_probe):
        return False
    return True


def _alias_matches(text: str, alias: str) -> bool:
    """匹配药名：英文按单词边界、否定语境与短中文别名按用药语境过滤。"""
    alias_lower = alias.lower()
    ascii_alias = alias_lower.isascii() and all(
        char.isalnum() or char in " -" for char in alias_lower
    )
    if ascii_alias:
        for match in re.finditer(
            rf"(?<![a-z0-9_]){re.escape(alias_lower)}s?(?![a-z0-9_])",
            text,
        ):
            left, right = _clause_bounds(text, match.start(), match.end())
            prefix = text[left:match.start()]
            suffix = text[match.end():right]
            long_suffix = text[match.end():right + 25]
            # 英文停药分句常以逗号紧邻药名：25 字窗口会截断
            # "stopped taking it yesterday"，英文模式单独用更宽窗口
            far_suffix = text[match.end():right + 40]
            # 英文续用宾语（"ago, but I am still on aspirin"）可能在
            # 逗号后更深：判定与归属用固定 90 字窗口，避免截断成
            # "aspir" 导致他药被判回本药（第九十一轮 [8]）
            en_suffix = text[match.end():right + 90]
            # off 停药必须保留药名位置：拼接窗口会把「off warfarin
            # a week ago」压成「off a week ago」，无法与「off a week
            # ago（休假）」区分（第一百七十七轮复核 [14]）
            off_span = text[max(0, match.start() - 40):right + 90]
            if _NEGATED_STOP_PREFIX.search(prefix):
                # 「没有停用」= 仍在服用
                return True
            if (
                _USE_DOUBLE_NEGATION.search(prefix)
                or _USE_DOUBLE_NEGATION_EN.search(prefix)
                or _DOSE_MISSED_PREFIX_EN.search(prefix + suffix)
                # 中文时间/停药表述作用于整段文本，与药名语言无关：
                # 「我今天没吃 warfarin」「下周就不吃 warfarin 了」
                or (
                    _DOSE_MISSED_PREFIX.search(prefix + suffix)
                    and _missed_dose_names_term(
                        text[left:right + 20], alias_lower
                    )
                )
                # 「没吃 warfarin 三天了」：时长在药名之后同样是漏服
                # （第九十四轮 [7]）；漏服宾语必须是本药
                # （第九十五轮 [16]）
                # 漏服时长可能落在下一分句（华法林没有吃，已经三天了）
            # （第一百六十轮 [3]）
            or _missed_dose_names_term(
                text[left:right + 20], alias_lower
            )
                or _FUTURE_STOP_PREFIX.search(prefix)
                or _FUTURE_STOP_CONTEXT.search(prefix + suffix)
                or _NEGATED_STOP_PREFIX_EN.search(prefix)
                or _INTENT_STOP_PREFIX.search(prefix)
                or _INTENT_STOP_SUFFIX.search(suffix)
                # 停用X可以吗：宾语后置的情态疑问仍是询问，按仍在用药
                # 处理（第一百零一轮 [11]）；第185轮 [3]：停药动词后接
                # 担忧/疑问谓语（有风险吗/需要注意什么）同样按在用
                or (
                    _STOPPED_USE_PREFIX.search(prefix)
                    and (
                        _STOP_QUESTION_SUFFIX.search(suffix)
                        or _stop_suffix_asks_question(suffix)
                    )
                )
                or _NEGATED_STOP_SUFFIX.search(suffix)
                or _CONTINUOUS_USE_PREFIX.search(prefix)
                or (
                    _RESTART_USE_SUFFIX.search(long_suffix)
                    and not _restart_names_other_medication(
                        long_suffix, alias_lower
                    )
                )
                or (
                    _continuous_restart_matches(long_suffix, alias_lower)
                    and not _restart_names_other_medication(
                        long_suffix, alias_lower
                    )
                )
                or (
                    _RESTART_USE_SUFFIX_EN.search(en_suffix)
                    and not _english_restart_names_other(
                        en_suffix, alias_lower
                    )
                    and not _english_resumed_false_positive(
                        en_suffix, alias_lower
                    )
                )
                or _ADHERENCE_USE_PREFIX.search(prefix)
                and _negated_use_prefix_matches(prefix)
                or _RECENT_STOP_PREFIX.search(prefix)
                or _RECENT_STOP_PREFIX_EN.search(prefix)
                or _RECENT_STOP_SUFFIX.search(suffix)
                or _dose_stop_suffix(suffix, alias_lower) == "recent"
                or _RECENT_STOP_SUFFIX_EN.search(suffix)
                or _RECENT_STOP_CONTEXT.search(prefix + suffix)
                or _RECENT_NO_EAT_CONTEXT.search(prefix + suffix)
                # 第196轮 [18]：拼接窗口里 stopped 分句必须针对本药
                # （跨越药名边界或宾语为本药/回指）
                or _recent_stop_far_targets_alias(
                    _RECENT_STOP_CONTEXT_EN,
                    prefix + suffix,
                    alias_lower,
                    join_pos=len(prefix),
                )
                or _recent_stop_far_targets_alias(
                    _RECENT_STOP_BACK_EN,
                    prefix + suffix,
                    alias_lower,
                    join_pos=len(prefix),
                )
                or _RECENT_STOP_OFF_EN.search(off_span)
                # 英文跨分句近期停药：I used to take warfarin,
                # stopped yesterday 与中文「之前吃…昨天停药」同义
                # 第196轮 [18]：far 窗口的 stopped 分句必须针对本药
                or _recent_stop_far_targets_alias(
                    _RECENT_STOP_CONTEXT_EN, far_suffix, alias_lower
                )
                # 第195轮 [8]：跨分句的 a week back 等近期口语时长
                or _recent_stop_far_targets_alias(
                    _RECENT_STOP_BACK_EN, far_suffix, alias_lower
                )
                # 「1.5 weeks ago」的小数点会截断子句边界：把名称前的
                # stopped 与远后缀拼接后再判一次（第一百三十八轮 [6]）
                or _recent_stop_far_targets_alias(
                    _RECENT_STOP_CONTEXT_EN,
                    prefix + far_suffix,
                    alias_lower,
                    join_pos=len(prefix),
                )
                or _recent_stop_far_targets_alias(
                    _RECENT_STOP_BACK_EN,
                    prefix + far_suffix,
                    alias_lower,
                    join_pos=len(prefix),
                )
                # 第184轮 [3]：停药动词与时长被逗号隔开
                or _recent_stop_across_comma_en(prefix, suffix, far_suffix)
                or _RECENT_STOP_OFF_EN.search(off_span)
                or _RECENT_STOP_OFF_EN.search(far_suffix)
                or _RECENT_SINCE_EN.search(prefix + far_suffix)
                # 「1.5 weeks since」的小数点会截断子句边界：用更宽的左侧窗口复判（第一百三十九轮 [12]）
                or _RECENT_SINCE_EN.search(
                    text[max(0, match.start() - 80):match.start()]
                    + far_suffix
                )
            ):
                return True
            if (
                _long_stop_applies_to_alias(
                    prefix + text[match.end():right + 120],
                    alias_lower,
                )
                or _STOPPED_USE_PREFIX.search(prefix)
                or _STOPPED_USE_PREFIX_LONG.search(prefix)
                # 药名后置的既往否定 + 拟用询问（布洛芬没吃过，
                # 想吃一片可以吗）按拟用处理（第一百五十五轮 [4]）
                # 第185轮 [3]：同分句疑问/担忧谓语（停药有风险吗）不是已停药
                or (
                    _STOPPED_USE_SUFFIX.search(suffix)
                    and not _stop_suffix_asks_question(suffix)
                    and not (
                        _INTENT_USE_SUFFIX.search(long_suffix)
                        and not _intent_targets_other(
                            long_suffix, alias_lower
                        )
                    )
                )
                or _dose_stop_suffix(suffix, alias_lower) == "stopped"
                or _switched_away_to_drug_en(prefix, suffix)
                or (
                    _BRACKET_STOP_SUFFIX.search(suffix)
                    and not _bracket_stop_is_recent(suffix)
                )
                or _PAST_USE_SUFFIX.search(suffix)
                # 第192轮 [6]：took warfarin last year / a year ago
                or (
                    _PAST_USE_VERB_PREFIX_EN.search(prefix)
                    and _PAST_USE_SUFFIX_EN.search(suffix)
                )
                or _STOPPED_USE_SUFFIX_EN.search(suffix)
                or _EN_DOSE_STOP_RE.search(suffix)
                or (
                    _BRACKET_STOP_SUFFIX.search(suffix)
                    and not _bracket_stop_is_recent(suffix)
                )
                or _STOPPED_USE_PREFIX_EN.search(prefix)
                # 否定既往用药后紧跟拟用询问（没吃过布洛芬，想吃一片
                # 可以吗）仍按拟用参与相互作用；拟用宾语是其它药/食物
                # 时豁免不生效（第一百五十四轮 [7]、第一百五十五轮
                # [6]）
                or (
                    _negated_use_prefix_matches(prefix)
                    and not (
                        _INTENT_USE_SUFFIX.search(long_suffix)
                        and not _intent_targets_other(
                            long_suffix, alias_lower
                        )
                    )
                )
                # 第181轮 [9]：「以前没吃过」是否认未用药而非既往用药
                or (
                    _PAST_USE_PREFIX.search(prefix)
                    and not _negated_use_prefix_matches(prefix)
                )
                or _PAST_USE_PREFIX_EN.search(prefix)
                # 英文否定用药带近期时长（I have not taken warfarin
                # for 3 days/since yesterday）仍按在用处理
                # （第一百六十五轮 [4]）
                or (
                    _NEGATED_USE_PREFIX_EN.search(prefix)
                    and _EN_RECENT_STOP_WINDOW.search(suffix) is None
                    # 第194轮 [7][8]：never take warfarin without food
                    # 这类带条件从句的习惯句预设正在服药，不是否认
                    # 第196轮 [8]：用更宽窗口判断条件后是否另起独立分句
                    and not (
                        _EN_NEVER_HABIT_PREFIX_RE.search(prefix)
                        and _en_never_habit_condition(en_suffix)
                    )
                )
            ):
                continue
            return True
        return False

    start = text.find(alias_lower)
    while start != -1:
        end = start + len(alias_lower)
        left, right = _clause_bounds(text, start, end)
        prefix = text[left:start]
        suffix = text[end:right]
        # 续用/重启常出现在下一个分句（「停了半年，最近又吃上了」）：
        # 允许向后多看一段，句号仍截断
        long_suffix = text[end:right + 25]
        # 第187轮 [9][12]：换药目标之后同一句内的后续分句（跨逗号，
        # 到句号/问号/感叹号/换行为止），供换药否定/疑问尾判定
        follow_end = len(text)
        for follow_index in range(right, len(text)):
            if text[follow_index] in "。！？!?\n":
                follow_end = follow_index
                break
        follow_clause = text[right:follow_end][:60]
        if (
            _USE_DOUBLE_NEGATION.search(prefix)
            or (
                _DOSE_MISSED_PREFIX.search(prefix + suffix)
                and _missed_dose_names_term(
                    text[left:right + 20], alias_lower
                )
            )
            # 「没吃华法林三天了」：时长在药名之后同样是漏服
            # （第九十四轮 [7]）；漏服宾语必须是本药
            # （第九十五轮 [16]）
            # 漏服时长可能落在下一分句（华法林没有吃，已经三天了）
            # （第一百六十轮 [3]）
            or _missed_dose_names_term(
                text[left:right + 20], alias_lower
            )
            or _FUTURE_STOP_PREFIX.search(prefix)
            or _FUTURE_STOP_CONTEXT.search(prefix + suffix)
            or _NEGATED_STOP_PREFIX.search(prefix)
            or _NEGATED_STOP_SUFFIX.search(suffix)
            or _INTENT_STOP_SUFFIX.search(suffix)
            # 停用X可以吗：宾语后置的情态疑问仍是询问，按仍在用药
            # 处理（第一百零一轮 [11]）；第185轮 [3]：停药动词后接
            # 担忧/疑问谓语（有风险吗/需要注意什么）同样按在用
            or (
                _STOPPED_USE_PREFIX.search(prefix)
                and (
                    _STOP_QUESTION_SUFFIX.search(suffix)
                    or _stop_suffix_asks_question(suffix)
                )
            )
            or _INTENT_STOP_PREFIX.search(prefix)
            or (
                _INTENT_BEFORE_OBJECT.search(prefix)
                and _STOPPED_USE_SUFFIX.search(suffix)
            )
            or _CONTINUOUS_USE_PREFIX.search(prefix)
            or (
                _RESTART_USE_SUFFIX.search(long_suffix)
                and not _restart_names_other_medication(
                    long_suffix, alias_lower
                )
            )
            or (
                _continuous_restart_matches(long_suffix, alias_lower)
                and not _restart_names_other_medication(
                    long_suffix, alias_lower
                )
            )
            or _RECENT_STOP_PREFIX.search(prefix)
            or _RECENT_STOP_SUFFIX.search(suffix)
            or _dose_stop_suffix(suffix, alias_lower) == "recent"
            or _RECENT_STOP_CONTEXT.search(prefix + suffix)
            or _RECENT_NO_EAT_CONTEXT.search(prefix + suffix)
            # 「我之前吃华法林，昨天停药了」：近期停药仍有抗凝作用，
            # 跨分句绑定到药名
            or _RECENT_STOP_CONTEXT.search(long_suffix)
            or _RECENT_NO_EAT_CONTEXT.search(long_suffix)
            # 第184轮 [3]：停药动词与近期时长被逗号隔开
            or _recent_stop_across_comma_zh(prefix, suffix, long_suffix)
            or (
                _ADHERENCE_USE_PREFIX.search(prefix)
                and _negated_use_prefix_matches(prefix)
            )
        ):
            return True
        if (
            # 「没吃完，……，已经停药一年了」：远期停药覆盖未吃完的
            # 续用；停药分句可能隔着多段生活描述，按更长的后缀窗口
            # 扫描，但停药必须指向当前药（他药停药不能误伤）
            _long_stop_applies_to_alias(
                # 停药动词可能在药名之前（我停华法林两年了）：
                # 窗口并入本分句前缀，宾语归属仍由函数内部校验
                # （第一百零五轮 [8]）
                prefix + text[end:right + 120], alias_lower
            )
            or _list_shared_stop_matches(suffix, prefix)
            # 「A、B，都停了两年」：群标记可能在逗号之后（跨一个
            # 分句边界），用更长的窗口（第一百零八轮 [16]）
            or _list_shared_stop_matches(long_suffix, prefix)
            or _STOPPED_USE_PREFIX.search(prefix)
            or _STOPPED_USE_PREFIX_LONG.search(prefix)
            # 药名后置的既往否定 + 拟用询问（布洛芬没吃过，想吃一片
            # 可以吗）按拟用处理（第一百五十五轮 [4]）
            # 第185轮 [3]：同分句疑问/担忧谓语（停药有风险吗）不是已停药
            or (
                _STOPPED_USE_SUFFIX.search(suffix)
                and not _stop_suffix_asks_question(suffix)
                and not (
                    _INTENT_USE_SUFFIX.search(long_suffix)
                    and not _intent_targets_other(long_suffix, alias_lower)
                )
            )
            or _dose_stop_suffix(suffix, alias_lower) == "stopped"
            # 「华法林两年前就改成氯吡格雷了」：本药已被换掉；剂量/
            # 频次/服法变化（改成吃半片/隔天一次）不算换药
            # （第一百零九轮 [16]、第一百一十轮 [1][7]）
            or _switched_away_to_drug(suffix, prefix, follow_clause)
            or (
                _BRACKET_STOP_SUFFIX.search(suffix)
                and not _bracket_stop_is_recent(suffix)
            )
            or _PAST_USE_SUFFIX.search(suffix)
            # 第192轮 [6]：took warfarin last year / a year ago
            or (
                _PAST_USE_VERB_PREFIX_EN.search(prefix)
                and _PAST_USE_SUFFIX_EN.search(suffix)
            )
            # 否定既往用药后紧跟拟用询问（没吃过布洛芬，想吃一片
            # 可以吗）仍按拟用参与相互作用；拟用宾语是其它药/食物
            # 时豁免不生效（第一百五十四轮 [7]、第一百五十五轮 [6]）
            or (
                _negated_use_prefix_matches(prefix)
                and not (
                    _INTENT_USE_SUFFIX.search(long_suffix)
                    and not _intent_targets_other(long_suffix, alias_lower)
                )
            )
            or (
                _PAST_USE_PREFIX.search(prefix)
                # 第181轮 [9]：「以前没吃过布洛芬，现在能吃吗」是对未用药
                # 的否认 + 拟用询问，不是既往用药；与相邻否定分支同口径
                and not _negated_use_prefix_matches(prefix)
                and not (
                    (
                        _DOSE_CHANGE_CONTINUATION.search(prefix)
                        or _DOSE_CHANGE_CONTINUATION.search(suffix)
                        or _DOSE_CHANGE_CONTINUATION.search(long_suffix)
                    )
                    and not (
                        _dose_continuation_names_other(prefix, alias_lower)
                        or _dose_continuation_names_other(
                            suffix, alias_lower
                        )
                        or _dose_continuation_names_other(
                            long_suffix, alias_lower
                        )
                    )
                )
            )
        ):
            start = text.find(alias_lower, end)
            continue

        if alias_lower in _AMBIGUOUS_SHORT_ALIASES:
            gate_prefix = text[max(0, start - 4):start]
            suffix = text[end:end + 3]
            usable = (
                any(verb in gate_prefix for verb in _MEDICATION_VERBS)
                or (start == 0 and not text[end:].strip())
                or suffix.startswith((
                    "片", "粒", "胶囊", "针", "注射", "滴", "喷", "剂",
                ))
                or gate_prefix.rstrip().endswith((
                    "、", "，", ",", "（", "(", "和", "与", "及", "+",
                ))
                or suffix.startswith(("、", "，", ",", "）", ")", "和", "与", "及"))
            )
            if not usable:
                start = text.find(alias_lower, end)
                continue

        return True
    return False


def _term_matches(text: str, term: str) -> bool:
    """过敏词等短词匹配；英文要求单词边界，避免 sulfa 命中 sulfate。"""
    lowered = term.lower()
    if not lowered:
        return False
    if lowered.isascii() and lowered.replace(" ", "").isalnum():
        return bool(re.search(
            rf"(?<![a-z0-9_]){re.escape(lowered)}s?(?![a-z0-9_])", text
        ))
    return lowered in text


#: 局部用糖皮质激素不进入全身相互作用判断
_TOPICAL_STEROID_MARKERS = (
    "滴眼", "眼液", "滴耳", "乳膏", "软膏", "外用", "喷雾",
    "洗剂", "凝胶", "贴剂",
)


def _find_drugs(text: str, group: str) -> List[str]:
    """返回文本中命中的组内规范药名（去重、保持定义顺序）。"""
    text = normalize_brand_drug_names(text)
    if group == "alcohol":
        # 酒类是行为描述而非药名：必须排除「不喝酒」「已戒酒」
        return ["酒精"] if _has_alcohol_use(text) else []
    if group == "corticosteroids":
        # 逐条药物过滤：氢化可的松乳膏/滴眼液不算全身用药。
        # 只跳过局部剂型所在的短语，不能把同段里的口服激素一起屏蔽
        found: List[str] = []
        for canonical, aliases in DRUG_GROUPS.get(group, ()):
            # 和/与/及 也要切分：同一短语里的口服激素不能被局部剂型
            # 标记一起跳过（「氢化可的松乳膏和泼尼松」）
            for chunk in re.split(
                r"(?:以及|[；;，,\n、和与及])", text
            ):
                if any(
                    marker in chunk
                    for marker in _TOPICAL_STEROID_MARKERS
                ):
                    continue
                if any(_alias_matches(chunk, alias) for alias in aliases):
                    found.append(canonical)
                    break
        return found
    found: List[str] = []
    for canonical, aliases in DRUG_GROUPS.get(group, ()):
        if any(_alias_matches(text, alias) for alias in aliases):
            if canonical not in found:
                found.append(canonical)
    return found


def find_drugs(text: Any, group: str) -> List[str]:
    """按药物组匹配文本中的药名，供化验联动等其他规则复用。"""
    return _find_drugs(
        normalize_brand_drug_names(_flatten(text).lower()), group
    )


#: 只从「对X过敏」「X过敏史」这类明确句式提取过敏原
_ALLERGY_STATEMENT_PATTERNS = (
    # 标签式过敏记录：过敏原：X / 过敏药物：X / 我过敏的药是X。
    # 必须带冒号或「是/为」，避免把「过敏原检测」「抗过敏药物」当成过敏史
    re.compile(
        r"(?<!抗)(?:我的|我|本人|患者)?\s*"
        r"(?:过敏原|过敏药物|过敏的药(?:物)?)\s*"
        r"(?:[：:]|[是为])\s*"
        r"([^\s，。；、,.!?！？：:]{1,20})"
    ),
    re.compile(r"对[^，。；,.!?！？]{1,20}?过敏"),
    re.compile(r"[^，。；,.!?！？]{1,20}?过敏史"),
    re.compile(r"过敏史\s*[：:]\s*([^\n，。；]{1,30})"),
    # 「我青霉素过敏」这类不带「对」的陈述；捕获组排除否定表达
    re.compile(
        r"(?:^|[，。；,.!?！？\n])\s*(?:我|本人|患者)?\s*"
        r"([^，。；,.!?！？\n]{1,20}?)\s*(?<!抗)过敏(?!史|的药|的药物)"
    ),
    # 英文陈述：「I'm allergic to penicillin」「penicillin allergy」
    # 「Allergy to penicillin」「penicillin allergic」；捕获只取药名
    # token，遇到 and/but/can/i 等词或标点即止，不能连带吞掉后面的
    # 在用药物（否则华法林等相互作用提示被静默抹掉，第八十一轮）
    re.compile(
        r"allergic\s+to\s+([a-z][a-z0-9\-]*(?:\s+[a-z][a-z0-9\-]*){0,2}?)"
        r"(?=\s*(?:[,.;!?\n，。；！？]|and\b|but\b|can\b|could\b|should\b|"
        r"may\b|i\b|we\b|$))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\ballerg(?:y|ies)\s+to\s+([a-z][a-z0-9\-]*"
        r"(?:\s+[a-z][a-z0-9\-]*){0,2}?)"
        r"(?=\s*(?:[,.;!?\n，。；！？]|and\b|but\b|can\b|could\b|should\b|"
        r"may\b|i\b|we\b|$))",
        re.IGNORECASE,
    ),
    re.compile(
        r"([a-z][a-z0-9\-]{0,20}?)\s+allerg(?:y|ies)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?!i\b|am\b|is\b|are\b|was\b|were\b|be\b|not\b|no\b"
        r"|never\b)([a-z][a-z0-9\-]{2,20})\s+allergic\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\ballerg(?:y|ies)\s*[:：]\s*([^\n,.;!?]{1,30})",
        re.IGNORECASE,
    ),
)

#: 检测结果不是过敏原（「阿莫西林阴性」）；阳性仍按过敏处理
_ALLERGY_RESULT_WORDS = ("阴性", "待查", "正常", "未查")

#: 句式前出现否定词时跳过（「我没有阿司匹林过敏」）
_ALLERGY_NEGATION_PATTERN = re.compile(
    r"(?:没有|无|未|否认|不|并非)[^，。；,.!?！？]{0,6}$"
)

#: 捕获内容本身带否定词时也跳过（「没有阿司匹林过敏」）
_ALLERGY_NEGATION_WORDS = ("没有", "无", "未", "否认", "不", "并非")


def _allergy_mentions_in_question(question: str) -> str:
    """提取问题中的过敏陈述，忽略否定表述。"""
    parts: List[str] = []
    for pattern in _ALLERGY_STATEMENT_PATTERNS:
        for match in pattern.finditer(question):
            prefix = question[max(0, match.start() - 12):match.start()]
            if _ALLERGY_NEGATION_PATTERN.search(prefix):
                continue
            if re.search(r"\b(?:not|no|never|non)\s*$", prefix, re.I):
                # 「not allergic to penicillin」「no known allergies」
                continue
            captured = match.group(1) if match.groups() else match.group(0)
            if any(word in captured for word in _ALLERGY_NEGATION_WORDS):
                continue
            if any(word in captured for word in _ALLERGY_RESULT_WORDS):
                continue
            # 结果词可能跟在捕获组之后（「青霉素过敏史阴性」
            # 「青霉素过敏原阴性」），捕获组里只有药名
            after = question[match.end():match.end() + 8]
            if any(word in after for word in _ALLERGY_RESULT_WORDS):
                continue
            parts.append(match.group(0))
    return " ".join(parts)


def _positive_allergy_field(value: Any) -> str:
    """清理结构化过敏史中的否定表述（“否认青霉素过敏”）。"""
    clauses = re.split(
        r"[，。；,.!?！？\n]", _flatten(value)
    )
    kept = []
    for clause in clauses:
        clause = clause.strip()
        if not clause:
            continue
        if (
            re.search(r"(?:没有|否认|无|未|并非)[^，。；]{0,8}过敏", clause)
            or "不过敏" in clause
        ):
            continue
        # 「过敏原：阿莫西林阴性」是阴性结果；但「磺胺过敏（未查）」
        # 已明确写了过敏，不能因为括号里的检查状态整段丢弃
        if (
            any(word in clause for word in _ALLERGY_RESULT_WORDS)
            and not re.search(r"过敏(?!原)", clause)
        ):
            continue
        kept.append(clause)
    return " ".join(kept).lower()


def _strip_allergy_statements(text: str) -> str:
    """从药物文本中移除过敏陈述，避免把过敏药当成正在服用。"""
    for pattern in _ALLERGY_STATEMENT_PATTERNS:
        text = pattern.sub(" ", text)
    return text


def _allergy_text(context: Dict[str, Any], question: str) -> str:
    parts = [
        # 档案过敏史里的家属分句（我爸对青霉素过敏）不能算患者本人
        # （第一百一十四轮 [16]）
        _positive_allergy_field(
            _patient_medication_text(
                str(context.get("allergies") or ""), context
            )
        ),
        _allergy_mentions_in_question(question),
    ]
    return " ".join(part for part in parts if part).lower()


def _dedupe(alerts: List[Dict[str, str]]) -> List[Dict[str, str]]:
    seen = set()
    result = []
    for alert in alerts:
        title = alert["title"]
        if title in seen:
            continue
        seen.add(title)
        result.append(alert)
        if len(result) >= MAX_ALERTS:
            break
    return result


from core.medication_text import (
    GENERIC_DRUG_NAME_RE,
    clause_mentions_drug_clause,
    normalize_brand_drug_names,
)

#: 家属称谓：家人的服药/停药/过敏不能算到患者本人头上
_FAMILY_MEDICATION_MARKERS = (
    "父亲", "母亲", "父母", "家人", "家族", "爷爷", "奶奶", "外公", "外婆",
    "丈夫", "妻子", "配偶", "哥哥", "姐姐", "弟弟", "妹妹", "儿子", "女儿",
    "爸爸", "妈妈", "爸", "妈", "老公", "老婆", "爱人", "老伴",
    "岳父", "岳母", "公公", "婆婆", "女婿", "儿媳", "姥姥", "姥爷",
    # 主语位置的家属表述（成人档案下不把家属用药算到患者头上）
    "家里人", "家里老人", "家中老人", "家里长辈",
    "我家孩子", "我家宝宝", "我家娃", "我家老人",
    "我孩子", "我宝宝", "我娃",
    # 裸称谓同样按家属处理：孩子/小孩/娃 在成人档案是家人，
    # 患儿档案由 _CHILD_SELF_MARKERS 保留为本人
    # （第一百一十四轮 [10]）
    "孩子", "小孩", "娃", "宝宝", "我的宝宝", "大宝", "二宝",
    "爹", "娘", "丈母娘", "公婆", "舅舅", "姑姑", "叔叔", "阿姨",
    # 媳妇/孙子辈/对象等常用称谓在成人档案同样按家属处理
    # （第一百一十五轮 [15]）
    "媳妇", "媳妇儿", "老丈人", "岳丈", "孙子", "孙女", "外孙",
    "外孙女", "对象", "男朋友", "女朋友", "闺女", "嫂子", "弟妹",
    "姐夫", "妹夫", "亲家", "侄子", "侄女", "外甥", "外甥女",
    "老爷子", "老太太",
    # 长幼/姻亲/表堂/继亲称谓（第一百四十四轮 [11]）
    "大哥", "大姐", "小弟", "小妹", "大嫂", "大伯", "伯父",
    "姑父", "姨夫", "表哥", "表姐", "堂哥", "堂弟", "大姨",
    "小姨", "婶婶", "继父", "继母",
    "表弟", "表妹", "堂姐", "堂妹", "表嫂", "堂嫂",
    # 英文家属表述
    "my father", "my mother", "my dad", "my mom", "my mum",
    "my husband", "my wife", "my son", "my daughter", "my brother",
    "my sister", "my grandfather", "my grandmother", "my grandma",
    "my grandpa", "my parents", "my family",
    "my uncle", "my aunt", "my cousin", "my nephew", "my niece",
)

#: 第191轮 [2]：含家属称谓字样的常见食品/品牌/固定搭配词不是家属
#: 主语（娃娃菜/老婆饼/婆婆丁/妈咪爱等），判定家属用药前先遮蔽，
#: 避免同分句里的患者药物相互作用被整句丢弃
_FAMILY_MARKER_FALSE_FRIENDS = (
    "娃娃菜", "娃娃鱼", "娃娃脸", "娃哈哈",
    "老婆饼", "老公饼", "老婆茶",
    "婆婆丁", "婆婆纳",
    "妈咪爱", "姑娘果", "女儿红", "女儿茶", "老爸茶",
    # 第192轮 [18]：含亲属字的高频食品/品牌词同样不是家属主语
    "老干妈", "老妈蹄花", "老妈兔头", "袋鼠妈妈", "宝宝霜",
    "宝宝金水", "老爹鞋",
)


def _mask_family_marker_false_friends(text: str) -> str:
    """第191轮 [2]：遮蔽含家属称谓字样的食品/品牌词。"""
    for word in _FAMILY_MARKER_FALSE_FRIENDS:
        if word in text:
            text = text.replace(word, "□" * len(word))
    return text
#: 患儿档案下这些称谓指患者本人（与 triage 的家属口径一致）
_CHILD_SELF_MARKERS = (
    "我儿子", "我女儿", "孩子", "宝宝", "患儿", "小朋友", "我娃",
)
#: 「孩子爸爸/孩子他爸/孩子奶奶」是家属定语，不是患儿本人
#: （第一百七十六轮 [11]）
_CHILD_RELATIVE_RE = re.compile(
    r"孩子(?:他)?(?:爸|妈)|孩子的(?:爸爸|妈妈)|"
    r"孩子(?:爷爷|奶奶|外婆|外公|姥爷|姥姥)"
)
#: 家属分句里的「给他/喂孩子」结构：药喂给患儿本人，不能按
#: 家属自身用药整句丢弃；否定受益与家属称谓宾语不算患儿服药
#: （第一百七十七轮 [5]、复核 [2][12]）
_CHILD_PATIENT_RECEIVER_RE = re.compile(
    # 第181轮 [8]：单字「不」否定改在 _search_child_patient_receiver 中
    # 按「裸双否定（不得不/不能不/不会不/不敢不/不可不/不是不）放行」
    # 判断，原定长 (?<!不) 会把「不得不给他/不能不喂孩子」直接挡掉
    r"(?<!没)(?<!没有)(?<!别)(?<!未)"
    # 两字及以上否定前缀同样是「否定受益」（第一百七十八轮 [7][10]）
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
#: 紧随家属用药分句的停药/续用分句仍属于该家属
_FAMILY_STOP_FOLLOW_RE = re.compile(
    r"^(?:"
    # 「两年前停了」「去年就停药了」：时间前置语序同样属于家属
    r"(?:[0-9一二两三四五六七八九十半几]+(?:个)?(?:年|月|天|周)"
    r"(?:多)?(?:前|以来)?|去年|前年|上个月|上周|多年前|好?多年|"
    r"最近|当时|那时)\s*(?:就|才|已经|已|早就)?\s*"
    r"|已经?|早就|现在|目前|之前|以前|刚刚?)?\s*"
    r"(?:停药|停用|停了|停服|停止服用|不吃了?|又吃|重新吃|重新服用)"
)
#: 家属转述患者本人用药（我爸让我吃/我妈建议我吃/my father told me to take）
_FAMILY_RELAY_RE = re.compile(
    r"(?:让|叫|劝|说|建议|叮嘱|嘱咐|要求|提醒|吩咐|交代|"
    r"给|喂|递|拿|送|督促|监督|哄着|看着)"
    r".{0,6}?我(.+)"
    r"|在[^，。；;?？]{0,10}?(?:督促|监督|陪同|陪伴|照料)下"
    r"[^，。；;?？]{0,4}?((?:吃|服用|服|用|喝).+)"
    r"|(?:told|asked|advised|reminded|wants?|wanted)"
    r"\s+(?:me|us)\s+to\s+(.+)",
    re.I,
)
_FAMILY_MARKER_TAIL = (
    "爸", "妈", "父亲", "母亲", "儿子", "女儿", "老公", "老婆",
    # 「家宝宝/家娃/家小孩」与「的孩子」同属家属称谓
    # （第一百三十六轮 [13]）
    "爱人", "爷爷", "奶奶", "外公", "外婆", "岳父", "岳母",
    "公公", "婆婆", "哥", "姐", "弟", "妹",
    # 「给我孩子/给娃吃药」的捕获段仍是家属（第一百三十五轮 [14]）
    "孩子", "宝宝", "娃", "小孩", "家人", "家孩子", "我家孩子",
    "家宝宝", "家娃", "家小孩",
)
#: 「我」后紧跟家属称谓时是定语（我爸爸/我妈），不是患者主语
_FAMILY_AFTER_I = (
    r"(?:的)?(?:"
    r"家(?:里)?(?:的)?(?:孩子|宝宝|娃|老人|人)|"
    r"爸|妈|爹|娘|爷|奶|外公|外婆|姥爷|姥姥|老公|老婆|"
    r"爱人|丈夫|妻子|儿子|女儿|儿|女|哥|姐|弟|妹|叔|姨|舅|姑|"
    r"孩子|宝宝|家人|父亲|母亲)"
)
def _patient_continuation_follows(
    clauses: list, index: int, clause: str
) -> bool:
    """家属分句后 1-2 句是否为患者本人的同一药物续用/过敏。

    与分诊共用 continuation_same_as_clause：宾语必须指向前一分句
    的同一药物/过敏原（「我也在吃维生素C」「我也有一只猫」不算）。
    """
    from core.triage import continuation_same_as_clause

    for follow in clauses[index + 1:index + 3]:
        follow = str(follow or "").strip()
        if follow and continuation_same_as_clause(follow, clause):
            return True
    return False


def _patient_self_mentioned(clause: str) -> bool:
    """分句是否确在描述患者本人的用药/过敏（而非提问框架）。

    「我想问一下我爸吃华法林」「我能吃布洛芬吗」里的「我」只是提问者，
    「我、「我和我爸都吃」「我和我爸一起吃」
    「我、我爸都对青霉素过敏」才是患者本人的描述。
    """
    # 「我生完孩子后一直吃华法林」「哄孩子时…」里的孩子是患者
    # 本人的产后/照护语境，不是家属用药（第一百三十轮 [7]）
    original_clause = clause
    clause = re.sub(
        r"生(?:完|了|下)?(?:个)?(?:孩子|宝宝|娃|小孩)"
        r"|(?:(?:我)?(?:孩子|宝宝|娃|小孩|儿子|女儿|闺女))"
        r"(?:出生|生下)(?:以后|后)?"
        # 「给孩子喂奶时吃了布洛芬」：哺乳是患者的时间状语
        r"|(?:给|为)(?:孩子|宝宝|娃|小孩)(?:喂奶|哺乳)"
        r"(?:时|的时候|期间|前后)?"
        # 「给孩子喂药/吃药时」同样是患者的时间状语
        # （第一百三十五轮 [2]）
        r"|(?:给|为)(?:孩子|宝宝|娃|小孩)"
        r"(?:喂药|吃药|服药|用药|喂完药)"
        r"(?=时|的时候|期间|前后|以后|之后|后|中)"
        # 「我带孩子去医院后吃了布洛芬」：带孩子是患者的时间状语，
        # 不能整句按家属用药丢弃（第一百三十二轮 [5]）。只有
        # 「喂孩子吃了布洛芬」这类给孩子喂药句式仍按家属
        # 「哄孩子吃药时吃了布洛芬」里的「吃药」是孩子服药的
        # 泛称，整段是患者本人的时间状语（第一百三十四轮 [5][6]）
        r"|(?:带|看|哄|抱|喂|养|照顾|陪|接|送|接送)(?:着|了)?"
        r"(?:孩子|宝宝|娃|小孩)"
        r"(?:吃|喝|服用|服)(?:了|完|饱)?(?:药|药片|药水|药物)"
        r"(?=时|的时候|期间|前后|以后|之后|后|中)"
        r"|(?:带|看|哄|抱|养|照顾|陪|接|送|接送)(?:着|了)?"
        r"(?:孩子|宝宝|娃|小孩|我妈|我爸爸?|妈妈|爸爸|爸妈|父母|"
        r"老人|老伴|爷爷|奶奶|老婆|老公|爱人|丈夫|妻子|儿子|"
        r"女儿|儿媳|女婿|我老婆|我老公|我爱人|我丈夫|我妻子|"
        r"我儿子|我女儿|孙子|孙女|外孙|外孙女|外公|外婆|姥爷|姥姥|"
        r"哥哥|姐姐|弟弟|妹妹|媳妇|婆婆|公公|岳父|岳母|对象|闺女|"
        r"嫂子|弟妹)"
        # 「哄孩子吃了布洛芬/把布洛芬吃了」是给孩子服药：
        # 照护动词仍属家属语境（第一百三十四轮 [10]）
        r"(?!吃|喝|服用|服(?![气])|用|"
        r"把[^，。；;?？]{0,8}?(?:吃|喝|服用|服(?![气])|用))"
        r"|喂(?:着|了)?(?:孩子|宝宝|娃|小孩)"
        r"(?=时|的时候|期间|前后|以后|之后|后|中)"
        # 「把孩子哄睡后/喂完孩子奶后」= 患者的时间状语
        # （第一百三十五轮 [9]）
        r"|把(?:孩子|宝宝|娃|小孩)[^，。；;?？]{0,6}?"
        r"(?:哄睡|哄着|哄好|喂饱|喂完|抱睡)"
        r"[^，。；;?？]{0,2}?(?:后|之后|以后)"
        r"|喂完(?:了)?(?:孩子|宝宝|娃|小孩)?(?:奶|母乳)?"
        r"(?:后|之后|以后)"
        r"|(?:给|为)(?:孩子|宝宝|娃|小孩)(?:喂完)?(?:奶|母乳)"
        r"(?:后|之后|以后)"
        # 「给孩子洗完澡/冲奶粉/换完尿布/接孩子放学后」同样是患者
        # 的时间状语；中间出现服药动词时仍是家属给药
        # （第一百三十六轮 [7][11]）
        r"|(?:给|帮|替|为)(?:孩子|宝宝|娃|小孩)"
        r"(?:(?!吃|喝|服用|服(?!气)|用|喂)[^，。；;?？]){0,10}?"
        r"(?:时|的时候|后|之后|以后)"
        r"|(?:给|帮|替|为)(?:孩子|宝宝|娃|小孩)"
        r"(?:做|弄|烧|炒)(?:完|好)?(?:了)?(?:饭|菜)"
        r"|(?:给|帮|替|为)(?:孩子|宝宝|娃|小孩)"
        r"(?:换|洗)(?:完|好)?(?:了)?(?:尿布|澡|衣服|屁股)"
        r"|(?:给|帮|替|为)(?:孩子|宝宝|娃|小孩)"
        r"(?:冲|泡)(?:了|完)?(?:奶粉|奶)"
        r"|把(?:孩子|宝宝|娃|小孩)[^，。；;?？]{0,8}?"
        r"(?:送到|送进|送完|接回|接到|接回来|接走)"
        r"[^，。；;?？]{0,2}?(?:后|之后|以后)"
        # 「喂孩子吃饭/喝水，陪孩子吃完饭，给妈妈喂饭后」= 患者
        # 的时间状语；只有服药动词 + 药名才是家属给药
        # （第一百三十七轮 [4]）
        r"|(?:喂|陪|看|哄|带|照顾|抱)(?:着|了)?"
        r"(?:孩子|宝宝|娃|小孩|妈妈|爸爸|爸妈|父母|老人|老伴|"
        r"老婆|老公|爱人|丈夫|妻子|儿子|女儿|孙子|孙女|外孙|"
        r"儿媳|女婿|媳妇|闺女|外公|外婆|姥爷|姥姥|哥哥|姐姐|"
        r"弟弟|妹妹|婆婆|公公|岳父|岳母|嫂子|弟妹|侄子|侄女|"
        r"外甥|外甥女|老丈人|岳丈|姐夫|妹夫|对象|外孙女|"
        r"男朋友|女朋友|亲家|老爷子|老太太|"
        r"爷爷|奶奶)"
        r"(?:吃|喝)(?:了|完|饱|好)?"
        r"(?:饭|菜|奶|水|粥|水果|东西|零食)"
        r"(?:时|后|之后|以后)"
        r"|(?:喂|陪)(?:着|了)?"
        r"(?:孩子|宝宝|娃|小孩|妈妈|爸爸|爸妈|父母|老人|老伴|"
        r"老婆|老公|爱人|丈夫|妻子|儿子|女儿|孙子|孙女|外孙|"
        r"儿媳|女婿|媳妇|闺女|外公|外婆|姥爷|姥姥|哥哥|姐姐|"
        r"弟弟|妹妹|婆婆|公公|岳父|岳母|嫂子|弟妹|侄子|侄女|"
        r"外甥|外甥女|老丈人|岳丈|姐夫|妹夫|对象|外孙女|"
        r"男朋友|女朋友|亲家|老爷子|老太太|"
        r"爷爷|奶奶)"
        r"(?:吃|喝)(?:完|饱|好)(?:了)?"
        r"(?:饭|菜|奶|水|粥|水果|东西|零食)"
        r"|(?:给|为)(?:孩子|宝宝|娃|小孩|妈妈|爸爸|爸妈|父母|"
        r"老人|老伴|老婆|老公|爱人|丈夫|妻子|儿子|女儿|"
        r"孙子|孙女|外孙|儿媳|女婿|媳妇|闺女|"
        r"外公|外婆|姥爷|姥姥|哥哥|姐姐|弟弟|妹妹|婆婆|公公|"
        r"岳父|岳母|嫂子|弟妹|侄子|侄女|外甥|外甥女|老丈人|"
        r"岳丈|姐夫|妹夫|对象|外孙女|男朋友|女朋友|亲家|"
        r"老爷子|老太太|"
        r"老人|老伴)(?:喂|吃)(?:完|饱|好)(?:了)?(?:饭|菜|奶|水)"
        r"|(?:给|为)(?:孩子|宝宝|娃|小孩|妈妈|爸爸|爸妈|父母|"
        r"老人|老伴|老婆|老公|爱人|丈夫|妻子|儿子|女儿|"
        r"孙子|孙女|外孙|儿媳|女婿|媳妇|闺女|"
        r"外公|外婆|姥爷|姥姥|哥哥|姐姐|弟弟|妹妹|婆婆|公公|"
        r"岳父|岳母|嫂子|弟妹|侄子|侄女|外甥|外甥女|老丈人|"
        r"岳丈|姐夫|妹夫|对象|外孙女|男朋友|女朋友|亲家|"
        r"老爷子|老太太|"
        r"老人|老伴)"
        r"(?:喂|吃)(?:了|完|饱|好)?(?:饭|菜|奶|水)"
        r"(?:时|后|之后|以后)"
        r"|(?:陪|照顾)(?:床|护|夜)(?:时|后|之后|以后)"
        r"|(?:我|俺)?(?:爸|妈|爹|娘|爷爷|奶奶|老人|家人|家里人)?"
        r"住院[^，。；;?？]{0,3}?我?(?:陪|照顾)(?:床|护|夜)"
        r"(?:时|后|之后|以后)",
        "产后",
        clause,
    )
    if clause != original_clause and not any(
        marker in _mask_family_marker_false_friends(clause.lower())
        for marker in _FAMILY_MEDICATION_MARKERS
    ):
        if re.search(
            r"(?:给|为|喂|让|哄|帮|替)(?:他|她)"
            r"(?:吃|喝|服用|服(?!气)|用|喂)"
            r"|(?:^|[，。；;?？\s]|后|然后|接着)(?:他|她)"
            r"(?:自己)?\s*(?:吃|喝|服用|服(?!气)|用)(?:了)?",
            clause,
        ):
            # 「我喂孩子吃完饭给他吃了布洛芬」：归一化擦掉了家属
            # 称谓，但余句仍是给他人服药（第一百三十八轮 [11]）
            return False
        # 归一化后已无任何家属称谓（生完孩子→产后/给孩子喂奶→
        # 产后）：孩子词只是患者本人的产后/哺乳语境，直接按患者
        # 本人处理（第一百三十二轮 [6]）
        return True
    lowered_clause = clause.lower()
    family_first = bool(
        re.search(
            r"(?:和|跟|与|同|、)\s*我(?!"
            + _FAMILY_AFTER_I +
            r")",
            clause,
        )
        and any(cue in clause for cue in ("都", "也", "均", "皆", "一起"))
        and any(
            marker in _mask_family_marker_false_friends(lowered_clause)
            for marker in _FAMILY_MEDICATION_MARKERS
        )
    )
    parallel_subject = bool(
        re.search(
            # 第184轮 [10]：补 一样/同样/一齐/一块儿 等同义并列词
            # （我和我爸一样吃华法林）
            r"我(?:、|和|跟|与|同)[^，。；;?？]{0,12}"
            r"(?:都|也|均|皆|一起|每天|一直|正在|在|一样|同样|"
            r"一齐|一块(?:儿)?)",
            clause,
        )
        or re.search(
            r"(?:都|也|均|皆)[^，。；;?？]{0,8}我", clause
        )
        or family_first
        or re.search(
            # 第184轮 [19]：and i 后须紧跟患者本人用药/过敏谓语
            # （also/still/currently 等副词可插在中间），
            # "my father takes warfarin and I want to know..." 这类
            # 为家属发问的句子不再误判为患者本人描述
            r"\b(?:my father|my mother|my dad|my mom|my mum|"
            r"my husband|my wife|my son|my daughter|my brother|"
            r"my sister|my grandfather|my grandmother|my grandma|"
            r"my grandpa|my parents|my family)\b[^,.;!?]{0,40}"
            r"\band\s+i\s+"
            # 第184轮复核 [6]：收窄谓词，排除 need to know / was
            # wondering 等家属发问框架；补 be+进行时（are taking）
            r"(?:(?:also|still|currently|now|too|really|myself|both)\s+){0,2}"
            r"(?:(?:take|took|taking|use|used|using)\b|"
            r"(?:have\s+been|has\s+been)\s+(?:taking|using|on)\b|"
            r"(?:am|'m|are|is|was|were)\s+"
            # 第184轮复核三 [1]：be 动词后同样允许 both
            r"(?:(?:also|still|currently|now|too|both)\s+){0,2}"
            r"(?:taking|on|using|allergic|to\s+take)\b)",
            lowered_clause,
        )
        or re.search(
            # 第184轮 [10]：家属同药并列续用 and so do I / and so am I /
            # and me too / and I do too / and same here
            r"\b(?:my father|my mother|my dad|my mom|my mum|"
            r"my husband|my wife|my son|my daughter|my brother|"
            r"my sister|my grandfather|my grandmother|my grandma|"
            r"my grandpa|my parents|my family)\b[^,.;!?]{0,40}"
            r"\band\s+(?:so\s+(?:do|am|did|have)\s+i\b|"
            r"i\s+(?:do|am)\s+too\b|me\s+too\b|same\s+here\b)",
            lowered_clause,
        )
        or re.search(
            # 第184轮复核 [6]：省略谓语的并列续用（and I too / and I
            # also / and I as well，含逗号分句截断后停在 and I）
            r"\b(?:my father|my mother|my dad|my mom|my mum|"
            r"my husband|my wife|my son|my daughter|my brother|"
            r"my sister|my grandfather|my grandmother|my grandma|"
            r"my grandpa|my parents|my family)\b[^,.;!?]{0,40}"
            r"\band\s+i(?:\s*$|\s+(?:too|also|as\s+well)\b)",
            lowered_clause,
        )
    )
    if parallel_subject:
        return True
    allergy = re.search(
        r"我(?:自己|本人)?[^，。；;?？]{0,12}(?:对)?"
        r"[^，。；;?？]{0,8}过敏",
        clause,
    )
    if allergy:
        segment = allergy.group(0)
        # 「我想问一下我爸爸…过敏」是提问框架：中间的家属用药/过敏
        # 不属于患者本人
        questioning = any(
            word in segment for word in ("问", "想", "咨询", "了解")
        )
        # 「我爸爸/我妈…过敏」里的「我」是家属定语，不是患者本人；
        # 并列主语（我和我爸都对…过敏）已在上面的分支保留
        family_subject = re.match(
            r"我(?:自己|本人)?" + _FAMILY_AFTER_I,
            segment,
        )
        if not questioning and not family_subject:
            return True
    for match in re.finditer(
        r"我(?:和|跟|与|也|都|每天|一直|最近|现在|正在|在|还在|要|得|"
        r"需要)?[^，。；;?？]{0,8}?(?:吃|服用|(?<!舒)服(?!气)|用|"
        r"停用|停药|停了)",
        clause,
    ):
        span = clause[match.start():match.end()]
        between = clause[match.start() + 1:match.end()]
        tail = clause[match.end():match.end() + 10]
        if any(word in between for word in ("问", "想", "咨询", "了解")):
            continue
        if re.search(r"(?:吗|么|呢|？|\?)", tail):
            continue
        family_inside = any(
            marker in _mask_family_marker_false_friends(between)
            or marker in _mask_family_marker_false_friends(span)
            for marker in _FAMILY_MEDICATION_MARKERS
        )
        # 并列主语必须包含独立的患者「我」：我爸和我妈都吃华法林
        # 不能因为「和…都」被当成患者本人用药
        if family_inside and not parallel_subject:
            continue
        return True
    late_self = re.search(
        r"(?:后|之后|然后|随后|接着|时|的时候)\s*"
        r"(?:自己|我)\s*"
        r"(?:吃|服用|(?<!舒)服(?!气)|喝|用)",
        clause,
    )
    if late_self is not None:
        # 「哄孩子吃了药后自己吃了布洛芬」：家属给药后患者本人
        # 服药，分句不能整体按家属丢弃（第一百三十四轮 [5][6]）
        return True
    english = re.sub(
        r"\b(?:can|should|may|could|would|do|does|did|shall|will)\s+i\b",
        "",
        clause.lower(),
    )
    # 第186轮 [22]：I'm/I've worried|concerned 只有在谈论家属（he/she/
    # my father…）时才是家属发问框架；谈论自己用药（my warfarin dose）
    # 是患者本人语境，不能被负向前瞻整句丢弃
    # 第187轮 [3]：补全 I am/I was/I have been 形态；家属判定只看
    # worried/concerned 的 about 宾语本身（遇 and/because 等从句连接词
    # 即止），后续并列/原因从句里的 my father 不影响患者本人用药
    worry_frame = re.search(
        r"(?:^|[\s,;])i\s*(?:'(?:m|ve)\b|"
        r"(?:am|was|have\s+been|had\s+been)\b)"
        r"(?:\s+(?:also|still|just|really|currently|now|been))*\s+"
        r"(?:worried|concerned)\b([^.;!?]*)",
        english,
    )
    if worry_frame is not None:
        worry_tail = worry_frame.group(1)
        # 第188轮 [18]：只在有明确 about 宾语时把家属判定限制在 about
        # 短语本身；没有 about 时（I'm worried because my father takes
        # warfarin / and my mother takes warfarin）家属词就在原因/并列
        # 从句里，必须按整段 worried 后文本判断
        # 第188轮复核 [6]：但主句本身已提到患者本人用药（my warfarin /
        # my dose 等）时，原因从句里的家属词不能把患者分句整句丢弃
        # 第189轮 [7]：家属原因后并列出现的患者本人用药（because my
        # father … and my warfarin dose …）也属于患者分句：按连接词
        # 切段后只要任一段明确指患者本人用药就保留患者分句
        patient_own_re = re.compile(
            # 第190轮 [17]：my 后接药名/剂量等患者本人用药；排除家属、
            # 医生/朋友/邻居与血压/化验结果等非用药宾语
            # 第190轮复核 [2][4]：不能用少数药名白名单，否则
            # my methotrexate/lithium/sertraline/omeprazole/digoxin
            # 等既有规则药名会被误当家属叙述丢弃
            r"\bmy\s+(?!father|mother|mom|mum|dad|daddy|husband|wife|"
            r"son|daughter|grandma|grandpa|grandmother|grandfather|"
            r"parents|brother|sister|child|kid|baby|family|"
            r"doctors?|gp|physicians?|nurses?|pharmacists?|friends?|"
            r"neighbou?rs?|colleagues?|coworkers?|boss|teacher|"
            # 第191轮 [6]：非用药名词后紧跟 medication/medicine/pills
            # 等用药名词时是患者本人的用药短语（my blood pressure
            # medication / my pain medication / my sleep medication），
            # 不能被负向前瞻整句排除
            r"blood\s+pressure(?!\s+(?:medications?|medicines?|pills?|"
            r"tabs?|tablets?|drugs?|meds?|rx\b))|"
            r"test\s+results?|lab\s+results?|results?|"
            r"labs?|tests?|symptoms?|conditions?|disease|illness|diet|"
            r"sleep(?!\s+(?:medications?|medicines?|pills?|aids?|"
            r"tablets?|drugs?|meds?))|"
            r"pain(?!\s*(?:killers?|medications?|medicines?|pills?|"
            r"relievers?|relief|meds?|tablets?))|"
            r"headache(?!\s+(?:medications?|medicines?|pills?|"
            r"tablets?))|"
            r"sugars?(?!\s+(?:medications?|medicines?|pills?|"
            r"tablets?))|"
            r"cholesterol(?!\s+(?:medications?|medicines?|pills?|"
            r"tablets?)))\b"
            r"[a-z]+\b"
            r"|\bi\s+(?:also\s+|still\s+)?(?:take|am\s+taking|"
            r"am\s+on|have\s+been\s+taking|use|used)\b"
        )
        family_word_re = re.compile(
            r"\b(?:he|she|him|her|his|hers|they|them|their|"
            r"father|mother|mom|mum|dad|husband|wife|son|daughter|"
            r"grandma|grandpa|grandmother|grandfather|parents|"
            r"brother|sister|child|kid|baby)\b|'s\b"
        )
        segments = re.split(
            r"\b(?:and|but|because|since|so|though|although|while|"
            r"whereas|if|when)\b|[.;!?,]",
            worry_tail,
        )
        if any(patient_own_re.search(segment) for segment in segments):
            return True
        about = re.search(r"\babout\b(.*)", worry_tail)
        if about is not None:
            about_segments = re.split(
                r"\b(?:and|but|because|since|so|though|although|while|"
                r"whereas|if|when)\b|[.;!?]",
                about.group(1),
            )
            scope = about_segments[0] if about_segments else ""
            if not family_word_re.search(scope):
                return True
        else:
            if not family_word_re.search(worry_tail):
                return True
    if re.search(
        r"(?:(?:^|[\s,;])i\s*'?(?:m|ve)\b"
        # 第183轮 [8]：允许 i 与动词间的 also/still/currently 等副词
        # （My father takes warfarin and I also take warfarin）
        r"|(?:^|[\s,;])i\s+(?:(?:also|still|currently|now|always|too|"
        r"usually|regularly|sometimes|myself)\s+)*"
        r"(?:am|have|had|was|were|on|take|took|use|using|taking)\b)"
        # 第184轮复核 [6]：排除 I was wondering / I have a question
        # 等为家属发问的框架；第185轮 [8]：负向前瞻必须作用于两个分支
        # （I'm wondering/I'm asking/I've been wondering 同样排除）
        r"(?!\s+(?:(?:also|still|just|really|currently|now|been)\s+)*"
        r"(?:to\s+know|wondering|worried|concerned|asking|"
        r"curious|a\s+question))",
        english,
    ):
        return True
    return False


def _child_patient_context(context: Any) -> bool:
    """患儿档案（或未填年龄）下「我儿子/我女儿」就是患者本人。"""
    try:
        from core.triage import _context_child_patient

        return bool(_context_child_patient(context))
    except Exception:
        return True


#: 「姨妈没来/未至」后的亲戚义宾语：与 triage 同口径，亲戚义不
#: 归一为月经（第一百七十八轮 [2][20]）
_MENSTRUAL_RELATIVE_TAIL = (
    r"复查|复诊|上班|上学|上课|考试|加班|出差|"
    r"回来|回家|回去|公司|学校|单位|医院|开会|"
    r"电话|手机|短信|消息|微信|视频|吃饭|早饭|午饭|"
    r"晚饭|吃酒|吃席|家里|家吃饭|串门|过来|看我|接我|"
    r"送我|聚会|过节|旅游|出门|我家|我们家|我这儿|"
    r"来玩|打牌|逛街|做客|参加|玩"
)


def _patient_medication_text(text: str, context: Any = None) -> str:
    """去掉家属本人的用药/停药/过敏分句，只保留患者本人描述。

    「我每天吃华法林，我爸以前也吃华法林，已经停药两年了，我能吃
    布洛芬吗」：家属分句与其后的停药分句不能让患者的华法林被判为
    已停用；「我爸让我吃华法林」「我妈建议我吃华法林」保留患者自己
    的用药；「我和我爸都吃华法林」与患儿档案下的「我儿子在吃」同样
    算患者本人。
    """
    # 「大姨妈期间/姨妈推迟/来姨妈了/姨妈期」里的「妈」是月经线索
    # 而不是家属称谓：复用 triage 同一归一化函数，避免两处口径漂移
    # （第一百七十三至一百七十八轮、第一百七十九轮 [1] 及复核 [1][3]）
    from core.triage import _normalize_menstrual_nicknames

    source_text = _normalize_menstrual_nicknames(text)
    # ASCII 句点同样是分句边界（小数除外）：英文家属分句只丢
    # 自身一句，不能吞掉后面的患者提问（第一百三十三轮 [4]）
    # 第185轮 [6]：保留下来的分句按原分隔符拼接（不再统一改写成
    # 逗号），句号后的另一句不能被跨句桥接到停药动词
    pieces = re.split(
        r"([，,。；;！!？?\n]|(?<!\d)\.|\.(?!\d))", source_text
    )
    clauses = pieces[0::2]
    seps = pieces[1::2]
    child_patient = _child_patient_context(context)
    kept: List[str] = []
    pending_sep = ""
    drop_next = False

    def _sep_after(idx: int) -> str:
        return seps[idx] if idx < len(seps) else ""

    def _merge_sep(first: str, second: str) -> str:
        # 第185轮复核 [7]：丢弃中间分句时保留强句界（句号/分号/问号），
        # 不能只沿用前一个保留分句后的逗号
        strong = ("。", "；", ";", "！", "!", "？", "?", "\n", ".")
        if first in strong:
            return first
        if second in strong:
            return second
        return first or second or "，"

    def _keep(text: str, idx: int) -> None:
        nonlocal pending_sep
        if kept:
            kept.append(pending_sep or "，")
        kept.append(text)
        pending_sep = _sep_after(idx)

    def _drop(idx: int) -> None:
        nonlocal pending_sep
        pending_sep = _merge_sep(pending_sep, _sep_after(idx))

    for index, clause in enumerate(clauses):
        current = clause.strip()
        if not current:
            _drop(index)
            continue
        if drop_next and _FAMILY_STOP_FOLLOW_RE.match(current):
            drop_next = False
            _drop(index)
            continue
        drop_next = False
        lowered = current.lower()
        if any(
            marker in _mask_family_marker_false_friends(lowered)
            for marker in _FAMILY_MEDICATION_MARKERS
        ):
            receiver = (
                _search_child_patient_receiver(current)
                if child_patient else None
            )
            if (
                child_patient
                and receiver is not None
                and any(
                    marker in current for marker in _CHILD_SELF_MARKERS
                )
            ):
                # 只保留受益动作之后的文本：受益动作之前的家属
                # 自身用药不能计入患儿（第一百七十七轮 [5]、
                # 复核 [11]）
                _keep(current[receiver.start():], index)
                continue
            if (
                child_patient
                and not _CHILD_RELATIVE_RE.search(current)
                and any(
                    marker in current for marker in _CHILD_SELF_MARKERS
                )
            ):
                # 患儿档案：孩子就是患者本人，不能当家属过滤
                _keep(current, index)
                continue
            if _patient_self_mentioned(current):
                # 并列主语（我和我爸都吃华法林）：患者本人的用药与
                # 过敏描述仍在分句里，保守保留整句
                _keep(current, index)
                continue
            narration = _FAMILY_RELAY_RE.search(current)
            if narration is not None:
                captured = next(
                    (
                        group for group in narration.groups()
                        if group and group.strip()
                    ),
                    "",
                ).strip()
                captured_head = re.sub(
                    r"^(?:我|俺|你|他|她)?(?:们)?(?:家)?的?",
                    "",
                    captured,
                )
                if captured and not any(
                    captured.startswith(marker)
                    or captured_head.startswith(marker)
                    for marker in _FAMILY_MARKER_TAIL
                ) and not captured.lower().startswith("my "):
                    # 「给我家宝宝」的捕获段是家属，不是患者本人
                    # （第一百三十六轮 [13]）
                    _keep(captured, index)
                    continue
            if _patient_continuation_follows(clauses, index, current):
                # 「我爸吃华法林，我也在吃」：后一分句是患者本人的
                # 同一药物/过敏原续用，不能把家属分句整句丢弃
                _keep(current, index)
                continue
            drop_next = True
            _drop(index)
            continue
        _keep(current, index)
    return "".join(kept)


def check_medication_safety(
    question: str,
    context: Any = None,
) -> Dict[str, Any]:
    """根据主诉、用药和过敏史生成用药安全提示。

    Returns:
        {
            "level": "warning" | "info" | "none",
            "alerts": [{"severity", "title", "detail"}, ...]
        }
    """
    question = normalize_brand_drug_names(_flatten(question).lower())
    question = _patient_medication_text(question, context)
    context = context if isinstance(context, dict) else {}
    medications = normalize_brand_drug_names(
        medication_context_text(context).lower()
    )
    allergies = normalize_brand_drug_names(
        _allergy_text(context, question)
    )

    # 药物相互作用的判断只使用主诉与当前用药，避免把过敏史里的药名当成正在服用。
    # 「；」分隔主诉与用药上下文：空格拼接会让「没吃X」的否定前缀
    # 跨越空格把上下文药名当成同一否定覆盖（第一百一十三轮 [1]）；
    # 上下文里的过敏陈述同样剔除，聊天预检与报告通道同口径
    # （第一百一十三轮 [13]）
    drug_text = "；".join(
        part for part in (
            _strip_allergy_statements(question),
            _strip_allergy_statements(medications),
        ) if part
    )

    alerts: List[Dict[str, str]] = []

    # 过敏史优先保留：即使同时命中多种相互作用，也不应被 MAX_ALERTS 截掉
    for group_label, allergy_terms, drug_groups in ALLERGY_RULES:
        if not any(_term_matches(allergies, term) for term in allergy_terms):
            continue
        for group in drug_groups:
            drugs = _find_drugs(drug_text, group)
            if not drugs:
                continue
            alerts.append({
                "severity": "warning",
                "title": f"{group_label}过敏史与{'、'.join(drugs)}",
                "detail": (
                    f"记录到「{group_label}」过敏史，本次描述或用药中出现"
                    f"「{'、'.join(drugs)}」。相关药物可能存在交叉过敏，"
                    "请勿自行服用，先让医生或药师确认。"
                ),
            })
            break

    for title, group_a, group_b, detail in INTERACTION_RULES:
        drugs_a = _find_drugs(drug_text, group_a)
        drugs_b = _find_drugs(drug_text, group_b)
        if not drugs_a or not drugs_b:
            continue
        pair = "、".join(dict.fromkeys([*drugs_a, *drugs_b]))
        alerts.append({
            "severity": "warning",
            "title": title,
            "detail": f"检测到同时涉及：{pair}。{detail}",
        })

    for title, group, detail, severity in DUPLICATE_GROUPS:
        drugs = _find_drugs(drug_text, group)
        if len(drugs) < 2:
            continue
        alerts.append({
            "severity": severity,
            "title": title,
            "detail": f"检测到：{'、'.join(drugs)}。{detail}",
        })

    if _find_drugs(drug_text, "cephalosporins") and _has_alcohol_use(
        drug_text
    ):
        alerts.append({
            "severity": "info",
            "title": "头孢类与酒精",
            "detail": "部分头孢类药物与酒精同用可能出现双硫仑样反应。用药期间及停药后数天内建议避免饮酒，具体请咨询医生或药师。",
        })

    if _find_drugs(drug_text, "acetaminophen") and _has_alcohol_use(
        drug_text
    ):
        alerts.append({
            "severity": "warning",
            "title": "对乙酰氨基酚与酒精",
            "detail": "酒精会增加对乙酰氨基酚的肝毒性风险。服药期间避免饮酒，也不要与其他含对乙酰氨基酚的复方感冒药重复使用。",
        })

    alerts = _dedupe(alerts)
    level = "none"
    if any(alert["severity"] == "warning" for alert in alerts):
        level = "warning"
    elif alerts:
        level = "info"

    return {"level": level, "alerts": alerts}
