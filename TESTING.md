# Testing

Future AGI's testing pipeline runs in three layers, each catching a different class of problem before the next:

```
Developer machine     →     Git hooks     →     GitHub Actions
─────────────────           ─────────────       ───────────────
Run what you changed        Fast feedback       Full test suite
(yarn / make / bin/test)    (lint-staged)       (per-branch workflows)
```

Frontend, backend, and the Go collector have independent test runners. Run the suites affected by your change.

- Frontend-specific conventions: [`frontend/TESTING.md`](frontend/TESTING.md)
- Backend runner internals: `futureagi/bin/test --help`
- Branch naming (enforced on push): [`BRANCH_NAMING_CONVENTION.md`](BRANCH_NAMING_CONVENTION.md)

---

## Running tests locally

### Frontend (React + Vite, Vitest + React Testing Library)

```bash
cd frontend

yarn test                # Interactive watch mode
yarn test:run            # One-shot run
yarn test:changed        # Only tests related to changed files
yarn test:coverage       # Full run with coverage report
yarn test:unit           # Unit tests only
yarn test:integration    # Integration tests only
yarn test:api-journeys   # Browserless API journeys against a running backend
```

Coverage thresholds (global): **70%** for branches, functions, lines, and statements.

API journeys require `API_BASE` plus either `FUTURE_AGI_ACCESS_TOKEN` or
`FUTURE_AGI_EMAIL`/`FUTURE_AGI_PASSWORD`. Mutating annotation coverage is opt-in
with `API_JOURNEY_MUTATIONS=1`.

### Backend (Django + pytest, Compose dependencies)

```bash
cd futureagi

uv sync --frozen         # once, and after dependency changes (CI adds --all-extras)
make test                # All tests
make test-unit           # Unit tests
make test-integration    # Integration tests
make test-watch          # Watch mode
make test-shell          # Interactive test shell
```

Under the hood, `make test` delegates to `bin/test`, which runs pytest with the local Python environment and starts dependencies in `docker-compose.test.yml` (Postgres, Redis, ClickHouse, and MinIO). See `bin/test --help` for lower-level options. The project name is fixed to `futureagi-test`; coordinate ownership before using it alongside another checkout.

### Evaluator library (standalone pytest root)

The backend shards exclude `agentic_eval`, which has its own settings bootstrap
and pytest configuration. Run it from the **backend** working directory so that
existing fixtures resolve their relative paths correctly:

```bash
cd futureagi
uv sync --frozen --extra dev
docker compose -f docker-compose.test.yml -p futureagi-test up -d --wait
uv run --no-sync python -m pytest \
  -c agentic_eval/pytest.ini --confcutdir=agentic_eval agentic_eval -q -ra
```

The default selection excludes `live_llm`, `live_image`, `external`, and `network`
tests; no provider credentials are needed. To inspect discovery without running
tests, append `--collect-only`. Database cases use the test Postgres dependency,
not a running application database. The `agentic-eval` job in `backend-ci.yml`
runs this command with frozen dependencies, uploads its JUnit report, and feeds
the required **Backend Tests Pass** gate. A collection error fails that job.

### Extended overlay CI calibration

The internal Extended overlay job is separate from the required **Backend
Tests Pass** check. Its report uses local receipts and publishes only aggregate
counts and, where applicable, salted hashes. Do not copy raw overlay results,
node IDs, or module paths into a public change or workflow log.

For the one-time hosted bootstrap, the report step explicitly sets
`OVERLAY_BOOTSTRAP=1`. Use the hosted dev-overlay report to commit the sorted
failure hashes to `.github/ee-overlay-known-failures.txt`, the collected count
as a positive integer to `.github/ee-overlay-collected-floor.txt`, and the
sorted module hashes to `.github/ee-overlay-expected-modules.txt`. Commit all
three together and remove the bootstrap flag in the same change. None of the
files may be missing in enforcement mode; an empty failure list is valid only
when no tests fail. Main pushes test a different overlay revision and publish
counts in the step summary without applying the dev baseline.

When an overlay test fails unexpectedly, the EE lane owns the fix or a reviewed
addition to the failure list. When a known failure stops failing, remove its
hash in the same change. Review disappearing module hashes even if the overall
count is stable. To raise the collected floor, verify the larger collection in
a complete hosted dev-overlay run, then commit the new minimum and include any
new eligible module hashes in the reviewed module inventory.

### Collector and deployment contracts

Do **not** run the full collector suite on a shared host: it includes fixed-port
listeners and environment-gated integration writers. Run the Go test command
below only in a fresh, disposable **network-none network namespace** with its
own loopback, no host networking or published ports, and an explicit environment
allowlist excluding ambient `OBS_TEST_*` and `CH_TEST_*` variables. Do not enable
the `integration` build tag in this unit lane. Prepare dependencies separately;
do not give test execution external network access.

