# -*- coding: utf-8 -*-
"""滚球直播页（实时轮询版）：读 monitor.py 每 10 秒写出的 status.json，5 秒轮询刷新。

用法：
    python live.py --tag 20261226            # 生成 data/20261226/live.html
    python live.py --tag 20261226 --serve    # 生成并用本机 http 服务打开（http://127.0.0.1:8765/live.html）

页面内容：比分/分钟、市场三向概率与模型参考、趋势提示（未来10分钟进球 / 大小球 / 预期总进球）
+ 与上一快照的增减（▲/▼ pp）、滚动文字直播（ESPN commentary）、技术统计对比赛（控球/射门/射正/角球/犯规/牌）、
概率滚动曲线（页面内存中累积）。
"""
import argparse
import functools
import http.server
import socket
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>滚球直播 · Live</title>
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
:root{--bg:#0a1120;--card:#111b2f;--card2:#0d1628;--bd:#1f2d49;--tx:#e8eef9;--mut:#8ea3c2;
  --h:#4f9cff;--d:#aab6c8;--a:#ff7a59;--ok:#3ddc97;--warn:#f5c451;--red:#ff5468;--up:#3ddc97;--dn:#ff7a59}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{background:radial-gradient(1200px 500px at 20% -10%,#13233f 0%,var(--bg) 55%);color:var(--tx);
  font:14px/1.55 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;min-height:100vh}
