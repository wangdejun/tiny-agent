"""
tiny-agent：一个小型终端编程 Agent（DeepSeek / OpenAI 兼容接口）。

让模型在循环里自己决定调用哪个工具（读写文件、搜索、执行命令、子 Agent），
执行后把结果喂回模型，直到任务完成。围绕这个循环做了权限确认、目录沙箱、
上下文压缩、会话保存、记忆文件、计划模式、三种界面（纯文本 / 终端 / 全屏）等工程。

用法见 README.md；开发约定和代码地图见 AGENT.md。
本文件按注释分区组织（搜索 "# ---------- " 可以看到所有分区）。
"""
import argparse
import asyncio
import concurrent.futures
import contextlib
import difflib
import glob as globlib
import itertools
import json
import os
import re
import random
import subprocess
import sys
import threading
import time
from datetime import datetime
from io import StringIO

from openai import APIConnectionError, APIStatusError, OpenAI, RateLimitError

from . import __version__

try:
    from rich.console import Console, Group
    from rich.live import Live
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.syntax import Syntax
    from rich.table import Table
    from rich import box
    from rich.spinner import Spinner
    from rich.text import Text

    RICH_OK = True
except ImportError:  # 没装 rich 也能运行，只是用纯文本界面
    RICH_OK = False

try:
    import readline  # noqa: F401  让 input() 支持方向键和历史记录（Windows 没有这个模块）

    HAVE_READLINE = True
except ImportError:
    HAVE_READLINE = False

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.history import FileHistory, InMemoryHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.styles import Style

    PT_OK = True
except ImportError:  # 没装 prompt_toolkit 就用普通的 input()
    PT_OK = False

try:
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.message import Message
    from textual.screen import ModalScreen
    from textual.widgets import Button, Footer, Header, Input, Label, Static, TextArea

    TEXTUAL_OK = True
except ImportError:  # 没装 textual 只是不能用 --tui
    TEXTUAL_OK = False

HOME_DIR = os.path.join(os.path.expanduser("~"), ".tiny-agent")  # 用户级目录：配置、用户级记忆
CONFIG_PATH = os.path.join(HOME_DIR, "config.json")
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
client = None  # API 客户端：由 init_client() 在 main() 里创建，这样 --help / --version 不需要 key
MODEL = os.environ.get("TINY_AGENT_MODEL") or os.environ.get("DEEPSEEK_MODEL") or DEFAULT_MODEL
COMPACT_TOKENS = int(os.environ.get("TINY_AGENT_COMPACT_TOKENS") or os.environ.get("COMPACT_TOKENS") or 50000)
KEEP_LAST = 6
MAX_STEPS = 30
SUB_MAX_STEPS = 15
NO_THINK = {"thinking": {"type": "disabled"}}
MAX_RETRIES = 5
CANCEL = threading.Event()  # 全屏界面里，核心跑在后台线程，没法靠 KeyboardInterrupt 中断，改用取消标志


class Interrupted(Exception):
    """用户中断了当前任务（由取消标志触发）。"""
AUTO_YES = os.environ.get("TINY_AGENT_YES") == "1"  # 也可由 --yes 打开

ROOT = os.path.realpath(os.getcwd())

SYSTEM = f"""你是一个编程助手，工作目录是 {ROOT}。
原则：
- 先用 glob / grep 定位，再用 read_file 读取相关文件，不要盲目读大量文件。
- 大文件不要整个读：先 grep 找位置（例如 grep '^(def|class) ' 看结构），再用 offset / limit 读取需要的行范围；
  read_file 输出末尾会提示还剩多少行。同一个文件、同一个范围不要重复读取。
- 修改已有文件优先用 edit_file（精确替换），只有新建文件才用 write_file。
- 改完代码后，用 run_bash 运行测试或脚本来验证，根据报错继续修正。
- 如果需要"弄清某个模块怎么工作""找出某个用法的所有位置"这类需要读很多文件的调研，
  用 task 工具交给子 Agent，它只会返回结论，能避免你的上下文被大量文件内容占满。
  多个互不依赖的调研，请在同一轮里同时发起多个 task，它们会并行执行。
- 任务需要 3 步以上时，先用 todo_write 列出清单，之后每完成一项就更新状态；
  同一时间只能有一项 in_progress。简单任务不需要清单。
- 用户要求你"记住"某个约定时，用 edit_file / write_file 把它追加到工作目录的 AGENT.md。
- 完成后简要汇报做了什么。"""

SUB_SYSTEM = f"""你是一个调研子 Agent，工作目录是 {ROOT}。你只有只读工具（glob / grep / read_file）。
你看不到之前的对话，只根据收到的任务描述工作。
读大文件请先 grep 定位，再用 offset / limit 分段读取，不要重复读同一段。
完成调研后，直接给出精炼的结论：关键文件路径和行号、核心逻辑的要点，
不要粘贴大段原文，控制在 300 字以内。"""


# ---------- 0. 终端界面（rich + prompt_toolkit；不可用或非终端时退回纯文本） ----------
SLASH_COMMANDS = {
    "/plan": "切换计划模式（只读调研，批准后才执行）",
    "/sessions": "列出最近的会话",
    "/usage": "查看用量",
    "/compact": "手动压缩上下文",
    "/memory": "查看已加载的记忆",
    "/todo": "查看任务清单",
    "/expand": "展开上一次工具输出的完整内容",
    "/help": "显示命令和快捷键",
}
KEY_HINTS = [
    ("Shift+Tab", "切换计划模式"),
    ("Alt+Enter / 行尾 \\ + 回车", "换行（也可直接粘贴多行）"),
    ("@路径", "引用文件，Tab 补全"),
    ("/", "弹出命令补全"),
    ("Ctrl+C", "中断当前任务；在提示符处连按两次退出"),
    ("Ctrl+D", "退出"),
]


def context_meter(width=8):
    """上下文用量条：最近一次请求的 prompt_tokens 占压缩阈值的比例。"""
    used = STATE["tokens"]
    if not used:
        return "▯" * width, None
    pct = min(100, int(100 * used / max(1, COMPACT_TOKENS)))
    filled = round(width * pct / 100)
    return "▮" * filled + "▯" * (width - filled), pct


def git_info():
    """返回形如 main（3 处未提交改动）的字符串；不是 git 仓库或出错返回空串。"""
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT,
                           capture_output=True, text=True, timeout=2)
        if r.returncode != 0:
            return ""
        s = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                           capture_output=True, text=True, timeout=2)
        n = len([x for x in s.stdout.splitlines() if x.strip()])
        return r.stdout.strip() + (f"（{n} 处未提交改动）" if n else "（干净）")
    except Exception:
        return ""


def summarize_args(name, a):
    """把工具参数压缩成一行摘要，例如 grep(add in src)。"""
    if name == "todo_write":
        todos = a.get("todos")
        return f"{len(todos) if isinstance(todos, list) else 0} 项"
    if name == "exit_plan_mode":
        return "提交计划"
    key = {"read_file": "path", "write_file": "path", "edit_file": "path", "glob": "pattern",
           "grep": "pattern", "run_bash": "command", "task": "prompt"}.get(name)
    if key and key in a:
        s = str(a[key]).replace("\n", " ")
        s = s[:80] + ("…" if len(s) > 80 else "")
        if name == "grep" and a.get("path"):
            s += f" in {a['path']}"
        if name == "read_file" and a.get("offset"):
            s += f" (第 {a['offset']} 行起)"
        return s
    return json.dumps(a, ensure_ascii=False)[:80]


def complete_paths(prefix, limit=40):
    """@ 后面的路径补全：只列工作目录内的，跳过 .git 等目录，目录排在前面。"""
    d, base = os.path.split(prefix)
    try:
        folder = safe_path(d or ".")
        names = os.listdir(folder)
    except (ValueError, OSError):
        return []
    out = []
    for name in names:
        if name in SKIP_DIRS or (name.startswith(".") and not base.startswith(".")):
            continue
        if name.startswith(base):
            rel = os.path.join(d, name) if d else name
            out.append(rel + ("/" if os.path.isdir(os.path.join(folder, name)) else ""))
    out.sort(key=lambda p: (not p.endswith("/"), p))
    return out[:limit]


if PT_OK:

    class InputCompleter(Completer):
        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            if text.startswith("/") and " " not in text and "\n" not in text:
                for cmd, desc in SLASH_COMMANDS.items():
                    if cmd.startswith(text):
                        yield Completion(cmd, start_position=-len(text), display_meta=desc)
                return
            word = document.get_word_before_cursor(WORD=True)
            if word.startswith("@"):
                for path in complete_paths(word[1:]):
                    yield Completion("@" + path, start_position=-len(word))

    PT_STYLE = Style.from_dict({
        "prompt": "ansigreen bold",
        "prompt.plan": "ansicyan bold",
        "bottom-toolbar": "noreverse bg:ansibrightblack ansiwhite",
        "tb.normal": "noreverse bg:ansigreen ansiblack bold",
        "tb.plan": "noreverse bg:ansicyan ansiblack bold",
        "tb.dim": "noreverse bg:ansibrightblack ansigray",
    })

    def toolbar():
        bar, pct = context_meter()
        plan = STATE["mode"] == "plan"
        ctx = f" 上下文 {bar} {pct}% " if pct is not None else f" 上下文 {bar} "
        return [
            ("class:tb.plan" if plan else "class:tb.normal", " 计划模式 " if plan else " 执行模式 "),
            ("", f" {MODEL} "),
            ("", ctx),
            ("class:tb.dim", " Shift+Tab 切换计划 · Alt+Enter 换行 · @ 文件 · / 命令 "),
        ]

    def build_prompt_session(input=None, output=None):
        kb = KeyBindings()

        @kb.add("enter")
        def _(event):
            buf = event.current_buffer
            if buf.document.text_before_cursor.endswith("\\"):  # 行尾反斜杠 + 回车 = 换行
                buf.delete_before_cursor(1)
                buf.insert_text("\n")
            else:
                buf.validate_and_handle()

        @kb.add("escape", "enter")  # Alt+Enter
        @kb.add("c-j")
        def _(event):
            event.current_buffer.insert_text("\n")

        @kb.add("s-tab")  # Shift+Tab：随时切换计划模式，状态栏和提示符立即刷新
        def _(event):
            STATE["mode"] = "normal" if STATE["mode"] == "plan" else "plan"
            event.app.invalidate()

        try:
            hist_dir = os.path.join(ROOT, ".tiny-agent")
            os.makedirs(hist_dir, exist_ok=True)
            history = FileHistory(os.path.join(hist_dir, "history"))
        except OSError:
            history = InMemoryHistory()

        def message():
            if STATE["mode"] == "plan":
                return [("class:prompt.plan", "[plan] ❯ ")]
            return [("class:prompt", "❯ ")]

        return PromptSession(
            message=message,
            multiline=False,
            key_bindings=kb,
            history=history,
            auto_suggest=AutoSuggestFromHistory(),
            completer=InputCompleter(),
            complete_while_typing=True,
            bottom_toolbar=toolbar,
            prompt_continuation=lambda width, line_number, wrap_count: "  · ",
            style=PT_STYLE,
            input=input,
            output=output,
        )


