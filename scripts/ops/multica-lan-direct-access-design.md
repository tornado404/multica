# Multica 办公网自动选路方案（节省 NATFRP 流量）

- 状态：✅ 已灰度生效（2026-10-12 13:53 本机 Mac）。分支 feat/zcode-app-runtime，提交 ab0d6d758 / e7f24ce8d / 148185a97（148185a97 修复关键拨号 bug：LAN transport 原先拨请求 URL 地址=隧道域名，切了路由流量仍走隧道）。部署=桌面 App 内嵌 daemon 换装为 148185a97 构建 + launchctl setenv MULTICA_DAEMON_LAN_DIRECT_ADDR=192.168.31.201:8443（持久化 plist com.multica.daemon-lan-route.plist）；实测 health route=lan、4 条 ESTABLISHED 连接直达 192.168.31.201:8443、零隧道连接。备份：App 内嵌 multica.bak-e7f24ce8d-20261012、~/.multica/bin/multica.bak-pre-lan-route-20261012-134433。回滚=换回备份二进制+删 plist+launchctl unsetenv+重启 App。遗留：无——本机 Mac 与 m3 daemon 均已生效（m3 2026-10-12 14:04，重启用 ~/multica/bin/start-multica-daemon.sh，env 注入该脚本；m3 Cellar 文件 r-x 需先 chmod u+w；m3 备份 multica.bak-pre-lan-route-20261012-140339，健康端口 19514）。修复代码尚未推上游 fork 远端，由每日 autoupdate 自然携带。
- 日期：2026-10-10（代码 2026-10-12 落地并部署）
- 涉及机器：Mac 客户端（`192.168.31.89`）、m3 服务端（`192.168.31.201`）

## 1. 目标与约束

Mac 与 m3 在同一办公网时，Multica daemon 的 API 与 WebSocket 连接走 m3 内网；离开办公网或内网服务不可用时，自动恢复现有 NATFRP 隧道。切换不要求用户改 profile、换 URL 或手动重启 daemon，并继续使用 HTTPS 严格校验证书。

现有 server URL 和公网隧道保持为 `https://mc.dozoyen.com:40816`。新增的内网目的地址是 `192.168.31.201:8443`。选路只改变底层 TCP 连接目的地，URL 主机名继续为 `mc.dozoyen.com`，让 TLS SNI 和证书主机名校验保持不变。

## 2. 已知事实

以下网络数据来自 2026-10-10 的现场记录；实现前应在目标 Mac 和 m3 上复核一次。

| 项目 | 记录 |
|---|---|
| 当前 daemon URL | `https://mc.dozoyen.com:40816`；这是当前 profile 的配置值，不是代码写死值 |
| m3 公网路径 | NATFRP 公网 `:40816` 转发到 m3 的 `127.0.0.1:8443`，由 Nginx 终止 TLS |
| m3 内网路径 | Nginx `:8443` 反代到 Multica backend `127.0.0.1:18085` |
| TLS | `mc.dozoyen.com` 证书从 Mac 访问内网 `192.168.31.201:8443` 时严格校验通过 |
| 内网健康检查 | `https://mc.dozoyen.com:8443/readyz` 直连 `192.168.31.201` 返回 `200` |
| 延迟样本 | 内网 `0.031s`，公网隧道 `0.133s`；这是单次样本，不代表流量节省量 |
| m3 的 `:40816` | 当前由 OrbStack 动态分配的 CI 容器占用，不应作为 m3 内网监听端口 |
| DNS 规则 | Mac 的 Mihomo hosts 当前将 `mc.dozoyen.com` 指向 NATFRP 中继地址 `60.215.128.232`、`150.139.247.4` |
| daemon 当前实际出口 | 待复核。仓库的 HTTP transport 和 WebSocket dialer 都使用环境代理；若实际 daemon 进程继承了 `HTTPS_PROXY`，它可能绕开 Mihomo 的 DNS 规则 |

