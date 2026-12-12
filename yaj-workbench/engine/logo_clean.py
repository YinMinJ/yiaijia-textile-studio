# -*- coding: utf-8 -*-
"""左上角品牌 Logo / 角标智能检测与无痕消除引擎。

设计原则：
1. 严格区分「左上角品牌 Logo/角标/水印」与「商品卖点标题、成分参数、商品实物」，绝不误删卖点大字。
2. 三层精准定位：
   - 层次 1（0 元极速 CV）：精准定位左上角带独立底色的圆角矩形/圆形品牌角标（如深红/深蓝/黑/金底色标贴）；
   - 层次 2（0 元 OCR 品牌词命中）：定位左上角含当前工作台品牌名/常见品牌标志词的无框文字水印；
   - 层次 3（轻量视觉复核，仅在开启 AI 且左上角存在非空白内容时触发）：用极小裁切图让千问视觉判断是否含透明底品牌图形/英文商标，并严格排除卖点标题。
3. 自适应无痕消除：
   - 平滑/渐变背景（如纯白、淡蓝天、浅灰墙）：采用边界双线性/拉普拉斯平滑重建 + 轻度纹理融合（0 元、无偏色、无残影）；
   - 复杂纹理/实物背景（背景环带方差较高）且允许 AI：仅对左上角裁片调千问局部消除并羽化贴回 logo_box，其余画面一像素不动！
"""
import base64
import io
import json
import re
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps

BRAND_HINT_RE = re.compile(
    r"(?:旗舰店|专卖店|官方店|品牌|商标|LOGO|logo|TM|®|™|家纺|床品|寝具|一心爱一家|FAMHOM)",
    re.I,
)
SELLING_POINT_RE = re.compile(
    r"(?:适配|深睡|回弹|护颈|透气|柔软|升级|面料|工艺|特点|亮点|细节|材质|尺寸|规格|展示|优势|体验|"
    r"舒适|亲肤|保暖|纯棉|全棉|支撑|设计|曲线|贴合|压感|零压|0压|高低枕|记忆棉|纤维|氨纶|聚酯|"
    r"机洗|水洗|可拆|拉链|细节|场景|实拍|推荐|新款|加厚|四季|透气|柔软|慢回弹|承托|放松|肩颈|"
    r"步骤|方法|注意|说明|参数|洗涤|颜色|花型|对比|测试|实验)",
    re.I,
)


def _brand_terms(settings=None):
    terms = []
    if isinstance(settings, dict):
        for k in ("brand_name", "brand_slogan"):
            v = str(settings.get(k) or "").strip()
            if len(v) >= 2:
                terms.append(v)
    return terms


