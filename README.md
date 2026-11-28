# 巡检归档台（Flask + Docker Compose）

模拟“巡检命令已经退出，但辅助进程还在写最后几行”的场景，并在输出收齐、
归档落盘后才开放下载。

## 模型与状态机

固定 Python 样例（`app/sample_main.py`）：

- 主进程向 stdout/stderr 写巡检行，可选 **成功（退出码 0）** 或 **失败（退出码 17）**。
- 主进程退出前用 `start_new_session` 派生辅助进程 `app/sample_helper.py`；
  主进程退出后辅助进程被 reparent，继续向 stdout 追加“末行”（3 行）。
- 勾选“暂扣辅助进程末行”时，辅助进程轮询运行目录下的 `release` 标记，
  未放行则等待（超时由 `INSPECT_HELPER_TIMEOUT` 控制，默认 300 秒）；
  不暂扣时主进程提前放好标记，末行直接写出。

每次运行的状态（`data/runs/<run_id>/meta.json`）：

| 状态 | 含义 |
| --- | --- |
| `running` | 主进程仍在运行 |
| `exited` | 主进程已退出、真实退出码已记录；输出尚未收齐（末行在途/暂扣中） |
| `collected` | stdout/stderr 均 EOF，待归档 |
| `archived` | 归档成功，**唯一开放下载的状态** |
| `archive_failed` | 归档写盘失败；保留退出码与原始输出，半成品不可下载 |
| `interrupted` | 服务/容器重启时仍在运行的任务，进程已随旧容器消失 |

关键保证：

- **退出码真实且及时**：`wait()` 返回后立即把真实退出码写入 meta，页面立刻可见。
- **输出逐行落盘**：两个读取线程逐行写 `stdout.log`/`stderr.log` 并 fsync；
  两个流都 EOF 才标记“收齐”，随后自动归档。
- **原子归档**：先写 `archive.tar.gz.tmp`，成功后 `os.replace` 原子改名；
  任何失败都删除半成品，目录里不会留下可下载文件。
- **下载闸门**：仅 `archived` 且文件真实存在时才允许下载（其他状态返回 403）。
- **失败可重试**：归档失败只影响归档，原始输出与退出码不动；关闭失败模拟后
  可在页面重试（或重启容器后重试），**不需要重跑巡检命令**。
- **同卷重启恢复**：数据都在 `/data` 数据卷。重启时扫描 meta：
  仍在运行的任务标记 `interrupted`（保留已落盘内容）；输出已收齐的失败任务
  保持可重试；已归档的任务若文件仍在则继续可下载。

## 运行（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 页面上选择主进程成功/失败，可选“暂扣末行”“模拟归档写盘失败”，然后发起巡检。
- 详情页轮询刷新；主进程退出后立刻显示退出码。
- 暂扣场景下点“放行辅助进程末行”；收齐后自动归档，出现下载按钮。
- 归档失败时：点“关闭失败模拟”再点“重试归档”。
- `docker compose down`（不加 `-v`）后重新 `up`，命名卷 `inspect-data`
  保留全部数据，可继续重试/下载。

## 本地开发与测试

```bash
python3 -m venv --without-pip .venv   # 若系统缺 ensurepip，先 bootstrap pip
.venv/bin/pip install -r requirements.txt pytest
INSPECT_DATA_DIR=./data .venv/bin/python -m app
.venv/bin/python -m pytest tests/ -v
```

## 实测记录（本仓库环境）

测试环境没有 Docker daemon，因此容器化文件只做了静态校验；功能验证在
同等的本机 Python 3.11 + Flask 3.0.3 环境完成（同样的代码路径与数据卷布局）。

- `pytest tests/`：5 个端到端场景全部通过
  （成功路径、失败退出码、暂扣末行晚到后放行、归档失败后重试、同卷重启恢复）。
- 真实 HTTP 冒烟（curl + 两个/三个服务实例共用同一数据目录模拟重启）：
  - 主进程失败 + 暂扣：退出码 17 立即出现，放行前状态 `exited`、下载 403；
  - 放行后输出收齐，归档按模拟预期失败，无 `archive.tar.gz`/`.tmp` 残留，
    原始 stdout/stderr 与退出码保留，下载 403；
  - 带失败标记重试仍失败；关闭模拟后重试成功，下载 200，tar 内含
    `meta.json / stdout.log / stderr.log / MANIFEST.txt`，MANIFEST 记录退出码 17；
  - 同卷“重启”后：暂扣中的任务变 `interrupted` 且输出保留；已归档任务
    仍可下载且字节一致；`archive_failed` 任务可直接重试归档成功，未重跑命令。

## 未完成 / 已知限制

- 未在真实 Docker 引擎中执行 `docker compose up`（当前环境无 Docker daemon），
  Dockerfile/compose 仅做结构与 YAML 校验。
- 内置 Flask 开发服务器面向演示；生产应换 gunicorn/uwsgi 等 WSGI 服务。
- 未做鉴权，默认只适合本地/内网演示（`INSPECT_SECRET_KEY` 请按环境修改）。
- 重启时仍在运行的任务只标记 `interrupted`，不会自动接管旧进程
  （旧进程随旧容器消亡，这是容器语义下的预期行为）。
- 输出文件按 64KB 上限在页面展示，完整内容以落盘文件和归档为准。
