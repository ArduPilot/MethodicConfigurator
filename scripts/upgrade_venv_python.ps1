#!/usr/bin/env pwsh

# Upgrade the repository's existing virtual environment to its pinned Python patch on Windows.
#
# This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator
#
# SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>
# SPDX-License-Identifier: GPL-3.0-or-later

$ErrorActionPreference = 'Stop'

if ($env:OS -ne 'Windows_NT') {
    throw 'This script requires Windows.'
}

# When Renovate updates the Python pin, verify that the minimum uv release can install it.
$PythonVersion = '3.15.3'
$MinimumUvVersion = [version]'0.13.15'

$RepositoryRoot = Split-Path -Parent $PSScriptRoot
$VenvPath = Join-Path $RepositoryRoot '.venv'
$VenvPython = Join-Path $VenvPath 'Scripts/python.exe'
$UvCachePath = Join-Path $env:TEMP 'amc-uv-cache'

function Get-UvVersion {
    $VersionOutput = (& uv --version | Out-String).Trim()
    if ($VersionOutput -notmatch '^uv (?<version>\d+\.\d+\.\d+)') {
        throw "Could not read the installed uv version from: $VersionOutput"
    }
    return [version]$Matches.version
}

function Get-DistributionSnapshot([string]$PythonPath) {
    $Snapshot = @(& $PythonPath -c "import importlib.metadata as m; print('\n'.join(sorted(str(d.metadata.get('Name', '')) + '==' + d.version for d in m.distributions())))")
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect installed packages with $PythonPath"
    }
    return ($Snapshot -join "`n")
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'uv is not available on PATH. Install uv, then rerun this script.'
}
if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw "The existing virtual environment was not found at $VenvPath"
}

$CurrentPythonVersion = (& $VenvPython -c "import sys; print('{}.{}.{}'.format(*sys.version_info[:3]))" | Out-String).Trim()
if ($LASTEXITCODE -ne 0) {
    throw "Could not read the Python version from $VenvPython"
}
if ($CurrentPythonVersion -eq $PythonVersion) {
    Write-Host ".venv already uses Python $PythonVersion; no upgrade is needed."
    exit 0
}
if (([version]$CurrentPythonVersion).ToString(2) -ne ([version]$PythonVersion).ToString(2)) {
    throw ".venv uses Python $CurrentPythonVersion. Recreate it with Python $PythonVersion to change major or minor versions."
}

$VenvConfig = Get-Content -LiteralPath (Join-Path $VenvPath 'pyvenv.cfg') -Raw
if ($VenvConfig -match '(?im)^[ \t]*include-system-site-packages[ \t]*=[ \t]*true[ \t]*\r?$') {
    throw '.venv uses --system-site-packages. Recreate it with the target Python version and the same option.'
}

$InstalledUvVersion = Get-UvVersion
if ($InstalledUvVersion -lt $MinimumUvVersion) {
    Write-Host "Updating uv from $InstalledUvVersion to satisfy the repository minimum $MinimumUvVersion..."
    & uv self update
    if ($LASTEXITCODE -ne 0) {
        throw 'uv self update failed. If you installed uv with pip, run python -m pip install --upgrade uv, then rerun this script.'
    }
    $InstalledUvVersion = Get-UvVersion
    if ($InstalledUvVersion -lt $MinimumUvVersion) {
        throw "uv $InstalledUvVersion is still older than the required $MinimumUvVersion."
    }
}

$Before = Get-DistributionSnapshot $VenvPython
Write-Host "Installing uv-managed Python $PythonVersion..."
& uv --no-config --cache-dir $UvCachePath python install $PythonVersion
if ($LASTEXITCODE -ne 0) {
    throw "uv could not install Python $PythonVersion."
}

$NewPython = (& uv --no-config --cache-dir $UvCachePath python find $PythonVersion --managed-python | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $NewPython)) {
    throw "Could not find the uv-managed Python $PythonVersion executable."
}

Write-Host "Upgrading $VenvPath in place..."
& $NewPython -m venv --upgrade --without-pip $VenvPath
if ($LASTEXITCODE -ne 0) {
    throw 'Python failed to upgrade the existing virtual environment.'
}

$ActualPythonVersion = (& $VenvPython --version | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $ActualPythonVersion -ne "Python $PythonVersion") {
    throw "Expected Python $PythonVersion in .venv, got: $ActualPythonVersion"
}

$After = Get-DistributionSnapshot $VenvPython
if ($Before -cne $After) {
    throw 'The interpreter was upgraded, but the installed distribution list changed. Recreate .venv and reinstall the project dependencies.'
}

$DistributionCount = @($After -split "`n" | Where-Object { $_ }).Count
Write-Host "Updated .venv to Python $PythonVersion; preserved all $DistributionCount installed distributions."
