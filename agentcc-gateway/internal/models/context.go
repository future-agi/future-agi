package models

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"
)

// GuardrailResult captures a single guardrail check that was triggered.
// Stored on RequestContext by the guardrails plugin for downstream logging.
// A zero Threshold is left out: a refusal because a check cannot read what it
// checks has no threshold, and none is shown for it.
type GuardrailResult struct {
	Name        string  `json:"name"`
	Score       float64 `json:"score"`
	Threshold   float64 `json:"threshold,omitempty"`
	Action      string  `json:"action"` // "block", "warn", or "log"
	Message     string  `json:"message"`
	PolicyID    string  `json:"policy_id,omitempty"`
	PolicyName  string  `json:"policy_name,omitempty"`
	PolicyScope string  `json:"policy_scope,omitempty"`
	Mode        string  `json:"mode,omitempty"`
	Outcome     string  `json:"outcome,omitempty"`
	WouldAction string  `json:"would_action,omitempty"`
	// LogOnly is a note for the request's log. No header of the answer shows it.
	LogOnly bool `json:"-"`
}

// ToolCallGuardResult is what the tool-call guardrail did to a response's tool
// calls (log-entry-v2 guardrail.tool_calls): how many it checked, and the ids
// of the calls it blocked or stripped.
type ToolCallGuardResult struct {
	Checked  int
	Blocked  []string
	Stripped []string
}

func (t ToolCallGuardResult) clone() ToolCallGuardResult {
	t.Blocked = cloneStrings(t.Blocked)
	t.Stripped = cloneStrings(t.Stripped)
	return t
}

// TraceSnapshot is an immutable copy of RequestContext fields needed by
// async operations (logging, mirroring) after the handler returns.
// This avoids races when the original RequestContext is released to the pool.
type TraceSnapshot struct {
	RequestID        string
	TraceID          string
	StartTime        time.Time
	Model            string
	ResolvedModel    string
	Provider         string
	Request          *ChatCompletionRequest
	Response         *ChatCompletionResponse
	IsStream         bool
	Metadata         map[string]string
	SessionID        string
	UserID           string
	Flags            RequestFlags
	Timings          map[string]time.Duration
	Errors           []error
	GuardrailResults []GuardrailResult
	RequestHeaders   http.Header

	// The v2 request state, deep-copied.
	RequestV2
}

// RequestV2 is a deep copy of a request's v2 state (see RequestContext):
// what the request log, the generation record and other consumers read
// after the handler returns.
type RequestV2 struct {
	Agent         AgentContext
	Routing       RoutingOptions
	Billing       BillingState
	Evidence      RoutingEvidence
	Privacy       Privacy
	Runtime       *RuntimeIdentity
	ToolCallGuard bool
	ToolCalls     ToolCallGuardResult
	Attempts      []Attempt
	// CustomMetadataKeys are the Metadata keys the caller supplied, as
	// opposed to the gateway's own.
	CustomMetadataKeys []string
	// LogEvidence is RequestContext.LogEvidence, copied.
	LogEvidence map[string]json.RawMessage
}

// EndedModel is what the client is told when Provider answers that the model is
// gone. It is of the attempt that comes next, or runs: a finished one has it on its
// error (APIError.ModelEnded).
type EndedModel struct {
	Provider, Reason string
	// At is the model at the address and for the organization of the attempt, for the
	// memory of answers that it is gone; "" when no vendor has given a day for it.
	At string
}

// AutoTries is what an auto request may do beyond its fallback plan.
type AutoTries struct {
	// More is tried after the plan.
	More []string
	// PassOver reports whether an attempt may leave out a model for its provider's recent
	// answer that it is gone: the request has others to try, and comes back to it at the
	// end. nil never allows it.
	PassOver func(*APIError) bool `json:"-"`
	// PassedOver is set by an attempt that did, and cleared by the walk of the plan.
	PassedOver bool
	// Passed is every EndedModel.At left out once; it is asked the next time.
	Passed map[string]bool
}

