"""工作台共享词表。仅保存自定义词及停用的内置规则 ID，保留原始内置规则。"""
import json
import os
import tempfile
import threading
import uuid
from functools import lru_cache
from pathlib import Path

RULES_PATH = Path(__file__).resolve().parent.parent / "data" / "word_rules.json"
_lock = threading.Lock()


class Conflict(Exception):
    pass


@lru_cache(maxsize=2)
def _read(path, identity):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def load():
    """按文件版本缓存只读快照，查图线程和独立设计进程均可直接读取。"""
    try:
        st = RULES_PATH.stat()
    except FileNotFoundError:
        return {"revision": "0", "custom": [], "disabled": []}
    return _read(RULES_PATH, (st.st_ino, st.st_mtime_ns, st.st_size))


def _value(value, field):
    if not isinstance(value, str):
        raise ValueError(field + "必须是文本")
    value = value.strip()
    if len(value) > 80 or not value.isprintable():
        raise ValueError(field + "限 80 个字，不能含换行或控制字符")
    return value


def normalize(data, builtin_ids):
    if not isinstance(data, dict) or not isinstance(data.get("revision"), str):
        raise ValueError("请先读取最新词表")
    custom, disabled = data.get("custom"), data.get("disabled")
    if not isinstance(custom, list) or len(custom) > 1000:
        raise ValueError("自定义词表最多可保存 1000 条")
    if not isinstance(disabled, list) or not all(isinstance(i, str) and i in builtin_ids for i in disabled):
        raise ValueError("内置规则编号无效，请刷新后重试")
    rows, seen = [], set()
    for item in custom:
        if not isinstance(item, dict) or not isinstance(item.get("enabled"), bool):
            raise ValueError("请指定每个词的启用状态")
        word = _value(item.get("word"), "违禁词")
        replacement = _value(item.get("replacement", ""), "替换词")
        if not word:
            raise ValueError("违禁词不能为空")
        if word.casefold() in seen:
            raise ValueError(f"「{word}」重复了，请保留一条")
        seen.add(word.casefold())
        review = item.get("review_only", False)
        if not isinstance(review, bool) or (review and replacement):
            raise ValueError("仅提醒的词不能同时设置替换内容")
        row = dict(word=word, replacement=replacement, enabled=item["enabled"])
        if review:
            row["review_only"] = True
        note = _value(item.get("note", ""), "核实说明")
        if note:
            row["note"] = note
        rows.append(row)
    return dict(custom=rows, disabled=sorted(set(disabled)), revision=uuid.uuid4().hex)


def save(config, expected):
    RULES_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _lock, RULES_PATH.with_suffix(".lock").open("a+b") as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        if load()["revision"] != expected:
            raise Conflict("词表已在其他页面更新，请重新加载后再操作")
        fd, name = tempfile.mkstemp(prefix=".word_rules-", dir=RULES_PATH.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, RULES_PATH)
        finally:
            Path(name).unlink(missing_ok=True)
