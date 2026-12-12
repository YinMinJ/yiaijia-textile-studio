# -*- coding: utf-8 -*-
"""文案合规：极限词 / 功能宣称词 检测与自动净化

口径（唯品会审核 + 广告法第九条）：
1. 极限词（绝对化用语）：最好、第一、顶级、唯一、100%、永久、国家级……
   这类词没有证据就没法证明，属于绝对化用语，一律不写。
2. 功能/认证类宣称：A类、抑菌、抗菌、除螨、负离子、零甲醛、助眠、恒温……
   这些需要检测报告 + 平台资质报备，商品文案里不出现，避免下架/罚款。

用法：
    from engine import compliance
    clean_text, hits = compliance.sanitize("A类抗菌羽丝绒枕")
    # -> ("羽丝绒枕", [{word:"A类", level:"block", label:"安全类别宣称"}, ...])

    prod2, hits = compliance.sanitize_product(product_dict)   # 整个商品
    report = compliance.audit(products)                       # 全库体检
"""
import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from . import word_rules

# --------------------------------------------------------------------------
# 成分百分比白名单：「100%棉」「100%聚酯纤维」是成分标注，合法，不能当极限词删
# --------------------------------------------------------------------------
_INGREDIENTS = (
    "聚酯纤维", "大豆纤维", "竹纤维", "纤维素纤维", "再生纤维素纤维", "牛奶纤维",
    "棉", "纯棉", "全棉", "涤纶", "莱赛尔", "天丝", "莫代尔", "粘纤", "粘胶",
    "蚕丝", "真丝", "羊毛", "羊绒", "亚麻", "苎麻", "锦纶", "氨纶", "乳胶",
    "记忆棉", "羽绒", "桑蚕丝", "柞蚕丝", "鸭绒", "鹅绒", "白鹅绒", "白鸭绒",
    "匹马棉", "长绒棉", "埃及棉", "新疆棉", "马海毛", "羊驼绒", "澳毛",
)
_PROTECT = re.compile(r"\d{2,3}\s*%\s*(?:" + "|".join(_INGREDIENTS) + r")")

