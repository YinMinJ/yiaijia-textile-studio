# -*- coding: utf-8 -*-
"""本地数据层：SQLite 存储供货商、商品(款号)、SKU(货号/条码)、素材与设置。

工作台所有数据都落在 data/workbench.db，不联网、不写注册表。
"""
import json
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
OUT_DIR = DATA_DIR / "out"
DB_PATH = DATA_DIR / "workbench.db"

# 默认设置：定价规则默认值与 10.14 模板里你现用的算法一致（成本价自动推算出各价位）
DEFAULT_SETTINGS = {
    "brand_name": "宜爱家",
    "brand_prefix": "YAJ",
    "brand_slogan": "宜爱家 · 酒店家纺",
    "supply_multiplier": 2.0,      # 裸价(供货价) = 成本价 × 2
    "supply_discount": 0.6,        # 吊牌价(市场价) = ROUND(裸价 ÷ 0.6, 0)
    "activity_rate": 0.79,         # 活动价 = 唯品价 × 0.79
    "net_rate": 0.7,               # 净利 = 活动价 × 0.7 - 成本（模板 Q 列）
    "default_weight_kg": 0.5,      # 默认单件重量(kg) -> 表里「重量（kg）」列
    "default_pack_l": 700,         # 带包装长(mm)
    "default_pack_w": 460,         # 带包装宽(mm)
    "default_pack_h": 400,         # 带包装高(mm)
    "default_pack_weight": 3000,   # 带包装重量(g)
    "market_rounding": "round",    # 吊牌价取整：round=四舍五入；ceil=向上取整(保证不超6折)
    "template_path": "",           # 空 = 自动取目录下最新模板
    "default_category": "被芯",
    "default_size_std": "其他",
    "default_color_std": "其他颜色",
    "default_wash": "30度以下机洗，不可漂白，阴凉处平摊晾干，低温熨烫，不可干洗",
    "pack_l": 700, "pack_w": 460, "pack_h": 400, "pack_weight": 3000,
    "theme": "auto",               # 主图主题：auto/cream/morandi/ink/blush/sage
    # 生图 API（对接阿里云百炼千问官方接口或 OpenAI 兼容网关）
    "ai_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "ai_key": "",
    "ai_model": "qwen-image-3.0",
    # 视觉理解模型（逐图识别真实商品素材）
    "design_vision_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "design_vision_key": "",
    "design_vision_model": "qwen3-vl-plus",
    "design_vision_api": "chat",
    # 文案与规划模型（主图/详情自动策划与文案生成）
    "text_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "text_key": "",
    "text_model": "qwen3.7-plus",
    # 定价清单表（宜爱家定价导入—扣点模式）的默认值
    "pricing_discount": 30,        # 扣点 %（平台扣 30%）
    "pricing_currency": "CNY",     # 币种
    # 服务器存储监测与超预警自动清理旧成品图策略
    "storage_auto_clean": True,
    "storage_warn_pct": 80,
    "storage_target_pct": 70,
    "storage_reserve_gb": 6.0,
    "storage_keep_latest_runs": 3,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL,              -- 供货商简称，如 RY
    contact TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id INTEGER NOT NULL,
    seq_no INTEGER NOT NULL,         -- 该供货商下的第几款
    style_no TEXT NOT NULL UNIQUE,   -- 款号 YAJ-RY-1
    name TEXT DEFAULT '',            -- 商品名称
    subtitle TEXT DEFAULT '',        -- 副标题
    core_desc TEXT DEFAULT '',       -- 核心描述
    keywords TEXT DEFAULT '',        -- 关键字
    category TEXT DEFAULT '',        -- 商品类目(三级)
    size_std TEXT DEFAULT '其他',     -- 标准尺码
    color_std TEXT DEFAULT '其他颜色',-- 标准颜色
    fabric TEXT DEFAULT '',          -- 面料/材质
    craft TEXT DEFAULT '',           -- 工艺/填充
    weight_g REAL DEFAULT 0,
    wash TEXT DEFAULT '',
    pack_l REAL DEFAULT 0, pack_w REAL DEFAULT 0, pack_h REAL DEFAULT 0, pack_weight REAL DEFAULT 0,
    main_title TEXT DEFAULT '',      -- 主图主卖点
    main_sub TEXT DEFAULT '',        -- 主图副卖点
    tags TEXT DEFAULT '[]',          -- 主图底部三个标签
    points TEXT DEFAULT '[]',        -- 详情页三条卖点
    spec_table TEXT DEFAULT '[]',    -- 详情页参数表 [[名称,值],...]
    size_table TEXT DEFAULT '[]',    -- 详情页尺寸表 [[..],..]
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (supplier_id) REFERENCES suppliers(id)
);

