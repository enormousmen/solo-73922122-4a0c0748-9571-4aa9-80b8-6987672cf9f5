"""端到端场景测试：通过 Flask 测试客户端驱动真实子进程。

覆盖：
1. 成功路径：主进程退出码立即可见，末行收齐后自动归档并开放下载。
2. 失败路径：主进程非零退出码被准确保留。
3. 晚到输出：暂扣辅助进程末行 -> 主进程先退 -> 手动放行 -> 收齐 -> 归档。
4. 归档写盘失败：保留退出码与原始输出，半成品不可下载；关闭模拟后重试成功。
5. 重启恢复：用同一数据卷重建 app，已收齐输出可重试归档，无需重跑命令。
6. 写端诊断：辅助进程先关 stderr 时两路独立诊断，reparent 后的辅助进程
   仍能被定位为 stdout 写端持有者；放行后两路均“收齐”。
7. 末行落盘暂扣：写端全关后末行停在读取侧 -> “收尾中”且不可下载；
   恢复落盘后归档包含末行。
8. 待核实：重启后 interrupted 任务无法再查证写端，诊断为“待核实”。
"""
import io
import os
import sys
import tarfile
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("INSPECT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("INSPECT_HELPER_TIMEOUT", "15")
    # 延迟导入，确保 config 读取到测试环境变量。
    import importlib
    import app.config as config
    import app.run_manager as rm
    import app.web as web
    importlib.reload(config)
    importlib.reload(rm)
    importlib.reload(web)
    flask_app = web.create_app()
    flask_app.config["TESTING"] = True
    return flask_app, config, rm, str(data_dir), web


def _wait_for(condition, timeout=20.0, interval=0.1):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = condition()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"condition not met before timeout; last={last!r}")


def _create(client, outcome="ok", hold=False, fail=False):
    resp = client.post("/runs", data={
        "outcome": outcome,
        **({"hold_helper": "on"} if hold else {}),
        **({"simulate_fail": "on"} if fail else {}),
    }, follow_redirects=False)
    assert resp.status_code == 302
    return resp.headers["Location"].rstrip("/").split("/")[-1]


def _meta(rm, run_id):
    return rm.get_meta(run_id)


def test_success_path_exit_code_then_archive_and_download(app_env):
    app, config, rm, _, _ = app_env
    client = app.test_client()
    run_id = _create(client, outcome="ok")

    # 主进程应很快退出；退出码一退出就落盘（哪怕辅助进程还在写）。
    m = _wait_for(lambda: (lambda x: x if x["exit_code"] is not None else None)(_meta(rm, run_id)))
    assert m["exit_code"] == 0

    # 输出收齐后自动归档。
    m = _wait_for(lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVED else None)(_meta(rm, run_id)))
    assert m["stdout_eof"] and m["stderr_eof"]

    # 归档内容可下载且包含原始输出与真实退出码。
    resp = client.get(f"/runs/{run_id}/download")
    assert resp.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(resp.data), mode="r:gz") as tar:
        names = tar.getnames()
        assert {"meta.json", "stdout.log", "stderr.log", "MANIFEST.txt"} <= set(names)
        manifest = tar.extractfile("MANIFEST.txt").read().decode()
        assert "exit_code: 0" in manifest
        stdout = tar.extractfile("stdout.log").read().decode()
    # 辅助进程的末行确实进入了归档。
    assert "inspection-helper: done" in stdout
    assert "inspection: main process exiting with code 0" in stdout


def test_failure_path_keeps_nonzero_exit_code(app_env):
    app, config, rm, _, _ = app_env
    client = app.test_client()
    run_id = _create(client, outcome="fail")

    m = _wait_for(lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVED else None)(_meta(rm, run_id)))
    assert m["exit_code"] == 17
    stderr = rm.read_output(run_id, "stderr")
    assert "check item failed" in stderr

    resp = client.get(f"/runs/{run_id}/download")
    assert resp.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(resp.data), mode="r:gz") as tar:
        manifest = tar.extractfile("MANIFEST.txt").read().decode()
        assert "exit_code: 17" in manifest


