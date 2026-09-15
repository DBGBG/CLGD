"""
月度分析报告生成脚本
从 MySQL + 外部电流 API 提取月度数据，调用 Ollama 生成 AI 分析报告

用法：
  python generate_monthly_report.py                    # 生成上月报告（含AI分析）
  python generate_monthly_report.py --month 2026-01    # 指定月份
  python generate_monthly_report.py --no-ai            # 不调用AI
  python generate_monthly_report.py --output docx      # 输出 Word 格式
"""
import sys
import os
import re
import argparse
import datetime
import calendar
import json
import requests
import pymysql
import numpy as np
import time
import gc

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DB_CONFIG = {
    'host': '10.51.190.70', 'port': 3306,
    'user': 'test', 'password': '1234',
    'database': 'laminar_rt_db', 'charset': 'utf8mb4',
}
OLLAMA_URL = 'http://127.0.0.1:11434/api/generate'
OLLAMA_MODEL = 'qwen3.5:4b'
BACKEND_URL = 'http://localhost:8080'
REPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'reports')
GROUP_SIZES = {'G1': 48, 'G2': 46, 'G3': 46}
QUERY_API = 'https://iip.rizhaosteel.com/di-api/dacoo-api/openApi/exDataManage/queryByAttrIds?appKey=240622160158015900001'

import csv as _csv
_ATTR_MAP = {}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'meter_ledger.csv'), 'r', encoding='utf-8') as _f:
    for _row in _csv.DictReader(_f):
        _name = _row.get('instance_name', '')
        _aid = _row.get('attr_id', '')
        if _name and _aid:
            _ATTR_MAP[_name] = int(_aid)


def get_month_range(year, month):
    start = datetime.datetime(year, month, 1)
    end = datetime.datetime(year + (1 if month == 12 else 0), (1 if month == 12 else month + 1), 1)
    return start, end


def instance_to_group(name):
    m = re.match(r'^LcRt(\d+)$', name, re.IGNORECASE)
    if not m:
        return None, None
    idx = int(m.group(1))
    offset = 0
    for grp, size in GROUP_SIZES.items():
        if idx <= offset + size:
            return grp, idx - offset
        offset += size
    return None, None


def roller_number(name):
    m = re.match(r'^LcRt(\d+)$', name, re.IGNORECASE)
    return int(m.group(1)) if m else 0


# ==================== 数据库查询 ====================
def query_monthly_data(start, end):
    conn = pymysql.connect(**DB_CONFIG)
    cursor = conn.cursor(pymysql.cursors.DictCursor)
    fmt = '%Y-%m-%d %H:%M:%S'
    s, e = start.strftime(fmt), end.strftime(fmt)
    try:
        cursor.execute(
            "SELECT id, instance_name, alert_type, alert_time, start_time, end_time, "
            "duration, description, status FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 ORDER BY start_time", (s, e))
        alerts = cursor.fetchall()

        cursor.execute(
            "SELECT alert_type, COUNT(*) as cnt, AVG(duration) as avg_dur, "
            "MAX(duration) as max_dur, SUM(duration) as total_dur "
            "FROM roller_alerts WHERE start_time >= %s AND start_time < %s AND duration >= 3 "
            "GROUP BY alert_type ORDER BY cnt DESC", (s, e))
        type_stats = cursor.fetchall()

        cursor.execute(
            "SELECT instance_name, COUNT(*) as cnt, "
            "SUM(CASE WHEN alert_type LIKE '%%跳闸%%' THEN 1 ELSE 0 END) as trip_cnt, "
            "SUM(CASE WHEN alert_type LIKE '%%卡阻%%' THEN 1 ELSE 0 END) as block_cnt, "
            "SUM(CASE WHEN alert_type LIKE '%%趋势%%' OR alert_type LIKE '%%预警%%' THEN 1 ELSE 0 END) as trend_cnt, "
            "AVG(duration) as avg_dur, MAX(duration) as max_dur "
            "FROM roller_alerts WHERE start_time >= %s AND start_time < %s AND duration >= 3 "
            "GROUP BY instance_name ORDER BY cnt DESC", (s, e))
        device_stats = cursor.fetchall()

        cursor.execute(
            "SELECT DATE(start_time) as day, COUNT(*) as cnt FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 GROUP BY day ORDER BY day", (s, e))
        daily_stats = cursor.fetchall()

        cursor.execute(
            "SELECT HOUR(start_time) as hr, COUNT(*) as cnt FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 GROUP BY hr ORDER BY hr", (s, e))
        hourly_stats = cursor.fetchall()

        cursor.execute(
            "SELECT COUNT(*) as cnt FROM roller_alerts "
            "WHERE start_time >= %s AND start_time < %s AND duration >= 3 AND status = 'confirmed'", (s, e))
        confirmed = cursor.fetchone()['cnt']

        return {
            'alerts': alerts, 'total': len(alerts),
            'type_stats': type_stats, 'device_stats': device_stats,
            'daily_stats': daily_stats, 'hourly_stats': hourly_stats,
            'confirmed': confirmed, 'unconfirmed': len(alerts) - confirmed,
        }
    finally:
        cursor.close()
        conn.close()


