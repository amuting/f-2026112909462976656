@echo off
cd /d "%~dp0"
where pyw >nul 2>&1 && (
  start "" pyw -3 find_duplicate_images.py
  exit /b 0
)
where pythonw >nul 2>&1 && (
  start "" pythonw find_duplicate_images.py
  exit /b 0
)
echo Python was not found. Install Python 3 and try again.
pause
