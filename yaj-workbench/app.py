# -*- coding: utf-8 -*-
"""宜爱家 · 唯品会家纺工作台（本地服务）

启动：双击「启动工作台.bat」，或 python app.py
默认地址 http://127.0.0.1:7799
"""
import json
import io
import os
import time
import traceback
import zipfile
from pathlib import Path
from urllib.parse import quote

from flask import Flask, jsonify, request, send_from_directory, send_file

import requests

from engine import categories as cats
from engine import compliance, db, exporter, word_rules
from engine import ai_copy, ai_image, design_models, image_compliance, pricing_export, storage_guard
from engine import source as src, source_import
from engine.coding import build_skus, pinyin_initials, supplier_code
from engine.pricing import compute

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
UPLOAD = DATA / "uploads"
OUT = DATA / "out"
PUBLIC_IMAGE_EXTENSIONS = {'.jpg','.jpeg','.png','.webp','.gif','.bmp','.tif','.tiff','.jfif','.avif'}
PUBLIC_ARTIFACT_EXTENSIONS = PUBLIC_IMAGE_EXTENSIONS | {'.zip','.xlsx','.xls','.pdf'}

app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="/static")
# 供应商实拍图一张 3-8MB，一批十几张很容易超 64MB，放到 512MB 免得批量上传被拦
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024

from engine.design_engine import register as register_design_engine
register_design_engine(app, DATA, OUT)
from engine.source_links import register as register_source_links
register_source_links(app)


@app.errorhandler(413)
def too_large(_e):
    """文件太大时返回 JSON，前端才能弹出人话提示，而不是空白 413。"""
    return fail("这批图太大（超过 512MB），分两三批传，或先在本地压一下", 413)


# 唯品会「家纺布艺」三级类目（后台下拉 + 模板类目表 ID），仍可手动输入非家纺类目
CATEGORIES = cats.NAMES
CATEGORY_PATHS = cats.PATHS


def ok(**kw):
    return jsonify(dict(ok=True, **kw))


def fail(msg, code=400):
    return jsonify(ok=False, error=str(msg)), code


# ---------------------------------------------------------------- 静态与媒体
@app.route("/")
def index():
    resp = send_from_directory(str(BASE / "static"), "index.html")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/media/<path:rel>")
def media(rel):
    # Only publish media/export artifacts, never the SQLite credential store,
    # WAL files or worker state which share the same data directory.
    if Path(rel).suffix.lower() not in PUBLIC_ARTIFACT_EXTENSIONS:
        return fail('文件不存在',404)
    return send_from_directory(str(DATA), rel)


@app.route("/thumb/<path:rel>")
def thumb_media(rel):
    """缩略图：素材原图动辄 3-5MB，列表里直接加载原图在服务器上会很慢。
    按需生成 320px 小图并缓存到 data/cache/thumb。"""
    if Path(rel).suffix.lower() not in PUBLIC_IMAGE_EXTENSIONS:
        return fail('图片不存在',404)
    src = (DATA / rel)
    try:
        src.resolve().relative_to(DATA.resolve())
    except Exception:
        return fail("非法路径", 403)
    if not src.is_file():
        return fail("图片不存在", 404)
    cache_dir = DATA / "cache" / "thumb"
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = f"{abs(hash((str(src), int(src.stat().st_mtime)))):x}.jpg"
    out = cache_dir / key
    if not out.exists():
        from PIL import Image
        im = Image.open(str(src))
        im = im.convert("RGB")
        im.thumbnail((320, 320), Image.LANCZOS)
        im.save(str(out), "JPEG", quality=82)
    return send_from_directory(str(cache_dir), key)


