#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""inplay.monitor — 滚球实时监控 / 展示原型（A）

定位
----
* 只读：不碰生产 big5-predictor，不下单。
* 独立运行：自己的数据源（Polymarket Gamma / CLOB / Data API v2 / 体育 WS / ESPN core API）。
* 参考生产：赛前模型概率只作为 meta 里的 reference 留档；结构模型 λ 锚定在
  Polymarket 赛前自身价格上（与 B 历史回测同口径），不依赖生产 payload 是否更新。
* 输出面向未来网站：JSON（meta.json / books.jsonl / status.json / summary.json /
  report.html），前端可以直接轮询 status.json 或读取赛后 summary.json。

运行
----
    python monitor.py                # 完整监控（等开赛→滚球→两场结束→出报告）
    python monitor.py --once         # 自检：抓一次元数据/盘口/ESPN 状态后退出
    python monitor.py --tag 20261222 # 数据目录 data/<tag>/

关键环境
--------
* 本机 Python 3.13 + websocket-client（已装）；只依赖标准库 + websocket-client。
* Polymarket Data API 在本机 TLS 偶发 EOF，统一走 curl --ssl-no-revoke；
  Gamma / CLOB / ESPN core 直接用 urllib（带 curl 兜底）。
"""
from __future__ import annotations

import argparse
import csv
import gzip
import http.client
import json
import math
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import websocket  # websocket-client
except Exception:  # pragma: no cover
    websocket = None

try:
    import trend as trend_mod  # 趋势提示（未来10分钟进球 / 大小球概率），失败不影响监控
except Exception:  # pragma: no cover
    trend_mod = None

try:
    import early_warning as ew_mod  # 提前预警（60–70′ 大 3.5）：只做提示、不改概率，失败不影响监控
except Exception:  # pragma: no cover
    ew_mod = None

try:
    import odds_combo as combo_mod  # 多结果组合参考（凯利+方差，研究性对照），失败不影响监控
except Exception:  # pragma: no cover
    combo_mod = None

try:
    import pinnfeed_live as pf_mod  # Pinnacle 实时赔率（PinnFeed 免费档，延迟 30 秒）：市场对照 + 组合参考真实赔率
except Exception:  # pragma: no cover
    pf_mod = None

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CST = timezone(timedelta(hours=8))
UTC = timezone.utc
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE
PROD_PAYLOAD = Path(r"C:/Users/Administrator/WorkBuddy/2026-09-15-10-49-02/big5-predictor/_payload.json")

# 时间单位：赛前 λ 是「整场 94 分钟」的期望进球；滚球按剩余有效时间比例缩放。
TOTAL_MIN = 94.0

# ── 红牌项（2026-12-31 上线）：红牌后剩余 λ 乘数 ──
# 估计：B 集 500 场干净历史（inplay/hist，2026-09-20~12-20）中 91 场 97 张红牌、红牌后 16 球（红牌方）/84 球（对手）
#   经「非红牌场次同分钟窗口 实际/期望」基线校准后：红牌方 α=0.355（95% CI 0.20–0.52）、对手 β=1.671（1.37–2.01）
#   取整 α=0.35、β=1.67。验证：红牌后 2346 分钟点 Brier 0.2527→0.1948（按场 cluster bootstrap CI [-0.100,-0.015]）；
#   两折交叉：前半季拟合→后半季 Brier -0.081；固定 0.35/1.67 两折分别 -0.002 / -0.105。估计与验证脚本见 workspace
#   _redcard_fit.py / _redcard_validate.py / _redcard_cv.py。
RED_CARD_TEAM_MULT = 0.35
RED_CARD_OPP_MULT = 1.67
BOOK_INTERVAL = 10.0
ESPN_INTERVAL = 12.0
PLAYS_INTERVAL = 180.0
LIVE_INTERVAL = 20.0
STOPWORDS = {"fc", "afc", "cf", "sc", "club", "de", "du", "ac", "as", "sv", "us", "ca",
             "rcd", "cd", "balompie", "1913", "07", "1", "the", "and", "futbol", "calcio"}

# 联赛配置：Polymarket tag → ESPN 联赛代码 / 中文名（自动发现赛程用）
# group: top5 = 五大联赛；extra = 扩展联赛（五大联赛之外，用于先做大小球/进球趋势验证样本：
#   条件 = Polymarket 有 1X2 主盘 + ESPN 有 scoreboard/summary 实时数据）
LEAGUE_INFO = {
    "E0": {"tag": 82, "espn": "eng.1", "zh": "英超", "group": "top5"},
    "SP1": {"tag": 780, "espn": "esp.1", "zh": "西甲", "group": "top5"},
    "I1": {"tag": 101962, "espn": "ita.1", "zh": "意甲", "group": "top5"},
    "D1": {"tag": 1494, "espn": "ger.1", "zh": "德甲", "group": "top5"},
    "F1": {"tag": 102070, "espn": "fra.1", "zh": "法甲", "group": "top5"},
    # ── 扩展联赛（2026-12-23 增补）──
    "GRE1": {"tag": 105730, "espn": "gre.1", "zh": "希腊超", "group": "extra"},
    "POR1": {"tag": 101772, "espn": "por.1", "zh": "葡超", "group": "extra"},
}

# 扩展联赛常见队的中文名（Polymarket title 全名 → 中文）；查不到就显示英文原名
TEAM_ZH = {
    # 希腊超
    "olympiacos piraeus": "奥林匹亚科斯", "aek athens": "雅典AEK", "paok": "塞萨洛尼基",
    "panathinaikos": "帕纳辛奈科斯", "aris thessalonikis": "阿里斯", "ofi": "OFI克里特",
    "aek kifisias": "基菲夏", "ps kalamata": "卡拉马塔", "asteras tripolis": "特里波利之星",
    "ags asteras tripolis": "特里波利之星", "gs niki volou": "尼基沃洛斯",
    # 葡超
    "fc porto": "波尔图", "sl benfica": "本菲卡", "sporting cp": "葡萄牙体育", "sc braga": "布拉加",
    "vitoria sc": "吉马良斯", "fc famalicao": "法马利康", "gil vicente fc": "吉尔维森特",
    "fc arouca": "阿鲁卡", "cd nacional": "国民队", "cd santa clara": "圣克拉拉",
    "cf estrela da amadora": "阿马多拉之星", "cs maritimo": "马里蒂莫", "moreirense fc": "莫雷伦斯",
    "rio ave fc": "里奥阿维", "estoril praia": "埃斯托里尔", "casa pia ac": "卡萨皮亚",
}
MAIN_SLUG_RE = re.compile(r"^[a-z0-9]+-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}$")


def _team_zh(name):
    """队名 → 中文（TEAM_ZH 精确匹配，去重音/小写后查；查不到返回英文原名）。"""
    if not name:
        return name
    return TEAM_ZH.get(" ".join(norm_name(name).split()), name)


STARTED_GRACE_SEC = 4 * 3600  # 开球后仍纳入发现的宽限（覆盖进行中/刚终场）


def discover_matches(hours=12, leagues=None, max_matches=6, log=print):
    """自动发现未来 hours 小时内 LEAGUE_INFO 各联赛的 Polymarket 主盘（H/D/A 三个 moneyline 市场）。

    默认只扫五大联赛（group=top5）；扩展联赛（GRE1/POR1，group=extra）只在 leagues 里显式点名时才扫。
    """
    now = time.time()
    # Gamma 的 end_date_min 过滤的是事件 endDate（足球事件 = 开球时刻），所以下界要回退宽限窗口，
    # 否则开球后发现不了进行中的场次（2026-12-26 实测：ast-lee endDate=12:30Z，now 之后查询直接漏掉）。
    lo = datetime.fromtimestamp(now - STARTED_GRACE_SEC, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    hi = datetime.fromtimestamp(now + hours * 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for lg, info in LEAGUE_INFO.items():
        if leagues:
            if lg not in leagues:
                continue
        elif info.get("group") != "top5":
            continue
        url = ("https://gamma-api.polymarket.com/events?tag_id=%d&closed=false&limit=500&offset=0"
               "&order=endDate&ascending=true&end_date_min=%s&end_date_max=%s" % (info["tag"], lo, hi))
        try:
            evs = http_get_json(url, timeout=20, tries=2)
        except Exception as e:
            log("自动发现 %s 失败: %r" % (lg, e))
            continue
        for ev in evs if isinstance(evs, list) else []:
            slug = ev.get("slug") or ""
            if not MAIN_SLUG_RE.match(slug):
                continue
            mks = [mk for mk in (ev.get("markets") or []) if mk.get("sportsMarketType") == "moneyline"]
            if len(mks) < 3 or ev.get("closed"):
                continue
            gs = None
            for mk in mks:
                gs = gs or mk.get("gameStartTime")
            try:
                ko = parse_iso(gs or ev.get("endDate")).timestamp()
            except Exception:
                continue
            # 已开球但仍在进行（或刚结束）的场次也要发现：monitor 在开球后才启动时不能漏掉正在踢的比赛
            if ko < now - STARTED_GRACE_SEC or ko > now + hours * 3600:
                continue
            title = ev.get("title") or ""
            home_t, away_t = (title.split(" vs. ", 1) + ["", ""])[:2]
            home_t, away_t = home_t.strip(), away_t.strip()
            out.append(dict(
                key=slug, league=lg, league_zh=info["zh"], espn_league=info["espn"], pm_slug=slug,
                home=home_t, away=away_t, home_zh=_team_zh(home_t), away_zh=_team_zh(away_t),
                prod_home=home_t, prod_away=away_t,
                kickoff_expected=datetime.fromtimestamp(ko, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                kickoff_epoch=ko, fallback_file="_pm_auto.json"))
    out.sort(key=lambda x: x["kickoff_epoch"])
    if max_matches and len(out) > max_matches:
        log("自动发现 %d 场，按开球时间取前 %d 场" % (len(out), max_matches))
        out = out[:max_matches]
    return out


MATCHES = [
    dict(key="epl-che-ast-2026-12-21", league="E0", league_zh="英超", espn_league="eng.1",
         pm_slug="epl-che-ast-2026-12-21", home="Chelsea FC", away="Aston Villa FC",
         home_zh="切尔西", away_zh="维拉", prod_home="Chelsea", prod_away="Aston Villa",
         kickoff_expected="2026-12-21T20:00:00Z", fallback_file="_pm_epl.json"),
    dict(key="lal-bil-bet-2026-12-21", league="SP1", league_zh="西甲", espn_league="esp.1",
         pm_slug="lal-bil-bet-2026-12-21", home="Athletic Club", away="Real Betis Balompié",
         home_zh="毕尔巴鄂竞技", away_zh="皇家贝蒂斯", prod_home="Ath Bilbao", prod_away="Betis",
         kickoff_expected="2026-12-21T20:00:00Z", fallback_file="_pm_lal.json"),
]


# ────────────────────────────── 基础工具 ──────────────────────────────

def now_iso(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, CST).strftime("%Y-%m-%d %H:%M:%S")


def parse_iso(s):
    if not s:
        return None
    s = str(s).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if re.search(r"[+-]\d\d$", s):
        s += ":00"
    s = s.replace(" ", "T", 1)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


_POOL_LOCK = threading.Lock()
_POOLS = {}


def _pool_get(host):
    with _POOL_LOCK:
        lst = _POOLS.setdefault(host, [])
        return lst.pop() if lst else None


def _pool_put(host, conn):
    with _POOL_LOCK:
        _POOLS.setdefault(host, []).append(conn)


def http_get_json(url, timeout=10, tries=2):
    """HTTPS keep-alive 连接池 + gzip；失败重建连接重试，最后 curl 兜底。

    本机到境外 HTTPS 握手约 6 秒，必须复用连接，否则每次请求都慢 6 秒。
    """
    u = urllib.parse.urlparse(url)
    host = u.hostname
    path = u.path + ("?" + u.query if u.query else "")
    headers = {"User-Agent": UA, "Accept": "application/json",
               "Accept-Encoding": "gzip", "Connection": "keep-alive"}
    last = None
    for attempt in range(int(tries) + 1):
        conn = _pool_get(host)
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(host, 443, timeout=max(float(timeout), 15.0), context=SSL_CTX)
            else:
                try:
                    if conn.sock is not None:
                        conn.sock.settimeout(float(timeout))
                except Exception:
                    pass
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            status = resp.status
            close = bool(resp.will_close) or (resp.getheader("Connection") or "").lower() == "close"
            if status != 200:
                if close:
                    conn.close()
                    conn = None
                else:
                    _pool_put(host, conn)
                    conn = None
                raise RuntimeError("HTTP %s" % status)
            if close:
                conn.close()
            else:
                _pool_put(host, conn)
            conn = None
            return json.loads(body.decode("utf-8"))
        except Exception as e:
            last = repr(e)[:140]
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            time.sleep(0.3)
    for i in range(max(1, int(tries))):
        try:
            curl_extra = ["--ssl-no-revoke"] if sys.platform == "win32" else []
            r = subprocess.run(["curl", "-s", "--compressed"] + curl_extra + ["-m", str(int(timeout) + 6),
                                "-A", UA, "-H", "Accept: application/json", url],
                               capture_output=True, timeout=timeout + 10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout.decode("utf-8"))
            last = "curl rc=%s" % r.returncode
        except Exception as e:
            last = repr(e)[:140]
        time.sleep(0.4)
    raise RuntimeError("GET fail %s: %s" % (url[:110], last))


def norm_name(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    return re.sub(r"[^a-z0-9 ]", " ", s)


def team_tokens(s):
    return [t for t in norm_name(s).split() if t and t not in STOPWORDS]


def team_overlap(a, b):
    ta, tb = set(team_tokens(a)), set(team_tokens(b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def espn_name_score(espn_name, m):
    nm = espn_name or ""
    if " at " in nm:
        away_s, home_s = nm.split(" at ", 1)
    elif " vs " in nm:
        home_s, away_s = nm.split(" vs ", 1)
    else:
        return 0.0
    s1 = team_overlap(home_s, m["home"])
    s2 = team_overlap(away_s, m["away"])
    if s1 < 0.5 or s2 < 0.5:
        return 0.0
    return s1 + s2


def ensure_dir(p):
    p = Path(p)
    p.mkdir(parents=True, exist_ok=True)
    return p


def atomic_write_json(path, obj):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def team_side(name, home_title, away_title):
    """ESPN 事件队名 → 'H' / 'A' / None（复用 team_overlap；兜底子串）。"""
    nm = name or ""
    if not nm:
        return None
    sh = team_overlap(nm, home_title or "")
    sa = team_overlap(nm, away_title or "")
    if max(sh, sa) >= 0.5:
        return "H" if sh >= sa else "A"
    nh = norm_name(nm).strip()
    hh = norm_name(home_title or "").strip()
    aa = norm_name(away_title or "").strip()
    if nh and hh and (nh in hh or hh in nh):
        return "H"
    if nh and aa and (nh in aa or aa in nh):
        return "A"
    return None


def red_card_counts(events, home_title, away_title, minute=None):
    """已发生的红牌张数 (主队, 客队)；minute 给定时只统计已到分钟的（clock 秒或 em 分钟）。"""
    rh = ra = 0
    for e in events or []:
        if not e.get("red"):
            continue
        tmin = None
        if e.get("clock") is not None:
            try:
                tmin = float(e["clock"]) / 60.0
            except Exception:
                tmin = None
        elif e.get("em") is not None:
            try:
                tmin = float(e["em"])
            except Exception:
                tmin = None
        if minute is not None and tmin is not None and tmin > float(minute) + 1.0:
            continue
        side = team_side(e.get("team"), home_title, away_title)
        if side is None:
            m2 = re.search(r"\(([^)]+)\)", e.get("text") or "")
            if m2:
                side = team_side(m2.group(1), home_title, away_title)
        if side == "H":
            rh += 1
        elif side == "A":
            ra += 1
    return rh, ra


def red_card_lambdas(lam_h, lam_a, red_home, red_away):
    """红牌后剩余 λ：红牌方 ×α、对手 ×β；双方都有红牌时两边同乘 α×β（近似）。"""
    if not red_home and not red_away:
        return lam_h, lam_a
    a, b = RED_CARD_TEAM_MULT, RED_CARD_OPP_MULT
    if red_home and red_away:
        return lam_h * a * b, lam_a * a * b
    if red_home:
        return lam_h * a, lam_a * b
    return lam_h * b, lam_a * a


# ────────────────────────────── 泊松结构模型 ──────────────────────────────

def _pois_vec(lam, n=14):
    p = [math.exp(-lam)]
    for k in range(1, n + 1):
        p.append(p[-1] * lam / k)
    return p


def poisson_outcome_probs(lh, la, gh=0, ga=0, maxg=14):
    """独立泊松：主队已进 gh、客队已进 ga，剩余时间期望进球 lh/la → [H,D,A]。"""
    ph, pa = _pois_vec(lh, maxg), _pois_vec(la, maxg)
    H = D = A = 0.0
    for x in range(maxg + 1):
        for y in range(maxg + 1):
            q = ph[x] * pa[y]
            if gh + x > ga + y:
                H += q
            elif gh + x == ga + y:
                D += q
            else:
                A += q
    s = H + D + A
    return [H / s, D / s, A / s] if s > 0 else [1 / 3, 1 / 3, 1 / 3]


def fit_lambdas(p, total_note=None):
    """把赛前 1X2 概率反解为独立泊松的整场 λ主/λ客（粗网格 + 局部细化）。"""
    p = [float(x) for x in p]
    best = (1e9, 1.4, 1.1)
    for ih in range(2, 41):
        lh = ih * 0.1
        for ia in range(2, 41):
            la = ia * 0.1
            q = poisson_outcome_probs(lh, la)
            err = (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2 + (q[2] - p[2]) ** 2
            if err < best[0]:
                best = (err, lh, la)
    _, bh, ba = best
    for ih in range(-8, 9):
        lh = max(0.05, bh + ih * 0.0125)
        for ia in range(-8, 9):
            la = max(0.05, ba + ia * 0.0125)
            q = poisson_outcome_probs(lh, la)
            err = (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2 + (q[2] - p[2]) ** 2
            if err < best[0]:
                best = (err, lh, la)
    return best[1], best[2], best[0]


def inplay_probs(lam_h, lam_a, gh, ga, minute, finished=False):
    if finished:
        if gh > ga:
            return [1.0, 0.0, 0.0]
        if gh == ga:
            return [0.0, 1.0, 0.0]
        return [0.0, 0.0, 1.0]
    minute = max(0.0, float(minute or 0.0))
    rem = max(0.0, (TOTAL_MIN - minute) / TOTAL_MIN)
    return poisson_outcome_probs(lam_h * rem, lam_a * rem, gh, ga)


# ────────────────────────────── 数据抓取 ──────────────────────────────

def fetch_event_meta(m, log=print):
    """取 Polymarket 事件与 3 个 moneyline 市场（H/D/A → Yes token / conditionId）。"""
    ev = None
    try:
        d = http_get_json("https://gamma-api.polymarket.com/events?slug=" + m["pm_slug"], timeout=12, tries=2)
        if isinstance(d, list) and d:
            ev = d[0]
    except Exception as e:
        log("Gamma 事件抓取失败，尝试本地兜底: %r" % (e,))
    if ev is None:
        fp = ROOT.parent / m["fallback_file"]
        if fp.exists():
            d = json.loads(fp.read_text(encoding="utf-8"))
            ev = d[0] if isinstance(d, list) else None
            log("使用本地快照 %s 作为事件元数据" % fp.name)
    if ev is None:
        raise RuntimeError("no event meta for " + m["pm_slug"])

    title = ev.get("title", "")
    home_t, away_t = (title.split(" vs. ", 1) + ["", ""])[:2]
    home_t, away_t = home_t.strip(), away_t.strip()
    kickoff = None
    try:
        kickoff = parse_iso(ev.get("endDate"))
    except Exception:
        pass
    markets = {}
    for mk in ev.get("markets", []):
        if mk.get("sportsMarketType") != "moneyline":
            continue
        q = mk.get("question", "")
        if "end in a draw" in q:
            side = "D"
        elif home_t and q.startswith("Will " + home_t + " win"):
            side = "H"
        elif away_t and q.startswith("Will " + away_t + " win"):
            side = "A"
        else:
            suf = (mk.get("slug") or "").rsplit("-", 1)[-1]
            parts = (ev.get("slug") or "").split("-")
            side = "D" if suf == "draw" else ("H" if len(parts) > 2 and suf == parts[1] else ("A" if len(parts) > 2 and suf == parts[2] else None))
        if side is None:
            log("警告：无法归类市场 %s" % q)
            continue
        toks = mk.get("clobTokenIds")
        toks = json.loads(toks) if isinstance(toks, str) else (toks or [])
        gs = mk.get("gameStartTime") or ev.get("endDate")
        try:
            gs_dt = parse_iso(gs)
            if gs_dt and (kickoff is None or gs_dt < kickoff):
                kickoff = gs_dt
        except Exception:
            pass
        markets[side] = {
            "market_id": mk.get("id"), "slug": mk.get("slug"), "question": q,
            "condition_id": mk.get("conditionId"),
            "yes_token": toks[0] if len(toks) > 0 else None,
            "no_token": toks[1] if len(toks) > 1 else None,
            "volume": mk.get("volume"), "game_start": gs,
            "fee_schedule": mk.get("feeSchedule"),
        }
    if kickoff is None:
        kickoff = parse_iso(m.get("kickoff_expected"))
    if set(markets) != {"H", "D", "A"}:
        raise RuntimeError("moneyline 市场不完整: %s" % sorted(markets))
    return {
        "key": m["key"], "league": m["league"], "league_zh": m["league_zh"],
        "pm_slug": ev.get("slug"), "title": title, "home_title": home_t, "away_title": away_t,
        "gamma_id": ev.get("id"), "gameId": ev.get("gameId"),
        "kickoff_iso": kickoff.isoformat(), "kickoff_epoch": kickoff.timestamp(),
        "volume": ev.get("volume"), "liquidity": ev.get("liquidity"),
        "markets": markets, "fetched_at": now_iso(),
    }


TEAM_ALIAS = {
    "ath bilbao": "athletic club", "betis": "real betis balompie",
    "man city": "manchester city", "man utd": "manchester united", "man united": "manchester united",
    "spurs": "tottenham hotspur", "wolves": "wolverhampton wanderers",
    "brighton": "brighton hove albion", "forest": "nottingham forest",
    "nott m forest": "nottingham forest", "nottm forest": "nottingham forest",
    "west ham": "west ham united", "newcastle": "newcastle united", "leeds": "leeds united",
}


CLUB_TOKENS = {"fc", "afc", "cf", "sc", "ac", "club", "football"}


def _canon_team(s):
    """队名规范化：去符号/连接词 and、剥掉首尾俱乐部标记(FC/AFC/CF…)、再套别名。
    2026-12-26 踩坑：payload 简称 'AFC Bournemouth' / 'Brighton'，Gamma 全称
    'AFC Bournemouth' / 'Brighton & Hove Albion FC'（norm 后 'brighton and hove albion fc'），
    旧逻辑直接 startswith 匹配不上 → 两场拿不到 prod_ref.goals → λ 为空 → 趋势大小球整块空。"""
    t = " ".join(norm_name(s).split())
    toks = [x for x in t.replace(" and ", " ").split() if x]
    while toks and toks[0] in CLUB_TOKENS:
        toks.pop(0)
    while toks and toks[-1] in CLUB_TOKENS:
        toks.pop()
    out = " ".join(toks)
    return TEAM_ALIAS.get(out, out)


def _team_like(full, short):
    """宽松队名匹配（生产 payload 用简称如 Chelsea / Ath Bilbao / AFC Bournemouth，Polymarket 用全称）。"""
    sa = _canon_team(full)
    sb = _canon_team(short)
    if not sa or not sb:
        return False
    return sa == sb or sa.startswith(sb + " ") or sb.startswith(sa + " ")


def _pct3(v):
    """把生产 payload 里的 [46.36, 24.84, 28.8] 百分比或 0-1 概率统一成 0-1。"""
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        return None
    try:
        vals = [float(x) for x in v]
    except Exception:
        return None
    if max(vals) > 1.5:
        vals = [x / 100.0 for x in vals]
    return [round(x, 4) for x in vals]


PROD_REF_LOCAL = Path(__file__).resolve().parent / "prod_ref.json"


def prod_reference(m):
    try:
        # 本地读预测系统完整 payload；部署到 Render 等 Linux 主机时没有那个 Windows 路径，
        # 改读随代码带上的精简快照 prod_ref.json（只含 home/away/goals/models/odds）。
        p = None
        for pp in (PROD_PAYLOAD, PROD_REF_LOCAL):
            if pp.exists():
                p = json.loads(pp.read_text(encoding="utf-8"))
                break
        if p is None:
            return None
        for f in p.get("leagues", {}).get(m["league"], {}).get("fixtures", []):
            if (_team_like(f.get("home"), m.get("prod_home") or m.get("home") or "")
                    and _team_like(f.get("away"), m.get("prod_away") or m.get("away") or "")):
                return {
                    "generated_at": p.get("meta", {}).get("generated_at"),
                    "models": f.get("models"), "goals": f.get("goals"),
                    "odds": f.get("odds"),
                    "note": "仅作赛前参考留档；实时结构模型不依赖此结果",
                }
    except Exception:
        return None
    return None


def parse_book(d):
    if not isinstance(d, dict):
        return None
    bids = []
    for x in d.get("bids") or []:
        try:
            bids.append((float(x["price"]), float(x["size"])))
        except Exception:
            pass
    asks = []
    for x in d.get("asks") or []:
        try:
            asks.append((float(x["price"]), float(x["size"])))
        except Exception:
            pass
    bids.sort(reverse=True)
    asks.sort()
    if not bids and not asks:
        return None
    bb, bs = bids[0] if bids else (None, 0.0)
    ba, as_ = asks[0] if asks else (None, 0.0)
    mid = None
    if bb is not None and ba is not None:
        mid = (bb + ba) / 2.0
    elif bb is not None:
        mid = bb
    elif ba is not None:
        mid = ba
    bd_sh = sum(s for p, s in bids if bb is not None and p >= bb - 0.02 + 1e-9)
    bd_usd = sum(p * s for p, s in bids if bb is not None and p >= bb - 0.02 + 1e-9)
    ad_sh = sum(s for p, s in asks if ba is not None and p <= ba + 0.02 + 1e-9)
    ad_usd = sum(p * s for p, s in asks if ba is not None and p <= ba + 0.02 + 1e-9)
    return {
        "bid": bb, "ask": ba, "mid": mid, "bid_sz": bs, "ask_sz": as_,
        "bid_sh_2c": round(bd_sh, 2), "ask_sh_2c": round(ad_sh, 2),
        "bid_usd_2c": round(bd_usd, 1), "ask_usd_2c": round(ad_usd, 1),
        "book_ts": d.get("timestamp"),
    }


def fetch_book(token, timeout=5, tries=2):
    if not token:
        return None
    url = "https://clob.polymarket.com/book?token_id=" + str(token)
    try:
        d = http_get_json(url, timeout=timeout, tries=tries)
        return parse_book(d)
    except Exception:
        return None


# ────────────────────────────── 运行时状态 ──────────────────────────────

class Runtime:
    def __init__(self, tag, once=False, matches=None):
        self.tag = tag
        self.once = once
        self.base = ensure_dir(DATA / tag)
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.log_path = self.base / "monitor.log"
        self.states = {}
        self.ew = ew_mod.EarlyWarning() if ew_mod is not None else None
        self.combo = combo_mod.OddsCombination(500) if combo_mod is not None else None
        self.pf = None
        if pf_mod is not None:
            try:
                self.pf = pf_mod.PinnFeedLive(interval=45.0, log=self.log)
            except Exception:
                self.pf = None
        for m in (matches if matches is not None else MATCHES):
            d = ensure_dir(self.base / m["key"])
            st = {
                "cfg": m, "dir": d, "meta": None,
                "score": [0, 0], "espn_state": "pre", "espn_detail": "", "espn_period": 0,
                "espn_clock": 0.0, "espn_ts": 0.0, "ft_ts": None,
                "lambdas": None, "lam_frozen": False, "pre_norm": [], "last_fit": 0.0,
                "espn": {}, "events": {}, "ws": {}, "n_polls": 0, "last_record": None,
                "ws_msgs": 0, "errors": {"books": 0, "espn": 0, "ws": 0},
                "live": None, "live_ts": 0.0, "trend_prev": None, "commentary_seen": 0,
                "comm_all": [],
            }
            self.states[m["key"]] = st

    def log(self, msg, key=None):
        line = "[%s] %s" % (now_iso(), ("%s " % key if key else "") + str(msg))
        print(line, flush=True)
        try:
            with self.lock:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:
            pass

    def append_jsonl(self, path, obj):
        with self.lock:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")

    def snapshot(self, key):
        st = self.states[key]
        now = time.time()
        kickoff = st["meta"]["kickoff_epoch"] if st["meta"] else now
        state = st["espn_state"]
        if state == "post":
            phase = "FT"
        elif state == "in":
            dtxt = (st["espn_detail"] or "").lower()
            clk = st["espn_clock"] or 0.0
            if "halftime" in dtxt or ("half" in dtxt and "2nd" not in dtxt and clk >= 2600):
                phase = "HT"
            elif (st["espn_period"] or 0) >= 2 or clk > 2700:
                phase = "2H"
            else:
                phase = "1H"
        else:
            phase = "pre"
        minute = round((st["espn_clock"] or 0.0) / 60.0, 2) if state in ("in", "post") else round((now - kickoff) / 60.0, 2)
        return {
            "score": list(st["score"]), "state": state, "phase": phase, "minute": minute,
            "period": st["espn_period"], "detail": st["espn_detail"],
            "espn_age_s": round(now - st["espn_ts"], 1) if st["espn_ts"] else None,
        }


# ────────────────────────────── 采集线程 ──────────────────────────────

def espn_scoreboard(league, yyyymmdd):
    return http_get_json("https://site.web.api.espn.com/apis/site/v2/sports/soccer/%s/scoreboard?dates=%s"
                         % (league, yyyymmdd), timeout=10, tries=2)


def resolve_espn(rt, key):
    """用 site.web.api.espn.com/scoreboard 找事件 id（单请求约 15KB）。"""
    st = rt.states[key]
    m, meta = st["cfg"], st["meta"]
    ko = datetime.fromtimestamp(meta["kickoff_epoch"], UTC)
    best = (0.0, None)
    seen = set()
    for off in (-1, 0, 1):
        ds = (ko + timedelta(days=off)).strftime("%Y%m%d")
        try:
            d = espn_scoreboard(m["espn_league"], ds)
        except Exception as e:
            rt.log("ESPN scoreboard 失败 %s: %r" % (ds, e), key)
            continue
        for ev in d.get("events", []) or []:
            if ev.get("id") in seen:
                continue
            seen.add(ev.get("id"))
            sc = espn_name_score(ev.get("name"), m)
            if sc > best[0]:
                best = (sc, ev)
    if not best[1] or best[0] < 0.8:
        raise RuntimeError("ESPN 事件匹配失败 score=%s name=%s" % (best[0], (best[1] or {}).get("name")))
    ev = best[1]
    dt = parse_iso(ev.get("date"))
    st["espn"] = {"event_id": ev.get("id"), "name": ev.get("name"), "date": ev.get("date"),
                  "scoreboard_date": dt.astimezone(UTC).strftime("%Y%m%d") if dt else None}
    rt.log("ESPN 事件匹配成功: id=%s name=%s score=%.2f" % (ev.get("id"), ev.get("name"), best[0]), key)


def espn_fetch_state(rt, key):
    st = rt.states[key]
    ep = st["espn"]
    m = st["cfg"]
    if not ep.get("event_id"):
        resolve_espn(rt, key)
        ep = st["espn"]
    ds = ep.get("scoreboard_date") or datetime.fromtimestamp(st["meta"]["kickoff_epoch"], UTC).strftime("%Y%m%d")
    d = espn_scoreboard(m["espn_league"], ds)
    ev = next((x for x in (d.get("events") or []) if str(x.get("id")) == str(ep["event_id"])), None)
    if ev is None:
        raise RuntimeError("event %s 不在 scoreboard %s" % (ep["event_id"], ds))
    status = ev.get("status") or {}
    typ = status.get("type") or {}
    new_state = typ.get("state") or "pre"
    detail = typ.get("description") or typ.get("detail") or typ.get("name") or ""
    clock = float(status.get("clock") or 0.0)
    period = int(status.get("period") or 0)
    if period == 0:
        period = 2 if clock > 2700 else (1 if clock > 0 else 0)
    comp = (ev.get("competitions") or [{}])[0]
    score = [0, 0]
    for t in comp.get("competitors", []) or []:
        ha = t.get("homeAway")
        idx = 0 if ha == "home" else (1 if ha == "away" else None)
        if idx is not None:
            try:
                score[idx] = int(round(float(t.get("score") or 0)))
            except Exception:
                pass
    with rt.lock:
        prev = (st["espn_state"], tuple(st["score"]), st["espn_detail"])
        st["espn_state"] = new_state
        st["espn_detail"] = detail
        st["espn_period"] = period
        st["espn_clock"] = clock
        st["espn_ts"] = time.time()
        st["score"] = score
        if new_state == "post" and st["ft_ts"] is None:
            st["ft_ts"] = time.time()
        changed = prev != (new_state, tuple(score), detail)
        rec = None
        if changed:
            rec = {"ts": now_iso(), "epoch": round(time.time(), 2), "key": key, "state": new_state,
                   "detail": detail, "score": score, "period": period, "clock": clock,
                   "display_clock": status.get("displayClock")}
    if rec:
        rt.append_jsonl(st["dir"] / "state.jsonl", rec)
        rt.log("状态变化 state=%s detail=%s score=%s period=%s clock=%.0f" % (new_state, detail, score, period, clock), key)


def espn_poll_loop(rt):
    while not rt.stop.is_set():
        t0 = time.time()
        for key, st in rt.states.items():
            if rt.stop.is_set():
                break
            try:
                espn_fetch_state(rt, key)
            except Exception as e:
                st["errors"]["espn"] += 1
                rt.log("ESPN 轮询失败: %r" % (e,), key)
        rt.stop.wait(max(1.0, ESPN_INTERVAL - (time.time() - t0)))


def espn_fetch_plays(rt, key):
    """summary.keyEvents：进球 / 红牌 / 点球未进（含 wallclock 与事件后比分）。"""
    st = rt.states[key]
    ep = st["espn"]
    m = st["cfg"]
    if not ep.get("event_id"):
        return []
    d = http_get_json("https://site.web.api.espn.com/apis/site/v2/sports/soccer/%s/summary?event=%s"
                      % (m["espn_league"], ep["event_id"]), timeout=15, tries=2)
    ke = d.get("keyEvents") or []
    out = []
    score = [0, 0]
    for x in ke:
        typ = x.get("type") or {}
        ttext = typ.get("text") or ""
        is_goal = bool(x.get("scoringPlay")) or ttext in ("Goal", "Own Goal", "Penalty - Scored")
        is_red = bool(x.get("redCard")) or ("Red Card" in ttext) or ("Second Yellow" in ttext)
        is_pen_miss = ("Penalty" in ttext and "Missed" in ttext)
        text = x.get("text") or ""
        if is_goal:
            msc = re.search(r"(\d+)\s*,\s*[^0-9]*?(\d+)\s*\.", text)
            if msc:
                try:
                    score = [int(msc.group(1)), int(msc.group(2))]
                except Exception:
                    pass
        if not (is_goal or is_red or is_pen_miss):
            continue
        clk = x.get("clock") or {}
        per = x.get("period") or {}
        wc = x.get("wallclock")
        ts = None
        try:
            ts = parse_iso(wc).timestamp()
        except Exception:
            pass
        out.append({
            "id": x.get("id"), "ts": ts, "wallclock": wc,
            "minute": clk.get("displayValue") or "", "clock": clk.get("value"),
            "period": per.get("number") if isinstance(per, dict) else per,
            "home": score[0], "away": score[1],
            "goal": is_goal, "red": is_red, "pen_miss": is_pen_miss,
            "team": ((x.get("team") or {}).get("displayName") if isinstance(x.get("team"), dict) else None),
            "type": ttext, "text": text,
        })
    out.sort(key=lambda e: (e["ts"] is None, e["ts"] or 0, e["clock"] or 0))
    with rt.lock:
        for e in out:
            st["events"][str(e["id"])] = e
    return sorted(st["events"].values(), key=lambda e: (e["ts"] is None, e["ts"] or 0, e["clock"] or 0))


def espn_plays_loop(rt):
    while not rt.stop.is_set():
        t0 = time.time()
        for key, st in rt.states.items():
            if rt.stop.is_set():
                break
            meta = st["meta"]
            if not meta:
                continue
            # 只在开赛前 5 分钟到两场都结束之间拉 plays，避免整夜空转
            if time.time() < meta["kickoff_epoch"] - 300:
                continue
            if st["ft_ts"] and time.time() > st["ft_ts"] + 900:
                continue
            try:
                evs = espn_fetch_plays(rt, key)
                rt.append_jsonl(st["dir"] / "events_snap.jsonl",
                                {"ts": now_iso(), "epoch": round(time.time(), 2), "events": evs})
            except Exception as e:
                rt.log("plays 拉取失败: %r" % (e,), key)
        rt.stop.wait(max(5.0, PLAYS_INTERVAL - (time.time() - t0)))


def _stat_map(stats_list):
    out = {}
    for x in stats_list or []:
        nm = x.get("name")
        if nm:
            out[nm] = x.get("displayValue")
    return out


def parse_commentary_item(c, i=0):
    """ESPN commentary 单条 → 结构化（分钟、英文原文、类型、球队、进球/红牌/黄牌标记）。"""
    pl = c.get("play") or {}
    ty = str((pl.get("type") or {}).get("type") or "").strip().lower()
    tm = c.get("time") or {}
    team = ((pl.get("team") or {}).get("displayName") or "")
    txt = (c.get("text") or "").strip()
    return {
        "seq": c.get("sequence", i), "minute": tm.get("displayValue") or "",
        "text": txt, "type": ty, "team": team,
        "goal": bool(ty.startswith("goal") or pl.get("scoringPlay")),
        "red": bool(ty == "red-card" or pl.get("redCard")),
        "yellow": bool(ty == "yellow-card"),
        "period": ((pl.get("period") or {}).get("number")),
    }


def _norm_team_name(x):
    s = re.sub(r"\b(fc|afc|cf|sc|club)\b", " ", (x or "").lower()).replace(".", " ")
    return re.sub(r"\s+", " ", s).strip()


def _side_zh(name, m):
    """把 ESPN/配置里的英文队名对到本场主/客队的中文名；对不上返回原名。"""
    z = (name or "").strip()
    if not z:
        return ""
    n = _norm_team_name(z)
    for en, zh in ((m.get("home"), m.get("home_zh")), (m.get("away"), m.get("away_zh"))):
        e = _norm_team_name(en)
        if not e or not zh:
            continue
        if n == e or n.split(" ")[0] == e.split(" ")[0] or n in e or e in n:
            return zh
    return z


def espn_fetch_live(rt, key):
    """ESPN summary：实时技术统计（控球/射门/射正/角球/犯规/牌/传球）+ 文字直播（commentary 英文原文，不做翻译）。

    status.json / summary.json 直接读 st["comm_all"]；到达即入库，无额外延迟。
    """
    st = rt.states[key]
    ep = st["espn"]
    m = st["cfg"]
    if not ep.get("event_id"):
        return
    d = http_get_json("https://site.web.api.espn.com/apis/site/v2/sports/soccer/%s/summary?event=%s"
                      % (m["espn_league"], ep["event_id"]), timeout=15, tries=2)
    stats = {}
    for t in ((d.get("boxscore") or {}).get("teams") or []):
        ha = t.get("homeAway")
        side = "home" if ha == "home" else ("away" if ha == "away" else None)
        if side:
            stats[side] = _stat_map(t.get("statistics") or [])
    comm = [parse_commentary_item(c, i) for i, c in enumerate(d.get("commentary") or [])]
    now = time.time()
    with rt.lock:
        prev = st.get("comm_all") or []
        if len(comm) < len(prev):
            prev = []  # ESPN 重排/清空：从头再来
        new_items = comm[len(prev):]
        st["comm_all"] = (prev + new_items)[-250:]
        st["live"] = {"ts": now, "stats": stats, "n_commentary": len(comm)}
        st["live_ts"] = now
        for it in new_items:
            try:
                rt.append_jsonl(st["dir"] / "commentary.jsonl",
                                {"ts": now_iso(now), "epoch": round(now, 2), "key": key, **it})
            except Exception:
                pass


def espn_live_loop(rt):
    while not rt.stop.is_set():
        t0 = time.time()
        for key, st in rt.states.items():
            if rt.stop.is_set():
                break
            meta = st["meta"]
            if not meta:
                continue
            if time.time() < meta["kickoff_epoch"] - 300:
                continue
            if st["ft_ts"] and time.time() > st["ft_ts"] + 900:
                continue
            try:
                espn_fetch_live(rt, key)
            except Exception as e:
                rt.log("live 拉取失败: %r" % (e,), key)
        rt.stop.wait(max(5.0, LIVE_INTERVAL - (time.time() - t0)))


def apply_ws_msg(rt, key, msg):
    """解析体育 WS 足球消息：score='1-0'、elapsed、period、live、ended。"""
    st = rt.states[key]
    score = None
    sc = msg.get("score")
    if isinstance(sc, str):
        m = re.match(r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$", sc)
        if m:
            score = [int(m.group(1)), int(m.group(2))]
    elif isinstance(sc, dict):
        try:
            score = [int(sc.get("home", sc.get("homeScore"))), int(sc.get("away", sc.get("awayScore")))]
        except Exception:
            score = None
    info = {"ts": time.time(), "score": score, "elapsed": msg.get("elapsed"), "period": msg.get("period"),
            "live": msg.get("live"), "ended": msg.get("ended"), "status": msg.get("status")}
    with rt.lock:
        st["ws"] = info
        # 仅当 ESPN 状态已陈旧时才用 WS 兜底，避免两个源来回覆盖
        if score is not None and (time.time() - (st.get("espn_ts") or 0)) > 20:
            st["score"] = score
            if msg.get("ended"):
                st["espn_state"] = "post"
                st["espn_detail"] = str(msg.get("status") or "Final")
                if st["ft_ts"] is None:
                    st["ft_ts"] = time.time()
            elif msg.get("live"):
                st["espn_state"] = "in"
                st["espn_detail"] = str(msg.get("period") or msg.get("status") or "")


def ws_loop(rt):
    if websocket is None:
        rt.log("websocket-client 未安装，跳过体育 WS")
        return
    url = "wss://sports-api.polymarket.com/ws"
    while not rt.stop.is_set():
        ws = None
        try:
            ws = websocket.create_connection(url, timeout=12, sslopt={"cert_reqs": ssl.CERT_NONE})
            ws.settimeout(1.5)
            rt.log("体育 WS 已连接")
            total = 0
            while not rt.stop.is_set():
                try:
                    raw = ws.recv()
                except Exception:
                    continue
                if not raw:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "ignore")
                if raw.strip().lower() == "ping":
                    try:
                        ws.send("pong")
                    except Exception:
                        pass
                    continue
                total += 1
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                blob = json.dumps(msg, ensure_ascii=False).lower()
                matched = []
                for key, st in rt.states.items():
                    meta = st["meta"] or {}
                    cfg = st["cfg"]
                    gid = str(meta.get("gameId") or "")
                    hit = (gid and str(msg.get("gameId", "")) == gid)
                    if not hit and any(tok in blob for tok in
                                      [cfg["pm_slug"].lower(), norm_name(cfg["home"]).strip(),
                                       norm_name(cfg["away"]).strip(), "chelsea", "aston villa",
                                       "athletic", "betis"]):
                        if any(tok in blob for tok in ["eng.1", "esp.1", "soccer", "epl", "lal", cfg["pm_slug"][:3]]):
                            hit = True
                    if hit:
                        matched.append(key)
                if matched:
                    rec = {"recv_ts": now_iso(), "recv_epoch": round(time.time(), 2),
                           "keys": matched, "msg": msg}
                    path = rt.base / "ws_sports.jsonl"
                    rt.append_jsonl(path, rec)
                    for key in matched:
                        rt.states[key]["ws_msgs"] += 1
                        apply_ws_msg(rt, key, msg)
            if total:
                rt.log("体育 WS 连接断开（本轮共收 %d 条）" % total)
        except Exception as e:
            rt.log("体育 WS 异常: %r；5 秒后重连" % (e,))
        finally:
            try:
                if ws:
                    ws.close()
            except Exception:
                pass
        rt.stop.wait(5)


# ────────────────────────────── 主循环：盘口轮询 ──────────────────────────────

def poll_books_once(rt, write=True):
    """并发拉 6 个 Yes token 订单簿，逐场生成记录并落盘。"""
    tasks = []
    for key, st in rt.states.items():
        if not st["meta"]:
            continue
        for side in ("H", "D", "A"):
            tasks.append((key, side, st["meta"]["markets"][side]["yes_token"]))
    results = {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_book, tok): (key, side) for key, side, tok in tasks}
        for f, (key, side) in futs.items():
            try:
                results[(key, side)] = f.result()
            except Exception:
                results[(key, side)] = None

    now = time.time()
    # Pinnacle 实时赔率（PinnFeed 免费档，30 秒延迟，仅主线）：后台线程拉取、缓存返回，永不阻塞本循环
    pf_map = {}
    if getattr(rt, "pf", None) is not None:
        try:
            pf_map = rt.pf.snapshot(rt.states, now) or {}
        except Exception:
            pf_map = {}
    status_matches = {}
    for key, st in rt.states.items():
        m = st["cfg"]
        meta = st["meta"]
        if not meta:
            continue
        snap = rt.snapshot(key)
        outcomes = {s: results.get((key, s)) for s in ("H", "D", "A")}
        mids = [outcomes[s]["mid"] if outcomes.get(s) else None for s in ("H", "D", "A")]
        p_norm = None
        if all(x is not None for x in mids) and sum(mids) > 0:
            p_norm = [x / sum(mids) for x in mids]
        # λ：赛前用自身盘口均值反解并冻结在开赛前 20 秒
        with rt.lock:
            if p_norm and now < meta["kickoff_epoch"] - 20 and not st["lam_frozen"]:
                st["pre_norm"].append(p_norm)
                if now - st.get("last_fit", 0.0) >= 30.0 or st["lambdas"] is None:
                    n = len(st["pre_norm"])
                    avg = [sum(x[i] for x in st["pre_norm"]) / n for i in range(3)]
                    lh, la, err = fit_lambdas(avg)
                    st["lambdas"] = [round(lh, 4), round(la, 4), round(err, 6)]
                    st["last_fit"] = now
            if now >= meta["kickoff_epoch"] - 20 and not st["lam_frozen"]:
                st["lam_frozen"] = True
                rt.log("λ 冻结 lambdas=%s (基于 %d 次赛前盘口均值)" % (st["lambdas"], len(st["pre_norm"])), key)
            if st["lambdas"] is None:
                prod = meta.get("prod_ref") or {}
                g = (prod.get("goals") or {}).get("ensemble") or (prod.get("goals") or {}).get("dc")
                if g:
                    st["lambdas"] = [round(float(g.get("home", 1.4)), 4), round(float(g.get("away", 1.1)), 4), None]
            lam = st["lambdas"]
            score = list(snap["score"])
            finished = snap["state"] == "post"
            mmin = snap["minute"] if snap["state"] in ("in", "post") else 0.0
            # 红牌项：ESPN 红牌事件 → 剩余 λ 乘数（红牌方 ×α、对手 ×β），只影响滚球/终场
            red_h = red_a = 0
            lam_eff = lam
            if lam and snap["state"] in ("in", "post"):
                try:
                    with rt.lock:
                        ev_list = list(st["events"].values())
                    red_h, red_a = red_card_counts(ev_list, meta.get("home_title") or m.get("home") or "",
                                                   meta.get("away_title") or m.get("away") or "", mmin)
                    if red_h or red_a:
                        eh, ea = red_card_lambdas(lam[0], lam[1], red_h, red_a)
                        lam_eff = [eh, ea, lam[2] if len(lam) > 2 else None]
                except Exception:
                    red_h = red_a = 0
                    lam_eff = lam
            p_model = inplay_probs(lam_eff[0], lam_eff[1], score[0], score[1], mmin, finished=finished) if lam_eff else None
            phase = snap["phase"]
            # 趋势提示（仅滚球中）：未来 10 分钟进球概率 + 大小球概率
            trend_snap = None
            if trend_mod is not None and snap["state"] == "in" and mmin <= 88:
                trend_snap = trend_mod.snapshot("in", mmin, score, lam_eff)
            if trend_snap:
                tt = trend_snap.get("totals") or {}
                prev_tr = st.get("trend_prev")
                cur_tr = {"next10": trend_snap.get("next10_goal_prob") or 0.0,
                          "over15": tt.get("over15") or 0.0, "over25": tt.get("over25") or 0.0,
                          "over35": tt.get("over35") or 0.0, "exp": tt.get("exp_final_total") or 0.0,
                          "ts": now_iso(now), "minute": snap["minute"], "score": list(score)}
                if prev_tr:
                    trend_snap["delta"] = {
                        "next10_pp": round((cur_tr["next10"] - prev_tr["next10"]) * 100, 2),
                        "over15_pp": round((cur_tr["over15"] - prev_tr["over15"]) * 100, 2),
                        "over25_pp": round((cur_tr["over25"] - prev_tr["over25"]) * 100, 2),
                        "over35_pp": round((cur_tr["over35"] - prev_tr["over35"]) * 100, 2),
                        "exp": round(cur_tr["exp"] - prev_tr["exp"], 2),
                        "prev_ts": prev_tr["ts"], "prev_minute": prev_tr["minute"],
                    }
                st["trend_prev"] = cur_tr
            # 提前预警（60–70′ 大 3.5）：只做提示、不改模型概率；条件见 early_warning.py
            ew_snap = None
            if rt.ew is not None and trend_snap:
                try:
                    tt0 = trend_snap.get("totals") or {}
                    rem_lam = tt0.get("rem_lam")
                    g_now = int(score[0]) + int(score[1])
                    ev = rt.ew.evaluate(rem_lam, g_now, mmin)
                    w = None
                    if ev["triggered"]:
                        w = rt.ew.analyze_early_warning(
                            key, rem_lam, trend_snap.get("next10_goal_prob"), g_now, mmin)
                    ew_snap = dict(ev)
                    ew_snap["message"] = w["message"] if w else None
                except Exception:
                    ew_snap = None
            # Pinnacle 实时赔率（PinnFeed）：市场去水概率 vs 模型概率（pp 差），只展示不改概率
            pinn_snap = pf_map.get(key)
            if pinn_snap and p_model:
                try:
                    pmk = pinn_snap.get("moneyline") or {}
                    fp = [(pmk.get(s) or {}).get("fair_prob") for s in ("home", "draw", "away")]
                    if all(x is not None for x in fp):
                        pinn_snap = dict(pinn_snap)
                        pinn_snap["vs_model_pp"] = [round(float(p_model[i]) * 100 - fp[i] * 100, 2)
                                                     for i in range(3)]
                        pinn_snap["model_p"] = [round(float(p_model[i]) * 100, 2) for i in range(3)]
                        pinn_snap["fair_p"] = [round(x * 100, 2) for x in fp]
                except Exception:
                    pass
            # 组合参考（研究性）：赔率优先用 Pinnacle 1X2 实盘 decimal 赔率（含抽水，真实可下注口径）；
            # 拿不到时退回 Polymarket 1X2 中间价倒数（公平赔率、不含抽水）。p=本系统模型概率；
            # 覆盖项只有 主胜/平局/客胜（免费档仅主线、无大小球 2.5/3.5 两条线的实时报价）。
            combo_snap = None
            if rt.combo is not None and p_norm and p_model:
                try:
                    names = ("home", "draw", "away")
                    odds_d, odds_src = None, "polymarket_mid"
                    pmk = (pinn_snap or {}).get("moneyline") or {}
                    try:
                        if all((pmk.get(s) or {}).get("price") for s in names):
                            odds_d = {nm: float(pmk[nm]["price"]) for nm in names}
                            odds_src = "pinnacle"
                    except Exception:
                        odds_d = None
                    if not odds_d:
                        odds_d = {nm: (1.0 / mid) for nm, mid in zip(names, mids) if mid and mid > 0}
                    p_d = {nm: float(p) for nm, p in zip(names, p_model) if p is not None}
                    res = rt.combo.optimize_multi_result(odds_d, p_d)
                    res["stakes"] = {b: round(v, 2) for b, v in (res.get("stakes") or {}).items()}
                    res["odds_source"] = odds_src
                    if odds_src == "pinnacle":
                        res["note"] = ("对照口径：赔率=Pinnacle 1X2 实盘 decimal 赔率（PinnFeed 免费档，延迟 30 秒），"
                                       "p=本系统模型概率；预算 500 元仅为示例、不累计实盘；研究性对照，不构成投注建议")
                    else:
                        res["note"] = ("对照口径：赔率=Polymarket 1X2 中间价倒数（公平赔率、不含抽水），"
                                       "p=本系统模型概率；预算 500 元仅为示例、不累计实盘；研究性对照，不构成投注建议")
                    combo_snap = res
                except Exception:
                    combo_snap = None
            # 开球前按 0-0 全场 λ（与市场同点对比）
            st["n_polls"] += 1
            record = {
                "ts": now_iso(now), "epoch": round(now, 2), "key": key, "league": m["league"],
                "phase": phase, "state": snap["state"], "minute": snap["minute"],
                "wall_min": round((now - meta["kickoff_epoch"]) / 60.0, 2),
                "score": score, "period": snap["period"],
                "outcomes": outcomes,
                "p_mid": [round(x, 5) if x is not None else None for x in mids],
                "p_norm": [round(x, 5) for x in p_norm] if p_norm else None,
                "model": {"p": [round(x, 5) for x in p_model] if p_model else None,
                          "lam": lam, "lam_eff": lam_eff, "red": {"home": red_h, "away": red_a},
                          "method": "poisson_score_time@94min+red_card_mult"},
                "trend": trend_snap,
                "early_warning": ew_snap,
                "odds_combo": combo_snap,
                "pinnacle": pinn_snap,
            }
            st["last_record"] = record
        if write:
            rt.append_jsonl(st["dir"] / "books.jsonl", record)
        status_matches[key] = {
            "key": key, "league": m["league"], "league_zh": m["league_zh"],
            "home": m["home"], "away": m["away"], "home_zh": m["home_zh"], "away_zh": m["away_zh"],
            "kickoff_cst": datetime.fromtimestamp(meta["kickoff_epoch"], CST).strftime("%m-%d %H:%M"),
            "kickoff_epoch": meta["kickoff_epoch"], "phase": phase, "state": snap["state"],
            "minute": snap["minute"], "score": score, "detail": snap["detail"],
            "market": {"p": record["p_norm"], "outcomes": outcomes},
            "model": record["model"],
            "red": {"home": red_h, "away": red_a},
            "trend": trend_snap,
            "early_warning": ew_snap,
            "odds_combo": combo_snap,
            "pinnacle": pinn_snap,
            "stats": (st.get("live") or {}).get("stats"),
            "commentary": (st.get("comm_all") or [])[-12:],
            "live_updated_at": now_iso(st["live_ts"]) if st.get("live_ts") else None,
            "updated_at": record["ts"], "n_polls": st["n_polls"],
            "ws_msgs": st["ws_msgs"], "errors": st["errors"],
            "events": sorted(st["events"].values(), key=lambda e: (e["ts"] is None, e["ts"] or 0)),
        }
    status = {"updated_at": now_iso(now), "epoch": round(now, 2), "tag": rt.tag,
              "source": "实时更新", "matches": status_matches,
              "note": "只读实时分析；市场概率为三向归一化，模型为泊松时间-比分结构模型；不构成投注建议。"}
    if write:
        atomic_write_json(rt.base / "status.json", status)
    return status


def books_loop(rt):
    while not rt.stop.is_set():
        t0 = time.time()
        try:
            poll_books_once(rt, write=True)
        except Exception as e:
            rt.log("盘口轮询异常: %r\n%s" % (e, traceback.format_exc()[-400:]))
        # 到点退出判定：两场都结束且缓冲 12 分钟，或硬超时
        hard_stop = max(st["meta"]["kickoff_epoch"] for st in rt.states.values() if st["meta"]) + 150 * 60
        if time.time() > hard_stop:
            rt.log("到达硬超时，退出主循环")
            rt.stop.set()
            break
        if all(st["ft_ts"] and time.time() > st["ft_ts"] + 720 for st in rt.states.values()):
            rt.log("两场均已结束并缓冲 12 分钟，退出主循环")
            rt.stop.set()
            break
        rt.stop.wait(max(1.0, BOOK_INTERVAL - (time.time() - t0)))


# ────────────────────────────── 赛后：成交回补 / 汇总 / 报告 ──────────────────────────────

def fetch_match_trades(meta, since_epoch, per_cond_max_pages=12):
    """Data API v2 逐笔成交：三向 condition 分别翻页，统一成 Yes 口径价格。"""
    rows = []
    for side, mk in meta["markets"].items():
        cond = mk["condition_id"]
        yes_tok, no_tok = str(mk["yes_token"]), str(mk["no_token"])
        cursor = None
        for page in range(per_cond_max_pages):
            url = "https://data-api.polymarket.com/v2/trades?condition=%s&limit=1000" % cond
            if cursor:
                url += "&cursor=" + urllib.parse.quote(cursor)
            try:
                d = http_get_json(url, timeout=20, tries=3)
            except Exception:
                break
            if not isinstance(d, dict):
                break
            data = d.get("data") or []
            if not data:
                break
            oldest = None
            for tr in data:
                ts = tr.get("timestamp")
                if ts is None:
                    continue
                ts = float(ts)
                oldest = ts if oldest is None else min(oldest, ts)
                if ts < since_epoch:
                    continue
                tok = str(tr.get("token_id"))
                price = float(tr.get("price") or 0)
                if tok == yes_tok:
                    py = price
                elif tok == no_tok:
                    py = 1.0 - price
                else:
                    continue
                rows.append({"ts": round(ts, 2), "o": side, "p": round(py, 5),
                             "sz": round(float(tr.get("size") or 0), 2),
                             "side": tr.get("side")})
            pg = d.get("pagination") or {}
            cursor = pg.get("next_cursor")
            if not pg.get("has_more") or not cursor:
                break
            if oldest is not None and oldest < since_epoch:
                break
            time.sleep(0.03)
    rows.sort(key=lambda x: (x["ts"], x["o"]))
    # 去重（同一条件不同页无重叠；这里按 ts+o+p+sz 去重防重试重复）
    seen = set()
    out = []
    for r in rows:
        k = (r["ts"], r["o"], r["p"], r["sz"])
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def trade_price_at(trades, t, fill):
    """t 时刻之前各结果最后成交价（Yes 口径），缺失用 fill；归一化。"""
    last = {}
    for r in trades:
        if r["ts"] <= t:
            last[r["o"]] = r["p"]
        else:
            break
    if not last:
        return list(fill) if fill else None
    vals = []
    for o in ("H", "D", "A"):
        v = last.get(o, fill[("H", "D", "A").index(o)] if fill else None)
        if v is None:
            return None
        vals.append(v)
    s = sum(vals)
    return [v / s for v in vals] if s > 0 else None


def enrich_events_with_reactions(events, trades, pre_p):
    out = []
    for ev in events:
        e = dict(ev)
        ts = e.get("ts")
        if ts and trades:
            p_pre = trade_price_at(trades, ts - 0.001, pre_p)
            after = [r for r in trades if r["ts"] > ts]
            latency = round(after[0]["ts"] - ts, 2) if after else None
            p15 = trade_price_at(trades, ts + 15, p_pre)
            p60 = trade_price_at(trades, ts + 60, p_pre)
            p300 = trade_price_at(trades, ts + 300, p_pre)
            e["reaction"] = {
                "p_before": [round(x * 100, 2) for x in p_pre] if p_pre else None,
                "p_after_15s": [round(x * 100, 2) for x in p15] if p15 else None,
                "p_after_60s": [round(x * 100, 2) for x in p60] if p60 else None,
                "p_after_300s": [round(x * 100, 2) for x in p300] if p300 else None,
                "first_trade_latency_s": latency,
                "first_trade_outcome": after[0]["o"] if after else None,
                "n_trades_60s": sum(1 for r in after if r["ts"] <= ts + 60),
            }
        out.append(e)
    return out


def save_curve_csv(records, path):
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ts_cst", "epoch", "wall_min", "phase", "espn_minute", "score_h", "score_a",
                    "p_h_mkt", "p_d_mkt", "p_a_mkt", "p_h_model", "p_d_model", "p_a_model",
                    "bid_h", "ask_h", "mid_h"])
        for r in records:
            p = r.get("p_norm") or [None, None, None]
            pm = (r.get("model") or {}).get("p") or [None, None, None]
            oh = (r.get("outcomes") or {}).get("H") or {}
            w.writerow([r.get("ts"), r.get("epoch"), r.get("wall_min"), r.get("phase"), r.get("minute"),
                        r["score"][0], r["score"][1],
                        _fmt(p[0]), _fmt(p[1]), _fmt(p[2]), _fmt(pm[0]), _fmt(pm[1]), _fmt(pm[2]),
                        oh.get("bid"), oh.get("ask"), oh.get("mid")])


def _fmt(x, d=5):
    return "" if x is None else round(float(x), d)


def build_summary(rt, key):
    st = rt.states[key]
    m, meta = st["cfg"], st["meta"]
    recs = []
    bp = st["dir"] / "books.jsonl"
    if bp.exists():
        for line in bp.read_text(encoding="utf-8").splitlines():
            try:
                recs.append(json.loads(line))
            except Exception:
                pass
    ko = meta["kickoff_epoch"]
    pre_recs = [r for r in recs if r["epoch"] < ko and r.get("p_norm")]
    if not pre_recs:
        pre_recs = [r for r in recs if r.get("p_norm")][:1]
    pre = pre_recs[-1] if pre_recs else {}
    last = next((r for r in reversed(recs) if r.get("p_norm")), {})
    trades = []
    tp = st["dir"] / "trades.jsonl"
    if tp.exists():
        for line in tp.read_text(encoding="utf-8").splitlines():
            try:
                trades.append(json.loads(line))
            except Exception:
                pass
    events = sorted(st["events"].values(), key=lambda e: (e["ts"] is None, e["ts"] or 0, e["clock"] or 0))
    pre_p = pre.get("p_norm") or (last.get("p_norm") or [1 / 3] * 3)
    events = enrich_events_with_reactions(events, trades, pre_p)
    score = list(st["score"])
    result = "H" if score[0] > score[1] else ("A" if score[0] < score[1] else "D")
    lam = st["lambdas"] or [None, None, None]
    return {
        "match": {
            "key": key, "league": m["league"], "league_zh": m["league_zh"],
            "home": m["home"], "away": m["away"], "home_zh": m["home_zh"], "away_zh": m["away_zh"],
            "pm_slug": meta["pm_slug"], "gamma_id": meta.get("gamma_id"), "gameId": meta.get("gameId"),
            "kickoff_utc": meta["kickoff_iso"],
            "kickoff_cst": datetime.fromtimestamp(ko, CST).strftime("%Y-%m-%d %H:%M"),
            "espn_event_id": (st["espn"] or {}).get("event_id"),
        },
        "final": {
            "score": score, "result": result, "state": st["espn_state"], "detail": st["espn_detail"],
            "ft_cst": datetime.fromtimestamp(st["ft_ts"], CST).strftime("%Y-%m-%d %H:%M:%S") if st["ft_ts"] else None,
            "completed": st["espn_state"] == "post",
        },
        "pre_match": {
            "p_market": pre.get("p_norm"), "p_model": (pre.get("model") or {}).get("p"),
            "lam": lam, "at_cst": pre.get("ts"),
            "p_prod_ref": _pct3(((meta.get("prod_ref") or {}).get("models") or {}).get("ensemble")),
            "prod_ref": meta.get("prod_ref"),
        },
        "final_snapshot": {"p_market": last.get("p_norm"), "p_model": (last.get("model") or {}).get("p"),
                           "at_cst": last.get("ts"), "score": last.get("score")},
        "stats": {
            "n_polls": len(recs), "first_poll_cst": recs[0]["ts"] if recs else None,
            "last_poll_cst": recs[-1]["ts"] if recs else None,
            "n_trades_inplay_plus_10m": len(trades),
            "ws_msgs": st["ws_msgs"], "errors": st["errors"],
            "pre_polls": len(st["pre_norm"]),
        },
        "events": events,
        "curve": [[round((r["epoch"] - ko) / 60.0, 3), r.get("p_norm"), (r.get("model") or {}).get("p")]
                  for r in recs if r.get("p_norm")],
        "trend_curve": [[round((r["epoch"] - ko) / 60.0, 3), (r.get("trend") or {}).get("next10_goal_prob"),
                         ((r.get("trend") or {}).get("totals") or {}).get("over25"),
                         ((r.get("trend") or {}).get("totals") or {}).get("exp_final_total"),
                         ((r.get("trend") or {}).get("totals") or {}).get("over15"),
                         ((r.get("trend") or {}).get("totals") or {}).get("over35")]
                        for r in recs if r.get("trend")],
        "trend_last": next((r["trend"] for r in reversed(recs) if r.get("trend")), None),
        "trend_rep": (lambda pts: min(pts, key=lambda x: abs((x.get("minute") or 0.0) - 78.0)) if pts else None)(
            [{"at_cst": r.get("ts"), "minute": r.get("minute") or 0.0, "score": r.get("score"), "snap": r["trend"]}
             for r in recs if r.get("trend")]),
        "score_curve": [[round((r["epoch"] - ko) / 60.0, 3), r["score"][0], r["score"][1]]
                        for r in recs],
        "trades_note": "逐笔成交来自 Data API v2（赛后回补，含开赛前 10 分钟起）；Yes/No 两个 token 统一折算为 Yes 概率。",
        "live_stats": ((st.get("live") or {}).get("stats")),
        "commentary": (st.get("comm_all") or [])[-150:],
    }


def write_report(rt, summaries):
    """把两场汇总写成单个可双击打开的 HTML（内嵌 canvas 曲线）。"""
    def esc(s):
        return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    cards = []
    for key, sm in summaries.items():
        m = sm["match"]
        f = sm["final"]
        pre = sm["pre_match"]
        pre_p = pre.get("p_market") or [None, None, None]
        pre_m = pre.get("p_model") or [None, None, None]
        rows = []
        for ev in sm["events"]:
            r = ev.get("reaction") or {}
            tag = "进球" if ev.get("goal") else ("红牌" if ev.get("red") else ("点球未进" if ev.get("pen_miss") else "事件"))
            cls = "goal" if ev.get("goal") else ("red" if ev.get("red") else "other")
            lat = r.get("first_trade_latency_s")
            lat_s = ("%.1f s" % lat) if lat is not None else "—"
            def pct(x):
                return ("%.1f" % (x * 100)) if x is not None else "—"
            pb = r.get("p_before") or [None] * 3
            p60 = r.get("p_after_60s") or [None] * 3
            rows.append(
                "<tr><td>%s %s</td><td><span class='tag %s'>%s</span> %s</td><td>%s:%s</td>"
                "<td>%s</td><td>%s</td><td>%s → %s</td><td>%s</td><td>%s</td></tr>" % (
                    esc(ev.get("minute")), esc(ev.get("period")), cls, tag, esc(ev.get("type")),
                    esc(ev.get("home")), esc(ev.get("away")),
                    esc((ev.get("text") or "")[:58]),
                    ("%.2f%% → %.2f%%" % (pb[0], p60[0])) if pb[0] is not None and p60[0] is not None else "—",
                    ("%.2f%% → %.2f%%" % (pb[1], p60[1])) if pb[1] is not None and p60[1] is not None else "—",
                    ("%.2f%% → %.2f%%" % (pb[2], p60[2])) if pb[2] is not None and p60[2] is not None else "—",
                    lat_s, esc(r.get("first_trade_outcome") or "—")))
        if not rows:
            rows.append("<tr><td colspan='8' class='muted'>尚未抓到进球/红牌事件（可能比赛未开始，或 ESPN 暂不可用）</td></tr>")
        trn = sm.get("trend_last") or {}
        tt = trn.get("totals") or {}
        if trn and trn.get("next10_goal_prob") is not None:
            trend_html = ("<div class='trendline'><b>趋势提示</b>（最后一个滚球快照）：未来 10 分钟再进 1 球 <b>%.0f%%</b>"
                          " · 大 1.5 球 %.0f%% · 大 2.5 球 %.0f%% · 大 3.5 球 %.0f%% · 预期终场总进球 %.2f</div>" % (
                              trn["next10_goal_prob"] * 100, (tt.get("over15") or 0) * 100,
                              (tt.get("over25") or 0) * 100, (tt.get("over35") or 0) * 100,
                              (tt.get("exp_final_total") or 0)))
        else:
            trend_html = ("<div class='trendline muted'><b>趋势提示</b>：暂无滚球快照（开赛后每 10 秒更新："
                          "未来 10 分钟进球概率 / 大 1.5·2.5·3.5 球概率 / 预期终场总进球）</div>")
        cards.append("""
