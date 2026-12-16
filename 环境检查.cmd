@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "AT_CP="
for /f "tokens=2 delims=:" %%C in ('%SystemRoot%\System32\chcp.com') do set "AT_CP=%%C"
"%SystemRoot%\System32\chcp.com" 65001 >nul
set "AT_NOP=[未找到 Python] 请安装带有 Tcl/Tk 的 Python 3.9 或更高版本的 Python 3。"
set "AT_PATH=安装时勾选 Add Python to PATH，或将实际的 Python 安装目录加入 PATH，再重新检查。"
set "AT_VERSION=[版本过低] 请将 Python 升级至 3.9 或更高版本的 Python 3，并确保已加入 PATH。"
set "AT_TK=[Tkinter 不可用] Python 已找到，但无法初始化 Tkinter 图形界面。"
set "AT_REPAIR=请在 Python 安装程序中选择 Modify，勾选 Tcl/Tk and IDLE 后修复安装。"
set "AT_SESSION=请在正常的 Windows 桌面会话中重新检查。"
set "AT_READY=[检查通过] Python 和 Tkinter 已就绪。请双击启动程序.cmd 打开 AutoTyper。"
set "AT_PAUSE=按任意键关闭此窗口。"

set "AT_OK="
set "AT_OLD="
set "AT_TK_MISSING="
set "AT_ARG="
set "AT_EXE="
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYLAUNCHER_ALWAYS_INSTALL="
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"

rem Search PATH only. Skip Microsoft Store aliases and never request installation.
for %%N in (python.exe py.exe) do (
    for /f "delims=" %%P in ('%SystemRoot%\System32\where.exe $PATH:%%N 2^>nul') do (
        if /i not "%%~dpP"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" if /i not "%%~dpP"=="%USERPROFILE%\AppData\Local\Microsoft\WindowsApps\" (
            set "AT_EXE=%%P"
            if /i "%%N"=="py.exe" set "AT_ARG=-3"
            call :probe
            if defined AT_OK goto ready
        )
    )
)
if defined AT_TK_MISSING goto missingtk
if defined AT_OLD goto old
echo %AT_NOP%
echo %AT_PATH%
goto failed

:old
echo %AT_VERSION%
goto failed

:missingtk
echo %AT_TK%
echo %AT_REPAIR%
echo %AT_SESSION%
:failed
set "AT_RESULT=1"
goto finish

:ready
set "AT_RESULT=0"
if /i "%~1"=="--for-launch" goto finish
echo %AT_READY%
:finish
if /i "%~1"=="--for-launch" goto return
echo %AT_PAUSE%
pause >nul
:return
if defined AT_CP "%SystemRoot%\System32\chcp.com" %AT_CP% >nul
if /i not "%~1"=="--for-launch" exit /b %AT_RESULT%
if not defined AT_OK exit /b 1
endlocal & set "AT_EXE=%AT_EXE%" & set "AT_ARG=%AT_ARG%" & exit /b 0

:probe
"%AT_EXE%" %AT_ARG% -I -B -S -c "import sys;sys.exit(0 if (3,9) <= sys.version_info[:2] < (4,0) else 11)" >nul 2>&1
set "AT_VERSION_RC=%errorlevel%"
if "%AT_VERSION_RC%"=="11" set "AT_OLD=1"
if not "%AT_VERSION_RC%"=="0" exit /b 1
"%AT_EXE%" %AT_ARG% -I -B -S -c "import sys,tkinter as tk;from tkinter import ttk;w=tk.Tk();w.withdraw();ttk.Style(w);print('Python',sys.version.split()[0],' / Tk',w.tk.call('info','patchlevel'));w.destroy()" 2>nul
if not "%errorlevel%"=="0" (
    set "AT_TK_MISSING=1"
    exit /b 1
)
set "AT_OK=1"
exit /b 0
