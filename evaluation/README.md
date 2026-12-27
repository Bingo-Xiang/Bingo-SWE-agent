# Bingo 的 SWE-bench Verified 本地评测

从项目根目录运行。此版本提供 smoke 一题、quick 五题，默认 quick。真实执行调用现有 Bingo 修复入口使用的 InteractiveAgent、BingoModel、上下文管理器和 Docker shell，采用单 Agent 的非交互模式。这里测试的是修复循环，不覆盖 develop 或多 Agent 委派。模型调用发生在宿主进程，模型能使用的工具仅限无网络容器中的 bash。不会操作当前项目的工作树。

## 初次准备

Windows PowerShell 示例。需要 Python 3.10+、Git、已安装的本项目及可访问的 Linux Docker Engine。先在 Docker Desktop 确认实际数据盘空间。工具不会自动安装系统组件、迁移 Docker 数据或清除缓存镜像。

```powershell
.\.venv\Scripts\Activate.ps1
$env:PYTHONUTF8 = "1"
$root = "E:\agent\AgentEval"
python -m pip install -r evaluation/runner-requirements.txt
python -m venv "$root\harness"
& "$root\harness\Scripts\python.exe" -m pip install -r evaluation/requirements.txt
python evaluation/evaluate.py doctor
python evaluation/evaluate.py init
python evaluation/evaluate.py validate
```

在已有环境中可直接从 doctor 开始。init 只下载一次完整元数据文件（约 6 MB），核对 SHA-256 和两份题单，不下载全部镜像。validate 只给官方 Harness 提供 smoke 的 gold 选项，单独保存环境验证报告，不调用模型。验证失败时先检查官方日志。评分器用独立 Python 环境，避免改变已有 Agent 的模型依赖。WSL 内使用 Linux Python 和独立的 harness/bin/python，E:/ 自动映射至 /mnt/e/。可用 --root 指定仓库外的其他目录。

## 执行与结果

以下 run 会消耗模型 API 额度。默认从 MSWEA_GLOBAL_CONFIG_DIR 所指目录或项目 .mini-config 的 .env 读取配置，沿用 MSWEA_MODEL_NAME 和现有模型提供商设置。不要把密钥填进 YAML、模型名或版本标签。

```powershell
python evaluation/evaluate.py run --mode smoke
python evaluation/evaluate.py run --mode quick --version v1 --workers 1
python evaluation/evaluate.py history
python evaluation/evaluate.py resume --run-id RUN_ID
python evaluation/evaluate.py report --run-id RUN_ID
python evaluation/evaluate.py compare --runs RUN_ID_1 RUN_ID_2
python evaluation/evaluate.py clean --dry-run
```

YAML 默认配置为 evaluation/config.yaml。可通过 --config、--model、--timeout、--max-steps、--max-tokens 覆盖。默认并发 1，上限 2。指定 --version 只给当前代码加标签，不会切换分支。每次运行生成独立 UTC 时间和随机后缀，控制台打印目录。正常运行结束返回 0（包括 Agent 未解决），环境异常或 gold 失败返回非零。Ctrl+C 取消，已完成的任务保留。相同 run_id 有文件锁。resume 读取原始配置，跳过已完成任务，包括正常失败和空补丁；已落盘的预测只重新评分，中断时没有保存预测的任务会从头执行，可能再次计费。不要跨版本续跑。

每次执行在 root/results/RUN_ID 下保存 config.yaml、metadata.json、predictions.jsonl、metrics.json、summary.csv 和可直接打开的 report.html。每题目录中保存 change.patch、agent.json、result.json、events.jsonl，运行期间可跟踪 attempt-*/events.jsonl。每次评分使用全新的子目录及 Harness run_id。原始官方日志位于该目录的 logs/run_evaluation 下。报告可排序、按任务或仓库搜索、按状态筛选，点击任务 ID 展开问题、工具轨迹、补丁和官方结果。比较仅接受相同任务、资源、模型和计价配置的完整运行，拒绝混入环境错误和 gold。差值为后一次减前一次，gained、lost、both_failed 对应新增解决、退化和两次均未解决。

## 题单与官方评分