# ---------------------------------------------------------------- 基础数据
@app.route("/api/bootstrap")
def bootstrap():
    s = db.get_settings()
    tpl = exporter.find_template(s)
    products = db.list_products()
    skus = sum(p.get("sku_count") or 0 for p in products)
    return ok(settings=db.public_settings(s), suppliers=db.list_suppliers(), products=products,
              categories=CATEGORIES, category_paths=CATEGORY_PATHS,
              category_aliases=cats.ALIASES,
              stats=dict(products=len(products), skus=skus,
                         suppliers=len(db.list_suppliers()),
                         assets=sum(p.get("asset_count") or 0 for p in products)),
              template=str(tpl) if tpl else "",
              template_dir=str(exporter.TEMPLATE_DIR))


@app.route("/api/settings", methods=["POST"])
def api_settings():
    data = request.get_json(force=True) or {}
    # Empty masked credential fields preserve already configured server secrets.
    for key in list(data):
        if key.endswith('_key') and not data[key]:
            data.pop(key)
    if "default_category" in data:
        data["default_category"] = cats.normalize(data["default_category"])
    return ok(settings=db.public_settings(db.save_settings(data)))


@app.route("/api/suppliers", methods=["GET", "POST"])
def api_add_supplier():
    if request.method == "GET":
        return ok(suppliers=db.list_suppliers())
    d = request.get_json(force=True) or {}
    name = (d.get("name") or "").strip()
    if not name:
        return fail("供货商名称不能为空")
    code = (d.get("code") or "").strip() or supplier_code(name)
    try:
        sid = db.add_supplier(name, code, d.get("contact", ""), d.get("note", ""))
    except Exception as e:
        return fail(f"添加失败（可能重名）：{e}")
    return ok(supplier=db.get_supplier(sid), suppliers=db.list_suppliers())


@app.route("/api/suppliers/<int:sid>", methods=["DELETE"])
def api_delete_supplier(sid):
    try:
        deleted = db.delete_supplier(sid)
    except LookupError as e:
        return fail(str(e), 404)
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        return fail(f"删除失败：{e}", 500)
    return ok(deleted=deleted, suppliers=db.list_suppliers())


@app.route("/api/source/collector/download")
def api_source_collector_download():
    """Package the browser collector shipped with this application version."""
    files = ("manifest.json", "background.js", "capture.js", "content.js",
             "popup.html", "popup.js", "popup.css", "README.md")
    folder = BASE / "browser_collector"
    if not all((folder / name).is_file() for name in files):
        return fail("浏览器采集组件暂时不可下载，请稍后重试。", 503)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for name in files:
            bundle.write(folder / name, "yaj-source-collector/" + name)
    archive.seek(0)
    return send_file(archive, mimetype="application/zip", as_attachment=True,
                     download_name="yaj-source-collector.zip", max_age=0)


@app.route("/api/source/fetch", methods=["GET", "POST"])
def api_source_fetch():
    """Read a supplier product or import a user-saved Find Home Textiles page."""
    fields = request.args if request.method == "GET" else request.form
    link = (fields.get("url") or "").strip()
    if not link:
        return fail("请先粘贴商品链接")
    only_stock = (fields.get("all") or "") not in ("1", "true", "yes")
    try:
        saved_page = None
        if request.method == "POST":
            page = request.files.get("page")
            if page is None or Path(page.filename or "").suffix.lower() not in (".html", ".htm"):
                return fail("请选择保存的商品网页（HTML 文件）")
            content = page.stream.read(source_import.MAX_PAGE_BYTES + 1)
            if not content or len(content) > source_import.MAX_PAGE_BYTES:
                return fail("网页文件不能为空或超过 5 MB")
            saved_page = content.decode("utf-8-sig", errors="replace")
        info = source_import.fetch(link, only_stock=only_stock, saved_page=saved_page)
    except source_import.SourceUnavailable as error:
        return fail(error, 502)
    except ValueError as error:
        return fail(error)
    except Exception:
        app.logger.exception('Supplier product import failed')
        return fail("暂时无法读取商品信息，请打开原页确认链接后再试。", 502)

    # 匹配库里已有的供货商（先按店铺全名，再按去后缀的简称）
    name = src.supplier_name_from_store(info.get("store_name")) or ""
    code = supplier_code(name) if name else ""
    hit = None
    for sp in db.list_suppliers() if name else []:
        if sp["name"] in (info.get("store_name"), name) or sp["code"] == code:
            hit = sp
            break
    info["supplier"] = {
        "name": name,
        "code": code,
        "existing_id": hit["id"] if hit else None,
        "existing_name": hit["name"] if hit else None,
    }
    return ok(source=info)


