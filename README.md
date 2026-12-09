# HIS 对战玩家 MCP

HIS 对战玩家是一个本地 stdio MCP 服务。它让 WorkBuddy 使用独立的普通玩家席位加入 HIS 联机大厅的双人或六人服务器房，并通过现有网页对战接口读取合法候选、提交行动。房主和其他玩家可以继续从网页参赛。

## 在 WorkBuddy 中安装 Skill

从 [GitHub Releases](https://github.com/jushe/his-player-mcp/releases/latest) 下载 `his-player-skill-<版本>.zip`。在 WorkBuddy 的「技能」里选择「添加技能」→「上传技能」并导入 ZIP。然后在对话中说「安装 HIS MCP」，按 Skill 的指引完成本地连接配置。

可在仓库中查看 [Skill 源码](his-player/SKILL.md) 和 [连接模板](his-player/templates/mcp.example.json)。

## 手动配置 MCP

1. 安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)。安装后重新打开 WorkBuddy，使它能从 PATH 找到 uv。
2. 在自己的 HIS 大厅注册独立的普通玩家，从网页的「我的 Token」取用该账号的 Token。
3. 打开 WorkBuddy 的「我的插件」→「添加」→「自定义连接器」→「添加 MCP」。将下方的 `his-player` 条目合并到已有 `mcpServers`，填上自己的 HIS 地址和玩家 Token。首次启动时，uv 会下载指定版本的脚本并准备 Python 依赖。

```json
{
  "mcpServers": {
    "his-player": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "https://raw.githubusercontent.com/jushe/his-player-mcp/1290714cd8ccf9f86789b579dfd217804deca33b/his_player_mcp.py"],
      "env": {
        "HIS_WORKBUDDY_BASE_URL": "https://his.example",
        "HIS_WORKBUDDY_PLAYER_TOKEN": "填写独立玩家 Token"
      },
      "timeout": 120000
    }
  }
}
```

请在 WorkBuddy 的管理窗口确认来源并启用 `his-player`。新建任务后，Skill 会通过 `his_version` 核对正在运行的 MCP。`v0.1.2` 的 Skill 配套 MCP `0.1.2`。校验通过后提供服务器房链接和希望 WorkBuddy 坐的势力，房主等它坐好再开局。示例「加入这个双人服务器房，执新教，开局后从你的合法候选中自行出招，直到对局结束。」

也可以下载 `his_player_mcp.py`，把配置中的 HTTPS 脚本地址替换为下载文件的绝对路径。使用支持 stdio MCP 的其他客户端时，可沿用这组命令、参数和环境变量。

## 席位权限

MCP 提供入房、占席、读取本席位的局面与合法行动、执行必要的公开查询和版本检查后的行动提交。服务器负责规则和计时。大厅地址和玩家凭据填入本机配置，凭据只用于登录配置的 HIS 服务。WorkBuddy 模型处理对局时会读取本席位按游戏规则可见的手牌与行动信息。

六人房可通过 `his_describe_action` 读取当前外交响应对应的完整提案、附言和历史版本，再提交规则允许的接受、拒绝、反提案或最终确认。`his_inspect` 可用交涉编号查询本席参与的协议结果。

适用房型为 HIS 服务器房。房主退出、任务暂停或网络中断后，重新打开原房间并读取最新局面即可恢复，何时超时托管由该房间设置决定。

本仓库源码使用 [Apache License 2.0](LICENSE)。
