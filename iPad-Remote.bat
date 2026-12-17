@echo off
setlocal
set "BASE=%~dp0"
set "VENV_PYW=%BASE%IceScreenTouch\poc\poc2-ble-hid\.venv\Scripts\pythonw.exe"
if exist "%VENV_PYW%" (
    start "" "%VENV_PYW%" -X utf8 "%BASE%app\main.py" %*
) else (
    start "" pythonw.exe -X utf8 "%BASE%app\main.py" %*
)
