# -*- coding: utf-8 -*-
"""服务器存储空间监测、容量估算、预警与自动清理旧成品图引擎。

策略优先级（由最安全到删除最早旧成品图，达到安全水位立即停止）：
1. 零损失瘦身：清理各设计任务过期重复导出目录（仅留最新 1 份）、孤儿设计目录、过期缩略图缓存；
2. 历史草稿清理：清理已完成且超过 24 小时任务的未采用旧版本文件（保留每个格子当前成品版本）；
3. 删旧成品腾空间：按时间从最早做好的设计任务起逐套删除磁盘成品与记录，始终保护进行中任务及最近 N 套最新成品；
4. 兜底清理：若仍不足，清理已被用户移除且不再被任何留存任务引用的旧上传素材。
"""
import json
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db

try:
    import fcntl
except ImportError:
    fcntl = None

LOG_FILE = db.DATA_DIR / "storage_cleanup_log.json"
LOCK_FILE = db.DATA_DIR / "storage-clean.lock"

# 兜底平均体积（基于真实线上样本：5主图≈16MB，5主图+17详情≈78MB，单张上传原图≈0.72MB，单张成品含过程≈3.2MB）
DEFAULT_MAIN5_BYTES = 18 * 1024 * 1024
DEFAULT_FULL_BYTES = 80 * 1024 * 1024
DEFAULT_UPLOAD_IMG_BYTES = 750 * 1024
DEFAULT_DESIGN_IMG_BYTES = 3200 * 1024


def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _to_bool(val, default=True):
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() not in ("0", "false", "no", "off")


def _to_float(val, default, lo, hi):
    try:
        v = float(val)
    except (TypeError, ValueError):
        v = float(default)
    return max(lo, min(hi, v))


def _to_int(val, default, lo, hi):
    try:
        v = int(float(val))
    except (TypeError, ValueError):
        v = int(default)
    return max(lo, min(hi, v))


def get_policy(settings=None):
    s = settings if settings is not None else db.get_settings()
    warn_pct = _to_float(s.get("storage_warn_pct"), 80, 50, 95)
    target_pct = _to_float(s.get("storage_target_pct"), min(70, warn_pct - 5), 30, warn_pct - 2)
    reserve_gb = _to_float(s.get("storage_reserve_gb"), 6.0, 1.0, 100.0)
    keep_latest = _to_int(s.get("storage_keep_latest_runs"), 3, 1, 100)
    auto_clean = _to_bool(s.get("storage_auto_clean"), True)
    return dict(
        auto_clean=auto_clean,
        warn_pct=round(warn_pct, 1),
        target_pct=round(target_pct, 1),
        reserve_gb=round(reserve_gb, 1),
        keep_latest_runs=keep_latest,
    )


def _dir_size_and_count(path: Path):
    total = 0
    files = 0
    if not path.exists():
        return 0, 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            fp = os.path.join(root, name)
            try:
                total += os.path.getsize(fp)
                files += 1
            except OSError:
                pass
    return total, files


