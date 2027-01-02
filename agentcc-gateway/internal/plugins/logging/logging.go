package logging

import (
	"context"
	"encoding/json"
	"log/slog"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/payloads"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Plugin is a post-response pipeline plugin that asynchronously logs trace records.
type Plugin struct {
	emitter     *TraceEmitter
	flusher     *LogFlusher
	authoring   *AuthoringOutbox
	cfg         config.RequestLoggingConfig
	redactor    *privacy.Redactor
	tenantStore *tenant.Store
}

// New creates a new logging plugin.
func New(cfg config.RequestLoggingConfig, tenantStore *tenant.Store) *Plugin {
	p := &Plugin{
		cfg:         cfg,
		tenantStore: tenantStore,
	}
	if cfg.Enabled {
		p.emitter = NewTraceEmitter(cfg)
		if cfg.IncludeBodies {
			slog.Warn("request body logging is enabled — request and response content will appear in logs")
		}
	}
	return p
}

func (p *Plugin) SetFlusher(f *LogFlusher) {
	p.flusher = f
}

func (p *Plugin) SetAuthoringOutbox(o *AuthoringOutbox) { p.authoring = o }

func (p *Plugin) IsAccessGate() bool { return true }

func (p *Plugin) SetRedactor(r *privacy.Redactor) {
	p.redactor = r
}

func (p *Plugin) Name() string         { return "logging" }
func (p *Plugin) Priority() int        { return 900 }
func (p *Plugin) IsPostParallel() bool { return true } // Read-only observer, safe to parallelize.

// ProcessRequest is a no-op for the logging plugin.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if isAuthoring(rc) {
		if p.authoring == nil || p.authoring.Ready(ctx) != nil {
			return pipeline.ResultError(models.ErrServiceUnavailable("Authoring usage meter is unavailable"))
		}
	}
	return pipeline.ResultContinue()
}

// guardrailWarningsMetadata is the gateway-owned metadata key the guardrail
// plugin joins its warn-action messages into ("<name>: <message>; ...",
// guardrails/plugin.go applyMetadata). The messages can name tools, quote
// matched content or carry a judge's reading of the prompt, so content mode
// none drops the key with the results' messages.
const guardrailWarningsMetadata = "guardrail_warnings"

// ProcessResponse builds a trace record from the request context and emits it asynchronously.
func (p *Plugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if isAuthoring(rc) {
		if usage := rc.UsageForAccounting(); p.authoring != nil && usage != nil && !rc.Flags.CacheHit {
			// Construct only accounting fields: never serialize guest content or metadata.
			rec := TraceRecord{RequestID: rc.RequestID, Timestamp: rc.StartTime,
				AuthKeyID: rc.Metadata["auth_key_id"], Model: rc.Model,
				ResolvedModel: rc.ResolvedModel, Provider: rc.Provider,
				PromptTokens:       usage.PromptTokens,
				CompletionTokens:   usage.CompletionTokens,
				CachedPromptTokens: usage.CachedTokens(),
				TotalTokens:        usage.TotalTokens}
			if err := p.authoring.Put(rec); err != nil {
				return pipeline.ResultError(models.ErrServiceUnavailable("Authoring usage could not be persisted"))
			}
		}
		return pipeline.ResultContinue()
	}
	if !p.cfg.Enabled || p.emitter == nil {
		return pipeline.ResultContinue()
	}

	// A request without a model is logged only on an API whose requests may
	// name none (loggedWithoutModel); any other (a health check that somehow
	// enters the pipeline) is not.
	if rc.Model == "" && rc.Request == nil && !loggedWithoutModel(rc.EndpointType) {
		return pipeline.ResultContinue()
	}

	// Internal service keys stay out of the request log: Django bills their
	// callers at the activity level, and ingesting them would also emit
	// gateway usage events for the same calls.
	if rc.Metadata["key_type"] == "internal" {
		return pipeline.ResultContinue()
	}

	record := buildRecord(rc, p.cfg)
	zdrOff := p.logStorageDisabled(rc)
	content := p.contentMode(rc)
	if zdrOff {
		// Gateway Log Storage OFF (ZDR passthrough): never emit local traces or
		// ship request/response bodies, headers, error text, guardrail quotes,
		// or custom metadata. Only minimal body-free accounting metadata is
		// flushed so Django can continue metering GATEWAY_REQUEST usage while
		// persisting zero request-log rows.
		content = models.ContentModeNone
	}
	// A request refused while the gateway chose its provider (or when Gateway
	// Log Storage is OFF) carries no request or response body, whatever the mode.
	includeBodies := !zdrOff && content == models.ContentModeFull && !rc.Flags.RouteRefused
	if rc.Flags.RouteRefused || zdrOff {
		record.RequestBody, record.ResponseBody = nil, nil
		record.RequestBodyJSON, record.ResponseBodyJSON = nil, nil
		record.RequestHeaders = nil
	}
	if zdrOff {
		if record.Metadata == nil {
			record.Metadata = map[string]string{}
		}
		record.Metadata["gateway_log_storage_mode"] = "off"
	}

	// An empty key_log_content only says the key sets no content mode. The
	// early key peek copies it on every endpoint and only the chat step 5
	// removes it, so it is dropped from the record's own metadata copy.
	if v, ok := record.Metadata[privacy.KeyLogContentRequestMetadata]; ok && v == "" {
		delete(record.Metadata, privacy.KeyLogContentRequestMetadata)
	}

	// Only full keeps bodies, so only full has anything to redact.
	if includeBodies {
		p.redact(&record, rc)
	}
	// none keeps no error text, in the trace line either (the webhook entry
	// drops it in buildLogEntry), and no guardrail messages, which can name
	// tools or quote matched content: neither in the results nor in the
	// warnings joined into metadata. The record owns its results' copy and
	// its metadata map, which nothing else reads until Emit below.
	if content == models.ContentModeNone {
		record.ErrorMessage = ""
		for i := range record.GuardrailResults {
			record.GuardrailResults[i].Message = ""
		}
		delete(record.Metadata, guardrailWarningsMetadata)
	}

	if !zdrOff {
		p.emitter.Emit(record)
	}

	if p.flusher != nil {
		row := p.flusher.requestRow(record, rc, LogEntryOptions{IncludeBodies: includeBodies, ContentMode: content})
		if take := models.LogRowTaker(ctx); take != nil && len(rc.Errors) > 0 && models.NotDispatched(ctx) {
			take(row)
		} else {
			row.Send()
		}
	}

	return pipeline.ResultContinue()
}

