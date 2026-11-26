"""执行 rclone 并把过程写进日志。

为什么让 rclone 自己写日志文件（--log-file）而不是读取子进程输出：
* 日志文件里既有每个文件的动作，也有统计块，正好当「输出摘要」；
* 我们的日志和 rclone 日志合成一个文件，出问题时只看一个地方就够；
* 屏幕上的输出可以完全关掉——rclone 的原文只说给日志听，界面上只出现
  本工具自己的话（用户要求：执行时不显示任何非提示的文字）。

屏幕上看不到 rclone 的输出，又不想让人以为卡死，所以多了一条进度通道：
rclone 每 2 秒往日志里写一次统计块（--stats 2s），后台线程跟着读日志尾部，
把「已比对 / 已复制 / 速度 / 预计剩余」折算成一行进度交给界面层刷新。
"""

from __future__ import annotations

import codecs
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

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

# rclone 统计块（--stats 2s 写进日志文件）的两种进度行：
#   Transferred:   	  1.234 GiB / 5.678 GiB, 22%, 12.3 MiB/s, ETA 5m3s   ← 字节
#   Transferred:            123 / 456, 27%                             ← 文件数
#   Checks:                1234 / 5678, 22%, Listed 9999
_STATS_BYTES_RE = re.compile(
    r"^Transferred:\s+(?P<done>[\d.]+)\s*(?P<done_unit>[KMGTP]?i?B)\s*/\s*"
    r"(?P<total>[\d.]+)\s*(?P<total_unit>[KMGTP]?i?B),\s*\d+%,\s*"
    r"(?P<speed>[\d.]+\s*[KMGTP]?i?B/s)(?:,\s*ETA\s+(?P<eta>[^,]+))?"
)
_STATS_FILES_RE = re.compile(r"^Transferred:\s+(?P<done>\d+)\s*/\s*(?P<total>\d+)\s*,")
_STATS_CHECKS_RE = re.compile(r"^Checks:\s+(?P<done>\d+)\s*/\s*(?P<total>\d+)")
_STATS_LISTED_RE = re.compile(r"Listed\s+(?P<listed>\d+)")

_SIZE_FACTORS = {
    "B": 1,
    "KiB": 1024,
    "MiB": 1024**2,
    "GiB": 1024**3,
    "TiB": 1024**4,
    "PiB": 1024**5,
}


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


@dataclass
class ProgressState:
    """进度的一帧快照，全部来自 rclone 写进日志的统计块和动作行。

    界面层只拿它拼一句话（见 progress_text），不关心这些数字怎么来的；
    预演和同步共用同一份结构，措辞按 dry_run 区分。
    """

    dry_run: bool = True
    elapsed: float = 0.0
    listed: int = 0  # rclone 已列出（发现）的文件数
    checked: int = 0  # 已比对 / 已检查的文件数
    checks_total: int = 0
    copied: int = 0  # 预演 = 待复制，同步 = 已复制
    deleted: int = 0  # 预演 = 待删除，同步 = 已删除
    files_done: int = 0  # rclone 统计块里的文件进度
    files_total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    speed: str = ""
    eta: str = ""
    errors: int = 0


def progress_text(state: ProgressState) -> str:
    """把一帧快照拼成给人看的一句话（不含「用时」，那部分由 ui.Progress 统一加）。"""
    parts: list[str] = []

    if state.dry_run:
        if state.checks_total:
            parts.append(f"已比对 {state.checked}/{state.checks_total}")
        elif state.checked:
            parts.append(f"已比对 {state.checked} 个")
        elif state.listed:
            parts.append(f"已列出 {state.listed} 个")
        else:
            parts.append("正在扫描目录")
        if state.copied:
            parts.append(f"待复制 {state.copied}")
        if state.deleted:
            parts.append(f"待删除 {state.deleted}")
    else:
        if state.files_total:
            parts.append(f"已复制 {state.files_done}/{state.files_total}")
        elif state.copied:
            parts.append(f"已复制 {state.copied} 个")
        else:
            parts.append("正在准备")
        if state.deleted:
            parts.append(f"已删除 {state.deleted}")
        if state.speed:
            parts.append(state.speed)
        if state.eta and state.eta not in ("-", "0s"):
            parts.append(f"剩余 {state.eta}")

    if state.errors:
        parts.append(f"错误 {state.errors} 条")
    return " · ".join(parts)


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


def _without_progress(command: list[str]) -> list[str]:
    """去掉 --progress：屏幕上不显示 rclone 的输出，进度条只会白白写进日志。"""
    return [arg for arg in command if arg != "--progress" and not arg.startswith("--progress=")]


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
    quiet: bool = False,
) -> list[str]:
    """组装 rclone sync 命令。用户自定义参数在前，关键参数在后，避免被覆盖。"""
    command: list[str] = [str(rclone_exe), "sync", str(source), str(target)]
    command.extend(config.common_args)
    command.extend(config.extra_args if extra_args is None else extra_args)
    if dry_run:
        command.append("--dry-run")
    if rclone_conf is not None:
        command.extend(["--config", str(rclone_conf)])
    if quiet:
        command = _without_progress(command)
    # 每 2 秒往日志里写一次统计块：界面靠它算「已复制多少、速度、还剩多久」，
    # 出问题时人工翻日志也方便。默认的 1 分钟对界面的进度来说太慢了。
    command.extend(["--stats", "2s"])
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
        if rest.startswith(_STAT_KEYS):
            # --stats 2s 让 rclone 每 2 秒往日志里写一次统计块（给进度用）。
            # 这些行不是文件动作；而且 "Errors: 0" 里带 error 字样，会被下面
            # 的子串判断误当成错误行，所以整块跳过。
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


