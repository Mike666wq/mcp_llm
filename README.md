# mcp_llm

让本机和局域网 Agent 按需调用 Windows 上的 Golden Qwen4-35B-A3B。局域网设备只连接 mint 的 Magpie。只有 mint 需要访问 Windows 的 SSH 密钥。

## 已使用 Magpie 的设备

直接选择 **`group/locl-qwen4`**。沿用现有网关凭据和 API 地址 `http://192.168.31.60:3425/v1`，连普通 OpenAI Chat 客户端也能自动唤醒模型。首次请求请预留加载时间，建议首包超时至少 120 秒。模型机需已开机、联网并运行 OpenSSH。默认空闲 15 分钟卸载模型，保留管理服务。

需要让 Agent 显式查询、预热或委派任务时，添加 Streamable HTTP MCP，地址为 `http://192.168.31.60:3425/mcp/magpie/hub`，认证使用该设备的 Magpie Bearer 凭据。已有这个 Hub 的设备刷新工具列表即可。

| 统一 Hub 工具 | 用法 |
| --- | --- |
| `golden__model_status` | 空参数，查看模型、可用内存、显存与倒计时，不加载模型 |
| `golden__model_start` | 空参数，提前唤醒并等到就绪 |
| `golden__model_chat` | 传 `prompt`，可选 `system`、`max_tokens`、`thinking`、`temperature`，经 Magpie 本地组调用 |

```text
设备 → Magpie 普通 API → 本地专属组 → mint 代理 → 受限 SSH → Windows → Golden
设备 → Magpie MCP Hub → Golden 工具 → 状态 / 预热 / 经 Magpie 委派推理
```

普通请求沿用调用方身份。Hub 的 `model_chat` 使用专用的受限网关身份，推理用量会归到这个身份。给设备授权时同时检查 MCP 工具权限。远端不开放修改全局参数、重启和卸载工具。本机管理仍提供下方六个工具。参见 [部署、验收和回滚](deploy/README.md)。

## 可选的独立 SSH 直连模式

以下用于未部署 Magpie 的环境，需要另外授权的 SSH 登录账号。mint 的受限密钥只允许固定转发协议，不能用于此模式。

1. 在模型机完成下方安装。Windows OpenSSH Server 需要已运行，SSH 登录用户需有权使用该机器上的模型、预设、运行目录和 GPU。
2. 在运行 Agent 的机器上配置 SSH 主机别名。把下面的内容加到该用户的 `~/.ssh/config`，替换地址和账号。

   ```sshconfig
   Host golden-pc
       HostName 192.168.31.200
       User YOUR_WINDOWS_USER
       Port 22
   ```

3. 用可信渠道核对服务器主机指纹，并配置经授权的 SSH 公钥或已有的 SSH agent。先运行 `ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes golden-pc whoami`。这条命令必须无需交互就能显示预期的 Windows 账号。遇到 `Permission denied` 时先检查账号和该客户端的公钥授权。项目不改 SSH 登录策略，也不分发密钥。
4. 将 [SSH 配置示例](examples/ssh.json) 中的 `golden` 项合并到客户端的 `mcpServers`。如果已有 SSH 主机别名，可直接替换 `golden-pc`。

   ```json
   {
     "mcpServers": {
       "golden": {
         "command": "ssh",
         "args": ["-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", "golden-pc", "D:\\LLM\\mcp_llm\\mcp.cmd"]
       }
     }
   }
   ```

5. 在 Agent 里刷新 MCP，先调用 `model_status`，再用 `model_chat` 做一次简短问答。将工具超时设为能覆盖加载和生成的值，长任务可设 950 秒。不要分配伪终端，不要让登录脚本往标准输出写欢迎语。单独运行 `mcp.cmd` 时，它会等待 MCP 消息。

只给可信 Agent 配置这种 SSH 访问。普通 SSH 账号可能同时拥有系统命令权限，MCP 提供的六个工具不会限制账号本身的权限。需要限制范围时，可由管理员设置专门的 SSH 账号或受限命令，仅允许执行 `mcp.cmd`，并限制转发。此时用 MCP 初始化代替 `whoami` 验证。不要在客户端 JSON 写入密码或私钥内容。

## 模型机安装与本机 Agent

已适配 Windows、Python 3.11+ 和 Golden Qwen4 的 SlenderEngine。需要已有可用的引擎、GGUF、CUDA 环境和 `golden_qwen4_8gb` 预设。项目不下载模型。首次在 Windows PowerShell 中运行以下命令。

```powershell
Set-Location D:\LLM\mcp_llm
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe check.py
```

本机 Agent 直接合并 [本机配置](examples/local.json)，无需 SSH。使用真实客户端的 stdio 入口时，若管理器尚未运行，`ssh_stdio.py` 会请求 Windows 通过本地 CIM 启动同一用户的独立 `pythonw.exe` 进程。只在模型机执行固定文件，不接收客户端传入的路径、命令或引擎启动参数。无需远程 WMI 端口。若登录账号无权创建此进程，可先在模型机运行 `start.cmd`，保留其窗口。排查启动问题可查看 `.runtime/manager.log`。

### 给主 Agent 的调用示例