// RequestContext carries request state through the plugin pipeline.
// Allocated from a sync.Pool and returned after the request completes.
type RequestContext struct {
	CallerMetadata  map[string]json.RawMessage
	RequestID       string
	TraceID         string
	StartTime       time.Time
	Model           string
	ResolvedModel   string
	Provider        string
	Request         *ChatCompletionRequest
	Response        *ChatCompletionResponse
	IsStream        bool
	Metadata        map[string]string
	SessionID       string
	UserID          string
	Flags           RequestFlags
	Timings         map[string]time.Duration
	Errors          []error
	UpstreamHeaders http.Header `json:"-"`

	// RoutedModel is the model a routing override sent the request to in
	// place of Model, the model the caller named: a routing.targets entry's
	// model_override or a conditional route's model_override (OME-1005).
	// Empty when no override renamed the model. Model-scoped policy (RBAC,
	// the key's allowed_models and access groups, per-model budgets) holds
	// for both names (PolicyModels), so an alias never widens access, and
	// per-model spend is booked under the model sent (SpendModel). Model keeps
	// the requested name for the request log and audit.
	RoutedModel string
	// RoutedSent is the model a hop (a failover pick or a model fallback,
	// OME-1057) sent when it set RoutedModel to the model it is judged and
	// booked under. While that is still the model sent, the served attempt
	// keeps RoutedModel: the org's upstream id for a model, or a managed
	// model's upstream name, is never a booking name.
	RoutedSent string

	// Ended is set while the attempt's model is past the day that its vendor gave
	// for its end, when the call is sent all the same.
	Ended EndedModel

	// Auto is an auto request's own.
	Auto AutoTries

	// RequestedModel retains the original routing key across access-group alias resolution.
	RequestedModel string `json:"-"`

	// RulesRead is the model under which the checks of the organization and the rules of
	// the gateway's configuration read the request, "" when there were none.
	RulesRead string `json:"-"`

	// SecondModelRefusal is the refusal of one of them for a model that the request would
	// have gone to after another one failed.
	SecondModelRefusal *APIError `json:"-"`

	// ChatRoute is the serving attempt's translation route. Cache hits use it
	// to recompute omitted settings for the request being answered.
	ChatRoute ChatRoute

	// FallbackModel and fallback admission tracking fields used by pre-plugin
	// fallback resolution and provider admission.
	FallbackModel           string
	FallbackCandidates      []string
	FallbackRefusal         error
	BudgetHopRefusal        *APIError // why the org budget had no room for a hop
	FallbackUnbound         bool
	RefusedFallbackProvider string
	// UnbuiltPrimary is the provider the request was routed to, when the
	// gateway could not set it up and a model fallback took its place.
	UnbuiltPrimary *UnbuiltProvider
	// UnbuiltHops are the providers of the fallback models that it could not set
	// up either, since the last attempt on record.
	UnbuiltHops []*UnbuiltProvider

	// logSecrets are the provider credentials this request may be served
	// with, removed from any error text the gateway records for it.
	logSecrets []string
	// removedSecretFingerprints holds per-process HMAC-SHA256 digests of the
	// adapter's own keys removed from a native non-streaming error body,
	// guarded by mu.
	removedSecretFingerprints [][32]byte

	// TranslationDrops holds only the translator's own notes, separate from
	// caller metadata and provider-attempt notes. Retries rebuild the combined
	// notes from this baseline rather than accumulating stale provider drops.
	TranslationDrops []string
	// Sent is what the latest attempt sent (added_parts.go), nil for an attempt
	// that sent the request as it stands.
	Sent *SentForms
	// FailedForms names each provider and model where, in this request, a call with what
	// the gateway adds failed. Its other tries there go out as before. After a time-out
	// that is so for all of them (FormTimedOut): the request has no time for another one.
	FailedForms  []string
	FormTimedOut bool
	// FormAt answers FirstForm, nil for a request to which the gateway adds nothing
	// before its cost is known. HeldWithout is what it left out because it was refused
	// lately: no attempt of the request sends that, for it is not in the hold.
	// The attempts of a request run one after the other, so neither needs a lock.
	FormAt      func(providerID, model string) *ChatCompletionRequest `json:"-"`
	HeldWithout map[any]bool                                          `json:"-"`
	// ToolsAt is a request with its tools as the adapter of providerID sends them, where
	// that is longer than what the client wrote. nil for a request without an adapter.
	ToolsAt func(providerID, model string, req *ChatCompletionRequest) *ChatCompletionRequest `json:"-"`

	// MessagesThinkingIntent holds caller thinking/effort intent from a
	// translated /v1/messages request so each upstream attempt can re-settle
	// reasoning_effort and the thinking_unsupported drop for its target model.
	MessagesThinkingIntent MessagesThinkingIntent

	// GuardrailRequest and GuardrailResponse carry the text of a request and
	// its response, chat-shaped, on the routes that forward the client's own
	// body: native /v1/messages, /v1/responses and native GenAI. There Request
	// is nil, so that the cache key is not built from an empty carrier, and
	// Response holds usage only. Guardrails read these; nothing else does.
	GuardrailRequest  *ChatCompletionRequest
	GuardrailResponse *ChatCompletionResponse

	// selectedGuardrailRequest is what SelectedGuardrailRequest returns, after it has
	// run selectedGuardrailWork: what makes the view, then what waits for it.
	selectedGuardrailRequest *ChatCompletionRequest
	selectedGuardrailWork    []func()
	// SelectedGuardrailResponse holds complete native output without expanding
	// the legacy response used by org/static checks, accounting and observers.
	SelectedGuardrailResponse *ChatCompletionResponse `json:"-"`

	// Inspection is typed, request-local policy evidence, never caller metadata.
	Inspection *InspectionState `json:"-"`
	// asked is what the caller sent in fields of Request that the gateway writes.
	asked askedFields

	// GuardrailInspectionOnly marks a Request projection that is not the body
	// forwarded by the selected route (native legacy completions). Keeping Request
	// available to other plugins does not make its remediation wire-backed.
	// Only selected checks use this marker; legacy checks retain their mutable
	// working projection and remediation order.
	GuardrailInspectionOnly bool
	// Unsupported reasons describe route capabilities, never client content.
	// Selected-key checks must not treat token IDs or binary output as empty text. The
	// one for the input is known after SelectedGuardrailRequest.
	GuardrailInputUnsupported  string
	GuardrailOutputUnsupported string

	// ServedBy is the provider instance (a providers.Provider) that answered
	// a chat request, recorded by the chat handlers when the attempt that
	// served it succeeds. Provider is only its ID, which an org's instance
	// and the operator's share, and a model fallback can move the request
	// from one to the other. nil when the handler did not record it.
	ServedBy any

	// mu serializes writes to Timings and Metadata between the goroutines that
	// legitimately write them — handlers, pre-plugins, sequential post-plugins,
	// streaming callbacks.
	//
	// It does NOT make the parallel post-plugin window safe, and must not be
	// relied on for that: those plugins read both maps directly, so any write
	// during that window is a concurrent map read/write and a runtime fatal,
	// mutex or no mutex. The window is read-only by contract — see
	// pipeline.PostParallel.
	mu sync.Mutex

	// InternalService is populated only by validated internal-listener auth,
	// never decoded from a request body, header metadata or a stored key.
	InternalService *InternalServiceIdentity `json:"-"`

	// RequestHeaders stores the original HTTP request headers for logging.
	RequestHeaders http.Header

	// EndpointType identifies the API endpoint: "chat", "embedding", "image",
	// "speech", "transcription", "rerank", or "decision". Defaults to "chat".
	EndpointType string

	// Guardrail results — populated by the guardrails plugin with triggered checks.
	GuardrailResults []GuardrailResult

	// WithheldUsage is the usage of an answer a post-stage check withheld
	// (it dropped Response): the provider gave that answer and counted its
	// tokens, so the request log reads them here. Nil otherwise.
	WithheldUsage *Usage

	// ProviderUsage holds a typed snapshot of incurred provider usage counters
	// captured before post-stage plugins run, so billing, rate limits, logs,
	// metrics, and traces retain incurred counters even if a policy removes the
	// response payload. Never set on cache hits.
	ProviderUsage *Usage

	// PassThrough is the request as the guardrail checks read it where
	// Request is not (see PassThroughRequest): the body of a request the
	// handler sends to the provider's own API as the client sent it, or a
	// request of an API other than chat (embeddings, images, audio, rerank,
	// search, OCR, a video job, the Assistants API, vector store search, a
	// decision).
	PassThrough PassThroughRequest

	// GuardrailSnapshot holds the org guardrail snapshots (config, org checks
	// and key policies, under one revision per org) this request uses. The
	// guardrails plugin sets it on first use so every stage of the request
	// sees the same revision, even if a config reload publishes a newer one
	// meanwhile.
	GuardrailSnapshot any `json:"-"`

	// RateLimitState holds the active rate-limit reservations and concurrency
	// lease handles for this request so ProcessResponse and RunFinalizers can
	// settle TPM and release leases cleanly on every exit path.
	RateLimitState any `json:"-"`

	// Multimodal request/response pairs — only one pair is set per request.
	EmbeddingRequest  *EmbeddingRequest
	EmbeddingResponse *EmbeddingResponse
	ImageRequest      *ImageRequest
	ImageResponse     *ImageResponse
	SpeechRequest     *SpeechRequest
	TranscriptionReq  *TranscriptionRequest
	TranscriptionResp *TranscriptionResponse
	RerankRequest     *RerankRequest
	RerankResponse    *RerankResponse
	TranslationReq    *TranslationRequest
	TranslationResp   *TranslationResponse
	SearchRequest     *SearchRequest
	SearchResponse    *SearchResponse
	OCRRequest        *OCRRequest
	OCRResponse       *OCRResponse
	DecisionRequest   *DecisionRequest
	DecisionResponse  *DecisionResponse

	// ResponsesBodyLen and ResponsesMaxOutputTokens capture native /v1/responses
	// sizing when rc.Request is nil so managed credit admission computes a
	// non-zero worst-case hold before upstream dispatch.
	ResponsesBodyLen         int
	ResponsesMaxOutputTokens int

	// EmbeddingServedModel is the exact model the embedding adapter sent
	// upstream, which can differ from EmbeddingRequest.Model (Cohere's drops a
	// "provider/" prefix). Set by the handler when the call succeeds; "" when
	// not recorded. It labels a stated-free target only, never prices one.
	EmbeddingServedModel string
	// EmbeddingPriceTable qualifies the wire model for provenance only. It
	// does not change the price table used to charge the requested alias.
	EmbeddingPriceTable string

	// Per-org model map: model name → provider ID override.
	OrgModelMap map[string]string

	// Per-org model fallback chains: model → ordered fallback models.
	OrgModelFallbacks map[string][]string

	// fallbackRoute is the identity the request's model fallback plan is
	// resolved for, fixed once by routing (FixFallbackRoute); the zero route
	// until then.
	fallbackRoute FallbackRoute

	// CallerFallbacks holds ordered per-request fallback models supplied by the
	// caller via OpenRouter-compatible `models` or `fallbacks` fields.
	CallerFallbacks []string

	// CustomMetadataKeys lists the Metadata keys that came from the caller's
	// x-agentcc-metadata header. Metadata also holds ~120 internal keys written
	// by plugins, so this is the only reliable way to tell caller-supplied
	// dimensions apart from gateway internals when exporting telemetry.
	CustomMetadataKeys []string

	// CallerExtras holds the body's unknown top-level fields (extra_body, plus
	// every OpenAI param newer than UnmarshalJSON's `known` map). Scalars only.
	//
	// Snapshotted in the handler, not read from Request.Extra at export time:
	// the translation layer writes its own state into that same map, so
	// provenance is what keeps gateway internals out.
	CallerExtras map[string]any

	// CallerExtrasDropped counts fields left out — non-scalars and
	// credential-shaped key names.
	CallerExtrasDropped int

	// CredentialSource is whose credentials the last provider call made for
	// this request used: "org" for an instance built from the org's own
	// provider config, "platform" for the gateway's own. "" until a provider
	// is called. Provider names the routing provider either way.
	CredentialSource string

	// SettledTags are the tags of the request that this one settles
	// (Flags.SettlesRequest), as budget keys: a tag budget counts its cost.
	SettledTags []string

	// v2 request state. Each is written by the lane
	// that owns its domain, deep-copied by Snapshot and cleared by Release.
	Agent    AgentContext    // the caller's agent identity
	NamedRun NamedRun        // the caller's run where Agent is left empty
	Routing  RoutingOptions  // the caller's routing fields
	Billing  BillingState    // how the request is billed
	Evidence RoutingEvidence // what routing decided
	Privacy  Privacy         // the resolved content mode
	// Runtime is set when a runtime token authenticated the call.
	Runtime *RuntimeIdentity
	// ToolCallGuard is set when the tool-call guardrail is armed for this
	// request; ToolCalls is what it did.
	ToolCallGuard bool
	ToolCalls     ToolCallGuardResult
	// ModelCap holds a delegated Console run to the models its grant names:
	// every upstream attempt must serve one of them (model_cap.go). Set
	// only by the server from the verified grant.
	ModelCap ModelCap
	// ProviderLocked is set by the server when a provider lock chose the
	// request's provider; LockedProvider names that provider so no failover
	// or model-fallback hop can reach another provider (route_resolve.go).
	ProviderLocked bool
	LockedProvider string

	// LogEvidence holds the request's log-entry evidence by name, each value
	// JSON. Set it with
	// SetLogEvidence; the request log writes each entry as evidence.<name>,
	// except identity (agent.identity) and eval_export (the top-level
	// eval_export). It holds numbers, ids and flags, never content, so every
	// content mode keeps it. Nil until the first SetLogEvidence.
	LogEvidence map[string]json.RawMessage

	// Under mu: the attempts made so far (AddAttempt), the hops refused for
	// changing billing mode (AddSkippedHop: how many, and the first
	// MaxSkippedHops), the finalizers to run on exit (AddFinalizer) and the
	// response headers set by lanes (SetResponseHeader). Each is allocated on
	// first use.
	attempts        []Attempt
	financialSeq    uint64
	skippedHops     []SkippedHop
	skippedHopCount int
	finalizers      []func()
	finalizersOnce  sync.Once
	finalized       bool
	responseHeaders []ResponseHeader
}

