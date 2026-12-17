@echo off
start "" /b "%~dp0python\pythonw.exe" "%~dp0app\updater.py" --quiet
start "" "%~dp0python\pythonw.exe" "%~dp0app\tool_gui.py"
