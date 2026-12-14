package models

import (
	"context"
	"net/http"
	"sync"
	"time"
)

// GuardrailResult captures a single guardrail check that was triggered.
// Stored on RequestContext by the guardrails plugin for downstream logging.
type GuardrailResult struct {
	Name        string  `json:"name"`
	Score       float64 `json:"score"`
	Threshold   float64 `json:"threshold"`
	Action      string  `json:"action"` // "block", "warn", or "log"
	Message     string  `json:"message"`
	PolicyID    string  `json:"policy_id,omitempty"`
	PolicyName  string  `json:"policy_name,omitempty"`
	PolicyScope string  `json:"policy_scope,omitempty"`
	Mode                  string  `json:"mode,omitempty"`
	Outcome               string  `json:"outcome,omitempty"`
	WouldAction           string  `json:"would_action,omitempty"`
	WorkingInputRewritten bool    `json:"-"`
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
}

// RequestContext carries request state through the plugin pipeline.
// Allocated from a sync.Pool and returned after the request completes.
type RequestContext struct {
	RequestID     string
	TraceID       string
	StartTime     time.Time
	Model         string
	ResolvedModel string
	Provider      string
	Request       *ChatCompletionRequest
	Response      *ChatCompletionResponse
	IsStream      bool
	Metadata      map[string]string
	SessionID     string
	UserID        string
	Flags         RequestFlags
	Timings       map[string]time.Duration
	Errors        []error

	// RequestedModel retains the original routing key across access-group alias resolution.
	RequestedModel string `json:"-"`

	// TranslationDrops holds only the translator's own notes, separate from
	// caller metadata and provider-attempt notes. Retries rebuild the combined
	// notes from this baseline rather than accumulating stale provider drops.
	TranslationDrops []string

	// ChatRoute is the serving attempt's translation route. Cache hits use it
	// to recompute omitted settings for the request being answered.
	ChatRoute ChatRoute

	// GuardrailRequest and GuardrailResponse carry the text of a request and
	// its response, chat-shaped, on the routes that forward the client's own
	// body: native /v1/messages, /v1/responses and native GenAI. There Request
	// is nil, so that the cache key is not built from an empty carrier, and
	// Response holds usage only. Guardrails read these; nothing else does.
	GuardrailRequest  *ChatCompletionRequest
	GuardrailResponse *ChatCompletionResponse

	// SelectedGuardrailRequest is a complete, inspection-only view for selected
	// key policies. It must not replace legacy org/static inspection views or the
	// typed request forwarded to the provider (completions, embeddings, speech).
	SelectedGuardrailRequest *ChatCompletionRequest `json:"-"`
	// SelectedGuardrailResponse holds complete native output without expanding
	// the legacy response used by org/static checks, accounting and observers.
	SelectedGuardrailResponse *ChatCompletionResponse `json:"-"`

	// Inspection is typed, request-local policy evidence, never caller metadata.
	Inspection *InspectionState `json:"-"`

	// GuardrailInspectionOnly marks a Request projection that is not the body
	// forwarded by the selected route (native legacy completions). Keeping Request
	// available to other plugins does not make its remediation wire-backed.
	// Only selected checks use this marker; legacy checks retain their mutable
	// working projection and remediation order.
	GuardrailInspectionOnly bool
	// Unsupported reasons describe route capabilities, never client content.
	// Selected-key checks must not treat token IDs or binary output as empty text.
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

	// RequestHeaders stores the original HTTP request headers for logging.
	RequestHeaders http.Header

	// EndpointType identifies the API endpoint: "chat", "embedding", "image",
	// "speech", "transcription", "rerank", or "decision". Defaults to "chat".
	EndpointType string

	// ServedPriceTable is the price-table name of the provider instance that
	// served the request, set by the server where retries and failover can
	// switch instances; nil when not set. A field, not Metadata, because a
	// caller can write Metadata.
	ServedPriceTable *string

	// Guardrail results — populated by the guardrails plugin with triggered checks.
	GuardrailResults []GuardrailResult

	// GuardrailRedactedValues holds original values replaced by an active
	// input remediator during this request so native wire commits can verify
	// none survive in the serialized bytes. Never logged or echoed; cleared
	// before returning to the pool.
	GuardrailRedactedValues []string `json:"-"`

	// GuardrailSnapshot holds the org guardrail snapshots (config, org checks
	// and key policies, under one revision per org) this request uses. The
	// guardrails plugin sets it on first use so every stage of the request
	// sees the same revision, even if a config reload publishes a newer one
	// meanwhile.
	GuardrailSnapshot any `json:"-"`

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

	// FallbackModel is the fallback model chosen while the provider was
	// resolved, before the pre-plugins ran. The pre-plugins check Model, so
	// Engine.Process applies each plugin's model check to this model as well,
	// right after that plugin's own request check. A model fallback taken
	// after a failed provider call sets it too. Spend is charged to it when
	// set. A field, not Metadata, because a caller can write Metadata.
	FallbackModel string

	// FallbackCandidates are the fallback models, in chain order, that
	// Engine.Process may put in FallbackModel's place when a plugin refuses
	// it. Only a handler that resolves the provider again for the model it
	// finds there sets them.
	FallbackCandidates []string

	// FallbackRefusal is the error a request fails with when no fallback model
	// is admitted: the error the requested model failed to resolve with. The
	// refusal itself names the fallback model, which the caller did not ask for.
	FallbackRefusal error

	// FallbackUnbound is set by Engine.Process when a plugin refused the
	// fallback model chosen before the pre-plugins ran, or the provider
	// resolved for it, and another candidate took its place. The provider
	// resolved for that fallback is then not called directly; the handler
	// resolves and checks a provider again for each fallback it tries.
	FallbackUnbound bool

	// RefusedFallbackProvider is the provider resolved for that fallback when
	// a plugin refused the provider itself. The handler does not call it for
	// any fallback model in the same request.
	RefusedFallbackProvider string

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

	// logSecrets are the provider credentials this request may be served
	// with, removed from any error text the gateway records for it. Written
	// through AddLogSecrets, read through LoggedError and RedactForLog.
	logSecrets []string
}

