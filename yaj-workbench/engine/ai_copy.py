# -*- coding: utf-8 -*-
"""文案模型客户端（OpenAI 兼容 /v1/chat/completions，默认对接千问官方 API）。

默认使用阿里云百炼千问官方接口（https://dashscope.aliyuncs.com/compatible-mode/v1 / qwen-plus）。
若用户切换为推理模型，思考过程会先消耗 token，因此默认给 2000 并将「只思考没输出」单独报错。

合规是两道保险：
  1. 提示词里就把极限词 / 功能宣称写死（A类、抑菌、除螨…）；
  2. 生成结果再过一遍 engine.compliance.sanitize，命中就替换 + 回报。
"""
import json
import re
from urllib.parse import urlsplit

import requests

from . import db
from . import compliance
from .ai_image import AIError, _brief, _safe_text

DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen3.7-plus"
DEFAULT_MAX_TOKENS = 2000

MODEL_HINTS = ("model_not_found", "model not found", "modelnotfound", "invalidmodel",
               "not supported by any configured account",
               "模型不存在", "no such model", "unsupported model", "does not exist")
BALANCE_HINTS = ("insufficient balance", "insufficient_quota", "insufficient funds",
                 "exceeded your current quota", "quota exceeded", "no credit", "out of credit",
                 "allocationquota", "freetieronly", "free quota exhausted", "arrearage",
                 "billing", "余额不足", "额度不足", "额度已用尽", "欠费", "账户余额", "请充值")

SYSTEM = """你是家纺电商文案，长期做酒店布草和床品，现在给唯品会上架写文案。
必须遵守：
1. 只输出 JSON，不解释、不加代码块标记、不要多余文字。
2. 禁用绝对化用语：最、第一、顶级、极品、极致、唯一、首个、100%（成分标注除外）、永久、永不、彻底、完全、绝对。
3. 禁用功能与医疗宣称：A类、B类、抑菌、抗菌、除螨、防螨、抗过敏、驱蚊、抗菌率、无甲醛、零甲醛、保健、治疗、改善睡眠。
4. 不写价格、折扣、赠品、包邮、促销活动。
5. 文案像人说话，写面料、工艺、体感、使用场景，不要堆形容词，不要「品质优选」这类空话。"""

MAIN_PROMPT = """商品名称：{name}
类目：{category}
花色：{colors}
规格：{specs}

写一组主图文案，输出 JSON：
{{"title":"大字标题，7-11 个字，说清最值钱的卖点，不要带品牌名",
"sub":"副标题，8-14 个字，补材质或体感",
"tags":["标签1","标签2","标签3"]}}
标签要求：每个 3-6 个字，写具体参数或工艺，不要空话。"""

DETAIL_PROMPT = """商品名称：{name}
类目：{category}
花色：{colors}
规格：{specs}

写详情页卖点，输出 JSON：
{{"points":["卖点1","卖点2","卖点3","卖点4"]}}
要求：每条 4-8 个字，分别从面料、工艺、体感、场景四个角度写，彼此不要重复。"""

def config():
    s = db.get_settings()
    key = str(s.get("text_key") or "").strip()
    base = str(s.get("text_base") or "").strip().rstrip("/") or DEFAULT_BASE
    model = str(s.get("text_model") or "").strip() or DEFAULT_MODEL
    return dict(key=key, base=base, model=model,
                ok=bool(key and base and model),
                has_key=bool(key), has_base=bool(base), has_model=bool(model))


def missing_hint(c=None):
    c = c or config()
    miss = []
    if not c["has_base"]:
        miss.append("API 地址")
    if not c["has_key"]:
        miss.append("API Key")
    if not c["has_model"]:
        miss.append("模型名")
    return "还没填：%s。去「设置 → 文案模型」里填好再试。" % "、".join(miss) if miss else ""


def classify(code, text):
    """网关错误重新定性，提示语按「文案模型」这一侧写。"""
    t = (text or "").lower()
    if any(w in t for w in BALANCE_HINTS):
        return "quota", "账户余额不足或免费额度已用尽，请到阿里云百炼/服务商控制台充值或关闭「仅使用免费额度」后再试"
    if any(h in t for h in MODEL_HINTS):
        return "model", "服务商不认这个模型名，去「设置 → 文案与规划模型」核对（千问官方可用：qwen-plus / qwen-max / qwen3.7-plus）"
    if code in (401, 403):
        return "auth", "Key 无效或无权限（HTTP %d），请核对 Key 是否复制完整且地域一致" % code
    if code == 429:
        return "busy", "请求太频繁或并发超限，等几秒再试"
    if code == 404:
        return "endpoint", "接口地址不对（HTTP 404），千问官方请填写 https://dashscope.aliyuncs.com/compatible-mode/v1"
    return "http", "调用失败（HTTP %d）：%s" % (code, _safe_text(text))


def _session(trust_env=True):
    s = requests.Session()
    s.trust_env = trust_env
    return s


