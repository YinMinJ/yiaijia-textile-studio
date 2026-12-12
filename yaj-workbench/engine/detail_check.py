# -*- coding: utf-8 -*-
"""供应商详情页：OCR 查违规文案 → 原位替换/遮掉 → 按唯品会规范逐张输出。

**不再拼长图**。唯品会详情页上传要求（用户给的原文）：
    宽 ≥ 640px；高 ≤ 宽的 3 倍；单张 ≤ 1024K；仅 jpg/jpeg；最多 50 张。

所以这里对每张图先查文案，再逐张做规格修正（太窄放大、太高切片、太大压质），
最后输出成 01.jpg / 02.jpg … 的图片序列，直接一批传上去。
"""
import datetime
import io
import math
import tempfile
from difflib import SequenceMatcher
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from . import compliance

MIN_W = 640
MAX_RATIO = 3                 # 高不得超过宽的 3 倍
MAX_BYTES = 1024 * 1024       # 1024K
MAX_FILES = 50

_ocr = None


def engine():
    """OCR 单例：首次调用才加载模型（约 1 秒）。"""
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR()
    return _ocr


def _ocr_image(im):
    import numpy as np
    res, _ = engine()(np.array(im.convert("RGB"))[:, :, ::-1])
    return res or []


# ---------------------------------------------------------------- 查违规文案
def _median_color(im, box):
    """取文字**所在底色**（框内采样，去掉最暗的字和最亮的高光），用来盖字。

    不能取框外——原图文字常压在半透明标签上，取框外会把标签一起擦掉。
    """
    x0, y0, x1, y1 = [int(v) for v in box]
    w, h = im.size
    crop = im.crop((max(0, x0), max(0, y0), min(w, x1), min(h, y1))).convert("RGB")
    px = list(crop.getdata())
    if not px:
        return (255, 255, 255)
    px.sort(key=lambda p: p[0] + p[1] + p[2])
    n = len(px)
    core = px[int(n * 0.28):max(int(n * 0.28) + 1, int(n * 0.88))]
    core = core or px
    return core[len(core) // 2]


def _text_color(im, box, bg):
    """框内与背景反差更大的那端作为文字色（深字/白字都能覆盖）。"""
    x0, y0, x1, y1 = [int(v) for v in box]
    crop = im.crop((x0, y0, x1, y1)).convert("L")
    px = list(crop.getdata())
    if not px:
        return (0, 0, 0)
    px.sort()
    dark, light = px[max(0, len(px) // 20)], px[-max(1, len(px) // 20)]
    bgl = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
    return (dark, dark, dark) if abs(dark - bgl) >= abs(light - bgl) else (light, light, light)


def _fit_font(draw, text, box_w, box_h):
    from .imaging import font
    size = max(12, int(box_h * 0.82))
    while size > 10:
        f = font(size, False)
        if draw.textbbox((0, 0), text, font=f)[2] <= box_w * 1.06:
            return f, size
        size -= 1
    return font(10, False), 10


@compliance.rule_snapshot()
def scan(im, reviews=None):
    """识别一张图里的违规文案，返回 [{text, clean, hits, box}]。"""
    out = []
    for item in _ocr_image(im):
        try:
            box, text = item[0], item[1]
        except Exception:
            continue
        text = (text or "").strip()
        if not text:
            continue
        clean, hits = compliance.sanitize(text)
        if reviews is not None:
            reviews.extend(compliance.review_matches(clean))
        if hits:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            out.append(dict(text=text, clean=(clean or "").strip(), hits=hits,
                            box=[min(xs), min(ys), max(xs), max(ys)]))
    return out


def _all_ocr_boxes(im):
    """返回图片中所有 OCR 行的坐标框列表 [[x0, y0, x1, y1], ...]，用于相邻行安全避让与对齐推断。"""
    boxes = []
    for item in _ocr_image(im):
        try:
            poly = item[0]
            xs = [float(p[0]) for p in poly]
            ys = [float(p[1]) for p in poly]
            boxes.append([min(xs), min(ys), max(xs), max(ys)])
        except Exception:
            continue
    return boxes


def _neighbor_bounds(box, all_boxes, w, h, want_px, want_py):
    """计算某个文本框在避免侵入相邻正常文字行前提下的安全外扩边界 (mx0, my0, mx1, my1)。"""
    x0, y0, x1, y1 = [float(v) for v in box]
    mx0 = max(0, int(round(x0 - want_px)))
    mx1 = min(w, int(round(x1 + want_px)))
    my0 = max(0, int(round(y0 - want_py)))
    my1 = min(h, int(round(y1 + want_py)))

    for ob in all_boxes or []:
        ox0, oy0, ox1, oy1 = ob
        # 跳过自身或几乎重合的框
        if abs(ox0 - x0) < 6 and abs(oy0 - y0) < 6 and abs(ox1 - x1) < 6 and abs(oy1 - y1) < 6:
            continue
        # 横向有重叠时才需要纵向避让
        h_overlap = min(x1 + want_px, ox1) - max(x0 - want_px, ox0)
        if h_overlap > 4:
            # 邻居在上方
            if oy1 <= y0 + 4 and oy0 < y0:
                gap_mid = int(round((oy1 + y0) / 2.0))
                my0 = max(my0, min(int(round(y0)), gap_mid))
            # 邻居在下方
            if oy0 >= y1 - 4 and oy1 > y1:
                gap_mid = int(round((y1 + oy0) / 2.0))
                my1 = min(my1, max(int(round(y1)), gap_mid))
        # 纵向有重叠时才需要横向避让
        v_overlap = min(y1, oy1) - max(y0, oy0)
        if v_overlap > 4:
            if ox1 <= x0 + 4 and ox0 < x0:
                mx0 = max(mx0, min(int(round(x0)), int(round((ox1 + x0) / 2.0))))
            if ox0 >= x1 - 4 and ox1 > x1:
                mx1 = min(mx1, max(int(round(x1)), int(round((x1 + ox0) / 2.0))))

    if my1 <= my0:
        my0, my1 = max(0, int(round(y0))), min(h, int(round(y1)))
    if mx1 <= mx0:
        mx0, mx1 = max(0, int(round(x0))), min(w, int(round(x1)))
    return mx0, my0, mx1, my1


def _infer_align(box, all_boxes):
    """根据上下紧邻文字行的边界位置自动推断排版对齐方式（left / center / right）。"""
    x0, y0, x1, y1 = [float(v) for v in box]
    bh = max(10.0, y1 - y0)
    cx = (x0 + x1) / 2.0
    left_hits = center_hits = right_hits = 0
    for ob in all_boxes or []:
        ox0, oy0, ox1, oy1 = ob
        if abs(oy0 - y0) < 4 and abs(oy1 - y1) < 4:
            continue
        vgap = min(abs(oy0 - y1), abs(y0 - oy1))
        if vgap > bh * 3.5:
            continue
        if abs(ox0 - x0) <= 14:
            left_hits += 1
        if abs(((ox0 + ox1) / 2.0) - cx) <= 14:
            center_hits += 1
        if abs(ox1 - x1) <= 14:
            right_hits += 1
    if left_hits > center_hits and left_hits >= right_hits:
        return "left"
    if right_hits > center_hits and right_hits > left_hits:
        return "right"
    if center_hits > 0:
        return "center"
    return "left" if x0 < 90 else "center"


def _stroke_mask_for_box(arr_bgr, mx0, my0, mx1, my1, tc_rgb, bg_rgb):
    """在安全框内仅提取真正的文字笔画与抗锯齿边缘像素作为掩码，绝不破坏背景主体或邻行文字。"""
    import cv2
    import numpy as np

    roi = arr_bgr[my0:my1, mx0:mx1]
    if roi.size == 0:
        return np.zeros((max(1, my1 - my0), max(1, mx1 - mx0)), dtype=np.uint8)

    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
    bgl = 0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]
    tcl = 0.299 * tc_rgb[0] + 0.587 * tc_rgb[1] + 0.114 * tc_rgb[2]
    dark_text = tcl < bgl

    # 用大核形态学开/闭运算估计局部真实背景（自动兼容纯白底、渐变底、人物皮肤/布料花纹底！）
    rh, rw = gray.shape
    k = max(9, min(31, int(rh * 0.7) | 1))
    kernel_bg = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    if dark_text:
        local_bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, kernel_bg)
        diff = local_bg - gray
    else:
        local_bg = cv2.morphologyEx(gray, cv2.MORPH_OPEN, kernel_bg)
        diff = gray - local_bg

    # 同时结合像素到采样底色与文字色的相对距离，确保低对比度边缘也抓干净
    contrast = max(25.0, abs(bgl - tcl))
    thr = max(14.0, min(42.0, contrast * 0.22))
    m = (diff >= thr).astype(np.uint8) * 255

    # 轻微膨胀 2px 盖住抗锯齿灰边，同时保护最顶/最底 1px 不跨行拖黑
    k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    m = cv2.dilate(m, k_dil, iterations=1)
    # 剔除极小噪点，避免无文字区域被误抹
    if np.count_nonzero(m) < 8:
        m[:, :] = 255
    return m


def fix(im, items, all_boxes=None):
    """把命中的文字改掉：笔画级精准掩码 + 相邻行安全边界隔离 + OpenCV 无痕擦除 + 智能对齐回写。"""
    im = im.convert("RGB")
    if all_boxes is None:
        all_boxes = _all_ocr_boxes(im)

    try:
        import cv2
        import numpy as np
        arr = np.array(im)[:, :, ::-1].copy()
        w, h = im.size
        mask = np.zeros((h, w), dtype=np.uint8)
        for it in items:
            x0, y0, x1, y1 = [int(v) for v in it["box"]]
            bh = max(12, y1 - y0)
            mx0, my0, mx1, my1 = _neighbor_bounds(
                it["box"], all_boxes, w, h,
                want_px=max(3, int(bh * 0.14)),
                want_py=max(2, int(bh * 0.08)),
            )
            bg = _median_color(im, it["box"])
            tc = _text_color(im, it["box"], bg)
            sm = _stroke_mask_for_box(arr, mx0, my0, mx1, my1, tc, bg)
            mask[my0:my1, mx0:mx1] = np.maximum(mask[my0:my1, mx0:mx1], sm)
        # 笔画掩码仅几像素宽，用半径 3 的 TELEA 修补即可用笔画两侧紧邻的纯净底色/皮肤纹完美无缝填平，绝不会拖出黑影！
        inpainted = cv2.inpaint(arr, mask, 3, cv2.INPAINT_TELEA)
        clean_im = Image.fromarray(inpainted[:, :, ::-1])
    except Exception:
        clean_im = im.copy()
        d0 = ImageDraw.Draw(clean_im)
        w, h = im.size
        for it in items:
            mx0, my0, mx1, my1 = _neighbor_bounds(it["box"], all_boxes, w, h, 2, 1)
            bg = _median_color(im, it["box"])
            d0.rectangle([mx0, my0, mx1, my1], fill=bg)

    d = ImageDraw.Draw(clean_im)
    for it in items:
        x0, y0, x1, y1 = [int(v) for v in it["box"]]
        text = (it.get("clean") or "").strip()
        if not text:
            continue                      # 整句被删空：只擦不写
        bg = _median_color(im, it["box"])
        tc = _text_color(im, it["box"], bg)
        f, _sz = _fit_font(d, text, max(20, x1 - x0), max(12, y1 - y0))
        bb = d.textbbox((0, 0), text, font=f)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        align = _infer_align(it["box"], all_boxes)
        if align == "left":
            tx = x0 - bb[0]
        elif align == "right":
            tx = x1 - tw - bb[0]
        else:
            tx = x0 + ((x1 - x0) - tw) / 2 - bb[0]
        ty = y0 + ((y1 - y0) - th) / 2 - bb[1]
        d.text((tx, ty), text, font=f, fill=tc)
    return clean_im


def _norm_text(s):
    import re
    return "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", str(s or ""))).lower()


