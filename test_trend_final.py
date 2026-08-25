import requests
from datetime import datetime
import numpy as np
from scipy import stats

API_URL = 'https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/samplingQuery?appKey=240622160158015900001'

# 趋势检测配置（与模型一致）
TREND_CONFIG = {
    'trend_min_duration': 60,
    'trend_threshold_slope': 0.002,
    'trend_threshold_diff': 0.5,
    'trend_min_current': 3.5,
    'trend_max_current': 15.0,
}

def detect_trend(current_values):
    """模拟模型的趋势检测逻辑"""
    trend_min_duration = TREND_CONFIG['trend_min_duration']
    trend_threshold_slope = TREND_CONFIG['trend_threshold_slope']
    trend_threshold_diff = TREND_CONFIG['trend_threshold_diff']
    trend_min_current = TREND_CONFIG['trend_min_current']
    trend_max_current = TREND_CONFIG['trend_max_current']
    window_size = trend_min_duration

    results = []
    
    if len(current_values) < window_size:
        return results
    
    i = 0
    while i <= len(current_values) - window_size:
        window_values = current_values[i:i+window_size]
        window_times = np.arange(window_size)
        
        slope, _, r_value, _, _ = stats.linregress(window_times, window_values)
        diff = window_values[-1] - window_values[0]
        
        if (slope > trend_threshold_slope and
            abs(diff) > trend_threshold_diff and
            window_values[0] > trend_min_current and
            window_values[-1] < trend_max_current and
            r_value ** 2 > 0.2):
            
            start_idx = i
            while start_idx > 0 and current_values[start_idx] > current_values[start_idx - 1] - 0.3:
                start_idx -= 1
            
            end_idx = i + window_size - 1
            while end_idx < len(current_values) - 1 and current_values[end_idx] < current_values[end_idx + 1] + 0.3:
                end_idx += 1
            
            extended_diff = current_values[end_idx] - current_values[start_idx]
            
            results.append({
                'start_idx': start_idx,
                'end_idx': end_idx,
                'duration': end_idx - start_idx + 1,
                'slope': float(slope),
                'diff': float(extended_diff),
            })
            i = end_idx + 1
        else:
            i += 1
    
    return results


def fetch_data(attr_id, start_ts, end_ts):
    payload = {"attrIds": [attr_id], "startTime": str(start_ts), "endTime": str(end_ts)}
    r = requests.post(API_URL, json=payload, timeout=60)
    data = r.json()
    
    if data.get("code") == "0" and data.get("data") and str(attr_id) in data["data"]:
        points = data["data"][str(attr_id)]
        values = [p[str(attr_id)] for p in points]
        return values
    return []


def test_period(name, attr_id, start_time_str, end_time_str):
    start_dt = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M:%S")
    end_dt = datetime.strptime(end_time_str, "%Y-%m-%d %H:%M:%S")
    start_ts = int(start_dt.timestamp() * 1000)
    end_ts = int(end_dt.timestamp() * 1000)
    
    print(f"\n{'='*60}")
    print(f"Test: {name}")
    print(f"Time: {start_time_str} ~ {end_time_str}")
    print(f"{'='*60}")
    
    values = fetch_data(attr_id, start_ts, end_ts)
    if not values:
        print("No data")
        return
    
    print(f"Data points: {len(values)}")
    print(f"Current: {min(values):.2f}A ~ {max(values):.2f}A")
    print(f"Average: {sum(values)/len(values):.2f}A")
    
    alerts = detect_trend(values)
    
    if alerts:
        print(f"\nDetected {len(alerts)} trend anomalies:")
        for alert in alerts:
            print(f"  idx {alert['start_idx']}~{alert['end_idx']}: "
                  f"duration={alert['duration']}s, slope={alert['slope']:.4f}A/s, diff={alert['diff']:.2f}A")
    else:
        print("\nNo trend anomalies detected")
    
    return alerts


if __name__ == '__main__':
    # Test 1: 10:00-10:20
    test_period("10:00-10:20 high current", 133, "2026-07-12 10:00:00", "2026-07-12 10:20:00")
    
    # Test 2: 02:10-02:23
    test_period("02:10-02:23 rising", 133, "2026-07-12 02:10:00", "2026-07-12 02:23:00")