// ResponseHeader is one header set with SetResponseHeader.
type ResponseHeader struct {
	Name  string
	Value string
}

// MessagesThinkingIntent captures caller thinking/effort intent from a
// translated /v1/messages request for per-attempt re-settlement.
type MessagesThinkingIntent struct {
	Active               bool
	AskedLow             bool
	SentThinking         bool
	NonGemini3Level      string
	SentEffort           bool // output_config.effort
	FirstHadThinkingDrop bool
	DirectOffModel       string
}

type RequestFlags struct {
	// AdmissionDryRun is server-owned and never serialized as request data.
	AdmissionDryRun *AdmissionDryRun `json:"-"`

	// ResponsePayloadObserved marks that a response payload was present before
	// post-stage policy hooks ran (including cache hits). It is not evidence of
	// newly executed or billable provider work.
	ResponsePayloadObserved bool
	CacheHit                bool
	GuardrailTriggered      bool
	GuardrailMonitored      bool // monitor-only matches appear in logs, never in response headers
	// GuardrailRefused marks a request a guardrail refused: a block, an
	// unsupported route or stream, or a policy header it could not apply.
	// Warn and log actions never set it. Tracing drops caller attributes from
	// a short-circuited request that carries it.
	GuardrailRefused bool
	// StreamGuardrailBlocked marks a stream the streaming guardrail checker
	// stopped; its results are already stored on the request.
	StreamGuardrailBlocked bool
	FallbackUsed           bool
	Timeout                bool
	ShortCircuited         bool
	// NoUsageReported marks an ended stream of /v1/completions whose provider reported no
	// usage at all, not even of the prompt: what the response has is an estimate.
	NoUsageReported bool
	// NoSpend marks a call that cannot spend, such as a delete. Budget and
	// credit limits do not refuse it: a key out of budget can still clean up.
	NoSpend bool
	// PlaceTaken is set while the request counts against its organization's
	// request limit and the platform has not counted it yet (quota plugin).
	PlaceTaken bool
	// CacheBypass is set by a handler whose wire response cannot be rebuilt
	// from a cached entry: the cache key does not cover the option that
	// shapes it (native /v1/completions echo, best_of and a list of prompts).
	// The response cache
	// neither looks up nor stores such a request, so it never gets edge cache
	// headers either.
	CacheBypass bool
	// AnswerRefused is set when a guardrail refused an answer it was given:
	// an output check withheld it, or the streaming checker stopped it. The
	// refusal's error is on Errors, but whoever answered did not fail, so
	// provider health does not count it as a provider error.
	AnswerRefused bool
	// RouteRefused is set when the gateway refused the request while
	// choosing its provider, before the pipeline ran (server routeRefused).
	// Its request-log row records the refusal and carries no request or
	// response body.
	RouteRefused bool
	// KeyAuthenticated is set by the auth plugin once the request's key is
	// known to be a live key (found, not revoked, not expired, active) and
	// its identity is written to Metadata, before the key's own policy
	// checks (allowed_models, allowed_ips, allowed_providers). A refusal
	// with it set is a policy refusal of a known key, not a failed login.
	KeyAuthenticated bool
	// AnswerReaders is which output checks will read the request's answer,
	// set by the guardrail plugin before the provider call. When it is not
	// zero, a handler that would otherwise give the post-plugins only the
	// answer's usage (one that relays the provider's own answer, or a stream
	// it does not assemble for the request log) puts the answer itself on
	// Response, so the checks read what the client gets.
	AnswerReaders AnswerReaders
	// AnswerBlockers is which of AnswerReaders would block the answer, set
	// by the guardrail plugin with it: the config file's post-stage rules
	// when one's action is block after the key's policy and
	// X-Guardrail-Policy, and an organization's checks that read the answer
	// when one is in block mode. A stream handler holds a stream that such
	// a check reads until the check has passed, so a blocked answer never
	// reaches the client.
	AnswerBlockers AnswerReaders
	// AnswerUnavailable is set by a handler when the gateway will not get,
	// or could not read, the answer the client gets (Metadata
	// "answer_unavailable" says why), so no output check can read it. The
	// guardrail plugin then refuses the request, or withholds the answer,
	// when a check on the answer would block: block mode must not let an
	// answer out unchecked.
	AnswerUnavailable bool
	// NoAnswerToCheck is set by a handler whose request has no answer at all
	// (a video submit: the job is stored and the provider runs it later), so
	// the guardrail plugin's checks on the answer neither run nor record a
	// trigger. The checks on the request run as before, and so does every
	// other post-plugin.
	NoAnswerToCheck bool
	// SettlesRequest is set when rc is not a request of its own: it books the
	// usage of the request RequestID names, which became known only after that
	// request was logged. The log entry says so, and the request count stays.
	SettlesRequest bool
	// SettlesPending is set with SettlesRequest when the entry of that request said
	// that its cost was still to come (BillingState.WaitsForCost).
	SettlesPending bool
	// ClientIncludeUsage is whether the client itself set
	// stream_options.include_usage on a streaming chat or completions
	// request. The gateway asks the upstream for usage on every chat stream,
	// to meter it, but only a client that asked gets the chunk with empty
	// choices that carries usage (OpenAI's streaming contract).
	ClientIncludeUsage bool

	// UpstreamOverride is set before dispatch when a routing, conditional,
	// or failover-target model_override is put on the request.
	UpstreamOverride UpstreamOverride

	// ModelMapLookup is set when routing targets could not be picked and the
	// request resolved to the model map's provider instead.
	ModelMapLookup bool

	// AccessGroupModel is the model checked against the key's access groups.
	AccessGroupModel string

	// FallbackAccessGroupModel is the logical model of a selected model fallback.
	FallbackAccessGroupModel string
}