# ==================== EHM 设备数据 ====================
def fetch_ehm_stats():
    """从后端 Node.js 服务获取 EHM 真实更换/设备状态数据"""
    print("  正在获取 EHM 设备更换数据...")
    try:
        # 更换统计
        resp = requests.get(f'{BACKEND_URL}/api/stats/replace', timeout=90)
        if resp.status_code != 200:
            print(f"  ⚠ 更换统计接口返回 {resp.status_code}")
            replace_data = None
        else:
            d = resp.json()
            replace_data = d.get('data') if str(d.get('code')) == '0' else None

        # 设备状态概览
        resp2 = requests.get(f'{BACKEND_URL}/api/roller-status', timeout=90)
        if resp2.status_code != 200:
            print(f"  ⚠ 设备状态接口返回 {resp2.status_code}")
            status_data = None
        else:
            d2 = resp2.json()
            status_data = d2.get('data') if str(d2.get('code')) == '0' else None

        if replace_data or status_data:
            roll_online = replace_data.get('rollOnline', 0) if replace_data else 0
            motor_online = replace_data.get('motorOnline', 0) if replace_data else 0
            roll_replaced = replace_data.get('rollReplacedMonth', 0) if replace_data else 0
            motor_replaced = replace_data.get('motorReplacedMonth', 0) if replace_data else 0
            roll_warn = replace_data.get('rollWarn', 0) if replace_data else 0
            roll_over = replace_data.get('rollOver', 0) if replace_data else 0
            motor_warn = replace_data.get('motorWarn', 0) if replace_data else 0
            motor_over = replace_data.get('motorOver', 0) if replace_data else 0
            print(f"  ✅ EHM 数据: {roll_online} 辊道在线, {motor_online} 电机在线")
            print(f"     本月更换: 辊道 {roll_replaced}, 电机 {motor_replaced}")
            print(f"     预警: 辊道 {roll_warn}, 电机 {motor_warn}")
            print(f"     超期: 辊道 {roll_over}, 电机 {motor_over}")

            # 从 roller-status 获取异常设备明细
            abnormal_rollers = []
            if status_data and status_data.get('rows'):
                for r in status_data['rows']:
                    roll_s = r.get('roll_status')
                    motor_s = r.get('motor_status')
                    if roll_s in ('超期', '预警') or motor_s in ('超期', '预警'):
                        abnormal_rollers.append({
                            'grp': r.get('grp', ''),
                            'seq': r.get('seq', ''),
                            'roll_status': roll_s or '-',
                            'roll_ratio': r.get('roll_ratio'),
                            'roll_days': r.get('roll_days'),
                            'motor_status': motor_s or '-',
                            'motor_ratio': r.get('motor_ratio'),
                            'motor_days': r.get('motor_days'),
                            'mileage': r.get('mileage'),
                        })
            # 按严重程度排序：超期 > 预警，按使用率降序
            status_order = {'超期': 0, '预警': 1, '-': 2, '正常': 3, None: 3}
            abnormal_rollers.sort(key=lambda x: (
                min(status_order.get(x['roll_status'], 3), status_order.get(x['motor_status'], 3)),
                -(x.get('roll_ratio') or 0),
            ))

            return {
                'replace': replace_data,
                'status': status_data,
                'abnormal_rollers': abnormal_rollers,
            }
        else:
            print("  ⚠ EHM 数据获取失败")
            return None
    except requests.exceptions.ConnectionError:
        print("  ⚠ 无法连接后端服务，跳过 EHM 数据")
        return None
    except Exception as e:
        print(f"  ⚠ EHM 数据获取异常: {e}")
        return None


# ==================== 电流数据采集 ====================
def _query_segment(attr_ids, dt, hours=2):
    """查询指定日期某个时间段的电流数据，默认2小时窗口"""
    start_ms = int(dt.timestamp() * 1000)
    end_ms = int((dt + datetime.timedelta(hours=hours)).timestamp() * 1000)
    payload = {
        'map': {str(a): None for a in attr_ids},
        'startTime': str(start_ms), 'endTime': str(end_ms),
    }
    try:
        resp = requests.post(QUERY_API, json=payload, timeout=60)
        if resp.status_code != 200:
            return None
        d = resp.json()
        if str(d.get('code')) != '0':
            return None
        raw = d.get('data', [])
        if not isinstance(raw, list) or len(raw) == 0:
            return None
        result = {}
        attr_id_set = set(str(a) for a in attr_ids)
        for item in raw:
            if not item.get('time'):
                continue
            for key in item:
                if key == 'time' or key not in attr_id_set:
                    continue
                val = item[key]
                if val is not None and val != '':
                    try:
                        result.setdefault(key, []).append(float(val))
                    except (ValueError, TypeError):
                        pass
        return result
    except Exception:
        return None


def fetch_current_analysis(year, month, top_rollers):
    """从外部 API 获取整月电流数据，均匀采样覆盖全月。
    策略: 每隔2天扫描一次，每个采样日分12个2小时段覆盖全天24小时。
    API 限制: 每个测点每次最多返回 10000 条，2小时窗口确保安全不超限。"""
    print("  正在获取整月辊道电流数据...")
    max_days = calendar.monthrange(year, month)[1]

    attr_ids = []
    for name in top_rollers:
        aid = _ATTR_MAP.get(name)
        if aid:
            attr_ids.append(aid)
    all_names = list(_ATTR_MAP.keys())
    for name in all_names:
        aid = _ATTR_MAP.get(name)
        if aid and aid not in attr_ids:
            attr_ids.append(aid)
    if not attr_ids:
        print("  ⚠ attr_ids 为空！")
        return {}
    print(f"  查询 {len(attr_ids)} 个点位")

    # 分批查询，每批最多10个点位，避免单次返回数据过大导致内存溢出
    BATCH_SIZE = 10
    attr_batches = [attr_ids[i:i + BATCH_SIZE] for i in range(0, len(attr_ids), BATCH_SIZE)]
    print(f"  分 {len(attr_batches)} 批查询，每批最多 {BATCH_SIZE} 个点位")

    # 每隔2天扫描，确保整月均匀覆盖
    sample_days = list(range(1, max_days + 1, 2))
    # 全天24小时分12个2小时段: 0-2, 2-4, 4-6, ..., 22-24
    segment_hours = list(range(0, 24, 2))
    segments_per_day = len(segment_hours)

    total_days = len(sample_days)
    total_queries = 0
    total_success = 0

    try:
        combined = {}
        prod_day_count = 0

        for i, day in enumerate(sample_days, 1):
            day_has_data = False
            day_samples = 0

            for seg_hr in segment_hours:
                dt = datetime.datetime(year, month, day, seg_hr, 0, 0)
                # 分批查询，每批独立请求
                for batch in attr_batches:
                    result = _query_segment(batch, dt, hours=2)
                    total_queries += 1
                    if result:
                        total_success += 1
                        for key, values in result.items():
                            combined.setdefault(key, []).extend(values)
                            day_has_data = True
                            day_samples += len(values)
                    del result  # 立即释放响应对象内存
                    # 避免触发 API 限流
                    time.sleep(0.2)

            # 每天处理完后主动回收内存
            gc.collect()

            if day_has_data:
                prod_day_count += 1
            status = '\u2705' if day_has_data else '\u274c'
            print(f"    [{i}/{total_days}] {month}/{day:02d} {status} "
                  f"({day_samples} 条采样)")

        total_samples = sum(len(v) for v in combined.values())
        print(f"  扫描了 {total_days} 天，确认 {prod_day_count} 个生产日")
        print(f"  共 {total_queries} 次查询，成功 {total_success} 次")
        print(f"  整月聚合数据: {total_samples} 条采样")

        if not combined:
            print("  ⚠ 本月未获取到电流数据")
            return {}

        analysis = {}
        rev_map = {v: k for k, v in _ATTR_MAP.items()}
        for aid_str, values in combined.items():
            if len(values) < 10:
                continue
            name = rev_map.get(int(aid_str), aid_str)
            arr = np.array(values)
            working = arr[arr > 1.0]
            if len(working) < 5:
                continue
            avg_current = float(np.mean(working))
            amplitude = float(np.max(working) - np.min(working))
            analysis[name] = {
                'avg_current': round(avg_current, 2),
                'amplitude': round(amplitude, 2),
                'max_current': round(float(np.max(working)), 2),
                'min_current': round(float(np.min(working)), 2),
                'sample_count': len(values),
            }
        print(f"  获取到 {len(analysis)} 个辊道的电流数据")
        return analysis
    except Exception as e:
        print(f"  ⚠ 电流数据获取失败: {e}")
        return {}


