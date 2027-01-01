@echo off
setlocal
cd /d "%~dp0\..\.."
uv run --no-sync python -B tools\workstation\workstation.py %*
