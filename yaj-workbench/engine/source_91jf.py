"""Parse observed, public 91家纺 product HTML; never make network requests.

Verified on the ordinary public /goods/7tu59km page, 2026-11-19. The primary
spec table contains only the selected colour. Additional HTML snapshots must
come from normal colour selections on that same product, never a Cartesian
expansion of the available colour and size labels. Purchase quantities and
maximum-purchase limits are not inventory evidence.
"""
from html.parser import HTMLParser
import math
import re
from urllib.parse import parse_qs, urlsplit

from . import categories as cats


MAX_HTML_LENGTH = 8 * 1024 * 1024
_VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}


class _Node:
    def __init__(self, tag, attrs=()):
        self.tag, self.attrs, self.content = tag, dict(attrs), []


class _Document(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = _Node('document')
        self.stack = [self.root]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self.stack[-1].content.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].content.append(_Node(tag, attrs))

    def handle_endtag(self, tag):
        for index in range(len(self.stack)-1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].content.append(data)


def _nodes(root, tag=None, cls=None, **attrs):
    stack = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, _Node) or node.tag in ('script', 'style', 'noscript'):
            continue
        if ((tag is None or node.tag == tag)
                and (cls is None or cls in node.attrs.get('class', '').split())
                and all(node.attrs.get(key) == value for key, value in attrs.items())):
            yield node
        stack.extend(reversed(node.content))


def _first(root, tag=None, cls=None, **attrs):
    return next(_nodes(root, tag, cls, **attrs), None)


