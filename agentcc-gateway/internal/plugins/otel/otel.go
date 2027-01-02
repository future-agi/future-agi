package otel

import (
	"context"
	"hash/fnv"
	"log/slog"
	"os"
	"strconv"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	otelpkg "github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Plugin is a pipeline plugin that creates OTel-compatible trace spans and records metrics.
type Plugin struct {
	exporter    otelpkg.SpanExporter
	metrics     *otelpkg.Metrics
	sampleRate  float64
	enabled     bool
	serviceName string
	attributes  map[string]string

	// Body capture: off unless configured, and redacted through the same
	// per-org privacy config the request log uses.
	includeBodies bool
	// tracePropagation honours an inbound W3C traceparent (see config).
	tracePropagation bool
	// metadataAttributes flattens caller metadata into its own attributes.
	metadataAttributes bool
	// captureHeaders is the compiled request-header allowlist; nil captures none.
	captureHeaders *headerMatcher
	// bodyAttributes exports the body's unknown top-level fields.
	bodyAttributes bool
	redactor       *privacy.Redactor
	tenantStore    *tenant.Store
	// refusals caps the spans exported for requests refused before tracing
	// (refusal_spans_per_second); nil exports every sampled refusal.
	refusals *refusalLimiter

	// spans stores in-flight spans keyed by request ID.
	spans sync.Map
}

// New creates an OTel plugin from config.
func New(cfg config.OTelConfig) *Plugin {
	var exp otelpkg.SpanExporter
	switch strings.ToLower(cfg.Exporter) {
	case "stdout", "":
		exp = otelpkg.NewStdoutExporter(os.Stdout)
	case "otlp":
		otlp, err := otelpkg.NewOTLPExporter(otelpkg.OTLPOptions{
			Endpoint:      cfg.Endpoint,
			ServiceName:   cfg.ServiceName,
			Resource:      cfg.Attributes,
			Headers:       cfg.Headers,
			FlushInterval: cfg.FlushInterval,
		})
		if err != nil {
			// Config.Validate rejects a bad endpoint at startup, so reaching
			// here means the gateway would otherwise trace into a void.
			slog.Error("otlp exporter unavailable, falling back to stdout",
				"error", err, "endpoint", cfg.Endpoint)
			exp = otelpkg.NewStdoutExporter(os.Stdout)
			break
		}
		slog.Info("otlp trace export enabled",
			"endpoint", cfg.Endpoint, "headers", len(cfg.Headers))
		exp = otlp
	default:
		slog.Warn("unknown otel exporter, falling back to stdout", "exporter", cfg.Exporter)
		exp = otelpkg.NewStdoutExporter(os.Stdout)
	}

	sampleRate := cfg.SampleRate
	if sampleRate <= 0 {
		sampleRate = 1.0
	}

	serviceName := cfg.ServiceName
	if serviceName == "" {
		serviceName = "agentcc-gateway"
	}

	if cfg.Enabled && cfg.IncludeBodies {
		slog.Warn("otel body capture is enabled: prompts and completions go to the collector; opted-in MCP full-content capture exports tool inputs and outputs to the organization's collector. It masks secret-named fields and recognized Bearer, sk-, AIza, AKIA/ASIA and JWT formats. Prefix-less Future AGI keys can remain in other text; other sensitive content may still be exported")
	}
	if cfg.Enabled && len(cfg.CaptureHeaders) > 0 {
		slog.Warn("otel request-header capture is enabled — matching headers will be sent to the trace collector",
			"patterns", cfg.CaptureHeaders)
	}

	return &Plugin{
		exporter:         exp,
		metrics:          &otelpkg.Metrics{},
		sampleRate:       sampleRate,
		enabled:          cfg.Enabled,
		serviceName:      serviceName,
		attributes:       cfg.Attributes,
		includeBodies:    cfg.Enabled && cfg.IncludeBodies,
		tracePropagation: cfg.TracePropagation,
		// Unset means on — the flattened copies are additive.
		metadataAttributes: cfg.MetadataAttributes == nil || *cfg.MetadataAttributes,
		bodyAttributes:     cfg.BodyAttributes == nil || *cfg.BodyAttributes,
		captureHeaders:     newHeaderMatcher(cfg.CaptureHeaders),
		refusals:           newRefusalLimiter(cfg.RefusalSpansPerSecond),
	}
}

// SetRedactor sets the gateway-wide redactor, used when an org has no privacy
// config of its own.
func (p *Plugin) SetRedactor(r *privacy.Redactor) { p.redactor = r }

// SetTenantStore supplies per-org privacy configuration.
func (p *Plugin) SetTenantStore(s *tenant.Store) { p.tenantStore = s }

// NewWithExporter creates a plugin with a specific exporter (for testing).
func NewWithExporter(exp otelpkg.SpanExporter, sampleRate float64, enabled bool) *Plugin {
	return &Plugin{
		exporter:           exp,
		metrics:            &otelpkg.Metrics{},
		sampleRate:         sampleRate,
		enabled:            enabled,
		serviceName:        "agentcc-gateway",
		metadataAttributes: true,
		bodyAttributes:     true,
	}
}

func (p *Plugin) Name() string { return "otel" }

// Priority places tracing after ipacl (10), auth (20), rbac (30) and quota
// (33), and before cache (37), so nothing an unauthorized caller sent is
// captured. Those early refusals still get a span, built in the response
// hook (refusedBeforeTrace). Later refusals and cache hits get the full span.
func (p *Plugin) Priority() int        { return 34 }
func (p *Plugin) IsPostParallel() bool { return true } // Span export, safe to parallelize.

// Metrics returns the plugin's metrics counters.
func (p *Plugin) Metrics() *otelpkg.Metrics {
	return p.metrics
}

// ProcessRequest creates a trace span and stores it for the request.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled {
		return pipeline.ResultContinue()
	}

	if !p.shouldSample(rc.RequestID) {
		return pipeline.ResultContinue()
	}

	span := p.startSpan(ctx, rc, false)

	if rc.Request != nil && rc.Request.MaxTokens != nil {
		span.SetAttribute("gen_ai.request.max_tokens", *rc.Request.MaxTokens)
	}

	// Retain owned, uncapped dimension inputs in case the fallback content
	// policy changes before export. Truncated JSON cannot be safely re-filtered.
	dimensions := p.captureDimensions(rc)
	contentMode := p.contentMode(rc)
	p.attachDimensions(span, dimensions, contentMode)

	p.spans.Store(rc.RequestID, &pendingSpan{span: span, dimensions: dimensions, contentMode: contentMode})
	return pipeline.ResultContinue()
}

