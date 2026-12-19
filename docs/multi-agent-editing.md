# Bingo 并行编辑（第三阶段）

## 启用

在**干净的目标 Git 仓库根目录**启动已安装的 Bingo。模型需要支持工具调用。下面用 PowerShell 示例授权 src 和 tests 下的已有源码。请将任务中的文件换成目标仓库里两个独立模块。

```powershell
$bingo = 'E:\agent\mini-swe-agent-review'
& "$bingo\.venv\Scripts\python.exe" -m minisweagent.run.bingo run -m openai/gpt-4o-mini -c "$bingo\docs\multi-agent-editing.yaml" -t "请同时委派两个 edit_code 任务，分别修复 src/a.py 与 src/b.py。核对各自补丁，集成、验证和审查后再应用。"
```

示例使用[随附 YAML](multi-agent-editing.yaml)。按需修改安装路径，或在目标仓库之外保存自己的配置，用 `-c 文件路径` 加载。

```yaml
bingo:
  multi_agent:
    enabled: true
    workers: 2
    read_roots: [src, tests]
    write_roots: [src, tests]
    calls: 32
    seconds: 180
```

- 未设置 write_roots 时沿用[只读委派](multi-agent-runtime.md)。关闭 enabled 回到原单 Agent 路径。mini 和 compare 不启用写入。
- 从当前 HEAD 建立运行私有 Git 仓库，原分支、暂存区和用户提交历史不参与子任务写入。暂存、未暂存或未跟踪改动都会阻止新建可写批次。忽略文件和未跟踪的 .bingo 运行目录不进入快照。遇到脏工作区仍可以只读委派，不会自动提交、清理或暂存用户文件。建议在独立的干净检出中运行，配置和输出放在仓库外或 .bingo 内。
- 仅支持本地 Git、已有受跟踪的文本源文件、单层编辑任务和每次运行一次最终应用。写范围必须同时落在读范围内。文件类型、链接与大小限制沿用 delegation.snapshot。主 Agent 的 Bash 仍有本机权限，使用可信仓库并保留交互确认。确认授权前核对路径和目标。不要在集成期间并发修改原仓库。

## 从委派到应用

示例为一次 delegate_task 请求。第二个独立任务用不同的 request_id 和文件名，先发出两个请求再等待。一次读、改、复读、提交至少需要四次工具调用，可为复杂工作增加调用预算。

```json
{
  "request_id": "fix-a",
  "goal": "修复解析函数对空字符串的处理",
  "capabilities": ["edit_code"],
  "read_paths": ["src/a.py"],
  "write_paths": ["src/a.py"],
  "depends_on": [],
  "budget": {"calls": 8, "seconds": 120},
  "acceptance": ["空字符串返回空列表，正常输入行为不变"]
}
```

1. 调度器检查写写、读写交叉，以及 Python 导入的传递依赖。相交时返回冲突任务 ID，拒绝后一个请求。可将相关修改放进同一任务，或在前一批落地并形成新基线后单独处理。只读调查可先被验收再作为输入。depends_on 只传已验收的证据，不会自动叠加其他分支。
2. 每个编辑尝试分配独立分支和 Worktree。模型在自己的内存快照上使用 read_file、replace_text 和 submit_result。替换要求唯一匹配，引用修改后的行前需重新读取。模型没有 shell 或任意路径写入工具。可信执行端把编辑结果写入该尝试的工作树，核对真实差异、语法、空白问题和授权范围，再创建私有提交。取消或过期结果没有集成权。
3. wait_task 或 task_status 返回候选结果，artifact 包含基线提交、结果提交、补丁、实际文件、符号与接口变化、可能受影响的调用方和依赖输入版本。主 Agent 阅读补丁并用 review_task 验收。核对任务是否全部达标，失败或被拒绝的任务不会进入集成。
4. 所有任务停止并完成审查后，调用 `integrate_tasks({})`。它将已接受的修改逐个 cherry-pick 到全新的集成工作树，复核文件范围，重建导入关系，拒绝新出现的跨任务依赖。检查结果绑定实际集成 commit。主 Agent 需查看合并后的 patch、interfaces、affected、tests 和 checks，核对共享接口调用方。检测到冲突或验证失败时禁止应用，保留现场。
5. 调用 `apply_integration`，传入返回的完整 commit 和 `reviewed=true`。系统重新检查原 HEAD、工作区、输入和已验收提交集合，从私有 Git 对象重新生成补丁，先执行 git apply --check。成功后修改保留为**未暂存差异**，不会创建用户提交。主 Agent 仍需按原流程提交最终回复。reviewed 是主 Agent 的审查声明，默认交互确认可由人复核，--yolo 会跳过人工确认。

## 验证级别

默认检查 Git 差异和修改过的 Python 文件编译，不执行仓库代码。verified 仅表示本次配置中的检查通过。Python 依赖分析按模块名保守匹配，可能误报同名模块，也可能遗漏动态导入、运行时注册和大文件。其他语言依赖显式读写集合。生产任务应配置项目自己的构建、类型检查与测试。将下列字段放到 bingo.multi_agent 下，换成本机已有且预装项目依赖的可信 Linux 镜像和项目实际命令。

```yaml
check_image: project-ci:local
check_timeout: 180
checks:
  - [python, -m, pytest, -q, -p, "no:cacheprovider"]
  - [python, -m, mypy, --cache-dir=/tmp/mypy, src]
```

命令由本地配置提供，模型不能传入验证命令。每条命令使用独立 Docker 容器，禁止自动拉取、禁网、禁新增特权、移除 capabilities，限制 CPU、内存、进程数和时长。代码只读挂载到 /code，可写临时空间为 /tmp。需要写构建产物的项目应使用镜像内预置的构建脚本，在 /tmp 中工作。容器不注入宿主模型凭据。配置检查后，Docker 不可用、镜像缺失、超时或非零退出都阻止通过。

## 产物与恢复

运行目录为 `.bingo/runs/<run_id>/`。repo 保存私有 Git 对象和分支，edit-* 和 merge-* 目录保存任务与集成现场，同名 .patch、.json 和检查日志用于核对。可在集成树执行 `git status` 查看冲突。失败时保留原工作区，在新的干净基线上复核补丁。应用前放弃批次无需恢复文件。应用后如需撤销，先对对应合并补丁运行 `git apply --reverse --check <补丁路径>`，确认没有后续改动冲突再反向应用。保留的目录含源码，勿加入版本控制，结束运行并确认不需要恢复后再清理对应运行目录。

## 实现和测试

- `src/minisweagent/bingo/workspace.py` 管理私有仓库、分支、工作树、补丁、检查和最终应用。相邻 impact.py 提供 Python 导入、符号及接口分析。
- delegation.py、worker.py、scheduler.py、supervisor.py 负责编辑授权、执行、冲突准入和主 Agent 工具。`src/minisweagent/run/bingo.py` 按配置装配。
- 在项目根运行 `.venv\Scripts\python.exe -m pytest -q tests/bingo`。需要 Git、可写临时目录及本地 HTTP 回环。tests/bingo/test_delegation.py 使用临时仓库、本地模型协议服务和真实子进程。

本次在 Windows、Python 3.10.20、Git 2.47.1 上执行 Bingo 回归，17 项通过，1 项因缺 Chromium 跳过。两个编辑子进程、独立工作树、CLI 集成与应用、越权和冲突检查、基线漂移保护均已验证。Docker 引擎不可用，已验证配置容器检查后失败会阻止应用，尚未验证容器成功运行、真实付费模型或全仓回归。