def test_held_helper_late_output_then_release(app_env):
    app, config, rm, _, _ = app_env
    client = app.test_client()
    run_id = _create(client, outcome="ok", hold=True)

    # 主进程先退出：退出码可见，但辅助进程末行被暂扣，输出未收齐。
    m = _wait_for(lambda: (lambda x: x if x["exit_code"] is not None else None)(_meta(rm, run_id)))
    assert m["exit_code"] == 0
    time.sleep(0.5)
    m = _meta(rm, run_id)
    assert m["state"] == config.STATE_EXITED
    assert m["stdout_eof"] is False
    stdout_before = rm.read_output(run_id, "stdout")
    assert "inspection-helper" not in stdout_before

    # 未收齐时下载被拒绝。
    assert client.get(f"/runs/{run_id}/download").status_code == 403

    # 放行辅助进程末行。
    resp = client.post(f"/runs/{run_id}/release")
    assert resp.status_code == 302
    m = _wait_for(lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVED else None)(_meta(rm, run_id)))
    assert m["stdout_eof"] and m["stderr_eof"]
    stdout_after = rm.read_output(run_id, "stdout")
    assert "inspection-helper: flushing trailing buffer 1/2" in stdout_after
    assert "inspection-helper: done" in stdout_after
    assert client.get(f"/runs/{run_id}/download").status_code == 200


def test_archive_failure_keeps_raw_output_and_blocks_download(app_env):
    app, config, rm, _, _ = app_env
    client = app.test_client()
    run_id = _create(client, outcome="ok", fail=True)

    m = _wait_for(
        lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVE_FAILED else None)(_meta(rm, run_id))
    )
    # 退出码与原始输出保留。
    assert m["exit_code"] == 0
    assert "inspection-helper: done" in rm.read_output(run_id, "stdout")
    assert m["archive_error"]
    # 半成品不存在、不可下载。
    assert not os.path.exists(rm.archive_path(run_id))
    assert client.get(f"/runs/{run_id}/download").status_code == 403

    # 重试一次（仍带失败标记）：依然失败，且无半成品残留。
    resp = client.post(f"/runs/{run_id}/retry")
    assert resp.status_code == 302
    m = _meta(rm, run_id)
    assert m["state"] == config.STATE_ARCHIVE_FAILED
    assert not os.path.exists(rm.archive_path(run_id))
    assert not os.path.exists(rm.archive_path(run_id) + config.ARCHIVE_TMP_SUFFIX)

    # 关闭失败模拟后重试归档：成功并开放下载，全程没有重跑巡检命令。
    client.post(f"/runs/{run_id}/simulate-failure", data={"enabled": "false"})
    resp = client.post(f"/runs/{run_id}/retry")
    assert resp.status_code == 302
    m = _wait_for(
        lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVED else None)(_meta(rm, run_id))
    )
    assert os.path.exists(rm.archive_path(run_id))
    assert client.get(f"/runs/{run_id}/download").status_code == 200


def test_restart_recovery_retry_archive_without_rerun(app_env):
    app, config, rm, data_dir, web = app_env
    client = app.test_client()
    # 场景 A：收齐输出但归档失败 -> 重启后直接重试成功。
    failed_run = _create(client, outcome="ok", fail=True)
    m = _wait_for(
        lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVE_FAILED else None)(_meta(rm, failed_run))
    )
    original_stdout = rm.read_output(failed_run, "stdout")

    # 场景 B：末行仍被暂扣时“重启” -> 旧进程消失，任务标记 interrupted。
    held_run = _create(client, outcome="ok", hold=True)
    _wait_for(lambda: (lambda x: x if x["exit_code"] is not None else None)(_meta(rm, held_run)))

    # 模拟容器重启：真实重启会带走所有巡检子进程；进程内测试先显式
    # 终止本应用派生的进程组，再用同一数据目录全新创建 app 执行启动恢复。
    import signal
    for pid in rm._SPAWNED_PIDS:  # noqa: SLF001 - 测试专用钩子
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    app2 = web.create_app()
    app2.config["TESTING"] = True
    client2 = app2.test_client()

    m_held = rm.get_meta(held_run)
    assert m_held["state"] == config.STATE_INTERRUPTED
    # 已落盘的输出与退出码仍然保留。
    assert m_held["exit_code"] == 0
    assert rm.read_output(held_run, "stdout")

    # 已收齐输出的失败任务无需重跑命令，直接重试归档。
    m_failed = rm.get_meta(failed_run)
    assert m_failed["state"] == config.STATE_ARCHIVE_FAILED
    assert rm.read_output(failed_run, "stdout") == original_stdout
    rm.set_simulate_failure(failed_run, False)
    m_failed = rm.retry_archive(failed_run)
    assert m_failed["state"] == config.STATE_ARCHIVED
    resp = client2.get(f"/runs/{failed_run}/download")
    assert resp.status_code == 200

    # 已归档成功的任务重启后仍可下载。
    assert rm.get_meta(failed_run)["state"] == config.STATE_ARCHIVED
    app3 = web.create_app()
    client3 = app3.test_client()
    assert client3.get(f"/runs/{failed_run}/download").status_code == 200


