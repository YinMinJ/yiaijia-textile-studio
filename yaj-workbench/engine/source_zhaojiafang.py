# -*- coding: utf-8 -*-
"""Parse the product data embedded in a public 找家纺 product page.

The observed public Next.js page contains goodsInfo in __NEXT_DATA__. No API,
login state, JavaScript execution or external requests are needed by this parser.
Only the product's spec.data matrix supplies SKU combinations and prices; lists
of available dimension labels must never be expanded into invented combinations.
"""
import json
import math
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from . import categories as cats


class _NextData(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.capture = False
        self.parts = []
        self.documents = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'script' and dict(attrs).get('id') == '__NEXT_DATA__':
            self.capture = True
            self.parts = []

    def handle_data(self, value):
        if self.capture:
            self.parts.append(value)

    def handle_endtag(self, tag):
        if self.capture and tag.lower() == 'script':
            self.documents.append(''.join(self.parts))
            self.capture = False


def _string(value):
    return value.strip() if isinstance(value, str) else ''


def _number(value):
    if value is None or isinstance(value, bool) or value == '':
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _integer(value):
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def _image(value):
    value = _string(value)
    try:
        url = urlsplit(value)
        if url.scheme == 'https' and url.netloc and not url.username and not url.password:
            return value
    except ValueError:
        pass
    return ''


def _product_key(url):
    try:
        parts = urlsplit(url)
        match = re.fullmatch(r'/goods/([0-9]{1,32})/?', parts.path)
        valid = (parts.scheme == 'https' and parts.hostname == 'detail.zhaojiafang.com'
                 and parts.port in (None, 443) and not parts.username and not parts.password and match)
    except (TypeError, ValueError):
        valid = False
    if not valid or int(match.group(1)) <= 0:
        raise ValueError('请使用找家纺的 HTTPS 商品详情链接')
    return str(int(match.group(1)))


def _dimension_values(dimension):
    values = dimension.get('spec')
    if not isinstance(values, list):
        raise RuntimeError('找家纺商品的规格标签结构已变化，请手动核对商品')
    result = {}
    for entry in values:
        if not isinstance(entry, dict):
            raise RuntimeError('找家纺商品包含无效规格标签')
        key = str(entry.get('sp_value_id') or '')
        name = _string(entry.get('sp_value'))
        if not key or not name or key in result:
            raise RuntimeError('找家纺商品存在缺失或重复的规格编号')
        result[key] = dict(name=name, image=_image(entry.get('sp_image')))
    return result


def _base_product(info, detail, store, url, gid, name):
    category_nodes = info.get('gc') or []
    category_path = [_string(item.get('gc_name')) for item in category_nodes if isinstance(item, dict)] if isinstance(category_nodes, list) else []
    category_raw = next((value for value in reversed(category_path) if value), '')
    category_aliases = {'床笠': '床单床笠', '床品套件': '床上套件'}
    category = category_aliases.get(category_raw, cats.normalize(category_raw))
    if not cats.is_known(category):
        for ancestor in reversed(category_path[:-1]):
            candidate = category_aliases.get(ancestor, cats.normalize(ancestor))
            if cats.is_known(candidate):
                category = candidate
                break
    images = detail.get('images') or []
    return dict(
        goods_id=str(detail.get('goods_commonid') or gid), sku_goods_id=gid, url=url,
        name=name, store_name=_string(store.get('store_name')), brand='',
        category=category, category_raw=category_raw, category_path=category_path,
        category_known=bool(category) and cats.is_known(category),
        image=_image(images[0]) if isinstance(images, list) and images else '',
        main_images=[], detail_images=[], detail_groups={}, attrs={})


def _without_public_skus(product, only_stock):
    if not product['store_name']:
        raise RuntimeError('找家纺未公开规格，且缺少店铺资料，请手动核对商品')
    product.update(colors=[], specs=[], skus=[], price_min=None, price_max=None,
                   stats=dict(total=0, in_stock=0, hidden=0, hidden_colors=[], hidden_specs=[],
                              only_stock=False, requested_only_stock=bool(only_stock), stock_known=False,
                              fallback=False, unknown_stock=0, specs_unavailable=True,
                              stock_notice='该商品未公开SKU规格与库存，已保留基础商品资料，请手动核对并补充规格、成本和库存'))
    return product


def parse_html(html, url, only_stock=True):
    """Return the existing source-import shape from a public HTML response.

    Missing prices/stock are nullable. Known sold-out or delisted entries may be
    filtered, while unknown stock is retained and reported for manual checking.
    A genuine all-sold-out product never silently falls back to sellable stock.
    """
    gid = _product_key(url)
    if not isinstance(html, str) or len(html) > 8 * 1024 * 1024:
        raise RuntimeError('找家纺页面内容为空或过大，无法读取商品')
    page = _NextData()
    page.feed(html)
    if len(page.documents) != 1:
        raise RuntimeError('找家纺页面未提供公开商品数据，可能需要登录、验证，或商品已失效')
    try:
        document = json.loads(page.documents[0])
        info = document['props']['pageProps']['goodsInfo']
        detail = info['goods_detail']
        store = info.get('store') or {}
    except (ValueError, TypeError, KeyError):
        raise RuntimeError('找家纺公开商品数据无法解析，请确认商品页面可正常打开') from None
    if not isinstance(detail, dict) or not isinstance(store, dict):
        raise RuntimeError('找家纺商品或店铺数据格式已变化')
    if str(detail.get('goods_id') or '') != gid:
        raise RuntimeError('找家纺返回的商品编号与链接不一致，请核对商品后重试')
    name = _string(detail.get('spu_name')) or _string(detail.get('sku_name'))
    if not name:
        raise RuntimeError('找家纺公开页面未提供商品名称')
    product = _base_product(info, detail, store, url, gid, name)
    spec_info = info.get('spec')
    if spec_info is None or spec_info == {}:
        return _without_public_skus(product, only_stock)
    if not isinstance(spec_info, dict):
        raise RuntimeError('找家纺规格组合结构与已验证格式不同，请手动核对')
    dimensions, matrix = spec_info.get('spec'), spec_info.get('data')
    if isinstance(matrix, dict) and not matrix:
        return _without_public_skus(product, only_stock)
    if (not isinstance(dimensions, list) or len(dimensions) != 2
            or not all(isinstance(d, dict) for d in dimensions) or not isinstance(matrix, dict)):
        raise RuntimeError('找家纺规格组合结构与已验证格式不同，请手动核对')
    color_dims = [d for d in dimensions if d.get('is_color') in (1, '1')]
    if len(color_dims) != 1:
        raise RuntimeError('找家纺未明确标识花色维度，请手动核对')
    color_dimension = color_dims[0]
    size_dimension = next(d for d in dimensions if d is not color_dimension)
    color_values, size_values = _dimension_values(color_dimension), _dimension_values(size_dimension)

    all_skus = []
    seen_skus = set()
    skipped_unlabelled_inactive = 0
    skipped_unknown_stock = 0
    for color_id, sizes in matrix.items():
        if not isinstance(sizes, dict) or (color_id not in color_values and not sizes):
            raise RuntimeError('找家纺商品的花色组合结构无效')
        for size_id, source in sizes.items():
            if not isinstance(source, dict):
                raise RuntimeError('找家纺商品的规格明细结构无效')
            sku_id = str(source.get('goods_id') or '')
            if not re.fullmatch(r'[0-9]{1,32}', sku_id) or int(sku_id) <= 0 or sku_id in seen_skus:
                raise RuntimeError('找家纺商品组合缺少唯一SKU编号')
            seen_skus.add(sku_id)
            stock = _integer(source.get('goods_storage'))
            state = _integer(source.get('goods_state'))
            if color_id not in color_values or size_id not in size_values:
                # The source retains some delisted rows after removing their labels.
                if state != 0:
                    raise RuntimeError('找家纺商品组合包含无法对应的花色或尺码编号')
                skipped_unlabelled_inactive += 1
                skipped_unknown_stock += stock is None
                continue
            active = state == 1 if state is not None else None
            all_skus.append(dict(
                color=color_values[color_id]['name'], spec=size_values[size_id]['name'],
                cost=_number(source.get('goods_price')), stock=stock,
                stock_known=stock is not None and active is not None,
                active=active, sku_id=sku_id, weight=_number(source.get('goods_weight')),
                image=_image(source.get('goods_image')) or color_values[color_id]['image']))
    if not all_skus and matrix and not skipped_unlabelled_inactive:
        raise RuntimeError('找家纺商品未包含有效规格组合')
    skus = [s for s in all_skus if not only_stock or
            not (s['active'] is False or (s['stock'] is not None and s['stock'] <= 0))]
    color_names = {s['color'] for s in skus}
    spec_names = {s['spec'] for s in skus}
    colors = [value for value in color_values.values() if value['name'] in color_names]
    specs = [value['name'] for value in size_values.values() if value['name'] in spec_names]
    total = len(all_skus) + skipped_unlabelled_inactive
    unknown_stock = sum(not s['stock_known'] for s in all_skus) + skipped_unknown_stock
    stock_known = bool(total) and unknown_stock == 0
    prices = [s['cost'] for s in skus if s['cost'] is not None]
    product.update(colors=colors, specs=specs, skus=skus,
        stats=dict(total=total, in_stock=sum(s['stock_known'] and s['active'] and s['stock'] > 0 for s in all_skus),
                   hidden=total-len(skus), hidden_colors=[v['name'] for v in color_values.values() if v['name'] not in color_names],
                   hidden_specs=[v['name'] for v in size_values.values() if v['name'] not in spec_names],
                   only_stock=bool(only_stock), stock_known=stock_known, fallback=False,
                   unknown_stock=unknown_stock, skipped_unlabelled_inactive=skipped_unlabelled_inactive,
                   stock_notice='' if stock_known else '部分或全部库存未公开，请下单前核对'),
        price_min=min(prices) if prices else None, price_max=max(prices) if prices else None)
    if skipped_unlabelled_inactive:
        product['warnings'] = [f'已跳过 {skipped_unlabelled_inactive} 个缺少花色或尺码标签且已下架的规格组合，请到原页核对。']
    return product
