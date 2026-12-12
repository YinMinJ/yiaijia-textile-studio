"""Persist supported supplier product links without fetching external sites."""
from contextlib import closing
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from flask import jsonify, request

from . import db


MAX_LINKS = 30
MAX_URL_LENGTH = 2000
MAX_BODY_BYTES = MAX_LINKS * MAX_URL_LENGTH * 6 + 4096
RULES = {
    'detail.zhaojiafang.com': ('zhaojiafang', re.compile(r'/goods/([0-9]{1,32})/?')),
    'www.zhaoyuantou.com': ('zhaoyuantou', re.compile(r'/merchandise/([0-9]{1,32})/?')),
    'detail.91jf.com': ('91jf', re.compile(r'/goods/([A-Za-z0-9]{1,64})/?')),
}
SCHEMA = """CREATE TABLE IF NOT EXISTS source_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL CHECK(platform IN ('zhaojiafang','zhaoyuantou','91jf')),
    url TEXT NOT NULL,
    product_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(platform, product_key)
)"""


def parse_link(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('每条货源链接都须为完整商品网址')
    if len(value) > MAX_URL_LENGTH:
        raise ValueError(f'每条链接最多 {MAX_URL_LENGTH} 个字符')
    url = value.strip()
    if '\\' in url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError('链接包含空白或非法字符，请粘贴完整商品网址')
    try:
        parts = urlsplit(url)
        rule = RULES.get(parts.hostname)
        valid = (parts.scheme == 'https' and rule and parts.username is None
                 and parts.password is None and parts.port in (None, 443))
    except (ValueError, UnicodeError):
        valid = False
    if not valid:
        raise ValueError('仅支持找家纺、找源头、91家纺的 HTTPS 商品链接')
    platform, pattern = rule
    match = pattern.fullmatch(parts.path)
    if not match:
        raise ValueError('请使用商品详情链接，店铺、搜索或分享跳转地址不能收藏')
    product_key = match.group(1)
    if platform != '91jf':
        product_key = str(int(product_key))
        if product_key == '0':
            raise ValueError('商品编号无效')
    # Preserve the submitted query and fragment; identity excludes tracking data.
    return dict(platform=platform, url=url, product_key=product_key)


def _rows(connection):
    return [dict(row) for row in connection.execute(
        'SELECT id,platform,url,product_key,created_at FROM source_links ORDER BY id DESC')]


def init_db():
    """Add one isolated table to the existing workbench database."""
    with closing(db.conn()) as connection, connection:
        connection.execute(SCHEMA)


def list_links():
    with closing(db.conn()) as connection:
        return _rows(connection)


def add_links(urls):
    if not isinstance(urls, list) or not 1 <= len(urls) <= MAX_LINKS:
        raise ValueError(f'请一次提交 1 至 {MAX_LINKS} 条商品链接')
    # Validate the entire batch before opening a write transaction.
    entries = [parse_link(value) for value in urls]
    created_at = datetime.now(timezone.utc).isoformat()
    with closing(db.conn()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        added = 0
        for entry in entries:
            cursor = connection.execute(
                'INSERT INTO source_links(platform,url,product_key,created_at) VALUES(?,?,?,?) '
                'ON CONFLICT(platform,product_key) DO NOTHING',
                (entry['platform'], entry['url'], entry['product_key'], created_at))
            added += cursor.rowcount
        return _rows(connection), added


def delete_link(link_id):
    with closing(db.conn()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute('DELETE FROM source_links WHERE id=?', (link_id,))
        return _rows(connection)


def register(app):
    init_db()

    @app.route('/api/source/links', methods=['GET', 'POST'])
    def source_link_collection():
        if request.method == 'GET':
            return jsonify(ok=True, links=list_links())
        try:
            if request.content_length and request.content_length > MAX_BODY_BYTES:
                raise ValueError('本次链接内容过长，请分批提交')
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                raise ValueError('请求内容须包含 urls 商品链接列表')
            links, added = add_links(body.get('urls'))
            return jsonify(ok=True, links=links, added=added)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400

    @app.route('/api/source/links/<int:link_id>', methods=['DELETE'])
    def source_link_remove(link_id):
        return jsonify(ok=True, links=delete_link(link_id))
