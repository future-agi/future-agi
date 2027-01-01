package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"slices"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// billingKeyFor is the request's org-scoped usage event key, or "" for a
// request with several traces (random event id). ids are its distinct trace
// ids.
//
// A single-trace key is the trace id and a digest of the request's span ids:
// an exporter sends a long trace in several chunks, and each is its own usage,
// while the same chunk sent again (an OTLP retry) keeps its key.
//
// A call the platform pulls from a voice provider keeps the trace id alone. It
// is always the whole trace, sent again on later polls, and calls billed under
// that key must not be billed again under another one.
func billingKeyFor(ctx context.Context, traces ptrace.Traces, ids [][16]byte) string {
	if len(ids) != 1 {
		return ""
	}
	key := hex.EncodeToString(ids[0][:])
	resolved := auth.FromContext(ctx)
	if resolved == nil || resolved.KeyType != auth.KeyTypePlatformEmit {
		key += ":" + spanIDsDigest(traces)
	}
	if resolved == nil {
		return key
	}
	return orgScopedBillingKey(resolved.OrgID, key)
}

// spanIDsDigest identifies the request's spans whatever order they are in.
func spanIDsDigest(traces ptrace.Traces) string {
	ids := make([][8]byte, 0, traces.SpanCount())
	forEachSpan(traces, func(sp ptrace.Span) { ids = append(ids, sp.SpanID()) })
	slices.SortFunc(ids, func(a, b [8]byte) int { return bytes.Compare(a[:], b[:]) })
	h := sha256.New()
	for i := range ids {
		h.Write(ids[i][:])
	}
	return hex.EncodeToString(h.Sum(nil))
}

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

// traceKeyFor is the key a trace itself is billed under, for an org that pays
// for traces and spans: the same in each of its chunks, so that the trace counts
// once. It is "" when the request's own key counts its traces: with several
// traces, and for a call pulled from a voice provider.
func traceKeyFor(ctx context.Context, ids [][16]byte) string {
	resolved := auth.FromContext(ctx)
	if len(ids) != 1 || resolved == nil || resolved.KeyType == auth.KeyTypePlatformEmit {
		return ""
	}
	return orgScopedBillingKey(resolved.OrgID, hex.EncodeToString(ids[0][:]))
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
//
// An org that pays for traces and spans gets the trace of a single-trace
// request in an event of its own, under the trace's key: the spans of each
// chunk count, and the trace once.
func (s *Server) emitUsage(ctx context.Context, traces ptrace.Traces) {
	result := auth.FromContext(ctx)
	if result == nil || traces.SpanCount() == 0 {
		return
	}
	ids := distinctTraceIDs(traces)
	owner := auth.UsageOwner{OrgID: result.OrgID, WorkspaceID: result.WorkspaceID, Reservation: heldIngestReservation(ctx)}
	// The rows are accepted: the reservation is settled with their usage.
	handOffIngestReservation(ctx)
	dedupKey, rawBytes := billingKeyFor(ctx, traces, ids), measuredBytes(ctx, traces)
	if traceKey := traceKeyFor(ctx, ids); traceKey != "" && s.paysForTracesAndSpans(result.OrgID) {
		s.emitIngestion(owner, 0, traces.SpanCount(), rawBytes, dedupKey)
		owner.Reservation = nil // the spans' event carries the bytes
		s.emitIngestion(owner, len(ids), 0, 0, traceKey)
		return
	}
	s.emitIngestion(owner, len(ids), traces.SpanCount(), rawBytes, dedupKey)
}

// emitIngestion emits one event with its workspace. An emitter that cannot
// name a workspace gets the event without.
func (s *Server) emitIngestion(owner auth.UsageOwner, numTraces, numSpans int, rawBytes int64, dedupKey string) {
	if we, ok := s.usage.(WorkspaceUsageEmitter); ok {
		we.EmitIngestionFor(owner, numTraces, numSpans, rawBytes, dedupKey)
		return
	}
	s.usage.EmitIngestion(owner.OrgID, numTraces, numSpans, rawBytes, dedupKey)
}

// billingModeResolver is implemented by *auth.UsageEmitter. Kept optional so
// UsageEmitter test doubles compile unchanged; the assertion below keeps the
// real emitter from losing it.
type billingModeResolver interface {
	ResolveTracingBillingMode(orgID string) (mode string, known bool)
}

var _ billingModeResolver = (*auth.UsageEmitter)(nil)

// paysForTracesAndSpans is whether the org is known to be in events mode.
func (s *Server) paysForTracesAndSpans(orgID string) bool {
	r, ok := s.usage.(billingModeResolver)
	if !ok {
		return false
	}
	mode, known := r.ResolveTracingBillingMode(orgID)
	return known && mode != "storage"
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
		check := s.admitIngestBytes(ctx, bm, result.OrgID, payloadBytes)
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
	forEachSpan(traces, func(sp ptrace.Span) {
		id := sp.TraceID()
		if _, ok := seen[id]; !ok {
			seen[id] = struct{}{}
			ids = append(ids, id)
		}
	})
	return ids
}

func forEachSpan(traces ptrace.Traces, f func(ptrace.Span)) {
	rss := traces.ResourceSpans()
	for i := 0; i < rss.Len(); i++ {
		sss := rss.At(i).ScopeSpans()
		for j := 0; j < sss.Len(); j++ {
			spans := sss.At(j).Spans()
			for k := 0; k < spans.Len(); k++ {
				f(spans.At(k))
			}
		}
	}
}
