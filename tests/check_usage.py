import os, sys, io, contextlib
from _setup import enter_sandbox
SANDBOX = enter_sandbox("ta_usage_", files={})
from tiny_agent import cli as m
from rich.console import Console
m.USAGE.update(requests=70, prompt=400000, completion=20000)
since = dict(m.USAGE)
m.USAGE.update(requests=73, prompt=442426, completion=21611)       # 本轮新增 3 次、42426、1611
buf = io.StringIO(); m.ui.console = Console(file=buf, width=140, color_system=None, highlight=False); m.ui.rich = True
m.print_usage(7.9, since)
rich_line = buf.getvalue().strip()
print(rich_line)
m.print_usage(7.9)           # 不带快照（如 /usage 命令）：仍是累计
print(buf.getvalue().strip().splitlines()[-1])
m.ui.rich = False
cap = io.StringIO()
with contextlib.redirect_stdout(cap): m.print_usage(7.9, since)
from tiny_agent import evals as eval_agent
print(cap.getvalue().strip())
ok = ("本轮 3 次请求" in rich_line and "输入 42426" in rich_line and "累计 73 次请求" in rich_line and "7.9s" in rich_line
      and bool(eval_agent.USAGE_RE.search(cap.getvalue())) and eval_agent.USAGE_RE.search(cap.getvalue()).groups() == ("73", "442426", "21611"))
print("PASS 用量显示：本轮 + 累计，纯文本格式不变" if ok else "FAIL 用量显示")
print(f"{int(ok)}/1 通过")
sys.exit(0 if ok else 1)
