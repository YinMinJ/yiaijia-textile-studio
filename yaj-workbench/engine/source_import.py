"""Identify supplier product links and read their public product pages."""
import logging
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

import requests

from . import source as zyt
from .source_links import parse_link


MAX_PAGE_BYTES = 5 * 1024 * 1024
PLATFORM_LABELS = {'zhaojiafang': '找家纺', 'zhaoyuantou': '找源头', '91jf': '91家纺'}
ZYT_ROOT = 'https://www.zhaoyuantou.com/merchandise/'
_91_BROWSER = threading.BoundedSemaphore()
_LOG = logging.getLogger(__name__)


class SourceUnavailable(ValueError):
    """The source page could not be read or required verification."""


def identify(link):
    link = str(link or '').strip()
    if re.fullmatch(r'[0-9]{5,32}', link):
        return parse_link(ZYT_ROOT + link)
    try:
        return parse_link(link)
    except ValueError as original:
        # Older Find Source links placed their numeric product ID in the query.
        # Never interpret query values on other platforms as Find Source IDs.
        try:
            parts = urlsplit(link)
            if (len(link) <= 2000 and parts.scheme == 'https'
                    and parts.netloc.lower() in ('zhaoyuantou.com', 'www.zhaoyuantou.com')):
                ids = parse_qs(parts.query).get('goods_id', [])
                if len(ids) == 1 and re.fullmatch(r'[0-9]{5,32}', ids[0]):
                    return parse_link(ZYT_ROOT + ids[0])
        except ValueError:
            pass
        raise ValueError('请使用找家纺、找源头或91家纺的商品详情链接。找源头也支持数字商品 ID。') from original


def _read_zhaojiafang(key):
    url = f'https://detail.zhaojiafang.com/goods/{key}'
    blocked = '找家纺限制了服务器访问。请打开商品原页，将网页另存为 HTML 后在这里导入。'
    try:
        with requests.get(url, timeout=(5, 9), stream=True, allow_redirects=False) as response:
            if response.status_code in (401, 403, 405, 429, 468) or response.is_redirect:
                raise SourceUnavailable(blocked)
            if response.status_code == 404:
                raise SourceUnavailable('找家纺商品页不存在，请核对链接。')
            response.raise_for_status()
            buffer = bytearray()
            for chunk in response.iter_content(65536):
                buffer.extend(chunk)
                if len(buffer) > MAX_PAGE_BYTES:
                    raise SourceUnavailable('找家纺网页过大，请检查商品原页。')
            html = buffer.decode('utf-8-sig', errors='replace')
    except requests.RequestException as error:
        raise SourceUnavailable('暂时读不到找家纺商品页，可以导入已保存的网页。') from error
    if 'Confirm You Are Human' in html or ('SafeLine WAF' in html and '__NEXT_DATA__' not in html):
        raise SourceUnavailable(blocked)
    return html


def _read_91jf(key):
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    if not _91_BROWSER.acquire(timeout=1):
        raise SourceUnavailable('正在读取另一件91家纺商品，请稍后再试。')
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='chrome', headless=True, timeout=6000)
            try:
                page = browser.new_page()
                # Large product photos are not needed to read the SKU table.
                page.route('**/*', lambda route: route.abort() if route.request.resource_type in ('image', 'media', 'font') else route.continue_())
                url = f'https://detail.91jf.com/goods/{key}'
                response = page.goto(url, wait_until='domcontentloaded', timeout=14000)
                if response is None or response.status >= 400 or urlsplit(page.url).netloc != 'detail.91jf.com':
                    raise SourceUnavailable('暂时读不到91家纺商品页，请打开原页检查链接或登录状态。')
                if urlsplit(page.url).path.rstrip('/') != f'/goods/{key}':
                    raise SourceUnavailable('91家纺打开的商品与输入链接不一致，请核对原页。')
                page.locator('.pt_name > a').first.wait_for(state='visible', timeout=3500)
                original = page.content()
                color_selector = '#spec_div .spec_pic_list a[data-id][title]'
                colors = page.locator(color_selector)
                color_ids = colors.evaluate_all('(links) => links.map(link => link.dataset.id)')
                rows = '#spec_div tr.spec_info_tr[data-value]'
                snapshots = []
                seen = set(page.locator(rows).evaluate_all('(rows) => rows.map(row => row.dataset.value)'))
                deadline = time.monotonic() + 24
                for color_id in list(dict.fromkeys(color_ids))[:20]:
                    if color_id in seen or not re.fullmatch(r'[0-9]{1,30}', color_id or ''):
                        continue
                    remaining = int((deadline - time.monotonic()) * 1000)
                    if remaining < 400:
                        break
                    try:
                        page.locator(f'{color_selector}[data-id="{color_id}"]').first.click(timeout=min(3500, remaining))
                        remaining = int((deadline - time.monotonic()) * 1000)
                        page.locator(f'{rows}[data-value="{color_id}"]').first.wait_for(
                            state='visible', timeout=max(1, min(4000, remaining)))
                    except TimeoutError:
                        continue
                    snapshots.append(page.content())
                    seen.add(color_id)
                return original, snapshots
            finally:
                browser.close()
    except Error as error:
        _LOG.info('91jf public page unavailable: %s', type(error).__name__)
        raise SourceUnavailable('暂时读不到91家纺商品页，请打开原页确认商品仍可查看。') from error
    finally:
        _91_BROWSER.release()


def fetch(link, only_stock=True, saved_page=None):
    product = identify(link)
    platform = product['platform']
    key = product['product_key']
    url = product['url']

    if saved_page is not None and platform != 'zhaojiafang':
        raise ValueError('保存网页导入适用于找家纺商品。')
    if platform == 'zhaoyuantou':
        info = zyt.fetch(url, only_stock=only_stock, with_images=False)
        info['stats']['stock_known'] = True
    elif platform == 'zhaojiafang':
        from . import source_zhaojiafang

        html = saved_page if saved_page is not None else _read_zhaojiafang(key)
        try:
            info = source_zhaojiafang.parse_html(html, url, only_stock)
        except RuntimeError as error:
            if saved_page is not None:
                raise ValueError(str(error)) from error
            raise SourceUnavailable(str(error)) from error
    else:
        from . import source_91jf

        html, variants = _read_91jf(key)
        info = source_91jf.parse_html(html, url, only_stock, variant_pages=variants)

    info.update(url=url, platform=platform, platform_label=PLATFORM_LABELS[platform])
    return info