def chat(messages, max_tokens=DEFAULT_MAX_TOKENS, temperature=0.85, timeout=120,
         base=None, key=None, model=None):
    """一次对话，返回 content 文本。失败抛 AIError。

    base/key/model 传了就临时覆盖库里的配置（设置页「测试一下」用，不必先保存）。
    """
    c = config()
    if base:
        c["base"] = base.rstrip("/")
    if key:
        c["key"] = key
    if model:
        c["model"] = model
    if not (c["base"] and c["key"] and c["model"]):
        raise AIError("nokey", missing_hint(c))
    url = c["base"] + "/chat/completions"
    headers = {"Authorization": "Bearer " + c["key"], "Content-Type": "application/json"}
    payload = dict(model=c["model"], messages=messages,
                   temperature=temperature, max_tokens=max_tokens)
    host = (urlsplit(c["base"]).hostname or "").lower()
    if host in ("dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com") or host.endswith(".maas.aliyuncs.com"):
        payload["enable_thinking"] = False
    r, last = None, None
    for trust in (True, False):
        try:
            r = _session(trust).post(url, json=payload, headers=headers, timeout=(15, timeout))
            break
        except requests.RequestException as e:
            last = e
    if r is None:
        raise AIError("net", "连不上 %s：%s" % (c["base"], _brief(last)))
    if r.status_code != 200:
        kind, msg = classify(r.status_code, r.text)
        raise AIError(kind, msg)
    try:
        j = r.json()
    except Exception:
        raise AIError("bad", "网关返回的不是 JSON：%s" % (r.text or "")[:120])
    msg = ((j.get("choices") or [{}])[0] or {}).get("message") or {}
    text = (msg.get("content") or "").strip()
    if text:
        return text
    # 推理模型：token 全用在 reasoning 上了，content 是空的
    if msg.get("reasoning_content"):
        raise AIError("truncated", "模型只思考没写结论（token 用完了），再点一次就好")
    raise AIError("empty", "模型返回空内容，再点一次试试")


def _json_of(text):
    """从模型输出里把 JSON 抠出来：容忍 ```json 包裹、前后废话、单引号。"""
    t = (text or "").strip()
    t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
    t = re.sub(r"```\s*$", "", t).strip()
    for cand in (t, (re.search(r"\{[\s\S]*\}", t) or [None])[0]):
        if not cand:
            continue
        try:
            return json.loads(cand)
        except Exception:
            try:
                return json.loads(cand.replace("'", '"'))
            except Exception:
                continue
    return None


def _clean(v, limit):
    s = str(v or "").strip().strip("「」『』\"'“”‘’、,，。. ")
    s = re.sub(r"[ \t]+", " ", s)
    return s[:limit].strip()


def _facts(p):
    colors, specs = [], []
    for s in (p.get("skus") or []):
        c = (s.get("color_name") or "").strip()
        sp = (s.get("spec") or "").strip()
        if c and c not in colors:
            colors.append(c)
        if sp and sp not in specs:
            specs.append(sp)
    return dict(name=p.get("name") or "", category=p.get("category") or "",
                colors="、".join(colors[:6]) or "（未填）",
                specs="、".join(specs[:6]) or "（未填）")


def _scrub(items):
    """合规兜底：逐个净化，返回 (净化后列表, 命中记录)。"""
    out, hits = [], []
    for x in items:
        nx, h = compliance.sanitize(str(x or ""))
        hits += h
        nx = (nx or "").strip()
        if nx:
            out.append(nx)
    return out, hits


def main_copy(p, extra="", max_tokens=DEFAULT_MAX_TOKENS):
    """主图文案 -> {title, sub, tags[], warnings[]}"""
    f = _facts(p)
    prompt = MAIN_PROMPT.format(**f)
    if extra:
        prompt += "\n额外要求：" + extra
    text = chat([{"role": "system", "content": SYSTEM},
                 {"role": "user", "content": prompt}], max_tokens=max_tokens)
    data = _json_of(text)
    if not isinstance(data, dict):
        raise AIError("bad", "模型没给出可用的 JSON，再点一次试试")
    title = _clean(data.get("title"), 14)
    sub = _clean(data.get("sub"), 18)
    tags = [_clean(t, 8) for t in (data.get("tags") or []) if _clean(t, 8)][:3]
    t1, h1 = _scrub([title])
    t2, h2 = _scrub([sub])
    tags, h3 = _scrub(tags)
    title = t1[0] if t1 else ""
    sub = t2[0] if t2 else ""
    hits = h1 + h2 + h3
    if not title:
        raise AIError("bad", "模型给的标题是空的，再点一次试试")
    return dict(title=title, sub=sub or "", tags=tags,
                warnings=[compliance.summary(hits)] if hits else [])


def detail_points(p, extra="", max_tokens=DEFAULT_MAX_TOKENS):
    """详情页卖点 -> ["亲肤面料", ...]"""
    f = _facts(p)
    prompt = DETAIL_PROMPT.format(**f)
    if extra:
        prompt += "\n额外要求：" + extra
    text = chat([{"role": "system", "content": SYSTEM},
                 {"role": "user", "content": prompt}], max_tokens=max_tokens)
    data = _json_of(text)
    if isinstance(data, dict):
        raw = data.get("points") or []
    elif isinstance(data, list):
        raw = data
    else:
        raise AIError("bad", "模型没给出可用的 JSON，再点一次试试")
    pts, hits = _scrub([_clean(x, 12) for x in raw][:4])
    if not pts:
        raise AIError("bad", "模型给的卖点是空的，再点一次试试")
    return dict(points=pts, warnings=[compliance.summary(hits)] if hits else [])


def write(kind, p, extra=""):
    return main_copy(p, extra) if kind == "main" else detail_points(p, extra)
