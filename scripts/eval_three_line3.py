#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三线自洽检测 v2 —— 用 500.com 竞彩 XML 的同一家公司三条线

对每场、每家博彩公司(bet365 / am澳门 / hg皇冠):
  L1 欧赔 1X2  → 去水 → 反解 Dixon-Coles (lam_h, lam_a) → T1=lam_h+lam_a, S1=lam_h-lam_a
  L2 亚盘      → 去水水位 → 固定 T1, 反解隐含 S_ah  → div_ah = S_ah - S1   (净胜球空间, 球)
  L3 大小球    → 去水水位 → 固定 S1, 反解隐含 T_ou  → div_ou = T_ou - T1   (总进球空间, 球)

三条线若自洽, div_ah ≈ div_ou ≈ 0(仅剩水位取整噪声)。
检验: |div| 大的场次, 热门是否真的更容易翻车? 分箱 + 60/40 时间切分 + ROI。

输出 data/cache/three_line3.json  (极小, 便于读回)
用法: python3 scripts/eval_three_line3.py [--books bet365,am,hg] [--dump]
"""
import argparse
import json
import math
import os
from collections import defaultdict
from datetime import date

import numpy as np
from scipy.optimize import least_squares, brentq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'data', 'odds500_three.jsonl')
OUT = os.path.join(ROOT, 'data', 'cache', 'three_line3.json')
ROWS_OUT = os.path.join(ROOT, 'data', 'cache', 'three_line3_rows.json')

RHO = -0.05
NMAX = 11
_I = np.arange(NMAX)
_FACT = np.array([math.factorial(i) for i in range(NMAX)], dtype=float)

CN = {'平手': 0.0, '半球': 0.5, '一球': 1.0, '球半': 1.5, '两球': 2.0,
      '两球半': 2.5, '三球': 3.0, '三球半': 3.5, '四球': 4.0, '四球半': 4.5,
      '五球': 5.0}


def parse_handicap(txt):
    """'受半球/一球' -> -0.75 ; '平手/半球' -> +0.25 ; None if unparsable"""
    if not txt:
        return None
    t = txt.strip()
    sign = 1.0
    if t.startswith('受'):
        sign, t = -1.0, t[1:]
    parts = [p for p in t.replace('受', '').split('/') if p]
    vals = []
    for p in parts:
        if p in CN:
            vals.append(CN[p])
        else:
            return None
    if not vals:
        return None
    return sign * sum(vals) / len(vals)


def parse_ou_line(txt):
    try:
        return float(txt)
    except (TypeError, ValueError):
        pass
    parts = [p for p in str(txt).split('/') if p]
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        return None
    return sum(vals) / len(vals) if vals else None


def _pois(k, lam):
    return math.exp(-lam) * lam ** k / _FACT[k]


def score_matrix(lh, la):
    ph = np.array([_pois(k, lh) for k in range(NMAX)])
    pa = np.array([_pois(k, la) for k in range(NMAX)])
    M = np.outer(ph, pa)
    # Dixon-Coles 低比分修正
    M[0, 0] *= 1 - lh * la * RHO
    M[0, 1] *= 1 + lh * RHO
    M[1, 0] *= 1 + la * RHO
    M[1, 1] *= 1 - RHO
    s = M.sum()
    return M / s if s > 0 else M


def tri_probs(lh, la):
    M = score_matrix(lh, la)
    i = np.arange(NMAX)[:, None]
    j = np.arange(NMAX)[None, :]
    return float(M[i > j].sum()), float(M[i == j].sum()), float(M[i < j].sum())


def devig(odds):
    inv = [1.0 / o for o in odds]
    s = sum(inv)
    return [x / s for x in inv]


def fit_1x2(ph, pd, pa):
    def res(v):
        lh, la = math.exp(v[0]), math.exp(v[1])
        a, b, c = tri_probs(lh, la)
        return [a - ph, b - pd, c - pa]
    best = None
    for g0 in ((0.1, 0.1), (0.0, 0.0), (-0.2, 0.3), (0.3, -0.2)):
        try:
            r = least_squares(res, g0, bounds=([-3, -3], [3, 3]), xtol=1e-10,
                              ftol=1e-10)
        except Exception:
            continue
        e = max(abs(x) for x in res(r.x))
        if best is None or e < best[2]:
            best = (math.exp(r.x[0]), math.exp(r.x[1]), e)
    return best if best else (1.3, 1.1, 1.0)


def _credit_margin(M, line):
    """主队赢盘概率(含走盘折半)。line 为数值盘口, 支持 1/4 球拆分。"""
    i = np.arange(NMAX)[:, None]
    j = np.arange(NMAX)[None, :]
    m = i - j

    def credit(L):
        return float(M[m > L].sum() + 0.5 * M[m == L].sum())

    q = round(line * 4)
    if q % 4 == 0:
        return credit(line)
    if q % 2 == 0:
        return credit(line)
    return 0.5 * credit(line - 0.25) + 0.5 * credit(line + 0.25)


def _credit_total(M, line):
    i = np.arange(NMAX)[:, None]
    j = np.arange(NMAX)[None, :]
    tot = i + j

    def credit(L):
        return float(M[tot > L].sum() + 0.5 * M[tot == L].sum())

    q = round(line * 4)
    if q % 2 == 0:
        return credit(line)
    return 0.5 * credit(line - 0.25) + 0.5 * credit(line + 0.25)


def solve_supremacy(T, line, target):
    """固定 T, 解隐含净胜球差 S 使主队赢盘概率 = target"""
    def f(S):
        lh = max((T + S) / 2.0, 0.02)
        la = max((T - S) / 2.0, 0.02)
        return _credit_margin(score_matrix(lh, la), line) - target
    lo, hi = -min(T - 0.05, 6.0), min(T - 0.05, 6.0)
    try:
        if f(lo) > 0:
            return lo
        if f(hi) < 0:
            return hi
        return brentq(f, lo, hi, xtol=1e-4, maxiter=80)
    except Exception:
        return None


def solve_total(S, line, target):
    """固定 S, 解隐含总进球 T 使大球概率 = target"""
    def f(T):
        lh = max((T + S) / 2.0, 0.02)
        la = max((T - S) / 2.0, 0.02)
        return _credit_total(score_matrix(lh, la), line) - target
    try:
        if f(0.3) > 0:
            return 0.3
        if f(9.0) < 0:
            return 9.0
        return brentq(f, 0.3, 9.0, xtol=1e-4, maxiter=80)
    except Exception:
        return None


def parse_score(s):
    try:
        a, b = str(s).replace(':', '-').split('-')
        return int(a), int(b)
    except Exception:
        return None


def q(a, p):
    return float(np.percentile(a, p)) if len(a) else None


def p_fav_of(r):
    return max(r['ph'], r['pd'], r['pa'])


def expected_fail(rows):
    return float(np.mean([1 - p_fav_of(r) for r in rows])) if rows else None


def bucket_stats(rows, key, edges, label):
    out = []
    for k in range(len(edges) - 1):
        lo, hi = edges[k], edges[k + 1]
        sel = [r for r in rows if lo <= r[key] < hi]
        if not sel:
            out.append({'bin': f'{lo:.3f}-{hi:.3f}', 'n': 0})
            continue
        fail = sum(r['fav_fail'] for r in sel) / len(sel)
        exp = expected_fail(sel)
        ret = np.mean([r['fav_ret'] for r in sel])
        ret_fade = np.mean([r['fade_ret'] for r in sel])
        sign_ok = sum(1 for r in sel if r['div_agree_hit']) / len(sel)
        out.append({'bin': f'{lo:.3f}-{hi:.3f}', 'n': len(sel),
                    'fav_fail': round(fail, 4),
                    'exp_fail': round(exp, 4),
                    'excess_pp': round(100 * (fail - exp), 2),
                    'fav_roi': round(float(ret), 4),
                    'fade_roi': round(float(ret_fade), 4),
                    'div_agree': round(sign_ok, 4)})
    return {label: out}


def summarize(rows, label):
    if not rows:
        return {label: {}}
    base = sum(r['fav_fail'] for r in rows) / len(rows)
    bexp = expected_fail(rows)
    d_ah = np.array([abs(r['div_ah']) for r in rows])
    d_ou = np.array([abs(r['div_ou']) for r in rows])
    res = {'n': len(rows), 'base_fav_fail': round(base, 4),
           'base_exp_fail': round(bexp, 4),
           'base_excess_pp': round(100 * (base - bexp), 2),
           'div_ah_med': round(q(d_ah, 50), 4), 'div_ah_p90': round(q(d_ah, 90), 4),
           'div_ou_med': round(q(d_ou, 50), 4), 'div_ou_p90': round(q(d_ou, 90), 4),
           'corr_ah': round(float(np.corrcoef(d_ah, [r['fav_fail'] for r in rows])[0, 1]), 4),
           'corr_ou': round(float(np.corrcoef(d_ou, [r['fav_fail'] for r in rows])[0, 1]), 4),
           'fitres_p50': round(q(np.array([r['fitres'] for r in rows]), 50), 5),
           'fitres_p99': round(q(np.array([r['fitres'] for r in rows]), 99), 5)}
    for key, name in (('div_ah', 'ah'), ('div_ou', 'ou')):
        edges = [0, q([abs(r[key]) for r in rows], 20), q([abs(r[key]) for r in rows], 40),
                 q([abs(r[key]) for r in rows], 60), q([abs(r[key]) for r in rows], 80), 9]
        edges = sorted(set(round(e, 4) for e in edges))
        res.update(bucket_stats(rows, key, edges, f'bins_{name}'))
    # 组合: 两条线都不一致 (|div| 同时在各自 p67 以上)
    th_ah, th_ou = q([abs(r['div_ah']) for r in rows], 67), q([abs(r['div_ou']) for r in rows], 67)
    both = [r for r in rows if abs(r['div_ah']) >= th_ah and abs(r['div_ou']) >= th_ou]
    none_ = [r for r in rows if abs(r['div_ah']) < th_ah and abs(r['div_ou']) < th_ou]
    if both and none_:
        bf = sum(r['fav_fail'] for r in both) / len(both)
        nf = sum(r['fav_fail'] for r in none_) / len(none_)
        be, ne = expected_fail(both), expected_fail(none_)
        res['combo'] = {
            'th_ah': round(th_ah, 4), 'th_ou': round(th_ou, 4),
            'both_n': len(both), 'both_fail': round(bf, 4),
            'both_exp': round(be, 4), 'both_excess_pp': round(100 * (bf - be), 2),
            'both_fav_roi': round(float(np.mean([r['fav_ret'] for r in both])), 4),
            'both_fade_roi': round(float(np.mean([r['fade_ret'] for r in both])), 4),
            'none_n': len(none_), 'none_fail': round(nf, 4),
            'none_exp': round(ne, 4), 'none_excess_pp': round(100 * (nf - ne), 2),
            'none_fav_roi': round(float(np.mean([r['fav_ret'] for r in none_])), 4),
            'gap_pp': round(100 * (bf - nf), 2),
            'gap_excess_pp': round(100 * ((bf - be) - (nf - ne)), 2),
        }
        # 混淆控制: 按热门概率三分层后再看 combo
        pf = [p_fav_of(r) for r in rows]
        t1, t2 = q(pf, 33), q(pf, 67)
        strat = []
        for lo, hi, nm in ((-1, t1, 'low'), (t1, t2, 'mid'), (t2, 2, 'high')):
            bb = [r for r in both if lo <= p_fav_of(r) < hi]
            nn = [r for r in none_ if lo <= p_fav_of(r) < hi]
            if len(bb) < 10 or len(nn) < 10:
                continue
            strat.append({'band': nm, 'both_n': len(bb), 'none_n': len(nn),
                          'both_excess_pp': round(100 * (sum(r['fav_fail'] for r in bb) / len(bb) - expected_fail(bb)), 2),
                          'none_excess_pp': round(100 * (sum(r['fav_fail'] for r in nn) / len(nn) - expected_fail(nn)), 2)})
        res['combo']['by_pfav'] = strat
    return {label: res}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--books', default='bet365,am,hg')
    ap.add_argument('--min-fit', type=float, default=0.02)
    a = ap.parse_args()
    books = [b.strip() for b in a.books.split(',') if b.strip()]

    if not os.path.exists(SRC):
        print('缺少', SRC)
        return
    raw = [json.loads(l) for l in open(SRC, encoding='utf-8') if l.strip()]

    rows = []
    skip = defaultdict(int)
    for r in raw:
        sc = parse_score(r.get('score'))
        if not sc:
            skip['no_score'] += 1
            continue
        for b in books:
            eu, ah, ou = r['europe'].get(b), r['asian'].get(b), r['dxq'].get(b)
            if not (eu and ah and ou):
                skip['missing_' + b] += 1
                continue
            try:
                o = [float(x) for x in eu.split(',')[:3]]
            except Exception:
                skip['bad_eu'] += 1
                continue
            if min(o) <= 1.01:
                skip['bad_eu'] += 1
                continue
            aw = [x.strip() for x in ah.split(',')]
            dw = [x.strip() for x in ou.split(',')]
            if len(aw) < 3 or len(dw) < 3:
                skip['bad_txt'] += 1
                continue
            line_ah = parse_handicap(aw[1])
            try:
                wa_h, wa_a = float(aw[0]), float(aw[2])
                wo_o, wo_u = float(dw[0]), float(dw[2])
            except ValueError:
                skip['bad_water'] += 1
                continue
            line_ou = parse_ou_line(dw[1])
            if line_ah is None or line_ou is None:
                skip['bad_line'] += 1
                continue

            ph, pd, pa = devig(o)
            lh, la, fitres = fit_1x2(ph, pd, pa)
            if fitres > a.min_fit:
                skip['fit_fail'] += 1
                continue
            T1, S1 = lh + la, lh - la

            p_cov = (1 / (1 + wa_h)) / ((1 / (1 + wa_h)) + (1 / (1 + wa_a)))
            S_ah = solve_supremacy(T1, line_ah, p_cov)
            p_over = (1 / (1 + wo_o)) / ((1 / (1 + wo_o)) + (1 / (1 + wo_u)))
            T_ou = solve_total(S1, line_ou, p_over)
            if S_ah is None or T_ou is None:
                skip['solve_fail'] += 1
                continue

            ih, ia = sc
            act = 'H' if ih > ia else ('A' if ia > ih else 'D')
            fav = 'H' if ph >= max(pd, pa) else ('A' if pa >= pd else 'D')
            fo = {'H': o[0], 'D': o[1], 'A': o[2]}[fav]
            fav_fail = 0 if act == fav else 1
            # div 方向是否与结果一致: div_ah>0 表示亚盘比1X2更看好主队
            dh = S_ah - S1
            agree = ((dh > 0 and act == 'H') or (dh < 0 and act == 'A'))
            rows.append({
                'd': r['sales_date'], 'book': b, 'mid': r['mid'],
                'lg': r['league'], 'home': r['home'], 'away': r['away'],
                'goal': ih + ia, 'act': act, 'fav': fav,
                'ph': round(ph, 4), 'pd': round(pd, 4), 'pa': round(pa, 4),
                'line_ah': line_ah, 'line_ou': line_ou,
                'T1': round(T1, 4), 'S1': round(S1, 4),
                'T_ou': round(T_ou, 4) if T_ou else None,
                'S_ah': round(S_ah, 4) if S_ah else None,
                'div_ah': round(dh, 4), 'div_ou': round(T_ou - T1, 4),
                'fitres': round(fitres, 5),
                'fav_fail': fav_fail,
                'fav_ret': round(fo - 1, 4) if fav_fail == 0 else -1.0,
                'fade_ret': round(1.0 / (1 - sum([ph, pd, pa]) / 3) - 1, 4) if False else None,
                'div_agree_hit': 1 if agree else 0,
            })
            # 反向注: 押 fav 的对立面用一个保本近似(实际只在 H/A 二择时可用)
            alt = 'A' if fav == 'H' else ('H' if fav == 'A' else 'H')
            aod = {'H': o[0], 'A': o[2], 'D': o[1]}[alt]
            rows[-1]['fade_ret'] = round(aod - 1, 4) if act == alt else -1.0
            rows[-1]['fade_alt'] = alt

    rows.sort(key=lambda r: (r['d'], r['mid']))
    # 场级聚合(避免同一场 3 家书重复计数): div 取三家中位数, 赔率/概率锚定 bet365
    bykey = defaultdict(list)
    for r in rows:
        bykey[(r['d'], r['mid'])].append(r)
    mrows = []
    for k, g in bykey.items():
        anchor = next((x for x in g if x['book'] == 'bet365'), g[0])
        m = dict(anchor)
        m['div_ah'] = round(float(np.median([x['div_ah'] for x in g])), 4)
        m['div_ou'] = round(float(np.median([x['div_ou'] for x in g])), 4)
        m['n_book'] = len(g)
        mrows.append(m)
    mrows.sort(key=lambda r: (r['d'], r['mid']))

    ds = sorted(set(r['d'] for r in mrows))
    cut = ds[int(len(ds) * 0.6)] if len(ds) > 3 else None
    train = [r for r in mrows if cut and r['d'] < cut]
    valid = [r for r in mrows if cut and r['d'] >= cut]

    rep = {'generated': date.today().isoformat(), 'books': books,
           'window': [ds[0] if ds else None, ds[-1] if ds else None],
           'cut': cut, 'n_rows_booklevel': len(rows), 'n_matches': len(mrows),
           'skip': dict(skip)}
    rep.update(summarize(mrows, 'all'))
    rep['train'] = summarize(train, 'train')['train']
    rep['valid'] = summarize(valid, 'valid')['valid']
    # 每本书单独看
    bybook = {}
    for b in books:
        sb = [r for r in rows if r['book'] == b]
        bybook[b] = summarize(sb, b)[b]
    rep['by_book'] = {k: {kk: v[kk] for kk in ('n', 'base_fav_fail', 'div_ah_med',
                                               'div_ou_med', 'combo') if kk in v}
                      for k, v in bybook.items()}

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(rep, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    json.dump(rows, open(ROWS_OUT, 'w', encoding='utf-8'), ensure_ascii=False)
    print('rows', len(rows), 'skip', dict(skip))
    print('window', rep['window'], 'cut', cut, 'train', len(train), 'valid', len(valid))


if __name__ == '__main__':
    main()
