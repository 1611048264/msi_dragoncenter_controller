@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    exit /b
)

:: Prefer pyw/py launcher (avoids broken Microsoft Store WindowsApps python.exe stub)
where pyw >nul 2>&1
if %errorlevel% equ 0 (
    pyw -3 -c "import sys" >nul 2>&1
    if %errorlevel% equ 0 (
        start "" pyw -3 "%~dp0app.py" %*
        exit /b 0
    )
)

for /f "delims=" %%P in ('where pythonw 2^>nul') do (
    echo %%P | findstr /I "WindowsApps" >nul
    if errorlevel 1 (
        start "" "%%P" "%~dp0app.py" %*
        exit /b 0
    )
)

where py >nul 2>&1
if %errorlevel% equ 0 (
    py -3 -c "import sys" >nul 2>&1
    if %errorlevel% equ 0 (
        start "" py -3 "%~dp0app.py" %*
        exit /b 0
    )
)

for /f "delims=" %%P in ('where python 2^>nul') do (
    echo %%P | findstr /I "WindowsApps" >nul
    if errorlevel 1 (
        "%%P" "%~dp0app.py" %*
        exit /b %errorlevel%
    )
)

echo [错误] 未检测到可用的 Python 3 运行环境，请先安装 Python 3（勾选 py launcher 或加入 PATH）。
pause
exit /b 1
