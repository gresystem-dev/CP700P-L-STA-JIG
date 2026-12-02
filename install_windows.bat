@echo off
rem Double-click to install or update the factory jig on a Windows PC (README.md).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_windows.ps1" %*
pause
