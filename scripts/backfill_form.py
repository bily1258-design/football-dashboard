#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填 results.json 里被前视污染的 home_form_gd / away_form_gd / *_form_pts

背景 (2026-12-07 体检):
    ai_analysis.py 原先把「近期状态」的截止日写成运行日 datetime.today(),
    于是历史场次的近 5 场里混进了该场之后(甚至已完赛)的比赛 -> 前视泄漏。
    实测存储值与本场净胜 r=0.517 (比市场赔率 0.465 还强), 按比赛日重算只有 0.210。

    ai_analysis.py 已修, 但那只管以后跑的场次; 存量 results.json 里几万场的老值
    还是污染值。任何拿 results.json 做的回测(alt 星级 / 影子 truev / cal_* 分档)
    都会继续吃错数, 所以这里按比赛日全量重算一遍写回。

口径与 ai_analysis._get_form 完全一致:
    timeline 取 DB poisson_predictions 里有 reference_score 的场次, 按日期升序;
    每队近 window=5 场(严格 m[0] < 该场日期), 返回 (场均积分, 场均净胜球)。

用法:
    python3 scripts/backfill_form.py            # 全量重算并写回 results.json
    python3 scripts/backfill_form.py --dry-run  # 只统计不写盘
"""
import argparse
import json
import os
import sqlite3
from collections import defaultdict

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE, 'data', 'football.db')
RESULTS = os.path.join(BASE, 'docs', 'data', 'results.json')
FORM_WINDOW = 5


def get_form(timeline, team, cutoff, window=FORM_WINDOW):
    """与 ai_analysis._get_form 逐字对齐: 严格早于 cutoff 的近 window 场。"""
    matches = timeline.get(team, [])
    recent = [m for m in matches if m[0] < cutoff][-window:]
    if not recent:
        return (0.0, 0.0)
    pts = gd = 0
    for m in recent:
        gf, ga = m[1], m[2]
        gd += gf - ga
        if gf > ga:
            pts += 3
        elif gf == ga:
            pts += 1
    n = len(recent)
    return (round(pts / n, 2), round(gd / n, 2))


def build_timeline():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.execute("""
        SELECT date, home_team, away_team, reference_score
        FROM poisson_predictions
        WHERE reference_score IS NOT NULL AND reference_score != ''
        ORDER BY date
    """)
    tl = defaultdict(list)
    for r in cur.fetchall():
        score = r['reference_score'] or ''
        if '-' not in score:
            continue
        parts = score.split('-')
        try:
            gh, ga = int(parts[0]), int(parts[1])
        except Exception:
            continue
        tl[r['home_team']].append((r['date'], gh, ga))
        tl[r['away_team']].append((r['date'], ga, gh))
    for t in tl:
        tl[t].sort(key=lambda x: x[0])
    conn.close()
    return tl


def match_date(m):
    d = str(m.get('date') or m.get('match_date') or m.get('match_time') or '')
    d = d[:10]
    return d if len(d) == 10 and d[4] == '-' else ''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    tl = build_timeline()
    with open(RESULTS, encoding='utf-8') as f:
        data = json.load(f)
    matches = data['matches'] if isinstance(data, dict) else data

    changed = skipped = 0
    drift = []
    for m in matches:
        md = match_date(m)
        if not md:
            skipped += 1
            continue
        ht = m.get('home_team') or m.get('home') or ''
        at = m.get('away_team') or m.get('away') or ''
        if not ht or not at:
            skipped += 1
            continue
        hp, hg = get_form(tl, ht, md)
        ap_, ag = get_form(tl, at, md)
        old = (m.get('home_form_gd'), m.get('away_form_gd'))
        if old != (hg, ag):
            changed += 1
            if len(drift) < 5 and old[0] is not None:
                drift.append((md, ht, at, old[0], hg, old[1], ag))
        m['home_form_pts'] = hp
        m['home_form_gd'] = hg
        m['away_form_pts'] = ap_
        m['away_form_gd'] = ag

    print(f"总场次 {len(matches)}, 重算 {len(matches) - skipped}, 跳过(无日期/队名) {skipped}")
    print(f"form_gd 有变化 {changed} 场")
    for d in drift:
        print(f"  样例 {d[0]} {d[1]} vs {d[2]}: 主 {d[3]} -> {d[4]}, 客 {d[5]} -> {d[6]}")

    if args.dry_run:
        print("--dry-run, 未写盘")
        return

    with open(RESULTS, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    print(f"已写回 {RESULTS}")


if __name__ == '__main__':
    main()
