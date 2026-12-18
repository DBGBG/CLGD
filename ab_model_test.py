"""月报 AI 分析 A/B 测试：同一份数据分别用多个模型生成，产出对照 Markdown。

用法（在服务器 /opt/esp-roller-monitor 下运行）：
  python3 ab_model_test.py --month 2026-11
  python3 ab_model_test.py --month 2026-11 --models qwen3.5:4b,qwen3.5:9b --no-current

产物：
  reports/ab/AB_<model>_<YYYY-MM>.md       每个模型的 AI 分析正文
  reports/ab/AB_summary_<YYYY-MM>.md       耗时/字数对照表
"""
import argparse
import datetime
import os
import time

# 9b 在纯 CPU 上单段可达 ~590s，必须放宽默认 900s 超时（须在 import 之前设置）
os.environ.setdefault('OLLAMA_TIMEOUT', '1500')

import generate_monthly_report as gm  # noqa: E402


def collect(year, month, no_current):
    """取一次数据，供所有模型复用，保证 A/B 输入完全一致。"""
    start, end = gm.get_month_range(year, month)
    print(f'📊 查询月度报警数据 {start} ~ {end} ...')
    data = gm.query_monthly_data(start, end)
    print(f'  报警 {data["total"]} 条')

    try:
        py, pm = gm._get_prev_month(year, month)
        ps, pe = gm.get_month_range(py, pm)
        gm.build_comparison(data, gm.query_monthly_data(ps, pe))
    except Exception as e:
        print(f'  ⚠ 上月数据查询失败: {e}')

    current_data, cur_meta = {}, {}
    if not no_current:
        top = [d['instance_name'] for d in data.get('device_stats', [])[:20]]
        current_data, cur_meta = gm.fetch_current_analysis(year, month, top)
    ehm_data = gm.fetch_ehm_stats()
    return data, current_data, ehm_data


def run_model(model, summary, fallbacks, year, month, out_dir):
    """跑一个模型的 4 段 AI 分析，返回 (正文, 各段记录)。"""
    calls = []
    orig = gm.call_ollama

    def timed_call(*args, **kwargs):
        t0 = time.time()
        res = orig(*args, **kwargs)
        calls.append({'sec': round(time.time() - t0, 1), 'chars': len(res or '')})
        return res

    gm.call_ollama = timed_call
    t0 = time.time()
    try:
        text = gm.generate_ai_analysis(summary, year, month, model, fallbacks)
    finally:
        gm.call_ollama = orig
    total = round(time.time() - t0, 1)

    path = os.path.join(out_dir, f'AB_{model.replace(":", "-")}_{year}-{month:02d}.md')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(f'# 月报 AI 分析 A/B：{model}（{year}年{month}月）\n\n')
        f.write(f'- 模型：`{model}`\n- AI 总耗时：{total}s\n- 生成时间：{datetime.datetime.now():%F %T}\n\n')
        f.write('---\n\n')
        f.write(text or '（未生成）')
    print(f'  ✅ {path}（{total}s）')
    return text, total, calls


def main():
    ap = argparse.ArgumentParser(description='月报 AI 分析 A/B 测试')
    ap.add_argument('--month', required=True, help='月份 YYYY-MM')
    ap.add_argument('--models', default='qwen3.5:4b,qwen3.5:9b')
    ap.add_argument('--no-current', action='store_true', help='跳过整月电流采样（省时，但电流段数据为空）')
    args = ap.parse_args()

    year, month = map(int, args.month.split('-'))
    models = [m.strip() for m in args.models.split(',') if m.strip()]
    out_dir = os.path.join(gm.REPORT_DIR, 'ab')
    os.makedirs(out_dir, exist_ok=True)

    print(f'{"=" * 60}\n月报 AI 分析 A/B：{year}年{month}月 模型={models}\n{"=" * 60}')
    data, current_data, ehm_data = collect(year, month, args.no_current)

    print('\n📝 构造数据摘要与规则兜底 ...')
    summary = gm.build_data_summary(data, current_data, ehm_data, year, month)
    fallbacks = gm._split_sections(gm.generate_rule_based_analysis(data, current_data, ehm_data, year, month))

    rows = []
    for model in models:
        print(f'\n🤖 模型 {model} ...')
        _, total, calls = run_model(model, summary, fallbacks, year, month, out_dir)
        rows.append((model, total, calls))

    # 对照汇总（段数按调用次数对齐，重试时会出现多于 4 次调用）
    seg_n = max(4, max((len(c) for _, _, c in rows), default=4))
    lines = [f'# 月报 AI 分析 A/B 汇总（{year}年{month}月）', '',
             f'- 生成时间：{datetime.datetime.now():%F %T}',
             f'- 采样电流：{"跳过" if args.no_current else "已采集"}', '',
             '| 模型 | 总耗时(s) | ' + ' | '.join(f'调用{i + 1}耗时(s)/字数' for i in range(seg_n)) + ' |',
             '|---|---|' + '---|' * seg_n]
    for model, total, calls in rows:
        cells = []
        for i in range(seg_n):
            if i < len(calls):
                cells.append(f'{calls[i]["sec"]}/{calls[i]["chars"]}')
            else:
                cells.append('-')
        lines.append(f'| `{model}` | {total} | ' + ' | '.join(cells) + ' |')
    summary_path = os.path.join(out_dir, f'AB_summary_{year}-{month:02d}.md')
    with open(summary_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    print('\n' + '\n'.join(lines))
    print(f'\n✅ 汇总已写入 {summary_path}')


if __name__ == '__main__':
    main()
