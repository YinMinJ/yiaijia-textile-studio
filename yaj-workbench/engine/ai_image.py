# -*- coding: utf-8 -*-
"""生图网关客户端（支持阿里云百炼千问官方 API 与 OpenAI 兼容 /v1/images）。

Key + 模型名从「设置 → 生图 API」读：
- 阿里云百炼 / 千问官方（dashscope*.aliyuncs.com / *.maas.aliyuncs.com）自动走
  DashScope 原生多模态生图/图像编辑接口（/api/v1/services/aigc/multimodal-generation/generation），
  模型列表与连通性测试走 /compatible-mode/v1/models。
- 其它 OpenAI 兼容网关继续走 /v1/images/generations 与 /v1/images/edits（兼容 JSON 与 SSE）。
先请求接近目标比例的尺寸，再在客户端裁切到调用方指定的精确比例。
付费 POST 不自动重发；读取超时或断线时提示完成状态未知，避免重复扣费。

错误按类型分：model（模型名不对）/ quota（余额或免费额度不足）/ auth（Key 无效）/
busy（限流）/ content（内容审核）/ net（网络）/ http（其它），报错带原文，不吞。
"""
import base64
import io
import json
import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from PIL import Image, ImageOps

from . import db

DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen-image-3.0"
DASHSCOPE_HOSTS = (
    "dashscope.aliyuncs.com",
    "dashscope-intl.aliyuncs.com",
    "dashscope-us.aliyuncs.com",
)
_CONFIG_OVERRIDE = ContextVar('image_gateway_config', default=None)


@contextmanager
def using_config(settings):
    """Freeze this task's provider selection without altering other requests."""
    token = _CONFIG_OVERRIDE.set(dict(settings))
    try:
        yield
    finally:
        _CONFIG_OVERRIDE.reset(token)
ONE_K = 1024          # 1K 图的长边

MODEL_HINTS = ("model_not_found", "model not found", "modelnotfound", "invalidmodel",
               "not supported by any configured account",
               "模型不存在", "no such model", "unsupported model", "does not exist")
BALANCE_HINTS = ("insufficient balance", "insufficient_quota", "insufficient funds",
                 "exceeded your current quota", "quota exceeded", "no credit", "out of credit",
                 "allocationquota", "freetieronly", "free quota exhausted", "arrearage",
                 "billing", "余额不足", "额度不足", "额度已用尽", "欠费", "账户余额", "请充值")
CONTENT_HINTS = ("datainspectionfailed", "inappropriate content", "content safety", "sensitive")


class AIError(Exception):
    """kind 用来给前端分类提示；msg 已经是人话。"""

    def __init__(self, kind, msg):
        super().__init__(msg)
        self.kind = kind


def is_dashscope(base):
    """识别阿里云百炼 / 千问官方域名或 DashScope 原生多模态生图路径。"""
    parts = urlsplit(str(base or "").strip())
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower()
    if host in DASHSCOPE_HOSTS or host.endswith(".maas.aliyuncs.com"):
        return True
    return "/services/aigc/multimodal-generation" in path


