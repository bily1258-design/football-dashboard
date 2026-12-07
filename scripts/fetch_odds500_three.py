#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""500.com 竞彩 XML 三线数据回填 (1X2 + 亚盘 + 大小球, 同一份 feed)

数据源(均可直连, 无需 vip.titan007.com):
  https://www.500.com/static/public/jczq/xml/hisdata/YYYY/MMDD/match.xml
      每场: id / matchnum(周六001) / fixtureid / league / 主客队名(简) /
            开赛时间 / score / halfscore / rangqiu / win-draw-lost(竞彩SP) / asianhand
  https://www.500.com/static/public/jczq/xml/hisdata/YYYY/MMDD/odds.xml
      <europe am|lb|bet365|hg = 主,平,客 欧赔>
      <asian  am|lb|bet365|hg = 主水位,盘口文本,客水位>
      <dxq    am|bet365      = 大水位,盘口,小水位>      ← 大小球(此前管道完全没有)
      <gl> 隐含概率 <kl> 凯利 <rq> 让球盘赔率

同一场比赛, bet365 / am / hg 三家各自都有 1X2 + 亚盘 + 大小球三条线,
因此可以做「同一家公司三条线是否自洽」的检验 —— 这正是三线检测要的前提,
而 titan007 vip 站(AsianOdds/OverDown)在本机被墙, 拿不到大小球。

输出: data/odds500_three.jsonl (一场一行, 只追加/覆盖同日)
用法:
  python3 scripts/fetch_odds500_three.py --days 60          # 最近 60 天
  python3 scripts/fetch_odds500_three.py --start 2026-08-01 # 指定起点
  python3 scripts/fetch_odds500_three.py --date 2026-12-05  # 单日
"""
import argparse
import json
import os
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'odds500_three.jsonl')
BASE = 'https://www.500.com/static/public/jczq/xml/hisdata/{y}/{md}/'
UA = ('Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.6099.230 Mobile Safari/537.36')
HEADERS = {'User-Agent': UA, 'Accept': '*/*',
           'Accept-Language': 'zh-CN,zh;q=0.9',
           'Referer': 'https://trade.500.com/jczq/'}

BOOKS = ('bet365', 'am', 'hg', 'lb')


def get(url, retries=3, backoff=2.0):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except Exception as e:
            if i == retries - 1:
                raise
            time.sleep(backoff * (i + 1))
    return b''


def _floats(s):
    out = []
    for x in (s or '').split(','):
        x = x.strip()
        try:
            out.append(float(x))
        except ValueError:
            out.append(None)
    return out


def parse_bin(raw, tag):
    """解析 odds.xml 某一节 -> {book: [..]}"""
    res = {}
    try:
        root = ET.fromstring(raw)
    except Exception:
        return res
    for el in root.iter(tag):
        for b in BOOKS:
            v = el.get(b)
            if v:
                res[b] = v
    return res


def build_day(d):
    y, md = d.strftime('%Y'), d.strftime('%m%d')
    base = BASE.format(y=y, md=md)
    raw_m = get(base + 'match.xml')
    raw_o = get(base + 'odds.xml')
    if not raw_m:
        return []
    try:
        root = ET.fromstring(raw_m)
    except Exception:
        return []
    euro = parse_bin(raw_o, 'europe')
    asian = parse_bin(raw_o, 'asian')
    dxq = parse_bin(raw_o, 'dxq')
    # odds.xml 用 <match id>, 需要按 id 对齐
    odds_by_id = {}
    try:
        oroot = ET.fromstring(raw_o)
        for el in oroot.iter('match'):
            mid = el.get('id')
            ee, aa, dd = {}, {}, {}
            for sub in el:
                if sub.tag == 'europe':
                    ee = {b: sub.get(b) for b in BOOKS if sub.get(b)}
                elif sub.tag == 'asian':
                    aa = {b: sub.get(b) for b in BOOKS if sub.get(b)}
                elif sub.tag == 'dxq':
                    dd = {b: sub.get(b) for b in ('bet365', 'am', 'lb', 'hg')
                          if sub.get(b)}
            odds_by_id[mid] = {'europe': ee, 'asian': aa, 'dxq': dd}
    except Exception:
        pass

    rows = []
    for el in root.iter('match'):
        mid = el.get('id')
        o = odds_by_id.get(mid, {})
        if not o.get('asian') and not o.get('dxq'):
            continue
        rows.append({
            'sales_date': d.isoformat(),
            'mid': mid,
            'num': el.get('matchnum'),
            'fixtureid': el.get('fixtureid'),
            'league': el.get('simpleleague') or el.get('league'),
            'home': el.get('homename'),
            'away': el.get('awayname'),
            'matchdate': el.get('matchdate'),
            'matchtime': el.get('matchtime'),
            'score': el.get('score') or '',
            'half': el.get('halfscore') or '',
            'rangqiu': el.get('rangqiu'),
            'sp': [el.get('win'), el.get('draw'), el.get('lost')],
            'asianhand': el.get('asianhand'),
            'europe': o.get('europe', {}),
            'asian': o.get('asian', {}),
            'dxq': o.get('dxq', {}),
        })
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=0)
    ap.add_argument('--start', default='')
    ap.add_argument('--date', default='')
    ap.add_argument('--end', default='')
    ap.add_argument('--out', default=OUT)
    a = ap.parse_args()

    if a.date:
        days = [datetime.strptime(a.date, '%Y-%m-%d').date()]
    elif a.start:
        s = datetime.strptime(a.start, '%Y-%m-%d').date()
        e = (datetime.strptime(a.end, '%Y-%m-%d').date() if a.end
             else date.today())
        days = [s + timedelta(days=i) for i in range((e - s).days + 1)]
    else:
        n = a.days or 30
        days = [date.today() - timedelta(days=i) for i in range(n, -1, -1)]

    cache = {}
    if os.path.exists(a.out):
        for line in open(a.out, encoding='utf-8'):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                cache[(r['sales_date'], r['mid'])] = r
            except Exception:
                pass

    new = 0
    for d in days:
        try:
            rows = build_day(d)
        except Exception as e:
            print(f'  {d} ERR {type(e).__name__}', flush=True)
            continue
        for r in rows:
            k = (r['sales_date'], r['mid'])
            if k not in cache:
                new += 1
            cache[k] = r
        print(f'  {d} rows={len(rows)} new={new}', flush=True)
        time.sleep(0.4)

    with open(a.out, 'w', encoding='utf-8') as f:
        for k in sorted(cache):
            f.write(json.dumps(cache[k], ensure_ascii=False) + '\n')

    allrows = list(cache.values())
    n3 = sum(1 for r in allrows if r.get('dxq') and r.get('asian') and r.get('europe'))
    print(f'TOTAL {len(allrows)} 场, 三线齐全 {n3} 场 -> {a.out}')


if __name__ == '__main__':
    main()
