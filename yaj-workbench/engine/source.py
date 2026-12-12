# -*- coding: utf-8 -*-
"""找源头（zhaoyuantou.com）商品链接解析。

用户粘一个商品链接，自动识别：供货商（店铺）、品牌、商品名、类目、
颜色 / 尺码清单，以及每个 SKU 的批发价（= 成本价）和重量。

为什么用浏览器抓：该站的 mall-go-api 挂在阿里云 WAF 后面，纯 HTTP 请求
（requests / curl）会被判成非浏览器直接 405，只有真实 Chrome 才放得过去，
所以这里用 Playwright 起本机 Chrome，监听 good_details_spu 接口的响应。
"""
import json
import re
import time
from pathlib import Path

from . import categories as cats

API_KEY = "goods_details_spu"
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "cache" / "zyt"
CACHE_SECONDS = 600          # 同一个商品 10 分钟内不重复抓

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 店铺名里这些后缀属于“店”而不是品牌，取简称时先去掉
_STORE_SUFFIX = ("旗舰店", "专营店", "专卖店", "官方店", "家居", "家纺", "布艺",
                 "商贸", "贸易", "有限公司", "工厂店", "店", "商城")


def parse_goods_id(text):
    """从链接 / 纯数字里取出 goods_id。"""
    t = (text or "").strip()
    m = re.search(r"merchandise/(\d{5,})", t)
    if m:
        return m.group(1)
    m = re.search(r"goods_id=(\d{5,})", t)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{5,}", t):
        return t
    return None


def _cache_path(gid):
    return CACHE_DIR / f"{gid}.json"


def _load_cache(gid):
    p = _cache_path(gid)
    try:
        if p.exists() and time.time() - p.stat().st_mtime < CACHE_SECONDS:
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _save_cache(gid, data):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(gid).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def fetch_raw(gid, timeout=45):
    """打开商品页，截获 goods_details_spu 的 JSON。"""
    from playwright.sync_api import sync_playwright

    url = f"https://www.zhaoyuantou.com/merchandise/{gid}"
    box = {}

    with sync_playwright() as pw:
        # 本机优先用装好的 Chrome；服务器上没有 Chrome 就退回 Playwright 自带内核
        try:
            browser = pw.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900})
        page = ctx.new_page()

        def on_resp(r):
            if API_KEY in r.url and "now" not in r.url.split(API_KEY)[-1][:4]:
                try:
                    j = r.json()
                except Exception:
                    return
                if (j.get("datas") or {}).get("goods_common_info"):
                    box["json"] = j

        page.on("response", on_resp)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        except Exception:
            pass
        # 轮询等接口返回（比 networkidle 稳，页面有长轮询广告位）
        deadline = time.time() + timeout
        while time.time() < deadline and "json" not in box:
            page.wait_for_timeout(400)
        browser.close()

    if "json" not in box:
        raise RuntimeError("没抓到商品数据（可能链接失效，或站点改了接口）")
    return box["json"]["datas"]


def _has_size(name):
    n = name or ""
    if re.search(r"\d+\s*[*x×X]\s*\d+", n):
        return True
    if re.search(r"\d+(\.\d+)?\s*(cm|CM|厘米|米|m\b)", n):
        return True
    return False


def _split_dims(spec_list):
    """判断 spec 的两个维度哪个是尺码、哪个是颜色（不同品类顺序会反）。

    返回 (尺码 key, 颜色 key)。
    """
    score = {}
    sample = {}
    for it in spec_list:
        v = (it or {}).get("spec_value") or {}
        for k, s in (v.get("goods_spec") or {}).items():
            nm = (s or {}).get("spec_name") or ""
            sample.setdefault(k, set()).add(nm)
    for k, names in sample.items():
        score[k] = sum(2 if _has_size(n) else 0 for n in names)
    keys = sorted(sample.keys(), key=lambda k: -score.get(k, 0))
    if len(keys) >= 2:
        return keys[0], keys[1]
    if len(keys) == 1:
        return keys[0], None
    return None, None


def _int(v, default=0):
    try:
        return int(float(v))
    except Exception:
        return default


def _stock(v):
    """可售库存：接口给的是 spec_value.goods_storage。"""
    return _int(v.get("goods_storage"), 0)


def _state_ok(v):
    """1 = 上架在售；缺字段时按在售处理。"""
    return _int(v.get("goods_state"), 1) == 1


