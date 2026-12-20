#!/usr/bin/env python3
"""短剧平台 · 接收端（单文件，只用标准库）

放在你的网站服务器上跑起来，下载器就能把资源库里的剧「同步」过来：

    python site_receiver.py --port 9000 --key <那把同步密钥>

它做什么：
  · 收下载器推来的剧（元数据 + 封面地址 + 每集播放地址），存成 data/dramas.json
  · 自带一个简单前台：/            列表（封面墙）
                      /d/<id>       详情 + 选集 + 播放器
  · 播放交给下载器那边：视频文件和签名地址都还在它身上，
    这里只存清单 —— 所以这台机器不用几 T 硬盘。

接口（下载器调它）：
  POST /api/sync/ping     鉴权 X-Sync-Key → {"ok":true,"site":"…","version":"1.0","count":n}
  POST /api/sync/drama    鉴权 X-Sync-Key，body={v,key,base,drama,episodes} → {"ok":true}
  POST /api/sync/del      鉴权 X-Sync-Key，body={id} → 下架一部

把这段命令丢进 systemd/supervisor 就是一个能跑的小站；
要接自己已有的系统，照着上面两个接口实现即可，字段见 data/dramas.json。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "1.0"
LOCK = threading.Lock()

ARGS = None
DATA_FILE: Path = Path("data/dramas.json")
COVER_DIR: Path = Path("data/covers")


# ---------------------------------------------------------------- 存储
def load() -> dict:
    if not DATA_FILE.exists():
        return {}
    try:
        d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save(d: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DATA_FILE)


def grab_cover(did: str, url: str) -> None:
    """封面在同步时存一份到本地。

    站上几十上百张封面如果每次打开页面都回下载机去拉，首屏要等半天，
    而且下载机那边的源站 CDN 有防盗链/限流，挂了站上就一片破图。
    存成本地文件以后，前台的 <img> 就是纯静态，快且不依赖任何人。
    """
    if not url.startswith(("http://", "https://")):
        return
    try:
        COVER_DIR.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
        if len(data) < 512:
            return
        ext = ".jpg"
        if data[:4] == b"\x89PNG":
            ext = ".png"
        elif data[:4] == b"RIFF":
            ext = ".webp"
        f = COVER_DIR / (re.sub(r"[^0-9a-zA-Z_-]", "", did)[:120] + ext)
        f.write_bytes(data)
        with LOCK:
            d = load()
            rec = d.get(did)
            if rec:
                rec.setdefault("drama", {})["cover"] = "/covers/" + f.name
                save(d)
    except Exception as e:
        print(f"[cover] {did} 没取到：{type(e).__name__}", flush=True)


# ---------------------------------------------------------------- 页面
INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__NAME__</title>
<style>
:root{--bg:#0c0f13;--panel:#141a21;--line:#232c36;--fg:#e6edf3;--muted:#8b98a7;--acc:#ff0038}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI",Roboto,"Microsoft YaHei",sans-serif}
header{display:flex;align-items:baseline;gap:12px;padding:22px 24px 10px;border-bottom:1px solid var(--line)}
h1{font-size:17px;margin:0;letter-spacing:.5px}
header .n{color:var(--muted);font-size:12px}
.wrap{padding:20px 24px 60px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden;cursor:pointer;transition:.15s}
.card:hover{border-color:var(--acc);transform:translateY(-2px)}
.card img{width:100%;aspect-ratio:3/4;object-fit:cover;display:block;background:#1b2028}
.card .b{padding:8px 10px}
.card .t{font-size:13px;font-weight:600;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.card .m{font-size:11.5px;color:var(--muted);margin-top:3px}
.empty{color:var(--muted);padding:40px 0}
a{color:inherit;text-decoration:none}
/* 详情 */
.detail{display:flex;gap:20px;flex-wrap:wrap}
.detail img{width:200px;aspect-ratio:3/4;object-fit:cover;border-radius:10px;border:1px solid var(--line)}
.detail .info{flex:1;min-width:260px}
.detail h2{margin:0 0 8px;font-size:19px}
.tags{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
.tags span{font-size:11.5px;color:var(--muted);border:1px solid var(--line);border-radius:999px;padding:1px 8px}
.desc{color:var(--muted);font-size:13px;white-space:pre-wrap;margin:10px 0}
.eps{display:grid;grid-template-columns:repeat(auto-fill,minmax(58px,1fr));gap:7px;margin-top:14px}
.eps button{background:var(--panel);border:1px solid var(--line);color:var(--fg);border-radius:8px;padding:7px 0;cursor:pointer;font-size:12.5px}
.eps button:hover{border-color:var(--acc)}
.eps button.on{border-color:var(--acc);background:rgba(255,0,56,.12)}
video{width:100%;background:#000;border-radius:10px;border:1px solid var(--line);margin-top:14px;aspect-ratio:16/9}
.back{color:var(--muted);font-size:12.5px;display:inline-block;margin-bottom:14px}
</style></head><body>
<header><h1>__NAME__</h1><span class="n" id="cnt"></span></header>
<div class="wrap" id="app"><div class="empty">读取中…</div></div>
<script>
const app = document.getElementById('app');
async function api(p){ const r = await fetch(p); return r.json(); }
function esc(s){ return String(s==null?'':s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

async function list(){
  const j = await api('api/list');
  document.getElementById('cnt').textContent = (j.total || 0) + ' 部';
  if(!(j.items||[]).length){ app.innerHTML = '<div class="empty">还没有剧。在下载器里点「同步到网站」试试。</div>'; return; }
  app.innerHTML = '<div class="grid">' + j.items.map(d =>
    '<a class="card" href="#/d/' + encodeURIComponent(d.id) + '">' +
      (d.cover ? '<img src="' + esc(d.cover) + '" loading="lazy" alt="">' : '<img alt="">') +
      '<div class="b"><div class="t">' + esc(d.title) + '</div>' +
      '<div class="m">' + (d.episodes || 0) + ' 集' + (d.lang ? ' · ' + esc(d.lang) : '') + '</div></div>' +
    '</a>').join('') + '</div>';
}

let HLS = null;
async function play(url, box){
  box.innerHTML = '<video id="v" controls autoplay playsinline></video>';
  const v = document.getElementById('v');
  const isHls = /\\.m3u8(\\?|$)/.test(url) || /\\/api\\/site\\/play/.test(url);
  if(!isHls){ v.src = url; v.play().catch(()=>{}); return; }
  if(v.canPlayType('application/vnd.apple.mpegurl')){ v.src = url; v.play().catch(()=>{}); return; }
  if(!HLS){
    HLS = await new Promise((res, rej) => {
      const s = document.createElement('script');
      s.src = 'https://cdn.jsdelivr.net/npm/hls.js@1/dist/hls.min.js';
      s.onload = () => res(window.Hls); s.onerror = rej;
      document.head.appendChild(s);
    }).catch(() => null);
  }
  if(HLS && HLS.isSupported()){
    const h = new HLS(); h.loadSource(url); h.attachMedia(v); h.on(HLS.Events.MANIFEST_PARSED, () => v.play().catch(()=>{}));
  }else{
    v.src = url; v.play().catch(()=>{});
  }
}

async function detail(id){
  const j = await api('api/drama?id=' + encodeURIComponent(id));
  if(!j.ok){ app.innerHTML = '<div class="empty">' + esc(j.msg || '没找到') + '</div>'; return; }
  const d = j.drama, eps = j.episodes || [];
  app.innerHTML =
    '<a class="back" href="#/">← 全部</a>' +
    '<div class="detail">' +
      (d.cover ? '<img src="' + esc(d.cover) + '" alt="">' : '') +
      '<div class="info"><h2>' + esc(d.title) + '</h2>' +
        '<div class="tags">' + (d.categories||[]).concat(d.tags||[]).map(t => '<span>' + esc(t) + '</span>').join('') + '</div>' +
        '<div class="desc">' + esc(d.synopsis || '') + '</div>' +
        '<div class="eps">' + eps.map(e => '<button data-seq="' + e.seq + '">第' + e.seq + '集</button>').join('') + '</div>' +
      '</div></div>' +
    '<div id="player"></div>';
  const box = document.getElementById('player');
  const start = (seq, btn) => {
    document.querySelectorAll('.eps button').forEach(b => b.classList.toggle('on', b === btn));
    const e = eps.find(x => x.seq === seq);
    if(e) play(e.play, box);
  };
  document.querySelectorAll('.eps button').forEach(b => {
    b.onclick = () => start(parseInt(b.dataset.seq, 10), b);
  });
  if(eps.length) start(eps[0].seq, document.querySelector('.eps button'));
}

function route(){
  const m = location.hash.match(/^#\\/d\\/(.+)$/);
  if(m) detail(decodeURIComponent(m[1])); else list();
}
window.addEventListener('hashchange', route);
route();
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        # 站点被反复访问时控制台别刷屏
        pass

    # ---- 小工具 ----
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _key_ok(self, body: dict | None = None) -> bool:
        want = ARGS.key
        if not want:
            return True
        got = self.headers.get("X-Sync-Key") or (body or {}).get("key") or ""
        if got != want:
            got = (parse_qs(urlparse(self.path).query).get("key") or [""])[0]
        return got == want

    # ---- 路由 ----
    def do_GET(self):
        p = urlparse(self.path)
        path = p.path.rstrip("/") or "/"
        if path.startswith("/covers/"):
            return self._cover(path.split("/", 2)[-1])
        if path == "/":
            name = ARGS.name
            html = INDEX_HTML.replace("__NAME__", name).encode("utf-8")
            return self._send(200, html, "text/html; charset=utf-8")
        if path == "/api/ping":
            return self._json({"ok": True, "site": ARGS.name, "version": VERSION,
                               "count": len(load())})
        if path == "/api/list":
            return self._json(self._list())
        if path == "/api/drama":
            did = (parse_qs(p.query).get("id") or [""])[0]
            d = load()
            if did not in d:
                return self._json({"ok": False, "msg": "没有这部剧"}, 404)
            return self._json({"ok": True, **d[did]})
        return self._json({"ok": False, "msg": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "/api/sync/ping":
            if not self._key_ok():
                return self._json({"ok": False, "msg": "同步密钥不对"}, 401)
            return self._json({"ok": True, "site": ARGS.name, "version": VERSION,
                               "count": len(load())})
        if path == "/api/sync/drama":
            body = self._body()
            if not self._key_ok(body):
                return self._json({"ok": False, "msg": "同步密钥不对"}, 401)
            drama = body.get("drama") or {}
            eps = body.get("episodes") or []
            did = str(drama.get("id") or "")
            if not did:
                return self._json({"ok": False, "msg": "缺 drama.id"}, 400)
            with LOCK:
                d = load()
                old = d.get(did) or {}
                rec = {"drama": drama, "episodes": eps, "base": body.get("base") or "",
                       "firstAt": old.get("firstAt") or int(time.time()), "at": int(time.time())}
                d[did] = rec
                save(d)
                n = len(d)
            # 封面存一份到本地（异步，不影响同步的响应速度）
            cov = str(drama.get("cover") or "")
            if cov and not cov.startswith("/covers/"):
                threading.Thread(target=grab_cover, args=(did, cov), daemon=True).start()
            print(f"[sync] {drama.get('title')} · {len(eps)} 集 · 站上共 {n} 部", flush=True)
            return self._json({"ok": True, "count": n})
        if path == "/api/sync/del":
            body = self._body()
            if not self._key_ok(body):
                return self._json({"ok": False, "msg": "同步密钥不对"}, 401)
            did = str(body.get("id") or "")
            with LOCK:
                d = load()
                if did in d:
                    d.pop(did)
                    save(d)
            return self._json({"ok": True, "count": len(load())})
        return self._json({"ok": False, "msg": "not found"}, 404)

    def _cover(self, name: str):
        safe = Path(name).name
        f = COVER_DIR / safe
        if not f.exists():
            return self._json({"ok": False, "msg": "没有这张图"}, 404)
        ctype = {".png": "image/png", ".webp": "image/webp"}.get(f.suffix, "image/jpeg")
        try:
            data = f.read_bytes()
        except Exception:
            return self._json({"ok": False}, 500)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=604800")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _list(self) -> dict:
        d = load()
        items = []
        for did, rec in d.items():
            dr = rec.get("drama") or {}
            items.append({"id": did, "title": dr.get("title") or "",
                          "cover": dr.get("cover") or "",
                          "episodes": len(rec.get("episodes") or []),
                          "lang": dr.get("lang") or "",
                          "at": rec.get("at") or 0})
        items.sort(key=lambda x: int(x.get("at") or 0), reverse=True)
        return {"ok": True, "total": len(items), "items": items}


def main() -> None:
    global ARGS, DATA_FILE
    ap = argparse.ArgumentParser(description="短剧平台接收端")
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--key", default=os.environ.get("SITE_KEY", ""),
                    help="同步密钥，和下载器「网站」页里那把一致；留空则不校验")
    ap.add_argument("--data", default="site-data", help="数据目录")
    ap.add_argument("--name", default="我的短剧站")
    ARGS = ap.parse_args()
    DATA_FILE = Path(ARGS.data).expanduser().resolve() / "dramas.json"
    if not ARGS.key:
        key = os.urandom(16).hex()
        ARGS.key = key
        print("[!] 没给 --key，已随机生成一把，粘到下载器的「网站」页里：", key, flush=True)
    srv = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    srv.daemon_threads = True
    print(f"[+] 站点已启动 http://{ARGS.host}:{ARGS.port}  数据 {DATA_FILE}", flush=True)
    print(f"[+] 同步密钥 {ARGS.key}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[+] 已停止", flush=True)


if __name__ == "__main__":
    main()
