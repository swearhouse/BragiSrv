@echo off
REM Double-clickable launcher for testing BragiSrv locally on Windows.
REM Passes through any arguments, e.g.: start-local.bat -MusicDir "D:\test-music" -Port 8081
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-local.ps1" %*
if errorlevel 1 pause