def _detect_badge_cv(im: Image.Image):
    """用计算机视觉精准检测左上角独立色块/圆角矩形/圆形品牌角标（0 元，零误伤卖点文字）。"""
    import cv2
    import numpy as np

    w, h = im.size
    if w < 200 or h < 200:
        return None

    # 仅在左上角扫描（对超长详情页以宽度作为纵深基准，防止把上半屏整张图都当成左上角）
    ref_h = min(h, max(int(w * 1.1), 600))
    rw = min(w, max(220, int(w * 0.42)))
    rh = min(h, max(160, int(ref_h * 0.28)))
    crop = np.array(im.crop((0, 0, rw, rh)).convert("RGB"))

    # 如果左上角接近纯色空白，直接跳过
    if float(np.std(crop)) < 4.0:
        return None

    # 1) 寻找与周围背景存在明显对比的闭合块状区域（支持圆角矩形、方形、圆形、椭圆形角标）
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    lab = cv2.cvtColor(crop, cv2.COLOR_RGB2LAB).astype(np.float32)

    # 用边缘检测 + 闭运算提取强边缘轮廓，同时用与 ROI 周边背景的 Lab 色差提取实心色块
    # 取 ROI 右边缘与下边缘作为背景参考色（因为左上角角标贴在左上，右边与下边通常是图底色）
    border_px = np.concatenate([
        lab[:rh, max(0, rw - 16):rw].reshape(-1, 3),
        lab[max(0, rh - 16):rh, :rw].reshape(-1, 3),
    ], axis=0)
    bg_med = np.median(border_px, axis=0)
    dist = np.linalg.norm(lab - bg_med, axis=2)

    candidates = []
    for thr in (28.0, 42.0, 60.0):
        mask = (dist >= thr).astype(np.uint8) * 255
        # 填充角标内部文字镂空，还原完整角标实心轮廓
        k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k_close, iterations=2)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            x, y, bw, bh = cv2.boundingRect(cnt)
            # 必须紧靠左上角
            if x > int(w * 0.12) or y > int(ref_h * 0.12):
                continue
            # 尺寸必须在合理品牌角标范围内
            if bw < max(42, int(w * 0.06)) or bh < max(26, int(ref_h * 0.035)):
                continue
            if bw > int(w * 0.36) or bh > int(ref_h * 0.22):
                continue
            # 宽高比合理（既不是整条细边框，也不是竖长边栏）
            ar = bw / float(bh)
            if ar < 0.55 or ar > 5.5:
                continue
            area = cv2.contourArea(cnt)
            rect_area = float(bw * bh)
            fill_ratio = area / rect_area if rect_area > 0 else 0.0
            hull = cv2.convexHull(cnt)
            hull_area = cv2.contourArea(hull)
            solidity = area / hull_area if hull_area > 0 else 0.0
            # 角标必须是饱满闭合块（卖点文字零散镂空，fill_ratio / solidity 很低，天然被排除！）
            if fill_ratio < 0.72 or solidity < 0.88:
                continue
            # 核查块内部主色与紧邻外圈 6px 环带色差，确认是独立贴标而不是大面积渐变背景的一部分
            pad_out = 8
            ox0, oy0 = max(0, x - pad_out), max(0, y - pad_out)
            ox1, oy1 = min(rw, x + bw + pad_out), min(rh, y + bh + pad_out)
            ring_mask = np.zeros((oy1 - oy0, ox1 - ox0), dtype=np.uint8)
            ring_mask[:, :] = 255
            ring_mask[(y - oy0):(y + bh - oy0), (x - ox0):(x + bw - ox0)] = 0
            ring_lab = lab[oy0:oy1, ox0:ox1][ring_mask > 0]
            if ring_lab.size < 30:
                continue
            inner_lab = lab[y:y + bh, x:x + bw].reshape(-1, 3)
            # 角标内部边缘 3px 是它的底色（排除内部文字）
            edge_in = np.concatenate([
                lab[y:min(rh, y + 6), x:x + bw].reshape(-1, 3),
                lab[max(0, y + bh - 6):y + bh, x:x + bw].reshape(-1, 3),
                lab[y:y + bh, x:min(rw, x + 6)].reshape(-1, 3),
                lab[y:y + bh, max(0, x + bw - 6):x + bw].reshape(-1, 3),
            ], axis=0)
            in_color = np.median(edge_in, axis=0)
            out_color = np.median(ring_lab, axis=0)
            delta = float(np.linalg.norm(in_color - out_color))
            if delta < 26.0:
                continue
            # 确保角标外圈不是同色延伸（即贴标边界处确实截断清晰：至少右边和下边都与内底色差明显）
            right_strip = lab[y:y + bh, min(rw - 1, x + bw + 2):min(rw, x + bw + 10)].reshape(-1, 3)
            bot_strip = lab[min(rh - 1, y + bh + 2):min(rh, y + bh + 10), x:x + bw].reshape(-1, 3)
            if right_strip.size < 15 or bot_strip.size < 15:
                continue
            d_right = float(np.linalg.norm(in_color - np.median(right_strip, axis=0)))
            d_bot = float(np.linalg.norm(in_color - np.median(bot_strip, axis=0)))
            if d_right < 22.0 or d_bot < 22.0:
                continue

            # 进一步验证内部是否有文字/图形细节（避免把左上角一个纯色装饰色块或商品一角误删）
            inner_gray = gray[y:y + bh, x:x + bw]
            if float(np.std(inner_gray)) < 12.0:
                continue

            score = delta * fill_ratio * solidity
            candidates.append((score, [x, y, x + bw, y + bh]))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    best_box = candidates[0][1]
    return dict(box=best_box, source="cv_badge", label="左上角品牌角标")


