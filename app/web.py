"""Flask 归档页：发起巡检、查看状态/输出、放行末行、归档重试与下载。"""
from __future__ import annotations

import os

from flask import (
    Flask, abort, flash, redirect, render_template, request, send_file, url_for,
)

from . import config, run_manager


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("INSPECT_SECRET_KEY", "dev-secret-key")

    os.makedirs(config.RUNS_DIR, exist_ok=True)
    counts = run_manager.recover_on_startup()
    app.logger.info("startup recovery: %s", counts)

    @app.get("/")
    def index():
        runs = run_manager.list_runs()
        return render_template("index.html", runs=runs, config=config)

    @app.post("/runs")
    def create_run():
        outcome = request.form.get("outcome", "ok")
        hold_helper = request.form.get("hold_helper") == "on"
        simulate_fail = request.form.get("simulate_fail") == "on"
        close_helper_stderr = request.form.get("close_helper_stderr") == "on"
        detain_last_line = request.form.get("detain_last_line") == "on"
        try:
            run_id = run_manager.start_run(
                outcome, hold_helper, simulate_fail,
                close_helper_stderr=close_helper_stderr,
                detain_last_line=detain_last_line,
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        return redirect(url_for("show_run", run_id=run_id))

    @app.get("/runs/<run_id>")
    def show_run(run_id: str):
        meta = run_manager.get_meta(run_id)
        if meta is None:
            abort(404)
        stdout = run_manager.read_output(run_id, "stdout")
        stderr = run_manager.read_output(run_id, "stderr")
        diag = run_manager.diagnostics(run_id)
        return render_template("run.html", meta=meta, stdout=stdout,
                               stderr=stderr, diag=diag, config=config)

    @app.get("/runs/<run_id>/json")
    def run_json(run_id: str):
        meta = run_manager.get_meta(run_id)
        if meta is None:
            abort(404)
        # 附带两路写端诊断，供页面无刷新轮询更新。
        payload = dict(meta)
        payload["diagnostics"] = run_manager.diagnostics(run_id)
        return payload

    @app.post("/runs/<run_id>/resume")
    def resume(run_id: str):
        meta = run_manager.get_meta(run_id)
        if meta is None:
            abort(404)
        if run_manager.resume_reader(run_id):
            flash("已恢复末行落盘，输出收齐后将自动归档。", "ok")
        else:
            flash("当前运行没有等待恢复落盘的末行。", "error")
        return redirect(url_for("show_run", run_id=run_id))

    @app.post("/runs/<run_id>/release")
    def release(run_id: str):
        meta = run_manager.get_meta(run_id)
        if meta is None:
            abort(404)
        if run_manager.release_helper(run_id):
            flash("已放行辅助进程末行。", "ok")
        else:
            flash("当前运行没有等待放行的辅助进程。", "error")
        return redirect(url_for("show_run", run_id=run_id))

    @app.post("/runs/<run_id>/retry")
    def retry(run_id: str):
        meta = run_manager.get_meta(run_id)
        if meta is None:
            abort(404)
        try:
            updated = run_manager.retry_archive(run_id)
        except RuntimeError as exc:
            flash(str(exc), "error")
            return redirect(url_for("show_run", run_id=run_id))
        if updated["state"] == config.STATE_ARCHIVED:
            flash("归档成功，可以下载。", "ok")
        else:
            flash("归档仍然失败：" + str(updated.get("archive_error")), "error")
        return redirect(url_for("show_run", run_id=run_id))

    @app.post("/runs/<run_id>/simulate-failure")
    def simulate_failure(run_id: str):
        meta = run_manager.get_meta(run_id)
        if meta is None:
            abort(404)
        enabled = request.form.get("enabled") == "true"
        run_manager.set_simulate_failure(run_id, enabled)
        flash("归档失败模拟已" + ("开启" if enabled else "关闭") + "。", "ok")
        return redirect(url_for("show_run", run_id=run_id))

    @app.get("/runs/<run_id>/download")
    def download(run_id: str):
        meta = run_manager.get_meta(run_id)
        if meta is None:
            abort(404)
        # 只有归档成功、且归档文件真实存在才开放下载。
        if meta["state"] != config.STATE_ARCHIVED:
            abort(403)
        path = run_manager.archive_path(run_id)
        if not os.path.exists(path):
            abort(404)
        return send_file(
            path,
            mimetype="application/gzip",
            as_attachment=True,
            download_name=f"inspection-{run_id}.tar.gz",
        )

    return app
