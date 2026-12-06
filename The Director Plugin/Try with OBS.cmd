@echo off
setlocal
set "OBS_PLUGINS_PATH=%~dp0dist"
set "obsbin=%ProgramFiles%\obs-studio\bin\64bit"
if not exist "%OBS_PLUGINS_PATH%\the-director\data\engine\director-engine.exe" (
  echo Could not find the built plugin in this project's dist folder.
  pause
  exit /b 1
)
if not exist "%obsbin%\obs64.exe" (
  echo OBS is installed in a different location. See README.md for the ZIP installation.
  pause
  exit /b 1
)
tasklist /fi "IMAGENAME eq obs64.exe" /nh | find /i "obs64.exe" >nul
if not errorlevel 1 (
  echo Close OBS when you are ready to test, then run this shortcut again.
  pause
  exit /b 1
)
start "" /d "%obsbin%" "%obsbin%\obs64.exe"
