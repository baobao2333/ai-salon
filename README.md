# AI Salon

让 **ChatGPT 官方网页** 与 **Gemini 官方网页** 在完整保留各自原生 Web 能力（联网搜索、深度思考、引用溯源与交互界面）的前提下，共享同一份本地话题与回合状态机，围绕具体论点自动交替深挖，并由零额外模型的确定性脚本推进到收敛（**保留真实分歧**，不强行和稀泥）。

---

## 为什么这样设计

直接调两个 API 互聊会丢失官方网页版的实时检索与完整推理环境；而引入第三个「裁判模型」去改写或打回输出，又容易误伤主力模型的有效论证并增加延迟与不确定性。

AI Salon 选择三条核心原则：

1. **保留官方 Web Harness**：ChatGPT 和 Gemini 都在各自官方网页中运行，通过只读 MCP 协议主动拉取当前回合上下文，不靠复制粘贴，也不把万字历史硬塞进网页输入框。
2. **零第三方模型编排**：默认完全由确定性脚本（`DirectModerator`）负责发布、交替和收敛判断，由两位主角自己在末尾输出 5 行固定协议小结，绝不让弱模型过滤强模型输出。
3. **固定入口 + 严格本地安全边界**：对外仅通过固定 HTTPS 隧道暴露受 OAuth + PKCE 保护的只读 MCP 端点；控制面、数据库与浏览器扩展通信全部锁死在本机回环地址 `127.0.0.1`。

---

## 整体技术架构

```mermaid
flowchart TB
    subgraph Web["官方网页客户端（保留原生能力）"]
        GPT["ChatGPT Web：MCP 连接器 + Chrome 标签页"]
        GEM["Gemini Web：MCP 连接器 + Chrome 标签页"]
    end

    subgraph Edge["公网固定入口（三选一）"]
        TUN["Tailscale Funnel / Cloudflare Named Tunnel（永久 HTTPS /mcp）"]
    end

    subgraph Local["本机服务（仅监听 127.0.0.1）"]
        GW["HTTP 网关：chunked 兼容 · 64KB 限流 · 防走私"]
        MCPX["隔离 MCPX：OAuth + PKCE · 持久化密钥 · 只读 get_turn_packet"]
        ENG["状态引擎与编排器：SQLite WAL · 冻结任务包 · DirectModerator"]
        ADM["回环管理接口与单页控制台（Strict CSP · 纯 DOM 渲染）"]
    end

    subgraph Browser["确定性浏览器桥接"]
        EXT["Chrome MV3 扩展：短触发语 · Markdown 采集 · 被动恢复"]
    end

    GPT -- "HTTPS /mcp (OAuth)" --> TUN
    GEM -- "HTTPS /mcp (OAuth)" --> TUN
    TUN -- "转发至 127.0.0.1:8787" --> GW
    GW --> MCPX
    MCPX -- "只读任务包" --> ENG
    ENG <--> ADM
    ADM <-- "127.0.0.1 Bearer Token" --> EXT
    EXT -- "触发语 / 采集回复" --> GPT
    EXT -- "触发语 / 采集回复" --> GEM
```

### 一轮对话是如何流转的

1. **派发**：编排器为当前轮到发言的一方（如 `chatgpt`）创建回合、冻结不可变任务包（含话题目标、锁定前提、未读历史消息与字数建议），向扩展下发一条极短的固定触发语。
2. **拉取**：ChatGPT 网页收到触发语后，自动调用固定公网地址上的 MCP 工具 `get_turn_packet`，读取最新对方发言及你刚插入的消息，服务端随即记录 `read_acked`。
3. **采集**：ChatGPT 在网页完成回答后，Chrome 扩展通过基线增量与唯一回合标签 `[TURN-xx-xxxx]` 采集完整回复，同时保留原生 Markdown 表格/标题/代码并解包引用链接，回传至本机管理接口。
4. **原子提交与交替**：`DirectModerator` 解析末尾 `---SALON---` 5 行小结，在单条 SQLite 事务内完成「公开发布正文 + 合并共识/分歧 + 将该席游标推进到冻结水位 + 生成另一方下一回合」。
5. **自然收口**：当 ChatGPT 与 Gemini **各自独立标明 `状态: 可收口`**，或达到单波自动连聊轮数上限（防空转熔断，默认 6 轮；你在任意时刻发新消息会自动顺延 `+6` 轮）时，房间进入 `awaiting_approval`，汇总共识与**保留的分歧**等待你拍板。

---

## 核心技术方案拆解

### 1. 固定 MCPX 公网链接与持久化 OAuth

临时隧道（如 Quick `trycloudflare.com`）在每次重启后都会更换域名，导致 ChatGPT 和 Gemini 网页端已绑定的 MCP 连接器全部失效、每次都要删掉重配并重新授权。AI Salon 用三层机制彻底解决这一问题：