# --------------------------------------------------------------------------
# 规则：(正则, 替换成, 级别, 说明)
#   block = 功能/认证宣称（必须消失）
#   warn  = 极限词/绝对化用语（删掉或换成安全说法）
# 顺序有意义：长词、带数字的写在前面，兜底的写在最后。
# --------------------------------------------------------------------------
RULES = [
    # ---------------- 功能 / 认证类宣称 ----------------
    (r"(?:抑菌|抗菌|杀菌|灭菌|除菌|消毒|除螨|防螨|抗螨|驱螨)(?:率|效果|性能|功能)?"
     r"\s*[:：是为]?\s*\d{1,3}(?:\.\d+)?\s*%", "", "block", "抗菌除螨率宣称"),
    (r"[A-Ca-cＡ-Ｃ]\s*类(?:标准|产品|面料|床品|婴幼儿)?", "", "block", "安全类别宣称（A/B/C 类）"),
    (r"(?:抑菌|抗菌|杀菌|灭菌|除菌|消毒)(?:率|功能|面料|处理|技术|剂|因子|工艺)?",
     "", "block", "抗菌类宣称"),
    (r"(?:除|防|抗|驱|杀|抑|灭)?螨(?:虫|率|效果)?", "", "block", "除螨类宣称"),
    (r"防霉|抗霉|防蛀|防虫|驱蚊|防蚊|杀虫|防虫蛀", "", "block", "防虫防霉宣称"),
    (r"抗过敏|防过敏|低敏|防敏|抗敏|无敏", "", "block", "抗敏宣称"),
    (r"抗病毒|防病毒|抑病毒|抗细菌|抗真菌|杀毒", "", "block", "抗病毒宣称"),
    (r"消炎|止痒|止痛|镇痛|治疗|疗效|药效|药用|药理|药物|医用|中草药|理疗|磁疗|针灸|艾灸",
     "", "block", "医疗功效宣称"),
    (r"负离子|远红外|防辐射|抗辐射|抗紫外线|防紫外线|抗UV|抗uv|抗蓝光",
     "", "block", "功能性宣称"),
    (r"零甲醛|无甲醛|除甲醛|去甲醛|无荧光剂|零荧光|无荧光|无致癌物?|无致癌|零添加",
     "", "block", "化学物质宣称"),
    (r"阻燃|防火|耐火|难燃|阻燃级", "", "block", "阻燃宣称"),
    (r"母婴级|婴儿级|婴幼儿级|母婴专用|母婴可用|母婴适用|宝宝专用|婴幼专用|婴童专用|"
     r"可啃咬|食品级|医用级|医院同款|医护级|医护|无菌", "", "block", "等级/资质宣称"),
    (r"酒店级|专柜级|大牌级", "酒店", "block", "等级宣称"),
    (r"自发热|发热纤维|蓄热|吸湿发热|保暖发热|自暖", "", "block", "发热宣称"),
    (r"恒温|调温|控温|智能调温", "舒适", "block", "温控宣称"),
    (r"助眠|催眠|安神|改善睡眠|深度睡眠|促进睡眠|提高睡眠质量|护颈椎|缓解颈椎|"
     r"矫正|促进血液循环|缓解疲劳|消除疲劳|舒缓疲劳|消除酸痛|缓解酸痛",
     "", "block", "保健功效宣称"),
    (r"免烫|防皱|抗皱|防缩|防静电|抗静电", "", "block", "物理功能宣称"),
    (r"吸湿排汗|吸汗速干|速干|单向导湿", "透气", "block", "吸湿排汗宣称"),
    (r"排汗|导湿|吸湿", "", "block", "吸湿排汗宣称"),
    (r"婴幼儿(?:可用|适用|专用|级|床品|家纺)?|宝宝(?:可用|适用|专用)", "", "block", "人群宣称"),
    (r"绿色环保|环保|低碳|可降解", "", "block", "环保宣称"),
    (r"原单|外贸原单|尾单|外贸尾单|跟单|工厂原单", "", "block", "货源宣称"),
    (r"抗菌防螨|抗菌防霉|抑菌除螨", "", "block", "抗菌除螨宣称"),
    (r"羊绒蛋白", "", "block", "成分概念宣称"),

    # ---------------- 极限词 / 绝对化用语 ----------------
    (r"NO\.?\s*1|No\.?\s*1|no\.?\s*1|TOP\s*1|Top\s*1|排名第一|销量第一|全网第一|全国第一|"
     r"行业第一|第一品牌|销量冠军", "", "warn", "绝对化用语"),
    (r"第一", "", "warn", "绝对化用语"),
    (r"最好用|最实用|最划算|最值得", "好用", "warn", "极限词"),
    (r"最好|最佳|最优|最强|最棒|最优质|最专业", "优选", "warn", "极限词"),
    (r"最舒适|最柔软|最亲肤|最透气|最保暖|最耐用", "舒适", "warn", "极限词"),
    (r"最高|最大|最低|最多|最新|最美|最强|最", "", "warn", "极限词"),
    (r"顶级|顶尖|极品|极致|极佳|绝佳|至尊|无与伦比|完美无瑕|完美", "优质", "warn", "极限词"),
    (r"唯一|独家|独创|首创|首家|首个|率先|首推|仅此一款", "", "warn", "绝对化用语"),
    (r"首选", "优选", "warn", "绝对化用语"),
    (r"国家级|世界级|国际级|全球领先|世界领先|行业领先|领先品牌|领导品牌|全球首发|"
     r"国际品质|国际认证|权威认证|权威机构", "", "warn", "绝对化用语"),
    (r"冠军|王牌|王者|霸榜|封神", "", "warn", "绝对化用语"),
    (r"万能|百毒不侵", "通用", "warn", "极限词"),
    (r"绝对安全|绝对|完全无害|百分百|包治", "", "warn", "绝对化用语"),
    (r"(?:永不|绝不)(褪色|掉色|变形|塌陷|起球|脱落|缩水)", r"不易\1", "warn", "绝对化用语"),
    (r"永久|终身|终生", "", "warn", "绝对化用语"),
    (r"彻底|根治|完全(?:去除|消除|杜绝|杀灭)", "", "warn", "绝对化用语"),
    (r"纯天然|全天然|百分百天然", "天然", "warn", "极限词"),
    (r"国家免检|免检|特供|专供|军供", "", "warn", "绝对化用语"),
    (r"国际大牌|大牌|名牌|世界名牌", "", "warn", "绝对化用语"),
    (r"史无前例|前所未有|独一无二|绝版|仅此|空前", "", "warn", "绝对化用语"),
    (r"秒杀|疯抢|抢爆|售罄|断货王|限时抢|最后一天", "", "warn", "促销极限词"),
    (r"100\s*%", "", "warn", "绝对化用语"),
]

