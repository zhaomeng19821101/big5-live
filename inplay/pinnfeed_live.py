# -*- coding: utf-8 -*-
"""inplay/pinnfeed_live.py — Pinnacle 实时赔率（PinnFeed 免费档），滚球页市场对照用（2026-12-30）

用途
----
- 给滚球页每场挂上 **Pinnacle 主线赔率**：1X2、大小球主线、让球主线（含去水 fair / fairProb），
  并在 monitor 里与模型概率做差（`vs_model_pp`）。
- 给 `odds_combo` 提供 **真实盘口赔率**（此前只有 Polymarket 1X2 中间价倒数这个"公平赔率"）。

口径与限制（实测 2026-12-30）
----------------------------
- 免费档：REST、**延迟 30 秒**、2 个运动、仅主线、1000 请求/日。`main=false` 也拿不到
  alt lines（如 2.5 与 3.5 同时），所以大小球只按该场主线展示，做不了"可博大 3.5"的真实赔率。
- 只展示/只给组合参考当赔率输入，**不改模型概率**（与 trend.py / early_warning.py 同一纪律）。
- 请求在**后台线程**发起（每次 6~7 秒 TLS 握手），不阻塞 monitor 的轮询主循环；
  节流 45 秒一次，只在"有场次进行中或开赛前 45 分钟内"才拉；额度剩余 ≤20 时停拉。
- 队伍名匹配：`_norm`（去重音/小写/去 FC 等前后缀）+ `_ALIAS` 归一到同一写法；
  ESPN 名（"Coventry City FC"）与 PinnFeed 名（"Coventry City"）归一后相同。
- key 读取顺序：环境变量 `PINNFEED_KEY` → `inplay/data/secrets/pinnfeed_key.txt`
  → `big5-predictor/data/secrets/pinnfeed_key.txt`。
"""
from __future__ import annotations

import json
import os
import re
import ssl
import threading
import time
import unicodedata
import urllib.parse
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.path.join(_HERE, "data")
_SECRETS = [os.path.join(_DATA, "secrets", "pinnfeed_key.txt"),
            os.path.join(os.path.dirname(_HERE), "2026-09-15-10-49-02", "big5-predictor",
                         "data", "secrets", "pinnfeed_key.txt")]

LEAGUE_IDS = {"E0": 1980, "SP1": 2196, "I1": 2436, "D1": 1842, "F1": 2036}
_API = "https://pinnfeed.io/v1/odds"
_TIMEOUT = 25
_MIN_REMAINING = 20

_CTX = None


def _ctx():
    global _CTX
    if _CTX is None:
        _CTX = ssl.create_default_context()
        try:
            _CTX.check_hostname = False
            _CTX.verify_mode = ssl.CERT_NONE
        except Exception:
            pass
    return _CTX


def get_key() -> str:
    k = (os.environ.get("PINNFEED_KEY") or "").strip()
    if k:
        return k
    for p in _SECRETS:
        try:
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    v = f.read().strip()
                if v:
                    return v
        except Exception:
            pass
    return ""


_AFFIX = {"fc", "afc", "cf", "sc", "ac", "as", "rc", "cd", "ca", "sv", "vfb", "tsg",
          "fsv", "bsc", "club", "the", "de"}


def _norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", str(name or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("’", "").replace("'", "").replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    toks = [t for t in s.split() if t]
    while toks and toks[0] in _AFFIX:
        toks.pop(0)
    while toks and toks[-1] in _AFFIX:
        toks.pop()
    return " ".join(toks)


