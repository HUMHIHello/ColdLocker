"""控制台交互层。

只做一件事：把「跟人打交道」的细节（编码、颜色、宽度对齐、输入容错）收在一起，
业务代码里就只出现 ui.info / ui.ask 这样的调用。

Windows 上老式 cmd 默认是 GBK 代码页，直接打印 UTF-8 中文会乱码，
所以启动时把控制台切到 65001，并打开 ANSI 颜色支持。
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
import threading
import time
import unicodedata

__all__ = [
    "UserAbort",
    "setup_console",
    "clear",
    "blank",
    "header",
    "section",
    "info",
    "ok",
    "warn",
    "error",
    "kv",
    "Progress",
    "ask",
    "ask_yes_no",
    "ask_count",
    "ask_indices",
    "confirm_word",
    "pause",
    "parse_indices",
    "dwidth",
    "pad",
    "truncate",
    "style",
    "bold",
    "dim",
    "red",
    "green",
    "yellow",
    "cyan",
]

_COLOR = False
# 控制台是否支持 ANSI 转义序列（决定进度行能不能原地刷新）。
# 老式 cmd 没开 VT 时写 \033[K 会变成乱码 "←[K"，那种情况退回「定时打一行」。
_VT = False


class UserAbort(Exception):
    """用户中断了输入（Ctrl+C / Ctrl+Z / 输入流被关闭）。"""


# --------------------------------------------------------------------------
# 初始化
# --------------------------------------------------------------------------
def setup_console() -> None:
    """让中文与 ANSI 颜色在 Windows 控制台上正常工作。

    只有在真正的终端里才尝试改代码页，重定向到文件时改成 UTF-8 也不会有副作用，
    但避免去碰管道句柄。
    """
    global _COLOR, _VT

    isatty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    _VT = False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)
        except Exception:
            pass
        if isatty:
            try:
                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
                    if kernel32.SetConsoleMode(handle, mode.value | 0x0004):
                        _COLOR = True
                        _VT = True
            except Exception:
                _COLOR = False
    else:
        _COLOR = isatty
        _VT = isatty

    # 用户显式要求无色，或输出被重定向时，都不上色
    if os.environ.get("NO_COLOR") or not isatty:
        _COLOR = False

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    # 输入被重定向（管道/文件）时，按 UTF-8 读，避免和输出代码页打架
    if not isatty:
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def sanitize_text(text: str) -> str:
    """去掉无法编码成 UTF-8 的孤立代理字符。

    管道输入、异常文件名里偶尔会出现 \\udcXX 这类字符，
    它们没法写进配置文件，也没法打印，直接替换掉比崩溃好。
    """
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8", "replace").decode("utf-8")




# --------------------------------------------------------------------------
# 颜色
# --------------------------------------------------------------------------
def style(text: str, code: str) -> str:
    if not _COLOR or not code:
        return text
    return f"\033[{code}m{text}\033[0m"


def bold(text: str) -> str:
    return style(text, "1")


def dim(text: str) -> str:
    return style(text, "2")


def red(text: str) -> str:
    return style(text, "31")


def green(text: str) -> str:
    return style(text, "32")


def yellow(text: str) -> str:
    return style(text, "33")


def cyan(text: str) -> str:
    return style(text, "36")


# --------------------------------------------------------------------------
# 文本宽度（中文/全角字符占 2 列）
# --------------------------------------------------------------------------
def dwidth(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def pad(text: str, width: int) -> str:
    """按显示宽度右填充空格。"""
    return text + " " * max(0, width - dwidth(text))


def truncate(text: str, width: int) -> str:
    """按显示宽度截断，超出部分用 ... 代替。"""
    if dwidth(text) <= width:
        return text
    out = ""
    used = 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + w > width - 3:
            break
        out += ch
        used += w
    return out + "..."


def _term_width(default: int = 78) -> int:
    try:
        columns = shutil.get_terminal_size((80, 24)).columns
    except Exception:
        columns = 80
    return max(40, min(columns - 1, default))


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------
def clear() -> None:
    if not getattr(sys.stdout, "isatty", lambda: False)():
        return
    if os.name == "nt":
        os.system("cls")
    else:
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()


def blank() -> None:
    print()


def header(title: str, subtitle: str = "") -> None:
    width = _term_width()
    print(bold("=" * width))
    print(bold("  " + truncate(title, width - 4)))
    if subtitle:
        print(dim("  " + truncate(subtitle, width - 4)))
    print(bold("=" * width))


def section(title: str) -> None:
    print()
    print(bold("-- " + title + " " + "-" * max(0, _term_width() - dwidth(title) - 4)))


def info(message: str) -> None:
    print(f"{cyan('[i]')} {message}")


def ok(message: str) -> None:
    print(f"{green('[+]')} {message}")


def warn(message: str) -> None:
    print(f"{yellow('[!]')} {message}")


def error(message: str) -> None:
    print(f"{red('[x]')} {message}", file=sys.stderr)


def kv(key: str, value: str, key_width: int = 12) -> None:
    print(f"  {pad(key, key_width)}: {value}")


# --------------------------------------------------------------------------
# 进度
# --------------------------------------------------------------------------
# 只用 ASCII 转圈：Windows 控制台的老字体（新宋体、部分 Consolas 版本）不认
# 盲文点字，那种好看的 ⠋⠙⠹ 会变成方块，反而像出错。
_SPINNER = "|/-\\"


def _elapsed_text(seconds: float) -> str:
    """计时器写法：00:12 / 12:34 / 1:02:03（只取整秒，不四舍五入）。"""
    total = int(max(0.0, seconds))
    minutes, sec = divmod(total, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes:02d}:{sec:02d}"


class Progress:
    """一行原地刷新的「还在跑」提示：转圈 + 已用时间 + 当前进度。

    为什么需要它：屏幕上的约定是只说本工具自己的话（rclone 的输出全部进日志），
    所以一次比对 / 同步只要跑得久一点，屏幕上就一个字都不动，很容易被当成卡死。
    这一行专门回答两件事：任务还活着，以及已经做到哪儿了。

    终端里用 \\r 原地改写，只占一行、不滚屏；输出被重定向（不是终端），
    或者控制台不支持 ANSI 转义时，改成每隔 plain_interval 秒打一行，
    免得往管道或文件里塞满回车、也免得老控制台显示出 "←[K" 这种乱码。
    """

    def __init__(
        self,
        label: str,
        *,
        redraw_interval: float = 0.12,
        plain_interval: float = 15.0,
    ) -> None:
        self.label = label
        self._inline = bool(getattr(sys.stdout, "isatty", lambda: False)()) and _VT
        self._redraw_interval = redraw_interval
        self._plain_interval = plain_interval
        self._started = time.monotonic()
        self._last_draw = 0.0
        self._last_plain = 0.0
        self._detail = ""
        self._drawn = False
        self._closed = False
        self._lock = threading.Lock()

    def update(self, detail: str = "") -> None:
        """换一句进度说明（调用可以很频繁，内部会限流，不必自己计时间）。"""
        with self._lock:
            if self._closed:
                return
            if detail:
                self._detail = detail
            now = time.monotonic()
            if self._inline:
                if now - self._last_draw < self._redraw_interval:
                    return
                self._last_draw = now
            else:
                if now - self._last_plain < self._plain_interval:
                    return
                self._last_plain = now
            self._draw(now)

    def _draw(self, now: float) -> None:
        text = f"{self.label} · 用时 {_elapsed_text(now - self._started)}"
        if self._detail:
            text += f" · {self._detail}"
        try:
            if self._inline:
                frame = _SPINNER[int(now * 8) % len(_SPINNER)]
                prefix = f"  {frame} "
                columns = shutil.get_terminal_size((80, 24)).columns
                body = truncate(text, max(20, columns - dwidth(prefix) - 1))
                sys.stdout.write("\r\033[K" + cyan(prefix) + body)
                self._drawn = True
            else:
                print(f"  {text}")
            sys.stdout.flush()
        except (OSError, ValueError):
            # 控制台被关掉了（用户直接关窗口）时，别因为刷进度再崩一次
            self._closed = True

    def close(self) -> None:
        """收尾：把这一行擦掉，让后面的结果从行首开始打印。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._inline and self._drawn:
                try:
                    sys.stdout.write("\r\033[K")
                    sys.stdout.flush()
                except (OSError, ValueError):
                    pass

    def __enter__(self) -> "Progress":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# --------------------------------------------------------------------------
