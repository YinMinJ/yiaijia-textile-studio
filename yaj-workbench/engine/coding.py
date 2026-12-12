# -*- coding: utf-8 -*-
"""编码引擎：款号 / 货号 / 条形码

规则（按老板给的口径）：
  款号   YAJ-供货商简称-序号            例：YAJ-RY-1
  货号   YAJ-供货商简称-序号-花色首字母  例：YAJ-RY-1-FGYT（复古樱桃）
  条形码 YAJ + 年月日(6) + 当日4位流水    例：YAJ2611100001
"""
import re
from datetime import datetime

from pypinyin import lazy_pinyin, Style

from . import db

HAN = re.compile(r"[\u4e00-\u9fff]")


def pinyin_initials(text, limit=None):
    """取中文拼音首字母；字母数字原样保留。复古樱桃 -> FGYT"""
    out = []
    for ch in (text or ""):
        if HAN.match(ch):
            py = lazy_pinyin(ch, style=Style.FIRST_LETTER)
            if py and py[0]:
                out.append(py[0][0].upper())
        elif ch.isalnum():
            out.append(ch.upper())
    s = "".join(out)
    return s[:limit] if limit else s


def supplier_code(name):
    """供货商简称。纯字母直接用；中文取拼音首字母（最长 3 位）。如一 -> RY"""
    name = (name or "").strip()
    if re.fullmatch(r"[A-Za-z]{1,6}", name):
        return name.upper()
    return pinyin_initials(name, 3) or "SP"


def next_barcode_seq(prefix, date_str):
    """当天流水号：扫描库内已用条码，取最大后 +1（从 1 开始）。"""
    head = f"{prefix}{date_str}"
    mx = 0
    with db.conn() as c:
        for r in c.execute("SELECT barcode FROM skus WHERE barcode LIKE ?", (head + "%",)):
            tail = r["barcode"][len(head):]
            if tail.isdigit():
                mx = max(mx, int(tail))
    return mx + 1


def build_skus(style_no, colors_specs, settings, start_barcode=None, existing=None):
    """批量生成明细行编码。

    货号规则：同花色共用同一个货号（不同规格只是条码不同），
    只有"两个不同花色撞了同一个首字母缩写"时才加序号区分。
    """
    from .pricing import compute

    prefix = settings.get("brand_prefix", "YAJ")
    date_str = datetime.now().strftime("%y%m%d")
    seq = start_barcode if start_barcode is not None else next_barcode_seq(prefix, date_str)

    # item_no -> 花色，用于判断缩写是否被别的花色占用
    used = dict(existing or {})
    out = []
    for row in colors_specs:
        color = (row.get("color_name") or "").strip()
        abbr = pinyin_initials(color, 4) or "A"
        item = f"{style_no}-{abbr}"
        n = 2
        while item in used and used[item] != color:
            item = f"{style_no}-{abbr}{n}"
            n += 1
        used[item] = color

        cost = float(row.get("cost") or 0)
        p = compute(cost, settings, row.get("category"))
        out.append({
            "item_no": item,
            "barcode": f"{prefix}{date_str}{seq:04d}",
            "color_name": color,
            "spec": (row.get("spec") or "").strip(),
            "cost": cost,
            "weight_g": row.get("weight_g") or 0,
            **p,
        })
        seq += 1
    return out


def preview(supplier_id, count=1):
    """给前端显示"下一个款号/条码"。"""
    settings = db.get_settings()
    sup = db.get_supplier(supplier_id)
    if not sup:
        return {}
    seq_no = db.next_style_seq(supplier_id)
    return {
        "style_no": f"{settings['brand_prefix']}-{sup['code']}-{seq_no}",
        "barcode": f"{settings['brand_prefix']}{datetime.now().strftime('%y%m%d')}"
                   f"{next_barcode_seq(settings['brand_prefix'], datetime.now().strftime('%y%m%d')):04d}",
    }
