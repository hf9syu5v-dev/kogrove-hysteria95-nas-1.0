# Hysteria95 NAS 1.0 正式版 — 技术交接与 1:1 复刻规范文档

> **版本定版名称**：`Hysteria95 NAS 1.0 正式版`（Release Tag: `v1.0.0`）  
> **适用对象**：后续接手本项目的 AI 工程师与 SRE/运维人员。本文档完整记录本正式版从零构建、移植、排障与验证的**每一个确切步骤、架构边界、防踩坑红线与 1:1 复刻指令**，确保在本地 PC 损毁或完全重建环境下也能精确复刻一致的生产运行状态。

---

## 一、生产环境拓扑与代码边界

1. **目标硬件与宿主机环境（Synology NAS）**
   - 设备：群晖 J3455（DSM + Open vSwitch `ovs_eth0`，x86_64/amd64）
   - 局域网 IP：`192.168.123.186`
   - SSH 账户与权限：**禁止 root 直接 SSH**，必须使用普通管理员账户 `kogrove`（端口 `22`），远程提权通过 `sudo bash ...` 完成。
   - 宿主机持久化目录：`/volume1/docker/hysteria95`
     - `/volume1/docker/hysteria95/config.json`：控制面板与节点持久化配置
     - `/volume1/docker/hysteria95/bin/sing-box`：外置挂载的可热替换精简内核（通过 `-v .../bin/sing-box:/app/sing-box` 覆盖镜像内置二进制）
     - `/volume1/docker/hysteria95/rules/*.srs`：离线分流规则集
     - `/volume1/docker/hysteria95/upgrade_singbox.py` 与 `run_upgrade.sh`：NAS 端自升级调度脚本
     - `/volume1/docker/hysteria95/Hysteria95-NAS-ported.tar.gz`：重植后的完整离线镜像备份归档
   - 上游借用翻墙代理（构建期与内升级期默认）：`http://192.168.123.2:7890`（注意：原 `192.168.123.186:7890` 已失效，严禁恢复使用）。

2. **本地 Windows 开发/控制目录**
   - 项目目录：`C:\DATA\antigrativity\singbox-client`
   - NAS 构建源目录：`C:\DATA\antigrativity\singbox-client\nas_build`
     - `main.go`（1,474 行纯 Go 标准库控制面板后端）
     - `index.html`（434 行内嵌 Win95 Arcade Stone 风格控制台前端）
     - `Dockerfile`（77 行多阶段构建 -> `FROM scratch`）
     - `build_nas.py`（纯 ASCII 本地/容器镜像构建脚本）
   - 编排与升级脚本：
     - `scripts/hysteria95_nas_tool.py`（纯 ASCII Windows->Synology 编排器，内嵌 `EMBED_*_B64` 与 `nas_build/*` 保持字节一致）
     - `scripts/upgrade_singbox.py`（纯 ASCII 容器化 `sing-box` 精简编译与热替换器）
     - `scripts/test_scripts.py`（23 项沙盒单元测试与字节审计套件）

3. **服务端口与容器挂载协议**
   - 容器名：`hysteria95-nas`，网络模式：`--net=host --privileged --restart=always`
   - 挂载卷：
     - `-v /volume1/docker/hysteria95:/etc/singbox-nas`
     - `-v /volume1/docker/hysteria95/bin/sing-box:/app/sing-box`
     - `-v /var/run/docker.sock:/var/run/docker.sock`（使 Web UI 内「精简编译并热升级」可直接通过 Unix Socket 调起临时 `golang:alpine` 编译容器）
   - 端口分配：
     - `9595`：`Hysteria95-NAS` Web 控制面板 HTTP 监听（`defaultListenAddr = ":9595"`）
     - `2080`：`sing-box` mixed 入站代理端口（HTTP + SOCKS5）
     - `9090`：`clash_api` 外部控制端口（`127.0.0.1:9090`，供 `/api/telemetry` 实时采集连接数、上下行速率与内存占用）
     - `53`：DNS 入站端口（**仅在 TUN 开启或宿主机 UDP 53 空闲时启用**，否则自动跳过防端口冲突）

---

## 二、`sing-box` 1.14+ 核心规范与防踩坑红线（严禁违反）

