"""真实终端（伪终端）冒烟测试：启动已安装的 tiny-agent，对接本地模拟的 OpenAI 兼容服务器。

验证"模拟按键"测试覆盖不到的路径：真实 tty 下的 prompt_toolkit、Textual 全屏界面、进程退出码。
全屏界面用终端模拟器（pyte）还原屏幕，再检查屏幕上的文字。
需要 pexpect 和 pyte（pip install -e ".[dev]"）；没装或在 Windows 上会跳过。
"""
import json, os, sys, threading, time, http.server
from _setup import enter_sandbox

try:
    import pexpect, pyte
except ImportError:
    print("跳过：需要 pexpect 和 pyte（pip install pexpect pyte）\n0/0 通过")
    sys.exit(0)
if os.name != "posix":
    print("跳过：伪终端测试只支持 macOS / Linux\n0/0 通过")
    sys.exit(0)

SANDBOX = enter_sandbox("ta_pty_", api_key=None)
os.makedirs("proj", exist_ok=True)
results = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if (extra and not cond) else "")); results.append(bool(cond))

def chunk(delta, finish=None):
    return {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        for o in [chunk({"role": "assistant", "content": ""}), chunk({"content": "收到，"}), chunk({"content": "我是模拟模型。"}),
                  chunk({}, "stop"), {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [],
                                       "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9}}]:
            self.wfile.write(b"data: " + json.dumps(o, ensure_ascii=False).encode() + b"\n\n"); self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
env = {k: v for k, v in os.environ.items() if "API_KEY" not in k}
env.update(TINY_AGENT_API_KEY="k", TINY_AGENT_BASE_URL=f"http://127.0.0.1:{srv.server_address[1]}/v1",
           TERM="xterm-256color", LANG="C.UTF-8")
CMD = os.path.join(os.path.dirname(sys.executable), "tiny-agent")
PROJ = os.path.join(SANDBOX, "proj")

# ---------- 终端界面（prompt_toolkit + rich） ----------
c = pexpect.spawn(CMD, env=env, cwd=PROJ, encoding="utf-8", timeout=30, dimensions=(40, 120))
try:
    c.expect("tiny-agent"); ok("终端界面：启动并显示横幅", True)
    c.expect("❯"); ok("终端界面：出现输入提示符", True)
    c.send("你好\r"); c.expect("我是模拟模型"); ok("终端界面：流式回复", True)
    c.expect("用量"); ok("终端界面：显示用量行", True)
    c.expect("❯"); c.send("/help\r"); c.expect("Shift\\+Tab"); ok("终端界面：/help 显示快捷键", True)
    c.expect("❯"); c.send("exit\r"); c.expect(pexpect.EOF); c.close()
    ok("终端界面：exit 退出码为 0", c.exitstatus == 0, str(c.exitstatus))
except Exception as e:
    ok(f"终端界面：{type(e).__name__} {str(e)[-200:]}", False); c.close(force=True)
sess = os.path.join(PROJ, ".tiny-agent", "sessions")
ok("终端界面：会话已存档", os.path.isdir(sess) and len(os.listdir(sess)) == 1)

# ---------- 全屏界面（Textual），用 pyte 还原屏幕 ----------
screen = pyte.Screen(120, 40); stream = pyte.Stream(screen)
c = pexpect.spawn(CMD, ["--tui"], env=env, cwd=PROJ, encoding="utf-8", timeout=5, dimensions=(40, 120))

def wait_for(text, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try: stream.feed(c.read_nonblocking(65536, timeout=0.2))
        except pexpect.TIMEOUT: pass
        except pexpect.EOF: break
        if text in "\n".join(screen.display): return True
    return False

ok("全屏界面：启动并显示横幅和侧边栏", wait_for("任务清单") and "tiny-agent" in "\n".join(screen.display))
c.send("你好"); wait_for("你好", 5)
# 文字和回车必须分开发送：同时到达会被 Textual 当成一次粘贴，回车不会触发发送
c.send("\r")
ok("全屏界面：发送后收到流式回复", wait_for("我是模拟模型"))
ok("全屏界面：用户输入回显和用量行", "❯ 你好" in "\n".join(screen.display) and wait_for("用量"))
c.send("\x11")  # Ctrl+Q
try:
    c.expect(pexpect.EOF, timeout=15); c.close()
    ok("全屏界面：Ctrl+Q 退出码为 0", c.exitstatus == 0, str(c.exitstatus))
except Exception as e:
    ok(f"全屏界面：退出超时 {type(e).__name__}", False); c.close(force=True)

print(f"\n{sum(results)}/{len(results)} 通过")
sys.exit(0 if all(results) else 1)
