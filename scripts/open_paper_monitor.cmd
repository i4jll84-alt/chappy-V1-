@echo off
start "" /D "%~dp0.." "%~dp0..\.venv\Scripts\pythonw.exe" -B -X utf8 -m trading_system.paper_monitor
