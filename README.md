# Bingo SWE Agent

Bingo SWE Agent 是基于 mini-SWE-agent v2.4.6 二次开发的代码修复工具。它可以在修复时搜索和读取技术文档，在本地浏览器复现界面问题，并通过配对实验测量历史消息压缩的影响。

**当前功能版本为 v0.3.0，代码位于 `bingo-web-context` 分支。** [查看源码](https://github.com/Bingo-Xiang/Bingo-SWE-agent/tree/bingo-web-context) · [使用说明和评测清单示例](https://github.com/Bingo-Xiang/Bingo-SWE-agent/blob/bingo-web-context/BINGO.md)

## 功能

| 功能 | 用途 |
| --- | --- |
| Web 搜索和正文读取 | `web_search` 查找公开技术文档，`web_read` 从允许的 HTTPS 站点提取正文。配对评测也支持离线文档快照。 |
| 浏览器操作 | 通过 Playwright 打开配置的本地开发站点、查看页面结构、填写表单、点击控件和读取控制台。每次运行使用新的浏览器会话。 |
| 历史消息压缩 | 输入达到配置阈值后，从较早的消息提取摘要，保留任务和最近几轮完整交互。轨迹保存原始消息。 |
| 压缩开关对照 | 每道题从同一个 Git 提交创建两个干净工作区，使用相同模型、工具和文档快照，只切换压缩开关。 |

## 快速开始

需要 Python 3.10 或更高版本，Windows 上使用 Git Bash。

```bash
git clone --branch bingo-web-context https://github.com/Bingo-Xiang/Bingo-SWE-agent.git
cd Bingo-SWE-agent
python -m pip install -e .
bingo-swe-agent --help
```

在本地环境中配置模型提供商的凭据，切换到待修复的仓库后运行。实时搜索需要另外配置 `BRAVE_SEARCH_API_KEY`。 [配置说明](https://github.com/Bingo-Xiang/Bingo-SWE-agent/blob/bingo-web-context/BINGO.md)

```bash
bingo-swe-agent run -m openai/gpt-4o-mini -t "修复这个仓库里的表单校验问题"
```

需要验证页面交互时，先在 Bingo 仓库安装浏览器组件。

```bash
python -m pip install -e ".[browser]"
python -m playwright install --only-shell chromium
```

在目标应用仓库启动绑定到 `127.0.0.1:8000` 的开发服务，再运行修复任务。

```bash
bingo-swe-agent run -m openai/gpt-4o-mini -c bingo.browser.origin=http://127.0.0.1:8000 -t "复现并修复表单提交问题"
```

## 压缩对照实验

`compare` 按清单运行压缩开启和关闭两组，并用同一条判分命令检查修复结果。报告记录逐任务通过情况、步骤数、工具调用数、Token、成本、耗时和压缩次数。 [任务清单和文档快照格式](https://github.com/Bingo-Xiang/Bingo-SWE-agent/blob/bingo-web-context/BINGO.md#context-compression-and-paired-evaluation)

```bash
bingo-swe-agent compare tasks.json -m openai/gpt-4o-mini -c bingo.web.snapshot=docs.json -o .bingo/experiment-01
```

一次使用本地模拟模型的连通性测试中，两组都用 4 步通过同一道修复题。开启组触发 1 次压缩，模拟输入 Token 从 4,205 降为 3,146。正式的 20～30 道真实模型评测尚未运行。

模型凭据放在本地环境或本地配置中。默认运行轨迹和实验输出保存在 Git 忽略的 `.bingo/` 目录。

## 上游与许可

Bingo 保留 mini-SWE-agent 的 Agent 循环、Bash 工具和 `mini` 命令。Web 工具、浏览器操作、上下文压缩和配对评测由 Bingo 扩展。 [上游项目](https://github.com/SWE-agent/mini-swe-agent) · [MIT License](LICENSE.md)
