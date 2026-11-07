# OpenViking 与 Multica CLI 对话记忆存储说明

更新时间：2026-09-17

本文说明本机两个 OpenViking 实例与 Multica CLI/Codex 多智能体对话记忆的边界、当前故障判断和建议的收敛方案。

## 结论先行

- `127.0.0.1:1933` 是宿主机上的个人记忆库；当前进程由 `/Users/mac/.local/bin/openviking-server --config /Users/mac/.openviking/ov.conf` 启动，版本为 `0.4.16`。
- `127.0.0.1:1934` 由 OrbStack 监听，属于项目/客户记忆库。Multica CLI 不应默认写入它。
- `viking://user/default/peers/.../memories` 是“某个 peer 的长期记忆目录”，不是对话原文目录，也不是每次 CLI 对话必然写入的日志目录。
- 当前看到的 `peers` 目录主要是历史配置产生的空壳。当前 Codex 插件状态中 121 个状态文件有 115 个 `workspacePeerId` 为空、0 个绑定了非空 peer；这能解释为什么新对话没有落到用户期望的工作区 peer。
- 对话原文首先写到 `viking://user/default/sessions/<session-id>/messages.jsonl`；只有 Stop/PreCompact/SessionEnd 或空闲回收触发 commit，才会进入归档，并由 VLM/embedding 提炼为长期 memory。`sessions` 存在不代表 `memories` 已产生。

## 两个服务的边界

| 服务 | 证据 | 建议用途 |
| --- | --- | --- |
| 1933 | `~/.openviking/ov.conf`，storage workspace 为 `~/.openviking/data` | 个人 Codex/Multica CLI 的捕获、回忆和会话归档 |
| 1934 | OrbStack 进程监听 `127.0.0.1:1934` | 项目/客户知识库；由项目配置显式选择 |

服务选择由客户端的 `~/.openviking/ovcli.conf` 或 `OPENVIKING_URL` 等环境变量决定。当前 `~/.openviking/ovcli.conf` 的 URL 是 1933，且当前 shell 没有 `OPENVIKING_*` 覆盖变量，因此本机 Codex 插件的目标端口是 1933。不要把两个实例共用一个数据目录、同一组身份或模糊的自动切换脚本。

## 实际存储逻辑

```text
Multica/Codex turn
  -> Stop hook 读取 Codex transcript
  -> /api/v1/sessions/cx-<codex-session-id>/messages
  -> pending_tokens 达到阈值，或 PreCompact/SessionEnd/下次启动 sweep
  -> /commit
  -> OpenViking 归档 + memory extractor
  -> user/default/memories 或 user/default/peers/<peer>/memories
```

### 会话层

插件把 Codex session 映射为 `cx-<codex-session-id>`，增量追加 user/assistant turn。插件本地状态位于 `~/.openviking/codex-plugin-state/`，其中 `transcriptPath` 是 Codex 本地 transcript，`capturedTurnCount` 是已发送的游标。

### 长期记忆层

`commit` 才是提炼长期记忆的边界。提炼还依赖服务器端 VLM 和 embedding：VLM 负责从会话抽取记忆，embedding 负责索引和召回。即使消息已成功进入 session，VLM/embedding 失败也可能只留下会话/归档而没有可检索 memory。

### peer 层

peer 是隔离长期记忆的逻辑身份。新版本插件默认优先由 git origin 推导 peer；显式 `peerId` 或 `OPENVIKING_PEER_ID` 可以固定身份。旧版本/历史配置曾把完整工作目录路径作为 peer，于是产生了大量类似：

```text
viking://user/default/peers/-Users-mac-multica-workspaces-...-workdir/memories
```

目录名本身不表示内容写入成功；`size: 0` 且只有 `memories` 子目录通常表示 peer 在首次访问时被创建，但没有成功 commit/extract 的记忆文件。

## 当前问题判断

当前不是单一“1933 不可用”问题：

1. 1933 健康检查返回 `healthy: true`，所以服务本身在运行。
2. 当前 CLI 客户端明确指向 1933。
3. 1933 的 `user/default/sessions` 有大量会话，说明至少部分捕获链路曾经创建过 session。
4. 当前插件状态的 `workspacePeerId` 几乎全部为空，说明当前工作区 peer 绑定没有生效；不能期待内容出现在指定的 `peers/<path>` 下。
5. 指定 peer 目前只有空的 `memories` 目录，符合“历史 peer 壳被创建，但没有成功提炼长期记忆”的表现。
6. 现有 `ov.conf` 的 VLM、embedding、query planner 都依赖外部模型服务；是否能真正完成抽取和索引，还必须看 `openviking-server doctor` 与服务日志，不能仅凭 HTTP health 判断。

