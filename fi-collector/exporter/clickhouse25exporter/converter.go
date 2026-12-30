// Package clickhouse25exporter converts OTLP spans (pdata) to the row
// shape required by the CH 25.3 `spans` table (see
// futureagi/tracer/services/clickhouse/v2/schema/002_spans_v2.sql).
//
// The converter is deliberately decoupled from the wire layer. The OTLP
// receiver hands us ptrace.Traces; we produce []map[string]any rows that
// the chwriter can serialise as JSONEachRow. Keeping the converter
// stand-alone makes it directly testable from `go test` without a CH
// dependency.
package clickhouse25exporter

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"os"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/future-agi/future-agi/fi-collector/pkg/adapter"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
	"github.com/future-agi/future-agi/fi-collector/pkg/normalization"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricingname"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/google/uuid"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// OTLP attribute keys for the CH-derived `end_users` / `trace_sessions`
// dimensions (P3b step2). These mirror the EXACT keys the Django ingest path
// reads — span attributes `user.id` / `user.id.type` / `session.id`
// (futureagi/tracer/utils/otel.py SpanAttributes; the fi_instrumentation SDK
// `using_user` / `using_session` set them as SPAN attributes) and the resource
// attribute `project_type` (the SDK sets it on the Resource;
// futureagi/tracer/utils/trace_ingestion.py `_parse_otel_request` reads it).
// Django reads these literal keys directly — NOT via AttributeRegistry
// aliasing (that path only covers span_kind/model/provider/tokens) — so the
// collector must read these exact literals and nothing else.
const (
	attrUserID       = "user.id"
	attrUserIDType   = "user.id.type"
	attrUserIDHash   = "user.id.hash"  // SpanAttributes.USER_ID_HASH (otel.py L305)
	attrUserMetadata = "user.metadata" // SpanAttributes.USER_METADATA (otel.py L306)
	attrSessionID    = "session.id"
	resAttrProjectTy = "project_type"

	// Marks a simulated run's resource or span, whose spans must not show up as sessions or end users.
	resAttrSimulationOrigin          = "fi.simulation.origin"
	spanAttrSimulationCallID         = "fi.simulator.call_execution_id"
	spanAttrSimulationRunID          = "fi.simulation.run_id"
	headerAttrSimulation             = "http.request.header.x_fi_simulation"
	headerAttrSimulationHyphen       = "http.request.header.x-fi-simulation"
	headerAttrSimulationRunID        = "http.request.header.x_fi_simulation_run_id"
	headerAttrSimulationRunIDHyphen  = "http.request.header.x-fi-simulation-run-id"
	simulationOriginValue            = "simulation"
	simulationHeaderSecretEnv        = "FI_SIMULATION_HEADER_SECRET"
	simulationHeaderAllowUnsignedEnv = "FI_SIMULATION_HEADER_ALLOW_UNSIGNED"
	signedHeaderPrefix               = "v1."
	signedHeaderHexLen               = 16

	// zeroUUIDString: traceIDToUUIDString output for a missing/zero trace id;
	// collectTrace skips it to avoid an all-zeros-keyed trace_dict row.
	zeroUUIDString = "00000000-0000-0000-0000-000000000000"

	// projectTypeObserve is ProjectType.OBSERVE.value from the SDK
	// (fi_instrumentation fi_types.ProjectType). The Django end_user stamp is
	// gated on `project.trace_type == "observe"`; the collector mirrors that
	// using the resource `project_type` hint, which carries this value.
	projectTypeObserve = "observe"

	// observationTypeUnknown is the fallback for an absent/unrecognized span
	// kind — mirrors Python get_observation_type, which returns "unknown".
	observationTypeUnknown = "unknown"

	// The LiveKit SDK marks no conversation root. A call's true root is
	// `job_entrypoint` when tracing is set up before the job starts, or
	// `agent_session` when it is set up inside the entrypoint (the LiveKit
	// README Quick Start, with no job_entrypoint span). With attachments
	// enabled, an untyped, parentless span of either name carrying
	// `lk.job_id` is the call's conversation root, so a LiveKit call with a
	// recording is listed in Voice. Mirrors Python
	// tracer.utils.otel.resolve_observation_type.
	liveKitJobIDKey             = "lk.job_id"
	observationTypeConversation = "conversation"
)

// liveKitJobRootNames are the span names a LiveKit call's root can carry.
var liveKitJobRootNames = map[string]struct{}{"job_entrypoint": {}, "agent_session": {}}

// attachmentsEnabled mirrors Django's FI_ATTACHMENTS_ENABLED (default off):
// with it unset the converter's output is unchanged.
var attachmentsEnabled = strings.ToLower(os.Getenv("FI_ATTACHMENTS_ENABLED")) == "true"

// liveKitJobRoot reports an untyped LiveKit job root that is a Voice call.
func liveKitJobRoot(observationType, parentID, name string, attrsStr map[string]string) bool {
	return attachmentsEnabled &&
		observationType == observationTypeUnknown &&
		parentID == "" &&
		isLiveKitJobRootName(name) &&
		attrsStr[liveKitJobIDKey] != ""
}

func isLiveKitJobRootName(name string) bool {
	_, ok := liveKitJobRootNames[name]
	return ok
}

// knownObservationTypes mirrors ObservationSpan.OBSERVATION_SPAN_TYPES; the
// read layer filters LOWERCASE, so store lowercased + validated.
var knownObservationTypes = map[string]struct{}{
	"tool": {}, "chain": {}, "llm": {}, "retriever": {}, "embedding": {},
	"agent": {}, "reranker": {}, "guardrail": {}, "evaluator": {},
	"conversation": {}, "unknown": {}, "internal": {},
}

// Pricer computes token-based cost for spans that carried no user cost
// attributes. *pricing.Pricer satisfies this; nil disables token pricing
// (cost falls back to the user-provided value or 0).
type Pricer interface {
	TokenCost(ctx context.Context, orgID, model string, promptTokens, completionTokens int32, projectID string) (float64, bool)
	// OpenRouterTokenCost prices a span that came through OpenRouter, whose
	// model is an OpenRouter slug: like TokenCost, but OpenRouter's own rate
	// for the slug (the price table's "openrouter/<slug>" entry) is tried
	// before the bare provider entry.
	OpenRouterTokenCost(ctx context.Context, orgID, model string, promptTokens, completionTokens int32, projectID string) (float64, bool)
}

// OpenRouter Broadcast detection. OpenRouter's OTLP export names its resource
// service.name "openrouter" and namespaces its own attributes under
// trace.metadata.openrouter* (root) and span.metadata.openrouter*
// (generation). Its provider attempt spans, and a generation exported without
// cost metadata, carry none of those keys, so the signal is per resource.
const (
	openRouterName = "openrouter"

	// openRouterUntypedSpanType is the observation type of an OpenRouter span
	// that names no kind: the root (one per request), the span_name grouping
	// span, and the provider attempt and timing spans. Each wraps or serves
	// the one generation span (gen_ai.operation.name "chat" → "llm"). They
	// must not be "llm": LLM-call counts and monitors count that type, and an
	// attempt is a retry of the same call.
	openRouterUntypedSpanType = "chain"
)

var openRouterAttrPrefixes = []string{
	"trace.metadata.openrouter", // root span: openrouter.*, openrouter_generation.*, openrouter_cost_allocation.*
	"span.metadata.openrouter",  // generation span
}

// isOpenRouterResource reports whether a ResourceSpans is an OpenRouter
// Broadcast export: its service.name is "openrouter", or any of its spans
// carries an OpenRouter-namespaced attribute.
func isOpenRouterResource(rs ptrace.ResourceSpans, serviceName string) bool {
	if strings.EqualFold(serviceName, openRouterName) {
		return true
	}
	sss := rs.ScopeSpans()
	for j := 0; j < sss.Len(); j++ {
		ss := sss.At(j).Spans()
		for k := 0; k < ss.Len(); k++ {
			found := false
			ss.At(k).Attributes().Range(func(key string, _ pcommon.Value) bool {
				found = hasOpenRouterAttrPrefix(key)
				return !found
			})
			if found {
				return true
			}
		}
	}
	return false
}

func hasOpenRouterAttrPrefix(key string) bool {
	for _, p := range openRouterAttrPrefixes {
		if strings.HasPrefix(key, p) {
			return true
		}
	}
	return false
}

// spanKindAttrKeys mirrors AttributeAliases.SPAN_KIND: attribute keys a span
// kind may arrive under across SDK conventions. First non-empty wins.
var spanKindAttrKeys = []string{
	"fi.span.kind",            // FI
	"gen_ai.span.kind",        // OTEL GenAI
	"traceloop.span.kind",     // OpenLLMetry decorators
	"llm.request.type",        // OpenLLMetry
	"openinference.span.kind", // OpenInference
}

// operationNameAttrKeys mirrors AttributeAliases.OPERATION_NAME — fallback when
// no span-kind attr is present (OTEL GenAI sets only the operation name).
var operationNameAttrKeys = []string{
	"gen_ai.operation.name", // OTEL GenAI
}

// spanKindSynonyms mirrors AttributeRegistry.normalize_span_kind: operation /
// convention values mapped onto an internal observation type.
var spanKindSynonyms = map[string]string{
	"chat":             "llm",
	"generate_content": "llm",
	"text_completion":  "llm",
	"embeddings":       "embedding",
	"execute_tool":     "tool",
	"invoke":           "chain",
	"invoke_agent":     "agent",
	"completion":       "llm",      // OpenLLMetry llm.request.type
	"rerank":           "reranker", // OpenLLMetry llm.request.type
	"workflow":         "chain",    // OpenLLMetry traceloop.span.kind
	"task":             "chain",    // OpenLLMetry traceloop.span.kind
}

