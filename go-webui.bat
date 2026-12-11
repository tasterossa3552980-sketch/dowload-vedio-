@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==============================================================
echo Video Link Downloader (YouTube / Bilibili / X / Instagram)
echo Press any key to Start WebUI
echo ==============================================================
echo.

echo [Setup] Checking for yt-dlp updates ...
python -m pip install --upgrade yt-dlp
if errorlevel 1 echo [Warning] Update failed. Trying the installed version.

python -m pip show gradio >nul 2>&1
if errorlevel 1 echo [Setup] Installing gradio ...
if errorlevel 1 python -m pip install -U gradio

python -m pip show yt-dlp-ejs >nul 2>&1
if errorlevel 1 echo [Setup] Installing yt-dlp-ejs ...
if errorlevel 1 python -m pip install -U yt-dlp-ejs

where node >nul 2>&1
if errorlevel 1 echo [Tip] Node.js not found - some YouTube videos may fail to parse.
if errorlevel 1 echo [Tip] Install Node.js from https://nodejs.org/

python webui.py

pause
