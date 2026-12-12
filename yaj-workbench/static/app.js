/* 宜爱家 · 唯品会家纺工作台 —— 前端逻辑 */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

const TITLES = {
  dash: ['概览', '唯品会家纺上架前的编码、出图、导表一条龙'],
  sources: ['货源链接', '找家纺、找源头、91家纺商品链接统一收藏与查看'],
  new: ['新建商品', '填成本价自动算编码和价格，一行明细一个条码'],
  lib: ['商品库', '已建档的款号与明细'],
  design: ['AI 完整设计', '理解真实商品，统一风格，逐项设计、调整与下载'],
  imgcheck: ['违禁词查图', '上传已做好的主图或详情页，按已启用的词表检查并输出原版'],
  rules: ['违禁词管理', '维护商品文案、主图与详情页共用的违禁词表'],
  export: ['导出上架表', '生成商品资料表和定价清单表，每次下载一份成品表'],
  settings: ['设置', '品牌、定价规则和默认值'],
};

const S = { settings: {}, suppliers: [], products: [], categories: [], catPaths: [], catAliases: {}, stats: {} };
const DEF_SUBTITLE = '不易褪色不易起球';   // 副标题默认卖点（可在表单里改）
let skuRows = [];
let editingId = null;

/* ---------------------------------------------------------------- 工具 */
async function api(url, opts = {}) {
  const r = await fetch(url, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok || j.ok === false) {
    const error = new Error(j.error || ('请求失败 ' + r.status));
    error.status = r.status;
    error.category = j.category || j.error_kind || j.kind || '';
    throw error;
  }
  return j;
}
/* 打开文件 / 文件夹：本机跑交给系统打开，部署到服务器就改成浏览器下载 */
async function openPath(path) {
  if (!path) return;
  try {
    const j = await api('/api/open', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    });
    if (j.url) { window.open(j.url, '_blank'); return; }
    if (j.files) {
      if (!j.files.length) return toast('这个目录里还没有文件');
      j.files.slice(0, 3).forEach((f, i) => setTimeout(() => window.open(f.url, '_blank'), i * 400));
      if (j.files.length > 3) toast('目录里共 ' + j.files.length + ' 个文件，已打开最新的几个');
    }
  } catch (e) { toast(e.message, true); }
}

function toast(msg, isErr) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show' + (isErr ? ' err' : '');
  clearTimeout(t._h);
  t._h = setTimeout(() => (t.className = 'toast'), 2600);
}
const r2 = n => Math.round((Number(n) || 0) * 100) / 100;
const money = n => (Number(n) || 0).toFixed(2).replace(/\.00$/, '');
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function calcPrice(cost, cat) {
  const s = S.settings;
  const mult = Number(s.supply_multiplier ?? 2);       // 唯品价 = 成本 × 2      (表 O 列)
  const disc = Number(s.supply_discount ?? 0.6) || 0.6; // 市场价 = 唯品价 ÷ 0.6 (表 R 列)
  const rate = Number(s.activity_rate ?? 0.79);        // 活动价 = 唯品价 × 0.79 (表 P 列)
  const net = Number(s.net_rate ?? 0.7);               // 净利 = 活动价 × 0.7 - 成本 (表 Q 列)
  const supply = r2(Number(cost) * mult);              // 唯品价
  // 先 toFixed(6) 抹掉浮点误差，再按 Excel ROUND 的方式取整
  const raw = Number((supply / disc).toFixed(6));
  const market = (s.market_rounding === 'ceil') ? Math.ceil(raw) : Math.floor(raw + 0.5);
  const activity = r2(supply * rate);                  // 活动价
  const profit = r2(activity * net - cost);            // 净利 = 活动价 × 0.7 - 成本
  return { market, supply, activity, profit, discount: market ? supply / market : 0 };
}

/* 中文拼音首字母（前端预览用，后端用 pypinyin 精算） */
function initials(text) {
  if (!text) return '';
  return text;
}

/* ---------------------------------------------------------------- 文案合规
   极限词（最好/第一/100%）+ 功能宣称词（A类、抑菌、除螨、助眠…）一律不进文案。
   输入框失焦时问后端要净化结果，直接回写，旁边给一行提示。            */
const CW_TARGETS = ['#f_name', '#f_subtitle'];

function cwBox(el) {
  let box = el.parentNode.querySelector('.cwarn');
  if (!box) {
    box = document.createElement('div');
    box.className = 'cwarn';
    el.parentNode.insertBefore(box, el.nextSibling);
  }
  return box;
}

async function cwCheck(el) {
  const v = el.value;
  const box = cwBox(el);
  if (!v || !v.trim()) { box.textContent = ''; box.classList.remove('on'); return; }
  try {
    const j = await api('/api/compliance/check', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: v }),
    });
    if (el.value !== v) return;
    if (j.hits?.length || j.reviews?.length) {
      // 先回写净化结果（回写会触发 input 监听清空提示），再写提示，顺序不能反
      if (j.hits?.length && j.cleaned !== v) { el.value = j.cleaned; el.dispatchEvent(new Event('input')); }
      box.innerHTML = `⚠ ${esc(j.summary)}`;
      box.classList.add('on');
    } else {
      box.textContent = ''; box.classList.remove('on');
    }
  } catch (e) { /* 检测失败不挡用户 */ }
}

function bindCompliance() {
  CW_TARGETS.forEach(sel => {
    const el = $(sel);
    if (!el) return;
    cwBox(el);
    el.addEventListener('blur', () => cwCheck(el));
    el.addEventListener('input', () => {
      const b = cwBox(el);
      if (b.classList.contains('on')) { b.textContent = ''; b.classList.remove('on'); }
    });
  });
}

/* 后端返回的合规提示，拼进 toast */
function withWarn(msg, warnings) {
  if (!warnings || !warnings.length) return msg;
  return msg + ' · ' + warnings.join('；');
}

/* ---------------------------------------------------------------- 视图切换 */
function go(view) {
  $$('.view').forEach(v => v.classList.toggle('active', v.id === 'view-' + view));
  $$('.navi').forEach(a => a.classList.toggle('active', a.dataset.view === view));
  const [t, s] = TITLES[view] || ['', ''];
  $('#vtitle').textContent = t;
  $('#vsub').textContent = s;
  $('.main').scrollTop = 0;
  if (view === 'lib') renderLib();
  if (view === 'export') renderExport();
  if (view === 'settings') { fillSettings(); loadStorageStatus(); refreshSuppliers(); }
  if (view === 'design') { prepareDesignWorkspace(); loadStorageStatus(); }
  if (view === 'imgcheck') prepareImgCheckWorkspace();
  if (view === 'rules') {
    WordRules.load();
    if (window.innerWidth <= 640) $('.navi[data-view="rules"]').scrollIntoView({block:'nearest', inline:'center'});
    if (!location.hash) history.replaceState(history.state, '', '#rules');
  } else if (location.hash === '#rules') {
    history.replaceState(history.state, '', location.pathname + location.search);
  }
  if (view === 'dash') loadStorageStatus();
  if (view === 'sources') loadSourceLinks();
}

/* ---------------------------------------------------------------- 启动 */
async function boot() {
  try {
    const j = await api('/api/bootstrap');
    S.settings = j.settings; S.suppliers = j.suppliers; S.products = j.products;
  S.templateDir = j.template_dir || '';
    S.categories = j.categories; S.stats = j.stats; S.template = j.template;
    S.catPaths = j.category_paths || []; S.catAliases = j.category_aliases || {};
  } catch (e) {
    toast('读取数据失败：' + e.message, true);
  }
  fillSupplierSelect();
  renderStats();
  renderRecent();
  renderTplCard();
  fillTestDefaults();
  bindAll();
  bindCompliance();
  if (location.hash === '#rules') go('rules');
  loadStorageStatus();
  if (!skuRows.length) addSkuRow();
}

function renderStats() {
  const s = S.stats || {};
  const items = [
    ['款号数', s.products || 0], ['明细/SKU', s.skus || 0],
    ['供货商', s.suppliers || 0], ['素材图', s.assets || 0],
  ];
  $('#stats').innerHTML = items.map(([k, v]) => `<div class="stat"><b>${v}</b><span>${k}</span></div>`).join('');
}

function renderRecent() {
  const list = (S.products || []).slice(0, 6);
  if (!list.length) {
    $('#recent').innerHTML = `<div class="empty">还没有商品，从「新建商品」开始</div>`;
    return;
  }
  $('#recent').innerHTML = list.map(p => `
    <div class="rowview">
      <div class="rmain">
        <div class="rt">${esc(p.name || '(未命名)')}</div>
        <div class="rs">${esc(p.style_no)} · ${esc(p.supplier_name)} · ${p.sku_count} 条码 · 成本 ${money(p.min_cost)}</div>
      </div>
      <button class="btn" data-edit="${p.id}">编辑</button>
    </div>`).join('');
  $$('#recent [data-edit]').forEach(b => b.onclick = () => loadForEdit(b.dataset.edit));
}

function renderTplCard() {
  const p = S.template || '';
  $('#tplName').textContent = p ? p.split('\\').pop() : '未找到模板';
  $('#tplMeta').textContent = p ? p.replace(/\\[^\\]+$/, '') : '请把「宜爱家-批量新增商品资料-x.x.xls」放回目录';
}

function fillTestDefaults() {
  const s = S.settings;
  $('#f_category').value = s.default_category || '被芯';
  renderCatList();
  updateCatPath();
}

/* 唯品会「家纺布艺」类目：下拉只列类目名，不带上级和分类 ID */
function renderCatList() {
  const paths = S.catPaths || [];
  const opts = paths.length
    ? paths.map(c => `<option value="${esc(c.name)}"></option>`).join('')
    : (S.categories || []).map(c => `<option value="${esc(c)}"></option>`).join('');
  ['#catList', '#catList2'].forEach(sel => { const el = $(sel); if (el) el.innerHTML = opts; });
}

function normalizeCat(v) {
  const a = S.catAliases || {};
  return a[v] || v;
}

function updateCatPath() {
  const el = $('#catPath');
  if (!el) return;
  const v = $('#f_category').value.trim();
  const hit = (S.catPaths || []).find(x => x.name === v);
  // 对上类目就保持干净，只在不认识的时候提醒一句
  el.textContent = (v && !hit) ? '不在家纺类目表里，导出时按原样写入' : '';
}

function fillSupplierSelect() {
  const sel = $('#f_supplier');
  const delBtn = $('#btnDelSupplier');
  const cur = sel.value;
  if (!S.suppliers.length) {
    sel.innerHTML = `<option value="">（还没有供货商，点右边新增）</option>`;
    if (delBtn) delBtn.disabled = true;
    updateCodePreview();
    return;
  }
  sel.innerHTML = S.suppliers.map(s => `<option value="${s.id}">${esc(s.name)}（${esc(s.code)}）</option>`).join('');
  if (cur && S.suppliers.some(s => String(s.id) === String(cur))) sel.value = cur;
  if (delBtn) delBtn.disabled = false;
  updateCodePreview();
}

function addSkuRow(data) {
  skuRows.push(Object.assign({ color_name: '', spec: '', cost: '' }, data || {}));
  renderSkuTable();
}
function renderSkuTable() {
  const tb = $('#skuTable tbody');
  tb.innerHTML = skuRows.map((r, i) => {
    const knownCost = sourceCostKnown(r.cost);
    const c = calcPrice(knownCost ? Number(r.cost) : 0, $('#f_category').value);
    return `<tr data-i="${i}">
      <td><input data-k="color_name" value="${esc(r.color_name)}" placeholder="复古樱桃"></td>
      <td><input data-k="spec" value="${esc(r.spec)}" placeholder="1.5m床"></td>
      <td><input class="num" data-k="cost" type="number" step="0.1" value="${esc(r.cost ?? '')}" placeholder="${r._needs_cost_confirmation ? '待确认成本' : '51'}"></td>
      <td class="money">${knownCost ? money(c.supply) : '—'}</td>
      <td class="money">${knownCost ? money(c.activity) : '—'}</td>
      <td class="money">${knownCost ? money(c.profit) : '—'}</td>
      <td class="money">${knownCost ? c.market : '—'}</td>
      <td><span class="del" title="删除">×</span></td>
    </tr>`;
  }).join('');
  $$('#skuTable tbody tr').forEach(tr => {
    const i = +tr.dataset.i;
    $$('input', tr).forEach(inp => {
      inp.oninput = () => {
        skuRows[i][inp.dataset.k] = inp.value;
        const c = calcPrice(Number(skuRows[i].cost) || 0, $('#f_category').value);
        const tds = tr.querySelectorAll('td');
        const knownCost = sourceCostKnown(skuRows[i].cost);
        tds[3].textContent = knownCost ? money(c.supply) : '—';
        tds[4].textContent = knownCost ? money(c.activity) : '—';
        tds[5].textContent = knownCost ? money(c.profit) : '—';
        tds[6].textContent = knownCost ? c.market : '—';
        updateCalc();
      };
    });
    $('.del', tr).onclick = () => { skuRows.splice(i, 1); renderSkuTable(); };
  });
  updateCalc();
}

function updateCalc() {
  const costs = skuRows.map(r => Number(r.cost) || 0).filter(v => v > 0);
  if (!costs.length) {
    $('#calcBox').innerHTML = `<div class="hint">按上架表公式自动算：唯品价 = 成本 × 2，活动价 = 唯品价 × 0.79，净利润 = 活动价 × 0.7（平台扣点 30%）− 成本，市场价 = ROUND(唯品价 ÷ 0.6, 0)</div>`;
    return;
  }
  const lo = Math.min(...costs), hi = Math.max(...costs);
  const a = calcPrice(lo, $('#f_category').value), b = calcPrice(hi, $('#f_category').value);
  const off = x => x.discount ? (x.discount * 10).toFixed(2) + ' 折' : '—';
  $('#calcBox').innerHTML = `
    <div class="cline"><span>成本价</span><b>${money(lo)}${hi !== lo ? ' ~ ' + money(hi) : ''}</b></div>
    <div class="cline"><span>唯品价（成本 × 2）</span><b>${money(a.supply)}${hi !== lo ? ' ~ ' + money(b.supply) : ''}</b></div>
    <div class="cline"><span>活动价（唯品价 × 0.79）</span><b>${money(a.activity)}${hi !== lo ? ' ~ ' + money(b.activity) : ''}</b></div>
    <div class="cline"><span>市场价（唯品价 ÷ 0.6 取整）</span><b>${a.market}${hi !== lo ? ' ~ ' + b.market : ''}</b></div>
    <div class="cline"><span>实际折扣</span><b>${off(a)}${hi !== lo ? ' ~ ' + off(b) : ''}</b></div>
    <div class="cline total"><span>净利润（活动价 × 0.7 扣点30% − 成本）</span><b>${money(a.profit)}${hi !== lo ? ' ~ ' + money(b.profit) : ''}</b></div>`;
}

async function updateCodePreview() {
  const sid = $('#f_supplier').value;
  if (!sid) { $('#pv_style').textContent = 'YAJ—'; return; }
  try {
    const j = await api('/api/preview-code?supplier_id=' + sid);
    if (editingId) {
      const p = S.products.find(x => x.id == editingId);
      $('#pv_style').textContent = p ? p.style_no : j.style_no;
    } else {
      $('#pv_style').textContent = j.style_no;
    }
    $('#pv_barcode').textContent = j.barcode;
    const styleNow = editingId ? ((S.products.find(x => x.id == editingId) || {}).style_no || j.style_no) : j.style_no;
    const first = (skuRows.find(r => r.color_name) || {}).color_name;
    $('#pv_item').textContent = styleNow + '-' + (first ? '（' + first + '）首字母' : '（花色首字母）');
  } catch (e) { /* 预览失败不影响保存 */ }
}

