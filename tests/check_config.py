"""配置、--setup、--show-config、客户端初始化、命令入口、run_bash 的标准输入。"""
import builtins, contextlib, getpass, io, json, os, stat, subprocess, sys, time
from _setup import enter_sandbox

SANDBOX = enter_sandbox("ta_cfg_", api_key=None)   # 不预设任何 API key
from tiny_agent import cli as m
import tiny_agent

results = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if (extra and not cond) else "")); results.append(bool(cond))

# ---- 路径与名字 ----
ok("用户目录是 ~/.tiny-agent", m.HOME_DIR == os.path.join(SANDBOX, ".tiny-agent"), m.HOME_DIR)
ok("用户级记忆在 ~/.tiny-agent/AGENT.md", m.USER_MEMORY == os.path.join(SANDBOX, ".tiny-agent", "AGENT.md"), m.USER_MEMORY)
ok("会话目录在项目的 .tiny-agent/", m.SESSION_DIR.endswith(os.path.join(".tiny-agent", "sessions")))
ok(".tiny-agent 被搜索工具跳过", ".tiny-agent" in m.SKIP_DIRS)
ok("版本号", tiny_agent.__version__ == "0.1.0")

# ---- 取值优先级：环境变量 > 配置文件 > 默认值 ----
v, src = m.resolve_setting(m.URL_ENVS, "base_url", m.DEFAULT_BASE_URL)
ok("默认值", v == m.DEFAULT_BASE_URL and src == "默认值")
os.makedirs(m.HOME_DIR, exist_ok=True)
json.dump({"base_url": "http://cfg.example/v1", "model": "cfg-model", "api_key": "sk-TEST-PLACEHOLDER-DO-NOT-USE"}, open(m.CONFIG_PATH, "w"))
v, src = m.resolve_setting(m.URL_ENVS, "base_url", m.DEFAULT_BASE_URL)
ok("配置文件生效", v == "http://cfg.example/v1" and "配置文件" in src)
os.environ["TINY_AGENT_BASE_URL"] = "http://env.example/v1"
v, src = m.resolve_setting(m.URL_ENVS, "base_url", m.DEFAULT_BASE_URL)
ok("环境变量优先于配置文件", v == "http://env.example/v1" and "TINY_AGENT_BASE_URL" in src)
del os.environ["TINY_AGENT_BASE_URL"]
open(m.CONFIG_PATH, "w").write("{ 这不是合法的 JSON")
ok("配置文件损坏时不崩溃，退回默认值", m.load_config() == {} and m.resolve_setting(m.URL_ENVS, "base_url", "d")[0] == "d")
os.remove(m.CONFIG_PATH)

# ---- --setup：写入、权限、保留旧值 ----
answers = iter(["http://my.example/v1", "my-model"])
builtins.input = lambda *a: next(answers)
getpass.getpass = lambda *a, **k: "sk-secret-abcd1234"
with contextlib.redirect_stdout(io.StringIO()) as cap:
    m.run_setup()
cfg = json.load(open(m.CONFIG_PATH))
ok("setup 写入三项配置", cfg == {"base_url": "http://my.example/v1", "model": "my-model", "api_key": "sk-secret-abcd1234"}, str(cfg))
if os.name == "posix":
    mode = stat.S_IMODE(os.stat(m.CONFIG_PATH).st_mode)
    ok("配置文件权限为 600", mode == 0o600, oct(mode))
ok("setup 提示密钥是明文存放", "明文" in cap.getvalue())
builtins.input = lambda *a: ""            # 全部回车
getpass.getpass = lambda *a, **k: ""
with contextlib.redirect_stdout(io.StringIO()):
    m.run_setup()
cfg2 = json.load(open(m.CONFIG_PATH))
ok("全部回车时保留旧值", cfg2 == cfg, str(cfg2))

# ---- --show-config 必须遮蔽 key ----
with contextlib.redirect_stdout(io.StringIO()) as cap:
    m.show_config()
