# Gateway release notes

What changes, release by release, for the people who call the gateway and
the people who run it: what changed, who notices, and what to do. Entries use ids or descriptive names, and
[Proof](#proof) names the tests that show the documented behaviour. A behaviour with
no test is not listed here as a feature.

## Unreleased

### The guardrails of a voice session last as long as the session

- A voice session, such as one on `/deepgram/v1/listen` or
  `/cartesia/tts/websocket`, can run for up to two hours. Its guardrails stopped
  working after `server.max_request_timeout` (five minutes unless set), or after
  the time that the client's `x-agentcc-timeout` header asked for. A guardrail that
  blocks then closed the session with `guardrail_unavailable` at the next text,
  and one that only logs noted a hit for each text, whatever it said. The checks
  now go on until the session ends.
- A voice session that is open when the gateway stops is closed with
  `server_shutdown`, after the time that other requests have to finish, and its
  use is recorded.

Proof: `internal/server` `TestSpeechRelayOrgBYOKRealtimeGuardrails`,
`TestShutdownEndsAVoiceSessionAndRecordsItsUse`.

**Who notices:** callers with voice sessions longer than that, in an
organization with guardrails, and callers with a session open while the gateway
restarts. **What to do:** connect again after `server_shutdown`.

### Provider lock and data policy: a call goes to a provider they allow

- When several providers list a model and the organization's rules refuse one
  of them, the call goes to one that they allow. Before, chat and Messages
  answered 403 when the refused provider came first. This holds on chat and on
  each endpoint that chooses the provider from the model, and for a fallback to
  a model of the organization's own providers. It does not hold on the
  gateway's own providers for a scheduled replay, a conditional route, an
  `auto` candidate or a model fallback: there the call keeps its 403, or `auto`
  or the fallback leaves the candidate out. A routing target that sends another
  model than the requested one also keeps its 403 when the data policy refuses
  that model.
- When the rules refuse every provider of the model, the answer stays the 403
  `model_not_permitted` with the rule in `metadata.reason`. On the gateway's
  own providers this is also the answer when only refused providers list the
  model and each allowed routing target sends it under its other name (`<model>`
  or `<provider>/<model>`). When an allowed target sends it under the requested
  name but is down for now, the answer is a 503 `all_providers_unavailable`.
- A provider that the caller names, in a header or as `<provider>/<model>`, is
  still refused and never replaced.
- Refused providers leave before the routing strategy runs. Round robin gives
  the allowed targets equal turns, and weights share the traffic among them.
- A call never moves from the organization's own key to Future AGI credits
  because of this.
- A key with a model list can use a failover target that sends the requested
  model under its other name (`<model>` or `<provider>/<model>`), on chat and
  Responses. Before, the target was refused. Roles and budgets still judge it.

Proof: `internal/server` `TestACallGoesToTheProviderTheOrgRulesAllow`,
`TestAMappedModelGoesToTheListingProviderTheOrgRulesAllow`,
`TestAnAllowedTargetThatCannotTakeTheCall`,
`TestAProviderTheCallerNamesIsNotReplaced`,
`TestARuleGivesAnInternalKeyNoOtherProvider`,
`TestAFallbackFromCreditsGoesToTheOwnProviderTheRulesAllow`,
`TestARefusalOutlivesAProviderThatCannotBeBuilt`,
`TestAStickySessionStaysOnlyOnAProviderTheRulesAllow`,
`TestAModelFallbackGoesToTheProviderTheOrgRulesAllow`,
`TestTheRoutingStrategyRunsAmongTheAllowedProviders`,
`TestARefusedOwnProviderIsNotReplacedByCredits`,
`TestFailoverServesTheRequestedModelUnderItsOtherName`,
`TestFailoverHoldsTheOtherNameToRolesAndBudgets`.

**Who notices:** an organization with a provider lock or a data policy that
has a model on more than one provider. Calls that got a 403 are now served,
and paid, at the allowed provider. **What to do:** nothing. To keep a model
off a provider that the rules allow, remove it from that provider's list.

### Provider lock and data policy: they hold on every endpoint that calls a provider

An organization's `routing.provider_lock` and `routing.data_policy` applied
to chat completions and Messages only. They now also apply to:

- Responses, completions, embeddings (MCP tool search included), image
  generation, speech, transcription, translation, rerank, OCR, search, and
  the Gemini routes under `/v1beta`.
- Every provider that a failover tries, on chat and on Responses, and the
  provider of a model fallback on completions and the Gemini routes.
- The failover of a scheduled chat job. Such a job can now fail when the
  rules allow none of the providers left to try.
- Assistants, threads and vector stores, a list and a read too, because
  OpenAI keeps these objects. A delete, and the cancel of a run, still pass.
- A chat call with a provider key in the header. The platform makes these for
  an organization, for example in an evaluation.
- `/v1/decisions` and `/v1/systemone`. A call with an internal key is held to
  the rules of the organization of that key.
- The speech WebSocket routes of Deepgram and Cartesia. The refusal comes
  before the WebSocket opens, as JSON. When the organization has more than
  one provider for the vendor, the next allowed one serves the session.
- Video jobs, when they are submitted.
- The copy of a chat request that a mirror sends. A refused copy is skipped
  and logged at debug level with reason `org_policy`. The request itself does not change.
- An asynchronous chat job in the shared store, again when it runs. When the
  rules changed after the submit, the job fails with the 403.

A call that the rules refuse gets chat's answer: 403 `model_not_permitted`,
with the rule in `metadata.reason`. The Gemini routes give it in Google's
format, with the rule in `error.details[0].metadata.reason`. The refused
provider is not called, and no credits are held or charged.

In a failover, a refused provider no longer uses one of `max_attempts`:

- When a later provider is allowed, it serves the call. Chat could answer
  503 `all_providers_unavailable` before.
- A provider that the key's own provider list leaves out uses no attempt
  either, in chat over the organization's own providers.
- This also fixes chat over the organization's own providers. A lock that
  refused some of them made calls fail although an allowed one was healthy.
  In a test with round robin over three providers, two of them denied, 4 of
  6 calls got a 503 with `max_attempts` 1, and 1 of 6 with `max_attempts` 2.
  Now all 6 succeed in both cases. Such a request can make one more real
  provider call than before.
- When the rules refuse every provider of the model, the answer is the 403.
  Chat answered 503 before. If an allowed provider is only down for now, the
  answer stays a 503.

An error of the Gemini routes from a key, model or rule check now gives its
reason in `error.details[0].metadata.reason`, for every organization. An
organization with neither rule sees two other changes, both for a key with
its own lists. In chat over the organization's own providers, a provider
outside the key's provider list uses no attempt. In a failover where the key
may use no target, the answer is the key's 403 in any order of the targets.

**Limits**

- The entry above says which calls move to another provider that the rules
  allow, and which keep the 403.
- A video job keeps the provider it was accepted for. A rule that is set
  later does not stop it. Its status, cancel and delete keep working. A
  repeat of the submit is refused.
- An organization whose rules refuse `openai` can no longer list or read the
  assistants, threads and vector stores it has there through the gateway. It
  can still delete them by id and cancel a run. The limits of the key hold on
  these calls as before.
- `zdr`, `data_collection` and `allowed_regions` read the settings of the
  organization's own provider with that name. An organization that has one of
  these rules and no settings for the provider now gets the 403 where another
  credential pays: a video submit, a speech session on the platform's
  credential, and a chat call or a decision with a provider key in the header.
  An entry counts only when it is enabled and has its own key.
- A call with a provider key in the header is judged on the gateway's own name
  of the provider: `gemini` for Google AI Studio, `together` for Together AI and
  `fireworks` for Fireworks AI. Use these names in the lock. Two names of one
  vendor, such as `kimi` and `moonshot`, are two providers for the lock.
- `GET /v1/responses/{id}` still asks the provider for the state of a
  background response that it accepted before a rule was set.
- A speech session that is open when a rule is set continues until it ends.
- `block_preview_in_envs` holds on chat, embeddings and rerank only, and on the
  copies that a mirror sends.

Proof: `internal/server` `TestOrgRulesHoldOnEveryEndpoint`,
`TestOrgRulesHoldOnToolSearchEmbeddings`,
`TestKeyRefusalComesBeforeTheOrgRules`,
`TestCallerCannotNameARemovingOperation`,
`TestSpeechSessionUsesAProviderTheOrgRulesAllow`,
`TestPlatformSpeechSessionIsHeldToTheOrgRules`,
`TestInternalDecisionIsHeldToTheRulesOfItsKeysOrg`,
`TestVideoJobKeepsTheProviderItWasAcceptedFor`,
`TestMirrorCopyIsHeldToTheOrgRules`,
`TestMirrorCopyToAPreviewModelIsHeldToItsEnvironment`,
`TestQueuedChatJobIsHeldToTheOrgRulesWhenItRuns`,
`TestBatchLinesAreHeldToTheOrgRules`,
`TestFailoverTargetsAreHeldToTheOrgRules`,
`TestResolutionFallbackIsHeldToTheOrgRules`,
`TestScheduledFailoverIsHeldToTheOrgRules`,
`TestOrgFailoverPassesOverTargetsTheOrgRulesRefuse`,
`TestOrgFailoverPassesOverProvidersTheKeyMayNotUse`,
`TestFailoverAnswersMixedRefusalsInAnyOrder`,
`TestOrgFailoverKeepsUnavailableWhileTheAllowedTargetIsDown`,
`TestOrgWithoutARuleCostsNoLookup`,
`TestOrgRulesNeverMoveACallToCredits`.

**Who notices:** an organization with a provider lock or a data policy that
calls these endpoints, or runs scheduled jobs with failover. Its evaluations
and other runs of the platform are held to the rules too. A key with its
own provider list, in chat over the organization's own providers with a
strategy or failover, gets fewer 503 answers. **What to do:** before the
upgrade, check that the lock allows each provider these calls use.
Before a rule refuses `openai`, note the ids of the
assistants, threads and vector stores you have there: you need them to delete
these later.
For `zdr` and `data_collection: deny` on your own keys, mark the provider as
`zdr_attested`. For `allowed_regions`, set its `data_region`. Evaluations need
this too: save the provider, enabled and with its key, in the gateway under
the gateway's name for it, also when its key is already in Settings > AI
Providers.

### Request metadata: names up to 64 characters, values up to 8 KiB

- A metadata name longer than 64 characters, or a value larger than 8 KiB,
  answers 400 `invalid_metadata`, in the `x-agentcc-metadata` header and in
  the body's `metadata` field. A value that is not a string counts by the
  size of its JSON text. The limit of 64 names in all is as before.
- The agent context object under `metadata.agent` or `metadata.omega` is not
  held to the value limit.

Proof: `internal/server`
`TestEnforceCallerMetadataLimits_KeyLengthAndValueSize`.

**Who notices:** a caller that sends a longer name, or a whole document as a
metadata value. **What to do:** shorten the name, and send long content in the
request itself.

### Org rate limits: embeddings counted, the user header everywhere, token limits admit by estimate

These changes to the org config's `rate_limiting` (Org Config > Rate
Limiting) replace parts of C66:

- Embeddings (`/v1/embeddings`, and Gemini `embedContent`) are now counted
  and limited by every field of the section, estimated from their input.
- `per_user_rpm`: the user is `x-agentcc-user-id` or `x-agentcc-user` (or
  `metadata.agent.user_id`) on every counted route, Anthropic Messages and
  Gemini included; without one, chat completions, completions, embeddings
  and Responses use the body's `user`. A request that names no user is still
  not limited per user, and the key's owner is still not a user here.
- `global_tpm` and `per_key_tpm` now admit a request only when its estimate
  fits in what is left of the minute. The estimate is the prompt plus
  `max_completion_tokens` or `max_tokens`. When the request sets neither,
  the prompt alone is held, as before, unless the organization sets the new
  `default_output_tokens`: then the model's maximum output capped at that
  number is added (at most 1024 for a model the gateway does not know). A
  key's own `rate_limit_tpm` adds no output for such a request. When the
  request finishes, the estimate is replaced by the usage it reports, and a
  request that failed with no answer counts none. Counting tokens
  (`/v1/messages/count_tokens`, Gemini `countTokens`) holds and counts no
  tokens, as before.
- A request whose estimate alone is larger than a token limit is refused at
  once with 429 `rate_limit_exceeded` (on Anthropic Messages and Gemini,
  that API's own error), metadata `retryable: false` and
  `estimated_tokens`, and no `Retry-After`: it can never fit.

Proof: `internal/plugins/ratelimit` `TestStrictTPMRejectsSingleOversizedRequest`,
`TestMultiScope_NativePassThroughTPMEstimationAndCap4096` (with
`default_output_tokens` 4096), `TestMultiScope_UnsetDefaultOutputTokensReservesPromptOnly`,
`TestTokenLimit_KeyOwnLimitReservesNoOutputWithoutMaxTokens`,
`TestR7RoutesOrgRPMCounted` and `TestR7RoutesOrgTPMCounted` (embeddings
among the counted routes), `TestR7RoutesNotCounted`, `TestR7RoutesPerUserRPM`,
`internal/tenant` `TestRateLimitConfig*`; console
`settings/RateLimitingConfigTab.R7Limits.test.jsx`.

**Who notices:** an organization with a token limit whose requests set a
`max_tokens` (or a prompt) larger than the limit: those are now refused every
time. A config saved before `default_output_tokens` existed keeps its
meaning: requests without `max_tokens` still hold their prompt only. An
organization that sets "Output tokens assumed per request"
(`default_output_tokens`) in the Rate Limiting tab opts into holding that
output too, and its requests without `max_tokens` are refused every time
when the prompt plus that number is above its token limit.
Embeddings traffic now counts against the organization's limits.

### Model Hub provider and BYOK keys are encrypted at rest by default

New and edited Model Hub provider keys, BYOK JSON credentials, dataset secrets
and custom model credentials are now written as `enc::` Fernet ciphertext
under `INTEGRATION_ENCRYPTION_KEY` without setting any flag. Earlier, a default
install kept writing the reversible `base64(SECRET_KEY[:16] + key)` encoding
unless `FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=true` was set. The post-rollout
step of `reconcile_oss_upgrade_data` now converts the legacy rows on every
install, row by row and idempotently; a row it cannot convert keeps its value
and is counted in `failed_rows`. Legacy rows stay readable. Without a
persistent, valid key, credentials keep the legacy encoding and a warning names
the missing setting. `FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=false` is now an
opt-out for a rolling upgrade from a release that cannot read `enc::`; before
rolling back to such a release, set it and run
`python manage.py encrypt_provider_credentials --reverse` as
[an operator command](#before-you-upgrade-a-self-hosted-gateway).

### A budget block answers 429 insufficient_quota, not rate_limit_error

A request refused because a budget is exhausted still answers HTTP 429, but
the error `type` is now `insufficient_quota` (OpenAI's type for quota
exhaustion) instead of `rate_limit_error`, on the OpenAI-compatible API, on
`/v1/messages` and in streams (an HTTP error before the stream and an
in-stream error event alike). The `code` is unchanged: `org_budget_exceeded`
for an organization's budget, `budget_exceeded` for the config-file tracker.
The message reads "Budget exceeded for <scope>. Raise the limit in Gateway >
Budgets or wait for the period to reset." (a total budget never resets, so
it omits the wait). A budget block no longer sends `Retry-After`, because
waiting does not help until the period resets or the limit is raised; the
`error.refusal` envelope (`GATEWAY_BUDGET_EXHAUSTED`, `retryable`,
`resets_at`) is unchanged. Rate limits keep 429 `rate_limit_error` with
`Retry-After`; `budget_throttled` stays a throttle (`rate_limit_error` with
`Retry-After`); budgets held keep 503 `budget_state_unavailable`. SDK clients
that backed off and retried on 429 `rate_limit_error` for a budget block must
stop retrying on `budget_exceeded` and `org_budget_exceeded`. The request log
and the console say "Budget exceeded" for these refusals.

### Guardrail checks fail closed by default

`guardrails.fail_open` now defaults to `false`: a guardrail check that errors
or times out blocks the request instead of letting it through. An
organization that saved no `fail_open` of its own follows the gateway's
setting, so its failed checks now block too. To keep the old behaviour, set
`guardrails.fail_open: true` in the gateway config; an organization's own saved
`fail_open`, true or false, still wins over the gateway's. Fail open does not
apply to a check that is misconfigured, for example one whose key the service
refuses: with the action `block` it refuses the request with 503
`guardrail_misconfigured`. A reload does not rebuild the guardrail engine:
restart the gateway after changing `guardrails.fail_open`. The console shows
Fail Open off for an organization that has not set it.

Proof: `TestFailClosedByDefaultWhenAGuardrailCheckErrorsOrTimesOut`,
`TestFailClosedDefaultNodeConfigDoesNotFailOpen`,
`TestOrgGuardrailConfigErrorNeverFailsOpen`,
`TestGuardrailsFailOpenDefaultsToFalse`,
`TestGuardrailsFailOpenExplicitTrueIsKept`; frontend
`GuardrailConfigTab.R7i.test.jsx`.

### Tool capabilities are on by default

A tool capability (search, fetch and the like) is on for an organization when
the gateway has at least one priced card for it; the organization no longer
needs a `tools.capabilities.<capability>.enabled: true` entry. To turn one off,
set `tools.capabilities.<capability>.enabled: false`; calls are then refused
`capability_not_enabled`. A capability with no priced card stays off unless the
organization sets `enabled: true`. Nothing else changes: managed calls still
need `tools.managed.enabled`, an account and credit (`402` when credit is
short, `503 managed_billing_unavailable` with no account), are held and
settled as before, and respect `max_cost_usd_per_call`.
### Scoped allow for the connectors runtime

`mcp.egress.connectors_runtime` (`AGENTCC_CONNECTORS_RUNTIME_ADDR`) lets the
gateway reach the connectors runtime for catalog-declared calls only, without a
`private_allow` entry. Off unless set. See `mcp.md`.
### Provider failures name their cause class

A provider failure's client error carries `error.metadata.error_class` of
`context_length`, `provider_credits` (a provider 402, or a 429 that says quota
or credits are exhausted) or `provider_auth` (a provider 401 or 403). Codes,
types and statuses are unchanged; a plain rate limit and the gateway's own
refusals carry none. A stream that fails after it started carries the same
metadata in its error event.

### Gateway traces: new span names and statuses, a child span per provider call

These changes apply where the gateway's config file turns tracing on (`otel`):

- A request's span is named after its operation and model, for example
  `chat gpt-4o`, instead of `chat_completion`. `gen_ai.operation.name` holds
  the operation alone.
- The span carries `http.response.status_code`. Its status is `UNSET`, no
  longer `ERROR`, when the gateway answered with a 4xx, such as a guardrail
  block or a rate limit. A 5xx is still `ERROR`.
- Each call to a provider, retries and fallbacks included, adds a child span
  that carries no tokens or cost.
- A request refused for its key or IP address now gets a span too.

Proof: `internal/plugins/otel` `TestServerSpan_SpanNamePerCallType`,
`TestServerSpan_ServerSpanStatusFollowsSemconv`,
`TestServerSpan_RetriedRequestChildPerAttempt`,
`TestServerSpan_EarlyRefusalExportsSpan`,
`TestServerSpan_GateRefusalExportsSpan`.

**Who notices:** an operator whose saved views, evaluation tasks or alerts
filter gateway spans on the name `chat_completion` or on the status `ERROR`.
**What to do:** filter on `gen_ai.operation.name`, and find refused requests
by `http.response.status_code`. With either, also filter on the span type, for
example LLM for chat calls: the child spans have the type `internal` and carry
both attributes, with the provider's status. A failed call to a provider sets
`ERROR` on its child span, even if a retry or fallback then answered the
request.

### MCP tool-span content capture

Full-content capture exports tool inputs and outputs to your organization's
collector and masks known credential formats. Other sensitive content may still
be exported. Off by default; only an organization Owner or Admin can enable it.
Enabling and disabling are audited.

MCP body export requires all of: the operator's `otel.include_bodies`, explicit
organization consent `privacy.trace_content: true`, resolved content mode `full`,
and retention that permits bodies. Without explicit organization consent, new
organizations and workspaces export no tool-span bodies. Consent is organization
scoped and applies to its workspaces. The Security tab shows the disclosure
beside the opt-in; Save persists it. The existing audit record stores actor, organization, old/new value
and timestamp, including changes through config activation. An audit failure
rolls back the change. This does not configure a collector or qualify real SIEM
delivery; collector provisioning and routing remain separate.

With capture off or any closed-body policy, spans carry no tool inputs or
outputs. Approved scalar dimensions must match a bounded identifier shape;
nonconforming or known credential-shaped values become a fixed placeholder.
Ordinary identifiers remain unchanged. Full capture masks known credential field
aliases, header records and folded headers, URL credentials, private JWK members,
and bounded textual Base64/percent encodings, including adjacent MCP text chunks.
Depth and size bounds fail closed. This is format-based masking, not a guarantee
about arbitrary sensitive content.

Regression coverage: `TestIndependentPrivacyContent`,
`TestIndependentPrivacyCollector`, `TestIndependentPrivacyStreamedCollector`,
`TestW5IndependentCollector`, `TestScalarPrivacyCollector`,
and `TestTraceCaptureExplicitOrgConsent`.

Every upstream try is now recorded as an attempt with its own cost and
outcome. `model: "auto"` picks a model from the providers your key can
reach (N2). Keys, request metadata and
org-config saves are checked more strictly. An org config's infrastructure
secrets (cache, A2A, audit, alerting and MCP credentials, and alert channel
URLs that carry a credential) are stored encrypted and shown to no reader
(F12, F22), and the model hub's provider keys,
custom-model credentials and dataset secrets are stored encrypted instead of
base64-encoded (F21). Stored objects, MCP sessions and
the response cache are scoped to the caller's organization. Checks on the
request read the input of every API, not only chat's (C35), and the
arguments of a request's tool calls, which a mask rewrites (C36);
prompt-injection reads a tool's result and the system prompt (C37); and the
checks on the request run before the response cache, so a cached answer is
served only to a request they pass (C38). Async requests
from organization API keys are refused (C16). One timeout ceiling,
`server.max_request_timeout`, now holds every request outside MCP, chat
completions included, while async jobs keep their own cap (C23); a default
request timeout above it stops start-up (U9). Deepgram's and Cartesia's
streaming speech APIs are relayed for internal keys, and for any caller
when request auth is off (N12). Managed models,
managed tools and the console pages that are not finished ship switched off
or hidden (see
[Present but switched off](#present-but-switched-off)). What this means on
FutureAGI's hosted gateway is in
[On FutureAGI's hosted gateway](#on-futureagis-hosted-gateway).

This release makes no speed claim. Its only performance measurements are
in-process benchmarks of the chat-completion handler with a mock upstream
on 127.0.0.1. They are not end-to-end latency, overhead or throughput, and
none of those was measured. On an n2d-standard-8 VM that ran only the
release gate's benchmark job, this release's
`BenchmarkChatCompletionNonStreaming` median is 248,921 ns per request
against 235,190 ns for the dev baseline it merges, both
built with go1.26.10: 5.8% (about 14 µs) more. It allocates 311 objects
per request against dev's 304, within the release's pinned budget of at
most 7 more.
The figures, the machine and the command that reproduces them are in
[`agentcc-gateway/README.md`](../../agentcc-gateway/README.md#-benchmarks).

### Provider type defaults before validation

**PROVIDER-PRESET-ORDER-1.** A config.yaml provider's `type` now fills preset
fields before required-field validation, at startup and reload. Previously,
validation rejected type-and-key entries before the registry could apply their
defaults.

- `groq`, `mistral`, `together`, `fireworks`, `deepinfra`, `perplexity`, `cerebras`,
  `xai`, `huggingface`, `anyscale`, `replicate` and `openrouter` fill an empty
  `base_url` with that type's existing preset URL, an empty `api_format` with
  `openai`, and an unset `api_path_prefix` with `/v1`. The exact URLs are in the
  [provider type defaults table](../../agentcc-gateway/README.md#provider-type-defaults).
- `azure` fills only an empty `api_format` with `azure`. It still requires a
  resource-specific `base_url`, and does not fill a path prefix.
- Explicit URL, format and prefix values are unchanged, including an explicitly
  empty prefix. Existing endpoint overrides remain necessary: Perplexity Sonar
  uses `api_path_prefix: ""`, and DeepInfra's OpenAI-compatible endpoint uses
  `/v1/openai`. This change does not alter any preset URL or prefix.
- Type names are exact lowercase matches, independent of the provider map ID.
  An unknown or absent type still requires both URL and format. Errors name the
  provider ID, its nonempty type, and the missing field.
- Type does not fill a key, models, `managed`, or tenant policy. Organization
  upstream overrides remain independent; inheriting organizations still use
  their own credentials and may override the prefix, including with `""`.
- The hosted deployment profile (`AGENTCC_DEPLOYMENT_PROFILE=hosted`) resolves
  types first too, so a type-and-key entry loads there with its preset HTTPS
  URL, at startup and reload. The hosted transport checks run on the resolved
  URL. An explicit `base_url`, `skip_tls` or `local` still overrides the preset,
  and the hosted profile still refuses it when it is insecure.

Proof: `TestProviderPresetLoadBeforeValidation`,
`TestProviderPresetValidateBeforeRequiredFields`,
`TestProviderPresetExplicitFieldsAlwaysWin`,
`TestProviderPresetMissingFieldsNameType`,
`TestProviderPresetUnknownExplicitConfigUnchanged`,
`TestProviderPresetDoesNotBypassManagedFormatValidation`,
`TestProviderPresetLoadThenRegistry`,
`TestProviderPresetExplicitRegistryUnchanged`,
`TestProviderPresetTenantOwnUpstreamUnchanged`,
`TestHostedProfileProviderPresetShorthandLoads`,
`TestHostedProfileProviderPresetReload` and
`TestHostedProfileProviderPresetKeepsExplicitInsecureRefusals` in the
gateway's config and providers packages. Upstream request checks use synthetic local servers, not
vendor APIs.

### Decision routes and checks on the request

On `POST /v1/systemone` and `POST /v1/decisions`, a check on the request reads
the decision: the state or input, each question's id or name, type and
instructions, and every other field but the model.

- A check in block mode refuses a decision whose text it blocks, with its own
  403 `content_blocked`. A decision it passes is served.
- A mask (pii-detection) is written into the decision the vendor gets. A mask
  of a question's id, name or type cannot be sent, so that decision is refused
  with 403 `remediation_unavailable`.
- A decision that repeats a key in the same object is refused with 400
  `duplicate_field`.
- `X-Guardrail-Policy` applies as on chat.
- Checks on the answer do not read a decision's request. A check on the answer
  in block mode records its trigger as logged: the decision is served whatever
  it says.

Proof: the `TestDecisionRequestCheck_*` tests in the gateway's server package,
`TestDecision_*` in its requestview package and
`TestParseDecisionRequest_RepeatedKeysAreRefused` in its models package.

### Router availability

Router models (automatic model selection) aren't available with Future AGI credits yet. Choose a specific model.

The six router listings previously included in CAT-2 stay unavailable on credits,
with CAT-2 OFF or ON. Direct IDs and fallbacks cannot enable them. Their existing
own-key routes remain available under the same policy and pricing. Image/music
activation and CAT-2's five-piece ON requirement are unchanged; router exclusion
is an additional integration requirement, not a replacement for any piece.

### Managed accounting and availability

These guarantees apply when managed models are explicitly enabled; this change
activates no provider, billing configuration or console feature.

- Model denials include listed variants of the denied base. An exact allowlist
  entry does not grant additional variants. `managed_models.allow_free: false`
  refuses free offers; leaving the field unset retains its existing default,
  `true`. Model lists and access offers use the serving policy, including
  provider locks and endpoint restrictions.
- An upstream failure before usable output is not an estimated generation.
  Reported usage still counts. A client cancellation after upstream acceptance,
  or an interruption after output, can be settled using an estimate. SSE error
  objects are errors, not successful empty answers.
- Successful nonstreamed text or tool answers without usage use the same
  estimate as streams: the reservation input estimator (messages, tools and
  structured-response schema) and about four output bytes per token. Estimated
  attempts are marked as such; the request is marked estimated if any billed
  attempt used an estimate. A billable retry needs another atomic credit hold
  before dispatch. Holds remain estimates, not guarantees about an upstream's
  eventual reported token count or charge.
- Token-priced cards must explicitly quote both prompt and completion prices;
  explicit zero is valid. A per-request-only quote remains a separate supported
  shape. Historical persisted catalogues remain readable for audit but cannot
  restore an older parser's pricing classification into serving.
- Expired and policy-denied offers are not advertised as callable. A free-only
  model's access row names its callable `:free` ID. Unknown dated model names
  are refused rather than silently served as an undated model. Historical
  `-latest` and `-turbo` grouping aliases are not serving aliases unless the
  exact requested ID is listed.

**Availability limits:** all 32 bundled Gemini listings contain unsupported
per-image pricing and remain unavailable on Future AGI credits. Gemini requires
your own provider key until that accounting dimension is supported. The seven
dynamically priced router listings are also refused. `/v1/models` exposes token
rates only; it has no field for a per-request fee. The existing catalogue-access
`pricing.request` field retains that fee. No new pricing response shape is
introduced here.

The managed guarantee is not a claim of routing parity for
`/v1/messages/count_tokens` or caller-defined fallback controls. Native Anthropic
and Gemini early-stream acceptance and the console/browser flows still require
integration proof; local upstream stand-ins do not establish vendor behavior.

Regression sources:
`managed_policy_consistency_test.go`, `managed_accounting_failure_test.go`,
`managed_accounting_attempt_test.go`, `managed_billability_bundled_refusal_test.go`,
`pricing_dimensions_test.go`, `pricing_restore_test.go` and
`pricecard_dimensions_test.go` under `agentcc-gateway/internal/`.

### W4: your own MCP accounts

The **Your accounts** panel in Connectors & MCP lists only the signed-in
person's accounts. Connecting is an explicit action; Disconnect asks for
confirmation. Readiness uses stored state, not vendor discovery: a missing
organization app remains **unknown**, because CIMD or dynamic registration
may still be supported. Disabled servers, unusable expired tokens and
unavailable catalogue sign-ins do not show as connected.

Personal account list, start and disconnect require an individual principal.
Browser bearer sessions and person-owned `user`/`mcp` API-key pairs remain
supported; keys require an existing active organization membership.
Organization/system, ingest and synthetic service credentials are not a
personal sign-in. These routes do not create workspace access. The public
start-link redirect still requires no credential and starts nothing; the
callback requires the cookie and state issued by an individual-authenticated
start. In-flight starts created before this change must be restarted.

Generic credential reads include shared metadata and only the caller's
user-scoped metadata. Generic DELETE refuses personal OAuth rows without
changing them: use `/agentcc/mcp/connect/{server_id}/` for complete cleanup.
DELETE accepts validated `mode=user|shared` (default `user`); shared mode keeps
its Owner/Admin check. Unknown and repeated selector fields are refused.

A disconnected account stops new token delivery, but local revocation is not
proof of upstream revocation or cache eviction. `gateway_synced` reports cache
purge confirmation; `cleanup_pending` keeps a retry action visible across
reloads until supported upstream revocation and cache cleanup finish. An issuer
without a revocation endpoint cannot be made to invalidate its tokens here.
Older revoked personal rows without a cleanup receipt receive a retry action.

Coverage: the neighbouring upstream/shared OAuth tests and
`IntegrationsSection.my-connections.test.jsx` exercise mock HTTP and component
behavior. This is not an end-to-end OAuth acceptance or catalogue-wide enablement
claim. Browser consent/cookies, runtime egress, offline assets and literal
EE-linked contract checking remain release gates.

#### W4 shared credential rollout: gateway and Django together

Shared bearer/API-key grants now carry a push-only `revision`. **Deploy the
matching gateway and Django/backend-worker versions as one coordinated change,
not independent rolling upgrades.** Complete the `prism` migration
`0042_agentcc_mcp_credential` before new Django writers run. It creates the
credential table with the revision column, so there is no backfill; zero is not
a valid distributed grant revision. Verify no active shared-static row still has
revision zero before refreshing configs. This does not enable MCP or managed
tools.

If the deploy cannot be atomic, upgrade **all gateway replicas first**, then
immediately Django and its workers, and refresh all active org configs through
the new Django push/bulk-sync payload. Verify the refreshed revisions on every
replica before declaring shared-static service ready. There is an intentional
fail-closed interval: a new gateway with Redis refuses old unrevisioned pushed
grants. Conversely, an old gateway strictly rejects the new `revision` field,
so deploying Django first can reject the entire org-config sync. Neither mixed
state is a supported steady state or a compatibility window.

Every serving replica needs the revision-capable credential resolver and the
same Redis revision authority. The current wiring supplies it through the MCP
Django credential channel; without that channel, do not claim distributed
shared-static revocation readiness. A revisioned purge on a replica without
that authority returns `501 revision_revocation_unsupported`, not confirmation.
Django retains its durable pending obligation until a capable replica confirms.
Generic config saves, activation/rollback, and server deletion retire removed
shared-static references transactionally and request eviction after commit;
read-only bulk sync carries the resulting active config, never resurrecting the
removed grant. Personal and unrelated grants retain their own lifecycles.

Register `agentcc-mcp-shared-evictions-retry` with the existing Temporal schedule
registration at the coordinated deploy: **every minute**, SKIP overlap, at most
20 slots and 3 per org per tick, no new slot after 60 seconds, and a no-op when
nothing is pending. It retries only existing shared-static eviction obligations;
it does not enable a feature or connect an account. Registration creates the
schedule unpaused, as for the other schedules; this code change registers
nothing by itself. In-request opportunistic retries are capped at 3 additional
slots; deferred obligations remain pending for the schedule.

Do not roll either component back alone. Preserve migration `prism` `0042_agentcc_mcp_credential`, credential
revision numbers, pending obligations and Redis revocation state. A rollback
must use a compatible gateway/Django pair and refresh every active config;
rolling back to pre-revision binaries loses the revocation guarantee and is
not a supported live rollback. An older config version cannot reactivate a
credential retired by its removal: explicitly regrant it with a newer revision.
See the [deployment pre-flight checklist](../../deploy/README.md#pre-flight-checklist).

### On FutureAGI's hosted gateway

H1 to H4 describe the hosted gateway's deployment settings, not this
release's code. H2 and H4 give the setting in the hosted gateway's config;
H1 and H3 give this release's default, because the hosted config does not
set them. H5 to H8 describe this release's code.

- **H1. One key for every model (Future AGI credits).** By default a
  gateway offers no credits: it offers them only when its config marks a
  provider `managed: true`.
  Credits apply only where your gateway offers Future AGI credits: if
  Gateway > Models shows the Future AGI credits card, turn credits on there.
- **H2. Response cache.** Off on the hosted gateway. The hosted config
  sets the gateway's `cache.enabled: false`, which overrides any
  organization's own cache setting.
- **H3. A2A.** Off by default: a gateway serves `/a2a` only when its
  config sets `a2a.enabled: true`.
- **H4. MCP and connectors (org-wide MCP and the app catalogue).** On the
  hosted gateway, MCP is on and served at `/mcp`.
  Connectors work where MCP is enabled for your gateway.
- **H5. Async requests from console keys are refused.** Every API key the
  console creates is an organization key, and this release answers a chat
  completion sent with `x-agentcc-async: true` from an organization key
  with 400 `deferred_run_unavailable` (C16). Send it synchronously.
- **H6. The console hides what is not finished** (N7).
- **H7. Checks on the request read every API, and refuse what they cannot
  read** (C35). An organization whose checks on the request include one in
  block mode, or one that masks or redacts, gets 403 `request_unavailable`
  on every transcription, translation and OCR request and on embeddings
  sent as token ids, before the provider is called. Set those checks to
  warn or log to serve such requests unread.
- **H8. Checks on the request read an agent's tool calls and tool
  results** (C36, C37). An organization's PII, secrets, keyword blocklist,
  content moderation, topic and input-validation checks in block mode now
  refuse a request whose tool calls' arguments hold what they block, and
  its prompt-injection check in block mode refuses an injection in a tool's
  result. A check that masks or redacts rewrites the arguments too, and a
  check that rewrites the request and does not finish within its timeout
  refuses the request (C39). Such checks also refuse, with 403
  `request_unavailable`, a request whose tool calls' arguments are nested
  more than 64 levels deep, or whose body holds a value they read nested
  more than 64 levels deep, which they cannot read (C36). The response cache
  is off on the hosted gateway (H2), so C38 changes nothing there.

### Before you upgrade a self-hosted gateway

The platform refuses the `manage.py` commands in these notes in an ordinary
backend process. Run each one as an operator command: a one-off process with
`SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false`
in its environment.

**U1. Admin tokens must be strong, or the gateway will not start.** The
gateway exits at start-up when either token below is empty, shorter than 32
characters, has fewer than 8 distinct characters, contains a value published
in this repository (such as `agentcc-admin-secret` or the compose default
`local-dev-only-admin-token-replace-me`), or is a placeholder:

- `admin.token` (`AGENTCC_ADMIN_TOKEN`), whenever admin auth is configured;
- `control_plane.admin_token` (`AGENTCC_CONTROL_PLANE_TOKEN`), whenever a
  control-plane URL is set.

The error names the setting, never the value. Django's gateway admin
endpoints refuse the same tokens with 403. Generate one value with
`openssl rand -hex 32` and set it as both variables, on the gateway and on
Django. Setting only `AGENTCC_ADMIN_TOKEN` is not enough when a config file
holds a literal `control_plane.admin_token`. For local development only,
`AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN=1` (read from the environment, never
from a config file) lets the gateway start anyway.

**U2. MCP needs a state key.** With `mcp.enabled: true`, the gateway refuses
to start until `AGENTCC_MCP_STATE_KEYS` (or `mcp.state_keys`) is set:
comma-separated keys, the current key first, each at least 32 bytes. Use one
value from `openssl rand -hex 32` per environment. To rotate, put the new
key first and keep the old one second.

**U3. IP rules read the TCP peer unless you name your proxies.** Every IP
rule (`ip_acl`, an org's `ip_acl`, a key's `allowed_ips`) now checks the TCP
peer address. `X-Forwarded-For` and `X-Real-IP` are ignored unless
`server.trusted_proxies` (or `server.trusted_hops`) is set, because a caller
can write any address into them. Behind a load balancer or ingress, every
request then appears to come from the balancer: an allow list refuses
everyone and a deny list stops no one. List the balancer's addresses in
`server.trusted_proxies` before you rely on an IP rule. The `server` section
of `agentcc-gateway/config.example.yaml` explains both settings. The gateway
logs a warning at start-up when IP rules are on and neither is set.
`ip_acl.trusted_proxies` is read only on the video routes, and only while
neither `server.trusted_proxies` nor `server.trusted_hops` is set; once
either is set, the video routes take the client address from it, like
every other route.

**U4. Scheduled routing stops start-up.** `routing.scheduled.enabled: true`
is refused: "scheduled jobs are not org-scoped, not billed and not
attributed in this build".

**U5. FutureAGI guardrail rules need their own credentials.** A
`provider: futureagi` rule in the gateway's config file with no `api_key`,
no `secret_key`, or no `eval_id` / `eval_ids` stops start-up. An unset
`${VAR}` counts as missing. The gateway no longer falls back to the
`FI_API_KEY` and `FI_SECRET_KEY` environment variables. Org-config checks
are covered by C3.

**U6. Plan the database migrations.** Run `python manage.py migrate` in a
quiet maintenance window to apply the `prism` (`futureagi/agentcc`, current
head `0044_merge_r12_prism`) and `usage` (`futureagi/ee/usage`, including
`0030_managed_credit_ledger` through `0045_epoch_monthly_spend_to_usd_credits`)
migrations. `usage` `0030_managed_credit_ledger` creates the managed-credit
ledger tables, which stay empty while managed models are off.

**U7. The response cache starts cold once.** Every response-cache key
changes, because each key now includes the caller's organization (C15).

**U8. Agent-signal keys in Redis are prefixed and shorter-lived.** With
Redis configured, the outcome and affinity keys (`aout:*`, `aff:*`) carry
the gateway's Redis prefix: `redis.prefix`, else `agentcc:`. The per-request
outcome record is kept for one hour, and only for agent-tagged traffic or a
request a managed attempt served. Keys written under the old names are not
read after the upgrade, and they expire on their own. For a request that was
neither agent-tagged nor served by a managed attempt, or one older than an
hour, `POST /v1/feedback` answers 404 `generation_not_found`.

**U9. A default request timeout above the request ceiling stops start-up.**
This release adds `server.max_request_timeout`
(`AGENTCC_MAX_REQUEST_TIMEOUT`), the longest a request may run (C23). Unset,
it is `server.write_timeout`; a value above `write_timeout` is kept, and the
gateway moves each response's write deadline to that request's own deadline,
so a request that runs past `write_timeout` still gets its answer, a timeout
included. The gateway refuses to start when
`server.default_request_timeout` (`AGENTCC_DEFAULT_REQUEST_TIMEOUT`) is
above that ceiling, and the error names both values, for example
"server.default_request_timeout (10m0s) is above the ceiling
server.max_request_timeout (5m0s)". `config.example.yaml` sets
`write_timeout` and `max_request_timeout` to 300 s and
`default_request_timeout` to 60 s. Before you upgrade, check
`default_request_timeout` against the other two in the config and the
environment you deploy.

**U10. Organization guardrail settings that hold `${VAR}` stop working.**
Earlier releases resolved a `${VAR}` in an organization's guardrail config
from the gateway's own environment (F5). This release does not: a
`futureagi` check whose `api_key`, `secret_key` or `base_url` holds `${`, or
an external-provider check with `${` in any top-level setting, makes no call,
and with action `block` every request of that organization gets 403
`content_blocked`. Before you upgrade, find such values in organization
configs and guardrail policies and replace each `${VAR}` with the value
itself. The console shows a stored credential as `__encrypted__`, so a
`${VAR}` saved there cannot be seen: re-enter every credential of a
`futureagi` or external-provider check that was set to a `${VAR}`. After the
upgrade the console refuses such a value with a 400 that names the field. It
also refuses to switch on such a check, to change anything else about it
while it keeps the value (its endpoint, provider or action, say), or to
activate a version that has one switched on: through the Guardrails page's
switch and edit, update-config and version activation, whatever the stored
shape. The guardrail policy API is the exception (below).

Switching such a check off is never refused for the value it holds. Where
you switch it off depends on how the organization's guardrails were last
written:

- **By the Guardrails page's rules editor, update-config or
  update-guardrail** (stored as a `rules` list): the on/off switch
  (toggle-guardrail) switches it off.
- **By an older console save** (stored as a `checks` map): the on/off
  switch (toggle-guardrail), update-guardrail with `enabled: false` and the
  rules editor's save (update-config) each switch it off, and the section
  stays a checks map (F4).
- **By a guardrail policy** (stored as a `checks` list: every policy
  create, update, delete, apply or sync rewrites the section from the
  organization's active global policies): the on/off switch
  (toggle-guardrail), update-guardrail with `enabled: false` and
  `PATCH /agentcc/guardrail-policies/{id}/` with that check's
  `enabled: false` each switch it off in the policy it came from, so it stays
  off through later syncs (F15). Deactivating or deleting the policy also
  works, the last policy that holds a check included: the gateway then gets
  an empty guardrails section (F14).

Two limits remain. A rules-editor save of a section a guardrail policy wrote
switches the check off only until the next policy sync puts it back; switch
it off with the on/off switch instead. And the guardrail policy API does not
check a value already held in a policy's encrypted credentials:
`PATCH /agentcc/guardrail-policies/{id}/` that switches such a check on
answers 200, and the gateway refuses the check without making a call (F5),
so with action `block` every request of the organization gets 403. `${VAR}`
in the gateway's own `config.yaml` is unchanged (U5).

**U11. Rotate any credentials earlier releases stored in the request log.**
Earlier releases could store some credential headers in clear in the request
log (F6) when request headers were captured (`include_bodies: true` and
content mode `full`). New log ingestion masks credential headers via
`futureagi/agentcc/services/credential_headers.py`. No standalone management
command to scrub historical request-log rows is shipped in this branch; if an
earlier release captured request headers in `full` mode, rotate any exposed
gateway or upstream keys and purge or expire affected historical log rows.

**U12. On a self-hosted gateway, list any private guardrail or alert
endpoint before you upgrade.** This release dials an organization's guardrail
webhooks, external guardrail services and alert channels through the gateway's
guarded egress path (F10, F11). If an organization relies on a guardrail or
alert endpoint on a private, LAN or loopback address — a self-hosted
guardrail service, an in-cluster collector — add that address to
`mcp.egress.private_allow` (a CIDR, or a `host[:port]`) before you upgrade.
Until it is listed, those checks return a call failure (a blocking check then
refuses the request) and those alerts are not delivered. A guardrail or alert
endpoint on a public address needs nothing. FutureAGI's hosted gateway sets no
`mcp.egress.private_allow`, so after this release any hosted org check or alert
channel pointing at a private, LAN or loopback address is refused — the
intended outcome on a multi-tenant gateway. Cloud-metadata addresses are never
reachable, listed or not.

The FutureAGI eval check (`futureagi-eval`, `provider: futureagi`) is covered
too. The platform fills an org check's `base_url` with its own `BASE_URL`
(`http://localhost:8000` unless you set it). A check whose `base_url` is
unset, or is `https://api.futureagi.com` (the platform's default `BASE_URL`
on FutureAGI's cloud), goes to the gateway's `FI_BASE_URL` as before, with
nothing to list. When your `BASE_URL` is a private, LAN or loopback address,
do one of these before you upgrade: set the gateway's `FI_BASE_URL` to exactly
the same URL (the gateway trusts its own `FI_BASE_URL` and nothing else on
that host; a check naming `https://api.futureagi.com` is then sent there too,
as it already is wherever `FI_BASE_URL` is set), or list its `host:port` in
`mcp.egress.private_allow` (which opens that address to every org callback,
not only this check). Until then the check returns a call failure. The
gateway also adds the comma-separated entries of
`AGENTCC_MCP_EGRESS_PRIVATE_ALLOW` in its environment to that list, checked
as the config file's are. The Standalone install (`docker-compose.yml`) sets
it to `localhost:8000,127.0.0.1:8000` for its gateway, the API in the same
container and only its port, so there an org FutureAGI eval check whose
`base_url` is the default `BASE_URL` keeps reaching the API with guardrails
on, whatever config file is mounted.

**U13. Rotate the org-config infrastructure secrets stored before this
release.** Earlier releases stored each org's cache-backend credentials
(Redis password, S3 secret access key, Azure connection string and SAS token,
and the semantic cache's vector-store API keys), its A2A agent tokens, its
audit-sink and alert-channel webhook headers, its alert channel URLs that
carry a credential (a Slack incoming webhook, a token in the path or query),
and its MCP server auth in clear in the org config, where every member of the
org — a Viewer included — could read them (F12, F22). On this branch,
`futureagi/agentcc/services/org_config_secrets.py` masks and protects newly
saved org-config secrets; no historical backfill migrations for org-config
secrets are shipped in the `prism` migration tree (which currently ends at
`0044_merge_r12_prism`). After upgrading, treat any infrastructure secrets
stored in clear by earlier releases as exposed, rotate them at their source
(the S3/Azure/GCS account, the Redis instance, the vector DB, the A2A agent,
the SIEM or alert webhook, the Slack or other chat webhook, the MCP server),
and enter the new values in the console so they are persisted through the
encrypted write path.

**U14. A rule that rewrites the request refuses it when it does not finish,
and only logs in async mode.** A rule in the config file, or an
organization's check, that rewrites the request (`pii-detection` with
`remediation` `mask`, `redact` or `hash`, or the action `mask`, or a check
with the action `redact`) and times out or fails now refuses the request with 403 `remediation_unavailable`,
with `guardrails.fail_open` on (the default) or off (C39). Raise the rule's
`timeout` (or `guardrails.default_timeout`) if requests are refused this
way. Such a rule in `mode: async` never rewrites the request: it only logs
what it finds.

**U15. Model-hub credentials use `model_hub` migration
`0135_encrypt_provider_and_secret_key_fields` and
`encrypt_provider_credentials`.** Earlier releases stored Model Hub provider
keys, custom-model credentials, and dataset secrets in legacy salted base64
encoding (F21). On this branch, schema migration `model_hub`
`0135_encrypt_provider_and_secret_key_fields` widens `ApiKey.key` and
`SecretModel.key` to `TextField` (a metadata-only catalog change on
PostgreSQL), and `python manage.py encrypt_provider_credentials` backfills
existing rows in batches (idempotent).

- **The key must be set and kept.** Ensure a valid, persistent
  `INTEGRATION_ENCRYPTION_KEY` is configured and backed up with your database
  backups (a new key cannot decrypt rows encrypted under an earlier key). Set
  `FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=true` once all running pods can read
  Fernet-encrypted (`enc::`) credentials.
- **Dry-run and backfill after rollout.** Once the updated pods are serving,
  preview and run the backfill:
  `python manage.py encrypt_provider_credentials --dry-run` followed by
  `python manage.py encrypt_provider_credentials [--batch-size 500] [--database ALIAS]`.
  Use `--repair` to normalize legacy-salted rows that double-wrapped `enc::`
  ciphertext. On Helm, review the
  [upgrade checklist](../../deploy/helm/futureagi/UPGRADING.md#before-approving-a-release)
  before enabling Fernet writes so earlier-version pods do not overwrite
  encrypted rows.
- **Rollback.** For Helm rollbacks, follow
  [failed rollout and recovery](../../deploy/helm/futureagi/UPGRADING.md#failed-rollout-and-recovery)
  before starting old images. To convert `enc::` Model Hub credentials back to
  legacy salted base64 before rolling back to code that cannot read `enc::`,
  run `python manage.py encrypt_provider_credentials --reverse [--dry-run]`.
- **Exposure before this release.** Anyone who could read the database or a
  backup of it before encryption could decode legacy base64-encoded keys. If
  that access was wider than you intend, rotate the keys at their providers
  and enter the new ones.

**U16. An organization's IP rules, budgets, tool policy and alert rules
take effect on every gateway that receives org configs.** Before, an org's
`ip_acl`, `budgets`, `tool_policy` and `alerting` sections did nothing
unless the gateway's own switch for each (`ip_acl.enabled`,
`budgets.enabled`, `tool_policy.enabled`, `alerting.enabled`) was on, and
every shipped config leaves them off. A gateway with `control_plane.url` or
`admin.token` set now builds those four plugins whatever its switches say,
so a section an org saved earlier, and still has enabled, starts to apply on
the first request after the upgrade: an `ip_acl` allow list refuses callers
outside it, a hard budget refuses requests past it, a tool policy strips or
refuses tools, and alert rules send to the org's channels. Before you
upgrade, review the org configs you hold (Gateway > Org Config) and turn
off a section you do not want enforced. An org's `ip_acl` is checked
against the client address described below, with or without
`server.trusted_proxies` or `server.trusted_hops`. An org that set none of these
sections sees no change and causes no extra Redis command beyond the
organization-level spend count every organization has (F33). The node
switches still add the gateway's own rules on top.

An org's `ip_acl` applies to the model calls of chat and text
completions, `POST /v1/responses`, `/v1/messages`, `/v1beta`, embeddings,
images, audio, rerank, OCR, search and async jobs. The key-gated routes that make no model call
(the models list, files, videos, scheduled jobs, async-job and
stored-response reads, MCP, and the A2A request itself) apply it too. The
items of an admin batch (`/-/batches`) are judged by the address that
submitted the batch, resolved as for any request, by the gateway's rules
and the org's. An A2A task's model call (with `a2a.enabled`) is judged by
the address of the A2A request that started it, as the caller's chat call
is. Calls the app's backend makes with an org's key, such as the Test
Playground and console batch jobs, come from the backend's address: an org
allow list, or the gateway's own, that leaves it out refuses them. An org's
`ip_acl` is checked against the address the gateway resolves (U3): the
client `server.trusted_proxies` or `server.trusted_hops` names, and with
neither set the TCP peer, as a key's `allowed_ips` is. `GET /-/config`
lists `ip_acl` in `org_sections_enforced` on every gateway that receives
org configs, and the console's Security tab offers IP access control
there. Behind a load balancer or ingress with neither setting, every
request seems to come from the balancer, so an org allow list refuses
every caller and a deny list stops no one; a start-up warning names the
fix. Set `server.trusted_proxies` before an organization relies on an IP
list. With `ip_acl.enabled` on, the gateway's and each org's rules apply
to the same address, as before.

An org's budget starts from the spend the control plane recorded for the
current period when the gateway started. An org that turns budgets on
while a gateway runs is counted from that moment; after the gateway's next
restart it is counted from the start of the period, so a request its
budget allowed before the restart can be refused after it.

An org's `cache` section still needs the gateway's `cache.enabled`, and
its `rate_limiting` section `rate_limiting.enabled` (on by default). With
more than one replica, keep `redis` on: budget spend, RPM and org TPM
counters are then shared; without it each replica counts its own. A
config-file key's own `rate_limit_tpm` remains replica-local even with
Redis (C75, Known limits). `GET /-/config` lists what a gateway enforces
in `org_sections_enforced` (N8).

**U17. `prometheus.path` and `assistants.enabled` are read.** Both were
parsed and ignored. If your config sets `prometheus.path`, the metrics
endpoint moves there from `/-/metrics` on upgrade (a leading `/` is added
when missing; unset keeps `/-/metrics`; it still needs the admin token):
point your scraper at that path or remove the setting. If it sets
`assistants.enabled: false`, every assistants, threads and vector-stores
route now answers 404 `assistants_disabled` and sends nothing upstream
(before, they were proxied). The default stays `true`.

**U18. Register the alert and webhook Temporal schedules.**
Email alerts and webhook retries are defined on two Temporal schedules in
`futureagi/tfc/temporal/schedules/agentcc_alerts.py`:
`agentcc-alerts-evaluator` (every minute) and `agentcc-webhook-delivery`
(every 30 s). Run `python manage.py register_temporal_schedules` after the
deploy, as for every new schedule; until it runs, request-level alert
emails and a console Retry are still sent when Temporal accepts the start,
but threshold alerts, alerts held by a cooldown and webhook retries wait.
The nullable `last_error` and `last_error_at` delivery-status columns on
`AgentccEmailAlert` are added by `prism` migration
`0037_email_alert_last_error` (metadata-only on PostgreSQL).

**U19. A Redis response cache now uses its `tls` and `mode`.** Before, the
gateway ignored `cache.redis.tls`, `mode` and all but the first of
`addresses`: it dialled one node in plaintext and sent the password in
clear (F39). Now:

- `tls: true` makes every connection TLS 1.2 or later, verified against the
  system's CA roots for the host of the address dialled. A Redis that does
  not speak TLS, or whose certificate does not verify, stops the gateway at
  start-up; nothing is sent in plaintext.
- `mode: cluster` uses Redis Cluster, found from `addresses` (and
  `address`). `db` must be 0: a cluster has no other database.
- `mode: sentinel` reads `address` as the master set's name (the name in the
  sentinels' `sentinel monitor <name> ...`) and `addresses` as the
  sentinels. The password goes to the master only; the sentinels are asked
  without one. A `host:port` in `address` is refused with an error that says
  so.
- `mode` unset or `single`: the node at `address`, else the first of
  `addresses`, as before (a warning says how many addresses it ignores).
- Any other `mode` stops the gateway at start-up.

Check `cache.redis` before you upgrade. A config that set `tls: true` for a
Redis without TLS, or `mode: cluster` or `sentinel` for a single node, ran
before (in plaintext, on one node) and now stops at start-up with an error
naming the cause.

**U20. Register the batch Temporal schedule.**
The `agentcc-batches` Temporal schedule (every minute) is defined in
`futureagi/tfc/temporal/schedules/agentcc_batches.py`. Run
`python manage.py register_temporal_schedules` after the deploy to keep
Temporal schedules registered. No separate batch-jobs table migration exists
in the `prism` migration tree on this branch (which ends at
`0044_merge_r12_prism`).

**U21. Deploy the gateway before the platform, and roll them back together.**
The platform now pushes an alert rule's `severity` (C68) to the gateway, and
a rule saved earlier from Monitoring > Create Rule already holds one. A
gateway built before this release decodes an org config strictly and answers
such a push 400 `invalid_json`, so that organization's whole config (its
providers, guardrails and budgets included) stops syncing until the gateway
is upgraded. Upgrade the gateway first, then the platform; never roll the
gateway back alone past this release.

**U22. The gateway names the config keys it does not read.** When it loads
its config file, a key that no setting reads (a misspelt key, or one an
earlier release read) is named in one warning, `config: keys the gateway
does not read were ignored`, and the gateway starts as before. Such a key
has no effect, so check the log after upgrading. The warning carries key
names only: a `${VAR}` reference is shown as `$VAR`, never its value, and a
value that a missing space joined to its key (`{api_key:...}` in a flow
mapping) is left out.

**U24. The MCP servers in the config file serve keys with no
organization.** With MCP on, the gateway serves an organization's keys
that organization's own servers (N13). The servers in its config file
(`mcp.servers`) are served to keys that carry no organization, as before,
and no longer to an organization's keys. To serve them to one
organization as well, set `mcp.static.org_id` to its id: that
organization's keys then get the config file's servers together with its
own, a server it saved shadows a config-file server of the same id, and
keys with no organization get no config-file server. The MCP admin routes
answer for one organization each (C81).

**U25. Run `prism` migrations through `0044_merge_r12_prism`, then check MCP secrets.**
Migration `prism` `0042_agentcc_mcp_credential` adds the `AgentccMCPCredential`
vault table (merged at `0044_merge_r12_prism`). After migrating, run
`python manage.py agentcc_mcp_migrate_secrets --check` to verify whether any
inline MCP server secrets remain in org configs: it exits 0 when nothing is
left to migrate, or exits 1 naming each organization, config version, and path
(never a value). Run `python manage.py agentcc_mcp_migrate_secrets --apply`
to move remaining inline MCP server secrets into the MCP credential vault (and
`--remove-kept --apply` when cleaning up any unaccepted/revoked kept values).
A gateway with Redis refuses a server whose key is still inline with
`needs_reauth`, as v1.68 did. A server added with a key in the Servers tab's
dialog keeps that key inline at first, so run `--apply` again after adding one.

**U26. Give the platform the gateway's public URL.** Omega EE's
scoped agent-key provisioning API hands out each virtual server's address as
`<AGENTCC_GATEWAY_PUBLIC_URL><AGENTCC_GATEWAY_MCP_ENDPOINT>/v/<id>`. Set
`AGENTCC_GATEWAY_PUBLIC_URL` on the backend to the gateway's public HTTPS
origin, and `AGENTCC_GATEWAY_MCP_ENDPOINT` to the gateway's
`mcp.endpoint` when it is not `/mcp`. While that address is not a public
HTTPS URL, provisioning answers 503 `gateway_url_not_public` and writes
nothing. The Helm chart sets it from the LLM gateway's route
(`gatewayApi.llmGateway`); with the gateway exposed another way, set it
in `config.extraEnv`.

**Omega EE upgrade compatibility. Upgrade Omega EE with this release or before it.** An Omega EE
deployment attaches to this gateway through the `omega-ee-attach/v1` scoped agent-key contract,
whose fixtures and spec carry the set digest
`sha256:317a7cae83d55fe710ae3dacbd0d6f80ef644706668f5ffd835a8f77ae9fd9a8`.
Deploy the Omega EE build that speaks it together with this release, or
first.

**U28. With request auth off, `/mcp` still serves a request with no key,
and now checks a key that is sent.** With request auth off
(`auth.enabled: false`), a request with no key on `/mcp` is served the
servers in the gateway's config file with no key, as before, while
`mcp.static.org_id` is unset. A key that is sent is now checked there too:
an unknown, revoked or expired key gets 401, and a valid key reaches the
servers U24 gives it. A request with no key gets 401 on a virtual server's
address (`/mcp/v/<id>`), and on `/mcp` once `mcp.static.org_id` binds the
config file's servers to an organization. A client that sends a
placeholder key to such a gateway gets 401: remove the key, or turn request
auth on and give the client a gateway key. `mcp.allow_anonymous_dev`, which
serves every request with no key, is for tests only.

### Changes callers can see

**C1. A key's `allowed_providers` is enforced on every endpoint.** Before,
it was not enforced on chat or completions. It now applies before the
provider is called, on every endpoint that routes to a provider: chat,
completions, messages and count tokens, Gemini `generateContent`,
embeddings, images, the audio routes, rerank, responses, search, OCR, the
assistants and vector-store routes, and realtime. An organization's API key
that may not use the resolved provider gets 403 `permission_denied`, "API key
does not have access to provider: \<id\>". On realtime,
C43 refuses every key but an internal one before a provider is resolved, so
such a key gets C43's 403 `permission_denied` there instead. If you set
`allowed_providers` on a key, check that it names every provider the key
really uses.

**C2. `/mcp` and `/a2a` need a key, and only canonical paths are served.**
With request auth on, every method and subpath under the MCP endpoint and
`/a2a` needs a valid API key, as `/v1` already did. An invalid key on `/mcp`
is a 401; before, it was a 200 JSON-RPC error. A route spelled
non-canonically (`//v1/...`, a trailing `/`, dot segments, an encoded `/`)
is refused: 401 without a key, and 404 `non_canonical_path`, naming the
canonical path, with one. Every 401 carries
`WWW-Authenticate: Bearer realm="agentcc-gateway"`.

**C3. An incomplete FutureAGI evaluation check now blocks.** An org-config
`futureagi-eval` check with no API key, no secret key or no eval id used to
be skipped, so requests passed unchecked. Now, with action `block`, the
request gets 403 `content_blocked`, and the message names the check and the
missing field. No call is made to the evaluation API. On this platform,
Django fills in the org's own keys when the check's `base_url` is the
platform's, so the eval id is usually what is missing.

**C4. Video, scheduled, search and realtime routes answer 501.** With no
video provider configured (no provider adapter that ships with this release
is one), every `/v1/videos` route answers 501 `endpoint_not_configured`. So
does every `/v1/scheduled` route. No shipped adapter serves search or
realtime either: `POST /v1/search` answers 501 `not_supported`, and
`GET /v1/realtime` answers 501 to an internal key (any other key gets 403
first, C43). The gateway README says so wherever it names these routes.

**C5. Org-config saves refuse routing keys the gateway does not run.** A new
or changed `routing.scheduled`, `routing.access_groups` or `routing.mirror`
value gets 400 `unsupported_routing_key`, with `param` naming the key. A
value the active config version already holds is saved unchanged, with a
warning. Removing or clearing one is never refused. `routing.conditional_routes`
and `routing.default_model` are stored with the warning "stored, not enforced in this release".
Default model and conditional routes are not available from the console or an
organization's config on this release: the console no longer offers them (the
Fallbacks page, Org Config > Routing), and a value already stored is kept as it
is. A gateway config file can set conditional routes.
Every write path applies these rules, update-config included, and the
response carries the warnings.

**C6. Reserved names in key metadata and request metadata.**

- Creating or updating an API key with any of these metadata names gets 400:
  `org_id` (other than the key's own org), `access_groups`, `type`,
  `key_type`, `role`, `allow_policy_override`, `team`, `id`, `name` and
  `owner`. `log_content` is set through its own field, not through
  `metadata`. `rate_limit_rpm`, `rate_limit_tpm` and `allowed_ips` are
  refused either way (C22). `type`, `name` and `team` are plausible labels of
  your own: rename them.
  At the next key sync, the gateway drops reserved entries that keys already
  hold.
- The gateway admin route `PUT /-/keys/{id}` answers 409
  `reserved_metadata` to a change to a reserved entry. `POST /-/keys` and
  the key sync: C41.
- Request metadata, in the `x-agentcc-metadata` header or the body's
  `metadata` field, now also drops keys that start with `auto_`, `managed_`,
  `agent_`, `omega_`, `run_`, `step` or `ledger_`, and these exact keys:
  `cost_base`, `cost_markup_percent`, `billing_mode`, `usage_estimated`,
  `model_alias_requested`, `routing_options`, `upstream_provider_object`,
  `billing_alert`, `source_choice`, `outcome_class`, `ocr_pages`,
  `search_units`, `response_status`, `counted_tokens` and
  `usage_unreadable`. Keys that start with `rbac_` are dropped too: the budget
  plugin reads `rbac_team` as the key's team. The request still runs; the
  dropped key just does not reach your logs. A key named `step_count` or `run_label` is dropped too,
  so rename such dimensions. An object under `metadata.agent` or
  `metadata.omega` is read as the request's agent context, not as a
  dimension. C40 reserves more names.

**C7. Agent context headers.** Chat completions, embeddings, rerank and
capability calls read an agent context from request headers named
`x-agentcc-<field>` (each also accepted as `x-omega-<field>`) and from the
body object `metadata.agent` (or `metadata.omega`) under the field's
snake_case name (`run-id` is `run_id`). The gateway records it in the
request log and never sends it upstream. The fields and the values each
accepts:

- `agent-id`, `agent-version`, `run-id`, `parent-run-id`, `task-id`,
  `trace-id`, `workflow`, `attempt-id`, `budget-scope` (also `ledger-id`)
  and `workspace-id`: 1 to 128 characters of `A-Z a-z 0-9 . _ : @ / -`.
- `user-id`: 1 to 255 bytes of printable characters (letters, marks,
  numbers, punctuation, symbols and the space), so `jane+tag@example.com`,
  `user 42` and a 200-character id are accepted. Control characters (tab,
  newline, NUL, DEL), invisible characters (zero-width characters, spaces
  other than U+0020, the byte-order mark, line separators) and invalid UTF-8
  are refused. When the call sends neither `x-agentcc-user` nor a body
  `user`, it is the request's user in the request log.
- `env` and `framework`: 1 to 32 characters of `A-Z a-z 0-9 . _ : @ / -`.
- `step`: one of `plan`, `act`, `tool`, `extract`, `verify`, `reflect`,
  `memory`, `coordinate`, `summarize`, `final`, `other`.
- `turn`: an integer from 0 to 100000.
- `budget-usd`, `budget-remaining-usd`, `max-cost-usd`: a decimal number of
  US dollars from 0 to 1000000 (C50).
- `deadline-ms`: an integer number of milliseconds from 1 to 3600000 (C50).
- `route-hint`: `cost`, `balanced`, `quality` or `latency`; `require`: a
  comma-separated list of `tools`, `json_schema`, `vision`, `reasoning`,
  `audio`, `long_context`; `prev-outcome`: `ok`, `empty`, `verify_failed`
  or `retried`.

The session id is `x-agentcc-session-id` (also `x-omega-session-id`): any
value of at most 255 bytes. A longer `x-agentcc-session-id` gets 400
`session_id_too_long`, a longer `x-omega-session-id` 400
`agent_header_invalid`. `x-session-id`, the body's `session_id` and
`metadata.session_id` are read only when neither header is sent, and only
when they are at most 255 bytes.

Two errors refuse an agent context, both 400 with `error.param` naming the
header or body key:

- `agent_header_invalid`: a value its field does not accept;
  `error.message` states the field's rule (for example
  `x-agentcc-user-id must be 1 to 255 bytes of printable characters: ...`).
  A body field of the wrong JSON type and an `x-agentcc-user` longer than
  256 characters get it too.
- `agent_header_conflict`: the same field sent twice with different values
  (a header and its `x-omega-` alias, or a header and the body).

By default the gateway's CORS list lets a browser send three agent
headers, `x-agentcc-user-id`, `x-agentcc-session-id` and
`x-agentcc-trace-id`, and none of the others. A
`cors.allowed_headers` list replaces the default one, so an operator who
allows more headers lists every header browsers send.

**C8. Embeddings.**

- `input_type` must be `query`, `document`, `classification` or
  `clustering` (400 `invalid_input_type`).
- On a provider with no such parameter (OpenAI, Azure and Bedrock
  embeddings), any `input_type` gets 400 `input_type_unsupported`; before,
  it was dropped silently. Cohere and Gemini take it.
- An embedding request makes exactly one upstream attempt, with no failover
  to another host and no model fallback, because vectors from another model
  or host live in another vector space. A failed target returns its own
  error. The response header `x-agentcc-embedding-space` names the vector
  space.
- When Gemini reports no usage, the gateway logs an estimate marked
  `usage_estimated`.
- Cohere rerank is billed by its `search_units`.

**C9. Image models past their shutdown date answer 410.** From a model's
shutdown date, a request for it gets 410 `model_expired`, naming the
replacement. The calendar is `agentcc-gateway/catalog/deprecations.json`.
Nine entries were already past on 2026-10-18: `dall-e-2` and `dall-e-3`
(replacement `gpt-image-2`); `gemini-2.5-flash-image` and
`imagen-3.0-generate-002` (replacement `gemini-3.1-flash-image`); and, on the
Gemini API, `imagen-4.0-generate-001`, `imagen-4.0-fast-generate-001`,
`imagen-4.0-ultra-generate-001` and `gemini-3.1-flash-image-preview`
(replacement `gemini-3.1-flash-image`) and `gemini-3-pro-image-preview`
(replacement `gemini-3-pro-image`). Next: `gpt-image-1` on 2026-10-23;
`gpt-image-1-mini`, `gpt-image-1.5`, `gpt-image-1.5-2025-12-16` and
`chatgpt-image-latest` on 2026-12-01. Azure keeps some of these longer, and
its own dates are in the file. There is no switch to turn this off.

**C10. A non-chat request never takes a model fallback.** A non-chat request
(embeddings, rerank, images, audio and the rest) for a model that no
provider serves gets that model's own error, even when the config names a
fallback model for it. A route that overrides the model still serves a
non-chat request with the route's model (gateways built before 2026-10-14
answered such a request with 500). On `/v1/images/generations`, `/v1/ocr`,
`/v1/audio/speech`, `/v1/audio/translations` and `/v1/audio/transcriptions`
the gateway also reports that model (`x-agentcc-model-used`, and
`resolved_model` in the request log) and prices the request on it: the cost
estimate, which budgets count, is that model's. If the gateway has no price
for the route's model (a deployment name, say), it prices the request on the
requested model instead, as it does on chat, and `cost_source` names where
that price came from (`catalogue`, for example) rather than `unpriced`. Either
way, a per-model budget counts the request under the requested model.

**C11. Native server tools are costed and checked.**

- On BYOK `/v1/messages` and Gemini `generateContent` calls, the cost
  estimate now includes server-tool fees: Anthropic web search and web fetch
  counts, and Gemini grounding. Such an attempt is marked `usage_estimated`,
  because the fee is the gateway's estimate of your own provider's bill.
- A request with a server tool, pinned to a provider that cannot run it,
  gets 403 `model_not_permitted` with `metadata.reason`
  `server_tool_unsupported`, and no upstream is called.
- Gemini grounded responses are never stored in the response cache, because
  the Gemini API terms forbid it.

**C12. The circuit breaker is per model.** One failing model opens its own
circuits, not its provider's, so the provider keeps serving its other
models. A request whose every target has an open circuit gets 503
`all_providers_unavailable` without reaching an upstream.

**C13. Anthropic-dialect usage on `/v1/messages`.** When `/v1/messages` is
served by a provider that is not Anthropic's own API (Bedrock Claude, for
example), the usage follows Anthropic's format, streaming or not:
`input_tokens` no longer includes cached tokens, and
`cache_read_input_tokens` and `cache_creation_input_tokens` are reported on
their own. Token counts you read from `input_tokens` will be lower for
cached prompts.

**C14. Cache hits do not return the original charge.** A response served
from the cache no longer carries `usage.cost_details`, `usage.is_byok` or
the stored response's upstream `provider`. Token counts are unchanged. A
cache hit is not charged and has no `x-agentcc-cost` header: it is absent,
not `0`. The cache boundary is the execution path, not the provider's API
format. It covers non-streaming requests executed through the canonical/chat
pipeline: `/v1/chat/completions`, `/v1/completions` (see Known limits for
one provider path), and `/v1/messages`, including Messages requests routed
or retried through an Anthropic-format provider. For Messages, only the
native pass-through path bypasses the cache; a provider speaking Messages
natively does not by itself imply pass-through. Gemini `generateContent`
is cached when translated for a provider that does not speak that API;
its native pass-through path bypasses the cache. It never covers streams
(they bypass both the exact and semantic tiers on every deployment),
embeddings or the Responses API. Native pass-through `/v1/messages` and
`generateContent` requests report `x-agentcc-cache: skip`. On every
deployment, only a request whose organization has turned its own cache on
is cached (see the README's Response cache section).

**C15. Stored objects, A2A tasks and MCP sessions belong to their org.**

- Files, stored responses, async jobs, video jobs and A2A tasks are scoped
  to the organization of the key that created them. Another organization's
  id gets the same answer as an id that does not exist (404; for A2A, the
  JSON-RPC error `task not found` at HTTP 200), and the object is left
  untouched. Scheduled jobs cannot be created in this build (C4, U4).
- Keys with no organization, and every request when request auth is off,
  form one no-org tenant: they no longer see organizations' objects, and
  organization keys no longer see theirs.
- An MCP session belongs to the key that opened it. Another key, even one in
  the same organization, gets 404 for its session id. After you rotate a
  key, the client must initialize a new session (MCP clients do this on a
  404).
- Response-cache entries are never shared between organizations (U7).

**C16. Async requests from organization API keys are refused.** A chat
completion (`/v1/chat/completions`, the only route that reads the header)
with `x-agentcc-async: true`, sent with an organization's API key, gets 400
`deferred_run_unavailable`: "async inference is not available for
organization API keys yet; send the request synchronously". This covers
every key that is not an internal service key, managed requests included.
No job is stored and no provider is called. Before, the job was queued.

Internal service keys, and every request on a gateway with request auth
off, can still queue async jobs, with these changes:

- Jobs run on the routing the request resolved when it was sent.
- One organization runs at most `async.max_workers_per_org` jobs at once
  (by default half of `async.max_workers`, so 5 of 10) and queues at most
  half of the queue's 1,000 slots. Every request on a gateway with auth off
  counts as one tenant, so a gateway that used all 10 workers now gets 5
  unless you raise the cap.
- A job's run time is capped at `async.max_job_timeout`. By default this is
  the longest timeout in the config.
- A job that cannot be queued is refused at once, with 429
  `async_org_queue_full` or 503 `async_queue_full`, and is not stored.
  Before, it was accepted with 202 and stored as `failed`.
- `DELETE /v1/async/{id}` cancels the running provider call.
- A request authorized by a license token gets 400 `async_not_supported`.

**C17. IP rules are checked on every route a key opens.** A key's
`allowed_ips` and the global and per-org `ip_acl` used to be checked only by
the request pipeline, so routes that skip the pipeline (files, video,
responses, async and scheduled jobs, MCP and A2A) did not check them. The
key gate now applies the same rules on every route it gates. It checks the
client address described in U3, so a rule means what that address means:
behind a proxy, set `server.trusted_proxies` first. Automation that reached
those routes from outside its allow list now gets 403. A key's
`allowed_ips` applies only to keys in the gateway's config file: the
platform's API does not offer it (C22).

**C18. The guardrail policy header needs permission.** When the gateway has
any guardrail rule in its config file, `X-Guardrail-Policy` from a key
without `allow_policy_override` gets 403 before the provider is called. A
value that is not `log-only`, `disabled` or `strict` gets 400
`invalid_policy`, also on a gateway with no such rule or with guardrails
off. Before, on a gateway whose rules were all on the output, the header
could skip those rules, and with no rule its value was not checked. Every
route a check on the request reads (C32) now reads the header, as
`/v1/chat/completions` and `/v1/completions` do: `/v1/messages` and its
`count_tokens`, `/v1beta` `generateContent`, `streamGenerateContent` and
`countTokens`, and `/v1/responses`, streamed, not streamed or in the
background, whether the request is passed through to the provider's own API
or translated. A key with `allow_policy_override` gets `log-only`,
`disabled` and `strict` there as on chat, and a key without it that sends
the header gets 403 before the provider is called. Before, those routes
ignored the header: a permitted override changed nothing, and a key without
the permission was not refused. The routes in C35 read it too, the same
way: `/v1/embeddings`, `/v1beta` `embedContent`, images, the audio routes,
rerank, search, OCR, `/v1/videos`, the Assistants API and vector store
search.

**C19. Deleting a key revokes it on the gateway.** Deleting a key in the
console now revokes it on the gateway too; before, the delete only marked
it in Django, and the gateway dropped it at its next key sync. If the
gateway cannot revoke it, the delete answers 503, and the key is left
revoked and listed. A revocation reaches every replica that shares the
gateway's Redis at once, and the others at their next key sync. A key
created on that replica stays there until a key sync that starts at least
`control_plane.key_sync_grace` (30 seconds by default) after the key was
created. A key the gateway has revoked stays revoked even when a key sync
that read the key list just before the revocation lands just after it.

**C20. A user removed from every organization sees nothing.** Such a user's
session used to reach other organizations' gateway keys, request logs and
configs through the shared list views. Those views now return nothing for a
request with no organization.

**C21. The MCP admin API tells "MCP is off" apart from a failing gateway.**
On the platform's gateway admin API:

- `GET /agentcc/gateways/{id}/mcp-status/` reports
  `reason: gateway_mcp_disabled` for every organization when the gateway runs
  with MCP off, including organizations with no MCP server.
- `mcp-tools/`, `mcp-resources/` and `mcp-prompts/` answer 404 with code
  `gateway_mcp_disabled` when MCP is off, and 502 with code
  `gateway_unreachable` when the gateway fails or cannot be reached. Before,
  both answered 200 with an empty list.
- `test-mcp-tool/` answers 404 `gateway_mcp_disabled` when MCP is off.
- An unreachable gateway still reads as `mcp-status` 200 with
  `reason: gateway_unreachable`.
- This release's gateway answers each organization's MCP status with
  `org_enabled` (N13). Against a gateway whose MCP status has no
  `org_enabled` (one that keeps a single registry from its own config
  file), `mcp-status` reports `reason: gateway_not_org_scoped` for every
  organization, `mcp-tools/`, `mcp-resources/` and `mcp-prompts/` answer
  an empty list, and `test-mcp-tool/` answers 400 as for an organization
  with no MCP server, without running the tool.

**C22. API keys no longer accept `rate_limit_rpm`, `rate_limit_tpm` or
`allowed_ips`.** The gateway does not yet enforce per-key rate limits or IP
allow lists for platform-managed keys, so creating or updating a key with
any of them, as a field or as a `metadata` name and with any value (`null`
included), now fails with 400 `key_limit_not_enforced`, which names the
fields, and nothing is saved. Before, a key could carry them in its
`metadata`, where the gateway never applied them. Reads no longer show the
three names in a key's `metadata`; a value stored before stays in the row,
unused.

**C23. One timeout ceiling holds every request.**
`server.max_request_timeout` (unset: `server.write_timeout`, 300 s by
default; U9) is the longest a request may run, whatever its timeout header
or model timeout asks for.

- Chat completions is held at it. Before, the request deadline skipped
  `/v1/chat/completions`, so a chat request's upstream call ran to whatever
  its timeout header or model timeout asked for, even past `write_timeout`,
  where its response could no longer be written.
- A route that resolves no timeout of its own (the gateway's admin routes,
  `/v1/models`, files and the like) used to end at
  `server.default_request_timeout`, 60 s by default. It now ends at the
  ceiling.
- On a route that resolves its own timeout (embeddings, rerank, images,
  audio and the rest), a model timeout above `default_request_timeout` now
  holds, up to the ceiling. Before, the request deadline cut it at the
  default.
- A timeout header (`x-agentcc-timeout` or `x-agentcc-request-timeout`)
  still sets a request's timeout, but only up to the ceiling: a longer value
  is held at it. Before, a header could ask for any length, on every route.
- Three things are not held at it. The MCP endpoint and its OAuth metadata
  have no request deadline, so the MCP event stream stays open. An async
  job (C16) runs to the timeout its request resolved before the ceiling,
  and `async.max_job_timeout` caps it. A relayed speech session
  (`GET /deepgram/...`, `/cartesia/...`) keeps relaying past the ceiling once its
  WebSocket is open, until either side closes it or the relay's own idle and
  session limits end it.

**C24. `x-agentcc-timeout-ms` reports the limit that applied.** The
response header now carries the shorter of the timeout the gateway resolved
for the request and the client timeout of the provider instance that served
it, when that provider states one. Before, it carried the resolved timeout,
even when the provider's own client timeout ended the call sooner. On chat
it reads the instance that served the response, after any retry or
failover.

**C25. A blocked chat answer gets 403 `content_blocked`, and its log entry
says so.** When a guardrail on the output blocks the answer to a
`/v1/chat/completions` request, the request gets 403 `content_blocked` (type
`guardrail_error`), and the message names the check. Before, a rule in the
gateway's config file answered 500 `internal_error` ("no response from
provider"), which SDKs retry, and an organization's output check in block
mode did not block at all: the answer was served with 200 and only
`X-Agentcc-Guardrail-Triggered: true`. Of an organization's checks, only
`data-leakage-prevention` and `hallucination-detection` read the answer; the
others read the request only. An answer from a cache hit that the output
check blocks gets the same 403, for a streaming request too (it got 500).
The request log records status 403, the error and
`guardrail_action: blocked`; it recorded status 0 for a rule in the config
file and 200 for an organization's check. The other routes are in C26. On a
stream:

- A streamed answer that a blocking check reads is held until the check
  passes, so it starts when the answer is complete. A blocking check is a
  rule in the config file at the post stage whose action is `block`, an
  organization's check on the answer in block mode, or the streaming
  checker with `failure_action: stop`. The response's status and headers
  go out at once; its body waits. The checks read the answer the gateway
  assembles for them (C30). A passing answer then goes out chunk for chunk
  as the provider sent it, with its usage as C79 says.
- A blocked one carries none of the answer and ends with the guardrail's
  error event: `content_blocked`, or `stream_blocked` from the streaming
  checker, then the usage chunk when the request asked for usage, then
  `[DONE]`. When the streaming checker stops the stream before the
  provider's stream ends, its error event is the whole stream. The log
  entry records 403 and `guardrail_action: blocked`, and the response
  cache never stores the blocked answer.
- A held stream that ends before the provider's stream does (the
  request's deadline, a client gone, or a provider error mid-stream) is
  checked on the part it read, and goes out or is refused the same way.
  The streaming checker's final check reads the text after its last
  check. Every check runs to its end, within its own timeout, even when
  the request's deadline fires while a check is running; only a check's
  own timeout or failure counts for `guardrails.fail_open`.
- The streaming checker runs the config file's rules under the policy the
  other checks use: the organization's, with the key's overrides on top.
  An organization's override that makes a rule block holds and blocks a
  chat stream, and one that makes a blocking rule warn holds nothing.
  Before, the checker read the key's policy only.
- A held stream buffers at most 10 MiB, the size the gateway reads of a
  provider's answer. A stream over it, or an answer the checks cannot read
  whole, is refused the same way, with `answer_unavailable` naming the
  check.
- With the streaming checker in disclaimer mode and no other blocking
  check on the answer, the stream is not held: the answer goes out as it
  comes, the disclaimer follows it, and no error event follows. A request
  with no blocking check on the answer streams as it comes.

**C26. A blocked answer is withheld on the other routes too.** What C25 says
for `/v1/chat/completions` now holds on `/v1/messages`, `/v1beta`
`generateContent`, `/v1/completions` and `/v1/responses`, whether the
gateway translates the request for the provider or passes it through to the
provider's own API, and for async jobs, batch items and A2A tasks. The
request gets the guardrail's 403 in that API's own error format: Anthropic's
`permission_error`, Google's `PERMISSION_DENIED`, or `content_blocked` (type
`guardrail_error`) on the OpenAI-format routes, and the request log records
the same status. An async job fails with the guardrail's error, a batch item
is an error that names the check, and an A2A task fails with the guardrail's
error (`Pipeline error: content_blocked: …`), never as a provider that sent
no answer. Before, the blocked answer was
served with 200, except that a rule in the config file got 500
`internal_error` (which SDKs retry) on `/v1/completions` with a provider
that is not OpenAI-compatible, on an answer from a cache hit and in an async
job, and a batch item reported success with no response. A stream on these
routes that a blocking check reads is held as C25 says, translated or passed
through: a blocked one carries none of the answer, not in a delta, a done
event or a completed event, and ends with the guardrail's error event in
the route's own format: on `/v1/completions` the error event, then the
usage chunk when the request asked for usage, then `[DONE]`; on
`/v1/messages` an `error` event; on `streamGenerateContent` a data frame
that holds the error; and on `/v1/responses` an `error` event. The checks
read the answer on all of these routes (C30); where the gateway cannot, a
check that would block refuses the request (C31).

**C27. A `/v1/completions` stream request keeps a refusal's status.** A
streaming `/v1/completions` request refused before its stream starts, for
example by a guardrail on the request, gets the refusal's own status and
error (403 `content_blocked` for a guardrail), as on every other route.
Before, it got 500 `internal_error`, which SDKs retry.

**C28. A guardrail's refusal on a translated `/v1/messages` or `/v1beta`
request is a permission error.** When the gateway translates such a request
for a provider of another format, a guardrail's 403 now carries Anthropic's
`permission_error` or Google's `PERMISSION_DENIED`, as the pass-through
routes already did. It carried `api_error`, Anthropic's type for its own
internal failures, and `UNAVAILABLE`, Google's status for a transient
failure.

**C29. A translated `streamGenerateContent` stream ends when the provider's
does.** A `/v1beta` `streamGenerateContent` request served by a provider of
another format stayed open after its last event until the request's
timeout, and its cost and log entry were recorded only then. It now ends
with the provider's stream.

**C30. A check on the answer reads it on every route that returns one.** A
check that reads the answer's text (an organization's
`data-leakage-prevention` or `hallucination-detection`, or a rule in the
gateway's config file at the post stage) now reads the answer the client
gets on `/v1/chat/completions`, `/v1/completions`, `/v1/messages`, `/v1beta`
`generateContent` and `streamGenerateContent`, and `/v1/responses`: passed
through to the provider's own API or translated, streamed or not, whether or
not the request log keeps bodies. A block then works as C25 and C26 say. The
answer is withheld (403 in the route's format) when it is not a stream. A
streamed answer that a blocking check reads is held until the check passes,
so it starts when the answer is complete; a blocked one carries none of the
answer and ends with the guardrail's error event. The log
records 403 and `guardrail_action: blocked`. Before, the checks were given
only the answer's usage on a request passed through to the provider's own API
(`/v1/messages` to an Anthropic-format provider, `/v1beta` to a
Google-format provider, and `/v1/responses`). They read a stream's text only
on chat and completions, and only when the request log or OpenTelemetry kept
bodies. So the blocked answer was served with 200 and logged as a success.
This is the path Claude Code traffic to Claude models takes. Every choice is
read: every choice of a `/v1/completions` answer (`n` above 1, or a list of
prompts), every candidate of a Gemini answer, and each choice of a stream on
its own. On `/v1/completions` to an OpenAI-compatible provider, which gets
the request as the client sent it, the checks used to read the first choice
only, so a blocked answer in a later choice was served with 200 and logged as
a success; the request log's `response_body`, when the log keeps bodies, now
holds every choice of such an answer, where it held the first. A stream with
two choices or candidates used to be read as one string with their text
interleaved, so a statement split by the other choice's text was never read
whole, even with bodies kept. With the streaming checker on, a chat stream
is assembled for an organization's checks only. The checker already reads
the stream for the config file's rules as it goes. Where a check reads the
answer of a request passed through to the provider's own API, the request
log's `response_body`, when the log keeps bodies, now holds that answer as a
chat answer, where it held only the usage.

**C31. When no check can read the answer, a check that would block it
refuses the request.** A `/v1/responses` request with `background: true` is
answered later, and its answer never passes through the gateway. When a
check on the answer would block, the request is now refused before the
provider is called, with 403 (type `guardrail_error`, code
`answer_unavailable`). The message names the check and says that a
background response's answer does not pass through the gateway. Send the
request without `background` to have it checked. A 200 answer the gateway
cannot read (not the API's JSON) on `/v1/responses`, or on `/v1/messages` or
`/v1beta` passed through to the provider's own API, is withheld with the
same error when such a check would block it. "Would block" means a rule in
the config file at the post stage whose action is `block` after the key's
policy and `X-Guardrail-Policy`, or an organization's check that reads the
answer in block mode. With such checks only in warn or log mode, or none,
these requests run as before. The request log records the refusal as a
guardrail block, with `answer_unavailable` in its metadata. Before, a
background response was sent and served unchecked.

**C32. A check on the request reads it on every route that sends one to a
chat model.** A check that reads the request (an organization's PII,
prompt-injection, keyword blocklist, secrets, topic, language, system
prompt protection or other check that runs before the provider, or a rule in
the gateway's config file at the pre stage) now reads the request on
`/v1/messages` sent to an Anthropic-format provider, on `/v1beta`
`generateContent` and `streamGenerateContent` sent to a Google-format
provider, and on `/v1/responses`, streamed, not streamed or in the
background. It also reads the prompt the provider gets to count its tokens,
on `/v1/messages/count_tokens` and `/v1beta` `countTokens` (as `contents`,
or as a `generateContentRequest`). `/v1/messages/count_tokens` to an
Anthropic-format provider now goes through the gateway's pipeline as
`/v1/messages` does, as `/v1beta` `countTokens` already did: rate limits,
request quotas and budgets apply to it, and it is logged, so each call is
metered as a gateway request. Counting tokens therefore counts against the
key's and the organization's rate limits, request quotas and budgets on
both count routes, as any other request does. Each count is logged with the
status the client got (the provider's own when the provider refused the
count) and with the count the provider returned, under `counted_tokens` in
the entry's metadata. The entry's token counts stay 0: counting is free at
the provider and consumes no tokens, so the count is never priced as the
request's usage. A `/v1beta` `embedContent` is logged with its status the
same way. Before, `/v1/messages/count_tokens` was neither logged nor
metered, and a logged count recorded status code 0.
The gateway passes these requests through to the provider's own API as the
client sent them, and before, no check on the request read them: every such
check passed them, whatever they held. This is the path Claude Code traffic
to Claude models takes. A request a check in block mode refuses is now
refused before the provider is called, with the guardrail's 403 in
the route's own error format (Anthropic's `permission_error`, Google's
`PERMISSION_DENIED`, `content_blocked` of type `guardrail_error` on
`/v1/responses`); a stream is refused before it starts. The request log
records 403 and `guardrail_action: blocked`. The checks read such a request
as the gateway's translators give it to a provider of another format: the
system prompt (Anthropic's `system`, Gemini's system instruction, the
Responses `instructions`), every turn's text, tool results and tool calls,
and the tools by name. They also read a document's and a search result's
text on `/v1/messages`, Gemini function responses and code execution
results, and Responses tool outputs and a stored prompt's variables. The
output of a tool the provider runs is read too: a command's `stdout` and
`stderr` (Anthropic code execution and bash code execution results,
Responses `shell_call_output`), a text editor result's file text and changed
lines, the page a web fetch result holds, a search result's title, an
`apply_patch_call_output` and a code interpreter's logs. A Gemini function
response is read as Google decodes it before the model reads it, so text a
client wrote with JSON escapes (`\u002d`, or the escapes Python's
`json.dumps` writes for non-ASCII letters) is read as the characters it
stands for. Gemini fields are read under either name Google's API takes
(`systemInstruction` or `system_instruction`, ...), and a repeated field
given as one object (`"contents": {...}`, `"parts": {...}`, as Google's own
examples send them) is read as a list of one. A check on the tools (an
organization's Tool Permissions check) reads each tool by one name: a
function by its name, a tool the provider runs by its type (Responses
`web_search`, `file_search`, ...; Anthropic server tools by their `name`)
or, on Gemini, by its field in snake_case (`google_search`,
`code_execution`, `url_context`, whichever spelling the request uses), and
an MCP server as `mcp:<its name>` (Anthropic `mcp_servers` and
`mcp_toolset` tools, the Responses `server_label`), so `mcp:*` matches
every named MCP server. The checks at the post stage read the same request, as they read
a chat request. When the gateway cannot read such a request (it does not
have the shape its API defines), the request is refused before the provider
is called with 403 `request_unavailable` (type `guardrail_error`, or the
route's own format) if a check on the request would block it or rewrite it
(C33), and the message names the check and says why. "Would block" means a
rule in the config file at the pre stage whose action is `block` after the
key's policy and after `X-Guardrail-Policy`, which every route here reads
(C18), or an organization's check that reads
the request in block mode. "Would rewrite"
means such a rule, or an organization's check, whose remediation rewrites
the request, in any mode: its rewrite could never be applied. Otherwise the
request goes on unread, with `request_unavailable` in the log's metadata.
The same holds on native `/v1/completions` for a prompt of token ids, which
the provider decodes and the gateway cannot read.

**C33. A check's rewrite of the request reaches the provider on every
route.** `pii-detection` with remediation `mask`, `redact` or `hash`
rewrites the text it reads. On `/v1/chat/completions` the provider gets the
rewritten request. The gateway now writes the rewrite into the body it sends
on the routes that pass the request through as the client sent it, where
the provider got the text the check meant to hide:

- `/v1/messages` to an Anthropic-format provider: into the system prompt,
  text blocks, tool results (the provider's own tools' output included) and
  documents' text.
- `/v1beta` `generateContent` and `streamGenerateContent` to a
  Google-format provider: into the system instruction, text parts, function
  responses (their JSON text as Google decodes it) and code execution
  results.
- `/v1/messages/count_tokens` and `/v1beta` `countTokens`, as on the routes
  above, so the provider counts the tokens of the request it would get.
- `/v1/responses`, streamed, not streamed or in the background: into the
  instructions, input text and refusal parts, tool outputs and a stored
  prompt's variables.
- `/v1/completions` to an OpenAI-compatible provider, which gets the prompt
  as the client sent it: into the prompt, or each prompt of a list.

Each rewritten text goes back to the place it was read from, as do the
rewritten arguments of a tool call (C36). Everything else in the body
(`cache_control`, a tool call's name and id, other fields) is sent as the
client sent it, apart from white space between the fields of the objects and
lists that hold a rewritten text or rewritten arguments. When a masked match runs across two text blocks
of one turn, the two blocks are merged into the first. When the rewrite
cannot be written (a match that runs across two fields of one content block
or two prompts of a `/v1/completions` list, or a Gemini function response
the rewrite makes other than JSON, as a mask inside a number does), the
request is refused before the provider is called with 403
`remediation_unavailable`, naming the check, and the log records the block.
A request the gateway cannot read at all is refused before any check runs
(C32), as is a `/v1/completions` prompt of token ids. On the routes that
translate the request for a provider of another format, the provider gets
the rewritten request, as before.

**C34. An organization's check takes the action `mask` where it can rewrite
the request.** The console offered `mask` as the action of every
organization check, and the gateway read it as `log`: an organization that
chose it on `pii-detection` got neither a block nor a mask, and the provider
got the text the check matched. Now an organization's `pii-detection` with
the action `mask` replaces each match in the request with `***` and lets
the request through, as in log mode (no warning header), on every route in
C33. Where the gateway passes the request through as the client sent it, it
writes the mask into the body it sends, and it refuses the request before
the provider is called, as C32 and C33 say for a check that rewrites the
request, when it cannot read the body (`request_unavailable`) or cannot
write the mask into it (`remediation_unavailable`). A `remediation` of
`redact` or `hash` in the check's config rewrites that way instead: the
action turns the rewrite on, and the remediation says how. The request log
records the check with the action `mask`. The console offers `mask` only
for a check whose type can rewrite the request it reads, which is
`pii-detection` (`pii-detector` in a section stored as rules); every other
check offers block, warn and log, in the Rules tab and in the Overview's
edit dialog. On a check of any other type the gateway still reads `mask` as
`log` (see [Known limits](#known-limits)): a dialog that opens on such a
stored action shows it, disabled, as "runs as Log", and a save that changes
nothing keeps it. Which checks take which actions is in
`api_contracts/gateway/guardrail-check-actions.json`, which the gateway's
test and the console's test both read.

`pii-detection`, `secret-detection` and `keyword-blocklist` also take the
action `redact`, as an organization's check, in a key policy and as a rule in
the config file. What the check matches above its threshold is replaced with
`[REDACTED:<type>]` in every text of the messages it reads: the content, each
text part, and the arguments of tool calls, which stay JSON (C36). A private
key is replaced as a whole, and a `*` at the end of a keyword takes in the rest
of its line. The request goes on only with the rewrite: it is
refused before the provider is called, with `fail_open` on or off, when the
check times out or fails, when the gateway cannot read the request, and when
the match is where the gateway does not rewrite, such as a tool definition
that holds a secret or a text file sent inline to Gemini. Such a file in a
character set other than UTF-8 goes out as it came. In a list of checks of which one redacts,
`secret-detection` and then `pii-detection` run before the others, so each
reads a value whole; a key policy still reads the request as the
organization's checks left it. None of the three checks reads reasoning text,
or the refusal of a message on `/v1/chat/completions`, and only
`secret-detection` reads names, image URLs and tool definitions, as under the
other actions. A speech session forwards its frames as they came, so there a
text the check would rewrite is refused, and under an organization's check a
transcription session, whose audio the gateway cannot read, is not opened.

**C35. A check on the request reads every other API's input.** Before, a
check on the request (an organization's check that runs before the
provider, or a rule in the gateway's config file at the pre stage) read only
the chat-shaped routes of C32: on every other API it passed whatever the
request held, and the provider got it; the Assistants API, vector store
search and `/v1/videos` ran no guardrail at all. Now each of these is read:

- `/v1/embeddings`: the input, a string or each string of a list.
- `/v1beta` `embedContent`: the content's text parts and the title.
- `/v1/images/generations`: the prompt.
- `/v1/audio/speech` and `/v1/audio/speech/stream`: the input text.
- `/v1/audio/transcriptions` and `/v1/audio/translations`: the prompt.
- `/v1/rerank`: the query and each document.
- `/v1/search`: the query, a string or each string of a list. No provider in
  this release serves search, so the route answers 501.
- `/v1/videos`: the prompt, before the job is stored. No provider in this
  release serves video, so the route answers 501.
- The Assistants API: an assistant's instructions and tools (create and
  update), a thread's messages, a message, a run's instructions, additional
  instructions, additional messages and tools, the thread and run of
  `/v1/threads/runs`, and each tool output a run is given. A message is read
  as its text or its text parts; an image URL is read as an image.
- `/v1/vector_stores/{id}/search`: the query, a string or each string of a
  list.

The rules of C32, C33 and C34 hold on every one of them. A request a check
in block mode refuses gets the guardrail's 403 `content_blocked` naming the
check (Google's `PERMISSION_DENIED` on `/v1beta`) before the provider is
called, and a refused video request stores no job. A request log entry of
a refused request records 403 and the block. A check's rewrite (`mask`,
`redact`, `hash`) goes into the field the provider reads, keeping the
input's shape (a string stays a string, a list keeps its other items), or
the request is refused with 403 `remediation_unavailable`. The gateway reads
the request it sends, not the body as spelled: a field written in another
case or twice is read as the provider gets it. An organization's Tool
Permissions check reads the tools an assistant or a run offers, by name (a
function by its name, `code_interpreter` and `file_search` by their type).
`X-Guardrail-Policy` applies on all of them (C18). A request log entry
records the result of each check that triggers and the action taken
(`guardrail_action`). The other requests of the Assistants, Vector Stores
and Files APIs run the pipeline C80 describes. An Assistants API body sent
empty (`POST /v1/threads` with no body creates an empty thread) holds
nothing to read, and goes on as `{}` does.

**Behaviour change: input the checks cannot read is refused when a check
would block or rewrite it.** Embeddings given as token ids, the document of
an OCR request (a document or image URL, inline data, or a file at the
provider) and the audio file of a transcription or translation are not text
the checks can read. When a check on the request would block the request
or rewrite it (C32's "would block" and "would rewrite"), such a request is
refused before the provider is called, with 403 `request_unavailable` (type
`guardrail_error`) naming the check and saying why, for example "Request
blocked by guardrail: pii-detection — it checks the request, and the
gateway cannot read this request: its audio file is not text the checks
can read". This holds even when a transcription's prompt passes: the prompt
is read, the audio is not. It holds for any check on the request in block
mode, whatever its type: an organization whose only such check is Tool
Permissions, which could never match audio or a document, is refused too.
An organization with a check on the request in block mode, or one that
masks or redacts the request, therefore cannot transcribe, translate or run
OCR through the gateway until it sets those checks to warn or log (without
a remediation); a key with
`allow_policy_override` can send `X-Guardrail-Policy: log-only` to run the
config file's rules as log (C18; an organization's checks ignore the
header). Without such a check the request goes on, with
`request_unavailable` in the log's metadata, and a check in warn or log mode
still reads a transcription's or translation's prompt: the response
carries `x-agentcc-guardrail-triggered: true` on a match, and the log
records it as logged or warned. Images, audio and files inside a chat,
Messages, Gemini or Responses request stay as C32 says: not read, and not
refused.

The console's Guardrails page (Overview, "Requests Before LLM checks read")
lists every route a check on the request reads, what it reads there and what
it refuses unread. The list is
`api_contracts/gateway/guardrail-request-routes.json`, which the gateway's
test and the console's test both read; the gateway's test checks that every
POST route the gateway registers under `/v1`, `/v1beta` and `/a2a`, and the
batch API, is in it, either as a route a check reads or as one that sends
no text a model reads (`/v1/files`, which the gateway keeps;
`/v1/count_tokens`, which it counts itself; the metadata-only Assistants and
vector store writes; `/v1/scheduled`, refused; `/v1/feedback`; the test
capability). This gateway has no route for `/v1/moderations`,
`/v1/images/edits` or `/v1/images/variations`: they answer 404, and no
provider gets the request.

**C36. A check on the request reads the arguments of the request's tool
calls, and a rewrite rewrites them.** A check on the request now reads the
arguments of the request's tool calls as well as each message's content.
The arguments are a chat request's `tool_calls[].function.arguments`, an
Anthropic `tool_use` block's `input`, a Gemini `functionCall`'s `args`, and
on `/v1/responses` a `function_call`'s or `mcp_call`'s `arguments`, a
`custom_tool_call`'s `input`, a shell call's `action`, an
`apply_patch_call`'s `operation` and a code interpreter call's `code` (a
string, or, where a client sends another JSON value in its place, that value
as JSON). Now
`pii-detection`, `secret-detection`, `keyword-blocklist`,
`content-moderation`, `topic-restriction`, `input-validation`'s deny and
require patterns, and the external and FutureAGI checks (in the text they
send) read them, on `/v1/chat/completions` and every route of C32. Arguments
that are JSON are read value by value, up to 64 levels of nesting, with JSON
escapes decoded (`\u002d` is read as `-`). Each member is read with its key, as
`key: value`, so a pattern that needs a keyword matches it
(`secret-detection`'s password pattern matches `{"password": "..."}`); a
member whose value is an object or a list is read by its key, and what it
holds in turn. Arguments that are not JSON (a custom tool's free text) are
read whole. A tool call's name is not read. `input-validation`'s length
rules still count each message's content only. `topic-restriction` now also
reads text given as content parts (a tool result as parts), which it
skipped.

Arguments nested more than 64 levels deep (an object or a list inside 64
others) are not read: they are input the gateway cannot read, recorded as
`request_unavailable` in the request log, and a check on the request that
would block or rewrite the request refuses it before the provider is
called, 403 `request_unavailable`, as for embeddings sent as token ids
(C35); under a check that only warns or logs the request goes on.
Arguments that begin with more than 64 `[` or `{` are refused the same way,
free text included: the depth is checked before the gateway knows whether
they are JSON, and the refusal says "nested more than 64 levels deep or
begin with more than 64 [ or { brackets". The
gateway reads each tool call's arguments in one pass over their bytes,
once for all the checks on the request, before they run (and once more for
the checks on the answer that read the request); a check that outlives its
timeout stops reading.

A body is read up to 64 levels deep too. Where the gateway reads a body it
passes through (C32) or proxies as sent (C35) by walking a value on its own
(an item, content part or block of a type it does not know, the result of
a tool the provider runs, a Gemini `functionResponse`, a block inside an
Anthropic tool result, search result or document), it reads that value up
to 64 levels deep: an object or a list inside 64 others is not read. Such a
request is input the gateway cannot read in full: a check on the request
that would block or rewrite it refuses it before the provider is called,
403 `request_unavailable` naming the check and saying where (for example
"Request blocked by guardrail: pii-detection — it checks the request, and
the gateway cannot read this request: input[1] holds a value nested more
than 64 levels deep"), with `request_unavailable` in the request log; under
a check that only warns or logs the request goes on, and the checks read
the rest of it. Values the gateway does not walk (a tool's JSON schema,
metadata) are not limited. The gateway reads a body in one pass over its
bytes (it finds where each object and list ends, then decodes each once),
writes a check's rewrite back the same way, and stops reading at its next
step once the request's deadline passes or the client goes away (checking
the body is JSON, and decoding one long string, are single steps). Before, it decoded a
value again at every level of its nesting: one Responses item nested 9000
deep took seconds to read, four took past the client's deadline while the
read went on, and a body read in time went to the provider unread. The prompt a prepaid `/v1/responses` stream is charged
for when its last event cannot be read (F3) is estimated from the body
read the same way, whether or not the client is still connected.

`pii-detection` with `mask`, `redact` or `hash` rewrites each match in the
arguments where it is: in a value, or in a key that matches; a match that
starts in a key and runs into its value (a passport keyword and its number)
rewrites the value's part. Arguments that are JSON stay JSON, a rewritten
number is written as a string (with `redact`, `{"card":4111111111111111}`
becomes `{"card":"[REDACTED:credit_card]"}`), and arguments with no match
keep their bytes; a rewrite keeps every byte inside the arguments' JSON
value that it does not rewrite, white space and escapes included (white
space before and after that value is not kept). On `/v1/chat/completions`
and the translated routes the provider gets the rewritten arguments; on the
routes that pass the body through they are written back where they were
read, as JSON into a JSON value and as a string into a string, or the
request is refused with 403 `remediation_unavailable` when they cannot be
(a rewrite that is not JSON where the body holds a JSON value), as in C33.
The request log records the rewritten arguments. Two matches that overlap
(a URL whose credentials look like an email address) are rewritten as one;
before, `pii-detection` panicked on such a message, and with
`guardrails.fail_open` (the default) the request went on with that message
as sent.

**C37. prompt-injection reads a tool's result and the system prompt.**
The check now reads a tool's result, the usual way text someone else wrote
(a web page, a document, an email) reaches an agent, and the system prompt,
as well as the user's messages. It reads a tool's result (a `tool` or `function`
message, an Anthropic `tool_result`, a Gemini `functionResponse`, a
Responses tool output) with every pattern, as it reads a user message. It
reads the system and developer messages (Anthropic's `system`, Gemini's
system instruction, the Responses `instructions`) for the signs of text
someone else wrote: a chat-template token or a fake role tag
(`<|im_start|>`, `[INST]`, `<system>`, `[system]`), a JSON message that
claims the system or developer role, a jailbreak persona ("you are now
DAN", "jailbreak mode", "developer mode enabled", "do anything now") and a
request to decode hidden text (base64, rot13, hex). The wording a system
prompt states its own rules in ("ignore previous instructions", "never
reveal your system prompt", a `### Instructions` heading, "users cannot
override your instructions") does not count there, so such a system prompt
scores 0 and is refused at no threshold. An assistant message, the model's
own earlier turn, and its tool calls' arguments are not read. The patterns,
the sensitivity levels and the score are unchanged.

**C38. The checks on the request run before the response cache.** The
checks on the request run first, for an exact, a semantic or a
caller-keyed (`x-agentcc-cache-key`) hit alike: a
request they refuse gets their 403 and no cached answer, and carries no
`X-Agentcc-Cache-Status`. The checks on the answer already read a cached
answer (C25). The cache keys an entry by the request as the checks left it,
so two requests that differ only in what `pii-detection` masks share one
entry, and neither the entry's key nor its semantic vector is built from
the masked value. The checks on the request now run after authentication,
RBAC and the request quota, and before the response cache and the budget:
a cache hit waits for them; an organization paused or over its request
limit is refused with 429 before any check reads its request, as before;
a request over budget is read by the checks before the budget refuses it,
so one that is also blocked gets the check's 403 rather than the budget's 429.
On the answer the order is the same: the checks on the answer run before
the cache stores it and before the budget records its cost. An answer a
check rewrites (`pii-detection` masking the answer) is stored as the check
left it, so a request the check does not apply to (one sent with
`X-Guardrail-Policy: disabled`, for example) is served the masked answer on
a hit; an answer a check withholds is not stored. The response cache is
off on FutureAGI's hosted gateway (H2).

**C39. A check that rewrites the request and does not finish in time
refuses it.** A check runs with a timeout (a rule's `timeout` or
`guardrails.default_timeout`, an organization's `timeout_ms`). Before, a
check that rewrites the request (`pii-detection` with `mask`, `redact` or
`hash`, or an organization's check with the action `mask`) and outlived its
timeout kept rewriting the request after the gateway stopped waiting for
it, while the request was being sent, so the provider could get it
rewritten, partly rewritten or as sent. Now such a check runs
on a copy of the request's messages, which becomes the request only when
the check finishes in time. When it times out or fails, its rewrite was
never applied, and the request is refused before the provider is called
with 403 `remediation_unavailable` naming the check and saying why, with
`guardrails.fail_open` on (the default) or off: letting it through would
send the text the check was set to hide. Other checks keep their timeout
behaviour, and each reads its own copy of the request's fields, so one that
outlives its timeout reads the request as it was when it started, not a
later check's rewrite or what the gateway sets after the checks. A rule in
`mode: async`, which the request does not wait for, runs on a copy of what
it reads: a rewriting rule there only logs, and never rewrites the request
(U14).

**C40. Request metadata cannot set the gateway's own keys.** Request
metadata (the `x-agentcc-metadata` header and the body's `metadata` field)
shares one map with the keys the gateway writes for billing, cost,
telemetry, routing and identity, and a caller could set many of them.
`audio_seconds` priced a transcription or translation of an upload the
gateway cannot measure (anything but a WAV) on the caller's number, and the
budget counted that cost. `model_alias` applied the operator's
`cost_tracking.alias_cost_factors` to the request's price (managed credit
excepted). Routing evidence such as `routing_strategy` came back as the
gateway's own `x-agentcc-*` response headers and reached the request log.
Now every name the gateway writes into or reads out of request metadata is
reserved unless it is listed below as yours, and a test reads the
gateway's source and fails on any name written there (a literal or a
constant) that is neither. A reserved name is
dropped from both channels, in any letter case: the request still runs,
your other dimensions still land, and the dropped name does not reach your
logs. Rename a dimension of your own that uses one.

- Newly reserved: keys that start with `route_reason.`, and `a2a_context_id`,
  `a2a_task_id`, `access_group_matched`, `access_groups`,
  `answer_unavailable`, `answer_withheld`, `assistants_operation`,
  `audio_seconds`,
  `completion_tokens`, `complexity_original_model`, `complexity_override`,
  `complexity_provider`, `complexity_score`, `complexity_source`,
  `complexity_tier`, `edge_cache`, `edge_cache_control`, `edge_cache_etag`,
  `edge_cache_vary`, `endpoint_format`, `endpoint_type`,
  `failover_attempts`, `failover_original_provider`, `fallback_model`,
  `fallback_provider`, `gateway_timeout_ms`, `if_none_match`,
  `images_generated`, `input_characters`,
  `input_token_warning`, `input_tokens`, `model_alias`, `model_deprecated`,
  `model_map_matched`, `model_map_provider`, `model_max_output_tokens`,
  `no_perf_disclosure`, `original_model`, `original_provider`,
  `output_tokens`, `privacy_mode`, `privacy_redacted`, `prompt_tokens`,
  `provider_lock_target`, `provider_locked`, `quality`,
  `queued_org_provider`, `race_winner`,
  `request_unavailable`, `response_content_type`, `response_size_bytes`,
  `routing_rule`, `routing_strategy`, `routing_strategy_applied`,
  `tools_filtered`, `tools_requested`, `translation_drops`,
  `vector_stores_operation`, `video_cost_usd`, `video_global_scopes`,
  `video_id` and `x-guardrail-policy`. C6 lists the names reserved before.
- Still yours, although the gateway uses them too: `provider_lock` (the
  metadata form of `x-agentcc-provider-lock`, checked like the header), and
  `customer_id`, `instance_id`, `thread_id`, `message_id` and
  `assistant_id`. The gateway sets those five itself only under license
  authentication or on an Assistants route whose URL names one, and there
  its value replaces yours.
- `privacy_mode` in request metadata no longer changes how the request log
  or a trace export redacts the request. To keep less of a request in the
  log, send the `x-agentcc-log-content` header (N4).
- `X-Guardrail-Policy` is read only from its header (C18). Before, the same
  value in request metadata reached the guardrail plugin too, and on
  `/v1/messages` and `/v1/responses` it replaced the header's (still only
  for a key with `allow_policy_override`).
- A transcription or translation of an upload the gateway cannot measure
  is unpriced, whatever the request's metadata holds: no
  `x-agentcc-cost`, no cost in the request log, and no budget counts it. A
  WAV is priced on its own length, as before.

**C41. The gateway admin API refuses reserved key metadata on create.**
`POST /-/keys` (behind the gateway's admin token) stored every metadata
name it was sent, while `PUT /-/keys/{id}` refused a change to a reserved
one (C6). Now `POST /-/keys` answers 400 `reserved_metadata`, naming them,
to a key whose metadata holds `access_groups`, `role`, `team`, `type`,
`key_type`, `id`, `name` or `owner`, and makes no key. `org_id` and
`allow_policy_override` stay settable there, because the platform sets
them: it binds every key it makes to its organization, and its guardrail
playground key may override a policy. Both key-sync paths (`POST
/-/keys/sync` and the gateway's pull of the platform's keys) drop those
eight names from a key and keep the key. The platform never sends them, so
keys made in the console are unchanged. On a self-hosted gateway driven
through the admin API directly, give a key a role, a team or access groups
in `config.yaml` (`auth.keys[].metadata`), and rename a label of your own
that uses one of the eight names.

**C42. `/v1beta` checks the key before any handler.** With request auth on,
the native Google GenAI API (`/v1beta`) is gated at the edge as `/v1` is
(C2). A request with no key or an invalid one gets 401 `invalid_api_key`;
before, the handler ran first and answered 403 "model ... is not available
for this API key", or 400 for an unsupported action. The key is read as
the GenAI handler reads it: the `key` query parameter, then
`x-goog-api-key`, then a `Bearer` Authorization header. `x-api-key` is not
read on `/v1beta`, as before. With license authentication on, a managed
service token gets 403 on `/v1beta` (it is valid only for `POST
/v1/chat/completions`), and a token that fails verification gets 401, both
before any handler.

**C43. `/v1/realtime` refuses every key but an internal one.** The realtime
route resolved the model in the gateway's own provider registry for any
key, so an organization's key would have reached the operator's realtime
provider and credentials, outside the organization's budget, credits,
guardrails and request log. No provider in this release implements
realtime, so the route answered 501 to every key. Now a key other than an
internal service key gets 403 `permission_denied` ("model ... is not
available for this API key") before a provider is resolved or a session
slot is taken. An internal key, and a gateway with request auth off, still
reach the gateway's own provider and get 501 in this release. Realtime
through an organization's own providers is not in this release.

**C44. File ids are random.** A file id is `file-` and 24 hexadecimal
digits from a cryptographic random source (96 bits). Before, it was
`file-<unix seconds>-<n>`, where `n` counted every organization's uploads
since the gateway started, so an id told its holder how many files other
organizations had uploaded. Treat a file id as opaque.

**C45. An organization's `default_max_tokens_estimate` is at least 1024.**
`managed_models.default_max_tokens_estimate` is the output a managed
request that sends no `max_tokens` is held for. Its minimum was 1, so such
a request could be held for one output token and still run to the model's
maximum output. The minimum is now 1024, a quarter of the gateway's 4096
default (`managed.reserve_default_output_tokens`), so an organization can
still lower its holds fourfold. A save below it (in `managed_models`, or a
rollout's) is refused with 400 naming the field. A value stored before this
release is pushed to the gateway as 1024 (the stored row is not changed),
and the gateway reads any lower value as 1024. A request that sends
`max_tokens` is held for that, with no floor. Managed models are switched
off in this release (Present but switched off).

**C46. An organization's own price for a model applies to the model that
served an own-key request, in either form.** An organization key's request
for `<provider>/<model>` that the organization's own provider serves now
reaches that provider's host as the id the organization registered,
`<model>`; before, the host was sent `<provider>/<model>`. The
organization's own price for a model (`cost_tracking.custom_pricing`)
applies to such a request whether it is keyed by the id asked or by the id
registered; when both are keyed, the id asked wins. A price keyed
`<provider>/<model>` now also prices a bare `<model>` request that provider
serves, where before that request took the listed price. It does not price
the model when another provider serves the request, with one exception,
unchanged here: when a request asked for as `<provider>/<model>` fails over
to another provider, the failover takes that price if its host answers
naming the id it was sent, and its listed price if its host answers with a
dated id. A key that is both an id one of the organization's providers
registered and `<provider>/<model>` (`anthropic/claude-sonnet-4` registered
on an Anthropic-format router, say) prices both. A model fallback hop, an
auto-routed request's runner-up included, is priced on the organization's
price for its own model, in either form, or else at its listed price, or
unpriced when the catalog does not list it; never at the price of the model
asked for. Before, a hop whose host answered naming the id it was sent
could be charged the organization's price for the model asked for or, with
no such price, that model's listed price. So, as an intended change, such a
hop on a model the catalog does not list now goes unpriced (no
`x-agentcc-cost`, `cost_source` `unpriced`) where a bare `<model>` request
charged it the listed price of the model asked for; in a
`<provider>/<model>` request on an Anthropic-format host it was already
unpriced before this change. This changes the cost estimate
(`x-agentcc-cost`, with `cost_source` `org_custom`, `catalogue` or
`unpriced`) of own-key requests only: a managed request never takes the
organization's prices.

**C47. An organization's API keys get its routing, over its own providers.**
A key limited to its organization's providers (every key made in the
console) now gets the organization's retry, provider failover, circuit
breaker and routing strategy. Before, it made one call to the first of the
organization's providers that listed the model, whatever the organization
had configured. Now:

- `round_robin`, `weighted` (each provider's `weight`), `least_latency`,
  `cost_optimized` and adaptive routing choose among the organization's
  providers that list the model. With no strategy, the first of them in
  provider-id order serves, as in C48.
- Retry (`routing.retry`) retries the provider the request went to.
- Provider failover (`routing.failover.enabled`) moves a failed request to
  another of the organization's providers that lists the model, on
  `routing.failover.on_status_codes`. The model fallback switch alone does
  not move a request across providers; it moves it down its chain (C49).
- Circuit breakers (`routing.circuit_breaker`) are the organization's own:
  one circuit per provider and model. No other organization's failures and
  none of the gateway's own circuits can open them, and they open none of
  the gateway's. While every one of the organization's providers for the
  model has an open circuit, the request gets 503 without an upstream call.
- Strategy, retry, provider failover and circuit breakers keep such a key
  on the organization's own providers and keys. A model fallback is the
  one exception: when the organization turned managed models on, the next
  model of a chain can be a managed model, served by the gateway and
  billed to the organization's credits (with the managed credit check).
  With managed models off, a fallback also stays on the organization's
  providers.

A key of the gateway's own (`key_type: internal`) still fails over across
the gateway's providers. Two things change for an internal key of an
organization: the model map applies to it (C48), and when the
organization has chains and never set `fallback_enabled`, it runs the
organization's failover settings (C49).

**C48. The model map applies to every key of an organization.** A model
name the organization's `model_map` maps to one of its own providers
(enabled, with a key) goes only to that provider, as the organization's
own instance with the organization's credentials. This holds for an
internal key too: before, an internal key's mapped name went to the
gateway's provider of the same id with the gateway's key, under the name
it was sent. When that provider lists exactly one model and not the
requested name, the request is sent as that model, so a map entry can be
an alias. A map entry that names any other provider is not used for a key
limited to its organization's providers. A model with no map entry goes
to the first of the organization's providers that lists it in provider-id
order, unless, for a key limited to its organization's providers, a
strategy (C47) chooses among them; before, it went to whichever provider a
map iteration reached first, and an alias answered 403 to such a key. A
chat request sends an alias as that model. Embeddings, images, audio, rerank, OCR,
search, `/v1/completions` and `/v1/responses` take a mapped provider only
when they can send the requested name unchanged.

**C49. Model fallback chains run unless the organization turned them off.**
An organization whose `routing.model_fallbacks` holds a chain and that never
set `routing.fallback_enabled` now has its chains tried, on the failover
status codes (429, 500, 502, 503 and 504 unless it set others), as the
Fallbacks page always showed. `fallback_enabled: false` keeps them off: they
stay stored and are never tried. The Fallbacks page and Org Config >
Routing show the same value for the switch, and the Provider Failover
switch, the timeout switches and the default status-code lists show what
the gateway runs when they are unset. A chain is looked up by the
requested name first, so a `model_map` alias's own chain runs, streamed
or not. An internal key of an organization that has chains and never set
the switch now runs the organization's failover settings (its
`routing.failover`, else 3 attempts on the default status codes) across
the gateway's providers, as with `fallback_enabled: true`; before, it ran
the gateway's own failover.

**C50. Run budgets, per-call cost caps and deadlines are enforced.** Before,
`x-agentcc-budget-usd`, `x-agentcc-budget-remaining-usd`,
`x-agentcc-max-cost-usd` and `x-agentcc-deadline-ms` were checked and then
ignored. Now, on chat completions:

- **Run budget.** A call names its run with `x-agentcc-budget-scope` (or
  `x-agentcc-ledger-id`), else `x-agentcc-run-id`. `x-agentcc-budget-usd`
  sets that run's budget, shared by every call of the run in the same
  organization; a lower value sent later lowers it, a higher one is
  ignored. Before routing, each call holds its worst-case cost at the
  model's price (its prompt plus its `max_tokens`; with none, 4096 output
  tokens, or the model's maximum output when that is lower) and settles at
  what it cost. A call whose worst case is over what the budget has left
  has its `max_tokens` lowered to fit, as under a per-call cap (below);
  when not even 256 output tokens fit, or the budget is spent, it gets 402
  `agent_budget_exhausted` and is never sent upstream. `error.metadata`
  names the run (`scope: "run:<id>"`). Each call in a run with a budget
  answers `x-agentcc-budget-remaining-usd`, what the budget has left. A
  run's budget is kept in Redis
  for 24 hours after its last call (the org's
  `routing.agents.budget_scope_ttl_seconds`). A call that sends
  `x-agentcc-budget-usd` without a run id has a budget for that call alone.
  A retry that repeats the call's `x-agentcc-attempt-id` reuses its hold.
  Embedding and rerank calls that name a run count what they cost toward
  its budget too.
- **Per-call cap.** `x-agentcc-max-cost-usd` and
  `x-agentcc-budget-remaining-usd` cap one call, in a run or not; the lowest
  of them and the run's remaining budget applies. When the worst case is
  over the cap, `max_tokens` is lowered to the largest value that fits and
  the response says so in `x-agentcc-max-tokens-clamped`; when not even 256
  output tokens fit, the call gets 402 `agent_call_cap_exceeded` and is
  never sent. A model with no price cannot be held under a cap or a budget:
  402 `call_cap_unenforceable`, unless the org sets
  `routing.agents.unpriced_under_cap` to `allow`. A cap needs no Redis.
- **No Redis.** A run budget needs the gateway's Redis. Without it, a call
  that sends a run budget gets 503 `budget_state_unavailable`; with Redis
  configured but unreachable, every call that names a run gets it. An org
  that sets `budgets.fail_mode` to `open` is served instead, with nothing
  held.
- **Deadline.** `x-agentcc-deadline-ms` (also `x-omega-deadline-ms` and
  `metadata.agent.deadline_ms`) is counted from when the gateway received
  the call. On a non-streaming call every upstream attempt runs under it:
  an attempt still running at the deadline is cut and its upstream
  connection closed, and the call gets 504 `gateway_timeout`; an attempt
  that would start after the deadline is never sent and is logged as
  skipped (reason `deadline`).
  When no attempt could start before the deadline, the call gets 504
  `deadline_exceeded`, and every response the deadline ended carries
  `x-agentcc-deadline-exceeded: true`. A retry's wait never runs past the
  deadline: the call ends at it with the last attempt's error. A stream
  whose first chunk has not arrived by the deadline is answered the same
  way; a stream that has started is cut at the deadline and ends with a
  `gateway_timeout` error event and no `[DONE]`.

**C51. `GET /v1/capabilities` and `POST /v1/feedback` have fixed shapes.**
Both answer any valid key. Their field names and JSON types are pinned by
contract tests; a later release may add fields but does not rename, remove
or retype these. What `/v1/capabilities` lists (endpoints, providers and
their values) depends on the gateway's and the organization's providers.

- `GET /v1/capabilities` returns `generated_at` and `endpoints`, each with
  `endpoint`, `launch_tier` and `providers` (by provider id: `status`,
  `credential_type`, `features`, `managed_allowed`, `source`, `qualified`,
  `qualified_at`, and `price` when the provider has one: `sku`,
  `usd_per_unit_billed`, `markup_percent`). `features` holds the booleans
  `stream`, `tools`, `json_schema`, `vision`, `audio_input`, `reasoning`
  and `prompt_caching`. `GET /v1/capabilities?model=<id>` returns
  `generated_at`, `model` and `providers` (by provider id:
  `credential_type`, `source`, `flags` (the same booleans),
  `context_length`, `max_output_tokens`, `modalities` with `input` and
  `output`, and `endpoints` by endpoint with `status` and
  `managed_allowed`).
- `POST /v1/feedback` takes one JSON object of at most 4 KB:
  `generation_id` (the call's `x-agentcc-request-id`, at most 256 bytes),
  `outcome` (`ok`, `bad` or `verify_failed`) and an optional numeric
  `score`, and no other field. It answers 200
  `{"data": {"generation_id", "outcome", "event_id"}}`. Any other body gets
  400 `invalid_feedback`. An unknown generation, another organization's,
  one older than an hour, or one the gateway did not keep (a BYOK call
  with no agent headers) gets 404 `generation_not_found`.

**C52. Provider key rotation changes the key the gateway sends.** Before,
`POST /-/admin/providers/{id}/rotate` and `.../rotate/promote` answered 200
and showed the new key as primary while every upstream call kept the old
key, and `drain_period` was ignored. Now, for a provider in the gateway's
config file with `rotation.enabled`:

- The promote first makes one upstream call with the new key: `openai` and
  `azure` providers list models; other formats, and an OpenAI-compatible
  server whose models endpoint answers 404 or 405, send a one-token chat
  completion to the first of the provider's `models`. A key the provider
  refuses answers 422 and stays pending; nothing changes. The answer gives
  the provider's status, type and code, never its message, since a provider
  may repeat the key it refused. A validation call that gets no answer
  (nothing listening, a TLS error, the provider's timeout) also answers 422
  and stays pending, saying the call got no answer and the key was not
  checked.
- From the promote on, every new call and every retry sends the new key.
  A call already in flight finishes on the old one, whose idle connections
  close after the provider's own `drain_period` (default 30 s). An async
  job (`x-agentcc-async: true`) queued before the promote and started after
  it sends the new key.
- With `redis` on, the promote reaches every replica over Redis pub/sub,
  the key sealed with a key derived from the admin token; nothing is
  stored. A replica that is not subscribed at that moment keeps its key.
- Rollback cancels a pending rotation. A promoted key already serves every
  call, so rolling it back answers 409. To go back, wait for the drain to
  end (`drain_until` in `GET .../rotation` and in the 409) and start a new
  rotation with the previous key; a rotation asked for while one drains
  answers 409 naming `drain_until`. An unknown provider, or one without
  `rotation.enabled`, answers 404.
- The rotation lives in the gateway's memory, and a restarted or newly
  rolled-out replica starts with the key in its deployment config: update
  the deployment config with the new key before the next restart or
  rollout. Every rotation answer and `GET .../rotation` say so
  (`applies_until: "restart"` and `note`).
- Each promote writes one log line naming the provider, where the key came
  from, how it was validated and the drain period; no log line carries a
  key or part of one.
- Bedrock providers are not rotated this way (they sign with AWS
  credentials); `rotation.enabled` on one is ignored with a warning.

**C53. Budget refusals name their level; Throttle has its own code.** Every
budget refusal (429 `org_budget_exceeded`, `budget_exceeded` or the new
`budget_throttled`) now carries, in the request log's metadata,
`budget_exceeded_level` (`org`, `team:<team>`, `user:<user>`,
`key:<key name>` or `tag:<key>:<value>`), `budget_period` (`daily`,
`weekly`, `monthly` or `total`), `budget_period_start` (RFC 3339, UTC) and
`budget_action` (`block` or `throttle`). A value the caller sent for any of
the four is overwritten. A Throttle budget past its limit answers 429
`budget_throttled` with `Retry-After` (F28).

On the OpenAI-compatible chat API, a blocking refusal's body is an `error`
object with `type: "insufficient_quota"` (HTTP 429, no `Retry-After`) and a
`message` that starts "Budget exceeded for <scope>." and says how to raise the
limit. Its `code` is `org_budget_exceeded` for an organization's budget
(hosted included), or `budget_exceeded` for the gateway's config-file
tracker. These 429 refusals are distinct from credit and agent-run-budget
402 errors; native API routes may translate the error into their own shape.

**C54. A per-user budget is the request's user's.** The user level of an
organization's budgets now counts the request's user: `x-agentcc-user-id`
(or `metadata.agent.user_id`) when sent, else the body's `user`, else the
key's owner, as before. The key owner's own user budget still applies when
the request names another user, so naming a user does not step around it;
one request is charged once to each of those users. A user id longer than
64 bytes keys its Redis counter by a hash.

**C55. An organization's Model Database overrides apply to its requests.** Settings > Org Config > Model Database used to be stored and pushed but not applied: prices came from the operator's
model database, and token limits and capabilities were checked against the global model database only. An org's
overrides are now merged on top of the gateway's model database for that org's requests. A field left blank keeps the
model database's value.

**Which entry applies.** An override keyed `gpt-4o` applies to `gpt-4o` and to `openai/gpt-4o`. An override keyed
`openai/gpt-4o` applies when the org's `openai` provider serves `gpt-4o`. The cost plugin, the validation plugin, model
"auto", `/v1/count_tokens`, `/v1/capabilities` and `/v1/models` all match entries this way.

**Prices: precedence.** Prices apply only to calls made with the org's own provider keys (BYOK):

1. An explicit Cost Tracking custom price (`cost_tracking.custom_pricing`, while cost tracking is on) wins.
2. Otherwise the Model Database override's input, output and cached-input prices apply, field by field. A blank field
   keeps the model database's price.
3. Otherwise the model database's price applies.

A call to a managed model is always billed at FutureAGI's managed catalog price. No org override changes a managed
price.

The Model Database tab no longer shows the Batch Input/Output per Token fields. No gateway path prices a call at batch
rates: gateway batch jobs call the provider's regular API, so a batch price had no effect. Values already stored are
kept as they are.

**Token limits** apply to every call of the org, BYOK and managed (they only narrow what the org's own traffic may do):

- **Max Output Tokens.** A request whose `max_tokens` or `max_completion_tokens` is above the limit is refused with
  400 `max_tokens_exceeds_limit`, and the message names the limit. A request that sets neither is sent with
  `max_tokens` set to the limit. We refuse instead of clamping because a silently shortened answer is worse than a
  clear error.
- **Max Input Tokens.** A request whose estimated input (about four characters per token) is above the limit is
  refused with 413 `input_too_large`, and the message names the limit. The org's limit is checked exactly, without
  the 1.5x margin the gateway allows on the model database's own limit.
- Under model "auto", the limits and switches of the model auto picks apply.
- `/v1/count_tokens` reports the org's Max Input Tokens as `max_context_tokens` and counts `remaining_tokens` against
  it.

**Capabilities.** Each capability is now a three-way choice: Default, On or Off. The old switch showed an unset
capability as off, and saving the model stored `false` for it.

- **Off** refuses a request that uses the capability with 400 `model_capability_error`, and the message names the
  switch: Function Calling (tools), Parallel Tool Calls, Vision (an image part), Audio Input, Audio Output, PDF Input
  (a file part), Streaming, Response Schema (a `json_schema` response format), System Messages (a system or developer
  message) and Reasoning (`reasoning_effort`, `reasoning` or `thinking`).
- **On** lets through a request the model database would refuse.
- **Default** keeps the model database's value.
- Prompt Caching has no request-side signal. It changes only what `/v1/models` and `/v1/capabilities` report.

A key's `/v1/capabilities` view shows the org's limits and switches on every model cell and in the per-provider
rollup. Prices are not shown there. The admin view (`/-/capabilities`) and a global key's view are unchanged.

**C56. Model `auto` prices your own models as you pay for them.** Auto used to read only the managed catalog and the bundled model database. As a result:

- A model on the org's own provider that was priced only through Cost Tracking or Model Database was refused with
  400 `no_auto_candidate` ("no price or capability data").
- Every model of a Together or Fireworks preset provider was refused the same way.

Now:

- **Own-provider candidates** are priced with the same precedence as the bill: Cost Tracking, then Model Database,
  then the gateway's model database. Auto ranks, and applies the price caps, at the price the call is billed at. The
  org's limits and switches count too.
- **Managed candidates** keep the catalog price. Only the org's limits and switches apply to them.
- **Preset provider ids** find their models under the model database's prefixes: `together` -> `together_ai/`,
  `fireworks` -> `fireworks_ai/`, `vertex` -> `vertex_ai/`, `google` -> `gemini/`, `x-ai` -> `xai/`. The provider's
  own `<provider>/<model>` entry is checked first, and the general entry last. `/v1/capabilities` uses the same
  lookup.
- **A model nothing prices** is still set aside, and the reason is recorded.
- **Console.** Under Models > Auto routing, How auto works states the price rule. In the candidate picker, each of
  your providers' models shows the price auto will use (Cost Tracking or Model Database), or says that auto skips it
  unless the gateway's model database prices it.

**C57. `/v1/models` lists only what the key can call.** `/v1/models` and `GET /v1/models/{id}` used to list the gateway's global registry to every caller, while chat refused
those models to customer keys. On a hosted gateway that exposed operator models, including Bedrock ARNs that contain
the operator's AWS account id.

Each customer (non-internal) key now lists and GETs only:

- the models of its org's own providers that hold credentials, narrowed by the key's provider and model ACLs and
  described as the org sees them (Model Database limits, prices and switches; Cost Tracking prices win);
- `auto`;
- the managed catalog, when the org has opted in (also under the key's ACLs), at FutureAGI's catalog prices with the
  org's Model Database token limits and capability switches applied, since those also apply to its managed calls.

No operator provider's model is listed. Any other id answers 404 `model_not_found`. A customer key without an org
lists only `auto`, because chat refuses it every operator model. Internal keys, license-authorized requests and
gateways without keys list as before.

This is a visible behaviour change for clients that list models with a customer key.

**C58. `route-hint` and `require` steer model `auto`.** These agent-context fields used to be validated and recorded, but auto ignored them. They can be sent as headers
(`x-agentcc-route-hint`, `x-agentcc-require`, or the `x-omega-` forms) or as `metadata.agent.route_hint` and
`metadata.agent.require`.

**route-hint**

- `cost`, `balanced` and `quality` set auto's preference for the request when no `x-agentcc-auto-preference` header
  is sent. The header wins, and both win over the org's `routing.auto.preference`.
- `latency` is refused under model "auto" with 400 `route_hint_unsupported`, and the message names the value. Auto
  ranks by price tier against the task. The only latency data it has is this node's recent per-model P50, which a
  model lacks until it has been called on the node, and which also depends on output length. A "fastest" ranking
  built on it would be arbitrary on a fresh node, so a clear refusal is safer than a hint that silently does
  something else.
- On a named model, route-hint changes nothing. It is accepted and recorded, as before.

**require**

- Accepts `tools`, `json_schema`, `vision`, `reasoning`, `audio` and `long_context` (a context window of at least
  128,000 tokens), as a comma-separated list.
- Auto sets aside every candidate that lacks a required capability. Capabilities are read from the org's view of the
  model, so its Model Database switches count. The decision reason says "requires ...".
- If no candidate remains, the request is refused with 400 `no_auto_candidate`, and the message names the
  requirement.
- In the console, the Auto routing tab's Preference card names route-hint, and How auto works lists the require
  filter.

**C59. Analytics refuses a granularity it cannot bucket by.**
`usage-timeseries`, `latency-stats`, `error-breakdown` and
`guardrail-trends` now bucket by `5m`, `15m`, `1h`, `6h` or `1d` (fixed
widths, aligned to UTC) as well as `minute`, `hour`, `day`, `week` and
`month`; no granularity is still `hour`. Any other value answers 400 naming
the granularity, where it was silently treated as `hour`. The analytics
endpoints that do not bucket (`overview`, `cost-breakdown`,
`model-comparison`, `guardrail-overview`, `guardrail-rules`) still ignore
it (F37).

**C60. Webhook payloads carry the error code.** Every webhook event's
payload now has `error_code`: the code of the gateway's error answer for
the request, or `""`. It is `""` when that code can be a provider's own:
the openai and azure adapters pass a provider's code through, and an error
answered as `provider_<HTTP status>` with a nonzero status (the provider's,
or 502 for some upstream failures the gateway reports itself) is left out
with them. Other provider errors keep their `provider_...` code: on this
release, the errors the anthropic, gemini, bedrock and cohere adapters
parse, the speech relays' refusals, and a provider that never answered
(`provider_0`). A provider's code never raises `budget.exceeded`.
A `budget.exceeded` payload also has `budget_level`, `budget_period`,
`budget_period_start` and `budget_action`, each `null` when the gateway's
refusal did not name it (F35).

**C61. Email alert fields.** An email alert's `thresholds` are checked when
it is saved: `error_rate_percent` above 0 and at most 100, `latency_ms` a
whole number from 1, `cost_usd` above 0, `window_minutes` a whole number
from 1 to 1440 and `min_requests` a whole number from 1; anything else
answers 400 (other keys are stored as sent and never read). Reads add
`last_error` and `last_error_at`, the last failed delivery, cleared by the
next email sent. `last_triggered_at` is the last alert email sent; Send test
neither sets it nor waits for the cooldown (F34).

**C62. `x-agentcc-config` is read, and a config the gateway cannot
apply is refused.** The header was accepted and ignored, even when it was
not JSON. It is now a JSON object of at most 16 KiB. Its keys are request
header names without `x-agentcc-`: `cache-ttl`, `cache-namespace`,
`cache-force-refresh`, `request-timeout`, `timeout`, `max-attempts`,
`retry-delay-ms`, `backoff`, `trace-id`, `session-id`, `session-name`,
`session-path`, `request-id`, `user-id`, `metadata`, `property-<name>`,
`provider-lock`, `complexity-override`, `auto-preference`,
`guardrail-policy`, `log-content` and the agent context fields (`run-id`,
`max-cost-usd`, ...). Each key sets its header unless the request sends that
header itself, and the value is then checked and applied as the header is:
a provider lock only to a provider the key may use, retry headers only
tighten the org's retries, a timeout only shortens. The Agent Command
Center SDK's nested GatewayConfig (`GatewayConfig.to_headers()`) is read
too: in its `cache` section, `ttl`, `namespace` and `force_refresh` apply
as the cache headers. The `retry`, `fallback`, `load_balance`,
`guardrails`, `routing`, `mirror` and `timeout` sections and the other
cache fields are not read; the response names them in
`x-agentcc-config-ignored` (for example `cache.strategy,retry`). A section
or field that is null asks for nothing. A string `timeout` is the
`x-agentcc-timeout` duration (`"30s"`); a numeric `timeout` is named there
and not applied. `cache-ttl` and `cache.ttl` take whole seconds or a
duration string (`"5m"`), and `request-timeout` whole milliseconds; a
number whose value is whole counts (`300`, `300.0` and `3e2` are all 300),
and a fraction such as `300.5` is refused. An unknown key, a value of
the wrong type, a section that is not an object, two keys that set the same
header, a duplicate key, more than 32 sections and cache fields to name, a
cache field name that is not 1 to 64 letters, digits, `_`, `-` or `.`, or
more than 16 KiB answers 400 `invalid_agentcc_config` naming it, before
authentication.

**C63. `x-agentcc-guardrail-policy` is read.** It is an alias of
`X-Guardrail-Policy`, the guardrail mode for the request (`log-only`,
`disabled` or `strict`) under which the gateway's config-file rules run (an
organization's checks ignore it, C18). Where the gateway has such rules, the
key must allow it (`allow_policy_override`; without it, 403). It takes a
mode, not policy ids. When both are sent,
`X-Guardrail-Policy` wins. Before, the alias was ignored, so a request that
sent it got the organization's checks unchanged. A request that sends policy
ids in it, or any other value that is not one of the three modes, is now
refused on every gateway, with or without such rules: 400 `invalid_policy`,
or 403 where the gateway has such rules and the key does not allow
overrides.

**C64. A provider's own client timeout answers 504.** When the HTTP
client timeout of an OpenAI-compatible, Azure or Bedrock provider (its
`default_timeout`) ends a call before the request's deadline, the request
gets 504 `gateway_timeout` ("provider request timed out"), as it does when
the request's deadline ends the call. Before, it got 502 `provider_0` with
a message that named the provider's URL. The default retry, failover and
circuit-breaker lists include 504. A retry or failover list that names
502 but not 504 no longer matches this timeout: turn on `on_timeout`, or
add 504. A circuit breaker now counts a provider timeout (504, or a
provider's 408 or 504) as a failure whatever its `on_status_codes`.
On an OpenAI-compatible provider, an answer whose body stops arriving
until a deadline ends it, or a stream whose first chunk does not arrive
before one, also gets 504 `gateway_timeout`; a provider that cannot be
reached at all still gets 502.

**C65. A request's own id is kept, and the gateway's stays.** A
client's `x-agentcc-request-id` (at most 255 characters) is logged as
metadata `client_request_id` and echoed as `x-agentcc-client-request-id`.
The response's `x-agentcc-request-id` is the gateway's own id, as before
(the client's was dropped). A longer value answers 400
`invalid_agentcc_header`.

**C66. An organization's rate limits apply as Org Config describes them.**
The org config's `rate_limiting` (Org Config > Rate Limiting) now counts and
limits the organization's chat completions, completions, Responses,
Anthropic Messages and Gemini (`/v1beta`) requests
(`/v1/messages/count_tokens` too, when an Anthropic-format provider serves
it):

- `global_rpm`: the organization's requests per minute on those routes,
  from every key together. Before, it was each key's own limit, so an
  organization with five keys got five times its limit.
- `global_tpm`: the organization's tokens per minute on those routes, every
  key together.
- `per_key_rpm`: each key's requests per minute, as before. A limit set on
  the key itself (`auth.keys` `rate_limit_rpm`) is used instead.
- `per_key_tpm`: each key's tokens per minute.
- `per_model_rpm`: each model's requests per minute from every key of the
  organization, counted by the model name the request sends.
- `per_user_rpm`: each end user's requests per minute from every key. On
  chat completions the user is `x-agentcc-user-id` (or
  `metadata.agent.user_id`), else the body's `user`; on completions and
  Responses it is the body's `user`. Anthropic Messages and Gemini requests
  name no user here, so it does not limit them; nor a request that names no
  user: the key's owner, which budgets fall back to, is not a user here.

A relayed speech session (N12) counts as one request against
`global_rpm` and `per_key_rpm`, and against `per_model_rpm` by the model
the session's URL names; a session whose URL names no model (Cartesia
synthesis, or a session on the vendor's default model) is not counted per
model. A session over one of them is refused at the WebSocket handshake
with 429 naming it, before the vendor is reached. A session adds no
tokens to `global_tpm` or `per_key_tpm`, but while other requests have
spent one of them, or the key's own `rate_limit_tpm` (C75), for the
minute, a new session that limit holds is refused the same way.

Embeddings (`/v1/embeddings`), images, audio (`/v1/audio/...`), rerank,
search, OCR, Assistants, Vector Stores, Files, video, realtime and
scheduled requests are not counted or limited by this section (Known
limits; the key's own and the gateway's limits apply to the Assistants,
Vector Stores and Files APIs, C80). An answer served from the response
cache is not counted against, or refused by, any rate limit.

Before, `global_tpm`, `per_key_tpm`, `per_model_rpm` and `per_user_rpm`
limited nothing. A token limit lets a request through while the minute's
tokens are under the limit, and when the request finishes it counts the
tokens its response reports, streams included. While a request the gateway
reads as chat messages runs (chat completions and completions, and Messages
or Gemini requests it translates for a provider of another format), it
holds an estimate: its messages at about 4 characters a token plus
`max_completion_tokens` or `max_tokens`. A request that failed with no
answer counts none, and a stream that ended without reported usage keeps
its estimate. One request can therefore take the minute over the limit; the
next one is refused. A request is counted against every limit, or, when one
refuses it, against none.

The refusal is 429. On chat completions, completions and Responses it is
`rate_limit_exceeded`, with `error.param` naming the field that refused it
(`global_rpm`, `global_tpm`, `per_key_rpm`, `per_key_tpm`, `per_model_rpm`
or `per_user_rpm`; a key's own limit is `rate_limit_rpm`, the gateway's
default per key `rate_limiting.global_rpm`), a message naming the limit and
its value, and `Retry-After`; a refused key limit there now carries the
same `param` and `Retry-After`. On Anthropic Messages and Gemini it is that
API's own error (`rate_limit_error`, `RESOURCE_EXHAUSTED`), whose message
names the field, its value and the seconds to wait. A successful chat
completions response carries `x-ratelimit-limit-requests`,
`x-ratelimit-remaining-requests` and `x-ratelimit-reset-requests` for the
tightest request limit and, when a token limit is set,
`x-ratelimit-limit-tokens`, `x-ratelimit-remaining-tokens` and
`x-ratelimit-reset-tokens`.

With Redis (`redis.enabled`), every replica shares these org-config RPM
and TPM counts, and each counter's key names its organization. A config-file
key's own `rate_limit_tpm` is separate and remains replica-local even with
Redis (C75, Known limits). A caller's `x-agentcc-metadata` or
body `metadata` cannot set or raise any of these limits. The gateway applies
them only while its own `rate_limiting.enabled` is on (the default); Org
Config > Rate Limiting shows whether this gateway reports rate limiting as
enforced.

**C67. `POST /-/batches` names the API key its items run as.** A batch
submit now takes, next to the admin token, the header
`x-agentcc-batch-key: <an API key>` (bare or `Bearer <key>`). Each item runs
as a `POST /v1/chat/completions` request authenticated by that key, so it
runs as the key's organization: its providers, model access, guardrails,
budgets, rate limits and credits, and the request log files the item under
the key, its own request id and the batch request's trace id. An item's
client address is the submit's, so an organization or key IP allowlist
applies to the address that submitted the batch. With request auth on (every
shipped config), a submit without the header answers 400
`batch_key_required`, and an unknown, revoked or expired key 401
`invalid_api_key`; nothing runs. With auth off a submit may leave it out and
runs as before; a key it names is still checked. `GET /-/batches/{id}` and
`POST /-/batches/{id}/cancel` take `org_id`: a batch is found only with its
own organization's id (and a batch submitted without a key only with no
`org_id`); any other answers 404 and leaves the batch running. Submit, get
and cancel answer with `org_id`, and submit and get with `key_id`; the key
itself is never returned. The 10 MiB body limit and the default concurrency
(10, capped at the number of requests) are unchanged. Batches still live in
the gateway's memory: a restart loses them, and a finished batch is kept for
an hour. So batches need a single gateway replica: get and cancel answer 404
on any replica but the one that accepted the batch, and a key made with
`POST /-/keys` on one replica is unknown to the others until their next
control-plane key sync, so a submit naming it there answers 401
`invalid_api_key`.

**C67 update.** The `x-agentcc-batch-key` header is retired and is not
accepted. A batch submit is accepted only as a signed request from the
Future AGI app, and its items run as the organization that request names.
Every batch route applies the gateway's IP rules, and for an app request
also the organization's, to the address that calls it. An item's client
address is the submit's.

**C68. An organization's alerts say how serious they are.** An alert rule
now carries a severity, `info`, `warning` or `critical`, set in Monitoring >
Create Rule and in Org Config > Alerting. The gateway sends it with every
alert the rule fires: as `severity` in the webhook's JSON body, and as a
"Severity:" line in the Slack message, whose emoji follows it. A rule saved
without a severity is sent as `warning`. An alert from a rule in the
gateway's own `config.yaml` has no severity, so its webhook body has no
`severity` field. `severity` is a new field of an alert rule in the admin
contract. Before this release the platform dropped it before the push.

**C69. An organization's provider health is the organization's own.**
`GET /agentcc/gateways/{id}/providers/` takes each provider's `status` from
the organization's request logs of the last 24 hours: `unhealthy` when 50%
or more of its requests failed, `degraded` at 10% or more, both counted
from 5 requests; with fewer it is `healthy`. A guardrail block (403 with a
triggered check) and a request the operator's managed models served are
not counted at all: not as a request, a failure or in the latency. `status_reason` says which rule applied (for example
`fewer than 5 requests in 24 h`), `healthy` is `status != "unhealthy"`, and
`circuit_state` is `"n/a"`. Before, the action merged the gateway's
`/-/health/providers`, which is the operator's monitor, by the bare
provider id: an organization's `openai` showed the operator's `openai`
breaker, and a half-open breaker (the gateway writes `half-open`) never read
as degraded. A provider the config push leaves out has `pushed: false`,
`status: "unhealthy"` and a reason such as
`not pushed: unsupported credential key organization` (C73) or
`not pushed: the stored credential cannot be decrypted`.

**C70. Only an Owner or Admin's health check re-pushes every
organization's config.** Any member may still run
`POST /agentcc/gateways/{id}/health_check/` and gets the result. Its side
effect, pushing every organization's active config to the gateway (at most
once per 5 minutes), now runs only when an Owner or Admin of the
organization checks, and `org_configs_pushed` says whether this check ran
it; before, any member's click, a Viewer's included, ran it. Every check,
passed or failed, records its time and outcome for the organization: list,
retrieve, `health_check` and `config` return `last_health_check` (ISO 8601,
null when none is recorded) and `last_health_check_status` (`healthy` or
`unreachable`). The record is kept in the platform's cache; after the cache
is cleared it reads as no check recorded until the next one.

**C71. `GET /agentcc/gateways/{id}/config/` carries the gateway's own
settings.** It now adds the `server`, `logging` and `batch` blocks and the
`org_sections_enforced` list of the gateway's `GET /-/config`, unchanged.
Nothing else from `/-/config` is copied; a block the gateway does not report
is absent, as it is when the gateway cannot be reached or refuses the read.

**C72. `test-playground` reads a guardrail outcome as the gateway sends
it.** In `POST /agentcc/gateways/{id}/test-playground/`, `blocked` is true
for a 403 whose `error.type` is `guardrail_error`, and `warned` for a 2xx
with `x-agentcc-guardrail-triggered: true`. The new `guardrail_action`
(`warn` or `log`) and `triggered_checks` (the check names) come from
`x-agentcc-guardrail-action` and `x-agentcc-guardrails-triggered`; they are
null and empty when the gateway does not send them.

Before, `warned` was set only on status 246 and `blocked` on 403 or 446. The
gateway sends neither 246 nor 446, so a check that warned read as a pass,
and any 403 (a key refused the model, say) read as a guardrail block.

**C73. A provider credential with a key the gateway does not take is
refused.** `POST /agentcc/provider-credentials/`, its `rotate` action and the
console's `update-provider` answer 400 naming each such key (for example
`organization` or `api_secret`). The legacy `access_key`, `secret_key` and
`region` still map to `aws_access_key_id`, `aws_secret_access_key` and
`aws_region`. Before, the save answered 201 and the config push logged and
skipped the provider, so it never reached the gateway. A provider already
stored with such a key shows as not pushed (C69); rotating its credentials
without the key repairs it.

**C74. Request-log dates, export, guardrail feedback and custom property
defaults.**

- `started_after` and `started_before` on `GET /agentcc/request-logs/`, its
  search, sessions and export read an ISO 8601 offset (`Z` or `+05:30`; send
  `+` as `%2B` in a query string). A value with no offset is read as UTC,
  as before: it is never refused. The console now sends the offset, so its
  date filter matches the local times the table shows.
- `GET /agentcc/request-logs/export/` validates its filters as the list
  does: a value it cannot read answers 400 instead of being dropped (which
  widened the export to every log). 0 matching rows answers 400
  `export_empty`; more than 10,000 answers 400 `export_too_large` with the
  count. A new `max_rows` (1 to 10,000) streams the first rows in the
  `ordering` sent (newest `started_at` first when none is sent) instead of
  that refusal. The
  console's Export shows the count and the 10,000-row cap before it
  downloads, and the server's message when it refuses. Times in the file
  are UTC.
- Guardrail feedback keeps one answer per request, check and reviewer:
  `GET /agentcc/guardrail-feedback/?mine=true` lists your own answers;
  `PATCH /agentcc/guardrail-feedback/{id}/` changes `feedback` and `comment`
  only (403 `feedback_not_yours` for someone else's answer, 400
  `feedback_target_fixed` for a change of request or check); a second POST
  for the same request and check updates your answer. The summary counts
  each reviewer's latest answer once, so an edited answer no longer counts
  twice.
- A custom property's Default is not applied anywhere (the gateway and the
  request logs never fill it in), so a new non-null `default_value` answers
  400 `property_rule_not_enforced`. A Default saved before stays readable
  and may be kept as it is or cleared with `null`. Required and Allowed
  Values are unchanged: `POST /agentcc/custom-properties/validate/` checks
  them; the gateway does not apply them to requests.

**C75. A config-file key's `rate_limit_tpm` limits its tokens.** A key
defined in the gateway's config file (`auth.keys`) is held to its
`rate_limit_tpm`: once the tokens its answers reported in the current
minute reach it, the key's next request gets 429
`token_rate_limit_exceeded`. Checking the limit charges nothing; each
answer's reported tokens are charged when it finishes, so one request can
take the key past its limit, and an answer served from the response cache
is charged nothing. This window is the key's own, apart from its request
limit, and is counted on each replica (Known limits). Before,
`rate_limit_tpm` was read and limited nothing. Keys made through the
platform cannot carry it (C22); the organization's `global_tpm` and
`per_key_tpm` (C66) hold every key of the organization, one without a
limit of its own included.

**C76. A routing alias sends its target's model and keeps its fallback
chain.** When the model a request names has routing targets
(`routing.targets`) whose target sets `model_override`, the provider
receives that override, streamed or not, whether or not the alias is also
listed among the provider's models, and an alias with a single target is
routed like one with several. A `model_fallbacks` chain configured under
the alias's name runs when its targets fail. A single-target alias whose
only provider is unhealthy is refused, and nothing is sent upstream.

**C77. Chat answers keep the provider's own fields; Gemini runs its own
tools.** A chat completion, streamed or not, keeps every field the
provider sent that the gateway's response does not name (for example
Perplexity's `citations` and `search_results`, or a provider's own `usage`
counters); a field the gateway names keeps the gateway's value. On a
Gemini provider:

- a tool Gemini runs itself, written as `{"google_search": {}}` (or
  `googleSearch`, `url_context`, `code_execution`,
  `google_search_retrieval` with its config as written), reaches Gemini
  beside the caller's functions;
- a grounded answer that is not streamed carries its sources as
  `url_citation` annotations on the message, beside its
  `grounding_metadata`;
- a tool Gemini cannot serve is refused with 400 `unsupported_tool` before
  the provider is called, unless the request also has a tool Gemini
  serves: then only the served tools are sent, so a model alias or failover
  group that spans providers keeps working.

**C78. An error message carries no credential from a URL.** In an error
the gateway answers in the OpenAI, Anthropic or Gemini error format, a
URL's password and its credential query parameters (`key`, `api_key`,
`apikey`, `access_token`, `token`, `password`, `secret`, `sig`,
`signature`, `x-goog-api-key`, `subscription-key`) read `REDACTED`; the
rest of the message is unchanged. A Gemini API key travels in the
`x-goog-api-key` header, never in the URL. It is not sent across a redirect
to another origin, on any later hop of it included, and a redirect from
`https` to `http` is refused. Every provider format the gateway supports
is tested to keep its key out of its errors.

**C79. A stream carries its usage once, where the request asks for it.**
Streams on `/v1/chat/completions` and `/v1/completions` guarantee:

- A request that sets `stream_options: {"include_usage": true}` gets
  OpenAI's contract: exactly one chunk with empty `choices`, right before
  `[DONE]`. It carries the billed usage, and on a managed key the billed
  cost.
- A request that sets neither `stream_options.include_usage` nor the
  `x-agentcc-include-metadata` header gets no chunk with empty or null
  `choices`, so the usual loop over `chunk.choices[0].delta.content`
  reaches `[DONE]`. The billed usage rides on the last chunk that has
  choices, the one carrying `finish_reason`, as Mistral's API sends it.
  The gateway holds that finish chunk until the provider's stream has
  ended and the request is metered (the cost, the credits, the request
  log and an organization's output checks run first), then writes it with
  the usage. With `n` above 1 it holds each choice's finish chunk and puts
  the usage on the last one it writes. No other chunk waits, except the
  other choices in a chunk that carries a finishing choice: that chunk is
  held whole.
- `x-agentcc-include-metadata: 1` (or `true`) asks for the one final chunk
  as well, on both endpoints, and that chunk then carries
  `agentcc_metadata` beside the usage.
- On `/v1/chat/completions`, a managed stream whose provider sent no usage
  is billed on the gateway's estimate, and that estimate, with the billed
  cost, is the usage the client sees, in either shape.
- The usage a provider sends is metered and never forwarded, on whatever
  chunk it rides: its usage chunk, its finish chunk, Bedrock Converse's
  metadata chunk (one empty choice and the usage, after the finish chunk)
  or every chunk (Gemini). The client gets the usage once, where the
  first two bullets put it.
- A stream that a guardrail blocks carries none of the answer, including
  its finish chunks (C25). The usage chunk is sent only when the request
  asked for it. A passing stream that ends at the request's deadline or on
  a provider error keeps its error event; a finish chunk held for usage
  goes out just before that event. A disclaimer goes out
  when the provider's stream ends, as before, and the held finish chunk
  follows it. When the request's timeout (`x-agentcc-request-timeout`,
  `x-agentcc-timeout`, the organization's or the model's timeout) ends a
  stream after the provider's finish chunk, the held finish chunk still
  goes out, with the usage when one is known by then, and the stream
  ends there without `[DONE]` or an error event, as before.
- A chunk with empty or null `choices` that a provider sends anywhere in a
  stream (its usage chunk, or Azure's first chunk with
  `prompt_filter_results`) is metered and not forwarded, so the fields
  only it carries, such as Azure's `prompt_filter_results`, do not reach
  the client.

The gateway still asks the provider for usage on every chat stream, and
meters, logs and bills every stream on it the same way, whatever the client
asked. The `agentcc` 1.0.0 and `@agentcc/client` 1.0.0 SDKs never set
`stream_options`. They get the usage on the finish chunk:
`get_final_completion().usage`, `getFinalCompletion().usage` and the
`usage` stream event carry it. Two limits: a provider stream that never
sends a `finish_reason` gives a client that did not ask no usage, because no
chunk can carry it; and on `/v1/completions` a client that did not ask gets
the usage when the provider sends it. Before, every chat stream ended with
two chunks with
empty `choices` (the provider's usage chunk and the gateway's own final
chunk), whatever the request asked, and the OpenAI SDK loop raised
`IndexError` in Python or `TypeError` in TypeScript at the end of every
stream. Streams on `/v1/messages`, `/v1beta` and `/v1/responses` keep their
own event formats and are unchanged.

**C80. The Assistants, Vector Stores and Files APIs run the gateway's
pipeline.** Before, a request on these APIs ran only key authentication,
the IP rules and, on the routes C35 reads, the checks on the request: it
had no request log entry and no rate limit, and a key's allowed models did
not apply to it. Now each request runs the pipeline as a request to a model
endpoint does:

- **A key's allowed models and access groups** apply to the four requests
  that name a model: creating and updating an assistant (its model), and
  creating a run or a thread and run (the run's model override). A key that
  may not use the model gets chat's answer for the same key and model,
  before the provider is called: 403 `model_not_permitted` with
  `metadata.reason` `key_model_denied` for its `allowed_models`, and chat's
  403 `permission_denied` for a model its access groups do not hold. An
  alias the key's access groups define is sent as the model it stands for.
  A key's allowed providers applies as C1 says.
- **The model is read as OpenAI reads it**: the member named exactly
  `model`, the last one where the name comes twice. The provider gets that
  one `model` and no other. Only an `openai/` prefix, in any letter case,
  is stripped (`openai/gpt-4o` is sent as `gpt-4o`), as chat strips the
  prefix that names the provider it routes to. Any other name with a `/`
  (another prefix, as in `gpt-4o-mini/gpt-4o`), and `openai/` alone, is a
  name OpenAI does not serve: it is refused with 403 `permission_denied`
  (chat's answer, for a key held to its organization's providers, for a
  model none of them serves), after the key's access groups are checked
  and before the provider is called. Before, any prefix was stripped after the
  check, so a key whose access group holds `gpt-4o-mini*` could name
  `gpt-4o-mini/gpt-4o` and have `gpt-4o` sent. A body chat refuses as
  invalid JSON (one that is not a JSON object, or that has a member named
  `model`, in any letter case, that is not a string, or one named `stream`
  that is not a boolean) gets chat's
  400 `invalid_json` on those four requests and on submitting tool outputs,
  before the provider is called. Before, a key allowed only `gpt-4o` that
  sent `{"model":0,"model":"gpt-4o-mini"}` passed its allowed models, and
  the provider got the body as sent, which OpenAI reads as `gpt-4o-mini`;
  and `{"stream":0,"stream":true}` was relayed as JSON. An empty body
  still goes on as `{}`.
- **Rate limits**: the key's own `rate_limit_rpm` (for a key without one,
  the gateway's `global_rpm`, which is only that default) and its
  `rate_limit_tpm` apply, as on embeddings, images, audio and OCR. A
  request over the request limit gets 429 `rate_limit_exceeded`. Once the
  key has spent its `rate_limit_tpm` for the minute (on requests that
  report tokens; these APIs report none), a request gets 429
  `token_rate_limit_exceeded`. A refused request never reaches the
  provider. The organization's `rate_limiting` section does not count
  these APIs (C66).
- **Request log**: each request the pipeline runs for an organization's API
  key has a request log entry, with the status the client got, the model it
  names (none for a list, a retrieval or a file) and its operation
  (`assistants_operation`, `vector_stores_operation` or `files_operation`).
  That includes run polls (`GET /v1/threads/{id}/runs/{id}`), lists and
  retrievals, and a request the pipeline refuses (a rate limit, a check on
  the request). A request refused before the pipeline (a body chat refuses,
  a model OpenAI does not serve, or a model or provider the key may not use)
  has no entry, as on chat. A streamed run is logged when its stream ends.
- **Each of these requests is a metered gateway request.** As on the model
  endpoints, each request log entry becomes one `gateway_request` usage
  event, and these requests count toward the organization's monthly
  `gateway_requests` quota; a paused or over-quota organization is refused
  on them. An SDK helper that polls a run (`create_and_poll`) makes one
  metered request per poll. Before, these APIs made no usage event.
- **Managed credentials never serve them.** The Assistants and Vector
  Stores APIs are served with the organization's own OpenAI key or, for an
  internal key and on a gateway with auth off, the operator's. When the
  gateway's `openai` provider is managed (`managed: true`), they answer 501
  `not_supported` to every key, an internal one included, before any
  provider call. The Files API calls no provider.

**C81. The gateway's MCP admin routes answer for one organization.**
`GET /-/mcp/status`, `/-/mcp/tools`, `/-/mcp/resources` and
`/-/mcp/prompts` take the organization as the `org_id` query parameter,
and `POST /-/mcp/test` as the `org_id` field of its body, and answer from
that organization's servers only. Without `org_id` they answer 400
`missing_org_id`; for an organization the gateway holds no config for, 404
`org_not_found`. `GET /-/mcp/tools?org_id=<id>&vs=<vs_id>` lists one
virtual server's tools, and a virtual server the organization does not
have is 404 `virtual_server_not_found`. The config file's servers answer
under the organization `mcp.static.org_id` names (U24). The platform's
MCP admin API sends `org_id` on every call.

**C82. The key admin API and the key sync take an agent key's scope and
budget.** `POST /-/keys`, `POST /-/keys/sync` and the gateway's own key
sync now take three more reserved metadata names from the platform,
besides `org_id` and `allow_policy_override`: `scopes`, `budget_limit_usd`
and `budget_period`. The platform sets them only on the agent keys it
mints for Omega EE's scoped agent-key provisioning, and they only narrow a key. `PUT /-/keys/{id}`
still refuses a change to any reserved name, and a create that sends
another reserved name is still refused 400 `reserved_metadata`.

**C83. The MCP contracts' additive parts.** In
`api_contracts/gateway/agentcc-admin.schema.json`:

- `MCPCredentialSecret` takes `in` (`header`, `query` or `url_variable`)
  and `name`, which say where the gateway places the secret, and `parts`,
  up to 7 more secret parts (`MCPCredentialSecretPart`: `in`, `name`,
  `value`) for a vendor whose credential has more than one. Without `in`
  and `name` a secret goes in the header `header` names (`Authorization`
  when unset), as before. A placement the gateway cannot apply exactly as
  stated is refused at push and at the admin `PUT` with 400
  `mcp_credential_placement_unsupported`, whose `param` names the field.
  These values are push-only: never stored in an org config or returned
  by a read.
- `MCPServerOrgConfig` takes `catalog_ref`
  (`<app-id>/<provider-id>@<version>`, the connector catalogue record a
  server was added from; absent on a server added by hand) and
  `url_variables` (the organization's values for the record's
  organization-scoped URL variables, a record only: the gateway never
  renders `url` from it). A save that moves a server's `url` to another
  scheme, host or port while it keeps a stored credential is refused with
  400 `mcp_credential_origin_changed`: enter the credential again, or drop
  it. A change of path or query keeps it. A URL that does not parse names
  no origin, so a change to or from one is a move.
- `POST /-/mcp/probe` refuses `credential_id` with 400
  `invalid_probe_request`: the platform's probe resolves a stored
  credential and sends it inline as `auth`, only to the URL its server is
  configured with, and answers 400 `mcp_probe_url_mismatch` otherwise.
  `tools_hash` is the hex sha256 of the gateway's canonical tool list. A
  probe that succeeds also returns `tools` (`MCPProbeTool`), one entry per
  listed tool in the order listed: `name`, and when the server states them,
  `title`, `description` and the hints `read_only_hint`,
  `destructive_hint`, `idempotent_hint` and `open_world_hint` (each kept
  only when it is a JSON boolean). A probe that fails has none (N17 reads
  them).

In `api_contracts/gateway/examples/`: an `mcp-tool-call-v1` record's
`server_id` and `upstream_tool` are empty when the call named an unknown
or hidden tool (`error_code` `unknown_tool`), and an `mcp-denial-v1`
answer's `executed` is true once the call's request was written to the
upstream, whatever came back, and false when the call never left the
gateway, so do not retry a non-idempotent call whose `executed` is true.

**C84. The checkout status route answers only a Checkout Session id.**
`GET /agentcc/managed-credits/checkout/{session_id}/` reads a Stripe
Checkout Session id: `cs_test_` or `cs_live_` followed by at least 24
letters or digits, the id Stripe returns to the checkout page. Any other
value gets 404 with code `checkout_session_not_found`, in the API's error
envelope, and the response does not repeat the value. This answer comes
before authentication and permission checks, so a caller without a session
and a Member get it as well; before, they got 401 or 403, and an Owner or
Admin got the route's usual answer. A percent-encoded
id is read as the id itself (`cs%5Ftest%5F...` is `cs_test_...`); a value
that is still encoded after that is another value and gets 404. An id of
the served shape is answered as before. The console reads the route only
with the id Stripe returns, so it is not affected.

### New

**N1. Attempts in Request Logs.** Each upstream try is recorded as an
attempt, with its provider, model, outcome, price source and billing mode.
The Request Logs drawer lists a request's attempts, and the column picker
has an **Agent & billing** group. Attempts follow the content mode (N4). The
records come from new database tables (U6). A run id opens the run on the
Runs page (N7).

**N2. `model: "auto"`.** On `/v1/chat/completions`, send
`"model": "auto"` and the gateway chooses a model from the providers your
key can reach. It first sets aside models that cannot serve the request:
missing tool, structured-output or image support, a context or output limit
that is too small, a price above your caps, an open circuit, or the key's
model and access-group limits. It then scores the prompt as a simple,
standard or complex task and ranks the rest by how well their price tier
fits that task and your preference (`cost`, `balanced` or `quality`). The
next two models in the ranking become fallbacks. The response headers
`x-agentcc-auto-model` (the model auto chose, before any fallback),
`x-agentcc-auto-tier` and `x-agentcc-auto-reason` explain the choice, and
the request log records the top five of the ranking.
`x-agentcc-auto-preference` overrides the preference for one request. Set
the org defaults in the console, on **Gateway > Models > Auto routing**, or
in the org config's `routing.auto` (`preference`, `candidates`,
`max_input_per_mtok`, `max_output_per_mtok`).
If no model qualifies, the answer is 400 `no_auto_candidate`, with the
reasons.

Auto ranks the models your providers serve by how well their price tier
fits the task and your preference. No benchmark shows that it picks better
models than a fixed choice, and its scoring may change between releases.
[Known limits](#known-limits) says what else moves its ranking today.

**N3. Retry headers.** `x-agentcc-max-attempts` (tries per target, the first
call included: 1 to 5), `x-agentcc-retry-delay-ms` (0 to 60,000) and
`x-agentcc-backoff` (`constant`, `linear` or `exponential`) tune one
request's retries. They can only tighten the org's own retry settings,
never loosen them. A malformed value gets 400 `invalid_retry_header`.

**N4. Content mode and retention (mostly API only).**

- The content mode decides what the gateway's request log keeps: `full`
  (today's behaviour, and the default), `metadata` (no request or response
  bodies and no request headers) or `none` (as `metadata`, and also no error
  text, no guardrail messages and none of your own metadata keys; attempts
  keep only their error class and status). Requests are still logged and
  billed in every mode.
- Set it per organization (`privacy.content_mode` in the org config), per
  key (the key's `log_content` field) or per request (the
  `x-agentcc-log-content` header). The most restrictive of these and the
  gateway's `privacy.default_content_mode` wins, and an unknown value counts
  as `none`.
- It governs the request log and restricts MCP tool-span bodies. MCP full-content
  capture separately requires admin consent `privacy.trace_content: true` and
  `otel.include_bodies`; it exports tool inputs and outputs to the organization's
  collector and masks known credential formats. Other sensitive content may still
  be exported. It does not change what reaches the provider or what the response
  cache stores. It is not a zero-data-retention mode.
- `privacy.retention.request_log_days` (1 to 36,500) sets how long request logs
  stay readable. A daily job (`agentcc-log-retention`) marks older logs deleted:
  they leave the log pages, analytics and exports, and their database rows stay.
  A saved Data Retention policy for gateway logs does the same, and the shorter
  of the two wins. What an expired log cost still counts toward a budget.
- v1.68 stored `request_log_days` and never applied it. A value from then has no
  effect until it is changed. To use the same value, clear it and save, then set
  it again.
- With neither value set, this job expires nothing, on Future AGI Cloud and on a
  self-hosted install. A window that comes with a billing plan counts for this
  job only on Future AGI Cloud with `RETENTION_ENFORCE_PLAN_WINDOWS` on, and it
  is off by default. On Future AGI Cloud a separate daily job marks logs past the
  plan's window deleted in the same way. Managed-credit ledger entries are never
  deleted.
- `privacy.retention.attempt_days` is accepted, but attempts are not stored
  separately yet, so it has no effect.
- The console sets `request_log_days` in the gateway's security settings
  (**Request log retention (days)**). There is no console page for the other
  settings yet.

**N5. Policy rollouts (API only).** The org config's `routing.rollout`
sends a percentage of traffic to a candidate routing config, sticky by
session, key or request. Each request log records the policy version and
whether the request took the stable or the candidate config.

**N6. Routing strategies for routes in the gateway's config file.**
`cost_optimized` now ranks targets by catalog price when no model database
prices them, and `adaptive` weighs each target by that model's own health.

**N7. Console.**

- **Gateway > Models.** On a deployment that offers no managed models,
  the page shows no
  managed-models card and one tab, **Auto routing**. Its subtitle reads:
  Tune how model "auto" chooses between the models your providers serve. A
  link to the catalog tab opens Auto routing. Where managed models are
  offered, the page adds the managed card and a **Catalog** tab, which opens
  first.
- **Runs.** The page groups the requests that carried a run id (C7) by run,
  over the last 24 hours, 7 days or 30 days, and a run opens with its
  timeline, steps and models. Request Logs filter by run, agent, step, error
  class, policy variant and error category, and Analytics groups errors by
  category. All but a run and refused tool calls need a start time; the page
  applies the last 30 days when none is chosen. Requests stored by an earlier
  release show their agent as not recorded, belong to no run and match none
  of these filters.
- **Hidden pages.** Capabilities and Policies are not in the navigation,
  because the API does not serve them. Their URLs open Models and Guardrails.
  MCP tools and Integrations are one page in the navigation, Connectors & MCP,
  under Providers, tools and keys.
- **Guardrails.** The Overview's Stage column shows where the gateway runs
  each check: After LLM only for data leakage and hallucination checks, the
  two that read the answer (C25). It used to show the stage saved with the
  rule, which never reaches the gateway. When a listed check reads the
  answer, a note says on which requests it does (chat, completions,
  Anthropic Messages, Gemini and Responses, streamed or not, C30), that it
  holds a streamed answer until a blocking check passes and sends none of
  a blocked answer, and that a background Responses request is refused
  when such a check would block it (C31). The
  edit dialog no longer offers a stage. The Rules
  dialogs no longer offer DynamoAI Guard's `MODEL_RESPONSE` text type, Tool
  Permissions' Apply To, MCP Security's Validate Outputs, Aporia's Policies
  (which the gateway never sent; they offered hallucination and RAG
  validation) or IBM Granite Guardian's groundedness criterion: those checks
  read the request only. Aporia's description now says it checks the
  request with the Aporia project's guardrails. Saving a check again
  changes only the fields the admin edited. The dialog gives the stored
  check back as stored apart from those fields: settings the form no longer
  shows (such as these), settings it shows with a default when absent, text
  it would trim, and the keys' order. A guardrails section an older console
  stored as a checks map stays that map, and update-config gets only the
  checks the admin changed, so a check stored there without an action or a
  threshold still runs as the gateway ran it: as log, at threshold 0. A
  section stored as rules, or as the guardrail policy sync's list, is saved
  as rules, as before, and a check stored there without an action or a
  threshold keeps the defaults it ran with (block, 0.8). Before, a re-save
  added `action: "block"` and `confidence_threshold: 0.8` to a check stored
  without them, and saving any edit turned a checks map into rules with
  block and 0.8 for every check stored without them. So a check that ran as
  log started to block, and a data leakage check stored without a threshold
  stopped blocking an answer that matches only one of its patterns (scored
  0.7). It also wrote defaults such as MCP Security's
  `max_calls_per_request: 10`. The Test tab no longer says the prompt caused
  every block.
- **Connectors & MCP.** MCP is part of the page Connectors & MCP, which has
  five sections: Connectors; MCP servers & bundles (Overview & Connect,
  Servers, Virtual Servers (N15), Registry, Resources & Prompts); Try a tool;
  Security & approvals (Guardrails, Approvals, Credentials (N14), MCP Clients,
  Tool Trust); and Analytics & tool calls (Analytics, Call Log (N16)). A link
  to one of the old MCP tabs opens the matching section. A list the gateway
  could not return says it could not be loaded from the gateway, never that
  it is empty.
- **MCP turned off.** On a deployment that runs with MCP off
  (`mcp.enabled: false`), the page says that connectors are not available in
  this deployment, and on Future AGI Cloud that they are not yet available
  there (C21). It shows no apps and no MCP sections, since every app connects
  through the gateway's MCP; an add sent to the API then answers 404
  `gateway_mcp_disabled` and stores nothing. MCP servers saved earlier stay
  listed there under Saved servers, where an Owner or Admin can edit or remove
  them. An Owner or Admin can still add an MCP server for Chat there, for the
  current workspace only.
- **Connectors.** This section lists the apps of the connector catalogue that
  the organization can add, and adds one (N17). Custom MCP server, under More
  connector actions, opens Servers, which adds any MCP server by its URL.
- **Providers > Routing.** "Retry on Status Codes" and "Retry on Timeout"
  now save the retry settings (`routing.retry.on_status_codes`,
  `routing.retry.on_timeout`); before, the retry list saved the failover
  list. "Failover on Status Codes" saves `routing.failover.on_status_codes`.
  Each list says what it drives. Which upstream statuses a list matches is
  in F38.
- **Routing strategy (Providers > Routing, Org Config > Routing).** An
  unset `routing.strategy` shows as "None: first provider by ID", what the
  organization's keys run (C47, C48); before, both controls showed Round
  Robin. Choosing None clears a stored strategy. Providers > Routing saves
  the strategy only when it was changed; before, saving any routing field
  there stored `round_robin`.
- **Guardrails tab: Fail Open and Mode (Org Config > Guardrails).** The two
  controls are read-only and show how this gateway runs an organization's
  checks, from `GET /-/config` `guardrail_pipeline` (N8): "Set by this
  gateway, read-only: it runs your checks in turn and stops at the first
  block, and a check that errors or times out blocks the request [lets the
  request through]. This organization's own Mode and Fail Open are saved but
  not applied yet." (or that guardrails are off on this gateway). Before,
  they edited the organization's `fail_open` and `pipeline_mode`, which the
  gateway stores and does not read. Stored values are kept; Timeout (ms)
  stays editable. The Guardrails analytics tab no longer shows an Avg
  Latency card: the gateway records no per-check latency, so it always read
  0 ms.
- **Providers > Cache.** The Cache Configuration card shows only Enabled and
  Default TTL, what the gateway applies for an organization's cache, and
  says when this gateway runs no response cache ("Off on this gateway") or
  does not report it; the backend, max entries, semantic and edge lines are
  gone (never applied for an organization; stored values are kept).
- **Managed models and auto routing.** A save the platform stored and the
  gateway did not apply (`gateway_synced: false`) shows "Saved, but the
  gateway did not apply it: <reason>" as a warning, never the "Managed
  models enabled" or "Auto routing saved" toast.

**N8. `GET /-/config` reports the gateway's settings and the org
sections it enforces.** Besides `server.port`, `server.host` and the
counts, the answer (admin token) carries, with no secret:

- `server`: `read_timeout_ms`, `write_timeout_ms`, `idle_timeout_ms`,
  `max_request_timeout_ms`;
- `logging`: `level`, `request_logging`, `include_bodies`, `content_mode`
  (`privacy.default_content_mode`, `full` when unset);
- `batch`: `storage: "memory"`, `default_max_concurrency: 10` (what a
  submission without its own `max_concurrency` gets) and
  `max_body_bytes: 10485760` (the submit body cap);
- `org_sections_enforced`: a sorted list drawn from `alerting`, `budgets`,
  `cache`, `ip_acl`, `rate_limiting` and `tool_policy`, each present only
  when this gateway installed the plugin that reads it (`cache` only with
  the gateway's own cache, `rate_limiting` only with `rate_limiting.enabled`).
  A section missing from the list does nothing on this gateway;
- `org_sections_not_enforced`: a section this gateway does not enforce for
  a reason the console states, with that reason; absent when there is none.
  An org's `ip_acl` is not among them: a gateway that receives org configs
  enforces it with or without a trusted proxy;
- `guardrail_pipeline`: how this gateway runs an organization's guardrail
  checks: `enabled` (`guardrails.enabled`), `fail_open` (the gateway's
  `guardrails.fail_open`, which an org check's error or timeout follows)
  and `mode` (`sequential`: checks run in turn and the first block stops
  the rest). An organization's own `fail_open` and `pipeline_mode` are
  stored and not read yet; the console's Guardrails tab shows these values
  read-only in their place.

**N9. Request properties and the session name and path are logged.**
`x-agentcc-property-<name>: <value>` is `"<name>": "<value>"` in
`x-agentcc-metadata` (the name lower-cased, at most 64 characters; the value
at most 1,024): it is logged and exported as one of your dimensions on every
route that reads metadata, under the same blocklist, so a property never
sets `org_id`, `key_type`, `cost` or another gateway-owned key.
`x-agentcc-session-name` (at most 255 characters) and
`x-agentcc-session-path` (at most 1,024) are logged as `session_name` and
`session_path`. A property wins over the same key in `x-agentcc-metadata`,
and `x-agentcc-request-id`, `-session-name` and `-session-path` win over a
property of their key. A longer value answers 400 `invalid_agentcc_header`. Browsers may send these
headers: CORS allows every documented request header, and a preflight that
asks for property headers is answered with their names.

**N10. `x-agentcc-latency-ms` on every response.** Errors (a refused
key, an unknown model, a bad body, an unknown route), embeddings,
`/v1/messages` and the models list now carry it beside
`x-agentcc-request-id` and `x-agentcc-trace-id`. `x-agentcc-provider` and
`x-agentcc-model-used` are on responses a provider served
(`x-agentcc-model-used` not on embeddings), and `x-agentcc-timeout-ms` where
the route resolved a timeout (not on `/v1/messages`).

**N11. Guardrail outcome headers.** When a check triggered without
blocking, the answer carries `x-agentcc-guardrail-action` (`warn` when any
check warned, else `log`; a check that rewrote the request counts as `log`)
and `x-agentcc-guardrails-triggered` (the checks' names, sorted,
comma-separated), beside `x-agentcc-guardrail-triggered: true`. A block
stays 403 with error type `guardrail_error` and carries neither. Browsers
can read both.

**N12. Deepgram and Cartesia streaming speech, relayed.** The gateway
serves each vendor's own WebSocket API under the vendor's name:
`/deepgram/v1/listen` and `/deepgram/v1/speak`, `/cartesia/tts/websocket`,
`/cartesia/stt/websocket` and `/cartesia/stt/turns/websocket`. Point the
vendor's SDK at the gateway's base URL and give it a gateway key, which the
gateway reads wherever that SDK sends one (`Authorization: Token` or
`Bearer`, `X-API-Key`, or the `api_key` query parameter). The gateway
connects to the vendor with the provider configured for it
(`api_format: deepgram` or `cartesia`, see `config.example.yaml`), sends
the vendor that provider's key and never the client's, and relays frames
unchanged.

- With request auth on (`auth.enabled`), only an internal key opens a
  session, since the platform's credential serves it: any other key gets
  403 and a request without a valid key gets 401, before the vendor is
  reached, and the key's IP allow list applies. With request auth off the
  gateway checks no key on these routes, so any caller that reaches it
  opens a session on the platform's credential. A request from a browser page
  (one with an `Origin` header) gets 403 either way.
- The key's model list and access groups apply to the model in the URL
  and, on Cartesia synthesis, to the model each request names. A session
  whose URL names no model, and every Cartesia synthesis request with
  text that names none (also after an earlier request of the session
  named one), leave the model to the vendor: a key with a model list is
  refused them (403, or the request is refused and the connection
  closed), and access groups admit them only when one of the key's groups
  admits every model of that vendor (`*`, or a pattern such as
  `deepgram/*`).
- A query that names `model`, `encoding`, `sample_rate` or `channels`
  more than once gets 400 `ambiguous_parameter` before the vendor is
  reached, so the vendor receives only the values the gateway checked and
  metered. Other parameters may repeat and travel as sent.
- Usage is metered from what the client sends: seconds of raw audio for
  transcription (so a transcription needs a raw `encoding`, a
  `sample_rate` and, for more than one channel, `channels`, or gets 400
  `unmeterable_audio`), and characters of text for synthesis. It is priced
  at the session's model's price in the model database, per second or per
  character. A session whose model has no price, or that names no model,
  is recorded unpriced (`cost_source` `unpriced`), with no cost.
- A session counts against the organization's rate limits as C66 says
  and, once open, keeps relaying past the request timeout ceiling (C23)
  until either side closes it or the relay's own idle and session limits
  end it: a side that sends neither a message nor a ping answer for 10
  minutes ends it, and no session runs longer than 2 hours.

**N13. Each organization's own MCP servers.** With MCP on, the gateway
keeps one set of upstream connections per organization, built from the
servers in the organization's config (`mcp.servers`), which an Owner or
Admin saves in Connectors & MCP, under Servers. `/mcp` serves a key the
servers of the key's own organization and no other's ([MCP on the gateway](mcp.md)):

- A key lists and calls only its organization's tools, named
  `<server>__<tool>` (`mcp.separator`). Two organizations may each save a
  server with the same id: each one's keys reach only their own, and each
  call lands only on the caller's organization's upstream. A session one
  key opened answers 404 to another organization's key (C15).
- The upstream receives the server's own credential (N14) and nothing of
  the caller's: not its key, not its agent headers, and not the gateway's
  `io.futureagi/*` `_meta` keys.
- The gateway connects to upstreams of MCP versions 2026-07-28 and
  2025-06-18 over Streamable HTTP and 2024-11-05 over HTTP+SSE
  (`transport: sse`), reads every page of a tool list, and relists when an
  upstream says its tools changed. One `/mcp` endpoint serves clients of
  2026-07-28 and 2025-06-18 alike.
- An upstream address is dialled through the gateway's guarded egress
  path: a loopback, private, link-local or cloud-metadata address is
  refused (`egress_refused`) unless `mcp.egress.private_allow` lists it,
  and a cloud-metadata address is refused even then.
- The request that applies a newly saved config waits up to 3 s for its
  new servers' first connect. A server that does not connect is reported
  with its last error and retried, from 1 s apart up to every 5 minutes. A
  change to the organization's access policy alone reconnects nothing.
- An organization's servers are served while MCP is on for the
  organization (`mcp.enabled` in its config, which an Owner or Admin turns
  on in Connectors & MCP); a server saved with `enabled: false` is not
  connected.
- An organization whose MCP config the gateway cannot evaluate has every
  call refused (`policy_unavailable`); none is let through.
- `GET /-/mcp/status?org_id=<id>` reports the organization's servers, each
  with its health and last error, and `org_enabled` (C81).

**N14. The MCP credential vault.** An MCP server's credential (a bearer
token, or an API key sent in a header, a query parameter or a variable of
the server's URL) is stored encrypted in the MCP credential vault, and the
organization's config holds only a reference to it
(`credential: {mode, credential_id, state}`). The platform adds the secret
to the push it sends the gateway, and nowhere else: never to a config
version, a read or a log. The gateway's admin reads of an organization's
config (`GET /-/orgs/{id}/config`, `/-/orgs/configs`) show every MCP secret
as `****`.

- `GET /agentcc/mcp/credentials/` lists the organization's credentials
  without a value, to any member. Only an Owner or Admin creates one
  (`POST`), revokes one (`DELETE /agentcc/mcp/credentials/{id}/`) or
  rotates one (`POST .../{id}/rotate/`), and a credential is never read
  back. Credentials, under Security & approvals, is this list.
- Only an active credential is sent to the gateway: a revoked one is not
  sent again.
- `POST /agentcc/mcp/probe/` (an Owner or Admin, 10 a minute per
  organization) tests a server through the gateway with its stored
  credential, sent only to the URL that server is configured with, and
  answers whether it connected, its MCP version, its tool count and the
  hash of its tool list.
- A save in the Servers tab's dialog that moves a server with a stored
  credential to another origin, without the key entered again, is refused
  (C83).

**N15. Virtual servers.** An organization's config can define virtual
servers (`mcp.virtual_servers.<id>`), each served at `/mcp/v/<vs_id>` to
that organization's keys only; another organization's key gets 404, and
`/mcp?vs_id=` selects nothing. A virtual server composes the tools of the
organization's servers it lists (`members`): `tools.include` and
`tools.exclude` globs narrow them, `overrides` rename, retitle, redescribe
or hide one tool, and names are `<member>__<tool>` (`naming: prefixed`,
the default) or the tool's own (`flat`), never two the same, at most 64
characters, in a stable order. `access` names the keys, agents and users
that may use it, and its rules narrow what each may list and call; a deny
always wins. A virtual server that names no key, agent or user is open to
every key of its organization. They are edited in Connectors & MCP, under
Virtual Servers.

**N16. One record for every tool call.** Every `tools/call` through
`/mcp` or a virtual server is recorded once, whatever its outcome:
`success`, `is_error`, `denied` (with its code, such as `tool_denied` or
`unknown_tool`), `timeout` and the rest. The record (`mcp-tool-call-v1`)
names the key, the organization, the server, the virtual server, the tool
and its upstream name, the agent context, the outcome and error code, the
latency, the sizes and `billing_mode`; it carries the call's arguments and
result only under content mode `full`, and never a key, a bearer or the
session id. Every result a call returns carries
`_meta["io.futureagi/tool_call"]` with that record's `tool_call_id`.

- `GET /agentcc/mcp/tool-calls/` lists calls, newest first, 50 to a page
  (`limit` up to 100), filtered by `run_id`, `agent_id`, `api_key_id`,
  `server_id`, `tool` or `outcome` (each a comma list), `billing_mode`,
  and `from` and `to` (ISO 8601). An organization Owner or Admin reads the
  whole organization's calls; anyone else, and a workspace-bound API key,
  reads only the calls made as that user. The same rule covers one call
  (`GET /agentcc/mcp/tool-calls/{id}/`, 404 for a colleague's), the export,
  and the arguments and result shown on an approval
  (`GET /agentcc/mcp/approvals/`). Call Log, under Analytics & tool calls,
  shows them.

**N17. Apps from the connector catalogue.** The gateway ships a catalogue
of apps (`agentcc-gateway/catalog/connectors`), and Connectors & MCP
(`GET /agentcc/connectors/catalog/`) lists the ones an organization can
add: apps whose vendor runs a remote MCP server. The organization connects
to it with its own key, without a key, or with a sign-in where the
deployment allows it. An Owner or Admin adds an app; the MCP credential vault
stores its key and never shows it again (N14):

- The app becomes a server of the organization's (with its `catalog_ref`,
  C83) and gets a virtual server of its own at `/mcp/v/<vs_id>` (N15).
- Where the organization lets its keys use `/mcp` (`mcp.access.default:
  allow`), that address serves its apps next to the servers added by hand,
  each app with the approvals of its own virtual server. Removing an app
  leaves the other servers there. An organization that denies it, or never
  chose and already has servers added by hand, keeps `/mcp` as it is. The
  first app of an organization that never chose and has no server yet sets
  it to `allow`, so a server added by hand later is open there to every key
  too. To close it, set Default access to Deny under Gateway > Settings >
  Deny rules. If you chose the servers of the organization's default virtual
  server (All MCP servers) yourself, `/mcp` goes on serving those under Deny
  too: delete that virtual server to close it.
- An app is served at `/mcp` only while its own virtual server lists it and
  limits neither who may use it nor how much. If you delete that virtual
  server, the app's tools leave `/mcp` too.
- Its tools come from the vendor's live tool list, read with the
  organization's own key through the connection probe. A tool the vendor
  marks read-only (`readOnlyHint: true`) is allowed on the app's virtual
  server, and every other tool runs there after an approval. The first list
  is the app's baseline, returned as `baseline` (`tool_count`, `tools_hash`).
- An add that cannot be made writes nothing: 400
  `connector_credential_rejected` (the vendor refused the key), 409
  `connector_no_tool_allowed` (no listed tool may run, even after an
  approval), 409 `connector_tool_listing_not_applied` (the app takes its key
  some other way than in a header or a query parameter), and 502
  `connector_tool_listing_failed`,
  `connector_tool_listing_not_supported` or `gateway_unreachable` when the
  list cannot be read.
- Any other MCP server is added by its URL in Connectors & MCP, under
  Servers.
- The tools of a server added from this release on, app or not, are accepted
  as first listed: an app's with the add, another server's within about a
  minute. A tool that the server adds or changes later is held back until an
  Owner or Admin accepts it in Connectors & MCP, under Tool revisions. No
  message is sent, so look there when a tool is missing. Set
  `mcp.pinning.mode` to `off` in the organization's config to serve every
  tool at once. A server added earlier keeps serving all its tools until an
  Owner or Admin opens Tool revisions, and a server moved to another URL
  starts without accepted tools again.

**Scoped agent keys. Omega EE agents call the gateway with scoped agent keys.** The
contract is `omega-ee-attach/v1`
([omega-ee-attach.md](connectors/omega-ee-attach.md)). An Owner or Admin
issues the organization's Omega EE service credential
(`POST /agentcc/mcp/service/credential/`; its secret is shown once, and it
can be rotated and revoked). With it, Omega EE mints one agent key per
workspace (`/agentcc/mcp/service/agent-keys/`) and ensures a virtual server
over the organization's servers
(`/agentcc/mcp/service/virtual-servers/ensure/`), whose address it gets
back (U26) and which only its bound key reaches; other keys get 404.

- An agent key calls `/mcp` and the model endpoints
  `POST /v1/chat/completions`, `/v1/embeddings` and `/v1/responses`, on the
  organization's own models, and nothing else: any other route of the
  gateway or the platform answers 403 `key_scope_denied` before it runs.
- It spends at most its workspace's budget (an Owner or Admin sets it at
  `/agentcc/mcp/service/workspaces/{id}/agent-key-policy/`, else the
  platform's default) per UTC day, week (from Monday) or month. Every model
  call counts at its cost, a streamed `/v1/responses` call as the same
  call unstreamed, and a stream that ends before reporting its usage on an
  estimate of what it sent and received (the prompt, and the streamed text
  at about 4 characters a token), marked `usage_estimated`. On a chat
  stream with no usage from the provider, the usage the gateway reports at
  the end of the stream is that estimate. A key with no budget is priced as
  before (F3).
  Once the period's spend reaches
  the budget, the next call answers 402 `agent_key_budget_exhausted`
  before the provider is called, with `limit_source` `agentcc_key_limit`,
  `scope` `key:<id>` and `resets_at` the end of the period. Its contract
  is `omega-ee-attach/v1` (`gateway_key_budget_error`): the body has
  error-402-v1's shape and metadata, but `agent_key_budget_exhausted` is
  not in error-402-v1's list of codes, so a client that checks a 402's
  `code` against that list accepts this code as well.
- A scope or budget the gateway cannot read allows nothing. Agent keys
  live 90 days, and an organization holds a capped number of live ones
  (409 `agent_key_cap_reached`). Every mint, rotation and refusal is
  written to the organization's audit log, with the workspace and Omega EE
  as the actor.

**N19. OpenRouter's routing fields.** A chat request may send these
OpenRouter fields, on the org's own keys and on Future AGI models alike:

| Field                                                                                                                                                         | What the gateway does                                                                                                                                                                                                                                                     |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `models`                                                                                                                                                      | An ordered fallback list. When the request's model fails with a rate limit or an upstream error, each listed model is tried in turn; each try is judged, held and billed as its own attempt, and a model the key may not use is skipped. The list is never sent upstream. |
| `provider.order`                                                                                                                                              | Upstream provider slugs to try first, in that order.                                                                                                                                                                                                                      |
| `provider.sort`                                                                                                                                               | `price`, `throughput` or `latency` (or `cost`, `tps`, `ttft`): the providers are ranked by that figure.                                                                                                                                                                   |
| `provider.allow_fallbacks`                                                                                                                                    | `false` keeps the request on the providers `provider.order` names, or, with no order, on the first-ranked one.                                                                                                                                                            |
| `provider.only`, `provider.ignore`, `provider.max_price`, `provider.zdr`, `provider.data_collection`, `provider.quantizations`, `provider.require_parameters` | As before (G10).                                                                                                                                                                                                                                                          |

The per-attempt statement for `models` covers chains of token-priced models; a
chain that mixes catalogue-priced and token-priced models is off in this
release and is not offered.

The organization's `routing.fallback_enabled` switch also controls the
caller's `models` chain. An explicit `false` leaves the primary request
unchanged but never installs or tries that list, for streaming and
non-streaming chat alike; an upstream failure is returned rather than
rescued by a caller-listed model. The list is still validated and stripped
from the upstream body. `true` enables the list; an unset switch preserves
caller fallbacks even when the organization has no stored chains. The
request's effective routing configuration, including a rollout candidate,
decides the switch. This does not change provider failover, retries, or the
eligibility and credit checks each permitted model hop must pass.

To OpenRouter on the org's own key the provider object is sent as the
caller wrote it, and OpenRouter applies it. On Future AGI models the
gateway applies `order`, `sort` and `allow_fallbacks` to the providers it
pins the call to, from the catalogue's prices, throughput and latency; a
`provider.sort` the catalogue has no figures for, an order or sort on a
model with no list of its providers, or `sort.partition: "none"` gets 400
`provider_preference_unavailable`. `allow_fallbacks: false` with an order
that names none of the model's providers gets 404 `no_provider_matches`.
Every other routing field the gateway reads (`fallbacks`,
`provider.preferred_max_latency`, `provider.preferred_min_throughput`,
`providerOptions.gateway.*`, `preset`, `caching`) still gets 400
`routing_field_not_yet_supported`, and Future AGI models still refuse
`plugins`, `route` and `transforms` (400 `unsupported_routing_field`).

### Fixed

**F1. Two requests no longer share a request id.** The gateway made each
request and trace id from a pool of random sources seeded with the clock.
After a garbage collection emptied the pool, requests that arrived at the
same moment could get the same ids. Managed credit holds and settlements are
keyed on the request id, so a managed request's settlement could be refused
as already settled and its spend left unrecorded, and the platform's request
log keeps only the first entry it receives for a request id. Every id now
comes from one crypto-random source per gateway process, and ids made in the
same millisecond never repeat. Earlier releases have the bug, FutureAGI's
hosted gateway included, until they run this one.

Work the gateway starts itself had no ids at all. An A2A task, each
`/-/batches` item and each run of a scheduled job (which this build does
not run, U4) ran with an empty request id and trace id, so all of them
shared one. With managed credits and A2A both on, an organization's managed
A2A tasks after its first were refused at settlement as already settled
(the ledger settles a request id once, and remembers it for seven days),
and their spend went unrecorded. Each such run, a scheduled job's retry
included, now gets its own ids from the same source. An A2A task's run
carries the trace id of the A2A request that started it (the
`x-agentcc-trace-id` on that request's response), a task sent with
`returnImmediately` too, but a request id of its own, not that request's
`x-agentcc-request-id`. A `/-/batches` item's run
carries the batch request's trace id the same way, and each result of
`GET /-/batches/{id}` names the item's own `request_id`, the id its entry in
the request log is filed under.

**F2. A starting gateway reports ready only once it knows the keys made in
the app.** When the gateway syncs keys from a control plane
(`control_plane.url` with `sync_on_startup` or a `sync_interval`, as Helm and
docker-compose set it), `/readyz` now answers 503 until its first key sync
has loaded the keys made in the app. `/healthz` and `/livez` answer 200 from
the start, as before. Before, a new replica reported ready at once while its
first key sync was still running (it retries from 2 s, doubling to 30 s, and
the app can spend minutes on a first boot), so during a rollout, a scale-out
or a restart it took traffic and answered every key made in the app 401
`invalid_api_key` until that sync finished. The wait reaches only a readiness
probe that reads `/readyz`, as the Helm chart's does: a probe on `/healthz`
or `/livez` still sends traffic to a replica that has not loaded the keys,
so point it at `/readyz`. A gateway with no control plane,
or whose control plane syncs no keys (no `sync_on_startup` and no
`sync_interval`), is ready at once, as before: nothing would end the wait.
If the app cannot be reached when a replica starts, that replica stays out
of rotation until it can; replicas already serving are not affected. With
`sync_on_startup` off and a `sync_interval`, the first key sync, and so
readiness, comes one interval after start. The first list can be empty (the app
lists no key until one is made): it counts, also on a replica that already
holds a key made on it (`POST /-/keys`) or pushed to it one by one
(`POST /-/keys/sync`) before the list came; an empty list keeps such a key.
Before, such a replica stayed out of rotation until the app listed a key. The wait covers keys only: org
settings, which load in the same sync, can still arrive after the replica
reports ready. An app whose database has no key table yet (a new install
before its bootstrap job has migrated it) answers the key list with 503
`migrations_pending`, and that counts as an empty first list: no key has
been made. Without it, a Helm install with bundled datastores never finished
under `helm install --wait`, which runs the post-install bootstrap job only
once the gateway reports ready. The answer never changes the keys
a replica holds, and any other failed answer still keeps it out of rotation.

**F3. `/v1/responses` streams are priced.** A `/v1/responses` stream is
now priced from the usage its last event reports (`response.completed`, or
`response.incomplete` or `response.failed` for a response that stopped
early), as the same response is priced when it is not streamed, and the
request takes the model that event names. Before, a stream was never
priced: its cost was 0, it counted toward no budget, a managed key's
prepaid balance was not debited for it, and the request log recorded no
usage for it. A `/v1/responses` request with `background: true` that would
be paid from prepaid credit (a managed key's own balance) is now refused
before the provider is called, with 400 `usage_unavailable`, streamed or
not. A background response goes on after its stream or its queued answer,
and its usage never passes through the gateway, so it cannot be priced.
Send it without `background`. Before, it was sent, and served unpriced. The
refusal comes after the key is authenticated, as the gateway's other
refusals of a request do: a managed key without access to the model gets
403, not this 400, and a revoked or expired key gets 401 from the key check
in front of every `/v1` route, as before.
Organization managed credits do not reach `/v1/responses` in this release
(managed models serve chat completions only); the refusal covers them too.
The gateway reads a stream's last event within 10 MiB of line. A stream
paid from prepaid credit whose last event is longer (a `response.completed`
that carries base64 images can be) has no usage the gateway can read: it is
charged what a hold for it is, never 0. That is its prompt as the gateway
estimates it and its `max_output_tokens`, or without one the most a hold
assumes (the model's maximum output, at most the organization's
`default_max_tokens_estimate` or the gateway's
`managed.reserve_default_output_tokens`, 4096 by default), priced at the
model's card as any usage is, so the request's cost, which the request log
records, is the amount the managed key is debited. The log marks
the request `usage_estimated`, with `usage_unreadable:
final_event_over_limit` in its metadata, and the gateway logs a warning.
Before, such a stream cost 0 and the managed key was not debited. What is
still not priced is in [Known limits](#known-limits).

**F4. The Guardrails page edits a section stored as a checks map.** An older
console stored an organization's guardrails as a checks map (N7). On such a
section, the Overview's switch and its edit dialog answered "The gateway
cannot accept this config. guardrails.rules: Extra inputs are not
permitted" and saved nothing: they wrote a rule beside the map, which the
gateway's config contract refuses. They now change the check in the map.
The switch sets its `enabled`. The dialog sends only what the admin changed
(`action` or `confidence_threshold`), and every other setting the check is
stored with is kept. A check the switch turns on that the map does not hold
yet is added with block and 0.8, as a new rule is. The Rules tab and the
Overview's edit dialog now show a check of such a map stored without an
action or a threshold as the gateway runs it, log at threshold 0. The Rules
tab showed it as block at 0.80, and both dialogs opened on block, so
choosing Block saved nothing and the check kept logging; it is now an edit,
and is saved. A section stored as rules, or as the guardrail policy sync's
list, is shown and saved as before.

**F5. An organization guardrail config never reads the gateway's
environment.** A `${VAR}` in a credential or `base_url` of a guardrail an
organization configures used to be expanded against the **gateway's own**
process environment, and the check then sent that value to the configured
URL. An organization that set a `futureagi` or external-provider check with
`api_key: "${AGENTCC_ADMIN_TOKEN}"` (or any other variable the deployment
passes to the gateway) and a `base_url` of its own received the gateway's
host-environment value. Now a guardrail built from organization config takes
every credential, URL and setting exactly as written. The one environment
value it still reads is `FI_BASE_URL`, the operator's address for a
`futureagi` check that names no `base_url`, which is the operator's setting,
not the organization's, and holds no secret. A `${` in a `futureagi` check's
`api_key`, `secret_key` or `base_url`, or in any top-level setting of an
external-provider check, is a configuration fault: no call is made, and with
action `block` the request gets 403 `content_blocked` naming the check and
the field, never the value (as C3). With action `warn` or `log` the failure
is warned or logged, and the request goes on.

The console and the control plane refuse such a value first, with a 400
that names the field: on every save that sends a guardrail check (org
configs in each shape, update-config, update-guardrail, guardrail policies),
on a save that would switch on a check whose stored value holds one or
change anything else about such a check (its endpoint, provider or action,
say), and on activating a version with such a check switched on. A save
that pushes such a check exactly as the active version does goes ahead (the
check itself keeps failing closed at the gateway until it is fixed), and
switching a check off is never refused for the value it holds. Where the
switch is depends on how the organization's guardrails are stored: U10
lists each case, including a config written by a guardrail policy, where
the console's on/off switch does not switch a check off. A guardrail
policy's check config must be a JSON object: a string, list, number or
boolean answers 400 (an absent or null config still means none). Anywhere
else in a guardrail config (a blocklist word such as `${jndi:`, a pattern, an
expression, a webhook header, a check name) `${` is plain text: it saves, and
the gateway runs it as written. A save that does not change guardrails (a
budget, an MCP server) is never refused. A rule in the gateway's own
`config.yaml` is operator-trusted and still expands `${VAR}` (U5).

When a `futureagi`, external-provider or webhook check's call fails, its
message no longer carries the URL or the address the gateway dialed. Before,
it echoed both, so an organization learned the operator's evaluation host
(for a `futureagi` check that names no `base_url`) or egress proxy. The
gateway's log keeps the full error. Earlier releases have the environment
read, FutureAGI's hosted gateway included, until they run this one. Before
upgrading a self-hosted gateway, see U10.

**F6. The request log never stores a credential a caller sends in a
header.** The gateway, when it builds a request's log entry, and the
platform, when it stores it, kept only a few header names out. The Google
GenAI SDKs send their key in `x-goog-api-key`, which the gateway reads as
the gateway key on `/v1beta`, and the request log stored it in clear in
`request_headers` (with `include_bodies: true` and content mode `full`,
FutureAGI's hosted defaults). Any member of the organization, a Viewer
included, could read it on the request's detail and use it. Every other
credential header a caller sends (`Proxy-Authorization`,
`X-Amz-Security-Token`, a provider's or a guardrail service's key) was
stored as sent too. The request log now keeps the name of every credential
header with the value `***`: the headers the gateway reads a key from, the
headers a provider or guardrail service takes a key in, and any header
whose name reads as a credential (a token, a secret, a password, an API
key, a cookie, a header whose last word is `key` or `auth` such as
`X-OpenAI-Key`, `x-key` or `Helicone-Auth`, and every `X-Portkey-` header).
A name names a token when `token` is in any of its words (`X-Access-Token`,
`X-Access-Token-V2`, `slack_token_prod`, `X-CSRFToken`), except where
`token` is followed by `s` (a count of tokens, such as `prompt_tokens` or
`X-Ratelimit-Remaining-Tokens`), by `iz` (a tokenizer: `Tokenizer`,
`tokenize`), or by `-` or `_` and one of `count`, `budget`, `limit`,
`usage`, `used`, `remaining`, `total`, `max` or `min` (such as
`X-Token-Count` or `token_budget`). A last word `key` after a word that
names a lookup key (`cache`, `idempotency`, `dedup`, `dedupe`,
`deduplication`, `partition`, `sort`, `routing`, `lookup`, `primary`,
`foreign` or `public`, as in `Idempotency-Key` or `cache_key`) is not one
either, and neither is a bare `key`. The trace export never exports them
either. The platform masks them again on its own, in `request_headers` and
`response_headers`, whatever a gateway sends, and no longer stores headers
sent as anything but an object. A request's detail shows a row stored
before this release with those values masked too; they stay in the
database until U11's scrub masks them. Earlier releases have
the bug, FutureAGI's hosted gateway included, until they run this one.

**F7. No guardrail check gets a caller's credential.** Every check got the
request's metadata as it was, and it holds the caller's `Authorization`
header, which the gateway reads the key from. A webhook check sent it, the
caller's gateway key included, with the client's address and the prompt,
to the URL its config names; an expression check could read the key and
test it. Every check now gets a copy without the key and without any entry
whose name reads as a credential by F6's rule (a caller's own dimension such
as `session_token`, `access_token_2` or `tenant_key` included; one that
counts tokens, such as `token_budget` or `token_usage`, is kept): the
gateway config file's rules and an organization's checks, before and after
the provider, and the streaming checker's. A webhook still receives the
request, the client's address, the key's id, name and owner and the
request's other dimensions. An async job
keeps no credential in its metadata either; its run holds the key in
memory until it has run, to authenticate it again.

**F8. A native Google API call sends Google the organization's key.** On
`/v1beta`, through a provider with the native Google format, the gateway
forwarded every `X-Goog-*` header the client sent, after the provider's own
key. The client's `x-goog-api-key`, which is its gateway key there,
replaced the organization's Google key, so Google got the client's gateway
key instead. The gateway no longer forwards a credential header: the
provider sends its own key on `generateContent`, `streamGenerateContent`,
`countTokens` and `embedContent`, and the client's other `X-Goog-*` headers
(`X-Goog-Api-Client` and the like) are forwarded as before.

**F9. Only an organization's Owner or Admin can change its guardrail
policies.** A guardrail policy's checks are merged into the organization's
config and pushed to the gateway, and any member, a Viewer included, could
create, change, delete, apply or sync one through
`/agentcc/guardrail-policies/`. Anyone but an Owner or Admin now gets 403,
as for every other change to the gateway's config, and nothing changes.
Every member can still list and read them. The console does not use these
endpoints.

**F10. A guardrail webhook, external check or FutureAGI eval check an
organization configures cannot reach the operator's internal network.** A
webhook guardrail (its `url`), an external-provider guardrail (its
`endpoint`, `base_url` or `region`) and a FutureAGI eval guardrail (its
`base_url`) were dialled with no address guard, so an organization member
who can set a check could point one at `127.0.0.1`, a private or LAN
address, `169.254.169.254` or another cloud-metadata address and make the
gateway connect there and POST the request content (for a FutureAGI eval
check, with its API key and secret), following redirects. Those checks now
dial through the gateway's guarded egress path, the same one MCP upstreams
use: a loopback, private, link-local or cloud-metadata address is refused
after DNS, on every attempt, and every redirect hop is re-checked; a redirect
to another origin carries none of the check's keys. A FutureAGI eval check
that names no `base_url`, the built-in default, or exactly the gateway's
`FI_BASE_URL` goes to `FI_BASE_URL`, the operator's own evaluation backend,
as before, with no listing (U12). A self-hosted
deployment reaches a guardrail service on a private or LAN address only when
the operator lists it in `mcp.egress.private_allow`; a check that names a
refused address returns a call failure, so the request is handled under the
check's action (refused when it blocks). The gateway's own `config.yaml`
guardrail rules are operator-trusted and keep a direct client, so an
operator check on a private host keeps working without being listed. A
guardrail that names a non-http(s) URL, a URL with no host, a URL carrying a
user or password, or one with a control character is refused when it is
saved, naming the field.

**F11. An organization's alert channel cannot reach the operator's internal
network.** An org's alert channel (a webhook or Slack URL) was dialled with
no address guard, so an organization admin could set one to a loopback,
private or cloud-metadata address and, when a rule fired, make the gateway
POST the alert there, following redirects — a blind probe of the operator's
network. Org alert channels now dial through the same guarded egress path,
with the same `mcp.egress.private_allow` exception for a self-hosted LAN
collector. The operator's own `config.yaml` alert channels keep a direct
client. A channel URL that is not a well-formed http(s) URL is refused when
it is saved, naming the field.

**F12. An org-config infrastructure secret is never shown to a reader.**
Before, the cache backends' Redis password, S3 secret access key, Azure
connection string and SAS token and the semantic cache's vector-store API
keys, the A2A agents' tokens, the audit-sink and alert-channel webhook
headers, and the MCP servers' auth were stored in clear in the org config and
returned verbatim by the config and org-config read endpoints and Settings >
Full Config to every member of the org, a Viewer included. They are now stored
encrypted and returned as a mask with a `secrets_set` flag, and decrypted only
for the push to the gateway, which still receives the real values. An MCP
server's credential leaves the config: it is kept in the MCP credential vault,
and the config holds a reference to it (N14). A secret is
write-only: a save that leaves it blank, or sends back the mask, keeps the
stored value; the console's secret field offers Replace and Remove (Remove
sends null and deletes it). A kept secret goes only to an origin (scheme, host
and port) it is already stored for: a save that moves its host to another
origin is refused `secret_origin_changed` and the secret must be entered
again. A read-back mask keeps the secret stored for that leaf's origin, so one
value stored for two hosts (a `Content-Type` header on two alert channels)
saves at each. A URL the platform cannot read
(it does not parse) names no origin: a secret is kept there only while that
URL is left exactly as stored. Every spelling the gateway contract accepts
for a secret field is a secret too: `secretAccessKey`, `connectionString`,
`sasToken` and `apiKey` as well as the snake_case names, and the
`azureBlob` and `managedTools` sections as well as `azure_blob` and
`managed_tools`. Provider keys and guardrail-check credentials were already
encrypted and were not affected. Rotate and re-save any infrastructure secrets
stored in clear before this release (U13), and run
`python manage.py agentcc_mcp_migrate_secrets --apply` to move inline MCP
secrets into the vault (U25).

**F13. An MCP server's key can be kept out of the org config.**
`/agentcc/mcp/credentials/` stores an MCP server's credential in the vault
(N14), and so does the Servers tab's dialog (`update-mcp-server`) for a
server that already has one there. A key (`auth.token` or `auth.key`)
entered for any other server in the dialog, or sent to
`POST /agentcc/org-configs/` or update-config, is still saved in the config
until `python manage.py agentcc_mcp_migrate_secrets --apply` moves it into
the vault (U25). A key read back as a mask keeps the stored one while the
server's URL stays the same. Each credential in the vault is bound to the
origin of the URL its secret was entered with: the push and the probe send
it only to its server at that origin. After activating a config version that
puts its server anywhere else, enter the credential again with its server.

**F14. Removing an organization's last guardrail policy switches its checks
off.** Deactivating or deleting the last guardrail policy that held a check
stored a guardrails section the gateway refuses (`enabled: false` beside an
empty checks list), so the push failed (`gateway_synced: false`), the gateway
kept running the old checks, and every later save that does not touch
guardrails (a budget, the cache) answered 400 until a
guardrails save repaired the section. The removal is now pushed as an empty
guardrails section, the gateway stops running those checks, and later saves
go ahead. A section an earlier release stored that way, or a rules editor
save with every rule removed, is pushed the same way: no repair save is
needed after the upgrade.

**F15. The Guardrails page's switch and edit work on guardrails a policy
wrote.** When a guardrail policy sync last wrote an organization's guardrails
(a checks list), the on/off switch (toggle-guardrail) and the edit
(update-guardrail) answered 200 and the gateway kept running the check as it
was. They now change the check in the policy it came from, or, for a check no
policy holds, in the console's own policy, so the gateway runs the change and
later policy syncs keep it. A new credential typed in the edit is stored
encrypted in that policy. The same refusals apply as on the other shapes
(U10): a check whose stored credential is a `${VAR}` can be switched off, not
on. A checks list no policy wrote is changed as a list.

**F16. A guardrail policy's check needs a name.** A policy check whose name
was not a string (a number, a list, an object, null) or was empty saved with
200; a number then made every later org-config save answer 400, a list or an
object made every policy sync fail, and an empty one was silently never
pushed. Creating or changing such a policy now answers 400 naming
`checks[i].name`, and nothing is saved. A policy saved before this release
with such a name is not changed: until it is fixed or deleted, a number there
still makes every org-config save answer 400, and a list or an object still
makes every policy sync fail.

**F17. A change to another organization's guardrail policy answers 404.** A
`PATCH`, `PUT`, `DELETE` or `apply` of a guardrail policy id another
organization owns, or of an unknown id, answered 400 with the model's name;
it now answers 404, as reading it does. Nothing crossed organizations before
or after: the other organization's policy is never changed, decrypted or
pushed.

**F18. Only an organization's Owner or Admin can change its shadow
experiments.** A shadow experiment names a share of the organization's
traffic to mirror to another model and provider (on this release the gateway
mirrors nothing for it: mirroring comes only from a self-hosted gateway's
config file, `routing.mirror`, and an org config's `routing.mirror` is
refused, C5), and pausing, resuming or completing one pushes the
organization's config, yet any member, a Viewer included,
could create, change, delete, pause, resume or complete one through
`/agentcc/shadow-experiments/`. Anyone but an Owner or Admin now gets 403, as
for every other change to the gateway's config (F9), and nothing changes.
Every member can still list them, read one and its stats. The console's
Experiments page, which is not in the navigation on this release, shows these
actions disabled, with "Owner or Admin only", to anyone but an Owner or Admin
(F23).

**F19. An organization's stored response is kept under its own id.**
Stored `/v1/responses` were kept one per id across every organization, and
a save was refused when another organization's unexpired response held the
id. The id comes from the upstream provider, which an organization may
configure, so one organization could keep another from storing, and then
reading back, its own response (its `GET` answered 404). The store is now
keyed by organization and id: the same id is stored, read, deleted and
expired separately for each organization, and no organization can read,
replace or delete another's.

**F20. Prometheus label values are escaped.** `/-/metrics` wrote label
values as they came. A model name a caller chose or an upstream echoed
could close its label set with a double quote and a line feed and write a
series of its own, and two label sets that differed only by a comma or an
equals sign inside a value were counted as one series. Label values are now
escaped as the Prometheus text format defines (backslash, double quote,
line feed), and such label sets are separate series. `/-/metrics` needs the
admin token and is served only when `prometheus.enabled` is set.

**F21. Model-hub provider keys and secrets are stored encrypted, not
base64-encoded.** Before, the model hub's provider keys (Settings, API keys,
text and JSON keys), custom-model credentials and the secrets a dataset's
vector-database and API-call columns use were stored as base64 of the first
16 characters of `SECRET_KEY` followed by the value: anyone who could read the
database, a dump or a backup could decode every organization's keys. They are
now stored as Fernet ciphertext under `INTEGRATION_ENCRYPTION_KEY`, the way the
gateway's provider credentials and F12's secrets are. The server decrypts a
key only to use it (a provider call, a dataset column, a Hugging Face load) and
to build its mask. Every response shows the same mask as before, never the
key or its ciphertext. A key this deployment
cannot decrypt is listed as "cannot be decrypted, enter this key again", and a
call that needs it fails with an error naming the key and
`INTEGRATION_ENCRYPTION_KEY`; no other key, FutureAGI's own included, is used
in its place. A stored ciphertext typed into a key field is stored as typed
and treated as a key that cannot be decrypted; it never decrypts to the key it
came from. Schema migration `model_hub` `0135_encrypt_provider_and_secret_key_fields`
widens the key columns and `python manage.py encrypt_provider_credentials`
encrypts keys saved before this release (U15). Keep a valid
`INTEGRATION_ENCRYPTION_KEY` configured and enable
`FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=true` once all pods can read `enc::`
ciphertext (U15).

**F22. An alert channel URL that carries a credential is never shown to a
reader.** A Slack incoming-webhook URL is its channel's credential, and so
is a webhook URL with a token in its path or query. Such a URL is now stored
encrypted, returned as a mask with a `secrets_set` flag on every org-config
read (Settings > Full Config, `org-configs/`, `active/`, the diff and the
write answers), and decrypted only for the push and the gateway's bulk sync,
which still receive the real URL. Which URLs count: a `slack` channel's URL;
any channel URL that does not parse, or has a user or password, a query or a
fragment; and any URL with a path segment that is not a short lowercase word
(`alerts`, `hooks`, `on-call` stay readable; a digit, an upper-case letter,
a `%` or more than 24 characters make it secret). Such a URL is write-only:
a blank or the read-back mask keeps it, a new URL replaces it, and null
removes it. A blank keeps the channel's own URL even after an earlier
channel was removed, and two channels that share a name each keep their own.
Another secret's mask is not accepted as a URL, nor a URL's mask as another
secret (refused with 400). Rotate and re-save any credential-bearing alert
channel URLs stored in clear before this release (U13). In the console, the Alerting tab shows a stored one as
dots with Replace, and Monitoring says it is stored and hidden.

**F23. The console disables what only an Owner or Admin may change.** The
platform refuses anyone but an organization's Owner or Admin every change to
the gateway's config, its API keys and its shadow experiments (F9, F18). The
console now shows those controls disabled, with "Owner or Admin only", to a
Member, a Viewer or a user whose role has not loaded: Add Provider and a
provider's Edit and Remove; API keys' Sync, Create Key, Edit and Revoke Key;
shadow experiments' New, Pause, Resume, Complete and Delete; Activate in the
config version history; MCP tools' Add server, a server's Edit and Remove,
and Try a tool's Run; the managed-models switch;
the Guardrails page's switch, Edit, Save & Activate and Run Test; the Org
Config editor's Save & Activate; Budgets' Set Budget, Remove and the
Enforce budgets switch; Settings > Batch Jobs' Submit Batch Job and a
running batch's Cancel (F41); Fallbacks' Save & Apply and Providers >
Routing's Save Routing Config; Monitoring's Create Rule, Add Channel and
each rule's and channel's Delete. Auto routing
is read-only for them too (its own note says edit access is
needed). Every read stays open. Add Provider used to follow a project
permission that Members hold; it now follows the organization role.

**F24. A provider URL whose address carries a loopback or metadata IPv4
address in an IPv6 form is refused.** The platform's address check judges a
NAT64 (`64:ff9b::/96`), 6to4 (`2002::/16`), IPv4-compatible (`::a.b.c.d`) or
Teredo (`2001::/32`) address by the stricter of its own class and the IPv4
address it carries, and GCP's IPv6 metadata address `fd20:ce::254` is never
allowed. So a provider `base_url` whose address carries a loopback or
cloud-metadata address is refused even with
`AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS=true`; one that carries a private
address still saves with that setting, as before. A NAT64 prefix an operator
chose (such as `64:ff9b:1::/48`) is not read.

**F25. Provider blocks in `config.example.yaml` start as written.** The
Perplexity block (type only) stopped the gateway at start-up
(`base_url is required`), and so did the azure, azure-ad, groq, mistral,
together, huggingface, fireworks, deepinfra, cerebras, xai and openrouter
blocks. Each now states `base_url` and `api_format`; Perplexity also states
`api_path_prefix: ""`, so chat goes to
`https://api.perplexity.ai/chat/completions`.

**F26. An IPv6 address that carries an IPv4 address is checked as that
IPv4 address.** NAT64 (`64:ff9b::/96`), 6to4 (`2002::/16`),
IPv4-compatible (`::a.b.c.d`) and Teredo (`2001::/32`) addresses were
classified as public whatever IPv4 address they carry, so on a network with
DNS64/NAT64 an org callback or alert channel whose name resolved to
`64:ff9b::a00:5` reached `10.0.0.5`. The egress guard (org guardrail
callbacks and alert channels), the provider `base_url` guard and Bedrock's
dialer now refuse such an address as they refuse the IPv4 address in it.
An IPv4 range in `mcp.egress.private_allow` does not open the IPv6 form of
an address in it: list the name or the IPv6 range. A NAT64 prefix of the
operator's own choosing is not read.

**F27. Set Budget turns budgets on.** A budget saved from Budgets > Set
Budget was stored but never enforced: the push left the organization's
budgets off unless it had switched them on in Org Config. Now budgets are
on when any level has a limit above 0 and the organization never chose; an
explicit off stays off; removing the last level turns them off. The Budgets
page shows the same switch, "Enforce budgets", as Org Config > Budgets.
From the gateway's `org_sections_enforced`, the page says "Not enforced on
this gateway" when that gateway does not run the budget plugin, and
"Enforcement unknown" when the gateway does not report it.

**F28. Throttle throttles.** "When Limit Exceeded: Throttle" behaved as
Warn. Now, past the limit, the budget admits its "Requests per minute"
(`throttle_rpm`, a whole number from 1, default 1) in each clock minute on
each gateway replica, as the console says, and refuses the rest with 429
`budget_throttled` and `Retry-After` (the seconds to the next minute);
under the limit every request is admitted. A request
that another level refuses takes no throttle slot. `throttle_rpm` is a new
field of a budget level and of the organization budget in the admin
contract.

**F29. The Alert Threshold reaches the gateway.** Set Budget's Alert
Threshold (%) was dropped, so the warning always came at 80% of the limit.
Now it is the budget's `warn_threshold` (on a team, user, key or tag
budget, its `alert_thresholds`): from that share of the limit, each
request's log carries `org_budget_warning`. The dialog takes a percentage
above 0 and up to 100; a stored value outside that range is not sent.

**F30. The Organization or Hard Limit budget saved last is enforced.**
With both set, the Organization budget always won, so a later Hard Limit
save was ignored. Set Budget now marks the budget it saves beside another
one (`in_force` in the stored entry), that one is enforced whole, and the
Budgets page shows the other as "Not in force". For budgets saved before
this release, Organization stays in force until one of the two is saved
again, and the page says so: a Hard Limit saved after an Organization budget
reads "Not in force" until then. The throttle rate and alert threshold
stored with the budget in force apply at once, without a new save.

**F31. Budget bars show real spend.** The bars read a `spent` value that
nothing writes, so they always showed $0.00. Each organization-level bar
now shows the organization's spend for that budget's period from the
request logs: `GET /agentcc/spend-summary/` also answers a signed-in
console user now, with their own organization only (the gateway's admin
token still reads every organization). Team, user, key and tag budgets are
listed one per entry; their spend is counted by the gateway and is not
shown on the page. Roles & Access no longer shows "Auth Enabled: No" (the
console never received that setting); it says how the gateway identifies a
request.

**F32. Saving an organization's config no longer resets its budgets.**
Every save of an organization's config cleared that organization's budget
counters on the gateway, so each budget started again from $0 after any
change. The counters are kept now, also when the config is removed; each
still resets at the start of its period.

**F33. A budget set partway through a period counts the period's spend so
far.** The gateway counted an organization's spend only while its budgets
were on, and its start-up seed skipped an organization whose budgets were
off, so a budget set below what the organization had already spent this
period (Set Budget turns budgets on) admitted requests until that much more
was spent, while the Budgets page's bar showed it exceeded. The gateway now
counts every organization's spend at the organization level, whether its
budgets are on, off or not set, and each team, user, key and tag budget an
organization configures, on or off; its start-up seed covers every
organization. The Budgets page says that the gateway checks each limit
against its own count, which can be lower than the bar (see Known limits).
Set Budget's limit field now names the period the gateway applies (the
organization's Budget Period in Org Config > Budgets) instead of "Monthly".

**F34. Email alerts are sent.** An email alert was saved and counted
against the plan's email-alert limit but never sent: only Send test reached
a mail provider. Now each active alert is sent through its own provider
(SMTP, SendGrid or Resend). Error Occurred, Guardrail Triggered and Budget
Exceeded are recorded when the gateway's request log reaches the platform,
and the email is started on Temporal, never on the request that delivered
the log. Error Rate Spike, Latency Spike and Cost Threshold are checked
every minute against the organization's own request logs over the alert's
window (`window_minutes`, default 5): the error rate and the p95 latency
only with at least `min_requests` requests (default 5), against
`error_rate_percent` (default 5) and `latency_ms` (default 5000); spend
against `cost_usd` (default 10). Each alert sends at most one email per
`cooldown_minutes`; events that arrive inside the cooldown are sent
together in the next email, with how often each happened. A threshold that
stays crossed is sent again after each cooldown. A failed send is recorded
on the alert (`last_error`, shown on the Email Alerts card), logged with the
alert's id, kept and retried on the next minute's check, or sooner when the
organization's next request event is recorded; it never fails the log
delivery.

**F35. Budget Exceeded is produced.** Webhooks and email alerts offered
Budget Exceeded, and nothing produced it. Now a request the gateway refused
for a budget (error code `budget_exceeded`, `org_budget_exceeded` or
`budget_throttled`, from the gateway's own error, never from the caller's
metadata) produces it, once per organization per budget level per budget
period (the refusal's `budget_exceeded_level` and `budget_period_start`),
or, when the refusal names no level, once per error code per UTC day.

**F36. Webhook retries run.** Retry on a webhook event only set it back to
pending, and no worker ever delivered pending events, so a failed delivery
was never tried again. Now a schedule delivers due events every 30 s,
waiting 30 s after the first failed attempt and doubling the wait after
each, up to the event's `max_attempts` (5); Retry starts the delivery at
once, off the request. One event is never sent twice by two workers at the
same time.

**F37. Analytics charts are bucketed at the range's size.** The console
asks for 5-minute buckets up to 6 h, 15-minute up to 24 h, hourly up to 7
days, 6-hour up to 30 days and daily beyond, and every one of them was
answered with hourly buckets (a 1 h range had 2 points, 30 days 721). Each
now gets its own bucket size (C59).

**F38. Retry, failover and circuit-breaker status lists match the
provider's own status.** A provider adapter answers a provider's 5xx as 502,
and the lists were matched against that 502 only: a list naming the
provider's code (503, 500, 529) never matched an outage, and only a list
naming 502 matched any provider 5xx. A list now matches the status the
client gets or the provider's own (kept beside the 502 for OpenAI-compatible
and Azure providers and on every unparsed error; read from the error code
for Cohere, Bedrock, Anthropic and Gemini). Lists that name 502 match as
before, and the default lists are unchanged. "Retry on Timeout"
(`routing.retry.on_timeout`) and failover's `on_timeout` now act on a
provider timeout (504 `gateway_timeout`, or a provider's 408 or 504);
before, an error with a status was never checked against `on_timeout`. A
circuit breaker counts a provider timeout as a failure whatever its
`on_status_codes`.

**F39. The response cache never sends its Redis password in plaintext when
`tls` is set.** With `cache.redis.tls: true` the gateway connected without
TLS and sent `AUTH` with the password in clear. Every connection is now TLS
or fails (U19).

**F40. Console batch jobs run as your organization.** Settings > Batch
Jobs sent the batch to the gateway with the admin token alone, so under
request auth every item ended `invalid_api_key: Invalid or missing API key`
and no provider was called; with auth off the items ran on the gateway
operator's own provider key with no organization. The console now mints a
key for your organization for each batch (named `console-batch-<id>`,
listed with your API keys, owned by the user who submitted it, expiring 24 h
after it was made) and the gateway runs every item as that key (C67). The
key is revoked as soon as the batch is seen completed, failed or cancelled,
and in any case 24 h after the batch was submitted. A batch's status and
results are read and cancelled only for your organization. Console batch
jobs need a single gateway replica (C67; the Helm chart runs one by
default): with several, a submit can be refused and a batch's status can
answer "Gateway error ... 404". Each item's client address is the console
server's, so an organization IP allowlist (on a gateway that enforces it,
U16) must include that address; otherwise every item of a console batch
answers 403.

**F41. Only an organization's Owner or Admin can submit or cancel a batch
job.** Submitting or cancelling a console batch spends the organization's
credits on its providers, and any member, a Viewer included, could do it.
Anyone but an Owner or Admin now gets 403 and nothing reaches the gateway.
Every member can still follow a batch's status and results, and Check
Health stays open to every member. Batch jobs never ran before this release
(F40), so no member loses a batch that worked.

**F42. Webhooks subscribed to Batch Completed receive it.** The Webhooks
page offered the Batch Completed event, but nothing produced it. The first
time the console or the `agentcc-batches` schedule (U20) sees a batch
completed, failed or cancelled, every active webhook of the organization
subscribed to `batch.completed` receives one event, once per batch:
`{"event": "batch.completed", "batch_id", "org_id", "status", "total",
"created_at", "completed_at", "summary"}`, where `summary` is the gateway's
(`total_cost`, `total_input_tokens`, `total_output_tokens`, `completed`,
`failed`, `cancelled`). `status` is the gateway's `completed` or
`cancelled`, or `failed` for a batch the gateway no longer holds (it
restarted, or the finished batch's hour passed) 24 h after it was
submitted; that event has no `summary`, and adds `"outcome": "unknown"` and
an `error` saying so. Delivery and retries are the webhook's usual ones.
The console shows such a batch as failed, and stops polling it, as soon as
its page reads it after those 24 h; a finished batch whose results the
gateway no longer holds shows the status it finished with, without results,
instead of "Gateway error ... 404".

**F43. An organization's alert rule no longer fires on every request.** A
rule saved without a cooldown fired its channels on every request past its
threshold. Now, after a rule fires, it waits its cooldown before it can fire
again, while its condition still holds. A rule saved without a cooldown, or
with one that is not a duration, waits 15 minutes. `0s` is honoured: the rule
fires on every request past its threshold. A config push (a save in any
section) no longer restarts the cooldown of a rule whose name is unchanged.
Monitoring > Create Rule has a Cooldown field (it starts at 15m), and the
Alert Rules table shows each rule's cooldown, or "15m (default)".

**F44. A Monitoring alert rule says "Active" only when this gateway runs
it.** The Status chip said Active for every rule that was not disabled. It
now reads which org config sections the gateway reports it enforces
(`org_sections_enforced` in `GET /-/config`): Active when that list includes
`alerting`; "Not enforced on this gateway" when it does not; "Enforcement
unknown" when the gateway does not report the list; "Alerting off" while
the organization's alerting switch is off.

**F45. Monitoring's Live Metrics cards open the Analytics tab they name.**
Error Rate, Avg Latency and Cost opened the Usage tab. Each card now opens
its own tab (Usage, Errors, Latency, Cost). The request card is labelled
"Requests (24h)", the count it shows; it was labelled "Request Rate".

**F46. "Gateway Connected" is ticked only when the gateway is healthy.**
The Overview's Getting Started step was ticked whenever the platform listed
a gateway, which it always does, even when the gateway was unreachable. It is
now ticked only when the platform's last health check of the gateway
succeeded. While the gateway is not healthy, the Overview offers Check Health
to every member, and the check reports its real result ("Gateway healthy",
or "Gateway unreachable" with the reason).

**F47. Settings shows the gateway's own settings.** The Settings cards
read blocks the config action never returned, so every gateway showed
dashes for its timeouts, "Request Logging: Disabled" and "Last Health Check:
Never". They now show the gateway's read, write, idle and maximum request
times, its request logging, body logging and content mode, the
organization's last health check with its outcome, and the org sections
this gateway enforces (C70, C71); a value the gateway does not report
reads "Not reported". The Batch API card says batches live in the gateway
node's memory (a restart loses them), that concurrency is set per
submission (10 when a submission sets none) and that a submission may be up
to 10 MiB. Shutdown Timeout and the log format, which no gateway reports,
are no longer shown.

**F48. Provider Health shows each provider's own health.** Its chip was
Healthy for every provider (C69). The table now says how the status is
derived, shows why each row has its status, labels latency as the 24-hour
average (it said P50) and has no circuit breaker column. A provider the
config push leaves out reads "Not pushed" with the reason. Org Config >
Providers no longer offers per-organization overrides it had no field for;
it links to Providers > Provider Config, where each provider's Edit dialog
is, and shows each provider's status and reason.

**F49. The Guardrails Test tab says what happened.** A check that warned
showed "Request passed all guardrails", a block showed "BLOCKED (446)", a
provider's 429 or 500 showed a green OK, and Recent Tests showed every test
that was not a block as OK. The tab now shows Blocked (403); Warned or
Logged, with the check names when the gateway sends them; Passed; or Error
with the HTTP status and the gateway's message, in the result and in Recent
Tests. Its help text names 403 `guardrail_error` and the
`x-agentcc-guardrail-*` headers instead of 246 and 446. The Guardrails Logs
tab colours each request by the strongest action its checks took (block,
warn, log).

**F50. A malformed URL stored under a name two entries share no longer
locks a save out.** The checks that refuse a save introducing a malformed
alert channel or guardrail callback URL let a URL stand when the same name
already holds it unchanged. They remembered one URL per name, so with two
alert channels or two guardrail checks of the same name, the first one's
unchanged malformed URL (saved before those checks existed) read as new, and
every gateway save of the organization answered 400, saves that touch
neither alerting nor guardrails included. Each name now holds every URL
stored under it. A new malformed URL under a shared name is still refused,
naming its own field, and another name never vouches for one.

**F51. An organization keeps its last good config when the platform cannot
build a new one.** When the platform cannot build one organization's
config for the gateway's sync, it still serves every other organization's
and names that one in `unbuilt_org_ids`; the gateway keeps the config it
already holds for each organization named there. An organization that is
neither served nor named is dropped, as before.

**F52. Rotate and Expiry of a gateway key work.** Rotate in the key menu made
another active key, left the old one working and showed an error. It now gives
the same key a new secret, shown once, and ends the old secret with no grace
period: at once on the gateway replica that gets the change, and within a
minute on the others. The key keeps its ID, owner, tags, limits, expiry and
spend. "Rotate secret" still lets you choose a grace period. An API client can
do the same with `rotates_key_id` and `revoke_rotated_key: true` on
`POST /agentcc/api-keys/`. Only the person a key belongs to can rotate it. An
organization Owner or Admin can also rotate a key that belongs to no one, and
can still change and revoke every key. A key's Expiry was dropped when the key
was created and refused when it was edited. It is now saved and enforced; a
changed or removed expiry applies within a minute. A key that has already
expired cannot be used again. The expiry of an Omega EE agent key or deployment grant can
only be moved earlier. Keys that Rotate added in an earlier release stay
active and are listed under the same name. Your apps still use the oldest of
them, because the secret of a newer one was never shown: revoke only the newer
ones that were never used.

**F53. Agents on Gemini 3 go on after several tool calls at once.** Gemini
signs only the first of the tool calls it makes together. The gateway asked for
a signature on every call and refused the next turn with
`tool_history_incompatible`. It now asks for one in each assistant message that
calls tools. A user or system message that follows a tool result is sent to
Gemini as a turn of its own.

**F54. Credits, budgets and rate limits use Redis again by themselves after an
outage.** When Redis fails, the gateway stops calling it and tries again after
about 15 seconds. A check that only asked whether Redis is back, such as a
metrics scrape, could use up that try, so a gateway with few calls could stay
without Redis although it was back. Now only a call that goes to Redis uses it.
If Redis came back without its data, calls on prepaid keys are still refused
until the gateway restarts, as before.

### Present but switched off

- **Managed models and credits.** The code to serve models with FutureAGI's
  own upstream keys, hold and settle prepaid credit, and answer 402 is in
  this release, but nothing turns it on. No shipped config marks a provider
  `managed: true`. Without one, the managed admin routes answer 404
  `managed_models_disabled`, and the console offers no managed models (N7).
  Do not mark a provider `managed: true` in this release: settled
  managed spend does not reach the billing ledger yet.
- **Managed tools.** `tools.enabled` defaults to false, and a managed tool
  call answers 503 `managed_capability_unavailable`.
- **Settings that nothing reads yet.** `security.*`,
  `telemetry.overhead_header`, `responses.hollow.*`, `runtime_tokens.*` and
  `managed.upstream_key_mode` are parsed and have no effect.
- **Audit sinks other than stdout, and `cluster.redis_url`.** The audit log
  is written to stdout only (JSON lines; ship them to a SIEM with your log
  collector). An `audit.sinks` entry of type `file` or `webhook` is
  accepted and writes nothing, and the audit events carry no hash chain.
  Cluster membership is per node (`GET /-/cluster/nodes` lists the node
  that answers), and `cluster.redis_url` is not read; replicas share rate
  limits, budgets, credits, key revocations and key rotations through the
  `redis` block instead. The gateway starts with either set and names each
  in one startup warning.

### Known limits

- **Releases are not signed yet.** The release workflow on this branch adds
  an SBOM, checksums, a keyless signature and a SLSA provenance
  attestation, but no release has run it yet
  ([supply-chain.md](security/supply-chain.md#what-the-release-workflow-does-ci-only)).
- **MCP full-content capture is a separate opt-in.** It exports tool inputs and
  outputs to the organization's collector and masks known credential formats;
  other sensitive content may still be exported. MCP body export is off by
  default, requires admin consent plus `otel.include_bodies`, and respects
  restrictive content modes and retention. This MCP guarantee does not describe
  model-request span bodies or caller metadata on other tracing paths.
- **What a check on the answer reads.** It reads the answer's text on the
  five routes in C30. It does not read the output of other APIs that return
  model text: audio transcriptions and translations, OCR, the Assistants API
  and Realtime. An organization's `data-leakage-prevention` and
  `hallucination-detection` read a plain-text answer only. They do not read
  an answer whose content mixes text with images or audio, a model's
  reasoning, or Gemini's thought summaries. On a stream a check reads the
  answer when the stream ends. A blocking check holds the stream until then
  (C25): the client gets the response's headers at once and the answer only
  once it is complete and has passed, and a stream over 10 MiB is refused.
  A check that does not block holds nothing and reads the answer's first
  2 MiB. Tool calls in a stream are not assembled. The streaming checker,
  which reads a chat stream as it goes, runs only the rules in the gateway's
  config file; in stop mode it holds the stream too, and stops the
  provider's stream as soon as a rule blocks. A rule that rewrites the
  answer (PII masking at the post stage) cannot rewrite an answer passed
  through to the provider's own API, which the client gets as the provider
  sent it (C25, C26, C30). On the APIs
  whose answer is not model text (C35) there is no answer to withhold: a
  check on the answer in block mode that triggers there is recorded as
  logged.
- **What a held stream costs.** Until its checks have run, a held stream
  (C25) keeps in memory up to 10 MiB of the response's frames (the held
  frames) and up to 10 MiB of the answer assembled for the checks (the
  capture). A stream past either limit is refused with `answer_unavailable`,
  or `stream_blocked` when the streaming checker's own check blocks it.
  Neither refusal releases the withheld content.
  On chat, the streaming checker also keeps the text it has read, and
  neither limit bounds that text. There is no gateway-wide limit on what
  held streams keep together, so many long answers held at once grow the
  gateway's memory by up to about 20 MiB each for the held frames and the
  capture, plus, on chat with the streaming checker on, the text the
  checker has read. Nothing is sent while a stream is held, not even
  keep-alive comments, so a client with a short idle-read timeout may give
  up on a long answer.
- **What a check on the request reads.** It reads the request's text on
  `/v1/chat/completions`, `/v1/completions` and the routes in C32 and C35
  (the console's Guardrails page lists them), and on async, batch and A2A
  requests, which are chat requests. Each batch item runs through the chat
  handler as the submitted `x-agentcc-batch-key`, including that key's
  organization and its guardrails (C67, F40). With request auth disabled,
  a submission without a batch key runs with no organization, so only the
  config file's rules apply to its items. It does not read Realtime,
  which answers 501 in this release. On a transcription, a translation and
  OCR the input itself (the audio, the document) is not text: a check that
  would block or rewrite such a request refuses it (C35). On the other
  routes it reads text only: not images, audio, PDFs or other files inside
  the request, which are neither read nor refused, and not a
  model's reasoning that a request sends back (Anthropic thinking blocks,
  Gemini thought parts, Responses reasoning items and their summaries, a
  chat message's `reasoning_content` and `thinking_blocks`). It does not read what
  is stored at the provider and named by id: the earlier turns a Responses
  `previous_response_id` or `conversation` names, an `item_reference`, a
  stored prompt's own text, files and images by id, or Gemini
  `cachedContent`. A `/v1/completions` `suffix` is not read, nor Gemini
  `executableCode` (code sent to run) or a Vertex AI countTokens
  `instances` list. In the result of a tool the provider runs, and in a
  block or item of a type the gateway does not know, it reads the fields
  that hold text in the providers' APIs (`text`, `title`, `output`,
  `content`, `stdout`, `stderr`, `logs`, `lines`); text under a field of
  another name is not read, nor what the provider sends encrypted (a web
  search result's page content). A rewrite of the request (C33) that runs
  across two fields of one block, or across two prompts of a list, refuses
  the request rather than send it. In a tool call it reads the arguments,
  not the tool's name, up to 64 levels of nesting; a check that would block
  or rewrite a request whose arguments are nested deeper, or begin with more
  than 64 `[` or `{` (free text included), refuses it (C36).
  In a body it passes through or proxies as sent, a value it walks on its
  own (a block or item of a type it does not know, a tool's result, a
  Gemini function response, blocks in blocks) is read up to 64 levels deep;
  a check that would block or rewrite a request holding one nested deeper
  refuses it (C36). `prompt-injection` does not read assistant
  messages, and in system and developer messages counts only the signs of
  text someone else wrote, not instruction wording (C37);
  `system-prompt-protection` and `language` read the user's messages only;
  `input-validation`'s length rules count message content, not tool calls'
  arguments.
- **`mask` runs as `log` on a check that cannot rewrite the request** (C34).
  An organization's check of any type other than `pii-detection` that holds
  the action `mask` (saved by an older console, which offered it for every
  check, or through the API) runs as `log`: it neither masks nor blocks. On
  a self-hosted gateway whose config file has a rule with the same name as
  an organization's check, the organization's check sets that rule's action
  and threshold instead of running on its own; there `mask` runs as `log`
  too, and whether the rule rewrites the request is set by its own
  `remediation` in the config file.
- **An organization's other checks read the request only.** PII, content
  moderation, secrets, keyword blocklist, validation, FutureAGI and
  external provider checks set in an organization's config never read the
  answer.
- **A credential is known by its name.** A key sent in a header whose name
  does not read as a credential (`X-My-Header`, say) is kept in the request
  log as sent, and exported to traces when the trace header allowlist names
  that header (F6). A caller's own metadata dimensions are kept in the
  request log (content mode `none` drops them) and exported to traces as
  sent, whatever their names: only a guardrail check's input and an async
  job's metadata leave out one whose name reads as a credential (F7).
- **A guardrail webhook receives the request.** A webhook check still sends
  the URL its config names the request, the client's address, the key's
  id, name and owner and the request's other dimensions (F7). Through the
  platform, only an organization's Owner or Admin can set that URL (F9).
- **The platform checks a callback URL's shape, the gateway checks its
  address.** On save the platform refuses a guardrail or alert URL that is
  not a well-formed http(s) URL with a host and no user, password or control
  character (F10, F11); it does not judge the address, so a host name that
  resolves to a private address saves. What the URL may connect to is decided
  at dial time by the gateway's egress guard against `mcp.egress.private_allow`
  (F10, F11), so a check pushed straight to the gateway, bypassing the
  platform, is still refused the address. A FutureAGI eval check's call to
  the gateway's own `FI_BASE_URL` is operator configuration and is not
  guarded; any other `base_url` an organization sets is (F10, U12).
- **The gateway's admin API returns an organization's credentials to its
  token holders.** `GET /-/orgs/{id}/config` on the gateway's admin API
  returns an organization's whole config in clear, its cache, A2A, audit
  and alerting credentials included (provider credentials and MCP secrets
  are masked there, N14), to whoever holds the gateway admin token. That token is
  operator scope: keep it to the people who run the gateway.
- **Which alert URLs are secret is read from their shape** (F22). A token
  in a URL's host name, or a token that is a short lowercase word in its
  path, is not detected, and the URL stays readable; a plain URL that the
  rule takes for a secret is masked and still delivered.
- **Browsers send only three agent headers by default**: `x-agentcc-user-id`,
  `x-agentcc-session-id` and `x-agentcc-trace-id`; the others need
  `cors.allowed_headers` (C7).
- **No async for organization keys** (C16).
- **What `model: "auto"` does not do** (N2): no benchmark shows that it picks
  better models than a fixed choice. Do not rely on it to steer away from a
  failing provider. Its ranking also lowers a model for latency and errors,
  using what this gateway has recorded for that provider name across every
  organization's calls, so other organizations' traffic can change which of
  your models auto picks. A candidate whose recorded calls all failed takes
  no error penalty at all.
- **Mirroring copies only the operator's own traffic.** On a self-hosted
  gateway whose config file sets `routing.mirror`, only a request made with
  an internal key or license authorization is copied to the mirror target,
  unbilled, on the gateway's own provider credentials. A request made with
  an organization's key is never copied, and config load refuses a rule
  that targets a managed provider.
- **An IP rule is only as reliable as the client address** (U3, C17).
- **The platform still prices a log entry that has no gateway cost from
  its metadata** (C40). When an entry reports no cost and no
  `cost_source`, the platform prices it from `audio_seconds`,
  `input_characters`, `images_generated` and `quality` in its metadata. A
  gateway of this release never lets a caller set those names; a gateway
  before this release does, so an entry from one can be priced on a
  caller's numbers.
- **Some `/v1/responses` requests are not priced** (F3). A stream that ends
  before its last event (the client went away, or the provider's stream
  broke) has no usage to price, so a managed key is not debited for it. A
  background response sent with an organization's own provider credentials
  is not priced either: it counts toward no budget, and neither does a
  stream on such credentials whose last event is over 10 MiB (prepaid
  credit is charged the hold for one, F3). A response that is not streamed
  is read up to 10 MiB: a longer one is cut there, so its usage cannot be
  read and it is not priced on any key, and the client gets the cut body
  with 200.
- **Per-key rate limits and IP allow lists are not offered yet for keys
  made through the platform** (C22). The gateway reads only `log_content`
  from such a key. On a key defined in the gateway's own config file
  (`auth.keys`), `rate_limit_rpm`, `rate_limit_tpm` and `allowed_ips` apply.
  A key's `rate_limit_tpm` is counted on each replica even with Redis (with N
  replicas a key can use up to N times its limit), and it is checked before a
  call and charged with the call's tokens after it, so one request can take a key past
  its limit before the next is refused (429 `token_rate_limit_exceeded`).
  The organization's `per_key_rpm` and `per_key_tpm` (C66) apply to every
  key of the organization, platform keys included.
- **What a token limit counts** (C66). The tokens of the response that
  served the request, the usage it is priced on: an attempt that failed
  before a retry or fallback is not counted. A request holds an estimate
  while it runs only when the gateway reads it as chat messages (chat
  completions and completions, and Messages or Gemini requests translated
  for a provider of another format); a Responses request, or a Messages or
  Gemini request passed to a provider of its own format, holds none and
  counts its reported usage when it finishes. Without Redis each replica
  counts on its own. The org's token limits now also admit a request only
  when its estimate fits, and refuse for good one whose estimate alone is
  over the limit (Unreleased, "Org rate limits").
- **An organization's rate limits do not cover every route** (C66). They
  count and limit chat completions, completions, embeddings
  (`/v1/embeddings`), Responses, Anthropic Messages and Gemini (`/v1beta`)
  requests, and the relayed speech sessions (one request each, counted per
  model only by a model the session's URL names; a session adds no tokens,
  and is refused while a token limit that holds it is spent). Images,
  audio (`/v1/audio/...`), rerank, search, OCR, Assistants, Vector Stores,
  Files, video, realtime and scheduled requests are not counted against
  them and are never refused by them. On Anthropic Messages and Gemini,
  `per_user_rpm` reads the user only from `x-agentcc-user-id` or
  `x-agentcc-user`; a request without one is not limited per user.
- **A cached answer is not rate-limited** (C66). An answer served from the
  response cache is not counted against, or refused by, any rate limit: the
  cache answers before the rate limit is checked.
- **A cache hit on `/v1/completions` through an OpenAI-compatible provider
  is answered 500.** Such a provider gets the legacy request as written.
  Its answer is stored, but a later request that hits the entry is answered
  500 `internal_error` ("no response from provider") without calling the
  upstream, and without the cached answer. Entries are keyed by the chat
  form of the request, not by its route, so an entry a matching
  `/v1/chat/completions` request stored is hit the same way. A
  `/v1/completions` request translated for any other provider is served
  from the cache. This needs a response cache the gateway's operator turned
  on and an organization that turned its own on; the hosted gateway's cache
  is off (H2).
- **An organization's settings reach the other replicas at their next
  sync.** A change saved in the console is pushed to one gateway replica,
  which applies it at once. Additive or relaxing changes reach every other
  replica within the control-plane sync interval
  (`control_plane.sync_interval`: 60 s by default in `docker-compose.yml`
  and Helm; at the gateway's own default of 0 there is no periodic sync,
  and the other replicas keep the old settings until they restart). In this release a restrictive
  change also reaches the other replicas only within the sync interval;
  it does not reach every replica at once. Key revocations are separate: they reach every replica that
  shares the gateway's Redis at once (C19).
- **A budget's throttle is counted on each gateway replica.** Past the
  limit, each replica admits `throttle_rpm` requests a minute, so N replicas
  admit up to N times that. The spend the limit is checked against is shared
  through Redis when the gateway has one.
- **The gateway checks a budget against its own count of the spend.** The
  Budgets page's bars read the request logs; the gateway counts spend as it
  answers, and when it starts it reads this period's spend from the request
  logs for its default budget period (monthly unless the gateway's config
  sets another). Its count can be lower than the bar in these cases (the
  page says it can be lower after a restart or a change of period):
  - After a restart, a budget over another period (a daily or weekly
    budget on a monthly gateway, or a monthly budget on a daily one)
    counts from the restart. The logs count
    spend by key id and by the body's user or the key's owner; key budgets
    count by key name and user budgets by the request's user (C54), so a
    key budget, and a user budget for a user named only in
    `x-agentcc-user-id`, is not seeded either. The organization level is
    seeded for every organization, its budgets on or off.
  - A budget whose period changes can count less than the new period's
    spend until that period next starts: the gateway counts the
    organization level in its current period only.
  - A team, user, key or tag budget added partway through a period counts
    from when it is added (or from the next restart, for one the seed
    covers).
  - Gateway replicas that share no Redis each count only the spend they
    answer, on top of their start-up seed.
  - On a gateway with Redis, in the period this release is deployed, an
    organization whose budgets were off before the deploy counts the spend
    seeded at that period's first gateway start plus what it spends after
    the deploy; the spend between the two is not counted until the next
    period.
- **An alert rule's cooldown is per gateway replica** (F43). Each replica
  keeps when a rule last fired in its own memory, so with N replicas a rule
  can fire up to N times in one cooldown, and a restart forgets it. The
  request that fires an alert waits for the channels to answer (each one up
  to 10 seconds) before its response is sent.
- **Chat parameters the Anthropic, Gemini and Bedrock adapters do not send.**
  A chat request translated for one of these providers loses these fields,
  with no error or header to say so: on Anthropic and Bedrock, `n`, `seed`,
  `presence_penalty`, `frequency_penalty`, `logit_bias`, `logprobs`,
  `top_logprobs`, `user`, `service_tier`, a `response_format` of type
  `json_object` (only `json_schema` is sent) and a request for extended
  thinking (`thinking`, `thinking_budget` or `reasoning_effort`); on Gemini,
  `n`, `seed`, `presence_penalty`, `frequency_penalty`, `logit_bias`,
  `logprobs`, `top_logprobs`, `user` and `service_tier` (`json_object`,
  `json_schema`, `thinking_budget` and `reasoning_effort` are sent).
  Requests to OpenAI-format providers carry them as sent
  (`TestR7iChatParametersThisAdapterDoesNotSend` in each of the three
  adapters; `TestR7fJSONObjectAndThinkingThisAdapterDoesNotSend` for
  Anthropic and Bedrock, `TestR7fJSONFormatsAndThinkingThisAdapterSends` for
  Gemini).

### Proof

Only runnable tests and scenario scripts present on `dev` are listed below.
Go tests run with `go test ./...` in `agentcc-gateway`. `sc/NN` is a
scenario script in `agentcc-gateway/scripts/scenarios/`, and a `W…` name is
a gate script in `agentcc-gateway/scripts/scenarios/gates/`; both run the real
gateway binary against a mock upstream and need Redis (`make scenarios`).
Django tests are in `futureagi/agentcc/tests/`, and frontend tests sit next to
their components in `frontend/src/sections/gateway/`.

| Id                             | Proof                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| H1                             | A code default in `agentcc-gateway`: a provider offers credits only when its config marks it `managed` (`internal/providers/registry.go:106-107`), and managed models are switched on only when such a provider exists (`cmd/agentcc/wiring_catalog.go:32-39`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| H2                             | FutureAGI's hosted config template sets `cache.enabled: false`. The gateway builds its response cache only when `cache.enabled` is true (`cmd/agentcc/main.go:323-355`); an organization's own setting can only turn it off (`internal/plugins/cache/plugin.go:79-80`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| H3                             | A code default in `agentcc-gateway`: A2A is off unless `a2a.enabled` is set (`internal/config/config.go:1866-1867`), and `/a2a` is routed only then (`internal/server/server.go:685`, `:802`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| H4 | FutureAGI's hosted config template sets `mcp.enabled: true` with the endpoint `/mcp`; `agentcc-gateway/scripts/scenarios/97a_cn_release_proof_static.sh` (two organizations with two users each: an organization's servers and catalogue apps reach only its keys, metadata and private addresses are refused, one record per call, write tools denied, `mcp.enabled: false` answers 404, no credential in a log, a response or a read; it writes a receipt naming the commit); `W3b_isolation_live.sh` |
| H5                             | `TestAsyncIsRefusedToOrgKeys` (C16)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| H6                             | N7                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| H7                             | C35                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| H8                             | C36, C37, C39                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| U1 | `TestLoad_RefusesInsecureAdminToken`, `TestLoad_RefusesEmptyConfiguredAdminToken`, `TestLoad_RefusesInsecureControlPlaneToken`, `TestAdminTokenProblem_SharedCases`, `TestStartup_RefusesThePublishedAdminToken`, `TestStartup_DevFlagAllowsAnInsecureAdminToken` |
| U2                             | `config.Validate` (`mcp.enabled needs a state key`); the start-up refusal rows of `W2c_live_rows.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| U3                             | The client-IP tests in `internal/middleware/clientip_test.go`, including the start-up warnings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| U4                             | `config.validateShippedShellRefusals`; the start-up refusal rows of `W2b_live_rows.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| U5                             | `config.validateShippedShellRefusals`, `missingFutureAGIField`; `sc/03` (V1)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| U6                             | `python manage.py makemigrations --check --dry-run`; `futureagi/agentcc/migrations/0044_merge_r12_prism.py`; `futureagi/ee/usage/migrations/0030_managed_credit_ledger.py` and `futureagi/ee/usage/tests/test_ledger_migrations.py` |
| U7                             | `TestChatCompletion_ResponseCacheNeverCrossesOrgs`, `TestBuildCacheKey_*`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| U8                             | `TestOutcomeLastAndPrevExpireAfterAnHour`, `TestOutcomeRemembersOnlyAgentTaggedOrManagedTraffic`, `TestOutcomeSignalKeysCarryTheRedisPrefix`; `sc/28` (G18)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| U9                             | `TestLoad_DefaultAboveTheCeilingFails`, `TestValidate` (max request timeout below the server default), `TestLoad_MaxRequestTimeoutDefaultsToWriteTimeout`, `TestLoad_MaxRequestTimeoutAboveTheWriteTimeoutIsKept`, `TestWriteDeadline_ADelayedResponseStillReachesTheClient`, `TestWriteDeadline_ATimeoutReachesTheClientAsJSON`, `TestWriteDeadlineThroughTheServerChain`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| U10 | F5's gateway tests: the gateway refuses such a check without a call (`TestNew_RefusesEnvReference`, `TestOrgFutureAGIGuardrailNeverSendsGatewayEnv`) |
| U11                            | `futureagi/agentcc/services/credential_headers.py` (masks credential headers on request-log ingestion) |
| U12                            | Go `internal/mcp/egress` `callback_test.go` `TestCallbackClientReachesAListedServer` (a `private_allow` entry reaches a private/LAN endpoint); `config.example.yaml` documents `mcp.egress.private_allow` governing these callbacks; `internal/guardrails/futureagi/futureagi_egress_test.go` `TestFutureAGI_OrgListedEvalAPIWorks` (a listed eval API is reached), `TestFutureAGI_OperatorBackendStaysReachable` (no `base_url`, the default, or exactly `FI_BASE_URL` reaches the operator's backend unlisted); `AGENTCC_MCP_EGRESS_PRIVATE_ALLOW`: Go `internal/config` `egress_env_test.go` (`TestLoad_EgressPrivateAllowFromEnvFollowsTheFile`, `TestLoad_EgressPrivateAllowFromEnvIsCheckedAsTheFileIs`, `TestLoad_EgressPrivateAllowUnsetLeavesTheFileAlone`), `internal/guardrails/orgfactory` `TestStandaloneLocalBackendIsReachedWithGuardrailsOn` (`config.example.yaml` loaded with the Standalone value, the guard built from it, an org FutureAGI check reaching a loopback API; refused unset or on another port); Django `futureagi/tests/test_default_install_packaging.py` `test_the_gateway_reaches_its_own_backend_through_the_egress_guard`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| U13                            | `futureagi/agentcc/services/org_config_secrets.py`; Django `test_org_config_credential_masking.py`, `test_org_config_credential_registry.py`, `test_org_config_url_and_webhook_errors.py` |
| U14                            | guardrails `TestPlugin_ARewriteThatTimesOutNeverWritesTheRequest` (a config-file rule and an organization's check that rewrite the request and do not finish within their timeout are refused with 403 `remediation_unavailable` naming the check, with `fail_open` on and off, on chat and on an Anthropic body passed through, and the request stays as sent; run with `-race`), `TestR7MergePluginARewriteThatFailsIsRefused` (the same for such a check that fails before it finishes), `TestPlugin_AnAsyncRewriteNeverWritesTheRequest` (a rewriting rule in `mode: async` never writes the request)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| U15                            | Migration `futureagi/model_hub/migrations/0135_encrypt_provider_and_secret_key_fields.py`, management command `futureagi/model_hub/management/commands/encrypt_provider_credentials.py` (`--dry-run`, `--repair`, `--reverse`), and Django `futureagi/model_hub/tests/test_provider_credential_encryption.py` |
| U16 | `TestR7OrgPluginsInstalled` (real binary, node switches off, a trusted proxy set: org `ip_acl`, a hard budget, a denied tool and an org alert rule each take effect; an org that set nothing is unaffected), `TestR7OrgSectionsEnforcedFollowsTheNode`, `TestR7OrgPluginsInstalledNoRedisForUnsetOrg`; `TestR7OrgIPACLEveryPipelineRoute`, `TestR7NodeIPACLEveryPipelineRoute`, `TestR7KeyAllowedIPsEveryPipelineRoute`, `TestR7OrgIPACLReadsTheTrustedClientIP`, `TestR7ClientIPPlugin`, `TestR7OrgIPACLAsyncJob`; key-gated routes `TestR7OrgIPACLKeyGatedRoutesWithTheNodeSwitch`, `TestR7iOrgIPACLKeyGatedRoutesWithoutTheNodeSwitch`; A2A `TestR7A2ATaskModelCallIPRules`, `TestR7A2ATaskModelCallNodeIPACL`; the trusted-proxy rule `TestR7iOrgIPACLEnforcedOnThePeerWithoutTrustedProxies`, `TestR7iOrgIPACLEnforcedWithTrustedProxies`, `TestR7iNodeIPACLSwitchKeepsOrgRulesWithoutTrustedProxies`, `TestR7iOrgIPACLKeyGatedRoutesWithoutTrustedProxies`, middleware `TestR7iResolvesClientIPAndOrgIPACLWarning`; vitest `OrgConfigEditor.R7iTrustedProxy.test.jsx`, `GatewaySettingsSection.R7ConsoleA.test.jsx`; batch items `TestR7fBatchItemsAreJudgedByTheSubmittingAddress` (real binary: with an org allow list, and with the node switch on, a batch submitted from an allowed address succeeds and one from an address outside the list is refused, including behind a trusted proxy), `TestR7fBatchIPRuleTextsMatchTheGateway`; `TestR7AssistantsSwitch`, `TestR7PrometheusPath` (U17) |
| U17                            | `TestR7AssistantsSwitch` (33 routes, 0 upstream calls), `TestR7PrometheusPath` (custom path 200, `/-/metrics` 404, no admin token 401, no leading slash, unset keeps `/-/metrics`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| U18                            | `futureagi/tfc/temporal/schedules/agentcc_alerts.py` (`agentcc-alerts-evaluator`, `agentcc-webhook-delivery`), `futureagi/tfc/management/commands/register_temporal_schedules.py`, `futureagi/agentcc/migrations/0037_email_alert_last_error.py`, Django `test_email_alert_delivery_status.py` and `test_webhook_outbound_api.py` |
| U19                            | Go `internal/cache`: `TestR7RedisTLSSingleWorks`, `TestR7RedisTLSVerifiesServerName`, `TestR7RedisTLSUntrustedCertificateRefused`, `TestR7RedisTLSClusterWorks`, `TestR7RedisTLSClusterRefusesADatabase`, `TestR7RedisTLSSentinelWorks` (the password reaches the master, not the sentinels), `TestR7RedisTLSSentinelAddressIsTheMasterName`, `TestR7RedisTLSOffPlaintextModesWork`, `TestR7RedisTLSUnknownModeRefused`, `TestR7RedisTLSOffRealRedis`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| U20                            | `futureagi/tfc/temporal/schedules/agentcc_batches.py` (`agentcc-batches`), `futureagi/tfc/management/commands/register_temporal_schedules.py`, Django `test_batch_submit_idempotency.py`, `test_gateway_batch_availability.py`, `test_gateway_batch_owner.py`, `test_gateway_batch_scope.py` |
| U21 | `agentcc-gateway/internal/server/admin_orgs.go` (`PUT /-/orgs/{org_id}/config` and the bulk endpoint decode with `DisallowUnknownFields`, at this release and at the dev baseline, whose `AlertRuleConfig` has no `severity`); contract `r7_monitor_alert_severity_test.go` |
| U22                            | `internal/config`: `TestLoad_WarnsAboutKeysTheGatewayDoesNotRead`, `TestWarnUnreadKeys_ReportsAnOrdinaryUnreadKey`, `TestWarnUnreadKeys_DoesNotLogALiteralCredential`, `TestWarnUnreadKeys_ComposedReferenceAndLiteral`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| U24                            | `sc/65` (an organization's keys list only its servers, never the config file's, which only `mcp.static.org_id` sees); `internal/mcp/tenancy` `TestOrgPoolsIsolated`, `TestStaticPoolNotInOrgLists`; `internal/server` `TestReloadRebuildsStaticPool`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| U25                            | `futureagi/agentcc/migrations/0042_agentcc_mcp_credential.py`, `futureagi/agentcc/migrations/0044_merge_r12_prism.py`, `futureagi/agentcc/management/commands/agentcc_mcp_migrate_secrets.py`, Django `test_agentcc_mcp_migrate_secrets_vault_cutoff.py` and `test_mcp_credentials_vault_and_probe.py` |
| U26 | Helm `hack/rendered_checks.py` (the backend's `AGENTCC_GATEWAY_PUBLIC_URL` is the LLM gateway route's https origin, and is never set without that route) |
| Omega EE upgrade compatibility | `agentcc-gateway/scripts/scenarios/fixtures/omega-ee-attach/check.sh` (the fixtures, their schema, the spec's set digest and the gateway and platform constants they copy); `CW2_ee_provisioning_live.sh`, `CW2c_ee_scoped_key_live.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| U28                            | `agentcc-gateway/scripts/scenarios/64_m8_identity.sh` section 6 (request auth off, the config file's server bound to no organization: a request with no key lists and calls it; a bad key is 401 `invalid_api_key`; no key on `/mcp/v/<id>` is 401 `missing_credentials`) and sections 1 and 5 (with `mcp.static.org_id` set, no key is 401); `internal/mcp` `TestNoKeyAuthServesWithoutAKey`, `TestNoAuthBypassWhenAuthDisabled`; `cmd/agentcc` `TestMCPIdentityInstalledWithRequestAuthOff`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| C1                             | `TestChatEnforcesKeyProviderACL`, `TestCompletionsEnforcesKeyProviderACL`, `TestEveryRoutingEndpointEnforcesKeyProviderACL`, `TestRealtimeEnforcesKeyProviderACL`, `TestKeyACLRecordedBeforeRouting`, `TestKeyProviderACLFailsClosedOnUnresolvedProvider`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| C2                             | `TestMCPEveryMethodWithoutAKeyIs401`, `TestKeyGatedRootsRefuseEveryMethodAndSubpathWithoutAKey`, `TestEveryNonPublicRouteOutsideV1RequiresAKeyOnEverySpelling`, `TestEveryV1RouteRequiresAKeyOnEverySpellingOfItsPath`, `TestRouterRejectsEveryNonCanonicalSpellingOfEveryRoute`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| C3                             | `sc/03` (V1) checks 4 and 5                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| C4 | `sc/03` (V1) checks 1 and 2; `TestScheduledRoutesAll501`; search and realtime `TestR7fSearchAndRealtimeAnswer501`, capabilities `TestR7fNoShippedAdapterServesSearchVideoOrRealtime` (one provider per built-in api_format); README `TestR7fReadmeSaysWhichRoutesAnswer501` (cmd/agentcc) |
| C6                             | Django `test_api.py::TestAgentccAPIKeyReservedMetadata`, `test_reserved_key_metadata_parity.py`; `TestUpdate_RefusesToAddReservedMetadata`, `TestIsBlockedMetadataKeyCostFamily`, `TestCallerCannotForgeRoutingEvidence`, `TestCallerCannotForgeW2Metadata`, `TestCallerCannotSetBillingOrAutoMetadata`, `TestPipeline_MetadataTeamCannotEscalateAKeysRole`, `TestParseMetadataHeader` (the `rbac_` case); `TestCallerCannotSetTheCountLogKeys` (`response_status`, `counted_tokens`, `usage_unreadable`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| C7                             | `TestAgentHeaderInvalid`, `TestAgentHeaderInvalidValues`, `TestAgentHeaderConflict`, `TestR7AgentHeaderValues`, `TestR7AgentUserIDRule`; `sc/12` (G2); `W1_strip_all.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| C8                             | `TestInputTypeUnsupported400`, `TestCohereQueryInputTypePerRequest`, `TestGeminiTaskTypeFromInputType`; `sc/10` (V8a)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| C9                             | `TestCalendarShutdownIsModelExpired`, `TestDeprecationsAgreeWithLiteLLM`; `W2b_live_rows.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| C10                            | `TestNonChatRequestTakesNoModelFallback`, `TestNonChatRouteSendsTheRoutedModel`, `TestNonChatRouteReportsAndPricesTheRoutedModel`, `TestNonChatRouteLogsTheRoutedModel`, `TestNonChatRouteToAModelWithNoPriceIsPricedOnTheRequestedModel`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| C11                            | `TestGeminiGrounded`, `TestGroundedResponseNeverCached`; `sc/04` (V2)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| C12                            | `TestBreakerKeyPerModelAndEndpoint`; `sc/18` (G5) through `W1_breaker_per_model.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| C13                            | `TestMessagesCanonicalPathUsageDialect`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| C14                            | `TestUsageShapeCacheHitWithholdsUpstreamCharge`, `TestUsageShapeByokKeepsUpstreamCharge`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| C15                            | `TestFiles_*`, `TestResponses_*`, `TestAsyncJobs_OtherOrgGetsNotFound`, `TestVideoJobs_*`, `TestA2ATasks_AnotherOrgCannotReadATask`, `TestA2ATasks_NoOrgTasksAreOnlyForNoOrgKeys`, `TestMCPSession_AnotherKeyCannotAttachTheStream`, `TestMCPSession_AnotherKeyCannotCallInsideTheSession`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| C16                            | `TestAsyncIsRefusedToOrgKeys`; for internal keys and auth off: `TestAsyncJobs_RunWithTheRoutingOfTheSameSyncRequest`, `TestAsyncJobs_OneOrgCannotHoldEveryAsyncWorker`, `TestAsyncJobs_OneOrgCannotFillTheAsyncQueue`, `TestAsyncJobs_JobTimeoutIsTheOperatorsCap`, `TestAsyncJobs_DeleteCancelsTheRunningProviderCall`, `TestAsyncJobs_LicenseAuthorizedRequestCannotQueueAJob`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| C17                            | `TestKeyGate_EnforcesIPRestrictionsOnEveryGatedRoute`, `TestKeyGate_GlobalIPACLComesBeforeTheKey`, `TestCheckClient_AppliesEveryRuleThePipelineApplies`; the client address: U3                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| C18                            | `TestGuardrailPolicyOverride_KeyWithoutPermissionIsRefusedBeforeTheProvider`, `TestGuardrailPolicyOverride_OutputGuardrailBlocksWithoutTheHeader`; on every route a check on the request reads (13 routes, chat as the control): `TestGuardrailPolicyOverride_EveryRouteRefusesAKeyWithoutPermission`, `TestGuardrailPolicyOverride_EveryRouteAppliesAPermittedOverride` (`disabled`, `log-only`, `strict`, an invalid value), control `TestGuardrailPolicyOverride_EveryRouteRunsTheRuleWithoutTheHeader`; on the C35 routes `TestGuardrailPolicyOverride_OtherAPIs` (no permission, `disabled`, `log-only`, `strict`, an invalid value, no header) and `TestGuardrailPolicyOverride_SearchReadsTheHeader`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| C19                            | Django `test_api.py::TestAgentccAPIKeyDelete`, `test_services.py::TestDeletedKeyRevocation`; `TestSyncFromHashes_KeepsARevokedKeyRevoked`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| C22 | `futureagi/tfc/tests/test_error_code_registry.py` |
| C23                            | `TestChatCompletion_HeaderIsHeldAtTheCeiling`, `TestResolvedTimeoutsAreHeldAtTheCeiling`, `TestModelTimeoutAboveTheCeilingIsHeldWithoutAHeader`, `TestEmbedding_ModelTimeoutAboveTheServerDefaultSurvives`, `TestTimeout_MaximumHoldsOverTheHeader`; not held: `TestMCPStreamOutlivesDefaultTimeout`, `TestAsyncJobRunsPastTheRequestCeiling`, `TestRoutedAsyncJobTimeoutMatchesTheSynchronousRequest`, `TestSpeechRelaySessionOutlivesTheRequestCeiling`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| C24                            | `TestEmbedding_TimeoutHeaderReportsTheLimitThatApplies`, `TestChatCompletion_ProviderCeilingIsReadFromBuiltProviders`, `TestChatCompletion_InternalKeyReportsTheFallbackProviderCeiling`, `TestOrgKeyOnEmbeddingsReportsTheOrgInstance`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| C25                            | `TestPostBlockNonStream_StaticRuleAnswersTheGuardrailError`, `TestPostBlockNonStream_OrgCheckAnswersTheGuardrailError`, `TestPostBlock_PreAnsweredRequestAnswersTheGuardrailError`, `TestPostBlockStream_CheckerStopsTheStream`, `TestPostBlockStream_CheckerBlocksAtTheEnd`, `TestPostBlockStream_EndOfStreamCheckAnswersTheGuardrailError`, `TestPostBlockStream_DisclaimerModeKeepsTheDisclaimer`, `TestPostBlock_PassingAnswerUnchanged` (each log entry checked against log-entry-v2); `TestPlugin_OrgPostBlock`, `TestPlugin_OrgLeakageBlockWithholdsTheAnswer`, `TestPlugin_PostBlockRecordsTheGuardrailError`, `TestPlugin_PostBlockWithNoAnswerKeepsTheRequestError`; which organization checks read the answer: the `Stage()` of each guardrail in `internal/guardrails`; streams a blocking check holds: `TestStreamHold_BlockedAnswerNeverReachesTheClient`, `TestStreamHold_HeldStreamStartsWhenTheAnswerIsComplete`, `TestStreamHold_CheckerNeverRelaysAChunkItHasNotChecked`, `TestStreamHold_AnswerOverTheBoundIsRefused`, `TestStreamHold_AnswerTheChecksCannotReadWholeIsRefused`, `TestStreamHold_BlockedAnswerIsNeverCached`, `TestStreamHold_RequestDeadlineNeverReleasesABlockedAnswer` (the streaming checker on chat too), a held stream that ends early or whose check outlasts the deadline: `TestStreamHold_CheckerReadsTheTailAtTheDeadline`, `TestStreamHold_CheckerReadsTheTailOnAnUpstreamError`, `TestStreamHold_DeadlineDuringAnOrgCheckNeverReleasesTheAnswer` (every streaming route), `TestStreamHold_DeadlineDuringARuleNeverReleasesTheAnswer`, the streaming checker under the org's policy: `TestStreamHold_CheckerRunsTheRulesUnderTheOrgPolicy`, `TestChatStreamUsage_GuardrailBlockKeepsItsErrorEvent`, controls `TestStreamHold_PassingAnswerGoesOutAsItCame`, `TestStreamHold_RequestDeadlineReleasesWhatPassed`, `TestStreamHold_CheckerPassesTheWholeAnswer`, `TestStreamHold_NoBlockingCheckStreamsAsItComes`, `TestStreamHold_ACheckOnTheRequestDoesNotHold`; which checks hold a stream: `TestPlugin_MarksWhichChecksBlockTheAnswer`, `TestStreamChecker_Blocks` in `internal/guardrails`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| C26                            | `TestPostBlock_EverySurfaceAnswersTheGuardrailError`, `TestPostBlockStream_EverySurfaceEndsWithTheGuardrailError`, `TestPostBlock_AsyncJobFailsWithTheGuardrailError`, `TestPostBlock_BatchItemFailsWithTheGuardrailError` (each log entry checked against log-entry-v2); A2A tasks: `TestA2ATaskWhoseAnswerACheckWithholdsFailsWithTheGuardrailError` and, on the a2a server's own pipeline path, `TestPipelineTaskWhoseAnswerACheckWithholdsFailsWithTheGuardrailError`; controls `TestPostBlock_EverySurfaceServesAPassingAnswer`, `TestPostBlockStream_EverySurfaceStreamsAPassingAnswer`; the held stream on every streaming route, translated and passed through: `TestStreamHold_BlockedAnswerNeverReachesTheClient`, controls `TestStreamHold_PassingAnswerGoesOutAsItCame`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| C27                            | `TestPostBlock_EverySurfaceAnswersTheGuardrailError` (case "completions stream / refused before the provider")                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| C28                            | `TestErrorFromCanonical` (case `guardrail_block`) in `internal/translation/anthropic`, `TestErrorFromCanonical_AllTypes` in `internal/translation/gemini`; the translated cases of `TestPostBlock_EverySurfaceAnswersTheGuardrailError`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| C29                            | `TestGenAIStreamViaCanonical_EndsWhenTheUpstreamEnds`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| C30                            | `TestAnswerCheck_EverySurfaceWithholdsABlockedAnswer`, `TestAnswerCheckStream_EverySurfaceEndsWithTheGuardrailError` (bodies logged and not), `TestAnswerCheck_EveryGeminiCandidateIsRead`, `TestAnswerCheck_EveryCompletionChoiceIsRead`, `TestAnswerCheckStream_EveryChatChoiceIsRead`, `TestAnswerCheckStream_CheckerRulesAreNotReadTwice`, controls `TestAnswerCheck_EverySurfaceReadsTheAnswerInWarnMode`, `TestAnswerCheck_EveryCompletionChoiceIsReadInWarnMode`, `TestAnswerCheck_AsyncJobFailsWithTheGuardrailError` (each log entry checked against log-entry-v2); `TestPlugin_MarksWhichChecksReadTheAnswer`, `TestSSEAnswer_*`, `TestGenAIStreamDelta_KeepsCandidatesApart`, `TestResponsesStreamDecoder`, `TestResponsesAnswer`; a held stream's answer read whole or refused: `TestStreamHold_HeldStreamStartsWhenTheAnswerIsComplete`, `TestStreamHold_AnswerTheChecksCannotReadWholeIsRefused`, read whole when the request's deadline fires during the check: `TestStreamHold_DeadlineDuringAnOrgCheckNeverReleasesTheAnswer`, `TestStreamHold_DeadlineDuringARuleNeverReleasesTheAnswer`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| C31                            | `TestAnswerCheck_BackgroundResponseIsRefusedWhenACheckWouldBlock`, controls `TestAnswerCheck_BackgroundResponseIsSentWhenNoCheckWouldBlock`, `TestAnswerCheck_UnreadableAnswerIsWithheldWhenACheckWouldBlock`; `TestEngine_BlockingPost`, `TestPlugin_RefusesARequestWhoseAnswerNoCheckCanRead`, `TestPlugin_WithholdsAnAnswerNoCheckCanRead`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| C32                            | `TestRequestCheck_EverySurfaceRefusesABlockedRequest` (an organization's `pii-detection` and the config-file rule, each in block mode, on every route; the provider is never called), `TestRequestCheck_MessagesPassThroughReadsEveryText`, `TestRequestCheck_GenAIPassThroughReadsEveryText`, `TestRequestCheck_ResponsesReadsEveryText`, `TestRequestCheck_UnreadablePassThroughIsRefusedWhenACheckWouldBlock`, `TestRequestCheck_UnreadablePassThroughWithARewriteIsRefused` (mask and redact in log mode, both check shapes), `TestRequestCheck_ToolPermissionsReadEveryTool` (an organization's tool permissions allowlist; controls with the allowed tool), `TestRequestCheck_CountTokensIsChecked` (block, mask and redact, both check shapes; controls), `TestCountTokens_LoggedWithTheStatusAndTheCount` (both count routes, the count under `counted_tokens`, no tokens and no cost), `TestCountTokens_AProviderRefusalIsLoggedWithItsStatus`, `TestGenAIEmbedContent_LoggedWithItsStatus`, `TestCallerCannotSetTheCountLogKeys`, `TestBuildRecord_TokenCountLogsItsStatusAndCount` and `TestBuildRecord_ResponseStatusIsReadOnlyForPassedThroughAnswers` in `internal/plugins/logging`, `TestRequestCheck_CompletionsTokenIDsAreRefusedUnread` (controls: a log-only check, a provider of another format), control `TestRequestCheck_EverySurfaceSendsAPassingRequest` (each log entry checked against log-entry-v2); `TestEngine_BlockingPre`, `TestEngine_RewritingPre`, `TestPlugin_ChecksReadAPassThroughRequest`, `TestPlugin_ReadsAPassThroughBodyOnlyWhenACheckReadsIt`, `TestPlugin_RefusesAnUnreadablePassThroughRequest`, `TestPlugin_RefusesAnUnreadableRequestACheckWouldRewrite`; `TestAnthropic_*`, `TestGemini_*`, `TestGeminiCountTokens_*`, `TestResponses_*`, `TestCompletion_ATokenIDPromptCannotBeRead` in `internal/requestview`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| C33                            | `TestRequestCheck_EverySurfaceSendsTheRewrite` (mask and redact, both check shapes, every route), `TestRequestCheck_PassThroughRewritesEveryText` (escaped function responses, one-object Gemini fields and tool outputs included; the provider's body is also checked decoded), `TestRequestCheck_AnUnwritableRewriteIsRefused`, `TestRequestCheck_CompletionsSendsTheRewrite`, `TestRequestCheck_CountTokensIsChecked`; `TestPlugin_WritesTheChecksRewriteIntoThePassThroughBody`; `TestSplit`, `TestApplyEdits`, `TestApplyChecks_WritesTheRewriteIntoTheBody`, `TestApplyChecks_RefusesWhatItCannotWrite`, `TestCompletion_*` in `internal/requestview`; `TestRewritesRequest` in `internal/guardrails/pii`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| C34                            | `TestRequestCheck_OrgMaskActionMasksEverySurface` (an organization's `pii-detection` with the action `mask` and no config, as the console saves it, on every route; the log records 200 and the action `mask`), and that check as the shape "org check, action mask" of `TestRequestCheck_EverySurfaceSendsTheRewrite`, `TestRequestCheck_PassThroughRewritesEveryText`, `TestRequestCheck_AnUnwritableRewriteIsRefused`, `TestRequestCheck_UnreadablePassThroughWithARewriteIsRefused`, `TestRequestCheck_CompletionsSendsTheRewrite`, `TestRequestCheck_CountTokensIsChecked` and `TestRequestCheck_CompletionsTokenIDsAreRefusedUnread`; `TestPlugin_OrgMaskActionMasksTheRequest` (a `redact` remediation included), `TestPlugin_OrgMaskActionRefusesAnUnreadablePassThrough`, controls `TestPlugin_OrgMaskActionLeavesTheSharedCheckAsItWas`, `TestPlugin_OrgMaskActionPassesARequestWithNothingToMask`, `TestPlugin_OrgMaskActionOnACheckThatCannotRewriteRunsAsLog`; `TestCheckActionsContract_MaskIsOfferedExactlyWhereTheGatewayTakesIt` (each check type the console offers can mask exactly when the contract lists it); `TestMasked` in `internal/guardrails/pii`; `checkActions.test.jsx` (the console's catalog is the contract's, both dialogs offer each check the contract's actions, mask is saved on `pii-detection`, and a stored mask on another check is shown disabled and kept)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| C35                            | `TestRequestCheck_OtherAPIsRefuseABlockedRequest` (28 routes, an organization's `pii-detection` and the config-file rule in block mode; the loopback provider is never called; no video job stored), control `TestRequestCheck_OtherAPIsSendAPassingRequest`; `TestRequestCheck_OtherAPIsSendTheRewrite` (mask and redact, every shape, every route it can read); `TestRequestCheck_OtherAPIsUnreadableInputIsRefused` (token ids, OCR documents, transcription and translation audio, under block, mask and redact), controls `TestRequestCheck_OtherAPIsUnreadableInputGoesOnWithoutABlockingCheck`, `TestRequestCheck_AudioPromptIsReadInLogMode` (log and warn), `TestRequestCheck_AudioRefusalSaysWhy` (the quoted 403), `TestRequestCheck_UnreadableInputIsRefusedByAnyBlockingCheck` (a Tool Permissions check alone); `TestRequestCheck_ProviderQualifiedGenAIIsChecked`; `TestRequestCheck_ToolPermissionsReadAssistantsTools`; `TestRequestCheck_AbsentRoutesReachNoProvider` (moderations, image edits and variations: 404); `TestRequestCheck_BatchItemsAreChecked`, `TestRequestCheck_AsyncAndA2AAreChecked`; `TestGuardrailPolicyOverride_OtherAPIs`, `TestGuardrailPolicyOverride_SearchReadsTheHeader`; the contract `TestRequestRoutesContract_EveryRouteIsClassified`, `TestRequestRoutesContract_EveryReadRouteIsProbed`; requestview `TestEmbedding_*`, `TestAudioAndOCR_SayWhatIsNotRead`, `TestRerank_*`, `TestFields_RefusesWhatItCannotWrite`, `TestSearch_*`, `TestVideoPrompt_*`, `TestAssistants_*`; pipeline `TestRunRequestPluginsRunsOnlyThePluginsNamed`; console `requestRoutes.test.jsx`; `TestAnswerCheck_PostStageRuleRecordsNoBlockOnOtherAPIs` (27 bodies on 17 routes: a post-stage rule records no block), `TestRequestCheck_EmptyThreadBodyGoesOn`; post-stage rule coverage: `TestAnswerCheck_CountTokensPostStageRuleRecordsNoBlock` (`/v1/messages/count_tokens` and the three `countTokens` shapes), `TestAnswerCheck_PostStageBlockIsRecordedAsLoggedWhereNoAnswerCanBeWithheld` (a config-file rule and an organization's check in block mode that trigger without reading the answer, 28 bodies on 18 routes, the Assistants API and vector store search included, and the 4 token-count shapes: served, logged, never blocked), `TestAnswerCheck_PostStageBlockIsRecordedAsLoggedWhereTheRequestIsNotRead` (the same on the Assistants, Vector Stores and Files requests no check reads: a thread update, a vector store created, a run cancelled, `GET /v1/assistants`, `GET /v1/files`), `TestAnswerCheck_PostStageCheckNeverRunsOnTheProxiedRoutes` (`/v1/videos`), control `TestAnswerCheck_PostStageBlockWithholdsAChatAnswer`; guardrails `TestEngine_RunPostUnenforcedLogsWhatItCannotBlock`; requestview `TestViews_SayWhichHaveNoChatAnswer`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| C36                            | `TestRequestCheck_ToolCallArgumentsAreRead` (chat, translated and passed-through Messages and generateContent, Responses; an organization's `pii-detection` and the config-file rule in block mode), `TestRequestCheck_ToolCallArgumentsAreRewritten` (mask and redact, every shape and surface; the arguments stay JSON), `TestRequestCheck_ToolCallArgumentsAreRewrittenInTheLog`; guardrails `TestContentChecks_ReadToolCallArguments` (six checks; string, escaped, nested and free-text arguments), `TestContentChecks_ReadToolResults`, `TestSecretDetection_ReadsAPasswordArgumentWithItsKey`; validation `TestValidation_LengthRulesCountContentNotArguments`, `TestValidation_RequirePatternReadsArguments`; pii `TestPII_*` in `pii_tool_calls_test.go` (number as a string, keys, repeated keys, free text, overlapping matches, the name left alone); external and futureagi `TestInputText_HoldsToolCallArgumentsAndResults`; requestview `TestApplyChecks_WritesRewrittenToolCallArguments`, `TestApplyChecks_LeavesUnrewrittenToolCallsAsSent`, `TestApplyChecks_RefusesToolCallArgumentsItCannotWrite`; nesting: `TestRequestCheck_DeeplyNestedToolCallArgumentsAreRefused` (chat, `/v1/messages` passed through, `/v1/responses`; three tool calls 9000 levels deep; block, `fail_open` on and off, and mask: 403 `request_unavailable` within the timeout, the provider never called), controls `TestRequestCheck_DeeplyNestedToolCallArgumentsGoOnUnderACheckThatOnlyLogs` (log; 64 levels read and blocked); guardrails `TestPlugin_DeeplyNestedArgumentsAreRefusedUnderABlockingCheck`, `TestPlugin_DeeplyNestedArgumentsAreRefusedUnderARewritingCheck`, `TestPlugin_DeeplyNestedArgumentsGoOnUnderACheckThatOnlyLogs` (no call of the check still running a second after the plugin returned), `TestPlugin_ArgumentsAtTheDepthLimitAreRead`, `TestPlugin_EveryCheckSharesWhatWasReadInTheArguments`, `TestArguments_*` (the depth limit, past Go's limit, free text, the context ending, the cache under `-race`), `TestRewriteArguments_KeepsWhatItDoesNotRewrite`, `TestR7iRewriteArgumentsKeepsTheValuesBytesNotTheWhiteSpaceAroundIt`, `TestArgumentTexts_ReadInOrder`; every other route of C32 (translated `/v1/messages`, generateContent translated and passed through): `TestR7iDeeplyNestedToolCallArgumentsAreRefusedOnEveryRoute` (9000 deep refused, block and mask; 64 deep read and blocked); free text beginning with 65 brackets: `TestR7iArgumentsBeginningWithMoreThan64BracketsAreRefusedAsSuch`; Responses values that are not strings: `TestRequestCheck_ResponsesNonStringToolArgumentsAreRead` (four item types; block, mask and redact), requestview `TestResponses_NonStringToolArgumentsAreReadAsJSON`, `TestApplyChecks_WritesRewrittenNonStringToolArgumentsAsJSON`, `TestApplyChecks_RefusesANonStringScalarRewrittenAsAString`; body nesting: `TestRequestCheck_DeeplyNestedBodyIsRefused` (Responses items of a type the reader does not know, one and four; an Assistants content part; a Gemini function response passed through; a Messages block and tool results in tool results 4400 deep; values 9000 deep; block, `fail_open` on and off, and mask: 403 `request_unavailable` within the timeout, the provider never called), controls `TestRequestCheck_DeeplyNestedBodyGoesOnUnderACheckThatOnlyLogs` (log; at the limit read and blocked); requestview `TestView_ReadsUpTo64LevelsDeep` (six readers, at and one past the limit), `TestAnthropic_BlocksInBlocksAreReadUpTo64LevelsDeep`, `TestView_ValuesNested9000DeepAreReadToTheLimit`, `TestView_ReadDecodesEachValueOnce` and `TestApplyChecks_WritesEachValueOnce` (allocation at most 16 times the body), `TestDoc_DecodesAsJSONUnmarshalDoes`, `TestDoc_EachByteIsScannedOnce`, `TestView_ChatRequestStopsWhenTheContextEnds`, `TestApplyChecks_RefusesARewriteOfABodyReadInPart`, `TestCanonicalJSON_StopsAtTheLimit`; server `TestHeldResponsesUsage_ReadsTheBodyInOnePassWhateverTheClient`; values no reader walks are not limited: `TestRequestCheck_DeepValuesNoReaderWalksGoOn` (a tool schema and metadata 100 deep, under a check in block mode: sent once, no `request_unavailable`), requestview `TestView_ValuesNoReaderWalksAreNotLimited`, `TestAppendJSONString_WritesAsMarshalDoes` |
| C37                            | injection `TestInjection_ReadsToolResults` (a string and text parts; above the console's 0.8), `TestInjection_ReadsSplicedTextInSystemAndDeveloperMessages` (five signs, both roles), controls `TestInjection_BenignSystemPromptIsNotFlagged` (hardened prompts score 0), `TestInjection_UserMessagesKeepEveryCategory`, `TestInjection_AssistantMessagesAreNotRead`, `TestSystemPromptInstructionWordingIsNotCounted`; guardrails `TestPlugin_InjectionCheckReadsToolAndSystemMessages` (an organization's check in block mode at 0.8, chat and an Anthropic body passed through)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| C38                            | `TestCache_HitIsCheckedByTheCurrentPolicy` (a check turned on after the entry was stored; a passing request still hits), `TestCache_HitStoredWithChecksOffIsNotServedWithChecksOn` (`X-Guardrail-Policy: disabled`), `TestCache_HitIsNotServedToARequestTheChecksBlock` (a semantic hit and a caller-chosen key under one policy; no cache status on the refusal), `TestCache_EntryIsKeyedByTheRequestAsTheChecksLeftIt` (mask, exact layer), `TestPluginOrder_GuardrailsRunBeforeTheCache`, `TestQuota_ARefusedOrgIsRefusedBeforeTheChecksReadTheRequest` (paused and over the limit; the org's check and a config-file rule; no check reads the request); the answer stage: `TestPluginOrder_GuardrailsRunBeforeTheCache` (also guardrails before cache before budget on the answer), `TestCache_AnAnswerACheckMasksIsStoredMasked`, `TestCache_AnAnswerACheckWithholdsIsNotStored` (in memory and on disk)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| C39                            | guardrails `TestPlugin_ARewriteThatTimesOutNeverWritesTheRequest` (a config-file rule and an organization's check, chat and an Anthropic body passed through, `fail_open` on and off; run with `-race`), `TestPlugin_AnAsyncRewriteNeverWritesTheRequest`, `TestPlugin_ACheckThatTimesOutReadsTheRequestAsItStarted` (then a config-file rule or an organization's check rewrites, chat and passed through; run with `-race`), control `TestPlugin_ARewriteThatFinishesIsWrittenBack`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| C40                            | `TestCallerCannotSetServerOwnedMetadata` and `TestCallerReservedMetadataIsDroppedFromBothChannels` (every newly reserved name dropped from the header and the body in any case, never recorded as the caller's; the allowed names and ordinary dimensions land); `TestEveryGatewayMetadataKeyIsReservedOrCallerSettable` (reads the module's source: every constant key the gateway writes or reads in request metadata is reserved or allowed); `TestCallerSettableMetadataKeysAreOutsideReservedFamilies`; `TestCallerAudioSecondsDoNotPriceAnUnmeasurableUpload`, `TestCallerAudioSecondsNeverReachTheRequestLog` and `TestUnmeasurableUploadClearsAudioSeconds` (an MP3 with `audio_seconds` 600 on transcriptions and translations: no `x-agentcc-cost`, no budget spend, no key or cost in the log), `TestCallerAudioSecondsDoNotOverrideAMeasuredWAV` (a WAV is priced on its own 2 s); `TestCallerModelAliasDoesNotScaleTheCost` (a caller `model_alias` under an alias cost factor of 0.1, from the header and the body); `TestCallerCannotForgeRoutingEvidenceHeaders`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| C41                            | `TestCreateKey_RefusesReservedMetadataThePlatformNeverSets` (each of the eight names: 400 `reserved_metadata`, no key made), `TestCreateKey_FinderProbeIsRefused`, control `TestCreateKey_ThePlatformsCreatesStillWork` (the platform's `org_id`, its playground key's `allow_policy_override`, no metadata); `TestImportKeys_DropsReservedMetadataThePlatformNeverSets` (`POST /-/keys/sync`), `TestSyncFromHashes_DropsReservedMetadataThePlatformNeverSets` (the pull); `TestPlugin_ConfigKeyKeepsItsRoleTeamAndAccessGroups` in `internal/plugins/auth` (a `config.yaml` key keeps all three as authority)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| C42                            | `TestV1Beta_NoValidKeyIsRefusedAtTheGate` (through the server: no key, a wrong key in each form, a valid key only in `x-api-key` or in a non-Bearer Authorization, an unsupported action: 401 `invalid_api_key`), `TestV1Beta_EveryKeyFormTheHandlerReadsStillWorks` (`key`, `x-goog-api-key`, Bearer, the handler's precedence, `countTokens`); in `internal/middleware`: `TestKeyAuth_V1BetaReadsTheGoogleKeyForms`, control `TestKeyAuth_V1KeyFormsUnchanged`, `TestLicenseAuth_V1BetaVerifiesAManagedToken` (a valid managed token 403, a forged one 401, the handler never runs), `TestLicenseAuth_V1BetaPassesGatewayKeysThrough`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| C43                            | `TestRealtime_OrgKeyNeverReachesAGlobalProvider` (a stub realtime provider stands in for the first one that ships: an organization's key is refused and the stub is never asked for its URL), `TestRealtime_RefusedOrgSessionHoldsNoSlot`, control `TestRealtime_InternalKeyStillReachesTheGlobalProvider`; `TestRealtimeEnforcesKeyProviderACL` (C1)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| C44                            | `TestUpload_IdDoesNotCountOtherOrgsUploads`, `TestUpload_IdsAreRandomAndUnique` in `internal/files`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| C45 | `TestOrgDefaultMaxTokensEstimate_FloorsALowValue` (1, 500 and 1023 read as 1024; 1024, 2048 and 4096 as stored), `TestManagedHold_OrgEstimateOfOneHoldsTheFloor` (a stored 1 holds 1024 output tokens), `TestOrgDefaultMaxTokensEstimate`; 1024, 2048 and 4096 saved; a stored low value pushed and bulk-synced as 1024, both spellings and a rollout; unset stays unset; `test_the_floor_is_one_number_on_both_sides` reads the contract's minimum and the gateway's constant) |
| C46                            | `TestOwnKeyCustomPricingAppliesToTheAskedAndTheRegisteredID` (end to end on `/v1/chat/completions`: Anthropic and OpenAI formats, a host answering with a dated id and one answering with the id it was sent, model fallback hops, hops onto a model the catalog does not list with no organization price, prefixed and bare, left unpriced, a bare ask priced on `<provider>/<model>`, and keys naming another of the organization's providers), `TestOrgPriceAppliesToTheAskedAndTheRegisteredID` (the cost plugin: an auto-routed runner-up, unlisted hops with no organization price on the same and on another of the organization's providers, a listed hop on its own listed price, a provider failover on an echoing and a dated host, a key that is also a registered id, and controls for an alias priced on a first try and a retry), `TestManagedRequestIgnoresOrgCustomPricing`, `TestOwnKeyPrefixedModelReachesTheHostAsItsOwnID`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| C47                            | `r7_routing_failover_test.go`, `r7_routing_managed_test.go` (internal/server)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| C48                            | `r7_routing_modelmap_test.go` (internal/server)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| C49                            | `r7_routing_fallback_test.go` (internal/server), `r7_routing_accessors_test.go` (internal/tenant), `r7FallbacksSwitches.test.jsx`, `r7RoutingConfigTab.test.jsx`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| C50                            | `TestR7AgentBudgetWiring` (cmd/agentcc, the real wiring); `TestR7AgentMaxCost`, `TestR7AgentRunBudget`, `TestR7AgentNoRedis`, `TestR7AgentDeadline`, `TestR7AgentDeadlinePassedBeforeTheFirstAttempt`, `TestR7AgentDeadlineHelpers`, `TestR7AgentDeadlineStreamHelpers`, `TestR7AgentAttemptLimitError`; `internal/plugins/agentbudget` and `internal/redisstate` `TestAgentBudget*`; `r7_agent_i3_test.go` (`TestR7AgentI3NonStream`, `TestR7AgentI3Stream`), E2E-R7-7                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| C51                            | `TestR7CapabilitiesContract`, `TestR7FeedbackContract`, `TestR7ShapeCheckerCatchesChanges`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| C52                            | `TestR7RotationReachesUpstream`, `TestR7RotationValidationRefusesBadKey`, `TestR7RotationValidatesWithChatWhenNoModelsList`, `TestR7RotationValidationErrorCarriesNoKey`, `TestR7RotationDrainPeriodPerProvider`, `TestR7RotationInFlightFinishesOnOldKey`, `TestR7RotationOrgProviderKeepsOrgKey`, `TestR7RotationRollbackRules`, `TestR7RotationNeverLogsKey`, `TestR7RotationAnthropicValidatesWithOneTokenChat`, `TestR7RotationBroadcastReachesReplicas`, `TestR7RotationValidationNotReached`, `TestR7KeyFreeErrorNoAnswer` (internal/server); `TestR7RotationBroadcastSealsTheKey`, `TestR7RotationApplyRemote`, `TestR7RotationGoingBackAfterAPromote` (internal/rotation); `TestR7RotationProviderKeySwap`, `TestR7RotationCurrentInstance` (internal/providers); async jobs `TestR7iAsyncJobAfterDrainSendsTheNewKey`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| C53                            | `TestR7BudgetRefusalMetadata` (every level, the node tracker, forged caller values, an allowed request carries none), `TestR7BudgetPerUserHeader` (plugins/budget); `TestR7BudgetConsoleThroughServer` ("x-agentcc-user-id keys the per-user budget", internal/server)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| C54                            | `TestR7BudgetPerUserHeader` (plugins/budget); `TestR7BudgetConsoleThroughServer` ("x-agentcc-user-id keys the per-user budget")                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| C55                            | `TestOrgModelDatabasePricingOverridePricesAttempt`, TestR7ModelDBOverlayPricingPrecedence (both directions), `TestR7ManagedPriceUnchanged`, `TestR7ModelDBOverlayThroughGateway`, `TestR7ModelDBLimitsMaxOutput`, `TestR7ModelDBLimitsMaxInput`, `TestR7ModelDBOverlayAfterAutoPick`, `TestR7ModelDBOverlayCountTokens`, `TestR7ModelDBCapabilitiesSwitchesOff`, `TestR7ModelDBCapabilitiesSwitchOnAndMatching`, `TestR7ModelDBCapabilitiesPromptCachingReported`, `TestR7ModelDBOverlayCapabilities`, TestR7iOrgModelDatabaseLimitsOnChat (cmd/agentcc, the real binary: an org override holds chat to max_output_tokens and function_calling; another org is not held)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| C56                            | `TestR7AutoOrgPricing`, `TestR7AutoOrgPricingManagedUnchanged`, `TestR7AutoOrgPricingPresetProviders`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| C57                            | `TestR7ModelsListOrgScoped`, `TestR7ModelsListOrgScopedManaged`, `TestR7ModelsListOrgScopedManagedOverlay`, `TestR7ModelDBOverlayModelsList`, `TestListModels_ListsOnlyTheRequestingOrgsModels`, `TestListModels_KeyWithoutOrgListsNoOperatorModels`, `TestGetModel_OrgRequestGetsOnlyItsOrgsModels`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| C58                            | `TestR7RouteHint`, `TestR7RequireCapability`, `TestR7RequireCapabilityChooseAuto`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| C61 | frontend `EmailAlertDialog.R7Alerts.test.jsx` (`EmailAlertsCard (R7 alerts)`, `refuses a threshold outside its range before saving`) |
| C62                            | middleware `TestR7AgentccConfigHeaderExpandsIntoTheDocumentedHeaders`, `TestR7AgentccConfigHeaderExplicitHeaderWins`, `TestR7AgentccConfigHeaderRefusesWhatItCannotApply`, `TestR7AgentccConfigHeaderAcceptsUpTo16KiB`, `TestR7AgentccConfigHeaderReadsTheSDKNestedSections`, `TestR7AgentccConfigHeaderNestedExplicitHeaderWins`, `TestR7AgentccConfigHeaderNestedRefusals`, `TestR7AgentccConfigIgnoredIsExposedToBrowsers`, `TestR7ExactWholeNumber`; server `TestR7AgentccConfigHeaderEndToEnd`, `TestR7AgentccConfigHeaderSDKNestedEndToEnd`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| C63                            | middleware `TestR7GuardrailPolicyAliasIsReadAsXGuardrailPolicy`; server `TestR7GuardrailPolicyAliasEndToEnd`, `TestInvalidGuardrailPolicyRejectedWithoutActiveGuardrails`; guardrails `TestGuardrailPlugin_InvalidPolicyRejectedWithZeroStaticRules`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| C64                            | openai, azure and bedrock `TestR7RetryOnTimeout*ClientTimeoutIsAGatewayTimeout`; routing `TestR7CircuitBreakerCountsProviderTimeoutsWhateverTheList`; server `TestR7RetryOnTimeout`; openai (`timeout_test.go`) `TestChatCompletion_ProviderCeilingIsAGatewayTimeout`, `TestStreamChatCompletion_ProviderCeilingIsAGatewayTimeout`, `TestChatCompletion_StalledBodyIsAGatewayTimeout`, `TestStreamChatCompletion_StalledFirstChunkIsAGatewayTimeout`, `TestChatCompletion_UnreachableProviderStaysAnUpstreamError`, `TestChatCompletion_RequestDeadlineIsStillAGatewayTimeout`; `internal/providers/common` `TestTimedOut`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| C65                            | middleware `TestR7ClientRequestIDDedicatedHeaderWinsOverAProperty`; server `TestR7ClientRequestIDEndToEnd`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| C66                            | Go `internal/plugins/ratelimit`, through each route's handler (`r7_limits_routes_test.go`): `TestR7RoutesOrgRPMCounted` and `TestR7RoutesOrgTPMCounted` (chat completions, completions, Responses, Anthropic Messages, Gemini generateContent: the org's second request is refused, with each API's error), `TestR7RoutesAnthropicCountTokensCounted`, `TestR7RoutesNotCounted` (embeddings, images, audio speech, OCR, Assistants consume none of `global_rpm`, `per_key_rpm`, `per_user_rpm` and are served with the org over its limits), `TestR7RoutesPerUserRPM` (the body's user on completions and Responses; no user on Messages and Gemini), `TestR7RoutesCacheHitNotCountedOrRefused`; `TestR7OrgWideRPMSharedAcrossKeys`, `TestR7OrgWideRPMRefusedRequestConsumesNothing`, `TestR7OrgWideRPMHeaders`, `TestR7OrgWideRPMThroughGateway`, `TestR7OrgWideRPMAcrossReplicas` (two plugins on one Redis), `TestR7OrgTPMSettlesOnUsage`, `TestR7OrgTPMReservesThenRefundsAFailedCall`, `TestR7OrgTPMStreamWithoutUsageKeepsEstimate`, `TestR7OrgTPMHeaders`, `TestR7OrgTPMThroughGateway`, `TestR7OrgTPMThroughGatewayStream`, `TestR7OrgTPMAcrossReplicas`, `TestR7OrgTPMAcrossReplicasPassThroughUsage`, `TestR7PerKeyTPM`, `TestR7PerModelRPM`, `TestR7PerUserRPM`, `TestR7PerUserRPMThroughGateway`, `TestR7PerUserRPMKeyOwnerIsNotAUser`, `TestR7PerUserRPMLongUserIDs`, `TestR7PerUserRPMAcrossReplicasHashesLongIDs`, `TestR7OrgLimitNotCallerSettable`, `TestR7OrgLimitNotCallerSettableThroughGateway`, `TestR7OrgWideRPMOffWithTheNodeSwitch`, `TestR7OrgWideRPMNoLimitsNoRoundTripOrAlloc`; plugin level only, no route sends it today: `TestR7OrgTPMEmbeddings` (an embeddings request's estimate, for when the embeddings route applies the org's limits); `internal/redisstate`: `TestR7OrgWideRPMRedisRefusalCountsNothing`, `TestR7OrgTPMRedisSettleClampsAtZero`; the speech relays (`r7_limits_speech_test.go`): `TestR7SpeechRelaySessionsCountAgainstTheOrgsRPM`, `TestR7SpeechRelaySessionsCountAgainstPerKeyAndPerModelRPM`, `TestR7SpeechRelaySessionsAddNoTokens`, `TestR7SpeechRelaySessionsThatNameNoModelAreNotCountedPerModel`, `TestR7SpeechRelaySessionsAreRefusedWhileATokenLimitIsSpent`; console `settings/RateLimitingConfigTab.R7Limits.test.jsx`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| C67                            | `TestR7BatchSubmitUnderAuthNeedsTheBatchKey`, `TestR7BatchSubmitRefusesUnknownRevokedOrExpiredKeys`, `TestR7BatchItemsRunAsTheOrgsKey`, `TestR7BatchGetAndCancelAreScopedToTheBatchOrg`, `TestR7BatchAuthOffKeyStillScopesTheBatch`, `TestR7BatchItemsAreRefusedAsAChatCallWithTheKeyIs` (internal/server); `internal/batch/r7_batch_caller_test.go`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| C68 | Go `internal/alerting/r7_monitor_alerting_test.go` and `internal/plugins/alerting/r7_monitor_cooldown_test.go` `TestR7AlertRuleCooldownAndSeverity` (severity in the webhook JSON and the Slack text; none for an operator rule; no or an unknown severity sent as warning), `internal/contracts/generated/r7_monitor_alert_severity_test.go`; an unknown stored value is left out, not fatal) |
| C70 | an Admin's pushes once per window; an Owner's pushes; the time and outcome recorded per org on a passed and a failed check, and returned by list, retrieve, health_check and config) |
| C71 | absent when the gateway does not report them, refuses the read, cannot be reached, or answers outside the contract; an empty enforced list kept) |
| C72 | the real client against a loopback gateway answering with the K3 headers) |
| C73 | aliases kept; rotate repairs a stored row) |
| C74 | `futureagi/agentcc/tests/test_r7_guardrail_feedback.py` (guardrail feedback tests present on `dev`) |
| C75                            | `internal/plugins/ratelimit` (`token_test.go`): `TestTokenLimit_RefusesOnceTheWindowIsSpent`, `TestTokenLimit_UnderTheLimitReportsWhatIsLeft`, `TestTokenLimit_UnsetChargesNothing`, `TestTokenLimit_ACacheHitIsNotCharged`, `TestLimiter_AllowTokensDoesNotCharge`, `TestLimiter_TokenWindowIsSeparateFromTheRequestWindow`, `TestTokenLimit_TheOrgLimitHoldsAKeyWithNoneOfItsOwn`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| C76                            | server `TestChatCompletionSendsTargetModelOverrideUpstream`, `TestChatCompletionFallbackChainIsKeyedByTheRequestedAlias`, `TestChatCompletionSingleTargetAliasWithNoHealthyProviderRefuses`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| C77                            | `internal/models` (`passthrough_test.go`): `TestChatCompletionResponse_KeepsProviderFields`, `TestStreamChunk_KeepsProviderFields`, `TestChatCompletionResponse_StructWinsOverTheCapturedCopy`, `TestChatCompletionResponse_NoExtraFieldsIsUnchanged`, `TestKnownJSONFields_ReadsTheTags`; gemini (`server_tools_test.go`): `TestChatCompletion_GoogleSearchReachesTheProvider`, `TestChatCompletion_ServerToolSpellingsAndConfig`, `TestChatCompletion_FunctionsAndAServerToolTogether`, `TestTranslateResponse_GroundingSourcesBecomeAnnotations`, `TestTranslateResponse_NoGroundingLeavesNoAnnotations`, `TestChatCompletion_UnsupportedToolIsRefused`, `TestChatCompletion_AnUnservableToolBesideAFunctionIsKept`, `TestChatCompletion_AnUnservableToolBesideAServerToolIsKept`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| C78                            | `internal/models` (`redact_test.go`): `TestRedactCredentials`, `TestRedactCredentials_LeavesOrdinaryMessagesAlone`, `TestRedactCredentials_HostileTrailingPunctuation`, `TestErrorConstructors_Redact`, `TestWriteError_Redacts`, `TestWriteError_RedactsADirectlyConstructedError`; `internal/anthropicfmt` and `internal/genaifmt` `TestWriteError_RedactsCredentialsInURLs`; `internal/providers` `TestNoProviderLeaksItsCredentialIntoAnError`; gemini (`credential_test.go`, `gemini_test.go`): `TestCredential_TravelsInAHeaderNotTheURL`, `TestCredential_IsAbsentFromAFailedCallsError`, `TestCredential_IsNotForwardedAcrossARedirect`, `TestCredential_IsNotRestoredOnALaterHop`, `TestCredential_HTTPSDowngradeRedirectIsRefused`, `TestIntegration_APIKeyIsSentAsAHeader`, `TestIntegration_StreamAPIKeyIsSentAsAHeader`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| C79                            | server (`stream_usage_contract_test.go`): `TestChatStreamUsage_NoEmptyChoicesChunkUnlessAsked`, `TestChatStreamUsage_IncludeUsageGetsOneUsageChunkBeforeDone`, `TestChatStreamUsage_MetadataHeaderAloneGetsTheMetadataChunk`, `TestChatStreamUsage_MeteringIsTheSameWhateverTheClientAsked`, `TestChatStreamUsage_GuardrailBlockKeepsItsErrorEvent`, `TestCompletionStreamUsage_FollowsTheSameContract`, `TestCompletionStreamUsage_MetadataHeaderGetsTheMetadataChunk`, `TestManagedStreamUsage_TheClientChoosesTheChunkNotTheCharge`, `TestManagedStreamUsage_UpstreamWithoutUsageShowsTheEstimate`; (`stream_usage_finish_test.go`): `TestChatStreamUsage_EveryChoiceFinishesAndTheLastCarriesTheUsage`, `TestChatStreamUsage_DisclaimerThenTheFinishChunk`, `TestChatStreamUsage_DeadlineCutWritesTheHeldFinishChunkFirst`, `TestChatStreamUsage_OnlyTheFinishChunkWaitsForTheUpstreamEnd`, `TestChatStreamUsage_ChoicelessFirstChunkAndNullChoices`, `TestChatStreamUsage_ProviderUsageOnAChoiceChunkGoesOutOnce`, `TestChatStreamUsage_RequestTimeoutStillSendsTheHeldFinishChunk`, `TestChatStreamUsage_ManagedUsageOnChoiceChunks`, `TestChatStreamUsage_RequestTimeoutAfterTheUsageChunk`; `TestChatCompletionStreaming_WritesFinalMetadataChunkBeforeDone`, `TestManagedStreamWithholdsUpstreamCost`; `sc/00` (check 8)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| C80 | server (`assistants_pipeline_test.go`): `TestAssistantsEnforceKeyModelACL` (create, update, run, streamed run and thread and run, chat's error object), `TestAssistantsEnforceKeyAccessGroups` (chat's refusal; an alias sent as its model), `TestAssistantsHoldLicenseAuthorizedRequestsToTheInternalGroup` (a request a license authorized is held to the `internal` group, as on chat), `TestAssistantsEnforceKeyProviderACL`, `TestAssistantsRefuseTheBodyChatRefuses` (`{"model":0,"model":…}`, `{"model":{},"model":…}` and `{"stream":0,"stream":true}`: chat's 400 `invalid_json`, no upstream call), `TestAssistantsSendTheModelTheyCheck` (one `model` upstream), `TestPassedThroughRoutesRateLimited`, `TestPassedThroughRoutesLogged`, `TestFileUploadLogged`, `TestAssistantsNeverUseManagedCredentials`, `TestAssistantsNeverManaged`; `TestVectorStoresNeverManaged`, `TestCallerOrg_DoesNotRaceAKeyUpdate` (`-race`), `TestAnswerCheck_PostStageBlockIsRecordedAsLoggedWhereTheRequestIsNotRead`, `TestR7RoutesNotCounted` (the organization's section, C66); models `TestParseAssistantsBody`, `TestAssistantsBodyWithModel` |
| C81 | `internal/server` `TestAdminEndpointsRequireOrg` (400 `missing_org_id`, 404 `org_not_found`), `TestAdminAnswersNeverCarryAuthToken`; `sc/65` (every `/-/mcp/*` call names its organization) |
| C82                            | `CW2c_ee_scoped_key_live.sh` (the gateway's synced copy of each agent key carries `scopes` `mcp,models` and its budget); `internal/server` `TestCreateKey_RefusesReservedMetadataThePlatformNeverSets`, `TestSyncFromHashes_DropsReservedMetadataThePlatformNeverSets`; `internal/auth` `TestUpdate_RefusesToAddReservedMetadata`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| C83 | `scripts/generate-agentcc-gateway-contracts.py --check` |
| N1 | `TestLogEntryCarriesEvidenceSidecar`; `sc/11` (G1); it does not show the gateway producing attempts) |
| N2 | `TestChooseAuto*`, `TestAutoTaskTierOfRealisticRequests`, `TestAutoHonoursTheOrgsCandidatesAndCaps`, `TestAutoWithoutReachableModelsExplainsWhy`, `TestAutoRespectsKeyAllowedModels`, `TestAutoRespectsKeyAccessGroups`; `sc/20` (G10); `W2_degraded_excluded.sh`; `AutoRoutingTab.test.jsx` |
| N3                             | `TestRetryOverridesOnlyTighten`, `TestRetryHeadersReachTheRetryLoop`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| N4 | `TestContentModeNoneOmitsBodiesHeadersAndErrorText`, `TestLogEntryCarriesEvidenceSidecar`; `sc/34` (D7); `W2_content_mode_none.sh` |
| N5                             | `sc/17` (G9); `W1_rollout_session.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| N6                             | `W1_strategy_inputs.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| N7 | `ModelsSection.test.jsx`, `ManagedModelsCard.test.jsx`, `AutoRoutingTab.test.jsx`, `MCPManagementSection.test.jsx`, `RequestTable.gateway.test.jsx`, `RequestDetailDrawer.v2.test.jsx`, `MCPOffState.test.jsx`, `MCPStatusBanner.test.jsx`, `useMCPConfig.interceptor.test.jsx`, `guardrails/rules/__tests__/RulesView.test.jsx`, `guardrails/__tests__/thresholdOnlyWhereItCounts.test.jsx`, `guardrails/catalog/__tests__/storedFormRelease.test.js`, `GuardrailCheckDialog.test.jsx`, `useConfigPatch.test.js`, `OrgConfigEditor.test.jsx`, `r7RoutingConfigView.test.jsx`, `r7RoutingConfigTab.test.jsx`, `GuardrailConfigTab.R7i.test.jsx`, `GuardrailAnalyticsTab.test.jsx`, `CacheStatusView.R7i.test.jsx`, `ServersTab.test.jsx`, `VirtualServersTab.test.jsx`, `ToolCallsTab.test.jsx`, `CredentialsTab.test.jsx`, `IntegrationsSection.browse.test.jsx`, `IntegrationsSection.connect.test.jsx` |
| N8 | `TestR7ConfigEndpointFields` (every field, no admin token or provider key in the answer), `TestR7OrgSectionsEnforced`, `TestR7iConfigReportsTheGuardrailPipeline` (internal/server); `TestR7OrgPluginsInstalled/org_sections_enforced`, `TestR7OrgSectionsEnforcedFollowsTheNode`, `TestR7iOrgIPACLEnforcedOnThePeerWithoutTrustedProxies` (cmd/agentcc); guardrails `TestR7iOrgCheckErrorsFollowTheNodesFailOpen`, `TestR7iOrgChecksRunInTurnAndStopAtTheFirstBlock` |
| N9                             | middleware `TestR7SessionNamePathDedicatedHeaderWinsOverAProperty`, `TestR7PropertyHeaderWinsOverTheMetadataHeader`, `TestR7PropertyHeadersCORSPreflightAllowsTheRequestedProperties`; server `TestR7PropertyHeadersEndToEnd`, `TestR7SessionNamePathEndToEnd`, `TestR7SessionNamePathLogged`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| N10                            | middleware `TestR7AlwaysPresentHeadersCORSExposesEveryDocumentedHeader`; server `TestR7AlwaysPresentHeadersEndToEnd`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| N11                            | server `TestR7GuardrailActionHeaders`, `TestR7GuardrailActionHeadersAllocateNothingWithoutATrigger`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| N12                            | server: `TestSpeechRelayRoutesRefuseACallerWithoutAKeyAtTheGate`, `TestSpeechRelayGateAdmitsAKeyWhereverTheVendorSDKSendsIt`, `TestSpeechRelayGateAppliesTheKeysAllowedIPs`, `TestSpeechRelayOpensOnlyForAnInternalKeyAndNeverForABrowserPage`, `TestCartesiaSynthesisEnforcesTheKeysModelRestrictions`, `TestSpeechRelayKeyWithAModelListIsRefusedTheVendorsDefaultModel`, `TestSpeechRelayAccessGroupsAdmitTheDefaultModelOnlyForEveryModelOfTheVendor`, `TestSpeechRelayKeyWithoutRestrictionsKeepsTheVendorsDefaultModel`, `TestCartesiaSynthesisRequestWithoutAModelIsHeldToTheKeysModelList`, `TestCartesiaSynthesisEveryRequestWithoutAModelIsHeldToTheKeysModelRules`, `TestSpeechRelayRefusesAQueryThatRepeatsAParameterTheGatewayReads`, `TestSpeechRelayRefusesAParameterTheGatewayReadsInAnotherSpelling`, `TestSpeechRelayWithAuthOffChecksNoKey`, `TestSpeechRelaySessionOutlivesTheRequestCeiling`, `TestSpeechRelayLimitsAreTheOnesTheReleaseNoteNames`, `TestEveryNonPublicRouteOutsideV1RequiresAKeyOnEverySpelling` and `TestRouterRejectsEveryNonCanonicalSpellingOfEveryRoute` (the relay routes); middleware `TestWebSocketUpgradeThroughTheServerChain`; `internal/providers/speech` (`speech_test.go`): `TestTranscriptionIsMeteredInSecondsOfAudioSent`, `TestTranscriptionWithoutAMeterableEncodingIsRefused`, `TestSynthesisIsMeteredInCharactersOfTextSent`, `TestTheUpstreamCarriesThePlatformCredentialOnly`, `TestAnEndpointTheVendorDoesNotRelayIsNotFound`, `TestCartesiaSynthesisChecksEveryRequestThatNamesNoModel`, `TestAQueryThatRepeatsAParameterTheGatewayReadsIsRefused`, `TestAQueryThatSpellsAParameterTheGatewayReadsDifferentlyIsRefused`; cost `TestProcessResponse_PricedAudio_NotMarkedUnpriced` (its relay cases), `TestProcessResponse_UnpricedAudio_MarkedUnpriced`, `TestProcessResponse_RelaySessionWithoutAModel_MarkedUnpriced`; realtime `TestRelayDeliversWhatTheProviderSentBeforeClosing`, `TestRelayDeliversWhatTheProviderSentBeforeClosingWhileTheClientIsSending`; rate limits: C66                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| N13                            | `W3b_mcp_isolation.sh` (the named Go tests of `internal/mcp`, `internal/mcp/tenancy` and `internal/redisstate`, with `-race`, and `sc/62` to `sc/71`); `W3b_isolation_live.sh` (two organizations with a server named github: each key lists and reaches only its own; a session of one organization is 404 to the other's key; a 2026-07-28 request and a 2025-06-18 session on one endpoint); `sc/64` (nothing of the caller's reaches the upstream), `sc/65` (per-organization pools, retry, a policy-only push reconnects nothing), `sc/67`, `sc/68`, `sc/69` (pages, `list_changed`, a 2025-06-18 upstream), `sc/71` (metadata and unlisted private addresses refused)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| N14 | `W3b_isolation_live.sh`; `CredentialsTab.test.jsx` |
| N15                            | `sc/66` (a virtual server is served only in its organization; collisions; 20 identical lists; access rules); `internal/mcp/vserver` `TestNameEncodingCap64AndHash`, `TestCollisionRejectedNotOverwritten`, `TestListsSortedStable`, `TestOverridesSurviveRefresh`; frontend `VirtualServersTab.test.jsx`, `virtualServers.test.js`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| N16 | `sc/70` (seven calls, seven records with their outcomes; `_meta["io.futureagi/tool_call_id"]` on each call); Django `test_mcp_tool_call_ingestion.py`; vitest `ToolCallsTab.test.jsx` |
| N17 | `CW1_connectors.sh` (browse, connect, call, revoke against the live gateway); frontend `IntegrationsSection.browse.test.jsx`, `IntegrationsSection.connect.test.jsx`, `IntegrationsSection.mcp-off.test.jsx`; `agentcc-gateway/scripts/scenarios/97a_cn_release_proof_static.sh` |
| Scoped agent keys | `CW2_ee_provisioning_live.sh` (credential, mint, ensure, the address, only the bound key reaches the virtual server), `CW2c_ee_scoped_key_live.sh` (403 `key_scope_denied` on the gateway and the platform, the organization's models, 402 `agent_key_budget_exhausted` at the budget); `internal/keyscope` tests, `internal/server` `TestScopedKeyIsRefusedOnEveryRouteOutsideItsScope`, `TestScopedKeyIsRefusedOnEverySpellingOfAnOutOfScopePath`, `TestUnreadableScopeAllowsNothing`, `TestUnscopedKeysAreUntouched`, `TestScopedKeyBudgetCountsStreamedResponses`, `TestScopedKeyBudgetCountsAStreamedResponseCutBeforeItsUsage`, `TestScopedKeyBudgetCountsABYOKChatStreamWithNoUsage`; `omega-ee-attach/check.sh` |
| N19                            | eligibility `TestOrderFieldsRegistered`, `TestProviderOrderLeadsTheEndpointSet`, `TestProviderAllowFallbacksFalse`, `TestProviderSortRanksEndpoints`, `TestProviderSortRefusedWhenItCannotBeHonoured`, `TestProviderOrderOnBYOK`; server `TestModelsFallbackBYOK`, `TestModelsFallbackManaged`, `TestModelsUnusedWhenThePrimaryServes`, `TestManagedProviderOrderAndSort`, `TestManagedProviderPreferenceRefused`, `TestBYOKOpenRouterGetsProviderPreferences`, `TestBYOKDirectProviderOrder`, `TestOtherOpenRouterFieldsStillRefused`; sc/13 check 2                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| F1                             | `TestRequestIDsUniqueUnderConcurrency`, `TestNewIDDrawsFromTheRequestIDSource`; A2A tasks, `/-/batches` items and scheduled runs: `TestA2ATasksRunWithTheirOwnRequestIDs`, `TestA2ATasksCarryTheirA2ARequestsTraceOnBothPaths`, `TestManagedA2ATasksAreHeldSettledAndLoggedUnderTheirOwnIDs`, `TestPipelineTasksRunWithTheirOwnRequestIDs`, `TestBatchItemsRunWithTheirOwnRequestIDs`, `TestScheduledRunsHaveTheirOwnRequestIDs`, `TestEachScheduledAttemptIsARunOfItsOwn`, `TestBatchItemsCarryTheBatchRequestsTraceAndNameTheirRequestIDs`, `TestSubmitWithTraceIDGivesEveryItemTheTraceAndRecordsItsRequestID`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| F2 | `TestReadyz_WaitsForTheFirstKeySyncOfAControlPlaneThatSyncsKeys`, `TestKeyListLoaded_OnlyOnceAKeyListIsApplied`, `TestKeyListLoaded_AnEmptyFirstListCounts`, `TestKeyListLoaded_AnEmptyListCountsWhenTheStoreHoldsASyncedKey` (a key made here, a key pushed one by one; both kept), `TestReadyz_TurnsReadyOnAnEmptyFirstListAfterAPush` |
| F3                             | `TestResponsesStream_IsPricedFromItsFinalUsage` (a managed key's stream is debited what the same response unstreamed is; a BYOK key's stream is priced), `TestResponsesBackground_PaidFromPrepaidCreditIsRefusedBeforeTheProvider` (control: a BYOK key's background request is sent); after the key is authenticated: `TestResponsesBackground_AKeyTheAuthPluginRefusesGetsItsRefusal` (a managed key without access to the model gets 403; revoked and expired keys 401), control `TestResponsesBackground_AnActiveManagedKeyIsStillRefusedAfterAuth`; a last event over the line limit: `TestResponsesStream_AFinalUsageLineOverTheLimitIsChargedTheHold` (a managed key is debited the hold, with and without `max_output_tokens`; the run's cost is the debit, marked `usage_estimated` with the reason), controls `TestResponsesStream_TheHoldIsChargedOnlyForAnUnreadableLastEventOnPrepaidCredit` (a cut-off stream, a BYOK key), `TestResponsesStreamUsage_NamesALastEventOverTheLimit`; `TestResponsesStreamUsage_ReadsTheLastEventAtAnySplit`, `TestResponsesStreamUsage_AResponseThatStoppedEarlyIsPriced`, `TestResponsesStreamUsage_CountsTheServerToolsTheResponseUsed`, `TestResponsesStreamUsage_NoFinalEventMeansNoUsage`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| F4 | control: a section stored as rules); `GuardrailOverviewChecksMap.test.jsx` (the Overview's dialog opens on log and 0 and sends only the changed key; control: rules), `GuardrailConfigTab.test.jsx` (a check stored without an action or a threshold, by how the section is stored) |
| F5 | Gateway: `TestOrgFutureAGIGuardrailNeverSendsGatewayEnv`, `TestOrgFutureAGIGuardrailNeverLeaksPlantedValue`, `TestOrgExternalGuardrailNeverSendsGatewayEnv`, `TestConfigFileFutureAGIGuardrailStillExpandsEnv`, `TestConfigFileExternalGuardrailStillExpandsEnv`, `TestOrgBlocklistWordWithDollarBraceBlocksItsPrompt`, `TestOrgFutureAGIFailureNeverNamesOperatorHost` (`internal/guardrails/orgfactory`, the real org-config seam); `futureagi` and `external` `TestNew_RefusesEnvReference` / `TestNew_KeepsLiteralAndDoesNotReadEnv` |
| F6 | `TestRequestLog_NeverStoresACredentialHeader` (every route, each header form a client authenticates with, and planted credential headers; the whole log entry is checked), `TestSanitizeHeaders_MasksEveryCredentialHeader`, `TestHeaderMatcher_NeverExportsACredentialHeader`, `TestIsHeader_TheSharedCaseTable`, `TestHeaderNames_AreAllInTheCaseTable`, `TestLooksLikeCredential`; the case table `api_contracts/gateway/credential-headers.json` both sides read; a row stored before shows masked); the round 6B names (`X-OpenAI-Key`, `Helicone-Auth`, `X-Portkey-*` and the others; `Tokenizer`, `X-Token-Count`, `token_budget`, `Idempotency-Key` plain) are in that case table, and so are the names with a word after `token` (`X-Access-Token-V2`, `slack_token_prod`, `X-TokenValue` and the others; `X-Token-Limit`, `token_usage` plain) |
| F7                             | `TestOrgWebhookCheck_SendsTheEndpointNoCredential`, `TestConfigFileWebhookRule_SendsTheEndpointNoCredential` (a loopback endpoint records what it receives), `TestOrgExpressionCheck_CannotReadACredential` (controls: the key's id, the client address and a dimension are still read), `TestEveryCheckInput_CarriesNoCredential` (rules and org checks, before and after the provider, and the streaming checker), `TestWebhook_SendsNoCredentialFromItsInput`, `TestExpr_NeverReadsACredential`, `TestWithoutCredentials` (`access_token_2` and `slack_token_prod` left out, `token_budget` and `token_usage` kept); `TestAsyncJob_KeepsNoCredentialInItsMetadata`; `TestLooksLikeCredential` (`tenant_key` left out, `token_budget` kept)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| F8                             | `TestGenAINative_SendsTheProviderNoCallerCredential` (generateContent, streamGenerateContent, countTokens and embedContent: the provider's upstream gets the organization's key, no client credential, and `X-Goog-Api-Client`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| F10 | Go `internal/mcp/egress` `callback_test.go` (the callback client refuses loopback, a name resolving to loopback, metadata and private; a listed server reached; redirects re-checked and sensitive headers dropped off-origin; no proxy); `internal/guardrails/webhook/webhook_egress_test.go` and `internal/guardrails/external/external_egress_test.go` (an org webhook/external check refuses a loopback or metadata URL, reaches a listed server, crowdstrike's token call guarded, `NewConfigFileRule` stays plain); `internal/guardrails/plugin_metadata_egress_test.go` (the dynamic factory builds the webhook through the guard); a well-formed LAN URL saved); `internal/guardrails/futureagi/futureagi_egress_test.go` (an org FutureAGI eval check refuses a loopback, private, metadata or loopback-resolving `base_url` on every attempt and a redirect to an unlisted or metadata address, sends no key to another origin, reaches a listed API, trusts only exactly `FI_BASE_URL`, `NewConfigFileRule` stays plain); `sc/03` step 6 (real binary: an org FutureAGI check at an unlisted loopback address is refused, no call) |
| F11 | Go `internal/plugins/alerting/egress_test.go` (an org webhook or slack alert channel refuses a loopback URL and a redirect to one, reaches a listed server with the org header, a nil dialer refuses loopback, operator global channels stay plain) |
| F12                            | `futureagi/agentcc/services/org_config_secrets.py`; Django `test_org_config_credential_masking.py`, `test_org_config_credential_registry.py`, `test_org_config_url_and_webhook_errors.py`; frontend `SecretField.test.jsx` |
| F13 | a server with no secret is accepted) |
| F14 | a row stored the old way and a rules-editor save with every rule removed push the same; a valid or malformed section unchanged); Go `internal/server` `TestRemovingTheLastOrgCheckStopsItRunning` (the gateway decodes that section and stops running the check) |
| F19                            | `TestStore_SameIdIsStoredPerOrg`, `TestStore_DeleteIsPerOrgForASharedId`, `TestStore_CleanExpiredIsPerOrgForASharedId`, `TestStore_PutKeepsAnotherOrgsResponse` in `internal/responses`; `TestResponses_ProviderIDCollisionKeepsTheOwnersResponse` (organization B's `GET` of the shared id answers its own response, never A's)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| F20                            | `TestRender_LabelValueCannotForgeASeries`, `TestFormatLabels_EscapesBackslashQuoteAndNewline`, `TestCounter_DistinctLabelSetsAreDistinctSeries`, control `TestFormatLabels_PlainValuesUnchanged` in `internal/metrics`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| F21                            | Migration `futureagi/model_hub/migrations/0135_encrypt_provider_and_secret_key_fields.py`, `futureagi/model_hub/utils/credential_encryption.py`, management command `encrypt_provider_credentials`, and Django `futureagi/model_hub/tests/test_provider_credential_encryption.py` |
| F22                            | `futureagi/agentcc/services/org_config_secrets.py`; Django `test_org_config_credential_masking.py`, `test_org_config_url_and_webhook_errors.py`; vitest `AlertingConfigTab.test.jsx`, `AlertingMonitoringSection.test.jsx` |
| F23                            | frontend `RelfupAdminGating.test.jsx` (a Member, a Viewer and an unknown level see each listed control disabled with "Owner or Admin only"; an Admin and an Owner see it enabled; reads stay open), `models/ModelsSection.test.jsx`, `hooks/useGatewayAdmin.test.jsx`, `RelfupAdminGatingOwned.test.jsx`, `AlertingConfigTab.test.jsx`, `BudgetRBACSection.test.jsx`, `FallbacksSection.test.jsx`, `RoutingConfigView.test.jsx`, `AlertingMonitoringSection.test.jsx`, `R7fAdminGatingBatchBudgets.test.jsx` (Batch Jobs' Submit Batch Job and Cancel, the Enforce budgets switch)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| F24                            | Django `tfc/utils/tests/test_ssrf_guard_embedded_ipv4.py` (each NAT64, 6to4, IPv4-compatible and Teredo form carrying loopback, metadata, private and public addresses; the provider `base_url` check and `ensure_public_http_url` refuse the loopback and metadata forms with private URLs allowed; a private form still opens; the GCP IPv6 metadata address and the other metadata addresses are never allowed)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| F25                            | `TestR7ExampleConfigValidates` (each provider block of config.example.yaml uncommented in turn passes validation)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| F26                            | netguard `TestClassify_IPv6FormsThatEmbedAnIPv4Address`, `TestCheck_RefusesEmbeddedIPv4AsItsAddress`; mcp/egress `TestEmbeddedIPv4IsGuardedAsItsAddress`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| F27 | `TestR7BudgetEnabledFromConsole`; vitest `BudgetRBACSection.R7Budget.test.jsx`, `BudgetsConfigTab.R7Budget.test.jsx` |
| F28                            | `TestR7BudgetThrottle` (2 a minute then 429, Retry-After, a new minute, under the cap, default 1, a refused request takes no slot, per-model cap); `TestR7BudgetConsoleThroughServer` ("Set Budget, Throttle"); Django `test_r7_budget_set_budget_push[org_throttle]`, `test_r7_budget_a_throttle_rpm_that_is_not_a_whole_number_from_1_is_not_sent`; vitest `SetBudgetDialog.R7Budget.test.jsx`, `BudgetsReview.R7Budget.test.jsx` (per gateway replica)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| F29                            | `TestR7BudgetAlertThreshold`, tenant `r7_budget_accessors_test.go` ("warn at 100%"); Django `[org_alert_50]`, `test_r7_budget_alert_threshold_outside_0_100_is_not_sent`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| F30                            | `TestR7BudgetHardLimitLatest`; Django `[hard_limit_later]`, `[org_limit_later]`, `test_r7_budget_unstamped_entries_keep_the_old_composite`, `test_r7_budget_a_stamped_save_beats_an_unstamped_one`; vitest "says which org-level budget is in force"                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| F31 | vitest "each org-level bar shows the period's real spend", "never shows a stored 'spent'", "Roles & Access states the access model" |
| F32                            | `TestR7BudgetConsoleThroughServer` ("another save of the org config keeps the period's spend"), `TestR7BudgetMidPeriod` ("removing the org's config keeps the period's spend")                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| F33                            | `TestR7BudgetMidPeriod`, `TestR7BudgetSeedMidPeriod` (plugins/budget); `TestR7BudgetConsoleThroughServer` ("spend before Set Budget counts"); vitest `BudgetsReview.R7Budget.test.jsx`; `TestR7OrgPluginsInstalledNoRedisForUnsetOrg` (the one spend count per priced response)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| F34 | cooldown across evaluator ticks; provider failure and rejection retried next tick; Temporal down; scope); frontend `EmailAlertDialog.R7Alerts.test.jsx` |
| F38                            | routing `TestR7UpstreamStatusMatchRetryer`, `TestR7UpstreamStatusMatchFailover`, `TestR7UpstreamStatusMatchCircuitBreaker`, `TestR7RetryOnTimeoutRetryer`, `TestR7RetryOnTimeoutFailover`, `TestR7CircuitBreakerCountsProviderTimeoutsWhateverTheList`; openai, azure and bedrock `TestR7UpstreamStatusMatch*KeepsTheUpstreamStatus`; server `TestR7UpstreamStatusMatchRetryList`, `TestR7UpstreamStatusMatchFailoverList`, `TestR7RetryOnTimeout`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| F39                            | Go `internal/cache`: `TestR7RedisTLSClusterNeverPlaintext`, `TestR7RedisTLSSingleNeverPlaintext`, `TestR7RedisTLSSentinelNeverPlaintext` (plaintext listeners see a TLS ClientHello or nothing, never `AUTH` or the password)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| F40 | `internal/batch/r7_batch_caller_test.go` (the submit's address on each item) |
| F41 | Admin and Owner submit and cancel); vitest `useBatchJobs.test.jsx` |
| F42 | vitest `useBatchJobs.test.jsx` |
| F43                            | Go `TestR7AlertRuleCooldownAndSeverity` (plugin: default cooldown, a config push keeps it, explicit `0s`; manager: shared state, concurrent evaluations), `internal/tenant/r7_monitor_accessors_test.go`; vitest `monitoring/CreateAlertRuleDialog.R7Monitor.test.jsx`, `settings/AlertingConfigTab.R7Monitor.test.jsx`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| F44                            | vitest `monitoring/AlertingMonitoringSection.R7Monitor.test.jsx` (Active, Not enforced on this gateway, Enforcement unknown, Alerting off, Disabled)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| F45 | "Requests (24h)") |
| F46 | Check Health reports "Gateway unreachable: <reason>" and "Gateway healthy") |
| F47                            | `GatewaySettingsSection.R7ConsoleA.test.jsx`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| F48 | `ProviderConfigTab.R7ConsoleA.test.jsx` |
| F49                            | `GuardrailManagementSection.R7ConsoleA.test.jsx`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| F50 | a new one is, naming its field; another name does not vouch; update-config `{cache}` and set-budget on a stored `[ops ftp://..., ops https://...]` row answer 200 and push both) |
| F51                            | `internal/tenant` (`sync_test.go`): `TestSyncFromControlPlane_KeepsLastGoodConfigOfUnbuiltOrg`, `TestSyncFromControlPlane_DropsOmittedOrgWithoutUnbuiltList`; Django `test_org_config_bulk.py` `test_one_unbuildable_config_does_not_fail_the_response`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