// resolveObservationType mirrors Python get_observation_type ∘ normalize_span_kind:
// read span-kind aliases across SDK conventions, fall back to operation-name
// aliases, apply synonyms, validate (else "unknown"). Without the full alias set
// OTEL-GenAI / OpenLLMetry spans land "unknown" and miss observation_type filters.
func resolveObservationType(attrsStr map[string]string) string {
	raw := ""
	for _, k := range spanKindAttrKeys {
		if v := attrsStr[k]; v != "" {
			raw = v
			break
		}
	}
	if raw == "" {
		for _, k := range operationNameAttrKeys {
			if v := attrsStr[k]; v != "" {
				raw = v
				break
			}
		}
	}
	t := strings.ToLower(strings.TrimSpace(raw))
	if syn, ok := spanKindSynonyms[t]; ok {
		t = syn
	}
	if _, ok := knownObservationTypes[t]; !ok {
		return observationTypeUnknown
	}
	return t
}

// Convert walks an OTLP Traces payload and returns one map per span. Maps
// are designed for JSONEachRow encoding: all values are JSON-natural types
// (string, float64, bool, nil, slice, map). UUID-typed CH columns receive
// canonical 36-char strings; CH parses those on insert.
//
// Returns rows or an error. We DO NOT silently drop malformed spans; the
// caller decides retry/dead-letter policy.
//
// This is the span-only entry point (the OTLP receiver's hot path historically
// called it). It delegates to ConvertWithIdentities and discards the curated
// identities — keeping a stable signature for callers that only need the span
// rows.
func Convert(traces ptrace.Traces) ([]map[string]any, error) {
	rows, _, err := ConvertWithIdentities(context.Background(), traces, nil)
	return rows, err
}

// ConvertWithIdentities is Convert plus the per-batch CURATED dimension
// identities (P3b step2 HALF 2). Walking the payload ONCE, it produces both the
// span rows AND the DISTINCT end_user / trace_session identities that
// curatedwriter mirrors into the CH `end_users` / `trace_sessions` RMTs.
//
// COHESION WITH THE SPAN-ID STAMP: the identity is computed by the SAME
// per-span function that stamps the span's end_user_id / trace_session_id
// columns (spanIdentity), so the curated row's end_user_id is BYTE-IDENTICAL to
// the span's end_user_id and its user_id_type is the SAME normalized value the
// span-id gate fed into detid.EndUserID — there is no second, drifting
// derivation. The id is computed once and reused for the column AND the row.
//
// The curatedwriter.Batch collapses duplicates WITHIN the batch (one row per
// distinct end_user_id / trace_session_id); cross-batch duplicates collapse on
// the CH side via ReplacingMergeTree(version), so only within-batch dedup is
// done here.
// ConvertOptions controls optional content-addressed trajectory
// deduplication during conversion. The zero value preserves exact legacy
// behavior.
type ConvertOptions struct {
	Trajectory trajectory.Config
	Seen       *trajectory.SeenStore
	// Gate must be open for any span to be extracted. Nil is closed: rows
	// are byte-identical to dedup off whatever Trajectory says.
	Gate trajectory.DedupGate
	// BillingKey is the request's usage event key (made of its single trace
	// id and its span ids, or "" for a request with several traces). Items are classified
	// for its committer token (trajectory.SeenCommitterToken), so an item
	// earns credit only when a different billing key committed it.
	BillingKey string
}

// ConvertResult bundles the converted span rows with their curated dimension
// identities, deduplicated trajectory items + inline fallbacks, and exact
// dedup-aware storage accounting.
type ConvertResult struct {
	Rows       []map[string]any
	Identities *curatedwriter.Batch
	Trajectory *trajectory.Batch
	Usage      trajectory.UsageReport
	// SentinelNameSpans counts dedup spans left unextracted because a
	// producer attribute carries a compaction sentinel's name.
	SentinelNameSpans int
}

func ConvertWithIdentities(ctx context.Context, traces ptrace.Traces, pricer Pricer) ([]map[string]any, *curatedwriter.Batch, error) {
	res, err := ConvertWithOptions(ctx, traces, pricer, ConvertOptions{})
	if err != nil {
		return nil, nil, err
	}
	return res.Rows, res.Identities, nil
}

// ConvertWithOptions walks an OTLP Traces payload once and produces span rows,
// curated identities, Phase 1 deduplicated trajectory items (with automatic
// inline fallback snapshots), and exact storage-billing metrics.
func ConvertWithOptions(ctx context.Context, traces ptrace.Traces, pricer Pricer, opts ConvertOptions) (ConvertResult, error) {
	if reason := normalization.IngestionHold(traces); reason != "" {
		return ConvertResult{}, fmt.Errorf("%s", reason)
	}
	normalization.Prepare(traces)
	cfg := opts.Trajectory
	if !cfg.Normalized() {
		// Normally normalized once at startup (server.WithTrajectory); the
		// normalized config is shared read-only by every request.
		cfg = cfg.Normalize()
	}
	// One gate read per request: every span of the request sees the same
	// answer. The drain re-checks before writing pointer rows.
	dedupOpen := cfg.Active() && opts.Gate != nil && opts.Gate.Open()

	rows := make([]map[string]any, 0, traces.SpanCount())
	ids := curatedwriter.NewBatch()
	var trajBatch *trajectory.Batch
	var allTrajItems []trajectory.Item
	dedupApplied := false

	var report trajectory.UsageReport
	sentinelNameSpans := 0
	var projectSet map[string]struct{}
	if dedupOpen {
		projectSet = make(map[string]struct{}, 1)
	}

	simHeaderSecret := strings.TrimSpace(os.Getenv(simulationHeaderSecretEnv))
	allowUnsignedSimHeader := parseBoolEnv(os.Getenv(simulationHeaderAllowUnsignedEnv))

	rss := traces.ResourceSpans()
	traceSimByKey := collectBatchSimulationState(rss, simHeaderSecret, allowUnsignedSimHeader)

	for i := 0; i < rss.Len(); i++ {
		rs := rss.At(i)
		resourceAttrs := flattenAttrs(rs.Resource().Attributes())
		serviceName := stringAttr(rs.Resource().Attributes(), "service.name", "")
		projectID := stringAttr(rs.Resource().Attributes(), "fi.project_id", "")
		orgID := stringAttr(rs.Resource().Attributes(), "fi.org_id", "")
		// `fi.semconv` lets producers tag which semantic convention they
		// emitted (openinference / openllmetry / langfuse / fi_native /
		// otel_genai). Used downstream for filtering and debugging.
		semconv := stringAttr(rs.Resource().Attributes(), "fi.semconv", "")
		// `project_type` ("observe" / "experiment") is the SDK-set resource
		// attribute (fi_instrumentation). Used ONLY to gate the deterministic
		// end_user_id stamp, mirroring Django's `project.trace_type ==
		// "observe"` gate (create_otel_span.py). Empty when the producer
		// didn't tag it (legacy SDKs) — see the gating note in spanToRow.
		projectType := stringAttr(rs.Resource().Attributes(), resAttrProjectTy, "")
		fromOpenRouter := isOpenRouterResource(rs, serviceName)
		dedupProject := dedupOpen && cfg.EnabledForProject(projectID)

		sss := rs.ScopeSpans()
		for j := 0; j < sss.Len(); j++ {
			scope := sss.At(j)
			ss := scope.Spans()
			for k := 0; k < ss.Len(); k++ {
				span := ss.At(k)
				traceID := traceIDToUUIDString(span.TraceID())
				var traceSim traceSimState
				if traceID != "" && traceID != zeroUUIDString {
					traceSim = traceSimByKey[traceSimKey{projectID: projectID, traceID: traceID}]
				} else {
					headerMarked, headerRunID, _ := detectForwardedSimulationHeader(
						span.Attributes(),
						simHeaderSecret,
						allowUnsignedSimHeader,
					)
					if headerMarked {
						traceSim.promoteHeader = true
						traceSim.headerRunID = headerRunID
						traceSim.suppressID = true
					}
				}
				row, identity, content, err := spanToRow(ctx, span, projectID, orgID, serviceName, semconv, projectType, resourceAttrs, fromOpenRouter, pricer, traceSim)
				if err != nil {
					return ConvertResult{}, fmt.Errorf("span %s: %w", span.SpanID().String(), err)
				}
				origInput, origOutput := content.input, content.output
				// collectTrace runs against the original lossless input/output
				// BEFORE Phase 1 replaces spans.input/output with 512B previews,
				// because trace-level evals read traces.input/output directly.
				curatedRoot := collectTraceWithIO(ids, row, projectID, origInput, origOutput)
				if dedupOpen {
					if pid, _ := row["project_id"].(string); pid != "" {
						projectSet[pid] = struct{}{}
					}
				}

				if dedupProject && hasSentinelNamedAttr(row) {
					// A producer attribute named like a compaction sentinel
					// would be read as one: the span is not extracted, so
					// its row is the dedup-off row.
					sentinelNameSpans++
				} else if dedupProject {
					pid, _ := row["project_id"].(string)
					tid, _ := row["trace_id"].(string)
					sid, _ := row["trace_session_id"].(string)
					ext := trajectory.ExtractSpan(pid, sid, tid, origInput, origOutput, cfg.PreviewMaxBytes)
					if ext.Applied {
						dedupApplied = true
						if trajBatch == nil {
							trajBatch = trajectory.NewBatch()
						}
						fb := trajectory.SpanFallback{Row: row, OrigInput: origInput, OrigOutput: origOutput}
						// Only the attributes_extra copy of an extracted side
						// leaves the span; attrs_string and every other
						// attribute (flattened llm.input_messages.*,
						// gen_ai.prompt.N.* and so on) stay as on dev.
						fb.PromotedInput, fb.PromotedOutput = compactExtractedSides(row, content, ext)
						row["input"] = ext.InputPreview
						row["output"] = ext.OutputPreview
						row["input_item_hashes"] = ext.InputHashes
						row["output_item_hashes"] = ext.OutputHashes
						row["tool_def_hashes"] = ext.ToolDefHashes
						row["item_scope_id"] = ext.ItemScopeID
						row["payload_encoding"] = trajectory.EncodingItemsV1
						row["payload_envelope"] = ext.EnvelopeJSON
						trajBatch.AddFallback(fb)

						// Storage credit: the bytes of the raw request that
						// are no longer stored. That is an extracted side
						// whose attribute copy was removed, counted once as
						// raw carries it (the spans.input column copy was
						// never billed). A side whose content stays in
						// attrs_string, or that was not extracted, is still
						// stored and earns nothing. Neither does a root span
						// whose full input/output is copied into the curated
						// traces table: that copy is stored.
						inCredit := promotedCredit(span, fb.PromotedInput, origInput)
						outCredit := promotedCredit(span, fb.PromotedOutput, origOutput)
						report.PromotedCopyBytes += inCredit + outCredit
						if !curatedRoot {
							report.OrigExtractedBytes += inCredit + outCredit
						}
						if ext.InputApplied {
							report.KeptSpanOverheadBytes += int64(len(ext.InputPreview))
						}
						if ext.OutputApplied {
							report.KeptSpanOverheadBytes += int64(len(ext.OutputPreview))
						}
						report.KeptSpanOverheadBytes += int64(len(ext.ItemScopeID)) + int64(len(ext.EnvelopeJSON)) +
							stringSliceBytes(ext.InputHashes) + stringSliceBytes(ext.OutputHashes) + stringSliceBytes(ext.ToolDefHashes)
						allTrajItems = append(allTrajItems, ext.Items...)
					}
				}

				if curatedRoot {
					report.CuratedCopyBytes += int64(len(origInput) + len(origOutput))
				}
				rows = append(rows, row)
				identity.addTo(ids)
			}
		}
	}

	// Propagate non-empty SDK tag.tags from any span (including child spans)
	// onto the batch's curated Trace row so trace-level Tag filters find SDK tags
	// without unindexed span-table scans.
	for _, r := range rows {
		tags, _ := r["tags"].(string)
		if tags == "" || tags == "[]" {
			continue
		}
		pid, _ := r["project_id"].(string)
		tid, _ := r["trace_id"].(string)
		if pid != "" && tid != "" {
			ids.AddTraceTags(pid, tid, tags)
		}
	}

	report.DedupApplied = dedupApplied
	if dedupApplied {
		report.ProjectIDs = sortedCapped(projectSet, trajectory.MaxUsageProjectIDs)
	}
	if len(allTrajItems) > 0 {
		check := classifyItems(ctx, opts.Seen, allTrajItems, opts.BillingKey)
		for _, d := range check.Decisions {
			n := int64(len(d.Item.Content))
			switch d.Class {
			case trajectory.SeenNew:
				report.NewItems++
				report.NewItemBytes += n
				report.ItemMetaBytes += trajectory.ItemRowMetaBytes(d.Item)
			case trajectory.SeenReuseSelf:
				report.SelfReusedItems++
				report.ReusedItems++
				report.SelfReusedBytes += n
				report.ItemMetaBytes += trajectory.ItemRowMetaBytes(d.Item)
			case trajectory.SeenRefresh:
				report.RefreshItems++
				report.RefreshItemBytes += n
			default: // ReuseOther, Duplicate
				report.ReusedItems++
				report.ReusedItemBytes += n
			}
		}
		for _, it := range check.CommitItems() {
			trajBatch.AddItem(it)
		}
	}

	return ConvertResult{
		Rows:              rows,
		Identities:        ids,
		Trajectory:        trajBatch,
		Usage:             report,
		SentinelNameSpans: sentinelNameSpans,
	}, nil
}

