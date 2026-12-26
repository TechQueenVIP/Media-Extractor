param([switch]$SkipDeploy)

$ErrorActionPreference = 'Continue'

$mutex = New-Object System.Threading.Mutex($false, 'Local\UMEStartPublic')
if (-not $mutex.WaitOne(0)) { exit 0 }

$root = $PSScriptRoot
$frontend = Join-Path $root 'frontend'
$configPath = Join-Path $frontend 'config.js'
$indexPath = Join-Path $frontend 'index.html'
$logDir = Join-Path $env:TEMP 'ume'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$backendOut = Join-Path $logDir 'backend.out.log'
$backendErr = Join-Path $logDir 'backend.err.log'
$tunnelOut = Join-Path $logDir 'tunnel.out.log'
$tunnelErr = Join-Path $logDir 'tunnel.err.log'
$liveUrl = 'https://universal-media-extractor.vercel.app/'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Test-Url([string]$url, [int]$timeoutSec = 5) {
  try {
    $r = Invoke-WebRequest -Uri $url -TimeoutSec $timeoutSec -UseBasicParsing
    return $r.StatusCode -eq 200
  } catch { return $false }
}

function Wait-Url([string]$url, [int]$seconds) {
  $deadline = (Get-Date).AddSeconds($seconds)
  while ((Get-Date) -lt $deadline) {
    if (Test-Url $url 5) { return $true }
    Start-Sleep -Seconds 2
  }
  return $false
}

function Deploy-Vercel {
  Push-Location $frontend
  try {
    for ($attempt = 1; $attempt -le 3; $attempt++) {
      $out = & npx.cmd vercel deploy --prod --yes --name universal-media-extractor 2>&1 | Out-String
      if ($out -match 'Aliased' -or $out -match 'universal-media-extractor\.vercel\.app') { return $true }
      Write-Host "Deploy attempt $attempt failed; retrying..."
      Start-Sleep -Seconds 8
    }
    return $false
  } finally {
    Pop-Location
  }
}

Write-Host 'Universal Media Extractor: starting public backend...'

# 1. Local backend
if (-not (Test-Url 'http://localhost:8000/')) {
  Write-Host 'Starting local server...'
  $python = (Get-Command python -ErrorAction SilentlyContinue).Source
  if (-not $python) { $python = 'C:\Python315\python.exe' }
  Start-Process -FilePath $python -ArgumentList 'run.py' -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $backendOut -RedirectStandardError $backendErr | Out-Null
  if (-not (Wait-Url 'http://localhost:8000/' 40)) {
    Write-Host "ERROR: local server did not start. See log: $backendErr"
    exit 1
  }
}

$cfg = [System.IO.File]::ReadAllText($configPath, [System.Text.Encoding]::UTF8)
$m = [regex]::Match($cfg, 'UME_API_BASE\s*=\s*"([^"]*)"')
$currentBase = if ($m.Success) { $m.Groups[1].Value } else { '' }
$needDeploy = $true
$newBase = ''

# 2. Reuse a live tunnel if one is already pointed to by the local config
if ($currentBase -and ($currentBase -notmatch 'onrender\.com') -and (Test-Url "$currentBase/" 10)) {
  $newBase = $currentBase
  if (-not $SkipDeploy) {
    try {
      $cacheBust = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
      $liveCfg = (Invoke-WebRequest -Uri "https://universal-media-extractor.vercel.app/config.js?t=$cacheBust" -TimeoutSec 10 -UseBasicParsing).Content
      if ($liveCfg -match [regex]::Escape($currentBase)) { $needDeploy = $false }
    } catch {}
  } else {
    $needDeploy = $false
  }
  Write-Host "Tunnel already running: $newBase"
}

# 3. Start a fresh tunnel when needed
if (-not $newBase) {
  $cloudflared = Join-Path $root 'cloudflared.exe'
  Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

  for ($i = 0; $i -lt 20; $i++) {
    try { [System.Net.Dns]::GetHostAddresses('api.trycloudflare.com') | Out-Null; break }
    catch { Start-Sleep -Seconds 3 }
  }

  for ($attempt = 1; $attempt -le 3 -and -not $newBase; $attempt++) {
    if (Test-Path $tunnelErr) { Remove-Item $tunnelErr -Force }
    if (Test-Path $tunnelOut) { Remove-Item $tunnelOut -Force }
    Start-Process -FilePath $cloudflared `
      -ArgumentList 'tunnel', '--no-autoupdate', '--region', 'us', '--edge-ip-version', '4', '--protocol', 'http2', '--url', 'http://localhost:8000' `
      -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $tunnelOut -RedirectStandardError $tunnelErr | Out-Null
    for ($i = 0; $i -lt 30; $i++) {
      Start-Sleep -Seconds 2
      if (Test-Path $tunnelErr) {
        $log = Get-Content $tunnelErr -Raw -ErrorAction SilentlyContinue
        $um = [regex]::Match($log, 'https://(?!api\.|www\.)[a-z0-9-]+\.trycloudflare\.com')
        if ($um.Success -and $log -match 'Registered tunnel connection') { $newBase = $um.Value; break }
      }
    }
    if (-not $newBase) { Write-Host "Tunnel attempt $attempt failed, retrying..."; Start-Sleep -Seconds 3 }
  }
  if (-not $newBase) {
    Write-Host "ERROR: could not start Cloudflare tunnel. See log: $tunnelErr"
    exit 1
  }
  Write-Host "New tunnel: $newBase"
  if (-not (Wait-Url "$newBase/" 90)) {
    Write-Host "ERROR: tunnel not reachable yet. Try running start-public.bat again in a minute."
    exit 1
  }
}

# 4. Point the frontend at the tunnel
if ($cfg -notmatch [regex]::Escape($newBase)) {
  $newCfg = [regex]::Replace($cfg, 'UME_API_BASE\s*=\s*"[^"]*"', "UME_API_BASE = `"$newBase`"")
  [System.IO.File]::WriteAllText($configPath, $newCfg, $utf8NoBom)
  $idx = [System.IO.File]::ReadAllText($indexPath, [System.Text.Encoding]::UTF8)
  $stamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  $idx = [regex]::Replace($idx, 'config\.js\?v=\d+', "config.js?v=$stamp")
  [System.IO.File]::WriteAllText($indexPath, $idx, $utf8NoBom)
}

if ($SkipDeploy) {
  Write-Host "Tunnel: $newBase (deploy skipped)"
  exit 0
}

if (-not $needDeploy) {
  Write-Host "Live site: $liveUrl"
  exit 0
}

# 5. Update the Vercel production deployment
Write-Host 'Updating Vercel deployment...'
if (Deploy-Vercel) {
  Write-Host ''
  Write-Host "Ready: $liveUrl"
} else {
  Write-Host "Tunnel is up at $newBase but the Vercel deploy failed. Run start-public.bat again."
  exit 1
}
