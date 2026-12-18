# 四模型按需调度

本页说明 `mcp_llm` 如何在同一台 Windows 机器上统一管理 Golden Qwen4、Qwen3-ASR、Qwen3-Embedding 和 bge-reranker-base：入口在哪、请求怎样触发加载、模型何时互斥、空闲怎样回收，以及迁移和回退步骤。

![一台 Windows 承载三个模型：Magpie、Open WebUI 和其他设备经受限 SSH 或 HTTP 进入，管理器按端口分发到三个后端](diagrams/architecture.svg)

## 1. 角色与端口

| 组件 | 文件 | 监听 | 说明 |
| --- | --- | --- | --- |
| 管理器 | `mcp_server.py` | `127.0.0.1:8765` | MCP 管理接口，保留本机认证；同时承载辅助推理入口 |
| ASR 公开入口 | 同上 | `0.0.0.0:18081` | `POST /v1/audio/transcriptions`，无来源限制、无鉴权 |
| Embedding 公开入口 | 同上 | `0.0.0.0:18082` | `POST /v1/embeddings`，无来源限制、无鉴权 |
| Reranker 受控入口 | 同上 | `0.0.0.0:18083` | `POST /v1/rerank`；仅回环与 `.runtime/rerank-clients` 允许的来源，要求 `.runtime/rerank-key` Bearer 密钥 |
| Golden 引擎 | `golden_engine.py` / SlenderEngine | `127.0.0.1:8090` | 原有对话与工具调用链路，Magpie/SSH 桥接方式不变 |
| ASR 推理进程 | `local-llm-lab` 的 `server.py` | `127.0.0.1:19081` | 只在有转写请求时启动 |
| Embedding 推理进程 | `llama-server.exe`（llama.cpp b13267） | `127.0.0.1:19082` | 只在有向量请求时启动 |
| Reranker 推理进程 | `bge-reranker-base` 的 `server.py` | `127.0.0.1:19083` | 只在有重排请求时启动，GPU FP16 |

三个公开入口只是常驻的轻量转发层，本身不加载权重。模型进程退出后端口仍能响应 `GET /health` 和 `GET /v1/models`，因此下一次请求不会丢失。Reranker 的来源 IP 允许列表默认只包含回环；配置文件缺失时非回环请求一律拒绝。密钥与来源列表保存在 `.runtime/`，不提交 Git、不回显。

启用条件：管理器使用默认管理端口 `8765`，且仓库旁存在 `../local-llm-lab/models/qwen3-asr-1.7b/server.py`。任一条件不满足时只运行 Golden 原有功能。`start.cmd --golden-only` 可强制关闭辅助入口。

## 2. 目录与启动顺序

```text
D:\LLM\
├── Golden-Qwen4-8GB\            Golden 权重与 SlenderEngine
├── Qwen3-ASR-1.7B\              ASR 权重、runtime、日志
├── Qwen3-Embedding-0.6B\        向量权重、runtime、日志
├── bge-reranker-base\           Reranker 权重、runtime、日志
├── local-llm-lab\               部署脚本、配置与模型文档
└── mcp_llm\                     调度管理器（本仓库）
```