def normalize_base(base):
    """支持千问官方地址、网关域名、/v1 地址，及误填的完整生图接口地址。"""
    value = str(base or "").strip().rstrip("/") or DEFAULT_BASE
    parts = urlsplit(value)
    path = parts.path.rstrip("/")
    for suffix in ("/services/aigc/multimodal-generation/generation",
                   "/images/generations", "/images/edits", "/chat/completions", "/models"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    if not path:
        path = "/compatible-mode/v1" if is_dashscope(value) else "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _dashscope_generation_url(base):
    parts = urlsplit(normalize_base(base))
    return urlunsplit((parts.scheme, parts.netloc,
                       "/api/v1/services/aigc/multimodal-generation/generation", "", ""))


def _dashscope_models_url(base):
    parts = urlsplit(normalize_base(base))
    return urlunsplit((parts.scheme, parts.netloc, "/compatible-mode/v1/models", "", ""))


def config():
    s = _CONFIG_OVERRIDE.get() or db.get_settings()
    key = str(s.get("ai_key") or "").strip()
    base = normalize_base(s.get("ai_base"))
    model = str(s.get("ai_model") or "").strip() or DEFAULT_MODEL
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
    return "还没填：%s。去「设置 → 生图 API」里填好再试。" % "、".join(miss) if miss else ""


def _session(trust_env=True):
    s = requests.Session()
    s.trust_env = trust_env
    return s


def _brief(e):
    s = str(e)
    if "NewConnectionError" in s or "Max retries exceeded" in s or "Connection refused" in s:
        return "无法建立连接（地址写错 / 端口不通 / 本机需要代理）"
    if "timed out" in s.lower() or "Timeout" in s:
        return "连接超时（网络不通，或需要走代理）"
    if "certificate" in s.lower() or "SSL" in s:
        return "SSL 证书校验失败"
    return _safe_text(s, 120)


def _safe_text(value, limit=160):
    """错误提示保留诊断信息，省略可能被网关回显的 Key 或图片编码。"""
    value = str(value or "")
    value = re.sub(r"sk-[A-Za-z0-9._-]{8,}", "[Key 已隐藏]", value)
    value = re.sub(r"[A-Za-z0-9+/=_-]{100,}", "[长数据已省略]", value)
    return value[:limit]


def _looks_balance(t):
    low = (t or "").lower()
    return any(w in low for w in BALANCE_HINTS)


def classify(code, text):
    """把网关的错误码 + 正文，重新定性成人能看懂的类型。"""
    t = (text or "").lower()
    if _looks_balance(text):
        return "quota", "账户余额不足或免费额度已用尽，请到阿里云百炼/服务商控制台充值或关闭「仅使用免费额度」后再试"
    if any(h in t for h in CONTENT_HINTS):
        return "content", "提示词或参考图触发模型内容安全审核，请微调描述后再试"
    if any(h in t for h in MODEL_HINTS):
        return "model", "服务商不认这个模型名，去「设置 → 生图 API」核对（千问官方可用：qwen-image-3.0 / qwen-image-3.0-pro / qwen-image-2.0）"
    if code in (401, 403) or "invalidapikey" in t or "invalid_api_key" in t:
        return "auth", "Key 无效或无权限（HTTP %d），请核对 Key 是否复制完整、地域与接入点是否一致" % code
    if code == 429 or "throttling" in t:
        return "busy", "请求太频繁或并发超限，等几秒再试"
    if code == 404:
        return "endpoint", "接口地址不对（HTTP 404），千问官方请填写 https://dashscope.aliyuncs.com/compatible-mode/v1"
    return "http", "生成失败（HTTP %d）：%s" % (code, _safe_text(text))


def probe(base=None, key=None, timeout=20, model=None):
    """连通性 + Key 校验：GET {models_url}，不消耗生图额度。"""
    c = config()
    base = normalize_base(base or c["base"])
    key = key or c["key"]
    model = (model or "").strip()
    if not base or not key:
        return False, missing_hint(c)
    url = _dashscope_models_url(base) if is_dashscope(base) else (base + "/models")
    last = ""
    for trust in (True, False):
        try:
            r = _session(trust).get(url, headers={"Authorization": "Bearer " + key}, timeout=timeout)
        except requests.RequestException as e:
            last = _brief(e)
            continue
        if r.status_code == 200:
            names = []
            try:
                names = [str(x.get("id")) for x in (r.json() or {}).get("data") or []
                         if isinstance(x, dict)]
            except Exception:
                pass
            img = [n for n in names if any(k in n.lower() for k in ("qwen-image", "wan2", "wanx", "image", "dall", "flux", "seedream"))]
            img.sort(key=lambda n: (0 if n.startswith("qwen-image") else 1 if "wan" in n else 2, n))
            if model and names and model not in names:
                return False, "Key 有效，但服务商未开放模型「%s」；可用生图模型：%s" % (
                    model, "、".join((img or names)[:6]))
            proto = "（千问官方接口）" if is_dashscope(base) else ""
            return True, ("连接正常%s，Key 有效；可用生图模型：" % proto + "、".join((img or names)[:6])) if names \
                else "连接正常%s，Key 有效" % proto
        if r.status_code in (401, 403):
            kind, msg = classify(r.status_code, r.text)
            return False, msg
        if r.status_code in (404, 405):
            return True, "能连上（该网关没有 /models 接口，属正常），直接生成一张最快"
        if r.status_code == 429:
            return True, "能连上，但被限流（HTTP 429），稍后再试"
        last = "HTTP %d：%s" % (r.status_code, _safe_text(r.text))
    return False, "连不上 %s（%s）" % (url, last or "网络不通")


def list_models(timeout=20):
    """拉真实模型列表（设置页下拉用），失败返回空列表，不影响主流程。"""
    c = config()
    if not (c["base"] and c["key"]):
        return []
    url = _dashscope_models_url(c["base"]) if is_dashscope(c["base"]) else (c["base"] + "/models")
    try:
        r = _session().get(url, headers={"Authorization": "Bearer " + c["key"]}, timeout=timeout)
        if r.status_code != 200:
            return []
        return [str(x.get("id")) for x in (r.json() or {}).get("data") or [] if isinstance(x, dict)]
    except Exception:
        return []


# ---------------------------------------------------------------- 生图
def _unknown_completion():
    return AIError("unknown", "生图请求读取超时或连接中断，网关可能已完成并计费；本次未自动重试。请先到网关后台核对记录，再决定是否重新生成。")


def _paid_post(url, timeout, **kwargs):
    """付费请求只发一次，网络故障后不能假定网关没有收到。"""
    try:
        return _session().post(url, timeout=(20, timeout), stream=True, **kwargs)
    except requests.ConnectTimeout:
        raise AIError("net", "连接生图网关超时，本次未自动重试，请稍后检查网络再试。") from None
    except requests.RequestException:
        raise _unknown_completion() from None


def _post(payload, timeout):
    c = config()
    if not c["ok"]:
        raise AIError("nokey", missing_hint(c))
    url = c["base"] + "/images/generations"
    headers = {"Authorization": "Bearer " + c["key"], "Content-Type": "application/json",
               "Accept": "text/event-stream"}
    return _paid_post(url, timeout, json=payload, headers=headers)


def _raise_result_error(result, event=""):
    if not isinstance(result, dict):
        return
    if result.get("code") and not result.get("output"):
        message = "%s: %s" % (result.get("code"), result.get("message") or "生图服务返回错误")
        category, msg = classify(400, message)
        raise AIError(category, msg)
    kind = str(result.get("type") or event)
    error = result.get("error")
    if error or kind == "error" or kind.endswith((".failed", ".error")):
        error = error or result
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("code") or "网关报告生成失败")
            status = error.get("status_code") or error.get("status") or 400
        else:
            message, status = str(error), 400
        if not isinstance(status, int) or not 400 <= status < 600:
            status = 400
        category, message = classify(status, message)
        raise AIError(category, message)