# ==================== 报告各章节 ====================
def build_cover(year, month):
    next_month = month + 1 if month < 12 else 1
    next_year = year if month < 12 else year + 1
    return '\n'.join([
        f"# 日照钢铁控股集团有限公司",
        f"## 全流程智能工厂项目",
        f"## 1#ESP层冷辊道 电机电流监测分析报告",
        f"*1#ESP Laminar Cooling Current Monitoring Report*\n",
        f"**{year}年{month:02d}月**\n",
        f"京华日钢（日照）信息技术有限公司",
        f"{next_year}年{next_month:02d}月\n",
        "---\n",
    ])


def build_disclaimers():
    return '\n'.join([
        "## 注意事项\n",
        "**一、准确性声明**",
        "本监测分析报告基于技术团队对层冷辊道电机电流的监测和分析所得，报告中所涉及的诊断结果、建议措施等相关信息，均力求客观、准确。但受限于现有技术水平、设备状态、监测环境等因素，本报告可能无法涵盖所有潜在问题或故障。\n",
        "**二、完整性声明**",
        "本监测分析报告涵盖了在现有硬件基础上，设备故障监测时的信息和发现，但鉴于设备的复杂性以及可能的隐藏性故障，报告内容并非绝对完整。使用本报告时，应结合实际情况进行综合判断。\n",
        "**三、免责条款**",
        "本报告的数据真实性、完整性负责，但不对因使用本报告而产生的任何直接或间接损失承担责任。\n",
        "**四、知识产权声明**",
        "本报告中的文字、图表、数据等信息均受知识产权法保护，未经书面许可，不得以任何形式进行复制、传播、修改或使用。\n",
        "---\n",
    ])


def build_fault_scope():
    return '\n'.join([
        "## 监测故障范围\n",
        "层冷辊道电机电流运行状态数据的及时、有效采集，受网络通畅、数据传输时间、以及工艺参数未接入的制约。目前可监测故障范围如下：\n",
        "- **辊道标高**：标高过高、标高过低",
        "- **辊道跳闸**：电流异常归零",
        "- **辊道卡阻**：非瞬时卡阻故障",
        "- **辊道偏心**",
        "- **辊道晃动**\n",
        "---\n",
    ])


def get_alert_level(alert_type):
    if '严重' in alert_type:
        return '一级'
    elif '卡阻' in alert_type:
        return '二级'
    elif '跳闸' in alert_type:
        return '三级'
    elif '预警' in alert_type or '趋势' in alert_type:
        return '四级'
    return '四级'


def _auto_reason(alert_type, duration):
    if '严重跳闸' in alert_type:
        return f'电流长时间归零（{duration}秒），疑似电机故障或供电中断'
    elif '跳闸' in alert_type:
        if duration >= 60:
            return f'电流归零持续{duration}秒，疑似过载保护动作或电气故障'
        return f'电流短暂归零{duration}秒，可能为瞬时过载或手自动切换'
    elif '卡阻' in alert_type:
        if duration >= 30:
            return f'电流持续偏高{duration}秒，疑似机械卡阻或侧导板干涉'
        return f'电流短暂偏高{duration}秒，可能为异物干扰或负载突变'
    elif '趋势' in alert_type or '预警' in alert_type:
        return '电流呈持续升高趋势，需关注设备磨损或标高变化'
    return '电流异常'

def build_stats_section(data, year, month):
    total = data['total']
    avg_dur = sum(a['duration'] for a in data['alerts']) / max(total, 1)
    total_dur = sum(a['duration'] for a in data['alerts'])
    device_count = len(data['device_stats'])
    lines = [
        "## 报警统计汇总\n",
        f"### 数据概览\n",
        f"- **报告月份**：{year}年{month}月",
        f"- **报警总数**：{total} 条（涉及 {device_count} 台设备）",
        f"- **已确认**：{data['confirmed']} 条，**未确认**：{data['unconfirmed']} 条",
        f"- **平均持续时间**：{avg_dur:.1f} 秒，**累计故障时长**：{total_dur:.0f} 秒",
        "",
        "### 报警类型分布\n",
        "| 报警类型 | 次数 | 占比 | 平均持续(秒) | 最大持续(秒) | 总持续(秒) |",
        "|---------|------|------|-------------|-------------|-----------|",
    ]
    for t in data['type_stats']:
        pct = t['cnt'] / max(total, 1) * 100
        lines.append(f"| {t['alert_type']} | {t['cnt']} | {pct:.1f}% | "
                     f"{float(t['avg_dur'] or 0):.1f} | {float(t['max_dur'] or 0):.1f} | {float(t['total_dur'] or 0):.1f} |")
    lines.append("")

    lines += [
        "### 报警设备排名\n",
        "| 排名 | 设备(工段/序号) | 总次数 | 跳闸 | 卡阻 | 预警 | 平均持续(秒) | 最大持续(秒) |",
        "|------|----------------|--------|------|------|------|-------------|-------------|",
    ]
    for i, d in enumerate(data['device_stats'][:10], 1):
        grp, seq = instance_to_group(d['instance_name'])
        name = f"{d['instance_name']}({grp}/{seq})" if grp else d['instance_name']
        lines.append(f"| {i} | {name} | {d['cnt']} | {d['trip_cnt']} | {d['block_cnt']} | "
                     f"{d['trend_cnt']} | {float(d['avg_dur'] or 0):.1f} | {float(d['max_dur'] or 0):.1f} |")
    lines.append("")
    return '\n'.join(lines)


