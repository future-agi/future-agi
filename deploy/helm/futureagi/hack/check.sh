#!/usr/bin/env bash
# Static checks of the chart, the same ones .github/workflows/helm-ci.yml runs:
#   * the chart's defaults, and inconsistent values, refuse to render and say
#     what to set
#   * helm lint --strict and helm template for every value set
#   * upgrades that would change a bundled datastore's volume are refused
#     (against a stand-in for the live StatefulSet)
#   * kubeconform -strict on every rendered manifest, per Kubernetes version
#   * invariants of the rendered manifests (hack/rendered_checks.py), and
#     the backend's behaviour settings against docker-compose.distributed.yml
#   * examples/airgap.yaml's mirror commands copy the images the chart pulls
#   * the install notes and hack/support-bundle.sh keep credentials out
#   * hack/support-bundle.sh stops its port-forward, finished or killed
#   * values.yaml, values.schema.json and the README values table agree
#   * the pre-commit Prettier run skips the templates and those generated files
#   * the ClickHouse config files match the ones the Standalone install uses
#   * the UI's security headers match the frontend image's
#
#   deploy/helm/futureagi/hack/check.sh
#
# HELM, KUBECONFORM and PYTHON (with PyYAML) name the binaries (default: from
# PATH), KUBE_VERSIONS the Kubernetes versions to validate against,
# KUBE_SCHEMAS and CRD_SCHEMAS override the pinned kubeconform schema
# locations, and OUT_DIR is where rendered manifests go (default: a temp dir).
set -euo pipefail

chart=$(cd "$(dirname "$0")/.." && pwd)
repo=$(cd "$chart/../../.." && pwd)
helm=${HELM:-helm}
kubeconform=${KUBECONFORM:-kubeconform}
# Python 3 with PyYAML.
python=${PYTHON:-python3}
# The oldest Kubernetes the chart supports (Chart.yaml kubeVersion) and the
# newest GA minor kubeconform has schemas for; the workflows use these too.
kube_versions=${KUBE_VERSIONS:-"1.27.0 1.37.0"}
# Pinned Kubernetes JSON schemas (yannh/kubernetes-json-schema) and CRD
# schemas (datreeio/CRDs-catalog), locked to immutable commit SHAs so
# upstream branch changes cannot alter chart validation.
kube_schemas=${KUBE_SCHEMAS:-"https://raw.githubusercontent.com/yannh/kubernetes-json-schema/d1c4696e4196b30341bd6831f1eaead0585ce936/{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json"}
crd_schemas=${CRD_SCHEMAS:-"https://raw.githubusercontent.com/datreeio/CRDs-catalog/949aa8790a8382b195262b7b0655f7c91989fb62/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"}
out=${OUT_DIR:-$(mktemp -d)}
mkdir -p "$out"

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the chart
# refuses to render a chart-managed one there ("API key pepper" in the README).
# Offline renders without secrets.existingSecret pass this render-only value.
pepper=(--set-string secrets.apiSecretPepper=ci-render-only-pepper-never-applied-0000)

# name|values files (space-separated, relative to the chart)
value_sets=(
  "bundled|examples/bundled.yaml"
  "external|examples/external.yaml"
  "ingress|examples/external.yaml examples/ingress.yaml"
  "bundled-ingress|examples/bundled.yaml examples/ingress.yaml ci/bundled-ingress.yaml"
  "all-components|examples/external.yaml examples/ingress.yaml ci/all-components.yaml"
  "overrides|examples/bundled.yaml ci/overrides.yaml"
  "gitops|examples/external.yaml ci/gitops.yaml"
  "digests|examples/bundled.yaml ci/digests.yaml"
  "digests-unpinned|examples/bundled.yaml ci/digests.yaml ci/digests-unpinned.yaml"
  "worker-queues|examples/bundled.yaml ci/worker-queues.yaml"
  "pooler|examples/external.yaml ci/pooler.yaml"
  "gateway-api|examples/bundled.yaml examples/gateway-api.yaml ci/gateway-api.yaml"
  "ingress-traefik|examples/external.yaml examples/ingress-traefik.yaml"
  "local|examples/local.yaml"
  "size-small|examples/external.yaml examples/sizes/small.yaml"
  "size-medium|examples/external.yaml examples/sizes/medium.yaml"
  "size-large|examples/external.yaml examples/sizes/large.yaml"
  "cloud-gke|examples/cloud/gke.yaml"
  "cloud-eks|examples/cloud/eks.yaml"
  "cloud-aks|examples/cloud/aks.yaml"
  # README "Production", step 2, with a cloud file as my-values.yaml.
  "cloud-aks-medium|examples/cloud/aks.yaml examples/sizes/medium.yaml examples/gateway-api.yaml"
  "cloud-aks-large|examples/cloud/aks.yaml examples/sizes/large.yaml examples/gateway-api.yaml"
  "enterprise|examples/external.yaml examples/enterprise.yaml ci/enterprise.yaml"
  "license-legacy|examples/bundled.yaml ci/license-legacy.yaml"
  "proxy-ca|examples/external.yaml ci/proxy-ca.yaml"
  "airgap|examples/external.yaml examples/airgap.yaml"
  "dockerhub-mirror|examples/bundled.yaml ci/dockerhub-mirror.yaml"
  "external-secrets|examples/external.yaml examples/external-secrets.yaml ci/external-secrets.yaml"
  "openshift|examples/bundled.yaml ci/openshift.yaml"
  "tls|examples/bundled.yaml ci/tls.yaml"
  "tls-https-only|examples/bundled.yaml ci/tls.yaml ci/tls-https-only.yaml"
  # No rendered fsGroup: the TLS keys keep the Secret default mode.
  "tls-openshift|examples/bundled.yaml ci/tls.yaml ci/openshift.yaml"
  # The trajectory store as this release ships it: dormant (dedup is refused
  # below), with readMode auto and the settings that exist with dedup off.
  "trajectory|examples/external.yaml ci/trajectory.yaml"
)

echo "== chart defaults: refuse to render, with guidance"
if "$helm" template futureagi "$chart" >"$out/default.txt" 2>&1; then
  fail "the chart rendered without any datastore configured"
fi
# The hint is the first install command most people copy: it must wait long
# enough for the first bootstrap.
for expected in "postgres.external.host is required" "examples/bundled.yaml" "--timeout 20m"; do
  grep -qF -- "$expected" "$out/default.txt" || {
    cat "$out/default.txt" >&2
    fail "the default render error does not mention: $expected"
  }
done
echo "ok   defaults fail with guidance"