async function saveProduct() {
  const sid = $('#f_supplier').value;
  if (!sid) return toast('先新增一个供货商', true);
  if (!$('#f_name').value.trim()) return toast('商品名称必填', true);
  if (!skuRows.length) return toast('至少加一行明细', true);
  const missingImportedCost = skuRows.findIndex(r => (r.color_name || r.spec) && r._needs_cost_confirmation && !sourceCostKnown(r.cost));
  if (missingImportedCost >= 0) return toast(`第 ${missingImportedCost + 1} 行成本未获取，请确认并填写后再保存`, true);
  const payload = {
    supplier_id: +sid,
    name: $('#f_name').value.trim(), subtitle: $('#f_subtitle').value.trim(),
    category: $('#f_category').value.trim(),
    tags: [],
    skus: skuRows.map(r => ({ color_name: r.color_name, spec: r.spec, cost: Number(r.cost) || 0 })),
  };
  $('#btnSaveProduct').disabled = true;
  try {
    const url = editingId ? '/api/products/' + editingId : '/api/products';
    const j = await api(url, {
      method: editingId ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    let msg = withWarn((editingId ? '已更新 ' : '已保存 ') + j.product.style_no + '，共 ' + j.product.skus.length + ' 个条码', j.warnings);
    if (!editingId) msg += '；请在 AI 完整设计中上传商品素材';
    toast(msg);
    S.products = (await api('/api/products')).products;
    S.stats.products = S.products.length;
    S.stats.skus = S.products.reduce((a, b) => a + (b.sku_count || 0), 0);
    renderStats(); renderRecent();
    editingId = null;
    clearForm();
    await openDesignWorkspace(j.product.id, false);
  } catch (e) {
    toast(e.message, true);
  } finally {
    $('#btnSaveProduct').disabled = false;
  }
}

function clearForm() {
  if ($('#btnEditFullDesign')) $('#btnEditFullDesign').hidden = true;
  ['#f_name']
    .forEach(s => { const el = $(s); if (el) el.value = ''; });
  $('#f_subtitle').value = DEF_SUBTITLE;   // 副标题给默认卖点
  skuRows = [];
  renderSkuTable();
  $('#saveMsg').textContent = '';
}

async function loadForEdit(pid) {
  try {
    const j = await api('/api/products/' + pid);
    const p = j.product;
    editingId = p.id;
    go('new');
    $('#f_supplier').value = p.supplier_id;
    $('#f_name').value = p.name; $('#f_subtitle').value = p.subtitle;
    $('#f_category').value = p.category || '';
    updateCatPath();
    skuRows = p.skus.map(s => ({ color_name: s.color_name, spec: s.spec, cost: s.cost }));
    renderSkuTable();
    $('#pv_style').textContent = p.style_no;
    $('#pv_item').textContent = p.skus[0] ? p.skus[0].item_no : '—';
    $('#pv_barcode').textContent = p.skus[0] ? p.skus[0].barcode : '—';
    $('#saveMsg').textContent = '正在编辑 ' + p.style_no + '（改花色/规格会沿用原条码）';
    if ($('#btnEditFullDesign')) $('#btnEditFullDesign').hidden = false;
  } catch (e) { toast(e.message, true); }
}

/* ---------------------------------------------------------------- 商品库 */
function renderLib() {
  const list = S.products || [];
  $('#libCount').textContent = list.length + ' 款';
  if (!list.length) { $('#libTable').innerHTML = `<div class="empty">还没有商品</div>`; return; }
  $('#libTable').innerHTML = `
  <div class="tablewrap"><table class="table">
    <thead><tr><th>款号</th><th>商品</th><th>类目</th><th>明细</th><th>成本</th><th style="min-width:330px">操作</th></tr></thead>
    <tbody>${list.map(p => `<tr>
      <td style="font-family:Consolas,monospace;font-weight:700">${esc(p.style_no)}</td>
      <td>${esc((p.name || '(未命名)').slice(0, 26))}</td>
      <td>${esc(p.category)}</td>
      <td>${p.sku_count}</td>
      <td class="money">${money(p.min_cost)}</td>
      <td>
        <button class="btn btn-primary" data-design="${p.id}">AI 一键完整设计</button>
        <button class="btn" data-e="${p.id}">编辑</button>
        <button class="btn" data-x="${p.id}">删除</button>
      </td></tr>`).join('')}</tbody></table></div>`;
  $$('#libTable [data-e]').forEach(b => b.onclick = () => loadForEdit(b.dataset.e));
  $$('#libTable [data-design]').forEach(b => b.onclick = () => openDesignWorkspace(+b.dataset.design, true));
  $$('#libTable [data-x]').forEach(b => b.onclick = async () => {
    if (!confirm('删除这个商品？明细和素材记录会一起删掉（图片文件保留）。')) return;
    await api('/api/products/' + b.dataset.x, { method: 'DELETE' });
    S.products = (await api('/api/products')).products;
    renderLib(); renderStats();
    toast('已删除');
  });
}

/* ---------------------------------------------------------------- 完整设计工作区 */
const DESIGN_RUN_STORAGE = 'yaj_selected_design_run_v1';
const DE = { runId: '', run: null, runs: [], epoch: 0, timer: null, loadedRuns: false,
  submitting: false, mutating: false, uncertain: false, uncertainTarget: null, editor: null, request: null,
  assets: [], archivedAssets: [], assetsLoading: false, assetsMutating: false, assetsRead: 0,
  assetsNotice: '', assetsError: false };
const DESIGN_MAIN_ROLES = ['商品主视觉', '核心卖点', '花型展示', '面料与可见细节', '卧室场景'];
const DESIGN_DETAIL_ROLES = ['品牌与商品首屏', '核心特点', '花型与配色', '原图纹理', '可见细节', '套件组成', '规格尺寸', '卧室搭配', '洗护或选购说明'];
const DESIGN_STATUS = { queued: '排队中', analyzing: '理解商品中', understanding: '理解商品中',
  planning: '策划内容中', generating: '生成视觉中', rendering: '排版中', qc: '检查质量中',
  assembling: '拼接成品中', running: '处理中', complete: '已完成', completed: '已完成',
  partial: '部分完成', failed: '失败', unknown: '完成状态未知', needs_review: '待复核',
  review: '待复核', cancelled: '已取消', ready: '已就绪', pending: '等待处理', skipped: '本次未设计', stale: '待更新' };
function designBusy(run) {
  return !!run && !['complete', 'completed', 'partial', 'failed', 'unknown', 'needs_review', 'review', 'cancelled'].includes(run.status);
}
function designLabel(status) { return DESIGN_STATUS[status] || status || '等待开始'; }
function designText(value) {
  if (value == null) return '';
  if (typeof value === 'string' || typeof value === 'number') return String(value);
  if (Array.isArray(value)) return value.map(designText).filter(Boolean).join('；');
  if (value.color_name) return `${value.color_name}${value.specs?.length ? '：' + designText(value.specs) : ''}`;
  if (value.caption || value.pattern || value.visible_texture) return [value.caption, value.pattern, value.visible_texture, designText(value.visible_details)].filter(Boolean).join('；');
  return String(value.message || value.reason || value.description || value.value || value.name || value.label || '');
}
function designTime(value) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
}
function designScope(scope) {
  if (!scope || typeof scope !== 'object') return designText(scope);
  const skuCount = Array.isArray(scope.sku_ids) ? scope.sku_ids.length : 0;
  if (!skuCount && !scope.representative_color_name) {
    return [`参考原图 #${scope.representative_asset_id || '待确认'}`, '按上传原图自由设计（未绑定商品档案）'].join(' · ');
  }
  return [`参考原图 #${scope.representative_asset_id || '待确认'}`,
    scope.representative_color_name ? '代表花色：' + scope.representative_color_name : '图片与 SKU 花色名称的对应尚未确认',
    scope.composition ? '本次规格范围：' + scope.composition : '',
    skuCount ? '适用 ' + skuCount + ' 条商品规格' : '',
    scope.composition_notice || ''].filter(Boolean).join(' · ');
}
function renderDesignAssets() {
  const busy = DE.assetsLoading || DE.assetsMutating || DE.submitting;
  const mainList = DE.assets.filter(asset => asset.kind === 'main');
  const detailList = DE.assets.filter(asset => asset.kind === 'detail');
  const coverAsset = mainList.find(asset => asset.is_cover);
  for (const [kind, list] of [['main', mainList], ['detail', detailList]]) {
    $('#de_' + kind + '_assets').innerHTML = list.map(asset => {
      const isCover = kind === 'main' && !!asset.is_cover;
      return `<div class="design-material${isCover ? ' is-cover' : ''}">${isCover ? '<span class="design-cover-badge">首图</span>' : ''}<a href="/media/${esc(asset.path)}" target="_blank" rel="noopener"><img src="/thumb/${esc(asset.path)}" alt="${kind === 'main' ? '产品原图' : '供应商详情图'}" loading="lazy"></a>${kind === 'main' ? `<button class="btn btn-cover" type="button" data-cover-design-asset="${Number(asset.id)}" ${busy ? 'disabled' : ''}>${isCover ? '★ 已设首图' : '设为首图'}</button>` : ''}<button class="btn btn-ghost" type="button" data-remove-design-asset="${Number(asset.id)}" ${busy ? 'disabled' : ''}>移除</button></div>`;
    }).join('');
  }
  $('#de_archived_panel').hidden = !DE.archivedAssets.length;
  $('#de_archived_assets').innerHTML = DE.archivedAssets.map(asset => `<div class="design-archived-item"><img src="/thumb/${esc(asset.path)}" alt="已移除的素材" loading="lazy"><span>${asset.kind === 'detail' ? '供应商详情图' : '产品原图'}</span><button class="btn" type="button" data-restore-design-asset="${Number(asset.id)}" ${busy ? 'disabled' : ''}>恢复</button></div>`).join('');
  $$('#de_uploads input').forEach(input => { input.disabled = busy; });
  $$('#de_uploads .up').forEach(label => { label.classList.toggle('disabled', busy); });
  $('#btnRefreshDesignAssets').disabled = busy;
  if ($('#btnClearDesignAssets')) {
    $('#btnClearDesignAssets').hidden = !DE.assets.length;
    $('#btnClearDesignAssets').disabled = busy;
  }
  const status = $('#de_asset_status');
  status.classList.toggle('error', DE.assetsError);
  const coverTip = coverAsset
    ? `已锁定首图（M1），其余 4 张主图将由模型从剩下 ${Math.max(0, mainList.length - 1)} 张产品原图中自动挑选不同角度设计文案。`
    : (mainList.length > 1 ? '提示：可在「产品原图」中任选一张好看的角度图点击「设为首图」，剩下 4 张将由模型自动挑选。' : '');
  status.textContent = DE.assetsNotice || (DE.assetsLoading ? '正在读取素材…'
    : DE.assets.length ? `已上传 ${DE.assets.length} 张素材（产品原图 ${mainList.length} 张、供应商详情图 ${detailList.length} 张）。${coverTip}`
      : '无需保存商品，直接上传产品原图或供应商详情图即可开始 AI 完整设计。');
}
async function loadDesignAssets(epoch = DE.epoch) {
  if (epoch !== DE.epoch) return false;
  const sequence = ++DE.assetsRead;
  DE.assetsLoading = true; DE.assetsNotice = ''; DE.assetsError = false;
  renderDesignWorkspace();
  try {
    const j = await api('/api/design/assets', { cache: 'no-store' });
    if (epoch !== DE.epoch || sequence !== DE.assetsRead) return false;
    DE.assets = (j.assets || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.archivedAssets = (j.archived || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.assetsError = false;
  } catch (error) {
    if (epoch !== DE.epoch || sequence !== DE.assetsRead) return false;
    DE.assetsError = true;
    DE.assetsNotice = '读取素材失败，请点击刷新素材重试。' + error.message;
  } finally {
    if (epoch === DE.epoch && sequence === DE.assetsRead) {
      DE.assetsLoading = false;
      renderDesignWorkspace();
    }
  }
  return !DE.assetsError;
}
async function uploadDesignAssets(files, kind) {
  const epoch = DE.epoch;
  if (DE.assetsLoading || DE.assetsMutating || DE.submitting || !['main', 'detail'].includes(kind)) return;
  const list = [...(files || [])].filter(file => file && ((file.type || '').startsWith('image/') || /\.(jpe?g|png|webp|bmp|gif|jfif|avif|tiff?)$/i.test(file.name || '')));
  if (!list.length) return toast('请选择图片文件（jpg / png / webp）', true);
  const body = new FormData(); body.append('kind', kind);
  list.forEach(file => body.append('files', file));
  DE.assetsMutating = true; DE.assetsError = false; DE.assetsNotice = '正在上传素材…';
  renderDesignWorkspace();
  try {
    const result = await api('/api/design/assets', { method: 'POST', body });
    if (epoch !== DE.epoch) return;
    DE.assets = (result.assets || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.archivedAssets = (result.archived || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.assetsNotice = `已上传 ${(result.paths || []).length} 张素材，可继续上传或直接开始设计。`;
  } catch (error) {
    if (epoch !== DE.epoch) return;
    DE.assetsError = true;
    DE.assetsNotice = '上传失败：' + error.message;
  } finally {
    if (epoch === DE.epoch) { DE.assetsMutating = false; renderDesignWorkspace(); }
  }
}
async function changeDesignAsset(assetId, restore = false) {
  const epoch = DE.epoch;
  const list = restore ? DE.archivedAssets : DE.assets;
  if (DE.assetsLoading || DE.assetsMutating || DE.submitting || !list.some(asset => asset.id === assetId)) return;
  DE.assetsMutating = true; DE.assetsError = false; DE.assetsNotice = restore ? '正在恢复素材…' : '正在移除素材…';
  renderDesignWorkspace();
  try {
    const result = await api('/api/design/assets/' + assetId + (restore ? '/restore' : ''), { method: restore ? 'POST' : 'DELETE' });
    if (epoch !== DE.epoch) return;
    DE.assets = (result.assets || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.archivedAssets = (result.archived || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.assetsNotice = restore ? '素材已恢复。' : '素材已移除，可在下方恢复。';
  } catch (error) {
    if (epoch !== DE.epoch) return;
    DE.assetsError = true;
    DE.assetsNotice = '素材操作失败：' + error.message;
  } finally {
    if (epoch === DE.epoch) { DE.assetsMutating = false; renderDesignWorkspace(); }
  }
}
async function clearDesignAssets() {
  const epoch = DE.epoch;
  if (!DE.assets.length || DE.assetsLoading || DE.assetsMutating || DE.submitting) return;
  if (!confirm('清空当前已上传的全部素材？（清空后仍可在下方「查看已移除的素材」中恢复）')) return;
  DE.assetsMutating = true; DE.assetsError = false; DE.assetsNotice = '正在清空素材…';
  renderDesignWorkspace();
  try {
    const result = await api('/api/design/assets/clear', { method: 'POST' });
    if (epoch !== DE.epoch) return;
    DE.assets = (result.assets || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.archivedAssets = (result.archived || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.assetsNotice = '当前素材已清空，可直接上传新商品的图片。';
  } catch (error) {
    if (epoch !== DE.epoch) return;
    DE.assetsError = true;
    DE.assetsNotice = '清空素材失败：' + error.message;
  } finally {
    if (epoch === DE.epoch) { DE.assetsMutating = false; renderDesignWorkspace(); }
  }
}
async function setDesignCover(assetId) {
  const epoch = DE.epoch;
  if (DE.assetsLoading || DE.assetsMutating || DE.submitting) return;
  DE.assetsMutating = true; DE.assetsError = false;
  renderDesignWorkspace();
  try {
    const result = await api('/api/design/assets/' + assetId + '/cover', { method: 'POST' });
    if (epoch !== DE.epoch) return;
    DE.assets = (result.assets || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.archivedAssets = (result.archived || []).filter(asset => ['main', 'detail'].includes(asset.kind));
    DE.assetsNotice = result.is_cover
      ? '已设为首图（M1），发起设计时其余 4 张主图将由模型自动从其它角度原图中挑选。'
      : '已取消指定首图，5 张主图将全部由模型自动挑选。';
  } catch (error) {
    if (epoch !== DE.epoch) return;
    DE.assetsError = true;
    DE.assetsNotice = '设置首图失败：' + error.message;
  } finally {
    if (epoch === DE.epoch) { DE.assetsMutating = false; renderDesignWorkspace(); }
  }
}
function bindDesignAssets() {
  $('#btnRefreshDesignAssets').onclick = () => loadDesignAssets();
  if ($('#btnClearDesignAssets')) $('#btnClearDesignAssets').onclick = clearDesignAssets;
  $('#view-design').addEventListener('click', event => {
    const cover = event.target.closest('[data-cover-design-asset]');
    const remove = event.target.closest('[data-remove-design-asset]');
    const restore = event.target.closest('[data-restore-design-asset]');
    if (cover) setDesignCover(+cover.dataset.coverDesignAsset);
    if (remove) changeDesignAsset(+remove.dataset.removeDesignAsset);
    if (restore) changeDesignAsset(+restore.dataset.restoreDesignAsset, true);
  });
  $$('#de_uploads .up').forEach(label => {
    const input = $('input', label);
    input.onchange = () => { const files = [...input.files]; input.value = ''; uploadDesignAssets(files, label.dataset.kind); };
    label.addEventListener('dragover', event => { event.preventDefault(); if (!input.disabled) label.classList.add('drag'); });
    label.addEventListener('dragleave', () => label.classList.remove('drag'));
    label.addEventListener('drop', event => {
      event.preventDefault(); label.classList.remove('drag');
      if (!input.disabled) uploadDesignAssets(event.dataTransfer.files, label.dataset.kind);
    });
  });
}
function designVersion(item) {
  const versions = item?.versions || [];
  return versions.find(v => String(v.id) === String(item.current_version_id)) || versions[versions.length - 1] || null;
}
function designMediaUrl(value) {
  return typeof value === 'string' && (/^\/(?!\/)/.test(value) || /^https?:\/\//i.test(value)) ? value : '';
}
function rememberDesignRun() {
  try { if (DE.runId) localStorage.setItem(DESIGN_RUN_STORAGE, DE.runId); } catch (_) {}
}
function designNotice(message = '', error = false) {
  const el = $('#de_submit_status');
  el.hidden = !message; el.textContent = message;
  el.classList.toggle('error', error);
}
async function loadDesignHistory(epoch = DE.epoch, preferLatest = false) {
  try {
    const j = await api('/api/design/runs', { cache: 'no-store' });
    if (epoch !== DE.epoch) return;
    DE.runs = j.runs || [];
    DE.loadedRuns = true;
    const latest = DE.runs.find(designBusy) || DE.runs[0];
    const target = preferLatest ? latest : (DE.runId ? DE.runs.find(r => r.id === DE.runId) || latest : latest);
    renderDesignHistory();
    if (target && (!DE.run || DE.run.id !== target.id)) {
      DE.runId = target.id;
      await loadDesignRun(target.id, epoch);
    } else { DE.uncertain = false; renderDesignWorkspace(); }
  } catch (e) {
    if (epoch === DE.epoch) {
      DE.uncertain = true;
      designNotice('读取设计历史失败：' + e.message + '，请点击刷新进度重试。', true);
      renderDesignWorkspace();
    }
  }
}
async function prepareDesignWorkspace() {
  const epoch = DE.epoch;
  loadDesignAssets(epoch);
  await loadDesignHistory(epoch, !DE.loadedRuns);
}
async function openDesignWorkspace(_pid, _start = false) {
  go('design');
}
function renderDesignHistory() {
  const select = $('#de_history');
  select.innerHTML = DE.runs.map(run => `<option value="${esc(run.id)}">${esc(designLabel(run.status))} · ${esc(designTime(run.created_at) || run.id.slice(0, 12))}${run.label ? ' · ' + esc(run.label) : ''}${run.mode ? ' · ' + esc(({ full: '完整设计', main: '主图', detail: '详情' })[run.mode] || '') : ''}</option>`).join('') || '<option value="">尚无设计任务</option>';
  if (DE.runId) select.value = DE.runId;
}
function scheduleDesignRunPoll() {
  clearTimeout(DE.timer);
  if (designBusy(DE.run)) DE.timer = setTimeout(() => loadDesignRun(DE.runId, DE.epoch), 2200);
}
async function loadDesignRun(id, epoch = DE.epoch) {
  if (!id) return;
  try {
    const j = await api('/api/design/runs/' + encodeURIComponent(id));
    if (epoch !== DE.epoch || (DE.runId && DE.runId !== id)) return;
    const run = j.run;
    if (!run) throw new Error('设计任务不存在');
    DE.runId = run.id; DE.run = run;
    if (!DE.uncertainTarget || DE.uncertainTarget.runId === id) {
      DE.uncertain = false; DE.uncertainTarget = null;
    }
    const index = DE.runs.findIndex(r => r.id === run.id);
    if (index >= 0) DE.runs[index] = { ...DE.runs[index], ...run }; else DE.runs.unshift(run);
    rememberDesignRun(); renderDesignWorkspace(); scheduleDesignRunPoll();
    return true;
  } catch (e) {
    if (epoch !== DE.epoch) return;
    designNotice('进度暂时无法读取：' + e.message + '。点击刷新进度继续查询，任务不会重新提交。', true);
    if (designBusy(DE.run)) DE.timer = setTimeout(() => loadDesignRun(id, epoch), 6500);
    return false;
  }
}
async function refreshDesignRun() {
  designNotice();
  if (DE.uncertainTarget) DE.runId = DE.uncertainTarget.runId;
  if (DE.runId) return loadDesignRun(DE.runId);
  const pending = DE.request, epoch = DE.epoch;
  try {
    const j = await api('/api/design/runs', { cache: 'no-store' });
    if (epoch !== DE.epoch) return;
    DE.runs = j.runs || [];
    const existing = pending ? DE.runs.find(r => r.request_id === pending.request_id) || DE.runs.find(designBusy) : DE.runs.find(designBusy) || DE.runs[0];
    if (existing) { DE.runId = existing.id; DE.uncertain = false; await loadDesignRun(existing.id, epoch); }
    else if (DE.uncertain && pending) designNotice('尚未查到本次任务。请稍后再次刷新；确认状态前不会重复生成。', true);
    else { DE.uncertain = false; renderDesignWorkspace(); }
  } catch (e) { if (epoch === DE.epoch) designNotice(e.message, true); }
}
async function startDesignRun(retry = false) {
  if (!DE.assets.length) return toast('请先上传至少一张产品原图或供应商详情图', true);
  if (DE.uncertainTarget) return designNotice('上次操作的结果尚未确认，请先刷新进度；不会重新提交该操作。', true);
  if (DE.submitting || (DE.uncertain && retry !== true)) return;
  if (designBusy(DE.run)) return designNotice('当前设计任务正在进行，可在下方查看进度。');
  const epoch = DE.epoch;
  const rawCount = Number($('#de_output_count').value);
  const outputCount = [0, 3, 4, 5].includes(rawCount) ? rawCount : 0;
  const coverAsset = DE.assets.find(a => a.kind === 'main' && a.is_cover);
  const stripLogo = $('#de_strip_logo') ? !!$('#de_strip_logo').checked : true;
  const payload = retry === true && DE.request ? DE.request : { product_id: 0, mode: $('#de_mode').value || 'full', advanced: $('#de_advanced').value.trim(),
    output_count: outputCount, cover_asset_id: coverAsset ? Number(coverAsset.id) : 0, strip_logo: stripLogo, request_id: crypto.randomUUID() };
  DE.submitting = true; DE.request = payload; renderDesignWorkspace();
  designNotice('正在提交设计，系统将自动理解全部原图并规划整套内容…');
  try {
    const j = await api('/api/design/runs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    if (epoch !== DE.epoch) return;
    if (!j.run?.id) throw new Error('服务没有返回任务编号');
    DE.runId = j.run.id; DE.run = j.run; DE.uncertain = false;
    DE.runs.unshift(j.run); rememberDesignRun(); designNotice();
    await loadDesignRun(j.run.id, epoch);
  } catch (e) {
    if (epoch !== DE.epoch) return;
    if (e.status && e.status < 500) designNotice(e.message + '。请检查上传的素材及「设置」中的视觉理解、文案和生图配置。', true);
    else { DE.uncertain = true; designNotice('提交响应中断，任务可能已创建。请刷新进度确认，系统不会重复提交。', true); await refreshDesignRun(); }
  } finally { DE.submitting = false; if (epoch === DE.epoch) renderDesignWorkspace(); }
}
function designQc(qc) {
  if (!qc) return { label: '待检查', status: 'pending', issues: [] };
  const status = typeof qc === 'string' ? qc : qc.status || qc.result || (qc.passed === true ? 'pass' : 'review');
  const labels = { pass: '检查通过', passed: '检查通过', ok: '检查通过', fail: '检查未通过', failed: '检查未通过', review: '需复核', needs_review: '需复核', pending: '待检查' };
  return { status, label: labels[status] || designLabel(status), issues: typeof qc === 'object' ? qc.issues || qc.warnings || qc.reasons || [] : [] };
}
function designSlotNum(slot) {
  const m = /(\d+)$/.exec(String(slot || ''));
  return m ? Number(m[1]) : 0;
}
function designCards(kind) {
  const items = (DE.run?.items || []).filter(i => i.kind === kind).sort((a, b) => designSlotNum(a.slot) - designSlotNum(b.slot));
  const roles = kind === 'main' ? DESIGN_MAIN_ROLES : DESIGN_DETAIL_ROLES;
  const list = items.length ? items : roles.map((role, idx) => ({ _placeholder: true, slot: (kind === 'main' ? 'M' : 'D') + (idx + 1), role }));
  return list.map((entry, index) => {
    const item = entry._placeholder ? null : entry;
    const version = designVersion(item), qc = designQc(version?.qc || item?.qc);
    const slot = entry.slot || (kind === 'main' ? 'M' : 'D') + (index + 1);
    const role = entry.role || roles[index] || (kind === 'detail' ? `详情页 ${String(index + 1).padStart(2, '0')}` : `主图 ${index + 1}`);
    const url = designMediaUrl(version?.url || version?.preview_url || item?.url);
    const copy = version?.copy || item?.copy || {};
    const comp = version?.spec?.compliance || item?.spec?.compliance || version?.layout?.compliance || null;
    const isPassthrough = !!(version?.spec?.passthrough || item?.spec?.passthrough);
    const busy = DE.submitting || DE.uncertain || DE.mutating || designBusy(DE.run);
    const selected = item?.current_version_id;
    let copyHtml = '';
    if (isPassthrough && comp) {
      const hitDetail = (comp.hits || []).map(h => `${h.text} → ${h.clean || '已消除'}`).join('；');
      copyHtml = `<strong>${esc(comp.summary || '原详情页满宽直出')}</strong><span>${esc(hitDetail || (copy.title ? '叠加文案：' + copy.title : '保留原图满宽画面，无留白'))}</span>`;
    } else {
      copyHtml = `<strong>${esc(copy.title || '')}</strong><span>${esc(copy.subtitle || copy.sub || '')}</span>`;
    }
    return `<article class="design-item" data-design-slot="${esc(slot)}"><div class="design-item-heading"><b>${esc(slot)} · ${esc(role)}</b><span class="design-state">${esc(designLabel(item?.status))}</span></div><div class="design-item-image ${kind === 'detail' ? 'portrait' : ''}">${url ? `<a href="${esc(url)}" target="_blank" rel="noopener"><img src="${esc(url)}" alt="${esc(role)}" loading="lazy"></a>` : `<div class="ph">${item ? esc(designLabel(item.status)) : (kind === 'detail' ? '上传供应商详情图后将自动查违禁词并满宽直出' : '系统自动策划满幅主图')}</div>`}</div><div class="design-item-copy">${copyHtml}</div><div class="design-qc ${esc(qc.status)}">${esc(qc.label)}${qc.issues?.length ? ' · ' + esc(designText(qc.issues)) : ''}</div>${item?.error ? `<div class="design-item-error">${esc(designText(item.error))}</div>` : ''}<div class="design-item-actions"><button class="btn" data-de-action="edit" data-slot="${esc(slot)}" ${!version || busy ? 'disabled' : ''}>${isPassthrough ? '叠加/改文案' : '换图 / 改文案'}</button><button class="btn" data-de-action="regenerate" data-slot="${esc(slot)}" ${!item || busy ? 'disabled' : ''}>${isPassthrough ? 'AI 重修这张' : 'AI 重做这张'}</button></div>${item?.versions?.length ? `<details class="design-versions"><summary>历史版本 · ${item.versions.length} 个</summary><div class="design-version-row"><select class="input" data-version-slot="${esc(slot)}">${item.versions.map((v, n) => `<option value="${esc(v.id)}" ${String(v.id) === String(selected || version?.id) ? 'selected' : ''}>版本 ${n + 1}${String(v.id) === String(selected || version?.id) ? ' · 当前' : ''} · ${esc(designQc(v.qc).label)}</option>`).join('')}</select><button class="btn" data-de-action="select" data-slot="${esc(slot)}" ${busy ? 'disabled' : ''}>恢复</button></div></details>` : ''}</article>`;
  }).join('');
}
function renderDesignProfile() {
  const run = DE.run || {}, profile = run.profile || {}, plan = run.plan || {};
  const facts = profile.facts || profile.verified_facts || [];
  const unknowns = profile.unknowns || profile.unknown_fields || [];
  const scope = profile.scope || profile.selected_scope || run.scope;
  const style = run.style || plan.style || profile.style || {};
  const factLabels = { name: '商品名称', category: '商品类目', fabric: '已登记材质', craft: '已登记工艺', sku_specs: '花色与规格', visible_features: '原图可见特征' };
  const rows = Array.isArray(facts) ? facts.filter(Boolean).map(f => `<tr><td>${esc(f.label || factLabels[f.field] || f.field || f.key || '商品信息')}</td><td>${esc(designText(f.value ?? f.text ?? f))}</td><td>${esc(f.source === 'original_asset' ? '原始图片 ' + designText(f.asset_ids || []) : /^db\.skus/.test(f.source || '') ? '商品规格登记' : /^db\.products/.test(f.source || '') ? '商品档案' : designText(f.source || f.evidence || f.sources))}</td></tr>`).join('') : Object.entries(facts).map(([k, v]) => `<tr><td>${esc(factLabels[k] || k)}</td><td>${esc(designText(v))}</td><td></td></tr>`).join('');
  const scopeText = designScope(scope), palette = Array.isArray(style.palette) ? style.palette : [];
  $('#de_profile').innerHTML = `<div class="design-profile-grid"><div><h3>本次设计范围</h3><p>${esc(scopeText || profile.summary || profile.name || profile.product_name || '系统正在结合原图与商品规格确认设计范围。')}</p><h3>已确认信息</h3>${rows ? `<div class="tablewrap"><table class="table"><thead><tr><th>信息</th><th>内容</th><th>依据</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="hint">画像完成后展示事实与原图依据。</p>'}${unknowns.length ? `<p class="design-notice">待确认：${esc(designText(unknowns))}。未确认信息不会作为宣传事实。</p>` : ''}</div><div><h3>视觉风格</h3><p>${esc(typeof style === 'string' ? style : style.name || style.summary || style.direction || '统一配色与版式正在规划。')}</p>${palette.length ? `<div class="design-palette">${palette.filter(c => /^#[0-9a-f]{6}$/i.test(typeof c === 'string' ? c : c?.hex || '')).map(c => `<span style="background:${typeof c === 'string' ? c : c.hex}"></span>`).join('')}</div>` : ''}<p class="hint">每个版本保留独立文案、样式和检查结果。恢复旧版不会覆盖其他版本。</p></div></div>`;
}
function renderDesignExports() {
  const exports = DE.run?.exports || {}, links = [];
  const zip = designMediaUrl(exports.zip_url), full = designMediaUrl(exports.full_url);
  if (zip) links.push(`<a class="btn btn-primary" href="${esc(zip)}" download>下载整套成品 ZIP</a>`);
  if (full) links.push(`<a class="btn" href="${esc(full)}" target="_blank" rel="noopener">查看完整详情长图</a>`);
  const files = exports.files || [];
  $('#de_exports').innerHTML = links.length || files.length ? `<div class="design-toolbar">${links.join('')}</div><div class="design-output-thumbs">${files.map((f, i) => { const url = designMediaUrl(typeof f === 'string' ? f : f.url); return url ? `<a href="${esc(url)}" target="_blank" rel="noopener"><img src="${esc(url)}" alt="详情成品 ${i + 1}" loading="lazy"><span>${esc(f.name || `详情成品 ${i + 1}`)}</span></a>` : ''; }).join('')}</div><p class="hint">完整长图用于预览；上架请使用拆分后的详情成品。下载前请查看各项检查结果。</p>` : '<div class="hint">成品完成后可在这里下载整套 ZIP，查看详情成品与完整长图。</div>';
}
function renderDesignWorkspace() {
  renderDesignAssets();
  const run = DE.run, busy = DE.submitting || DE.uncertain || DE.mutating || designBusy(run);
  $('#btnStartDesign').disabled = !DE.assets.length || !!busy;
  $('#btnRetryDesignSubmit').hidden = !DE.uncertain || !!DE.uncertainTarget || !DE.request || DE.submitting;
  $('#btnStartDesign').textContent = DE.submitting ? '正在提交…' : designBusy(run) ? '设计正在进行…' : DE.uncertain ? '请先刷新确认任务状态' : '开始 AI 完整设计';
  $('#btnAssembleDesign').disabled = !run || !!busy || !(run.items || []).some(i => i.kind === 'detail' && designVersion(i));
  $('#de_resume_actions').hidden = !run || !['failed', 'partial'].includes(run.status);
  $('#btnResumeDesign').disabled = !!busy;
  $('#btnSaveDesignItem').disabled = !!busy;
  $('#de_history').disabled = DE.submitting || DE.mutating || !!DE.uncertainTarget;
  $('#de_run_panel').hidden = !run;
  renderDesignHistory();
  if (run) {
    const done = Number(run.progress?.done) || 0, total = Number(run.progress?.total) || (run.items || []).length || 14;
    const product = run.product_id ? S.products.find(p => p.id === +run.product_id) : null;
    $('#de_run_title').textContent = product?.style_no || run.profile?.style_no || run.plan?.style?.name || 'AI 完整设计';
    $('#de_run_meta').textContent = `${designLabel(run.stage || run.status)} · ${designTime(run.created_at)}`;
    $('#de_run_state').textContent = designLabel(run.status);
    $('#de_progress_fill').style.width = Math.min(100, Math.max(0, done / total * 100)) + '%';
    $('#de_progress_text').textContent = `${done} / ${total} 项 · ${designLabel(run.stage || run.status)}`;
    const warnings = [...(Array.isArray(run.warnings) ? run.warnings : []), ...(run.error ? [run.error] : [])];
    const preflight = Array.isArray(run.preflight_issues) ? run.preflight_issues : [];
    $('#de_run_issues').innerHTML = warnings.length || preflight.length ? `<div class="design-notice ${run.error ? 'error' : ''}">${warnings.map(w => `<p>${esc(designText(w))}</p>`).join('')}${preflight.length ? `<details><summary>免费预检详情 · ${preflight.length} 项</summary>${preflight.map(issue => `<p><b>${esc(issue.slot || '计划')}</b>：${esc(designText(issue.issues || issue.error || issue))}</p>`).join('')}</details>` : ''}${/视觉|vision|配置|模型|key/i.test(designText(run.error)) ? '<button class="btn" data-design-settings>前往模型设置</button>' : ''}</div>` : '';
    renderDesignProfile();
    for (const kind of ['main', 'detail']) {
      const items = (run.items || []).filter(i => i.kind === kind);
      const doneCnt = items.filter(i => designVersion(i)).length;
      const fixedCnt = kind === 'detail' ? items.filter(i => (i.spec?.compliance?.status) === 'fixed').length : 0;
      const suffix = fixedCnt ? `（其中 ${fixedCnt} 张已自动修正违禁词）` : '';
      $(`#de_${kind}_count`).textContent = items.length ? `${doneCnt} / ${items.length} 张已出图${suffix}` : run.mode && run.mode !== 'full' && run.mode !== kind ? '本次未设计' : '等待自动策划';
    }
  } else { $('#de_main_count').textContent = '等待开始'; $('#de_detail_count').textContent = '等待开始'; }
  $('#de_main_items').innerHTML = designCards('main');
  $('#de_detail_items').innerHTML = designCards('detail');
  renderDesignExports();
}
async function designMutation(path, body, message) {
  if (!DE.runId || DE.submitting || DE.uncertain || DE.mutating || designBusy(DE.run)) return false;
  const epoch = DE.epoch, id = DE.runId;
  rememberDesignRun();
  DE.mutating = true; renderDesignWorkspace(); designNotice(message);
  try {
    const j = await api('/api/design/runs/' + encodeURIComponent(id) + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (epoch !== DE.epoch || id !== DE.runId) return false;
    if (j.run) DE.run = j.run;
    designNotice(); await loadDesignRun(id, epoch); return true;
  } catch (e) {
    if (epoch !== DE.epoch || id !== DE.runId) return false;
    // A lost response may hide an accepted paid mutation. A matching read is
    // the only way to release this guard; never create a fresh retry UUID.
    DE.uncertain = true; DE.uncertainTarget = { runId: id };
    if (e.status && e.status < 500) {
      const refreshed = await loadDesignRun(id, epoch);
      designNotice(e.message + (refreshed ? '。已刷新到最新版本，请确认后再操作。' : '。请先刷新进度确认最新版本。'), true);
    } else designNotice(e.message + '。操作可能已提交，请先刷新进度确认结果；确认前不会再次提交。', true);
    return false;
  }
  finally { DE.mutating = false; if (epoch === DE.epoch) renderDesignWorkspace(); }
}
function openDesignEditor(slot) {
  if (DE.submitting || DE.uncertain || DE.mutating || designBusy(DE.run)) return;
  const item = (DE.run?.items || []).find(i => i.slot === slot), version = designVersion(item);
  if (!version) return;
  const curRefId = Number((version.spec?.reference_asset_ids || item.spec?.reference_asset_ids || [])[0] || 0);
  DE.editor = { runId: DE.runId, slot, versionId: version.id, kind: item.kind, referenceAssetId: curRefId };
  const copy = version.copy || item.copy || {}, styles = version.styles || item.styles || {};
  $('#de_editor_title').textContent = (item.kind === 'main' ? '换图 / 改文案 · ' : '编辑 · ') + (item.role || slot);
  const mainAssets = DE.assets.filter(a => a.kind === 'main');
  const refWrap = $('#de_edit_ref_wrap'), refGrid = $('#de_edit_ref_grid');
  if (refWrap && refGrid) {
    const showPicker = item.kind === 'main' && mainAssets.length > 1;
    refWrap.hidden = !showPicker;
    refGrid.innerHTML = showPicker ? mainAssets.map(a => `<button type="button" class="design-ref-opt${Number(a.id) === curRefId ? ' selected' : ''}" data-pick-ref="${Number(a.id)}" title="选择此角度原图"><img src="/thumb/${esc(a.path)}" alt="原图 ${Number(a.id)}"></button>`).join('') : '';
  }
  $('#de_edit_title').value = copy.title || '';
  $('#de_edit_subtitle').value = copy.subtitle || copy.sub || '';
  $('#de_edit_body').value = Array.isArray(copy.body) ? copy.body.join('\n') : copy.body || '';
  $('#de_edit_title_font').value = styles.title_font || 'sans_bold';
  $('#de_edit_sub_font').value = styles.sub_font || 'sans';
  $('#de_edit_title_color').value = /^#[0-9a-f]{6}$/i.test(styles.title_color || '') ? styles.title_color : '#30271f';
  $('#de_edit_sub_color').value = /^#[0-9a-f]{6}$/i.test(styles.sub_color || '') ? styles.sub_color : '#6b6055';
  const url = designMediaUrl(version.url || version.preview_url);
  $('#de_editor_preview').innerHTML = url ? `<a href="${esc(url)}" target="_blank" rel="noopener"><img src="${esc(url)}" alt="当前设计版本"></a>` : '';
  $('#de_editor_status').textContent = '';
  $('#de_item_editor').hidden = false; $('#de_edit_title').focus();
}
function closeDesignEditor() { DE.editor = null; if ($('#de_item_editor')) $('#de_item_editor').hidden = true; }
async function saveDesignEditor() {
  const editor = DE.editor;
  if (!editor || editor.runId !== DE.runId) return closeDesignEditor();
  const button = $('#btnSaveDesignItem'); button.disabled = true;
  $('#de_editor_status').textContent = '正在更新画面与预览…';
  const body = { title: $('#de_edit_title').value, subtitle: $('#de_edit_subtitle').value,
    body: $('#de_edit_body').value, version_id: editor.versionId,
    styles: { title_font: $('#de_edit_title_font').value, sub_font: $('#de_edit_sub_font').value,
      title_color: $('#de_edit_title_color').value, sub_color: $('#de_edit_sub_color').value } };
  if (editor.kind === 'main' && editor.referenceAssetId) body.reference_asset_id = editor.referenceAssetId;
  try {
    const saved = await designMutation('/items/' + encodeURIComponent(editor.slot) + '/edit', body, '正在更新满幅画面与成品…');
    if (saved && DE.editor === editor) { closeDesignEditor(); toast('已保存新版本并更新整套成品，原版本仍在历史中'); }
    else if (DE.editor === editor) $('#de_editor_status').textContent = '未能保存，请查看工作区提示后重试。';
  } finally { button.disabled = !!(DE.submitting || DE.uncertain || DE.mutating || designBusy(DE.run)); }
}
async function handleDesignItemAction(event) {
  const button = event.target.closest('[data-de-action]');
  if (!button || button.disabled || DE.submitting || DE.uncertain || DE.mutating || designBusy(DE.run)) return;
  const slot = button.dataset.slot, path = '/items/' + encodeURIComponent(slot);
  if (button.dataset.deAction === 'edit') return openDesignEditor(slot);
  if (button.dataset.deAction === 'regenerate') {
    const item = (DE.run?.items || []).find(i => i.slot === slot);
    return designMutation(path + '/regenerate', { request_id: crypto.randomUUID(), version_id: item?.current_version_id || null, advanced: $('#de_advanced').value.trim() }, '已提交单项重做，其余设计保持当前版本…');
  }
  if (button.dataset.deAction === 'select') {
    const article = button.closest('[data-design-slot]'), versionId = article.querySelector('[data-version-slot]').value;
    return designMutation(path + '/select', { version_id: versionId }, '正在恢复选中版本并更新成品…');
  }
}
function bindDesignEngine() {
  $('#de_history').onchange = () => { clearTimeout(DE.timer); DE.runId = $('#de_history').value; closeDesignEditor(); loadDesignRun(DE.runId); };
  $('#btnStartDesign').onclick = startDesignRun;
  $('#btnRetryDesignSubmit').onclick = () => startDesignRun(true);
  $('#btnRefreshDesign').onclick = refreshDesignRun;
  $('#btnResumeDesign').onclick = () => designMutation('/resume', { request_id: crypto.randomUUID() }, '正在继续未完成项目，保留已完成图片与调用结果…');
  $('#btnAssembleDesign').onclick = () => {
    const rawCount = Number($('#de_output_count').value);
    designMutation('/assemble', { output_count: [0, 3, 4, 5].includes(rawCount) ? rawCount : 0 }, '正在按当前版本重新整理成品，不调用生图模型…');
  };
  $('#de_main_items').onclick = handleDesignItemAction; $('#de_detail_items').onclick = handleDesignItemAction;
  $('#btnCloseDesignEditor').onclick = closeDesignEditor; $('#btnSaveDesignItem').onclick = saveDesignEditor;
  if ($('#de_edit_ref_grid')) {
    $('#de_edit_ref_grid').onclick = event => {
      const btn = event.target.closest('[data-pick-ref]');
      if (!btn || !DE.editor) return;
      const aid = Number(btn.dataset.pickRef);
      DE.editor.referenceAssetId = aid;
      $$('#de_edit_ref_grid .design-ref-opt').forEach(el => el.classList.toggle('selected', Number(el.dataset.pickRef) === aid));
    };
  }
  $('#de_item_editor').onclick = event => { if (event.target.id === 'de_item_editor') closeDesignEditor(); };
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeDesignEditor(); });
  $('#de_run_issues').onclick = event => { if (event.target.closest('[data-design-settings]')) go('settings'); };
  if ($('#btnEditFullDesign')) $('#btnEditFullDesign').onclick = () => openDesignWorkspace(editingId, false);
  bindDesignAssets();
  renderDesignWorkspace();
  loadDesignAssets(DE.epoch);
  loadDesignHistory(DE.epoch, true);
}

/* ---------------------------------------------------------------- 导出 */
function renderExport() {
  const list = S.products || [];
  if (!list.length) { $('#exportList').innerHTML = `<div class="empty">还没有商品</div>`; return; }
  $('#exportList').innerHTML = `<div class="tablewrap"><table class="table">
    <thead><tr><th style="width:40px"></th><th>款号</th><th>商品</th><th>类目</th><th>条码数</th></tr></thead>
    <tbody>${list.map(p => `<tr>
      <td><input type="checkbox" class="e-pick" value="${p.id}" checked style="accent-color:#235390"></td>
      <td style="font-family:Consolas,monospace">${esc(p.style_no)}</td>
      <td>${esc((p.name || '').slice(0, 30))}</td>
      <td>${esc(p.category)}</td><td>${p.sku_count}</td></tr>`).join('')}</tbody></table></div>`;
}

/* 定价清单表：条形码 / 销售价 / 扣点 / 币种 / 市场价，扣点币种用默认值 */
async function doExportPricing() {
  const ids = $$('.e-pick:checked').map(i => +i.value);
  if (!ids.length) return toast('至少勾选一个商品', true);
  const btn = $('#btnExportPricing');
  btn.disabled = true; btn.textContent = '写入中…';
  try {
    const j = await api('/api/export/pricing', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids }),
    });
    $('#exportResult').innerHTML = `
      <div class="rbox">
        <div class="rl">定价清单已生成（${j.rows} 行 · ${j.columns} 列）</div>
        <div class="rf">${esc(j.filename || '')}</div>
        <div class="rl">每次只下载本次生成的成品表。</div>
        <button class="btn btn-primary" id="btnOpenXlsx">下载定价清单表</button>
      </div>
      ${j.warnings && j.warnings.length ? `<div class="rwarn"><b>提醒：</b><ul>${j.warnings.map(w => `<li>${esc(w)}</li>`).join('')}</ul></div>` : ''}`;
    $('#btnOpenXlsx').onclick = () => openPath(j.path);
    toast('已写出 ' + j.rows + ' 行定价');
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.textContent = '生成定价清单表'; }
}

async function doExport() {
  const ids = $$('.e-pick:checked').map(i => +i.value);
  if (!ids.length) return toast('至少勾选一个商品', true);
  const btn = $('#btnExport');
  btn.disabled = true; btn.textContent = '写入中…';
  try {
    const j = await api('/api/export', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids }),
    });
    $('#exportResult').innerHTML = `
      <div class="rbox">
        <div class="rl">商品资料表已生成（${j.rows} 行 · ${j.columns} 列）</div>
        <div class="rf">${esc(j.filename || '')}</div>
        <div class="rl">每次只下载本次生成的成品表。</div>
        <button class="btn btn-primary" id="btnOpenXls">下载商品资料表</button>
      </div>
      ${j.warnings && j.warnings.length ? `<div class="rwarn"><b>提醒：</b><ul>${j.warnings.map(w => `<li>${esc(w)}</li>`).join('')}</ul></div>` : ''}`;
    $('#btnOpenXls').onclick = () => openPath(j.path);
    toast('已写出 ' + j.rows + ' 行');
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.textContent = '生成商品资料表'; }
}

/* ---------------------------------------------------------------- 文案体检 */
async function auditAll() {
  const box = $('#auditResult');
  box.innerHTML = `<div class="hint">检查中…</div>`;
  try {
    const j = await api('/api/compliance/audit');
    if (!j.report.length) {
      box.innerHTML = `<div class="rok">✓ ${j.total} 个商品均未命中当前启用的违禁词规则。</div>`;
      return;
    }
    box.innerHTML = `<div class="rwarn"><b>${j.affected} / ${j.total} 个商品有待处理或需核实的表述</b><ul>
      ${j.report.map(r => {
        const ws = [...new Set(r.hits.map(h => h.word))];
        const changes = ws.length ? '待处理「' + ws.map(esc).join('、') + '」' : '';
        const review = r.reviews?.length ? '仅提醒「' + r.reviews.map(h => esc(h.word)).join('、') + '」' : '';
        return `<li><b>${esc(r.style_no)}</b> ${esc(r.name || '')} — ${[changes,review].filter(Boolean).join(' · ')}</li>`;
      }).join('')}</ul></div>`;
  } catch (e) { box.innerHTML = `<div class="rwarn">体检失败：${esc(e.message)}</div>`; }
}

async function cleanAll() {
  if (!confirm('按当前规则批量修改商品文案？仅提醒的词会保留。\n不动款号、条码和价格。处理后名称为空的商品会跳过。')) return;
  const btn = $('#btnCleanAll');
  btn.disabled = true; btn.textContent = '净化中…';
  try {
    const j = await api('/api/compliance/clean-all', { method: 'POST' });
    S.products = (await api('/api/products')).products;
    renderLib(); renderExport(); renderRecent();
    toast(j.fixed || j.skipped?.length ? `已净化 ${j.fixed} 个商品${j.words.length ? '：' + j.words.slice(0, 8).join('、') : ''}` : '没有需要净化的文案');
    await auditAll();
    if (j.skipped?.length) {
      const info = document.createElement('div');
      info.className = 'rwarn';
      info.textContent = `以下 ${j.skipped.length} 个商品处理后名称会变空，已跳过，请手动改名。款号为 ${j.skipped.join('、')}`;
      $('#auditResult').prepend(info);
    }
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.textContent = '一键净化全部商品'; }
}

/* ---------------------------------------------------------------- 设置 */
function fillSettings() {
  const s = S.settings;
  $('#s_brand').value = s.brand_name || '';
  $('#s_prefix').value = s.brand_prefix || '';
  $('#s_slogan').value = s.brand_slogan || '';
  $('#s_cat').value = s.default_category || '';
  $('#s_mult').value = s.supply_multiplier ?? 2;
  $('#s_discount').value = s.supply_discount ?? 0.6;
  $('#s_activity').value = s.activity_rate ?? 0.79;
  $('#s_net').value = s.net_rate ?? 0.7;
  $('#s_wt').value = s.default_weight_kg ?? 0.5;
  $('#s_pl').value = s.default_pack_l ?? 700;
  $('#s_pw').value = s.default_pack_w ?? 460;
  $('#s_ph').value = s.default_pack_h ?? 400;
  $('#s_pwt').value = s.default_pack_weight ?? 3000;
  $('#s_pdisc').value = s.pricing_discount ?? 30;
  $('#s_pcur').value = s.pricing_currency || 'CNY';
  $('#s_rounding').value = s.market_rounding === 'ceil' ? 'ceil' : 'round';
  updatePricePreview();
  $('#s_wash').value = s.default_wash || '';
  $('#s_ai_base').value = s.ai_base || 'https://dashscope.aliyuncs.com/compatible-mode/v1';
  $('#s_ai_key').value = s.ai_key || '';
  $('#s_ai_model').value = s.ai_model || 'qwen-image-3.0';
  const aiReady = !!(s.ai_base && (s.ai_key || s.ai_key_configured) && s.ai_model);
  $('#aiMsg').textContent = aiReady
    ? `已配置（${s.ai_model}）· 用于 AI 完整设计`
    : '只校验地址和 Key，不消耗生图额度';
  loadAIModels();
  $('#s_text_base').value = s.text_base || 'https://dashscope.aliyuncs.com/compatible-mode/v1';
  $('#s_text_key').value = s.text_key || '';
  $('#s_text_model').value = s.text_model || 'qwen3.7-plus';
  $('#s_vision_base').value = s.design_vision_base || 'https://dashscope.aliyuncs.com/compatible-mode/v1';
  $('#s_vision_key').value = '';
  $('#s_vision_model').value = s.design_vision_model || 'qwen3-vl-plus';
  $('#s_vision_protocol').value = s.design_vision_api || 'chat';
  $('#s_vision_key').placeholder = s.design_vision_key_configured ? '已配置，留空保留现有 Key' : '填写有图片理解权限的 Key';
  $('#s_ai_key').placeholder = s.ai_key_configured ? '已配置，留空保留现有 Key' : 'sk-...';
  $('#s_text_key').placeholder = s.text_key_configured ? '已配置，留空保留现有 Key' : 'sk-...';
  const visionReady = !!(s.design_vision_base && (s.design_vision_key || s.design_vision_key_configured) && s.design_vision_model);
  if ($('#visionMsg')) $('#visionMsg').textContent = visionReady
    ? `已配置（${s.design_vision_model}）· 用于商品图片理解`
    : '用极小测试图核验图片理解能力';
  loadVisionModels();
  const textReady = !!(s.text_base && (s.text_key || s.text_key_configured) && s.text_model);
  $('#textMsg').textContent = textReady
    ? `已配置（${s.text_model}）· 用于设计规划与自动编写文案`
    : '会真调一次，只写一小段字，消耗极小';
  loadTextModels();
  if ($('#s_storage_auto')) $('#s_storage_auto').checked = s.storage_auto_clean !== false;
  if ($('#s_storage_warn')) $('#s_storage_warn').value = s.storage_warn_pct ?? 80;
  if ($('#s_storage_target')) $('#s_storage_target').value = s.storage_target_pct ?? 70;
  if ($('#s_storage_reserve')) $('#s_storage_reserve').value = s.storage_reserve_gb ?? 6;
  if ($('#s_storage_keep')) $('#s_storage_keep').value = s.storage_keep_latest_runs ?? 3;
  renderSupplierList();
}

function renderSupplierList() {
  const list = S.suppliers || [];
  if ($('#supplierCount')) $('#supplierCount').textContent = list.length ? `共 ${list.length} 家` : '';
  const box = $('#supplierList');
  if (!box) return;
  box.innerHTML = list.map(x => {
    const cnt = Number(x.product_count) || 0;
    const locked = cnt > 0;
    const tip = locked ? `该供货商下还有 ${cnt} 款商品，请先在商品库删除对应商品后再删` : `删除供货商「${x.name}」`;
    return `<div class="rowview"><div class="rmain"><div class="rt">${esc(x.name)}</div>
      <div class="rs">简称 ${esc(x.code)} · ${cnt} 款</div></div>
      <button class="btn btn-danger-ghost${locked ? ' is-locked' : ''}" type="button" data-del-supplier="${x.id}" title="${esc(tip)}">删除</button></div>`;
  }).join('') || `<div class="empty">还没有供货商</div>`;
  $$('#supplierList [data-del-supplier]').forEach(btn => {
    btn.onclick = () => deleteSupplier(Number(btn.dataset.delSupplier));
  });
}

/* 网关真实模型列表，填到 datalist 里省得手打错 */
async function loadAIModels(force = false) {
  const dl = $('#aiModelList');
  if (!dl || (dl.dataset.loaded && !force)) return;
  try {
    const j = await api('/api/ai/models');
    const names = (j.models || []).filter(n => /qwen-image|wan2|wanx|image|dall|flux|seedream/i.test(n));
    names.sort((a, b) => (a.startsWith('qwen-image') ? 0 : 1) - (b.startsWith('qwen-image') ? 0 : 1) || a.localeCompare(b));
    dl.innerHTML = (names.length ? names : (j.models || []))
      .map(n => `<option value="${esc(n)}"></option>`).join('');
    dl.dataset.loaded = '1';
  } catch (_) { /* 拉不到就手填，不挡流程 */ }
}

async function loadVisionModels(force = false) {
  const dl = $('#visionModelList');
  if (!dl || (dl.dataset.loaded && !force)) return;
  try {
    const j = await api('/api/ai/vision/models');
    const names = (j.models || []).filter(n => /vl|omni|qwen3\.[5678]|qwen4|vision|gpt-4o/i.test(n));
    names.sort((a, b) => (a.includes('-vl-') ? 0 : 1) - (b.includes('-vl-') ? 0 : 1) || a.localeCompare(b));
    dl.innerHTML = (names.length ? names : (j.models || []))
      .map(n => `<option value="${esc(n)}"></option>`).join('');
    dl.dataset.loaded = '1';
  } catch (_) { /* 拉不到就手填 */ }
}

/* 文案模型：模型列表 + 测试 */
async function loadTextModels(force = false) {
  const dl = $('#textModelList');
  if (!dl || (dl.dataset.loaded && !force)) return;
  try {
    const j = await api('/api/ai/text/models');
    dl.innerHTML = (j.models || []).map(n => `<option value="${esc(n)}"></option>`).join('');
    dl.dataset.loaded = '1';
  } catch (_) { /* 拉不到就手填 */ }
}

async function testVision() {
  const base = $('#s_vision_base').value.trim();
  const key = $('#s_vision_key').value.trim();
  const model = $('#s_vision_model').value.trim();
  const proto = $('#s_vision_protocol').value;
  if (!base) return toast('先填视觉 API 地址', true);
  if (!key && !S.settings.design_vision_key_configured) return toast('先填视觉 API Key', true);
  if (!model) return toast('先填视觉模型名', true);
  const btn = $('#btnTestVision'), msg = $('#visionMsg');
  btn.disabled = true; btn.textContent = '测试中…';
  msg.style.color = ''; msg.textContent = '正在测试图片理解…';
  try {
    const j = await api('/api/ai/vision/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base, key, model, api: proto }),
    });
    msg.textContent = j.msg;
    msg.style.color = j.passed ? 'var(--ok)' : 'var(--danger)';
    toast(j.passed ? '视觉模型正常' : '视觉测试失败，看提示', !j.passed);
  } catch (e) { msg.textContent = e.message; msg.style.color = 'var(--danger)'; }
  finally { btn.disabled = false; btn.textContent = '测试视觉'; }
}

async function testText() {
  const base = $('#s_text_base').value.trim();
  const key = $('#s_text_key').value.trim();
  const model = $('#s_text_model').value.trim();
  if (!base) return toast('先填 API 地址', true);
  if (!key && !S.settings.text_key_configured) return toast('先填 API Key', true);
  if (!model) return toast('先填模型名', true);
  const btn = $('#btnTestText'), msg = $('#textMsg');
  btn.disabled = true; btn.textContent = '测试中…';
  msg.style.color = ''; msg.textContent = '正在调模型…';
  try {
    const j = await api('/api/ai/text/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base, key, model }),
    });
    msg.textContent = j.msg;
    msg.style.color = j.passed ? 'var(--ok)' : 'var(--danger)';
    toast(j.passed ? '连接正常' : '测试失败，看提示', !j.passed);
  } catch (e) { msg.textContent = e.message; msg.style.color = 'var(--danger)'; }
  finally { btn.disabled = false; btn.textContent = '测试一下'; }
}

async function testAI() {
  const base = $('#s_ai_base').value.trim(), key = $('#s_ai_key').value.trim();
  if (!base) return toast('先填 API 地址', true);
  if (!key && !S.settings.ai_key_configured) return toast('先填 API Key', true);
  const btn = $('#btnTestAI'), msg = $('#aiMsg');
  btn.disabled = true; btn.textContent = '测试中…';
  msg.style.color = ''; msg.textContent = '正在连接…';
  try {
    const j = await api('/api/ai/test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ai_base: base, ai_key: key, ai_model: $('#s_ai_model').value.trim() }),
    });
    msg.textContent = j.msg;
    msg.style.color = j.passed ? 'var(--ok)' : 'var(--danger)';
    toast(j.passed ? '连接正常' : '连接有问题', !j.passed);
  } catch (e) {
    msg.textContent = e.message; msg.style.color = 'var(--danger, #B4342B)';
  } finally { btn.disabled = false; btn.textContent = '测试连接'; }
}

/* 定价规则实时预览：用成本 100 演一遍，确认倒推对不对 */
function updatePricePreview() {
  const s = S.settings || {};
  const mult = +$('#s_mult').value || 2;
  const disc = +$('#s_discount').value || 0.6;
  const rate = +$('#s_activity').value || 0.79;
  const net = +$('#s_net').value || 0.7;
  const ceil = $('#s_rounding').value === 'ceil';
  const demo = [51, 100, 52];
  $('#pricePreview').innerHTML = demo.map(c => {
    const supply = r2(c * mult);
    const raw = Number((supply / disc).toFixed(6));
    const market = ceil ? Math.ceil(raw) : Math.floor(raw + 0.5);
    const act = r2(supply * rate);
    const profit = r2(act * net - c);
    const off = market ? (supply / market * 10).toFixed(2) : '0';
    return `成本 ${c} → 唯品价 <b>${money(supply)}</b> → 活动价 <b>${money(act)}</b> → 净利 <b>${money(profit)}</b> → 市场价 <b>${market}</b>（实际 ${off} 折）`;
  }).join('<br>') + `<br><span style="opacity:.7">与上架表公式一致：唯品价 = 成本 × ${mult}，活动价 = 唯品价 × ${rate}，净利 = 活动价 × ${net}（扣点 ${((1-net)*100).toFixed(0)}%）− 成本，市场价 = ROUND(唯品价 ÷ ${disc}, 0)</span>`;
}

async function saveSettings() {
  try {
    const j = await api('/api/settings', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        brand_name: $('#s_brand').value.trim(), brand_prefix: $('#s_prefix').value.trim().toUpperCase(),
        brand_slogan: $('#s_slogan').value.trim(),
        default_category: normalizeCat($('#s_cat').value.trim()),
        supply_multiplier: +$('#s_mult').value, supply_discount: +$('#s_discount').value,
        pricing_discount: +$('#s_pdisc').value || 30,
        pricing_currency: ($('#s_pcur').value || 'CNY').trim().toUpperCase(),
        activity_rate: +$('#s_activity').value, net_rate: +$('#s_net').value,
        market_rounding: $('#s_rounding').value,
        default_weight_kg: +$('#s_wt').value || 0.5,
        default_pack_l: +$('#s_pl').value || 700, default_pack_w: +$('#s_pw').value || 460,
        default_pack_h: +$('#s_ph').value || 400, default_pack_weight: +$('#s_pwt').value || 3000,
        default_wash: $('#s_wash').value,
        ai_base: $('#s_ai_base').value.trim(), ai_key: $('#s_ai_key').value.trim(),
        ai_model: $('#s_ai_model').value.trim(),
        text_base: $('#s_text_base').value.trim(), text_key: $('#s_text_key').value.trim(),
        text_model: $('#s_text_model').value.trim(),
        design_vision_base: $('#s_vision_base').value.trim(), design_vision_key: $('#s_vision_key').value.trim(),
        design_vision_model: $('#s_vision_model').value.trim(), design_vision_api: $('#s_vision_protocol').value,
        storage_auto_clean: $('#s_storage_auto') ? !!$('#s_storage_auto').checked : true,
        storage_warn_pct: $('#s_storage_warn') ? (+$('#s_storage_warn').value || 80) : 80,
        storage_target_pct: $('#s_storage_target') ? (+$('#s_storage_target').value || 70) : 70,
        storage_reserve_gb: $('#s_storage_reserve') ? (+$('#s_storage_reserve').value || 6) : 6,
        storage_keep_latest_runs: $('#s_storage_keep') ? (+$('#s_storage_keep').value || 3) : 3,
      }),
    });
    S.settings = j.settings;
    $('#setMsg').textContent = '已保存';
    fillSettings();
    loadStorageStatus();
    loadAIModels(true); loadVisionModels(true); loadTextModels(true);
    renderSkuTable();
    toast('设置已保存');
  } catch (e) { toast(e.message, true); }
}

