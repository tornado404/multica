#!/bin/bash
# 一键接入告警机器人：同时配置看门狗 env 和巡检 agent env，并重置状态跑一轮验证。
# 用法: set-alert-webhook.sh <webhook-url> [飞书签名密钥]
# 支持的 webhook-url:
#   飞书群机器人   https://open.feishu.cn/open-apis/bot/v2/hook/xxxx（选了签名校验则传第二个参数）
#   企业微信群机器人 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxx
#   Server酱(微信)  https://sctapi.ftqq.com/<SendKey>.send
#   Bark(iPhone)    https://api.day.app/<你的key>
#   ntfy topic      https://ntfy.sh/<自定义主题名>
set -euo pipefail
URL="${1:?用法: set-alert-webhook.sh <webhook-url> [feishu_sign_secret]}"
SECRET="${2:-}"
python3 - "$URL" "$SECRET" <<'PYEOF'
import json, os, subprocess, sys, urllib.request

url, secret = sys.argv[1], sys.argv[2]
envf = os.path.expanduser("~/.multica-watchdog.env")

# 1) 更新看门狗 env（保留其余键，含 MULTICA_HEALTH_PAT）
lines = open(envf).read().splitlines() if os.path.exists(envf) else []
out, seen = [], set()
for l in lines:
    if l.startswith("ALERT_WEBHOOK_URL="):
        out.append("ALERT_WEBHOOK_URL=" + url); seen.add("url")
    elif l.startswith("FEISHU_SECRET="):
        if secret:
            out.append("FEISHU_SECRET=" + secret); seen.add("secret")
    else:
        out.append(l)
if "url" not in seen: out.append("ALERT_WEBHOOK_URL=" + url)
if secret and "secret" not in seen: out.append("FEISHU_SECRET=" + secret)
open(envf, "w").write("\n".join(out) + "\n")
os.chmod(envf, 0o600)
cfg = dict(l.split("=", 1) for l in out if "=" in l and not l.startswith("#"))
print("[1/3] 看门狗 env 已写入")

# 2) 巡检 agent env 全量替换：先 GET 再合并 PUT（复用看门狗的 PAT）
pat = cfg.get("MULTICA_HEALTH_PAT", "")
api = cfg.get("MULTICA_API_BASE", "http://127.0.0.1:18085")
agent = cfg.get("MONITOR_AGENT_ID", "8d00accf-646d-46ea-b65f-d2be83bcf3c2")
ws = cfg.get("MONITOR_WORKSPACE_ID", "a9918f1c-51d4-4844-8b3b-cfe7dc2e168c")
h = {"Authorization": "Bearer " + pat, "X-Workspace-ID": ws, "User-Agent": "curl/8.7.1"}
cur = json.load(urllib.request.urlopen(
    urllib.request.Request(api + "/api/agents/%s/env" % agent, headers=h), timeout=15))
env = dict(cur.get("custom_env") or {})
env["ALERT_WEBHOOK_URL"] = url
req = urllib.request.Request(api + "/api/agents/%s/env" % agent,
    data=json.dumps({"custom_env": env}).encode(),
    headers={**h, "Content-Type": "application/json"}, method="PUT")
urllib.request.urlopen(req, timeout=15).read()
print("[2/3] 巡检 agent env 已写入")

# 3) 重置看门狗状态并跑一轮（首轮基线会推送到新 webhook）
st = os.path.expanduser("~/.multica-watchdog/state.json")
if os.path.exists(st): os.remove(st)
r = subprocess.run([sys.executable, os.path.expanduser("~/multica/bin/multica_health_watchdog.py")],
                   capture_output=True, text=True)
print("[3/3] 验证轮输出：")
print(r.stdout.strip() or r.stderr.strip())
print("完成——检查手机是否收到「看门狗已部署，首轮基线」。")
PYEOF