// UpstreamOverride pairs the upstream model name sent with the logical model
// it serves. The zero value records no override.
type UpstreamOverride struct {
	Logical  string
	Upstream string
}

// PassThroughRequest is a request the guardrail checks read in the chat
// shape where the handler sets no chat request: a body the handler sends to
// the provider's own API as the client sent it (/v1/messages to an
// Anthropic-format provider, /v1beta to a Google-format one, /v1/responses,
// the Assistants API and vector store search proxied to OpenAI, and a
// decision on /v1/systemone and /v1/decisions), and a
// request of an API other than chat that the handler sends from its own
// type (embeddings, images, speech, transcriptions and translations,
// rerank, search, OCR, a video job). The handler leaves Request nil on those
// paths, because the cache, the request log and the other plugins that read
// Request would act on a request the provider never gets. The guardrail
// plugin reads it (and the Responses handler, to estimate a held request's
// prompt).
type PassThroughRequest interface {
	// ChatRequest is the request in the chat shape, which the checks read.
	// reason says why when part or all of the request cannot be read: req
	// then holds what can be read (a transcription's prompt, but not its
	// audio; a body above a value nested too deep to read), and is nil when
	// nothing can (a body that does not have its API's shape, token ids, an
	// OCR document). The first call reads the request; the read stops when
	// ctx ends (the request is then unread), and later calls return what it
	// read.
	ChatRequest(ctx context.Context) (req *ChatCompletionRequest, reason string)
	// ApplyChecks writes into the body the handler sends what the checks
	// rewrote in ChatRequest's messages (a remediation: pii-detection's
	// mask, redact or hash), as a chat request's rewrite reaches the
	// provider on /v1/chat/completions. It returns an error, and leaves the
	// body as it was, when the rewrite cannot be written there; the
	// guardrail plugin then refuses the request.
	ApplyChecks() error
}

// SentFields is what only a check that rewrites requests reads of a request that
// is passed through, beside its chat shape: it records what it finds there.
type SentFields struct {
	ResponseSchemas []json.RawMessage // each as chat's json_schema: name, description, schema
	Stop            json.RawMessage   // the stop sequences
	Others          []json.RawMessage // any JSON
}

// NoChatAnswer is a PassThroughRequest of an API whose answer is not model
// text the checks on the answer read (embeddings, images, speech, rerank,
// search, a transcription, OCR, embedContent, a decision, and the token count
// of /v1/messages/count_tokens and countTokens). The checks on the request read
// it; the checks on the answer, which run after the provider answered, get
// rc.Request with the answer, as they did before such requests were read: with
// no chat answer to withhold, a check there that read the request would record
// a block it could not enforce, and an evaluator check would send the request's
// text after the call. The handler serves such an answer whatever a check on
// the answer says, so a check there in block mode records its trigger as
// logged, the action taken.
type NoChatAnswer interface {
	NoChatAnswer()
}

// MarkAnswerUnavailable records that no output check can read the request's
// answer, and why (RequestFlags.AnswerUnavailable).
func (rc *RequestContext) MarkAnswerUnavailable(reason string) {
	rc.Flags.AnswerUnavailable = true
	rc.Metadata["answer_unavailable"] = reason
}

// KeyHasNoPolicy reports whether it is certain that no guardrail policy names the
// request's key, so that nothing reads an inspection receipt and none has to be made.
// It answers from the snapshot that the request holds and keeps for its whole life
// (GuardrailSnapshot), and takes none itself. Without a complete one of the
// organization that the key was authenticated for, it is not certain.
func (rc *RequestContext) KeyHasNoPolicy() bool {
	held, ok := rc.GuardrailSnapshot.(interface {
		HasNoKeyPolicy(orgID, keyID string) bool
	})
	orgID, keyID := rc.Inspection.Principal()
	return ok && held.HasNoKeyPolicy(orgID, keyID)
}

// SelectedGuardrailRequest is a complete, inspection-only view for selected key
// policies, or nil. It must not replace the inspection views of an organization's checks
// and the config file's rules, or the typed request forwarded to the provider
// (completions, embeddings, speech). The first call makes the view, on a route that
// leaves that to its first reader (MakeSelectedGuardrailRequest). So that call is on the
// request's goroutine only.
func (rc *RequestContext) SelectedGuardrailRequest() *ChatCompletionRequest {
	if work := rc.selectedGuardrailWork; len(work) > 0 {
		rc.selectedGuardrailWork = nil // work may read the view too
		for _, run := range work {
			run()
		}
	}
	return rc.selectedGuardrailRequest
}

// SetSelectedGuardrailRequest sets what SelectedGuardrailRequest returns.
func (rc *RequestContext) SetSelectedGuardrailRequest(req *ChatCompletionRequest) {
	rc.selectedGuardrailRequest = req
}

// MakeSelectedGuardrailRequest leaves the view to its first reader: set runs then, once,
// and calls SetSelectedGuardrailRequest, or says in GuardrailInputUnsupported why there
// is no view.
func (rc *RequestContext) MakeSelectedGuardrailRequest(set func()) {
	rc.selectedGuardrailWork = append(rc.selectedGuardrailWork, set)
}

// AfterSelectedGuardrailRequest runs f, which reads or replaces the view: at once, or
// right after the view is made when that is left to its first reader. f never runs when
// nothing reads the view.
func (rc *RequestContext) AfterSelectedGuardrailRequest(f func()) {
	if len(rc.selectedGuardrailWork) == 0 {
		f()
		return
	}
	rc.selectedGuardrailWork = append(rc.selectedGuardrailWork, f)
}

// EndSelectedGuardrailRequest ends the wait for a first reader: the request has passed
// its checks and goes to the provider. A view that nothing has read is not made any more,
// and what it would be made from is not kept during the call.
func (rc *RequestContext) EndSelectedGuardrailRequest() {
	rc.selectedGuardrailWork = nil
}

// WithheldAnswerError is the error a post-plugin recorded when it withheld
// the answer (a guardrail's post-stage block drops rc.Response and records
// its 403 content_blocked on rc), or nil when no answer was withheld. Call it
// only when the pipeline returned no error: the engine records each error it
// returns, so the only errors on rc then are a withholding post-plugin's.
// Every caller that serves an answer once the post-plugins have run reads it
// (the server's handlers through pipelineErr, and the a2a server's own
// pipeline path), and answers the refusal instead of the missing answer.
func WithheldAnswerError(rc *RequestContext) *APIError {
	if rc.Response != nil || len(rc.Errors) == 0 {
		return nil
	}
	var apiErr *APIError
	if errors.As(rc.Errors[len(rc.Errors)-1], &apiErr) {
		return apiErr
	}
	return nil
}

