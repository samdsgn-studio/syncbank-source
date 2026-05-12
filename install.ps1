$ErrorActionPreference = "Stop"
if ($PSVersionTable.PSVersion.Major -ge 7) {
  $PSNativeCommandUseErrorActionPreference = $false
}

$AppName = "SyncBank"
$InstallDir = if ($env:SYNCBANK_INSTALL_DIR) { $env:SYNCBANK_INSTALL_DIR } else { Join-Path $HOME ".syncbank" }
$BackupDir = "$InstallDir-backup-last"
$ManifestUrl = if ($env:SYNCBANK_MANIFEST_URL) { $env:SYNCBANK_MANIFEST_URL } else { "https://syncbank.app/releases/latest.json" }
$StartUrl = if ($env:SYNCBANK_START_URL) { $env:SYNCBANK_START_URL } else { "http://localhost:3030" }
$TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("syncbank-install-" + [guid]::NewGuid().ToString("N"))
$ConfigDir = if ($env:SYNCBANK_CONFIG_DIR) { $env:SYNCBANK_CONFIG_DIR } elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "SyncBank" } else { Join-Path $HOME "AppData\\Local\\SyncBank" }
$ReleaseChecksumFile = ".release-checksum"

function Log($Message) {
  Write-Host $Message
}

function Show-InstallProgress {
  param(
    [int]$Percent,
    [string]$Message
  )

  if ($Percent -lt 0) { $Percent = 0 }
  if ($Percent -gt 100) { $Percent = 100 }
  $filled = [Math]::Min([Math]::Floor($Percent / 5), 20)
  $empty = 20 - $filled
  $bar = ("#" * $filled) + ("-" * $empty)
  Log ("[{0}] {1,3}% {2}" -f $bar, $Percent, $Message)
}

function Fail($Message) {
  throw $Message
}

function Move-DirectoryWithRetry {
  param(
    [string]$Source,
    [string]$Destination,
    [int]$MaxAttempts = 5,
    [int]$DelaySeconds = 2
  )

  for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
    try {
      Move-Item -Path $Source -Destination $Destination
      return
    } catch {
      if ($attempt -ge $MaxAttempts) {
        throw "Could not move $Source to backup. Close apps using this folder and retry. Last error: $($_.Exception.Message)"
      }
      Log "Install directory busy, retrying move ($attempt/$MaxAttempts)..."
      Start-Sleep -Seconds $DelaySeconds
    }
  }
}

function Clear-DirectoryContentsWithRetry {
  param(
    [string]$Target,
    [int]$MaxAttempts = 5,
    [int]$DelaySeconds = 2
  )

  if (-not (Test-Path $Target)) { return }
  for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
    try {
      Get-ChildItem -Path $Target -Force -ErrorAction SilentlyContinue | ForEach-Object {
        Remove-Item -Path $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
      }
      return
    } catch {
      if ($attempt -ge $MaxAttempts) {
        throw "Could not clean $Target. Close apps using this folder and retry. Last error: $($_.Exception.Message)"
      }
      Log "Install directory busy, retrying clean ($attempt/$MaxAttempts)..."
      Start-Sleep -Seconds $DelaySeconds
    }
  }
}

function Ensure-Command($Command) {
  if (-not (Get-Command $Command -ErrorAction SilentlyContinue)) {
    Fail "Missing required command: $Command"
  }
}

function Get-ComposeCommand {
  try {
    docker compose version | Out-Null
    return @{ File = "docker"; Arguments = @("compose") }
  } catch {
    if (Get-Command "docker-compose" -ErrorAction SilentlyContinue) {
      return @{ File = "docker-compose"; Arguments = @() }
    }
  }
  Fail "Docker Compose not found."
}

function Write-InstallEnv {
  param(
    [string]$TargetRoot,
    [string]$ConfigRoot
  )

  $envFile = Join-Path $TargetRoot ".env"
  $lines = @()
  if (Test-Path $envFile) {
    $lines = Get-Content $envFile | Where-Object { $_ -notmatch '^SYNCBANK_CONFIG_DIR_HOST=' -and $_ -notmatch '^SYNCBANK_APP_HOST_PATH=' }
  }
  $composeConfigRoot = $ConfigRoot -replace '\\', '/'
  $composeAppRoot = (Join-Path $TargetRoot "app") -replace '\\', '/'
  $lines += "SYNCBANK_CONFIG_DIR_HOST=`"$composeConfigRoot`""
  $lines += "SYNCBANK_APP_HOST_PATH=`"$composeAppRoot`""
  Set-Content -Path $envFile -Value $lines
}

