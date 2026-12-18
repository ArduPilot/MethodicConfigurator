@echo off
rem SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>
rem
rem SPDX-License-Identifier: GPL-3.0-or-later
setlocal enabledelayedexpansion

:: Check for admin privileges
net session >nul 2>&1
if %errorLevel% neq 0 (
    echo Please run as administrator
    pause
    exit /b 1
)

:: Set download URL and temp file
set "GETTEXT_RELEASE=v0.26-v1.17"
for /f "tokens=1,2 delims=-v" %%G in ("%GETTEXT_RELEASE%") do (
    set "URL=https://github.com/mlocati/gettext-iconv-windows/releases/download/%GETTEXT_RELEASE%/gettext%%G-iconv%%H-shared-64.exe"
)
set "OUTFILE=%TEMP%\gettext-tools-windows-x64.exe"

:: Download installer
echo Downloading GNU gettext tools...
bitsadmin /transfer "GetTextDownload" "%URL%" "%OUTFILE%" >nul
if not exist "%OUTFILE%" (
    echo Download failed
    pause
    exit /b 1
)

:: Run installer silently
echo Installing...
start /wait "" "%OUTFILE%" /SILENT
if %errorLevel% neq 0 (
    echo Installation failed
    pause
    exit /b 1
)

:: Verify installation
echo Verifying installation...
msgfmt --version
if %errorLevel% neq 0 (
    echo Verification failed
    pause
    exit /b 1
)

echo Installation completed successfully
pause
