"""初始化基准文件：从历史活跃时段数据建立 roller_baselines.json"""
import sys, datetime, logging
sys.path.insert(0, r'd:\程序开发\层冷辊道软件自立项目')

logging.getLogger('comprehensive_detection_v5').setLevel(logging.DEBUG)

from comprehensive_detection_v5 import (
    load_current_data_from_api, load_speed_data_from_api,
    RollerBaselineCalculator, GlobalBaselineStore, CONFIG, logger
)
import csv, os

PERSIST_FILE = os.path.join(r'd:\程序开发\层冷辊道软件自立项目', 'roller_baselines.json')
csv_path = os.path.join(r'd:\程序开发\层冷辊道软件自立项目', 'meter_ledger.csv')

# 清理旧文件
if os.path.exists(PERSIST_FILE):
    os.remove(PERSIST_FILE)
    logger.info(f"已清理旧基准文件")

# 使用较长的历史活跃时段建立初始基准
# v3 批量日志确认 2026-07-12 全天有活跃数据（停机比例=0.00）
# 使用 2 小时窗口获取更多稳态样本
start_dt = datetime.datetime(2026, 7, 12, 2, 0, 0)
end_dt   = datetime.datetime(2026, 7, 12, 4, 0, 0)
start_ts = int(start_dt.timestamp() * 1000)
end_ts   = int(end_dt.timestamp() * 1000)

logger.info(f"{'='*60}")
logger.info(f"初始化基准文件: {start_dt} ~ {end_dt}")
logger.info(f"输出: {PERSIST_FILE}")
logger.info(f"{'='*60}")

# 加载数据
current_data = load_current_data_from_api(csv_path, start_ts, end_ts)
if not current_data:
    logger.error("数据加载失败，退出")
    sys.exit(1)

speed_data = load_speed_data_from_api(csv_path, start_ts, end_ts)

# 建立组映射
igm = {}
with open(csv_path, 'r', encoding='utf-8') as f:
    for row in csv.DictReader(f):
        nm = row.get('instance_name')
        gd = row.get('GDMC', '')
        if nm and gd and not gd.endswith('ZS'):
            igm[nm] = gd

# 创建持久化存储
store = GlobalBaselineStore()

success = 0
failed = 0
for name, df in sorted(current_data.items()):
    gn = igm.get(name, '')
    sv = None
    if gn and gn in speed_data:
        ss = speed_data[gn]['speed']
        ci = df.index.intersection(ss.index)
        if len(ci) > 0:
            sv = ss.reindex(df.index, method='nearest').values

    calc = RollerBaselineCalculator(roller_name=name, baseline_store=store)
    calc.fit(df['current'].values, sv)

    if calc.baseline is not None:
        success += 1
    else:
        failed += 1
        logger.warning(f"  {name}: 基准值计算失败")

# 保存
store.save()

# 汇总
logger.info(f"\n{'='*60}")
logger.info(f"初始化完成: 成功={success}, 失败={failed}, 共={success+failed}")
logger.info(f"{'='*60}")

import json
with open(PERSIST_FILE, 'r', encoding='utf-8') as f:
    data = json.load(f)
logger.info(f"文件大小: {os.path.getsize(PERSIST_FILE)/1024:.1f} KB, 包含 {len(data)} 个辊道")

# 展示部分结果
for r in ['LcRt2', 'LcRt8', 'LcRt14', 'LcRt23', 'LcRt6']:
    rec = data.get(r, {})
    logger.info(f"  {r:8s}: baseline={rec['baseline']:.3f}A, σ={rec['std']:.3f}, "
                f"稳态=[{rec.get('stable_min',0):.2f}, {rec.get('stable_max',0):.2f}], "
                f"样本={rec.get('total_samples',0)}")

logger.info("\n基准文件已就绪，可以启动检测脚本加载使用。")