def build_alert_detail_table(data):
    lines = ["## 报警信息总览\n"]
    if not data['alerts']:
        lines.append("本月无报警记录。\n")
        return '\n'.join(lines)

    lines.append("### 报警明细\n")
    lines.append("| 序号 | 辊道号 | 等级 | 时间 | 持续(秒) | 类型 | 原因分析 |")
    lines.append("|------|--------|------|------|---------|------|---------|")
    for i, a in enumerate(data['alerts'], 1):
        num = roller_number(a['instance_name'])
        level = get_alert_level(a['alert_type'])
        start = a['start_time'].strftime('%m-%d %H:%M') if a['start_time'] else ''
        dur = int(a.get('duration') or 0)
        db_desc = (a.get('description') or '').strip()
        if db_desc and len(db_desc) > 5 and '待分析' not in db_desc:
            reason = db_desc.replace('|', '/').replace('\n', ' ')[:60]
        else:
            reason = _auto_reason(a['alert_type'], dur)
        lines.append(f"| {i} | {num} | {level} | {start} | {dur} | {a['alert_type']} | {reason} |")
    lines.append("")
    return '\n'.join(lines)


def build_replacement_section(data, year, month, ehm_data=None):
    lines = ["## 设备更换与状态概览\n"]

    if ehm_data and ehm_data.get('replace'):
        rd = ehm_data['replace']
        # 当月更换统计
        roll_replaced = rd.get('rollReplacedMonth', 0)
        motor_replaced = rd.get('motorReplacedMonth', 0)
        roll_warn = rd.get('rollWarn', 0)
        roll_over = rd.get('rollOver', 0)
        motor_warn = rd.get('motorWarn', 0)
        motor_over = rd.get('motorOver', 0)
        total_replaced = roll_replaced + motor_replaced
        total_warn_over = roll_warn + roll_over + motor_warn + motor_over

        lines.append(f"### 本月更换统计\n")
        lines.append(f"本月共更换设备 **{total_replaced}** 台（辊道 {roll_replaced} 台，电机 {motor_replaced} 台）。\n")
        lines.append(f"当前预警设备 **{roll_warn + motor_warn}** 台，超期设备 **{roll_over + motor_over}** 台。\n")

        # 获取生命周期基准
        meta = (ehm_data.get('status') or {}).get('meta', {})
        roll_cycle = int(meta.get('roll_cycle', 1637))
        motor_cycle = int(meta.get('motor_cycle', 730))

        # 异常设备明细（仅当月关注的预警/超期）
        abnormal = ehm_data.get('abnormal_rollers', [])
        if abnormal:
            lines.append(f"### 预警/超期设备明细（共 {len(abnormal)} 台）\n")
            lines.append(f"*辊道正常使用周期: {roll_cycle}天, 电机正常使用周期: {motor_cycle}天*\n")
            lines.append("| 工段/辊道 | 电机状态 | 电机使用率 | 已用天数 | 标准周期 | 剩余/超期 |")
            lines.append("|-----------|---------|-----------|---------|---------|----------|")
            for r in abnormal[:30]:
                grp_seq = f"{r['grp']}/{r['seq']}"
                motor_s = r.get('motor_status', '-')
                if motor_s not in ('预警', '超期'):
                    motor_s = '-'
                motor_r = f"{r['motor_ratio']}%" if r.get('motor_ratio') is not None else '-'
                motor_d = f"{r['motor_days']:.1f}" if r.get('motor_days') is not None else '-'
                # 计算剩余/超期天数
                if r.get('motor_ratio') is not None:
                    remaining = motor_cycle - (r.get('motor_days') or 0)
                    remaining = round(remaining, 1)
                    if remaining >= 0:
                        remain_str = f"剩{remaining}天"
                    else:
                        remain_str = f"超期{-remaining}天"
                else:
                    remain_str = '-'
                lines.append(f"| {grp_seq} | {motor_s} | {motor_r} | {motor_d} | {motor_cycle}天 | {remain_str} |")
            lines.append("")
        else:
            lines.append("当前无预警或超期设备。\n")
    else:
        # 降级：基于报警数据推断
        lines.append("*（EHM 数据暂不可用，以下基于报警频次推断）*\n")
        near_due = [d for d in data.get('device_stats', []) if d['cnt'] >= 3]
        if near_due:
            lines.append(f"以下 {len(near_due)} 台设备本月报警频繁（≥3次），建议列入更换或重点检修计划：\n")
            lines.append("| 设备 | 报警次数 | 主要类型 | 建议 |")
            lines.append("|------|---------|---------|------|")
            for d in near_due:
                num = roller_number(d['instance_name'])
                main_type = '卡阻' if d['block_cnt'] > d['trip_cnt'] else '跳闸' if d['trip_cnt'] > 0 else '预警'
                lines.append(f"| {num}号 | {d['cnt']} | {main_type} | 现场检查并评估更换 |")
        else:
            lines.append("本月无频繁报警设备，暂无更换建议。")
    lines.append("")
    return '\n'.join(lines)


