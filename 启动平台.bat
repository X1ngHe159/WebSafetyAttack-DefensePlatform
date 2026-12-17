@echo off
setlocal
chcp 65001 >nul 2>nul
title RangeLab Launcher
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0_launcher\launch.ps1" %*
endlocal
