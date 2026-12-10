param(
  [string]$ZeroKeyPath = '',
  [switch]$SkipLogin
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogDir = Join-Path $Root 'logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Test-Ready([string]$Url) {
  try {
    $response = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 2
    return $response.StatusCode -ge 200 -and $response.StatusCode -lt 500
  } catch {
    return $false
  }
}

function Find-ZeroKeyProject {
  $candidates = @()
  if ($ZeroKeyPath) { $candidates += $ZeroKeyPath }
  $candidates += @(
    (Join-Path $Root 'zerokey_source'),
    (Join-Path $Root 'ZeroKey'),
    'D:\ZeroKey'
  )
  foreach ($candidate in $candidates) {
    if ($candidate -and (Test-Path -LiteralPath (Join-Path $candidate 'run.py'))) {
      return (Resolve-Path -LiteralPath $candidate).Path
    }
  }
  return $null
}

function Find-PythonExecutable {
  $command = Get-Command python.exe -ErrorAction SilentlyContinue
  if ($command -and (Test-Path -LiteralPath $command.Source)) {
    return $command.Source
  }

  $candidates = @()
  if ($env:LOCALAPPDATA) {
    $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python310\python.exe')
    $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe')
    $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe')
  }
  if ($env:ProgramFiles) {
    $candidates += (Join-Path $env:ProgramFiles 'Python310\python.exe')
    $candidates += (Join-Path $env:ProgramFiles 'Python311\python.exe')
    $candidates += (Join-Path $env:ProgramFiles 'Python312\python.exe')
  }
  $python = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
  if ($python) { return $python }

  $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
  if ($winget) {
    Write-Host 'Python was not found. Installing Python 3.10 for this app...' -ForegroundColor Cyan
    & $winget.Source install --id Python.Python.3.10 --exact --scope user --silent `
      --accept-package-agreements --accept-source-agreements | Out-Host
    if ($LASTEXITCODE -eq 0) {
      $python = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
      if ($python) { return $python }
    }
  }

  throw 'Python 3.10+ was not found and could not be installed automatically.'
}

function Ensure-ZeroKeyProject {
  $found = Find-ZeroKeyProject
  if ($found) { return $found }

  $git = Get-Command git.exe -ErrorAction SilentlyContinue
  if (-not $git) {
    throw 'ZeroKey is missing. Run this launcher from a Git checkout or install Git once.'
  }

  if (Test-Path -LiteralPath (Join-Path $Root '.gitmodules')) {
    Write-Host 'ZeroKey source is missing. Initializing the bundled submodule...' -ForegroundColor Cyan
    & $git.Source -C $Root submodule update --init --recursive -- zerokey_source | Out-Host
    $found = Find-ZeroKeyProject
    if ($found) { return $found }
  }

  $cloneTarget = Join-Path $Root 'ZeroKey'
  if (-not (Test-Path -LiteralPath $cloneTarget)) {
    Write-Host 'ZeroKey source is missing. Downloading it automatically...' -ForegroundColor Cyan
    & $git.Source clone --depth 1 'https://github.com/Cyberpradeep/ZeroKey.git' $cloneTarget | Out-Host
    if ($LASTEXITCODE -eq 0) {
      $found = Find-ZeroKeyProject
      if ($found) { return $found }
    }
  }

  throw 'ZeroKey source could not be prepared automatically.'
}

function Test-ChromeInstalled {
  if (Get-Command chrome.exe -ErrorAction SilentlyContinue) { return $true }
  $paths = @()
  if ($env:ProgramFiles) { $paths += (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe') }
  if (${env:ProgramFiles(x86)}) { $paths += (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe') }
  if ($env:LOCALAPPDATA) { $paths += (Join-Path $env:LOCALAPPDATA 'Google\Chrome\Application\chrome.exe') }
  return [bool]($paths | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1)
}

function Ensure-PlaywrightBrowser([string]$PythonPath) {
  if (Test-ChromeInstalled) { return }
  $browserRoot = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'ms-playwright' } else { $null }
  $bundled = if ($browserRoot -and (Test-Path -LiteralPath $browserRoot)) {
    Get-ChildItem -LiteralPath $browserRoot -Directory -Filter 'chromium-*' -ErrorAction SilentlyContinue | Select-Object -First 1
  }
  if ($bundled) { return }

  Write-Host 'Chrome was not found. Downloading Playwright Chromium...' -ForegroundColor Cyan
  & $PythonPath -m playwright install chromium | Out-Host
  if ($LASTEXITCODE -ne 0) {
    throw 'Playwright Chromium could not be installed automatically.'
  }
}

function Test-ZeroKeySession([string]$ProjectPath) {
  $userData = Join-Path $ProjectPath 'user_data'
  if (-not (Test-Path -LiteralPath $userData)) { return $false }
  return [bool](Get-ChildItem -LiteralPath $userData -Force -ErrorAction SilentlyContinue | Select-Object -First 1)
}

$PythonPath = Find-PythonExecutable
$ZeroKey = Ensure-ZeroKeyProject
if (-not $ZeroKey) {
  throw 'ZeroKey project was not found.'
}

$OptionalDeps = Join-Path $Root 'zerokey_deps'
$RuntimeDeps = Join-Path $Root 'runtime_deps'
$HanziiDeps = Join-Path $Root 'hanzii_deps'
$ToolsRunner = Join-Path $Root 'hanzii_tools_server.py'
if (-not (Test-Path -LiteralPath $ToolsRunner)) {
  throw "Hanzii tools server was not found: $ToolsRunner"
}

# Local segmentation and Hanzii dictionary service. Keep its native crypto
# dependencies separate from ZeroKey's dependency bundle on 8088.
$env:PYTHONPATH = "$HanziiDeps;$OptionalDeps;$RuntimeDeps"
$toolsReady = Test-Ready 'http://127.0.0.1:8000/healthz'
if (-not $toolsReady) {
  $toolsOut = Join-Path $LogDir 'hanzii-tools.out.log'
  $toolsErr = Join-Path $LogDir 'hanzii-tools.err.log'
  Start-Process -FilePath $PythonPath -ArgumentList @($ToolsRunner) -WorkingDirectory $Root `
    -RedirectStandardOutput $toolsOut -RedirectStandardError $toolsErr -WindowStyle Hidden | Out-Null
  Write-Host 'Starting Hanzii tools with HanLP segmentation...' -ForegroundColor Cyan
}

# ZeroKey is the OpenAI-compatible ChatGPT bridge.
$env:PYTHONPATH = "$OptionalDeps;$RuntimeDeps;$ZeroKey"
$env:HOST = '127.0.0.1'
$env:PORT = '8088'
$env:HEADLESS = 'false'
$env:BROWSER_CHANNEL = 'chrome'
$env:TIMEOUT_SECONDS = '180'
$env:USER_DATA_DIR = Join-Path $ZeroKey 'user_data'
Ensure-PlaywrightBrowser $PythonPath
if (-not $SkipLogin -and -not (Test-ZeroKeySession $ZeroKey)) {
  Write-Host 'No ChatGPT session found. Opening the one-time login helper...' -ForegroundColor Yellow
  & $PythonPath (Join-Path $ZeroKey 'login_helper.py')
  if ($LASTEXITCODE -ne 0) {
    throw 'ChatGPT login helper did not complete successfully.'
  }
}
$zeroKeyReady = (Test-Ready 'http://127.0.0.1:8088/') -and (Test-Ready 'http://127.0.0.1:8088/v1/models')
if (-not $zeroKeyReady) {
  $run = Join-Path $ZeroKey 'run.py'
  $zeroOut = Join-Path $LogDir 'zerokey.out.log'
  $zeroErr = Join-Path $LogDir 'zerokey.err.log'
  Start-Process -FilePath $PythonPath -ArgumentList @($run) -WorkingDirectory $ZeroKey `
    -RedirectStandardOutput $zeroOut -RedirectStandardError $zeroErr -WindowStyle Hidden | Out-Null
  Write-Host 'Starting ZeroKey ChatGPT API on 127.0.0.1:8088...' -ForegroundColor Cyan
}

for ($i = 0; $i -lt 60; $i++) {
  if ((Test-Ready 'http://127.0.0.1:8000/healthz') -and (Test-Ready 'http://127.0.0.1:8088/v1/models')) { break }
  Start-Sleep -Milliseconds 500
}

$webReady = Test-Ready 'http://127.0.0.1:8766/Luyen_Phan_Xa_HSK5.html'
if (-not $webReady) {
  $webOut = Join-Path $LogDir 'web.out.log'
  $webErr = Join-Path $LogDir 'web.err.log'
  Start-Process -FilePath $PythonPath -ArgumentList @('-m','http.server','8766','--bind','127.0.0.1') `
    -WorkingDirectory $Root -RedirectStandardOutput $webOut -RedirectStandardError $webErr -WindowStyle Hidden | Out-Null
}

for ($i = 0; $i -lt 20; $i++) {
  if ((Test-Ready 'http://127.0.0.1:8766/Luyen_Phan_Xa_HSK5.html')) { break }
  Start-Sleep -Milliseconds 500
}

Start-Process 'http://127.0.0.1:8766/Luyen_Phan_Xa_HSK5.html'
Write-Host ''
Write-Host 'Luyen Phan Xa Viet-Trung is open.' -ForegroundColor Green
Write-Host 'Chat backend: ZeroKey / ChatGPT at 127.0.0.1:8088.' -ForegroundColor Green
Write-Host 'Segmentation and dictionary: HanLP + Hanzii at 127.0.0.1:8000.' -ForegroundColor Green
Write-Host "Error logs: $LogDir" -ForegroundColor DarkGray
