"""文件系统小工具：体积、剩余空间、路径关系、可写性。

这些函数都做了异常兜底：备份工具不该因为某个目录读不了（权限、坏道、
移动硬盘掉线）就直接崩掉，而是「记一笔、继续走」。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

__all__ = [
    "human_size",
    "human_duration",
    "free_space",
    "dir_size",
    "dir_stats",
    "is_subpath",
    "same_path",
    "drive_root",
    "normalize_path",
    "is_dir_writable",
    "ensure_dir",
    "sanitize_filename",
    "open_in_explorer",
]


def human_size(num: float | int | None) -> str:
    if num is None:
        return "未知"
    value = float(num)
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    for unit in units:
        if abs(value) < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} PiB"


def human_duration(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds * 1000:.0f} 毫秒"
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def free_space(path: Path | str) -> int | None:
    """返回该路径所在卷的剩余字节数；路径不存在时退到盘符根目录。"""
    target = Path(path)
    try:
        usage = os.statvfs(str(target)) if hasattr(os, "statvfs") else None
        if usage is not None:
            return usage.f_bavail * usage.f_frsize
    except OSError:
        pass
    try:
        import shutil

        return shutil.disk_usage(str(target)).free
    except OSError:
        pass
    root = Path(drive_root(str(target)))
    if root.exists():
        try:
            import shutil

            return shutil.disk_usage(str(root)).free
        except OSError:
            return None
    return None


def dir_size(path: Path | str, time_limit: float = 3.0) -> tuple[int, bool]:
    """估算目录体积，超过 time_limit 秒就放弃。

    返回 (字节数, 是否完整)。冷备份场景下源目录通常几 GB，
    快速扫一遍足够判断剩余空间；机械盘上太慢就不强求。
    """
    total = 0
    complete = True
    deadline = time.monotonic() + max(0.1, time_limit)
    stack = [os.fspath(path)]
    while stack:
        if time.monotonic() > deadline:
            complete = False
            break
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        complete = False
        except OSError:
            complete = False
    return total, complete


def dir_stats(path: Path | str, time_limit: float = 3.0) -> tuple[int, int]:
    """统计顶层文件数与子目录数（用于「正本文件夹是不是空的」这类判断）。"""
    files = 0
    dirs = 0
    deadline = time.monotonic() + max(0.1, time_limit)
    try:
        with os.scandir(os.fspath(path)) as iterator:
            for entry in iterator:
                if time.monotonic() > deadline:
                    break
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs += 1
                    elif entry.is_file(follow_symlinks=False):
                        files += 1
                except OSError:
                    continue
    except OSError:
        return files, dirs
    return files, dirs


def normalize_path(value: str | Path) -> str:
    text = str(value).strip().strip('"').strip("'")
    if not text:
        return ""
    # 去掉管道输入里可能出现的孤立代理字符
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    text = os.path.expandvars(os.path.expanduser(text))
    return os.path.normpath(text)


def drive_root(path: str | Path) -> str:
    """取盘符根目录（Windows 下 "F:\\..." -> "F:\\"）。"""
    text = os.path.abspath(os.fspath(path))
    drive, _ = os.path.splitdrive(text)
    if drive:
        return drive + os.sep
    return os.sep


def same_path(left: str | Path, right: str | Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))


def is_subpath(child: str | Path, parent: str | Path) -> bool:
    """child 是否等于或位于 parent 之下。"""
    try:
        child_real = os.path.normcase(os.path.realpath(os.fspath(child)))
        parent_real = os.path.normcase(os.path.realpath(os.fspath(parent)))
        return os.path.commonpath([child_real, parent_real]) == parent_real
    except (OSError, ValueError):
        child_norm = os.path.normcase(os.path.normpath(os.path.abspath(str(child))))
        parent_norm = os.path.normcase(os.path.normpath(os.path.abspath(str(parent))))
        return child_norm == parent_norm or child_norm.startswith(parent_norm.rstrip(os.sep) + os.sep)


def is_dir_writable(path: Path | str) -> bool:
    """真的写一个临时文件来确认可写，比 os.access 可靠。"""
    directory = Path(path)
    if not directory.is_dir():
        return False
    probe = directory / f".__write_test_{os.getpid()}"
    try:
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        try:
            if probe.exists():
                probe.unlink()
        except OSError:
            pass
        return False


def ensure_dir(path: Path | str) -> bool:
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
        return True
    except OSError:
        return False


# Windows 文件名里不允许出现的字符
_INVALID_FILENAME_CHARS = '<>:"/\\|?*'


def sanitize_filename(name: str, fallback: str = "log") -> str:
    cleaned = "".join("_" if ch in _INVALID_FILENAME_CHARS or ord(ch) < 32 else ch for ch in name)
    cleaned = cleaned.strip().strip(".")
    return cleaned or fallback


def open_in_explorer(path: Path | str) -> bool:
    """在资源管理器 / 默认程序里打开路径。"""
    target = os.fspath(path)
    try:
        if os.name == "nt":
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
        return True
    except Exception:
        return False
