@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-public.ps1" %*
if errorlevel 1 pause
