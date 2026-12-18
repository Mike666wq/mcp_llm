# mcp_llm

## Windows 四模型调度

将 [local-llm-lab](https://github.com/Mike666wq/local-llm-lab) 和模型数据目录放在本仓库旁，先按各模型的说明完成安装。ASR 脚本需支持 `ASR_PORT`。从独立部署迁移时，在没有推理任务时分别运行 ASR 目录的 `service.ps1 stop` 和向量目录的 `start.ps1 stop`，再启动本仓库的 `start.cmd`。更新已运行的管理器需在空闲时重启。打开 `console.cmd` 可查看四模型状态、内存、活动数、排队和回收倒计时。

| MCP 参数 `model` | 常驻入口 | 按需启动的后端 | 默认空闲回收 |
| --- | --- | --- | --- |
| `golden`（默认） | 原 MCP / Magpie 链路 | SlenderEngine 8090 | 900 秒 |
| `asr` | `POST :18081/v1/audio/transcriptions` | `127.0.0.1:19081` | 180 秒 |
| `embedding` | `POST :18082/v1/embeddings` | `127.0.0.1:19082` | 3600 秒 |
| `rerank` | `POST :18083/v1/rerank` | `127.0.0.1:19083` | 1800 秒 |

默认管理端口 8765 且检测到 `../local-llm-lab/models/qwen3-asr-1.7b/server.py` 时，ASR 与 Embedding 入口监听 `0.0.0.0:18081/18082`（无可信网络限制时不做来源限制、无鉴权）；Reranker 入口监听 `0.0.0.0:18083`，但只允许回环和 `.runtime/rerank-clients` 中的来源 IP，并要求请求携带与 `.runtime/rerank-key` 一致的独立 Bearer 密钥（`Authorization: Bearer <key>`）。密钥文件与来源列表不提交 Git、不回显。任意可达客户端都能触发 ASR/Embedding 模型切换；管理接口仍只监听本机并校验凭据。使用 `start.cmd --golden-only` 或非默认管理端口可关闭辅助入口。

- `models_status()` 查询全部模型。`model_status`、`model_start`、`model_stop`、`model_restart`、`model_configure` 接受 `model` 参数。原来的无参调用继续控制 Golden。`model_configure(model="asr", idle_seconds=180)` 设置独立回收时间。允许 30 至 86400 秒，0 仅禁用定时回收，互斥切换仍生效。辅助设置保存于 `.runtime/auxiliary.json`。
- 三个辅助端口都支持 `GET /health` 和 `GET /v1/models`。`status=ok` 表示入口可用，`loaded` 表示权重是否就绪。查询不会唤醒模型。推理请求自动等待加载，长录音需留足客户端超时。Reranker 端口同样受来源 IP 与密钥保护。
- ASR、向量与 Reranker 可以同时驻留。Golden 和它们互斥。切换时等待已接收的请求结束、核实旧模型释放，再加载新组。等待准入和辅助启动合计最多 600 秒，繁忙或失败时请稍后重试。后台每 5 秒检查空闲状态。长录音期间若 Golden 排队，后来的新请求也会等待。
- 通过管理器、控制台或原有 `win_bridge.py` 发起 Golden 请求。直接运行独立脚本或调用底层引擎启动接口会绕开调度。不要同时运行独立版和托管版。管理器重启可接管匹配的后端。若需回退，先在控制台卸载辅助模型，退出管理器，使用 `--golden-only` 后按原方式启动独立服务。

调度规则、状态字段、实测数据和回退步骤详见 **[按需调度](docs/scheduling.md)**。

![辅助模型组内部可并行，Golden 与辅助组之间必须排空后切换：停止准入、等待排空、卸载对方、加载目标](docs/diagrams/switching.svg)

## Golden 接入

**发起请求时加载 Golden Qwen4，空闲 15 分钟后自动释放内存和显存。** 普通客户端通过 Magpie 调用 OpenAI Chat API，Agent 还可以通过 MCP 查询状态、预热模型或委派任务。局域网设备沿用各自的网关凭据，只有网关主机需要 SSH 密钥。

[三模型调度](docs/scheduling.md) · [快速接入](#快速接入) · [请求流程](#请求流程) · [空闲回收](#空闲回收) · [本机安装](#本机安装) · [网关部署与回滚](deploy/README.md) · [MIT 许可证](LICENSE)

![Magpie、Open WebUI 和其他局域网设备通过受限 SSH 或 HTTP 进入同一台 Windows。mcp_llm 管理器按端口区分 ASR、向量和 Golden，三个模型按需加载；ASR 与向量可以同时驻留，Golden 与它们互斥](docs/diagrams/architecture.svg)

当前版本适配 **Golden Qwen4-35B-A3B + SlenderEngine**。示例部署中，Linux Mint 主机 `mint` 运行 [Magpie](https://github.com/yetone/magpie) 和转发服务，Windows 主机负责推理。只有一台 Windows 电脑时，也可以单独使用本机 MCP。

> **启动范围**　项目可以启动推理进程、装载和卸载模型。Windows 电脑需要处于开机、唤醒状态。远程调用还需要网络和 OpenSSH 服务可用。

## 快速接入

| 你的使用场景 | 从这里开始 |
| --- | --- |
| 已有 Magpie，希望在聊天或自动化任务中调用 Golden | 选择 `group/locl-qwen4`，无需安装 MCP 客户端 |
| 希望 Agent 自己查看资源、预热或委派任务 | [连接 MCP Hub](#连接-mcp-hub) |
| 只在 Windows 模型机上使用 | [安装本机管理器](#本机安装)，不需要 Magpie 和 SSH |
| 第一次搭建共享服务 | 先验证本机问答，再按 [网关部署指南](deploy/README.md) 配置 mint |

### 发送第一条请求

下面的示例假设网关已经接好 Golden。`192.168.31.60` 是示例网关地址，请按实际环境替换。`group/locl-qwen4` 是这套部署中已存在的组名，拼写与配置保持一致。

在 Bash 中使用客户端已有的 `MAGPIE_API_KEY` 环境变量。不要把凭据写进仓库。

```bash
export MAGPIE_BASE_URL="http://192.168.31.60:3425/v1"
curl --fail-with-body --no-buffer --max-time 300 \
  "$MAGPIE_BASE_URL/chat/completions" \
  -H "Authorization: Bearer $MAGPIE_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "group/locl-qwen4",
    "messages": [{"role": "user", "content": "只返回数字，38 加 59 等于几？"}],
    "chat_template_kwargs": {"enable_thinking": false},
    "temperature": 0,
    "max_tokens": 128,
    "stream": true
  }'
```

预期在流式响应的 `delta.content` 中读到 `97`，最后收到 `data: [DONE]`。想一次拿到完整 JSON，可将 `stream` 改为 `false`，读取 `choices[0].message.content`。首次加载可能需要几十秒，建议客户端至少为首个响应预留 120 秒。

### 连接 MCP Hub

在 Agent 中添加 **Streamable HTTP** 类型的 MCP 服务，地址填 `http://192.168.31.60:3425/mcp/magpie/hub`，使用该设备的 Magpie Bearer 凭据。Hub 地址不带 `/v1`。已经连接 Hub 的客户端刷新工具列表即可。

| 工具 | 什么时候用 | 产生的操作 |
| --- | --- | --- |
| `golden__models_status` | 想知道三个模型各自是否加载、占多少内存 | 一次返回 golden、asr、embedding 的状态，不加载模型 |
| `golden__model_status` | 只关心某一个模型 | `model` 取 `golden`（默认）、`asr`、`embedding`，不加载模型 |
| `golden__model_start` | 已知马上要跑一批任务 | 预热指定模型，已加载时刷新计时；可能先卸载互斥组 |
| `golden__model_chat` | 主 Agent 希望把一项文本任务交给 Golden | 使用专用调用身份，经 Magpie 本地组推理并返回回答和用量 |
| `golden__model_stop` | 想手动释放某个模型的资源 | 空闲时卸载；忙时拒绝 |
| `golden__model_restart` | 模型状态异常需要重载 | 卸载后重新加载并等待就绪 |
| `golden__model_configure` | 调整空闲回收时间或 Golden 采样默认值 | 辅助模型只接受 `idle_seconds`；`reset=true` 恢复默认 |

远端工具和本机工具参数一致，例如 `golden__model_configure` 传入 `{"model": "asr", "idle_seconds": 180}`。参数会经过网关和 Windows 桥接两层校验，非法模型名或超范围数值直接返回错误。

例如，主 Agent 可以调用 `golden__model_chat`，把采样参数直接放在顶层。

```json
{
  "prompt": "从日志中提取失败服务和原因。14:05 worker 连接数据库超时。",
  "system": "只返回包含 service 和 reason 的 JSON 对象。",
  "temperature": 0.1,
  "max_tokens": 512,
  "thinking": false
}
```

主 Agent 读取 `answer`，并检查 `truncated` 和 `finish_reason`。如果链路需要继续执行工具，主 Agent 负责校验参数、执行动作和回填结果。`model_chat` 本身只返回文本。

> **授权与用量**　普通 API 记在发起设备名下。Hub 委派推理记在受限身份 `golden-submodel` 名下。向设备开放 `golden__model_chat` 也会授予它使用这条推理通道的能力。管理员需要同时检查模型权限和 MCP 工具权限。

## 请求流程

![请求按端口进入对应模型。只读查询直接返回不加载模型；已加载则转发；未加载先排空互斥组、卸载对方、加载目标模型，就绪后才提交推理](docs/diagrams/request.svg)

1. **选择上游。** Magpie 将 `group/locl-qwen4` 路由到唯一成员 `asus-qwen4/Qwen4-35B-A3B`。示例部署没有配置云端回退。
2. **等待就绪。** [mint 代理](mint_gateway.py) 通过受限 SSH 把请求交给 [Windows 入口](win_bridge.py)。管理器根据状态启动进程、激活预设或复用模型。并发请求共享同一把启动锁。
3. **返回结果。** 管理器确认 `ready`、`loaded=true`、模型与预设匹配后，入口才向本机引擎提交推理。流式数据逐块返回。SSH 失败、模型不匹配或等待超时都会向调用方返回错误。

**Hub 的工具和本机一致吗？** 经 mint 网关转发后，Hub 上同样提供全部七个工具：`models_status`、`model_status`、`model_start`、`model_stop`、`model_restart`、`model_configure` 和 `model_chat`。`model_status`、`model_start`、`model_stop`、`model_restart`、`model_configure` 的 `model` 可以取 `golden`、`asr` 或 `embedding`，默认 `golden`。桥接层只接受固定字段，并校验模型名、空闲秒数和采样参数范围；不在白名单内的操作或参数直接返回 400。是否有权调用这些工具有 Magpie 端的密钥权限决定。

## 空闲回收

![三个模型各自独立计时：Golden 默认 900 秒、ASR 180 秒、向量 3600 秒。每次请求顺延所属模型，到期复核无活动才卸载](docs/diagrams/idle.svg)

- **何时接管**　首次成功启动、预热或按需调用后，管理器开始计时。只查询状态不会接管手动加载的模型。
- **何时延期**　本机 MCP 有排队任务、引擎正在推理或累计请求数发生变化时，管理器会保留模型。监控失败时推迟卸载。管理器看不到上游网关中尚未到达引擎的排队请求，空闲复核与卸载之间仍有短暂竞态。
- **释放什么**　卸载后模型状态为 `unloaded`，轻量管理器和引擎 HTTP 服务仍可响应。关闭 Agent 不影响独立管理器的计时；关闭管理器本身则会停止自动回收。
- **如何调整**　调用 `model_configure`，传入 `{"idle_seconds":300}` 可以改为 5 分钟。可用范围为 30～86400 秒，`0` 关闭自动回收。本机 MCP、控制台和经 mint 网关的 Hub 都提供此能力，远端参数在同一份校验规则内。

### 实测样本

以下数据来自 2026-12-12 的一次局域网部署，包含网络、启动和排队耗时。不同设备、提示词和内存压力会影响结果。

| 测试 | 观察结果 |
| --- | --- |
| 引擎离线时直接发送流式请求 | 38.00 秒收到首个正文块，38.16 秒结束 |
| 模型已加载时发送短问答 | 1.57 秒完成 |
| 自动卸载后同时发送两个请求 | 非流式 35.00 秒、流式 36.44 秒，均返回正确答案 |
| 空闲窗口临时改为 30 秒 | 36.3 秒时观察到卸载，系统可用内存从 3,645 增至 23,074 MiB |

两个请求同时到达的样本各自包含一次冷加载，耗时差异不足以单独证明排队顺序。示例 provider 的 `maxConcurrency=1` 会限制同时上游的请求数。完整测试条件、工具调用验证与故障记录见 [实机验收](deploy/README.md#2026-12-12-实机验收)。

## 本机安装

### 前置条件

- Windows、Python 3.11+、可用的 CUDA 环境和已构建的 SlenderEngine。
- 已在模型机上准备好 `Golden-Qwen4-35B-A3B-8GB-Q4.gguf` 和 `golden_qwen4_8gb` 预设。项目不附带模型权重，也不自动下载安装引擎。模型部署和调优背景见 [local-llm-lab](https://github.com/Mike666wq/local-llm-lab)。
- 默认目录如下。如果已有仓库，直接在项目目录运行安装与验证命令。

```text
D:\LLM\
├── Golden-Qwen4-8GB\
│   ├── Golden-Qwen4-35B-A3B-8GB-Q4.gguf
│   └── SlenderEngine\
│       ├── server\
│       └── build\
└── mcp_llm\
```

### 安装与首次验证

在 Windows PowerShell 中执行以下命令。`check.py` 会启动或连接轻量管理器，`--chat` 才会真正调用模型。

```powershell
Set-Location D:\LLM
git clone https://github.com/Mike666wq/mcp_llm.git
Set-Location .\mcp_llm
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe check.py
.\.venv\Scripts\python.exe check.py --chat
```

看到七个工具（含 `models_status`；`--golden-only` 或未检测到 local-llm-lab 时仍为六个），随后问答返回 `85` 且 `truncated=false`，即完成本机验证。把 [本机配置](examples/local.json) 中的 `golden` 项合并到客户端的 `mcpServers`。若安装路径不同，请同步修改配置中的绝对路径。

[stdio 入口](ssh_stdio.py) 会通过 Windows 本地 CIM 启动独立管理器，无需开通远程 WMI。若当前账号无法创建进程，可运行 `start.cmd` 并保留窗口。启动日志位于 `.runtime/manager.log`。

双击 **`console.cmd`** 打开本机模型控制台，不经过任何 Agent。控制台分为 Golden Qwen4 和两个辅助模型三块；关闭窗口不影响后台调度。

![本机模型控制台：Golden Qwen4 区域在上，ASR 与 Embedding 并排在下，三块各自显示状态、启停和空闲回收设置，底部实时跟随引擎日志](docs/diagrams/console.svg)

| 区域 | 用途 |
| --- | --- |
| Golden Qwen4 · 大模型 | 状态、模型、驻留内存、显存占用、可用内存、活动与排队请求、空闲倒计时 |
| Golden 按钮 | 启动/预热、卸载释放、重新加载、刷新。卸载和重载会先确认，忙时按钮自动禁用 |
| Golden 空闲回收 | 分钟数（0 = 关闭），应用后写入共享设置，立即对 MCP 和网关请求生效 |
| 辅助模型 | ASR 与 Embedding 并排卡片：状态、空闲回收秒数、驻留内存、活动/排队/倒计时、启动/卸载/应用 |
| 日志区 | 实时跟随引擎输出，可关闭跟随或自动滚动。`打开日志目录` 定位日志文件 |

控制台调用与本机 Agent 完全相同的管理器接口，不绕过状态校验，也不提供 shell。

引擎输出会由独立的 [日志转发程序](engine_log.py) 写入 `.runtime/slender-8090.log`。即使管理器重启，日志也继续收集；每次写入前检查大小，超过 20 MiB 就轮转到 `slender-8090.1.log`，因此最多保留约 40 MiB。冷启动失败时先看这个文件。

```powershell
Get-Content .\.runtime\slender-8090.log -Tail 50 -Wait
```

### 本机管理工具

| 工具 | 操作 |
| --- | --- |
| `models_status` | 一次查询 golden、asr、embedding 三个模型的状态，不加载模型 |
| `model_status` | 查询单个模型的状态、活动请求、排队数、可用内存、显存指标及空闲倒计时，默认 `golden` |
| `model_start` | 启动或复用指定模型，等到就绪；可能先卸载互斥组 |
| `model_chat` | 自动唤醒并委派文本任务，支持 `system`、`history` 和单次 `options` |
| `model_configure` | 空参数查询，传参后持久化。`reset=true` 先恢复默认值，再应用传入项；辅助模型只接受 `idle_seconds` |
| `model_stop` | 空闲时卸载指定模型，保留轻量服务 |
| `model_restart` | 卸载并重新加载指定模型，等待就绪 |

本机 `model_chat` 将生成参数放在 `options` 中。可选 `history` 是按时间排列的 `user` 和 `assistant` 文本消息，需由主 Agent 提供。单次参数不会覆盖共享默认值。

```json
{
  "prompt": "用一句话概括上面的讨论。",
  "history": [
    {"role": "user", "content": "模型空闲多久释放？"},
    {"role": "assistant", "content": "当前设置为 15 分钟。"}
  ],
  "options": {"temperature": 0.1, "max_tokens": 256, "thinking": false}
}
```

<details>
<summary>本机采样默认值与引擎环境变量</summary>

本机 `model_configure` 支持 `options` 和 `idle_seconds`。采样默认值只用于本机 `model_chat`，普通 API 和 Hub 调用分别使用各自提交的参数。空闲策略作用于同一台模型机上的受管模型。

| 参数 | 默认值 | 可用范围 |
| --- | --- | --- |
| `temperature` | `0.3` | 0～2 |
| `top_p` | `0.95` | 大于 0 且不超过 1 |
| `top_k` | `40` | 0～512 |
| `max_tokens` | `2048` | 1～16384 |
| `thinking` | `false` | `true` 或 `false` |

以下变量在管理器启动时读取。需要自定义环境时，在同一个 PowerShell 窗口中设置后运行 `start.cmd`。已运行的管理器需要重新启动才能读取新值。

| 变量 | 默认值或用途 |
| --- | --- |
| `GOLDEN_ENGINE_DIR` | 仓库上一级的 `Golden-Qwen4-8GB\SlenderEngine` |
| `GOLDEN_PYTHON` | `D:\python\python.exe`，指向原引擎的解释器，独立于 MCP 的 `.venv` |
| `GOLDEN_PRESETS_FILE` | `%LOCALAPPDATA%\golden-qwen4-8gb\presets\golden_qwen4_8gb_port8090.json`，默认文件名随端口变化 |
| `GOLDEN_CUDA_BIN` | `C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13.5\bin` |
| `GOLDEN_PORT` / `GOLDEN_BIND` | `8090` / `127.0.0.1`。mint 转发入口固定使用本机 8090 和管理器 8765 |
| `GOLDEN_START_TIMEOUT` | `300` 秒。本机 `model_chat` 的推理读取超时为 600 秒 |

</details>

<details>
<summary>没有 Magpie 时，通过独立 SSH 账号直连</summary>

仅在需要直连本机 MCP 工具时使用。此模式需要独立授权的 Windows SSH 账号。mint 的受限密钥只能运行固定转发协议 `golden-bridge-v1`，不能执行 `mcp.cmd`；该协议现已支持全部七个模型工具的受限转发。

在 Agent 所在设备的 `~/.ssh/config` 中设置别名，并按实际机器替换以下地址和用户名。

```sshconfig
Host golden-pc
    HostName 192.168.31.200
    User YOUR_WINDOWS_USER
    Port 22
```

核对主机指纹并配置授权后，将 [SSH 示例](examples/ssh.json) 合并到客户端。`ssh -T` 在 Windows 上执行 `D:\LLM\mcp_llm\mcp.cmd`，通过标准输入输出交换 MCP 消息。不要分配伪终端或向标准输出写入登录欢迎语。长任务可将工具超时调到 950 秒。

在安装了客户端依赖的机器上运行 `python check.py --ssh golden-pc --chat` 验证链路。普通 SSH 账号可能拥有额外的系统权限，仅授权可信客户端。不要将私钥或密码写入客户端 JSON。

</details>

## 排查与验证

| 现象 | 优先检查 |
| --- | --- |
| Hub 可以连接，工具列表为空 | 检查 Library 的 MCP Router 开关、`golden` 条目和当前调用方的 MCP 权限 |
| 第一次请求超时，第二次成功 | 给首包留出加载时间，也可先调用 `golden__model_start`。检查 Windows 是否唤醒及 SSH 是否可达 |
| 本机能调用，网关请求报错 | 检查 mint 的 `golden-mcp` 服务和模型组唯一成员。直接访问 Windows 的 8090 会绕过自动启动 |
| 没有按时卸载 | 查看 `managed`、`mcp_pending`、`active` 和 `idle_remaining_seconds`，确认 `idle_seconds` 大于 0 |
| 回复被截断或没有可见文本 | 检查 `finish_reason`，增加 `max_tokens` 或关闭 `thinking` |
| 仅查询 `/health` 显示 `status: ok` 但 `loaded: false` | 正常。入口常驻，推理请求会自动加载，也可用控制台或 `model_start` 预热 |
| 语音或向量请求很慢后成功 | 可能在等另一组模型卸载或等待冷加载；查看 `models_status` 的 `pending`、`state` 和 `idle_remaining_seconds` |
| 18081/18082 被占用或切换到辅助入口失败 | 确认已停止独立运行的 ASR / Embedding 脚本；检查 19081、19082 是否被其他进程占用 |
| 辅助模型请求返回 429 | 当前模型有 8 个请求在排队/执行，稍后重试 |
| 语音长录音超时 | 客户端超时需覆盖等待切换和全部片段转写（可达数分钟） |

本机自动化测试使用模拟引擎和隔离回环端口。`--cycle` 会卸载并重载真实模型，请在没有其他任务时单独执行。

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe check.py --cycle
```

## 适用范围与安全

- 网关实测覆盖 Chat Completions 的文本、流式输出和函数工具回填。Completions、Responses、Messages 目前只验证了离线转发。SSH 桥单条消息上限 20 MiB，不转发图片、文件或外部资源引用。
- 本机 `model_chat` 串行执行，执行与等待合计最多 8 项。管理器无法看到所有上游排队任务，手动卸载前请确认其他设备没有任务等待执行。
- Windows 的 MCP 管理接口与新启动的 Golden 引擎默认仅监听回环地址。辅助推理入口 18081 和 18082 默认监听所有 IPv4 网卡。复用旧服务时会保留原监听地址。示例 HTTP 地址限可信局域网使用，跨不可信网络请使用 HTTPS 或可信 VPN。
- `.runtime/` 和 `private/` 存放本机配置与凭据，已排除在 Git 之外。不要把它们放进公开日志、截图或发布包。

## 开源协议

本仓库原创代码和文档采用 [MIT License](LICENSE)，允许使用、修改、分发和商用。分发软件副本或其实质性部分时，请保留版权声明和许可声明。完整条款及免责声明以 `LICENSE` 为准。

模型权重、GGUF 量化文件、SlenderEngine、Magpie 和第三方依赖各自遵循上游许可。部署或再分发这些组件时，请分别核对对应版本的授权条款。
