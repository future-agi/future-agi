<div align="center">

<a href="https://futureagi.com?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=logo">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/logo-dark.svg">
    <img alt="Future AGI" src=".github/assets/logo-light.svg" width="300">
  </picture>
</a>

# The infrastructure for self-improving AI agents

Future AGI turns an agent's traces, evaluations and simulations into improvements to the agent, and is open source and self-hostable.

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-4b5563?style=flat-square" alt="Apache 2.0 license"></a>
  <a href="https://github.com/future-agi/future-agi/releases/latest"><img src="https://img.shields.io/github/v/release/future-agi/future-agi?style=flat-square&label=release&color=4b5563" alt="Latest release"></a>
  <a href="https://hub.docker.com/r/futureagi/standalone"><img src="https://img.shields.io/docker/pulls/futureagi/standalone?style=flat-square&logo=docker&logoColor=white&label=docker%20pulls&color=4b5563" alt="Docker pulls"></a>
  <a href="https://pypi.org/project/fi-instrumentation-otel/"><img src="https://img.shields.io/pypi/dm/fi-instrumentation-otel?style=flat-square&logo=python&logoColor=white&label=pypi&color=4b5563" alt="fi-instrumentation-otel downloads on PyPI"></a>
  <a href="https://www.npmjs.com/package/@traceai/fi-core"><img src="https://img.shields.io/npm/dm/@traceai/fi-core?style=flat-square&logo=npm&logoColor=white&label=npm&color=4b5563" alt="@traceai/fi-core downloads on npm"></a>
  <br>
  <a href="https://discord.com/invite/cBnWkd7T9v"><img src="https://img.shields.io/badge/discord-join-5865F2?style=flat-square&logo=discord&logoColor=white" alt="Chat on Discord"></a>
  <a href="https://x.com/FutureAGI_"><img src="https://img.shields.io/badge/follow-%40FutureAGI__-000000?style=flat-square&logo=x&logoColor=white" alt="Follow on X"></a>
  <a href="https://www.linkedin.com/company/futureagi/"><img src="https://img.shields.io/badge/follow-LinkedIn-0a66c2?style=flat-square&logo=linkedin&logoColor=white" alt="Follow on LinkedIn"></a>
  <a href="https://github.com/future-agi/future-agi/pulse"><img src="https://img.shields.io/github/commit-activity/m/future-agi/future-agi?style=flat-square&label=commits&color=4b5563" alt="Commits last month"></a>
  <a href="https://github.com/future-agi/future-agi/issues?q=is%3Aissue+is%3Aclosed"><img src="https://img.shields.io/github/issues-search/future-agi/future-agi?query=is%3Aissue%20is%3Aclosed&style=flat-square&label=issues%20closed&color=4b5563" alt="Issues closed"></a>
</p>

<p>
  <a href="https://app.futureagi.com/auth/jwt/register?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=header_cta_cloud"><b>Start on Cloud (free)</b></a> ·
  <a href="#-quickstart"><b>Self-host</b></a> ·
  <a href="https://docs.futureagi.com?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=header_docs"><b>Docs</b></a> ·
  <a href="https://discord.com/invite/cBnWkd7T9v"><b>Discord</b></a>
</p>

<p>
  <b>SDKs:</b>
  <a href="https://github.com/future-agi/traceAI#python">Python</a> ·
  <a href="https://github.com/future-agi/traceAI#typescript--javascript">TypeScript</a> ·
  <a href="https://github.com/future-agi/traceAI#java">Java</a> ·
  <a href="https://github.com/future-agi/traceAI#go">Go</a> ·
  <a href="https://github.com/future-agi/traceAI#c">C#</a> ·
  <a href="https://github.com/future-agi/futureagi-sdk">Platform SDK</a> ·
  <a href="https://github.com/future-agi/agent-command-center-sdk">Gateway SDK</a>
</p>

<p>
  <sub>
    <b>English</b> ·
    <a href="docs/readme/README.zh-CN.md">简体中文</a> ·
    <a href="docs/readme/README.ja.md">日本語</a> ·
    <a href="docs/readme/README.ko.md">한국어</a> ·
    <a href="docs/readme/README.es.md">Español</a> ·
    <a href="docs/readme/README.pt-BR.md">Português</a> ·
    <a href="docs/readme/README.fr.md">Français</a> ·
    <a href="docs/readme/README.de.md">Deutsch</a>
  </sub>