@app.route("/api/preview-code")
def api_preview_code():
    sid = request.args.get("supplier_id", type=int)
    if not sid:
        return fail("缺少供货商")
    from engine.coding import preview
    return ok(**preview(sid))


# ---------------------------------------------------------------- 商品
@app.route("/api/products")
def api_products():
    return ok(products=db.list_products())


@app.route("/api/products/<int:pid>")
def api_product(pid):
    p = db.get_product(pid)
    if not p:
        return fail("商品不存在", 404)
    return ok(product=p)


def _payload_to_product(payload, pid=None):
    """新建 / 更新共用的落库逻辑：算编码、算价、写明细。"""
    settings = db.get_settings()
    sid = int(payload.get("supplier_id") or 0)
    sup = db.get_supplier(sid)
    if not sup:
        return None, "请选择供货商", []

    # 文案合规：极限词 / 功能宣称词（A类、抑菌、除螨…）落库前先净化
    reviews = []
    payload, chits = compliance.sanitize_product(payload, reviews)
    warnings = []
    if chits:
        warnings.append(compliance.summary(chits))
    if reviews:
        warnings.append(compliance.review_summary(reviews))
    if not (payload.get("name") or "").strip():
        return None, "商品名称去掉违规表述后是空的，请换个合规说法（比如「羽丝绒枕头一对装」）", warnings

    raw_skus = [s for s in (payload.get("skus") or []) if (s.get("color_name") or s.get("spec"))]
    if not raw_skus:
        return None, "至少需要一行明细（花色/规格）", warnings

    old = db.get_product(pid) if pid else None
    if old:
        style_no = old["style_no"]
        seq_no = old["seq_no"]
        base = {f"{s['color_name']}|{s['spec']}": s["barcode"] for s in old["skus"]}
        keep = {s["item_no"]: s["color_name"] for s in old["skus"]}
    else:
        seq_no = db.next_style_seq(sid)
        style_no = f"{settings['brand_prefix']}-{sup['code']}-{seq_no}"
        base, keep = {}, {}

    # 类目统一成唯品会后台写法（四件套→床上套件、床褥→床垫/床褥…）
    payload["category"] = cats.normalize(payload.get("category"))

    for r in raw_skus:
        r["category"] = payload.get("category")
    skus = build_skus(style_no, raw_skus, settings, existing=keep)
    # 更新时尽量沿用原条码，避免重复上架
    for s in skus:
        k = f"{s['color_name']}|{s['spec']}"
        if k in base:
            s["barcode"] = base[k]

    fields = dict(payload)
    fields.update(style_no=style_no, seq_no=seq_no, supplier_id=sid)
    for k in ("tags", "points", "spec_table", "size_table"):
        if k not in fields:
            fields[k] = []
    if not fields.get("wash"):
        fields["wash"] = settings.get("default_wash", "")

    if old:
        db.update_product(pid, fields, skus)
        return db.get_product(pid), None, warnings
    new_id = db.create_product(fields, skus)
    return db.get_product(new_id), None, warnings


@app.route("/api/products", methods=["POST"])
def api_create_product():
    payload = request.get_json(force=True) or {}
    p, err, warnings = _payload_to_product(payload)
    if err:
        return fail(err)
    return ok(product=p, warnings=warnings)


@app.route("/api/products/<int:pid>", methods=["PUT"])
def api_update_product(pid):
    payload = request.get_json(force=True) or {}
    p, err, warnings = _payload_to_product(payload, pid)
    if err:
        return fail(err)
    return ok(product=p, warnings=warnings)