/* ---------------------------------------------------------------- 供货商弹窗 */
function openSupplierModal() {
  $('#modalTitle').textContent = '新增供货商';
  $('#modalBody').innerHTML = `
    <div class="field"><label>供货商名称</label>
      <input id="ns_name" class="input" placeholder="例如：如一 / 南通叠石桥家纺"></div>
    <div class="field" style="margin-top:12px"><label>简称（留空自动取拼音首字母）</label>
      <input id="ns_code" class="input" placeholder="RY"></div>
    <div class="hint" style="margin-top:8px">款号会用这个简称，如 YAJ-RY-1；定了之后不要随便改。</div>`;
  $('#modal').classList.add('show');
  setTimeout(() => $('#ns_name').focus(), 50);
}
async function submitSupplier() {
  const name = $('#ns_name').value.trim();
  if (!name) return toast('名称必填', true);
  try {
    const j = await api('/api/suppliers', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, code: $('#ns_code').value.trim() }),
    });
    if (Array.isArray(j.suppliers)) {
      S.suppliers = j.suppliers;
    } else {
      S.suppliers.push(Object.assign({ product_count: 0 }, j.supplier));
    }
    S.stats = Object.assign({}, S.stats, { suppliers: S.suppliers.length });
    fillSupplierSelect();
    $('#f_supplier').value = j.supplier.id;
    updateCodePreview();
    renderStats();
    renderSupplierList();
    $('#modal').classList.remove('show');
    toast('已添加供货商 ' + j.supplier.name + '（' + j.supplier.code + '）');
    fillSettings();
  } catch (e) { toast(e.message, true); }
}

