// Package curatedwriter writes the CURATED dimensions of a span batch into
// TrajectDB: `curated_end_users`, `curated_trace_sessions` and
// `curated_traces`. They are named apart from TrajectDB's own `end_users` /
// `users`, `trace_sessions` / `conversations` and `traces`, which it derives
// from the spans and which take no insert.
//
// WHY THIS EXISTS. A span holds only the deterministic id of its end user and
// session. Their labels (user_id, user_id_type, external_session_id) are in
// these tables, as are a trace's own name, tags and input, and for a user,
// session or trace that arrives ONLY through the collector nothing else writes
// them. So the collector emits one insert per table alongside the span batch.
//
// CONTRACT WITH THE SPAN-ID STAMP. The EndUser.EndUserID / Session.TraceSessionID
// carried here are the SAME deterministic ids the converter stamps onto the span
// (pkg/detid via the converter's spanIdentity) — the converter computes the id
// ONCE and feeds it BOTH the span column and this row, so the curated row is
// keyed byte-identically to the span. EndUser.UserIDType is the SAME normalized
// value (the converter's normalizeUserIDType) that seeded the id's key.
//
// BEST-EFFORT. A curated write failure must NEVER drop the span batch: Write
// does not log; it returns the error and the caller logs it. The writer retries
// and then dead-letters rows it could not insert (tdbwriter.InsertBestEffort).
//
// VERSIONING. Both curated tables are ReplacingMergeTree(version) keyed on the
// entity id, and `version` is a UInt64 of epoch nanoseconds, like the spans'
// `_version`. We stamp `version = now` per write: a later collector row always
// out-versions an earlier one, and it is always >= any historical `updated_at`
// a backfill re-run carries, so the backfill can never clobber a fresher live
// row. An end user with neither a hash nor metadata is the exception: it gets
// version 0 (endUserVersion) so it never erases a stored row's values.
// is_deleted is always 0 — a freshly-ingested entity is never soft-deleted.
//
// FIRST SEEN. The table keeps a whole row, so the newest upload would also
// replace first_seen. Write reads the stored rows of the batch's users and
// sessions first and sends the earlier time (firstSeen).
//
// Other CROSS-BATCH DUPLICATES need no handling here: ReplacingMergeTree
// collapses them by version. Only WITHIN-batch dedup is done (see Batch) so one insert carries
// one row per distinct key: EndUserID / TraceSessionID for the curated
// dimensions, and (ProjectID, ID) for traces.
package curatedwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

// Table names — the curated insert targets.
const (
	tableEndUsers      = "curated_end_users"
	tableTraceSessions = "curated_trace_sessions"
	tableTraces        = "curated_traces"
	// TableProvenance is append-only and written before the spans
	// (WriteProvenance), unlike the three above.
	TableProvenance = "simulation_recording_provenance"
	// TableSearchIndex holds the texts of the spans (IndexSpans).
	TableSearchIndex = "span_search_index"
)

// The payload_encoding of a span row: PayloadIndexed when its input and output
// are whole in span_search_index. The words, the limit and what is left out must
// match writers/adapter.py of the backend.
const (
	PayloadInline   = "inline"
	PayloadIndexed  = "indexed"
	maxIndexedBytes = 64 << 10
	// One slow insert must not hold up the spans.
	indexTimeout = 5 * time.Second
	// The converter's marks (trajectdbexporter.RootMark and TagsMark), which
	// cannot be imported from here.
	rootMark = "fi.is_root"
	tagsMark = "fi.tags"
)

