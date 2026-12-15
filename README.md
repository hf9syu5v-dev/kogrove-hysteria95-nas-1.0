# Hysteria95 NAS 1.0 正式版（灾备归档与 1:1 恢复仓库）

本仓库锁定保存了 **Hysteria95 NAS 1.0 正式版** 的完整源码、容器构建脚本、23 项沙盒测试以及技术交接文档（`HANDOVER_V1.0.md`）。
即使本地 Windows PC 彻底损坏或重装，只需一条命令即可 1:1 完整恢复并重新部署至群晖 NAS。

## 一键灾难恢复（新 Windows 电脑）

```powershell
& { $ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $out=Join-Path $env:TEMP 'h95_restore.ps1'; $ok=$false; foreach($u in @('https://raw.githubusercontent.com/hf9syu5v-dev/kogrove-hysteria95-nas-1.0/v1.0.0/restore.ps1','https://raw.githubusercontent.com/hf9syu5v-dev/kogrove-hysteria95-nas-1.0/main/restore.ps1')){ try{ Invoke-WebRequest -Uri $u -OutFile $out -Proxy 'http://192.168.123.2:7890' -UseBasicParsing -TimeoutSec 25; $ok=$true; break }catch{ try{ Invoke-WebRequest -Uri $u -OutFile $out -UseBasicParsing -TimeoutSec 25; $ok=$true; break }catch{} } }; if(-not $ok){ throw 'Cannot fetch restore.ps1 from GitHub (if private repo, check Private toggle or download restore.ps1).' }; powershell -NoProfile -ExecutionPolicy Bypass -File $out -Repo 'hf9syu5v-dev/kogrove-hysteria95-nas-1.0' -Ref 'v1.0.0' -NasIp '192.168.123.186' -SshUser 'kogrove' -Proxy 'http://192.168.123.2:7890' };
```

## 无 PC 群晖 NAS SSH 直接恢复

```bash
PROXY_URL='http://192.168.123.2:7890' bash -c 'u1="https://raw.githubusercontent.com/hf9syu5v-dev/kogrove-hysteria95-nas-1.0/v1.0.0/restore-nas.sh"; u2="https://raw.githubusercontent.com/hf9syu5v-dev/kogrove-hysteria95-nas-1.0/main/restore-nas.sh"; s=$(curl -fsSL -x "$PROXY_URL" "$u1" 2>/dev/null || curl -fsSL -x "$PROXY_URL" "$u2" 2>/dev/null || curl -fsSL "$u1" 2>/dev/null || curl -fsSL "$u2"); sudo PROXY_URL="$PROXY_URL" bash -c "$s"'
```

## 默认目标环境（锁定于 1.0 正式版）

- 仓库：`https://github.com/hf9syu5v-dev/kogrove-hysteria95-nas-1.0` (Tag/Branch: `v1.0.0`)
- 群晖 NAS：`kogrove@192.168.123.186:22`（数据目录 `/volume1/docker/hysteria95`，Web UI `:9595`）
- 上游翻墙代理：`http://192.168.123.2:7890`
- 完整技术规范与排障边界：见 [`HANDOVER_V1.0.md`](./HANDOVER_V1.0.md)
- 黄金文件校验清单：见 [`MANIFEST.sha256`](./MANIFEST.sha256)