// collectTrace derives the `traces` identity from a ROOT span (no parent) — the
// collector is the sole `traces` writer for direct-to-collector traffic. One row
// per trace, columns read off the already-built span `row`. `rawProjectID` is the
// UNcoalesced `fi.project_id`: gate on it being a valid UUID, since coalesceUUID
// stamps a RANDOM project_id for an unauthenticated producer and a traces row
// keyed on a random project resolves to nothing.
func collectTrace(ids *curatedwriter.Batch, row map[string]any, rawProjectID string) {
	input, _ := row["input"].(string)
	output, _ := row["output"].(string)
	collectTraceWithIO(ids, row, rawProjectID, input, output)
}

// collectTraceWithIO adds the root span's traces row, with input and output
// as given, and reports whether it did.
func collectTraceWithIO(ids *curatedwriter.Batch, row map[string]any, rawProjectID, input, output string) bool {
	if parent, _ := row["parent_span_id"].(string); parent != "" {
		return false // not the root — the root span of this trace writes the row
	}
	// Key on the CANONICAL project (lowercase-dashed, as end_users / the app mirror
	// use) so a noncanonical producer id can't drift project_id for a co-owned
	// trace; also rejects an orphan span whose project coalesceUUID randomized.
	pid, ok := canonicalUUID(rawProjectID)
	if !ok {
		return false // orphan span (no real project) — nothing to resolve to
	}
	traceID, _ := row["trace_id"].(string)
	// A zero trace id formats to all-zeros (never ""); skip it, else every
	// malformed trace collapses onto one trace_dict entry → last-writer's project.
	if traceID == "" || traceID == zeroUUIDString {
		return false
	}
	// No/zero StartTimestamp yields _version 0 and a 1970 created_at. `traces` is
	// PARTITION BY toYYYYMM(created_at) with partition-local RMT dedup, so a 1970
	// row never merges with the app's real-month row, and version-0 loses every
	// merge. Skip the poisoned trace.
	version, ok := row["_version"].(uint64)
	if !ok || version == 0 {
		return false
	}
	name, _ := row["name"].(string)
	createdAt, _ := row["start_time"].(string)
	t := curatedwriter.Trace{
		ID:        traceID,
		ProjectID: pid,
		Name:      name,
		Input:     input,
		Output:    output,
		CreatedAt: createdAt,
		// Cap at ingest wall-clock so a future-skewed producer clock can't outrank
		// the app mirror's time.time_ns() version for a co-owned trace. Doesn't stop
		// a late span un-deleting a soft-deleted trace (inherent dual-writer+RMT).
		Version: min(version, uint64(time.Now().UTC().UnixNano())),
	}
	if sid, ok := row["trace_session_id"].(string); ok {
		t.SessionID = sid // nil (no session) stays "" → NULL
	}
	if vid, ok := row["project_version_id"].(string); ok {
		t.ProjectVersionID = vid
	}
	if tags, ok := row["tags"].(string); ok && tags != "" && tags != "[]" {
		t.Tags = tags
	}
	ids.AddTrace(t)
	return true
}

// promotedCredit is the credit for one compacted side: its bytes as the raw
// request carries them, once. A string side is its value; a non-string side
// (the column holds its JSON encoding) is no more than the OTLP encoding of
// the attribute, so the credit never exceeds what raw carried. nil p (the
// side's attribute copy was not removed) earns nothing.
func promotedCredit(span ptrace.Span, p *trajectory.PromotedAttr, content string) int64 {
	if p == nil {
		return 0
	}
	n := int64(len(content))
	v, ok := span.Attributes().Get(p.Key)
	if !ok {
		return 0
	}
	if v.Type() == pcommon.ValueTypeStr {
		return min(n, int64(len(v.Str())))
	}
	return min(n, attrProtoBytes(p.Key, v))
}

// attrProtoBytes is the OTLP protobuf size of one span attribute (its
// KeyValue entry, key included).
func attrProtoBytes(key string, v pcommon.Value) int64 {
	td := ptrace.NewTraces()
	sp := td.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	m := &ptrace.ProtoMarshaler{}
	base := m.TracesSize(td)
	v.CopyTo(sp.Attributes().PutEmpty(key))
	return int64(m.TracesSize(td) - base)
}

// classifyItems classifies a request's items for its billing key. Without a
// seen store, only repeats within the request are reused.
func classifyItems(ctx context.Context, seen *trajectory.SeenStore, items []trajectory.Item, billingKey string) trajectory.SeenCheck {
	if seen != nil {
		return seen.Check(ctx, items, trajectory.SeenCommitterToken(billingKey))
	}
	return trajectory.CheckWithinRequest(items, trajectory.SeenCommitterToken(billingKey))
}

// sortedCapped returns the set's members sorted, at most n of them.
func sortedCapped(set map[string]struct{}, n int) []string {
	out := make([]string, 0, len(set))
	for k := range set {
		out = append(out, k)
	}
	sort.Strings(out)
	if len(out) > n {
		out = out[:n]
	}
	return out
}

