@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

rem ============================================================
rem  用 PyInstaller 把冷柜 ColdLocker 打包成单个 exe
rem  产物：dist\coldlocker.exe
rem
rem  提示：
rem   * PyInstaller 对新版 Python 的支持通常滞后一两年。如果下面报错
rem     "PyInstaller does not support Python 3.xx"，换成 Python 3.10 - 3.13 再打包。
rem   * 嫌杀毒软件误报 / 启动慢，可以把 --onefile 改成 --onedir，
rem     把 dist\coldlocker\ 整个文件夹拷走即可。
rem ============================================================

where python >nul 2>nul
if errorlevel 1 (
    echo   [x] 没有找到 python，请先安装 Python 3.10+ 并加入 PATH。
    pause
    exit /b 1
)

echo   [i] 安装 / 升级 PyInstaller ...
python -m pip install --upgrade pyinstaller
if errorlevel 1 (
    echo   [x] PyInstaller 安装失败，请检查网络或 pip 配置。
    pause
    exit /b 1
)

echo.
echo   [i] 开始打包 ...
python -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --console ^
    --name coldlocker ^
    --exclude-module tkinter ^
    --exclude-module unittest ^
    --exclude-module pydoc ^
    --exclude-module doctest ^
    main.py

if errorlevel 1 (
    echo.
    echo   [x] 打包失败，请检查上面的错误信息。
    pause
    exit /b 1
)

echo.
echo   [+] 打包完成：dist\coldlocker.exe
echo   [i] 把这个 exe 和 rclone.exe 放在同一个文件夹里就能用了。
echo   [i] 也可以直接双击 exe，第一次运行会引导输入正本 / 镜像路径。
echo.
pause
