@echo off
rem RJ Download GUI - development helper (Windows).
rem Typical users don't need this - they download the app from GitHub Releases.
cd /d "%~dp0"
uv run --python 3.12 --with flet --with radiojavanapi --with requests --with curl_cffi app.py
if errorlevel 1 pause