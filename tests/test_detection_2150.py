"""2150 独立检测引擎合成工况单测（不触网、不写库、不碰 ESP 资产）

覆盖：状态机 / 整线空闲门控 / 跳闸 / 严重跳闸 / 卡阻 / 趋势预警 /
      卷取机无 peer 规则 / 共性合并 / 采集异常 / 负值常量空闲态 / 停转候选 / 跨类型抑制
"""
import os
import sys
import datetime

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'detection_2150'))

import comprehensive_detection_2150 as det  # noqa: E402

T0 = pd.Timestamp('2026-11-19 10:00:00')


def make_df(values):
    idx = pd.date_range(T0, periods=len(values), freq='1s')
    return pd.DataFrame({'current': np.asarray(values, dtype=float)}, index=idx)


def make_ledger(n_rollers=4, motors=2, group='2150G1'):
    """n_rollers 个辊道 × motors 台电机（层流）"""
    ledger = []
    pid = 1
    for r in range(1, n_rollers + 1):
        for m in range(1, motors + 1):
            name = f'R2150G1-{r}M{m}'
            ledger.append({'id': str(pid), 'instance_name': name, 'attr_id': str(9000 + pid),
                           'GDMC': group, 'kind': 'laminar', 'roller_key': f'R2150G1-{r}'})
            pid += 1
    return ledger


def make_store(tmp_path):
    return det.BaselineStore2150(filepath=str(tmp_path / 'baselines_test.json'))


def active_values(n=600, base=4.0, noise=0.05, seed=1):
    rng = np.random.default_rng(seed)
    return base + rng.normal(0, noise, n)


def run_detect(ledger, data, store):
    return det.detect_all(data, ledger, store)


# ==================== 状态机 ====================

def test_state_invalid_empty():
    assert det.classify_state(None) == 'INVALID'
    assert det.classify_state(make_df([])) == 'INVALID'
    assert det.classify_state(make_df([4.0] * 5)) == 'INVALID'  # 样本不足


def test_state_constant_zero_and_negative():
    assert det.classify_state(make_df([0.0] * 600)) == 'CONSTANT'
    assert det.classify_state(make_df([-59.26] * 600)) == 'CONSTANT'


def test_state_active():
    assert det.classify_state(make_df(active_values())) == 'ACTIVE'


# ==================== 空闲门控（数据未上传场景） ====================

def test_line_idle_all_zero_no_alerts(tmp_path):
    ledger = make_ledger()
    data = {p['instance_name']: make_df([0.0] * 600) for p in ledger}
    results, common, info = run_detect(ledger, data, make_store(tmp_path))
    assert info['line_idle'] is True
    assert all(len(a) == 0 for a in results.values())
    assert not common


def test_negative_constant_idle_no_alerts(tmp_path):
    ledger = make_ledger()
    data = {p['instance_name']: make_df([-59.26] * 600) for p in ledger}
    results, _, info = run_detect(ledger, data, make_store(tmp_path))
    assert info['line_idle'] is True
    assert all(len(a) == 0 for a in results.values())


# ==================== R1 跳闸 / 严重跳闸 ====================

def test_trip_one_motor_stopped(tmp_path):
    ledger = make_ledger(n_rollers=4)
    data = {p['instance_name']: make_df(active_values(seed=i)) for i, p in enumerate(ledger)}
    stopped = ledger[0]['instance_name']
    data[stopped] = make_df([0.2] * 300)  # 300s < 600s 严重阈值 → 普通跳闸
    results, _, _ = run_detect(ledger, data, make_store(tmp_path))
    types = [a['alert_type'] for a in results[stopped]]
    assert '跳闸报警' in types
    assert '严重跳闸报警' not in types
    # 其余运行中的电机不应报跳闸
    for p in ledger[1:]:
        assert '跳闸报警' not in [a['alert_type'] for a in results[p['instance_name']]]


def test_severe_trip_long_duration(tmp_path):
    ledger = make_ledger(n_rollers=4)
    data = {p['instance_name']: make_df(active_values(seed=i)) for i, p in enumerate(ledger)}
    stopped = ledger[0]['instance_name']
    data[stopped] = make_df([0.2] * 620)
    results, _, _ = run_detect(ledger, data, make_store(tmp_path))
    types = [a['alert_type'] for a in results[stopped]]
    assert '严重跳闸报警' in types
    assert '跳闸报警' not in types  # 跨类型抑制：严重覆盖普通


# ==================== R2 卡阻（仅层流） ====================

def test_jam_high_current(tmp_path):
    ledger = make_ledger(n_rollers=4)
    data = {p['instance_name']: make_df(active_values(seed=i)) for i, p in enumerate(ledger)}
    jammed = ledger[0]['instance_name']
    data[jammed] = make_df([12.0] * 600)  # peer≈4A → 12 > 4×1.3 且差 8 > 5
    results, _, _ = run_detect(ledger, data, make_store(tmp_path))
    assert '卡阻报警' in [a['alert_type'] for a in results[jammed]]


# ==================== R3 趋势预警（个体基准 + 线性度校验） ====================

def seeded_store(tmp_path, name, baseline=4.0, std=0.2):
    store = make_store(tmp_path)
    store.set(name, {'baseline': baseline, 'std': std, 'samples': 500, 'invalid_streak': 0})
    return store


def test_trend_linear_rise_alerts(tmp_path):
    ledger = make_ledger(n_rollers=4)
    name = ledger[0]['instance_name']
    store = seeded_store(tmp_path, name)
    values = np.concatenate([active_values(570), np.linspace(4.6, 5.6, 30)])
    alerts = det.detect_point(name, make_df(values), ledger[0], None, store, False)
    assert '电流持续升高' in [a['alert_type'] for a in alerts]