// COLUMN CONTRACT. JSONEachRow maps by NAME, so the row maps built in
// endUserRow / sessionRow / traceRow ARE the wire contract. TrajectDB does not
// refuse a field the table has no column for, so a mismatch shows only on read.
// The columns they must match are in the backend's
// tracer/services/trajectdb/schema/002_core_tables.sql, and its own writers of
// these tables (tracer/services/trajectdb/writers) send the same ones:
//
//	curated_end_users:      project_id  org_id  end_user_id  user_id
//	                        user_id_type  user_id_hash  metadata  first_seen
//	                        version  is_deleted
//	curated_trace_sessions: project_id  trace_session_id  external_session_id
//	                        first_seen  version  is_deleted
//	curated_traces:         project_id  trace_id  project_version_id  name
//	                        trace_session_id  tags  input  output
//	                        error_analysis_status  created_at  updated_at
//	                        version  is_deleted
//	simulation_recording_provenance:
//	                        project_id  trace_id  span_id  call_links
//	                        provider_call_id  simulation_origin  run_ids
//	                        run_test_ids
//	span_search_index (008_rollups_and_search_index.sql):
//	                        project_id  trace_id  span_id  start_ns
//	                        parent_span_id  is_root  tags_text  input_text
//	                        output_text  _version  is_deleted

// Provenance is what one received state of a span named of a simulation call.
// The backend withholds a recording by these names, and TrajectDB keeps only
// the newest state of a span, so each state that names something is kept here.
// The ids are those of the span's row.
type Provenance struct {
	ProjectID, TraceID, SpanID string
	CallLinks                  []string
	ProviderCallID             string
	SimulationOrigin           bool
	RunIDs, RunTestIDs         []string
}

// EndUser is one `curated_end_users` identity to mirror: the deterministic
// EndUserID + the SDK-sourced curated fields the collector already parsed off
// the span (the converter's spanIdentity).
//
// EndUserID is the deterministic id (pkg/detid) — the SAME value stamped on the
// span's end_user_id column. UserIDType is the normalized value (or "" sentinel)
// that seeded EndUserID's key. ProjectID / OrganizationID are the canonical
// lowercase-dashed UUID strings the id was keyed on. UserIDHash / Metadata are
// already coerced to their non-null String forms by the converter (empty / "{}").
type EndUser struct {
	ProjectID      string
	EndUserID      string
	OrganizationID string
	UserID         string
	UserIDType     string // "" for a user without a type
	UserIDHash     string
	Metadata       string
	FirstSeen      time.Time // start of the user's earliest span; zero if unknown
	// keepVersionZero preserves the bare-span version contract after a stored
	// lookup merges fields for a non-earlier update.
	keepVersionZero bool
}

// Session is one `curated_trace_sessions` identity to mirror: the deterministic
// TraceSessionID + the external session id it was computed from. There is NO
// organization — the session's natural key is (project, name), so the identity
// carries no org.
type Session struct {
	ProjectID         string
	TraceSessionID    string
	ExternalSessionID string
	FirstSeen         time.Time // start of the session's earliest span; zero if unknown
}

type Trace struct {
	ID               string
	ProjectID        string
	ProjectVersionID string // resolved at ingestion; empty means unset
	Name             string
	Input            string
	Output           string
	SessionID        string
	Tags             string // JSON array text (e.g. `["prod"]`), empty/"[]" means unset
	CreatedAt        string
	Version          uint64
}

// traceKey is the traces dedup key. `curated_traces` is ORDER BY
// (project_id, trace_id), so the same trace id under two projects is two rows; a
// struct (not a joined string) keeps the two parts from colliding.
type traceKey struct {
	projectID string
	id        string
}

// Batch collects the DISTINCT curated identities seen across ONE span batch,
// deduping WITHIN the batch: one row per distinct EndUserID, per distinct
// TraceSessionID, and per distinct (ProjectID, ID) trace. Cross-batch
// duplicates are left to the table's version merge — see the package doc — so
// this only needs the within-batch set.
//
// EndUserID / TraceSessionID need no project in their key: both are
// deterministic ids hashed over a key that starts with the project id
// (pkg/detid), so they already differ across projects.
//
// Not safe for concurrent use; the converter fills one Batch per Convert call
// on a single goroutine.
type Batch struct {
	endUsers []EndUser
	sessions []Session
	traces   []Trace
	euSeen   map[string]int   // index into endUsers keyed by EndUserID
	sessSeen map[string]int   // index into sessions keyed by TraceSessionID
	trcIdx   map[traceKey]int // dedup index keyed by (ProjectID, trace ID)
	// Not deduped: two states of one span may name two calls.
	provenance []Provenance
}