// startSpan creates the request's SERVER span with the attributes known
// before the pipeline runs. refused marks a request refused before tracing
// ran (refusedBeforeTrace): its caller may not be authenticated, so the span
// keeps nothing the caller sent beyond the model name, and it starts when
// the request did.
func (p *Plugin) startSpan(ctx context.Context, rc *models.RequestContext, refused bool) *otelpkg.Span {
	kind, operation := classifyEndpoint(rc.EndpointType)
	span := otelpkg.NewSpan(spanName(operation, rc.Model), p.serviceName)
	span.Kind = otelpkg.KindServer

	// Use request's TraceID if set, otherwise keep the generated one.
	if rc.TraceID != "" {
		span.TraceID = rc.TraceID
	}

	// Nest under the caller's span rather than starting a second root.
	if p.tracePropagation {
		if traceID, parentID, ok := parseTraceparent(rc.RequestHeaders.Get("traceparent")); ok {
			// agentcc.trace_id is normally derived from span.TraceID and is what
			// joins a span to its request-log row, so pin the gateway's own id
			// before the caller's overwrites it.
			if rc.TraceID != "" {
				span.SetAttribute("agentcc.trace_id", rc.TraceID)
			}
			span.TraceID = traceID
			span.ParentID = parentID
		}
	}

	// Classification. Without span.kind the platform files every span as
	// UNKNOWN, so this is not optional.
	span.SetAttribute("gen_ai.span.kind", kind)
	span.SetAttribute("gen_ai.operation.name", operation)

	span.SetAttribute("gen_ai.request.model", rc.Model)
	span.SetAttribute("agentcc.request_id", rc.RequestID)
	span.SetAttribute("agentcc.is_stream", rc.IsStream)
	attachHTTPRequest(ctx, span)
	if refused {
		if !rc.StartTime.IsZero() {
			span.StartTime = rc.StartTime
		}
		for k, v := range p.attributes {
			span.SetAttribute("resource."+k, v)
		}
		return span
	}

	if rc.UserID != "" {
		span.SetAttribute("user.id", rc.UserID)
	}
	if rc.SessionID != "" {
		span.SetAttribute("session.id", rc.SessionID)
	}

	// Add resource attributes from config.
	for k, v := range p.attributes {
		span.SetAttribute("resource."+k, v)
	}
	return span
}

