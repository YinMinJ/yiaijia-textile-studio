const button = document.querySelector('#capture');
const status = document.querySelector('#status');

button.addEventListener('click', async () => {
  button.disabled = true;
  status.classList.remove('error');
  status.textContent = '正在读取当前商品，随后打开宜爱家预览…';
  try {
    const response = await chrome.runtime.sendMessage({ type: 'capture_active' });
    if (!response?.ok) throw new Error(response?.error || '商品采集失败，请重新打开商品页后再试。');
    status.textContent = '已采集「' + response.name + '」，请在宜爱家核对商品资料。';
  } catch (error) {
    status.classList.add('error');
    status.textContent = error.message || '采集失败，请重新打开商品页后再试。';
  } finally {
    button.disabled = false;
  }
});
