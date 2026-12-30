# -*- coding: utf-8 -*-
"""inplay/odds_combo.py — 多结果组合投注建议引擎（凯利 + 方差 + 止损）

迁移自 H:/赵猛的文件夹/wc2026-predictor/inplay/odds_combo.py（2026-12-30）。
原稿同样是压平缩进的草稿（import 即 IndentationError），且多处会直接抛错 / 算错，
迁移时逐条修正（类名、方法名、常量保留）：

  · optimize_multi_result：`zip(bet_types, odds_dict.items())` 第二个元素是 (key, value) 元组，
    `float(odds)` 直接 TypeError → 改为 `for bet, odds in odds_dict.items()`
  · calculate_kelly：原式 (p·odds − q)/odds 把「含本金赔率」当净赔率 b，高估注额；
    改为标准式 b = odds − 1，f* = (p·b − q)/b。且原版 max(0.01, …) 会把负凯利
    （负 EV）强行变成 1% 下注 → 负 EV 返回 0（不下注）
  · _calculate_ev：原式 stake·odds·p 是含本金总返还，不是净 EV；
    改为净 EV = stake·(odds·p − 1)，另给 expected_return 供对照
  · _calculate_variance：原式多出一项 (1−p)；改为每注净收益方差 stake²·p(1−p)·odds²
  · check_stop_loss：原式 total_loss = current_balance − total_budget 方向反了（永远 ≤0）；
    改为 total_budget − current_balance，并统一用预算 20% 阈值
  · 原稿定义了单注止损 50%、连亏 3 注暂停 30 分钟、120 秒检查间隔，但从未实现；
    本版补上 record_result() / 连亏暂停 / 单注上限提示
  · update_consecutive_loss 原在类外顶格又用 self（NameError）→ 移回类内（保留旧名别名）
  · 多结果凯利注额之和可能超预算（三向各 50% → 150%）→ 总预算约束：超了按比例缩放（scaled=True）
  · numpy 只用了一次 sqrt → 改 math.sqrt，去依赖

纪律：仅研究/提示。系统目前没有大小球盘口赔率源，monitor 接入时只拿 Polymarket 1X2 中价
当公平赔率、模型概率当 p 做「模型 vs 市场」对照，不构成投注建议；页面沿用原声明。
"""
from __future__ import annotations

import logging
import math
import time

logger = logging.getLogger(__name__)


