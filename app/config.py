"""运行期配置，全部可通过环境变量覆盖。"""
import os


def _data_dir() -> str:
    default = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    return os.environ.get("INSPECT_DATA_DIR", default)


DATA_DIR = _data_dir()
RUNS_DIR = os.path.join(DATA_DIR, "runs")

# 辅助进程末行最长暂扣时间（秒），超时后辅助进程自行写末行。
HELPER_TIMEOUT_SECS = float(os.environ.get("INSPECT_HELPER_TIMEOUT", "300"))

# 末行落盘暂扣时，读取线程轮询恢复标记的间隔（秒）。
RESUME_POLL_SECS = float(os.environ.get("INSPECT_RESUME_POLL_SECS", "0.2"))

# 暂扣模式下最多在内存保留多少行；超出后先落盘前面的行，只暂扣末行。
DETAIN_BUFFER_LINES = int(os.environ.get("INSPECT_DETAIN_BUFFER_LINES", "200"))

# 归档文件相对单次运行目录的名字。
ARCHIVE_NAME = "archive.tar.gz"
ARCHIVE_TMP_SUFFIX = ".tmp"

# 运行状态枚举。
STATE_RUNNING = "running"          # 主进程仍在运行
STATE_EXITED = "exited"            # 主进程已退出，输出尚未收齐（末行暂扣中）
STATE_COLLECTED = "collected"      # stdout/stderr 都已 EOF，待归档
STATE_ARCHIVED = "archived"        # 归档成功，可下载
STATE_ARCHIVE_FAILED = "archive_failed"  # 归档写盘失败，半成品不可下载
STATE_INTERRUPTED = "interrupted"  # 服务重启时仍在运行的任务
