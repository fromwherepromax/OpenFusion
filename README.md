# OpenFusion

[English guide](docs/english.md) · [Harbor 自定义 Agent](https://docs.harborframework.com/agents/custom-agents) · [Terminal-Bench 评测说明](https://www.tbench.ai/run)

OpenFusion 是一个可配置的终端 Agent。它通过 OpenAI 兼容的 Chat Completions API 调用模型，通过 Harbor 在任务沙箱里执行命令。执行、独立审查、失败接管可以使用同一个模型，也可以分别接入三家供应商。

这个版本用规则选择审查和接管时机。设计参考了 [GitHub 对 Copilot Fusion 的公开说明](https://blog.github.com/ai-and-ml/copilot-fusion-1-among-coding-agents-at-one-third-the-cost/)，阈值和路由代码由本项目独立实现。尚无官方榜单成绩。

## 在已经配置好环境的 Windows 项目里试用

在项目根目录打开 PowerShell。以下命令只使用本地模拟数据，演示级联流程中的草拟、只读评分、专家修正和重新验证。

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

**4. 可选的真实模型小测试。** `smoke` 只提供两个内存操作，写入整数和检查答案。无需 Docker，使用你的真实 API，最多 10 次模型响应、300 秒。是否审查取决于当前配置和计划。HTTP 重试可能产生额外请求。

```powershell
.\.venv\Scripts\openfusion.exe smoke
```

使用 `$env:OPENFUSION_CONFIG = (Resolve-Path .\config.toml).Path` 可指定配置文件，密钥文件总是取它旁边的 `.env`。不同实验可使用不同配置目录。

## 配置多模型

在 `config.toml` 启用 `[models.critic]`、`[models.expert]`，修改对应地址、模型 ID 和密钥变量名。不同角色可以复用同一个密钥变量。建议为每个模型设置 `family`，同一系列的不同版本使用同一标识。省略时按模型 ID 去重。然后修改原有的 `[agent]` 字段。

```toml
[agent]
mode = "fusion"
effort = "max"
executor = "main"
reviewer = "critic"
expert = "expert"
probe_models = true
```

### 每个用户请求选择一个方案

Harbor 的一次任务算一轮，终端命令和工具回复都属于该轮。开始执行前，路由器根据当前请求与最近三条用户消息评估推理、编程、调试和工具需求，按[版本化决策表](openfusion/templates/policy-v1.toml)选择方案。档位可选 `standard`、`high`、`max`。Standard 仅使用 Single。High 和 Max 可以使用三种流程，Max 对复杂任务优先考虑高能力模型。公共模板默认 High。

| 流程 | 执行方式 |
| --- | --- |
| Single | 一个模型操作沙箱、自测并提交。 |
| Cascade | 高效模型起草，只读裁判评 1 到 5 分。3 分及以上直接接受，低于 3 分交给更强模型修复、重新验证并提交。 |
| Critique | 一个模型起草，2 到 3 个不同系列的模型并行只读审查。起草模型收到汇总意见后给出最终答复。需要修订时必须重新验证。 |

同一时刻只有一个模型操作沙箱。审查者只看到任务、近期执行证据和草案。每轮最多一次审查，连续命令失败会提醒当前模型检查原因。对同一工作区连续调用同一个 `Session.run` 时，会考虑近期请求、缓存命中和任务变化，优先复用原执行模型及工作流。每个独立 Harbor 试次创建新会话。

可用下面的离线预览查看决策，预览不会调用模型或检查实时可用性。

```powershell
.\.venv\Scripts\openfusion.exe plan --effort standard "修复拼写"
.\.venv\Scripts\openfusion.exe plan --effort high "修复文件中的代码并测试"
.\.venv\Scripts\openfusion.exe plan --effort max --previous "修复拼写" "跨文件重构代码，修复故障并运行测试"
```

### 配置选择偏好与可用性

- `executor` 和 `expert` 是可执行工具的候选模型，`expert` 同时是级联修复候选。二者与 `reviewer` 都能审查其他系列的模型。需要第三路审查时，定义第四个模型并在 `[agent]` 指定 `extra_critics = ["fourth"]`。未选入角色池的模型不会收到任务。
- 每个模型可设 `capabilities = [3, 4, 3, 4]`，依次是推理、编程、调试和工具能力，范围 1 到 5。默认专家为四项 5，其他模型用示例值。相对权重 `cost_weight` 默认为专家 4、其他模型 1。这些是可调的本地假设，没有对供应商进行实测排名。
- 工作流档位与接口推理参数分开配置。支持 `reasoning_effort` 的模型可在模型段设置 `effort_map = { low = "low", medium = "medium", high = "high" }`。映射命中时覆盖 `extra.reasoning_effort`，未命中时沿用原配置。服务端是否真正执行对应强度取决于供应商。
- 启用 `probe_models` 时，每轮按端点和密钥合并查询 `GET /models`。不支持该接口的 404、405、501 状态回退到会话内的近期调用记录。供应商的模型列表可能不完整，可关闭探测。计划中的模型不可用时，选择健康的单模型并记录原因。执行期间出现可恢复的模型故障时，保留工作区和近期证据。部分审查失败时保留有效意见，全部审查失效时标记单模型回退。
- 在 ATIF 轨迹的 `extra.decisions` 查看命中的规则、主模型、角色推理档位、审查结果及回退原因。每步的 `extra` 记录实际角色和阶段。敏感终端内容可能出现在轨迹中。
- 每次终端操作后都要重新通过 `verify` 才能提交。模型自测无法替代独立评分。预算将尽时控制器会提示优先提交文件和验证。这是 OpenFusion 的本地执行约束。

路由依据 [GitHub 官方文档](https://docs.github.com/en/copilot/concepts/models/copilot-fusion) 和 [GitHub 技术说明](https://blog.github.com/ai-and-ml/copilot-fusion-1-among-coding-agents-at-one-third-the-cost/)。官方完整决策表、模型能力数据、训练后的排序器和生产健康数据未见公开。本项目用本地信号、配置权重和接口可用性近似实现，无法保证逐请求选择与官方一致。

### 兼容旧配置

`fusion_v2` 保留 0.2.1 按命令数和任务长度触发审查的规则。`auto`、`single`、`review`、`cascade` 仍可用于历史对照。旧的独立 `mode = "cascade"` 使用通过或修订意见。要使用评分级联，请选择 `mode = "fusion"` 配合 High 或 Max。旧配置中的 `review_after`、`critique_after` 不参与新版选路。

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
