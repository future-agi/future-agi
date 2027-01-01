# bin/install.ps1's host-port preflight. Dot-sourced; needs env.ps1 and the
# installer's output helpers and Invoke-Probe.

# All host-bound ports of the chosen stack, as the compose files publish them
# (futureagi/tests/test_oss_install_hardening.py compares them). The
# standalone install publishes no Postgres, ClickHouse, Redis or Temporal port.
function Get-StackPorts {
  param([bool]$Distributed, [string[]]$Profiles)
  if ($Distributed) {
    $ports = [ordered]@{
      'FRONTEND_PORT'        = 3000
      'BACKEND_PORT'         = 8000
      'AGENTCC_GATEWAY_PORT' = 8090
      'SERVING_PORT'         = 8080
      'CODE_EXECUTOR_PORT'   = 8060
      'PG_PORT'              = 5432
      'CH_HTTP_PORT'         = 8123
      'CH_PORT'              = 9000
      'REDIS_PORT'           = 6379
      'MINIO_API_PORT'       = 9005
      'MINIO_CONSOLE_PORT'   = 9006
      'PROPERTY_CATALOG_KAFKA_PORT' = 29092
      'FI_COLLECTOR_OTLP_PORT'      = 4317
      'FI_COLLECTOR_OTLP_HTTP_PORT' = 4318
      'FI_COLLECTOR_ADMIN_PORT'     = 9464
      'PEERDB_PORT'          = 9900
    }
    # UIs that only run under a COMPOSE_PROFILES entry.
    if ($Profiles -contains 'all' -or $Profiles -contains 'full' -or $Profiles -contains 'peerdb') { $ports['PEERDB_UI_PORT'] = 3001 }
    if ($Profiles -contains 'all' -or $Profiles -contains 'full' -or $Profiles -contains 'observability') { $ports['TEMPORAL_UI_PORT'] = 8085 }
  } else {
    $ports = [ordered]@{
      'FRONTEND_PORT'               = 3000
      'BACKEND_PORT'                = 8000
      'FI_COLLECTOR_OTLP_PORT'      = 4317
      'FI_COLLECTOR_OTLP_HTTP_PORT' = 4318
      'AGENTCC_GATEWAY_PORT'        = 8090
      'MINIO_API_PORT'              = 9005
    }
  }
  return $ports
}

function Test-PortFree {
  param([int]$Port)
  $listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
  return ($null -eq $listener)
}

# Stops the install while a port of the stack is taken.
function Test-HostPorts {
  param([bool]$Distributed, [string]$ProjectName)
  $profiles = @((Get-EnvValue 'COMPOSE_PROFILES') -split ',' | ForEach-Object { $_.Trim() })
  $portsToCheck = Get-StackPorts $Distributed $profiles

  # Ports published by this project's own running containers are fine on a re-run.
  $ownPorts = @(Invoke-Probe { docker ps --filter "label=com.docker.compose.project=$ProjectName" --format '{{.Ports}}' }) -join ','

  $conflicts = @()
  # Two vars on one port collide inside the stack whatever else is listening:
  # compose fails with "port is already allocated", and leaves nothing bound.
  $portOwners = @{}
  foreach ($var in $portsToCheck.Keys) {
    $val = Get-EnvValue $var
    if (-not $val) { $val = $portsToCheck[$var] }
    $port = [int]$val
    if ($portOwners.ContainsKey($port)) {
      Warn "  $var=$port  is taken: $($portOwners[$port]) is set to the same port"
      $conflicts += "$var=$port (same port as $($portOwners[$port]))"
      continue
    }
    $portOwners[$port] = $var
    if (Test-PortFree $port) {
      Ok "  $var=$port  free"
    } elseif ($ownPorts -match ":$port->") {
      Ok "  $var=$port  (held by this project's container -- fine)"
    } else {
      Warn "  $var=$port  is taken"
      $conflicts += "$var=$port"
    }
  }

  if ($conflicts.Count -gt 0) {
    Say ""
    Warn "Port conflicts detected. Set the affected vars in .env to free ports, or stop the conflicting processes."
    foreach ($c in $conflicts) { Say "    . $c" }
    Die "Re-run after resolving the conflicts above."
  }
}

