@echo off
rem Freefall on the OpenCode Go subscription, with the key DeepSeek Harness stores.
set "PYTHONUTF8=1"
"%~dp0.venv\Scripts\python.exe" "%~dp0scripts\freefall_go.py" %*