1. **精简内核编译参数（两端强制一致）**
   - Build Tags：**必须**使用 `with_gvisor,with_quic,with_clash_api`（`CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOTOOLCHAIN=auto`）。
   - 版本注入：**必须**传入 `-ldflags "-s -w -X github.com/sagernet/sing-box/constant.Version=${VER}"`，防止无 Git 元数据时 `sing-box version` 输出 `unknown` 导致自动升级失效。
   - 二进制兜底：`main.go` 与 `upgrade_singbox.py` 均额外在 `config.json` 持久化记录 `last_core_ver`，防止版本检测异常。

2. **配置生成铁律（`main.go` -> `generateSingboxConfigLocked`）**
   - **DNS 策略**：强制 `dns.strategy = "ipv4_only"`，内置 `dns-direct`（`udp://223.5.5.5`）与 `dns-proxy`（`https://1.1.1.1/dns-query`，经 `detour: "proxy"`）。
   - **路由域名解析器**：1.14+ 规范要求 `route.default_domain_resolver = "dns-direct"`（禁止遗漏）。
   - **严禁 IPv6 TUN**：禁用 `tun_ipv6`、`inet6_address`、`enable_ipv6`；TUN 入站仅分配 `172.19.0.1/30`，并排除私有网段（`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`127.0.0.0/8`）；路由规则首部显式 `ip_version: 6 -> reject` 防止群晖 OVS 双栈断流。
   - **非 TUN 安全启动**：默认 `tun_enable = false`；启动前先用 `net.ListenPacket("udp4", "0.0.0.0:53")` 探测 53 端口，被占用时自动跳过 `dns-in`，确保不与群晖或旧容器冲突。
   - **`FROM scratch` 资产内嵌**：容器内无包管理器与动态库，必须携带 `/etc/ssl/certs/ca-certificates.crt`（设置 `SSL_CERT_FILE`）及离线规则 `geosite-cn.srs`、`geoip-cn.srs`、`geosite-ads.srs`。

3. **Pure-ASCII Python 铁律**
   - 所有 `*.py` 文件逐字节必须满足 `ord(b) < 128`，所有中文提示和符号使用 `\uXXXX` 转义，严禁混入中文弯引号（`“ ” ‘ ’`），确保经过剪贴板、PowerShell Base64 传输与不同代码页终端后零语法错误。

---

## 三、Hysteria95 NAS 1.0 正式版完整构建与移植步骤（1:1 复刻流水线）

以下 10 个步骤精确描述本正式版的全部实现细节：

### 步骤 1：按 Windows 版完整逻辑重植 Go 控制面板与前端（`nas_build/main.go` + `index.html`）
1. 实现纯标准库 Go 服务（`go.mod` 为 `module hysteria95-nas` / `go 1.22`，零第三方 Go 依赖，`//go:embed index.html`）。
2. 完整移植 Windows 版核心能力：
   - **5 协议 + Base64 订阅解析器**：支持 `hy2://`/`hysteria2://`（含 `obfs`、`up_mbps`、`down_mbps`、`insecure`、`sni`）、`vless://`（含 `tls`/`reality`、`utls`、`flow`、`ws`/`grpc`）、`trojan://`、`vmess://`（Base64 JSON）、`ss://`（SIP002 与传统 Base64 格式）。
   - **Win95 Arcade Stone 控制台**：米灰石砖拟物界面（`--stone-bg: #D2CCBE`），红/灰小恶魔指示灯，单行 LCD 实时遥测栏（`/api/telemetry` 请求 `127.0.0.1:9090/connections`），`rule / global / overseas` 三模式切换，`lan_only`、节点 TCP 测速（`/api/test-nodes`）、双链路自检（`/api/diag`）。
   - **`Cache-Control: no-store` 防缓存头**：`/` 路由显式下发 `Cache-Control: no-store`，杜绝升级后浏览器仍显示旧页面。
   - **应用内 Docker Socket 自升级（`/api/upgrade/check` + `/api/upgrade/run`）**：优先经本地 `:2080` 或 `upstream_proxy` 请求 GitHub Latest API；当版本落后或 `force=1` 时，通过 `/var/run/docker.sock` 解析宿主机挂载路径，拉起 `golang:alpine` 精简编译 `sing-box.new` 并原子替换、写入 `last_core_ver`、重启内核，健康检查失败时自动从 `.bak` 回滚。