def _expand_box_to_solid_badge(im: Image.Image, box):
    """若文字所在区域被纯色/圆角矩形底框包裹（如暗红品牌角标），沿同色像素自动把框扩满至整个底框边缘，避免顶边/底边残留细红线。"""
    import cv2
    import numpy as np

    w, h = im.size
    x0, y0, x1, y1 = [int(v) for v in box]
    ref_h = min(h, max(int(w * 1.1), 600))
    rw = min(w, max(x1 + 40, int(w * 0.42)))
    rh = min(h, max(y1 + 40, int(ref_h * 0.28)))
    crop = np.array(im.crop((0, 0, rw, rh)).convert("RGB"))
    lab = cv2.cvtColor(crop, cv2.COLOR_RGB2LAB).astype(np.float32)

    # 在文字框内部与紧贴外缘 6px 采样本色（角标底色是占面积最多的主色）
    sx0, sy0 = max(0, x0 - 4), max(0, y0 - 4)
    sx1, sy1 = min(rw, x1 + 4), min(rh, y1 + 4)
    sub = lab[sy0:sy1, sx0:sx1].reshape(-1, 3)
    if sub.size < 30:
        return [x0, y0, x1, y1]
    # 排除高亮度文字（如白字）或深色文字，取与 ROI 周边背景差异最大的主导色块中值
    border_px = np.concatenate([
        lab[:rh, max(0, rw - 14):rw].reshape(-1, 3),
        lab[max(0, rh - 14):rh, :rw].reshape(-1, 3),
    ], axis=0)
    bg_med = np.median(border_px, axis=0)
    sub_dist = np.linalg.norm(sub - bg_med, axis=1)
    fg = sub[sub_dist >= 24.0]
    if fg.shape[0] < max(20, int(sub.shape[0] * 0.25)):
        return [x0, y0, x1, y1]
    badge_color = np.median(fg, axis=0)

    # 找到与该底框主色接近的所有像素，取包含原文字框中心的连通域
    similar = (np.linalg.norm(lab - badge_color, axis=2) <= 28.0).astype(np.uint8) * 255
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
    similar = cv2.morphologyEx(similar, cv2.MORPH_CLOSE, k_close, iterations=2)
    num, labels, stats, _ = cv2.connectedComponentsWithStats(similar, connectivity=8)
    best = None
    for lbl in range(1, num):
        cx0 = int(stats[lbl, cv2.CC_STAT_LEFT])
        cy0 = int(stats[lbl, cv2.CC_STAT_TOP])
        cw = int(stats[lbl, cv2.CC_STAT_WIDTH])
        ch = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        cx1, cy1 = cx0 + cw, cy0 + ch
        if cw > int(w * 0.38) or ch > int(ref_h * 0.24):
            continue
        # 必须覆盖原文字框核心区域
        ov_x = min(x1, cx1) - max(x0, cx0)
        ov_y = min(y1, cy1) - max(y0, cy0)
        if ov_x >= (x1 - x0) * 0.5 and ov_y >= (y1 - y0) * 0.5:
            area = cw * ch
            if best is None or area > best[0]:
                best = (area, [min(x0, cx0), min(y0, cy0), max(x1, cx1), max(y1, cy1)])
    if best:
        bx0, by0, bx1, by1 = best[1]
        return [max(0, bx0 - 3), max(0, by0 - 3), min(w, bx1 + 3), min(h, by1 + 3)]
    return [x0, y0, x1, y1]


def _detect_logo_ocr(im: Image.Image, all_ocr, settings=None):
    """检测左上角含明确品牌名/商标词的无底框品牌文字水印（绝不碰商品卖点标题）。"""
    w, h = im.size
    ref_h = min(h, max(int(w * 1.1), 600))
    brand_terms = _brand_terms(settings)
    hit_boxes = []
    hit_texts = []
    for entry in all_ocr or []:
        try:
            poly, txt = entry[0], (entry[1] or "").strip()
        except Exception:
            continue
        if not txt:
            continue
        xs = [float(p[0]) for p in poly]
        ys = [float(p[1]) for p in poly]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        # 严格限制在左上角品牌区
        if x0 > w * 0.18 or y0 > ref_h * 0.14 or x1 > w * 0.42 or y1 > ref_h * 0.22:
            continue
        matched = bool(BRAND_HINT_RE.search(txt)) or any(t in txt for t in brand_terms)
        if matched:
            hit_boxes.append([x0, y0, x1, y1])
            hit_texts.append(txt)
    if not hit_boxes:
        return None
    ux0 = max(0, int(min(b[0] for b in hit_boxes)) - 8)
    uy0 = max(0, int(min(b[1] for b in hit_boxes)) - 8)
    ux1 = min(w, int(max(b[2] for b in hit_boxes)) + 8)
    uy1 = min(h, int(max(b[3] for b in hit_boxes)) + 8)
    # 若文字外包有圆角底框（如红底「宜爱家」角标），自动将选区扩满至整个底框边缘，彻底杜绝残留红边
    full_box = _expand_box_to_solid_badge(im, [ux0, uy0, ux1, uy1])
    return dict(box=full_box, source="ocr_brand", label="左上角品牌水印：" + " / ".join(hit_texts[:2]))


