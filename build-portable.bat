@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
if not exist "runtime\python.exe" (
    echo Missing runtime. See README.md for build instructions.
    popd
    pause
    exit /b 1
)
"runtime\python.exe" -B -X utf8 "tools\pack_portable.py"
set "BUILD_EXIT=%ERRORLEVEL%"
popd
if not defined ENSP_NO_PAUSE pause
exit /b %BUILD_EXIT%