// ProcessResponse populates the span with response data, exports it, and records metrics.
func (p *Plugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled {
		return pipeline.ResultContinue()
	}

	// Always count requests in metrics.
	p.metrics.RequestCount.Add(1)

	// Load span (may not exist if not sampled).
	var span *otelpkg.Span
	// refusedBeforeTrace: a plugin ahead of this one (IP ACL, auth, RBAC)
	// refused the request, so ProcessRequest never ran. The request still
	// gets its SERVER span with the refusal's status, but nothing the caller
	// sent beyond the model name: it may not even be authenticated.
	refusedBeforeTrace := false
	// Resolve once for every image-bearing writer in this export. Do not set
	// rc.Privacy: parallel observers share the request context read-only.
	contentMode := p.contentMode(rc)
	if raw, ok := p.spans.LoadAndDelete(rc.RequestID); ok {
		pending := raw.(*pendingSpan)
		span = pending.span
		if contentMode != pending.contentMode {
			p.attachDimensions(span, pending.dimensions, contentMode)
		}
	} else if p.refusedBeforeTrace(rc) && p.refusals.Allow() {
		span = p.startSpan(ctx, rc, true)
		refusedBeforeTrace = true
	} else {
		// Not sampled — still record metrics.
		p.recordMetrics(rc)
		return pipeline.ResultContinue()
	}

	// Provider / resolved model. gen_ai.system is an accepted alias for the
	// provider, so it must name the upstream, not this gateway — the gateway's
	// own identity is the resource service.name.
	if rc.Provider != "" {
		span.SetAttribute("gen_ai.provider.name", rc.Provider)
		span.SetAttribute("gen_ai.system", rc.Provider)
	}
	if rc.ResolvedModel != "" {
		span.SetAttribute("gen_ai.response.model", rc.ResolvedModel)
	}

	// Token usage.
	if usage := rc.UsageForAccounting(); usage != nil {
		span.SetAttribute("gen_ai.usage.input_tokens", usage.PromptTokens)
		span.SetAttribute("gen_ai.usage.output_tokens", usage.CompletionTokens)
		span.SetAttribute("gen_ai.usage.total_tokens", usage.PromptTokens+usage.CompletionTokens)
		if usage.PromptDetails.CachedTokens > 0 {
			span.SetAttribute("gen_ai.usage.cached_tokens", usage.PromptDetails.CachedTokens)
		}
		if usage.CompletionDetails.ReasoningTokens > 0 {
			span.SetAttribute("gen_ai.usage.reasoning_tokens", usage.CompletionDetails.ReasoningTokens)
		}
		p.metrics.InputTokens.Add(int64(usage.PromptTokens))
		p.metrics.OutputTokens.Add(int64(usage.CompletionTokens))
	}

	// Cache status from metadata.
	cacheHit := rc.Flags.CacheHit
	cacheStatus, hasCacheStatus := rc.Metadata["cache_status"]
	if hasCacheStatus {
		span.SetAttribute("agentcc.cache_status", cacheStatus)
		if strings.HasPrefix(cacheStatus, "hit") {
			cacheHit = true
			p.metrics.CacheHits.Add(1)
		} else if cacheStatus == "miss" {
			p.metrics.CacheMisses.Add(1)
		}
	}
	// Every span says whether the gateway's cache served it, so a trace
	// backend can filter hits without summing counters.
	span.SetAttribute("agentcc.cache_hit", cacheHit)
	if cacheHit {
		if t := cacheType(cacheStatus); t != "" {
			span.SetAttribute("agentcc.cache_type", t)
		}
		if sim, err := strconv.ParseFloat(rc.Metadata["cache_similarity"], 64); err == nil {
			span.SetAttribute("agentcc.cache_similarity", sim)
		}
	}

	// Only exact hits always skip pricing. Prefer recorded costs for other
	// hits and use zero when there is no cost to report for a cache hit.
	if rc.Metadata["cache_status"] == "hit_exact" || (cacheHit && rc.Metadata["cost"] == "") {
		span.SetAttribute("gen_ai.cost.total", 0.0)
	} else if costStr, ok := rc.Metadata["cost"]; ok {
		if cost, err := strconv.ParseFloat(costStr, 64); err == nil {
			// Honoured ahead of the platform's own token-based estimate, which
			// cannot price Azure deployment names correctly.
			span.SetAttribute("gen_ai.cost.total", cost)
		}
	}

	// TTFT from timings (a stream's, server/stream_ttft.go), in milliseconds
	// with no unit marker: the platform reads the attribute as milliseconds,
	// as the tracing SDKs send it. Seconds with a unit marker wait for a
	// reader that converts on the marker. Not set for a request with no
	// first token.
	if ttft, ok := rc.Timings["ttft"]; ok {
		span.SetAttribute("gen_ai.server.time_to_first_token", float64(ttft.Microseconds())/1000)
	}

	// Total duration, in seconds per the convention.
	span.SetAttribute("gen_ai.client.operation.duration", rc.Elapsed().Seconds())

	// Guardrail status.
	if rc.Flags.GuardrailTriggered {
		span.SetAttribute("agentcc.guardrail_triggered", true)
	}

	// Budget remaining from metadata.
	if br, ok := rc.Metadata["budget_remaining"]; ok {
		if remaining, err := strconv.ParseFloat(br, 64); err == nil {
			span.SetAttribute("agentcc.budget_remaining", remaining)
		}
	}

	// Errors. A request refused before tracing exports the refusal's code,
	// as a key-gate refusal does (ObserveGateRefusal): its caller may not be
	// authenticated. Any other failure exports its redacted message.
	if len(rc.Errors) > 0 {
		var errMsg string
		if refusedBeforeTrace {
			errMsg = refusalMessage(rc.Errors[len(rc.Errors)-1])
		} else {
			errMsg = privacy.RedactCredentials(spanError(rc), func(string) string { return "[REDACTED]" })
			if redactor := p.redactorFor(rc); redactor != nil && redactor.ShouldRedact() {
				errMsg = redact(errMsg, redactor, privacyMode(rc))
			}
		}
		span.SetAttribute("error.message", errMsg)
		p.metrics.ErrorCount.Add(1)
	}

	// HTTP status the gateway answered with, as the request log records it
	// (models.ResponseStatus), and the span status it implies.
	setServerStatus(span, responseStatus(rc), len(rc.Errors) > 0)

	// Warn and log actions set GuardrailTriggered but refuse nothing, so a
	// cache hit they flag keeps its caller attributes.
	guardrailRefused := rc.Flags.GuardrailRefused && rc.Flags.ShortCircuited
	if refusedBeforeTrace {
		// Nothing caller-supplied was attached; attach none now.
	} else if guardrailRefused {
		// Pre-stage guardrails run after ProcessRequest; remove caller-supplied
		// attributes attached earlier so refused spans omit request input.
		scrubCallerAttributes(span)
	} else {
		// Dimensions for non-chat endpoints. Unlike bodies these are small and
		// carry no user content beyond what the request already declares, so they
		// are not gated on include_bodies.
		p.attachEndpointAttributes(span, rc, contentMode)

		if p.includeBodies && !models.BundleZDR(rc) && !rc.Privacy.LogStorageDisabled() {
			p.attachBodies(span, rc, contentMode)
		}
	}

	// Each structured writer masks before its cap. Never reinterpret flattened
	// text attributes as JSON here: quoted image examples are ordinary text.
	span.End()

	// The request's SERVER span, then a CLIENT child per upstream attempt.
	_, operation := classifyEndpoint(rc.EndpointType)
	spans := append([]*otelpkg.Span{span}, attemptSpans(span, operation, rc.AttemptsSnapshot())...)
	if err := p.exporter.Export(spans); err != nil {
		slog.Warn("otel export error", "error", err, "request_id", rc.RequestID)
	}

	return pipeline.ResultContinue()
}

