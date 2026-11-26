"""rclone 自更新。

优先用官方 `rclone selfupdate`：它会下载、校验 SHA256 和签名、备份旧文件，最省心。
只有当前 rclone 太老、没有这个子命令时，才退回到「自己从 downloads.rclone.org
下载 zip 并替换 exe」的兜底路径（同样会校验 SHA256）。

注意：本工具不碰 rclone config、不管理远程，只更新 exe 本身。
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import APP_VERSION, fsutil, locate, ui

DOWNLOAD_BASE = "https://downloads.rclone.org"
VERSION_URL = f"{DOWNLOAD_BASE}/version.txt"
USER_AGENT = f"ColdLocker/{APP_VERSION} (+https://github.com/HUMHIHello/coldlocker)"

_YOURS_RE = re.compile(r"^\s*yours\s*:\s*(\S+)", re.IGNORECASE)
_LATEST_RE = re.compile(r"^\s*latest\s*:\s*(\S+)(?:\s+\(released ([^)]*)\))?", re.IGNORECASE)
_BETA_RE = re.compile(r"^\s*beta\s*:\s*(\S+)", re.IGNORECASE)
_UPGRADE_RE = re.compile(r"^\s*upgrade\s*:\s*(\S+)", re.IGNORECASE)


class UpdateError(Exception):
    """更新过程中可以给用户看的错误。"""


@dataclass
class UpdateCheck:
    current: str = ""
    latest: str = ""
    beta: str = ""
    released: str = ""
    upgrade_url: str = ""
    error: str = ""
    raw: str = ""

    @property
    def newer(self) -> bool:
        if not self.latest or not self.current:
            return False
        return locate.parse_version(self.latest) > locate.parse_version(self.current)


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _run_capture(command: list[str], timeout: int = 60) -> tuple[int, str]:
    try:
        completed = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise UpdateError(f"找不到可执行文件：{command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("命令超时，可能是网络不通。") from exc
    except OSError as exc:
        raise UpdateError(f"无法执行 {command[0]}：{exc}") from exc
    return completed.returncode, _decode((completed.stdout or b"") + (completed.stderr or b""))


def _parse_check_output(text: str, fallback_current: str = "") -> UpdateCheck:
    check = UpdateCheck(raw=text)
    for line in text.splitlines():
        match = _YOURS_RE.match(line)
        if match:
            check.current = match.group(1)
            continue
        match = _LATEST_RE.match(line)
        if match:
            check.latest = match.group(1)
            check.released = (match.group(2) or "").strip()
            continue
        match = _BETA_RE.match(line)
        if match:
            check.beta = match.group(1)
            continue
        match = _UPGRADE_RE.match(line)
        if match and not check.upgrade_url:
            check.upgrade_url = match.group(1)
    if not check.current:
        check.current = fallback_current
    return check


def check(rclone_exe: Path) -> UpdateCheck:
    """查询是否有新版本。网络问题时返回带 error 的结果，不抛异常。"""
    current = locate.rclone_version(str(rclone_exe)) or ""
    text = ""
    try:
        code, text = _run_capture([str(rclone_exe), "selfupdate", "--check"], timeout=90)
        if code != 0 or "latest" not in text.lower():
            # 老版本 rclone 没有 selfupdate，退回 version --check
            code, text = _run_capture([str(rclone_exe), "version", "--check"], timeout=90)
            if code != 0:
                return UpdateCheck(current=current, error=_friendly_error(text))
    except UpdateError as exc:
        return UpdateCheck(current=current, error=str(exc))
    parsed = _parse_check_output(text, fallback_current=current)
    if not parsed.latest:
        parsed.error = _friendly_error(text) or "无法解析版本检查结果。"
    return parsed


def _friendly_error(text: str) -> str:
    lowered = text.lower()
    if "no such host" in lowered or "connection" in lowered or "timeout" in lowered or "dial tcp" in lowered:
        return "网络不可用，无法检查更新。"
    if "403" in text or "rate limit" in lowered:
        return "请求被拒绝（可能触发了限流），请稍后再试。"
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "未知错误。"


def _write_update_log(log_dir: Path | None, title: str, body: str) -> Path | None:
    if log_dir is None:
        return None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = log_dir / f"{stamp}_update.log"
        path.write_text(
            f"# rclone 更新日志\n# 时间: {datetime.now():%Y-%m-%d %H:%M:%S}\n# {title}\n\n{body}\n",
            encoding="utf-8",
            newline="\n",
        )
        return path
    except OSError:
        return None


def selfupdate(rclone_exe: Path, *, log_dir: Path | None = None) -> tuple[bool, str]:
    """执行 rclone selfupdate，返回 (是否成功, 输出文本)。"""
    before = locate.rclone_version(str(rclone_exe)) or "未知"
    code, text = _run_capture([str(rclone_exe), "selfupdate"], timeout=900)
    locate.clear_version_cache()
    after = locate.rclone_version(str(rclone_exe)) or "未知"
    _write_update_log(log_dir, f"selfupdate: {before} -> {after}", text)

    if code == 0:
        message = f"rclone 已更新：{before} → {after}"
        if before == after:
            message = f"当前已是最新版本（{after}），未做改动。"
        return True, f"{message}\n\n{text}".strip()

    lowered = text.lower()
    if "unknown command" in lowered or "not found" in lowered or "unrecognized" in lowered:
        raise UpdateError("当前 rclone 不支持 selfupdate，改用手动下载方式。")
    raise UpdateError(f"selfupdate 失败（退出码 {code}）：\n{_friendly_error(text)}")


# --------------------------------------------------------------------------
# 兜底：手动下载 zip 并替换 exe
# --------------------------------------------------------------------------
def _platform_tag() -> str:
    machine = (platform.machine() or "").lower()
    if machine in ("arm64", "aarch64"):
        return "windows-arm64"
    if machine in ("x86", "i386", "i686"):
        return "windows-386"
    return "windows-amd64"


def _fetch(url: str, timeout: int = 60) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 官方 https 源
            return response.read()
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"下载失败：HTTP {exc.code}（{url}）") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"网络不可用：{exc.reason}") from exc
    except TimeoutError as exc:
        raise UpdateError("下载超时，请检查网络。") from exc


def _download_with_progress(url: str, dest: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        response = urllib.request.urlopen(request, timeout=60)  # noqa: S310
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"下载失败：HTTP {exc.code}（{url}）") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"网络不可用：{exc.reason}") from exc

    total = int(response.headers.get("Content-Length") or 0)
    written = 0
    started = time.monotonic()
    tty = getattr(sys.stdout, "isatty", lambda: False)()
    with response, dest.open("wb") as handle:
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            handle.write(chunk)
            written += len(chunk)
            if tty:
                if total:
                    percent = written * 100 / total
                    sys.stdout.write(
                        f"\r  下载中 {percent:5.1f}%  "
                        f"{fsutil.human_size(written)} / {fsutil.human_size(total)}"
                    )
                else:
                    sys.stdout.write(f"\r  已下载 {fsutil.human_size(written)}")
                sys.stdout.flush()
    if tty:
        sys.stdout.write("\n")
        sys.stdout.flush()
    if total and written != total:
        raise UpdateError(f"下载不完整：{fsutil.human_size(written)} / {fsutil.human_size(total)}")
    if time.monotonic() - started > 1 and not tty:
        ui.info(f"已下载 {fsutil.human_size(written)}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _install_exe_from_zip(zip_path: Path, target_exe: Path) -> Path:
    """从 zip 里取出 rclone.exe 替换目标，旧文件留成 rclone.exe.old。"""
    target_exe.parent.mkdir(parents=True, exist_ok=True)
    new_exe = target_exe.with_name(target_exe.name + ".new")
    with zipfile.ZipFile(zip_path) as archive:
        member = None
        for name in archive.namelist():
            if name.replace("\\", "/").lower().endswith("rclone.exe"):
                member = name
                break
        if member is None:
            raise UpdateError("下载的压缩包里没有 rclone.exe。")
        with archive.open(member) as src, new_exe.open("wb") as dst:
            shutil.copyfileobj(src, dst)

    backup = target_exe.with_name(target_exe.name + ".old")
    try:
        if backup.exists():
            backup.unlink()
    except OSError:
        pass

    moved_old = False
    try:
        if target_exe.exists():
            target_exe.replace(backup)
            moved_old = True
        os.replace(new_exe, target_exe)
    except OSError as exc:
        # 尽量回滚，别把用户唯一一份 rclone 弄丢
        if moved_old and backup.exists() and not target_exe.exists():
            try:
                backup.replace(target_exe)
            except OSError:
                pass
        try:
            if new_exe.exists():
                new_exe.unlink()
        except OSError:
            pass
        raise UpdateError(f"替换 rclone.exe 失败（可能正被占用或没有写权限）：{exc}") from exc
    return backup


def _latest_version() -> str:
    """downloads.rclone.org/version.txt 的内容形如 "rclone v1.76.0"，取出 v1.76.0。"""
    text = _fetch(VERSION_URL, timeout=30).decode("utf-8", errors="replace").strip()
    match = re.search(r"v?(\d+\.\d+(?:\.\d+)?(?:-[\w.\-]+)?)", text)
    if not match:
        raise UpdateError(f"无法识别最新版本号：{text!r}")
    return "v" + match.group(1)


def _download_to(url: str, dest_dir: Path, filename: str) -> Path:
    """下载到目标目录下的临时文件名，返回路径；调用方负责删除。

    不用系统临时目录：一是压缩包和 exe 在同一个卷上，替换时不会跨卷失败；
    二是某些环境里 TEMP 被权限或杀软限制，反而写不进去。
    """
    zip_path = dest_dir / f".{filename}.download"
    _download_with_progress(url, zip_path)
    return zip_path


def manual_update(rclone_exe: Path, *, log_dir: Path | None = None) -> tuple[bool, str]:
    """从 downloads.rclone.org 手动下载并替换。"""
    if not fsutil.is_dir_writable(rclone_exe.parent):
        raise UpdateError(f"没有写入权限：{rclone_exe.parent}（把工具放到可写目录，或用管理员身份运行）")

    version = _latest_version()
    tag = _platform_tag()
    zip_name = f"rclone-{version}-{tag}.zip"
    zip_url = f"{DOWNLOAD_BASE}/{version}/{zip_name}"
    sha_url = f"{DOWNLOAD_BASE}/{version}/SHA256SUMS"

    ui.info(f"从 {zip_url} 下载…")
    zip_path = _download_to(zip_url, rclone_exe.parent, zip_name)
    try:
        expected = ""
        try:
            sums = _fetch(sha_url, timeout=30).decode("utf-8", errors="replace")
            for line in sums.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[-1].lstrip("*").endswith(zip_name):
                    expected = parts[0].lower()
                    break
        except UpdateError:
            ui.warn("没能取到 SHA256SUMS，跳过完整性校验。")

        actual = _sha256(zip_path)
        if expected and actual != expected:
            raise UpdateError(f"SHA256 校验失败：期望 {expected}，实际 {actual}。已放弃安装。")
        if expected:
            ui.ok("SHA256 校验通过。")

        _install_exe_from_zip(zip_path, rclone_exe)
    finally:
        try:
            if zip_path.exists():
                zip_path.unlink()
        except OSError:
            pass

    locate.clear_version_cache()
    after = locate.rclone_version(str(rclone_exe)) or "未知"
    body = f"下载 {zip_url}\n替换为 {after}"
    log_path = _write_update_log(log_dir, "manual update", body)
    message = f"rclone 已更新到 {after}，旧版本保留为 {rclone_exe.name}.old"
    if log_path:
        message += f"\n日志：{log_path}"
    return True, message


def update(rclone_exe: Path, *, log_dir: Path | None = None) -> tuple[bool, str]:
    """更新 rclone：先试官方 selfupdate，不支持再手动下载。"""
    try:
        return selfupdate(rclone_exe, log_dir=log_dir)
    except UpdateError as exc:
        text = str(exc)
        if "selfupdate" in text and ("不支持" in text or "unknown" in text.lower()):
            ui.warn("当前 rclone 不支持 selfupdate，改用手动下载。")
            return manual_update(rclone_exe, log_dir=log_dir)
        raise


def install_fresh(install_dir: Path, *, log_dir: Path | None = None) -> Path:
    """干净环境下一键装好 rclone：下载到 <install_dir>/rclone/rclone.exe。"""
    target_dir = install_dir / "rclone"
    if not fsutil.ensure_dir(target_dir) or not fsutil.is_dir_writable(target_dir):
        raise UpdateError(f"无法创建或写入目录：{target_dir}")
    target_exe = target_dir / "rclone.exe"
    version = _latest_version()
    tag = _platform_tag()
    zip_name = f"rclone-{version}-{tag}.zip"
    zip_url = f"{DOWNLOAD_BASE}/{version}/{zip_name}"
    ui.info(f"下载 {zip_url} …")
    zip_path = _download_to(zip_url, target_dir, zip_name)
    try:
        _install_exe_from_zip(zip_path, target_exe)
    finally:
        try:
            if zip_path.exists():
                zip_path.unlink()
        except OSError:
            pass
    locate.clear_version_cache()
    installed = locate.rclone_version(str(target_exe))
    if not installed:
        raise UpdateError("下载完成但无法运行，可能被杀毒软件拦截了。")
    _write_update_log(log_dir, f"install {installed}", f"{zip_url} -> {target_exe}")
    return target_exe
