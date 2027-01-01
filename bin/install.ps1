<#
.SYNOPSIS
  Future AGI - self-hosted installer for Windows / PowerShell.

.DESCRIPTION
  PowerShell counterpart of bin/install. Sets up .env (a fresh install gets
  generated secrets; an existing install's values are never changed), runs
  docker compose pull + up, waits for health, and prints the URLs to open.
  Re-running is idempotent.

  The standalone install is docker-compose.yml: one app container plus
  Postgres and ClickHouse. -Distributed records COMPOSE_FILE=docker-compose.distributed.yml
  in .env, so later runs and a plain `docker compose` stay on the distributed stack.
  An existing install keeps its stack: moving one between standalone and distributed
  is refused, because its data does not carry over. So is a COMPOSE_FILE set in
  your shell that does not start the install's stack: Compose reads it over .env.

.PARAMETER Distributed
  Run the Distributed setup, one container per service
  (docker-compose.distributed.yml), instead of the Standalone one.

.PARAMETER FromSource
  Build the Future AGI images from this checkout instead of pulling them.
  Needed for a dev branch: published images are built from main.

.PARAMETER Force
  Continue past failed preflight checks (Docker memory, path visibility).

.PARAMETER SkipUserCreation
  Don't prompt for the first admin user.

.PARAMETER NoUp
  Bootstrap .env only; don't pull or start the stack.

.PARAMETER WipeVolumes
  Explicitly stop this Compose project and remove only its inventoried named
  volumes, including Kafka and collector spool state. Existing data is deleted.
  With -Distributed this is also how an existing standalone install becomes a distributed one.

.PARAMETER NonInteractive
  CI / unattended. Reads FAGI_ADMIN_EMAIL, FAGI_ADMIN_NAME,
  FAGI_ADMIN_PASSWORD from env if you want a user auto-created.

.PARAMETER NoTelemetry
  Turn deployment telemetry off: writes FUTURE_AGI_TELEMETRY_DISABLED=true to
  .env before anything starts
  (https://docs.futureagi.com/docs/self-hosting/configuration/telemetry).

.EXAMPLE
  .\bin\install.ps1
  .\bin\install.ps1 -Distributed
  .\bin\install.ps1 -FromSource
  .\bin\install.ps1 -NoUp
  .\bin\install.ps1 -WipeVolumes
  .\bin\install.ps1 -NonInteractive
  .\bin\install.ps1 -NoTelemetry
#>

[CmdletBinding()]
param(
  [Alias('Full')][switch]$Distributed,
  [switch]$FromSource,
  [switch]$Force,
  [switch]$SkipUserCreation,
  [switch]$NoUp,
  [switch]$WipeVolumes,
  [switch]$NonInteractive,
  [switch]$NoTelemetry
)

# Disable statement tracing so .env values and generated credentials are
# never echoed when invoked from a session with Set-PSDebug -Trace active.
Set-PSDebug -Trace 0
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0

$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $Root
. (Join-Path $PSScriptRoot 'lib/env.ps1')
. (Join-Path $PSScriptRoot 'lib/compose_state.ps1')
. (Join-Path $PSScriptRoot 'lib/secrets.ps1')
. (Join-Path $PSScriptRoot 'lib/ports.ps1')
. (Join-Path $PSScriptRoot 'lib/summary.ps1')
. (Join-Path $PSScriptRoot 'lib/build-local.ps1')
. (Join-Path $PSScriptRoot 'lib/startup.ps1')
. (Join-Path $PSScriptRoot 'lib/object-store.ps1')

$timestamp = (Get-Date -Format 'yyyyMMdd-HHmmss')
$LogFile = Join-Path $Root "install-$timestamp.log"

function Append-Log {
  param([string[]]$Lines)
  $utf8 = [System.Text.UTF8Encoding]::new($false)
  [System.IO.File]::AppendAllLines($LogFile, [string[]]$Lines, $utf8)
}

Append-Log @(
  "# Future AGI install log - $((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))",
  "# host: $(hostname), ps: $($PSVersionTable.PSVersion)",
  ""
)

function Say  { param([string]$Msg) Write-Host $Msg; Append-Log @($Msg) }
function Step { param([string]$Msg) Write-Host ""; Write-Host "==> $Msg" -ForegroundColor Blue; Append-Log @("", "==> $Msg") }
function Ok   { param([string]$Msg) Write-Host "  $([char]0x2713) $Msg" -ForegroundColor Green; Append-Log @("  [ok]   $Msg") }
function Warn { param([string]$Msg) Write-Host "  ! $Msg" -ForegroundColor Yellow; Append-Log @("  [warn] $Msg") }
function Die  { param([string]$Msg) Write-Host ""; Write-Host "$([char]0x2717) $Msg" -ForegroundColor Red; Append-Log @("[fail] $Msg"); exit 1 }

# A failed preflight check stops the install unless -Force was given.
function Fail-Preflight {
  param([string]$Msg)
  if ($Force) { Warn "$Msg (continuing: -Force)" } else { Die "$Msg (re-run with -Force to continue anyway)" }
}

# Windows PowerShell 5.1 turns a native command's redirected stderr into
# errors, which 'Stop' makes fatal. Probes that may fail run through this;
# their exit code is still in $LASTEXITCODE.
function Invoke-Probe {
  param([scriptblock]$Command)
  $saved = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try { & $Command 2>$null } finally { $ErrorActionPreference = $saved }
}

# ---- welcome ----
Write-Host ""
Write-Host "  +-------------------------------------------+" -ForegroundColor Blue
Write-Host "  |   Future AGI . self-hosted installer       |" -ForegroundColor Blue
Write-Host "  +-------------------------------------------+" -ForegroundColor Blue
$recordedDistributed = (Get-EnvValue 'COMPOSE_FILE') -like '*docker-compose.distributed.yml*'
if ($Distributed -or $recordedDistributed) {
  Write-Host "  mode: Distributed . one container per service" -ForegroundColor DarkGray
} else {
  Write-Host "  mode: Standalone . pass -Distributed for one container per service" -ForegroundColor DarkGray
}
Write-Host ""

# ---- preflight ----
Step "Preflight"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
  Die "docker not found in PATH. Install Docker Desktop: https://docs.docker.com/desktop/install/windows-install/"
}
& docker info *> $null
if ($LASTEXITCODE -ne 0) {
  Die "Docker is installed but the daemon isn't running. Start Docker Desktop and re-run."
}
Ok "Docker daemon reachable"

# The plugin, else a standalone docker-compose. Compose v2 and later, either
# way, print the configuration they will use ($ComposeRenders), which the
# project and telemetry checks below read. A docker-compose is v1 by its
# version, not its name; with v1, or a version that cannot be read, those
# checks are unknown.
$DcCmd = $null
$DcArgs = @()
$ComposeRenders = $true
& docker compose version *> $null
if ($LASTEXITCODE -eq 0) {
  $DcCmd = 'docker'
  $DcArgs = @('compose')
} elseif (Get-Command 'docker-compose' -ErrorAction SilentlyContinue) {
  $DcCmd = 'docker-compose'
  $standaloneVersion = "$(Invoke-Probe { & docker-compose version --short } | Select-Object -First 1)"
  if (-not (Test-ComposeVersionRenders $standaloneVersion.Trim())) {
    $ComposeRenders = $false
    Warn "Using legacy docker-compose v1. Consider upgrading to Compose v2 (built into Docker Desktop)."
  }
} else {
  Die "Neither 'docker compose' nor 'docker-compose' is available."
}
$DcText = (@($DcCmd) + $DcArgs) -join ' '
$composeVersion = & $DcCmd @DcArgs version --short 2>$null
Ok "Compose: $composeVersion"

function Invoke-Compose {
  & $DcCmd @DcArgs @args
}

# ---- .env ----
Step "Configuring .env"

if (-not (Test-Path '.env.example')) {
  Die ".env.example missing -- are you running this from the repo root?"
}

$envPath = Join-Path (Get-Location) '.env'
$envItem = Get-Item -LiteralPath $envPath -Force -ErrorAction SilentlyContinue
$envLinkTarget = $null
if ($null -ne [System.IO.FileInfo].GetProperty('LinkTarget')) {
  $envLinkTarget = ([System.IO.FileInfo]::new($envPath)).LinkTarget
}
$envIsLink = ($null -ne $envLinkTarget) -or ($null -ne $envItem -and $null -ne $envItem.LinkType)
if ($envIsLink) {
  if ([System.IO.Directory]::Exists($envPath)) {
    Die ".env points to a directory, not a file; remove or fix it and re-run .\bin\install.ps1"
  }
  $envProbeStream = $null
  try {
    $envProbeStream = [System.IO.File]::OpenRead($envPath)
  } catch {
    $envProbeEx = $_.Exception
    if ($null -ne $envProbeEx.InnerException) { $envProbeEx = $envProbeEx.InnerException }
    if ($envProbeEx -is [System.IO.FileNotFoundException] -or $envProbeEx -is [System.IO.DirectoryNotFoundException]) {
      Die ".env is a broken symlink; remove or fix it and re-run .\bin\install.ps1"
    }
    if ([System.IO.Directory]::Exists($envPath)) {
      Die ".env points to a directory, not a file; remove or fix it and re-run .\bin\install.ps1"
    }
  } finally {
    if ($null -ne $envProbeStream) { $envProbeStream.Dispose() }
  }
} elseif ($null -ne $envItem -and $envItem.PSIsContainer) {
  Die ".env is a directory, not a file; remove or rename it and re-run .\bin\install.ps1"
}

if (-not (Test-Path '.env')) {
  # Written through Write-EnvLines (no inherited BOM, owner-only permissions).
  Write-EnvLines ([System.IO.File]::ReadAllLines((Join-Path (Get-Location) '.env.example')))
  Ok "Created .env from .env.example"
} else {
  # A key counts as present when Compose would read it from .env (an indented,
  # `export KEY=` or `KEY: value` line too, but not a line inside a quoted
  # value that continues across lines), so the example's line never lands
  # after it and wins. Behind a quoted value that is never closed, an added
  # line would be part of that value.
  #
  # -NoTelemetry writes FUTURE_AGI_TELEMETRY_DISABLED below. When that write
  # would be refused, say so now, before the merge changes .env, so the
  # refusal's "(.env unchanged)" is true.
  if ($NoTelemetry) {
    $writeRefusal = Get-EnvWriteRefusal 'FUTURE_AGI_TELEMETRY_DISABLED'
    if ($writeRefusal) {
      Die "$writeRefusal`nFUTURE_AGI_TELEMETRY_DISABLED=true was not written to .env."
    }
  }
  # An .env that cannot be read is never taken for an empty one: the merge
  # would then write the example's defaults over it.
  try {
    $existingLines = @(Read-EnvLines)
  } catch {
    Die "Could not read .env ($($_.Exception.GetType().Name)); it was left unchanged."
  }
  $parsedEnv = Get-EnvAssignments $existingLines
  if ($null -ne $parsedEnv.Unclosed) { Die (Get-EnvUnclosedQuoteMessage $parsedEnv.Unclosed) }
  $existingKeys = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
  foreach ($assignment in $parsedEnv.Assignments) {
    [void]$existingKeys.Add($assignment.Key)
  }
  $added = 0
  $newLines = @() + $existingLines
  # Anchored to the PowerShell location, as in Read-EnvLines.
  foreach ($line in [System.IO.File]::ReadAllLines((Join-Path (Get-Location) '.env.example'))) {
    if ($line -match '^([A-Z][A-Z0-9_]*)=' -and -not $existingKeys.Contains($matches[1])) {
      $newLines += $line
      $added++
    }
  }
  if ($added -gt 0) {
    Write-EnvLines $newLines
    Ok ".env exists -- added $added new key(s) from .env.example"
  } else {
    Protect-EnvFile
    Ok ".env already exists (existing values preserved)"
  }
}

# ---- telemetry and unsafe settings ----
# Written before anything starts, so the first account's registration is
# never sent.
if ($NoTelemetry) {
  try {
    Set-EnvValue 'FUTURE_AGI_TELEMETRY_DISABLED' 'true'
  } catch {
    Die "$($_.Exception.Message)"
  }
  Ok "FUTURE_AGI_TELEMETRY_DISABLED=true written to .env"
}
# .env files made from an older .env.example turned this on.
if ((Get-EnvValue 'OSS_RETURN_PASSWORD_RESET_LINK') -eq 'true') {
  Warn "OSS_RETURN_PASSWORD_RESET_LINK=true hands password-reset links to anyone who can reach the API, so anyone can take over any account. Delete it from .env unless every user of this host is trusted (INSTALLATION.md > Reset a password)."
}
# Up to v1.68 this ran code evals inside the Distributed backend and workers.
if ((Get-EnvValue 'CODE_EXECUTOR_LOCAL_FALLBACK') -in 'true', '1', 'yes') {
  Warn "CODE_EXECUTOR_LOCAL_FALLBACK no longer has any effect: code evals, built-in ones such as Is JSON included, run only in the code-executor service and fail while it is not running (INSTALLATION.md > Code evals and the sandbox)."
}

# The command that re-runs this install with the switches it was given.
function Get-InstallRetryCommand {
  $command = '.\bin\install.ps1'
  if ($Distributed) { $command += ' -Distributed' }
  if ($FromSource) { $command += ' -FromSource' }
  if ($Force) { $command += ' -Force' }
  if ($SkipUserCreation) { $command += ' -SkipUserCreation' }
  if ($NoUp) { $command += ' -NoUp' }
  if ($WipeVolumes) { $command += ' -WipeVolumes' }
  if ($NoTelemetry) { $command += ' -NoTelemetry' }
  if ($NonInteractive) { $command += ' -NonInteractive' }
  return $command
}

# The telemetry state of the configuration Compose will use, as the
# telemetry notice found it: on, off or unknown.
$TelemetryRenderState = 'unknown'
# The services the configuration Compose will use defines, as the telemetry
# notice found them (none when it could not read them).
$TelemetryRenderServices = @()

# Stops, before anything starts, when the configuration Compose would use now
# (Render, from Get-ComposeRender) names another project than $projectName,
# whose volumes and secrets were checked. A later write to .env, or a render
# that failed before, can change what a compose override computes its name
# from. Reason, when given, says what changed.
function Assert-RenderProject {
  param($Render, [string]$Reason = '')
  if ($Render.Project -cne $projectName) {
    Die "Docker Compose would now run this install as project $($Render.Project), but the installer checked project $projectName for existing volumes and secrets$Reason. Nothing was started. Set COMPOSE_PROJECT_NAME in .env to the project you mean (a name: in a compose override also renames it), then re-run $(Get-InstallRetryCommand)"
  }
}

# What deployment telemetry sends, before any account (and so any admin
# email) exists, judged from the configuration Docker Compose will use (any
# off switch wins, as in the app: tfc/deployment_telemetry/config.py), never
# from the shell or .env by hand. Worded as the telemetry page,
# https://docs.futureagi.com/docs/self-hosting/configuration/telemetry.
function Show-TelemetryNotice {
  $url = Get-EnvValue 'FUTURE_AGI_TELEMETRY_URL'
  if (-not $url) { $url = 'https://api.futureagi.com' }
  $telemetryHost = ($url -replace '^[a-zA-Z][a-zA-Z0-9+.-]*://', '') -replace '/.*$', ''
  $hours = Get-EnvValue 'FUTURE_AGI_TELEMETRY_INTERVAL_HOURS'
  if (-not $hours) { $hours = 6 }
  Step "Telemetry"
  $script:TelemetryRenderState = 'unknown'
  $script:TelemetryRenderServices = @()
  $cause = ''
  $notChecked = @()
  $offKeys = @()
  $render = Get-ComposeRender
  if ($null -ne $render.Records) {
    # Read again here, after the secrets and the stack were written to .env: a
    # render that failed before may succeed now, and then names its project.
    Assert-RenderProject $render
    $script:TelemetryRenderServices = @($render.Records | ForEach-Object {
      $fields = "$_" -split ' '
      if ($fields.Count -ge 2 -and $fields[0] -ceq 'S') { $fields[1] }
    })
    $state = Get-ComposeTelemetryState $render.Records
    $script:TelemetryRenderState = $state.State
    $cause = $state.Cause
    $notChecked = @($state.NotChecked)
    $offKeys = @($state.OffKeys)
  } else {
    $cause = $render.Cause
  }
  if ($script:TelemetryRenderState -eq 'off') {
    Ok "Telemetry: off in the current Compose configuration ($($offKeys -join ', ')). Containers that read it send nothing."
    if (-not $NoTelemetry -and $null -eq $env:FUTURE_AGI_TELEMETRY_DISABLED) {
      Say "  Off by default (nothing is sent). To opt in, set FUTURE_AGI_ANALYTICS=true and FUTURE_AGI_TELEMETRY_DISABLED=false in .env."
    }
  } else {
    if ($script:TelemetryRenderState -eq 'unknown') {
      Warn "Telemetry: could not read the configuration Docker Compose will use ($cause), so the installer cannot confirm it is off."
      Say "  Check it once the stack runs: $DcText exec ${AppExecUserText}$AppService printenv DO_NOT_TRACK FUTURE_AGI_ANALYTICS FUTURE_AGI_TELEMETRY_DISABLED"
      Say "  Telemetry is opt-in. If it is on in your configuration:"
    }
    Say "  When the first account is created, this install registers with ${telemetryHost}:"
    Say "  instance id, version, deployment type, and the emails and domains of owners,"
    Say "  admins and staff/superuser accounts. Then it"
    Say "  sends usage counts every $hours h and content-free journey events, such as"
    Say "  sign-ins, API key creation and one per request made with a sign-in, an API"
    Say "  key, or an agent or MCP client header (including route template, method,"
    Say "  status, duration, auth method, a pseudonymous actor id, organization and"
    Say "  workspace ids). Recording an event starts a best-effort send; events not yet"
    Say "  sent are retried every 60 s by default. Never traces, prompts or other content."
    if ($env:DO_NOT_TRACK -or $env:FUTURE_AGI_ANALYTICS) {
      Say "  The app reads DO_NOT_TRACK and FUTURE_AGI_ANALYTICS from .env, not this shell."
    }
    Say "  Opt out: -NoTelemetry, or FUTURE_AGI_TELEMETRY_DISABLED=true in .env."
    Say "  With telemetry off, this install sends nothing, no registration included."
  }
  if ($notChecked.Count -gt 0) {
    Say "  Not checked (services the installer does not know, with no telemetry setting): $($notChecked -join ', ')"
  }
  Say "  Details: https://docs.futureagi.com/docs/self-hosting/configuration/telemetry"
}

# After `up`: telemetry in every container of Project, running or not. `up`
# recreates only this configuration's containers whose settings changed;
# others (orphans, services of other profiles) keep what they were created
# with. "Off in every container" needs the configuration and every container
# off, with none not checked; otherwise the containers that are on or not
# confirmed off are named. Containers of services the installer does not
# know, on another image and with no telemetry setting, are named as not
# checked.
function Show-TelemetryContainersNotice {
  param([string]$Project)
  $inventory = Get-ComposeInventory $Project
  if ($null -eq $inventory.Records) {
    Warn "Telemetry: could not inspect the containers of project $Project ($($inventory.Cause)), so the installer cannot confirm it is off in them."
    return
  }
  $state = Get-ComposeTelemetryState $inventory.Records
  $services = @($state.On) + @($state.Unresolved | Where-Object { @($state.On) -cnotcontains $_ })
  $notChecked = @($state.NotChecked)
  if ($state.State -eq 'off' -and $script:TelemetryRenderState -eq 'off' -and $notChecked.Count -eq 0) {
    Ok "Telemetry: off in every container of project $Project."
  } elseif ($services.Count -gt 0) {
    # Containers of services this configuration no longer defines are the
    # ones to remove; `up` recreates the others, which the stack still needs.
    # Without a render that lists the services, none is named for removal.
    $orphans = @()
    if (@($script:TelemetryRenderServices).Count -gt 0) {
      foreach ($record in @($inventory.Records)) {
        $fields = "$record" -split ' '
        if ($fields.Count -lt 9 -or $fields[0] -cne 'S') { continue }
        if ($services -cnotcontains $fields[1]) { continue }
        if (@($script:TelemetryRenderServices) -ccontains $fields[1]) { continue }
        if ($fields[8] -cne '-' -and $orphans -cnotcontains $fields[8]) { $orphans += $fields[8] }
      }
    }
    $removal = ''
    if ($orphans.Count -gt 0) {
      $removal = " Containers of services this configuration no longer has stay until removed: docker rm -f $($orphans -join ' ')."
    }
    Warn "Containers with telemetry on or not confirmed off: $($services -join ', ') (project $Project). They keep their settings until recreated with the same files and environment ($DcText up -d).$removal"
  } elseif ($state.State -eq 'unknown') {
    Warn "Telemetry: could not confirm it is off in the containers of project $Project ($($state.Cause))."
  }
  if ($notChecked.Count -gt 0) {
    Warn "Telemetry not checked (services the installer does not know, with no telemetry setting): $($notChecked -join ', ') (project $Project; containers: $(@($state.NotCheckedContainers) -join ', '))."
  }
}

# ---- this project's existing state ----
# Compose names volumes <project>_<volume> and labels containers with their
# project and service, so both show whether this project already holds an
# install, and of which stack. Deletion happens only behind the explicit
# -WipeVolumes switch and targets exact Compose volume names; no wildcard or
# broad Docker cleanup command is used.
# The environment, then .env, then the compose files' `name:`. Exported but
# empty, COMPOSE_PROJECT_NAME still wins over .env, and Compose then names the
# project after the compose files or the directory: with a name in .env,
# another project than the one .env records, whose volumes -WipeVolumes would
# delete. That is refused, as bin/update and bin/uninstall refuse it.
$shellProjectName = [Environment]::GetEnvironmentVariable('COMPOSE_PROJECT_NAME')
$recordedProjectName = Get-EnvValue 'COMPOSE_PROJECT_NAME'
if ($null -ne $shellProjectName -and $shellProjectName -ceq '' -and $recordedProjectName) {
  Die "COMPOSE_PROJECT_NAME is set but empty in your shell, so Docker Compose ignores .env's COMPOSE_PROJECT_NAME=$recordedProjectName and names the project after the compose file or the directory: the installer would act on that project, not the one .env records. If this is an unrelated export, run 'Remove-Item Env:COMPOSE_PROJECT_NAME' (and remove it wherever your profile or system settings set it) to use the name recorded in .env. If this checkout really belongs to that fallback project, write its name, non-empty, as COMPOSE_PROJECT_NAME in .env and remove the empty export."
}
$projectName = Get-ComposeEnvValue 'COMPOSE_PROJECT_NAME' 'futureagi'
$persistentVolumeSuffixes = @(
  'app-data',
  'postgres-data',
  'clickhouse-data',
  'minio-data',
  'redis-data',
  'rabbitmq-data',
  'peerdb-catalog-data',
  'peerdb-minio-data',
  'property-catalog-kafka-data',
  'fi-collector-data'
)
# Volumes and services only the distributed stack has. rabbitmq-data and a rabbitmq
# container come from releases before Redis carried live updates.
$distributedOnlyVolumeSuffixes = @('minio-data', 'redis-data', 'rabbitmq-data', 'peerdb-catalog-data',
                            'peerdb-minio-data', 'property-catalog-kafka-data', 'fi-collector-data')
$distributedOnlyServices = @('backend', 'worker', 'frontend', 'minio', 'redis', 'rabbitmq', 'temporal',
                      'fi-collector', 'agentcc-gateway', 'peerdb-server')
$existingVolumes = @()
foreach ($suffix in $persistentVolumeSuffixes) {
  $volumeName = "${projectName}_${suffix}"
  Invoke-Probe { docker volume inspect $volumeName } | Out-Null
  if ($LASTEXITCODE -eq 0) { $existingVolumes += $volumeName }
}
$wipe = $WipeVolumes -and $existingVolumes.Count -gt 0

# Postgres and object storage keep the password they were first started with
# in their volumes; CHANGEME-* placeholders next to existing volumes mean .env
# no longer holds it.
if (-not $WipeVolumes -and $existingVolumes.Count -gt 0 -and ((Test-Placeholder 'PG_PASSWORD') -or (Test-Placeholder 'MINIO_ROOT_PASSWORD'))) {
  Die "Existing project volumes use prior credentials. Set matching passwords or explicitly re-run with -WipeVolumes."
}

# ---- mode ----
# The standalone install is docker-compose.yml. The distributed stack is recorded as
# COMPOSE_FILE=docker-compose.distributed.yml in .env, which Compose reads by itself,
# so re-runs and a plain `docker compose up -d` stay on it. An existing
# install never changes stack: the two keep workflows, stored files and the
# Postgres -> ClickHouse sync in different places, so its data would not
# carry over. A refused switch leaves .env unchanged.
$composeFileSetting = Get-EnvValue 'COMPOSE_FILE'
$IsDistributed = [bool]$Distributed
$DistributedDetected = $false

# Services of this project's containers, running or not. '{{.Labels}}' keeps
# double quotes off the command line (PowerShell 5.1 drops them).
$projectServices = @()
foreach ($labels in @(Invoke-Probe { docker ps -a --filter "label=com.docker.compose.project=$projectName" --format '{{.Labels}}' })) {
  if ($labels -match '(^|,)com\.docker\.compose\.service=([^,]+)') { $projectServices += $matches[2] }
}

# What marks this project as a distributed install, if anything does.
$distributedSignal = ''
foreach ($suffix in $distributedOnlyVolumeSuffixes) {
  Invoke-Probe { docker volume inspect "${projectName}_${suffix}" } | Out-Null
  if ($LASTEXITCODE -eq 0) { $distributedSignal = "volume ${projectName}_${suffix}"; break }
}
if (-not $distributedSignal) {
  foreach ($svc in $distributedOnlyServices) {
    if ($projectServices -contains $svc) { $distributedSignal = "its $svc container"; break }
  }
}
$standaloneAppContainer = $projectServices -contains 'app'
Invoke-Probe { docker volume inspect "${projectName}_app-data" } | Out-Null
$standaloneAppVolume = ($LASTEXITCODE -eq 0)

if (-not $IsDistributed -and $composeFileSetting -like '*docker-compose.distributed.yml*') {
  $IsDistributed = $true
} elseif (-not $IsDistributed -and $distributedSignal) {
  # Installs made before the default became the single-app stack ran the
  # distributed stack from docker-compose.yml. Keep them there.
  $IsDistributed = $true
  $DistributedDetected = $true
}

# COMPOSE_FILE for the distributed stack is written by Save-Mode: at once for an
# existing distributed install, otherwise only once the preflight checks pass, so a
# refused -Distributed leaves .env as it was.
$newComposeSetting = ''
function Save-Mode {
  if ($script:newComposeSetting) {
    Set-EnvValue 'COMPOSE_FILE' $script:newComposeSetting
    $script:newComposeSetting = ''
  }
}

# A COMPOSE_FILE setting with its docker-compose.yml entry swapped for
# docker-compose.distributed.yml, other entries (overrides) kept. Returns ''
# when the setting lists no docker-compose.yml. Compose on Windows separates
# COMPOSE_FILE entries with ';'.
function Get-DistributedComposeSetting {
  param([string]$Setting)
  $found = $false
  $entries = @()
  foreach ($entry in ($Setting -split ';')) {
    if ($entry -match '(^|[\\/])docker-compose\.yml$') {
      $entry = $entry -replace 'docker-compose\.yml$', 'docker-compose.distributed.yml'
      $found = $true
    }
    $entries += $entry
  }
  if ($found) { $entries -join ';' } else { '' }
}

# The stack a COMPOSE_FILE setting starts: 'standalone' when it lists
# docker-compose.yml, 'distributed' when it lists docker-compose.distributed.yml,
# '' when it lists both (Compose merges them) or neither.
function Get-ComposeSettingStack {
  param([string]$Setting)
  $names = @($Setting -split ';' | ForEach-Object { ($_ -split '[\\/]')[-1] })
  $standalone = $names -contains 'docker-compose.yml'
  $distributed = $names -contains 'docker-compose.distributed.yml'
  if ($standalone -and -not $distributed) { 'standalone' }
  elseif ($distributed -and -not $standalone) { 'distributed' }
  else { '' }
}

$distributedSetting = ''
if ($IsDistributed) {
  $distributedSetting = $composeFileSetting
  if (-not $composeFileSetting) {
    $distributedSetting = 'docker-compose.distributed.yml'
    # An explicit COMPOSE_FILE switches off Compose's automatic loading of
    # docker-compose.override.yml, so carry an existing override along.
    if (Test-Path 'docker-compose.override.yml') { $distributedSetting += ';docker-compose.override.yml' }
    $newComposeSetting = $distributedSetting
  } elseif ($composeFileSetting -notlike '*docker-compose.distributed.yml*') {
    $distributedSetting = Get-DistributedComposeSetting $composeFileSetting
    if (-not $distributedSetting) {
      Die "COMPOSE_FILE=$composeFileSetting in .env lists no docker-compose.yml, so the installer cannot point it at the distributed stack. Add docker-compose.distributed.yml to it yourself, then re-run .\bin\install.ps1."
    }
    $newComposeSetting = $distributedSetting
  }
}

# A wipe removes this project's containers and volumes first, so there is
# nothing left to strand.
if ($IsDistributed -and -not $wipe) {
  if ($standaloneAppContainer -and $distributedSignal) {
    # The data is a distributed install's: keep plain `docker compose` on it.
    Save-Mode
    Die "Project $projectName holds a distributed install ($distributedSignal) and also a Standalone app container. That happens when a plain 'docker compose up -d' starts the new docker-compose.yml against an older distributed install. Your data is in the distributed stack's volumes, and .env now records COMPOSE_FILE=$distributedSetting. Remove the stray container, then re-run .\bin\install.ps1: docker compose -f docker-compose.yml -p $projectName rm -sf app"
  } elseif (($standaloneAppContainer -or $standaloneAppVolume) -and -not $distributedSignal) {
    $hint = ''
    if (-not $Distributed) { $hint = ' If you did not ask for the distributed stack, delete the COMPOSE_FILE line from .env and re-run .\bin\install.ps1.' }
    Die "Project $projectName already holds a standalone install. Moving an existing install to the distributed stack is not supported: its data would not carry over. Back up first (INSTALLATION.md > Backups), then re-run with -Distributed -WipeVolumes, which deletes this install's data. To run the distributed stack next to this install, use a second checkout with another COMPOSE_PROJECT_NAME.$hint"
  }
}

# Compose takes COMPOSE_FILE from the shell over .env, so a value set there
# picks the stack of every compose command below, whatever .env records. It
# has to start the stack chosen above, or the install stops before it records
# the stack, wipes volumes or generates secrets. The refusals above come
# first: whatever the shell sets, they stand.
$shellComposeFile = [Environment]::GetEnvironmentVariable('COMPOSE_FILE')
if ($null -ne $shellComposeFile) {
  $installStack, $stackFile, $otherFile = 'standalone', 'docker-compose.yml', 'docker-compose.distributed.yml'
  if ($IsDistributed) {
    $installStack, $stackFile, $otherFile = 'distributed', 'docker-compose.distributed.yml', 'docker-compose.yml'
  }
  $shellStack = Get-ComposeSettingStack $shellComposeFile
  if ($shellStack -ne $installStack) {
    # A plain re-run chooses from .env and the volumes, which may not record
    # -Distributed yet.
    $rerun = '.\bin\install.ps1'
    if ($Distributed) { $rerun += ' -Distributed' }
    $shellHint = ''
    if ($shellStack -eq 'standalone') {
      $shellHint = " To keep your other compose files, set COMPOSE_FILE=$(Get-DistributedComposeSetting $shellComposeFile) instead."
    } elseif ($shellStack -eq 'distributed' -and -not $standaloneAppContainer -and -not $standaloneAppVolume) {
      $shellHint = ' For the distributed stack, run .\bin\install.ps1 -Distributed.'
    }
    Die "COMPOSE_FILE=$shellComposeFile is set in your shell, and Docker Compose uses it instead of .env. The installer chose the $installStack stack for project $projectName, which takes $stackFile without $otherFile. Run 'Remove-Item Env:COMPOSE_FILE' (and remove it wherever your profile or system settings set it), then re-run $rerun.$shellHint"
  }
}

if ($IsDistributed) {
  $ComposePath = 'docker-compose.distributed.yml'
  $AppService = 'backend'
  # An existing distributed install is recorded at once, so that a plain
  # `docker compose up -d` can no longer start the default file against it.
  if ($distributedSignal) { Save-Mode }
  if ($DistributedDetected) {
    Warn "Existing distributed install detected ($distributedSignal); staying on the distributed stack."
    Warn "  Recorded COMPOSE_FILE=$distributedSetting in .env, so plain 'docker compose' commands use it too."
    Warn "  Moving an existing install to the standalone stack is not supported: see INSTALLATION.md > Switching between Standalone and Distributed."
  }
  if ($standaloneAppVolume -and -not $wipe) {
    Warn "Volume ${projectName}_app-data belongs to a standalone install; the distributed stack does not use it."
  }
  Ok "Mode: Distributed (COMPOSE_FILE=$distributedSetting)"
} else {
  $ComposePath = 'docker-compose.yml'
  $AppService = 'app'
  if ($composeFileSetting) {
    Ok "Mode: Standalone, with COMPOSE_FILE=$composeFileSetting from .env"
  } else {
    Ok "Mode: Standalone (docker-compose.yml) -- pass -Distributed for one container per service"
  }
}
$AppExecUserArgs = @()
if ($AppService -eq 'app') { $AppExecUserArgs = @('--user', '10001') }
$AppExecUserText = if ($AppService -eq 'app') { '--user 10001 ' } else { '' }
if ($shellComposeFile) {
  Ok "Compose uses COMPOSE_FILE=$shellComposeFile from your shell, which selects the same stack"
}
if (-not (Test-Path $ComposePath)) {
  Die "$ComposePath missing -- are you running this from a complete checkout?"
}

# ---- source image tags (-FromSource) ----
# They reach the telemetry notice through the environment: a compose override
# can compute a project name or a telemetry setting from them (name:
# ${FUTURE_AGI_VERSION:-futureagi}), so the render the notice reads and the
# project check see the configuration the stack will start with. They are
# written to .env only once the build has succeeded, so a failed build or an
# interrupt (Ctrl+C at the account prompt) leaves .env's tags as they were. A
# tag the shell already sets wins, as it does for Compose.
$SourceTagKeys = @()
if ($FromSource) {
  $SourceTagKeys = @('FUTURE_AGI_VERSION', 'CODE_EXECUTOR_VERSION')
  if ($IsDistributed) {
    # The distributed stack tags these images separately.
    $SourceTagKeys += @('FRONTEND_VERSION', 'AGENTCC_GATEWAY_VERSION', 'FI_COLLECTOR_VERSION')
  }
  # Refuse now, not after the build, when .env cannot take a tag.
  foreach ($key in $SourceTagKeys) {
    $refusal = Get-EnvWriteRefusal $key
    if ($refusal) { Die "Cannot write $key to .env: $refusal" }
  }
}

# Runs Command with each source tag set to `local` in the environment, unless
# the shell sets it already; those are removed again when Command ends.
function Invoke-WithSourceTags {
  param([scriptblock]$Command)
  $added = @()
  try {
    foreach ($key in $SourceTagKeys) {
      if ($null -eq [Environment]::GetEnvironmentVariable($key)) {
        [Environment]::SetEnvironmentVariable($key, 'local')
        $added += $key
      }
    }
    & $Command
  } finally {
    foreach ($key in $added) {
      Remove-Item -LiteralPath "Env:$key" -ErrorAction SilentlyContinue
    }
  }
}

# ---- the configuration Compose will use ----
# Rendered as the final `up` will see it: this directory, the shell and .env,
# and the stack chosen above (COMPOSE_FILE from the shell when it is set
# there, else the setting Save-Mode will write). Its project has to be the
# one whose volumes were inventoried above, or the wipe and the secrets below
# would belong to another project. Without a render that cannot be checked,
# so a pending wipe stops here.
$renderComposeFile = ''
if ($null -eq $shellComposeFile) { $renderComposeFile = $newComposeSetting }
$installRender = Invoke-WithSourceTags { Get-ComposeRender $renderComposeFile }
if ($null -ne $installRender.Records) {
  if ($installRender.Project -cne $projectName) {
    Die "Docker Compose would run this install as project $($installRender.Project), but the installer checked project $projectName for existing volumes and secrets (COMPOSE_PROJECT_NAME from your shell or .env, else futureagi). Nothing was wiped and no secrets were written. Set COMPOSE_PROJECT_NAME in .env to the project you mean (a name: in a compose override also renames it), then re-run $(Get-InstallRetryCommand)"
  }
  if ($NoTelemetry) {
    $installState = Get-ComposeTelemetryState $installRender.Records
    if ($installState.State -eq 'on') {
      Warn "Telemetry stays on in the configuration Docker Compose will use, for $($installState.On -join ', '), although .env now has FUTURE_AGI_TELEMETRY_DISABLED=true."
    } elseif ($installState.State -eq 'unknown') {
      Warn "The configuration Docker Compose will use does not confirm telemetry is off ($($installState.Cause)), although .env now has FUTURE_AGI_TELEMETRY_DISABLED=true."
    }
    if ($installState.State -ne 'off') {
      Warn "  Possible causes: FUTURE_AGI_TELEMETRY_DISABLED, DO_NOT_TRACK or FUTURE_AGI_ANALYTICS set in your shell, an env file listed in COMPOSE_ENV_FILES, or a compose override that sets one of them."
      $exportedTelemetryVars = @()
      foreach ($telemetryVar in @('FUTURE_AGI_TELEMETRY_DISABLED', 'DO_NOT_TRACK', 'FUTURE_AGI_ANALYTICS')) {
        if ($null -ne [Environment]::GetEnvironmentVariable($telemetryVar)) {
          $exportedTelemetryVars += $telemetryVar
        }
      }
      if ($exportedTelemetryVars.Count -gt 0) {
        $clearTelemetryCmds = @($exportedTelemetryVars | ForEach-Object { "Remove-Item Env:$_" })
        Warn "  Exported in your shell: $($exportedTelemetryVars -join ', '). Clear with: $($clearTelemetryCmds -join '; ')"
      }
    }
  }
} elseif ($wipe) {
  Die "Could not read the configuration Docker Compose will use ($($installRender.Cause)), so the installer cannot confirm which project's volumes the wipe would delete. Nothing was wiped and no secrets were written. Fix that ('$DcText config' shows the error; Compose v1 cannot do this, Compose v2 can), then re-run $(Get-InstallRetryCommand)"
} else {
  Warn "Could not read the configuration Docker Compose will use ($($installRender.Cause)); its project name and telemetry settings are not checked."
}

# ---- wipe volumes ----
if ($WipeVolumes) {
  if ($existingVolumes.Count -eq 0) {
    Ok "No existing project volumes found; nothing to wipe"
  } else {
    Step "Wiping explicitly requested project volumes"
    # Stop only the Compose project the check above verified (--remove-orphans
    # also takes the other stack's containers), named with -p and with the same
    # compose files that check rendered, so the ambient selection (another
    # project's name in a compose.yaml, say) cannot decide what goes down.
    $downArgs = @('-p', $projectName, 'down', '--remove-orphans')
    $downExit = 1
    $savedComposeFile = [Environment]::GetEnvironmentVariable('COMPOSE_FILE')
    try {
      if ($renderComposeFile) { $env:COMPOSE_FILE = $renderComposeFile }
      Invoke-Compose @downArgs
      $downExit = $LASTEXITCODE
    } finally {
      # Back to what the shell had: removed when it had none.
      if ($renderComposeFile) {
        if ($null -eq $savedComposeFile) {
          Remove-Item Env:COMPOSE_FILE -ErrorAction SilentlyContinue
        } else {
          $env:COMPOSE_FILE = $savedComposeFile
        }
      }
    }
    if ($downExit -ne 0) {
      Die "Could not stop the existing Compose project before the requested volume wipe."
    }
    foreach ($volumeName in $existingVolumes) {
      $removeOutput = & docker volume rm $volumeName 2>&1
      if ($LASTEXITCODE -ne 0) {
        Die "Could not remove requested volume $volumeName`: $removeOutput"
      }
      Append-Log @("removed volume: $volumeName")
    }
    Ok "Removed $($existingVolumes.Count) inventoried project volume(s), including Kafka/spool state when present"
  }
}

# ---- secrets ----
# A fresh install has no volumes of this project (bin/lib/secrets.ps1 says
# what each kind of install gets).
$freshInstall = ($existingVolumes.Count -eq 0) -or $wipe
Write-Secrets $freshInstall $IsDistributed $projectName
# An upgraded install keeps the UI and LLM gateway on every interface when
# they listen there now, and a Standalone one the network its Python code
# evals had; a new one publishes the UI and gateway on this machine only
# (bin/lib/ports.ps1). Wiped volumes do not make an install new: its unset binds
# stay unset.
if (-not $wipe) {
  Set-UpgradeWideBinds $projectName
  if (-not $freshInstall) {
    if (-not $IsDistributed) { Set-UpgradeEvalNetwork $projectName }
  } else {
    Set-NewInstallLoopbackBinds
  }
}

# The code sandbox security profile is an AppArmor profile, which bin/install
# loads on a Linux host; Windows has none to load.
Ok "Code sandbox security profile: not available on Windows (AppArmor is Linux-only); nothing to load here."

# ---- port preflight ----
Step "Checking host ports"
Test-HostPorts $IsDistributed $projectName

if ($NoUp) {
  Save-Mode
  Show-TelemetryNotice
  if ($TelemetryRenderState -ne 'on') {
    $noUpInventory = Get-ComposeInventory $projectName
    if ($null -ne $noUpInventory.Records -and @($noUpInventory.Records).Count -gt 0) {
      Show-TelemetryContainersNotice $projectName
    }
  }
  Step "Done (-NoUp)"
  if ($FromSource) { Warn "-FromSource builds nothing with -NoUp; re-run without -NoUp to build." }
  Say "  .env is ready. Bring up the stack with:"
  Say "    $DcText up -d"
  exit 0
}

# ---- Docker VM preflight ----
# Measured from inside a throwaway container: Docker Desktop runs in a VM
# (WSL 2 or Hyper-V) and the stack gets the VM's memory, not the host's.
Step "Checking the Docker VM"

$ProbeImage = 'busybox:1.37'
if ($IsDistributed) {
  $needMb = 5600; $wantMb = 11500; $wantCpu = 4; $needGb = 6; $wantGb = 12; $modeLabel = 'The distributed stack'
} else {
  $needMb = 2800; $wantMb = 3584; $wantCpu = 2; $needGb = 3; $wantGb = 4; $modeLabel = 'The standalone install'
}
# A VM reports a little less than its configured size (kernel reserve), so
# the thresholds sit just under a 3 / 4 GB (default) and 6 / 12 GB (distributed) VM.

function Get-ResizeHint {
  param([int]$Cpus, [int]$Gb)
  "Docker Desktop on WSL 2: set memory=${Gb}GB and processors=$Cpus under [wsl2] in %UserProfile%\.wslconfig, then 'wsl --shutdown'. On Hyper-V: Settings > Resources"
}

$vmMemMb = $null
$vmCpus = $null
$VmArch = ''
$probe = @(Invoke-Probe { docker run --rm $ProbeImage sh -c 'free -m; echo nproc $(nproc); echo arch $(uname -m)' })
$vmProbeRan = ($LASTEXITCODE -eq 0 -and $probe.Count -gt 0)
if ($vmProbeRan) {
  foreach ($line in $probe) {
    if ($line -match '^Mem:\s+(\d+)') { $vmMemMb = [int]$matches[1] }
    elseif ($line -match '^nproc\s+(\d+)') { $vmCpus = [int]$matches[1] }
    elseif ($line -match '^arch\s+(\S+)') { $VmArch = $matches[1] }
  }
} else {
  Warn "Could not run a $ProbeImage probe container (offline?); skipping the memory, CPU and path checks"
}

switch -Regex ($VmArch) {
  '^(x86_64|amd64)$' { $VmArch = 'amd64'; break }
  '^(aarch64|arm64)$' { $VmArch = 'arm64'; break }
  '^$' { break }
  default { Fail-Preflight "Docker runs on $VmArch; Future AGI runs on amd64 and arm64 only" }
}

if ($vmProbeRan) {
  if ($null -eq $vmMemMb) {
    Warn "Could not read the Docker VM's memory; skipping the memory check"
  } elseif ($vmMemMb -lt $needMb) {
    $tooSmall = "Docker has $vmMemMb MB of memory. $modeLabel needs at least $needGb GB ($wantGb GB recommended). Fix: $(Get-ResizeHint $wantCpu $wantGb)"
    if ($IsDistributed -and -not $freshInstall) {
      # Never block an upgrade of an install that already runs here.
      Warn "$tooSmall. Continuing, since this project already holds a distributed install; expect containers to be killed for lack of memory."
    } else {
      $alt = ''
      if ($Distributed) {
        $alt = ', or run the standalone install (.\bin\install.ps1 without -Distributed), which needs 3 GB'
      } elseif ($IsDistributed) {
        $alt = ', or install the standalone stack instead: delete the COMPOSE_FILE line from .env and re-run .\bin\install.ps1'
      }
      Fail-Preflight "$tooSmall$alt"
    }
  } elseif ($vmMemMb -lt $wantMb) {
    Warn "Docker has $vmMemMb MB of memory; $wantGb GB is recommended. $(Get-ResizeHint $wantCpu $wantGb)"
  } else {
    Ok "Docker VM: $vmMemMb MB memory, $vmCpus CPU(s), $VmArch"
  }
  if ($null -ne $vmCpus -and $vmCpus -lt $wantCpu) {
    Warn "Docker has $vmCpus CPU(s); $wantCpu+ recommended. $(Get-ResizeHint $wantCpu $wantGb)"
  }
  # The frontend build alone can take up to 8 GB of Node heap.
  if ($FromSource -and $null -ne $vmMemMb -and $vmMemMb -lt 7600) {
    Warn "Building from source wants an 8 GB Docker VM (the frontend build is memory-hungry); $vmMemMb MB may run out."
  }

  # Bind mounts come from this checkout. Docker Desktop shares only the paths
  # in its file-sharing list; anything else fails or mounts empty.
  Invoke-Probe { docker run --rm -v "${Root}:/probe:ro" $ProbeImage test -f /probe/.env.example } | Out-Null
  if ($LASTEXITCODE -eq 0) {
    Ok "Checkout is visible to Docker"
  } else {
    Fail-Preflight "Docker cannot see $Root, so the stack's bind mounts would be empty. Move the checkout under your user folder, or add the path under Docker Desktop > Settings > Resources > File sharing"
  }
}

# Every preflight check passed, so -Distributed can be recorded now.
Save-Mode

# ---- collect first-user creds (up-front so the rest runs unattended) ----
# The telemetry notice comes first: the first account's email is part of the
# registration.
Invoke-WithSourceTags { Show-TelemetryNotice }

# Terminal input carries raw bytes, so a stray escape sequence (Shift+Tab emits
# ESC [ Z) travels into create_user and the sign-in banner.
$EmailPattern = '^[A-Za-z0-9.!#$%&''*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$'

function Remove-ControlChars {
  param([string]$Value)
  if (-not $Value) { return $Value }
  return ($Value -replace '[\p{Cc}]', '')
}

$UserEmail = $null
$UserName  = $null
$UserPass  = $null
$AccountSkipped = 'skipped'
$AccountCreated = 'created'
$AccountExists  = 'exists'
$AccountFailed  = 'failed'
$GateContainers = 'containers to start'
$AccountState = $AccountSkipped

function Read-Plain {
  param([string]$Prompt, [switch]$Secret)
  if ($Secret) {
    $sec = Read-Host -Prompt $Prompt -AsSecureString
    [System.Net.NetworkCredential]::new('', $sec).Password
  } else {
    Read-Host -Prompt $Prompt
  }
}

if (-not $SkipUserCreation -and -not $NonInteractive) {
  Step "Create your first account"
  Say "  Press Enter on email to skip and create the user later via:"
  $manageExecUser = if ($AppService -eq 'app') { '--user 10001 ' } else { '' }
  Say "    $DcText exec ${manageExecUser}$AppService python manage.py create_user"
  Say ""

  while ($true) {
    $UserEmail = Remove-ControlChars (Read-Plain "  Email")
    if (-not $UserEmail) { Say "  skipped -- no user will be created"; break }
    if ($UserEmail -match $EmailPattern) { break }
    Warn "  '$UserEmail' doesn't look like an email -- try again"
  }

  if ($UserEmail) {
    while (-not $UserName) {
      $UserName = Remove-ControlChars (Read-Plain "  Name")
      if (-not $UserName) { Warn "  name can't be empty" }
    }
    while ($true) {
      $UserPass = Read-Plain "  Password" -Secret
      if ($UserPass.Length -lt 8) {
        Warn "  password must be at least 8 characters"
        $UserPass = $null
        continue
      }
      $confirm = Read-Plain "  Confirm" -Secret
      if ($UserPass -ne $confirm) {
        Warn "  passwords don't match -- try again"
        $UserPass = $null
        continue
      }
      break
    }
    Ok "Captured. Account will be created once the backend is healthy."
  }
} elseif ($NonInteractive) {
  if ($env:FAGI_ADMIN_EMAIL -and $env:FAGI_ADMIN_NAME -and $env:FAGI_ADMIN_PASSWORD) {
    $UserEmail = Remove-ControlChars $env:FAGI_ADMIN_EMAIL
    $UserName  = Remove-ControlChars $env:FAGI_ADMIN_NAME
    $UserPass  = $env:FAGI_ADMIN_PASSWORD
    Step "Using FAGI_ADMIN_* from environment for first-user creation"
  } else {
    Step "Non-interactive: skipping first-user creation"
    Say "  Set FAGI_ADMIN_EMAIL, FAGI_ADMIN_NAME, FAGI_ADMIN_PASSWORD to auto-create."
  }
}

# ---- build from source (-FromSource) ----
# Published images are built from main, so a checkout of another branch
# needs its own: build each Future AGI image from this checkout, tag it
# `local` (bin/lib/build-local.ps1), and point the stack at that tag.
if ($FromSource) {
  Step "Building images from this checkout"
  Build-LocalImages $IsDistributed
  # Code evaluations run in this sandbox; Compose would otherwise pull the
  # published code-executor:latest, which may not start under this checkout's
  # non-root, read-only settings.
  Build-LocalCodeExecutor
  foreach ($key in $SourceTagKeys) { Set-EnvValue $key 'local' }
  Ok "FUTURE_AGI_VERSION=local and CODE_EXECUTOR_VERSION=local written to .env"
}

# ---- pull ----
Step "Pulling images"

# Service and image of every service in the resolved compose file, and the
# services with a `build:` section, in its order.
$serviceImages = @()
$buildableServices = @()
if ($null -ne $installRender.Records) {
  foreach ($record in @($installRender.Records)) {
    $fields = "$record" -split ' '
    if ($fields.Count -lt 4 -or $fields[0] -cne 'S') { continue }
    # A build-only service has no image to pull.
    if ($fields[2] -cne '-') {
      $serviceImages += [pscustomobject]@{ Service = $fields[1]; Image = $fields[2] }
    }
    if ($fields[3] -ceq '1') { $buildableServices += $fields[1] }
  }
}
if ($serviceImages.Count -eq 0 -and $buildableServices.Count -eq 0) {
  $inServices = $false
  $service = $null
  foreach ($line in @(Invoke-Probe { & $DcCmd @DcArgs config })) {
    if ($line -match '^services:') { $inServices = $true; continue }
    if ($line -match '^\S') { $inServices = $false }
    if (-not $inServices) { continue }
    if ($line -match '^  ([^\s:][^:]*):\s*$') {
      $service = $matches[1]
    } elseif ($service -and $line -match '^    image: (.+)$') {
      $serviceImages += [pscustomobject]@{ Service = $service; Image = $matches[1].Trim().Trim('"') }
    } elseif ($service -and $line -match '^    build:') {
      $buildableServices += $service
    }
  }
}

# Images tagged `local` are built from this checkout (-FromSource, or the
# distributed stack's fi-collector) and are never pulled. The distributed stack also skips
# anything it builds itself; the standalone install pulls every other image, so
# a failed pull can never turn into a surprise source build.
# bin/update pins the distributed stack's fi-collector to a published release
# (FI_COLLECTOR_VERSION in .env). A pinned fi-collector is pulled like every
# other published image and never built: a build from this checkout would
# replace the verified release image under the release's tag. Whether it is
# pinned comes from the image Compose resolved for it above, which reads the
# shell over .env, and .env with its quotes, comments and `export ` lines;
# -FromSource always builds.
$collectorImage = @($serviceImages | Where-Object { $_.Service -eq 'fi-collector' } | ForEach-Object { $_.Image }) | Select-Object -First 1
$collectorPinned = [bool]($IsDistributed -and -not $FromSource -and $collectorImage -and
  $collectorImage -clike 'futureagi/fi-collector:?*' -and $collectorImage -cne 'futureagi/fi-collector:local')
# Every other service with `build:` (one a docker-compose.override.yml adds,
# say) is still built from this checkout, by name, before the stack starts.
# Services sharing the pinned image (fi-property-catalog-consumer) are not.
$buildServices = @()
if ($collectorPinned) {
  $sharesPin = @($serviceImages | Where-Object { $_.Image -ceq $collectorImage } | ForEach-Object { $_.Service })
  $buildServices = @($buildableServices | Where-Object { $sharesPin -cnotcontains $_ })
}
$pullArgs = @('pull')
if ($IsDistributed -and -not $collectorPinned) {
  $pullHelp = (& $DcCmd @DcArgs pull --help 2>&1 | Out-String)
  if ($pullHelp -match '--ignore-buildable') {
    $pullArgs += '--ignore-buildable'
  }
}
$pullServices = @()
foreach ($entry in $serviceImages) {
  # Built by name before the stack starts.
  if ($buildServices -ccontains $entry.Service) { continue }
  if (-not $entry.Image.EndsWith(':local')) {
    $pullServices += $entry.Service
    continue
  }
  # fi-collector:local has a build: section in the distributed stack; anything
  # else tagged `local` exists only after -FromSource.
  if ($entry.Image -eq 'futureagi/fi-collector:local') { continue }
  Invoke-Probe { docker image inspect $entry.Image } | Out-Null
  if ($LASTEXITCODE -ne 0) {
    Fail-Preflight "$($entry.Image) is not built yet. Re-run with -FromSource to build it from this checkout, or set its tag in .env (FUTURE_AGI_VERSION, or CODE_EXECUTOR_VERSION for the code executor) back to a published release"
  }
}
if ((Get-EnvValue 'FUTURE_AGI_VERSION') -eq 'local' -and -not $FromSource) {
  Say "  FUTURE_AGI_VERSION=local: using the images last built by -FromSource"
}
if ($pullServices.Count -eq 0) {
  Warn "Could not list the stack's images; docker compose up will pull any that are missing"
} else {
  $pullArgs += $pullServices
  Append-Log @("running: $DcText $($pullArgs -join ' ')")
  Invoke-Compose @pullArgs
  if ($LASTEXITCODE -ne 0) {
    # A release that predates an image (futureagi/standalone, say) has no tag
    # for it on Docker Hub. Building from the checkout still works.
    $appPull = $serviceImages | Where-Object { $_.Service -eq $AppService } | Select-Object -First 1
    if ($appPull -and -not $appPull.Image.EndsWith(':local')) {
      Invoke-Probe { docker manifest inspect $appPull.Image } | Out-Null
      if ($LASTEXITCODE -ne 0) {
        $fromSourceCmd = '.\bin\install.ps1 -FromSource'
        if ($Distributed) { $fromSourceCmd += ' -Distributed' }
        Die "docker compose pull failed: Docker Hub has no $($appPull.Image) (not published for this release, or Docker Hub is unreachable). Build the images from this checkout instead: $fromSourceCmd"
      }
    }
    Die "docker compose pull failed; the output above names the image. Check the network, Docker Hub's pull rate limit and disk space (docker system df), then try again."
  }
  Ok "Images pulled"
}

# Published images may not match the Docker VM's CPU; Docker then emulates
# them, which is much slower (first boot can take 20+ minutes).
$appEntry = $serviceImages | Where-Object { $_.Service -eq $AppService } | Select-Object -First 1
if ($appEntry -and $VmArch) {
  $imageArch = (Invoke-Probe { docker image inspect --format '{{.Architecture}}' $appEntry.Image } | Select-Object -First 1)
  if ($imageArch -and $imageArch -ne $VmArch) {
    Warn "$($appEntry.Image) is built for $imageArch but Docker runs on $VmArch, so it runs under emulation."
    Warn "  Expect a slower stack and a first boot of 20+ minutes. .\bin\install.ps1 -FromSource builds native images."
  }
}

# An integer setting from .env (Default when unset) within [Min,Max]; anything
# else stops the install, naming the setting.
function Get-BoundedEnvInt {
  param(
    [string]$Var,
    [int]$Default,
    [int]$Min,
    [int]$Max
  )
  $raw = Get-EnvValue $Var
  if (-not $raw) { $raw = [string]$Default }
  $value = 0
  if (-not [int]::TryParse($raw, [ref]$value) -or $value -lt $Min -or $value -gt $Max) {
    Die "$Var must be an integer in [$Min,$Max] (got '$raw')"
  }
  return $value
}

# ---- legacy object store check ----
if (-not $IsDistributed) {
  $standaloneImage = if ($appEntry) { $appEntry.Image } else { '' }
  Assert-StandaloneLegacyObjectStore -AppImage $standaloneImage -ProjectName $projectName -RetryCommand (Get-InstallRetryCommand)
}

# ---- bring up ----
Step "Starting the stack"
if ($IsDistributed) {
  # How long the schema migrations (postgres-schema-bootstrap) may run: an
  # upgrade of a large database applies them for longer than any fixed wait.
  $migrationTimeout = Get-BoundedEnvInt 'INSTALL_MIGRATION_TIMEOUT_SECONDS' 14400 600 86400
  # --build rebuilds fi-collector from this checkout, so a stale image tag
  # doesn't carry old source into a new install. A pinned fi-collector was
  # pulled above, so every other service with `build:` is built by name first
  # and the stack starts with --no-build, which never rebuilds the pinned image.
  $buildFlag = if ($collectorPinned) { '--no-build' } else { '--build' }
  if ($buildServices.Count -gt 0) {
    Append-Log @("running: $DcText build $($buildServices -join ' ')")
    Invoke-Compose build @buildServices
    if ($LASTEXITCODE -ne 0) {
      Die "docker compose build $($buildServices -join ' ') failed; the output above names the error. Fix it, then re-run .\bin\install.ps1."
    }
  }
  # One attempt, as in bin/e2e: replaying compose up can rerun an exited schema
  # or mirror job after an uncertain write. Inspect retained state before resuming.
  # Preserve services omitted by an upgrade; legacy retirement is an explicit step.
  # That one `up` runs in the background while lib/startup.ps1 reports the
  # schema migrations' progress: they may run INSTALL_MIGRATION_TIMEOUT_SECONDS,
  # and the rest of the stack then has 1200 s to report running/healthy.
  $started = Start-DistributedStack -BuildFlag $buildFlag -MigrationTimeout $migrationTimeout -ReadyTimeout 1200
  if (-not ($started -is [bool] -and $started)) {
    Die "docker compose startup failed or timed out; partial state retained, no automatic retry. Inspect 'docker compose ps -a' and 'docker compose logs' before explicitly resuming."
  }
} else {
  # No --wait: the app's first boot runs the migrations, and the readiness
  # loop below reports their progress and fails fast on a crash loop.
  Invoke-Compose up -d
  if ($LASTEXITCODE -ne 0) {
    Die "docker compose up failed; partial state retained. Inspect 'docker compose ps -a' and 'docker compose logs app'."
  }
}
Ok "Containers started"

# Services an upgrade dropped keep running until removed (`up` runs without
# --remove-orphans on purpose). RabbitMQ left the distributed stack when Redis took
# over live updates.
if ($IsDistributed -and ($projectServices -contains 'rabbitmq')) {
  Warn "RabbitMQ is no longer part of the distributed stack (Redis carries live updates), but its container is still here."
  Warn "  Once the stack is healthy, remove it with: $DcText up -d --remove-orphans"
  Warn "  Its data volume stays until you delete it: docker volume rm ${projectName}_rabbitmq-data"
}

# ---- readiness wait ----
if ($IsDistributed) {
  Step "Waiting for the application and property catalog to become ready"
} else {
  Step "Waiting for the application to become ready"
}

function Get-ComposeServiceSnapshot {
  param([string]$Service)
  $containerId = (& $DcCmd @DcArgs ps -a -q $Service 2>$null | Select-Object -First 1)
  if (-not $containerId) {
    return [pscustomobject]@{
      Id = 'missing'; Status = 'missing'; ExitCode = -1; RestartCount = 0
      Health = 'none'; StartedAt = 'never'
    }
  }
  $format = '{{.State.Status}}|{{.State.ExitCode}}|{{.RestartCount}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.StartedAt}}'
  $raw = (& docker inspect --format $format $containerId 2>$null | Select-Object -First 1)
  if (-not $raw) {
    return [pscustomobject]@{
      Id = $containerId; Status = 'missing'; ExitCode = -1; RestartCount = 0
      Health = 'none'; StartedAt = 'never'
    }
  }
  $parts = $raw -split '\|', 5
  return [pscustomobject]@{
    Id = $containerId
    Status = $parts[0]
    ExitCode = [int]$parts[1]
    RestartCount = [int]$parts[2]
    Health = $parts[3]
    StartedAt = $parts[4]
  }
}

function Save-ReadinessDiagnostics {
  if ($IsDistributed) {
    $services = @(
      'property-catalog-kafka',
      'property-catalog-kafka-volume-init',
      'property-catalog-runtime-volume-init',
      'property-catalog-topic-init',
      'property-catalog-clickhouse-bootstrap',
      'metrics-schema-bootstrap',
      'post-rollout-reconcile',
      'fi-collector',
      'fi-property-catalog-consumer',
      'backend'
    )
  } else {
    $services = @('app', 'postgres', 'clickhouse')
  }
  $psOutput = @(& $DcCmd @DcArgs ps -a 2>&1 | ForEach-Object { [string]$_ })
  Append-Log @('', '--- compose ps -a ---')
  Append-Log $psOutput
  $logOutput = @(& $DcCmd @DcArgs logs --tail 80 @services 2>&1 | ForEach-Object { [string]$_ })
  Append-Log @('', '--- readiness logs ---')
  Append-Log $logOutput
}

function Test-HttpOk {
  param([string]$Uri)
  try {
    $null = Invoke-WebRequest -Uri $Uri -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
    return $true
  } catch {
    return $false
  }
}

$BackendPort = Get-EnvValue 'BACKEND_PORT'
if (-not $BackendPort) { $BackendPort = 8000 }
$FrontendPort = Get-EnvValue 'FRONTEND_PORT'
if (-not $FrontendPort) { $FrontendPort = 3000 }
$readyTimeout = Get-BoundedEnvInt 'INSTALL_READY_TIMEOUT_SECONDS' 600 60 1800
$stabilitySeconds = Get-BoundedEnvInt 'INSTALL_STABILITY_SECONDS' 15 5 120
# As long as the app's healthcheck start_period (3600s): Docker keeps calling a
# slow first boot "starting" that long, so the installer does not give up first.
$readyMax = Get-BoundedEnvInt 'INSTALL_READY_MAX_SECONDS' 3600 300 7200

function Get-AppLog {
  return (Invoke-Compose logs --tail 2000 $AppService 2>&1 | Out-String)
}
function Measure-MigrationAttempts {
  param([string]$Log)
  return @($Log -split "`n" | Where-Object { $_ -match 'Applying ' }).Count
}
function Get-AppliedMigrationCount {
  return (Measure-MigrationAttempts (Get-AppLog))
}

function Format-Seconds {
  param([int]$Seconds)
  return ('{0}m{1:d2}s' -f [math]::Floor($Seconds / 60), ($Seconds % 60))
}

# The last lifecycle marker in the app's log, read the way bin/install reads
# it: entrypoint.sh's lines for the distributed backend, Django's migrate
# output and the bootstrap's ready line for the single app container.
function Get-AppPhaseLabel {
  param([string]$Log)
  $found = [regex]::Matches($Log, 'Waiting for database|Running database migrations|Running migrations:|Migrations completed|Static files collected|Listening at|Future AGI is ready')
  $marker = ''
  if ($found.Count -gt 0) { $marker = $found[$found.Count - 1].Value }
  switch ($marker) {
    'Waiting for database'        { return "$AppService waiting for Postgres" }
    'Running database migrations' { return 'loading Django before migrations (slowest under emulation)' }
    'Running migrations:'         { return 'applying migrations' }
    'Migrations completed'        { return 'collecting static files' }
    'Static files collected'      { return 'booting the web server' }
    'Listening at'                { return 'web server up, waiting for /health/' }
    'Future AGI is ready'         { return 'web server up, waiting for /health/' }
  }
  return "starting the $AppService container"
}

# How many migrations `migrate` still has to apply, as bin/install counts it:
# the length of Django's migration plan against the database, so a re-install
# or an upgrade counts only what is pending rather than the whole graph. The
# progress count is `Applying` lines (attempts), so the total is the attempts
# seen when the result is collected plus the plan. Read in a background job,
# never inside the 5 s loop, and retried at most every 30 s while the database
# is not reachable yet. 0 = unknown, -1 = nothing pending.
$migrationsTotal = 0
$migrationsTotalJob = $null
$migrationsTotalNext = [datetime]::MinValue
$migrationPlanCode = 'import django; django.setup(); from django.db import connection; from django.db.migrations.executor import MigrationExecutor; executor = MigrationExecutor(connection); print(len(executor.migration_plan(executor.loader.graph.leaf_nodes())))'

function Update-MigrationsTotal {
  param([datetime]$Now)
  if ($script:migrationsTotal -ne 0) { return }
  $job = $script:migrationsTotalJob
  if ($job) {
    if ($job.State -eq 'NotStarted' -or $job.State -eq 'Running') { return }
    $out = @(Receive-Job -Job $job -ErrorAction SilentlyContinue)
    Remove-Job -Job $job -Force -ErrorAction SilentlyContinue
    $script:migrationsTotalJob = $null
    $value = ''
    if ($out.Count -gt 0) { $value = ([string]$out[$out.Count - 1]).Trim() }
    if ($value -match '^[0-9]+$') {
      $base = $script:lastMigrationsApplied
      if ([int]$value -eq 0 -and $base -eq 0) {
        $script:migrationsTotal = -1
      } else {
        $script:migrationsTotal = $base + [int]$value
      }
      return
    }
  }
  if ($Now -lt $script:migrationsTotalNext) { return }
  $script:migrationsTotalNext = $Now.AddSeconds(30)
  # Windows PowerShell 5.1 starts a job in the Documents folder: hand it this
  # directory so Compose finds the project. The job's own error preference is
  # Continue, so the container's stderr is dropped rather than fatal.
  try {
    $script:migrationsTotalJob = Start-Job -ScriptBlock {
      param($Dir, $Cmd, $CmdArgs, $Service, $Code, $ExecUserArgs)
      Set-Location -LiteralPath $Dir
      & $Cmd @CmdArgs exec -T @ExecUserArgs $Service python -c $Code 2>$null | Select-Object -Last 1
    } -ArgumentList (Get-Location).ProviderPath, $DcCmd, $DcArgs, $AppService, $migrationPlanCode, (,$AppExecUserArgs)
  } catch {
    $script:migrationsTotalJob = $null
  }
}

function Stop-MigrationsTotal {
  if ($script:migrationsTotalJob) {
    Remove-Job -Job $script:migrationsTotalJob -Force -ErrorAction SilentlyContinue
    $script:migrationsTotalJob = $null
  }
}

$deadline = (Get-Date).AddSeconds($readyTimeout)
$hardDeadline = (Get-Date).AddSeconds($readyMax)
$readySince = $null
$lastMigrationsApplied = Get-AppliedMigrationCount
# A heartbeat every 15 s: the phase from the app's log and, while migrations
# run, attempts against the pending total with an ETA. It also covers the
# stretches where the migration line is silent (Django loading before the
# first migration, static files and the web server after the last). A plain
# line, so it reaches the install log and piped or CI output too.
$waitStartedAt = Get-Date
$heartbeatSeconds = 15
$lastHeartbeat = $waitStartedAt
$migrationsRateSince = $null
$migrationsRateBase = 0
$pendingGate = $GateContainers
$lastReadySignature = ''
$firstAppRestarts = $null
$catalogJobs = @(
  'property-catalog-kafka-volume-init',
  'property-catalog-runtime-volume-init',
  'property-catalog-topic-init',
  'property-catalog-clickhouse-bootstrap'
)
$catalogServices = @(
  'fi-collector',
  'fi-property-catalog-consumer'
)

while ($true) {
  $now = Get-Date
  $allReady = $true
  $fatalReason = $null
  $signatureParts = @()
  $pendingGate = ''

  if ($IsDistributed) {
    foreach ($service in $catalogJobs) {
      $snapshot = Get-ComposeServiceSnapshot $service
      if ($snapshot.Status -eq 'exited' -and $snapshot.ExitCode -eq 0) { continue }
      $allReady = $false
      if (-not $pendingGate) { $pendingGate = "bootstrap job $service" }
      if ($snapshot.Status -eq 'dead' -or ($snapshot.Status -eq 'exited' -and $snapshot.ExitCode -ne 0)) {
        $fatalReason = "$service failed with status=$($snapshot.Status) exit_code=$($snapshot.ExitCode)"
        break
      }
    }

    if (-not $fatalReason) {
      $kafka = Get-ComposeServiceSnapshot 'property-catalog-kafka'
      $signatureParts += "kafka:$($kafka.Id):$($kafka.RestartCount):$($kafka.StartedAt)"
      if ($kafka.Status -ne 'running' -or $kafka.Health -ne 'healthy') {
        $allReady = $false
        if (-not $pendingGate) { $pendingGate = 'property-catalog-kafka to report healthy' }
        if ($kafka.Status -eq 'dead') { $fatalReason = 'property-catalog-kafka entered dead state' }
      }
    }

    if (-not $fatalReason) {
      foreach ($service in $catalogServices) {
        $snapshot = Get-ComposeServiceSnapshot $service
        $signatureParts += "$service`:$($snapshot.Id):$($snapshot.RestartCount):$($snapshot.StartedAt)"
        if ($snapshot.Status -ne 'running') {
          $allReady = $false
          if (-not $pendingGate) { $pendingGate = "$service to report healthy" }
          if ($snapshot.Status -eq 'dead') { $fatalReason = "$service entered dead state" }
        }
      }
    }
  } else {
    # One app container runs every process under a supervisor. It exiting,
    # or restarting over and over (restart: unless-stopped), is fatal.
    $app = Get-ComposeServiceSnapshot 'app'
    $signatureParts += "app:$($app.Id):$($app.RestartCount):$($app.StartedAt)"
    if ($null -eq $firstAppRestarts -and $app.Id -ne 'missing') { $firstAppRestarts = $app.RestartCount }
    if ($app.Status -ne 'running') {
      $allReady = $false
      if (-not $pendingGate) { $pendingGate = 'the app container to run' }
    }
    if ($app.Status -eq 'dead' -or $app.Status -eq 'exited') {
      $fatalReason = "The app container stopped (status=$($app.Status) exit_code=$($app.ExitCode))"
    } elseif ($null -ne $firstAppRestarts -and ($app.RestartCount - $firstAppRestarts) -ge 2) {
      $fatalReason = "The app container keeps restarting ($($app.RestartCount - $firstAppRestarts) restarts during this install)"
    }
  }

  $backendHealthy = Test-HttpOk "http://localhost:$BackendPort/health/"
  if (-not $backendHealthy) {
    $allReady = $false
    if (-not $pendingGate) { $pendingGate = "backend /health/ on port $BackendPort" }
  }

  # The distributed stack gates on the frontend container above; the default
  # install's UI comes from the app container, so ask it directly.
  if (-not $IsDistributed -and -not (Test-HttpOk "http://localhost:$FrontendPort/")) {
    $allReady = $false
    if (-not $pendingGate) { $pendingGate = "the UI on port $FrontendPort" }
  }

  # A first install spends most of its readiness budget applying migrations.
  # Extend only while the backend is itself the unmet gate and its migration
  # count is still climbing, so a stuck peer service can never hide behind it.
  $appLog = ''
  if (-not $backendHealthy) {
    $appLog = Get-AppLog
    $migrationsApplied = Measure-MigrationAttempts $appLog
    if ($migrationsApplied -gt $lastMigrationsApplied) {
      if ($lastMigrationsApplied -eq 0) {
        Say "  Phase: database migrations (first boot applies 1,100+ migrations and typically takes 10-15 min)"
      }
      if ($null -eq $migrationsRateSince) {
        $migrationsRateSince = $now
        $migrationsRateBase = $lastMigrationsApplied
      }
      $lastMigrationsApplied = $migrationsApplied
      Say "  migrations in progress ($migrationsApplied migration attempts seen), extending the readiness window"
      $deadline = $now.AddSeconds($readyTimeout)
      if ($deadline -gt $hardDeadline) { $deadline = $hardDeadline }
    }
  }

  if ($fatalReason) {
    Stop-MigrationsTotal
    Save-ReadinessDiagnostics
    Die "$fatalReason. Relevant service logs were appended to $LogFile"
  }

  $readySignature = $signatureParts -join ';'
  if ($allReady) {
    if ($readySignature -ne $lastReadySignature) {
      $lastReadySignature = $readySignature
      $readySince = $now
    } elseif ($readySince -and ($now - $readySince).TotalSeconds -ge $stabilitySeconds) {
      if ($IsDistributed) {
        Ok "Kafka healthy; observation topic and isolated catalog bootstrap completed"
        Ok "Collector and observation consumer stable for ${stabilitySeconds}s"
      } else {
        Ok "App container stable for ${stabilitySeconds}s; UI answering on port $FrontendPort"
      }
      Ok "Backend healthy at http://localhost:$BackendPort"
      Stop-MigrationsTotal
      break
    }
  } else {
    $readySince = $null
    $lastReadySignature = ''
  }

  if (($now - $lastHeartbeat).TotalSeconds -ge $heartbeatSeconds) {
    $lastHeartbeat = $now
    if ($allReady) {
      $stable = 0
      if ($readySince) { $stable = [int]($now - $readySince).TotalSeconds }
      $label = "all services up, confirming stable ${stable}/${stabilitySeconds}s"
    } elseif ($backendHealthy) {
      $label = "backend up, waiting on $pendingGate"
    } else {
      Update-MigrationsTotal $now
      $label = Get-AppPhaseLabel $appLog
      if ($label -eq 'applying migrations') {
        $applied = $lastMigrationsApplied
        if ($migrationsTotal -gt 0 -and $applied -ge $migrationsTotal) {
          $label = 'migrations applied, finishing startup'
        } elseif ($migrationsTotal -gt 0) {
          $pct = [int][math]::Floor($applied * 100 / $migrationsTotal)
          $eta = ''
          if ($null -ne $migrationsRateSince -and $applied -gt $migrationsRateBase) {
            $left = $migrationsTotal - $applied
            $rateSeconds = ($now - $migrationsRateSince).TotalSeconds
            $eta = ", ~$(Format-Seconds ([int]($left * $rateSeconds / ($applied - $migrationsRateBase)))) left"
          }
          $label = "applying migrations ${applied}/${migrationsTotal} (${pct}%${eta})"
        } else {
          $label = "applying migrations (${applied} attempts so far)"
        }
      }
    }
    Say "  $label, $(Format-Seconds ([int]($now - $waitStartedAt).TotalSeconds)) elapsed"
  } elseif (-not $backendHealthy) {
    # Collect the total between heartbeats too, so it is ready when one prints.
    Update-MigrationsTotal $now
  }

  if ($now -ge $deadline) {
    Stop-MigrationsTotal
    Save-ReadinessDiagnostics
    $gate = if ($pendingGate) { $pendingGate } else { $GateContainers }
    Die "Stack did not become fully ready, still waiting on $gate. Relevant service logs were appended to $LogFile. The stack keeps starting: on a slow host, check 'docker compose logs -f $AppService', or raise INSTALL_READY_MAX_SECONDS (up to 7200) in .env and run the installer again."
  }
  Start-Sleep -Seconds 5
}

# ---- telemetry in this project's containers ----
# After `up`, checked when the configuration is off or unknown; an install
# that keeps telemetry on was told so before it started.
if ($TelemetryRenderState -ne 'on') {
  Show-TelemetryContainersNotice $projectName
}

# ---- harness versions backfill ----
# Once, now that the stack is up: give existing environments their harness
# versions. It runs as the one-shot operator command, like the bootstrap
# (SERVICE_TYPE=bootstrap, STARTUP_DB_MUTATION_MODE=operator). Only the state
# and counts of its last result line are printed. A failure warns and the
# install goes on: the stack stays up, and the command can be run again.
Step "Backfilling harness versions"
$backfillRerun = "$DcText exec -T ${AppExecUserText}-e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator $AppService python manage.py harness_versions_backfill --auto"
$backfillOut = @()
$backfillRc = 0
$backfillLine = ''
$backfillState = ''
$backfillCounts = ''
$backfillProcessed = ''
# As for create_user below: stderr is not an error here. It is not printed;
# only stdout is read.
$savedPreference = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
  $backfillOut = @(& $DcCmd @DcArgs exec -T @AppExecUserArgs -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator $AppService python manage.py harness_versions_backfill --auto 2>$null)
  $backfillRc = $LASTEXITCODE
} finally {
  $ErrorActionPreference = $savedPreference
}
foreach ($backfillEntry in $backfillOut) {
  if ([string]$backfillEntry -cmatch '^Harness versions backfill: state=') { $backfillLine = [string]$backfillEntry }
}
if ($backfillLine -cmatch 'state=([a-z_]+)') { $backfillState = $Matches[1] }
foreach ($backfillKey in @('total', 'processed', 'succeeded', 'failed', 'skipped', 'busy_organizations')) {
  if (" $backfillLine " -cmatch "\s$backfillKey=(\d+)\s") {
    $backfillCounts += " $backfillKey=$($Matches[1])"
    if ($backfillKey -ceq 'processed') { $backfillProcessed = $Matches[1] }
  }
}
if ($backfillRc -eq 0 -and $backfillState -ceq 'complete') {
  $backfillDone = if ($backfillProcessed) { $backfillProcessed } else { '0' }
  Ok "Harness versions backfilled ($backfillDone environments)"
} elseif ($backfillRc -eq 0 -and $backfillState -ceq 'off') {
  Say "  Harness versioning is off (HARNESS_VERSIONING_ENABLED=false); no backfill"
} elseif ($backfillRc -eq 0 -and $backfillState -ceq 'already_running') {
  Say "  A backfill is already running; check versioning status for progress."
} elseif ($backfillRc -eq 0 -and -not $backfillState) {
  Warn "The harness versions backfill printed no result. Run it again with: $backfillRerun"
} elseif ($backfillRc -eq 0) {
  Warn "The harness versions backfill ended with state=$backfillState$backfillCounts. Run it again with: $backfillRerun"
} else {
  $backfillDetail = if ($backfillState) { ", state=$backfillState$backfillCounts" } else { '' }
  Warn "Harness versions backfill failed (exit $backfillRc$backfillDetail). The stack is up. It is a one-shot command in the $AppService service; its service log: $DcText logs $AppService. Run it again with: $backfillRerun"
}