out = cap.getvalue()
ok("show-config 不泄露完整 key", "sk-secret-abcd1234" not in out and "sk-…1234" in out, out)
ok("show-config 标出来源", "配置文件" in out and "my-model" in out and "http://my.example/v1" in out)
os.environ["TINY_AGENT_API_KEY"] = "env-key-zzzz9999"
with contextlib.redirect_stdout(io.StringIO()) as cap:
    m.show_config()
ok("环境变量的 key 优先并标注来源", "env…9999" in cap.getvalue() and "TINY_AGENT_API_KEY" in cap.getvalue())
del os.environ["TINY_AGENT_API_KEY"]

# ---- init_client ----
os.remove(m.CONFIG_PATH)
m.client = None
try:
    m.init_client(); ok("没有 key 时应当退出", False)
except SystemExit as e:
    ok("没有 key：友好提示并指向 --setup", "--setup" in str(e.code) and "DEEPSEEK_API_KEY" in str(e.code), str(e.code))
os.environ["DEEPSEEK_API_KEY"] = "k1"
m.client = None; m.init_client()
ok("DeepSeek 默认地址：创建客户端并关闭思考模式", "api.deepseek.com" in str(m.client.base_url) and m.NO_THINK == {"thinking": {"type": "disabled"}} and m.MODEL == "deepseek-flash")
os.environ["TINY_AGENT_BASE_URL"] = "http://localhost:11434/v1"; os.environ["TINY_AGENT_MODEL"] = "llama-x"
m.client = None; m.init_client()
ok("其他服务商：不发送 DeepSeek 专用参数", m.NO_THINK == {} and m.MODEL == "llama-x" and "localhost:11434" in str(m.client.base_url))
ok("SDK 自带重试已关闭（由 with_retry 统一负责）", m.client.max_retries == 0)
sentinel = object(); m.client = sentinel; m.init_client()
ok("已有客户端时不覆盖（便于测试注入）", m.client is sentinel)
m.client = None

# ---- 命令入口 ----
sys.argv = ["tiny-agent", "--version"]
with contextlib.redirect_stdout(io.StringIO()) as cap:
    try: m.main(); code = None
    except SystemExit as e: code = e.code
ok("--version", code == 0 and "tiny-agent 0.1.0" in cap.getvalue(), f"{code} {cap.getvalue()!r}")
sys.argv = ["tiny-agent", "--show-config"]
with contextlib.redirect_stdout(io.StringIO()) as cap:
    m.main()
ok("--show-config 不需要创建客户端", "tiny-agent 0.1.0" in cap.getvalue() and m.client is None)
sys.argv = ["tiny-agent", "--help"]
with contextlib.redirect_stdout(io.StringIO()) as cap:
    try: m.main()
    except SystemExit: pass
h = cap.getvalue()
ok("--help 列出所有选项", all(k in h for k in ("--tui", "--resume", "--plan", "--yes", "--max-steps", "--setup", "--show-config", "--version")))
r = subprocess.run([sys.executable, "-m", "tiny_agent", "--version"], capture_output=True, text=True, timeout=60, env=dict(os.environ))
ok("python -m tiny_agent 可用", r.returncode == 0 and "0.1.0" in r.stdout, r.stdout + r.stderr)
env = {k: v for k, v in os.environ.items() if "API_KEY" not in k}
r = subprocess.run([sys.executable, "-m", "tiny_agent", "你好"], capture_output=True, text=True, timeout=60, env=env, cwd=SANDBOX)
ok("没有 key 时命令行报错清楚且无 traceback", r.returncode != 0 and "--setup" in r.stderr and "Traceback" not in r.stderr, r.stderr[-300:])

# ---- run_bash 不再继承终端标准输入 ----
m.AUTO_YES = True; m.ui.rich = False
t0 = time.time()
with contextlib.redirect_stdout(io.StringIO()):
    out = m.do_bash({"command": f'{sys.executable} -c "import sys; print(repr(sys.stdin.read()))"'})
ok("交互式命令读标准输入得到 EOF，不会卡住", "''" in out and time.time() - t0 < 10, f"{out!r} {time.time()-t0:.1f}s")

print(f"\n{sum(results)}/{len(results)} 通过")
sys.exit(0 if all(results) else 1)