def _image_item(result, depth=0):
    """DashScope 原生多模态生图、OpenAI JSON/SSE 完成事件共用结果解析。"""
    if depth > 5 or not isinstance(result, dict):
        raise AIError("bad", "网关返回的图片结果格式不正确")
    _raise_result_error(result)
    # 阿里云百炼 DashScope 原生多模态生图/编辑响应
    output = result.get("output")
    if isinstance(output, dict):
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        out_size = ("%dx%d" % (usage["output_width"], usage["output_height"])) \
            if usage.get("output_width") and usage.get("output_height") else ""
        for choice in output.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("image"):
                        val = str(part["image"]).strip()
                        if val.startswith(("https://", "http://")):
                            return {"url": val}, out_size
                        if val:
                            return {"b64_json": val}, out_size
        for entry in output.get("results") or []:
            if isinstance(entry, dict) and entry.get("url"):
                return {"url": str(entry["url"]).strip()}, out_size
    if result.get("b64_json") or result.get("url"):
        return result, result.get("size") or ""
    data = result.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        item, size = _image_item(data[0], depth + 1)
        return item, result.get("size") or size
    for field in ("result", "item"):
        nested = result.get(field)
        if isinstance(nested, dict):
            item, size = _image_item(nested, depth + 1)
            return item, result.get("size") or size
        if field == "result" and isinstance(nested, str) and nested:
            if nested.startswith(("https://", "http://")):
                return {"url": nested}, result.get("size") or ""
            return {"b64_json": nested}, result.get("size") or ""
    raise AIError("bad", "网关返回里没有完成的图片")


