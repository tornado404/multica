#!/usr/bin/env python3
"""Multica 成员级任务失败监控（每 10 分钟一轮，聚焦 LLM 额度/限流问题）。

与 multica_health_watchdog.py 的分工：
  - watchdog：平台级健康（后端/入口/运行时/积压/autopilot）
  - 本脚本：成员级失败信号 — 遍历每个 workspace 的每个 agent，
    拉取最近失败任务，解析 error 中的 429/rate limit/quota/insufficient/billing 等模式，
    按 agent+原因去重告警，避免同一个 agent 同一个问题反复轰炸。

告警渠道：复用 ALERT_WEBHOOK_URL（飞书/企微/Server酱/Bark/ntfy 自动识别）。
配置：~/.multica-watchdog.env（与 watchdog 共享）。
状态：~/.multica-watchdog/member-monitor-state.json
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
ENV_FILE = os.path.join(HOME, ".multica-watchdog.env")
STATE_DIR = os.path.join(HOME, ".multica-watchdog")
STATE_FILE = os.path.join(STATE_DIR, "member-monitor-state.json")
LOG_FILE = os.path.join(HOME, "multica", "member-failure-monitor.log")

DEFAULTS = {
    "MULTICA_API_BASE": "http://127.0.0.1:18085",
    "MULTICA_HEALTH_PAT": "",
    "ALERT_WEBHOOK_URL": "",
    "FEISHU_SECRET": "",
    "HTTP_TIMEOUT": "20",
    "TASKS_PER_AGENT": "20",
    # 告警去重窗口（秒）：同一 agent + 同一原因类别在此窗口内只告警一次
    "REPEAT_WINDOW_SEC": "1800",
    # 连续失败多少次才告警（避免单次偶发问题触发噪音）
    "MIN_CONSECUTIVE_FAILURES": "2",
    # 只看最近多少小时内的失败
    "LOOKBACK_HOURS": "2",
}

UA = "curl/8.7.1"

# failure_reason 标准值 -> 监控类别的映射
# 参见 server/pkg/taskfailure/failure.go 的 canonical reason 定义
REASON_CATEGORY_MAP = {
    "agent_error.provider_capacity_or_rate_limit": "429_rate_limit",
    "agent_error.provider_quota_limit": "quota_exhausted",
    "agent_error.provider_auth_or_access": "auth_expired",
    "agent_error.provider_server_error": "provider_5xx",
    "agent_error.provider_network": "network",
    "agent_error.context_overflow": "context_exceeded",
    "agent_error.agent_timeout": "timeout",
    "timeout": "timeout",
    "agent_error.missing_config": "missing_config",
    "agent_error.model_not_found_or_unavailable": "model_error",
    "agent_error.runtime_version_unsupported": "runtime_error",
    "agent_error.runtime_missing_executable": "runtime_error",
    "agent_error.process_failure": "process_failure",
    "agent_error.unknown": "unknown",
    "queued_expired": "queued_expired",
    "runtime_offline": "runtime_offline",
}

    # 只关注不可重试的最终失败类别（可重试的中间失败由系统自动处理）
    WATCHED_CATEGORIES = {
        "429_rate_limit",
        "quota_exhausted",
        "auth_expired",
        "context_exceeded",
    }

    # 可自动重试的 failure_reason（参见 server/internal/service/task.go retryableReasons）
    # 这些原因导致的失败在 attempt < max_attempts 时不告警，由系统自动重试
    RETRYABLE_REASONS = {
        "agent_error.provider_server_error",
        "agent_error.provider_network",
        "runtime_offline",
        "runtime_recovery",
        "timeout",
    }

# error 文本的正则模式（当 failure_reason 不可用时的 fallback）
FAILURE_PATTERNS = [
    ("429_rate_limit", re.compile(r"(^|[^0-9])(429|529)([^0-9]|$)|rate.?limit|too.?many.?request|请求过于频繁|限流|overloaded|no capacity", re.I)),
    ("quota_exhausted", re.compile(r"(^|[^0-9])402([^0-9]|$)|quota|insufficient.?balance|billing|credit|余额|额度|欠费|exceeded|exhaust|monthly.?usage", re.I)),
    ("auth_expired", re.compile(r"unauthorized|(^|[^0-9])40[13]([^0-9]|$)|forbidden|not.?logged.?in|token.*expir|api.?key.*invalid|认证失败", re.I)),
    ("context_exceeded", re.compile(r"context.*(length|limit|exceed|window)|token.*limit|上下文.*超", re.I)),
    ("network", re.compile(r"connection.*(refused|reset|error)|stream.*disconnect|dial.?tcp|dns|i/o.?timeout", re.I)),
    ("model_error", re.compile(r"model.*(error|unavailable|not.*found)|invalid.*model", re.I)),
]


def log(msg):
    line = "%s %s" % (datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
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
        raise RuntimeError("GET %s -> %s %s" % (path, status, body[:200].decode(errors="replace")))
    return json.loads(body)


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def classify_failure(failure_reason, error_text):
    """优先使用标准 failure_reason 字段分类，fallback 到 error 文本正则匹配。

    failure_reason 是 server/pkg/taskfailure/classify.go 写入的 canonical 值
    （如 agent_error.provider_quota_limit），比自由文本可靠得多。
    """
    # 1. 优先使用标准 failure_reason
    if failure_reason:
        cat = REASON_CATEGORY_MAP.get(failure_reason)
        if cat:
            return cat
        # 未知的 agent_error.* 前缀也归入 unknown
        if failure_reason.startswith("agent_error."):
            return "unknown"

    # 2. fallback: 正则匹配 error 文本
    if error_text:
        for name, pattern in FAILURE_PATTERNS:
            if pattern.search(error_text):
                return name
    return "other"


def error_summary(error_text):
    """截取 error 的前 200 字符作为告警摘要。"""
    if not error_text:
        return "无错误信息"
    return error_text[:200].replace("\n", " ").strip()


def send_alert(cfg, title, bullets, level):
    """与 watchdog 相同的告警发送逻辑。"""
    # 延迟导入 watchdog 的 send_alert 以保持一致性，或者内联实现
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
                import base64, hashlib, hmac
                ts = str(int(time.time()))
                string_to_sign = "%s\n%s" % (ts, secret)
                mac = hmac.new(string_to_sign.encode(), digestmod=hashlib.sha256)
                payload["timestamp"] = ts
                payload["sign"] = base64.b64encode(mac.digest()).decode()
            status, body = http_post_json(url, payload)
        elif "qyapi.weixin.qq.com" in host:
            status, body = http_post_json(url, {"msgtype": "text", "text": {"content": text}})
        elif "ftqq.com" in host:
            import urllib.parse
            desp = "## %s\n%s" % (title, "\n".join("- " + b.lstrip("• ") for b in bullets) if bullets else "")
            data = urllib.parse.urlencode({"title": short_title, "desp": desp}).encode()
            req = urllib.request.Request(url, data=data, method="POST",
                                          headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    status, body = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, body = e.code, e.read()
        elif "api.day.app" in host:
            status, body = http_post_json(url, {"title": short_title,
                                                "body": "\n".join(bullets) if bullets else title,
                                                "group": "multica"})
        elif "ntfy" in host:
            prio = "high" if level in ("critical", "warn") else "default"
            req = urllib.request.Request(url, data=text.encode(), method="POST",
                                          headers={"User-Agent": UA, "Title": short_title, "Priority": prio, "Tags": "rotating_light"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    status, body = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, body = e.code, e.read()
        else:
            status, body = http_post_json(url, {"msg_type": "text", "content": {"text": text}})
        log("ALERT sent(%s) -> %s [%s] %s" % (host, title, status, body[:80].decode(errors="replace")))
    except Exception as e:
        log("ALERT send-fail %s: %r" % (title, e))


def get_agent_tasks(cfg, agent_id, ws_id):
    """获取某个 agent 的最近任务列表。"""
    try:
        tasks = api_get(cfg, "/api/agents/%s/tasks?limit=%s" % (agent_id, cfg["TASKS_PER_AGENT"]), ws_id)
    except Exception:
        return []
    if isinstance(tasks, list):
        return tasks
    return tasks.get("tasks", [])


def check_agent_failures(cfg, f, ws_id, ws_slug, agent):
    """检查单个 agent 的失败任务。"""
    agent_id = agent.get("id", "")
    agent_name = agent.get("name", "?")
    if not agent_id:
        return

    tasks = get_agent_tasks(cfg, agent_id, ws_id)
    if not tasks:
        return

    lookback_hours = int(cfg["LOOKBACK_HOURS"])
    cutoff = datetime.now(timezone.utc).timestamp() - lookback_hours * 3600

    # 统计每个失败类别的最新错误和连续失败次数
    # category -> {latest_error, latest_reason, latest_ts, count}
    fail_categories = {}
    for t in tasks:
        status = (t.get("status") or "").lower()
        if status != "failed":
            continue
        completed_at = parse_ts(t.get("completed_at") or t.get("updated_at"))
        if not completed_at:
            continue
        if completed_at.timestamp() < cutoff:
            continue

        error_text = t.get("error") or ""
        failure_reason = t.get("failure_reason") or ""
        category = classify_failure(failure_reason, error_text)

        if category not in fail_categories:
            fail_categories[category] = {
                "latest_error": error_text,
                "latest_reason": failure_reason,
                "latest_ts": completed_at.isoformat(),
                "count": 0,
                "sample_task_id": str(t.get("id", ""))[:12],
            }
        fail_categories[category]["count"] += 1
        # 保留最新的 error
        if completed_at.isoformat() > fail_categories[category]["latest_ts"]:
            fail_categories[category]["latest_ts"] = completed_at.isoformat()
            fail_categories[category]["latest_error"] = error_text
            fail_categories[category]["latest_reason"] = failure_reason
            fail_categories[category]["sample_task_id"] = str(t.get("id", ""))[:12]

    min_consec = int(cfg["MIN_CONSECUTIVE_FAILURES"])

    for category, info in fail_categories.items():
        if info["count"] < min_consec:
            continue
        # 只关注 LLM 额度/限流相关的类别
        if category not in WATCHED_CATEGORIES:
            continue

        alert_key = "member_fail_%s_%s_%s" % (ws_slug, agent_name, category)
        level = "critical" if category in ("429_rate_limit", "quota_exhausted") else "warn"

        # 构建告警标题
        category_labels = {
            "429_rate_limit": "429 限流",
            "quota_exhausted": "额度耗尽",
            "auth_expired": "认证失效",
            "context_exceeded": "上下文超限",
            "network": "网络异常",
            "provider_5xx": "Provider 5xx",
        }
        label = category_labels.get(category, category)
        title = "Agent「%s」%s 连续失败 %d 次" % (agent_name, label, info["count"])

        bullets = [
            "工作区: %s" % ws_slug,
            "Agent: %s" % agent_name,
            "最近 %dh 内连续失败: %d 次" % (lookback_hours, info["count"]),
            "原因类别: %s" % label,
            "failure_reason: %s" % (info.get("latest_reason") or "无"),
            "错误摘要: %s" % error_summary(info["latest_error"]),
            "最近失败时间: %s" % info["latest_ts"],
            "样例任务: %s" % info["sample_task_id"],
        ]

        if category == "429_rate_limit":
            bullets.append("建议: 检查 LLM 服务商的限流策略，考虑降低并发或更换 API endpoint")
        elif category == "quota_exhausted":
            bullets.append("建议: 检查 LLM 账户余额/额度，及时充值或切换到备用模型")
        elif category == "auth_expired":
            bullets.append("建议: 检查 API key 是否过期，重新认证或更换 key")

        f.add(alert_key, level, title, bullets)


def main():
    cfg = load_config()
    state = load_state()
    f = Findings(state, cfg)
    first_run = not state.get("member_monitor_first_run_done")

    if not cfg["MULTICA_HEALTH_PAT"]:
        log("MULTICA_HEALTH_PAT 未配置，跳过成员级监控")
        return

    # 获取所有 workspace
    try:
        wss = api_get(cfg, "/api/workspaces")
        wsl = wss if isinstance(wss, list) else wss.get("workspaces", [])
        workspaces = [(w.get("id"), w.get("slug") or w.get("id", "")[:8]) for w in wsl]
    except Exception as e:
        log("工作区列表拉取失败: %r" % e)
        workspaces = []

    total_agents = 0
    total_failed = 0

    for ws_id, ws_slug in workspaces:
        try:
            agents = api_get(cfg, "/api/agents", ws_id)
        except Exception as e:
            f.add("agents_api_%s" % ws_id[:8], "warn", "Agent 列表拉取失败（%s）" % ws_slug, [str(e)[:160]])
            continue

        agent_list = agents if isinstance(agents, list) else agents.get("agents", [])

        for agent in agent_list:
            total_agents += 1
            agent_name = agent.get("name", "?")
            try:
                check_agent_failures(cfg, f, ws_id, ws_slug, agent)
            except Exception as e:
                log("检查 agent %s/%s 失败: %r" % (ws_slug, agent_name, e))
                total_failed += 1

    state["member_monitor_last_run"] = datetime.now(timezone.utc).isoformat()
    state["member_monitor_stats"] = {
        "workspaces": len(workspaces),
        "agents_checked": total_agents,
        "api_errors": total_failed,
    }

    if first_run:
        # 首轮只发摘要，不逐项轰炸
        f.add("member_monitor_baseline", "info", "成员级失败监控已部署",
              ["本轮检查 %d 个 workspace / %d 个 agent" % (len(workspaces), total_agents),
               "关注类别: 429限流 / 额度耗尽 / 认证失效 / 超时 / 上下文超限",
               "告警将按 agent + 原因类别去重（窗口 %s 分钟）" % (int(cfg["REPEAT_WINDOW_SEC"]) // 60)])
        for key, lv, _t, _b in f.items:
            f.mark_sent(key)
        f.state["member_monitor_first_run_done"] = True
        f.dispatch()
    else:
        f.dispatch()

    save_state(f.state)
    log("成员级监控完成: %d ws / %d agents / %d api-errors / %d findings"
        % (len(workspaces), total_agents, total_failed, len(f.items)))


class Findings:
    """与 watchdog 相同的去重告警收集器。"""

    def __init__(self, state, cfg):
        self.state = state
        self.cfg = cfg
        self.items = []

    def add(self, key, level, title, bullets):
        self.items.append((key, level, title, bullets))

    def should_send(self, key, level):
        now = time.time()
        last = self.state.get("last_sent", {}).get(key, 0)
        window = int(self.cfg["REPEAT_WINDOW_SEC"])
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


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("FATAL %r" % e)
        sys.exit(0)  # launchd 下绝不非零退出
