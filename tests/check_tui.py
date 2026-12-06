import asyncio, os, sys, json, time, traceback
from types import SimpleNamespace as NS
from _setup import enter_sandbox
SANDBOX = enter_sandbox("ta_tui_", files={'calc.py': 'def add(a, b):\n    return a - b\n'})
from tiny_agent import cli as m

results = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if (extra and not cond) else ""))
    results.append(bool(cond)); return bool(cond)

def chunk(content=None, tcs=None, usage=None):
    if usage: return NS(usage=NS(prompt_tokens=usage, completion_tokens=5), choices=[])
    return NS(usage=None, choices=[NS(delta=NS(content=content, tool_calls=tcs))])
def call(id, name, args, idx=0): return NS(index=idx, id=id, function=NS(name=name, arguments=json.dumps(args, ensure_ascii=False)))
def calls(*cs): return chunk(tcs=list(cs))
def text_chunks(s, n=4): return [chunk(s[i:i+n]) for i in range(0, len(s), n)]

def scripted_client(main_script):
    it = iter(main_script)
    def create(**k):
        if k["messages"][0]["content"].startswith("你是一个调研子"):
            key = k["messages"][1]["content"]
            time.sleep(0.3)
            if k["messages"][-1]["role"] == "user":
                return iter([calls(call("g"+key[-2:], "grep", {"pattern": "add"})), chunk(usage=3)])
            return iter([chunk("结论：" + key), chunk(usage=3)])
        return iter(next(it) + [chunk(usage=100)])
    return NS(chat=NS(completions=NS(create=create)))