def _sse_result(lines):
    event, data = "", []

    def decode(name, chunks):
        if not chunks:
            return None
        payload = "\n".join(chunks)
        if payload.strip() == "[DONE]":
            return None
        try:
            result = json.loads(payload)
        except (TypeError, ValueError):
            raise AIError("bad", "生图网关返回了无法解析的流式数据") from None
        if not isinstance(result, dict):
            raise AIError("bad", "生图网关返回的流式结果格式不正确")
        _raise_result_error(result, name)
        kind = str(result.get("type") or name)
        if kind == "image_generation.partial_image" or kind.endswith(".partial_image"):
            return None
        if kind in ("image_generation.completed", "image_edit.completed", "image_editing.completed"):
            return result
        # 网关的 multipart 示例也允许通过终态 item.result 返回成品。
        item = result.get("item")
        if isinstance(item, dict) and item.get("result") and kind in (
                "response.output_item.done", "image_generation.output_item.done", ""):
            return result
        # partial_image 只用于进度预览，不能当作最终成品。
        return None

    for line in lines:
        if isinstance(line, bytes):
            line = line.decode("utf-8-sig", errors="replace")
        line = line.rstrip("\r\n")
        if not line:
            result = decode(event, data)
            if result is not None:
                return result
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif data and not line.startswith((":", "id:", "retry:")):
            # 该网关会把完成事件的 usage 对象 pretty-print 为普通续行，
            # 没有给每一行加 data:。保留续行才能拼回原始 JSON；
            # SSE 注释与控制字段仍按协议忽略。
            data.append(line)
    result = decode(event, data)
    if result is not None:
        return result
    raise AIError("unknown", "生图连接已结束，但没有收到完成事件；本次未自动重试，请先到网关后台核对生成记录。")


def _read_image(r, timeout):
    try:
        if r.status_code != 200:
            kind, msg = classify(r.status_code, r.text)
            raise AIError(kind, msg)
        if "text/event-stream" in r.headers.get("Content-Type", "").lower():
            result = _sse_result(r.iter_lines())
        else:
            try:
                result = r.json()
            except (TypeError, ValueError):
                text = r.text.lstrip()
                if text.startswith(("event:", "data:", ":")):
                    result = _sse_result(text.splitlines())
                else:
                    raise AIError("bad", "网关没有返回有效的 JSON 或流式图片结果") from None
        item, size = _image_item(result)
        return _download_item(item, size, timeout)
    except requests.RequestException:
        raise _unknown_completion() from None
    finally:
        r.close()


def _download_item(item, size, timeout):
    if item.get("b64_json"):
        try:
            value = item["b64_json"]
            if not isinstance(value, str):
                raise ValueError("not text")
            if value.startswith("data:") and ";base64," in value:
                value = value.split(";base64,", 1)[1]
            raw = base64.b64decode(value, validate=True)
            if not raw:
                raise ValueError("empty")
            return raw, size
        except (TypeError, ValueError):
            raise AIError("bad", "网关返回的图片编码无效") from None
    if item.get("url"):
        if not isinstance(item["url"], str) or not item["url"].startswith(("https://", "http://")):
            raise AIError("bad", "网关返回的图片链接无效")
        for trust in (True, False):
            try:
                ir = _session(trust).get(item["url"], timeout=(15, timeout))
                try:
                    if ir.status_code == 200:
                        return ir.content, size
                finally:
                    ir.close()
            except requests.RequestException:
                continue
        raise AIError("download", "图片下载失败（返回的是临时链接）")
    raise AIError("bad", "网关返回里没有完成的图片")


def _aspect_ratio(aspect):
    try:
        aw, ah = [float(x) for x in str(aspect).split(":")]
        if not (math.isfinite(aw) and math.isfinite(ah) and aw > 0 and ah > 0):
            raise ValueError("invalid aspect")
        ratio = aw / ah
        if not math.isfinite(ratio) or ratio <= 0:
            raise ValueError("invalid aspect")
        return ratio
    except (TypeError, ValueError, ZeroDivisionError):
        raise AIError("bad", "图片比例须为正数比例，例如 1:1、3:2 或 3:4") from None


