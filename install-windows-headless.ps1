# Unattended setup on the PC: no questions, plain output and an exit code.
#
#   From a copy of MacBridge:
#     powershell -ExecutionPolicy Bypass -File install-windows-headless.ps1 [options]
#   Without one (downloads it into %USERPROFILE%\MacBridge):
#     irm https://raw.githubusercontent.com/PoisonousMarkers/macbridge/main/install-windows-headless.ps1 | iex
#   With options when downloading:
#     & ([scriptblock]::Create((irm https://raw.githubusercontent.com/PoisonousMarkers/macbridge/main/install-windows-headless.ps1))) -Mac my-mac.local
#
# Options:
#   -Dir PATH        where to put MacBridge when downloading
#   -Mac ADDRESS     the Mac's name or address, saved so MacBridge does not ask
#   -Code CODE       the Mac's pairing code, saved with it. Prefer setting the
#                    environment variable MACBRIDGE_CODE instead, which keeps
#                    the code out of the command history.
#   -NoShortcuts     do not add MacBridge to the Desktop and the Start menu
#   -Start           open MacBridge when done
#   -InstallPython   if Python is missing, install it with winget (this accepts
#                    winget's source and package agreements for you)
#
# Exit code: 0 done, 1 failed.
param(
    [string]$Dir = (Join-Path $HOME "MacBridge"),
    [string]$Mac = "",
    [string]$Code = "",
    [switch]$NoShortcuts,
    [switch]$Start,
    [switch]$InstallPython
)
$Repo = "https://github.com/PoisonousMarkers/macbridge"
$ScriptDir = $PSScriptRoot

function Say($text) { Write-Host "macbridge: $text" }
function Fail($text) { throw "macbridge: $text" }

function Find-Python {
    foreach ($try in @(@("py", "-3"), @("python"))) {
        $exe = $try[0]
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        $rest = @($try | Select-Object -Skip 1)
        & $exe @rest -c "import sys; sys.exit(sys.version_info < (3, 9))" 2>$null
        if ($LASTEXITCODE -eq 0) { return ,$try }
    }
    return $null
}

function Install-MacBridge {
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"
    $started = Get-Location
    $python = Find-Python
    if (-not $python -and $InstallPython) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { Fail "Python is missing and winget is not available to install it" }
        Say "installing Python with winget"
        winget install -e --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Null
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "User") + ";" + [Environment]::GetEnvironmentVariable("Path", "Machine")
        $python = Find-Python
    }
    if (-not $python) { Fail "Python 3.9 or newer was not found. Install it from https://www.python.org/downloads/ or run this again with -InstallPython." }

    # Use the copy this script sits in, if it is part of one; otherwise download.
    $here = $ScriptDir
    if ($here -and (Test-Path (Join-Path $here "client.py"))) {
        $Dir = $here
        Say "using the copy in $Dir"
    } else {
        if ((Test-Path $Dir) -and (Get-ChildItem -Force $Dir | Select-Object -First 1) -and -not (Test-Path (Join-Path $Dir "client.py"))) {
            Fail "$Dir exists and is not a MacBridge folder; choose another with -Dir"
        }
        Say "downloading into $Dir"
        $zip = Join-Path ([IO.Path]::GetTempPath()) ("macbridge-" + [Guid]::NewGuid().ToString("N") + ".zip")
        $unpacked = "$zip.d"
        try {
            Invoke-WebRequest -UseBasicParsing "$Repo/archive/refs/heads/main.zip" -OutFile $zip
            Expand-Archive -Path $zip -DestinationPath $unpacked -Force
            $inner = Get-ChildItem -Directory $unpacked | Select-Object -First 1
            New-Item -ItemType Directory -Force $Dir | Out-Null
            Copy-Item -Path (Join-Path $inner.FullName "*") -Destination $Dir -Recurse -Force
        } catch {
            Fail "could not download from $Repo ($($_.Exception.Message))"
        } finally {
            Remove-Item -Force -ErrorAction SilentlyContinue $zip
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $unpacked
        }
    }
    Set-Location $Dir
    $env:PYGAME_HIDE_SUPPORT_PROMPT = "1"
    $venvPython = Join-Path $Dir ".venv\Scripts\python.exe"

    Say "installing the viewer's Python packages"
    if (-not (Test-Path $venvPython)) {
        $exe = $python[0]; $rest = @($python | Select-Object -Skip 1)
        & $exe @rest -m venv .venv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPython)) { Fail "could not create the Python environment in $Dir\.venv" }
    }
    & $venvPython -m pip install -q --disable-pip-version-check -r requirements-pc.txt
    if ($LASTEXITCODE -ne 0) { Fail "could not install the Python packages (no internet?)" }

    if (-not $NoShortcuts) {
        Say "adding MacBridge to the Desktop and the Start menu"
        & $venvPython launcher.pyw --install | Out-Null
        if ($LASTEXITCODE -ne 0) { Fail "could not create the shortcuts" }
    }

    if (-not $Code -and $env:MACBRIDGE_CODE) { $Code = $env:MACBRIDGE_CODE }
    if ($Mac) {
        # The same file MacBridge's own first-run setup writes.
        $config = Join-Path $HOME ".macbridge"
        New-Item -ItemType Directory -Force $config | Out-Null
        $saved = @{ host = $Mac; code = ($Code -replace "[\s-]", "").ToUpper() } | ConvertTo-Json -Compress
        [IO.File]::WriteAllText((Join-Path $config "client.json"), $saved)
        Say ("saved the Mac ($Mac)" + $(if ($Code) { " and its pairing code" } else { "; MacBridge will ask for the pairing code" }))
    } elseif ($Code) {
        Fail "-Code needs -Mac as well"
    }

    Say "installed in $Dir"
    if ($Start) {
        Start-Process -FilePath (Join-Path $Dir ".venv\Scripts\pythonw.exe") -ArgumentList "launcher.pyw" -WorkingDirectory $Dir
        Say "MacBridge is opening"
    } elseif ($NoShortcuts) {
        Say "start it with: $Dir\MacBridge.bat"
    } else {
        Say "start it from the Desktop or the Start menu"
    }
    Set-Location $started
}

# As a file this ends with an exit code. Pasted into a PowerShell window (the
# "irm ... | iex" form) it must not exit, or it would close that window.
$status = 0
try {
    Install-MacBridge
} catch {
    [Console]::Error.WriteLine("$($_.Exception.Message)")
    $status = 1
}
if ($MyInvocation.MyCommand.Path) { exit $status } else { $global:LASTEXITCODE = $status }
