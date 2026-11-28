"""固定巡检样例的辅助进程。

主进程退出后本进程仍然存活，负责向 stdout 追加“末行”。
暂扣模式下会轮询 run 目录中的 release 标记，未放行就等待；
放行（或非暂扣模式下标记已存在）后写出末行并退出。

为避免容器重启等场景下永久挂死，最多等待 RELEASE_TIMEOUT_SECS 秒，
超时后自行写出末行并在 stderr 留一行说明。

可选开关（第二个命令行参数，逗号分隔）：

- ``close_stderr``：启动后立即关闭 stderr 写端，stdout 写端继续持有。
  用于演示两路输出独立诊断：stderr 先 EOF（收尾中/收齐），stdout 仍可
  查到本辅助进程持有的写端 PID。
- 启动后把自身 PID 写入 run 目录的 ``helper.pid``，供服务在无法扫描
  /proc 的受限环境下登记查证（reparent 后仍可通过 /proc/<pid>/stat
  判断存活）。
"""
import os
import sys
import time

POLL_INTERVAL_SECS = 0.2
RELEASE_TIMEOUT_SECS = float(os.environ.get("INSPECT_HELPER_TIMEOUT", "300"))


def _write(stream, text: str) -> None:
    """向流写一行；该流已被本进程关闭时静默跳过（不影响另一路输出）。"""
    try:
        print(text, file=stream, flush=True)
    except (ValueError, OSError):
        pass


def main() -> int:
    spec = sys.argv[1] if len(sys.argv) > 1 else "free"
    flags = sys.argv[2] if len(sys.argv) > 2 else ""
    close_stderr = "close_stderr" in flags.split(",")

    run_dir = None
    if spec.startswith("held:") or spec.startswith("free:"):
        run_dir = spec.split(":", 1)[1]
        # 登记自身 PID：即使主进程已退出、本进程被 reparent，服务仍能
        # 凭此文件 + /proc 存活探测确认写端持有者。
        try:
            pid_path = os.path.join(run_dir, "helper.pid")
            tmp_path = pid_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()) + "\n")
            os.replace(tmp_path, pid_path)
        except OSError:
            pass

    # 演示“先关一路输出”：stderr 写端立即关闭，stdout 写端继续持有，
    # 直到放行后写末行。读端随后会在 stderr 上收到 EOF。
    if close_stderr:
        try:
            sys.stderr.flush()
            os.close(sys.stderr.fileno())
        except OSError:
            pass

    if run_dir is not None:
        release_path = os.path.join(run_dir, "release")
        deadline = time.monotonic() + RELEASE_TIMEOUT_SECS
        while not os.path.exists(release_path):
            if time.monotonic() >= deadline:
                _write(sys.stderr,
                       "helper: release timeout, writing trailing lines anyway")
                break
            time.sleep(POLL_INTERVAL_SECS)

    # 模拟一点收尾工作，然后写“最后几行”（全部写 stdout）。
    time.sleep(0.1)
    _write(sys.stdout, "inspection-helper: flushing trailing buffer 1/2")
    time.sleep(0.1)
    _write(sys.stdout, "inspection-helper: flushing trailing buffer 2/2")
    _write(sys.stdout, "inspection-helper: done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