async function refreshSuppliers() {
  try {
    const j = await api('/api/suppliers', { cache: 'no-store' });
    if (Array.isArray(j.suppliers)) {
      S.suppliers = j.suppliers;
      S.stats = Object.assign({}, S.stats, { suppliers: S.suppliers.length });
      fillSupplierSelect();
      renderSupplierList();
      renderStats();
    }
  } catch (_) {}
}

async function deleteSupplier(sid) {
  const sup = (S.suppliers || []).find(x => Number(x.id) === Number(sid));
  if (!sup) return toast('未找到要删除的供货商', true);
  const cnt = Number(sup.product_count) || 0;
  if (cnt > 0) {
    return toast(`供货商「${sup.name}」下还有 ${cnt} 款已建档商品，请先在商品库删除对应商品后再删除`, true);
  }
  if (!confirm(`确定删除供货商「${sup.name}（${sup.code}）」吗？删除后无法恢复。`)) return;
  try {
    const j = await api('/api/suppliers/' + sup.id, { method: 'DELETE' });
    S.suppliers = Array.isArray(j.suppliers)
      ? j.suppliers
      : S.suppliers.filter(x => Number(x.id) !== Number(sup.id));
    S.stats = Object.assign({}, S.stats, { suppliers: S.suppliers.length });
    fillSupplierSelect();
    renderSupplierList();
    renderStats();
    toast('已删除供货商 ' + sup.name + '（' + sup.code + '）');
  } catch (e) { toast(e.message, true); }
}

