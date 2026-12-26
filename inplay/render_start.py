#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Render Web Service 启动器（Big5 滚球监控 + 直播页）。

前台：serve_live.py（HTTP，绑定 0.0.0.0:$PORT）
后台：monitor.py --auto（自动发现五大联赛 → 抓取 / 模型 / 写 data/<tag>/status.json）
      定时 live.py --tag <tag>（把 status.json 渲染成 live.html；serve_live 首页要求 live.html 存在）

monitor 正常结束（当天比赛全部终场）或无比赛退出后，按 INPLAY_RETRY_SEC 秒重试。
环境变量：PORT（Render 注入）、HOST、INPLAY_TAG（固定 tag，不填=当天 CST）、
          INPLAY_HOURS、INPLAY_MAX_MATCHES、INPLAY_RETRY_SEC、INPLAY_LIVE_BUILD_SEC。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
CST = timezone(timedelta(hours=8))
PY = sys.executable

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "10000"))
TAG_ENV = os.environ.get("INPLAY_TAG", "").strip()
HOURS = os.environ.get("INPLAY_HOURS", "24")
MAX_MATCHES = os.environ.get("INPLAY_MAX_MATCHES", "8")
RETRY_SEC = float(os.environ.get("INPLAY_RETRY_SEC", "300"))
LIVE_BUILD_SEC = float(os.environ.get("INPLAY_LIVE_BUILD_SEC", "60"))

_stop = threading.Event()
_procs = []
_srv = None


def log(msg):
    print("[%s] %s" % (datetime.now(CST).strftime("%H:%M:%S"), msg), flush=True)


def spawn(cmd):
    p = subprocess.Popen(cmd, cwd=str(BASE))
    _procs.append(p)
    return p


def current_tag():
    return TAG_ENV or datetime.now(CST).strftime("%Y%m%d")


def live_builder():
    """定时把当前 tag 的 status.json 渲染成 live.html（serve_live 首页卡片要求 live.html 存在）。"""
    last = None
    while not _stop.is_set():
        tag = current_tag()
        try:
            if (BASE / "data" / tag / "status.json").exists():
                r = subprocess.run([PY, "live.py", "--tag", tag], cwd=str(BASE),
                                   capture_output=True, timeout=90)
                if r.returncode != 0:
                    log("live.py rc=%s %s" % (r.returncode, (r.stderr or b"")[-200:]))
                elif last != tag:
                    log("live.html built for tag=%s" % tag)
                last = tag
        except Exception as e:
            log("live build err: %r" % (e,))
        _stop.wait(LIVE_BUILD_SEC)


def shutdown(*_a):
    log("shutdown signal")
    _stop.set()
    for p in list(_procs):
        try:
            if p.poll() is None:
                p.terminate()
        except Exception:
            pass
    sys.exit(0)


def main():
    global _srv
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    _srv = spawn([PY, "-u", "serve_live.py", "--host", HOST, "--port", str(PORT)])
    log("serve_live pid=%s on %s:%s" % (_srv.pid, HOST, PORT))

    threading.Thread(target=live_builder, name="live-builder", daemon=True).start()

    mon = None
    while not _stop.is_set():
        if _srv.poll() is not None:
            log("serve_live exited rc=%s, restarting" % _srv.returncode)
            time.sleep(2)
            _srv = spawn([PY, "-u", "serve_live.py", "--host", HOST, "--port", str(PORT)])
        if mon is None or mon.poll() is not None:
            if mon is not None:
                log("monitor exited rc=%s; retry in %.0fs" % (mon.returncode, RETRY_SEC))
                _stop.wait(RETRY_SEC)
                if _stop.is_set():
                    break
            tag = current_tag()
            mon = spawn([PY, "-u", "monitor.py", "--auto", "--hours", HOURS,
                         "--max-matches", MAX_MATCHES, "--tag", tag])
            log("monitor pid=%s tag=%s hours=%s max=%s" % (mon.pid, tag, HOURS, MAX_MATCHES))
        _stop.wait(5)


if __name__ == "__main__":
    main()
