@echo off
chcp 65001 >nul
cd /d "%~dp0"
for /f "delims=" %%i in ('python -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))"') do set "PYW=%%i"
if not exist "%PYW%" set "PYW=pythonw"
start "" "%PYW%" main.py