def build_current_analysis_section(current_data):
    lines = ["## 电流状态分析\n"]
    if not current_data:
        lines.append("本月未获取到足够的电流数据进行分析。\n")
        return '\n'.join(lines)

    # 电流波动分析
    lines.append("### 电流波动分析\n")
    lines.append("电流波动幅度反映辊道运行平稳性，波动越大说明机械或电气问题越突出。以下基于采样时段内各辊道电流最大值与最小值之差计算。\n")

    amp_sorted = sorted(current_data.items(), key=lambda x: x[1]['amplitude'], reverse=True)
    if amp_sorted:
        amps = [v['amplitude'] for _, v in amp_sorted]
        q1, q3 = np.percentile(amps, 25), np.percentile(amps, 75)
        iqr = q3 - q1
        upper = q3 + 1.5 * iqr
        med = float(np.median(amps))
        lines.append(f"全部辊道电流波动中位数为 **{med:.2f}A**，正常波动上界（IQR×1.5）为 **{upper:.2f}A**。")
        outliers = [name for name, v in amp_sorted if v['amplitude'] > upper]
        if outliers:
            lines.append(f"以下辊道波动超出正常范围：{', '.join(str(roller_number(n)) + '号' for n in outliers)}，建议关注。\n")
        else:
            lines.append("所有辊道电流波动均在正常范围内。\n")

    lines.append("**电流波动 TOP5**：\n")
    lines.append("| 序号 | 辊道号 | 波动幅度(A) | 最大电流(A) | 最小电流(A) |")
    lines.append("|------|--------|------------|------------|------------|")
    for i, (name, v) in enumerate(amp_sorted[:5], 1):
        lines.append(f"| {i} | {roller_number(name)} | {v['amplitude']:.2f} | {v['max_current']:.2f} | {v['min_current']:.2f} |")
    lines.append("")

    # 工作电流分布
    lines.append("### 工作电流分布（标高参考）\n")
    lines.append("平均工作电流可间接反映辊道标高状态，电流偏高通常意味着标高偏高或负载偏大。\n")
    height_sorted = sorted(current_data.items(), key=lambda x: x[1]['avg_current'], reverse=True)
    if height_sorted:
        currents = [v['avg_current'] for _, v in height_sorted]
        q1, q3 = np.percentile(currents, 25), np.percentile(currents, 75)
        iqr = q3 - q1
        upper = q3 + 1.5 * iqr
        med = float(np.median(currents))
        lines.append(f"全部辊道平均工作电流中位数为 **{med:.2f}A**，分布范围为 {min(currents):.2f}A ~ {max(currents):.2f}A。")
        outliers_h = [(name, v) for name, v in height_sorted if v['avg_current'] > upper]
        if outliers_h:
            nums = ', '.join(f"{roller_number(n)}号" for n, _ in outliers_h)
            lines.append(f"以下辊道平均电流偏高（超过 {upper:.2f}A），建议点检时关注标高：{nums}。\n")
        else:
            lines.append("所有辊道平均工作电流分布均匀，无明显异常。\n")

    lines.append("**平均电流 TOP5**：\n")
    lines.append("| 序号 | 辊道号 | 平均电流(A) | 波动幅度(A) |")
    lines.append("|------|--------|------------|------------|")
    for i, (name, v) in enumerate(height_sorted[:5], 1):
        lines.append(f"| {i} | {roller_number(name)} | {v['avg_current']:.2f} | {v['amplitude']:.2f} |")
    lines.append("")

    return '\n'.join(lines)


# ==================== AI 分段生成 ====================
def build_data_summary(data, current_data, ehm_data, year, month):
    """按维度构建各段 AI 分析所需的数据摘要"""
    total = data['total']
    avg_dur = sum(a['duration'] for a in data['alerts']) / max(total, 1)
    total_dur = sum(a['duration'] for a in data['alerts'])
    device_count = len(data['device_stats'])

    alert_info = f"{year}年{month}月报警总数{total}条，涉及{device_count}台设备，"
    alert_info += f"已确认{data['confirmed']}条，未确认{data['unconfirmed']}条，"
    alert_info += f"平均持续{avg_dur:.1f}秒，累计故障{total_dur:.0f}秒。\n"
    alert_info += "类型分布：\n"
    for t in data['type_stats']:
        pct = t['cnt'] / max(total, 1) * 100
        alert_info += f"  {t['alert_type']}: {t['cnt']}次({pct:.1f}%), 平均持续{float(t['avg_dur'] or 0):.1f}秒, 最大{float(t['max_dur'] or 0):.1f}秒\n"

    device_info = "设备排名TOP10：\n"
    for i, d in enumerate(data['device_stats'][:10], 1):
        grp, seq = instance_to_group(d['instance_name'])
        name = f"{d['instance_name']}({grp}/{seq})" if grp else d['instance_name']
        device_info += f"  {i}. {name}: 共{d['cnt']}次(跳闸{d['trip_cnt']}/卡阻{d['block_cnt']}/预警{d['trend_cnt']}), "
        device_info += f"平均持续{float(d['avg_dur'] or 0):.1f}秒, 最大{float(d['max_dur'] or 0):.1f}秒\n"

    current_info = ""
    if current_data:
        amp_sorted = sorted(current_data.items(), key=lambda x: x[1]['amplitude'], reverse=True)
        amps = [v['amplitude'] for _, v in amp_sorted]
        med = float(np.median(amps)) if amps else 0
        current_info = f"整月电流波动中位数{med:.2f}A，采样{sum(v['sample_count'] for v in current_data.values())}条。\n"
        current_info += "波动TOP10：\n"
        for i, (n, v) in enumerate(amp_sorted[:10], 1):
            current_info += f"  {i}. 辊道{roller_number(n)}: 波动={v['amplitude']}A, 均流={v['avg_current']}A, "
            current_info += f"最大={v['max_current']}A, 最小={v['min_current']}A\n"
        height_sorted = sorted(current_data.items(), key=lambda x: x[1]['avg_current'], reverse=True)
        currents = [v['avg_current'] for _, v in height_sorted]
        if currents:
            current_info += f"\n平均电流范围: {min(currents):.2f}A ~ {max(currents):.2f}A, 中位数{float(np.median(currents)):.2f}A\n"
        current_info += "均流TOP10：\n"
        for i, (n, v) in enumerate(height_sorted[:10], 1):
            current_info += f"  {i}. 辊道{roller_number(n)}: 均流={v['avg_current']}A, 波动={v['amplitude']}A\n"

    ehm_info = ""
    if ehm_data and ehm_data.get('replace'):
        rd = ehm_data['replace']
        ehm_info = f"本月更换: 辊道{rd.get('rollReplacedMonth',0)}台, 电机{rd.get('motorReplacedMonth',0)}台\n"
        ehm_info += f"当前预警: 辊道{rd.get('rollWarn',0)}台, 电机{rd.get('motorWarn',0)}台\n"
        ehm_info += f"当前超期: 辊道{rd.get('rollOver',0)}台, 电机{rd.get('motorOver',0)}台\n"
        abnormal = ehm_data.get('abnormal_rollers', [])
        overdue = [r for r in abnormal if r.get('motor_status') == '超期']
        if overdue:
            ehm_info += "超期电机TOP5: "
            for r in overdue[:5]:
                ehm_info += f"{r['grp']}/{r['seq']}(使用率{r.get('motor_ratio')}%, 已用{r.get('motor_days',0):.0f}天) "
            ehm_info += "\n"

    return {
        'alert': alert_info,
        'device': device_info,
        'current': current_info,
        'ehm': ehm_info,
    }


