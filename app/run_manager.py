"""巡检运行管理：进程派生、输出收集、状态机、归档与写端诊断。"""
from __future__ import annotations

import io
import os
import subprocess
import tarfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from . import config, pipe_diagnostics, storage
from .storage import read_meta, write_meta

# run_id -> 运行控制块（内存态，重启后重新建立）。
# 控制块保存管道 inode 等易失信息：重启后管道与进程都已随旧容器消失。
_RUN_LOCKS: Dict[str, threading.RLock] = {}
_CONTROLS: Dict[str, Dict[str, Any]] = {}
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


def _control_for(run_id: str) -> Optional[Dict[str, Any]]:
    return _CONTROLS.get(run_id)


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


def resume_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), "resume_reader")


def helper_pid_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), "helper.pid")


def detain_path(run_id: str) -> str:
    return os.path.join(run_dir(run_id), "detain_last_line")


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
                   state_cb, detain: bool) -> None:
    """逐行把一个输出流落盘，EOF 后回调更新状态。

    detain=True 时模拟“写端全关、最后一行已到读取侧但尚未落盘”的
    收尾窗口：读行照常，但最后一行先暂扣在内存，待运行目录出现
    resume_reader 标记（或显式取消暂扣）后才落盘；期间 EOF 也先不
    上报，因此状态停在“收尾中”，归档与下载保持关闭。
    """
    pending: List[bytes] = []

    def resumed() -> bool:
        return os.path.exists(resume_path(run_id))

    def flush_pending(fh) -> None:
        while pending:
            fh.write(pending.pop(0))
        fh.flush()
        os.fsync(fh.fileno())

    try:
        with open(target_path, "ab") as fh:
            while True:
                line = stream.readline()
                if not line:
                    break
                if not detain or resumed():
                    if pending:
                        flush_pending(fh)
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
                else:
                    # 暂扣模式：只保留最新的若干行，等放行后一次性落盘。
                    pending.append(line)
                    if len(pending) > config.DETAIN_BUFFER_LINES:
                        # 缓冲过长时先把前面的行落盘，保证只“暂扣末行”。
                        flush_pending(fh)
            # EOF：若仍在暂扣，等放行后再落盘并上报 EOF。
            while detain and pending and not resumed():
                time.sleep(config.RESUME_POLL_SECS)
            if pending:
                flush_pending(fh)
    finally:
        try:
            stream.close()
        except OSError:
            pass
        state_cb(run_id, which)


def start_run(outcome: str, hold_helper: bool, simulate_fail: bool,
              close_helper_stderr: bool = False,
              detain_last_line: bool = False) -> str:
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
    if detain_last_line:
        open(detain_path(run_id), "w").close()

    helper_spec = ("held:" if hold_helper else "free:") + d
    helper_flags = "close_stderr" if close_helper_stderr else ""
    sample = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_main.py")
    cmd = ["python3", sample, outcome, helper_spec, helper_flags]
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

    # 记录两路管道的 inode 与读端 fd，供写端诊断按 inode 扫描 /proc。
    control: Dict[str, Any] = {
        "pid": proc.pid,
        "streams": {},
        "started_at": time.monotonic(),
    }
    for which, fd in (("stdout", proc.stdout.fileno()),
                      ("stderr", proc.stderr.fileno())):
        control["streams"][which] = {
            "reader_fd": fd,
            "pipe_inode": pipe_diagnostics.pipe_inode_of_fd(fd),
        }
    with _REGISTRY_LOCK:
        _CONTROLS[run_id] = control

    meta: Dict[str, Any] = {
        "run_id": run_id,
        "state": config.STATE_RUNNING,
        "outcome": outcome,
        "hold_helper": hold_helper,
        "close_helper_stderr": close_helper_stderr,
        "detain_last_line": detain_last_line,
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
        args=(run_id, proc.stdout, stdout_path(run_id), "stdout_eof",
              stream_closed, detain_last_line),
        name=f"reader-stdout-{run_id}", daemon=True,
    ).start()
    threading.Thread(
        target=_reader_thread,
        args=(run_id, proc.stderr, stderr_path(run_id), "stderr_eof",
              stream_closed, detain_last_line),
        name=f"reader-stderr-{run_id}", daemon=True,
    ).start()
    threading.Thread(target=watcher, name=f"watcher-{run_id}", daemon=True).start()
    return run_id


# --------------------------------------------------------------------------- #
# 辅助进程末行放行 / 末行落盘恢复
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