class Streamer:
    """一次流式输出的显示句柄。

    plain 模式：逐字打印，格式与 v6 相同。
    rich 模式：先显示转圈；收到文字后，已经写完的段落按 Markdown 永久打印到终端历史里，
    只有"正在写的这一段"放在底部的刷新区（Live）。这样即使回复很长，也不会因为
    刷新区高过屏幕而错乱，退出后内容仍留在终端里可以上翻和复制。
    """

    def __init__(self, ui, show):
        self.ui, self.show = ui, show
        self.buf, self.started, self.status, self.live = "", False, None, None
        if show and ui.rich:
            self.status = ui.console.status("[dim]思考中…[/]", spinner="dots")
            self.status.start()

    def _stop_status(self):
        if self.status:
            self.status.stop()
            self.status = None

    def activity(self):
        """收到任何内容（包括工具调用碎片）时调用：停止转圈。"""
        self._stop_status()

    def _commit_complete_blocks(self):
        pos = 0
        while True:
            k = self.buf.find("\n\n", pos)
            if k == -1:
                return
            if self.buf[:k].count("```") % 2 == 0:  # 不在代码块中间，才能安全切分
                block, self.buf = self.buf[:k], self.buf[k + 2:].lstrip("\n")
                if block.strip():
                    self.ui.console.print(Markdown(block))
                pos = 0
            else:
                pos = k + 2  # 代码块里的空行不切

    def text(self, delta):
        if not self.show:
            return
        if not self.ui.rich:
            if not self.started:
                print("\n[模型] ", end="")
                self.started = True
            print(delta, end="", flush=True)
            return
        self._stop_status()
        if not self.started:
            self.started = True
            self.ui.console.print()
        self.buf += delta
        self._commit_complete_blocks()
        if self.live is None:
            self.live = Live(console=self.ui.console, refresh_per_second=10, vertical_overflow="visible")
            self.live.start()
        self.live.update(Markdown(self.buf) if self.buf.strip() else Text(""))

    def close(self):
        self._stop_status()
        if self.ui.rich:
            if self.live:
                self.live.update(Markdown(self.buf) if self.buf.strip() else Text(""))
                self.live.stop()
                self.live = None
        elif self.started:
            print()


class SubBoard:
    """并行子 Agent 的实时进度表（仅 rich 模式）。

    子 Agent 在不同线程里同时运行。如果让它们各自往终端打印，输出会交错成一团，
    所以统一把进度汇总成一张表，由 Live 定时刷新；全部结束后表格定格留在终端里。
    """

    def __init__(self, ui):
        self.ui, self.rows, self.live, self.active = ui, {}, None, 0
        self.lock = threading.RLock()  # 可重入：Live.stop() 会回调 _render，而它也要拿锁

    def _render(self):
        table = Table(box=box.SIMPLE_HEAD, header_style="bold magenta", expand=False, pad_edge=False)
        table.add_column("子Agent")
        table.add_column("任务", max_width=30, no_wrap=True, overflow="ellipsis")
        table.add_column("状态", max_width=46, no_wrap=True, overflow="ellipsis")
        table.add_column("用时", justify="right")
        with self.lock:
            rows = sorted((n, dict(r)) for n, r in self.rows.items())
        now = time.time()
        for n, r in rows:
            secs = (r["t1"] or now) - r["t0"]
            if r["done"]:
                status = Text(r["last"], style="green")
            else:
                status = Spinner("dots", text=Text(" " + r["last"], style="dim"), style="magenta")
            table.add_row(Text(f"#{n}", style="magenta"), Text(r["prompt"].replace("\n", " ")), status,
                          Text(f"{secs:.0f}s"))
        return table

    def start(self, n, prompt):
        with self.lock:
            if self.live is None:
                self.rows = {}
                self.live = Live(get_renderable=self._render, console=self.ui.console,
                                 refresh_per_second=8, transient=False)
                self.live.start()
            self.rows[n] = {"prompt": prompt, "last": "启动中", "t0": time.time(), "t1": None, "done": False}
            self.active += 1

    def update(self, n, text):
        with self.lock:
            if n in self.rows:
                self.rows[n]["last"] = text

    def finish(self, n, n_msgs, n_chars):
        with self.lock:
            r = self.rows.get(n)
            if r:
                r.update(done=True, t1=time.time(), last=f"完成：内部 {n_msgs} 条消息 → 返回 {n_chars} 字")
            self.active -= 1
            if self.active <= 0 and self.live:
                self.live.stop()
                self.live = None
                self.active = 0


class UI:
    def __init__(self):
        self.rich = RICH_OK and sys.stdout.isatty() and not os.environ.get("TINY_AGENT_PLAIN")
        self.use_pt = not os.environ.get("TINY_AGENT_SIMPLE_INPUT")
        self.console = Console(highlight=False) if RICH_OK else None
        self.board = SubBoard(self) if RICH_OK else None
        self.last_output = None  # 最近一次工具输出，供 /expand 使用
        self._busy_secs = 0.0
        self._pt = None

    # --- 基础提示 ---
    def notice(self, msg):
        if self.rich:
            self.console.print(Text(msg, style="dim"))
        else:
            print(f"\n{msg}")

    def warn(self, msg):
        if self.rich:
            self.console.print(Text(msg, style="yellow"))
        else:
            print(f"\n{msg}")

    def ask(self, prompt):
        if self.rich:
            return self.console.input(Text(prompt + " ", style="bold"))
        return input(prompt + " ")

    def prompt(self, plan_mode):
        """简易输入（没有 prompt_toolkit 时使用）。"""
        label = "[plan] ❯ " if plan_mode else "❯ "
        if not self.rich:
            return input("\n[plan] > " if plan_mode else "\n> ")
        print()
        color = "36" if plan_mode else "32"
        if HAVE_READLINE:  # \001 \002 告诉 readline 这段是不占宽度的颜色码，否则按方向键会错位
            return input(f"\001\033[1;{color}m\002{label}\001\033[0m\002")
        return self.console.input(Text(label, style="bold cyan" if plan_mode else "bold green"))

    def read_input(self, plan_mode):
        """主输入入口：有 prompt_toolkit 且在终端里就用增强输入，否则退回简易输入。"""
        if self.rich and self.use_pt and PT_OK and sys.stdin.isatty():
            if self._pt is None:
                self._pt = build_prompt_session()
            self.console.print()
            return self._pt.prompt()
        return self.prompt(plan_mode)

    def bell(self):
        if self.rich:
            sys.stdout.write("\a")
            sys.stdout.flush()

    @contextlib.contextmanager
    def busy(self, label):
        """长时间操作期间显示转圈，并记录耗时。不要在需要用户输入的操作里使用。"""
        t0 = time.time()
        st = self.console.status(f"[dim]{label}[/]", spinner="dots") if self.rich else None
        if st:
            st.start()
        try:
            yield
        finally:
            if st:
                st.stop()
            self._busy_secs = time.time() - t0

    # --- 模型输出与工具 ---
    def stream(self, show):
        return Streamer(self, show)

    def tool_call(self, tag, name, args):
        if not self.rich:
            print(f"\n{tag} {name}({json.dumps(args, ensure_ascii=False)[:150]})")
            return
        summary = summarize_args(name, args)
        if tag.startswith("["):  # 主 Agent
            self.console.print(Text.assemble(("● ", "bold cyan"), (name, "bold"), (f"({summary})", "dim")))
        else:  # 子 Agent，tag 形如 "  │ 子Agent#1"：只更新进度表，不单独打印
            m = re.search(r"#(\d+)", tag)
            if m:
                self.board.update(int(m.group(1)), f"{name}({summary})")

    def tool_result(self, tag, name, out):
        if not self.rich or not tag.startswith("[") or name in ("task", "todo_write"):
            return  # 子 Agent 的中间结果不预览，避免刷屏
        self.last_output = (name, out)
        lines = out.strip().splitlines() or ["(无输出)"]
        limit = 1 if name in ("write_file", "edit_file") else 3
        style = "red" if out.startswith(("错误", "工具执行出错")) else "dim"
        suffix = f"  ({self._busy_secs:.1f}s)" if self._busy_secs >= 1 else ""
        self._busy_secs = 0.0
        for i, line in enumerate(lines[:limit]):
            self.console.print(Text(("  ⎿ " if i == 0 else "    ") + line[:110] + (suffix if i == 0 else ""),
                                    style=style))
        if len(lines) > limit:
            self.console.print(Text(f"    … 还有 {len(lines) - limit} 行（/expand 查看全部）", style="dim"))

    def expand(self):
        if not self.last_output:
            return self.notice("(还没有可展开的工具输出；纯文本模式不显示工具输出)")
        name, out = self.last_output
        lines = out.splitlines()
        shown = "\n".join(lines[:300]) + (f"\n… 还有 {len(lines) - 300} 行未显示" if len(lines) > 300 else "")
        self.console.print(Panel(Text(shown), title=f"上一次工具输出 · {name}", border_style="dim"))

    # --- 确认与计划 ---
    def confirm_prompt(self, tool_name, detail, body=None, lang="text"):
        if not self.rich:
            extra = "\n" + body if body else ""
            return input(
                f"\n[需要确认] {tool_name}\n{detail}{extra}\n允许？(y=是 / a=本次会话总是允许该工具 / n=拒绝) "
            ).strip().lower()
        parts = [Text(detail)]
        if body:
            if lang.startswith("path:"):  # 按文件名猜语法，如 .py 用 Python 高亮
                lang = Syntax.guess_lexer(lang[5:], body)
            parts.append(Syntax(body, lang, theme="ansi_dark", word_wrap=True))
        self.console.print(Panel(Group(*parts), title=f"[bold yellow]需要确认 · {tool_name}[/]",
                                 border_style="yellow", expand=False))
        return self.ask("允许？(y=是 / a=本会话总是允许 / n=拒绝)").strip().lower()

    def plan_review(self, plan):
        if not self.rich:
            print("\n" + "=" * 50 + "\n[计划待审批]\n" + plan + "\n" + "=" * 50)
            return
        self.console.print(Panel(Markdown(plan), title="[bold cyan]计划待审批[/]", border_style="cyan"))

    # --- 清单、子 Agent、用量、列表 ---
    def todos(self, todos):
        if not self.rich:
            print("\n[任务清单]\n" + render_todos())
            return
        body = Text()
        styles = {"completed": ("☑", "green dim"), "in_progress": ("◐", "bold yellow"), "pending": ("☐", "")}
        for i, item in enumerate(todos):
            if i:
                body.append("\n")
            icon, style = styles[item["status"]]
            body.append(f"{icon} {item['content']}", style=style)
        self.console.print(Panel(body, title="任务清单", border_style="dim", expand=False))

    def sub_start(self, n, prompt):
        if self.rich:
            self.board.start(n, prompt)
        else:
            print(f"\n  ┌ 子Agent#{n} 启动：{prompt[:80]}")

    def sub_end(self, n, n_msgs, n_chars):
        if self.rich:
            self.board.finish(n, n_msgs, n_chars)
        else:
            print(f"\n  └ 子Agent#{n} 完成：内部 {n_msgs} 条消息 -> 只返回 {n_chars} 字")

    def usage(self, u, secs=None, turn=None):
        if self.rich:
            line = f"用量 · {u['requests']} 次请求 · 输入 {u['prompt']} · 输出 {u['completion']} tokens（累计）"
            if turn is not None:
                line = (f"用量 · 本轮 {turn['requests']} 次请求 · 输入 {turn['prompt']} · 输出 {turn['completion']}"
                        + (f" · {secs:.1f}s" if secs is not None else "")
                        + f"  |  累计 {u['requests']} 次请求 · 输入 {u['prompt']} · 输出 {u['completion']}")
            elif secs is not None:
                line += f" · 本轮 {secs:.1f}s"
            self.console.print(Text(line, style="dim"))
        else:  # 评测脚本靠这一行的格式解析用量，不要改
            print(f"\n[用量] 累计 {u['requests']} 次请求，输入 {u['prompt']}，输出 {u['completion']} tokens")

    def banner(self, root, model, memory_files, session_id, mode, git=""):
        mem = ", ".join(memory_files) if memory_files else "无（可输入 # 内容 创建 AGENT.md）"
        if not self.rich:
            print(f"交互模式（工作目录 {root}）")
            print(f"已加载记忆文件：{mem}")
            print("命令：/plan  /sessions  /usage  /compact  /memory  /todo  # 记忆内容  exit")
            if mode == "plan":
                print("当前为【计划模式】：只读调研，提交计划并经你批准后才会执行。")
            return
        body = Text()
        rows = [("工作目录", root), ("模型", model)]
        if git:
            rows.append(("git", git))
        rows += [("记忆文件", mem), ("会话", session_id)]
        for label, value in rows:
            body.append(f"{label:<6}", style="dim")
            body.append(f"{value}\n")
        if PT_OK and self.use_pt:
            body.append("\nShift+Tab 切换计划模式 · Alt+Enter 换行 · @ 引用文件 · / 命令 · /help 帮助", style="dim")
        else:
            body.append("\n/help 查看命令（安装 prompt_toolkit 可启用补全、状态栏和多行输入）", style="dim")
        self.console.print(Panel(body, title="[bold]tiny-agent[/]", border_style="blue"))
        if mode == "plan":
            self.console.print(Text("计划模式：只读调研，提交计划并经你批准后才会执行。", style="cyan"))

    def help(self):
        if not self.rich:
            for cmd, desc in SLASH_COMMANDS.items():
                print(f"{cmd:<10}{desc}")
            print("# 内容     追加一条记忆到 AGENT.md")
            return
        table = Table(box=None, show_header=False, pad_edge=False)
        table.add_column(style="bold")
        table.add_column()
        for cmd, desc in SLASH_COMMANDS.items():
            table.add_row(Text(cmd), Text(desc))
        table.add_row(Text("# 内容"), Text("追加一条记忆到 AGENT.md，立即生效"))
        table.add_row(Text(""), Text(""))
        for key, desc in KEY_HINTS:
            table.add_row(Text(key, style="cyan"), Text(desc))
        self.console.print(Panel(table, title="帮助", border_style="dim", expand=False))

    def sessions(self, items):
        if not items:
            return self.notice("(没有会话)")
        if not self.rich:
            for s in items:
                print(f"{s['id']}  {s['saved_at']}  {len(s['messages'])}条  {s['title']}")
            return
        table = Table(box=None, header_style="bold")
        for col, right in (("ID", False), ("时间", False), ("消息", True), ("标题", False)):
            table.add_column(col, justify="right" if right else "left")
        for s in items:
            table.add_row(Text(s["id"]), Text(s["saved_at"]), Text(str(len(s["messages"]))), Text(s["title"]))
        self.console.print(table)

    def memory(self, text):
        if not text:
            return self.notice("(没有记忆文件)")
        if self.rich:
            self.console.print(Panel(Markdown(text), title="记忆", border_style="dim"))
        else:
            print(text)


