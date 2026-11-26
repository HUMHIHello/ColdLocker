"""执行前检查：路径是否可用、方向是否安全、空间是否够用。

这里只做判断、不弹任何提示，方便命令行模式和菜单模式共用同一套规则；
要不要创建目标文件夹、要不要无视警告继续，由上层（app.py）问用户。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import fsutil


@dataclass
class Preflight:
    source: Path
    target: Path
    source_exists: bool = False
    target_exists: bool = False
    missing_drive: str = ""
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_bytes: int | None = None
    source_bytes_complete: bool = True
    free_bytes: int | None = None
    top_files: int = 0
    top_dirs: int = 0

    @property
    def fatal(self) -> bool:
        """有致命问题就不能执行。"""
        return bool(self.problems)

    @property
    def space_short(self) -> bool:
        if self.source_bytes is None or self.free_bytes is None:
            return False
        # 留 1% 余量，机械盘写满会非常难受
        return self.source_bytes * 1.01 > self.free_bytes


def check(source: Path, target: Path, *, check_space: bool = True, scan_seconds: float = 3.0) -> Preflight:
    result = Preflight(source=source, target=target)

    # ---- 源 ----
    result.source_exists = source.is_dir()
    if not result.source_exists:
        if source.exists():
            result.problems.append(f"正本路径不是文件夹：{source}")
        else:
            result.problems.append(f"正本文件夹不存在：{source}")
    else:
        try:
            with os.scandir(source):
                pass
        except OSError as exc:
            result.problems.append(f"正本文件夹无法读取：{source}（{exc.strerror or exc}）")
        result.top_files, result.top_dirs = fsutil.dir_stats(source)
        if result.top_files == 0 and result.top_dirs == 0:
            result.warnings.append("正本文件夹是空的：同步会把镜像清空（rclone sync 会让两边完全一致）。")

    # ---- 目标 ----
    result.target_exists = target.is_dir()
    if not result.target_exists:
        result.missing_drive = "" if os.path.exists(fsutil.drive_root(target)) else fsutil.drive_root(target)
        if result.missing_drive:
            result.problems.append(f"镜像所在磁盘 {result.missing_drive} 不存在，移动硬盘是不是没插？")
        elif target.exists():
            result.problems.append(f"镜像路径不是文件夹：{target}")
        else:
            result.warnings.append(f"镜像文件夹不存在，执行时会自动创建：{target}")
    elif not fsutil.is_dir_writable(target):
        # 写一个临时文件来验证，比 os.access 可靠（Windows 上的权限位经常骗人）
        result.problems.append(f"镜像文件夹不可写：{target}（权限不足、磁盘只读或已满）")

    # ---- 方向安全性（这一节是原 bat 完全没有的）----
    if result.source_exists and str(source) and str(target):
        if fsutil.same_path(source, target):
            result.problems.append("正本和镜像是同一个文件夹。")
        elif fsutil.is_subpath(target, source):
            # 目标在源里面：sync 会把备份塞进源目录，越滚越大
            result.problems.append(f"镜像位于正本文件夹内部：{target}（会把备份拷进正本里，请换一个位置）")
        elif fsutil.is_subpath(source, target):
            # 源在目标里面：sync 删除目标端多余文件时会把源自己删掉
            result.problems.append(f"正本位于镜像文件夹内部：{source}（sync 会删掉镜像里多余内容，正本可能被一起删除）")

    # ---- 空间 ----
    if check_space and result.source_exists:
        result.free_bytes = fsutil.free_space(target if result.target_exists else fsutil.drive_root(target))
        size, complete = fsutil.dir_size(source, time_limit=scan_seconds)
        result.source_bytes = size
        result.source_bytes_complete = complete
        if result.free_bytes is not None and result.space_short:
            if complete:
                result.problems.append(
                    f"镜像端剩余空间不足：需要约 {fsutil.human_size(size)}，"
                    f"可用 {fsutil.human_size(result.free_bytes)}。"
                )
            else:
                result.warnings.append(
                    f"镜像端剩余空间可能不足：{fsutil.human_size(result.free_bytes)} 可用，"
                    f"正本体积至少 {fsutil.human_size(size)}（扫描超时，未统计完）。"
                )

    return result


def describe(result: Preflight) -> list[tuple[str, str]]:
    """把检查结果整理成「标签, 内容」的形式，交给界面层去排版。"""
    rows: list[tuple[str, str]] = []
    rows.append(("正本", str(result.source) + ("" if result.source_exists else "  （不存在）")))
    target_note = ""
    if not result.target_exists:
        if result.missing_drive:
            target_note = f"  （磁盘 {result.missing_drive} 未连接）"
        else:
            target_note = "  （不存在，将新建）"
    rows.append(("镜像", str(result.target) + target_note))
    if result.source_bytes is not None:
        approximate = "" if result.source_bytes_complete else "（估算，扫描超时）"
        rows.append(("正本体积", fsutil.human_size(result.source_bytes) + approximate))
    if result.free_bytes is not None:
        rows.append(("镜像可用", fsutil.human_size(result.free_bytes)))
    return rows
