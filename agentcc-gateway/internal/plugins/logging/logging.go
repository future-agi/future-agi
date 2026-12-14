package logging

import (
	"context"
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

func (p *Plugin) SetRedactor(r *privacy.Redactor) {
	p.redactor = r
}

func (p *Plugin) Name() string         { return "logging" }
func (p *Plugin) Priority() int        { return 900 }
func (p *Plugin) IsPostParallel() bool { return true } // Read-only observer, safe to parallelize.

// ProcessRequest is a no-op for the logging plugin.
func (p *Plugin) ProcessRequest(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// ProcessResponse builds a trace record from the request context and emits it asynchronously.
func (p *Plugin) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.cfg.Enabled || p.emitter == nil {
		return pipeline.ResultContinue()
	}

	// Skip logging for requests without a model (e.g., health checks that somehow enter the pipeline).
	// An endpoint's own calls always name it, a vector-store write or a run on
	// the assistant's model among them.
	if rc.Model == "" && rc.Request == nil && rc.EndpointType == "" {
		return pipeline.ResultContinue()
	}

	// Skip logging/webhook for internal service keys — billing is handled
	// at the Django activity level, not via gateway webhook.
	if rc.Metadata["key_type"] == "internal" {
		return pipeline.ResultContinue()
	}

	record := buildRecord(rc, p.cfg)

	// Determine effective privacy mode: per-org > per-key > global.
	// Fix key mismatch: handler sets "org_privacy_mode", read both keys.
	mode := rc.Metadata["privacy_mode"]
	if orgMode := rc.Metadata["org_privacy_mode"]; orgMode != "" {
		mode = orgMode
	}

	// Check per-org privacy config from tenant store for richer redaction (custom patterns).
	orgRedactor := p.tenantStore.Redactor(rc.Metadata[tenant.MetadataKeyOrgID])

	// A decision's full bodies are JSON the redactor cannot walk. Where it
	// would redact, the log keeps the decision's summary instead.
	if rc.EndpointType == "decision" &&
		((orgRedactor != nil && orgRedactor.ShouldRedact()) || (p.redactor != nil && p.redactor.ShouldRedact())) {
		record.RequestBodyJSON, record.ResponseBodyJSON = payloads.ForEndpoint(rc)
	}

	// Apply redaction: org redactor (with org patterns) takes priority over global.
	// The flag goes on the record, not on rc: this runs inside the parallel
	// post-plugin window where rc is read-only, and the record was already
	// copied above — so marking rc could never have reached the emitted log.
	if orgRedactor != nil && orgRedactor.ShouldRedact() && record.RequestBody != nil {
		record = redactRecord(record, orgRedactor, mode)
		markRedacted(&record)
	} else if p.redactor != nil && p.redactor.ShouldRedact() && record.RequestBody != nil {
		record = redactRecord(record, p.redactor, mode)
		markRedacted(&record)
	}

	// Gateway log storage OFF: the request logs this plugin ships (the trace
	// emitter and the webhook to ingestion) carry no request content. Both
	// get the stripped record; ingestion's own drop is not the only guard.
	if p.tenantStore.LogContentWithheld(rc.Metadata[tenant.MetadataKeyOrgID]) {
		withholdContent(&record)
	}

	p.emitter.Emit(record)

	if p.flusher != nil {
		p.flusher.Enqueue(record)
	}

	return pipeline.ResultContinue()
}

// withholdContent strips everything that can carry request or response
// content from a log record: the bodies in both forms, the request headers,
// the error text and each guardrail result's message. What is left — model,
// provider, key, status, error code, tokens, latency, timings, flags and
// guardrail names, scores and actions — is what metering and analytics need.
func withholdContent(record *TraceRecord) {
	record.RequestBody = nil
	record.ResponseBody = nil
	record.RequestBodyJSON = nil
	record.ResponseBodyJSON = nil
	record.RequestHeaders = nil
	record.ErrorMessage = ""
	if len(record.GuardrailResults) > 0 {
		results := make([]models.GuardrailResult, len(record.GuardrailResults))
		copy(results, record.GuardrailResults)
		for i := range results {
			results[i].Message = ""
		}
		record.GuardrailResults = results
	}
	if record.Metadata == nil {
		record.Metadata = make(map[string]string, 1)
	}
	record.Metadata["log_content_withheld"] = "true"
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
	var wg sync.WaitGroup
	if p.flusher != nil {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ctx, cancel := context.WithTimeout(context.Background(), shutdownFlushTimeout)
			defer cancel()
			p.flusher.Close(ctx)
		}()
	}
	if p.emitter != nil {
		p.emitter.Close()
	}
	wg.Wait()
}