</p>

<a href="https://www.youtube.com/watch?v=6keOTAOUUWI"><img alt="Watch the Future AGI demo on YouTube" src="frontend/public/assets/readme/demo-6keOTAOUUWI-v4.png" width="100%"></a>

</div>

## How it works

A better model helps every agent. But a model alone doesn't know which of last week's answers were wrong, can't test a fix before your users see it, and can't tell whether the fix broke something else. Future AGI does that work for you, in a loop around your agent.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/readme/system-dark.png">
  <img alt="The self-improving loop around your agent, from v1 to v2. Real users and production traffic feed Trace, which records every real run step by step. Evaluate scores each run with the reason it passed or failed. Simulate replays the failures with simulated users in a test world. Improve: Epoch tries fixes as full runs and keeps the winner; a fix that breaks a passing case is rejected and a fix that did not help is dropped. The winning fix goes to Ship and protect, where you approve the change and the gateway guards it in production. The next round starts on new runs." src=".github/assets/readme/system-light.png" width="100%">
</picture>

1. **[Trace](#trace-and-monitor)** every run of your agent, step by step.<br><sub>Tracing · Sessions and users · Live evals · Instant eval · Dashboards · Alerts · Error Feed · Insights</sub>
2. **[Evaluate](#evaluate-and-label)** each run and see why it passed or failed.<br><sub>Agent, LLM and code evals · Jev · Composite evals · Datasets · Experiments · Annotations · Evals in CI</sub>
3. **[Simulate](#simulate-and-test)** realistic users against your agent in a test world built around it.<br><sub>Environments · Scenarios and personas · Text and voice · Scenarios from real traffic · Debug failures</sub>
4. **[Improve](#improve)** the agent: find a change that fixes the failures and prove it before it ships.<br><sub>Epoch · Prompt optimization</sub>
5. **[Protect](#gateway-and-guardrails)** live traffic with a gateway and guardrails. New runs are traced, and the loop starts again.<br><sub>One API for every model · Routing and fallbacks · Guardrails · Caching · Keys and budgets · Logs and analytics · Shadow experiments · MCP and A2A</sub>

Around the loop, **[Build](#build)** gives you Prompts, Agent Playground, Knowledge bases, Falcon AI, an MCP server and team workspaces. Start with any one part. They all work on the same traces, datasets and evals, so you can add the next one when you need it.

<table>
<tr>
<td width="33%" valign="top">

### All-in-one

No more stitching Langfuse + Braintrust + Helicone + Guardrails AI + a custom simulator. One platform covers the lifecycle: **simulate → evaluate → protect → monitor → optimize**, with data flowing back as a loop.

</td>
<td width="33%" valign="top">

### Open & self-hostable

Apache 2.0 core. Every evaluator, every prompt, every trace is inspectable — **no black-box scoring**. Self-host for data sovereignty or use our managed Cloud. Drop in your own stack at any layer via OTel / OpenAI-compatible HTTP.

</td>
<td width="33%" valign="top">

### Built for production

Go-based gateway, with its measured handler benchmarks and the command that reproduces them in [its README](./agentcc-gateway/README.md#-benchmarks). OpenTelemetry-native traces. 50+ framework instrumentors.

</td>
</tr>
</table>

---

<!-- Kept so links to the old heading (#-quickstart-60-seconds) still land here. -->

<a id="-quickstart-60-seconds"></a>

<a id="get-started"></a>

## Get started

**1. Get your keys.** [Create a free Cloud account](https://app.futureagi.com/auth/jwt/register?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=quickstart_cloud), or run it on your machine with Docker (Compose v2.24+, 2 vCPUs and 4 GB for Docker):

```bash
git clone https://github.com/future-agi/future-agi.git
cd future-agi
./bin/install          # Windows (PowerShell): .\bin\install.ps1
```

The installer writes this install's secrets to `.env`, pulls the images (about 800 MB) and waits until everything is up; the first boot takes a few minutes. Then open <http://localhost:3000> and create your account.

In either case, open **Keys** in the sidebar, select **Add API Key**, and copy the API key and secret key before you close the dialog.

**2. Sign in and copy your keys**

Open <http://localhost:3000>, create your account (or sign in with the one the
installer made), then copy the API key and secret key from **Keys** in the
sidebar.

> **Self-hosted tracing:** Set `FI_BASE_URL` to this install's API address and `FI_TRACES_URL` to its trace collector before or together with `FI_API_KEY` and `FI_SECRET_KEY`.
>
> Give both addresses without a path, for example `http://localhost:8000` and `http://localhost:4318` on the Compose host. Otherwise, trace content and both keys go to Future AGI cloud.
>
> fi-instrumentation-otel 1.5.0 and later and @traceai/fi-core 1.4.0 and later send spans to `FI_TRACES_URL` and API calls, such as evals, to `FI_BASE_URL`. Omega and earlier traceAI versions read only `FI_BASE_URL`, so for them set `FI_BASE_URL` to the collector.
>
> By default, Compose publishes ports 8000 and 4318 only on loopback; containers and remote clients need addresses they can reach.

**3. Send your first trace**

```bash
pip install -U "fi-instrumentation-otel>=1.5.0" traceai-openai openai
export FI_API_KEY="<your API key>" FI_SECRET_KEY="<your secret key>" FI_PROJECT_NAME="my-agent"
export OPENAI_API_KEY="<your OpenAI key>"
# Self-hosted only: point the SDK at your install's API and trace collector
export FI_BASE_URL="http://localhost:8000" FI_TRACES_URL="http://localhost:4318"
```

Self-hosted, the SDK snippets in the app show your install's exact `FI_BASE_URL` and `FI_TRACES_URL`; use those if the installer moved a port or you set public URLs.

**3. Run your app with auto-tracing.** Your code needs no tracing imports. Start it through `fi-instrument`, and the libraries it uses are traced when their traceAI package is installed:

```python
# app.py: plain OpenAI code, nothing added
from openai import OpenAI

tracer_provider = register(project_name="my-first-project", project_type=ProjectType.OBSERVE)
with tracer_provider.get_tracer("quickstart").start_as_current_span("hello-future-agi") as span:
    span.set_attribute("input.value", "Hello, Future AGI")
tracer_provider.force_flush()
```

Open **Tracing** in the sidebar: `my-first-project` holds your first span.
`http://localhost:4318` is this install's trace collector; it listens on this
machine only.

|                  | **Standalone** (default)                | **Distributed** (at scale)                                                         |
| ---------------- | --------------------------------------- | ---------------------------------------------------------------------------------- |
| Install          | `./bin/install`                         | `./bin/install --distributed`                                                      |
| Runs             | one app container, Postgres, ClickHouse | one container per service, PeerDB, Kafka                                           |
| Docker resources | 2 vCPUs, 4 GB                           | 4+ vCPUs, 12–16 GB                                                                 |
| Kubernetes       |                                         | [Helm chart](deploy/helm/futureagi): about 4 CPUs and 8 GiB free for an evaluation |

Choose before you add data: there is no supported way to move a Standalone
install's data to Distributed or Helm later
([Switching](INSTALLATION.md#switching-between-standalone-and-distributed)).

- **Configure:** every variable in `.env` is described in
  [the configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference). Nothing is required for a
  local install; add LLM provider keys, a public URL or email when you need them.
- **Manage:** if enrolled in automatic updates, complete the
  [safe handoff to manual operations](deploy/update/README.md#safe-handoff-to-manual-operations)
  before stopping or uninstalling. Removing containers during backup or recovery
  destroys identities the updater needs, even when volumes are kept. Use the
  [enrolled Docker context for diagnostics](deploy/update/README.md#status-on-the-host-and-in-the-app)
  and for subsequent manual commands. Otherwise, or after that handoff: `docker compose logs -f app` (Distributed:
  `backend`); stop with `docker compose down` or `./bin/uninstall` (both keep your
  data); remove everything, data included, with `./bin/uninstall --purge`.
- **Upgrade:** use the [manual upgrade path](INSTALLATION.md#upgrading) for
  `:latest` or pinned versions; rerunning the installer preserves pins. Supported
  base Standalone installs can instead [opt in once to automatic updates](INSTALLATION.md#automatic-updates-opt-in).
  Automatic apply requires published, signed proof for the exact transition;
  leave the enrolled checkout unchanged (see the [operator guide](deploy/update/README.md#automatic-updates-standalone)).
- **Develop:** on a branch other than `main`, add `--from-source` to build the
  images from your checkout; `./bin/dev` runs it with hot reload
  ([Local development](https://docs.futureagi.com/docs/self-hosting/development)).
- **More:** the [self-hosting guide](https://docs.futureagi.com/docs/self-hosting),
  [INSTALLATION.md](INSTALLATION.md) (every option and troubleshooting) and
  [deploy/README.md](deploy/README.md) (production).

### Instrument your first agent

Swap the hand-made span for an instrumentor to trace a real app, here OpenAI
(`pip install traceai-openai`). Against your own install, keep the `FI_*`
variables from step 3 set.

<table width="100%">
<tr>
<td width="50%">

**Python**

```python
from fi_instrumentation import register
from traceai_openai import OpenAIInstrumentor

register(project_name="my-agent")
OpenAIInstrumentor().instrument()

# Your existing OpenAI code is now traced.
response = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": query}],
)
print(response.choices[0].message.content)
```

</td>
<td width="50%">

**TypeScript**

```typescript
import { register } from "@traceai/fi-core";
import { OpenAIInstrumentation } from "@traceai/openai";

register({ projectName: "my-agent" });
new OpenAIInstrumentation().instrument();

// Your existing OpenAI code is now traced.
const response = await openai.chat.completions.create({
  model: "gpt-4o",
  messages: [{ role: "user", content: query }],
});
```

Open **Tracing** in the sidebar and select `my-agent` to see the call with its input, output, tokens and timing. Next: [score it with an eval](https://docs.futureagi.com/docs/evaluation?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=quickstart_next) or [build a test environment](https://docs.futureagi.com/docs/environments?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=quickstart_next) for your agent.

<sub> [Full docs →](https://docs.futureagi.com?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=architecture) · [Cookbooks →](https://docs.futureagi.com/docs/cookbook?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=architecture) · [API reference →](https://docs.futureagi.com/docs/api?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=architecture)</sub>

```python
import fi_instrumentation

fi_instrumentation.init(project_name="my-agent")
# ...your app code; installed traceAI integrations are traced from here
```

Six pillars. Each one replaces a tool you probably have.

<table>
<tr>
<td width="33%" valign="top">

### 🧪 Simulate

Thousands of multi-turn conversations against realistic personas, adversarial inputs, and edge cases. Text **and voice** (LiveKit, VAPI, Retell, Pipecat).

<sub>[Docs →](https://docs.futureagi.com/docs/simulation?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=feature_simulation)</sub>

</td>
<td width="33%" valign="top">

### 📊 Evaluate

50+ metrics under one `evaluate()` call: groundedness, hallucination, tool-use correctness, PII, tone, custom rubrics. **LLM-as-judge + heuristic + ML.**

<sub>[Docs →](https://docs.futureagi.com/docs/evaluation?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=feature_evaluation)</sub>

</td>
<td width="33%" valign="top">

### 🛡️ Protect

18 built-in scanners (PII, jailbreak, injection, …) + 15 vendor adapters (Lakera, Presidio, Llama Guard, …). Inline in gateway or standalone SDK.

<sub>[Docs →](https://docs.futureagi.com/docs/protect?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=feature_protect)</sub>

</td>
</tr>
<tr>
<td width="33%" valign="top">

### 👁️ Monitor

OpenTelemetry-native tracing across 50+ frameworks (LangChain, LlamaIndex, CrewAI, DSPy…). Span graphs, latency, token cost, live dashboards. Zero-config.

<sub>[Docs →](https://docs.futureagi.com/docs/observe?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=feature_observe)</sub>

</td>
<td width="33%" valign="top">

### 🎛️ Agent Command Center

OpenAI-compatible gateway. 100+ providers, 15 routing strategies, semantic caching, virtual keys, MCP, A2A.

<sub>[Docs →](https://docs.futureagi.com/docs/command-center?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=feature_command_center) · [Benchmarks →](./agentcc-gateway/README.md#-benchmarks)</sub>

</td>
<td width="33%" valign="top">

### 🔁 Optimize

Six prompt-optimization algorithms (GEPA, PromptWizard, ProTeGi, Bayesian, Meta-Prompt, Random). Production traces feed back as training data.

<sub>[Docs →](https://docs.futureagi.com/docs/optimization?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=feature_optimization)</sub>

</td>
</tr>
</table>

---

## Deployment options

<!--
  [MARKETING] deploy-buttons.png  (optional — can stay as inline shields)
  What:    A horizontal row of one-click-deploy badges: Docker · Render ·
           Railway · Fly · AWS Marketplace (coming soon).
  Size:    1400 × 120, PNG — OR keep as inline <a><img></a> badges below.
-->
<!--
<p align="center">
  <a href="https://render.com/deploy"><img src="https://img.shields.io/badge/deploy%20on-Render-46E3B7?style=for-the-badge&logo=render&logoColor=white" alt="Deploy on Render"></a>
  <a href="https://fly.io/docs/launch/"><img src="https://img.shields.io/badge/deploy%20on-Fly-7A3CEF?style=for-the-badge&logo=flydotio&logoColor=white" alt="Deploy on Fly"></a>
  <a href="#-quickstart"><img src="https://img.shields.io/badge/docker%20compose-up%20-d-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="Docker Compose"></a>
</p>
-->

| Target                      | Status | Notes                                                                                                                                                                                                                                                                                                                   |
| --------------------------- | :----: | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Docker Compose: Standalone  |   ✅   | `./bin/install`: one app container next to Postgres and ClickHouse, for a laptop or a single VM                                                                                                                                                                                                                         |
| Docker Compose: Distributed |   ✅   | `./bin/install --distributed`: one container per service, for scale on one host                                                                                                                                                                                                                                         |
| Production Compose overlay  |   ✅   | `./deploy/setup.sh` on the Distributed setup: `--skip-up` writes `deploy/.env.production` (generating only the secrets you do not supply; you give every image version), then, once the databases are initialized, `--confirm-initialized` pulls the images and starts the stack ([deploy/README.md](deploy/README.md)) |
| Kubernetes / Helm           |   ✅   | Distributed on Kubernetes: `helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version X.Y.Z`, one signed chart for the open-source and Enterprise editions ([chart README](deploy/helm/futureagi/README.md))                                                                                           |
| AWS / GCP / Azure           |   ✅   | Docker Compose on a VM, or the Helm chart on a Kubernetes 1.27+ cluster                                                                                                                                                                                                                                                 |
| AWS Marketplace             |   ⏳   | Coming soon                                                                                                                                                                                                                                                                                                             |
| Air-gapped / on-prem        |   ✅   | Mirror the images, set `FUTURE_AGI_TELEMETRY_DISABLED=true` and block outbound traffic ([Telemetry](#telemetry)); on Helm, set `global.airgap=true` and mirror the images the release lists ([chart README](deploy/helm/futureagi/README.md#enterprise)); [contact sales](mailto:sales@futureagi.com) for support       |

Every image, tag and size: [Container images](https://docs.futureagi.com/docs/self-hosting/images). Every setting:
[Configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference).

---

## Architecture

Every arrow is an open, documented interface: **OpenTelemetry OTLP** for traces, **OpenAI-compatible HTTP** for the gateway, **Postgres / ClickHouse SQL** for storage. Drop in your own stack at any layer.

<!--
  [MARKETING] architecture.svg  (already exists — leave as-is unless re-designing)
  What:    4-band system diagram: client layer → edge (traceAI + gateway)
           → platform (simulate · eval · monitor · optimize) → data layer.
  Size:    ~1400w, vector SVG (existing file 1200×760 in dark palette).
-->
<!-- <picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/architecture.svg">
  <img alt="Future AGI architecture — client SDKs → traceAI + Agent Command Center → Django platform → PostgreSQL, ClickHouse, Redis, Temporal" src=".github/assets/architecture.svg" width="100%">
</picture> -->

**Runtime:** Python 3.11+ (Django 5.1 + Channels) · Go 1.25+ (gateway), 1.24+ (trace collector) · React 18 + Vite · Node 22.18+.
**Data:** PostgreSQL (metadata) · ClickHouse (spans + time-series) · Redis (state, live updates) · Temporal (jobs).

<details><summary>Component breakdown (per-package)</summary>

| Layer    | Component                                                              | Code                                                          |
| -------- | ---------------------------------------------------------------------- | ------------------------------------------------------------- |
| Edge     | **traceAI** — OpenTelemetry instrumentation                            | [`future-agi/traceAI`](https://github.com/future-agi/traceAI) |
| Edge     | **Agent Command Center** — OpenAI-compatible proxy                     | [`agentcc-gateway/`](./agentcc-gateway)                       |
| Platform | **tracer** — trace APIs, span graph                                    | [`futureagi/tracer/`](./futureagi/tracer)                     |
| Platform | **agentic_eval** — 50+ metrics, LLM-as-judge                           | [`futureagi/agentic_eval/`](./futureagi/agentic_eval)         |
| Platform | **simulate** — persona-driven scenario generation                      | [`futureagi/simulate/`](./futureagi/simulate)                 |
| Platform | **model_hub** — LLM routing, embeddings, datasets                      | [`futureagi/model_hub/`](./futureagi/model_hub)               |
| Platform | **accounts · usage · integrations** — auth, orgs, metering, connectors | [`futureagi/accounts/`](./futureagi/accounts)                 |
| Data     | **PostgreSQL** · **ClickHouse** · **Redis** · **Temporal**             | —                                                             |

</details>

<details>
<summary><b>TypeScript</b></summary>

## SDKs & integrations

With Node.js 22.23.4 or later, save as `trace.mts` and run `node trace.mts`:

```typescript
import OpenAI from "openai";
import { register, ProjectType } from "@traceai/fi-core";
import { OpenAIInstrumentation } from "@traceai/openai";

| Repo                                                                       | Install                                                           | Languages                                               | Purpose                                                                          |
| -------------------------------------------------------------------------- | ----------------------------------------------------------------- | ------------------------------------------------------- | -------------------------------------------------------------------------------- |
| [**traceAI**](https://github.com/future-agi/traceAI)                       | `pip install fi-instrumentation-otel`<br>`npm i @traceai/fi-core` | Python · TS · Java · C#                                 | **Zero-config OTel tracing** for 50+ AI frameworks                               |
| [**agent-learning-kit**](https://github.com/future-agi/agent-learning-kit) | `pip install agent-learning-kit`                                  | Python · TS                                             | **Local-first testing, simulation, red teaming, and optimization** for AI agents |
| [**futureagi**](https://github.com/future-agi/futureagi-sdk)               | `pip install futureagi`                                           | Python                                                  | Platform SDK — datasets, prompts, KB, experiments                                |
| [**agentcc**](https://github.com/future-agi/agent-command-center-sdk)      | `pip install agentcc`<br>`npm i @agentcc/client`                  | Python · TS (+ LangChain · LlamaIndex · React · Vercel) | Gateway client SDKs                                                              |

**Choose before you add data:** there is no supported way to move a Standalone install's data to Distributed or Helm later ([Switching](INSTALLATION.md#switching-between-standalone-and-distributed)). If an install is enrolled in automatic updates, complete the [safe handoff to manual operations](deploy/update/README.md#safe-handoff-to-manual-operations) before you stop or uninstall it.

<!--
  [MARKETING] integrations-grid.png
  What:    5×4 logo grid, grayscale. Rows roughly: LLM providers,
           frameworks, voice platforms, vector DBs, tools.
           Contents (keep grayscale — colored logos look like an ad):
             LLM:       OpenAI · Anthropic · Google · AWS Bedrock · Azure
             Framework: LangChain · LlamaIndex · CrewAI · AutoGen · DSPy
             Voice:     LiveKit · VAPI · Retell · Pipecat · Deepgram
             Vector:    Pinecone · Qdrant · Weaviate · Chroma · Milvus
             Tools:     OpenTelemetry · Vercel · MCP · A2A · HuggingFace
  Size:    1600 × 800, PNG — OR keep the current 6-row markdown table
           below as fallback.
-->
<!--
<div align="center">
  <img alt="Future AGI integrations — 100+ LLM providers, 50+ frameworks, every major vector DB and voice platform" src=".github/assets/integrations-grid.png" width="100%">
</div>
-->

|                          |                                                                                                                                                                                                                                                        |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **LLM providers (100+)** | OpenAI · Anthropic · Google Gemini · Vertex AI · AWS Bedrock · Azure OpenAI · Mistral · Groq · Cohere · Together · Perplexity · OpenRouter · Fireworks · xAI · Replicate · HuggingFace · + self-hosted **Ollama · vLLM · LM Studio · TGI · Llamafile** |
| **Agent frameworks**     | LangChain · LangGraph · LlamaIndex · CrewAI · AutoGen · Phidata · PydanticAI · Claude SDK · LiteLLM · Haystack · DSPy · Instructor · Smol-agents                                                                                                       |
| **Voice platforms**      | VAPI · Retell · LiveKit · Pipecat                                                                                                                                                                                                                      |
| **Vector DBs**           | Pinecone · Weaviate · Chroma · Milvus · Qdrant · pgvector                                                                                                                                                                                              |
| **Tools & infra**        | Vercel AI SDK · n8n · MongoDB · MCP · A2A · Guardrails AI · Langfuse · HuggingFace Smol-agents                                                                                                                                                         |

<a id="open-source-and-your-data"></a>

## Open source and your data

## How Future AGI compares

<a id="telemetry"></a>

### Telemetry

Self-hosted installs send deployment telemetry, **on by default**: one registration that includes the **email addresses and email domains of the install's owner, admin and staff accounts**, then usage counts on a schedule. **No traces, prompts, completions, datasets or API keys, ever.** To opt out, install with `./bin/install --no-telemetry` or set `FUTURE_AGI_TELEMETRY_DISABLED=true` in `.env` (`config.telemetry=false` on Helm). An opted-out install still sends one registration without email addresses; block `api.futureagi.com` to send nothing. [Telemetry and outbound connections](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry) lists the exact payloads and every outbound connection.

## Support

Finding an answer:

- The [documentation](https://docs.futureagi.com?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=support_docs) covers every feature, with guides and cookbooks. Suggest edits to the docs on GitHub.
- The [FAQ](https://docs.futureagi.com/docs/faq?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=support_faq) answers the most common questions.
- The [MCP server](https://docs.futureagi.com/docs/falcon-ai/guides/use-the-mcp-server?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=support_mcp) lets your editor or coding agent look things up in your workspace.

Support channels:

## Roadmap

[**Vote on the public roadmap →**](https://futureagi.com/roadmap?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=footer_roadmap) · [**GitHub Discussions**](https://github.com/orgs/future-agi/discussions/categories/roadmap) · [**Releases**](https://github.com/future-agi/future-agi/releases) · [**Changelog**](https://docs.futureagi.com/docs/release-notes?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=footer_roadmap)

Contributions are welcome:

- [x] Prompt optimization engine
- [x] Taxonomy-based Feed Clustering
- [x] Agent Runs in Dataset Experiments
- [x] Simulate from Production Calls
- [x] LiveKit Configuration via UI
- [x] System Metric Filtering for Voice
- [x] Agent Playground
- [x] Dashboards
- [x] Access platform via MCP
- [x] Annotation Queues
- [x] Command Center
- [x] Open source Future AGI stack
- [x] Eval Explanation Output Size Control

## Star history

- [ ] Agent Changelog & Diff View
- [ ] Smart Queue Assignment
- [ ] Essential Node Library for Agent Builder
- [ ] Full Execution Tracing for Agents
- [ ] Multi-modal Support for Agents

</td>
<td>

- [ ] Agent Changelog & Diff View
- [ ] Smart Queue Assignment

</td>
<td>

- [ ] Import agents to Agent Playground
- [ ] Simulating CUA agents
- [ ] Simulating Coding agents
- [ ] Scheduled Simulations

</td>
</tr>
</table>

---

## 🤝 Contributing

We love contributions — bug fixes, new evaluators, framework integrations, docs, examples, anything.

1.  [Browse `good first issue`](https://github.com/future-agi/future-agi/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
2.  Read the [Contributing Guide](CONTRIBUTING.md)
3.  Say hi on [Discord](https://discord.com/invite/cBnWkd7T9v) or [Discussions](https://github.com/orgs/future-agi/discussions)
4.  Sign the CLA on your first PR (automatic bot)

<!--
  [MARKETING] contributors-wall.png  — SKIP UNTIL 50+ CONTRIBUTORS.
  Stub is intentionally left out. Revisit once contrib count justifies
  an avatar wall (contrib.rocks auto-generates when enabled).
-->

---

## 🌍 Community & support

|                                                                                                                              |                                                                                         |
| ---------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| 💬 [**Discord**](https://discord.com/invite/cBnWkd7T9v)                                                                      | Real-time help from the team and community                                              |
| 🗨️ [**GitHub Discussions**](https://github.com/orgs/future-agi/discussions)                                                  | Ideas, questions, roadmap input                                                         |
| 🐦 [**Twitter / X**](https://x.com/FutureAGI_)                                                                               | Release announcements                                                                   |
| 📝 [**Blog**](https://futureagi.com/blog?utm_source=github&utm_medium=readme&utm_campaign=oss_repo&utm_content=blog_section) | Engineering & research posts                                                            |
| 📺 [**YouTube**](https://www.youtube.com/@Future_AGI)                                                                        | Walkthroughs & demos                                                                    |
| 📊 [**Status**](https://status.futureagi.com)                                                                                | Cloud uptime + incident history                                                         |
| 📧 **support@futureagi.com**                                                                                                 | Cloud account / billing                                                                 |
| 🔐 **security@futureagi.com**                                                                                                | Private vulnerability disclosure (24h ack on weekdays — see [SECURITY.md](SECURITY.md)) |

---

## Telemetry

Self-hosted Future AGI sends deployment telemetry, **on by default**, so we can count installs and size release testing. When the first owner/admin account exists, it sends one registration with the install's **instance id, version and deployment type** (`schema_version`, `instance_id`, `version`, `deployment_type`, `timestamp` and `telemetry_disabled: false`), then usage counts on a schedule and content-free journey events. The registration carries **no email addresses** unless you set `FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true` (Helm: `config.telemetryShareAdminEmails=true`), which adds the email addresses and email domains of the install's owner, admin and staff/superuser accounts. With telemetry on and email sharing off, an install that registered with them re-registers once without them. **No trace data, no prompts, no completions, no datasets, no API keys**, ever.

To opt out, install with `./bin/install --no-telemetry`, or set `FUTURE_AGI_TELEMETRY_DISABLED=true` in `.env` (`deploy/.env.production` for the production overlay, `config.telemetry=false` for Helm) and run `docker compose up -d`. Opting out sends nothing to Future AGI through deployment telemetry: no registration, heartbeats or journey events, even from a previously registered instance. Helm `global.airgap=true` also disables deployment telemetry. Everything else that could leave your install (HubSpot, Slack, Mixpanel, PostHog, reCAPTCHA, Sentry, Mailgun) is **off until you set its key**.

License activation and enterprise heartbeat/check-in are separate from deployment telemetry and run only when `EE_LICENSE_KEY` is set to a non-whitespace value. Without a key, Falcon, Turing and Protect requests that use Future AGI's managed AI fail locally with `NO_ENTERPRISE_LICENSE`, and nothing is sent to the license service or managed gateway. Activation, check-in and managed AI egress happen only while a license key is configured; key changes take effect after a restart. The stock Docker Compose and Helm installs also set `AGENTCC_INTERNAL_API_KEY` for the bundled AgentCC gateway; other gateway-routed model calls, including ones that name a managed model, then go to that gateway inside your install, not to Future AGI, and succeed or fail according to the providers configured there. Startup license validation is local. This does not disable the deployment telemetry described above.

[Telemetry and outbound connections](https://docs.futureagi.com/docs/self-hosting/configuration/telemetry) has the exact payloads telemetry sends while it is on, every setting, and every outbound connection, with what an install that allows no outbound traffic must also set.

---

## ⭐ Star history

<a href="https://star-history.com/#future-agi/future-agi">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=future-agi/future-agi&type=Date&theme=dark">
    <img alt="Star history of future-agi/future-agi" src="https://api.star-history.com/svg?repos=future-agi/future-agi&type=Date" width="100%">
  </picture>
</a>

<div align="center">

If Future AGI helps your agent get better, a ⭐ helps other developers find it.

</div>
