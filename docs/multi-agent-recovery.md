# 第四阶段 · 增量重规划与故障恢复

沿用 [Bingo 运行时委派](multi-agent-runtime.md) 和 [隔离编辑](multi-agent-editing.md)。启用协作即可使用改图工具。持久化默认关闭，启用后每个运行只有一个调度器拥有写入权，不需要数据库服务。

## 启动与接管

在目标仓库执行。PowerShell 示例假设已安装当前版本并配置模型凭据。

```powershell
$goal = "分别调查退出逻辑和压缩策略，根据证据调整任务依赖，最后总结"
$opts = @("-m","openai/gpt-4o-mini","-t",$goal,"-c","bingo.multi_agent.enabled=true","-c","bingo.multi_agent.checkpoint=true")
bingo-swe-agent run @opts
```

启动输出中的 `.bingo/runs/<run_id>/events.jsonl` 包含 32 位运行 ID。若调度器异常退出，回到原目录、使用相同目标和配置，等旧租约到期后执行以下命令。替换下面的示例 ID。

```powershell
bingo-swe-agent run @opts --resume-run 0123456789abcdef0123456789abcdef
```

- 恢复范围是任务图、预算、已验收产物、当前候选和消费版本。主 Agent 开启新会话，先查询 task_status 并检查工作区。不会重播私有消息、Bash、浏览器动作或未完成的模型请求。保留旧根轨迹时用 -o 指定新路径。
- 正常关闭、显式取消或完成的运行不可重开。原目录、任务、模型名、模型端点、预算或授权配置不一致时拒绝接管。编辑运行还依赖原工作区基线和运行私有 Git 仓库，已验收的编辑恢复后要重新集成验证。
- 仅恢复可信本地检查点。SQLite 文件保存在运行目录内，内容包括任务请求和摘要，可能包含敏感信息。不会保存整份源文件快照、模型凭据配置和子 Agent 私有历史。不要将 .bingo 加入版本控制。
- 运行时限取 agent.wall_time_limit_seconds 的正值与 bingo.multi_agent.run_seconds 的较小值，默认后者为 3600 秒。停机时间计入时限。lease_seconds 默认 30 秒，调度器每隔约三分之一租期续约。旧所有者失去写入权后不能向 SQLite 发布结果。进程异常退出时，已发给模型商的调用可能仍然计费，未结尝试按预留上限记账。
- 恢复时原 running 任务从新 attempt_id 重新开始，已结束的子进程不会复用。调度端依次检查当前尝试、文件内容、上游产物版本和状态。过期验收请求会被拒绝。若原文件丢失或越权，先核对文件再恢复。
- 最终应用补丁前先记录由运行、基线和逻辑任务集合生成的稳定操作键。已启用检查点时，同一运行重复确认同一成功提交返回已记录结果。若在应用阶段中断，自动恢复会停止，先对照 merge-*.json、对应 patch 和 git diff 核对实际内容，避免重复写入。该保障仅覆盖调度器管理的最终补丁应用。

## 改图协议

先用 task_status 获取 graph_version 和任务 ID。每次成功新增任务或改图会递增图版本。Worker 在 submit_result 中可选填 proposal，包含 operation、reason、goals 和 related_tasks。主 Agent 审查后经 replan_tasks 发送完整变更，Worker 无调度权限。

```json
{
  "change_id": "review-after-parser",
  "graph_version": 3,
  "operation": "dependencies",
  "targets": ["reviewTaskId"],
  "depends_on": ["parserTaskId"]
}
```

| operation | 参数与效果 |
|---|---|
| add | additions 为完整的 delegate_task 请求列表，引用当前图中的任务 ID |
| split | targets 一个旧 ID，additions 至少两项。继承原前置条件，后继改为等待全部新任务 |
| merge | targets 至少两个旧 ID，additions 一项。取合并集合之外的前置条件并重连后继 |
| dependencies | 指定一个目标，用 depends_on 替换完整前置列表，空数组解除依赖 |
| refresh | 显式重跑 targets，重新读取授权输入并重新评估其后继 |

同一 change_id 及同一内容重发返回原结果，不重复增加任务。版本过期、环、未知任务、重复请求、越权或读写冲突都会阻止改图。旧节点保留 retired 记录。任务上限 max_tasks 默认 12，含被替换的节点。max_replans 默认 8，max_no_progress 默认 3。验收到新的任务结果版本后清零连续无进展计数。超限后可继续验收现有任务或由主 Agent 收尾。

假设 A → B → C，D 与这条链独立。刷新 A 时 D 保持原样。A 的产物、B 的任务定义和文件均不变时，B 复用原结果。若 B 需要重跑但输出未变，C 的其他输入也未变，C 仍可复用。变更与正在执行的任务相交时先撤销旧执行权。只在任务提交、调度、结果验收、恢复或显式刷新时检查文件，不常驻监听文件系统。

## 受限角色和通信

delegate_task 或 additions 中可使用下面的 role 字段。保持原模型和上下文隔离，为单项任务选择职责和工具。读取任务使用下面的两项工具，具有 edit_code 及写入授权的编辑任务还需要 replace_text。协议、深度、允许的工具和调用预算都由程序校验。

```json
{
  "name": "api-auditor",
  "instructions": "核对公开接口签名变化并给出文件行号",
  "tools": ["read_file", "submit_result"],
  "protocol": "evidence-v1",
  "depth": 1,
  "max_calls": 4
}
```

点对点交付沿依赖边进行。仅同一运行内、读取范围覆盖上游资料的任务能接收已验收产物。inbox 保存发送者、接收任务、关联 ID 和版本引用。message_id 按运行、源、目标和产物版本稳定生成，消费版本随任务检查点保存。调度器按当前图重新构造收件箱，重试时不会在收件箱中累加重复消息。当前范围是本机父子进程，未引入跨机器消息队列。

## 实现与回退

- `src/minisweagent/bingo/planning.py` 构造候选图并拓扑校验，checkpoint.py 实现 SQLite 检查点和租约。scheduler.py 负责调度、失效、复用和恢复，workspace.py 重新打开私有 Git 基线。
- delegation.py、supervisor.py 和 worker.py 定义工具、提议和角色约束，`src/minisweagent/run/bingo.py` 提供恢复入口。回归命令为 `python -m pytest -q tests/bingo`。
- 去掉 checkpoint 和恢复参数可继续使用内存调度。去掉 write_roots 只保留只读委派。关闭 bingo.multi_agent.enabled 恢复原单 Agent 入口。新检查点不改写旧轨迹，旧版只能审阅 events.jsonl，不能恢复新状态。

## 本地对照

在 Windows、Python 3.10.20 环境，用相同的本地模型协议服务、默认调用预算和 CLI 用例，对比第三阶段提交 `dd76d21` 与第四阶段实现。为比较原路径，两个版本均未开启 SQLite。每项执行一次，耗时取 pytest 调用阶段，Token 是测试服务固定返回的输入输出合计，包含主 Agent 和子任务。

| 任务 | 第三阶段 | 第四阶段 | 两版各自 Token | 冲突 / 重试 |
|---|---|---|---|---|
| 单 Worker 只读委派 | 通过，12.01 秒 | 通过，10.34 秒 | 720 | 均为 0 / 0 |
| 双编辑任务集成与应用 | 通过，14.34 秒 | 通过，14.02 秒 | 2040 | 均为 0 / 0 |

两组均通过 2/2。测试用于确认原流程兼容，不能代表真实模型的修复率、速度或费用。恢复专项使用真实 SQLite 文件、独立子进程和受控中断，未进行跨主机、断电或真实付费模型测试。