# Releases up to v1.68.0 published the UI and the LLM gateway on every
# interface (IPv4 and IPv6), and so do the compose files while FI_UI_BIND and
# FI_GATEWAY_BIND are unset. When this project's container publishes one of
# them on every interface today and its variable is unset in .env and not set
# in the environment, record that bind in .env, where the operator sees it
# (empty for dual-stack IPv4+IPv6, 0.0.0.0 for IPv4-only wildcard, :: for
# IPv6-only wildcard). An install without such a container, one already on
# 127.0.0.1 and any value set by hand (including empty) keep what they have. As
# keep_wide_binds in bin/lib/ports.sh.
function Set-UpgradeWideBinds {
  param([string]$ProjectName)
  # VAR:service:container port, for Standalone (app) and Distributed (whose
  # frontend listened on 80 up to v1.68.0 and on 8080 now).
  $entries = @('FI_UI_BIND:app:3000', 'FI_UI_BIND:frontend:80', 'FI_UI_BIND:frontend:8080',
    'FI_GATEWAY_BIND:app:8080', 'FI_GATEWAY_BIND:agentcc-gateway:8080')
  foreach ($entry in $entries) {
    $var, $service, $port = $entry.Split(':')
    if ($null -ne [Environment]::GetEnvironmentVariable($var)) { continue }
    if ($null -ne (Get-EnvRawValue $var)) { continue }
    $ids = @(Invoke-Probe { docker ps -aq --filter "label=com.docker.compose.project=$ProjectName" --filter "label=com.docker.compose.service=$service" })
    foreach ($id in $ids) {
      if (-not $id) { continue }
      $json = "$(Invoke-Probe { docker inspect --format '{{json .HostConfig.PortBindings}}' $id })"
      try { $bindings = $json | ConvertFrom-Json } catch { continue }
      if ($null -eq $bindings) { continue }
      $rows = $bindings.PSObject.Properties["$port/tcp"]
      if ($null -eq $rows) { continue }
      $ips = @($rows.Value | ForEach-Object { "$($_.HostIp)" })
      $hasEmpty = $ips -contains ''
      $hasV4 = $ips -contains '0.0.0.0'
      $hasV6 = $ips -contains '::'
      $bindVal = $null
      if ($hasEmpty -or ($hasV4 -and $hasV6)) {
        $bindVal = ''
      } elseif ($hasV4) {
        $bindVal = '0.0.0.0'
      } elseif ($hasV6) {
        $bindVal = '::'
      }
      if ($null -ne $bindVal) {
        Set-EnvValue $var $bindVal
        if ($bindVal -eq '') {
          Warn "$var= (all IPv4/IPv6 interfaces) written to .env: this install publishes it on every interface, as before. Set $var=127.0.0.1 in .env to keep it to this machine."
        } else {
          Warn "$var=$bindVal written to .env: this install publishes it on every interface, as before. Set $var=127.0.0.1 in .env to keep it to this machine."
        }
        break
      }
    }
  }
}

# Up to v1.68 Standalone ran Python code evals inside the app container,
# where they could call an API or a webhook; code-executor now runs them
# without a network unless CODE_EXECUTOR_ALLOW_NETWORK=true. Writes that for an
# upgraded install under the same conditions as keep_eval_network in
# bin/lib/ports.sh.
function Set-UpgradeEvalNetwork {
  param([string]$ProjectName)
  $var = 'CODE_EXECUTOR_ALLOW_NETWORK'
  if ($null -ne [Environment]::GetEnvironmentVariable($var)) { return }
  if ($null -ne (Get-EnvRawValue $var)) { return }
  $profiles = "$(Get-EnvValue 'COMPOSE_PROFILES'),$([Environment]::GetEnvironmentVariable('COMPOSE_PROFILES'))"
  if (@($profiles.Split(',') | ForEach-Object { $_.Trim() }) -ccontains 'sandbox') { return }
  $url = Get-ComposeEnvValue 'CODE_EXECUTOR_URL' 'http://code-executor:8060'
  if ($url.TrimEnd('/') -cne 'http://code-executor:8060') { return }
  $seen = $false
  $ids = @(Invoke-Probe { docker ps -aq --filter "label=com.docker.compose.project=$ProjectName" --filter "label=com.docker.compose.service=app" })
  foreach ($id in $ids) {
    if (-not $id) { continue }
    $seen = $true
    $json = "$(Invoke-Probe { docker inspect --format '{{json .HostConfig.ExtraHosts}}' $id })"
    # PowerShell 5.1 passes a JSON array on as one object: assign it first.
    try { $hosts = $json | ConvertFrom-Json } catch { continue }
    $hosts = @($hosts)
    if ($hosts -ccontains 'code-executor:127.0.0.1' -or $hosts -ccontains 'code-executor=127.0.0.1') {
      Set-EnvValue $var 'true'
      Warn "$var=true written to .env: this install's Python code evals could reach the network before, and the release runs them without one by default. Set $var=false in .env to run them without a network."
      return
    }
  }
  if (-not $seen) {
    Warn "This install has no app container, so the installer cannot tell which release it ran. If that was v1.68 or earlier and your Python code evals call an API or a webhook, set $var=true in .env: code evals run without a network by default."
  }
}
# A new install publishes the UI and the LLM gateway on this machine only,
# unless .env or the environment already says where. As
# bind_new_install_to_loopback in bin/lib/ports.sh.
function Set-NewInstallLoopbackBinds {
  foreach ($var in @('FI_UI_BIND', 'FI_GATEWAY_BIND')) {
    if ($null -ne [Environment]::GetEnvironmentVariable($var)) { continue }
    if ($null -ne (Get-EnvRawValue $var)) { continue }
    Set-EnvValue $var '127.0.0.1'
  }
}