/* ---------------------------------------------------------------- 绑定 */

/* ------------------------------------------------ 货源链接收藏 */
const SOURCE_PLATFORMS = [
  { key: 'zhaojiafang', name: '找家纺', host: 'zhaojiafang.com' },
  { key: 'zhaoyuantou', name: '找源头', host: 'zhaoyuantou.com' },
  { key: '91jf', name: '91家纺', host: '91jf.com' },
];
const SL = { links: [], busy: false, loading: false, epoch: 0 };
function sourceLinkUrl(link) {
  const platform = SOURCE_PLATFORMS.find(p => p.key === link?.platform);
  if (!platform || typeof link.url !== 'string') return '';
  try {
    const url = new URL(link.url);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return '';
    if (url.hostname !== platform.host && !url.hostname.endsWith('.' + platform.host)) return '';
    return url.href;
  } catch (_) { return ''; }
}
function sourceLinksStatus(message, error = false) {
  $('#sl_status').textContent = message;
  $('#sl_status').classList.toggle('error', error);
}
function renderSourceLinks() {
  const valid = SL.links.filter(link => sourceLinkUrl(link));
  $('#sl_count').textContent = String(valid.length);
  $('#btnSaveSourceLinks').disabled = SL.busy;
  $('#btnSaveSourceLinks').textContent = SL.busy ? '正在保存…' : '保存全部链接';
  $('#btnRefreshSourceLinks').disabled = SL.busy || SL.loading;
  $('#sl_groups').setAttribute('aria-busy', String(SL.busy || SL.loading));
  $('#sl_groups').innerHTML = SOURCE_PLATFORMS.map(platform => {
    const links = valid.filter(link => link.platform === platform.key);
    return `<section class="card source-link-group" data-source-platform="${platform.key}">
      <div class="card-h">${platform.name}<span class="card-sub">${links.length} 条</span></div>
      ${links.length ? links.map(link => {
        const url = sourceLinkUrl(link), id = esc(link.id);
        return `<article class="source-link-row" data-source-link="${id}">
          <div class="source-link-info"><b>${link.product_key ? '商品 ' + esc(link.product_key) : '商品链接'}</b><span class="source-link-url">${esc(url)}</span></div>
          <div class="source-link-actions">
            <a class="btn" href="${esc(url)}" target="_blank" rel="noopener noreferrer">打开原页 ↗</a>
            <button class="btn" type="button" data-sl-action="copy" data-link-id="${id}">复制</button>
            <button class="btn" type="button" data-sl-action="import" data-link-id="${id}">填入识别框</button>
            <button class="btn btn-ghost source-link-remove" type="button" data-sl-action="remove" data-link-id="${id}"${SL.busy ? ' disabled' : ''}>移除</button>
          </div>
        </article>`;
      }).join('') : '<div class="source-links-empty">还没有保存这个平台的商品链接</div>'}
    </section>`;
  }).join('');
}
async function loadSourceLinks() {
  if (SL.busy || SL.loading) return;
  const epoch = ++SL.epoch;
  SL.loading = true;
  renderSourceLinks();
  sourceLinksStatus('正在读取已保存的链接…');
  try {
    const j = await api('/api/source/links', { cache: 'no-store' });
    if (epoch !== SL.epoch) return;
    SL.links = Array.isArray(j.links) ? j.links : [];
    sourceLinksStatus(SL.links.length ? '链接已同步，可按平台查看、打开或复制。' : '还没有保存链接，在上方粘贴商品链接即可开始。');
  } catch (e) {
    if (epoch === SL.epoch) sourceLinksStatus('读取失败：' + e.message + '。可点击「刷新列表」重试。', true);
  } finally {
    if (epoch === SL.epoch) { SL.loading = false; renderSourceLinks(); }
  }
}
async function saveSourceLinks() {
  if (SL.busy) return;
  const input = $('#sl_urls'), submitted = input.value;
  const urls = submitted.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  if (!urls.length) return sourceLinksStatus('请先粘贴商品链接，每行一条。', true);
  const epoch = ++SL.epoch;
  SL.busy = true; SL.loading = false;
  renderSourceLinks(); sourceLinksStatus('正在保存链接并按平台分组…');
  try {
    const j = await api('/api/source/links', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ urls }),
    });
    if (epoch !== SL.epoch) return;
    SL.links = Array.isArray(j.links) ? j.links : [];
    if (input.value === submitted) input.value = '';
    sourceLinksStatus(`已保存：新增 ${Number(j.added) || 0} 条，重复链接已自动合并。`);
    toast(`已新增 ${Number(j.added) || 0} 条货源链接`);
  } catch (e) {
    if (epoch === SL.epoch) sourceLinksStatus('保存失败：' + e.message + '。输入内容已保留。', true);
  } finally {
    if (epoch === SL.epoch) { SL.busy = false; renderSourceLinks(); }
  }
}
async function removeSourceLink(link) {
  if (SL.busy) return;
  const epoch = ++SL.epoch;
  SL.busy = true; SL.loading = false;
  renderSourceLinks(); sourceLinksStatus('正在移除收藏链接…');
  try {
    const j = await api('/api/source/links/' + encodeURIComponent(link.id), { method: 'DELETE' });
    if (epoch !== SL.epoch) return;
    SL.links = Array.isArray(j.links) ? j.links : [];
    sourceLinksStatus('链接已移除。');
  } catch (e) {
    if (epoch === SL.epoch) sourceLinksStatus('移除失败：' + e.message, true);
  } finally {
    if (epoch === SL.epoch) { SL.busy = false; renderSourceLinks(); }
  }
}
async function copySourceLink(link) {
  const url = sourceLinkUrl(link);
  if (!url) return;
  try {
    if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(url);
    else {
      const input = document.createElement('textarea');
      input.value = url; input.readOnly = true;
      input.style.cssText = 'position:fixed;left:-9999px;top:0';
      document.body.append(input); input.select();
      const copied = document.execCommand('copy'); input.remove();
      if (!copied) throw new Error('复制不可用');
    }
    toast('商品链接已复制');
  } catch (_) { sourceLinksStatus('复制失败，请选中链接文字手动复制。', true); }
}
function importSavedSourceLink(link) {
  const url = sourceLinkUrl(link);
  if (!url) return;
  if (sourcePageUrl !== url) { sourcePageFile = null; sourcePageUrl = ''; sourcePageIsCapture = false; }
  sourceFetchRevision++;
  clearSourceResult();
  $('#btnSrcFetch').disabled = false; $('#btnSrcFetch').textContent = '识别';
  $('#srcSavedPage').disabled = false;
  $('#srcUrl').value = url;
  $('#srcMsg').textContent = '已填入商品链接，点击「识别」后确认商品信息。';
  showSourceOriginalPage(url);
  go('new'); $('#srcUrl').focus();
}
function bindSourceLinks() {
  $('#btnSaveSourceLinks').onclick = saveSourceLinks;
  $('#btnRefreshSourceLinks').onclick = loadSourceLinks;
  $('#sl_groups').onclick = event => {
    const button = event.target.closest('[data-sl-action]');
    if (!button || button.disabled) return;
    const link = SL.links.find(item => String(item.id) === button.dataset.linkId);
    if (!link) return;
    if (button.dataset.slAction === 'copy') copySourceLink(link);
    if (button.dataset.slAction === 'remove') removeSourceLink(link);
    if (button.dataset.slAction === 'import') importSavedSourceLink(link);
  };
  renderSourceLinks();
}

/* ------------------------------------------------ 三平台商品链接识别 */
let SRC = null;
let sourceFetchRevision = 0;
let sourcePageFile = null, sourcePageUrl = '';
let sourcePageIsCapture = false;
const srcSel = { colors: new Set(), specs: new Set() };

