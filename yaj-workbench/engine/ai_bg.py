# -*- coding: utf-8 -*-
"""AI 配图：主图背景板 + 详情页场景屏。

底层统一走 engine/ai_image.py（支持千问官方百炼 API 与 OpenAI 兼容网关，1K 图）：
  - 主图背景：裁 1:1（1024×1024），铺进 1200×1200 版式当底
  - 详情页配图：裁 3:2（1536×1024 → 缩到 790 宽），接进 790 长图

只生成「场景/氛围」，产品本体仍用供货商实拍，图上不出现文字、logo、水印。
"""
import time
from pathlib import Path

from . import ai_image
from .ai_image import AIError  # 兼容旧的 from .ai_bg import AIError

# 主图背景风格
SCENE_STYLES = {
    "soft": "柔和的奶油色墙面与浅木地板，晨光斜射，画面干净留白，中景，无产品无文字",
    "bed": "酒店客房的床铺一角，白色床品虚化背景，暖光，景深，画面留出中间空白，无文字",
    "window": "浅色窗帘与窗光，微风感，米白与浅灰，极简，中间大面积留白，无文字",
    "linen": "亚麻布纹背景墙，自然材质肌理，暖灰调，侧光，干净，无文字",
}

# 详情页配图风格：一屏一个卖点，留白给文案
DETAIL_STYLES = {
    "scene": "家纺使用场景（卧室 / 客房一角），柔软床品或织物为主体，暖光自然，浅色系，画面上下留白",
    "texture": "面料微距特写，织纹清晰，自然光侧照，质感细腻，干净背景",
    "home": "温馨卧室全景，床品铺陈整齐，米白与浅木色，柔和日光，安静氛围",
    "detail": "产品工艺细节特写（缝线、包边、填充），浅景深，干净背景，高级质感",
}

NEGATIVE = ("不要出现任何文字、logo、水印、人物、人脸、品牌标识；不要出现实际售卖商品以外的杂物；"
            "不要拼贴、不要多格分镜。")


def config():
    return ai_image.config()


def missing_hint(c=None):
    return ai_image.missing_hint(c)


def probe(base=None, key=None, timeout=20):
    return ai_image.probe(base, key, timeout)


def test_connection():
    return ai_image.probe()


def models():
    return ai_image.list_models()


def build_prompt(style_key, extra=""):
    base = SCENE_STYLES.get(style_key, SCENE_STYLES["soft"])
    return ("电商商品图背景板，家纺类目。" + base +
            "。要求：正方形构图，中间区域大面积浅色留白便于放产品，"
            "光线柔和自然，高级质感。" + NEGATIVE +
            (("补充：" + extra) if extra else ""))


def build_detail_prompt(product, style_key="scene", extra="", index=1, total=1):
    """详情页配图提示词：带上类目/商品名/花色，让每张图不至于千篇一律。"""
    p = product or {}
    base = DETAIL_STYLES.get(style_key, DETAIL_STYLES["scene"])
    bits = []
    if p.get("category"):
        bits.append("类目：%s" % p["category"])
    if p.get("name"):
        bits.append("商品：%s" % p["name"])
    colors = [c.get("name") for c in (p.get("colors") or []) if c.get("name")][:3]
    if colors:
        bits.append("花色：" + "、".join(colors))
    ctx = ("；".join(bits))
    pos = f"这是详情页第 {index}/{total} 张配图。" if total > 1 else ""
    return ("电商详情页配图，家纺类目。" + base + "。"
            + (ctx + "。" if ctx else "") + pos +
            "不要出现任何文字、价格、促销标、二维码、logo、水印、人物正脸；"
            "画面横向构图，上下留出浅色空间便于拼接长图。"
            + (("补充：" + extra) if extra else ""))


def generate_bg(prompt, aspect="1:1", timeout=240):
    """返回图片二进制（PNG，1K）。失败抛 AIError。"""
    im, _gw = ai_image.generate(prompt, aspect=aspect, timeout=timeout)
    import io
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def generate_detail_image(product, style_key="scene", extra="", index=1, total=1,
                          width=790, timeout=240):
    """详情页配图：出图 -> 裁 3:2 -> 缩到 790 宽。返回 PIL 图。"""
    prompt = build_detail_prompt(product, style_key, extra, index, total)
    im, gw = ai_image.generate(prompt, aspect="3:2", timeout=timeout)
    if im.width != width:
        h = max(1, int(round(im.height * width / im.width)))
        from PIL import Image
        im = im.resize((width, h), Image.LANCZOS)
    return im, gw


def save_scene(image_bytes, product_id):
    from . import db
    folder = Path(db.UPLOAD_DIR) / str(product_id)
    folder.mkdir(parents=True, exist_ok=True)
    name = f"scene_ai_{int(time.time()*1000)}.png"
    (folder / name).write_bytes(image_bytes)
    rel = f"uploads/{product_id}/{name}"
    db.add_asset(product_id, "scene", rel)
    return rel


def save_detail(image, product_id):
    from . import db
    folder = Path(db.UPLOAD_DIR) / str(product_id)
    folder.mkdir(parents=True, exist_ok=True)
    name = f"detail_ai_{int(time.time()*1000)}_{image.height}.png"
    image.save(folder / name, "PNG")
    rel = f"uploads/{product_id}/{name}"
    db.add_asset(product_id, "detail", rel)
    return rel
