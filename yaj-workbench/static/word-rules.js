/* 违禁词管理。复用工作台的 api、esc、toast 和路由。 */
const WordRules = (() => {
  const url = '/api/compliance/rules';
  const pageSize = 20;
  const el = id => document.getElementById('wr_' + id);
  let state = null, tab = 'custom', page = 0, editing = null, busy = false, testId = 0;

  function error(message = '') {
    el('error').textContent = message;
    el('error').hidden = !message;
    if (message) toast(message, true);
  }
  function lock(value) {
    busy = value;
    el('editor').inert = el('rows').inert = value;
    el('save').disabled = !state || value;
    el('refresh').disabled = value;
    el('refresh').textContent = value ? '处理中…' : '刷新';
  }
  function clearTest() {
    ++testId;
    el('result').hidden = true;
    el('check').disabled = false;
  }
  function method(row) {
    return row.review_only ? 'review' : row.replacement ? 'replace' : 'remove';
  }
  function rowHtml(row, index) {
    const system = tab === 'builtin';
    const name = system ? row.label : row.word;
    const detail = system ? row.example : row.note;
    const action = row.enabled ? '停用' : '启用';
    const replacement = row.review_only ? '<span class="wr-review">仅提醒</span>'
      : row.replacement ? '换成「' + esc(row.replacement) + '」' : '删除命中词';
    return `<div class="wr-row" data-row="${index}">
      <div class="wr-name"><strong>${esc(name)}</strong>${detail ? '<div class="hint">' + esc(detail) + '</div>' : ''}</div>
      <div class="wr-change">${replacement}</div>
      <button class="wr-switch" type="button" role="switch" aria-checked="${row.enabled}" aria-label="${action}「${esc(name)}」" data-action="toggle">
        <span></span>${row.enabled ? '已启用' : '已停用'}
      </button>
      ${system ? '' : `<div class="wr-line wr-row-actions">
        <button class="wr-link" type="button" data-action="edit">编辑</button>
        <button class="wr-link wr-danger" type="button" data-action="delete">删除</button>
      </div>`}
    </div>`;
  }
  function render(reset = false) {
    if (!state) return;
    if (reset) page = 0;
    const system = tab === 'builtin';
    for (const key of ['custom', 'builtin']) {
      el(key).setAttribute('aria-pressed', String(tab === key));
      el(key).querySelector('span').textContent = state[key].length;
    }
    el('search').placeholder = system ? '搜索规则、例词或替换内容' : '搜索词、替换内容或核实事项';
    el('method').querySelector('[value="review"]').hidden = system;
    const key = el('search').value.trim().toLowerCase();
    const mode = el('method').value;
    const status = el('filter').value;
    const rows = state[tab].map((row, index) => ({row, index})).filter(({row}) =>
      (!mode || method(row) === mode) &&
      (!status || (status === 'on') === row.enabled) &&
      (!key || [row.word, row.replacement, row.label, row.example, row.note].some(s => s && s.toLowerCase().includes(key))));
    const pages = Math.ceil(rows.length / pageSize);
    page = Math.max(0, Math.min(page, pages - 1));
    const start = page * pageSize;
    el('summary').textContent = system
      ? `启用 ${state.builtin.length - state.disabled.length} 条内置规则。每行控制整条规则，例词可能被多条规则命中。`
      : `已启用 ${state.custom_count} 个自定义词（其中 ${state.review_count ?? 0} 个仅提醒）、${state.total_rules - state.custom_count} 条内置规则。保存后对整个工作台生效。`;
    if (key || status || mode) el('summary').textContent += ` 筛选结果共 ${rows.length} 条。`;
    el('rows').classList.toggle('wr-system', system);
    el('rows').innerHTML = rows.length
      ? `<div class="wr-row wr-head"><div>${system ? '规则及例词' : '违禁词'}</div><div>处理方式</div><div>状态</div>${system ? '' : '<div>操作</div>'}</div>`
        + rows.slice(start, start + pageSize).map(({row, index}) => rowHtml(row, index)).join('')
      : !system && !state.custom.length
        ? '<div class="wr-empty"><b>还没有自定义词</b><span>在上方添加第一个词，或先查看工作台的内置规则。</span><button class="wr-link" data-action="builtin" type="button">查看内置规则 →</button></div>'
        : '<div class="wr-empty">未找到匹配的规则<button class="wr-link" data-action="reset" type="button">清除筛选</button></div>';
    el('pager').hidden = pages < 2;
    el('page').textContent = `共 ${rows.length} 条 · 第 ${page + 1} / ${pages} 页`;
    el('prev').disabled = !page;
    el('next').disabled = page + 1 >= pages;
  }
  function switchTo(key) {
    tab = key;
    el('search').value = el('filter').value = el('method').value = '';
    render(true);
  }
  function syncMode() {
    const review = el('review_only').checked;
    el('auto_fields').hidden = el('replacement').disabled = review;
    el('review_help').hidden = !review;
  }
  function edit(row) {
    editing = row;
    el('title').textContent = row ? '编辑违禁词' : '新增违禁词';
    el('note').textContent = row ? (row.enabled ? '已启用' : '已停用') : '每行一个，可批量粘贴';
    el('save').textContent = row ? '保存修改' : '添加并启用';
    el('cancel').hidden = !row;
    el('words').value = row?.word || '';
    el('replacement').value = row?.replacement || '';
    el(row?.review_only ? 'review_only' : 'auto').checked = true;
    syncMode();
    if (row) {
      el('words').focus({ preventScroll: true });
      $('.main').scrollTop = 0;
    }
  }
  async function load(force = false) {
    if (busy || (editing && !force)) return;
    if (editing && !confirm('重新加载会取消当前编辑，继续吗？')) return;
    lock(true);
    error();
    clearTest();
    try {
      const latest = await api(url, {cache: 'no-store'});
      if (!latest.ok || !Array.isArray(latest.builtin)) throw new Error('读取词表失败，请刷新重试');
      state = latest;
      if (editing) edit(null);
      render();
    } catch (e) {
      if (!state) el('summary').textContent = '未读取到词表';
      error(e.message);
    } finally { lock(false); }
  }
  async function save(custom, disabled, message, fromEditor = false) {
    if (!state || busy) return;
    lock(true);
    error();
    try {
      const saved = await api(url, {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({revision: state.revision, custom, disabled}),
      });
      if (!saved.ok || !saved.revision) throw new Error('保存结果未知，请刷新词表核对');
      state = saved;
      clearTest();
      if (fromEditor) {
        edit(null);
        switchTo('custom');
      } else render();
      toast(message);
    } catch (e) {
      error(e.message);
    } finally { lock(false); }
  }
  function submit(event) {
    event.preventDefault();
    if (!state || busy) return;
    const words = el('words').value.split(/\r?\n/).map(w => w.trim()).filter(Boolean);
    if (!words.length) return error('请填写违禁词');
    if (editing && words.length !== 1) return error('编辑时请只填写一个词');
    const review_only = el('review_only').checked;
    const replacement = review_only ? '' : el('replacement').value.trim();
    const custom = state.custom.slice();
    if (editing) {
      const idx = custom.indexOf(editing);
      if (idx < 0) return error('词表已变化，请刷新后重试');
      custom[idx] = {...editing, word: words[0], replacement, review_only};
      if (editing.word !== words[0]) delete custom[idx].note;
    } else {
      if (words.length + custom.length > 1000) return error('最多可保存 1000 个自定义词');
      custom.unshift(...words.map(word => ({word, replacement, review_only, enabled: true})));
    }
    save(custom, state.disabled, editing ? '修改已保存' : `已添加并启用 ${words.length} 个词`, true);
  }
  function act(event) {
    const button = event.target.closest('[data-action]');
    if (!button || busy || !state) return;
    const action = button.dataset.action;
    if (action === 'builtin') return switchTo('builtin');
    if (action === 'reset') return switchTo(tab);
    const index = Number(button.closest('[data-row]').dataset.row);
    const row = state[tab][index];
    if (editing) return error('请先保存或取消正在编辑的词');
    if (action === 'edit') {
      if ((el('words').value || el('replacement').value) && !confirm('切换到编辑会清空尚未添加的内容，继续吗？')) return;
      error();
      return edit(row);
    }
    const custom = state.custom.slice();
    const disabled = new Set(state.disabled);
    if (action === 'delete') {
      if (!confirm(`确定删除自定义词「${row.word}」吗？`)) return;
      custom.splice(index, 1);
      return save(custom, state.disabled, '已删除自定义词');
    }
    if (tab === 'builtin') {
      if (row.enabled && !confirm(`确定停用整条「${row.label}」规则吗？\n包含例词「${row.example}」。此操作影响整个工作台。`)) return;
      if (row.enabled) disabled.add(row.id);
      else disabled.delete(row.id);
    } else custom[index] = {...row, enabled: !row.enabled};
    save(custom, [...disabled], row.enabled ? '已停用' : '已启用');
  }
  async function preview(event) {
    event.preventDefault();
    const text = el('sample').value;
    if (!text.trim()) return toast('请填写测试文案', true);
    const id = ++testId;
    el('check').disabled = true;
    try {
      const data = await api('/api/compliance/check', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({text}),
      });
      if (id !== testId) return;
      const {hits, reviews = [], cleaned} = data;
      const parts = [];
      if (hits.length) {
        parts.push('<div><b>自动处理</b> ' + hits.map(h => '<span>' + esc(h.word) + '</span>').join(' ') + '</div>');
      }
      if (reviews.length) {
        parts.push('<div class="wr-reviews"><b>仅提醒 · 保留原文，请人工核实</b>' +
          reviews.map(r => '<div><span>' + esc(r.word) + '</span> ' + esc(r.note || '') + '</div>').join('') + '</div>');
      }
      if (!parts.length) parts.push('<b>未命中违禁词</b>');
      parts.push('<div><b>处理后</b> ' + (esc(cleaned) || '（内容为空）') + '</div>');
      el('result').innerHTML = parts.join('');
      el('result').hidden = false;
    } catch (e) {
      if (id === testId) toast(e.message, true);
    } finally { if (id === testId) el('check').disabled = false; }
  }
  el('editor').onsubmit = submit;
  el('auto').onchange = el('review_only').onchange = syncMode;
  syncMode();
  el('test').onsubmit = preview;
  el('sample').oninput = clearTest;
  el('example').onclick = () => {
    clearTest();
    el('sample').value = '100%棉恒温枕套，云感系列';
    el('sample').focus();
  };
  el('cancel').onclick = () => { edit(null); error(); };
  el('refresh').onclick = () => load(true);
  for (const key of ['custom', 'builtin']) el(key).onclick = () => switchTo(key);
  el('method').onchange = el('filter').onchange = el('search').oninput = () => render(true);
  el('rows').onclick = act;
  el('prev').onclick = () => { page--; render(); el('search').focus(); };
  el('next').onclick = () => { page++; render(); el('search').focus(); };
  return {load};
})();