echo "== inconsistent values: refuse to render"
# name|expected message|helm arguments (over examples/bundled.yaml)
# An expected message starting with re: is an extended regular expression:
# values.schema.json rejects some values before validate.yaml runs, and Helm
# 3.18+ and Helm 4 word schema errors differently from older Helm 3.
refused=(
  "collector loopback admin bind|fiCollector.extraEnv.FI_ADMIN_ADDR must be a pod-reachable wildcard|--set-string fiCollector.extraEnv.FI_ADMIN_ADDR=127.0.0.1:9500"
  "collector invalid admin port|fiCollector.extraEnv.FI_ADMIN_ADDR must use an unprivileged port|--set-string fiCollector.extraEnv.FI_ADMIN_ADDR=:65536"
  "collector admin overlaps custom OTLP HTTP|FI_ADMIN_ADDR conflicts with FI_HTTP_ADDR on port 9500|--set-string fiCollector.extraEnv.FI_ADMIN_ADDR=:9500 --set-string fiCollector.extraEnv.FI_HTTP_ADDR=:9500"
  "collector admin overlaps custom OTLP gRPC|FI_ADMIN_ADDR conflicts with FI_GRPC_ADDR on port 9500|--set-string fiCollector.extraEnv.FI_ADMIN_ADDR=:9500 --set-string fiCollector.extraEnv.FI_GRPC_ADDR=127.0.0.1:09500"
  "collector cannot resolve receiver port|FI_HTTP_ADDR must specify a numeric port|--set-string fiCollector.extraEnv.FI_HTTP_ADDR=:https-alt"
  "collector admin overlaps OTLP|fiCollector.extraEnv.FI_ADMIN_ADDR must use an unprivileged port|--set-string fiCollector.extraEnv.FI_ADMIN_ADDR=:4318"
  "collector ReadWriteOnce volume with two replicas|fiCollector.persistence with accessMode ReadWriteOnce allows one collector replica|--set fiCollector.persistence.enabled=true --set fiCollector.replicas=2"
  "collector ReadWriteOnce volume with autoscaling|fiCollector.persistence with accessMode ReadWriteOnce allows one collector replica|--set fiCollector.persistence.enabled=true --set fiCollector.autoscaling.enabled=true"
  "collector volume with an unknown access mode|fiCollector.persistence.accessMode must be ReadWriteOnce or ReadWriteMany|--set fiCollector.persistence.enabled=true --set fiCollector.persistence.accessMode=ReadOnlyMany"
  "gateway admin token in ConfigMap|agentccGateway.config.admin.token must not be set in the ConfigMap|--set-string agentccGateway.config.admin.token=t"
  "gateway previous admin token in ConfigMap|agentccGateway.config.admin.previous_token must not be set in the ConfigMap|--set-string agentccGateway.config.admin.previous_token=t"
  "gateway metrics token in ConfigMap|agentccGateway.config.prometheus.token must not be set in the ConfigMap|--set-string agentccGateway.config.prometheus.token=fixture"
  "gateway plain metrics token|agentccGateway.metricsToken.existingSecret|--set-string agentccGateway.extraEnv.AGENTCC_METRICS_TOKEN=fixture"
  "shared plain metrics token|agentccGateway.metricsToken.existingSecret|--set-string config.extraEnv.AGENTCC_METRICS_TOKEN=fixture"
  "webhook plain metrics token|agentccGateway.metricsToken.existingSecret|--set backend.logsWebhook.enabled=true --set-string backend.logsWebhook.extraEnv.AGENTCC_METRICS_TOKEN=fixture"
  "shared metrics token|agentccGateway.metricsToken.existingSecret|--set-string secrets.extra.AGENTCC_METRICS_TOKEN=fixture"
  "gateway control-plane token in ConfigMap|agentccGateway.config.control_plane.token must not be set in the ConfigMap|--set-string agentccGateway.config.control_plane.token=t"
  "gateway control-plane admin token in ConfigMap|agentccGateway.config.control_plane.admin_token must not be set in the ConfigMap|--set-string agentccGateway.config.control_plane.admin_token=t"
  "gateway webhook secret in ConfigMap|agentccGateway.config.control_plane.webhook_secret must not be set in the ConfigMap|--set-string agentccGateway.config.control_plane.webhook_secret=t"
  "gateway TLS without a Secret|agentccGateway.tls.existingSecret is required|--set agentccGateway.tls.enabled=true"
  "frontend TLS without a Secret|frontend.tls.existingSecret is required|--set frontend.tls.enabled=true"
  "gateway TLS overlaps HTTP|agentccGateway.tls.port must differ|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.port=8080"
  "frontend TLS overlaps HTTP|frontend.tls.port must differ|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set frontend.tls.port=8080"
  "gateway HTTPS Service port overlaps HTTP|agentccGateway.tls.servicePort must differ|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.servicePort=8080"
  "frontend HTTPS Service port overlaps HTTP|frontend.tls.servicePort must differ|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set frontend.tls.servicePort=80"
  "gateway without a listener|agentccGateway.tls.httpEnabled=false requires agentccGateway.tls.enabled=true|--set agentccGateway.tls.httpEnabled=false"
  "frontend without a listener|frontend.tls.httpEnabled=false requires frontend.tls.enabled=true|--set frontend.tls.httpEnabled=false"
  "HTTPS-only gateway with HTTP Gateway API route|agentccGateway.tls.httpEnabled=false cannot be used with gatewayApi.llmGateway.enabled|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.httpEnabled=false --set global.caBundle.secret=ca --set gatewayApi.enabled=true --set gatewayApi.llmGateway.enabled=true"
  "HTTPS-only frontend with Ingress|frontend.tls.httpEnabled=false cannot be used with ingress.enabled or gatewayApi.enabled|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set frontend.tls.httpEnabled=false --set ingress.enabled=true"
  "HTTPS-only frontend with Gateway API|frontend.tls.httpEnabled=false cannot be used with ingress.enabled or gatewayApi.enabled|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set frontend.tls.httpEnabled=false --set gatewayApi.enabled=true"
  "HTTPS-only gateway without a CA bundle|agentccGateway.tls.httpEnabled=false requires global.caBundle|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.httpEnabled=false"
  "HTTPS frontend with remote plain HTTP API|frontend.tls.enabled needs an HTTPS urls.api|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set urls.api=http://api.example.com"
  "HTTPS frontend with remote HTTP API, upper-case scheme|frontend.tls.enabled needs an HTTPS urls.api|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set urls.api=HTTP://api.example.com"
  "HTTPS-only gateway: the CA bundle replaces the trust store|it replaces the pods' trust store, so it must hold the public roots as well as the gateway CA|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.httpEnabled=false"
  "HTTPS frontend with remote plain HTTP app URL|frontend.tls.enabled needs an HTTPS urls.app|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set urls.api=https://api.example.com --set urls.app=http://app.example.com"
  "HTTPS frontend with remote HTTP app URL, upper-case scheme|frontend.tls.enabled needs an HTTPS urls.app|--set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe --set urls.api=https://api.example.com --set urls.app=HTTP://app.example.com"
  "a gateway reload interval over a minute|agentccGateway.tls.reloadInterval must be above zero and at most 1m|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.reloadInterval=2m"
  "a gateway reload interval just over a minute|agentccGateway.tls.reloadInterval must be above zero and at most 1m|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.reloadInterval=1m0.5s"
  "a zero gateway reload interval|agentccGateway.tls.reloadInterval must be above zero and at most 1m|--set agentccGateway.tls.enabled=true --set agentccGateway.tls.existingSecret=gw --set agentccGateway.tls.reloadInterval=0s"
  "a gateway reload interval with an unknown unit|re:reloadInterval.*oes not match pattern|--set agentccGateway.tls.reloadInterval=30sec"
  "a gateway reload interval that is not a duration|re:reloadInterval.*oes not match pattern|--set-string agentccGateway.tls.reloadInterval=30"
  "two sources for the previous admin token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the Secret named by secrets.existingSecret|--set secrets.existingSecret=app --set-string secrets.extra.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "two sources for the admin token|put AGENTCC_ADMIN_TOKEN in the Secret named by secrets.existingSecret|--set secrets.existingSecret=app --set-string secrets.extra.AGENTCC_ADMIN_TOKEN=fixture"
  "shared plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string config.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "backend plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string backend.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "gateway plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string agentccGateway.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "worker plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string worker.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "frontend plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string frontend.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "collector plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string fiCollector.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "serving plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string serving.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "executor plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set-string codeExecutor.extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "queue plain rotation token|put AGENTCC_ADMIN_TOKEN_PREVIOUS in the app Secret|--set worker.queues[0].name=tasks_s --set-string worker.queues[0].extraEnv.AGENTCC_ADMIN_TOKEN_PREVIOUS=fixture"
  "shared plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string config.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "backend plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string backend.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  # A padded name renders as the plain one. The JSON escape for its space keeps
  # the space out of the word list.
  'backend plain admin token, padded name|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-json backend.extraEnv={"AGENTCC_ADMIN_TOKEN\u0020":"fixture"}'
  "gateway plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string agentccGateway.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "worker plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string worker.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "frontend plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string frontend.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "collector plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string fiCollector.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "serving plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string serving.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "executor plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set-string codeExecutor.extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "queue plain admin token|put AGENTCC_ADMIN_TOKEN in the app Secret|--set worker.queues[0].name=tasks_s --set-string worker.queues[0].extraEnv.AGENTCC_ADMIN_TOKEN=fixture"
  "gateway plain control-plane token|remove AGENTCC_CONTROL_PLANE_TOKEN from extraEnv|--set-string agentccGateway.extraEnv.AGENTCC_CONTROL_PLANE_TOKEN=fixture"
  "gateway plain control-plane token without sync|remove AGENTCC_CONTROL_PLANE_TOKEN from extraEnv|--set agentccGateway.controlPlaneSync=false --set-string agentccGateway.extraEnv.AGENTCC_CONTROL_PLANE_TOKEN=fixture"
  "shared plain control-plane token|remove AGENTCC_CONTROL_PLANE_TOKEN from extraEnv|--set-string config.extraEnv.AGENTCC_CONTROL_PLANE_TOKEN=fixture"
  "recaptcha without its key|config.recaptcha needs secrets.extra.RECAPTCHA_SECRET_KEY|--set config.recaptcha=true"
  "gateway replicas without Redis|agentccGateway runs more than one replica without Redis|--set agentccGateway.replicas=2 --set agentccGateway.redis.enabled=false"
  "gateway Redis over TLS|the gateway has no Redis TLS|--set redis.mode=external --set redis.external.host=r --set redis.external.tls=true --set agentccGateway.redis.enabled=true"
  "a ClickHouse user the bundled server lacks|clickhouse.user must be default with clickhouse.mode=bundled|--set clickhouse.user=fa"
  "an autoscaled gateway with Redis over TLS|to a Redis without TLS, or run one replica with agentccGateway.redis.enabled=false|--set redis.mode=external --set redis.external.host=r --set redis.external.tls=true --set agentccGateway.autoscaling.enabled=true"
  "Enterprise without a license|edition=ee needs a license|--set edition=ee"
  "an unknown edition|re:edition.*must be one of|--set edition=enterprise"
  "two license sources|set license.existingSecret or license.key, not both|--set license.key=k --set license.existingSecret=s"
  "noProxy without a proxy|global.proxy.noProxy is set without|--set global.proxy.noProxy=.corp"
  "a proxy that is not a URL|re:httpsProxy.*oes not match pattern|--set global.proxy.httpsProxy=proxy:3128"
  "two CA bundle sources|global.caBundle.configMap or global.caBundle.secret, not both|--set global.caBundle.configMap=a --set global.caBundle.secret=b"
  "air-gapped serving without its volume|global.airgap with serving.enabled needs serving.persistence.enabled|--set global.airgap=true --set serving.enabled=true"
  "half an OAuth client|auth.google needs both clientId and clientSecret|--set auth.google.clientId=x"
  "an ExternalSecret the chart would not read|externalSecrets.secrets.app needs secrets.existingSecret|--set externalSecrets.enabled=true --set externalSecrets.secretStoreRef.name=vault --set externalSecrets.secrets.app.dataFrom[0].extract.key=a"
  "an unknown OpenShift mode|re:adaptSecurityContext.*must be one of|--set global.compatibility.openshift.adaptSecurityContext=on"
  "an unknown ExternalSecret group|re:[Pp]roperty ?[Nn]ame.*vault|--set externalSecrets.secrets.vault.dataFrom[0].extract.key=a"
  "an LLM gateway host shared with the API|gatewayApi.llmGateway.host must differ from the app and API hosts|--set gatewayApi.enabled=true --set gatewayApi.parentRefs[0].name=gw --set gatewayApi.app.host=app.example.com --set gatewayApi.api.host=api.example.com --set gatewayApi.llmGateway.enabled=true --set gatewayApi.llmGateway.host=api.example.com"
  "an LLM gateway host shared with the app|gatewayApi.llmGateway.host must differ from the app and API hosts|--set gatewayApi.enabled=true --set gatewayApi.parentRefs[0].name=gw --set gatewayApi.app.host=app.example.com --set gatewayApi.api.host=api.example.com --set gatewayApi.llmGateway.enabled=true --set gatewayApi.llmGateway.host=app.example.com"
  "trajectory dedup on, which this release's collector refuses|fiCollector.trajectory.dedupMode=on: this release's collector refuses any dedup mode other than off at startup|--set-string fiCollector.trajectory.dedupMode=on --set-string backend.trajectoryStore.readMode=auto"
  "trajectory dedup as a YAML boolean, which this release's collector refuses|fiCollector.trajectory.dedupMode=on: this release's collector refuses any dedup mode other than off at startup|--set fiCollector.trajectory.dedupMode=true --set-string backend.trajectoryStore.readMode=auto"
  "trajectory canary, which this release's collector refuses|fiCollector.trajectory.dedupMode=canary: this release's collector refuses any dedup mode other than off at startup|--set fiCollector.trajectory.dedupMode=canary --set fiCollector.trajectory.canaryProjects=11111111-1111-4111-8111-111111111111 --set-string backend.trajectoryStore.readMode=auto"
  "trajectory dedup with readers false|fiCollector.trajectory.dedupMode=on needs backend.trajectoryStore.readMode auto or true|--set-string fiCollector.trajectory.dedupMode=on --set backend.trajectoryStore.readMode=false"
  "trajectory canary without projects|fiCollector.trajectory.dedupMode=canary needs fiCollector.trajectory.canaryProjects|--set fiCollector.trajectory.dedupMode=canary --set-string backend.trajectoryStore.readMode=auto"
  "trajectory dedup over a TLS Redis without accepting collector metering|set fiCollector.trajectory.acceptCollectorRedisMetering=true to accept that|--set fiCollector.trajectory.dedupMode=canary --set fiCollector.trajectory.canaryProjects=11111111-1111-4111-8111-111111111111 --set-string backend.trajectoryStore.readMode=auto --set redis.mode=external --set redis.external.host=redis.example.internal --set redis.external.tls=true"
  "trajectory billing flag without dedup|fiCollector.trajectory.billDedupedBytes=true does nothing with dedupMode=off|--set fiCollector.trajectory.billDedupedBytes=true"
  "an unknown trajectory dedup mode|re:dedupMode|--set fiCollector.trajectory.dedupMode=shadow"
  "trajectory canary over a TLS Redis, which this release's collector refuses|fiCollector.trajectory.dedupMode=canary: this release's collector refuses any dedup mode other than off at startup|--set fiCollector.trajectory.dedupMode=canary --set fiCollector.trajectory.canaryProjects=11111111-1111-4111-8111-111111111111 --set fiCollector.trajectory.acceptCollectorRedisMetering=true --set-string backend.trajectoryStore.readMode=auto --set redis.mode=external --set redis.external.host=redis.example.internal --set redis.external.tls=true"
  "trajectory canary report projects with dedup off|backend.trajectoryStore.canaryReportProjects needs fiCollector.trajectory.dedupMode canary or on|--set backend.trajectoryStore.canaryReportProjects=11111111-1111-4111-8111-111111111111"
  "a seen-store Redis password in extraEnv|fiCollector.extraEnv.FI_TRAJECTORY_SEEN_REDIS_PASSWORD would render the seen store's Redis password as a plain value|--set-string fiCollector.extraEnv.FI_TRAJECTORY_SEEN_REDIS_PASSWORD=example-only"
  "a seen-store Redis address with a password|fiCollector.trajectory.seenRedis.address carries a user or password|--set-string fiCollector.trajectory.seenRedis.address=rediss://:example-only@seen-redis:6380/0"
  "an OTLP/gRPC host shared with the LLM gateway|gatewayApi.otlpGrpc.host is required and must differ from the HTTP route hosts|--set gatewayApi.enabled=true --set gatewayApi.parentRefs[0].name=gw --set gatewayApi.app.host=app.example.com --set gatewayApi.api.host=api.example.com --set gatewayApi.llmGateway.enabled=true --set gatewayApi.llmGateway.host=llm.example.com --set gatewayApi.otlpGrpc.enabled=true --set gatewayApi.otlpGrpc.host=llm.example.com"
  "wildcard ALLOWED_HOSTS with public API URL|config.allowedHosts cannot be '*' when the API has a public URL|--set urls.api=https://api.example.com --set config.allowedHosts=*"
  "wildcard CORS_ALLOWED_ORIGINS with public UI URL|config.corsAllowedOrigins cannot be '*' when the UI has a public URL|--set urls.app=https://app.example.com --set config.corsAllowedOrigins=*"
  "production on external postgres without a public API URL|production install with external postgres requires a public API URL|--set postgres.mode=external --set postgres.external.host=pg --set urls.app=https://app.example.com"
  "production on external postgres without a public UI URL|production install with external postgres requires a public UI URL|--set postgres.mode=external --set postgres.external.host=pg --set urls.api=https://api.example.com"
)
for case in "${refused[@]}"; do
  IFS='|' read -r name expected args <<<"$case"
  # shellcheck disable=SC2086 # args is a word list
  if "$helm" template futureagi "$chart" -f "$chart/examples/bundled.yaml" "${pepper[@]}" $args >"$out/refused.txt" 2>&1; then
    fail "rendered despite: $name"
  fi
  if [[ $expected == re:* ]]; then
    expected=${expected#re:}
    grep_mode=-qE
  else
    grep_mode=-qF
  fi
  grep "$grep_mode" -- "$expected" "$out/refused.txt" || {
    cat "$out/refused.txt" >&2
    fail "the error for \"$name\" does not mention: $expected"
  }
  echo "ok   $name"
done
rm -f "$out/refused.txt"

echo "== opt-outs: wildcard hosts and origins, no NetworkPolicies, only when asked"
# The defaults name the hosts and origins and render NetworkPolicies
# (rendered_checks.py); an evaluation behind a port-forward may still ask for
# the old allow-all behaviour explicitly.
"$helm" template futureagi "$chart" -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set-string 'config.allowedHosts=*' \
  --set-string 'config.corsAllowedOrigins=*' --set networkPolicy.enabled=false >"$out/opt-out.txt" 2>&1 || {
  cat "$out/opt-out.txt" >&2
  fail "explicit '*' hosts and origins with networkPolicy.enabled=false did not render"
}
grep -q 'kind: NetworkPolicy' "$out/opt-out.txt" && fail "networkPolicy.enabled=false still renders NetworkPolicies"
grep -A1 -- '- name: ALLOWED_HOSTS$' "$out/opt-out.txt" | grep -qF 'value: "*"' || fail "config.allowedHosts=* is not ALLOWED_HOSTS=*"
grep -q -- '- name: CORS_ALLOWED_ORIGINS$' "$out/opt-out.txt" && fail "config.corsAllowedOrigins=* still sets CORS_ALLOWED_ORIGINS"
rm -f "$out/opt-out.txt"
echo "ok   allowedHosts=* corsAllowedOrigins=* networkPolicy.enabled=false"

echo "== an HTTPS-only frontend without urls.app: the API accepts its origin"
# NOTES.txt forwards its https port to local port 3000: https://localhost:3000.
"$helm" template futureagi "$chart" -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set frontend.tls.enabled=true \
  --set frontend.tls.existingSecret=fe --set frontend.tls.httpEnabled=false >"$out/cors-tls.txt" 2>&1 || {
  cat "$out/cors-tls.txt" >&2
  fail "an HTTPS-only frontend without urls.app did not render"
}
cors_tls=$(grep -A1 -- '- name: CORS_ALLOWED_ORIGINS$' "$out/cors-tls.txt" | sed -n 's/^ *value: //p' | tr -d '"' | sort -u)
[[ $cors_tls == 'http://localhost:3000,https://localhost:3000' ]] ||
  fail "CORS_ALLOWED_ORIGINS of an HTTPS-only frontend without urls.app is $cors_tls, not http and https localhost:3000"
rm -f "$out/cors-tls.txt"
echo "ok   http://localhost:3000,https://localhost:3000"

echo "== gateway reload intervals the gateway accepts render"
for interval in 30s 1.5s 0.5s 500ms 500us 1m 1m0s 0.5m 59.999s 1m0ms; do
  "$helm" template futureagi "$chart" -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set agentccGateway.tls.enabled=true \
    --set agentccGateway.tls.existingSecret=gw --set "agentccGateway.tls.reloadInterval=$interval" >"$out/interval.txt" 2>&1 || {
    cat "$out/interval.txt" >&2
    fail "agentccGateway.tls.reloadInterval=$interval is a duration the gateway accepts, but did not render"
  }
done
rm -f "$out/interval.txt"
echo "ok   30s 1.5s 0.5s 500ms 500us 1m 1m0s 0.5m 59.999s 1m0ms"

echo "== install-time settings: a change to a live StatefulSet's volume is refused"
# `lookup` finds nothing under helm template: a copy of the chart reads the
# live StatefulSet from live.yaml instead.
live_chart="$out/live-chart"
rm -rf "$live_chart"
cp -R "$chart" "$live_chart"
"$python" - "$live_chart/templates/validate.yaml" <<'PY' || fail "validate.yaml no longer looks up the StatefulSet: update this check"
import sys
path = sys.argv[1]
lookup = 'lookup "apps/v1" "StatefulSet" $.Release.Namespace $name'
text = open(path).read()
assert text.count(lookup) == 1
open(path, "w").write(text.replace(lookup, '(get ($.Files.Get "live.yaml" | fromYaml) $name | default dict)'))
PY
# name|storageClassName of the live claim (none: absent)|its size|helm
# arguments (over examples/bundled.yaml)|expected message (empty: renders)
live_cases=(
  "the same volume|none|20Gi||"
  "the same size in other units|none|20Gi|--set postgres.bundled.persistence.size=20480Mi|"
  "a larger volume|none|20Gi|--set postgres.bundled.persistence.size=30Gi|postgres.bundled.persistence.size is 30Gi, but StatefulSet futureagi-postgres was created with 20Gi"
  "the same StorageClass|fast|20Gi|--set global.storageClass=fast|"
  "a StorageClass after the cluster default|none|20Gi|--set global.storageClass=fast|gives storageClassName \"fast\", but StatefulSet futureagi-postgres was created with no storageClassName"
  "no StorageClass (-) after the cluster default|none|20Gi|--set postgres.bundled.persistence.storageClass=-|gives storageClassName \"\" (\"-\"), but StatefulSet futureagi-postgres was created with no storageClassName"
  "the cluster default after no StorageClass (-)|\"\"|20Gi||gives no storageClassName (the cluster default), but StatefulSet futureagi-postgres was created with storageClassName \"\" (\"-\")"
  "no StorageClass (-) kept|\"\"|20Gi|--set global.storageClass=-|"
)
for case in "${live_cases[@]}"; do
  IFS='|' read -r name class size args expected <<<"$case"
  class_line=""
  [ "$class" = none ] || class_line="          storageClassName: $class"$'\n'
  printf 'futureagi-postgres:\n  spec:\n    volumeClaimTemplates:\n      - metadata: {name: data}\n        spec:\n%s          resources: {requests: {storage: %s}}\n' \
    "$class_line" "$size" >"$live_chart/live.yaml"
  # shellcheck disable=SC2086 # args is a word list
  if "$helm" template futureagi "$live_chart" -f "$chart/examples/bundled.yaml" "${pepper[@]}" $args >"$out/live.txt" 2>&1; then
    [ -z "$expected" ] || fail "rendered despite: $name"
  elif [ -z "$expected" ] || ! grep -qF -- "$expected" "$out/live.txt"; then
    cat "$out/live.txt" >&2
    fail "the error for \"$name\" does not mention: ${expected:-(it should render)}"
  fi
  echo "ok   $name"
done
rm -rf "$out/live.txt" "$live_chart"

for set in "${value_sets[@]}"; do
  name=${set%%|*}
  args=()
  for file in ${set#*|}; do
    args+=(-f "$chart/$file")
  done
  # The sets that read the application keys from secrets.existingSecret
  # render as they are; the others take the render-only pepper.
  case " ${set#*|} " in
    *" ci/gitops.yaml "* | *" examples/external-secrets.yaml "*) ;;
    *) args+=("${pepper[@]}") ;;
  esac
  echo "== $name"
  "$helm" lint "$chart" --strict "${args[@]}" >"$out/$name.lint.txt" 2>&1 || {
    cat "$out/$name.lint.txt" >&2
    fail "helm lint ($name)"
  }
  "$helm" template futureagi "$chart" --namespace futureagi "${args[@]}" >"$out/$name.yaml"
  # Rendered for each Kubernetes version: some fields depend on it (the
  # kubelet's preStop sleep action needs 1.30).
  mkdir -p "$out/kube"
  for version in $kube_versions; do
    "$helm" template futureagi "$chart" --namespace futureagi --kube-version "$version" "${args[@]}" >"$out/kube/$name-$version.yaml"
    "$kubeconform" -strict -summary -kubernetes-version "$version" \
      -schema-location "$kube_schemas" -schema-location "$crd_schemas" "$out/kube/$name-$version.yaml" ||
      fail "kubeconform ($name, Kubernetes $version)"
  done