def _detect_logo_vlm(im: Image.Image, settings=None):
    """用极小裁片调用视觉模型识别透明底/纯图形左上角品牌 Logo（仅在本地 CV 未检出且开启 AI 时按需调用）。"""
    if not settings:
        return None
    import numpy as np
    w, h = im.size
    ref_h = min(h, max(int(w * 1.1), 600))
    rw = min(w, max(240, int(w * 0.44)))
    rh = min(h, max(160, int(ref_h * 0.28)))
    crop = im.crop((0, 0, rw, rh)).convert("RGB")
    # 左上角几乎是纯色空白（无任何图文）则 0 费用跳过
    arr = np.array(crop)
    if float(np.std(arr)) < 6.5:
        return None
    # 检查边缘与内部差异，如果完全平滑渐变没有高频笔画/图标也 0 费用跳过
    import cv2
    edges = cv2.Canny(cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY), 50, 150)
    if int(np.count_nonzero(edges)) < 45:
        return None

    try:
        from . import design_models
        vcfg = design_models.resolve_config(settings, "vision")
        if not (vcfg.get("base") and vcfg.get("key") and vcfg.get("model")):
            return None
        # 缩到最大 384px 传给视觉模型，极省 Token（每次不到 0.001 元）
        send_im = crop.copy()
        send_im.thumbnail((384, 384), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        send_im.save(buf, "JPEG", quality=86)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        prompt = (
            "你看到的是电商商品图最左上角的局部区域。请严格判断这个区域中是否贴有「品牌Logo、商标图形、品牌角标、店铺标志或品牌水印」。\n"
            "注意区分：\n"
            "- 属于品牌Logo：独立角标、品牌名称+商标图标、店铺/品牌徽章、英文品牌商标、角落水印。\n"
            "- 绝对不是品牌Logo（必须返回 has_logo=false）：商品大标题/卖点文案（如“第三代记忆棉芯”“96.2%聚酯纤维”“B型曲面”“柔软透气”）、普通促销标签、商品本体实拍画面、纯装饰线条。\n"
            "只输出 JSON：{\"has_logo\": true或false, \"label\": \"简短说明\", \"box_1000\": [x0, y0, x1, y1]}\n"
            "其中 box_1000 是紧贴品牌Logo本身的 0~1000 归一化坐标（仅当 has_logo=true 时填写，否则为 []）。"
        )
        messages = [
            {"role": "system", "content": "你是严谨的电商图片质检员，只返回合法 JSON。"},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
                {"type": "text", "text": prompt},
            ]},
        ]
        out = design_models.call_json(settings, "vision", messages, max_tokens=220, timeout=45, thinking_budget=0)
        if not isinstance(out, dict) or not out.get("has_logo"):
            return None
        b = out.get("box_1000") or []
        if not (isinstance(b, list) and len(b) == 4):
            return None
        x0 = max(0, min(rw - 1, int(round(float(b[0]) * rw / 1000.0))))
        y0 = max(0, min(rh - 1, int(round(float(b[1]) * rh / 1000.0))))
        x1 = max(x0 + 1, min(rw, int(round(float(b[2]) * rw / 1000.0))))
        y1 = max(y0 + 1, min(rh, int(round(float(b[3]) * rh / 1000.0))))
        bw, bh = x1 - x0, y1 - y0
        if bw < 20 or bh < 14 or bw > int(rw * 0.96) or bh > int(rh * 0.96):
            return None
        label = str(out.get("label") or "左上角品牌Logo").strip()[:30]
        return dict(box=[x0, y0, x1, y1], source="vlm_logo", label=label)
    except Exception:
        return None


def _ocr_in_box(box, all_ocr):
    x0, y0, x1, y1 = [float(v) for v in box]
    texts = []
    for entry in all_ocr or []:
        try:
            poly, txt = entry[0], (entry[1] or "").strip()
        except Exception:
            continue
        if not txt:
            continue
        xs = [float(p[0]) for p in poly]
        ys = [float(p[1]) for p in poly]
        cx, cy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
        if (x0 - 8) <= cx <= (x1 + 8) and (y0 - 8) <= cy <= (y1 + 8):
            texts.append(txt)
    return texts


