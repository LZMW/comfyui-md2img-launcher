@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0"

rem ---- this bat and md2img_launcher.py must sit in the same folder ----
set "LAUNCHER=%~dp0md2img_launcher.py"
if not exist "%LAUNCHER%" (
  echo [ERROR] md2img_launcher.py not found next to this .bat
  echo         Expected: %LAUNCHER%
  echo         Keep both files in the same folder.
  popd
  pause
  exit /b 1
)

rem ---- pick a python: ComfyUI venv first, then launcher ----
set "PYTHONUTF8=1"
set "PY=L:\Comfy-Desktop\ComfyUI-Installs\ComfyUI\ComfyUI\.venv\Scripts\python.exe"
if not exist "%PY%" (
  where py >nul 2>nul
  if not errorlevel 1 (set "PY=py -3") else (set "PY=python")
)

%PY% "%LAUNCHER%" %*
echo.
popd
pause