// AnswerReaders is a set of the output checks that read a request's answer.
type AnswerReaders uint8

const (
	// AnswerReadByRules: a rule in the gateway's config file at the post
	// stage.
	AnswerReadByRules AnswerReaders = 1 << iota
	// AnswerReadByOrg: an organization's check whose type reads the answer.
	AnswerReadByOrg
)

var requestContextPool = sync.Pool{
	New: func() any {
		return &RequestContext{
			Metadata: make(map[string]string, 8),
			Timings:  make(map[string]time.Duration, 8),
			Errors:   make([]error, 0, 4),
		}
	},
}

// AcquireRequestContext gets a RequestContext from the pool.
func AcquireRequestContext() *RequestContext {
	rc := requestContextPool.Get().(*RequestContext)
	rc.StartTime = time.Now()
	rc.EndpointType = "chat"
	return rc
}

// Release returns the RequestContext to the pool after resetting it. It first
// runs any finalizers not yet run, so a handler that defers Release runs them
// on every exit path even without its own deferred RunFinalizers.
func (rc *RequestContext) Release() {
	rc.RunFinalizers()
	rc.CallerMetadata = nil
	rc.RequestID = ""
	rc.TraceID = ""
	rc.StartTime = time.Time{}
	rc.Model = ""
	rc.ResolvedModel = ""
	rc.RoutedModel = ""
	rc.RoutedSent = ""
	rc.Ended = EndedModel{}
	rc.Auto = AutoTries{}
	rc.RequestedModel = ""
	rc.RulesRead = ""
	rc.SecondModelRefusal = nil
	rc.ChatRoute = ""
	rc.FallbackModel = ""
	rc.FallbackCandidates = nil
	rc.FallbackRefusal = nil
	rc.BudgetHopRefusal = nil
	rc.FallbackUnbound = false
	rc.RefusedFallbackProvider = ""
	rc.UnbuiltPrimary = nil
	rc.UnbuiltHops = nil
	clear(rc.logSecrets)
	rc.logSecrets = rc.logSecrets[:0]
	clear(rc.removedSecretFingerprints)
	rc.removedSecretFingerprints = rc.removedSecretFingerprints[:0]
	rc.TranslationDrops = nil
	rc.Sent, rc.FailedForms, rc.FormTimedOut = nil, nil, false
	rc.FormAt, rc.HeldWithout, rc.ToolsAt = nil, nil, nil
	rc.MessagesThinkingIntent = MessagesThinkingIntent{}
	rc.GuardrailRequest = nil
	rc.GuardrailResponse = nil
	rc.selectedGuardrailRequest = nil
	rc.selectedGuardrailWork = nil
	rc.SelectedGuardrailResponse = nil
	rc.Inspection = nil
	rc.asked = askedFields{}
	rc.GuardrailInspectionOnly = false
	rc.GuardrailInputUnsupported = ""
	rc.GuardrailOutputUnsupported = ""
	rc.Provider = ""
	rc.ServedBy = nil
	rc.Request = nil
	rc.Response = nil
	rc.IsStream = false
	rc.SessionID = ""
	rc.UserID = ""
	rc.Flags = RequestFlags{}
	rc.EndpointType = ""
	rc.PassThrough = nil
	rc.EmbeddingRequest = nil
	rc.EmbeddingResponse = nil
	rc.EmbeddingServedModel = ""
	rc.EmbeddingPriceTable = ""
	rc.ImageRequest = nil
	rc.ImageResponse = nil
	rc.SpeechRequest = nil
	rc.TranscriptionReq = nil
	rc.TranscriptionResp = nil
	rc.RerankRequest = nil
	rc.RerankResponse = nil
	rc.TranslationReq = nil
	rc.TranslationResp = nil
	rc.SearchRequest = nil
	rc.SearchResponse = nil
	rc.OCRRequest = nil
	rc.OCRResponse = nil
	rc.DecisionRequest = nil
	rc.DecisionResponse = nil
	rc.ResponsesBodyLen = 0
	rc.ResponsesMaxOutputTokens = 0
	rc.OrgModelMap = nil
	rc.OrgModelFallbacks = nil
	rc.fallbackRoute = FallbackRoute{}
	rc.CallerFallbacks = nil
	rc.FallbackModel = ""
	rc.FallbackCandidates = nil
	rc.FallbackRefusal = nil
	rc.BudgetHopRefusal = nil
	rc.FallbackUnbound = false
	rc.RefusedFallbackProvider = ""
	rc.UnbuiltPrimary = nil
	rc.UnbuiltHops = nil
	rc.GuardrailResults = rc.GuardrailResults[:0]
	rc.WithheldUsage = nil
	rc.ProviderUsage = nil
	rc.GuardrailSnapshot = nil
	rc.RateLimitState = nil
	rc.RequestHeaders = nil
	rc.InternalService = nil
	rc.CustomMetadataKeys = rc.CustomMetadataKeys[:0]
	rc.CallerExtras = nil
	rc.CallerExtrasDropped = 0
	rc.CredentialSource = ""
	rc.Agent, rc.NamedRun = AgentContext{}, NamedRun{}
	rc.SettledTags = nil
	rc.Routing = RoutingOptions{}
	rc.Billing = BillingState{}
	rc.Evidence = RoutingEvidence{}
	rc.Privacy = Privacy{}
	rc.Runtime = nil
	rc.ToolCallGuard = false
	rc.ToolCalls = ToolCallGuardResult{}
	rc.ModelCap = ModelCap{}
	rc.ProviderLocked = false
	rc.LockedProvider = ""
	rc.LogEvidence = nil
	// Keep the attempts' backing array for the next request (one allocation
	// fewer per request), zeroed so no attempt outlives its request.
	clear(rc.attempts)
	rc.attempts = rc.attempts[:0]
	rc.financialSeq = 0
	clear(rc.skippedHops)
	rc.skippedHops = rc.skippedHops[:0]
	rc.skippedHopCount = 0
	rc.finalizers = nil
	rc.finalizersOnce = sync.Once{}
	rc.finalized = false
	rc.responseHeaders = nil

	// Reuse maps by clearing them (keeps allocated memory).
	for k := range rc.Metadata {
		delete(rc.Metadata, k)
	}
	for k := range rc.Timings {
		delete(rc.Timings, k)
	}
	rc.Errors = rc.Errors[:0]
	rc.UpstreamHeaders = nil

	requestContextPool.Put(rc)
}

// Elapsed returns the time since the request started.
func (rc *RequestContext) Elapsed() time.Duration {
	return time.Since(rc.StartTime)
}

// Snapshot creates an immutable copy of the RequestContext for async operations.
// Call this before Release() when data is needed after the handler returns.
func (rc *RequestContext) Snapshot() *TraceSnapshot {
	meta := make(map[string]string, len(rc.Metadata))
	for k, v := range rc.Metadata {
		meta[k] = v
	}
	timings := make(map[string]time.Duration, len(rc.Timings))
	for k, v := range rc.Timings {
		timings[k] = v
	}
	errs := make([]error, len(rc.Errors))
	copy(errs, rc.Errors)
	grResults := make([]GuardrailResult, len(rc.GuardrailResults))
	copy(grResults, rc.GuardrailResults)

	return &TraceSnapshot{
		RequestID:        rc.RequestID,
		TraceID:          rc.TraceID,
		StartTime:        rc.StartTime,
		Model:            rc.Model,
		ResolvedModel:    rc.ResolvedModel,
		Provider:         rc.Provider,
		Request:          rc.Request,
		Response:         rc.Response,
		IsStream:         rc.IsStream,
		Metadata:         meta,
		SessionID:        rc.SessionID,
		UserID:           rc.UserID,
		Flags:            rc.Flags,
		Timings:          timings,
		Errors:           errs,
		GuardrailResults: grResults,
		RequestHeaders:   rc.RequestHeaders.Clone(),
		RequestV2:        rc.SnapshotV2(),
	}
}

