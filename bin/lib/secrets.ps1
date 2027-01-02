# The secrets bin/install.ps1 writes to .env. Dot-sourced; needs env.ps1 and
# the installer's output helpers (Ok, Warn), Fail-Preflight and Invoke-Probe.

function New-HexSecret {
  param([int]$Bytes = 32)
  $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
  try {
    $buf = [byte[]]::new($Bytes)
    $rng.GetBytes($buf)
    -join ($buf | ForEach-Object { $_.ToString('x2') })
  } finally {
    $rng.Dispose()
  }
}

function New-FernetKey {
  # 32 random bytes, URL-safe base64: the format of INTEGRATION_ENCRYPTION_KEY.
  $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
  try {
    $buf = [byte[]]::new(32)
    $rng.GetBytes($buf)
    [Convert]::ToBase64String($buf).Replace('+', '-').Replace('/', '_')
  } finally {
    $rng.Dispose()
  }
}

function Test-Placeholder { param([string]$Var) ((Get-EnvValue $Var) -match '^CHANGEME-') }
function Test-SecretUnset { param([string]$Var) $v = Get-EnvValue $Var; (-not $v) -or ($v -match '^CHANGEME-') }

function Stop-PepperDotenv {
  throw 'Cannot safely decode FI_API_SECRET_PEPPER / FI_API_SECRET_PEPPERS_RETIRED from .env; use single-line literal assignments before rotation (no interpolation or escaped quotes). Peppers unchanged'
}

