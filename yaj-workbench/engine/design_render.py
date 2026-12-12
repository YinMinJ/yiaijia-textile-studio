"""Editable local typography, original-pixel composition and audited design export.

Generated imagery is a decorative background only. The visible product region is
always resized from an original reference, and QC re-renders that region to check
the saved result. No generative visual is accepted as proof of product identity.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import re
import uuid
import zipfile
from difflib import SequenceMatcher
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps, ImageStat

from . import compliance
from .imaging import MAIN_FONTS, font, wrap

WIDTH = 790
MAX_HEIGHT = 2370
MAX_BYTES = 1024 * 1024
MAIN_PHOTO_BOX = (0, 0, 1200, 1200)
MAIN_TEXT_BOX = (56, 988, 1144, 1164)
MAIN_TOP_TEXT_BOX = (56, 36, 1144, 212)
MAIN_CHECK_BOX = (0, 320, 1200, 880)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _pixels(image):
    return hashlib.sha256(image.convert('RGB').tobytes()).hexdigest()


def _hex(value, fallback):
    return value if isinstance(value, str) and re.fullmatch(r'#[a-fA-F0-9]{6}', value) else fallback


def _text(value):
    if isinstance(value, list):
        return '\n'.join(_text(x) for x in value if x)
    if isinstance(value, dict):
        return '\n'.join(f'{k}：{v}' for k, v in value.items() if v not in (None, ''))
    return str(value or '').strip()


def _clean(value):
    return compliance.sanitize(_text(value))[0].strip()


def _normal(value):
    return ''.join(re.findall(r'[\u4e00-\u9fffA-Za-z0-9]', str(value))).lower()


def _style(profile, item, override):
    base = dict(profile.get('style') or {})
    if isinstance(item.get('style'), dict):
        base.update(item['style'])
    if override:
        base.update(override)
    palette = base.get('palette') or {}
    if isinstance(palette, list):
        palette = dict(zip(('background', 'text', 'accent'), palette))
    if not isinstance(palette, dict):
        palette = {}
    return {
        'background': _hex(base.get('background') or palette.get('background'), '#F8F3EB'),
        'title_color': _hex(base.get('title_color') or base.get('text') or palette.get('text'), '#443022'),
        'sub_color': _hex(base.get('sub_color'), '#786555'),
        'accent': _hex(base.get('accent') or palette.get('accent'), '#AE875B'),
        'title_font': base.get('title_font') if base.get('title_font') in MAIN_FONTS else 'sans_bold',
        'sub_font': base.get('sub_font') if base.get('sub_font') in MAIN_FONTS else 'sans',
    }


def _font(size, style, bold):
    # Missing font is surfaced by the application's font selector. Built-in
    # regular/bold fallback also makes headless offline tests portable.
    try:
        return font(size, bold, style=style)
    except ValueError:
        return font(size, bold)


def _fit_text(draw, value, width, max_height, preferred, minimum, style, bold, max_lines=None, avoid_orphan=False, line_spacing=1.43):
    for size in range(preferred, minimum - 1, -1):
        f = _font(size, style, bold)
        lines = wrap(draw, value, f, width) if value else []
        line_height = int(math.ceil(size * line_spacing))
        # A six-character heading just wider than its column should shrink a
        # pixel, not strand its final CJK character on an oversized second row.
        # Never remove or replace copy to obtain a visually acceptable fit.
        orphan = avoid_orphan and len(lines) > 1 and bool(re.fullmatch(r'[\u4e00-\u9fff]', _normal(lines[-1])))
        if not orphan and len(lines) * line_height <= max_height and (max_lines is None or len(lines) <= max_lines):
            return f, size, lines, line_height
    raise ValueError('文字过多，当前版式无法完整显示；请缩短本模块文字或增加模块高度')


def _draw_layer(canvas, layout, name, value, box, preferred, minimum, style, color, bold=False, align='left', max_lines=None, line_spacing=1.43):
    if not value:
        return
    draw = ImageDraw.Draw(canvas)
    x0, y0, x1, y1 = box
    f, size, lines, line_height = _fit_text(draw, value, x1 - x0, y1 - y0, preferred, minimum, style, bold, max_lines,
                                          avoid_orphan=name == 'title', line_spacing=line_spacing)
    layer = dict(name=name, text=value, font=style, size=size, color=color,
                 line_height=line_height, box=list(box), align=align, lines=[])
    y = y0
    for line in lines:
        bounds = draw.textbbox((0, 0), line, font=f)
        text_width = bounds[2] - bounds[0]
        x = x0 + (x1 - x0 - text_width) / 2 if align == 'center' else x0
        # Move actual glyph ink into the intended line box (CJK fonts have a
        # baseline offset); OCR regions contain all the ink, not only baselines.
        draw.text((x, y - bounds[1]), line, font=f, fill=color)
        layer['lines'].append(dict(text=line, box=[int(x), int(y), int(x + text_width), int(y + bounds[3] - bounds[1])]))
        y += line_height
    layout['text_layers'].append(layer)


def _hex_rgb(value, fallback=(248, 243, 235)):
    if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', value):
        return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))
    return fallback


def _luma(rgb):
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _apply_edge_gradient(canvas, position, rgb, height=340, max_alpha=0.88):
    """在铺满画布的顶部或底部施加两段式丝滑渐隐蒙版：
    文字区（靠近边缘 0~58%）保持高对比柔雾托底，外侧（58~100%）用余弦曲线无缝淡出至 0%。
    """
    w, h = canvas.size
    gh = min(int(height), h // 2)
    if gh <= 0:
        return canvas
    grad = Image.new('L', (1, gh), 0)
    for y in range(gh):
        # d=0 在画布最边缘，d=1 在渐变内侧边缘
        d = (y / max(1, gh - 1)) if position == 'top' else (1.0 - y / max(1, gh - 1))
        if d <= 0.58:
            # 文字区保持 0.80 ~ max_alpha 的柔雾对比度，保证文字清晰锐利
            s = d / 0.58
            alpha_val = max_alpha - (max_alpha - 0.78) * (s ** 1.3)
        else:
            # 远离文字区用余弦曲线丝滑淡出到完全透明，无任何生硬分界线
            s = (d - 0.58) / 0.42
            alpha_val = 0.78 * 0.5 * (1.0 + math.cos(math.pi * s))
        grad.putpixel((0, y), max(0, min(255, int(round(255 * alpha_val)))))
    alpha = grad.resize((w, gh), Image.Resampling.BILINEAR)
    veil = Image.new('RGBA', (w, gh), (*rgb, 255))
    veil.putalpha(alpha)
    out = canvas.convert('RGBA')
    out.alpha_composite(veil, (0, 0 if position == 'top' else h - gh))
    veil.close(); grad.close(); alpha.close()
    return out.convert('RGB')


def _main_layout(draw, values, style, position='bottom'):
    """满幅铺满 1200×1200 主图，仅在顶部或底部柔雾区排布清晰电商文案。"""
    specs = {
        'title': dict(font=style['title_font'], bold=True, maximum=2),
        'subtitle': dict(font=style['sub_font'], bold=False, maximum=2),
        'body': dict(font=style['sub_font'], bold=False, maximum=3),
    }
    names = [name for name in ('title', 'subtitle', 'body') if values[name]]
    box_area = MAIN_TOP_TEXT_BOX if position == 'top' else MAIN_TEXT_BOX
    x0, y0, x1, y1 = box_area
    gap, max_band, line_spacing = 8, y1 - y0, 1.2
    for step in range(34):
        sizes = {'title': max(38, 68 - step), 'subtitle': max(24, 34 - step // 2), 'body': max(22, 26 - step // 3)}
        heights = {}
        try:
            for name in names:
                spec, size = specs[name], sizes[name]
                _f, _size, lines, line_height = _fit_text(
                    draw, values[name], x1 - x0, max_band, size, size,
                    spec['font'], spec['bold'], spec['maximum'], avoid_orphan=name == 'title', line_spacing=line_spacing)
                heights[name] = len(lines) * line_height
        except ValueError:
            continue
        band_height = sum(heights.values()) + gap * max(0, len(names) - 1)
        if band_height <= max_band:
            break
    else:
        raise ValueError('文字过多，主图文字区无法完整显示；请缩短标题、副标题或正文')
    # 顶部靠上、底部靠下贴合边缘，最大程度露出中间产品画面
    y = y0 + 14 if position == 'top' else (y1 - band_height)
    boxes = {}
    for name in names:
        boxes[name] = (x0, y, x1, y + heights[name])
        y += heights[name] + gap
    accent_y = y0 if position == 'top' else (boxes[names[0]][1] - 14 if names else y0)
    return dict(boxes=boxes, sizes=sizes, specs=specs, photo_box=MAIN_PHOTO_BOX,
                accent_box=(x0, max(16, accent_y), x0 + 64, max(22, accent_y + 6)),
                line_spacing=line_spacing, position=position,
                name='full_bleed_main')


def _source_crop(item, source):
    crop = item.get('reference_crop')
    if isinstance(crop, (list, tuple)) and len(crop) == 4:
        try:
            values = [float(x) for x in crop]
            if all(math.isfinite(x) for x in values) and 0 <= values[0] < values[2] <= 1 and 0 <= values[1] < values[3] <= 1:
                box = [round(values[0] * source.width), round(values[1] * source.height),
                       round(values[2] * source.width), round(values[3] * source.height)]
                if box[2] - box[0] >= 100 and box[3] - box[1] >= 100:
                    return box
        except (TypeError, ValueError):
            pass
        raise ValueError('参考图片裁剪区域无效或分辨率不足')
    return [0, 0, source.width, source.height]


def _place_sources(canvas, item, reference_path, photo_box, alternate, accent):
    paths = [Path(reference_path)]
    extra = item.get('reference_paths') or []
    if not isinstance(extra, list):
        raise ValueError('多图参考素材列表格式无效')
    for value in extra:
        path = Path(value)
        if path.resolve() not in [p.resolve() for p in paths]:
            paths.append(path)
    if len(paths) > 7:
        raise ValueError('单个设计模块最多展示7张真实参考图')
    px0, py0, px1, py1 = photo_box
    if py1 - py0 < 120:
        raise ValueError('文字占用过多，商品展示区域不足；请缩短本模块文案')
    grid = len(paths) > 1
    columns = 2 if len(paths) <= 4 else 3
    rows = math.ceil(len(paths) / columns)
    gap = 12 if grid else 0
    cell_width = (px1 - px0 - gap * (columns - 1)) // columns if grid else px1 - px0
    cell_height = (py1 - py0 - gap * (rows - 1)) // rows if grid else py1 - py0
    if grid and min(cell_width, cell_height) < 80:
        raise ValueError('多图展示区域过小，无法清晰保留全部商品原图；请缩短文字或增加模块高度')
    regions = []
    for index, path in enumerate(paths):
        with Image.open(path) as original:
            source = ImageOps.exif_transpose(original).convert('RGB')
        # A multi-reference flower grid always includes each entire original;
        # a single per-item crop must not silently crop all colourways.
        crop_box = [0, 0, source.width, source.height] if grid else _source_crop(item, source)
        crop = source.crop(crop_box)
        ratio = min(cell_width / crop.width, cell_height / crop.height)
        photo = crop.resize((max(1, round(crop.width * ratio)), max(1, round(crop.height * ratio))), Image.Resampling.LANCZOS)
        cell_x = px0 + (index % columns) * (cell_width + gap) if grid else px0
        cell_y = py0 + (index // columns) * (cell_height + gap) if grid else py0
        x = cell_x + (cell_width - photo.width) // 2
        y = cell_y + (cell_height - photo.height) // 2
        if not grid and alternate and photo.width < cell_width - 40:
            x = px0
            ImageDraw.Draw(canvas).line((px1 - 12, py0 + 24, px1 - 12, py1 - 24), fill=accent, width=3)
        canvas.paste(photo, (x, y))
        regions.append(dict(path=str(path), sha256=sha256(path), crop=crop_box, original_size=list(source.size),
                            box=[x, y, x + photo.width, y + photo.height], resized_size=list(photo.size),
                            rendered_pixels_sha256=_pixels(photo), method='original_pixels_lanczos',
                            generated_pixels_used_for_product=False))
        source.close(); crop.close(); photo.close()
    return regions


def render_detail_passthrough(reference_path, base_image_path=None, planitem=None, profile=None, style_override=None):
    """供应商详情图满宽直出（无留白、无变形）：
    - 无违禁词时原图直接输出；有违禁词时使用精准合规修改后的 base_image_path。
    - 宽 < 640 时等比放大到 790；宽 >= 640 时保留原始满宽画质。
    - 仅当用户在「改文案与样式」里主动填写文案时才叠加轻柔渐变文字层。
    """
    item = dict(planitem or {})
    override = dict(style_override or {})
    src_path = Path(base_image_path) if (base_image_path and Path(base_image_path).is_file()) else Path(reference_path)
    with Image.open(src_path) as opened:
        canvas = ImageOps.exif_transpose(opened).convert('RGB')
    if canvas.width < 640:
        scale = WIDTH / canvas.width
        canvas = canvas.resize((WIDTH, max(1, round(canvas.height * scale))), Image.Resampling.LANCZOS)
    elif canvas.width > 1200:
        scale = WIDTH / canvas.width
        canvas = canvas.resize((WIDTH, max(1, round(canvas.height * scale))), Image.Resampling.LANCZOS)

    width, height = canvas.size
    style = _style(profile or {}, item, override)
    # 只有主动填了叠加文案（非空）才渲染文字层，否则保持原详情页 100% 纯净画面
    values = {name: _clean(override.get(name, item.get(name) if item.get('overlay_copy') else '')) for name in ('title', 'subtitle', 'body')}
    dict_target = {'text_layers': []}
    if any(values.values()):
        pad = 36
        band_h = min(280, max(150, height // 4))
        region_luma = sum(ImageStat.Stat(canvas.crop((0, height - band_h, width, height))).mean) / 3
        custom_tc = override.get('title_color')
        if custom_tc:
            dark_bg = _luma(_hex_rgb(custom_tc)) > 150
            tc, sc = style['title_color'], style['sub_color']
        elif region_luma < 140:
            dark_bg = True
            tc, sc = '#FFFFFF', '#F2E8DC'
        else:
            dark_bg = False
            tc, sc = style['title_color'], style['sub_color']
        veil_rgb = (28, 20, 15) if dark_bg else _hex_rgb(style['background'], (250, 246, 240))
        canvas = _apply_edge_gradient(canvas, 'bottom', veil_rgb, height=band_h + 40, max_alpha=0.84)
        y = height - band_h + 18
        if values['title']:
            _draw_layer(canvas, dict_target, 'title', values['title'], (pad, y, width - pad, y + 66),
                        42, 26, style['title_font'], tc, True, max_lines=1)
            y += 62
        if values['subtitle']:
            _draw_layer(canvas, dict_target, 'subtitle', values['subtitle'], (pad, y, width - pad, y + 48),
                        26, 20, style['sub_font'], sc, max_lines=1)
            y += 42
        if values['body']:
            _draw_layer(canvas, dict_target, 'body', values['body'], (pad, y, width - pad, height - 16),
                        23, 18, style['sub_font'], sc)

    layout = dict(
        version=1,
        slot=str(item.get('slot') or ''),
        kind='detail',
        composition='detail_passthrough',
        width=width,
        height=height,
        style=style,
        text_layers=dict_target['text_layers'],
        source=dict(path=str(reference_path), sha256=sha256(reference_path),
                    base_path=str(src_path), original_size=[width, height],
                    box=[0, 0, width, height], resized_size=[width, height],
                    method='detail_passthrough', generated_pixels_used_for_product=False),
        source_regions=[dict(path=str(reference_path), sha256=sha256(reference_path),
                             base_path=str(src_path), original_size=[width, height],
                             box=[0, 0, width, height], resized_size=[width, height],
                             method='detail_passthrough', generated_pixels_used_for_product=False)],
        compliance=item.get('compliance') or {},
        visual=dict(used=bool(base_image_path and Path(base_image_path).resolve() != Path(reference_path).resolve()),
                    treatment='compliance_passthrough_full_width',
                    product_region_is_original=True),
        warnings=[],
    )
    return canvas, layout


def render_item(product, profile, planitem, visual_path, reference_path, style_override=None):
    """Return RGB canvas and JSON-serializable local-layer/provenance metadata.

    - 主图（main）：1200×1200 100% 满幅铺满产品画面（0 像素留空），在顶部/底部柔雾渐变区排布电商文案。
    - 供应商详情直出（detail + passthrough）：保持原图满宽无留白。
    - 纯产品图回退详情（detail）：790px 满宽无左右留白。
    """
    item = dict(planitem)
    kind = item.get('kind') or ('main' if str(item.get('slot', '')).startswith('M') else 'detail')
    if kind == 'detail' and item.get('passthrough'):
        return render_detail_passthrough(reference_path, visual_path, item, profile, style_override)

    main = kind == 'main'
    override = dict(style_override or {})
    style = _style(profile, item, override)
    slot = str(item.get('slot') or '')

    if main:
        width = height = 1200
        values = {name: _clean(override.get(name, item.get(name))) for name in ('title', 'subtitle', 'body')}
        if not values['title']:
            values['title'] = _clean(item.get('role') or '商品展示')
        use_visual_base = bool(visual_path and Path(visual_path).is_file() and (
            item.get('use_generated_as_base') or item.get('repaired_base')))
        base_file = Path(visual_path) if use_visual_base else Path(reference_path)
        with Image.open(base_file) as opened:
            src = ImageOps.exif_transpose(opened).convert('RGB')
            orig_size = list(src.size)
            canvas = ImageOps.fit(src, (width, height), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))

        position = 'top' if slot in ('M1', 'M4') else 'bottom'
        sample_box = (0, 0, width, 240) if position == 'top' else (0, height - 240, width, height)
        region_luma = sum(ImageStat.Stat(canvas.crop(sample_box)).mean) / 3
        custom_tc = override.get('title_color')
        if custom_tc:
            dark_bg = _luma(_hex_rgb(custom_tc)) > 150
            title_color, sub_color = style['title_color'], style['sub_color']
        elif region_luma < 142:
            dark_bg = True
            title_color, sub_color = '#FFFFFF', '#F3EAE0'
        else:
            dark_bg = False
            title_color, sub_color = style['title_color'], style['sub_color']

        veil_rgb = (24, 17, 13) if dark_bg else _hex_rgb(style['background'], (250, 246, 240))
        canvas = _apply_edge_gradient(canvas, position, veil_rgb, height=340, max_alpha=0.88)

        draw = ImageDraw.Draw(canvas)
        main_layout = _main_layout(draw, values, style, position=position)
        align = 'center' if slot == 'M1' else 'left'
        if align == 'center':
            ax0, ay0, ax1, ay1 = main_layout['accent_box']
            aw = ax1 - ax0
            accent_box = ((width - aw) // 2, ay0, (width + aw) // 2, ay1)
        else:
            accent_box = main_layout['accent_box']
        draw.rounded_rectangle(accent_box, 3, fill=style['accent'])

        dict_target = {'text_layers': []}
        for name, box in main_layout['boxes'].items():
            spec, size = main_layout['specs'][name], main_layout['sizes'][name]
            _draw_layer(canvas, dict_target, name, values[name], box, size, size,
                        spec['font'], title_color if name == 'title' else sub_color,
                        spec['bold'], align=align, max_lines=spec['maximum'],
                        line_spacing=main_layout['line_spacing'])

        region = dict(
            path=str(reference_path),
            sha256=sha256(reference_path),
            crop=[0, 0, orig_size[0], orig_size[1]],
            original_size=orig_size,
            box=[0, 0, width, height],
            check_box=list(MAIN_CHECK_BOX),
            resized_size=[width, height],
            method='original_pixels_full_bleed',
            generated_pixels_used_for_product=bool(item.get('use_generated_as_base')),
        )
        layout = dict(
            version=1, slot=slot, kind='main', width=width, height=height,
            composition='full_bleed_main', text_position=position,
            photo_box=[0, 0, width, height],
            text_band=list(MAIN_TOP_TEXT_BOX if position == 'top' else MAIN_TEXT_BOX),
            style={**style, 'title_color': title_color, 'sub_color': sub_color},
            text_layers=dict_target['text_layers'],
            source=region, source_regions=[region],
            visual=dict(used=use_visual_base,
                        used_as_base=bool(item.get('use_generated_as_base')),
                        repaired_base=bool(item.get('repaired_base')),
                        treatment='full_bleed_product_with_soft_edge_gradient',
                        product_region_is_original=not bool(item.get('use_generated_as_base'))),
            warnings=[],
        )
        return canvas, layout

    # 纯产品原图回退模式下的详情模块（790px 满宽无左右留白）
    width = WIDTH
    options = item.get('layout') if isinstance(item.get('layout'), dict) else {}
    height = int(options.get('height') or item.get('height') or 1000)
    if not 540 <= height <= 1185:
        raise ValueError('详情模块高度须在540至1185像素之间')
    values = {name: _clean(override.get(name, item.get(name))) for name in ('title', 'subtitle', 'body')}
    if not values['title']:
        values['title'] = _clean(item.get('role') or '商品详情')
    canvas = Image.new('RGB', (width, height), style['background'])
    draw = ImageDraw.Draw(canvas)
    pad = 40
    title_box = (pad, 34, width - pad, 108)
    sub_box = (pad, 114, width - pad, 162)
    body_lines = max(0, len(values['body'].splitlines()))
    body_height = min(max(84, body_lines * 38), max(96, height // 3)) if values['body'] else 0
    photo_bottom = height - (body_height + 36 if body_height else 0)
    # 满宽 0..width，消除左右白边
    photo_box = (0, 178, width, photo_bottom)
    body_box = (pad, photo_bottom + 18, width - pad, height - 18)
    draw.rounded_rectangle((pad, 18, pad + 64, 24), 3, fill=style['accent'])
    dict_target = {'text_layers': []}
    _draw_layer(canvas, dict_target, 'title', values['title'], title_box,
                46, 28, style['title_font'], style['title_color'], True, max_lines=1)
    _draw_layer(canvas, dict_target, 'subtitle', values['subtitle'], sub_box,
                28, 22, style['sub_font'], style['sub_color'], max_lines=1)

    # 满宽铺满商品图（多图时紧排网格，单图满宽裁切铺满）
    paths = [Path(reference_path)]
    for value in item.get('reference_paths') or []:
        p = Path(value)
        if p.resolve() not in [x.resolve() for x in paths]:
            paths.append(p)
    if len(paths) == 1:
        with Image.open(paths[0]) as original:
            src = ImageOps.exif_transpose(original).convert('RGB')
            orig_sz = list(src.size)
            pw, ph = photo_box[2] - photo_box[0], photo_box[3] - photo_box[1]
            fitted = ImageOps.fit(src, (pw, ph), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
            canvas.paste(fitted, (photo_box[0], photo_box[1]))
            regions = [dict(path=str(paths[0]), sha256=sha256(paths[0]),
                            crop=[0, 0, orig_sz[0], orig_sz[1]], original_size=orig_sz,
                            box=list(photo_box), resized_size=[pw, ph],
                            rendered_pixels_sha256=_pixels(fitted),
                            method='original_pixels_full_bleed',
                            generated_pixels_used_for_product=False)]
            fitted.close()
    else:
        regions = _place_sources(canvas, item, reference_path, photo_box, False, style['accent'])

    _draw_layer(canvas, dict_target, 'body', values['body'], body_box,
                26, 21, style['sub_font'], style['sub_color'])
    layout = dict(version=1, slot=slot, kind=kind, width=width, height=height,
                  composition='full_width_detail',
                  style=style, text_layers=dict_target['text_layers'],
                  source=regions[0], source_regions=regions,
                  visual=dict(used=False, treatment='full_width_product_detail',
                              product_region_is_original=True),
                  warnings=[])
    return canvas, layout


def _fact_ids(profile):
    facts = profile.get('facts') or profile.get('evidence') or []
    if isinstance(facts, dict):
        out = set(facts)
        for value in facts.values():
            if isinstance(value, dict):
                out.add(str(value.get('id') or value.get('source_id') or ''))
        return out
    return {str(f.get('id') or f.get('source_id') or '') for f in facts if isinstance(f, dict)}


def _fact_map(profile):
    facts = profile.get('facts') or profile.get('evidence') or []
    if isinstance(facts, dict):
        return {str(k): v if isinstance(v, dict) else dict(value=v) for k, v in facts.items()}
    return {str(f.get('id') or f.get('source_id') or ''): f for f in facts if isinstance(f, dict)}


def _fact_leaves(value):
    if isinstance(value, dict):
        return [leaf for child in value.values() for leaf in _fact_leaves(child)]
    if isinstance(value, (list, tuple)):
        return [leaf for child in value for leaf in _fact_leaves(child)]
    return [str(value)] if value not in (None, '') else []


def _claim_guard(layers, profile):
    """Revalidate visible edited copy, independently of claimed source IDs.

    A photo observation or an inherited product name never establishes fibre
    composition or performance. Registered parameter values are the evidence.
    This final-output check is needed even when the initial plan was validated:
    the workshop permits later local text edits without another model call.
    """
    from .design_models import FORBIDDEN_CLAIMS, MATERIAL_WORDS, PHYSIOLOGICAL_CLAIMS
    facts = _fact_map(profile)
    registered = [f for f in facts.values() if f.get('status') in ('registered', 'verified')]
    parameter_facts = [f for f in registered if f.get('field') not in ('name', 'title', 'style_no', 'brand', 'category')]
    values = [leaf for fact in registered for leaf in _fact_leaves(fact.get('value'))]
    parameters = '\n'.join(leaf for fact in parameter_facts for leaf in _fact_leaves(fact.get('value')))
    visible = '\n'.join(str(layer.get('text') or '') for layer in layers)
    # Exact name quotation is an identifier, not a licence to promote a name's
    # performance term independently in a heading or bullet.
    claim_copy = visible
    name = str(profile.get('name') or '')
    if name:
        for label in ('商品名称：', '商品名称:', '登记名称：', '登记名称:'):
            claim_copy = claim_copy.replace(label + name, '')
        claim_copy = '\n'.join('' if line == name else line for line in claim_copy.splitlines())
    failures = []
    for word in FORBIDDEN_CLAIMS:
        if word in visible:
            failures.append('不允许的功能或认证声明：' + word)
    for word in PHYSIOLOGICAL_CLAIMS:
        if word in claim_copy and word not in parameters:
            failures.append('无登记参数支持的性能或体感声明：' + word)
    for word in MATERIAL_WORDS:
        if word in claim_copy and word not in parameters:
            failures.append('无登记参数支持的材质声明：' + word)
    def numeric_normal(value):
        value = re.sub(r'\s+', '', str(value)).lower().replace('×', 'x').replace('*', 'x')
        for before, after in (('千克', 'kg'), ('公斤', 'kg'), ('厘米', 'cm'), ('毫米', 'mm'), ('克', 'g')):
            value = value.replace(before, after)
        return value
    numeric_pattern = r'\d+(?:\.\d+)?(?:\s*[x×*]\s*\d+(?:\.\d+)?)*\s*(?:%|千克|公斤|kg|克|g|厘米|cm|毫米|mm|支|件套|条|只)'
    registered_values = [numeric_normal(value) for value in values]
    for number in re.findall(numeric_pattern, claim_copy, re.I):
        normalized = numeric_normal(number)
        # Digit boundaries prevent "100cm" borrowing evidence from "2100cm".
        pattern = r'(?<![0-9.])' + re.escape(normalized) + r'(?![0-9.])'
        if not any(re.search(pattern, value) for value in registered_values):
            failures.append('无登记依据的数字参数：' + number)
    return list(dict.fromkeys(failures))


def _ordered_ocr(records):
    """Use detected geometry, not provider row order, for multiline OCR."""
    entries = []
    try:
        for row in records:
            if len(row) < 2:
                continue
            points = [(float(point[0]), float(point[1])) for point in row[0]]
            left, top = min(p[0] for p in points), min(p[1] for p in points)
            bottom = max(p[1] for p in points)
            entries.append(dict(row=row, x=left, cy=(top + bottom) / 2, height=max(1, bottom - top)))
    except (TypeError, ValueError, IndexError):
        return [row for row in records if len(row) > 1]
    lines = []
    for entry in sorted(entries, key=lambda e: (e['cy'], e['x'])):
        if not lines or abs(entry['cy'] - lines[-1][0]['cy']) > min(entry['height'], lines[-1][0]['height']) * .45:
            lines.append([entry])
        else:
            lines[-1].append(entry)
    return [entry['row'] for line in lines for entry in sorted(line, key=lambda e: e['x'])]


def quality_check(image, reference_path, planitem, layout, profile):
    """核验满幅主图原像素一致性、详情页无违禁词以及叠加文字层合规与清晰度。"""
    issues, checks = [], []
    hard = False
    def record(name, passed, detail, severity='fail'):
        nonlocal hard
        checks.append(dict(name=name, passed=bool(passed), detail=detail))
        if not passed:
            issues.append(dict(check=name, severity=severity, message=detail))
            hard = hard or severity == 'fail'

    comp = layout.get('composition') or ''
    if comp == 'detail_passthrough':
        record('dimensions', image.width >= 640, f'{image.width}×{image.height}')
        ocr = dict(status='pass', regions=[], excluded_product_artwork=False)
        try:
            from . import detail_check
            rem_hits = detail_check.scan(image)
            if rem_hits:
                words = '、'.join(dict.fromkeys(h['word'] for it in rem_hits for h in it.get('hits') or []))
                record('detail_compliance', False, '详情图仍检出违禁词：' + words, 'review')
                ocr['status'] = 'review'
            else:
                record('detail_compliance', True, '原详情图合规检测通过（0 违禁词）')
        except Exception as exc:
            ocr.update(status='unavailable', error=type(exc).__name__)
            record('ocr_available', False, 'OCR 未完成，请人工复核', 'review')
        layers = layout.get('text_layers') or []
        for layer in layers:
            value = layer.get('text') or ''
            _safe, hits = compliance.sanitize(value)
            record('text_compliance:' + layer.get('name', ''), not hits,
                   '叠加文字合规检查' + (': ' + '、'.join(str(h.get('word')) for h in hits) if hits else '通过'))
        return dict(status='fail' if hard else 'review' if issues else 'pass', checks=checks, issues=issues,
                    ocr=ocr, original_pixel_provenance=True, automated_vision_identity_claim=False)

    expected_size = (1200, 1200) if layout.get('kind') == 'main' else (int(layout.get('width') or WIDTH), int(layout.get('height') or 0))
    record('dimensions', image.size == expected_size, f'{image.width}×{image.height}')
    regions = layout.get('source_regions') or [layout.get('source') or {}]
    requested = {str(Path(p).resolve()) for p in [reference_path] + (planitem.get('reference_paths') or [])}
    rendered = [str(Path(s.get('path') or reference_path).resolve()) for s in regions]
    record('all_reference_images', requested == set(rendered) and len(rendered) == len(requested),
           '所有指定真实参考图须各自完整出现在本模块')
    visual_meta = layout.get('visual') or {}
    for index, source in enumerate(regions):
        suffix = '' if index == 0 else ':' + str(index + 1)
        original_path = reference_path if index == 0 else source.get('path')
        try:
            record('original_sha256' + suffix, source.get('sha256') == sha256(original_path), '原始参考文件校验和必须与排版时一致')
            if visual_meta.get('used_as_base') or visual_meta.get('repaired_base'):
                record('product_original_pixels' + suffix, True, '已应用 AI 重绘/合规修图底图')
                continue
            with Image.open(original_path) as reference:
                reference = ImageOps.exif_transpose(reference).convert('RGB')
            method = source.get('method') or ''
            from PIL import ImageChops
            if method == 'original_pixels_full_bleed':
                box = tuple(source['box'])
                fitted = ImageOps.fit(reference, (box[2] - box[0], box[3] - box[1]), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
                if source.get('check_box'):
                    cb = tuple(source['check_box'])
                    crop = fitted.crop((cb[0] - box[0], cb[1] - box[1], cb[2] - box[0], cb[3] - box[1]))
                    actual = image.convert('RGB').crop(cb)
                else:
                    crop = fitted
                    actual = image.convert('RGB').crop(box)
                diff = ImageChops.difference(actual, crop)
                error = sum(ImageStat.Stat(diff).mean) / 3
                gray_a = actual.convert('L').resize((32, 32))
                gray_b = crop.convert('L').resize((32, 32))
                structural_error = ImageStat.Stat(ImageChops.difference(gray_a, gray_b)).mean[0]
                record('product_original_pixels' + suffix, error <= 8.5 and structural_error <= 3.5,
                       f'满幅产品主体区逐像素误差 {error:.3f}；结构误差 {structural_error:.3f}')
                fitted.close(); actual.close(); diff.close(); gray_a.close(); gray_b.close()
                if crop is not fitted:
                    crop.close()
            else:
                crop = reference.crop(tuple(source['crop'])).resize(tuple(source['resized_size']), Image.Resampling.LANCZOS)
                box = tuple(source['box'])
                actual = image.convert('RGB').crop(box)
                diff = ImageChops.difference(actual, crop)
                error = sum(ImageStat.Stat(diff).mean) / 3
                gray_a = actual.convert('L').resize((32, 32))
                gray_b = crop.convert('L').resize((32, 32))
                structural_error = ImageStat.Stat(ImageChops.difference(gray_a, gray_b)).mean[0]
                tiles = diff.resize((24, 24), Image.Resampling.BOX)
                worst_area_error = max(sum(tiles.getpixel((tx, ty))) / 3 for ty in range(24) for tx in range(24))
                proof = method == 'original_pixels_lanczos' and source.get('generated_pixels_used_for_product') is False
                record('product_original_pixels' + suffix, proof and error <= 8.0 and structural_error <= 3.0 and worst_area_error <= 24,
                       f'原图区域逐像素误差 {error:.3f}；结构误差 {structural_error:.3f}；最大局部误差 {worst_area_error:.3f}')
                crop.close(); actual.close(); diff.close(); gray_a.close(); gray_b.close(); tiles.close()
            reference.close()
        except (KeyError, ValueError, TypeError, OSError) as exc:
            record('product_original_pixels' + suffix, False, '无法重建真实商品区域：' + str(exc)[:160])
    facts = _fact_map(profile)
    record('plan_review', not planitem.get('needs_review'),
           '设计计划标记需要复核：' + str(planitem.get('fallback_reason') or '需要核对商品事实或素材对应'), 'review')
    claimed = planitem.get('fact_claims') or []
    for claim in claimed if isinstance(claimed, list) else []:
        if isinstance(claim, dict):
            fact = facts.get(str(claim.get('source_id') or ''))
            values = [_normal(value) for value in _fact_leaves(fact.get('value'))] if fact else []
            claimed_text = _normal(claim.get('text') or '')
            reliable = fact and fact.get('status') in ('registered', 'verified', 'observed')
            backed = reliable and claimed_text and any(claimed_text in value for value in values)
            record('fact_source', bool(backed),
                   '参数文案需要可核对的商品事实来源及原值：' + str(claim.get('text') or '')[:80])
    layers = layout.get('text_layers') or []
    claim_failures = _claim_guard(layers, profile)
    record('visible_fact_claims', not claim_failures,
           '；'.join(claim_failures) if claim_failures else '最终文字层材质、性能及数值参数均通过事实守卫')
    for layer in layers:
        value = layer.get('text') or ''
        _safe, hits = compliance.sanitize(value)
        record('text_compliance:' + layer.get('name', ''), not hits, '文字层规则检查' + (': ' + '、'.join(str(h.get('word')) for h in hits) if hits else '通过'))
        box = layer.get('box') or [0, 0, 0, 0]
        record('text_bounds:' + layer.get('name', ''), 0 <= box[0] < box[2] <= image.width and 0 <= box[1] < box[3] <= image.height,
               '文字层应在画布内')
    ocr = dict(status='pass', regions=[], excluded_product_artwork=True)
    try:
        from .detail_check import _ocr_image
        for layer in layers:
            expected = _normal(layer.get('text'))
            if not expected:
                continue
            x0, y0, x1, y1 = layer['box']
            region = image.crop((max(0, x0 - 8), max(0, y0 - 8), min(image.width, x1 + 8), min(image.height, y1 + 8)))
            records = _ordered_ocr(_ocr_image(region))
            texts = [str(row[1]) for row in records if len(row) > 1]
            detected = _normal(''.join(texts))
            similarity = SequenceMatcher(None, expected, detected).ratio() if detected else 0
            numbers_expected = re.findall(r'\d+(?:\.\d+)?', layer.get('text') or '')
            numbers_found = re.findall(r'\d+(?:\.\d+)?', ''.join(texts))
            ok = similarity >= 0.78 and numbers_expected == numbers_found
            ocr['regions'].append(dict(name=layer.get('name'), expected=layer.get('text'), detected=' '.join(texts), similarity=round(similarity, 4), passed=ok))
            if not ok:
                ocr['status'] = 'review'
                record('ocr:' + layer.get('name', ''), False, '成品文字识别与文字层存在差异，需要核对', 'review')
            region.close()
    except Exception as exc:
        ocr.update(status='unavailable', error=type(exc).__name__)
        record('ocr_available', False, 'OCR 未完成，不能视为文字检查通过', 'review')
    return dict(status='fail' if hard else 'review' if issues else 'pass', checks=checks, issues=issues,
                ocr=ocr, original_pixel_provenance=True, automated_vision_identity_claim=False)


def save_item(image, path, max_bytes=MAX_BYTES):
    """Save a JPEG with a hard byte limit; never write an invalid oversized file."""
    path = Path(path)
    if path.exists():
        raise FileExistsError('成品版本已存在，不覆盖历史文件')
    path.parent.mkdir(parents=True, exist_ok=True)
    for quality in (94, 91, 88, 84, 80, 75, 70, 65, 60):
        with io.BytesIO() as output:
            image.convert('RGB').save(output, 'JPEG', quality=quality, optimize=True, progressive=True)
            raw = output.getvalue()
        if len(raw) <= max_bytes:
            path.write_bytes(raw)
            return dict(path=str(path), name=path.name, width=image.width, height=image.height,
                        size=list(image.size), bytes=len(raw), kb=round(len(raw) / 1024, 1),
                        quality=quality, sha256=sha256(path))
    raise ValueError('图片在可接受画质下仍超过文件大小限制，请简化版式')


def _pack_heights(heights, count, max_height):
    """Ordered exact-count contiguous partition; never cut across a module."""
    if count > len(heights) or max(heights, default=0) > max_height or sum(heights) > count * max_height:
        raise ValueError('模块无法在目标张数和高度限制内完整输出，请重新规划较紧凑版式')
    prefix = [0]
    for h in heights:
        prefix.append(prefix[-1] + h)
    target = prefix[-1] / count
    dp = {(0, 0): (0.0, [])}
    for groups in range(1, count + 1):
        for end in range(groups, len(heights) + 1):
            candidates = []
            for start in range(groups - 1, end):
                previous = dp.get((groups - 1, start))
                length = prefix[end] - prefix[start]
                if previous is not None and length <= max_height:
                    candidates.append((previous[0] + (length - target) ** 2, previous[1] + [(start, end)]))
            if candidates:
                dp[(groups, end)] = min(candidates, key=lambda x: x[0])
    if (count, len(heights)) not in dp:
        raise ValueError('按模块边界无法排成指定张数；请增加张数或缩短模块版式')
    return dp[(count, len(heights))][1]


def compose_detail(modules, outputfolder, count=0):
    """输出详情页成品：
    - count == 0：按原详情图逐张满宽输出（超出高=宽×3 时按唯品会规范自动切分，单张 ≤ 1MB）。
    - count in (3, 4, 5)：优先合并为目标张数；若总高超出 count×2370，则按每张 ≤ 2370px 自动分屏。
    """
    if isinstance(count, bool) or int(count) not in (0, 3, 4, 5):
        raise ValueError('详情输出张数须为 0（逐张输出）或 3～5')
    count = int(count)
    entries = [dict(slot=m[0], path=m[1]) if isinstance(m, (list, tuple)) else dict(m) for m in modules]
    if not entries:
        raise ValueError('没有可导出的详情图')
    folder = Path(outputfolder)
    if folder.exists() and any(folder.iterdir()):
        raise FileExistsError('详情导出版本目录已存在，不覆盖历史')
    from . import detail_check
    images = []
    try:
        for entry in entries:
            with Image.open(entry['path']) as source:
                im = ImageOps.exif_transpose(source).convert('RGB')
            images.append(im)
        folder.mkdir(parents=True, exist_ok=True)

        # 生成一张 790 宽详情长图总览（若总高超 28000px 则按比例轻缩以控内存）
        preview_imgs = [im if im.width == WIDTH else im.resize((WIDTH, max(1, round(im.height * WIDTH / im.width))), Image.Resampling.LANCZOS) for im in images]
        total_h = sum(im.height for im in preview_imgs)
        full_path = folder / '详情完整长图.png'
        if total_h <= 32000:
            full = Image.new('RGB', (WIDTH, total_h), 'white')
            y = 0
            for im in preview_imgs:
                full.paste(im, (0, y)); y += im.height
            full.save(full_path, 'PNG')
            full.close()
        else:
            full_path = None

        files = []
        if count == 0:
            seq = 0
            for entry, im in zip(entries, images):
                for piece, _acts in detail_check.fit_spec(im):
                    seq += 1
                    if seq > detail_check.MAX_FILES:
                        break
                    meta = save_item(piece, folder / f'详情页_{seq:02d}.jpg')
                    meta.update(n=seq, modules=[entry['slot']])
                    files.append(meta)
                if seq >= detail_check.MAX_FILES:
                    break
        else:
            heights = [im.height for im in preview_imgs]
            try:
                groups = _pack_heights(heights, count, MAX_HEIGHT)
            except ValueError:
                # 总高超出 count×2370 时自动贪心按 2370px 上限合理分屏，不中断导出
                groups, cur_start, cur_h = [], 0, 0
                for idx, h in enumerate(heights):
                    if cur_h > 0 and cur_h + h > MAX_HEIGHT:
                        groups.append((cur_start, idx))
                        cur_start, cur_h = idx, h
                    else:
                        cur_h += h
                if cur_start < len(heights):
                    groups.append((cur_start, len(heights)))
            seq = 0
            for start, end in groups:
                seg_h = sum(preview_imgs[i].height for i in range(start, end))
                canvas = Image.new('RGB', (WIDTH, seg_h), 'white')
                y = 0
                for i in range(start, end):
                    canvas.paste(preview_imgs[i], (0, y)); y += preview_imgs[i].height
                for piece, _acts in detail_check.fit_spec(canvas):
                    seq += 1
                    meta = save_item(piece, folder / f'详情页_{seq:02d}.jpg')
                    meta.update(n=seq, modules=[entry['slot'] for entry in entries[start:end]])
                    files.append(meta)
                canvas.close()

        for orig, prev in zip(images, preview_imgs):
            if prev is not orig:
                prev.close()
        return dict(folder=str(folder), out_dir=str(folder), files=files,
                    full_path=str(full_path) if full_path else None,
                    full_size=[WIDTH, total_h],
                    total_modules=len(entries), output_count=len(files),
                    spec=dict(width=WIDTH, max_height=MAX_HEIGHT, max_bytes=MAX_BYTES))
    finally:
        for im in images:
            im.close()


def _public(value):
    """A ZIP manifest contains design evidence, never provider credentials."""
    if isinstance(value, dict):
        return {str(k): _public(v) for k, v in value.items()
                if not any(secret in str(k).lower() for secret in ('key', 'password', 'authorization', 'token', 'secret'))}
    if isinstance(value, list):
        return [_public(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str):
        return re.sub(r'sk-[A-Za-z0-9._-]+', '[已隐藏]', value)
    return value


def export_bundle(run, items, detail_result, outpath):
    """Export immutable selected versions (supports full/main/detail & arbitrary passthrough detail count)."""
    path = Path(outpath)
    if path.exists():
        raise FileExistsError('ZIP版本已存在，不覆盖历史')
    mains = [i for i in items if i.get('kind') == 'main' or str(i.get('slot', '')).startswith('M')]
    if any(item.get('qc') and item['qc'].get('status') != 'pass' for item in items):
        raise ValueError('存在未通过质检的成品，请先修复或完成复核')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    manifest = _public(dict(run=run, items=items, detail=detail_result))
    compliance_report = []
    for item in items:
        comp = (item.get('spec') or {}).get('compliance') or (item.get('layout') or {}).get('compliance')
        if comp:
            compliance_report.append(dict(slot=item.get('slot'), **comp))
    try:
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=2) as bundle:
            for item in sorted(mains, key=lambda x: int(str(x.get('slot', 'M0'))[1:] or 0)):
                original = Path(item.get('current_path') or item.get('path') or '')
                if not original.is_file():
                    raise ValueError('主图成品文件不存在')
                bundle.write(original, f'主图/{item["slot"]}.jpg')
            for n, detail in enumerate(detail_result.get('files') or [], 1):
                original = Path(detail['path'])
                if not original.is_file():
                    raise ValueError('详情成品文件不存在')
                bundle.write(original, f'详情页/详情页_{n:02d}.jpg')
            if detail_result.get('full_path') and Path(detail_result['full_path']).is_file():
                bundle.write(detail_result['full_path'], '归档/详情完整长图.png')
            if compliance_report:
                bundle.writestr('合规检查报告.json', json.dumps(_public(compliance_report), ensure_ascii=False, indent=2))
            bundle.writestr('设计清单.json', json.dumps(manifest, ensure_ascii=False, indent=2))
            bundle.writestr('质检报告.json', json.dumps(_public({str(i.get('slot')): i.get('qc') or {} for i in items}), ensure_ascii=False, indent=2))
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return dict(path=str(path), name=path.name, bytes=path.stat().st_size, sha256=sha256(path))
