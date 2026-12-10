@echo off
setlocal
cd /d "%~dp0"
set "RANGE_PY=.venv\Scripts\python.exe"
if exist "%RANGE_PY%" goto dependencies
where python >nul 2>nul
if errorlevel 1 goto launcher
python -m venv .venv
if not errorlevel 1 goto dependencies
:launcher
where py >nul 2>nul
if errorlevel 1 goto need_python
py -3 -m venv .venv
if errorlevel 1 goto failed
:dependencies
"%RANGE_PY%" -c "from importlib.metadata import version; v=version('flask').split('.'); assert int(v[0]) == 3 and int(v[1]) >= 1" >nul 2>nul
if not errorlevel 1 goto run
"%RANGE_PY%" -m pip install -r requirements.txt
if errorlevel 1 goto failed
:run
if not defined PORT set "PORT=5000"
echo RangeLab - Open http://127.0.0.1:%PORT%/ in your browser.
echo Keep this window open while using RangeLab. Press Ctrl+C to stop.
"%RANGE_PY%" app.py
if errorlevel 1 goto failed
exit /b 0
:need_python
echo Please install Python 3.10 or newer with the Python launcher or PATH option.
:failed
echo RangeLab could not start. Check the error message above.
pause
exit /b 1
