# -*- coding: utf-8 -*-
"""
fetch_data.py — 从 EHM 在役备件接口拉取 1#ESP 层冷辊道 + 电机数据
关联 → 去重 → 统计 → 导出 CSV → 生成 HTML

用法:
  python fetch_data.py           # 在线模式：从 EHM API 拉取最新数据
  python fetch_data.py --cache   # 离线模式：使用缓存数据生成页面
"""

import json
import sys
import os
import time
import math
import csv
import statistics
from datetime import datetime
from collections import defaultdict
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

# ── 配置 ─────────────────────────────────────────────
API_URL = 'https://ehm.rizhaosteel.com/device/material/material/api/online/get/page'
PAGE_SIZE = 500
REQUEST_INTERVAL = 0.5   # 请求间隔（秒）
MAX_RETRIES = 3           # 最大重试次数
ROLLER_BASE_DAYS = 1637   # 辊道基准天数（实际更换周期中位数）
MOTOR_BASE_DAYS = 730     # 电机基准天数
ROLLER_MAT_CODE = '22103620010049'  # 层冷辊道光辊
MOTOR_MAT_CODE = '29106040030014'   # 辊道变频电机
ESP_PATH_PREFIX = '1#ESP'           # nodePath[2]
AREA_KEYWORD = '层流冷却'            # nodePath[3]

# ── 工具函数 ──────────────────────────────────────────
def api_post(page, size):
    """发送一页 POST 请求，返回 JSON dict"""
    body = json.dumps({
        'currentPage': page,
        'pageSize': size,
    }).encode('utf-8')
    req = Request(API_URL, data=body, headers={
        'Content-Type': 'application/json',
    })
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urlopen(req, timeout=60) as resp:
                raw = resp.read().decode('utf-8')
                data = json.loads(raw)
                if data.get('code') == '0':
                    return data
                else:
                    print(f'  [重试 {attempt}/{MAX_RETRIES}] code={data.get("code")}, '
                          f'msg={data.get("message", "")}')
        except (URLError, HTTPError) as e:
            print(f'  [重试 {attempt}/{MAX_RETRIES}] 网络错误: {e}')
        if attempt < MAX_RETRIES:
            wait = REQUEST_INTERVAL * attempt
            print(f'  等待 {wait:.1f}s ...')
            time.sleep(wait)
    return None


def fetch_all():
    """分页拉取全量数据"""
    print('=' * 60)
    print('第 1 步：拉取全量数据')
    print('=' * 60)

    # 先拉第一页拿 totalCount
    result = api_post(1, PAGE_SIZE)
    if result is None:
        raise RuntimeError('首页请求失败')

    total = result['data']['totalCount']
    total_pages = math.ceil(total / PAGE_SIZE)
    print(f'  总记录数: {total}, 分页: {total_pages} 页 x {PAGE_SIZE} 条')

    all_rows = list(result['data']['rows'])
    print(f'  第 1 页: {len(result["data"]["rows"])} 条')

    for page in range(2, total_pages + 1):
        time.sleep(REQUEST_INTERVAL)
        result = api_post(page, PAGE_SIZE)
        if result is None:
            print(f'  !! 第 {page} 页拉取失败，跳过')
            continue
        rows = result['data']['rows']
        all_rows.extend(rows)
        if page % 50 == 0 or page == total_pages:
            print(f'  第 {page}/{total_pages} 页: 累计 {len(all_rows)} 条')

    print(f'  拉取完成: 共 {len(all_rows)} 条')
    return all_rows


def parse_node_path(row):
    """解析 nodePath，返回段列表"""
    np = row.get('nodePath', '') or ''
    return [s.strip() for s in np.split('/') if s.strip()]


def is_esp_layer_cooling(segments):
    """判断是否属于 1#ESP 层流冷却区域"""
    if len(segments) < 4:
        return False
    # nodePath[2] 应包含 '1#ESP'，nodePath[3] 应包含 '层流冷却'
    return ESP_PATH_PREFIX in segments[2] and AREA_KEYWORD in segments[3]


def is_device_node(segments):
    """判断是否为设备节点（序号段是纯数字）"""
    if len(segments) < 6:
        return False
    return segments[5].isdigit()


