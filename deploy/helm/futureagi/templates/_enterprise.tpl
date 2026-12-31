{{/* =====================================================================
Enterprise and hardened-operations helpers: license, SSO, proxy and CA
bundle, air-gap, Reloader annotations and OpenShift security contexts.
===================================================================== */}}

{{/* Where the license comes from: "existingSecret", "key", "legacy"
(secrets.eeLicenseKey) or "" (none). */}}
{{- define "futureagi.license.source" -}}
{{- $l := .Values.license | default dict -}}
{{- if $l.existingSecret -}}existingSecret
{{- else if $l.key -}}key
{{- else if .Values.secrets.eeLicenseKey -}}legacy
{{- end -}}
{{- end -}}

{{/* "true" when the license heartbeat runs: license.heartbeat when set,
else on unless global.airgap. */}}
{{- define "futureagi.license.heartbeat" -}}
{{- $hb := dig "heartbeat" nil (.Values.license | default dict) -}}
{{- if or (kindIs "invalid" $hb) (eq (toString $hb) "") -}}
{{- ternary "false" "true" (eq (toString .Values.global.airgap) "true") -}}
{{- else -}}
{{- ternary "true" "false" (has (toString $hb | lower) (list "true" "1" "yes" "on")) -}}
{{- end -}}
{{- end -}}

