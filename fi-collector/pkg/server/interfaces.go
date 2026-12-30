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

// StorageUsageEmitter is implemented by *auth.UsageEmitter. A server whose
// emitter lacks it bills a deduplicated request with EmitIngestion (raw bytes)
// in the drain. Kept optional so UsageEmitter test doubles compile unchanged.
type StorageUsageEmitter interface {
	UsageEmitter
	// EmitStorageBatch writes storage-mode observe_add events; results are
	// in record order.
	EmitStorageBatch(ctx context.Context, recs []auth.StorageUsageRecord) []auth.StorageEmitResult
}

// ClaimingUsageEmitter is implemented by *auth.UsageEmitter: dev's
// EmitIngestion event, with the event_id claimed for a storage-mode org
// (auth.BilledClaim).
type ClaimingUsageEmitter interface {
	EmitIngestionClaimed(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string, claim *auth.BilledClaim)
}

// WorkspaceUsageEmitter is implemented by *auth.UsageEmitter: the events of
// EmitIngestion and EmitIngestionClaimed, which also name the workspace of the
// key that sent the traces. Kept optional so UsageEmitter test doubles compile
// unchanged; the assertion below keeps the real emitter from losing it.
type WorkspaceUsageEmitter interface {
	EmitIngestionFor(owner auth.UsageOwner, numTraces, numSpans int, payloadBytes int64, dedupKey string)
	EmitIngestionClaimedFor(owner auth.UsageOwner, numTraces, numSpans int, payloadBytes int64, dedupKey string, claim *auth.BilledClaim)
}

var _ WorkspaceUsageEmitter = (*auth.UsageEmitter)(nil)

// BillingModeResolver resolves an org's tracing billing mode at request time
// (implemented by *auth.UsageEmitter). known is false when the mode could
// not be read.
type BillingModeResolver interface {
	ResolveTracingBillingMode(orgID string) (mode string, known bool)
}

// ShutdownUsageLoss is implemented by *auth.UsageEmitter: it counts claimed
// storage records of usage jobs that shutdown gave up (still being written
// when the wait ended, or still queued when the drain budget ended) as usage
// losses with their reason, reported by the emitter's loss reporter.
type ShutdownUsageLoss interface {
	NoteClaimedShutdownInflight(n uint64)
	NoteClaimedShutdownUndrained(n uint64)
}

// BillRawSwitch reports whether an operator forced raw storage billing
// (auth.BillRawKey).
type BillRawSwitch interface {
	BillRawForced(ctx context.Context) bool
}

// Metering is the quota enforcement contract the server depends on.
type Metering interface {
	CheckUsage(ctx context.Context, orgID, eventType string, amount int64) auth.CheckResult
}

// DeletedTraceLookup reports which trace IDs of a project already have a
// tombstoned span in ClickHouse so re-ingested spans for deleted traces stay
// hidden. Implemented by *chwriter.Writer.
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

// IngestBytesReserver is implemented by *auth.Metering: CheckIngestBytes that
// also holds the admitted bytes against the cap until the request's usage is
// counted. Kept optional so Metering test doubles compile unchanged; the
// assertion below keeps the real one from losing it.
type IngestBytesReserver interface {
	ReserveIngestBytes(ctx context.Context, orgID string, payloadBytes int64) (auth.CheckResult, *auth.IngestReservation)
}

var _ IngestBytesReserver = (*auth.Metering)(nil)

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