@app.route("/api/products/<int:pid>", methods=["DELETE"])
def api_delete_product(pid):
    db.delete_product(pid)
    return ok()


# ---------------------------------------------------------------- 素材
@app.route("/api/products/<int:pid>/assets", methods=["POST"])
def api_upload(pid):
    kind = request.form.get("kind", "main")
    files = request.files.getlist("files")
    if not files:
        return fail("没有收到文件")
    if not db.get_product(pid):
        return fail("先在上面选一个商品，再传图", 404)
    folder = UPLOAD / str(pid)
    folder.mkdir(parents=True, exist_ok=True)
    saved, ids = [], []
    for f in files:
        ext = Path(f.filename or "x.jpg").suffix.lower() or ".jpg"
        name = f"{kind}_{int(time.time()*1000)}_{len(saved)}{ext}"
        target = folder / name
        f.save(str(target))
        rel = f"uploads/{pid}/{name}"
        try:
            ids.append(db.add_asset(pid, kind, rel))
        except Exception as e:
            # 入库失败就把刚写的文件删掉，别在 uploads 里留孤儿图
            try:
                target.unlink()
            except Exception:
                pass
            return fail(f"保存素材失败：{e}")
        saved.append(rel)
    return ok(paths=saved, ids=ids, product=db.get_product(pid))


@app.route("/api/assets/<int:aid>", methods=["DELETE"])
def api_del_asset(aid):
    db.delete_asset(aid)
    return ok()


@app.route("/api/open", methods=["POST"])
def api_open():
    """Windows 上直接调系统打开文件/文件夹；服务器上没有桌面，改成给下载链接。"""
    d = request.get_json(force=True) or {}
    p = Path(d.get("path") or OUT)
    if os.name == "nt":
        try:
            if p.is_file():
                os.startfile(str(p))          # 打开文件
            else:
                os.startfile(str(p))          # 打开文件夹
            return ok()
        except Exception as e:
            return fail(f"打不开：{e}")
    # 服务器：文件给下载链接，目录列出里面的文件（前端可逐个下载）
    if p.is_dir():
        files = sorted((f for f in p.glob("*") if f.is_file()),
                       key=lambda f: -f.stat().st_mtime)[:50]
        return ok(url=None, files=[{"name": f.name,
                                    "url": "/api/file?path=" + quote(str(f))} for f in files])
    if p.is_file():
        return ok(url="/api/file?path=" + quote(str(p)))
    return fail("找不到这个文件", 404)


@app.route("/api/file")
def api_file():
    """下载文件（只允许 data 目录和模板目录里的文件，防止乱读服务器上的东西）。"""
    p = Path(request.args.get("path") or "")
    if not p.is_file():
        return fail("文件不存在", 404)
    if not _allowed_path(p):
        return fail("不允许访问该路径", 403)
    return send_from_directory(str(p.parent), p.name, as_attachment=True)


def _allowed_path(p):
    """限制下载范围：只放行 data（含 out/uploads）和模板目录。"""
    try:
        rp = p.resolve()
    except Exception:
        return False
    if rp.suffix.lower() not in PUBLIC_ARTIFACT_EXTENSIONS:
        return False
    for root in (DATA, exporter.TEMPLATE_DIR):
        try:
            rp.relative_to(Path(root).resolve())
            return True
        except Exception:
            continue
    return False


@app.route("/api/templates")
def api_templates():
    done = exporter._exported_paths()
    files = [f for f in exporter.TEMPLATE_DIR.glob("宜爱家-批量新增商品资料-*.xls")
             if str(f) not in done]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return ok(templates=[{"path": str(f), "name": f.name} for f in files[:20]])


