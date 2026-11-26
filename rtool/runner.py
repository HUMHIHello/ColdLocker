"""执行 rclone 并把过程写进日志。

为什么让 rclone 自己写日志文件（--log-file）而不是读取子进程输出：
* 直接继承控制台，rclone 的 --progress 进度条原样显示，体验和手动敲命令一致；
* rclone 的日志文件里既有每个文件的动作，也有最后的统计块，正好当「输出摘要」；
* 我们的日志和 rclone 日志合成一个文件，出问题时只看一个地方就够。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import fsutil
from .config import Config

# rclone 日志行的格式：2026/11/26 23:19:38 INFO  : 文件: 动作
_LOG_LINE_RE = re.compile(r"^(?P<ts>\d{4}/\d\d/\d\d \d\d:\d\d:\d\d)\s+(?P<level>[A-Z]+)\s*:\s?(?P<rest>.*)$")

# 预演时的动作
_DRY_COPY = "Skipped copy as --dry-run is set"
_DRY_MOVE = "Skipped move as --dry-run is set"
_DRY_DELETE = "Skipped delete as --dry-run is set"

# 真实同步时的动作
_REAL_COPY = "Copied ("
_REAL_DELETE = "Deleted"
_REAL_UPDATE = "Updated modification time"

_STAT_KEYS = (
    "Transferred:",
    "Checks:",
    "Deleted:",
    "Renamed:",
    "Errors:",
    "Elapsed time:",
    "Server side copies:",
    "Transferring:",
    "Elapsed:",
)


@dataclass
class LogStats:
    """从日志里数出来的动作条数。"""

    to_copy: int = 0
    to_delete: int = 0
    to_move: int = 0
    copied_new: int = 0
    copied_replaced: int = 0
    deleted: int = 0
    updated: int = 0
    errors: int = 0

    @property
    def planned_copy(self) -> int:
        return self.to_copy + self.to_move

    @property
    def copied(self) -> int:
        return self.copied_new + self.copied_replaced

    @property
    def changed(self) -> int:
        return self.copied + self.deleted + self.updated


@dataclass
class RunResult:
    command: list[str] = field(default_factory=list)
    exit_code: int = 0
    log_path: Path | None = None
    duration: float = 0.0
    dry_run: bool = False
    stats: LogStats = field(default_factory=LogStats)
    summary: list[str] = field(default_factory=list)
    error_lines: list[str] = field(default_factory=list)
    message: str = ""
    interrupted: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def render_command(command: list[str]) -> str:
    """命令行转成 Windows cmd 下可复制的样子。"""
    if os.name == "nt":
        return subprocess.list2cmdline(command)
    import shlex

    return shlex.join(command)


def _log_filename(mode: str, label: str, suffix: str = "") -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = fsutil.sanitize_filename(label, "task").replace(" ", "_")[:40]
    return f"{stamp}_{mode}_{safe}{suffix}.log"


def make_log_path(log_dir: Path, *, dry_run: bool, label: str) -> Path:
    mode = "dryrun" if dry_run else "sync"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / _log_filename(mode, label)
    counter = 2
    while path.exists():  # 同一秒内连续跑多个子目录时避免覆盖
        path = log_dir / _log_filename(mode, label, f"-{counter}")
        counter += 1
    return path


def build_command(
    rclone_exe: Path,
    source: Path,
    target: Path,
    *,
    config: Config,
    rclone_conf: Path | None,
    log_path: Path,
    dry_run: bool,
    extra_args: list[str] | None = None,
) -> list[str]:
    """组装 rclone sync 命令。用户自定义参数在前，关键参数在后，避免被覆盖。"""
    command: list[str] = [str(rclone_exe), "sync", str(source), str(target)]
    command.extend(config.common_args)
    command.extend(config.extra_args if extra_args is None else extra_args)
    if dry_run:
        command.append("--dry-run")
    if rclone_conf is not None:
        command.extend(["--config", str(rclone_conf)])
    command.extend(["--log-file", str(log_path), "--log-level", (config.log_level or "INFO").upper()])
    return command


def _write_header(
    handle,
    *,
    position: str,
    source: Path,
    target: Path,
    command: list[str],
    dry_run: bool,
    rclone_exe: Path,
    rclone_conf: Path | None,
) -> None:
    mode = "预演（--dry-run，不会修改任何文件）" if dry_run else "实际同步（会把镜像改成与正本一致）"
    handle.write("# " + "=" * 66 + "\n")
    handle.write("# rclone 冷备份日志\n")
    handle.write(f"# 开始时间 : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
    handle.write(f"# 模式     : {mode}\n")
    handle.write(f"# 序号     : {position}\n")
    handle.write(f"# 正本     : {source}\n")
    handle.write(f"# 镜像     : {target}\n")
    handle.write(f"# rclone   : {rclone_exe}\n")
    handle.write(f"# 配置文件 : {rclone_conf if rclone_conf else '（未使用）'}\n")
    handle.write(f"# 命令     : {render_command(command)}\n")
    handle.write("# " + "=" * 66 + "\n\n")
    handle.flush()


def _write_footer(handle, *, exit_code: int, duration: float, stats: LogStats) -> None:
    verdict = "成功" if exit_code == 0 else "失败"
    handle.write("\n# " + "-" * 66 + "\n")
    handle.write(f"# 结束时间 : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
    handle.write(f"# 耗时     : {fsutil.human_duration(duration)}\n")
    handle.write(f"# 退出码   : {exit_code}（{verdict}）\n")
    if stats.to_copy or stats.to_delete or stats.to_move:
        handle.write(
            f"# 预演统计 : 将新增/更新 {stats.planned_copy} 个文件，将删除 {stats.to_delete} 个文件\n"
        )
    if stats.copied or stats.deleted or stats.updated:
        handle.write(
            f"# 实际统计 : 新增 {stats.copied_new}，更新 {stats.copied_replaced}，"
            f"删除 {stats.deleted}，仅改属性 {stats.updated}\n"
        )
    if stats.errors:
        handle.write(f"# 错误条数 : {stats.errors}\n")
    handle.write("# 说明     : rclone sync 会让镜像与正本完全一致，镜像里多余的文件会被删除\n")
    handle.write("# " + "-" * 66 + "\n")


def _classify(rest: str, stats: LogStats, dry_run: bool) -> None:
    if _DRY_COPY in rest:
        stats.to_copy += 1
    elif _DRY_MOVE in rest:
        stats.to_move += 1
    elif _DRY_DELETE in rest:
        stats.to_delete += 1
    if not dry_run:
        if _REAL_COPY in rest:
            if "replaced existing" in rest:
                stats.copied_replaced += 1
            else:
                stats.copied_new += 1
        elif rest.rstrip().endswith(_REAL_DELETE):
            stats.deleted += 1
        elif _REAL_UPDATE in rest:
            stats.updated += 1


def parse_log(log_path: Path, dry_run: bool) -> tuple[LogStats, list[str], list[str]]:
    """读取日志，返回 (统计, 末尾统计块, 关键错误行)。"""
    stats = LogStats()
    summary: list[str] = []
    errors: list[str] = []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return stats, summary, errors

    for line in lines:
        match = _LOG_LINE_RE.match(line)
        if not match:
            continue
        level = match.group("level")
        rest = match.group("rest")
        if level in ("ERROR", "CRITICAL"):
            stats.errors += 1
            errors.append(line.strip())
            continue
        if level == "NOTICE" and dry_run:
            _classify(rest, stats, dry_run)
        elif level == "INFO":
            _classify(rest, stats, dry_run)
            if "Failed to" in rest or "error" in rest.lower():
                errors.append(line.strip())

    # 末尾的统计块（rclone 结束时打印的 Transferred/Checks/Deleted...）。
    # 这个块里可能出现两次 Transferred（字节和文件数），所以要找完整的一块，
    # 不能只从最后一个 Transferred 开始截。
    stripped_lines = [_LOG_LINE_RE.sub(r"\g<rest>", line).strip() for line in lines]
    blocks: list[list[str]] = []
    current: list[str] = []
    for text in stripped_lines:
        if text.startswith(_STAT_KEYS):
            current.append(text)
        else:
            if len(current) >= 2:
                blocks.append(current)
            current = []
    if len(current) >= 2:
        blocks.append(current)
    if blocks:
        summary = list(blocks[-1])
    return stats, summary, errors[-15:]


def prune_logs(log_dir: Path, keep: int) -> int:
    """只保留最近 keep 个日志文件，返回删除的数量。"""
    if keep <= 0:
        return 0
    try:
        files = sorted(
            (p for p in log_dir.glob("*.log") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return 0
    removed = 0
    for stale in files[keep:]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def run(
    *,
    rclone_exe: Path,
    source: Path,
    target: Path,
    dry_run: bool,
    config: Config,
    rclone_conf: Path | None,
    log_dir: Path,
    label: str,
    position: str = "",
    quiet: bool = False,
    extra_args: list[str] | None = None,
) -> RunResult:
    """执行一次 rclone sync，并把过程写进日志。

    quiet=True 时（预演用）不把 rclone 的控制台输出打到屏幕上，
    只记进日志——预演的结果我们只给一句统计，屏幕上没有滚动的必要。
    extra_args 给定时覆盖 config.extra_args（编组可以有自己的额外参数）。
    """
    log_path = make_log_path(log_dir, dry_run=dry_run, label=label)
    command = build_command(
        rclone_exe,
        source,
        target,
        config=config,
        rclone_conf=rclone_conf,
        log_path=log_path,
        dry_run=dry_run,
        extra_args=extra_args,
    )
    result = RunResult(command=command, log_path=log_path, dry_run=dry_run)

    started = time.monotonic()
    try:
        handle = log_path.open("a", encoding="utf-8", errors="replace", newline="\n")
    except OSError as exc:
        # 日志都写不进去（目录只读等），只好放弃
        result.exit_code = -1
        result.message = f"无法写入日志文件 {log_path}：{exc}"
        return result

    with handle:
        _write_header(
            handle,
            position=position or label,
            source=source,
            target=target,
            command=command,
            dry_run=dry_run,
            rclone_exe=rclone_exe,
            rclone_conf=rclone_conf,
        )
        try:
            # 先把我们自己的输出刷出去，否则重定向到文件时 rclone 的输出会跑到前面
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        console_text = ""
        try:
            if quiet:
                completed = subprocess.run(command, check=False, capture_output=True)
                result.exit_code = completed.returncode
                console_text = (completed.stdout or b"").decode("utf-8", errors="replace")
                console_text += (completed.stderr or b"").decode("utf-8", errors="replace")
            else:
                result.exit_code = subprocess.run(command, check=False).returncode
        except KeyboardInterrupt:
            # Ctrl+C 时 rclone 也收到了同一个信号，Popen 退出前会等它结束
            result.exit_code = 130
            result.message = "已按 Ctrl+C 中断"
            result.interrupted = True
        except OSError as exc:
            result.exit_code = -1
            result.message = f"无法启动 rclone：{exc}"

        if console_text.strip():
            handle.write("# ---- rclone 控制台输出 ----\n")
            handle.write(console_text if console_text.endswith("\n") else console_text + "\n")
            handle.write("\n")

    result.duration = time.monotonic() - started
    result.stats, result.summary, result.error_lines = parse_log(log_path, dry_run)

    try:
        with log_path.open("a", encoding="utf-8", errors="replace", newline="\n") as handle:
            _write_footer(
                handle,
                exit_code=result.exit_code,
                duration=result.duration,
                stats=result.stats,
            )
    except OSError:
        pass

    prune_logs(log_dir, config.keep_logs)
    return result