def classify_records(all_rows):
    """
    第 2 步：筛选 1#ESP 层流冷却区域的辊道和电机记录
    返回 (roller_records, motor_records)
    """
    print()
    print('=' * 60)
    print('第 2 步：筛选辊道 + 电机记录')
    print('=' * 60)

    roller_records = []
    motor_records = []
    skip_count = 0

    for row in all_rows:
        segments = parse_node_path(row)
        if not is_esp_layer_cooling(segments):
            continue
        if not is_device_node(segments):
            skip_count += 1
            continue

        mat_code = row.get('matCode', '') or ''
        grp = segments[4]      # G1/G2/G3
        seq = int(segments[5])  # 序号
        node_code = row.get('nodeCode', '') or ''

        record = {
            'grp': grp,
            'seq': seq,
            'nodeCode': node_code,
            'matCode': mat_code,
            'entityCode': row.get('entityCode', '') or '',
            'isDownload': row.get('isDownload', ''),
            'uploadTime': row.get('uploadTime', '') or '',
            'onlineDuration': float(row.get('onlineDuration', 0) or 0),
            'nodePath': '/'.join(segments),
            'entityType': row.get('entityType', ''),
            'segments': segments,
        }

        if mat_code.startswith('2210362'):
            # 辊道本体
            roller_records.append(record)
        elif mat_code.startswith('2910604'):
            # 电机
            motor_records.append(record)

    print(f'  辊道本体记录: {len(roller_records)} 条')
    print(f'  电机记录:     {len(motor_records)} 条')
    print(f'  跳过非设备节点: {skip_count} 条')

    return roller_records, motor_records


def deduplicate(records, label):
    """
    第 3 步：去重
    - 在役(isDownload=0)记录按 (grp, seq) 去重，取 onlineDuration 最大者
    - 同时统计每个 nodeCode 的历史上线次数（含已下机）
    """
    print()
    print('=' * 60)
    print(f'第 3 步：去重 — {label}')
    print('=' * 60)

    # 统计每个 nodeCode 的全部记录数（历史上线次数）
    node_history_count = defaultdict(int)
    for r in records:
        if r['nodeCode']:
            node_history_count[r['nodeCode']] += 1

    # 只看当前在役的
    online = [r for r in records if str(r['isDownload']) == '0']
    print(f'  在役记录: {len(online)} / {len(records)} (含已下机)')

    # 按 (grp, seq) 去重，取 onlineDuration 最大者
    best = {}
    for r in online:
        key = (r['grp'], r['seq'])
        if key not in best or r['onlineDuration'] > best[key]['onlineDuration']:
            best[key] = r

    deduped = sorted(best.values(), key=lambda r: (r['grp'], r['seq']))
    print(f'  去重后: {len(deduped)} 个')

    # 分组统计
    grp_counts = defaultdict(int)
    for r in deduped:
        grp_counts[r['grp']] += 1
    for g in sorted(grp_counts.keys()):
        print(f'    {g}: {grp_counts[g]} 个')

    return deduped, node_history_count


def associate(rollers, motors, roller_hist, motor_hist):
    """
    第 4 步：关联辊道与电机
    关联键：(grp, seq)
    """
    print()
    print('=' * 60)
    print('第 4 步：辊道-电机关联')
    print('=' * 60)

    motor_map = {}
    for m in motors:
        key = (m['grp'], m['seq'])
        motor_map[key] = m

    pairs = []
    no_motor = []
    for r in rollers:
        key = (r['grp'], r['seq'])
        m = motor_map.get(key)
        if m:
            pairs.append((r, m))
        else:
            pairs.append((r, None))
            no_motor.append(f'{r["grp"]}/{r["seq"]}')

    print(f'  可关联: {len(pairs) - len(no_motor)} 个')
    print(f'  只有辊道无电机: {len(no_motor)} 个: {", ".join(no_motor)}')

    # 验证关联规律：子件 nodeCode = 父件 nodeCode + "01"
    match_count = 0
    for r, m in pairs:
        if m and m['nodeCode'] and r['nodeCode']:
            if m['nodeCode'] == r['nodeCode'] + '01':
                match_count += 1
    if pairs and (len(pairs) - len(no_motor)) > 0:
        print(f'  nodeCode 关联验证: {match_count}/{len(pairs) - len(no_motor)} 符合')

    return pairs, no_motor


def calc_status(days, base_days):
    """计算状态"""
    if days is None:
        return '—'
    usage = days / base_days
    if usage >= 1.0:
        return '超期'
    elif usage >= 0.8:
        return '预警'
    else:
        return '正常'