def _text(node):
    if node is None:
        return ''
    parts, stack = [], [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
        elif item.tag not in ('script', 'style', 'noscript'):
            stack.extend(reversed(item.content))
    return re.sub(r'\s+', ' ', ''.join(parts)).strip()


def _product_key(url):
    try:
        parts = urlsplit(url)
        match = re.fullmatch(r'/goods/([A-Za-z0-9]{1,64})/?', parts.path)
        valid = (parts.scheme == 'https' and parts.hostname == 'detail.91jf.com'
                 and not parts.username and not parts.password and parts.port in (None, 443) and match)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ValueError('请使用 91家纺的 HTTPS 商品详情链接')
    return match.group(1)


def _image(url):
    try:
        parts = urlsplit(url or '')
        if parts.scheme == 'https' and parts.hostname and not parts.username and not parts.password:
            return url
    except (TypeError, ValueError):
        pass
    return ''


def _price(value):
    match = re.fullmatch(r'[¥￥]?\s*([0-9]{1,9}(?:\.[0-9]{1,2})?)\s*元?', value)
    if not match:
        return None
    number = float(match.group(1))
    return number if math.isfinite(number) else None


def _read_page(html):
    if not isinstance(html, str) or not html.strip() or len(html) > MAX_HTML_LENGTH:
        raise RuntimeError('91家纺商品页面为空或过大，无法读取')
    root = _Document(html).root
    title = _first(root, cls='pt_name')
    name = _text(_first(title, tag='a')) if title is not None else ''
    if not name:
        raise RuntimeError('91家纺未返回公开商品内容，可能被拦截、需要登录验证或商品已失效')
    store, category_raw = '', ''
    for anchor in _nodes(root, tag='a'):
        try:
            address = urlsplit(anchor.attrs.get('href') or '')
        except ValueError:
            continue
        if (address.hostname in ('www.91jf.com', '91jf.com') and address.path == '/default.php'
                and parse_qs(address.query).get('act') == ['store_goods'] and _text(anchor) == '店铺信息'):
            store = (anchor.attrs.get('title') or '').strip()
        if address.path == '/index/category_goods_list' and address.hostname in (None, 'detail.91jf.com'):
            category_raw = _text(anchor)
    scope = _first(root, id='spec_div')
    colors, rows = {}, []
    if scope is not None:
        for choices in _nodes(scope, cls='spec_pic_list'):
            for anchor in _nodes(choices, tag='a'):
                color_id, label = anchor.attrs.get('data-id'), (anchor.attrs.get('title') or '').strip()
                if not color_id or not label:
                    continue
                picture = _first(anchor, tag='img')
                entry = dict(name=label, image=_image(picture.attrs.get('src')) if picture else '')
                if color_id in colors and colors[color_id]['name'] != label:
                    raise RuntimeError('91家纺页面同一花色编号对应不同名称，请重新核对')
                colors[color_id] = entry
        for row in _nodes(scope, tag='tr', cls='spec_info_tr'):
            spec = _text(_first(row, cls='td_spec'))
            color_id = row.attrs.get('data-value') or ''
            if not spec:
                continue
            if color_id not in colors:
                # A blank/unknown colour association is not a usable SKU.
                raise RuntimeError('91家纺规格行无法对应公开花色标签，请重新读取商品')
            rows.append(dict(color=colors[color_id]['name'], spec=spec,
                             cost=_price(_text(_first(row, cls='td_price'))),
                             sku_id=_text(_first(row, cls='sku_id')),
                             source_color_id=color_id, source_size_id=row.attrs.get('data-id') or '',
                             stock=None, stock_known=False, image=colors[color_id]['image']))
    return dict(name=name, store_name=store, category_raw=category_raw, colors=colors, skus=rows)


def parse_html(html, url, only_stock=True, variant_pages=()):
    """Read actual SKU rows from one or more snapshots of the same product.

    variant_pages is a sequence of HTML strings collected through ordinary
    public colour selections. No credentials, script evaluation, hidden API,
    price-range expansion, inventory guessing or website requests are used.
    """
    key = _product_key(url)
    if (isinstance(variant_pages, (str, bytes)) or not isinstance(variant_pages, (list, tuple))
            or len(variant_pages) > 30):
        raise ValueError('91家纺补充花色页面须为至多 30 个 HTML 文本的列表')
    first = _read_page(html)
    colors, combinations, sku_bindings = dict(first['colors']), {}, {}
    for page in [first] + [_read_page(value) for value in variant_pages]:
        if page['name'] != first['name'] or page['store_name'] != first['store_name']:
            raise RuntimeError('91家纺补充页面不是同一商品或同一店铺，未合并规格')
        for color_id, entry in page['colors'].items():
            if color_id in colors and colors[color_id]['name'] != entry['name']:
                raise RuntimeError('91家纺花色标签发生变化，请重新读取商品')
            colors[color_id] = entry
        for row in page['skus']:
            pair = (row['color'], row['spec'])
            if row['sku_id']:
                if row['sku_id'] in sku_bindings and sku_bindings[row['sku_id']] != pair:
                    raise RuntimeError('91家纺同一 SKU 编号出现不同花色或尺寸，未合并')
                sku_bindings[row['sku_id']] = pair
            previous = combinations.get(pair)
            if previous:
                if (previous['sku_id'] and row['sku_id'] and previous['sku_id'] != row['sku_id']):
                    raise RuntimeError('91家纺同一规格出现多个 SKU 编号，请核对商品')
                if previous['cost'] is not None and row['cost'] is not None and previous['cost'] != row['cost']:
                    raise RuntimeError('91家纺同一规格价格发生变化，请重新读取商品')
                if previous['cost'] is None and row['cost'] is not None:
                    combinations[pair] = row
            else:
                combinations[pair] = row
    skus = list(combinations.values())
    parsed_colors = {row['color'] for row in skus}
    partial = not skus or len(parsed_colors) < len(colors)
    category_leaf = re.split(r'[>＞]', first['category_raw'])[-1].strip()
    category = cats.normalize({'冬被': '被芯'}.get(category_leaf, category_leaf))
    prices = [row['cost'] for row in skus if row['cost'] is not None]
    warnings = ['91家纺未提供可核实库存，需与商家确认；采购数量及最大购买量不作为库存。']
    if partial:
        warnings.append(f'页面列出 {len(colors)} 个花色，当前仅取得 {len(parsed_colors)} 个花色的 {len(skus)} 条真实规格，未补造组合。')
    if not skus:
        warnings.append('公开页面暂未返回规格明细，已识别基本商品信息，请确认页面正常后补读。')
    if any(row['cost'] is None for row in skus):
        warnings.append('部分规格未公开价格，成本价保持空白，请核对后填写。')
    return dict(platform='91jf', goods_id=key, url=url, name=first['name'], store_name=first['store_name'],
                brand='', category=category, category_raw=first['category_raw'], category_known=cats.is_known(category),
                colors=list(colors.values()), specs=list(dict.fromkeys(row['spec'] for row in skus)), skus=skus,
                price_min=min(prices) if prices else None, price_max=max(prices) if prices else None,
                image=next((entry['image'] for entry in colors.values() if entry['image']), ''),
                main_images=[], detail_images=[], detail_groups={}, attrs={}, cached=False, warnings=warnings,
                stats=dict(total=len(skus), in_stock=None, hidden=0, hidden_colors=[], hidden_specs=[],
                           only_stock=False, requested_only_stock=bool(only_stock), fallback=False,
                           stock_known=False, partial=partial, available_color_count=len(colors),
                           parsed_color_count=len(parsed_colors), price_scope='parsed_skus'),
                field_sources=dict(name='.pt_name > a', store_name='a[title][href*="act=store_goods"]',
                                   category='a[href*="/index/category_goods_list"]',
                                   colors='#spec_div .spec_pic_list a[data-id][title]',
                                   skus='#spec_div tr.spec_info_tr: data-value -> color data-id; .td_spec; .td_price; .sku_id',
                                   stock='not provided; purchase quantity and maximum purchase limit ignored',
                                   captured_pages=1+len(variant_pages)))