def _request_size(aspect):
    ratio = _aspect_ratio(aspect)
    return "1536x1024" if ratio > 1.05 else "1024x1536" if ratio < 0.95 else "1024x1024"


def _dashscope_size(aspect):
    return _request_size(aspect).replace("x", "*")


def _dashscope_prompt(prompt, limit=1200):
    text = re.sub(r"[ \t]+", " ", str(prompt or "").strip())
    if len(text) <= limit:
        return text
    head = int(limit * 0.58)
    tail = limit - head - 3
    return text[:head].rstrip() + "…" + text[-tail:].lstrip()


def _dashscope_image_uri(src):
    """千问图像编辑要求单边在 384~3072px 且单图 < 10MB，统一整理为 JPEG Data URI。"""
    im = src.convert("RGB")
    if max(im.size) > 1024:
        r = 1024 / max(im.size)
        im = im.resize((max(1, int(round(im.width * r))), max(1, int(round(im.height * r)))), Image.LANCZOS)
    if min(im.size) < 384:
        up = 384 / min(im.size)
        if max(im.size) * up <= 2048:
            im = im.resize((max(384, int(round(im.width * up))), max(384, int(round(im.height * up)))), Image.LANCZOS)
        else:
            cw, ch = max(384, im.width), max(384, im.height)
            pad = Image.new("RGB", (cw, ch), "white")
            pad.paste(im, ((cw - im.width) // 2, (ch - im.height) // 2))
            im = pad
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _dashscope_post(c, content, aspect, timeout, prompt_extend=False):
    url = _dashscope_generation_url(c["base"])
    payload = {
        "model": c["model"],
        "input": {"messages": [{"role": "user", "content": content}]},
        "parameters": {
            "n": 1,
            "size": _dashscope_size(aspect),
            "prompt_extend": bool(prompt_extend),
            "watermark": False,
        },
    }
    headers = {"Authorization": "Bearer " + c["key"], "Content-Type": "application/json"}
    return _paid_post(url, timeout, json=payload, headers=headers)


def _open_image(raw):
    try:
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            return source.convert("RGB")
    except (OSError, ValueError):
        raise AIError("bad", "网关返回的数据不是可读取的图片") from None


def crop_to_aspect(im, aspect="1:1", long_edge=ONE_K):
    """中心裁到指定比例，再缩到长边 long_edge。aspect 形如 "1:1" / "3:2" / "3:4"。"""
    target = _aspect_ratio(aspect)
    w, h = im.size
    cur = w / h
    if abs(cur - target) > 0.01:
        if cur > target:                      # 太宽 → 左右各切一点
            nw = max(1, int(round(h * target)))
            x = (w - nw) // 2
            im = im.crop((x, 0, x + nw, h))
        else:                                 # 太高 → 上下各切一点
            nh = max(1, int(round(w / target)))
            y = (h - nh) // 2
            im = im.crop((0, y, w, y + nh))
    w, h = im.size
    scale = long_edge / max(w, h)
    if abs(scale - 1) > 0.02:
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    return im


def generate(prompt, aspect="1:1", timeout=600, long_edge=ONE_K):
    """出图 -> (PIL 图, 网关原始尺寸说明)。失败抛 AIError。"""
    c = config()
    if not c["ok"]:
        raise AIError("nokey", missing_hint(c))
    if is_dashscope(c["base"]):
        r = _dashscope_post(c, [{"text": _dashscope_prompt(prompt)}], aspect, timeout, prompt_extend=True)
    else:
        payload = {"model": c["model"], "prompt": prompt, "n": 1, "response_format": "b64_json",
                   "size": _request_size(aspect), "quality": "auto", "stream": True}
        r = _post(payload, timeout)
    raw, gw_size = _read_image(r, timeout)
    im = _open_image(raw)
    original_size = "%dx%d" % im.size
    return crop_to_aspect(im, aspect, long_edge), gw_size or original_size


def _chroma_stat(im):
    """缩略后统计「每通道相对亮度」，用来看整体色偏（和设备/背景无关）。"""
    px = list(im.convert("RGB").resize((48, 48)).getdata())
    px = [p for p in px if 12 < (p[0] + p[1] + p[2]) / 3 < 250]
    n = len(px) or 1
    mean = [sum(p[i] for p in px) / n for i in range(3)]
    m = (sum(mean) / 3) or 1
    return [c / m for c in mean]


def tone_match(img, ref, strength=0.42, deadband=0.035):
    """把生成图的整体色调往参考图拉一点，避免「生成出来偏白/偏冷」。

    只调三通道比例（色偏），不碰亮度和细节。差得不多（deadband 内）就不动，
    增益也夹在 0.92~1.08 —— 宁可少调，也不要把整张图染成参考图的颜色。
    """
    ci, cr = _chroma_stat(img), _chroma_stat(ref)
    gains = []
    for i in range(3):
        diff = cr[i] / max(1e-6, ci[i]) - 1
        if abs(diff) < deadband:
            gains.append(1.0)
            continue
        gains.append(max(0.92, min(1.08, 1 + diff * strength)))
    r, g, b = img.convert("RGB").split()
    r = r.point(lambda v: min(255, int(v * gains[0])))
    g = g.point(lambda v: min(255, int(v * gains[1])))
    b = b.point(lambda v: min(255, int(v * gains[2])))
    return Image.merge("RGB", (r, g, b))


def contain_to_aspect(im, aspect, long_edge):
    """Keep all generated artwork when a gateway ignores the requested size."""
    ratio = _aspect_ratio(aspect)
    if ratio >= 1:
        width, height = int(long_edge), max(1, round(long_edge / ratio))
    else:
        width, height = max(1, round(long_edge * ratio)), int(long_edge)
    scale = min(width / im.width, height / im.height)
    resized = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS)
    # White margins preserve the page and all text when the upstream sends a square.
    canvas = Image.new('RGB', (width, height), 'white')
    canvas.paste(resized, ((width - resized.width) // 2, (height - resized.height) // 2))
    resized.close()
    return canvas


def edit(image_path, prompt, timeout=600, long_edge=1200, tone=True, aspect="1:1", fit="crop"):
    """图生图：拿参考图 + 提示词，出一张保留花型配色或对应氛围的新图。

    阿里云百炼/千问官方自动走 DashScope 原生多模态编辑接口；其它网关走 OpenAI /v1/images/edits。
    """
    c = config()
    if not c["ok"]:
        raise AIError("nokey", missing_hint(c))
    if fit not in ("crop", "contain"):
        raise AIError("bad", "图片适配方式无效")
    with Image.open(image_path) as source:
        source.load()
        src = ImageOps.exif_transpose(source).convert("RGB")
    if is_dashscope(c["base"]):
        content = [
            {"image": _dashscope_image_uri(src)},
            {"text": _dashscope_prompt(prompt)},
        ]
        r = _dashscope_post(c, content, aspect, timeout, prompt_extend=False)
    else:
        size = _request_size(aspect)
        if max(src.size) > 1024:                       # 参考图先缩一下，省流量
            ratio = 1024 / max(src.size)
            src = src.resize((max(1, int(src.width * ratio)), max(1, int(src.height * ratio))), Image.LANCZOS)
        buf = io.BytesIO()
        src.save(buf, "PNG")
        payload = {"model": c["model"], "prompt": prompt, "n": "1", "size": size,
                   "response_format": "b64_json", "quality": "auto", "stream": "true"}
        url = c["base"] + "/images/edits"
        r = _paid_post(url, timeout, data=payload,
                       files={"image": ("ref.png", buf.getvalue(), "image/png")},
                       headers={"Authorization": "Bearer " + c["key"], "Accept": "text/event-stream"})
    raw, _gw = _read_image(r, timeout)
    out = _open_image(raw)
    if tone:                       # 颜色往参考图拉，防止生成出来偏白偏冷
        out = tone_match(out, src)
    return contain_to_aspect(out, aspect, long_edge) if fit == "contain" else crop_to_aspect(out, aspect, long_edge)


def save_png(im, folder, name):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    im.save(p, "PNG")
    return p