# Read Var from .env via env.ps1's Compose dotenv parser, refusing only when
# Var's own definition cannot be decoded safely without Compose (interpolation
# outside single quotes, escapes inside double quotes, doubled backslashes in
# single quotes, embedded CR/LF, or an unclosed quote). Unrelated lines follow
# Compose's full dotenv grammar and are never rejected here.
function Get-PepperEnvValue {
  param([string]$Var)
  if (-not (Test-Path '.env')) { return '' }
  $raw = Get-EnvRawValue $Var
  if ($null -eq $raw) { return '' }
  $trimmed = $raw.TrimStart((Get-EnvIsSpaceChars))
  $quote = ''
  if ($trimmed.Length -gt 0 -and ($trimmed[0] -ceq [char]"'" -or $trimmed[0] -ceq [char]'"')) {
    if ((Get-EnvQuoteClose $trimmed[0] $trimmed.Substring(1)) -ge 0) {
      $quote = [string]$trimmed[0]
    }
  }
  $value = ConvertFrom-EnvRawValue $raw
  if (($quote -cne "'" -and $value.Contains('$')) -or
      ($quote -ceq '"' -and $raw.Contains('\')) -or
      ($quote -ceq "'" -and $value.Contains('\\')) -or
      $value.Contains("`r") -or $value.Contains("`n") -or
      ($quote -ceq '' -and $value.Length -gt 0 -and ($value[0] -ceq [char]"'" -or $value[0] -ceq [char]'"'))) {
    Stop-PepperDotenv
  }
  return $value
}

function Test-ReplaceablePepper {
  param([string]$Value, [string]$Published)
  (-not $Value) -or [string]::Equals($Value, $Published, [System.StringComparison]::Ordinal) -or
    $Value.StartsWith('CHANGEME-', [System.StringComparison]::Ordinal)
}

function Test-ReplaceableFreshPepper {
  param([string]$Value, [string]$Published)
  (Test-ReplaceablePepper $Value $Published) -or ($Value.Length -lt 32)
}

function Set-FreshApiSecretPepper {
  $published = 'local-dev-only-api-secret-pepper-replace-me'
  if (Test-Path Env:FI_API_SECRET_PEPPER) {
    $current = [Environment]::GetEnvironmentVariable('FI_API_SECRET_PEPPER')
    if (-not (Test-ReplaceableFreshPepper $current $published)) { return }
    throw 'Unset FI_API_SECRET_PEPPER in the shell (or set a value of at least 32 characters) before generating one; it overrides .env. Peppers unchanged'
  }
  $current = Get-PepperEnvValue 'FI_API_SECRET_PEPPER'
  if (-not (Test-ReplaceableFreshPepper $current $published)) { return }
  $newPepper = New-HexSecret 32
  if ($newPepper -cnotmatch '^[0-9a-f]{64}$') {
    throw 'Could not generate FI_API_SECRET_PEPPER; .env unchanged'
  }
  $refusal = Get-EnvWriteRefusal 'FI_API_SECRET_PEPPER'
  if ($refusal) { throw $refusal }
  Set-EnvValue 'FI_API_SECRET_PEPPER' $newPepper
  Ok 'Generated FI_API_SECRET_PEPPER'
}

function Rotate-PublishedApiSecretPepper {
  $published = 'local-dev-only-api-secret-pepper-replace-me'
  if (Test-Path Env:FI_API_SECRET_PEPPER) {
    $current = [Environment]::GetEnvironmentVariable('FI_API_SECRET_PEPPER')
    if (-not (Test-ReplaceablePepper $current $published)) { return }
    throw 'Unset FI_API_SECRET_PEPPER in the shell before rotation; it overrides .env. Peppers unchanged'
  }
  $current = Get-PepperEnvValue 'FI_API_SECRET_PEPPER'
  if (-not (Test-ReplaceablePepper $current $published)) { return }
  $used = if ($current) { $current } else { $published }
  if (Test-Path Env:FI_API_SECRET_PEPPERS_RETIRED) {
    throw 'Unset FI_API_SECRET_PEPPERS_RETIRED in the shell before rotating FI_API_SECRET_PEPPER; it overrides .env. Peppers unchanged'
  }
  $retired = [System.Collections.Generic.List[string]]::new()
  $entries = @((Get-PepperEnvValue 'FI_API_SECRET_PEPPERS_RETIRED') -split ',') + @($used)
  foreach ($part in $entries) {
    $part = $part.Trim()
    if ($part -and -not $retired.Contains($part)) {
      if ($part.Contains("'") -or $part.Contains('\\') -or $part.EndsWith('\', [System.StringComparison]::Ordinal)) { Stop-PepperDotenv }
      $retired.Add($part)
    }
  }
  $newPepper = New-HexSecret 32
  if ($newPepper -cnotmatch '^[0-9a-f]{64}$') {
    throw 'Could not generate FI_API_SECRET_PEPPER; .env unchanged'
  }
  foreach ($key in @('FI_API_SECRET_PEPPERS_RETIRED', 'FI_API_SECRET_PEPPER')) {
    $refusal = Get-EnvWriteRefusal $key
    if ($refusal) { throw $refusal }
  }
  Set-EnvValue 'FI_API_SECRET_PEPPERS_RETIRED' ($retired -join ',')
  Set-EnvValue 'FI_API_SECRET_PEPPER' $newPepper
  Ok 'Rotated FI_API_SECRET_PEPPER (the previous value moved to retired)'
}

# The defaults published in this repository that the LLM gateway refuses in
# AGENTCC_ADMIN_TOKEN and AGENTCC_INTERNAL_API_KEY, one per line, next to this
# file (bin/lib/secrets.sh reads the same file).
$publishedGatewayTokensFile = Join-Path $PSScriptRoot 'published-gateway-tokens.txt'

# $true when the gateway would refuse Value as AGENTCC_ADMIN_TOKEN or
# AGENTCC_INTERNAL_API_KEY and the installer replaces it, by the rule of
# gateway_token_replaceable in bin/lib/secrets.sh: a CHANGEME- placeholder, a
# value that contains a published default in any case, or empty on
# Distributed (Standalone's start script makes per-start values for empty keys).
function Test-ReplaceableGatewayToken {
  param([string]$Value, [bool]$Distributed)
  if (-not $Value) { return $Distributed }
  if ($Value.StartsWith('CHANGEME-', [System.StringComparison]::Ordinal)) { return $true }
  if (-not (Test-Path -LiteralPath $publishedGatewayTokensFile -PathType Leaf)) {
    throw 'Cannot read bin/lib/published-gateway-tokens.txt; gateway credentials unchanged'
  }
  $lower = $Value.ToLowerInvariant()
  foreach ($line in [System.IO.File]::ReadAllLines($publishedGatewayTokensFile)) {
    $entry = $line.TrimEnd("`r")
    if (-not $entry -or $entry.StartsWith('#', [System.StringComparison]::Ordinal)) { continue }
    if ($lower.Contains($entry)) { return $true }
  }
  return $false
}

# Any install, as replace_published_gateway_tokens in bin/lib/secrets.sh: the
# gateway refuses to start on such a value, and nothing but .env keeps either
# credential, so it gets a new 64-hex value. Values are never printed.
function Set-PublishedGatewayTokens {
  param([bool]$Distributed)
  # Check every credential (exports, .env values, writability and token
  # generation) before changing .env, so a refusal on the second credential
  # never leaves the first one rewritten.
  $pending = [System.Collections.Generic.List[object]]::new()
  foreach ($var in @('AGENTCC_ADMIN_TOKEN', 'AGENTCC_INTERNAL_API_KEY')) {
    if (Test-Path "Env:$var") {
      if (Test-ReplaceableGatewayToken ([Environment]::GetEnvironmentVariable($var)) $Distributed) {
        throw "$var is set in your shell to a value the LLM gateway refuses (empty, a CHANGEME- placeholder or a default published in this repository), and Docker Compose prefers it to .env. Run Remove-Item Env:$var and re-run the installer: it writes a new one to .env. .env unchanged"
      }
      continue
    }
    $current = Get-EnvInterpolatedValue $var
    if ($null -eq $current) {
      Warn "$var in .env holds a `$ the installer does not resolve, so it was not checked against the defaults the LLM gateway refuses."
      continue
    }
    if (-not (Test-ReplaceableGatewayToken $current $Distributed)) { continue }
    $refusal = Get-EnvWriteRefusal $var
    if ($refusal) { throw $refusal }
    $newToken = New-HexSecret 32
    if ($newToken -cnotmatch '^[0-9a-f]{64}$') {
      throw "Could not generate $var; .env unchanged"
    }
    $pending.Add(@{ Name = $var; Value = $newToken })
  }
  foreach ($entry in $pending) {
    $var = $entry['Name']
    Set-EnvValue $var $entry['Value']
    Ok "Generated a new ${var}: the previous one was empty, a CHANGEME- placeholder or a default published in this repository, which the LLM gateway refuses. The app and the gateway use it from their next start; anything outside this install that used the old value needs the new one from .env"
  }
}

# FI_API_SECRET_PEPPER is handled separately in Write-Secrets.
$installSecrets = @('SECRET_KEY', 'PG_PASSWORD', 'MINIO_ROOT_PASSWORD', 'AGENTCC_INTERNAL_API_KEY', 'AGENTCC_ADMIN_TOKEN', 'CH_PASSWORD')

# The password this project's clickhouse container runs with: empty when its
# environment has none, as on installs whose release ignored CH_PASSWORD.
# $null when there is no container to tell by.
function Get-ClickHouseRunningPassword {
  param([string]$ProjectName)
  $id = @(Invoke-Probe { docker ps -aq --filter "label=com.docker.compose.project=$ProjectName" --filter 'label=com.docker.compose.service=clickhouse' }) | Select-Object -First 1
  if (-not $id) { return $null }
  # Read only CLICKHOUSE_PASSWORD= entries from the container environment so
  # other variables are never printed. JSON preserves embedded CR/LF; Docker
  # writes UTF-8 regardless of Windows PowerShell's native output encoding.
  $format = '{{range .Config.Env}}{{if ge (len .) 20}}{{if eq (slice . 0 20) "CLICKHOUSE_PASSWORD="}}{{json .}}{{"\n"}}{{end}}{{end}}{{end}}END'
  $savedEncoding = [Console]::OutputEncoding
  try {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $raw = @(Invoke-Probe { docker inspect --format $format $id })
  } finally {
    [Console]::OutputEncoding = $savedEncoding
  }
  if ($raw.Count -eq 0 -or $raw[$raw.Count - 1] -cne 'END') { return $null }
  $prefix = 'CLICKHOUSE_PASSWORD='
  $password = ''
  for ($i = 0; $i -lt $raw.Count - 1; $i++) {
    $line = $raw[$i]
    if (-not $line) { continue }
    try { $entry = ConvertFrom-Json -InputObject $line -ErrorAction Stop } catch {
      # Parser diagnostics may quote the input.
      throw "Could not read the environment of this install's ClickHouse container."
    }
    if ($entry -is [string] -and $entry.StartsWith($prefix, [StringComparison]::Ordinal)) {
      $password = $entry.Substring($prefix.Length)
    }
  }
  return $password
}

# A fresh install (no volumes of this project) gets its own secrets instead
# of the defaults published in the compose files. An existing install keeps
# every value it has: Postgres stores its password in its volume, and a new
# SECRET_KEY would sign everyone out. The exceptions are the two gateway
# credentials the gateway refuses (Set-PublishedGatewayTokens), which nothing
# but .env keeps, and the API secret pepper. Five keys hold no state
# and are filled on any install: without GATEWAY_POOL_MASTER_KEY the LLM
# gateway starts with a random key of its own, the standalone install's Redis
# keeps nothing across restarts (the distributed stack's Redis takes none),
# and the gateway and the app read AGENTCC_WEBHOOK_SECRET, code-executor
# and the app read CODE_EXECUTOR_API_TOKEN, and the collector reads
# FI_COLLECTOR_ADMIN_TOKEN, afresh on every start. INTEGRATION_ENCRYPTION_KEY
# is filled on an existing Distributed install too, but never on an existing
# Standalone one: it encrypts with the key on its data volume, which a key in
# .env would replace (write_secrets in bin/lib/secrets.sh).
function Write-Secrets {
  param([bool]$Fresh, [bool]$Distributed, [string]$ProjectName)
  if ($Fresh) {
    foreach ($var in $installSecrets) {
      if (Test-SecretUnset $var) {
        Set-EnvValue $var (New-HexSecret 32)
        Ok "Generated $var"
      }
    }
    # S3 client speaks to MinIO; the secret must match. It gets the value
    # Compose resolves the password to, `$$` read as `$`, which Set-EnvValue
    # writes so Compose reads it literally. A password that names a variable
    # is not copied.
    if (Test-Placeholder 'S3_SECRET_KEY') {
      $minio = Get-EnvInterpolatedValue 'MINIO_ROOT_PASSWORD'
      if ($null -eq $minio) {
        Warn "MINIO_ROOT_PASSWORD in .env holds a `$ the installer does not resolve, so S3_SECRET_KEY was left as it is. Set S3_SECRET_KEY to the same value by hand."
      } elseif ($minio) {
        Set-EnvValue 'S3_SECRET_KEY' $minio
        if ((Get-EnvInterpolatedValue 'S3_SECRET_KEY') -ceq $minio) {
          Ok "Aligned S3_SECRET_KEY with MINIO_ROOT_PASSWORD"
        } else {
          Warn "S3_SECRET_KEY in .env does not read back as MINIO_ROOT_PASSWORD. Set it to the same value by hand."
        }
      }
    }
    # After the loop above: it already filled empty and CHANGEME- values.
    Set-PublishedGatewayTokens $Distributed
  } else {
    # Before the warning below, which then names only what is left.
    Set-PublishedGatewayTokens $Distributed
    $publishedDefaults = @($installSecrets | Where-Object { Test-SecretUnset $_ })
    if ($publishedDefaults.Count -gt 0) {
      Warn "Existing install: $($publishedDefaults -join ' ') still use the defaults published in this repository."
      Warn "  The installer does not change these on an existing install. See https://docs.futureagi.com/docs/self-hosting/configuration/reference#1-generated-by-the-installer"
    }
    # ClickHouse takes CH_PASSWORD at every start, while Distributed's PeerDB
    # peer keeps the password it was set up with, and the bootstrap re-creates
    # the dictionaries with a new password but not without one. Neither value
    # is printed. CH_PASSWORD is compared as Compose hands it to the
    # container, `$$` read as `$`; one that names a variable is not checked.
    $runningPassword = Get-ClickHouseRunningPassword $ProjectName
    if ($null -ne $runningPassword) {
      $configuredPassword = Get-ComposeEnvInterpolated 'CH_PASSWORD'
      if ($null -eq $configuredPassword) {
        Warn "CH_PASSWORD in .env holds a `$ the installer does not resolve, so it was not checked against the password this install's ClickHouse runs with."
      } elseif (-not [string]::Equals($runningPassword, $configuredPassword, [StringComparison]::Ordinal)) {
        Fail-Preflight "CH_PASSWORD differs from the password this install's ClickHouse runs with. Starting now would change that password, while what was set up with the old one keeps it: on Distributed the Postgres -> ClickHouse sync, and, when CH_PASSWORD is now empty, the dictionaries every span insert reads. Set CH_PASSWORD back to the password ClickHouse runs with (empty on installs made before the installer generated one), or see INSTALLATION.md > Secrets that must be changed"
      }
    }
  }
  if ($Fresh) {
    Set-FreshApiSecretPepper
  } else {
    Rotate-PublishedApiSecretPepper
  }
  if (Test-SecretUnset 'INTEGRATION_ENCRYPTION_KEY') {
    if ($Fresh -or $Distributed -or (Get-EnvValue 'INTEGRATION_ENCRYPTION_KEY')) {
      Set-EnvValue 'INTEGRATION_ENCRYPTION_KEY' (New-FernetKey)
      Ok "Generated INTEGRATION_ENCRYPTION_KEY"
    } elseif (-not (Get-ComposeEnvValue 'INTEGRATION_ENCRYPTION_KEY')) {
      Warn "INTEGRATION_ENCRYPTION_KEY is not set in .env, so this install keeps encrypting saved credentials with the key on its data volume (/data/.integration-encryption-key in the app container). Do not generate a new one: credentials saved so far could no longer be read. Back that file up with the database."
    }
  }
  if (Test-SecretUnset 'GATEWAY_POOL_MASTER_KEY') {
    Set-EnvValue 'GATEWAY_POOL_MASTER_KEY' (New-FernetKey)
    Ok "Generated GATEWAY_POOL_MASTER_KEY"
  }
  if (Test-SecretUnset 'AGENTCC_WEBHOOK_SECRET') {
    Set-EnvValue 'AGENTCC_WEBHOOK_SECRET' (New-HexSecret 32)
    Ok "Generated AGENTCC_WEBHOOK_SECRET"
  }
  if (Test-SecretUnset 'CODE_EXECUTOR_API_TOKEN') {
    Set-EnvValue 'CODE_EXECUTOR_API_TOKEN' (New-HexSecret 32)
    Ok "Generated CODE_EXECUTOR_API_TOKEN"
  }
  if (Test-SecretUnset 'FI_COLLECTOR_ADMIN_TOKEN') {
    Set-EnvValue 'FI_COLLECTOR_ADMIN_TOKEN' (New-HexSecret 32)
    Ok "Generated FI_COLLECTOR_ADMIN_TOKEN"
  }
  if (-not $Distributed -and (Test-SecretUnset 'REDIS_PASSWORD')) {
    Set-EnvValue 'REDIS_PASSWORD' (New-HexSecret 32)
    Ok "Generated REDIS_PASSWORD"
  }
}