## 推荐方案

### 1. 固定个人库连接，不让项目库被误写

保留个人 CLI 配置为 1933，并将 1934 只放到项目客户项目的显式配置中。每次切换前验证：

```bash
OPENVIKING_CONFIG_FILE=/Users/mac/.openviking/ovcli.conf ov health
lsof -nP -iTCP:1933 -sTCP:LISTEN
lsof -nP -iTCP:1934 -sTCP:LISTEN
```

### 2. 为 Multica CLI 使用稳定、可读的 peer

不要继续让每个 worktree/临时目录成为一个 peer。建议给“个人 Multica CLI 多智能体对话”固定一个显式 peer，例如 `multica-cli-personal`；项目客户记忆另设 `multica-customer-<name>`。这样工作区临时目录、端口和 worktree 变化都不会造成新记忆分叉。

配置优先采用插件支持的 `OPENVIKING_PEER_ID` 或 Codex 插件的 `ovcli.conf` peer 配置；修改前先确认当前插件版本的字段解析，并重启 Codex，使 hook 与 MCP proxy 使用同一配置。不要只改 `viking://` 路径，也不要手工 mkdir 目标目录。

### 3. 确认捕获开关和 hook 信任

检查 Codex 插件是否仍启用 `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact`、`SessionEnd` 五类 hook；必要时用 `OPENVIKING_DEBUG=1` 启动 Codex，观察：

```text
~/.openviking/logs/codex-hooks.log
```

重点查找 `append/messages`、`commit`、`transcript_unreadable`、HTTP 状态码和 trace id。不要把“模型回复正常”当成 hook 已执行的证据。

### 4. 修复/验证服务器端抽取能力

在不重启正在使用的服务前先执行只读诊断：

```bash
openviking-server doctor
```

重点确认 embedding provider、VLM provider、磁盘空间和待处理任务。当前 `/health` 只能证明 Web 服务存活，不能证明抽取链路可用。若 doctor 或日志显示 provider 认证/模型不可用，应先修复 1933 的 `ov.conf`，再做回放测试。

### 5. 用一轮最小闭环验收，而不是看目录数量

新建一轮短对话，内容包含一个明确、可检索的事实；结束 Codex 会话以触发 `SessionEnd`，然后逐层验证：

```bash
ov ls viking://user/default/sessions
ov ls viking://user/default/peers/multica-cli-personal/memories
ov find "这轮验收事实的独特关键词"
```

验收标准是：

- session 下有非空 `messages.jsonl` 或已提交的 history；
- 固定 peer 下出现实际 memory 文件，而不只是 `memories/` 目录；
- `ov find` 能召回该事实；
- 下一轮 Codex 的自动 recall 日志显示命中或至少完成查询；
- 1934 的目录没有新增写入。

## 历史空目录处理

不要直接批量删除 `peers`。先导出/核对目标目录是否只有空的 `memories` 子目录，并确认没有任何归档或资源引用。确认后再按精确 URI 小批量清理；删除是不可逆的，且空目录本身占用通常远小于误删记忆的代价。

## 建议的实施顺序

1. 备份 1933 数据和 `~/.openviking/ovcli.conf`。
2. 运行 `openviking-server doctor`，确认 VLM/embedding。
3. 固定个人 peer，并重启一个新的 Codex/Multica CLI 进程。
4. 用最小事实做 Stop → SessionEnd → commit → recall 闭环测试。
5. 闭环通过后，再决定是否迁移历史 session 或清理旧空 peer。

## 不应采用的做法

- 不把 `sessions`、`peers`、`memories` 当成同一个目录层级来理解。
- 不通过手工创建目录、改 URI 或复制目录来“修复”记忆写入。
- 不让个人库和客户库共用 `ovcli.conf`、环境变量或数据目录。
- 不在没有确认实际内容的情况下批量 `rm` 空 peer；先保留证据和备份。
- 不以 `/health 200` 或“目录列表变多”作为记忆功能正常的验收。
