#!/usr/bin/env python3
"""Multica 平台健康看门狗（部署在 m3，launchd 每 5 分钟一轮，零模型依赖）。

探什么：
  1. 本机后端 /readyz（server + DB）
  2. 两个公网入口 /health（cloudflared 与 natfrp 隧道，从 m3 侧回环探测）
  3. 每个工作区的 runtimes 在线状态（新离线立即报，慢性离线每天提醒一次）
  4. 任务积压：queued/dispatched 超时（运行时不够用/派工停滞）、running 超时（疑似僵尸）
  5. autopilot：被自动暂停（pause_reason 非空，常为配额/余额耗尽）、值班巡检员失联
  6. 近 24h 任务失败次数与原因分布（超阈值告警）
  7. 每天 09:00-09:14 发一条心跳摘要，证明看门狗自己活着

告警渠道：飞书群机器人 / 企业微信群机器人 webhook（按 URL 自动识别），
ALERT_WEBHOOK_URL 为空时只写日志。同 key 告警按 repeat_min 去重。

配置：~/.multica-watchdog.env（KEY=VALUE，chmod 600）
状态：~/.multica-watchdog/state.json
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
ENV_FILE = os.path.join(HOME, ".multica-watchdog.env")
STATE_DIR = os.path.join(HOME, ".multica-watchdog")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
LOG_FILE = os.path.join(HOME, "multica", "health-watchdog.log")

DEFAULTS = {
    "MULTICA_API_BASE": "http://127.0.0.1:18085",
    "PUBLIC_CF_URL": "https://multica.dozoyen.com",
    "PUBLIC_FRP_URL": "https://mc.dozoyen.com:40816",
    "MULTICA_HEALTH_PAT": "",
    "ALERT_WEBHOOK_URL": "",
    "FEISHU_SECRET": "",
    "MONITOR_AUTOPILOT_TITLE": "值班巡检员",
    "QUEUE_STALE_MIN": "20",
    "RUNNING_STALE_MIN": "360",
    "AUTOPILOT_PAUSE_REPEAT_MIN": "360",
    "MONITOR_SILENT_MIN": "90",
    "FAILURE_ALERT_THRESHOLD": "8",
    "REPEAT_CRITICAL_MIN": "30",
    "REPEAT_WARN_MIN": "120",
    "REPEAT_CHRONIC_HOURS": "24",
    "HTTP_TIMEOUT": "20",
    "ENABLE_DIGEST": "1",
    "DIGEST_HOUR": "9",
}

UA = "curl/8.7.1"


def log(msg):
    line = "%s %s" % (datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1048576:
            with open(LOG_FILE) as f:
                tail = f.readlines()[-500:]
            with open(LOG_FILE + ".tmp", "w") as f:
                f.writelines(tail)
            os.replace(LOG_FILE + ".tmp", LOG_FILE)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                cfg[k.strip()] = v.strip()
    for k in list(cfg):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def http_get(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode()


def http_post_json(url, payload, timeout=15):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"User-Agent": UA, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode()


def api_get(cfg, path, ws=None):
    headers = {"Authorization": "Bearer " + cfg["MULTICA_HEALTH_PAT"]}
    if ws:
        headers["X-Workspace-ID"] = ws
    status, body = http_get(cfg["MULTICA_API_BASE"] + path, headers, int(cfg["HTTP_TIMEOUT"]))
    if status != 200:
        raise RuntimeError("GET %s -> %s %s" % (path, status, body[:120].decode(errors="replace")))
    return json.loads(body)


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def age_minutes(s):
    dt = parse_ts(s)
    if not dt:
        return None
    return (datetime.now(timezone.utc) - dt).total_seconds() / 60.0


def fmt_age(mins):
    if mins is None:
        return "未知时长"
    if mins < 90:
        return "%.0f分钟" % mins
    if mins < 48 * 60:
        return "%.1f小时" % (mins / 60)
    return "%.1f天" % (mins / 1440)


def feishu_sign(secret, ts):
    string_to_sign = "%s\n%s" % (ts, secret)
    mac = hmac.new(string_to_sign.encode(), digestmod=hashlib.sha256)
    return base64.b64encode(mac.digest()).decode()


def http_post_raw(url, data, headers=None, timeout=15):
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        return 0, str(e).encode()


def send_alert(cfg, title, bullets, level):
    """按 ALERT_WEBHOOK_URL 的域名自动选格式：
    飞书/企微群机器人、Server酱(个人微信)、Bark(iPhone)、ntfy topic；
    其余 URL 按飞书文本格式兜底。"""
    text = "【Multica %s】%s" % (level, title)
    if bullets:
        text += "\n" + "\n".join("• " + b for b in bullets)
    short_title = text.split("\n")[0][:32]
    url = (cfg.get("ALERT_WEBHOOK_URL") or "").strip()
    if not url:
        log("ALERT(log-only) %s | %s" % (title, " ; ".join(bullets)))
        return
    host = url.split("://")[-1].split("/")[0]
    try:
        if "open.feishu.cn" in host or "open.larksuite.com" in host:
            payload = {"msg_type": "text", "content": {"text": text}}
            secret = cfg.get("FEISHU_SECRET")
            if secret:
                payload["timestamp"] = str(int(time.time()))
                payload["sign"] = feishu_sign(secret, payload["timestamp"])
            status, body = http_post_json(url, payload)
        elif "qyapi.weixin.qq.com" in host:
            status, body = http_post_json(url, {"msgtype": "text", "text": {"content": text}})
        elif "ftqq.com" in host:  # Server酱 -> 微信「方糖」服务号
            desp = "## %s\n%s" % (title, "\n".join("- " + b.lstrip("• ") for b in bullets) if bullets else "")
            data = urllib.parse.urlencode({"title": short_title, "desp": desp}).encode()
            status, body = http_post_raw(url, data, {"Content-Type": "application/x-www-form-urlencoded"})
        elif "api.day.app" in host:  # Bark -> iPhone 推送
            status, body = http_post_json(url, {"title": short_title,
                                                "body": "\n".join(bullets) if bullets else title,
                                                "group": "multica"})
        elif "ntfy" in host:  # ntfy topic（自建或 ntfy.sh）
            prio = "high" if level in ("critical", "warn") else "default"
            status, body = http_post_raw(url, text.encode(),
                                         {"Title": short_title, "Priority": prio, "Tags": "rotating_light"})
        else:
            status, body = http_post_json(url, {"msg_type": "text", "content": {"text": text}})
        log("ALERT sent(%s) -> %s [%s] %s" % (host, title, status, body[:80].decode(errors="replace")))
    except Exception as e:
        log("ALERT send-fail %s: %r" % (title, e))


class Findings:
    """key 去重的告警收集器。level: critical/warn/chronic/info"""

    def __init__(self, state, cfg):
        self.state = state
        self.cfg = cfg
        self.items = []  # (key, level, title, bullets)

    def add(self, key, level, title, bullets):
        self.items.append((key, level, title, bullets))

    def should_send(self, key, level):
        now = time.time()
        last = self.state.get("last_sent", {}).get(key, 0)
        if level == "critical":
            window = int(self.cfg["REPEAT_CRITICAL_MIN"]) * 60
        elif level == "warn":
            window = int(self.cfg["REPEAT_WARN_MIN"]) * 60
        elif level == "chronic":
            window = int(self.cfg["REPEAT_CHRONIC_HOURS"]) * 3600
        else:
            window = 0
        return now - last >= window

    def mark_sent(self, key):
        self.state.setdefault("last_sent", {})[key] = time.time()

    def dispatch(self):
        for key, level, title, bullets in self.items:
            if level == "info" or self.should_send(key, level):
                send_alert(self.cfg, title, bullets, level)
                self.mark_sent(key)
            else:
                log("suppressed (cooldown) %s" % key)


def check_backend(cfg, f):
    status, body = http_get(cfg["MULTICA_API_BASE"] + "/readyz", timeout=int(cfg["HTTP_TIMEOUT"]))
    ok = status == 200 and b'"ok"' in body
    if not ok:
        f.add("backend_down", "critical", "后端不可用",
              ["本机 %s/readyz -> %s（server 进程或 DB 异常，查 docker logs multica-backend-1）"
               % (cfg["MULTICA_API_BASE"], status)])
    else:
        if f.state.get("backend_ok") is False:
            send_alert(cfg, "后端已恢复", ["%s/readyz 200" % cfg["MULTICA_API_BASE"]], "恢复")
        f.state["backend_ok"] = True
        return
    f.state["backend_ok"] = False


def check_public_entries(cfg, f):
    for name, url, key in [
        ("CF 隧道入口", cfg["PUBLIC_CF_URL"], "entry_cf"),
        ("frp 隧道入口", cfg["PUBLIC_FRP_URL"], "entry_frp"),
    ]:
        if not url:
            continue
        status, _ = http_get(url + "/health", timeout=int(cfg["HTTP_TIMEOUT"]))
        if status != 200:
            hint = "查 m3 cloudflared 容器与 FlClash" if key == "entry_cf" else "查 SakuraLauncher/frp 节点漂移"
            f.state["entry_down_" + key] = True
            f.add(key, "critical", "公网入口不可达: %s" % name,
                  ["%s/health -> %s（%s；CF 入口由 tunnel-watchdog 自动重启，仍告警说明未自愈）" % (url, status, hint)])
        else:
            if f.state.get("entry_down_" + key) is True:
                send_alert(cfg, "公网入口已恢复: %s" % name, ["%s -> 200" % url], "恢复")
            f.state["entry_down_" + key] = False


def check_runtimes(cfg, f, workspaces):
    prev = f.state.get("runtimes", {})
    cur = {}
    offline_now = []
    total = online = 0
    for ws_id, ws_slug in workspaces:
        try:
            runtimes = api_get(cfg, "/api/runtimes", ws_id)
        except Exception as e:
            f.add("runtimes_api_" + ws_id[:8], "warn", "运行时列表拉取失败（%s）" % ws_slug, [str(e)[:160]])
            continue
        items = runtimes if isinstance(runtimes, list) else runtimes.get("runtimes", runtimes.get("agentRuntimes", []))
        for r in items:
            rid = r.get("id") or r.get("name", "?")
            name = r.get("name") or "?"
            status = (r.get("status") or "?").lower()
            cur[rid] = {"name": name, "status": status, "ws": ws_slug}
            total += 1
            if status == "online":
                online += 1
                if prev.get(rid, {}).get("status") == "offline":
                    send_alert(cfg, "运行时已恢复在线: %s" % name, ["工作区 %s" % ws_slug], "恢复")
            else:
                age = age_minutes(r.get("last_seen_at"))
                offline_now.append((name, ws_slug, age))
    f.state["runtimes"] = cur
    for name, ws_slug, age in offline_now:
        rid_hint = name
        was_known_offline = any(
            v.get("name") == name and v.get("status") != "online"
            for v in prev.values())
        if not prev or not was_known_offline:
            f.add("runtime_offline_" + rid_hint, "critical",
                  "运行时离线: %s" % name,
                  ["工作区 %s，最后心跳 %s 前（排查该端点 daemon 是否存活/断网）" % (ws_slug, fmt_age(age))])
        else:
            f.add("runtime_offline_chronic_" + rid_hint, "chronic",
                  "运行时持续离线: %s" % name,
                  ["工作区 %s，已离线 %s" % (ws_slug, fmt_age(age))])
    f.state["runtime_summary"] = {"total": total, "online": online}


ACTIVE_STATES = {"queued", "dispatched", "waiting_local_directory"}


def check_task_snapshot(cfg, f, workspaces):
    q_stale = int(cfg["QUEUE_STALE_MIN"])
    r_stale = int(cfg["RUNNING_STALE_MIN"])
    queue_hits, run_hits = [], []
    for ws_id, ws_slug in workspaces:
        try:
            snap = api_get(cfg, "/api/agent-task-snapshot", ws_id)
        except Exception as e:
            f.add("snapshot_api_" + ws_id[:8], "warn", "任务快照拉取失败（%s）" % ws_slug, [str(e)[:160]])
            continue
        items = snap if isinstance(snap, list) else snap.get("tasks", [])
        for t in items:
            st = (t.get("status") or "").lower()
            ident = t.get("issue_identifier") or t.get("id", "?")[:8]
            agent = t.get("agent_id", "?")[:8]
            if st in ACTIVE_STATES:
                age = age_minutes(t.get("created_at") or t.get("dispatched_at") or t.get("started_at"))
                if age is not None and age >= q_stale:
                    queue_hits.append("%s agent=%s 排队%s（%s）" % (ident, agent, fmt_age(age), ws_slug))
            elif st == "running":
                age = age_minutes(t.get("started_at") or t.get("created_at"))
                if age is not None and age >= r_stale:
                    run_hits.append("%s agent=%s 已运行%s（%s）" % (ident, agent, fmt_age(age), ws_slug))
    if queue_hits:
        f.add("queue_stale", "warn", "任务排队超时（运行时不够用或派工停滞）",
              ["%d 个任务排队超 %d 分钟: %s" % (len(queue_hits), q_stale, " ; ".join(queue_hits[:5]))])
    if run_hits:
        f.add("running_stale", "warn", "任务运行超时（疑似僵尸）",
              ["%d 个任务运行超 %d 分钟: %s" % (len(run_hits), r_stale, " ; ".join(run_hits[:5]))])


def check_autopilots(cfg, f, workspaces):
    monitor_title = cfg["MONITOR_AUTOPILOT_TITLE"]
    for ws_id, ws_slug in workspaces:
        try:
            aps = api_get(cfg, "/api/autopilots", ws_id)
        except Exception as e:
            f.add("autopilots_api_" + ws_id[:8], "warn", "autopilot 列表拉取失败（%s）" % ws_slug, [str(e)[:160]])
            continue
        items = aps if isinstance(aps, list) else aps.get("autopilots", [])
        for a in items:
            title = a.get("title") or "?"
            status = (a.get("status") or "").lower()
            reason = a.get("pause_reason")
            if status == "paused" and reason:
                f.add("autopilot_paused_" + str(a.get("id", ""))[:8], "critical",
                      "autopilot 被自动暂停: %s" % title,
                      ["工作区 %s，pause_reason=%s（常见为配额/余额耗尽，需充值或换模型后手动恢复）" % (ws_slug, reason)])
            if monitor_title and monitor_title in title and status == "active":
                age = age_minutes(a.get("last_run_at"))
                if age is not None and age > int(cfg["MONITOR_SILENT_MIN"]):
                    f.add("monitor_silent", "critical", "值班巡检员失联",
                          ["巡检 autopilot「%s」上次成功运行在 %s 前（平台内模型池/运行时可能全面异常，平台自己已报不了警）" % (title, fmt_age(age))])


def check_monitor_runs(cfg, f, workspaces):
    """巡检 autopilot 自身的 run 健康度：run 僵死会阻塞后续调度（skipped 堆积），
    last_run_at 却持续更新，check_autopilots 的失联规则发现不了，单独查 runs 列表。"""
    monitor_title = cfg["MONITOR_AUTOPILOT_TITLE"]
    stale_min = int(cfg["MONITOR_SILENT_MIN"])
    for ws_id, ws_slug in workspaces:
        try:
            aps = api_get(cfg, "/api/autopilots", ws_id)
        except Exception:
            continue
        items = aps if isinstance(aps, list) else aps.get("autopilots", [])
        for a in items:
            if monitor_title not in (a.get("title") or ""):
                continue
            try:
                runs = api_get(cfg, "/api/autopilots/%s/runs?limit=4" % a["id"], ws_id)
            except Exception as e:
                f.add("monitor_runs_api_" + ws_slug, "warn", "巡检 run 列表拉取失败", [str(e)[:160]])
                continue
            ritems = runs if isinstance(runs, list) else runs.get("runs", [])
            for r in ritems:
                if (r.get("status") or "").lower() == "running":
                    age = age_minutes(r.get("triggered_at"))
                    if age is not None and age > stale_min:
                        f.add("monitor_run_zombie_" + str(r.get("task_id", ""))[:12], "critical",
                              "巡检 run 疑似僵尸（正在阻塞后续调度）",
                              ["run %s 已 running %s（daemon 侧可能早已完成但握手丢失）。"
                               "处置: POST /api/tasks/%s/cancel" % (str(r.get("task_id"))[:14], fmt_age(age), r.get("task_id"))])
            # 最近一轮失败 = 巡检员本身挂了（模型配额耗尽/运行时异常/网络），
            # 它自己报不了警，必须由本看门狗代喊
            if ritems:
                latest = max(ritems, key=lambda r: str(r.get("triggered_at") or ""))
                if (latest.get("status") or "").lower() == "failed":
                    age = age_minutes(latest.get("triggered_at"))
                    if age is not None and age <= 120:
                        f.add("monitor_run_failed_" + str(latest.get("id", ""))[:12], "critical",
                              "值班巡检员本轮运行失败",
                              ["%s 前触发的一轮失败: %s（巡检员自己已无法报警，排查其模型配额/运行时）"
                               % (fmt_age(age), (latest.get("failure_reason") or "无原因")[:200])])
            skipped = sum(1 for r in ritems if (r.get("status") or "").lower() == "skipped")
            if len(ritems) >= 3 and skipped >= 2:
                f.add("monitor_runs_skipped_" + ws_slug, "critical", "巡检调度被阻塞",
                      ["最近 %d 轮里 %d 轮 skipped，多半有僵尸 run 占着并发位，按上一条告警处置" % (len(ritems), skipped)])


def check_failures(cfg, f, workspaces):
    total, reasons = 0, {}
    for ws_id, ws_slug in workspaces:
        try:
            rows = api_get(cfg, "/api/dashboard/failures/by-agent?days=1", ws_id)
        except Exception:
            continue
        if not isinstance(rows, list):
            continue
        for row in rows:
            reason = row.get("failure_reason") or ""
            if not reason:
                continue
            n = int(row.get("task_count") or 0)
            total += n
            reasons[reason] = reasons.get(reason, 0) + n
    f.state["failures_24h"] = {"total": total, "reasons": reasons}
    if total >= int(cfg["FAILURE_ALERT_THRESHOLD"]):
        dist = " ; ".join("%s:%d" % (k, v) for k, v in sorted(reasons.items(), key=lambda x: -x[1]))
        f.add("failure_spike", "warn", "近24h任务失败 %d 次" % total,
              ["原因分布: %s（详情让值班巡检员或查 /api/agents/{id}/tasks 的 error 字段）" % dist])


def maybe_digest(cfg, f, workspaces):
    if cfg["ENABLE_DIGEST"] != "1":
        return
    now = datetime.now()
    if now.hour != int(cfg["DIGEST_HOUR"]) or now.minute > 14:
        return
    today = now.strftime("%Y-%m-%d")
    if f.state.get("digest_sent") == today:
        return
    rs = f.state.get("runtime_summary", {})
    offline = [v["name"] for v in f.state.get("runtimes", {}).values() if v.get("status") != "online"]
    fail = f.state.get("failures_24h", {})
    monitor_age = None
    for ws_id, ws_slug in workspaces:
        try:
            for a in (api_get(cfg, "/api/autopilots", ws_id) if True else []):
                if cfg["MONITOR_AUTOPILOT_TITLE"] in (a.get("title") or ""):
                    monitor_age = age_minutes(a.get("last_run_at"))
        except Exception:
            pass
    bullets = [
        "运行时: %d/%d 在线%s" % (rs.get("online", 0), rs.get("total", 0),
                                 ("，离线: " + ", ".join(offline)) if offline else ""),
        "值班巡检员上次运行: %s前" % fmt_age(monitor_age),
        "近24h失败任务: %d 次%s" % (fail.get("total", 0),
                                   ("（" + ", ".join("%s:%d" % kv for kv in sorted(fail.get("reasons", {}).items(), key=lambda x: -x[1])[:4]) + "）") if fail.get("reasons") else ""),
        "告警渠道: %s" % ("已配置机器人" if cfg["ALERT_WEBHOOK_URL"] else "未配置（仅日志），请把飞书/企微机器人 webhook 写入 ~/.multica-watchdog.env"),
    ]
    send_alert(cfg, "每日心跳摘要（看门狗存活）", bullets, "info")
    f.state["digest_sent"] = today


def main():
    cfg = load_config()
    state = load_state()
    f = Findings(state, cfg)
    first_run = not state.get("first_run_done")

    try:
        wss = api_get(cfg, "/api/workspaces")
        wsl = wss if isinstance(wss, list) else wss.get("workspaces", [])
        workspaces = [(w.get("id"), w.get("slug") or w.get("id", "")[:8]) for w in wsl]
    except Exception as e:
        workspaces = []
        if cfg["MULTICA_HEALTH_PAT"]:
            f.add("ws_list", "warn", "工作区列表拉取失败（PAT 可能失效）", [str(e)[:160]])

    check_backend(cfg, f)
    if workspaces:
        check_public_entries(cfg, f)
        check_runtimes(cfg, f, workspaces)
        check_task_snapshot(cfg, f, workspaces)
        check_autopilots(cfg, f, workspaces)
        check_monitor_runs(cfg, f, workspaces)
        check_failures(cfg, f, workspaces)

    if first_run:
        # 首轮只发一条基线摘要，不做逐项轰炸
        criticals = [t for k, lv, t, b in f.items if lv in ("critical", "warn")]
        baseline = []
        for k, lv, t, b in f.items:
            if lv in ("critical", "warn"):
                baseline.append("%s: %s" % (t, b[0] if b else ""))
        send_alert(cfg, "看门狗已部署，首轮基线",
                   baseline if baseline else ["当前未发现异常（后端/两个公网入口/运行时/积压均正常）"],
                   "info")
        for key, lv, _t, _b in f.items:  # 首轮项都标记已发，避免 5 分钟后重复轰炸
            f.mark_sent(key)
        f.state["first_run_done"] = True
    else:
        f.dispatch()
        maybe_digest(cfg, f, workspaces)

    save_state(f.state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("FATAL %r" % e)
        sys.exit(0)  # launchd 下绝不非零退出，避免 launchd 报错刷屏