// spanToRow does the per-span conversion. Keeping this in one function
// makes it grep-friendly when a column is added: search for the column name
// and you find the one place it's populated.
//
// It also returns the span's CURATED dimension identity (spanIdentity) so the
// caller can collect the distinct end_users / trace_sessions for this batch.
// The identity's end_user_id / trace_session_id are the SAME values stamped
// onto the span row below — computed once, reused for both.
func spanToRow(
	ctx context.Context,
	span ptrace.Span,
	projectID, orgID, serviceName, semconv, projectType string,
	resourceAttrs map[string]any,
	fromOpenRouter bool,
	pricer Pricer,
	traceSim traceSimState,
) (map[string]any, spanIdentity, spanContent, error) {
	// Pre-allocate destination maps. Sizing is a heuristic — typical LLM
	// spans have 20-50 attrs, but customer-instrumented spans run smaller.
	attrsStr := make(map[string]string, 16)
	attrsNum := make(map[string]float64, 8)
	attrsBool := make(map[string]uint8, 4)
	overflow := make(map[string]any, 4)

	adapter.DeriveSkillRead(span, attrsStr)
	adapter.Split(span.Attributes(), attrsStr, attrsNum, attrsBool, overflow)
	hot := adapter.DeriveHotKeys(attrsStr, attrsNum)

	// Cost — Django _convert_single_span parity: a user-supplied
	// gen_ai.cost.*/llm.cost.* value (already promoted onto hot.Cost, even an
	// explicit 0) wins; otherwise price from tokens (per-org CustomAIModel,
	// then the litellm table via the injected Pricer). A sender's billed
	// gen_ai.usage.*_cost (OpenRouter Broadcast) counts as user-supplied when
	// no gen_ai.cost.*/llm.cost.* key is present. Each span is priced on its
	// own attributes only, so a root that carries no cost or usage keys adds
	// nothing to the trace total. OpenRouter traffic (a Broadcast export, or
	// any span whose provider is "openrouter", such as traceAI calling
	// OpenRouter) is priced with OpenRouter's own rate for its model slug
	// when that slug has no exact key.
	cost := hot.Cost
	nonAdditive := normalization.NonAdditive(span.Attributes())
	qualifiedProfile := attrsStr["fi.normalization.profile"] != ""
	hasTokenUsage := hot.PromptTokens > 0 || hot.CompletionTokens > 0 || hot.TotalTokens > 0
	trackCost := nonAdditive || qualifiedProfile || (resolveObservationType(attrsStr) == "llm" && hasTokenUsage)
	if nonAdditive {
		cost = 0
	}
	// Two-count pricing cannot account for separately billed cache or reasoning
	// units. For qualified native producers, retain the observed usage but mark
	// monetary coverage unknown rather than manufacturing an uncached USD price.
	// Explicit reported USD (including zero) still takes precedence. Unqualified
	// legacy producers keep their existing compatibility path.
	unknownDetailedCost := false
	if qualifiedProfile && !nonAdditive && !hot.CostUserSet {
		unknownDetailedCost = hasDetailedUsageAttr(span.Attributes(), attrsStr, attrsNum)
	}
	// estimated is earned by this conversion's own pricer result, never taken
	// from an incoming fi.cost.kind: a span the pricer skipped (detailed usage)
	// or could not price stays unknown whatever label the sender sent.
	priced := false
	if !nonAdditive && !hot.CostUserSet && !unknownDetailedCost && pricer != nil {
		// A project with PII redaction on had its model and provider values
		// scrubbed before conversion. Price its spans from the names saved
		// before the scrub; the model and provider columns keep the scrubbed
		// values.
		model := hot.Model
		viaOpenRouter := fromOpenRouter || adapter.ProviderIs(attrsStr, openRouterName)
		if saved, ok := pricingname.SavedNamesFrom(ctx).Lookup(projectID, span.TraceID(), span.SpanID()); ok {
			model = saved.Model()
			viaOpenRouter = fromOpenRouter || saved.ProviderIs(openRouterName)
		}
		// Price at the span's own time: its start, else its end, else none
		// (the pricer then reads the clock). Test the raw timestamp: a zero
		// one reads as 1970 through AsTime, which would pick the oldest row.
		if span.StartTimestamp() != 0 {
			ctx = pricingname.WithPricedAt(ctx, span.StartTimestamp().AsTime())
		} else if span.EndTimestamp() != 0 {
			ctx = pricingname.WithPricedAt(ctx, span.EndTimestamp().AsTime())
		}
		var c float64
		var ok bool
		if viaOpenRouter {
			c, ok = pricer.OpenRouterTokenCost(ctx, orgID, model, hot.PromptTokens, hot.CompletionTokens, projectID)
		} else {
			c, ok = pricer.TokenCost(ctx, orgID, model, hot.PromptTokens, hot.CompletionTokens, projectID)
		}
		// Only a finite, nonnegative amount is a price: a finite rate times
		// many tokens can overflow, and such a row could not be encoded.
		if ok && !math.IsNaN(c) && !math.IsInf(c, 0) && c >= 0 {
			cost = c
			priced = true
		}
	}
	if trackCost {
		// The derived label is the only one: a sender's non-string
		// fi.cost.kind would otherwise override it when the maps are merged.
		delete(attrsNum, "fi.cost.kind")
		delete(attrsBool, "fi.cost.kind")
		delete(overflow, "fi.cost.kind")
		switch {
		case !nonAdditive && hot.CostUserSet:
			attrsStr["fi.cost.kind"] = "provider_reported"
		case priced:
			attrsStr["fi.cost.kind"] = "estimated"
		default:
			attrsStr["fi.cost.kind"] = "unknown"
		}
	}

	startNanos := span.StartTimestamp().AsTime()
	endNanos := span.EndTimestamp().AsTime()
	var endTime any
	var latencyMs int32
	if !endNanos.IsZero() {
		endTime = formatDateTime64(endNanos)
		// CH 25.3 stores latency_ms as Int32, capping at ~24.8 days.
		// Clamp defensively — a 25-day span is almost certainly corrupt
		// (forgot to call Finish()) and we'd rather log a max value than
		// overflow silently.
		ms := endNanos.Sub(startNanos).Milliseconds()
		if ms < 0 {
			ms = 0
		} else if ms > int64(^uint32(0)>>1) {
			ms = int64(^uint32(0) >> 1)
		}
		latencyMs = int32(ms)
	}

	// trace_id is the 16-byte OTel value, but PG `tracer_trace.id` is a UUID
	// and the migration backfill lands it as the 36-char DASHED uuid string in
	// `spans`/`traces`. We must match that exactly: live spans have to join the
	// backfilled history on trace_id, and spans.trace_name resolves the trace
	// name via toUUID(trace_id) against trace_dict (v2 schema 015) — toUUID()
	// only parses the dashed form. `span.TraceID().String()` emits 32-char hex
	// (no dashes), so we format the bytes as a dashed UUID instead.
	//
	// span_id / parent_span_id are 8-byte values stored as 16-char hex — that
	// already matches PG `tracer_observation_span.id`, so leave them as-is.
	traceID := traceIDToUUIDString(span.TraceID())
	spanID := strings.ToLower(span.SpanID().String())
	parentID := ""
	if !span.ParentSpanID().IsEmpty() {
		parentID = strings.ToLower(span.ParentSpanID().String())
	}

	// observation_type: resolved across SDK conventions, lowercased + validated
	// (the read layer filters lowercase, so uppercasing would hide spans). An
	// OpenRouter Broadcast span that names no kind is a "chain"; any other
	// sender's stays "unknown".
	observationType := resolveObservationType(attrsStr)
	if observationType == observationTypeUnknown && fromOpenRouter {
		observationType = openRouterUntypedSpanType
	}
	if liveKitJobRoot(observationType, parentID, span.Name(), attrsStr) {
		observationType = observationTypeConversation
	}

	// Inputs/outputs: the first non-empty content key in inputContentKeys /
	// outputContentKeys. OpenInference `input.value` / `output.value` still
	// win; the GenAI keys after them fill spans that only carry those
	// (OpenRouter Broadcast, plain OTel GenAI). spanToRow changes no
	// attribute: the dedup path decides, after extraction, which attribute
	// copy leaves the row (compactExtractedSides).
	input, inKey, inWasJSON := contentValueWithSource(attrsStr, overflow, inputContentKeys)
	output, outKey, outWasJSON := contentValueWithSource(attrsStr, overflow, outputContentKeys)
	content := spanContent{input: input, output: output}
	content.in = newContentSource(attrsStr, overflow, inKey, inWasJSON)
	content.out = newContentSource(attrsStr, overflow, outKey, outWasJSON)

	// CH-derived dimensions (P3b step2): stamp the DETERMINISTIC end_user_id /
	// trace_session_id so collector-written spans unify with the read-side
	// remap WITHOUT a hot-path PG get_or_create. Byte-exact mirror of the
	// Django stamp (futureagi/tracer/utils/create_otel_span.py +
	// services/clickhouse/v2/deterministic_id.py). Both columns are
	// Nullable(UUID) (schema 002_spans_v2.sql) — nil when the gating signal is
	// absent, so JSONEachRow lands a SQL NULL.
	//
	// P3b step2 HALF 2: spanIdentity computes the ids ONCE and also carries the
	// CURATED fields (user_id / normalized user_id_type / hash / metadata /
	// external_session_id) so curatedwriter can mirror the end_users /
	// trace_sessions RMTs keyed by the SAME id. The span columns below read the
	// ids straight off this identity — no second derivation.
	// Promote verified forwarded HTTP simulation headers (captured by OTel HTTP
	// instrumentation on external endpoints) across every span of that trace in
	// the batch so ClickHouse readers and Error Feed suppression see one uniform
	// mark, and suppress end_user / session writes across the whole trace.
	// Resource-marked spans leave attrs_string untouched.
	if traceSim.promoteHeader {
		if attrsStr[resAttrSimulationOrigin] == "" {
			attrsStr[resAttrSimulationOrigin] = simulationOriginValue
		}
		if traceSim.headerRunID != "" && attrsStr[spanAttrSimulationRunID] == "" {
			attrsStr[spanAttrSimulationRunID] = traceSim.headerRunID
		}
	}

	_, resourceMarked := resourceAttrs[resAttrSimulationOrigin]
	_, spanCallMarked := attrsStr[spanAttrSimulationCallID]

	var identity spanIdentity // zero value: both id columns nil, addTo writes no identity rows
	if !traceSim.suppressID && !resourceMarked && !spanCallMarked {
		identity = newSpanIdentity(span.Attributes(), projectID, orgID, projectType)
	}
	endUserID := identity.endUserColumn()
	traceSessionID := identity.sessionColumn()

	versionNanos := uint64(0)
	if startNanos.UnixNano() != 0 {
		versionNanos = uint64(time.Now().UTC().UnixNano())
	}

	row := map[string]any{
		"project_id":        coalesceUUID(projectID),
		"observation_type":  observationType,
		"service_name":      serviceName,
		"start_time":        formatDateTime64(startNanos),
		"trace_id":          traceID,
		"id":                spanID,
		"parent_span_id":    parentID,
		"name":              span.Name(),
		"end_time":          endTime,
		"latency_ms":        latencyMs,
		"org_id":            nullableUUID(orgID),
		"end_user_id":       endUserID,      // Nullable(UUID); nil → SQL NULL
		"trace_session_id":  traceSessionID, // Nullable(UUID); nil → SQL NULL
		"status":            statusString(span.Status().Code()),
		"status_message":    span.Status().Message(),
		"model":             hot.Model,
		"provider":          hot.Provider,
		"gen_ai_system":     hot.GenAISystem,
		"gen_ai_operation":  hot.GenAIOperation,
		"operation_name":    hot.OperationName,
		"prompt_tokens":     hot.PromptTokens,
		"completion_tokens": hot.CompletionTokens,
		"total_tokens":      hot.TotalTokens,
		"cost":              cost,
		"attrs_string":      attrsStr,
		"attrs_number":      attrsNum,
		"attrs_bool":        attrsBool,
		"attributes_extra":  overflow,
		"resource_attrs":    resourceAttrs,
		"metadata":          map[string]any{}, // reserved; collectors may inject
		"input":             input,
		"output":            output,
		"tags":              spanTagsJSON(span.Attributes()),
		"span_events":       spanEventsJSON(span.Events()),
		"semconv_source":    semconv,
		"_version":          versionNanos,
		"is_deleted":        uint8(0),
	}
	// Only the auth stamp populates this; raw SDK input stays in resource_attrs.
	versionID, _ := resourceAttrs["fi.project_version_id"].(string)
	versionID, _ = canonicalUUID(versionID)
	row["project_version_id"] = nullableUUID(versionID)
	return row, identity, content, nil
}