# ---------------------------------------------------------------- 文案合规（输入框实时净化 + 全库体检）
@app.route("/api/compliance/rules", methods=["GET", "PUT"])
def api_compliance_rules():
    """由工作台原有的登录验证保护。保存需提交读到的词表版本。"""
    try:
        if request.method == "PUT":
            if not request.is_json or not request.content_length:
                return fail("请提交 JSON 格式的词表")
            if request.content_length > 2 * 1024 * 1024:
                return fail("词表过大，请减少内容后再提交", 413)
            if request.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                return fail("请在工作台内操作", 403)
            data = request.get_json(silent=True)
            state = compliance.update_rules(data)
        else:
            state = compliance.rules_view()
    except word_rules.Conflict as e:
        return fail(e, 409)
    except ValueError as e:
        return fail(e)
    except OSError:
        app.logger.exception("词表读写失败")
        return fail("词表暂时无法读写，请稍后重试", 500)
    response = ok(**state)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/compliance/check", methods=["POST"])
@compliance.rule_snapshot()
def api_compliance_check():
    """只检测不改库：返回净化后的文本 + 命中词，前端直接回写输入框。"""
    d = request.get_json(force=True) or {}
    text = str(d.get("text") or "")
    if not text.strip():
        return ok(cleaned=text, hits=[], summary="", reviews=[])
    cleaned, hits = compliance.sanitize(text)
    reviews = compliance.review_matches(cleaned)
    summary = " · ".join(filter(None, [compliance.summary(hits), compliance.review_summary(reviews)]))
    return ok(cleaned=cleaned, hits=hits, reviews=reviews, summary=summary)


@app.route("/api/compliance/audit")
def api_compliance_audit():
    """全库文案体检：只报不改。"""
    products = db.list_products()
    report = compliance.audit(products)
    return ok(report=report, total=len(products), affected=len(report))


@app.route("/api/compliance/clean-all", methods=["POST"])
@compliance.rule_snapshot()
def api_compliance_clean_all():
    """一键净化全库文案：只动文字字段，款号/条码/价格一律不碰。"""
    fixed, words, skipped = 0, [], []
    for p in db.list_products():
        clean, hits = compliance.sanitize_product(p)
        if not hits:
            continue
        if p.get("name") and not (clean.get("name") or "").strip():
            skipped.append(p.get("style_no") or str(p["id"]))
            continue
        fields = {}
        for k in ("name", "subtitle", "core_desc", "keywords", "main_title", "main_sub",
                  "fabric", "craft", "wash", "features", "after_sale"):
            new, old = clean.get(k), p.get(k)
            if isinstance(new, str) and new != (old or ""):
                fields[k] = new
        for k in ("tags", "points"):
            if (clean.get(k) or []) != (p.get(k) or []):
                fields[k] = clean.get(k) or []
        if not fields:
            continue
        db.update_product(p["id"], fields)
        fixed += 1
        for h in hits:
            if h["word"] not in words:
                words.append(h["word"])
    return ok(fixed=fixed, words=words, skipped=skipped)


# ---------------------------------------------------------------- AI：生图模型 + 文案模型
@app.route("/api/ai/models")
def api_ai_models():
    """生图网关真实模型列表（设置页下拉用），拿不到就返回空，不挡流程。"""
    return ok(models=ai_image.list_models())


@app.route("/api/ai/text/models")
def api_ai_text_models():
    """文案模型列表：用文案那套 base/key 去拉。"""
    s = db.get_settings()
    base = str(s.get("text_base") or "").rstrip("/")
    key = str(s.get("text_key") or "")
    if not (base and key):
        return ok(models=[])
    return ok(models=_list_models(base, key))


@app.route("/api/ai/vision/models")
def api_ai_vision_models():
    """视觉模型列表：用视觉那套 base/key 去拉。"""
    s = db.get_settings()
    base = str(s.get("design_vision_base") or "").rstrip("/")
    key = str(s.get("design_vision_key") or "")
    if not (base and key):
        return ok(models=[])
    return ok(models=_list_models(base, key))


def _list_models(base, key, timeout=20):
    """通用：GET {base}/models，任何异常都当空列表。"""
    try:
        r = requests.get(base.rstrip("/") + "/models",
                         headers={"Authorization": "Bearer " + key}, timeout=timeout)
        if r.status_code != 200:
            return []
        return [str(x.get("id")) for x in (r.json() or {}).get("data") or []
                if isinstance(x, dict)]
    except Exception:
        return []


