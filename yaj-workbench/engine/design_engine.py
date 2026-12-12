"""Durable product design runs. Web requests enqueue; a separate worker executes.

Originals and immutable versions stay on disk. SQLite owns all identities,
attempts, selected versions and export manifests, including ambiguous calls.
"""
import hashlib
import json
import re
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import jsonify, request
from PIL import Image

from . import ai_image, db

TERMINAL = ('complete', 'partial', 'failed', 'unknown', 'review', 'cancelled')

class YieldJob(Exception):
    """A graceful worker stop at a checkpoint, never during a provider call."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS design_runs(id TEXT PRIMARY KEY,product_id INTEGER NOT NULL,
 status TEXT NOT NULL,stage TEXT NOT NULL,document TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS design_items(run_id TEXT NOT NULL,slot TEXT NOT NULL,document TEXT NOT NULL,
 PRIMARY KEY(run_id,slot));
CREATE TABLE IF NOT EXISTS design_versions(id TEXT PRIMARY KEY,run_id TEXT NOT NULL,slot TEXT NOT NULL,
 document TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS design_jobs(id TEXT PRIMARY KEY,run_id TEXT NOT NULL,action TEXT NOT NULL,
 slot TEXT,params TEXT NOT NULL,status TEXT NOT NULL,owner TEXT,lease REAL,created_at TEXT NOT NULL,error TEXT);
CREATE TABLE IF NOT EXISTS design_requests(id TEXT PRIMARY KEY,signature TEXT NOT NULL,run_id TEXT NOT NULL,job_id TEXT);
CREATE TABLE IF NOT EXISTS design_calls(id TEXT PRIMARY KEY,job_id TEXT NOT NULL,run_id TEXT NOT NULL,
 role TEXT NOT NULL,status TEXT NOT NULL,model TEXT,started_at TEXT NOT NULL,ended_at TEXT,error TEXT);
CREATE INDEX IF NOT EXISTS design_job_queue ON design_jobs(status,created_at);
CREATE INDEX IF NOT EXISTS design_run_product ON design_runs(product_id,created_at);
CREATE TABLE IF NOT EXISTS design_provider_calls(id TEXT PRIMARY KEY,job_id TEXT NOT NULL,run_id TEXT NOT NULL,
 role TEXT NOT NULL,document TEXT NOT NULL,started_at TEXT NOT NULL,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS design_assets(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,
 path TEXT NOT NULL,origin TEXT DEFAULT 'original',sha256 TEXT DEFAULT '',sort INTEGER DEFAULT 0,
 created_at TEXT DEFAULT (datetime('now','localtime')),deleted_at TEXT);
"""


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def identifier(value=None):
    try:
        return uuid.UUID(str(value)).hex if value else uuid.uuid4().hex
    except (TypeError, ValueError, AttributeError):
        raise ValueError('请求编号无效')


def clean_error(exc):
    value = str(exc)
    for key, secret in db.get_settings().items():
        if key.endswith('_key') and secret:
            value = value.replace(str(secret), '[已隐藏]')
    return re.sub(r'sk-[A-Za-z0-9._-]+', '[已隐藏]', value)[:600]


