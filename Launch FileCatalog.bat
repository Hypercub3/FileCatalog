@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "main.py" %*
    exit /b 0
)

where pyw >nul 2>nul
if %ERRORLEVEL% equ 0 (
    start "" pyw -3 "main.py" %*
    exit /b 0
)

where pythonw >nul 2>nul
if %ERRORLEVEL% equ 0 (
    start "" pythonw "main.py" %*
    exit /b 0
)

echo Could not find .venv\Scripts\pythonw.exe or pythonw on PATH in "%~dp0".
pause
exit /b 1