// NewBatch returns an empty Batch ready to collect identities.
func NewBatch() *Batch {
	return &Batch{
		euSeen:   make(map[string]int),
		sessSeen: make(map[string]int),
		trcIdx:   make(map[traceKey]int),
	}
}

// AddEndUser records a distinct end_user identity. The FIRST occurrence of an
// EndUserID keeps its identity fields; a later duplicate in the same batch only
// replaces UserIDHash / Metadata when it carries them, and FirstSeen when it is
// earlier, so one row per user still holds the last value set in the batch (N
// spans across M users → exactly M rows).
func (b *Batch) AddEndUser(eu EndUser) {
	if eu.EndUserID == "" {
		return
	}
	if idx, dup := b.euSeen[eu.EndUserID]; dup {
		if eu.carriesHash() {
			b.endUsers[idx].UserIDHash = eu.UserIDHash
		}
		if eu.carriesMetadata() {
			b.endUsers[idx].Metadata = eu.Metadata
		}
		b.endUsers[idx].FirstSeen = earlier(b.endUsers[idx].FirstSeen, eu.FirstSeen)
		return
	}
	b.euSeen[eu.EndUserID] = len(b.endUsers)
	b.endUsers = append(b.endUsers, eu)
}

// carriesHash / carriesMetadata report whether the span set the attribute: the
// converter writes "" / "{}" when it is absent (Python: curated_writer
// end_user_carries_hash / end_user_carries_metadata).
func (eu EndUser) carriesHash() bool { return eu.UserIDHash != "" }

func (eu EndUser) carriesMetadata() bool { return eu.Metadata != "" && eu.Metadata != "{}" }

// earlier is the earlier of two times; a zero one is unknown.
func earlier(a, b time.Time) time.Time {
	if a.IsZero() || (!b.IsZero() && b.Before(a)) {
		return b
	}
	return a
}

// AddSession records a distinct trace_session identity (first-occurrence wins,
// but for the earliest FirstSeen; same rationale as AddEndUser).
func (b *Batch) AddSession(s Session) {
	if s.TraceSessionID == "" {
		return
	}
	if idx, dup := b.sessSeen[s.TraceSessionID]; dup {
		b.sessions[idx].FirstSeen = earlier(b.sessions[idx].FirstSeen, s.FirstSeen)
		return
	}
	b.sessSeen[s.TraceSessionID] = len(b.sessions)
	b.sessions = append(b.sessions, s)
}

// AddTrace records a distinct trace (first-occurrence wins). One entry per
// (ProjectID, ID) pair within a batch, matching the `curated_traces` key
// (project_id, trace_id): the same trace id exported to two projects keeps one row
// per project. Cross-batch duplicates collapse in the table by Version.
func (b *Batch) AddTrace(t Trace) {
	if t.ID == "" {
		return
	}
	k := traceKey{projectID: t.ProjectID, id: t.ID}
	if idx, dup := b.trcIdx[k]; dup {
		if t.Tags != "" && t.Tags != "[]" {
			b.traces[idx].Tags = mergeTagsJSON(b.traces[idx].Tags, t.Tags)
		}
		return
	}
	b.trcIdx[k] = len(b.traces)
	b.traces = append(b.traces, t)
}

// AddTraceTags merges SDK tag.tags JSON onto an already-collected trace in this
// batch (order-preserving, deduplicated). No-op when the trace is absent or
// tagsJSON is empty/"[]".
func (b *Batch) AddTraceTags(projectID, id, tagsJSON string) {
	if id == "" || tagsJSON == "" || tagsJSON == "[]" {
		return
	}
	k := traceKey{projectID: projectID, id: id}
	if idx, ok := b.trcIdx[k]; ok {
		b.traces[idx].Tags = mergeTagsJSON(b.traces[idx].Tags, tagsJSON)
	}
}

// AddProvenance records what one span state named.
func (b *Batch) AddProvenance(p Provenance) { b.provenance = append(b.provenance, p) }

