"""各检查脚本共用：必须在导入 tiny_agent 之前调用。

tiny_agent 在导入时就会确定工作目录（ROOT）和用户目录（HOME），所以每个脚本都要先切到
一个全新的临时目录、隔离 HOME，再导入，避免测试污染你真实的文件和配置。
"""
import os
import tempfile


def enter_sandbox(prefix, files=None, api_key="test-key"):
    d = tempfile.mkdtemp(prefix=prefix)
    os.chdir(d)
    os.environ["HOME"] = d
    os.environ["USERPROFILE"] = d  # Windows
    for name in ("DEEPSEEK_API_KEY", "TINY_AGENT_API_KEY", "TINY_AGENT_BASE_URL", "TINY_AGENT_MODEL",
                 "DEEPSEEK_MODEL", "TINY_AGENT_YES", "TINY_AGENT_PLAIN", "TINY_AGENT_SIMPLE_INPUT"):
        os.environ.pop(name, None)
    if api_key:
        os.environ["DEEPSEEK_API_KEY"] = api_key
    for rel, content in (files or {}).items():
        path = os.path.join(d, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    return d
