"""管道写端诊断：查证谁还持有某次巡检 stdout/stderr 管道的写端。

查证手段（按可用性自动选择/合并）：

1. ``/proc`` 按管道 inode 全量扫描（首选，结果最权威）：
   遍历 ``/proc/<pid>/fd`` 的符号链接，匹配 ``pipe:[inode]``，再读
   ``fdinfo`` 的 ``flags`` 确认是写端（O_WRONLY/O_RDWR）。主进程退出后
   被 reparent、独立运行的辅助进程也能被发现——它仍然持有同一管道的写端。
   受限环境（Yama ptrace_scope、缺 CAP_SYS_PTRACE、hidepid 挂载）下
   readlink 其他进程的 fd 会返回 EACCES，此时 ``scan_pipe_writers``
   返回错误说明，由调用方回退到登记 PID 查证。

2. 登记 PID + 存活探测（兜底）：服务在派生时登记主进程 PID，辅助进程
   启动后把自身 PID 写入运行目录的 ``helper.pid``。通过
   ``os.kill(pid, 0)`` 与 ``/proc/<pid>/stat`` 判断是否仍存活。

两种手段都无法给出结论时，上层诊断返回“待核实”。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

O_ACCMODE = os.O_ACCMODE if hasattr(os, "O_ACCMODE") else 3
O_WRONLY = os.O_WRONLY
O_RDWR = os.O_RDWR


def pipe_inode_of_fd(fd: int) -> Optional[int]:
    """返回某个 fd 所指管道的 inode；不是管道或 fd 已关时返回 None。"""
    try:
        st = os.fstat(fd)
    except OSError:
        return None
    import stat as stat_mod
    if not stat_mod.S_ISFIFO(st.st_mode):
        return None
    return st.st_ino


def parse_fdinfo_flags(fdinfo_path: str) -> Optional[int]:
    """解析 /proc/<pid>/fdinfo/<fd> 中的 flags（八进制），失败返回 None。"""
    with open(fdinfo_path, "r", encoding="utf-8") as fh:
        for line in fh:
            key, _, value = line.partition(":")
            if key.strip() == "flags":
                return int(value.strip(), 8)
    return None


def read_comm(pid: int, proc_root: str = "/proc") -> str:
    """读进程名（/proc/<pid>/comm 在受限环境下通常仍可读）。"""
    try:
        with open(os.path.join(proc_root, str(pid), "comm"),
                  "r", encoding="utf-8") as fh:
            return fh.read().strip()[:64]
    except OSError:
        return ""


def is_pid_alive(pid: int) -> Optional[bool]:
    """进程是否存活。

    返回 True/False；当调用方连信号权限都没有（kill 返回 EPERM 说明
    进程存在但无权查证细节）时返回 None，由上层决定是否标记待核实。
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # 进程存在，但我们无权发信号；再用 /proc 兜底确认一次。
        return os.path.isdir(os.path.join("/proc", str(pid))) or None
    except OSError:
        return None
    return True


def read_proc_state(pid: int, proc_root: str = "/proc") -> Optional[str]:
    """读 /proc/<pid>/stat 的进程状态码（R/S/D/Z/...），失败返回 None。"""
    try:
        with open(os.path.join(proc_root, str(pid), "stat"),
                  "r", encoding="utf-8") as fh:
            content = fh.read()
    except OSError:
        return None
    try:
        # comm 可能含空格/括号，取最后一个右括号之后的字段。
        rest = content[content.rindex(")") + 2:].split()
        return rest[0]
    except (ValueError, IndexError):
        return None


def scan_pipe_writers(pipe_inode: int, proc_root: str = "/proc",
                      skip_pids: Tuple[int, ...] = ()
                      ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """全量扫描 /proc，找出持有指定管道写端的进程。

    返回 ``(writers, error)``：

    - ``writers``：``[{"pid": int, "fd": int, "comm": str}, ...]``，
      只列写端（O_WRONLY/O_RDWR），不含读取端；
    - ``error``：扫描过程中遇到权限/挂载限制等导致结果不完整时的说明；
      为 None 表示本次扫描完整可信。进程中途退出等良性情况不算错误。
    """
    target = f"pipe:[{pipe_inode}]"
    writers: List[Dict[str, Any]] = []
    error: Optional[str] = None
    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        return writers, f"/proc 不可用，无法扫描管道写端：{exc}"

    seen_pids = set()
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in skip_pids or pid in seen_pids:
            continue
        fddir = os.path.join(proc_root, name, "fd")
        try:
            fds = os.listdir(fddir)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            # 例如 hidepid=2 或 Yama 限制：整目录不可见，结果不再完整。
            error = f"无权扫描进程 {pid} 的 fd 目录（{exc.strerror}），/proc 查证不完整"
            continue
        except OSError as exc:
            error = f"扫描进程 {pid} 的 fd 目录失败：{exc}"
            continue

        for fd in fds:
            fd_path = os.path.join(fddir, fd)
            try:
                link = os.readlink(fd_path)
            except ProcessLookupError:
                break
            except PermissionError as exc:
                # Yama ptrace_scope=1 且无 CAP_SYS_PTRACE 时的典型表现。
                error = (f"无权读取进程 {pid} 的 fd 链接（{exc.strerror}），"
                         "/proc 查证不完整，回退登记 PID 查证")
                break
            except OSError as exc:
                error = f"读取进程 {pid} 的 fd 链接失败：{exc}"
                break
            if link != target:
                continue
            try:
                flags = parse_fdinfo_flags(
                    os.path.join(proc_root, name, "fdinfo", fd))
            except OSError as exc:
                error = f"读取进程 {pid} 的 fdinfo 失败：{exc}"
                continue
            if flags is None:
                error = f"进程 {pid} 的 fdinfo 缺少 flags，无法确认读写方向"
                continue
            if flags & O_ACCMODE in (O_WRONLY, O_RDWR):
                seen_pids.add(pid)
                writers.append({
                    "pid": pid,
                    "fd": int(fd),
                    "comm": read_comm(pid, proc_root),
                })
    return writers, error
