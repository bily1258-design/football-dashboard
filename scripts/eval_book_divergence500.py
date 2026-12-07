#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 方案(干净源): 公司间分歧 —— 500.com 竞彩 XML 的 4 家 1X2 + 竞彩 SP

为什么不用 poisson_predictions: 18316 行里只有 4946 场有 >=2 家收盘, 且全部落在
2026-01(已知赔率源污染月), 干净月份只有 pinnacle 一家 -> 无法测分歧.

数据: data/odds500_three.jsonl (europe: bet365/am澳门/hg皇冠/lb立博; sp: 竞彩官方)

T1 分歧度 -> 超额爆冷 (实际翻车率 - 共识隐含翻车率)
T2 逐家 vs 共识: 有没有哪家系统性更准
T3 价差变现: 共识热门取各家最高价 vs 竞彩 SP; 跨书套利频率; 偏离共识方向反买
输出 data/cache/book_divergence500.json
"""
import json
import os
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, 'data', 'odds500_three.jsonl')
OUT = os.path.join(ROOT, 'data', 'cache', 'book_divergence500.json')
BOOKS = ['bet365', 'am', 'hg', 'lb']
DROP_MONTHS = {'2026-01'}


def devig(o):
    s = sum(1.0 / x for x in o)
    return tuple((1.0 / x) / s for x in o), s


def parse_o(s):
    try:
        o = tuple(float(x) for x in str(s).split(','))
    except ValueError:
        return None
    if len(o) != 3 or min(o) <= 1.01 or max(o) >= 60:
        return None
    return o


def parse_res(s):
    s = str(s or '').strip()
    if ':' not in s:
        return None
    try:
        h, a = s.split(':')[:2]
        h, a = int(h), int(a)
    except ValueError:
        return None
    return 0 if h > a else (1 if h == a else 2)


def load():
    out = []
    with open(SRC, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            d['month'] = str(d.get('matchdate') or d.get('sales_date'))[:7]
            if d['month'] in DROP_MONTHS:
                continue
            ri = parse_res(d.get('score'))
            if ri is None:
                continue
            bk = {}
            for b in BOOKS:
                o = parse_o((d.get('europe') or {}).get(b))
                if o:
                    p, v = devig(o)
                    bk[b] = {'o': o, 'p': p, 'vig': v}
            if len(bk) < 2:
                continue
            sp = None
            s = d.get('sp') or []
            try:
                so = tuple(float(x) for x in s)
                if len(so) == 3 and min(so) > 1.01:
                    sp = {'o': so, 'p': devig(so)[0], 'vig': sum(1 / x for x in so)}
            except (TypeError, ValueError):
                sp = None
            out.append({'d': str(d.get('matchdate')), 'mid': d.get('mid'), 'league': d.get('league'),
                        'home': d.get('home'), 'away': d.get('away'), 'res': ri,
                        'books': bk, 'sp': sp})
    return out


def med(a):
    a = sorted(a)
    n = len(a)
    return a[n // 2] if n % 2 else 0.5 * (a[n // 2 - 1] + a[n // 2])


def build(rows):
    ms = []
    for d in rows:
        bk = d['books']
        names = sorted(bk)
        ph = med([bk[b]['p'][0] for b in names])
        pd_ = med([bk[b]['p'][1] for b in names])
        pa = med([bk[b]['p'][2] for b in names])
        s = ph + pd_ + pa
        cons = (ph / s, pd_ / s, pa / s)
        disp = sum(sum((bk[b]['p'][k] - cons[k]) ** 2 for k in range(3)) ** 0.5 for b in names) / len(names)
        favs = set(max(range(3), key=lambda k: bk[b]['p'][k]) for b in names)
        best = tuple(max(bk[b]['o'][k] for b in names) for k in range(3))
        arb = sum(1 / x for x in best)
        dev_k, dev_p = None, 0.0
        for b in names:
            for k in range(3):
                g = bk[b]['p'][k] - cons[k]
                if dev_k is None or abs(g) > abs(dev_p):
                    dev_k, dev_p = k, g
        fav_k = max(range(3), key=lambda k: cons[k])
        ri = d['res']
        m = {'d': d['d'], 'mid': d['mid'], 'n_book': len(names),
             'disp': round(disp, 5), 'amb': 1 if len(favs) > 1 else 0,
             'p_fav': round(cons[fav_k], 4), 'fav_fail': 0 if ri == fav_k else 1,
             'arb': round(arb, 4),
             'cons_fav_odds': round(1 / cons[fav_k], 4),
             'best_fav_ret': round(best[fav_k] - 1, 4) if ri == fav_k else -1.0,
             'ld_fav_ret': round(max(bk[b]['o'][fav_k] for b in names if b != 'bet365') - 1, 4)
             if 'bet365' in bk and len(names) > 1 and ri == fav_k else -1.0,
             'dev_k': dev_k, 'dev_hit': 1 if ri == dev_k else 0,
             'dev_ret': round(best[dev_k] - 1, 4) if ri == dev_k else -1.0,
             'dev_fade_ret': -1.0 if ri == dev_k else round(best[dev_k] - 1, 4),
             'hit_cons': 1 if fav_k == ri else 0}
        m['brier_cons'] = round(sum((cons[k] - (1 if ri == k else 0)) ** 2 for k in range(3)) / 3, 5)
        for b in names:
            m[f'brier_{b}'] = round(sum((bk[b]['p'][k] - (1 if ri == k else 0)) ** 2 for k in range(3)) / 3, 5)
            m[f'hit_{b}'] = 1 if max(range(3), key=lambda k: bk[b]['p'][k]) == ri else 0
        if d['sp']:
            spo = d['sp']['o']
            m['sp_fav_ret'] = round(spo[fav_k] - 1, 4) if ri == fav_k else -1.0
            m['sp_fav_odds'] = round(spo[fav_k], 4)
            m['sp_edge'] = round(spo[fav_k] / best[fav_k] - 1, 4)
            m['sp_hit'] = 1 if max(range(3), key=lambda k: d['sp']['p'][k]) == ri else 0
            m['sp_brier'] = round(sum((d['sp']['p'][k] - (1 if ri == k else 0)) ** 2 for k in range(3)) / 3, 5)
            m['sp_best_ret'] = round(max(spo[fav_k], best[fav_k]) - 1, 4) if ri == fav_k else -1.0
        ms.append(m)
    ms.sort(key=lambda x: (x['d'], str(x['mid'])))
    return ms


def q(a, p):
    a = sorted(a)
    if not a:
        return None
    return a[min(len(a) - 1, max(0, int(round((len(a) - 1) * p / 100.0))))]


def mean(rows, key):
    v = [r[key] for r in rows if key in r]
    return round(sum(v) / len(v), 4) if v else None


def summary(rows):
    if not rows:
        return {}
    n = len(rows)
    fail = sum(r['fav_fail'] for r in rows) / n
    exp_fail = sum(1 - r['p_fav'] for r in rows) / n
    res = {'n': n, 'base_fail': round(fail, 4), 'exp_fail': round(exp_fail, 4),
           'excess_pp': round(100 * (fail - exp_fail), 2),
           'disp_p50': round(q([r['disp'] for r in rows], 50), 5),
           'disp_p90': round(q([r['disp'] for r in rows], 90), 5),
           'amb_rate': mean(rows, 'amb'),
           'best_fav_roi': mean(rows, 'best_fav_ret'), 'ld_fav_roi': mean(rows, 'ld_fav_ret'),
           'sp_fav_roi': mean(rows, 'sp_fav_ret'), 'sp_best_roi': mean(rows, 'sp_best_ret'),
           'sp_edge': mean(rows, 'sp_edge'),
           'arb_rate': round(sum(1 for r in rows if r['arb'] < 1) / n, 4),
           'arb_p10': round(q([r['arb'] for r in rows], 10), 4),
           'hit_cons': mean(rows, 'hit_cons'), 'brier_cons': mean(rows, 'brier_cons'),
           'hit_sp': mean(rows, 'sp_hit'), 'brier_sp': mean(rows, 'sp_brier'),
           'dev': {'hit': mean(rows, 'dev_hit'), 'ret': mean(rows, 'dev_ret'),
                   'fade_ret': mean(rows, 'dev_fade_ret')}}
    edges = sorted(set([0] + [q([r['disp'] for r in rows], p) for p in (20, 40, 60, 80)] + [9]))
    bins = []
    for i in range(len(edges) - 1):
        lo, hi = edges[i], edges[i + 1]
        sel = [r for r in rows if lo <= r['disp'] < hi]
        if not sel:
            continue
        f = sum(r['fav_fail'] for r in sel) / len(sel)
        e = sum(1 - r['p_fav'] for r in sel) / len(sel)
        bins.append({'bin': f'{lo:.4f}-{hi:.4f}', 'n': len(sel), 'fail': round(f, 4),
                     'exp': round(e, 4), 'excess_pp': round(100 * (f - e), 2),
                     'best_fav_roi': mean(sel, 'best_fav_ret'),
                     'sp_fav_roi': mean(sel, 'sp_fav_ret')})
    res['bins_disp'] = bins
    amb = [r for r in rows if r['amb']]
    clr = [r for r in rows if not r['amb']]
    if amb and clr:
        af = sum(r['fav_fail'] for r in amb) / len(amb)
        cf = sum(r['fav_fail'] for r in clr) / len(clr)
        ae = sum(1 - r['p_fav'] for r in amb) / len(amb)
        ce = sum(1 - r['p_fav'] for r in clr) / len(clr)
        res['ambiguity'] = {'amb_n': len(amb), 'amb_excess_pp': round(100 * (af - ae), 2),
                            'clr_n': len(clr), 'clr_excess_pp': round(100 * (cf - ce), 2),
                            'gap_raw_pp': round(100 * (af - cf), 2),
                            'gap_excess_pp': round(100 * ((af - ae) - (cf - ce)), 2)}
    per = {}
    for b in BOOKS + ['sp']:
        key = f'brier_{b}' if b != 'sp' else 'sp_brier'
        sub = [r for r in rows if key in r]
        if len(sub) < 100:
            continue
        per[b] = {'n': len(sub), 'brier': mean(sub, key),
                  'hit': mean(sub, f'hit_{b}' if b != 'sp' else 'sp_hit'),
                  'cons_brier': mean(sub, 'brier_cons'), 'cons_hit': mean(sub, 'hit_cons')}
    res['per_book'] = per
    return res


def main():
    rows = load()
    ms = build(rows)
    ds = sorted(set(m['d'] for m in ms))
    cut = ds[int(len(ds) * 0.6)] if len(ds) > 5 else None
    rep = {'generated': date.today().isoformat(), 'src': os.path.basename(SRC),
           'window': [ds[0] if ds else None, ds[-1] if ds else None], 'cut': cut,
           'n_matches': len(ms), 'books': BOOKS, 'dropped_months': sorted(DROP_MONTHS)}
    rep['all'] = summary(ms)
    rep['train'] = summary([m for m in ms if cut and m['d'] < cut])
    rep['valid'] = summary([m for m in ms if cut and m['d'] >= cut])
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    print('n', rep['n_matches'], 'window', rep['window'], 'cut', cut)
    for g in ('all', 'train', 'valid'):
        v = rep[g]
        if not v:
            continue
        print(g, 'n', v['n'], 'exc', v['excess_pp'], '| best', v['best_fav_roi'],
              'ld', v['ld_fav_roi'], 'sp', v['sp_fav_roi'], 'spEdge', v['sp_edge'],
              '| arb', v['arb_rate'], 'arbP10', v['arb_p10'],
              '| hitCons', v['hit_cons'], 'hitSP', v['hit_sp'],
              '| ambexc', (v.get('ambiguity') or {}).get('gap_excess_pp'),
              '| dev', v['dev']['ret'], 'fade', v['dev']['fade_ret'])


if __name__ == '__main__':
    main()