```bash
# Full suite: inside the isolated namespace described above, never on the host.
(cd fi-collector && go test -race -count=1 ./...)
(cd fi-collector && go build ./cmd/fi-collector ./cmd/fi-property-catalog-consumer ./cmd/fi-observed-catalog-backfill)
python3 -m unittest discover -s deploy/tests -p 'test_observed_catalog_*.py' -v
python3 -m unittest discover -s deploy/tests -p 'test_image_size_budget.py' -v
```

Report environment-gated integration skips separately from executed unit tests;
they do not qualify real ClickHouse/Kafka/PostgreSQL behavior. A non-race binary
run is not race qualification. Targeted in-memory/transport-only tests may run
directly under deny-all networking. Tests using `miniredis` or `httptest` need
only their own loopback listeners, never borrowed host services.

The deployment suite renders the Standalone, Distributed, development, E2E and production Compose files, checks the startup dependency graph and mutation guards, and exercises index bootstrap with a fake ClickHouse client. It does not start containers or create databases. Passing configuration tests is not a fresh/retained startup proof. Runtime observation validation uses the existing E2E harness; see [`fi-collector/PROPERTY_CATALOG_OSS.md`](fi-collector/PROPERTY_CATALOG_OSS.md) for source-built images and the bounded backfill command.

The installer suite, `futureagi/tests/test_oss_install_hardening.py` and `futureagi/tests/test_oss_install_env.py`, runs `bin/install` and `bin/uninstall` against stub `docker`, `curl` and `date` commands, so it needs no Docker daemon. It covers setup selection (Standalone, Distributed, an older Distributed install), the refusals that keep an install on its setup, fresh-install secrets, the preflight checks, the readiness loop and `--purge` scoping. It does not prove that either setup boots; `./bin/install --from-source` on a branch does.

The installers' bring-up block is also executed on its own, against a Compose double, in `deploy/tests/test_observed_catalog_startup.py` (bash, and PowerShell when `pwsh` is installed): each setup makes exactly one `compose up` call (Distributed a bounded `up --build --wait`, Standalone a plain `up -d`), never retries or cleans up, and an upgraded Distributed install names its retired RabbitMQ container without removing it.

### Image sizes

