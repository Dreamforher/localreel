@echo off
setlocal
cd /d "%~dp0"
set "EXE=src-tauri\target\release\rasbora-desktop.exe"
if exist "%EXE%" goto launch
set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"
cd src-tauri
cargo build --release
if errorlevel 1 (
  pause
  exit /b 1
)
cd ..
:launch
start "" "%EXE%"