class DesignEngine:
    def __init__(self, data_dir, out_dir, database=None):
        self.data, self.out = Path(data_dir).resolve(), Path(out_dir).resolve()
        self.database = Path(database or db.DB_PATH)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as connection:
            connection.executescript(SCHEMA)
            columns={r[1] for r in connection.execute('PRAGMA table_info(design_calls)')}
            for name,kind in (('cache_key','TEXT'),('result_json','TEXT')):
                if name not in columns:connection.execute('ALTER TABLE design_calls ADD COLUMN '+name+' '+kind)
            asset_cols={r[1] for r in connection.execute('PRAGMA table_info(design_assets)')}
            if 'is_cover' not in asset_cols:
                connection.execute('ALTER TABLE design_assets ADD COLUMN is_cover INTEGER DEFAULT 0')

    def conn(self):
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA busy_timeout=30000')
        return connection

    def url(self, path):
        return '/media/' + Path(path).resolve().relative_to(self.data).as_posix()

    def _run(self, connection, rid):
        row = connection.execute('SELECT document FROM design_runs WHERE id=?', (rid,)).fetchone()
        if not row:
            raise ValueError('设计任务不存在')
        return json.loads(row[0])

    def save_run(self, run, connection=None):
        run['updated_at'] = now()
        def save(c):
            c.execute('UPDATE design_runs SET status=?,stage=?,document=?,updated_at=? WHERE id=?',
                      (run['status'], run['stage'], encode(run), run['updated_at'], run['id']))
        if connection is not None:
            save(connection)
        else:
            with self.conn() as c:
                save(c)

    def update(self, rid, **fields):
        with self.conn() as c:
            run = self._run(c, rid)
            run.update(fields)
            self.save_run(run, c)
        return run

    def items(self, rid, connection=None):
        def read(c):
            entries = [json.loads(row[0]) for row in c.execute('SELECT document FROM design_items WHERE run_id=?', (rid,))]
            for entry in entries:
                entry['versions'] = [json.loads(row[0]) for row in c.execute(
                    'SELECT document FROM design_versions WHERE run_id=? AND slot=? ORDER BY created_at', (rid,entry['slot']))]
            return sorted(entries, key=lambda i: (i['kind'] != 'main', int(i['slot'][1:])))
        if connection is not None:
            return read(connection)
        with self.conn() as c:
            return read(c)

    def get(self, rid):
        rid = identifier(rid)
        with self.conn() as c:
            run = self._run(c, rid)
            run['items'] = self.items(rid,c)
            run['calls'] = [dict(row) for row in c.execute(
                'SELECT role,status,model,started_at,ended_at,error FROM design_calls WHERE run_id=? ORDER BY started_at', (rid,))]
            run['provider_calls']=[json.loads(row[0]) for row in c.execute('SELECT document FROM design_provider_calls WHERE run_id=? ORDER BY started_at',(rid,))]
        # Secrets are never part of run documents or API responses.
        run.pop('product_snapshot', None)
        run.pop('asset_snapshot', None)
        run.pop('config_snapshot', None)
        return run

    def list_runs(self, pid=None):
        with self.conn() as c:
            if pid and int(pid) > 0:
                rows = c.execute('SELECT id,product_id,status,stage,document,created_at,updated_at FROM design_runs WHERE product_id=? ORDER BY created_at DESC LIMIT 40', (int(pid),)).fetchall()
            else:
                rows = c.execute('SELECT id,product_id,status,stage,document,created_at,updated_at FROM design_runs ORDER BY created_at DESC LIMIT 40').fetchall()
        result = []
        for r in rows:
            item = dict(id=r['id'], product_id=r['product_id'], status=r['status'],
                        stage=r['stage'], created_at=r['created_at'], updated_at=r['updated_at'])
            try:
                doc = json.loads(r['document'])
                item['mode'] = doc.get('mode') or 'full'
                snap = doc.get('product_snapshot') or {}
                style = (doc.get('plan') or {}).get('style') or {}
                item['label'] = snap.get('style_no') or style.get('name') or ('自由素材设计' if not r['product_id'] else '')
            except Exception:
                pass
            result.append(item)
        return result

    def list_design_assets(self, archived=False):
        cond = 'deleted_at IS NOT NULL' if archived else 'deleted_at IS NULL'
        with self.conn() as c:
            rows = c.execute(f'SELECT * FROM design_assets WHERE {cond} ORDER BY kind,sort,id').fetchall()
        return [dict(r) for r in rows]

    def add_design_asset(self, kind, rel_path, sha=''):
        with self.conn() as c:
            n = c.execute('SELECT COUNT(*) FROM design_assets WHERE kind=?', (kind,)).fetchone()[0]
            cur = c.execute('INSERT INTO design_assets(kind,path,origin,sha256,sort) VALUES(?,?,?,?,?)',
                            (kind, rel_path, 'original', sha, n))
            return cur.lastrowid

    def delete_design_asset(self, aid):
        with self.conn() as c:
            c.execute("UPDATE design_assets SET deleted_at=datetime('now','localtime') WHERE id=?", (int(aid),))
        return True

    def restore_design_asset(self, aid):
        with self.conn() as c:
            c.execute('UPDATE design_assets SET deleted_at=NULL WHERE id=?', (int(aid),))
        return True

    def clear_design_assets(self):
        with self.conn() as c:
            c.execute("UPDATE design_assets SET deleted_at=datetime('now','localtime'), is_cover=0 WHERE deleted_at IS NULL")
        return True

    def set_design_cover(self, aid):
        with self.conn() as c:
            row = c.execute('SELECT id, kind, is_cover, deleted_at FROM design_assets WHERE id=?', (int(aid),)).fetchone()
            if not row or row['deleted_at'] is not None:
                raise ValueError('素材不存在或已移除')
            if row['kind'] != 'main':
                raise ValueError('仅产品原图可设为首图')
            was_cover = bool(row['is_cover'])
            c.execute('UPDATE design_assets SET is_cover=0')
            if not was_cover:
                c.execute('UPDATE design_assets SET is_cover=1 WHERE id=?', (int(aid),))
        return not was_cover

    @staticmethod
    def config_snapshot(settings):
        return {k:v for k,v in settings.items() if (k.startswith(('ai_','text_','design_')) and not k.endswith('_key'))}

    def settings(self, run):
        current = db.get_settings()
        snap = run.get('config_snapshot') or {}
        merged = dict(current)
        def _same_base(a, b):
            return str(a or '').strip().rstrip('/') == str(b or '').strip().rstrip('/')
        for prefix, base_key in (('ai_', 'ai_base'), ('text_', 'text_base'),
                                 ('design_vision_', 'design_vision_base'),
                                 ('design_text_', 'design_text_base')):
            snap_base = snap.get(base_key)
            cur_base = current.get(base_key)
            if snap_base and cur_base and not _same_base(snap_base, cur_base):
                continue
            for k, v in snap.items():
                if k.startswith(prefix) and not k.endswith('_key'):
                    merged[k] = v
        return merged

    def snapshot_assets(self, product):
        result = []
        for asset in product.get('assets') or []:
            if asset.get('origin','original') != 'original' or asset.get('deleted_at'):
                continue
            source = (self.data / asset['path']).resolve()
            if not source.is_relative_to(self.data) or not source.is_file():
                raise ValueError('商品原始素材缺失，请检查图片')
            with Image.open(source) as im:
                im.verify()
            sha = digest(source)
            archive = self.data/'originals'/f'{sha}{source.suffix.lower()}'
            archive.parent.mkdir(parents=True, exist_ok=True)
            if not archive.exists():
                shutil.copy2(source,archive)
            if digest(archive) != sha:
                raise ValueError('原图归档校验失败')
            result.append({**asset,'sha256':sha,'hash':sha,'original_path':asset['path'],
                           'path':archive.relative_to(self.data).as_posix()})
        if not result:
            raise ValueError('请先上传真实商品原图，生成图片不能作为商品理解的原始证据')
        return result

    def submit(self, body):
        from .design_models import model_config
        if not isinstance(body,dict):
            raise ValueError('请求参数须为对象')
        try:
            pid = int(body.get('product_id') or 0)
            raw_count = body.get('output_count')
            count = 0 if raw_count is None or raw_count == '' else int(raw_count)
        except (TypeError,ValueError):
            raise ValueError('请选择正确的输出张数')
        if count not in (0, 3, 4, 5):
            raise ValueError('详情成品张数须为 0（逐张输出）或 3～5')
        mode = body.get('mode','full')
        if mode not in ('full','main','detail'):
            raise ValueError('设计类型无效')
        advanced = body.get('advanced') or ''
        if not isinstance(advanced,str) or len(advanced)>1500:
            raise ValueError('高级要求不能超过1500字')
        cover_asset_id = int(body.get('cover_asset_id') or 0)
        strip_logo = bool(body.get('strip_logo', True))
        request_id = identifier(body.get('request_id'))
        signature = hashlib.sha256(encode([pid,mode,count,advanced,cover_asset_id,strip_logo]).encode()).hexdigest()
        with self.conn() as c:
            c.execute('BEGIN IMMEDIATE')
            previous = c.execute('SELECT * FROM design_requests WHERE id=?', (request_id,)).fetchone()
            if previous:
                if previous['signature'] != signature:
                    raise ValueError('同一请求编号不能用于不同设计')
                return self.get(previous['run_id'])
            active = c.execute("SELECT id FROM design_runs WHERE product_id=? AND status NOT IN ('complete','partial','failed','unknown','review','cancelled') ORDER BY created_at DESC LIMIT 1", (pid,)).fetchone()
            if active:
                c.execute('INSERT INTO design_requests VALUES(?,?,?,NULL)',(request_id,signature,active[0]))
                return self.get(active[0])
        if pid > 0:
            product = db.get_product(pid)
            if not product:
                raise ValueError('商品不存在')
        else:
            free_assets = self.list_design_assets(archived=False)
            if not free_assets:
                raise ValueError('请先上传至少一张产品原图或供应商详情图')
            product = dict(
                id=0, supplier_id=0, seq_no=0, style_no='', name='', subtitle='',
                core_desc='', keywords='', category='', size_std='其他', color_std='其他颜色',
                fabric='', craft='', weight_g=0.0, wash='', pack_l=0.0, pack_w=0.0,
                pack_h=0.0, pack_weight=0.0, main_title='', main_sub='',
                tags=[], points=[], spec_table=[], size_table=[],
                skus=[], assets=free_assets,
            )
        settings = db.get_settings()
        detail_only_passthrough = (mode == 'detail' and any(a.get('kind') == 'detail' for a in product.get('assets') or []))
        if not detail_only_passthrough:
            model_config(settings,'vision'); model_config(settings,'text')
        with ai_image.using_config(settings):
            if not ai_image.config()['ok']:
                raise ValueError('请先配置图像生成模型')
        assets = self.snapshot_assets(product)
        if not cover_asset_id:
            marked = next((a for a in assets if a.get('kind') == 'main' and a.get('is_cover')), None)
            if marked:
                cover_asset_id = int(marked['id'])
        if cover_asset_id and not any(int(a['id']) == cover_asset_id and a.get('kind') == 'main' for a in assets):
            cover_asset_id = 0
        detail_count = sum(1 for a in assets if a.get('kind') == 'detail')
        if mode == 'main':
            total_items = 5
        elif mode == 'detail':
            total_items = min(50, detail_count) if detail_count else 9
        else:
            total_items = 5 + (min(50, detail_count) if detail_count else 9)
        rid,jid = uuid.uuid4().hex,uuid.uuid4().hex
        run = dict(id=rid,product_id=pid,mode=mode,status='queued',stage='等待开始分析与处理',
                   created_at=now(),updated_at=now(),progress=dict(done=0,total=total_items),
                   advanced=advanced,output_count=count,cover_asset_id=cover_asset_id,strip_logo=strip_logo,
                   product_snapshot=product,asset_snapshot=assets,
                   config_snapshot=self.config_snapshot(settings),profile=None,plan=None,exports={},warnings=[],error=None)
        with self.conn() as c:
            c.execute('BEGIN IMMEDIATE')
            previous=c.execute('SELECT run_id,signature FROM design_requests WHERE id=?',(request_id,)).fetchone()
            if previous:
                if previous['signature']!=signature: raise ValueError('请求编号已使用')
                return self.get(previous['run_id'])
            # A second browser may have submitted while originals were archived.
            active=c.execute("SELECT id FROM design_runs WHERE product_id=? AND status NOT IN ('complete','partial','failed','unknown','review','cancelled') LIMIT 1",(pid,)).fetchone()
            if active:
                c.execute('INSERT INTO design_requests VALUES(?,?,?,NULL)',(request_id,signature,active[0]))
                return self.get(active[0])
            c.execute('INSERT INTO design_runs VALUES(?,?,?,?,?,?,?)',(rid,pid,run['status'],run['stage'],encode(run),run['created_at'],run['updated_at']))
            c.execute('INSERT INTO design_jobs(id,run_id,action,params,status,created_at) VALUES(?,?,?,?,?,?)',(jid,rid,'run','{}','queued',now()))
            c.execute('INSERT INTO design_requests VALUES(?,?,?,?)',(request_id,signature,rid,jid))
        return self.get(rid)

    def save_item(self,rid,item):
        item={k:v for k,v in item.items() if k!='versions'}
        with self.conn() as c:
            c.execute('INSERT INTO design_items VALUES(?,?,?) ON CONFLICT(run_id,slot) DO UPDATE SET document=excluded.document',(rid,item['slot'],encode(item)))

    def enqueue(self,rid,action,slot=None,params=None):
        rid=identifier(rid);params=dict(params or {})
        request_id=identifier(params.pop('request_id',None))
        signature=hashlib.sha256(encode([rid,action,slot,params]).encode()).hexdigest()
        with self.conn() as c:
            c.execute('BEGIN IMMEDIATE')
            run=self._run(c,rid)
            previous=c.execute('SELECT signature,run_id FROM design_requests WHERE id=?',(request_id,)).fetchone()
            if previous:
                if previous['signature']!=signature:raise ValueError('请求编号已用于不同操作')
                return self.get(previous['run_id'])
            if run['status'] not in TERMINAL:
                raise ValueError('设计任务仍在执行，请等待完成后再编辑')
            if run['status']=='unknown' and action=='regenerate':
                raise ValueError('上次调用完成状态未知，请先核对服务商记录后创建新任务，避免重复计费')
            if action=='resume' and run['status'] not in ('failed','partial'):
                raise ValueError('只有明确失败或未完成的任务可以继续；未知调用请先核对服务商记录')
            entries=self.items(rid,c)
            if slot and not any(i['slot']==slot for i in entries):raise ValueError('设计项目不存在')
            if slot and action in ('edit','regenerate') and params.get('version_id'):
                target=next(i for i in entries if i['slot']==slot)
                if params['version_id']!=target.get('current_version_id'):
                    raise ValueError('当前版本已改变，请刷新项目后再编辑')
            if action=='assemble':
                raw_cnt = params.get('output_count')
                count = int(run['output_count'] if raw_cnt is None or raw_cnt == '' else raw_cnt)
                if count not in (0, 3, 4, 5):raise ValueError('详情成品张数须为 0（逐张输出）或 3～5')
                params['output_count']=count
            if len(str(params.get('advanced') or ''))>1500:raise ValueError('高级要求过长')
            jid=uuid.uuid4().hex
            c.execute('INSERT INTO design_jobs(id,run_id,action,slot,params,status,created_at) VALUES(?,?,?,?,?,?,?)',(jid,rid,action,slot,encode(params),'queued',now()))
            c.execute('INSERT INTO design_requests VALUES(?,?,?,?)',(request_id,signature,rid,jid))
            run.update(status='queued',stage={'regenerate':'等待单项重生成','edit':'等待文字重排','select':'等待恢复版本','assemble':'等待重新拼屏','resume':'等待继续未完成设计'}[action],error=None,exports={})
            self.save_run(run,c)
        return self.get(rid)

    def claim(self,owner):
        with self.conn() as c:
            c.execute('BEGIN IMMEDIATE')
            expired=c.execute("SELECT * FROM design_jobs WHERE status='running' AND lease<?",(time.time(),)).fetchall()
            for row in expired:
                pending=c.execute("SELECT id FROM design_calls WHERE job_id=? AND status='submitted'",(row['id'],)).fetchone()
                if pending:
                    c.execute("UPDATE design_calls SET status='unknown',error='worker中断，调用完成状态未知' WHERE job_id=? AND status='submitted'",(row['id'],))
                    c.execute("UPDATE design_jobs SET status='unknown' WHERE id=?",(row['id'],))
                    run=self._run(c,row['run_id']);run.update(status='unknown',stage='调用状态待核对',error='任务中断时有模型调用未确认完成，未自动重新提交。请核对服务商记录。');self.save_run(run,c)
                else:
                    c.execute("UPDATE design_jobs SET status='queued',owner=NULL,lease=NULL WHERE id=?",(row['id'],))
            row=c.execute("SELECT * FROM design_jobs WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
            if not row:return None
            c.execute("UPDATE design_jobs SET status='running',owner=?,lease=? WHERE id=?",(owner,time.time()+90,row['id']))
            return dict(row)

    def heartbeat(self,jid,owner):
        with self.conn() as c:c.execute('UPDATE design_jobs SET lease=? WHERE id=? AND owner=? AND status=\'running\'',(time.time()+90,jid,owner))

    def call(self,job,role,settings,fn,cache_key=None):
        prefix='ai' if role=='image' else 'design_vision' if role=='vision' else 'design_text'
        model=settings.get(prefix+'_model') or settings.get('text_model')
        cid=uuid.uuid4().hex
        cache_key=cache_key or role
        with self.conn() as c:
            previous=c.execute('SELECT * FROM design_calls WHERE job_id=? AND cache_key=? ORDER BY started_at DESC LIMIT 1',(job['id'],cache_key)).fetchone()
            if previous and previous['status']=='complete' and previous['result_json'] is not None:
                return json.loads(previous['result_json'])
            if previous and previous['status'] in ('submitted','unknown'):
                raise ai_image.AIError('unknown','这个步骤已有尚未确认结果的调用，未自动重复提交')
            c.execute('INSERT INTO design_calls(id,job_id,run_id,role,status,model,started_at,cache_key) VALUES(?,?,?,?,?,?,?,?)',(cid,job['id'],job['run_id'],role,'submitted',model,now(),cache_key))
        try:
            result=fn()
            # Persist the result in the same commit as completion. On restart a
            # finished provider call is replayed locally, never sent again.
            with self.conn() as c:c.execute("UPDATE design_calls SET status='complete',ended_at=?,result_json=? WHERE id=?",(now(),encode(result),cid))
            return result
        except Exception as exc:
            status='unknown' if getattr(exc,'kind','')=='unknown' else 'failed'
            with self.conn() as c:c.execute('UPDATE design_calls SET status=?,ended_at=?,error=? WHERE id=?',(status,now(),clean_error(exc),cid))
            raise

    def _context(self,rid):
        with self.conn() as c:run=self._run(c,rid)
        return run,self.settings(run)

    def provider_observer(self,job):
        def observe(event):
            safe={k:event[k] for k in ('call_id','event','role','model','base','transport','kind','usage','content_chars','finish_reason') if k in event}
            stamp=now()
            with self.conn() as c:
                c.execute('INSERT INTO design_provider_calls VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET document=excluded.document,updated_at=excluded.updated_at',
                          (safe['call_id'],job['id'],job['run_id'],safe['role'],encode(safe),stamp,stamp))
        return observe

    def _reference(self,run,item):
        # Stored queue entries nest the planned references under `spec`.
        # Never silently substitute the representative colorway for that slot.
        aid=(item.get('reference_asset_ids') or (item.get('spec') or {}).get('reference_asset_ids') or [run['profile']['scope']['representative_asset_id']])[0]
        asset=next((a for a in run['asset_snapshot'] if a['id']==aid),None)
        if not asset:raise ValueError('计划引用了不属于本任务的原图')
        path=self.data/asset['path']
        if digest(path)!=asset['sha256']:raise ValueError('原图校验失败，已停止生成')
        return path

    def render_spec(self,run,spec):
        spec=dict(spec)
        paths=[]
        for aid in spec.get('reference_asset_ids') or []:
            paths.append(str(self._reference(run,{'reference_asset_ids':[aid]})))
        if paths:spec['reference_paths']=paths
        return spec

    def version_binding_ok(self,run,version):
        spec=self.render_spec(run,version.get('spec') or {})
        expected={str(Path(p).resolve()) for p in spec.get('reference_paths') or [self._reference(run,spec)]}
        layout=version.get('layout') or {}
        regions=layout.get('source_regions') or [layout.get('source') or {}]
        actual=[str(Path(region.get('path','')).resolve()) for region in regions]
        return set(actual)==expected and len(actual)==len(expected)

    def preflight_plan(self,run,plan):
        """Local layout/fact/OCR checks happen before any paid image call."""
        from . import design_render
        issues=[]
        profile={**run['profile'],'style':plan['style']}
        for source in plan['items']:
            if run['mode']!='full' and source['kind']!=run['mode']:continue
            spec=self.render_spec(run,source)
            image=None
            try:
                reference=self._reference(run,spec)
                image,layout=design_render.render_item(run['product_snapshot'],profile,spec,None,reference)
                qc=design_render.quality_check(image,reference,spec,layout,profile)
                if qc['status']!='pass':issues.append(dict(slot=source['slot'],issues=qc['issues']))
            except (ValueError,TypeError) as exc:
                issues.append(dict(slot=source['slot'],error=str(exc)))
            finally:
                if image is not None:image.close()
        return issues

    def prepare_plan(self,run,settings,slots_mode='full'):
        from . import design_models
        cover_id = int(run.get('cover_asset_id') or 0) or None
        plan=design_models.build_plan(run['profile'],run['advanced'],run['output_count'],settings=settings,slots_mode=slots_mode,cover_asset_id=cover_id)
        self.update(run['id'],stage='免费预检版式、事实与中文文字')
        issues=self.preflight_plan(run,plan)
        if issues:
            self.update(run['id'],stage='按预检结果自动修正设计计划')
            plan=design_models.refine_plan(run['profile'],plan,issues,run['output_count'],settings=settings,slots_mode=slots_mode,cover_asset_id=cover_id)
            self.update(run['id'],stage='免费复检修正后的设计计划')
            issues=self.preflight_plan(run,plan)
        if issues:
            self.update(run['id'],plan=plan,warnings=['设计计划未通过免费预检，未提交任何生图调用。'],preflight_issues=issues)
            raise ValueError('自动设计计划未通过版式、事实或文字预检，请查看检查详情；未调用付费生图。')
        plan['preflight_passed']=True
        return plan

    def _ensure_snapshot_asset(self, run, aid):
        """支持事后换图时选用本次任务已有原图或当前工作区已上传的新原图。"""
        aid = int(aid)
        if any(int(a['id']) == aid for a in run.get('asset_snapshot') or []):
            return aid
        candidate = next((a for a in self.list_design_assets(False) if int(a['id']) == aid), None)
        if not candidate:
            raise ValueError('所选替换原图不存在，请先上传素材')
        archived = self.snapshot_assets({'assets': [candidate]})[0]
        run.setdefault('asset_snapshot', []).append(archived)
        self.update(run['id'], asset_snapshot=run['asset_snapshot'])
        return aid

    def create_version(self,job,run,item,settings,new_visual=True,params=None):
        from . import design_render, detail_check
        params=params or {};rid=run['id'];reference=self._reference(run,item)
        selected=next((v for v in item.get('versions',[]) if v['id']==item.get('current_version_id')),None)
        pending=item.get('pending')
        recovering=bool(pending and (pending.get('job_id')==job['id'] or job['action']=='resume'))
        vid=pending['id'] if recovering else uuid.uuid4().hex
        billing_job=job
        if recovering and pending.get('job_id')!=job['id']:
            with self.conn() as c:
                old=c.execute('SELECT status FROM design_calls WHERE job_id=? AND cache_key=? ORDER BY started_at DESC LIMIT 1',
                              (pending['job_id'],'image:'+item['slot']+':'+vid)).fetchone()
            if old and old['status'] in ('submitted','unknown'):
                raise ai_image.AIError('unknown','该项目已有未确认的生图调用，未重复提交')
            if old and old['status']=='complete':billing_job={**job,'id':pending['job_id']}
        with self.conn() as c:
            saved=c.execute('SELECT run_id,slot,document FROM design_versions WHERE id=?',(vid,)).fetchone()
            if saved:
                version=json.loads(saved['document'])
                if saved['run_id']!=rid or saved['slot']!=item['slot'] or not Path(version['path']).is_file() or digest(version['path'])!=version['sha256']:
                    raise ValueError('恢复历史版本时完整性校验失败')
                item.update(current_version_id=vid,status='complete' if version['qc']['status']=='pass' else 'review',spec=version['spec'],error=None)
                item.pop('pending',None)
                c.execute('UPDATE design_items SET document=? WHERE run_id=? AND slot=?',(encode({k:v for k,v in item.items() if k!='versions'}),rid,item['slot']))
                return version
        folder=self.out/'design'/rid/item['slot']/vid
        folder.mkdir(parents=True,exist_ok=True)
        visual=folder/'visual.png'
        item['pending']=dict(id=vid,job_id=billing_job['id'],visual_path=str(visual))
        self.save_item(rid,item)

        spec=self.render_spec(run,item['spec'])
        is_passthrough = bool(spec.get('passthrough') and item.get('kind') == 'detail')
        is_regenerate = (job.get('action') == 'regenerate')

        # 允许在「改文案与样式」时直接更换主图所用产品原图（0 费用即时满幅重排）
        swapped_ref = False
        if not is_passthrough and params.get('reference_asset_id'):
            new_aid = self._ensure_snapshot_asset(run, params['reference_asset_id'])
            if spec.get('reference_asset_ids') != [new_aid]:
                spec['reference_asset_ids'] = [new_aid]
                spec = self.render_spec(run, spec)
                reference = self._reference(run, spec)
                swapped_ref = True

        if is_passthrough:
            if is_regenerate:
                item['status']='generating';self.save_item(rid,item)
                with Image.open(reference) as opened:
                    rw, rh = opened.size
                aspect = '2:3' if rh > rw * 1.15 else '3:2' if rw > rh * 1.15 else '1:1'
                extra = str(params.get('advanced') or '').strip()[:1500]
                prompt = ('请以这张家纺供应商详情页原图为基础进行优化重绘，保持商品主体、排版清晰、构图满幅无留白无边框，'
                          '绝不出现任何违禁词（A类、抑菌、抗菌、除螨、蓄热、彻底、最、第一、100%等）。'
                          + ('\n补充要求：' + extra if extra else ''))
                def gen_detail_ai():
                    with ai_image.using_config(settings):
                        im = ai_image.edit(str(reference), prompt, timeout=600, long_edge=max(rw, rh, 1024), tone=False, aspect=aspect)
                    im = im.resize((rw, rh), Image.Resampling.LANCZOS)
                    # 重绘后也过一次合规扫描兜底
                    rem = detail_check.scan(im)
                    if rem:
                        im = detail_check.fix(im, rem)
                    im.save(visual, 'PNG'); im.close()
                    return dict(visual_path=str(visual), sha256=digest(visual), method='ai_regenerate')
                received=self.call(billing_job,'image',settings,gen_detail_ai,cache_key='image:'+item['slot']+':'+vid)
                if not visual.is_file() or digest(visual)!=received['sha256']:
                    raise ValueError('已完成重绘的本地文件缺失或校验失败')
                spec['compliance'] = dict(status='regenerated', method='ai_regenerate', hits=[], summary='AI 已按要求重修并满宽输出')
            elif new_visual:
                from . import logo_clean
                item['status']='generating';self.save_item(rid,item)
                strip_logo = bool(run.get('strip_logo', True))
                with Image.open(reference) as opened:
                    orig_im = opened.convert('RGB')
                logo_removed = False
                logo_method = 'none'
                if strip_logo:
                    cleaned_im, logo_removed, logo_method, _linfo = logo_clean.remove_top_left_logo(
                        orig_im, settings=settings, use_ai=True
                    )
                    if logo_removed:
                        orig_im.close()
                        orig_im = cleaned_im
                hits = detail_check.scan(orig_im)
                if not hits and not logo_removed:
                    # 无违禁词、无左上角 Logo：原图零损直接保留，0 费用、0 留白
                    shutil.copy2(reference, visual)
                    spec['compliance'] = dict(status='clean', method='passthrough', hits=[], summary='原详情页无违禁词 · 满宽原图直出')
                    orig_im.close()
                elif not hits and logo_removed:
                    orig_im.save(visual, 'PNG')
                    orig_im.close()
                    spec['compliance'] = dict(status='fixed', method=logo_method, hits=[], summary='已自动去除左上角品牌Logo · 满宽输出')
                else:
                    words = list(dict.fromkeys(h['word'] for it in hits for h in it.get('hits') or []))
                    changes = [dict(text=it['text'], clean=it['clean'], words=[h['word'] for h in it.get('hits') or []]) for it in hits]
                    def do_compliance_repair():
                        repaired, method, rem = detail_check.repair_compliance(orig_im, hits, settings=settings, use_ai=True)
                        repaired.save(visual, 'PNG'); repaired.close()
                        return dict(visual_path=str(visual), sha256=digest(visual), method=method, remaining=len(rem))
                    received = self.call(billing_job, 'image', settings, do_compliance_repair, cache_key='image:'+item['slot']+':'+vid)
                    orig_im.close()
                    if not visual.is_file() or digest(visual)!=received['sha256']:
                        raise ValueError('合规修图文件校验失败')
                    prefix = '已去左上角Logo并' if logo_removed else '已自动'
                    spec['compliance'] = dict(
                        status='fixed', method=received.get('method', 'local_inpaint_fix'),
                        hits=changes,
                        summary=prefix + '修正违禁词：' + '、'.join(words),
                    )
            else:
                if not selected: raise ValueError('该项目还没有可编辑的版本')
                shutil.copy2(selected['visual_path'], visual)
            # 若用户手动编辑叠加文案，则记录 overlay_copy=True
            edited_copy = False
            for key in ('title','subtitle','body'):
                if key in params:
                    value=params[key]
                    if key=='body' and isinstance(value,str):value=value.splitlines()
                    if not isinstance(value,(str,list)) or len(encode(value))>2500:raise ValueError('文案格式无效或过长')
                    spec[key]=value
                    if (isinstance(value, str) and value.strip()) or (isinstance(value, list) and any(str(x).strip() for x in value)):
                        edited_copy = True
            if any(k in params for k in ('title', 'subtitle', 'body')):
                spec['overlay_copy'] = edited_copy
        else:
            # 主图（1200×1200 满幅铺满）或纯产品图回退详情模块
            if is_regenerate:
                item['status']='generating';self.save_item(rid,item)
                prompt = (item['visual_prompt'] + '\n请以真实商品参考图为主体生成满幅铺满画面的高清电商实拍图，'
                          '四边不得留白或加边框，保留商品真实花型与配色，画面中不要生成任何文字、数字、logo或水印。')
                if params.get('advanced'):prompt+='\n本项补充要求：'+str(params['advanced'])[:1500]
                def generate():
                    with ai_image.using_config(settings):
                        image=ai_image.edit(str(reference),prompt,timeout=600,long_edge=1200,tone=True,aspect='1:1')
                    image.save(visual,'PNG');image.close()
                    return dict(visual_path=str(visual),sha256=digest(visual))
                received=self.call(billing_job,'image',settings,generate,cache_key='image:'+item['slot']+':'+vid)
                if not visual.is_file() or digest(visual)!=received['sha256']:
                    raise ValueError('已完成生图的本地文件缺失或校验失败，未自动重复提交')
                spec['use_generated_as_base'] = True
                spec['repaired_base'] = False
            elif new_visual or swapped_ref:
                # 首次生成或更换主图原图：直接使用高清原图满幅铺满（自动去除左上角品牌Logo；若原图本身含违禁词则先自动精准清除）
                from . import logo_clean
                item['status']='generating';self.save_item(rid,item)
                strip_logo = bool(run.get('strip_logo', True))
                with Image.open(reference) as opened:
                    orig_im = opened.convert('RGB')
                logo_removed = False
                if strip_logo:
                    cleaned_im, logo_removed, _lm, _linfo = logo_clean.remove_top_left_logo(
                        orig_im, settings=settings, use_ai=True
                    )
                    if logo_removed:
                        orig_im.close()
                        orig_im = cleaned_im
                hits = detail_check.scan(orig_im)
                if hits:
                    repaired, _method, _rem = detail_check.repair_compliance(orig_im, hits, settings=settings, use_ai=True)
                    repaired.save(visual, 'PNG'); repaired.close()
                    spec['repaired_base'] = True
                elif logo_removed:
                    orig_im.save(visual, 'PNG')
                    spec['repaired_base'] = True
                else:
                    shutil.copy2(reference, visual)
                    spec['repaired_base'] = False
                orig_im.close()
                spec['logo_removed'] = bool(logo_removed)
                spec['use_generated_as_base'] = False
            else:
                if not selected:raise ValueError('该项目还没有可编辑的版本')
                shutil.copy2(selected['visual_path'],visual)
            for key in ('title','subtitle','body'):
                if key in params:
                    value=params[key]
                    if key=='body' and isinstance(value,str):value=value.splitlines()
                    if not isinstance(value,(str,list)) or len(encode(value))>2500:raise ValueError('文案格式无效或过长')
                    spec[key]=value

        profile={**(run.get('profile') or {}),'style':(run.get('plan') or {}).get('style') or {}}
        styles={**(selected or {}).get('styles',{}),**(params.get('styles') or {})}
        if params.get('height') and not is_passthrough:
            spec['layout']={**spec.get('layout',{}),'height':params['height']}
        image,layout=design_render.render_item(run['product_snapshot'],profile,spec,visual,reference,styles)
        master=folder/'master.png';image.save(master,'PNG')
        target=folder/'成品.jpg'
        if target.exists():
            metadata=dict(path=str(target),sha256=digest(target),size=list(image.size),bytes=target.stat().st_size)
        else:
            metadata=design_render.save_item(image,target)
        image.close()
        with Image.open(metadata['path']) as encoded:
            qc=design_render.quality_check(encoded.convert('RGB'),reference,spec,layout,profile)
        version=dict(id=vid,run_id=rid,slot=item['slot'],created_at=now(),path=metadata['path'],url=self.url(metadata['path']),
                     visual_path=str(visual),reference_path=str(reference),master_path=str(master),
                     copy={k:spec.get(k,'') for k in ('title','subtitle','body')},styles=styles,layout=layout,qc=qc,
                     spec=spec,sha256=metadata['sha256'],size=metadata['size'],bytes=metadata['bytes'])
        item.update(current_version_id=vid,status='complete' if qc['status']=='pass' else 'review',spec=spec,error=None)
        item.pop('pending',None)
        # Immutable version and selected pointer are one recovery checkpoint.
        with self.conn() as c:
            c.execute('INSERT INTO design_versions VALUES(?,?,?,?,?)',(vid,rid,item['slot'],encode(version),version['created_at']))
            c.execute('UPDATE design_items SET document=? WHERE run_id=? AND slot=?',(encode({k:v for k,v in item.items() if k!='versions'}),rid,item['slot']))
        return version

    def assemble(self,run):
        from . import design_render
        entries=self.items(run['id']);chosen=[]
        for item in entries:
            version=next((v for v in item['versions'] if v['id']==item.get('current_version_id')),None)
            if not version:return self.update(run['id'],status='partial',stage='部分项目尚未完成',exports={})
            qc=version['qc']
            if not self.version_binding_ok(run,version):
                qc={**qc,'status':'fail','issues':[*(qc.get('issues') or []),dict(check='planned_reference_binding',severity='fail',message='历史版本展示的原图与该页策划引用不一致，请使用原视觉文件重新排版。')]}
            chosen.append({**item,'path':version['path'],'current_path':version['path'],'qc':qc})
        if any(i['qc']['status']!='pass' for i in chosen):
            return self.update(run['id'],status='review',stage='质检待复核，暂不导出',exports={},warnings=['存在未通过的商品或文字检查，请查看对应项目后修改。'])
        folder=self.out/'design'/run['id']/'exports'/uuid.uuid4().hex
        details=[dict(slot=i['slot'],path=i['path']) for i in chosen if i['kind']=='detail']
        result=design_render.compose_detail(details,folder/'详情页',run['output_count']) if details else {}
        exports=dict(files=[{**f,'url':self.url(f['path'])} for f in result.get('files',[])])
        if result.get('full_path'):exports['full_url']=self.url(result['full_path'])
        bundle=folder/'完整设计.zip'
        design_render.export_bundle(self.get(run['id']),chosen,result,bundle)
        exports['zip_url']=self.url(bundle)
        updated=self.update(run['id'],exports=exports,status='complete',stage='整套设计已完成',error=None,warnings=list((run.get('plan') or {}).get('warnings') or []))
        # 只保留当前最新一份导出包，自动清理同一任务之前重复拼屏残留的旧导出目录，防止单任务膨胀占盘
        exp_parent=self.out/'design'/run['id']/'exports'
        if exp_parent.is_dir():
            for old_dir in exp_parent.iterdir():
                if old_dir.is_dir() and old_dir.name != folder.name:
                    shutil.rmtree(old_dir, ignore_errors=True)
        return updated

    def execute(self,job,should_stop=None):
        from . import design_models
        run,settings=self._context(job['run_id']);rid=run['id'];params=json.loads(job['params'])
        settings['_design_call_observer']=self.provider_observer(job)
        def checkpoint():
            if should_stop and should_stop():raise YieldJob()
        try:
            checkpoint()
            if job['action'] in ('run','resume'):
                detail_assets = [a for a in run.get('asset_snapshot') or [] if a.get('kind') == 'detail']
                use_detail_passthrough = (run['mode'] in ('full', 'detail')) and len(detail_assets) > 0
                needs_ai_plan = (run['mode'] in ('full', 'main')) or (run['mode'] == 'detail' and not use_detail_passthrough)
                slots_mode = 'main' if (run['mode'] == 'main' or (run['mode'] == 'full' and use_detail_passthrough)) else 'full'

                if needs_ai_plan:
                    cover_id = int(run.get('cover_asset_id') or 0) or None
                    if not run['profile']:
                        self.update(rid,status='analyzing',stage='逐图理解真实商品素材')
                        profile=self.call(job,'vision',settings,lambda:design_models.build_profile(run['product_snapshot'],run['asset_snapshot'],self.data,settings,main_only_vision=use_detail_passthrough,cover_asset_id=cover_id))
                        run=self.update(rid,profile=profile)
                    checkpoint()
                    if not run['plan'] or not run['plan'].get('preflight_passed'):
                        self.update(rid,status='planning',stage='制定统一风格与主图文案方案' if slots_mode=='main' else '制定统一风格与逐项设计方案')
                        plan=self.call(job,'text',settings,lambda:self.prepare_plan(run,settings,slots_mode=slots_mode))
                        run=self.update(rid,plan=plan,preflight_issues=[],warnings=list(plan.get('warnings') or []))
                else:
                    if not run['profile']:
                        run=self.update(rid,profile=dict(schema_version=1,facts=[],asset_analysis=[],variants=[],scope=dict(composition_notice='原详情页违禁词合规直出')))
                    if not run['plan']:
                        run=self.update(rid,plan=dict(style=dict(name='原详情页合规直出',background='#F7F2EA',accent='#95734F',text='#342A24'),items=[],preflight_passed=True))

                existing={i['slot'] for i in self.items(rid)}
                for spec in (run.get('plan') or {}).get('items') or []:
                    if run['mode']!='full' and spec['kind']!=run['mode']:continue
                    if spec['kind']=='detail' and use_detail_passthrough:continue
                    if spec['slot'] not in existing:
                        self.save_item(rid,dict(slot=spec['slot'],kind=spec['kind'],role=spec['role'],spec=spec,
                                               visual_prompt=spec['visual_prompt'],status='queued',current_version_id=None))
                        existing.add(spec['slot'])

                if use_detail_passthrough:
                    for idx, asset in enumerate(detail_assets[:50], 1):
                        slot = f'D{idx}'
                        if slot not in existing:
                            dspec = dict(
                                slot=slot, kind='detail', role=f'详情页 {idx:02d}',
                                passthrough=True, overlay_copy=False,
                                reference_asset_ids=[asset['id']],
                                title='', subtitle='', body=[],
                                visual_prompt=f'供应商详情页 {idx:02d} 合规检查与满宽输出',
                            )
                            self.save_item(rid, dict(slot=slot, kind='detail', role=dspec['role'], spec=dspec,
                                                     visual_prompt=dspec['visual_prompt'], status='queued', current_version_id=None))
                            existing.add(slot)

                all_items = self.items(rid)
                total = len(all_items)
                done = sum(bool(i.get('current_version_id')) for i in all_items)
                run = self.update(rid, progress=dict(done=done, total=total))

                for item in all_items:
                    if item.get('current_version_id'):continue
                    checkpoint()
                    is_pt = bool((item.get('spec') or {}).get('passthrough'))
                    stage_verb = '合规检查 ' if is_pt else '排版生成 '
                    self.update(rid,status='generating',stage=stage_verb+item['slot']+' '+item['role'])
                    self.create_version(job,run,item,settings,new_visual=True)
                    done=sum(bool(i.get('current_version_id')) for i in self.items(rid))
                    self.update(rid,progress=dict(done=done,total=total))
            else:
                entries=self.items(rid)
                if job['action'] in ('edit','regenerate','select'):
                    item=next(i for i in entries if i['slot']==job['slot'])
                    if job['action']=='select':
                        version=next((v for v in item['versions'] if v['id']==params.get('version_id')),None)
                        if not version:raise ValueError('历史版本不属于该项目')
                        if not self.version_binding_ok(run,version):raise ValueError('该历史版本的原图引用未通过当前一致性检查，不能恢复为成品')
                        item.update(current_version_id=version['id'],spec=version['spec'],status='complete' if version['qc']['status']=='pass' else 'review');self.save_item(rid,item)
                    else:
                        self.update(rid,status='generating' if job['action']=='regenerate' else 'rendering',stage='处理 '+item['slot'])
                        self.create_version(job,run,item,settings,job['action']=='regenerate',params)
                elif job['action']=='assemble':
                    count=params['output_count']
                    if count in (3, 4, 5):
                        height={3:730,4:740,5:1050}[count]
                        for item in entries:
                            if item['kind']=='detail' and not (item.get('spec') or {}).get('passthrough'):
                                self.create_version(job,run,item,settings,False,dict(height=height))
                    run=self.update(rid,output_count=count)
            self.update(rid,status='assembling',stage='整理详情成品并打包')
            self.assemble(run)
            with self.conn() as c:c.execute("UPDATE design_jobs SET status='complete',lease=NULL WHERE id=?",(job['id'],))
        except YieldJob:
            self.update(rid,status='queued',stage='已保存进度，等待工作进程恢复')
            with self.conn() as c:c.execute("UPDATE design_jobs SET status='queued',owner=NULL,lease=NULL WHERE id=?",(job['id'],))
        except Exception as exc:
            status='unknown' if getattr(exc,'kind','')=='unknown' else 'failed'
            self.update(rid,status=status,stage='调用状态待核对' if status=='unknown' else '需要处理的问题',error=clean_error(exc))
            if job.get('slot'):
                entry=next((i for i in self.items(rid) if i['slot']==job['slot']),None)
                if entry:entry.update(status=status,error=clean_error(exc));self.save_item(rid,entry)
            with self.conn() as c:c.execute('UPDATE design_jobs SET status=?,error=?,lease=NULL WHERE id=?',(status,clean_error(exc),job['id']))


def register(app,data_dir,out_dir):
    engine=DesignEngine(data_dir,out_dir)
    app.extensions['design_engine']=engine

    def answer(fn):
        try:return jsonify(ok=True,**fn())
        except (ValueError,TypeError,ai_image.AIError) as exc:return jsonify(ok=False,error=str(exc)),400

    @app.get('/api/design/runs')
    def design_runs():
        pid = int(request.args.get('product_id') or 0)
        return answer(lambda:dict(runs=engine.list_runs(pid if pid > 0 else None)))

    @app.get('/api/design/assets')
    def design_assets_list():
        return answer(lambda:dict(assets=engine.list_design_assets(False), archived=engine.list_design_assets(True)))

    @app.post('/api/design/assets')
    def design_assets_upload():
        kind = request.form.get('kind', 'main')
        if kind not in ('main', 'detail'):
            return jsonify(ok=False, error='素材类型无效'), 400
        files = request.files.getlist('files')
        if not files:
            return jsonify(ok=False, error='没有收到图片文件'), 400
        allowed_ext = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.tif', '.tiff', '.jfif', '.avif'}
        folder = engine.data / 'uploads' / 'design'
        folder.mkdir(parents=True, exist_ok=True)
        saved, ids = [], []
        for f in files:
            ext = Path(f.filename or 'x.jpg').suffix.lower() or '.jpg'
            if ext not in allowed_ext:
                continue
            name = f'{kind}_{int(time.time()*1000)}_{len(saved)}{ext}'
            target = folder / name
            f.save(str(target))
            try:
                with Image.open(target) as im:
                    im.verify()
                sha = digest(target)
                rel = f'uploads/design/{name}'
                ids.append(engine.add_design_asset(kind, rel, sha))
                saved.append(rel)
            except Exception:
                try:
                    target.unlink()
                except Exception:
                    pass
                return jsonify(ok=False, error='上传的文件不是有效图片，请重新选择'), 400
        if not saved:
            return jsonify(ok=False, error='请选择有效的图片文件（jpg / png / webp）'), 400
        return jsonify(ok=True, paths=saved, ids=ids,
                       assets=engine.list_design_assets(False),
                       archived=engine.list_design_assets(True))

    @app.delete('/api/design/assets/<int:aid>')
    def design_assets_delete(aid):
        engine.delete_design_asset(aid)
        return jsonify(ok=True, assets=engine.list_design_assets(False),
                       archived=engine.list_design_assets(True))

    @app.post('/api/design/assets/<int:aid>/restore')
    def design_assets_restore(aid):
        engine.restore_design_asset(aid)
        return jsonify(ok=True, assets=engine.list_design_assets(False),
                       archived=engine.list_design_assets(True))

    @app.post('/api/design/assets/clear')
    def design_assets_clear():
        engine.clear_design_assets()
        return jsonify(ok=True, assets=engine.list_design_assets(False),
                       archived=engine.list_design_assets(True))

    @app.post('/api/design/assets/<int:aid>/cover')
    def design_assets_cover(aid):
        try:
            is_cover = engine.set_design_cover(aid)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(ok=True, is_cover=is_cover,
                       assets=engine.list_design_assets(False),
                       archived=engine.list_design_assets(True))

    @app.post('/api/design/runs')
    def design_start():
        return answer(lambda:dict(run=engine.submit(request.get_json(silent=True))))

    @app.get('/api/design/runs/<rid>')
    def design_read(rid):
        return answer(lambda:dict(run=engine.get(rid)))

    @app.post('/api/design/runs/<rid>/items/<slot>/<action>')
    def design_item_action(rid,slot,action):
        if action not in ('regenerate','edit','select'):return jsonify(ok=False,error='操作不存在'),404
        return answer(lambda:dict(run=engine.enqueue(rid,action,slot,request.get_json(silent=True))))

    @app.post('/api/design/runs/<rid>/assemble')
    def design_assemble(rid):
        return answer(lambda:dict(run=engine.enqueue(rid,'assemble',params=request.get_json(silent=True))))

    @app.post('/api/design/runs/<rid>/resume')
    def design_resume(rid):
        return answer(lambda:dict(run=engine.enqueue(rid,'resume',params=request.get_json(silent=True))))

    @app.get('/api/products/<int:pid>/archived-assets')
    def archived_assets(pid):
        with db.conn() as c:assets=[dict(r) for r in c.execute('SELECT * FROM assets WHERE product_id=? AND deleted_at IS NOT NULL',(pid,))]
        return jsonify(ok=True,assets=assets)

    @app.post('/api/assets/<int:aid>/restore')
    def restore_asset(aid):
        with db.conn() as c:c.execute('UPDATE assets SET deleted_at=NULL WHERE id=?',(aid,))
        return jsonify(ok=True)

    return engine
