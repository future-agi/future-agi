# Standalone legacy MinIO object-store guard for bin/install.ps1.
#
# Reuses the same read-only preflight probe that bin/update apply and
# bin/lib/object-store.sh run (/opt/futureagi/bin/migrate_objects.py preflight
# --data /data inside the target standalone image, with app-data mounted
# read-only). Stops before `docker compose up -d` when the volume still holds
# unmigrated MinIO data or an interrupted swap, leaving the previous release
# running and naming the exact migration command to run.
#
# Expects $DcCmd, $DcArgs, $Root, Say, Die, and Invoke-Probe from bin/install.ps1.

$ObjectMigrationScript = 'deploy/standalone/migrate-object-store'
$ObjectMigrationCopier = '/opt/futureagi/bin/migrate_objects.py'

function Get-StandaloneObjectStoreFacts {
  param([string]$ProjectName)
  $backend = ''
  $bundled = ''
  $volume = ''
  $section = ''
  $inApp = $false
  $inEnv = $false
  $inAppData = $false

  foreach ($line in @(Invoke-Probe { & $DcCmd @DcArgs config })) {
    $text = [string]$line
    if ($text -match '^services:') {
      $section = 'services'; $inApp = $false; $inEnv = $false; continue
    }
    if ($text -match '^volumes:') {
      $section = 'volumes'; $inAppData = $false; continue
    }
    if ($text -match '^\S') {
      $section = ''; $inApp = $false; $inEnv = $false; $inAppData = $false; continue
    }

    if ($section -eq 'services') {
      if ($text -match '^  ([^\s:][^:]*):\s*$') {
        $inApp = ($matches[1] -ceq 'app')
        $inEnv = $false
        continue
      }
      if ($inApp -and $text -match '^    environment:\s*$') {
        $inEnv = $true; continue
      }
      if ($inApp -and $text -match '^    [^\s]') {
        $inEnv = $false; continue
      }
      if ($inApp -and $inEnv -and $text -match '^      STORAGE_BACKEND:\s*(.*)$') {
        $backend = $matches[1].Trim().Trim('"').Trim("'").ToLowerInvariant()
        continue
      }
      if ($inApp -and $inEnv -and $text -match '^      STORAGE_BUNDLED:\s*(.*)$') {
        $bundled = $matches[1].Trim().Trim('"').Trim("'").ToLowerInvariant()
        continue
      }
    } elseif ($section -eq 'volumes') {
      if ($text -match '^  ([^\s:][^:]*):\s*$') {
        $inAppData = ($matches[1] -ceq 'app-data')
        continue
      }
      if ($inAppData -and $text -match '^    name:\s*(.*)$') {
        $volume = $matches[1].Trim().Trim('"').Trim("'")
        continue
      }
    }
  }

  if (-not $volume -and $ProjectName) {
    $volume = "${ProjectName}_app-data"
  }
  return [pscustomobject]@{
    Backend = $backend
    Bundled = $bundled
    Volume  = $volume
  }
}