done

for ownership in managed existing; do
  args=(-f "$chart/examples/bundled.yaml")
  if [[ $ownership == existing ]]; then
    args+=(-f "$chart/ci/gitops.yaml")
  else
    args+=("${pepper[@]}")
  fi
  "$helm" template futureagi "$chart" "${args[@]}" \
    --set 'config.extraEnvFrom[0].secretRef.name=other-env' \
    --set 'agentccGateway.extraEnvFrom[0].secretRef.name=other-env' \
    >"$out/$ownership-envfrom.yaml"
done

"$python" - "$out" <<'PY'
import base64
import sys
from pathlib import Path

import yaml

key = "AGENTCC_ADMIN_TOKEN_PREVIOUS"
metrics = "AGENTCC_METRICS_TOKEN"
metrics_ref = {"name": "gateway-scraper", "key": "scrape-token"}
metrics_env = {"name": metrics, "valueFrom": {"secretKeyRef": metrics_ref}}
empty = {"name": key, "value": ""}
other = {"secretRef": {"name": "other-env"}}
receivers = {
    ("Deployment", f"futureagi-{name}", "containers", name)
    for name in ("backend", "agentcc-gateway")
}
for render in ("bundled", "overrides", "gitops", "managed-envfrom", "existing-envfrom"):
    existing = render in {"gitops", "existing-envfrom"}
    secret = "futureagi-app" if existing else "futureagi-secrets"
    with (Path(sys.argv[1]) / f"{render}.yaml").open() as manifest:
        docs = {
            (doc["kind"], doc["metadata"]["name"]): doc
            for doc in yaml.safe_load_all(manifest) if doc
        }
    if not existing:
        data = docs["Secret", secret]["data"]
        if render == "overrides":
            fixtures = {"AGENTCC_ADMIN_TOKEN": b"current-ci", key: b"rotation-ci"}
            for name, value in fixtures.items():
                expected = base64.b64encode(value).decode("ascii")
                assert data.get(name) == expected, (render, name)
        else:
            assert key not in data, (render, key)
    ref = {"name": secret, "key": key}
    if existing:
        ref["optional"] = True
    secret_entry = {"name": key, "valueFrom": {"secretKeyRef": ref}}
    seen = set()
    for (kind, name), doc in docs.items():
        spec = doc.get("spec") or {}
        if kind == "CronJob":
            spec = spec["jobTemplate"]["spec"]
        pod = spec.get("template", {}).get("spec", spec)
        for group in ("containers", "initContainers"):
            for container in pod.get(group, []):
                identity = (kind, name, group, container["name"])
                gateway = identity in receivers and container["name"] == "agentcc-gateway"
                entries = [e for e in container.get("env", []) if e["name"] == metrics]
                assert entries == ([metrics_env] if gateway and render == "overrides" else []), (
                    render, identity, metrics
                )
                entries = [e for e in container.get("env", []) if e["name"] == key]
                sources = container.get("envFrom", [])
                if identity not in receivers:
                    assert entries == ([empty] if other in sources else []), (
                        render, identity, key
                    )
                    continue
                seen.add(identity)
                if render == "overrides":
                    current = "AGENTCC_ADMIN_TOKEN"
                    refs = [e for e in container["env"] if e["name"] == current]
                    assert refs == [{"name": current, "valueFrom": {
                        "secretKeyRef": {"name": secret, "key": current}
                    }}], (render, identity, current)
                expected = secret_entry if existing or render == "overrides" else empty
                assert entries == [expected], (render, identity, key)
                if existing:
                    defaults = sources[-1]["configMapRef"]["name"]
                    assert sources[-1] == {"configMapRef": {"name": defaults}}, (
                        render, identity, key
                    )
                    assert docs["ConfigMap", defaults]["data"] == {key: ""}, (
                        render, identity, key
                    )
                if render.endswith("-envfrom"):
                    assert sources[0] == other, (render, identity, key)
                    # Model a restarted pod: other-env has the old token and the
                    # app Secret has no key. Kubernetes imports sources in order.
                    inherited = {key: "retired-ci"}
                    for source in sources[1:]:
                        source_name = source["configMapRef"]["name"]
                        inherited.update(docs["ConfigMap", source_name]["data"])
                    assert entries[0].get("value", inherited[key]) == "", (
                        render, identity, key
                    )
    assert seen == receivers, (render, key)
