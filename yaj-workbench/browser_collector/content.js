(() => {
  const match = location.hash.match(/^#source-capture=([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$/);
  if (location.origin !== 'https://jxcymj.asia' || location.pathname !== '/' || !match) return;
  const nonce = match[1];
  let sending = false;
  let completed = false;
  let pingTimer;

  function post(type, payload = {}) {
    window.postMessage({ type, nonce, ...payload }, location.origin);
  }

  async function sendCapture() {
    if (sending || completed) return;
    sending = true;
    clearInterval(pingTimer);
    try {
      const response = await chrome.runtime.sendMessage({ type: 'take_capture', nonce });
      if (!response?.ok || !response.capture) throw new Error(response?.error || '采集记录无法读取，请重新采集。');
      const { url, html } = response.capture;
      post('yaj-source-capture', { url, html });
    } catch (error) {
      post('yaj-source-capture-error', { error: error.message || '商品资料传递失败，请重新采集。' });
    }
  }

  window.addEventListener('message', async event => {
    if (event.source !== window || event.origin !== location.origin || event.data?.nonce !== nonce) return;
    if (event.data.type === 'yaj-source-capture-ready') await sendCapture();
    if (event.data.type === 'yaj-source-capture-result' && event.data.ok === true && !completed) {
      completed = true;
      clearInterval(pingTimer);
      await chrome.runtime.sendMessage({ type: 'ack_capture', nonce }).catch(() => {});
    }
  });
  const startedAt = Date.now();
  pingTimer = setInterval(() => {
    if (Date.now() - startedAt > 30000) {
      clearInterval(pingTimer);
      post('yaj-source-capture-error', { error: '工作台加载超时，请刷新当前页面接收商品资料。' });
      return;
    }
    post('yaj-source-capture-ping');
  }, 500);
  post('yaj-source-capture-ping');
})();
