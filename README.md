# OpenFusion

[English guide](docs/english.md) · [Harbor 自定义 Agent](https://docs.harborframework.com/agents/custom-agents) · [Terminal-Bench 评测说明](https://www.tbench.ai/run)

OpenFusion 是一个可配置的终端 Agent。它通过 OpenAI 兼容的 Chat Completions API 调用模型，通过 Harbor 在任务沙箱里执行命令。执行、独立审查、失败接管可以使用同一个模型，也可以分别接入三家供应商。

这个版本用规则选择审查和接管时机。尚未在完整 Terminal-Bench 4.1 上实测，没有官方成绩。

## 在已经配置好环境的 Windows 项目里试用

在项目根目录打开 PowerShell。以下命令只使用本地模拟数据，能看到主模型写入、审查发现错误、专家修正和复核的过程。

```powershell
.\.venv\Scripts\openfusion.exe demo
```

首次从源码安装请先看下面的安装说明。运行 `openfusion init` 可生成配置，已有文件不会被覆盖。

## 填写自己的 API

先只改根目录的两个文件。请勿直接修改包内的公共模板。

**1. 在 `config.toml` 修改主模型。** 将示例网址和模型 ID 换成供应商给出的值，保留其他配置。

```toml
[models.main]
base_url = "https://api.example.com/v1"
model = "your-model-id"
key_env = "OPENFUSION_MAIN_KEY"
```

**2. 在同一目录的 `.env` 填入密钥。** 每行一项。进程环境变量优先。不要使用行尾注释。

```dotenv
OPENFUSION_MAIN_KEY=replace-me
```

**3. 检查配置。** 普通检查不连接网络。带 `--live` 的检查会产生真实请求，验证工具调用和审查 JSON，但不执行任何命令。

```powershell
.\.venv\Scripts\openfusion.exe check
.\.venv\Scripts\openfusion.exe check --live
```

**4. 可选的真实模型小测试。** `smoke` 只提供两个内存操作，写入整数和检查答案。无需 Docker，使用你的真实 API，最多 10 轮模型响应、300 秒。除 single 模式外会触发审查。HTTP 重试可能产生额外请求。

```powershell
.\.venv\Scripts\openfusion.exe smoke
```

使用 `$env:OPENFUSION_CONFIG = (Resolve-Path .\config.toml).Path` 可指定配置文件，密钥文件总是取它旁边的 `.env`。不同实验可使用不同配置目录。

## 配置多模型

在已生成的配置中取消 `[models.critic]` 和 `[models.expert]` 各自整段的注释，替换为真实地址、模型 ID 和密钥变量名。不同角色可以复用同一个密钥变量。在 `[agent]` **原有字段**里设置：

```toml
[agent]
mode = "auto"
executor = "main"
reviewer = "critic"
expert = "expert"
review_after = 3
escalate_after = 3
max_reviews = 2
```

| 模式 | 行为 |
| --- | --- |
| single | 单一执行模型，每次提交前必须成功调用 verify，不使用审查或接管 |
| auto | 发生过命令失败或达到命令数量阈值时审查。审查要求修订或连续失败时可交给专家 |
| review | 每次候选结果都审查。主模型按反馈修改，连续命令失败时可交给专家 |
| cascade | 每次候选结果都审查。要求修订或连续失败时交给配置的专家，需要填写 expert |

仅配置主模型时，默认 auto 使用独立上下文调用同一模型审查。审查者只能看任务、近期命令证据和候选总结，不提供终端工具。专家接手后沿用任务文件和近期证据，重新开始对话。同一时刻只有一个模型能操作沙箱。

执行模型通过 `terminal` 检查和修改文件，再用 `verify` 运行自己的测试。每次终端操作会重置验证状态。只有最后一次验证返回零退出码才允许提议完成。测试由模型编写，退出成功不能保证任务正确。是否通过由外部评测器独立决定。达到审查次数上限仍被要求修改时，运行会停止。

### 接口要求和费用

- 支持非流式 `POST /chat/completions` 和 Bearer 认证。可填基础 URL 或完整的该接口 URL。远端使用 HTTPS，本机 HTTP 仅支持 localhost、127.0.0.1 和 ::1。默认不读取系统代理，不跟随重定向。
- 执行与接管模型要支持原生 function calling。审查模型要能按指令返回 JSON。只提供原生 Anthropic Messages、Responses API 或仅支持流式的服务需另配兼容网关。
- 模型段的 `extra` 可传递 `reasoning_effort`、温度或模型供应商参数。先确认供应商支持。OpenFusion 仅按配置请求模型，不验证远程权重。要做开源模型实验，请固定版本并关闭供应商侧跨模型回退。
- 每个模型可填写 `prices = [0.15, 0.003, 0.60]`。三个数依次是每百万未缓存输入、缓存输入、输出 token 的美元价，仅作格式示例。未设置时尝试读取响应中的 `usage.cost`。没有数据时费用记为未知。
- `max_cost_usd` 是每次任务的软上限，需要每个模型填写价格。它在模型响应后按 usage 计算，最后一次请求可能超出上限。无用量时停止。超时重试和供应商未报告的用量可能产生额外费用。请在供应商侧设置硬限额。
- `max_calls` 限制单次任务的模型响应次数，包括审查。`max_seconds` 限制总运行时长，Harbor 任务自带时限也会生效。上下文按字符数近似截取，保留原任务和最近的完整调用组。遇到上下文超限可降低 `history_chars` 和 `max_output_chars`。

## 使用 Harbor

真实运行需要一个已就绪的沙箱后端。先在 Docker Linux 容器里试跑随附的独立示例，确保已启动 Docker、可以拉取镜像且已配置 API。下面的命令会调用真实模型。

```powershell
$env:OPENFUSION_CONFIG = (Resolve-Path .\config.toml).Path
.\.venv\Scripts\harbor.exe run -p examples/greeting -a openfusion.harbor_agent:OpenFusionAgent -n 1 -k 1
```

单次示例要求创建含指定换行符的文件，独立评分脚本会检查完整字节。自定义 Agent 读取自己的配置，无需再传 Harbor 的 `-m`、`--base-url` 或模型密钥。不要把密钥作为命令行参数。

完整评测包含 GPU 和多容器任务。先按[官方文档](https://www.tbench.ai/run)设置受支持的后端并确认版本。下面是使用已认证 Modal 的评测命令，**会启动整套任务并消耗推理及云资源费用**。在确认预算、并发和目标版本前不要运行。

```powershell
.\.venv\Scripts\harbor.exe run -d terminal-bench/terminal-bench@4.1.0 -e modal -a openfusion.harbor_agent:OpenFusionAgent -n 2 -k 5
```

命令只运行评测，不上传或提交结果。对照实验可用独立开发任务集先比较 single 和 auto，固定执行模型、预算和环境。最终评测应遵循[官方提交说明](https://github.com/harbor-framework/terminal-bench/blob/main/leaderboard/SUBMIT.md)，社区直接提交当前关闭。

## 安装与开发

推荐使用 Python 3.12。仅做离线演示和接口测试可用 Python 3.11 并安装 `pip install -e .`。Harbor 0.32.0 要求 Python 3.12 或更高版本。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[bench,dev]"
.\.venv\Scripts\openfusion.exe init
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

源码入口见 [engine.py](openfusion/engine.py)、[client.py](openfusion/client.py) 和 [harbor_agent.py](openfusion/harbor_agent.py)。测试使用模拟响应、回环 HTTP 服务和内存沙箱，无需真实密钥。未装 Harbor 时跳过该集成测试。

## 日志和发布

离线演示和 smoke 会在 `runs/` 产生 ATIF v1.8 轨迹。Harbor 会将轨迹放入自己的 trial 目录。记录包含模型别名、工具参数、截断后的输出、审查反馈和可获得的 token 及费用数据，不保存供应商的内部推理字段。

`.env`、根目录 `config.toml`、`.runtime/`、`.venv/`、`runs/` 和 `jobs/` 已加入 Git 忽略列表。请只接入可信端点，模型将看到任务内容和命令输出。不要在任务沙箱中挂载主机密钥、Docker 套接字或敏感目录。日志仍可能含有任务数据，发布前需单独审查。
