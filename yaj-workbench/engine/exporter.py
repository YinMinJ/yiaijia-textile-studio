# -*- coding: utf-8 -*-
"""上架表导出：把工作台里的商品/明细写进唯品会「商品资料」模板（.xls）

做法：复制你给的模板 -> 清掉旧数据行 -> 按表头名定位列写入 -> 另存新文件。
模板里的「商品类目表」「填写说明」等 sheet 原样保留。
"""
import datetime
import os
import re
from pathlib import Path

import xlrd
from xlutils.filter import XLWTWriter, XLRDReader, process

from . import categories as cats

def _default_template_dir():
    """导出目录：环境变量 WB_TEMPLATE_DIR 优先；Windows 沿用老路径，服务器落到项目内 templates。"""
    env = os.environ.get("WB_TEMPLATE_DIR")
    if env:
        return Path(env)
    if os.name == "nt":
        return Path(r"D:\宜爱家\唯品会-宜爱家")
    return Path(__file__).resolve().parent.parent / "templates"


TEMPLATE_DIR = _default_template_dir()

# 表头 -> 内部字段
COLMAP = {
    "品牌名称": "brand", "款号": "style_no", "货号": "item_no", "条形码": "barcode",
    "商品名称": "name", "副标题": "subtitle", "核心描述": "core_desc", "商品类目": "category",
    "标准尺码": "size_std", "自定义尺码": "spec", "标准颜色": "color_std", "自定义颜色": "color_name",
    "成本价": "cost", "重量（kg）": "weight_kg",
    "唯品价": "supply", "活动价": "activity", "净利润": "profit", "市场价": "market",
    "商品类别": "kind", "产地": "origin",
    "配件备注": "accessory", "售后说明": "after_sale", "重量(g)": "weight_g", "毛重(g)": "gross_weight",
    "是否易碎品": "fragile", "是否大件": "bulky", "是否贵重品": "valuable", "是否美妆": "beauty",
    "洗涤说明": "wash", "关键字": "keywords", "特点描述": "features", "是否原箱发货": "ship_box",
    "带包装长": "pack_l", "带包装宽": "pack_w", "带包装高": "pack_h", "带包装重量": "pack_weight",
}
# 价格四列与模板里的单元格公式一一对应（数值口径见 engine/pricing.py）：
#   重量（kg）= 重量(g)/1000    唯品价 = 成本价 × 2
#   活动价 = 唯品价 × 0.79      净利润 = 活动价 × 0.7 − 成本价
#   市场价 = ROUND(唯品价 ÷ 0.6, 0)

_REQUIRED = ["款号", "货号", "条形码", "商品名称", "商品类目", "商品名称"]

# 上架表命名：宜爱家-批量新增商品资料-月.日（当天日期）
NAME_STEM = "宜爱家-批量新增商品资料"

# 副标题默认卖点：商品没填副标题时用它兜底（只写体感卖点，不做绝对化/功能宣称）
DEFAULT_SUBTITLE = "不易褪色不易起球"


def date_stem(today=None):
    """当天月日，如 11.10（不补零，和平时手工命名一致）。"""
    d = today or datetime.date.today()
    return f"{d.month}.{d.day}"


def unique_path(out_dir, stem, ext=".xls"):
    """同名文件已存在就依次加 (1)、(2)…，例如
    宜爱家-批量新增商品资料-11.10.xls → …-11.10(1).xls → …-11.10(2).xls"""
    out_dir = Path(out_dir)
    p = out_dir / f"{stem}{ext}"
    n = 1
    while p.exists():
        p = out_dir / f"{stem}({n}){ext}"
        n += 1
    return p


def _exported_paths():
    """已经导出过的成品不能再当模板用（会带着旧数据行）。"""
    try:
        from . import db
        with db.conn() as c:
            return {r["path"] for r in c.execute("SELECT path FROM exports")}
    except Exception:
        return set()


def find_template(settings=None):
    p = (settings or {}).get("template_path") or ""
    if p and Path(p).exists():
        return Path(p)
    done = _exported_paths()
    files = [f for f in TEMPLATE_DIR.glob("宜爱家-批量新增商品资料-*.xls")
             if str(f) not in done and str(f.resolve()) not in done]
    files.sort(key=lambda f: f.stat().st_mtime)
    return files[-1] if files else None


