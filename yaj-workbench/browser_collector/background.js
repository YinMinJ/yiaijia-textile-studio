import { captureProduct } from './capture.js';

const WORKBENCH = 'https://jxcymj.asia';
const RECORD_PREFIX = 'source_capture:';
const MAX_AGE_MS = 5 * 60 * 1000;
const MAX_PENDING = 2;
const MAX_SESSION_BYTES = 8 * 1024 * 1024;
const NONCE = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
let captureBusy = false;

function sessionSize(record) {
  return JSON.stringify(record).length * 2;
}

async function pendingCaptures() {
  const stored = await chrome.storage.session.get(null);
  const valid = [];
  const expired = [];
  for (const [key, record] of Object.entries(stored)) {
    if (!key.startsWith(RECORD_PREFIX)) continue;
    if (!record || !Number.isFinite(record.createdAt) || Date.now() - record.createdAt > MAX_AGE_MS) {
      expired.push(key);
    } else {
      valid.push([key, record]);
    }
  }
  if (expired.length) await chrome.storage.session.remove(expired);
  return valid.sort((left, right) => left[1].createdAt - right[1].createdAt);
}

async function openCapture() {
  if (captureBusy) throw new Error('正在采集另一件商品，请稍候再试。');
  captureBusy = true;
  let destination;
  let recordKey;
  try {
    const [sourceTab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!sourceTab?.id || !/^https:\/\/detail\.zhaojiafang\.com\/goods\/[0-9]{1,32}\/?(?:[?#]|$)/.test(sourceTab.url || '')) {
      throw new Error('请在当前浏览器登录找家纺，并打开商品详情页后采集。');
    }
    const [result] = await chrome.scripting.executeScript({
      target: { tabId: sourceTab.id },
      func: captureProduct
    });
    const capture = result?.result;
    if (capture?.ok === false) {
      throw new Error(capture.error || '当前页面资料读取失败，请刷新商品页后重新采集。');
    }
    if (!capture?.html || !capture?.url || !capture?.name) {
      throw new Error('当前页面资料读取失败，请刷新商品页后重新采集。');
    }
    const nonce = crypto.randomUUID();
    destination = await chrome.tabs.create({ url: 'about:blank', active: false });
    const record = { nonce, capture, tabId: destination.id, createdAt: Date.now() };
    const incomingBytes = sessionSize(record);
    if (incomingBytes > MAX_SESSION_BYTES) throw new Error('商品资料过大，请使用工作台的保存网页导入功能。');
    const pending = await pendingCaptures();
    let storedBytes = pending.reduce((total, [, item]) => total + sessionSize(item), 0);
    const remove = [];
    while (pending.length >= MAX_PENDING || storedBytes + incomingBytes > MAX_SESSION_BYTES) {
      const [key, item] = pending.shift();
      remove.push(key);
      storedBytes -= sessionSize(item);
    }
    if (remove.length) await chrome.storage.session.remove(remove);
    recordKey = RECORD_PREFIX + nonce;
    await chrome.storage.session.set({ [recordKey]: record });
    await chrome.tabs.update(destination.id, { url: WORKBENCH + '/#source-capture=' + nonce, active: true });
    return { ok: true, name: capture.name };
  } catch (error) {
    if (recordKey) await chrome.storage.session.remove(recordKey);
    if (destination?.id) await chrome.tabs.remove(destination.id).catch(() => {});
    throw error;
  } finally {
    captureBusy = false;
  }
}

async function readCapture(message, sender) {
  if (!NONCE.test(message.nonce || '') || !sender.tab?.id || sender.frameId !== 0) {
    throw new Error('采集记录无效，请回到商品页重新采集。');
  }
  const tabUrl = new URL(sender.tab.url || sender.url || 'about:blank');
  if (tabUrl.origin !== WORKBENCH || tabUrl.pathname !== '/') {
    throw new Error('请在采集组件打开的宜爱家页面接收商品。');
  }
  if (message.type === 'take_capture' && tabUrl.hash !== '#source-capture=' + message.nonce) {
    throw new Error('请在采集组件打开的宜爱家页面接收商品。');
  }
  if (message.type === 'ack_capture' && tabUrl.hash && tabUrl.hash !== '#source-capture=' + message.nonce) {
    throw new Error('请在采集组件打开的宜爱家页面确认商品。');
  }
  await pendingCaptures();
  const key = RECORD_PREFIX + message.nonce;
  const record = (await chrome.storage.session.get(key))[key];
  if (!record || record.tabId !== sender.tab.id || record.nonce !== message.nonce) {
    throw new Error('采集记录已过期，请回到商品页重新采集。');
  }
  if (message.type === 'ack_capture') {
    await chrome.storage.session.remove(key);
    return { ok: true };
  }
  return { ok: true, capture: record.capture };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id || !message || typeof message !== 'object') return;
  let response;
  if (message.type === 'capture_active' && sender.url === chrome.runtime.getURL('popup.html')) {
    response = openCapture();
  } else if (message.type === 'take_capture' || message.type === 'ack_capture') {
    response = readCapture(message, sender);
  } else {
    return;
  }
  response.then(sendResponse).catch(error => sendResponse({ ok: false, error: error.message || '采集失败，请重新打开商品页后再试。' }));
  return true;
});
