// CDP 真实设备模拟截图 + 溢出体检（一次跑完多档视口）
// 用法: node _shot.js [url] [outDir]
const http = require('http');
const fs = require('fs');
const path = require('path');

const PORT = 9333;
const URL_ = process.argv[2] || 'http://127.0.0.1:8787/';
const OUT = process.argv[3] || path.join(__dirname, '..', 'docs', 'screenshots', 'regress');

const DEVICES = [
  { name: 'desktop-1440', w: 1440, h: 900, mobile: false },
  { name: 'tablet-820', w: 820, h: 1180, mobile: true },
  { name: 'phone-390', w: 390, h: 844, mobile: true },
  { name: 'phone-320', w: 320, h: 640, mobile: true },
];

const get = (p, method = 'GET') => new Promise((res, rej) => {
  const req = http.request({ host: '127.0.0.1', port: PORT, path: p, method }, r => {
    let s = ''; r.on('data', d => s += d); r.on('end', () => { try { res(JSON.parse(s)); } catch (e) { res(s); } });
  });
  req.on('error', rej); req.end();
});
const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const nt = await get('/json/new?about:blank', 'PUT');
  if (!nt || !nt.webSocketDebuggerUrl) { console.log('FAIL new tab'); process.exit(1); }
  const ws = new WebSocket(nt.webSocketDebuggerUrl);
  let id = 0; const pending = new Map();
  ws.onmessage = e => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } };
  await new Promise(r => ws.onopen = r);
  const send = (method, params) => new Promise(res => { const mid = ++id; pending.set(mid, res); ws.send(JSON.stringify({ id: mid, method, params })); });
  const ev = async expr => {
    const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true, userGesture: true });
    return r.result && r.result.result ? r.result.result.value : null;
  };

  await send('Page.enable');
  await send('Runtime.enable');

  for (const d of DEVICES) {
    await send('Emulation.setDeviceMetricsOverride', { width: d.w, height: d.h, deviceScaleFactor: 1, mobile: d.mobile });
    await send('Page.navigate', { url: 'about:blank' });
    await sleep(300);
    await send('Page.navigate', { url: URL_ });
    await sleep(7000);

    const rep = await ev(`(() => {
      const vw = innerWidth, bad = [];
      document.querySelectorAll('*').forEach(el => {
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) return;
        if (r.right > vw + 1 || r.left < -1) {
          bad.push({ t: el.tagName.toLowerCase(), c: (el.className||'').toString().slice(0,34), id: el.id||'',
                     l: Math.round(r.left), r: Math.round(r.right) });
        }
      });
      const g = document.querySelector('.free-grid');
      return {
        vw, docW: document.documentElement.scrollWidth, bodyW: document.body.scrollWidth,
        sideW: Math.round((document.querySelector('.side')||{getBoundingClientRect:()=>({width:0})}).getBoundingClientRect().width),
        cols: g ? getComputedStyle(g).gridTemplateColumns : '',
        cards: document.querySelectorAll('#freeGrid .fc').length,
        covers: [...document.querySelectorAll('#freeGrid img')].filter(i=>i.complete&&i.naturalWidth>0).length,
        bad: bad.slice(0, 12)
      };
    })()`);

    const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
    const file = path.join(OUT, d.name + '.png');
    if (shot.result && shot.result.data) fs.writeFileSync(file, Buffer.from(shot.result.data, 'base64'));

    const overflow = rep.docW > rep.vw + 1 || rep.bodyW > rep.vw + 1;
    console.log(`${d.name.padEnd(13)} vw=${rep.vw} docW=${rep.docW} bodyW=${rep.bodyW} side=${rep.sideW} 列=${rep.cols} 卡片=${rep.cards} 封面=${rep.covers} ${overflow ? '❌溢出' : '✅'}`);
    if (rep.bad.length) console.log('   溢出元素:', JSON.stringify(rep.bad));
  }

  await send('Page.close');
  process.exit(0);
})().catch(e => { console.log('ERR', e.message); process.exit(1); });
