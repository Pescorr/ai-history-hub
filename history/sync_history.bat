@echo off
rem Incrementally sync AI tool conversation logs into history/history.db (read-only on source logs).
chcp 65001 >nul
python "%~dp0history_store.py" %*
pause