<section class="card" id="m_%(key)s">
  <div class="head">
    <div><h2>%(home_zh)s vs %(away_zh)s <span class="lg">%(league_zh)s</span></h2>
    <div class="sub">%(kickoff)s CST · %(pm_slug)s</div></div>
    <div class="score">%(sh)s : %(sa)s <span class="phase">%(phase)s</span></div>
  </div>
  <div class="grid3">
    <div class="box"><div class="k">赛前市场概率（H / D / A）</div><div class="v">%(pre_h)s / %(pre_d)s / %(pre_a)s</div></div>
    <div class="box"><div class="k">结构模型 · 泊松 λ主/λ客</div><div class="v">%(lam0)s / %(lam1)s</div></div>
    <div class="box"><div class="k">样本 · 轮询 / 成交 / WS</div><div class="v">%(npolls)s / %(ntrades)s / %(ws)s</div></div>
  </div>
  %(trend_html)s
  <div class="chartwrap"><canvas id="cv_%(key)s" height="330"></canvas></div>
  <div class="legend"><span class="l h">主胜</span><span class="l d">平局</span><span class="l a">客胜</span>
     <span class="l solid">市场（实线）</span><span class="l dashed">结构模型（虚线）</span>
     <span class="l goalmark">进球</span><span class="l redmark">红牌</span></div>
  <table class="ev"><thead><tr><th>分钟</th><th>类型</th><th>比分</th><th>事件</th>
     <th>H 赛前→+60s</th><th>D 赛前→+60s</th><th>A 赛前→+60s</th><th>首笔成交延迟</th><th>首笔方向</th></tr></thead>
     <tbody>%(rows)s</tbody></table>
  <div class="muted small">注：首笔成交延迟 = 事件 wallclock（ESPN）到该场任一结果下一笔成交的时间差；ESPN wallclock 与交易所时间可能存在数秒偏差，仅作量级参考。</div>
