#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用「干净口径」重算 LGBM 推理 + 校准，评估 cal_* 是否真的有用

背景 (2026-12-07):
    ai_analysis 推理端原来用运行日 today 算 form_gd -> 历史场次的近 5 场混进未来赛果
    (前视泄漏)。train_lgbm 训练端一直用比赛日, 于是 train-serving skew。
    结果: 存盘的 lgbm_* / cal_* / value_bets / true_value 全是污染值,
    之前「cal_* 比 model_* 差 0.0013」的结论不可信。

本脚本:
    1. 加载生产模型 (只读, 绝不覆盖 data/cache/lgbm_model.json)
    2. 按「比赛日」重算 form -> 重抽特征 -> 重推理, 得到干净 lgbm_*
    3. 用 fit_calibrator 重拟合校准器 -> 干净 cal_*
    4. 对比 Brier: 市场去水 / 干净 lgbm / 干净 cal
    5. 把干净概率 dump 到 data/cache/lgbm_clean_preds.json 供后续分档回测

用法: python3 scripts/eval_clean.py [--dump]
"""
import json
import os
import sqlite3
import sys
from collections import defaultdict

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ai_analysis  # noqa: E402
import train_lgbm as T  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE, 'data', 'football.db')
MODEL_PATH = os.path.join(BASE, 'data', 'cache', 'lgbm_model.json')
DUMP_PATH = os.path.join(BASE, 'data', 'cache', 'lgbm_clean_preds.json')


def brier(probs, labels):
    """三向多分类 Brier (概率和可能 !=1, 不归一, 与历史口径一致)。"""
    s = 0.0
    for p, y in zip(probs, labels):
        for k in range(3):
            t = 1.0 if k == y else 0.0
            s += (p[k] - t) ** 2
    return s / len(labels)


def main():
    dump = '--dump' in sys.argv

    if not os.path.exists(MODEL_PATH):
        print(f'[ERROR] 模型不存在: {MODEL_PATH}')
        return
    with open(MODEL_PATH) as f:
        md = json.load(f)
    model = T.SimpleLGBM.from_dict(md)
    print(f"模型 v{md.get('version')} 树数={sum(len(t) for t in model.trees)} "
          f"训练准确率={md.get('test_accuracy')} 训练日={md.get('train_date')}")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    league_priors = ai_analysis.load_league_priors(DB_PATH)
    print(f'联赛基准率 {len(league_priors)} 个')

    cur = conn.execute("""
        SELECT * FROM poisson_predictions
        WHERE reference_score IS NOT NULL AND reference_score != ''
        ORDER BY date
    """)
    all_scored = cur.fetchall()
    timeline = T.build_team_form_map(all_scored)
    print(f'时间线 {len(all_scored)} 场 / {len(timeline)} 队')

    cur = conn.execute("""
        SELECT * FROM poisson_predictions
        WHERE pinnacle_close_w > 1.01
          AND reference_score IS NOT NULL AND reference_score != ''
        ORDER BY date
    """)
    rows = cur.fetchall()
    print(f'待推理 {len(rows)} 场')

    X, y, keys = [], [], []
    for i, row in enumerate(rows):
        r = dict(row)
        label = T.get_result_label(r.get('reference_score', ''))
        if label is None:
            continue
        date = r.get('date', '')
        ht, at = r.get('home_team', ''), r.get('away_team', '')
        # ★ 干净口径: 截止日 = 该场比赛日期, 与训练端一致
        form_data = {ht: T.get_team_form(timeline, ht, date),
                     at: T.get_team_form(timeline, at, date)}
        X.append(T.extract_features(r, form_data=form_data, conn=conn,
                                    league_priors=league_priors))
        y.append(label)
        keys.append((date, r.get('sid') or r.get('fid') or '', ht, at))
        if (i + 1) % 2000 == 0:
            print(f'  特征 {i+1}/{len(rows)}')
    conn.close()

    X = np.nan_to_num(np.array(X, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
    y = np.array(y)
    print(f'有效样本 {len(X)}')

    probs = model.predict_proba(X)
    probs = np.clip(probs, 1e-6, None)
    probs = probs / probs.sum(axis=1, keepdims=True)
    clean_lgbm = [list(map(float, p)) for p in probs]

    calibrator = ai_analysis.fit_calibrator(DB_PATH)
    clean_cal = []
    for p in clean_lgbm:
        c = ai_analysis.calibrate_probs(p, calibrator)
        clean_cal.append(c if c else p)

    print(f"\n{'概率源':<18}{'Brier':>10}{'准确率':>10}")
    print(f"{'干净 lgbm':<18}{brier(clean_lgbm, y):>10.4f}"
          f"{np.mean(np.argmax(probs, 1) == y):>9.1%}")
    print(f"{'干净 cal':<18}{brier(clean_cal, y):>10.4f}"
          f"{np.mean(np.argmax(np.array(clean_cal), 1) == y):>9.1%}")

    if dump:
        out = {}
        for k, p, c in zip(keys, clean_lgbm, clean_cal):
            out[f'{k[0]}|{k[2]}|{k[3]}'] = {'lgbm': p, 'cal': c}
        os.makedirs(os.path.dirname(DUMP_PATH), exist_ok=True)
        with open(DUMP_PATH, 'w') as f:
            json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
        print(f'\n已 dump {len(out)} 条 -> {DUMP_PATH}')


if __name__ == '__main__':
    main()
