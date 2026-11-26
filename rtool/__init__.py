"""冷柜 ColdLocker —— 把正本原样冻进移动硬盘。

模块划分：
    ui        控制台输入输出（UTF-8 编码、颜色、菜单助手）
    config    配置文件读写、默认答案、旧版 txt 配置迁移
    locate    查找 rclone 可执行文件、rclone.conf、正本/镜像路径
    fsutil    文件系统小工具（体积统计、剩余空间、路径比较）
    runner    构造并执行 rclone 命令，写日志、解析统计
    preflight 执行前的路径与空间检查
    updater   rclone 自更新（优先用官方 selfupdate，失败时手动下载）
    app       菜单、业务流程与命令行入口
"""

__all__ = ["APP_NAME", "APP_TAGLINE", "APP_VERSION"]

APP_NAME = "冷柜 ColdLocker"
APP_TAGLINE = "把正本原样冻进移动硬盘"
APP_VERSION = "2.1.0"
