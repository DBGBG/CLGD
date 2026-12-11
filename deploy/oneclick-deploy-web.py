#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESP 层冷辊道监控系统 - Web 前后端一键部署（部署 → 测试 → 失败自动回滚）

标准流程: 一键部署 → 自动测试 → 测试失败自动回滚 → 修改项目后重新部署；测试成功则不回滚。
与 oneclick-deploy.py（检测引擎）配套，本脚本负责前端静态资源 + Node.js 后端。

前置: 前端已构建并同步到 deploy/frontend（npm run build 后复制 dist）。

用法（本地 Windows，conda py312，需 paramiko）:
  python deploy/oneclick-deploy-web.py

流程:
  1 服务器备份（frontend + server.mjs + 台账）→ 2 上传前端/后端/台账 → 3 重启 esp-backend
  → 4 自动测试（服务active / 2150接口 / ESP回归 / 设备统计 / 台账入库 / 新前端资源）
  → 任一失败: 自动恢复备份并重启，验证回滚

退出码: 0=部署且测试成功  1=测试失败已自动回滚  2=部署中止或回滚失败（需人工介入）
审计日志: deploy/oneclick-deploy-web.log
"""
import os
import re
import sys
import time

import paramiko

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(ROOT, 'deploy')
APP = '/opt/esp-roller-monitor'
SERVICE = 'esp-backend'
AUDIT = os.path.join(D, 'oneclick-deploy-web.log')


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


def upload_tree(sftp, local_dir, remote_dir):
    """递归上传目录（覆盖同名文件，保留远端多余旧文件——index.html 只引用新哈希）"""
    count = 0
    for name in sorted(os.listdir(local_dir)):
        lp = os.path.join(local_dir, name)
        rp = remote_dir + '/' + name
        if os.path.isdir(lp):
            try:
                sftp.stat(rp)
            except IOError:
                sftp.mkdir(rp)
            count += upload_tree(sftp, lp, rp)
        else:
            sftp.put(lp, rp)
            count += 1
    return count


def do_rollback(cli, backup):
    say('!!! 自动回滚: 恢复备份 %s' % backup)
    rc, _ = run(cli, 'cp -a %s/frontend/. %s/frontend/ && cp %s/server.mjs %s/backend/server.mjs '
                     '&& cp %s/meter_ledger.csv %s/backend/meter_ledger.csv '
                     '&& (cp %s/point_desc_2150.json %s/backend/point_desc_2150.json 2>/dev/null || true)'
                % (backup, APP, backup, APP, backup, APP, backup, APP))
    if rc != 0:
        say('CRITICAL: 备份恢复失败，需人工介入！备份目录: ' + backup)
        return False
    run(cli, 'systemctl restart %s' % SERVICE)
    time.sleep(5)
    _, o = run(cli, 'systemctl is-active %s' % SERVICE, quiet=True)
    if o.strip() == 'active':
        say('回滚成功: esp-backend 已恢复旧版本运行')
        return True
    say('CRITICAL: 回滚后服务未运行: journalctl -u %s -e' % SERVICE)
    return False


def post_deploy_test(cli, expect_js):
    say('=== 自动测试 ===')
    checks = {}
    _, o = run(cli, 'systemctl is-active %s' % SERVICE, quiet=True)
    checks['后端服务active'] = o.strip() == 'active'

    # 2150 产线接口：应返回 2150G1~G10 + 2150JQ1~JQ3 分组（真实点位，388 卡片逐点展示）
    rc, o = run(cli, 'curl -s -m 30 "http://127.0.0.1:8080/api/rollers?line=2150"', quiet=True)
    checks['2150辊道接口'] = rc == 0 and '2150G1' in o and 'R2150G1-1M' in o and '2150JQ1' in o and '层冷辊道' in o

    # ESP 回归：原 1#ESP 数据不受影响
    rc, o = run(cli, 'curl -s -m 30 "http://127.0.0.1:8080/api/rollers?line=ESP"', quiet=True)
    checks['ESP辊道回归'] = rc == 0 and '1ESP1' in o and 'LcRt1' in o and '2150G' not in o

    # 设备统计（2150）：388 点位 / 13 组
    rc, o = run(cli, 'curl -s -m 30 "http://127.0.0.1:8080/api/stats/equipment?line=2150"', quiet=True)
    checks['2150设备统计'] = rc == 0 and '"totalRollers":388' in o.replace(' ', '')

    # 电流接口不崩溃（2150 逐点位原始值，应正常返回而非 500）
    rc, o = run(cli, 'curl -s -m 60 "http://127.0.0.1:8080/api/current?line=2150"', quiet=True)
    checks['2150电流接口'] = rc == 0 and '"code":0' in o.replace(' ', '')

    # 前端新版本已生效（nginx 直出 index.html 引用新哈希）
    rc, o = run(cli, 'curl -s -m 15 http://127.0.0.1/', quiet=True)
    checks['前端新资源'] = rc == 0 and expect_js in o
    rc, o = run(cli, 'curl -s -o /dev/null -w "%%{http_code}" -m 15 http://127.0.0.1/assets/%s' % expect_js,
                quiet=True)
    checks['前端JS可访问'] = o.strip() == '200'

    # 台账入库：数据源已切换到数据库 meter_ledger 表（updated_at 非空即 DB 提供），共 533 行；描述列已从 JSON 播种进库
    rc, o = run(cli, 'curl -s -m 30 "http://127.0.0.1:8080/api/ledger"', quiet=True)
    checks['台账接口(DB)'] = rc == 0 and o.count('"id":') == 533 \
        and '"updated_at":"20' in o and 'R2150G1-1M2' in o and 'LcRt25' in o
    checks['台账描述入库'] = rc == 0 and '层冷辊道1-1电机2电流' in o

    # 批量导入接口存在且参数校验生效（空 rows 应返回 400，不写库）
    rc, o = run(cli, 'curl -s -m 15 -o /dev/null -w "%{http_code}" -X POST -H "Content-Type: application/json" '
                      '-d \'{"rows":[]}\' http://127.0.0.1:8080/api/ledger/bulk', quiet=True)
    checks['台账批量导入接口'] = rc == 0 and o.strip() == '400'

    say('--- 测试结果 ---')
    for k, v in checks.items():
        say('  [%s] %s' % ('PASS' if v else 'FAIL', k))
    return all(checks.values())


def main():
    say('================ Web 一键部署开始 ================')
    fe = os.path.join(D, 'frontend')
    if not os.path.isfile(os.path.join(fe, 'index.html')):
        say('FATAL: deploy/frontend 不存在，先构建并同步 dist')
        sys.exit(2)
    index_html = open(os.path.join(fe, 'index.html'), encoding='utf-8').read()
    m = re.search(r'/assets/(index-[^"]+\.js)', index_html)
    expect_js = m.group(1) if m else ''
    say('期望前端入口: ' + expect_js)

    cli = connect()
    say('SSH 连接成功')

    # 1. 备份
    backup = APP + '-web-backup-' + time.strftime('%Y%m%d-%H%M%S')
    say('=== 阶段1: 备份 → %s ===' % backup)
    rc, _ = run(cli, 'mkdir -p %s && cp -a %s/frontend %s/ && cp %s/backend/server.mjs %s/ '
                     '&& cp %s/backend/meter_ledger.csv %s/ '
                     '&& (cp %s/backend/point_desc_2150.json %s/ 2>/dev/null || true)'
                % (backup, APP, backup, APP, backup, APP, backup, APP, backup))
    if rc != 0:
        say('FATAL: 备份失败（未做任何变更）')
        sys.exit(2)

    # 2. 上传
    say('=== 阶段2: 上传前端 + 后端 + 台账 ===')
    sftp = cli.open_sftp()
    n = upload_tree(sftp, fe, APP + '/frontend')
    say('前端文件上传: %d 个' % n)
    sftp.put(os.path.join(D, 'backend', 'server.mjs'), APP + '/backend/server.mjs')
    sftp.put(os.path.join(D, 'backend', 'meter_ledger.csv'), APP + '/backend/meter_ledger.csv')
    sftp.put(os.path.join(D, 'backend', 'point_desc_2150.json'), APP + '/backend/point_desc_2150.json')
    sftp.close()
    say('后端 server.mjs + 台账（533行）+ 2150 中文描述（388条）已上传')

    # 3. 重启
    say('=== 阶段3: 重启 esp-backend ===')
    rc, _ = run(cli, 'systemctl restart %s' % SERVICE)
    if rc != 0:
        say('重启失败 → 自动回滚')
        sys.exit(1 if do_rollback(cli, backup) else 2)
    time.sleep(5)

    # 4. 自动测试
    if post_deploy_test(cli, expect_js):
        say('================ 部署成功，测试通过，无需回滚 ================')
        cli.close()
        sys.exit(0)
    say('测试失败 → 自动回滚')
    ok = do_rollback(cli, backup)
    cli.close()
    say('================ 部署失败，已回滚旧版本 ================' if ok
        else '================ 部署失败且回滚异常，需人工介入 ================')
    sys.exit(1 if ok else 2)


if __name__ == '__main__':
    main()