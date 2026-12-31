# OpenBox native host launcher for Windows.
#
# Runs the WebView2 host, which spawns the Python web server and renders the
# one UI in a native window. Mirrors openbox-native.sh: the same share-dir
# resolution, the OPENBOX_NATIVE_HOST / OPENBOX_PYTHON overrides, and the same
# fallback to the web app when the native host is missing or fails.
# Windows PowerShell 5.1 compatible (no PowerShell 7-only syntax).

[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $Arguments = @()
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Resolve-ShareDirectory {
    $candidates = @()
    if ($env:OPENBOX_SHARE) { $candidates += $env:OPENBOX_SHARE }
    $candidates += $PSScriptRoot
    $candidates += (Join-Path $PSScriptRoot '..\share\openbox')
    if ($env:LOCALAPPDATA) { $candidates += (Join-Path $env:LOCALAPPDATA 'OpenBox\share\openbox') }
    foreach ($candidate in $candidates) {
        if ($candidate -and ((Test-Path -LiteralPath (Join-Path $candidate 'index.html')) -or (Test-Path -LiteralPath (Join-Path $candidate 'web_app.py')))) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    throw 'Could not locate OpenBox share files. Set OPENBOX_SHARE to the OpenBox install folder.'
}

function Resolve-ServerBin {
    if ($env:OPENBOX_BACKEND -eq 'python') { return $null }
    $candidates = @()
    if ($env:OPENBOX_SERVER_BIN) { $candidates += $env:OPENBOX_SERVER_BIN }
    $candidates += (Join-Path $script:ShareDir 'openbox-server.exe')
    $candidates += (Join-Path $PSScriptRoot 'openbox-server.exe')
    $candidates += (Join-Path $PSScriptRoot 'target\release\openbox-server.exe')
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    $onPath = Get-Command 'openbox-server.exe' -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    return $null
}

function Test-PythonInterpreter {
    param([string] $Candidate)
    # Windows 10/11 ship an App Execution Alias at
    # %LOCALAPPDATA%\Microsoft\WindowsApps\python.exe that opens the Microsoft
    # Store and exits 9009. Get-Command finds it before py.exe, so selecting it
    # broke the Python fallback on every clean machine: reject the alias path
    # and verify the version before accepting any candidate.
    if (-not $Candidate) { return $false }
    if ($Candidate -match '\\Microsoft\\WindowsApps\\') { return $false }
    try {
        & $Candidate -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Resolve-Python {
    if ($env:OPENBOX_PYTHON) { return $env:OPENBOX_PYTHON }
    foreach ($name in @('python.exe', 'python3.exe', 'py.exe')) {
        foreach ($found in @(Get-Command $name -All -ErrorAction SilentlyContinue)) {
            if ($found -and (Test-PythonInterpreter $found.Source)) { return $found.Source }
        }
    }
    throw 'Neither openbox-server.exe nor a Python 3.11+ interpreter was found. Install Python 3.11+ or set OPENBOX_SERVER_BIN.'
}

function Invoke-WebApp {
    param([string[]] $Forwarded)
    $env:OPENBOX_ROOT = $script:ShareDir
    if ($script:ServerBin) {
        & $script:ServerBin @Forwarded
        exit $LASTEXITCODE
    }
    $python = Resolve-Python
    & $python -B (Join-Path $script:ShareDir 'web_app.py') @Forwarded
    exit $LASTEXITCODE
}

function ConvertTo-ArgumentList {
    param([string[]] $Values)
    # Start-Process joins its -ArgumentList with spaces and never quotes what it
    # is given, so values carrying spaces or quotes must be quoted here. POSIX
    # gets this for free from "$@". Backslashes are only special before a
    # quote, so a run of them at the end of a quoted value must be doubled too,
    # or the closing quote is read as escaped ("C:\My Games\" swallows the
    # next argument). An empty value is kept as "" rather than dropped.
    $quoted = foreach ($value in $Values) {
        if ($value -eq '') {
            '""'
        } elseif ($value -match '[\s"]') {
            '"' + (($value -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
        } else {
            $value
        }
    }
    return ($quoted -join ' ')
}

# Flags the server or the web app handles and then exits must never reach the
# native host: it ignores them and opens a plain window, so ``openbox --help``,
# ``openbox --backup out.zip`` and library maintenance all launched the GUI
# instead of doing what was asked. ``--version`` is deliberately absent: no
# backend implements it yet.
function Test-HeadlessFlag {
    param([string] $Value)
    return @(
        '--help', '-h', '--dump-contracts', '--backup', '--restore-backup',
        '--launcher', '--game-mode', '--bigbox',
        '--check-library', '--repair-library', '--migrate-library', '--rollback-library'
    ) -contains $Value
}

$script:ShareDir = Resolve-ShareDirectory
$script:ServerBin = Resolve-ServerBin

# ``--web`` skips the native host entirely and forwards the remaining flags.
if ($Arguments.Count -gt 0 -and $Arguments[0] -eq '--web') {
    $forwarded = @()
    if ($Arguments.Count -gt 1) { $forwarded = $Arguments[1..($Arguments.Count - 1)] }
    Invoke-WebApp -Forwarded $forwarded
}
foreach ($argument in $Arguments) {
    if (Test-HeadlessFlag $argument) {
        Invoke-WebApp -Forwarded $Arguments
    }
}

$script:HostBinary = Join-Path $script:ShareDir 'native_host.exe'
if ($env:OPENBOX_NATIVE_HOST) { $script:HostBinary = $env:OPENBOX_NATIVE_HOST }

if (-not (Test-Path -LiteralPath $script:HostBinary)) {
    Write-Warning "native_host is missing at $script:HostBinary; falling back to the system-browser app window."
    Invoke-WebApp -Forwarded $Arguments
}

$env:OPENBOX_ROOT = $script:ShareDir
if ($script:ServerBin) {
    $env:OPENBOX_SERVER_BIN = $script:ServerBin
} else {
    $env:OPENBOX_WEB_APP = Join-Path $script:ShareDir 'web_app.py'
    $env:OPENBOX_PYTHON = Resolve-Python
}
# The host is a GUI-subsystem binary: ``&`` neither waits for it nor sets
# $LASTEXITCODE, and the fallback below must not run while a window is up.
$start = @{ FilePath = $script:HostBinary; Wait = $true; PassThru = $true }
if ($Arguments.Count -gt 0) { $start['ArgumentList'] = ConvertTo-ArgumentList $Arguments }
$hostProcess = Start-Process @start
$code = $hostProcess.ExitCode
if ($code -eq 0) { exit 0 }

Write-Warning "native_host failed (exit $code). Install the WebView2 runtime: https://developer.microsoft.com/microsoft-edge/webview2/"
Write-Warning 'Falling back to the system-browser app window.'
Invoke-WebApp -Forwarded $Arguments
