package server

import (
	"context"
	"encoding/hex"
	"strings"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// emitUsage accounts only for accepted traces, after project stamping/drops.
// Storage-mode usage is their canonical OTLP protobuf size (including stamped
// resource attributes), not HTTP wire/JSON bytes or compressed ClickHouse size.
// This keeps gRPC's existing basis; HTTP intentionally changes even on full
// success from decompressed-body length to accepted semantic protobuf bytes.
func (s *Server) emitUsage(ctx context.Context, traces ptrace.Traces) {
	s.emitUsageWithReport(ctx, traces, trajectory.UsageReport{})
}

// usageKind says when a deduplicated request is billed and when its items
// are recorded in the seen store.
type usageKind uint8

const (
	// usageUnbilled: no authenticated org, nothing to emit. Items are
	// recorded once trajectory_items committed.
	usageUnbilled usageKind = iota
	// usageRequestTime: an events-mode org. Its event was emitted at
	// request time on dev's exact path (EmitIngestion); items are recorded
	// once trajectory_items committed.
	usageRequestTime
	// usageDeferred: a storage-mode (or unknown-mode) org. Its event is
	// emitted after the drain knows how its spans were stored; items are
	// recorded only after that event was written to the stream.
	usageDeferred
)

// pendingUsage captures a deduplicated request's billing inputs at accept
// time. It rides with the request's rows to the drain.
type pendingUsage struct {
	kind  usageKind
	orgID string
	// workspaceID is the workspace of the key that sent the request.
	workspaceID string
	traceCount  int
	spanCount   int
	rawBytes    int64
	dedupKey    string
	report      trajectory.UsageReport
	acceptedAt  time.Time
	// modeUnknown: the billing mode could not be read; billed raw.
	modeUnknown bool
	// items are the keys and seen-store commit records of the request's
	// items written to trajectory_items (commitRecords: no content),
	// recorded once the request is settled.
	items []trajectory.Item
}

// billingKeyFor is the request's usage event key: its single trace id in hex,
// or "" for a request with several traces (random event id). It is computed
// before conversion so items can be classified for it; the event uses the
// same string.
func billingKeyFor(traces ptrace.Traces) string {
	return billingKeyOf(distinctTraceIDs(traces))
}

func billingKeyOf(ids [][16]byte) string {
	if len(ids) == 1 {
		return hex.EncodeToString(ids[0][:])
	}
	return ""
}

// orgScopedBillingKey scopes a single-trace billing key to its organisation so
// two organisations sending the same client-chosen trace id never share a usage
// event_id or billed claim.
func orgScopedBillingKey(orgID, traceKey string) string {
	if traceKey == "" {
		return ""
	}
	if orgID == "" {
		return traceKey
	}
	return orgID + ":" + traceKey
}

// buildPendingUsage measures the request as dev does: raw bytes are the OTLP
// protobuf size of the converted (normalized) traces and ids its distinct
// trace ids. dedupKey is the usage event key (for a deduplicated request,
// the key its items were classified for: billingKeyFor before conversion).
func (s *Server) buildPendingUsage(ctx context.Context, traces ptrace.Traces, report trajectory.UsageReport, ids [][16]byte, dedupKey string) *pendingUsage {
	result := auth.FromContext(ctx)
	if result == nil || traces.SpanCount() == 0 {
		return nil
	}
	rawBytes := int64((&ptrace.ProtoMarshaler{}).TracesSize(traces))
	report.RawBytes = rawBytes
	return &pendingUsage{
		kind:        usageDeferred,
		orgID:       result.OrgID,
		workspaceID: result.WorkspaceID,
		traceCount:  len(ids),
		spanCount:   traces.SpanCount(),
		rawBytes:    rawBytes,
		dedupKey:    dedupKey,
		report:      report,
		acceptedAt:  time.Now().UTC(),
	}
}

// prepareUsage returns the deduplicated request's usage record, or nil when
// no span of the request was deduplicated (dev's path: emitRequestUsage
// emits at once). The billing mode is resolved here, at accept time, only for
// deduplicated requests, so dormant traffic makes no extra call.
func (s *Server) prepareUsage(ctx context.Context, traces ptrace.Traces, res trajectoryResult, dedupKey string) *pendingUsage {
	if !res.usage.DedupApplied {
		return nil
	}
	var items []trajectory.Item
	if res.batch != nil {
		items = commitRecords(res.batch.Items())
	}
	u := s.buildPendingUsage(ctx, traces, res.usage, distinctTraceIDs(traces), dedupKey)
	if u == nil {
		return &pendingUsage{kind: usageUnbilled, items: items}
	}
	u.items = items
	if r, ok := s.usage.(BillingModeResolver); ok {
		mode, known := r.ResolveTracingBillingMode(u.orgID)
		switch {
		case !known:
			u.modeUnknown = true
		case mode != "storage":
			u.kind = usageRequestTime
		}
	}
	return u
}

// commitRecords copies what the seen-store commit of items needs: each
// item's key and commit record, without its content. A pendingUsage can wait
// in the usage queue after its drain released the memory its request was
// accounted for, so it must not keep the request's payload alive.
func commitRecords(items []trajectory.Item) []trajectory.Item {
	if len(items) == 0 {
		return nil
	}
	out := make([]trajectory.Item, len(items))
	for i, it := range items {
		out[i] = trajectory.Item{
			ProjectID: strings.Clone(it.ProjectID),
			ScopeID:   strings.Clone(it.ScopeID),
			ItemHash:  strings.Clone(it.ItemHash),
			Commit:    it.Commit,
		}
	}
	return out
}

// billedClaim is the claim every single-trace storage event of a
// deduplicated project writes (see trajectory.BilledKeyPrefix).
func billedClaim() *auth.BilledClaim {
	return &auth.BilledClaim{KeyPrefix: trajectory.BilledKeyPrefix, TTL: trajectory.BilledClaimTTL}
}

// trajectoryResult is what prepareUsage needs from a conversion.
type trajectoryResult struct {
	usage trajectory.UsageReport
	batch *trajectory.Batch
}

// emitRequestUsage emits the usage due at request time, right after the
// request's rows were accepted, where dev emits: every request that was not
// deduplicated (dev's EmitIngestion, byte for byte) and every deduplicated
// request of an events-mode org (also EmitIngestion: traces + spans).
//
// Ordering (open before enabling): chunks of one trace share an event_id,
// and the consumer keeps one event per event_id. The two paths that write
// those events are not ordered with each other:
//   - a request that was not deduplicated queues its claimed event
//     (EmitIngestionClaimed) on the buffered usage worker at accept, in FIFO
//     order with the other queued usage; when the queue is full or the
//     worker is closing it is written synchronously at accept instead, so it
//     can reach the stream ahead of events queued before it, including an
//     earlier chunk of the same trace;
//   - a deduplicated storage-mode request is emitted after its drain, by a
//     usage job (EmitStorageBatch, its own MULTI/EXEC), independent of that
//     queue.
//
// Each event sets its claim in the same MULTI/EXEC as its XADD, so the
// transaction that executes first holds the claim and its event is the one
// kept. Either order is possible: a deduplicated chunk accepted first can be
// overtaken by a later chunk that was not deduplicated (its drain has not
// finished), and a chunk that was not deduplicated and was accepted first
// can be overtaken by a later deduplicated chunk (the worker queue has a
// backlog). The kept amount is then not always the first-accepted chunk's,
// as on dev. Whichever event wins, only the deduplicated chunk that holds
// the claim has its items credited as billed.
func (s *Server) emitRequestUsage(ctx context.Context, traces ptrace.Traces, report trajectory.UsageReport, u *pendingUsage) {
	if u == nil {
		s.emitUsageWithReport(ctx, traces, report)
		return
	}
	if u.kind == usageRequestTime {
		s.emitIngestion(u, nil)
	}
}

// emitIngestion emits the request's event with its workspace, claimed when
// claim is set. An emitter that cannot name a workspace gets the event without.
func (s *Server) emitIngestion(u *pendingUsage, claim *auth.BilledClaim) {
	if we, ok := s.usage.(WorkspaceUsageEmitter); ok {
		owner := auth.UsageOwner{OrgID: u.orgID, WorkspaceID: u.workspaceID}
		if claim != nil {
			we.EmitIngestionClaimedFor(owner, u.traceCount, u.spanCount, u.rawBytes, u.dedupKey, claim)
			return
		}
		we.EmitIngestionFor(owner, u.traceCount, u.spanCount, u.rawBytes, u.dedupKey)
		return
	}
	if ce, ok := s.usage.(ClaimingUsageEmitter); ok && claim != nil {
		ce.EmitIngestionClaimed(u.orgID, u.traceCount, u.spanCount, u.rawBytes, u.dedupKey, claim)
		return
	}
	s.usage.EmitIngestion(u.orgID, u.traceCount, u.spanCount, u.rawBytes, u.dedupKey)
}

// emitUsageWithReport emits dev's legacy EmitIngestion for a request none of
// whose spans was deduplicated. While the trajectory store is active and the
// request belongs to a deduplicated project, its single-trace event_id is
// also claimed (devPathClaim), so that a later export chunk of the same
// trace, which carries the same event_id, is known to be a duplicate.
func (s *Server) emitUsageWithReport(ctx context.Context, traces ptrace.Traces, report trajectory.UsageReport) {
	ids := distinctTraceIDs(traces)
	dedupKey := billingKeyOf(ids)
	if resolved := auth.FromContext(ctx); resolved != nil {
		dedupKey = orgScopedBillingKey(resolved.OrgID, dedupKey)
	}
	u := s.buildPendingUsage(ctx, traces, report, ids, dedupKey)
	if u == nil {
		return
	}
	s.emitIngestion(u, s.devPathClaim(traces, u.dedupKey))
}

// devPathClaim returns the billed claim for a request that was not
// deduplicated, or nil: only while the store is active, for a single-trace
// key and for a request with a span of a dedup-enabled project. It does not
// depend on the seen store's Redis budget or seen_redis: a claim that is
// skipped would let a later chunk of the trace look first. Dormant traffic
// never gets here past Active.
func (s *Server) devPathClaim(traces ptrace.Traces, dedupKey string) *auth.BilledClaim {
	if !s.trajCfg.Active() || dedupKey == "" {
		return nil
	}
	if _, ok := s.usage.(ClaimingUsageEmitter); !ok {
		return nil
	}
	if !s.anyDedupProject(traces) {
		return nil
	}
	return billedClaim()
}

// anyDedupProject reports whether a resource of traces names a project that
// dedup is configured for.
func (s *Server) anyDedupProject(traces ptrace.Traces) bool {
	rss := traces.ResourceSpans()
	for i := 0; i < rss.Len(); i++ {
		if v, ok := rss.At(i).Resource().Attributes().Get("fi.project_id"); ok && s.trajCfg.EnabledForProject(v.AsString()) {
			return true
		}
	}
	return false
}

// storageProperties is the observe_add properties of a deferred request.
// fallback: its spans were stored inline. billDeduped: bill_deduped_bytes.
// forceRaw: BillRawKey is set.
func storageProperties(u *pendingUsage, fallback, billDeduped, forceRaw bool) auth.StorageUsageProperties {
	report := u.report
	basis := auth.BasisRawShadow
	switch {
	case fallback:
		// Full inline payloads were persisted: never bill a deduped amount.
		report, basis = report.WithoutCredit(), auth.BasisRawFallback
	case u.modeUnknown:
		report, basis = report.WithoutCredit(), auth.BasisRawModeUnknown
	case forceRaw:
		basis = auth.BasisRaw
	case billDeduped:
		basis = auth.BasisDedupedStorage
	}
	report.RawBytes = u.rawBytes
	report.DedupApplied = basis != auth.BasisRawFallback && basis != auth.BasisRawModeUnknown
	return auth.StorageUsageProperties{
		Spans:             u.spanCount,
		Source:            "fi-collector",
		BillingBasis:      basis,
		RawBytes:          u.rawBytes,
		StoredBytes:       report.StoredTotalBytes(),
		NewItemBytes:      report.NewItemBytes,
		DedupSavedBytes:   report.DedupSavedBytes(),
		NewItems:          report.NewItems,
		ReusedItems:       report.ReusedItems,
		SelfReusedBytes:   report.SelfReusedBytes,
		RefreshItems:      report.RefreshItems,
		RefreshItemBytes:  report.RefreshItemBytes,
		CuratedCopyBytes:  report.CuratedCopyBytes,
		ItemMetaBytes:     report.ItemMetaBytes,
		PromotedCopyBytes: report.PromotedCopyBytes,
		ProjectIDs:        append([]string{}, report.ProjectIDs...),
		WorkspaceID:       u.workspaceID,
	}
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
