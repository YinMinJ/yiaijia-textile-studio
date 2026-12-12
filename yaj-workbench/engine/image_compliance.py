# -*- coding: utf-8 -*-
"""已做好主图 / 详情页批量违禁词检查与原版输出引擎。

核心原则：
1. 无违禁词的图片：原文件字节级直出（shutil.copy2），0 重编码、0 改尺寸、0 费用。
2. 命中违禁词的图片：
   - 若模式为 auto_fix：保持原尺寸和其余 99% 原像素不动，仅局部精准修正违禁词
     （支持「优先千问 AI 局部改字 + OCR 复检 + OpenCV 无痕兜底」或「纯本地无痕修补 0 元」）；
   - 若模式为 scan_only：保留原图不动，标出全部命中违禁词及改写建议，事后可按需逐张点修。
3. 后台异步处理并原子落盘 job.json，大批上传不超时、刷新页面可恢复，同时支持单张切换与一键下载原版 ZIP。
"""
import json
import os
import re
import shutil
import threading
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps

from . import compliance, db, detail_check, logo_clean

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".jfif"}
MAX_BATCH_FILES = 60

_LOCKS_GUARD = threading.Lock()
_JOB_LOCKS = {}


def _job_lock(jid):
    with _LOCKS_GUARD:
        lk = _JOB_LOCKS.get(jid)
        if lk is None:
            lk = threading.Lock()
            _JOB_LOCKS[jid] = lk
        return lk


def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _root_dir():
    d = db.OUT_DIR / "compliance_check"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_id(jid):
    s = re.sub(r"[^a-zA-Z0-9_-]", "", str(jid or ""))
    if not s or len(s) > 48:
        raise ValueError("无效的检查任务编号")
    return s


def _safe_filename(name, fallback):
    base = Path(str(name or "")).name
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", base).strip(" .")
    if not base:
        return fallback
    stem = Path(base).stem[:80] or Path(fallback).stem
    ext = Path(base).suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = Path(fallback).suffix.lower() or ".jpg"
    return stem + ext


def _url_of(path: Path):
    return "/media/" + path.resolve().relative_to(db.DATA_DIR.resolve()).as_posix()


def _save_job(job_dir: Path, doc: dict):
    doc["updated_at"] = _now_str()
    tmp = job_dir / "job.json.tmp"
    target = job_dir / "job.json"
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def _load_job(jid):
    jid = _safe_id(jid)
    job_dir = _root_dir() / jid
    jf = job_dir / "job.json"
    if not jf.is_file():
        raise LookupError("查图任务不存在或已被清理")
    return job_dir, json.loads(jf.read_text(encoding="utf-8"))


def _save_repaired_preserving_format(im: Image.Image, out_path: Path, orig_ext: str):
    ext = (orig_ext or ".jpg").lower()
    if ext == ".png":
        im.save(out_path, "PNG", optimize=True)
    elif ext == ".webp":
        im.save(out_path, "WEBP", quality=95)
    elif ext == ".bmp":
        im.save(out_path, "BMP")
    else:
        im.convert("RGB").save(out_path, "JPEG", quality=95, subsampling=0, optimize=True)


def _format_hits(raw_hits):
    out = []
    words = []
    for it in raw_hits or []:
        wlist = [h["word"] for h in (it.get("hits") or []) if h.get("word")]
        labels = list(dict.fromkeys(h.get("label") or "" for h in (it.get("hits") or []) if h.get("label")))
        for w in wlist:
            if w not in words:
                words.append(w)
        out.append(dict(
            text=it.get("text") or "",
            clean=it.get("clean") or "",
            words=wlist,
            labels=labels,
            box=[round(float(v), 1) for v in (it.get("box") or [])],
        ))
    return out, words


