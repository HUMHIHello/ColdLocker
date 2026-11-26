@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

rem ============================================================
rem  冷柜 ColdLocker —— 启动器
rem  优先用打包好的 exe，其次用同目录的便携 Python，
rem  最后才用系统里的 Python。
rem ============================================================

set "PYTHONUTF8=1"

rem ---- 1. 打包好的单文件 exe ----
if exist "%~dp0coldlocker.exe" (
    "%~dp0coldlocker.exe" %*
    goto :finish
)
rem 旧名字（v1.4 之前打包的）也认
if exist "%~dp0rclone-coldbackup.exe" (
    "%~dp0rclone-coldbackup.exe" %*
    goto :finish
)

rem ---- 2. 同目录的便携 Python（Python embeddable package）----
if exist "%~dp0python\python.exe" (
    "%~dp0python\python.exe" "%~dp0main.py" %*
    goto :finish
)

rem ---- 3. 系统 Python ----
where python >nul 2>nul
if not errorlevel 1 (
    python "%~dp0main.py" %*
    goto :finish
)

where py >nul 2>nul
if not errorlevel 1 (
    py -3 "%~dp0main.py" %*
    goto :finish
)

echo.
echo   [x] 没有找到可用的运行环境。
echo.
echo   请三选一：
echo     1) 运行 build_exe.bat 打包出 coldlocker.exe
echo     2) 把 Portable Python 解压到本目录的 python\ 文件夹
echo     3) 安装 Python 3.10+ 并勾选 "Add python.exe to PATH"
echo.
echo   下载地址：https://www.python.org/downloads/windows/
echo   Portable 版本选 "Windows embeddable package (64-bit)"
echo.

:finish
rem 双击启动时（没有参数）停一下，免得窗口一闪就没了
if "%~1"=="" pause
endlocal
