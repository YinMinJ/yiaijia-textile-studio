# -*- coding: utf-8 -*-
"""图像引擎：供货商图抠白底 -> 主图合成(1200×1200) / 详情页长图(790 宽)

设计原则：
1. 产品永远用供货商实拍（混合模式里 AI 只做背景），不改花色、不变形；
2. 主题色可从产品主色自动推导，保证"字体颜色与产品协调"；
3. 文字排版按宽度自动缩字号，不会溢出版面。
"""
import colorsys
import io
import os
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

# 字体：Windows 优先微软雅黑，Linux（服务器）用 Noto Sans CJK。
# Noto 的 ttc 第 0 个字面是日文，简体中文用 index 2。
_FONT_FILES = {
    "bold": (r"C:\Windows\Fonts\msyhbd.ttc",
             "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
             "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    "reg": (r"C:\Windows\Fonts\msyh.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    "light": (r"C:\Windows\Fonts\msyhl.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
}

# 对外只暴露固定键，不接受来自请求的字体文件路径。
MAIN_FONTS = {
    "sans_bold": ("黑体（粗体）", _FONT_FILES["bold"]),
    "sans": ("黑体（常规）", _FONT_FILES["reg"]),
    "serif_bold": ("宋体（粗体）", (
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc")),
    "serif": ("宋体（常规）", (
        r"C:\Windows\Fonts\simsun.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSerifCJK-Regular.ttc")),
    "wenquanyi": ("文泉驿正黑", (
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",)),
}


def _main_font_file(key):
    if key not in MAIN_FONTS:
        raise ValueError("请选择支持的文案字体")
    for path in MAIN_FONTS[key][1]:
        if os.path.isfile(path):
            return path, (2 if "NotoSansCJK" in path or "NotoSerifCJK" in path else 0)
    raise ValueError("所选字体暂不可用，请选择其他字体")


def main_font_options():
    options = []
    for key, (label, _paths) in MAIN_FONTS.items():
        try:
            _main_font_file(key)
        except ValueError:
            continue
        options.append(dict(key=key, label=label))
    return options


def validate_main_styles(spec):
    """生成与预览共用的样式白名单；auto 保留原来的自动深浅配色。"""
    out = {}
    for field, default in (("title_font", "sans_bold"), ("sub_font", "sans")):
        value = spec.get(field, default)
        if not isinstance(value, str) or value not in MAIN_FONTS:
            raise ValueError("请选择支持的文案字体")
        _main_font_file(value)
        out[field] = value
    for field in ("title_color", "sub_color"):
        value = spec.get(field, "auto")
        if not isinstance(value, str) or not (value == "auto" or re.fullmatch(r"#[0-9a-fA-F]{6}", value)):
            raise ValueError("文字颜色须为 auto 或 #RRGGBB 格式")
        out[field] = value.upper() if value != "auto" else value
    return out


def _font_file(kind):
    """返回 (字体路径, ttc 字面序号)。"""
    for path in _FONT_FILES[kind]:
        if os.path.exists(path):
            return path, (2 if "NotoCJK" in path or "NotoSansCJK" in path else 0)
    return _FONT_FILES["bold"][-1], 0


FONT_BOLD = _font_file("bold")[0]
FONT_REG = _font_file("reg")[0]
FONT_LIGHT = _font_file("light")[0]

_font_cache = {}


def font(size, bold=True, light=False, style=None):
    key = (size, bold, light, style)
    if key in _font_cache:
        return _font_cache[key]
    path, idx = (_main_font_file(style) if style else
                 _font_file("bold" if bold else ("light" if light else "reg")))
    try:
        f = ImageFont.truetype(path, size, index=idx)
    except Exception:
        try:
            f = ImageFont.truetype(path, size)
        except Exception:
            f = ImageFont.load_default()
    _font_cache[key] = f
    return f


# ---------------------------------------------------------------- 颜色工具
def hx(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def to_hex(rgb):
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(v))) for v in rgb[:3])


def mix(a, b, t):
    """a、b 为 rgb 元组，t=0 取 a。"""
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def lighten(rgb, t):
    return mix(rgb, (255, 255, 255), t)


def darken(rgb, t):
    return mix(rgb, (0, 0, 0), t)


def _hls_adjust(rgb, dl=0.0, ds=0.0):
    h, l, s = colorsys.rgb_to_hls(*[v / 255 for v in rgb])
    l = max(0.0, min(1.0, l + dl))
    s = max(0.0, min(1.0, s + ds))
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return (r * 255, g * 255, b * 255)


def dominant_color(im, ignore_neutral=True):
    """取产品主色：缩小 + 量化，剔除极白/极黑/低饱和。"""
    small = im.convert("RGB").resize((72, 72))
    q = small.quantize(colors=12, method=Image.MEDIANCUT).convert("RGB")
    counts = {}
    px = q.load()
    for y in range(72):
        for x in range(72):
            counts[px[x, y]] = counts.get(px[x, y], 0) + 1
    best, best_score = None, -1
    for rgb, n in counts.items():
        r, g, b = rgb
        h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        if ignore_neutral and (l > 0.93 or l < 0.10 or s < 0.08):
            continue
        score = n * (0.4 + s)
        if score > best_score:
            best, best_score = rgb, score
    return best or (150, 130, 110)


# ---------------------------------------------------------------- 主题
THEMES = {
    "cream":   dict(bg1="#FEFBF5", bg2="#F1E3CD", text="#2A2119", sub="#7A6850", accent="#B08A5A"),
    "morandi": dict(bg1="#F8F9FB", bg2="#E2E8EF", text="#243040", sub="#63758A", accent="#7C8FA6"),
    "ink":     dict(bg1="#1B1A1F", bg2="#33303C", text="#F7F2E7", sub="#BFB4A0", accent="#C9A227"),
    "blush":   dict(bg1="#FFF9F7", bg2="#F7DCD7", text="#3B2622", sub="#9A6F67", accent="#C4857A"),
    "sage":    dict(bg1="#F7F9F4", bg2="#DCE6D6", text="#22302A", sub="#61705F", accent="#7A9471"),
}


def _ic(rgb):
    """统一成 0-255 的整数三元组，PIL 只吃整数。"""
    return tuple(max(0, min(255, int(round(v)))) for v in rgb[:3])


def hls(rgb, l=None, s=None):
    """按目标亮度/饱和度重算颜色（0-1），保证背景够浅、文字够深。"""
    h, L, S = colorsys.rgb_to_hls(*[v / 255 for v in rgb])
    L = L if l is None else l
    S = S if s is None else s
    r, g, b = colorsys.hls_to_rgb(h, L, S)
    return (r * 255, g * 255, b * 255)


def resolve_theme(spec, product_img=None):
    """返回 (bg1,bg2,text,sub,accent, dark) rgb 元组。auto = 按产品主色推导。"""
    name = spec.get("theme") or "auto"
    if name == "auto" and product_img is not None:
        base = dominant_color(product_img)
        h, L, S = colorsys.rgb_to_hls(*[v / 255 for v in base])
        S = max(0.18, min(0.62, S))
        bg1 = hls(base, 0.955, S * 0.55)
        bg2 = hls(base, 0.855, S * 0.85)
        accent = hls(base, max(0.30, min(0.55, L - 0.16)), min(1.0, S * 1.25))
        text = hls(base, 0.14, min(0.42, S * 0.75))
        sub = hls(base, 0.40, min(0.45, S * 0.9))
        return dict(bg1=_ic(bg1), bg2=_ic(bg2), text=_ic(text), sub=_ic(sub),
                    accent=_ic(accent), dark=False)
    t = THEMES.get(name, THEMES["cream"])
    dark = name == "ink"
    return dict(bg1=hx(t["bg1"]), bg2=hx(t["bg2"]), text=hx(t["text"]),
                sub=hx(t["sub"]), accent=hx(t["accent"]), dark=dark)


# ---------------------------------------------------------------- 抠图
def cutout(im, tol=30, feather=2):
    """白底/纯色底抠图：从四角泛洪，去掉连通的背景，边缘羽化。"""
    im = im.convert("RGBA")
    w, h = im.size
    rgb = im.convert("RGB")
    probe = rgb.copy()
    seeds = [(2, 2), (w - 3, 2), (2, h - 3), (w - 3, h - 3),
             (w // 2, 2), (w // 2, h - 3), (2, h // 2), (w - 3, h // 2)]
    marker = (255, 0, 254)
    for s in seeds:
        try:
            ImageDraw.floodfill(probe, s, marker, thresh=tol)
        except Exception:
            pass
    # 快速生成 alpha：marker 像素透明（逐通道点运算，走 C 层）
    from PIL import ImageChops, ImageOps
    r, g, b = probe.split()
    m = ImageChops.multiply(
        ImageChops.multiply(r.point(lambda v: 255 if v == 255 else 0),
                            g.point(lambda v: 255 if v == 0 else 0)),
        b.point(lambda v: 255 if v == 254 else 0))
    mask = ImageOps.invert(m.squeeze() if False else m)
    hist = mask.histogram()
    removed = hist[0]
    if removed < w * h * 0.04:      # 几乎没抠掉东西，说明不是纯底图，原样返回
        return im, False
    mask = mask.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(feather))
    im.putalpha(mask)
    return im, True


def trim(im, pad=6):
    bbox = im.getbbox()
    if not bbox:
        return im
    im = im.crop(bbox)
    out = Image.new("RGBA", (im.width + pad * 2, im.height + pad * 2), (0, 0, 0, 0))
    out.paste(im, (pad, pad), im)
    return out


def load_product(path, do_cut=True):
    """读产品图，支持 PNG 自带透明；否则尝试抠白底。"""
    im = Image.open(path)
    has_alpha = im.mode in ("RGBA", "LA") and im.convert("RGBA").getextrema()[3][0] < 250
    im = im.convert("RGBA")
    if has_alpha:
        return trim(im), True
    if do_cut:
        cut, ok = cutout(im)
        if ok:
            return trim(cut), True
    # 不抠：白底留白裁剪
    bg = Image.new("RGB", im.size, (255, 255, 255))
    bg.paste(im, mask=im.split()[3])
    # 统一转 RGBA：主图 / 详情页都用 alpha_composite 合成，RGB 会报 images do not match
    return trim_white(bg).convert("RGBA"), False


def trim_white(im, tol=246):
    g = im.convert("L").point(lambda v: 0 if v > tol else 255)
    bbox = g.getbbox()
    return im.crop(bbox) if bbox else im


# ---------------------------------------------------------------- 排版工具
def text_w(draw, txt, f, tracking=0):
    if not txt:
        return 0
    b = draw.textbbox((0, 0), txt, font=f)
    return b[2] - b[0] + tracking * max(0, len(txt) - 1)


def draw_tracked(draw, xy, txt, f, fill, tracking=0):
    x, y = xy
    for ch in txt:
        draw.text((x, y), ch, font=f, fill=fill)
        b = draw.textbbox((0, 0), ch, font=f)
        x += (b[2] - b[0]) + tracking
    return x


def wrap(draw, txt, f, max_w, tracking=0):
    """按像素宽度折行（中英混排逐字判断）。"""
    lines, cur = [], ""
    for ch in txt:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if text_w(draw, cur + ch, f, tracking) <= max_w or not cur:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def _rebalance(lines, min_last=3):
    """避免末行只剩一两个字（孤字），从前一行借字过来。"""
    if len(lines) < 2:
        return lines
    lines = list(lines)
    while len(lines[-1]) < min_last and len(lines[-2]) > min_last + 1:
        lines[-1] = lines[-2][-1] + lines[-1]
        lines[-2] = lines[-2][:-1]
    return lines


# 家纺常用词：断行时尽量不拆开，避免「长绒/棉」「亲/肤」这类断法
_WORDS = ("新疆长绒棉", "长绒棉", "新疆棉", "匹马棉", "埃及棉", "四件套", "床上套件",
          "夏凉被", "春秋被", "冬被", "蚕丝被", "羽丝绒", "羽丝棉", "水洗棉", "天丝棉",
          "亲肤", "透气", "柔软", "不起球", "不掉色", "不褪色", "可机洗", "机洗",
          "酒店同款", "高回弹", "不塌陷", "磨毛", "纯棉", "全棉", "莱赛尔",
          "100支", "60支", "40支")


def _soft_break(txt, cut, window=4):
    """理想断点 cut 若落在词中间，微调到词边界（位移不超过 window 个字）。"""
    n = len(txt)
    for w in _WORDS:
        i = txt.find(w)
        while i != -1:
            end = i + len(w)
            if i < cut < end:
                for cand in (end, i):
                    if abs(cand - cut) <= window and 0 < cand < n:
                        return cand
            i = txt.find(w, i + 1)
    return cut


def wrap_balanced(draw, txt, f, max_w, max_lines, tracking=0):
    """均衡断行：按词切分（jieba），用 DP 求「各行最长一行最短」的切法。

    这样不会出现「羽丝绒枕 / 芯」这种末行只剩一个字的排版。
    """
    txt = (txt or "").replace("\n", " ").strip()
    if not txt:
        return []
    words = _tokenize(txt)
    if words is None:
        return _wrap_chars_balanced(draw, txt, f, max_w, max_lines, tracking)

    widths = [text_w(draw, w, f, tracking) for w in words]
    for k in range(1, min(max_lines, len(words)) + 1):
        cuts = _best_partition(widths, k, max_w)
        if cuts:
            return ["".join(words[a:b]).strip() for a, b in cuts]
    return _greedy_words(draw, words, f, max_w, tracking)


def _best_partition(widths, k, max_w):
    """把词序列分成 k 段，使最宽的一段尽量窄；返回切点列表，无解返回 None。"""
    n = len(widths)
    if k > n:
        return None
    pre = [0]
    for w in widths:
        pre.append(pre[-1] + w)
    INF = float("inf")
    dp = [[INF] * (k + 1) for _ in range(n + 1)]
    back = [[0] * (k + 1) for _ in range(n + 1)]
    dp[0][0] = 0
    for j in range(1, k + 1):
        for i in range(1, n + 1):
            for p in range(j - 1, i):
                if dp[p][j - 1] == INF:
                    continue
                w = pre[i] - pre[p]
                if w > max_w:
                    continue
                v = max(dp[p][j - 1], w)
                if v < dp[i][j]:
                    dp[i][j] = v
                    back[i][j] = p
    if dp[n][k] == INF:
        return None
    cuts, i = [], n
    for j in range(k, 0, -1):
        p = back[i][j]
        cuts.append((p, i))
        i = p
    cuts.reverse()
    return cuts


def _greedy_words(draw, words, f, max_w, tracking=0):
    lines, cur = [], ""
    for w in words:
        if cur and text_w(draw, cur + w, f, tracking) > max_w:
            lines.append(cur)
            cur = w
        else:
            cur += w
    if cur:
        lines.append(cur)
    return lines


_JIEBA_READY = False

# 家纺行业词：不补的话 jieba 会把「一对装」「羽丝绒」切断，主图断行就会很丑
_EXTRA_WORDS = (
    "一对装", "单只装", "加厚", "不塌陷", "不闷汗", "酒店同款",
    "羽丝绒", "羽丝棉", "长绒棉", "新疆棉", "水洗棉", "磨毛", "莱赛尔", "天丝", "蚕丝",
    "牛奶绒", "珊瑚绒", "法兰绒", "四件套", "床上套件", "夏凉被", "春秋被", "冬被",
    "枕芯", "床笠", "床裙", "被套", "枕套", "床单", "被芯", "可机洗", "免烫", "亲肤",
    "透气", "柔软", "高回弹", "枕巾", "枕芯",
)


def _tokenize(txt):
    """分成词；jieba 不可用时返回 None，走按字均衡断行。"""
    global _JIEBA_READY
    try:
        import jieba
        jieba.setLogLevel(60)
        if not _JIEBA_READY:
            for w in _EXTRA_WORDS:
                jieba.add_word(w)
            _JIEBA_READY = True
        ws = [w for w in jieba.lcut(txt) if w.strip()]
        return ws or None
    except Exception:
        return None


def _wrap_chars_balanced(draw, txt, f, max_w, max_lines, tracking=0):
    """无分词时的退路：按字数均分 + 家纺词表软断点。"""
    n = len(txt)
    for k in range(1, max_lines + 1):
        cuts, prev = [], 0
        for i in range(k):
            if i == k - 1:
                seg_end = n
            else:
                target = prev + int(round((n - prev) / (k - i)))
                seg_end = _soft_break(txt, target)
                if not (prev < seg_end < n):
                    seg_end = max(prev + 1, min(n - 1, target))
            cuts.append((prev, seg_end))
            prev = seg_end
        lines = [txt[a:b].strip() for a, b in cuts]
        if any(not x for x in lines):
            continue
        if all(text_w(draw, x, f, tracking) <= max_w for x in lines):
            return lines
    return _rebalance(wrap(draw, txt, f, max_w, tracking)[:max_lines])


def fit_balanced(draw, txt, max_w, max_lines, size_from, size_to, tracking=0,
                 bold=True, light=False):
    """按均衡断行自动缩字号。"""
    size = size_from
    while size > size_to:
        f = font(size, bold, light)
        lines = wrap_balanced(draw, txt, f, max_w, max_lines, tracking)
        if len(lines) <= max_lines and all(text_w(draw, x, f, tracking) <= max_w for x in lines):
            return f, lines, size
        size -= 2
    f = font(size_to, bold, light)
    return f, wrap_balanced(draw, txt, f, max_w, max_lines, tracking), size_to


def fit_block(draw, txt, max_w, max_lines, size_from, size_to, tracking=0, bold=True, light=False):
    """自动缩字号，让文案在 max_lines 行内排满 max_w，并处理孤字。"""
    size = size_from
    while size > size_to:
        f = font(size, bold, light)
        lines = wrap(draw, txt, f, max_w, tracking)
        if len(lines) <= max_lines:
            return f, _rebalance(lines), size
        size -= 4
    f = font(size_to, bold, light)
    return f, _rebalance(wrap(draw, txt, f, max_w, tracking)[:max_lines]), size_to


def gradient(size, c1, c2, diagonal=False):
    w, h = size
    base = Image.new("RGB", (1, h))
    for y in range(h):
        base.putpixel((0, y), tuple(int(round(v)) for v in mix(c1, c2, y / max(1, h - 1))))
    return base.resize((w, h), Image.BILINEAR)


def rounded(draw, box, r, fill=None, outline=None, width=1):
    draw.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def _radial(w, h, alpha, power=1.5, soft=24):
    """径向渐变 alpha 蒙版：中心最亮、边缘精确归零（避免出现方块底）。"""
    n = 160
    m = Image.new("L", (n, n), 0)
    px = m.load()
    c = (n - 1) / 2
    for y in range(n):
        for x in range(n):
            dist = (((x - c) ** 2 + (y - c) ** 2) ** 0.5) / c
            v = max(0.0, 1.0 - dist)
            px[x, y] = int(alpha * (v ** power))
    return m.resize((w, h), Image.BICUBIC).filter(ImageFilter.GaussianBlur(soft / 6))


def soft_shadow(size, blur=40, alpha=90):
    w, h = size
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    img.putalpha(_radial(w, h, alpha, 1.2, blur))
    return img


def glow(size, color=(255, 255, 255), alpha=70, blur=90):
    w, h = size
    img = Image.new("RGBA", (w, h), color + (0,))
    img.putalpha(_radial(w, h, alpha, 1.6, blur))
    return img


def paste_center(canvas, im, cx, cy):
    """居中贴图。

    Pillow 的 alpha_composite 不做越界裁剪：偏移一旦超出画布、或源图不是 RGBA，
    就会抛 ValueError("images do not match")。这里先归一化模式、再按画布裁一次。
    """
    if im.mode != "RGBA":
        im = im.convert("RGBA")
    x = int(cx - im.width / 2)
    y = int(cy - im.height / 2)
    if x >= 0 and y >= 0 and x + im.width <= canvas.width and y + im.height <= canvas.height:
        canvas.alpha_composite(im, (x, y))
        return
    sx, sy = max(0, -x), max(0, -y)
    w = min(im.width - sx, canvas.width - max(0, x))
    h = min(im.height - sy, canvas.height - max(0, y))
    if w <= 0 or h <= 0:
        return                      # 完全在画布外，直接不贴
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.alpha_composite(im.crop((sx, sy, sx + w, sy + h)), (max(0, x), max(0, y)))
    canvas.alpha_composite(layer)


def fit_into(im, box_w, box_h, allow_upscale=True):
    r = min(box_w / im.width, box_h / im.height)
    if r > 1 and not allow_upscale:
        r = 1
    return im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))), Image.LANCZOS)


# ---------------------------------------------------------------- 主图
def cover_fill(im, w, h):
    """等比放大到铺满 (w,h)，居中裁掉多出来的边（不留白）。"""
    im = im.convert("RGBA")
    r = max(w / im.width, h / im.height)
    if abs(r - 1) > 0.01:
        im = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))), Image.LANCZOS)
    x = max(0, (im.width - w) // 2)
    y = max(0, (im.height - h) // 2)
    return im.crop((x, y, x + w, y + h))


def _corner_veil(w, h, strength=224, span=0.82, corner="rt"):
    """角部白色渐隐：实拍图铺满时，让压在该角的文案能够看清。

    corner: rt 右上 / lt 左上 / rb 右下 / lb 左下。
    """
    if strength <= 0:
        return Image.new("RGBA", (w, h), (255, 255, 255, 0))
    n = 220
    m = Image.new("L", (n, n), 0)
    px = m.load()
    lim = n * span
    cx = n if corner in ("rt", "rb") else 0
    cy = 0 if corner in ("rt", "lt") else n
    for y in range(n):
        for x in range(n):
            dist = (((x - cx) ** 2 + (y - cy) ** 2) ** 0.5)
            v = max(0.0, 1.0 - dist / lim)
            px[x, y] = int(strength * (v ** 1.35))
    m = m.resize((w, h), Image.BICUBIC).filter(ImageFilter.GaussianBlur(8))
    veil = Image.new("RGBA", (w, h), (255, 255, 255, 0))
    veil.putalpha(m)
    return veil


def _bg_median(a):
    """用四条边的中位数当背景色（实拍图的影棚底大多是这个色）。"""
    import numpy as np
    edge = np.concatenate([a[0:2].reshape(-1, 3), a[-2:].reshape(-1, 3),
                           a[:, 0:2].reshape(-1, 3), a[:, -2:].reshape(-1, 3)])
    return np.median(edge, axis=0)


def _product_density(im, n=120):
    """估算「画面里哪儿是产品」，给文案选落点用（不改产品本身）。

    两路信号相加，比单纯比颜色稳：
      1. 到「边框色板」的最近距离 —— 边框那圈多半是背景，产品离它远；
         用色板（而不是单一背景色）是为了不吃影棚底的渐晕/渐变。
      2. 边缘强度 —— 产品轮廓、织物褶皱都有边，空背景几乎没有。
    返回 n×n 的 0-1 图，越大表示这一小块越「满」。
    """
    import numpy as np
    a = np.asarray(im.convert("RGB").resize((n, n), Image.BILINEAR), dtype=np.float32)

    edge = np.concatenate([a[0:3].reshape(-1, 3), a[-3:].reshape(-1, 3),
                           a[:, 0:3].reshape(-1, 3), a[:, -3:].reshape(-1, 3)])
    palette = np.unique((edge // 24 * 24), axis=0)
    dist = np.full((n, n), 1e9, dtype=np.float32)
    for c in palette:                       # 色板通常几十个，逐色取最小值很快
        dist = np.minimum(dist, np.sqrt(((a - c) ** 2).sum(axis=2)))

    gray = Image.fromarray(a.astype(np.uint8)).convert("L")
    g = np.asarray(gray.filter(ImageFilter.FIND_EDGES), dtype=np.float32)
    g = np.clip(g / max(1.0, float(np.percentile(g, 99))), 0, 1)

    score = np.clip(dist / 28.0, 0, 1) * 0.75 + g * 0.55
    m = Image.fromarray((np.clip(score, 0, 1) * 255).astype(np.uint8), "L").filter(
        ImageFilter.GaussianBlur(3))
    return np.asarray(m, dtype=np.float32) / 255.0


def _zone_density(dens, x0, y0, x1, y1, size=1200):
    """某个矩形里产品的平均占比。"""
    n = dens.shape[0]
    k = n / float(size)
    a0, b0 = max(0, int(x0 * k)), max(0, int(y0 * k))
    a1, b1 = min(n, int(x1 * k) + 1), min(n, int(y1 * k) + 1)
    if a1 <= a0 or b1 <= b0:
        return 1.0
    return float(dens[b0:b1, a0:a1].mean())


_ZONES = ("rt", "lt", "rb", "lb")

# 「这块有多满」的上限：实测空背景 ≈0.15-0.23，压在产品上 ≈0.35+
PLACE_THR = 0.30


def _zone_box(zone, w, h, W=1200, H=1200, M=72, top=104):
    """给文案块算出四个候选位置（右上优先，再左上、右下、左下）。"""
    if zone == "rt":
        return (W - M - w, top, W - M, top + h)
    if zone == "lt":
        return (M, top, M + w, top + h)
    if zone == "rb":
        return (W - M - w, H - M - h, W - M, H - M)
    return (M, H - M - h, M + w, H - M)


def _block_metrics(d, title, sub, max_w, size, max_lines=2,
                   title_font="sans_bold", sub_font="sans"):
    """按指定字号排一块文案（不偷偷缩字号，只超宽才降一档）。

    统一版式的前提：同一批图的标题字号一律从 72 起，只有实在排不下才往下降。
    """
    size = int(size)
    f = font(size, style=title_font)
    lines = wrap_balanced(d, title, f, max_w, max_lines, tracking=1)
    w = max((text_w(d, x, f, 1) for x in lines), default=0)
    while w > max_w and size > 40:
        size -= 4
        f = font(size, style=title_font)
        lines = wrap_balanced(d, title, f, max_w, max_lines, tracking=1)
        w = max((text_w(d, x, f, 1) for x in lines), default=0)

    h = int(size * 1.18) * len(lines)
    sub_f = sub_lines = None
    ssz = 0
    if sub:
        ssz = max(22, int(round(size * 0.42)))
        sub_f = font(ssz, style=sub_font)
        sub_lines = wrap_balanced(d, sub, sub_f, max_w, 1)
        while sub_lines and text_w(d, sub_lines[0], sub_f) > max_w and ssz > 18:
            ssz -= 2
            sub_f = font(ssz, style=sub_font)
            sub_lines = wrap_balanced(d, sub, sub_f, max_w, 1)
        h += (14 if lines else 0) + int(ssz * 1.45) * max(1, len(sub_lines))
        w = max(w, max((text_w(d, x, sub_f) for x in sub_lines), default=0))
    return dict(font=f, size=size, lines=lines, sub_font=sub_f, sub_lines=sub_lines,
                sub_size=ssz, w=int(w), h=int(h))


def _place_copy(d, dens, title, sub, max_w=620, W=1200, H=1200, M=72,
                sizes=(72,), thr=PLACE_THR, title_font="sans_bold", sub_font="sans"):
    """文案位置：固定右上角、固定 72 号字（同一批图才整齐）。

    「不遮产品」靠这三步：
      1. 右上放得下（没压产品）→ 就放右上，不加任何蒙层；
      2. 右上压着产品 → 仍然放右上，按压的程度补一层白色渐隐，保证字看得清；
      3. 压得太狠（特写/满幅，density > HARD_LIMIT）→ 交给色带方案，产品缩进下半幅。
    """
    blk = _block_metrics(d, title, sub, max_w, sizes[0] if sizes else 72,
                         title_font=title_font, sub_font=sub_font)
    box = _zone_box("rt", blk["w"], blk["h"], W, H, M)
    blk.update(zone="rt", box=box, density=_zone_density(dens, *box, size=W))
    return blk


HARD_LIMIT = 0.55


def _draw_copy(canvas, blk, dark_text=True, halo=False,
               title_color="auto", sub_color="auto"):
    """把文案画上去。halo=True 时给字形加一圈白色描边——压在实拍图上也能看清，
    又不会像整块渐隐那样把产品糊成一团白雾。"""
    d = ImageDraw.Draw(canvas)
    x0, y0, x1, y1 = blk["box"]
    right = blk["zone"] in ("rt", "rb")
    fill_t = (43, 37, 32) if dark_text else (255, 255, 255)
    fill_s = (107, 96, 85) if dark_text else (238, 232, 222)
    if title_color != "auto":
        fill_t = hx(title_color)
    if sub_color != "auto":
        fill_s = hx(sub_color)
    sw_t = max(2, int(blk["size"] * 0.04)) if halo else 0
    sw_s = max(1, int(blk["sub_size"] * 0.05)) if halo else 0
    y = y0
    for ln in blk["lines"]:
        w = text_w(d, ln, blk["font"], 1)
        kw = dict(font=blk["font"], fill=fill_t)
        if sw_t:
            kw.update(stroke_width=sw_t, stroke_fill=(255, 255, 255))
        d.text(((x1 - w) if right else x0, y), ln, **kw)
        y += int(blk["size"] * 1.18)
    if blk["sub_lines"]:
        if blk["lines"]:
            y += 14
        for ln in blk["sub_lines"]:
            w = text_w(d, ln, blk["sub_font"])
            kw = dict(font=blk["sub_font"], fill=fill_s)
            if sw_s:
                kw.update(stroke_width=sw_s, stroke_fill=(255, 255, 255))
            d.text(((x1 - w) if right else x0, y), ln, **kw)
            y += int(blk["sub_size"] * 1.45)


def _box_luma(im, box, n=48):
    """文案落点那块的平均亮度，用来决定写字用深墨还是白字。"""
    x0, y0, x1, y1 = [int(v) for v in box]
    x1, y1 = max(x0 + 1, x1), max(y0 + 1, y1)
    crop = im.convert("L").crop((x0, y0, min(x1, im.width), min(y1, im.height)))
    if crop.width < 1 or crop.height < 1:
        return 255.0
    crop = crop.resize((min(n, crop.width), min(n, crop.height)), Image.BILINEAR)
    h = crop.histogram()
    total = sum(h) or 1
    return sum(i * v for i, v in enumerate(h)) / total


def _letterbox(photo, band, W=1200, H=1200):
    """产品缩进下半幅，上方 band 高度补一条和照片底色一致的色带放文案。

    用在「右上被产品压死」的实拍图上：宁可产品小一点，也不让文案盖住产品。
    色带颜色取自面板最上面几行的中位色（和接缝处同色），往上再做一点极轻的
    渐变过渡到照片顶部的颜色 —— 这样不会像以前那样在接缝处留一道白条。
    """
    import numpy as np
    band = int(max(240, min(460, band)))
    panel_h = H - band

    # 面板：等比铺满宽度后偏上裁（供货商自己的标题一般压在顶部）
    src0 = photo.convert("RGB")
    sw = W
    sh = max(1, int(src0.height * sw / src0.width))
    base = src0.resize((sw, sh), Image.LANCZOS)
    if sh > panel_h:
        top = int((sh - panel_h) * 0.78)
        base = base.crop((0, top, sw, top + panel_h))
    else:
        base = cover_fill(base, W, panel_h)

    # 接缝色 = 面板顶端 6 行的中位色；顶部色 = 整张照片最上面几行
    seam = np.median(np.asarray(base.crop((0, 0, W, 6)), dtype=np.float32).reshape(-1, 3), axis=0)
    full = src0.resize((W, max(1, int(src0.height * W / src0.width))), Image.LANCZOS)
    head = np.median(np.asarray(full.crop((0, 0, W, 6)), dtype=np.float32).reshape(-1, 3), axis=0)

    h_band = band + 60
    t = np.linspace(0.0, 1.0, h_band).reshape(-1, 1)
    rows = head[None, :] * (1 - t) + seam[None, :] * t          # 上深下浅，接缝同色
    band_arr = np.repeat(rows[:, None, :], W, axis=1)
    band_img = Image.fromarray(np.clip(band_arr, 0, 255).astype(np.uint8), "RGB")
    band_img = band_img.filter(ImageFilter.GaussianBlur(3))

    out = Image.new("RGB", (W, H), tuple(int(v) for v in seam))
    out.paste(band_img, (0, 0))

    # 面板上沿羽化，接缝彻底看不出来
    feast = int(min(120, panel_h * 0.3))
    mask = Image.new("L", (W, panel_h), 255)
    md = ImageDraw.Draw(mask)
    for i in range(feast):
        md.line([(0, i), (W, i)], fill=int(255 * (i / float(feast)) ** 0.7))
    out.paste(base, (0, band), mask)
    return out


def _render_full(spec):
    """唯品会式主图：产品图铺满 1200×1200，文案放进「没有被产品占住」的角。

    只留「产品 + 标题 + 副标题」三样东西：
      - 不放品牌角标、不放底部标签条、不放水印；
      - 白底产品图（抠干净的）居中偏下、放大到接近满幅；
      - 实拍图直接铺满整张画布（等比放大裁切）；
      - 文案位置由 _product_density 测出来：先试右上，其次左上/右下/左下，
        字号从 104 逐级缩到 64，优先选不压产品的那个；只有四角都压着产品时
        才退回压得最少的角，并用白色渐隐保证文字能看清。
    """
    W = H = 1200
    M = 72
    title = (spec.get("title") or "").strip()
    sub = (spec.get("sub") or "").strip()

    product, cut_ok = (None, False)
    if spec.get("product_path"):
        # 默认不抠：实拍图直接铺满整幅最稳妥；白底图想抠可以勾「自动抠白底」
        product, cut_ok = load_product(spec["product_path"], do_cut=spec.get("cut", False))

    canvas = Image.new("RGBA", (W, H), (255, 255, 255, 255))
    if product is not None:
        if cut_ok:
            # 抠干净的：白底 + 产品放大，重心压在下方，上边留给文案
            p = fit_into(product, W - 200, 780)
            cx, cy = W * 0.5, 792
            paste_center(canvas, soft_shadow((int(p.width * 0.72), 72), 34, 52),
                         cx, cy + p.height / 2 - 14)
            paste_center(canvas, p, cx, cy)
        else:
            # 实拍图：铺满整张画布
            canvas.alpha_composite(cover_fill(product, W, H), (0, 0))

    if not (title or sub):
        return canvas.convert("RGB")

    # 先量产品占位，再决定文案放哪儿、多大字号
    dens = _product_density(canvas)
    d = ImageDraw.Draw(canvas)
    font_styles = {key: spec[key] for key in ("title_font", "sub_font")}
    blk = _place_copy(d, dens, title, sub, W=W, H=H, M=M, **font_styles)

    # 四角都被产品占住：把产品缩到下半幅、上方用照片自身虚化背景补齐。
    # 宁可产品小一点，也不让文案盖在产品上（这是客户明确要求）。
    if product is not None and not cut_ok and blk["density"] > HARD_LIMIT:
        # 四角都被产品占住（特写、满幅图）：产品缩进下半幅，上方补一条同色带放文案
        probe = _block_metrics(d, title, sub, 620, 72, **font_styles)
        band = int(min(430, max(250, 104 + probe["h"] + 44)))
        canvas = _letterbox(product, band, W, H).convert("RGBA")
        d = ImageDraw.Draw(canvas)
        blk = _block_metrics(d, title, sub, 620, 72, **font_styles)
        box = _zone_box("rt", blk["w"], blk["h"], W, H, M)
        blk.update(zone="rt", box=box, density=0.0)

    # 落点干净就不加蒙层；压着产品时只补一点点渐隐 + 字形描边，别把产品糊白
    over = blk["density"] > 0.55          # 只有真的压在暗部/花底上才补描边
    strength = int(min(70, (blk["density"] - 0.55) * 380)) if over else 0
    if strength:
        canvas = Image.alpha_composite(
            canvas, _corner_veil(W, H, strength, corner=blk["zone"]))

    _draw_copy(canvas, blk, dark_text=_box_luma(canvas, blk["box"]) >= 118, halo=over,
               title_color=spec["title_color"], sub_color=spec["sub_color"])
    return canvas.convert("RGB")


def render_main(spec):
    """spec:
    {product_path, scene_path, theme, layout(full|right_top|center|split),
     brand, title, sub, tags[3], price_note}

    layout="full" 是唯品会式的干净主图（产品满幅 + 右上文案，无角标/标签/水印），
    现在工作台默认走这个；其余三种是早期带背景装饰的版式，保留着备用。
    """
    # 兜底：图上文字不出现极限词/功能宣称词（A类、抑菌、除螨…）
    from . import compliance
    spec = dict(spec)
    spec["title"] = compliance.sanitize(spec.get("title") or "")[0]
    spec["sub"] = compliance.sanitize(spec.get("sub") or "")[0]
    spec["tags"] = [t for t in (compliance.sanitize(str(x))[0].strip()
                                for x in (spec.get("tags") or [])) if t]
    # 干净版式：产品满幅 + 右上文案，其余装饰一律不加
    if (spec.get("layout") or "") == "full":
        spec.update(validate_main_styles(spec))
        return _render_full(spec)
    W = H = 1200
    product, cut_ok = (None, False)
    if spec.get("product_path"):
        product, cut_ok = load_product(spec["product_path"], do_cut=spec.get("cut", True))

    th = resolve_theme(spec, product)
    canvas = gradient((W, H), th["bg1"], th["bg2"]).convert("RGBA")

    # 场景图（可选）：铺满 + 柔化 + 白色蒙版，保证文字可读
    scene = spec.get("scene_path")
    if scene and Path(scene).exists():
        si = Image.open(scene).convert("RGB")
        si = fit_into(si, W, H)
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        layer.paste(si, ((W - si.width) // 2, (H - si.height) // 2))
        veil = Image.new("RGBA", (W, H), (255, 255, 255, 118 if not th["dark"] else 60))
        layer = Image.alpha_composite(layer, veil)
        canvas = Image.alpha_composite(canvas, layer.filter(ImageFilter.GaussianBlur(1)))

    layout = spec.get("layout") or "right_top"

    # 背景光斑：右上角文案版式把柔光压到中下部产品区，避免削弱文字对比
    if layout == "right_top":
        canvas.alpha_composite(glow((840, 840), (255, 255, 255), 44 if not th["dark"] else 20, 130), (60, 420))
    else:
        canvas.alpha_composite(glow((840, 840), (255, 255, 255), 46 if not th["dark"] else 22, 130), (180, 330))

    d = ImageDraw.Draw(canvas)
    M = 72
    brand = spec.get("brand") or "宜爱家"
    prefix = spec.get("brand_prefix") or "YAJ"

    # 品牌角标
    bf = font(36, True)
    pf = font(24, False, light=False)
    bw = text_w(d, brand, bf) + text_w(d, prefix, pf) + 76
    rounded(d, [M, 64, M + bw, 138], 37, fill=(255, 255, 255, 60) if not th["dark"] else (255, 255, 255, 26))
    draw_tracked(d, (M + 32, 86), brand, bf, th["text"], 1)
    d.text((M + 32 + text_w(d, brand, bf, 1) + 18, 94), prefix, font=pf, fill=th["accent"])

    # 类目小字：右上角文案版式里文案占了右上，小字挪到底部水印旁
    if spec.get("corner") and layout != "right_top":
        cf = font(26, False)
        d.text((W - M - text_w(d, spec["corner"], cf), 92), spec["corner"], font=cf, fill=th["sub"])

    title = (spec.get("title") or "").strip()
    sub = (spec.get("sub") or "").strip()
    tags = [t for t in (spec.get("tags") or []) if t][:3]

    if layout == "right_top":
        # 文案右对齐贴右上角，产品让到中下部
        xr = W - M
        col_w = 700
        max_lines = 2 if len(title) <= 12 else 3
        size_from = 100 if len(title) <= 10 else (92 if len(title) <= 16 else 84)
        f, lines, size = fit_balanced(d, title, col_w, max_lines, size_from, 52, tracking=1)
        y = 186
        d.rounded_rectangle([xr - 88, y - 34, xr, y - 25], 5, fill=th["accent"])
        for ln in lines:
            w = text_w(d, ln, f, 1)
            d.text((xr - w, y), ln, font=f, fill=th["text"])
            y += int(size * 1.20)
        if sub:
            sf, slines, ssz = fit_balanced(d, sub, col_w, 2, 36, 24, bold=False)
            y += 18
            for ln in slines:
                w = text_w(d, ln, sf)
                d.text((xr - w, y), ln, font=sf, fill=th["sub"])
                y += int(ssz * 1.45)
        top = max(y + 42, 448)
        bottom = 1064 if tags else 1120
        if product is not None and bottom - top > 300:
            p = fit_into(product, W - M * 2 - 72, bottom - top)
            cx = W * 0.48
            paste_center(canvas, soft_shadow((int(p.width * 0.62), 58), 30, 50), cx, bottom - 22)
            paste_center(canvas, p, cx, top + (bottom - top) / 2)
    elif layout == "split":
        # 左文案 右产品
        col_w = 566
        f, lines, size = fit_balanced(d, title, col_w, 3, 78, 46, tracking=1)
        y = 250
        d.rounded_rectangle([M, y - 38, M + 84, y - 28], 5, fill=th["accent"])
        for ln in lines:
            d.text((M, y), ln, font=f, fill=th["text"])
            y += int(size * 1.22)
        if sub:
            sf, slines, ssz = fit_balanced(d, sub, col_w, 2, 34, 24, bold=False)
            y += 18
            for ln in slines:
                d.text((M, y), ln, font=sf, fill=th["sub"])
                y += int(ssz * 1.45)
        if product is not None:
            # 文案占左上，产品放右下并允许跨中线：避免右侧中段悬空、下方大片留白
            p = fit_into(product, 820, 620)
            cx, cy = 762, 742
            paste_center(canvas, soft_shadow((int(p.width * 0.66), 60), 30, 52), cx, cy + p.height / 2 - 8)
            paste_center(canvas, p, cx, cy)
    else:
        f, lines, size = fit_balanced(d, title, W - M * 2, 2, 104, 56, tracking=1)
        y = 210
        d.rounded_rectangle([M, y - 40, M + 84, y - 30], 5, fill=th["accent"])
        line_h = int(size * 1.26)
        for ln in lines:
            d.text((M, y), ln, font=f, fill=th["text"])
            y += line_h
        if sub:
            sf, slines, ssz = fit_balanced(d, sub, W - M * 2, 1, 44, 28, bold=False)
            y += 16
            d.text((M, y), slines[0], font=sf, fill=th["sub"])
            y += int(ssz * 1.4)
        prod_top = y + 30
        prod_bottom = 1078 if tags else 1130
        if product is not None and prod_bottom - prod_top > 260:
            p = fit_into(product, W - M * 2 - 110, prod_bottom - prod_top)
            cy = prod_top + (prod_bottom - prod_top) / 2
            paste_center(canvas, soft_shadow((int(p.width * 0.62), 64), 30, 55), W / 2, prod_bottom - 26)
            paste_center(canvas, p, W / 2, cy)

    # 底部标签
    if tags:
        tf = font(30, True)
        widths = [text_w(d, t, tf) + 56 for t in tags]
        gap = 18
        total = sum(widths) + gap * (len(tags) - 1)
        x = (W - total) / 2
        for t, w in zip(tags, widths):
            box = [x, 1096, x + w, 1168]
            rounded(d, box, 36, fill=(255, 255, 255, 78) if not th["dark"] else (255, 255, 255, 30),
                    outline=th["accent"] + (70,) if not th["dark"] else None, width=2)
            d.text((x + 28, 1114), t, font=tf, fill=th["text"])
            x += w + gap

    # 品牌水印（右上角文案版式把类目也并到这行，左上更干净）
    wf = font(22, False)
    mark = f"{brand} · {prefix}"
    if spec.get("corner") and layout == "right_top":
        mark += f" · {spec['corner']}"
    d.text((M, H - 52), mark, font=wf, fill=th["sub"])

    return canvas.convert("RGB")


def save_jpg(im, path, quality=92):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    im.convert("RGB").save(path, "JPEG", quality=quality, optimize=True, progressive=True)
    return path


def save_png(im, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    im.save(path, "PNG")
    return path


def thumb(path, size=420):
    im = Image.open(path)
    im.thumbnail((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=86)
    buf.seek(0)
    return buf
