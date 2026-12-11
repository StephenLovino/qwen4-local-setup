@echo off
title Qwen4 speed dashboard - example data
rem Opens the dashboard with the repo author's real numbers (read-only) on http://127.0.0.1:8097.
rem Runs beside your own dashboard (8099) and never changes your data. Close this window to stop.
python "%~dp0speed-dashboard.py" --demo
if errorlevel 1 echo Python 3.9+ is needed: https://www.python.org/downloads/
pause