def _confirm_badge_is_brand(im: Image.Image, box, all_ocr, settings=None, use_ai=True):
    """核实 CV 找到的左上角独立色块是「品牌 Logo」而不是「商品卖点小标签」。"""
    texts = _ocr_in_box(box, all_ocr)
    joined = " ".join(texts)
    brand_terms = _brand_terms(settings)

    # 1) 明确命中当前品牌名或品牌标志词 -> 0 元直接确认！
    if joined and (BRAND_HINT_RE.search(joined) or any(t in joined for t in brand_terms)):
        return True, "左上角品牌角标：" + joined[:24]

    # 2) 明确命中商品卖点/功能/工艺/规格词（如「高低枕更适配」「0压深睡感」）-> 直接排除！
    if joined and SELLING_POINT_RE.search(joined):
        return False, ""

    # 3) 未知文本或纯图形角标：若开启 AI，花极小代价请视觉模型核实真假品牌标
    if use_ai and settings:
        vlm = _detect_logo_vlm(im, settings=settings)
        if vlm:
            return True, vlm.get("label") or "左上角品牌角标"
        return False, ""

    # 4) 纯本地 0 元模式下的保守几何判断：必须非常贴近左上角边缘且不是扁平单行卖点胶囊
    w, h = im.size
    ref_h = min(h, max(int(w * 1.1), 600))
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    ar = bw / float(max(1, bh))
    if x0 <= int(w * 0.05) and y0 <= int(ref_h * 0.05) and ar <= 3.5:
        return True, "左上角品牌角标"
    return False, ""


def detect_top_left_logo(im: Image.Image, all_ocr=None, settings=None, use_ai=True):
    """综合检测左上角品牌 Logo，返回 {box:[x0,y0,x1,y1], source, label} 或 None。"""
    im = ImageOps.exif_transpose(im).convert("RGB")
    if all_ocr is None:
        from . import detail_check
        all_ocr = detail_check._ocr_image(im)

    # 1) 本地 CV 检测独立底色品牌角标 + 品牌/卖点语义复核（防误删卖点小胶囊）
    hit = _detect_badge_cv(im)
    if hit:
        ok_brand, label = _confirm_badge_is_brand(im, hit["box"], all_ocr, settings=settings, use_ai=use_ai)
        if ok_brand:
            hit["label"] = label
            return hit

    # 2) 本地 OCR 检测左上角显式品牌文字水印（0 费用）
    hit = _detect_logo_ocr(im, all_ocr, settings=settings)
    if hit:
        return hit

    # 3) 若允许 AI，轻量视觉复核左上角是否存在透明底/纯图形其他品牌 Logo
    if use_ai and settings:
        hit = _detect_logo_vlm(im, settings=settings)
        if hit:
            return hit

    return None


def _ring_background_stats(arr_rgb, x0, y0, x1, y1):
    """采样 logo_box 外围干净背景环带，评估背景是否纯平滑（纯白/柔和蓝天/纯墙面）还是带结构边缘（窗框/床架/窗帘）。"""
    import numpy as np

    h, w = arr_rgb.shape[:2]
    pad = 14
    ox0, oy0 = max(0, x0 - pad), max(0, y0 - pad)
    ox1, oy1 = min(w, x1 + pad), min(h, y1 + pad)
    ring_mask = np.ones((oy1 - oy0, ox1 - ox0), dtype=bool)
    ring_mask[(y0 - oy0):(y1 - oy0), (x0 - ox0):(x1 - ox0)] = False
    ring_px = arr_rgb[oy0:oy1, ox0:ox1][ring_mask]
    if ring_px.size == 0:
        return 99.0
    sub = arr_rgb[oy0:oy1, ox0:ox1].astype(np.float32)
    gx = np.abs(np.diff(sub, axis=1, prepend=sub[:, :1, :])).mean(axis=2)
    gy = np.abs(np.diff(sub, axis=0, prepend=sub[:1, :, :])).mean(axis=2)
    grad = (gx + gy)[ring_mask]
    # p98 梯度能精准捕捉窗框/床架/窗帘等局部硬边缘：纯蓝天/纯墙面 < 4.0，窗框/床架/窗帘 >= 7.0
    p98_grad = float(np.percentile(grad, 98)) if grad.size else 99.0
    return p98_grad