_COMPILED = [(re.compile(p, re.I), rep, lvl, label) for p, rep, lvl, label in RULES]

_EXAMPLES = {
    'f32ccc6d815b': '抑菌率99%、抗菌率99.9%、杀菌99%、灭菌99%、除菌99%、消毒99%、除螨率98%、防螨99%、抗螨98%、驱螨99%',
    'c734ce9889cf': 'A类、B类、C类、A类标准、A类产品、A类面料、A类床品、A类婴幼儿、B类面料、C类产品、Ａ类、Ｂ类、Ｃ类',
    '2743d3955c17': '抑菌、抗菌、杀菌、灭菌、除菌、消毒、抑菌率、抗菌率、抗菌功能、抗菌面料、抗菌处理、抗菌技术、抗菌剂、抑菌因子、抗菌工艺',
    '01177edaa654': '除螨、防螨、抗螨、驱螨、杀螨、抑螨、灭螨、螨、螨虫、除螨虫、防螨虫、除螨率、防螨率、除螨效果',
    'cd8d224278af': '防霉、抗霉、防蛀、防虫、驱蚊、防蚊、杀虫、防虫蛀',
    '86fbc1f7f706': '抗过敏、防过敏、低敏、防敏、抗敏、无敏',
    'e7fdc322f4e8': '抗病毒、防病毒、抑病毒、抗细菌、抗真菌、杀毒',
    'adc7eb42cfb2': '消炎、止痒、止痛、镇痛、治疗、疗效、药效、药用、药理、药物、医用、中草药、理疗、磁疗、针灸、艾灸',
    '4e908ffcd285': '负离子、远红外、防辐射、抗辐射、抗紫外线、防紫外线、抗UV、抗uv、抗蓝光',
    'fd43a23cd893': '零甲醛、无甲醛、除甲醛、去甲醛、无荧光剂、零荧光、无荧光、无致癌物、无致癌、零添加',
    '6fdcef019374': '阻燃、防火、耐火、难燃、阻燃级',
    '59a95b912209': '母婴级、婴儿级、婴幼儿级、母婴专用、母婴可用、母婴适用、婴幼专用、婴童专用、可啃咬、食品级、医用级、医院同款、医护级、医护、无菌',
    '26f97ab5eeec': '酒店级、专柜级、大牌级',
    '9b9810b5967d': '自发热、发热纤维、蓄热、吸湿发热、保暖发热、自暖',
    'fccaf1add2e9': '恒温、调温、控温、智能调温',
    'e8eace714988': '助眠、催眠、安神、改善睡眠、深度睡眠、促进睡眠、提高睡眠质量、护颈椎、缓解颈椎、矫正、促进血液循环、缓解疲劳、消除疲劳、缓解酸痛',
    '73b2e0d944b5': '免烫、防皱、抗皱、防缩、防静电、抗静电',
    '0f3eb408b411': '吸湿排汗、吸汗速干、速干、单向导湿',
    'ec4ecdb9f228': '排汗、导湿、吸湿',
    '7e7b9634a0fd': '婴幼儿、婴幼儿可用、婴幼儿适用、婴幼儿专用、婴幼儿级、婴幼儿床品、婴幼儿家纺、宝宝可用、宝宝适用、宝宝专用',
    '86363056168d': '绿色环保、环保、低碳、可降解',
    'ccf13ebe7abf': '原单、外贸原单、尾单、外贸尾单、跟单、工厂原单',
    'b97437b01eff': '抗菌防螨、抗菌防霉、抑菌除螨',
    '7577e74898e8': '羊绒蛋白',
    'a042f7d71235': 'NO.1、NO1、No. 1、TOP1、Top 1、排名第一、销量第一、全网第一、全国第一、行业第一、第一品牌、销量冠军',
    '437683aa8333': '第一',
    'a5808b10deb2': '最好用、最实用、最划算、最值得',
    'd28d80705fe9': '最好、最佳、最优、最强、最棒、最优质、最专业',
    'ea08263d40b8': '最舒适、最柔软、最亲肤、最透气、最保暖、最耐用',
    'eefe5c7924af': '最高、最大、最低、最多、最新、最美、最强、最',
    '7c2f44ef8a41': '顶级、顶尖、极品、极致、极佳、绝佳、至尊、无与伦比、完美无瑕、完美',
    '71662ea456e7': '唯一、独家、独创、首创、首家、首个、率先、首推、仅此一款',
    '2b11c99bfed1': '首选',
    '5053e4d28e1f': '国家级、世界级、国际级、全球领先、世界领先、行业领先、领先品牌、领导品牌、全球首发、国际品质、国际认证、权威认证、权威机构',
    'e372998a552c': '冠军、王牌、王者、霸榜、封神',
    'ca2b6ed6bfdb': '万能、百毒不侵',
    'da8f5786cfaf': '绝对安全、绝对、完全无害、百分百、包治',
    'a7d89f340a59': '永不褪色、永不掉色、永不变形、永不塌陷、永不起球、永不脱落、永不缩水、绝不褪色、绝不掉色、绝不变形、绝不塌陷、绝不起球、绝不缩水',
    'e730f3bb5ed9': '永久、终身、终生',
    'd106ab8e6bde': '彻底、根治、完全去除、完全消除、完全杜绝、完全杀灭',
    'd1c3aa90cd26': '纯天然、全天然、百分百天然',
    '1da6faf6c0b9': '国家免检、免检、特供、专供、军供',
    '5afc5cdf76d6': '国际大牌、大牌、名牌、世界名牌',
    'e25296916741': '史无前例、前所未有、独一无二、绝版、仅此、空前',
    '1e365d9fd8a7': '秒杀、疯抢、抢爆、售罄、断货王、限时抢、最后一天',
    'e7a751470d91': '100%、100 %',
}