def build_table_data(pairs, roller_hist, motor_hist):
    """
    第 5 步：构建表格数据
    """
    print()
    print('=' * 60)
    print('第 5 步：构建表格数据')
    print('=' * 60)

    table_data = []
    motor_over = motor_warn = motor_ok = motor_na = 0
    roll_over = roll_warn = roll_ok = 0

    for r, m in pairs:
        # 辊道数据
        roll_days = round(r['onlineDuration'], 1)
        roll_status = calc_status(roll_days, ROLLER_BASE_DAYS)
        roll_upload = r['uploadTime'][:10] if r['uploadTime'] else ''

        # 辊道历史上线次数
        r_hist = roller_hist.get(r['nodeCode'], 0)

        # 电机数据
        if m:
            motor_days = round(m['onlineDuration'], 1)
            motor_status = calc_status(motor_days, MOTOR_BASE_DAYS)
            motor_upload = m['uploadTime'][:10] if m['uploadTime'] else ''
            m_hist = motor_hist.get(m['nodeCode'], 0)
            motor_code = m['nodeCode']
        else:
            motor_days = None
            motor_status = '—'
            motor_upload = ''
            m_hist = 0
            motor_code = None

        # 统计
        if motor_status == '超期':
            motor_over += 1
        elif motor_status == '预警':
            motor_warn += 1
        elif motor_status == '正常':
            motor_ok += 1
        else:
            motor_na += 1

        if roll_status == '超期':
            roll_over += 1
        elif roll_status == '预警':
            roll_warn += 1
        else:
            roll_ok += 1

        entry = {
            'grp': r['grp'],
            'seq': r['seq'],
            'roll_code': r['nodeCode'],
            'roll_upload': roll_upload,
            'roll_days': roll_days,
            'roll_status': roll_status,
            'roll_entity': r['entityCode'],
            'roll_hist': r_hist,
            'motor_code': motor_code,
            'motor_upload': motor_upload,
            'motor_days': motor_days,
            'motor_status': motor_status,
            'motor_entity': m['entityCode'] if m else None,
            'motor_creator': None,
            'motor_hist': m_hist,
        }
        table_data.append(entry)

    print(f'  电机：超期 {motor_over} / 预警 {motor_warn} / 正常 {motor_ok} / 无电机 {motor_na}')
    print(f'  辊道：超期 {roll_over} / 预警 {roll_warn} / 正常 {roll_ok}')
    print(f'  总计: {len(table_data)} 行')

    return table_data