# 归一后的队名 → 统一写法（把 ESPN 全称/PinnFeed 简称归到同一个键）
_ALIAS = {
    "brighton": "brighton", "brighton and hove albion": "brighton",
    "tottenham": "tottenham", "tottenham hotspur": "tottenham",
    "manchester united": "manchester united", "manchester utd": "manchester united",
    "manchester city": "manchester city", "manchester city fc": "manchester city",
    "newcastle": "newcastle", "newcastle united": "newcastle",
    "leeds": "leeds", "leeds united": "leeds",
    "ipswich": "ipswich", "ipswich town": "ipswich",
    "wolves": "wolves", "wolverhampton wanderers": "wolves",
    "nottingham forest": "nottingham forest", "nottm forest": "nottingham forest",
    "west ham": "west ham", "west ham united": "west ham",
    "hull": "hull", "hull city": "hull",
    "coventry": "coventry", "coventry city": "coventry",
    "athletic bilbao": "athletic bilbao", "athletic club": "athletic bilbao",
    "atletico madrid": "atletico madrid", "ath madrid": "atletico madrid",
    "rayo vallecano": "rayo vallecano", "vallecano": "rayo vallecano",
    "real sociedad": "real sociedad", "sociedad": "real sociedad",
    "real betis": "real betis", "betis": "real betis",
    "celta vigo": "celta vigo", "celta": "celta vigo",
    "deportivo la coruna": "deportivo la coruna", "la coruna": "deportivo la coruna",
    "osasuna": "osasuna", "ca osasuna": "osasuna",
    "elche": "elche", "elche cf": "elche",
    "malaga": "malaga", "alaves": "alaves",
    "espanyol": "espanyol", "espanol": "espanyol",
    "milan": "milan", "ac milan": "milan",
    "roma": "roma", "as roma": "roma",
    "inter": "inter", "internazionale": "inter", "inter milan": "inter",
    "atalanta": "atalanta", "atalanta bc": "atalanta",
    "dortmund": "dortmund", "borussia dortmund": "dortmund",
    "monchengladbach": "monchengladbach", "mgladbach": "monchengladbach",
    "borussia monchengladbach": "monchengladbach", "borussia mönchengladbach": "monchengladbach",
    "ein frankfurt": "ein frankfurt", "eintracht frankfurt": "ein frankfurt",
    "leverkusen": "leverkusen", "bayer leverkusen": "leverkusen",
    "bayern munich": "bayern munich", "bayern": "bayern munich",
    "schalke 04": "schalke 04", "schalke": "schalke 04",
    "freiburg": "freiburg", "sc freiburg": "freiburg",
    "paderborn": "paderborn", "sc paderborn": "paderborn",
    "hoffenheim": "hoffenheim", "tsg hoffenheim": "hoffenheim",
    "stuttgart": "stuttgart", "vfb stuttgart": "stuttgart",
    "hamburg": "hamburg", "hamburger sv": "hamburg",
    "werder bremen": "werder bremen",
    "koln": "koln", "fc koln": "koln", "1 fc koln": "koln",
    "monaco": "monaco", "as monaco": "monaco",
    "le mans": "le mans", "le mans fc": "le mans",
    "paris sg": "paris sg", "paris saint germain": "paris sg",
    "paris fc": "paris fc", "lens": "lens", "rc lens": "lens",
    "mainz": "mainz", "mainz 05": "mainz", "1 fsv mainz 05": "mainz",
}


def _canon(name: str) -> str:
    n = _norm(name)
    return _ALIAS.get(n, n)


def _compact(e: dict) -> dict:
    mks = []
    for m in (e.get("markets") or []):
        if m.get("period") not in (0, None) or m.get("type") not in ("moneyline", "total", "spread"):
            continue
        outs = [{"name": o.get("name"), "price": o.get("decimal"), "points": o.get("points"),
                 "fair": o.get("fair"), "fair_prob": o.get("fairProb")}
                for o in (m.get("outcomes") or [])]
        mks.append({"type": m.get("type"), "line": m.get("line"), "margin": m.get("margin"),
                    "updated_at": m.get("updatedAt"), "outcomes": outs})
    return {"id": e.get("id"), "league_id": (e.get("league") or {}).get("id"),
            "league": (e.get("league") or {}).get("name"), "home": e.get("home"), "away": e.get("away"),
            "start": e.get("startTime"), "status": e.get("status"), "live": bool(e.get("live")),
            "score": e.get("score"), "clock": e.get("clock"), "markets": mks}


def _block(e: dict, as_of, fetched_at, delay_s) -> dict:
    ml = tl = sp = None
    for mk in e.get("markets") or []:
        if mk["type"] == "moneyline" and ml is None:
            ml = mk
        elif mk["type"] == "total" and tl is None:
            tl = mk
        elif mk["type"] == "spread" and sp is None:
            sp = mk
    om = lambda mk: {str(o["name"]): o for o in (mk.get("outcomes") or [])}
    out = {"available": True, "source": "pinnfeed", "delay_s": delay_s or 30,
           "as_of": as_of, "fetched_at": fetched_at, "event_id": e.get("id"),
           "start": e.get("start"), "live": bool(e.get("live")), "status": e.get("status"),
           "score": e.get("score"), "clock": e.get("clock")}
    if ml:
        o = om(ml)
        out["moneyline"] = {"home": o.get("home"), "draw": o.get("draw"), "away": o.get("away"),
                            "margin": ml.get("margin"), "updated_at": ml.get("updated_at")}
    if tl:
        o = om(tl)
        out["total"] = {"line": tl.get("line"), "over": o.get("over"), "under": o.get("under"),
                        "margin": tl.get("margin"), "updated_at": tl.get("updated_at")}
    if sp:
        o = om(sp)
        out["spread"] = {"line": sp.get("line"), "home": o.get("home"), "away": o.get("away"),
                         "margin": sp.get("margin"), "updated_at": sp.get("updated_at")}
    return out


