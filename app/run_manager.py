"""巡检运行管理：进程派生、输出收集、状态机与归档。"""
from __future__ import annotations

import io
import os
import subprocess
import tarfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from . import config, storage
from .storage import read_meta, write_meta

# run_id -> 运行控制块（内存态，重启后重新建立）
_RUN_LOCKS: Dict[str, threading.RLock] = {}
_REGISTRY_LOCK = threading.Lock()

# 已派生主进程的 PID（测试可据此在模拟重启时清理进程组）。
_SPAWNED_PIDS: List[int] = []


def _lock_for(run_id: str) -> threading.RLock:
    with _REGISTRY_LOCK:
        lock = _RUN_LOCKS.get(run_id)
        if lock is None:
            lock = threading.RLock()
            _RUN_LOCKS[run_id] = lock
    return lock


def run_dir(run_id: str) -> str:
    return os.path.join(config.RUNS_DIR, run_id)


def stdout_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), "stdout.log")


def stderr_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), "stderr.log")


def archive_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), config.ARCHIVE_NAME)


def release_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), "release")


def fail_flag_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), "simulate_archive_failure")


def list_runs() -> List[Dict[str, Any]]:
    if not os.path.isdir(config.RUNS_DIR):
        return []
    out: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(config.RUNS_DIR), reverse=True):
        d = os.path.join(config.RUNS_DIR, name)
        mp = storage.meta_path(d)
        if os.path.isdir(d) and os.path.exists(mp):
            try:
                out.append(read_meta(d))
            except (ValueError, OSError):
                continue
    return out


def get_meta(run_id: str) -> Optional[Dict[str, Any]]:
    d = run_dir(run_id)
    if not os.path.isdir(d) or not os.path.exists(storage.meta_path(d)):
        return None
    return read_meta(d)


# --------------------------------------------------------------------------- #
# 进程与输出收集
# --------------------------------------------------------------------------- #
def _reader_thread(run_id: str, stream, target_path: str, which: str,
                   state_cb) -> None:
    """逐行把一个输出流落盘，EOF 后回调更新状态。"""
    try:
        with open(target_path, "ab") as fh:
            while True:
                line = stream.readline()
                if not line:
                    break
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
    finally:
        try:
            stream.close()
        except OSError:
            pass
        state_cb(run_id, which)