function sourceCostKnown(value) {
  return ['number', 'string'].includes(typeof value) && String(value).trim() !== ''
    && Number.isFinite(Number(value)) && Number(value) >= 0;
}
function sourcePlatformName(source) {
  const known = source?.platform_label || SOURCE_PLATFORMS.find(p => p.key === source?.platform)?.name;
  if (known) return known;
  const url = sourceOriginalUrl(source?.url || $('#srcUrl').value);
  if (url) {
    const host = new URL(url).hostname;
    return SOURCE_PLATFORMS.find(p => host === p.host || host.endsWith('.' + p.host))?.name || '来源平台';
  }
  return '来源平台';
}
function sourceOriginalUrl(value) {
  const text = String(value || '').trim();
  if (/^\d{5,}$/.test(text)) return 'https://www.zhaoyuantou.com/merchandise/' + text;
  for (const candidate of text.match(/https?:\/\/[^\s<>"'，。；）)]+/ig) || []) {
    for (const platform of SOURCE_PLATFORMS) {
      const url = sourceLinkUrl({ platform: platform.key, url: candidate });
      if (url) return url;
    }
  }
  return '';
}
function showSourceOriginalPage(value) {
  const link = $('#srcOpenOriginal'), url = sourceOriginalUrl(value);
  link.hidden = !url;
  if (url) link.href = url;
  else link.removeAttribute('href');
  const host = url ? new URL(url).hostname : '';
  $('#srcHtmlFallback').hidden = !(host === 'zhaojiafang.com' || host.endsWith('.zhaojiafang.com'));
  const loginFirst = $('#srcLoginFirst');
  if (loginFirst) loginFirst.hidden = !(host === 'zhaojiafang.com' || host.endsWith('.zhaojiafang.com'));
}
function clearSourceResult() {
  SRC = null;
  srcSel.colors.clear(); srcSel.specs.clear();
  $('#srcResult').hidden = true;
  $('#srcMeta').innerHTML = '';
  $('#srcWarnings').hidden = true; $('#srcWarnings').textContent = '';
  $('#btnSrcApply').disabled = true;
}
function selectedSourceSkus(source = SRC) {
  return (Array.isArray(source?.skus) ? source.skus : []).filter(k => k
    && (String(k.color || '').trim() || String(k.spec || '').trim())
    && srcSel.colors.has(k.color || '') && srcSel.specs.has(k.spec || ''));
}
function canApplySource() {
  return !!(SRC && (selectedSourceSkus().length || SRC.name || SRC.store_name || SRC.supplier?.name || SRC.category));
}
function sourcePriceText(source) {
  let prices = [source.price_min, source.price_max].filter(sourceCostKnown).map(Number);
  if (!prices.length) prices = (source.skus || []).map(k => k.cost).filter(sourceCostKnown).map(Number);
  if (!prices.length) return '未获取，请人工确认';
  const low = Math.min(...prices), high = Math.max(...prices);
  return low === high ? '¥' + money(low) : `¥${money(low)} ~ ¥${money(high)}`;
}
function srcRowCount() {
  return selectedSourceSkus().length;
}

/* 商品图片在 AI 完整设计中上传。 */

function renderSrcChips() {
  const cs = SRC.colors || [], ss = SRC.specs || [];
  const ph = '<span class="hint">未提供这个维度，以实际识别到的 SKU 为准</span>';
  $('#srcColors').innerHTML = cs.length ? cs.map(c =>
    `<span class="chip${srcSel.colors.has(c.name) ? ' on' : ''}" data-c="${esc(c.name)}">${esc(c.name)}</span>`).join('') : ph;
  $('#srcSpecs').innerHTML = ss.length ? ss.map(v =>
    `<span class="chip${srcSel.specs.has(v) ? ' on' : ''}" data-s="${esc(v)}">${esc(v)}</span>`).join('') : ph;
  $('#srcColorCnt').textContent = `已选 ${srcSel.colors.size}/${cs.length}`;
  $('#srcSpecCnt').textContent = `已选 ${srcSel.specs.size}/${ss.length}`;
  const n = srcRowCount();
  const unknown = selectedSourceSkus().filter(k => !sourceCostKnown(k.cost)).length;
  $('#srcRows').textContent = n
    ? `将填入 ${n} 行明细${unknown ? `，其中 ${unknown} 行成本待确认，不会填成 0` : '，成本按识别报价填写'}。已有同花色/规格成本会保留，请核对。`
    : (SRC.skus || []).length ? '未选择可用的 SKU，可仅填入已识别的商品信息。' : '未获取到 SKU，仅填入已识别信息；花色、规格与成本请手工确认。';
  $('#btnSrcApply').disabled = !canApplySource();
  $('#btnSrcApply').textContent = n ? '填入表单' : '填入已识别信息';
}

function renderSrc() {
  const d = SRC;
  const sup = d.supplier || {};
  const priceTxt = sourcePriceText(d), url = sourceOriginalUrl(d.url || $('#srcUrl').value);
  const supplierName = sup.name || d.store_name;
  const supplierNote = sup.existing_id ? '库里已有' : supplierName ? '填入时新建供货商' : '未获取，请手工选择';
  $('#srcMeta').innerHTML = `
    <div><span class="k">平台</span><b>${esc(sourcePlatformName(d))}${d.browser_capture ? ' · 浏览器采集' : ''}</b></div>
    <div><span class="k">供货商</span><b>${esc(d.store_name || '—')}</b>
      <span style="color:var(--sub)">（${sup.code ? '简称 ' + esc(sup.code) + '，' : ''}${esc(supplierNote)}）</span></div>
    <div><span class="k">品牌</span>${esc(d.brand || '—')}</div>
    <div><span class="k">商品名</span><b>${esc(d.name || '—')}</b></div>
    <div><span class="k">类目</span>${esc(d.category || '未获取')}${d.category && !d.category_known ? ' <span style="color:var(--warn)">（不在家纺类目表，导出时按原样写）</span>' : ''}</div>
    <div><span class="k">批发价</span>${priceTxt}　<span class="k">库存/规格</span> ${skuStat(d)}
      ${url ? `<span class="k">来源</span><a href="${esc(url)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent-d)">打开原链接</a>` : ''}</div>
    ${hiddenTip(d)}`;
  const warnings = (Array.isArray(d.warnings) ? d.warnings : []).map(w => typeof w === 'string' ? w : w?.message || '').filter(Boolean);
  if (typeof d.stats?.stock_notice === 'string' && d.stats.stock_notice) warnings.push(d.stats.stock_notice);
  if (d.stats?.stock_known === false) warnings.push('平台未提供可核实的库存，当前库存未知；请到原页确认。');
  if (d.variants_incomplete || d.stats?.variants_incomplete) warnings.push('SKU 信息可能不完整，仅填入实际识别的组合，请到原页核对。');
  if (!(d.skus || []).length) warnings.push('尚未获取到 SKU 明细；可先填入店铺和标题，再手工补充花色、规格与成本。');
  else if ((d.skus || []).some(k => !sourceCostKnown(k.cost))) warnings.push('部分 SKU 未获取到成本，填入后会留空；确认成本后才能保存这些明细。');
  $('#srcWarnings').textContent = [...new Set(warnings)].join(' ');
  $('#srcWarnings').hidden = !warnings.length;
  $('#srcResult').hidden = false;
  showSourceOriginalPage(d.url || $('#srcUrl').value);
  renderSrcChips();
}

/* 有货组合统计：只统计在售且有库存的 SKU */
function skuStat(d) {
  const st = d.stats || {};
  const n = (d.skus || []).length;
  if (st.stock_known === false) return `库存未知 · ${n ? n + ' 个已识别 SKU' : '未获取 SKU'}`;
  if (!n) return '未获取 SKU';
  if (!st.total) return `${n} 个`;
  if (st.only_stock === false)
    return st.fallback
      ? `<span style="color:var(--warn)">${n} 个</span><span style="color:var(--sub)">（该链接所有组合都显示无库存，已按全部展示）</span>`
      : `${n} 个<span style="color:var(--sub)">（含无货组合）</span>`;
  if (!st.hidden) return `${n} 个<span style="color:var(--sub)">（全部有货）</span>`;
  return `<b>${n}</b><span style="color:var(--sub)"> / 共 ${st.total} 个（缺货或已下架组合已隐藏）</span>`;
}

/* 被过滤掉的花色 / 尺码，最多列 6 个 */
function hiddenTip(d) {
  const st = d.stats || {};
  if (st.stock_known === false || !st.total || st.only_stock === false) return '';
  const hc = st.hidden_colors || [], hs = st.hidden_specs || [];
  if (!hc.length && !hs.length) return '';
  const cut = (arr) => arr.slice(0, 4).join('、') + (arr.length > 4 ? ' …' : '');
  const parts = [];
  if (hc.length) parts.push(`${hc.length} 个花色（${esc(cut(hc))}）`);
  if (hs.length) parts.push(`${hs.length} 个尺码（${esc(cut(hs))}）`);
  return `<div style="margin-top:6px;color:var(--sub);font-size:12px">已跳过缺货或已下架组合，涉及${parts.join('，')}</div>`;
}

async function doSrcFetch(silent) {
  const url = sourceOriginalUrl($('#srcUrl').value);
  return fetchSourceInfo({ silent: silent === true, page: sourcePageUrl === url ? sourcePageFile : null });
}
async function doSrcHtmlImport(file, { browserCapture = false } = {}) {
  if (!file) return false;
  const url = sourceOriginalUrl($('#srcUrl').value), host = url ? new URL(url).hostname : '';
  if (!(host === 'zhaojiafang.com' || host.endsWith('.zhaojiafang.com'))) return toast('请先填写找家纺商品链接，再导入该商品的网页', true);
  if (!/\.html?$/i.test(file.name || '') && file.type !== 'text/html') return toast('请选择浏览器另存为的 HTML 网页文件', true);
  sourcePageFile = file; sourcePageUrl = url;
  sourcePageIsCapture = browserCapture;
  return fetchSourceInfo({ page: file });
}
async function fetchSourceInfo({ silent = false, page = null } = {}) {
  const typedUrl = $('#srcUrl').value.trim();
  if (!typedUrl) { toast('先把商品链接粘进来', true); return false; }
  const url = sourceOriginalUrl(typedUrl) || typedUrl;
  const browserCapture = !!(page && page === sourcePageFile && sourcePageUrl === url && sourcePageIsCapture);
  const pageLabel = browserCapture ? '浏览器采集' : '已保存网页';
  const revision = ++sourceFetchRevision;
  clearSourceResult();
  showSourceOriginalPage(url);
  const btn = $('#btnSrcFetch');
  btn.disabled = true; btn.textContent = page ? '导入识别中…' : silent ? '切换…' : '识别中…';
  $('#srcSavedPage').disabled = true;
  $('#srcMsg').textContent = page ? `正在识别${pageLabel}的商品资料，请稍候…` : '正在识别商品链接，平台响应可能需要一些时间…';
  try {
    const onlyStock = $('#srcOnlyStock') ? $('#srcOnlyStock').checked : true;
    let j;
    if (page) {
      const body = new FormData(); body.append('url', url); body.append('page', page);
      if (!onlyStock) body.append('all', '1');
      j = await api('/api/source/fetch', { method: 'POST', body });
    } else j = await api('/api/source/fetch?url=' + encodeURIComponent(url) + (onlyStock ? '' : '&all=1'));
    if (revision !== sourceFetchRevision || $('#srcUrl').value.trim() !== typedUrl) return false;
    if (!j.source || typeof j.source !== 'object') throw new Error('平台未返回可识别的商品信息');
    SRC = j.source;
    SRC.browser_capture = browserCapture;
    // 默认：第一个花色 + 全部尺码（多数情况先上一个主色）
    srcSel.colors = new Set((SRC.colors || []).length ? [SRC.colors[0].name] : ['']);
    srcSel.specs = new Set((SRC.specs || []).length ? SRC.specs.slice() : ['']);
    renderSrc();
    $('#srcResult').scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    const st = SRC.stats || {};
    const nc = (SRC.colors || []).length, ns = (SRC.specs || []).length, nk = (SRC.skus || []).length;
    const platform = sourcePlatformName(SRC) + (page ? ' · ' + pageLabel : '');
    if (!nk) $('#srcMsg').textContent = `${platform}：已识别的店铺、标题等信息可先填入；SKU 未获取，请手工补充花色、规格与成本。`;
    else if (st.stock_known === false) $('#srcMsg').textContent = `${platform}：识别到 ${nk} 个 SKU，库存未知，请到原页确认。成本未获取的明细会留空。`;
    else if (st.only_stock === false) {
      $('#srcMsg').textContent = st.fallback
        ? `该链接 ${st.total} 个组合全部显示无库存（店铺库存可能没同步），已按全部展示：${nc} 个花色、${ns} 个尺码、${nk} 个 SKU。`
        : `${browserCapture ? platform + '：' : ''}显示全部：${nc} 个花色、${ns} 个尺码，共 ${nk} 个 SKU（含无货组合）。`;
    } else {
      const skip = st.hidden ? `，已自动跳过 ${st.hidden} 个缺货或已下架组合` : '';
      $('#srcMsg').textContent = `${browserCapture ? platform + '：' : ''}识别到 ${nc} 个有货花色、${ns} 个有货尺码，共 ${nk} 个可售 SKU${skip}。勾选要上架的组合。`;
    }
    return true;
  } catch (e) {
    if (revision !== sourceFetchRevision || $('#srcUrl').value.trim() !== typedUrl) return false;
    clearSourceResult();
    const limited = /blocked|restricted|captcha|login|verification/i.test(e.category || '')
      || /找家纺限制|需要登录|完成登录|平台验证|另存为 HTML|浏览器采集器/.test(e.message || '');
    $('#srcMsg').textContent = limited
      ? '找家纺需要先登录：请在同一浏览器打开原页并登录，再使用「登录后采集」把商品资料带回工作台。'
      : '识别失败：' + e.message;
    toast('识别失败：' + e.message, true);
    return false;
  } finally {
    if (revision === sourceFetchRevision) { btn.disabled = false; btn.textContent = '识别'; $('#srcSavedPage').disabled = false; }
  }
}

function bindSourceCapture() {
  const hash = location.hash;
  const match = /^#source-capture=([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$/i.exec(hash);
  if (!match) return;
  const nonce = match[1];
  let started = false, result = null;
  const reply = data => window.postMessage({ ...data, nonce }, location.origin);
  go('new');
  $('#srcBrowserCollector').open = true;
  $('#srcMsg').textContent = '正在等待浏览器采集资料。首次使用请下载并安装上方采集器。';
  const waitTimer = setTimeout(() => {
    if (!started && !result && location.hash === hash) $('#srcMsg').textContent = '尚未收到采集资料。请确认采集器已启用，在找家纺商品页点击「采集到宜爱家」。';
  }, 30000);

  window.addEventListener('message', async event => {
    const data = event.data;
    if (event.source !== window || event.origin !== location.origin || !data || typeof data !== 'object' || data.nonce !== nonce) return;
    if (data.type === 'yaj-source-capture' && result) { reply(result); return; }
    if (location.hash !== hash) return;
    if (data.type === 'yaj-source-capture-ping') {
      reply({ type: 'yaj-source-capture-ready' });
      return;
    }
    if (data.type === 'yaj-source-capture-error') {
      if (started || result) return;
      clearTimeout(waitTimer);
      go('new');
      $('#srcMsg').textContent = typeof data.error === 'string' && data.error.trim()
        ? data.error.slice(0, 400) : '浏览器采集失败，请在找家纺商品页重新采集。';
      return;
    }
    if (data.type !== 'yaj-source-capture' || started) return;
    started = true;
    clearTimeout(waitTimer);
    try {
      let url;
      try {
        if (typeof data.url !== 'string' || data.url.length > 2000) throw new Error();
        url = new URL(data.url);
      } catch (_) {
        throw new Error('采集资料的找家纺商品链接无效，请在商品详情页重新采集。');
      }
      const product = /^\/goods\/([0-9]{1,32})\/?$/.exec(url.pathname);
      if (url.origin !== 'https://detail.zhaojiafang.com' || url.username || url.password || !product || !/[1-9]/.test(product[1])) {
        throw new Error('采集资料的找家纺商品链接无效，请在商品详情页重新采集。');
      }
      const limit = 4 * 1024 * 1024;
      if (typeof data.html !== 'string' || !data.html.trim() || data.html.length > limit || new TextEncoder().encode(data.html).length > limit) {
        throw new Error('采集资料为空或超过 4 MB，请重新打开商品页采集。');
      }
      go('new');
      $('#srcUrl').value = url.href;
      const file = new File([data.html], 'zhaojiafang-' + product[1] + '.html', { type: 'text/html' });
      const imported = await doSrcHtmlImport(file, { browserCapture: true });
      result = { type: 'yaj-source-capture-result', ok: imported === true };
      if (result.ok) {
        if (location.hash === hash) history.replaceState(history.state, '', location.pathname + location.search);
      } else result.error = $('#srcMsg').textContent || '采集资料识别失败，请重新采集。';
    } catch (error) {
      go('new');
      clearSourceResult();
      $('#srcMsg').textContent = error.message || '浏览器采集失败，请重新采集。';
      result = { type: 'yaj-source-capture-result', ok: false, error: $('#srcMsg').textContent };
    }
    reply(result);
  });
}

async function doSrcApply() {
  if (!canApplySource()) return;
  const source = SRC, revision = sourceFetchRevision, selected = selectedSourceSkus(source);
  const btn = $('#btnSrcApply');
  btn.disabled = true; btn.textContent = '填入中…';
  try {
    // 1) 供货商：已有就选，没有就先建
    const supplier = source.supplier || {}, supplierName = supplier.name || source.store_name;
    let sid = supplier.existing_id;
    if (!sid && supplierName) {
      const j = await api('/api/suppliers', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: supplierName, code: supplier.code || '' }),
      });
      sid = j.supplier.id;
      const b = await api('/api/bootstrap');
      S.suppliers = b.suppliers;
      fillSupplierSelect();
      toast('已新建供货商 ' + j.supplier.name);
    }

    // 2) 商品名 / 类目（名称先过合规）
    let nm = source.name || '';
    try { if (nm) {
      const c = await api('/api/compliance/check', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: nm }),
      });
      if (c.hits && c.hits.length) {
        nm = typeof c.cleaned === 'string' ? c.cleaned : nm;
        toast('商品名已规避：' + c.hits.map(h => h.word).join('、'));
      }
    } } catch (_) { /* 净化失败不挡流程 */ }
    if (revision !== sourceFetchRevision || SRC !== source) return;
    if (sid) $('#f_supplier').value = sid;
    if (nm) $('#f_name').value = nm;
    $('#f_category').value = source.category || $('#f_category').value;
    updateCatPath();

    // 3) 只使用平台实际返回的 SKU；不按颜色/尺码做虚构的笛卡尔积。
    let preserved = 0, missing = 0;
    if (selected.length) {
      const existing = new Map(skuRows.filter(r => sourceCostKnown(r.cost)).map(r => [JSON.stringify([r.color_name || '', r.spec || '']), r.cost]));
      skuRows = selected.map(k => {
        const key = JSON.stringify([k.color || '', k.spec || '']);
        const keep = existing.has(key), known = sourceCostKnown(k.cost);
        if (keep) preserved++;
        if (!keep && !known) missing++;
        return { color_name: k.color || '', spec: k.spec || '',
          cost: keep ? existing.get(key) : known ? Number(k.cost) : '',
          _needs_cost_confirmation: !keep && !known };
      });
    }
    renderSkuTable();
    updateCodePreview();
    const message = selected.length
      ? `已填入 ${selected.length} 行明细${missing ? `，${missing} 行成本待确认` : ''}${preserved ? `，保留 ${preserved} 行已有成本，请核对` : ''}`
      : '已填入可识别的商品信息，现有明细保留，请手工补充确认';
    $('#srcMsg').textContent = message + (!sid ? '。供货商未获取，请手工选择。' : '');
    toast(message);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  } catch (e) {
    toast('填入失败：' + e.message, true);
  } finally {
    if (revision === sourceFetchRevision && SRC === source) renderSrcChips();
  }
}

function bindSource() {
  $('#btnSrcFetch').onclick = () => doSrcFetch();
  $('#btnZjfLogin').onclick = () => {
    const url = sourceOriginalUrl($('#srcUrl').value) || 'https://www.zhaojiafang.com/';
    window.open(url, '_blank', 'noopener,noreferrer');
    $('#srcBrowserCollector').open = true;
    $('#srcMsg').textContent = '请在打开的找家纺页面登录并进入商品详情页。登录完成后，在商品页使用采集器带回资料。';
  };
  $('#btnZjfCollector').onclick = () => {
    $('#srcBrowserCollector').open = true;
    $('#srcBrowserCollector').scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  };
  $('#srcSavedPage').onchange = () => {
    const file = $('#srcSavedPage').files[0];
    $('#srcSavedPage').value = '';
    if (file) doSrcHtmlImport(file);
  };
  $('#srcUrl').oninput = () => {
    if (sourcePageUrl !== sourceOriginalUrl($('#srcUrl').value)) { sourcePageFile = null; sourcePageUrl = ''; sourcePageIsCapture = false; }
    sourceFetchRevision++;
    clearSourceResult(); showSourceOriginalPage($('#srcUrl').value);
    $('#btnSrcFetch').disabled = false; $('#btnSrcFetch').textContent = '识别';
    $('#srcSavedPage').disabled = false;
    $('#srcMsg').textContent = '输入完成后点击「识别」，确认平台、商品信息与成本。';
  };
  if ($('#srcOnlyStock')) {
    $('#srcOnlyStock').onchange = () => {
      if (SRC && $('#srcUrl').value.trim()) doSrcFetch(true);
    };
  }
  $('#srcUrl').onkeydown = e => { if (e.key === 'Enter') doSrcFetch(); };
  $('#btnSrcApply').onclick = doSrcApply;
  $('#srcColors').onclick = e => {
    const c = e.target.closest('.chip'); if (!c) return;
    const v = c.dataset.c;
    srcSel.colors.has(v) ? srcSel.colors.delete(v) : srcSel.colors.add(v);
    renderSrcChips();
  };
  $('#srcSpecs').onclick = e => {
    const c = e.target.closest('.chip'); if (!c) return;
    const v = c.dataset.s;
    srcSel.specs.has(v) ? srcSel.specs.delete(v) : srcSel.specs.add(v);
    renderSrcChips();
  };
  $('#srcColorAll').onclick = () => {
    srcSel.colors = new Set((SRC.colors || []).map(c => c.name));
    if (!srcSel.colors.size) srcSel.colors.add('');
    renderSrcChips();
  };
  $('#srcColorNone').onclick = () => { srcSel.colors.clear(); renderSrcChips(); };
  $('#srcSpecAll').onclick = () => {
    srcSel.specs = new Set((SRC.specs || []).map(v => v));
    if (!srcSel.specs.size) srcSel.specs.add('');
    renderSrcChips();
  };
  $('#srcSpecNone').onclick = () => { srcSel.specs.clear(); renderSrcChips(); };
  bindSourceCapture();
}