# ID 取自匹配表达式，调整顺序和说明不会让停用状态错位。
_IDS = tuple(hashlib.sha256(p.encode()).hexdigest()[:12] for p, *_ in RULES)


def rules_view(config=None):
    config = word_rules.load() if config is None else config
    builtin = [dict(id=i, label=label, level=level, example=_EXAMPLES.get(i, label),
                    replacement=("不易…" if "\\" in rep else rep),
                    enabled=i not in config["disabled"])
               for i, (_, rep, level, label) in zip(_IDS, RULES)]
    active = sum(row["enabled"] for row in config["custom"])
    review_count = sum(1 for r in config["custom"] if r["enabled"] and r.get("review_only"))
    return dict(**config, builtin=builtin, custom_count=active, review_count=review_count,
                total_rules=active + sum(r["enabled"] for r in builtin))


@lru_cache(maxsize=8)
def _literal_matcher(custom):
    # 普通文本按长度降序编译为单个匹配器，替换结果不按正则表达式解释。
    if not custom:
        return None, {}
    words = sorted(custom, key=lambda pair: -len(pair[0]))
    pattern = "|".join(re.escape(word) for word, _ in words)
    return re.compile(pattern, re.I | re.ASCII), {word.lower(): rep for word, rep in words}


def _active(config):
    builtin = [r for i, r in zip(_IDS, _COMPILED) if i not in config["disabled"]]
    auto, review = [], []
    for row in config["custom"]:
        if row["enabled"]:
            if row.get("review_only"):
                review.append((row["word"], row.get("note", "")))
            else:
                auto.append((row["word"], row["replacement"]))
    return (*_literal_matcher(tuple(auto)), builtin, *_literal_matcher(tuple(review)))


_snapshot = ContextVar("word_rules_snapshot", default=None)


