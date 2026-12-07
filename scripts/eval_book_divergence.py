#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 方案(废: 数据源不可用): 公司间分歧 (poisson_predictions 6 家收盘 1X2)

结论: 18316 行里只有 4946 场有 >=2 家收盘, 且 100% 落在 2026-01(赔率源污染月);
干净月份只有 pinnacle 一家可用 -> 本脚本无法产出分歧样本。
真正可用的 B 见 eval_book_divergence500.py (500.com 4 家 1X2 + 竞彩 SP)。

三个检验:
  T1 分歧度 -> 超额爆冷: 各家去水概率离散度大的场次, 是否更不可预测
     (超额 = 实际翻车率 - 共识隐含翻车率, 去掉"本来就难猜"的混淆)
  T2 共识 vs 单家: 逐家 Brier/方向准确率 vs 共识, 有没有哪家系统性更准 (抄单)
  T3 价差变现: 同一结果取各家最高价平注的 ROI; 跨书套利 (Σ1/max) 出现频率;
     最偏离共识的那个结果, 反着买是否有利

口径: 1X2 收盘, 比例去水; 剔除 2026-01 (赔率源污染); 时间 60/40 切分.
输出 data/cache/book_divergence.json
"""
import json
import os
import sqlite3
from collections import defaultdict
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DB = os.path.join(ROOT, 'data', 'football.db')
OUT = os.path.join(ROOT, 'data', 'cache', 'book_divergence.json')

BOOKS = ['pinnacle', 'bet365', 'william', 'ms', 'liji', 'hkjc']
DROP_MONTHS = {'2026-01'}


def load():
    c = sqlite3.connect(DB)
    cols = ['match_id', 'date', 'league', 'home_team', 'away_team', 'actual_outcome']
    for b in BOOKS:
        cols += [f'{b}_close_w', f'{b}_close_d', f'{b}_close_l']
    sel = ','.join(cols)
    rows = c.execute(f'select {sel} from poisson_predictions where actual_outcome is not null').fetchall()
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        res = str(d['actual_outcome'] or '').strip().split(' ')[0].lower()
        if res not in ('home', 'draw', 'away'):
            continue
        d['res'] = res
        d['month'] = str(d['date'])[:7]
        books = {}
        for b in BOOKS:
            o = (d[f'{b}_close_w'], d[f'{b}_close_d'], d[f'{b}_close_l'])
            try:
                o = tuple(float(x) for x in o)
            except (TypeError, ValueError):
                continue
            if min(o) > 1.01 and max(o) < 100:
                s = sum(1 / x for x in o)
                books[b] = {'o': o, 'p': tuple((1 / x) / s for x in o), 'vig': s}
        d['books'] = books
        out.append(d)
    return out


def med(a):
    a = sorted(a)
    n = len(a)
    if not n:
        return None
    return a[n // 2] if n % 2 else 0.5 * (a[n // 2 - 1] + a[n // 2])


def build(rows):
    ms = []
    for d in rows:
        bk = d['books']
        if len(bk) < 2:
            continue
        names = sorted(bk)
        ph = med([bk[b]['p'][0] for b in names])
        pd_ = med([bk[b]['p'][1] for b in names])
        pa = med([bk[b]['p'][2] for b in names])
        s = ph + pd_ + pa
        ph, pd_, pa = ph / s, pd_ / s, pa / s
        cons = (ph, pd_, pa)
        # 离散度: 各家去水概率相对共识的平均欧氏距离 (pp)
        disp = sum(sum((bk[b]['p'][k] - cons[k]) ** 2 for k in range(3)) ** 0.5 for b in names) / len(names)
        # 各家对热门判断是否一致
        favs = set(max(range(3), key=lambda k: bk[b]['p'][k]) for b in names)
        # 价差: 每结果跨书最高价
        best = tuple(max(bk[b]['o'][k] for b in names) for k in range(3))
        arb = sum(1 / x for x in best)  # <1 => 跨书套利
        # 最偏离共识: 哪本书对某个结果的报价最超出共识隐含概率
        dev_k, dev_book, dev_p = None, None, -1.0
        for b in names:
            for k in range(3):
                gap = bk[b]['p'][k] - cons[k]
                if abs(gap) > abs(dev_p):
                    dev_k, dev_book, dev_p = k, b, gap
        ri = {'home': 0, 'draw': 1, 'away': 2}[d['res']]
        fav_k = max(range(3), key=lambda k: cons[k])
        m = {'d': str(d['date']), 'mid': d['match_id'], 'n_book': len(names),
             'disp': round(disp, 5), 'fav_amb': 1 if len(favs) > 1 else 0,
             'p_fav': round(cons[fav_k], 4), 'fav_k': fav_k, 'res': ri,
             'fav_fail': 0 if ri == fav_k else 1,
             'arb': round(arb, 4),
             'best_fav_ret': round(best[fav_k] - 1, 4) if ri == fav_k else -1.0,
             'pin_fav_ret': round(bk['pinnacle']['o'][fav_k] - 1, 4) if 'pinnacle' in bk and ri == fav_k else -1.0,
             'cons_fav_odds': round(1 / cons[fav_k], 4),
             'dev_k': dev_k, 'dev_sign': 1 if dev_p > 0 else -1, 'dev_abs': round(abs(dev_p), 4),
             'dev_hit': 1 if ri == dev_k else 0,
             'dev_ret': round(best[dev_k] - 1, 4) if ri == dev_k else -1.0,
             'dev_fade_ret': -1.0 if ri == dev_k else round(best[dev_k] - 1, 4)}
        for b in names:
            m[f'brier_{b}'] = round(sum((bk[b]['p'][k] - (1 if ri == k else 0)) ** 2 for k in range(3)) / 3, 5)
            m[f'hit_{b}'] = 1 if max(range(3), key=lambda k: bk[b]['p'][k]) == ri else 0
        m['brier_cons'] = round(sum((cons[k] - (1 if ri == k else 0)) ** 2 for k in range(3)) / 3, 5)
        m['hit_cons'] = 1 if fav_k == ri else 0
        ms.append(m)
    ms.sort(key=lambda x: (x['d'], str(x['mid'])))
    return ms


def q(a, p):
    a = sorted(a)
    if not a:
        return None
    i = min(len(a) - 1, max(0, int(round((len(a) - 1) * p / 100.0))))
    return a[i]


def summary(rows, label):
    if not rows:
        return {}
    n = len(rows)
    fail = sum(r['fav_fail'] for r in rows) / n
    exp_fail = sum(1 - r['p_fav'] for r in rows) / n
    res = {'n': n, 'base_fail': round(fail, 4), 'exp_fail': round(exp_fail, 4),
           'excess_pp': round(100 * (fail - exp_fail), 2),
           'disp_p50': round(q([r['disp'] for r in rows], 50), 5),
           'disp_p90': round(q([r['disp'] for r in rows], 90), 5),
           'amb_rate': round(sum(r['fav_amb'] for r in rows) / n, 4),
           'best_fav_roi': round(sum(r['best_fav_ret'] for r in rows) / n, 4),
           'arb_rate': round(sum(1 for r in rows if r['arb'] < 1) / n, 4),
           'arb_p10': round(q([r['arb'] for r in rows], 10), 4),
           'hit_cons': round(sum(r['hit_cons'] for r in rows) / n, 4),
           'brier_cons': round(sum(r['brier_cons'] for r in rows) / n, 5)}
    # T1: 离散度分档
    edges = [0] + [q([r['disp'] for r in rows], p) for p in (20, 40, 60, 80)] + [9]
    edges = sorted(set(edges))
    bins = []
    for i in range(len(edges) - 1):
        lo, hi = edges[i], edges[i + 1]
        sel = [r for r in rows if lo <= r['disp'] < hi]
        if not sel:
            continue
        f = sum(r['fav_fail'] for r in sel) / len(sel)
        e = sum(1 - r['p_fav'] for r in sel) / len(sel)
        bins.append({'bin': f'{lo:.4f}-{hi:.4f}', 'n': len(sel),
                     'fail': round(f, 4), 'exp': round(e, 4),
                     'excess_pp': round(100 * (f - e), 2),
                     'best_fav_roi': round(sum(r['best_fav_ret'] for r in sel) / len(sel), 4)})
    res['bins_disp'] = bins
    # 热门归属有争议 vs 无争议
    amb = [r for r in rows if r['fav_amb']]
    clr = [r for r in rows if not r['fav_amb']]
    if amb and clr:
        af = sum(r['fav_fail'] for r in amb) / len(amb)
        cf = sum(r['fav_fail'] for r in clr) / len(clr)
        ae = sum(1 - r['p_fav'] for r in amb) / len(amb)
        ce = sum(1 - r['p_fav'] for r in clr) / len(clr)
        res['ambiguity'] = {'amb_n': len(amb), 'amb_excess_pp': round(100 * (af - ae), 2),
                            'clr_n': len(clr), 'clr_excess_pp': round(100 * (cf - ce), 2),
                            'gap_raw_pp': round(100 * (af - cf), 2),
                            'gap_excess_pp': round(100 * ((af - ae) - (cf - ce)), 2)}
    # T2: 逐家 vs 共识 (只在有该家数据的场次内比较)
    per = {}
    for b in BOOKS:
        sub = [r for r in rows if f'brier_{b}' in r]
        if len(sub) < 100:
            continue
        per[b] = {'n': len(sub),
                  'brier': round(sum(r[f'brier_{b}'] for r in sub) / len(sub), 5),
                  'hit': round(sum(r[f'hit_{b}'] for r in sub) / len(sub), 4),
                  'cons_brier_same': round(sum(r['brier_cons'] for r in sub) / len(sub), 5),
                  'cons_hit_same': round(sum(r['hit_cons'] for r in sub) / len(sub), 4)}
    res['per_book'] = per
    # T3: 偏离共识的一注 (dev) vs 反着买
    res['dev'] = {'n': n, 'hit': round(sum(r['dev_hit'] for r in rows) / n, 4),
                  'ret': round(sum(r['dev_ret'] for r in rows) / n, 4),
                  'fade_ret': round(sum(r['dev_fade_ret'] for r in rows) / n, 4),
                  'dev_abs_p50': round(q([r['dev_abs'] for r in rows], 50), 4)}
    return res


def main():
    rows = load()
    rows = [r for r in rows if r['month'] not in DROP_MONTHS]
    ms = build(rows)
    ds = sorted(set(m['d'] for m in ms))
    cut = ds[int(len(ds) * 0.6)] if len(ds) > 5 else None
    rep = {'generated': date.today().isoformat(), 'dropped_months': sorted(DROP_MONTHS),
           'window': [ds[0] if ds else None, ds[-1] if ds else None], 'cut': cut,
           'n_matches': len(ms), 'books': BOOKS}
    rep['all'] = summary(ms, 'all')
    rep['train'] = summary([m for m in ms if m['d'] < cut], 'train') if cut else {}
    rep['valid'] = summary([m for m in ms if m['d'] >= cut], 'valid') if cut else {}
    # 单书口径 (只看 pinnacle 一种书的共识可复制性)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    a = rep['all']
    print('n', a['n'], 'window', rep['window'], 'cut', cut)
    print('disp p50/p90', a['disp_p50'], a['disp_p90'], 'amb', a['amb_rate'])
    print('base fail', a['base_fail'], 'exp', a['exp_fail'], 'excess', a['excess_pp'])
    print('best_price_fav_roi', a['best_fav_roi'], 'arb_rate', a['arb_rate'], 'arb_p10', a['arb_p10'])
    print('hit_cons', a['hit_cons'], 'brier_cons', a['brier_cons'])
    for b, v in a['per_book'].items():
        print(' book', b, v['n'], v['brier'], v['hit'], '| cons', v['cons_brier_same'], v['cons_hit_same'])
    for x in a['bins_disp']:
        print(' bin', x['bin'], x['n'], 'exc', x['excess_pp'], 'roi', x['best_fav_roi'])
    print('ambiguity', a.get('ambiguity'))
    print('dev', a['dev'])
    for g in ('train', 'valid'):
        v = rep[g]
        if not v:
            continue
        print(g, 'n', v['n'], 'excess', v['excess_pp'], 'bestROI', v['best_fav_roi'],
              'amb_gap_exc', (v.get('ambiguity') or {}).get('gap_excess_pp'),
              'dev_ret', v['dev']['ret'], 'fade', v['dev']['fade_ret'])


if __name__ == '__main__':
    main()