async def wait_until(pilot, pred, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred(): return True
        await pilot.pause(0.05)
    return False

def reset():
    open("calc.py","w").write("def add(a, b):\n    return a - b\n")
    for f in ("new2.py",):
        if os.path.exists(f): os.remove(f)
    m.STATE.update(mode="normal", tokens=0); m.TODOS.clear(); m.ALWAYS_ALLOW.clear(); m.CANCEL.clear()

async def submit(app, pilot, text):
    ta = app.query_one(m.PromptArea); ta.text = text
    await pilot.press("enter")

# ---------------- A. 主流程：流式、工具、确认弹窗、并行子Agent、清单、状态 ----------------
async def test_main_flow():
    reset()
    m.client = scripted_client([
        text_chunks("好的，先看看。\n\n```python\ndef f():\n    pass\n\n    return 1\n```\n\n- 项目一\n- 项目二") + [calls(call("1","grep",{"pattern":"a - b","path":"calc.py"}))],
        [calls(call("2","edit_file",{"path":"calc.py","old_string":"a - b","new_string":"a + b"}))],
        [calls(call("3","task",{"prompt":"调研 calc 模块"},0), call("4","task",{"prompt":"调研 src 目录"},1))],
        [calls(call("5","todo_write",{"todos":[{"content":"改代码","status":"completed"},{"content":"跑测试","status":"in_progress"}]}))],
        text_chunks("## 完成\n\n已修复 **calc.py**。"),
    ])
    messages = [{"role":"system","content":m.system_prompt()}]
    app = m.AgentApp(messages)
    async with app.run_test(size=(150, 50)) as pilot:
        ok("启动：各区域存在", all(app.query(sel) for sel in ("#chat", "#side", "#todo", "#subs", "#status", "#prompt")))
        ok("启动：横幅已显示", any("tiny-agent" in t for t in app.tui.transcript))
        ok("启动：核心 ui 已切换为 TextualUI", m.ui is app.tui)
        await submit(app, pilot, "修复 calc.py")
        got_modal = await wait_until(pilot, lambda: isinstance(app.screen, m.ConfirmScreen))
        ok("出现确认弹窗", got_modal)
        ok("弹窗期间任务阻塞等待", app.busy and "a + b" not in open("calc.py").read())
        await pilot.press("y")
        finished = await wait_until(pilot, lambda: not app.busy and any("完成" in t for t in app.tui.transcript[-6:]))
        ok("任务完成", finished, str(app.tui.transcript[-4:]))
        tr = "\n".join(app.tui.transcript)
        ok("用户输入已回显", "❯ 修复 calc.py" in tr)
        ok("流式文字：代码块完整", "def f():" in tr and "return 1" in tr and "项目二" in tr)
        ok("工具调用与结果预览", "● grep(a - b in calc.py)" in tr and "⎿ calc.py:2" in tr)
        ok("确认留有审计记录", "[确认] edit_file：已允许" in tr)
        ok("文件确实被修改", "a + b" in open("calc.py").read())
        ok("两个子Agent 在侧边栏", set(app.subs) >= {1, 2} and all(r["done"] for r in app.subs.values()), str(app.subs))
        ok("任务清单在侧边栏", [t["content"] for t in app.todos] == ["改代码", "跑测试"])
        ok("用量行含耗时", "本轮" in tr and "用量 ·" in tr)
        ok("状态面板反映用量", app.status_text().plain.count("次") >= 1 and "执行模式" in app.status_text().plain)
        ok("历史已更新（含 assistant 回复）", messages[-1]["role"] == "assistant")
        ok("会话已保存", len(m.list_sessions()) >= 1)
        # 拒绝路径
        m.client = scripted_client([[calls(call("6","write_file",{"path":"new2.py","content":"x = 1\n"}))], text_chunks("好的，没写。")])
        await submit(app, pilot, "写个文件")
        await wait_until(pilot, lambda: isinstance(app.screen, m.ConfirmScreen))
        ok("新建文件弹窗带预览", isinstance(app.screen, m.ConfirmScreen) and app.screen.body and "x = 1" in app.screen.body)
        await pilot.press("n")
        await wait_until(pilot, lambda: not app.busy)
        ok("拒绝后文件未创建", not os.path.exists("new2.py"))
        ok("拒绝有审计记录", "已拒绝" in "\n".join(app.tui.transcript))
    ok("退出后 ui 已还原", not isinstance(m.ui, m.TextualUI))

# ---------------- B. 计划模式：Shift+Tab 与审批弹窗 ----------------
async def test_plan_mode():
    reset()
    m.client = scripted_client([
        [calls(call("1","exit_plan_mode",{"plan":"## 计划\n1. 新建 new2.py\n2. 写测试"}))],
        text_chunks("计划已批准。"),
    ])
    app = m.AgentApp([{"role":"system","content":m.system_prompt()}])
    async with app.run_test(size=(150, 50)) as pilot:
        await pilot.press("shift+tab")
        await pilot.pause(0.1)
        ok("Shift+Tab 进入计划模式", m.STATE["mode"] == "plan" and "计划模式" in app.sub_title and app.query_one(m.PromptArea).has_class("plan"))
        await submit(app, pilot, "做个功能")
        got = await wait_until(pilot, lambda: isinstance(app.screen, m.ChoiceScreen))
        ok("出现计划审批弹窗", got and "新建 new2.py" in (app.screen.body_markdown or ""))
        await pilot.press("y")
        await wait_until(pilot, lambda: not app.busy)
        ok("批准后切回执行模式", m.STATE["mode"] == "normal" and "执行模式" in app.sub_title)
        await pilot.press("shift+tab"); await pilot.pause(0.05); await pilot.press("shift+tab"); await pilot.pause(0.05)
        ok("Shift+Tab 可反复切换", m.STATE["mode"] == "normal")

# ---------------- C. 输入框：换行、补全、历史 ----------------
async def test_input():
    reset()
    app = m.AgentApp([{"role":"system","content":m.system_prompt()}])
    async with app.run_test(size=(150, 50)) as pilot:
        ta = app.query_one(m.PromptArea)
        await pilot.press("a", "ctrl+j", "b")
        ok("Ctrl+J 换行", ta.text == "a\nb", repr(ta.text))
        ta.clear()
        await pilot.press("slash", "p", "l"); await pilot.pause(0.05)
        ok("输入 /pl 时提示 /plan", "/plan" in app.hint_text and "/sessions" not in app.hint_text, app.hint_text)
        await pilot.press("tab"); await pilot.pause(0.05)
        ok("Tab 补全为 /plan", ta.text == "/plan", repr(ta.text))
        ta.clear()
        ta.text = "看看 @ca"; ta.move_cursor(ta.document.end)
        await pilot.press("tab"); await pilot.pause(0.05)
        ok("Tab 补全 @ 文件", ta.text == "看看 @calc.py", repr(ta.text))
        ta.clear()
        await pilot.press("enter"); await pilot.pause(0.05)
        ok("空输入不提交", not app.busy)
        await submit(app, pilot, "/help")
        await wait_until(pilot, lambda: not app.busy)
        ok("/help 在对话区输出", any("帮助" in t for t in app.tui.transcript))
        await pilot.press("up"); await pilot.pause(0.05)
        ok("↑ 取回上一条输入", ta.text == "/help", repr(ta.text))
        await pilot.press("down"); await pilot.pause(0.05)
        ok("↓ 回到空输入", ta.text == "", repr(ta.text))
        await submit(app, pilot, "/export")
        await wait_until(pilot, lambda: not app.busy)
        ok("/export 写出文件", os.path.exists(os.path.join(m.ROOT, ".tiny-agent", "transcripts", m.SESSION["id"] + ".md")))
        await submit(app, pilot, "# 测试用的记忆")
        await wait_until(pilot, lambda: not app.busy)
        ok("# 记忆写入 AGENT.md", "测试用的记忆" in open("AGENT.md").read())
        os.remove("AGENT.md")

# ---------------- D. 中断与忙碌拒绝 ----------------
async def test_interrupt():
    reset()
    def slow(**k):
        def gen():
            for i in range(200):
                time.sleep(0.05); yield chunk(f"字{i} ")
            yield chunk(usage=1)
        return gen()
    m.client = NS(chat=NS(completions=NS(create=slow)))
    messages = [{"role":"system","content":m.system_prompt()}]
    app = m.AgentApp(messages)
    async with app.run_test(size=(150, 50)) as pilot:
        await submit(app, pilot, "写一篇长文")
        await wait_until(pilot, lambda: app.live is not None)
        ok("生成中显示实时区块", app.live is not None and app.busy)
        await submit(app, pilot, "再来一个")
        await pilot.pause(0.1)
        ok("忙碌时拒绝新任务", any("还在进行" in t for t in app.tui.transcript))
        t0 = time.time()
        await pilot.press("ctrl+c")
        stopped = await wait_until(pilot, lambda: not app.busy, timeout=10)
        ok("Ctrl+C 中断后台任务", stopped and time.time() - t0 < 3, f"{time.time()-t0:.1f}s")
        ok("中断后对话回滚", len(messages) == 1, str(len(messages)))
        ok("中断有提示", any("已中断" in t for t in app.tui.transcript))
        ok("实时区块已收尾", app.live is None and app.activity == "")
        # 中断后还能继续使用
        m.client = scripted_client([text_chunks("我还在。")])
        await submit(app, pilot, "还在吗")
        await wait_until(pilot, lambda: not app.busy)
        ok("中断后可继续对话", any("我还在" in t for t in app.tui.transcript))

# ---------------- E. 空闲时连按两次 Ctrl+C 退出 ----------------
async def test_quit():
    reset()
    app = m.AgentApp([{"role":"system","content":m.system_prompt()}])
    async with app.run_test(size=(150, 50)) as pilot:
        await pilot.press("ctrl+c"); await pilot.pause(0.05)
        ok("第一次只提示", any("再按一次" in t for t in app.tui.transcript) and not getattr(app, "_exit", False))
        await pilot.press("ctrl+c"); await pilot.pause(0.3)
        ok("第二次退出", getattr(app, "_exit", False) is True)

for name, fn in [("A", test_main_flow), ("B", test_plan_mode), ("C", test_input), ("D", test_interrupt), ("E", test_quit)]:
    print(f"\n--- {name} ---")
    try:
        asyncio.run(fn())
    except Exception:
        traceback.print_exc(); ok(f"{name} 无异常", False)
print(f"\n{sum(results)}/{len(results)} 通过")
sys.exit(0 if all(results) else 1)
