@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 冷柜 ColdLocker - 打包单文件 exe

rem ============================================================
rem  打一个单文件 exe，产物只有：本目录下的 coldlocker.exe
rem  中间产物（build\、*.spec）打包完自动删掉
rem
rem  需要：Python 3.10 - 3.13（PyInstaller 对最新版 Python 支持会滞后）
rem ============================================================

set "HERE=%~dp0"
if "%HERE:~-1%"=="\" set "HERE=%HERE:~0,-1%"

echo ============================================================
echo   冷柜 ColdLocker - 打包单文件 exe
echo ============================================================
echo.

rem ---- 1. 找 Python ----
set "PY="
python -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
    py -3 -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY=py -3"
)
if not defined PY goto :no_python

rem ---- 2. 准备 PyInstaller ----
%PY% -m pip show pyinstaller >nul 2>nul
if errorlevel 1 (
    echo [1/2] 没找到 PyInstaller，正在安装...
    %PY% -m pip install --upgrade pyinstaller
    if errorlevel 1 goto :pip_failed
) else (
    echo [1/2] PyInstaller 已就绪。
)

rem ---- 3. 打包 ----
echo [2/2] 开始打包，可能要一两分钟...
if not exist "%HERE%\build" mkdir "%HERE%\build"
%PY% -m PyInstaller --noconfirm --clean --onefile --console ^
    --name coldlocker ^
    --distpath "%HERE%" ^
    --workpath "%HERE%\build" ^
    --specpath "%HERE%\build" ^
    --collect-submodules rtool ^
    --exclude-module tkinter ^
    --exclude-module unittest ^
    --exclude-module pydoc ^
    --exclude-module doctest ^
    "%HERE%\main.py"
if errorlevel 1 goto :build_failed

rem ---- 4. 清掉中间产物，只留 exe ----
if exist "%HERE%\build" rmdir /s /q "%HERE%\build"
if exist "%HERE%\dist" rmdir /s /q "%HERE%\dist"

echo.
echo ============================================================
echo   完成：%HERE%\coldlocker.exe
echo.
echo   这个 exe 可以单独拷走，双击就能用，不需要装 Python。
echo   rclone 仍然从 exe 旁边的 rclone\ 里找，或者在系统 PATH 里。
echo   目录里除了新生成的 coldlocker.exe，没有别的东西。
echo ============================================================
echo.
pause
exit /b 0

:no_python
echo.
echo [错误] 没有找到 Python 3.10 或更新的版本。
echo 去 https://www.python.org/downloads/ 装一个，记得勾选 "Add python.exe to PATH"。
pause
exit /b 1

:pip_failed
echo.
echo [错误] 装不上 PyInstaller。
echo 可以手动试一次：%PY% -m pip install pyinstaller
echo 如果没网，就先自己把 wheel 下好再装。
pause
exit /b 1

:build_failed
echo.
echo [错误] 打包失败，看上面的报错。
echo 也可以手动试：%PY% -m PyInstaller -F -n coldlocker main.py
echo 如果提示 "PyInstaller does not support Python 3.xx"，换成 Python 3.10 - 3.13 再打包。
pause
exit /b 1
