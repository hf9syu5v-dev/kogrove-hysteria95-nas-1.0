param(
  [string]$Repo = 'hf9syu5v-dev/kogrove-hysteria95-nas-1.0',
  [string]$Ref = 'v1.0.0',
  [string]$ProjectDir = 'C:\DATA\antigrativity\singbox-client',
  [string]$NasIp = '192.168.123.186',
  [string]$SshUser = 'kogrove',
  [string]$SshPort = '22',
  [string]$Proxy = 'http://192.168.123.2:7890',
  [string]$Container = 'hysteria95-nas',
  [string]$DataDir = '/volume1/docker/hysteria95',
  [string]$UiPort = '9595',
  [string]$GithubToken = '',
  [switch]$SkipTests,
  [switch]$FilesOnly
)
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Write-Host '=== Hysteria95 NAS 1.0 Official Release - Bare-Metal GitHub Restore ===' -ForegroundColor Cyan

# 1. Ensure Python 3 on clean Windows PC
function Find-Python {
  $c = Get-Command python -ErrorAction SilentlyContinue
  if (-not $c) { $c = Get-Command python3 -ErrorAction SilentlyContinue }
  if ($c) { return $c.Source }
  $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
  if ($pyLauncher) { return 'py -3' }
  return $null
}
$pyExec = Find-Python
if (-not $pyExec) {
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    Write-Host '[1/5] Installing Python 3.12 via winget...' -ForegroundColor Yellow
    winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements | Out-Null
    $env:Path = [System.Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [System.Environment]::GetEnvironmentVariable('Path','User')
    $pyExec = Find-Python
  }
  if (-not $pyExec) { throw 'Python 3 is required. Install Python 3 and re-run restore.ps1.' }
}