// spanContent is a span's input/output column values and the attribute each
// came from.
type spanContent struct {
	input, output string
	in, out       contentSource
}

// contentSource names the attribute a content column was read from. overflow
// reports that it lives in attributes_extra (the overflow tier); wasJSON that
// its value is not a string and the column holds its JSON encoding.
type contentSource struct {
	key      string
	overflow bool
	wasJSON  bool
}

// newContentSource records where contentValueWithSource found key: in
// attrs_string when it holds a non-empty string there (checked first), else
// in the overflow tier.
func newContentSource(attrsStr map[string]string, overflow map[string]any, key string, wasJSON bool) contentSource {
	if key == "" {
		return contentSource{}
	}
	_, inOverflow := overflow[key]
	return contentSource{key: key, overflow: inOverflow && attrsStr[key] == "", wasJSON: wasJSON}
}

// compactExtractedSides removes, for each side ExtractSpan extracted, the
// attributes_extra copy of the side's content and writes that side's
// sentinels; readers restore the attribute from the hydrated column. Nothing
// else is touched: a side that was not extracted, or whose content came from
// attrs_string, keeps the dedup-off attributes, and attrs_string is never
// changed. Spans carrying a sentinel-named attribute never get here
// (hasSentinelNamedAttr).
func compactExtractedSides(row map[string]any, c spanContent, ext trajectory.ExtractionResult) (in, out *trajectory.PromotedAttr) {
	extra, ok := row["attributes_extra"].(map[string]any)
	if !ok {
		return nil, nil
	}
	if ext.InputApplied && c.in.overflow {
		in = trajectory.CompactPromoted(extra, c.in.key, c.in.wasJSON, true)
	}
	if ext.OutputApplied && c.out.overflow {
		out = trajectory.CompactPromoted(extra, c.out.key, c.out.wasJSON, false)
	}
	return in, out
}

// hasSentinelNamedAttr reports whether a producer attribute of row carries
// the name of a compaction sentinel, in attrs_string or attributes_extra.
func hasSentinelNamedAttr(row map[string]any) bool {
	extra, _ := row["attributes_extra"].(map[string]any)
	attrs, _ := row["attrs_string"].(map[string]string)
	return trajectory.HasSentinelKey(extra) || trajectory.HasSentinelKey(attrs)
}

// spanIdentity is the per-span CURATED dimension identity (P3b step2 HALF 2):
// the deterministic end_user_id / trace_session_id AND the curated fields that
// back the CH `end_users` / `trace_sessions` RMT rows. It is computed ONCE per
// span by newSpanIdentity and reused for BOTH the span columns (endUserColumn /
// sessionColumn) and the curated row mapping (curatedwriter) — so the id on the
// row is byte-identical to the id on the span and the user_id_type on the row
// is the SAME normalized value that seeded the id's key.
//
// Each half is independently optional (gated separately, mirroring Django): a
// span may stamp an end_user but no session, or vice versa. hasEndUser /
// hasSession say which halves are populated; the *ID fields are the canonical
// lowercase-dashed deterministic ids when present.
type spanIdentity struct {
	hasEndUser bool
	endUserID  string // deterministic end_user_id (canonical UUID string)
	// Curated end_users fields — captured from the SAME gate that produced
	// endUserID, so they describe exactly that id.
	projectID  string // canonical lowercase-dashed (the id's key project)
	orgID      string // canonical lowercase-dashed (the id's key org)
	userID     string // raw user.id, AsString()-coerced (Python f-string str())
	userIDType string // NORMALIZED type or "" sentinel — SAME value seeding endUserID
	userIDHash string // user.id.hash pass-through (empty when absent)
	metadata   string // user.metadata as JSON text ('{}' when absent)

	hasSession        bool
	sessionID         string // deterministic trace_session_id (canonical UUID string)
	externalSessionID string // session.id value the id was computed from
	sessionProjectID  string // canonical project of the session id
}

// newSpanIdentity computes a span's CURATED identity: the deterministic ids +
// curated fields, gated EXACTLY like the Django stamp
// (futureagi/tracer/utils/create_otel_span.py + .../otel.py end_user block).
//
// END_USER gate (byte-exact mirror of create_otel_span.py L78-99 composed with
// otel.py L846-854):
//
//	if attributes.get(USER_ID):                              # truthy user.id
//	    end_user = {"user_id": ..., "user_id_type": get_user_id_type(...),
//	                "user_id_hash": ..., "metadata": ...}
//	if end_user["user_id"] is not None and project.trace_type == "observe":
//	    eu_id = deterministic_end_user_id(project.id, org_id, user_id, user_id_type)
//
//	  - project_type must be "observe" (mirrors `project.trace_type ==
//	    "observe"`). The collector has no PG, so it uses the SDK-set resource
//	    `project_type` hint. fi_instrumentation always sets it; a non-FI
//	    producer that omits it conservatively does NOT stamp.
//	  - project_id and org_id must parse (the converter's coalesceUUID random
//	    fallback must NOT seed an id; we check the raw projectID/orgID here).
//	  - user.id must be present AND truthy (Python's `if attributes.get(USER_ID):`
//	    — empty-string / numeric-zero are falsy and produce no end_user).
//
// SESSION gate (mirror of otel.py session_name_from_attributes, used by
// create_otel_span.py and trace_ingestion.py):
//
//	session_name = session_name_from_attributes(attributes)
//	if session_name is not None:
//	    ts_id = deterministic_trace_session_id(project.id, session_name)
//
//	  - An ABSENT session.id does not stamp. A PRESENT session.id stamps unless
//	    normalization.NoSession says it means "no session": an empty string,
//	    an int or double 0, false, or a valueless attribute. The strings "0"
//	    and "false" still stamp. No project_type gate (Django stamps the
//	    session for any project type; only end_user is observe-gated).
//
// The user.id / session.id values are coerced with AsString() so a numeric id
// matches Python's f-string str() (and never loses precision via the float64
// attrs_number tier). user.id.type is normalized + sentinel-mapped exactly like
// Python — see normalizeUserIDType, the SINGLE normalization shared between the
// id key and the curated row.
func newSpanIdentity(attrs pcommon.Map, projectID, orgID, projectType string) spanIdentity {
	var id spanIdentity

	// ── end_user half ──────────────────────────────────────────────────────
	// Canonicalize project_id / org_id to the lowercase-dashed form Python's
	// str(uuid.UUID) / PG's UUID text produced when the FROZEN ids were
	// derived. fi.project_id / fi.org_id are already that shape in practice
	// (the gateway sets them from the PG UUID), so this is a no-op there — but
	// it makes the key byte-match the contract even if a producer sent an
	// uppercase / braced form, and refuses to stamp a malformed-key id.
	if projectType == projectTypeObserve {
		if pid, ok := canonicalUUID(projectID); ok {
			if oid, ok := canonicalUUID(orgID); ok {
				if v, ok := attrs.Get(attrUserID); ok && isTruthyAttr(v) {
					userID := v.AsString()
					userIDType := normalizeUserIDType(attrs)
					id.hasEndUser = true
					id.endUserID = detid.EndUserID(pid, oid, userID, userIDType).String()
					id.projectID = pid
					id.orgID = oid
					id.userID = userID
					id.userIDType = userIDType
					id.userIDHash = userIDHashAttr(attrs)
					id.metadata = userMetadataText(attrs)
				}
			}
		}
	}

	// ── session half (independent gate; no project_type requirement) ────────
	if pid, ok := canonicalUUID(projectID); ok {
		if v, ok := attrs.Get(attrSessionID); ok && !normalization.NoSession(v) {
			name := v.AsString()
			id.hasSession = true
			id.sessionID = detid.TraceSessionID(pid, name).String()
			id.externalSessionID = name
			id.sessionProjectID = pid
		}
	}

	return id
}

