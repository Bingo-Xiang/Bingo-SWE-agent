# mini-swe-agent Windows 本地开发环境

## 当前安装状态

- 源码目录：`E:\agent\mini-swe-agent-review`
- Python 虚拟环境：`.venv`
- Python 版本：`3.10.20`
- 安装方式：`pip install -e ".[dev]"`
- 全局配置目录：`E:\agent\mini-swe-agent-review\.mini-config`
- Ruff 检查：通过
- 核心配置、模型和 Windows Bash 适配器测试：`178 passed`
- 无模型 Agent Loop 冒烟测试：通过，`exit_status=Submitted`
- Windows Git Bash 命令、管道、环境变量和超时测试：通过
- 模型连通性测试：通过，模型响应为 `deepseek-flash`
- 真实模型 Agent 冒烟测试：2 次模型调用，执行 `echo MINI_SMOKE_OK`，`exit_status=Submitted`

当前模型配置：

- 模型名：`openai/deepseek-flash`
- API Base：`https://api.deepseek.com`
- API Key：保存在被 Git 忽略的 `.mini-config\.env`
- 成本追踪：`ignore_errors`

`ignore_errors` 仅用于当前 LiteLLM 价格表中尚未登记的自定义模型。开启后仍应自行控制调用次数和费用。

当前未安装：

- WSL2
- Docker
- Linux 发行版

因此目前可以开发和运行核心 Agent Loop，但还不能安全运行 Docker Sandbox 和 SWE-bench 容器。

项目额外提供 `windows_bash` 环境，用于在未安装 WSL 时通过 Git Bash 执行命令。它是本机非隔离执行环境，只能用于可信任务。

## 启动开发终端

双击或在终端运行：

```bat
start-dev.cmd
```

它会打开 PowerShell，并自动：

1. 切换到项目目录
2. 设置 E 盘全局配置目录
3. 激活 `.venv`
4. 把虚拟环境命令加入 `PATH`

如果当前 PowerShell 已经打开，可以执行：

```powershell
. .\scripts\dev.ps1
```

注意开头的点，表示在当前 PowerShell 会话中加载环境。

如果系统执行策略禁止运行 `.ps1`，请使用 `start-dev.cmd`，它会以进程级 `Bypass` 策略启动开发终端，不修改系统 ExecutionPolicy。

## 直接运行命令

不进入开发终端时，也可以使用项目中的封装脚本：

```powershell
.\mini-extra.cmd --help
.\mini.cmd --help
.\mini-e.cmd --help
.\run-tests.cmd
```

不要直接双击 `.venv\Scripts\mini.exe`，因为它不会自动设置 E 盘的全局配置目录。

## 配置模型

首次使用需要配置模型和 API Key：

```powershell
.\mini-extra.cmd config setup
```

也可以编辑全局配置：

```powershell
.\mini-extra.cmd config edit
```

配置文件位于：

```text
E:\agent\mini-swe-agent-review\.mini-config\.env
```

该文件已被 Git 忽略。不要把 API Key 提交到仓库。

## 第一次使用

先查看 CLI：

```powershell
.\mini.cmd --help
```

然后创建一个独立工作目录，避免 Agent 直接修改本项目：

```powershell
New-Item -ItemType Directory -Force "E:\agent\agent-sandbox"
Set-Location "E:\agent\agent-sandbox"
```

执行任务：

```powershell
E:\agent\mini-swe-agent-review\mini.cmd --environment-class windows_bash -t "创建一个 hello.py，输出 Hello Agent；运行它，确认正确后结束任务。"
```

默认是 `confirm` 模式，每条命令需要人工确认。

运行中的模式命令：

- `/c`：逐条确认
- `/y`：自动执行
- `/u`：人工接管
- `Ctrl+C`：中断

当前 `windows_bash` 环境没有安全隔离，不要在未经确认的情况下让 Agent 执行不可信命令。

## 测试

运行完整测试：

```powershell
.\run-tests.cmd
```

只运行当前 Windows 可用的核心测试：

```powershell
.\run-tests.cmd tests\config tests\models --ignore=tests\models\test_anthropic_model_integration.py
```

代码检查：

```powershell
.\.venv\Scripts\ruff.exe check src tests
```

## 开发入口

优先阅读：

1. `src/minisweagent/agents/default.py`
2. `src/minisweagent/agents/interactive.py`
3. `src/minisweagent/environments/docker.py`
4. `src/minisweagent/models/litellm_model.py`
5. `src/minisweagent/run/mini.py`
6. `src/minisweagent/config/mini.yaml`
7. `tests/agents/test_default.py`

修改源码后不需要重新安装，因为当前使用 editable 模式。

## 后续启用 Docker Sandbox

需要完成：

1. 安装 WSL2 和 Ubuntu
2. 安装 Docker Desktop
3. 启用 Docker Desktop 的 WSL2 后端
4. 验证：

```bash
docker version
docker run --rm hello-world
```

完成后再使用 SWE-bench 容器和 Docker Sandbox。
