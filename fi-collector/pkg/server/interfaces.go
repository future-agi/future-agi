package server

import (
	"context"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
)

// UsageEmitter is the billing emission contract the server depends on.
type UsageEmitter interface {
	EmitIngestion(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string)
}

// WorkspaceUsageEmitter is implemented by *auth.UsageEmitter: the events of
// EmitIngestion, which also name the workspace of the key that sent the traces.
// Kept optional so UsageEmitter test doubles compile unchanged; the assertion
// below keeps the real emitter from losing it.
type WorkspaceUsageEmitter interface {
	EmitIngestionFor(owner auth.UsageOwner, numTraces, numSpans int, payloadBytes int64, dedupKey string)
}

var _ WorkspaceUsageEmitter = (*auth.UsageEmitter)(nil)

// BillingModeResolver resolves an org's tracing billing mode at request time
// (implemented by *auth.UsageEmitter). known is false when the mode could
// not be read.
type BillingModeResolver interface {
	ResolveTracingBillingMode(orgID string) (mode string, known bool)
}

// Metering is the quota enforcement contract the server depends on.
type Metering interface {
	CheckUsage(ctx context.Context, orgID, eventType string, amount int64) auth.CheckResult
}

// DeletedTraceLookup reports which trace IDs of a project a user deleted, so
// re-ingested spans of deleted traces are not stored. Implemented by
// *tdbwriter.Writer.
type DeletedTraceLookup interface {
	DeletedTraces(ctx context.Context, projectID string, traceIDs []string) (map[string]bool, error)
}

// IngestMeter is implemented by *auth.Metering so pre-body and post-decode
// admission enforce quota and pause flags on the dimension the organization
// bills and pauses on ("storage" by default, or "tracing_events" in events mode).
type IngestMeter interface {
	CheckIngest(ctx context.Context, orgID string, amount int64) auth.CheckResult
	CheckIngestPayload(ctx context.Context, orgID string, tracingUnits, payloadBytes int64) auth.CheckResult
}

// IngestBytesMeter is implemented by *auth.Metering to enforce the Developer
// 1 GB/month byte-based admission cap once decoded payload bytes are known.
type IngestBytesMeter interface {
	CheckIngestBytes(ctx context.Context, orgID string, payloadBytes int64) auth.CheckResult
}

// PropertyCatalogWriter receives canonical rows plus authenticated tenant
// scope out-of-band. It must not require workspace metadata to be persisted in
// the existing spans table.
type PropertyCatalogWriter interface {
	EnqueueCanonicalSpans([]observedcatalog.ScopedSpan) error
}

// NoopUsageEmitter is used when Redis is not configured — all calls are silent no-ops.
type NoopUsageEmitter struct{}

func (NoopUsageEmitter) EmitIngestion(string, int, int, int64, string) {}

// NoopMetering allows all requests when Redis is not configured.
type NoopMetering struct{}

func (NoopMetering) CheckUsage(_ context.Context, _, _ string, _ int64) auth.CheckResult {
	return auth.CheckResult{Allowed: true}
}