PY
rm -f "$out/managed-envfrom.yaml" "$out/existing-envfrom.yaml"

# A saved listener override moves the Pod port, not the client-facing port.
# The GKE policy is checked against the probe in rendered_checks.py.
"$python" - "$out/bundled.yaml" "$out/gateway-api.yaml" <<'PY'
import sys
import yaml

for manifest, expected in zip(sys.argv[1:], (9464, 9500)):
    with open(manifest) as f:
        docs = {d['kind']: d for d in yaml.safe_load_all(f) if d and d['metadata']['name'] == 'futureagi-fi-collector'}
    container = docs['Deployment']['spec']['template']['spec']['containers'][0]
    addr = next(e['value'] for e in container['env'] if e['name'] == 'FI_ADMIN_ADDR')
    ports = {p['name']: p['containerPort'] for p in container['ports']}
    probe = container['readinessProbe']['httpGet']
    service = next(p for p in docs['Service']['spec']['ports'] if p['name'] == 'admin')
    assert addr == f':{expected}', (manifest, addr)
    assert probe['path'] == '/healthz' and ports[probe['port']] == expected, (manifest, probe, ports)
    assert service['port'] == 9464 and ports[service['targetPort']] == expected, (manifest, service, ports)
PY

echo "== GitOps: rendering again changes nothing"
# Argo CD renders on every sync, where `lookup` finds nothing: with the
# keys in secrets.existingSecret, nothing may be generated anew.
"$helm" template futureagi "$chart" --namespace futureagi \
  -f "$chart/examples/external.yaml" -f "$chart/ci/gitops.yaml" >"$out/gitops.again.txt"
