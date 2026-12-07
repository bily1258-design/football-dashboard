#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三线自洽检测(离线回测) —— 1X2 反解泊松 vs 亚盘盘口/水位

思路: 同一家公司同一场比赛, 1X2 与亚盘是同一个随机变量(净胜球)的两个投影。
  1) 由去水后的 1X2 (ph,pd,pa) 反解独立泊松 lam_h, lam_a;
  2) 用 lam 算该盘口下的"主队赢盘/输盘"条件概率 (平局退款, 条件化剔除走盘);
  3) 与亚盘水位去水后的市场条件概率对比 -> 不一致度 d (百分点);
  4) 按 |d| 分箱, 看: 1X2 热门胜率/爆冷率、跟模型打亚盘的 ROI。

输出 data/cache/three_line.json (不 print 大表)。
2026-01 赔率源存疑, 直接剔除。
"""
import json
import os
import sys
from math import exp, factorial

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, 'docs', 'data', 'results.json')
OUT = os.path.join(ROOT, 'data', 'cache', 'three_line.json')
MAXG = 11


def devig3(oh, od, oa):
    q = np.array([1.0 / oh, 1.0 / od, 1.0 / oa])
    s = q.sum()
    return q / s


def poi_vec(lam):
    v = np.array([exp(-lam) * lam ** k / factorial(k) for k in range(MAXG + 1)])
    return v / v.sum()


def dc_matrix(lh, la, rho):
    """Dixon-Coles 低分修正矩阵: 让 1X2 三向都能贴合, 避免"模型拟合残差"混进不一致度。"""
    M = np.outer(poi_vec(lh), poi_vec(la))
    M[0, 0] *= (1.0 - lh * la * rho)
    M[0, 1] *= (1.0 + lh * rho)
    M[1, 0] *= (1.0 + la * rho)
    M[1, 1] *= (1.0 - rho)
    M = np.clip(M, 1e-12, None)
    return M / M.sum()


def fit_lambdas(ph, pd, pa):
    """解 (lam_h, lam_a, rho) 使 Dixon-Coles 1X2 概率贴合去水市场三向概率。"""
    from scipy.optimize import least_squares

    def resid(x):
        lh, la, rho = x
        M = dc_matrix(lh, la, rho)
        hw = np.tril(M, -1).sum()
        dr = np.trace(M)
        aw = np.triu(M, 1).sum()
        return np.array([hw - ph, dr - pd, aw - pa])

    r = least_squares(resid, np.array([1.35, 1.05, -0.05]),
                      bounds=([0.15, 0.15, -0.35], [6.0, 6.0, 0.35]),
                      xtol=1e-12, ftol=1e-12)
    return float(r.x[0]), float(r.x[1]), float(r.x[2]), float(np.abs(r.fun).max())


def ah_probs(lh, la, rho, line):
    """line: ah_handicap 原值 (负数=主队让球)。主队赢盘 = GD + line > 0, 走盘 = GD + line == 0。"""
    M = dc_matrix(lh, la, rho)
    gd = np.subtract.outer(np.arange(MAXG + 1), np.arange(MAXG + 1))  # 主-客
    adj = gd + line
    win = M[adj > 1e-9].sum()
    push = M[np.abs(adj) < 1e-9].sum()
    lose = M[adj < -1e-9].sum()
    if win + lose <= 0:
        return None
    return win / (win + lose), push


def ah_parts(lh, la, rho, line):
    M = dc_matrix(lh, la, rho)
    gd = np.subtract.outer(np.arange(MAXG + 1), np.arange(MAXG + 1))
    adj = gd + line
    return M[adj > 1e-9].sum(), M[np.abs(adj) < 1e-9].sum(), M[adj < -1e-9].sum()


def solve_delta(lh, la, rho, line, target):
    """求 delta: 把 1X2 反解的 (lh,la) 平移 delta 球后, 赢盘条件概率等于亚盘水位隐含值。
    平移量即"亚盘隐含净胜球"与"1X2 隐含净胜球"的差, 单位球。"""
    lo, hi = -1.5, 1.5
    for _ in range(36):
        mid = (lo + hi) / 2.0
        w, _p, l = ah_parts(lh + mid / 2.0, la - mid / 2.0, rho, line)
        pc = w / (w + l) if (w + l) > 0 else 0.5
        if pc < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def parse_score(s):
    try:
        a, b = s.split('-')
        return int(a.strip()), int(b.strip())
    except Exception:
        return None


def load():
    R = json.load(open(RES, encoding='utf-8'))
    rows = []
    skip = {'noodds': 0, 'noah': 0, 'noscore': 0, 'jan': 0, 'fit': 0}
    for m in R['matches']:
        d = (m.get('date') or '')[:10]
        if not d:
            continue
        if d.startswith('2026-01'):
            skip['jan'] += 1
            continue
        oh, od, oa = m.get('odds_win'), m.get('odds_draw'), m.get('odds_loss')
        if not (oh and od and oa and min(oh, od, oa) > 1.0):
            skip['noodds'] += 1
            continue
        line, wh, wa = m.get('ah_handicap'), m.get('ah_home'), m.get('ah_away')
        if line is None or not wh or not wa:
            skip['noah'] += 1
            continue
        sc = parse_score(m.get('score') or '')
        if not sc:
            skip['noscore'] += 1
            continue
        try:
            ph, pd, pa = devig3(float(oh), float(od), float(oa))
            lh, la, rho, fitres = fit_lambdas(ph, pd, pa)
            r = ah_probs(lh, la, rho, float(line))
            if r is None:
                skip['fit'] += 1
                continue
            pm_cov, push = r
        except Exception:
            skip['fit'] += 1
            continue
        qh, qa = 1.0 / (1.0 + float(wh)), 1.0 / (1.0 + float(wa))
        pk_cov = qh / (qh + qa)
        try:
            dlt = solve_delta(lh, la, rho, float(line), pk_cov)
            w_, p_, l_ = ah_parts(lh, la, rho, float(line))
            ev_h = w_ * float(wh) - l_
            ev_a = l_ * float(wa) - w_
        except Exception:
            continue
        gh, ga = sc
        gd = gh - ga
        adj = gd + float(line)
        res = 1 if adj > 1e-9 else (0 if adj < -1e-9 else 2)  # 1=主赢盘 0=主输盘 2=走盘
        fav = min((oh, 'H'), (od, 'D'), (oa, 'A'))[1]
        out = 'H' if gd > 0 else ('A' if gd < 0 else 'D')
        rows.append({
            'fid': m.get('fid'), 'd': d, 'lg': m.get('event'), 'h': m.get('home_team'),
            'a': m.get('away_team'), 'oh': float(oh), 'od': float(od), 'oa': float(oa),
            'ph': round(float(ph), 4), 'pd': round(float(pd), 4), 'pa': round(float(pa), 4),
            'lh': round(lh, 3), 'la': round(la, 3), 'rho': round(rho, 3),
            'fitres': round(fitres, 5), 'tot': round(lh + la, 3),
            'sup': round(lh - la, 3), 'line': float(line),
            'pm_cov': round(float(pm_cov), 4), 'pk_cov': round(float(pk_cov), 4),
            'd_cov': round(float(pm_cov - pk_cov) * 100, 2),
            'div_goals': round(-dlt, 3), 'ev_h': round(float(ev_h), 4), 'ev_a': round(float(ev_a), 4),
            'push': round(float(push), 4), 'wh': float(wh), 'wa': float(wa),
            'gd': gd, 'res': res, 'fav': fav, 'out': out,
            'fav_ok': 1 if fav == out else 0,
        })
    return rows, skip


def roi(side, res, wh, wa):
    """side=1 打主队盘, side=0 打客队盘。res: 1 主赢盘 0 主输盘 2 走盘"""
    if res == 2:
        return 0.0
    won = (res == 1) == (side == 1)
    return wh if (won and side == 1) else (wa if (won and side == 0) else -1.0)


def bins_report(rows, edges):
    out = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        g = [r for r in rows if lo <= abs(r['d_cov']) < hi]
        if not g:
            out.append({'lo': lo, 'hi': hi, 'n': 0})
            continue
        tot = sum(roi(1 if r['d_cov'] > 0 else 0, r['res'], r['wh'], r['wa']) for r in g)
        out.append({
            'lo': lo, 'hi': hi, 'n': len(g),
            'fav_win': round(100 * sum(r['fav_ok'] for r in g) / len(g), 1),
            'roi': round(100 * tot / len(g), 1),
            'avg_line': round(sum(r['line'] for r in g) / len(g), 2),
        })
    return out


def main():
    rows, skip = load()
    rows.sort(key=lambda r: r['d'])
    ds = [r['d'] for r in rows]           # 日期
    cut = ds[int(len(ds) * 0.6)] if ds else None
    tr = [r for r in rows if r['d'] <= cut]
    va = [r for r in rows if r['d'] > cut]
    ad = [abs(r['d_cov']) for r in rows]
    edges = [0, 2, 4, 6, 8, 10, 100]
    rep = {
        'n': len(rows), 'skip': skip,
        'date_range': [rows[0]['d'], rows[-1]['d']] if rows else None,
        'split_cut': cut, 'n_train': len(tr), 'n_valid': len(va),
        'all': bins_report(rows, edges),
        'train': bins_report(tr, edges),
        'valid': bins_report(va, edges),
        'absd_mean': round(sum(ad) / len(ad), 2) if ad else None,
        'p90': round(float(np.percentile(ad, 90)), 2) if ad else None,
        'corr_fav': None,
        'rows_sample': rows[:0],
    }
    # 一致性残差相关性: |d| 与 1X2 热门胜率
    if rows:
        a = np.array([abs(r['d_cov']) for r in rows])
        b = np.array([r['fav_ok'] for r in rows])
        rep['corr_fav'] = round(float(np.corrcoef(a, b)[0, 1]), 3)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(rep, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    json.dump(rows, open(OUT.replace('.json', '_rows.json'), 'w', encoding='utf-8'),
              ensure_ascii=False)
    print(json.dumps({k: rep[k] for k in ('n', 'skip', 'date_range', 'split_cut', 'n_train',
                                          'n_valid', 'absd_mean', 'p90', 'corr_fav')},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
