# -*- coding: utf-8 -*-
"""详情页引擎：790 宽长图 + 同版式 HTML 预览

模块顺序：品牌头 -> 主图 -> 三条卖点 -> 产品参数 -> 尺寸表 -> 细节图 -> 洗涤说明 -> 品牌页脚
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from .imaging import (fit_into, font, gradient, hx, lighten, load_product, darken,
                      paste_center, resolve_theme, text_w, wrap, wrap_balanced,
                      draw_tracked, _ic)

W = 790
PAD = 46


def _kicker(d, y, text, th, size=22):
    f = font(size, True)
    draw_tracked(d, (PAD, y), text, f, th["accent"], 6)
    return y + size + 18


def _title(d, y, text, th, size=42):
    f = font(size, True)
    for ln in wrap_balanced(d, text, f, W - PAD * 2, 2):
        d.text((PAD, y), ln, font=f, fill=th["text"])
        y += int(size * 1.28)
    d.rounded_rectangle([PAD, y + 6, PAD + 64, y + 12], 3, fill=th["accent"])
    return y + 34


def stitch_only(spec):
    """只把原详情图按 790 宽依次接下，不套模板（内容跟原链接一致）。"""
    paths = [x for x in (spec.get("detail_paths") or []) if Path(x).exists()]
    if not paths:
        raise ValueError("没有可拼接的详情图，先从链接导入或上传")
    ims = []
    for x in paths:
        im = Image.open(x).convert("RGB")
        if im.width != W:
            im = im.resize((W, max(1, round(im.height * W / im.width))), Image.LANCZOS)
        ims.append(im)
    canvas = Image.new("RGB", (W, sum(i.height for i in ims)), (255, 255, 255))
    y = 0
    for im in ims:
        canvas.paste(im, (0, y))
        y += im.height
    return canvas


def render_detail(spec):
    """spec: {product:{...}, product_path, scene_path, detail_paths[], theme, mode}"""
    if spec.get("mode") == "stitch":
        return stitch_only(spec)
    from . import compliance
    p, _ = compliance.sanitize_product(spec.get("product") or {})
    spec = dict(spec, product=p)
    base_img = None
    if spec.get("product_path"):
        base_img, _ = load_product(spec["product_path"], do_cut=spec.get("cut", True))
    th = resolve_theme(spec, base_img)

    HMAX = 7000
    canvas = Image.new("RGBA", (W, HMAX), (255, 255, 255, 255))
    d = ImageDraw.Draw(canvas)
    brand = spec.get("brand") or "宜爱家"
    prefix = spec.get("brand_prefix") or "YAJ"
    slogan = spec.get("brand_slogan") or ""
    y = 0

    # ---------------- 1 品牌头
    hh = 210
    head = gradient((W, hh), th["bg2"], th["bg1"]).convert("RGBA")
    canvas.paste(head, (0, 0))
    hd = ImageDraw.Draw(canvas)
    bf = font(52, True)
    hd.text((PAD, 60), brand, font=bf, fill=th["text"])
    hd.text((PAD + text_w(hd, brand, bf) + 16, 82), prefix, font=font(24, True), fill=th["accent"])
    if slogan:
        hd.text((PAD, 132), slogan, font=font(24, False), fill=th["sub"])
    hd.text((W - PAD - text_w(hd, "唯品会 · 品质家纺", font(22, False)), 148),
            "唯品会 · 品质家纺", font=font(22, False), fill=th["sub"])
    y = hh

    # ---------------- 2 主图
    if base_img is not None:
        hero_h = 700
        canvas.paste(Image.new("RGB", (W, hero_h), (255, 255, 255)), (0, y))
        im = fit_into(base_img, W - 120, hero_h - 70)
        if im.mode != "RGBA":       # alpha_composite 只吃 RGBA，否则 images do not match
            im = im.convert("RGBA")
        canvas.alpha_composite(im, ((W - im.width) // 2, y + (hero_h - im.height) // 2))
        y += hero_h

    # ---------------- 3 三条卖点
    points = [x for x in (p.get("points") or []) if x]
    if points:
        y += 24
        canvas.paste(Image.new("RGB", (W, 8), hx("#F4F1EB")), (0, y))
        y += 44
        for i, pt in enumerate(points[:3]):
            num = f"0{i + 1}"
            nf = font(30, True)
            d.text((PAD, y), num, font=nf, fill=th["accent"])
            d.line([PAD + 58, y + 12, PAD + 58, y + 118], fill=hx("#EEE8DE"), width=2)
            tf = font(34, True)
            d.text((PAD + 84, y - 2), pt, font=tf, fill=th["text"])
            desc = (p.get("point_descs") or {})
            sub = desc.get(str(i)) if isinstance(desc, dict) else None
            if sub:
                y2 = y + 50
                for ln in wrap_balanced(d, sub, font(24, False), W - PAD * 2 - 84, 3):
                    d.text((PAD + 84, y2), ln, font=font(24, False), fill=th["sub"])
                    y2 += 34
                y = y2 + 18
            else:
                y += 84
        y += 16

    # ---------------- 4 参数表
    rows = [r for r in (p.get("spec_table") or []) if r and r[0]]
    if rows:
        y = _kicker(d, y + 26, "PRODUCT SPEC", th)
        y = _title(d, y, "产品参数", th)
        rh = 62
        for i, r in enumerate(rows):
            if i % 2 == 0:
                d.rounded_rectangle([PAD, y, W - PAD, y + rh], 8, fill=hx("#FAF8F4"))
            d.text((PAD + 20, y + 17), str(r[0]), font=font(25, False), fill=th["sub"])
            val = str(r[1]) if len(r) > 1 else ""
            vf = font(25, True)
            vx = W - PAD - 20 - text_w(d, val, vf)
            d.text((vx, y + 17), val, font=vf, fill=th["text"])
            y += rh + 4
        y += 30

    # ---------------- 5 尺寸表
    table = [r for r in (p.get("size_table") or []) if r and any(str(c).strip() for c in r)]
    if len(table) > 1:
        y = _kicker(d, y + 10, "SIZE GUIDE", th)
        y = _title(d, y, "规格尺寸", th)
        cols = len(table[0])
        cw = (W - PAD * 2) / cols
        rh = 58
        d.rounded_rectangle([PAD, y, W - PAD, y + rh], 10, fill=th["accent"])
        for j, cell in enumerate(table[0]):
            t = str(cell)
            d.text((PAD + cw * j + (cw - text_w(d, t, font(24, True))) / 2, y + 15),
                   t, font=font(24, True), fill=(255, 255, 255))
        y += rh
        for i, row in enumerate(table[1:]):
            if i % 2 == 1:
                d.rectangle([PAD, y, W - PAD, y + rh], fill=hx("#FAF8F4"))
            for j, cell in enumerate(row[:cols]):
                t = str(cell)
                d.text((PAD + cw * j + (cw - text_w(d, t, font(23, False))) / 2, y + 16),
                       t, font=font(23, False), fill=th["text"])
            y += rh
        y += 34

    # ---------------- 6 细节图（原详情长图按 790 宽等比接上，不裁不压）
    for dp in spec.get("detail_paths") or []:
        if not Path(dp).exists():
            continue
        im = Image.open(dp).convert("RGB")
        if im.width != W:
            im = im.resize((W, max(1, round(im.height * W / im.width))), Image.LANCZOS)
        # 画布按需加长：详情长图动辄 1500+ 高，16 张就远超初始 7000
        if y + im.height > canvas.height:
            grow = max(y + im.height, canvas.height * 2)
            bigger = Image.new("RGBA", (W, grow), (255, 255, 255, 255))
            bigger.paste(canvas, (0, 0))
            canvas = bigger
            d = ImageDraw.Draw(canvas)
        canvas.paste(im, (0, y))
        y += im.height

    # ---------------- 7 洗涤说明
    wash = (p.get("wash") or "").strip()
    if wash:
        y += 30
        y = _kicker(d, y, "CARE", th)
        y = _title(d, y, "洗涤与保养", th)
        items = [s.strip() for s in wash.replace("；", "，").split("，") if s.strip()][:4]
        bw = (W - PAD * 2 - 24) / 2
        bh = 96
        for i, it in enumerate(items):
            col, row = i % 2, i // 2
            x0 = PAD + col * (bw + 24)
            y0 = y + row * (bh + 16)
            d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], 12, fill=hx("#FAF8F4"))
            d.ellipse([x0 + 18, y0 + 34, x0 + 46, y0 + 62], outline=th["accent"], width=2)
            d.text((x0 + 27, y0 + 37), str(i + 1), font=font(18, True), fill=th["accent"])
            lines = wrap_balanced(d, it, font(23, False), bw - 90, 2)
            yy = y0 + (bh - len(lines) * 32) / 2 - 2
            for ln in lines:
                d.text((x0 + 60, yy), ln, font=font(23, False), fill=th["text"])
                yy += 32
        y += ((len(items) + 1) // 2) * (bh + 16) + 30

    # ---------------- 8 页脚
    y += 26
    fh = 190
    canvas.paste(Image.new("RGB", (W, fh), _ic(darken(th["accent"], 0.55)) if not th["dark"] else hx("#141317")), (0, y))
    fd = ImageDraw.Draw(canvas)
    fd.text((PAD, y + 44), brand, font=font(40, True), fill=(255, 255, 255))
    fd.text((PAD, y + 104), "酒店家纺 · 源头工厂直供 · 支持一件代发", font=font(22, False), fill=(255, 255, 255, 190))
    fd.text((W - PAD - text_w(fd, prefix, font(26, True)), y + 52), prefix,
            font=font(26, True), fill=(255, 255, 255, 160))
    y += fh

    out = canvas.crop((0, 0, W, min(y, canvas.height))).convert("RGB")
    return out


def detail_html(spec, asset_urls=None):
    """同版式的 HTML 预览，方便在浏览器里看/截图。"""
    from . import compliance
    p, _ = compliance.sanitize_product(spec.get("product") or {})
    spec = dict(spec, product=p)
    asset_urls = asset_urls or {}
    th = spec.get("_theme_hex") or dict(text="#2A2119", sub="#7A6850", accent="#B08A5A",
                                       bg1="#FEFBF5", bg2="#F1E3CD")
    brand = spec.get("brand") or "宜爱家"
    prefix = spec.get("brand_prefix") or "YAJ"
    slogan = spec.get("brand_slogan") or ""
    hero = asset_urls.get("product", "")
    points = [x for x in (p.get("points") or []) if x]
    rows = [r for r in (p.get("spec_table") or []) if r and r[0]]
    table = [r for r in (p.get("size_table") or []) if r and any(str(c).strip() for c in r)]
    wash = [s.strip() for s in (p.get("wash") or "").replace("；", "，").split("，") if s.strip()][:4]

    def esc(s):
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    h = []
    h.append(f"""<div class="dp" style="--t:{th['text']};--s:{th['sub']};--a:{th['accent']};--b1:{th['bg1']};--b2:{th['bg2']}">
