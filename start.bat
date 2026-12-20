@echo off
setlocal DisableDelayedExpansion
title eNSP Workbench
pushd "%~dp0" || exit /b 1

set "ENSP_PYTHON=runtime\python.exe"
if not exist "%ENSP_PYTHON%" set "ENSP_PYTHON=venv\Scripts\python.exe"
if not exist "%ENSP_PYTHON%" set "ENSP_PYTHON=python"

"%ENSP_PYTHON%" -B -X utf8 -u launch.py
set "ENSP_LAUNCH_EXIT=%ERRORLEVEL%"
popd
if not "%ENSP_LAUNCH_EXIT%"=="0" pause
exit /b %ENSP_LAUNCH_EXIT%