# 输入
# --------------------------------------------------------------------------
def ask(prompt: str, default: str | None = None) -> str:
    """读取一行输入。空输入时返回 default（若给了默认值）。"""
    suffix = f" {dim('[' + default + ']')}" if default is not None else ""
    try:
        raw = input(f"{prompt}{suffix}: ")
    except (EOFError, KeyboardInterrupt) as exc:
        print()
        raise UserAbort() from exc
    raw = sanitize_text(raw).strip().strip('"').strip("'").strip()
    if not raw and default is not None:
        return default
    return raw


def ask_yes_no(prompt: str, default: bool = False) -> bool:
    """是/否提问。

    提示统一写成 [Y/N]（不搞 [Y/n] 这种大小写混排），
    回车等于哪个另外注明；输入 y/Y/yes/是 都能认。
    """
    hint = f"[Y/N]{dim('（回车=' + ('Y' if default else 'N') + '）')}"
    while True:
        answer = ask(f"{prompt} {hint}").lower()
        if not answer:
            return default
        if answer in ("y", "yes", "是", "好", "确认", "确定"):
            return True
        if answer in ("n", "no", "否", "不", "取消", "q"):
            return False
        warn("请输入 Y 或 N。")


def ask_count(prompt: str, default: int, minimum: int = 1) -> int:
    while True:
        raw = ask(prompt, str(default))
        if raw.isdigit() and int(raw) >= minimum:
            return int(raw)
        warn(f"请输入不小于 {minimum} 的整数。")


