"""v7 分阶段效果对比脚本（dry-run，不写库、不改动基准值文件）。

对同一时间窗口、同一份数据与基准值，依次运行：
  stage 0  = v6 基线能力
  stage 1  = + 方案2 工况门控（趋势类告警仅在组稳态运行段触发）
  stage 2  = + 方案1 基线慢漂移（含周期快照沉淀）
  stage 3  = + 方案3 群体 PCA 偏离（观察模式，只记录候选）

用法（任意可访问 API 的机器）：
  python compare_detection_v7.py --end "2026-12-17 12:00:00"
  python compare_detection_v7.py --end "2026-12-17 12:00:00" --stages 0,1,2,3
"""
import argparse
import datetime
import json
import logging
import os
import shutil
import tempfile
import time

import comprehensive_detection_v7 as v7

CST = datetime.timezone(datetime.timedelta(hours=8))
STAGE_NAMES = {0: 'v6基线', 1: '+工况门控', 2: '+基线慢漂移', 3: '+群体PCA观察'}


def _parse_end(s):
    if s:
        return datetime.datetime.strptime(s, '%Y-%m-%d %H:%M:%S').replace(tzinfo=CST)
    now = datetime.datetime.now(CST).replace(second=0, microsecond=0)
    floor = now - datetime.timedelta(minutes=now.minute % 5)
    return floor - datetime.timedelta(minutes=1)


def _count_alerts(res):
    counts = {}
    for alerts in res['alerts'].values():
        for a in alerts:
            counts[a['alert_type']] = counts.get(a['alert_type'], 0) + 1
    return counts


def _snapshot_lines(d):
    if not os.path.isdir(d):
        return 0
    n = 0
    for fn in os.listdir(d):
        if fn.endswith('.jsonl'):
            with open(os.path.join(d, fn), encoding='utf-8') as f:
                n += sum(1 for _ in f)
    return n


def main():
    ap = argparse.ArgumentParser(description='v7 分阶段效果对比（dry-run）')
    ap.add_argument('--end', default=None, help='检测窗口结束时间(北京时间) "YYYY-MM-DD HH:MM:SS"')
    ap.add_argument('--stages', default='0,1,2,3')
    ap.add_argument('--baseline', default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                      'roller_baselines.json'))
    ap.add_argument('--verbose', action='store_true', help='输出检测引擎 INFO 日志')
    args = ap.parse_args()

    # 默认压低引擎日志，避免刷屏
    if not args.verbose:
        logging.getLogger('comprehensive_detection_v7').setLevel(logging.WARNING)

    end_dt = _parse_end(args.end)
    stages = [int(x) for x in args.stages.split(',') if x.strip() != '']

    tmp = tempfile.mkdtemp(prefix='v7_compare_')
    base_copy = os.path.join(tmp, 'roller_baselines.json')
    shutil.copy(args.baseline, base_copy)

    v7.CONFIG['dry_run'] = True
    v7.CONFIG['baseline_persist_file'] = base_copy
    v7.CONFIG['pca_shadow_only'] = True

    print(f'对比窗口: {end_dt:%Y-%m-%d %H:%M:%S} (北京时间，窗口 {v7.CONFIG["window_minutes"]} 分钟)')
    print(f'基准值副本: {base_copy}')
    print(f'临时目录: {tmp}')
    print()

    rows, results = [], {}
    for st in stages:
        v7.apply_stage(st)
        v7.CONFIG['snapshot_enabled'] = st >= 2  # 只有 stage2/3 才需要沉淀快照做对比
        v7.CONFIG['snapshot_dir'] = os.path.join(tmp, f'snapshots_stage{st}')
        v7.CONFIG['drift_state_file'] = os.path.join(tmp, f'drift_stage{st}.json')
        t0 = time.time()
        res = v7.run_detection(None, end_dt=end_dt)
        dur = time.time() - t0
        if not res:
            print(f'stage {st}: 未获取到数据，跳过')
            continue
        counts = _count_alerts(res)
        labels = {}
        for lab in res['condition_labels'].values():
            labels[lab] = labels.get(lab, 0) + 1
        snap_n = _snapshot_lines(v7.CONFIG['snapshot_dir'])
        drift_refs = 0
        if st >= 2 and os.path.exists(v7.CONFIG['drift_state_file']):
            try:
                drift_refs = len(json.load(open(v7.CONFIG['drift_state_file'], encoding='utf-8'))
                                 .get('rollers', {}))
            except Exception:
                pass
        top_pca = sorted(res['pca_metrics'].items(), key=lambda kv: -kv[1]['z'])[:3] if res['pca_metrics'] else []
        rows.append((st, dur, counts, labels, len(res['drift_alerts']), len(res['pca_flags']),
                     snap_n, drift_refs, top_pca))
        results[st] = res

    # ---- 汇总表 ----
    print('=' * 100)
    print(f'{"stage":<6}{"名称":<16}{"耗时":>7}  告警(按类型)')
    print('-' * 100)
    for st, dur, counts, labels, n_drift, n_pca, snap_n, refs, top_pca in rows:
        c_txt = ', '.join(f'{k}:{v}' for k, v in sorted(counts.items())) or '无'
        print(f'{st:<6}{STAGE_NAMES.get(st, ""):<14}{dur:>6.1f}s  {c_txt}')
    print('=' * 100)

    # ---- 逐项差异 ----
    if rows:
        s0 = rows[0]
        print('\n[工况分布] stage0:', s0[3])
        for r in rows[1:]:
            print(f'          stage{r[0]}:', r[3])
        if 0 in results and 1 in results:
            c0, c1 = _count_alerts(results[0]), _count_alerts(results[1])
            trend_types = ('卡阻预警', '电流持续升高')
            t0n = sum(c0.get(t, 0) for t in trend_types)
            t1n = sum(c1.get(t, 0) for t in trend_types)
            print(f'\n[方案2 工况门控] 趋势类告警 {t0n} → {t1n}（减少 {t0n - t1n} 条）')
        if 2 in results:
            r2 = [r for r in rows if r[0] == 2][0]
            print(f'[方案1 基线慢漂移] 本轮漂移告警 {r2[4]} 条；已写入快照 {r2[6]} 行、建立漂移参考 {r2[7]} 个辊道')
        if 3 in results:
            r3 = [r for r in rows if r[0] == 3][0]
            print(f'[方案3 群体PCA] 观察候选 {r3[5]} 个；Z 最高前3：' +
                  (', '.join(f'{k}(SPE={v["spe"]},Z={v["z"]})' for k, v in r3[8]) or '无'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