</section>""" % {
            "key": key, "home_zh": esc(m["home_zh"]), "away_zh": esc(m["away_zh"]), "league_zh": esc(m["league_zh"]),
            "kickoff": esc(m["kickoff_cst"]), "pm_slug": esc(m["pm_slug"]),
            "sh": f["score"][0], "sa": f["score"][1],
            "phase": "已完赛" if f["completed"] else ("进行中 " + esc(f["detail"]) if sm["final"]["state"] == "in" else "未开赛"),
            "pre_h": "%.1f%%" % (pre_p[0] * 100) if pre_p[0] is not None else "—",
            "pre_d": "%.1f%%" % (pre_p[1] * 100) if pre_p[1] is not None else "—",
            "pre_a": "%.1f%%" % (pre_p[2] * 100) if pre_p[2] is not None else "—",
            "lam0": ("%.2f" % pre["lam"][0]) if pre.get("lam") and pre["lam"][0] is not None else "—",
            "lam1": ("%.2f" % pre["lam"][1]) if pre.get("lam") and pre["lam"][1] is not None else "—",
            "npolls": sm["stats"]["n_polls"], "ntrades": sm["stats"]["n_trades_inplay_plus_10m"],
            "ws": sm["stats"]["ws_msgs"], "rows": "".join(rows), "trend_html": trend_html,
        })

    data = {k: {"curve": sm["curve"], "events": [
        {"m": round((e["ts"] - parse_iso(sm["match"]["kickoff_utc"]).timestamp()) / 60.0, 2)
         if e.get("ts") else None, "goal": e.get("goal"), "red": e.get("red"),
         "label": (str(e.get("minute") or "") + " " + str(e.get("type") or ""))}
        for e in sm["events"]], "home": sm["match"]["home_zh"], "away": sm["match"]["away_zh"]}
        for k, sm in summaries.items()}

    html = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>滚球实时监控报告 · %(tag)s</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#172033;--muted:#667085;--line:#e4e7ec;--h:#2563eb;--d:#d97706;--a:#059669;--goal:#dc2626;--red:#b91c1c}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;line-height:1.55}
.wrap{max-width:1160px;margin:0 auto;padding:24px 18px 48px}
h1{font-size:22px;margin:0 0 4px}.lead{color:var(--muted);font-size:13px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin:14px 0;box-shadow:0 1px 2px rgba(16,24,40,.04)}
.head{display:flex;justify-content:space-between;gap:14px;align-items:flex-start;margin-bottom:12px}
h2{margin:0;font-size:18px}.lg{font-size:12px;font-weight:500;color:var(--muted);margin-left:6px}
.sub{font-size:12px;color:var(--muted);margin-top:2px}
.score{font-size:26px;font-weight:700;white-space:nowrap}.phase{display:block;font-size:11px;font-weight:500;color:var(--muted);text-align:right}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:12px}
.box{background:#f9fafb;border:1px solid var(--line);border-radius:10px;padding:8px 10px}
.box .k{font-size:11px;color:var(--muted)}.box .v{font-size:14px;font-weight:600;margin-top:2px}
.trendline{font-size:13px;background:#f0f7ff;border:1px solid #cfe3ff;border-radius:10px;padding:8px 12px;margin-bottom:12px;color:#1e3a8a}
.trendline.muted{background:#f9fafb;border-color:var(--line);color:var(--muted)}
.chartwrap{border:1px solid var(--line);border-radius:10px;padding:8px 6px 2px;background:#fff}
canvas{width:100%%;display:block}
.legend{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;color:var(--muted);margin:8px 2px 12px}
.l::before{content:"";display:inline-block;width:16px;height:0;border-top:3px solid currentColor;vertical-align:middle;margin-right:5px}
.l.h{color:var(--h)}.l.d{color:var(--d)}.l.a{color:var(--a)}
.l.solid::before{border-top-style:solid}.l.dashed::before{border-top-style:dashed}
.l.goalmark{color:var(--goal)}.l.redmark{color:var(--red)}.l.goalmark::before,.l.redmark::before{width:8px;height:8px;border:0;background:currentColor;border-radius:2px}
table{width:100%%;border-collapse:collapse;font-size:12.5px}
th,td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:600;background:#fafbfc}
.tag{display:inline-block;padding:1px 6px;border-radius:999px;font-size:11px;color:#fff;background:#64748b;margin-right:4px}
.tag.goal{background:#dc2626}.tag.red{background:#7f1d1d}.tag.other{background:#475569}
.muted{color:var(--muted)}.small{font-size:11.5px;margin-top:8px}
footer{color:var(--muted);font-size:12px;margin-top:20px;line-height:1.7}
@media(max-width:760px){.grid3{grid-template-columns:1fr}.head{flex-direction:column}.score{text-align:left}.phase{text-align:left}}
</style></head><body><div class="wrap">
<h1>滚球实时监控 · %(tag)s</h1>
<div class="lead">只读原型：Polymarket 实时盘口（10 秒轮询）+ ESPN core 赛场状态 + 逐笔成交回补；结构模型为「赛前盘口反解泊松 λ + 比分/剩余时间」。不构成投注建议。</div>
%(cards)s
<footer>数据口径：市场概率 = 三项 Yes 中间价归一化；模型概率 = 独立泊松（整场 94 分钟有效时间）在已进球/客/主与剩余时间下的胜平负；赛前 λ 由开赛前本场 Polymarket 盘口均值反解。事件来自 ESPN core API plays（wallclock UTC）。报告由 inplay/monitor.py 自动生成，同一目录下 summary.json / books.jsonl / trades.jsonl 为原始产物。</footer>
</div>
<script>
const DATA = %(data_js)s;
const COLORS = {H:"#2563eb", D:"#d97706", A:"#059669"};
function bindChart(id, d){
  const cv = document.getElementById(id); if(!cv || !d) return;
  const ctx = cv.getContext("2d");
  function draw(){
    const dpr = window.devicePixelRatio || 1;
    const cssW = cv.clientWidth || 1000, cssH = 330;
    cv.width = cssW * dpr; cv.height = cssH * dpr; cv.style.height = cssH + "px";
    ctx.setTransform(dpr,0,0,dpr,0,0);
    const pad = {l:42, r:14, t:14, b:28};
    const W = cssW - pad.l - pad.r, H = cssH - pad.t - pad.b;
    ctx.clearRect(0,0,cssW,cssH);
    let xmin = -35, xmax = 102;
    for(const p of d.curve){ if(p[0] < xmin) xmin = p[0]; if(p[0] > xmax) xmax = p[0]; }
    xmax = Math.max(xmax, 95) + 2;
    const X = m => pad.l + (m - xmin) / (xmax - xmin) * W;
    const Y = v => pad.t + (1 - v) * H;
    ctx.font = "11px -apple-system, 'Segoe UI', 'Microsoft YaHei', sans-serif";
    // grid
    ctx.strokeStyle = "#e5e7eb"; ctx.fillStyle = "#667085"; ctx.lineWidth = 1;
    for(let p = 0; p <= 100; p += 20){
      const y = Y(p/100); ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l+W, y); ctx.stroke();
      ctx.fillText(p + "%%", 8, y + 4);
    }
    for(let m = Math.ceil(xmin/10)*10; m <= xmax; m += 10){
      const x = X(m); ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, pad.t+H); ctx.strokeStyle = "#f0f2f5"; ctx.stroke();
      ctx.fillStyle = "#667085"; ctx.fillText((m>=0? m + "'" : m + "'"), x - 8, cssH - 9);
    }
    // midnight/kickoff line
    ctx.strokeStyle = "#94a3b8"; ctx.setLineDash([1,4]); ctx.beginPath(); ctx.moveTo(X(0), pad.t); ctx.lineTo(X(0), pad.t+H); ctx.stroke(); ctx.setLineDash([]);
    // event markers
    if(d.events){
      for(const ev of d.events){
        if(ev.m == null) continue; const x = X(ev.m);
        ctx.strokeStyle = ev.red ? "#7f1d1d" : (ev.goal ? "#dc2626" : "#64748b");
        ctx.globalAlpha = 0.55; ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, pad.t+H); ctx.stroke(); ctx.globalAlpha = 1;
        if(ev.goal || ev.red){ ctx.fillStyle = ev.red ? "#7f1d1d" : "#dc2626"; ctx.fillRect(x-2, pad.t-8, 4, 8); }
      }
    }
    // lines
    const sides = ["H","D","A"];
    // market solid
    sides.forEach((s, i) => {
      ctx.strokeStyle = COLORS[s]; ctx.lineWidth = 2; ctx.setLineDash([]); ctx.beginPath(); let started = false;
      for(const p of d.curve){ const v = p[1] && p[1][i]; if(v == null) continue; const x = X(p[0]), y = Y(v); if(!started){ctx.moveTo(x,y); started=true;} else ctx.lineTo(x,y); }
      ctx.stroke();
    });
    // model dashed, lighter
    sides.forEach((s, i) => {
      ctx.strokeStyle = COLORS[s]; ctx.globalAlpha = 0.55; ctx.lineWidth = 1.6; ctx.setLineDash([5,4]); ctx.beginPath(); let started = false;
      for(const p of d.curve){ const v = p[2] && p[2][i]; if(v == null) continue; const x = X(p[0]), y = Y(v); if(!started){ctx.moveTo(x,y); started=true;} else ctx.lineTo(x,y); }
      ctx.stroke(); ctx.globalAlpha = 1; ctx.setLineDash([]);
    });
    // goal labels
    if(d.events){
      let lastX = -999;
      for(const ev of d.events){
        if(ev.m == null || !(ev.goal || ev.red)) continue; const x = X(ev.m);
        if(x - lastX < 58) continue; lastX = x;
        ctx.fillStyle = ev.red ? "#7f1d1d" : "#b91c1c"; ctx.font = "10px sans-serif";
        const txt = (ev.label || "").slice(0, 11);
        const w = ctx.measureText(txt).width; const lx = Math.min(Math.max(x, pad.l + w/2), pad.l + W - w/2);
        ctx.fillText(txt, lx - w/2, pad.t + 10);
      }
    }
  }
  draw(); window.addEventListener("resize", draw);
}
document.addEventListener("DOMContentLoaded", () => { for(const k in DATA) bindChart("cv_" + k, DATA[k]); });
</script></body></html>""" % {
        "tag": esc(rt.tag), "cards": "".join(cards),
        "data_js": json.dumps(data, ensure_ascii=False).replace("</", "<\\/"),
    }
    out = rt.base / "report.html"
    out.write_text(html, encoding="utf-8")
    return out