def build_rows(products, settings):
    """把商品 + SKU 摊平成模板行。一行 = 一个 SKU。"""
    brand = settings.get("brand_name", "宜爱家")
    # 表单里没有重量/包装字段，统一走「设置」里的默认值（没设就按 0.5kg + 70×46×40cm/3kg）
    dft_wt = float(settings.get("default_weight_kg") or 0.5)   # 单件重量(kg) -> N 列
    dft_pl = int(float(settings.get("default_pack_l") or 0))    # 带包装长(mm)
    dft_pw = int(float(settings.get("default_pack_w") or 0))    # 带包装宽(mm)
    dft_ph = int(float(settings.get("default_pack_h") or 0))    # 带包装高(mm)
    dft_pwt = int(float(settings.get("default_pack_weight") or 0))  # 带包装重量(g)
    rows, warnings = [], []
    for p in products:
        if not p.get("skus"):
            warnings.append(f"{p.get('style_no')} 没有明细行，已跳过")
            continue
        for s in p["skus"]:
            row = {
                "brand": brand,
                "style_no": p["style_no"],
                "item_no": s["item_no"],
                "barcode": s["barcode"],
                "name": p.get("name", ""),
                "subtitle": p.get("subtitle") or DEFAULT_SUBTITLE,
                "core_desc": p.get("core_desc") or p.get("subtitle") or DEFAULT_SUBTITLE,
                "category": cats.normalize(p.get("category", "")),
                "size_std": p.get("size_std") or "其他",
                "spec": s.get("spec") or "",
                "color_std": p.get("color_std") or "其他颜色",
                "color_name": s.get("color_name") or "",
                "cost": round(float(s.get("cost") or 0), 2),
                "supply": round(float(s.get("supply") or 0), 2),
                "activity": round(float(s.get("activity") or 0), 2),
                "profit": round(float(s.get("profit") or 0), 2),
                "market": int(round(float(s.get("market") or 0))),
                "weight_kg": round(float(s.get("weight_g") or p.get("weight_g") or 0) / 1000, 2)
                             or dft_wt,
                "kind": "普通商品",
                "origin": "中国",
                "accessory": "无配件",
                "after_sale": "承诺国家三包政策，7天无理由退换",
                "weight_g": int(float(s.get("weight_g") or p.get("weight_g") or 0))
                            or int(dft_wt * 1000),
                "gross_weight": "",
                "fragile": "否",
                "bulky": "是",
                "valuable": "否",
                "beauty": "否",
                "wash": p.get("wash", ""),
                "keywords": p.get("keywords", ""),
                "features": p.get("core_desc", "") or p.get("subtitle", ""),
                "ship_box": "是",
                "pack_l": int(float(p.get("pack_l") or 0)) or dft_pl,
                "pack_w": int(float(p.get("pack_w") or 0)) or dft_pw,
                "pack_h": int(float(p.get("pack_h") or 0)) or dft_ph,
                "pack_weight": int(float(p.get("pack_weight") or 0)) or dft_pwt,
            }
            # 必填校验
            for k in ("name", "category"):
                if not row.get(k):
                    warnings.append(f"{row['item_no']} 缺少{'商品名称' if k=='name' else '商品类目'}")
            if not row["barcode"]:
                warnings.append(f"{row['item_no']} 缺少条形码")
            rows.append(row)
    return rows, warnings