def test_pipe_diagnostics_independent_streams_and_helper_pid(app_env):
    """辅助进程先关 stderr：stderr 先收齐，stdout 仍能查到 reparent 后的写端 PID。"""
    app, config, rm, _, _ = app_env
    client = app.test_client()
    # close_helper_stderr 不是旧表单字段，直接用管理器开一个诊断专用运行。
    diag_run = rm.start_run("ok", hold_helper=True, simulate_fail=False,
                            close_helper_stderr=True)

    m = _wait_for(lambda: (lambda x: x if x["exit_code"] is not None else None)(
        _meta(rm, diag_run)))
    assert m["state"] == config.STATE_EXITED
    time.sleep(0.8)

    # stderr：主进程已退、辅助进程启动即关闭 stderr -> EOF 已到，诊断“收齐”。
    m = _meta(rm, diag_run)
    assert m["stderr_eof"] is True
    stderr_diag = rm.diagnose_stream(diag_run, "stderr")
    assert stderr_diag["status"] == "collected"

    # stdout：辅助进程被 reparent 后仍持有写端，必须能定位到它的实际 PID。
    stdout_diag = rm.diagnose_stream(diag_run, "stdout")
    assert stdout_diag["status"] == "waiting_pids"
    helper_pid = rm._read_helper_pid(diag_run)  # noqa: SLF001
    assert helper_pid is not None
    listed = {w["pid"] for w in stdout_diag["writers"]}
    assert helper_pid in listed
    # 主进程已退出，不能还挂在写端列表里。
    assert m["pid"] not in listed

    # 页面与 /json 都带两路诊断。
    resp = client.get(f"/runs/{diag_run}")
    assert resp.status_code == 200
    payload = client.get(f"/runs/{diag_run}/json").get_json()
    assert payload["diagnostics"]["stdout"]["status"] == "waiting_pids"
    assert payload["diagnostics"]["stderr"]["status"] == "collected"

    # 放行后两路收齐、自动归档、可下载，末行在归档内。
    client.post(f"/runs/{diag_run}/release")
    _wait_for(lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVED else None)(
        _meta(rm, diag_run)))
    diag = rm.diagnostics(diag_run)
    assert diag["stdout"]["status"] == "collected"
    assert diag["stderr"]["status"] == "collected"
    resp = client.get(f"/runs/{diag_run}/download")
    assert resp.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(resp.data), mode="r:gz") as tar:
        stdout = tar.extractfile("stdout.log").read().decode()
    assert "inspection-helper: done" in stdout


def test_detect_pid_via_registered_fallback_when_proc_denied(app_env, monkeypatch):
    """/proc 扫描受限时，登记 PID 兜底仍能找到辅助进程；进程退出后判收尾中。"""
    app, config, rm, _, _ = app_env
    diag_run = rm.start_run("ok", hold_helper=True, simulate_fail=False,
                            close_helper_stderr=True)
    _wait_for(lambda: (lambda x: x if x["exit_code"] is not None else None)(
        _meta(rm, diag_run)))
    time.sleep(0.8)

    def denied(_inode, proc_root="/proc", skip_pids=()):
        return [], "无权读取 fd 链接（Permission denied），/proc 查证不完整"

    monkeypatch.setattr(rm.pipe_diagnostics, "scan_pipe_writers", denied)
    d = rm.diagnose_stream(diag_run, "stdout")
    assert d["status"] == "waiting_pids"
    assert d["writers"][0]["source"] == "registered_pid"
    assert d["writers"][0]["pid"] == rm._read_helper_pid(diag_run)  # noqa: SLF001


