"""菜单、业务流程与命令行入口。

流程上的核心原则（也是相对原 bat 最大的改动）：
1. 任何「会动目标文件」的操作都先跑一次 --dry-run，把要复制/删除多少个文件摆出来，
   确认之后才真正执行；
2. 镜像端多余文件会被删除这件事，在执行前用红字重复提示；
3. 单个子目录 / 单个编组失败不影响整批，最后给一份汇总；
4. 所有路径来自「命令行 → 配置 → 自动检测 → 交互输入」，不写死任何盘符；
5. 测试和正式只有 rclone 的 --dry-run 开关不同，没有第二套流程。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    APP_NAME,
    APP_TAGLINE,
    APP_VERSION,
    config as cfgmod,
    fsutil,
    locate,
    preflight,
    runner,
    ui,
    updater,
)

_MAIN_MENU: list[tuple[str, str]] = [
    ("1", "分析当前编组（只看，不改任何文件）"),
    ("2", "同步当前编组到镜像盘（先分析，确认后执行）"),
    ("3", "分析全部编组"),
    ("4", "同步全部编组（先分析，确认后执行）"),
    ("5", "编组管理（切换 / 新建 / 编辑 / 删除）"),
    ("6", "子目录列表（当前编组）"),
    ("7", "配置与环境"),
    ("8", "更新 rclone"),
    ("9", "查看日志"),
    ("0", "退出"),
]

_COMMANDS = ["menu", "analyze", "sync", "update", "check-update", "info", "groups"]


class AppError(Exception):
    """可以直接显示给用户的错误。"""


@dataclass
class _Plan:
    """一个准备执行的编组：解析好的正本/镜像 + 预演结果。"""

    group: cfgmod.Group
    source: Path
    target: Path
    previews: list[runner.RunResult] = field(default_factory=list)


class App:
    def __init__(self, args: argparse.Namespace, script_dir: Path) -> None:
        self.args = args
        self.script_dir = script_dir
        self.interactive = args.command == "menu" or args.prompt
        # verbose 才显示 rclone 路径、命令、统计这些给调试看的信息
        self.verbose = bool(getattr(args, "verbose", False) or getattr(args, "debug", False))

        config_arg = (args.config or "").strip()
        if config_arg:
            self.config_path = Path(fsutil.normalize_path(config_arg))
        else:
            self.config_path = cfgmod.default_config_path(script_dir)

        self.config = cfgmod.Config()
        self.rclone_exe: Path | None = None
        self.rclone_conf: Path | None = None
        self.source: Path | None = None
        self.target: Path | None = None

        self.dirty = False
        self.failures: list[str] = []
        self.failed = False
        self._log_dir: Path | None = None

    # ------------------------------------------------------------------
    # 当前编组
    # ------------------------------------------------------------------
    @property
    def group(self) -> cfgmod.Group:
        return self.config.active_group()

    def _extra_args_for(self, group: cfgmod.Group | None = None) -> list[str]:
        """编组自己写了 extra_args 就用它，否则用全局的。"""
        group = group if group is not None else self.group
        if group.extra_args is not None:
            return list(group.extra_args)
        return list(self.config.extra_args)

    def _load_group_paths(self, group: cfgmod.Group | None = None) -> None:
        """按编组的候选路径解析出当前正本 / 镜像。"""
        group = group if group is not None else self.group
        source_candidates: list[str] = []
        if self.args.source:
            source_candidates.append(self.args.source)
        source_candidates.extend(group.path_candidates("source"))
        self.source = self._pick_path(source_candidates)

        target_candidates: list[str] = []
        if self.args.target:
            target_candidates.append(self.args.target)
        target_candidates.extend(group.path_candidates("target"))
        self.target = self._pick_path(target_candidates)

    # ==================================================================
    # 启动
    # ==================================================================
    def bootstrap(self) -> None:
        self._load_config()
        self._resolve_rclone()
        self._resolve_rclone_conf()
        group_arg = (getattr(self.args, "group", "") or "").strip()
        if group_arg:
            try:
                self.config.use_group(group_arg)
            except cfgmod.ConfigError as exc:
                names = "、".join(self.config.group_names())
                raise AppError(f"{exc}（现有编组：{names}）") from exc
        self._resolve_paths_from_config()

        if self.args.rclone_arg:
            self.config.extra_args = list(self.config.extra_args) + list(self.args.rclone_arg)
            ui.info("已追加额外 rclone 参数：" + " ".join(self.args.rclone_arg))
        if self.args.no_space_check:
            self.config.check_space = False

    def _load_config(self) -> None:
        try:
            if not self.config_path.exists():
                default_path = self.script_dir / cfgmod.CONFIG_FILENAME
                if self.config_path == default_path:
                    migrated = cfgmod.migrate_legacy(self.script_dir)
                    if migrated is not None:
                        self.config = migrated
                        ui.ok(f"已从旧版 txt 配置迁移生成 {self.config_path.name}（旧文件改名保留为 *.legacy）")
                        return
            self.config, notes, needs_save = cfgmod.load(self.config_path)
        except cfgmod.ConfigError as exc:
            raise AppError(str(exc)) from exc
        for note in notes:
            ui.warn(note)
        if needs_save and self.config_path.exists():
            self._upgrade_config_file()
        if self.verbose and self.config_path.exists():
            ui.info(f"配置已加载：{self.config_path}")

    def _upgrade_config_file(self) -> None:
        """把 v1 的扁平配置回写成 v2 的编组格式，旧文件先备份一份。"""
        backup = self.config_path.with_name(self.config_path.name + ".v1.bak")
        try:
            if not backup.exists():
                shutil.copy2(self.config_path, backup)
        except OSError:
            backup = None
        try:
            cfgmod.save(self.config_path, self.config)
        except cfgmod.ConfigError as exc:
            ui.warn(f"配置升级回写失败（不影响本次使用）：{exc}")
            return
        tail = f"，旧文件已备份为 {backup.name}" if backup is not None else ""
        ui.ok(f"配置文件已升级为编组格式（v2）{tail}")

    def _resolve_rclone(self) -> None:
        configured = (self.args.rclone or self.config.rclone_path or "").strip()
        path, origin = locate.find_rclone(self.script_dir, configured)
        if path is not None:
            self.rclone_exe = path
            version = locate.rclone_version(str(path)) or "未知"
            if self.verbose:
                ui.info(f"rclone v{version}（来源：{origin}）→ {path}")
            if configured and origin != "配置/参数指定":
                ui.warn(f"配置里的 rclone 路径无效（{configured}），已自动重新检测。")
            return

        ui.error("没有找到可用的 rclone.exe。")
        if self.args.command == "info":
            # 诊断命令不该因为缺 rclone 就直接退出，下面会显示「未找到」
            ui.info("同步之前需要先准备好 rclone（放到脚本目录、或用 --rclone 指定）。")
            return
        if self.args.command == "update":
            ui.info("将下载安装最新版 rclone。")
            return
        if not self.interactive:
            raise AppError(
                "未找到 rclone。请把 rclone.exe 放到脚本目录（或本目录的 rclone\\ 下），"
                "或用 --rclone 指定路径；也可以运行 `main.py update` 自动下载。"
            )
        if ui.ask_yes_no("是否现在下载最新版 rclone 到脚本目录？", True):
            self._install_rclone()
        else:
            raise AppError("没有 rclone 就无法同步。请先手动下载：https://rclone.org/downloads/")

    def _install_rclone(self) -> None:
        try:
            installed = updater.install_fresh(self.script_dir, log_dir=self.log_dir)
        except updater.UpdateError as exc:
            raise AppError(f"下载 rclone 失败：{exc}") from exc
        self.rclone_exe = installed
        version = locate.rclone_version(str(installed)) or "未知"
        ui.ok(f"rclone v{version} 已安装到 {installed}")

    def _tidy_rclone_dir(self, *, ask: bool) -> None:
        """把 rclone-v1.76.0-windows-amd64 这类带版本号的文件夹整理成固定的 rclone\\。

        这样更新 rclone 之后文件夹名不用跟着改，也不会出现「文件夹写着 1.73、里面是 1.76」。
        只整理脚本目录下的，别的地方（PATH、Program Files）不动。
        """
        exe = self.rclone_exe
        if exe is None:
            return
        folder = exe.parent
        if not locate.is_versioned_dir(folder):
            return
        try:
            inside_script_dir = folder.parent.resolve() == self.script_dir.resolve()
        except OSError:
            return
        if not inside_script_dir:
            return
        target = self.script_dir / locate.RCLONE_DIR_NAME
        if target.exists():
            if self.verbose:
                ui.warn(f"{target.name}\\ 已存在，{folder.name} 没动（可以手动合并）。")
            return
        if ask:
            ui.blank()
            ui.info(f"rclone 现在放在带版本号的文件夹里：{folder.name}")
            ui.info(f"整理成固定的 {target.name}\\ 之后，更新 rclone 就不用再管文件夹名。")
            if not ui.ask_yes_no("现在整理吗？", True):
                return
        try:
            folder.rename(target)
        except OSError as exc:
            ui.warn(f"文件夹改名失败（{exc}），继续用原来的：{folder}")
            return
        locate.clear_version_cache()
        self.rclone_exe = target / exe.name
        ui.ok(f"已把 {folder.name} 整理成 {target.name}\\")
        old = target / "rclone.old.exe"
        try:
            if old.is_file():
                size = fsutil.human_size(old.stat().st_size)
                ui.info(f"旧版本备份：{target.name}\\{old.name}（{size}），用不上可以删掉。")
        except OSError:
            pass

    def _resolve_rclone_conf(self) -> None:
        configured = (self.args.rclone_conf or self.config.rclone_config or "").strip()
        path, origin = locate.find_rclone_config(self.script_dir, configured)
        if path is not None:
            self.rclone_conf = path
            if self.verbose:
                ui.info(f"rclone.conf（来源：{origin}）→ {path}")
        elif configured:
            ui.warn(f"配置里的 rclone.conf 不存在：{configured}")
        # 本地路径同步不需要 rclone.conf，找不到不报错

    def _resolve_paths_from_config(self) -> None:
        self._load_group_paths()

    @staticmethod
    def _pick_path(candidates: list[str]) -> Path | None:
        """优先取第一个真实存在的路径；都不存在时保留第一个候选（用于提示）。"""
        if not candidates:
            return None
        found, _ = locate.first_existing(candidates, "dir")
        if found:
            return Path(found)
        return Path(fsutil.normalize_path(candidates[0]))

    # ==================================================================
    # 日志目录
    # ==================================================================
    @property
    def log_dir(self) -> Path:
        if self._log_dir is None:
            self._log_dir = self._resolve_log_dir()
        return self._log_dir

    def _resolve_log_dir(self) -> Path:
        preferred = self.script_dir / "logs"
        if fsutil.ensure_dir(preferred) and fsutil.is_dir_writable(preferred):
            return preferred
        fallback = Path(os.environ.get("APPDATA", str(Path.home()))) / "ColdLocker" / "logs"
        fsutil.ensure_dir(fallback)
        ui.warn(f"脚本目录不可写，日志改存到 {fallback}")
        return fallback

    # ==================================================================
    # 主菜单
    # ==================================================================
    def run_menu(self) -> int:
        self._tidy_rclone_dir(ask=True)
        self._first_run_setup()
        handlers = {
            "1": self.action_analyze_current,
            "2": self.action_sync_current,
            "3": self.action_analyze_batch,
            "4": self.action_sync_batch,
            "5": self.action_manage_groups,
            "6": self.action_manage_subdirs,
            "7": self.action_config_menu,
            "8": self.action_update_rclone,
            "9": self.action_logs,
        }
        while True:
            self.render()
            choice = ui.ask("请选择").strip().lower()
            if choice in ("0", "q", "quit", "exit", "退出"):
                ui.blank()
                ui.info("工具已关闭。")
                return 0 if not self.failed else 3
            handler = handlers.get(choice)
            if handler is None:
                ui.warn("无效的选项，请输入 0-9。")
                ui.pause()
                continue
            try:
                handler()
            except AppError as exc:
                ui.error(str(exc))
                ui.pause()
            except ui.UserAbort:
                ui.blank()
                ui.info("已取消。")
                return 4

    def _first_run_setup(self) -> None:
        """第一次运行（一条路径都没有）时，主动引导设置，而不是让人自己找菜单。"""
        if self.source is not None or self.target is not None:
            return
        ui.clear()
        ui.header(f"欢迎使用 {APP_NAME} v{APP_VERSION}", APP_TAGLINE)
        print("  正本：你平时在用的文件夹，工具只读它，永远不会改动。")
        print("  镜像：移动硬盘上那份拷贝，会被同步成正本的样子；镜像里多出来的文件会被删除。")
        print("  一组「正本 + 镜像 + 子目录」就是一个编组；需要备份多处就多建几个编组。")
        ui.blank()
        if not ui.ask_yes_no("还没有设置路径，现在设置吗？", True):
            ui.info("可以稍后在菜单 [5] 编组管理 里设置。")
            return
        if not self.ensure_paths():
            ui.info("已取消，可以稍后在菜单 [5] 编组管理 里设置。")
            return
        if not self.group.name or self.group.name == cfgmod.DEFAULT_GROUP_NAME:
            new_name = ui.ask("给这个编组起个名字", self.group.name)
            if new_name:
                self._rename_group(self.group, new_name)
        ui.blank()
        ui.kv("编组", self.group.name)
        ui.kv("正本", str(self.source))
        ui.kv("镜像", str(self.target))
        ui.blank()
        if self._ask_yes_no("save_config", "保存到配置文件，下次自动加载？"):
            self._save_config()
        ui.pause()

    def render(self) -> None:
        ui.clear()
        if self.rclone_exe is not None:
            version = locate.rclone_version(str(self.rclone_exe)) or "未知"
            ui.header(f"{APP_NAME}   v{APP_VERSION}", f"{APP_TAGLINE} · rclone v{version}")
        else:
            ui.header(f"{APP_NAME}   v{APP_VERSION}", f"{APP_TAGLINE} · " + ui.red("未找到 rclone"))
        batch_mark = "" if self.group.in_batch else ui.dim("（不参与批量）")
        ui.kv("编组", f"{self.group.name}  ·  {self.group.mode_text()} {batch_mark}".rstrip())
        ui.kv("正本", self._path_display(self.source))
        ui.kv("镜像", self._path_display(self.target))
        if self.group.subdirs:
            preview = "、".join(self.group.subdirs[:5])
            if len(self.group.subdirs) > 5:
                preview += f" 等 {len(self.group.subdirs)} 个"
            ui.kv("子目录", preview)
        else:
            ui.kv("子目录", ui.dim("未设置（同步全部）"))
        ui.blank()
        for key, label in _MAIN_MENU:
            print(f"  {ui.cyan('[' + key + ']')} {label}")
        ui.blank()

    def _ask_yes_no(self, key: str, prompt: str) -> bool:
        """走「默认答案」配置的是 / 否提问（键见 config.ANSWER_DEFAULTS）。"""
        return ui.ask_yes_no(prompt, self.config.answer_default(key))

    def _path_display(self, path: Path | None) -> str:
        if path is None:
            return ui.yellow("未设置")
        if path.is_dir():
            return str(path)
        drive = locate.describe_missing_drive(str(path))
        if drive:
            return ui.yellow(f"{path}  （磁盘 {drive} 未接通）")
        return ui.yellow(f"{path}  （不存在）")

    # ==================================================================
    # 路径确认
    # ==================================================================
    def ensure_paths(self) -> bool:
        if not self._ensure_source():
            return False
        if not self._ensure_target():
            return False
        return True

    def _ensure_source(self) -> bool:
        if self.source is not None and self.source.is_dir():
            return True
        if self.source is not None:
            drive = locate.describe_missing_drive(str(self.source))
            ui.warn(f"正本文件夹不可用：{self.source}" + (f"（磁盘 {drive} 未接通）" if drive else ""))
        if not self.interactive:
            current = f"（当前是 {self.source}）" if self.source else ""
            raise AppError(f"正本路径无效{current}，请用 --source 指定，或先运行 `main.py menu` 设置。")
        while True:
            raw = ui.ask("请输入正本目录（要被备份的文件夹，工具只读不改），回车取消")
            if not raw:
                return False
            candidate = Path(fsutil.normalize_path(raw))
            if candidate.is_dir():
                self._remember_source(candidate)
                return True
            if candidate.exists():
                ui.error(f"不是文件夹：{candidate}")
            elif locate.describe_missing_drive(str(candidate)):
                ui.error(f"磁盘 {locate.describe_missing_drive(str(candidate))} 不存在：{candidate}")
            else:
                ui.error(f"路径不存在：{candidate}")

    def _ensure_target(self) -> bool:
        # 目标允许「还不存在」：盘符在就交给执行前检查去创建；
        # 只有「路径没设置」或「整块磁盘不在」才需要拦下来问人。
        if self.target is not None:
            drive = locate.describe_missing_drive(str(self.target))
            if not drive:
                # 存在与否都放行：不存在时由执行前检查统一提示并创建
                return True
            ui.warn(f"镜像所在磁盘 {drive} 不存在 —— 移动硬盘接上了吗？（{self.target}）")
            if not self.interactive:
                raise AppError(f"镜像所在磁盘 {drive} 不存在：{self.target}。请接上移动硬盘，或用 --target 指定别的路径。")
        elif not self.interactive:
            raise AppError("镜像路径未设置，请用 --target 指定，或先运行 `main.py menu` 设置。")

        while True:
            raw = ui.ask("请输入镜像目录（备份盘上的位置，会被同步成正本的样子），回车取消")
            if not raw:
                return False
            candidate = Path(fsutil.normalize_path(raw))
            drive = locate.describe_missing_drive(str(candidate))
            if drive:
                ui.error(f"磁盘 {drive} 不存在，请检查移动硬盘是否连接，或重新插拔后再试。")
                continue
            if candidate.is_dir():
                self._remember_target(candidate)
                return True
            if candidate.exists():
                ui.error(f"不是文件夹：{candidate}")
                continue
            if self._ask_yes_no("create_target", f"镜像文件夹不存在，创建 {candidate} ？"):
                if fsutil.ensure_dir(candidate):
                    self._remember_target(candidate)
                    return True
                ui.error(f"无法创建：{candidate}")

    @staticmethod
    def _merge_candidates(existing: list[str], path: Path) -> list[str]:
        """记住新路径，但不丢掉用户手工写的候选路径（换盘符时还能自动回退）。"""
        current = str(path)
        current_key = os.path.normcase(fsutil.normalize_path(current))
        kept = [item for item in existing if os.path.normcase(fsutil.normalize_path(item)) != current_key]
        return [current] + kept

    def _remember_source(self, path: Path) -> None:
        self.source = path
        merged = self._merge_candidates(self.group.source, path)
        if merged != self.group.source:
            self.group.source = merged
            self.dirty = True

    def _remember_target(self, path: Path) -> None:
        self.target = path
        merged = self._merge_candidates(self.group.target, path)
        if merged != self.group.target:
            self.group.target = merged
            self.dirty = True

    def _rename_group(self, group: cfgmod.Group, new_name: str) -> bool:
        name = new_name.strip()
        if not name:
            return False
        if name == group.name:
            return True
        if self.config.get_group(name) is not None:
            ui.error(f"已经有叫「{name}」的编组了。")
            return False
        was_active = self.config.active == group.name
        group.name = name
        if was_active:
            self.config.active = name
        self.dirty = True
        return True

    # ==================================================================
    # 检查与执行
    # ==================================================================
    def _preflight(
        self,
        source: Path | None = None,
        target: Path | None = None,
        *,
        allow_prompt: bool | None = None,
    ) -> preflight.Preflight | None:
        source = source if source is not None else self.source
        target = target if target is not None else self.target
        if source is None or target is None:
            return None
        if allow_prompt is None:
            allow_prompt = self.interactive and not self.args.yes
        report = preflight.check(source, target, check_space=self.config.check_space)
        ui.section("执行前检查")
        for label, value in preflight.describe(report):
            ui.kv(label, value)
        if report.problems:
            for problem in report.problems:
                ui.error(problem)
            ui.info("以上问题需要先解决。")
            return None
        for warning in report.warnings:
            ui.warn(warning)

        if not report.target_exists:
            if allow_prompt:
                if not self._ask_yes_no("create_target", f"镜像文件夹还不存在，创建 {target} ？"):
                    return None
            if not fsutil.ensure_dir(target):
                ui.error(f"无法创建镜像文件夹：{target}")
                return None
            ui.ok(f"已创建镜像文件夹：{target}")
            report.target_exists = True
            report.warnings = [w for w in report.warnings if "镜像文件夹不存在" not in w]

        # 警告只打印、不追问：要不要执行统一放到后面的「执行前确认」里去定，
        # 免得同一个风险问两遍（先问"仍要继续吗"，再问 DELETE），
        # 也免得那句"仍要继续吗"被当成"Y 就开同步"。
        if report.warnings:
            print(ui.dim("  以上只是提示；会不会真的动文件，取决于后面的执行前确认。"))
        return report

    def _run(
        self,
        source: Path,
        target: Path,
        *,
        dry_run: bool,
        label: str,
        position: str = "",
        group: cfgmod.Group | None = None,
    ) -> runner.RunResult:
        group = group if group is not None else self.group
        assert self.rclone_exe is not None
        ui.section(f"{'预演' if dry_run else '同步'}：{position or '全部'}")
        if dry_run:
            print(ui.dim("  正在比对差异，只读扫描，不会改动任何文件…"))
        # 屏幕上不出现 rclone 的任何输出（--verbose 除外），所以「还在跑、做到哪了」
        # 全靠这一行进度：转圈 + 用时 + 从日志统计块里算出来的数字。
        progress: ui.Progress | None = None
        on_progress = None
        if not self.verbose:
            progress = ui.Progress("分析中" if dry_run else "同步中")
            on_progress = lambda state: progress.update(runner.progress_text(state))
        try:
            result = runner.run(
                rclone_exe=self.rclone_exe,
                source=source,
                target=target,
                dry_run=dry_run,
                config=self.config,
                rclone_conf=self.rclone_conf,
                log_dir=self.log_dir,
                label=label,
                position=position,
                quiet=not self.verbose,
                extra_args=self._extra_args_for(group),
                progress=on_progress,
            )
        finally:
            if progress is not None:
                progress.close()
        self._report(result)
        if result.interrupted:
            raise ui.UserAbort()
        return result

    def _report(self, result: runner.RunResult) -> None:
        """控制台只给一句人话；命令、耗时、rclone 统计这些细节都留在日志里。"""
        stats = result.stats
        ui.blank()
        if result.ok:
            if result.dry_run:
                ui.ok(
                    f"预演结果：将新增/更新 {stats.planned_copy} 个文件，"
                    f"删除 {stats.to_delete} 个文件（本次没有改动任何文件）"
                )
            else:
                ui.ok(
                    f"完成：新增 {stats.copied_new} 个、更新 {stats.copied_replaced} 个、"
                    f"删除 {stats.deleted} 个，用时 {fsutil.human_duration(result.duration)}"
                )
        else:
            reason = result.message or f"退出码 {result.exit_code}"
            ui.error(f"失败：{reason}")
            for line in result.error_lines[:3]:
                print("    " + ui.dim(line))
            ui.info(f"详情见日志：{result.log_path}")

        if not self.verbose:
            return
        # --verbose / --debug 才显示这些给排查问题用的信息
        ui.kv("命令", runner.render_command(result.command))
        ui.kv("日志", str(result.log_path))
        ui.kv("耗时", fsutil.human_duration(result.duration))
        if result.summary:
            ui.section("rclone 摘要")
            for line in result.summary:
                print("  " + line)

    # ------------------------------------------------------------------
    # 任务：一个编组 = 一对或若干对路径
    # ------------------------------------------------------------------
    def _jobs_for_group(
        self, group: cfgmod.Group, source: Path, target: Path
    ) -> tuple[list[tuple[str, Path, Path]], list[str]]:
        """编组要做的活：全量模式一对路径，子目录模式若干对。

        返回 (任务列表, 被跳过的子目录名)；任务名为空字符串表示「全部」。
        """
        if group.mode == "subdirs":
            return self._collect_subdir_pairs(group, source, target)
        return [("", source, target)], []

    @staticmethod
    def _job_position(group: cfgmod.Group, name: str, index: int, total: int) -> str:
        if not name:
            return f"{group.name} · 全部"
        return f"{group.name} · 子目录 {index}/{total}：{name}"

    @staticmethod
    def _job_label(group: cfgmod.Group, name: str) -> str:
        return f"{group.name}-sub-{name}" if name else f"{group.name}-all"

    def _preview_jobs(
        self, group: cfgmod.Group, source: Path, target: Path
    ) -> list[runner.RunResult] | None:
        """对编组里所有任务跑一遍预演，返回每项结果；没活可干时返回 None。"""
        pairs, missing = self._jobs_for_group(group, source, target)
        for name in missing:
            ui.warn(f"正本里没有这个子目录，已跳过：{name}")
        if not pairs:
            ui.error(f"编组「{group.name}」没有可处理的子目录。")
            return None
        results: list[runner.RunResult] = []
        for index, (name, src, dst) in enumerate(pairs, 1):
            results.append(
                self._run(
                    src,
                    dst,
                    dry_run=True,
                    label=self._job_label(group, name),
                    position=self._job_position(group, name, index, len(pairs)),
                    group=group,
                )
            )
        return results

    def _execute_jobs(self, group: cfgmod.Group, source: Path, target: Path) -> list[str]:
        """真正执行编组里的所有任务，返回失败任务的名字。"""
        pairs, _ = self._jobs_for_group(group, source, target)
        failed: list[str] = []
        for index, (name, src, dst) in enumerate(pairs, 1):
            result = self._run(
                src,
                dst,
                dry_run=False,
                label=self._job_label(group, name),
                position=self._job_position(group, name, index, len(pairs)),
                group=group,
            )
            if not result.ok:
                failed.append(name or "全部")
        return failed

    # ------------------------------------------------------------------
    # 当前编组
    # ------------------------------------------------------------------
    def action_analyze_current(self) -> None:
        if not self.ensure_paths():
            return
        if self._preflight() is None:
            ui.pause()
            return
        self._preview_jobs(self.group, self.source, self.target)
        ui.pause()

    def action_sync_current(self) -> None:
        if not self.ensure_paths():
            return
        if self._preflight() is None:
            ui.pause()
            return
        if self.source is None or self.target is None:
            ui.pause()
            return
        previews = self._preview_jobs(self.group, self.source, self.target)
        if previews is None:
            ui.pause()
            return
        if not self._confirm([_Plan(self.group, self.source, self.target, previews)]):
            ui.pause()
            return
        failed = self._execute_jobs(self.group, self.source, self.target)
        if failed:
            self.failed = True
            ui.warn(f"{len(failed)} 个任务失败，详见日志。")
        ui.pause()

    # ------------------------------------------------------------------
    # 全部编组（批量）
    # ------------------------------------------------------------------
    def _batch_groups(self) -> list[cfgmod.Group]:
        groups = self.config.batch_groups()
        if not groups:
            raise AppError("没有参与批量的编组：在 [5] 编组管理里把「参与批量」打开。")
        return groups

    def _resolve_group_paths(self, group: cfgmod.Group) -> tuple[Path | None, Path | None]:
        source = self._pick_path(group.path_candidates("source"))
        target = self._pick_path(group.path_candidates("target"))
        return source, target

    def action_analyze_batch(self) -> None:
        groups = self._batch_groups()
        for group in groups:
            ui.section(f"编组：{group.name} · {group.mode_text()}")
            source, target = self._resolve_group_paths(group)
            if source is None or target is None:
                ui.warn("跳过：这个编组还没有设置正本 / 镜像。")
                continue
            if self._preflight(source, target, allow_prompt=False) is None:
                ui.warn("跳过：执行前检查没通过。")
                continue
            self._preview_jobs(group, source, target)
        ui.pause()

    def action_sync_batch(self) -> None:
        groups = self._batch_groups()
        plans: list[_Plan] = []
        for group in groups:
            ui.section(f"编组：{group.name} · {group.mode_text()}")
            source, target = self._resolve_group_paths(group)
            if source is None or target is None:
                ui.warn("跳过：这个编组还没有设置正本 / 镜像。")
                continue
            if self._preflight(source, target, allow_prompt=False) is None:
                ui.warn("跳过：执行前检查没通过。")
                continue
            previews = self._preview_jobs(group, source, target)
            if previews is None:
                continue
            plans.append(_Plan(group, source, target, previews))
        if not plans:
            ui.warn("没有可以执行的编组。")
            ui.pause()
            return
        if not self._confirm(plans):
            ui.pause()
            return

        summary: list[tuple[cfgmod.Group, list[str]]] = []
        for plan in plans:
            ui.section(f"同步编组：{plan.group.name}")
            summary.append((plan.group, self._execute_jobs(plan.group, plan.source, plan.target)))
        ui.section("批量结果")
        for group, failed in summary:
            if failed:
                self.failed = True
                ui.error(f"{group.name}：{len(failed)} 个任务失败")
            else:
                ui.ok(f"{group.name}：完成")
        ui.pause()

    # ------------------------------------------------------------------
    # 子目录
    # ------------------------------------------------------------------
    def _subdir_names(self, group: cfgmod.Group | None = None) -> list[str]:
        group = group if group is not None else self.group
        if self.args.subdir:
            cleaned = [self._clean_subdir(name) for name in self.args.subdir]
            return [name for name in cleaned if name]
        return list(group.subdirs)

    @staticmethod
    def _clean_subdir(name: str) -> str:
        text = (name or "").strip().strip('"').strip("'").strip()
        text = text.replace("\\", "/").strip("/")
        if not text:
            return ""
        if os.path.isabs(text) or text.startswith("~"):
            return ""
        if ".." in text.split("/"):
            return ""
        return text

    def _collect_subdir_pairs(
        self,
        group: cfgmod.Group | None = None,
        source: Path | None = None,
        target: Path | None = None,
    ) -> tuple[list[tuple[str, Path, Path]], list[str]]:
        group = group if group is not None else self.group
        source = source if source is not None else self.source
        target = target if target is not None else self.target
        assert source is not None and target is not None
        pairs: list[tuple[str, Path, Path]] = []
        missing: list[str] = []
        for name in self._subdir_names(group):
            source_dir = source / name
            if source_dir.is_dir():
                pairs.append((name, source_dir, target / name))
            else:
                missing.append(name)
        return pairs, missing

    def _ensure_subdirs(self, group: cfgmod.Group | None = None) -> bool:
        if self._subdir_names(group):
            return True
        if not self.interactive:
            raise AppError("子目录列表为空，请先运行 `main.py menu` 在「子目录列表」里添加。")
        ui.warn("当前编组的子目录列表为空。")
        if ui.ask_yes_no("是否现在设置子目录列表？", True):
            self.action_manage_subdirs()
            return bool(self._subdir_names(group))
        return False

    # ------------------------------------------------------------------
    # 执行前确认
    # ------------------------------------------------------------------
    def _confirm(self, plans: list["_Plan"]) -> bool:
        """执行前确认。普通同步要打 SYNC，删除量大时要打 DELETE（可用配置调分级）。"""
        total_copy = sum(item.stats.planned_copy for plan in plans for item in plan.previews)
        total_delete = sum(item.stats.to_delete for plan in plans for item in plan.previews)
        total_errors = sum(item.stats.errors for plan in plans for item in plan.previews)

        ui.section("执行前确认")
        if len(plans) == 1:
            plan = plans[0]
            ui.kv("编组", plan.group.name)
            ui.kv("方向", ui.bold(f"正本 {plan.source}  →  镜像 {plan.target}"))
            ui.kv("范围", plan.group.mode_text())
        else:
            ui.kv("编组", f"{len(plans)} 个（批量）")
            ui.blank()
            print(f"  {ui.pad('编组', 18)}{'将新增/更新':>12}{'将删除':>10}")
            for plan in plans:
                copy = sum(item.stats.planned_copy for item in plan.previews)
                delete = sum(item.stats.to_delete for item in plan.previews)
                print(f"  {ui.pad(plan.group.name, 18)}{copy:>12}{delete:>10}")
        ui.kv("合计", f"将新增/更新 {ui.bold(str(total_copy))} 个文件，删除 {ui.bold(str(total_delete))} 个文件")
        if len(plans) == 1:
            free = fsutil.free_space(plans[0].target if plans[0].target.is_dir() else plans[0].target.parent)
            if free is not None:
                ui.kv("镜像可用", fsutil.human_size(free))
        ui.blank()
        print(ui.red("  注意：镜像会被改写成与正本完全一致，镜像里多余的文件会被删除，且不可撤销。"))
        if total_errors:
            ui.warn(f"预演过程中出现了 {total_errors} 条错误，建议先看日志再执行。")

        if self.args.yes:
            ui.warn("已指定 --yes，跳过确认直接执行。")
            return True
        if not self.interactive:
            ui.error("非交互模式下必须加 --yes 才会真正执行。已取消。")
            return False

        level = self.config.confirm_level
        dangerous = total_delete > 20 or (total_delete > 0 and total_copy == 0)
        ui.blank()
        if dangerous and level >= 2:
            print(ui.bold("  下面输入 DELETE 才会真正开始同步；在这之前的一切都只是预演。"))
            print(
                ui.red(
                    "  预览显示这次会产生大量删除（或只删不增），"
                    "常见原因是正本路径填错、移动硬盘没插好、正本文件夹被误清空。"
                )
            )
            return ui.confirm_word("确认无误请输入 DELETE 开始同步（直接回车取消）", "DELETE")
        if level >= 3:
            print(ui.bold("  下面输入 SYNC 才会真正开始同步；在这之前的一切都只是预演。"))
            print(ui.dim("  这一步可以在 [7] 配置与环境 里调成「标准」或「宽松」，之后按 Y 即可。"))
            return ui.confirm_word("确认无误请输入 SYNC 开始同步（直接回车取消）", "SYNC")
        return ui.ask_yes_no("确认开始同步？（在这之前的一切都只是预演）", self.config.answer_default("sync_enter_yes"))

    # ------------------------------------------------------------------
    # 编组管理
    # ------------------------------------------------------------------
    @staticmethod
    def _path_short(path: Path | None, width: int = 50) -> str:
        if path is None:
            return "未设置"
        return ui.truncate(str(path), width)

    def action_manage_groups(self) -> None:
        while True:
            ui.clear()
            ui.header("编组管理", "一个编组 = 一套 正本 → 镜像 + 自己的子目录列表")
            for index, group in enumerate(self.config.groups, 1):
                mark = ui.cyan("→") if group.name == self.config.active else " "
                extra = "" if group.in_batch else ui.dim("   [不参与批量]")
                print(f"  {mark} [{index}] {ui.pad(group.name, 18)}{group.mode_text()}{extra}")
                source, target = self._resolve_group_paths(group)
                print(ui.dim(f"        {self._path_short(source)}  →  {self._path_short(target)}"))
            ui.blank()
            print(
                f"  输入序号切换编组；或 {ui.cyan('[n]')} 新建   {ui.cyan('[e]')} 编辑当前   "
                f"{ui.cyan('[d]')} 删除   {ui.cyan('[0]')} 返回"
            )
            ui.blank()
            raw = ui.ask("请选择").strip().lower()
            if raw in ("0", ""):
                return
            if raw == "n":
                self._create_group()
            elif raw == "e":
                self._edit_group(self.group)
            elif raw == "d":
                self._delete_groups()
            elif raw.isdigit() and 1 <= int(raw) <= len(self.config.groups):
                self._switch_group(self.config.groups[int(raw) - 1])
            else:
                ui.warn("无效的输入。")
                ui.pause()

    def _switch_group(self, group: cfgmod.Group) -> None:
        self.config.active = group.name
        self._load_group_paths(group)
        self.dirty = True
        self._save_config()
        ui.ok(f"已切换到编组：{group.name}（{group.mode_text()}）")
        ui.pause()

    def _create_group(self) -> None:
        default_name = f"编组{len(self.config.groups) + 1}"
        name = ui.ask("新编组的名字", default_name)
        if not name:
            return
        group = self.config.add_group(cfgmod.Group(name=name))
        self.config.active = group.name
        self._load_group_paths(group)
        self.dirty = True
        self._save_config()
        ui.ok(f"已新建编组「{group.name}」，接着设置它的路径。")
        self._edit_group(group)

    def _show_candidates(self, label: str, paths: list[str], resolved: Path | None) -> None:
        """显示一个编组的候选路径（多个候选 = 换盘符时能自动回退）。"""
        if not paths:
            ui.kv(label, ui.yellow("未设置"))
            return
        first = paths[0] + ("（当前使用）" if resolved is not None and str(resolved) == paths[0] else "")
        ui.kv(label, first)
        for index, path in enumerate(paths[1:], 2):
            mark = "（当前使用）" if resolved is not None and str(resolved) == path else ""
            print(f"      {ui.dim(f'备选 {index - 1}')} {path} {ui.dim(mark)}".rstrip())

    # ------------------------------------------------------------------
    # 编辑编组：二级菜单，改哪项就只问哪项
    # ------------------------------------------------------------------
    def _edit_group(self, group: cfgmod.Group) -> None:
        handlers: dict[str, tuple[str, object]] = {
            "1": ("改名字", lambda: self._edit_group_name(group)),
            "2": ("改正本目录", lambda: self._edit_group_path(group, "source")),
            "3": ("改镜像目录", lambda: self._edit_group_path(group, "target")),
            "4": ("改同步模式（全量 / 子目录列表）", lambda: self._edit_group_mode(group)),
            "5": ("切换是否参与「同步全部编组」", lambda: self._edit_group_batch(group)),
            "6": ("查看 / 清理候选路径", lambda: self._edit_group_candidates(group)),
        }
        while True:
            ui.clear()
            source, target = self._resolve_group_paths(group)
            ui.header(f"编辑编组：{group.name}")
            self._show_candidates("正本", group.source, source)
            self._show_candidates("镜像", group.target, target)
            ui.kv("同步模式", group.mode_text())
            ui.kv("参与批量", "是" if group.in_batch else "否")
            ui.blank()
            for key, (label, _handler) in handlers.items():
                print(f"  {ui.cyan('[' + key + ']')} {label}")
            print(f"  {ui.cyan('[0]')} 返回")
            ui.blank()
            choice = ui.ask("请选择").strip()
            if choice in ("0", ""):
                return
            entry = handlers.get(choice)
            if entry is None:
                ui.warn("无效的选择。")
                ui.pause()
                continue
            handler = entry[1]
            handler()  # type: ignore[operator]

    def _edit_group_name(self, group: cfgmod.Group) -> None:
        ui.section("改名字")
        new_name = ui.ask("新名字", group.name)
        if not new_name or new_name == group.name:
            return
        if self._rename_group(group, new_name):
            ui.ok(f"已改名为：{group.name}")
            self._save_config()
        ui.pause()

    def _edit_group_path(self, group: cfgmod.Group, kind: str) -> None:
        label = "正本" if kind == "source" else "镜像"
        ui.section(f"改{label}目录")
        source, target = self._resolve_group_paths(group)
        paths = group.source if kind == "source" else group.target
        self._show_candidates(f"当前{label}", paths, source if kind == "source" else target)
        raw = ui.ask(f"新的{label}目录（回车取消；填了会替换掉原有候选）")
        if not raw:
            return
        candidate = Path(fsutil.normalize_path(raw))
        if candidate.is_dir():
            setattr(group, kind, [str(candidate)])
            ui.ok(f"{label}：{candidate}")
        elif kind == "target" and not candidate.exists() and not locate.describe_missing_drive(str(candidate)):
            if not self._ask_yes_no("create_target", f"镜像不存在，创建 {candidate} ？"):
                return
            if not fsutil.ensure_dir(candidate):
                ui.error(f"无法创建：{candidate}")
                ui.pause()
                return
            group.target = [str(candidate)]
            ui.ok(f"镜像：{candidate}")
        else:
            ui.error(f"路径不可用，未修改：{candidate}")
            ui.pause()
            return
        if self.config.active == group.name:
            self._load_group_paths(group)
        self.dirty = True
        self._save_config()
        ui.pause()

    def _edit_group_mode(self, group: cfgmod.Group) -> None:
        ui.section("改同步模式")
        print("  1) 全量 —— 整个正本 → 整个镜像")
        print(f"  2) 只同步子目录列表 —— 当前 {len(group.subdirs)} 个")
        raw = ui.ask("选择模式", "1" if group.mode == "full" else "2")
        if raw == "1":
            group.mode = "full"
        elif raw == "2":
            group.mode = "subdirs"
            if not group.subdirs:
                ui.warn("这个编组还没有子目录，稍后在主菜单 [6] 里添加。")
        else:
            ui.warn("输入无效，保持不变。")
            ui.pause()
            return
        self.dirty = True
        self._save_config()
        ui.pause()

    def _edit_group_batch(self, group: cfgmod.Group) -> None:
        ui.section("参与批量")
        ui.info("关掉后，「同步全部编组」会跳过它；单独选它同步不受影响。")
        group.in_batch = ui.ask_yes_no("参与「同步全部编组」？", group.in_batch)
        self.dirty = True
        self._save_config()
        ui.pause()

    def _edit_group_candidates(self, group: cfgmod.Group) -> None:
        ui.section("候选路径")
        ui.info("第一个之外的都是备选：只有第一个不存在时才会用上（换盘符用）。")
        changed = False
        for kind, label in (("source", "正本"), ("target", "镜像")):
            paths = group.source if kind == "source" else group.target
            ui.blank()
            if not paths:
                print(f"  {label}：未设置")
                continue
            print(f"  {label}：")
            for index, path in enumerate(paths, 1):
                print(f"    {index}) {path}")
            if len(paths) > 1 and ui.ask_yes_no(f"清掉{label}的备选，只留第 1 个？", False):
                setattr(group, kind, paths[:1])
                changed = True
                ui.ok(f"{label}候选已清到 1 个。")
        if changed:
            if self.config.active == group.name:
                self._load_group_paths(group)
            self.dirty = True
            self._save_config()
        ui.pause()

    def _delete_groups(self) -> None:
        if len(self.config.groups) <= 1:
            ui.warn("只剩一个编组，不能删除（可以先新建一个再删）。")
            ui.pause()
            return
        picked = ui.ask_indices("要删除哪个编组（输入序号，可多选）", len(self.config.groups))
        if not picked:
            return
        for index in sorted(picked, reverse=True):
            group = self.config.groups[index - 1]
            if not ui.ask_yes_no(f"删除编组「{group.name}」？（只删配置，不动硬盘文件）", False):
                continue
            self.config.remove_group(group.name)
            ui.ok(f"已删除编组：{group.name}")
        self._load_group_paths()
        self.dirty = True
        self._save_config()
        ui.pause()

    # ------------------------------------------------------------------
    # 子目录管理
    # ------------------------------------------------------------------
    def action_manage_subdirs(self) -> None:
        while True:
            ui.clear()
            ui.header("管理子目录列表", "子目录名可以包含空格；同步时按 正本/子目录 → 镜像/子目录 一一对应")
            self._print_subdir_table()
            choice = ui.ask("请选择 [1]扫描选择 [2]手动添加 [3]移除 [4]清空 [0]返回").strip()
            if choice in ("0", ""):
                return
            if choice == "1":
                self._subdirs_scan_select()
            elif choice == "2":
                self._subdirs_manual_add()
            elif choice == "3":
                self._subdirs_remove()
            elif choice == "4":
                if self.group.subdirs and ui.ask_yes_no("确认清空整个子目录列表？", False):
                    self.group.subdirs = []
                    self._save_config()
                    ui.ok("列表已清空。")
                    ui.pause()
            else:
                ui.warn("无效的选项。")
                ui.pause()

    def _print_subdir_table(self) -> None:
        if not self.group.subdirs:
            print(ui.dim("  （空列表，同步时等同于全量）"))
            ui.blank()
            return
        print(f"  {'序号':<4}{'子目录':<30}{'正本':<8}{'镜像'}")
        print(ui.dim("  " + "-" * 58))
        for index, name in enumerate(self.group.subdirs, 1):
            source_ok = bool(self.source and (self.source / name).is_dir())
            target_ok = bool(self.target and (self.target / name).is_dir())
            marker = "有" if source_ok else "缺"
            print(f"  [{index:<2}] {ui.pad(name, 30)}  {marker:<6}{'有' if target_ok else '-'}")
        ui.blank()

    def _subdirs_scan_select(self) -> None:
        if not self._ensure_source():
            return
        assert self.source is not None
        try:
            entries = sorted(p.name for p in self.source.iterdir() if p.is_dir())
        except OSError as exc:
            ui.error(f"无法读取正本文件夹：{exc}")
            ui.pause()
            return
        if not entries:
            ui.warn("正本文件夹下没有子文件夹。")
            ui.pause()
            return
        ui.section("正本文件夹下的子目录")
        for index, name in enumerate(entries, 1):
            mark = ui.green(" 已选") if name in self.group.subdirs else ""
            print(f"  [{index:<2}] {name}{mark}")
        ui.blank()
        picked = ui.ask_indices("输入要加入列表的序号", len(entries))
        if not picked:
            return
        added = 0
        for index in picked:
            name = entries[index - 1]
            if name not in self.group.subdirs:
                self.group.subdirs.append(name)
                added += 1
        if added:
            self._save_config()
            ui.ok(f"已添加 {added} 个子目录。")
        else:
            ui.info("选中的子目录都已在列表里。")
        ui.pause()

    def _subdirs_manual_add(self) -> None:
        ui.section("手动添加子目录")
        ui.info("一行一个，可以包含空格（例如：画集 2024）；直接回车结束。")
        added: list[str] = []
        while True:
            raw = ui.ask("子目录名")
            if not raw:
                break
            cleaned = self._clean_subdir(raw)
            if not cleaned:
                ui.error(f"无效的子目录名：{raw}（不能是绝对路径，也不能包含 ..）")
                continue
            if cleaned in self.group.subdirs:
                ui.info(f"已在列表中：{cleaned}")
                continue
            self.group.subdirs.append(cleaned)
            added.append(cleaned)
        if added:
            self._save_config()
            ui.ok("已添加：" + "、".join(added))
            ui.pause()

    def _subdirs_remove(self) -> None:
        if not self.group.subdirs:
            ui.warn("列表是空的。")
            ui.pause()
            return
        picked = ui.ask_indices("输入要移除的序号", len(self.group.subdirs))
        if not picked:
            return
        for index in sorted(picked, reverse=True):
            name = self.group.subdirs.pop(index - 1)
            ui.info(f"已移除：{name}")
        self._save_config()
        ui.pause()

    # ------------------------------------------------------------------
    # 配置与环境
    # ------------------------------------------------------------------
    def action_config_menu(self) -> None:
        while True:
            ui.clear()
            ui.header("配置与环境")
            ui.kv("工具目录", str(self.script_dir))
            ui.kv("当前编组", f"{self.group.name} · {self.group.mode_text()}")
            ui.kv("配置文件", str(self.config_path) + ("" if self.config_path.exists() else "  （尚未创建）"))
            ui.kv("日志目录", str(self.log_dir))
            ui.kv("rclone", str(self.rclone_exe) if self.rclone_exe else "未找到")
            ui.kv("rclone.conf", str(self.rclone_conf) if self.rclone_conf else "（未使用）")
            ui.kv("公共参数", " ".join(self.config.common_args) or "（空）")
            ui.kv("额外参数", " ".join(self.config.extra_args) or "（空）")
            ui.kv("日志保留", f"最近 {self.config.keep_logs} 份")
            ui.kv("空间检查", "开启" if self.config.check_space else "关闭")
            ui.kv("日志级别", self.config.log_level)
            ui.kv("确认分级", self._confirm_level_text())
            ui.blank()
            for key, label in (
                ("1", "保存当前配置到文件"),
                ("2", "打印配置 JSON"),
                ("3", "重新检测 / 指定 rclone 路径"),
                ("4", "调整日志、空间检查与确认方式"),
                ("5", "打开脚本目录"),
                ("6", "打开日志目录"),
                ("7", "清除配置文件（先备份再删除）"),
                ("0", "返回主菜单"),
            ):
                print(f"  {ui.cyan('[' + key + ']')} {label}")
            ui.blank()
            choice = ui.ask("请选择").strip()
            if choice in ("0", ""):
                return
            if choice == "1":
                self._save_config()
                ui.pause()
            elif choice == "2":
                ui.section("config.json")
                print(json.dumps(self.config.to_dict(), ensure_ascii=False, indent=2))
                ui.pause()
            elif choice == "3":
                self._redetect_rclone()
            elif choice == "4":
                self._tune_settings()
            elif choice == "5":
                fsutil.open_in_explorer(self.script_dir)
            elif choice == "6":
                fsutil.open_in_explorer(self.log_dir)
            elif choice == "7":
                self._clear_config()
            else:
                ui.warn("无效的选择。")
                ui.pause()

    def _redetect_rclone(self) -> None:
        ui.section("rclone 路径")
        ui.kv("当前", str(self.rclone_exe) if self.rclone_exe else "未找到")
        raw = ui.ask("输入 rclone.exe 的完整路径（回车=自动检测）")
        if raw:
            candidate = Path(fsutil.normalize_path(raw))
            if locate.rclone_version(str(candidate)) is None:
                ui.error(f"这个文件不能运行或不是 rclone：{candidate}")
                ui.pause()
                return
            self.config.rclone_path = str(candidate)
            ui.ok(f"已记住 rclone 路径：{candidate}")
        else:
            self.config.rclone_path = ""
            ui.info("已切回自动检测。")
        self.dirty = True
        self._resolve_rclone()
        self._save_config()
        ui.pause()

    def _confirm_level_text(self) -> str:
        level = self.config.confirm_level
        name = cfgmod.CONFIRM_LEVELS.get(level, "标准")
        detail = {
            1: "所有执行都只按 Y",
            2: "同步按 Y，大量删除打 DELETE",
            3: "同步打 SYNC，大量删除打 DELETE",
        }.get(level, "")
        return f"{level} {name}（{detail}）"

    def _ask_confirm_level(self) -> int:
        """确认分级：1 宽松 / 2 标准 / 3 严格。"""
        ui.blank()
        print("  执行前确认分级：")
        print("    1) 宽松 —— 所有执行都只按 Y 确认")
        print("    2) 标准 —— 同步按 Y；会大量删除时打 DELETE")
        print("    3) 严格 —— 同步打 SYNC；会大量删除时打 DELETE")
        current = self.config.confirm_level
        while True:
            raw = ui.ask(f"选择分级 1/2/3（当前 {self._confirm_level_text()}）", str(current))
            if raw in ("1", "2", "3"):
                return int(raw)
            ui.warn("请输入 1、2 或 3。")

    def _tune_settings(self) -> None:
        """参数设置二级菜单：日志 / 空间检查 / 确认分级 / 默认答案 / 恢复默认。"""
        handlers = {
            "1": self._edit_logs,
            "2": self._edit_space_check,
            "3": self._edit_confirm_level,
            "4": self._edit_default_answers,
            "5": self._reset_settings,
        }
        while True:
            ui.clear()
            ui.header("参数设置")
            ui.kv("日志", f"保留最近 {self.config.keep_logs} 份，级别 {self.config.log_level}")
            ui.kv("空间检查", "开启" if self.config.check_space else "关闭")
            ui.kv("确认分级", self._confirm_level_text())
            answered = len(self.config.default_answers)
            ui.kv("默认答案", f"已自定义 {answered} 项" if answered else "全部为内置默认")
            ui.blank()
            for key, label in (
                ("1", "调整日志（保留份数 / 级别）"),
                ("2", "空间检查（开 / 关）"),
                ("3", "确认分级（宽松 / 标准 / 严格）"),
                ("4", "默认答案（各类提示回车=Y 还是 N）"),
                ("5", "恢复默认设置"),
                ("0", "返回"),
            ):
                print(f"  {ui.cyan('[' + key + ']')} {label}")
            ui.blank()
            choice = ui.ask("请选择").strip()
            if choice in ("0", ""):
                return
            handler = handlers.get(choice)
            if handler is None:
                ui.warn("无效的选择。")
                ui.pause()
                continue
            handler()

    def _edit_logs(self) -> None:
        ui.section("日志")
        self.config.keep_logs = ui.ask_count("日志保留份数", self.config.keep_logs, minimum=1)
        raw = ui.ask("日志级别（DEBUG/INFO/NOTICE/WARNING/ERROR）", self.config.log_level).upper()
        if raw in {"DEBUG", "INFO", "NOTICE", "WARNING", "ERROR"}:
            self.config.log_level = raw
        else:
            ui.warn("取值无效，保持原样。")
        self._save_config()
        ui.pause()

    def _edit_space_check(self) -> None:
        ui.section("空间检查")
        ui.info("执行前估算正本体积，和镜像剩余空间比较；这个开关只影响提示，不影响同步本身。")
        self.config.check_space = ui.ask_yes_no("执行前检查剩余空间？", self.config.check_space)
        self._save_config()
        ui.pause()

    def _edit_confirm_level(self) -> None:
        ui.section("确认分级")
        self.config.confirm_level = self._ask_confirm_level()
        self._save_config()
        ui.pause()

    def _edit_default_answers(self) -> None:
        ui.section("默认答案")
        ui.info("这些提示里「直接回车」等于哪个选项；只影响非破坏性提问。")
        ui.info("会删东西的那几个（清除配置、清空子目录）故意不开放，避免回车误删。")
        ui.blank()
        specs = cfgmod.ANSWER_DEFAULTS
        for index, spec in enumerate(specs, 1):
            value = self.config.answer_default(spec.key)
            mark = ui.green("Y") if value else ui.yellow("N")
            print(f"  [{index}] {ui.pad(spec.label, 22)} 回车={mark}   {ui.dim(spec.hint)}")
        ui.blank()
        picked = ui.ask_indices("输入要切换 Y / N 的序号", len(specs))
        if not picked:
            return
        for index in picked:
            spec = specs[index - 1]
            self.config.default_answers[spec.key] = not self.config.answer_default(spec.key)
            state = "Y" if self.config.default_answers[spec.key] else "N"
            ui.ok(f"{spec.label}：回车={state}")
        self._save_config()
        ui.pause()

    def _reset_settings(self) -> None:
        ui.section("恢复默认设置")
        ui.kv("日志", f"保留最近 {cfgmod.DEFAULT_KEEP_LOGS} 份，级别 {cfgmod.DEFAULT_LOG_LEVEL}")
        ui.kv("空间检查", "开启")
        ui.kv("确认分级", f"{cfgmod.DEFAULT_CONFIRM_LEVEL} 严格")
        ui.kv("默认答案", "全部恢复内置默认")
        ui.blank()
        ui.info("只影响上面这些设置，不动正本 / 镜像路径和子目录列表。")
        if not ui.ask_yes_no("确认恢复？", True):
            return
        self.config.keep_logs = cfgmod.DEFAULT_KEEP_LOGS
        self.config.log_level = cfgmod.DEFAULT_LOG_LEVEL
        self.config.check_space = True
        self.config.confirm_level = cfgmod.DEFAULT_CONFIRM_LEVEL
        self.config.default_answers = {}
        self._save_config()
        ui.pause()

    def _clear_config(self) -> None:
        if not self.config_path.exists():
            ui.warn("配置文件本来就不存在。")
            ui.pause()
            return
        if not ui.ask_yes_no(f"删除 {self.config_path} ？", False):
            return
        backup = self.config_path.with_name(self.config_path.name + ".bak")
        try:
            if backup.exists():
                backup.unlink()
            self.config_path.replace(backup)
            ui.ok(f"配置已备份为 {backup.name} 并移除。")
        except OSError as exc:
            ui.error(f"删除失败：{exc}")
        self.dirty = False
        ui.pause()

    def _save_config(self) -> bool:
        # 把解析出来的路径记回编组；命令行临时指定的不写进去
        group = self.group
        if self.source is not None and not self.args.source:
            group.source = self._merge_candidates(group.source, self.source)
        if self.target is not None and not self.args.target:
            group.target = self._merge_candidates(group.target, self.target)
        try:
            cfgmod.save(self.config_path, self.config)
        except cfgmod.ConfigError as exc:
            ui.error(str(exc))
            return False
        self.dirty = False
        ui.ok(f"配置已保存：{self.config_path}")
        return True

    # ------------------------------------------------------------------
    # 更新 rclone
    # ------------------------------------------------------------------
    def action_update_rclone(self) -> None:
        ui.clear()
        ui.header("更新 rclone")
        if self.rclone_exe is None:
            if not self.interactive:
                raise AppError("未找到 rclone，无法更新。")
            self._install_rclone()
            ui.pause()
            return
        ui.kv("当前路径", str(self.rclone_exe))
        ui.kv("当前版本", locate.rclone_version(str(self.rclone_exe)) or "未知")
        ui.blank()
        ui.info("正在检查最新版本…")
        info = updater.check(self.rclone_exe)
        if info.error:
            ui.error(info.error)
            ui.info("离线也可以正常同步，只是不能自动更新。")
            ui.pause()
            return
        ui.kv("最新版本", info.latest + (f"（{info.released}）" if info.released else ""))
        if info.beta:
            ui.kv("测试版", info.beta + ui.dim("（不自动安装）"))
        if not info.newer:
            ui.ok("已经是最新版本。")
            ui.pause()
            return
        ui.warn(f"可更新：{info.current} → {info.latest}")
        ui.info("更新会替换 rclone.exe，旧版本保留为 rclone.exe.old；正在同步的任务不受影响。")
        if not self._ask_yes_no("update_rclone", "现在更新？"):
            return
        self._do_update()

    def _do_update(self) -> None:
        assert self.rclone_exe is not None
        ui.blank()
        try:
            ok, message = updater.update(self.rclone_exe, log_dir=self.log_dir)
        except updater.UpdateError as exc:
            ui.error(str(exc))
            ui.pause()
            return
        if ok:
            ui.ok(message)
        else:
            ui.error(message)
        locate.clear_version_cache()
        self._resolve_rclone()
        # 更新后如果还待在带版本号的文件夹里，顺手整理成 rclone\
        self._tidy_rclone_dir(ask=False)
        ui.pause()

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    def action_logs(self) -> None:
        try:
            files = sorted(
                (p for p in self.log_dir.glob("*.log") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError as exc:
            ui.error(f"无法读取日志目录：{exc}")
            ui.pause()
            return
        ui.clear()
        ui.header("日志", f"目录：{self.log_dir}")
        if not files:
            ui.warn("还没有日志文件。")
            ui.pause()
            return
        shown = files[:20]
        for index, path in enumerate(shown, 1):
            try:
                stat_result = path.stat()
                size = fsutil.human_size(stat_result.st_size)
                when = datetime.datetime.fromtimestamp(stat_result.st_mtime).strftime("%Y-%m-%d %H:%M")
            except OSError:
                size, when = "?", "?"
            print(f"  [{index:<2}] {when}  {size:>10}  {path.name}")
        ui.blank()
        print(f"  {ui.cyan('[o]')} 打开日志目录      {ui.cyan('[0]')} 返回")
        ui.blank()
        choice = ui.ask("选择要查看的日志序号").strip().lower()
        if choice in ("o",):
            fsutil.open_in_explorer(self.log_dir)
            return
        if not choice.isdigit() or not (1 <= int(choice) <= len(shown)):
            return
        self._show_log(shown[int(choice) - 1])

    def _show_log(self, path: Path) -> None:
        ui.section(path.name)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            ui.error(f"无法读取：{exc}")
            ui.pause()
            return
        tail = lines[-80:]
        if len(lines) > len(tail):
            ui.dim(f"  （只显示最后 {len(tail)} 行，共 {len(lines)} 行）")
        for line in tail:
            print("  " + line)
        ui.blank()
        if self._ask_yes_no("open_log_file", "用默认程序打开这个日志文件？"):
            fsutil.open_in_explorer(path)
        ui.pause()

    # ------------------------------------------------------------------
    # ==================================================================
    # 命令行模式
    # ==================================================================
    def run_command(self) -> int:
        command = self.args.command
        if command == "info":
            return self._cmd_info()
        if command == "groups":
            return self._cmd_groups()
        if command == "check-update":
            return self._cmd_check_update()
        if command == "update":
            return self._cmd_update()
        if command == "analyze":
            return self._cmd_analyze()
        if command == "sync":
            return self._cmd_sync()
        raise AppError(f"未知命令：{command}")

    def _cmd_info(self) -> int:
        ui.header(f"{APP_NAME} v{APP_VERSION} 环境信息")
        ui.kv("工具目录", str(self.script_dir))
        ui.kv("配置文件", str(self.config_path) + ("" if self.config_path.exists() else "（尚未创建）"))
        ui.kv("日志目录", str(self.log_dir))
        ui.kv("rclone", str(self.rclone_exe) if self.rclone_exe else "未找到")
        ui.kv("版本", locate.rclone_version(str(self.rclone_exe)) if self.rclone_exe else "-")
        ui.kv("rclone.conf", str(self.rclone_conf) if self.rclone_conf else "（未使用）")
        ui.kv("当前编组", f"{self.group.name} · {self.group.mode_text()}")
        ui.kv("编组总数", f"{len(self.config.groups)} 个：{'、'.join(self.config.group_names())}")
        ui.kv("正本", str(self.source) if self.source else "未设置")
        ui.kv("镜像", str(self.target) if self.target else "未设置")
        ui.kv("子目录", "、".join(self.group.subdirs) if self.group.subdirs else "（空）")
        ui.blank()
        print(json.dumps(self.config.to_dict(), ensure_ascii=False, indent=2))
        return 0

    def _cmd_groups(self) -> int:
        ui.header("编组一览")
        for index, group in enumerate(self.config.groups, 1):
            mark = ui.cyan("→") if group.name == self.config.active else " "
            batch = "" if group.in_batch else ui.dim("   [不参与批量]")
            source, target = self._resolve_group_paths(group)
            print(f"  {mark} {index}. {group.name} · {group.mode_text()}{batch}")
            print(ui.dim(f"       {source if source else '未设置'}  →  {target if target else '未设置'}"))
        return 0

    def _cmd_check_update(self) -> int:
        if self.rclone_exe is None:
            raise AppError("未找到 rclone。")
        info = updater.check(self.rclone_exe)
        if info.error:
            ui.error(info.error)
            return 1
        ui.kv("当前", info.current)
        ui.kv("最新", info.latest)
        if info.newer:
            ui.warn(f"有新版本：{info.current} → {info.latest}")
        else:
            ui.ok("已经是最新版本。")
        return 0

    def _cmd_update(self) -> int:
        if self.rclone_exe is None:
            ui.info("没有找到 rclone，将下载安装最新版到脚本目录。")
            self._install_rclone()
            return 0
        info = updater.check(self.rclone_exe)
        if info.error:
            ui.error(info.error)
            return 1
        if not info.newer:
            ui.ok(f"已经是最新版本（{info.current}）。")
            return 0
        ui.info(f"更新 rclone：{info.current} → {info.latest}")
        try:
            ok, message = updater.update(self.rclone_exe, log_dir=self.log_dir)
        except updater.UpdateError as exc:
            ui.error(str(exc))
            return 1
        (ui.ok if ok else ui.error)(message)
        if ok:
            self._resolve_rclone()
            self._tidy_rclone_dir(ask=False)
        return 0 if ok else 1

    def _require_paths(self) -> None:
        if not self.ensure_paths():
            raise AppError("正本 / 镜像路径未就绪，已中止。")

    def _cmd_analyze(self) -> int:
        if getattr(self.args, "all_groups", False):
            return self._cmd_analyze_batch()
        self._require_paths()
        if self.source is None or self.target is None:
            return 2
        if self._preflight() is None:
            return 2
        if self.group.mode == "subdirs" and not self._ensure_subdirs():
            return 2
        previews = self._preview_jobs(self.group, self.source, self.target)
        if previews is None:
            return 2
        return 0 if all(item.ok for item in previews) else 3

    def _cmd_analyze_batch(self) -> int:
        codes: list[bool] = []
        for group in self._batch_groups():
            ui.section(f"编组：{group.name} · {group.mode_text()}")
            source, target = self._resolve_group_paths(group)
            if source is None or target is None:
                ui.warn("跳过：这个编组还没有设置正本 / 镜像。")
                codes.append(False)
                continue
            if self._preflight(source, target, allow_prompt=False) is None:
                codes.append(False)
                continue
            previews = self._preview_jobs(group, source, target)
            codes.append(bool(previews) and all(item.ok for item in previews))
        return 0 if all(codes) else 3

    def _cmd_sync(self) -> int:
        if getattr(self.args, "all_groups", False):
            return self._cmd_sync_batch()
        self._require_paths()
        if self.source is None or self.target is None:
            return 2
        if self._preflight() is None:
            return 2
        if self.group.mode == "subdirs" and not self._ensure_subdirs():
            return 2
        previews = self._preview_jobs(self.group, self.source, self.target)
        if previews is None:
            return 2
        plan = _Plan(self.group, self.source, self.target, previews)
        if not self._confirm([plan]):
            return 4
        failed = self._execute_jobs(self.group, self.source, self.target)
        ui.section("结果")
        if failed:
            ui.error(f"{len(failed)} 个任务失败，详见日志。")
            return 3
        ui.ok("全部完成。")
        return 0

    def _cmd_sync_batch(self) -> int:
        plans: list[_Plan] = []
        for group in self._batch_groups():
            ui.section(f"编组：{group.name} · {group.mode_text()}")
            source, target = self._resolve_group_paths(group)
            if source is None or target is None:
                ui.warn("跳过：这个编组还没有设置正本 / 镜像。")
                continue
            if self._preflight(source, target, allow_prompt=False) is None:
                ui.warn("跳过：执行前检查没通过。")
                continue
            previews = self._preview_jobs(group, source, target)
            if previews is None:
                continue
            plans.append(_Plan(group, source, target, previews))
        if not plans:
            ui.warn("没有可以执行的编组。")
            return 2
        if not self._confirm(plans):
            return 4
        failures = 0
        for plan in plans:
            ui.section(f"同步编组：{plan.group.name}")
            failures += len(self._execute_jobs(plan.group, plan.source, plan.target))
        ui.section("批量结果")
        if failures:
            ui.error(f"{failures} 个任务失败，详见日志。")
            return 3
        ui.ok(f"{len(plans)} 个编组全部完成。")
        return 0

    # ==================================================================
    # 收尾
    # ==================================================================
    def maybe_save_on_exit(self) -> None:
        if not self.dirty:
            return
        if self.args.command != "menu" and not self.interactive:
            return
        try:
            if self._ask_yes_no("save_config", "路径或设置有改动，是否保存到配置文件？"):
                self._save_config()
        except ui.UserAbort:
            return


# ======================================================================
# 参数解析与入口
# ======================================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="冷柜 ColdLocker：把正本原样冻进移动硬盘（基于 rclone sync）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python main.py                 交互菜单（推荐日常使用）\n"
            "  python main.py analyze         分析当前编组\n"
            "  python main.py analyze --all   分析所有参与批量的编组\n"
            "  python main.py sync            分析并确认后同步当前编组\n"
            "  python main.py sync -y         跳过确认直接同步（危险，先看清楚预览）\n"
            "  python main.py sync --all -y   同步全部编组\n"
            "  python main.py groups          列出所有编组\n"
            "  python main.py check-update    检查 rclone 是否有新版本\n"
            "  python main.py update          更新 rclone\n"
            "  python main.py info            打印当前检测到的环境与配置\n"
        ),
    )
    parser.add_argument("command", nargs="?", default="menu", choices=_COMMANDS, help="要执行的动作，默认 menu")
    parser.add_argument("--group", metavar="NAME", help="本次操作哪个编组（默认用配置文件里记住的那个）")
    parser.add_argument(
        "--all-groups",
        dest="all_groups",
        action="store_true",
        help="analyze / sync 时操作所有参与批量的编组",
    )
    parser.add_argument("--source", help="临时指定正本目录（不写入配置）")
    parser.add_argument("--target", help="临时指定镜像目录（不写入配置）")
    parser.add_argument("--rclone", help="rclone.exe 的路径")
    parser.add_argument("--rclone-conf", dest="rclone_conf", help="rclone.conf 的路径")
    parser.add_argument("--config", help="本工具的 config.json 路径")
    parser.add_argument("--subdir", action="append", metavar="NAME", help="只处理这些子目录（可多次使用）")
    parser.add_argument("--rclone-arg", dest="rclone_arg", action="append", metavar="ARG", help="透传给 rclone 的额外参数（可多次使用）")
    parser.add_argument("-y", "--yes", action="store_true", help="跳过执行前确认（脚本/计划任务用，务必确认预览无误）")
    parser.add_argument("--prompt", action="store_true", help="命令行模式下也允许交互输入路径")
    parser.add_argument("--no-space-check", dest="no_space_check", action="store_true", help="跳过剩余空间检查")
    parser.add_argument("--verbose", action="store_true", help="显示 rclone 路径、命令、耗时等调试信息")
    parser.add_argument("--debug", action="store_true", help="出错时打印完整堆栈")
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    ui.setup_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    app = App(args, locate.script_dir())

    try:
        app.bootstrap()
        if args.command == "menu":
            return app.run_menu()
        return app.run_command()
    except ui.UserAbort:
        ui.blank()
        ui.info("已取消。")
        return 4
    except KeyboardInterrupt:
        ui.blank()
        ui.info("已中断。")
        return 130
    except AppError as exc:
        ui.error(str(exc))
        return 1
    except Exception as exc:  # 兜底：不让用户看到裸 traceback
        ui.error(f"发生未预期的错误：{type(exc).__name__}: {exc}")
        if args.debug:
            import traceback

            traceback.print_exc()
        else:
            ui.info("加 --debug 重新运行可以看到详细堆栈。")
        return 1
    finally:
        try:
            app.maybe_save_on_exit()
        except Exception:
            pass
