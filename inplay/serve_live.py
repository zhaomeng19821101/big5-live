# -*- coding: utf-8 -*-
"""临时预览服务器：把滚球直播页通过本机端口 + Tailscale Funnel 暴露给朋友看。

- 只做白名单静态服务：/（导航页）、/<tag>/live.html、/<tag>/status.json、/<tag>/summary.json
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
const CACHE = 'big5-live-v1';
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
<title>滚球实时 · 预览</title>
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
:root{--bg:#0a1120;--card:#111b2f;--card2:#0d1628;--bd:#1f2d49;--tx:#e8eef9;--mut:#8ea3c2;--h:#4f9cff;--ok:#3ddc97;--warn:#f5c451;--red:#ff5468}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(1200px 500px at 20% -10%,#13233f 0%,var(--bg) 55%);color:var(--tx);
font:14px/1.55 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;min-height:100vh}
.wrap{max-width:860px;margin:0 auto;padding:22px 14px 50px}
h1{margin:0 0 4px;font-size:21px;letter-spacing:.3px}h1 span{color:var(--h)}
.sub{color:var(--mut);font-size:12.5px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:15px;padding:14px 16px;margin-bottom:12px}
.card a.go{display:flex;justify-content:space-between;align-items:center;gap:10px;text-decoration:none;color:inherit}
.card a.go:hover{border-color:var(--h)}
.rpt .title{color:#e8eef9}.rpt .meta{margin-top:2px}
.rlinks{margin-top:8px;display:flex;flex-wrap:wrap;gap:8px}
.rlink{display:inline-block;padding:5px 12px;border-radius:999px;border:1px solid var(--bd);color:var(--h);text-decoration:none;font-size:13px}
.rlink:hover{border-color:var(--h)}
.badge{display:inline-block;font-size:11px;padding:1px 8px;border-radius:999px;border:1px solid var(--bd);color:var(--mut);margin-left:6px;vertical-align:middle}
.badge.live{color:var(--ok);border-color:#1d5c44;background:#0e2a20}
.badge.demo{color:var(--warn);border-color:#7a5a1d;background:#2a2412}
.title{font-size:16px;font-weight:700}
.meta{color:var(--mut);font-size:12px;margin-top:3px}
.mrow{display:flex;justify-content:space-between;gap:10px;padding:6px 0;border-top:1px dashed var(--bd);font-size:13.5px}
.mrow:first-of-type{border-top:0;margin-top:8px}
.mrow .sc{font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}
.mrow .st{color:var(--warn);font-size:12px;margin-left:6px}
.arrow{flex:none;color:var(--h);font-weight:700;font-size:13px;white-space:nowrap}
.note{color:var(--mut);font-size:11.5px;line-height:1.7;margin-top:16px}
.note b{color:#cddaf0;font-weight:600}
.empty{color:var(--mut);padding:26px 4px;text-align:center}
@media(max-width:560px){.wrap{padding:16px 12px calc(48px + env(safe-area-inset-bottom))}h1{font-size:19px}.card{padding:12px}}
</style></head><body><div class="wrap">
<h1>滚球实时 <span>· 预览</span></h1>
<div class="sub">临时演示服务器 · 页面内每 4 秒自动刷新 · 只读，不构成投注建议</div>
__REPORTS__
__CARDS__
<div class="note"><b>说明</b>：只读实时分析页（数据来自公开盘口与 ESPN，仅供看球参考，不构成投注建议）。如长时间无人访问，云端实例会自动休眠，首次打开需等待约半分钟唤醒。<br>
「回放演示」= 用 12-22 两场真实数据（切尔西–维拉、毕尔巴鄂–贝蒂斯）按时间推进合成，用来提前看滚球界面效果，<b>不是实时</b>；<br>
「实时」= 比赛日开赛后自动更新的实况，开赛后才会出现在上面。<br>
「预测报告」= 本机预测系统（五大联赛）赛前生成并推过来的报告页，手机可看正文/PDF。<br>
页面内容：比分/分钟、市场三向胜平负概率与模型参考线、未来 10 分钟进球与大小球趋势（带 ▲/▼ 增减）、滚动文字直播、技术统计（控球/射门/角球/牌）、概率滚动曲线。<br>
<b>手机安装</b>：浏览器菜单「添加到主屏幕 / 安装应用」即可当 App 用（全屏、可离线打开壳页，实时数据仍走网络）。</div>
</div>
<script>if('serviceWorker' in navigator){window.addEventListener('load',()=>{navigator.serviceWorker.register('/sw.js').catch(()=>{});});}</script>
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


def render_reports():
    man = _load_json(REPORTS / "latest" / "manifest.json")
    if not isinstance(man, dict):
        return ""
    have = [f.get("name") for f in (man.get("files") or []) if isinstance(f, dict)]
    links = []
    for nm, label in (("report.html", "网页版"), ("report.pdf", "PDF"),
                      ("report.md", "Markdown"), ("board.json", "开发板 JSON")):
        if nm in have:
            links.append('<a class="rlink" href="/reports/latest/%s">%s</a>' % (nm, label))
    if not links:
        return ""
    title = html.escape(str(man.get("title") or "预测报告"))
    when = html.escape(str(man.get("pushed_at") or man.get("date") or ""))
    return ('<div class="card rpt"><div class="title">预测报告 · %s</div>'
            '<div class="meta">%s</div><div class="rlinks">%s</div></div>') % (title, when, "".join(links))


def render_index():
    tags = collect_tags()
    if not tags:
        cards = '<div class="card empty">当前还没有可看的场次。<br>回放演示：在 inplay 目录运行 replay.py；实时：比赛日运行 monitor.py。</div>'
    else:
        cards = "".join(render_card(t, st) for _, t, st in tags)
    page = PAGE.replace("__REPORTS__", render_reports()).replace("__CARDS__", cards)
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
    return d


def _resolve_report(rel):
    rel = (rel or "").lstrip("/")
    if not rel or ".." in rel or "\\" in rel:
        return None
    try:
        base = REPORTS.resolve()
        fp = (REPORTS / rel).resolve()
        fp.relative_to(base)
    except Exception:
        return None
    return fp if fp.is_file() else None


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