type RequestFlags struct {
	CacheHit           bool
	GuardrailTriggered bool
	GuardrailMonitored bool // monitor-only matches appear in logs, never in response headers
	// Native input commits require a complete view when a synchronous
	// remediator applies. Selected-policy edits stay on a private copy.
	InputRemediationRequired    bool `json:"-"`
	InputRemediationUnavailable bool `json:"-"`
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
	// NoSpend marks a call that cannot spend, such as a delete. Budget and
	// credit limits do not refuse it: a key out of budget can still clean up.
	NoSpend bool

	// UpstreamOverride is set before dispatch, where a routing, conditional
	// or failover-target model_override (or a fallback candidate's upstream
	// name) is put on the request. A scheduled job's key scope accepts the
	// rewritten name only while it is still the one sent, and only for the
	// key's grant of the logical model it serves.
	UpstreamOverride UpstreamOverride

	// ModelMapLookup is set by the handler's own resolution when the model
	// has routing targets but none could be picked, and the request was
	// resolved to the model map's provider for it instead. Callers cannot
	// set it.
	ModelMapLookup bool

	// AccessGroupModel is the model the chat handler checked against the
	// key's model access groups, before complexity routing can change
	// rc.Model. A scheduled job's dispatch checks the same model against the
	// key's groups as they are then. Callers cannot set it.
	AccessGroupModel string

	// FallbackAccessGroupModel is the logical model of a selected model fallback.
	// Before dispatch, a scheduled job checks it against the key's current
	// groups in addition to AccessGroupModel. Callers cannot set it.
	FallbackAccessGroupModel string
}