ui = UI()


# ---------- 1. 工具定义 ----------
S = {"type": "string"}


def tool(name, desc, props, required):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }


BASE_TOOLS = [
    tool(
        "read_file",
        "读取文本文件。每行前面有行号和制表符，它们不是文件内容，使用 edit_file 时不要把行号带进 old_string。"
        "默认从第 1 行读起，最多 500 行。大文件请用 offset / limit 分段读取；"
        "输出末尾会告诉你还剩多少行以及下一次该用的 offset。不要整文件反复读取，"
        "先用 grep 找到相关位置（例如 grep 模式 ^(def|class) 可以看出文件结构）。",
        {
            "path": S,
            "offset": {"type": "integer", "description": "起始行号，从 1 开始，默认 1"},
            "limit": {"type": "integer", "description": "最多读取的行数，默认 500"},
        },
        ["path"],
    ),
    tool("write_file", "新建文件或整体覆盖文件", {"path": S, "content": S}, ["path", "content"]),
    tool(
        "edit_file",
        "把文件中的 old_string 精确替换为 new_string。old_string 必须在文件中唯一出现，"
        "如果不唯一请带上更多上下文。",
        {"path": S, "old_string": S, "new_string": S},
        ["path", "old_string", "new_string"],
    ),
    tool("glob", "按文件名模式查找文件，例如 **/*.py", {"pattern": S}, ["pattern"]),
    tool(
        "grep",
        "在文件内容中用正则搜索，返回 文件:行号:内容。path 可以是目录，也可以是单个文件（大文件先用它定位行号）。",
        {"pattern": S, "path": S},
        ["pattern"],
    ),
    tool("run_bash", "执行一条 shell 命令并返回输出", {"command": S}, ["command"]),
]
TASK_TOOL = tool(
    "task",
    "把一个独立的只读调研任务交给子 Agent。子 Agent 在全新的上下文里工作，只返回结论。"
    "适合：弄清某模块如何工作、查找某用法的所有位置。"
    "子 Agent 看不到当前对话，所以 prompt 必须自包含、写清楚要查什么、要返回什么。",
    {"prompt": S},
    ["prompt"],
)
TODO_TOOL = tool(
    "todo_write",
    "创建或更新任务清单。每次调用都要传入完整清单（会整体替换旧清单）。"
    "status 取值：pending / in_progress / completed。同一时间最多一项 in_progress。",
    {
        "todos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "content": S,
                    "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                },
                "required": ["content", "status"],
            },
        }
    },
    ["todos"],
)
TOOLS = BASE_TOOLS + [TASK_TOOL, TODO_TOOL]  # 主 Agent：全部工具

READ_ONLY = {"read_file", "glob", "grep"}  # 子 Agent：只读，且不能再派生子 Agent
READ_ONLY_TOOLS = [t for t in BASE_TOOLS if t["function"]["name"] in READ_ONLY]
ALL_NAMES = {t["function"]["name"] for t in TOOLS}

# 计划模式：只读工具 + 子 Agent + 提交计划。没有 write_file / edit_file / run_bash。
EXIT_PLAN_TOOL = tool(
    "exit_plan_mode",
    "调研完成后调用，提交你的实施计划供用户审批。plan 用 Markdown 书写，写清：要改哪些文件、"
    "每处怎么改、如何验证、有哪些风险。用户批准后才会切换到执行模式。",
    {"plan": S},
    ["plan"],
)
PLAN_TOOLS = READ_ONLY_TOOLS + [TASK_TOOL, EXIT_PLAN_TOOL]
PLAN_ALLOWED = READ_ONLY | {"task", "exit_plan_mode"}


# ---------- 2. 权限与沙箱 ----------
ALWAYS_ALLOW = set()


def confirm(tool_name: str, detail: str, body: str = None, lang: str = "text") -> bool:
    if AUTO_YES:
        ui.notice(f"[自动批准] {tool_name}: {detail[:100]}")
        return True
    if tool_name in ALWAYS_ALLOW:
        return True
    ans = ui.confirm_prompt(tool_name, detail, body, lang)
    if ans == "a":
        ALWAYS_ALLOW.add(tool_name)
        return True
    return ans == "y"


def safe_path(p: str) -> str:
    full = os.path.realpath(os.path.join(ROOT, p))
    if full != ROOT and not full.startswith(ROOT + os.sep):
        raise ValueError(f"路径 {p} 超出工作目录，已拒绝")
    return full


# ---------- 3. 工具实现 ----------
SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", ".tiny-agent"}


READ_LINES = 500     # 单次最多读取的行数
READ_CHARS = 20000   # 单次最多返回的字符数
MAX_LINE_CHARS = 2000


def do_read(a):
    path = safe_path(a["path"])
    offset = max(1, int(a.get("offset") or 1))
    limit = max(1, int(a.get("limit") or READ_LINES))
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    total = len(lines)
    if total == 0:
        return "(空文件)"
    if offset > total:
        return f"错误：offset={offset} 超出文件范围，该文件共 {total} 行。"
    rows, used, last = [], 0, offset - 1
    for i in range(offset - 1, min(total, offset - 1 + limit)):
        text = lines[i]
        if len(text) > MAX_LINE_CHARS:
            text = text[:MAX_LINE_CHARS] + "…(本行过长，已截断)"
        row = f"{i + 1:>6}\t{text}"
        if rows and used + len(row) + 1 > READ_CHARS:
            break  # 字符数到上限了，停在这里，并告诉模型从哪里继续
        rows.append(row)
        used += len(row) + 1
        last = i + 1
    body = "\n".join(rows)
    if last < total:
        body += f"\n[已显示第 {offset}-{last} 行，共 {total} 行；还有 {total - last} 行未显示，用 offset={last + 1} 继续读取]"
    elif offset > 1:
        body += f"\n[已显示第 {offset}-{last} 行，共 {total} 行，已到文件末尾]"
    return body


def do_write(a):
    path = safe_path(a["path"])
    content = a["content"]
    old = None
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        except (UnicodeDecodeError, OSError):
            old = None
    if old is not None:  # 覆盖已有文件：给用户看 diff
        body = "".join(difflib.unified_diff(
            old.splitlines(True), content.splitlines(True), "修改前", "修改后", n=2))[:3000]
        body = body or "(内容没有变化)"
        detail, lang = f"覆盖 {a['path']}", "diff"
    else:  # 新建文件：给用户看内容预览（按文件类型高亮）
        lines = content.splitlines()
        body = "\n".join(lines[:40]) + (f"\n… 还有 {len(lines) - 40} 行" if len(lines) > 40 else "")
        detail, lang = f"新建 {a['path']}（{len(content)} 字符）", f"path:{a['path']}"
    if not confirm("write_file", detail, body, lang):
        return "用户拒绝了该操作"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return f"已写入 {a['path']}"


def do_edit(a):
    path = safe_path(a["path"])
    with open(path, encoding="utf-8") as f:
        text = f.read()
    old, new = a["old_string"], a["new_string"]
    n = text.count(old)
    if n == 0:
        return "错误：old_string 在文件中不存在。请先 read_file 确认原文（注意空格和缩进）。"
    if n > 1:
        return f"错误：old_string 出现了 {n} 次，不唯一。请带上更多上下文使其唯一。"
    updated = text.replace(old, new, 1)
    diff = "".join(
        difflib.unified_diff(
            text.splitlines(True), updated.splitlines(True), "修改前", "修改后", n=2
        )
    )
    if not confirm("edit_file", f"修改 {a['path']}", diff[:3000], "diff"):
        return "用户拒绝了该操作"
    with open(path, "w", encoding="utf-8") as f:
        f.write(updated)
    return f"已修改 {a['path']}"


def do_glob(a):
    base = safe_path(".")
    hits = globlib.glob(os.path.join(base, a["pattern"]), recursive=True)
    rel = [os.path.relpath(h, base) for h in hits if not set(h.split(os.sep)) & SKIP_DIRS]
    return "\n".join(sorted(rel)[:200]) or "(没有匹配的文件)"


def do_grep(a):
    regex = re.compile(a["pattern"])
    start = safe_path(a.get("path") or ".")
    if os.path.isfile(start):  # path 可以是单个文件（os.walk 对文件路径什么都不会返回，要单独处理）
        walker = [(os.path.dirname(start), [], [os.path.basename(start)])]
    else:
        walker = os.walk(start)
    out = []
    for dirpath, dirs, files in walker:
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            fp = os.path.join(dirpath, name)
            try:
                with open(fp, encoding="utf-8") as f:
                    for i, line in enumerate(f, 1):
                        if regex.search(line):
                            out.append(f"{os.path.relpath(fp, ROOT)}:{i}: {line.strip()[:200]}")
                            if len(out) >= 100:
                                return "\n".join(out) + "\n（结果已截断到 100 条）"
            except (UnicodeDecodeError, OSError):
                continue
    return "\n".join(out) or "(没有匹配)"