// endUserColumn returns the value for the span's Nullable(UUID) `end_user_id`
// column: the deterministic id string when an end_user was stamped, else nil
// (→ SQL NULL via JSONEachRow). Reads the id computed in newSpanIdentity — the
// column and the curated row share one derivation.
func (id spanIdentity) endUserColumn() any {
	if !id.hasEndUser {
		return nil
	}
	return id.endUserID
}

// sessionColumn returns the value for the span's Nullable(UUID)
// `trace_session_id` column: the deterministic id string when a session was
// stamped, else nil (→ SQL NULL).
func (id spanIdentity) sessionColumn() any {
	if !id.hasSession {
		return nil
	}
	return id.sessionID
}

// addTo pushes this span's stamped curated identities into the per-batch
// collector. Each half is added only when it was stamped (same gate as the
// span columns), so a row contributes an end_user iff its span got a non-NULL
// end_user_id, and a session iff its span got a non-NULL trace_session_id — the
// EXACT gate the task requires. The Batch dedups within the batch by id.
//
// The curatedwriter.EndUser / Session are filled straight from the identity's
// already-computed fields: EndUserID is the SAME id stamped on the span column,
// and UserIDType is the SAME normalized value (the converter's
// normalizeUserIDType) that seeded that id — there is no re-derivation here.
func (id spanIdentity) addTo(b *curatedwriter.Batch) {
	if id.hasEndUser {
		b.AddEndUser(curatedwriter.EndUser{
			ProjectID:      id.projectID,
			EndUserID:      id.endUserID,
			OrganizationID: id.orgID,
			UserID:         id.userID,
			UserIDType:     id.userIDType,
			UserIDHash:     id.userIDHash,
			Metadata:       id.metadata,
		})
	}
	if id.hasSession {
		b.AddSession(curatedwriter.Session{
			ProjectID:         id.sessionProjectID,
			TraceSessionID:    id.sessionID,
			ExternalSessionID: id.externalSessionID,
		})
	}
}

// userIDHashAttr reads `user.id.hash` (SpanAttributes.USER_ID_HASH) as a
// pass-through String, coercing absent to the empty string (the CH
// `end_users.user_id_hash` column is a non-null String DEFAULT empty). Mirrors
// Django otel.py L852 `attributes.get(USER_ID_HASH)` composed with
// curated_writer's `or ""`.
func userIDHashAttr(attrs pcommon.Map) string {
	v, ok := attrs.Get(attrUserIDHash)
	if !ok {
		return ""
	}
	return v.AsString()
}

// userMetadataText reads `user.metadata` (SpanAttributes.USER_METADATA) and
// renders it as the JSON text the CH `end_users.metadata` String column holds.
// Mirrors Django otel.py L853 `attributes.get(USER_METADATA, {})` composed with
// curated_writer._metadata_to_text: absent or an empty value → "{}" (Python
// drops an empty OTLP value, trace_ingestion._convert_attribute_items), a string
// is trusted as-is (the SDK serializes the dict before putting it on the span
// attribute), any other value is JSON-encoded.
func userMetadataText(attrs pcommon.Map) string {
	v, ok := attrs.Get(attrUserMetadata)
	if !ok || v.Type() == pcommon.ValueTypeEmpty {
		return "{}"
	}
	if v.Type() == pcommon.ValueTypeStr {
		return v.Str()
	}
	// Non-string (map/slice/number/bool) → JSON. AsRaw yields a Go-native
	// value; encode with HTML-escaping OFF so `<`/`>`/`&` stay literal —
	// byte-parity with Python's json.dumps(ensure_ascii=False) in
	// curated_writer._metadata_to_text and with chwriter's own encoder.
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v.AsRaw()); err != nil {
		return "{}"
	}
	// json.Encoder appends a trailing newline; trim it for a clean JSON scalar.
	return strings.TrimRight(buf.String(), "\n")
}

// canonicalUUID parses s and re-emits the canonical lowercase-dashed UUID
// string — the exact form Python's str(uuid.UUID) and PG's UUID text column
// produced when the frozen deterministic ids were derived. Returns ok=false
// for an empty or unparseable value so the caller declines to stamp (a NULL
// dimension is backfillable; a malformed-key id is corruption). A
// already-canonical input round-trips unchanged.
func canonicalUUID(s string) (string, bool) {
	if s == "" {
		return "", false
	}
	u, err := uuid.Parse(s)
	if err != nil {
		return "", false
	}
	return u.String(), true
}

// normalizeUserIDType mirrors futureagi/tracer/utils/otel.py get_user_id_type
// COMPOSED WITH deterministic_id.py's `user_id_type or ""` sentinel, returning
// the EXACT token that goes into the end_user_id key string:
//
//	get_user_id_type(None)        -> None  ; then `None or ""`  -> ""
//	get_user_id_type("")          -> "custom" (""!=None → case _) ; stays "custom"
//	get_user_id_type("email")     -> "email"
//	get_user_id_type("phone")     -> "phone"
//	get_user_id_type("uuid")      -> "uuid"
//	get_user_id_type("anything")  -> "custom"
//
// The ABSENT-vs-PRESENT-empty distinction is load-bearing: an ABSENT
// user.id.type → "" sentinel (consolidates with NULL-type history), but a
// PRESENT empty-string user.id.type → "custom". We therefore branch on the
// comma-ok presence flag, never on Go's zero-value "".
func normalizeUserIDType(attrs pcommon.Map) string {
	v, ok := attrs.Get(attrUserIDType)
	if !ok {
		// Absent → Python None → `None or ""` sentinel.
		return ""
	}
	raw := v.AsString()
	switch raw {
	case "email":
		return "email"
	case "phone":
		return "phone"
	case "uuid":
		return "uuid"
	default:
		// Present but not a known type (INCLUDING the empty string) → "custom".
		// "custom" is truthy so Python's `or ""` leaves it unchanged.
		return "custom"
	}
}

// isTruthyAttr mirrors Python truthiness of `attributes.get(USER_ID)` for the
// end_user extraction gate (`if attributes.get(USER_ID):`). A string is truthy
// iff non-empty; a number iff non-zero; a bool iff true; everything else
// (maps/slices/bytes) iff its string form is non-empty. Empty / zero / unset
// values are falsy and must NOT seed an end_user.
func isTruthyAttr(v pcommon.Value) bool {
	switch v.Type() {
	case pcommon.ValueTypeStr:
		return v.Str() != ""
	case pcommon.ValueTypeInt:
		return v.Int() != 0
	case pcommon.ValueTypeDouble:
		return v.Double() != 0
	case pcommon.ValueTypeBool:
		return v.Bool()
	case pcommon.ValueTypeEmpty:
		return false
	default:
		return v.AsString() != ""
	}
}

// jsonKey returns k as encoding/json writes it: every invalid UTF-8 byte
// becomes U+FFFD, one for one (strings.ToValidUTF8 would write one for a whole
// run). A valid key is returned as it is.
func jsonKey(k string) string {
	if utf8.ValidString(k) {
		return k
	}
	return string([]rune(k))
}