仓库代码显示 daemon 接受单个 `MULTICA_SERVER_URL`，并从它构造 HTTP API 与 WebSocket 地址；它没有多 URL 的自动选路。HTTP transport 基于 Go 默认 transport，WebSocket dialer 明确使用 `http.ProxyFromEnvironment`。daemon 通过一个 WebSocket 为当前 runtime 集合发送心跳，默认间隔 15 秒；这不是 14 条独立 TCP 长连接。代码位置见 [`config.go`](../../server/internal/daemon/config.go)、[`client.go`](../../server/internal/daemon/client.go) 和 [`wakeup.go`](../../server/internal/daemon/wakeup.go)。

## 3. 方案结论

推荐在 Multica daemon 中增加一个可选的内网直连目标和共享选路器，不新增本地代理进程，不改系统 hosts，不改 NATFRP 公网端口。保留现有 URL：

```text
MULTICA_SERVER_URL=https://mc.dozoyen.com:40816
MULTICA_DAEMON_LAN_DIRECT_ADDR=192.168.31.201:8443
```

`MULTICA_DAEMON_LAN_DIRECT_ADDR` 未设置时保持现有网络行为。设置后，选路器只对该 daemon server URL 生效：

1. 每 5 秒对 `192.168.31.201:8443` 做一次 HTTPS `GET /readyz`，使用 `mc.dozoyen.com` 作为 TLS ServerName，保留系统 CA 和严格证书校验，不携带 daemon token。
2. 连续两次成功后选 LAN；连续两次失败后选现有隧道。每次探测超时初始设为 500ms。两次确认用于避免短暂丢包导致反复切换。
3. LAN 选中时，HTTP transport 和 WebSocket dialer 将底层 TCP 目标 `mc.dozoyen.com:40816` 映射到 `192.168.31.201:8443`。请求 URL、Host、TLS SNI 和证书校验仍使用 `mc.dozoyen.com`。
4. 隧道选中时，恢复原来的 DNS、代理环境变量和连接方式；不要把中继 IP 固定进 daemon 代码。
5. 当路线改变时，关闭 HTTP 连接池中的空闲连接，并关闭旧路线上的 daemon WebSocket，让它立即用新路线重连。正在执行的 HTTP 请求允许完成；失败请求按现有重试和 HTTP 心跳轮询机制处理。路线变更触发的 WebSocket 重连应重置退避，不等待已经增长到的最长退避时间。

选路器需要同时接入 daemon 的 HTTP client 和 WebSocket dialer。LAN 直连仅绕过该 Multica server origin 的环境代理；WAN 路径及其他 origin 保留现有 `ProxyFromEnvironment` 行为。这样环境中存在 `HTTPS_PROXY` 时，办公网内仍可直连，离开办公网时仍遵从原来的网络出口设置。

建议在现有健康状态输出或 daemon 日志中记录 `route=lan|tunnel`、最近探测结果和切换时间，不记录 token、请求头或请求体。状态信息用于确认实际选路，不能只以“内网地址探测成功”推断 daemon 已经切换。

## 4. 为什么不采用原候选方案

| 方案 | 评审结论 |
|---|---|
| A：端口对齐 + 多 IP hosts | 不采用。需要改 NATFRP 公网端口或服务端监听；多 IP 的解析顺序和连接失败后的重试不能作为有界、可观测的切换保证。当前需求可在 daemon 的 TCP dial 层处理端口映射。 |
| B：Mac hosts 看门狗 | 不采用。除了端口不一致，还要重载 Mihomo 内核；改的是整台 Mac 的 DNS 路由，并会中断其他应用连接。 |
| C：独立 TCP 中继 + hosts 指向 `127.0.0.1` | 不采用为首选方案。它只在新 TCP 连接建立时选择上游，已有 WebSocket 不会迁移；全局 hosts 还会把浏览器等其他应用带进中继。若保留为应急备选，必须定义活动连接切换与失败回滚。 |
| daemon 内选路 | 推荐。只作用于 Multica API；不依赖 NATFRP 分配新端口、不碰系统 DNS，并可由 daemon 协调 HTTP 连接池与 WebSocket 重连。代价是需要发布新版 daemon。 |

## 5. 实施步骤