def do_bash(a):
    if not confirm("run_bash", "执行命令", a["command"], "bash"):
        return "用户拒绝了该命令"
    with ui.busy("执行命令中…"):  # 确认之后才开始转圈，避免和输入提示冲突
        r = subprocess.run(
            a["command"], shell=True, capture_output=True, text=True, timeout=60, cwd=ROOT,
            stdin=subprocess.DEVNULL,  # 不继承终端输入：交互式命令会直接得到 EOF，而不是抢走你的键盘
        )
    out = r.stdout + r.stderr
    if len(out) > 20000:  # 截断时必须告诉模型，否则它会以为自己看到了全部
        out = out[:20000] + f"\n[输出过长，已截断，共 {len(out)} 字符；可用 grep / head / tail 缩小范围]"
    return out or "(无输出)"


# ---------- 3.5 记忆文件 与 TODO 清单 ----------
USER_MEMORY = os.path.expanduser("~/.tiny-agent/AGENT.md")
PROJECT_MEMORY = os.path.join(ROOT, "AGENT.md")


def load_memory():
    """读取记忆文件，返回 (拼好的文本, 实际读到的文件列表)。"""
    parts, found = [], []
    for label, path in (("用户级记忆", USER_MEMORY), ("项目记忆", PROJECT_MEMORY)):
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                txt = f.read().strip()[:8000]  # 限长，避免记忆文件本身撑爆上下文
            if txt:
                parts.append(f"## {label}（{path}）\n{txt}")
                found.append(path)
    return "\n\n".join(parts), found


def build_system(base: str) -> str:
    memory, _ = load_memory()
    if not memory:
        return base
    return f"{base}\n\n以下是用户提供的持久指令（项目约定、常用命令、代码风格等），请遵守：\n<memory>\n{memory}\n</memory>"


def add_memory(note: str) -> None:
    prefix = ""
    if os.path.isfile(PROJECT_MEMORY):
        with open(PROJECT_MEMORY, encoding="utf-8") as f:
            if not f.read().endswith("\n"):
                prefix = "\n"
    with open(PROJECT_MEMORY, "a", encoding="utf-8") as f:
        f.write(f"{prefix}- {note}\n")


TODOS = []
TODO_ICON = {"pending": "☐", "in_progress": "◐", "completed": "☑"}


def render_todos() -> str:
    return "\n".join(f"{TODO_ICON[t['status']]} {t['content']}" for t in TODOS)


def do_todo(a):
    todos = a.get("todos")
    if not isinstance(todos, list):
        return "错误：todos 必须是数组"
    new = []
    for t in todos:
        if not isinstance(t, dict) or not t.get("content") or t.get("status") not in TODO_ICON:
            return "错误：每一项都需要 content，且 status 只能是 pending / in_progress / completed"
        new.append({"content": str(t["content"]), "status": t["status"]})
    if sum(t["status"] == "in_progress" for t in new) > 1:
        return "错误：同一时间最多只能有一项 in_progress"
    TODOS[:] = new
    ui.todos(TODOS)
    return "任务清单已更新：\n" + render_todos()


# ---------- 3.6 计划模式 ----------
PLAN_NOTE = """

【当前处于计划模式】你只能使用只读工具（read_file / glob / grep / task）做调研，
不能修改任何文件，也不能执行命令。调研清楚后，调用 exit_plan_mode 提交实施计划
（Markdown：要改哪些文件、每处怎么改、如何验证、有哪些风险）。
用户批准后才会切换到执行模式。不要在计划模式里直接开始改代码。"""


def system_prompt() -> str:
    """主 Agent 的 system prompt：基础指令 + 记忆文件 + （计划模式时的）模式说明。"""
    return build_system(SYSTEM) + (PLAN_NOTE if STATE["mode"] == "plan" else "")


def current_tools():
    """按当前模式返回 (工具定义, 允许的工具名)。每轮循环都会重新取，所以模式切换立即生效。"""
    if STATE["mode"] == "plan":
        return PLAN_TOOLS, PLAN_ALLOWED
    return TOOLS, ALL_NAMES


def do_exit_plan(a):
    plan = (a.get("plan") or "").strip()
    if not plan:
        return "错误：plan 不能为空"
    ui.plan_review(plan)
    ans = "y" if AUTO_YES else ui.ask("批准该计划并开始执行？(y=批准 / n=不批准，继续修改)").strip().lower()
    if ans == "y":
        STATE["mode"] = "normal"  # 下一轮循环起，current_tools() 会开放全部工具
        ui.notice("[已切换到执行模式]")
        return (
            "计划已获用户批准，已切换到执行模式，所有工具现已可用。"
            "请先用 todo_write 把计划拆成任务清单，然后按计划执行并验证。"
        )
    feedback = ui.ask("修改意见（可直接回车）：").strip()
    return "用户未批准该计划，仍处于计划模式。" + (
        f"修改意见：{feedback}" if feedback else "请根据情况修订后重新提交。"
    )


# ---------- 3.7 API 重试 / 用量统计 / 会话保存 ----------
def is_retryable(e: Exception) -> bool:
    """429、网络错误、5xx 值得重试；401（key 错）、400（请求有误）重试也没用。"""
    if isinstance(e, (RateLimitError, APIConnectionError)):  # 超时是 APIConnectionError 的子类
        return True
    return isinstance(e, APIStatusError) and getattr(e, "status_code", 0) >= 500


def with_retry(fn, what="模型请求"):
    for attempt in range(MAX_RETRIES + 1):
        try:
            return fn()
        except Exception as e:  # KeyboardInterrupt 不会被捕获，Ctrl+C 仍然能中断
            if not is_retryable(e) or attempt == MAX_RETRIES:
                raise
            delay = min(30, 2**attempt) + random.random()  # 1s, 2s, 4s... 加随机抖动
            ui.warn(f"[{what}失败：{type(e).__name__}，{delay:.0f} 秒后重试 ({attempt + 1}/{MAX_RETRIES})]")
            time.sleep(delay)


def chat_create(**kwargs):
    return with_retry(lambda: client.chat.completions.create(**kwargs), "请求")


USAGE = {"requests": 0, "prompt": 0, "completion": 0}
_usage_lock = threading.Lock()  # 子 Agent 并行时会同时累加


def print_usage(secs=None, since=None):
    """since 是本轮开始时 USAGE 的快照；传入后会同时显示"本轮"和"累计"。"""
    turn = {k: USAGE[k] - since[k] for k in USAGE} if since else None
    ui.usage(USAGE, secs, turn)


SESSION_DIR = os.path.join(ROOT, ".tiny-agent", "sessions")
SESSION = {"id": datetime.now().strftime("%Y%m%d-%H%M%S")}