diff -u "$out/gitops.yaml" "$out/gitops.again.txt" || fail "a second render of gitops differs"
rm -f "$out/gitops.again.txt"
echo "ok   identical"

echo "== GitOps: no API key pepper is generated without cluster access"
# Without lookup a generated FI_API_SECRET_PEPPER would be new on every render,
# and every stored API key would stop authenticating: helm template and a
# client-side dry run refuse it, with what to set instead.
for source in "" "--set-string secrets.extra.FI_API_SECRET_PEPPER=ci-render-only-pepper-never-applied-0000"; do
  # shellcheck disable=SC2086 # source is a word list
  if "$helm" template futureagi "$chart" --namespace futureagi -f "$chart/examples/bundled.yaml" $source \
    >"$out/pepper.txt" 2>&1; then
    [ -n "$source" ] || fail "rendered a generated FI_API_SECRET_PEPPER without cluster access"
  elif [ -n "$source" ]; then
    cat "$out/pepper.txt" >&2
    fail "secrets.extra.FI_API_SECRET_PEPPER did not render"
  else
    for expected in "secrets.apiSecretPepper or secrets.existingSecret is required" "--dry-run=server"; do
      grep -qF -- "$expected" "$out/pepper.txt" || {
        cat "$out/pepper.txt" >&2
        fail "the refused pepper render does not mention: $expected"
      }
    done
  fi
done
"$helm" template futureagi "$chart" --namespace futureagi -f "$chart/examples/bundled.yaml" "${pepper[@]}" \
  >"$out/pepper.txt"
"$helm" template futureagi "$chart" --namespace futureagi -f "$chart/examples/bundled.yaml" "${pepper[@]}" \
  >"$out/pepper.again.txt"
"$python" - "$out/pepper.txt" "$out/pepper.again.txt" <<'PY2' || fail "an inline secrets.apiSecretPepper renders differently twice"
import sys
import yaml

values = set()
for path in sys.argv[1:]:
    for doc in yaml.safe_load_all(open(path)):
        if doc and doc["kind"] == "Secret" and doc["metadata"]["name"] == "futureagi-secrets":
            values.add(doc["data"]["FI_API_SECRET_PEPPER"])
assert len(values) == 1, "FI_API_SECRET_PEPPER differs between renders"
PY2
rm -f "$out/pepper.txt" "$out/pepper.again.txt"
echo "ok   refused without a source; an inline value renders the same every time"