class OddsCombination:
    """实时组合投注建议引擎：凯利 + 方差优化 + 止损"""

    STOP_LOSS_TOTAL_BUDGET = 0.20   # 总预算止损线：20%
    STOP_LOSS_SINGLE_BET = 0.50     # 单注止损线：50%
    CONSECUTIVE_LOSS_PAUSE = 3      # 连亏 N 注暂停
    PAUSE_DURATION = 30 * 60        # 暂停时长：30 分钟（秒）
    STOP_LOSS_CHECK_INTERVAL = 120  # 止损检查间隔（秒）
    KELLY_CAP = 0.50                # 单注凯利上限（原稿 0.01~0.50 的上限，下限改为 0）

    def __init__(self, total_budget=500):
        self.total_budget = float(total_budget)
        self.current_stakes = {}
        self.current_odds = {}
        self.p_dict = {}
        self.combo_strategy = None
        self.stop_loss_triggered = False
        self.stop_loss_threshold = self.total_budget * self.STOP_LOSS_TOTAL_BUDGET
        self.stop_loss_single_threshold = self.total_budget * self.STOP_LOSS_SINGLE_BET
        self.stop_loss = self.stop_loss_threshold
        self.consecutive_loss_counter = 0
        self.last_stop_loss_check = time.time()
        self.pause_end_time = None
        self.wins = 0
        self.losses = 0

    # ── 凯利 ─────────────────────────────────────────────────────────
    def calculate_kelly(self, p, odds):
        """标准凯利（小数赔率含本金）：b = odds − 1，f* = (p·b − (1−p)) / b。
        负 EV（f* ≤ 0）返回 0：不下注。上限 KELLY_CAP。"""
        try:
            p = float(p)
            odds = float(odds)
        except Exception:
            return 0.0
        if odds <= 1.0 or p <= 0.0 or p >= 1.0:
            return 0.0
        b = odds - 1.0
        f = (p * b - (1.0 - p)) / b
        if f <= 0.0:
            return 0.0
        return min(self.KELLY_CAP, f)

    # ── 组合优化 ─────────────────────────────────────────────────────
    def optimize_multi_result(self, odds_dict, p_dict, budget=None):
        """按当前概率 / 赔率给出多结果注额（总预算约束 + 止损/暂停检查）。

        参数沿用原稿：odds_dict = {bet: 小数赔率}，p_dict = {bet: 模型概率}，budget 默认总预算。
        返回：stakes / odds / expected_value / expected_return / variance /
              stop_loss / stop_loss_triggered / stop_loss_threshold / strategy，
        新增 available / reason / scaled / total_stake。
        """
        budget = float(self.total_budget if budget is None else budget)
        odds_dict = dict(odds_dict or {})
        p_dict = dict(p_dict or {})
        now = time.time()
        if self.pause_end_time and now < self.pause_end_time:
            left_min = max(1, int(round((self.pause_end_time - now) / 60.0)))
            return self._result({}, {}, {}, budget, scaled=False,
                                reason="连亏暂停中（剩余 %d 分钟）" % left_min)

        stakes, used_odds = {}, {}
        for bet, odds in odds_dict.items():
            try:
                o = float(odds)
            except Exception:
                continue
            if o <= 1.0:
                continue
            k = self.calculate_kelly(p_dict.get(bet, 0.5), o)
            if k > 0:
                stakes[bet] = budget * k
                used_odds[bet] = o

        scaled = False
        total = sum(stakes.values())
        if total > budget and total > 0:
            f = budget / total
            stakes = {k: v * f for k, v in stakes.items()}
            scaled = True
            total = budget

        self.current_stakes = stakes
        self.current_odds = used_odds
        self.p_dict = p_dict
        self.combo_strategy = self._generate_combo_description(list(stakes.keys()), stakes)
        self.stop_loss = self.stop_loss_threshold

        reason = None if stakes else ("无赔率/概率输入" if not odds_dict else "无正期望结果（凯利≤0，不下注）")
        return self._result(stakes, used_odds, p_dict, budget, scaled=scaled, reason=reason)

    def _result(self, stakes, used_odds, p_dict, budget, scaled=False, reason=None):
        total_stake = sum(stakes.values())
        ev = self._calculate_ev(stakes, used_odds, p_dict)
        ret = sum(s * used_odds.get(b, 1.0) * p_dict.get(b, 0.5) for b, s in stakes.items())
        var = self._calculate_variance(stakes, used_odds, p_dict)
        return {
            "stakes": stakes,
            "odds": used_odds,
            "expected_value": round(ev, 4),
            "expected_return": round(ret, 4),
            "variance": round(var, 4),
            "std": round(math.sqrt(var), 4) if var > 0 else 0.0,
            "stop_loss": round(self.stop_loss_threshold, 2),
            "stop_loss_triggered": bool(self.stop_loss_triggered),
            "stop_loss_threshold": round(self.stop_loss_threshold, 2),
            "strategy": self.combo_strategy or "无组合策略",
            "available": bool(stakes),
            "reason": reason,
            "scaled": bool(scaled),
            "total_stake": round(total_stake, 2),
            "budget": round(budget, 2),
        }

    def _calculate_ev(self, stakes, odds, p_dict):
        """净预期值：Σ stake·(odds·p − 1)。负值=负期望。"""
        total_ev = 0.0
        for bet, stake in stakes.items():
            o = odds.get(bet, 1.0)
            p = p_dict.get(bet, 0.5)
            total_ev += stake * (o * p - 1.0)
        return total_ev

    def _calculate_variance(self, stakes, odds, p_dict):
        """累计方差（各注独立）：每注净收益方差 = stake²·p(1−p)·odds²。"""
        total_var = 0.0
        for bet, stake in stakes.items():
            o = odds.get(bet, 1.0)
            p = p_dict.get(bet, 0.5)
            total_var += (stake ** 2) * p * (1.0 - p) * (o ** 2)
        return total_var

    def _generate_combo_description(self, bet_types, stakes):
        """组合策略描述（原稿 covers==0 分支写反、且 stake 恒>0 永远落 else，已修）。"""
        covers = [b for b, s in stakes.items() if s > 0]
        if not covers:
            return "无正期望结果：不下注"
        if len(covers) == 1:
            b = covers[0]
            return "单式投注：%s（%.2f 元）" % (b, stakes[b])
        if len(covers) == 2:
            return "双式组合：" + "、".join("%s %.2f 元" % (b, stakes[b]) for b in covers)
        return "多式组合：覆盖 %d 个结果（%s）" % (
            len(covers), "、".join("%s %.2f 元" % (b, stakes[b]) for b in covers))

    # ── 止损 / 连亏 ─────────────────────────────────────────────────
    def check_stop_loss(self, current_balance):
        """当前权益相对初始预算的亏损 ≥ 预算 20% → 触发止损（原稿方向写反）。"""
        try:
            cur = float(current_balance)
        except Exception:
            return self.stop_loss_triggered
        total_loss = self.total_budget - cur
        if (not self.stop_loss_triggered) and total_loss >= self.stop_loss_threshold:
            self.stop_loss_triggered = True
            logger.warning("止损触发！总亏损 %.2f 元 ≥ 阈值 %.2f 元",
                           total_loss, self.stop_loss_threshold)
        self.last_stop_loss_check = time.time()
        return self.stop_loss_triggered

    def record_result(self, win, loss=None, odds=None, stake=1.0):
        """记一笔结果：维护连亏计数；连亏 ≥3 注 → 暂停 PAUSE_DURATION 秒。"""
        if win:
            self.wins += 1
            self.consecutive_loss_counter = 0
        else:
            self.losses += 1
            self.consecutive_loss_counter += 1
            if self.consecutive_loss_counter >= self.CONSECUTIVE_LOSS_PAUSE:
                now = time.time()
                if not (self.pause_end_time and now < self.pause_end_time):
                    self.pause_end_time = now + self.PAUSE_DURATION
                    logger.warning("连亏 %d 注，暂停投注 %d 分钟",
                                   self.consecutive_loss_counter, self.PAUSE_DURATION // 60)
                    self.consecutive_loss_counter = 0
        return self.consecutive_loss_counter

    def update_consecutive_loss(self, win, loss=None):
        """原稿类外函数（用 self → NameError）的类内兼容名。"""
        return self.record_result(win, loss)


if __name__ == "__main__":
    # 自检
    e = OddsCombination(500)
    r = e.optimize_multi_result({"big25": 2.10, "big35": 3.40, "home": 2.20},
                                {"big25": 0.55, "big35": 0.35, "home": 0.50}, budget=500)
    print("kelly(0.55,2.10) =", round(e.calculate_kelly(0.55, 2.10), 4))
    print("kelly(0.40,2.10) =", round(e.calculate_kelly(0.40, 2.10), 4), "(负EV应为 0)")
    print("result:", {k: r[k] for k in ("available", "reason", "total_stake", "expected_value",
                                         "std", "strategy", "scaled")})
    print("stakes:", {k: round(v, 2) for k, v in r["stakes"].items()})
    e.record_result(False); e.record_result(False); e.record_result(False)
    print("pause:", e.pause_end_time is not None,
          "next:", e.optimize_multi_result({"a": 2.0}, {"a": 0.9})["reason"])
