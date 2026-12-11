#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
2150 独立检测模型一键部署（部署 → 测试 → 失败自动回滚，全程不触碰 ESP 资产）

标准流程: 一键部署 → 自动测试 → 测试失败自动回滚 → 修改后重新部署；测试成功则不回滚。
作用域严格限定:
  - 只写 /opt/esp-model-2150/ 与 esp-model-2150.service
  - 绝不修改 /opt/esp-roller-monitor/、esp-model.service、esp-backend.service
  - 数据库只创建/写入独立表 roller_alerts_2150（引擎启动时 CREATE TABLE IF NOT EXISTS）

用法（本地 Windows，conda py312，需 paramiko）:
  python deploy/oneclick-deploy-model-2150.py --dry-run   # 只打印部署计划，不连接服务器
  python deploy/oneclick-deploy-model-2150.py             # 实际部署

流程:
  1 记录 ESP 基线（esp-model 启动时间戳）→ 2 备份旧 2150 目录/单元（若有）
  → 3 上传引擎/回放/台账/描述 + 安装单元 → 4 daemon-reload + enable --now
  → 5 自动测试（2150服务active / ESP服务时间戳不变 / esp-backend正常 / 启动日志 /
     台账388点 / 独立表已建 / ESP表无[2150-v1]污染）
  → 任一失败: 停止并恢复 2150 备份（ESP 不受任何影响），验证回滚

