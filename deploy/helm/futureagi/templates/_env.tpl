{{/* =====================================================================
Trajectory store settings (fiCollector.trajectory, backend.trajectoryStore).
Every default renders nothing, so a release with them unset renders exactly
as before. A bare YAML off / on is a boolean: both forms are accepted.
===================================================================== */}}
{{- define "futureagi.trajectory.mode" -}}
{{- $m := dig "trajectory" "dedupMode" "off" (.Values.fiCollector | default dict) | toString | lower | trim -}}
{{- if or (eq $m "false") (eq $m "") }}off{{ else if eq $m "true" }}on{{ else }}{{ $m }}{{ end -}}
{{- end -}}

{{/* backend.trajectoryStore.readMode as set: empty (the default) leaves
FI_TRAJECTORY_STORE_READ_ENABLED unset, which the backend reads as readers
off; auto, true and false are rendered as they are. */}}
{{- define "futureagi.trajectory.readMode" -}}
{{- dig "trajectoryStore" "readMode" "" (.Values.backend | default dict) | toString | lower | trim -}}
{{- end -}}

{{/* The headless Service that resolves to every collector pod's admin
listener (rendered only while dedup is on). */}}
{{- define "futureagi.trajectory.healthzService" -}}
{{- include "futureagi.component" (dict "root" . "component" "fi-collector-pods") -}}
{{- end -}}

{{/* Plain variables of the Python processes, as YAML (empty by default). */}}
{{- define "futureagi.env.trajectoryPython" -}}
{{- $root := . -}}
{{- $store := dig "trajectoryStore" dict ($root.Values.backend | default dict) -}}
{{- $collector := dig "trajectory" dict ($root.Values.fiCollector | default dict) -}}
{{- $mode := include "futureagi.trajectory.mode" $root -}}
{{- $read := include "futureagi.trajectory.readMode" $root -}}
{{- $out := dict -}}
{{- with $read }}{{ $_ := set $out "FI_TRAJECTORY_STORE_READ_ENABLED" . }}{{ end -}}
{{- with (dig "probeCluster" "" $store | toString | trim) }}{{ $_ := set $out "FI_TRAJECTORY_READ_PROBE_CLUSTER" . }}{{ end -}}
{{- $report := dig "canaryReportProjects" "" $store | toString | trim -}}
{{- if and (not $report) (eq $mode "canary") }}{{ $report = dig "canaryProjects" "" $collector | toString | trim }}{{ end -}}
{{- with $report }}{{ $_ := set $out "FI_TRAJECTORY_CANARY_PROJECTS" . }}{{ end -}}
{{- if ne $mode "off" -}}
{{- $_ := set $out "FI_TRAJECTORY_COLLECTOR_HEALTHZ" (printf "%s.%s.svc:%d" (include "futureagi.trajectory.healthzService" $root) $root.Release.Namespace (include "futureagi.collector.adminPort" $root | int)) -}}
{{- $fc := $root.Values.fiCollector -}}
{{- $minPods := ternary $fc.autoscaling.minReplicas $fc.replicas (eq (toString $fc.autoscaling.enabled) "true") -}}
{{- $_ := set $out "FI_TRAJECTORY_COLLECTOR_MIN_PODS" (toString (int $minPods)) -}}
{{- end -}}
{{- toYaml $out -}}
{{- end -}}

{{/* Plain variables of the collector, as YAML (empty by default). */}}
{{- define "futureagi.env.trajectoryCollector" -}}
{{- $root := . -}}
{{- $collector := dig "trajectory" dict ($root.Values.fiCollector | default dict) -}}
{{- $mode := include "futureagi.trajectory.mode" $root -}}
{{- $out := dict -}}
{{- if ne $mode "off" -}}
{{- $_ := set $out "FI_TRAJECTORY_DEDUP_MODE" $mode -}}
{{- with (dig "canaryProjects" "" $collector | toString | trim) }}{{ $_ := set $out "FI_TRAJECTORY_DEDUP_PROJECTS" . }}{{ end -}}
{{- with (dig "maxReuseAge" "" $collector | toString | trim) }}{{ $_ := set $out "FI_TRAJECTORY_MAX_REUSE_AGE" . }}{{ end -}}
{{- /* The seen store's own Redis. Its password is secret-backed only, in
futureagi.env.collector; it is never a plain value here. */ -}}
{{- with (dig "seenRedis" "address" "" $collector | toString | trim) -}}
{{- $_ := set $out "FI_TRAJECTORY_SEEN_REDIS_ADDR" . -}}
{{- if dig "seenRedis" "tls" false $collector }}{{ $_ := set $out "FI_TRAJECTORY_SEEN_REDIS_TLS" "true" }}{{ end -}}
{{- end -}}
{{- end -}}
{{- /* false is the billing kill switch: render it whenever it is set. */ -}}
{{- $bill := dig "billDedupedBytes" "" $collector | toString | lower | trim -}}
{{- if or (eq $bill "true") (eq $bill "false") }}{{ $_ := set $out "FI_BILL_DEDUPED_BYTES" $bill }}{{ end -}}
{{- toYaml $out -}}
{{- end -}}