// loggedWithoutModel reports whether endpoint is an API whose requests are
// logged though they may name no model: the Assistants, Vector Stores and
// Files APIs, which the gateway passes through (a list, a retrieval, a
// vector store or a file names none). Each request on them has a request
// log entry, as on the model endpoints.
func loggedWithoutModel(endpoint string) bool {
	switch endpoint {
	case "assistants", "vector_stores", "files", "inspection_admission":
		return true
	}
	return false
}

// contentMode is the request's content mode: the one the
// chat pipeline resolved at step 5, else, for an endpoint that has no step 5,
// the one the same sources give now, with the key's log_content as the auth
// plugin copied it. The fallback reads the org's stored config, not a rollout
// candidate (step 4 does not run either); a candidate shares stable's privacy
// (tenant.buildCandidate replaces only routing and managed_models), so the
// mode is the same, and TestRolloutCandidateSharesContentMode pins it.
func (p *Plugin) contentMode(rc *models.RequestContext) models.ContentMode {
	if rc.Privacy.ContentMode != "" {
		return rc.Privacy.ContentMode
	}
	src := privacy.ContentModeSources{
		Key:     rc.Metadata[privacy.KeyLogContentRequestMetadata],
		Request: privacy.RequestContentMode(rc.RequestHeaders),
		Default: privacy.DefaultContentMode(),
	}
	if p.tenantStore != nil {
		orgID := rc.Metadata["org_id"]
		if orgID == "" {
			orgID = rc.Metadata[tenant.MetadataKeyOrgID]
		}
		if orgID != "" {
			src.Org = p.tenantStore.Get(orgID).ContentMode()
		}
	}
	return privacy.ResolveContentMode(src).ContentMode
}

// logStorageDisabled reports whether the request's organization has Gateway Log
// Storage set to OFF (ZDR passthrough), or the request itself enforces ZDR
// content-free logging (e.g., all ZDR model-bundle requests).
func (p *Plugin) logStorageDisabled(rc *models.RequestContext) bool {
	if rc == nil {
		return false
	}
	if rc.Privacy.LogStorageDisabled() || models.BundleZDR(rc) {
		return true
	}
	if p.tenantStore == nil {
		return false
	}
	orgID := rc.Metadata["org_id"]
	if orgID == "" {
		orgID = rc.Metadata[tenant.MetadataKeyOrgID]
	}
	if orgID == "" {
		return false
	}
	return p.tenantStore.Get(orgID).LogStorageDisabled()
}