// DropTraces removes any curated trace and provenance rows whose (ProjectID,
// ID) appears in deleted (keyed by projectID -> traceID -> true).
func (b *Batch) DropTraces(deleted map[string]map[string]bool) {
	if b == nil || len(deleted) == 0 {
		return
	}
	b.provenance = slices.DeleteFunc(b.provenance, func(p Provenance) bool { return deleted[p.ProjectID][p.TraceID] })
	if len(b.traces) == 0 {
		return
	}
	kept := b.traces[:0]
	clear(b.trcIdx)
	for _, t := range b.traces {
		if deleted[t.ProjectID][t.ID] {
			continue
		}
		b.trcIdx[traceKey{projectID: t.ProjectID, id: t.ID}] = len(kept)
		kept = append(kept, t)
	}
	b.traces = kept
}

func mergeTagsJSON(existing, incoming string) string {
	if incoming == "" || incoming == "[]" {
		return existing
	}
	if existing == "" || existing == "[]" {
		return incoming
	}
	var a, b []string
	if err := json.Unmarshal([]byte(existing), &a); err != nil {
		return incoming
	}
	if err := json.Unmarshal([]byte(incoming), &b); err != nil {
		return existing
	}
	seen := make(map[string]struct{}, len(a)+len(b))
	merged := make([]string, 0, len(a)+len(b))
	for _, tag := range a {
		if tag == "" {
			continue
		}
		if _, ok := seen[tag]; !ok {
			seen[tag] = struct{}{}
			merged = append(merged, tag)
		}
	}
	for _, tag := range b {
		if tag == "" {
			continue
		}
		if _, ok := seen[tag]; !ok {
			seen[tag] = struct{}{}
			merged = append(merged, tag)
		}
	}
	if len(merged) == 0 {
		return "[]"
	}
	out, err := json.Marshal(merged)
	if err != nil {
		return existing
	}
	return string(out)
}

// Merge folds another batch's distinct identities into this one, deduping
// across both with the same keys as the Add* methods (EndUserID,
// TraceSessionID, and (ProjectID, ID) for traces); first occurrence wins (an
// end user's hash / metadata follow AddEndUser) and insertion order is kept.
// Used by the server to accumulate ALL payloads received between flushes
// into ONE drain-scoped batch, so each drain emits at most one insert per
// curated table — bounding the best-effort latency and avoiding many tiny
// segments at 100K spans/s. A nil `other` is a no-op.
func (b *Batch) Merge(other *Batch) {
	if other == nil {
		return
	}
	for _, eu := range other.endUsers {
		b.AddEndUser(eu)
	}
	for _, s := range other.sessions {
		b.AddSession(s)
	}
	for _, t := range other.traces {
		b.AddTrace(t)
	}
	b.provenance = append(b.provenance, other.provenance...)
}

// Provenance returns what the batch's spans named (arrival order).
func (b *Batch) Provenance() []Provenance { return b.provenance }

// EndUsers returns the distinct end_user identities collected (insertion order).
func (b *Batch) EndUsers() []EndUser { return b.endUsers }

// Sessions returns the distinct session identities collected (insertion order).
func (b *Batch) Sessions() []Session { return b.sessions }

// Traces returns the distinct traces collected (insertion order).
func (b *Batch) Traces() []Trace { return b.traces }

// Empty reports whether the batch collected no curated identities at all — the
// caller skips the writer entirely in that (common) case.
func (b *Batch) Empty() bool {
	return len(b.endUsers) == 0 && len(b.sessions) == 0 && len(b.traces) == 0 && len(b.provenance) == 0
}

// Writer writes a Batch's curated identities over the shared tdbwriter (one
// batched JSONEachRow insert per non-empty target) via
// tdbwriter.InsertBestEffort: bounded retry, then the curated dead-letter file,
// never the span one (see its doc). The curated rows go to their OWN tables,
// never the pinned span table.
type Writer struct {
	w *tdbwriter.Writer
	// Dimension reads and inserts must be one critical section. Concurrent
	// drains otherwise can read the same old first_seen and overwrite it.
	dimensionMu          sync.Mutex
	lastDimensionVersion uint64
}

// New builds a curated Writer over an existing tdbwriter.Writer, whose pinned
// Table (spans) is irrelevant here: Write names its tables.
func New(w *tdbwriter.Writer) *Writer {
	return &Writer{w: w}
}

