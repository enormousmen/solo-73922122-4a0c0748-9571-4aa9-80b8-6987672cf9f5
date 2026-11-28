"""固定的巡检样例（主进程）。

行为是固定的，只通过命令行参数选择主进程的成败：

    python sample_main.py [ok|fail] [helper_spec] [helper_flags]

- 主进程向 stdout / stderr 各写若干行，然后以 0 或 17 退出。
- 退出前派生一个辅助进程（sample_helper.py）。主进程退出后辅助进程
  仍然存活，由它向 stdout 追加“末行”——模拟巡检命令已退、辅助进程
  还在写最后几行的情形。
- 若要求暂扣末行（helper_spec=held:<run_dir>），主进程不会预先创建
  放行标记，辅助进程会轮询等待 release 文件出现；否则主进程提前
  放好放行标记，辅助进程一跑就写末行。
- helper_flags 可包含 ``close_stderr``：辅助进程启动后立即关闭
  stderr 写端（stdout 写端仍持有，等待放行），用于演示两路输出
  独立诊断——stderr 先进入“收尾中/收齐”，stdout 仍能查到持有写端的 PID。
"""
import os
import subprocess
import sys
import time

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_helper.py")


def main() -> int:
    outcome = sys.argv[1] if len(sys.argv) > 1 else "ok"
    helper_spec = sys.argv[2] if len(sys.argv) > 2 else "free"
    # 逗号分隔的辅助进程开关，当前支持 close_stderr。
    helper_flags = sys.argv[3] if len(sys.argv) > 3 else ""

    run_dir = None
    held = False
    if helper_spec.startswith("held:"):
        held = True
        run_dir = helper_spec.split(":", 1)[1]
    elif helper_spec.startswith("free:"):
        run_dir = helper_spec.split(":", 1)[1]

    # 不暂扣时，提前放好放行标记，辅助进程可以直接写完末行。
    if run_dir is not None and not held:
        with open(os.path.join(run_dir, "release"), "w", encoding="utf-8") as fh:
            fh.write("released before helper started\n")

    print("inspection: main process starting", flush=True)
    print("inspection: collecting host facts ...", flush=True)
    print("inspection: check item 1/3 ok", flush=True)
    print("warning: check item 2/3 slow, retrying", file=sys.stderr, flush=True)
    time.sleep(0.2)
    print("inspection: check item 3/3 ok", flush=True)

    # 主进程退出前派生辅助进程；子进程被 reparent，主进程退出后继续存活。
    cmd = [sys.executable, HELPER, helper_spec, helper_flags]
    if os.name == "nt":  # pragma: no cover - 目标平台是 Linux
        creationflags = 0
    else:
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
        start_new_session=True,
    )

    if outcome == "fail":
        print("inspection: check item failed, aborting", file=sys.stderr, flush=True)
        print("inspection: main process exiting with code 17", flush=True)
        return 17

    print("inspection: main process exiting with code 0", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