def _read_logs():
    try:
        if LOG_FILE.is_file():
            data = json.loads(LOG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[:30]
    except Exception:
        pass
    return []


def _append_log(entry):
    logs = _read_logs()
    logs.insert(0, entry)
    logs = logs[:30]
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOG_FILE.write_text(json.dumps(logs, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _db_conn():
    c = sqlite3.connect(db.DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def _active_run_ids(c):
    active = set()
    try:
        for row in c.execute("SELECT DISTINCT run_id FROM design_jobs WHERE status IN ('queued','running')"):
            active.add(row[0])
        for row in c.execute("SELECT id FROM design_runs WHERE status NOT IN ('complete','partial','failed','unknown','review','cancelled')"):
            active.add(row[0])
    except sqlite3.OperationalError:
        pass
    return active


def _active_export_folder_name(run_doc):
    exports = run_doc.get("exports") or {}
    for key in ("zip_url", "full_url"):
        url = str(exports.get(key) or "")
        if "/exports/" in url:
            tail = url.split("/exports/", 1)[1]
            part = tail.split("/", 1)[0].strip()
            if part:
                return part
    for f in exports.get("files") or []:
        url = str(f.get("url") or "")
        if "/exports/" in url:
            tail = url.split("/exports/", 1)[1]
            part = tail.split("/", 1)[0].strip()
            if part:
                return part
    return ""


def _scan_design_runs():
    design_root = db.OUT_DIR / "design"
    runs_info = []
    reclaimable_exports = 0
    orphan_bytes = 0
    orphan_dirs = []
    db_ids = set()

    with _db_conn() as c:
        active_ids = _active_run_ids(c)
        try:
            rows = c.execute(
                "SELECT id, product_id, status, stage, document, created_at, updated_at "
                "FROM design_runs ORDER BY created_at DESC"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []

        for r in rows:
            rid = r["id"]
            db_ids.add(rid)
            try:
                doc = json.loads(r["document"] or "{}")
            except Exception:
                doc = {}
            rdir = design_root / rid
            size_b, file_cnt = _dir_size_and_count(rdir)
            # 统计该任务冗余旧导出目录体积
            exp_root = rdir / "exports"
            active_exp = _active_export_folder_name(doc)
            stale_exp_b = 0
            if exp_root.is_dir():
                subdirs = [d for d in exp_root.iterdir() if d.is_dir()]
                if not active_exp and subdirs:
                    subdirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
                    active_exp = subdirs[0].name
                for d in subdirs:
                    if d.name != active_exp:
                        sb, _ = _dir_size_and_count(d)
                        stale_exp_b += sb
            reclaimable_exports += stale_exp_b

            # 拿个标题方便前端辨认
            title = ""
            plan = doc.get("plan") or {}
            items = plan.get("items") or []
            if items and isinstance(items[0], dict):
                title = str(items[0].get("title") or "").strip()
            if not title:
                title = str((doc.get("product_snapshot") or {}).get("name") or "").strip()
            if not title:
                mode = doc.get("mode") or "full"
                title = {"full": "完整套图", "main": "五张主图", "detail": "详情页合规处理"}.get(mode, "设计任务")

            prog = doc.get("progress") or {}
            runs_info.append(dict(
                id=rid,
                short_id=rid[:8],
                title=title,
                mode=doc.get("mode") or "full",
                status=r["status"],
                active=rid in active_ids,
                items_total=int(prog.get("total") or 0),
                items_done=int(prog.get("done") or 0),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
                size_bytes=size_b,
                stale_exports_bytes=stale_exp_b,
                files=file_cnt,
            ))

    if design_root.is_dir():
        for d in design_root.iterdir():
            if d.is_dir() and d.name not in db_ids:
                ob, _ = _dir_size_and_count(d)
                orphan_bytes += ob
                orphan_dirs.append(d.name)

    return runs_info, reclaimable_exports, orphan_bytes, orphan_dirs


def get_status(settings=None):
    policy = get_policy(settings)
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    du = shutil.disk_usage(db.DATA_DIR)
    total_b = int(du.total)
    used_b = int(du.used)
    free_b = int(du.free)
    used_pct = round(used_b / total_b * 100.0, 1) if total_b else 0.0

    runs_info, stale_exports_b, orphan_b, orphan_dirs = _scan_design_runs()
    design_runs_b = sum(r["size_bytes"] for r in runs_info) + orphan_b
    uploads_b, uploads_cnt = _dir_size_and_count(db.UPLOAD_DIR)
    exports_b, _ = _dir_size_and_count(db.OUT_DIR / "exports")
    imgcheck_b, _ = _dir_size_and_count(db.OUT_DIR / "compliance_check")
    thumb_b, _ = _dir_size_and_count(db.DATA_DIR / "cache" / "thumb")
    db_b = db.DB_PATH.stat().st_size if db.DB_PATH.is_file() else 0

    # 用真实数据计算平均单套体积（过滤掉过期多份重复导出，按单份规范体积估算）
    main_samples = [
        max(1, r["size_bytes"] - r["stale_exports_bytes"])
        for r in runs_info
        if r["mode"] == "main" and r["status"] == "complete" and r["size_bytes"] > 1024 * 1024
    ]
    full_samples = [
        max(1, r["size_bytes"] - r["stale_exports_bytes"])
        for r in runs_info
        if r["mode"] == "full" and r["status"] == "complete" and r["size_bytes"] > 5 * 1024 * 1024
    ]
    avg_main5 = int(sum(main_samples) / len(main_samples)) if main_samples else DEFAULT_MAIN5_BYTES
    avg_full = int(sum(full_samples) / len(full_samples)) if full_samples else DEFAULT_FULL_BYTES
    avg_upload = int(uploads_b / uploads_cnt) if uploads_cnt >= 5 and uploads_b > 0 else DEFAULT_UPLOAD_IMG_BYTES
    avg_main5 = max(8 * 1024 * 1024, min(60 * 1024 * 1024, avg_main5))
    avg_full = max(35 * 1024 * 1024, min(200 * 1024 * 1024, avg_full))
    avg_upload = max(200 * 1024, min(5 * 1024 * 1024, avg_upload))

    reserve_b = int(policy["reserve_gb"] * (1024 ** 3))
    warn_free_floor = max(reserve_b, int(total_b * (100.0 - policy["warn_pct"]) / 100.0))
    safe_headroom_b = max(0, free_b - warn_free_floor)

    need_cleanup = (used_pct >= policy["warn_pct"]) or (free_b <= reserve_b)
    if used_pct >= max(90.0, policy["warn_pct"] + 8.0) or free_b <= 2 * (1024 ** 3):
        level = "critical"
    elif need_cleanup:
        level = "warning"
    else:
        level = "ok"

    reasons = []
    if used_pct >= policy["warn_pct"]:
        reasons.append(f"磁盘已用 {used_pct:.1f}%（超过 {policy['warn_pct']:.0f}% 预警线）")
    if free_b <= reserve_b:
        reasons.append(f"剩余空间 {free_b / (1024 ** 3):.2f} GB（低于 {policy['reserve_gb']:.1f} GB 预留线）")
    alert_reason = "；".join(reasons)

    return dict(
        checked_at=_now_str(),
        level=level,
        need_cleanup=need_cleanup,
        alert_reason=alert_reason,
        disk=dict(
            total_bytes=total_b,
            used_bytes=used_b,
            free_bytes=free_b,
            used_pct=used_pct,
            safe_headroom_bytes=safe_headroom_b,
        ),
        breakdown=dict(
            design_runs_bytes=design_runs_b + imgcheck_b,
            design_runs_count=len(runs_info),
            imgcheck_bytes=imgcheck_b,
            reclaimable_cache_bytes=stale_exports_b + orphan_b + thumb_b,
            stale_exports_bytes=stale_exports_b,
            orphan_bytes=orphan_b,
            thumb_cache_bytes=thumb_b,
            uploads_bytes=uploads_b,
            uploads_count=uploads_cnt,
            exports_bytes=exports_b,
            db_bytes=db_b,
        ),
        capacity=dict(
            avg_main5_bytes=avg_main5,
            avg_full_bytes=avg_full,
            avg_upload_img_bytes=avg_upload,
            avg_design_img_bytes=DEFAULT_DESIGN_IMG_BYTES,
            safe_full_sets=int(safe_headroom_b // avg_full),
            safe_main5_sets=int(safe_headroom_b // avg_main5),
            safe_upload_imgs=int(safe_headroom_b // avg_upload),
            safe_design_imgs=int(safe_headroom_b // DEFAULT_DESIGN_IMG_BYTES),
            max_full_sets=int(free_b // avg_full),
            max_main5_sets=int(free_b // avg_main5),
        ),
        policy=policy,
        runs=runs_info,
        recent_logs=_read_logs()[:10],
    )


def _delete_run(c, rid):
    rdir = db.OUT_DIR / "design" / rid
    freed, _ = _dir_size_and_count(rdir)
    if rdir.exists():
        shutil.rmtree(rdir, ignore_errors=True)
    for tbl in ("design_versions", "design_items", "design_calls", "design_provider_calls", "design_jobs", "design_requests"):
        try:
            c.execute(f"DELETE FROM {tbl} WHERE run_id=?", (rid,))
        except sqlite3.OperationalError:
            pass
    c.execute("DELETE FROM design_runs WHERE id=?", (rid,))
    return freed


def _clean_stale_exports_and_caches(runs_info, orphan_dirs):
    freed = 0
    actions = []
    design_root = db.OUT_DIR / "design"

    # 1) 清理各任务冗余旧导出目录（每个任务始终保留最新 1 份成品导出）
    stale_cnt = 0
    with _db_conn() as c:
        for r in runs_info:
            if r["active"] or r["stale_exports_bytes"] <= 0:
                continue
            row = c.execute("SELECT document FROM design_runs WHERE id=?", (r["id"],)).fetchone()
            doc = json.loads(row[0] or "{}") if row else {}
            exp_root = design_root / r["id"] / "exports"
            if not exp_root.is_dir():
                continue
            subdirs = [d for d in exp_root.iterdir() if d.is_dir()]
            active_exp = _active_export_folder_name(doc)
            if not active_exp and subdirs:
                subdirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
                active_exp = subdirs[0].name
            for d in subdirs:
                if d.name != active_exp:
                    sb, _ = _dir_size_and_count(d)
                    shutil.rmtree(d, ignore_errors=True)
                    freed += sb
                    stale_cnt += 1
    if stale_cnt:
        actions.append(f"清理 {stale_cnt} 个过期重复导出包")

    # 2) 清理孤儿设计目录
    for name in orphan_dirs:
        od = design_root / name
        if od.is_dir():
            ob, _ = _dir_size_and_count(od)
            shutil.rmtree(od, ignore_errors=True)
            freed += ob
    if orphan_dirs:
        actions.append(f"清理 {len(orphan_dirs)} 个孤儿设计目录")

    # 3) 清理缩略图缓存
    thumb_dir = db.DATA_DIR / "cache" / "thumb"
    if thumb_dir.is_dir():
        tb, _ = _dir_size_and_count(thumb_dir)
        if tb > 0:
            for f in thumb_dir.iterdir():
                try:
                    if f.is_file():
                        f.unlink()
                except OSError:
                    pass
            freed += tb
            actions.append("清理缩略图缓存")

    # 4) 清理超过最新 5 批的过期图片违禁词检查批次（保护运行中及最新 5 批）
    ic_root = db.OUT_DIR / "compliance_check"
    if ic_root.is_dir():
        ic_dirs = [d for d in ic_root.iterdir() if d.is_dir()]
        ic_dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        ic_del = 0
        for old_d in ic_dirs[5:]:
            jf = old_d / "job.json"
            try:
                if jf.is_file() and json.loads(jf.read_text(encoding="utf-8")).get("status") in ("queued", "running"):
                    continue
            except Exception:
                pass
            sb, _ = _dir_size_and_count(old_d)
            shutil.rmtree(old_d, ignore_errors=True)
            freed += sb
            ic_del += 1
        if ic_del:
            actions.append(f"清理 {ic_del} 批过期违禁词查图记录")

    return freed, actions


def _clean_old_versions(runs_info):
    """清理超过 24 小时历史任务中未被采用的旧版本文件目录（保留每个格子当前成品）。"""
    freed = 0
    removed_vers = 0
    cutoff = time.time() - 86400
    design_root = db.OUT_DIR / "design"

    with _db_conn() as c:
        for r in runs_info:
            if r["active"]:
                continue
            rdir = design_root / r["id"]
            if not rdir.is_dir():
                continue
            try:
                if rdir.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            item_rows = c.execute("SELECT slot, document FROM design_items WHERE run_id=?", (r["id"],)).fetchall()
            for ir in item_rows:
                idoc = json.loads(ir["document"] or "{}")
                cur_vid = idoc.get("current_version_id")
                if not cur_vid:
                    continue
                slot_dir = rdir / ir["slot"]
                if not slot_dir.is_dir():
                    continue
                for vd in slot_dir.iterdir():
                    if vd.is_dir() and vd.name != cur_vid:
                        vb, _ = _dir_size_and_count(vd)
                        shutil.rmtree(vd, ignore_errors=True)
                        freed += vb
                        removed_vers += 1
                        c.execute("DELETE FROM design_versions WHERE id=? AND run_id=?", (vd.name, r["id"]))
        c.commit()
    return freed, removed_vers


def _clean_deleted_uploads():
    """清理已被用户移除且不再被任何留存设计任务引用的上传原图。"""
    freed = 0
    removed = 0
    with _db_conn() as c:
        referenced_paths = set()
        try:
            for row in c.execute("SELECT path FROM assets WHERE deleted_at IS NULL"):
                referenced_paths.add(row[0])
        except sqlite3.OperationalError:
            pass
        try:
            for row in c.execute("SELECT path FROM design_assets WHERE deleted_at IS NULL"):
                referenced_paths.add(row[0])
        except sqlite3.OperationalError:
            pass
        try:
            for row in c.execute("SELECT document FROM design_runs"):
                doc = json.loads(row[0] or "{}")
                for a in (doc.get("asset_snapshot") or []):
                    if a.get("path"):
                        referenced_paths.add(a["path"])
        except sqlite3.OperationalError:
            pass

        try:
            del_rows = c.execute("SELECT id, path FROM design_assets WHERE deleted_at IS NOT NULL").fetchall()
            for dr in del_rows:
                rel = dr["path"]
                if rel and rel not in referenced_paths:
                    fp = db.DATA_DIR / rel
                    if fp.is_file():
                        try:
                            freed += fp.stat().st_size
                            fp.unlink()
                            removed += 1
                        except OSError:
                            pass
                    c.execute("DELETE FROM design_assets WHERE id=?", (dr["id"],))
            c.commit()
        except sqlite3.OperationalError:
            pass
    return freed, removed


def cleanup(mode="auto", settings=None, trigger="manual", force=False, keep_latest=None, run_ids=None):
    """执行存储清理（带文件锁，确保不与后台生图/其他请求冲突）。"""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(LOCK_FILE, "a+")
    try:
        if fcntl:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)

        before = get_status(settings)
        policy = before["policy"]
        keep_n = policy["keep_latest_runs"] if keep_latest is None else _to_int(keep_latest, policy["keep_latest_runs"], 1, 100)

        if mode == "auto" and not force:
            if not policy["auto_clean"] or not before["need_cleanup"]:
                return dict(
                    triggered=False,
                    mode=mode,
                    trigger=trigger,
                    freed_bytes=0,
                    deleted_runs=[],
                    actions=[],
                    message="当前存储空间充足，无需清理",
                    status=before,
                )

        total_b = before["disk"]["total_bytes"]
        target_free_b = max(
            int(total_b * (100.0 - policy["target_pct"]) / 100.0),
            int((policy["reserve_gb"] + 2.0) * (1024 ** 3)),
        )

        freed_total = 0
        actions = []
        deleted_runs = []

        runs_info, _se, _ob, orphan_dirs = _scan_design_runs()

        if mode == "runs":
            wanted = [str(x).strip() for x in (run_ids or []) if str(x).strip()]
            with _db_conn() as c:
                active_ids = _active_run_ids(c)
                by_id = {r["id"]: r for r in runs_info}
                for rid in wanted:
                    if rid in active_ids:
                        continue
                    if rid in by_id:
                        fb = _delete_run(c, rid)
                        freed_total += fb
                        deleted_runs.append(dict(id=rid, short_id=rid[:8], title=by_id[rid]["title"], size_bytes=fb))
                c.commit()
            if deleted_runs:
                actions.append(f"删除指定 {len(deleted_runs)} 套旧设计图")

        elif mode == "cache_only":
            fb, acts = _clean_stale_exports_and_caches(runs_info, orphan_dirs)
            freed_total += fb
            actions.extend(acts)
            fb2, rv2 = _clean_old_versions(runs_info)
            freed_total += fb2
            if rv2:
                actions.append(f"清理 {rv2} 个历史废弃草稿版本")

        elif mode in ("auto", "oldest"):
            # 第 1 步：先做零损失清理（重复旧导出 + 孤儿目录 + 缩略图缓存）
            fb, acts = _clean_stale_exports_and_caches(runs_info, orphan_dirs)
            freed_total += fb
            actions.extend(acts)

            def _enough():
                if mode == "oldest":
                    return False  # oldest 手动指令明确要求瘦身到只留最新 keep_n 套
                du_now = shutil.disk_usage(db.DATA_DIR)
                return int(du_now.free) >= target_free_b

            # 第 2 步：若仍不够，清理超过 24 小时旧任务里未采纳的历史草稿版本
            if not _enough():
                fb2, rv2 = _clean_old_versions(runs_info)
                freed_total += fb2
                if rv2:
                    actions.append(f"清理 {rv2} 个历史废弃草稿版本")

            # 第 3 步：若仍不够（或用户主动点清理旧图），按时间从最早做好的任务开始逐套删除，保留最近 keep_n 套
            if not _enough():
                candidates = [r for r in runs_info if not r["active"]]
                # runs_info 已按 created_at DESC 排序，保护最前面 keep_n 套最新任务
                removable = list(reversed(candidates[keep_n:]))
                if removable:
                    with _db_conn() as c:
                        active_ids = _active_run_ids(c)
                        for r in removable:
                            if r["id"] in active_ids:
                                continue
                            fb3 = _delete_run(c, r["id"])
                            freed_total += fb3
                            deleted_runs.append(dict(id=r["id"], short_id=r["short_id"], title=r["title"], size_bytes=fb3))
                            c.commit()
                            if mode != "oldest" and _enough():
                                break
                    if deleted_runs:
                        actions.append(f"删除最早的 {len(deleted_runs)} 套历史成品图（保留最近 {keep_n} 套）")

            # 第 4 步：若仍不够，兜底清理已被用户移除的旧上传素材
            if mode == "auto" and not _enough():
                fb4, ru4 = _clean_deleted_uploads()
                freed_total += fb4
                if ru4:
                    actions.append(f"清理 {ru4} 张已移除的无用上传原图")

        after = get_status(settings)
        freed_mb = round(freed_total / (1024 * 1024), 2)
        if freed_total > 0 or deleted_runs:
            _append_log(dict(
                time=_now_str(),
                trigger=trigger,
                mode=mode,
                freed_bytes=freed_total,
                freed_mb=freed_mb,
                before_used_pct=before["disk"]["used_pct"],
                after_used_pct=after["disk"]["used_pct"],
                before_free_gb=round(before["disk"]["free_bytes"] / (1024 ** 3), 2),
                after_free_gb=round(after["disk"]["free_bytes"] / (1024 ** 3), 2),
                deleted_runs=[r["short_id"] + "(" + r["title"] + ")" for r in deleted_runs],
                actions=actions,
            ))
            after["recent_logs"] = _read_logs()[:10]

        msg = (
            f"已释放 {freed_mb:.1f} MB（" + "；".join(actions) + "）"
            if (freed_total > 0 or deleted_runs)
            else "没有需要清理的多余旧文件（已保留最近成品图）"
        )
        return dict(
            triggered=True,
            mode=mode,
            trigger=trigger,
            freed_bytes=freed_total,
            freed_mb=freed_mb,
            deleted_runs=deleted_runs,
            actions=actions,
            message=msg,
            status=after,
        )
    finally:
        try:
            if fcntl:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
        except Exception:
            pass
        lock_fh.close()


def auto_check_and_clean(trigger="scheduled"):
    """后台定时/任务前后调用的安全入口：永不抛异常中断主业务。"""
    try:
        res = cleanup(mode="auto", trigger=trigger, force=False)
        if res.get("triggered"):
            print(f"[storage_guard] ({trigger}) {res.get('message')}", flush=True)
        return res
    except Exception as e:
        print(f"[storage_guard] ({trigger}) error: {e}", flush=True)
        return None
