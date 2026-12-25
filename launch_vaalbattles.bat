@echo off
setlocal
set "APP_DIR=%~dp0"
set "VA_PY=%LOCALAPPDATA%\VaalAuras\venv\Scripts\pythonw.exe"
if exist "%VA_PY%" (
    start "" "%VA_PY%" "%APP_DIR%vb_source\vb_battles.py" %*
    exit /b 0
)
set "VA_PY_CLI=%LOCALAPPDATA%\VaalAuras\venv\Scripts\python.exe"
if exist "%VA_PY_CLI%" (
    start "" "%VA_PY_CLI%" "%APP_DIR%vb_source\vb_battles.py" %*
    exit /b 0
)
python "%APP_DIR%vb_source\vb_battles.py" %*
