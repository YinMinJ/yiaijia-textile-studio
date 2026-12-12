# -*- coding: utf-8 -*-
"""定价清单表导出：宜爱家定价导入—扣点模式-月.日.xlsx

这份表只有 5 列，是唯品会后台上架时「导入定价」用的清单：
    条形码 / 销售价 / 扣点 / 币种 / 市场价

口径和商品资料表完全一致：
    销售价 = 唯品价（成本 × 2）
    市场价 = ROUND(唯品价 ÷ 0.6, 0)
    扣点   = 默认 30（平台扣点 30%），币种 = 默认 CNY
扣点和币种可以在「设置 → 定价清单」里改，其余按商品数据逐条填。
一个条形码一行，重复的条码自动跳过。
"""
import datetime
import os
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side

NAME_STEM = "宜爱家定价导入—扣点模式"
HEADERS = ["条形码", "销售价", "扣点", "币种", "市场价"]
WIDTHS = [24.6, 16.6, 28.1, 18.9, 24.25]
DEFAULT_DISCOUNT = 30
DEFAULT_CURRENCY = "CNY"


def date_stem(today=None):
    """当天月日，如 11.10（不补零，和商品资料表命名一致）。"""
    d = today or datetime.date.today()
    return f"{d.month}.{d.day}"


def unique_path(out_dir, stem, ext=".xlsx"):
    """重名依次加 (1)、(2)…：…-11.10.xlsx → …-11.10(1).xlsx"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"{stem}{ext}"
    n = 1
    while p.exists():
        p = out_dir / f"{stem}({n}){ext}"
        n += 1
    return p


def _num(v):
    """价格统一成数字：整数就写整数，否则留两位小数。"""
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return ""
    if f <= 0:
        return ""
    return int(round(f)) if abs(f - round(f)) < 0.005 else round(f, 2)


def build_rows(products, settings):
    """按商品明细展开成行；返回 (rows, warnings)。"""
    try:
        disc = _num(settings.get("pricing_discount")) or DEFAULT_DISCOUNT
    except Exception:
        disc = DEFAULT_DISCOUNT
    cur = (settings.get("pricing_currency") or DEFAULT_CURRENCY).strip() or DEFAULT_CURRENCY

    rows, seen, warn = [], set(), []
    missing = 0
    for p in products:
        for s in (p.get("skus") or []):
            bc = (s.get("barcode") or "").strip()
            if not bc:
                missing += 1
                continue
            if bc in seen:
                continue
            seen.add(bc)
            supply = _num(s.get("supply"))
            market = _num(s.get("market"))
            if supply == "" or market == "":
                missing += 1
                continue
            rows.append([bc, supply, disc, cur, market])
    if missing:
        warn.append("有 %d 个条码因为缺价格或条码为空被跳过，检查商品明细里的成本价" % missing)
    return rows, warn


def export(products, settings, out_dir=None):
    """写出 xlsx，返回 path / filename / rows / columns。"""
    if out_dir:
        out_dir = Path(out_dir)
    elif os.environ.get("WB_TEMPLATE_DIR"):
        out_dir = Path(os.environ["WB_TEMPLATE_DIR"])
    elif os.name == "nt":
        out_dir = Path(r"D:\宜爱家\唯品会-宜爱家")
    else:
        out_dir = Path(__file__).resolve().parent.parent / "templates"
    rows, warnings = build_rows(products, settings)

    wb = Workbook()
    ws = wb.active
    ws.title = "定价商品清单"

    head_font = Font(name="微软雅黑", size=10, bold=True)
    body_font = Font(name="微软雅黑", size=10)
    center = Alignment(horizontal="center", vertical="center")
    line = Side(style="thin", color="D9D9D9")
    border = Border(left=line, right=line, top=line, bottom=line)

    ws.append(HEADERS)
    for i, c in enumerate(ws[1], 1):
        c.font = head_font
        c.alignment = center
        c.border = border
        ws.column_dimensions[c.column_letter].width = WIDTHS[i - 1]

    for r in rows:
        ws.append(r)
        for c in ws[ws.max_row]:
            c.font = body_font
            c.alignment = center
            c.border = border

    ws.freeze_panes = "A2"

    target = unique_path(out_dir, f"{NAME_STEM}-{date_stem()}")
    wb.save(str(target))
    if not rows:
        warnings.insert(0, "没有可写的明细（商品还没算价？先在商品页保存一次）")
    return dict(path=str(target), filename=target.name, rows=len(rows),
                columns=len(HEADERS), warnings=warnings, template="定价清单模板（内置）")
