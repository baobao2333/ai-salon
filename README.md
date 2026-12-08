# AI Salon

让 **ChatGPT 官方网页** 和 **Gemini 官方网页** 在保留各自原生 Web 对话风格的前提下，共享同一份本地话题与回合状态机，直接回应对方的具体论点，并由零工具隔离主持人推进到收敛（保留真实分歧）。

## 核心特性

- **多话题宪章与回合状态机**（SQLite WAL）：锁定目标、前提、阶段与轮次上限；每席同一时间最多一个在途回合；冻结不可变回合任务包，发布时原子提交消息、滚动摘要、游标与下一回合，绝不跳过思考期间的人类插话。
- **双通道严格隔离**：区分「公共讨论」与「仅给指挥官的 Meta 频道」，支持公开发言软撤回与替代。
- **持久化 MCP 网关**：基于隔离 MCPX OAuth + PKCE 与平台回调归属；持久化 OAuth 密钥，支持 Cloudflare Named Tunnel 固定公网地址（默认回退临时隧道）。
- **确定性 Chrome 桥接扩展**（`extension/`）：零依赖 Manifest V3 扩展，只连本机回环管理端口；新话题绑定空白聊天页并固定标签页，只发送固定触发语，按发送前基线节点采集严格新增的回复（保留 Markdown 链接与代码块）；遇到人机验证、登录过期或授权弹窗立刻停下转人工，绝不越权绕过。
- **本机单页控制台**（`admin_url/ui`）：仅监听 `127.0.0.1`，不暴露公网；支持建话题锁前提、一键启动自动流转、实时监控卡点、双通道插话、手动补录草稿，以及收口后显式批准执行范围。
- **无工具隔离主持人**：回合间通过禁用文件、Shell 与 MCP 工具的纯文本进程评估草稿与收敛状态，明确保留双方分歧，**收口后停在 `awaiting_approval`，绝不自动执行本地任务**。

## 快速上手

```sh
./salon start
./salon status        # 查看公网 MCP 地址 (url) 与本机管理地址 (admin_url)
./salon access-code   # 仅填到 MCPX OAuth 授权页
./salon admin-token   # 仅填到本机控制台 (admin_url/ui) 和 Chrome 扩展
```

详细操作说明见 [README.html](README.html)。

## 本地测试

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
node --test extension/bridge_core.test.mjs
```
