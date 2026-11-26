"""配置文件的读写、校验与旧版迁移。

设计要点：
* 配置就放在脚本同目录的 config.json，整个文件夹拷走即可换机器；
* source / target 允许写成「候选列表」，启动时取第一个真正存在的路径，
  这样移动硬盘盘符变化（F: / G:）也不会打断使用；
* 路径里可以使用 %USERPROFILE% 这类环境变量和 ~，方便在不同电脑间共用一份配置；
* 从旧版 bat 的 rclone_sync_config.txt / rclone_subdirs.txt 自动迁移，迁移后旧文件改名保留。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

CONFIG_FILENAME = "config.json"
LEGACY_PATH_FILE = "rclone_sync_config.txt"
LEGACY_SUBDIR_FILE = "rclone_subdirs.txt"
CONFIG_VERSION = 2
DEFAULT_GROUP_NAME = "默认"

# 编组的同步模式：全量 / 按子目录列表
GROUP_MODES: dict[str, str] = {
    "full": "全量",
    "subdirs": "子目录列表",
}

# 与原 bat 相同的四项公共参数；原来的 --exclude "" 是没有任何作用的占位符，已去掉
DEFAULT_COMMON_ARGS: list[str] = [
    "--checksum",
    "--progress",
    "--no-update-dir-modtime",
    "--no-update-modtime",
]

_LOG_LEVELS = {"DEBUG", "INFO", "NOTICE", "WARNING", "ERROR"}

DEFAULT_KEEP_LOGS = 30
DEFAULT_LOG_LEVEL = "INFO"

# 执行前确认的分级：1 宽松（只按 Y）/ 2 标准（同步按 Y，大删除打 DELETE）/
# 3 严格（同步打 SYNC，大删除打 DELETE）
CONFIRM_LEVELS: dict[int, str] = {
    1: "宽松",
    2: "标准",
    3: "严格",
}
DEFAULT_CONFIRM_LEVEL = 3


@dataclass(frozen=True)
class AnswerDefault:
    """一个「回车等于 Y 还是 N」的默认答案。

    只登记非破坏性提示：会删东西的那几个「清除配置」「清空列表」故意不开放，
    免得有人把默认改快了，回车一下就把东西删了。
    """

    key: str
    label: str
    hint: str
    value: bool


ANSWER_DEFAULTS: tuple[AnswerDefault, ...] = (
    AnswerDefault("create_target", "创建镜像文件夹时", "「镜像文件夹还不存在，创建？」", True),
    AnswerDefault("save_config", "保存配置", "路径 / 设置有改动后的「保存到配置文件？」", True),
    AnswerDefault("update_rclone", "更新 rclone 前确认", "「现在更新？」", True),
    AnswerDefault("open_log_file", "看完日志打开文件", "「用默认程序打开这个日志文件？」", False),
    AnswerDefault("sync_enter_yes", "同步确认回车=Y", "确认分级是宽松 / 标准时，「确认开始同步？」直接回车", False),
)
# v2.0.0 之前的「有警告时是否继续」，现在执行前检查不再二次追问，这个键已废弃
_DEPRECATED_ANSWER_KEYS = {"continue_warnings"}
ANSWER_DEFAULT_MAP: dict[str, AnswerDefault] = {spec.key: spec for spec in ANSWER_DEFAULTS}


class ConfigError(Exception):
    """配置文件无法读取或内容非法。"""


@dataclass
class Group:
    """一个编组 = 一套完整的备份设定：正本 + 镜像 + 自己的子目录列表 + 模式。

    每对「正本 → 镜像」只属于一个编组；需要多个目录对就建多个编组，
    再用「同步全部编组」一次性跑完。
    """

    name: str = DEFAULT_GROUP_NAME
    source: list[str] = field(default_factory=list)
    target: list[str] = field(default_factory=list)
    subdirs: list[str] = field(default_factory=list)
    mode: str = "full"  # full / subdirs
    in_batch: bool = True  # 是否参与「全部编组」批量
    extra_args: list[str] | None = None  # 只有这个编组自己的额外参数；None = 用全局

    def path_candidates(self, kind: str) -> list[str]:
        values = self.source if kind == "source" else self.target
        return [expand_path(v) for v in values if expand_path(v)]

    def mode_text(self) -> str:
        text = GROUP_MODES.get(self.mode, "全量")
        if self.mode == "subdirs":
            return f"{text}（{len(self.subdirs)} 个）"
        return text

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "source": list(self.source),
            "target": list(self.target),
            "subdirs": list(self.subdirs),
            "mode": self.mode,
            "in_batch": self.in_batch,
        }
        if self.extra_args is not None:
            data["extra_args"] = list(self.extra_args)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any], notes: list[str] | None = None) -> "Group":
        notes = notes if notes is not None else []
        name = _as_str(data.get("name")) or DEFAULT_GROUP_NAME
        subdirs = _as_subdir_list(data.get("subdirs"), notes)
        mode = _as_str(data.get("mode")).lower()
        if mode not in GROUP_MODES:
            # 没写 mode 时按有没有子目录猜：有子目录就是子目录模式
            mode = "subdirs" if subdirs else "full"
        raw_extra = data.get("extra_args")
        extra = None if raw_extra is None else _as_arg_list(raw_extra, [], notes)
        return cls(
            name=name,
            source=_as_path_list(data.get("source"), "source", notes),
            target=_as_path_list(data.get("target"), "target", notes),
            subdirs=subdirs,
            mode=mode,
            in_batch=bool(data.get("in_batch", True)),
            extra_args=extra,
        )


@dataclass
class Config:
    groups: list[Group] = field(default_factory=lambda: [Group()])
    active: str = DEFAULT_GROUP_NAME
    rclone_path: str = ""
    rclone_config: str = ""
    common_args: list[str] = field(default_factory=lambda: list(DEFAULT_COMMON_ARGS))
    extra_args: list[str] = field(default_factory=list)
    check_space: bool = True
    keep_logs: int = DEFAULT_KEEP_LOGS
    log_level: str = DEFAULT_LOG_LEVEL
    # 执行前确认的分级，见 CONFIRM_LEVELS
    confirm_level: int = DEFAULT_CONFIRM_LEVEL
    # 只存用户改过的项；没写的用 ANSWER_DEFAULTS 里的内置值
    default_answers: dict[str, bool] = field(default_factory=dict)
    version: int = CONFIG_VERSION

    # ---------------- 编组 ----------------
    def group_names(self) -> list[str]:
        return [group.name for group in self.groups]

    def get_group(self, name: str) -> Group | None:
        for group in self.groups:
            if group.name == name:
                return group
        return None

    def active_group(self) -> Group:
        if not self.groups:
            self.groups = [Group()]
        found = self.get_group(self.active)
        if found is not None:
            return found
        self.active = self.groups[0].name
        return self.groups[0]

    def use_group(self, name: str) -> Group:
        group = self.get_group(name)
        if group is None:
            raise ConfigError(f"没有这个编组：{name}")
        self.active = name
        return group

    def add_group(self, group: Group) -> Group:
        base = group.name
        existing = set(self.group_names())
        if base in existing:
            index = 2
            while f"{base}-{index}" in existing:
                index += 1
            group.name = f"{base}-{index}"
        self.groups.append(group)
        return group

    def remove_group(self, name: str) -> bool:
        group = self.get_group(name)
        if group is None:
            return False
        self.groups.remove(group)
        if not self.groups:
            self.groups = [Group()]
        if self.active == name:
            self.active = self.groups[0].name
        return True

    def batch_groups(self) -> list[Group]:
        return [group for group in self.groups if group.in_batch]

    def answer_default(self, key: str) -> bool:
        if key in self.default_answers:
            return self.default_answers[key]
        spec = ANSWER_DEFAULT_MAP.get(key)
        return spec.value if spec is not None else False

    # ---------------- 序列化 ----------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "version": CONFIG_VERSION,
            "active": self.active,
            "groups": [group.to_dict() for group in self.groups],
            "rclone_path": self.rclone_path,
            "rclone_config": self.rclone_config,
            "common_args": list(self.common_args),
            "extra_args": list(self.extra_args),
            "check_space": self.check_space,
            "keep_logs": self.keep_logs,
            "log_level": self.log_level,
            "confirm_level": self.confirm_level,
            "default_answers": dict(self.default_answers),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], notes: list[str] | None = None) -> "Config":
        notes = notes if notes is not None else []
        cfg = cls()
        cfg.rclone_path = _as_str(data.get("rclone_path"))
        cfg.rclone_config = _as_str(data.get("rclone_config"))
        cfg.common_args = _as_arg_list(data.get("common_args"), DEFAULT_COMMON_ARGS, notes)
        cfg.extra_args = _as_arg_list(data.get("extra_args"), [], notes)

        raw_groups = data.get("groups")
        if isinstance(raw_groups, list) and raw_groups:
            groups: list[Group] = []
            seen: set[str] = set()
            for item in raw_groups:
                if not isinstance(item, dict):
                    notes.append("groups 里有一项不是对象，已跳过。")
                    continue
                group = Group.from_dict(item, notes)
                if group.name in seen:
                    index = 2
                    while f"{group.name}-{index}" in seen:
                        index += 1
                    notes.append(f"编组重名，已把后一个改名为 {group.name}-{index}。")
                    group.name = f"{group.name}-{index}"
                seen.add(group.name)
                groups.append(group)
            cfg.groups = groups
        else:
            # v1 配置迁移：原来的 source/target/subdirs 变成一个叫「默认」的编组
            source = _as_path_list(data.get("source"), "source", notes)
            target = _as_path_list(data.get("target"), "target", notes)
            subdirs = _as_subdir_list(data.get("subdirs"), notes)
            if source or target or subdirs:
                cfg.groups = [
                    Group(
                        name=DEFAULT_GROUP_NAME,
                        source=source,
                        target=target,
                        subdirs=subdirs,
                        mode="subdirs" if subdirs else "full",
                    )
                ]
                notes.append("配置已升级为编组结构（v2）：原来的正本/镜像/子目录成了编组「默认」。")
        cfg.active = _as_str(data.get("active")) or cfg.groups[0].name
        if cfg.get_group(cfg.active) is None:
            cfg.active = cfg.groups[0].name

        if "check_space" in data:
            cfg.check_space = bool(data.get("check_space"))
        if "confirm_level" in data:
            try:
                level = int(data.get("confirm_level"))
            except (TypeError, ValueError):
                level = DEFAULT_CONFIRM_LEVEL
            if level in CONFIRM_LEVELS:
                cfg.confirm_level = level
            else:
                notes.append(f"confirm_level 应为 1/2/3，已改用 {DEFAULT_CONFIRM_LEVEL}（严格）。")
        elif "typed_confirm" in data:
            # 兼容 v1.2 的布尔写法：开 = 严格，关 = 标准
            cfg.confirm_level = 3 if data.get("typed_confirm") else 2
        raw_answers = data.get("default_answers")
        if isinstance(raw_answers, dict):
            for key, value in raw_answers.items():
                if key in _DEPRECATED_ANSWER_KEYS:
                    notes.append(f"default_answers 里的 {key} 已废弃（执行前检查不再二次追问），已忽略。")
                    continue
                if key not in ANSWER_DEFAULT_MAP:
                    notes.append(f"default_answers 里有未识别的项：{key}")
                    continue
                cfg.default_answers[key] = bool(value)
        elif raw_answers is not None:
            notes.append("default_answers 应该是一个对象，已忽略。")
        if "keep_logs" in data:
            try:
                cfg.keep_logs = max(1, int(data.get("keep_logs")))
            except (TypeError, ValueError):
                notes.append("keep_logs 不是整数，已使用默认值 30。")
        level = _as_str(data.get("log_level")).upper()
        if level:
            if level in _LOG_LEVELS:
                cfg.log_level = level
            else:
                notes.append(f"log_level 的取值 {level!r} 不支持，已改用 INFO。")

        known = {
            "version",
            "active",
            "groups",
            # v1 的旧字段，迁移时读，写回去时不再出现
            "source",
            "target",
            "subdirs",
            "rclone_path",
            "rclone_config",
            "common_args",
            "extra_args",
            "check_space",
            "keep_logs",
            "log_level",
            "confirm_level",
            "default_answers",
            "typed_confirm",
        }
        unknown = sorted(set(data) - known)
        if unknown:
            notes.append("配置里有未识别的字段（已忽略）：" + "、".join(unknown))
        return cfg


# --------------------------------------------------------------------------
# 字段规整
# --------------------------------------------------------------------------
def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _as_path_list(value: Any, name: str, notes: list[str]) -> list[str]:
    """source/target 允许是字符串或字符串数组。"""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        items = []
        for entry in value:
            text = _as_str(entry)
            if text:
                items.append(text)
        return items
    notes.append(f"{name} 应该是字符串或字符串数组，已忽略。")
    return []


def _split_legacy_list(text: str) -> list[str]:
    """旧格式是空格分隔的一行；如果用户写成了 "含 空格" 也能认出来。"""
    import re

    tokens: list[str] = []
    for match in re.finditer(r'"([^"]*)"|(\S+)', text):
        token = match.group(1) if match.group(1) is not None else match.group(2)
        token = token.strip()
        if token:
            tokens.append(token)
    return tokens


def _as_subdir_list(value: Any, notes: list[str]) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        # 兼容旧格式：一行空格分隔（旧版 bat 的做法，无法表达含空格的目录名）
        return _split_legacy_list(value.replace(",", " "))
    if not isinstance(value, list):
        notes.append("subdirs 应该是字符串数组，已忽略。")
        return []
    result: list[str] = []
    seen: set[str] = set()
    for entry in value:
        text = _as_str(entry).strip().strip("/\\")
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _as_arg_list(value: Any, default: list[str], notes: list[str]) -> list[str]:
    if value is None:
        return list(default)
    if isinstance(value, str):
        return value.split()
    if not isinstance(value, list):
        notes.append("参数列表应该是字符串数组，已使用默认值。")
        return list(default)
    return [_as_str(item) for item in value if _as_str(item)]


def expand_path(value: str) -> str:
    """展开环境变量与 ~，并统一成规范的绝对形式。"""
    text = value.strip().strip('"').strip("'")
    if not text:
        return ""
    text = os.path.expandvars(os.path.expanduser(text))
    try:
        return os.path.normpath(text)
    except (OSError, ValueError):
        return text


# --------------------------------------------------------------------------
# 读写
# --------------------------------------------------------------------------
def load(path: Path) -> tuple[Config, list[str], bool]:
    """读取配置；文件不存在时返回空配置。返回 (配置, 提示信息列表, 是否需要回写)。"""
    notes: list[str] = []
    if not path.exists():
        return Config(), notes, False
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    except UnicodeDecodeError:
        notes.append("配置文件不是 UTF-8 编码，已尝试用本地编码读取。")
        try:
            raw = path.read_text(encoding="mbcs" if os.name == "nt" else "latin-1")
        except OSError as exc:
            raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    if not raw.strip():
        return Config(), notes, False
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        # 坏掉的配置不直接删，改名留档，避免用户手写的内容被无声吞掉
        backup = path.with_name(f"{path.name}.broken-{_timestamp()}")
        try:
            path.replace(backup)
            notes.append(f"配置文件格式错误（{exc}），已改名保留为 {backup.name}，本次使用默认配置。")
        except OSError:
            notes.append(f"配置文件格式错误（{exc}），本次使用默认配置。")
        return Config(), notes, False
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件 {path} 的顶层应该是一个 JSON 对象。")
    cfg = Config.from_dict(data, notes)
    # 旧版本（或还没写过 version 的）配置读进来后需要回写一次
    try:
        needs_save = int(data.get("version", 0)) != CONFIG_VERSION
    except (TypeError, ValueError):
        needs_save = True
    return cfg, notes, needs_save


def save(path: Path, config: Config) -> None:
    """原子写入，避免中途断电留下半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    text = json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n"
    try:
        tmp.write_text(text, encoding="utf-8", errors="replace", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        raise ConfigError(f"无法写入配置文件 {path}：{exc}") from exc


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# --------------------------------------------------------------------------
# 旧版迁移
# --------------------------------------------------------------------------
def _score_text(text: str) -> int:
    """给解码结果打分：中日韩字符加分，希腊/西里尔/拉丁扩展这类乱码特征减分。

    GBK 的中文偶尔也能被当作合法 UTF-8 解开（"图片" → "ͼƬ"），
    所以不能只凭「能否解码」判断，得看解出来像不像正常文本。
    """
    cjk = 0
    suspicious = 0
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF or 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:
            cjk += 1
        elif 0x0080 <= code <= 0x024F:
            suspicious += 1
    return cjk * 2 - suspicious


def _read_text_any(path: Path) -> str:
    """旧配置文件的编码是未知的（旧 bat 写出来通常是 GBK），按得分挑最像的那个。"""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if not data:
        return ""
    import locale

    encodings = ["utf-8-sig", locale.getpreferredencoding(False), "gbk", "latin-1"]
    best: str | None = None
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        if best is None or _score_text(text) > _score_text(best):
            best = text
    if best is None:
        return data.decode("utf-8", errors="replace")
    return best


def migrate_legacy(script_dir: Path) -> Config | None:
    """把旧版 bat 的 txt 配置转成 config.json。

    只在 config.json 不存在、且旧文件存在时动手；旧文件改名为 *.legacy 保留，不删除。
    """
    legacy_path = script_dir / LEGACY_PATH_FILE
    legacy_subdir = script_dir / LEGACY_SUBDIR_FILE
    if not legacy_path.exists() and not legacy_subdir.exists():
        return None

    config = Config()
    notes: list[str] = []
    group = Group(name=DEFAULT_GROUP_NAME)

    if legacy_path.exists():
        for line in _read_text_any(legacy_path).splitlines():
            line = line.strip()
            if not line or "=" not in line or line.startswith("::"):
                continue
            key, _, value = line.partition("=")
            key = key.strip().upper()
            value = value.strip().strip('"')
            if not value:
                continue
            if key == "SOURCE":
                group.source = [value]
            elif key == "TARGET":
                group.target = [value]

    if legacy_subdir.exists():
        text = _read_text_any(legacy_subdir).strip()
        if text:
            raw_items = _split_legacy_list(text.replace(",", " "))
            group.subdirs = _as_subdir_list(raw_items, notes)
            if len(group.subdirs) != len(raw_items):
                notes.append("旧子目录列表里有重复或空白项，已去重。")

    group.mode = "subdirs" if group.subdirs else "full"
    config.groups = [group]
    config.active = group.name

    # 旧文件改名保留，同时把原始旧格式备份一份，方便用户对照
    for old in (legacy_path, legacy_subdir):
        if old.exists():
            backup = old.with_name(old.name + ".legacy")
            try:
                if backup.exists():
                    backup.unlink()
                old.replace(backup)
            except OSError:
                pass

    save(script_dir / CONFIG_FILENAME, config)
    for note in notes:
        print(f"[!] {note}", file=sys.stderr)
    return config


def default_config_path(script_dir: Path) -> Path:
    """优先放在脚本同目录（便携）；目录不可写时退到用户目录。"""
    candidate = script_dir / CONFIG_FILENAME
    from .fsutil import is_dir_writable  # 延迟导入避免循环依赖

    if candidate.exists() or is_dir_writable(script_dir):
        return candidate
    fallback = Path(os.environ.get("APPDATA", str(Path.home()))) / "ColdLocker"
    return fallback / CONFIG_FILENAME
