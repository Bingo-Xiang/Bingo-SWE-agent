# Bingo 运行时委派（第二阶段）

本文说明默认的只读委派。需要子 Agent 并行修改已有文件时，另见[第三阶段并行编辑](multi-agent-editing.md)。

需要调整依赖、复用上游结果或恢复中断任务时，参见[第四阶段增量重规划与故障恢复](multi-agent-recovery.md)。

在目标仓库运行。使用支持工具调用的模型，凭据沿用 Bingo 的本地配置。以下 PowerShell 示例针对本项目，模型名可替换。

```powershell
.venv\Scripts\python.exe -m minisweagent.run.bingo run -m openai/gpt-4o-mini -c bingo.multi_agent.enabled=true -c bingo.multi_agent.workers=2 -t "请先用 delegate_task 并发委派两个只读调查，分别分析 src/minisweagent/agents/default.py 的退出路径和 src/minisweagent/bingo/context.py 的压缩边界。核对两份证据并验收，最后总结。"
```

也可以在安装后使用 `bingo-swe-agent run`。主模型决定何时委派，打开开关不会预建助手，也不会改变已经启动的旧会话。默认确认模式下可检查目标、路径、预算再批准。保留原有 `--yolo` 行为，启用后主 Agent 仍可直接执行本地命令。只在可信工作区使用。

## 配置与回退

可把以下内容存为单独 YAML，用 `-c 文件路径` 加载。示例将只读范围缩小到 src 和 tests。

```yaml
bingo:
  multi_agent:
    enabled: true
    workers: 2
    max_tasks: 12
    calls: 24
    seconds: 120
    read_roots: [src, tests]
```

- 默认关闭。删除新增配置或最后传 `-c bingo.multi_agent.enabled=false` 即回退。无需迁移历史轨迹。mini、compare 和基准入口不参与委派。
- workers 是单次运行的子进程上限，取 1 到 4。同一宿主进程所有运行共享 4 个子执行名额，各 CLI 进程独立。主 Agent 在原线程运行，等待不占子名额。每次尝试创建新的 DefaultAgent、ReaderModel、消息历史、压缩器和临时目录。
- max_tasks 统计逻辑任务。calls 是所有子任务共享的模型调用预算，派发时预留，结束按实际使用返还余量。seconds 限制每次子执行，取它和请求时限的较小值，包含进程启动。父任务仍受 agent.step_limit 和 wall_time_limit_seconds 约束。
- agent.cost_limit 按父子已知费用检查，子任务分配部分剩余额度。计费按模型返回后结算，并行在途请求和最后一次调用可能超额。模型不提供价格时无法精确核算。执行途中失联采用预留上限估算，不能撤回已经发出的外部请求。不要把它作为供应商硬扣费上限。

## 工具和结果

主模型调用 delegate_task 的参数示例。run_id、parent_task_id 由调度器绑定，不接受模型指定其他运行或父任务。

```json
{
  "request_id": "inspect-loop",
  "goal": "找出退出消息被写入的位置",
  "capabilities": ["read_code"],
  "read_paths": ["src/minisweagent/agents/default.py"],
  "write_paths": [],
  "depends_on": [],
  "budget": {"calls": 4, "seconds": 90},
  "acceptance": ["给出具体文件、行号和触发条件"]
}
```

1. 返回 task_id 和状态。相同 request_id、相同内容返回原任务，异参冲突。只可依赖同一运行的既有子任务 ID，且本次读取范围必须覆盖其文件。新增边始终指向更早的节点。
2. task_status 可列任务或按 task_id 查看 agent_id、attempt_id、input_version 和结果。wait_task 可指定 task_id，默认最多等 30 秒，等待到期后可再次查询。未指定 ID 时返回列表。并行任务各自完成，等待验收时已释放执行名额。
3. 对 pending_review 检查 summary 和 evidence，用 review_task 提交 task_id、attempt_id、input_version、accept。只有 accepted 解锁后继。文件版本变化时返回 stale，应基于新快照和新 request_id 重新委派。上游失败后已 blocked 的下游也需要重新提交。
4. cancel_task 传 task_id。retry_task 对已回收的 failed 或 timed_out 任务传 task_id 和 attempt_id，最多重试一次。旧尝试不得验收。主任务退出时取消未完成任务。交互式 Ctrl+C 仍遵循原临时中断语义，用户在提交确认时追加新目标会在下一次主模型调用前取消未决工作。
5. 主任务轨迹仍由 -o 控制。目标工作区 `.bingo/runs/<run_id>/events.jsonl` 记录状态、身份、时间和用量。取消后可看到同一终态的回收结算事件。事件不含私有对话或文件正文，不提供重启恢复。原始根轨迹可能含代码和调查摘要，应限制访问。

## 边界与验证

默认 read_roots 为当前工作区。仅支持本地环境、固定 reader 角色和一层委派。每项最多 16 个明确的 UTF-8 源文件，合计 256000 字节，包含当前未提交内容。拒绝写路径、路径逃逸、隐藏目录、链接、二进制及白名单外的扩展名。文件名过滤无法识别所有敏感内容，授权前检查文件和目标，获准内容将发给所配置的模型。子工具只有 read_file 和 submit_result。独立进程用于上下文和生命周期隔离，不提供操作系统级恶意代码沙箱。主 Agent 保留唯一代码写入权。

- `src/minisweagent/run/bingo.py` 负责装配。新增 `src/minisweagent/bingo/` 下的 delegation.py 定义协议和快照，supervisor.py 对接工具，scheduler.py 管理调度及验收，worker.py 运行和回收子进程。
- `.venv\Scripts\python.exe -m pytest -q tests/bingo/test_delegation.py` 使用本机 HTTP 服务和真实子进程，覆盖单 Agent 对照、动态添加、同角色隔离、单槽推进、预算、超时、取消、重试、过期结果和依赖。完整 Bingo 回归使用 `.venv\Scripts\python.exe -m pytest -q tests/bingo`。需可写临时目录和本地回环网络。

本次实测使用 Windows、Python 3.10.20，临时目录指向项目 .bingo 下独立目录。在允许本地回环的环境运行 tests/bingo，12 项通过（含 7 项新增测试），1 项因缺 Playwright Chromium 跳过。改动的 Python 文件通过 Ruff。未跑全仓回归、真实付费模型或多任务性能对照，不能由此推断真实修复率和费用收益。