function Invoke-Compose {
  param(
    [hashtable]$Compose,
    [string[]]$Arguments,
    [string]$WorkingDirectory
  )

  $allArgs = @()
  $allArgs += $Compose.Arguments
  $allArgs += $Arguments
  $stdoutFile = Join-Path $TempRoot ("compose-stdout-" + [guid]::NewGuid().ToString("N") + ".log")
  $stderrFile = Join-Path $TempRoot ("compose-stderr-" + [guid]::NewGuid().ToString("N") + ".log")
  try {
    $argList = @($allArgs)
    $proc = Start-Process -FilePath $Compose.File -ArgumentList $argList -WorkingDirectory $WorkingDirectory -NoNewWindow -PassThru -Wait -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile
    $outputLines = @()
    if (Test-Path $stdoutFile) { $outputLines += Get-Content -Path $stdoutFile -ErrorAction SilentlyContinue }
    if (Test-Path $stderrFile) { $outputLines += Get-Content -Path $stderrFile -ErrorAction SilentlyContinue }

    foreach ($line in @($outputLines)) {
      $text = "$line"
      if ($text -notmatch 'already exists but was not created by Docker Compose') {
        Write-Host $text
      }
    }

    if ($proc.ExitCode -ne 0) {
      $tail = ($outputLines | Select-Object -Last 30) -join [Environment]::NewLine
      if ([string]::IsNullOrWhiteSpace($tail)) {
        Fail "Docker Compose command failed: $($Compose.File) $($allArgs -join ' ')"
      }
      Fail "Docker Compose command failed: $($Compose.File) $($allArgs -join ' ')`n$tail"
    }
  } finally {
    if (Test-Path $stdoutFile) { Remove-Item -Path $stdoutFile -Force -ErrorAction SilentlyContinue }
    if (Test-Path $stderrFile) { Remove-Item -Path $stderrFile -Force -ErrorAction SilentlyContinue }
  }
}

function Invoke-ComposeUp {
  param(
    [hashtable]$Compose,
    [string]$WorkingDirectory
  )
  try {
    Invoke-Compose -Compose $Compose -Arguments @("up", "-d") -WorkingDirectory $WorkingDirectory
    return
  } catch {
    Log "Compose up failed, retrying with --build..."
    Invoke-Compose -Compose $Compose -Arguments @("up", "-d", "--build") -WorkingDirectory $WorkingDirectory
  }
}

function Get-LocalVersion($Root) {
  $versionFile = Join-Path $Root "version.json"
  if (-not (Test-Path $versionFile)) { return "" }
  return (Get-Content $versionFile -Raw | ConvertFrom-Json).version
}

function Get-LocalReleaseChecksum($Root) {
  $checksumPath = Join-Path $Root $ReleaseChecksumFile
  if (-not (Test-Path $checksumPath)) { return "" }
  return (Get-Content $checksumPath -Raw).Trim()
}

function Wait-UrlReady {
  param(
    [string]$Url,
    [int]$TimeoutSeconds = 60,
    [int]$StartPercent = 95,
    [int]$EndPercent = 99,
    [string]$Message = "Waiting for wizard on localhost:3030..."
  )
  $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
  $lastPercent = -1
  while ((Get-Date) -lt $deadline) {
    $elapsed = [Math]::Max(0, [int]((Get-Date) - ($deadline.AddSeconds(-$TimeoutSeconds))).TotalSeconds)
    $currentPercent = $StartPercent
    if ($TimeoutSeconds -gt 0 -and $EndPercent -gt $StartPercent) {
      $currentPercent = $StartPercent + [Math]::Floor((($EndPercent - $StartPercent) * $elapsed) / $TimeoutSeconds)
    }
    if ($currentPercent -ne $lastPercent) {
      Show-InstallProgress -Percent $currentPercent -Message $Message
      $lastPercent = $currentPercent
    }
    try {
      Invoke-WebRequest -Uri $Url -Method Get -TimeoutSec 2 -UseBasicParsing | Out-Null
      return
    } catch {
      Start-Sleep -Seconds 1
    }
  }
  Start-Sleep -Seconds 5
}

