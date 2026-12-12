// This function is serialized into the selected product tab by chrome.scripting.
// Keep every dependency inside the function so it also works in an isolated world.
export function captureProduct() {
  try {
    const pageUrl = new URL(location.href);
    const path = pageUrl.pathname.match(/^\/goods\/([0-9]{1,32})\/?$/);
    if (pageUrl.origin !== 'https://detail.zhaojiafang.com' || !path || !/[1-9]/.test(path[1])) {
      throw new Error('请先在找家纺登录，并打开要采集的商品详情页。');
    }
    const productId = path[1].replace(/^0+(?=\d)/, '');
    const elements = document.querySelectorAll('script#__NEXT_DATA__');
    if (elements.length !== 1) {
      throw new Error('当前页面尚未提供商品资料，请完成登录或平台验证，打开商品页后重新采集。');
    }
    const sourceText = elements[0].textContent || '';
    if (new TextEncoder().encode(sourceText).byteLength > 8 * 1024 * 1024) {
      throw new Error('当前商品页面资料过大，请刷新商品页后重试。');
    }
    let documentData;
    try {
      documentData = JSON.parse(sourceText);
    } catch (_) {
      throw new Error('当前商品页面资料无法解析，请刷新商品页后重试。');
    }
    const info = documentData?.props?.pageProps?.goodsInfo;
    const detail = info?.goods_detail;
    if (!detail || typeof detail !== 'object' || Array.isArray(detail)) {
      throw new Error('当前页面尚未提供商品资料，请完成登录或平台验证，打开商品页后重新采集。');
    }
    if (String(detail.goods_id || '') !== productId) {
      throw new Error('商品页切换后的编号尚未同步，请刷新当前商品页，再点击采集。');
    }
    const name = typeof detail.spu_name === 'string' && detail.spu_name.trim()
      || typeof detail.sku_name === 'string' && detail.sku_name.trim();
    if (!name) {
      throw new Error('当前页面缺少商品名称，请确认商品可以正常查看。');
    }

    function fields(record, names) {
      const entries = names.filter(key => record && Object.hasOwn(record, key))
        .map(key => [key, record[key]])
        .filter(([, value]) => value === null || ['string', 'number', 'boolean'].includes(typeof value));
      return Object.fromEntries(entries);
    }

    const product = {
      goods_detail: fields(detail, ['goods_id', 'goods_commonid', 'spu_name', 'sku_name']),
      store: fields(info.store, ['store_name']),
      gc: Array.isArray(info.gc) ? info.gc.map(node => fields(node, ['gc_name'])) : []
    };
    if (Array.isArray(detail.images)) {
      product.goods_detail.images = detail.images.filter(image => typeof image === 'string');
    }
    if (info.spec !== undefined && info.spec !== null) {
      const sourceSpec = info.spec;
      if (typeof sourceSpec !== 'object' || Array.isArray(sourceSpec)) {
        throw new Error('当前商品规格格式已变化，请刷新页面后重试。');
      }
      product.spec = {};
      if (sourceSpec.spec !== undefined) {
        if (!Array.isArray(sourceSpec.spec)) {
          throw new Error('当前商品规格标签无法读取，请刷新页面后重试。');
        }
        product.spec.spec = sourceSpec.spec.map(dimension => {
          if (!dimension || typeof dimension !== 'object' || !Array.isArray(dimension.spec)) {
            throw new Error('当前商品规格标签无法读取，请刷新页面后重试。');
          }
          return {
            ...fields(dimension, ['sp_id', 'sp_name', 'is_color']),
            spec: dimension.spec.map(value => fields(value, ['sp_value_id', 'sp_value', 'sp_image']))
          };
        });
      }
      if (sourceSpec.data !== undefined) {
        if (!sourceSpec.data || typeof sourceSpec.data !== 'object' || Array.isArray(sourceSpec.data)) {
          throw new Error('当前商品规格组合无法读取，请刷新页面后重试。');
        }
        product.spec.data = Object.fromEntries(Object.entries(sourceSpec.data).map(([colorId, sizes]) => {
          if (!sizes || typeof sizes !== 'object' || Array.isArray(sizes)) {
            throw new Error('当前商品花色与尺码组合无法读取，请刷新页面后重试。');
          }
          const rows = Object.fromEntries(Object.entries(sizes).map(([sizeId, sku]) => {
            if (!sku || typeof sku !== 'object' || Array.isArray(sku)) {
              throw new Error('当前商品规格明细无法读取，请刷新页面后重试。');
            }
            return [sizeId, fields(sku, ['goods_id', 'goods_price', 'goods_storage',
              'goods_state', 'goods_weight', 'goods_image'])];
          }));
          return [colorId, rows];
        }));
      }
    }
    const json = JSON.stringify({ props: { pageProps: { goodsInfo: product } } })
      .replace(/</g, '\\u003c');
    const html = '<!doctype html><meta charset="utf-8">'
      + '<script id="__NEXT_DATA__" type="application/json">' + json + '</script>';
    if (new TextEncoder().encode(html).byteLength > 4 * 1024 * 1024) {
      throw new Error('商品资料超过 4 MB，请先使用工作台的保存网页导入功能。');
    }
    return { ok: true, url: 'https://detail.zhaojiafang.com/goods/' + productId, html, name };
  } catch (error) {
    return { ok: false, error: error.message || '当前页面资料读取失败，请刷新商品页后重新采集。' };
  }
}
