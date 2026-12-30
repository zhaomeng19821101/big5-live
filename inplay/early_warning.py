# -*- coding: utf-8 -*-
"""inplay/early_warning.py — 提前预警（60–70 分钟「大 3.5」趋势外推）

迁移自 H:/赵猛的文件夹/wc2026-predictor/inplay/early_warning.py（2026-12-30）。
原稿是压平缩进的草稿（import 即 IndentationError: expected an indented block），
迁移时按原意修正，阈值/触发条件照原稿保留：

  1. 语法：类方法体补齐缩进；原在类外顶格、又用 self 的 update_stats / get_stats
     移回类内（原样调用会 NameError）。
  2. P(大 3.5) 口径：原稿拿 total_goals_pred = g + λ_rem 当泊松 λ 去算 P(≥4)，
     等于把「已经打进的球」也当随机变量，系统性高估。改成条件概率：
     P(总进球 ≥ 4 | 已进 g 球) = P(Pois(λ_rem) ≥ 4 − g)，与 trend.py 的 over35 同式。
  3. 去重：原稿每次调用都 append（滚球 10 秒一 poll 会无限涨）；
     同一 tag 在同一分钟内、且 λ_rem / P 变化很小（|Δλ|<0.05，|ΔP|<0.005）不重复入队，
     队列上限 50 条。
  4. 只用标准库（原稿 import numpy 只为了 exp，去掉）。

原稿阈值（注释自称「科学设定」，本机无对应回测样本，属待验证参数，页面如实标注未回测）：
  · ODD_THRESHOLD    = 0.65  P(大 3.5) 阈值
  · LAMBDA_THRESHOLD = 2.0   剩余时间期望总进球 λ
  · MINUTE_WINDOW    = (60, 70)
  · 另要求 总进球 g < 2.5（即 ≤2）
只出提示，不改 monitor 的概率。
"""
from __future__ import annotations

import logging
import math
import time

logger = logging.getLogger(__name__)


def pois_ge(k, lam):
    """P(Pois(lam) >= k)：至少再进 k 球。"""
    try:
        k = int(k)
    except Exception:
        return 0.0
    if k <= 0:
        return 1.0
    try:
        lam = max(0.0, float(lam or 0.0))
    except Exception:
        return 0.0
    if lam >= 700.0:
        return 1.0
    s = 0.0
    term = math.exp(-lam)
    for i in range(k):
        s += term
        term *= lam / (i + 1)
    return max(0.0, min(1.0, 1.0 - s))