function Verify-Checksum {
  param(
    [string]$Path,
    [string]$Expected
  )

  if ([string]::IsNullOrWhiteSpace($Expected)) { return }
  $normalized = $Expected -replace '^sha256:', ''
  $actual = (Get-FileHash -Path $Path -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($actual -ne $normalized.ToLowerInvariant()) {
    Fail "Checksum mismatch for downloaded package."
  }
}

function Get-FreshInstallStartUrl {
  param([string]$Url)
  $baseUrl = [string]$Url
  if ([string]::IsNullOrWhiteSpace($baseUrl)) {
    $baseUrl = "http://localhost:3030"
  }
  if ($baseUrl -match '\?') {
    return ($baseUrl + "&fresh_install=1")
  }
  return ($baseUrl + "?fresh_install=1")
}

function Open-UrlBestEffort {
  param([string]$Url)

  if ($Url -notmatch '^http://(localhost|127\.0\.0\.1):3030($|[/?#])') {
    return $false
  }
  try {
    Start-Process -FilePath $Url -ErrorAction Stop | Out-Null
    return $true
  } catch {
    return $false
  }
}

function Invoke-FreshReset {
  param(
    [hashtable]$Compose,
    [string]$InstallRoot,
    [string]$ConfigRoot
  )

  if (Test-Path $InstallRoot) {
    try {
      & $Compose.File @($Compose.Arguments + @("down", "--remove-orphans")) 1>$null 2>$null
    } catch {
    }
  }

  try {
    docker rm -f SyncBank-wizard syncbank-wizard syncbank-actual-budget 1>$null 2>$null
  } catch {
  }

  try {
    $bankContainers = docker ps -a --format '{{.Names}}' | Where-Object { $_ -match '^(syncbank-bank-|bank-)' }
    foreach ($name in @($bankContainers)) {
      try { docker rm -f $name 1>$null 2>$null } catch {}
    }
  } catch {
  }

  foreach ($vol in @("syncbank-actual-data", "sync-bank_syncbank-actual-data", "actual-data", "actual-budget-data")) {
    try { docker volume rm $vol 1>$null 2>$null } catch {}
  }
  try {
    $bankVolumes = docker volume ls --format '{{.Name}}' | Where-Object { $_ -match '^(syncbank-bank-|sync-bank_syncbank-bank-)' }
    foreach ($vol in @($bankVolumes)) {
      try { docker volume rm $vol 1>$null 2>$null } catch {}
    }
  } catch {
  }

  $resetTargets = @()
  $resetTargets += $ConfigRoot
  if ($env:LOCALAPPDATA) { $resetTargets += (Join-Path $env:LOCALAPPDATA "SyncBank") }
  $resetTargets += (Join-Path $HOME "AppData\\Local\\SyncBank")
  $resetTargets = $resetTargets | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique
  foreach ($target in $resetTargets) {
    if (Test-Path $target) {
      Remove-Item -Path $target -Recurse -Force -ErrorAction SilentlyContinue
    }
    New-Item -ItemType Directory -Path $target -Force | Out-Null
  }

  # Mirror reset.sh behavior for legacy local folders when present.
  foreach ($path in @(
    (Join-Path $InstallRoot "data"),
    (Join-Path $InstallRoot "Data"),
    (Join-Path $InstallRoot "actual-data")
  )) {
    if (Test-Path $path) {
      Remove-Item -Path $path -Recurse -Force -ErrorAction SilentlyContinue
    }
  }
  Get-ChildItem -Path $InstallRoot -Filter "data-bank-*" -Directory -ErrorAction SilentlyContinue | ForEach-Object {
    Remove-Item -Path $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
  }
  Remove-Item -Path (Join-Path $InstallRoot "syncbank-renewals.ics") -Force -ErrorAction SilentlyContinue
  Remove-Item -Path (Join-Path $ConfigRoot "syncbank-renewals.ics") -Force -ErrorAction SilentlyContinue
}

function Regenerate-Compose {
  param(
    [hashtable]$Compose,
    [string]$TargetRoot,
    [string]$PreviousRoot
  )

  $configFile = Join-Path $ConfigDir "config.json"
  if (-not (Test-Path $configFile)) {
    Log "No persisted config yet. Keeping bundled docker-compose.yml."
    return
  }

  try {
    Invoke-Compose -Compose $Compose -Arguments @("run", "--build", "--rm", "syncbank-wizard", "sh", "-lc", "python -u app/setup_wizard.py --write-compose-only --no-browser") -WorkingDirectory $TargetRoot
    return
  } catch {
    throw
  }
}

Show-InstallProgress -Percent 5 -Message "Checking system requirements..."
Ensure-Command "docker"
Ensure-Command "Expand-Archive"

$compose = Get-ComposeCommand
New-Item -ItemType Directory -Path $TempRoot -Force | Out-Null
New-Item -ItemType Directory -Path $ConfigDir -Force | Out-Null

try {
  Show-InstallProgress -Percent 10 -Message "Reading latest release manifest..."
  $manifest = Invoke-RestMethod -Uri $ManifestUrl
  if ($manifest.public_installer_enabled -eq $false) {
    $message = if ($manifest.public_message) { $manifest.public_message } else { "SyncBank installer is not publicly available yet. Join waitlist at https://syncbank.app/waitlist" }
    Fail $message
  }
  if (-not $manifest.version) { Fail "Could not read latest version from manifest." }
  if (-not $manifest.zip_url) { Fail "Could not read zip_url from manifest." }

  $currentVersion = ""
  if (Test-Path $InstallDir) {
    $currentVersion = Get-LocalVersion $InstallDir
  }
  $currentChecksum = ""
  if (Test-Path $InstallDir) {
    $currentChecksum = Get-LocalReleaseChecksum $InstallDir
  }

  if ($currentVersion -and $currentVersion -eq $manifest.version) {
    Log "Installed version matches latest ($currentVersion). Running fresh reinstall as requested."
  }

  Invoke-FreshReset -Compose $compose -InstallRoot $InstallDir -ConfigRoot $ConfigDir

  $zipPath = Join-Path $TempRoot "syncbank.zip"
  $extractRoot = Join-Path $TempRoot "extracted"

  Show-InstallProgress -Percent 20 -Message "Downloading release package..."
  Log "Downloading SyncBank $($manifest.version)..."
  Invoke-WebRequest -Uri $manifest.zip_url -OutFile $zipPath
  Show-InstallProgress -Percent 35 -Message "Verifying package checksum..."
  Verify-Checksum -Path $zipPath -Expected $manifest.checksum

  if (Test-Path $InstallDir) {
    Show-InstallProgress -Percent 45 -Message "Stopping existing containers..."
    Log "Stopping existing SyncBank containers..."
    try {
      Invoke-Compose -Compose $compose -Arguments @("down", "--remove-orphans") -WorkingDirectory $InstallDir
    } catch {
    }
  }

  if (Test-Path $BackupDir) {
    Remove-Item -Path $BackupDir -Recurse -Force
  }
  if (Test-Path $InstallDir) {
    try {
      Move-DirectoryWithRetry -Source $InstallDir -Destination $BackupDir -MaxAttempts 5 -DelaySeconds 2
    } catch {
      Log "Could not move install dir to backup, using in-place cleanup..."
      Clear-DirectoryContentsWithRetry -Target $InstallDir -MaxAttempts 5 -DelaySeconds 2
    }
  }

  Show-InstallProgress -Percent 55 -Message "Extracting files..."
  New-Item -ItemType Directory -Path $extractRoot -Force | Out-Null
  Expand-Archive -Path $zipPath -DestinationPath $extractRoot -Force

  $entries = Get-ChildItem -Path $extractRoot | Where-Object { $_.Name -ne "__MACOSX" }
  $sourceRoot = if ($entries.Count -eq 1 -and $entries[0].PSIsContainer) { $entries[0].FullName } else { $extractRoot }

  New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
  Copy-Item -Path (Join-Path $sourceRoot "*") -Destination $InstallDir -Recurse -Force

  Show-InstallProgress -Percent 70 -Message "Preparing clean install..."
  Write-InstallEnv -TargetRoot $InstallDir -ConfigRoot $ConfigDir
  Show-InstallProgress -Percent 80 -Message "Regenerating docker-compose..."
  Regenerate-Compose -Compose $compose -TargetRoot $InstallDir -PreviousRoot $BackupDir

  Show-InstallProgress -Percent 90 -Message "Starting containers..."
  Log "Starting SyncBank..."
  Invoke-ComposeUp -Compose $compose -WorkingDirectory $InstallDir

  $openUrl = Get-FreshInstallStartUrl -Url $StartUrl
  Log "Installed: $(if ($currentVersion) { $currentVersion } else { 'none' })"
  Log "Latest:    $($manifest.version)"
  Log "Path:      $InstallDir"
  Log "Config:    $ConfigDir"
  Log "Opening:   $openUrl"
  $normalizedChecksum = [string]$manifest.checksum
  if ($normalizedChecksum.StartsWith("sha256:")) {
    $normalizedChecksum = $normalizedChecksum.Substring(7)
  }
  if ($normalizedChecksum) {
    Set-Content -Path (Join-Path $InstallDir $ReleaseChecksumFile) -Value $normalizedChecksum
  }
  Wait-UrlReady -Url $StartUrl -TimeoutSeconds 60 -StartPercent 95 -EndPercent 99 -Message "Waiting for wizard on localhost:3030..."
  Show-InstallProgress -Percent 100 -Message "Done. SyncBank is ready."
  if (-not (Open-UrlBestEffort -Url $openUrl)) {
    Log "Open browser skipped. Open manually: $openUrl"
  }
} finally {
  if (Test-Path $TempRoot) {
    Remove-Item -Path $TempRoot -Recurse -Force
  }
}
