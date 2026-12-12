"""Explicit, asynchronous image design; previews and downloads never submit AI calls."""
import hashlib
import io
import json
import re
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from flask import jsonify, request
from PIL import Image

from . import ai_image, compliance, db


def _now():
    return datetime.now(timezone.utc).isoformat()


def _clean_text(value, limit=1500):
    return compliance.sanitize(str(value or '')[:limit])[0].strip()


def design_prompt(product, kind, instruction):
    """Use known product facts; the main image's typography remains locally editable."""
    facts = {k: _clean_text(product.get(k), 200) for k in
             ('name', 'category', 'fabric', 'craft', 'main_title', 'main_sub') if product.get(k)}
    intro = ('请基于参考图片设计宜爱家家纺电商图片。必须保留真实商品的形状、数量、花型、'
             '配色和材质细节，不得换成另一个商品，不添加不存在的配件。'
             '只使用已知商品信息，不能编造认证、等级、功能、销量、价格或保证。')
    if kind == 'main':
        layout = ('设计一张1:1正方形主图：商品清晰突出，背景和光线自然，具有简洁的家居质感。'
                  '右上方保留约三分之一的干净背景供后续排字。不要绘制任何文字、数字、'
                  '品牌标志、水印、边框、标签或按钮。所有文字之后单独添加。')
    else:
        layout = ('设计一张2:3竖版商品详情页，包含产品展示、局部细节和简洁的信息分区，'
                  '统一暖色家居风格，留白充足，中文清晰易读。最多使用已知商品名称作为标题，'
                  '以及已知材质、工艺两项短文案；缺少的信息省略。'
                  '不要绘制价格、促销、功能承诺、认证、等级、二维码、水印或购买按钮。')
    return '\n'.join((intro, layout, '已知商品信息：' + json.dumps(facts, ensure_ascii=False),
                      '用户设计要求（同样遵守商品真实性和上述文字限制）：' + _clean_text(instruction)))


