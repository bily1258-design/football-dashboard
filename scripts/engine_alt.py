#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""engine_alt.py — 市价第二意见（样板页阈值引擎的后端口径）

来源：用户样板页《赛事推演_响应式正式版》predict() 的判定链，原样搬到后端：
  ① 起跑线 λh=1.40 / λa=1.15（中性）
  ② 近 5 场场均净胜球修正：λ += 0.22 × clamp(form_gd, -2, 2)（主客各一次）
  ③ 三项欧赔去水得 q = P(主胜 | 主客二择)，λ 按 0.75 + 0.5q 缩放（主客各一次）
  ④ 泊松 0..11 网格算 coverProb(λ, hc) 与中性基线 coverProb(1.40, 1.15, hc) 的差 delta
  ⑤ |delta| ≥ 阈值判方向，否则观望；阈值：竞足 4.5pt，北单/胜负过关 5.0pt

影子比对结论（results.json 10076 场，scripts 外临时脚本 engine_alt_shadow2.py 可复跑）：
  · 无盘口(hc=0) 三向口径：本引擎 80.2%，同批后端 76.2% —— 有增量，可用于「不让球」方向
  · 带实际盘口口径：本引擎 59.5%，后端 63.2% —— 无增量，故**不进让球频道的方向/星级**
  · hc=0 同向子集命中 81.7%，分歧子集仅 45.3% → 分歧是反向指标，只能减星不能加权

因此本模块只做一件事：给「不让球」方向提供第二意见，并给出星级调整
  同向 → +1 星；分歧 → -1 星（用户定稿：分歧不提示、不告警、不加权）；观望/后端平局 → 不动
所有判定都在后端完成，前端只显示最终 star 与 alt 字段。
"""
import math

LH0, LA0 = 1.40, 1.15
FORM_W = 0.22
FORM_CLIP = 2.0
MG_JZ = 0.045   # 竞足(不让球)阈值
MG_BD = 0.050   # 北单 / 胜负过关阈值

_GRID = 12


def _pois(k, lam):
    v = math.exp(-lam)
    for i in range(1, k + 1):
        v *= lam / i
    return v


def _clip(x, lo, hi):
    return lo if x < lo else (hi if x > hi else x)


def cover_prob(lh, la, hc=0.0):
    """主队让球 hc 后赢盘概率（hc=0 即主胜）。"""
    pi = [_pois(i, lh) for i in range(_GRID)]
    pj = [_pois(j, la) for j in range(_GRID)]
    p = 0.0
    for i in range(_GRID):
        a = pi[i]
        for j in range(_GRID):
            if i + hc - j > 0:
                p += a * pj[j]
    return _clip(p, 0.02, 0.98)


def cover3(lh, la, hc=0.0):
    """让球盘三向概率 (主赢盘, 走盘, 客赢盘); hc=主队让球数(负=让球, 正=受让)。

    走盘只在整数/整球盘出现(半球盘恒 0)。用于 HKJC 独立频道。
    """
    pi = [_pois(i, lh) for i in range(_GRID)]
    pj = [_pois(j, la) for j in range(_GRID)]
    ph = pp = pa = 0.0
    for i in range(_GRID):
        a = pi[i]
        for j in range(_GRID):
            d = i + hc - j
            if d > 0:
                ph += a * pj[j]
            elif d < 0:
                pa += a * pj[j]
            else:
                pp += a * pj[j]
    s = ph + pp + pa
    if s <= 0:
        return 0.02, 0.02, 0.96
    return (_clip(ph / s, 0.01, 0.98), _clip(pp / s, 0.0, 0.98),
            _clip(pa / s, 0.01, 0.98))


def implied_q(odds_win, odds_draw, odds_loss):
    """欧赔去水后的主客二择概率 P(主); 赔率缺失返回 None。"""
    try:
        oh = float(odds_win)
        oa = float(odds_loss)
    except (TypeError, ValueError):
        return None
    if oh <= 1 or oa <= 1:
        return None
    ih, ia = 1.0 / oh, 1.0 / oa
    try:
        od = float(odds_draw)
    except (TypeError, ValueError):
        od = 0.0
    if od > 1:
        s = ih + 1.0 / od + ia
        ph, pa = ih / s, ia / s
        return ph / (ph + pa)
    return ih / (ih + ia)


def build_lambdas(m):
    """从一场比赛记录构建 (λh, λa, q)；赔率缺失返回 None。"""
    q = implied_q(m.get('odds_win'), m.get('odds_draw'), m.get('odds_loss'))
    if q is None:
        return None
    lh, la = LH0, LA0
    lh += FORM_W * _clip(float(m.get('home_form_gd') or 0), -FORM_CLIP, FORM_CLIP)
    la += FORM_W * _clip(float(m.get('away_form_gd') or 0), -FORM_CLIP, FORM_CLIP)
    lh *= 0.75 + 0.5 * q
    la *= 0.75 + 0.5 * (1.0 - q)
    return lh, la, q


def alt_call(m, mg=MG_JZ, hc=0.0):
    """市价第二意见：{'d': '主'|'客'|None, 'p': 覆盖概率, 'delta': 差, 'star': 1..5}"""
    b = build_lambdas(m)
    if not b:
        return None
    lh, la, _q = b
    p = cover_prob(lh, la, hc)
    delta = p - cover_prob(LH0, LA0, hc)
    d = '主' if delta >= mg else ('客' if delta <= -mg else None)
    gap = abs(delta)
    star = 5 if gap >= 0.12 else 4 if gap >= 0.08 else 3 if gap >= 0.05 else 2 if gap >= 0.025 else 1
    return {'d': d, 'p': round(p, 3), 'delta': round(delta, 4), 'star': star}


def merge_star(star, alt_d, back_d, lo=1):
    """同向 +1 星，分歧 -1 星（不提示、不加权），其余不动。返回 (新星, 调整值)。

    只在方向明确为 主/客 时生效；后端给 走/平 时市价无对应，视为不参与。
    影子证据（results.json）：
      竞足 同向 68.8% / 分歧 15.1%；北单 同向 60.9% / 分歧 45.2%；
      胜负过关 同向 72.6% / 分歧 56.8%（三者分歧全部低于各自基准）
    """
    if not alt_d or back_d not in ('主', '客'):
        return star, 0
    adj = 1 if alt_d == back_d else -1
    return max(lo, min(5, star + adj)), adj