### 步骤 2：构建多阶段 `FROM scratch` 容器镜像脚本（`nas_build/Dockerfile`）
1. Stage 1 (`golang:alpine`)：
   - 接收构建参数 `HTTP_PROXY`、`HTTPS_PROXY`、`SINGBOX_VERSION`；配置 `GOPROXY=https://proxy.golang.org,direct`。
   - 安装依赖 `curl tar ca-certificates jq`，若官方源失败则自动切换 `mirrors.aliyun.com` 并 `env -u HTTP_PROXY ...` 安装。
   - 编译 `hysteria95-nas`（`CGO_ENABLED=0 GOOS=linux GOARCH=$GOARCH_VAL go build -trimpath -ldflags "-s -w"`）。
   - 拉取目标版本（默认 GitHub `releases/latest`）`sing-box` 源码，使用 `-tags "with_gvisor,with_quic,with_clash_api"` 与 `-ldflags "-s -w -X github.com/sagernet/sing-box/constant.Version=${VER}"` 精简编译，执行 `/out/sing-box version` 验证。
   - 下载离线 `.srs` 规则集至 `/out/rules/`。
2. Stage 2 (`FROM scratch`)：
   - 复制 CA 证书、`hysteria95-nas`、`sing-box`、`rules/`，设置 `SSL_CERT_FILE` 与 `ENTRYPOINT ["/app/hysteria95-nas"]`。

### 步骤 3：群晖非 root SSH 编排器与内嵌对齐机制（`scripts/hysteria95_nas_tool.py`）
1. 将 `nas_build/*` 四个源码文件 Base64 编码内嵌为 `EMBED_MAIN_GO_B64`、`EMBED_INDEX_HTML_B64`、`EMBED_DOCKERFILE_B64`、`EMBED_BUILD_NAS_PY_B64`。
2. `align_local_nas_build()` 在写入前比对字节：内容一致则跳过，若与本地有差异则先生成 `.bak.<timestamp>` 备份再对齐，避免重复备份垃圾。
3. **解决群晖 SFTP 子系统失败**：弃用 `scp.EXE`，改用 `pack_stage_tar_gz()`（过滤权限：目录与 `.sh/.py` 为 `0755`，其余 `0644`）通过 `ssh ... "rm -rf /tmp/h95_stage && tar -xzf - -C /tmp"` 流式传输。
4. **解决群晖 `sudo secure_path` 丢失 `docker` 与 `SIGPIPE`**：远程脚本头部强制导出 `SYNOLOGY_PATH_EXPORT`（含 `/usr/local/bin`、`/var/packages/ContainerManager/target/usr/bin` 等）；设置 `trap '... Line $LINENO' ERR`；先捕获 `NET_PORTS=$(netstat -tuln ...)` 再遍历端口，防止 `grep -q` 提前关闭管道触发 `pipefail` 141 退出。

### 步骤 4：交互式手动代理与节点录入（支持 `192.168.123.2:7890`）
1. 将默认代理统一切换为 `http://192.168.123.2:7890`。
2. `prompt_user_node_info()` 在 `port-deploy`/`deploy` 时交互提示用户确认代理并粘贴多行节点 URI 或 Base64 订阅（也支持 `--non-interactive`、`--node`、`--append-nodes` 参数）。
3. `build_non_tun_config_patch_py()` 将确认的 `upstream_proxy`、解析后的 `nodes[]`、`active_node_id` 以及纯 IPv4 非 TUN 安全字段原子写入群晖 `/volume1/docker/hysteria95/config.json`。

### 步骤 5：群晖 `dockerd` 失效代理透明临时桥接（`scripts/upgrade_singbox.py`）
1. 根因：`docker build` 可通过 `--build-arg HTTP_PROXY` 使用新代理，但 `docker pull` 由群晖后台 `dockerd` 守护进程执行；若 Container Manager 里仍残留失效代理（如 `192.168.123.186:7890`），会报错 `proxyconnect tcp: dial tcp 192.168.123.186:7890: connect: connection refused`。
2. 方案：在 `upgrade_singbox.py` 实现纯标准库 `TransientProxyRelay`（双向 TCP 半关闭转发），`ensure_builder_image()` 捕获到 `proxyconnect tcp` 拒绝或读取 `docker info` 残留代理时，临时监听 `0.0.0.0:<stale_port>` 并转发至 `<target_host>:<target_port>`（含环回防死循环判断），配合国内镜像列表（`docker.1ms.run`、`daocloud`、`xuanyuan`、`rat.dev`）自动完成 `golang:alpine` 拉取，拉完立即关闭监听，全程不重启 `dockerd`。
3. `remote_port_deploy.sh` 阶段 `[1/7]` 直接调用 `$STAGE_DIR/upgrade_singbox.py` 的 `ensure_builder_image("golang:alpine", proxy_url=...)`（无 Python 时保留纯 Bash 降级兜底）。