_INDEX_SPLIT = re.compile(r"[,，、;；\s]+")


def parse_indices(text: str, count: int) -> list[int] | None:
    """解析 "1,3,5-7" 这类选择；无法解析时返回 None。"""
    text = text.strip()
    if not text:
        return []
    if text.lower() in ("all", "*", "a", "全部", "所有"):
        return list(range(1, count + 1))
    picked: list[int] = []
    for part in _INDEX_SPLIT.split(text):
        if not part:
            continue
        match = re.fullmatch(r"(\d+)\s*[-~到]\s*(\d+)", part)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start > end:
                start, end = end, start
            picked.extend(range(start, end + 1))
        elif part.isdigit():
            picked.append(int(part))
        else:
            return None
    return sorted({i for i in picked if 1 <= i <= count})


def ask_indices(prompt: str, count: int) -> list[int] | None:
    """让用户输入序号选择，支持 1,3,5-7 / all / 空回车取消。"""
    raw = ask(f"{prompt}（如 1,3,5-7，或 all；回车取消）")
    result = parse_indices(raw, count)
    if result is None:
        warn("无法识别的输入，请使用数字、逗号或区间。")
        return None
    return result


def confirm_word(prompt: str, word: str) -> bool:
    """要求用户逐字输入指定单词（用于高危操作的第二道确认）。"""
    answer = ask(prompt)
    return answer.strip().upper() == word.upper()


def pause(message: str = "按回车键继续...") -> None:
    try:
        input(f"{dim(message)} ")
    except (EOFError, KeyboardInterrupt):
        print()


