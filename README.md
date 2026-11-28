# 巡检归档台（Flask + Docker Compose）

模拟“巡检命令已经退出，但辅助进程还在写最后几行”的场景，并在输出收齐、
归档落盘后才开放下载。详情页对 stdout / stderr 各自给出**写端诊断**，
值班员在主进程退出后仍能查到日志到底还在等谁。

## 模型与状态机

固定 Python 样例（`app/sample_main.py`）：

- 主进程向 stdout/stderr 写巡检行，可选 **成功（退出码 0）** 或 **失败（退出码 17）**。
- 主进程退出前用 `start_new_session` 派生辅助进程 `app/sample_helper.py`；
  主进程退出后辅助进程被 reparent，继续向 stdout 追加“末行”（3 行）。
- 勾选“暂扣辅助进程末行”时，辅助进程轮询运行目录下的 `release` 标记，
  未放行则等待（超时由 `INSPECT_HELPER_TIMEOUT` 控制，默认 300 秒）；
  不暂扣时主进程提前放好标记，末行直接写出。
- 勾选“辅助进程先关 stderr”时，辅助进程启动即关闭 stderr 写端、仍持有
  stdout 写端：用于演示两路输出独立诊断（stderr 先收齐，stdout 仍能查到
  持有写端的实际 PID）。
- 勾选“暂扣末行落盘”时，读取线程把末行暂扣在内存（`resume_reader`
  标记出现前不落盘、不上报 EOF）：演示“写端全关但尚未读完落盘”的
  收尾窗口，期间不可下载；页面点“恢复末行落盘”后才收齐归档。

每次运行的状态（`data/runs/<run_id>/meta.json`）：

| 状态 | 含义 |
| --- | --- |
| `running` | 主进程仍在运行 |
| `exited` | 主进程已退出、真实退出码已记录；输出尚未收齐（末行在途/暂扣中） |
| `collected` | stdout/stderr 均 EOF，待归档 |
| `archived` | 归档成功，**唯一开放下载的状态** |
| `archive_failed` | 归档写盘失败；保留退出码与原始输出，半成品不可下载 |
| `interrupted` | 服务/容器重启时仍在运行的任务，进程已随旧容器消失 |

## 写端诊断（详情页 stdout / stderr 各一项）

每路输出独立诊断，页面徽标 + `/runs/<id>/json` 的 `diagnostics` 字段同源，
轮询时无刷新更新。四种结论：

| 诊断 | 触发条件 |
| --- | --- |
| **等待写端**（黄） | 仍有进程持有本路管道写端，列出**实际 PID**（含进程名与查证来源）。主进程退出后被 reparent、独立运行的辅助进程也能找到 |
| **收尾中**（蓝） | 写端已全部关闭，但 EOF 未到——剩余数据在内核管道/读取侧待读完落盘；末行落盘暂扣时附带说明 |
| **待核实**（红） | 查证失败：`/proc` 受限且登记 PID 也无法确认存活，或服务重启后管道/进程已随旧容器消失 |
| **收齐**（绿） | 该路已 EOF，输出读完并落盘 |

PID 查证采用双路合并（`app/pipe_diagnostics.py`）：

1. **`/proc` 按管道 inode 全量扫描（首选）**：派生时记录两路管道的 inode，
   扫描 `/proc/<pid>/fd` 匹配 `pipe:[inode]`，读 `fdinfo` 的 `flags`
   确认写端（O_WRONLY/O_RDWR），读端和无关进程不列入。reparent 不影响
   inode 匹配，因此主进程退出后的辅助进程照样能被发现。
2. **登记 PID + 存活探测（兜底）**：服务登记主进程 PID；辅助进程启动后
   把自身 PID 写入运行目录 `helper.pid`，通过 `os.kill(pid, 0)` 与
   `/proc/<pid>/stat` 判活（僵尸进程不算持有者）。在 Yama
   `ptrace_scope=1`、无 `CAP_SYS_PTRACE`、hidepid 挂载等无法 readlink
   他人 fd 的环境下自动回退到此路径，列表中标注 `[登记]`。
3. 两路都给不出结论才显示**待核实**；登记进程均已确认退出且未发现任何
   写端时判为**收尾中**，不误报待核实。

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

- 页面上选择主进程成功/失败，可选“暂扣末行”“辅助进程先关 stderr”
  “暂扣末行落盘”“模拟归档写盘失败”，然后发起巡检。