1. **复核并记录基线**：读取实际 daemon 进程是否设置 `HTTPS_PROXY` / `https_proxy`，并确认连接的远端地址；在 14 个 runtime 正常工作的代表性办公时段记录 NATFRP 隧道流量增量、runtime 数、任务活动和 daemon 所选路线。请求频率不能代替字节数，先确认当前真实出口并记录流量，再判断节省量。
2. **增加可选配置与选路器**：在 `server/internal/daemon/config.go` 读取内网目标；未配置时不改变行为。选路器对 LAN endpoint 做 HTTPS readiness 探测，并提供当前路由与路由变化通知。
3. **接入两类连接**：在 `server/internal/daemon/client.go` 的 HTTP transport 和 `server/internal/daemon/wakeup.go` 的 WebSocket dialer 使用同一个选路状态。保持 URL hostname 和 TLS 验证，处理环境代理与 LAN 直连的边界。
4. **处理路线变化**：清理 HTTP 空闲连接，关闭旧 WebSocket 并立即重连；不主动切断正在执行的普通 HTTP 请求。路线变化期间允许短暂 WebSocket 重连，HTTP 心跳轮询继续提供恢复路径。
5. **Mac 灰度发布**：仅在目标 Mac 设置内网目标，先观察 route 状态和实际连接目标，再扩大使用时间。服务端 Nginx、NATFRP、Mihomo hosts 和其他客户端不需改动。

## 6. 验收条件

- 同一办公网内连续两次 readiness 成功后，daemon 状态显示 `lan`；HTTP API 与 WebSocket 的实际 TCP 目标为 `192.168.31.201:8443`。
- 离开办公网，或 m3 readiness 连续失败后，daemon 显示 `tunnel` 并使用现有 `mc.dozoyen.com:40816` 连接方式。无需改 URL、profile 或重启 daemon。
- 路线状态变化后，HTTP 空闲连接不再复用旧路线，WebSocket 连接关闭并自动重连；初始验收目标为 15 秒内建立新路线。实际重连时间应记录并与目标比较。
- 使用错误主机名或不受信任证书的 LAN 服务不会被选中；全过程不关闭 TLS 证书验证，探测请求不带认证 token。
- 未配置 `MULTICA_DAEMON_LAN_DIRECT_ADDR` 时，daemon 的 URL、代理选择和网络行为与当前版本一致。
- 使用 runtime 数和任务活动相近的办公时段，对比改动前后的 NATFRP 流量计数；报告实际字节差和样本时长，不根据心跳条数推算节省量。

## 7. 风险与回滚

- LAN readiness 只表示健康检查时 m3 可用；连接实际建立前网络仍可能变化。每条新连接都要使用最新路由状态，失败时必须重新探测并退回隧道。
- 路线变化会让 WebSocket 重连，期间任务唤醒可能稍有延迟；daemon 的 HTTP 心跳轮询应持续工作。不得声称连接无中断或已建立 TCP 流可以原地迁移。
- 如果 `HTTPS_PROXY` 等环境代理正在使用，LAN 路径必须针对 Multica server origin 绕过它，WAN 路径及其他目的地继续保留现有代理行为。
- 回滚：从 Mac daemon 的启动环境中移除 `MULTICA_DAEMON_LAN_DIRECT_ADDR` 并重启 daemon；原 `MULTICA_SERVER_URL` 和 NATFRP 路径恢复生效。无需备份或修改 `database.sqlite`、Mihomo hosts 或 m3 端口配置。

## 附：现场复核命令

```bash
# 内网 HTTPS readiness：验证证书，不使用 -k
curl -sS -o /dev/null -w '%{http_code}\n' \
  --resolve mc.dozoyen.com:8443:192.168.31.201 \
  https://mc.dozoyen.com:8443/readyz

# 对比延迟；该样本只说明延迟，不代表字节节省量
curl -sS -o /dev/null -w 'lan=%{time_total}\n' \
  --resolve mc.dozoyen.com:8443:192.168.31.201 \
  https://mc.dozoyen.com:8443/api/health
curl -sS -o /dev/null -w 'tunnel=%{time_total}\n' \
  https://mc.dozoyen.com:40816/api/health

# m3 端口角色复核
ssh 192.168.31.201 'lsof -nP -iTCP -sTCP:LISTEN | grep -E "8443|40816"'
```