echo "== openshift-auto (the security.openshift.io/v1 API present)"
"$helm" template futureagi "$chart" --namespace futureagi -f "$chart/examples/bundled.yaml" "${pepper[@]}" \
  --api-versions security.openshift.io/v1 >"$out/openshift-auto.yaml"
echo "ok   rendered"


echo "== executor-relaxed (codeExecutor.confinement=relaxed, the Unconfined opt-out)"
"$helm" template futureagi "$chart" --namespace futureagi -f "$chart/examples/bundled.yaml" "${pepper[@]}" \
  --set codeExecutor.enabled=true --set codeExecutor.confinement=relaxed >"$out/executor-relaxed.yaml"
for version in $kube_versions; do
  "$helm" template futureagi "$chart" --namespace futureagi --kube-version "$version" \
    -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set codeExecutor.enabled=true --set codeExecutor.confinement=relaxed >"$out/kube/executor-relaxed-$version.yaml"
  "$kubeconform" -strict -summary -kubernetes-version "$version" -schema-location "$kube_schemas" "$out/kube/executor-relaxed-$version.yaml" ||
    fail "kubeconform (executor-relaxed, Kubernetes $version)"
done
echo "ok   rendered"

echo "== the install notes print the proxy's host, never its login"
# helm template leaves NOTES.txt out; a client-side dry run renders it. It
# never talks to the caller's cluster (no kubeconfig): Helm 3 wants one for a
# dry run, so it is skipped there.
if KUBECONFIG="$out/no-kubeconfig" "$helm" install futureagi "$chart" --dry-run=client --namespace futureagi \
  -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set global.proxy.httpsProxy=http://corp:notes-123@proxy.corp.example:3128 \
  --set objectStorage.bundled.service.downloadPort=9100 >"$out/notes.txt" 2>&1; then
  sed -n '/^NOTES:/,$p' "$out/notes.txt" >"$out/notes-only.txt"
  if grep -q 'notes-123' "$out/notes-only.txt" || ! grep -qF 'through the proxy proxy.corp.example:3128;' "$out/notes-only.txt"; then
    cat "$out/notes-only.txt" >&2
    fail "the install notes print the proxy URL with its login"
  fi
  # MINIO_URL is http://localhost:<downloadPort>: the port-forward matches it.
  grep -qF 'port-forward svc/futureagi-minio 9100:9000' "$out/notes-only.txt" || {
    cat "$out/notes-only.txt" >&2
    fail "the install notes' MinIO port-forward ignores objectStorage.bundled.service.downloadPort"
  }
  # A login urlParse cannot parse ('#', a stray '%') still renders.
  KUBECONFIG="$out/no-kubeconfig" "$helm" install futureagi "$chart" --dry-run=client --namespace futureagi \
    -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set-string 'global.proxy.httpsProxy=http://corp:n#o%zz@proxy.corp.example:3128' \
    >"$out/notes-odd.txt" 2>&1 || { cat "$out/notes-odd.txt" >&2; fail "install notes with an odd proxy login"; }
  grep -qF 'through the proxy proxy.corp.example:3128;' "$out/notes-odd.txt" || {
    sed -n '/^NOTES:/,$p' "$out/notes-odd.txt" >&2
    fail "the install notes misprint a proxy with an odd login"
  }
  echo "ok   host:port only"
  # An HTTPS-only frontend Service has no http port: forward its https one, to
  # local port 3000, whose https origin the API trusts (APP_URL localhost:3000).
  KUBECONFIG="$out/no-kubeconfig" "$helm" install futureagi "$chart" --dry-run=client --namespace futureagi \
    -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe \
    --set frontend.tls.httpEnabled=false >"$out/notes-tls.txt" 2>&1 || { cat "$out/notes-tls.txt" >&2; fail "install notes with an HTTPS-only frontend"; }
  sed -n '/^NOTES:/,$p' "$out/notes-tls.txt" >"$out/notes-tls-only.txt"
  if ! grep -qF 'port-forward svc/futureagi-frontend 3000:443' "$out/notes-tls-only.txt" ||
    ! grep -qF 'then open https://localhost:3000 ' "$out/notes-tls-only.txt" ||
    grep -qF 'svc/futureagi-frontend 3000:80' "$out/notes-tls-only.txt"; then
    cat "$out/notes-tls-only.txt" >&2
    fail "the install notes forward the HTTP port of an HTTPS-only frontend"
  fi
  KUBECONFIG="$out/no-kubeconfig" "$helm" install futureagi "$chart" --dry-run=client --namespace futureagi \
    -f "$chart/examples/bundled.yaml" "${pepper[@]}" --set frontend.tls.enabled=true --set frontend.tls.existingSecret=fe \
    --set frontend.tls.httpEnabled=false --set frontend.service.type=LoadBalancer >"$out/notes-tls-lb.txt" 2>&1 || { cat "$out/notes-tls-lb.txt" >&2; fail "install notes with an HTTPS-only LoadBalancer frontend"; }
  grep -qF 'https://localhost (LoadBalancer' "$out/notes-tls-lb.txt" && grep -qF 'set urls.app' "$out/notes-tls-lb.txt" || {
    sed -n '/^NOTES:/,$p' "$out/notes-tls-lb.txt" >&2
    fail "the install notes print the HTTP URL of an HTTPS-only LoadBalancer frontend"
  }
  echo "ok   HTTPS-only frontend port-forward"
elif grep -q 'cluster unreachable' "$out/notes.txt"; then
  echo "skip (this Helm needs a cluster for a client-side dry run)"
else
  cat "$out/notes.txt" >&2
  fail "helm install --dry-run=client"
fi

echo "== GitOps examples (not Helm values): YAML and CRD schemas"
for file in "$chart"/examples/gitops/*.yaml; do
  "$python" -c 'import sys, yaml; docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]; assert docs and all("kind" in d for d in docs), sys.argv[1]' "$file" ||
    fail "invalid YAML: $file"
  "$kubeconform" -strict -summary -schema-location "$kube_schemas" -schema-location "$crd_schemas" "$file" ||
    fail "kubeconform ($file)"
done

echo "== examples/airgap.yaml: its mirror commands copy each image the chart then pulls"
# Its list-images.sh arguments and crane copy destination, run on this chart:
# the destinations must be exactly the images external.yaml and airgap.yaml
# pull. A list made with the mirror already set names the mirror as the
# source, and the copy nests it a second time.
airgap=$chart/examples/airgap.yaml
list_args=$(sed -n 's/^#//; /list-images\.sh/,/> images\.txt/p' "$airgap" | tr -d '\\\n' |
  sed -nE 's/.*list-images\.sh [^ ]+ -- +(.*) > images\.txt.*/\1/p')
# shellcheck disable=SC2016 # the example's own $ref, not this script's
mirror_prefix=$(sed -nE 's/.*crane copy "\$ref" "(.*)\$\{ref#\*\/\}".*/\1/p' "$airgap")
if [ -z "$list_args" ] || [ -z "$mirror_prefix" ]; then
  fail "examples/airgap.yaml no longer lists and copies the images the way this check reads them: update it"
fi
list_words=()
# shellcheck disable=SC2086 # list_args is a word list
for word in $list_args; do
  case $word in *.yaml) list_words+=("$chart/examples/$word") ;; *) list_words+=("$word") ;; esac
done
sources=$(HELM="$helm" "$chart/hack/list-images.sh" "$chart" -- "${list_words[@]}")
pulled=$(HELM="$helm" "$chart/hack/list-images.sh" "$chart" -- -f "$chart/examples/external.yaml" -f "$airgap")
copied=$(while read -r ref; do echo "$mirror_prefix${ref#*/}"; done <<<"$sources" | sort)
if [ "$copied" != "$pulled" ]; then
  echo "sources:" >&2
  echo "$sources" >&2
  diff -u <(echo "$pulled") <(echo "$copied") >&2 || true
  fail "examples/airgap.yaml copies its images to other references than the chart pulls"
fi
echo "ok   $(wc -l <<<"$sources" | tr -d ' ') images"

echo "== hack/support-bundle.sh parses and redacts"
bash -n "$chart/hack/support-bundle.sh" || fail "support-bundle.sh does not parse"
if command -v shellcheck >/dev/null; then
  shellcheck "$chart/hack/support-bundle.sh" || fail "shellcheck support-bundle.sh"