// refusedBeforeTrace reports whether a sampled request was refused by a
// pre-plugin that runs ahead of this one, so ProcessRequest never ran for it.
// The engine records pre_otel once ProcessRequest returns; its absence on a
// short-circuited, failed request means the pipeline stopped before tracing.
func (p *Plugin) refusedBeforeTrace(rc *models.RequestContext) bool {
	if !rc.Flags.ShortCircuited || len(rc.Errors) == 0 || !p.shouldSample(rc.RequestID) {
		return false
	}
	_, reached := rc.Timings["pre_"+p.Name()]
	return !reached
}

// scrubCallerAttributes removes caller-supplied metadata, extra body fields,
// and captured request headers from a span before export.
func scrubCallerAttributes(span *otelpkg.Span) {
	for k := range span.Attributes {
		if k == "metadata" ||
			k == metadataDroppedAttr ||
			k == bodyDroppedAttr ||
			strings.HasPrefix(k, metadataAttrPrefix) ||
			strings.HasPrefix(k, bodyAttrPrefix) ||
			strings.HasPrefix(k, headerAttrPrefix) {
			delete(span.Attributes, k)
		}
	}
}

// spanError is the error text a span carries. A decision's is its code and
// status, as in the request log: a vendor's error text can quote the
// decision's content back.
func spanError(rc *models.RequestContext) string {
	return models.LoggedError(rc.EndpointType, rc.Errors[0])
}