def finalize(rt):
    rt.log("开始赛后汇总 …")
    summaries = {}
    for key, st in rt.states.items():
        if not st["meta"]:
            continue
        try:
            ko = st["meta"]["kickoff_epoch"]
            # 1) 回补逐笔成交（开赛前 10 分钟起）
            try:
                if not st["espn"].get("event_id"):
                    try:
                        resolve_espn(rt, key)
                    except Exception as e:
                        rt.log("finalize 时 ESPN 解析失败: %r" % (e,), key)
                if st["espn"].get("event_id"):
                    try:
                        espn_fetch_plays(rt, key)
                    except Exception as e:
                        rt.log("finalize plays 拉取失败: %r" % (e,), key)
                trades = fetch_match_trades(st["meta"], ko - 600)
                with open(st["dir"] / "trades.jsonl", "w", encoding="utf-8") as fh:
                    for r in trades:
                        fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                rt.log("逐笔成交回补 %d 笔（开赛前10分钟起）" % len(trades), key)
            except Exception as e:
                rt.log("逐笔成交回补失败: %r" % (e,), key)
            sm = build_summary(rt, key)
            # 2) 记录一个最终状态到 books（不改已有）；CSV / summary
            recs = []
            bp = st["dir"] / "books.jsonl"
            if bp.exists():
                for line in bp.read_text(encoding="utf-8").splitlines():
                    try:
                        recs.append(json.loads(line))
                    except Exception:
                        pass
            save_curve_csv(recs, st["dir"] / "curve.csv")
            atomic_write_json(st["dir"] / "summary.json", sm)
            summaries[key] = sm
            rt.log("汇总完成: %s %s-%s %s events=%d polls=%d" % (
                key, sm["final"]["score"][0], sm["final"]["score"][1], sm["final"]["state"],
                len(sm["events"]), sm["stats"]["n_polls"]), key)
        except Exception as e:
            rt.log("汇总失败: %r\n%s" % (e, traceback.format_exc()[-600:]), key)
    if summaries:
        try:
            allp = rt.base / "summary_all.json"
            atomic_write_json(allp, {k: {kk: vv for kk, vv in v.items() if kk not in ("curve", "score_curve")}
                                     for k, v in summaries.items()})
            out = write_report(rt, summaries)
            rt.log("报告已生成: %s" % out)
        except Exception as e:
            rt.log("报告生成失败: %r\n%s" % (e, traceback.format_exc()[-600:]))
    # 最后刷新 status 标明 finalized
    try:
        sp = rt.base / "status.json"
        if sp.exists():
            stt = json.loads(sp.read_text(encoding="utf-8"))
            stt["finalized"] = True
            stt["finalized_at"] = now_iso()
            atomic_write_json(sp, stt)
    except Exception:
        pass
    rt.log("全部结束")