// UpstreamOverride pairs the upstream model name sent with the logical model
// it serves. The zero value records no override.
type UpstreamOverride struct {
	Logical  string
	Upstream string
}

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

// Release returns the RequestContext to the pool after resetting it.
func (rc *RequestContext) Release() {
	rc.RequestID = ""
	rc.TraceID = ""
	rc.StartTime = time.Time{}
	rc.Model = ""
	rc.ResolvedModel = ""
	rc.RequestedModel = ""
	rc.Provider = ""
	rc.ServedBy = nil
	rc.Request = nil
	rc.Response = nil
	rc.GuardrailRequest = nil
	rc.GuardrailResponse = nil
	rc.SelectedGuardrailRequest = nil
	rc.SelectedGuardrailResponse = nil
	rc.Inspection = nil
	rc.GuardrailInspectionOnly = false
	rc.GuardrailInputUnsupported = ""
	rc.GuardrailOutputUnsupported = ""
	rc.IsStream = false
	rc.SessionID = ""
	rc.UserID = ""
	rc.Flags = RequestFlags{}
	rc.EndpointType = ""
	rc.ServedPriceTable = nil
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
	rc.OrgModelMap = nil
	rc.OrgModelFallbacks = nil
	rc.FallbackModel = ""
	rc.FallbackCandidates = nil
	rc.FallbackRefusal = nil
	rc.FallbackUnbound = false
	rc.RefusedFallbackProvider = ""
	rc.GuardrailResults = rc.GuardrailResults[:0]
	clear(rc.GuardrailRedactedValues)
	rc.GuardrailRedactedValues = rc.GuardrailRedactedValues[:0]
	rc.GuardrailSnapshot = nil
	rc.RequestHeaders = nil
	rc.TranslationDrops = nil
	rc.ChatRoute = ""
	rc.CustomMetadataKeys = rc.CustomMetadataKeys[:0]
	rc.CallerExtras = nil
	rc.CallerExtrasDropped = 0
	// Clear before truncating, so a pooled context holds no credential.
	clear(rc.logSecrets)
	rc.logSecrets = rc.logSecrets[:0]

	// Reuse maps by clearing them (keeps allocated memory).
	for k := range rc.Metadata {
		delete(rc.Metadata, k)
	}
	for k := range rc.Timings {
		delete(rc.Timings, k)
	}
	rc.Errors = rc.Errors[:0]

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
	}
}

// AddError appends a non-fatal error.
func (rc *RequestContext) AddError(err error) {
	rc.Errors = append(rc.Errors, err)
}

// RecordTiming records a named duration. Thread-safe for parallel post-plugins.
func (rc *RequestContext) RecordTiming(name string, d time.Duration) {
	rc.mu.Lock()
	rc.Timings[name] = d
	rc.mu.Unlock()
}

// SetMetadata sets a metadata key. Thread-safe for parallel post-plugins.
func (rc *RequestContext) SetMetadata(key, value string) {
	rc.mu.Lock()
	rc.Metadata[key] = value
	rc.mu.Unlock()
}

// AddLogSecrets records provider credentials this request may be served with,
// so that LoggedError and RedactForLog remove them from what is recorded.
// Values too short to match safely, and repeats, are skipped. Handlers call it
// when they resolve the org's provider config, before the pipeline runs.
func (rc *RequestContext) AddLogSecrets(secrets ...string) {
	rc.mu.Lock()
	defer rc.mu.Unlock()
	for _, secret := range secrets {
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

// LogSecrets returns a copy of the request-scoped provider credentials recorded
// with AddLogSecrets. Safe to call on a nil receiver.
func (rc *RequestContext) LogSecrets() []string {
	if rc == nil {
		return nil
	}
	return rc.secretsForLog()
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

// Context key types for storing request-scoped values.
type contextKey int

const (
	ContextKeyRequestID contextKey = iota
	ContextKeyTraceID
	ContextKeyRequestContext
	ContextKeyLogSecrets
)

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
