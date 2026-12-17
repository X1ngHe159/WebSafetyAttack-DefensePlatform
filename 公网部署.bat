@echo off
setlocal
chcp 65001 >nul 2>nul
title RangeLab Public Deploy
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0_launcher\deploy_public.ps1" %*
echo.
pause
endlocal
