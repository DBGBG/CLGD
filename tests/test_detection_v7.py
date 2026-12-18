"""comprehensive_detection_v7 新增三大优化的单元测试（离线、合成数据、不触网、不写库）。

覆盖：
  1. _local_slope 与 polyfit 等价性
  2. 方案2 工况识别 classify_condition + 趋势类告警工况门控
  3. 方案1 基线慢漂移 BaselineDriftMonitor（触发/持续/换辊重置）
  4. 方案3 群体 PCA 偏离 group_pca_deviation（识别异常辊道）
  5. 周期快照 _append_snapshot 与阶段开关 apply_stage
"""
import numpy as np
import pandas as pd
import pytest

import comprehensive_detection_v7 as v7


@pytest.fixture(autouse=True)
def _restore_config(tmp_path):
    """每个用例结束后恢复 CONFIG，并隔离漂移状态/快照路径。"""
    saved = dict(v7.CONFIG)
    v7.CONFIG['drift_state_file'] = str(tmp_path / 'drift_state.json')
    v7.CONFIG['snapshot_dir'] = str(tmp_path / 'snapshots')
    yield
    v7.CONFIG.clear()
    v7.CONFIG.update(saved)


def _make_series(values, start='2026-12-17 10:00:00'):
    idx = pd.date_range(start, periods=len(values), freq='1s')
    return pd.DataFrame({'current': np.asarray(values, dtype=float)}, index=idx)


# ---------------- 1. 向量化斜率 ----------------

def test_local_slope_matches_polyfit():
    rng = np.random.default_rng(7)
    x = rng.normal(4.0, 0.5, 120).cumsum() * 0.01 + 4.0
    slopes = v7._local_slope(x, 5)
    for i in range(2, len(x) - 2):
        expected = np.polyfit(np.arange(-2, 3), x[i - 2:i + 3], 1)[0]
        assert abs(slopes[i] - expected) < 1e-9


# ---------------- 2. 方案2：工况识别与门控 ----------------

def test_classify_condition_labels():
    n = 600
    vals = np.full(n, 4.0)
    t = np.arange(n)

    # 稳态运行：转速 60rpm 稳定、组均值稳定
    speed = np.full(n, 60.0)
    ga = np.full(n, 4.0) + 0.002 * np.sin(t / 10.0)
    c = v7.classify_condition(vals, speed, ga)
    assert c['label'] == 'steady'
    assert c['steady_ratio'] > 0.9

    # 停机
    c = v7.classify_condition(vals, np.full(n, 0.2), ga)
    assert c['label'] == 'stopped' and c['steady_ratio'] == 0.0

    # 低速（启停/加速）
    c = v7.classify_condition(vals, np.full(n, 15.0), ga)
    assert c['label'] == 'low_speed'

    # 组均值爬坡（换规格/预热常见整组负载变化）
    ramp = np.concatenate([np.linspace(4.0, 7.0, 300), np.full(300, 7.0)])
    c = v7.classify_condition(vals, speed, ramp)
    assert c['label'] == 'transitional' and c['steady_ratio'] < 0.6


def _trend_alert_counts(condition):
    """构造一个"平稳后线性上升"的电流窗口，返回趋势类告警数量。"""
    n = 600
    vals = np.full(n, 4.0)
    # 200s~450s 线性上升 0.02 A/s（> 基线稳态斜率阈值 0.01，保证基线只从平稳段学）
    vals[200:450] = 4.0 + 0.02 * np.arange(250)
    vals[450:] = vals[449]
    df = _make_series(vals)
    store = v7.GlobalBaselineStore(filepath=str(v7._resolve_path('_test_unused.json')))
    store.set('R1', {'baseline': 4.0, 'std': 0.1, 'stable_min': 3.8, 'stable_max': 4.2,
                     'total_samples': 600, 'last_update': '2026-12-17T10:00:00',
                     'is_cold_start': False})
    alerts = v7.full_detection(
        df, 'R1', speed_avg=60.0,
        group_avg_values=np.full(n, 4.0), speed_values=np.full(n, 60.0),
        baseline_store=store, global_if_model=None, condition=condition)
    trend_types = [a['alert_type'] for a in alerts if a['alert_type'] in ('卡阻预警', '电流持续升高')]
    return trend_types


def test_condition_gate_suppresses_transition_alerts(tmp_path):
    v7.CONFIG['condition_gate_enabled'] = True
    v7.CONFIG['snapshot_enabled'] = False
    n = 600
    steady = {'label': 'steady', 'steady_ratio': 1.0, 'mask': np.ones(n, dtype=bool), 'speed_avg': 60.0}
    trans = {'label': 'transitional', 'steady_ratio': 0.0, 'mask': np.zeros(n, dtype=bool), 'speed_avg': 60.0}
    open_types = _trend_alert_counts(steady)
    gated_types = _trend_alert_counts(trans)
    assert len(open_types) >= 1, f'稳态段应产出趋势类告警，实际 {open_types}'
    assert len(gated_types) == 0, f'过渡段应被工况门控全部拦截，实际 {gated_types}'
    # 关闭门控开关时过渡段恢复原行为（证明是门控在起作用）
    v7.CONFIG['condition_gate_enabled'] = False
    assert len(_trend_alert_counts(trans)) == len(open_types)


# ---------------- 3. 方案1：基线慢漂移 ----------------

