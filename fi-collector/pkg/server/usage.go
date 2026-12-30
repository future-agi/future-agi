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

// requestUsage is one accepted request's billing inputs.
type requestUsage struct {
	orgID string
	// workspaceID is the workspace of the key that sent the request.
	workspaceID string
	traceCount  int
	spanCount   int
	rawBytes    int64
	dedupKey    string
	// traceKey bills the trace apart from its spans (traceKeyFor), or "".
	traceKey string
}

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

// emitUsage accounts only for accepted traces, after project stamping/drops,
// right after the request's rows were accepted. Storage-mode usage is their
// canonical OTLP protobuf size (including stamped resource attributes), not
// HTTP wire/JSON bytes or the compressed size TrajectDB stores. A request
// without an authenticated org is not billed.
func (s *Server) emitUsage(ctx context.Context, traces ptrace.Traces) {
	result := auth.FromContext(ctx)
	if result == nil || traces.SpanCount() == 0 {
		return
	}
	ids := distinctTraceIDs(traces)
	s.emitIngestion(requestUsage{
		orgID:       result.OrgID,
		workspaceID: result.WorkspaceID,
		traceCount:  len(ids),
		traceKey:    traceKeyFor(ctx, ids),
		spanCount:   traces.SpanCount(),
		rawBytes:    int64((&ptrace.ProtoMarshaler{}).TracesSize(traces)),
		dedupKey:    billingKeyFor(ctx, traces, ids),
	})
}

// emitIngestion emits the request's event with its workspace. An emitter that
// cannot name a workspace gets the event without.
//
// An org that pays for traces and spans gets the trace of a single-trace
// request in an event of its own, under the trace's key: the spans of each
// chunk count, and the trace once.
func (s *Server) emitIngestion(u requestUsage) {
	if u.traceKey != "" && s.paysForTracesAndSpans(u.orgID) {
		trace, spans := u, u
		trace.spanCount, trace.rawBytes, trace.dedupKey, trace.traceKey = 0, 0, u.traceKey, ""
		spans.traceCount, spans.traceKey = 0, ""
		s.emitIngestion(spans)
		s.emitIngestion(trace)
		return
	}
	if we, ok := s.usage.(WorkspaceUsageEmitter); ok {
		owner := auth.UsageOwner{OrgID: u.orgID, WorkspaceID: u.workspaceID}
		we.EmitIngestionFor(owner, u.traceCount, u.spanCount, u.rawBytes, u.dedupKey)
		return
	}
	s.usage.EmitIngestion(u.orgID, u.traceCount, u.spanCount, u.rawBytes, u.dedupKey)
}

// paysForTracesAndSpans is whether the org is known to be in events mode.
func (s *Server) paysForTracesAndSpans(orgID string) bool {
	r, ok := s.usage.(BillingModeResolver)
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
	payloadBytes := int64((&ptrace.ProtoMarshaler{}).TracesSize(traces))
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
