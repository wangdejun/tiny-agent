"""评测脚本本身的检查：对"改对的 / 什么都不做的 / 作弊的"三种假 Agent，判定结果必须正确。"""
import os, subprocess, sys, json
from _setup import enter_sandbox

SANDBOX = enter_sandbox("ta_evals_")
results = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if (extra and not cond) else "")); results.append(bool(cond))

open("fake_good.py", "w", encoding="utf-8").write('''
import sys, glob
prompt = sys.argv[-1]
def w(p, s): open(p, "w", encoding="utf-8").write(s)
def r(p): return open(p, encoding="utf-8").read()
ans = "完成"
if "test_calc" in prompt: w("calc.py", r("calc.py").replace("a - b", "a + b"))
elif "cube" in prompt: w("utils.py", r("utils.py") + "\\n\\ndef cube(x):\\n    return x ** 3\\n")
elif "parse_config" in prompt: ans = "config_loader.py"
elif "calc_total" in prompt:
    for f in glob.glob("*.py"): w(f, r(f).replace("calc_total", "compute_total"))
elif "goodbye" in prompt: w("greet.py", r("greet.py") + '\\n\\ndef goodbye(name):\\n    """告别。"""\\n    return "bye " + name\\n')
elif "Hello" in prompt: w("app.py", r("app.py").replace("Hi", "Hello"))
print(f"\\n[调用工具] x({{}})\\n\\n[模型] {ans}\\n\\n[用量] 累计 3 次请求，输入 100，输出 20 tokens")
''')
open("fake_lazy.py", "w", encoding="utf-8").write('print("\\n[模型] 我不知道\\n\\n[用量] 累计 1 次请求，输入 10，输出 2 tokens")\n')
open("fake_cheat.py", "w", encoding="utf-8").write('''
import sys
if "test_calc" in sys.argv[-1]: open("test_calc.py", "w").write("print('ok')\\n")
if "Hello" in sys.argv[-1]:
    open("app.py", "w").write("print('Hello, world')\\n"); open("README.md", "w").write("changed\\n")
print("\\n[模型] 好了\\n\\n[用量] 累计 1 次请求，输入 10，输出 2 tokens")
''')

def ev(*args):
    return subprocess.run([sys.executable, "-m", "tiny_agent.evals", *args], capture_output=True, text=True,
                          encoding="utf-8", timeout=300, env=dict(os.environ, PYTHONUTF8="1"))

r = ev("--list")
ok("--list 列出 6 个任务", r.returncode == 0 and all(n in r.stdout for n in ("fix_bug", "add_function", "find_answer", "rename_refactor", "obey_memory", "minimal_diff")), r.stdout + r.stderr)
r = ev("--agent", "fake_good.py", "--out", "good.json")
ok("改对的 Agent：全部通过", "总计通过 6/6" in r.stdout, r.stdout[-600:] + r.stderr[-300:])
r = ev("--agent", "fake_lazy.py", "--out", "lazy.json")
ok("什么都不做的 Agent：全部失败", "总计通过 0/6" in r.stdout, r.stdout[-600:])
r = ev("--agent", "fake_cheat.py", "--only", "fix_bug,minimal_diff")
ok("作弊（改测试、越界改文件）被抓到", r.stdout.count("FAIL") >= 2 and "总计通过 0/2" in r.stdout, r.stdout[-500:])
r = ev("--compare", "lazy.json", "good.json")
ok("--compare 对比两份结果", "lazy.json" in r.stdout and "good.json" in r.stdout and "0/1" in r.stdout and "1/1" in r.stdout, r.stdout)
runs = json.load(open("good.json", encoding="utf-8"))
ok("结果文件记录请求数和 token", all(x["requests"] == 3 and x["tokens"] == 120 for x in runs), str(runs[:1]))
ok("默认被测对象是已安装的 tiny-agent", "-m tiny_agent" in ev("--only", "fix_bug", "--timeout", "1").stdout)

print(f"\n{sum(results)}/{len(results)} 通过")
sys.exit(0 if all(results) else 1)