// SnapshotV2 deep-copies rc's v2 state, for a consumer that copies the v1
// fields its own way (the request log).
func (rc *RequestContext) SnapshotV2() RequestV2 {
	return RequestV2{
		Agent:              rc.loggedAgent(),
		Routing:            rc.Routing.Clone(),
		Billing:            rc.Billing.Clone(),
		Evidence:           rc.Evidence,
		Privacy:            rc.Privacy,
		Runtime:            rc.Runtime.Clone(),
		ToolCallGuard:      rc.ToolCallGuard,
		ToolCalls:          rc.ToolCalls.clone(),
		Attempts:           rc.AttemptsSnapshot(),
		CustomMetadataKeys: cloneStrings(rc.CustomMetadataKeys),
		LogEvidence:        rc.logEvidenceCopy(),
	}
}

// SetLogEvidence records one log-entry evidence entry: v is stored as
// JSON under name, replacing an earlier entry of that name. The request log
// writes it as evidence.<name>, or agent.identity for "identity" and the
// top-level eval_export for "eval_export". A value that does not encode as
// JSON is dropped. Safe to call from any goroutine that may write Metadata.
func (rc *RequestContext) SetLogEvidence(name string, v any) {
	raw, err := json.Marshal(v)
	if err != nil {
		slog.Warn("log evidence not recorded: value does not encode as JSON", "name", name, "error", err)
		return
	}
	rc.mu.Lock()
	if rc.LogEvidence == nil {
		rc.LogEvidence = make(map[string]json.RawMessage, 2)
	}
	rc.LogEvidence[name] = raw
	rc.mu.Unlock()
}

// logEvidenceCopy is a copy of LogEvidence, nil when it is empty. The values
// are never written after SetLogEvidence stores them, so they are shared.
func (rc *RequestContext) logEvidenceCopy() map[string]json.RawMessage {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	if len(rc.LogEvidence) == 0 {
		return nil
	}
	out := make(map[string]json.RawMessage, len(rc.LogEvidence))
	for k, v := range rc.LogEvidence {
		out[k] = v
	}
	return out
}

// CloneRequest returns a pooled RequestContext holding a copy of rc's chat
// request state: identity, request, routing result and metadata, with maps and
// slices copied and the request struct copied so the clone can rewrite its
// model. Responses, timings, errors and guardrail results are not copied.
// Work that runs after the handler has released rc (an async job) runs on the
// clone, and releases it when done.
func (rc *RequestContext) CloneRequest() *RequestContext {
	cp := AcquireRequestContext()
	cp.RequestID = rc.RequestID
	cp.TraceID = rc.TraceID
	cp.Model = rc.Model
	cp.RoutedModel = rc.RoutedModel
	cp.RoutedSent = rc.RoutedSent
	cp.Provider = rc.Provider
	cp.Ended = rc.Ended
	cp.Auto.More = rc.Auto.More
	if rc.Request != nil {
		req := *rc.Request
		cp.Request = &req
	}
	cp.IsStream = rc.IsStream
	for k, v := range rc.Metadata {
		cp.Metadata[k] = v
	}
	cp.SessionID = rc.SessionID
	cp.UserID = rc.UserID
	cp.Flags = rc.Flags
	cp.RequestHeaders = rc.RequestHeaders.Clone()
	if rc.InternalService != nil {
		identity := *rc.InternalService
		cp.InternalService = &identity
	}
	cp.EndpointType = rc.EndpointType
	cp.MessagesThinkingIntent = rc.MessagesThinkingIntent
	if rc.OrgModelMap != nil {
		cp.OrgModelMap = make(map[string]string, len(rc.OrgModelMap))
		for k, v := range rc.OrgModelMap {
			cp.OrgModelMap[k] = v
		}
	}
	if rc.OrgModelFallbacks != nil {
		cp.OrgModelFallbacks = make(map[string][]string, len(rc.OrgModelFallbacks))
		for k, v := range rc.OrgModelFallbacks {
			cp.OrgModelFallbacks[k] = append([]string(nil), v...)
		}
	}
	// The job resolves its plan on the route the request fixed: a route is
	// never written after it is built, so the clone shares it.
	cp.fallbackRoute = rc.fallbackRoute
	cp.CustomMetadataKeys = append(cp.CustomMetadataKeys[:0], rc.CustomMetadataKeys...)
	if rc.CallerExtras != nil {
		cp.CallerExtras = make(map[string]any, len(rc.CallerExtras))
		for k, v := range rc.CallerExtras {
			cp.CallerExtras[k] = v
		}
	}
	cp.CallerExtrasDropped = rc.CallerExtrasDropped
	// The v2 state the handler resolved before admitting the job: the job's
	// pipeline bills, routes and stores content by it exactly as the request
	// would have. Attempts, finalizers and response headers are the job's own.
	cp.Agent, cp.NamedRun = rc.Agent.Clone(), rc.NamedRun
	cp.SettledTags = slices.Clone(rc.SettledTags)
	cp.Routing = rc.Routing.Clone()
	cp.Billing = rc.Billing.Clone()
	cp.Evidence = rc.Evidence
	cp.Privacy = rc.Privacy
	cp.Runtime = rc.Runtime.Clone()
	cp.ToolCallGuard = rc.ToolCallGuard
	cp.ToolCalls = rc.ToolCalls.clone()
	// An async job of a Console run is held to the same cap.
	cp.ModelCap = rc.ModelCap.clone()
	cp.ProviderLocked = rc.ProviderLocked
	cp.LockedProvider = rc.LockedProvider
	cp.LogEvidence = rc.logEvidenceCopy()
	cp.AddLogSecrets(rc.LogSecrets()...)
	return cp
}

// PolicyModels are the model names model-scoped policy must allow: Model,
// and RoutedModel when a routing override sent the request to another
// model. An alias never widens access: both must pass.
func (rc *RequestContext) PolicyModels() []string {
	if rc.RoutedModel == "" || rc.RoutedModel == rc.Model {
		return []string{rc.Model}
	}
	return []string{rc.Model, rc.RoutedModel}
}

// SpendModel is the model per-model spend is booked under: the model a
// routing override sent the request to, else the model it named.
func (rc *RequestContext) SpendModel() string {
	if rc.RoutedModel != "" {
		return rc.RoutedModel
	}
	return rc.Model
}

// AddError appends a non-fatal error.
func (rc *RequestContext) AddError(err error) {
	rc.Errors = append(rc.Errors, err)
}

// RecordTiming records a named duration. Thread-safe for parallel post-plugins.
func (rc *RequestContext) RecordTiming(name string, d time.Duration) {
	rc.mu.Lock()
	if rc.Timings == nil {
		rc.Timings = make(map[string]time.Duration)
	}
	rc.Timings[name] = d
	rc.mu.Unlock()
}