def save_session(messages) -> None:
    os.makedirs(SESSION_DIR, exist_ok=True)
    if "title" not in SESSION:
        first = next((m["content"] for m in messages if m["role"] == "user"), "")
        SESSION["title"] = first[:60]
    data = {
        "id": SESSION["id"],
        "title": SESSION["title"],
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "mode": STATE["mode"],
        "todos": TODOS,
        "messages": messages,
    }
    path = os.path.join(SESSION_DIR, SESSION["id"] + ".json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)  # 原子替换：写到一半崩溃也不会损坏旧存档


def list_sessions():
    found = []
    if os.path.isdir(SESSION_DIR):
        for name in os.listdir(SESSION_DIR):
            if name.endswith(".json"):
                path = os.path.join(SESSION_DIR, name)
                try:
                    with open(path, encoding="utf-8") as f:
                        found.append((os.path.getmtime(path), json.load(f)))
                except (OSError, ValueError):
                    continue  # 损坏的存档跳过
    return [d for _, d in sorted(found, key=lambda x: x[0], reverse=True)]


def load_session(sid: str):
    """sid 为 'latest' 或具体 id。成功返回 messages，并恢复清单和模式。"""
    sessions = list_sessions()
    d = sessions[0] if sid == "latest" and sessions else next((s for s in sessions if s["id"] == sid), None)
    if not d:
        return None
    SESSION["id"], SESSION["title"] = d["id"], d.get("title", "")
    STATE["mode"] = d.get("mode", "normal")
    TODOS[:] = d.get("todos", [])
    return d["messages"]


# ---------- 3.8 配置与客户端初始化 ----------
def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def resolve_setting(envs, cfg_key, default):
    """按 环境变量 > 配置文件 > 默认值 的顺序取值，返回 (值, 来源说明)。"""
    for name in envs:
        if os.environ.get(name):
            return os.environ[name], f"环境变量 {name}"
    cfg = load_config()
    if cfg.get(cfg_key):
        return cfg[cfg_key], f"配置文件 {CONFIG_PATH}"
    return default, "默认值"


KEY_ENVS = ["TINY_AGENT_API_KEY", "DEEPSEEK_API_KEY"]
URL_ENVS = ["TINY_AGENT_BASE_URL"]
MODEL_ENVS = ["TINY_AGENT_MODEL", "DEEPSEEK_MODEL"]


def mask_key(key):
    return "（未设置）" if not key else ("****" if len(key) <= 8 else key[:3] + "…" + key[-4:])


def init_client():
    """读取配置并创建 API 客户端。已经有客户端（例如测试里注入的）就直接用。"""
    global client, MODEL, NO_THINK
    if client is not None:
        return
    key, _ = resolve_setting(KEY_ENVS, "api_key", "")
    if not key:
        sys.exit("没有找到 API key。请运行 tiny-agent --setup 配置，"
                 "或设置环境变量 DEEPSEEK_API_KEY（也可用 TINY_AGENT_API_KEY）。")
    base_url, _ = resolve_setting(URL_ENVS, "base_url", DEFAULT_BASE_URL)
    MODEL, _ = resolve_setting(MODEL_ENVS, "model", DEFAULT_MODEL)
    # "关闭思考模式"是 DeepSeek 的扩展参数，其他服务商不认识，所以只对 DeepSeek 发送
    NO_THINK = {"thinking": {"type": "disabled"}} if "deepseek" in base_url.lower() else {}
    client = OpenAI(api_key=key, base_url=base_url, max_retries=0, timeout=120.0)  # 重试统一由 with_retry 负责


def run_setup():
    """交互式配置：写入 ~/.tiny-agent/config.json（权限 600）。环境变量仍然优先于配置文件。"""
    import getpass

    cfg = load_config()
    print("tiny-agent 配置（直接回车保留当前值）\\n")
    base = input(f"API 地址 [{cfg.get('base_url') or DEFAULT_BASE_URL}]: ").strip() \
        or cfg.get("base_url") or DEFAULT_BASE_URL
    model = input(f"模型 [{cfg.get('model') or DEFAULT_MODEL}]: ").strip() or cfg.get("model") or DEFAULT_MODEL
    key = getpass.getpass(f"API key（输入不会显示）[{mask_key(cfg.get('api_key', ''))}]: ").strip() \
        or cfg.get("api_key", "")
    os.makedirs(HOME_DIR, exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # 创建时就限制权限，避免先公开再收紧
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"base_url": base, "model": model, "api_key": key}, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass  # Windows 上权限模型不同
    print(f"\\n已保存到 {CONFIG_PATH}。API key 以明文存放在这个文件里，请不要把它提交到 git 或分享给别人。")


def show_config():
    key, key_src = resolve_setting(KEY_ENVS, "api_key", "")
    url, url_src = resolve_setting(URL_ENVS, "base_url", DEFAULT_BASE_URL)
    model, model_src = resolve_setting(MODEL_ENVS, "model", DEFAULT_MODEL)
    print(f"tiny-agent {__version__}")
    print(f"配置文件  {CONFIG_PATH}（{'存在' if os.path.exists(CONFIG_PATH) else '不存在'}）")
    print(f"API key   {mask_key(key)}    来源：{key_src if key else '无'}")
    print(f"API 地址  {url}    来源：{url_src}")
    print(f"模型      {model}    来源：{model_src}")
    print(f"用户记忆  {USER_MEMORY}（{'存在' if os.path.exists(USER_MEMORY) else '不存在'}）")


# ---------- 4. 流式调用 ----------
def _stream_chat_once(messages, tools, show=True):
    """流式请求一次模型（不含重试）。

    关键点：流式时，工具调用是被切成碎片发来的——
    每个碎片带一个 index，id 和 name 只在第一片出现，
    arguments（JSON 字符串）要把所有碎片按 index 拼起来，最后才是完整 JSON。
    """
    st = ui.stream(show)  # 显示句柄：先转圈，收到文字后逐块渲染
    content, calls, usage = "", {}, None
    try:
        stream = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=tools,
            stream=True,
            stream_options={"include_usage": True},  # 让最后一个 chunk 带上 token 用量
            extra_body=NO_THINK,
        )
        for chunk in stream:
            if CANCEL.is_set():
                raise Interrupted()
            if getattr(chunk, "usage", None):
                usage = chunk.usage
            if not chunk.choices:  # 用量 chunk 没有 choices
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                content += delta.content
                st.text(delta.content)
            for tc in delta.tool_calls or []:
                st.activity()
                c = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    c["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        c["name"] = tc.function.name
                    if tc.function.arguments:
                        c["arguments"] += tc.function.arguments
    finally:
        st.close()  # 正常结束、出错、Ctrl+C 都要收尾，否则终端会被转圈或刷新区占住
    if usage:
        with _usage_lock:
            USAGE["requests"] += 1
            USAGE["prompt"] += usage.prompt_tokens
            USAGE["completion"] += getattr(usage, "completion_tokens", 0) or 0
    tokens = usage.prompt_tokens if usage else len(json.dumps(messages, ensure_ascii=False)) // 3
    return content, [calls[i] for i in sorted(calls)], tokens


def stream_chat(messages, tools, show=True):
    # 注意：连接在流式过程中途断开时，已经打印出的那部分文字会在重试后重新出现一次，
    # 这是简单实现的代价；Claude Code 这类产品会做更细的处理。
    return with_retry(lambda: _stream_chat_once(messages, tools, show), "模型请求")


# ---------- 5. 上下文压缩（同 v2） ----------
def render(msgs) -> str:
    lines = []
    for m in msgs:
        if m["role"] == "tool":
            lines.append(f"[工具结果] {m['content'][:1500]}")
        elif m["role"] == "assistant":
            if m.get("content"):
                lines.append(f"[助手] {m['content'][:1500]}")
            for tc in m.get("tool_calls", []):
                lines.append(
                    f"[助手调用] {tc['function']['name']}({tc['function']['arguments'][:500]})"
                )
        else:
            lines.append(f"[用户] {m['content'][:1500]}")
    return "\n".join(lines)


SHRINK_OVER = 1500  # 早期的工具输出超过这个长度就换成占位符


def shrink_old_outputs(messages, cut):
    """第一步（便宜）：把待压缩区间里的大块工具输出换成"头部 + 省略说明"，返回节省的字符数。"""
    saved = 0
    for m in messages[1:cut]:
        if m["role"] == "tool" and len(m["content"]) > SHRINK_OVER:
            n = len(m["content"])
            m["content"] = m["content"][:300] + f"\n…[此处省略了 {n - 300} 字符的旧输出；如仍需要，请重新读取（按行范围）]"
            saved += n - 300
    return saved


def compact(messages):
    cut = len(messages) - KEEP_LAST
    while cut < len(messages) and messages[cut]["role"] == "tool":
        cut += 1
    if cut <= 2:
        ui.notice("[压缩] 历史太短，无需压缩")
        return messages
    saved = shrink_old_outputs(messages, cut)
    est = len(json.dumps(messages, ensure_ascii=False)) // 2  # 粗略估算 token 数（偏保守）
    if saved and est < COMPACT_TOKENS * 0.6:
        ui.notice(f"[压缩] 已精简早期的大块工具输出（约省 {saved} 字符），无需总结")
        return messages
    resp = chat_create(
        model=MODEL,
        messages=[
            {
                "role": "system",
                "content": "你负责压缩 AI 编程助手的对话历史。请写一份摘要，必须保留："
                "用户目标、已完成的操作、涉及的文件及其关键状态、重要决定、"
                "尚未完成的事项、遇到的错误。丢弃冗长的原始输出。",
            },
            {"role": "user", "content": render(messages[1:cut])},
        ],
        extra_body=NO_THINK,
    )
    summary = resp.choices[0].message.content
    if TODOS:  # 任务清单不能在压缩中丢失
        summary += "\n\n当前任务清单：\n" + render_todos()
    ui.notice(f"[压缩] {cut - 1} 条早期消息 -> 1 条摘要")
    return [
        messages[0],
        {"role": "user", "content": "[以下是之前对话的摘要，请据此继续工作]\n" + summary},
    ] + messages[cut:]


# ---------- 6. 通用 Agent 循环（主 Agent 和子 Agent 共用） ----------
STATE = {"tokens": 0, "mode": "normal"}  # tokens: 最近一次 prompt_tokens；mode: normal / plan
_sub_counter = itertools.count(1)


def execute_tool(name: str, args: dict) -> str:
    try:
        handler = HANDLERS.get(name)
        return handler(args) if handler else f"未知工具: {name}"
    except Exception as e:
        return f"工具执行出错: {type(e).__name__}: {e}"


def run_one(call, allowed, tag):
    try:
        args = json.loads(call["arguments"] or "{}")
    except json.JSONDecodeError:
        args = {}
    if not isinstance(args, dict):
        args = {}
    if CANCEL.is_set():
        raise Interrupted()
    ui.tool_call(tag, call["name"], args)
    if call["name"] not in allowed:
        out = f"错误：当前不允许使用工具 {call['name']}"
    else:
        out = execute_tool(call["name"], args)
    ui.tool_result(tag, call["name"], out)
    return out


def run_loop(messages, tools, allowed, tag, show=True, max_steps=None, compact_ok=False):
    limit = max_steps or MAX_STEPS  # 运行时才取值，这样 --max-steps 才能生效
    content = ""
    recent = []  # 最近的 (工具名, 参数)，用来发现原地打转
    for step in range(limit):
        if compact_ok:
            STATE["step"], STATE["max_steps"] = step + 1, limit
        # tools 可以是一个函数：每轮重新取，模式切换（计划 -> 执行）才能立即生效
        if CANCEL.is_set():
            raise Interrupted()
        cur_tools, cur_allowed = tools() if callable(tools) else (tools, allowed)
        if compact_ok:
            messages[0]["content"] = system_prompt()  # 记忆文件/模式有变化时同步
        if compact_ok and STATE["tokens"] > COMPACT_TOKENS:
            messages[:] = compact(messages)
            STATE["tokens"] = 0

        content, calls, tokens = stream_chat(messages, cur_tools, show)
        if compact_ok:
            STATE["tokens"] = tokens

        entry = {"role": "assistant", "content": content}
        if calls:
            entry["tool_calls"] = [
                {
                    "id": c["id"],
                    "type": "function",
                    "function": {"name": c["name"], "arguments": c["arguments"]},
                }
                for c in calls
            ]
        messages.append(entry)
        if not calls:
            return content

        # 同一轮里的多个 task 互不依赖、都是只读的，可以并行
        if len(calls) > 1 and all(c["name"] == "task" for c in calls):
            with concurrent.futures.ThreadPoolExecutor() as ex:
                outputs = list(ex.map(lambda c: run_one(c, cur_allowed, tag), calls))
        else:
            outputs = [run_one(c, cur_allowed, tag) for c in calls]

        for c, out in zip(calls, outputs):
            sig = (c["name"], c["arguments"])
            recent.append(sig)
            del recent[:-8]
            n_same = recent.count(sig)
            if n_same >= 3:  # 完全相同的调用，结果不会变化：提醒模型换思路
                out += (f"\n[提示：你已用完全相同的参数调用 {c['name']} {n_same} 次，结果不会变化。"
                        "请换一种方式（比如先 grep 定位，再按行范围读取），或基于已有信息直接给出结论。]")
                ui.warn(f"[检测到重复调用 {c['name']}（{n_same} 次），已提醒模型换思路]")
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": out})

    if show:
        ui.warn(f"[已达到 {limit} 步上限，已停止。输入「继续」可以接着做，也可以用 --max-steps 调大上限]")
    return "（已达到最大步数，以下是目前的进展）\n" + content


# ---------- 7. 子 Agent ----------
def do_task(a):
    n = next(_sub_counter)
    ui.sub_start(n, a["prompt"])
    sub_messages = [
        {"role": "system", "content": build_system(SUB_SYSTEM)},
        {"role": "user", "content": a["prompt"]},  # 全新上下文，只有这一条任务
    ]
    result = ""
    try:
        result = run_loop(
            sub_messages,
            READ_ONLY_TOOLS,
            READ_ONLY,
            tag=f"  │ 子Agent#{n}",
            show=False,  # 子 Agent 不流式输出，避免并行时输出交错
            max_steps=SUB_MAX_STEPS,
        )
    finally:
        # 无论成功还是出错都要收尾，否则进度表（Live）会一直占着终端
        ui.sub_end(n, len(sub_messages), len(result))
    # 子 Agent 内部可能读了很多文件，但主 Agent 只会收到 result 这一小段
    return result


HANDLERS = {
    "read_file": do_read,
    "write_file": do_write,
    "edit_file": do_edit,
    "glob": do_glob,
    "grep": do_grep,
    "run_bash": do_bash,
    "task": do_task,
    "todo_write": do_todo,
    "exit_plan_mode": do_exit_plan,
}


# ---------- 8. 入口 ----------
def run_turn(messages, user_input):
    messages.append({"role": "user", "content": user_input})
    run_loop(messages, current_tools, None, tag="[调用工具]", compact_ok=True)


def _main():
    global AUTO_YES, MAX_STEPS
    ap = argparse.ArgumentParser(prog="tiny-agent", description="tiny-agent：小型终端编程 Agent")
    ap.add_argument("--version", action="version", version=f"tiny-agent {__version__}")
    ap.add_argument("--setup", action="store_true", help="交互式配置 API key、接口地址和模型")
    ap.add_argument("--show-config", action="store_true", help="显示当前生效的配置及其来源（key 会被遮蔽）")
    ap.add_argument("task", nargs="*", help="一次性任务；不给则进入交互模式")
    ap.add_argument("--plan", action="store_true", help="以计划模式启动")
    ap.add_argument("--yes", action="store_true", help="自动批准所有确认（危险，仅用于临时目录/评测）")
    ap.add_argument("--resume", nargs="?", const="latest", metavar="ID", help="恢复会话，默认最近一次")
    ap.add_argument("--plain", action="store_true", help="关闭彩色界面，输出纯文本（输出被重定向时会自动启用）")
    ap.add_argument("--simple-input", action="store_true", help="不用 prompt_toolkit，改用普通输入")
    ap.add_argument("--max-steps", type=int, default=MAX_STEPS, help="主 Agent 每轮最多执行的步数（默认 30）")
    ap.add_argument("--tui", action="store_true", help="使用 Textual 全屏界面（需要 pip install textual）")
    opts = ap.parse_args()
    if opts.setup:
        return run_setup()
    if opts.show_config:
        return show_config()
    init_client()
    MAX_STEPS = max(1, opts.max_steps)
    task_words = opts.task
    if opts.yes:
        AUTO_YES = True
    if opts.plain:
        ui.rich = False
    elif not RICH_OK and sys.stdout.isatty():
        ui.notice("提示：未安装 rich，使用纯文本界面。执行 pip install rich 可启用彩色界面。")
    if opts.simple_input:
        ui.use_pt = False
    elif ui.rich and not PT_OK and sys.stdin.isatty():
        ui.notice("提示：未安装 prompt_toolkit，使用简易输入。执行 pip install prompt_toolkit 可启用补全和状态栏。")

    messages = [{"role": "system", "content": system_prompt()}]
    if opts.resume:
        loaded = load_session(opts.resume)
        if loaded is None and opts.resume != "latest":
            # --resume 后面跟的其实不是会话 id，而是任务文字
            task_words = [opts.resume] + task_words
            loaded = load_session("latest")
        if loaded is None:
            sys.exit(f"没有可恢复的会话（目录：{SESSION_DIR}）")
        messages = loaded
        messages[0]["content"] = system_prompt()  # 记忆文件可能已更新
        ui.notice(f"[已恢复会话 {SESSION['id']}：{SESSION['title']}（{len(messages)} 条消息）]")
    if opts.plan:
        STATE["mode"] = "plan"

    task = " ".join(task_words)
    if opts.tui and not task:
        return run_tui(messages)
    if task:  # 一次性任务模式
        n = len(messages)
        t0 = time.time()
        u0 = dict(USAGE)
        try:
            run_turn(messages, task)
        except BaseException:
            messages[:] = messages[:n]  # 失败/中断时回滚，避免存下残缺的工具调用
            raise
        finally:
            print_usage(time.time() - t0 if ui.rich else None, u0)
            save_session(messages)
        return

    _, found = load_memory()
    ui.banner(ROOT, MODEL, found, SESSION["id"], STATE["mode"], git_info())
    last_interrupt = 0.0
    while True:
        mode_before = STATE["mode"]
        text, interrupted, eof = "", False, False
        try:
            text = ui.read_input(STATE["mode"] == "plan").strip()
        except KeyboardInterrupt:
            interrupted = True
        except EOFError:
            eof = True
        if STATE["mode"] != mode_before:  # 在提示符处按 Shift+Tab 切换过模式
            messages[0]["content"] = system_prompt()
            ui.notice("[已进入计划模式：只读调研，提交计划后需你批准]" if STATE["mode"] == "plan"
                      else "[已回到执行模式]")
        if eof:
            print()
            break
        if interrupted:
            now = time.time()
            if now - last_interrupt < 2:  # 两秒内连按两次才退出，避免误触
                print()
                break
            last_interrupt = now
            ui.notice("再按一次 Ctrl+C 或输入 exit 退出")
            continue
        if text in ("exit", "quit"):
            break
        if text == "/compact":
            messages[:] = compact(messages)
            continue
        if text == "/sessions":
            ui.sessions(list_sessions()[:10])
            continue
        if text == "/usage":
            print_usage()
            continue
        if text == "/expand":
            ui.expand()
            continue
        if text == "/help":
            ui.help()
            continue
        if text == "/plan":
            STATE["mode"] = "normal" if STATE["mode"] == "plan" else "plan"
            messages[0]["content"] = system_prompt()
            ui.notice("[已进入计划模式：只读调研，提交计划后需你批准]" if STATE["mode"] == "plan"
                      else "[已回到执行模式]")
            continue
        if text == "/memory":
            ui.memory(load_memory()[0])
            continue
        if text == "/todo":
            ui.todos(TODOS) if TODOS else ui.notice("(清单为空)")
            continue
        if text.startswith("#"):  # 快捷添加记忆，立即生效
            note = text.lstrip("#").strip()
            if note:
                add_memory(note)
                messages[0]["content"] = system_prompt()
                ui.notice(f"[已记住] {note}  （写入 {PROJECT_MEMORY}）")
            continue
        if text:
            n = len(messages)
            t0 = time.time()
            u0 = dict(USAGE)
            try:
                run_turn(messages, text)
            except (KeyboardInterrupt, Exception) as e:
                # 中断时可能留下"有 tool_calls 却没有结果"的消息，
                # 会让下一次请求报错，所以回滚到本轮开始前的状态
                messages[:] = messages[:n]
                kind = "已中断当前任务" if isinstance(e, KeyboardInterrupt) else f"出错 {type(e).__name__}: {e}"
                ui.warn(f"[{kind}，本轮对话已回滚]")
            secs = time.time() - t0
            print_usage(secs, u0)
            if secs > 15:
                ui.bell()  # 长任务做完时响一声，提醒你回来看
            save_session(messages)  # 每轮结束都存档；回滚后存的是回滚后的干净状态


# ---------- 9. Textual 全屏界面（--tui） ----------
TUI_KEYS = [
    ("Enter", "发送"),
    ("Ctrl+J", "换行（也可直接粘贴多行）"),
    ("Tab", "补全 / 命令和 @ 文件"),
    ("↑ ↓", "翻输入历史（光标在首行或末行时）"),
    ("Shift+Tab", "切换计划模式"),
    ("Ctrl+C", "中断当前任务；空闲时连按两次退出"),
    ("Ctrl+L", "清屏"),
    ("Ctrl+Q", "退出"),
]
DEFAULT_HINT = "Enter 发送 · Ctrl+J 换行 · Tab 补全 · Shift+Tab 计划模式 · Ctrl+C 中断 · / 命令 · @ 文件"


def completion_candidates(text):
    """返回 (替换起点, [(候选, 说明)])，供输入框的 Tab 补全和提示行使用。"""
    if text.startswith("/") and " " not in text and "\n" not in text:
        return 0, [(c, d) for c, d in SLASH_COMMANDS.items() if c.startswith(text)]
    words = text.split()
    if words and not text.endswith((" ", "\n")) and words[-1].startswith("@"):
        last = words[-1]
        return len(text) - len(last), [("@" + p, "") for p in complete_paths(last[1:])]
    return 0, []


if TEXTUAL_OK:

    def _plain(renderable, width=100):
        buf = StringIO()
        Console(file=buf, width=width, color_system=None, highlight=False).print(renderable)
        return buf.getvalue().rstrip()

    # ---- 弹出对话框 ----
    class ConfirmScreen(ModalScreen):
        default_answer = "n"
        BINDINGS = [
            Binding("y", "answer('y')", "允许"),
            Binding("a", "answer('a')", "总是允许"),
            Binding("n", "answer('n')", "拒绝"),
            Binding("escape", "answer('n')", "拒绝"),
        ]

        def __init__(self, tool_name, detail, body, lang):
            super().__init__()
            self.tool_name, self.detail, self.body, self.lang = tool_name, detail, body, lang

        def compose(self):
            with Vertical(id="dialog"):
                yield Label(f"需要确认 · {self.tool_name}", id="dialog-title")
                yield Static(Text(self.detail))
                if self.body:
                    lang = self.lang
                    if lang.startswith("path:"):
                        lang = Syntax.guess_lexer(lang[5:], self.body)
                    with VerticalScroll(id="dialog-body"):
                        yield Static(Syntax(self.body, lang, theme="ansi_dark", word_wrap=True))
                with Horizontal(id="dialog-buttons"):
                    yield Button("允许 (y)", id="y", variant="success")
                    yield Button("本会话总是允许 (a)", id="a", variant="primary")
                    yield Button("拒绝 (n)", id="n", variant="error")

        def on_button_pressed(self, event):
            self.dismiss(event.button.id)

        def action_answer(self, value):
            self.dismiss(value)

    class ChoiceScreen(ModalScreen):
        """计划审批：上面是可滚动的计划全文，下面两个按钮。"""
        default_answer = "n"
        BINDINGS = [
            Binding("y", "answer('y')", "批准"),
            Binding("n", "answer('n')", "不批准"),
            Binding("escape", "answer('n')", "不批准"),
        ]

        def __init__(self, prompt, body_markdown=None):
            super().__init__()
            self.prompt, self.body_markdown = prompt, body_markdown

        def compose(self):
            with Vertical(id="dialog"):
                yield Label("计划待审批", id="dialog-title")
                if self.body_markdown:
                    with VerticalScroll(id="dialog-body"):
                        yield Static(Markdown(self.body_markdown))
                yield Static(Text(self.prompt))
                with Horizontal(id="dialog-buttons"):
                    yield Button("批准并执行 (y)", id="y", variant="success")
                    yield Button("不批准，继续修改 (n)", id="n", variant="error")

        def on_button_pressed(self, event):
            self.dismiss(event.button.id)

        def action_answer(self, value):
            self.dismiss(value)

    class AskScreen(ModalScreen):
        default_answer = ""
        BINDINGS = [Binding("escape", "answer('')", "取消")]

        def __init__(self, prompt):
            super().__init__()
            self.prompt = prompt

        def compose(self):
            with Vertical(id="dialog"):
                yield Label(self.prompt, id="dialog-title")
                yield Input(id="ask-input")

        def on_mount(self):
            self.query_one(Input).focus()

        def on_input_submitted(self, event):
            self.dismiss(event.value)

        def action_answer(self, value):
            self.dismiss(value)

    # ---- 底部输入框 ----
    class PromptArea(TextArea):
        BINDINGS = [
            Binding("enter", "submit", "发送", priority=True, show=False),
            Binding("ctrl+j", "newline", "换行", priority=True, show=False),
            Binding("tab", "complete", "补全", priority=True, show=False),
            Binding("up", "history_prev", "上一条", priority=True, show=False),
            Binding("down", "history_next", "下一条", priority=True, show=False),
        ]

        class Submitted(Message):
            def __init__(self, text):
                super().__init__()
                self.text = text

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._hist, self._hist_i = [], 0

        def action_submit(self):
            text = self.text.strip()
            if not text:
                return
            self._hist.append(text)
            self._hist_i = len(self._hist)
            self.clear()
            self.post_message(self.Submitted(text))

        def action_newline(self):
            self.insert("\n")

        def action_complete(self):
            start, items = completion_candidates(self.text)
            if not items:
                self.insert("    ")  # 没有可补全的内容时，Tab 当作缩进
                return
            texts = [c for c, _ in items]
            new = texts[0] if len(texts) == 1 else os.path.commonprefix(texts)
            if len(texts) > 1 and len(new) <= len(self.text) - start:
                new = texts[0]  # 公共前缀没有比已输入的更长，就直接取第一个候选
            self.text = self.text[:start] + new
            self.move_cursor(self.document.end)

        def action_history_prev(self):
            if self._hist and self.cursor_location[0] == 0:
                self._hist_i = max(0, self._hist_i - 1)
                self.text = self._hist[self._hist_i]
                self.move_cursor(self.document.end)
            else:
                self.action_cursor_up()

        def action_history_next(self):
            if self._hist and self.cursor_location[0] >= self.document.line_count - 1 and self._hist_i < len(self._hist):
                self._hist_i += 1
                self.text = self._hist[self._hist_i] if self._hist_i < len(self._hist) else ""
                self.move_cursor(self.document.end)
            else:
                self.action_cursor_down()

    # ---- 流式输出（与 Streamer 同一套接口，但输出到 Textual）----
    class TuiStreamer:
        def __init__(self, tui, show):
            self.tui, self.show = tui, show
            self.buf, self.reply, self.last_push, self.cleared = "", "", 0.0, False
            if show:
                tui._ui(tui.app.set_activity, "思考中")

        def _clear(self):
            if not self.cleared:
                self.cleared = True
                self.tui._ui(self.tui.app.set_activity, "")

        def activity(self):
            if self.show:
                self._clear()

        def _commit_complete_blocks(self):
            pos = 0
            while True:
                k = self.buf.find("\n\n", pos)
                if k == -1:
                    return
                if self.buf[:k].count("```") % 2 == 0:  # 不在代码块中间，才能安全切分
                    block, self.buf = self.buf[:k], self.buf[k + 2:].lstrip("\n")
                    if block.strip():
                        self.tui._ui(self.tui.app.add_block, Markdown(block), True)
                    pos = 0
                else:
                    pos = k + 2

        def text(self, delta):
            if not self.show:
                return
            self._clear()
            self.reply += delta
            self.buf += delta
            self._commit_complete_blocks()
            now = time.time()
            if now - self.last_push > 0.05:  # 限速：每秒最多刷新约 20 次
                self.last_push = now
                self.tui._ui(self.tui.app.set_live, Markdown(self.buf) if self.buf.strip() else Text(""))

        def close(self):
            if not self.show:
                return
            self._clear()
            final = Markdown(self.buf) if self.buf.strip() else None
            self.tui._ui(self.tui.app.end_live, final)
            if self.reply.strip():
                self.tui.last_reply = self.reply
                self.tui.record(self.reply)

    # ---- 与 UI 同一套接口，所有界面操作都转交给 Textual 应用 ----
    class TextualUI:
        rich = True

        def __init__(self, app):
            self.app = app
            self.app_thread = None
            self.last_output = None
            self.last_reply = ""
            self.transcript = []
            self._busy_secs = 0.0
            self._pending_plan = None

        def _ui(self, fn, *args, **kwargs):
            """核心在后台线程里调用 ui.xxx()；界面操作必须回到 Textual 的主线程执行。"""
            try:
                if self.app_thread is None or threading.get_ident() == self.app_thread:
                    return fn(*args, **kwargs)
                return self.app.call_from_thread(fn, *args, **kwargs)
            except RuntimeError:  # 应用已经退出，后台线程还在收尾
                return None

        def record(self, plain):
            self.transcript.append(plain)
            del self.transcript[:-3000]

        def block(self, renderable, plain=None, gap=False):
            self.record(plain if plain is not None else _plain(renderable))
            self._ui(self.app.add_block, renderable, gap)

        # --- 基础提示 ---
        def notice(self, msg):
            self.block(Text(msg, style="dim"), msg)

        def warn(self, msg):
            self.block(Text(msg, style="yellow"), msg)

        def user_echo(self, text):
            self.block(Text.assemble(("❯ ", "bold green"), (text, "bold")), "❯ " + text, gap=True)

        def bell(self):
            self._ui(self.app.bell)

        @contextlib.contextmanager
        def busy(self, label):
            t0 = time.time()
            self._ui(self.app.set_activity, label)
            try:
                yield
            finally:
                self._ui(self.app.set_activity, "")
                self._busy_secs = time.time() - t0

        # --- 输入与确认（阻塞后台线程，直到用户在对话框里回答）---
        def ask(self, prompt):
            if prompt.startswith("批准该计划"):
                plan, self._pending_plan = self._pending_plan, None
                r = self._ui(self.app.ask_modal, ChoiceScreen, prompt, plan)
            else:
                r = self._ui(self.app.ask_modal, AskScreen, prompt)
            return r or ""

        def confirm_prompt(self, tool_name, detail, body=None, lang="text"):
            r = self._ui(self.app.ask_modal, ConfirmScreen, tool_name, detail, body, lang) or "n"
            verdict = {"y": "已允许", "a": "已允许（本会话总是允许）"}.get(r, "已拒绝")
            self.notice(f"[确认] {tool_name}：{verdict}  {detail[:60]}")  # 在对话里留下审计记录
            return r

        def plan_review(self, plan):
            self._pending_plan = plan
            self.block(Panel(Markdown(plan), title="[bold cyan]计划待审批[/]", border_style="cyan"), "[计划]\n" + plan)

        # --- 模型输出与工具 ---
        def stream(self, show):
            return TuiStreamer(self, show)

        def tool_call(self, tag, name, args):
            summary = summarize_args(name, args)
            if tag.startswith("["):
                self.block(Text.assemble(("● ", "bold cyan"), (name, "bold"), (f"({summary})", "dim")),
                           f"● {name}({summary})")
            else:  # 子 Agent：只更新侧边栏
                m = re.search(r"#(\d+)", tag)
                if m:
                    self._ui(self.app.sub_update, int(m.group(1)), f"{name}({summary})")

        def tool_result(self, tag, name, out):
            if not tag.startswith("[") or name in ("task", "todo_write"):
                return
            self.last_output = (name, out)
            lines = out.strip().splitlines() or ["(无输出)"]
            limit = 1 if name in ("write_file", "edit_file") else 3
            style = "red" if out.startswith(("错误", "工具执行出错")) else "dim"
            suffix = f"  ({self._busy_secs:.1f}s)" if self._busy_secs >= 1 else ""
            self._busy_secs = 0.0
            shown = [("  ⎿ " if i == 0 else "    ") + l[:110] + (suffix if i == 0 else "") for i, l in enumerate(lines[:limit])]
            if len(lines) > limit:
                shown.append(f"    … 还有 {len(lines) - limit} 行（/expand 查看全部）")
            text = "\n".join(shown)
            self.block(Text(text, style=style), text)

        def expand(self):
            if not self.last_output:
                return self.notice("(还没有可展开的工具输出)")
            name, out = self.last_output
            lines = out.splitlines()
            shown = "\n".join(lines[:300]) + (f"\n… 还有 {len(lines) - 300} 行未显示" if len(lines) > 300 else "")
            self.block(Panel(Text(shown), title=f"上一次工具输出 · {name}", border_style="dim"), shown)

        # --- 侧边栏相关 ---
        def todos(self, todos):
            self._ui(self.app.set_todos, [dict(x) for x in todos])
            self.notice(f"[任务清单已更新：{len(todos)} 项]")

        def sub_start(self, n, prompt):
            self._ui(self.app.sub_start, n, prompt)

        def sub_end(self, n, n_msgs, n_chars):
            self._ui(self.app.sub_end, n, f"完成：返回 {n_chars} 字")

        def usage(self, u, secs=None, turn=None):
            line = f"用量 · {u['requests']} 次请求 · 输入 {u['prompt']} · 输出 {u['completion']} tokens（累计）"
            if turn is not None:
                line = (f"用量 · 本轮 {turn['requests']} 次请求 · 输入 {turn['prompt']} · 输出 {turn['completion']}"
                        + (f" · {secs:.1f}s" if secs is not None else "")
                        + f"  |  累计 {u['requests']} 次请求 · 输入 {u['prompt']} · 输出 {u['completion']}")
            elif secs is not None:
                line += f" · 本轮 {secs:.1f}s"
            self.notice(line)
            self._ui(self.app.set_last_secs, secs)

        # --- 其他展示 ---
        def banner(self, root, model, memory_files, session_id, mode, git=""):
            mem = ", ".join(memory_files) if memory_files else "无（可输入 # 内容 创建 AGENT.md）"
            body = Text()
            rows = [("工作目录", root), ("模型", model)] + ([("git", git)] if git else []) + [("记忆文件", mem), ("会话", session_id)]
            for label, value in rows:
                body.append(f"{label:<6}", style="dim")
                body.append(f"{value}\n")
            body.append("\n输入 /help 查看命令和快捷键", style="dim")
            self.block(Panel(body, title="[bold]tiny-agent[/]", border_style="blue"))

        def help(self):
            table = Table(box=None, show_header=False, pad_edge=False)
            table.add_column(style="bold")
            table.add_column()
            for cmd, desc in SLASH_COMMANDS.items():
                table.add_row(Text(cmd), Text(desc))
            table.add_row(Text("/copy"), Text("复制上一条回复到剪贴板"))
            table.add_row(Text("/export"), Text("导出整个对话为 Markdown 文件"))
            table.add_row(Text("# 内容"), Text("追加一条记忆到 AGENT.md，立即生效"))
            table.add_row(Text(""), Text(""))
            for key, desc in TUI_KEYS:
                table.add_row(Text(key, style="cyan"), Text(desc))
            self.block(Panel(table, title="帮助", border_style="dim", expand=False))

        def sessions(self, items):
            if not items:
                return self.notice("(没有会话)")
            table = Table(box=None, header_style="bold")
            for col, right in (("ID", False), ("时间", False), ("消息", True), ("标题", False)):
                table.add_column(col, justify="right" if right else "left")
            for s in items:
                table.add_row(Text(s["id"]), Text(s["saved_at"]), Text(str(len(s["messages"]))), Text(s["title"]))
            self.block(table)

        def memory(self, text):
            if not text:
                return self.notice("(没有记忆文件)")
            self.block(Panel(Markdown(text), title="记忆", border_style="dim"), text)

    # ---- 应用本体 ----
    class AgentApp(App):
        TITLE = "tiny-agent"
        ENABLE_COMMAND_PALETTE = False  # 去掉右下角用不上的 ^p palette
        CSS = """
        Screen { layout: vertical; }
        #body { height: 1fr; }
        #chat { width: 1fr; padding: 0 1; scrollbar-size-vertical: 1; }
        .block { height: auto; }
        .gap { margin-bottom: 1; }
        #side { width: 40; padding: 0 1; border-left: solid $primary-darken-2; }
        #side Static { height: auto; border: round $primary-darken-2; padding: 0 1; margin-bottom: 1; }
        #activity { height: 1; padding: 0 2; color: $text-muted; }
        #hint { height: auto; max-height: 4; padding: 0 2; color: $text-muted; }
        PromptArea { height: auto; min-height: 3; max-height: 12; border: tall $success; }
        PromptArea.plan { border: tall $accent; }
        ConfirmScreen, ChoiceScreen, AskScreen { align: center middle; }
        #dialog { width: 90%; max-width: 110; height: auto; max-height: 90%; border: thick $warning;
                  background: $surface; padding: 1 2; }
        #dialog-title { text-style: bold; margin-bottom: 1; }
        #dialog-body { height: auto; max-height: 22; border: round $primary-darken-2; margin: 1 0; padding: 0 1; }
        #dialog-buttons { height: auto; align-horizontal: center; margin-top: 1; }
        #dialog-buttons Button { margin: 0 1; }
        """
        BINDINGS = [
            Binding("shift+tab", "toggle_plan", "计划模式", priority=True),
            Binding("ctrl+c", "interrupt", "中断", priority=True),
            Binding("ctrl+l", "clear_chat", "清屏"),
            Binding("ctrl+q", "quit_app", "退出", priority=True),
        ]

        def __init__(self, messages):
            super().__init__()
            self.messages = messages
            self.busy = False
            self.last_int = 0.0
            self.subs, self.todos = {}, []
            self.live, self.activity, self.frame = None, "", 0
            self.hint_text, self.git, self.last_secs = DEFAULT_HINT, "", None
            self.tui = TextualUI(self)

        def compose(self):
            yield Header(show_clock=False)
            with Horizontal(id="body"):
                yield VerticalScroll(id="chat")
                with Vertical(id="side"):
                    yield Static(id="todo")
                    yield Static(id="subs")
                    yield Static(id="status")
            yield Static("", id="activity")
            yield Static(DEFAULT_HINT, id="hint")
            yield PromptArea(id="prompt")
            yield Footer()

        # ---- 生命周期 ----
        def on_mount(self):
            global ui
            self._old_ui = ui
            self.tui.app_thread = threading.get_ident()
            ui = self.tui  # 核心代码里的 ui.xxx() 从现在起输出到本界面
            self.query_one("#todo").border_title = "任务清单"
            self.query_one("#subs").border_title = "子 Agent"
            self.query_one("#status").border_title = "状态"
            self.git = git_info()
            _, found = load_memory()
            self.tui.banner(ROOT, MODEL, found, SESSION["id"], STATE["mode"], self.git)
            self.set_todos([])
            self.refresh_subs()
            self.refresh_status()
            self.update_mode_ui()
            self.set_interval(0.15, self._tick)
            self.query_one(PromptArea).focus()

        def on_unmount(self):
            global ui
            CANCEL.set()  # 让还在后台跑的任务尽快停下
            ui = self._old_ui
            save_session(self.messages)

        # ---- 对话区 ----
        def _chat(self):
            return self.query_one("#chat", VerticalScroll)

        def _scroll(self):
            self.call_after_refresh(self._chat().scroll_end, animate=False)

        def add_block(self, renderable, gap=False):
            w = Static(renderable, classes="block gap" if gap else "block")
            if self.live is not None:
                self._chat().mount(w, before=self.live)  # 已写完的段落排在"正在写的这段"前面
            else:
                self._chat().mount(w)
            self._scroll()

        def set_live(self, renderable):
            if self.live is None:
                self.live = Static(renderable, classes="block gap")
                self._chat().mount(self.live)
            else:
                self.live.update(renderable)
            self._scroll()

        def end_live(self, final):
            if self.live is not None:
                self.live.remove()
                self.live = None
            if final is not None:
                self.add_block(final, True)

        def action_clear_chat(self):
            self._chat().remove_children()
            self.live = None

        # ---- 活动提示、侧边栏 ----
        def set_activity(self, text):
            self.activity = text
            self._render_activity()

        def _render_activity(self):
            frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            self.query_one("#activity", Static).update(
                f"{frames[self.frame % len(frames)]} {self.activity}…" if self.activity else "")

        def set_todos(self, todos):
            self.todos = todos
            body = Text()
            styles = {"completed": ("☑", "green dim"), "in_progress": ("◐", "bold yellow"), "pending": ("☐", "")}
            for i, item in enumerate(todos):
                if i:
                    body.append("\n")
                icon, style = styles[item["status"]]
                body.append(f"{icon} {item['content']}", style=style)
            if not todos:
                body.append("(空)", style="dim")
            self.query_one("#todo", Static).update(body)

        def sub_start(self, n, prompt):
            if not any(not r["done"] for r in self.subs.values()):
                self.subs = {}  # 上一批已全部结束，开始新一批时清空
            self.subs[n] = {"prompt": prompt.replace("\n", " "), "last": "启动中", "t0": time.time(), "t1": None, "done": False}
            self.refresh_subs()

        def sub_update(self, n, text):
            if n in self.subs:
                self.subs[n]["last"] = text
                self.refresh_subs()

        def sub_end(self, n, text):
            if n in self.subs:
                self.subs[n].update(done=True, t1=time.time(), last=text)
                self.refresh_subs()

        def refresh_subs(self):
            body = Text()
            if not self.subs:
                body.append("(无)", style="dim")
            frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            now = time.time()
            for n, r in sorted(self.subs.items()):
                secs = (r["t1"] or now) - r["t0"]
                icon = "✓" if r["done"] else frames[self.frame % len(frames)]
                body.append(f"{icon} #{n}  {secs:.0f}s\n", style="green" if r["done"] else "magenta")
                body.append(f"  {r['prompt'][:32]}\n  {r['last'][:32]}\n", style="dim")
            self.query_one("#subs", Static).update(body)

        def set_last_secs(self, secs):
            self.last_secs = secs
            self.refresh_status()

        def status_text(self):
            bar, pct = context_meter()
            plan = STATE["mode"] == "plan"
            t = Text()

            def row(k, v, style=""):
                t.append(f"{k:<5}", style="dim")
                t.append(f"{v}\n", style=style)

            row("模式", "计划模式" if plan else "执行模式", "bold cyan" if plan else "bold green")
            row("模型", MODEL)
            row("上下文", f"{bar} {pct}%" if pct is not None else bar)
            if self.busy and STATE.get("step"):
                row("步数", f"{STATE['step']}/{STATE['max_steps']}")
            row("请求", f"{USAGE['requests']} 次")
            row("输入", str(USAGE["prompt"]))
            row("输出", str(USAGE["completion"]))
            if self.last_secs is not None:
                row("本轮", f"{self.last_secs:.1f}s")
            if self.git:
                row("git", self.git)
            t.append(f"{'会话':<5}", style="dim")
            t.append(SESSION["id"])
            return t

        def refresh_status(self):
            self.query_one("#status", Static).update(self.status_text())

        def set_git(self, git):
            self.git = git
            self.refresh_status()

        def update_mode_ui(self):
            plan = STATE["mode"] == "plan"
            self.sub_title = f"{ROOT} · {'计划模式' if plan else '执行模式'}"
            self.query_one(PromptArea).set_class(plan, "plan")
            self.refresh_status()

        def _tick(self):
            self.frame += 1
            if self.activity:
                self._render_activity()
            if any(not r["done"] for r in self.subs.values()):
                self.refresh_subs()
            if self.frame % 8 == 0:
                self.refresh_status()

        # ---- 对话框 ----
        async def ask_modal(self, screen_cls, *args):
            fut = asyncio.get_running_loop().create_future()

            def done(result):
                if not fut.done():
                    fut.set_result(result)

            await self.push_screen(screen_cls(*args), done)
            return await fut

        # ---- 输入与命令 ----
        def on_text_area_changed(self, event):
            start, items = completion_candidates(event.text_area.text)
            self.hint_text = "   ".join(f"{c} {d}".strip() for c, d in items[:8]) if items else DEFAULT_HINT
            self.query_one("#hint", Static).update(self.hint_text)

        def on_prompt_area_submitted(self, event):
            text = event.text
            if self.busy:
                self.tui.warn("[上一个任务还在进行，按 Ctrl+C 可以中断]")
                return
            self.busy = True
            self.tui.user_echo(text)
            self.run_worker(lambda: self._process(text), thread=True, name="turn")

        def _process(self, text):  # 在后台线程里运行
            try:
                self._dispatch(text)
            except Exception as e:  # 命令本身出错也不能让界面卡死
                self.tui.warn(f"[出错 {type(e).__name__}: {e}]")
            finally:
                self.busy = False
                self.tui._ui(self.refresh_status)
                self.tui._ui(self.update_mode_ui)

        def _dispatch(self, text):
            tui = self.tui
            if text in ("exit", "quit"):
                tui._ui(self.exit)
            elif text == "/compact":
                self.messages[:] = compact(self.messages)
            elif text == "/sessions":
                tui.sessions(list_sessions()[:10])
            elif text == "/usage":
                print_usage()
            elif text == "/expand":
                tui.expand()
            elif text == "/help":
                tui.help()
            elif text == "/plan":
                self._toggle_plan()
            elif text == "/memory":
                tui.memory(load_memory()[0])
            elif text == "/todo":
                tui.todos(TODOS) if TODOS else tui.notice("(清单为空)")
            elif text == "/copy":
                if tui.last_reply:
                    tui._ui(self.copy_to_clipboard, tui.last_reply)
                    tui.notice("[已复制上一条回复]")
                else:
                    tui.notice("(还没有回复可复制)")
            elif text == "/export":
                path = os.path.join(ROOT, ".tiny-agent", "transcripts", SESSION["id"] + ".md")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write("\n\n".join(tui.transcript) + "\n")
                tui.notice(f"[已导出到 {path}]")
            elif text.startswith("#"):
                note = text.lstrip("#").strip()
                if note:
                    add_memory(note)
                    self.messages[0]["content"] = system_prompt()
                    tui.notice(f"[已记住] {note}  （写入 {PROJECT_MEMORY}）")
            else:
                self._run_turn(text)

        def _run_turn(self, text):
            tui = self.tui
            n = len(self.messages)
            t0 = time.time()
            u0 = dict(USAGE)
            CANCEL.clear()
            try:
                run_turn(self.messages, text)
            except (Interrupted, KeyboardInterrupt, Exception) as e:
                self.messages[:] = self.messages[:n]  # 回滚到本轮开始前，避免残缺的工具调用
                kind = ("已中断当前任务" if isinstance(e, (Interrupted, KeyboardInterrupt))
                        else f"出错 {type(e).__name__}: {e}")
                tui.warn(f"[{kind}，本轮对话已回滚]")
            finally:
                tui._ui(self.set_activity, "")
                tui._ui(self.end_live, None)
            secs = time.time() - t0
            print_usage(secs, u0)
            if secs > 15:
                tui.bell()
            save_session(self.messages)
            tui._ui(self.set_git, git_info())

        def _toggle_plan(self):
            STATE["mode"] = "normal" if STATE["mode"] == "plan" else "plan"
            self.messages[0]["content"] = system_prompt()
            self.tui.notice("[已进入计划模式：只读调研，提交计划后需你批准]" if STATE["mode"] == "plan"
                            else "[已回到执行模式]")
            self.tui._ui(self.update_mode_ui)

        # ---- 快捷键 ----
        def action_toggle_plan(self):
            self._toggle_plan()

        def action_interrupt(self):
            if isinstance(self.screen, (ConfirmScreen, ChoiceScreen, AskScreen)):
                self.screen.dismiss(self.screen.default_answer)  # 先关掉对话框（视为拒绝）
            if self.busy:
                CANCEL.set()
                self.tui.warn("[正在中断…]")
                return
            now = time.time()
            if now - self.last_int < 2:
                self.exit()
            else:
                self.last_int = now
                self.tui.notice("再按一次 Ctrl+C 退出")

        def action_quit_app(self):
            CANCEL.set()
            self.exit()


def run_tui(messages):
    if not TEXTUAL_OK:
        sys.exit("全屏界面需要 textual：pip install textual")
    app = AgentApp(messages)
    app.run()
    print(f"会话已保存（{SESSION['id']}）。下次用 --resume 恢复。")
    print_usage()


def main():
    """命令行入口（pyproject 里的 tiny-agent 命令指向这里）。"""
    try:
        _main()
    except KeyboardInterrupt:
        sys.exit(130)
    except APIStatusError as e:
        code = getattr(e, "status_code", None)
        hint = {401: "API key 无效或已过期，请运行 tiny-agent --setup 重新配置。",
                402: "账户余额不足，请先充值。",
                404: "接口地址或模型名可能不对，请用 tiny-agent --show-config 检查。"}.get(code, "")
        sys.exit(f"请求失败（HTTP {code}）。{hint}")
    except APIConnectionError as e:
        sys.exit(f"网络连接失败：{e}。请检查网络和 API 地址（tiny-agent --show-config）。")


if __name__ == "__main__":
    main()