def test_detain_last_line_draining_then_resume_archive_contains_last_line(app_env):
    """末行暂扣读取侧：写端全关显示收尾中、不可下载；恢复后归档含末行。"""
    app, config, rm, _, _ = app_env
    client = app.test_client()
    run_id = rm.start_run("ok", hold_helper=False, simulate_fail=False,
                          detain_last_line=True)

    m = _wait_for(lambda: (lambda x: x if x["exit_code"] is not None else None)(
        _meta(rm, run_id)))
    # 等辅助进程写完退出：写端全关，但末行暂扣在读取侧，EOF 不上报。
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        diag = rm.diagnostics(run_id)
        if (diag["stdout"]["status"] == "draining"
                and diag["stderr"]["status"] == "draining"):
            break
        time.sleep(0.1)
    diag = rm.diagnostics(run_id)
    assert diag["stdout"]["status"] == "draining"
    assert diag["stderr"]["status"] == "draining"
    m = _meta(rm, run_id)
    assert m["state"] == config.STATE_EXITED
    assert not m["stdout_eof"]
    # 末行确实还没落盘，且下载闸门关闭。
    assert "inspection-helper: done" not in rm.read_output(run_id, "stdout")
    assert client.get(f"/runs/{run_id}/download").status_code == 403
    assert not os.path.exists(rm.archive_path(run_id))

    # 恢复末行落盘：收齐 -> 自动归档 -> 可下载，归档必须包含末行。
    assert client.post(f"/runs/{run_id}/resume").status_code == 302
    m = _wait_for(lambda: (lambda x: x if x["state"] == config.STATE_ARCHIVED else None)(
        _meta(rm, run_id)))
    assert m["stdout_eof"] and m["stderr_eof"]
    assert rm.diagnostics(run_id)["stdout"]["status"] == "collected"
    resp = client.get(f"/runs/{run_id}/download")
    assert resp.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(resp.data), mode="r:gz") as tar:
        stdout = tar.extractfile("stdout.log").read().decode()
    assert "inspection-helper: done" in stdout
    assert "inspection-helper: flushing trailing buffer 2/2" in stdout


def test_diagnostics_unknown_after_restart(app_env):
    """重启后 interrupted 任务的管道与进程已消失，诊断为待核实。"""
    app, config, rm, _, web = app_env
    client = app.test_client()
    run_id = _create(client, outcome="ok", hold=True)
    _wait_for(lambda: (lambda x: x if x["exit_code"] is not None else None)(
        _meta(rm, run_id)))

    import signal
    for pid in rm._SPAWNED_PIDS:  # noqa: SLF001
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    web.create_app()

    m = rm.get_meta(run_id)
    assert m["state"] == config.STATE_INTERRUPTED
    diag = rm.diagnostics(run_id)
    assert diag["stdout"]["status"] == "unknown"
    assert diag["stderr"]["status"] == "unknown"
    # 已落盘内容仍保留。
    assert rm.read_output(run_id, "stdout")


def test_proc_scanner_matches_only_write_ends(tmp_path):
    """合成 /proc 树：按 inode 匹配、只列写端（含 RDWR）、跳过读端与无关进程。"""
    from app.pipe_diagnostics import scan_pipe_writers

    r, w = os.pipe()
    ino = os.fstat(w).st_ino
    root = tmp_path / "proc"
    procs = {
        101: {1: (f"pipe:[{ino}]", oct(os.O_WRONLY | os.O_NONBLOCK), "main"),
              2: (f"pipe:[{ino + 1}]", oct(os.O_WRONLY), "other-pipe")},
        102: {1: (f"pipe:[{ino}]", oct(os.O_RDONLY | os.O_NONBLOCK), "reader")},
        103: {7: (f"pipe:[{ino}]", oct(os.O_RDWR), "rdwr")},
        104: {3: ("/dev/null", oct(os.O_WRONLY), "unrelated")},
    }
    for pid, fds in procs.items():
        (root / str(pid) / "fd").mkdir(parents=True)
        (root / str(pid) / "fdinfo").mkdir(parents=True)
        (root / str(pid) / "comm").write_text(fds[list(fds)[0]][2])
        for fd, (target, flags, _comm) in fds.items():
            os.symlink(target, root / str(pid) / "fd" / str(fd))
            (root / str(pid) / "fdinfo" / str(fd)).write_text(
                f"pos:\t0\nflags:\t{flags}\nino:\t0\n")
    os.close(r)
    os.close(w)

    writers, error = scan_pipe_writers(ino, proc_root=str(root))
    assert error is None
    assert {w["pid"] for w in writers} == {101, 103}
    assert {w["fd"] for w in writers} == {1, 7}