fi
# Its redaction functions, on values, log lines, describe output and the
# install notes with secrets in them: by name, and PEM blocks and credentials
# in URLs (a proxy login, a DATABASE_URL in extraEnv) under any name, the
# values included. Each value goes whole (spaces, commas, quotes, a long
# value Helm or pprint folds, the continuation lines of a describe env value,
# a PEM block) and what follows it stays. Each sample is its own call, as
# each file of the bundle is; every secret in them ends in -123.
redactors=$(sed -n '/^sensitive=/,/^run() {/p' "$chart/hack/support-bundle.sh" | sed '$d')
IFS= read -r -d '' samples <<'SAMPLES' || true
printf "license:\n  key: lic-123\n  url: https://licenses\npostgres:\n  password: pg-123\nsecrets:\n  extra:\n    SENTRY_DSN: dsn-123\n" | redact_yaml
printf "global:\n  proxy:\n    httpsProxy: http://corp:proxy-123@proxy.corp:3128\n    noProxy: .corp\nconfig:\n  extraEnv:\n    DATABASE_URL: postgres://app:url-123@db.corp:5432/app\n" | redact_yaml
printf "PG_PASSWORD:  env-123\napi_key=\"log-123\" user=bob\n" | redact_text
printf "      HTTPS_PROXY:   http://corp:describe-123@proxy.corp:3128\n      NO_PROXY:      .corp\n      DATABASE_URL:  postgres://app:dburl-123@db.corp:5432/app\n" | redact_text
printf "NOTE     Outbound traffic goes through http://corp:status-123@proxy.corp:3128; NO_PROXY covers\n" | redact_text
printf "config:\n  extraEnv:\n    DB_URL: postgres://app:p@ss-123@db.corp:5432/app\n" | redact_yaml
redact_yaml <<'EOF'
postgres:
  password: correct horse battery staple and more words past eighty columns fold-123
    folded tail-123
  host: db.corp
bootstrap:
  users:
  - password: item-123
    name: kept-name
config:
  extraEnv:
    GOOGLE_SA_JSON: '{"type":"service_account","project":"p","private_key":"-----BEGIN
      PRIVATE KEY-----\nsa-pem-123\n-----END PRIVATE KEY-----\n","client_email":"x@y"}'
    JWT_SIGNING_PEM: |
      -----BEGIN EC PRIVATE KEY-----
      block-pem-123
      -----END EC PRIVATE KEY-----
    LOG_LEVEL: info
    SA_JSON: '{"type":"service_account","private_key":"-----BEGIN PRIVATE KEY-----\nfolded-pem-123\n-----END
      PRIVATE KEY-----\n","client_email":"x@y"}'
EOF
redact_text <<'EOF'
    Environment:
      SERVICE_PASSWORD:  correct-123 horse, battery staple-123
      PG_PASSWORD:       <set to the key 'password' in secret 'futureagi-postgres'>  Optional: false
      TLS_PRIVATE_KEY:   -----BEGIN RSA PRIVATE KEY-----
                         describe-pem-123
                         -----END RSA PRIVATE KEY-----
      SIGNING_SECRET:    first-line-123
                         second-line-123

      QUOTED_TOKEN:      "open-123
                         close-123"
      QUOTED_PASSWORD:   "quoted-123 horse" battery-123
      SIGNING_KEYS:      "k1-123"
                         k2-123
      API_KEYS:
                         empty-first-line-123
      LOG_LEVEL:         info
    Mounts:
Volumes:
  gcp-credentials:
    Type:        Secret (a volume populated by a Secret)
    SecretName:  futureagi-gcp
    Optional:    false
EOF
redact_text <<'EOF'
2026-09-29T10:00:00.000000000Z loaded -----BEGIN PRIVATE KEY-----
2026-09-29T10:00:00.000000000Z log-pem-123
2026-09-29T10:00:00.000000000Z -----END PRIVATE KEY-----
2026-09-29T10:00:01.000000000Z worker ready
EOF
redact_text <<'EOF'
{"event": "login", "password": "first,second two-123", "user": "bob"}
{"msg": "{\"token\": \"nested value-123\", \"n\": 1}", "level": "info"}
{"max_tokens": 1024, "model": "m1"}
{"credentials": {"id": "a", "key": "obj-123"}, "level": "info"}
{'secret': 'py value-123', 'n': 1}
{'client_secret': 'pprint wraps a long string into parts-123 on the lines '
                  'under its name-123',
 'user': 'bob'}
{"cert": "-----BEGIN CERTIFICATE-----\nMIIC-123\n-----END CERTIFICATE-----\n", "x": 1}
"GET /api/traces/?page=2&api_key=query-123&q=x HTTP/1.1" 200
Annotations:  checksum/secrets: 0f1e2d
              kubectl.kubernetes.io/restartedAt: 2026-09-29T10:00:00Z
EOF
SAMPLES
redacted=$(bash -c "$redactors"$'\n'"$samples")
if grep -qF -- '-123' <<<"$redacted"; then
  echo "$redacted" >&2
  fail "support-bundle.sh redaction leaves a secret"
fi
kept_after_redaction=(
  'https://licenses' 'noProxy: .corp' 'NO_PROXY:      .corp' 'postgres://<redacted>@db.corp:5432/app' 'http://<redacted>@proxy.corp:3128;'
  'api_key="<redacted>" user=bob'
  '  host: db.corp' '    name: kept-name'
  '"private_key":"<redacted>' '    JWT_SIGNING_PEM: |' '    LOG_LEVEL: info'
  "      PG_PASSWORD:       <set to the key 'password' in secret 'futureagi-postgres'>  Optional: false"
  '      SERVICE_PASSWORD:  <redacted>' '      TLS_PRIVATE_KEY:   <redacted>' '      LOG_LEVEL:         info' '    Mounts:'
  '    Type:        Secret (a volume populated by a Secret)' '    Optional:    false'
  'loaded <redacted>' '2026-09-29T10:00:01.000000000Z worker ready'
  '"password": "<redacted>", "user": "bob"}' '\"token\": \"<redacted>\", \"n\": 1}", "level": "info"}'
  '{"max_tokens": <redacted>, "model": "m1"}' '{"credentials": <redacted>' "{'secret': '<redacted>', 'n': 1}"
  "{'client_secret': '<redacted>'" " 'user': 'bob'}"
  '{"cert": "<redacted>\n", "x": 1}' '&api_key=<redacted>&q=x HTTP/1.1" 200'
  '              kubectl.kubernetes.io/restartedAt: 2026-09-29T10:00:00Z'
)
for kept in "${kept_after_redaction[@]}"; do
  grep -qF -- "$kept" <<<"$redacted" || {
    echo "$redacted" >&2
    fail "support-bundle.sh redaction removes: $kept"
  }
done
echo "ok   redacts"

echo "== hack/support-bundle.sh leaves no port-forward behind"
# Against a fake kubectl, helm and curl: kubectl's port-forward is one
# long-lived process, as the real one is, that records its PID. The script
# must stop it, and remove its working directory, when it finishes and when
# it is killed.
fake="$out/support-bundle"
rm -rf "$fake"
mkdir -p "$fake/bin" "$fake/tmp"
cat >"$fake/bin/kubectl" <<'SH'
#!/bin/sh
case " $* " in
  *" port-forward "*) echo $$ >"$FAKE_STATE/port-forward.pid"; exec sleep 300 ;;
  *" get svc -l "*) printf futureagi-backend ;;
  *" get svc futureagi-backend "*) printf 8000 ;;
esac
SH
printf '#!/bin/sh\n' >"$fake/bin/helm"
cat >"$fake/bin/curl" <<'SH'
#!/bin/sh
# /health/ answers once FAKE_STATE/healthy exists and the port-forward, which
# it goes through, is up (has recorded its PID). Until then it fails slowly,
# as a starting backend does, so the script is still waiting (about 50 s of
# retries) when a busy machine gets round to signalling it.
case " $* " in
  *"/health/"*)
    [ -e "$FAKE_STATE/healthy" ] && [ -s "$FAKE_STATE/port-forward.pid" ] && exit 0
    sleep 2
    exit 1 ;;
  *) echo '{}' ;;
esac
SH
chmod +x "$fake/bin/kubectl" "$fake/bin/helm" "$fake/bin/curl"
# env execs the script: the process run or signalled is the script itself.
support_bundle=(env FAKE_STATE="$fake" KUBECTL="$fake/bin/kubectl" HELM="$fake/bin/helm" PATH="$fake/bin:$PATH"
  TMPDIR="$fake/tmp" bash "$chart/hack/support-bundle.sh" -o "$fake/out")
