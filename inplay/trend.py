#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""inplay.trend — 滚球「趋势提示」纯函数（独立于生产系统）

数据来自 B 阶段 512 场（2026-09-20~12-20，1,571 球）的校准表：inplay/trend_base.json
  · next10_goal_prob : 未来 10 分钟至少再进 1 球（10 分钟块 × 比分状态，经验贝叶斯平滑）
  · totals           : 大 1.5 / 2.5 / 3.5 球（泊松剩余时间，λ_total 由赛前 1X2 反解 × 1.22 校准）
只给概率提示，不是「比市场更准」的下注信号（B 回测：市场 rolling 校准 ECE 1.3%，
结构模型胜平负打不过市场）。不构成投注建议。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

BASE_PATH = Path(__file__).resolve().parent / "trend_base.json"
_BASE = None
TOTAL_MIN = 94.0
STATES = ("tie", "lead1", "lead2+")


def base():
    global _BASE
    if _BASE is None:
        _BASE = json.loads(BASE_PATH.read_text(encoding="utf-8"))
    return _BASE


def state_of(gh, ga):
    d = gh - ga
    if d == 0:
        return "tie"
    return "lead1" if abs(d) == 1 else "lead2+"


def next10_prob(minute, gh, ga):
    b = base()["next10"]
    mm = max(0.0, min(float(minute), 89.999))
    blk = int(mm // 10)
    st = state_of(gh, ga)
    cell = b["blocks"][blk]["states"][st]
    return {"p": cell["p"], "block": [b["blocks"][blk]["lo"], b["blocks"][blk]["hi"]],
            "state": st, "raw": cell["raw"], "n_hist": cell["n"]}


def _pois_ge(k, lam):
    k = int(max(0, k))
    if k == 0:
        return 1.0
    s = 0.0
    term = math.exp(-lam) if lam < 700 else 0.0
    for i in range(k):
        s += term
        term *= lam / (i + 1)
    return max(0.0, 1.0 - s)


def totals_probs(gh, ga, minute, lam_h, lam_a):
    if lam_h is None or lam_a is None:
        return None
    c = base()["totals"]["total_scale"]
    rem = max(0.0, (TOTAL_MIN - max(0.0, float(minute))) / TOTAL_MIN)
    rem_lam = c * (float(lam_h) + float(lam_a)) * rem
    tot = int(gh) + int(ga)
    return {"rem_lam": round(rem_lam, 3), "exp_final_total": round(tot + rem_lam, 2),
            "over15": round(_pois_ge(2 - tot, rem_lam), 4),
            "over25": round(_pois_ge(3 - tot, rem_lam), 4),
            "over35": round(_pois_ge(4 - tot, rem_lam), 4)}


def snapshot(state, minute, score, lam):
    """state: 'pre'|'in'|'post'；仅滚球中（in）返回提示；任何异常返回 None（不拖垮监控）。"""
    if state != "in":
        return None
    try:
        gh, ga = int(score[0]), int(score[1])
        mm = float(minute)
        out = {"next10_goal_prob": None, "next10": None, "totals": None,
               "total_scale": base()["totals"]["total_scale"],
               "note": "未来10分钟进球=512场历史基准率(分钟块×比分状态,平滑); 大小球=泊松剩余时间×1.22校准(历史 over2.5 Brier 0.155, H1/H2 稳定)。概率提示，不构成投注建议。"}
        if mm >= 0:
            n = next10_prob(mm, gh, ga)
            out["next10_goal_prob"] = n["p"]
            out["next10"] = n
        if lam and lam[0] is not None and lam[1] is not None:
            out["totals"] = totals_probs(gh, ga, mm, lam[0], lam[1])
        return out
    except Exception:
        return None


if __name__ == "__main__":
    # 自检
    for mm, gh, ga in [(10, 0, 0), (55, 1, 0), (67, 1, 1), (82, 2, 1), (88, 1, 1)]:
        s = snapshot("in", mm, [gh, ga], [1.5, 1.1, 0.001])
        print(mm, "%d-%d" % (gh, ga), json.dumps(s, ensure_ascii=False))
    print("pre:", snapshot("pre", -30, [0, 0], [1.5, 1.1, 0.001]))