// WriteProvenance records what the batch's spans named. Call it BEFORE the
// spans are inserted: a stored span whose name is not on record gives its
// recording away once it is replaced. A row that cannot be stored goes to the
// curated dead-letter file, like any curated row, and fi-dead-letter-replay
// sends it again. A nil batch, or one that named nothing, is a no-op.
func (cw *Writer) WriteProvenance(ctx context.Context, b *Batch) error {
	if b == nil || len(b.provenance) == 0 {
		return nil
	}
	rows := make([]map[string]any, len(b.provenance))
	for i, p := range b.provenance {
		rows[i] = provenanceRow(p)
	}
	return cw.w.InsertBestEffort(ctx, TableProvenance, rows)
}

// provenanceRow sends every column: a NULL one would withhold the trace.
func provenanceRow(p Provenance) map[string]any {
	list := func(values []string) []string { return append([]string{}, values...) }
	origin := uint8(0)
	if p.SimulationOrigin {
		origin = 1
	}
	return map[string]any{
		"project_id":        p.ProjectID,
		"trace_id":          p.TraceID,
		"span_id":           p.SpanID,
		"call_links":        list(p.CallLinks),
		"provider_call_id":  p.ProviderCallID,
		"simulation_origin": origin,
		"run_ids":           list(p.RunIDs),
		"run_test_ids":      list(p.RunTestIDs),
	}
}

// IndexSpans puts the input and output of span rows (the converter's) into
// span_search_index and marks each row whose texts are whole there, as
// payload_encoding = PayloadIndexed. The readers search a marked span in the
// index alone, so call it BEFORE the spans are inserted: a span may say that it
// is indexed only once it is.
//
// BEST-EFFORT: on an error the rows that were not confirmed stay unmarked and
// are searched one by one, slowly but just as well. Nothing is dead-lettered,
// since the spans are not lost, and the whole call takes at most indexTimeout.
//
// It mirrors index_span_rows in the backend's trajectdb/writers/spans.py.
func (cw *Writer) IndexSpans(ctx context.Context, spans []map[string]any) error {
	var rows, inline []map[string]any
	var whole []bool
	for _, span := range spans {
		// A row that keeps its texts in another way has none to index here.
		if span["payload_encoding"] != PayloadInline {
			continue
		}
		row, ok := searchRow(span)
		rows, inline, whole = append(rows, row), append(inline, span), append(whole, ok)
	}
	if len(rows) == 0 {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, indexTimeout)
	defer cancel()
	confirmed, err := cw.w.InsertTable(ctx, TableSearchIndex, rows)
	for i, ok := range confirmed {
		if ok && whole[i] {
			inline[i]["payload_encoding"] = PayloadIndexed
		}
	}
	return err
}

// searchRow is the span_search_index row of a span row, and whether its texts
// are whole. One that is not has neither text.
func searchRow(span map[string]any) (map[string]any, bool) {
	text := func(name string) string { s, _ := span[name].(string); return s }
	marks, _ := span["attrs_string"].(map[string]string)
	input, inputWhole := indexedText(text("input"))
	output, outputWhole := indexedText(text("output"))
	whole := inputWhole && outputWhole
	if !whole {
		input, output = "", ""
	}
	isRoot, parent := uint8(0), text("parent_span_id")
	if marks[rootMark] == "1" {
		isRoot, parent = 1, ""
	}
	startNanos := int64(0)
	if started, err := time.Parse(timeLayout, text("start_time")); err == nil {
		startNanos = started.UnixNano()
	}
	return map[string]any{
		"project_id":     text("project_id"),
		"trace_id":       text("trace_id"),
		"span_id":        text("id"),
		"start_ns":       startNanos,
		"parent_span_id": parent,
		"is_root":        isRoot,
		"tags_text":      marks[tagsMark],
		"input_text":     input,
		"output_text":    output,
		"_version":       span["_version"],
		"is_deleted":     uint8(0),
	}, whole
}

