import io, re, os, sys, json, time, builtins, contextlib
from types import SimpleNamespace as NS
from _setup import enter_sandbox
SANDBOX = enter_sandbox("ta_ui_", files={'calc.py': 'def add(a, b):\n    return a - b\n', 'src/util.py': 'x=1\n', 'README.md': 'hi\n'})
from tiny_agent import cli as m
from rich.console import Console
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
ok = lambda name, cond: (print(("PASS " if cond else "FAIL ") + name), cond)[1]
results = []
open("calc.py","w").write("def add(a, b):\n    return a - b\n")
if os.path.exists("new_mod.py"): os.remove("new_mod.py")

# ---------- 1. prompt_toolkit 输入：用管道模拟按键 ----------
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
with create_pipe_input() as inp:
    sess = m.build_prompt_session(input=inp, output=DummyOutput())
    inp.send_text("hello\r");            results.append(ok("普通输入", sess.prompt() == "hello"))
    inp.send_text("a\x1b\rb\r");         results.append(ok("Alt+Enter 换行", sess.prompt() == "a\nb"))
    inp.send_text("a\\\rb\r");           results.append(ok("行尾反斜杠换行", sess.prompt() == "a\nb"))
    m.STATE["mode"] = "normal"
    inp.send_text("\x1b[Zx\r");          r = sess.prompt()
    results.append(ok("Shift+Tab 切换模式", r == "x" and m.STATE["mode"] == "plan"))
    inp.send_text("\x1b[Zy\r");          r = sess.prompt()
    results.append(ok("Shift+Tab 再切回", r == "y" and m.STATE["mode"] == "normal"))
    inp.send_text("line1\nline2\r");     r = sess.prompt()   # 粘贴多行
    results.append(ok("粘贴多行不被截断", r == "line1\nline2"))
    inp.send_text("up\r");               sess.prompt()
    results.append(ok("历史文件写入", os.path.exists(".tiny-agent/history")))

# ---------- 2. 补全 ----------
from prompt_toolkit.document import Document
from prompt_toolkit.completion import CompleteEvent
comp = m.InputCompleter()
def comps(t): return [c.text for c in comp.get_completions(Document(t), CompleteEvent())]
results.append(ok("/pl 补全", comps("/pl") == ["/plan"]))
results.append(ok("/ 列出全部命令", set(comps("/")) == set(m.SLASH_COMMANDS)))
results.append(ok("@ca 补全文件", "@calc.py" in comps("看看 @ca")))
results.append(ok("@sr 目录带斜杠且在前", comps("@s")[:1] == ["@src/"]))
results.append(ok("@src/ 补全子目录", "@src/util.py" in comps("@src/")))
results.append(ok("@../ 越界不补全", comps("@../") == []))
results.append(ok("普通文本不补全", comps("你好 world") == []))
m.STATE["mode"] = "plan"; m.STATE["tokens"] = 25000
tb = "".join(t for _, t in m.toolbar())
results.append(ok("状态栏内容", "计划模式" in tb and "50%" in tb and m.MODEL in tb))
m.STATE["mode"] = "normal"; m.STATE["tokens"] = 0

# ---------- 3. rich 模式完整流程（强制终端） ----------
def chunk(content=None, tcs=None, usage=None):
    if usage: return NS(usage=NS(prompt_tokens=usage, completion_tokens=5), choices=[])
    return NS(usage=None, choices=[NS(delta=NS(content=content, tool_calls=tcs))])
def call(id, name, args, idx=0): return NS(index=idx, id=id, function=NS(name=name, arguments=json.dumps(args, ensure_ascii=False)))
def calls(*cs): return chunk(tcs=list(cs))

main_script = iter([
    [calls(call("1","write_file",{"path":"new_mod.py","content":"def hello():\n    return 'hi'\n"}))],
    [calls(call("2","write_file",{"path":"calc.py","content":"def add(a, b):\n    return a + b\n"}))],
    [calls(call("3","run_bash",{"command":"sleep 1.2 && echo done"}))],
    [calls(call("4","task",{"prompt":"调研 calc 模块"},0), call("5","task",{"prompt":"调研 src 目录"},1))],
    [chunk("全部完成。")],
])
sub_state = {}
def create(**k):
    sysmsg = k["messages"][0]["content"]
    if sysmsg.startswith("你是一个调研子"):
        key = k["messages"][1]["content"]
        step = sub_state.get(key, 0); sub_state[key] = step + 1
        time.sleep(0.4)
        if step == 0: return iter([calls(call("g"+key[-3:],"grep",{"pattern":"add"})), chunk(usage=3)])
        return iter([chunk("结论：" + key), chunk(usage=3)])
    return iter(next(main_script) + [chunk(usage=100)])
