@echo off
cd /d "%~dp0"
for %%V in (3.13 3.12 3.11) do (
  py -%%V -c "import sys" >nul 2>&1 && (
    py -%%V -X utf8 -B config\studio_app.py
    goto end
  )
)
python -c "import sys;sys.exit(not ((3,11)<=sys.version_info[:2]<=(3,13)))" >nul 2>&1 && (
  python -X utf8 -B config\studio_app.py
  goto end
)
echo Install 64-bit Python 3.13 from python.org and double-click again.
pause
exit /b 1
:end
if errorlevel 1 pause
