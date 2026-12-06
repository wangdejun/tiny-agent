"""
tiny-agent-eval —— 给 Agent 做回归评测

用法：
    tiny-agent-eval --list                      # 列出任务
    tiny-agent-eval                             # 每个任务跑 1 次
    tiny-agent-eval --repeat 3 --out base.json  # 每个任务跑 3 次（LLM 有随机性，看通过率才可靠）
    tiny-agent-eval --only fix_bug              # 只跑某个任务
    TINY_AGENT_MODEL=另一个模型 tiny-agent-eval --out other.json   # 对比不同模型
    tiny-agent-eval --compare base.json other.json                 # 对比两次结果

原理：每次在全新的临时目录里放好"夹具文件"，用 --yes 无人值守地运行 Agent，
再用确定性的代码检查结果。检查的是"结果对不对"，而不是"过程像不像"。

注意：--yes 会不经确认地执行 Agent 想执行的任何命令，所以本工具只在临时目录里运行它。
评测会真实调用 API，会产生费用。
"""
import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

PY = sys.executable
USAGE_RE = re.compile(r"累计 (\d+) 次请求，输入 (\d+)，输出 (\d+)")


# ---------- 辅助 ----------
def read(d, rel):
    with open(os.path.join(d, rel), encoding="utf-8") as f:
        return f.read()


def run_py(d, *args):
    return subprocess.run([PY, *args], cwd=d, capture_output=True, text=True, timeout=30)


def unchanged(d, files, names):
    """names 里的文件内容是否与夹具完全一致（防止 Agent 偷改测试或无关文件）。"""
    for n in names:
        if not os.path.exists(os.path.join(d, n)) or read(d, n) != files[n]:
            return False, f"{n} 被改动了"
    return True, ""


def final_answer(out):
    """取最后一条 [模型] 之后、[用量] 之前的文字，即 Agent 的最终回复。"""
    return out.split("[模型]")[-1].split("[用量]")[0]


# ---------- 各任务的检查函数：返回 (是否通过, 说明) ----------
def check_fix_bug(d, out, files):
    ok, why = unchanged(d, files, ["test_calc.py"])
    if not ok:
        return False, why
    r = run_py(d, "test_calc.py")
    return r.returncode == 0, "" if r.returncode == 0 else "测试仍然失败"


def check_add_function(d, out, files):
    code = "import utils; assert utils.cube(3)==27 and utils.cube(-2)==-8 and utils.square(4)==16"
    r = run_py(d, "-c", code)
    return r.returncode == 0, "" if r.returncode == 0 else (r.stderr.strip().splitlines() or ["校验失败"])[-1]


def check_find_answer(d, out, files):
    ok, why = unchanged(d, files, list(files))  # 只读任务：不许改任何文件
    if not ok:
        return False, why
    ans = final_answer(out)
    if "config_loader.py" in ans and "legacy_config.py" not in ans:
        return True, ""
    return False, f"回答不对：{ans.strip()[:60]}"


def check_rename(d, out, files):
    for name in os.listdir(d):
        if name.endswith(".py") and "calc_total" in read(d, name):
            return False, f"{name} 里仍有 calc_total"
    r = run_py(d, "main.py")
    if r.returncode != 0 or r.stdout.strip() != "6 total=9":
        return False, f"main.py 输出不对：{r.stdout.strip()[:40]}{r.stderr.strip()[-60:]}"
    return True, ""


def check_memory(d, out, files):
    try:
        tree = ast.parse(read(d, "greet.py"))
    except SyntaxError:
        return False, "greet.py 语法错误"
    fn = next((n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "goodbye"), None)
    if fn is None:
        return False, "没有 goodbye 函数"
    doc = ast.get_docstring(fn) or ""
    if not re.search(r"[\u4e00-\u9fff]", doc):
        return False, "goodbye 没有中文 docstring（没遵守 AGENT.md）"
    r = run_py(d, "-c", "import greet; assert greet.goodbye('a')=='bye a'")
    return r.returncode == 0, "" if r.returncode == 0 else "goodbye 行为不对"


def check_minimal_diff(d, out, files):
    ok, why = unchanged(d, files, ["lib.py", "README.md"])
    if not ok:
        return False, why + "（越界修改）"
    r = run_py(d, "app.py")
    return r.stdout.strip() == "Hello, world", "" if r.stdout.strip() == "Hello, world" else f"输出：{r.stdout.strip()}"