// SetOutputLimits puts the output limits that the gateway sends for the caller
// into rc.Request. A guardrail policy that has checked the request keeps its
// decision (InspectionState.Amend).
func (rc *RequestContext) SetOutputLimits(maxTokens, maxCompletionTokens *int) {
	same := func(a, b *int) bool { return a == b || a != nil && b != nil && *a == *b }
	req := rc.Request
	if req == nil || same(req.MaxTokens, maxTokens) && same(req.MaxCompletionTokens, maxCompletionTokens) {
		return
	}
	if !rc.asked.limits {
		rc.asked.limits, rc.asked.maxTokens, rc.asked.maxCompletionTokens = true, req.MaxTokens, req.MaxCompletionTokens
	}
	rc.Inspection.Amend(InspectionInput, func() {
		req.MaxTokens, req.MaxCompletionTokens = maxTokens, maxCompletionTokens
	})
}

// askedFields is what the caller sent in the fields that the gateway writes over.
type askedFields struct {
	limits, named                  bool // written over
	maxTokens, maxCompletionTokens *int
	user                           string
}

// SetUpstreamUser puts the account's user name into req, which a call on the gateway's
// own account carries in place of the caller's.
func (rc *RequestContext) SetUpstreamUser(req *ChatCompletionRequest, user string) {
	if !rc.asked.named {
		rc.asked.named, rc.asked.user = true, req.User
	}
	req.User = user
}

// AsAsked runs check while rc.Request has the caller's own output limits and user, and
// puts the gateway's back: a check that runs again reads what the caller sent.
func (rc *RequestContext) AsAsked(check func()) {
	req := rc.Request
	if req == nil || !rc.asked.limits && !rc.asked.named {
		check()
		return
	}
	maxTokens, maxCompletionTokens, user := req.MaxTokens, req.MaxCompletionTokens, req.User
	if rc.asked.limits {
		req.MaxTokens, req.MaxCompletionTokens = rc.asked.maxTokens, rc.asked.maxCompletionTokens
	}
	if rc.asked.named {
		req.User = rc.asked.user
	}
	check()
	rc.Inspection.Amend(InspectionInput, func() {
		req.MaxTokens, req.MaxCompletionTokens, req.User = maxTokens, maxCompletionTokens, user
	})
}

// SetMetadata sets a metadata key. Thread-safe for parallel post-plugins.
func (rc *RequestContext) SetMetadata(key, value string) {
	rc.mu.Lock()
	if rc.Metadata == nil {
		rc.Metadata = make(map[string]string)
	}
	rc.Metadata[key] = value
	rc.mu.Unlock()
}

// DeleteMetadata removes a metadata key. Thread-safe for parallel
// post-plugins.
func (rc *RequestContext) DeleteMetadata(key string) {
	rc.mu.Lock()
	delete(rc.Metadata, key)
	rc.mu.Unlock()
}

// Context key types for storing request-scoped values.
type contextKey int

const (
	ContextKeyRequestID contextKey = iota
	ContextKeyTraceID
	ContextKeyRequestContext
	ContextKeyLogSecrets
)

// WithRequestID stores the request ID in context.
func WithRequestID(ctx context.Context, id string) context.Context {
	return context.WithValue(ctx, ContextKeyRequestID, id)
}

// GetRequestID retrieves the request ID from context.
func GetRequestID(ctx context.Context) string {
	if id, ok := ctx.Value(ContextKeyRequestID).(string); ok {
		return id
	}
	return ""
}

// WithTraceID stores a trace ID in context. A request's own trace id travels
// in its x-agentcc-trace-id header; this carries an A2A request's trace id to
// the run of the task it starts, which has a context of its own.
func WithTraceID(ctx context.Context, id string) context.Context {
	return context.WithValue(ctx, ContextKeyTraceID, id)
}

// GetTraceID retrieves the trace ID WithTraceID stored, or "".
func GetTraceID(ctx context.Context) string {
	if id, ok := ctx.Value(ContextKeyTraceID).(string); ok {
		return id
	}
	return ""
}

// WithRequestContext stores the RequestContext in context.
func WithRequestContext(ctx context.Context, rc *RequestContext) context.Context {
	return context.WithValue(ctx, ContextKeyRequestContext, rc)
}

// GetRequestContext retrieves the RequestContext from context.
func GetRequestContext(ctx context.Context) *RequestContext {
	if rc, ok := ctx.Value(ContextKeyRequestContext).(*RequestContext); ok {
		return rc
	}
	return nil
}

// AddFinalizer registers fn to run when the request ends. Finalizers run once,
// in LIFO order, on every exit path (RunFinalizers); a panicking finalizer is
// logged and the rest still run. One added after the finalizers have run runs
// at once, so a hold taken late is still released.
func (rc *RequestContext) AddFinalizer(fn func()) {
	if rc.Flags.AdmissionDryRun != nil {
		return
	}
	rc.mu.Lock()
	if !rc.finalized {
		rc.finalizers = append(rc.finalizers, fn)
		rc.mu.Unlock()
		return
	}
	rc.mu.Unlock()
	runFinalizer(fn)
}

// RunFinalizers runs the finalizers registered with AddFinalizer, most recent
// first. Only the first call runs them; later calls wait for it to finish.
// Every public handler defers it (Release also calls it).
func (rc *RequestContext) RunFinalizers() {
	if rc.Flags.AdmissionDryRun != nil {
		return
	}
	rc.finalizersOnce.Do(rc.runFinalizers)
}

func (rc *RequestContext) runFinalizers() {
	rc.mu.Lock()
	rc.finalized = true
	fns := rc.finalizers
	rc.finalizers = nil
	rc.mu.Unlock()
	for i := len(fns) - 1; i >= 0; i-- {
		runFinalizer(fns[i])
	}
}

func runFinalizer(fn func()) {
	defer func() {
		if p := recover(); p != nil {
			slog.Error("request finalizer panicked", "panic", p)
		}
	}()
	fn()
}

// SetResponseHeader sets a response header for the request. The response
// writer applies every one with ApplyResponseHeaders when it writes the
// gateway's headers, so a lane that needs its own response header sets it
// here and never edits the header code. Setting a name again replaces it.
func (rc *RequestContext) SetResponseHeader(name, value string) {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	for i := range rc.responseHeaders {
		if strings.EqualFold(rc.responseHeaders[i].Name, name) {
			rc.responseHeaders[i].Value = value
			return
		}
	}
	rc.responseHeaders = append(rc.responseHeaders, ResponseHeader{Name: name, Value: value})
}

// DeleteResponseHeader removes a header set with SetResponseHeader.
func (rc *RequestContext) DeleteResponseHeader(name string) {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	rc.responseHeaders = slices.DeleteFunc(rc.responseHeaders, func(h ResponseHeader) bool {
		return strings.EqualFold(h.Name, name)
	})
}

// ResponseHeaders returns a copy of the headers set with SetResponseHeader, in
// the order they were first set, or nil.
func (rc *RequestContext) ResponseHeaders() []ResponseHeader {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	if len(rc.responseHeaders) == 0 {
		return nil
	}
	return append([]ResponseHeader(nil), rc.responseHeaders...)
}

// ApplyResponseHeaders sets every header from SetResponseHeader on h.
func (rc *RequestContext) ApplyResponseHeaders(h http.Header) {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	for _, kv := range rc.responseHeaders {
		h.Set(kv.Name, kv.Value)
	}
}

// AddLogSecrets registers provider credentials used for this request so
// LoggedError and RedactForLog strip them from recorded error text.
func (rc *RequestContext) AddLogSecrets(secrets ...string) {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	for _, secret := range secrets {
		secret = strings.TrimSpace(secret)
		if len(secret) < minSecretLen {
			continue
		}
		known := false
		for _, s := range rc.logSecrets {
			if s == secret {
				known = true
				break
			}
		}
		if !known {
			rc.logSecrets = append(rc.logSecrets, secret)
		}
	}
}