AI_SECTIONS = [
    {
        'title': '报警信息分析',
        'data_keys': ['alert'],
        'prompt_tpl': '根据以下{year}年{month}月报警数据，写一段200-300字的中文报警信息分析。'
                      '要求：分析报警总体趋势、各类型占比和特点、时间分布规律。直接输出分析内容，不要标题编号。',
    },
    {
        'title': '重点设备诊断',
        'data_keys': ['device'],
        'prompt_tpl': '根据以下{year}年{month}月设备报警排名数据，写一段200-300字的中文重点设备诊断分析。'
                      '要求：指出故障最多的设备、分析其故障模式、评估风险等级。直接输出分析内容，不要标题编号。',
    },
    {
        'title': '电流趋势分析',
        'data_keys': ['current'],
        'prompt_tpl': '根据以下{year}年{month}月整月电流采样数据，写一段200-300字的中文电流趋势分析。'
                      '要求：分析电流波动情况、均流分布特点、是否存在异常辊道。直接输出分析内容，不要标题编号。',
    },
    {
        'title': '设备健康与维护建议',
        'data_keys': ['device', 'ehm'],
        'prompt_tpl': '根据以下{year}年{month}月设备报警和EHM设备状态数据，写一段200-300字的中文维护建议。'
                      '要求：结合报警频次和设备超期/预警情况，给出具体维护优先级和建议。直接输出分析内容，不要标题编号。',
    },
    {
        'title': '下月关注设备',
        'data_keys': ['alert', 'device', 'current', 'ehm'],
        'prompt_tpl': '根据以下{year}年{month}月全部运维数据摘要，写一段150-200字的中文下月关注设备清单。'
                      '要求：列出下月需要重点监控的3-5台设备，并说明原因。直接输出分析内容，不要标题编号。',
    },
]


def generate_ai_analysis(data_summary, year, month, model=OLLAMA_MODEL):
    """分段生成 AI 分析，每段独立调用 Ollama"""
    print(f"  分 {len(AI_SECTIONS)} 段生成 AI 分析...")
    sections = []
    for i, sec in enumerate(AI_SECTIONS, 1):
        sec_data = '\n'.join(data_summary.get(k, '') for k in sec['data_keys'])
        prompt = sec['prompt_tpl'].format(year=year, month=month)
        full_prompt = f"{prompt}\n\n数据：\n{sec_data}"

        print(f"    [{i}/{len(AI_SECTIONS)}] 生成「{sec['title']}」...", end=' ')
        result = call_ollama(full_prompt, model)
        if result:
            result = result.strip()
            sections.append(f"### {sec['title']}\n\n{result}")
            print(f"✅ {len(result)}字符")
        else:
            sections.append(f"### {sec['title']}\n\n*（AI 分析未生成）*")
            print("⚠ 未生成")

    return '\n\n'.join(sections)


def call_ollama(prompt, model=OLLAMA_MODEL, max_retries=2):
    """调用 Ollama 生成 AI 分析，支持重试"""
    print(f"  调用 Ollama ({model}) 生成 AI 分析...")
    for attempt in range(1, max_retries + 1):
        try:
            full_prompt = f'/no_think\n{prompt}'
            resp = requests.post(OLLAMA_URL, json={
                'model': model, 'prompt': full_prompt, 'stream': False,
                'options': {'temperature': 0.3, 'num_predict': 4096},
            }, timeout=1800)
            if resp.status_code != 200:
                print(f"  ⚠ Ollama 返回 {resp.status_code}")
                if attempt < max_retries:
                    print(f"    第 {attempt} 次重试...")
                    time.sleep(5)
                    continue
                return None
            result = resp.json()
            response = result.get('response', '')
            if not response and result.get('thinking'):
                response = result['thinking']
            if not response:
                return None
            # 后处理: 清理思维链内容
            response = _strip_thinking(response)
            response = _clean_ai_output(response)
            return response if response else None
        except requests.exceptions.ConnectionError:
            print("  ⚠ 无法连接 Ollama，请确认 ollama serve 已运行")
            return None
        except requests.exceptions.Timeout:
            print(f"  ⚠ Ollama 超时 (1800s)")
            if attempt < max_retries:
                print(f"    第 {attempt} 次重试...")
                time.sleep(5)
                continue
            return None
        except Exception as e:
            print(f"  ⚠ Ollama 调用失败: {e}")
            if attempt < max_retries:
                print(f"    第 {attempt} 次重试...")
                time.sleep(5)
                continue
            return None
    return None


def _strip_thinking(text):
    """清理 qwen3.5 思维链模型可能输出的思考过程文本"""
    thinking_markers = [
        'Thinking Process:', 'Thinking process:',
        'Let me analyze', "Let's analyze",
    ]
    has_thinking = any(marker in text for marker in thinking_markers)
    if not has_thinking:
        return text

    # 策略1: 查找 Final Answer / 最终答案 标记
    for marker in ['Final Answer:', '**Final Answer:**', '最终答案', 'Final Output:']:
        idx = text.find(marker)
        if idx >= 0:
            after = text[idx + len(marker):].strip()
            if len(after) > 50:
                return after

    # 策畧2: 找到思维过程结束后的中文正文
    # 思维过程通常是编号列表/英文/标记，正文是密集的中文段落
    lines = text.split('\n')
    chinese_block_start = None
    chinese_consecutive = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        # 跳过思维链常见的编号行和英文行
        if re.match(r'^\s*\d+[\.\)]\s', stripped) or re.match(r'^\s*[*\-]\s', stripped):
            chinese_consecutive = 0
            continue
        # 检查是否为密集中文行（≥10个中文字符且中文占比高）
        chinese_chars = len(re.findall(r'[\u4e00-\u9fff]', stripped))
        total_chars = len(stripped)
        if total_chars > 0 and chinese_chars >= 10 and chinese_chars / total_chars > 0.5:
            chinese_consecutive += 1
            if chinese_consecutive >= 2 and chinese_block_start is None:
                # 找到连续2行密集中文，这里就是正文开始
                chinese_block_start = i - 1
        else:
            if chinese_block_start is None:
                chinese_consecutive = 0

    if chinese_block_start is not None:
        cleaned = '\n'.join(lines[chinese_block_start:]).strip()
        if len(cleaned) > 50:
            return cleaned

    # 策略3: 查找中文标题
    match = re.search(r'\n(## [\u4e00-\u9fff])', text)
    if match:
        cleaned = text[match.start():].strip()
        if len(cleaned) > 50:
            return cleaned

    # 策略4 (降级): 提取所有包含中文的行，过滤思考残余
    chinese_lines = []
    for line in text.split('\n'):
        stripped = line.strip()
        if re.match(r'^\s*\d+[\.\)]\s', stripped) or re.match(r'^\s*[*\-]\s', stripped):
            continue
        if re.match(r'^\s*(?:Analyze|Evaluate|Draft|Task|Input|Length|Requirement|Note|Key|Refin|Wait|Let|I should|I need|This is|Sum|Total|Attempt|Character|Trim)', stripped, re.IGNORECASE):
            continue
        if re.search(r'(?:Draft|Revised|Refined|Attempt|Trimming|Refining|Rewriting|Adjusting)', stripped):
            chinese_in_line = len(re.findall(r'[\u4e00-\u9fff]', stripped))
            if chinese_in_line < 20:
                continue
        chinese_chars = len(re.findall(r'[\u4e00-\u9fff]', stripped))
        if chinese_chars >= 5:
            chinese_lines.append(stripped)
    if chinese_lines:
        cleaned = '\n'.join(chinese_lines).strip()
        if len(cleaned) > 30:
            return cleaned

    return text