// indexedText is a text as the lists show and search it, a JSON string without
// its quotes. It is false for one that is too long, or that TrajectDB could
// read in another way.
func indexedText(text string) (string, bool) {
	if strings.HasPrefix(text, `"`) && strings.HasSuffix(text, `"`) {
		var shown string
		if err := json.Unmarshal([]byte(text), &shown); err != nil {
			return "", false
		}
		// What cannot be decoded becomes this sign without an error.
		if strings.ContainsRune(shown, utf8.RuneError) {
			return "", false
		}
		text = shown
	}
	if len(text) > maxIndexedBytes || strings.ContainsRune(text, 0) || !utf8.ValidString(text) {
		return "", false
	}
	return text, true
}

// Write writes the batch's distinct curated identities. BEST-EFFORT: it returns
// every insert error, joined, for the caller's awareness, but the CALLER MUST
// NOT let that error drop the span batch — the span insert is a separate,
// already-completed operation. A nil batch or an empty one is a no-op.
//
// `now` fills version, and first_seen where neither the batch nor the table
// knows an earlier time; the caller passes time.Now().UTC() in production.
//
// Every insert is attempted even if an earlier one fails, so an end-user
// hiccup doesn't suppress the later writes. Each joined error names its
// table, and a later table's lost rows (tdbwriter.ErrDeadLetterWrite) are not
// masked by an earlier table's error.
func (cw *Writer) Write(ctx context.Context, b *Batch, now time.Time) error {
	if b == nil || b.Empty() {
		return nil
	}
	var errs error
	// A drain's dimension read, merge and insert are serialized. Trace writes
	// stay outside this lock so a dimension lookup cannot block provenance or
	// curated trace throughput.
	cw.dimensionMu.Lock()
	dimensionVersion := cw.nextDimensionVersion(now)
	var (
		endUsersKnown map[string]storedRow
		sessionsKnown map[string]storedRow
		lookupErr     error
	)
	if eus := b.EndUsers(); len(eus) > 0 {
		ids := make([]string, len(eus))
		for i, eu := range eus {
			ids[i] = eu.EndUserID
		}
		var err error
		endUsersKnown, err = cw.stored(ctx, tableEndUsers, "end_user_id", ids)
		lookupErr = errors.Join(lookupErr, err)
		errs = errors.Join(errs, err)
	}
	if ss := b.Sessions(); len(ss) > 0 {
		ids := make([]string, len(ss))
		for i, s := range ss {
			ids[i] = s.TraceSessionID
		}
		var err error
		sessionsKnown, err = cw.stored(ctx, tableTraceSessions, "trace_session_id", ids)
		lookupErr = errors.Join(lookupErr, err)
		errs = errors.Join(errs, err)
	}
	// Once the caller's time is over nothing is sent any more, so no first_seen
	// can move: the rows go to the dead-letter file and are not lost.
	if lookupErr == nil || ctx.Err() != nil {
		if eus := b.EndUsers(); len(eus) > 0 {
			rows := make([]map[string]any, 0, len(eus))
			for _, eu := range eus {
				rows = append(rows, endUserRowAtVersion(eu.startedAt(endUsersKnown[eu.EndUserID], now), now, dimensionVersion))
			}
			errs = errors.Join(errs, cw.w.InsertBestEffort(ctx, tableEndUsers, rows))
		}
		if ss := b.Sessions(); len(ss) > 0 {
			rows := make([]map[string]any, 0, len(ss))
			for _, s := range ss {
				s.FirstSeen = earlier(s.FirstSeen, sessionsKnown[s.TraceSessionID].firstSeen)
				rows = append(rows, sessionRowAtVersion(s, now, dimensionVersion))
			}
			errs = errors.Join(errs, cw.w.InsertBestEffort(ctx, tableTraceSessions, rows))
		}
	}
	cw.dimensionMu.Unlock()
	if ts := b.Traces(); len(ts) > 0 {
		rows := make([]map[string]any, 0, len(ts))
		for _, t := range ts {
			rows = append(rows, traceRow(t, now))
		}
		errs = errors.Join(errs, cw.w.InsertBestEffort(ctx, tableTraces, rows))
	}
	return errs
}

func (cw *Writer) nextDimensionVersion(now time.Time) uint64 {
	n := now.UnixNano()
	candidate := uint64(1)
	if n > 0 {
		candidate = uint64(n)
	}
	if candidate <= cw.lastDimensionVersion {
		candidate = cw.lastDimensionVersion + 1
	}
	cw.lastDimensionVersion = candidate
	return candidate
}