# ────────────────────────────── 入口 ──────────────────────────────

def setup(rt):
    for key, st in rt.states.items():
        m = st["cfg"]
        meta = fetch_event_meta(m, log=lambda s: rt.log(s, key))
        meta["prod_ref"] = prod_reference(m)
        st["meta"] = meta
        atomic_write_json(st["dir"] / "meta.json", meta)
        rt.log("事件元数据: %s kickoff=%s markets=%s gameId=%s prod_ref=%s" % (
            meta["title"], datetime.fromtimestamp(meta["kickoff_epoch"], CST).strftime("%m-%d %H:%M") + " CST",
            {k: v["slug"] for k, v in meta["markets"].items()}, meta.get("gameId"),
            bool(meta.get("prod_ref"))), key)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default=datetime.now(CST).strftime("%Y%m%d"))
    ap.add_argument("--once", action="store_true", help="自检一次：元数据 + ESPN 匹配 + 一次盘口轮询后退出")
    ap.add_argument("--no-ws", action="store_true")
    ap.add_argument("--auto", action="store_true", help="自动发现未来 --hours 小时内的五大联赛主盘（而不是用内置 MATCHES）")
    ap.add_argument("--hours", type=float, default=12.0, help="--auto 的发现窗口（小时）")
    ap.add_argument("--max-matches", type=int, default=6, help="--auto 最多监控几场（按开球时间排序）")
    ap.add_argument("--leagues", default="", help="--auto 限定联赛，逗号分隔：E0,SP1,I1,D1,F1（默认只扫五大）；扩展联赛需显式指定：GRE1,POR1")
    args = ap.parse_args()
    matches = MATCHES
    if args.auto:
        lgs = [x.strip() for x in args.leagues.split(",") if x.strip()] or None
        matches = discover_matches(hours=args.hours, leagues=lgs, max_matches=args.max_matches)
        if not matches:
            print("自动发现：未来 %.0f 小时没有可监控的主盘（联赛=%s）" % (args.hours, args.leagues or "五大联赛"))
            return 1
        for m in matches:
            print("自动发现场次: %s [%s] 开球 %s CST" % (
                m["key"], m["league_zh"],
                datetime.fromtimestamp(m["kickoff_epoch"], CST).strftime("%Y-%m-%d %H:%M")))
    rt = Runtime(args.tag, once=args.once, matches=matches)
    rt.log("启动 inplay monitor tag=%s once=%s pid=%d" % (rt.tag, args.once, os.getpid()))
    try:
        setup(rt)
    except Exception as e:
        rt.log("setup 失败: %r\n%s" % (e, traceback.format_exc()[-500:]))
        if args.once:
            raise
        # 没有元数据就没什么可监控的
        return 1
    if args.once:
        for key in rt.states:
            try:
                resolve_espn(rt, key)
                espn_fetch_state(rt, key)
            except Exception as e:
                rt.log("自检 ESPN 失败: %r" % (e,), key)
        stt = poll_books_once(rt, write=True)
        for key, v in stt["matches"].items():
            rt.log("自检结果 market=%s model=%s score=%s phase=%s minute=%s" % (
                v["market"]["p"], (v["model"]["p"]), v["score"], v["phase"], v["minute"]), key)
        rt.log("自检完成（不进入等待循环）")
        return 0

    threads = []
    for fn, name in [(espn_poll_loop, "espn"), (espn_live_loop, "live"),
                     (espn_plays_loop, "plays"), (books_loop, "books")]:
        t = threading.Thread(target=fn, args=(rt,), name=name, daemon=True)
        t.start()
        threads.append(t)
    if not args.no_ws:
        t = threading.Thread(target=ws_loop, args=(rt,), name="ws", daemon=True)
        t.start()
        threads.append(t)
    # 主线程等 stop（books_loop 会在结束时 set）
    while not rt.stop.is_set():
        time.sleep(2)
    # 给 plays / ESPN 收尾 3 秒
    time.sleep(3)
    try:
        finalize(rt)
    except Exception as e:
        rt.log("finalize 顶层异常: %r\n%s" % (e, traceback.format_exc()[-800:]))
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
