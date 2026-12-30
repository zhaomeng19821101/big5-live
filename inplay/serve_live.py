# -*- coding: utf-8 -*-
"""临时预览服务器：把滚球直播页通过本机端口 + Tailscale Funnel 暴露给朋友看。

- 门户首页：/ 分「滚球实时」与「预测分析推送」两个板块；白名单静态：/<tag>/live.html、status.json、summary.json
- 根路径自动列出 data/ 下已生成 live.html 且有 status.json 的场次（最新在前）：
    * 回放演示（replay.py 合成，非实时）——现在就能看滚动效果
    * 实时（monitor.py 写的 status.json）——比赛日开赛后出现
- 预测报告：/reports/<release>/<file>（由本机 _push_report.py 推到 data/reports/，
  latest 是符号链接；根路径会列出最新一期报告链接）
- 开发板接口（ESP32 2.8 寸屏，精简 JSON）：
    GET /health          健康检查（纯文本 ok）
    GET /matches         当前实时比赛列表（10 分钟内活跃的实时 tag）
    GET /match/<key>     单场精简实时数据（<=1KB：比分/分钟/市场概率/模型概率/走势/事件）
    GET /board/report    最新推送的预测报告摘要（board.json）
- 用法：python serve_live.py [--host 127.0.0.1] [--port 18790]
  端口已被占用时直接安静退出（幂等，可被启动脚本重复调用）。
"""
import argparse
import base64
import datetime
import gzip
import hmac
import html
import http.server
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
REPORTS = DATA / "reports"
FEED = BASE / "report_feed"
ALLOW = re.compile(r"^/([A-Za-z0-9_\-]+)/(live\.html|status\.json|summary\.json)$")
MATCH_RE = re.compile(r"^/match/([A-Za-z0-9_\-]+)$")
REPORT_RE = re.compile(r"^/reports/(.+)$")
CST = datetime.timezone(datetime.timedelta(hours=8))
# PaaS/公网部署：POST /admin/push 用 X-Big5-Token 校验；未设置 token 则禁用上传入口
ADMIN_TOKEN = os.environ.get("BIG5_ADMIN_TOKEN", "")
MAX_UPLOAD = 12 * 1024 * 1024
PUSH_FILES = ("report.html", "report.pdf", "report.md", "report.png", "board.json")

# 开发板概率走势：服务进程内存里按 key 累积（约每 20s 一点，最多 16 点），重启后重新攒
_BOARD_HIST = {}
_BOARD_LOCK = threading.Lock()
_BOARD_HIST_MAX = 16
_BOARD_HIST_STEP = 20.0

CTYPES = {
    ".html": "text/html; charset=utf-8",
    ".pdf": "application/pdf",
    ".md": "text/markdown; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
}

# ---- PWA（手机"添加到主屏幕 / 安装应用"）----
ASSETS = BASE / "assets"
MANIFEST = {
    "name": "滚球 Live · 五大联赛实时分析",
    "short_name": "滚球Live",
    "description": "五大联赛滚球实时：比分、市场与模型概率、趋势提示、文字直播、预测报告",
    "lang": "zh-CN",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#0a1120",
    "theme_color": "#0a1120",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}
SW_JS = r"""/* 滚球 Live PWA service worker：壳缓存 + 实时数据永不缓存 */
const CACHE = 'big5-live-v2';
const SHELL = ['/', '/manifest.webmanifest', '/icon-192.png', '/icon-512.png'];
self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).catch(() => {}).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys()
    .then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const u = new URL(req.url);
  if (u.origin !== self.location.origin) return;
  /* 实时数据：不缓存、不拦截 */
  if (u.pathname.endsWith('/status.json') || u.pathname.endsWith('/summary.json')
      || u.pathname === '/matches' || u.pathname.startsWith('/match/')) return;
  e.respondWith(
    fetch(req).then((r) => {
      if (r && r.ok && (u.pathname === '/' || u.pathname.endsWith('/live.html')
          || u.pathname === '/manifest.webmanifest' || /\.(png|webmanifest|js)$/.test(u.pathname))) {
        const cp = r.clone();
        caches.open(CACHE).then((c) => c.put(req, cp)).catch(() => {});
      }
      return r;
    }).catch(() => caches.match(req).then((m) => m || (req.mode === 'navigate' ? caches.match('/') : null)))
  );
});
"""

PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>五大联赛 · 滚球实时与预测分析</title>
<meta name="theme-color" content="#0a1120">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<meta name="apple-mobile-web-app-title" content="滚球Live">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{--bg:#0a1120;--card:#111b2f;--card2:#0d1628;--bd:#1f2d49;--tx:#e8eef9;--mut:#8ea3c2;--h:#4f9cff;--ok:#3ddc97;--warn:#f5c451;--red:#ff5468;--home:#ff8798;--draw:#9fb0c9;--away:#5fb0ff}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(1200px 500px at 20% -10%,#13233f 0%,var(--bg) 55%);color:var(--tx);font:14px/1.55 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;min-height:100vh}
.wrap{max-width:980px;margin:0 auto;padding:20px 14px 50px}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:14px}
h1{margin:0 0 4px;font-size:21px;letter-spacing:.3px}h1 span{color:var(--h)}
.sub{color:var(--mut);font-size:12.5px}
.upd{color:var(--mut);font-size:12px;background:var(--card2);border:1px solid var(--bd);padding:4px 10px;border-radius:999px;white-space:nowrap}
.tabs{display:flex;gap:8px;margin:0 0 16px;background:var(--card2);border:1px solid var(--bd);padding:5px;border-radius:14px;position:sticky;top:8px;z-index:5;backdrop-filter:blur(8px)}
.tab{flex:1;display:flex;align-items:center;justify-content:center;gap:6px;border:0;background:transparent;color:var(--mut);padding:9px 8px;border-radius:10px;font:600 14px/1.2 inherit;cursor:pointer}
.tab em{font-style:normal;font-weight:600;font-size:11px;padding:1px 7px;border-radius:999px;background:#1a2a45;color:var(--mut)}
.tab.on{background:linear-gradient(180deg,#1e3a63,#17304f);color:#fff;box-shadow:0 2px 10px rgba(0,0,0,.25)}
.tab.on em{background:var(--h);color:#06101f}
.sec-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin:2px 2px 10px}
.sec-head h2{margin:0;font-size:15px;color:#d7e3f7;letter-spacing:.3px}
.legend{display:flex;gap:6px;flex-wrap:wrap;font-size:11.5px;color:var(--mut)}
.legend b{color:#cfe0f7;font-weight:600}
.legend span{background:var(--card2);border:1px solid var(--bd);padding:2px 8px;border-radius:999px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:15px;padding:14px 16px;margin-bottom:12px}
.card a.go{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;text-decoration:none;color:inherit}
.card a.go:hover .title{color:var(--h)}
.badge{display:inline-block;font-size:11px;padding:1px 8px;border-radius:999px;border:1px solid var(--bd);color:var(--mut);margin-left:6px;vertical-align:middle}
.badge.live{color:var(--ok);border-color:#1d5c44;background:#0e2a20}
.badge.demo{color:var(--warn);border-color:#7a5a1d;background:#2a2412}
.title{font-size:16px;font-weight:700}
.meta{color:var(--mut);font-size:12px;margin-top:3px}
.mrow{display:flex;justify-content:space-between;gap:10px;padding:6px 0;border-top:1px dashed var(--bd);font-size:13.5px}
.mrow .sc{font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}
.mrow .st{color:var(--warn);font-size:12px;margin-left:6px}
.arrow{flex:none;color:var(--h);font-weight:700;font-size:13px;white-space:nowrap;padding-top:2px}
.note{color:var(--mut);font-size:11.5px;line-height:1.7;margin-top:16px}
.note b{color:#cddaf0;font-weight:600}
.empty{color:var(--mut);padding:26px 4px;text-align:center}
.hide{display:none!important}
.rhead{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;align-items:flex-start}
.rtitle{font-size:17px;font-weight:700}
.rmeta{color:var(--mut);font-size:12px;margin-top:4px}
.rlinks{display:flex;gap:8px;flex-wrap:wrap}
.rlink{display:inline-block;padding:6px 13px;border-radius:999px;border:1px solid var(--bd);color:#cfe4ff;background:var(--card2);text-decoration:none;font-size:13px;font-weight:600}
.rlink:hover{border-color:var(--h);color:#fff}
.rlink.primary{background:linear-gradient(180deg,#2c6bd6,#1f4fa8);border-color:#3f7be0;color:#fff}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
.chip{font-size:12px;color:#cfdff6;background:var(--card2);border:1px solid var(--bd);border-radius:8px;padding:4px 9px}
.rgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:4px}
.rc{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:12px 13px}
.rch{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px}
.ko{color:var(--mut);font-size:11.5px;font-variant-numeric:tabular-nums}
.pick{font-size:12px;font-weight:700;padding:2px 9px;border-radius:999px;white-space:nowrap}
.pk-h{color:#ffd7dd;background:#3a1c25;border:1px solid #6b2c3a}
.pk-a{color:#d5e9ff;background:#142c4c;border:1px solid #2b4f82}
.pk-d{color:#dfe7f3;background:#1e2838;border:1px solid #3a475f}
.teams{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:14.5px;font-weight:700;margin:4px 0 8px}
.teams b{flex:1}.teams b:last-child{text-align:right}
.teams span{color:var(--mut);font-size:11px;font-weight:400}
.bar3{display:flex;height:8px;border-radius:999px;overflow:hidden;background:#16243c;gap:1px}
.bar3 i{display:block;height:100%}
.bar3 .bh{background:var(--home)}.bar3 .bd{background:var(--draw)}.bar3 .ba{background:var(--away)}
.lbl3{display:flex;justify-content:space-between;font-size:11px;color:var(--mut);margin-top:5px;font-variant-numeric:tabular-nums}
.lbl3 b{color:#dbe7f8;font-weight:600}
.lbl3 .onh b{color:var(--home)}.lbl3 .ona b{color:var(--away)}.lbl3 .ond b{color:#fff}
.rrow{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--mut);margin-top:7px;border-top:1px dashed var(--bd);padding-top:7px}
.rrow b{color:#dce8fa;font-weight:600}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:4px;vertical-align:1px}
.dot.ok{background:var(--ok)}.dot.info{background:var(--warn)}
.hist{margin-top:16px}
.hist h3{font-size:13.5px;margin:0 0 8px;color:#cfdff6}
.hitem{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:9px 12px;border:1px solid var(--bd);background:var(--card2);border-radius:11px;margin-bottom:6px;text-decoration:none;color:inherit}
.hitem:hover{border-color:var(--h)}
.hitem .ht{font-size:13.5px;font-weight:600}
.hitem .hw{color:var(--mut);font-size:11.5px}
.hitem .ha{color:var(--h);font-size:12px;white-space:nowrap}
@media(max-width:640px){.wrap{padding:14px 12px calc(48px + env(safe-area-inset-bottom))}h1{font-size:19px}.rgrid{grid-template-columns:1fr}.tabs{top:4px}.tab{font-size:13px;padding:9px 4px}.card{padding:12px}}
</style></head><body><div class="wrap">
<header class="top">
  <div><h1>五大联赛 <span>· 实时与预测</span></h1><div class="sub">滚球实况 · 预测分析推送 · 只读，不构成投注建议</div></div>
  <div class="upd" id="upd">更新于 __UPDATED__</div>
</header>
<nav class="tabs">
  <button class="tab on" data-tab="live" id="tab-live">⚽ 滚球实时 <em id="n-live">__NLIVE__</em></button>
  <button class="tab" data-tab="report" id="tab-report">📊 预测分析推送 <em id="n-rep">__NREP__</em></button>
</nav>
<section id="sec-live">
  <div class="sec-head"><h2>滚球实时板块</h2><div class="legend">__LIVE_SUM__</div></div>
  <div id="live-body">__CARDS__</div>
</section>
<section id="sec-report" class="hide">
  <div class="sec-head"><h2>预测分析推送板块</h2><div class="legend"><span>模型概率 vs 市场</span><span>大小球 2.5</span><span>亚盘</span></div></div>
  __REPORT__
</section>
<div class="note"><b>说明</b>：只读分析，数据来自公开盘口与 ESPN，仅供看球参考，不构成投注建议。滚球实时板块每 20 秒自动刷新；预测分析板块为赛前推送报告，包含胜平负概率、大小球与亚盘摘要，点击「阅读完整报告」查看全文。<br>「回放演示」= 用 12-22 两场真实数据按时间推进合成，用来提前看滚球界面效果，<b>不是实时</b>；「实时」= 比赛日开赛后自动更新。<br><b>手机安装</b>：浏览器菜单「添加到主屏幕 / 安装应用」即可当 App 用。</div>
</div>
<script>
(function(){
  var tabs=[].slice.call(document.querySelectorAll('.tab'));
  var secL=document.getElementById('sec-live'), secR=document.getElementById('sec-report');
  function show(name){
    tabs.forEach(function(b){ b.classList.toggle('on', b.dataset.tab===name); });
    secL.classList.toggle('hide', name!=='live');
    secR.classList.toggle('hide', name!=='report');
  }
  tabs.forEach(function(b){ b.addEventListener('click', function(){ var n=b.dataset.tab; show(n); try{ history.replaceState(null,'', n==='report' ? '#report' : '#live'); }catch(e){} }); });
  show(location.hash==='#report' ? 'report' : 'live');
  var busy=false;
  setInterval(function(){
    if(busy || document.hidden || secL.classList.contains('hide')) return;
    busy=true;
    fetch('/',{cache:'no-store'}).then(function(r){return r.text();}).then(function(t){
      var doc=new DOMParser().parseFromString(t,'text/html');
      var nb=doc.getElementById('live-body'), ob=document.getElementById('live-body');
      if(nb&&ob&&nb.innerHTML){ ob.innerHTML=nb.innerHTML; }
      var u=doc.getElementById('upd'); if(u){ document.getElementById('upd').textContent=u.textContent; }
      var nl=doc.getElementById('n-live'); if(nl){ document.getElementById('n-live').textContent=nl.textContent; }
    }).catch(function(){}).then(function(){ busy=false; });
  }, 20000);
  if('serviceWorker' in navigator){ window.addEventListener('load',function(){ navigator.serviceWorker.register('/sw.js').catch(function(){}); }); }
})();
</script>
</body></html>"""


def _fmt_minute(m):
    ph = m.get("phase")
    mi = m.get("minute")
    if m.get("state") == "post" or ph == "post":
        return "终场"
    if m.get("state") == "pre" or ph == "pre":
        return "未开赛"
    if ph == "HT":
        return "中场"
    if isinstance(mi, (int, float)):
        return "%d'" % int(mi)
    return str(ph or "")


def _load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def collect_tags():
    out = []
    if not DATA.is_dir():
        return out
    for d in DATA.iterdir():
        if not d.is_dir():
            continue
        if not (d / "live.html").exists():
            continue
        st = None
        sp = d / "status.json"
        if sp.exists():
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                st = None
        if st is None:
            continue
        # 非回放目录只在数据新鲜（10 分钟内）时才展示，避免把几天前的旧实况当成"实时"给朋友看
        is_demo = "replay" in d.name or "回放" in str(st.get("source") or "")
        if not is_demo:
            try:
                ep = float(st.get("epoch") or 0)
            except Exception:
                ep = 0.0
            if ep and (datetime.datetime.now().timestamp() - ep) > 600:
                continue
        out.append((d.stat().st_mtime, d.name, st))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def render_card(tag, st):
    src = str(st.get("source") or "")
    is_demo = ("回放" in src) or ("replay" in tag)
    badge = '<span class="badge demo">回放演示 · 非实时</span>' if is_demo else '<span class="badge live">实时</span>'
    upd = str(st.get("updated_at") or "").replace("T", " ")
    rows = []
    for k, m in (st.get("matches") or {}).items():
        sc = m.get("score") or [0, 0]
        home = m.get("home_zh") or m.get("home") or "?"
        away = m.get("away_zh") or m.get("away") or "?"
        lg = m.get("league_zh") or m.get("league") or ""
        rows.append(
            '<div class="mrow"><div><span style="color:var(--mut);font-size:12px">%s</span> '
            '%s <b style="color:var(--mut);font-weight:400">vs</b> %s</div>'
            '<div><span class="sc">%s - %s</span><span class="st">%s</span></div></div>' % (
                html.escape(lg), html.escape(str(home)), html.escape(str(away)),
                html.escape(str(sc[0])), html.escape(str(sc[1])), html.escape(_fmt_minute(m))))
    title = "滚球直播页"
    if is_demo:
        title = "滚球直播 · 回放演示"
    meta = "数据时间 %s · %s" % (html.escape(upd), "回放演示（非实时）" if is_demo else "实时更新")
    return ('<div class="card"><a class="go" href="/%s/live.html">'
            '<div><div class="title">%s%s</div><div class="meta">%s</div>%s</div>'
            '<div class="arrow">进入直播页 →</div></a></div>') % (
        html.escape(tag), html.escape(title), badge, meta, "".join(rows))


def _is_demo(tag, st):
    src = str((st or {}).get("source") or "")
    return ("回放" in src) or ("replay" in str(tag or ""))


def render_card(tag, st):
    is_demo = _is_demo(tag, st)
    badge = '<span class="badge demo">回放演示 · 非实时</span>' if is_demo else '<span class="badge live">实时</span>'
    upd = str(st.get("updated_at") or "").replace("T", " ")
    rows = []
    for k, m in (st.get("matches") or {}).items():
        sc = m.get("score") or [0, 0]
        home = m.get("home_zh") or m.get("home") or "?"
        away = m.get("away_zh") or m.get("away") or "?"
        lg = m.get("league_zh") or m.get("league") or ""
        rows.append(
            '<div class="mrow"><div><span style="color:var(--mut);font-size:12px">%s</span> '
            '%s <b style="color:var(--mut);font-weight:400">vs</b> %s</div>'
            '<div><span class="sc">%s - %s</span><span class="st">%s</span></div></div>' % (
                html.escape(lg), html.escape(str(home)), html.escape(str(away)),
                html.escape(str(sc[0])), html.escape(str(sc[1])), html.escape(_fmt_minute(m))))
    title = "滚球直播 · 回放演示" if is_demo else "滚球直播 · 实时看板"
    meta = "数据时间 %s · %s" % (html.escape(upd), "回放演示（非实时）" if is_demo else "实时更新")
    return ('<div class="card"><a class="go" href="/%s/live.html">'
            '<div><div class="title">%s%s</div><div class="meta">%s</div>%s</div>'
            '<div class="arrow">进入直播页 →</div></a></div>') % (
        html.escape(tag), html.escape(title), badge, meta, "".join(rows))


def _status_counts(st):
    ing = pre = post = 0
    for m in (st.get("matches") or {}).values():
        ph = m.get("phase")
        state = m.get("state")
        if state == "post" or ph in ("post", "FT"):
            post += 1
        elif state == "pre" or ph == "pre":
            pre += 1
        else:
            ing += 1
    return ing, pre, post


def _latest_report_dir():
    for p in (REPORTS / "latest", FEED / "latest"):
        if (p / "report.json").is_file() or (p / "manifest.json").is_file():
            return p
    return None


def _report_links():
    links = []
    if _resolve_report("latest/report.html"):
        links.append('<a class="rlink primary" href="/reports/latest/report.html" target="_blank" rel="noopener">阅读完整报告 →</a>')
    if _resolve_report("latest/report.pdf"):
        links.append('<a class="rlink" href="/reports/latest/report.pdf" target="_blank" rel="noopener">PDF</a>')
    if _resolve_report("latest/report.json"):
        links.append('<a class="rlink" href="/reports/latest/report.json" target="_blank" rel="noopener">JSON 摘要</a>')
    return links


def _report_feed():
    latest = _latest_report_dir()
    man = _load_json(latest / "manifest.json") if latest and (latest / "manifest.json").is_file() else {}
    data = _load_json(latest / "report.json") if latest and (latest / "report.json").is_file() else None
    if not isinstance(man, dict):
        man = {}
    if not isinstance(data, dict) or not data.get("matches"):
        data = None
    history = []
    rels = REPORTS / "releases"
    if rels.is_dir():
        dirs = sorted([x for x in rels.iterdir() if x.is_dir()], key=lambda p: p.name, reverse=True)
        for d in dirs:
            m = _load_json(d / "manifest.json")
            if isinstance(m, dict):
                history.append({
                    "title": str(m.get("title") or d.name),
                    "when": str(m.get("pushed_at") or ""),
                    "href": "/reports/releases/%s/report.html" % d.name,
                })
    if not history and latest is not None:
        history.append({
            "title": str(man.get("title") or (data or {}).get("title") or "预测报告"),
            "when": str(man.get("pushed_at") or (data or {}).get("src") or ""),
            "href": "/reports/latest/report.html",
        })
    return {"manifest": man, "data": data, "history": history}


def _pick_cls(pick):
    if "主" in pick:
        return "pk-h"
    if "客" in pick:
        return "pk-a"
    return "pk-d"


def render_report():
    info = _report_feed()
    data = info.get("data") or {}
    man = info.get("manifest") or {}
    matches = data.get("matches") or []
    if not matches:
        return '<div class="card empty">暂无预测分析推送。<br>把预测报告放进 inplay/report_feed/latest/ 或通过 POST /admin/push 推送后刷新。</div>'
    title = html.escape(str(data.get("title") or man.get("title") or "预测分析报告"))
    src_time = html.escape(str(data.get("src") or man.get("pushed_at") or ""))
    n = data.get("n") or len(matches)
    links = "".join(_report_links())
    notes = data.get("notes") or []
    chips = ""
    if notes:
        chips = '<div class="chips">%s</div>' % "".join('<span class="chip">%s</span>' % html.escape(str(x)) for x in notes)
    head = ('<div class="card"><div class="rhead"><div><div class="rtitle">%s</div>'
            '<div class="rmeta">模型数据时间 %s · 覆盖 %s 场</div></div>'
            '<div class="rlinks">%s</div></div>%s</div>') % (title, src_time, html.escape(str(n)), links, chips)
    cards = []
    for m in matches:
        pick = str(m.get("pick") or "")
        conf = m.get("conf")
        try:
            p = [float(x) for x in (m.get("p") or [0, 0, 0])]
        except Exception:
            p = [0.0, 0.0, 0.0]
        try:
            mk = [float(x) for x in (m.get("mkt") or [0, 0, 0])]
        except Exception:
            mk = [0.0, 0.0, 0.0]
        if len(p) != 3:
            p = [0.0, 0.0, 0.0]
        if len(mk) != 3:
            mk = [0.0, 0.0, 0.0]
        tot = sum(p) or 100.0
        w = [x * 100.0 / tot for x in p]
        conf_s = ("%.1f%%" % float(conf)) if isinstance(conf, (int, float)) else "-"
        o25 = m.get("o25")
        o25_s = ("%.1f%%" % float(o25)) if isinstance(o25, (int, float)) else "—"
        up = str(m.get("up") or "ok")
        up_cls = "ok" if up == "ok" else "info"
        up_txt = "盘口已更新" if up == "ok" else "盘口未更新"
        hz = "onh" if "主" in pick else ""
        dz = "ond" if ("平" in pick) else ""
        az = "ona" if "客" in pick else ""
        cards.append(
            '<article class="rc">'
            '<div class="rch"><span class="ko">%s</span><span class="pick %s">%s %s</span></div>'
            '<div class="teams"><b>%s</b><span>vs</span><b>%s</b></div>'
            '<div class="bar3"><i class="bh" style="width:%.1f%%"></i><i class="bd" style="width:%.1f%%"></i><i class="ba" style="width:%.1f%%"></i></div>'
            '<div class="lbl3"><span class="%s">主 <b>%.1f</b></span><span class="%s">平 <b>%.1f</b></span><span class="%s">客 <b>%.1f</b></span></div>'
            '<div class="rrow"><span>市场 <b>%.1f / %.1f / %.1f</b></span><span>大 2.5 球 <b>%s</b></span></div>'
            '<div class="rrow"><span><i class="dot %s"></i>%s</span><span>亚盘 <b>%s</b></span></div>'
            '</article>' % (
                html.escape(str(m.get("ko") or "")),
                _pick_cls(pick), html.escape(pick or "—"), conf_s,
                html.escape(str(m.get("home") or "")), html.escape(str(m.get("away") or "")),
                w[0], w[1], w[2],
                hz, p[0], dz, p[1], az, p[2],
                mk[0], mk[1], mk[2], o25_s,
                up_cls, up_txt, html.escape(str(m.get("ah") or "—")),
            ))
    hist_html = ""
    hist = info.get("history") or []
    if hist:
        items = "".join(
            '<a class="hitem" href="%s" target="_blank" rel="noopener">'
            '<div><div class="ht">%s</div><div class="hw">%s</div></div>'
            '<div class="ha">浏览 →</div></a>' % (
                html.escape(str(h.get("href") or "")), html.escape(str(h.get("title") or "")),
                html.escape(str(h.get("when") or "")))
            for h in hist)
        hist_html = '<div class="hist"><h3>推送记录</h3>%s</div>' % items
    return head + '<div class="rgrid">%s</div>' % "".join(cards) + hist_html


def render_index():
    tags = collect_tags()
    live_tags = [(t, st) for _, t, st in tags if not _is_demo(t, st)]
    demo_n = len(tags) - len(live_tags)
    live_matches = sum(len((st or {}).get("matches") or {}) for _, st in live_tags)
    ing = pre = post = 0
    for _, st in live_tags:
        a, b, c = _status_counts(st)
        ing += a
        pre += b
        post += c
    if not tags:
        cards = '<div class="card empty">当前还没有可看的场次。<br>回放演示：在 inplay 目录运行 replay.py；实时：比赛日运行 monitor.py。</div>'
    else:
        cards = "".join(render_card(t, st) for _, t, st in tags)
    legs = []
    if live_tags:
        legs.append('<span>实时看板 <b>%d</b> 组 · <b>%d</b> 场</span>' % (len(live_tags), live_matches))
        legs.append('<span>进行中 <b>%d</b> · 未开赛 <b>%d</b> · 已完场 <b>%d</b></span>' % (ing, pre, post))
    if demo_n:
        legs.append('<span>回放演示 <b>%d</b></span>' % demo_n)
    if not legs:
        legs.append('<span>暂无实时场次</span>')
    report_html = render_report()
    feed = _report_feed()
    nrep = (feed.get("data") or {}).get("n") or len((feed.get("data") or {}).get("matches") or [])
    page = (PAGE
            .replace("__UPDATED__", html.escape(datetime.datetime.now(CST).strftime("%m-%d %H:%M:%S")))
            .replace("__NLIVE__", ("%d 场" % live_matches) if live_matches else "0 场")
            .replace("__NREP__", ("%d 场" % int(nrep)) if nrep else "—")
            .replace("__LIVE_SUM__", "".join(legs))
            .replace("__CARDS__", cards)
            .replace("__REPORT__", report_html))
    return page.encode("utf-8")


# ────────────────────────────── 开发板接口 ──────────────────────────────

def _is_demo_tag(name):
    low = name.lower()
    return ("replay" in low) or ("posthoc" in low)


def fresh_statuses(max_age=300.0):
    """[(tag, status_dict, epoch)]：非回放、且心跳在 max_age 秒内的实时标签，新的在前。"""
    out = []
    if not DATA.is_dir():
        return out
    now = time.time()
    for d in DATA.iterdir():
        if not d.is_dir() or _is_demo_tag(d.name):
            continue
        st = _load_json(d / "status.json")
        if not isinstance(st, dict):
            continue
        try:
            ep = float(st.get("epoch") or 0)
        except Exception:
            ep = 0.0
        if not ep or now - ep > max_age:
            continue
        out.append((d.name, st, ep))
    out.sort(key=lambda x: -x[2])
    return out


def _minute_of(m):
    ph = m.get("phase")
    if ph in ("pre", "post"):
        return None
    mi = m.get("minute")
    if isinstance(mi, (int, float)) and mi >= 0:
        return round(float(mi), 1)
    return None


def board_matches():
    seen = set()
    items = []
    for tag, st, ep in fresh_statuses(max_age=300.0):
        for key, m in (st.get("matches") or {}).items():
            if key in seen or not isinstance(m, dict):
                continue
            seen.add(key)
            try:
                ko = float(m.get("kickoff_epoch") or 0)
            except Exception:
                ko = 0.0
            items.append({
                "id": key, "tag": tag,
                "lg": m.get("league_zh") or m.get("league") or "",
                "home": m.get("home_zh") or m.get("home") or "",
                "away": m.get("away_zh") or m.get("away") or "",
                "ko": m.get("kickoff_cst") or "",
                "ph": m.get("phase") or "",
                "min": _minute_of(m),
                "score": m.get("score") or [0, 0],
                "_ko": ko,
            })
    items.sort(key=lambda x: x["_ko"])
    for x in items:
        x.pop("_ko", None)
    return {"updated": int(time.time()), "n": len(items), "matches": items}


def _pct3(arr):
    try:
        if not arr or len(arr) != 3:
            return None
        vals = [round(float(x) * 100.0) for x in arr]
        if max(vals) <= 1 and any(x != 0 for x in arr):
            return None
        return vals
    except Exception:
        return None


def find_match(key):
    for tag, st, ep in fresh_statuses(max_age=1800.0):
        m = (st.get("matches") or {}).get(key)
        if isinstance(m, dict):
            return tag, st, m
    # 兜底：看最近 6 个实时 tag 的 status.json（即使心跳已停，板子仍可拿到终场数据）
    cands = []
    if DATA.is_dir():
        for d in DATA.iterdir():
            if d.is_dir() and not _is_demo_tag(d.name):
                p = d / "status.json"
                if p.is_file():
                    cands.append((p.stat().st_mtime, d.name))
    cands.sort(reverse=True)
    for _, tag in cands[:6]:
        st = _load_json(DATA / tag / "status.json")
        if isinstance(st, dict):
            m = (st.get("matches") or {}).get(key)
            if isinstance(m, dict):
                return tag, st, m
    return None


def board_match(tag, st, key, m):
    p = _pct3((m.get("market") or {}).get("p"))
    mp = _pct3((m.get("model") or {}).get("p"))
    try:
        epoch = float(st.get("epoch") or 0)
    except Exception:
        epoch = 0.0
    minute = _minute_of(m)
    trend = []
    if p:
        with _BOARD_LOCK:
            h = _BOARD_HIST.get(key)
            if not h or h.get("tag") != tag:
                h = {"tag": tag, "epoch": 0.0, "pts": []}
                _BOARD_HIST[key] = h
            if not h["pts"] or (epoch - h["epoch"]) >= _BOARD_HIST_STEP:
                h["epoch"] = epoch
                h["pts"].append(p[0])
                del h["pts"][:-_BOARD_HIST_MAX]
            trend = list(h["pts"])
    ev = None
    evs = [x for x in (m.get("events") or []) if isinstance(x, dict)]
    if evs:
        e = evs[-1]
        if e.get("red"):
            ev = "red"
        elif e.get("goal"):
            ev = "goal"
        elif e.get("pen_miss"):
            ev = "penalty"
        try:
            ts = float(e.get("ts") or 0)
            if not ts or (time.time() - ts) > 240:
                ev = None
        except Exception:
            ev = None
    d = {
        "v": int(epoch) if epoch else 0,
        "id": key,
        "tag": tag,
        "lg": m.get("league_zh") or m.get("league") or "",
        "home": m.get("home_zh") or m.get("home") or "",
        "away": m.get("away_zh") or m.get("away") or "",
        "ko": m.get("kickoff_cst") or "",
        "ph": m.get("phase") or "",
        "st": m.get("state") or "",
        "min": minute,
        "score": m.get("score") or [0, 0],
        "p": p,
        "mp": mp,
        "trend": trend,
        "ev": ev,
    }
    tr = m.get("trend") or {}
    if isinstance(tr, dict) and tr:
        tt = tr.get("totals") or {}
        tot = {}
        for k, src in (("1.5", "over15"), ("2.5", "over25"), ("3.5", "over35")):
            v = tt.get(src)
            if isinstance(v, (int, float)):
                tot[k] = round(float(v) * 100.0)
        if tot:
            d["tot"] = tot
        n10 = tr.get("next10_goal_prob")
        if isinstance(n10, (int, float)):
            d["next10"] = round(float(n10) * 100.0)
    ew = m.get("early_warning")
    if isinstance(ew, dict) and ew:
        d["ew"] = 1 if ew.get("triggered") else 0
        p35 = ew.get("p_big35")
        if isinstance(p35, (int, float)):
            d["p35"] = round(float(p35) * 100.0)
    cb = m.get("odds_combo")
    if isinstance(cb, dict) and cb:
        d["cb"] = 1 if cb.get("available") else 0
        if cb.get("available"):
            try:
                d["cev"] = round(float(cb.get("expected_value") or 0.0), 2)
            except Exception:
                pass
            if cb.get("odds_source") == "pinnacle":
                d["cbs"] = "pin"
    pn = m.get("pinnacle")
    if isinstance(pn, dict) and pn.get("available"):
        ml = pn.get("moneyline") or {}
        try:
            if all((ml.get(k) or {}).get("fair_prob") is not None for k in ("home", "draw", "away")):
                d["pf"] = [round(float(ml[k]["fair_prob"]) * 100.0, 1) for k in ("home", "draw", "away")]
        except Exception:
            pass
        tt = pn.get("total") or {}
        if tt.get("line") is not None:
            d["ptl"] = tt.get("line")
            try:
                if tt.get("over"):
                    d["pto"] = round(float(tt["over"]["price"]), 2)
            except Exception:
                pass
    return d


def _resolve_report(rel):
    rel = (rel or "").lstrip("/")
    if not rel or ".." in rel or "\\" in rel:
        return None
    for root in (REPORTS, FEED):
        try:
            base = root.resolve()
            fp = (root / rel).resolve()
            fp.relative_to(base)
        except Exception:
            continue
        if fp.is_file():
            return fp
    return None

class Handler(http.server.SimpleHTTPRequestHandler):
    server_version = "inplay-preview/1.0"

    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s\n" % (datetime.datetime.now(CST).strftime("%H:%M:%S"), fmt % args))
        sys.stdout.flush()

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        hdrs = dict(extra or {})
        ae = (self.headers.get("Accept-Encoding") or "").lower() if getattr(self, "headers", None) else ""
        if (len(body) >= 512 and "gzip" in ae
                and (ctype.startswith("text/") or "json" in ctype or "javascript" in ctype or "svg" in ctype)):
            body = gzip.compress(body, 6)
            hdrs["Content-Encoding"] = "gzip"
            hdrs["Vary"] = "Accept-Encoding"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", hdrs.pop("Cache-Control", "no-store"))
        for k, v in hdrs.items():
            self.send_header(k, v)
        self.end_headers()
        if getattr(self, "command", "") != "HEAD":
            self.wfile.write(body)

    def do_POST(self):
        path = urlparse(self.path).path
        if path != "/admin/push":
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        if not ADMIN_TOKEN:
            return self._json({"error": "admin disabled"}, 503)
        tok = self.headers.get("X-Big5-Token") or ""
        if not hmac.compare_digest(tok, ADMIN_TOKEN):
            return self._json({"error": "forbidden"}, 403)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0 or n > MAX_UPLOAD:
            return self._json({"error": "bad body or too large"}, 400)
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            files = req.get("files") or {}
            if not isinstance(files, dict) or not files:
                raise ValueError("no files")
        except Exception as e:
            return self._json({"error": "bad json: %r" % (e,)}, 400)
        rid = re.sub(r"[^A-Za-z0-9_\-]", "", str(req.get("id") or ""))
        if not rid:
            rid = datetime.datetime.now(CST).strftime("%Y%m%d-%H%M%S")
        rel = REPORTS / "releases" / rid
        if rel.exists():
            rid = rid + "-" + datetime.datetime.now(CST).strftime("%H%M%S")
            rel = REPORTS / "releases" / rid
        rel.mkdir(parents=True, exist_ok=True)
        meta_files = []
        for name, b64 in files.items():
            nm = os.path.basename(str(name))
            if nm not in PUSH_FILES:
                continue
            try:
                data = base64.b64decode(b64)
            except Exception:
                continue
            (rel / nm).write_bytes(data)
            meta_files.append({"name": nm, "bytes": len(data)})
        if not meta_files:
            return self._json({"error": "no allowed files"}, 400)
        man = {"id": rid, "title": str(req.get("title") or "预测报告"),
               "pushed_at": datetime.datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
               "files": meta_files}
        (rel / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
        latest = REPORTS / "latest"
        try:
            if latest.is_symlink() or latest.exists():
                if latest.is_symlink():
                    latest.unlink()
                else:
                    shutil.rmtree(latest, ignore_errors=True)
            os.symlink(os.path.join("releases", rid), str(latest))
        except Exception:
            shutil.rmtree(latest, ignore_errors=True)
            shutil.copytree(rel, latest)
        print("[%s] pushed report %s (%d files)" % (
            datetime.datetime.now(CST).strftime("%H:%M:%S"), rid, len(meta_files)), flush=True)
        return self._json({"ok": True, "id": rid, "files": meta_files, "manifest": man})

    def _json(self, obj, code=200):
        return self._send(code, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                          "application/json; charset=utf-8")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, render_index())
        if path in ("/healthz", "/health"):
            return self._send(200, b"ok", "text/plain; charset=utf-8")
        if path == "/manifest.webmanifest":
            return self._send(200, json.dumps(MANIFEST, ensure_ascii=False, indent=1).encode("utf-8"),
                              "application/manifest+json; charset=utf-8")
        if path == "/sw.js":
            return self._send(200, SW_JS.encode("utf-8"), "application/javascript; charset=utf-8",
                              extra={"Service-Worker-Allowed": "/"})
        if path in ("/icon-192.png", "/icon-512.png", "/icon-maskable-512.png",
                    "/apple-touch-icon.png", "/favicon-32.png"):
            fp = ASSETS / path.lstrip("/")
            if fp.is_file():
                return self._send(200, fp.read_bytes(), "image/png",
                                  extra={"Cache-Control": "public, max-age=3600"})
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        if path == "/matches":
            return self._json(board_matches())
        m = MATCH_RE.match(path)
        if m:
            found = find_match(m.group(1))
            if not found:
                return self._json({"error": "match not found"}, 404)
            tag, st, mm = found
            return self._json(board_match(tag, st, m.group(1), mm))
        if path == "/board/report":
            fp = _resolve_report("latest/board.json")
            if not fp:
                return self._json({"error": "no report"}, 404)
            return self._send(200, fp.read_bytes(), "application/json; charset=utf-8")
        m = REPORT_RE.match(path)
        if m:
            fp = _resolve_report(m.group(1))
            if not fp:
                return self._send(404, b"not found", "text/plain; charset=utf-8")
            ctype = CTYPES.get(fp.suffix.lower(), "application/octet-stream")
            return self._send(200, fp.read_bytes(), ctype)
        m = ALLOW.match(path)
        if not m:
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        tag, fn = m.group(1), m.group(2)
        fp = DATA / tag / fn
        if fn == "live.html" and not fp.is_file():
            # 新 tag（例如午夜后开的新监控）还没有 live.html 时按需生成
            try:
                import live as live_mod
                live_mod.build(tag)
            except Exception:
                pass
        if not fp.is_file():
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        body = fp.read_bytes()
        if fn in ("status.json", "summary.json"):
            try:
                d = json.loads(body.decode("utf-8"))
                if fn == "status.json":
                    for k in ("source", "note"):
                        d.pop(k, None)
                    body = json.dumps(d, ensure_ascii=False).encode("utf-8")
                else:
                    d = {"matches": {k: {"pre_match": (v or {}).get("pre_match")}
                                     for k, v in (d.get("matches") or {}).items()}}
                    body = json.dumps(d, ensure_ascii=False).encode("utf-8")
            except Exception:
                pass
        if fn == "live.html":
            ctype = "text/html; charset=utf-8"
        elif fn == "summary.json":
            ctype = "application/json; charset=utf-8"
        elif path.endswith(".json"):
            ctype = "application/json; charset=utf-8"
        else:
            ctype = "application/octet-stream"
        return self._send(200, body, ctype)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "18790")))
    a = ap.parse_args()
    try:
        with socket.socket() as s:
            s.bind((a.host, a.port))
    except OSError:
        print("端口 %d 已被占用（服务可能已在运行），退出。" % a.port)
        return 0
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    srv = http.server.ThreadingHTTPServer((a.host, a.port), Handler)
    print("预览服务: http://%s:%d/  (Ctrl+C 停止)" % (a.host, a.port), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