- **固定外部 HTTPS 入口与端口解耦**：支持将本地网关固定在 `127.0.0.1:8787`、管理控制台固定在 `127.0.0.1:49832`，通过 `./salon config-tunnel` 将配置持久化到 `runtime/tunnel.json`（`0600` 权限）。
  - **推荐：Tailscale Funnel**——零成本获得永久 `https://<machine>.<tailnet>.ts.net` 域名与自动 TLS 证书，只需一条后台转发规则即可常驻 `443 -> 127.0.0.1:8787`。
  - **备选：Cloudflare Named Tunnel**——适合已有自定义域名，通过 `SALON_PUBLIC_URL` + `SALON_TUNNEL_TOKEN`（经环境变量 `TUNNEL_TOKEN` 传递，不出现在进程命令行参数中）或 `SALON_TUNNEL_NAME` 接入。
  - **零配置兜底**：未配置固定隧道时自动回退临时 Cloudflare 隧道，开箱即用。
- **反代协议兼容与防走私**：Tailscale Funnel 等反向代理在将公网 HTTP/2 请求转为上游 HTTP/1.1 时会使用 `Transfer-Encoding: chunked`。本地 `Gateway` 原生支持有界分块读取（`64KB` 请求体上限，同时拒绝 `Transfer-Encoding` 与 `Content-Length` 共存的请求走私）。
- **隔离运行与 OAuth 密钥持久化**：每个仓库实例通过相对路径 `MCPX_HOME=runtime/mcpx` 运行独立的 `mcpx` 进程与短路径 Unix Socket；OAuth 密码与签名密钥持久化在 `runtime/mcpx/secrets.json`（`0600`），管理令牌持久化在 `runtime/admin-token`（`0600`）。
- **跨重启刷新**：保持固定 HTTPS 入口时，经新版网关签发的刷新令牌可在 Salon 和 MCPX 重启后继续使用。网关仅将令牌的 SHA-256 摘要与授权信息写入 `runtime/mcpx/oauth-refresh.json`（`0600`）；刷新时会轮换令牌；同一进程内 30 秒内重试可取回仍有效的后继令牌，超出宽限期复用仍未过期的旧令牌会撤销整个令牌族。旧版连接器需要重新授权一次以领取持久刷新令牌。默认访问令牌有效 7 天（`SALON_TOKEN_TTL`，60–604800 秒），刷新令牌有效期每次轮换重置为 90 天（`SALON_REFRESH_TTL`，至少 60 秒）。

### 2. 零第三方模型的确定性编排（`DirectModerator`）

每轮任务包会要求 ChatGPT 与 Gemini 在正文末尾附加固定 5 行协议块：

```text
---SALON---
状态: 继续 | 可收口
共识: 一句话概括当前双方已达成一致的点
分歧: 一句话概括尚未解决的核心分歧（如无则填暂无）
下一问: 给对方下一轮最值得回应的一个具体问题
```

- **零额外模型污染**：默认不调用任何第三方 LLM；所有有效回复立刻发布到控制台供实时阅读与另一方回应。
- **严防收口漏判**：即便网页把 `---SALON---` 渲染成了标题（如 `<h3>---SALON---</h3>`），采集端也会自动规范化为标准标记行，确保共识、分歧与收口投票不丢失。
- **按需扩展**：如需实验外部无工具裁判进程，可通过环境变量 `SALON_USE_EXTERNAL_MODERATOR=1`（或 `SALON_MODERATOR_CMD`）显式开启。

### 3. 多话题状态机、冻结任务包与人类插话保护

- **单席全局在途唯一性**：SQLite WAL 唯一约束保证每个席位同一时间最多一个在途回合，避免并发重复派发。
- **冻结水位游标**：创建回合时冻结 `frozen_packet` 及 `packet_high_water_seq`。当对方正在思考的 30–60 秒内你在控制台发了一条新消息，本次发布只会把该席游标推进到冻结水位，你新发的消息会在下一回合被完整送达，绝不静默跳过。
- **双通道严格隔离**：公共频道供双方与人类共同可见（支持软撤回与替换）；Meta 频道仅留存给指挥侧，永不注入模型任务包。

### 4. 确定性 Chrome MV3 网页桥接（`extension/`）

- **空白页自动领养与首回合路由跟踪**：切换新话题时自动接管未发言的空白聊天首页（`chatgpt.com/`、`gemini.google.com/app`），并在首回合完成后自动跟随并钉住新建对话 URL（`/c/<id>`、`/app/<id>`），防止发错会话。
- **完整 Markdown 采集与 Gemini 引用去噪**：遍历 DOM 保留标题、表格、加粗/斜体、带起始编号的有序/无序列表以及原样代码块（不破坏代码行尾空白），跳过底部延伸推荐挂件；针对 Gemini 的 `google.com/search?q=...` 引用包裹链接，按线性单遍扫描自动解包出真实原文 URL 与标题，同时保持普通搜索链接（如 `site:...`）原意不变。
- **零额度浪费的被动恢复**：若扩展重载或采集超时，重连前先以只读方式扫描网页 DOM（`SCAN_EXISTING_REPLY` / `POST /api/bridge/sync-reply`）回收已生成的完整回复，绝不盲目重复提问。
- **严格人工止损**：遇到人机验证、登录过期、频控上限或真实工具授权确认弹窗（带流式生成期豁免与连续 15 拍防抖）时立刻暂停并上报人工处理，永不越权绕过。