### 步骤 6：旧容器冲突强清理与启动身份校验（`build_container_launch_and_verify_lines`）
1. 根因：当群晖上存在不同名称的旧版 Hysteria95 容器（如先前加载 tar 包创建的遗留容器）占用 `--net=host :9595` 时，新容器 `hysteria95-nas` 会因端口绑定失败而重启循环，导致 `curl 127.0.0.1:9595` 误命中旧容器并出现「已写入节点但旧 UI 表单为空」假象。
2. 方案：
   - 在 `[6/7]` 启动前遍历 `docker ps -a --format '{{.ID}}|{{.Names}}|{{.Image}}'`，清理所有名称/镜像匹配 `hysteria95|hysteria-95` 或挂载源包含 `$DATA_DIR` 的冲突旧容器。
   - 若 `:9595` 仍被占用，通过 `netstat -tulnp` / `ss -tulnp` 解析 PID，结合 `/proc/$PID/cgroup`（64 位容器 ID）或 `/proc/$PID/cmdline` 清理残留占口进程/容器。
   - 在 `[7/7]` 检查 `docker inspect -f '{{.State.Running}}|{{.RestartCount}}'` 必须为 `true|0`，并用 `curl` 验证 `http://127.0.0.1:9595/` 返回内容包含 `Hysteria95-NAS`，否则输出容器日志并报错退出。

### 步骤 7：PowerShell 一键交付工程化（`src/utils/powershellGenerator.ts`）
1. 为每条单行命令末尾附加分号 `; `，防止用户在 Windows Terminal 粘贴 196 KB 文本时误连贴两次触发 `AmpersandNotAllowed` 语法错误。
2. 提供「复制 1.1+1.2 一步命令」，单次粘贴同时写入 `hysteria95_nas_tool.py`、`upgrade_singbox.py`、`run_hysteria95_nas.ps1` 并立即执行目标阶段。

### 步骤 8：全量沙盒自动化测试门禁（`scripts/test_scripts.py`）
- 共 23 项测试全数通过：
  - 全部 `.py` 文件纯 7-bit ASCII 逐字节校验与 AST 解析
  - `TransientProxyRelay` 真实 TCP 环回双向转发与半关闭测试
  - `dockerd` 失效代理桥接单元测试与 `remote_port_deploy.sh` 受限 `PATH` 端到端集成测试
  - 冲突旧容器清理 + 误命中旧 UI 拦截失败测试
  - 5 协议/Base64 订阅解析、交互式提示与 `config.json` 补丁注入测试
  - `switch-tun` 远程命令 `bash -n` 与子进程实测

---

## 四、GitHub 灾备与裸机 1:1 一键恢复验证清单

1. **GitHub 仓库目录结构（`Hysteria95-NAS-1.0`）**：
   - `nas_build/{main.go,index.html,Dockerfile,build_nas.py}`
   - `scripts/{hysteria95_nas_tool.py,upgrade_singbox.py,test_scripts.py}`
   - `restore.ps1`（Windows 裸机一键恢复与部署）
   - `restore-nas.sh`（群晖 NAS 无 PC 一键直接恢复与构建）
   - `MANIFEST.sha256`（全量核心文件 SHA-256 锁定清单）
   - `HANDOVER_V1.0.md`（本技术交接文档）
   - `README.md`
2. **新 PC / 重装系统后 1:1 复刻标准流程**：
   - 执行 `restore.ps1` 从 GitHub 拉取锁定 Tag（`v1.0.0`）归档至 `C:\DATA\antigrativity\singbox-client`。
   - 逐文件校验 `MANIFEST.sha256`，确认 100% 字节一致。
   - 调用 `python scripts/test_scripts.py` 确认沙盒测试 23/23 通过（可选跳过）。
   - 自动拉起 `hysteria95_nas_tool.py port-deploy`，输入代理与节点链接完成群晖 `hysteria95-nas` 1.0 正式版容器重构上线。
3. **上线后抽检命令（群晖 SSH）**：
   - `docker ps --filter name=hysteria95-nas`（确认 `Up` 且无重启）
   - `/volume1/docker/hysteria95/bin/sing-box version`（确认精确版本号，非 `unknown`）
   - `curl -s http://127.0.0.1:9595/api/status | head -c 400`（确认 `nodes`、`mixed_port: 2080`、`dns_strategy: ipv4_only`）
