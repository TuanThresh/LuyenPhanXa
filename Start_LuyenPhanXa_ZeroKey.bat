@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start_LuyenPhanXa_ZeroKey.ps1" %*
if errorlevel 1 pause
