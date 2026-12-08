#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三线分歧 × 渠道价差 合并检验 —— 最后一次尝试

背景:
  A(三线自洽) 与 B(公司间分歧) 单独跑都否决:
    - A: 三线打架的场次热门反而更少翻车(方向与假设相反), 但 both 组买热门 ROI -1.46%
         明显好于 none 组 -4.47%
    - B: 同一场取境外 4 家最高价, 比竞彩 SP 平均高 1.8pp(结构性抽水差), 但单用仍为负
  本脚本问: 把两件事叠加 —— 只在"三线打架"的场次里买热门, 并且只用最高价渠道 —— 能不能翻正?

数据(同一份, 零额外采集):
  data/cache/three_line3_rows.json  书级行(div_ah/div_ou/ph/pd/pa/act/fav) → 场级取中位
  data/odds500_three.jsonl          europe(bet365/am/hg/lb 四家 1X2) + sp(竞彩官方 SP)

口径:
  热门方向锚定 bet365 的去水概率(与 three_line3 一致)
  四种价: b365(基准) / best4(四家最高) / best3(剔 bet365) / sp(竞彩)
  ROI 平注, 每条都给 95%CI = ±1.96*std/sqrt(n)
  阈值(p67/p90)只在 train 段估计, 避免验证段泄漏

输出 data/cache/three_line_roi.json (小, 便于读回)
"""
import json
import os
from collections import defaultdict

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROWSP = os.path.join(ROOT, 'data', 'cache', 'three_line3_rows.json')
SRC = os.path.join(ROOT, 'data', 'odds500_three.jsonl')
OUT = os.path.join(ROOT, 'data', 'cache', 'three_line_roi.json')

IDX = {'H': 0, 'D': 1, 'A': 2}


def roi(ret):
    a = np.array(ret, dtype=float)
    if len(a) < 2:
        return None
    return {'n': len(a), 'roi': round(float(a.mean()), 4),
            'ci95': round(float(1.96 * a.std(ddof=1) / np.sqrt(len(a))), 4),
            'hit': round(float(np.mean(a > -0.999)), 4)}


def load():
    books = defaultdict(list)
    for r in json.load(open(ROWSP, encoding='utf-8')):
        books[(r['d'], r['mid'])].append(r)
    price = {}
    for line in open(SRC, encoding='utf-8'):
        if not line.strip():
            continue
        r = json.loads(line)
        eu = {}
        for b, txt in (r.get('europe') or {}).items():
            try:
                o = [float(x) for x in txt.split(',')[:3]]
            except Exception:
                continue
            if len(o) == 3 and min(o) > 1.01:
                eu[b] = o
        sp = None
        try:
            sp = [float(x) for x in r['sp'][:3]]
            if len(sp) != 3 or min(sp) <= 1.01:
                sp = None
        except Exception:
            sp = None
        price[(r['sales_date'], r['mid'])] = (eu, sp)

    rows = []
    skip = defaultdict(int)
    for k, g in books.items():
        anchor = next((x for x in g if x['book'] == 'bet365'), None)
        if anchor is None:
            skip['no_b365'] += 1
            continue
        if k not in price:
            skip['no_price'] += 1
            continue
        eu, sp = price[k]
        if 'bet365' not in eu:
            skip['no_b365_price'] += 1
            continue
        rows.append({
            'd': anchor['d'], 'mid': anchor['mid'], 'act': anchor['act'],
            'fav': anchor['fav'], 'pfav': max(anchor['ph'], anchor['pd'], anchor['pa']),
            'div_ah': float(np.median([x['div_ah'] for x in g])),
            'div_ou': float(np.median([x['div_ou'] for x in g])),
            'p_b365': eu['bet365'][IDX[anchor['fav']]],
            'p_best4': max(v[IDX[anchor['fav']]] for v in eu.values()),
            'p_best3': (max([v[IDX[anchor['fav']]] for b, v in eu.items() if b != 'bet365'])
                        if any(b != 'bet365' for b in eu) else None),
            'p_sp': sp[IDX[anchor['fav']]] if sp else None,
        })
    rows.sort(key=lambda r: (r['d'], r['mid']))
    return rows, dict(skip)


def rets(rows, key):
    out = []
    for r in rows:
        o = r.get(key)
        if not o:
            continue
        out.append(o - 1 if r['act'] == r['fav'] else -1.0)
    return out


def group_stats(rows, keys):
    if not rows:
        return {'n': 0}
    res = {'n': len(rows), 'hit': round(float(np.mean([r['act'] == r['fav'] for r in rows])), 4),
           'pfav': round(float(np.mean([r['pfav'] for r in rows])), 4),
           'div_ah_med': round(float(np.median([abs(r['div_ah']) for r in rows])), 4),
           'div_ou_med': round(float(np.median([abs(r['div_ou']) for r in rows])), 4),
           'odds_mean': round(float(np.mean([r[keys[0]] for r in rows if r.get(keys[0])])), 3)}
    for k in keys:
        s = roi(rets(rows, k))
        if s:
            res[k] = s
    return res


def main():
    rows, skip = load()
    ds = sorted(set(r['d'] for r in rows))
    cut = ds[int(len(ds) * 0.6)] if len(ds) > 3 else None
    train = [r for r in rows if cut and r['d'] < cut]
    valid = [r for r in rows if cut and r['d'] >= cut]

    # 阈值只在 train 上估
    th_ah = float(np.percentile([abs(r['div_ah']) for r in train], 67))
    th_ou = float(np.percentile([abs(r['div_ou']) for r in train], 67))
    th_ah90 = float(np.percentile([abs(r['div_ah']) for r in train], 90))
    th_ou90 = float(np.percentile([abs(r['div_ou']) for r in train], 90))

    def grp(rs, kind):
        if kind == 'both':
            return [r for r in rs if abs(r['div_ah']) >= th_ah and abs(r['div_ou']) >= th_ou]
        if kind == 'none':
            return [r for r in rs if abs(r['div_ah']) < th_ah and abs(r['div_ou']) < th_ou]
        if kind == 'both90':
            return [r for r in rs if abs(r['div_ah']) >= th_ah90 and abs(r['div_ou']) >= th_ou90]
        return rs

    KEYS = ('p_b365', 'p_best4', 'p_best3', 'p_sp')
    rep = {'window': [ds[0], ds[-1]], 'cut': cut, 'n_matches': len(rows),
           'n_train': len(train), 'n_valid': len(valid), 'skip': skip,
           'th': {'ah67': round(th_ah, 4), 'ou67': round(th_ou, 4),
                  'ah90': round(th_ah90, 4), 'ou90': round(th_ou90, 4)}}
    for lab, rs in (('all', rows), ('train', train), ('valid', valid)):
        rep[lab] = {k: group_stats(grp(rs, k), KEYS)
                    for k in ('all', 'both', 'none', 'both90')}
    # 价格差(结构性): 每场 best/sp - 1
    sp_ok = [r for r in rows if r['p_sp']]
    rep['price_gap'] = {
        'sp_vs_best4': round(float(np.mean([r['p_best4'] / r['p_sp'] - 1 for r in sp_ok])), 4),
        'sp_vs_b365': round(float(np.mean([r['p_b365'] / r['p_sp'] - 1 for r in sp_ok])), 4),
        'best4_vs_b365': round(float(np.mean([r['p_best4'] / r['p_b365'] - 1 for r in rows])), 4),
        'n_sp': len(sp_ok)}

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(rep, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('matches', len(rows), 'cut', cut, 'written', OUT)


if __name__ == '__main__':
    main()
