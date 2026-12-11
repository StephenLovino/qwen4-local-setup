@echo off
title Qwen4 speed dashboard
rem Live NInfer speeds + GPU temperature in your browser (http://127.0.0.1:8099). Reads only. Close this window to stop.
python "%~dp0speed-dashboard.py"
if errorlevel 1 echo Python 3.9+ is needed: https://www.python.org/downloads/
pause
