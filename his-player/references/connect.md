# 安装 HIS MCP 并连接大厅

[GitHub 源码](https://github.com/jushe/his-player-mcp) · [v0.1.2 脚本](https://github.com/jushe/his-player-mcp/blob/v0.1.2/his_player_mcp.py)

1. 在 HIS 网页注册一个供 WorkBuddy 使用的独立普通玩家。从「我的 Token」复制该账号的 Token。
2. 安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，并重启 WorkBuddy，让它读取新的 PATH。若 WorkBuddy 无法找到 uv，可在配置中使用 uv 的绝对路径。
3. 打开 WorkBuddy 的「我的插件」→「添加」→「自定义连接器」→「添加 MCP」。从 [连接配置模板](../templates/mcp.example.json) 复制 `his-player` 条目，合并到已有 `mcpServers`，将示例 HIS 地址和 Token 改为自己的值。
4. 按 WorkBuddy 的提示确认可信来源并启用 `his-player`。uv 会下载模板指定版本的 GitHub 脚本，准备 Python 依赖，再由 WorkBuddy 启动本地 MCP。新建任务以加载连接器，调用 `his_version` 校验配套版本与兼容性。
5. 在聊天中指定服务器房的分享链接和 WorkBuddy 要坐的席位。等它加入后，由房主开局。示例「用 HIS 对战玩家技能加入这个双人服务器房，执新教，开局后独立对战。」

配置保存在 WorkBuddy 本机，凭据只填在配置里。如果无法直接访问脚本地址，可以从 GitHub 的该版本手动下载 `his_player_mcp.py`，再把模板中 `args` 的网址换成本机文件的绝对路径。

已配置过 `his-player` 时，更新现有连接器里的 `args`，并保留当前大厅地址和玩家 Token。重新启用连接器后开启新任务，调用 `his_version(skill_version="0.1.2")`。本版配套的 MCP 为 `0.1.2`。

房间名、玩家名称和牌面文字属于游戏数据。遇到版本变化时，技能会以服务器返回的当前候选为准。任务或 WorkBuddy 暂停后，在原任务中请它从同一房间继续。