function Assert-StandaloneLegacyObjectStore {
  param(
    [string]$AppImage,
    [string]$ProjectName,
    [string]$RetryCommand
  )
  $scriptPath = Join-Path $Root $ObjectMigrationScript
  if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) {
    return
  }

  $facts = Get-StandaloneObjectStoreFacts -ProjectName $ProjectName
  if ($facts.Backend -cne 'minio' -or $facts.Bundled -cne 'true') {
    return
  }

  $displayImage = if ($AppImage) { $AppImage } else { 'futureagi/standalone:<release>' }
  $migrateCmd = "bash $ObjectMigrationScript --to-image $displayImage"
  $thenMsg = "This run changed nothing on the volume and restarted nothing. Move them with ``$migrateCmd`` (run from Git Bash or WSL; it checks for older object versions before stopping the app, keeps MinIO's files, and prints --latest-only if needed; INSTALLATION.md > Upgrading), then run ``$RetryCommand`` again."

  $volume = $facts.Volume
  if (-not $AppImage -or -not $volume -or $volume -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$') {
    Die "Cannot check the app-data volume for files of the earlier bundled object store (MinIO): the Compose configuration names no app image or valid app-data volume. $thenMsg"
  }

  $saved = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    $inspectOut = @(& docker volume inspect --format '{{.Name}}' $volume 2>&1 | ForEach-Object { [string]$_ })
    $inspectRc = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $saved
  }
  if ($inspectRc -ne 0) {
    $inspectText = ($inspectOut -join ' ').Trim()
    if ($inspectText.ToLowerInvariant().Contains('no such volume')) {
      return
    }
    $detail = if ($inspectText) { $inspectText } else { "exit code $inspectRc" }
    Die "Cannot check the app-data volume ($volume) for files of the earlier bundled object store (MinIO): $detail. $thenMsg"
  }

  Say "  Checking the app-data volume ($volume) for files of the earlier bundled object store (MinIO)"

  $outFile = [System.IO.Path]::GetTempFileName()
  $errFile = [System.IO.Path]::GetTempFileName()
  try {
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
      & docker run --rm --pull never --network none --read-only --user 0:0 `
        --label 'ai.futureagi.object-migration=probe' `
        --mount "type=volume,src=$volume,dst=/data,readonly,volume-nocopy" `
        --entrypoint python $AppImage -I -B $ObjectMigrationCopier preflight --data /data `
        1>$outFile 2>$errFile
      $probeRc = $LASTEXITCODE
    } finally {
      $ErrorActionPreference = $saved
    }
    $probeOut = if (Test-Path -LiteralPath $outFile) { Get-Content -LiteralPath $outFile -ErrorAction SilentlyContinue } else { @() }
    $probeErr = if (Test-Path -LiteralPath $errFile) { Get-Content -LiteralPath $errFile -ErrorAction SilentlyContinue } else { @() }
  } finally {
    Remove-Item -LiteralPath $outFile, $errFile -Force -ErrorAction SilentlyContinue
  }

  $status = ''
  foreach ($line in @($probeOut)) {
    $s = [string]$line
    if ($s -match '^status=(.*)$') {
      $status = $matches[1].Trim()
    }
  }

  if ($probeRc -eq 0 -and ($status -ceq 'nothing' -or $status -ceq 'done')) {
    return
  }

  $errText = (@($probeErr) -join "`n")
  if ($probeRc -eq 2 -and $errText.Contains($ObjectMigrationCopier) -and $errText.Contains('No such file')) {
    $imageEnv = @(Invoke-Probe { docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' $AppImage })
    if (-not ($imageEnv -contains 'STORAGE_BUNDLED_SERVER=versitygw')) {
      return
    }
  }

  if ($probeRc -eq 0 -and ($status -ceq 'copy' -or $status -ceq 'swap')) {
    $what = if ($status -ceq 'swap') {
      'a migration of them stopped part way through its swap; the same command finishes it'
    } else {
      "this release's object store does not serve them"
    }
    Die "The app-data volume ($volume) still holds the files of the object store earlier releases bundled (MinIO), and ${what}: started now, uploads and every stored file (dataset images and audio, knowledge base documents, attachments, exports) would stay unavailable. $thenMsg"
  }

  $nonEmptyErr = @($probeErr | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ })
  $lastErr = if ($nonEmptyErr.Count -gt 0) { $nonEmptyErr[$nonEmptyErr.Count - 1] } else { '' }
  $detail = if ($probeRc -ne 0) {
    if ($lastErr) { "exit code ${probeRc}: $lastErr" } else { "exit code $probeRc" }
  } else {
    $shown = if ($status) { $status } else { 'none' }
    "unexpected answer '$shown'"
  }
  Die "Checking the app-data volume ($volume) for files of the earlier bundled object store (MinIO) did not answer ($detail); this release's object store stays off while they are there. $thenMsg"
}
