# tiny-agent

一个小型的终端编程 Agent：让大模型在循环里自己决定调用哪个工具（读写文件、搜索、执行命令、派生子 Agent），执行后把结果喂回模型，直到任务完成。思路与 Claude Code 一致，规模小到可以通读，适合学习和实验。默认对接 DeepSeek，任何 OpenAI 兼容的接口都可以使用。

> **状态：Alpha（0.1.1）。** 这是一个教学和实验性质的实现，不是生产级工具。使用前请先阅读下面的[安全须知](#安全须知)。

## 主要功能

- **工具**：读取（支持按行分页）、新建、精确编辑文件，按文件名和内容搜索，执行 shell 命令
- **权限**：写文件、改文件、执行命令前确认（改文件显示 diff，新建文件预览内容）；文件工具限定在启动目录内
- **上下文管理**：超过阈值自动压缩（先精简旧的大块工具输出，再总结）；重复调用检测；步数上限
- **子 Agent**：把调研类任务交给全新上下文的只读子 Agent，主对话只收到结论；多个子 Agent 并行
- **计划模式**：只读调研并提交计划，经你批准后才执行
- **记忆与会话**：`AGENT.md` 项目记忆；每轮自动存档，`--resume` 恢复
- **三种界面**：纯文本、终端（Markdown 渲染、补全、状态栏）、全屏（Textual）
- **可靠性**：API 限流、服务端错误、网络中断时自动退避重试；流式输出；用量统计
- **评测**：附带 `tiny-agent-eval`，用固定任务检验每次改动是变好还是变差

## 安装

需要 Python 3.10 或更高版本。

```bash
# 推荐：用 pipx 安装命令行工具（依赖隔离，不污染系统 Python）
pipx install tiny-cli-agent                      # 从 PyPI 安装
pipx install .                                   # 或在项目根目录从源码安装

# 也可以用 pip
pip install tiny-cli-agent

# 开发时用可编辑安装（改代码立即生效）
pip install -e ".[dev]"
```

安装后的命令名仍是 `tiny-agent`，PyPI 上的包名是 `tiny-cli-agent`。

升级：

```bash
pipx upgrade tiny-cli-agent
```

macOS 自带的 `python3` 可能低于 3.10（例如 3.9），此时用 `pipx install --python python3.12 tiny-cli-agent` 指定较新的解释器。

## 快速开始

```bash
tiny-agent --setup          # 配置 API key、接口地址、模型（保存到 ~/.tiny-agent/config.json）
cd 你的项目目录              # Agent 只能访问启动它时所在的目录
tiny-agent                  # 进入交互模式
tiny-agent '给 utils.py 里的函数补上类型注解'   # 一次性任务，做完退出
tiny-agent --tui            # 全屏界面
```

第一次使用建议在一个**空的测试目录**里试，不要直接在重要项目里运行。

## 命令行参数

| 参数             | 说明                                                                        |
| ---------------- | --------------------------------------------------------------------------- |
| `任务文字`       | 一次性任务，执行完退出；不给则进入交互模式                                  |
| `--plan`         | 以计划模式启动                                                              |
| `--resume [ID]`  | 恢复会话；不带 ID 恢复最近一次；若后面跟的不是已有的会话 ID，则当作任务文字 |
| `--tui`          | 全屏界面（Textual）                                                         |
| `--max-steps N`  | 主 Agent 每轮最多执行的步数，默认 30                                        |
| `--plain`        | 纯文本输出（输出被重定向时会自动启用）                                      |
| `--simple-input` | 不用 prompt_toolkit，改用普通输入                                           |
| `--yes`          | **自动批准所有确认**，包括执行命令。危险，只用于一次性临时目录和评测        |
| `--setup`        | 交互式配置                                                                  |
| `--show-config`  | 显示当前生效的配置及其来源（key 会被遮蔽）                                  |
| `--version`      | 显示版本                                                                    |

## 交互模式

| 命令        | 说明                                      |
| ----------- | ----------------------------------------- |
| `/plan`     | 在计划模式与执行模式之间切换              |
| `/sessions` | 列出最近的会话                            |
| `/usage`    | 查看累计用量                              |
| `/compact`  | 手动压缩上下文                            |
| `/memory`   | 查看已加载的记忆                          |
| `/todo`     | 查看任务清单                              |
| `/expand`   | 展开上一次工具输出的完整内容              |
| `/help`     | 显示命令和快捷键                          |
| `# 内容`    | 追加一条记忆到项目的 `AGENT.md`，立即生效 |
| `exit`      | 退出                                      |

终端界面：`Shift+Tab` 切换计划模式，`Alt+Enter` 或行尾反斜杠加回车换行，`/` 和 `@` 弹出补全，`Ctrl+C` 中断任务（空闲时连按两次退出）。

全屏界面（`--tui`）：`Enter` 发送，`Ctrl+J` 换行，`Tab` 补全，`↑` `↓` 翻历史，`Shift+Tab` 切换计划模式，`Ctrl+C` 随时中断，`Ctrl+L` 清屏，`Ctrl+Q` 退出；另有 `/copy`（复制上一条回复）和 `/export`（导出整个对话）。

## 配置

取值顺序：**环境变量 > 配置文件 > 默认值**。可用 `tiny-agent --show-config` 查看每一项实际取自哪里。

| 项目     | 环境变量                                   | 配置文件字段 | 默认值                     |
| -------- | ------------------------------------------ | ------------ | -------------------------- |
| API key  | `TINY_AGENT_API_KEY` 或 `DEEPSEEK_API_KEY` | `api_key`    | 无（必需）                 |
| 接口地址 | `TINY_AGENT_BASE_URL`                      | `base_url`   | `https://api.deepseek.com` |
| 模型     | `TINY_AGENT_MODEL` 或 `DEEPSEEK_MODEL`     | `model`      | `deepseek-flash`           |

其他环境变量：`TINY_AGENT_COMPACT_TOKENS`（触发压缩的阈值，默认 50000）、`TINY_AGENT_YES`（等同 `--yes`）、`TINY_AGENT_PLAIN`、`TINY_AGENT_SIMPLE_INPUT`。

**使用其他 OpenAI 兼容的服务**（包括本地的 Ollama、llama.cpp 等）：把接口地址和模型改成对应的值即可。"关闭思考模式"是 DeepSeek 的扩展参数，只有当接口地址包含 `deepseek` 时才会发送。模型名更新很快，请以服务商的文档为准。

配置文件 `~/.tiny-agent/config.json` 里的 API key 是**明文**存放的，文件权限设为仅本人可读写（Windows 上权限模型不同，请自行留意）。不要把它提交到 git 或分享给别人。

## 记忆文件

启动时会读取两个文件并拼进系统提示：

- `~/.tiny-agent/AGENT.md`：用户级，对所有项目生效（个人偏好）
- 当前目录下的 `AGENT.md`：项目级（命令、代码风格、目录约定）

适合写模型从代码里猜不出来、但每次都需要知道的内容。写得短而具体。**不要在里面放任何密钥。**

## 工具与权限

| 工具             | 作用                                                                | 需确认 |
| ---------------- | ------------------------------------------------------------------- | ------ |
| `read_file`      | 按行读取，`offset` / `limit` 分页，输出带行号，被截断时提示续读位置 | 否     |
| `glob`           | 按文件名查找                                                        | 否     |
| `grep`           | 正则搜索，`path` 可为目录或单个文件                                 | 否     |
| `write_file`     | 新建或覆盖文件（确认前给预览或 diff）                               | 是     |
| `edit_file`      | 精确字符串替换（要求匹配唯一）                                      | 是     |
| `run_bash`       | 执行 shell 命令，60 秒超时，不继承终端标准输入                      | 是     |
| `task`           | 派生只读子 Agent                                                    | 否     |
| `todo_write`     | 更新任务清单                                                        | 否     |
| `exit_plan_mode` | 提交计划待审批（仅计划模式）                                        | 审批   |

确认时输入 `y` 本次允许，`a` 本会话内对该工具一直允许，`n` 拒绝。

## 安全须知

请在使用前了解这些限制，它们大多是有意保持简单的结果：

1. **`run_bash` 不受目录沙箱限制。** 沙箱只约束文件类工具，shell 命令能做你的账户能做的一切。每条命令请看清再批准；"本会话总是允许"要慎用；`--yes` 会跳过所有确认。
2. **只读工具能读到工作目录里的任何文本文件**，包括 `.env` 等存放密钥的文件，内容会被发送给模型接口。不要在含有机密文件的目录里启动。
3. **提示注入**：文件内容和命令输出都会进入模型的上下文，恶意内容可能诱导模型执行危险操作。权限确认是最后一道防线。
4. **会话文件是明文**，保存在启动目录的 `.tiny-agent/`（含文件内容和命令输出），已在 `.gitignore` 里排除，请保持这样。
5. 目前**没有**命令白名单与黑名单、Hooks、检查点与撤销。修改文件前建议先提交 git。

## 数据存放位置

| 位置                                  | 内容                    |
| ------------------------------------- | ----------------------- |
| `~/.tiny-agent/config.json`           | API key、接口地址、模型 |
| `~/.tiny-agent/AGENT.md`              | 用户级记忆              |
| `<启动目录>/AGENT.md`                 | 项目级记忆              |
| `<启动目录>/.tiny-agent/sessions/`    | 会话存档                |
| `<启动目录>/.tiny-agent/history`      | 终端界面的输入历史      |
| `<启动目录>/.tiny-agent/transcripts/` | `/export` 导出的对话    |

## 评测

```bash
tiny-agent-eval --list                       # 列出内置的 6 个任务
tiny-agent-eval --repeat 3 --out base.json   # 每个任务跑 3 次并保存结果
tiny-agent-eval --compare base.json new.json # 对比两次结果
```

每个任务在全新的临时目录里用 `--yes` 无人值守运行，再用确定性的代码检查结果（并专门防作弊，比如改测试、越界改文件）。**评测会真实调用 API，产生费用**；LLM 有随机性，请每个任务至少跑 3 次再看通过率。

## 开发

```
src/tiny_agent/
    cli.py       核心：工具、权限、循环、压缩、会话、三种界面、入口（按注释分区组织）
    evals.py     评测脚本
tests/           检查脚本；用 python tests/run_all.py 或 pytest 运行
AGENT.md         给 Agent 自己看的开发约定和代码地图
```

```bash
pip install -e ".[dev]"
python tests/run_all.py     # 运行全部检查（不会调用真实 API）
pytest                      # 或者用 pytest
python -m build             # 构建 wheel 和 sdist 到 dist/
```

测试里有一套端到端检查：用真实的 `openai` SDK 对接本地模拟的 OpenAI 兼容服务器，验证流式解析、工具调用碎片拼接、限流重试和错误提示。

## 已知限制

- 单个 `cli.py` 文件较大（约 2300 行），后续计划拆成模块
- `run_bash` 超时固定 60 秒，没有后台长任务支持；Ctrl+C 不能立即终止正在执行的命令
- 上下文压缩的摘要质量没有专门评测过
- 只在 macOS/Linux 风格的环境里测试过，Windows 未实测
- 开发和测试主要使用的是 Python 3.12；依赖库只测过最新版本

## 许可证

本项目使用 [MIT 许可证](https://github.com/wangdejun/tiny-agent/blob/main/LICENSE)。
