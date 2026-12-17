@echo off
REM One-time setup: copy shared runtime files from SfEmailTool.
set SRC=%~dp0..\SfEmailTool
set DST=%~dp0
xcopy /E /I /Y "%SRC%\python" "%DST%python"
copy /Y "%SRC%\app\scraper.py"            "%DST%app\"
copy /Y "%SRC%\app\sf_email.py"          "%DST%app\"
copy /Y "%SRC%\app\sf_login.py"          "%DST%app\"
copy /Y "%SRC%\app\enphase_session.json"   "%DST%app\" 2>nul
copy /Y "%SRC%\app\salesforce_session.json" "%DST%app\" 2>nul
echo Done. Now run SiteEmail.bat
pause