- 详情页轮询刷新；主进程退出后立刻显示退出码，stdout/stderr 各自显示
  写端诊断（等待写端 PID / 收尾中 / 待核实 / 收齐）。
- 暂扣场景下点“放行辅助进程末行”；末行落盘暂扣场景下点“恢复末行落盘”；
  收齐后自动归档，出现下载按钮。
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

测试环境没有 Docker daemon，因此容器化文件只做了静态校验（Dockerfile
指令/构建上下文、compose YAML 与挂载点交叉校验、容器入口 WSGI 可导入）；
功能验证在同等的本机 Python 3.11 + Flask 3.0.3 环境完成（同样的代码路径
与数据卷布局）。

- `pytest tests/`：**10 个场景全部通过**（原 5 个 + 新增 5 个）：
  成功路径、失败退出码、暂扣末行晚到后放行、归档失败后重试、同卷重启恢复；
  两路独立写端诊断（含 reparent 后辅助进程实际 PID）、`/proc` 受限时
  登记 PID 兜底、末行落盘暂扣（收尾中→恢复→归档含末行）、重启后
  interrupted 显示待核实、`/proc` 扫描器合成树单元测试。
- 真实 HTTP 冒烟（curl 驱动运行中的 Flask，两种新场景）：
  - 主进程失败（退出码 17）+ 暂扣 + 辅助进程先关 stderr：主进程退出后
    stderr 立即“收齐”，stdout 显示“等待写端”并列出 reparent 后辅助进程的
    实际 PID（`[登记]` 来源，因本环境 Yama 限制 `/proc` 扫描）；放行前
    下载 403；放行后两路收齐、自动归档、下载 200，tar 内末行
    `inspection-helper: done` 与 MANIFEST 的 `exit_code: 17` 均在。
  - 末行落盘暂扣：辅助进程退出后两路均显示“收尾中”（写端全关、末行停在
    读取侧），`stdout.log` 无末行、无归档文件、下载 403；点“恢复末行
    落盘”后收齐归档，下载 200 且 tar 内 stdout 末三行完整含被暂扣末行。
  - 重复点恢复/放行返回 302 且不产生副作用（幂等保护）。
- 重启恢复实测：运行中断电重启后，未收齐的流诊断为“待核实”、已 EOF 的
  流保持“收齐”，真实退出码与已落盘内容保留，下载仍 403。
- 受限环境说明：本沙箱无任何 capability 且 `ptrace_scope=1`，
  `/proc/<pid>/fd` 的 readlink 对非后代进程返回 EACCES，故 HTTP 冒烟中
  PID 来源显示为 `[登记]`；在默认 Docker（root 运行，具备
  CAP_SYS_PTRACE 或 ptrace_scope 允许）下走 `/proc` 全量扫描，来源显示
  `[/proc]`，两条路径均有自动化测试覆盖。

## 未完成 / 已知限制

- 未在真实 Docker 引擎执行 `docker compose up`（当前环境无 Docker daemon），
  Dockerfile/compose 仅做结构、YAML 与入口校验；建议有 Docker 的环境
  执行一次 `docker compose up --build` 复验，并可在容器内确认
  `/proc` 扫描来源为 `[/proc]`。
- 内置 Flask 开发服务器面向演示；生产应换 gunicorn/uwsgi 等 WSGI 服务。
- 未做鉴权，默认只适合本地/内网演示（`INSPECT_SECRET_KEY` 请按环境修改）。
- 重启时仍在运行的任务只标记 `interrupted`，不会自动接管旧进程
  （旧进程随旧容器消亡，这是容器语义下的预期行为），其写端诊断显示
  “待核实”；已 EOF 的流不受影响，仍显示“收齐”。
- 登记 PID 兜底依赖辅助进程成功写出 `helper.pid`（写盘失败时只剩
  `/proc` 扫描一条路，受限环境下可能退化为“待核实”）。
- 末行落盘暂扣的缓冲行数由 `INSPECT_DETAIN_BUFFER_LINES` 限制（默认 200），
  超出后先落盘前面的行、只暂扣末行；轮询恢复标记间隔由
  `INSPECT_RESUME_POLL_SECS` 控制（默认 0.2 秒）。
- 输出文件按 64KB 上限在页面展示，完整内容以落盘文件和归档为准。