{{/* =====================================================================
Environment of the Python processes (API, workers, bootstrap job).

  include "futureagi.env.python" (dict
    "root" $                  chart context
    "component" (dict ...)    chart-owned per-component variables
    "overrides" (dict ...))   the component's user extraEnv

POD_IP comes first (ALLOWED_HOSTS references $(POD_IP)), then the
secret-backed variables (the Redis URLs reference $(REDIS_PASSWORD)), then
every plain variable, sorted. Plain values merge in
this order, later wins: the chart's shared values, config.extraEnv, the
component's own values, the component's extraEnv. AGENTCC_ADMIN_TOKEN and
AGENTCC_ADMIN_TOKEN_PREVIOUS must come from the app Secret (validate.yaml
refuses them in extraEnv). For other secret-backed variables named in
extraEnv, only the user's value is emitted; a user's REDIS_PASSWORD keeps
its place at the top, before the URLs.
NO_STARTUP_DB_MUTATIONS is "true" everywhere except the bootstrap job.
"direct" true (the bootstrap job): Django connects to PostgreSQL directly,
never through postgres.pooler or a read replica.
===================================================================== */}}
{{- define "futureagi.env.python" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
{{- $overrides := merge (dict) (.overrides | default dict) $v.config.extraEnv -}}
{{- $appSecret := include "futureagi.appSecretName" $root -}}
{{- $chartSecret := include "futureagi.secretName" $root -}}
{{- $backend := include "futureagi.component" (dict "root" $root "component" "backend") -}}
{{- $appUrl := include "futureagi.url.app" $root -}}
{{- $apiUrl := include "futureagi.url.api" $root -}}
{{- $chHost := include "futureagi.clickhouse.host" $root -}}
{{- $pgHost := include "futureagi.postgres.host" $root -}}
{{- $pgPort := include "futureagi.postgres.port" $root -}}
{{- $storage := include "futureagi.objectStorage.backend" $root -}}

{{- /* ---- secret-backed variables ---- */ -}}
{{- $secretEnv := list
      (dict "name" "SECRET_KEY" "secret" $appSecret "key" "SECRET_KEY")
      (dict "name" "INTEGRATION_ENCRYPTION_KEY" "secret" $appSecret "key" "INTEGRATION_ENCRYPTION_KEY")
      (dict "name" "AGENTCC_INTERNAL_API_KEY" "secret" $appSecret "key" "AGENTCC_INTERNAL_API_KEY")
      (dict "name" "AGENTCC_ADMIN_TOKEN" "secret" $appSecret "key" "AGENTCC_ADMIN_TOKEN")
      (dict "name" "PROPERTY_CATALOG_CH_PASSWORD" "secret" $appSecret "key" "PROPERTY_CATALOG_API_PASSWORD") -}}
{{- if .catalogWriter -}}
{{- $secretEnv = append $secretEnv (dict "name" "PROPERTY_CATALOG_CONSUMER_PASSWORD" "secret" $appSecret "key" "PROPERTY_CATALOG_CONSUMER_PASSWORD") -}}
{{- end -}}
{{- $secretEnv = append $secretEnv (dict "name" "AGENTCC_WEBHOOK_SECRET" "secret" (include "futureagi.webhookSecretName" $root) "key" "AGENTCC_WEBHOOK_SECRET") -}}
{{- $mcpSecretOptional := ne (toString $v.secrets.existingSecret) "" -}}
{{- $secretEnv = append $secretEnv (dict "name" "AGENTCC_MCP_DJANGO_SECRET" "secret" $appSecret "key" "AGENTCC_MCP_DJANGO_SECRET" "optional" $mcpSecretOptional) -}}
{{- /* code evals: the bearer token code-executor requires (secrets.extra adds it below when given there) */ -}}
{{- if and $v.codeExecutor.enabled (not (hasKey ($v.secrets.extra | default dict) "CODE_EXECUTOR_API_TOKEN")) -}}
{{- $secretEnv = append $secretEnv (include "futureagi.codeExecutorTokenRef" $root | fromJson) -}}
{{- end -}}
{{- /* OrgApiKey HMAC-SHA256 pepper(s) shared with fi-collector (secrets.extra adds them below when given there). */ -}}
{{- $pepperOptional := and (ne (toString $v.secrets.existingSecret) "") (not $v.secrets.apiSecretPepper) (not (hasKey ($v.secrets.extra | default dict) "FI_API_SECRET_PEPPER")) -}}
{{- $retiredPepperOptional := and (ne (toString $v.secrets.existingSecret) "") (not $v.secrets.apiSecretPeppersRetired) (not (hasKey ($v.secrets.extra | default dict) "FI_API_SECRET_PEPPERS_RETIRED")) -}}
{{- if not (hasKey ($v.secrets.extra | default dict) "FI_API_SECRET_PEPPER") -}}
{{- $secretEnv = append $secretEnv (dict "name" "FI_API_SECRET_PEPPER" "secret" (include "futureagi.apiSecretPepperSecretName" $root) "key" "FI_API_SECRET_PEPPER" "optional" $pepperOptional) -}}
{{- end -}}
{{- if not (hasKey ($v.secrets.extra | default dict) "FI_API_SECRET_PEPPERS_RETIRED") -}}
{{- $secretEnv = append $secretEnv (dict "name" "FI_API_SECRET_PEPPERS_RETIRED" "secret" (include "futureagi.apiSecretPeppersRetiredSecretName" $root) "key" "FI_API_SECRET_PEPPERS_RETIRED" "optional" $retiredPepperOptional) -}}
{{- end -}}
{{- /* OMEGA_EE_INTERNAL_TOKEN: omega.internalToken.existingSecret when Omega is
enabled, else secrets.omegaEeInternalToken from the chart's Secret.
dig needs a plain map: .Values itself is chartutil.Values, so start from .Values.omega. */ -}}
{{- $omegaValues := $v.omega | default dict -}}
{{- if and (include "futureagi.omega.enabled" $root) (dig "internalToken" "existingSecret" "" $omegaValues) -}}
{{- $secretEnv = append $secretEnv (dict "name" "OMEGA_EE_INTERNAL_TOKEN" "secret" (dig "internalToken" "existingSecret" "" $omegaValues) "key" (dig "internalToken" "secretKey" "token" $omegaValues)) -}}
{{- else if $v.secrets.omegaEeInternalToken -}}
{{- $secretEnv = append $secretEnv (dict "name" "OMEGA_EE_INTERNAL_TOKEN" "secret" $chartSecret "key" "OMEGA_EE_INTERNAL_TOKEN") -}}
{{- end -}}
{{- if and (include "futureagi.omega.enabled" $root) (dig "osApiKey" "existingSecret" "" $omegaValues) -}}
{{- $secretEnv = append $secretEnv (dict "name" "OMEGA_OS_API_KEY" "secret" (dig "osApiKey" "existingSecret" "" $omegaValues) "key" (dig "osApiKey" "secretKey" "key" $omegaValues)) -}}
{{- else if $v.secrets.omegaOsApiKey -}}
{{- $secretEnv = append $secretEnv (dict "name" "OMEGA_OS_API_KEY" "secret" $chartSecret "key" "OMEGA_OS_API_KEY") -}}
{{- end -}}
{{- if and (include "futureagi.omega.enabled" $root) (dig "triggerAssertion" "existingSecret" "" $omegaValues) -}}
{{- $secretEnv = append $secretEnv (dict "name" "OMEGA_TRIGGER_ASSERTION_SECRET" "secret" (dig "triggerAssertion" "existingSecret" "" $omegaValues) "key" (dig "triggerAssertion" "secretKey" "secret" $omegaValues)) -}}
{{- else if $v.secrets.omegaTriggerAssertionSecret -}}
{{- $secretEnv = append $secretEnv (dict "name" "OMEGA_TRIGGER_ASSERTION_SECRET" "secret" $chartSecret "key" "OMEGA_TRIGGER_ASSERTION_SECRET") -}}
{{- end -}}
{{- /* license, email and SSO clients: _enterprise.tpl */ -}}
{{- $secretEnv = concat $secretEnv (include "futureagi.env.enterpriseSecrets" (dict "root" $root) | fromJsonArray) -}}
{{- /* Both admin tokens come from the app Secret only, as the gateway reads them. */ -}}
{{- $extra := omit $v.secrets.extra "AGENTCC_ADMIN_TOKEN_PREVIOUS" "AGENTCC_ADMIN_TOKEN" -}}
{{- range $name := keys $extra | sortAlpha -}}
{{- $secretEnv = append $secretEnv (dict "name" $name "secret" $chartSecret "key" $name) -}}
{{- end -}}
{{- /* The pod's IP, before ALLOWED_HOSTS: Kubernetes expands $(POD_IP) only
from a variable defined earlier. A user's POD_IP keeps this place. */ -}}
{{- if hasKey $overrides "POD_IP" }}
- name: POD_IP
  value: {{ get $overrides "POD_IP" | toString | quote }}
{{- else }}
- name: POD_IP
  valueFrom:
    fieldRef:
      fieldPath: status.podIP
{{- end }}
{{- range $secretEnv }}
{{- if not (hasKey $overrides .name) }}
{{ include "futureagi.secretEnv" . }}
{{- end }}
{{- end }}
{{- if not (hasKey $overrides "PG_PASSWORD") }}
{{ include "futureagi.postgres.passwordEnv" (dict "root" $root "name" "PG_PASSWORD") }}
{{- end }}
{{- if not (hasKey $overrides "CH_PASSWORD") }}
{{ include "futureagi.clickhouse.passwordEnv" (dict "root" $root "name" "CH_PASSWORD") }}
{{- end }}
{{- if hasKey $overrides "REDIS_PASSWORD" }}
- name: REDIS_PASSWORD
  value: {{ get $overrides "REDIS_PASSWORD" | toString | quote }}
{{- else if eq (include "futureagi.redis.auth" $root) "true" }}
{{ include "futureagi.redis.passwordEnv" (dict "root" $root "name" "REDIS_PASSWORD") }}
{{- end }}
{{- $keyNames := ternary (list "GCS_HMAC_ACCESS_KEY" "GCS_HMAC_SECRET_KEY") (list "S3_ACCESS_KEY" "S3_SECRET_KEY") (eq $storage "gcs") -}}
{{- if not (hasKey $overrides (index $keyNames 0)) }}
{{ include "futureagi.objectStorage.keyEnv" (dict "root" $root "name" (index $keyNames 0) "kind" "access") }}
{{- end }}
{{- if not (hasKey $overrides (index $keyNames 1)) }}
{{ include "futureagi.objectStorage.keyEnv" (dict "root" $root "name" (index $keyNames 1) "kind" "secret") }}
{{- end }}
{{- include "futureagi.env.llm" (dict "root" $root "overrides" $overrides) }}

{{- /* ---- plain variables ---- */ -}}
{{- /* ALLOWED_HOSTS: an explicit list (plus the names the probes and the
in-cluster callers use, and the pod's IP, the Host of load balancers that
health-check pods directly: an AWS ALB with target-type ip, GKE), an explicit
"*", or, when empty, those names plus the API host: never "*" by default, even
while the API is only port-forwarded. */ -}}
{{- $allowedHosts := $v.config.allowedHosts | toString -}}
{{- if ne $allowedHosts "*" -}}
{{- /* [$(POD_IP)]: on an IPv6 pod Django matches the bracketed address. */ -}}
{{- $extraHosts := list "localhost" "127.0.0.1" "$(POD_IP)" "[$(POD_IP)]" $backend (printf "%s.%s" $backend $root.Release.Namespace) (printf "%s.%s.svc" $backend $root.Release.Namespace) (printf "%s.%s.svc.cluster.local" $backend $root.Release.Namespace) -}}
{{- if $apiUrl }}{{ $extraHosts = append $extraHosts (include "futureagi.urlHost" $apiUrl | splitList ":" | first) }}{{ end -}}
{{- $allowedHosts = concat (compact (splitList "," $allowedHosts)) $extraHosts | uniq | join "," -}}
{{- end -}}
{{- $csrf := list -}}
{{- if $appUrl }}{{ $csrf = append $csrf $appUrl }}{{ end -}}
{{- if $v.config.extraCsrfOrigins }}{{ $csrf = append $csrf $v.config.extraCsrfOrigins }}{{ end -}}
{{- $redisHost := include "futureagi.redis.host" $root -}}
{{- $objectsEndpoint := include "futureagi.objectStorage.endpoint" $root -}}
{{- $telemetryEnabled := and $v.config.telemetry (ne (toString $v.global.airgap) "true") -}}
{{- $plain := dict
      "ENV_TYPE" $v.config.envType
      "DEBUG" "false"
      "DJANGO_SETTINGS_MODULE" "tfc.settings.settings"
      "LOG_LEVEL" $v.config.logLevel
      "NO_STARTUP_DB_MUTATIONS" "true"
      "FI_SKIP_CH25_MIGRATION" "1"
      "FI_CDC_MODE" $v.config.cdcMode
      "FUTURE_AGI_VERSION" ($v.backend.image.tag | default $v.image.tag | default $root.Chart.AppVersion)
      "APP_VERSION" ($v.backend.image.tag | default $v.image.tag | default $root.Chart.AppVersion)
      "FUTURE_AGI_TELEMETRY_DISABLED" (ternary "false" "true" $telemetryEnabled)
      "FUTURE_AGI_ANALYTICS" (ternary "true" "false" $telemetryEnabled)
      "FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS" (toString $v.config.telemetryShareAdminEmails)
      "OTEL_ENABLED" (toString $v.config.otel)
      "RECAPTCHA_ENABLED" (toString $v.config.recaptcha)
      "ADMIN_ENABLED" (toString $v.config.adminEnabled)
      "ADMIN_REQUIRE_2FA" (toString $v.config.adminRequire2fa)
      "ALLOWED_HOSTS" $allowedHosts
      "BASE_URL" ($apiUrl | default "http://localhost:8000")
      "FRONTEND_URL" ($appUrl | default "http://localhost:3000")
      "APP_URL" ($appUrl | default "http://localhost:3000")
      "FI_HELM_NAMESPACE" $root.Release.Namespace
      "FI_HELM_FULLNAME" (include "futureagi.fullname" $root)
      "PG_HOST" $pgHost
      "PG_PORT" $pgPort
      "PG_USER" $v.postgres.user
      "PG_DB" $v.postgres.database
      "PGBOUNCER_HOST" $pgHost
      "PGBOUNCER_PORT" $pgPort
      "PGSSLMODE" (ternary "disable" $v.postgres.external.sslMode (eq $v.postgres.mode "bundled"))
      "CH_HOST" $chHost
      "CH_PORT" (include "futureagi.clickhouse.nativePort" $root)
      "CH_HTTP_PORT" (include "futureagi.clickhouse.httpPort" $root)
      "CH_USER" $v.clickhouse.user
      "CH_USERNAME" $v.clickhouse.user
      "CH_ENABLED" "true"
      "CH_DATABASE" $v.clickhouse.database
      "CH25_DATABASE" $v.clickhouse.database
      "CH_USE_REPLICATED_ENGINES" "false"
      "CH25_DROP_LEGACY_CDC_CHAIN" "true"
      "CH25_EVAL_LOGGER_TABLE" "tracer_eval_logger"
      "CH25_QUERY_TYPES_V2_ONLY" "span_list,trace_list,session_list,voice_call_list,dashboard,monitor_metrics,eval_metrics,filter_builder,trace_detail,annotation_labels"
      "PROPERTY_CATALOG_DATABASE" $v.clickhouse.propertyCatalogDatabase
      "PROPERTY_CATALOG_CH_HOST" $chHost
      "PROPERTY_CATALOG_CH_PORT" (include "futureagi.clickhouse.nativePort" $root)
      "PROPERTY_CATALOG_CH_USER" "observed_catalog_reader"
      "REDIS_HOST" $redisHost
      "REDIS_PORT" (include "futureagi.redis.port" $root)
      "REDIS_URL" (include "futureagi.redis.url" (dict "root" $root "db" 0))
      "REDIS_CACHE_URL" (include "futureagi.redis.url" (dict "root" $root "db" 1))
      "REDIS_LOCK_URL" (include "futureagi.redis.url" (dict "root" $root "db" 2))
      "REDIS_STATE_URL" (include "futureagi.redis.url" (dict "root" $root "db" 2))
      "CHANNEL_LAYER_BACKEND" "redis"
      "CHANNEL_REDIS_URL" (include "futureagi.redis.url" (dict "root" $root "db" 3))
      "WEBSOCKET_ENDPOINT" (printf "http://%s:%v/call-websocket/" $backend $v.backend.service.port)
      "STORAGE_BACKEND" $storage
      "STORAGE_BUNDLED" (ternary "true" "false" (eq $v.objectStorage.mode "bundled"))
      "MINIO_URL" (include "futureagi.url.objects" $root)
      "UPLOAD_BUCKET_NAME" $v.objectStorage.bucket
      "S3_REGION" $v.objectStorage.region
      "AWS_DEFAULT_REGION" $v.objectStorage.region
      "TEMPORAL_HOST" (include "futureagi.temporal.address" $root)
      "TEMPORAL_NAMESPACE" $v.temporal.namespace
      "EXACT_AGGREGATION_TASK_QUEUE" (ternary "exact_aggregation" "tasks_xl" $v.worker.exactAggregation.enabled)
      "AGENTCC_INTERNAL_URL" (printf "%s://%s:%v" (ternary "http" "https" $v.agentccGateway.tls.httpEnabled) (include "futureagi.component" (dict "root" $root "component" "agentcc-gateway")) (ternary $v.agentccGateway.service.port $v.agentccGateway.tls.servicePort $v.agentccGateway.tls.httpEnabled))
      "AGENTCC_GATEWAY_INTERNAL_URL" (printf "%s://%s:%v" (ternary "http" "https" $v.agentccGateway.tls.httpEnabled) (include "futureagi.component" (dict "root" $root "component" "agentcc-gateway")) (ternary $v.agentccGateway.service.port $v.agentccGateway.tls.servicePort $v.agentccGateway.tls.httpEnabled))
      "CODE_EXECUTOR_URL" (ternary (printf "http://%s:8060" (include "futureagi.component" (dict "root" $root "component" "code-executor"))) "" $v.codeExecutor.enabled)
      "CODE_EXECUTOR_LOCAL_FALLBACK" (toString $v.codeExecutor.localFallback)
      "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS" (toString $v.agentccGateway.allowPrivateProviderURLs)
      "AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED" (toString $v.agentccGateway.mcpFeatures.upstreamOAuth)
      "AGENTCC_MCP_CLIENT_OAUTH_ENABLED" (toString $v.agentccGateway.mcpFeatures.clientOAuth)
      "AGENTCC_MCP_K2_APPS_ENABLED" (toString $v.agentccGateway.mcpFeatures.k2Apps)
      "USAGE_EVENTS_ENABLED" (toString $v.config.usageEvents)
      "MODEL_SERVING_URL" (ternary (printf "http://%s:8080" (include "futureagi.component" (dict "root" $root "component" "serving"))) "" $v.serving.enabled)
      "FI_COLLECTOR_HOST" (include "futureagi.component" (dict "root" $root "component" "fi-collector"))
      "FI_COLLECTOR_OTLP_PORT" (toString $v.fiCollector.service.grpcPort)
      "FI_COLLECTOR_PUBLIC_URL" (include "futureagi.url.collectorPublic" $root)
      "SIM_COLLECTOR_OTLP_ENDPOINT" (printf "%s:%v" (include "futureagi.component" (dict "root" $root "component" "fi-collector")) $v.fiCollector.service.grpcPort)
      "ALK_RUNNER_API_URL" (printf "http://%s:%v" $backend $v.backend.service.port)
      "ALK_HOSTED_SANDBOX_MAX_CONCURRENT" (toString $v.config.hostedSandboxMaxConcurrent)
      "AWS_REGION" $v.secrets.llm.awsRegion
-}}
{{- /* CORS_ALLOWED_ORIGINS: explicit origins; "*" leaves it unset (every
origin); empty allows the UI's origin and extraCsrfOrigins, never every origin
by default. The UI's origin is its public URL, else the port-forwarded
localhost:3000: http, plus https when the frontend serves TLS (an HTTPS-only
frontend is forwarded from its https port, see NOTES.txt). */ -}}
{{- $cors := $v.config.corsAllowedOrigins | toString | trim -}}
{{- if not $cors -}}
{{- $origins := list -}}
{{- if $appUrl -}}
{{- $origins = append $origins (include "futureagi.urlOrigin" $appUrl) -}}
{{- else -}}
{{- $origins = append $origins "http://localhost:3000" -}}
{{- if $v.frontend.tls.enabled }}{{ $origins = append $origins "https://localhost:3000" }}{{ end -}}
{{- end -}}
{{- range splitList "," ($v.config.extraCsrfOrigins | toString) }}{{ with trim . }}{{ $origins = append $origins (include "futureagi.urlOrigin" .) }}{{ end }}{{ end -}}
{{- $cors = $origins | uniq | join "," -}}
{{- end -}}
{{- if and $cors (ne $cors "*") }}{{ $_ := set $plain "CORS_ALLOWED_ORIGINS" $cors }}{{ end -}}
{{- if $csrf }}{{ $_ := set $plain "EXTRA_CSRF_ORIGINS" (join "," $csrf) }}{{ end -}}
{{- with $v.urls.gateway }}{{ $_ := set $plain "AGENTCC_GATEWAY_PUBLIC_URL" . }}{{ end -}}
{{- with $v.config.omegaEeInternalUrl }}{{ $_ := set $plain "OMEGA_EE_INTERNAL_URL" . }}{{ end -}}
{{- /* Django's pooled connection (PGBOUNCER_*) and read replica. PG_HOST stays
the direct server: the outbox CDC's advisory lock needs a session. */ -}}
{{- $pooler := $v.postgres.pooler | default dict -}}
{{- $replica := $v.postgres.readReplica | default dict -}}
{{- if and $pooler.enabled .direct -}}
{{- $_ := set $plain "PG_DIRECT_HOST" $pgHost -}}
{{- $_ := set $plain "PG_DIRECT_PORT" $pgPort -}}
{{- else if $pooler.enabled -}}
{{- $_ := set $plain "PGBOUNCER_HOST" $pooler.host -}}
{{- $_ := set $plain "PGBOUNCER_PORT" (toString $pooler.port) -}}
{{- end -}}
{{- if and $replica.enabled (not .direct) -}}
{{- $_ := set $plain "PGBOUNCER_READ_HOST" $replica.host -}}
{{- $_ := set $plain "PGBOUNCER_READ_PORT" (toString $replica.port) -}}
{{- $_ := set $plain "PG_READ_DB" ($replica.database | default $v.postgres.database) -}}
{{- with $replica.optIn }}{{ $_ := set $plain "READ_REPLICA_OPT_IN" (join "," .) }}{{ end -}}
{{- end -}}
{{- if $objectsEndpoint }}{{ $_ := set $plain "S3_ENDPOINT_URL" $objectsEndpoint }}{{ end -}}
{{- $privateBucket := $v.objectStorage.privateBucket | toString | trim -}}
{{- if and (not $privateBucket) (eq $v.objectStorage.mode "bundled") -}}
{{- $privateBucket = ternary (printf "%s-private" $v.objectStorage.bucket) "futureagi-private" (eq (lower $v.objectStorage.bucket) "futureagi-private") -}}
{{- end -}}
{{- if $privateBucket }}{{ $_ := set $plain "PRIVATE_STORAGE_BUCKET" $privateBucket }}{{ end -}}
{{- with $v.config.email.mailgunSenderDomain }}{{ $_ := set $plain "MAILGUN_SENDER_DOMAIN" . }}{{ end -}}
{{- with $v.config.email.fromEmail }}{{ $_ := set $plain "DEFAULT_FROM_EMAIL" . }}{{ end -}}
{{- with $v.config.email.replyTo }}{{ $_ := set $plain "DEFAULT_REPLY_TO_EMAIL" . }}{{ end -}}
{{- with $v.config.email.serverEmail }}{{ $_ := set $plain "SERVER_EMAIL" . }}{{ end -}}
{{- /* license and SSO settings, then the proxy, CA bundle and air-gap
variables (_enterprise.tpl); every extraEnv wins over them. */ -}}
{{- $plain = mergeOverwrite $plain (include "futureagi.env.enterprisePlain" $root | fromYaml) (include "futureagi.env.platform" (dict "root" $root "kind" "python") | fromYaml) -}}
{{- $plain = mergeOverwrite $plain (include "futureagi.env.trajectoryPython" $root | fromYaml) -}}
{{- $plain = mergeOverwrite $plain $v.config.extraEnv (.component | default dict) (.overrides | default dict) -}}
{{- if or (not $v.config.telemetry) (eq (toString $v.global.airgap) "true") -}}
{{- $_ := set $plain "FUTURE_AGI_TELEMETRY_DISABLED" "true" -}}
{{- end -}}
{{- $_ := unset $plain "REDIS_PASSWORD" -}}
{{- $_ := unset $plain "POD_IP" -}}
{{- range $name := keys $plain | sortAlpha }}
- name: {{ $name }}
  value: {{ get $plain $name | toString | quote }}
{{- end }}
{{- include "futureagi.env.platformSecrets" (dict "root" $root "kind" "python") }}
{{- end -}}

{{/* LLM provider keys: dict "root" $ "overrides" <map> ["gateway" true].
The gateway reads Gemini's key as GEMINI_API_KEY. */}}
{{- define "futureagi.env.llm" -}}
{{- $v := .root.Values.secrets.llm -}}
{{- $chartSecret := include "futureagi.secretName" .root -}}
{{- $overrides := .overrides | default dict -}}
{{- $gateway := .gateway | default false -}}
{{- $keys := list
      (list "OPENAI_API_KEY" $v.openaiApiKey)
      (list "ANTHROPIC_API_KEY" $v.anthropicApiKey)
      (list "GOOGLE_API_KEY" $v.googleApiKey)
      (list "AWS_ACCESS_KEY_ID" $v.awsAccessKeyId)
      (list "AWS_SECRET_ACCESS_KEY" $v.awsSecretAccessKey) -}}
{{- range $keys }}
{{- $key := index . 0 -}}
{{- $name := ternary "GEMINI_API_KEY" $key (and $gateway (eq $key "GOOGLE_API_KEY")) -}}
{{- if not (hasKey $overrides $name) }}
{{- if $v.existingSecret }}
{{ include "futureagi.secretEnv" (dict "name" $name "secret" $v.existingSecret "key" $key "optional" true) }}
{{- else if index . 1 }}
{{ include "futureagi.secretEnv" (dict "name" $name "secret" $chartSecret "key" $key) }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{/* Writable paths of the Python pods (the image's root filesystem is
read-only and owned by root): Django's STATIC_ROOT and log directory, the
paths the SAML and dataset-compare code write to, $HOME and /tmp. */}}
{{- define "futureagi.python.writablePaths" -}}
tmp: /tmp
home: /home/appuser
static: /app/backend/static
media: /app/backend/media
logs: /app/backend/tfc/logs
metadata: /app/backend/tfc/metadata
saml-logs: /app/backend/tfc/saml_logs
compare: /app/backend/tfc/compare
{{- end -}}

{{/* The writable paths, plus global.caBundle when set. */}}
{{- define "futureagi.python.volumes" -}}
{{- range $name, $path := include "futureagi.python.writablePaths" . | fromYaml }}
- name: {{ $name }}
  emptyDir:
    sizeLimit: {{ ternary "1Gi" "256Mi" (eq $name "tmp") }}
{{- end }}
{{- with include "futureagi.caBundle.volume" . }}
{{ . }}
{{- end }}
{{- end -}}

{{- define "futureagi.python.volumeMounts" -}}
{{- range $name, $path := include "futureagi.python.writablePaths" . | fromYaml }}
- name: {{ $name }}
  mountPath: {{ $path }}
{{- end }}
{{- with include "futureagi.caBundle.volumeMount" . }}
{{ . }}
{{- end }}
{{- end -}}

{{/* =====================================================================
fi-collector: OTLP in, ClickHouse out, API keys checked against Postgres.
Observed attributes (property suggestions) go straight into the index the
bootstrap job creates, as its writer: FI_OBSERVED_CATALOG_MODE=direct. With
FI_OBSERVED_CATALOG_KAFKA_BROKERS in fiCollector.extraEnv the collector
publishes them to Kafka instead, for your own fi-property-catalog-consumer.
===================================================================== */}}
{{- define "futureagi.env.collector" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
{{- $overrides := $v.fiCollector.extraEnv | default dict -}}
{{- $pgHost := include "futureagi.postgres.host" $root -}}
{{- $pgPort := include "futureagi.postgres.port" $root -}}
{{- $redisTls := and (eq $v.redis.mode "external") $v.redis.external.tls -}}
{{- /* Dedup needs Redis (the gate key, the shared seen store), so with dedup
on the collector also connects to a Redis over TLS. With dedup off a TLS
Redis stays unconfigured, as before. */ -}}
{{- $trajectoryOn := ne (include "futureagi.trajectory.mode" $root) "off" -}}
{{- $collectorRedis := or (not $redisTls) $trajectoryOn -}}
{{- $observedMode := get $overrides "FI_OBSERVED_CATALOG_MODE" | default (ternary "kafka" "direct" (hasKey $overrides "FI_OBSERVED_CATALOG_KAFKA_BROKERS")) | toString -}}
{{- if not (hasKey $overrides "FI_CH_PASSWORD") }}
{{ include "futureagi.clickhouse.passwordEnv" (dict "root" $root "name" "FI_CH_PASSWORD") }}
{{- end }}
{{- if not (hasKey $overrides "FI_PG_WRITE_PASSWORD") }}
{{ include "futureagi.postgres.passwordEnv" (dict "root" $root "name" "FI_PG_WRITE_PASSWORD") }}
{{- end }}
{{- if not (hasKey $overrides "FI_PG_READ_PASSWORD") }}
{{ include "futureagi.postgres.passwordEnv" (dict "root" $root "name" "FI_PG_READ_PASSWORD") }}
{{- end }}
{{- if and $collectorRedis (eq (include "futureagi.redis.auth" $root) "true") (not (hasKey $overrides "FI_AUTH_REDIS_PASSWORD")) }}
{{ include "futureagi.redis.passwordEnv" (dict "root" $root "name" "FI_AUTH_REDIS_PASSWORD") }}
{{- end }}
{{- /* The seen store's own Redis password, only from its Secret and only with
dedup on and an address (futureagi.env.trajectoryCollector renders both). */ -}}
{{- $seenRedis := dig "trajectory" "seenRedis" dict ($v.fiCollector | default dict) -}}
{{- if and $trajectoryOn (dig "address" "" $seenRedis | toString | trim) (dig "existingSecret" "" $seenRedis) (not (hasKey $overrides "FI_TRAJECTORY_SEEN_REDIS_PASSWORD")) }}
{{ include "futureagi.secretEnv" (dict "name" "FI_TRAJECTORY_SEEN_REDIS_PASSWORD" "secret" (dig "existingSecret" "" $seenRedis) "key" (dig "passwordKey" "password" $seenRedis | default "password")) }}
{{- end }}
{{- if and (eq $observedMode "direct") (not (hasKey $overrides "FI_OBSERVED_CATALOG_CH_PASSWORD")) }}
{{ include "futureagi.secretEnv" (dict "name" "FI_OBSERVED_CATALOG_CH_PASSWORD" "secret" (include "futureagi.appSecretName" $root) "key" "PROPERTY_CATALOG_CONSUMER_PASSWORD") }}
{{- end }}
{{- if not (hasKey $overrides "FI_COLLECTOR_ADMIN_TOKEN") }}
{{ include "futureagi.secretEnv" (include "futureagi.collectorAdminTokenRef" $root | fromJson) }}
{{- end }}
{{- $collectorPepperOptional := and (ne (toString $v.secrets.existingSecret) "") (not $v.secrets.apiSecretPepper) (not (hasKey ($v.secrets.extra | default dict) "FI_API_SECRET_PEPPER")) }}
{{- $collectorRetiredPepperOptional := and (ne (toString $v.secrets.existingSecret) "") (not $v.secrets.apiSecretPeppersRetired) (not (hasKey ($v.secrets.extra | default dict) "FI_API_SECRET_PEPPERS_RETIRED")) }}
{{- if not (hasKey $overrides "FI_API_SECRET_PEPPER") }}
{{ include "futureagi.secretEnv" (dict "name" "FI_API_SECRET_PEPPER" "secret" (include "futureagi.apiSecretPepperSecretName" $root) "key" "FI_API_SECRET_PEPPER" "optional" $collectorPepperOptional) }}
{{- end }}
{{- if not (hasKey $overrides "FI_API_SECRET_PEPPERS_RETIRED") }}
{{ include "futureagi.secretEnv" (dict "name" "FI_API_SECRET_PEPPERS_RETIRED" "secret" (include "futureagi.apiSecretPeppersRetiredSecretName" $root) "key" "FI_API_SECRET_PEPPERS_RETIRED" "optional" $collectorRetiredPepperOptional) }}
{{- end }}
{{- /* The observed-attribute spool gets half its default cap: it shares the
pod's 1Gi emptyDir with the dead-letter file. */ -}}
{{- $plain := dict
      "FI_CH_URL" (printf "http://%s:%s" (include "futureagi.clickhouse.host" $root) (include "futureagi.clickhouse.httpPort" $root))
      "FI_CH_DATABASE" $v.clickhouse.database
      "FI_CH_USERNAME" $v.clickhouse.user
      "FI_PG_WRITE_HOST" $pgHost
      "FI_PG_WRITE_PORT" $pgPort
      "FI_PG_WRITE_DATABASE" $v.postgres.database
      "FI_PG_WRITE_USER" $v.postgres.user
      "FI_PG_READ_HOST" $pgHost
      "FI_PG_READ_PORT" $pgPort
      "FI_PG_READ_DATABASE" $v.postgres.database
      "FI_PG_READ_USER" $v.postgres.user
      "PGSSLMODE" (ternary "disable" $v.postgres.external.sslMode (eq $v.postgres.mode "bundled"))
      "FI_GRPC_ADDR" ":4317"
      "FI_HTTP_ADDR" ":4318"
      "FI_ADMIN_ADDR" (include "futureagi.collector.adminAddr" $root)
      "FI_DEAD_LETTER_FILE" "/var/lib/fi-collector/dead_letter.jsonl"
      "USAGE_EVENTS_ENABLED" (toString $v.config.usageEvents)
      "FI_OBSERVED_CATALOG_MODE" $observedMode
      "FI_OBSERVED_CATALOG_SPOOL_DIR" "/var/lib/fi-collector/observed-catalog"
      "FI_OBSERVED_CATALOG_MAX_SPOOL_BYTES" "268435456"
      "GOMEMLIMIT" $v.fiCollector.goMemLimit
-}}
{{- /* Ingest limits: unset (0) leaves the collector's own defaults. */ -}}
{{- range $key, $name := dict "ingestBudgetMiB" "FI_INGEST_BUDGET_MIB" "maxBodyMiB" "FI_OTLP_MAX_BODY_MIB" "grpcMaxRecvMiB" "FI_GRPC_MAX_RECV_MIB" "maxConnections" "FI_OTLP_MAX_CONNECTIONS" -}}
{{- with get $v.fiCollector $key -}}{{- $_ := set $plain $name (toString .) -}}{{- end -}}
{{- end -}}
{{- /* The drain deadline at shutdown leaves 15 s of the grace period, after the
preStop sleep, for dead-letter writes and the Error Feed shutdown; at least 5 s.
fiCollector.extraEnv.FI_SHUTDOWN_DRAIN_TIMEOUT overrides it. */ -}}
{{- $grace := $v.fiCollector.terminationGracePeriodSeconds | default 45 | int -}}
{{- $preStop := $v.fiCollector.preStopSleepSeconds | default 0 | int -}}
{{- $_ := set $plain "FI_SHUTDOWN_DRAIN_TIMEOUT" (printf "%ds" (max 5 (sub (sub $grace $preStop) 15))) -}}
{{- if eq $observedMode "direct" -}}
{{- $_ := set $plain "FI_OBSERVED_CATALOG_CH_URL" (get $plain "FI_CH_URL") -}}
{{- $_ := set $plain "FI_OBSERVED_CATALOG_CH_DATABASE" $v.clickhouse.propertyCatalogDatabase -}}
{{- $_ := set $plain "FI_OBSERVED_CATALOG_CH_USERNAME" "observed_catalog_writer" -}}
{{- end -}}
{{- if $collectorRedis }}{{ $_ := set $plain "FI_AUTH_REDIS_ADDR" (printf "%s:%s" (include "futureagi.redis.host" $root) (include "futureagi.redis.port" $root)) }}{{ end -}}
{{- if and $redisTls $trajectoryOn }}{{ $_ := set $plain "FI_REDIS_TLS" "true" }}{{ end -}}
{{- /* Match backend/worker REDIS_URL DB so collector usage:events reach the billing consumer in every mode. */ -}}
{{- $usageRedisNoQuery := regexReplaceAll "[?#].*$" (include "futureagi.redis.usageUrl" $root) "" -}}
{{- $usageRedisDbMatch := regexFind "/[0-9]+$" $usageRedisNoQuery -}}
{{- $billingDB := ternary (trimPrefix "/" $usageRedisDbMatch) "0" (ne $usageRedisDbMatch "") -}}
{{- $_ := set $plain "FI_AUTH_REDIS_DB" (toString $billingDB) -}}
{{- /* With fiCollector.persistence the volume outlives the pod: each pod keeps its
files in a directory named after itself (POD_NAME, set in the Deployment), which
the collector creates. */ -}}
{{- if ($v.fiCollector.persistence | default dict).enabled -}}
{{- $_ := set $plain "FI_DEAD_LETTER_FILE" "/var/lib/fi-collector/$(POD_NAME)/dead_letter.jsonl" -}}
{{- $_ := set $plain "FI_OBSERVED_CATALOG_SPOOL_DIR" "/var/lib/fi-collector/$(POD_NAME)/observed-catalog" -}}
{{- end -}}
{{- $plain = mergeOverwrite $plain (include "futureagi.env.trajectoryCollector" $root | fromYaml) -}}
{{- /* Attachments: the collector follows the backend's switch (backend.extraEnv,
else config.extraEnv), so LiveKit calls map to Voice exactly when the
backend serves their recordings. fiCollector.extraEnv still wins. */ -}}
{{- $attachments := "FI_ATTACHMENTS_ENABLED" -}}
{{- if hasKey ($v.backend.extraEnv | default dict) $attachments -}}
{{- $_ := set $plain $attachments (get $v.backend.extraEnv $attachments | toString) -}}
{{- else if hasKey ($v.config.extraEnv | default dict) $attachments -}}
{{- $_ := set $plain $attachments (get $v.config.extraEnv $attachments | toString) -}}
{{- end -}}
{{- $plain = mergeOverwrite $plain (include "futureagi.env.platform" (dict "root" $root "kind" "collector") | fromYaml) $overrides -}}
{{- range $name := keys $plain | sortAlpha }}
- name: {{ $name }}
  value: {{ get $plain $name | toString | quote }}
{{- end }}
{{- include "futureagi.env.platformSecrets" (dict "root" $root "kind" "collector") }}
{{- end -}}

{{/* =====================================================================
agentcc-gateway: provider keys, the backend's shared key and admin token,
and the control-plane sync that gives every replica the same virtual keys.
===================================================================== */}}

{{/* The gateway's listen port: config.server.port, pinned with AGENTCC_PORT
(which wins over the config file, an existingConfigMap's too) so the probes
and the Service always find it. */}}
{{- define "futureagi.gateway.port" -}}
{{- dig "server" "port" 8080 .Values.agentccGateway.config | int -}}
{{- end -}}
{{/* "true" when the gateway keeps Connected Accounts, rate limits, budgets
and other shared state in Redis: agentccGateway.redis.enabled true, or auto
with one replica or more. The gateway has no Redis TLS, so auto stays off with
redis.external.tls. */}}
{{- define "futureagi.gateway.redis" -}}
{{- $g := .Values.agentccGateway -}}
{{- $mode := dig "redis" "enabled" "auto" $g | toString -}}
{{- $tls := and (eq .Values.redis.mode "external") .Values.redis.external.tls -}}
{{- if eq $mode "true" -}}true
{{- else if and (eq $mode "auto") (not $tls) -}}true
{{- end -}}
{{- end -}}

{{/* An existing app Secret is external to the render. Put the empty default
last in envFrom, before Kubernetes resolves its optional explicit key. */}}
{{- define "futureagi.env.adminEnvFrom" -}}
{{- $sources := .sources | default list -}}
{{- if .root.Values.secrets.existingSecret -}}
{{- $name := printf "%s-admin-env-defaults" (include "futureagi.fullname" .root) -}}
{{- $sources = append $sources (dict "configMapRef" (dict "name" $name)) -}}
{{- end -}}
{{- with $sources -}}
envFrom:
  {{- toYaml . | nindent 2 }}
{{- end -}}
{{- end -}}

{{- define "futureagi.env.previousAdminToken" -}}
{{- $key := "AGENTCC_ADMIN_TOKEN_PREVIOUS" -}}
{{- if or .Values.secrets.existingSecret (hasKey .Values.secrets.extra $key) -}}
{{ include "futureagi.secretEnv" (dict "name" $key "key" $key "secret" (include "futureagi.appSecretName" .) "optional" .Values.secrets.existingSecret) }}
{{- else -}}
- name: {{ $key }}
  value: ""
{{- end -}}
{{- end -}}

{{/*
The gateway config as the ConfigMap gets it. An install that sets no limit of
its own for requests at once gets one with a share for each organization, and a
provider entry with room for as many. Whoever sets one of the two limits, in
the config or in the environment, keeps max_in_flight 1024 and gets no share.
extraEnvFrom counts as set: its variables are not known here.
*/}}
{{- define "futureagi.gateway.config" -}}
{{- $g := .Values.agentccGateway -}}
{{- $config := deepCopy ($g.config | default dict) -}}
{{- $server := get $config "server" | default dict -}}
{{- $env := $g.extraEnv | default dict -}}
{{- $own := or (hasKey $server "max_in_flight") (hasKey $server "max_in_flight_per_org") (hasKey $env "AGENTCC_MAX_IN_FLIGHT") (hasKey $env "AGENTCC_MAX_IN_FLIGHT_PER_ORG") (not (empty $g.extraEnvFrom)) -}}
{{- if not $own -}}
{{- $_ := set $server "max_in_flight" 1536 -}}
{{- $_ := set $server "max_in_flight_per_org" 1024 -}}
{{- else if not (hasKey $server "max_in_flight") -}}
{{- $_ := set $server "max_in_flight" 1024 -}}
{{- end -}}
{{- $_ := set $config "server" $server -}}
{{- $openai := dig "providers" "openai" dict $config -}}
{{- if and $openai (not (hasKey $openai "max_concurrent")) -}}
{{- $_ := set $openai "max_concurrent" (ternary 1024 1536 $own) -}}
{{- end -}}
{{- toYaml $config -}}
{{- end -}}

{{- define "futureagi.env.gateway" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
{{- $g := $v.agentccGateway -}}
{{- $overrides := $g.extraEnv | default dict -}}
{{- $appSecret := include "futureagi.appSecretName" $root -}}
{{- $backend := include "futureagi.component" (dict "root" $root "component" "backend") -}}
{{- $secretEnv := list
      (dict "name" "AGENTCC_INTERNAL_API_KEY" "secret" $appSecret "key" "AGENTCC_INTERNAL_API_KEY")
      (dict "name" "AGENTCC_ADMIN_TOKEN" "secret" $appSecret "key" "AGENTCC_ADMIN_TOKEN") -}}
{{- if $g.controlPlaneSync -}}
{{- $secretEnv = append $secretEnv (dict "name" "AGENTCC_CONTROL_PLANE_TOKEN" "secret" $appSecret "key" "AGENTCC_ADMIN_TOKEN") -}}
{{- end -}}
{{- $metrics := $g.metricsToken | default dict -}}
{{- if $metrics.existingSecret -}}
{{- $secretEnv = append $secretEnv (dict "name" "AGENTCC_METRICS_TOKEN" "secret" ($metrics.existingSecret | quote) "key" ($metrics.key | default "AGENTCC_METRICS_TOKEN" | quote)) -}}
{{- end -}}
{{- $secretEnv = append $secretEnv (dict "name" "AGENTCC_WEBHOOK_SECRET" "secret" (include "futureagi.webhookSecretName" $root) "key" "AGENTCC_WEBHOOK_SECRET") -}}
{{- $mcpSecretOptional := ne (toString $v.secrets.existingSecret) "" -}}
{{- $secretEnv = append $secretEnv (dict "name" "AGENTCC_MCP_DJANGO_SECRET" "secret" $appSecret "key" "AGENTCC_MCP_DJANGO_SECRET" "optional" $mcpSecretOptional) -}}
{{- /* Self-hosted existingSecret installs made before the eighth key keep
starting without it (ephemeral vault key, NOTES warns); cloud requires it. */ -}}
{{- $gwCloud := trim (toString (dig "CLOUD_DEPLOYMENT" (dig "CLOUD_DEPLOYMENT" "" ($v.config.extraEnv | default dict)) $overrides)) -}}
{{- $poolKeyOptional := and (not $gwCloud) (ne (toString $v.secrets.existingSecret) "") (eq (toString $v.secrets.gatewayPoolMasterKey) "") -}}
{{- $secretEnv = append $secretEnv (dict "name" "GATEWAY_POOL_MASTER_KEY" "secret" (include "futureagi.gatewayPoolSecretName" $root) "key" "GATEWAY_POOL_MASTER_KEY" "optional" $poolKeyOptional) -}}
{{- range $secretEnv }}
{{- if not (hasKey $overrides .name) }}
{{ include "futureagi.secretEnv" . }}
{{- end }}
{{- end }}
{{- include "futureagi.env.llm" (dict "root" $root "overrides" $overrides "gateway" true) }}
{{- $redis := eq (include "futureagi.gateway.redis" $root) "true" -}}
{{- if and $redis (eq (include "futureagi.redis.auth" $root) "true") (not (hasKey $overrides "AGENTCC_REDIS_PASSWORD")) }}
{{ include "futureagi.redis.passwordEnv" (dict "root" $root "name" "AGENTCC_REDIS_PASSWORD") }}
{{- end }}
{{- $plain := dict
      "AGENTCC_PORT" (include "futureagi.gateway.port" $root)
      "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS" (toString $g.allowPrivateProviderURLs)
      "AWS_REGION" $v.secrets.llm.awsRegion
      "FI_BASE_URL" (printf "http://%s:%v" $backend $v.backend.service.port)
      "GOMEMLIMIT" $g.goMemLimit
-}}
{{- $poolPv := dig "poolStore" "persistence" (dict) $g -}}
{{- $poolMounted := or $poolPv.enabled (ne (toString ($poolPv.existingClaim | default "")) "") -}}
{{- $poolMountPath := trimSuffix "/" ($poolPv.mountPath | default "/var/lib/agentcc-gateway") -}}
{{- $effectivePoolPath := $g.poolStorePath -}}
{{- if and $poolMounted (or (not $effectivePoolPath) (eq $effectivePoolPath "/tmp/account-pools.json")) -}}
{{- $effectivePoolPath = printf "%s/account-pools.json" $poolMountPath -}}
{{- end -}}
{{- if $effectivePoolPath -}}
{{- $_ := set $plain "GATEWAY_POOL_STORE_PATH" $effectivePoolPath -}}
{{- end -}}
{{- /* The backend's own BASE_URL: the control plane names it in each
       organization's Future AGI check, so the gateway connects to it the way
       it connects for its own checks. */ -}}
{{- $_ := set $plain "AGENTCC_PLATFORM_EVAL_ORIGINS" ((include "futureagi.url.api" $root) | default "http://localhost:8000") -}}
{{- if $g.controlPlaneSync -}}
{{- $_ := set $plain "AGENTCC_CONTROL_PLANE_URL" (printf "http://%s:%v" $backend $v.backend.service.port) -}}
{{- if dig "logsWebhook" "enabled" false $v.backend -}}
{{- $logsWebhook := include "futureagi.component" (dict "root" $root "component" "backend-logs-webhook") -}}
{{- $_ := set $plain "AGENTCC_LOGS_WEBHOOK_URL" (printf "http://%s:%v/agentcc/webhook/logs/" $logsWebhook (dig "logsWebhook" "service" "port" 8000 $v.backend)) -}}
{{- end -}}
{{- $_ := set $plain "AGENTCC_SYNC_ON_STARTUP" "true" -}}
{{- end -}}
{{- if $redis -}}
{{- $_ := set $plain "AGENTCC_REDIS_ADDRESS" (printf "%s:%s" (include "futureagi.redis.host" $root) (include "futureagi.redis.port" $root)) -}}
{{- $_ := set $plain "AGENTCC_REDIS_DB" (toString (dig "redis" "db" 4 $g)) -}}
{{- end -}}
{{- if $g.gcpCredentials.existingSecret -}}
{{- $_ := set $plain "GOOGLE_APPLICATION_CREDENTIALS" "/var/run/secrets/futureagi/gcp/credentials.json" -}}
{{- end -}}
{{- if $g.hostedMcpQualification -}}
{{- $_ := set $plain "AGENTCC_HOSTED_MCP_QUALIFICATION" (toString $g.hostedMcpQualification) -}}
{{- end -}}
{{- if $g.hostedToolsQualification -}}
{{- $_ := set $plain "AGENTCC_HOSTED_TOOLS_QUALIFICATION" (toString $g.hostedToolsQualification) -}}
{{- end -}}
{{- if $g.deploymentEnvironment -}}
{{- $_ := set $plain "AGENTCC_DEPLOYMENT_ENVIRONMENT" (toString $g.deploymentEnvironment) -}}
{{- end -}}
{{- $plain = mergeOverwrite $plain (include "futureagi.env.platform" (dict "root" $root "kind" "gateway") | fromYaml) $overrides -}}
{{- if $g.tls.enabled -}}
{{- $_ := set $plain "AGENTCC_HTTP_ENABLED" (toString $g.tls.httpEnabled) -}}
{{- $_ := set $plain "AGENTCC_TLS_ENABLED" "true" -}}
{{- $_ := set $plain "AGENTCC_TLS_PORT" (toString $g.tls.port) -}}
{{- $_ := set $plain "AGENTCC_TLS_CERT_FILE" "/var/run/secrets/futureagi/tls/tls.crt" -}}
{{- $_ := set $plain "AGENTCC_TLS_KEY_FILE" "/var/run/secrets/futureagi/tls/tls.key" -}}
{{- $_ := set $plain "AGENTCC_TLS_MIN_VERSION" $g.tls.minVersion -}}
{{- $_ := set $plain "AGENTCC_TLS_RELOAD_INTERVAL" $g.tls.reloadInterval -}}
{{- if not $g.tls.httpEnabled }}{{ $_ := set $plain "HEALTHCHECK_URL" (printf "https://127.0.0.1:%v/healthz" $g.tls.port) }}{{ end -}}
{{- end -}}
{{- range $name := keys $plain | sortAlpha }}
- name: {{ $name }}
  value: {{ get $plain $name | toString | quote }}
{{- end }}
{{- include "futureagi.env.platformSecrets" (dict "root" $root "kind" "gateway") }}
{{- /* The backend writes usage pauses and free limits to its own Redis. Last in
the list, and after each variable that its address uses: Kubernetes fills in
only the variables that come earlier. */ -}}
{{- if and (eq (include "futureagi.usageEvents" $root) "true") (not (hasKey $overrides "AGENTCC_QUOTA_REDIS_URL")) }}
{{- $usageUrl := include "futureagi.redis.usageUrl" $root -}}
{{- $backendEnv := merge (dict) ($v.worker.extraEnv | default dict) ($v.backend.extraEnv | default dict) ($v.config.extraEnv | default dict) -}}
{{- range $ref := regexFindAll "\\$\\([A-Za-z_][A-Za-z0-9_]*\\)" $usageUrl -1 | uniq }}
{{- $name := $ref | trimPrefix "$(" | trimSuffix ")" }}
{{- if hasKey $plain $name }}
{{- else if hasKey $backendEnv $name }}
- name: {{ $name }}
  value: {{ get $backendEnv $name | toString | quote }}
{{- else if and (eq $name "REDIS_PASSWORD") (eq (include "futureagi.redis.auth" $root) "true") }}
{{ include "futureagi.redis.passwordEnv" (dict "root" $root "name" $name) }}
{{- end }}
{{- end }}
- name: AGENTCC_QUOTA_REDIS_URL
  value: {{ $usageUrl | quote }}
{{- end }}
{{- end -}}