/* ---------------------------------------------------------------- 违禁词查图（原版输出） */
const IC = {
  mainFiles: [],
  detailFiles: [],
  runs: [],
  run: null,
  pollTimer: null,
  submitting: false,
  busyItemId: '',
};

function icStopPoll() {
  if (IC.pollTimer) { clearTimeout(IC.pollTimer); IC.pollTimer = null; }
}

function icSortFiles(files) {
  return [...files].sort((a, b) => a.name.localeCompare(b.name, 'zh-CN', { numeric: true }));
}

function icAddFiles(kind, fileList) {
  const arr = kind === 'detail' ? IC.detailFiles : IC.mainFiles;
  const incoming = icSortFiles(Array.from(fileList || []).filter(f => f && (!f.type || f.type.startsWith('image/'))));
  for (const f of incoming) {
    if (IC.mainFiles.length + IC.detailFiles.length >= 60) {
      toast('单次最多上传 60 张图片，超出的已忽略', true);
      break;
    }
    const url = URL.createObjectURL(f);
    arr.push({ file: f, url, key: `${f.name}_${f.size}_${f.lastModified}_${Math.random().toString(36).slice(2, 6)}` });
  }
  renderIcQueues();
}

function icClearQueue(kind) {
  const arr = kind === 'detail' ? IC.detailFiles : IC.mainFiles;
  arr.forEach(x => { try { URL.revokeObjectURL(x.url); } catch (_) {} });
  if (kind === 'detail') IC.detailFiles = [];
  else IC.mainFiles = [];
  renderIcQueues();
}

function renderIcQueues() {
  for (const [kind, arr, qSel, cntSel, clrSel, label] of [
    ['main', IC.mainFiles, '#ic_main_queue', '#ic_main_count', '#btnIcClearMain', '主图'],
    ['detail', IC.detailFiles, '#ic_detail_queue', '#ic_detail_count', '#btnIcClearDetail', '详情页'],
  ]) {
    const cnt = $(cntSel), clr = $(clrSel), box = $(qSel);
    if (cnt) cnt.textContent = arr.length ? `已选 ${arr.length} 张${label}（按文件名顺序检查）` : `未选择${label}`;
    if (clr) clr.hidden = !arr.length;
    if (box) {
      box.innerHTML = arr.map((x, idx) => `
        <div class="ic-qitem" title="${esc(x.file.name)}">
          <img src="${x.url}" alt="${esc(x.file.name)}">
          <button class="ic-qrm" type="button" data-ic-rm="${kind}" data-ic-idx="${idx}" aria-label="移除">×</button>
          <div class="ic-qname">${esc(x.file.name)}</div>
        </div>`).join('');
      $$('[data-ic-rm]', box).forEach(btn => {
        btn.onclick = () => {
          const k = btn.dataset.icRm, i = Number(btn.dataset.icIdx);
          const list = k === 'detail' ? IC.detailFiles : IC.mainFiles;
          const removed = list.splice(i, 1);
          removed.forEach(it => { try { URL.revokeObjectURL(it.url); } catch (_) {} });
          renderIcQueues();
        };
      });
    }
  }
  const total = IC.mainFiles.length + IC.detailFiles.length;
  const startBtn = $('#btnStartImgCheck');
  if (startBtn) {
    startBtn.disabled = IC.submitting || total === 0;
    startBtn.textContent = IC.submitting ? '正在上传并启动检查…' : (total ? `开始检查这 ${total} 张图并输出原版` : '开始检查并输出原版');
  }
}

async function loadIcRules() {
  const body = $('#ic_rules_body');
  const count = $('#ic_rule_count');
  try {
    const j = await api('/api/imgcheck/rules', { cache: 'no-store' });
    count.textContent = `已启用 ${j.total_rules} 条规则，含 ${j.custom_count} 个自定义词` + (j.review_count ? `（其中 ${j.review_count} 个仅提醒）` : '');
    const section = (heading, words, kind) => !words?.length ? '' :
      `<div><b>${heading}</b></div><div class="ic-rule-tags">${words.map(w => `<span class="ic-rule-tag ${kind}">${esc(w)}</span>`).join('')}</div>`;
    body.innerHTML = section(j.custom_count - (j.review_count || 0) > 20 ? '自动处理（前 20 个）' : '自动处理', j.custom_examples, 'block')
      + section(j.review_count > 20 ? '仅提醒，保留原文（前 20 个）' : '仅提醒，保留原文', j.review_examples, 'warn')
      + section('功能与资质宣称', j.examples.block, 'block')
      + section('极限词与绝对化用语', j.examples.warn, 'warn')
      + '<div class="hint">「100%棉」等成分标注保留原文。仅提醒的词需要人工核实，不触发自动改图。</div>';
  } catch (_) {
    count.textContent = '暂时无法读取词表';
    body.textContent = '请重新进入查图页，或打开违禁词管理查看。';
  }
}

function renderIcHistory() {
  const sel = $('#ic_history');
  if (!sel) return;
  if (!IC.runs.length) {
    sel.innerHTML = '<option value="">尚无查图记录</option>';
    if ($('#btnDeleteImgCheck')) $('#btnDeleteImgCheck').hidden = true;
    return;
  }
  sel.innerHTML = IC.runs.map(r => {
    const st = r.stats || {};
    const tag = r.status === 'complete' ? `直出${st.clean || 0}/修${st.fixed || 0}` : (r.status === 'running' ? '检查中' : r.status);
    return `<option value="${esc(r.id)}">${esc(r.title)} · ${esc(tag)} · ${esc((r.created_at || '').slice(5, 16))}</option>`;
  }).join('');
  if (IC.run && IC.runs.some(r => r.id === IC.run.id)) sel.value = IC.run.id;
  if ($('#btnDeleteImgCheck')) $('#btnDeleteImgCheck').hidden = !sel.value;
}

function icItemStatusMeta(it) {
  const st = it.status;
  if (st === 'clean' && it.reviews?.length) return { cls: 'warn', badge: '原图保留 · 需核实', box: 'warn' };
  if (st === 'clean') return { cls: 'ok', badge: '无违禁词 · 原版直出', box: 'clean' };
  if (st === 'fixed') {
    if (it.logo_removed && !(it.hit_count > 0)) return { cls: 'fixed', badge: '已去左上角Logo', box: 'fixed' };
    if (it.logo_removed && (it.hit_count > 0)) return { cls: 'fixed', badge: '已去Logo + 修违禁词', box: 'fixed' };
    return { cls: 'fixed', badge: it.method === 'ai_local_edit' ? '已修违禁词 · AI改字' : '已修违禁词 · 本地修补', box: 'fixed' };
  }
  if (st === 'hit') return { cls: 'warn', badge: it.logo_detected && !(it.hit_count > 0) ? '发现左上角Logo' : '发现违禁词', box: 'warn' };
  if (st === 'kept_original') return { cls: 'warn', badge: '保留原图（未修）', box: 'warn' };
  if (st === 'scanning') return { cls: '', badge: '扫描中…', box: '' };
  if (st === 'pending') return { cls: '', badge: '排队等待', box: '' };
  return { cls: 'err', badge: '处理异常', box: 'err' };
}

function renderIcRun() {
  const run = IC.run;
  const panel = $('#ic_run_panel'), head = $('#ic_items_heading'), grid = $('#ic_items');
  if (!run) {
    if (panel) panel.hidden = true;
    if (head) head.hidden = true;
    if (grid) grid.innerHTML = '';
    return;
  }
  panel.hidden = false;
  head.hidden = false;
  const st = run.stats || {};
  const total = st.total || (run.items || []).length || 0;
  const done = st.done || 0;
  const pct = total ? Math.round(done / total * 100) : 0;
  const modeDesc = (run.mode === 'scan_only'
    ? '仅检查不修图（0 元）'
    : (run.use_ai ? '自动修违禁词（千问 AI 局部改字 + 本地兜底）' : '自动修违禁词（纯本地无痕修补 · 0 元）'))
    + (run.remove_logo !== false ? ' · 自动去左上角Logo' : '');

  $('#ic_run_title').textContent = run.title || '违禁词查图结果';
  $('#ic_run_meta').textContent = `${modeDesc} · 创建于 ${run.created_at || ''}`;
  $('#ic_run_state').textContent = run.status === 'complete' ? '检查完成' : (run.status === 'failed' ? '检查异常' : `进行中 ${done}/${total}`);
  $('#ic_progress_fill').style.width = `${pct}%`;
  $('#ic_progress_text').textContent = run.stage || '';

  $('#ic_summary_bar').innerHTML = `
    <span class="ic-pill">共 ${total} 张</span>
    <span class="ic-pill ok">原版直出：${st.clean || 0} 张（0 元）</span>
    ${st.review ? `<span class="ic-pill warn">含需核实表述：${st.review} 张</span>` : ''}
    ${(st.logo_removed || 0) ? `<span class="ic-pill fixed">已去左上角Logo：${st.logo_removed} 张</span>` : ''}
    ${(st.fixed || 0) ? `<span class="ic-pill fixed">已优化输出：${st.fixed} 张</span>` : ''}
    ${(st.hit_unfixed || 0) ? `<span class="ic-pill warn">待处理：${st.hit_unfixed} 张</span>` : ''}
    ${(st.error || 0) ? `<span class="ic-pill err">异常：${st.error} 张</span>` : ''}
    ${(st.ai_calls || 0) ? `<span class="ic-pill">AI 改图调用 ${st.ai_calls} 次（约 ¥${Number(st.est_cost_yuan || 0).toFixed(2)}）</span>` : '<span class="ic-pill ok">本次 AI 费用：¥0.00</span>'}`;

  const dl = $('#ic_download_bar');
  if (run.zip_url) {
    dl.hidden = false;
    dl.innerHTML = `
      <a class="btn btn-primary" href="${esc(run.zip_url)}" download="${esc(run.zip_name || '合规原版套图.zip')}">打包下载整套原版 ZIP（${total} 张 · ${fmtBytes(run.zip_bytes || 0)}）</a>
      ${run.clean_zip_url ? `<a class="btn" href="${esc(run.clean_zip_url)}" download="${esc(run.clean_zip_name || '仅通过合规原版.zip')}">仅下载合规通过原版 ZIP（${run.clean_zip_count || 0} 张）</a>` : ''}
      <span class="hint">无违禁词图片为原文件字节级零损输出，完整保留原文件名与原分辨率。</span>`;
  } else {
    dl.hidden = true;
    dl.innerHTML = '';
  }

  $('#ic_items_count').textContent = `${done} / ${total} 张已处理`;
  const running = run.status === 'running' || run.status === 'queued';
  grid.innerHTML = (run.items || []).map(it => {
    const meta = icItemStatusMeta(it);
    const kindTxt = it.kind === 'detail' ? '详情' : '主图';
    const previewUrl = it.out_url || it.orig_url;
    const isPortrait = it.size && it.size[1] > it.size[0] * 1.15;
    const busy = running || IC.busyItemId === it.id;
    const hasHits = (it.hit_count || 0) > 0;
    const hasLogo = !!(it.logo_detected || it.logo_removed);
    const hitsHtml = (() => {
      if (it.status === 'pending' || it.status === 'scanning') {
        return `<div class="ic-hit-box">${esc(it.summary || '正在排队扫描…')}</div>`;
      }
      if (it.status === 'error') {
        return `<div class="ic-hit-box err">${esc(it.summary || it.error || '处理失败')}</div>`;
      }
      if (!hasHits && !hasLogo) {
        if (it.reviews?.length) return '';
        return `<div class="ic-hit-box clean">✓ 未检出违禁词与左上角品牌Logo，已按原文件零损直出（原尺寸、原画质不变）</div>`;
      }
      if (!hasHits && hasLogo) {
        const cls = it.logo_removed ? 'fixed' : 'warn';
        return `<div class="ic-hit-box ${cls}"><b>${esc(it.summary || (it.logo_removed ? '已去除左上角品牌Logo' : '检测到左上角品牌Logo'))}</b></div>`;
      }
      const wordTags = (it.hit_words || []).map(w => `<span class="ic-hit-word">${esc(w)}</span>`).join('');
      const lines = (it.hits || []).slice(0, 4).map(h =>
        `<div class="ic-hit-line"><s>${esc(h.text)}</s> → <b>${esc(h.clean || '（整句擦除）')}</b></div>`
      ).join('');
      const more = (it.hits || []).length > 4 ? `<div class="hint" style="margin-top:4px">另有 ${it.hits.length - 4} 处命中…</div>` : '';
      return `<div class="ic-hit-box ${meta.box}">
        <div><b>${esc(it.summary)}</b></div>
        <div class="ic-hit-words">${wordTags}</div>
        ${lines}${more}
      </div>`;
    })();

    const dlHref = `/api/imgcheck/runs/${encodeURIComponent(run.id)}/download/${encodeURIComponent(it.id)}`;
    let actionBtns = `<a class="btn btn-primary" href="${dlHref}" download="${esc(it.orig_name)}">下载原版</a>`;
    if (hasHits) {
      if (it.status !== 'fixed' || it.method !== 'ai_local_edit') {
        actionBtns += `<button class="btn" type="button" data-ic-act="ai_fix" data-ic-item="${esc(it.id)}" ${busy ? 'disabled' : ''}>AI改字</button>`;
      }
      if (it.status !== 'fixed' || it.method !== 'local_inpaint_fix') {
        actionBtns += `<button class="btn" type="button" data-ic-act="local_fix" data-ic-item="${esc(it.id)}" ${busy ? 'disabled' : ''}>本地修(0元)</button>`;
      }
      if (it.status === 'fixed') {
        actionBtns += `<button class="btn btn-ghost" type="button" data-ic-act="keep_original" data-ic-item="${esc(it.id)}" ${busy ? 'disabled' : ''}>用原图</button>`;
      }
    } else if (it.logo_removed) {
      actionBtns += `<button class="btn btn-ghost" type="button" data-ic-act="keep_original" data-ic-item="${esc(it.id)}" ${busy ? 'disabled' : ''}>用原图</button>`;
    } else if (it.logo_detected) {
      actionBtns += `<button class="btn" type="button" data-ic-act="strip_logo" data-ic-item="${esc(it.id)}" ${busy ? 'disabled' : ''}>去Logo</button>`;
    }

    return `<div class="design-item">
      <div class="design-item-heading">
        <b title="${esc(it.orig_name)}"><span class="ic-item-kind">${kindTxt}</span>${esc(it.orig_name)}</b>
        <span class="storage-badge ${meta.cls === 'fixed' ? 'ok' : (meta.cls || 'ok')}">${esc(meta.badge)}</span>
      </div>
      <div class="design-item-image${isPortrait ? ' portrait' : ''}">
        <a href="${esc(previewUrl)}?t=${Date.now()}" target="_blank" rel="noopener"><img src="${esc(previewUrl)}?t=${encodeURIComponent(run.updated_at || '')}" alt="${esc(it.orig_name)}" loading="lazy"></a>
      </div>
      <div class="ic-item-meta">
        <span>${it.size ? `${it.size[0]}×${it.size[1]}` : ''} · ${fmtBytes(it.out_bytes || it.orig_bytes || 0)}</span>
        ${it.status === 'fixed' ? `<a href="${esc(it.orig_url)}" target="_blank" rel="noopener">查看修改前原图 ↗</a>` : `<a href="${esc(previewUrl)}" target="_blank" rel="noopener">看原图 ↗</a>`}
      </div>
      ${hitsHtml}
      ${it.reviews?.length ? `<div class="ic-hit-box warn"><b>仅提醒 · 保留原文，请核实</b>
        ${it.reviews.map(r => `<div class="ic-hit-line"><b>${esc(r.word)}</b> ${esc(r.note || '')}</div>`).join('')}</div>` : ''}
      <div class="design-item-actions">${actionBtns}</div>
    </div>`;
  }).join('');

  $$('[data-ic-act]', grid).forEach(btn => {
    btn.onclick = () => doIcItemAction(run.id, btn.dataset.icItem, btn.dataset.icAct);
  });
}

async function loadIcRun(jid, autoPoll = true) {
  if (!jid) { IC.run = null; renderIcRun(); return; }
  icStopPoll();
  try {
    const j = await api('/api/imgcheck/runs/' + encodeURIComponent(jid), { cache: 'no-store' });
    IC.run = j.run;
    renderIcRun();
    if (autoPoll && IC.run && (IC.run.status === 'queued' || IC.run.status === 'running')) {
      IC.pollTimer = setTimeout(() => loadIcRun(jid, true), 1200);
    } else if (IC.run && IC.run.status === 'complete') {
      loadIcHistory(false);
    }
  } catch (e) { toast('读取查图进度失败：' + e.message, true); }
}

async function loadIcHistory(openLatest = true) {
  try {
    const j = await api('/api/imgcheck/runs', { cache: 'no-store' });
    IC.runs = j.runs || [];
    renderIcHistory();
    if (openLatest && IC.runs.length && (!IC.run || !IC.runs.some(r => r.id === IC.run.id))) {
      await loadIcRun(IC.runs[0].id, true);
    } else if (!IC.runs.length) {
      IC.run = null;
      renderIcRun();
    }
  } catch (_) {}
}

