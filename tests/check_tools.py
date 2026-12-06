import os, sys, json, re, io, contextlib
from types import SimpleNamespace as NS
from _setup import enter_sandbox
SANDBOX = enter_sandbox("ta_tools_", files={})
from tiny_agent import cli as m
m.ui.rich = False
results = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if (extra and not cond) else "")); results.append(bool(cond))

# ===== 1. read_file 分页 =====
big = "\n".join(f"line {i} " + "x" * 90 for i in range(1, 2001))   # 2000 行，每行约 100 字符 -> 20 万字符
open("big.txt", "w").write(big)
r = m.do_read({"path": "big.txt"})
ok("默认读取带行号", r.splitlines()[0].strip().startswith("1\tline 1 "))
ok("被字符上限截断时给出续读 offset", re.search(r"还有 \d+ 行未显示，用 offset=(\d+) 继续读取", r) is not None)
ok("单次返回不超过上限", len(r) < m.READ_CHARS + 400, str(len(r)))
# 按提示一路翻页，必须不重不漏地读完整个文件
seen, offset, calls = [], 1, 0
while True:
    out = m.do_read({"path": "big.txt", "offset": offset}); calls += 1
    body = [l for l in out.splitlines() if re.match(r"\s*\d+\t", l)]
    seen += [int(l.split("\t")[0]) for l in body]
    mt = re.search(r"用 offset=(\d+) 继续读取", out)
    if not mt: break
    offset = int(mt.group(1))
ok("按提示翻页能读完整个文件（不重不漏）", seen == list(range(1, 2001)), f"{len(seen)} 行, {calls} 次")
ok("2000 行大文件翻页次数合理", calls <= 12, str(calls))
r = m.do_read({"path": "big.txt", "offset": 1990, "limit": 100})
ok("读到文件末尾有提示", "已到文件末尾" in r and r.splitlines()[0].strip().startswith("1990\t"))
ok("offset 越界报错", "超出文件范围" in m.do_read({"path": "big.txt", "offset": 5000}))
r = m.do_read({"path": "big.txt", "offset": 10, "limit": 3})
ok("limit 生效", len([l for l in r.splitlines() if re.match(r"\s*\d+\t", l)]) == 3 and "offset=13" in r)
open("empty.txt", "w").write("")
ok("空文件", m.do_read({"path": "empty.txt"}) == "(空文件)")
open("long.txt", "w").write("a" * 5000 + "\nsecond")
r = m.do_read({"path": "long.txt"})
ok("超长行被截断并提示", "本行过长" in r and "second" in r)
open("small.txt", "w").write("hi\nthere\n")
ok("小文件无多余提示", "[" not in m.do_read({"path": "small.txt"}))
ok("工具定义含 offset/limit", set(m.BASE_TOOLS[0]["function"]["parameters"]["properties"]) == {"path", "offset", "limit"})
ok("提示词教模型分段读取", "offset / limit" in m.SYSTEM and "offset / limit" in m.SUB_SYSTEM)

# ===== 1b. grep 的 path 可以是单个文件（再配合 offset 读取） =====
r = m.do_grep({"pattern": r"^line 1500 ", "path": "big.txt"})
ok("grep 指向单个文件能命中并给出行号", r.startswith("big.txt:1500:"), r)
ok("grep 指向单个文件无匹配", m.do_grep({"pattern": "不存在的内容", "path": "big.txt"}) == "(没有匹配)")
ok("grep 指向目录仍然可用", m.do_grep({"pattern": r"^line 7 ", "path": "."}).startswith("big.txt:7:"))
ok("grep 越界路径仍被拒绝", "超出工作目录" in m.execute_tool("grep", {"pattern": "x", "path": "../"}))
# 模型的典型流程：grep 定位行号 -> 按行范围读取
ln = int(re.match(r"big.txt:(\d+):", m.do_grep({"pattern": r"^line 1234 ", "path": "big.txt"})).group(1))
seg = m.do_read({"path": "big.txt", "offset": max(1, ln - 2), "limit": 5})
ok("grep 定位 + 分段读取 能取回目标行", "line 1234 " in seg and seg.count("\t") == 5, seg[:80])

# ===== 2. bash 截断提示 =====
m.AUTO_YES = True
r = m.do_bash({"command": "python -c \"print('y'*30000)\""})
ok("bash 输出截断有提示", "已截断，共 3" in r and len(r) < 20300, r[-80:])