<div class="head"><div class="bh"><b>{esc(brand)}</b><i>{esc(prefix)}</i></div>
<div class="sl">{esc(slogan)}</div><div class="vp">唯品会 · 品质家纺</div></div>""")
    if hero:
        h.append(f'<div class="hero"><img src="{hero}"></div>')
    if points:
        h.append('<div class="sec pts">')
        for i, pt in enumerate(points[:3]):
            h.append(f'<div class="pt"><span class="no">0{i+1}</span><b>{esc(pt)}</b></div>')
        h.append('</div>')
    if rows:
        h.append('<div class="sec"><div class="kick">PRODUCT SPEC</div><h3>产品参数</h3><div class="tb">')
        for r in rows:
            v = str(r[1]) if len(r) > 1 else ""
            h.append(f'<div class="tr"><span>{esc(r[0])}</span><b>{esc(v)}</b></div>')
        h.append('</div></div>')
    if len(table) > 1:
        h.append('<div class="sec"><div class="kick">SIZE GUIDE</div><h3>规格尺寸</h3><table class="grid"><tr>')
        for c in table[0]:
            h.append(f'<th>{esc(c)}</th>')
        h.append('</tr>')
        for row in table[1:]:
            h.append('<tr>' + ''.join(f'<td>{esc(c)}</td>' for c in row) + '</tr>')
        h.append('</table></div>')
    for u in asset_urls.get("details", []):
        h.append(f'<img class="full" src="{u}">')
    if wash:
        h.append('<div class="sec"><div class="kick">CARE</div><h3>洗涤与保养</h3><div class="wash">')
        for i, it in enumerate(wash):
            h.append(f'<div class="wi"><i>{i+1}</i><span>{esc(it)}</span></div>')
        h.append('</div></div>')
    h.append(f'<div class="foot"><b>{esc(brand)}</b><div>酒店家纺 · 源头工厂直供 · 支持一件代发</div></div>')
    h.append('</div>')
    return "".join(h)