使用 [SWE-bench Verified](https://huggingface.co/datasets/SWE-bench/SWE-bench_Verified/tree/78f471bf655a3137b2e8a75af1501690ec009ec3) test 的 500 条记录。锁定 revision 78f471bf655a3137b2e8a75af1501690ec009ec3 和 common.py 中的 Parquet 哈希，使用 [官方 Harness](https://www.swebench.com/SWE-bench/guides/evaluation/) 的 [swebench 5.0.2](https://pypi.org/project/swebench/5.0.2/)。样本按仓库及官方预计修复耗时分层，层内按 ID 排序后用随机种子 42 抽样。日常运行直接读取 smoke.json 和 quick.json。仅需重现题单时执行 python evaluation/sample.py E:/agent/AgentEval/test.parquet。

| 任务 | 官方难度 | 模式 |
|---|---|---|
| pytest-dev__pytest-7205 | 少于 15 分钟 | smoke、quick |
| django__django-11728 | 15 分钟到 1 小时 | quick |
| sympy__sympy-12489 | 1 到 4 小时 | quick |
| sphinx-doc__sphinx-7910 | 少于 15 分钟 | quick |
| scikit-learn__scikit-learn-14053 | 15 分钟到 1 小时 | quick |

初选 psf__requests-5414 在 Windows Docker Desktop 的 gold 验证中有 4 条网络超时回归测试失败。模型作答前就排除该环境异常样本，按同级别补选 Sphinx，保留其余四题。样本小，不代表完整榜单。

每题使用数据集指定的官方 x86_64 镜像和 base_commit。预测容器删除未来 Git 历史，保留镜像中被忽略的预装依赖，重建单一基线。git add -A 后对基线导出二进制兼容的 staged diff，包含新增、删除和提交过的文件。按官方格式写入 instance_id、model_name_or_path 和 model_patch。独立子进程在另一个容器执行官方 run_evaluation，传递单题本地数据文件、instance_ids、predictions_path、run_id、timeout、max_workers=1。Windows 启动器仅保证传入 Linux 的 patch.diff 和 eval.sh 使用 LF。评分直接读取官方 report.json、总报告和补丁拒绝标志，不实现测试评分逻辑。空补丁由官方归类为 empty，通常不会执行测试。

## 验收记录

在 Windows、Python 3.10、WSL 2 和 Linux Docker Engine 上完成以下验证。实际运行数据仅保存在本机。

| 类型 | 本次结果 |
|---|---|
| Quick 数据预检 | 5 条均可通过 5.0.2 官方 make_test_spec 解析，未运行付费五题 |
| 模拟回归 | 6 项测试通过。包含真实 Docker 内新增文件及官方评分器拒绝无关修改 |
| Pytest-7205 gold | 官方 resolved，F2P 10/10，P2P 16/16 |
| 首次 Agent 试跑 | 清理工作区误删忽略文件，环境无效，空补丁。已保留记录并排除比较，修正后增加 Pytest 启动测试 |
| 修正后独立 smoke | 单次 300000 Token 预算，官方 resolved，F2P 10/10，P2P 16/16，15 步，15 次工具调用，181747 Token，Agent 计时 101.922 秒，价格未知 |

两次 Agent 运行的环境和预算不同，不能合并计算 Pass@k，也不能把单题结果外推至 quick 或完整 Verified。

## 指标口径

| 指标 | 计算方法 |
|---|---|
| Resolved Rate | 官方解决数 / 所有选中任务数。环境异常、取消和待处理项单列，不缩小分母。 |
| Pass@1 / Pass@3 | 每题一次且完整有效时使用解决率。此版本不运行三次，Pass@3 为 null。 |
| F2P / P2P | 对有官方测试结果的任务分别汇总 success 数，再除以 success 与 failure 数之和。回归率为至少一项 P2P 失败的任务数 / 有非空 P2P 的任务数。 |
| 补丁 | 应用成功数 / 非空提交数。若应用状态不齐全则为 null。空补丁数 / 选中数。 |
| 步数与工具 | step 为 Agent 模型请求轮次，call 为实际工具调用，按返回码为零或非零占有结果调用数计算成功率和错误率。格式异常响应数 / 模型响应数为无效调用率。 |
| 时间 | 单题耗时从启动 Agent 子进程到退出，排除拉镜像和 Harness。总执行时间为各题累计时间，P50 取中位数，P95 取向上取整的最近秩。 |
| 用量 | 读取响应 usage 的输入、输出、缓存和总 Token，缓存属于输入。平均步数、调用、Token、耗时和费用均以有 Agent 执行记录的任务为分母。压缩次数取各题最后一次响应的累计值再求和。 |
| 费用 | 每百万 Token 的美元单价配置在 agent.pricing。输入、输出同时指定时按二者计费，可选 cached 单价替换缓存部分；否则取 LiteLLM 可用的正数估价。单成功任务费用、时间和 Token 使用所有已执行任务合计（含失败）除以解决数。 |
| 稳定性 | 超时、崩溃按对应终止状态数 / 实际执行任务数计算。恢复率为发生工具或格式错误后最终解决的任务数 / 出现过这些错误且有结论的任务数。假成功率为 Agent 提交但未解决数 / 有结论的提交数。 |

缺失用量、不可可靠定价、分母为零时用 null。不可观测的提供商内部重试、无限循环也为 null，不把格式错误或步数用尽当作死循环。预算按每题计。Token 在调用前估计并留余量，在响应后按实际 usage 扣减。提供商分词与本地估算可能不同，单次返回可能越过上限，缺失总用量时停止。费用上限仅在价格可用时生效，无法替代服务商账单限额。

## 隔离、测试及边界

模型不接收 gold、测试补丁、评分字段或宿主文件挂载。只记录公开文本和工具事件，不序列化完整模型响应或推理字段。疑似密钥会脱敏或阻止导出。官方日志包含测试详情，运行目录应保持私有。临时容器随任务清理，保留下载过的镜像用于复测。clean 仅列出带本工具标签的预测容器，不清理用户资源。官方镜像由数据集标签指定，标签可能更新，真实预测记录本地镜像 ID。与任何运行外部代码的工具一样，建议使用隔离的 Docker Engine。

```powershell
python -m pytest evaluation -q
$env:BINGO_DOCKER_TEST="1"
python -m pytest evaluation -q
$env:BINGO_HARNESS_TEST="1"
python -m pytest evaluation/test_adapter.py -q
python evaluation/test_evaluation.py E:/agent/AgentEval/fixtures
```

默认测试使用模拟 Agent 和评分数据，覆盖快速五题、超时、取消、异常、续跑、无效比较和用量口径。可选 Docker 用例使用真实 Bingo 循环和本地模拟模型，不计入能力报告。同时开启 BINGO_HARNESS_TEST 会将无关新增文件交给官方评分器，验证其不会被误判为解决。最后一条只生成标有模拟字样的离线演示。