def _dedup_sentences(line):
    """句级去重：检测重复句子并截断"""
    # 按中文句号分割
    sentences = re.split(r'([。！？])', line)
    # 重新配对句子与标点
    paired = []
    i = 0
    while i < len(sentences):
        s = sentences[i]
        if i + 1 < len(sentences) and sentences[i + 1] in ('。', '！', '？'):
            paired.append(s + sentences[i + 1])
            i += 2
        else:
            if s:
                paired.append(s)
            i += 1
    if not paired:
        return line

    seen_bigrams = []
    unique = []
    # 全文字符集（用于检测改写式重复）
    all_cn_chars = set()

    def _bigrams(s):
        """提取中文字符的连续二字组合"""
        cn_chars = re.findall(r'[\u4e00-\u9fff]', s)
        return set(tuple(cn_chars[i:i+2]) for i in range(len(cn_chars) - 1)) if len(cn_chars) > 1 else set()

    def _is_similar(s, threshold=0.5):
        """检查句子是否与已有句子相似（bigram级）"""
        bg = _bigrams(s)
        if not bg:
            return False
        for prev_bg in seen_bigrams:
            overlap = len(bg & prev_bg)
            if overlap / max(len(bg), 1) > threshold:
                return True
        return False

    def _is_paraphrase(s, threshold=0.65):
        """检查句子是否是已有内容的改写（字符级重叠）"""
        if not all_cn_chars:
            return False
        chars = set(re.findall(r'[\u4e00-\u9fff]', s))
        if not chars:
            return False
        overlap = len(chars & all_cn_chars)
        return overlap / len(chars) > threshold

    for sent in paired:
        # 去掉引号包裹（含中英文引号）
        clean = sent.strip().strip('""\'\'\u201c\u201d\u300c\u300d')
        cn = len(re.findall(r'[\u4e00-\u9fff]', clean))
        # 跳过短句子中的元内容（Total、->、Cut:等）
        if cn < 10 and re.search(r'(?:Total|->|Cut:|\d+\s*chars?|\(\d+\))', clean, re.IGNORECASE):
            continue
        if cn < 3:
            unique.append(sent)
            continue
        fp = re.sub(r'[\s""\'\'\u201c\u201d]+', '', clean)[:20]
        bg = _bigrams(clean)
        if bg and (_is_similar(clean) or _is_paraphrase(clean)):
            break
        seen_bigrams.append(bg)
        all_cn_chars.update(re.findall(r'[\u4e00-\u9fff]', clean))
        unique.append(clean)
    return ''.join(unique)


def _clean_ai_output(text):
    """清理 AI 输出：提取首个有效段落，去重并去除思维链残余"""
    # 预处理: 截断 Draft 标记后的内容
    draft_match = re.search(r'\*?Draft:?\*?\s', text)
    if draft_match:
        before = text[:draft_match.start()].strip()
        if len(before) > 50:
            text = before

    # 逐行扫描，提取首个有效中文内容，遇到重复即停
    clean_lines = []
    seen = set()

    def _fingerprint(s):
        """取前40个字符作为指纹用于去重"""
        clean = re.sub(r'\s+', '', s)[:40]
        return clean

    for raw_line in text.split('\n'):
        line = raw_line.strip()
        if not line:
            continue

        cn = len(re.findall(r'[\u4e00-\u9fff]', line))
        if cn < 5:
            continue

        # 检查重复（前40字符指纹）
        fp = _fingerprint(line)
        if fp in seen:
            break

        # 检查是否含思维链标记
        if re.match(r'(?:Wait|Let me|Let\'s|I should|I need|It seems|One |Remove |Change |Looks |Also|Total|Cut\s|Note:|Key)', line, re.IGNORECASE):
            break
        if re.search(r'\*{0,2}(?:Draft|Revised|Refined|Expansion|Count|Attempt|Trimming|Refining|Rewriting)\*{0,2}\s*[:：]?', line, re.IGNORECASE):
            continue
        if re.match(r'^\s*(?:\d+\s*\+\s*\d+|\(\d+\))', line):
            continue

        # 清理行内残余字符计数 (29), (78字符) 等
        line = re.sub(r'\s*[\(\uff08]\s*\d+\s*(?:chars?|characters?|字符|字)?\s*[\)\uff09]\s*', '', line)
        # 清理行内 "Total: ..." 残余
        line = re.sub(r'Total:.*$', '', line).strip()
        # 清理行内 "Change ... to ... (save N chars)" 残余
        line = re.sub(r'Change\s+".*?"\s+to\s+".*?".*$', '', line, flags=re.IGNORECASE).strip()
        line = re.sub(r'Remove\s+".*?".*$', '', line, flags=re.IGNORECASE).strip()

        # 句级去重：处理同一行内重复段落
        line = _dedup_sentences(line)
        if not line:
            continue

        seen.add(fp)
        clean_lines.append(line)

    if not clean_lines:
        return text.strip()

    result = ''.join(clean_lines)
    return result.strip()


# ==================== 报告组装 ====================
def generate_report(year, month, data, current_data, ehm_data=None, ai_analysis=None):
    sections = []
    sections.append(build_cover(year, month))
    sections.append(build_disclaimers())
    sections.append(build_fault_scope())
    sections.append(build_stats_section(data, year, month))
    sections.append(build_alert_detail_table(data))
    sections.append(build_replacement_section(data, year, month, ehm_data))
    sections.append(build_current_analysis_section(current_data))

    if ai_analysis:
        sections.append("## AI 运维分析\n")
        sections.append(ai_analysis)
        sections.append("")

    sections.append("---\n*本报告由 ESP 层冷辊道智能监控系统自动生成*")
    return '\n'.join(sections)