def _recompute_stats(doc: dict):
    items = doc.get("items") or []
    total = len(items)
    done = sum(1 for x in items if x.get("status") not in ("pending", "scanning"))
    clean_cnt = sum(1 for x in items if x.get("status") == "clean")
    fixed_cnt = sum(1 for x in items if x.get("status") == "fixed")
    logo_removed_cnt = sum(1 for x in items if x.get("logo_removed"))
    hit_unfixed = sum(1 for x in items if x.get("status") in ("hit", "kept_original"))
    err_cnt = sum(1 for x in items if x.get("status") == "error")
    ai_calls = sum(int(x.get("ai_calls") or (1 if x.get("ai_used") else 0)) for x in items)
    doc["stats"] = dict(
        total=total,
        done=done,
        clean=clean_cnt,
        review=sum(1 for x in items if x.get("reviews")),
        fixed=fixed_cnt,
        logo_removed=logo_removed_cnt,
        hit_unfixed=hit_unfixed,
        error=err_cnt,
        ai_calls=ai_calls,
        est_cost_yuan=round(ai_calls * 0.20, 2),
    )


def _rebuild_zip(job_dir: Path, doc: dict):
    items = [x for x in (doc.get("items") or []) if x.get("out_path") and Path(x["out_path"]).is_file()]
    if not items:
        doc["zip_url"] = ""
        doc["zip_name"] = ""
        doc["clean_zip_url"] = ""
        return

    kinds = {x.get("kind") for x in items}
    has_both = ("main" in kinds) and ("detail" in kinds)
    ts = datetime.now().strftime("%m%d_%H%M%S")

    # 清理旧的 zip 包，只留最新一份省空间
    for old in job_dir.glob("*.zip"):
        try:
            old.unlink()
        except OSError:
            pass

    def _arc_name(item, used_names):
        prefix = ("主图/" if item.get("kind") == "main" else "详情页/") if has_both else ""
        base = item.get("orig_name") or Path(item["out_path"]).name
        cand = prefix + base
        if cand in used_names:
            stem = Path(base).stem
            ext = Path(base).suffix
            idx = 2
            while f"{prefix}{stem}_{idx}{ext}" in used_names:
                idx += 1
            cand = f"{prefix}{stem}_{idx}{ext}"
        used_names.add(cand)
        return cand

    # 1) 完整输出包（无违禁词的原版 + 已修正违禁词的版本；未修的也包含在内以便整体核对）
    zip_name = f"合规原版套图_{ts}.zip"
    zip_path = job_dir / zip_name
    used = set()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for it in items:
            zf.write(it["out_path"], _arc_name(it, used))
    doc["zip_url"] = _url_of(zip_path)
    doc["zip_name"] = zip_name
    doc["zip_bytes"] = zip_path.stat().st_size

    # 2) 如果存在「尚未修正的违禁图」，额外提供一个「仅纯净无违禁词原版」ZIP，方便直接先传无问题的图
    pass_items = [x for x in items if x.get("status") in ("clean", "fixed") and not x.get("reviews")]
    if 0 < len(pass_items) < len(items):
        cz_name = f"仅通过合规原版_{ts}.zip"
        cz_path = job_dir / cz_name
        used2 = set()
        with zipfile.ZipFile(cz_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for it in pass_items:
                zf.write(it["out_path"], _arc_name(it, used2))
        doc["clean_zip_url"] = _url_of(cz_path)
        doc["clean_zip_name"] = cz_name
        doc["clean_zip_count"] = len(pass_items)
    else:
        doc["clean_zip_url"] = ""
        doc["clean_zip_name"] = ""
        doc["clean_zip_count"] = len(pass_items)


def _process_one_item(job_dir: Path, item: dict, mode: str, use_ai: bool, settings: dict, remove_logo: bool = True):
    orig_path = Path(item["orig_path"])
    out_dir = job_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    orig_ext = orig_path.suffix.lower() or ".jpg"
    out_path = out_dir / f"{item['id']}_{orig_path.name}"

    try:
        with Image.open(orig_path) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert("RGB")
            w, h = im.size
        item["size"] = [w, h]
        all_ocr = detail_check._ocr_image(im)

        logo_info = None
        logo_removed = False
        logo_method = "none"
        ai_calls = 0

        # 1) 检测左上角品牌 Logo
        if remove_logo:
            logo_info = logo_clean.detect_top_left_logo(
                im, all_ocr=all_ocr, settings=settings if use_ai else None, use_ai=bool(use_ai)
            )
            item["logo_detected"] = bool(logo_info)
            item["logo_label"] = (logo_info or {}).get("label") or ""
            item["logo_box"] = (logo_info or {}).get("box") or []
            if logo_info and mode != "scan_only":
                cleaned_im, logo_removed, logo_method, _ = logo_clean.remove_top_left_logo(
                    im, logo_info=logo_info, all_ocr=all_ocr,
                    settings=settings if use_ai else None, use_ai=bool(use_ai)
                )
                if logo_removed:
                    im.close()
                    im = cleaned_im
                    if logo_method == "ai_logo_clean":
                        ai_calls += 1
        else:
            item["logo_detected"] = False
            item["logo_label"] = ""
            item["logo_box"] = []

        item["logo_removed"] = bool(logo_removed)
        item["logo_method"] = logo_method

        # 2) 在当前画面（若已去 Logo 则在去完 Logo 的画面）上扫描系统违禁词
        reviews = []
        raw_hits = detail_check.scan(im, reviews=reviews)
        item["reviews"] = list({r["word"]: r for r in reviews}.values())
        hits_fmt, words = _format_hits(raw_hits)
        item["hits"] = hits_fmt
        item["hit_words"] = words
        item["hit_count"] = len(hits_fmt)

        if not raw_hits and not logo_removed and not (logo_info and mode == "scan_only"):
            # 既无违禁词也无左上角 Logo：字节级原版直接复制，0 损耗、0 费用
            shutil.copy2(orig_path, out_path)
            item["status"] = "clean"
            item["method"] = "original_passthrough"
            item["summary"] = "原图保留，部分表述需核实" if reviews else "无违禁词、无左上角Logo · 原版零损直出"
            item["remaining_words"] = []
            item["ai_used"] = False
            item["ai_calls"] = 0
            im.close()
        elif mode == "scan_only":
            # 仅体检模式：保留原版不动，标出违禁词与左上角 Logo
            shutil.copy2(orig_path, out_path)
            item["status"] = "hit"
            item["method"] = "scan_only"
            parts = []
            if logo_info:
                parts.append("发现" + (logo_info.get("label") or "左上角品牌Logo"))
            if words:
                parts.append("发现违禁词：" + "、".join(words))
            item["summary"] = "；".join(parts) or "发现需处理项"
            item["remaining_words"] = list(words)
            item["ai_used"] = False
            item["ai_calls"] = 0
            im.close()
        elif not raw_hits and logo_removed:
            # 仅去除了左上角品牌 Logo（无违禁词）：保持原尺寸与画质输出
            _save_repaired_preserving_format(im, out_path, orig_ext)
            im.close()
            item["status"] = "fixed"
            item["method"] = logo_method
            mtxt = "AI局部去标" if logo_method == "ai_logo_clean" else "无痕去标·0元"
            item["summary"] = f"已去除左上角品牌Logo（{mtxt}），无违禁词"
            item["remaining_words"] = []
            item["ai_used"] = ai_calls > 0
            item["ai_calls"] = ai_calls
        else:
            # 有违禁词（可能同时已去左上角 Logo）：保持原图尺寸和其余区域不动，仅局部改字
            repaired, method, rem = detail_check.repair_compliance(
                im, raw_hits, settings=settings if use_ai else None, use_ai=bool(use_ai)
            )
            im.close()
            _save_repaired_preserving_format(repaired, out_path, orig_ext)
            repaired.close()
            if method == "ai_local_edit":
                ai_calls += 1
            _rem_fmt, rem_words = _format_hits(rem)
            item["remaining_words"] = rem_words
            item["method"] = method
            item["ai_used"] = ai_calls > 0
            item["ai_calls"] = ai_calls
            logo_prefix = "已去左上角Logo + " if logo_removed else ""
            if not rem_words:
                item["status"] = "fixed"
                mtxt = "千问AI局部改字" if method == "ai_local_edit" else "本地无痕修补"
                item["summary"] = f"{logo_prefix}已修正违禁词（{mtxt}）：" + "、".join(words)
            else:
                item["status"] = "hit"
                item["summary"] = f"{logo_prefix}已尝试修图，但仍残留：" + "、".join(rem_words)

        item["out_path"] = str(out_path)
        item["out_url"] = _url_of(out_path)
        item["out_bytes"] = out_path.stat().st_size
        item["error"] = ""
    except Exception as e:
        item["status"] = "error"
        item["error"] = str(e)
        item["summary"] = f"处理失败：{e}"


@compliance.rule_snapshot()
def _run_batch_worker(jid: str):
    lk = _job_lock(jid)
    try:
        with lk:
            job_dir, doc = _load_job(jid)
            doc["status"] = "running"
            _save_job(job_dir, doc)

        settings = db.get_settings()
        mode = doc.get("mode") or "auto_fix"
        use_ai = bool(doc.get("use_ai", True))
        remove_logo = bool(doc.get("remove_logo", True))

        total = len(doc.get("items") or [])
        for idx in range(total):
            with lk:
                job_dir, doc = _load_job(jid)
                item = doc["items"][idx]
                item["status"] = "scanning"
                doc["stage"] = f"正在检查第 {idx + 1} / {total} 张：{item['orig_name']}"
                _save_job(job_dir, doc)

            # 在锁外做耗时的 OCR / 去 Logo / AI 修图，避免阻塞前端轮询读状态
            item_copy = dict(item)
            _process_one_item(job_dir, item_copy, mode, use_ai, settings, remove_logo=remove_logo)

            with lk:
                job_dir, doc = _load_job(jid)
                doc["items"][idx] = item_copy
                _recompute_stats(doc)
                _save_job(job_dir, doc)

        with lk:
            job_dir, doc = _load_job(jid)
            doc["stage"] = "正在打包原版输出 ZIP…"
            _save_job(job_dir, doc)
            _rebuild_zip(job_dir, doc)
            _recompute_stats(doc)
            doc["status"] = "complete"
            st = doc["stats"]
            logo_txt = f"，{st['logo_removed']} 张已去左上角Logo" if st.get("logo_removed") else ""
            doc["stage"] = f"全部检查完成：共 {st['total']} 张（{st['clean']} 张原版直出，{st['fixed']} 张已优化输出{logo_txt}）"
            _save_job(job_dir, doc)
    except Exception as e:
        try:
            with lk:
                job_dir, doc = _load_job(jid)
                doc["status"] = "failed"
                doc["error"] = str(e)
                doc["stage"] = f"检查中断：{e}"
                _save_job(job_dir, doc)
        except Exception:
            pass


def start_batch(file_entries, mode="auto_fix", use_ai=True, title="", remove_logo=True):
    """接收已上传的文件列表 [(kind, FileStorage)], 落盘原图并启动后台检查线程。"""
    if not file_entries:
        raise ValueError("请先上传至少一张已做好的主图或详情页图片")
    if len(file_entries) > MAX_BATCH_FILES:
        raise ValueError(f"单次最多上传 {MAX_BATCH_FILES} 张图片，请分批检查")
    if mode not in ("auto_fix", "scan_only"):
        mode = "auto_fix"

    jid = uuid.uuid4().hex[:16]
    job_dir = _root_dir() / jid
    orig_dir = job_dir / "orig"
    orig_dir.mkdir(parents=True, exist_ok=True)

    items = []
    for idx, (kind, fs) in enumerate(file_entries, 1):
        kind = "detail" if kind == "detail" else "main"
        orig_name = _safe_filename(getattr(fs, "filename", ""), f"{kind}_{idx:02d}.jpg")
        stored_name = f"{idx:02d}_{orig_name}"
        dst = orig_dir / stored_name
        fs.save(str(dst))
        # 验证确实是可读图片
        try:
            with Image.open(dst) as probe:
                w, h = ImageOps.exif_transpose(probe).size
        except Exception:
            dst.unlink(missing_ok=True)
            continue
        items.append(dict(
            id=f"{'M' if kind == 'main' else 'D'}{idx:02d}",
            seq=idx,
            kind=kind,
            orig_name=orig_name,
            orig_path=str(dst),
            orig_url=_url_of(dst),
            orig_bytes=dst.stat().st_size,
            size=[w, h],
            out_path="",
            out_url="",
            out_bytes=0,
            status="pending",
            method="",
            summary="等待检查…",
            hits=[],
            hit_words=[],
            hit_count=0,
            remaining_words=[],
            logo_detected=False,
            logo_removed=False,
            logo_label="",
            logo_method="none",
            ai_used=False,
            ai_calls=0,
            error="",
        ))

    if not items:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise ValueError("未检测到有效的图片文件（支持 JPG/PNG/WebP）")

    main_n = sum(1 for x in items if x["kind"] == "main")
    detail_n = sum(1 for x in items if x["kind"] == "detail")
    batch_kind = "mixed" if (main_n and detail_n) else ("detail" if detail_n else "main")
    auto_title = (title or "").strip()[:60]
    if not auto_title:
        parts = []
        if main_n:
            parts.append(f"{main_n}张主图")
        if detail_n:
            parts.append(f"{detail_n}张详情页")
        auto_title = " + ".join(parts) + " 违禁词检查"

    doc = dict(
        id=jid,
        title=auto_title,
        kind=batch_kind,
        mode=mode,
        use_ai=bool(use_ai),
        remove_logo=bool(remove_logo),
        status="queued",
        stage="准备开始扫描违禁词…",
        created_at=_now_str(),
        updated_at=_now_str(),
        items=items,
        zip_url="",
        zip_name="",
        zip_bytes=0,
        clean_zip_url="",
        clean_zip_name="",
        clean_zip_count=0,
        error="",
    )
    _recompute_stats(doc)
    _save_job(job_dir, doc)

    t = threading.Thread(target=_run_batch_worker, args=(jid,), daemon=True)
    t.start()
    return _public_job(doc)


@compliance.rule_snapshot()
def act_on_item(jid: str, item_id: str, action: str):
    """对单张图执行重新操作：ai_fix / local_fix / strip_logo / keep_original。"""
    if action not in ("ai_fix", "local_fix", "strip_logo", "keep_original"):
        raise ValueError("不支持的操作类型")
    lk = _job_lock(_safe_id(jid))
    with lk:
        job_dir, doc = _load_job(jid)
        if doc.get("status") == "running":
            raise ValueError("该批次正在检查中，请稍候完成后再单张调整")
        target_idx = next((i for i, x in enumerate(doc.get("items") or []) if x.get("id") == item_id), None)
        if target_idx is None:
            raise LookupError("未找到对应的图片项")
        item = dict(doc["items"][target_idx])
        batch_remove_logo = bool(doc.get("remove_logo", True))

    orig_path = Path(item["orig_path"])
    out_path = Path(item["out_path"]) if item.get("out_path") else (job_dir / "out" / f"{item['id']}_{orig_path.name}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    orig_ext = orig_path.suffix.lower() or ".jpg"

    if action == "keep_original":
        shutil.copy2(orig_path, out_path)
        item["out_path"] = str(out_path)
        item["out_url"] = _url_of(out_path)
        item["out_bytes"] = out_path.stat().st_size
        item["logo_removed"] = False
        item["logo_method"] = "none"
        if item.get("hit_count"):
            item["status"] = "kept_original"
            item["method"] = "kept_original"
            item["remaining_words"] = list(item.get("hit_words") or [])
            item["summary"] = "已选择保留原图（含违禁词：" + "、".join(item.get("hit_words") or []) + "）"
        else:
            item["status"] = "clean"
            item["method"] = "original_passthrough"
            item["summary"] = "已恢复原始上传图片"
    elif action == "strip_logo":
        settings = db.get_settings()
        with Image.open(orig_path) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert("RGB")
        cleaned_im, removed, l_method, l_info = logo_clean.remove_top_left_logo(
            im, settings=settings, use_ai=True
        )
        im.close()
        if removed:
            _save_repaired_preserving_format(cleaned_im, out_path, orig_ext)
            cleaned_im.close()
            item["logo_detected"] = True
            item["logo_removed"] = True
            item["logo_label"] = (l_info or {}).get("label") or "左上角品牌Logo"
            item["logo_method"] = l_method
            item["out_path"] = str(out_path)
            item["out_url"] = _url_of(out_path)
            item["out_bytes"] = out_path.stat().st_size
            item["status"] = "fixed"
            item["method"] = l_method
            if l_method == "ai_logo_clean":
                item["ai_used"] = True
                item["ai_calls"] = max(1, int(item.get("ai_calls") or 0))
            mtxt = "AI局部去标" if l_method == "ai_logo_clean" else "无痕去标·0元"
            item["summary"] = f"已去除左上角品牌Logo（{mtxt}）"
        else:
            cleaned_im.close()
            shutil.copy2(orig_path, out_path)
            item["logo_detected"] = False
            item["logo_removed"] = False
            item["summary"] = "未在左上角检测到品牌Logo，保持原图不变"
    else:
        settings = db.get_settings()
        use_ai = (action == "ai_fix")
        _process_one_item(job_dir, item, mode="auto_fix", use_ai=use_ai, settings=settings, remove_logo=batch_remove_logo)

    with lk:
        job_dir, doc = _load_job(jid)
        doc["items"][target_idx] = item
        _rebuild_zip(job_dir, doc)
        _recompute_stats(doc)
        _save_job(job_dir, doc)
        return _public_job(doc)


def _public_job(doc: dict):
    out = dict(doc)
    items = []
    for x in doc.get("items") or []:
        c = dict(x)
        c.pop("orig_path", None)
        c.pop("out_path", None)
        items.append(c)
    out["items"] = items
    return out


def get_job(jid: str):
    _job_dir, doc = _load_job(jid)
    return _public_job(doc)


def get_download_file(jid: str, item_id: str, which: str = "out"):
    _job_dir, doc = _load_job(jid)
    item = next((x for x in (doc.get("items") or []) if x.get("id") == item_id), None)
    if not item:
        raise LookupError("未找到该图片")
    path_str = item.get("orig_path") if which == "orig" else (item.get("out_path") or item.get("orig_path"))
    p = Path(path_str or "")
    if not p.is_file():
        raise LookupError("图片文件不存在")
    download_name = item.get("orig_name") or p.name
    return p, download_name


def list_jobs(limit=20):
    root = _root_dir()
    rows = []
    for d in root.iterdir():
        if not d.is_dir():
            continue
        jf = d / "job.json"
        if not jf.is_file():
            continue
        try:
            doc = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        rows.append(dict(
            id=doc.get("id") or d.name,
            title=doc.get("title") or d.name,
            kind=doc.get("kind") or "main",
            mode=doc.get("mode") or "auto_fix",
            use_ai=bool(doc.get("use_ai", True)),
            status=doc.get("status") or "complete",
            stage=doc.get("stage") or "",
            stats=doc.get("stats") or {},
            created_at=doc.get("created_at") or "",
            updated_at=doc.get("updated_at") or "",
            zip_url=doc.get("zip_url") or "",
        ))
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows[:limit]


def delete_job(jid: str):
    jid = _safe_id(jid)
    lk = _job_lock(jid)
    with lk:
        job_dir = _root_dir() / jid
        if not job_dir.is_dir():
            raise LookupError("查图任务不存在或已被删除")
        jf = job_dir / "job.json"
        if jf.is_file():
            try:
                doc = json.loads(jf.read_text(encoding="utf-8"))
                if doc.get("status") in ("queued", "running"):
                    raise ValueError("该任务正在检查中，请完成后再删除")
            except ValueError:
                raise
            except Exception:
                pass
        shutil.rmtree(job_dir, ignore_errors=True)
    return True


def rules_summary():
    """查图页仅展示当前启用的规则及例词。"""
    state = compliance.rules_view()
    groups = {}
    examples = {"block": [], "warn": []}
    for row in state["builtin"]:
        if not row["enabled"]:
            continue
        label, level = row["label"], row["level"]
        group = groups.setdefault(label, dict(label=label, level=level, count=0))
        group["count"] += 1
        examples[level].append("/".join(row["example"].split("、")[:3]))
    words = [row["word"] for row in state["custom"] if row["enabled"] and not row.get("review_only")]
    reminders = [row["word"] for row in state["custom"] if row["enabled"] and row.get("review_only")]
    if words:
        groups["自定义违禁词"] = dict(label="自定义违禁词", level="block", count=len(words))
    if reminders:
        groups["仅提醒"] = dict(label="仅提醒", level="review", count=len(reminders))
    return dict(total_rules=state["total_rules"], groups=list(groups.values()),
                custom_count=state["custom_count"], custom_examples=words[:20],
                review_count=len(reminders), review_examples=reminders[:20], examples=examples)