class EarlyWarning:
    """提前预警：60–70 分钟大 3.5 趋势外推"""

    ODD_THRESHOLD = 0.65     # P(大 3.5) 阈值
    LAMBDA_THRESHOLD = 2.0   # 剩余 λ 阈值
    MINUTE_WINDOW = (60, 70)  # 60′–70′ 决策窗

    def __init__(self):
        self.current_warnings = []
        self.hit_rate = 0.0
        self.win_rate = 0.0
        self.loss_rate = 0.0
        self.better_than_odds = 0.0
        self.total_winnings = 0.0
        self.total_losses = 0.0
        self.trades = 0
        self.wins = 0
        self.losses = 0

    # ── 核心 ─────────────────────────────────────────────────────────
    def _calculate_p_big35(self, rem_lam, g=0):
        """P(总进球 ≥ 4 | 已进 g 球，剩余期望进球 rem_lam)。"""
        try:
            g = int(g)
        except Exception:
            g = 0
        return pois_ge(4 - g, rem_lam)

    def evaluate(self, rem_lam, g, minute):
        """无副作用评估，返回当前快照（无论是否触发）。"""
        try:
            rl = max(0.0, float(rem_lam or 0.0))
        except Exception:
            rl = 0.0
        try:
            gi = int(g)
        except Exception:
            gi = 0
        try:
            mi = float(minute or 0.0)
        except Exception:
            mi = 0.0
        p = self._calculate_p_big35(rl, gi)
        cond = {
            "goals_lt_2_5": gi < 2.5,
            "in_window": self.MINUTE_WINDOW[0] <= mi <= self.MINUTE_WINDOW[1],
            "rem_lam_ge_2": rl >= self.LAMBDA_THRESHOLD,
            "p_big35_gt_0_65": p > self.ODD_THRESHOLD,
        }
        return {
            "triggered": bool(all(cond.values())),
            "minute": round(mi, 1),
            "g": gi,
            "rem_lam": round(rl, 3),
            "p_big35": round(p, 4),
            "thresholds": {"p_big35": self.ODD_THRESHOLD,
                           "rem_lam": self.LAMBDA_THRESHOLD,
                           "minute_window": list(self.MINUTE_WINDOW),
                           "goals_lt": 2.5},
            "cond": cond,
        }

    def analyze_early_warning(self, tag, rem_lam, next10_prob, g, minute,
                              odds_dict=None, p_dict=None):
        """原稿接口（参数顺序不变）。触发返回 warning dict，否则 None。"""
        ev = self.evaluate(rem_lam, g, minute)
        if not ev["triggered"]:
            return None
        odds_dict = odds_dict or {}
        p_dict = p_dict or {}
        warning = {
            "tag": tag,
            "minute": ev["minute"],
            "g": ev["g"],
            "lam_rem": ev["rem_lam"],
            "λ_rem": ev["rem_lam"],  # 原稿键名，保留兼容
            "P_big35": ev["p_big35"],
            "p_big35": ev["p_big35"],
            "next10_prob": next10_prob,
            "odds": odds_dict.get("big35", 0),
            "p_dict_big35": p_dict.get("big35"),
            "message": "⚡ 提前预警：可博大3.5！剩余λ=%.1f, P_大3.5=%.1f%%"
                       % (ev["rem_lam"], ev["p_big35"] * 100.0),
            "timestamp": time.time(),
        }
        # 去重：同 tag、同一分钟内、数值接近不重复入队（minute 是浮点，10 秒一 poll 会变）
        for w in reversed(self.current_warnings):
            if (w.get("tag") == tag
                    and int(float(w.get("minute") or 0)) == int(warning["minute"])
                    and abs(float(w.get("lam_rem") or 0) - warning["lam_rem"]) < 0.05
                    and abs(float(w.get("P_big35") or 0) - warning["P_big35"]) < 0.005):
                return w
        self.current_warnings.append(warning)
        if len(self.current_warnings) > 50:
            self.current_warnings = self.current_warnings[-50:]
        logger.info("预警触发：%s", warning["message"])
        return warning

    def check_warnings(self):
        """返回仍满足条件的预警；失效的移除并记日志。"""
        alive, dead = [], []
        for w in self.current_warnings:
            ev = self.evaluate(w.get("λ_rem", w.get("lam_rem", 0.0)),
                               w.get("g", 0), w.get("minute", 0))
            if ev["triggered"]:
                alive.append(w)
            else:
                dead.append(w)
                logger.info("预警失效：%s - %s 分钟", w.get("tag"), w.get("minute"))
        self.current_warnings = alive
        return alive

    def get_latest_warning(self):
        return self.current_warnings[-1] if self.current_warnings else None

    # ── 统计（原稿在类外，已移回类内）─────────────────────────────────
    def update_stats(self, win, loss, bet_on_odds=0, bet_on_prob=0, odds=0.0, prob=0.0):
        """记一笔：按「1 单位注」累计。odds 为小数赔率，prob 为下注时模型概率。"""
        w = 1 if win else 0
        l = 1 if loss else 0
        self.wins += w
        self.losses += l
        self.trades += w + l
        self.hit_rate = (self.wins / self.trades) if self.trades else 0.0
        self.loss_rate = (self.losses / self.trades) if self.trades else 0.0
        self.win_rate = 1.0 - self.loss_rate if self.trades else 0.0
        try:
            o = float(odds or 0.0)
            p = float(prob or 0.0)
        except Exception:
            o, p = 0.0, 0.0
        if o > 1.0:
            if p > 1.0 / o:
                self.better_than_odds += 1
            self.total_winnings = round(self.total_winnings + w * (o - 1.0), 4)
        self.total_losses = round(self.total_losses + l * 1.0, 4)

    def get_stats(self):
        return {
            "trades": self.trades,
            "wins": self.wins,
            "losses": self.losses,
            "hit_rate": round(self.hit_rate, 4),
            "win_rate": round(self.win_rate, 4),
            "loss_rate": round(self.loss_rate, 4),
            "better_than_odds": int(self.better_than_odds),
            "total_winnings": round(self.total_winnings, 4),
            "total_losses": round(self.total_losses, 4),
            "total_trades": self.trades,
        }


if __name__ == "__main__":
    # 自检
    e = EarlyWarning()
    for m, g, rl in [(55, 1, 1.6), (60, 2, 2.0), (65, 2, 2.4), (65, 1, 2.4), (72, 2, 2.4), (65, 3, 2.4)]:
        ev = e.evaluate(rl, g, m)
        print((m, g, rl), "->", ev["triggered"], "p=%.4f" % ev["p_big35"], ev["cond"])
    w = e.analyze_early_warning("demo", 2.4, 0.30, 2, 65, {}, {})
    print("warning:", None if not w else w["message"])
    print("stats:", e.get_stats())