def _erase_smooth_background(im: Image.Image, box):
    """针对纯色/柔和渐变背景的左上角 Logo，用边界拟合平滑重建 + 轻羽化融合，0 元且绝对无痕无偏色。"""
    import cv2
    import numpy as np

    arr = np.array(im.convert("RGB"), dtype=np.float32)
    h, w = arr.shape[:2]
    x0, y0, x1, y1 = [int(v) for v in box]
    pad = 5
    mx0, my0 = max(0, x0 - pad), max(0, y0 - pad)
    mx1, my1 = min(w, x1 + pad), min(h, y1 + pad)
    bw, bh = mx1 - mx0, my1 - my0

    # 用最小二乘拟合二维线性平面颜色 f(x, y) = a*x + b*y + c（完美贴合纯白底、纯灰墙、线性渐变天空！）
    ring_pad = 18
    rx0, ry0 = max(0, mx0 - ring_pad), max(0, my0 - ring_pad)
    rx1, ry1 = min(w, mx1 + ring_pad), min(h, my1 + ring_pad)
    ys, xs = np.mgrid[ry0:ry1, rx0:rx1]
    in_box = (xs >= mx0) & (xs < mx1) & (ys >= my0) & (ys < my1)
    sample_mask = ~in_box
    sx = xs[sample_mask].astype(np.float32)
    sy = ys[sample_mask].astype(np.float32)
    if sx.size >= 20:
        A = np.stack([sx, sy, np.ones_like(sx)], axis=1)
        ty, tx = np.mgrid[my0:my1, mx0:mx1]
        T = np.stack([tx.ravel().astype(np.float32), ty.ravel().astype(np.float32), np.ones(bw * bh, dtype=np.float32)], axis=1)
        patch = np.zeros((bh, bw, 3), dtype=np.float32)
        for ch in range(3):
            sv = arr[ry0:ry1, rx0:rx1, ch][sample_mask]
            # 去掉最极端的 5% 异常像素，防边缘沾到其他元素干扰拟合
            lo, hi = np.percentile(sv, [5, 95])
            keep = (sv >= lo) & (sv <= hi)
            if np.count_nonzero(keep) < 10:
                keep = np.ones_like(sv, dtype=bool)
            coef, _, _, _ = np.linalg.lstsq(A[keep], sv[keep], rcond=None)
            patch[:, :, ch] = np.clip((T @ coef).reshape(bh, bw), 0, 255)

        # 同时计算一张 TELEA 平滑过渡层做边界自然衔接
        arr_u8 = arr.astype(np.uint8)
        mask_u8 = np.zeros((h, w), dtype=np.uint8)
        mask_u8[my0:my1, mx0:mx1] = 255
        inp = cv2.inpaint(arr_u8[:, :, ::-1], mask_u8, 6, cv2.INPAINT_TELEA)[:, :, ::-1].astype(np.float32)

        # 距离边界 6px 内从原图平滑过渡到平面重建，彻底消除任何接缝
        dist_edge = np.minimum(
            np.minimum(np.arange(bh)[:, None], bh - 1 - np.arange(bh)[:, None]),
            np.minimum(np.arange(bw)[None, :], bw - 1 - np.arange(bw)[None, :]),
        ).astype(np.float32)
        # 靠画面最左/最顶边（贴边位置）不需要从外部原图过渡
        if mx0 == 0:
            dist_edge = np.minimum(
                np.minimum(np.arange(bh)[:, None], bh - 1 - np.arange(bh)[:, None]),
                (bw - 1 - np.arange(bw)[None, :]),
            ).astype(np.float32)
        if my0 == 0:
            dist_edge = np.minimum(
                (bh - 1 - np.arange(bh)[:, None]),
                np.minimum(np.arange(bw)[None, :], bw - 1 - np.arange(bw)[None, :]),
            ).astype(np.float32)
        if mx0 == 0 and my0 == 0:
            dist_edge = np.minimum(
                (bh - 1 - np.arange(bh)[:, None]),
                (bw - 1 - np.arange(bw)[None, :]),
            ).astype(np.float32)

        w_plane = np.clip(dist_edge / 8.0, 0.0, 1.0)[:, :, None]
        blended = patch * (0.85 * w_plane + 0.15) + inp[my0:my1, mx0:mx1] * (1.0 - (0.85 * w_plane + 0.15))
        # 对最外 3px 做微羽化贴回
        alpha = np.clip((dist_edge + 1.0) / 4.0, 0.0, 1.0)[:, :, None]
        arr[my0:my1, mx0:mx1] = blended * alpha + arr[my0:my1, mx0:mx1] * (1.0 - alpha)
        return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))

    # 极小兜底
    arr_u8 = arr.astype(np.uint8)
    mask_u8 = np.zeros((h, w), dtype=np.uint8)
    mask_u8[my0:my1, mx0:mx1] = 255
    inp = cv2.inpaint(arr_u8[:, :, ::-1], mask_u8, 6, cv2.INPAINT_TELEA)[:, :, ::-1]
    return Image.fromarray(inp)