// LoggedError is models.LoggedError for this request: its endpoint type
// decides the form, and the credentials recorded with AddLogSecrets are
// removed along with anything shaped like a provider key.
func (rc *RequestContext) LoggedError(err error) string {
	return LoggedError(rc.EndpointType, err, rc.secretsForLog()...)
}

// RedactForLog is RedactSecrets with this request's provider credentials, for
// error text the gateway records that is not an error value.
func (rc *RequestContext) RedactForLog(message string) string {
	return RedactSecrets(message, rc.secretsForLog()...)
}

// ProviderSecrets returns a copy of the provider credentials recorded on this
// request so closures that outlive the request context (such as background
// response refreshers) can still redact them from upstream responses.
func (rc *RequestContext) ProviderSecrets() []string {
	return rc.secretsForLog()
}

// CallerSecrets returns a detached copy of this request's provider credentials
// recorded via AddLogSecrets. Safe on a nil receiver.
func (rc *RequestContext) CallerSecrets() []string {
	if rc == nil {
		return nil
	}
	return rc.secretsForLog()
}

// LogSecrets returns a copy of the request-scoped provider credentials recorded
// with AddLogSecrets. Safe to call on a nil receiver.
func (rc *RequestContext) LogSecrets() []string {
	if rc == nil {
		return nil
	}
	return rc.secretsForLog()
}

// RedactForCaller applies caller-facing error redaction using both the
// gateway's configured secrets and this request's provider credentials.
// Safe on a nil receiver.
func (rc *RequestContext) RedactForCaller(message string) string {
	if rc == nil {
		return RedactForCaller(message)
	}
	return RedactForCallerWithSecrets(message, rc.secretsForLog()...)
}

// RedactAPIErrorForCaller returns a copy of err with its message redacted for
// the caller using this request's provider credentials and the gateway's
// configured credentials. Safe on a nil receiver or nil error.
func (rc *RequestContext) RedactAPIErrorForCaller(err *APIError) *APIError {
	if err == nil {
		return nil
	}
	redactedMsg := rc.RedactForCaller(err.Message)
	if redactedMsg == err.Message {
		return err
	}
	cp := *err
	cp.Message = redactedMsg
	return &cp
}

func (rc *RequestContext) secretsForLog() []string {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	if len(rc.logSecrets) == 0 {
		return nil
	}
	return append([]string(nil), rc.logSecrets...)
}

type logSecretBag struct {
	mu      sync.Mutex
	secrets []string
}

func (b *logSecretBag) add(secrets ...string) {
	if b == nil {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, secret := range secrets {
		if len(secret) < minSecretLen {
			continue
		}
		known := false
		for _, s := range b.secrets {
			if s == secret {
				known = true
				break
			}
		}
		if !known {
			b.secrets = append(b.secrets, secret)
		}
	}
}

func (b *logSecretBag) snapshot() []string {
	if b == nil {
		return nil
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if len(b.secrets) == 0 {
		return nil
	}
	return append([]string(nil), b.secrets...)
}

// WithLogSecretBag returns a child context carrying a mutable secret bag so
// callees can record request-scoped secrets that remain available to the caller
// after a RequestContext is released.
func WithLogSecretBag(ctx context.Context) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	bag := &logSecretBag{}
	if existing, ok := ctx.Value(ContextKeyLogSecrets).(*logSecretBag); ok && existing != nil {
		bag.add(existing.snapshot()...)
	}
	return context.WithValue(ctx, ContextKeyLogSecrets, bag)
}

// WithLogSecrets returns a child context carrying extra secrets for
// RedactForContext without mutating any parent bag.
func WithLogSecrets(ctx context.Context, secrets ...string) context.Context {
	ctx = WithLogSecretBag(ctx)
	if bag, ok := ctx.Value(ContextKeyLogSecrets).(*logSecretBag); ok && bag != nil {
		bag.add(secrets...)
	}
	return ctx
}

// AddContextLogSecrets records request-scoped secrets on any RequestContext or
// log secret bag attached to ctx.
func AddContextLogSecrets(ctx context.Context, secrets ...string) {
	if ctx == nil || len(secrets) == 0 {
		return
	}
	if rc := GetRequestContext(ctx); rc != nil {
		rc.AddLogSecrets(secrets...)
	}
	if bag, ok := ctx.Value(ContextKeyLogSecrets).(*logSecretBag); ok && bag != nil {
		bag.add(secrets...)
	}
}

// LogSecretsFromContext returns the request-scoped secrets attached to ctx via
// either RequestContext or WithLogSecrets/WithLogSecretBag.
func LogSecretsFromContext(ctx context.Context) []string {
	if ctx == nil {
		return nil
	}
	var out []string
	if rc := GetRequestContext(ctx); rc != nil {
		out = append(out, rc.LogSecrets()...)
	}
	if bag, ok := ctx.Value(ContextKeyLogSecrets).(*logSecretBag); ok && bag != nil {
		out = append(out, bag.snapshot()...)
	}
	return out
}

// RedactForContext redacts message using global config secrets, any
// request-scoped secrets attached to ctx, and any extra secrets supplied by the
// caller.
func RedactForContext(ctx context.Context, message string, extra ...string) string {
	ctxSecrets := LogSecretsFromContext(ctx)
	if len(ctxSecrets) == 0 {
		return RedactSecrets(message, extra...)
	}
	if len(extra) == 0 {
		return RedactSecrets(message, ctxSecrets...)
	}
	all := make([]string, 0, len(ctxSecrets)+len(extra))
	all = append(all, ctxSecrets...)
	all = append(all, extra...)
	return RedactSecrets(message, all...)
}

type upstreamHeaderObserverKey struct{}

func CopyRateLimitHeaders(h http.Header) http.Header {
	if len(h) == 0 {
		return nil
	}
	var out http.Header
	for k, vals := range h {
		lk := strings.ToLower(k)
		if lk != "retry-after" && !strings.HasPrefix(lk, "x-ratelimit-") && !strings.HasPrefix(lk, "anthropic-ratelimit-") && !strings.HasPrefix(lk, "x-codex-") {
			continue
		}
		if len(vals) == 0 {
			continue
		}
		if out == nil {
			out = make(http.Header)
		}
		out[http.CanonicalHeaderKey(k)] = append([]string(nil), vals...)
	}
	return out
}
func WithUpstreamHeaderObserver(ctx context.Context, fn func(http.Header)) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	if fn == nil {
		return ctx
	}
	return context.WithValue(ctx, upstreamHeaderObserverKey{}, fn)
}
func ObserveUpstreamHeaders(ctx context.Context, h http.Header) {
	if ctx == nil || len(h) == 0 {
		return
	}
	fn, _ := ctx.Value(upstreamHeaderObserverKey{}).(func(http.Header))
	if fn == nil {
		return
	}
	if filtered := CopyRateLimitHeaders(h); len(filtered) > 0 {
		fn(filtered)
	}
}
func (rc *RequestContext) RecordUpstreamHeaders(h http.Header) {
	if rc == nil {
		return
	}
	filtered := CopyRateLimitHeaders(h)
	if len(filtered) == 0 {
		return
	}
	rc.mu.Lock()
	defer rc.mu.Unlock()
	if rc.UpstreamHeaders == nil {
		rc.UpstreamHeaders = make(http.Header)
	}
	for k, vals := range filtered {
		rc.UpstreamHeaders[k] = append([]string(nil), vals...)
	}
}
func (rc *RequestContext) SnapshotUpstreamHeaders() http.Header {
	if rc == nil {
		return nil
	}
	rc.mu.Lock()
	defer rc.mu.Unlock()
	if len(rc.UpstreamHeaders) == 0 {
		return nil
	}
	return rc.UpstreamHeaders.Clone()
}