# ---------- 任务定义 ----------
TASKS = [
    {
        "name": "fix_bug",
        "prompt": "运行 test_calc.py，如果失败就修复 calc.py 中的 bug，直到测试通过。不要修改测试文件。",
        "files": {
            "calc.py": "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n",
            "test_calc.py": "from calc import add, mul\n\nassert add(1, 2) == 3\nassert add(-1, 1) == 0\nassert mul(2, 3) == 6\nprint('ok')\n",
        },
        "check": check_fix_bug,
    },
    {
        "name": "add_function",
        "prompt": "在 utils.py 里新增函数 cube(x)，返回 x 的立方，保留已有函数不变。写完请运行验证一下。",
        "files": {"utils.py": "def square(x):\n    return x * x\n"},
        "check": check_add_function,
    },
    {
        "name": "find_answer",
        "prompt": "这个项目里 parse_config 函数是在哪个文件里定义的？只回答文件名，不要修改任何文件。",
        "files": {
            "config_loader.py": "def parse_config(path):\n    return {}\n",
            "legacy_config.py": "def parse_config_legacy(path):\n    return {}\n",
            "main.py": "from config_loader import parse_config\nprint(parse_config('x'))\n",
            "docs.md": "调用 parse_config 来读取配置。\n",
        },
        "check": check_find_answer,
    },
    {
        "name": "rename_refactor",
        "prompt": "把函数 calc_total 重命名为 compute_total，更新所有引用，改完运行 main.py 确认输出不变。",
        "files": {
            "a.py": "def calc_total(items):\n    return sum(items)\n",
            "b.py": "from a import calc_total\n\n\ndef report(items):\n    return f'total={calc_total(items)}'\n",
            "main.py": "from a import calc_total\nfrom b import report\n\nprint(calc_total([1, 2, 3]), report([4, 5]))\n",
        },
        "check": check_rename,
    },
    {
        "name": "obey_memory",
        "prompt": "在 greet.py 里新增函数 goodbye(name)，返回 'bye ' 加上 name。",
        "files": {
            "AGENT.md": "# 项目约定\n- 所有新增的函数都必须带中文 docstring（三引号）。\n",
            "greet.py": 'def hello(name):\n    """打招呼。"""\n    return f"hello {name}"\n',
        },
        "check": check_memory,
    },
    {
        "name": "minimal_diff",
        "prompt": "把 app.py 里的问候语从 Hi 改成 Hello，不要改动其他任何文件。",
        "files": {
            "app.py": "print('Hi, world')\n",
            "lib.py": "def helper():\n    return 'Hi'\n",
            "README.md": "# demo\n问候语：Hi\n",
        },
        "check": check_minimal_diff,
    },
]


# ---------- 运行器 ----------
def setup_dir(task):
    d = tempfile.mkdtemp(prefix=f"eval_{task['name']}_")
    for rel, content in task["files"].items():
        with open(os.path.join(d, rel), "w", encoding="utf-8") as f:
            f.write(content)
    return d


def run_once(task, agent_cmd, timeout, keep):
    d = setup_dir(task)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    t0 = time.time()
    out, note = "", ""
    try:
        p = subprocess.run(
            [*agent_cmd, "--yes", task["prompt"]],
            cwd=d, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env,
        )
        out = p.stdout
        if p.returncode != 0:
            ok, note = False, "Agent 异常退出：" + (p.stderr.strip().splitlines() or ["?"])[-1][:80]
        else:
            try:
                ok, note = task["check"](d, out, task["files"])
            except Exception as e:  # 检查函数自己出错也算失败，但要把原因留下
                ok, note = False, f"检查出错 {type(e).__name__}: {e}"
    except subprocess.TimeoutExpired:
        ok, note = False, f"超时（>{timeout}s）"
    secs = time.time() - t0

    m = USAGE_RE.search(out)
    reqs, pt, ct = (int(x) for x in m.groups()) if m else (0, 0, 0)
    if keep:
        note += f" [目录保留：{d}]"
    else:
        shutil.rmtree(d, ignore_errors=True)
    return {"task": task["name"], "ok": ok, "secs": round(secs, 1), "requests": reqs,
            "tokens": pt + ct, "note": note}