class DesignJobs:
    def __init__(self, data_dir, out_dir):
        self.data = Path(data_dir).resolve()
        self.out = Path(out_dir).resolve()
        self.folder = self.data / 'ai_jobs'
        self.lock = threading.RLock()
        self.active = {}
        # One provider call at a time, without blocking Flask's request threads.
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='image-design')

    def _job_path(self, job_id):
        try:
            ident = uuid.UUID(str(job_id)).hex
        except (ValueError, TypeError, AttributeError):
            raise ValueError('任务编号无效')
        return self.folder / (ident + '.json')

    def _write(self, job):
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self._job_path(job['job_id'])
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(job, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)

    @staticmethod
    def public(job):
        return {k: v for k, v in job.items() if not k.startswith('_')}

    def get(self, job_id):
        with self.lock:
            path = self._job_path(job_id)
            if not path.is_file():
                raise FileNotFoundError('任务不存在')
            job = json.loads(path.read_text(encoding='utf-8'))
            if job.get('_alias'):
                return self.get(job['_alias'])
            if job['status'] in ('queued', 'running') and job['job_id'] not in self.active.values():
                # A restart must never silently resubmit a potentially charged call.
                job.update(status='failed', error='服务已重启，任务已中断。请先查看产品素材和输出结果，再决定是否重新设计。', updated_at=_now())
                self._write(job)
            public = self.public(job)
            if job['status'] == 'complete' and job.get('kind') == 'main':
                # Later uploads/deletions must not be overwritten by the product
                # snapshot captured when this design originally completed.
                public['result'] = {**job['result'], 'product': db.get_product(job['product_id'])}
            return public

    def submit(self, body):
        if not isinstance(body, dict):
            raise ValueError('请求参数须为对象')
        try:
            pid, aid = int(body.get('product_id') or 0), int(body.get('asset_id') or 0)
        except (ValueError, TypeError):
            raise ValueError('请选择商品和参考图片')
        kind = body.get('kind')
        if kind not in ('main', 'detail'):
            raise ValueError('请选择主图设计或详情页设计')
        instruction = body.get('prompt', '')
        if not isinstance(instruction, str) or len(instruction) > 1500:
            raise ValueError('设计要求不能超过1500字')
        job_id = self._job_path(body.get('request_id') or uuid.uuid4().hex).stem
        signature = hashlib.sha256(json.dumps([pid, aid, kind, instruction], ensure_ascii=False).encode()).hexdigest()
        with self.lock:
            existing = self._job_path(job_id)
            if existing.is_file():
                saved = json.loads(existing.read_text(encoding='utf-8'))
                if saved.get('_request_hash') != signature:
                    raise ValueError('同一任务编号不能提交不同的设计要求')
                return self.get(job_id)
            product = db.get_product(pid)
            if not product:
                raise ValueError('商品不存在')
            allowed = ('main',) if kind == 'main' else ('main', 'detail')
            asset = next((a for a in product['assets'] if a['id'] == aid and a['kind'] in allowed), None)
            if not asset:
                raise ValueError('参考图片不属于这个商品，请重新选择')
            source = (self.data / asset['path']).resolve()
            if not source.is_relative_to(self.data) or not source.is_file():
                raise ValueError('参考图片不存在，请重新上传')
            try:
                with Image.open(source) as image:
                    image.verify()
            except Exception:
                raise ValueError('参考文件不是有效图片，请重新上传')
            config = ai_image.config()
            if not config['ok']:
                raise ValueError(ai_image.missing_hint(config))
            key = (pid, kind)
            if key in self.active:
                # Persist alternate IDs too: a lost response followed by a retry
                # must still resolve to the same potentially charged operation.
                self._write(dict(job_id=job_id, _alias=self.active[key],
                                 _request_hash=signature))
                return self.get(self.active[key])
            if len(self.active) >= 4:
                raise ValueError('已有4个设计任务，请等待完成后再试')
            job = dict(job_id=job_id, product_id=pid, kind=kind, status='queued',
                       created_at=_now(), updated_at=_now(), _request_hash=signature)
            self._write(job)
            self.active[key] = job_id
            try:
                self.pool.submit(self._run, job, product, source, instruction)
            except Exception:
                self.active.pop(key, None)
                job.update(status='failed', error='无法启动设计任务，请稍后再试', updated_at=_now())
                self._write(job)
                raise
            return self.public(job)

    def _run(self, job, product, source, instruction):
        image = None
        saved = None
        try:
            with self.lock:
                job.update(status='running', updated_at=_now())
                self._write(job)
            config = ai_image.config()
            kind, pid, jid = job['kind'], job['product_id'], job['job_id']
            image = ai_image.edit(str(source), design_prompt(product, kind, instruction),
                                  aspect='1:1' if kind == 'main' else '2:3',
                                  long_edge=1200 if kind == 'main' else 1185,
                                  timeout=600, tone=(kind == 'main'),
                                  fit='crop' if kind == 'main' else 'contain')
            if not db.get_product(pid):
                raise ValueError('商品已删除，设计结果未写入素材')
            if kind == 'main':
                folder = self.data / 'uploads' / str(pid)
                folder.mkdir(parents=True, exist_ok=True)
                saved = folder / f'ai_main_{jid}.jpg'
                image.convert('RGB').save(saved, 'JPEG', quality=94, optimize=True)
                aid = db.add_asset(pid, 'main', saved.relative_to(self.data).as_posix())
                result = dict(asset_id=aid, product=db.get_product(pid), model=config['model'],
                              url='/media/' + saved.relative_to(self.data).as_posix(), size=list(image.size))
            else:
                folder = self.out / f'ai_detail_p{pid}_{jid}'
                folder.mkdir(parents=True, exist_ok=True)
                saved = folder / '详情页_1.jpg'
                image = image.convert('RGB').resize((790, 1185), Image.Resampling.LANCZOS)
                for quality in (92, 85, 75, 65, 50):
                    with io.BytesIO() as buf:
                        image.save(buf, 'JPEG', quality=quality, optimize=True)
                        content = buf.getvalue()
                    if len(content) <= 1024 * 1024:
                        break
                if len(content) > 1024 * 1024:
                    raise ValueError('生成图片超过大小限制，请更换简洁的设计要求')
                saved.write_bytes(content)
                archive = folder / '详情页.zip'
                with zipfile.ZipFile(archive, 'w', zipfile.ZIP_STORED) as bundle:
                    bundle.write(saved, saved.name)
                url = '/media/' + saved.relative_to(self.data).as_posix()
                result = dict(model=config['model'], out_dir=str(folder), folder=str(folder),
                              zip_url='/media/' + archive.relative_to(self.data).as_posix(),
                              files=[dict(n=1, name=saved.name, path=str(saved), url=url,
                                          width=790, height=1185, size=[790, 1185],
                                          bytes=len(content), kb=round(len(content) / 1024, 1))])
            with self.lock:
                job.update(status='complete', result=result, updated_at=_now())
                self._write(job)
        except Exception as exc:
            message = str(exc)
            secret = ai_image.config().get('key')
            if secret:
                message = message.replace(secret, '[已隐藏]')
            message = re.sub(r'sk-[A-Za-z0-9._-]+', '[已隐藏]', message)
            with self.lock:
                job.update(status='failed', error=message[:400] or '设计失败，请稍后再试', updated_at=_now())
                self._write(job)
        finally:
            if image is not None:
                image.close()
            with self.lock:
                self.active.pop((job['product_id'], job['kind']), None)


def register_ai_design(app, data_dir, out_dir):
    jobs = DesignJobs(data_dir, out_dir)
    app.extensions['ai_design_jobs'] = jobs

    @app.post('/api/ai/design')
    def submit_ai_design():
        try:
            return jsonify(ok=True, **jobs.submit(request.get_json(silent=True)))
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400

    @app.get('/api/ai/design/<job_id>')
    def read_ai_design(job_id):
        try:
            return jsonify(ok=True, **jobs.get(job_id))
        except (ValueError, FileNotFoundError) as exc:
            return jsonify(ok=False, error=str(exc)), 404

    return jobs