// flattenAttrs converts a pcommon.Map into a plain map[string]any. Resource
// attribute values are simple — strings, ints, bools — so this isn't the
// hot path that adapter.Split is.
//
// The map is written to a ClickHouse JSON column, which refuses the whole
// insert when an object repeats a key, so keys that JSON would write alike are
// one key here. Of those, a key sent as valid UTF-8 wins, else the first one
// sent. Maps and lists are stored as text, so their keys are not JSON paths.
func flattenAttrs(m pcommon.Map) map[string]any {
	out := make(map[string]any, m.Len())
	m.Range(func(k string, v pcommon.Value) bool {
		if key := jsonKey(k); key != k {
			if _, taken := out[key]; taken {
				return true
			}
			k = key
		}
		if adapter.IsFileReadKey(k) {
			return true
		}
		// A container that holds file-read evidence nested inside it is
		// stored without it; an unchanged value is stored as below.
		if adapter.IsFileReadContainer(k) {
			if text, keep, changed := adapter.FileReadContainerText(k, v); changed {
				if keep {
					out[k] = text
				}
				return true
			}
		} else if text, keep, changed := adapter.NestedFileReadText(k, v); changed {
			// Any other map or list is stored without the keys nested in
			// it that name the namespace or a container. Text that names
			// the namespace is stored cleaned when it reads as a JSON
			// object or list, dropped when it only looks like JSON, and
			// kept as sent when it is prose that mentions it.
			if keep {
				out[k] = text
			}
			return true
		}
		switch v.Type() {
		case pcommon.ValueTypeStr:
			out[k] = v.Str()
		case pcommon.ValueTypeBool:
			out[k] = v.Bool()
		case pcommon.ValueTypeInt:
			out[k] = v.Int()
		case pcommon.ValueTypeDouble:
			out[k] = v.Double()
		default:
			out[k] = v.AsString()
		}
		return true
	})
	return out
}

func stringAttr(m pcommon.Map, key, def string) string {
	v, ok := m.Get(key)
	if !ok {
		return def
	}
	if v.Type() == pcommon.ValueTypeStr {
		return v.Str()
	}
	return v.AsString()
}

func stringFromMap(m map[string]string, key string) string {
	if v, ok := m[key]; ok {
		return v
	}
	return ""
}

// inputContentKeys / outputContentKeys list, in precedence order, the
// attributes a span's prompt / completion content can arrive under. The first
// one with a non-empty value fills the CH `input` / `output` column.
//
//   - input.value / output.value: OpenInference and traceAI. Always first, so
//     spans that set it are stored exactly as before.
//   - span.input / span.output: OpenRouter Broadcast's generation span.
//   - gen_ai.prompt / gen_ai.completion: the older OTel GenAI content keys,
//     which OpenRouter Broadcast also sets.
//   - gen_ai.input.messages / gen_ai.output.messages: current OTel GenAI, a
//     JSON string of the messages.
//
// Only these exact keys are read. Indexed keys such as gen_ai.prompt.0.content
// (OpenLLMetry) and gen_ai.input.messages.0.message.role (traceAI's flattened
// messages) don't match.
var (
	inputContentKeys = []string{
		"input.value",
		"span.input",
		"gen_ai.prompt",
		"gen_ai.input.messages",
	}
	outputContentKeys = []string{
		"output.value",
		"span.output",
		"gen_ai.completion",
		"gen_ai.output.messages",
	}
)

// InputContentKeys returns a copy of the keys whose value can be written to
// the input column, so the request size scan can stay in step with them.
func InputContentKeys() []string { return append([]string(nil), inputContentKeys...) }

// OutputContentKeys returns a copy of the keys whose value can be written to
// the output column, so the request size scan can stay in step with them.
func OutputContentKeys() []string { return append([]string(nil), outputContentKeys...) }

// contentValueWithSource returns the first non-empty value among keys along
// with the winning key name and whether a non-string overflow object/slice was
// JSON-encoded to produce it.
func contentValueWithSource(attrsStr map[string]string, overflow map[string]any, keys []string) (val string, sourceKey string, wasJSON bool) {
	for _, k := range keys {
		if s, ok := attrsStr[k]; ok && s != "" {
			return s, k, false
		}
		if s, encoded := overflowAsStringWithKind(overflow, k); s != "" {
			return s, k, encoded
		}
	}
	return "", "", false
}

// overflowAsStringWithKind lifts the value at `key` from the overflow map and
// returns its string form plus whether it was JSON-encoded from a non-string.
func overflowAsStringWithKind(overflow map[string]any, key string) (string, bool) {
	v, ok := overflow[key]
	if !ok || v == nil {
		return "", false
	}
	if s, ok := v.(string); ok {
		return s, false
	}
	b, err := json.Marshal(v)
	if err != nil {
		return "", false
	}
	return string(b), true
}

func stringSliceBytes(ss []string) int64 {
	var total int64
	for _, s := range ss {
		total += int64(len(s))
	}
	return total
}

// statusString maps OTel StatusCode → CH `status` LowCardinality strings.
// Keeps the existing PG enum values so dashboards continue to work.
func statusString(c ptrace.StatusCode) string {
	switch c {
	case ptrace.StatusCodeOk:
		return "OK"
	case ptrace.StatusCodeError:
		return "ERROR"
	default:
		return "UNSET"
	}
}

// spanEventsJSON serialises events as a JSON array. We hand back a JSON
// string (not []any) because the CH `span_events String` column stores it
// verbatim — saves a re-serialise on the writer side.
// spanTagsJSON maps the OpenInference/OTLP `tag.tags` span attribute into the
// ClickHouse `tags` column (JSON array text, default "[]"). SDKs emit `tag.tags`
// either as a JSON-encoded string (`'["a","b"]'`, e.g. traceAI Python/TS) or as
// a native OTLP array value (`[]string{"a", "b"}`).
func spanTagsJSON(attrs pcommon.Map) string {
	val, ok := attrs.Get("tag.tags")
	if !ok {
		return "[]"
	}
	var tags []string
	switch val.Type() {
	case pcommon.ValueTypeSlice:
		slice := val.Slice()
		if slice.Len() == 0 {
			return "[]"
		}
		tags = make([]string, 0, slice.Len())
		for i := 0; i < slice.Len(); i++ {
			el := slice.At(i)
			switch el.Type() {
			case pcommon.ValueTypeEmpty:
				continue
			case pcommon.ValueTypeStr:
				if s := el.Str(); s != "" {
					tags = append(tags, s)
				}
			default:
				if s := el.AsString(); s != "" {
					tags = append(tags, s)
				}
			}
		}
	case pcommon.ValueTypeStr:
		raw := strings.TrimSpace(val.Str())
		if raw == "" {
			return "[]"
		}
		var decoded []any
		if err := json.Unmarshal([]byte(raw), &decoded); err == nil {
			if len(decoded) == 0 {
				return "[]"
			}
			tags = make([]string, 0, len(decoded))
			for _, item := range decoded {
				if item == nil {
					continue
				}
				switch v := item.(type) {
				case string:
					if v != "" {
						tags = append(tags, v)
					}
				default:
					if b, err := json.Marshal(v); err == nil {
						tags = append(tags, string(b))
					}
				}
			}
		} else {
			var scalar string
			if err := json.Unmarshal([]byte(raw), &scalar); err == nil {
				if scalar != "" {
					tags = []string{scalar}
				}
			} else if !strings.HasPrefix(raw, "{") && !strings.HasPrefix(raw, "[") && raw != "null" {
				tags = []string{raw}
			}
		}
	default:
		return "[]"
	}
	if len(tags) == 0 {
		return "[]"
	}
	b, err := json.Marshal(tags)
	if err != nil {
		return "[]"
	}
	return string(b)
}

func spanEventsJSON(events ptrace.SpanEventSlice) string {
	values := make([]map[string]any, 0, events.Len())
	for i := 0; i < events.Len(); i++ {
		ev := events.At(i)
		attrs := adapter.MapToJSON(ev.Attributes())
		for key, value := range attrs {
			if adapter.IsFileReadKey(key) {
				delete(attrs, key)
				continue
			}
			// A container is stored without the evidence nested inside it.
			if adapter.IsFileReadContainer(key) {
				if cleaned, keep, changed := adapter.CheckFileReadContainerValue(key, value); changed {
					if keep {
						attrs[key] = cleaned
					} else {
						delete(attrs, key)
					}
				}
			} else if cleaned, keep, changed := adapter.CheckNestedFileReadValue(key, value); changed {
				// So is any other map or list, of the keys nested in it that
				// name the namespace or a container, and so is JSON text that
				// names the namespace.
				if keep {
					attrs[key] = cleaned
				} else {
					delete(attrs, key)
				}
			}
		}
		values = append(values, map[string]any{
			"name": ev.Name(), "timestamp": formatDateTime64(ev.Timestamp().AsTime()),
			"attributes": attrs, "dropped_attributes_count": ev.DroppedAttributesCount(),
		})
	}
	encoded, err := json.Marshal(values)
	if err != nil {
		return "[]"
	}
	return string(encoded)
}

// formatDateTime64 emits CH's DateTime64(6) text form: "YYYY-MM-DD HH:MM:SS.ffffff".
// JSONEachRow accepts this verbatim for DateTime64 columns; we avoid the
// nanosecond suffix (CH rejects 9-digit fractional seconds for (6)).
func formatDateTime64(t time.Time) string {
	return t.UTC().Format("2006-01-02 15:04:05.000000")
}

// coalesceUUID returns a valid UUID. If `s` is empty we emit a random one
// because `project_id UUID` is non-nullable. In production every span must
// have a tagged project; this fallback exists for SDK-misconfigured cases
// so the writer doesn't drop the row entirely.
func coalesceUUID(s string) string {
	if s == "" {
		return randomUUID()
	}
	return s
}

// nullableUUID returns nil when empty so CH's JSONEachRow parser handles
// the Nullable column correctly. (An empty string would fail parsing.)
func nullableUUID(s string) any {
	if s == "" {
		return nil
	}
	return s
}

