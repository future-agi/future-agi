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

// DedupUsageEmitter is an optional extension implemented by *auth.UsageEmitter
// when trajectory dedup or dedup-aware storage billing is active. Kept optional
// so existing UsageEmitter test doubles continue to compile unchanged.
type DedupUsageEmitter interface {
	UsageEmitter
	EmitIngestionDedup(
		orgID string,
		numTraces, numSpans int,
		rawBytes, storedBytes, newItemBytes, savedBytes int64,
		newItems, reusedItems int,
		billDeduped bool,
		dedupKey string,
	)
}

// ContextDedupUsageEmitter lets the drain bound backpressure while admitting
// deferred dedup events to the bounded usage queue.
type ContextDedupUsageEmitter interface {
	EmitIngestionDedupContext(
		ctx context.Context,
		orgID string,
		numTraces, numSpans int,
		rawBytes, storedBytes, newItemBytes, savedBytes int64,
		newItems, reusedItems int,
		billDeduped bool,
		dedupKey string,
	)
}

// Metering is the quota enforcement contract the server depends on.
type Metering interface {
	CheckUsage(ctx context.Context, orgID, eventType string, amount int64) auth.CheckResult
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