def parse(datas, gid=None, only_stock=True, with_images=False):
    """把接口 JSON 整理成工作台能直接用的结构。

    only_stock=True（默认）只保留「在售 + 有库存」的组合：没货的花色 / 尺码
    不会出现在勾选列表里，生成的明细也只有有货的组合，避免上架后缺货发不出。
    有的店铺库存不同步，界面上可以关掉这个过滤看全量。

    with_images=False（默认）不解析主图 / 详情图：这两个环节改为在
    主图工坊、详情页工坊手动上传，识别时就不用再去翻详情 HTML，快一点。
    """
    ci = datas.get("goods_common_info") or {}
    gi = datas.get("goods_info") or {}
    oi = datas.get("other_info") or {}      # 有时返回 null
    spec_list = datas.get("spec_list_new") or []

    size_key, color_key = _split_dims(spec_list)

    def build(only_stock):
        colors, specs, skus = [], [], []
        seen_c, seen_s = set(), set()
        hid_c, hid_s = [], []
        for it in spec_list:
            v = (it or {}).get("spec_value") or {}
            sp = v.get("goods_spec") or {}
            color = ((sp.get(color_key) or {}).get("spec_name") or "").strip() if color_key else ""
            spec = ((sp.get(size_key) or {}).get("spec_name") or "").strip() if size_key else ""
            stock = _stock(v)
            if only_stock and (not _state_ok(v) or stock <= 0):
                # 记录被藏起来的花色 / 尺码，前端用来提示“过滤了多少”
                if color and color not in hid_c:
                    hid_c.append(color)
                if spec and spec not in hid_s:
                    hid_s.append(spec)
                continue
            if color and color not in seen_c:
                seen_c.add(color)
                colors.append({"name": color, "image": v.get("goods_images") or ""})
            if spec and spec not in seen_s:
                seen_s.add(spec)
                specs.append(spec)
            skus.append({
                "color": color,
                "spec": spec,
                "cost": float(v.get("goods_price") or 0),
                "weight": float(v.get("goods_weight") or 0),
                "stock": stock,
                "sku_id": str(v.get("goods_id") or ""),
                "image": v.get("goods_images") or "",
            })
        # 藏掉的颜色里，如果别的尺码有货就不算“整色无货”
        hid_c = [c for c in hid_c if c not in seen_c]
        hid_s = [s for s in hid_s if s not in seen_s]
        return colors, specs, skus, hid_c, hid_s

    colors, specs, skus, hid_c, hid_s = build(only_stock=bool(only_stock))
    fallback = False
    if only_stock and not skus and spec_list:
        # 整款都显示无货（有的店铺库存不同步），退回全量，别让用户没法操作
        colors, specs, skus, hid_c, hid_s = build(only_stock=False)
        fallback = True

    stats = {
        "total": len(spec_list),
        "in_stock": len(skus) if (only_stock and not fallback) else 0,
        "hidden": (len(spec_list) - len(skus)) if (only_stock and not fallback) else 0,
        "hidden_colors": hid_c,
        "hidden_specs": hid_s,
        "only_stock": bool(only_stock) and not fallback,
        "fallback": fallback,        # True = 整款无货，被迫按全量展示
    }

    # 店铺名不在 other_info 里，而是挂在每个 SKU 的 spec_value 上
    store = (datas.get("store_name") or oi.get("store_name") or "").strip()
    if not store:
        for it in spec_list:
            v = (it or {}).get("spec_value") or {}
            if v.get("store_name"):
                store = str(v["store_name"]).strip()
                break
    brand = (datas.get("brand_name") or oi.get("brand_name") or ci.get("brand_name") or "").strip()
    name = (ci.get("goods_name") or gi.get("goods_name") or "").strip()
    # goods_name 有时会带上尺码/颜色尾巴，去掉
    for extra in specs + [c["name"] for c in colors]:
        if extra and name.endswith(extra):
            name = name[: -len(extra)].strip()
    name = re.sub(r"\s{2,}", " ", name)

    cat = (ci.get("gc_id_2_name") or ci.get("gc_id_3_name") or ci.get("gc_id_1_name") or "").strip()
    cat_norm = cats.normalize(cat) if cat else ""

    prices = [s["cost"] for s in skus if s["cost"] > 0]
    mains, details = _collect_images(datas) if with_images else ([], [])
    return {
        "goods_id": str(ci.get("goods_common_id") or gid or ""),
        "sku_goods_id": str(gi.get("goods_id") or gid or ""),
        "url": f"https://www.zhaoyuantou.com/merchandise/{gid}" if gid else "",
        "store_name": store,
        "brand": brand,
        "name": name,
        "category": cat_norm or cat,
        "category_raw": cat,
        "category_known": bool(cat_norm) and cats.is_known(cat_norm),
        "colors": colors,
        "specs": specs,
        "skus": skus,
        "stats": stats,
        "price_min": min(prices) if prices else 0,
        "price_max": max(prices) if prices else 0,
        "image": _abs(ci.get("goods_images")) or _abs(gi.get("goods_images"))
                 or (skus[0]["image"] if skus else ""),
        "main_images": mains,          # 主图（原图，多为 1440×1440）
        "detail_images": details,      # 详情页长图（多为 790 宽）
        "detail_groups": _group_detail(details, colors),
        "attrs": _parse_attrs(ci.get("goods_attr")),
    }


