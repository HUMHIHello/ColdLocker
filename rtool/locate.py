"""查找 rclone 可执行文件与 rclone.conf。

查找顺序（先命中先得）：
    rclone.exe : 命令行参数 → 配置文件 → 脚本同目录（含 rclone/ 子目录、
                 rclone-v*/ 版本目录、bin/、tools/）→ PATH → 常见安装位置
    rclone.conf: 命令行参数 → 配置文件 → 环境变量 RCLONE_CONFIG → 脚本同目录
                 → %APPDATA%\\rclone\\rclone.conf → ~/.config/rclone/rclone.conf

跨机器使用时不依赖任何固定盘符：找不到就让上层去问用户。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

_RCLONE_VERSION_RE = re.compile(r"rclone\s+v?(\d+(?:\.\d+)+)", re.IGNORECASE)
_VERSION_IN_DIR_RE = re.compile(r"rclone[-_ ]?v?(\d+(?:[._]\d+)*)", re.IGNORECASE)

# rclone 的固定存放目录：更新后名字不变，省得每次跟着版本号改文件夹名
RCLONE_DIR_NAME = "rclone"

# 脚本目录里值得尝试的相对位置
_RELATIVE_HINTS: tuple[str, ...] = (
    "rclone.exe",
    "rclone/rclone.exe",
    "bin/rclone.exe",
    "tools/rclone.exe",
    "rclone/bin/rclone.exe",
)


def parse_version(text: str) -> tuple[int, ...]:
    """把 "v1.76.0" / "1.7.3" 解析成可比较的元组。"""
    numbers = re.findall(r"\d+", text or "")
    if not numbers:
        return (0,)
    return tuple(int(part) for part in numbers[:4])


@lru_cache(maxsize=32)
def rclone_version(exe: str) -> str | None:
    """运行一次 rclone version 取版本号；失败返回 None（说明这个 exe 不能用）。"""
    try:
        completed = subprocess.run(
            [exe, "version"],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = (completed.stdout or b"") + (completed.stderr or b"")
    text = output.decode("utf-8", errors="replace")
    match = _RCLONE_VERSION_RE.search(text)
    if not match:
        return None
    return match.group(1)


def clear_version_cache() -> None:
    rclone_version.cache_clear()


def _common_install_paths() -> list[Path]:
    paths: list[Path] = []
    env = os.environ
    for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = env.get(key)
        if base:
            paths.append(Path(base) / "rclone" / "rclone.exe")
    local_appdata = env.get("LOCALAPPDATA")
    if local_appdata:
        paths.append(Path(local_appdata) / "Microsoft" / "WinGet" / "Links" / "rclone.exe")
        paths.append(Path(local_appdata) / "Programs" / "rclone" / "rclone.exe")
    user_profile = env.get("USERPROFILE")
    if user_profile:
        paths.append(Path(user_profile) / "scoop" / "shims" / "rclone.exe")
        paths.append(Path(user_profile) / "bin" / "rclone.exe")
    choco = env.get("ChocolateyInstall")
    if choco:
        paths.append(Path(choco) / "bin" / "rclone.exe")
    # 非 Windows 上的常见位置，顺手支持
    paths.extend([Path("/usr/bin/rclone"), Path("/usr/local/bin/rclone")])
    return paths


def is_versioned_dir(path: Path) -> bool:
    """文件夹名里带版本号吗（rclone-v1.76.0-windows-amd64 这种）。"""
    return bool(_VERSION_IN_DIR_RE.search(path.name))


def _versioned_dirs(script_dir: Path) -> list[Path]:
    """脚本同目录下的 rclone-v1.73.0-windows-amd64 这类文件夹，按版本号从高到低。"""
    found: list[tuple[tuple[int, ...], Path]] = []
    try:
        for entry in script_dir.iterdir():
            if not entry.is_dir():
                continue
            match = _VERSION_IN_DIR_RE.search(entry.name)
            if not match:
                continue
            candidate = entry / "rclone.exe"
            if candidate.is_file():
                version = parse_version(match.group(1).replace("_", "."))
                found.append((version, candidate))
    except OSError:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in found]


def _dedupe(paths: list[tuple[Path, str]]) -> list[tuple[Path, str]]:
    seen: set[str] = set()
    result: list[tuple[Path, str]] = []
    for path, origin in paths:
        key = os.path.normcase(os.path.abspath(os.fspath(path)))
        if key in seen:
            continue
        seen.add(key)
        result.append((path, origin))
    return result


def find_rclone(script_dir: Path, configured: str = "") -> tuple[Path | None, str]:
    """返回 (rclone.exe 路径, 来源说明)；找不到返回 (None, "")。"""
    candidates: list[tuple[Path, str]] = []

    if configured:
        candidates.append((Path(configured), "配置/参数指定"))

    for relative in _RELATIVE_HINTS:
        candidates.append((script_dir / relative, "脚本同目录"))

    for candidate in _versioned_dirs(script_dir):
        candidates.append((candidate, "脚本同目录的版本文件夹"))

    for name in ("rclone", "rclone.exe"):
        located = shutil.which(name)
        if located:
            candidates.append((Path(located), "系统 PATH"))
            break

    for candidate in _common_install_paths():
        candidates.append((candidate, "常见安装位置"))

    for path, origin in _dedupe(candidates):
        if not path.is_file():
            continue
        if rclone_version(str(path)) is None:
            continue
        return path, origin

    # 配置里写的路径存在但不能运行，单独提示一下更有用
    if configured:
        bad = Path(configured)
        if bad.is_file():
            return None, f"{bad} 存在但无法运行（可能不是有效的 rclone.exe）"
    return None, ""


def find_rclone_config(script_dir: Path, configured: str = "") -> tuple[Path | None, str]:
    candidates: list[tuple[Path, str]] = []

    if configured:
        candidates.append((Path(configured), "配置/参数指定"))

    env_config = os.environ.get("RCLONE_CONFIG", "").strip()
    if env_config:
        candidates.append((Path(env_config), "环境变量 RCLONE_CONFIG"))

    candidates.append((script_dir / "rclone.conf", "脚本同目录（便携）"))

    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append((Path(appdata) / "rclone" / "rclone.conf", "%APPDATA%\\rclone"))

    candidates.append((Path.home() / ".config" / "rclone" / "rclone.conf", "~/.config/rclone"))

    for path, origin in _dedupe(candidates):
        if path.is_file():
            return path, origin
    return None, ""


def first_existing(candidates: list[str], kind: str = "dir") -> tuple[str, str]:
    """在候选路径里挑第一个存在的，返回 (路径, 命中的原始写法)。"""
    for raw in candidates:
        if not raw:
            continue
        expanded = os.path.expandvars(os.path.expanduser(raw.strip().strip('"')))
        path = Path(os.path.normpath(expanded))
        exists = path.is_dir() if kind == "dir" else path.exists()
        if exists:
            return str(path), raw
    return "", ""


def describe_missing_drive(path: str) -> str:
    """如果路径所在磁盘不存在，返回盘符说明；否则返回空串。"""
    if not path:
        return ""
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    if not drive:
        return ""
    root = drive + os.sep
    if not os.path.exists(root):
        return drive
    return ""


def script_dir() -> Path:
    """脚本所在目录；PyInstaller 打包后是 exe 所在目录而不是临时解包目录。"""
    import sys

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent
