# Golden 按需推理部署记录

## 请求流程

`group/locl-qwen4` 只有 `asus-qwen4/Qwen4-35B-A3B` 一个成员。Magpie 将该 provider 的请求发到 mint 的 Docker 网桥 `172.24.0.1:18765`。只有提供内部认证的请求才能使用代理。代理将请求通过受限 SSH 发送到 Windows 的 `win_bridge.py`。每次推理先调用 Windows 管理器的 `model_start`，确认 `ready`、已加载和模型 ID 正确后，再转发到 `127.0.0.1:8090`。流式请求逐块返回，客户端不必先请求预热工具。`GET /v1/models` 返回静态目录，不触发加载。

SSH 登录、Python 进程和网关会增加热机请求延迟。现有 provider 的 `maxConcurrency=1`，同一时间到达的推理请求可排队。启停锁在 Windows 管理器。超时或 Windows 不可达时会报错，不切到同名云模型。保持该组只有本地成员，不要给此 provider 配置云回退。

Magpie Hub 连接同一 mint 服务的 `/mcp`。`golden__model_status`、`golden__model_start` 走受限 SSH。`golden__model_chat` 通过 mint 本机的 Magpie Chat API 使用独立调用方 `golden-submodel`，再走同一组。该调用方只允许本地组，禁用 MCP 和管理权限，防止再次调用 Hub。普通 API 使用设备本身的模型权限和用量记录。**允许某设备使用子模型工具就等于授权它使用这条独立推理通道**，即使设备本身的模型列表不含 Golden。对受限设备应单独限制 `golden/model_chat` 或整个 `golden` MCP。不要将内部认证或 SSH 私钥交给客户端。

## 部署要点

适配 Magpie v0.1.5643、Linux Mint 22.3、Windows OpenSSH 9.5 和 Python 3.12/3.13。以下路径与地址是这套部署的具体值。迁移前核对实际容器名、网桥、主机地址、登录账号和原 provider。`deploy/magpie_route.py` 会核对现有组成员与原始上游。

1. Windows 完成主 README 的本机安装，确认管理器与引擎可按需启动。保留现有 OpenSSH 服务。运行 Windows 的项目目录、虚拟环境和 `.runtime` 仅应允许可信用户写入。
2. mint 使用无交互登录的 `golden-mcp` 系统账号。在 `/opt/mcp_llm/venv` 安装仓库 `requirements.txt`，将 `mint_gateway.py`、`deploy/magpie_route.py`、`deploy/verify.py` 放在 `/opt/mcp_llm/`。`private/` 由 root 管理，属组 `golden-mcp`，权限 0750。
3. mint 的 `private/id_ed25519` 是这条链路专用的 SSH 私钥，仅 `golden-mcp` 可读，权限 0600。`private/known_hosts` 只放已核对指纹的 Windows 主机公钥。`private/host.env` 设置 `GOLDEN_SSH=WINDOWS_USER@192.168.31.200`，环境文件只让 root 读取。`private/internal` 存放至少 32 字符的独立随机内部认证值。`private/caller` 存放上面所述的受限 Magpie 调用凭据。后两者权限 0640，属主 root、属组 `golden-mcp`。
4. 只将 mint 的对应公钥复制到 Windows 的 `.runtime/mint.pub`，公钥注释为 `mint-golden-mcp`。创建 `.runtime/bridge-policy.json`，内容为 `{"user":"WINDOWS_USER","source":"192.168.31.60"}`。用户填写 Windows 的实际 `USERNAME`。本部署使用管理员组的 OpenSSH 密钥文件，管理员在仓库根目录执行 `./deploy/authorize.ps1`。脚本保留旧条目，仅添加 `restrict`、来源限定、强制命令三项限制下的专用公钥。入口再次检查来源、用户名及 `SSH_ORIGINAL_COMMAND`。该密钥不能用于交互 shell 或普通 `mcp.cmd`。
5. 将 `deploy/golden-mcp.service` 安装到 `/etc/systemd/system/`，执行 `systemctl daemon-reload` 和 `systemctl enable --now golden-mcp`。仅 mint 的轻量代理随系统启动。模型在第一次预热或推理时加载。网桥未就绪时 systemd 会重试。
6. 在 mint 的 `/opt/mcp_llm` 中执行 `venv/bin/python magpie_route.py enable`，再执行 `venv/bin/python magpie_route.py register`。脚本只将 Golden provider 的地址和上游认证改到代理，保留旧配置于 `private/provider.before.json`，给 Library 添加本机专用 HTTP 条目。使用 `docker exec magpie /magpie library mcp router on` 开启 Hub。该开关对整个 Library 生效，远端设备可见范围还取决于各条目与调用方权限。已有自定义 MCP 的环境先核查可见范围。
7. 运行 `venv/bin/python verify.py list status stream chat tool subchat start`。验证脚本使用 mint 上已有的 `windows` 调用身份，按名称查找，不输出凭据。生产访问沿用各设备的 Magpie 身份。原有局域网网关是 HTTP，跨不可信网络需使用 HTTPS 或可信 VPN。

