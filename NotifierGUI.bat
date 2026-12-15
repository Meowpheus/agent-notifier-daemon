@echo off
rem Double-click launcher for the Agent Notifier GUI.
rem Uses pythonw.exe (no console window) and passes any arguments through.
setlocal
cd /d "%~dp0"

if not exist "tools\notifier_gui.py" (
  echo Cannot find tools\notifier_gui.py
  echo Run this file from the repository root.
  pause
  exit /b 1
)

rem Keep diagnostics visible when asked for them.
if /i "%~1"=="--check" goto console
if /i "%~1"=="--self-test" goto console

where pythonw >nul 2>nul
if not errorlevel 1 (
  start "" pythonw "tools\notifier_gui.py" %*
  exit /b 0
)

where pyw >nul 2>nul
if not errorlevel 1 (
  start "" pyw -3 "tools\notifier_gui.py" %*
  exit /b 0
)

:console
where python >nul 2>nul
if not errorlevel 1 (
  python "tools\notifier_gui.py" %*
  exit /b %errorlevel%
)

echo Python was not found in PATH.
echo Install Python 3.10+ or add it to PATH, then try again.
pause
exit /b 1
