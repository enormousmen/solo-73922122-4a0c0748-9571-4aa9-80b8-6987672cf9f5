"""固定巡检样例的辅助进程。

主进程退出后本进程仍然存活，负责向 stdout 追加“末行”。
暂扣模式下会轮询 run 目录中的 release 标记，未放行就等待；
放行（或非暂扣模式下标记已存在）后写出末行并退出。

为避免容器重启等场景下永久挂死，最多等待 RELEASE_TIMEOUT_SECS 秒，
超时后自行写出末行并在 stderr 留一行说明。
"""
import os
import sys
import time

POLL_INTERVAL_SECS = 0.2
RELEASE_TIMEOUT_SECS = float(os.environ.get("INSPECT_HELPER_TIMEOUT", "300"))


def main() -> int:
    spec = sys.argv[1] if len(sys.argv) > 1 else "free"

    if spec.startswith("held:") or spec.startswith("free:"):
        run_dir = spec.split(":", 1)[1]
        release_path = os.path.join(run_dir, "release")
        deadline = time.monotonic() + RELEASE_TIMEOUT_SECS
        while not os.path.exists(release_path):
            if time.monotonic() >= deadline:
                print(
                    "helper: release timeout, writing trailing lines anyway",
                    file=sys.stderr,
                    flush=True,
                )
                break
            time.sleep(POLL_INTERVAL_SECS)

    # 模拟一点收尾工作，然后写“最后几行”。
    time.sleep(0.1)
    print("inspection-helper: flushing trailing buffer 1/2", flush=True)
    time.sleep(0.1)
    print("inspection-helper: flushing trailing buffer 2/2", flush=True)
    print("inspection-helper: done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