CREATE TABLE IF NOT EXISTS skus (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    item_no TEXT NOT NULL,           -- 货号 YAJ-RY-1-FGYT
    barcode TEXT NOT NULL UNIQUE,    -- 条形码 YAJ2611100001
    color_name TEXT DEFAULT '',      -- 花色名称
    spec TEXT DEFAULT '',            -- 规格(自定义尺码)
    cost REAL DEFAULT 0,             -- 成本价
    supply REAL DEFAULT 0,           -- 供货价
    activity REAL DEFAULT 0,         -- 活动价
    market REAL DEFAULT 0,           -- 市场价/吊牌价
    freight REAL DEFAULT 0,          -- 运费杂费
    commission REAL DEFAULT 0,       -- 平台佣金
    profit REAL DEFAULT 0,           -- 预估净利
    weight_g REAL DEFAULT 0,
    sort INTEGER DEFAULT 0,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    kind TEXT NOT NULL,              -- main 产品图 / scene 场景图 / detail 细节图
    path TEXT NOT NULL,              -- 相对 data/ 的路径
    sort INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS exports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    rows INTEGER DEFAULT 0,
    note TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
"""


def conn():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db():
    """建库建表，写入默认设置与默认供货商。"""
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with conn() as c:
        c.executescript(SCHEMA)
        columns = {r[1] for r in c.execute('PRAGMA table_info(assets)')}
        for name, definition in (('origin', "TEXT DEFAULT 'original'"),
                                 ('parent_asset_id', 'INTEGER'), ('sha256', "TEXT DEFAULT ''"),
                                 ('deleted_at', 'TEXT')):
            if name not in columns:
                c.execute('ALTER TABLE assets ADD COLUMN ' + name + ' ' + definition)
        c.execute("UPDATE assets SET origin='generated' WHERE path LIKE '%/ai_main_%' AND origin='original'")
        # 已废弃的键：佣金/运费整块移除；list_multiplier 与 category_market_rules
        # 已被「裸价=成本×2，吊牌价=裸价÷0.6」的口径取代，一并清掉
        for dead in ("commission_rate", "freight_tiers", "list_multiplier",
                     "category_market_rules"):
            c.execute("DELETE FROM settings WHERE key=?", (dead,))
        for k, v in DEFAULT_SETTINGS.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                      (k, json.dumps(v, ensure_ascii=False)))
        # 老库里「默认单件重量」存的是 0（当时留空不写），现在改成 0.5 兜底
        c.execute("UPDATE settings SET value=? WHERE key='default_weight_kg' "
                  "AND value IN ('0','0.0','\"\"','null')", (json.dumps(0.5),))
    return True


def get_settings():
    out = dict(DEFAULT_SETTINGS)
    with conn() as c:
        for row in c.execute("SELECT key,value FROM settings"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except Exception:
                out[row["key"]] = row["value"]
    return out


def save_settings(data: dict):
    with conn() as c:
        for k, v in data.items():
            if k in ("password",):
                continue
            c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (k, json.dumps(v, ensure_ascii=False)))
    return get_settings()


# ---------------- 供货商 ----------------
def list_suppliers():
    with conn() as c:
        rows = c.execute("""SELECT s.*, (SELECT COUNT(*) FROM products p WHERE p.supplier_id=s.id) AS product_count
                            FROM suppliers s ORDER BY s.id""").fetchall()
    return [dict(r) for r in rows]


def add_supplier(name, code, contact="", note=""):
    with conn() as c:
        cur = c.execute("INSERT INTO suppliers(name,code,contact,note) VALUES(?,?,?,?)",
                        (name.strip(), code.strip().upper(), contact, note))
        return cur.lastrowid


def get_supplier(sid):
    with conn() as c:
        r = c.execute("""SELECT s.*, (SELECT COUNT(*) FROM products p WHERE p.supplier_id=s.id) AS product_count
                         FROM suppliers s WHERE s.id=?""", (sid,)).fetchone()
    return dict(r) if r else None


def delete_supplier(sid):
    with conn() as c:
        r = c.execute("SELECT * FROM suppliers WHERE id=?", (sid,)).fetchone()
        if not r:
            raise LookupError("供货商不存在或已被删除")
        cnt = c.execute("SELECT COUNT(*) FROM products WHERE supplier_id=?", (sid,)).fetchone()[0]
        if cnt > 0:
            raise ValueError(f"供货商「{r['name']}」下还有 {cnt} 款已建档商品，请先在「商品库」中删除对应商品后再删除供货商")
        c.execute("DELETE FROM suppliers WHERE id=?", (sid,))
        return dict(r)


# ---------------- 商品 ----------------
def _row_product(r):
    d = dict(r)
    for k in ("tags", "points", "spec_table", "size_table"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except Exception:
            d[k] = []
    return d


def list_products():
    with conn() as c:
        rows = c.execute("""SELECT p.*, s.name AS supplier_name, s.code AS supplier_code,
                              (SELECT COUNT(*) FROM skus k WHERE k.product_id=p.id) AS sku_count,
                              (SELECT MIN(cost) FROM skus k WHERE k.product_id=p.id) AS min_cost,
                              (SELECT COUNT(*) FROM assets a WHERE a.product_id=p.id AND a.deleted_at IS NULL) AS asset_count
                            FROM products p JOIN suppliers s ON s.id=p.supplier_id
                            ORDER BY p.id DESC""").fetchall()
    return [_row_product(r) for r in rows]


def get_product(pid):
    with conn() as c:
        r = c.execute("""SELECT p.*, s.name AS supplier_name, s.code AS supplier_code
                         FROM products p JOIN suppliers s ON s.id=p.supplier_id WHERE p.id=?""", (pid,)).fetchone()
        if not r:
            return None
        d = _row_product(r)
        d["skus"] = [dict(x) for x in c.execute(
            "SELECT * FROM skus WHERE product_id=? ORDER BY sort,id", (pid,)).fetchall()]
        d["assets"] = [dict(x) for x in c.execute(
            "SELECT * FROM assets WHERE product_id=? AND deleted_at IS NULL ORDER BY kind,sort,id", (pid,)).fetchall()]
    return d


def delete_product(pid):
    with conn() as c:
        c.execute("DELETE FROM products WHERE id=?", (pid,))
    return True


# ---------------- 素材 ----------------
def add_asset(pid, kind, rel_path):
    with conn() as c:
        n = c.execute("SELECT COUNT(*) FROM assets WHERE product_id=? AND kind=?", (pid, kind)).fetchone()[0]
        origin = 'generated' if Path(rel_path).name.startswith('ai_main_') else 'original'
        cur = c.execute("INSERT INTO assets(product_id,kind,path,sort,origin) VALUES(?,?,?,?,?)", (pid, kind, rel_path, n, origin))
        return cur.lastrowid


def delete_asset(aid):
    with conn() as c:
        c.execute("UPDATE assets SET deleted_at=datetime('now') WHERE id=?", (aid,))
    return True


def public_settings(settings=None):
    """The browser needs configuration state, never stored API credentials."""
    settings = settings or get_settings()
    out = dict(settings)
    for key in list(out):
        if key.endswith('_key'):
            out[key + '_configured'] = bool(out[key])
            out[key] = ''
    return out


def record_export(path, rows=0, note=""):
    """记一笔导出，避免下次把刚生成的文件当成新模板。"""
    with conn() as c:
        c.execute("INSERT INTO exports(path,rows,note) VALUES(?,?,?)",
                  (str(path), int(rows or 0), note))
    return True


def next_style_seq(supplier_id):
    with conn() as c:
        v = c.execute("SELECT MAX(seq_no) FROM products WHERE supplier_id=?", (supplier_id,)).fetchone()[0]
    return (v or 0) + 1


def create_product(payload: dict, skus: list):
    """新建商品：写入商品头 + 明细行，编码由调用方算好后传入。"""
    with conn() as c:
        cur = c.execute("""INSERT INTO products
            (supplier_id,seq_no,style_no,name,subtitle,core_desc,keywords,category,size_std,color_std,
             fabric,craft,weight_g,wash,pack_l,pack_w,pack_h,pack_weight,main_title,main_sub,tags,points,spec_table,size_table)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            payload["supplier_id"], payload["seq_no"], payload["style_no"],
            payload.get("name", ""), payload.get("subtitle", ""), payload.get("core_desc", ""),
            payload.get("keywords", ""), payload.get("category", ""), payload.get("size_std", "其他"),
            payload.get("color_std", "其他颜色"), payload.get("fabric", ""), payload.get("craft", ""),
            payload.get("weight_g", 0) or 0, payload.get("wash", ""),
            payload.get("pack_l", 0) or 0, payload.get("pack_w", 0) or 0,
            payload.get("pack_h", 0) or 0, payload.get("pack_weight", 0) or 0,
            payload.get("main_title", ""), payload.get("main_sub", ""),
            json.dumps(payload.get("tags", []), ensure_ascii=False),
            json.dumps(payload.get("points", []), ensure_ascii=False),
            json.dumps(payload.get("spec_table", []), ensure_ascii=False),
            json.dumps(payload.get("size_table", []), ensure_ascii=False)))
        pid = cur.lastrowid
        for i, s in enumerate(skus):
            c.execute("""INSERT INTO skus(product_id,item_no,barcode,color_name,spec,cost,supply,activity,
                         market,profit,weight_g,sort)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (
                pid, s["item_no"], s["barcode"], s.get("color_name", ""), s.get("spec", ""),
                s.get("cost", 0), s.get("supply", 0), s.get("activity", 0), s.get("market", 0),
                s.get("profit", 0), s.get("weight_g", 0) or 0, i))
    return pid


def update_product(pid, payload: dict, skus: list = None):
    fields = ["name", "subtitle", "core_desc", "keywords", "category", "size_std", "color_std",
              "fabric", "craft", "weight_g", "wash", "pack_l", "pack_w", "pack_h", "pack_weight",
              "main_title", "main_sub"]
    sets, vals = [], []
    for f in fields:
        if f in payload:
            sets.append(f"{f}=?")
            vals.append(payload[f])
    for f in ("tags", "points", "spec_table", "size_table"):
        if f in payload:
            sets.append(f"{f}=?")
            vals.append(json.dumps(payload[f], ensure_ascii=False))
    with conn() as c:
        if sets:
            vals.append(pid)
            c.execute(f"UPDATE products SET {','.join(sets)},updated_at=datetime('now','localtime') WHERE id=?", vals)
        if skus is not None:
            c.execute("DELETE FROM skus WHERE product_id=?", (pid,))
            for i, s in enumerate(skus):
                c.execute("""INSERT INTO skus(product_id,item_no,barcode,color_name,spec,cost,supply,activity,
                             market,profit,weight_g,sort)
                             VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    pid, s["item_no"], s["barcode"], s.get("color_name", ""), s.get("spec", ""),
                    s.get("cost", 0), s.get("supply", 0), s.get("activity", 0), s.get("market", 0),
                    s.get("profit", 0), s.get("weight_g", 0) or 0, i))
    return True
