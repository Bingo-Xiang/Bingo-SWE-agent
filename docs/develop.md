# 从需求到交付

`bingo-swe-agent develop` 用一个支持工具调用的模型做技术选型、规划和审查，沿用现有调度器、独立子进程和 Git Worktree。每轮可并发执行多个编辑任务。只有通过集成和审查的结果才作为下一轮基线。需要 Git 和已配置的模型。原有 `run` 和 `compare` 入口保留。

## 快速开始

在已安装当前版本的环境中，先查看计划。示例中的目标目录既可以不存在，也可以是空目录。

```powershell
$goal = "开发每天吃什么问答助手。按预算、忌口和已有食材推荐菜品，支持历史记录。选择简单技术栈，提供启动说明和测试。"
bingo-swe-agent develop -m openai/gpt-4o-mini --root ./daily-food -t $goal --plan-only
```

只想生成补丁时去掉 --plan-only。希望通过审查后直接写入目标目录时使用 --apply。

```powershell
bingo-swe-agent develop -m openai/gpt-4o-mini --root ./daily-food -t $goal --apply
bingo-swe-agent memory --root ./daily-food
```

每次 develop 都会新建一次运行并重新生成计划。--plan-only 不锁定后续调用的计划。默认模式只在目标 .bingo 中生成私有代码和补丁。默认不自动安装依赖、不启动生成的服务、不部署，也不在用户分支创建提交。--apply 是对本次运行自动落地的授权，建议先使用补丁模式。补丁可用 git apply --check 检查。手动应用补丁不会登记项目记忆。

## 计划和自动选型

1. 从授权范围收集最多 400 个文件名、导出符号、模块依赖及常用框架标志。识别 package.json、pyproject.toml、requirements.txt 等清单，读取仍有效的项目决策。模型依据当前需求、项目现状和历史选择技术栈，生成 stack、rationale、decisions 与 rounds。若有硬性要求，请在需求中指明并复核计划。
2. 每轮的任务使用唯一 key，声明目标、已有资料、写入文件、验收条件和调用预算。单项任务读写并集不超过 16 个文件。写写或读写交叉需要分轮。新模块应先由前一轮创建，再由下一轮引用。计划无效时会停止并说明原因。
3. 子 Agent 用 read_file、replace_text、write_file 编辑私有快照。完整写入已有文件前需读取，创建新文件时自动创建中间目录，不生成空目录。修改后需重新读取才能提供行号证据。不支持删除和重命名。拒绝隐藏目录、越界、链接及不允许的扩展名。开发模式额外允许常见源码清单、JSON、TOML、YAML、SCSS 等文本格式。
4. 同轮任务可调用 send_message 与 read_messages 讨论接口。收件人是同批任务 key，发送时提供 message_id 和简短 text。相同发送者重复发送同一 ID 和内容不会重复写入，异参冲突会拒绝。按 after 游标读取，每页最多 8 项。消息仅在该轮可用，不提供跨机器通信，也不会自动阻塞等待回复。不要发送凭据或私有代码。
5. 每个任务生成独立补丁与影响报告，程序核对授权范围和证据。集成后由单独模型调用审查本轮补丁、目标和检查结果。单轮审查最多 100000 字符。通过后仅在私有 Git 仓库创建提交。最终生成一个相对初始版本的补丁。

## 检查和自动修复

子 Agent 的 run_tests 可在内存中检查 Python 编译、JSON 解析和指定的文本断言。例如 `{"contains":{"src/dish.py":["def recommend("]}}`。这些检查不执行项目代码。默认还执行 Git 差异检查和修改后 Python 代码编译。应用完整测试套件需要在[示例配置](develop.yaml)中指定受信任的本地镜像和验证命令，用 -c 加载。

- worker_checks 在每个子任务自己的工作树上进行，适合模块单测。checks 在每轮的集成树上进行，适合集成测试、类型检查和构建。镜像要自带依赖。沿用[隔离编辑的容器约束](multi-agent-editing.md)，代码只读挂载于 /code，不允许联网或隐式拉取镜像。
- 子任务、检查或审查失败后，失败原因会传入下一次尝试的 repair_feedback，失败批次从上一个通过的基线重新执行，已通过的轮次保留。每轮最多额外尝试 repair_limit 次，默认 2。全局受 max_replans、调用、时间和费用预算限制。不要在测试中输出密钥，失败日志的末尾可能作为修复依据发送到模型。
- 默认最多 2 个子 Worker、32 项计划任务、120 次模型调用。每项默认 10 次，可在计划中设为 3 到 20。调用预算包含选型规划、编辑和审查。模型费用由供应商返回后估算，无法保证不超出最后一次和在途请求的金额。
- Python 使用 AST，JS、TS、TSX 和 Vue 使用静态导入、导出和符号引用分析。支持相对路径、index 模块、常见 @/ 与 ~/ 别名、字面量动态 import 和 Vue 宏。复杂别名、动态拼接、类型推导与组件模板仍可能漏判或误判。应继续执行项目自己的类型检查和测试。

## 基线、记忆和安全

- 支持空目录、无提交的空 Git 仓库、干净的 Git 项目。Git 项目仅复制 HEAD，不复制忽略文件，交付前复查基线及路径。工作区有未提交改动时先在独立干净检出中运行。
- 对最初由 develop 从空目录交付且还没有 Git 提交的项目，.bingo/generated.json 记录已生成文件的指纹。后续开发仅加载这些已交付文件。指纹变化时先保留人工修改并建立 Git 基线，程序不会自动覆盖。
- .bingo/project.sqlite3 在 --apply 成功后记录技术栈、决策与文件指纹，保留最多 32 次交付。规划时查询最近 6 次，仅在当前授权内仍有匹配文件时使用。memory 命令显示当前有效记录。过滤常见敏感字段并不能识别任意隐私内容，请勿把密钥放进任务。跨会话记忆与[单次运行恢复](multi-agent-recovery.md)相互独立，develop 暂不跨进程恢复整个多轮流程。
- .bingo/build-*/ 下包含计划 plan.json、轮次记录 rounds.json、私有仓库 source、交付补丁 delivery.patch。原始代码、内部决策、对话和日志可能敏感。只在可信仓库中运行，保持 .bingo 不进入版本控制。回退时保留需要的补丁，未应用的私有运行不影响业务代码。
- 要在交互式 run 中使用新工具，需要设置 bingo.multi_agent.enabled=true、development=true 和 write_roots。新文件必须同时在 read_paths、write_paths 和 create_paths 内。每轮通信使用 peers 中的 request_id。默认关闭额外的创建、整文件覆盖和通信工具。
