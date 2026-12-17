@echo off
setlocal
chcp 65001 >nul 2>nul
title RangeLab Stop Public Deploy
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0_launcher\stop_public.ps1" %*
echo.
pause
endlocal