// traceIDToUUIDString formats an OTel 16-byte trace id as the canonical
// 36-char dashed UUID (8-4-4-4-12), matching PG `tracer_trace.id` and the
// migration backfill. Uses the same byte-formatting idiom as randomUUID.
// An empty/zero trace id yields zeroUUIDString; the span is still written, but
// collectTrace skips it so it never seeds an all-zeros-keyed traces row.
func traceIDToUUIDString(t pcommon.TraceID) string {
	b := t // pcommon.TraceID is [16]byte
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x",
		b[0:4], b[4:6], b[6:8], b[8:10], b[10:])
}

func randomUUID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = (b[6] & 0x0f) | 0x40 // v4
	b[8] = (b[8] & 0x3f) | 0x80 // RFC 4122
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x",
		b[0:4], b[4:6], b[6:8], b[8:10], b[10:])
}

type traceSimKey struct {
	projectID string
	traceID   string
}

type traceSimState struct {
	promoteHeader bool
	headerRunID   string
	suppressID    bool
}

func parseBoolEnv(raw string) bool {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "1", "true", "yes":
		return true
	default:
		return false
	}
}

// collectBatchSimulationState pre-scans an OTLP batch so a simulation mark on
// any span of a trace (such as an inbound HTTP SERVER span carrying a verified
// X-FI-Simulation header) propagates header promotion and identity suppression
// to sibling/child spans of the same (project, trace) within the batch.
func collectBatchSimulationState(
	rss ptrace.ResourceSpansSlice,
	secret string,
	allowUnsigned bool,
) map[traceSimKey]traceSimState {
	var out map[traceSimKey]traceSimState
	for i := 0; i < rss.Len(); i++ {
		rs := rss.At(i)
		resAttrs := rs.Resource().Attributes()
		projectID := stringAttr(resAttrs, "fi.project_id", "")
		_, resourceMarked := resAttrs.Get(resAttrSimulationOrigin)

		sss := rs.ScopeSpans()
		for j := 0; j < sss.Len(); j++ {
			ss := sss.At(j).Spans()
			for k := 0; k < ss.Len(); k++ {
				span := ss.At(k)
				traceID := traceIDToUUIDString(span.TraceID())
				headerMarked, headerRunID, rejectReason := detectForwardedSimulationHeader(
					span.Attributes(),
					secret,
					allowUnsigned,
				)
				if rejectReason != "" {
					slog.Warn(
						"rejected forwarded simulation header",
						"reason", rejectReason,
						"trace_id", traceID,
						"project_id", projectID,
					)
				}
				_, spanCallMarked := span.Attributes().Get(spanAttrSimulationCallID)
				if !resourceMarked && !spanCallMarked && !headerMarked {
					continue
				}
				if traceID == "" || traceID == zeroUUIDString {
					continue
				}
				if out == nil {
					out = make(map[traceSimKey]traceSimState)
				}
				key := traceSimKey{projectID: projectID, traceID: traceID}
				state := out[key]
				state.suppressID = true
				if headerMarked {
					state.promoteHeader = true
					if headerRunID != "" && state.headerRunID == "" {
						state.headerRunID = headerRunID
					}
				}
				out[key] = state
			}
		}
	}
	return out
}

func firstAttrValue(attrs pcommon.Map, keys ...string) (pcommon.Value, bool) {
	for _, key := range keys {
		if v, ok := attrs.Get(key); ok {
			return v, true
		}
	}
	return pcommon.Value{}, false
}

func firstNonEmptyAttrString(attrs pcommon.Map, keys ...string) string {
	for _, key := range keys {
		v, ok := attrs.Get(key)
		if !ok {
			continue
		}
		switch v.Type() {
		case pcommon.ValueTypeStr:
			if s := strings.TrimSpace(v.Str()); s != "" {
				return s
			}
		case pcommon.ValueTypeSlice:
			sl := v.Slice()
			for i := 0; i < sl.Len(); i++ {
				elem := sl.At(i)
				if elem.Type() == pcommon.ValueTypeStr {
					if s := strings.TrimSpace(elem.Str()); s != "" {
						return s
					}
				}
			}
		}
	}
	return ""
}

func verifySignedSimulationHeader(raw, secret string) (bool, string) {
	trimmed := strings.TrimSpace(raw)
	if !strings.HasPrefix(trimmed, signedHeaderPrefix) {
		return false, ""
	}
	dot := strings.LastIndexByte(trimmed, '.')
	if dot <= len(signedHeaderPrefix) {
		return false, ""
	}
	payload := trimmed[:dot]
	sig := trimmed[dot+1:]
	if len(sig) != signedHeaderHexLen {
		return false, ""
	}
	id := strings.TrimPrefix(payload, signedHeaderPrefix)
	if id == "" {
		return false, ""
	}
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(payload))
	expected := hex.EncodeToString(mac.Sum(nil))[:signedHeaderHexLen]
	if !hmac.Equal([]byte(strings.ToLower(sig)), []byte(expected)) {
		return false, ""
	}
	if id == simulationOriginValue {
		return true, ""
	}
	return true, id
}

// detectForwardedSimulationHeader inspects OTel HTTP request header attributes
// (underscore and hyphen OTel HTTP semconv keys; string, bool, or slice values)
// for X-FI-Simulation.
//
// Fail-closed by default:
//   - When secret is non-empty, only an HMAC-SHA256-signed token is accepted,
//     and only the authenticated run_id inside the signed payload is returned
//     (never the unsigned X-FI-Simulation-Run-Id header).
//   - When secret is empty, forwarded headers are rejected unless allowUnsigned
//     (FI_SIMULATION_HEADER_ALLOW_UNSIGNED=true) is explicitly enabled for local/dev use.
func detectForwardedSimulationHeader(
	attrs pcommon.Map,
	secret string,
	allowUnsigned bool,
) (bool, string, string) {
	v, ok := firstAttrValue(attrs, headerAttrSimulation, headerAttrSimulationHyphen)
	if !ok {
		return false, "", ""
	}

	var candidates []string
	boolTrue := false
	boolFalse := false
	switch v.Type() {
	case pcommon.ValueTypeStr:
		candidates = append(candidates, v.Str())
	case pcommon.ValueTypeBool:
		if v.Bool() {
			boolTrue = true
		} else {
			boolFalse = true
		}
	case pcommon.ValueTypeSlice:
		sl := v.Slice()
		for i := 0; i < sl.Len(); i++ {
			elem := sl.At(i)
			switch elem.Type() {
			case pcommon.ValueTypeStr:
				candidates = append(candidates, elem.Str())
			case pcommon.ValueTypeBool:
				if elem.Bool() {
					boolTrue = true
				} else {
					boolFalse = true
				}
			}
		}
	default:
		return false, "", "invalid_type"
	}

	if secret != "" {
		for _, raw := range candidates {
			if ok, signedRunID := verifySignedSimulationHeader(raw, secret); ok {
				return true, signedRunID, ""
			}
		}
		return false, "", "invalid_signature"
	}

	if !allowUnsigned {
		return false, "", "secret_unconfigured"
	}

	unsignedRunID := firstNonEmptyAttrString(
		attrs,
		headerAttrSimulationRunID,
		headerAttrSimulationRunIDHyphen,
	)
	if boolTrue {
		return true, unsignedRunID, ""
	}
	sawNonFalse := false
	for _, raw := range candidates {
		switch strings.ToLower(strings.TrimSpace(raw)) {
		case "true", "1", "yes", simulationOriginValue:
			return true, unsignedRunID, ""
		case "false", "0", "":
		default:
			sawNonFalse = true
		}
	}
	if !sawNonFalse && (boolFalse || len(candidates) > 0) {
		return false, "", ""
	}
	return false, "", "invalid_value"
}
// detailedUsageKeys lists cache and reasoning token keys that prevent two-count
// estimation on qualified spans. Keep in sync with _DETAILED_USAGE_LOOKUP_KEYS
// in futureagi/tracer/utils/otel.py.
var detailedUsageKeys = []string{
	"gen_ai.usage.cache_read_tokens",
	"gen_ai.usage.cache_write_tokens",
	"gen_ai.usage.cache_read.input_tokens",
	"gen_ai.usage.cache_write.input_tokens",
	"gen_ai.usage.output_tokens.reasoning",
	"gen_ai.usage.reasoning.output_tokens",
	"llm.token_count.prompt_tokens_details.cached",
	"llm.token_count.prompt_tokens_details.cache_write",
	"llm.token_count.prompt_details.cache_read",
	"llm.token_count.prompt_details.cache_write",
	"llm.token_count.completion_details.reasoning",
}

func hasNestedDetailedUsageKey(attrs pcommon.Map, dottedKey string) bool {
	parts := strings.Split(dottedKey, ".")
	cur := attrs
	for i, part := range parts {
		v, ok := cur.Get(part)
		if !ok {
			return false
		}
		if i == len(parts)-1 {
			switch v.Type() {
			case pcommon.ValueTypeEmpty:
				return false
			case pcommon.ValueTypeStr:
				return strings.TrimSpace(v.Str()) != ""
			default:
				return true
			}
		}
		if v.Type() != pcommon.ValueTypeMap {
			return false
		}
		cur = v.Map()
	}
	return false
}

func hasDetailedUsageAttr(attrs pcommon.Map, attrsStr map[string]string, attrsNum map[string]float64) bool {
	for _, key := range detailedUsageKeys {
		// A sender may report the count as a string or nested OTLP map;
		// check flat split maps and nested map attributes so it is never
		// priced as uncached.
		_, inNum := attrsNum[key]
		if inNum || strings.TrimSpace(attrsStr[key]) != "" || hasNestedDetailedUsageKey(attrs, key) {
			return true
		}
	}
	return false
}