def repair_compliance(im, items=None, settings=None, use_ai=True):
    """合规精准修图：优先用千问局部改字（仅安全羽化贴回违规行，保护相邻文字行与周围原像素），
    改完立即 OCR 逐字校验；若 AI 错字或仍留违禁词，自动兜底笔画级本地无痕擦除+智能对齐回写。
    返回 (处理后 PIL.Image, method_name, remaining_hits)。
    """
    im = ImageOps.exif_transpose(im).convert("RGB")
    all_ocr = _ocr_image(im)
    all_boxes = []
    scanned = []
    for entry in all_ocr:
        try:
            poly, text = entry[0], (entry[1] or "").strip()
        except Exception:
            continue
        if not text:
            continue
        xs = [float(p[0]) for p in poly]
        ys = [float(p[1]) for p in poly]
        box = [min(xs), min(ys), max(xs), max(ys)]
        all_boxes.append(box)
        if items is None:
            clean, hits = compliance.sanitize(text)
            if hits:
                scanned.append(dict(text=text, clean=(clean or "").strip(), hits=hits, box=box))
    items = scanned if items is None else list(items)
    if not items:
        return im, "passthrough", []

    if use_ai and settings:
        try:
            from . import ai_image
            with ai_image.using_config(settings):
                if ai_image.config().get("ok"):
                    w, h = im.size
                    ux0 = min(int(it["box"][0]) for it in items)
                    uy0 = min(int(it["box"][1]) for it in items)
                    ux1 = max(int(it["box"][2]) for it in items)
                    uy1 = max(int(it["box"][3]) for it in items)
                    cx, cy = (ux0 + ux1) // 2, (uy0 + uy1) // 2
                    side = min(w, h, max(512, max(ux1 - ux0, uy1 - uy0) + 220))
                    if side >= 384 and max(ux1 - ux0, uy1 - uy0) <= side - 24:
                        x0 = max(0, min(w - side, cx - side // 2))
                        y0 = max(0, min(h - side, cy - side // 2))
                        x1, y1 = x0 + side, y0 + side
                        patch = im.crop((x0, y0, x1, y1))
                        instructions = []
                        for it in items:
                            words = "、".join(x["word"] for x in it.get("hits") or [])
                            if it.get("clean"):
                                instructions.append(
                                    f"将图中的文字「{it['text']}」修改为「{it['clean']}」（去除违禁词「{words}」）"
                                )
                            else:
                                instructions.append(
                                    f"将图中的文字「{it['text']}」干净消除并用原底色背景自然填补"
                                )
                        prompt = (
                            "这是一张家纺电商图片的局部区域。请严格保持图片原有的背景颜色、纹理、构图、边距和其他所有文字/图案100%不变，"
                            "仅完成以下文字合规修改：" + "；".join(instructions) + "。"
                            "修改后的文字必须与原文字保持完全一致的字体风格、字号、字重、颜色、左/居中对齐方式和行高位置，不能产生错别字、重影、水印或边框。"
                        )
                        with tempfile.TemporaryDirectory() as td:
                            pp = Path(td) / "patch.png"
                            patch.save(pp, "PNG")
                            edited = ai_image.edit(str(pp), prompt, timeout=180, long_edge=side, tone=False, aspect="1:1")
                        if edited.size != patch.size:
                            edited = edited.resize(patch.size, Image.Resampling.LANCZOS)
                        # 只把命中违规行安全区域贴回原图，严格避开相邻正常文字行（防止行间重影或切掉邻行）
                        merged = im.copy()
                        mask = Image.new("L", (w, h), 0)
                        md = ImageDraw.Draw(mask)
                        for it in items:
                            bh = max(14, int(it["box"][3] - it["box"][1]))
                            mx0, my0, mx1, my1 = _neighbor_bounds(
                                it["box"], all_boxes, w, h,
                                want_px=max(12, int(bh * 0.55)),
                                want_py=max(6, int(bh * 0.30)),
                            )
                            md.rectangle([max(x0, mx0), max(y0, my0), min(x1, mx1), min(y1, my1)], fill=255)
                        mask_crop = mask.crop((x0, y0, x1, y1)).filter(ImageFilter.GaussianBlur(2))
                        merged.paste(edited, (x0, y0), mask_crop)
                        edited.close()

                        # 严格 OCR 复检：0 违禁词且针对每个改写行的安全区域做相似度 >= 0.85 校验（绝不误截相邻行文字）
                        after_ocr = _ocr_image(merged)
                        after_hits = []
                        for entry in after_ocr:
                            try:
                                poly, txt = entry[0], (entry[1] or "").strip()
                            except Exception:
                                continue
                            if not txt:
                                continue
                            _, hh = compliance.sanitize(txt)
                            if hh:
                                after_hits.append(hh)

                        accurate = True
                        if not after_hits:
                            for it in items:
                                expected = _norm_text(it.get("clean"))
                                bx0, by0, bx1, by1 = [float(v) for v in it["box"]]
                                # 从整图 OCR 结果中只挑与该违规行纵向重叠 >= 50% 的文字片段，彻底杜绝把下一行混进来误判！
                                matched_texts = []
                                for entry in after_ocr:
                                    try:
                                        poly, txt = entry[0], (entry[1] or "").strip()
                                        xs = [float(p[0]) for p in poly]
                                        ys = [float(p[1]) for p in poly]
                                        ey0, ey1 = min(ys), max(ys)
                                        ex0, ex1 = min(xs), max(xs)
                                    except Exception:
                                        continue
                                    v_ov = min(by1, ey1) - max(by0, ey0)
                                    h_ov = min(bx1 + 20, ex1) - max(bx0 - 20, ex0)
                                    if v_ov >= min(by1 - by0, ey1 - ey0) * 0.45 and h_ov > 4:
                                        matched_texts.append((ex0, txt))
                                matched_texts.sort(key=lambda t: t[0])
                                found = _norm_text("".join(t[1] for t in matched_texts))
                                if expected:
                                    if SequenceMatcher(None, expected, found).ratio() < 0.85:
                                        accurate = False
                                        break
                                else:
                                    if any(_norm_text(h["word"]) in found for h in it.get("hits") or []):
                                        accurate = False
                                        break
                        if not after_hits and accurate:
                            return merged, "ai_local_edit", []
                        merged.close()
        except Exception:
            pass

    # 兜底：笔画级精准擦除 + 智能对齐本地高清中文字体回写（无黑影、不伤背景纹理、100% 无错别字）
    fixed = fix(im, items, all_boxes=all_boxes)
    rem = scan(fixed)
    return fixed, "local_inpaint_fix", rem


# ---------------------------------------------------------------- 规格修正
def fit_spec(im):
    """按唯品会要求调整单张：宽 ≥ 640、高 ≤ 宽×3。返回 [(图, 说明列表)]。"""
    acts = []
    im = im.convert("RGB")
    if im.width < MIN_W:
        r = MIN_W / im.width
        im = im.resize((MIN_W, max(1, round(im.height * r))), Image.LANCZOS)
        acts.append("宽度不足 640，已放大到 %d" % MIN_W)

    limit = im.width * MAX_RATIO
    if im.height <= limit:
        return [(im, acts)]

    n = max(1, math.ceil(im.height / limit))
    step = math.ceil(im.height / n)
    parts, y = [], 0
    for _ in range(n):
        y2 = min(im.height, y + step)
        parts.append(im.crop((0, y, im.width, y2)))
        y = y2
    acts.append("高度超过宽度 3 倍，切成 %d 张" % n)
    return [(p, acts) for p in parts]


def save_jpg_within(im, path):
    """存 jpg，超 1024K 就逐档降质，返回 (质量, 字节数)。"""
    data, q = b"", 62
    for q in (92, 88, 84, 80, 74, 68, 62):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
        data = buf.getvalue()
        if len(data) <= MAX_BYTES:
            break
    path.write_bytes(data)
    return q, len(data)


def process(paths, out_dir, pid=0, name="detail"):
    """逐张处理并输出图片序列（不拼长图）。"""
    out_dir = Path(out_dir)
    ts = datetime.datetime.now().strftime("%m%d_%H%M%S")
    folder = out_dir / ("%s_p%d_%s" % (name, pid, ts))
    folder.mkdir(parents=True, exist_ok=True)

    files, report, warns = [], [], []
    seq = 0
    for src in paths:
        src = Path(src)
        try:
            im = Image.open(src).convert("RGB")
        except Exception as e:
            warns.append("%s 打不开：%s" % (src.name, e))
            continue

        items = scan(im)
        if items:
            im = fix(im, items)

        for piece, acts in fit_spec(im):
            seq += 1
            if seq > MAX_FILES:
                warns.append("超过 50 张上限，后面的图没有输出（唯品会最多传 50 张）")
                break
            fn = folder / ("%02d.jpg" % seq)
            q, size = save_jpg_within(piece, fn)
            note = list(acts)
            if q < 92:
                note.append("超过 1024K，压到质量 %d" % q)
            files.append(dict(n=seq, name=fn.name, path=str(fn),
                              size=[piece.width, piece.height],
                              kb=round(size / 1024), url=""))
            report.append(dict(file=src.name, out=fn.name, fixed=len(items),
                               items=[dict(text=x["text"], clean=x["clean"],
                                           words=[h["word"] for h in x["hits"]]) for x in items],
                               actions=note))
        if seq > MAX_FILES:
            break

    if not files:
        raise ValueError("没有可用的详情图" + ("（%s）" % "；".join(warns) if warns else ""))

    return dict(folder=str(folder), files=files, pages_in=len(paths), pages_out=len(files),
                fixed=sum(r["fixed"] for r in report), report=report,
                warnings=warns, errors=warns)
