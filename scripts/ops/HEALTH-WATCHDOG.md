# Multica 平台健康监控体系（双层）

> 2026-09-30 部署于 m3 + Multica 平台。目标：运行时不够用/余额耗尽/网络故障时第一时间通过 IM 通知。

## 架构（互为备份的两层）

```
┌─ 第1层：平台内「值班巡检员」agent（GLM-5.3-Flash，免费档）
│   autopilot c158e4fd 每30分钟（:13 :43，Asia/Shanghai）
│   职责：定性巡检（读错误原文、归类失败原因）→ 有新异常才发 IM 告警
│   盲区：自己挂了叫不了 → 由第2层兜住
│
└─ 第2层：m3 看门狗（launchd 每5分钟，零模型、零外部依赖）
    ~/multica/bin/multica_health_watchdog.py
    职责：定量探测（后端/隧道/运行时/积压/僵尸/配额暂停/巡检员心跳）
         + 每天09点心跳摘要 + 巡检员失败/失联代喊
```

## 组件与路径
| 组件 | 位置 |
| --- | --- |
| 看门狗脚本 | m3:~/multica/bin/multica_health_watchdog.py（fork 内 scripts/ops/ 同步副本） |
| 配置（PAT/webhook/阈值） | m3:~/.multica-watchdog.env（chmod 600） |
| 状态/去重 | m3:~/.multica-watchdog/state.json |
| launchd | m3:~/Library/LaunchAgents/com.zoyen.multica-health-watchdog.plist（StartInterval 300） |
| 日志 | m3:~/multica/health-watchdog.log（>1MB 自动截尾） |
| 巡检 agent | zoyen 工作区「值班巡检员」8d00accf，runtime=ZCode(sgdkn.local) |
| 巡检 autopilot | c158e4fd（每30分钟，run_only） |
| 专用只读 PAT | 名为 health-monitor 的 mul_ PAT（存于看门狗 env 与 agent custom_env） |

## 告警渠道接入（唯一待办）
看门狗按 URL 域名自动识别以下五种通道，任选其一；巡检 agent 原生支持前两种：

| 通道 | URL 长相 | 获取方式 |
| --- | --- | --- |
| 飞书群机器人 | `https://open.feishu.cn/open-apis/bot/v2/hook/xxxx` | 群设置→群机器人→自定义机器人（选了签名校验需同时配 FEISHU_SECRET） |
| 企业微信群机器人 | `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxx` | 群右键→添加群机器人 |
| Server酱（个人微信） | `https://sctapi.ftqq.com/<SendKey>.send` | 微信扫码登录 sct.ftqq.com，关注「方糖」服务号 |
| Bark（iPhone） | `https://api.day.app/<key>` | App Store 装 Bark，首页复制 |
| ntfy | `https://ntfy.sh/<自定义主题>` | ntfy app 订阅同名主题 |

拿到 URL 后在 m3 上一条命令完成两处配置 + 当场验证（会收到一条首轮基线）：
```
~/multica/bin/set-alert-webhook.sh '<webhook-url>' ['飞书签名密钥']
```
（内部动作：改 ~/.multica-watchdog.env → 复用 PAT 合并更新巡检 agent env → 重置状态跑一轮。
选飞书/企微以外的通道时，同时把 agent 提示词第 4 步的 curl 换成对应格式。）

## 关键判据（可调，在 env 文件）
QUEUE_STALE_MIN=20 排队超时｜RUNNING_STALE_MIN=360 疑似僵尸｜MONITOR_SILENT_MIN=90 巡检员失联
FAILURE_ALERT_THRESHOLD=8 近24h失败阈值｜REPEAT_* 去重窗口｜ENABLE_DIGEST=1 每天09点摘要

## 运维备忘
- 巡检 run 僵尸会 skip 阻塞后续调度：`POST /api/tasks/<task_id>/cancel`（需 PAT），看门狗会带 task_id 告警
- 巡检员用 bigmodel/GLM-5.3-Flash：与平台其他 GLM agent 共享账户 5 小时滚动限额，耗尽时巡检失败——看门狗会代喊「巡检员本轮运行失败」，等重置即可，无需处理
- m3 看门狗的公网入口探测从 m3 本机回环发起；本机 Mac 侧的 FlClash 假警（负缓存/新建 TLS 被掐）它探测不到，属已知边界
- 换 PAT：重新创建后同步改两处（env 文件 + agent env），并 `launchctl kickstart -k gui/501/com.zoyen.multica-health-watchdog`
