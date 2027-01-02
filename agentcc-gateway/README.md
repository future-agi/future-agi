<div align="center">

<a href="https://futureagi.com">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://futureagi.com/assets/logo-dark.svg">
    <img alt="Future AGI" src="https://futureagi.com/assets/logo-light.svg" height="64">
  </picture>
</a>

# Agent Command Center

### The OpenAI-compatible gateway for production AI.

**One gateway, every modality.**
Text · chat · embeddings · images · audio (speech + TTS) · [video](#-video-generation) (off by default: 501 until an operator configures a video provider) · OCR · rerank · structured decisions · Assistants + threads · vector stores · batch jobs — all with dedicated routes. (The realtime, search and scheduled-job routes answer 501 on this release.)
Route · cache · govern · guard · observe. Single Go binary. Drop-in OpenAI API.

<p>
  <a href="https://github.com/future-agi/future-agi/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue?style=flat-square" alt="Apache 2.0"></a>
  <a href="./go.mod"><img src="https://img.shields.io/badge/built%20with-Go%201.26.12-00ADD8?style=flat-square&logo=go" alt="Go 1.26.12"></a>
  <a href="./go.mod"><img src="https://img.shields.io/badge/requires-Go%201.26%2B-00ADD8?style=flat-square&logo=go" alt="Go 1.26"></a>
  <a href="https://docs.futureagi.com/docs/prism"><img src="https://img.shields.io/badge/docs-docs.futureagi.com-fafafa?style=flat-square" alt="Docs"></a>
  <a href="https://discord.com/invite/n2tCUKBkAw"><img src="https://img.shields.io/badge/community-Discord-5865F2?style=flat-square" alt="Discord"></a>
</p>

<p>
  <a href="#-quick-start-under-2-minutes"><b>Quick Start</b></a> ·
  <a href="#-benchmarks"><b>Benchmarks</b></a> ·
  <a href="#-features"><b>Features</b></a> ·
  <a href="https://docs.futureagi.com/docs/prism"><b>Docs</b></a>
</p>

</div>

---

## What it does

Agent Command Center sits between your app and LLM providers. Every request flows through it — so every request gets:

- **One OpenAI-compatible API** for every provider you configure. An OpenAI client needs only the gateway's base URL and a gateway key.
- **Routing and resilience** — retries, circuit breakers, provider failover, model fallback, and load balancing by round-robin, weight, latency, cost or adaptive scoring. Traffic mirroring is a self-hosted setting for the operator's own traffic.
- **Cost control** — an exact-match response cache that the gateway's operator turns on, opt-in per organization (a self-hosted gateway can add a semantic tier), budgets, an organization request quota, gateway keys and rate limits.
- **Safety** — built-in checks (PII, prompt injection and jailbreak, secrets, hallucination patterns, content moderation, keyword blocklist, topic, language, system-prompt protection, data leakage, input validation), rules that call your webhook, evaluate an expression, enforce tool permissions or MCP security, or run Future AGI evals, and adapters for 15 third-party guardrail vendors.
- **Observability** — Prometheus + OpenTelemetry, per-request metrics (cost, tokens, cache status, provider).
- **Modern protocols** — MCP, A2A, Assistants + threads, vector stores, batches, files, responses API, and [video generation](#-video-generation) (off by default: 501 until an operator configures a video provider). The realtime WebSocket route answers 501 on this release.

One binary and one config file; a control plane is optional.

### On Future AGI's hosted gateway

The hosted deployment can leave some features switched off even where the code supports them. Check your deployment configuration and `/v1/capabilities` for the active feature set.

Where your gateway offers Future AGI credits (Gateway > Models shows the Future AGI credits card), you can turn credits on there. Connectors work where MCP is enabled for your gateway.

---

## 📈 Benchmarks

The only performance figures measured for this release are Go benchmarks of the gateway's chat-completion handler, run in process. This release publishes no throughput (req/s), no P50/P95/P99 under load, no end-to-end latency, no gateway-overhead figure and no comparison with other gateways, because none of those was measured on it.

### What one benchmark operation is

Each operation sends one `POST /v1/chat/completions` (`{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]}`) straight into the server's HTTP handler: `ServeHTTP` with `httptest.NewRecorder()`, so the client side opens no socket. The benchmark server has request auth on with one key (an internal key; OwnKey uses an org key), the auth plugin as its only pipeline plugin (no cost, logging, rate-limit, cache or guardrail plugin), no routing strategy, and one provider. That provider is a mock OpenAI upstream, an `httptest.NewServer` listening on 127.0.0.1 that answers a canned response at once, so each operation includes one HTTP request and response over loopback TCP from the gateway to it. Source: [`internal/server/benchmark_test.go`](./internal/server/benchmark_test.go) and [`internal/server/own_key_benchmark_test.go`](./internal/server/own_key_benchmark_test.go).

These figures are not the latency a client sees and not the gateway's overhead in a deployment. A real request also crosses the client's network and the provider's network, waits for the provider's answer, and runs whatever plugins, guardrails and routing your config turns on.

### Results

This release's code, measured 2026-10-23 by the release gate on a Google Cloud n2d-standard-8 VM (8 vCPU, AMD EPYC 7B13, linux/amd64) that ran only the gate's benchmark job (the gate's Redis, Postgres, ClickHouse and MinIO test containers were up), go1.26.10 for both commits, `GOMAXPROCS=4`. Each benchmark has 40 samples: 20 rounds of `-count 2`, alternating with the dev commit this release merges (44285494be).

| Benchmark                             | One operation                                                                                                                                              |               Median ns/op | Range ns/op (40 samples) | allocs/op |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------: | -----------------------: | --------: |
| `BenchmarkChatCompletionNonStreaming` | one request at a time, internal key                                                                                                                        | **248 921** (about 249 µs) |        228 828 – 284 328 |       311 |
| `BenchmarkChatCompletionParallel`     | the same request from 4 goroutines at once (`b.RunParallel`); ns/op is the wall time divided by all requests completed, not the time any one request takes |                 **57 468** |          54 731 – 63 537 |       310 |
| `BenchmarkChatCompletionOwnKey`       | NonStreaming with an org key (`byok`) whose org's own `openai` provider serves the `openai/gpt-4o` it asks for                                             | **248 874** (about 249 µs) |        238 455 – 276 124 |       318 |

In the same run, dev 44285494be measured 235 190 ns/op and 304 allocs/op for NonStreaming, and 59 138 ns/op and 303 allocs/op for Parallel. So this release's NonStreaming median is 5.8 % (13 731 ns, about 14 µs) higher than dev's, and it allocates 7 more objects per request: 311 and 310 allocs/op are the ceilings the release's benchmark pin allows ([`release_bench_pin.txt`](./scripts/scenarios/gates/lib/release_bench_pin.txt): dev + 7, both built with the same Go). Dev has no OwnKey benchmark.

Reproduce: `GOMAXPROCS=4 go test ./internal/server -run '^$' -bench '^BenchmarkChatCompletion' -benchmem -count 40` (from `agentcc-gateway/`; see [Reproduce the benchmarks](#-reproduce-the-benchmarks)).

---

## 🚀 Quick start (under 2 minutes)

```bash
# 1. Docker. Pin the release you run: set VERSION to its tag, vX.Y.Z (every
#    published tag: https://hub.docker.com/r/futureagi/agentcc-gateway/tags).
#    The clone checks out the same tag, so the example config is that
#    release's. The image reads its config from /app/config.yaml, so mount
#    one: the example config serves OpenAI with your OPENAI_API_KEY. Callers
#    send the key you give the gateway in AGENTCC_INTERNAL_API_KEY; print one
#    with: openssl rand -hex 32
VERSION=vX.Y.Z
git clone --depth 1 --branch "$VERSION" https://github.com/future-agi/future-agi.git
cd future-agi/agentcc-gateway
docker run -p 8080:8080 \
  -e OPENAI_API_KEY=sk-... \
  -e AGENTCC_INTERNAL_API_KEY=YOUR_GATEWAY_KEY \
  -v "$PWD/config.example.yaml:/app/config.yaml:ro" \
  "futureagi/agentcc-gateway:$VERSION"
# Do not use futureagi/agentcc-gateway:latest for this: it stays on v1.68 and
# does not move to new releases.

# 2. Call any model through the OpenAI-compatible endpoint
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer YOUR_GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4o",
    "messages": [{"role": "user", "content": "Hello"}]
  }'
```

<details><summary><b>Run from source (Go 1.26.12 or newer)</b></summary>

```bash
git clone https://github.com/future-agi/future-agi.git
cd future-agi/agentcc-gateway
cp config.example.yaml config.yaml
# Set OPENAI_API_KEY in your environment, or configure another provider in config.yaml.
# Set AGENTCC_INTERNAL_API_KEY too: the key that callers send, as in the call above.
go run ./cmd/agentcc --config config.yaml
```

`go.mod` needs Go 1.26+ (its `go 1.26.12` line), matching the pinned go1.26.12 toolchain this release is built and tested with. With the default `GOTOOLCHAIN=auto`, an older Go downloads go1.26.12 from the module proxy and builds with it; a newer Go builds with itself.

The `--config` flag explicitly loads the file you just copied. Alternatively,
set `AGENTCC_CONFIG_FILE` to its path. The example binds to `0.0.0.0:8080`
(all network interfaces); for a local-only server, set `server.host` to
`127.0.0.1` in `config.yaml` before starting it. Once it starts, check it with:

```bash
curl --fail http://localhost:8080/healthz
```

This health check does not call a model provider.

</details>

<details><summary><b>Kubernetes / Helm</b></summary>

The Future AGI Helm chart (`deploy/helm/futureagi`) runs the gateway with the rest of the platform (its `agentccGateway` values). You can also run AgentCC Gateway with Docker or as part of the Future AGI Docker Compose stack.

</details>

---

## 🧩 Features

<table>
<tr>
<th width="25%">Core routing</th>
<th width="25%">Resilience</th>
<th width="25%">Caching</th>
<th width="25%">Governance</th>
</tr>
<tr valign="top">
<td>

- OpenAI-compatible REST
- Any OpenAI-compatible provider
- Anthropic-native format
- Google (Gemini / Vertex) format
- Bedrock format
- Model aliases + weights
- Traffic mirroring (self-hosted, operator traffic only)

</td>
<td>

- **Load balancing**: round-robin, weighted, least-latency, cost-optimized, adaptive
- Retries, provider failover, circuit breakers, model fallback chains, complexity tiers, provider lock, access groups
- Cross-provider format translation (OpenAI ↔ Anthropic ↔ Gemini ↔ Bedrock)
- Prompt caching (Anthropic `cache_control`)
- W3C Trace Context propagation
- Multi-replica: RPM and organization TPM counters, budget spend, credits, key revocations and provider key rotations shared through Redis; a config-file key's own TPM counter stays replica-local
- Edge worker script (`edge`, served at `/-/admin/edge/config`)

</td>
<td>

- **6 exact-cache backends**<br>memory · redis · disk · s3 · gcs · azure-blob
- **4 semantic backends** (self-hosted, gateway-wide)<br>memory · pinecone · qdrant · weaviate
- TTL, LRU eviction
- Entries keyed per organization
- Semantic matches need the same words in the same order
- Non-streaming requests the gateway runs as a chat request: streams, embeddings and Responses are never cached ([details](#-response-cache))

</td>
<td>

- Virtual keys per tenant/user
- Budget caps in USD
- Rate limits per key, organization, model and user (RPM and TPM)
- RBAC + team hierarchy (self-hosted config.yaml)
- IP allowlists
- Audit events (JSON lines on stdout)

</td>
</tr>
<tr>
<th>Safety</th>
<th>Modern protocols</th>
<th>Observability</th>
<th>Developer experience</th>
</tr>
<tr valign="top">
<td>

- PII · prompt injection · jailbreak
- Secrets · hallucination patterns
- Content moderation · keyword blocklist · topic · language
- System-prompt protection · data leakage · input validation
- MCP security · tool permissions
- Expression rules
- Webhook + **15 external vendor adapters** (Lakera, Aporia, AWS Bedrock Guardrails, Azure Content Safety, Presidio, Llama Guard, Pangea, Enkrypt, Lasso, HiddenLayer, Gray Swan, DynamoAI, CrowdStrike, IBM, Zscaler)
- Future AGI evals

</td>
<td>

- MCP (tools + resources + prompts)
- A2A (agent-to-agent)
- Batches (`/-/batches`: submitted by the Future AGI app for an organization; the admin token reads, cancels and lists them)
- Files API ([kept over a restart](#state-without-redis) with a state folder or Redis)
- OpenAI Responses API
- [Video generation](#-video-generation) (off by default: 501 until configured)
- Streaming SSE + chunk-level plugins
- Webhooks

</td>
<td>

- Self-hosted Prometheus metrics at `/-/metrics` or `prometheus.path` with a dedicated scrape token or the admin token (requests, cost, tokens, cache, errors)
- OpenTelemetry spans (W3C context propagation up + down)
- Response-header scrubber — strips upstream fingerprints
- Cost from the bundled LiteLLM pricing database
- Per-tenant spend sync
- Response headers: `x-agentcc-provider`, `x-agentcc-cost`, `x-agentcc-cache`, `x-agentcc-latency-ms` ([all headers](#-request-and-response-headers))
- Audit events on stdout (request, budget, guardrail)
- Threshold alerts on requests, errors, tokens, cost and latency, with a severity and a cooldown

</td>
<td>

- Single Go binary
- YAML-first config; `POST /-/reload` reloads routing
- Env-var substitution
- Client SDKs: Python (`agentcc`), TypeScript (`@agentcc/client`)
- Docker + Helm

</td>
</tr>
</table>

---

## 📋 Capabilities in detail

**One gateway, every modality your providers expose.** Text · chat · vision · embeddings · reranking · speech-to-text · text-to-speech (+ streaming) · image generation · [video generation](#-video-generation) (off by default: 501 until an operator sets `video.enabled` and configures a video provider; then organization API keys only) · OCR · structured decisions · tool calling · structured output · Assistants + threads · vector stores · batch jobs — all have dedicated gateway routes. The specific model you reach is whatever the configured upstream provider serves at that endpoint; we pass the full provider-native payload through, except video, which uses the validated contract and support matrix below. The realtime, search and scheduled-job routes (`/v1/realtime`, `/v1/search`, `/v1/scheduled`) exist but are not available on this release: they answer 501 (`/v1/realtime` answers 403 to any key but an internal one before that). No provider adapter that ships with this release serves realtime or search, and the config refuses `routing.scheduled.enabled`.

### 🌈 Modalities

Every modality below has dedicated routes in the gateway. The **specific models** reachable depend on what your configured provider(s) support — we pass through whatever the provider exposes at the endpoint, except video, which is limited to the support matrix below.

| Modality                                     | Gateway endpoints                                                                                                                                                                                 |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Text / chat                                  | `/v1/chat/completions` · `/v1/completions` · `/v1/messages` (Anthropic) · `/v1/responses`                                                                                                         |
| Vision (image → text)                        | `/v1/chat/completions` with image content parts                                                                                                                                                   |
| Image generation                             | `/v1/images/generations`                                                                                                                                                                          |
| Speech-to-text                               | `/v1/audio/transcriptions` · `/v1/audio/translations` · streaming: `/deepgram/v1/listen` · `/cartesia/stt/websocket`                                                                              |
| Text-to-speech (+ streaming)                 | `/v1/audio/speech` · `/v1/audio/speech/stream` · streaming: `/deepgram/v1/speak` · `/cartesia/tts/websocket`                                                                                      |
| [Video generation](#-video-generation)       | `/v1/videos` · `/v1/videos/{id}` · `/v1/videos/{id}/content` · `/v1/videos/{id}/cancel` (off by default: 501 until configured; organization API keys)                                             |
| Embeddings                                   | `/v1/embeddings`                                                                                                                                                                                  |
| Reranking                                    | `/v1/rerank`                                                                                                                                                                                      |
| Structured decisions (your own provider key) | `/v1/systemone` · `/v1/decisions` · `/v1/decisions/models`                                                                                                                                        |
| OCR                                          | `/v1/ocr`                                                                                                                                                                                         |
| Tool calling                                 | on all chat endpoints (provider-native schemas preserved)                                                                                                                                         |
| Structured output                            | `/v1/chat/completions` · `/v1/responses` (JSON schema)                                                                                                                                            |
| Assistants + threads                         | `/v1/assistants` · `/v1/threads` · `/v1/threads/{id}/{messages,runs,runs/{id}/steps}`                                                                                                             |
| Vector stores (RAG)                          | `/v1/vector_stores` · `/v1/vector_stores/{id}/{files,file_batches,search}`                                                                                                                        |
| Batch (async)                                | `/-/batches` (submit: a signed request from the Future AGI app for one organization, each item a chat completion run as that organization; get, cancel and list: that request or the admin token) |

### Streaming speech guardrail contract

Speech routes authenticate server-side SDK clients; browser origins remain refused.
Each session binds the authenticated organization's managed checks and static rules,
then applies the key policy and authorized `X-Guardrail-Policy` override using the
same precedence as chat. Reconnect after a policy change. Configured blocking checks
must be available before the session connects to the vendor. Missing evaluation credentials,
missing/duplicate evaluation IDs and an invalid webhook URL return HTTP 503 with
error type `guardrail_error` and code `guardrail_unavailable` before vendor dial:
these are unavailable supported checkers, not unsupported speech directions.
External-provider adapters are unsupported for blocking speech checks until they
implement the realtime verdict contract.
Malformed or missing expressions and validation patterns that cannot compile are
also unsupported for blocking speech checks: admission returns HTTP 403
`realtime_guardrail_unsupported`, with no vendor dial. Legacy HTTP checker behavior
is unchanged by these realtime readiness checks.

| Protocol                  | Inspectable direction and boundary                                                                                                                                                                                                                                                                                                                              |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Deepgram `/v1/speak`      | Pre-stage: buffer `Speak.text` messages until `Flush`; `Clear`/`Close` discard pending text                                                                                                                                                                                                                                                                     |
| Cartesia `/tts/websocket` | Pre-stage: accumulate `transcript` per `context_id` until `continue` is false (or omitted); checks see `request.model` as `cartesia/<model_id>` for each model the context's requests name (a request without `model_id` uses the last one named on the connection); a `cancel` without `transcript` discards only that context's pending text and is forwarded |
| Deepgram `/v1/listen`     | Post-stage: suppress interim hypotheses; accumulate final alternatives per channel until `speech_final` or canonical `UtteranceEnd.channel`                                                                                                                                                                                                                     |
| Cartesia `/stt/websocket` | Post-stage: suppress interim hypotheses; hold `is_final` transcripts, checking each on arrival and the utterance (their text joined exactly as received) at `flush_done` or `done`, then release them followed by that event; `error` discards the held transcripts and is forwarded                                                                            |

A blocking pre-stage check on transcription cannot inspect the incoming audio. A
blocking post-stage check on synthesis cannot inspect the outgoing audio. These
sessions, and Cartesia `/stt/turns/websocket` with a blocking post-stage check, return
HTTP 403 with code `realtime_guardrail_unsupported` before any vendor connection.
`/v1/realtime` remains unsupported and returns 501 `realtime_not_supported`; use a
documented vendor speech route.

Supported text units are checked synchronously before any held frame is released.
Pre-stage checks see the text as a request message; post-stage checks see it once,
as the response, with the model on the request. Checks that read only request
messages (topic restriction, instruction-override detection, language detection and
system prompt protection) see post-stage text as a request message.
Execution failure is separate from the score: a checker HTTP error, malformed or
missing verdict, incomplete evaluation results or invalid score cannot approve
speech, even with a threshold of 1. A genuine scored decision still follows the
configured threshold. Webhook verdicts require one exact boolean `pass` key and an
optional finite numeric `score` in [0,1]. Duplicate keys, case aliases and oversized
envelopes are unavailable verdicts, not approvals.
A blocking content decision closes with WebSocket 1008 and reason
`realtime_guardrail_blocked`. Checker execution failures (including timeouts, panics,
missing results and unapplied wire rewrites) close with 1008 and reason
`guardrail_unavailable`, never a content-denial classification. An already-upgraded
connection cannot return an HTTP 503; both connections terminate without releasing
unchecked content. Realtime
blocking checks fail closed even when ordinary chat is configured fail-open or the
rule is marked asynchronous. Warning/log decisions do not block approved protocol
units. Audio-only warning/log checks are not evaluated.

Pending text plus frames are limited to 1 MiB and 1024 frames per session across all
contexts. Exceeding either bound, malformed protected content, an unsupported event
shape, or a changing alternative count closes with 1008
`realtime_guardrail_unsupported`. Duplicate JSON keys and case aliases of protected
protocol keys are rejected before checking or forwarding the original bytes.
Deepgram final alternatives are checked both individually and as word-separated
utterances; cross-segment concatenation checks are retained too. A Cartesia
transcription client receives its transcripts when it sends `finalize` or `close`; an
utterance that never gets either stays held and counts towards the bounds above, also
with only warning/log checks. A `flush_done`, `done` or `error` event that carries
transcript text is an unsupported event shape. Incomplete units are discarded on disconnect,
never flushed unchecked. These boundaries add latency: incremental transcripts and
unapproved synthesis text are not streamed through. Checks are per completed unit,
not across separate utterances/contexts, and do not claim to classify raw audio.

### Redis state-store durability

When shared Redis state (`redis.enabled: true`) is enabled, the budget, credit, rate-limit, run-charge, and batch stores (plus video jobs when enabled) share one Redis client. Configure that Redis instance for durable state:

- `maxmemory-policy noeviction`
- `appendonly yes`
- `appendfsync everysec`

For the state that gateways share (`redis.address`), a Redis in cluster mode is not supported. The gateway warns at the start when it finds one.

`redis.pool_size` (`AGENTCC_REDIS_POOL_SIZE`) is the most connections that this client keeps open. Unset, it is 16 for each CPU, and at least 64. Each replica has its own, so keep replicas times this value, plus the connections of a Redis response cache if you use one (its own `pool_size`, 10 if not set), below the connection limit of your Redis. With a higher value, calls of a burst wait less for a free connection.

At startup the gateway probes Redis once via `INFO memory`, `INFO persistence` and `INFO cluster` (falling back from `CONFIG GET` when managed Redis restricts `CONFIG`), logs the classification once naming each dependent store, exports the Prometheus gauge `agentcc_state_store_durable{store,reason}`, and reports the `state_store` object on `GET /-/health`, which needs the admin token and answers on the serving port, also when `admin.listen_addr` is set. Classifications are:

- `durable`: `noeviction` and `aof_enabled=1` (`agentcc_state_store_durable = 1`).
- `snapshot_only`: `noeviction` with RDB snapshots only and AOF off (warns; writes since the last save can be lost on crash or restart).
- `unsafe_eviction`: any evicting `maxmemory-policy` (warns).
- `no_persistence`: `noeviction` with both AOF and RDB persistence off or failing (warns).
- `unknown`: eviction policy or persistence state could not be read (warns).

Startup defaults to warn-only (`redis.require_durable: false`). Set `redis.require_durable: true`, `AGENTCC_REDIS_REQUIRE_DURABLE=true`, or pass `--require-durable-state-store` to fail closed at startup whenever the state store is not classified as `durable`.

Without Redis, the balance of a prepaid key (`key_type: managed` with `credit_balance`) is kept in memory. Each restart sets it to `credit_balance` again: earlier spend and top-ups are forgotten, also with a `state_dir`. The gateway warns at the start when it has such keys. To keep their balances, use a durable Redis.

With Redis, the balance of a prepaid key is kept in Redis. If Redis loses it while the gateway runs, calls on that key get 503 `credit_state_unavailable`, and the gateway logs an error once for the key. A running gateway does not set the balance again, because another gateway may have charged the key since. There are two ways back:

- Restore Redis from a backup. The backup does not have what was spent after it was made. The charges that wait in the memory of the gateways are booked on it.
- Restart one gateway. The key starts at `credit_balance` again. Earlier spend and the charges that wait in the memory of that gateway are then forgotten. Charges that wait in the other gateways are booked.

A running gateway sets a missing balance in one case only: it got no answer from Redis when it started. When Redis answers and has no balance for the key, the gateway sets it to `credit_balance` and logs the key and the amount.

Every start of a gateway sets a missing balance, also after a crash, during a deploy or when you add a gateway. To keep the earlier spend, restore the backup before a gateway starts.

### State without Redis

A gateway without Redis keeps uploaded files, stored responses, batches and the request logs it could not deliver yet in a folder on disk, so that a restart, also after a crash or a kill, does not lose them:

```yaml
state_dir:
  path: /var/lib/agentcc-gateway/state # env: AGENTCC_STATE_DIR
  max_mb: 4096 # env: AGENTCC_STATE_DIR_MAX_MB (default 4096)
```

- The folder must outlive the gateway: on a container, a volume. Without the setting this state is in memory, and the gateway says so at startup. The Standalone install sets it to `/data/gateway`, on its `app-data` volume.
- Files may take half of `max_mb`, and one organization's files a quarter, 50,000 files at most. An upload past that answers `file_storage_full` (413 for the organization, 507 for the gateway or for a full disk) until files are deleted. **Files do not expire here**, as they do in Redis.
- Responses may take a fifth, and one organization's responses a tenth. They expire 24 hours after they were made. A response that does not fit is kept in memory only, and the log says so.
- Every limit counts the space on the disk: a file or a response takes at least 4 KB.
- Two organizations whose files fill their shares leave no room for the files of a third. Raise `max_mb`, or delete files.
- To update the gateway, stop the old one before the new one starts. A new one that runs without the folder does not try again: it uses the folder after its next restart.
- A file that got damaged on the disk answers `file_damaged` (410) to a download, a response `response_damaged`. The log names its record. The next start of the gateway moves such records to `files/unreadable` or `responses/unreadable` and logs one line. From then on they answer 404 and take no part in the limits.
- A damaged response is deleted 24 hours after it was written. A damaged file stays until its owner deletes it or, after the next start, until you delete it from `files/unreadable`.
- A background response that its provider had not finished when the gateway stopped cannot be fetched afterwards. It can still be continued with `previous_response_id`.
- Batches may take a tenth, and those of one organization, or of one key without an organization, half of that. A finished one stays until its `expires_at`, 24 hours by default (`batches.result_retention`), and a retry with its idempotency key still gets it. When the gateway stops, the items that run get `server.shutdown_timeout` to end, and the others are `cancelled`. A batch that lost items to a stop or to a kill is `failed` with the code `owner_lost` afterwards and has the results of the items that had finished. The gateway does not run the others again. An item without a result may have run all the same, and have been charged: submit it again only when that is no problem, under a new idempotency key. A batch that does not fit is kept in memory only, for an hour, and the log says so. The file of a batch that got damaged on the disk is deleted as long after its last write as a finished batch is kept.
- A batch belongs to the key that submitted it. A key in `config.yaml` is known by its value: it keeps its batches when others are added before it, and with another value it no longer finds them.
- Request logs may take a fifth, which all organizations share. The gateway sends them to the control plane every few seconds; until then, and while the control plane does not answer, a copy waits in the folder. When there is no more room, the oldest go. When the disk is full, the logs wait in memory only, and a restart while the control plane takes none forgets their spend. After a restart, the spend of those that went still counts against budgets of the default period (`budgets.default_period`), and not against those of another one. The record of that spend takes room here too, about a hundred bytes for each user and each key that called in the period. With a small `max_mb`, or hundreds of thousands of users in a long outage, it can fill the share: then no more logs wait here, and after a restart the spend of those is missing.
- After a restart, budgets count the recorded spend and that of the waiting logs. While the gateway reads the recorded spend it sends no waiting logs, but for those that the control plane may have already: a gateway was sending them when it was killed, or their send got no answer. They go first. The control plane keeps one log for each request; for an organization whose log storage is off it knows a request again for 24 hours, from its cache. When it does not take them at that moment, also when it refuses them because of a wrong webhook secret, the budgets do not wait: such a log can then count twice. Once the control plane has taken it, the gateway reads the recorded spend again, usually within a minute, and takes from its budgets what counted twice, and nothing else. An organization whose logs are still refused with 400 is corrected later, and the others do not wait for it; while the control plane answers with a server error, all wait. Where the gateway has lost other logs of an organization since its start, nobody can tell what counted twice there: the budgets of that organization stay as they are until the next restart or the end of their period. The gateway's log says each of these. The logs of new calls wait for that read in memory, for a minute at most. When it takes longer and an organization goes on calling, its budgets can be corrected in part at first and the rest by a later read. Until then they are too strict, never too loose.
- With Redis, the waiting logs of all gateways are there, and all of that holds too, but for one thing: a log is copied to Redis only when the control plane did not take it. Those that were not sent yet are in memory, and a killed gateway loses them, usually those of the last seconds. So the logs of new calls wait no longer than those few seconds for the second read. The counters in Redis are shared by all gateways, and none takes anything out of them. A counter of the gateway's default period that is there already gets no log that can be in it already. Into one that is not there yet, and into those of budgets with another period, a gateway that starts puts the waiting logs too, also those that the control plane may have already. What counts twice there stays until the budget's period ends: such a budget is too strict until then. A budget that is set while the gateways run starts there with the recorded spend; the logs in doubt come into it once the control plane has taken them, or at the next start of a gateway. Until then each gateway knows them only for itself, and several gateways can together let through more than is left. A gateway of an earlier version does not note whether the control plane may have a waiting log, so all that it stored counts as such. It also sends waiting logs while another gateway reads the spend, or logs that a newer one has noted as not there, so those can count twice too while both versions are at work. A counter in Redis that is too high for this stays so until its budget's period ends. After a gateway was killed while it sent waiting logs, no other one sends any for up to 30 seconds. One that starts in that time counts the logs of that batch at first, and corrects it within about a minute.
- A budget for one person comes back from the stored request logs. For an organization whose log storage is off, it counts after a restart only what the gateway knows itself; the budgets of the organization and of its keys are not affected.
- The copy of a log holds the client's address, the user id, the key's name, the metadata of the call, the model, tokens and cost, and the text of errors and of guardrail results, which can quote the request. It holds no request or answer body and no headers.
- A log that the control plane calls malformed on its own (400 with the code `invalid_log_batch`) is not sent again. The gateway logs one error and keeps it in `logs-refused`, up to a hundredth of `max_mb`. Nothing reads that folder: delete it when you have looked at it. One that it refuses in another way, as with a wrong webhook secret, waits and is sent again, after 30 seconds at first and every half hour in the end.
- `logs.key` in the folder is the key that the waiting logs are sealed with, unless `AGENTCC_LOGSPOOL_KEY` is set. Without it, or with another key, the gateway drops the logs that wait, with an error for each batch.
- One gateway uses a folder. A second one that names it waits up to 60 seconds for the first to stop, before it serves anybody, and then runs without the folder. The log says both. Several replicas need Redis.
- With Redis the folder is not used, and nothing is copied from one to the other: after a move to Redis, the files, responses and batches in the folder answer 404 until the gateway runs without Redis again. Download what you still need first.
- Files and responses belong to the organization: every key of it can list, read and delete them, whatever its workspace.
- `DELETE /-/orgs/{org_id}/stored-content` (the admin token) removes one organization's files, responses and batches, stops the batches that run, and removes its connector triggers with the events that are not delivered yet. It answers 200 with their numbers only when none is left; after another answer, call it again. For an hour the gateway takes no new files, responses and batches of that organization, or until `POST /-/orgs/{org_id}/stored-content/resume`. `damaged_left` counts the damaged records that do not say whose they are. With Redis it removes the files, and no replica takes new ones; the responses expire within 24 hours and the batches at their `expires_at`, and the answer names both under `expiring`.
- That route answers 503 when it cannot remove everything. `state_folder_not_in_use`: the gateway could not use its state folder, or the part for batches, when it started, or cannot read it. `state_folder_left_behind`: the gateway moved to Redis, and the old folder still holds records of the organization. For these two it removes nothing. `stored_content_left`: a part is removed, or nothing, and the message says why. It names a record that cannot be read, also when that may be another organization's: see to that file first.
- The app's `hard_erase_organization` command calls that route last. When the gateway does not confirm, the command says why and the organization stays, but the files, responses and batches that the gateway had removed by then are gone, and its people may have to sign in to the MCP server again. Run the command again to finish.
- To remove one organization's files, responses and batches from a folder that no gateway uses, run this in the folder (Standalone: `/data/gateway`) with the organization's id, and delete the two `unreadable` folders. When the gateway cannot use the folder at all, do this, erase with `--skip-gateway`, and restart the gateway:

  ```bash
  for f in files/*.rec files/.tmp-* responses/*.rec responses/.tmp-* batches/*.batch; do
    head -n 1 "$f" | grep -qF '"org_id":"ORGANIZATION_ID"' && rm "$f"
  done
  ```

  `logs`, `log-journal` and `logs-refused` hold the request logs of all organizations together, and neither the route nor the command removes any of them. The first two are empty again once the control plane has taken what waits; delete `logs-refused`.

- A batch of waiting logs that got damaged goes to `logs/unreadable` at the next start, and a part of `log-journal` that cannot be read gets the ending `.unreadable`, with one line in the log for each. `logs/unreadable` takes no part in the limits; the part of `log-journal` takes room there until you delete it.
- On Windows a state folder is not supported: the gateway says so and keeps this state in memory.
- Only the gateway's user can read the folder. It holds uploads, answers and the waiting logs as they are, so protect its backups.

### 🎬 Video generation

Video generation is a durable, Redis-backed job lifecycle behind `/v1/videos`.
It is **off by default** (`video.enabled: false`): the gateway's video routes answer
501 "Video generation is not configured" unless an operator turns video on and
configures a video provider in the gateway's configuration; video requests then
need an organization API key. This release implements two
adapters: BytePlus ModelArk Seedance (native API, contract tests only: no
account was available, so its auth, billing and output privacy are unproven)
and the OpenRouter aggregator route for the seven models in the second table.
Every other native family in the first table is designed (capability record,
adapter contract, tests mapped) but **not implemented** until its cohort PR
lands. A model reached through OpenRouter proves the OpenRouter route only: it
does not upgrade the native row of the same vendor. The tables are the
support claim; nothing outside them is supported.

The same routes accept the OpenAI Videos API shape (`seconds`, `size`,
`input_reference`, multipart), so the OpenAI SDKs and LiteLLM's video client
work with `base_url` pointed at the gateway. The gateway never calls OpenAI:
Sora is retired. See [OpenAI Videos API compatibility](docs/video-generation/api-reference.md#openai-videos-api-compatibility).

State vocabulary: `documented` = upstream contract verified from primary
docs and adapter designed, not implemented · `implemented` = adapter and
lifecycle shipped behind config, LIVE smoke pending authorization ·
`gated` = blocked by an explicit decision (output exposure, account,
tariff) even once implemented · `unverified` = at least one contract field
could not be established; fails closed · `deferred` = product-owner-approved
deferral (none today) · `retired` = provider retired the API.

| ID  | Family                            | Exact model IDs                                                                                                                                                                                                        | State       | Text→video   | Image→video                           | References                                         | Audio out            | Cancel                      | Evidence                                                                                                                                                                                                                                                    |
| --- | --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------- | ------------ | ------------------------------------- | -------------------------------------------------- | -------------------- | --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| P01 | BytePlus Seedance 2.5             | `dreamina-seedance-2-5-260628`                                                                                                                                                                                         | implemented | yes          | first, first+last                     | image / video / audio (audio-only allowed)         | optional, default on | queued only                 | adapter + contract suite; account activation and LIVE smoke pending; 2026-11-07 doc revalidation left open mapping mismatches ([contract §2a](docs/video-generation/provider-adapter-contract.md#2a-revalidation-against-current-modelark-docs-2026-11-07)) |
| P02 | BytePlus Seedance 2.0             | `dreamina-seedance-2-0-260128`                                                                                                                                                                                         | implemented | yes          | first, first+last                     | image / video / audio (audio needs image or video) | optional             | queued only                 | same as P01                                                                                                                                                                                                                                                 |
| P03 | BytePlus Seedance 2.0 Fast / Mini | `dreamina-seedance-2-0-fast-260128`, `dreamina-seedance-2-0-mini-260615`                                                                                                                                               | implemented | yes          | first, first+last                     | image / video / audio (audio needs image or video) | optional             | queued only                 | same as P01; 480p/720p only                                                                                                                                                                                                                                 |
| P04 | BytePlus Seedance 1.x             | `seedance-1-5-pro-251215`, `seedance-1-0-pro-250528`, `seedance-1-0-pro-fast-251015`                                                                                                                                   | implemented | yes          | first; first+last except 1.0 Pro Fast | none                                               | 1.5 only             | queued only                 | same as P01; legacy inventory kept under D03                                                                                                                                                                                                                |
| P05 | Google Veo 3.1 (Gemini API)       | `veo-3.1-generate-preview`, `veo-3.1-fast-generate-preview`                                                                                                                                                            | documented  | yes          | first, first+last                     | up to 3 images                                     | always on            | no (not documented)         | cohort L06                                                                                                                                                                                                                                                  |
| P06 | Google Veo 3.1 Lite (Gemini API)  | `veo-3.1-lite-generate-preview`                                                                                                                                                                                        | documented  | yes          | first, first+last                     | none (docs conflict; fails closed)                 | always on            | no                          | cohort L06                                                                                                                                                                                                                                                  |
| P07 | Google Gemini Omni Flash          | `gemini-omni-1.1-flash`                                                                                                                                                                                                | unverified  | yes          | yes                                   | video ≤ 3 clips; no audio refs                     | yes                  | unverified                  | background mode, URI expiry, duration unverified                                                                                                                                                                                                            |
| P08 | Google Vertex Veo 3.1             | `veo-3.1-generate-001`, `veo-3.1-fast-generate-001`, `veo-3.1-lite-generate-001`                                                                                                                                       | unverified  | yes          | yes                                   | Standard/Fast only                                 | yes                  | unverified                  | operation binding and tariff unverified; PAYG unsupported upstream                                                                                                                                                                                          |
| P09 | Runway                            | `gen4.5`                                                                                                                                                                                                               | documented  | yes          | first                                 | none pinned                                        | unverified           | pending, throttled, running | cohort L07                                                                                                                                                                                                                                                  |
| P10 | Runway                            | `gen4_turbo`                                                                                                                                                                                                           | documented  | no           | first                                 | none pinned                                        | unverified           | pending, throttled, running | cohort L07                                                                                                                                                                                                                                                  |
| P11 | Luma Agents                       | `ray-3.2`                                                                                                                                                                                                              | documented  | yes          | first, last, keyframes                | none                                               | unverified           | no (not documented)         | cohort L07; HDR+10s fails closed                                                                                                                                                                                                                            |
| P12 | Kling 3.0                         | `kling-3.0`                                                                                                                                                                                                            | documented  | yes          | first (+last)                         | Elements                                           | native / off         | no (not documented)         | cohort L08; price sheet not recovered                                                                                                                                                                                                                       |
| P13 | Kling additional versions         | `kling-3.0-turbo`, `kling-v3-omni`, `kling-video-o1`, `kling-v2-6`, `kling-v2-5-turbo`                                                                                                                                 | unverified  | —            | —                                     | —                                                  | —                    | —                           | per-variant schema unverified                                                                                                                                                                                                                               |
| P14 | MiniMax H3                        | `MiniMax-H3`, `MiniMax-H3-Max`                                                                                                                                                                                         | documented  | yes          | first, first+last                     | ≤ 9 images, ≤ 3 videos, ≤ 3 audio                  | yes                  | queued only                 | cohort L08                                                                                                                                                                                                                                                  |
| P15 | MiniMax Hailuo (legacy)           | `MiniMax-Hailuo-2.3`, `MiniMax-Hailuo-2.3-Fast`, `MiniMax-Hailuo-02`                                                                                                                                                   | unverified  | —            | —                                     | —                                                  | —                    | —                           | v1 contract unverified                                                                                                                                                                                                                                      |
| P16 | Alibaba Wan 3.0                   | `wan3.0-video`, `wan3.0-video-prime`                                                                                                                                                                                   | unverified  | yes          | first, first+last                     | image / video / audio (file and web refs rejected) | yes                  | unverified                  | enums and status strings to pin; cohort L09                                                                                                                                                                                                                 |
| P17 | Alibaba Wan 2.7                   | `wan2.7-t2v`, `wan2.7-i2v`                                                                                                                                                                                             | documented  | yes          | yes                                   | per-version schema                                 | yes                  | unverified                  | cohort L09                                                                                                                                                                                                                                                  |
| P18 | Alibaba HappyHorse 1.1            | `happyhorse-1.1-t2v`, `happyhorse-1.1-i2v`, `happyhorse-1.1-r2v`                                                                                                                                                       | unverified  | yes          | first                                 | r2v model only                                     | yes                  | unverified                  | per-operation schema to pin; cohort L09                                                                                                                                                                                                                     |
| P19 | xAI Grok Imagine Video            | `grok-imagine-video-1.5`                                                                                                                                                                                               | documented  | yes          | yes                                   | preset voices (separate page)                      | yes                  | no (not documented)         | cohort L09; URL lifetime unverified                                                                                                                                                                                                                         |
| P20 | Amazon Nova Reel 1.1 (Bedrock)    | `amazon.nova-reel-v1:1`                                                                                                                                                                                                | gated       | yes          | first frame per shot                  | none                                               | none verified        | unverified                  | requires customer S3 bucket, IAM and tariff; account decision pending                                                                                                                                                                                       |
| P21 | Pika 2.2 via fal                  | `fal-ai/pika/v2.2/text-to-video`, `fal-ai/pika/v2.2/image-to-video`                                                                                                                                                    | gated       | yes          | first                                 | none                                               | not documented       | queued only                 | fal CDN output public by default; exposure authorization pending                                                                                                                                                                                            |
| P22 | Pika 2.5 via fal                  | `fal-ai/pika/v2.5/image-to-video`                                                                                                                                                                                      | gated       | unverified   | first                                 | none                                               | unverified           | queued only                 | same exposure gate as P21                                                                                                                                                                                                                                   |
| P23 | Lightricks LTX 2.5 via fal        | `lightricks/ltx-2.5/image-to-video/fast`                                                                                                                                                                               | gated       | unverified   | first (+last)                         | none                                               | toggle               | queued only                 | same exposure gate; direct API unverified; tariff unverified                                                                                                                                                                                                |
| P24 | PixVerse v6                       | `v6` (native), `fal-ai/pixverse/v6/image-to-video`                                                                                                                                                                     | gated       | yes (native) | yes                                   | none                                               | switch (native T2V)  | unverified                  | native status/upload/cancel unverified; fal route under the P21 exposure gate                                                                                                                                                                               |
| P25 | Replicate inventory               | `tencent/hunyuan-video`, `prunaai/p-video`, `lightricks/ltx-video`                                                                                                                                                     | unverified  | —            | —                                     | —                                                  | —                    | —                           | model versions and schemas unverified                                                                                                                                                                                                                       |
| P26 | Runway third-party catalog        | `seedance2_5`, `seedance2`, `seedance2_fast`, `seedance2_mini`, `hailuo3`, `h3_max`, `wan3`, `wan3_prime`, `grok_imagine_1_5`, `happyhorse_1_0`, `veo3.1`, `veo3.1_fast`, `gemini_omni_flash_1.1`, `gemini_omni_flash` | unverified  | per model    | per model                             | per model                                          | per model            | Runway task semantics       | explicit opt-in route only, never a fallback; per-model schema unpinned                                                                                                                                                                                     |
| P27 | OpenAI Sora                       | `sora-2`, `sora-2-pro`, `sora-2-2025-10-06`, `sora-2-2025-12-08`, `sora-2-pro-2025-10-06`                                                                                                                              | retired     | —            | —                                     | —                                                  | —                    | —                           | API retired 2026-09-24; IDs answer 400 `unsupported_model`                                                                                                                                                                                                  |

**OpenRouter aggregator route** (`openrouter/<vendor>/<model>`, catalog pinned
2026-11-06). Live smoke on 2026-11-07: one synthetic clip per model through the
gateway's `/v1/videos` route with the official `openai` SDK, run on an
ephemeral cloud VM; every job reached `completed`, the gateway copied a
playable MP4 into its own storage, and settled the `usage.cost` OpenRouter
reported (total USD 1.298101 for the seven clips). Cancel is not offered
upstream; local delete never stops upstream generation or billing.

| ID  | Gateway model                                 | Smoke request             | State                    | Text→video | Image→video       | Audio out                                             | Output (ffprobe)            | Reported cost |
| --- | --------------------------------------------- | ------------------------- | ------------------------ | ---------- | ----------------- | ----------------------------------------------------- | --------------------------- | ------------- |
| O01 | `openrouter/bytedance/seedance-1-5-pro`       | 4s, 480p, 16:9, audio off | live-smoked (aggregator) | yes        | first, first+last | optional, default on                                  | 864x496, 4.04s              | USD 0.048226  |
| O02 | `openrouter/google/veo-3.1-lite`              | 4s, 720p, audio off       | live-smoked (aggregator) | yes        | first, first+last | optional, default on                                  | 1280x720, 4.00s             | USD 0.1188    |
| O03 | `openrouter/kwaivgi/kling-v3.0-std`           | 3s, 720p, audio off       | live-smoked (aggregator) | yes        | first, first+last | optional, default on                                  | 1920x1080, 3.04s; billed 5s | USD 0.4158    |
| O04 | `openrouter/alibaba/wan-3.0`                  | 2s, 480p, audio off       | live-smoked (aggregator) | yes        | first, first+last | optional, default on                                  | 854x480, 2.02s; billed 5s   | USD 0.210375  |
| O05 | `openrouter/minimax/hailuo-3-max`             | 5s, 480p                  | live-smoked (aggregator) | yes        | first, first+last | no                                                    | 832x480, 5.18s              | USD 0.2475    |
| O06 | `openrouter/runway/gen-4.5`                   | 2s, 720p                  | live-smoked (aggregator) | yes        | first             | no                                                    | 1280x720, 2.04s             | USD 0.2376    |
| O07 | `openrouter/x-ai/grok-imagine-video-1.5-lite` | 1s, 480p                  | live-smoked (aggregator) | yes        | first             | not switchable (catalog `null`); never claimed silent | 848x480, 1.04s              | USD 0.0198    |

Reference inputs (`reference_image`/`video`/`audio`) are not enabled for any
OpenRouter model: the catalog does not establish per-model support. The
reservation is an upper bound from the pinned SKUs, with Kling and Wan billed
at their observed 5-second minimum and 15% token headroom for Seedance; the
job then settles at OpenRouter's reported `usage.cost`. A missing or null cost
leaves the job unsettled with the reservation held, never settled at zero.

"Cancel" is what the upstream API documents, not a gateway promise:
`POST /v1/videos/{id}/cancel` returns `cancel_unsupported` or
`cancel_not_available` whenever the provider cannot confirm it. Dedicated
edit, extend, upscale and avatar operations are out of scope (D04). Prices
are not listed here: see the tariff revision in each job's `estimate`.

Quickstart (BytePlus Seedance, operator key, `video.enabled: true`):

```bash
# 1. Start from the full video block in config.example.yaml. Enable Redis and video,
#    set VIDEO_CORRELATION_SECRET and ARK_API_KEY in the environment, enable byteplus,
#    and explicitly set acknowledge_public_output: true after reviewing the output ACL.
#    Keep its deadlines, limits, region, account_ref, tariff and model settings.
# 2. Submit (Idempotency-Key is required; reuse it on retries, never on a new generation)
curl -s http://localhost:8080/v1/videos -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" -H "Idempotency-Key: my-chatbot-0001" \
  -d '{"model":"byteplus/dreamina-seedance-2-5-260628","prompt":"A fox in tall grass at dawn","duration_seconds":5,"resolution":"720p","aspect_ratio":"16:9"}'
# 3. Poll the gateway id until status is completed | failed | cancelled (reads hit Redis, never the provider)
curl -s http://localhost:8080/v1/videos/video_01J9... -H "Authorization: Bearer YOUR_API_KEY"
# 4. Download the gateway copy (valid until artifacts[].expires_at, 24h by default)
curl -s -o out.mp4 "http://localhost:8080/v1/videos/video_01J9.../content?artifact_index=0" -H "Authorization: Bearer YOUR_API_KEY"
```

Full contract: [api-reference](docs/video-generation/api-reference.md), [configuration](docs/video-generation/configuration.md),
[operator-runbook](docs/video-generation/operator-runbook.md).

Migration and release commit footer: [migration notes](docs/video-generation/migration.md).

### 🔌 Endpoints

<table>
<tr><th>Category</th><th>Endpoints</th><th>Highlights</th></tr>
<tr>
<td><b>Chat &amp; Completions</b></td>
<td><code>POST /v1/chat/completions</code><br><code>POST /v1/completions</code><br><code>POST /v1/messages</code> <sub>(Anthropic native)</sub></td>
<td>Streaming + non-streaming · OpenAI + Anthropic + Gemini + Bedrock formats preserved round-trip · logprobs · tool calls · structured output · vision</td>
</tr>
<tr>
<td><b>Embeddings &amp; Rerank</b></td>
<td><code>POST /v1/embeddings</code><br><code>POST /v1/rerank</code></td>
<td>An embedding request makes one upstream attempt, with no failover or model fallback, and is never served from the response cache</td>
</tr>
<tr>
<td><b>Decisions</b></td>
<td><code>POST /v1/systemone</code><br><code>POST /v1/decisions</code><br><code>GET /v1/decisions/models</code></td>
<td>System One (TypeSafe Jev, Perplexity Decider, any System One endpoint) and OpenAI Decisions · body forwarded byte for byte · always the customer's own provider key</td>
</tr>
<tr>
<td><b>Audio</b></td>
<td><code>POST /v1/audio/transcriptions</code><br><code>POST /v1/audio/translations</code><br><code>POST /v1/audio/speech</code><br><code>POST /v1/audio/speech/stream</code></td>
<td>Transcription, translation and speech through the provider's audio API · speech streamed at <code>/v1/audio/speech/stream</code></td>
</tr>
<tr>
<td><b>Images</b></td>
<td><code>POST /v1/images/generations</code></td>
<td>Image generation through the provider's images API</td>
</tr>
<tr>
<td><b>Video</b></td>
<td><code>POST /v1/videos</code><br><code>GET /v1/videos</code><br><code>GET /v1/videos/{id}</code><br><code>DELETE /v1/videos/{id}</code><br><code>GET /v1/videos/{id}/content</code><br><code>POST /v1/videos/{id}/cancel</code></td>
<td>Durable async jobs, off by default (<code>video.enabled</code>; off, they answer 501) · <a href="#-video-generation">see support matrix</a></td>
</tr>
<tr>
<td><b>OCR &amp; Search</b></td>
<td><code>POST /v1/ocr</code><br><code>POST /v1/search</code></td>
<td>Document OCR · <code>/v1/search</code> answers 501 <code>not_supported</code> on this release: no provider adapter that ships with it serves search</td>
</tr>
<tr>
<td><b>Token counting</b></td>
<td><code>POST /v1/count_tokens</code><br><code>POST /v1/messages/count_tokens</code></td>
<td><code>/v1/count_tokens</code> estimates the count (about four characters a token, plus a few per message) and reports the model's context window · <code>/v1/messages/count_tokens</code> passes through to Anthropic's count</td>
</tr>
<tr>
<td><b>Batches</b></td>
<td><code>POST /-/batches</code> (Future AGI app) · <code>GET</code> · cancel · list (Future AGI app or admin token)</td>
<td>Async chat-completion batches, each item run as the organization the Future AGI app submitted it for; held in the state folder, or in Redis when it is set, or else in memory; not the OpenAI Batch API. A finished batch can be read until its <code>expires_at</code>: 24 hours in Redis or the state folder, 1 hour in memory, or what <code>batches.result_retention</code> says (<code>AGENTCC_BATCH_RESULT_RETENTION</code>, 1m to 720h)</td>
</tr>
<tr>
<td><b>Files</b></td>
<td><code>POST /v1/files</code> · list · get · download · delete</td>
<td>Kept in Redis, in the <a href="#state-without-redis">state folder</a>, or in the memory of the gateway that received the upload</td>
</tr>
<tr>
<td><b>Responses API</b></td>
<td><code>POST /v1/responses</code> · get · delete</td>
<td>OpenAI Responses API — tool calling, structured output, background responses</td>
</tr>
<tr>
<td><b>Realtime (WebSocket)</b></td>
<td><code>GET /v1/realtime</code></td>
<td>Not available on this release: answers 501 <code>realtime_not_supported</code> to an internal key (no provider adapter that ships with it serves realtime) and 403 to every other key</td>
</tr>
<tr>
<td><b>Streaming speech (WebSocket)</b></td>
<td><code>GET /deepgram/v1/listen</code> · <code>/deepgram/v1/speak</code> · <code>/cartesia/tts/websocket</code> · <code>/cartesia/stt/websocket</code> · <code>/cartesia/stt/turns/websocket</code></td>
<td>Deepgram and Cartesia's own streaming APIs, relayed on the org's BYOK vendor key for customer keys (or the platform key for internal and platform-marked keys) · vendor SDKs need only a base URL and the gateway key · metered in audio seconds / characters</td>
</tr>
<tr>
<td><b>Assistants API</b></td>
<td><code>/v1/assistants</code> · create · get · update · delete · list</td>
<td>Proxied to the provider's Assistants (Beta) API. <code>assistants.enabled: false</code> turns the assistants, threads and vector-store routes off (404 <code>assistants_disabled</code>)</td>
</tr>
<tr>
<td><b>Threads &amp; Runs</b></td>
<td><code>/v1/threads</code> · <code>/messages</code> · <code>/runs</code> · <code>/steps</code> · cancel · submit_tool_outputs</td>
<td>Proxied to the provider's threads and runs</td>
</tr>
<tr>
<td><b>Vector Stores</b></td>
<td><code>/v1/vector_stores</code> · files · file_batches · search · delete</td>
<td>Proxied to the provider's vector store API</td>
</tr>
<tr>
<td><b>Agents (A2A)</b></td>
<td><code>GET /v1/agents</code><br><code>POST /v1/a2a</code><br><code>GET /.well-known/agent.json</code></td>
<td>Agent-to-agent protocol · agent discovery · AgentCard (with <code>a2a.enabled</code>)</td>
</tr>
<tr>
<td><b>MCP</b></td>
<td><code>POST</code> · <code>GET</code> · <code>DELETE /mcp</code> · <code>/mcp/v/{vs_id}</code><br><code>GET /-/mcp/status</code> · tools · resources · prompts · <code>POST /-/mcp/test</code> (each names its <code>org_id</code>)</td>
<td>One MCP endpoint for your agents: each organization's own upstream servers, virtual servers, one record per tool call · per-key tool filters · MCP security guardrail (wire names use <code>&lt;server&gt;__&lt;tool&gt;</code>; Omega CLI local specs use <code>&lt;server&gt;_&lt;tool&gt;</code>)</td>
</tr>
<tr>
<td><b>Scheduled jobs</b></td>
<td><code>POST /v1/scheduled</code> · list · get · delete</td>
<td>Answer 501 <code>endpoint_not_configured</code> on this release: the config refuses <code>routing.scheduled.enabled</code></td>
</tr>
<tr>
<td><b>Async jobs</b></td>
<td><code>GET /v1/async/{id}</code> · delete</td>
<td>Background job status for long-running endpoints</td>
</tr>
<tr>
<td><b>Models</b></td>
<td><code>GET /v1/models</code> · get</td>
<td>OpenAI-compatible list · only the models the key can call · model pricing</td>
</tr>
<tr>
<td><b>Provider format native (Gemini)</b></td>
<td><code>POST /v1beta/models/{model}:{action}</code></td>
<td>Google-native endpoints for apps wired to the Gemini SDK · <code>{model}</code> can be a name with its provider in front (<code>groq/openai/gpt-oss-120b</code>)</td>
</tr>
<tr>
<td><b>Health</b></td>
<td><code>/healthz</code> · <code>/livez</code> · <code>/readyz</code> · <code>/-/health/providers</code></td>
<td>K8s-compatible probes · per-provider upstream health</td>
</tr>
<tr>
<td><b>Admin — keys, orgs, config</b></td>
<td><code>/-/keys</code> · <code>/-/orgs/{id}/config</code> · <code>/-/orgs/{id}/alerting/channels/test</code> · <code>/-/orgs/{id}/stored-content</code> · <code>/-/orgs/{id}/stored-content/resume</code> · <code>/-/keys/{id}/credits</code> · <code>/-/reload</code> · <code>/-/config</code></td>
<td>Virtual-key CRUD · per-org config · a test send of one org alert channel · live reload without restart · this gateway's settings (no secret) and the org config sections it enforces (<code>org_sections_enforced</code>)</td>
</tr>
<tr>
<td><b>Admin — operations</b></td>
<td><code>/-/metrics</code> (or <code>prometheus.path</code>) · <code>/-/cluster/nodes</code> · <code>/-/shadow/stats</code> · <code>/-/admin/edge/config</code> · <code>POST /-/admin/budgets/reseed</code></td>
<td>Prometheus scrape · this node's registry entry (membership is per node) · stats of the results <code>routing.mirror</code> keeps with <code>capture_results</code> · the edge worker script (with <code>edge.enabled</code>) · run the start-up spend seed now (see <a href="#budget-spend-seed-runbook">Budget spend seed runbook</a>)</td>
</tr>
<tr>
<td><b>Admin — key rotation</b></td>
<td><code>/-/admin/providers/{id}/rotation</code> · <code>/rotate</code> · <code>/promote</code> · <code>/rollback</code></td>
<td>Provider-key rotation without a restart: the promote checks the new key with one upstream call, then every new call sends it, on every replica with Redis; rollback cancels a pending rotation. Update the deployment config with the new key before the next restart or rollout</td>
</tr>
</table>

<sub>Every route: grep `router.Handle` under <code>internal/server/\*.go</code>.</sub>

### 🛡️ Guardrails

Each rule in `guardrails.rules` runs at stage `pre` (on the request) or `post` (on the answer), in `sync` or `async` mode, with action `block`, `warn` or `log`; the engine skips a rule whose name it does not register or whose stage is neither. Packages live under [`internal/guardrails/`](./internal/guardrails/).

Built-in checks, chosen by the rule's `name`:

| Rule `name`                | Package         | What it catches                                                                                                             |
| -------------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `pii-detection`            | `pii`           | Emails, phone numbers, SSNs, credit cards, IBANs, MAC addresses and other identifiers — masked, redacted, hashed or blocked |
| `prompt-injection`         | `injection`     | Prompt-injection and jailbreak attempts                                                                                     |
| `secret-detection`         | `secrets`       | Credentials and secrets in requests or answers                                                                              |
| `hallucination-detection`  | `hallucination` | Heuristic patterns of a possible hallucination in the answer (no fact-checking model)                                       |
| `content-moderation`       | `contentmod`    | Toxicity, hate speech, violence, sexual content, self-harm                                                                  |
| `keyword-blocklist`        | `blocklist`     | Words and phrases you list                                                                                                  |
| `topic-restriction`        | `topic`         | Topics outside an allowed list, or forbidden topics                                                                         |
| `language-detection`       | `language`      | Scripts and languages that are not allowed                                                                                  |
| `system-prompt-protection` | `sysprompt`     | Attempts to extract or override the system prompt                                                                           |
| `data-leakage-prevention`  | `leakage`       | Data-leakage and code-injection patterns in the answer                                                                      |
| `input-validation`         | `validation`    | Regex patterns and length limits                                                                                            |

Rules chosen by their `config`, under any name:

| Rule `config`               | Package      | What it does                                                                                        |
| --------------------------- | ------------ | --------------------------------------------------------------------------------------------------- |
| `url: ...`                  | `webhook`    | Calls your own HTTP endpoint                                                                        |
| `expression: ...`           | `expression` | Evaluates an expression against request and response data                                           |
| `provider: tool_permission` | `toolperm`   | Allows or denies tool calls by name                                                                 |
| `provider: mcp_security`    | `mcpsec`     | MCP server allowlists, blocked tools, injection checks on tool inputs, tool-call limits per request |
| `provider: futureagi`       | `futureagi`  | Runs Future AGI evals; the rule needs its own `api_key`, `secret_key` and `eval_id` or `eval_ids`   |
| `provider: <vendor>`        | `external`   | One of the 15 vendor adapters below                                                                 |

A model's refusal isn't sent to evaluation, webhook or external checks until the check's kind is set; built-in content checks read it.

<sup>Per-guardrail latency varies by payload, provider, and scanner. This release publishes no per-guardrail latency figure.</sup>

#### 🤝 External guardrail vendors — 15 first-class adapters

Already have a preferred safety stack? Point a rule at it with `provider: <vendor>` in its `config`. Each vendor has a dedicated Go adapter with auth + request/response mapping; its results flow through the same decision pipeline as the built-ins. Packages live under [`internal/guardrails/external/`](./internal/guardrails/external/).

| Vendor                   | `provider`             | Package filename |
| ------------------------ | ---------------------- | ---------------- |
| AWS Bedrock Guardrails   | `bedrock_guardrails`   | `bedrock.go`     |
| Azure AI Content Safety  | `azure_content_safety` | `azure.go`       |
| IBM                      | `ibm_ai`               | `ibm.go`         |
| Lakera                   | `lakera`               | `lakera.go`      |
| Aporia                   | `aporia`               | `aporia.go`      |
| Presidio (Microsoft OSS) | `presidio`             | `presidio.go`    |
| Llama Guard (Meta OSS)   | `llama_guard`          | `llamaguard.go`  |
| Pangea                   | `pangea`               | `pangea.go`      |
| Enkrypt AI               | `enkrypt`              | `enkrypt.go`     |
| Lasso Security           | `lasso`                | `lasso.go`       |
| HiddenLayer              | `hiddenlayer`          | `hiddenlayer.go` |
| Gray Swan                | `grayswan`             | `grayswan.go`    |
| DynamoAI                 | `dynamoai`             | `dynamoai.go`    |
| CrowdStrike              | `crowdstrike`          | `crowdstrike.go` |
| Zscaler                  | `zscaler`              | `zscaler.go`     |

They run in the same rule list as the built-in checks. Example config:

```yaml
guardrails:
  enabled: true
  rules:
    - name: "lakera"
      stage: "pre"
      action: "block"
      config:
        provider: "lakera"
        api_key: "${LAKERA_API_KEY}"
    - name: "bedrock"
      stage: "pre"
      action: "block"
      config:
        provider: "bedrock_guardrails"
        guardrail_id: "gr-abc123"
        guardrail_version: "DRAFT"
    - name: "presidio"
      stage: "pre"
      action: "block"
      config:
        provider: "presidio"
        endpoint: "http://presidio:8080" # the gateway calls <endpoint>/analyze
    - name: "pii-detection" # built-in check alongside the external ones
      stage: "pre"
      action: "block"
```

`${VAR}` is expanded from the environment only in this `config.yaml`, which the operator controls. A guardrail an organization configures through the console or the control plane gives the value itself: a `${...}` in a FutureAGI check's `api_key`, `secret_key` or `base_url`, or in any top-level setting of an external-provider check, is refused, so the gateway never resolves it against its own environment. Anywhere else in a guardrail (a blocklist word such as `${jndi:`, a pattern, an expression, a webhook header, a check name) `${` is plain text.

### 🔧 Pipeline plugins

Every request flows through an ordered plugin pipeline. Pre-stage guardrails run before the response cache (priorities 34 and 35), so a cache hit never bypasses the checks on the request. The table describes the main plugins' roles, not their execution order:

| Plugin       | Phase         | What it does                                                                                                                                                                                                                                                                                           |
| ------------ | ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ipacl`      | Pre-auth      | CIDR-based IP allow/deny                                                                                                                                                                                                                                                                               |
| `auth`       | Pre-auth      | API-key lookup, tenant/org resolution                                                                                                                                                                                                                                                                  |
| `rbac`       | Post-auth     | Role permissions on the model, the provider and guardrail overrides (self-hosted config.yaml `rbac`)                                                                                                                                                                                                   |
| `ratelimit`  | Pre-request   | Requests per minute per key; an organization's requests and tokens per minute for the whole org, per key, per model and per user (chat completions, completions, Responses, Messages and Gemini requests)                                                                                              |
| `quota`      | Pre-request   | An organization's monthly gateway-request limit and pause, read from Redis (with `redis` on)                                                                                                                                                                                                           |
| `budget`     | Pre-request   | Dollar caps per organization, team, user, key and tag; past a cap a budget blocks, throttles or warns                                                                                                                                                                                                  |
| `credits`    | Pre-request   | Credit holds for models served on Future AGI credits (`managed: true` providers), which ship switched off                                                                                                                                                                                              |
| `cache`      | Pre-upstream  | Exact lookup (and the semantic tier, where config.yaml turns it on) and write-back                                                                                                                                                                                                                     |
| `toolpolicy` | Pre-upstream  | Strips or refuses tools by an allow and deny list (the gateway's `tool_policy` and an organization's)                                                                                                                                                                                                  |
| `validation` | Pre-request   | Checks a request against the model database: token limits and capability switches, the gateway's and the organization's                                                                                                                                                                                |
| `cost`       | Post-upstream | Per-request cost calc using LiteLLM pricing DB                                                                                                                                                                                                                                                         |
| `prometheus` | Always        | Histogram + counter emission                                                                                                                                                                                                                                                                           |
| `otel`       | Always        | OpenTelemetry spans (W3C Trace Context)                                                                                                                                                                                                                                                                |
| `audit`      | Always        | Audit events as JSON lines on stdout with `audit.enabled` (request, budget, guardrail)                                                                                                                                                                                                                 |
| `alerting`   | Always        | Threshold alerts on request, error, token, cost and latency metrics (webhook, Slack, log), sent in the background with a limit on the sends running at one time; an org rule carries a severity, waits its cooldown (default 15m) and can count only some keys, metadata or status classes (`filters`) |
| `logging`    | Always        | Structured JSON access log with redaction                                                                                                                                                                                                                                                              |

An organization's alert channels can be edited in place (Gateway > Monitoring > Channels > Edit; a rename follows into the rules that notify the channel) and sent a test: `POST /-/orgs/{org_id}/alerting/channels/test` with `{"channel": "<name>"}` (admin token) posts one sample alert (`"test": true`, severity `info`) through the channel as this gateway holds it, with its headers, through the same guarded egress client as a real alert. The answer is `{channel, type, delivered, status_code, refused, error, response_body}`: `status_code` is the destination's HTTP status (0 when none came), `refused` marks an address the egress guard would not dial (list it in `mcp.egress.private_allow`), and `response_body` is the start of a destination's error answer. Neither `error` nor `response_body` repeats the channel's URL or headers. A channel saved with `enabled: false` is not pushed, so the gateway answers `404 channel_not_found` for it. The test sends through the alerting plugin's own egress dialer (built at startup), so it is refused or delivered exactly as a real alert would be, even after a `/-/reload`. A test is sent even while the org's alerting is switched off, when no real alert fires; the console says so next to a delivered test. `response_body` (up to 300 bytes) is shown to the org's admins: with public-only egress it is a public destination's own answer, but every address you list in `mcp.egress.private_allow` becomes one an org admin can point a channel at and read the first 300 bytes of its error answer from, so list only hosts whose error replies you are content for them to read.

An organization's `ip_acl`, `budgets`, `tool_policy` and `alerting` settings (Gateway > Org Config) run in the `ipacl`, `budget`, `toolpolicy` and `alerting` plugins on every gateway that receives org configs (`control_plane.url` or `admin.token` set), whatever the gateway's own switches for them say (an org's `ip_acl` is checked against the client `server.trusted_proxies` or `server.trusted_hops` resolves, and with neither set against the TCP peer, as a key's `allowed_ips` is: behind a load balancer set one, or every request seems to come from the balancer); the switches add the gateway's own rules. An org's `cache` settings need the gateway's `cache.enabled`, and its `rate_limiting` settings `rate_limiting.enabled`. `GET /-/config` lists what a gateway enforces (`org_sections_enforced`). An organization's guardrail checks (Gateway > Guardrails) need the gateway's `guardrails.enabled`: `config.example.yaml`, `config.hosted-local.yaml` and the Helm chart set it to `true` with no rule of their own, so only the checks an organization saves run; `GET /-/config` reports it as `guardrail_pipeline.enabled`.

### 🌐 Provider formats

Each provider block names its `api_format`; the gateway speaks that format to the provider and answers the caller in the API it called.

| `api_format`                | Providers                                                                                                                                                                                                | Notes                                                                                                                                                                                         |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `openai`                    | OpenAI · Groq · Together · Fireworks · OpenRouter · Perplexity · Mistral · DeepInfra · Cerebras · xAI · Hugging Face · self-hosted vLLM · LM Studio · Ollama · TGI · any other OpenAI-compatible service | streaming, logprobs, tool calling, structured output, vision, JSON mode                                                                                                                       |
| `azure`                     | Azure OpenAI                                                                                                                                                                                             | deployment names, the `api-version` header, api-key or Azure AD bearer auth (`auth-type: bearer`)                                                                                             |
| `anthropic`                 | Anthropic                                                                                                                                                                                                | native `/messages` round-trip, `cache_control` blocks                                                                                                                                         |
| `gemini` (or `google`)      | Google AI Studio; Vertex AI, with a service-account `credentials_file` or a bearer token, also for its Claude, Mistral and open models                                                                   | `/v1beta/models/{action}` native routing                                                                                                                                                      |
| `bedrock`                   | AWS Bedrock                                                                                                                                                                                              | SigV4 signing with AWS credentials                                                                                                                                                            |
| `cohere`                    | Cohere                                                                                                                                                                                                   | chat, embeddings, rerank                                                                                                                                                                      |
| `systemone` (or `typesafe`) | TypeSafe (Jev) · Perplexity Decider · any System One endpoint (Microsoft Foundry, Strands, vLLM)                                                                                                         | structured decisions only (`/v1/systemone`, `/v1/decisions`): `noul` / `choice` / `score` questions and any new type passed through untouched, vendor-reported usage; never probed for models |
| `deepgram`                  | Deepgram                                                                                                                                                                                                 | streaming speech-to-text and Aura text-to-speech over Deepgram's own WebSocket API                                                                                                            |
| `cartesia`                  | Cartesia                                                                                                                                                                                                 | streaming Sonic text-to-speech and Ink speech-to-text over Cartesia's own WebSocket API                                                                                                       |

An OpenAI-compatible provider needs only a block in the config file (`base_url`, `api_format`, `models`); for the provider types below, `type` fills in the defaults the block leaves empty. See [`config.example.yaml`](./config.example.yaml).

#### Provider type defaults

In `config.yaml`, `type` selects the following defaults **before validation**, at
startup and reload. Only an empty `base_url` or `api_format`, or an unset
`api_path_prefix`, is filled. Explicit values always win, including
`api_path_prefix: ""`. The provider's map ID does not select a preset, and type
names are exact, lowercase matches.

| `type`        | Default `base_url`                   | Default `api_format` | Default `api_path_prefix` |
| ------------- | ------------------------------------ | -------------------- | ------------------------- |
| `groq`        | `https://api.groq.com/openai`        | `openai`             | `/v1`                     |
| `mistral`     | `https://api.mistral.ai`             | `openai`             | `/v1`                     |
| `together`    | `https://api.together.xyz`           | `openai`             | `/v1`                     |
| `fireworks`   | `https://api.fireworks.ai/inference` | `openai`             | `/v1`                     |
| `deepinfra`   | `https://api.deepinfra.com`          | `openai`             | `/v1/openai`              |
| `perplexity`  | `https://api.perplexity.ai`          | `openai`             | `/v1`                     |
| `cerebras`    | `https://api.cerebras.ai`            | `openai`             | `/v1`                     |
| `xai`         | `https://api.x.ai`                   | `openai`             | `/v1`                     |
| `huggingface` | `https://router.huggingface.co`      | `openai`             | `/v1`                     |
| `anyscale`    | `https://api.endpoints.anyscale.com` | `openai`             | `/v1`                     |
| `replicate`   | `https://api.replicate.com`          | `openai`             | `/v1`                     |
| `openrouter`  | `https://openrouter.ai/api`          | `openai`             | `/v1`                     |
| `azure`       | No default; supply the resource URL  | `azure`              | Not filled by the preset  |

For example, a Groq provider needs only its type and key to pass provider-field
validation (configure models or discovery as appropriate):

```yaml
providers:
  my-groq:
    type: groq
    api_key: ${GROQ_API_KEY}
```

Azure still requires its resource-specific `base_url`; type plus key alone is
not sufficient. An unknown or absent type still requires both `base_url` and
`api_format`. A missing-field error names the provider ID, the nonempty type,
and the missing field.

These are the existing preset values, not new endpoint mappings or a guarantee
that every upstream exposes every gateway API. Keep endpoint-specific overrides:
DeepInfra's OpenAI-compatible endpoint uses `api_path_prefix: /v1/openai`. On
`api.perplexity.ai` no prefix counts: chat completions have no version segment there,
and the other APIs have `/v1`. It counts as usual when the `base_url` has a path of its
own there. Type does not fill credentials, models,
`managed`, or any tenant policy. Organization overrides keep their existing
precedence: an org's own upstream is independent of the config.yaml provider,
and an org inheriting that provider's endpoint uses its own key and may override
the path prefix.

### 💾 Response cache

The exact tier keys an entry by the whole request, as the checks on the request left it, and by the caller's organization. A field the gateway does not know is in the key too, and so are a provider named in the model (`openai/gpt-4o`, unless `gpt-4o` can only go to that provider too), the routing fields (`provider`, `models`, `route`, `plugins`, `transforms`), a provider lock (`x-agentcc-provider-lock`), the provider that a conditional route chose and the `fallback` section of `x-agentcc-config`. Only `stream`, `stream_options`, `user`, `metadata`, `safety_identifier`, `prompt_cache_key`, `prompt_cache_retention`, `store`, `trace_id`, `trace`, `request_id`, `x_request_id`, `conversation_id`, `tags`, `caller_ref`, `litellm_metadata` and a `service_tier` of `auto` or `default` are left out: they do not change what a provider answers. A caller's own key (`x-agentcc-cache-key`) replaces this key: the request is not mixed into it, so requests that send the same key share an entry even when they ask different things (except a `/v1/completions` request without `max_tokens`, see below). A cost cap can lower the output limit of a call (`x-agentcc-max-tokens-clamped`). A cost cap, a budget or the organization's own limit for the model can also set one on a call that has none. The answer is then stored only when every choice ended with `stop`: the limit can have cut any other answer. Known limit: when an organization lowers its output limit for a model, longer answers stored before the change are served until they expire.

A self-hosted gateway can add a semantic tier in its config file (`cache.semantic`). It compares no meanings and calls no embedding model: it answers a prompt from a stored one only when the last user message has the same words in the same order and everything else in the request is equal. It ignores letter case ("US" and "us" match), runs of spaces (so the same code indented by two and by four spaces matches), one `.`, `,`, `;` or `:` directly after a word, and one `?` or `!` directly after the last word (`5!` and `n!` keep theirs). Every other character counts. A message without a letter or a digit gets only an exact match. `cache.semantic.threshold` is still accepted and has no effect; the gateway says so at start. The tier's backend and vector dimensions are gateway-wide settings, not settings an organization can change. An organization uses the tier like the exact one, unless its own `cache.semantic.enabled` is `false`.

An organization's `cache.enabled` and `cache.default_ttl` govern both tiers when the gateway's `cache.enabled` is on. Disabling the org cache bypasses exact and semantic reads and writes. The resolved TTL applies to entries in both tiers: a per-request TTL overrides the org's default TTL, which overrides the gateway's default. Semantic entries are partitioned by organization too.

The response cache runs only on a gateway whose operator turns it on (`cache.enabled` in the config file); FutureAGI's hosted gateway runs with it off (release notes, H2). On every deployment it is also opt-in per organization: a request is cached only when its key's organization has an org config (from the control plane, or `PUT /-/orgs/{org_id}/config`) with `cache.enabled` on. A request with no org config, such as one sent with a config-file key that has no `org_id`, or one sent without a key while request auth is off, is never cached. With the org cache off or no org config, `x-agentcc-cache` is `skip_org_disabled`.

The cache boundary is the execution path, not the provider's API format. It covers non-streaming requests executed through the canonical/chat pipeline: `/v1/chat/completions`, `/v1/completions`, and `/v1/messages`, including Messages requests routed or retried through an Anthropic-format provider. For Messages, only the native pass-through path bypasses the cache; a provider speaking Messages natively does not by itself imply pass-through. Gemini `generateContent` is cached when translated for a provider that does not speak that API; its native pass-through path bypasses the cache. It never covers streams (they bypass both tiers on every deployment), embeddings or the Responses API. Native pass-through `/v1/messages` and `generateContent` requests report `x-agentcc-cache: skip`. An entry is keyed by the chat form of the request, not by its route: a legacy completion's prompt becomes one user message, so it shares an entry with a chat completion whose only message is that prompt, for the same model and parameters. On an OpenAI-compatible provider, a completion with a list of prompts is not cached, and one without `max_tokens` shares no entry with chat, because the provider's default limit for that endpoint can be a few tokens. Each gets the answer in the shape of its own endpoint.

A cache hit is not charged and has no `x-agentcc-cost` header (it is absent, not `0`). Pre-stage guardrails still run before the cache, and output checks read the cached answer.

| Tier     | `backend`    | Persistence          | Typical use                                                                                                                     |
| -------- | ------------ | -------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| Exact    | `memory`     | in-process           | single-replica dev / test                                                                                                       |
| Exact    | `redis`      | shared               | multi-replica; one node, Redis Cluster (`mode: cluster`) or Sentinel (`mode: sentinel`), TLS with `tls: true` (never plaintext) |
| Exact    | `disk`       | local disk           | single-node, restart-safe                                                                                                       |
| Exact    | `s3`         | AWS S3               | archival, cold cache                                                                                                            |
| Exact    | `gcs`        | Google Cloud Storage | archival                                                                                                                        |
| Exact    | `azure-blob` | Azure Blob           | archival                                                                                                                        |
| Semantic | `memory`     | in-process           | prototyping                                                                                                                     |
| Semantic | `pinecone`   | managed vector       |                                                                                                                                 |
| Semantic | `qdrant`     | self-hosted vector   |                                                                                                                                 |
| Semantic | `weaviate`   | self-hosted vector   |                                                                                                                                 |

Set per gateway: the default TTL and the maximum entries of the exact tier, and the semantic tier's backend and vector dimensions.

A `memory` backend is limited by entries (`cache.max_entries`, default 10,000) and by memory (`cache.max_size_bytes`), and removes the least recently used replies until both fit. The default is a quarter of the Go memory limit and at least 64 MiB. `docker-compose.yml` and the Helm chart set that limit to 768 MiB, so each cache there keeps up to 192 MiB of replies. Where `GOMEMLIMIT` is not set, the gateway takes 80% of its container's memory at start: 410 MiB of replies for a 2 GiB container. A reply larger than the limit is served but not stored. A negative value turns the limit off. The value is in bytes, and the gateway warns at start about one below 1 MiB. The semantic `memory` backend has its own limit with the same default (`cache.semantic.max_size_bytes`), and the two add up. In a container under 1 GiB with both caches on, set both limits lower than the default. The environment variables `AGENTCC_CACHE_MAX_SIZE_BYTES` and `AGENTCC_CACHE_SEMANTIC_MAX_SIZE_BYTES` override the config file. An organization's own `cache.max_entries` is not applied.

#### Edge caching and edge workers

CDN edge caching is enabled when both `cache.edge.enabled: true` is configured on the gateway and per-organization caching (`cache.enabled: true`) is active for the caller's organization. When eligible, non-streaming synchronous responses emit `Cache-Control: public, max-age=<ttl>`, `Vary: Authorization, x-api-key, x-goog-api-key`, and a derived `ETag`.

Operators using the built-in edge worker script (`GET /-/admin/edge/config`) deploy a worker that:

- keys cached entries by HTTP method, path, query string, caller credential headers (`Authorization`, `x-api-key`, `x-goog-api-key`), `x-agentcc-cache-namespace`, `x-agentcc-metadata`, `x-agentcc-provider-lock`, `x-guardrail-policy`, `x-agentcc-async`, `anthropic-version`, `x-agentcc-provider-key`, and request body;
- attaches `x-agentcc-edge-worker-version: 2` to upstream requests;
- revalidates cached entries against the gateway with `If-None-Match` and serves an edge hit only after the gateway answers `304 Not Modified` with a matching `ETag`;
- stores only `200` responses the gateway marks `Cache-Control: public` with an `ETag` and that the gateway's response cache handled (`x-agentcc-cache` is `miss`, `hit_exact` or `hit_semantic`);
- leaves asynchronous (`x-agentcc-async: true`) and streaming requests out of edge caching, omits edge cache headers on error responses, and uses current revalidation response headers rather than replaying prior miss cost or rate-limit values.

Conditional `304 Not Modified` revalidation is supported on non-streaming synchronous requests to `POST /v1/chat/completions`, `POST /v1/completions` (a native request that sets `echo` or `best_of`, or sends a list of prompts, bypasses the cache), translated `POST /v1/messages`, and translated `POST /v1beta/models/{model}:generateContent` and `POST /v1beta/models/{provider}/{model}:generateContent`.

**Upgrading deployed edge workers:** after upgrading the gateway, regenerate the edge worker script via `GET /-/admin/edge/config` and redeploy it. Requests arriving without the current `x-agentcc-edge-worker-version` header are served as regular responses rather than edge revalidations.

### 🧩 Internal packages

Each is its own Go package under [`internal/`](./internal/).

<table>
<tr>
<th>Group</th>
<th>Packages</th>
</tr>
<tr>
<td><b>Request path</b></td>
<td><code>server</code> (with its router) · <code>middleware</code> · <code>pipeline</code> · <code>routing</code> · <code>streaming</code> · <code>translation</code></td>
</tr>
<tr>
<td><b>Providers</b></td>
<td><code>providers/{openai,anthropic,azure,bedrock,cohere,gemini,gauth}</code> · <code>anthropicfmt</code> · <code>genaifmt</code></td>
</tr>
<tr>
<td><b>Safety</b></td>
<td><code>guardrails/*</code> · <code>privacy</code> · <code>secrets</code></td>
</tr>
<tr>
<td><b>Governance</b></td>
<td><code>auth</code> · <code>rbac</code> · <code>tenant</code> · <code>budget</code> · <code>rotation</code> (key rotation)</td>
</tr>
<tr>
<td><b>Caching &amp; state</b></td>
<td><code>cache</code> · <code>redisstate</code> · <code>modeldb</code> (LiteLLM pricing) · <code>tokenizer</code></td>
</tr>
<tr>
<td><b>Async &amp; jobs</b></td>
<td><code>async</code> · <code>batch</code> · <code>scheduled</code> (its routes answer 501 on this release)</td>
</tr>
<tr>
<td><b>Modern protocols</b></td>
<td><code>mcp</code> · <code>a2a</code> · <code>realtime</code> · <code>responses</code> · <code>files</code> · <a href="#-video-generation"><code>video</code></a> (off by default; the realtime route answers 501 on this release)</td>
</tr>
<tr>
<td><b>Deployment</b></td>
<td><code>cluster</code> (this node's registry entry) · <code>edge</code> (edge mode) · <code>config</code></td>
</tr>
<tr>
<td><b>Observability</b></td>
<td><code>metrics</code> · <code>otel</code> · <code>audit</code> · <code>alerting</code></td>
</tr>
<tr>
<td><b>Plugins</b></td>
<td><code>plugins/*</code> (pipeline plugins — see table above)</td>
</tr>
</table>

### 🔐 Governance & access control

| Capability                        | How it works                                                                                                                                                                                                                                                                                                  | Granularity                           |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------- |
| **Virtual keys**                  | Gateway-issued keys abstract real provider keys; rotate upstream without app changes                                                                                                                                                                                                                          | tenant · user · team                  |
| **Key rotation**                  | Without a restart: rotate → promote (validated with one upstream call) via <code>/-/admin/providers/{id}/rotate</code>; rollback cancels a pending rotation; update the deployment config with the new key before the next restart or rollout                                                                 | per provider                          |
| **Key-scoped model ACL**          | <code>models: [...]</code> / <code>providers: [...]</code> on each key — requests outside the list rejected at the handler                                                                                                                                                                                    | key                                   |
| **Budgets**                       | Dollar caps per period (daily, weekly, monthly or total) with per-model caps, enforced in the `budget` plugin; past a cap a budget blocks (429 `insufficient_quota`, "Budget exceeded", no `Retry-After`), throttles to `throttle_rpm` requests a minute (429 `budget_throttled` with `Retry-After`) or warns | org · team · user · key · tag · model |
| **Credits ledger**                | Managed keys charge against a prepaid ledger; switched off in this release (no shipped config marks a provider managed)                                                                                                                                                                                       | key                                   |
| **Rate limits**                   | The `ratelimit` plugin shares RPM and organization TPM counters through Redis (`redis.enabled`); a config-file key's own `rate_limit_tpm` stays replica-local even with Redis (details below)                                                                                                                 | key · organization · model · user     |
| **Quotas**                        | An organization's monthly gateway-request limit, and a pause, in the `quota` plugin (needs Redis); requests that are still running count towards the pause                                                                                                                                                    | organization                          |
| **IP allowlist**                  | CIDR ranges, checked at the key gate on every route and in the `ipacl` plugin; the client IP is the TCP peer unless `server.trusted_proxies` names the proxies in front, and an organization's list applies wherever org configs arrive, checked against that same client IP                                  | key · tenant                          |
| **RBAC**                          | Roles with permissions on models, providers and guardrail overrides; teams with model lists; set in the gateway's config file only (an org config has no `rbac` section)                                                                                                                                      | gateway                               |
| **Tool-call governance**          | `allowed_tools` / `denied_tools` per key, enforced for MCP + function calling; on MCP, each organization's own servers, and a virtual server's access rules by key, agent and user                                                                                                                            | key · org · agent · user              |
| **Audit log**                     | JSON-lines events on stdout (`audit.enabled`): request start and end, budget checks, guardrail triggers; ship them with your log collector                                                                                                                                                                    | node                                  |
| **Multi-tenant isolation**        | Separate rate-limit counters and response-cache keys per organization, whose keys use its own providers; the latency and error ranking of model `auto` is gateway-wide (release notes, Known limits), and traffic mirroring never copies an organization key's request                                        | tenant                                |
| **SSO** (via Future AGI platform) | SAML 2.0 + OIDC                                                                                                                                                                                                                                                                                               | org                                   |

With Redis available, replicas share the key RPM counter (`auth.keys[].rate_limit_rpm`, falling back to the org's `per_key_rpm` or the gateway's `rate_limiting.global_rpm`) and the org's `global_rpm`, `per_key_rpm`, `per_model_rpm`, `per_user_rpm`, `global_tpm` and `per_key_tpm` counters. Without Redis, each replica counts on its own. A config-file key's own `auth.keys[].rate_limit_tpm` is always replica-local: with N replicas it can use up to N times that limit, and one request can take its counter past the limit before the next request is refused. This is distinct from the org's shared `per_key_tpm` (release notes, Known limits).

The gateway's `rate_limiting.fair_share_rpm` is its requests per minute, all organizations together, shared among the organizations sending requests so that one organization's burst cannot starve another: each organization that sent a request in the minute has an equal share, an organization under its share is admitted however much the others have used, and one at or past it only while some of `fair_share_rpm` is left (429 `rate_limit_error` with `param` `rate_limiting.fair_share_rpm` and `Retry-After`). It applies only with `rate_limiting.enabled` on, is counted on each replica, never through Redis, and is off at 0.

An organization's settings saved in the console are pushed to one gateway replica, which applies them at once. Additive or relaxing changes reach every other replica within the control-plane sync interval (`control_plane.sync_interval`: 60 s by default in `docker-compose.yml` and Helm; at the gateway's own default of 0 there is no periodic sync, and the other replicas keep the old settings until they restart). That restrictive changes reach every replica at once is pending and is not true of this release: until then a restrictive change also reaches the other replicas only within the sync interval. Key revocations are separate: they reach every replica that shares the gateway's Redis at once (see the release notes).

On the OpenAI-compatible chat API, a blocking budget refusal is HTTP 429 with an `error` object whose `type` is `insufficient_quota` (the type OpenAI uses for quota exhaustion). Its `code` is `org_budget_exceeded` for an organization's budget (including hosted org budgets), or `budget_exceeded` for the gateway's config-file budget tracker; `message` reads "Budget exceeded for <scope>. Raise the limit in Gateway > Budgets or wait for the period to reset. <detail>" (a total budget never resets, so its message reads "...Raise the limit in Gateway > Budgets; this budget never resets. <detail>"). The same `error` object also carries `cause` (one sentence: what was refused and why), `next` (one sentence: wait for the reset, or ask an Owner or Admin to raise the budget) and `refusal`: `{"kind": "limit", "code": "GATEWAY_BUDGET_EXHAUSTED", "retryable": true, "resets_at": "<RFC 3339 UTC>"}`, where `retryable` is false for a total budget, which never resets, and `resets_at` is left out when the reset time is unknown. A budget block sends no `Retry-After`. A provider's own 429 never carries `refusal`. On `/v1/messages` and its stream error events the same refusal is also 429 with `type` `insufficient_quota`. SDK clients must treat the codes `budget_exceeded` and `org_budget_exceeded` (type `insufficient_quota`) as not retryable by backoff: retrying cannot succeed until the limit is raised or the period resets. Rate limits are unchanged (429 `rate_limit_error` with `Retry-After`), and so is the throttle: `budget_throttled` is 429 `rate_limit_error` with `Retry-After`. A budget with money left can also answer `budget_throttled` for a moment: the calls in flight hold their estimated cost, and one more would go past the limit. The message says so, and a retry succeeds once those calls end. Budgets held because budget state is unavailable answer 503 `budget_state_unavailable`. These are not the 402 credit or agent-run-budget errors.

#### Budget spend seed runbook

On start a gateway with a control plane reads the spend each organization recorded this period (`GET /agentcc/spend-summary/`) and seeds its budget counters from it. It reads each period that a budget uses, side by side and each with its own retries, so a period that cannot be read delays no other. The default period is always read: `budgets.default_period`, or monthly when the node has no budgets of its own. Until the read of a period succeeds every blocking budget level that counts over it (org, team, user, key, tag, and the node's own `budgets:`) answers 503 `budget_state_unavailable` with the reason `spend_not_read`: it fails closed instead of counting from zero, also when Redis still has its counter, and a call with no blocking budget is served as usual. The seed retries with backoff (capped at 30 s) and never gives up.

The gateway also reads the spend of one organization alone, when its budget settings arrive or change. That ends the hold of this organization's budgets of that period. The node's own budgets count every organization, so they wait for the read of all.

A period can hold more requests than the control plane adds up in the 30 s of one answer. The gateway then reads it in pieces and adds them up: a total by month, a month or a week by day, a day by hour, and by shorter ones where such a piece is too long too. Each piece has 30 s of its own and one attempt has 10 minutes. The next attempt goes on from the last finished piece, so a long period takes some minutes and then ends. Only the requests of the last hours are read anew by each attempt (the longest a request may run plus one hour, or as far back as the oldest request log that waits in Redis), as some of them may not be recorded yet. A log that arrives later than that is missed until the next restart. Request logs that wait in Redis are sent when the attempt has ended, those of new calls as always. The log says `the period is too long for one answer; reading it in pieces`, and after an attempt that did not finish, `read_until`. This needs a control plane as new as the gateway: an older one is asked for the whole period each time, and the log says that it has to be updated.

The control plane's answer splits an organization's spend by key, user and model, not by team or tag. A team or tag budget is held like the others, but its count is not restored from the control plane: without Redis it starts from zero after a restart.

While the seed fails:

- the log carries an INFO `spend seed started (attempt N)` as each attempt starts, and an ERROR `spend seed failed: <reason>` at the first failure and every 5 minutes while the budgets are held, counted from the start, so at least every 10 minutes even while one attempt runs long (`summary not read yet` while the first attempt has not finished), where `<reason>` is `summary timeout` (the attempt took over 10 minutes, or one hour of the period over 30 s; with a control plane that is older than the gateway, the whole period over 30 s), `summary too large` (one response over 10 MiB: a control plane that does not page the summary), `control-plane auth refused` (401/403: check `control_plane.admin_token`), `control plane unreachable`, `summary of another period` (the answer is for the day, week or month before: it ended during the read), `request logs being delivered` (logs that waited in Redis were delivered during every read of the attempt, so it is not known which of them the answer counts; gateways of this version pause that for a read, older ones on the same Redis do not) or `bad response`. A period that only budgets which warn or throttle use, or organizations with `budgets.fail_mode: open`, holds no call: its failures are INFO lines, and nothing below reports a hold for it;
- `/-/metrics` counts `agentcc_budget_spend_seed_failures_total{reason="..."}` (the reason with `_` for spaces and hyphens) and `agentcc_budget_held_seconds` grows; alert on `agentcc_budget_held_seconds > 300`. After the seed, `agentcc_budget_late_held_orgs` counts the orgs still held because their config arrived after the summary was read (each is seeded when its config arrives; one without a config is released once the full list of configs is loaded, and after 2 minutes at the least); alert if it stays above 0 for more than 5 minutes;
- `/readyz` stays 200 and adds `"budgets_held": true` and `"budgets": "budgets held: spend seed failing: <reason>"` (`"budgets held: spend seed pending"` before the first failure; when only some periods are held the reason names them, as in `summary timeout (daily budgets)`), on every ready answer, including the one behind a pre-733 control plane; once the seed succeeds it reports `"budgets_held": false` and drops `budgets`. A gateway that does not seed budget spend (no control plane, or no budget plugin) reports neither field. The admin `/-/health` adds `budgets_held` and the same `budgets` line. `/livez` and `/healthz` are unchanged.

Why `/readyz` stays 200 while the budgets are held: the hold is not a reason to take a replica out of service. Every blocking budget already refuses on its own (503 `budget_state_unavailable`, never an admit against a counter that starts from zero), calls held to no blocking budget are served normally, and every replica that shares one control plane holds at the same moment (an upgrade, a control-plane outage), so a 503 from `/readyz` would remove them all from the load balancer at once and turn a billing hold into a full outage. Alert on the metric and the `budgets_held` field instead of on readiness.

To recover, fix the cause, then run the seed at once instead of waiting for the next retry: `curl -X POST -H "Authorization: Bearer $AGENTCC_ADMIN_TOKEN" http://<gateway>/-/admin/budgets/reseed` on each replica that reports the hold (202 `reseed_started`; 200 `not_held` when nothing is held). The hold lifts only when the summary has been read; a re-seed that fails again keeps it and logs why. The gateway reads the summary in pages (`page_size`, then `cursor` while the answer's `result.next_cursor` is not empty), so an install whose summary is over 10 MiB needs a control plane that pages it. A control plane that does not page and rejects `page_size` (400, as after a control-plane rollback) gets the unpaged request instead: the gateway logs one WARN `spend summary: control plane does not page (400 to page_size); using the unpaged summary until restart` and asks unpaged until it restarts. Any other refusal (401/403, 5xx, a timeout, a 400 to a later page) is not retried unpaged.

#### Size limit of the organizations' settings

One load of the organizations' settings may read `control_plane.org_sync_max_bytes` (`AGENTCC_ORG_SYNC_MAX_BYTES`; 500 MiB by default, also at 0 or less), all organizations together. Above it the gateway logs the ERROR `the org configs are too large to load` and keeps the settings it has; one that has just started answers 503 on `/readyz` with `waiting for the first org config load from the control plane`. A WARN line comes first, at 100 MiB. A load needs several times its size in memory, so raise the gateway's memory with the limit.

### 📡 Observability

For self-hosted Prometheus scraping, set `prometheus.enabled: true`. Send a GET request to `/-/metrics` or the configured `prometheus.path` on the admin listener (the main port unless `admin.listen_addr` is set). Keep the path outside `/v1`, where API key checks also apply. The hosted gateway exposes no Prometheus scrape endpoint.

Give the scraper its own random token (for example, generate one with `openssl rand -hex 32`). Set it on the gateway as `AGENTCC_METRICS_TOKEN` or `prometheus.token` and have the scraper send `Authorization: Bearer <token>`. This credential grants access only to the scrape endpoint, even on a standalone gateway without admin credentials. Never reuse an admin token or API key. The environment variable overrides the file setting, and an empty value clears it. The current admin token and its previous value during rotation still work. Without either credential the endpoint returns HTTP 401.

Duration is measured in milliseconds, and cost counters in microdollars. The gateway exports metrics only through the Prometheus endpoint. The OTel exporter sends spans only.

| Signal             | Emitted as                                                                                                                                                                                                                                                                                                                            | Default exporter                              | Cardinality safe                |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------- | ------------------------------- |
| Request duration   | `agentcc_request_duration_ms` histogram                                                                                                                                                                                                                                                                                               | Prometheus                                    | yes (bounded labels)            |
| Request counter    | `agentcc_requests_total{model,provider,status,status_code,status_class}`: `status_code` is the HTTP status the client got (`200`, `403`, `429`, `502`, ...), `status_class` its class (`2xx`, `4xx`, `5xx`); `status` is `error` for a failed request, a timeout included                                                             | Prometheus                                    | yes (one value per HTTP status) |
| Error counter      | `agentcc_errors_total{model,provider,status_code,status_class}`                                                                                                                                                                                                                                                                       | Prometheus                                    | yes                             |
| Rejected requests  | `agentcc_rejected_requests_total{reason,status_code,status_class}`: requests refused before the pipeline ran; `reason` is `key_gate` (no or unknown key, IP ACL, key scope), `access_group` or `route`. They count in the two counters above too, with an empty `model` and `provider` when the refusal came before the body was read | Prometheus                                    | yes (fixed reasons)             |
| Control-plane sync | `agentcc_control_plane_sync_failures_total{kind=orgs\|keys}`, `agentcc_control_plane_sync_last_success_timestamp_seconds{kind}` (0 until the first good sync); alert on `time() - agentcc_control_plane_sync_last_success_timestamp_seconds`                                                                                          | Prometheus (with a control plane)             | yes                             |
| Streams            | `agentcc_streams_waiting`, `agentcc_stream_turns_total{kind=open\|held\|overdue\|ended}`: streams take turns to relay, and `kind` says why it was the turn of one                                                                                                                                                                     | Prometheus                                    | yes                             |
| Token usage        | `agentcc_tokens_input_total{model,provider}`, `agentcc_tokens_output_total{model,provider}`                                                                                                                                                                                                                                           | Prometheus                                    | yes                             |
| Cost               | `agentcc_cost_microdollars_total{model,provider}`                                                                                                                                                                                                                                                                                     | Prometheus                                    | yes                             |
| Cache hit/miss     | `agentcc_cache_hits_total{type=exact\|semantic}`, `agentcc_cache_misses_total`                                                                                                                                                                                                                                                        | Prometheus                                    | yes                             |
| Uptime             | `agentcc_uptime_seconds`                                                                                                                                                                                                                                                                                                              | Prometheus                                    | yes                             |
| Distributed traces | OpenTelemetry spans (W3C Trace Context propagated): a SERVER span per request with `http.response.status_code` and `agentcc.cache_hit`, named `{operation} {model}` (`chat gpt-4o`), and a CLIENT span per provider attempt; refused requests get a span too                                                                          | OTLP over HTTP (`http/protobuf`)              | via OTel collector              |
| Access logs        | Structured JSON with request ID + redaction. The per-request `request.trace` line logs at INFO for a success, WARN for a 4xx (499 client cancelled included) and ERROR for a 5xx or a timeout                                                                                                                                         | stdout (ship it with your log collector)      |                                 |
| Audit events       | JSON lines: request, budget, guardrail                                                                                                                                                                                                                                                                                                | stdout (to a SIEM through your log collector) |                                 |
| Response headers   | `x-agentcc-request-id` · `x-agentcc-trace-id` · `x-agentcc-latency-ms` (every response) · `x-agentcc-provider` · `x-agentcc-cost` · `x-agentcc-cache`                                                                                                                                                                                 | HTTP                                          | per-request                     |

### 🧠 Routing and resiliency

The gateway's own routing is set in its config file (`routing`). For an organization's API keys, the organization's strategy, retry, provider failover, circuit breakers and model map run over the organization's own providers only, with circuit breakers of its own, and never reach the gateway's own providers or keys. Its model fallback chains do too, with one exception: where the gateway offers Future AGI credits and the organization turned them on, a chain's next model can be one the gateway serves on Future AGI credits, billed to the organization's credits. No hop moves a request between the organization's own keys and Future AGI credits: a request stays in the billing mode it started in, and a hop that would change it is skipped, unless the gateway's operator sets `managed.mixed_billing_chains: true` (off by default).

| Mechanism            | Setting (file under [`internal/routing/`](./internal/routing/))        | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| -------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Round-robin**      | `default_strategy: round-robin`, the default (`roundrobin.go`)         | Cycles through a model's targets in turn                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| **Weighted**         | `default_strategy: weighted` (`weighted.go`)                           | Picks targets in proportion to their `weight`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| **Least latency**    | `default_strategy: least-latency` (`latency.go`)                       | Picks the target with the lowest moving-average (EWMA) latency                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **Cost-optimized**   | `default_strategy: cost-optimized` (`costopt.go`)                      | Picks the target that serves the model cheapest                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Adaptive**         | `default_strategy: adaptive` (`adaptive.go`)                           | Picks the target with the best recent latency, with a penalty for errors (`routing.adaptive`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| **Fastest (race)**   | `default_strategy: fastest`, `routing.fastest`                         | Accepted, and runs as round-robin: no request is sent to several providers at once                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Complexity-based** | `routing.complexity` (`complexity.go`)                                 | Scores the prompt and sends it to the model of its tier                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| **Conditional**      | `routing.conditional_routes` (`conditional.go`)                        | Rule-based routing on request fields; the first matching route in priority order picks the provider (equal priorities run in no set order). Write the operators (`$eq`, `$regex`, `$and`, ...) as documented: the loader keeps them as written and refuses a condition whose op is empty or unknown, or that holds field or op beside `$and`/`$or`/`$not` (a bare `$name` that is not one of the operators or `$and`, `$or`, `$not` is an environment variable and expands first); the start stops on, and `/-/reload` changes nothing for, any route list the router refuses. An organization's `conditional_routes` are stored but not applied |
| **Provider lock**    | `x-agentcc-provider-lock`, `routing.provider_lock` (`providerlock.go`) | Sends a request to one provider the key may use. If that call fails, a model fallback chain can still serve it from another provider the key may use; for keys that use the gateway's own providers, where provider failover is turned on, the failover chooses among the gateway's providers and does not read the lock.                                                                                                                                                                                                                                                                                                                        |
| **Access groups**    | `routing.access_groups` (`accessgroups.go`)                            | Limits the models the keys of a group may call, with aliases; set in the config file only (an org config's `routing.access_groups` is refused)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **Mirror (shadow)**  | `routing.mirror` (`mirror.go`)                                         | Copies matching successful non-streaming requests to a second model, without changing the answer. Set in the config file only (an org config's `routing.mirror` is refused). It copies only the operator's own traffic (internal keys and license-authorized requests), unbilled, on the gateway's own provider credentials: never a request made with an organization's key, and never to a managed provider (config load refuses such a rule). Results are kept for `/-/shadow/stats` only with `capture_results: true`                                                                                                                        |
| **Model fallback**   | `routing.model_fallbacks` (`modelfallback.go`)                         | `gpt-4o → claude-sonnet → gemini` cascades on error/timeout; an organization's chains run unless it sets `fallback_enabled: false`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Failover**         | `routing.failover` (`failover.go`)                                     | Tries the next provider when one fails                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **Circuit breaker**  | `routing.circuit_breaker` (`circuitbreaker.go`)                        | Opens after `failure_threshold` failures; after `cooldown` a half-open probe decides whether it closes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **Retry**            | `routing.retry` (`retry.go`)                                           | Retries on the same provider with exponential backoff and jitter                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Health monitor**   | (`healthmonitor.go`)                                                   | Tracks each provider's successes and errors (`/-/health/providers`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |

### Provider locks and request metadata

Provider locking is off by default. Enable `routing.provider_lock.enabled`
in the gateway configuration. Organization routing settings cannot enable
provider locking when it is disabled globally. For chat completions
and decisions routed through the registry or an organization's providers,
select a provider ID with the `x-agentcc-provider-lock` header or the
`provider_lock` metadata field. The dedicated header takes precedence.
When locking is disabled, a lock request returns HTTP 400 with code
`provider_lock_disabled` before contacting a provider. Without a requested
lock, normal routing applies.

A nonempty organization `allowed_providers` list narrows the global
provider-lock allow list for that organization (targets must satisfy both the
global allow list, when configured, and any nonempty organization allow list).
Organization `allowed_providers` and `deny_providers` apply only when the
organization's `provider_lock.enabled` is true. When they, or the organization's
data policy, refuse one provider of a model, the call goes to another that lists it and that the rules allow.
These two rules hold on chat completions and Messages. With the organization's
`routing.provider_rules_all_endpoints: true` they hold on every call that reaches a provider.
Global and organization `deny_providers` entries and existing provider eligibility checks still apply.
An accepted chat lock identifies its provider in `x-agentcc-provider-locked`.

Send custom request dimensions in the `x-agentcc-metadata` JSON header or
the chat request's `metadata` object. The header wins for duplicate keys.
The gateway reserves names beginning with `license_`, `inspection_` and
`edge_cache`, case-insensitively. It ignores caller dimensions with those
prefixes, including `license_tier` and `edge_cache_opt_in`.

With `require_opt_in` enabled, public edge caching and conditional edge
cache responses (HTTP 304) are disabled. The gateway currently supplies
no server-side opt-in.

### 🔄 Format translation — cross-provider round-trip

Call the gateway in one format, route to a different upstream. Translator packages live under [`internal/translation/`](./internal/translation/):

| Translator              | Covers                                                                                               |
| ----------------------- | ---------------------------------------------------------------------------------------------------- |
| `translation/anthropic` | OpenAI ↔ Anthropic — `cache_control` blocks, tool_use / tool_result blocks, `finish_reason` mapping |
| `translation/gemini`    | OpenAI ↔ Gemini — multi-part content, `finish_reason` mapping                                       |

Azure OpenAI, Bedrock, Cohere, TwelveLabs, and Vertex AI are handled as **native provider packages** (not translators) — the gateway speaks each one directly via its package under [`internal/providers/`](./internal/providers/), preserving SigV4 signing, Azure deployment-name routing, TwelveLabs video-understanding/embedding calls, and similar provider-specifics.

The TwelveLabs package (`api_format: "twelvelabs"`) is opt-in and brings **video models** under the same OpenAI-compatible surfaces: **Pegasus** answers questions about a video (passed as a public URL or asset id) through `/v1/chat/completions`, and **Marengo** serves 512-dim embeddings for text input through `/v1/embeddings`, in the same space as Marengo's video embeddings. See [`config.example.yaml`](./config.example.yaml) for setup; API keys come from [twelvelabs.io](https://twelvelabs.io).

### 🔒 Secrets resolution

A provider's `api_key` can name a secret in a vault instead of holding it, as a URI the gateway resolves at start-up (the `secrets` section configures each backend). Resolver implementations live under [`internal/secrets/`](./internal/secrets/):

| Backend                 | URI scheme    | File               |
| ----------------------- | ------------- | ------------------ |
| AWS Secrets Manager     | `aws-sm://`   | `secrets/aws.go`   |
| Azure Key Vault         | `azure-kv://` | `secrets/azure.go` |
| GCP Secret Manager      | `gcp-sm://`   | `secrets/gcp.go`   |
| HashiCorp Vault (KV v2) | `vault://`    | `secrets/vault.go` |

Any value in the config file can also read an environment variable with `${VAR}`.

Combines with provider-key rotation (`POST /-/admin/providers/{id}/rotate` · `/promote` · `/rollback`): the rotation lives until restart, so update the deployment config with the new key before the next restart or rollout.

### ✨ Other notable capabilities

| Capability                               | Detail                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Upstream header scrubbing**            | Strips provider-identifying headers before returning to client — for OpenAI, strips `openai-organization`, `openai-processing-ms`, `openai-version`, `x-request-id` ([`providers/openai/openai.go`](./internal/providers/openai/openai.go))                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| **Anthropic prompt-caching passthrough** | `cache_control` blocks preserved in the OpenAI ↔ Anthropic translator ([`translation/anthropic/types.go`](./internal/translation/anthropic/types.go))                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| **Token estimate**                       | `/v1/count_tokens` estimates tokens with a heuristic ([`internal/tokenizer/`](./internal/tokenizer/))                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| **Config reload**                        | `POST /-/reload` re-reads the config file's routing (strategy, targets, fallbacks, retry, failover, circuit breakers, mirror) and model database overrides; providers, keys and the rest are read at start-up                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **Cost tracking**                        | Uses the LiteLLM pricing DB bundled with the gateway; emits `agentcc_cost_microdollars_total`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **Provider-reported cost**               | For OpenRouter, Perplexity and xAI at their official hosts, records the cost the vendor states in its response (`usage.cost`, `usage.cost.total_cost`, `usage.cost_in_usd_ticks`) instead of the catalogue estimate, on chat, Responses, Messages and completions, streamed or not. Org custom pricing still wins; `ignore_provider_cost: true` on a provider turns it off. Each priced row's metadata says `cost_source`: `org_custom`, `provider_reported`, `catalogue` or `unpriced`. A `provider_reported` row also carries `cost_reported_unit` (`openrouter_credits`, `usd` or `usd_ticks`), `cost_catalogue` (what the catalogue would have charged), `cost_is_byok` (`true` on an OpenRouter BYOK call) and `cost_reported_zero` (`true` when the vendor stated 0 for tokens the catalogue prices above 0; the 0 is recorded). Callers cannot set these keys. Trust rule and switch: `config.example.yaml` |
| **Per-tenant spend sync**                | [`internal/tenant/spend_sync.go`](./internal/tenant/spend_sync.go)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Node registry**                        | `GET /-/cluster/nodes` lists the node that answers ([`internal/cluster/`](./internal/cluster/)); membership is per node                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| **Edge worker**                          | With `edge.enabled`, `GET /-/admin/edge/config` returns an edge worker script (routing to the nearest region, weighted balancing across regions, edge caching) built from the `edge` config ([`internal/edge/`](./internal/edge/))                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Privacy redactor**                     | Logs/traces redaction, separate from the PII guardrail ([`internal/privacy/redactor.go`](./internal/privacy/redactor.go))                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| **Streaming**                            | SSE; plugins can run at boundaries ([`internal/streaming/`](./internal/streaming/)). The realtime WebSocket relay answers 501 on this release                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **Traffic mirroring**                    | Self-hosted, operator traffic only: the config file's `routing.mirror` copies matching requests made with internal keys or license authorization to a second model, never an organization key's request and never to a managed provider; with `capture_results` the results are at `/-/shadow/stats` ([`routing/mirror.go`](./internal/routing/mirror.go))                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| **AgentCard**                            | `/.well-known/agent.json` exposed for A2A discovery                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| **W3C Trace Context**                    | `traceparent` / `tracestate` handled via the [`otel`](./internal/otel/) subsystem                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Webhooks**                             | The platform delivers `request.completed`, `error.occurred`, `guardrail.triggered` and `budget.exceeded` (once per budget level per period, or, when the gateway names no level, once per error code per UTC day) from the request log, signed with the webhook's secret, retried every 30 s with a doubling backoff; email alerts add error-rate, p95-latency and spend thresholds checked every minute (SMTP relay credentials are encrypted at rest and sent over STARTTLS by default when `use_tls` is true; disabling `use_tls` transmits SMTP credentials in cleartext and only public SMTP relay hosts are permitted); a webhook or email alert can be filtered by API key, `x-agentcc-metadata` (application, service, ...) and status class, and each delivery names the key, application and service (docs/gateway/notification-routing.md)                                                              |
| **Structured errors**                    | OpenAI-compatible `{error: {message, type, code, param}}` shape                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

### 🖥️ Deployment surface

| Target                         | Single-binary |                    Size |         HA          | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------------------ | :-----------: | ----------------------: | :-----------------: | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 🐳 Docker                      |      ✅       |           30.8 MB image |          —          | `futureagi/agentcc-gateway:vX.Y.Z` on Docker Hub, one tag per release (also `vX.Y`; `latest` stays on v1.68; [all tags](https://hub.docker.com/r/futureagi/agentcc-gateway/tags)); mount a config at `/app/config.yaml`                                                                                                                                                                                                                                                                                                                                                  |
| ☸️ Kubernetes (Helm)           |      ✅       |                       — | ✅ replicas + Redis | HPA-ready, rolling upgrades, PDBs, liveness/readiness probes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| ⚡ Bare metal                  |      ✅       |          28.6 MB binary |         ✅          | single binary + YAML config                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ☁️ AWS                         |      ✅       |                       — |         ✅          | Fargate · EKS · EC2; SigV4 native for Bedrock                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ☁️ GCP                         |      ✅       |                       — |         ✅          | Cloud Run · GKE; Vertex auth native                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ☁️ Azure                       |      ✅       |                       — |         ✅          | ACI · AKS; Azure OpenAI native auth                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| 🌊 Edge worker                 |      ✅       | the image or the binary |         ✅          | Built-in <code>edge</code> subsystem — generates an edge worker script for the regions you list                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| 🔒 On-prem, restricted network |      ✅       | the image or the binary |         ✅          | Calls only what its config names: your providers (at start, the model list of one whose `models` it does not list), and when set, the control plane, Redis, the OTel collector, a secret store, cache backends, guardrail services, webhooks and alert channels, MCP servers and A2A agents. For a provider marked `managed: true`, it re-reads that provider's model catalogue every 6 h (`managed.catalog_refresh`) and, for an OpenRouter catalogue, its models' endpoints every 6 h (`catalog.endpoints_refresh`); `0` turns each off and keeps the bundled snapshot |

Historical v2 input measurement (not a measurement of the composed 7C candidate):

Sizes of this release's code on linux/amd64, measured 2026-10-24 by the release gate on a Google Cloud n2d-standard-8 VM. The image built from [`Dockerfile`](./Dockerfile) (`docker build -f agentcc-gateway/Dockerfile agentcc-gateway`) is 30,817,763 bytes uncompressed (`docker image inspect --format '{{.Size}}'`). Compressed, as a registry stores its layers after a push (what `docker pull` downloads, and what the CI size budget in [`image_size_budget.json`](../scripts/image_size_budget.json) checks), it is 10.0 MB on linux/amd64 and 8.9 MB on linux/arm64. Its `/app/agentcc-gateway` is 28,594,338 bytes, compiled with go.mod's toolchain (go1.26.10, which the Dockerfile sets as `GOTOOLCHAIN`), and byte-identical to the release binary that [`scripts/release/build-reproducible.sh`](./scripts/release/build-reproducible.sh) builds with `GOOS=linux GOARCH=amd64` and the same Go. On linux/arm64 the release binary is 26,542,242 bytes, and the image (`docker buildx build --platform linux/arm64`) is 28,753,379 bytes, its binary byte-identical to that release binary.

Historical MCP input measurement (not a measurement of the composed 7C candidate):

Sizes of this release's code on linux/amd64, measured 2026-10-25 by the release gate on a Google Cloud n2d-standard-8 VM. The image built from [`Dockerfile`](./Dockerfile) (`docker build -f agentcc-gateway/Dockerfile agentcc-gateway`) is 32,677,347 bytes uncompressed (`docker image inspect --format '{{.Size}}'`). Compressed, as a registry stores its layers after a push (what `docker pull` downloads, and what the CI size budget in [`image_size_budget.json`](../scripts/image_size_budget.json) checks), it is 10.6 MB on linux/amd64 and 9.5 MB on linux/arm64. Its `/app/agentcc-gateway` is 30,453,922 bytes, compiled with go.mod's toolchain (go1.26.10, which the Dockerfile sets as `GOTOOLCHAIN`), and byte-identical to the release binary that [`scripts/release/build-reproducible.sh`](./scripts/release/build-reproducible.sh) builds with `GOOS=linux GOARCH=amd64` and the same Go. On linux/arm64 the release binary is 28,180,642 bytes, and the image (`docker buildx build --platform linux/arm64`) is 30,391,779 bytes, its binary byte-identical to that release binary.

---

## 📦 Client SDKs

For caller routing, native Messages/Responses and audio examples, see the configuration and API examples below.

No migration required. An OpenAI client works with its base URL set to the gateway's `/v1`.

```python
# Python — use the OpenAI SDK unchanged
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8080/v1", api_key="sk-agentcc-...")
```

Or use the Agent Command Center clients, which add client-side retries, sessions and request metadata. Their base URL is the gateway's root, without `/v1`:

| Package           | Language   | Install                       |
| ----------------- | ---------- | ----------------------------- |
| `agentcc`         | Python     | `pip install agentcc`         |
| `@agentcc/client` | TypeScript | `npm install @agentcc/client` |

### 📨 Request and response headers

Request headers the gateway reads (all routes that read them; values over their bound are a 400, never cut):

| Header                                                            | Value                              | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ----------------------------------------------------------------- | ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `x-agentcc-trace-id`                                              | string                             | Trace id; echoed on the response. Generated when absent.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `x-agentcc-session-id`                                            | string, ≤ 255                      | Groups requests into a session (logged as `session_id`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `x-agentcc-session-name`                                          | string, ≤ 255                      | Logged as metadata `session_name`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `x-agentcc-session-path`                                          | string, ≤ 1,024                    | Logged as metadata `session_path`, e.g. `/search/rerank`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `x-agentcc-request-id`                                            | string, ≤ 255                      | Your own request id: logged as metadata `client_request_id` and echoed as `x-agentcc-client-request-id`. The response's `x-agentcc-request-id` is always the gateway's own id.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `x-agentcc-user-id`                                               | string                             | The end user (agent context).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `x-agentcc-metadata`                                              | JSON object                        | Your dimensions, logged and exported; gateway-owned keys (`org_id`, `key_*`, `cost`, `budget_*`, ...) are dropped. Limits: 64 names, 64 characters a name, 8 KiB a value.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `x-agentcc-property-<name>`                                       | string, ≤ 1,024                    | One dimension: `x-agentcc-property-env: prod` is `"env":"prod"` in `x-agentcc-metadata` (name lower-cased, ≤ 64 characters; the same blocklist). It wins over the same key in `x-agentcc-metadata`; `x-agentcc-request-id`, `-session-name` and `-session-path` win over a property of their key.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `x-agentcc-cache-ttl`, `-cache-namespace`, `-cache-force-refresh` | seconds / string / `true`          | Per-request cache controls.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `x-agentcc-provider-lock`                                         | provider id                        | Sends the request to that provider; only one the key may use. If that call fails, a model fallback chain can still serve it from another provider the key may use; where provider failover is turned on, the failover does not read the lock for keys that use the gateway's own providers.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `x-agentcc-complexity-override`                                   | tier                               | Picks the complexity tier.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `x-agentcc-timeout` / `x-agentcc-request-timeout`                 | Go duration / ms                   | Sets the request's timeout, held at `server.max_request_timeout`. It bounds the whole answer, also a streamed one.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `x-agentcc-max-attempts`, `-retry-delay-ms`, `-backoff`           | see release notes N3               | Tighten the org's retries for this request.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `X-Guardrail-Policy` (alias `x-agentcc-guardrail-policy`)         | `log-only`, `disabled` or `strict` | The guardrail mode for this request's config-file rules (`guardrails.rules`, and an organization's overrides of those rules); checks defined only in an organization's config do not read it. Where such rules exist, the key must allow overrides (`allow_policy_override`), else 403; with RBAC on, the key's role needs `guardrails:override`. It takes a mode, not policy ids. `X-Guardrail-Policy` wins when both are sent.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `x-agentcc-config`                                                | JSON object, ≤ 16 KiB              | Several of the headers above in one: each key is a header name without `x-agentcc-` (`{"cache-ttl":300,"request-timeout":5000,"property-env":"prod"}`). It also takes the SDK's GatewayConfig sections (`cache`, `retry`, `fallback`, `load_balance`, `guardrails`, `routing`, `mirror`, `timeout`), each a JSON object or null: `cache.ttl`, `cache.namespace` and `cache.force_refresh` are applied as the cache headers; the other sections and cache fields are not read and are named in `x-agentcc-config-ignored`. A string `timeout` is the `x-agentcc-timeout` duration; a numeric one is named, not applied. `cache-ttl` and `cache.ttl` take whole seconds (`300`, `300.0` or `3e2`) or a duration string (`"5m"`); a fraction is refused. A header sent on its own wins. An unknown key, a wrong type, two keys that set the same header, a duplicate key, more than 32 sections and cache fields to name, or a cache field name that is not 1 to 64 letters, digits, `_`, `-` or `.` is a 400 `invalid_agentcc_config` naming it. Each value is then checked as its header is. |

Response headers:

| Header                                                                                                | When                                                                                                                                                                                                                       |
| ----------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `x-agentcc-request-id`, `x-agentcc-trace-id`, `x-agentcc-latency-ms`                                  | Every response, errors included.                                                                                                                                                                                           |
| `x-agentcc-client-request-id`                                                                         | When the request sent `x-agentcc-request-id`.                                                                                                                                                                              |
| `x-agentcc-config-ignored`                                                                            | When `x-agentcc-config` held GatewayConfig sections or cache fields the gateway does not read: their names, sorted, comma-separated (`cache.strategy,fallback,retry`).                                                     |
| `x-agentcc-provider`, `x-agentcc-model-used`                                                          | When a provider served the response (not on an error the gateway answers itself; `x-agentcc-model-used` is not set on embeddings).                                                                                         |
| `x-agentcc-timeout-ms`                                                                                | When the route resolved a timeout for a provider call (not on `/v1/messages`). On a stream it bounds the wait for the first words and each silence, or the whole answer when the caller set the time.                      |
| `x-agentcc-cost`                                                                                      | When a provider response is priced; absent on a cache hit, which is not charged (not a header value of `0`).                                                                                                               |
| `x-agentcc-cache`                                                                                     | Cache outcome: `skip_org_disabled` when the request's org has not turned its cache on or it has no org config, `skip` on a `/v1/messages` or `generateContent` native pass-through. Streams bypass the cache.              |
| `x-agentcc-fallback-used`, `x-agentcc-routing-strategy`, `x-ratelimit-*-requests`                     | When they apply.                                                                                                                                                                                                           |
| `x-agentcc-guardrail-triggered: true`, `x-agentcc-guardrail-action`, `x-agentcc-guardrails-triggered` | When a guardrail check triggered without blocking: the action is `warn` if any check warned, else `log`; the second lists the checks, sorted, comma-separated. A block is a 403 with error type `guardrail_error` instead. |

Retry, failover and circuit-breaker status lists (`routing.retry.on_status_codes`, `routing.failover.on_status_codes`,
`routing.circuit_breaker.on_status_codes`) match the status the client gets (a provider's 5xx is answered as 502) or
the provider's own status, so `[503]` matches a provider outage and `[502]` still matches every provider 5xx.
A provider's 4xx that the gateway answers with 502, because it cannot read the error or does not know its type, matches
`[502]` too. The failover list also counts a 4xx as 502 when the client gets its status from another form than the
error object of the provider's API, such as a model server's `{"detail": ...}`. With no list set, the failover list is
401, 402, 403, 404, 429, 500, 502, 503 and 504, and a provider's 403 for content moderation does not fail over. With a
list that names 403 it does, and with one that names 502 when the client gets it as a 502, as inside a stream. The
gateway's own 401, 402, 403 and 404 never fail over. `on_timeout` retries or fails over a provider timeout. A circuit
breaker counts a provider timeout (504, or a provider's 408 or 504) as a failure whatever its list.

---

## 🔧 Configuration

```yaml
# config.yaml
server:
  port: 8080

providers:
  openai:
    base_url: "https://api.openai.com"
    api_key: "${OPENAI_API_KEY}"
    api_format: "openai"
    models: [gpt-4o, gpt-4o-mini, o1]

  vllm:
    # A trailing /v1 is optional; both URL styles are accepted.
    base_url: "http://localhost:8000/v1"
    type: "vllm"
    api_format: "openai"
    api_key: "${VLLM_API_KEY}" # when vLLM is started with --api-key
    # Models are discovered automatically from the authenticated /v1/models endpoint.

  anthropic:
    base_url: "https://api.anthropic.com"
    api_key: "${ANTHROPIC_API_KEY}"
    api_format: "anthropic"
    models: [claude-sonnet-4, claude-3-5-haiku]

cache:
  enabled: true
  backend: redis
  default_ttl: 5m
  redis:
    address: "redis:6379"
  semantic: # self-hosted tier; an org uses it like the exact one unless its own cache.semantic.enabled is false
    enabled: true
    backend: qdrant
    qdrant:
      url: "http://qdrant:6333"
      collection: "agentcc-cache"

guardrails:
  enabled: true
  rules:
    - name: "pii-detection"
      stage: "pre"
      action: "block"
    - name: "prompt-injection"
      stage: "pre"
      action: "block"
    - name: "secret-detection"
      stage: "pre"
      action: "block"

routing:
  model_fallbacks:
    gpt-4o: [claude-sonnet-4]
```

See [`config.example.yaml`](./config.example.yaml) for the full reference. When shared Redis state is enabled (`redis.enabled: true`), uploaded Files API records expire after `redis.file_ttl` (default `168h` / 7 days; override via `AGENTCC_REDIS_FILE_TTL`) and include `expires_at` in file metadata.

### Request bodies in memory

Many large bodies at once, such as long prompts or inline images, can use up the memory of a gateway. So the gateway limits the bytes of request bodies in progress, from the moment it accepts a request until it has answered (`server.max_in_flight_body_bytes`).

- A body that does not fit waits for others to finish, for up to half of the time of its call. The time of a call is `server.max_request_timeout`, or its `x-agentcc-timeout` if that is shorter. So with the default of 300 seconds, a body waits up to 150 seconds. It can always wait 30 seconds, unless the time of the call is over before. Then it gets `503` `server_overloaded` with `Retry-After: 1`, and the caller can send it again.
- After 30 seconds, a waiting body leaves the room to others: later ones go first, and a new one gets its place when all places are taken. So it gets in when there is room that no other body needs.
- When room comes free, the oldest waiting body is asked first. A smaller one behind it may go first while the oldest does not fit, and a new body that fits goes in at once, unless an older one has waited for a while. Such a body goes before the later ones of its organization. When its organization has room for it and only the whole limit is full, it goes before those of all organizations. When it would take its own organization over its share, a small part of the limit is still for the bodies of others that stay inside theirs and have a known length. A body that is already partly counted does not wait for older ones.
- Calls with a license token and delegated chat calls do not wait, because their body is read before the limit. They get room or the `503` at once. A chunked body waits at its start, and again for its list entries (see below); when a part between does not fit, it gets the `503` at once.
- A long list of short entries takes more memory than its text, so such a body also counts for its entries: messages, content parts, tools, stop words, inputs, prompts, the documents of a rerank, search queries, tool outputs and the calls of a batch. It waits for the rest of this room like any other body, but at most 30 seconds when it holds room already. Messages of normal length need no more than their text. Objects with far more keys than a normal request has count for their keys in the same way.
- One body can count for at most five quarters of the limit. With more entries than that, it gets `413` `too_many_entries`. The message names the list, its number of entries and how many are possible, or says that objects have too many keys. This number depends on the memory of the gateway, on the list and on the guardrails of the caller. Send the entries in more than one request, or a batch as several smaller ones.
- At most 128 bodies wait, one for each MiB of the limit, and at most a quarter of `server.max_in_flight`. One organization takes at most half of these places, rounded up, and so do the platform's own calls. The next ones get the `503` at once. A caller that hangs up over HTTP/1 keeps its place until its wait ends.
- The wait counts toward `server.max_request_timeout` and the caller's `x-agentcc-timeout`, which can end it earlier: the call then gets `408` `request_timeout`, or the `503` if its body is chunked. It does not count toward `server.default_request_timeout` or a model's timeout: these start after the body is read. `server.read_timeout` stops during the wait, and a body gets all of it again after that.
- A batch holds room from its submit until its last item has ended: for the requests that it keeps in memory, and for the items that run at once (`max_concurrency`). Its items need no room of their own.
- Open batches hold at most half of the limit together, and those of one organization at most half of what one organization may hold. So the open batches of an organization use a part of its room. A batch larger than the part of its organization runs when that organization has no other batch open.
- One batch never holds more than half of the limit. One that needs more for its list entries gets `413` `too_many_entries`: send it as several smaller batches. Only the text of a batch can be larger, on a gateway with little memory. Such a batch runs when no other batch is open.
- A batch that finds no room does not wait. It gets `503` `server_overloaded` with `Retry-After: 30`, and the caller can send it again, with the same `Idempotency-Key` if it has one.
- A body larger than the whole limit runs when no other large body is in progress and no large batch is open. `server.max_request_body_size` still decides how large one body may be (`413`). For a batch, it is always 10 MiB.
- Bodies up to 1/2048 of the limit are not counted (about 100 KiB for a limit of 200 MiB). So a chat of that size passes while large bodies fill the limit.
- One organization holds at most three eighths of the limit at any time, but at least 64 MiB, so that a flood of one or two organizations leaves room for the others. Its next large body waits like any other. A larger single body runs when its organization has no other in progress.
- When the limit is full, the gateway opens a quarter more, which all organizations share. An organization can use it only up to five sixteenths of the limit in total. This is not a guaranteed amount: when the extra quarter is full too, its large bodies wait.
- `server.max_org_in_flight_body_bytes` replaces both numbers with yours: it is the most that one organization holds, also from the extra quarter. With `0` there is neither, and one organization can use the whole limit.
- Calls without authentication or with a license token have no maximum of their own.
- The platform's own calls share one count. They hold at most half of the limit, or as much as one organization if that is more. When the limit is full, they can still get up to half of it.

The default follows the Go memory limit. The gateway keeps 240 MiB of it for itself. Of the rest, it leaves a quarter, and at least 150 MiB, and a tenth more to answers (see [Large answers in memory](#large-answers-in-memory)). A seventh of what is left then is the default, at least 16 MiB and at most 256 MiB. With more memory than that needs, the CPU decides how many large bodies end in time. With the memory response cache on, its limit (and that of the semantic one) is subtracted with the 240 MiB. The numbers for one organization follow the limit, also one that you set. `docker-compose.yml` and the Helm chart set `GOMEMLIMIT` to 768 MiB. Where it is not set, the gateway takes 80% of its container's memory at start. With no Go memory limit (`GOMEMLIMIT=off`, or a container under 320 MiB) there is no limit for bodies either, unless you set one.

| Gateway             | Default limit | Most of one organization | Up to this, it gets room past a full limit | Limit with the memory cache |
| ------------------- | ------------- | ------------------------ | ------------------------------------------ | --------------------------- |
| 512 MiB container   | 16 MiB        | the whole limit          | 5 MiB                                      | 16 MiB                      |
| `GOMEMLIMIT=768MiB` | 46 MiB        | the whole limit          | 15 MiB                                     | 22 MiB                      |
| 2 GiB container     | 130 MiB       | 64 MiB                   | 41 MiB                                     | 92 MiB                      |
| 4 GiB container     | 256 MiB       | 96 MiB                   | 80 MiB                                     | 206 MiB                     |
| 5 GiB and more      | 256 MiB       | 96 MiB                   | 80 MiB                                     | 256 MiB                     |

**With less than 4 GiB**, many large requests of one organization can still make the large requests of others wait. Some of them then get the `503`, above all when the provider takes longer than a body can wait. What helps: more memory, or a `server.max_org_in_flight_body_bytes` that is lower than "Most of one organization" in the table. If you use a response cache in memory, it also helps to make it smaller (`cache.max_size_bytes`) or to keep it in Redis (`cache.backend: redis`).

Give the gateway more memory if it refuses bodies that you need, and raise `GOMEMLIMIT` with it where it is set. For more than 256 MiB, set the limit yourself, and give the gateway more CPU too. The values are in bytes. `server.max_in_flight_body_bytes: 0` turns both limits off, and list entries need no room then. An organization limit that you set yourself stays on then, as a fixed limit for each organization, and list entries count for it. The environment variables `AGENTCC_MAX_IN_FLIGHT_BODY_BYTES` and `AGENTCC_MAX_ORG_IN_FLIGHT_BODY_BYTES` override the config file. Bodies that wait in the request log or in an async job after the answer are not counted. The limit protects memory; the next section is about the CPU.

### Large request bodies take turns

To decode a large body is work for the CPU. The gateway decodes only a few at once: one fewer than it has CPUs, and at least one. The others wait for their turn (`server.max_waiting_bodies`). So the short checks that every call needs, such as the check of its key, stay fast.

- This is for bodies over 16 KiB of chat completions, completions, responses, messages, embeddings, batches, token counts, rerank, search, assistants, threads, vector stores and Google's `generateContent`, `countTokens` and `embedContent`. A smaller body never waits here.
- The next turn goes to the organization whose bodies cost least so far. A body costs its size, or its time when it was slow. So one that sends many or large bodies waits longer than one that sends a few. After a pause, an organization starts level with the others.
- A body waits for its turn until half of the time of its call is over, as a body that waits for room does (see [Request bodies in memory](#request-bodies-in-memory)). It can always wait 30 seconds for it, unless the time of the call is over before. So with the default timeout, both waits together take at most 180 seconds, and a long list of entries can take 30 more. After its wait, the body gets `503` `server_overloaded` with `Retry-After: 1`, and the caller can send it again. The wait counts toward `server.max_request_timeout` and `x-agentcc-timeout`.
- At most 512 bodies wait, and at most half of the most requests that the gateway takes at once: `server.max_in_flight` when you set it, else half as many again as its default. When all these places are taken, a new body takes the place of one that has waited for 30 seconds or longer. When there is none, a body of an organization with at least two fewer waiting bodies takes the place of the newest one of the organization with the most. The one that loses its place gets the `503` at once, or the new body when there is no such place.
- The turn is over when the body is decoded, before the guardrails and the provider call. A body that takes longer than five seconds lets the next one in.
- A much smaller body does not wait for the end of a large one. When the smallest body at work has had its turn for a quarter of a second, one of at most a tenth of its size gets a turn beside it. At most two bodies have such a turn at once.
- An item of a batch waits until `server.max_request_timeout` and takes none of these places. The platform's own calls keep up to half of them, except for those that have waited for 30 seconds.
- Each gateway has its own line. When a gateway stops, the bodies that wait still get their turn within `server.shutdown_timeout`.

`server.max_waiting_bodies: 0`, or a negative value, turns this off. The room for bodies and their list entries stays: it belongs to `server.max_in_flight_body_bytes`. The environment variable `AGENTCC_MAX_WAITING_BODIES` overrides the config file.

### Large answers take turns

To decode, check and encode a large answer is work for the CPU too. The gateway works on as many large answers at once as it has CPUs. The others wait for their turn, in one line with the large request bodies.

- The gateway refuses no answer because others wait, and an answer takes none of the places of `server.max_waiting_bodies`. That setting does not turn these turns off. The wait counts toward the time limit of the call, as the work on the answer does.
- Bodies and answers of an organization count together, and organizations take turns. Within one organization, the oldest gets about three quarters of the work. The rest goes to a request body that has waited for five seconds, and then to the smallest.
- The gateway gives the turn back while it waits for a guardrail, for the provider or for the caller that reads the answer.
- In a streamed answer, only an event of more than 64 KiB takes a turn, to be decoded.
- Large answers of MCP tools and A2A agents take turns too, also when one comes or goes as an event of a stream.

### Large answers in memory

The gateway also limits the memory that large answers of models, and of A2A agents to chat calls, take together while it reads them, works on them and sends them.

- An answer that finds no room waits, and the gateway reads it from the provider only as far as there is room. The gateway refuses no answer because of this.
- While the gateway still reads the answer, the wait counts toward the time limit of the call. When this ends first, the call ends as it does when the provider is too slow, for a model with a `504`. If the wait was a good part of that time, the call does not count against the provider in its circuit breaker and its health.
- An answer that has arrived in full keeps its place in the line until there is room, also past the time limit, and the caller still gets it. It no longer takes one of the calls that its provider may get at once (`max_concurrent`). A call to Deepgram or TwelveLabs takes one until it ends.
- When a caller with several large answers and one with none wait, the one with none goes first.
- Answers up to 64 KiB do not wait.
- Most small answers do not wait for the larger ones of the same organization that came before them. One waits when the memory for small answers is full, and it can wait when it comes from a distant server over HTTP/1.1.
- In a streamed answer, each event of more than 64 KiB counts, from its arrival until it has gone to the client. One that finds no room waits, and the gateway reads no more of that stream meanwhile. That time does not count as silence of the provider, so only a limit of the whole call ends the wait. Events that arrive together with it can wait too. Smaller events do not wait for room.
- When there is no room, the answers use part of the memory for request bodies, as long as no body waits for it. A body waits at most 10 seconds for it to come back.

This memory follows the Go memory limit and has no setting. With no Go memory limit, there is no limit for answers either.

### CAT-2 catalogue activation

CAT-2 is **off by default**. To opt a gateway into the exact image-priced
Gemini, dynamic-router and Lyria catalogue contracts, set its startup config:

```yaml
managed:
  catalogue_families: [cat2] # [] disables; no other family name is accepted
```

This does not provision provider credentials, enable an organization, or grant
credits. A configured OpenRouter catalogue source, an opted-in organization and
working credit ledger are still required. The bundled catalogue has 34 callable
CAT-2 IDs; existing expiration, shutdown, endpoint and organization policies
continue to apply. Fusion is not enabled. With the setting off, these families
have no supported credit price and credit requests refuse before upstream I/O.
Blocked entries expose no price fields in the admin catalogue or kept-snapshot
HTTP views, and no priced endpoint rows. Persisted snapshots still retain exact
source prices for restart; the HTTP views are not raw persistence exports.
BYOK remains separate and does not spend Future AGI credits.

Alternatively pass `AGENTCC_MANAGED_CATALOGUE_FAMILIES=cat2` into the gateway
process. An **explicitly empty** variable overrides the file to off; an unset
variable leaves the file unchanged. Unknown names, duplicates and malformed
lists fail startup rather than falling back to an enabled policy. There is no
mixed-chain value or organization-level override.

**Restart every gateway replica** after changing this setting. It is read at
startup, not by organization sync or catalogue refresh. Each later catalogue or
endpoint refresh reapplies the startup choice, including to restored snapshots.
To disable, set `[]` (or the empty environment override) and restart. Existing
in-flight work on old replicas remains liable for settlement; rollouts are not
an instantaneous revocation of that work. `POST /-/reload` refuses a change to
this setting with `400 restart_required`, before changing any routing settings.

For Helm, set `agentccGateway.config.managed.catalogue_families: [cat2]` in your
values. The chart ships `[]`; changing the chart-owned config changes the pod
checksum and triggers a rollout. With `agentccGateway.existingConfigMap`, update
that ConfigMap and explicitly restart the gateway pods. An environment override
belongs in `agentccGateway.extraEnv`. In Standalone and Distributed, a `.env`
entry **does reach the gateway** through Compose `env_file` (Standalone's
supervised gateway inherits it). A Compose `environment` override also works.
Check for an existing `.env` value before rollout: `cat2` enables the families,
and an explicitly empty value forces them off.

The opt-in preserves exact source decimal prices and per-generation settlement:
Lyria Pro is **$0.08/generation**, Lyria Clip **$0.04/generation**, billed at
0% pass-through (zero markup). Image-priced Gemini rates remain those of the exact listing;
dynamic routers retain the frozen-universe reservation and response-bound price
contract. Missing or invalid usage remains conservatively reserved/settled and
subject to the existing quarantine/reconciliation rules, never guessed as free.
Enabling CAT-2 also moves **every managed request, including token-only models,
onto the durable owned-attempt protocol**. The ledger must support that protocol;
this is not just a catalogue-display switch. BYOK still spends no Future AGI
credits. Test with it both on and off before you enable it in production.

**Mixed catalogue/token chains remain off.** A declared mixed fallback plan
(request `models[]`, organization or node model fallbacks) is refused before the
primary takes a hold or calls upstream: no credit entry is produced. A second
admission fence refuses any later crossing between ordinary token-priced and
CAT-2 inclusive managed attempts, even through a BYOK bridge. For an undeclared
provider failover or a later catalogue change, any already-dispatched primary's
actual liability still settles normally; the forbidden hop never dispatches.
Auto routing filters its gateway-chosen runners-up to the primary's pricing
family, so a mixed candidate pool does not itself cause a refusal. Same-family
retries and wholly token-priced chains keep their existing rules.
An explicit empty `model_fallbacks` entry now means **no chain** under every
identity; it does not inherit a chain from the resolved upstream model.
Admission and every dispatch path now resolve a request's fallback plan from
one source, in this order: the request's own `models[]`, else the organization's
`model_fallbacks`, else the node's `routing.model_fallbacks`. Behaviour changes:

- A request `models[]` replaces every configured chain even when it lists only
  the request's own model; that request now has no fallback chain.
- A node chain keyed by the resolved upstream model (for example
  `google/gemini-3.5-flash` for a request to `openrouter/google/gemini-3.5-flash`)
  now applies to non-streaming requests as it already did to streaming ones,
  and admission judges it. An explicit empty node entry means no chain.
- An internal-key request whose model no provider resolves now falls back
  through that same plan, so its own `models[]` is used before any configured
  chain.
- A request's plan is resolved for the request as routing first sent it: the
  model it asked for and the model its first attempt was routed to. A provider
  failover to another routing target, with its own `model_override`, no longer
  changes the plan. For example, a request for an alias whose first target
  sends `vendor/first`, with `models: ["vendor/first", "vendor/spare"]`, tries
  `vendor/spare` after the failover, not `vendor/first` again.

The legacy in-process mixed-chain tests do not constitute operator activation or
product acceptance.

### Structured decisions (bring your own key)

Decision models answer typed questions about a state (a yes/no probability, a
choice, a score) instead of generating text. The gateway serves them on three
routes, none streaming:

| Route                      | Body                                                                                                                                                            |
| -------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /v1/systemone`       | System One: `{model, state, questions: {<id>: {type, instructions?, criteria?}}}`                                                                               |
| `POST /v1/decisions`       | `questions` as an array is OpenAI Decisions, sent to an `openai` provider's `/v1/decisions`; as an object it is System One, served as `/v1/systemone` serves it |
| `GET /v1/decisions/models` | The decision models the caller's organization holds a key for, with their price per million input tokens                                                        |

```json
{
  "model": "typesafe/jev-1.13.0",
  "state": { "ticket": "Charged twice", "reply": "Refunded the duplicate." },
  "questions": {
    "resolved": {
      "type": "noul",
      "instructions": "Did the reply resolve the issue?"
    }
  }
}
```

The body goes to the vendor byte for byte; the only rewrite strips the
`<provider>/` prefix from `model`. The vendor's 200 body comes back unchanged
with the usual `x-agentcc-*` headers. The gateway checks only the envelope (an
object, a `model`, a non-null `state`, a non-empty `questions` whose entries
carry a string `type`), so new question types and fields pass through. A body
in one format sent to a provider that speaks the other gets `422
format_mismatch`; nothing is translated. Bodies are capped at the server limit
or 32 MiB, whichever is smaller.

**Keys.** Third-party decision models run only on the customer's own provider
key. Future AGI holds no decision-model key, and a decision call never draws
Future AGI credits, on a managed key included: the vendor bills the customer's
key directly, and `x-agentcc-cost` is informational.

- Customers add the key under **Gateway > Providers**, with the TypeSafe,
  Perplexity Decider or Custom System One endpoint preset (`api_format:
systemone`, a fixed model list, never probed for models). OpenAI Decisions
  (`gpt-6-luna`) use the organization's existing OpenAI provider.
- A `byok` or `managed` key is served only from its organization's own
  providers, in provider ID order. A `<provider>/` prefix or a provider lock
  narrows that to one of them; a lock naming any other provider is refused.
  No organization key means `403 decision_provider_not_configured`; so does a
  provider that holds the vendor's key but does not list the model, and the
  message then names that provider and says to add the model to it. One saved
  with a format that serves no decisions means `403
decision_provider_wrong_format`. An enabled Generic System One provider with
  an explicit, valid organization-owned `base_url` may be keyless, for a
  self-hosted endpoint that needs no authentication. TypeSafe, Perplexity and
  OpenAI providers still require the organization's credentials.
- An internal key must send the end customer's own key in
  `x-agentcc-provider-key` and name the vendor in the model
  (`typesafe/…`, `perplexity/…`, `openai/…`); without it the call is refused
  with `403 byok_required`. The key is used for that one call. It is never
  logged, never put in metadata, request logs, mirrors or spans, and the
  provider built for it is cached under a hash of it. The vendor's default
  upstream is used, or only the `base_url` of a configured provider for that
  vendor; a configured provider's own key is never used. Customer keys may not
  send the header (`400 provider_key_header_not_allowed`).
- Licence tokens are refused: decision models are never a managed service.
- With auth off (a self-host with no key store), the configured provider that
  lists the model serves it with its configured key, which there is the
  operator's own.

Decisions never use conditional routes, model fallbacks, failover, retries or
the mirror. Vendor errors map onto the usual error envelope, with
`x-agentcc-upstream-status` set: a rejected key is `403 provider_key_rejected`,
`429` and `503 provider_overloaded` pass on `Retry-After`, timeouts are `504
gateway_timeout`, and a vendor's `400`/`422` text is passed on only when it
echoes neither the key nor the request's content. Organization calls are
request-logged with the question IDs and types, the state's size, the answers
and the usage; full bodies only when body logging is on and privacy mode
allows. Spans are evaluator spans carrying the format, question count and
question types, never the state or the instructions.

**Outbound proxy.** All System One and OpenAI decision calls follow the
gateway's `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`, including configured
providers, organization providers and internal callers' own keys. Chat
connections remain direct, even on an OpenAI provider that also serves
decisions. An organization provider with its own `base_url` keeps its address
checks: its host must resolve, from the gateway, only to addresses the gateway
allows. That is checked before every call over HTTP/1.1, including a pooled
connection: a transient DNS failure fails the request even when that connection
is live. Over HTTP/2 the check runs whenever a connection is opened; a call on
an open connection reuses that check. A direct connection (a `NO_PROXY` host)
is checked again when it is dialled. These checks fail closed to preserve SSRF
protection. The proxy resolves the host again for itself, so its own egress
rules still apply.

---

## 🖥️ Self-host

| Deployment                     | Status | Notes                                                                                                                                                                                                                   |
| ------------------------------ | :----: | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 🐳 Docker                      |   ✅   | Single image, 30.8 MB uncompressed on linux/amd64 (see Deployment surface above)                                                                                                                                        |
| ☸️ Kubernetes (Helm)           |   ✅   | HPA-ready, rolling upgrades                                                                                                                                                                                             |
| ⚡ Bare metal                  |   ✅   | Single binary                                                                                                                                                                                                           |
| ☁️ AWS / GCP / Azure           |   ✅   | Fargate · Cloud Run · ACI                                                                                                                                                                                               |
| 🔒 On-prem, restricted network |   ✅   | Calls only the providers and services its config names; a `managed: true` provider's model catalogue every 6 h, off with `managed.catalog_refresh: 0` and `catalog.endpoints_refresh: 0` (see Deployment surface above) |

---

## 🔬 Reproduce the benchmarks

The figures in [Benchmarks](#-benchmarks) come from three Go benchmarks in [`internal/server/`](./internal/server/). Run them from `agentcc-gateway/`:

```bash
GOMAXPROCS=4 go test ./internal/server -run '^$' -bench '^BenchmarkChatCompletion' -benchmem -count 40
```

- Take the median of each benchmark's 40 `ns/op` values. In the published run, `allocs/op` was the same in all 40 samples of each benchmark.
- Keep `GOMAXPROCS=4`: it is the `-4` in each benchmark's name, and it sets how many goroutines `BenchmarkChatCompletionParallel` runs.
- Your `ns/op` depends on your CPU and on what else the machine is running.

The published medians come from the release gate, [`scripts/scenarios/gates/baseline.sh release`](./scripts/scenarios/gates/baseline.sh). It needs `SCN_REDIS` and `SCN_REDIS_DB` for its scenario part (see the script's header). Its benchmark part builds the `internal/server` test binaries of this tree and of the dev commit pinned in [`release_bench_pin.txt`](./scripts/scenarios/gates/lib/release_bench_pin.txt), both with this tree's Go (go.mod's toolchain), runs `-test.run '^$' -test.bench '^BenchmarkChatCompletion' -test.benchmem -test.count 2` on each in 20 alternating rounds, and compares the two sides with [`bench_guard.py`](./scripts/scenarios/gates/lib/bench_guard.py).

---

## 🤝 Contributing

Agent Command Center is part of the [Future AGI monorepo](../README.md). See the top-level [CONTRIBUTING.md](../CONTRIBUTING.md) for setup, CLA, and PR conventions. The gateway entrypoint is [`cmd/agentcc/main.go`](./cmd/agentcc/main.go). The gateway's own build, run, test and scenario targets are in its [`Makefile`](./Makefile).

---

## 📄 License

Apache License 2.0 — see [LICENSE](../LICENSE) and [NOTICE](../NOTICE).

---

<div align="center">

**Built with ❤️ in Go by the [Future AGI](https://futureagi.com) team and contributors.**

[🌐 futureagi.com](https://futureagi.com) · [📖 docs](https://docs.futureagi.com/docs/prism) · [💬 Discord](https://discord.com/invite/n2tCUKBkAw) · [🐦 Twitter](https://twitter.com/futureagi)

</div>