m.client = NS(chat=NS(completions=NS(create=create)))
buf = io.StringIO()
m.ui.console = Console(file=buf, force_terminal=True, width=100, color_system="truecolor", highlight=False)
m.ui.rich = True
m.ui.console.input = lambda *a, **k: "y"
msgs = [{"role":"system","content":m.system_prompt()}]
t0 = time.time(); m.run_turn(msgs, "做点事"); m.print_usage(time.time() - t0)
raw = buf.getvalue(); out = ANSI.sub("", raw).replace("\r", "")
results += [
 ok("新建文件预览", "新建 new_mod.py" in out and "def hello():" in out),
 ok("覆盖文件显示 diff", "覆盖 calc.py" in out and "+    return a + b" in out),
 ok("文件确实写入", "a + b" in open("calc.py").read() and os.path.exists("new_mod.py")),
 ok("bash 耗时显示", re.search(r"\(1\.\d+s\)", out) is not None),
 ok("子Agent 进度表", "子Agent" in out and "#1" in out and "#2" in out and "完成：内部" in out),
 ok("子Agent 不再单独刷屏", "┌ 子Agent" not in out),
 ok("两个子Agent 并行", out.count("调研 calc 模块") >= 1 and out.count("调研 src 目录") >= 1),
 ok("用量行含本轮耗时", "本轮" in out and "用量 ·" in out),
 ok("last_output 记录", m.ui.last_output is not None and m.ui.last_output[0] in ("run_bash", "write_file")),
]
# /expand
buf.truncate(0); buf.seek(0)
m.ui.last_output = ("run_bash", "\n".join(f"line {i}" for i in range(500)))
m.ui.expand()
e = ANSI.sub("", buf.getvalue())
results.append(ok("/expand 显示全文并截断到 300 行", "line 299" in e and "line 300" not in e and "还有 200 行" in e))
buf.truncate(0); buf.seek(0); m.ui.help()
results.append(ok("/help 面板", "Shift+Tab" in ANSI.sub("", buf.getvalue()) and "/expand" in ANSI.sub("", buf.getvalue())))

# ---------- 4. 子Agent 异常时进度表也要收尾 ----------
m.ui.board = m.SubBoard(m.ui)
def boom(**k): raise RuntimeError("api down")
m.client = NS(chat=NS(completions=NS(create=boom)))
try: m.do_task({"prompt": "会失败的调研"})
except RuntimeError: pass
results.append(ok("子Agent 失败后 Live 已关闭", m.ui.board.live is None and m.ui.board.active == 0))

# ---------- 5. plain 模式与评测脚本兼容 ----------
m.ui.board = m.SubBoard(m.ui)
main_script = iter([[calls(call("1","task",{"prompt":"p1"}))], [chunk("完成")]])
sub_state.clear(); m.client = NS(chat=NS(completions=NS(create=create)))
m.ui.rich = False
cap = io.StringIO()
with contextlib.redirect_stdout(cap):
    msgs = [{"role":"system","content":m.system_prompt()}]
    m.run_turn(msgs, "x"); m.print_usage()
po = cap.getvalue()
from tiny_agent import evals as eval_agent
results += [ok("plain：[模型] 标记", "[模型]" in po), ok("plain：用量格式", bool(eval_agent.USAGE_RE.search(po))),
            ok("plain：子Agent 文本行", "┌ 子Agent#" in po and "└ 子Agent#" in po)]

# ---------- 6. REPL 主循环：Ctrl+C 双击退出、Shift+Tab 模式同步 ----------
clock = {"t": 1000.0}
m.time.time = lambda: clock["t"]            # 用假时钟精确控制 2 秒窗口
seq = iter([("KI", 0), ("/help", 0), ("SHIFT", 0), ("/todo", 0), ("KI", 10), ("KI", 0.5), ("NEVER", 0)])
def fake_read(plan_mode):
    v, dt = next(seq)
    clock["t"] += dt
    if v == "SHIFT": m.STATE["mode"] = "plan"; return ""
    if v == "KI": raise KeyboardInterrupt
    return v
m.ui.read_input = fake_read
sys.argv = ["x"]; cap = io.StringIO(); m.STATE["mode"] = "normal"
with contextlib.redirect_stdout(cap):
    m.main()
mo = cap.getvalue()
results += [ok("第一次 Ctrl+C 只提示", mo.count("再按一次 Ctrl+C") == 2),   # 两次间隔 >2 秒，各提示一次
            ok("模式同步通知", "已进入计划模式" in mo),
            ok("/help 在循环里可用", "/expand" in mo),
            ok("两秒内连按两次才退出（NEVER 没被读取）", next(seq)[0] == "NEVER")]
print(f"\n{sum(results)}/{len(results)} 通过")
sys.exit(0 if all(results) else 1)
