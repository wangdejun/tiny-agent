"""端到端：真实的 openai SDK + 本地模拟的 OpenAI 兼容服务器（流式 SSE）+ 真实的命令行进程。

之前所有测试喂给程序的都是伪造的数据块对象；这里走的是真实 SDK 的解析路径，
用来验证：工具调用碎片拼接、usage 数据块、stream_options、重试分类、错误提示、会话保存。
"""
import http.server, json, os, subprocess, sys, threading, glob
from _setup import enter_sandbox

SANDBOX = enter_sandbox("ta_e2e_", files={"hello.txt": "你好，世界\n"}, api_key=None)
results = []
def ok(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if (extra and not cond) else "")); results.append(bool(cond))

def chunk(delta, finish=None):
    return {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "mock",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def _sse(self, objs):
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        for o in objs:
            self.wfile.write(b"data: " + json.dumps(o, ensure_ascii=False).encode() + b"\n\n"); self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        srv = self.server; srv.requests.append(body); srv.auth.append(self.headers.get("Authorization"))
        if srv.mode == "auth":
            return self._json(401, {"error": {"message": "bad key", "type": "invalid_request_error"}})
        if srv.mode == "ratelimit" and len(srv.requests) == 1:
            return self._json(429, {"error": {"message": "slow down", "type": "rate_limit"}})
        if body["messages"][-1]["role"] == "tool":   # 工具结果回来了 -> 给出最终回答
            return self._sse([chunk({"role": "assistant", "content": ""}), chunk({"content": "文件内容是："}),
                              chunk({"content": "你好，世界"}), chunk({}, "stop"),
                              {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "mock", "choices": [],
                               "usage": {"prompt_tokens": 22, "completion_tokens": 9, "total_tokens": 31}}])
        # 第一次：流式返回一个被切成碎片的工具调用
        return self._sse([chunk({"role": "assistant", "content": ""}),
                          chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": ""}}]}),
                          chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"path":'}}]}),
                          chunk({"tool_calls": [{"index": 0, "function": {"arguments": ' "hello.txt"}'}}]}),
                          chunk({}, "tool_calls"),
                          {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "mock", "choices": [],
                           "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}])

class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

def serve(mode):
    srv = Server(("127.0.0.1", 0), Handler)
    srv.mode, srv.requests, srv.auth = mode, [], []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

def run_cli(srv, *args, key="sk-mock-key"):
    env = {k: v for k, v in os.environ.items() if "API_KEY" not in k}
    env.update(TINY_AGENT_API_KEY=key, TINY_AGENT_BASE_URL=f"http://127.0.0.1:{srv.server_address[1]}/v1",
               TINY_AGENT_MODEL="mock-model", PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    return subprocess.run([sys.executable, "-m", "tiny_agent", *args], capture_output=True, text=True,
                          encoding="utf-8", timeout=120, env=env, cwd=SANDBOX)

# ---------- 1. 正常流程：工具调用碎片 -> 执行 -> 回传 -> 最终回答 ----------
srv = serve("normal")
r = run_cli(srv, "--yes", "读取 hello.txt 并告诉我内容")
out = r.stdout
ok("命令行进程正常退出", r.returncode == 0, r.stderr[-400:])
ok("工具调用被正确拼接并执行", "[调用工具] read_file" in out and '"path": "hello.txt"' in out, out[-500:])
ok("最终回答被流式显示", "[模型] 文件内容是：你好，世界" in out, out[-300:])
ok("用量按服务器返回的 usage 统计（2 次请求，输入 33，输出 16）", "累计 2 次请求，输入 33，输出 16 tokens" in out, out[-200:])
req1, req2 = srv.requests
ok("发送 Authorization 头", srv.auth[0] == "Bearer sk-mock-key", str(srv.auth))
ok("请求流式并要求返回 usage", req1.get("stream") is True and req1.get("stream_options") == {"include_usage": True})
ok("使用配置的模型名", req1["model"] == "mock-model")
ok("非 DeepSeek 地址不发送 thinking 参数", "thinking" not in req1)
names = {t["function"]["name"] for t in req1["tools"]}
ok("工具列表完整", {"read_file", "write_file", "edit_file", "glob", "grep", "run_bash", "task", "todo_write"} <= names, str(names))
ok("第一条是 system，第二条是用户任务", req1["messages"][0]["role"] == "system" and req1["messages"][1]["content"].startswith("读取 hello.txt"))
last = req2["messages"][-1]; asst = req2["messages"][-2]
ok("assistant 消息保留了拼接后的完整参数", asst["role"] == "assistant" and json.loads(asst["tool_calls"][0]["function"]["arguments"]) == {"path": "hello.txt"}, str(asst))
ok("工具结果带行号并对应 tool_call_id", last["role"] == "tool" and last["tool_call_id"] == "call_1" and "1\t你好，世界" in last["content"], str(last))
sess = glob.glob(os.path.join(SANDBOX, ".tiny-agent", "sessions", "*.json"))
ok("会话已保存到 .tiny-agent/sessions/", len(sess) == 1)
if sess:
    data = json.load(open(sess[0], encoding="utf-8"))
    ok("存档含完整对话", [x["role"] for x in data["messages"]] == ["system", "user", "assistant", "tool", "assistant"], str([x["role"] for x in data["messages"]]))
srv.shutdown()

# ---------- 2. 429：真实 SDK 异常被识别为可重试，重试后成功 ----------
srv = serve("ratelimit")
r = run_cli(srv, "--yes", "读取 hello.txt")
ok("429 后自动重试并最终成功", r.returncode == 0 and "RateLimitError" in r.stdout and "秒后重试" in r.stdout and "你好，世界" in r.stdout, r.stdout[-400:] + r.stderr[-300:])
ok("服务器共收到 3 次请求（1 次被限流 + 2 次正常）", len(srv.requests) == 3, str(len(srv.requests)))
srv.shutdown()

# ---------- 3. 401：不重试，给出简短明确的提示而不是 traceback ----------
srv = serve("auth")
r = run_cli(srv, "--yes", "你好")
ok("401 立即失败且不重试", r.returncode == 1 and len(srv.requests) == 1, f"{r.returncode} {len(srv.requests)}")
ok("401 提示指向 --setup，无 traceback", "401" in r.stderr and "--setup" in r.stderr and "Traceback" not in r.stderr, r.stderr[-300:])
srv.shutdown()

print(f"\n{sum(results)}/{len(results)} 通过")
sys.exit(0 if all(results) else 1)
