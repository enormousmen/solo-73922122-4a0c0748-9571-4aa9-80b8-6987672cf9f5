"""端到端场景测试：通过 Flask 测试客户端驱动真实子进程。

覆盖：
1. 成功路径：主进程退出码立即可见，末行收齐后自动归档并开放下载。
2. 失败路径：主进程非零退出码被准确保留。
3. 晚到输出：暂扣辅助进程末行 -> 主进程先退 -> 手动放行 -> 收齐 -> 归档。
4. 归档写盘失败：保留退出码与原始输出，半成品不可下载；关闭模拟后重试成功。
5. 重启恢复：用同一数据卷重建 app，已收齐输出可重试归档，无需重跑命令。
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