Every image has a compressed-size budget in [`scripts/image_size_budget.json`](scripts/image_size_budget.json), per architecture, and so does what a fresh Standalone install downloads (the app image plus Postgres and ClickHouse, each layer counted once). Per-image budgets and measured sizes are rendered, from this file and [`deploy/images.toml`](deploy/images.toml), in [Images at a glance](https://docs.futureagi.com/docs/self-hosting/images#images-at-a-glance) (`python3 scripts/docs_site.py render images-at-a-glance`). `scripts/image_size_budget.py` reads the sizes from registry manifests, so it needs no Docker daemon:

```bash
# Every image of a release, both architectures:
python3 scripts/image_size_budget.py report --tag v1.42.0
# One image you pushed to a registry (sizes are compressed layers, which a
# local `docker build` does not have until it is pushed; CI pushes to a
# throwaway localhost:5000 registry):
python3 scripts/image_size_budget.py check --image futureagi/standalone --arch amd64 \
  --ref localhost:5000/futureagi/standalone:ci --baseline futureagi/standalone:latest --standalone-install
```

CI runs `check` on pull requests (`standalone-ci.yml`, for the images it builds) and on every release build before any tag moves (`build-image-multiarch.yml`). It also prints the upgrade delta: the bytes an existing install downloads to move from `:latest` (v1.68) to the new image, which stays small only while the release build cache hits. A change that needs a bigger image raises its budget in the same pull request, with the reason. `deploy/tests/test_image_size_budget.py` tests the script against a fake registry, checks that every image the compose files and `release-images.yml` use has a budget, and that `deploy/images.toml` describes every budget entry and the rendered "Images at a glance" table states each budget.

### Release image scan reports

`scripts/image_scan.py check` scans one per-architecture image with the
scanner image pinned by digest, applies the release statements pinned in
`deploy/release-statements.lock`, and writes `scan.json`, `summary.json` and
`summary.md`. `build-image-multiarch.yml` runs it on every release build before
any tag moves, `base-image-publish.yml` runs it when the release publishes a new
code-executor base tag, and `release-images.yml` collects the legs into one
table with `scripts/image_scan.py summarize`. Every scanned image is in report
mode, so findings never fail a release; the default-off
`release-image-scan-enforce` switch is turned on in a later release, after the
statement baseline is reviewed. The exact list of scanned images (and the
error-feed worker image, which this workflow does not cover), the report, the
lock file and the patching targets are in
[SECURITY.md](SECURITY.md#release-image-reports).

The release workflow only runs on tags, so pull request CI does not run it end
to end. Images CI runs `deploy/tests/test_image_scan.py` on saved scanner and
statement fixtures: per-image counts, statement matching and expiry, report
versus enforce mode, a missing pin, a failed signature check or fetch, and a
scanner timeout (warnings in report mode, a failure in enforce mode).
`deploy/tests/test_image_standards.py` checks that every image job in
`release-images.yml`, the code-executor base included, stays in report mode,
and that every input it passes is declared by the called workflow.

### Image conventions

Every published `futureagi/*` image follows the same conventions, and
`deploy/tests/test_image_standards.py` checks them on every Dockerfile
(`futureagi/Dockerfile.oss`, `deploy/standalone/Dockerfile`,
`frontend/Dockerfile`, `fi-collector/Dockerfile`, `agentcc-gateway/Dockerfile`,
`futureagi/model_serving/Dockerfile.oss`, `futureagi/code-executor/Dockerfile`
and `Dockerfile.base`, `Dockerfile.simulation-runner`). What users see of them
(tags, labels, health checks, users, base images, build arguments, verifying an
image) is on [Container images](https://docs.futureagi.com/docs/self-hosting/images), whose tables are rendered from
`deploy/images.toml`.

- **One tag scheme.** `vX.Y.Z` and `vX.Y` (`-slim` for the backend's slim
  variant, `-gpu` for CUDA serving). A release builds every architecture,
  checks it, and only then points both tags at one multi-architecture
  manifest (`build-image-multiarch.yml`). `latest` stays on v1.68, for the
  Compose files up to that release, which follow it (`move_latest` in
  `release-images.yml`). See [Tags](https://docs.futureagi.com/docs/self-hosting/images#tags).
- **The same OCI labels.** Every image sets the `org.opencontainers.image.*`
  labels that `deploy/images.toml` lists; `documentation` is
  `https://docs.futureagi.com/docs/self-hosting/images`. `version`, `revision` and `created` come from the `VERSION`,
  `REVISION` and `CREATED` build arguments, which the release workflows pass
  and each Dockerfile declares as its last instructions, so a new value changes
  only the image configuration and never invalidates a cached layer. A local
  build without them says `dev` and `unknown`.
- **Digest-pinned bases.** Every base is an `ARG` near the top of its
  Dockerfile, pinned by digest, so a rebuild of the same commit reuses the same
  layers. The deliberate exceptions are explained in each Dockerfile and listed
  as `floating` in the test's `IMAGES` table: `standalone`'s component images
  and the simulation runner's backend default to `:latest`, which is v1.68, so a
  build of this checkout passes them as build arguments (`bin/lib/build-local.sh`
  does for Standalone, and a release passes digests), and `code-executor` pins
  `futureagi/code-executor-base` by an immutable version tag.
- **One Go toolchain.** `fi-collector` and `agentcc-gateway` compile every
  command in one `golang` image, pinned by patch release and digest as
  `GO_IMAGE`; their `Dockerfile.base` files use the same pin, each `go.mod`'s
  `go` line names that release, and `GOTOOLCHAIN=local` keeps it, so a builder
  with an older Go stops instead of compiling. Both runtimes ship that image's
  CA bundle. To move to a new Go patch release, change the pin in all four
  Dockerfiles and the two `go` lines in one pull request; the test checks they
  agree.
- **A `HEALTHCHECK` on the service's real health endpoint**, and a
  `STOPSIGNAL`. `fi-collector` and `agentcc-gateway` have no shell and ship the
  same static probe, whose Go source is in both Dockerfiles.
- **A documented user.** Non-root where the image allows it; each image that
  runs as root says why in its Dockerfile, and [Users](https://docs.futureagi.com/docs/self-hosting/images#users) lists them.

`base-digest-check.yml` runs weekly and fails, listing the new digests, when a
pinned tag has moved (a Debian security update, for example). To pick one up,
replace the digest in every file it lists in one pull request.

**Images built on the default backend.** The Enterprise and cloud backend
images are built outside this repository, `FROM futureagi/future-agi:<version>`
as published, followed by `uv pip install --system -r ee/requirements.txt`
(every dependency group except `dev`). That install needs the default
variant's `uv`, and those images rely at run time on its git, ffmpeg/ffprobe
(minimal build),
NLTK packages and Google API discovery documents. A `-slim` base has none of
them: the install fails with `uv: not found`. The default variant's build
checks all of these (`futureagi/docker/runtime_smoke.py`), the release checks
`uv`, git and the dependency groups again before it moves any tag
(`release-images.yml`), and `scripts/verify-image-contents.sh` checks them on
a published image. An image built `FROM` another keeps the parent's labels
until it sets its own: such an overlay should declare `VERSION`, `REVISION`
and `CREATED` and set every `org.opencontainers.image.*` label, with its own
title and licenses. It also inherits the backend's user (root), `HEALTHCHECK`,
`STOPSIGNAL`, `ENTRYPOINT` (`bash /app/backend/entrypoint.sh`) and
`SERVICE_VERSION` (the release it was built from, which deployment telemetry
reports when `FUTURE_AGI_VERSION` names none).

Lint the Dockerfiles with [hadolint](https://github.com/hadolint/hadolint)
(settings in `.hadolint.yaml`; findings a Dockerfile accepts on purpose are
ignored inline, with the reason) and the workflows with
[actionlint](https://github.com/rhysd/actionlint):

```bash
hadolint futureagi/Dockerfile.oss deploy/standalone/Dockerfile frontend/Dockerfile \
  fi-collector/Dockerfile agentcc-gateway/Dockerfile futureagi/model_serving/Dockerfile.oss \
  futureagi/code-executor/Dockerfile futureagi/code-executor/Dockerfile.base Dockerfile.simulation-runner
actionlint .github/workflows/*.yml
```

### Code-executor base pin

`futureagi/code-executor/Dockerfile` builds `FROM` the
`futureagi/code-executor-base` tag it pins in `ARG CODE_EXECUTOR_BASE`, and
base tags are immutable. When a pull request changes a file of the base's
build recipe (`futureagi/code-executor/Dockerfile.base` or
`futureagi/code-executor/requirements.sandbox.txt`; `RECIPE` in the script,
equal to `PIN_INPUTS` in `.github/scripts/ci_scope.py`, which decides when the
check runs), the
`backend-ci.yml` job `code-executor base pin is new`
(`scripts/code-executor-base-pin-check.py`, tested by
`.github/scripts/test_code_executor_base_pin_check.py` in the Scope policy
fixtures job) passes one of two pins:

- **Unpublished**, pinned without a digest: Docker Hub's tag API and the
  registry both answer 404 for the tag. The next release publishes it from the
  release commit.
- **Published first**, pinned as `vX.Y.Z@sha256:<index digest>`: the pinned
  digest is the multi-arch index the tag resolves to, its linux platforms are
  exactly linux/amd64 and linux/arm64 (an OCI index of OCI image manifests or
  a Docker manifest list of Docker v2 manifests, never mixed), and it is an
  index whose revision label is R: every platform's image carries the same
  `org.opencontainers.image.revision` label, R. R comes from that label
  alone; the check requires it to be a commit of the branch, an ancestor of
  the head, at which the build recipe has the same mode and content as at
  the head and in the merged tree. A published tag pinned without a digest
  fails, and the message names the digest to pin.

**Gate rule:** a publish-first pass is advisory until a maintainer verifies
the `base-image-publish` run that produced the digest (run id, workflow path,
checkout sha == R, output digest == pin). The job prints this as a
`::warning::` annotation on every publish-first pass and appends it to the
job summary.

The test file also refuses, rather than models, what its `Dockerfile.base`
parser cannot read the way BuildKit does: a parser directive other than a
digest-pinned `# syntax=docker/dockerfile:<version>@sha256:<digest>`, a blank
or comment line inside a continued instruction, a character outside
printable ASCII (printable text in a comment line after the first
instruction excepted), a quote or backslash in a `RUN`/`COPY`/`ADD` flag, and
a `--from=` that is not a stage declared earlier with `FROM ... AS <name>`.

### Images, docs and the Helm chart

These suites read files and need no Docker daemon and no services:

```bash
# Every deployment suite: Compose contracts, installer bring-up, production setup,
# image conventions (Image conventions above; deploy/images.toml), Standalone's
# first-run page and boot summary.
python3 -m unittest discover -s deploy/tests -v

# unittest passes over plain test functions without a word. This runs the files that
# hold them, and every other file no workflow names (installer secrets, overlays, chart):
# "self-hosted install tests" in standalone-ci.yml. Needs bash, helm and docker compose.
python3 -m pip install -r deploy/tests/selfhost-requirements.txt
python3 deploy/tests/run_selfhost_tests.py

# Reference data that must match the code, from futureagi/ in its virtualenv (uv sync --frozen):
#   deploy/env-reference.toml has a row for every ${VAR} of the compose files and every
#   .env.example key, and renders as a sound docs page;
#   wire_reference.toml names every field telemetry sends, with valid example payloads;
#   every FUTURE_AGI_TELEMETRY_* setting has a row tagged telemetry;
#   every setup-check link points at a heading of INSTALLATION.md.
cd futureagi && .venv/bin/python -m pytest -q tests/test_env_reference.py \
  tfc/deployment_telemetry/tests/test_wire_reference.py \
  "tfc/tests/test_setup_checks.py::TestCheckInventory"
```

So renaming a heading of `INSTALLATION.md` under **Troubleshooting**, adding
a compose variable without a row in `deploy/env-reference.toml`, or sending a
new telemetry field without describing it in `wire_reference.toml` fails a
test. `python3 scripts/env_reference.py` lists the compose variables
`deploy/env-reference.toml` does not document yet, and `--check` also
validates the data.

The self-hosting pages of docs.futureagi.com live in the
[future-agi/docs](https://github.com/future-agi/docs) repository, not under
`docs/` here. Three parts of them are generated from this repository, so the
tests above keep them true: the [configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference)
from `deploy/env-reference.toml`, the payloads and settings on
[Telemetry](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry) from
`futureagi/tfc/deployment_telemetry/wire_reference.toml` and the rows tagged
`telemetry`, and the image tables on [Container images](https://docs.futureagi.com/docs/self-hosting/images)
from `deploy/images.toml` and `scripts/image_size_budget.json`.
`scripts/docs_site.py` renders them (standard library only):

```bash
python3 scripts/docs_site.py render reference        # or telemetry-registration, images-at-a-glance, ...
python3 scripts/docs_site.py sync ../docs            # write them into a future-agi/docs checkout
python3 scripts/docs_site.py sync ../docs --check    # exit 1 when that checkout is out of date
```

`sync` rewrites the reference page and the blocks between the
`generated:begin`/`generated:end` markers of the other two; `--ref vX.Y.Z` on
a release points the page's repository links at that tag.

`deploy/tests/test_image_standards.py` checks every Dockerfile's conventions
and the release workflows (both backend variants, the size budgets); CI runs it
in `images-ci.yml`, with `test_image_size_budget.py`. Its workflow tests need
PyYAML and are skipped without it. To check a built backend image's contents,
pass the expected build version as the first argument to
`scripts/verify-image-contents.sh`. For digests, local tags, or intentional
build-arg overrides set both `OSS_VARIANT=standard|slim` and
`EXPECTED_FFMPEG_FLAVOR=debian|minimal` from the build inputs. Both variants
default to `minimal`; `debian` applies only to a `--build-arg
FFMPEG_FLAVOR=debian` build. For example, standalone from source uses `slim`
and `minimal`. Only exact release
tags with a recorded build contract can omit both variables. Automatic lookup
prints `MEDIA_ONLY` when the tag resolves to a commit other than checkout HEAD:
it checks the tagged FFmpeg recipe and active tools, not the full image boundary.
A tag at HEAD or explicit build inputs select `FULL`, including runtime version,
optional dependencies and writable directories. For explicit inputs set
`BUILD_SOURCE_REVISION` (`OSS_BUILD_REVISION` is also accepted) to the full build SHA if it differs from checkout HEAD.

The Helm chart has its own checks (they need `helm`, `kubeconform` and Python
with PyYAML; the kind smoke test also needs `kind`, `kubectl` and images built
from this checkout):

```bash
deploy/helm/futureagi/hack/check.sh                  # lint, template, kubeconform, invariants, values docs and schema
TAG=local deploy/helm/futureagi/hack/kind-smoke.sh   # install, check, upgrade and roll back on kind
deploy/helm/futureagi/hack/package.sh --no-digests --destination dist   # build the release package locally
```

`check.sh` renders every value set, `ci/overrides.yaml` included, checks that
inconsistent values (reCAPTCHA without its key) refuse to render, and runs
`hack/rendered_checks.py` over the manifests: no duplicate or forward-referenced
env variables, the public URLs per value set, `$(POD_IP)` in a restricted
`ALLOWED_HOSTS`, worker migration gating, open ports for exposed Services, the
gateway's port, and load balancer health checks (GKE HealthCheckPolicies, ALB
annotations) that probe what the readiness probes probe. It checks that the
install notes and `hack/support-bundle.sh` keep credentials (proxy logins,
passwords in URLs) out, that `hack/support-bundle.sh` stops its port-forward
when it finishes or is killed, and that `.prettierignore` keeps the
pre-commit formatter off the templates and the files `values_docs.py` writes.
`KUBE_VERSIONS` picks the Kubernetes versions kubeconform validates against
(default, and CI: `1.27.0 1.37.0`), while `KUBE_SCHEMAS` and `CRD_SCHEMAS`
override the commit-pinned Kubernetes JSON schema and CRD schema catalog
locations (Gateway API, GKE, External Secrets, Argo CD and Flux kinds) when
CI has no network. `kind-smoke.sh` also checks that the first
admin from `bootstrap.admin.existingSecret` signs in, that a resize of a
bundled datastore's volume is refused and that `helm rollback` restores the
chart's Secret.

The chart is published by `helm-release.yml`, not by hand: at a `vX.Y.Z` tag,
after the images exist, it packages the chart with the images' digests
(`hack/package.sh`), runs `check.sh` on the package with Helm 3 and Helm 4,
installs it on kind with the published images, then pushes it to
`oci://ghcr.io/future-agi/charts/futureagi`, signs it with cosign, attests its
provenance and attaches it to the GitHub Release. If any step fails, the images
stay published and the chart is withheld; re-run the workflow from the tag
(Use workflow from: `vX.Y.Z`, version `vX.Y.Z`) for a transient failure. A
published version is never pushed again.

### Helm GitOps controller acceptance

`helm-ci.yml` has independent direct Helm, Argo CD and Flux kind lanes. The
controller lanes run `deploy/tests/helm_gitops/acceptance.py` against pinned
controller manifests in `pins.json`, not controller doubles. Run them only on
an owned disposable CI/cloud host, with Docker, kind, kubectl, Helm 4, ORAS,
cosign and the four source-built images (backend, frontend, fi-collector and
agentcc-gateway) tagged identically. Never borrow a shared cluster or registry.

```sh
python3 -m pip install -r deploy/tests/helm_gitops/requirements.txt
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.gitops-browsers"
python3 -m playwright install --with-deps chromium
FAGI_GITOPS_DISPOSABLE=1 python3 -m deploy.tests.helm_gitops.acceptance \
  --controller argo --image-tag ci --output /path/to/new/argo-evidence
# Repeat with --controller flux and a different new output directory.
```

Each run owns a fresh kind cluster and loopback-only registry, creates private
kubeconfig/Docker credentials directories and an ephemeral test signing key,
then verifies their cleanup. HTTP registry access and test-key trust exist only
in this fixture; production examples retain TLS and exact publisher identities.
The application and bootstrap receive no Kubernetes API tokens. Flux's reconciler
is checked for denied cluster/RBAC and cross-namespace Secret access.

Cases include immutable digest selection after a tag moves, a missing artifact,
wrong-key refusal (external cosign for Argo; Flux's actual source verifier), a real
bootstrap followed by an injected failure, explicit pause/repair/resume, and a
reviewed return to the earlier chart. Native PostgreSQL, ClickHouse and S3 witnesses,
migration inventory, Secret hashes and PVC UIDs must remain unchanged. Chromium
signs in through the real login form, completes first-login onboarding through the
UI only on initial install, and renders the seeded profile after install, forward
repair and rollback. Later logins must reach the retained profile without repeating
onboarding. Evidence includes bounded status, native witnesses
and screenshots, not auth tokens, private signing keys, kubeconfig or browser HAR.

**Limits:** the synthetic chart versions all use the same current application
source. This is controller/recovery-mechanics acceptance, not qualification of
arbitrary cross-version migrations or data restore. Optional serving/code-executor,
external datastore operators and full trace/evaluation browser flows are outside
this fixture. It does not replace the `e2e/` product-flow suite. The independent
`test_helm_release_preparation.py` uses tool doubles to test verification order and
refusals; real publisher verification is a separate read-only check described in
[the Kubernetes upgrade runbook](deploy/helm/futureagi/UPGRADING.md).

### Observed catalog integration (isolated dependencies)

After confirming ports 18143, 19094, 15543 and 16379 are free and choosing a
unique project name, start the ClickHouse, Kafka, PostgreSQL and Redis fixture
from the repository root. Render the v2 schema so the live proofs
exercise the readiness gate rather than skipping:

```bash
OBS_TEST_PROJECT="observed-catalog-local-$$"
docker compose --env-file /dev/null \
  -f fi-collector/test/observed-catalog/compose.yml \
  -p "$OBS_TEST_PROJECT" up -d --wait --wait-timeout 180

(
  set -e
  cd fi-collector
  OBS_TEST_CH_URL=http://127.0.0.1:18143 \
  OBS_TEST_KAFKA_BROKER=127.0.0.1:19094 \
  OBS_TEST_PG_DSN=postgres://test:test@127.0.0.1:15543/observed_catalog_test \
  OBS_TEST_REPLICA_URLS='' GOMAXPROCS=2 \
  FI_LIVE_STAGE=ci \
  FI_LIVE_CH_URL=http://127.0.0.1:18143 FI_LIVE_REDIS_ADDR=127.0.0.1:16379 \
  go test -race -count=1 -p 1 -timeout 8m -v \
    -run '^(TestClickHouse|TestKafka|TestPostgres|TestBackfillCLIThroughKafkaWithResume|TestObservedCatalogHTTPToLocalStack)' \
    ./cmd/fi-observed-catalog-backfill ./pkg/server
)

# Only when finished with this disposable project you created:
docker compose --env-file /dev/null \
  -f fi-collector/test/observed-catalog/compose.yml \
  -p "$OBS_TEST_PROJECT" down --volumes --remove-orphans --timeout 10
```

For an already-running fixture owned by another task, run only the test subshell
with its confirmed ports; do not start or tear down that project. Override
`OBS_TEST_CH_PORT`, `OBS_TEST_KAFKA_PORT`, `OBS_TEST_PG_PORT`, `OBS_TEST_REDIS_PORT`
and the matching Go endpoints together if the defaults are occupied.

CI uses the same fixture, repeats OSS bootstrap, requires every listed
integration proof to pass (missing/skipped tests fail), captures logs, and always cleans up
its unique run/attempt project. The HTTP test covers parsing, trusted scope,
async source write, spool restart, Kafka and index consumption; its direct-mode
twin (`TestClickHouseDirectObservedCatalogFromOTLPHTTP`, Standalone and Helm)
replays the spool into the index as a restricted writer and compares the rows
with the consumer's. Authentication is a synthetic trusted result, not live
PostgreSQL API-key authentication. The direct-mode test also runs against a
ClickHouse whose administrator is not `test`/`test`: set `OBS_TEST_CH_USERNAME`
and `OBS_TEST_CH_PASSWORD`.
Three-replica qualification remains optional via `replicated.yml` and
`OBS_TEST_REPLICA_URLS`, outside the default CI job.

### End-to-end (browser + Distributed setup, Playwright)

```bash
bin/e2e up      # boot the isolated futureagi-e2e stack (side by side with your dev stack)
bin/e2e test    # run the Playwright suite against it
bin/e2e ui      # Playwright UI mode
bin/e2e down    # stop it (add -v to wipe volumes)
```

End-to-end flows that drive a real browser against the production frontend image and assert both what the user sees **and** the backend state behind it (Postgres, ClickHouse, the CDC mirrors). The stack is the Distributed setup, `docker-compose.distributed.yml`, trimmed and moved onto its own ports (app 3100, API 8100, everything else 2xxxx), with separate default ports from dev and `futureagi-test`. The project name is fixed to `futureagi-e2e`; check ownership and ports before startup. The only mocked component is the LLM provider, behind the real gateway.

A cold first boot takes about 8–9 minutes — most of it the backend's first-run migrations — and warm boots are far quicker. Covered flows are cataloged in `e2e/FLOWS.md`, which `cd e2e && yarn catalog` generates from the specs; it is not committed, and CI renders it into the job summary. The authoring guide, the attach and local-code workflows, and the quarantine rules are in [`e2e/README.md`](e2e/README.md). Two agent skills ship with the repo: `writing-e2e-flows` authors a flow from the feature's ticket and design doc, and `reviewing-prs` reviews a PR against the coding standards with an E2E-coverage gate (`cd e2e && yarn coverage`).

---

## Git hooks

Installed once per clone via `yarn install` at repo root (husky's `prepare` script wires `core.hooksPath=.husky/`).

### `pre-commit` (`.husky/pre-commit`)

Runs `lint-staged` against files currently staged. For frontend paths that means ESLint auto-fix + Prettier; for Python under `futureagi/`, `scripts/lint-staged-python.sh` runs `ruff check --fix` and then `ruff format`.

The hook auto-skips during `git merge` — merge-commit staging includes the entire merge diff, which makes linting every file pointless and slow.

### `pre-push` (`.husky/pre-push`)

Validates the branch name against the convention in `BRANCH_NAMING_CONVENTION.md`. Protected branches (`main`, `master`, `dev`, `develop`) skip validation. Applies to both frontend and backend commits.

### Bypassing hooks

Only in genuine emergencies, and document _why_ in the commit body:

```bash
git commit --no-verify -m "hotfix: critical bug"
git push --no-verify
```

If `--no-verify` becomes habitual, the hook is wrong — open an issue instead.

---

## CI (GitHub Actions)

CI covers frontend, sharded backend pytest, Go collector tests/builds, deployment contracts, and the end-to-end suite. Workflows in [`.github/workflows/`](.github/workflows):

| Workflow                 | Trigger                                                                                                                                                                   | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `frontend-develop.yml`   | Frontend or workflow changes on pushes to `develop`/`dev`; every PR to any branch; `merge_group`, schedule, manual dispatch                                               | Quality checks, the Vitest suite in six file shards (`vitest --shard`; `Vitest shard count` proves each discovered file ran once) and build; Lighthouse on PRs; on pushes, schedule and dispatch the shards also collect coverage. Only a push to `dev` saves the yarn cache. On PRs and `merge_group`, quality/tests and build run only if the diff to the head touches `frontend/**` or the workflow itself: from the PR's merge base with its base branch, or from the landed merge base for a group. `Frontend Develop Pass` always reports. |
| `frontend-main.yml`      | push to `main`                                                                                                                                                            | Full suite with coverage + production build                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `frontend-deploy-*.yaml` | manual or on main                                                                                                                                                         | Environment-specific deploys (EU, GCP, prod, dev CDN)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `admin-pr-approval.yml`  | admin PRs into dev; admin hotfix branches into main                                                                                                                       | Approves with the devflow approver App token (environment `devflow-approver`), never GITHUB_TOKEN                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `backend-ci.yml`         | Backend/deployment PR changes, pushes to `dev`/`main`, merge queue                                                                                                        | Sharded pytest using the standard test dependency stack. A PR into `dev` that changes only `frontend/**`, `docs/**`, `e2e/**` or root `*.md` (outside `BACKEND_READS` in `.github/scripts/ci_scope.py`) skips the shards; `Backend Tests Pass` still reports and the merge queue runs the full suite. The `ci:full` label (`backend-ci-full-label.yml` re-runs) or `BACKEND_FULL_ON_PULL_REQUESTS=on` forces the full suite.                                                                                                                     |
| `fi-collector-ci.yml`    | Collector/deployment PR changes, pushes to `dev`/`main`, merge queue, manual                                                                                              | Go race tests/builds, real observation integration, Compose/bootstrap contracts and installer syntax                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `images-ci.yml`          | PR changes and pushes on `dev`/`main` to Dockerfiles, image scripts, the build and release workflows, `deploy/images.toml` or `scripts/docs_site.py`; merge queue, manual | Image conventions (`test_image_standards.py`) and size budgets (`test_image_size_budget.py`), no image built                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `e2e-ci.yml`             | PRs into and pushes on `dev`/`main`, merge queue                                                                                                                          | Builds the changed images from PR code, boots the `futureagi-e2e` stack, runs the Playwright flows                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `standalone-ci.yml`      | PRs into and pushes on `dev`/`main` that touch the Standalone setup or the backend                                                                                        | Builds the five Standalone images, the backend as its slim variant (amd64; arm64 when dependencies or Dockerfiles change), checks their size budgets, runs `./bin/install` and smoke-tests the Standalone stack. Runs the self-hosted install tests of `deploy/tests` that no other workflow runs                                                                                                                                                                                                                                                |
| `helm-ci.yml`            | PRs into and pushes on `dev`/`main` that touch `deploy/helm/**`, the bootstrap or `create_user` command or the release-please files                                       | `hack/check.sh` (lint, template, kubeconform on Kubernetes 1.27 and 1.37, rendered invariants, values docs and schema) with Helm 3.22 and Helm 4.3, on the chart and on its package (`hack/package.sh`); fails on a subchart or a Bitnami image, and when the chart's `version` or `appVersion` drifts from the release manifest; then installs the chart on kind with bundled datastores and runs `hack/kind-smoke.sh`, including an in-place upgrade and a rollback                                                                            |
| `release-images.yml`     | a `vX.Y.Z` tag, after one `production` review; manual, for single components (image builds: the newest release only)                                                      | Builds every image natively for amd64 and arm64 (the backend in both variants: the default tags and `-slim`), checks each against its size budget, then tags it; publishes the pinned code-executor base when it is new; then calls `helm-release.yml` for the chart                                                                                                                                                                                                                                                                             |
| `helm-release.yml`       | called by `release-images.yml` at a `vX.Y.Z` tag once its images exist; manual retry from the tag                                                                         | Packages the chart with the images' digests, checks the package with Helm 3 and 4, installs it on kind with the published images, pushes it to GHCR (never over a published version), signs it with cosign, attests its provenance, attaches it to the GitHub Release with the images lock, the Hauler manifest and `support-bundle.sh`, and pushes the Artifact Hub metadata                                                                                                                                                                    |
| `base-digest-check.yml`  | weekly, manual                                                                                                                                                            | Fails when a digest-pinned base image (e.g. `python:3.11-slim-bookworm`) has moved, listing the new digest                                                                                                                                                                                                                                                                                                                                                                                                                                       |

A push to a feature branch runs no frontend pipeline of its own: the pull request runs `frontend-develop.yml`.

---

## Test layout

### Frontend

Tests live next to the components they test, or under per-feature `__tests__/` folders:

```
frontend/src/
├── components/Button/
│   ├── Button.jsx
│   └── Button.test.jsx        ← component-local tests
└── __tests__/
    ├── unit/                  ← fast, isolated (ideal for pre-commit)
    ├── integration/           ← component + deps (CI)
    └── e2e/                   ← end-to-end (CI only, not yet running)
```

Custom render helper: `frontend/src/utils/test-utils.jsx` wraps providers (Theme, Settings, Router) — use it instead of `@testing-library/react`'s bare `render()`.

### Backend

Tests live inside each Django app:

```
futureagi/
├── tracer/tests/
├── agentic_eval/tests/
├── simulate/tests/
├── mcp_server/tests/
└── accounts/tests/
```

pytest discovers them automatically. Use `bin/test path/to/tests/test_foo.py::test_bar` when you need granular selection.

---

## Troubleshooting

**Hooks don't fire after cloning.** Run `yarn install` at repo root — husky's `prepare` script sets `core.hooksPath` during install, and it's a no-op until that runs.

**Pre-commit fails on files you didn't touch.** `lint-staged` only runs against _your_ staged files, so this usually means you accidentally staged more than intended. Check `git diff --cached --stat`.

**Tests pass locally but fail in CI.** Run `yarn test:ci` (frontend) or `make test` (backend) — both use the same reporter/environment as CI.

**Backend test dependencies are stuck.** Inspect `bin/test status` and `bin/test logs` first. `bin/test down` removes the `futureagi-test` volumes; use it only for a disposable test stack you own, never to free resources used by another checkout.

**TypeScript errors block a commit.** Frontend doesn't currently ship a `tsconfig.json`, so `yarn type-check` is a no-op. If someone adds TypeScript, that gate starts working automatically.

---

## What we're still missing

- Broader E2E flow coverage — the harness and CI job ship today; `cd e2e && yarn catalog` writes the current list to `e2e/FLOWS.md`
- Visual regression testing (Chromatic or Percy)
- Accessibility testing (axe-core in CI)
- Performance budgets with automated alerts

Contributions welcome — open an issue before starting work on any of these so we can align on scope.