## 边界

- SSH 只允许 `status`、`start`、`infer`。推理路径白名单为 Chat Completions、Completions、Responses、Messages，兼容有无 `/v1` 前缀。实机回归覆盖 Chat Completions，其他三种路径做了离线转发测试。
- 支持文本和函数工具工作流。桥接消息上限 20 MiB，只允许布尔型 `chat_template_kwargs.enable_thinking`。主动拒绝资源引用、图片和额外模板参数。大文件和视觉任务需要另外设计。
- 远端普通 API 不覆盖本机持久化配置，生成参数以调用端提交的值为准。管理器空闲计时根据活动与引擎请求计数顺延，但它看不到 mint 代理后面尚未到达引擎的排队请求。卸载发生在空闲复核之后，这两步之间仍可能有新请求，自动回收无法完全消除这个竞态。繁忙时段可临时调大 `idle_seconds` 或关闭自动回收，手动停机前确认其他设备没有任务等待。SSH 需要 Windows 处于唤醒状态，未配置网络唤醒或电脑开机。

## 2026-12-12 实机验收

| 场景 | 观测结果 |
| --- | --- |
| 引擎进程离线，直接流式调用本地组 | 38.00 秒首个正文，38.16 秒结束，答案与结束标志正确 |
| 热机短问答 | 1.57 秒，答案正确 |
| 工具与第二轮 | 工具名、城市参数正确，回填模拟结果后返回预期数字 |
| 长流式 | 收到 96 个正文块，首块 2.17 秒，总计 5.22 秒，收到结束标志 |
| 空闲回收 | 临时设 30 秒，36.3 秒观察到 unloaded。可用 RAM 从 3645 增至 23074 MiB，整卡使用 1590 MiB。已恢复 900 秒 |
| 回收后两请求同时到达 | 非流式 35.00 秒、流式 36.44 秒均完成，Windows 引擎计数从 6 到 8。两者都包含一次冷加载，耗时差异不能单独证明排队顺序 |
| SSH 权限 | 普通系统命令被专用入口拒绝，状态查询成功 |
| 局域网 | 从 Windows 回连 mint 的 3425，工具列表、状态、子模型和流式调用成功。验证用临时 TCP 转发随测试结束关闭 |

表中延迟为本次样本，含排队、网络和冷加载。初次代理遗漏无前缀路径导致 404，补齐别名后通过。初次 Hub 握手正常但工具列表为空，启用原生 Router 后发现三个工具。

## 回滚

在 mint 的 `/opt/mcp_llm` 中执行 `venv/bin/python magpie_route.py unregister` 和 `venv/bin/python magpie_route.py restore`。旧上游为 Windows 局域网 8090，恢复它前需确认旧引擎已按照原部署监听可信网段。当前回环监听不能直接从 mint 访问。若 Router 在部署前关闭且没有其他依赖，再用 `docker exec magpie /magpie library mcp router off` 恢复。检查并移除专用 `golden-submodel` 调用身份。停止代理用 `systemctl disable --now golden-mcp`。Windows 在管理员 PowerShell 执行 `./deploy/authorize.ps1 -Remove` 可只撤销这条公钥。完成撤销后再按需清理专用凭据，保留原上游备份直至恢复验证通过。