@app.route("/api/ai/test", methods=["POST"])
def api_ai_test():
    """生图网关连通性测试（GET /models，不烧额度）。"""
    d = request.get_json(force=True) or {}
    passed, msg = ai_image.probe(d.get("ai_base") or None, d.get("ai_key") or None,
                                 model=d.get("ai_model") or None)
    return ok(passed=passed, msg=msg)


@app.route("/api/ai/vision/test", methods=["POST"])
def api_ai_vision_test():
    """视觉理解模型测试：用极小测试图验证图片理解能力。"""
    d = request.get_json(force=True) or {}
    s = db.get_settings()
    base = (d.get("base") or s.get("design_vision_base") or "").strip()
    key = (d.get("key") or s.get("design_vision_key") or "").strip()
    model = (d.get("model") or s.get("design_vision_model") or "").strip()
    transport = (d.get("api") or s.get("design_vision_api") or "chat").strip()
    passed, msg = design_models.probe_vision(base, key, model, transport)
    return ok(passed=passed, msg=msg)


@app.route("/api/ai/text/test", methods=["POST"])
def api_ai_text_test():
    """文案模型测试：真调一次，只回两个字，消耗极小。"""
    d = request.get_json(force=True) or {}
    try:
        txt = ai_copy.chat([{"role": "user", "content": "只回复两个字：正常"}],
                           max_tokens=64, base=d.get("base") or None,
                           key=d.get("key") or None, model=d.get("model") or None)
    except Exception as e:
        return ok(passed=False, msg=str(e))
    return ok(passed=True, msg="连接正常，模型回了：" + (txt or "")[:40])


# ---------------------------------------------------------------- 导出（上架表 + 定价清单表）
def _products_of(ids):
    """按 id 取完整商品（必须带 skus，列表接口只有计数，导表会算不出行）。"""
    out = []
    for i in ids:
        p = db.get_product(i)
        if p:
            out.append(p)
    return out


@app.route("/api/export", methods=["POST"])
def api_export():
    d = request.get_json(force=True) or {}
    ids = [int(x) for x in (d.get("ids") or []) if str(x).strip()]
    prods = _products_of(ids)
    if not prods:
        return fail("至少勾选一个商品")
    settings = db.get_settings()
    tpl = (d.get("template_path") or "").strip()
    if tpl:
        settings["template_path"] = tpl
    try:
        # 成品与原始模板分开存放；下载始终指向本次生成的单个文件。
        res = exporter.export(prods, settings, out_dir=OUT / "exports")
    except Exception as e:
        traceback.print_exc()
        return fail(f"导出失败：{e}")
    db.record_export(res["path"], res.get("rows", 0), "上架表")
    return ok(**res)


@app.route("/api/imgcheck/rules")
def api_imgcheck_rules():
    return ok(**image_compliance.rules_summary())


@app.route("/api/imgcheck/runs")
def api_imgcheck_runs():
    return ok(runs=image_compliance.list_jobs())


@app.route("/api/imgcheck/runs/<jid>")
def api_imgcheck_run(jid):
    try:
        return ok(run=image_compliance.get_job(jid))
    except LookupError as e:
        return fail(str(e), 404)
    except ValueError as e:
        return fail(str(e), 400)