def _abs(u):
    """接口里图片有时是相对路径，补成完整地址。"""
    u = (u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return "https://osss.fangzhifu.com" + u
    return u


def _collect_images(datas):
    """从接口 JSON 里取出主图和详情图（都是完整 URL，去重保序）。"""
    ci = datas.get("goods_common_info") or {}
    gi = datas.get("goods_info") or {}

    mains = []
    for u in (gi.get("goods_images_list") or []):
        u = _abs(u)
        if u and u not in mains:
            mains.append(u)
    if not mains:                       # 老接口只给一张主图
        u = _abs(gi.get("goods_images") or ci.get("goods_images"))
        if u:
            mains.append(u)

    body = gi.get("goods_body") or ci.get("goods_desc") or ""
    details = []
    for u in re.findall(r"""<img[^>]+src=["']([^"']+)["']""", body, re.I):
        u = _abs(u)
        if u and u not in details and not u.startswith("data:"):
            details.append(u)
    return mains, details


def _group_detail(urls, colors):
    """详情图按花色分组：有些店铺的详情图放在以花色命名的目录里，能对上的就归组。"""
    if not urls or not colors:
        return {}
    from urllib.parse import unquote
    groups = {}
    for c in colors:
        nm = (c.get("name") or "").strip()
        if len(nm) < 2:
            continue
        hit = [u for u in urls if nm in unquote(u)]
        if hit:
            groups[nm] = hit
    return groups


def download_images(items, dest_dir, workers=4):
    """并发下载图片到 dest_dir。

    items: [(url, 文件名前缀)] 或 [url]；返回 [{"url","name","w","h"}]，失败的跳过。
    主图走 OSS 直链（没有 WAF），不需要浏览器。
    """
    from concurrent.futures import ThreadPoolExecutor
    from io import BytesIO

    import requests
    from PIL import Image

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": UA, "Referer": "https://www.zhaoyuantou.com/"}
    out = []

    def one(args):
        idx, url = args
        try:
            r = requests.get(url, headers=headers, timeout=30)
            if r.status_code != 200 or not r.content:
                return None
            im = Image.open(BytesIO(r.content))
            im.load()
            ext = (Path(url.split("?")[0]).suffix or ".jpg").lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                ext = ".jpg"
            name = f"{int(time.time()*1000)}_{idx}{ext}"
            (dest_dir / name).write_bytes(r.content)
            return {"url": url, "name": name, "w": im.width, "h": im.height}
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(one, list(enumerate(items))):
            if r:
                out.append(r)
    return out


def _parse_attrs(raw):
    """goods_attr 是个 JSON 字符串：[{name,value}]，只留填了值的。"""
    out = {}
    try:
        for a in json.loads(raw or "[]"):
            n, v = (a.get("name") or "").strip(), (a.get("value") or "").strip()
            if n and v:
                out[n] = v
    except Exception:
        pass
    return out


def supplier_name_from_store(store):
    """店铺名 -> 供货商名（去掉“家居/旗舰店”这类后缀，保留品牌感）。"""
    s = (store or "").strip()
    for suf in _STORE_SUFFIX:
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
            break
    return s or store


def fetch(link, only_stock=True, with_images=False):
    """对外入口：链接 -> 结构化商品信息（默认不抓图，图片走手动上传）。"""
    gid = parse_goods_id(link)
    if not gid:
        raise ValueError("链接里没找到商品 ID，请粘贴形如 /merchandise/193915604 的地址")
    datas = _load_cache(gid)
    cached = datas is not None
    if not cached:
        datas = fetch_raw(gid)
        _save_cache(gid, datas)
    info = parse(datas, gid, only_stock=only_stock, with_images=with_images)
    info["cached"] = cached
    return info