# ---- create user ----
if ($UserEmail) {
  Step "Creating your account"
  # create_user exits only once the telemetry registration it starts is done
  # (up to three requests). Unless a timeout is configured, cap each request
  # at 2 s, so blocked egress costs seconds instead of half a minute; the
  # scheduled telemetry job retries a registration that failed here.
  $telemetryTimeout = Get-ComposeEnvValue 'FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS' '2'
  # The password goes on stdin, never on a command line: in Standalone this
  # runs in the app container, where eval code can read /proc/*/cmdline.
  # Piped as UTF-8 (Windows PowerShell 5.1 pipes ASCII); stderr is output
  # here, not an error.
  $savedEncoding = $OutputEncoding
  $savedPreference = $ErrorActionPreference
  $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
  $ErrorActionPreference = 'Continue'
  try {
    $cuOut = $UserPass | & $DcCmd @DcArgs exec -T @AppExecUserArgs -e "FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS=$telemetryTimeout" $AppService python manage.py create_user `
      --email $UserEmail --name $UserName 2>&1
    $cuRc = $LASTEXITCODE
  } finally {
    $OutputEncoding = $savedEncoding
    $ErrorActionPreference = $savedPreference
  }
  if ($cuRc -eq 0) {
    $AccountState = $AccountCreated
    Ok "Account created for $UserEmail"
  } elseif ($cuOut -match '(?i)already exists|UNIQUE constraint') {
    $AccountState = $AccountExists
    Ok "Account already exists for $UserEmail -- sign in normally"
  } else {
    $AccountState = $AccountFailed
    Warn "create_user failed (exit $cuRc). Last 6 lines:"
    ($cuOut | Out-String).Split([char]10) | Select-Object -Last 6 | ForEach-Object { Say "      $_" }
  }
}

# ---- done ----
Show-Summary $FrontendPort $BackendPort

if ($AccountState -eq $AccountFailed) { exit 1 }
exit 0
