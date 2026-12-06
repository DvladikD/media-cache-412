@echo off
cd /d "%~dp0.."
python -X utf8 tools\panel.py %*