def _verify_logo_gone(orig_im: Image.Image, result_im: Image.Image, box, settings=None):
    """严格复检左上角 Logo 是否真正被彻底清除且未生成新色块/乱码异物。"""
    import cv2
    import numpy as np
    from . import detail_check

    w, h = orig_im.size
    x0, y0, x1, y1 = [int(v) for v in box]
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)
    # 1) 核心区域像素变化检查：若和原图几乎一模一样，说明模型偷懒原样返回！
    ix0, iy0 = min(w - 1, x0 + int(bw * 0.15)), min(h - 1, y0 + int(bh * 0.15))
    ix1, iy1 = max(ix0 + 1, x1 - int(bw * 0.15)), max(iy0 + 1, y1 - int(bh * 0.15))
    a_orig = np.array(orig_im.crop((ix0, iy0, ix1, iy1)).convert("RGB"), dtype=np.float32)
    a_res = np.array(result_im.crop((ix0, iy0, ix1, iy1)).convert("RGB"), dtype=np.float32)
    mean_diff = float(np.mean(np.abs(a_orig - a_res)))
    if mean_diff < 18.0:
        return False

    # 2) 不能再检出同类 CV 色块角标（覆盖原框 >= 20%）
    re_badge = _detect_badge_cv(result_im)
    if re_badge:
        rb = re_badge["box"]
        ov_x = max(0, min(x1, rb[2]) - max(x0, rb[0]))
        ov_y = max(0, min(y1, rb[3]) - max(y0, rb[1]))
        if (ov_x * ov_y) >= (bw * bh) * 0.20:
            return False

    # 3) 异物高饱和色块复检：检查修完后的 logo_box 内部是否出现了原外圈背景中完全不存在的高饱和/强反差异物色块（如乱画假红标）
    pad = 16
    ox0, oy0 = max(0, x0 - pad), max(0, y0 - pad)
    ox1, oy1 = min(w, x1 + pad), min(h, y1 + pad)
    res_arr = np.array(result_im.crop((ox0, oy0, ox1, oy1)).convert("RGB"))
    res_lab = cv2.cvtColor(res_arr, cv2.COLOR_RGB2LAB).astype(np.float32)
    res_hsv = cv2.cvtColor(res_arr, cv2.COLOR_RGB2HSV).astype(np.float32)
    ring_m = np.ones((oy1 - oy0, ox1 - ox0), dtype=bool)
    ring_m[(y0 - oy0):(y1 - oy0), (x0 - ox0):(x1 - ox0)] = False
    in_m = ~ring_m
    if np.any(ring_m) and np.any(in_m):
        ring_lab = res_lab[ring_m]
        in_lab = res_lab[in_m]
        # 比较每个内部像素与外围背景主色（20/50/80分位）的最小色差，若大片像素远超背景色域且高饱和，则为假色块异物！
        ring_sat_p95 = float(np.percentile(res_hsv[ring_m][:, 1], 95))
        in_sat = res_hsv[in_m][:, 1]
        foreign_sat_ratio = float(np.mean(in_sat > max(95.0, ring_sat_p95 + 55.0)))
        if foreign_sat_ratio > 0.04:
            return False
        ring_med = np.median(ring_lab, axis=0)
        in_dist = np.linalg.norm(in_lab - ring_med, axis=1)
        ring_dist_p98 = float(np.percentile(np.linalg.norm(ring_lab - ring_med, axis=1), 98))
        if float(np.mean(in_dist > max(48.0, ring_dist_p98 + 25.0))) > 0.08:
            return False

    # 4) 对结果图局部 logo 区域做 OCR 复检：绝不能残留原品牌字或新生成任何文字
    rx0, ry0 = max(0, x0 - 6), max(0, y0 - 6)
    rx1, ry1 = min(w, x1 + 6), min(h, y1 + 6)
    roi_ocr = detail_check._ocr_image(result_im.crop((rx0, ry0, rx1, ry1)))
    if roi_ocr:
        return False

    return True


