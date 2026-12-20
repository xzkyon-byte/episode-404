// 用 Chrome DevTools Protocol 驱动真实浏览器验证渠道化改造（不依赖截图时机）
// 用法: node cdp-check.js
const http = require('http');

const PORT = 9333;
function get(path) {
  return new Promise((res, rej) => {
    http.get({ host: '127.0.0.1', port: PORT, path }, r => {
      let s = '';
      r.on('data', d => s += d);
      r.on('end', () => { try { res(JSON.parse(s)); } catch (e) { res(s); } });
    }).on('error', rej);
  });
}
const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  // 等 Chrome 起来
  let tabs = null;
  for (let i = 0; i < 40; i++) {
    try { tabs = await get('/json/list'); if (Array.isArray(tabs) && tabs.length) break; } catch (e) { }
    await sleep(300);
  }
  if (!tabs) { console.log('FAIL: 拿不到调试目标'); process.exit(1); }
  const page = tabs.find(t => t.type === 'page');
  if (!page) { console.log('FAIL: 没有 page 目标'); process.exit(1); }

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
  };
  await new Promise(r => ws.onopen = r);
  function send(method, params) {
    const mid = ++id;
    return new Promise(res => { pending.set(mid, res); ws.send(JSON.stringify({ id: mid, method, params })); });
  }
  async function ev(expr) {
    const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true });
    if (r.result && r.result.exceptionDetails) return { error: r.result.exceptionDetails.text };
    return r.result && r.result.result ? r.result.result.value : undefined;
  }

  await send('Page.enable');
  await send('Runtime.enable');
  // 后台标签会节流渲染，loading=lazy 的封面永远不加载 → 会误报「全失败」。
  // 必须把目标标签切到前台并开启焦点模拟，再统计。
  await send('Page.bringToFront');
  await send('Emulation.setFocusEmulationEnabled', { enabled: true });
  await send('Page.navigate', { url: 'http://127.0.0.1:8787/' });
  await sleep(3000);

  // 封面统计依赖「限时免费池」，只有 dramlyx 有；localStorage 记着上次选的 narto 时
  // 首屏就没有 freeGrid，会误报 total:0。先锚定到 dramlyx 再统计。
  const anchored = await ev(`(async () => {
    const b = [...document.querySelectorAll('#chList .ch-item')]
      .find(x => x.querySelector('.ch-nm') && x.querySelector('.ch-nm').textContent === 'Dramlyx');
    if (b && !b.classList.contains('active')) { b.click(); await new Promise(r=>setTimeout(r,7000)); }
    return typeof CH !== 'undefined' ? CH : 'undef';
  })()`);
  if (anchored !== 'dramlyx') console.log('WARN 未能锚定到 dramlyx，当前 =', anchored);
  await sleep(500);

  // 等所有封面 settle（最多 25 秒）。图表都是 loading=lazy，整页滚一遍再统计，
  // 否则视口外的图永远 complete=false，会被误判成「加载失败」
  const coverStats = await ev(`(async () => {
    const imgs = [...document.querySelectorAll('#freeGrid img')];
    for (let y = 0; y < document.body.scrollHeight; y += 500) {
      window.scrollTo(0, y);
      await new Promise(r => setTimeout(r, 350));
    }
    window.scrollTo(0, 0);
    const t0 = Date.now();
    while (Date.now() - t0 < 25000) {
      if (imgs.every(i => i.complete && i.naturalWidth > 0)) break;
      await new Promise(r => setTimeout(r, 300));
    }
    const ok = imgs.filter(i => i.complete && i.naturalWidth > 0).length;
    return {total: imgs.length, ok, bad: imgs.length - ok,
            titles: [...document.querySelectorAll('#freeGrid .fc-name')].slice(0,3).map(e=>e.textContent)};
  })()`);
  console.log('COVERS', JSON.stringify(coverStats));

  // 侧栏
  const side = await ev(`(() => {
    const chs = [...document.querySelectorAll('#chList .ch-item')].map(b => ({
      name: b.querySelector('.ch-nm').textContent,
      count: b.querySelector('.ch-n').textContent,
      active: b.classList.contains('active')
    }));
    const nav = [...document.querySelectorAll('.sn-item')].map(b => b.dataset.tab + (b.classList.contains('active')?'*':''));
    return {channels: chs, nav, hdr: document.getElementById('hdrTitle').textContent,
            credHidden: document.getElementById('btnCred').classList.contains('hidden')};
  })()`);
  console.log('SIDEBAR', JSON.stringify(side));

  // 切到 Narto
  await ev(`(() => {
    const b = [...document.querySelectorAll('#chList .ch-item')].find(x => x.querySelector('.ch-nm').textContent === 'Narto');
    b.click();
  })()`);
  await sleep(6000);
  const afterSwitch = await ev(`(() => {
    const chs = [...document.querySelectorAll('#chList .ch-item')].map(b => b.querySelector('.ch-nm').textContent + (b.classList.contains('active')?'*':''));
    const freeCard = document.getElementById('freeGrid').closest('.card');
    return {channels: chs, freeHidden: freeCard.classList.contains('hidden'),
            hdr: document.getElementById('hdrTitle').textContent,
            allInfo: document.getElementById('allInfo').textContent.trim(),
            allTitles: [...document.querySelectorAll('#allGrid .fc-name')].slice(0,3).map(e=>e.textContent)};
  })()`);
  console.log('AFTER_SWITCH_NARTO', JSON.stringify(afterSwitch));

  // 切回 dramlyx 并打开档案
  await ev(`(() => {
    const b = [...document.querySelectorAll('#chList .ch-item')].find(x => x.querySelector('.ch-nm').textContent === 'Dramlyx');
    b.click();
  })()`);
  await sleep(3000);
  await ev(`document.querySelector('.sn-item[data-tab="lib"]').click()`);
  await sleep(4000);

  const lib = await ev(`(() => {
    const cards = [...document.querySelectorAll('#libGrid .lc')];
    const withBadge = cards.filter(c => c.querySelector('.ch-badge.on'));
    return {
      count: cards.length,
      badges: withBadge.map(c => ({
        title: c.querySelector('.lc-name').textContent,
        badge: c.querySelector('.ch-badge').textContent,
        dots: c.querySelectorAll('.cb-dot').length
      })),
      libCnt: document.getElementById('libCnt').textContent,
      hdr: document.getElementById('hdrTitle').textContent
    };
  })()`);
  console.log('LIB', JSON.stringify(lib));

  // 同名不同剧：Fatal Obsession 在 dramlyx 是 60 集（Isabella/Nicholas），
  // narto 是 80 集（Alexis/Damon），简介完全对不上 → 档案里必须拆成两张卡，
  // 各带「同名·不同剧」小标，而不是合成一张「2 渠道」
  const split = await ev(`(() => {
    const cards = [...document.querySelectorAll('#libGrid .lc')]
      .filter(c => /fatal obsession/i.test((c.querySelector('.lc-name') || {}).textContent || ''));
    return {
      cards: cards.length,
      detail: cards.map(c => ({
        eps: ((c.querySelector('.fc-badge') || {}).textContent || '').trim(),
        split: (c.querySelector('.split-tag') || {}).textContent || '',
        badge: (c.querySelector('.ch-badge') ? c.querySelector('.ch-badge').textContent : '')
      }))
    };
  })()`);
  console.log('SAME_NAME_SPLIT', JSON.stringify(split));

  // 打开 80 集那张（narto）：组里只有 1 个渠道，渠道 tab 必须隐藏
  const probe = await ev(`(async () => {
    const cards = [...document.querySelectorAll('#libGrid .lc')]
      .filter(c => /fatal obsession/i.test(c.querySelector('.lc-name').textContent));
    const card = cards.find(c => /\\b80\\b/.test(c.textContent)) || cards[0];
    if (!card) return {error: 'no card'};
    card.click();
    await new Promise(r => setTimeout(r, 3500));
    const bar = document.getElementById('lmChBar');
    return {
      barHidden: bar.classList.contains('hidden'),
      tabs: [...document.querySelectorAll('#lmChs .lm-ch')].map(b => ({
        name: b.textContent.trim(), active: b.classList.contains('active')
      })),
      title: document.getElementById('lmTitle').textContent,
      eps: document.querySelectorAll('#lmEps .ec').length
    };
  })()`);
  console.log('DETAIL_NARTO_80', JSON.stringify(probe));

  // 再打开 60 集那张（dramlyx）：同样是独立一组
  const probe2 = await ev(`(async () => {
    document.getElementById('libModal').classList.add('hidden');
    const cards = [...document.querySelectorAll('#libGrid .lc')]
      .filter(c => /fatal obsession/i.test(c.querySelector('.lc-name').textContent));
    const card = cards.find(c => /\\b60\\b/.test(c.textContent)) || cards[1];
    if (!card) return {error: 'no card'};
    card.click();
    await new Promise(r => setTimeout(r, 3500));
    return {
      tabs: [...document.querySelectorAll('#lmChs .lm-ch')].map(b => b.textContent.trim()),
      title: document.getElementById('lmTitle').textContent,
      eps: document.querySelectorAll('#lmEps .ec').length
    };
  })()`);
  console.log('DETAIL_DRAMLYX_60', JSON.stringify(probe2));

  // 在档案页切渠道：档案是跨渠道总览，切渠道不该重新渲染列表
  await ev(`document.getElementById('libModal').classList.add('hidden')`);
  await ev(`window.__mark = document.querySelector('#libGrid .lc')`);
  await ev(`(() => {
    const b = [...document.querySelectorAll('#chList .ch-item')].find(x => x.querySelector('.ch-nm').textContent === 'Narto');
    b.click();
  })()`);
  await sleep(2500);
  console.log('LIB_SWITCH_STABLE', JSON.stringify(await ev(`(() => ({
    sameNode: window.__mark === document.querySelector('#libGrid .lc'),
    cards: document.querySelectorAll('#libGrid .lc').length,
    hdr: document.getElementById('hdrTitle').textContent,
    sub: document.getElementById('hdrSub').textContent
  }))()`)));

  // 扫描页：当前渠道是 Narto 时粘一条 dramlyx 链接，必须由 dramlyx 接住（跨渠道自动识别）
  await ev(`document.querySelector('.sn-item[data-tab="parse"]').click()`);
  await sleep(600);
  const scan = await ev(`(async () => {
    document.getElementById('url').value = 'https://dramlyx.com/drama/d-4b89a365';
    document.getElementById('btnParse').click();
    await new Promise(r => setTimeout(r, 9000));
    return {
      chipCh: (document.querySelector('#chips .chip.ch') || {}).textContent,
      chips: (document.getElementById('chips').textContent || '').replace(/\\s+/g, ' ').trim(),
      eps: document.querySelectorAll('#eps .ep').length,
      sub: document.getElementById('hdrSub').textContent
    };
  })()`);
  console.log('SCAN_CROSS_CHANNEL', JSON.stringify(scan));

  // 反向：当前渠道 dramlyx 时粘 narto 链接
  const scan2 = await ev(`(async () => {
    document.querySelectorAll('#chList .ch-item').forEach(b => {
      if (b.querySelector('.ch-nm').textContent === 'Dramlyx') b.click();
    });
    await new Promise(r => setTimeout(r, 1800));
    document.getElementById('url').value = 'https://narto-drama.com/detail/watch/fatal-obsession';
    document.getElementById('btnParse').click();
    await new Promise(r => setTimeout(r, 12000));
    return {
      chipCh: (document.querySelector('#chips .chip.ch') || {}).textContent,
      eps: document.querySelectorAll('#eps .ep').length
    };
  })()`);
  console.log('SCAN_REVERSE', JSON.stringify(scan2));

  ws.close();
  process.exit(0);
})().catch(e => { console.log('ERR', e.message); process.exit(1); });