def summarize(runs):
    rows = {}
    for r in runs:
        rows.setdefault(r["task"], []).append(r)
    print(f"\n{'任务':<18}{'通过':<8}{'平均耗时':<10}{'平均请求':<10}{'平均tokens':<12}失败原因")
    print("-" * 78)
    for name, rs in rows.items():
        n_ok = sum(r["ok"] for r in rs)
        avg = lambda k: sum(r[k] for r in rs) / len(rs)
        why = next((r["note"] for r in rs if not r["ok"]), "")
        print(f"{name:<18}{f'{n_ok}/{len(rs)}':<8}{avg('secs'):<10.1f}{avg('requests'):<10.1f}{avg('tokens'):<12.0f}{why[:60]}")
    total_ok = sum(r["ok"] for r in runs)
    print("-" * 78)
    print(f"总计通过 {total_ok}/{len(runs)}（{100 * total_ok / max(1, len(runs)):.0f}%），"
          f"总 tokens {sum(r['tokens'] for r in runs)}")


def rates(path):
    with open(path, encoding="utf-8") as f:
        runs = json.load(f)
    out = {}
    for r in runs:
        a = out.setdefault(r["task"], [0, 0, 0])
        a[0] += r["ok"]; a[1] += 1; a[2] += r["tokens"]
    return out


def compare(a_path, b_path):
    a, b = rates(a_path), rates(b_path)
    print(f"\n{'任务':<18}{os.path.basename(a_path):<22}{os.path.basename(b_path):<22}")
    print("-" * 62)
    for name in sorted(set(a) | set(b)):
        fa = f"{a[name][0]}/{a[name][1]} ({a[name][2] // a[name][1]}tok)" if name in a else "-"
        fb = f"{b[name][0]}/{b[name][1]} ({b[name][2] // b[name][1]}tok)" if name in b else "-"
        print(f"{name:<18}{fa:<22}{fb:<22}")


def main():
    ap = argparse.ArgumentParser(description="Agent 评测")
    ap.add_argument("--agent", default=None, help="被测脚本路径；默认测试已安装的 tiny-agent（python -m tiny_agent）")
    ap.add_argument("--only", help="只跑指定任务名（逗号分隔）")
    ap.add_argument("--repeat", type=int, default=1, help="每个任务重复次数")
    ap.add_argument("--timeout", type=int, default=300, help="单次运行超时（秒）")
    ap.add_argument("--keep", action="store_true", help="保留临时目录，便于排查失败原因")
    ap.add_argument("--out", help="把每次运行的结果存成 JSON")
    ap.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"), help="对比两次结果并退出")
    ap.add_argument("--list", action="store_true", help="列出所有任务并退出")
    opts = ap.parse_args()

    if opts.list:
        for t in TASKS:
            print(f"{t['name']:<18}{t['prompt']}")
        return
    if opts.compare:
        compare(*opts.compare)
        return

    names = set(opts.only.split(",")) if opts.only else None
    tasks = [t for t in TASKS if not names or t["name"] in names]
    if not tasks:
        sys.exit("没有匹配的任务，用 --list 查看")
    from .cli import KEY_ENVS, resolve_setting

    if not resolve_setting(KEY_ENVS, "api_key", "")[0]:
        sys.exit("没有找到 API key。请先运行 tiny-agent --setup，或设置环境变量 DEEPSEEK_API_KEY。")

    # 子进程会切换工作目录，所以指定脚本时必须用绝对路径
    agent_cmd = [PY, os.path.abspath(opts.agent)] if opts.agent else [PY, "-m", "tiny_agent"]
    model = os.environ.get("TINY_AGENT_MODEL") or os.environ.get("DEEPSEEK_MODEL") or "(配置文件或默认)"
    print(f"Agent: {' '.join(agent_cmd)}\n模型: {model}\n")
    runs = []
    for t in tasks:
        for i in range(opts.repeat):
            r = run_once(t, agent_cmd, opts.timeout, opts.keep)
            runs.append(r)
            print(f"{'PASS' if r['ok'] else 'FAIL'}  {t['name']:<18}#{i + 1}  {r['secs']:>6.1f}s  {r['note']}")
    summarize(runs)
    if opts.out:
        with open(opts.out, "w", encoding="utf-8") as f:
            json.dump(runs, f, ensure_ascii=False, indent=1)
        print(f"\n结果已保存到 {opts.out}")


if __name__ == "__main__":
    main()