const (
	storedIDsPerQuery  = 1000
	storedMaxRespBytes = 16 << 20
	storedTimeout      = 5 * time.Second
	timeLayout         = "2006-01-02 15:04:05.000000"
)

// storedRow is what a curated table holds of one user or session.
type storedRow struct {
	firstSeen        time.Time
	userHash, traits string
	deleted          bool
}

// stored reads the rows of ids, by id: 10 ms for 1000 of 200,000. An id that is
// not there is absent. A failed or malformed read is returned to Write, which
// skips that dimension insert so a partial response cannot advance first_seen.
func (cw *Writer) stored(ctx context.Context, table, idColumn string, ids []string) (map[string]storedRow, error) {
	ctx, cancel := context.WithTimeout(ctx, storedTimeout)
	defer cancel()
	values := ", '' AS hash, '' AS traits"
	if table == tableEndUsers {
		values = ", user_id_hash AS hash, metadata AS traits"
	}
	found := make(map[string]storedRow, len(ids))
	for page := range slices.Chunk(ids, storedIDsPerQuery) {
		// In the statement, since a parameter has to fit in the request line.
		list := strings.Trim(tdbwriter.StringArray(page), "[]")
		body, err := cw.w.Query(ctx, "SELECT "+idColumn+" AS id, toString(first_seen) AS seen, is_deleted AS deleted"+values+
			" FROM "+table+" WHERE "+idColumn+" IN ("+list+") FORMAT JSONEachRow", nil, storedMaxRespBytes)
		if err != nil {
			return found, fmt.Errorf("curatedwriter: read first_seen of %s: %w", table, err)
		}
		dec := json.NewDecoder(bytes.NewReader(body))
		for {
			var row struct {
				ID      string `json:"id"`
				Seen    string `json:"seen"`
				Deleted int    `json:"deleted"`
				Hash    string `json:"hash"`
				Traits  string `json:"traits"`
			}
			if err := dec.Decode(&row); errors.Is(err, io.EOF) {
				break
			} else if err != nil {
				return found, fmt.Errorf("curatedwriter: read first_seen of %s: answer is not JSON rows", table)
			}
			seen, err := time.Parse(timeLayout, row.Seen)
			if err != nil {
				return found, fmt.Errorf("curatedwriter: read first_seen of %s: invalid timestamp for %q: %w", table, row.ID, err)
			}
			found[row.ID] = storedRow{firstSeen: seen, userHash: row.Hash, traits: row.Traits, deleted: row.Deleted != 0}
		}
	}
	return found, nil
}

// startedAt is the user with the earlier first_seen of its spans and the stored
// row. A user without hash and metadata does not replace a row that has them
// (endUserVersion), so to move that row's time back it takes them over.
func (eu EndUser) startedAt(known storedRow, now time.Time) EndUser {
	own := eu.FirstSeen
	if own.IsZero() {
		own = now
	}
	hasStored := !known.firstSeen.IsZero() || known.userHash != "" || known.traits != "" || known.deleted
	if hasStored && !known.deleted {
		carriesHash, carriesMetadata := eu.carriesHash(), eu.carriesMetadata()
		if !carriesHash {
			eu.UserIDHash = known.userHash
		}
		if !carriesMetadata {
			eu.Metadata = known.traits
		}
		// A bare row that is not earlier must retain version 0 even though its
		// output is populated with the stored fields. An earlier bare row is a
		// real first_seen repair and therefore gets a fresh version.
		if !carriesHash && !carriesMetadata && !own.Before(known.firstSeen) {
			eu.keepVersionZero = true
		}
	}
	eu.FirstSeen = earlier(own, known.firstSeen)
	return eu
}

// firstSeen is the first_seen text of a row: the start of its earliest span, but
// never a time to come, which a sender's clock can give.
func firstSeen(earliest, now time.Time) string {
	if earliest.IsZero() || earliest.After(now) {
		earliest = now
	}
	return formatDateTime64(earliest)
}