@app.route("/api/imgcheck/start", methods=["POST"])
def api_imgcheck_start():
    main_files = [f for f in request.files.getlist("main_files") if f and f.filename]
    detail_files = [f for f in request.files.getlist("detail_files") if f and f.filename]
    # 兼容通用 files 字段
    if not main_files and not detail_files:
        generic = [f for f in request.files.getlist("files") if f and f.filename]
        kind = request.form.get("kind") or "main"
        entries = [(kind, f) for f in generic]
    else:
        entries = [("main", f) for f in main_files] + [("detail", f) for f in detail_files]
    mode = (request.form.get("mode") or "auto_fix").strip()
    use_ai = str(request.form.get("use_ai") or "1").strip().lower() not in ("0", "false", "no", "off")
    remove_logo = str(request.form.get("remove_logo") or "1").strip().lower() not in ("0", "false", "no", "off")
    title = (request.form.get("title") or "").strip()
    try:
        run = image_compliance.start_batch(entries, mode=mode, use_ai=use_ai, title=title, remove_logo=remove_logo)
        return ok(run=run)
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        traceback.print_exc()
        return fail(f"创建违禁词检查任务失败：{e}", 500)


@app.route("/api/imgcheck/runs/<jid>/item/<item_id>", methods=["POST"])
def api_imgcheck_item_action(jid, item_id):
    d = request.get_json(silent=True) or {}
    action = str(d.get("action") or "").strip()
    try:
        run = image_compliance.act_on_item(jid, item_id, action)
        return ok(run=run)
    except LookupError as e:
        return fail(str(e), 404)
    except ValueError as e:
        return fail(str(e), 400)
    except Exception as e:
        traceback.print_exc()
        return fail(f"处理失败：{e}", 500)


@app.route("/api/imgcheck/runs/<jid>/download/<item_id>")
def api_imgcheck_download(jid, item_id):
    which = request.args.get("which") or "out"
    try:
        fp, name = image_compliance.get_download_file(jid, item_id, which=which)
        return send_file(str(fp), as_attachment=True, download_name=name, max_age=0)
    except LookupError as e:
        return fail(str(e), 404)
    except ValueError as e:
        return fail(str(e), 400)


@app.route("/api/imgcheck/runs/<jid>", methods=["DELETE"])
def api_imgcheck_delete(jid):
    try:
        image_compliance.delete_job(jid)
        return ok(runs=image_compliance.list_jobs())
    except LookupError as e:
        return fail(str(e), 404)
    except ValueError as e:
        return fail(str(e), 400)


@app.route("/api/storage/status")
def api_storage_status():
    try:
        return ok(**storage_guard.get_status())
    except Exception as e:
        traceback.print_exc()
        return fail(f"读取存储状态失败：{e}", 500)


@app.route("/api/storage/cleanup", methods=["POST"])
def api_storage_cleanup():
    d = request.get_json(silent=True) or {}
    mode = str(d.get("mode") or "cache_only").strip()
    if mode not in ("cache_only", "oldest", "auto", "runs"):
        return fail("无效的清理模式")
    keep_latest = d.get("keep_latest")
    run_ids = d.get("run_ids")
    force = bool(d.get("force", mode in ("cache_only", "oldest", "runs")))
    try:
        res = storage_guard.cleanup(
            mode=mode,
            trigger="manual_web",
            force=force,
            keep_latest=keep_latest,
            run_ids=run_ids,
        )
        return ok(**res)
    except Exception as e:
        traceback.print_exc()
        return fail(f"存储清理失败：{e}", 500)


@app.route("/api/export/pricing", methods=["POST"])
def api_export_pricing():
    d = request.get_json(force=True) or {}
    ids = [int(x) for x in (d.get("ids") or []) if str(x).strip()]
    prods = _products_of(ids)
    if not prods:
        return fail("至少勾选一个商品")
    try:
        res = pricing_export.export(prods, db.get_settings(), out_dir=OUT / "exports")
    except Exception as e:
        traceback.print_exc()
        return fail(f"写定价清单表失败：{e}")
    db.record_export(res["path"], res.get("rows", 0), "定价表")
    return ok(**res)


if __name__ == "__main__":
    db.init_db()
    PORT = int(os.environ.get("WB_PORT") or 7799)
    print("=" * 56)
    print("  宜爱家 · 唯品会家纺工作台")
    print("  http://127.0.0.1:%d" % PORT)
    print("  模板目录：D:\\宜爱家\\唯品会-宜爱家")
    print("=" * 56)
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