def test_baseline_drift_trigger_and_reset(tmp_path):
    v7.CONFIG.update({'drift_warmup_cycles': 0, 'drift_persist_cycles': 3,
                      'drift_rise_ratio': 0.05, 'drift_min_rise': 0.2,
                      'drift_ema_alpha': 0.01, 'drift_ratio_reset': 0.20})
    mon = v7.BaselineDriftMonitor(str(tmp_path / 'drift.json'))
    t0 = pd.Timestamp('2026-12-17 10:00:00')
    step = pd.Timedelta(minutes=5)
    # 初始建立参考
    assert mon.update('R1', 4.00, t0) is None
    # 缓慢抬升：4.0 → 4.22（+5.5%）连续保持
    alerts = []
    for k in range(1, 6):
        a = mon.update('R1', 4.22, t0 + step * k)
        if a:
            alerts.append((k, a))
    assert alerts, '持续抬升应触发基准漂移预警'
    k, a = alerts[0]
    assert a['alert_type'] == '基准漂移预警'
    assert a['drift_ratio'] >= 0.05
    assert a['_since'] == t0 + step  # 从第一次满足条件开始计时
    # 单周期大跳变（>=20%，换辊）应重置参考且不告警
    assert mon.update('R1', 6.50, t0 + step * 10) is None
    # 重置后小幅波动不应立即告警
    assert mon.update('R1', 4.10, t0 + step * 11) is None
    # 状态持久化文件存在
    mon.save()
    assert (tmp_path / 'drift.json').exists()


# ---------------- 4. 方案3：群体 PCA 偏离 ----------------

def test_group_pca_flags_outlier_roller(tmp_path):
    v7.CONFIG.update({'pca_min_rollers': 8, 'pca_n_components': 3,
                      'pca_z_threshold': 5.0, 'pca_min_spe': 0.5,
                      'pca_steady_ratio_min': 0.6})
    rng = np.random.default_rng(42)
    n = 600
    t = np.arange(n) / 60.0
    common = 4.0 + 1.5 * np.sin(2 * np.pi * t / 3.0) + 0.5 * np.sin(2 * np.pi * t / 7.0)
    data = {}
    names = [f'R{i:02d}' for i in range(12)]
    for i, name in enumerate(names):
        base = 3.5 + 0.05 * i
        noise = rng.normal(0, 0.05, n)
        vals = base + common * 0.8 + noise
        if i == 5:  # 异常辊道：叠加独立周期性负载（如偏心/联轴器异常），幅值未越限但波形偏离群体
            vals = base + 0.3 * common + 1.6 * np.sin(2 * np.pi * t / 1.7)
        data[name] = _make_series(vals)
    ctx = {name: {'label': 'steady', 'steady_ratio': 1.0, 'mask': np.ones(n, dtype=bool)} for name in names}
    flags, metrics = v7.group_pca_deviation(data, {n_: 'G1' for n_ in names}, None, ctx)
    assert metrics, 'PCA 应产出指标'
    flagged = {f['name'] for f in flags}
    assert 'R05' in flagged, f'异常辊道应被标记，实际 {flagged}'
    assert flagged <= {'R05'}, f'正常辊道不应被标记，实际 {flagged}'
    assert metrics['R05']['z'] > 5.0 or metrics['R05']['spe'] > 1.0


# ---------------- 5. 快照与阶段开关 ----------------

def test_snapshot_and_stage_switches(tmp_path):
    rows = [{'ts': '2026-12-17 10:00:00', 'name': 'R1', 'baseline': 4.0, 'std': 0.1,
             'mean': 4.02, 'p5': 3.8, 'p95': 4.2, 'cond': 'steady', 'steady_ratio': 1.0}]
    v7._append_snapshot(rows, pd.Timestamp('2026-12-17 10:00:00').to_pydatetime())
    files = list((tmp_path / 'snapshots').glob('cycles_*.jsonl'))
    assert len(files) == 1
    assert '"name": "R1"' in files[0].read_text(encoding='utf-8')

    v7.apply_stage(0)
    assert not v7.CONFIG['condition_gate_enabled'] and not v7.CONFIG['drift_enabled'] and not v7.CONFIG['pca_enabled']
    v7.apply_stage(1)
    assert v7.CONFIG['condition_gate_enabled'] and not v7.CONFIG['drift_enabled']
    v7.apply_stage(2)
    assert v7.CONFIG['drift_enabled'] and not v7.CONFIG['pca_enabled']
    v7.apply_stage(3)
    assert v7.CONFIG['pca_enabled']


# ---------------- 6. 所有告警描述均带 [v7] 版本标记 ----------------

def test_alert_descriptions_marked_v7():
    t0 = pd.Timestamp('2026-12-17 10:00:00').to_pydatetime()
    t1 = pd.Timestamp('2026-12-17 10:01:30').to_pydatetime()
    common = {'start_time': t0, 'end_time': t1, 'duration': 90.0}
    cases = [
        {'alert_type': '跳闸报警', **common},
        {'alert_type': '严重跳闸报警', **common},
        {'alert_type': '卡阻报警', **common},
        {'alert_type': '卡阻预警', 'slope': 0.01, 'baseline': 4.2, **common},
        {'alert_type': '电流持续升高', 'slope': 0.004, 'diff': 0.8, 'baseline': 4.2, **common},
        {'alert_type': '基准漂移预警', 'baseline': 4.5, 'drift_ref': 4.0, 'drift_ratio': 0.125, **common},
        {'alert_type': '群体偏离预警', 'group': 'G1', 'spe': 1.2, 'z': 1654.0, **common},
    ]
    for alert in cases:
        desc = v7.build_alert_description('LcRt2', alert)
        assert desc.startswith('[v7] '), f"{alert['alert_type']} 描述缺少 [v7] 前缀: {desc}"
        assert 'LcRt2' in desc
        assert f"[{v7.CONFIG['detector_version']}]" == '[v7]'