// endUserRow maps an EndUser → a `curated_end_users` row:
//
//   - project_id / end_user_id / org_id : canonical lowercase-dashed UUIDs.
//   - user_id_type      : "" for a user without a type.
//   - user_id_hash      : "" when absent.
//   - metadata          : JSON text, "{}" when absent.
//   - first_seen        : the start of the user's earliest span (firstSeen).
//   - version           : `now` (latest-wins; see pkg doc), or 0 for a row
//     without hash and metadata (endUserVersion).
//   - is_deleted        : 0 (freshly ingested → never soft-deleted).
func endUserRow(eu EndUser, now time.Time) map[string]any {
	return endUserRowAtVersion(eu, now, endUserVersion(eu, now))
}

func endUserRowAtVersion(eu EndUser, now time.Time, version uint64) map[string]any {
	if eu.keepVersionZero || (!eu.carriesHash() && !eu.carriesMetadata()) {
		version = 0
	}
	return map[string]any{
		"project_id":   eu.ProjectID,
		"end_user_id":  eu.EndUserID,
		"org_id":       eu.OrganizationID,
		"user_id":      eu.UserID,
		"user_id_type": eu.UserIDType,
		"user_id_hash": eu.UserIDHash,
		"metadata":     eu.Metadata,
		"first_seen":   firstSeen(eu.FirstSeen, now),
		"version":      version,
		"is_deleted":   uint8(0),
	}
}

// endUserVersion is `now`, except for a row that carries neither a hash nor
// metadata: that row gets 0, so it creates the user when no row exists but
// never replaces a stored row and erases its values (the table keeps whole
// rows).
func endUserVersion(eu EndUser, now time.Time) uint64 {
	if eu.keepVersionZero {
		return 0
	}
	if eu.carriesHash() || eu.carriesMetadata() {
		return uint64(now.UnixNano())
	}
	return 0
}

// sessionRow maps a Session → a `curated_trace_sessions` row.
// external_session_id is the session's name, first_seen the start of its
// earliest span (firstSeen) and version `now`.
func sessionRow(s Session, now time.Time) map[string]any {
	return sessionRowAtVersion(s, now, uint64(now.UnixNano()))
}

func sessionRowAtVersion(s Session, now time.Time, version uint64) map[string]any {
	return map[string]any{
		"project_id":          s.ProjectID,
		"trace_session_id":    s.TraceSessionID,
		"external_session_id": s.ExternalSessionID,
		"first_seen":          firstSeen(s.FirstSeen, now),
		"version":             version,
		"is_deleted":          uint8(0),
	}
}

// traceRow maps a Trace → a `curated_traces` row (the app's trace writer's
// columns). Columns OMITTED here take their schema DEFAULT, which is the empty
// value; error_analysis_status is sent because an unanalysed trace is PENDING
// to the app. version is the root span's start in epoch nanoseconds, so any
// write of the app wins, and is_deleted=0 (an app soft-delete writes its own
// higher-version tombstone).
func traceRow(t Trace, now time.Time) map[string]any {
	row := map[string]any{
		"trace_id":              t.ID,
		"project_id":            t.ProjectID,
		"input":                 t.Input,
		"output":                t.Output,
		"error_analysis_status": "PENDING",
		"created_at":            t.CreatedAt,
		"updated_at":            formatDateTime64(now),
		"is_deleted":            uint8(0),
		"version":               t.Version,
	}
	if t.Name != "" {
		row["name"] = t.Name
	}
	if t.SessionID != "" {
		row["trace_session_id"] = t.SessionID
	}
	if t.ProjectVersionID != "" {
		row["project_version_id"] = t.ProjectVersionID
	}
	if t.Tags != "" && t.Tags != "[]" {
		row["tags"] = t.Tags
	}
	return row
}

// formatDateTime64 emits the DateTime64(6) text form ("YYYY-MM-DD HH:MM:SS.ffffff")
// in UTC — the shape JSONEachRow accepts for a DateTime64(6,'UTC') column.
// Mirrors the converter's formatDateTime64 (kept local so curatedwriter doesn't
// import the exporter package, preserving the converter→curatedwriter dep
// direction).
func formatDateTime64(t time.Time) string {
	return t.UTC().Format(timeLayout)
}