@contextmanager
def rule_snapshot():
    """一次查图、商品处理或全库操作使用同一版本，后续任务再读取更新。"""
    if _snapshot.get() is not None:
        yield
        return
    token = _snapshot.set(_active(word_rules.load()))
    try:
        yield
    finally:
        _snapshot.reset(token)


def update_rules(data):
    config = word_rules.normalize(data, _IDS)
    active = _active(config)
    for row in config["custom"]:
        if row["enabled"] and row["replacement"]:
            _, hits = _pass(row["replacement"], active)
            if hits:
                raise ValueError(f'「{row["word"]}」的替换内容仍含违禁词「{hits[0]["word"]}」，请换个说法')
    word_rules.save(config, data["revision"])
    return rules_view(config)


# 需要净化文案的字段（类目、编码类字段不碰）
TEXT_FIELDS = ("name", "subtitle", "core_desc", "main_title", "main_sub",
               "features", "keywords", "wash", "fabric", "craft",
               "brand_slogan", "after_sale", "accessory", "note")
LIST_FIELDS = ("tags", "points")


def _tidy(s):
    """删词之后收拾标点：去掉空括号、连续标点、行首标点、多余空格。"""
    if not s:
        return s
    s = re.sub(r"[（(]\s*[)）]", "", s)
    s = re.sub(r"[【\[]\s*[】\]]", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\s+([，。、；：,.;:！!？?])", r"\1", s)
    s = re.sub(r"([，、；,;！!])(?:\s*[，、；,;！!·]+)+", r"\1", s)
    s = re.sub(r"·(?:\s*·)+", "·", s)
    s = re.sub(r"^[，。、；：·,.;:\s]+", "", s, flags=re.M)
    s = re.sub(r"[，、；·,;:\s]+$", "", s, flags=re.M)
    # 删词后可能出现「透气 透气」这类重复词，压掉相邻重复
    s = re.sub(r"([\u4e00-\u9fa5]{2,4})([，、\s·]+)\1", r"\1", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def sanitize(text):
    """净化一段文案，返回 (净化后的文本, 命中列表)。"""
    if not isinstance(text, str) or not text.strip():
        return text, []
    return _sanitize(text, _snapshot.get() or _active(word_rules.load()))


def _pass(text, active):
    custom, replacements, builtin = active[:3]
    # 1) 先把「100%棉」这类成分标注保护起来
    keep = {}

    def _stash(m):
        key = "\x00%d\x00" % len(keep)
        keep[key] = m.group()
        return key

    s = _PROTECT.sub(_stash, text)
    hits = []

    def _custom(m):
        hits.append({"word": m.group(), "level": "block", "label": "自定义违禁词"})
        return replacements[m.group().lower()]

    def _replace_custom(value):
        # 不让数字类自定义词改写受保护的成分占位符。
        pieces = re.split(r"(\x00\d+\x00)", value)
        for j in range(0, len(pieces), 2):
            pieces[j] = custom.sub(_custom, pieces[j])
        return "".join(pieces)

    if custom:
        s = _PROTECT.sub(_stash, _replace_custom(s))
    for rx, rep, lvl, label in builtin:
        if not rx.search(s):
            continue

        def _sub(m, rep=rep, lvl=lvl, label=label):
            hits.append({"word": m.group().strip(), "level": lvl, "label": label})
            return m.expand(rep) if "\\" in rep else rep

        s = rx.sub(_sub, s)
    # 2) 还原成分标注
    for k, v in keep.items():
        s = s.replace(k, v)
    return _tidy(s), hits


def _sanitize(text, active):
    s, hits = _pass(text, active)
    # 替换或删词可能把相邻文字拼成另一个违禁词。有限次复查，避免循环扩写。
    if active[0] and hits:
        seen_text = {text}
        for _ in range(5):
            if not s or s in seen_text or len(s) > max(len(text) * 4, 4096):
                break
            seen_text.add(s)
            updated, more = _pass(s, active)
            if not more:
                break
            hits.extend(more)
            s = updated

    seen, uniq = set(), []
    for h in hits:
        if not h["word"]:
            continue
        key = (h["label"], h["word"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(h)
    return s, uniq


def check(text):
    """只检测不修改，用于输入时的实时提示。"""
    _, hits = sanitize(text)
    return hits


def review_matches(text):
    """按保留文案提示需人工核实的表述，独立于所有自动处理和改图逻辑。"""
    if not text or not isinstance(text, str):
        return []
    rx, notes = (_snapshot.get() or _active(word_rules.load()))[3:]
    if not rx:
        return []
    found = {}
    for match in rx.finditer(text):
        word = match.group()
        key = word.lower()
        if key not in found:
            found[key] = dict(word=word, note=notes[key])
    return list(found.values())


def review_summary(reviews):
    words = list(dict.fromkeys(row["word"] for row in reviews))
    if not words:
        return ""
    suffix = f" 等 {len(words)} 个词" if len(words) > 6 else ""
    return "请核实（已保留原文）：" + "、".join(words[:6]) + suffix


@rule_snapshot()
def sanitize_product(p, reviews=None):
    """净化整个商品字典，返回 (新字典, 命中列表)。不改原对象。"""
    if not isinstance(p, dict):
        return p, []
    out = dict(p)
    hits = []

    def process(value):
        cleaned, changes = sanitize(value)
        if reviews is not None:
            reviews.extend(review_matches(cleaned))
        return cleaned, changes

    for k in TEXT_FIELDS:
        v = out.get(k)
        if isinstance(v, str) and v.strip():
            nv, h = process(v)
            out[k] = nv
            hits += [dict(x, field=k) for x in h]

    for k in LIST_FIELDS:
        v = out.get(k)
        if isinstance(v, list):
            new = []
            for it in v:
                nv, h = process(str(it))
                nv = (nv or "").strip()
                hits += [dict(x, field=k) for x in h]
                if nv:                      # 净化后变空的直接丢掉
                    new.append(nv)
            out[k] = new

    pd = out.get("point_descs")
    if isinstance(pd, dict):
        npd = {}
        for k2, v2 in pd.items():
            nv, h = process(str(v2))
            hits += [dict(x, field="point_desc") for x in h]
            if (nv or "").strip():
                npd[k2] = nv.strip()
        out["point_descs"] = npd

    for k in ("spec_table", "size_table"):
        v = out.get(k)
        if isinstance(v, list):
            rows = []
            for row in v:
                if isinstance(row, (list, tuple)):
                    cells = []
                    for c in row:
                        nv, h = process(str(c))
                        hits += [dict(x, field=k) for x in h]
                        cells.append(nv)
                    rows.append(cells)
                else:
                    nv, h = process(str(row))
                    hits += [dict(x, field=k) for x in h]
                    rows.append(nv)
            out[k] = rows

    # 花色名/规格也可能被写成卖点（「抗菌白」），一并净化
    skus = out.get("skus")
    if isinstance(skus, list):
        skus = [dict(s) if isinstance(s, dict) else s for s in skus]  # 不污染原对象
        out["skus"] = skus
        for s in skus:
            if not isinstance(s, dict):
                continue
            for k3 in ("color_name", "spec"):
                v3 = s.get(k3)
                if isinstance(v3, str) and v3.strip():
                    nv, h = process(v3)
                    s[k3] = (nv or "").strip()
                    hits += [dict(x, field=k3) for x in h]

    return out, hits


def summary(hits, limit=6):
    """把命中项压成一句话，给前端/提醒用。"""
    if not hits:
        return ""
    words = []
    for h in hits:
        if h["word"] not in words:
            words.append(h["word"])
    head = "、".join(words[:limit])
    more = f" 等 {len(words)} 处" if len(words) > limit else ""
    return f"已自动规避违规表述：{head}{more}"


@rule_snapshot()
def audit(products):
    """全库体检：返回 [{id, style_no, name, hits:[...]}]，只报不改。"""
    report = []
    for p in products or []:
        reviews = []
        _, hits = sanitize_product(p, reviews)
        if hits or reviews:
            report.append({
                "id": p.get("id"),
                "style_no": p.get("style_no", ""),
                "name": p.get("name", ""),
                "hits": hits,
                "reviews": list({r["word"]: r for r in reviews}.values()),
            })
    return report
