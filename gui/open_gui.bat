@echo off
rem Start AI History Hub viewer GUI and open it in the default browser. Press Ctrl+C to stop.
chcp 65001 >nul
python "%~dp0server.py" %*
pause