def main():
    parser = argparse.ArgumentParser(description='ESP层冷辊道月度分析报告')
    parser.add_argument('--month', help='指定月份 YYYY-MM')
    parser.add_argument('--no-ai', action='store_true', help='不调用AI')
    parser.add_argument('--model', default=OLLAMA_MODEL)
    parser.add_argument('--output', choices=['md', 'docx'], default='md')
    parser.add_argument('--no-current', action='store_true', help='跳过电流分析')
    args = parser.parse_args()

    if args.month:
        year, month = map(int, args.month.split('-'))
    else:
        today = datetime.date.today()
        year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)

    print(f"{'='*60}\nESP层冷辊道月度分析报告生成\n{'='*60}")
    print(f"报告月份：{year}年{month}月")

    start, end = get_month_range(year, month)
    print(f"时间范围：{start} ~ {end}\n")

    print("📊 正在查询月度报警数据...")
    data = query_monthly_data(start, end)
    print(f"  查询到 {data['total']} 条报警记录")

    current_data = {}
    if not args.no_current:
        print("\n📈 正在获取电流数据...")
        top_rollers = [d['instance_name'] for d in data.get('device_stats', [])[:20]]
        current_data = fetch_current_analysis(year, month, top_rollers)

    print("\n🔧 正在获取 EHM 设备数据...")
    ehm_data = fetch_ehm_stats()

    data_summary_for_ai = None
    ai_analysis = None
    if not args.no_ai:
        print("\n🤖 正在调用 AI 生成分析...")
        data_summary_for_ai = build_data_summary(data, current_data, ehm_data, year, month)
        ai_analysis = generate_ai_analysis(data_summary_for_ai, year, month, args.model)
        if ai_analysis:
            print(f"  ✅ AI 分析全部完成")
        else:
            print("  ⚠ AI 分析未生成")

    print("\n📄 正在组装报告...")
    report = generate_report(year, month, data, current_data, ehm_data, ai_analysis)

    os.makedirs(REPORT_DIR, exist_ok=True)

    if args.output == 'docx':
        try:
            from docx import Document
            from docx.shared import Pt
            from docx.enum.text import WD_ALIGN_PARAGRAPH
            doc = Document()
            style = doc.styles['Normal']
            style.font.name = '微软雅黑'
            style.font.size = Pt(11)

            # 收集表格行用于渲染 Word 表格
            md_lines = report.split('\n')
            table_buf = []

            def flush_table():
                if len(table_buf) >= 3:
                    header = [c.strip() for c in table_buf[0].split('|')[1:-1]]
                    rows_data = []
                    for tl in table_buf[2:]:
                        cells = [c.strip() for c in tl.split('|')[1:-1]]
                        rows_data.append(cells)
                    if header and rows_data:
                        tbl = doc.add_table(rows=1 + len(rows_data), cols=len(header))
                        tbl.style = 'Table Grid'
                        for j, h in enumerate(header):
                            tbl.rows[0].cells[j].text = h
                        for ri, rd in enumerate(rows_data):
                            for j, c in enumerate(rd):
                                if j < len(header):
                                    tbl.rows[ri + 1].cells[j].text = c
                        doc.add_paragraph('')
                table_buf.clear()

            def add_formatted_para(doc, text, style=None):
                """添加段落并处理 **粗体** 和 *斜体* 标记"""
                p = doc.add_paragraph(style=style) if style else doc.add_paragraph()
                # 按 ** 分割处理粗体
                parts = re.split(r'\*\*', text)
                for i, part in enumerate(parts):
                    if i % 2 == 1:
                        # 粗体部分
                        p.add_run(part).bold = True
                    else:
                        # 普通文本，检查 *斜体*
                        italic_parts = re.split(r'(?<!\*)\*(?!\*)', part)
                        for j, ip in enumerate(italic_parts):
                            if j % 2 == 1:
                                p.add_run(ip).italic = True
                            else:
                                if ip:
                                    p.add_run(ip)
                return p

            for line in md_lines:
                s = line.strip()
                if s.startswith('|') and s.endswith('|') and len(s) > 2:
                    table_buf.append(s)
                    continue
                else:
                    flush_table()
                if not s or s == '---':
                    continue
                if s.startswith('# '):
                    p = doc.add_heading(s[2:], level=0)
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                elif s.startswith('## '):
                    doc.add_heading(s[3:], level=1)
                elif s.startswith('### '):
                    doc.add_heading(s[4:], level=2)
                elif s.startswith('- '):
                    add_formatted_para(doc, s[2:], style='List Bullet')
                elif s.startswith('**') and s.endswith('**'):
                    p = doc.add_paragraph()
                    p.add_run(s[2:-2]).bold = True
                elif '**' in s:
                    add_formatted_para(doc, s)
                elif s.startswith('*') and s.endswith('*'):
                    p = doc.add_paragraph()
                    p.add_run(s.strip('*')).italic = True
                else:
                    doc.add_paragraph(s)
            flush_table()

            filename = f"日照1#ESP层冷辊道电机电流分析月度报告{year}年{month:02d}月.docx"
            filepath = os.path.join(REPORT_DIR, filename)
            try:
                doc.save(filepath)
            except PermissionError:
                # 文件被占用，加时间戳
                ts = datetime.datetime.now().strftime('%m%d_%H%M')
                filename = f"日照1#ESP层冷辊道电机电流分析月度报告{year}年{month:02d}月_{ts}.docx"
                filepath = os.path.join(REPORT_DIR, filename)
                doc.save(filepath)
            print(f"  ✅ Word 报告已保存: {filepath}")
        except ImportError:
            print("  ⚠ python-docx 未安装，回退到 Markdown")
            args.output = 'md'

    if args.output == 'md':
        filepath = os.path.join(REPORT_DIR, f"月度报告_{year}_{month:02d}.md")
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(report)
        print(f"  ✅ Markdown 报告已保存: {filepath}")

    print(f"\n{'='*60}\n报告生成完成！\n{'='*60}")


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(f"❌ 生成失败: {e}")
        import traceback
        traceback.print_exc()
