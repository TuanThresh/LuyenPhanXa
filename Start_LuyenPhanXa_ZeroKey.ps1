param(
  [string]$ZeroKeyPath = ''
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

$Python = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $Python) {
  throw 'Cannot find Python in PATH.'
}

$ZeroKey = Find-ZeroKeyProject
if (-not $ZeroKey) {
  throw 'ZeroKey project was not found. Clone https://github.com/Cyberpradeep/ZeroKey or pass -ZeroKeyPath.'
}

$OptionalDeps = Join-Path $Root 'zerokey_deps'
$RuntimeDeps = Join-Path $Root 'runtime_deps'
$ToolsRunner = Join-Path $Root 'hanzii_tools_server.py'
if (-not (Test-Path -LiteralPath $ToolsRunner)) {
  throw "Hanzii tools server was not found: $ToolsRunner"
}

# Local segmentation and Hanzii dictionary service. ZeroKey owns the chat API
# on 8088.
$env:PYTHONPATH = "$OptionalDeps;$RuntimeDeps"
$toolsReady = Test-Ready 'http://127.0.0.1:8000/healthz'
if (-not $toolsReady) {
  $toolsOut = Join-Path $LogDir 'hanzii-tools.out.log'
  $toolsErr = Join-Path $LogDir 'hanzii-tools.err.log'
  Start-Process -FilePath $Python.Source -ArgumentList @($ToolsRunner) -WorkingDirectory $Root `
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
$zeroKeyReady = (Test-Ready 'http://127.0.0.1:8088/') -and (Test-Ready 'http://127.0.0.1:8088/v1/models')
if (-not $zeroKeyReady) {
  $run = Join-Path $ZeroKey 'run.py'
  $zeroOut = Join-Path $LogDir 'zerokey.out.log'
  $zeroErr = Join-Path $LogDir 'zerokey.err.log'
  Start-Process -FilePath $Python.Source -ArgumentList @($run) -WorkingDirectory $ZeroKey `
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
  Start-Process -FilePath $Python.Source -ArgumentList @('-m','http.server','8766','--bind','127.0.0.1') `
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