def resume_reader(run_id: str) -> bool:
    """恢复被暂扣在读取侧的末行落盘。返回是否执行了恢复。"""
    meta = get_meta(run_id)
    if meta is None:
        return False
    if not meta.get("detain_last_line") or os.path.exists(resume_path(run_id)):
        return False
    if meta["state"] not in (config.STATE_RUNNING, config.STATE_EXITED):
        return False
    with open(resume_path(run_id), "w", encoding="utf-8") as fh:
        fh.write("resumed via web ui at " + time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n")
    return True


# --------------------------------------------------------------------------- #
# 写端诊断
# --------------------------------------------------------------------------- #
def _read_helper_pid(run_id: str) -> Optional[int]:
    path = helper_pid_path(run_id)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _registered_pids(run_id: str, control: Optional[Dict[str, Any]]
                      ) -> List[Dict[str, Any]]:
    """登记 PID 兜底列表：主进程 + helper.pid 中登记的辅助进程。"""
    candidates: List[Dict[str, Any]] = []
    if control is not None and control.get("pid"):
        candidates.append({"pid": control["pid"], "role": "main"})
    helper_pid = _read_helper_pid(run_id)
    if helper_pid is not None and helper_pid != (control or {}).get("pid"):
        candidates.append({"pid": helper_pid, "role": "helper"})
    return candidates


def _find_pipe_writers(run_id: str, which: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """查证某一路管道当前的写端持有者，双路合并。

    返回 (writers, error)。writers 元素含 pid/fd/comm/role/source；
    error 非空表示查证不完整，上层应标记“待核实”。
    """
    control = _control_for(run_id)
    stream_info = None
    if control is not None:
        stream_info = control.get("streams", {}).get(which)
    inode = stream_info.get("pipe_inode") if stream_info else None
    our_pid = os.getpid()

    writers: Dict[int, Dict[str, Any]] = {}
    scan_error: Optional[str] = None

    # 首选：/proc 按管道 inode 全量扫描（能发现 reparent 后的辅助进程）。
    if inode is not None:
        found, scan_error = pipe_diagnostics.scan_pipe_writers(
            inode, skip_pids=(our_pid,))
        for item in found:
            writers[item["pid"]] = {
                **item,
                "role": "main" if control and item["pid"] == control.get("pid")
                        else "helper",
                "source": "proc_scan",
            }

    # 兜底/补强：登记 PID + 存活探测。/proc 扫描受限时这条仍可工作。
    registered = _registered_pids(run_id, control)
    unverifiable: List[int] = []
    for cand in registered:
        pid = cand["pid"]
        if pid in writers:
            writers[pid].setdefault("role", cand["role"])
            continue
        alive = pipe_diagnostics.is_pid_alive(pid)
        if alive is None:
            unverifiable.append(pid)
            continue
        if not alive:
            continue
        state = pipe_diagnostics.read_proc_state(pid)
        if state == "Z":
            # 僵尸不持有 fd（退出时已关闭），不算写端持有者。
            continue
        if scan_error:
            # 受限环境下无法直接确认该 PID 是否仍持有这根管道，
            # 只能凭登记信息推断：登记它就是为了让它持有写端。
            writers[pid] = {
                "pid": pid,
                "fd": None,
                "comm": pipe_diagnostics.read_comm(pid),
                "role": cand["role"],
                "source": "registered_pid",
            }
        # 扫描完整可信却没找到该 PID，说明它已不持有写端，不列入。

    result = sorted(writers.values(), key=lambda x: x["pid"])
    if unverifiable:
        # 存在既无法扫描、也无信号权限的登记进程：不能断言写端已全关。
        return result, (f"登记进程 {sorted(set(unverifiable))} 既无法扫描 /proc "
                        "也无信号权限，写端持有者待核实")
    if not result and scan_error and not registered:
        # 扫描不完整，且没有任何登记 PID 可兜底，结论不可信。
        return result, scan_error
    # 扫描不完整，但所有登记进程都已确认退出、且没有发现任何写端：
    # 可判定写端已全关（进入收尾中），扫描错误仅作为信息保留在 None 中，
    # 不再因此退化为“待核实”。
    return result, None


def diagnose_stream(run_id: str, which: str) -> Dict[str, Any]:
    """单路输出（stdout/stderr）的写端诊断结论。

    返回字段：
      status: waiting_pids（仍有写端，列出实际 PID）
              | draining（写端全关、数据待读完落盘，收尾中）
              | collected（已读完落盘，收齐）
              | unknown（查证失败，待核实）
      label/detail/writers
    """
    meta = get_meta(run_id)
    if meta is None:
        return {"status": "unknown", "label": "待核实",
                "detail": "运行元数据不存在", "writers": []}
    eof = bool(meta.get(f"{which}_eof"))

    if eof:
        return {"status": "collected", "label": "收齐",
                "detail": "写端已全部关闭，输出已读完并落盘", "writers": []}

    # 重启恢复后的任务：进程与管道都已随旧容器消失，无法再查证写端。
    if meta["state"] == config.STATE_INTERRUPTED or _control_for(run_id) is None:
        return {"status": "unknown", "label": "待核实",
                "detail": "服务重启后管道与进程已不存在，无法查证写端持有者；"
                          "已落盘内容保留在数据卷",
                "writers": []}

    writers, error = _find_pipe_writers(run_id, which)
    if writers:
        pid_text = ", ".join(
            f"PID {w['pid']}"
            + (f"（{w['comm']}）" if w.get("comm") else "")
            + ("[登记]" if w.get("source") == "registered_pid" else "[/proc]")
            for w in writers
        )
        return {
            "status": "waiting_pids",
            "label": "等待写端",
            "detail": f"仍有 {len(writers)} 个进程持有本路管道写端：{pid_text}",
            "writers": writers,
        }

    if error:
        return {"status": "unknown", "label": "待核实",
                "detail": f"写端持有者查证失败：{error}", "writers": []}

    # 没有任何写端持有者、EOF 又未到：数据在内核管道/读取侧待读完落盘。
    detain_note = ""
    if meta.get("detain_last_line") and not os.path.exists(resume_path(run_id)):
        detain_note = "；末行暂扣在读取侧，恢复落盘后才会收齐"
    return {
        "status": "draining",
        "label": "收尾中",
        "detail": "写端已全部关闭，剩余数据待读完并落盘" + detain_note,
        "writers": [],
    }


def diagnostics(run_id: str) -> Dict[str, Dict[str, Any]]:
    """两路输出的诊断结论，供详情页与 /json 轮询使用。"""
    return {
        "stdout": diagnose_stream(run_id, "stdout"),
        "stderr": diagnose_stream(run_id, "stderr"),
    }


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