port_forward_stopped() {
  local pid
  pid=$(cat "$fake/port-forward.pid" 2>/dev/null) || fail "support-bundle.sh ($1) did not start its port-forward"
  if kill -0 "$pid" 2>/dev/null; then
    kill "$pid"
    fail "support-bundle.sh ($1) left its port-forward running (PID $pid)"
  fi
  [ -z "$(ls -A "$fake/tmp")" ] || fail "support-bundle.sh ($1) left its working directory"
  rm -f "$fake/port-forward.pid"
}
# Before any other failure: a port-forward the script left must not outlive
# check.sh.
kill_port_forward() {
  kill "$(cat "$fake/port-forward.pid" 2>/dev/null)" 2>/dev/null || true
}
touch "$fake/healthy"
"${support_bundle[@]}" >"$fake/run.txt" 2>&1 || { cat "$fake/run.txt" >&2; kill_port_forward; fail "support-bundle.sh against a fake cluster"; }
ls "$fake/out"/futureagi-support-futureagi-*.tar.gz >/dev/null || { kill_port_forward; fail "support-bundle.sh wrote no bundle"; }
port_forward_stopped "finished"
# Killed while it waits for the backend, with SIGTERM and with Ctrl-C (SIGINT
# to its whole process group): after cleaning up it must die of the signal,
# so that a caller (a loop stopped with Ctrl-C) knows. A shell's $? reads
# 128+n either way, hence Python.
cat >"$fake/kill.py" <<'PY'
# kill.py FAKE SIGNAL CMD...: runs CMD, sends it SIGNAL once its port-forward
# is up (INT to the process group, as Ctrl-C does) and says how it ended.
import os
import signal
import subprocess
import sys
import time

fake, sig, cmd = sys.argv[1], signal.Signals["SIG" + sys.argv[2]], sys.argv[3:]
pid_file = os.path.join(fake, "port-forward.pid")
with open(os.path.join(fake, "run.txt"), "w") as log:
    # A shell running check.sh in the background (`&`) ignores SIGINT, and an
    # ignored signal is inherited, so give the script Ctrl-C's default back.
    bundle = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                              preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
for _ in range(100):
    if os.path.exists(pid_file) and os.path.getsize(pid_file):
        break
    time.sleep(0.1)
try:
    if sig == signal.SIGINT:
        os.killpg(bundle.pid, sig)
    else:
        bundle.send_signal(sig)
except ProcessLookupError:
    pass
code = bundle.wait()
print(f"killed by {sig.name}" if code == -sig else f"exited {code}")
PY
rm -f "$fake/healthy"
for sig in TERM INT; do
  how=$("$python" "$fake/kill.py" "$fake" "$sig" "${support_bundle[@]}") || true
  [ "$how" = "killed by SIG$sig" ] || { cat "$fake/run.txt" >&2; kill_port_forward; fail "support-bundle.sh ${how:-failed} on SIG$sig, not killed by it"; }
  port_forward_stopped "killed with SIG$sig"
done
rm -rf "$fake"
echo "ok   stopped"

echo "== rendered invariants"
# No manifest may carry an unexpanded template or an empty image.
if grep -nE '<no value>|image:( *| *"")$' "$out"/*.yaml; then
  fail "a rendered manifest has an unset value"
fi
# Inside the repository, the Python services also default their behaviour
# settings as docker-compose.distributed.yml does.
compose=()
if [ -f "$repo/docker-compose.distributed.yml" ]; then
  compose=(--compose "$repo/docker-compose.distributed.yml")
fi
"$python" "$chart/hack/rendered_checks.py" "$out" ${compose[@]+"${compose[@]}"}
# ... and they notice pods that read AGENTCC_WEBHOOK_SECRET from
# secrets.existingSecret while the chart's Secret holds the one given inline.
mkdir -p "$out/broken"
"$python" - "$out/all-components.yaml" >"$out/broken/all-components.yaml" <<'EOF'
import sys

import yaml


def point(node):
    if isinstance(node, dict):
        ref = node.get("valueFrom", {}).get("secretKeyRef")
        if node.get("name") == "AGENTCC_WEBHOOK_SECRET" and ref:
            ref["name"] = "futureagi-app"
        for value in node.values():
            point(value)
    elif isinstance(node, list):
        for value in node:
            point(value)


docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]
point(docs)
yaml.safe_dump_all(docs, sys.stdout)
EOF
if "$python" "$chart/hack/rendered_checks.py" "$out/broken" >"$out/broken.txt" 2>&1; then
  fail "rendered_checks.py passes pods that read the webhook secret from the wrong Secret"
fi
grep -qF "no Secret holds AGENTCC_WEBHOOK_SECRET ('futureagi-app'" "$out/broken.txt" || {
  cat "$out/broken.txt" >&2
  fail "rendered_checks.py does not name the missing webhook secret"
}
rm -rf "$out/broken" "$out/broken.txt"
echo "ok   a webhook secret no Secret holds is caught"
# ... and a bootstrap job Argo CD would run by its Helm hooks alone: in
# PreSync, before the bundled datastores it waits for exist.
mkdir -p "$out/broken"
"$python" - "$out/bundled.yaml" >"$out/broken/bundled.yaml" <<'EOF'
import sys

import yaml

docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]
for doc in docs:
    annotations = doc["metadata"].get("annotations") or {}
    for key in [k for k in annotations if k.startswith("argocd.argoproj.io/")]:
        del annotations[key]
yaml.safe_dump_all(docs, sys.stdout)
EOF
if "$python" "$chart/hack/rendered_checks.py" "$out/broken" >"$out/broken.txt" 2>&1; then
  fail "rendered_checks.py passes a bootstrap job Argo CD runs before the bundled datastores"
fi
grep -qF "Argo CD runs it in PreSync wave 0, not after ConfigMap futureagi-clickhouse (Sync wave 0)" "$out/broken.txt" || {
  cat "$out/broken.txt" >&2
  fail "rendered_checks.py does not name the datastores the bootstrap job runs before"
}
rm -rf "$out/broken" "$out/broken.txt"
echo "ok   a bootstrap job Argo CD runs before the bundled datastores is caught"

echo "== values, schema and README"
"$python" "$chart/hack/values_docs.py" --check

echo "== the pre-commit formatter leaves the templates and generated files alone"
# scripts/lint-staged-root-format.mjs runs Prettier on staged YAML, JSON and
# Markdown: it cannot parse Go templates, and it would reformat what
# values_docs.py writes, which the check above compares byte for byte.
if [ -f "$repo/scripts/lint-staged-root-format.mjs" ]; then
  for path in "deploy/helm/*/templates/" deploy/helm/futureagi/values.schema.json deploy/helm/futureagi/README.md; do
    grep -qxF -- "$path" "$repo/.prettierignore" 2>/dev/null || fail ".prettierignore does not list $path"
  done
  echo "ok   ignored"
else
  echo "skip (not in the repository)"
fi

echo "== ClickHouse config files match the Standalone install"
if [ -d "$repo/deploy/standalone/clickhouse" ]; then
  diff -u "$repo/deploy/standalone/clickhouse/config.d/zz-small-host.xml" "$chart/files/clickhouse/config.d/zz-small-host.xml"
  diff -u "$repo/deploy/standalone/clickhouse/users.d/zz-small-host.xml" "$chart/files/clickhouse/users.d/zz-small-host.xml"
  diff -u "$repo/futureagi/.ci/clickhouse-storage-policy.xml" "$chart/files/clickhouse/config.d/storage-policy.xml"
  diff -u "$repo/deploy/clickhouse/config.d/zz-access-control.xml" "$chart/files/clickhouse/config.d/zz-access-control.xml"
  echo "ok   identical"
else
  echo "skip (not in the repository)"
fi

echo "== the UI's security headers match the frontend image's"
if [ -f "$repo/frontend/security-headers.conf" ]; then
  diff -u "$repo/frontend/security-headers.conf" "$chart/files/frontend/security-headers.conf"
  echo "ok   identical"
else
  echo "skip (not in the repository)"
fi

echo "all checks passed (manifests in $out)"