退出码: 0=部署且测试成功  1=测试失败已自动回滚  2=部署中止或回滚失败（需人工介入）
审计日志: deploy/oneclick-deploy-model-2150.log
"""
import os
import re
import sys
import time

import paramiko

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(ROOT, 'deploy')
SRC = os.path.join(ROOT, 'detection_2150')
APP = '/opt/esp-model-2150'
SERVICE = 'esp-model-2150'
UNIT_LOCAL = os.path.join(D, 'esp-model-2150.service')
UNIT_REMOTE = '/etc/systemd/system/esp-model-2150.service'
AUDIT = os.path.join(D, 'oneclick-deploy-model-2150.log')
UPLOAD_FILES = ['comprehensive_detection_2150.py', 'batch_detection_2150.py',
                'meter_ledger_2150.csv', 'point_desc_2150.json']


def say(msg):
    line = time.strftime('%H:%M:%S ') + msg
    print(line, flush=True)
    with open(AUDIT, 'a', encoding='utf-8') as f:
        f.write(time.strftime('%Y-%m-%d ') + line + '\n')


def run(cli, cmd, timeout=180, quiet=False):
    if not quiet:
        say('$ ' + cmd)
    _, out, err = cli.exec_command(cmd, timeout=timeout)
    rc = out.channel.recv_exit_status()
    o = out.read().decode('utf-8', 'replace').rstrip()
    e = err.read().decode('utf-8', 'replace').rstrip()
    if o and not quiet:
        say(o)
    if e and not quiet:
        say('[stderr] ' + e)
    if not quiet:
        say('[exit=%d]' % rc)
    return rc, o


def connect():
    with open(os.path.join(D, 'DEPLOY.md'), encoding='utf-8') as f:
        ssh_pass = re.search(r'密码[:：]\s*(\S+)', f.read()).group(1)
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect('10.51.190.71', username='root', password=ssh_pass,
                timeout=15, allow_agent=False, look_for_keys=False)
    return cli


def esp_baseline(cli):
    """记录 ESP 检测服务启动时间戳（部署前后必须一致，证明未重启/未受影响）"""
    _, o = run(cli, 'systemctl show esp-model -p ActiveEnterTimestamp --value', quiet=True)
    _, active = run(cli, 'systemctl is-active esp-model', quiet=True)
    return o.strip(), active.strip()


def do_rollback(cli, backup, had_old):
    say('!!! 自动回滚: 停止 2150 服务并恢复备份（ESP 资产不动）')
    run(cli, 'systemctl stop %s 2>/dev/null; systemctl disable %s 2>/dev/null' % (SERVICE, SERVICE))
    if had_old and backup:
        rc, _ = run(cli, 'cp -a %s/. %s/ && cp %s/esp-model-2150.service %s'
                    % (backup, APP, backup, UNIT_REMOTE))
        if rc != 0:
            say('CRITICAL: 备份恢复失败，需人工介入！备份目录: ' + backup)
            return False
        run(cli, 'systemctl daemon-reload && systemctl enable --now %s' % SERVICE)
    else:
        # 首次部署失败：移除新单元，2150 目录保留供排查（不删除数据）
        run(cli, 'rm -f %s && systemctl daemon-reload' % UNIT_REMOTE)
    time.sleep(3)
    _, o = run(cli, 'systemctl is-active esp-model', quiet=True)
    if o.strip() != 'active':
        say('CRITICAL: ESP 检测服务异常，需人工介入！journalctl -u esp-model -e')
        return False
    say('回滚完成: 2150 已撤下，ESP 检测服务保持运行')
    return True


def post_deploy_test(cli, ts_before):
    say('=== 自动测试 ===')
    checks = {}
    _, o = run(cli, 'systemctl is-active %s' % SERVICE, quiet=True)
    checks['2150服务active'] = o.strip() == 'active'

    ts_after, esp_active = esp_baseline(cli)
    checks['ESP检测服务未受影响'] = esp_active == 'active' and ts_after == ts_before

    _, o = run(cli, 'systemctl is-active esp-backend', quiet=True)
    checks['ESP后端服务active'] = o.strip() == 'active'

    _, o = run(cli, 'journalctl -u %s -n 60 --no-pager' % SERVICE, quiet=True)
    checks['2150启动日志'] = '启动 2150 独立检测引擎' in o

    rc, o = run(cli, 'wc -l < %s/meter_ledger_2150.csv' % APP, quiet=True)
    checks['台账388点位'] = rc == 0 and o.strip() == '389'

    rc, o = run(cli, 'cd %s && python3 -c "import comprehensive_detection_2150 as d; '
                     'l=d.load_ledger(); print(len(l))"' % APP, quiet=True)
    checks['引擎台账加载'] = rc == 0 and o.strip().splitlines()[-1] == '388'

    # 独立表已创建 + ESP 表无 2150 污染（凭据来自服务器环境文件，不在本地出现）
    db_cmd = (
        "set -a; . /etc/esp-model.env; set +a; python3 << 'PYEOF'\n"
        "import os, pymysql\n"
        "c = pymysql.connect(host=os.environ.get('ESP_DB_HOST', '10.51.190.70'),\n"
        "                    user=os.environ.get('ESP_DB_USER', 'test'),\n"
        "                    password=os.environ.get('ESP_DB_PASSWORD', ''),\n"
        "                    database=os.environ.get('ESP_DB_NAME', 'laminar_rt_db'))\n"
        "cur = c.cursor()\n"
        "cur.execute(\"SHOW TABLES LIKE 'roller_alerts_2150'\")\n"
        "t = cur.fetchone()\n"
        "cur.execute(\"SELECT COUNT(*) FROM roller_alerts WHERE description LIKE '[2150-v1]%'\")\n"
        "n = cur.fetchone()[0]\n"
        "print('TABLE_OK' if t else 'TABLE_MISSING', 'POLLUTION=%d' % n)\n"
        "PYEOF")
    rc, o = run(cli, db_cmd, quiet=True)
    checks['独立表已创建'] = rc == 0 and 'TABLE_OK' in o
    checks['ESP表零污染'] = rc == 0 and 'POLLUTION=0' in o

    for name, ok in checks.items():
        say(('PASS ' if ok else 'FAIL ') + name)
    return all(checks.values())


def main():
    dry_run = '--dry-run' in sys.argv
    say('=== 2150 独立检测模型一键部署%s ===' % ('（DRY-RUN 仅打印计划）' if dry_run else ''))
    for f in UPLOAD_FILES:
        if not os.path.exists(os.path.join(SRC, f)):
            say('CRITICAL: 缺少本地文件 detection_2150/' + f)
            sys.exit(2)
    if not os.path.exists(UNIT_LOCAL):
        say('CRITICAL: 缺少 deploy/esp-model-2150.service')
        sys.exit(2)
    if dry_run:
        say('计划: 备份 %s（若存在）→ 上传 %s → 安装单元 → enable --now %s → 8 项自动测试 → 失败自动回滚'
            % (APP, ', '.join(UPLOAD_FILES), SERVICE))
        say('作用域: 仅 %s 与 %s；不触碰 /opt/esp-roller-monitor、esp-model、esp-backend' % (APP, SERVICE))
        say('DRY-RUN 结束，未连接服务器')
        return

    cli = connect()
    sftp = cli.open_sftp()
    ts_before, esp_active = esp_baseline(cli)
    if esp_active != 'active':
        say('CRITICAL: ESP 检测服务当前未运行，中止部署（先恢复 ESP 再部署 2150）')
        sys.exit(2)
    say('ESP 基线: esp-model active, 启动时间戳 %s' % ts_before)

    # 备份（仅 2150 自身资产）
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = '/opt/esp-model-2150-backup-' + stamp
    rc, _ = run(cli, 'test -d %s' % APP, quiet=True)
    had_old = rc == 0
    if had_old:
        run(cli, 'mkdir -p %s && cp -a %s/. %s/ && (cp %s %s/ 2>/dev/null || true)'
            % (backup, APP, backup, UNIT_REMOTE, backup))
        say('已备份旧 2150 资产 → ' + backup)

    # 上传（不上传基准/缓存/日志——服务器自动生成）
    run(cli, 'mkdir -p %s' % APP)
    for f in UPLOAD_FILES:
        sftp.put(os.path.join(SRC, f), APP + '/' + f)
        say('已上传 ' + f)
    sftp.put(UNIT_LOCAL, UNIT_REMOTE)
    say('已安装 systemd 单元')
    sftp.close()

    run(cli, 'systemctl daemon-reload && systemctl enable --now %s' % SERVICE)
    time.sleep(8)

    if post_deploy_test(cli, ts_before):
        say('=== 部署成功，全部测试通过（不回滚）===')
        say('提示: 首轮检测在启动延迟 150s 后执行；基准冷启动需累计 ≥30 稳态样本/点位')
        cli.close()
        sys.exit(0)

    say('=== 测试失败，执行自动回滚 ===')
    ok = do_rollback(cli, backup if had_old else None, had_old)
    cli.close()
    sys.exit(1 if ok else 2)


if __name__ == '__main__':
    main()