def test_trend_spike_not_alert(tmp_path):
    ledger = make_ledger(n_rollers=4)
    name = ledger[0]['instance_name']
    store = seeded_store(tmp_path, name)
    values = active_values(600)
    values[-10:] = 8.0  # 瞬时尖峰：单调性/R² 不满足
    alerts = det.detect_point(name, make_df(values), ledger[0], None, store, False)
    assert '电流持续升高' not in [a['alert_type'] for a in alerts]


def test_cold_start_learn_only(tmp_path):
    ledger = make_ledger(n_rollers=4)
    name = ledger[0]['instance_name']
    store = make_store(tmp_path)  # 无历史基准
    values = np.concatenate([active_values(570), np.linspace(4.6, 5.6, 30)])
    alerts = det.detect_point(name, make_df(values), ledger[0], None, store, False)
    assert '电流持续升高' not in [a['alert_type'] for a in alerts]
    entry = store.get(name)
    assert entry is not None and entry['samples'] >= det.CONFIG['baseline_min_samples']


# ==================== 卷取机（无 peer 规则） ====================

def test_coiler_no_peer_rules(tmp_path):
    coiler = {'id': '99', 'instance_name': 'R2150JQ1S1', 'attr_id': '9999',
              'GDMC': '2150JQ1', 'kind': 'coiler', 'roller_key': 'R2150JQ1S1'}
    store = make_store(tmp_path)
    # 卷取机近零电流：无 peer 对比，不应报跳闸/卡阻
    alerts = det.detect_point(coiler['instance_name'], make_df([0.2] * 600), coiler, None, store, True)
    assert not any(a['alert_type'] in ('跳闸报警', '严重跳闸报警', '卡阻报警') for a in alerts)
    # 但个体趋势预警仍生效
    store.set(coiler['instance_name'], {'baseline': 4.0, 'std': 0.2, 'samples': 500, 'invalid_streak': 0})
    values = np.concatenate([active_values(570), np.linspace(4.6, 5.6, 30)])
    alerts = det.detect_point(coiler['instance_name'], make_df(values), coiler, None, store, True)
    assert '电流持续升高' in [a['alert_type'] for a in alerts]


# ==================== R5 共性合并 ====================

def test_common_issue_merge(tmp_path):
    ledger = make_ledger(n_rollers=4, motors=3)  # 12 点位，共性阈值 max(5, ⌈0.6×12⌉)=8
    data = {p['instance_name']: make_df(active_values(seed=i)) for i, p in enumerate(ledger)}
    # 每辊道停 2 台电机留 1 台活跃 peer → 8/12 点位跳闸（≥60% 且 ≥5）→ 共性问题
    for i in (0, 1, 3, 4, 6, 7, 9, 10):
        data[ledger[i]['instance_name']] = make_df([0.2] * 300)
    results, common, _ = run_detect(ledger, data, make_store(tmp_path))
    assert len(common) == 1
    assert common[0]['issue_type'] == '跳闸报警'
    assert common[0]['affected_count'] == 8
    assert common[0]['group'] == '2150G1'


def test_below_common_threshold_keeps_individual(tmp_path):
    ledger = make_ledger(n_rollers=4)
    data = {p['instance_name']: make_df(active_values(seed=i)) for i, p in enumerate(ledger)}
    for p in ledger[:2]:  # 2/8 < 60%
        data[p['instance_name']] = make_df([0.2] * 300)
    _, common, _ = run_detect(ledger, data, make_store(tmp_path))
    assert not common


# ==================== R6 采集异常 ====================

def test_collection_fault_after_3_cycles(tmp_path):
    ledger = make_ledger(n_rollers=1)
    name = ledger[0]['instance_name']
    store = make_store(tmp_path)
    empty = make_df([])
    meta = ledger[0]
    for cycle in (1, 2):
        alerts = det.detect_point(name, empty, meta, None, store, True)
        assert not alerts, f'第{cycle}次 INVALID 不应报警'
    alerts = det.detect_point(name, empty, meta, None, store, True)
    assert '采集异常' in [a['alert_type'] for a in alerts]
    # 恢复后计数清零
    det.detect_point(name, make_df(active_values()), meta, None, store, True)
    assert store.get(name)['invalid_streak'] == 0


# ==================== R4 停转候选 ====================

def test_stop_candidate_transition(tmp_path):
    ledger = make_ledger(n_rollers=4)
    name = ledger[0]['instance_name']
    data = {p['instance_name']: make_df(active_values(seed=i)) for i, p in enumerate(ledger)}
    values = np.concatenate([active_values(300), [0.1] * 300])  # 运行→近零 300s，peer 仍活跃
    data[name] = make_df(values)
    results, _, _ = run_detect(ledger, data, make_store(tmp_path))
    types = [a['alert_type'] for a in results[name]]
    assert '停转候选' in types
    assert '跳闸报警' in types  # 同时满足跳闸，二者并存（优先级抑制只覆盖低优先级重叠项）


# ==================== 基准 EMA 收敛 ====================

def test_baseline_ema_convergence(tmp_path):
    store = make_store(tmp_path)
    name = 'R2150G1-1M1'
    for _ in range(5):
        det.update_baseline(store, name, active_values(600, base=4.0))
    first = store.get(name)['baseline']
    for _ in range(5):
        det.update_baseline(store, name, active_values(600, base=4.5, seed=9))
    later = store.get(name)['baseline']
    assert 4.0 < later < 4.5  # 向新工况漂移但未跳变
    assert later > first
    assert store.get(name)['samples'] > det.CONFIG['baseline_min_samples']