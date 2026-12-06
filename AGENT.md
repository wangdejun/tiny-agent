# tiny-agent 开发约定（给 Agent 看的，不含任何密钥）

## 项目
小型终端编程 Agent，Python 包，源码在 `src/tiny_agent/`。命令：`tiny-agent`、`tiny-agent-eval`。
核心几乎都在 `src/tiny_agent/cli.py`（约 2300 行）。**不要整个读它**：先 grep 分区标题或函数名，再用 `read_file` 的 `offset`/`limit` 读需要的范围。

## 代码地图（在 cli.py 里搜这些标题）
| 想改什么 | 搜索 |
| --- | --- |
| 终端界面、补全、状态栏、子 Agent 进度表 | `# ---------- 0.` |
| 工具的定义（给模型看的 schema） | `# ---------- 1.` |
| 权限确认、目录沙箱 | `# ---------- 2.` |
| 工具的实现（read/write/edit/glob/grep/bash） | `# ---------- 3.` |
| 记忆文件、TODO 清单 | `# ---------- 3.5` |
| 计划模式 | `# ---------- 3.6` |
| API 重试、用量统计、会话保存 | `# ---------- 3.7` |
| 配置、--setup、客户端初始化 | `# ---------- 3.8` |
| 流式调用（工具调用碎片拼接） | `# ---------- 4.` |
| 上下文压缩 | `# ---------- 5.` |
| Agent 主循环（主/子 Agent 共用） | `# ---------- 6.` |
| 子 Agent | `# ---------- 7.` |
| 命令行入口、交互主循环 | `# ---------- 8.` |
| Textual 全屏界面 | `# ---------- 9.` |

## 必须遵守
- **纯文本输出格式是契约**：`tiny-agent-eval` 靠 `[模型]` 标记和 `[用量] 累计 N 次请求，输入 X，输出 Y tokens` 这一行解析结果。改 `ui.usage` / `Streamer` 的纯文本分支时不能改这两处格式。
- 核心代码里所有输出都走 `ui.xxx()`，不要直接 `print`/`input`（全屏界面里后台线程直接打印会弄乱屏幕）。
- 工具出错时返回错误文本给模型，不要让程序崩溃。
- 任何新工具：在 `BASE_TOOLS` 写定义，写 `do_xxx`，在 `HANDLERS` 注册；只读工具加入 `READ_ONLY`；有副作用的先调用 `confirm()`。
- `tiny_agent.cli` 在**导入时**确定 `ROOT`（当前目录）和 `HOME_DIR`，所以测试必须先切目录再导入（见 `tests/_setup.py`）。
- API 客户端是懒加载的（`init_client()`），`client` 为 `None` 时才会创建；测试可以直接给 `m.client` 赋假对象。
- 不要在 `AGENT.md`、代码、测试里写入任何真实的 API key、私钥或账号信息。

## 测试
```bash
python tests/run_all.py      # 全部检查脚本，不调用真实 API
python tests/check_tools.py  # 单个脚本
```
改了哪块就至少跑对应的脚本：工具/压缩/重复检测 → `check_tools.py`；终端界面 → `check_terminal_ui.py`；全屏界面 → `check_tui.py`；配置/入口 → `check_config.py`；与 API 的交互 → `check_e2e.py`。提交前跑全部。

## 打包
```bash
python -m build              # 生成 dist/*.whl 和 *.tar.gz
```
版本号在 `src/tiny_agent/__init__.py` 和 `pyproject.toml` 两处，改版本时同时改。