def _pre_erase_inpaint(im: Image.Image, box):
    """用 OpenCV TELEA 对 logo_box 做物理预清标，彻底抹去红标与品牌文字，作为 AI 纹理精修的干净底图。"""
    import cv2
    import numpy as np

    arr = np.array(im.convert("RGB"))[:, :, ::-1].copy()
    h, w = arr.shape[:2]
    x0, y0, x1, y1 = [int(v) for v in box]
    pad = 7
    mx0, my0 = max(0, x0 - pad), max(0, y0 - pad)
    mx1, my1 = min(w, x1 + pad), min(h, y1 + pad)
    mask = np.zeros((h, w), dtype=np.uint8)
    mask[my0:my1, mx0:mx1] = 255
    inpainted = cv2.inpaint(arr, mask, 7, cv2.INPAINT_TELEA)
    return Image.fromarray(inpainted[:, :, ::-1])


def remove_top_left_logo(im: Image.Image, logo_info=None, all_ocr=None, settings=None, use_ai=True):
    """检测并无痕去除图片左上角品牌 Logo。

    返回 (处理后 PIL.Image, removed_bool, method_str, info_dict_or_None)。
    若未检测到左上角品牌 Logo，返回 (原图, False, 'none', None)。
    """
    im = ImageOps.exif_transpose(im).convert("RGB")
    info = logo_info if logo_info is not None else detect_top_left_logo(im, all_ocr=all_ocr, settings=settings, use_ai=use_ai)
    if not info or not info.get("box"):
        return im, False, "none", None

    import numpy as np
    w, h = im.size
    # 始终尝试自动扩满至完整底框（防止 OCR 框留出一丝顶部/底部红边）
    full_box = _expand_box_to_solid_badge(im, info["box"])
    x0, y0, x1, y1 = [int(v) for v in full_box]
    info = dict(info, box=[x0, y0, x1, y1])

    arr = np.array(im)
    complexity = _ring_background_stats(arr, x0, y0, x1, y1)

    # 1) 纯平滑/渐变背景（p98 梯度 < 5.5，如纯白、浅灰墙、柔和蓝天）：平面梯度拟合重建，0 元、秒出、0 偏色！
    if complexity < 5.5 or not (use_ai and settings):
        cleaned = _erase_smooth_background(im, [x0, y0, x1, y1])
        return cleaned, True, "local_logo_clean", info

    # 2) 带结构边缘的实景背景（窗框、铁床架、护墙板、窗帘褶皱）且允许 AI：
    #    【关键抗偷懒 & 防假标机制】先物理抹空整个角标，再用纯正向摄影修复语言（不含“红框/Logo/文字”等反向联想词）
    #    让千问自然补全墙面与窗框/床架结构，贴回后做严格四重复检！
    pre_erased = _pre_erase_inpaint(im, [x0, y0, x1, y1])
    try:
        from . import ai_image
        with ai_image.using_config(settings):
            if ai_image.config().get("ok"):
                side = min(w, h, max(448, max(x1, y1) + 180))
                patch = pre_erased.crop((0, 0, side, side))
                prompt = (
                    "这是一张室内卧室实拍照片的局部画面。图片左上角一小块位置有轻微模糊涂抹痕迹，"
                    "请只对左上角这块模糊区域进行摄影级画质修复，自然顺滑地延续周围原本的空白素色墙面、窗框线条、床架轮廓与柔和光线，"
                    "使左上角保持干净空旷、与周围室内背景浑然一体；图片其余全部区域与构图保持100%原样不变。"
                )
                with tempfile.TemporaryDirectory() as td:
                    pp = Path(td) / "logo_patch.png"
                    patch.save(pp, "PNG")
                    edited = ai_image.edit(str(pp), prompt, timeout=180, long_edge=side, tone=False, aspect="1:1")
                if edited.size != patch.size:
                    edited = edited.resize(patch.size, Image.Resampling.LANCZOS)
                merged = im.copy()
                mask = Image.new("L", (side, side), 0)
                md = ImageDraw.Draw(mask)
                pad = 10
                md.rectangle([max(0, x0 - pad), max(0, y0 - pad), min(side, x1 + pad), min(side, y1 + pad)], fill=255)
                mask = mask.filter(ImageFilter.GaussianBlur(4))
                merged.paste(edited, (0, 0), mask)
                edited.close()

                if _verify_logo_gone(im, merged, [x0, y0, x1, y1], settings=settings):
                    pre_erased.close()
                    return merged, True, "ai_logo_clean", info
                merged.close()
    except Exception:
        pass

    # 3) 兜底：直接返回已物理清标的干净本地重建图（保证 100% 彻底去除 Logo）
    return pre_erased, True, "local_logo_clean", info
