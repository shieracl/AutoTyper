@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "AT_CP="
for /f "tokens=2 delims=:" %%C in ('%SystemRoot%\System32\chcp.com') do set "AT_CP=%%C"
"%SystemRoot%\System32\chcp.com" 65001 >nul
set "AT_CHECK=环境检查.cmd"
set "AT_FILES=[文件不全] 请将压缩包完整解压，确保 main.py 和环境检查.cmd 与本文件在同一目录。"
set "AT_EXIT=[启动提示] 程序已异常退出，请检查上方提示及使用说明。退出码为"
set "AT_FOLDER=[无法启动] 请将整个压缩包解压到可访问的本地文件夹，再双击启动程序.cmd。"
set "AT_PAUSE=按任意键关闭此窗口。"

set "AT_RC=1"
pushd "%~dp0" >nul 2>&1
if errorlevel 1 goto nofolder
if not exist ".\%AT_CHECK%" goto incomplete
if not exist ".\main.py" goto incomplete

set "AT_EXE="
set "AT_ARG="
call ".\%AT_CHECK%" --for-launch
if errorlevel 1 goto failed
if not defined AT_EXE goto failed
"%AT_EXE%" %AT_ARG% -I -B -S "%~dp0main.py"
set "AT_RC=%errorlevel%"
if "%AT_RC%"=="0" goto done
echo %AT_EXIT% %AT_RC%
goto failed

:incomplete
echo %AT_FILES%
:failed
popd
goto wait

:nofolder
echo %AT_FOLDER%
:wait
echo %AT_PAUSE%
pause >nul
goto finish

:done
popd
:finish
if defined AT_CP "%SystemRoot%\System32\chcp.com" %AT_CP% >nul
exit /b %AT_RC%