// redact applies privacy redaction to the record's bodies: the org's redactor
// (with its own patterns) takes priority over the global one. The flag goes
// on the record, not on rc: this runs inside the parallel post-plugin window
// where rc is read-only, and the record is already a copy.
func (p *Plugin) redact(record *TraceRecord, rc *models.RequestContext) {
	// Determine effective privacy mode: per-org > per-key > global.
	// Fix key mismatch: handler sets "org_privacy_mode", read both keys.
	mode := rc.Metadata["privacy_mode"]
	if orgMode := rc.Metadata["org_privacy_mode"]; orgMode != "" {
		mode = orgMode
	}
	r := p.tenantStore.Redactor(rc.Metadata[tenant.MetadataKeyOrgID])
	if r == nil || !r.ShouldRedact() {
		r = p.redactor
	}
	if r == nil || !r.ShouldRedact() {
		return
	}
	if record.RequestBody == nil && record.ResponseBody == nil && len(record.RequestBodyJSON) == 0 && len(record.ResponseBodyJSON) == 0 {
		return
	}

	if rc.EndpointType == "decision" {
		// Preserve decisions' existing endpoint-specific summary policy.
		record.RequestBodyJSON, record.ResponseBodyJSON = payloads.ForEndpoint(rc)
	} else {
		// The chat redactor cannot safely walk arbitrary endpoint JSON: content
		// may be escaped text, token IDs, object keys or encoded media. Until an
		// endpoint has a structured redactor, suppress its whole body under
		// either full or pattern masking rather than leaking unrecognized data.
		// Keep a valid JSON indication for the request-detail UI, and leave the
		// record's model, status, usage and other request metadata intact.
		if len(record.RequestBodyJSON) > 0 {
			record.RequestBodyJSON = json.RawMessage(`"[REDACTED]"`)
		}
		if len(record.ResponseBodyJSON) > 0 {
			record.ResponseBodyJSON = json.RawMessage(`"[REDACTED]"`)
		}
	}
	*record = redactRecord(*record, r, mode)
	markRedacted(record)
}

// markRedacted records on the log record that its bodies were redacted.
// buildRecord leaves Metadata nil when the request carried none.
func markRedacted(record *TraceRecord) {
	if record.Metadata == nil {
		record.Metadata = make(map[string]string, 1)
	}
	record.Metadata["privacy_redacted"] = "true"
}

// shutdownFlushTimeout bounds Close's last attempt to deliver request logs,
// which runs alongside the emitter's drain. For the request logs to be sent
// before SIGKILL, a stopping gateway needs
//
//	grace ≥ preStop + shutdown_timeout + max(shutdownFlushTimeout, emitterDrainTimeout)
//
// where grace and preStop are the Helm chart's
// agentccGateway.terminationGracePeriodSeconds and preStopSleepSeconds, and
// shutdown_timeout is the gateway's server.shutdown_timeout. The closers that
// run after Plugin.Close (audit, OTel) are not covered.
const shutdownFlushTimeout = 4 * time.Second

// Close drains buffered trace records and stops workers while it makes a
// last, bounded attempt to deliver the request logs still buffered for the
// webhook.
func (p *Plugin) Close() {
	ctx, cancel := context.WithTimeout(context.Background(), shutdownFlushTimeout)
	defer cancel()
	p.CloseContext(ctx)
}

// CloseContext drains buffered trace records, flushes webhook request logs and
// makes a last attempt to deliver queued authoring usage, all bounded by ctx.
// Returns promptly if ctx expires.
func (p *Plugin) CloseContext(ctx context.Context) {
	if p == nil {
		return
	}
	if ctx == nil {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(context.Background(), shutdownFlushTimeout)
		defer cancel()
	}
	var wg sync.WaitGroup
	if p.authoring != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			p.authoring.Flush(ctx)
		}()
	}
	if p.flusher != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			p.flusher.Close(ctx)
		}()
	}
	if p.emitter != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			p.emitter.Close()
		}()
	}
	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-ctx.Done():
	}
}

// Dropped returns the cumulative count of request log records dropped by the flusher.
func (p *Plugin) Dropped() int64 {
	if p == nil || p.flusher == nil {
		return 0
	}
	return p.flusher.Dropped()
}
