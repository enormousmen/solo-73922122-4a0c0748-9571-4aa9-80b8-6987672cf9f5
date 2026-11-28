"""单次巡检运行的元数据持久化（原子写 JSON）。"""
import json
import os
import tempfile
from typing import Any, Dict

META_FILENAME = "meta.json"


def meta_path(run_dir: str) -> str:
    return os.path.join(run_dir, META_FILENAME)


def write_meta(run_dir: str, meta: Dict[str, Any]) -> None:
    """同卷临时文件 + os.replace，保证 meta.json 要么是旧版要么是新版。"""
    path = meta_path(run_dir)
    fd, tmp = tempfile.mkstemp(prefix=".meta.", suffix=".tmp", dir=run_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def read_meta(run_dir: str) -> Dict[str, Any]:
    with open(meta_path(run_dir), "r", encoding="utf-8") as fh:
        return json.load(fh)
