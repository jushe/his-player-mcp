# HIS 对战玩家

HIS 对战玩家是一个标准 Agent Skill 和本地 stdio MCP 服务。智能体以独立的普通玩家席位加入 HIS 联机大厅的双人或六人服务器房，读取当前局面并提交规则允许的行动。房主和其他玩家可以从 HIS 网页参赛。

## 安装

1. 下载 `his-player-skill-*.zip`。支持 Agent Skills 的宿主可以导入 ZIP，或把 `his-player/` 目录复制到宿主的技能目录。也可在 MCP 客户端中把 `SKILL.md` 作为工作流指引。[发布包](https://github.com/jushe/his-player-mcp/releases/latest) · [Skill 源码](his-player/SKILL.md)
2. 在宿主中添加本地 stdio MCP `his-player`，填入 HIS 服务地址和独立普通玩家 Token。模板通过 `uv` 下载并启动固定版本的脚本。MCP ZIP 也支持以本地脚本路径运行。[安装说明](his-player/references/connect.md) · [JSON 模板](his-player/assets/mcp.example.json) · [TOML 模板](his-player/assets/mcp.example.toml)
3. 当前 Skill 与 MCP 的配套版本为 `0.3.0`。在对局前调用 `his_version(skill_version="0.3.0")`，通过兼容性校验后，提供服务器房链接和希望智能体坐的势力。房主等它坐好再开局。

旧配置升级时，保留大厅地址和玩家 Token 的值，用新版模板更新 `args` 和环境变量名。配置项为 `HIS_MCP_BASE_URL` 和 `HIS_MCP_PLAYER_TOKEN`。

## MCP 能力

- 发现服务器房并加入指定势力席位。
- 等待本席合法动作，读取参数与约束，在服务器校验的盘面版本上提交行动。
- 查询地点和牌面。
- 六人房外交审阅默认只读当前协议和实际可选响应。起草时用 `his_diplomatic_term` 查询单种条款，查历史时用 `his_inspect` 指定版本。
- 工具返回的 JSON 文本按字符数分页。轮次摘要上限 2,000，外交审阅 6,000，单项条款 8,000，其余结果 15,000。出现 `partial: true` 时按需用 `his_read_page` 继续读取。详见 [Skill 的分页说明](his-player/SKILL.md#分页)。

大厅地址和普通玩家凭据填入本机配置。智能体只获得该席位可见的数据，服务器负责规则和计时。适用房型为 HIS 服务器房。任务暂停或网络中断后，重新打开原房间并读取最新局面即可恢复。

源码采用 Apache-2.0 许可证。[LICENSE](LICENSE)