// endpointKinds maps the gateway's endpoint types onto the platform's span
// kinds. Anything unlisted is a model call, which is what the gateway mostly
// proxies; only retrieval-shaped, embedding and decision endpoints differ. A
// decision model judges its input, so its span is an evaluator's.
var endpointKinds = map[string]struct{ kind, operation string }{
	"embedding":     {"embedding", "embeddings"},
	"genai_embed":   {"embedding", "embeddings"},
	"rerank":        {"reranker", "rerank"},
	"search":        {"retriever", "search"},
	"vector_stores": {"retriever", "search"},
	"completion":    {"llm", "text_completion"},
	"decision":      {"evaluator", "decision"},
}

// classifyEndpoint returns the span kind and operation name for an endpoint
// type. Both are required: span kind is how the platform files the span, and
// without it every gateway span is filed as UNKNOWN.
func classifyEndpoint(endpointType string) (kind, operation string) {
	if e, ok := endpointKinds[endpointType]; ok {
		return e.kind, e.operation
	}
	switch endpointType {
	case "", "chat", "responses", "assistants", "anthropic_messages", "genai_generate", "genai_stream":
		return "llm", "chat"
	default:
		// Image, speech, transcription, translation, OCR, video: still model
		// calls, distinguished by operation rather than kind.
		return "llm", endpointType
	}
}

// recordMetrics records metrics for non-sampled requests.
func (p *Plugin) recordMetrics(rc *models.RequestContext) {
	if usage := rc.UsageForAccounting(); usage != nil {
		p.metrics.InputTokens.Add(int64(usage.PromptTokens))
		p.metrics.OutputTokens.Add(int64(usage.CompletionTokens))
	}
	if cacheStatus, ok := rc.Metadata["cache_status"]; ok {
		if strings.HasPrefix(cacheStatus, "hit") {
			p.metrics.CacheHits.Add(1)
		} else if cacheStatus == "miss" {
			p.metrics.CacheMisses.Add(1)
		}
	}
	if len(rc.Errors) > 0 {
		p.metrics.ErrorCount.Add(1)
	}
}

// Close shuts down the exporter.
func (p *Plugin) Close() {
	if p.exporter != nil {
		_ = p.exporter.Shutdown()
	}
}

// shouldSample uses a deterministic hash of request ID for sampling.
func (p *Plugin) shouldSample(requestID string) bool {
	if p.sampleRate >= 1.0 {
		return true
	}
	if p.sampleRate <= 0.0 {
		return false
	}
	h := fnv.New32a()
	_, _ = h.Write([]byte(requestID))
	return float64(h.Sum32()%10000)/10000.0 < p.sampleRate
}

// parseTraceparent extracts the trace id and span id from a W3C `traceparent`
// header, per https://www.w3.org/TR/trace-context/.
//
//	00-<32 hex trace id>-<16 hex span id>-<2 hex flags>
//
// It reports ok only for a sampled (flags bit 0 set) version-00 header with
// non-zero ids. An unsampled caller never exports the span it names, so
// parenting to it would leave a permanently dangling reference.
func parseTraceparent(h string) (traceID, parentID string, ok bool) {
	parts := strings.Split(strings.TrimSpace(h), "-")
	if len(parts) != 4 {
		return "", "", false
	}
	version, tid, sid, flags := parts[0], parts[1], parts[2], parts[3]

	// Only version 00 is defined. "ff" is explicitly invalid.
	if version != "00" {
		return "", "", false
	}
	if !isHex(tid, 32) || !isHex(sid, 16) {
		return "", "", false
	}
	if strings.Trim(tid, "0") == "" || strings.Trim(sid, "0") == "" {
		return "", "", false
	}
	if !isHex(flags, 2) {
		return "", "", false
	}
	f, err := strconv.ParseUint(flags, 16, 8)
	if err != nil || f&0x01 == 0 {
		return "", "", false
	}
	return tid, sid, true
}

func isHex(s string, n int) bool {
	if len(s) != n {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

// Dropped returns the cumulative count of spans dropped by the underlying exporter.
func (p *Plugin) Dropped() int64 {
	if p == nil || p.exporter == nil {
		return 0
	}
	if d, ok := p.exporter.(interface{ Dropped() int64 }); ok {
		return d.Dropped()
	}
	return 0
}
