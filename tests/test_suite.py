"""pytest 入口：每个 check_*.py 在独立进程里运行（它们要在导入前切换工作目录和 HOME）。"""
import pathlib
import subprocess
import sys

import pytest

HERE = pathlib.Path(__file__).parent
SCRIPTS = sorted(p.name for p in HERE.glob("check_*.py"))


@pytest.mark.parametrize("script", SCRIPTS)
def test_check_script(script):
    r = subprocess.run([sys.executable, str(HERE / script)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=900)
    failed = "\n".join(l for l in r.stdout.splitlines() if l.startswith("FAIL"))
    assert r.returncode == 0, f"{failed}\n{r.stderr[-2000:]}"