{{/* Secret-backed env entries (secretEnv dicts, as JSON) for the license, the
SSO clients and email: dict "root" $. */}}
{{- define "futureagi.env.enterpriseSecrets" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
{{- $chartSecret := include "futureagi.secretName" $root -}}
{{- $out := list -}}
{{- $license := include "futureagi.license.source" $root -}}
{{- if eq $license "existingSecret" -}}
{{- $out = append $out (dict "name" "EE_LICENSE_KEY" "secret" $v.license.existingSecret "key" ($v.license.existingSecretKey | default "EE_LICENSE_KEY")) -}}
{{- else if $license -}}
{{- $out = append $out (dict "name" "EE_LICENSE_KEY" "secret" $chartSecret "key" "EE_LICENSE_KEY") -}}
{{- end -}}
{{- $email := $v.config.email | default dict -}}
{{- if $email.existingSecret -}}
{{- $out = append $out (dict "name" "MAILGUN_API_KEY" "secret" $email.existingSecret "key" ($email.existingSecretKey | default "MAILGUN_API_KEY")) -}}
{{- else if $v.secrets.mailgunApiKey -}}
{{- $out = append $out (dict "name" "MAILGUN_API_KEY" "secret" $chartSecret "key" "MAILGUN_API_KEY") -}}
{{- end -}}
{{- range $provider, $names := include "futureagi.sso.envNames" $root | fromYaml -}}
{{- $p := dig $provider dict ($v.auth | default dict) -}}
{{- if $p.existingSecret -}}
{{- $out = append $out (dict "name" $names.id "secret" $p.existingSecret "key" ($p.clientIdKey | default $names.id)) -}}
{{- $out = append $out (dict "name" $names.secret "secret" $p.existingSecret "key" ($p.clientSecretKey | default $names.secret)) -}}
{{- else if $p.clientSecret -}}
{{- $out = append $out (dict "name" $names.secret "secret" $chartSecret "key" $names.secret) -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* The environment variables each OAuth provider's client ID and secret go
to (Google's are named AUTH0_* in the app). */}}
{{- define "futureagi.sso.envNames" -}}
google: {id: AUTH0_CLIENT_ID, secret: AUTH0_CLIENT_SECRET, callback: /saml2_auth/auth/callback/, label: Google}
github: {id: GITHUB_CLIENT_ID, secret: GITHUB_CLIENT_SECRET, callback: /saml2_auth/github/callback/, label: GitHub}
microsoft: {id: MICROSOFT_CLIENT_ID, secret: MICROSOFT_CLIENT_SECRET, callback: /saml2_auth/microsoft/callback/, label: Microsoft}
{{- end -}}

{{/* The Secret each externalSecrets.secrets group creates, as JSON
{group: {path, name}}: path is the existingSecret value that names it, name
that value ("" when unset). external-secrets.yaml writes that Secret and
validate.yaml requires the name. */}}
{{- define "futureagi.externalSecrets.targets" -}}
{{- $out := dict -}}
{{- range $group, $path := dict
      "app" "secrets.existingSecret"
      "llm" "secrets.llm.existingSecret"
      "license" "license.existingSecret"
      "email" "config.email.existingSecret"
      "google" "auth.google.existingSecret"
      "github" "auth.github.existingSecret"
      "microsoft" "auth.microsoft.existingSecret"
      "admin" "bootstrap.admin.existingSecret"
      "postgres" "postgres.existingSecret"
      "trajectdb" "trajectdb.existingSecret"
      "redis" "redis.existingSecret"
      "objectStorage" "objectStorage.existingSecret" -}}
{{- $name := $.Values -}}
{{- range splitList "." $path }}{{ $name = get ($name | default dict) . }}{{ end -}}
{{- $_ := set $out $group (dict "path" $path "name" ($name | default "" | toString)) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* Providers with a client configured, as a list of names. */}}
{{- define "futureagi.sso.enabled" -}}
{{- $out := list -}}
{{- range $provider, $names := include "futureagi.sso.envNames" . | fromYaml -}}
{{- $p := dig $provider dict ($.Values.auth | default dict) -}}
{{- if or $p.existingSecret $p.clientId $p.clientSecret }}{{ $out = append $out $provider }}{{ end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* Plain license and SSO variables of the Python processes, as YAML. */}}
{{- define "futureagi.env.enterprisePlain" -}}
{{- $v := .Values -}}
{{- $out := dict -}}
{{- $l := $v.license | default dict -}}
{{- if include "futureagi.license.source" . -}}
{{- $_ := set $out "EE_LICENSE_CLOCK_SKEW_SECONDS" (toString ($l.clockSkewSeconds | default 300)) -}}
{{- end -}}
{{- with $l.url }}{{ $_ := set $out "FUTURE_AGI_LICENSE_URL" . }}{{ end -}}
{{- with $l.publicKey }}{{ $_ := set $out "EE_LICENSE_PUBLIC_KEY" . }}{{ end -}}
{{- if ne (include "futureagi.license.heartbeat" .) "true" -}}
{{- $_ := set $out "FUTURE_AGI_ENTERPRISE_HEARTBEAT_DISABLED" "true" -}}
{{- end -}}
{{- range $provider, $names := include "futureagi.sso.envNames" . | fromYaml -}}
{{- $p := dig $provider dict ($v.auth | default dict) -}}
{{- if and $p.clientId (not $p.existingSecret) }}{{ $_ := set $out $names.id $p.clientId }}{{ end -}}
{{- end -}}
{{- toYaml $out -}}
{{- end -}}

{{/* ---------------------------------------------------------------------
Proxy, CA bundle and air-gap
--------------------------------------------------------------------- */}}

{{/* "true" when global.caBundle names a ConfigMap or Secret. */}}
{{- define "futureagi.caBundle.enabled" -}}
{{- $ca := .Values.global.caBundle | default dict -}}
{{- if or $ca.configMap $ca.secret -}}true{{- end -}}
{{- end -}}

{{- define "futureagi.caBundle.path" -}}/etc/futureagi/ca/ca.crt{{- end -}}

{{- define "futureagi.caBundle.volume" -}}
{{- if include "futureagi.caBundle.enabled" . -}}
{{- $ca := .Values.global.caBundle -}}
- name: ca-bundle
  {{- if $ca.configMap }}
  configMap:
    name: {{ $ca.configMap }}
  {{- else }}
  secret:
    secretName: {{ $ca.secret }}
  {{- end }}
    items:
      - key: {{ $ca.key | default "ca.crt" }}
        path: ca.crt
{{- end -}}
{{- end -}}

{{- define "futureagi.caBundle.volumeMount" -}}
{{- if include "futureagi.caBundle.enabled" . -}}
- name: ca-bundle
  mountPath: /etc/futureagi/ca
  readOnly: true
{{- end -}}
{{- end -}}

{{/* The CA that signed TrajectDB's HTTPS certificate, for its three clients: the
Python pods, fi-collector and pg-mirror. A file of its own and not only part of
global.caBundle, because pg-mirror does not read SSL_CERT_FILE at all.
JSON {kind, name, key}: trajectdb.caCert, else the bundled server's own TLS
Secret; {} when neither names one. */}}
{{- define "futureagi.trajectdb.caSource" -}}
{{- $t := .Values.trajectdb -}}
{{- $ca := $t.caCert | default dict -}}
{{- if ne (include "futureagi.trajectdb.https" .) "true" -}}{}
{{- else if $ca.configMap -}}
{{- dict "kind" "configMap" "name" $ca.configMap "key" ($ca.key | default "ca.crt") | toJson -}}
{{- else if $ca.secret -}}
{{- dict "kind" "secret" "name" $ca.secret "key" ($ca.key | default "ca.crt") | toJson -}}
{{- else if and (eq $t.mode "bundled") $t.bundled.tls.existingSecret $t.bundled.tls.caKey -}}
{{- dict "kind" "secret" "name" $t.bundled.tls.existingSecret "key" $t.bundled.tls.caKey | toJson -}}
{{- else -}}{}
{{- end -}}
{{- end -}}

{{/* Where a pod finds it: its own mount, else global.caBundle. Empty over HTTP,
and when the certificate is to be checked against the public CAs. */}}
{{- define "futureagi.trajectdb.caPath" -}}
{{- if get (include "futureagi.trajectdb.caSource" . | fromJson) "name" -}}/etc/futureagi/trajectdb-ca/ca.crt
{{- else if and (eq (include "futureagi.trajectdb.https" .) "true") (include "futureagi.caBundle.enabled" .) -}}
{{- include "futureagi.caBundle.path" . -}}
{{- end -}}
{{- end -}}

{{- define "futureagi.trajectdb.caVolume" -}}
{{- $ca := include "futureagi.trajectdb.caSource" . | fromJson -}}
{{- if $ca.name -}}
- name: trajectdb-ca
  {{- if eq $ca.kind "configMap" }}
  configMap:
    name: {{ $ca.name }}
  {{- else }}
  secret:
    secretName: {{ $ca.name }}
  {{- end }}
    items:
      - key: {{ $ca.key }}
        path: ca.crt
{{- end -}}
{{- end -}}

{{- define "futureagi.trajectdb.caVolumeMount" -}}
{{- if get (include "futureagi.trajectdb.caSource" . | fromJson) "name" -}}
- name: trajectdb-ca
  mountPath: /etc/futureagi/trajectdb-ca
  readOnly: true
{{- end -}}
{{- end -}}

{{/* Root CA PEM bundle for TrajectDB's cold object-store HTTPS requests
(gs:// and s3:// on minimal container images without system CA roots).
JSON {kind, name, key} from trajectdb.bundled.objectStore.caBundle, or {}. */}}
{{- define "futureagi.trajectdb.objectStore.caSource" -}}
{{- $os := .Values.trajectdb.bundled.objectStore | default dict -}}
{{- $ca := $os.caBundle | default dict -}}
{{- if not ($os.enabled | default false) -}}{}
{{- else if $ca.configMap -}}
{{- dict "kind" "configMap" "name" $ca.configMap "key" ($ca.key | default "ca.crt") | toJson -}}
{{- else if $ca.secret -}}
{{- dict "kind" "secret" "name" $ca.secret "key" ($ca.key | default "ca.crt") | toJson -}}
{{- else -}}{}
{{- end -}}
{{- end -}}

{{/* Mounted CA path for TrajectDB object-store HTTPS: objectStore.caBundle,
else global.caBundle, else empty. */}}
{{- define "futureagi.trajectdb.objectStore.caPath" -}}
{{- if get (include "futureagi.trajectdb.objectStore.caSource" . | fromJson) "name" -}}/run/trajectdb/object-store-ca/ca.crt
{{- else if and (.Values.trajectdb.bundled.objectStore.enabled | default false) (include "futureagi.caBundle.enabled" .) -}}
{{- include "futureagi.caBundle.path" . -}}
{{- end -}}
{{- end -}}

{{- define "futureagi.trajectdb.objectStore.caVolume" -}}
{{- $ca := include "futureagi.trajectdb.objectStore.caSource" . | fromJson -}}
{{- if $ca.name -}}
- name: object-store-ca
  {{- if eq $ca.kind "configMap" }}
  configMap:
    name: {{ $ca.name }}
  {{- else }}
  secret:
    secretName: {{ $ca.name }}
  {{- end }}
    items:
      - key: {{ $ca.key }}
        path: ca.crt
{{- end -}}
{{- end -}}

{{- define "futureagi.trajectdb.objectStore.caVolumeMount" -}}
{{- if get (include "futureagi.trajectdb.objectStore.caSource" . | fromJson) "name" -}}
- name: object-store-ca
  mountPath: /run/trajectdb/object-store-ca
  readOnly: true
{{- end -}}
{{- end -}}

{{/* NO_PROXY: localhost, the cluster's service suffixes, every Service of the
release, the PostgreSQL, TrajectDB, Redis and Temporal hosts, then
global.proxy.noProxy. An external object-storage endpoint is left out: a
public S3 endpoint may only be reachable through the proxy. */}}
{{- define "futureagi.noProxy" -}}
{{- $root := . -}}
{{- $v := .Values -}}
{{- $ns := .Release.Namespace -}}
{{- $hosts := list "localhost" "127.0.0.1" "::1" (printf ".%s" $ns) (printf ".%s.svc" $ns) ".svc" ".cluster.local" -}}
{{- range $c := list "backend" "frontend" "fi-collector" "agentcc-gateway" "serving" "code-executor" "postgres" "trajectdb" "pg-mirror" "redis" "temporal" "minio" -}}
{{- $hosts = append $hosts (include "futureagi.component" (dict "root" $root "component" $c)) -}}
{{- end -}}
{{- $hosts = append $hosts (include "futureagi.postgres.host" $root) -}}
{{- $hosts = append $hosts (include "futureagi.trajectdb.host" $root) -}}
{{- $hosts = append $hosts (include "futureagi.redis.host" $root) -}}
{{- $hosts = append $hosts (include "futureagi.temporal.address" $root | splitList ":" | first) -}}
{{- with dig "pooler" "host" "" (.Values.postgres | default dict) }}{{ $hosts = append $hosts . }}{{ end -}}
{{- with dig "readReplica" "host" "" (.Values.postgres | default dict) }}{{ $hosts = append $hosts . }}{{ end -}}
{{- range splitList "," (dig "proxy" "noProxy" "" $v.global | toString) }}{{ with trim . }}{{ $hosts = append $hosts . }}{{ end }}{{ end -}}
{{- $hosts | compact | uniq | join "," -}}
{{- end -}}

{{/* Chart-level environment shared by the Future AGI pods: the proxy, the CA
bundle and the air-gap switches, as YAML. dict "root" $ "kind" <kind>, where
kind is python (backend, workers, bootstrap), serving, collector, gateway or
frontend. A component's extraEnv wins over all of it. */}}
{{- define "futureagi.env.platform" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
{{- $kind := .kind -}}
{{- $out := dict -}}
{{- $proxy := $v.global.proxy | default dict -}}
{{- if and $proxy.existingSecret (ne $kind "frontend") -}}
{{- $noProxy := include "futureagi.noProxy" $root -}}
{{- $_ := set $out "NO_PROXY" $noProxy -}}
{{- $_ := set $out "no_proxy" $noProxy -}}
{{- else if and (not $proxy.existingSecret) (or $proxy.httpProxy $proxy.httpsProxy) -}}
{{- $noProxy := include "futureagi.noProxy" $root -}}
{{- with $proxy.httpProxy }}{{ $_ := set $out "HTTP_PROXY" . }}{{ $_ := set $out "http_proxy" . }}{{ end -}}
{{- with $proxy.httpsProxy }}{{ $_ := set $out "HTTPS_PROXY" . }}{{ $_ := set $out "https_proxy" . }}{{ end -}}
{{- $_ := set $out "NO_PROXY" $noProxy -}}
{{- $_ := set $out "no_proxy" $noProxy -}}
{{- end -}}
{{- if and (include "futureagi.caBundle.enabled" $root) (ne $kind "frontend") -}}
{{- $path := include "futureagi.caBundle.path" $root -}}
{{- $_ := set $out "SSL_CERT_FILE" $path -}}
{{- if has $kind (list "python" "serving") -}}
{{- $_ := set $out "REQUESTS_CA_BUNDLE" $path -}}
{{- $_ := set $out "CURL_CA_BUNDLE" $path -}}
{{- $_ := set $out "NODE_EXTRA_CA_CERTS" $path -}}
{{- end -}}
{{- if and (has $kind (list "python" "collector")) (eq $v.postgres.mode "external") (has $v.postgres.external.sslMode (list "verify-ca" "verify-full")) -}}
{{- $_ := set $out "PGSSLROOTCERT" $path -}}
{{- end -}}
{{- if and (eq $kind "pg-mirror") (eq $v.postgres.mode "external") -}}
{{- $_ := set $out "TRAJECTDB_PG_CA_CERT" $path -}}
{{- end -}}
{{- end -}}
{{- $trajectdbCaEnv := get (dict "python" "TRAJECTDB_CA_CERT" "collector" "FI_TRAJECTDB_CA_CERT_FILE" "pg-mirror" "TRAJECTDB_PG_TARGET_CA_CERT") $kind -}}
{{- with include "futureagi.trajectdb.caPath" $root -}}
{{- if $trajectdbCaEnv }}{{ $_ := set $out $trajectdbCaEnv . }}{{ end -}}
{{- end -}}
{{- if eq $kind "pg-mirror" -}}
{{- /* The mirror has no "allow", and wherever it ends up with TLS it checks the certificate and the host name. */ -}}
{{- $sslMode := ternary "disable" $v.postgres.external.sslMode (eq $v.postgres.mode "bundled") -}}
{{- $_ := set $out "TRAJECTDB_PG_TLS_MODE" (ternary "prefer" $sslMode (eq $sslMode "allow")) -}}
{{- end -}}
{{- if eq (toString $v.global.airgap) "true" -}}
{{- if has $kind (list "python" "serving") -}}
{{- $_ := set $out "LITELLM_LOCAL_MODEL_COST_MAP" "True" -}}
{{- end -}}
{{- if eq $kind "serving" -}}
{{- $_ := set $out "HF_HUB_OFFLINE" "1" -}}
{{- $_ := set $out "TRANSFORMERS_OFFLINE" "1" -}}
{{- end -}}
{{- end -}}
{{- toYaml $out -}}
{{- end -}}

{{/* Secret-backed platform environment entries (currently authenticated proxy
URLs from global.proxy.existingSecret). Rendered on outbound workloads only. */}}
{{- define "futureagi.env.platformSecrets" -}}
{{- $root := .root -}}
{{- $kind := .kind -}}
{{- $proxy := $root.Values.global.proxy | default dict -}}
{{- if and $proxy.existingSecret (ne $kind "frontend") -}}
{{- range $pair := list
      (list "HTTP_PROXY" "httpProxy")
      (list "http_proxy" "httpProxy")
      (list "HTTPS_PROXY" "httpsProxy")
      (list "https_proxy" "httpsProxy") }}
- name: {{ index $pair 0 }}
  valueFrom:
    secretKeyRef:
      name: {{ $proxy.existingSecret | quote }}
      key: {{ index $pair 1 }}
      optional: true
{{- end }}
{{- end -}}
{{- end -}}

{{/* ---------------------------------------------------------------------
Workload metadata and security contexts
--------------------------------------------------------------------- */}}

{{/* Deployment metadata annotations: reloader.annotations when
reloader.enabled. */}}
{{- define "futureagi.workloadAnnotations" -}}
{{- if dig "enabled" false (.Values.reloader | default dict) -}}
{{- with .Values.reloader.annotations }}
annotations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
{{- end -}}

{{/* "true" when security contexts leave the IDs and seccomp profile to the
platform: global.compatibility.openshift.adaptSecurityContext force, or auto
on a cluster that serves security.openshift.io/v1. */}}
{{- define "futureagi.openshift.adapt" -}}
{{- $mode := dig "compatibility" "openshift" "adaptSecurityContext" "auto" .Values.global | toString -}}
{{- if or (eq $mode "force") (and (eq $mode "auto") (.Capabilities.APIVersions.Has "security.openshift.io/v1")) -}}true{{- end -}}
{{- end -}}
