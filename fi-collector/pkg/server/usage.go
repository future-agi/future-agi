package server

import (
	"context"
	"encoding/hex"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// orgScopedBillingKey scopes a single-trace billing key to its organisation so
// two organisations sending the same client-chosen trace id never share a usage
// event_id.
func orgScopedBillingKey(orgID, traceKey string) string {
	if traceKey == "" {
		return ""
	}
	if orgID == "" {
		return traceKey
	}
	return orgID + ":" + traceKey
}

type unmeasuredBytesKey struct{}

// withUnmeasuredBytes records how many bytes normalization.Prepare added to
// the request's traces as second copies of what the sender sent.
func withUnmeasuredBytes(ctx context.Context, n int64) context.Context {
	return context.WithValue(ctx, unmeasuredBytesKey{}, n)
}

func unmeasuredBytes(ctx context.Context) int64 {
	n, _ := ctx.Value(unmeasuredBytesKey{}).(int64)
	return n
}

// measuredBytes is the size usage and quotas count: the OTLP protobuf size of
// the normalized traces, without the second copies normalization made.
func measuredBytes(ctx context.Context, traces ptrace.Traces) int64 {
	return int64((&ptrace.ProtoMarshaler{}).TracesSize(traces)) - unmeasuredBytes(ctx)
}

// emitUsage accounts only for accepted traces, after project stamping/drops.
// Storage-mode usage is their canonical OTLP protobuf size (including stamped
// resource attributes, minus second copies added by normalization), not HTTP
// wire/JSON bytes or compressed ClickHouse size.
func (s *Server) emitUsage(ctx context.Context, traces ptrace.Traces) {
	result := auth.FromContext(ctx)
	if result == nil || traces.SpanCount() == 0 {
		return
	}
	ids := distinctTraceIDs(traces)
	var traceKey string
	if len(ids) == 1 {
		traceKey = hex.EncodeToString(ids[0][:])
	}
	dedupKey := orgScopedBillingKey(result.OrgID, traceKey)
	rawBytes := measuredBytes(ctx, traces)
	if we, ok := s.usage.(WorkspaceUsageEmitter); ok {
		we.EmitIngestionFor(auth.UsageOwner{OrgID: result.OrgID, WorkspaceID: result.WorkspaceID}, len(ids), traces.SpanCount(), rawBytes, dedupKey)
		return
	}
	s.usage.EmitIngestion(result.OrgID, len(ids), traces.SpanCount(), rawBytes, dedupKey)
}

// checkUsage runs the request's quota check. A request carries no resolved
// key only when the server runs without an authenticator; with one, the HTTP
// middleware and gRPC auth refuse a request before it gets here. A check whose
// plan lookup PostgreSQL could not answer is not ok (CheckResult.Unavailable);
// one whose Redis counters could not be read is ok (CheckResult.Unchecked).
func (s *Server) checkUsage(ctx context.Context) (auth.CheckResult, bool) {
	if s.metering == nil {
		return auth.CheckResult{Allowed: true}, true
	}
	result := auth.FromContext(ctx)
	if result == nil {
		return auth.CheckResult{Allowed: true}, true
	}
	if im, ok := s.metering.(IngestMeter); ok {
		check := im.CheckIngest(ctx, result.OrgID, 1)
		return check, check.Allowed
	}
	check := s.metering.CheckUsage(ctx, result.OrgID, "tracing_event", 1)
	return check, check.Allowed
}

// checkIngestBytes enforces the Developer 1 GB/month byte-based admission cap
// and the active billing-mode batch allowance once the decoded OTLP trace size
// is known, before traces are enqueued.
func (s *Server) checkIngestBytes(ctx context.Context, traces ptrace.Traces) (auth.CheckResult, bool) {
	if s.metering == nil || traces.SpanCount() == 0 {
		return auth.CheckResult{Allowed: true}, true
	}
	result := auth.FromContext(ctx)
	if result == nil {
		return auth.CheckResult{Allowed: true}, true
	}
	payloadBytes := measuredBytes(ctx, traces)
	if payloadBytes <= 0 {
		return auth.CheckResult{Allowed: true}, true
	}
	if bm, ok := s.metering.(IngestBytesMeter); ok {
		check := bm.CheckIngestBytes(ctx, result.OrgID, payloadBytes)
		if !check.Allowed {
			return check, false
		}
		if check.Unchecked {
			// The Redis counters did not answer: admit (fail open) without
			// waiting on Redis again for the billing-mode batch check.
			return check, true
		}
	}
	if im, ok := s.metering.(IngestMeter); ok {
		tracingUnits := int64(countDistinctTraces(traces) + traces.SpanCount())
		check := im.CheckIngestPayload(ctx, result.OrgID, tracingUnits, payloadBytes)
		return check, check.Allowed
	}
	return auth.CheckResult{Allowed: true}, true
}

func countDistinctTraces(traces ptrace.Traces) int {
	return len(distinctTraceIDs(traces))
}

// distinctTraceIDs returns the unique trace ids in the batch, in first-seen order.
func distinctTraceIDs(traces ptrace.Traces) [][16]byte {
	seen := make(map[[16]byte]struct{})
	var ids [][16]byte
	rss := traces.ResourceSpans()
	for i := 0; i < rss.Len(); i++ {
		sss := rss.At(i).ScopeSpans()
		for j := 0; j < sss.Len(); j++ {
			spans := sss.At(j).Spans()
			for k := 0; k < spans.Len(); k++ {
				id := spans.At(k).TraceID()
				if _, ok := seen[id]; !ok {
					seen[id] = struct{}{}
					ids = append(ids, id)
				}
			}
		}
	}
	return ids
}