def export(products, settings, out_dir=None):
    tpl = find_template(settings)
    if not tpl:
        raise FileNotFoundError("没找到唯品会模板：宜爱家-批量新增商品资料-*.xls")

    # 上架表是最后一道关：文案里的极限词/功能宣称词（A类、抑菌、除螨…）写进去会被驳回
    from . import compliance
    clean, cwarn = [], []
    for p in products:
        cp, hits = compliance.sanitize_product(p)
        if hits:
            ws = []
            for h in hits:
                if h["word"] not in ws:
                    ws.append(h["word"])
            cwarn.append(f"{p.get('style_no') or ''}：已自动规避 {'、'.join(ws[:8])}")
        clean.append(cp)
    products = clean

    rb = xlrd.open_workbook(str(tpl), formatting_info=True)
    sh = rb.sheet_by_index(0)
    headers = [str(sh.cell_value(0, c)).strip() for c in range(sh.ncols)]

    # 表头 -> 列号
    col_of = {}
    for i, h in enumerate(headers):
        key = COLMAP.get(h)
        if key:
            col_of[key] = i

    # 唯品会模板里「重量（kg）/唯品价/活动价/净利润」这 4 列的表头是空的（空单元格或公式），
    # 按表头找不到列，价格就全写不进去。认准模板长相后按固定列位兜底：
    #   成本价(12) → 重量kg(13) 唯品价(14) 活动价(15) 净利润(16) → 市场价(17)
    if len(headers) > 17 and headers[0] == "品牌名称" and headers[12] == "成本价":
        for i, key in ((13, "weight_kg"), (14, "supply"), (15, "activity"),
                       (16, "profit"), (17, "market")):
            if i < len(headers) and not headers[i]:
                col_of.setdefault(key, i)

    missing = [h for h in ("唯品价", "活动价", "净利润", "市场价", "重量（kg）")
               if COLMAP[h] not in col_of]

    rows, warnings = build_rows(products, settings)
    if missing:
        warnings.insert(0, "模板缺少列：" + "、".join(missing) + "（这几列不会写入）")

    # 与 xlutils.copy 使用同一套复制流程，并保留原 XF -> xlwt 样式的完整映射。
    # 清空、写入数据都只改内容，不能用统一字体/对齐/换行覆盖模板。
    writer = XLWTWriter()
    process(XLRDReader(rb, Path(tpl).name), writer)
    wb = writer.output[0][1]
    ws = wb.get_sheet(0)
    styles = writer.style_list

    # xlutils 仅在访问到单元格时复制列信息，空白区域列宽会遗漏；
    # STANDARDWIDTH 又会被取整，故将每个 sheet 的实际列宽完整保留。
    for sheet_index in range(rb.nsheets):
        source_sheet = rb.sheet_by_index(sheet_index)
        target_sheet = wb.get_sheet(sheet_index)
        if source_sheet.defcolwidth is not None:
            target_sheet.col_default_width = source_sheet.defcolwidth
        for c in range(256):
            target_col = target_sheet.col(c)
            source_col = source_sheet.colinfo_map.get(c)
            target_col.width = source_sheet.computed_column_width(c)
            if source_col is not None:
                target_col.hidden = source_col.hidden
                target_col.level = source_col.outline_level
                target_col.collapse = source_col.collapsed
                target_col.set_style(styles[source_col.xf_index])

    # xlutils 的复制器沿用颜色索引；同时保留模板自定义调色板的实际 RGB。
    for index, rgb in rb.colour_map.items():
        if 8 <= index <= 63 and rgb is not None:
            wb.set_colour_RGB(index, *rgb)

    # 清空模板旧数据时，每个单元格仍使用它原来的字体、边框、数值格式等。
    for r in range(1, sh.nrows):
        for c in range(sh.ncols):
            ws.write(r, c, "", styles[sh.cell_xf_index(r, c)])

    sample_row = 1  # 第 2 行是模板正文示例行；扩展行按它逐列继承格式。
    writer.rdsheet = sh
    writer.wtsheet = ws
    for i, data in enumerate(rows):
        r = 1 + i
        source_row = r if r < sh.nrows else sample_row
        if r >= sh.nrows:
            # row() 同时复制行高、隐藏/分组、默认行样式及上下留白等选项。
            writer.row(sample_row, r)
            for c in range(sh.ncols):
                ws.write(r, c, "", styles[sh.cell_xf_index(sample_row, c)])
        for field, c in col_of.items():
            v = data.get(field, "")
            if v is None:
                v = ""
            ws.write(r, c, v, styles[sh.cell_xf_index(source_row, c)])

    out_dir = Path(out_dir) if out_dir else TEMPLATE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    target = unique_path(out_dir, NAME_STEM + "-" + date_stem())
    wb.save(str(target))

    return {
        "path": str(target),
        "filename": target.name,
        "template": str(tpl),
        "rows": len(rows),
        "columns": len(col_of),
        "warnings": (cwarn + warnings)[:50],
    }