def start_run(outcome: str, hold_helper: bool, simulate_fail: bool) -> str:
    if outcome not in ("ok", "fail"):
        raise ValueError("outcome must be ok or fail")

    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    d = run_dir(run_id)
    os.makedirs(d, exist_ok=False)
    # 先建空输出文件，页面在任意阶段都能读取已落盘内容。
    open(stdout_path(run_id), "ab").close()
    open(stderr_path(run_id), "ab").close()
    if simulate_fail:
        open(fail_flag_path(run_id), "w").close()

    helper_spec = ("held:" if hold_helper else "free:") + d
    sample = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_main.py")
    cmd = ["python3", sample, outcome, helper_spec]
    # 辅助进程继承超时配置（0 表示用脚本内置默认值）。
    child_env = dict(os.environ)
    if config.HELPER_TIMEOUT_SECS:
        child_env["INSPECT_HELPER_TIMEOUT"] = str(config.HELPER_TIMEOUT_SECS)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.path.dirname(sample),
        env=child_env,
        start_new_session=True,
    )
    _SPAWNED_PIDS.append(proc.pid)

    meta: Dict[str, Any] = {
        "run_id": run_id,
        "state": config.STATE_RUNNING,
        "outcome": outcome,
        "hold_helper": hold_helper,
        "simulate_archive_failure": simulate_fail,
        "pid": proc.pid,
        "exit_code": None,
        "stdout_eof": False,
        "stderr_eof": False,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "archive_error": None,
    }
    write_meta(d, meta)

    lock = _lock_for(run_id)

    def stream_closed(rid: str, which: str) -> None:
        with _lock_for(rid):
            m = read_meta(run_dir(rid))
            m[which] = True
            m["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            # 两个输出流都 EOF 才算“收齐”。
            if m["stdout_eof"] and m["stderr_eof"]:
                if m["state"] in (config.STATE_EXITED, config.STATE_RUNNING,
                                  config.STATE_INTERRUPTED):
                    m["state"] = config.STATE_COLLECTED
                    write_meta(run_dir(rid), m)
                    _do_archive(rid, m)
                    return
            write_meta(run_dir(rid), m)

    def watcher() -> None:
        proc.wait()
        with lock:
            m = read_meta(d)
            m["exit_code"] = proc.returncode
            m["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            if m["stdout_eof"] and m["stderr_eof"]:
                # 输出收得比 wait 快：直接进入待归档并归档。
                m["state"] = config.STATE_COLLECTED
                write_meta(d, m)
                _do_archive(run_id, m)
            else:
                # 主进程一退就记录真实退出码；末行可能还在途/被暂扣。
                m["state"] = config.STATE_EXITED
                write_meta(d, m)

    threading.Thread(
        target=_reader_thread,
        args=(run_id, proc.stdout, stdout_path(run_id), "stdout_eof", stream_closed),
        name=f"reader-stdout-{run_id}", daemon=True,
    ).start()
    threading.Thread(
        target=_reader_thread,
        args=(run_id, proc.stderr, stderr_path(run_id), "stderr_eof", stream_closed),
        name=f"reader-stderr-{run_id}", daemon=True,
    ).start()
    threading.Thread(target=watcher, name=f"watcher-{run_id}", daemon=True).start()
    return run_id


# --------------------------------------------------------------------------- #
# 辅助进程末行放行
# --------------------------------------------------------------------------- #
def release_helper(run_id: str) -> bool:
    """放行被暂扣的辅助进程末行。返回是否执行了放行。"""
    meta = get_meta(run_id)
    if meta is None:
        return False
    if not meta["hold_helper"] or os.path.exists(release_path(run_id)):
        return False
    with open(release_path(run_id), "w", encoding="utf-8") as fh:
        fh.write("released via web ui at " + time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n")
    return True


# --------------------------------------------------------------------------- #
# 归档
# --------------------------------------------------------------------------- #
def _do_archive(run_id: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """对已收齐输出的运行做归档。返回最新 meta。

    归档流程：写临时文件 -> fsync -> 原子 rename。任何一步失败都删除
    半成品，状态置为 archive_failed；退出码与原始 stdout/stderr 不动，
    且不产生可下载文件。
    """
    with _lock_for(run_id):
        d = run_dir(run_id)
        if meta is None:
            meta = read_meta(d)

        if not (meta["stdout_eof"] and meta["stderr_eof"]):
            raise RuntimeError("outputs not fully collected yet")

        # 清理可能残留的半成品，保证失败后没有可下载文件。
        final = archive_path(run_id)
        tmp = final + config.ARCHIVE_TMP_SUFFIX
        for p in (tmp, final):
            if os.path.exists(p):
                os.unlink(p)

        meta["state"] = config.STATE_COLLECTED
        meta["archive_error"] = None
        meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        write_meta(d, meta)

        try:
            if os.path.exists(fail_flag_path(run_id)):
                # 模拟归档写盘失败（如磁盘错误/权限问题）。
                raise OSError("simulated archive disk failure")

            with tarfile.open(tmp, "w:gz") as tar:
                tar.add(storage.meta_path(d), arcname="meta.json")
                tar.add(stdout_path(run_id), arcname="stdout.log")
                tar.add(stderr_path(run_id), arcname="stderr.log")
                info = tarfile.TarInfo(name="MANIFEST.txt")
                manifest = (
                    f"run_id: {run_id}\n"
                    f"exit_code: {meta['exit_code']}\n"
                    f"created_at: {meta['created_at']}\n"
                ).encode("utf-8")
                info.size = len(manifest)
                info.mtime = int(time.time())
                tar.addfile(info, io.BytesIO(manifest))
                tar.fileobj.flush()  # type: ignore[union-attr]
                os.fsync(tar.fileobj.fileno())  # type: ignore[union-attr]
            os.replace(tmp, final)

            meta["state"] = config.STATE_ARCHIVED
            meta["archive_error"] = None
        except OSError as exc:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            meta["state"] = config.STATE_ARCHIVE_FAILED
            meta["archive_error"] = str(exc)
        meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        write_meta(d, meta)
        return meta


def retry_archive(run_id: str) -> Dict[str, Any]:
    """对输出已收齐的运行重试归档，无需重跑巡检命令。"""
    meta = get_meta(run_id)
    if meta is None:
        raise KeyError(run_id)
    if not (meta["stdout_eof"] and meta["stderr_eof"]):
        raise RuntimeError("outputs not fully collected, cannot archive")
    return _do_archive(run_id, meta)


def set_simulate_failure(run_id: str, enabled: bool) -> bool:
    """打开/关闭某次运行的归档失败模拟开关。"""
    if get_meta(run_id) is None:
        return False
    flag = fail_flag_path(run_id)
    if enabled:
        open(flag, "w").close()
    elif os.path.exists(flag):
        os.unlink(flag)
    with _lock_for(run_id):
        m = read_meta(run_dir(run_id))
        m["simulate_archive_failure"] = enabled
        write_meta(run_dir(run_id), m)
    return True


# --------------------------------------------------------------------------- #
# 重启恢复
# --------------------------------------------------------------------------- #
def recover_on_startup() -> Dict[str, int]:
    """扫描数据卷，恢复重启前的运行状态。

    - 重启时仍在运行（running/exited 且输出未收齐）的任务，进程已随
      旧容器消失，标记为 interrupted，保留已落盘的原始输出与退出码。
    - 输出已收齐但没归档成功的任务保留状态，可在页面重试归档。
    """
    os.makedirs(config.RUNS_DIR, exist_ok=True)
    counts = {"interrupted": 0, "retryable": 0, "archived": 0}
    for name in sorted(os.listdir(config.RUNS_DIR)):
        d = os.path.join(config.RUNS_DIR, name)
        if not os.path.isdir(d):
            continue
        mp = storage.meta_path(d)
        if not os.path.exists(mp):
            continue
        try:
            m = read_meta(d)
        except (ValueError, OSError):
            continue
        rid = m["run_id"]
        with _lock_for(rid):
            if m["state"] in (config.STATE_RUNNING, config.STATE_EXITED):
                m["state"] = config.STATE_INTERRUPTED
                m["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                write_meta(d, m)
                counts["interrupted"] += 1
            elif m["state"] in (config.STATE_COLLECTED, config.STATE_ARCHIVE_FAILED):
                counts["retryable"] += 1
            elif m["state"] == config.STATE_ARCHIVED:
                # 归档文件若随数据卷保留则仍可下载；若丢失则回退为可重试。
                if not os.path.exists(archive_path(rid)):
                    m["state"] = config.STATE_COLLECTED
                    write_meta(d, m)
                    counts["retryable"] += 1
                else:
                    counts["archived"] += 1
    return counts


def read_output(run_id: str, which: str, max_bytes: int = 65536) -> str:
    path = stdout_path(run_id) if which == "stdout" else stderr_path(run_id)
    if not os.path.exists(path):
        return ""
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes)
    return raw.decode("utf-8", errors="replace")