def _to_bytes(value: str, unit: str) -> int:
    try:
        number = float(value)
    except ValueError:
        return 0
    return int(number * _SIZE_FACTORS.get(unit, 1))


def _apply_stats_line(rest: str, state: ProgressState) -> bool:
    """把统计块的一行折进进度快照。返回 True 表示这是统计行（不是文件动作）。"""
    match = _STATS_BYTES_RE.match(rest)
    if match:
        state.bytes_done = _to_bytes(match.group("done"), match.group("done_unit"))
        state.bytes_total = _to_bytes(match.group("total"), match.group("total_unit"))
        state.speed = match.group("speed").strip()
        state.eta = (match.group("eta") or "").strip()
        return True

    match = _STATS_FILES_RE.match(rest)
    if match:
        state.files_done = int(match.group("done"))
        state.files_total = int(match.group("total"))
        return True

    match = _STATS_CHECKS_RE.match(rest)
    if match:
        state.checked = int(match.group("done"))
        state.checks_total = int(match.group("total"))
        listed = _STATS_LISTED_RE.search(rest)
        if listed:
            state.listed = int(listed.group("listed"))
        return True

    # Deleted / Errors / Elapsed time / Transferring 这些行暂时用不上，
    # 但必须认出来，否则会被当成文件动作统计（"Errors: 0" 还会被当成错误）。
    return rest.startswith(_STAT_KEYS)


class _LogWatcher:
    """跟着日志尾巴读，把新行折成进度快照交给界面层。

    为什么读日志而不是读 rclone 的输出：屏幕上的 rclone 输出是关掉的
    （subprocess 用管道收走），而 --log-file 里本来就有同样的内容，一份数据两用。
    """

    _POLL_SECONDS = 0.25

    def __init__(
        self,
        log_path: Path,
        offset: int,
        dry_run: bool,
        callback: Callable[[ProgressState], None],
    ) -> None:
        self._log_path = log_path
        self._offset = max(0, offset)
        self._dry_run = dry_run
        self._callback = callback
        self._started = time.monotonic()
        self._stop = threading.Event()
        self._state = ProgressState(dry_run=dry_run)
        self._stats = LogStats()
        self._thread = threading.Thread(target=self._loop, name="coldlocker-progress", daemon=True)

    def start(self) -> None:
        # 先给一帧：rclone 刚启动、还没写任何统计时，屏幕上也不能空着，
        # 否则「已经开始了」和「还没开始」看起来一样。
        self._emit()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._thread.join(timeout=1.0)
        except RuntimeError:
            pass

    def _loop(self) -> None:
        # 日志是 UTF-8，文件名的中文可能被切在两次读之间，所以用增量解码器
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        try:
            with self._log_path.open("rb") as handle:
                handle.seek(self._offset)
                while not self._stop.wait(self._POLL_SECONDS):
                    chunk = handle.read()
                    if chunk:
                        pending += decoder.decode(chunk)
                        while True:
                            index = pending.find("\n")
                            if index < 0:
                                break
                            line, pending = pending[:index], pending[index + 1 :]
                            self._consume(line)
                    self._emit()
        except OSError:
            # 日志读不了（被占用 / 被删）就安静退出：进度没了，同步照旧
            return

    def _consume(self, line: str) -> None:
        match = _LOG_LINE_RE.match(line)
        if match is None:
            # rclone 的统计块只有第一行带时间戳，块里其余行（Transferred / Checks /
            # Elapsed time …）是原样多行输出，没有前缀，但同样是统计行。
            text = line.strip()
            if text.startswith(_STAT_KEYS):
                _apply_stats_line(text, self._state)
            return
        level = match.group("level")
        rest = match.group("rest")
        if level in ("ERROR", "CRITICAL"):
            self._stats.errors += 1
            return
        if level == "NOTICE" and self._dry_run:
            _classify(rest, self._stats, True)
        elif level == "INFO":
            if _apply_stats_line(rest, self._state):
                return
            _classify(rest, self._stats, self._dry_run)

    def _emit(self) -> None:
        state = self._state
        state.elapsed = time.monotonic() - self._started
        if self._dry_run:
            state.copied = self._stats.planned_copy
            state.deleted = self._stats.to_delete
        else:
            state.copied = self._stats.copied
            state.deleted = self._stats.deleted
        state.errors = self._stats.errors
        try:
            self._callback(state)
        except Exception:
            # 界面层的任何毛病都不能影响同步本身
            pass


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
    progress: Callable[[ProgressState], None] | None = None,
) -> RunResult:
    """执行一次 rclone sync，并把过程写进日志。

    quiet=True 时 rclone 的输出既不进屏幕，也不往日志里抄第二份：屏幕上只留
    本工具自己的提示，细节本来就在 --log-file 里。progress 给定时，后台线程
    跟着日志尾巴读统计块，把进度回调给界面层（预演 / 同步都靠它出那一行）。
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
        quiet=quiet,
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
        watcher: _LogWatcher | None = None
        try:
            if quiet:
                if progress is not None:
                    watcher = _LogWatcher(log_path, log_path.stat().st_size, dry_run, progress)
                    watcher.start()
                result.exit_code = subprocess.run(command, check=False, capture_output=True).returncode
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
        finally:
            if watcher is not None:
                watcher.stop()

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
