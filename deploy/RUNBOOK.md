# ESP 层冷辊道监控系统 - 运维手册 (Runbook)

## 1. 服务概览

| 服务 | 类型 | 端口 | 启动命令 |
|------|------|------|----------|
| esp-backend | systemd | 8080 | `systemctl start esp-layer-cooling-backend` |
| nginx | systemd | 80 | `systemctl start nginx` |

## 2. 日常巡检

### 2.1 检查服务状态

```bash
systemctl status esp-layer-cooling-backend
systemctl status nginx
```

### 2.2 检查日志

```bash
# 后端实时日志
journalctl -u esp-layer-cooling-backend -f

# Nginx 错误日志
tail -f /var/log/nginx/error.log
```

### 2.3 检查磁盘空间

```bash
df -h
```

## 3. 故障恢复

### 3.1 后端服务无法启动

1. 查看日志定位原因：
   ```bash
   journalctl -u esp-layer-cooling-backend -e
   ```
2. 常见问题：
   - **端口被占用**：`netstat -tlnp | grep 8080`
   - **权限不足**：检查 `/opt/esp-layer-cooling` 目录权限
   - **配置文件错误**：检查 `application-prod.properties`

### 3.2 Nginx 502 错误

1. 检查后端是否运行：
   ```bash
   systemctl status esp-layer-cooling-backend
   ```
2. 检查 Nginx 配置：
   ```bash
   nginx -t
   ```
3. 检查防火墙：
   ```bash
   firewall-cmd --list-ports
   ```

### 3.3 数据异常

- 检查 `meter_ledger.csv` 是否存在
- 检查后端日志中的数据读取错误
- 必要时从备份恢复数据

## 4. 备份与恢复

### 4.1 手动备份

```bash
cd /opt/esp-layer-cooling
./backup.sh
```

### 4.2 回滚

```bash
cd /opt/esp-layer-cooling
./rollback.sh
```

## 5. 联系信息

- **运维负责人**: 系统管理员
- **紧急联系**: 见内部通讯录