# ===== 3. 压缩两步 =====
class Boom:
    def create(self, **k): raise AssertionError("不该调用模型做摘要")
def mk(n_big, size):
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "写文档"}]
    for i in range(n_big):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": str(i), "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "tool_call_id": str(i), "content": "X" * size})
    for i in range(3):   # 末尾保留区
        msgs.append({"role": "assistant", "content": f"tail{i}"}); msgs.append({"role": "user", "content": "u"})
    return msgs
m.client = NS(chat=NS(completions=Boom()))
msgs = mk(3, 20000)
before = len(json.dumps(msgs))
out = m.compact(msgs)
ok("第一步：只精简大输出，不调用模型", out is msgs and len(json.dumps(out)) < before / 5)
ok("精简后保留头部和说明", all(x["content"].startswith("X") and "省略了" in x["content"] for x in out if x["role"] == "tool"))
ok("末尾保留区原样", [x["content"] for x in out[-6:] if x["role"] == "assistant"] == ["tail0", "tail1", "tail2"])
# 精简后仍然太大 -> 走摘要
m.COMPACT_TOKENS = 1000
called = {"n": 0}
def create(**k): called["n"] += 1; return NS(choices=[NS(message=NS(content="SUMMARY"))])
m.client = NS(chat=NS(completions=NS(create=create)))
out2 = m.compact(mk(3, 20000))
ok("第二步：仍然太大才让模型总结", called["n"] == 1 and out2[1]["content"].endswith("SUMMARY") and out2[0]["role"] == "system")
m.COMPACT_TOKENS = 50000

# ===== 4. 重复检测与步数上限 =====
def chunk(content=None, tcs=None, usage=None):
    if usage: return NS(usage=NS(prompt_tokens=usage, completion_tokens=1), choices=[])
    return NS(usage=None, choices=[NS(delta=NS(content=content, tool_calls=tcs))])
def tc(i, id, name, args): return NS(index=i, id=id, function=NS(name=name, arguments=json.dumps(args)))
counter = {"n": 0}
def always_same(**k):
    counter["n"] += 1
    return iter([chunk(tcs=[tc(0, f"c{counter['n']}", "read_file", {"path": "small.txt"})]), chunk(usage=1)])
m.client = NS(chat=NS(completions=NS(create=always_same)))
msgs = [{"role": "system", "content": "s"}]
cap = io.StringIO()
with contextlib.redirect_stdout(cap):
    m.run_turn(msgs, "x")
tools = [x["content"] for x in msgs if x["role"] == "tool"]
ok("前两次不提示", "[提示：" not in tools[0] and "[提示：" not in tools[1])
ok("第 3 次起提示换思路", "[提示：你已用完全相同" in tools[2] and "3 次" in tools[2])
ok("重复提示逐次累加", "4 次" in tools[3])
ok("终端有重复告警", "检测到重复调用" in cap.getvalue())
ok("默认步数上限 30 并提示继续", len(tools) == 30 and "30 步上限" in cap.getvalue() and "继续" in cap.getvalue(), str(len(tools)))
ok("撞上限后历史完整（可继续）", msgs[-1]["role"] == "tool")

# --max-steps 通过 main 生效
counter["n"] = 0
sys.argv = ["x", "--max-steps", "4", "--yes", "任务"]
cap = io.StringIO()
with contextlib.redirect_stdout(cap):
    m.main()
ok("--max-steps 4 只跑 4 步", counter["n"] == 4 and "4 步上限" in cap.getvalue(), str(counter["n"]))
m.MAX_STEPS = 30
# 子 Agent 仍然用自己的上限
counter["n"] = 0
sub = [{"role": "system", "content": "s"}, {"role": "user", "content": "p"}]
with contextlib.redirect_stdout(io.StringIO()):
    res = m.run_loop(sub, m.READ_ONLY_TOOLS, m.READ_ONLY, tag="  │ 子Agent#9", show=False, max_steps=m.SUB_MAX_STEPS)
ok("子 Agent 上限 15 步", counter["n"] == 15 and "已达到最大步数" in res, str(counter["n"]))

print(f"\n{sum(results)}/{len(results)} 通过")
sys.exit(0 if all(results) else 1)