async function startImgCheck() {
  const total = IC.mainFiles.length + IC.detailFiles.length;
  if (!total) return toast('请先上传至少一张主图或详情页图片', true);
  const strat = $('#ic_strategy') ? $('#ic_strategy').value : 'auto_ai';
  const mode = strat === 'scan_only' ? 'scan_only' : 'auto_fix';
  const useAi = strat === 'auto_ai';

  const fd = new FormData();
  IC.mainFiles.forEach(x => fd.append('main_files', x.file, x.file.name));
  IC.detailFiles.forEach(x => fd.append('detail_files', x.file, x.file.name));
  fd.append('mode', mode);
  fd.append('use_ai', useAi ? '1' : '0');
  fd.append('remove_logo', ($('#ic_remove_logo') ? !!$('#ic_remove_logo').checked : true) ? '1' : '0');
  fd.append('title', ($('#ic_title') ? $('#ic_title').value : '').trim());

  IC.submitting = true;
  renderIcQueues();
  try {
    const j = await api('/api/imgcheck/start', { method: 'POST', body: fd });
    IC.run = j.run;
    icClearQueue('main');
    icClearQueue('detail');
    if ($('#ic_title')) $('#ic_title').value = '';
    toast('已提交违禁词检查，正在逐张扫描…');
    await loadIcHistory(false);
    if ($('#ic_history') && IC.run) $('#ic_history').value = IC.run.id;
    renderIcRun();
    loadIcRun(IC.run.id, true);
  } catch (e) {
    toast('提交检查失败：' + e.message, true);
  } finally {
    IC.submitting = false;
    renderIcQueues();
  }
}

async function doIcItemAction(jid, itemId, action) {
  IC.busyItemId = itemId;
  renderIcRun();
  try {
    const j = await api(`/api/imgcheck/runs/${encodeURIComponent(jid)}/item/${encodeURIComponent(itemId)}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action }),
    });
    IC.run = j.run;
    renderIcRun();
    loadIcHistory(false);
    const label = action === 'ai_fix'
      ? '已完成 AI 局部改字并更新 ZIP'
      : action === 'local_fix'
        ? '已完成本地无痕修补并更新 ZIP'
        : action === 'strip_logo'
          ? '已去除左上角品牌Logo并更新 ZIP'
          : '已切换回原图并更新 ZIP';
    toast(label);
  } catch (e) {
    toast('单张处理失败：' + e.message, true);
  } finally {
    IC.busyItemId = '';
    renderIcRun();
  }
}

async function deleteCurrentIcRun() {
  const jid = $('#ic_history') ? $('#ic_history').value : (IC.run ? IC.run.id : '');
  if (!jid) return;
  if (!confirm('确定删除这条查图记录及其导出文件吗？')) return;
  icStopPoll();
  try {
    const j = await api('/api/imgcheck/runs/' + encodeURIComponent(jid), { method: 'DELETE' });
    IC.runs = j.runs || [];
    IC.run = null;
    renderIcHistory();
    if (IC.runs.length) await loadIcRun(IC.runs[0].id, true);
    else renderIcRun();
    toast('已删除查图记录');
  } catch (e) { toast(e.message, true); }
}

function prepareImgCheckWorkspace() {
  renderIcQueues();
  loadIcRules();
  loadIcHistory(true);
}

function bindImgCheck() {
  const bindDrop = (labelSel, inputSel, kind) => {
    const inp = $(inputSel), lbl = $(labelSel);
    if (inp) {
      inp.onchange = () => {
        if (inp.files && inp.files.length) icAddFiles(kind, inp.files);
        inp.value = '';
      };
    }
    if (lbl) {
      lbl.ondragover = e => { e.preventDefault(); lbl.classList.add('dragover'); };
      lbl.ondragleave = () => lbl.classList.remove('dragover');
      lbl.ondrop = e => {
        e.preventDefault();
        lbl.classList.remove('dragover');
        if (e.dataTransfer?.files?.length) icAddFiles(kind, e.dataTransfer.files);
      };
    }
  };
  bindDrop('#ic_drop_main', '#ic_main_input', 'main');
  bindDrop('#ic_drop_detail', '#ic_detail_input', 'detail');
  if ($('#btnIcClearMain')) $('#btnIcClearMain').onclick = () => icClearQueue('main');
  if ($('#btnIcClearDetail')) $('#btnIcClearDetail').onclick = () => icClearQueue('detail');
  if ($('#btnStartImgCheck')) $('#btnStartImgCheck').onclick = startImgCheck;
  if ($('#ic_history')) $('#ic_history').onchange = () => loadIcRun($('#ic_history').value, true);
  if ($('#btnRefreshImgCheck')) $('#btnRefreshImgCheck').onclick = () => loadIcRun($('#ic_history').value || IC.run?.id, true);
  if ($('#btnDeleteImgCheck')) $('#btnDeleteImgCheck').onclick = deleteCurrentIcRun;
}

/* ---------------------------------------------------------------- 服务器存储监测与清理 */
let STORAGE_STATE = null;

function fmtBytes(b) {
  const n = Number(b) || 0;
  if (n >= 1024 ** 3) return (n / (1024 ** 3)).toFixed(2) + ' GB';
  if (n >= 1024 ** 2) return (n / (1024 ** 2)).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
  return n + ' B';
}

function storageBadgeInfo(st) {
  if (!st) return { cls: 'ok', text: '监测中' };
  if (st.level === 'critical') return { cls: 'critical', text: '高危预警 · 空间告急' };
  if (st.level === 'warning') return { cls: 'warning', text: '超出预警 · 建议/自动清理' };
  return { cls: 'ok', text: st.policy?.auto_clean ? '正常 · 自动护航中' : '正常' };
}

function renderStorageViews(st) {
  if (!st || !st.disk) return;
  STORAGE_STATE = st;
  const d = st.disk, b = st.breakdown || {}, cap = st.capacity || {}, p = st.policy || {};
  const badge = storageBadgeInfo(st);
  const pct = Math.max(0, Math.min(100, Number(d.used_pct) || 0));
  const warnPct = Math.max(50, Math.min(95, Number(p.warn_pct) || 80));
  const barCls = st.level === 'critical' ? 'critical' : st.level === 'warning' ? 'warning' : '';
  const modeLabel = m => ({ full: '完整套图', main: '五张主图', detail: '详情页处理' }[m] || m);

  const summaryHtml = `
    <div class="storage-top-line">
      <span class="storage-badge ${badge.cls}">${esc(badge.text)}</span>
      <span>磁盘已用 <b>${fmtBytes(d.used_bytes)}</b> / ${fmtBytes(d.total_bytes)}（<b>${pct.toFixed(1)}%</b>），剩余 <b>${fmtBytes(d.free_bytes)}</b></span>
      ${st.alert_reason ? `<span style="color:var(--danger);font-weight:600">⚠ ${esc(st.alert_reason)}</span>` : ''}
    </div>
    <div class="storage-bar-wrap" title="当前使用率 ${pct.toFixed(1)}%，预警线 ${warnPct}%">
      <div class="storage-bar-fill ${barCls}" style="width:${pct.toFixed(1)}%"></div>
      <div class="storage-bar-mark" style="left:${warnPct}%"></div>
    </div>
    <div class="storage-sub-line">
      预警线（${warnPct}% / 预留 ${p.reserve_gb} GB）前还可安全存：约 <strong>${cap.safe_full_sets || 0} 套</strong>完整设计（5主图+详情），或约 <strong>${cap.safe_main5_sets || 0} 套</strong>5张主图，或约 <strong>${cap.safe_upload_imgs || 0} 张</strong>原图。
      ${b.reclaimable_cache_bytes > 5 * 1024 * 1024 ? `当前有 <strong>${fmtBytes(b.reclaimable_cache_bytes)}</strong> 重复旧导出与缓存可无损释放。` : ''}
      ${p.auto_clean ? `超预警自动删除最早旧成品图（保留最近 ${p.keep_latest_runs} 套）。` : '当前未开启自动清理。'}
    </div>`;

  const bar = $('#designStorageBar');
  if (bar) {
    bar.className = 'storage-banner' + (barCls ? ' ' + barCls : '');
    $('#designStorageBody').innerHTML = summaryHtml;
  }

  if ($('#dashStorageBadge')) {
    $('#dashStorageBadge').className = 'storage-badge ' + badge.cls;
    $('#dashStorageBadge').textContent = badge.text;
    $('#dashStorageBody').innerHTML = summaryHtml + `
      <div class="storage-actions" style="margin-top:10px">
        <button class="btn" type="button" data-go-storage="1">管理存储与清理旧图 →</button>
        <span class="hint">已保存 ${b.design_runs_count || 0} 套历史设计成品（占 ${fmtBytes(b.design_runs_bytes)}）· 上传原图 ${b.uploads_count || 0} 张（占 ${fmtBytes(b.uploads_bytes)}）</span>
      </div>`;
    const goBtn = $('#dashStorageBody [data-go-storage]');
    if (goBtn) goBtn.onclick = openStorageSettings;
  }

  if ($('#setStorageBadge')) {
    $('#setStorageBadge').className = 'storage-badge ' + badge.cls;
    $('#setStorageBadge').textContent = badge.text;
    $('#setStorageOverview').innerHTML = summaryHtml + `
      <div class="storage-kpis">
        <div class="storage-kpi"><span>历史设计成品</span><b>${fmtBytes(b.design_runs_bytes)}</b><em>共 ${b.design_runs_count || 0} 套任务</em></div>
        <div class="storage-kpi"><span>可无损回收缓存</span><b>${fmtBytes(b.reclaimable_cache_bytes)}</b><em>旧重复ZIP ${fmtBytes(b.stale_exports_bytes)}</em></div>
        <div class="storage-kpi"><span>上传商品原图</span><b>${fmtBytes(b.uploads_bytes)}</b><em>共 ${b.uploads_count || 0} 张</em></div>
        <div class="storage-kpi"><span>安全可再存完整套图</span><b>约 ${cap.safe_full_sets || 0} 套</b><em>约 ${cap.safe_main5_sets || 0} 套5主图</em></div>
      </div>`;

    const runs = st.runs || [];
    $('#setStorageRuns').innerHTML = `<div class="storage-list-title">历史设计成品清单（共 ${runs.length} 套，按最新在前）</div>` + (
      runs.length ? runs.map((r, idx) => `
        <div class="storage-run-row">
          <div class="storage-run-info">
            <b>${esc(r.title || r.short_id)}</b> · ${esc(modeLabel(r.mode))} · <b>${fmtBytes(r.size_bytes)}</b>
            <span>编号 ${esc(r.short_id)} · ${(r.created_at || '').replace('T', ' ').slice(0, 19)} · ${r.active ? '进行中（受保护）' : (idx < (p.keep_latest_runs || 3) ? '最近保留区间' : '超预警时优先清理')}${r.stale_exports_bytes > 1024 * 1024 ? ' · 含冗余旧导出 ' + fmtBytes(r.stale_exports_bytes) : ''}</span>
          </div>
          <button class="btn btn-ghost" type="button" data-del-storage-run="${esc(r.id)}" data-del-title="${esc(r.title || r.short_id)}" ${r.active ? 'disabled' : ''}>${r.active ? '运行中' : '删除腾空间'}</button>
        </div>`).join('') : '<div class="hint">暂无历史设计成品目录</div>'
    );
    $$('#setStorageRuns [data-del-storage-run]').forEach(btn => {
      btn.onclick = () => runStorageCleanup('runs', { run_ids: [btn.dataset.delStorageRun], label: btn.dataset.delTitle });
    });

    const logs = st.recent_logs || [];
    $('#setStorageLogs').innerHTML = `<div class="storage-list-title">最近清理记录</div>` + (
      logs.length ? logs.map(l => `
        <div class="storage-log-row">
          <b>${esc(l.time)}</b> · 释放 <b>${l.freed_mb} MB</b>（磁盘 ${l.before_used_pct}% → ${l.after_used_pct}%，剩余 ${l.after_free_gb} GB）
          <div>${esc((l.actions || []).join('；'))}${l.deleted_runs?.length ? ' · 已删：' + esc(l.deleted_runs.join('、')) : ''}</div>
        </div>`).join('') : '<div class="hint">尚无自动或手动清理记录</div>'
    );
  }
}

function openStorageSettings() {
  go('settings');
  setTimeout(() => {
    const card = $('#storageSettingsCard');
    if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, 80);
}

async function loadStorageStatus() {
  try {
    const j = await api('/api/storage/status', { cache: 'no-store' });
    renderStorageViews(j);
  } catch (e) {
    if ($('#designStorageBody')) $('#designStorageBody').innerHTML = `<span class="hint">存储状态读取失败：${esc(e.message)}</span>`;
  }
}

async function runStorageCleanup(mode, opts = {}) {
  if (mode === 'oldest') {
    const keep = $('#s_storage_keep') ? (+$('#s_storage_keep').value || 3) : (STORAGE_STATE?.policy?.keep_latest_runs || 3);
    if (!confirm(`确定删除最早做好的旧成品图，只保留最近 ${keep} 套设计成品并清理冗余缓存吗？（正在运行的任务和商品库原图不会被删）`)) return;
    opts.keep_latest = keep;
  } else if (mode === 'runs') {
    if (!confirm(`确定删除历史设计「${opts.label || ''}」的成品图文件释放空间吗？删除后无法恢复。`)) return;
  }
  const msg = $('#storageCleanMsg');
  if (msg) msg.textContent = '正在清理释放空间…';
  try {
    const j = await api('/api/storage/cleanup', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode, keep_latest: opts.keep_latest, run_ids: opts.run_ids, force: true }),
    });
    if (j.status) renderStorageViews(j.status);
    if (msg) msg.textContent = j.message || '清理完成';
    toast(j.message || '清理完成');
    if (j.deleted_runs && j.deleted_runs.length) {
      try { loadDesignHistory(DE.epoch, true); } catch (_) {}
    }
  } catch (e) {
    if (msg) msg.textContent = '清理失败：' + e.message;
    toast('清理失败：' + e.message, true);
  }
}

function bindSidebarToggle() {
  const app = $('#appRoot') || $('.app');
  const btn = $('#btnToggleSide');
  if (!app || !btn) return;
  const sync = collapsed => {
    app.classList.toggle('side-collapsed', collapsed);
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    const tip = collapsed ? '展开导航栏' : '收起导航栏';
    btn.setAttribute('aria-label', tip);
    btn.title = tip;
    try { localStorage.setItem('yaj_side_collapsed', collapsed ? '1' : '0'); } catch (_) {}
  };
  let initCollapsed = false;
  try { initCollapsed = localStorage.getItem('yaj_side_collapsed') === '1'; } catch (_) {}
  sync(initCollapsed);
  btn.onclick = () => sync(!app.classList.contains('side-collapsed'));
}

function bindAll() {
  bindSidebarToggle();
  $$('.navi').forEach(a => a.onclick = e => { e.preventDefault(); go(a.dataset.view); });
  try { bindSource(); } catch (e) { console.warn('导入卡片绑定失败', e); }
  bindSourceLinks();
  $$('[data-go]').forEach(b => b.onclick = () => go(b.dataset.go));

  $('#f_supplier').onchange = updateCodePreview;
  $('#f_category').oninput = () => { updateCatPath(); renderSkuTable(); };
  // 失焦时把历史写法（四件套/床褥/枕套…）归一到唯品会后台类目名
  $('#f_category').onchange = () => {
    const before = $('#f_category').value.trim();
    const after = normalizeCat(before);
    if (after !== before) {
      $('#f_category').value = after;
      toast(`「${before}」已归一到唯品会类目「${after}」`);
    }
    updateCatPath();
    renderSkuTable();
  };
  $('#btnAddSupplier').onclick = openSupplierModal;
  $('#btnAddSupplier2').onclick = openSupplierModal;
  if ($('#btnDelSupplier')) {
    $('#btnDelSupplier').onclick = () => {
      const sid = Number($('#f_supplier').value);
      if (!sid) return toast('当前没有可删除的供货商', true);
      deleteSupplier(sid);
    };
  }
  $('#modalCancel').onclick = () => $('#modal').classList.remove('show');
  $('#modalOk').onclick = submitSupplier;
  $('#modal').onclick = e => { if (e.target.id === 'modal') $('#modal').classList.remove('show'); };

  $('#btnAddSku').onclick = () => addSkuRow();
  $('#btnSaveProduct').onclick = saveProduct;

  $('#btnCartesian').onclick = () => {
    const box = $('#cartBox');
    box.style.display = box.style.display === 'none' ? 'block' : 'none';
  };
  $('#btnDoCartesian').onclick = () => {
    const colors = $('#cart_colors').value.split('\n').map(s => s.trim()).filter(Boolean);
    const specs = $('#cart_specs').value.split('\n').map(s => s.trim()).filter(Boolean);
    const cost = Number($('#cart_cost').value) || 0;
    if (!colors.length) return toast('至少填一个花色', true);
    const sp = specs.length ? specs : [''];
    colors.forEach(c => sp.forEach(s => skuRows.push({ color_name: c, spec: s, cost: cost || '' })));
    renderSkuTable();
    toast('已生成 ' + colors.length * sp.length + ' 行明细');
  };

  bindDesignEngine();
  bindImgCheck();
  $('#btnOpenTplDir').onclick = () => openPath(S.templateDir);

  $('#btnExport').onclick = doExport;
  if ($('#btnExportPricing')) $('#btnExportPricing').onclick = doExportPricing;
  $('#btnAudit').onclick = auditAll;
  $('#btnCleanAll').onclick = cleanAll;
  $('#btnPickAll').onclick = () => $$('.e-pick').forEach(i => i.checked = true);
  $('#btnPickNone').onclick = () => $$('.e-pick').forEach(i => i.checked = false);
  $('#btnSaveSettings').onclick = saveSettings;
  $('#btnTestAI').onclick = testAI;
  if ($('#btnTestVision')) $('#btnTestVision').onclick = testVision;
  if ($('#btnTestText')) $('#btnTestText').onclick = testText;
  if ($('#btnRefreshDesignStorage')) $('#btnRefreshDesignStorage').onclick = loadStorageStatus;
  if ($('#btnManageDesignStorage')) $('#btnManageDesignStorage').onclick = openStorageSettings;
  if ($('#btnRefreshStorage')) $('#btnRefreshStorage').onclick = loadStorageStatus;
  if ($('#btnCleanStorageCache')) $('#btnCleanStorageCache').onclick = () => runStorageCleanup('cache_only');
  if ($('#btnCleanStorageOldest')) $('#btnCleanStorageOldest').onclick = () => runStorageCleanup('oldest');
  ['#s_mult', '#s_discount', '#s_activity'].forEach(sel => { $(sel).oninput = updatePricePreview; });
  $('#s_rounding').onchange = updatePricePreview;
}

document.addEventListener('DOMContentLoaded', boot);
