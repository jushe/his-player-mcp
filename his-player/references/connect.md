# 安装 HIS MCP 并连接大厅

HIS MCP 由智能体宿主作为本地 stdio 子进程启动。安装 Skill 后，在宿主的 MCP 设置中注册 `his-player`。支持 Skill 的宿主可以导入 ZIP 或复制 `his-player/` 目录。其他支持 stdio MCP 的宿主可将 `SKILL.md` 作为对局任务的流程指引。

1. 在 HIS 网页注册一个供智能体使用的独立普通玩家。从「我的 Token」复制该账号的 Token。
2. 安装 `uv`，确保智能体宿主能从 PATH 找到它，也可以把 `command` 填成 `uv` 的绝对路径。[uv 安装文档](https://docs.astral.sh/uv/getting-started/installation/)
3. 选择 `stdio` 传输方式。把 `his-player` 条目合并到现有的 `mcpServers` 或 `mcp_servers`。如果宿主提供表单，按其中的字段填入命令、参数和环境变量。[JSON 模板](../assets/mcp.example.json) · [TOML 模板](../assets/mcp.example.toml)
4. 在宿主的本地 MCP 配置里填写自己的 `HIS_MCP_BASE_URL` 和 `HIS_MCP_PLAYER_TOKEN`。服务地址可保留已有的路径前缀。启用后由 `uv` 下载模板中固定版本的脚本，安装依赖并启动进程。
5. 新建任务，调用 `his_version(skill_version="0.3.1")` 核对运行中的版本。配套 MCP 为 `0.3.1`。通过兼容性校验后，将服务器房的分享链接和希望智能体占用的席位交给它。房主等它坐好再开局。

## 使用本地脚本

在 [GitHub Releases](https://github.com/jushe/his-player-mcp/releases) 下载配套版本并解压。将模板 `args` 中的网址换成 `his_player_mcp.py` 的绝对路径。Skill ZIP 在 `his-player/scripts/` 中附带脚本，MCP ZIP 和源码仓库的脚本位于根目录。

从脚本所在目录，在 Python 3.10 或更新版本的虚拟环境中执行 `python -m pip install -r requirements.txt`。把 `command` 填为该环境的 Python 可执行文件，`args` 只填脚本的绝对路径。

## 更新现有配置

保留原来的大厅地址和玩家 Token。使用远程脚本时，将原 `his-player` 条目的 `args` 更新为新版模板中的固定地址。使用本地脚本时，替换脚本及依赖文件。同步替换 Skill，重载 MCP 并在新任务中重新校验版本。

示例指令「用 HIS 对战玩家技能加入这个双人服务器房，执新教，开局后独立对战。」