.wrap{max-width:1180px;margin:0 auto;padding:16px 14px 50px}
.top{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.top h1{margin:0;font-size:20px;letter-spacing:.4px}.top h1 span{color:var(--h)}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block;background:#55657f;margin-right:5px;vertical-align:middle}
.dot.ok{background:var(--ok);box-shadow:0 0 8px var(--ok)}.dot.bad{background:var(--red)}
.chip{display:inline-flex;align-items:center;gap:4px;padding:3px 9px;border-radius:999px;border:1px solid var(--bd);background:var(--card2);
  font-size:12px;color:var(--mut);white-space:nowrap}.chip b{color:var(--tx);font-weight:600}
.chips{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0 12px}
.tab{cursor:pointer;border:1px solid var(--bd);background:var(--card);color:var(--mut);border-radius:11px;padding:8px 12px;font-size:13px;
  display:flex;gap:7px;align-items:center}.tab.on{border-color:var(--h);color:var(--tx);background:linear-gradient(180deg,#16284a,#111b2f)}
.tab .sc{font-weight:700;color:var(--tx);font-variant-numeric:tabular-nums}
.card{background:var(--card);border:1px solid var(--bd);border-radius:15px;padding:14px 16px;margin-bottom:12px;min-width:0}
.card h2{margin:0 0 9px;font-size:13px;font-weight:600;letter-spacing:.3px;color:#cddaf0;display:flex;align-items:center;gap:8px}
.card h2 small{color:var(--mut);font-weight:400;font-size:12px}
.score-row{display:flex;align-items:center;justify-content:center;gap:14px;padding:4px 0 8px}
.team{font-size:21px;font-weight:700;flex:1;text-align:center;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.team.home{color:#bfdcff}.team.away{color:#ffd0c2}
.team small{display:block;font-size:11px;color:var(--mut);font-weight:400;margin-top:2px}
.score{font-size:42px;font-weight:800;letter-spacing:1px;font-variant-numeric:tabular-nums;line-height:1;white-space:nowrap}
.score i{font-style:normal;color:var(--mut);margin:0 3px;font-weight:400}
.minbox{text-align:center;flex:none}
.minbox .min{font-size:16px;font-weight:700;color:var(--warn);font-variant-numeric:tabular-nums}
.minbox .ph{font-size:11px;color:var(--mut)}
.hero-meta{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-top:4px}
.probs{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:10px}
.pbox{background:var(--card2);border:1px solid var(--bd);border-radius:12px;padding:10px 12px;position:relative;overflow:hidden}
.pbox .k{font-size:11px;color:var(--mut)}.pbox .v{font-size:26px;font-weight:800;font-variant-numeric:tabular-nums;line-height:1.15}
.pbox .s{font-size:11px;color:var(--mut);margin-top:2px}
.pbox.h{border-color:#2a4c7d}.pbox.h .v{color:var(--h)}.pbox.d .v{color:var(--d)}.pbox.a{border-color:#6b3a2c}.pbox.a .v{color:var(--a)}
.pbox .bar{position:absolute;left:0;bottom:0;height:3px;background:currentColor;opacity:.7}
.trend{display:grid;grid-template-columns:repeat(5,1fr);gap:9px}
.tk{background:var(--card2);border:1px solid var(--bd);border-radius:12px;padding:9px 11px}
.tk.hl{border-color:var(--warn);background:linear-gradient(180deg,#2a2412,#151a24)}
.tk .k{font-size:11px;color:var(--mut);white-space:nowrap}
.tk .v{font-size:21px;font-weight:800;font-variant-numeric:tabular-nums;margin-top:1px}
.tk.hl .v{color:var(--warn)}.tk.blue .v{color:var(--h)}
.tband{margin-top:7px}
.tzr{position:relative;height:5px}
.tz{display:flex;height:5px;border-radius:3px;overflow:hidden;background:#26364f}
.tz i{display:block;height:100%}.tz .zc{background:#2b4a72}.tz .zn{background:#23334c}.tz .zh{background:#7a5a1d}
.tzr b{position:absolute;top:-3px;width:2px;height:11px;background:#fff;border-radius:1px;transform:translateX(-1px);box-shadow:0 0 4px #000a}
.tl{display:flex;justify-content:space-between;align-items:center;margin-top:4px;font-size:10px;color:var(--mut);font-variant-numeric:tabular-nums;gap:4px}
.thr-b{font-size:10px;font-weight:700;padding:0 5px;border-radius:5px;border:1px solid var(--bd);color:var(--mut);white-space:nowrap}
.thr-b.hot{color:var(--warn);border-color:#7a5a1d;background:#2a2412}
.thr-b.cold{color:#7fb6ff;border-color:#2a4c7d;background:#0e1d33}
.thr-b.mid{color:#aab6c8;border-color:#2b3a55;background:#111c30}
.d{display:inline-block;font-size:11px;font-weight:600;padding:1px 6px;border-radius:7px;margin-top:3px;font-variant-numeric:tabular-nums;background:#0b1426;border:1px solid var(--bd)}
.d.up{color:var(--up);border-color:#1c5745}.d.dn{color:var(--dn);border-color:#63382c}.d.flat{color:var(--mut)}
.cols{display:grid;grid-template-columns:1.05fr 1fr;gap:12px}
@media(max-width:880px){.cols{grid-template-columns:1fr}.trend{grid-template-columns:repeat(2,1fr)}.pace{grid-template-columns:1fr}.prob{grid-template-columns:repeat(3,1fr)}.card h2{flex-wrap:wrap}.card h2 small{flex-basis:100%;white-space:normal}}
@media(max-width:560px){
  .wrap{padding:10px 10px calc(56px + env(safe-area-inset-bottom))}
  .top h1{font-size:17px}
  .card{padding:12px 12px;border-radius:13px}
  .score{font-size:34px}
  .team{font-size:16px}
  .score-row{gap:8px}
  .probs{gap:7px}
  .pbox{padding:8px 9px}.pbox .v{font-size:21px}.pbox .k{font-size:10.5px}
  .trend{gap:7px}.tk{padding:8px 9px}.tk .v{font-size:19px}
  .tabs{position:sticky;top:0;z-index:30;background:rgba(10,17,32,.93);-webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px);padding:7px 0;margin:0 0 10px;border-bottom:1px solid var(--bd)}
  .tab{padding:7px 10px;font-size:12px}
  .cmts{max-height:340px}
  .pk-v{font-size:21px}
  .pace-h{font-size:12px}
}
.cmts{max-height:430px;overflow-y:auto;display:flex;flex-direction:column;gap:6px}
.cmt{display:flex;gap:9px;align-items:flex-start;font-size:12.5px;padding:6px 8px;border-radius:9px;background:var(--card2);border:1px solid transparent}
.cmt .m{flex:none;min-width:44px;text-align:center;font-weight:700;color:var(--mut);font-variant-numeric:tabular-nums;font-size:12px}
.cmt .t{flex:1;overflow-wrap:anywhere;color:#d7e2f2}
.cmt.hot{border-color:#7a5a1d;background:#241d10}.cmt.hot .m{color:var(--warn)}
.cmt.hot .t{color:#fff}
.cmt.red{border-color:#7d2533;background:#261018}.cmt.red .m{color:var(--red)}
.cmt.yel{border-color:#5c4a1a;background:#1d1a10}.cmt.yel .m{color:var(--warn)}
.cmt .orig{display:block;color:var(--mut);font-size:11px;margin-top:2px;opacity:.72;line-height:1.4}
.cmt .pend{color:var(--warn);font-size:11.5px}
.cmt .tagm{display:inline-block;font-size:10.5px;padding:0 5px;border-radius:5px;margin-right:5px;background:#162440;color:var(--mut);vertical-align:1px;font-weight:600}
.stab{display:flex;flex-direction:column;gap:9px;margin-top:10px}
.strow{display:grid;grid-template-columns:46px 1fr 46px;gap:10px;align-items:center;font-size:12.5px;font-variant-numeric:tabular-nums}
.strow .l{text-align:right;font-weight:600}.strow .r{text-align:left;font-weight:600}
.strow .mid{display:flex;flex-direction:column;gap:3px;min-width:0}
.strow .lab{text-align:center;color:var(--mut);font-size:11px;white-space:nowrap;line-height:1.2}
.sbar{height:6px;border-radius:4px;background:#0b1426;border:1px solid var(--bd);display:flex;overflow:hidden}
.sbar .lh{background:var(--h);height:100%}.sbar .rh{background:var(--a);height:100%;margin-left:auto}
.posbar{display:flex;height:16px;border-radius:8px;overflow:hidden;border:1px solid var(--bd);margin-top:2px}
.posbar .lh{background:var(--h);display:flex;align-items:center;padding-left:6px;font-size:11px;font-weight:700;color:#06213f;white-space:nowrap}
.posbar .rh{background:var(--a);display:flex;align-items:center;justify-content:flex-end;padding-right:6px;font-size:11px;font-weight:700;color:#3a1206;white-space:nowrap}
.pace-h{font-size:12.5px;font-weight:700;color:#cddaf0;margin:2px 0 8px;display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.pace-h small{font-weight:400;color:var(--mut);font-size:11.5px}
.pace{display:grid;grid-template-columns:repeat(3,1fr);gap:9px}
.pk{background:var(--card2);border:1px solid var(--bd);border-radius:12px;padding:10px 12px;min-width:0}
.pk-h{display:flex;justify-content:space-between;align-items:center;gap:6px;font-size:12.5px;font-weight:600;color:#dbe6f7}
.pk-h small{font-weight:400;color:var(--mut);font-size:11px}
.pkb{font-size:10.5px;font-weight:700;padding:1px 7px;border-radius:6px;border:1px solid var(--bd);white-space:nowrap}
.pkb.ok{color:var(--ok);border-color:#1d5c44;background:#0e2a20}
.pkb.low{color:#7fb6ff;border-color:#2a4c7d;background:#0e1d33}
.pkb.warn{color:var(--warn);border-color:#7a5a1d;background:#2a2412}
.pkb.hot{color:#ff9aa8;border-color:#7d2533;background:#261018}
.pk-v{font-size:24px;font-weight:800;font-variant-numeric:tabular-nums;line-height:1.25;margin-top:3px}
.pk-v small{font-size:11px;font-weight:400;color:var(--mut);margin-left:4px}
.pk-s{font-size:11.5px;color:var(--mut);margin-top:1px}
.pk-bar{display:flex;height:8px;border-radius:5px;overflow:hidden;background:#0b1426;border:1px solid var(--bd);margin-top:8px}
.pk-bar .lh{background:var(--h);height:100%}.pk-bar .rh{background:var(--a);height:100%}
.pk-bl{display:flex;justify-content:space-between;font-size:11.5px;margin-top:4px;color:var(--mut);font-variant-numeric:tabular-nums}
.pk-bl b{font-weight:700;color:var(--tx)}.pk-bl .hl b{color:#bfdcff}.pk-bl .al b{color:#ffd0c2}
.pk-f{font-size:10.5px;color:var(--mut);margin-top:7px;line-height:1.5;opacity:.92}
.pk-sim{font-size:10.5px;color:var(--mut);margin-top:7px;line-height:1.5}
.foot{color:var(--mut);font-size:12px;line-height:1.8}
.warnbox{background:#2a2412;border:1px solid #7a5a1d;color:#f1dfae;border-radius:12px;padding:12px 14px;font-size:13px;line-height:1.7}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div><h1>滚球 <span>Live</span> · 实时分析</h1>
      <div style="color:var(--mut);font-size:12px;margin-top:2px">市场成交价 / 模型参考 · 未来 10 分钟进球与大小球概率（含增减）· 实时滚动文字直播 · 技术统计对比（含按节奏折算全场、主客条）</div></div>
    <div class="chips"><span class="chip"><span class="dot" id="conn"></span><span id="conn_txt">连接中…</span></span><span class="chip" id="chip_extra"></span></div>
  </div>
  <div class="tabs" id="tabs"></div>
  <div id="main"><div class="warnbox">正在等待数据：请确认已运行 <code>monitor.py</code>（会自动写 status.json），并且本页通过 http 服务打开（<code>python live.py --tag &lt;tag&gt; --serve</code>）。</div></div>
  <div class="card foot" id="foot"></div>
</div>
<script>
const S = {status:null, key:null, hist:{}, lastOk:0, err:null, summary:null};
const $ = id => document.getElementById(id);
const esc = s => String(s==null?'':s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const pct = (x,d=0) => (x==null||isNaN(x)) ? '—' : (x*100).toFixed(d)+'%';
const num = (x) => { if(x==null||x==='') return '—'; const n=Number(x); return isNaN(n)? String(x): (Math.abs(n-Math.round(n))<1e-9? String(Math.round(n)) : String(n)); };
function dchip(d, unit, dec){
  if(d==null||isNaN(d)) return '<span class="d flat">—</span>';
  const e=Math.abs(d)<0.05, up=d>0.05;
  const cls=e?'flat':(up?'up':'dn'); const ar=e?'•':(up?'▲':'▼');
  return `<span class="d ${cls}">${ar} ${d>0?'+':''}${Number(d).toFixed(dec==null?1:dec)}${unit||'pp'}</span>`;
}
/* 冷热判定阈值（与 shadow.py 的 P_N10_HI/LO、P_TOT_HI/LO 保持一致，不另设一套尺子） */
const THR_N10={hi:0.40,lo:0.25}, THR_TOT={hi:0.60,lo:0.40};
function thrBadge(p,t){
  if(p==null||isNaN(p)) return '<span class="thr-b">—</span>';
  if(p>=t.hi) return '<span class="thr-b hot">偏热</span>';
  if(p<=t.lo) return '<span class="thr-b cold">偏冷</span>';
  return '<span class="thr-b mid">中性</span>';
}
function thrBand(p,t){
  const lo=Math.round(t.lo*100), hi=Math.round(t.hi*100);
  const pos=(p==null||isNaN(p))?null:Math.max(0,Math.min(100,p*100));
  return `<div class="tband" title="判定区间：冷 ≤${lo}% · 中性 ${lo}–${hi}% · 热 ≥${hi}%">`
    +`<div class="tzr"><div class="tz"><i class="zc" style="width:${lo}%"></i><i class="zn" style="width:${hi-lo}%"></i><i class="zh" style="width:${100-hi}%"></i></div>`
    +(pos==null?'':`<b style="left:${pos.toFixed(1)}%"></b>`)+`</div>`
    +`<div class="tl"><span>冷≤${lo}%</span>${thrBadge(p,t)}<span>热≥${hi}%</span></div></div>`;
}
function fmtClock(iso){ if(!iso) return '—'; const m=String(iso).match(/T?(\d{2}:\d{2}:\d{2})/); return m?m[1]:String(iso).slice(11,19); }
function phaseText(m){
  if(m.state==='pre') return {min:'开球前', ph:'未开赛'};
  if(m.state==='post') return {min:"FT", ph:'已结束'};
  const mm = m.minute!=null? Number(m.minute):null;
  const ph = m.phase==='HT'?'中场':(m.phase==='2H'?'下半场':(m.phase==='1H'?'上半场':'进行中'));
  return {min: mm!=null? Math.floor(mm)+"′":"—", ph};
}

/* ---------- 场面速览：按当前节奏折算全场 + 主客拆分（大白话） ---------- */
/* 场均参考：2025-26 赛季五大联赛整季技术统计，仅作对照、不是判定标准 */
const LG_REF={E0:{zh:'英超',f:21.6,s:25.0,t:8.4},SP1:{zh:'西甲',f:25.1,s:25.0,t:8.7},
  I1:{zh:'意甲',f:25.3,s:24.6,t:8.1},D1:{zh:'德甲',f:20.9,s:26.5,t:9.5},F1:{zh:'法甲',f:24.1,s:24.8,t:8.6}};
const LG_DEF={zh:'五大联赛',f:23.4,s:25.2,t:8.7};
const BANDS_SHOTS=[[18,'很少','low'],[22,'偏少','low'],[28,'正常','ok'],[33,'活跃','warn'],[999,'很多','hot']];
const BANDS_SOT=[[4,'很少','low'],[6,'偏少','low'],[10,'正常','ok'],[13,'较多','warn'],[999,'很多','hot']];
function foulBands(mean){
  const a=Math.round(mean*0.80), b=Math.round(mean*1.12), c=Math.round(mean*1.30);
  return [[a,'很少','low'],[b,'正常','ok'],[c,'偏多','warn'],[999,'偏高','hot']];
}
function pickBand(v,bands){ for(const b of bands){ if(v<=b[0]) return b; } return bands[bands.length-1]; }
function normalRange(bands){
  const i=bands.findIndex(b=>b[1]==='正常'); if(i<0) return '—';
  const lo=i===0?0:bands[i-1][0]+1, hi=bands[i][0];
  return lo+'–'+hi;
}
function paceTile(label,k,H,A,refText,bands,mode,minute){
  const hv=parseFloat(H[k]), av=parseFloat(A[k]);
  if(isNaN(hv)&&isNaN(av)) return '';
  const h=isNaN(hv)?0:hv, a=isNaN(av)?0:av, tot=h+a;
  let proj, unit, sub;
  if(mode==='post'){ proj=Math.round(tot); unit='次 · 全场'; sub='全场结束（含补时）'; }
  else{
    const el=Math.min(Math.max(minute,1),90);
    proj=Math.round(tot/el*90); unit='次 · 折满全场';
    sub=`现在 ${num(tot)} 次（已踢 ${Math.floor(minute)}′）`+(minute<10?' · 刚开场，折算跳动大':'');
  }
  const bd=pickBand(proj,bands);
  const hp=tot>0?h/tot*100:50, ap=tot>0?a/tot*100:50;
  return `<div class="pk">
    <div class="pk-h"><span>${label} <small>双方合计</small></span><span class="pkb ${bd[2]}">${bd[1]}</span></div>
    <div class="pk-v">${proj}<small>${unit}</small></div>
    <div class="pk-s">${sub}</div>
    <div class="pk-bar"><i class="lh" style="width:${hp}%"></i><i class="rh" style="width:${ap}%"></i></div>
    <div class="pk-bl"><span class="hl">主 <b>${num(h)}</b></span><span class="al">客 <b>${num(a)}</b></span></div>
    <div class="pk-f">${refText} · 正常大约 ${normalRange(bands)} 次</div>
  </div>`;
}
function paceBlock(m,H,A){
  if(m.state==='pre') return '';
  const lg=LG_REF[m.league]||LG_DEF;
  const min=m.minute!=null?Number(m.minute):0;
  const mode=m.state==='post'?'post':'in';
  const tiles=paceTile('犯规','foulsCommitted',H,A,`${lg.zh}本季场均 ${lg.f.toFixed(1)} 次`,foulBands(lg.f),mode,min)
    +paceTile('射门','totalShots',H,A,`${lg.zh}本季场均 ${lg.s.toFixed(1)} 次`,BANDS_SHOTS,mode,min)
    +paceTile('射正','shotsOnTarget',H,A,`${lg.zh}本季场均 ${lg.t.toFixed(1)} 次`,BANDS_SOT,mode,min);
  if(!tiles) return '';
  const title=mode==='post'?'本场最终场面':'按现在的节奏，踢满全场大概会是…';
  const tip=mode==='post'?'看的是整场实际数，不是折算':'算法：现在累计 ÷ 已踢分钟 × 90，只是按当前节奏的估算，不是预测';
  const simNote=m.stats_sim?`<div class="pk-sim">回放演示：技术统计是按终场数 × 已踢时间模拟出来的（不是真实逐分钟统计）</div>`:'';
  return `<div style="margin-bottom:12px"><div class="pace-h">${title}<small>${tip}</small></div><div class="pace">${tiles}</div>${simNote}</div>`;
}

/* ---------- 提前预警 / 组合参考（研究性，只提示不改概率） ---------- */
function ewComboCard(m){
  const ew=m.early_warning, cb=m.odds_combo;
  if(!ew && !cb) return '';
  const LBL={home:'主胜',draw:'平局',away:'客胜'};
  const mk=v=>v?'<span style="color:var(--ok)">✓</span>':'<span style="color:var(--mut)">✗</span>';
  let h=`<div class="card"><h2>提前预警 · 组合参考 <small>研究性提示，不改模型概率，不构成投注建议</small></h2>`;
  if(ew){
    const c=ew.cond||{}, th=ew.thresholds||{}, win=th.minute_window||[60,70], act=!!ew.triggered;
    h+=`<div class="warnbox" style="${act?'border-color:var(--warn)':''}">${act?esc(ew.message||'⚡ 提前预警：可博大3.5！'):'当前未触发提前预警'}
      <span style="color:var(--mut);font-size:11.5px"> · 四项全满足才触发：${win[0]}–${win[1]}′ · 总进球≤2 · 剩余λ≥${Number(th.rem_lam!=null?th.rem_lam:2).toFixed(1)} · P(大3.5)&gt;${Math.round((th.p_big35!=null?th.p_big35:0.65)*100)}%</span></div>
      <div class="trend" style="grid-template-columns:repeat(4,1fr);margin-top:8px">
        <div class="tk"><div class="k">比赛分钟 ${mk(c.in_window)}</div><div class="v">${ew.minute!=null?Number(ew.minute).toFixed(0)+'′':'—'}</div></div>
        <div class="tk"><div class="k">已进球 ${mk(c.goals_lt_2_5)}</div><div class="v">${ew.g!=null?ew.g:'—'}</div></div>
        <div class="tk"><div class="k">剩余 λ ${mk(c.rem_lam_ge_2)}</div><div class="v">${ew.rem_lam!=null?Number(ew.rem_lam).toFixed(2):'—'}</div></div>
        <div class="tk ${act?'hl':''}"><div class="k">P(大 3.5) ${mk(c.p_big35_gt_0_65)}</div><div class="v">${pct(ew.p_big35)}</div></div>
      </div>`;
  }
  if(cb){
    const st=cb.stakes||{};
    const osrc = cb.odds_source==='pinnacle' ? 'Pinnacle 1X2 实盘赔率（延迟 30 秒）' : 'Polymarket 1X2 中间价';
    h+=`<div style="margin-top:12px;font-size:11.5px;color:var(--mut);font-weight:600;letter-spacing:.3px">组合参考（模型概率 vs ${osrc} · 示例预算 ${cb.budget!=null?Number(cb.budget).toFixed(0):500} 元）</div>`;
    if(cb.available){
      const parts=Object.keys(st).map(b=>`<span class="chip">${esc(LBL[b]||b)} <b>${Number(st[b]).toFixed(2)} 元</b></span>`).join(' ');
      const ev=Number(cb.expected_value||0);
      h+=`<div style="margin-top:6px">${parts}</div>
        <div style="color:var(--mut);font-size:12px;margin-top:6px">合计下注 <b style="color:var(--tx)">${Number(cb.total_stake||0).toFixed(2)} 元</b> · 净期望值 <b style="color:${ev>=0?'var(--ok)':'var(--dn)'}">${ev.toFixed(2)} 元</b> · 标准差 ±${Number(cb.std||0).toFixed(2)} 元${cb.scaled?' · 已按总预算等比缩放':''}</div>
        <div style="color:var(--mut);font-size:12px;margin-top:4px">${esc(cb.strategy||'')}</div>`;
    } else {
      h+=`<div class="warnbox" style="margin-top:6px">${esc(cb.reason||'无正期望结果（凯利≤0，不下注）')}</div>`;
    }
    h+=`<div style="color:var(--mut);font-size:11px;margin-top:6px;line-height:1.6">${esc(cb.note||'')}</div>`;
  }
  return h+`</div>`;
}

/* ---------- Pinnacle 实时赔率对照（PinnFeed 免费档 · 延迟 30 秒 · 仅主线；只展示不改概率） ---------- */
function pinnacleCard(m){
  const pn=m.pinnacle; if(!pn||!pn.available) return '';
  const ml=pn.moneyline||{}, tt=pn.total||{}, sp=pn.spread||{};
  const pc=v=>v==null?'—':(Number(v)*100).toFixed(1)+'%';
  const pr=v=>v==null?'—':Number(v).toFixed(2);
  const sgn=v=>v==null?'—':((v>=0?'+':'')+Number(v).toFixed(1));
  const KS=['home','draw','away'], LBL={home:'主胜',draw:'平局',away:'客胜'};
  const mp=pn.model_p||[], fp=pn.fair_p||[], vs=pn.vs_model_pp||[];
  let h=`<div class="card"><h2>Pinnacle 实时赔率 <small>PinnFeed 免费档 · 延迟 30 秒 · 仅主线 · 只作市场对照（模型 vs 市场），不改模型概率</small></h2>`;
  if(ml.home && ml.draw && ml.away){
    h+=`<div class="trend" style="grid-template-columns:repeat(3,1fr)">`+KS.map((k,i)=>{
      const o=ml[k]||{};
      return `<div class="tk"><div class="k">${LBL[k]} · 市场去水</div><div class="v">${pc(o.fair_prob)}</div>
        <div style="color:var(--mut);font-size:11.5px">赔率 ${pr(o.price)} · 去水价 ${pr(o.fair)}${mp[i]!=null?` · 模型 ${Number(mp[i]).toFixed(1)}%`:''}${vs[i]!=null?`（${sgn(vs[i])}pp）`:''}</div></div>`;
    }).join('')+`</div>`;
  } else {
    h+=`<div class="warnbox">已配对到 Pinnacle 事件，但本快照无 1X2 主线（可能已封盘/中场）。</div>`;
  }
  const bits=[];
  if(tt.over && tt.under) bits.push(`大小球主线 <b style="color:var(--tx)">${tt.line}</b>：大 ${pr(tt.over.price)} / 小 ${pr(tt.under.price)}（去水 大 ${pc(tt.over.fair_prob)}）`);
  if(sp.home && sp.away){
    const hp=sp.home.points, ap=sp.away.points;
    bits.push(`让球主线：主 ${hp>0?'+':''}${hp} @ ${pr(sp.home.price)} / 客 ${ap>0?'+':''}${ap} @ ${pr(sp.away.price)}（去水 主 ${pc(sp.home.fair_prob)}）`);
  }
  if(ml.margin!=null) bits.push(`1X2 抽水 ${(ml.margin*100).toFixed(2)}%`);
  if(bits.length) h+=`<div style="color:var(--mut);font-size:12px;margin-top:8px;line-height:1.7">${bits.join('　｜　')}</div>`;
  h+=`<div style="color:var(--mut);font-size:11px;margin-top:5px">数据：pinnfeed.io（Pinnacle）· 抓取 ${esc(pn.fetched_at||'—')} CST · 免费档延迟 ${pn.delay_s||30} 秒；仅主线（无 2.5/3.5 双线报价）。±pp = 模型概率 − 市场去水概率。</div>`;
  return h+`</div>`;
}

/* ---------- 渲染 ---------- */
function renderTabs(st){
  const ks = Object.keys(st.matches||{});
  if(!S.key || !ks.includes(S.key)) S.key = ks[0];
  $('tabs').innerHTML = ks.map(k=>{ const m=st.matches[k]; const sc=(m.score||[0,0]).join('-');
    return `<div class="tab ${k===S.key?'on':''}" data-k="${esc(k)}"><span>${esc(m.league_zh||m.league)}</span><span>${esc(m.home_zh||m.home)}</span><span class="sc">${sc}</span><span>${esc(m.away_zh||m.away)}</span></div>`; }).join('');
  document.querySelectorAll('.tab').forEach(el=>el.onclick=()=>{ S.key=el.dataset.k; render(); });
}
function render(){
  const st=S.status; if(!st) return;
  renderTabs(st);
  const m=(st.matches||{})[S.key]; if(!m) return;
  const tr=m.trend||{}; const tt=tr.totals||{}; const dl=tr.delta||{};
  const p=m.market&&m.market.p; const mp=(m.model&&m.model.p)||null;
  const pm=(S.summary&&S.summary.matches&&S.summary.matches[S.key]&&S.summary.matches[S.key].pre_match)||null;
  const pc=phaseText(m);
  const stt=m.stats||{}; const H=stt.home||{}, A=stt.away||{};
  const cm=(m.commentary||[]).slice().reverse();
  const evs=(m.events||[]);
  let html = `
  <div class="card">
    <div class="hero-meta">
      <div class="chips"><span class="chip"><b>${esc(m.league_zh||m.league)}</b></span>
        <span class="chip">开球 ${esc(m.kickoff_cst||'')} CST</span>
        ${m.detail?`<span class="chip">${esc(m.detail)}</span>`:''}
        ${st.finalized?'<span class="chip">已归档</span>':''}</div>
      <div class="chips"><span class="chip">盘口 ${esc(fmtClock(m.updated_at))} · 文字 ${esc(fmtClock(m.live_updated_at))}</span></div>
    </div>
    <div class="score-row">
      <div class="team home">${esc(m.home_zh||m.home)}<small>${esc(m.home)}</small></div>
      <div class="minbox"><div class="min">${esc(pc.min)}</div><div class="ph">${esc(pc.ph)}</div></div>
      <div class="score">${(m.score||[0,0])[0]}<i>:</i>${(m.score||[0,0])[1]}</div>
      <div class="team away">${esc(m.away_zh||m.away)}<small>${esc(m.away)}</small></div>
    </div>
    <div class="probs">
      <div class="pbox h"><div class="k">主胜 · 市场</div><div class="v">${pct(p&&p[0],1)}</div>
        <div class="s">模型 ${pct(mp&&mp[0],1)}</div><div class="bar" style="width:${p?p[0]*100:0}%"></div></div>
      <div class="pbox d"><div class="k">平局 · 市场</div><div class="v">${pct(p&&p[1],1)}</div>
        <div class="s">模型 ${pct(mp&&mp[1],1)}</div><div class="bar" style="width:${p?p[1]*100:0}%;background:#8ea3c2"></div></div>
      <div class="pbox a"><div class="k">客胜 · 市场</div><div class="v">${pct(p&&p[2],1)}</div>
        <div class="s">模型 ${pct(mp&&mp[2],1)}</div><div class="bar" style="width:${p?p[2]*100:0}%"></div></div>
    </div>
    <div style="color:var(--mut);font-size:12px;margin-top:8px">${pm?`赛前市场 ${pct(pm.p_market&&pm.p_market[0],1)} / ${pct(pm.p_market&&pm.p_market[1],1)} / ${pct(pm.p_market&&pm.p_market[2],1)}${pm.p_prod_ref?` · 生产参考 ${pct(pm.p_prod_ref[0],1)} / ${pct(pm.p_prod_ref[1],1)} / ${pct(pm.p_prod_ref[2],1)}`:''}`:'概率为三向盘口中间价归一化；模型为独立泊松（仅参考）'}</div>
    ${m.red&&(m.red.home||m.red.away)?`<div style="color:var(--warn);font-size:12px;margin-top:5px">红牌已计入模型：${m.red.home?`主队 ${m.red.home} 张 `:''}${m.red.away?`客队 ${m.red.away} 张`:''}（红牌方剩余 λ×0.35、对手×1.67，B 集 500 场历史估计；概率已按少打一人调整）</div>`:''}
  </div>

  <div class="card">
    <h2>趋势提示 <small>概率与「较上一快照（约 10 秒前）」增减 · 冷热阈值带（next10 热≥40%/冷≤25%；大小球 热≥60%/冷≤40%）· 88′ 后不再算未来 10 分钟</small></h2>
    ${tr.next10_goal_prob==null && tt.over25==null ? `<div class="warnbox">${m.state==='pre'?'开球后才开始计算趋势概率。':'本快照无趋势（比赛已进入 88′ 之后或数据缺失）。'}</div>` : `
    <div class="trend">
      <div class="tk hl"><div class="k">未来 10 分钟再进 1 球</div><div class="v">${pct(tr.next10_goal_prob)}</div>${dchip(dl.next10_pp,'pp')}${thrBand(tr.next10_goal_prob,THR_N10)}</div>
      <div class="tk"><div class="k">大 1.5 球</div><div class="v">${pct(tt.over15)}</div>${dchip(dl.over15_pp,'pp')}${thrBand(tt.over15,THR_TOT)}</div>
      <div class="tk blue"><div class="k">大 2.5 球</div><div class="v">${pct(tt.over25)}</div>${dchip(dl.over25_pp,'pp')}${thrBand(tt.over25,THR_TOT)}</div>
      <div class="tk"><div class="k">大 3.5 球</div><div class="v">${pct(tt.over35)}</div>${dchip(dl.over35_pp,'pp')}${thrBand(tt.over35,THR_TOT)}</div>
      <div class="tk"><div class="k">预期终场总进球</div><div class="v">${tt.exp_final_total==null?'—':Number(tt.exp_final_total).toFixed(2)}</div>${dchip(dl.exp,' 球',2)}</div>
    </div>
    <div style="color:var(--mut);font-size:12px;margin-top:8px">${dl.prev_ts?`对比基准：${esc(fmtClock(dl.prev_ts))}（${dl.prev_minute!=null?Number(dl.prev_minute).toFixed(0)+"′":""}）的快照`:'首个滚球快照，暂无增减'}</div>
    <div style="color:var(--mut);font-size:11.5px;margin-top:5px">阈值带：蓝=偏冷区 · 灰=中性区 · 黄=偏热区，白线=当前值。大 1.5 常年高于 60% 热线上，该线区分度弱，重点看大 2.5 与 next10。</div>`}
  </div>

  ${pinnacleCard(m)}
  ${ewComboCard(m)}

  <div class="cols">
    <div class="card">
      <h2>实时滚动信息 <small>文字直播英文原文（界面中文；较现场约 10–30 秒）</small></h2>
      <div class="cmts" id="cmts">${cm.length? cm.map(c=>{
        const tx=String(c.text||''); const ty=String(c.type||'').toLowerCase();
        const goal=c.goal||ty.indexOf('goal')===0||(/^\s*Goal\b/i.test(tx)&&!/missed|saved|blocked/i.test(tx));
        const red=c.red||ty==='red-card'||/red card|second yellow/i.test(tx);
        const yel=c.yellow||ty==='yellow-card'||/is shown the yellow card/i.test(tx);
        const tag=goal?'<span class="tagm">进球</span>':(red?'<span class="tagm">红牌</span>':(yel?'<span class="tagm">黄牌</span>':''));
        return `<div class="cmt ${red?'red':(goal?'hot':(yel?'yel':''))}"><div class="m">${esc(c.minute||'—')}</div><div class="t">${tag}${esc(tx)}</div></div>`;
      }).join('') : `<div class="cmt"><div class="m">—</div><div class="t">暂无文字直播（开球后才会有）</div></div>`}</div>
      ${evs.length?`<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap">${evs.slice(-6).map(e=>`<span class="chip" style="${e.red?'border-color:#7d2533;color:#ff9aa8':(e.goal?'border-color:#7a5a1d;color:#f5d489':'')}">${e.goal?'⚽':(e.red?'🟥':'•')} ${esc(e.minute||'')} ${esc(e.team||'')} ${e.home}-${e.away}</span>`).join('')}</div>`:''}
    </div>
    <div class="card">
      <h2>场上情况对比 <small>技术统计 · 主队（蓝）vs 客队（橙）</small></h2>
      ${(H.totalShots==null && A.totalShots==null) ? `<div class="warnbox">暂无技术统计（开球后才会有）。</div>` : (()=>{
        const rows=[['控球率','possessionPct','%'],['射门','totalShots',''],['射正','shotsOnTarget',''],['角球','wonCorners',''],
          ['犯规','foulsCommitted',''],['越位','offsides',''],['黄牌','yellowCards',''],['红牌','redCards',''],['扑救','saves','']];
        const homes=num(H.possessionPct), aways=num(A.possessionPct);
        const hv=parseFloat(H.possessionPct), av=parseFloat(A.possessionPct);
        let out=paceBlock(m,H,A)+`<div style="color:var(--mut);font-size:11.5px;font-weight:600;letter-spacing:.3px;margin:0 0 6px">全部技术统计（主 vs 客）</div>`;
        out+=`<div class="posbar"><div class="lh" style="width:${isNaN(hv)||isNaN(av)?50:(hv/(hv+av)*100)}%">主 ${H.possessionPct!=null?H.possessionPct+'%':'—'}</div><div class="rh" style="width:${isNaN(hv)||isNaN(av)?50:(av/(hv+av)*100)}%">客 ${A.possessionPct!=null?A.possessionPct+'%':'—'}</div></div>`;
        out+='<div class="stab">';
        for(const [lab,k,su] of rows.slice(1)){
          const a=parseFloat(H[k]), b=parseFloat(A[k]); const tot=(isNaN(a)?0:a)+(isNaN(b)?0:b);
          const ap=isNaN(a)?0:(tot>0?a/tot*100:50), bp=isNaN(b)?0:(tot>0?b/tot*100:50);
          out+=`<div class="strow"><span class="l">${H[k]!=null?num(H[k])+su:'—'}</span><div class="mid"><div class="lab">${lab}</div><div class="sbar"><i class="lh" style="width:${ap}%"></i><i class="rh" style="width:${bp}%"></i></div></div><span class="r">${A[k]!=null?num(A[k])+su:'—'}</span></div>`; }
        out+='</div>';
        const pa=H.accuratePasses!=null?`主 ${H.accuratePasses}/${H.totalPasses}`:'', pb=A.accuratePasses!=null?`客 ${A.accuratePasses}/${A.totalPasses}`:'';
        if(pa||pb) out+=`<div style="color:var(--mut);font-size:12px;margin-top:8px">传球成功：${pa} · ${pb}</div>`;
        return out;
      })()}
    </div>
  </div>

  <div class="card">
    <h2>概率滚动曲线 <small>本页打开后累积（每 5 秒查一次 status.json）</small></h2>
    <div class="chips" style="margin-bottom:6px">
      <span class="chip" style="color:#4f9cff">市场 主胜</span><span class="chip" style="color:#aab6c8">市场 平局</span><span class="chip" style="color:#ff7a59">市场 客胜</span>
      <span class="chip" style="color:#f5c451">未来10分钟进球</span><span class="chip" style="color:#7fd4ff">大2.5球</span></div>
    <canvas id="cv" height="260" style="width:100%;display:block"></canvas>
  </div>`;
  $('main').innerHTML = html;
  drawChart();
}

/* ---------- 曲线 ---------- */
function drawChart(){
  const cv=$('cv'); if(!cv) return;
  const dpr=Math.max(1,Math.min(2,window.devicePixelRatio||1));
  const w=cv.parentElement.clientWidth||800, h=cv.height/dpr||260;
  cv.width=Math.round(w*dpr); cv.height=Math.round(h*dpr); cv.style.height=h+'px';
  const ctx=cv.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0);
  const arr=(S.hist[S.key]||[]);
  const pad={l:40,r:10,t:12,b:22};
  ctx.clearRect(0,0,w,h);
  ctx.strokeStyle='#1c2a44'; ctx.lineWidth=1; ctx.fillStyle='#8ea3c2'; ctx.font='11px system-ui';
  ctx.textAlign='right'; ctx.textBaseline='middle';
  for(const p of [0,0.25,0.5,0.75,1]){ const y=pad.t+(1-p)*(h-pad.t-pad.b); ctx.beginPath(); ctx.moveTo(pad.l,y); ctx.lineTo(w-pad.r,y); ctx.stroke(); ctx.fillText((p*100)+'%', pad.l-5, y); }
  if(arr.length<2){ ctx.textAlign='center'; ctx.fillText('等待更多快照（≥2 个点后开始画线）', w/2, h/2); return; }
  const X=i=>pad.l+i/(arr.length-1)*(w-pad.l-pad.r), Y=v=>pad.t+(1-Math.max(0,Math.min(1,v)))*(h-pad.t-pad.b);
  const lines=[['mh','#4f9cff'],['md','#aab6c8'],['ma','#ff7a59'],['n10','#f5c451'],['o25','#7fd4ff']];
  for(const [k,col] of lines){
    ctx.strokeStyle=col; ctx.lineWidth=k==='n10'?2.2:1.6; ctx.beginPath(); let pen=false;
    arr.forEach((r,i)=>{ const v=r[k]; if(v==null||isNaN(v)){pen=false;return;} const x=X(i), y=Y(v); pen?ctx.lineTo(x,y):ctx.moveTo(x,y); pen=true; });
    ctx.stroke();
  }
  ctx.textAlign='left'; ctx.textBaseline='top'; ctx.fillStyle='#8ea3c2';
  ctx.fillText('最新 '+arr[arr.length-1].t, pad.l+2, h-pad.b+4);
}

/* ---------- 轮询 ---------- */
async function loadSummary(){
  try{ const r=await fetch('summary.json?t='+Date.now(),{cache:'no-store'}); if(r.ok){ S.summary=await r.json(); } }catch(e){}
}
async function tick(){
  try{
    const r=await fetch('status.json?t='+Date.now(), {cache:'no-store'});
    if(!r.ok) throw new Error('HTTP '+r.status);
    const st=await r.json();
    S.status=st; S.lastOk=Date.now(); S.err=null;
    // 累积历史
    for(const k of Object.keys(st.matches||{})){
      const m=st.matches[k]; const tr=m.trend||{}; const tt=tr.totals||{}; const p=(m.market&&m.market.p)||null;
      const rec={t:fmtClock(m.updated_at).slice(0,5), mh:p?p[0]:null, md:p?p[1]:null, ma:p?p[2]:null,
                 n10:tr.next10_goal_prob!=null?tr.next10_goal_prob:null, o25:tt.over25!=null?tt.over25:null};
      const h=S.hist[k]||(S.hist[k]=[]);
      const last=h[h.length-1];
      if(!last || last.mh!==rec.mh || last.md!==rec.md || last.ma!==rec.ma || last.n10!==rec.n10 || last.o25!==rec.o25 || last.t!==rec.t){
        h.push(rec); if(h.length>400) h.shift();
      }
    }
    const age=(Date.now()-S.lastOk)/1000;
    $('conn').className='dot '+(age<25?'ok':'bad');
    $('conn_txt').textContent = '实时 · 更新于 '+fmtClock(st.updated_at)+(st.finalized?' · 已归档':'');
    $('chip_extra').innerHTML = `场次 <b>${Object.keys(st.matches||{}).length}</b>`;
    render();
  }catch(e){
    S.err=String(e); const age=(Date.now()-S.lastOk)/1000;
    $('conn').className='dot '+(S.status&&age<40?'ok':'bad');
    $('conn_txt').textContent = S.status ? '连接中断，显示上次数据' : '无法读取 status.json';
  }
}
window.addEventListener('resize', ()=>{ clearTimeout(window.__rt); window.__rt=setTimeout(drawChart,150); });
$('foot').innerHTML = `趋势概率：未来 10 分钟进球 = 512 场历史基准率（时间块 × 比分状态，平滑）；大小球 = 泊松剩余时间 ×1.22 校准。<b>增减</b> = 与约 10 秒前上一快照的差值（pp）。<br>
<b>冷热阈值</b>：next10 热≥40% / 冷≤25%；大小球 热≥60% / 冷≤40%（阈值带：蓝=冷区、灰=中性、黄=热区，白线=当前值；仅标概率强度，不是投注信号）。<br>
<b>场面折算</b>：按“现在累计 ÷ 已踢分钟 × 90”估算踢满全场的数（用比赛时钟，扣中场休息），只是按当前节奏的参照、不是预测。<br>
档位对照 2025-26 赛季五大联赛整季场均（射门 25.2 / 射正 8.7 / 犯规 23.4 次；犯规按各联赛自己均值分档），仅作描述、不是判定标准；犯规多≠进球少，射门多≠一定进。<br>
<b>提前预警</b>：60–70′ 且总进球≤2、剩余 λ≥2.0、P(大 3.5)&gt;65% 时提示，阈值未做历史回测、只作提示不改概率。<b>组合参考</b>：凯利公式按模型概率 vs 盘口 1X2 赔率（有 Pinnacle 实盘赔率时优先用它，拿不到退回 Polymarket 中间价）算示例注额，不累计实盘、不构成投注建议。<b>Pinnacle 实时赔率</b>：PinnFeed 免费档（REST、延迟 30 秒、仅主线）；只作市场对照，不改模型概率。<br>
模型为独立泊松参考线（回测不优于市场）；本页只读，不构成投注建议。`;
loadSummary().then(()=>{ tick(); setInterval(tick, 4000); });
if('serviceWorker' in navigator){ window.addEventListener('load', ()=>{ navigator.serviceWorker.register('/sw.js').catch(()=>{}); }); }
</script>
</body>
</html>
"""


def build(tag=None):
    if not tag:
        # 找最新目录
        cands = [d for d in DATA.iterdir() if d.is_dir()]
        cands.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        tag = cands[0].name if cands else time.strftime("%Y%m%d")
    d = DATA / tag
    d.mkdir(parents=True, exist_ok=True)
    out = d / "live.html"
    out.write_text(HTML, encoding="utf-8")
    return out


def serve(folder, port=8765):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
    with socket.socket() as s:
        s.bind(("127.0.0.1", port)); s.close()
    print("直播页: http://127.0.0.1:%d/live.html  (Ctrl+C 停止)" % port)
    try:
        http.server.ThreadingHTTPServer(("127.0.0.1", port), handler).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default=None)
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    out = build(a.tag)
    print("live:", out)
    if a.serve:
        serve(out.parent, a.port)