class PinnFeedLive:
    """后台线程拉取 + 按队伍名配对到 rt.states。snapshot(states) 永不阻塞。"""

    def __init__(self, interval=45.0, log=None):
        self.interval = float(interval)
        self.log = log or (lambda *a, **k: None)
        self._lock = threading.Lock()
        self._events = []
        self._as_of = None
        self._fetched_at = None
        self._ts = 0.0                 # 上次尝试时间（成功或失败都记，防重试风暴）
        self.remaining = None
        self.plan = None
        self.delay_s = 30
        self.err = None
        self._thread = None
        self.calls = 0

    # ---------- 何时拉 ----------
    @staticmethod
    def _need(states, now):
        for st in states.values():
            meta = st.get("meta")
            if not meta:
                continue
            ko = meta.get("kickoff_epoch") or 0
            if st.get("espn_state") == "in":
                return True
            if ko - 45 * 60 <= now <= ko + 150 * 60:
                return True
        return False

    # ---------- 后台拉取 ----------
    def _refresh(self):
        key = get_key()
        err = None
        try:
            if not key:
                raise RuntimeError("未配置 PINNFEED_KEY")
            ids = ",".join(str(v) for v in LEAGUE_IDS.values())
            url = _API + "?" + urllib.parse.urlencode(
                [("sport", "soccer"), ("league", ids), ("main", "true"), ("limit", "200")])
            req = urllib.request.Request(url, headers={
                "x-api-key": key, "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (inplay monitor)"})
            with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_ctx()) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
                hdr = {k.lower(): v for k, v in r.headers.items()}
            evs = [_compact(e) for e in (j.get("events") or [])]
            try:
                self.remaining = int(hdr.get("x-ratelimit-remaining"))
            except Exception:
                pass
            self.plan = hdr.get("x-plan") or self.plan
            try:
                self.delay_s = int(float(hdr.get("x-data-delay-seconds") or 30))
            except Exception:
                self.delay_s = 30
            with self._lock:
                self._events = evs
                self._as_of = j.get("asOf")
                self._fetched_at = time.strftime("%Y-%m-%d %H:%M:%S")
            self.calls += 1
        except Exception as e:      # noqa
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
            self.log("PinnFeed 拉取失败: %s" % err)
        with self._lock:
            self.err = err
            self._ts = time.time()

    # ---------- 对外 ----------
    def snapshot(self, states, now=None):
        """返回 {key: pinnacle_block}；需要时触发后台刷新，立即返回上一次的缓存结果。"""
        now = time.time() if now is None else now
        if self._need(states, now):
            rem_ok = (self.remaining is None) or (self.remaining > _MIN_REMAINING)
            with self._lock:
                fresh = (now - self._ts) < self.interval
                busy = self._thread is not None and self._thread.is_alive()
            if rem_ok and not fresh and not busy:
                t = threading.Thread(target=self._refresh, daemon=True, name="pinnfeed-live")
                t.start()
                self._thread = t
        with self._lock:
            events = list(self._events)
            as_of, fetched_at, delay_s = self._as_of, self._fetched_at, self.delay_s
        if not events:
            return {}
        out = {}
        for key, st in states.items():
            cfg = st.get("cfg") or {}
            meta = st.get("meta") or {}
            h, a = cfg.get("home"), cfg.get("away")
            if not h or not a:
                continue
            ch, ca = _canon(h), _canon(a)
            ko = meta.get("kickoff_epoch") or 0
            best = None
            for e in events:
                if _canon(e.get("home")) != ch or _canon(e.get("away")) != ca:
                    continue
                try:
                    et = _parse_iso(e.get("start"))
                except Exception:
                    et = None
                dist = abs((et or 0) - ko) if (et and ko) else 1e9
                if best is None or dist < best[0]:
                    best = (dist, e)
            if best is None:
                continue
            if ko and best[0] > 3 * 3600:      # 开球时间差 >3 小时视为不同场次（避免杯赛/重赛误配）
                continue
            out[key] = _block(best[1], as_of, fetched_at, delay_s)
        return out


def _parse_iso(s):
    if not s:
        return None
    s = str(s).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    import datetime as _dt
    return _dt.datetime.fromisoformat(s).timestamp()


if __name__ == "__main__":
    # 自检：拉一次，打印五大联赛事件数与"今晚 E0 七场"的配对情况（不依赖 monitor）
    import sys
    pf = PinnFeedLive(interval=0)
    print("key:", "有" if get_key() else "无")
    pf._refresh()
    print("err:", pf.err, "| events:", len(pf._events), "| remaining:", pf.remaining,
          "| plan:", pf.plan, "| delay:", pf.delay_s)
    names = [("Fulham FC", "Arsenal FC"), ("Crystal Palace FC", "AFC Bournemouth"),
             ("Coventry City FC", "Brentford FC"), ("Manchester United FC", "Sunderland AFC"),
             ("Newcastle United FC", "Nottingham Forest FC"), ("Aston Villa FC", "Liverpool FC"),
             ("Ipswich Town FC", "Chelsea FC")]
    fake = {}
    for i, (h, a) in enumerate(names):
        fake["k%d" % i] = {"cfg": {"home": h, "away": a}, "meta": {"kickoff_epoch": 0}, "espn_state": "pre"}
    got = pf.snapshot(fake)
    print("matched %d/%d" % (len(got), len(names)))
    for k, v in got.items():
        ml = v.get("moneyline") or {}
        print(" ", fake[k]["cfg"]["home"], "vs", fake[k]["cfg"]["away"], "->", v["event_id"],
              "| 1X2 fair:", [round((ml.get(s) or {}).get("fair_prob") or 0, 3) for s in ("home", "draw", "away")],
              "| total:", (v.get("total") or {}).get("line"), "| spread:", (v.get("spread") or {}).get("line"))