def export_csv(table_data, filename='roller_motor_status.csv'):
    """导出 CSV（utf-8-sig 编码，Excel 兼容）"""
    print()
    print('=' * 60)
    print(f'第 6 步：导出 CSV → {filename}')
    print('=' * 60)

    headers = [
        '组', '辊道', '电机上线日期', '电机在线(天)', '电机状态', '电机历史上线',
        '辊道上线日期', '辊道在线(天)', '辊道状态', '辊道历史上线',
        '辊道运行里程', '累计报警(两次)', '最新报警',
        '电机编码', '辊道编码',
    ]

    with open(filename, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for row in table_data:
            writer.writerow([
                row['grp'],
                row['seq'],
                row['motor_upload'] or '',
                f"{row['motor_days']:.1f}" if row['motor_days'] is not None else '',
                row['motor_status'],
                row['motor_hist'] if row['motor_hist'] else '',
                row['roll_upload'] or '',
                f"{row['roll_days']:.1f}" if row['roll_days'] is not None else '',
                row['roll_status'],
                row['roll_hist'] if row['roll_hist'] else '',
                '—',  # 里程待接 SCADA
                '—',  # 报警待接报警系统
                '—',  # 同上
                row['motor_code'] or '',
                row['roll_code'] or '',
            ])

    print(f'  已导出 {len(table_data)} 行 → {filename}')


def generate_html(table_data, filename='层冷辊道监控_v3_辊道加电机.html'):
    """生成 HTML 文件，数据内嵌"""
    print()
    print('=' * 60)
    print(f'第 7 步：生成 HTML → {filename}')
    print('=' * 60)

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    data_json = json.dumps(table_data, ensure_ascii=False, indent=None)

    # 统计
    total = len(table_data)
    g_counts = defaultdict(int)
    for r in table_data:
        g_counts[r['grp']] += 1

    motor_over = sum(1 for r in table_data if r['motor_status'] == '超期')
    motor_warn = sum(1 for r in table_data if r['motor_status'] == '预警')
    roll_over = sum(1 for r in table_data if r['roll_status'] == '超期')
    roll_warn = sum(1 for r in table_data if r['roll_status'] == '预警')

    no_motor_list = [f'{r["grp"]}/{r["seq"]}' for r in table_data if r['motor_code'] is None]
    roller_count = total
    motor_count = total - len(no_motor_list)

    html = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>1#ESP 层冷辊道 · 辊道+电机健康度监控</title>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ font-family:"Microsoft YaHei","PingFang SC",sans-serif; background:#f5f6f8; padding:14px; color:#222; font-size:13px; }}
.wrap {{ max-width:1700px; margin:0 auto; background:#fff; border-radius:6px; box-shadow:0 1px 4px rgba(0,0,0,.08); overflow:hidden; }}
.header {{ padding:14px 18px; border-bottom:2px solid #ff7a00; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; }}
.header h1 {{ font-size:17px; font-weight:600; }}
.header .meta {{ font-size:12px; color:#999; }}
.toolbar {{ padding:10px 18px; border-bottom:1px solid #eee; display:flex; gap:8px; align-items:center; flex-wrap:wrap; }}
.tabs {{ display:flex; gap:4px; }}
.tab {{ padding:5px 16px; border:1px solid #ddd; background:#fff; cursor:pointer; border-radius:3px; font-size:13px; color:#555; }}
.tab.active {{ background:#ff7a00; border-color:#ff7a00; color:#fff; }}
.tab .n {{ font-size:11px; opacity:.85; margin-left:3px; }}
.btn {{ padding:5px 14px; border:1px solid #ff7a00; background:#fff; color:#ff7a00; border-radius:3px; cursor:pointer; font-size:13px; }}
.btn:hover {{ background:#fff5e6; }}
.summary {{ margin-left:auto; font-size:12px; color:#666; display:flex; gap:14px; }}
.summary b {{ font-size:14px; }}
.s-over{{color:#d83232;}} .s-warn{{color:#d68a00;}} .s-ok{{color:#2aa845;}}
.scroll {{ overflow:auto; max-height:70vh; }}
table {{ width:100%; border-collapse:collapse; font-size:13px; }}
thead th {{ background:#fafafa; font-weight:600; padding:9px 6px; text-align:center; border-bottom:1px solid #e5e5e5; white-space:nowrap; position:sticky; top:0; z-index:2; color:#333; cursor:pointer; user-select:none; }}
thead th.grp-m {{ background:#fff4e8; }}
thead th.grp-r {{ background:#eaf3ff; }}
thead th .ar {{ color:#ff7a00; font-size:9px; margin-left:2px; opacity:.75; }}
thead th.sort-asc .ar::after {{ content:' ▲'; font-size:8px; }}
thead th.sort-desc .ar::after {{ content:' ▼'; font-size:8px; }}
tbody td {{ padding:7px 6px; border-bottom:1px solid #f0f0f0; text-align:center; white-space:nowrap; }}
tbody tr:nth-child(even){{ background:#fff5e6; }}
tbody tr:hover {{ background:#ffe9cc; }}
td.num{{font-family:Consolas,Menlo,monospace;}}
td.dim{{color:#bbb;}}
td.grp{{color:#888;font-size:12px;}}
td.seq{{font-weight:600;}}
td.c-motor{{background:#fffaf5;}}
td.c-roll{{background:#f7fbff;}}
.st-ok{{color:#2aa845;font-weight:600;}} .st-warn{{color:#d68a00;font-weight:600;}} .st-over{{color:#d83232;font-weight:600;}} .st-na{{color:#bbb;}}
.badge {{ display:inline-block; padding:2px 8px; border-radius:10px; font-size:11px; font-weight:600; }}
.badge-ok {{ background:#e8f8ec; color:#2aa845; }}
.badge-warn {{ background:#fff4e0; color:#d68a00; }}
.badge-over {{ background:#fde8e8; color:#d83232; }}
.badge-na {{ background:#f0f0f0; color:#bbb; }}
td.hist{{color:#ff7a00;text-decoration:underline;cursor:pointer;}}
.footer{{padding:9px 18px;font-size:12px;color:#888;border-top:1px solid #eee;display:flex;gap:16px;flex-wrap:wrap;}}
.note{{padding:8px 18px;background:#fffbf0;border-top:1px solid #ffe9b8;font-size:12px;color:#8a6d00;}}
.legend{{display:flex;gap:16px;font-size:12px;color:#666;padding:8px 18px;border-bottom:1px solid #eee;background:#fcfcfc;}}
.legend i{{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px;}}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <h1>1#ESP 层流冷却 · 辊道 + 电机 健康度监控</h1>
    <div class="meta">数据源 EHM（辊道本体 + 电机双表关联） 刷新：{now_str}</div>
  </div>

  <div class="legend">
    <span><i style="background:#fff4e8"></i>电机字段（matCode {MOTOR_MAT_CODE}，理论 {MOTOR_BASE_DAYS} 天）</span>
    <span><i style="background:#eaf3ff"></i>辊道字段（matCode {ROLLER_MAT_CODE}，基准 {ROLLER_BASE_DAYS} 天＝实际更换中位数）</span>
    <span style="margin-left:auto">关联键：电机编码 = 辊道编码 + "01"</span>
  </div>

  <div class="toolbar">
    <div class="tabs" id="grpTabs">
      <div class="tab active" data-g="all">全部<span class="n">{total}</span></div>
      <div class="tab" data-g="G1">G1<span class="n">{g_counts.get('G1', 0)}</span></div>
      <div class="tab" data-g="G2">G2<span class="n">{g_counts.get('G2', 0)}</span></div>
      <div class="tab" data-g="G3">G3<span class="n">{g_counts.get('G3', 0)}</span></div>
    </div>
    <div class="tabs" id="filterTabs">
      <div class="tab active" data-f="all">全部</div>
      <div class="tab" data-f="over">仅超期</div>
      <div class="tab" data-f="warn">仅预警</div>
    </div>
    <button class="btn" onclick="exportCsv()">导出 CSV</button>
    <div class="summary" id="summaryBar">
      <span>电机超期 <b class="s-over" id="sMo">{motor_over}</b> / 预警 <b class="s-warn" id="sMw">{motor_warn}</b></span>
      <span>辊道超期 <b class="s-over" id="sRo">{roll_over}</b> / 预警 <b class="s-warn" id="sRw">{roll_warn}</b></span>
    </div>
  </div>

  <div class="scroll">
  <table>
    <thead><tr id="headerRow">
      <th data-col="grp" data-type="s">组<span class="ar">↕</span></th>
      <th data-col="seq" data-type="n">辊道<span class="ar">↕</span></th>
      <th class="grp-m" data-col="motor_upload" data-type="s">电机上线日期<span class="ar">↕</span></th>
      <th class="grp-m" data-col="motor_days" data-type="n">电机在线(天)<span class="ar">↕</span></th>
      <th class="grp-m" data-col="motor_status" data-type="s">电机状态<span class="ar">↕</span></th>
      <th class="grp-m" data-col="motor_hist" data-type="n">电机历史上线<span class="ar">↕</span></th>
      <th class="grp-r" data-col="roll_upload" data-type="s">辊道上线日期<span class="ar">↕</span></th>
      <th class="grp-r" data-col="roll_days" data-type="n">辊道在线(天)<span class="ar">↕</span></th>
      <th class="grp-r" data-col="roll_status" data-type="s">辊道状态<span class="ar">↕</span></th>
      <th class="grp-r" data-col="roll_hist" data-type="n">辊道历史上线<span class="ar">↕</span></th>
      <th>辊道运行里程<span class="ar">↕</span></th>
      <th>累计报警<span class="ar">↕</span></th>
      <th>最新报警<span class="ar">↕</span></th>
      <th data-col="motor_code" data-type="s">电机编码</th>
      <th data-col="roll_code" data-type="s">辊道编码</th>
    </tr></thead>
    <tbody id="tb"></tbody>
  </table>
  </div>

  <div class="note">
    辊道运行里程 / 报警计数：EHM 无此数据，需接 SCADA（rollQty 字段值恒为 0.01，不可用）。
    辊道理论周期未维护（142 条中 138 条为空），此处以<b>实际更换周期中位数 {ROLLER_BASE_DAYS} 天</b>（37 件样本）为基准。
  </div>
  <div class="footer">
    <span id="cnt"></span>
    <span>辊道本体 {roller_count} 个 · 电机 {motor_count} 台 · {len(no_motor_list)} 个辊道无电机记录（{"、".join(no_motor_list)}）</span>
  </div>
</div>

<script>
const DATA = {data_json};

const STATUS_ORDER = {{'超期': 0, '预警': 1, '正常': 2, '—': 3}};
let curG = 'all', curF = 'all';
let sortCol = null, sortDir = 1; // 1=asc, -1=desc

function cls(s) {{
  if (s === '超期') return 'st-over';
  if (s === '预警') return 'st-warn';
  if (s === '—') return 'st-na';
  return 'st-ok';
}}

function badge(s) {{
  if (s === '超期') return '<span class="badge badge-over">超期</span>';
  if (s === '预警') return '<span class="badge badge-warn">预警</span>';
  if (s === '—') return '<span class="badge badge-na">—</span>';
  return '<span class="badge badge-ok">正常</span>';
}}

function getFilteredRows() {{
  let rows = DATA.filter(r => curG === 'all' || r.grp === curG);
  if (curF === 'over') rows = rows.filter(r => r.motor_status === '超期' || r.roll_status === '超期');
  if (curF === 'warn') rows = rows.filter(r => r.motor_status === '预警' || r.roll_status === '预警');

  if (sortCol) {{
    const th = document.querySelector(`th[data-col="${{sortCol}}"]`);
    const type = th ? th.dataset.type : 's';
    rows.sort((a, b) => {{
      let va = a[sortCol], vb = b[sortCol];
      if (va == null) va = type === 'n' ? -Infinity : '';
      if (vb == null) vb = type === 'n' ? -Infinity : '';
      if (type === 'n') return (va - vb) * sortDir;
      if (type === 's' && sortCol.endsWith('status'))
        return ((STATUS_ORDER[va]||9) - (STATUS_ORDER[vb]||9)) * sortDir;
      return String(va).localeCompare(String(vb), 'zh') * sortDir;
    }});
  }}
  return rows;
}}

function render() {{
  const rows = getFilteredRows();
  document.getElementById('tb').innerHTML = rows.map(r => `
    <tr>
      <td class="grp">${{r.grp}}</td>
      <td class="seq">${{r.seq}}</td>
      <td class="c-motor">${{r.motor_upload || '—'}}</td>
      <td class="num c-motor">${{r.motor_days == null ? '—' : r.motor_days.toFixed(1)}}</td>
      <td class="c-motor">${{badge(r.motor_status)}}</td>
      <td class="c-motor hist">${{r.motor_hist || '—'}}</td>
      <td class="c-roll">${{r.roll_upload || '—'}}</td>
      <td class="num c-roll">${{r.roll_days == null ? '—' : r.roll_days.toFixed(1)}}</td>
      <td class="c-roll">${{badge(r.roll_status)}}</td>
      <td class="c-roll hist">${{r.roll_hist || '—'}}</td>
      <td class="num dim">—</td>
      <td class="num dim">—</td>
      <td class="dim">—</td>
      <td class="dim" style="font-size:11px">${{r.motor_code || '—'}}</td>
      <td class="dim" style="font-size:11px">${{r.roll_code || '—'}}</td>
    </tr>`).join('');

  const mo = rows.filter(r => r.motor_status === '超期').length;
  const mw = rows.filter(r => r.motor_status === '预警').length;
  const ro = rows.filter(r => r.roll_status === '超期').length;
  const rw = rows.filter(r => r.roll_status === '预警').length;
  document.getElementById('sMo').textContent = mo;
  document.getElementById('sMw').textContent = mw;
  document.getElementById('sRo').textContent = ro;
  document.getElementById('sRw').textContent = rw;
  document.getElementById('cnt').textContent =
    `当前 ${{rows.length}} 条 · 电机 超期${{mo}}/预警${{mw}} · 辊道 超期${{ro}}/预警${{rw}}`;
}}

// 分组切换
document.querySelectorAll('#grpTabs .tab').forEach(t => t.onclick = () => {{
  document.querySelectorAll('#grpTabs .tab').forEach(x => x.classList.remove('active'));
  t.classList.add('active');
  curG = t.dataset.g;
  render();
}});

// 状态筛选
document.querySelectorAll('#filterTabs .tab').forEach(t => t.onclick = () => {{
  document.querySelectorAll('#filterTabs .tab').forEach(x => x.classList.remove('active'));
  t.classList.add('active');
  curF = t.dataset.f;
  render();
}});

// 表头排序
document.querySelectorAll('th[data-col]').forEach(th => {{
  th.onclick = () => {{
    const col = th.dataset.col;
    if (sortCol === col) {{
      sortDir = -sortDir;
    }} else {{
      sortCol = col;
      sortDir = 1;
    }}
    // 更新排序箭头
    document.querySelectorAll('th').forEach(h => h.classList.remove('sort-asc', 'sort-desc'));
    th.classList.add(sortDir === 1 ? 'sort-asc' : 'sort-desc');
    render();
  }};
}});

// 导出 CSV
function exportCsv() {{
  const rows = getFilteredRows();
  const head = ['组','辊道','电机上线日期','电机在线(天)','电机状态','电机历史上线',
                '辊道上线日期','辊道在线(天)','辊道状态','辊道历史上线',
                '辊道运行里程','累计报警','最新报警','电机编码','辊道编码'];
  const lines = [head.join(',')].concat(rows.map(r => [
    r.grp, r.seq, r.motor_upload, r.motor_days == null ? '' : r.motor_days.toFixed(1),
    r.motor_status, r.motor_hist, r.roll_upload, r.roll_days == null ? '' : r.roll_days.toFixed(1),
    r.roll_status, r.roll_hist, '—', '—', '—', r.motor_code || '', r.roll_code || ''
  ].map(v => `"${{v == null ? '' : v}}"`).join(',')));
  const blob = new Blob(['\\ufeff' + lines.join('\\n')], {{type: 'text/csv;charset=utf-8'}});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = '1号ESP层冷辊道_' + (curG === 'all' ? '全部' : curG) + '.csv';
  a.click();
}}

// 默认排序：组 + 辊道序号升序
sortCol = 'seq';
sortDir = 1;
render();
</script>
</body>
</html>'''

    with open(filename, 'w', encoding='utf-8') as f:
        f.write(html)

    print(f'  已生成 HTML → {filename} ({len(html)} bytes)')


def load_cache(cache_file='roller_motor_cache.json'):
    """加载缓存的表格数据"""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    cache_path = os.path.join(script_dir, cache_file)
    if not os.path.exists(cache_path):
        print(f'  缓存文件不存在: {cache_path}')
        return None
    with open(cache_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    print(f'  已从缓存加载 {len(data)} 条记录: {cache_path}')
    return data


def save_cache(table_data, cache_file='roller_motor_cache.json'):
    """保存表格数据到缓存"""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    cache_path = os.path.join(script_dir, cache_file)
    with open(cache_path, 'w', encoding='utf-8') as f:
        json.dump(table_data, f, ensure_ascii=False)
    print(f'  已保存缓存: {cache_path}')


def main():
    print('╔══════════════════════════════════════════════════╗')
    print('║   1#ESP 层冷辊道 · 辊道+电机数据拉取与生成     ║')
    print('╚══════════════════════════════════════════════════╝')
    print()

    use_cache = '--cache' in sys.argv
    table_data = None

    if not use_cache:
        try:
            # 第 1 步：拉取全量
            all_rows = fetch_all()

            # 第 2 步：筛选
            roller_records, motor_records = classify_records(all_rows)

            # 第 3 步：去重
            rollers, roller_hist = deduplicate(roller_records, '辊道本体')
            motors, motor_hist = deduplicate(motor_records, '电机')

            # 第 4 步：关联
            pairs, no_motor = associate(rollers, motors, roller_hist, motor_hist)

            # 第 5 步：构建表格
            table_data = build_table_data(pairs, roller_hist, motor_hist)

            # 保存缓存
            save_cache(table_data)

            # 最终对账
            print()
            print('=' * 60)
            print('对账')
            print('=' * 60)
            print(f'  辊道本体原始记录: {len(roller_records)} 条')
            print(f'  辊道去重后:       {len(rollers)} 个')
            print(f'  电机原始记录:     {len(motor_records)} 条')
            print(f'  电机去重后:       {len(motors)} 台')
            print(f'  可关联:           {len(pairs) - len(no_motor)} 个')
            print(f'  无电机辊道:       {len(no_motor)} 个')

        except Exception as e:
            print(f'\n  !! API 拉取失败: {e}')
            print('  尝试使用缓存数据...')
            table_data = load_cache()
    else:
        print('  离线模式：使用缓存数据')
        table_data = load_cache()

    if table_data is None:
        print('  无可用数据，退出。')
        sys.exit(1)

    # 导出 CSV
    export_csv(table_data)

    # 生成 HTML
    generate_html(table_data)

    print()
    print('完成！')


if __name__ == '__main__':
    main()