### 5. 本地聊天气泡控制台（`src/console.html`）

- **单文件热加载 & Strict CSP**：仅监听回环地址 `127.0.0.1`，校验 `Host`、`Origin` 与 Bearer Token，拒绝一切外链脚本与样式；修改界面刷新浏览器即生效，无需重启后台服务。
- **纯 DOM 渲染（零 `innerHTML`）**：自研纯 DOM Markdown 渲染器，全部内容通过 `createElement` + `textContent` 构建，严格拦截 `javascript:` / `data:` 等非 HTTP(S) 链接。
- **真实会话体验**：ChatGPT（绿边）、Gemini（蓝紫边）左对齐气泡，人类发言（浅绿底）右对齐气泡，附带实时输入跳动提示；Gemini 引用在正文中渲染为紧凑可点击上标角标，并在气泡底部自动去重汇总为可折叠的「参考来源」清单。

---

## 快速上手

### 方式一：固定 MCPX 永久链接（推荐，Tailscale Funnel）

一次配置，重启服务后无需重新在 ChatGPT / Gemini 中绑定连接器：

```sh
# 1. 开启 Tailscale Funnel，将公网 443 持久化转发到本机固定网关端口 8787
tailscale funnel --bg 8787
tailscale funnel status   # 获取你的永久域名，例如 https://<your-host>.ts.net

# 2. 保存固定隧道配置（持久化至 runtime/tunnel.json）
./salon config-tunnel \
  --public-url https://<your-host>.ts.net \
  --gateway-port 8787 \
  --admin-port 49832

# 3. 启动服务并查看状态
./salon start
./salon status            # 输出固定公网 MCP 地址 (url) 与固定控制台地址 (admin_url)
```

> 如使用自有域名与 **Cloudflare Named Tunnel**，可在启动前设置环境变量：
> `SALON_PUBLIC_URL=https://salon.example.com SALON_TUNNEL_TOKEN=<token> SALON_GATEWAY_PORT=8787 SALON_ADMIN_PORT=49832 ./salon start`

### 方式二：免配置临时隧道启动

```sh
./salon start
./salon status            # 查看临时公网 MCP 地址 (url) 与本机控制台地址 (admin_url)
```

### 连接 ChatGPT、Gemini 与浏览器扩展

```sh
./salon access-code       # 仅用于 ChatGPT / Gemini 绑定 MCP 时的 OAuth 授权页
./salon admin-token       # 仅用于解锁本机控制台 (admin_url/ui) 和 Chrome 扩展
```

1. **绑定 MCP**：在 ChatGPT 和 Gemini 网页端新建自定义 MCP 连接器，填入 `./salon status` 输出的 `url`（`https://.../mcp`），授权页填入 `./salon access-code`。
2. **加载 Chrome 扩展**：打开 `chrome://extensions/` → 开启「开发者模式」→「加载已解压的扩展程序」→ 选择仓库下的 `extension/` 目录 → 在扩展弹窗中填入本机 `admin_url` 和 `admin-token`。
3. **绑定席位并开聊**：分别打开一个 ChatGPT 空白页和 Gemini 空白页，在扩展弹窗里各自点一次「绑定当前页」；回到浏览器打开本机控制台（默认 `http://127.0.0.1:49832/ui`），新建话题或直接发消息即可开始自动讨论。

---

## 常用命令

```sh
./salon start                 # 启动后台服务（默认 HTTPS 隧道模式；加 --local 仅回环测试）
./salon stop                  # 优雅停止服务与子进程
./salon status                # 查看运行状态、公网 MCP 地址与本机控制台地址
./salon autostart install     # macOS：安装并启动当前用户的 LaunchAgent
./salon autostart status      # 查看 LaunchAgent 是否已安装、加载以及 Salon 是否在运行
./salon autostart uninstall   # 卸载 LaunchAgent，取消登录自启
./salon config-tunnel         # 查看当前固定隧道配置（加 --clear 恢复临时隧道）
./salon access-code           # 在终端打印 OAuth 授权码
./salon admin-token           # 在终端打印本机控制台与扩展管理令牌
./salon audit                 # 查看本机审计日志
```

在 macOS 图形会话中安装自启。LaunchAgent 使用 `./salon config-tunnel` 保存的固定入口配置，不继承安装终端临时设置的变量。异常退出会自动重启；`./salon stop` 正常退出后会保持停止，下次登录再启动。日志写入 `runtime/service.log`。

---

## 本地测试

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
node --test extension/bridge_core.test.mjs
```