> 把下面这段日志交给 Golden 子模型分析，只返回三个最可能原因。调用 `model_chat`，如果 `truncated` 为真就增加预算后重试。任务结束后让模型按空闲策略回收。

`model_chat` 的参数示例如下。

```json
{
  "prompt": "从这些日志中提取出错时间、服务和原因。日志内容……",
  "system": "只输出 JSON 数组。",
  "options": {"temperature": 0.1, "max_tokens": 1024, "thinking": false}
}
```

可选 `history` 为按时间排序的 `user`、`assistant` 文本消息列表。每次传入需要保留的历史。子模型返回 `answer`、`model`、`usage`、`finish_reason` 和 `truncated`，主 Agent 决定后续操作。该工具不会自行执行模型输出的代码或工具指令。

## 工具与调度

| 工具 | 行为 |
| --- | --- |
| `model_status` | 不唤醒模型，查看加载状态、活跃与排队请求、空闲倒计时、系统可用内存、引擎提供的 GPU 指标和当前设置 |
| `model_start` | 按需启动与预热，已就绪时复用并刷新空闲计时 |
| `model_chat` | 一步完成唤醒、等待、文本推理和结果返回，`options` 仅本次生效 |
| `model_configure` | 无参数时查询，有参数时持久化共享默认值。`reset=true` 恢复默认值后再应用传入项 |
| `model_stop` | 空闲时卸载模型，释放推理进程的内存和显存。保留管理器与推理 HTTP 服务 |
| `model_restart` | 先卸载再加载预设，返回就绪状态 |

例如，`model_configure` 传入 `{"idle_seconds":300,"options":{"temperature":0.2,"max_tokens":4096}}` 将空闲窗口设为 5 分钟。`idle_seconds` 支持 30～86400 秒，设为 0 禁用自动卸载。采样默认值为 `temperature=0.3`（0～2）、`top_p=0.95`（大于 0 且不超过 1）、`top_k=40`（0～512）、`max_tokens=2048`（1～16384）、`thinking=false`。这些参数只影响 MCP 发起的请求，不改模型权重、原始预设或 Magpie 的默认参数。

- 共享管理器串行处理 `model_chat`，在执行与等待的任务合计上限为 8。只查看状态不会接管手动启动的模型。首次成功 `model_start`、`model_restart` 或 `model_chat` 就绪后开始自动管理。
- 每 5 秒检查活动。队列中有任务时不会自动卸载。引擎活动数、累计请求变化也会顺延计时，覆盖直接访问同一引擎的请求。监控失败推迟卸载。对于绕过管理器直连的请求，最后检查与引擎执行卸载之间仍有竞态，长任务建议统一经过 MCP。
- 管理器关闭后不会自动计时，下一次连接将重新启动管理器。`model_stop` 只操作经核对的 Golden 模型，不杀其他 Python 进程。返回的 `resident_mib` 是引擎驻留指标，整卡用量看 `gpu_used_mib`。

## 网络与引擎设置

MCP 管理器仅绑定 `127.0.0.1:8765`，本地桥读取 `.runtime/token` 进行认证。SSH 客户端无需这个文件。`.runtime/` 包含本机令牌、配置和必要时生成的 UTF-8 预设副本，均已排除在 Git 之外。不要共享该目录。

**使用 mint 时**，状态查询、预热、推理数据均经过受限 SSH。Windows 上的 8090 与 8765 保持仅本机监听即可。旧的手动启动脚本若绑定了 `0.0.0.0`，管理器复用时会保留该地址。直接访问 8090 会绕过唤醒流程。`win_bridge.py` 固定使用本机 8090 和 8765，以下端口覆盖选项仅适用于独立运行。

以下变量需在管理器进程的环境中生效。自定义设置可在本机 PowerShell 设置环境变量后运行 `start.cmd`。已启动的管理器不会重读环境变量。

| 变量 | 默认值 |
| --- | --- |
| `GOLDEN_ENGINE_DIR` | 仓库上一级的 `Golden-Qwen4-8GB\SlenderEngine` |
| `GOLDEN_PYTHON` | `D:\python\python.exe`，使用原引擎环境，独立于 MCP 的 `.venv` |
| `GOLDEN_PRESETS_FILE` | `%LOCALAPPDATA%\golden-qwen4-8gb\presets\golden_qwen4_8gb_port8090.json`，默认文件名随端口变化 |
| `GOLDEN_CUDA_BIN` | `C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v13.5\bin` |
| `GOLDEN_PORT` / `GOLDEN_BIND` | `8090` / `127.0.0.1` |
| `GOLDEN_START_TIMEOUT` | `300` 秒，单次生成读取超时 600 秒 |

## 验证

```powershell
# 只发现工具和查看状态
.\.venv\Scripts\python.exe check.py
# 真实问答，会按需加载模型
.\.venv\Scripts\python.exe check.py --chat
# 先卸载，再调用子模型验证自动重载，请在无其他任务时运行
.\.venv\Scripts\python.exe check.py --cycle
# 在装有本项目客户端依赖的另一台主机上验证 SSH 全链路
python check.py --ssh golden-pc --chat
# 本地测试使用模拟引擎和隔离回环端口，无需加载模型
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
```
