"""运行全部检查脚本（不需要 pytest）：python tests/run_all.py"""
import glob, os, subprocess, sys, time

here = os.path.dirname(os.path.abspath(__file__))
scripts = sorted(glob.glob(os.path.join(here, "check_*.py")))
failed = []
for s in scripts:
    t0 = time.time()
    r = subprocess.run([sys.executable, s], capture_output=True, text=True, encoding="utf-8", errors="replace")
    summary = [l for l in r.stdout.splitlines() if "通过" in l][-1:] or ["(无汇总)"]
    status = "OK  " if r.returncode == 0 else "FAIL"
    print(f"{status} {os.path.basename(s):<24}{summary[0]:<14}{time.time() - t0:>6.1f}s")
    if r.returncode != 0:
        failed.append(s)
        print("\n".join(l for l in r.stdout.splitlines() if l.startswith("FAIL")), r.stderr[-1500:], sep="\n")
print(f"\n{len(scripts) - len(failed)}/{len(scripts)} 个脚本通过")
sys.exit(1 if failed else 0)
