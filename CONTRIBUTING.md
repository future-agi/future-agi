# Contributing to Future AGI

Thanks for your interest in contributing! This project exists because of people like you.

Future AGI is an open-source AI evaluation and observability platform, and we welcome contributions of all kinds: bug fixes, new evaluators, framework integrations, docs improvements, examples, and issue triage.

**Read [CONTRIBUTION_POLICY.md](CONTRIBUTION_POLICY.md) first.** It is one page: the four rules we hold every outside PR to, what gets a PR closed without full review, and what gets one merged fast. This file is the practical how-to; the policy explains participation and review, and CLA.md governs contribution licenses.

---

## Quick links

- 🐛 [Report a bug](https://github.com/future-agi/future-agi/issues/new?template=bug_report.yml)
- ✨ [Request a feature](https://github.com/future-agi/future-agi/issues/new?template=feature_request.yml)
- 🔖 [Good first issues](https://github.com/future-agi/future-agi/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
- 💬 [Join Discord](https://discord.com/invite/n2tCUKBkAw)
- [Automatic-update developer guide](deploy/update/DEVELOPER_GUIDE.md) — requirements for migrations, configuration, startup, storage and recovery changes

---

## Code of Conduct

This project follows the [Contributor Covenant Code of Conduct](https://www.contributor-covenant.org/version/2/1/code_of_conduct/). By participating, you agree to uphold it. Report unacceptable behavior to **conduct@futureagi.com**.

---

## Contributor License Agreement (CLA)

Before we merge work from outside the Future AGI organization, its authors sign our [Contributor License Agreement](CLA.md) (version 1.0). You sign personally, with one comment from your own GitHub account. Read and save the agreement first. In short:

- **What you grant:** you keep the rights you own. Future AGI may host, sell and re-license your contributions, separately or in hosted services and commercial products, without payment. If it publicly distributes work you submitted to open-source files, it promises to also make the corresponding submitted source available under that original open-source license. Hosted-only use, `ee/` code and later versions can have other terms. [Section 5](CLA.md#5-distribution-hosting-and-re-licensing) has the exact promise.
- **What your signature covers:** only your own rights. You sign once per repository and version. Your signature also covers your other open pull requests in this repository, and what you submit here later until you accept a newer version.
- **Work for an employer, client or other organization:** check [your authority](CLA.md#6-your-representations) before you submit. If an organization owns or claims rights in your work, email legal@futureagi.com privately first and follow [Signing for a company](CLA.md#signing-for-a-company). Never post authorization documents publicly. Check again, and email us, if your employer, client or authority changes.
- **Co-authors, third-party material and AI:** Identify every co-author and other rights holder, the source and license of third-party material, and the AI tools you used and how much. Do this on the pull request, or email legal@futureagi.com if the details are sensitive.
- **Future AGI employees and contractors:** Employment and contractor IP agreements with Future AGI or its Affiliates still control. Signing the CLA does not change them.
- **What is public:** your comment, [signature record](CLA.md#what-is-recorded) and Git history are public and may be copied worldwide. Read the [Privacy Policy](https://futureagi.com/privacy/) before you sign. Email privacy@futureagi.com with concerns, or if you need another route before you post publicly.

When the bot asks you on your open pull request, post this exact line yourself as a new comment, with nothing else in the comment. An automated agent cannot sign for you.

```text
I have read the Future AGI Contributor License Agreement (v1.0) and I hereby sign it.
```

How the check works:

- **Who the bot asks:** the person who opened the pull request and the primary author of each commit. It automatically skips public organization members, repository collaborators with write, maintain or admin access, and bots, both as openers and as commit authors. Pull requests they open may show no `CLA` status. Public membership is optional: a private member with one of those access levels is skipped too. If you are a private member without that access and the bot asks you, email legal@futureagi.com for private help.
- **What the bot does:** it comments with the names it is waiting for and sets a `CLA` status on the latest commit. If you signed before, it may pass without a comment.
- **What a green status means:** the accounts the bot checked have signed. It is not final clearance. Before merging, a maintainer confirms permissions for every author and rights holder on the final change, including co-authors and outside commits in pull requests the bot skips. The bot does not read `Co-authored-by` lines.
- **If a commit is not linked to a GitHub account:** its actual author should add the commit email to their own GitHub account and comment `recheck`, or correct their own commit email and push again. Preserve true authorship: do not put someone else's work under your name. For private help, email legal@futureagi.com.
- **If something goes wrong:** comment `recheck` to run the check again. If the status is an error, do that first, and post the signing line again, as a new comment, only if you are still listed as unsigned. An edited comment, or one that a GitHub App posts in your name, does not count. A `recheck` or a workflow rerun never signs for you.
- **When it starts:** once its workflow is released to `main` and a maintainer has switched it on. Comments posted before then are not recorded, so wait for the bot to ask.

---

## Development setup

**Before you clone or build:** this repository includes directories named `ee/`. Their code is governed by [LICENSE-EE](LICENSE-EE), not the Apache License 2.0. Before you use, copy, modify or distribute it, check that LICENSE-EE or a written Enterprise agreement with Future AGI permits it. If not, email enterprise@futureagi.com for written permission first. The CLA gives you no rights to that code.

### 1. Fork and clone

```bash
gh repo fork future-agi/future-agi --clone
cd future-agi
```

### 2. Start the stack with hot reload

```bash
./bin/dev
```

The first run builds every image from your checkout and installs through
`./bin/install --from-source` (it writes `.env` and asks for your first
account); give Docker 8 GB of memory for that build. After that, the UI is at
<http://localhost:3000> (Vite, hot module replacement) and the API at
<http://localhost:8000>, which restarts when you save a Python file under
`futureagi/`.

Everyday commands: `./bin/dev logs`, `./bin/dev shell`,
`./bin/dev manage migrate`, `./bin/dev rebuild` after a dependency change,
`./bin/dev down`. [Local development](https://docs.futureagi.com/docs/self-hosting/development) covers what
reloads, migrations, tests, when to use `./bin/dev --distributed`, and
troubleshooting.

### 3. Install git hooks

```bash
# From the repository root:
yarn install
```

The root install sets Git’s `core.hooksPath` to `.husky/_`. On a non-merge commit,
Husky runs the [lint-staged tasks](.lintstagedrc.cjs), including staged safety checks.
It does not install or run `futureagi/.pre-commit-config.yaml`.

- **Backend Python:** For staged `futureagi/**/*.py` files outside migrations, the [Python runner](scripts/lint-staged-python.sh) runs `ruff check --fix`, then `ruff format`. Install `uv` or `uvx` to run the CI-pinned Ruff. Offline, the runner can use `ruff` on `PATH` and warns that CI may differ. If no runner is available, the commit stops.
- **Formatting:** Run `yarn --cwd frontend install` before staging files that need ESLint or Prettier. This includes frontend source and files formatted with the frontend copy of Prettier, such as Markdown, the root `package.json`, and GitHub workflow YAML.

On `git push`, Husky checks the destination name of each branch you create or update, even when you push from a detached `HEAD`.

### 4. Run tests

The backend's `xmlsec` package builds against the system libxmlsec1 and needs
`pkg-config` to find it. Install them first: `sudo apt-get install pkg-config
libxml2-dev libxmlsec1-dev` on Debian or Ubuntu, `brew install pkg-config
libxmlsec1` on macOS.

```bash
# Backend: a host virtualenv, with Postgres, Redis, ClickHouse and MinIO in their own test containers
cd futureagi && uv sync --frozen && make test

# Frontend
cd frontend && yarn test
```

Tests never touch the `./bin/dev` stack. Full testing workflow — git hooks, CI pipeline, coverage thresholds, frontend/backend-specific commands — lives in [TESTING.md](TESTING.md). Backend setup: [futureagi/README.md](futureagi/README.md). Frontend conventions and commands: [frontend/README.md](frontend/README.md).

---

## How to contribute

### 🐛 Reporting bugs

Before filing, search [existing issues](https://github.com/future-agi/future-agi/issues) to see if it's already reported. A good bug report includes:

- Future AGI version (self-hosted: `FUTURE_AGI_VERSION` in `.env`, or `git rev-parse HEAD` for a source build; see the settings page in Cloud)
- Setup: Standalone, Distributed or Helm, and whether you use `./bin/dev`
- Environment: OS, Python / Node version, Docker version
- Exact reproduction steps
- Expected vs. actual behavior
- Relevant logs or stack traces

### ✨ Proposing features

For anything larger than a few hours of work, **open an issue first** and wait for a maintainer to label it `accepted` before you write code. PRs for un-accepted work are closed with a pointer back to the issue (see the [policy](CONTRIBUTION_POLICY.md)). This saves everyone time, yours most of all.

Good feature requests:

- Describe the problem you're trying to solve
- Show (don't tell) — a mockup, a code snippet of the desired API
- List alternatives you considered
- Call out anything you're unsure about

### Which issues are open for pickup

An issue is open for you to pick up when it is labelled `good first issue` or `accepted` **and** it has no assignee, no `in-flight` label and no linked open PR. This search lists exactly those:

[`is:issue is:open label:accepted no:assignee -label:in-flight -linked:pr`](https://github.com/future-agi/future-agi/issues?q=is%3Aissue+is%3Aopen+label%3Aaccepted+no%3Aassignee+-label%3Ain-flight+-linked%3Apr)

- `in-flight` marks an issue a maintainer or internal automation is already working on. It is not open for pickup, even when it is also labelled `accepted`.
- Maintainers' draft PRs link their issue (in the PR's **Development** sidebar, or with `Closes #N` in a PR into the default branch), so the issue drops out of the search above. A draft that cannot link its issue puts `in-flight` on it instead.
- Maintainers close draft PRs that have had no activity for 30 days, and take `in-flight` off their issues, so the work opens up again.

If you are unsure whether something is taken, ask on the issue before you start.

### 🔧 Your first PR

1. Pick an [unclaimed `good first issue`](https://github.com/future-agi/future-agi/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22+no%3Aassignee+-label%3Ain-flight+-linked%3Apr) or an [unclaimed `accepted` issue](https://github.com/future-agi/future-agi/issues?q=is%3Aissue+is%3Aopen+label%3Aaccepted+no%3Aassignee+-label%3Ain-flight+-linked%3Apr) (or open one and wait for the label). See [Which issues are open for pickup](#which-issues-are-open-for-pickup)
2. Comment that you're working on it so we don't double-up
3. Branch from `dev`: `git checkout -b fix/short-description`
4. Make your change — keep the diff small and focused
5. Add tests (every bug fix needs a regression test that fails without the fix)
6. Run it for real: `make check-all`, and the affected app's tests via `bin/test app <name>`
7. Push and open a PR using the template. Paste the actual test output; fill the `E2E:` and `AI use:` lines
8. Sign the [CLA](#contributor-license-agreement-cla) yourself, with a comment, when you are asked to

Write and post your own pull request and replies. Disclose AI assistance and sign personally. See rule 3 of the [policy](CONTRIBUTION_POLICY.md).

Outside contributors can have **three PRs open at a time**. After two merges you're added to the bypass list and the limit no longer applies.

### Cloud worker preflight

Before the first push and after each repair, run the mechanical checks on an authorized, isolated cloud worker. Use a clean, committed candidate checkout with full history, Bash, Python 3.11 and an approved package source. The worker needs no queue credentials.

The controller supplies `BASE_OID`, the immutable tip of the intended upstream base, and runs the following from the candidate's root **as controller-owned commands**, not by extracting commands from this document. Load the [preflight script](.github/merge-queue/cloud-preflight.sh), both gates, the Ruff settings and the Ruff version from that same protected commit. If the base lacks the preflight, hold the candidate; never fall back to its copy.

```bash
set -euo pipefail
export BASE_OID="${BASE_OID:?need the upstream base commit}"
[[ "$BASE_OID" =~ ^[0-9a-f]{40}$ ]]
preflight="$(mktemp)"
trap 'rm -f -- "$preflight"' EXIT
git show "${BASE_OID}:.github/merge-queue/cloud-preflight.sh" > "$preflight"
[[ -s "$preflight" ]]
bash "$preflight"
```

Run the affected tests with their normal CI prerequisites as well; a clean preflight is not a required-check verdict. If the base, diff or affected scope is uncertain, resolve it or run the full relevant suites. Never treat missing evidence as a pass.

### Factory retries and queue admission

- **One active revision per ticket.** Keep the failing SHA, job, logs and artifacts. Fix a code or assertion failure once, then stop and return the second real failure for diagnosis, whether it occurred in preflight or CI. Do not rerun an assertion or open a replacement PR to reset the limit. At most one failed-job retry per still-current SHA is allowed for an identified transient infrastructure failure; record its cause and retain both attempts.
- **Admission is outside CI.** The trusted controller throttles both launches and queue entries to available, authorized capacity. It reads the [factory policy](.github/merge-queue/admission-policy.json) from the protected base, never the PR. Neither this file, a green preflight, nor the `admitted` label from `admission.yml` grants permission to spend, merge or waive a check. Public workflows do not receive a controller write token.
- **Enqueue once.** Serialize by repository and PR, and deduplicate by PR and head OID. Re-read the live PR before enqueue: it must be open, non-draft, target `dev`, and still have the explicitly authorized head, required approvals and successful required checks. Hold on any missing or stale signal. If already queued for that head, do nothing; otherwise use `enqueuePullRequest` with `expectedHeadOid` set to that exact OID and `jump: false`. Reconcile an uncertain API result with the live queue before resubmitting. A removed entry needs a new decision, not an automatic re-enqueue. The merge group still needs its own required checks.
- **Keep failures visible.** Quarantine only specific test IDs under the existing [backend](futureagi/.test_quarantine.json) and [E2E](e2e/.quarantine.json) policies, with an owner, issue, reason and expiry. Independent full controls must execute those IDs and report their outcomes. Track first-attempt green rate, actual runner time spent before cancellation, remaining time avoided against comparable completed runs, and off-Actions preflight cost separately.

### Landing on `dev`: the merge queue

`dev` uses a GitHub merge queue (ruleset `dev-merge-queue`, merge method `MERGE`, grouping strategy `HEADGREEN`). A pull request lands only after `Backend Tests Pass`, `E2E Tests Pass`, `Python Lint Pass` and `Python Types Pass` are green on the queue's merge group, which is the exact tree that will land. There is no bypass.

- **Enqueue:** `gh pr merge <number> --merge --auto --match-head-commit <sha>`. With `--auto`, the PR joins the queue once its own checks are green and it is approved.
- **Approval:** each new head needs one approval. Automated approvals come from the devflow approver GitHub App. In every `APPROVAL_MODE`, the App approves eligible PRs when both the author and the person pushing are repository admins. In `admin` (the default), that is the only automatic approval. In `observe`, the workflow also reports what devflow would decide. In `devflow`, the App can also approve based on the assigned reviewer’s verdict and tier. See [the approval workflow](.github/workflows/admin-pr-approval.yml).
- **Settings and rollback:** see [.github/merge-queue/README.md](.github/merge-queue/README.md).
- **Backend suite on pull requests:** a pull request into `dev` that changes only `frontend/**`, `docs/**`, `e2e/**` or root `*.md` files skips the backend shards, unless it changes a file the backend tests read (`BACKEND_READS` in `.github/scripts/ci_scope.py`). `Backend Tests Pass` still reports, and the merge group runs the full suite. To run the full suite on the pull request, add the `ci:full` label: `backend-ci-full-label.yml` then re-runs Backend CI once its current run ends (on a fork pull request, re-run all jobs by hand). The repository variable `BACKEND_FULL_ON_PULL_REQUESTS=on` turns the skip off for every pull request.

### 🧪 Adding a new evaluator

Most evaluators live under `futureagi/agentic_eval/core_evals/fi_evals/`. Each evaluator needs:

1. A Python class extending `BaseEvaluator` or `LLMEvaluator`
2. A rubric prompt (if LLM-as-judge) — in the evaluator's own `prompt.py`
3. A registration entry in `eval_type.py`
4. Tests in the nearest `tests/` directory
5. Docs in `docs/evaluators/` _(separate docs repo)_

See [adding an evaluator](https://docs.futureagi.com/docs/evaluation/features/custom) for the full walkthrough.

### 🧩 Adding a framework integration

Framework integrations live in the `traceAI` SDK (separate repo). For Python: [github.com/future-agi/traceAI](https://github.com/future-agi/traceAI). Add an instrumentor subclassing `BaseInstrumentor` in `traceloop-sdk/` — see the LangChain and LlamaIndex instrumentors for the pattern.

---

## Code style

We follow:

- **Python:** PEP 8 via Ruff: `ruff check` and `ruff format` (line length 88)
- **Imports:** sorted by Ruff's isort rules (`I`)
- **Types:** new code must pass `mypy` (we use a baseline for existing code)
- **JS / TS:** ESLint (Airbnb) + Prettier
- **Commits:** [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `chore:`, `docs:`, `refactor:`, `test:`, `perf:`)
- **Branch names:** `type/short-description` (e.g. `fix/session-list-pagination`)

Run `make format` to auto-fix most issues.

---

## Pull-request checklist

Before requesting review:

- [ ] PR description explains **what** and **why** (not just **how** — the diff shows that)
- [ ] Tests added or updated
- [ ] If changing migrations, configuration, startup or persistent storage, follow the [automatic-update developer checklist](deploy/update/DEVELOPER_GUIDE.md)
- [ ] `make check-all` (backend) or `yarn check-all` (frontend) passes
- [ ] Docstrings on new public APIs
- [ ] [CHANGELOG](https://futureagi.com/changelog) updated if user-facing
- [ ] User docs changed in [future-agi/docs](https://github.com/future-agi/docs) (docs.futureagi.com), not under `docs/`. A new environment variable is a row in `deploy/env-reference.toml`, which the [configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference) is generated from; telemetry fields and image facts likewise live in `wire_reference.toml` and `deploy/images.toml` ([TESTING.md](TESTING.md#images-docs-and-the-helm-chart))
- [ ] No hardcoded secrets, URLs, or PII
- [ ] `AI use:` line filled in (tool and extent, or `none`)
- [ ] Linked issue is labelled `accepted` (or the change is a small fix)
- [ ] All authors and rights holders identified, third-party and AI material disclosed, and your authority to submit checked (raise any change or doubt privately at legal@futureagi.com)
- [ ] [CLA](CLA.md) signed personally, if you are [asked to sign](#contributor-license-agreement-cla)

Your PR will be reviewed by a maintainer within **3 business days**. If it's been longer, feel free to `@mention` one of us.

---

## Project layout

```
future-agi/
├── futureagi/        # Django backend (Python)
│   ├── tracer/       # OpenTelemetry ingest + trace APIs
│   ├── agentic_eval/ # Evaluation framework
│   ├── simulate/     # Agent simulation
│   ├── accounts/     # Auth, orgs, workspaces
│   ├── model_hub/    # LLM / embedding hub
│   ├── tfc/          # Django project settings + routing
│   └── ...
├── frontend/         # React + Vite (JavaScript)
├── fi-collector/     # OTLP trace collector (Go)
├── agentcc-gateway/  # LLM gateway (Go)
├── deploy/           # Standalone app image (standalone/), production overlay, Helm chart (helm/futureagi/)
├── bin/              # install, uninstall, dev, e2e
├── docs/             # maintainer notes; user docs live in future-agi/docs
└── e2e/              # Playwright end-to-end flows
```

---

## Releases

We release a new version of the Docker images roughly every two weeks, and SDK minor versions as features land. We follow [SemVer](https://semver.org/).

Release notes live at [futureagi.com/changelog](https://futureagi.com/changelog).

Each release tag also publishes a package report for the images it builds in this repository; see [Release image reports](SECURITY.md#release-image-reports) for the exact list of scanned images, the report, the statements lock file and the patching targets.

---

## Thanks

We read every issue and PR. If we don't respond within a few days, it's not intentional — please ping us. We're a small team trying to build something great with you.

Star the repo ⭐, join Discord 💬, and ship something you're proud of. ❤️
