# -*- coding: utf-8 -*-
"""gunicorn 入口：先建库再交应用（app.py 只在 __main__ 里初始化）。"""
from engine import db

db.init_db()

from app import app  # noqa: E402  gunicorn 用 wsgi:app