# 2. Download golden release archive from GitHub
if ($Repo -match '^https?://github\.com/([^/]+/[^/]+?)(?:\.git)?/?$') { $Repo = $Matches[1] }
$tmpRoot = Join-Path $env:TEMP ('h95_restore_' + [Guid]::NewGuid().ToString('N').Substring(0,8))
New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null
try {
  $zipPath = Join-Path $tmpRoot 'release.zip'
  $urls = @(
    "https://github.com/$Repo/archive/refs/tags/$Ref.zip",
    "https://github.com/$Repo/archive/refs/heads/$Ref.zip",
    "https://github.com/$Repo/archive/refs/heads/main.zip"
  )
  $headers = @{ "User-Agent" = "Hysteria95-Restore/1.0" }
  if (-not $GithubToken -and $env:GITHUB_TOKEN) { $GithubToken = $env:GITHUB_TOKEN }
  if ($GithubToken) { $headers["Authorization"] = "Bearer $GithubToken" }
  $downloaded = $false
  foreach ($u in $urls) {
    try {
      Write-Host "[2/5] Downloading $u ..."
      $iwrArgs = @{ Uri = $u; OutFile = $zipPath; Headers = $headers; TimeoutSec = 45; UseBasicParsing = $true }
      if ($Proxy) { try { Invoke-WebRequest @iwrArgs -Proxy $Proxy } catch { Invoke-WebRequest @iwrArgs } } else { Invoke-WebRequest @iwrArgs }
      if ((Test-Path $zipPath) -and ((Get-Item $zipPath).Length -gt 2048)) { $downloaded = $true; break }
    } catch {}
  }
  if (-not $downloaded) {
    $tokPrompt = Read-Host 'Download failed (private repo or proxy issue?). Paste GitHub PAT or press Enter to abort'
    if ($tokPrompt) {
      $headers["Authorization"] = "Bearer $tokPrompt"
      foreach ($u in $urls) {
        try {
          Invoke-WebRequest -Uri $u -OutFile $zipPath -Headers $headers -TimeoutSec 45 -UseBasicParsing
          if ((Test-Path $zipPath) -and ((Get-Item $zipPath).Length -gt 2048)) { $downloaded = $true; break }
        } catch {}
      }
    }
  }
  if (-not $downloaded) { throw 'Unable to download repository archive from GitHub.' }

  # 3. Extract and mirror into ProjectDir
  $extDir = Join-Path $tmpRoot 'ext'
  Expand-Archive -Path $zipPath -DestinationPath $extDir -Force
  $repoDir = Get-ChildItem -Path $extDir -Directory | Select-Object -First 1
  if (-not $repoDir) { throw 'Extracted archive is empty.' }
  New-Item -ItemType Directory -Path $ProjectDir -Force | Out-Null
  Write-Host "[3/5] Restoring files to $ProjectDir ..."
  foreach ($sub in @('nas_build', 'scripts')) {
    $srcSub = Join-Path $repoDir.FullName $sub
    $dstSub = Join-Path $ProjectDir $sub
    if (Test-Path $srcSub) {
      New-Item -ItemType Directory -Path $dstSub -Force | Out-Null
      Copy-Item -Path (Join-Path $srcSub "*") -Destination $dstSub -Recurse -Force
    }
  }
  foreach ($doc in @('MANIFEST.sha256', 'HANDOVER_V1.0.md', 'README.md', 'restore.ps1', 'restore-nas.sh')) {
    $srcFile = Join-Path $repoDir.FullName $doc
    if (Test-Path $srcFile) { Copy-Item -Path $srcFile -Destination (Join-Path $ProjectDir $doc) -Force }
  }

  # 4. Verify SHA-256 bit-identical integrity
  $manifestPath = Join-Path $ProjectDir 'MANIFEST.sha256'
  if (Test-Path $manifestPath) {
    Write-Host '[4/5] Verifying SHA-256 checksums against MANIFEST.sha256...' -ForegroundColor Green
    $lines = Get-Content -Path $manifestPath
    foreach ($line in $lines) {
      if ($line -match '^([0-9a-fA-F]{64})\s+(.+)$') {
        $expected = $Matches[1].ToLowerInvariant()
        $rel = $Matches[2].Trim().Replace('/', '\')
        $full = Join-Path $ProjectDir $rel
        if (-not (Test-Path $full)) { throw "Missing restored file: $rel" }
        $actual = (Get-FileHash -Path $full -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $expected) { throw "SHA-256 mismatch on $rel ($actual != $expected)" }
      }
    }
    Write-Host '  [OK] All golden files verified 1:1 bit-identical.' -ForegroundColor Green
  }

  if (-not $SkipTests) {
    $testPy = Join-Path $ProjectDir 'scripts\test_scripts.py'
    if (Test-Path $testPy) {
      Write-Host '  Running 23 sandbox verification tests...'
      if ($pyExec -eq 'py -3') { & py -3 $testPy } else { & $pyExec $testPy }
      if ($LASTEXITCODE -ne 0) { throw "Unit tests failed with exit code $LASTEXITCODE" }
    }
  }

  if ($FilesOnly) {
    Write-Host "Files restored cleanly to $ProjectDir." -ForegroundColor Cyan
    return
  }

  # 5. Deploy straight to Synology NAS
  Write-Host "[5/5] Launching port-deploy to $SshUser@${NasIp}:$SshPort ..." -ForegroundColor Cyan
  $toolPy = Join-Path $ProjectDir 'scripts\hysteria95_nas_tool.py'
  $deployArgs = @(
    $toolPy,
    '--nas-ip', $NasIp,
    '--ssh-port', $SshPort,
    '--ssh-user', $SshUser,
    '--proxy', $Proxy,
    '--container', $Container,
    '--data-dir', $DataDir,
    '--ui-port', $UiPort,
    'port-deploy',
    '--project-dir', $ProjectDir
  )
  if ($pyExec -eq 'py -3') { & py -3 @deployArgs } else { & $pyExec @deployArgs }
  exit $LASTEXITCODE
} finally {
  if (Test-Path $tmpRoot) { Remove-Item -Path $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue }
}