1. 按 [local-llm-lab](https://github.com/Mike666wq/local-llm-lab) 的说明安装各模型和各自的运行环境。
2. 如果之前以独立脚本运行过 ASR 或 Embedding，先停止它们（在没有活动请求时）：
   - `local-llm-lab\models\qwen3-asr-1.7b\service.ps1 stop`
   - `local-llm-lab\models\qwen3-embedding-0.6b\start.ps1 stop`
3. 启动本仓库的 `start.cmd`，或在任意 MCP 客户端触发 `ssh_stdio.py` 自动拉起管理器。
4. 首次验证：

   ```powershell
   .\.venv\Scripts\python.exe check.py            # 工具列表应包含 models_status，共 7 个
   .\.venv\Scripts\python.exe -m pytest -q        # 离线测试
   ```

   助手模型后端需要 127.0.0.1 上的 19081、19082、19083 空闲，且公开入口 18081、18082、18083 未被其他程序占用。启用 Reranker 前，在 `.runtime/rerank-key` 写入随机独立密钥（并限制文件 ACL），在 `.runtime/rerank-clients` 写入允许的来源 IP（每行或逗号分隔）。

管理器启动后不会自动加载任何辅助模型，辅助模型均处于未加载状态，直到收到对应推理请求。

![请求进入后先判断只读查询还是推理；未加载时排空互斥组、卸载对方、加载目标，就绪后才转发](diagrams/request.svg)

## 3. 请求路径

### ASR、Embedding 与 Reranker

```text
客户端 → 0.0.0.0:18081/18082/18083（管理器常驻入口）
       → scheduler.use(name) 排队、切换、启动
       → 127.0.0.1:19081/19082/19083（实际推理进程）
       → 流式回传响应
```

- 请求进入 `scheduler.use(name)` 后计入该模型的 `pending`，拿到准入后计入 `active`，直到响应写完才释放。
- 请求体按块转发，不整体缓存；客户端中途断开不会提前释放模型占用，后端仍会跑完当前任务。
- 等待另一组释放和启动本模型合计最多 600 秒，超时返回错误，调用方稍后重试。
- 每个模型等待中加执行中的请求最多 8 个，超出返回 429。
- 转发到后端的读取超时：ASR 14400 秒，Embedding 3600 秒，连接超时 5 秒。

### Golden

原有路径不变：Magpie → `mint_gateway.py` → 受限 SSH → `win_bridge.py` → 管理器 MCP → SlenderEngine。此外，本机 MCP 的 `model_chat`、控制台按钮也走管理器。

`win_bridge.py` 发起 `model_start` 时会上报自己的进程号 `bridge_pid`，调度器记录该桥接进程为“占用中”。这样流式回复还在进行时，辅助模型请求不会提前卸载 Golden。桥接进程退出后占用自动失效。

![辅助模型组内部可并行，Golden 与辅助组之间按停止准入、等待排空、卸载对方、加载目标四步切换](diagrams/switching.svg)

## 4. 调度规则

| 状态 | 行为 |
| --- | --- |
| 两个辅助模型空闲 | 均不加载，可随时被请求唤醒 |
| 同时有转写和向量请求 | 两者并行驻留；向量请求可并发（单槽后端会排队） |
| 请求 Golden，辅助模型正在工作 | 等辅助请求完成 → 卸载 ASR 和 Embedding → 启动 Golden |
| Golden 正在工作，收到辅助请求 | 等 Golden 请求及桥接占用结束 → 卸载 Golden → 启动辅助模型 |
| 模型空闲达到各自的 `idle_seconds` | 后台每 5 秒检查一次，到点复核无活动后卸载 |
| 只调用状态查询 | 不加载模型、不刷新空闲计时（已加载的模型照常计时） |

- **分组互斥**：Golden 与辅助模型组互斥；ASR、Embedding 与 Reranker 可以同时驻留。
- **切换顺序**：先排空并卸载对方，确认释放后再启动本组。切换期间由一把门锁串行执行，新来的请求排队等待准入，不会饥饿。
- **空闲计时**：各模型独立。Golden 默认 900 秒，ASR 默认 180 秒，Embedding 默认 3600 秒，Reranker 默认 1800 秒。配置范围为 30～86400 秒；设为 0 仅关闭定时回收，互斥切换和手动卸载仍然生效。Reranker 空闲时调用 `POST /unload` 卸载权重并释放模型显存，但保留轻量 Python 进程（状态 `unloaded`、`loaded=false`），下次请求由 `POST /load` 只重载权重，避免重复承担约 6～7 秒的 torch/transformers 进程启动开销；进程仍驻留 CPU 内存，CUDA 上下文也可能残留少量显存。与 Golden 大模型互斥切换或显式重启时，管理器会直接终止 Reranker 进程以完全释放显存和内存，包括已经处于 `unloaded` 状态的预热进程；首次冷启动或管理器重启后的首次请求仍会完整启动进程。管理器通过 `/health` 的 `control_api=1` 校验 worker 兼容性，不会接管缺少该控制接口的旧进程。
- **辅助模型配置持久化**：`model_configure(model="asr", idle_seconds=180)` 写入 `.runtime/auxiliary.json`。Golden 的空闲时间仍保存在原有的 `.runtime/settings.json`。
- **进程接管**：管理器重启后，若后端进程仍匹配预期的可执行文件、命令行和监听端口，会被识别并接管；不需要重新加载权重。

## 5. MCP 接口

| 工具 | 参数 | 作用 |
| --- | --- | --- |
| `models_status` | 无 | 返回 `golden`、`asr`、`embedding`、`rerank` 四个模型的状态 |
| `model_status` | `model`（默认 `golden`） | 查看单个模型 |
| `model_start` | `model`；`bridge_pid` 仅桥接内部使用 | 预热；必要时会先卸载另一组 |
| `model_stop` | `model` | 空闲时卸载；忙时拒绝 |
| `model_restart` | `model` | 卸载后重新加载 |
| `model_configure` | `model`；`options`、`idle_seconds`、`reset` | 辅助模型只接受 `idle_seconds`（和 `reset`），不接受采样参数 |
| `model_chat` | 原有参数 | 经调度器加载 Golden 后对话 |

状态字段：

| 字段 | 含义 |
| --- | --- |
| `state` | `offline` / `starting` / `ready` / `error`（Golden 另有 `loading`、`unloaded` 等原值） |
| `loaded` | 权重是否已就绪；`state=unloaded` 时为 `false` |
| `active` | 正在执行的推理数 |
| `pending` | 等待准入或加载的请求数 |
| `idle_seconds` | 当前配置的回收时间，0 表示关闭 |
| `idle_remaining_seconds` | 距下次回收的秒数；未加载或关闭时为 `null` |
| `ram_mib` | 辅助推理进程常驻内存（MCP 状态中可见） |
| `pid` | 辅助推理进程号（MCP 状态中可见） |

公开 HTTP 状态（`/health`、`/v1/models`）不包含进程号和内部错误信息。`/health` 的 `status: ok` 只表示入口可用，是否已加载看 `loaded`。

### 公开 HTTP 兼容约定

- ASR：`POST /v1/audio/transcriptions`，multipart 表单，支持 `json`、`text`、`verbose_json`、`srt`、`vtt`，模型名 `qwen3-asr-1.7b`（兼容别名 `qwen3-asr-1.7b-6bit`、`whisper-1`）。
- Embedding：`POST /v1/embeddings`，模型名 `text-embedding-qwen3-embedding-0.6b`，Q8_0，输出 1024 维。
- Reranker：`POST /v1/rerank`，模型名 `bge-reranker-base`，请求 `{"model","query","documents","top_n"}`，返回 `results: [{"index","relevance_score"}]`；入口仅允许回环与 `.runtime/rerank-clients` 内的来源 IP 并要求 `.runtime/rerank-key` Bearer 密钥。
- 其余路径返回 404，不开放管理接口。

Open WebUI 等客户端只需把 Base URL 指向 `http://<本机局域网 IP>:18081/v1` 和 `http://<本机局域网 IP>:18082/v1`。

## 5.1 经 mint 网关的远端工具

Magpie 上的 `golden` MCP 入口（mint 上的 `mint_gateway.py` 监听 172.24.0.1:18765，由 `golden-mcp.service` 承载）通过受限 SSH 桥接到 Windows 管理器，提供与本机相同的七个工具。

| 远端工具 | 说明 |
| --- | --- |
| `models_status()` | 返回三模型完整状态 |
| `model_status(model)` | 单个模型状态，默认 `golden` |
| `model_start(model)` | 预热指定模型；可能先卸载互斥组 |
| `model_stop(model)` | 空闲时卸载指定模型 |
| `model_restart(model)` | 卸载后重新加载 |
| `model_configure(model, idle_seconds, reset, options)` | 修改空闲时间或 Golden 采样默认值 |
| `model_chat(...)` | 原有委派接口，经 Magpie 本地组推理 |

安全约束：

- 模型名只接受 `golden`、`asr`、`embedding`、`rerank`。
- `idle_seconds` 只接受整数 `0` 或 `30`～`86400`；布尔值会被拒绝。
- `options` 只接受 `temperature`、`top_p`、`top_k`、`max_tokens`、`thinking`（布尔），且必须在各自取值范围内。
- 请求包含未知字段时直接拒绝；桥接协议本身不接受任意命令。
- Magpie 侧的工具可见性和授权由 `library.json` 的 `agents` 分配和网关密钥的 MCP 权限决定。示例部署里 `golden` 的 `agents` 为空，需要在 Magpie Library 中勾选对应 Agent 后 Hub 才会向它呈现这些工具。

Magpie 把工具名缓存在 `mcp-hub-servers.json`，网关工具变化后该文件不会自动刷新。更新远端工具定义后，需要让 Magpie 重新探测或将该文件中的 `golden.tools` 更新为网关 `tools/list` 返回的名称与描述。

![三个模型各自计时：Golden 900 秒、ASR 180 秒、向量 3600 秒，到期复核无活动才卸载](diagrams/idle.svg)

## 6. 控制台

运行 `console.cmd` 打开本机图形界面。窗口标题为“本机模型控制台 · Golden Qwen4 / ASR / Embedding / Reranker”。

- **Golden Qwen4 · 大模型**：原顶部区域。状态、资源、启动/卸载/重新加载、分钟级空闲回收、日志区。
- **辅助模型**：下方三张并排卡片，分别对应 ASR、Embedding 和 Reranker。显示运行状态、空闲回收、内存、活动/排队/倒计时，并提供启动、卸载和秒级空闲时间设置。
- 自动刷新不会覆盖正在编辑的输入框；有活动或排队请求时卸载按钮禁用。
- 关闭控制台窗口不影响后台管理器和模型调度。

![本机模型控制台分为 Golden Qwen4 和两个辅助模型三块](diagrams/console.svg)

## 7. 实测记录

以下为 2026-12-14 晚至 12-15 凌晨在本机的验证，均为真实权重推理。

### mint 上 Open WebUI 容器跨机访问

| 项目 | 冷启动（模型未加载） | 热请求（模型已加载） |
| --- | ---: | ---: |
| ASR，4.2 秒中文录音 | 15.73 秒 | 3.94 秒 |
| Embedding，两条中文文本 | 1.13 秒 | 87 毫秒 |

本机单条向量请求在入口层优化后为 36～63 毫秒。此前每次辅助请求都会等待 Windows 对离线 Golden 端口的连接拒绝超时（约 2.4 秒），现改为先检查监听状态。

### 双向互斥切换

| 阶段 | Golden | ASR | Embedding | 系统可用内存 |
| --- | --- | --- | --- | ---: |
| 初始 | 已卸载 | 运行 | 运行 | 8.37 GiB |
| 请求 Golden（`37 + 48`，返回 `85`） | 运行 | 已卸载 | 已卸载 | 2.39 GiB |
| 请求向量化（1024 维） | 已卸载 | 已卸载 | 运行 | 16.35 GiB |
| 再次请求转写 | 已卸载 | 运行 | 运行 | 8.37 GiB |

### 独立空闲回收

临时将 ASR 设为 30 秒、Embedding 设为 50 秒：38 秒时仅 ASR 卸载，60 秒时两者均已卸载。验证后已恢复为 180 秒和 3600 秒。

### 自动化测试

`pytest -q`：102 项通过，28 个子测试通过。覆盖调度互斥与计时、辅助进程识别与转发、控制台布局，以及原有的 Golden 控制、桥接、网关和 stdio 测试。

## 8. 已知边界

- 管理器不会开机自启，需要手动启动或被 MCP 客户端拉起；Windows 进入睡眠或关机后所有模型不可用。
- 公开 ASR/Embedding 入口无鉴权和来源限制，同一网络内任何可达主机都能触发模型切换，只应在可信网络使用；Reranker 入口强制来源列表与独立 Bearer 密钥。
- 直接从独立脚本、底层引擎接口发起的 Golden 请求会绕过调度器；不要与托管模式同时运行。
- 长录音期间若有 Golden 请求在排队，之后的辅助请求也会一起等待；切换等待上限 600 秒。
- ASR 使用 CPU FP32，约 9 GiB 内存；Embedding 约 1 GiB。两者可同时驻留，但不要与 Golden 同时加载。
- ASR 时间戳为片段级，不含逐字对齐和说话人分离；两小时是上限，连续两小时真实语音的耗时未实测。
- 切换已有知识库到本地 Embedding 前，需要先用原服务做向量和召回对比。

## 9. 回退到独立服务

1. 在控制台或 MCP 中卸载 ASR、Embedding 和 Reranker。
2. 退出管理器进程。
3. 用 `start.cmd --golden-only` 启动只管理 Golden 的管理器（或按原有方式运行）。
4. 分别运行 ASR 的 `service.ps1 start`、Embedding 的 `start.ps1 start` 和 Reranker 的 `server.py`（带 `RERANK_API_KEY_FILE` 与 `RERANK_ALLOWED_CLIENTS` 配置）。

独立模式下 ASR/Embedding 仍默认监听 `0.0.0.0:18081` / `18082`，Reranker 默认回环 `127.0.0.1:18083`，不经过按需调度。
