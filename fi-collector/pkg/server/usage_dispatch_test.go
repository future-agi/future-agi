package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http/httptest"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/redis/go-redis/v9"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

// billingEnv is a fake ClickHouse and one miniredis shared by any number of
// collector pods.
type billingEnv struct {
	ch     *fakeTrajectoryCH
	writer *chwriter.Writer
	mr     *miniredis.Miniredis
	rdb    *redis.Client
	clock  *testClock
	log    *slog.Logger
}

func newBillingEnv(t *testing.T) *billingEnv {
	t.Helper()
	e := &billingEnv{ch: &fakeTrajectoryCH{}, clock: newTestClock(), log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	chSrv := httptest.NewServer(e.ch.handler())
	t.Cleanup(chSrv.Close)
	var err error
	e.writer, err = chwriter.New(chwriter.Config{
		URL: chSrv.URL, Database: "default", Table: "spans", MaxRetries: 1,
		InitialBackoff: time.Millisecond, MaxBackoff: 2 * time.Millisecond,
		DeadLetterFile: filepath.Join(t.TempDir(), "dlq.jsonl"),
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { e.writer.Close() })
	e.mr = miniredis.RunT(t)
	e.rdb = redis.NewClient(&redis.Options{Addr: e.mr.Addr()})
	t.Cleanup(func() { _ = e.rdb.Close() })
	return e
}

// pod is one collector pod: its own seen store (pod-local LRU) over the
// shared Redis, an open gate, and usage as its emitter.
func (e *billingEnv) pod(t *testing.T, usage UsageEmitter, cfg trajectory.Config, mut ...func(*Config)) *Server {
	t.Helper()
	return e.podWithSeen(t, usage, cfg, newMiniRedisSeenStore(e.rdb, 10_000), mut...)
}

func (e *billingEnv) podWithSeen(t *testing.T, usage UsageEmitter, cfg trajectory.Config, seen *trajectory.SeenStore, mut ...func(*Config)) *Server {
	t.Helper()
	c := Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}
	for _, m := range mut {
		m(&c)
	}
	return New(c, e.writer, nil, usage, NoopMetering{}, WithLogger(e.log),
		WithTrajectory(cfg, seen), WithTrajectoryGate(newTestGate(t, e.writer, e.rdb, e.clock, e.log, true)))
}

func (e *billingEnv) seenFields(t *testing.T) int {
	t.Helper()
	n := 0
	for _, k := range e.mr.Keys() {
		if strings.HasPrefix(k, "traj:seen:v2:") {
			fields, err := e.mr.HKeys(k)
			if err != nil {
				t.Fatal(err)
			}
			n += len(fields)
		}
	}
	return n
}

func (e *billingEnv) stream(t *testing.T) []redis.XMessage {
	t.Helper()
	entries, err := e.rdb.XRange(context.Background(), "usage:events", "-", "+").Result()
	if err != nil {
		t.Fatal(err)
	}
	return entries
}

type streamProps struct {
	BillingBasis    string   `json:"billing_basis"`
	RawBytes        int64    `json:"raw_bytes"`
	StoredBytes     int64    `json:"stored_bytes"`
	NewItemBytes    int64    `json:"new_item_bytes"`
	DedupSavedBytes int64    `json:"dedup_saved_bytes"`
	NewItems        int      `json:"new_items"`
	ReusedItems     int      `json:"reused_items"`
	SelfReusedBytes int64    `json:"self_reused_bytes"`
	ProjectIDs      []string `json:"project_ids"`
}

func entryProps(t *testing.T, m redis.XMessage) (amount int64, p streamProps) {
	t.Helper()
	amount, err := strconv.ParseInt(m.Values["amount"].(string), 10, 64)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(m.Values["properties"].(string)), &p); err != nil {
		t.Fatal(err)
	}
	return amount, p
}

// billingTrace builds one export of an agent LLM span (with a parent) with an
// explicit trace and span id; mutate may change the span.
func billingTrace(t *testing.T, trace byte, span byte, msgs []map[string]any, reply string, mutate func(ptrace.Span)) []byte {
	t.Helper()
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("service.name", "agent-test")
	rs.Resource().Attributes().PutStr("project_name", "agent-proj")
	rs.Resource().Attributes().PutStr("fi.project_id", trajTestPID)
	rs.Resource().Attributes().PutStr("fi.org_id", trajTestOID)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	sp.SetTraceID(pcommon.TraceID([16]byte{0xb1, trace, 15: 0x11}))
	sp.SetSpanID(pcommon.SpanID([8]byte{0xb2, span, 7: 0x22}))
	sp.SetParentSpanID(pcommon.SpanID([8]byte{0xb3, trace, 7: 0x01}))
	sp.SetName("llm.turn")
	now := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	sp.SetStartTimestamp(pcommon.NewTimestampFromTime(now))
	sp.SetEndTimestamp(pcommon.NewTimestampFromTime(now.Add(100 * time.Millisecond)))
	sp.Attributes().PutStr("fi.span.kind", "LLM")
	sp.Attributes().PutStr("session.id", "sess-billing")
	in, _ := json.Marshal(map[string]any{"model": "gpt-4o", "messages": msgs})
	out, _ := json.Marshal(map[string]any{"choices": []any{map[string]any{"index": 0, "message": map[string]any{"role": "assistant", "content": reply}}}})
	sp.Attributes().PutStr("input.value", string(in))
	sp.Attributes().PutStr("output.value", string(out))
	if mutate != nil {
		mutate(sp)
	}
	wire, err := ptraceotlp.NewExportRequestFromTraces(td).MarshalProto()
	if err != nil {
		t.Fatal(err)
	}
	return wire
}

// billingHistory is a long shared conversation prefix.
func billingHistory() []map[string]any {
	msgs := []map[string]any{{"role": "system", "content": "System rules " + strings.Repeat("policy ", 400)}}
	for i := 1; i <= 6; i++ {
		msgs = append(msgs,
			map[string]any{"role": "user", "content": fmt.Sprintf("Earlier question %d %s", i, strings.Repeat("u", 400))},
			map[string]any{"role": "assistant", "content": fmt.Sprintf("Earlier answer %d %s", i, strings.Repeat("a", 400))})
	}
	return msgs
}

func withQuestion(q string) []map[string]any {
	return append(billingHistory(), map[string]any{"role": "user", "content": q})
}

func storageCfg() trajectory.Config {
	return trajectory.Config{Mode: trajectory.ModeOn, BillDedupedBytes: boolPtr(true)}.Normalize()
}

// seedHistory commits billingHistory under its own trace (0x01), so later
// traces reuse it from another billing key.
func seedHistory(t *testing.T, e *billingEnv) {
	t.Helper()
	seed := e.pod(t, &recordingTrajUsage{}, storageCfg())
	postTrajOTLP(t, seed, trajTestOID, trajTestPID, billingTrace(t, 0x01, 0x01, billingHistory(), "seed reply", nil))
	seed.drainNow(context.Background())
}

// attemptUsage records every storage record it is asked to write, and fails
// them when fail is set.
type attemptUsage struct {
	recordingTrajUsage
	mu2       sync.Mutex
	attempted []auth.StorageUsageRecord
}

func (u *attemptUsage) EmitStorageBatch(ctx context.Context, recs []auth.StorageUsageRecord) []auth.StorageEmitResult {
	u.mu2.Lock()
	u.attempted = append(u.attempted, recs...)
	u.mu2.Unlock()
	return u.recordingTrajUsage.EmitStorageBatch(ctx, recs)
}

func (u *attemptUsage) only(t *testing.T) auth.StorageUsageProperties {
	t.Helper()
	u.mu2.Lock()
	defer u.mu2.Unlock()
	if len(u.attempted) != 1 {
		t.Fatalf("storage records %d, want 1", len(u.attempted))
	}
	return u.attempted[0].Properties
}

// TestServerRepollRaceBillsSameAmountEitherOrder: pods A and B share Redis
// and receive the same export of trace T (a re-poll). Whichever order the
// two drains and their events run in, and even when A's event is lost, both
// compute the same amount, so the consumer's first-wins on the shared
// event_id never keeps an under-bill. Before the fix B classified A's items
// as reused and billed only the pointer overhead under the same event_id.
func TestServerRepollRaceBillsSameAmountEitherOrder(t *testing.T) {
	e := newBillingEnv(t)
	seedHistory(t, e)
	for i, sc := range []struct {
		name      string
		failA     bool
		bothFirst bool // both pods convert before either drains
	}{
		{name: "A drains first, then B re-polls"},
		{name: "A's event is lost", failA: true},
		{name: "both convert before either drains", bothFirst: true},
	} {
		t.Run(sc.name, func(t *testing.T) {
			trace := byte(0x10 + i)
			body := billingTrace(t, trace, 0x01, withQuestion(fmt.Sprintf("New question %d %s", i, strings.Repeat("n", 900))), fmt.Sprintf("New reply %d", i), nil)
			ua, ub := &attemptUsage{}, &attemptUsage{}
			ua.fail = sc.failA
			podA, podB := e.pod(t, ua, storageCfg()), e.pod(t, ub, storageCfg())
			if sc.bothFirst {
				postTrajOTLP(t, podA, trajTestOID, trajTestPID, body)
				postTrajOTLP(t, podB, trajTestOID, trajTestPID, body)
				podB.drainNow(context.Background())
				podA.drainNow(context.Background())
			} else {
				postTrajOTLP(t, podA, trajTestOID, trajTestPID, body)
				podA.drainNow(context.Background())
				postTrajOTLP(t, podB, trajTestOID, trajTestPID, body)
				podB.drainNow(context.Background())
			}
			pa, pb := ua.only(t), ub.only(t)
			if pa.BillingBasis != auth.BasisDedupedStorage || pb.BillingBasis != auth.BasisDedupedStorage {
				t.Fatalf("basis %q / %q", pa.BillingBasis, pb.BillingBasis)
			}
			if pa.Amount() != pb.Amount() {
				t.Fatalf("re-poll amounts differ: A=%d B=%d (raw %d)", pa.Amount(), pb.Amount(), pa.RawBytes)
			}
			// Not vacuous: the shared history is credited (another key
			// committed it) and the new content is billed.
			if pa.Amount() >= pa.RawBytes || pa.Amount() <= pa.NewItemBytes+pa.SelfReusedBytes {
				t.Fatalf("amount %d must be below raw %d and above billed item bytes %d", pa.Amount(), pa.RawBytes, pa.NewItemBytes+pa.SelfReusedBytes)
			}
			if !sc.failA && !sc.bothFirst && pb.SelfReusedBytes == 0 {
				t.Fatal("B must see A's committed items as its own (reuse_self) and bill them")
			}
			if sc.failA && pb.NewItems != pa.NewItems {
				t.Fatalf("A's event was lost, so its items must not be recorded: B new=%d, A new=%d", pb.NewItems, pa.NewItems)
			}
		})
	}
}

// TestServerCrossTraceReuseStillCredited: trace U reuses items another trace
// committed, so it is billed well below its raw bytes.
func TestServerCrossTraceReuseStillCredited(t *testing.T) {
	e := newBillingEnv(t)
	seedHistory(t, e)
	u := &attemptUsage{}
	pod := e.pod(t, u, storageCfg())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x20, 0x01, withQuestion("short question"), "short reply", nil))
	pod.drainNow(context.Background())
	p := u.only(t)
	if p.ReusedItems < 13 || p.SelfReusedBytes != 0 {
		t.Fatalf("reused=%d self=%d, want the 13 history items reused from another key", p.ReusedItems, p.SelfReusedBytes)
	}
	if p.Amount()*2 > p.RawBytes {
		t.Fatalf("billed %d of raw %d: reuse from another trace must be credited", p.Amount(), p.RawBytes)
	}
}

// TestMarkCommittedOnlyAfterUsageWritten: a request whose storage event was
// not written records nothing in the seen store, so the next request writes
// and bills those items again; once an event is written they are recorded.
func TestMarkCommittedOnlyAfterUsageWritten(t *testing.T) {
	e := newBillingEnv(t)
	failing := &attemptUsage{}
	failing.fail = true
	pod := e.pod(t, failing, storageCfg())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x30, 0x01, billingHistory(), "r", nil))
	pod.drainNow(context.Background())
	if len(insertsInto(e.ch.snapshot(), trajectory.ItemsTable)) != 1 {
		t.Fatal("fixture: the items insert must succeed")
	}
	if n := e.seenFields(t); n != 0 {
		t.Fatalf("%d seen entries recorded although the usage event was not written", n)
	}
	ok := &attemptUsage{}
	next := e.pod(t, ok, storageCfg())
	postTrajOTLP(t, next, trajTestOID, trajTestPID, billingTrace(t, 0x31, 0x01, billingHistory(), "r", nil))
	next.drainNow(context.Background())
	if p := ok.only(t); p.ReusedItems != 0 || p.NewItems != failing.only(t).NewItems {
		t.Fatalf("the next request must write and bill every item again: new=%d reused=%d", p.NewItems, p.ReusedItems)
	}
	if e.seenFields(t) == 0 {
		t.Fatal("items of a written event must be recorded")
	}
}

// TestFallbackZeroesCreditAcrossAllUsagesInDrain: every request of a drain
// whose items insert failed is billed raw with no credit.
func TestFallbackZeroesCreditAcrossAllUsagesInDrain(t *testing.T) {
	e := newBillingEnv(t)
	seedHistory(t, e)
	e.ch.mu.Lock()
	e.ch.failTrajItem = true
	e.ch.mu.Unlock()
	u := &attemptUsage{}
	pod := e.pod(t, u, storageCfg())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x40, 0x01, withQuestion("q1 "+strings.Repeat("x", 300)), "r1", nil))
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x41, 0x01, withQuestion("q2 "+strings.Repeat("y", 300)), "r2", nil))
	before := e.seenFields(t)
	pod.drainNow(context.Background())
	u.mu2.Lock()
	defer u.mu2.Unlock()
	if len(u.attempted) != 2 {
		t.Fatalf("records %d, want 2", len(u.attempted))
	}
	for _, r := range u.attempted {
		p := r.Properties
		if p.BillingBasis != auth.BasisRawFallback || p.StoredBytes != p.RawBytes || p.DedupSavedBytes != 0 || p.Amount() != p.RawBytes {
			t.Fatalf("fallback record %+v must bill raw with no credit", p)
		}
	}
	if e.seenFields(t) != before {
		t.Fatal("items of a failed items insert must not be recorded")
	}
}

// TestStorageModeUnknownModeBillsRaw: when the org's billing mode cannot be
// read the request is billed raw as observe_add (dev's fallback), with no
// credit, even with bill_deduped_bytes on.
func TestStorageModeUnknownModeBillsRaw(t *testing.T) {
	e := newBillingEnv(t)
	seedHistory(t, e)
	u := &unknownModeUsage{}
	pod := e.pod(t, u, storageCfg())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x50, 0x01, withQuestion("q"), "r", nil))
	pod.drainNow(context.Background())
	p := u.only(t)
	if p.BillingBasis != auth.BasisRawModeUnknown || p.Amount() != p.RawBytes || p.StoredBytes != p.RawBytes || p.DedupSavedBytes != 0 {
		t.Fatalf("unknown mode must bill raw with no credit: %+v", p)
	}
}

type unknownModeUsage struct{ attemptUsage }

func (*unknownModeUsage) ResolveTracingBillingMode(string) (string, bool) { return "storage", false }

// blockingUsage blocks its first EmitStorageBatch until release is closed.
type blockingUsage struct {
	attemptUsage
	entered chan struct{}
	release chan struct{}
	once    sync.Once
	calls   int
	callsMu sync.Mutex
}

func newBlockingUsage() *blockingUsage {
	return &blockingUsage{entered: make(chan struct{}), release: make(chan struct{})}
}

func (u *blockingUsage) EmitStorageBatch(ctx context.Context, recs []auth.StorageUsageRecord) []auth.StorageEmitResult {
	u.callsMu.Lock()
	u.calls++
	first := u.calls == 1
	u.callsMu.Unlock()
	if first {
		u.once.Do(func() { close(u.entered) })
		<-u.release
	}
	return u.attemptUsage.EmitStorageBatch(ctx, recs)
}

func (u *blockingUsage) written() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.raw)
}

// TestDrainNowDoesNotWaitForSlowUsageEmitter: with the usage workers
// running, a drain hands its usage off and returns while the emitter is
// still blocked; the event is written once the emitter answers.
func TestDrainNowDoesNotWaitForSlowUsageEmitter(t *testing.T) {
	e := newBillingEnv(t)
	u := newBlockingUsage()
	pod := e.pod(t, u, storageCfg())
	pod.startUsageWorkers()
	defer pod.stopUsageWorkers(time.Second, usageShutdownDrain, usageShutdownJoin)
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x60, 0x01, withQuestion("q"), "r", nil))
	done := make(chan struct{})
	go func() {
		pod.drainNow(context.Background())
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		close(u.release)
		t.Fatal("drainNow waited for the usage emitter")
	}
	<-u.entered
	if u.written() != 0 {
		t.Fatal("fixture: the emitter must still be blocked")
	}
	close(u.release)
	waitFor(t, "the usage event", func() bool { return u.written() == 1 })
}

// TestUsageQueueFullRunsInlineNeverDrops: with one worker blocked and the
// one-slot queue full, the next drain emits its usage inline; once the
// worker is released every job is written.
func TestUsageQueueFullRunsInlineNeverDrops(t *testing.T) {
	e := newBillingEnv(t)
	u := newBlockingUsage()
	pod := e.pod(t, u, storageCfg(), func(c *Config) { c.UsageQueueDepth, c.UsageWorkers = 1, 1 })
	pod.startUsageWorkers()
	post := func(trace byte) {
		postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, trace, 0x01, withQuestion(fmt.Sprintf("q%d", trace)), "r", nil))
		pod.drainNow(context.Background())
	}
	post(0x70)
	<-u.entered // the worker holds job 1
	post(0x71)  // queued
	post(0x72)  // queue full: inline
	if got := pod.usageInline.Load(); got != 1 {
		t.Fatalf("inline jobs %d, want 1", got)
	}
	if got := u.written(); got != 1 {
		t.Fatalf("written before release %d, want only the inline job", got)
	}
	close(u.release)
	pod.stopUsageWorkers(5*time.Second, usageShutdownDrain, usageShutdownJoin)
	if got := u.written(); got != 3 {
		t.Fatalf("written %d, want all 3 jobs", got)
	}
}

// TestShutdownFinalDrainUsageNotLostOrPanics: shutdown stops intake, runs
// the final drain, and only then stops the usage workers, so the final
// drain's usage and any queued job are written and nothing sends on a
// closed channel.
func TestShutdownFinalDrainUsageNotLostOrPanics(t *testing.T) {
	e := newBillingEnv(t)
	u := &attemptUsage{}
	pod := e.pod(t, u, storageCfg())
	pod.startUsageWorkers()
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x80, 0x01, withQuestion("q0"), "r", nil))
	pod.drainNow(context.Background()) // queued or written by a worker
	for i := byte(1); i <= 2; i++ {
		postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x80+i, 0x01, withQuestion(fmt.Sprintf("q%d", i)), "r", nil))
	}
	pod.shutdown() // final drain carries the two pending requests
	u.mu.Lock()
	defer u.mu.Unlock()
	if len(u.raw) != 3 {
		t.Fatalf("usage events after shutdown %d, want 3", len(u.raw))
	}
	if pod.usageRunning.Load() {
		t.Fatal("usage workers still marked running")
	}
}

// TestUsageTimestampIsAcceptTime: the deferred event carries the time the
// request was accepted, as dev's request-time event does, not the drain time.
func TestUsageTimestampIsAcceptTime(t *testing.T) {
	e := newBillingEnv(t)
	pod := e.pod(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), storageCfg())
	accepted := time.Now().UTC().Truncate(time.Second)
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0x90, 0x01, withQuestion("q"), "r", nil))
	time.Sleep(2100 * time.Millisecond)
	drainAt := time.Now().UTC().Truncate(time.Second)
	pod.drainNow(context.Background())
	entries := e.stream(t)
	if len(entries) != 1 {
		t.Fatalf("events %d", len(entries))
	}
	ts, err := time.Parse(time.RFC3339, entries[0].Values["timestamp"].(string))
	if err != nil {
		t.Fatal(err)
	}
	if ts.Before(accepted) || !ts.Before(drainAt) {
		t.Fatalf("timestamp %s, want the accept second %s (drain at %s)", ts, accepted, drainAt)
	}
}

// TestEventsModeEmittedBeforeDrain: an events-mode org's deduplicated
// request is billed at request time on dev's path (tracing_event, traces +
// spans) before any drain, nothing more is emitted by the drain, and its
// items are recorded once trajectory_items committed.
func TestEventsModeEmittedBeforeDrain(t *testing.T) {
	e := newBillingEnv(t)
	if err := e.rdb.Set(context.Background(), "tracing_billing_mode:"+trajTestOID, "events", time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
	pod := e.pod(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), storageCfg())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xa0, 0x01, withQuestion("q"), "r", nil))
	before := e.stream(t)
	if len(before) != 2 || before[0].Values["event_type"] != "tracing_event" || before[0].Values["amount"] != "1" ||
		before[1].Values["event_type"] != "tracing_event" || before[1].Values["amount"] != "1" {
		t.Fatalf("want a tracing_event for the span and one for the trace before the drain, got %v", before)
	}
	// dev's events-mode properties: the traces and source fields plus the
	// accepted body size as byte telemetry (payload_bytes == raw_bytes).
	var props map[string]any
	if s, _ := before[0].Values["properties"].(string); json.Unmarshal([]byte(s), &props) != nil ||
		props["traces"] != float64(1) || props["source"] != "fi-collector" {
		t.Fatalf("events properties changed: %v", before[0].Values["properties"])
	}
	if pb, _ := props["payload_bytes"].(float64); pb <= 0 || props["raw_bytes"] != props["payload_bytes"] {
		t.Fatalf("events byte telemetry changed: %v", before[0].Values["properties"])
	}
	pod.drainNow(context.Background())
	if after := e.stream(t); len(after) != 2 {
		t.Fatalf("the drain emitted %d more events", len(after)-2)
	}
	if e.seenFields(t) == 0 {
		t.Fatal("events-mode items must be recorded after the items insert")
	}
}

// TestEventsModeStreamIdenticalAcrossTrajectoryFlags: for an events-mode
// org the usage:events entries (all fields but the timestamp) are the same
// under every trajectory configuration as with the feature off.
func TestEventsModeStreamIdenticalAcrossTrajectoryFlags(t *testing.T) {
	e := newBillingEnv(t)
	body := billingTrace(t, 0xb0, 0x01, withQuestion("q"), "r", nil)
	entry := func(srv *Server) string {
		t.Helper()
		e.mr.Del("usage:events")
		if err := e.rdb.Set(context.Background(), "tracing_billing_mode:"+trajTestOID, "events", time.Hour).Err(); err != nil {
			t.Fatal(err)
		}
		postTrajOTLP(t, srv, trajTestOID, trajTestPID, body)
		srv.drainNow(context.Background())
		entries := e.stream(t)
		if len(entries) != 2 {
			t.Fatalf("events %d, want one for the span and one for the trace", len(entries))
		}
		var all []map[string]any
		for _, m := range entries {
			delete(m.Values, "timestamp")
			all = append(all, m.Values)
		}
		b, _ := json.Marshal(all)
		return string(b)
	}
	usage := auth.NewUsageEmitter(e.rdb, nil, e.log, 1000)
	base := Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}
	want := entry(New(base, e.writer, nil, usage, NoopMetering{}, WithLogger(e.log)))
	other := "22222222-2222-4222-8222-222222222222"
	for name, srv := range map[string]func() *Server{
		"bill flag only": func() *Server {
			return New(base, e.writer, nil, usage, NoopMetering{}, WithLogger(e.log), WithTrajectory(trajectory.Config{BillDedupedBytes: boolPtr(true)}, nil))
		},
		"on, no gate": func() *Server {
			return New(base, e.writer, nil, usage, NoopMetering{}, WithLogger(e.log), WithTrajectory(storageCfg(), newMiniRedisSeenStore(e.rdb, 100)))
		},
		"on, gate open": func() *Server { return e.pod(t, usage, storageCfg()) },
		"on, bill kill switch": func() *Server {
			return e.pod(t, usage, trajectory.Config{Mode: trajectory.ModeOn, BillDedupedBytes: boolPtr(false)}.Normalize())
		},
		"canary, project in": func() *Server {
			return e.pod(t, usage, trajectory.Config{Mode: trajectory.ModeCanary, CanaryProjectList: []string{trajTestPID}}.Normalize())
		},
		"canary, project out": func() *Server {
			return e.pod(t, usage, trajectory.Config{Mode: trajectory.ModeCanary, CanaryProjectList: []string{other}}.Normalize())
		},
	} {
		if got := entry(srv()); got != want {
			t.Fatalf("%s: events entry differs:\n got %s\nwant %s", name, got, want)
		}
	}
}

// TestItemsOfAResentChunkAreNotCreditedLater: a chunk sent again (the same
// spans) carries the first one's event_id, which the consumer drops, so new
// items it stored were never billed. They must not be recorded: a later trace
// that sends them writes and bills them again. Another chunk of the same trace
// has its own event, so its items are billed and credited later. Chunk 1 claims
// its event_id whatever it stored: items, nothing extractable (dev's path),
// or nothing because its items insert failed. The claims do not depend on
// the seen store sharing Redis: with seen_redis off (pod-local seen store)
// the same holds, and a billed chunk's items are still credited later on the
// pod. Before claims were decoupled from the seen store, seen_redis off
// recorded every item as unbilled and the control case reused nothing.
func TestItemsOfAResentChunkAreNotCreditedLater(t *testing.T) {
	big := "Chunk two question " + strings.Repeat("c", 2000)
	noContent := func(sp ptrace.Span) {
		sp.Attributes().Remove("input.value")
		sp.Attributes().Remove("output.value")
	}
	run := func(t *testing.T, seenRedis string, chunk2Trace, chunk2Span byte, chunk1 string) (chunk2, later streamProps) {
		e := newBillingEnv(t)
		var seen *trajectory.SeenStore
		if seenRedis == trajectory.SeenRedisOff {
			cfg := storageCfg()
			cfg.SeenRedis = trajectory.SeenRedisOff
			seen = trajectory.NewSeenStoreFor(cfg, e.rdb)
		} else {
			seen = newMiniRedisSeenStore(e.rdb, 10_000)
		}
		pod := e.podWithSeen(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), storageCfg(), seen)
		h := billingHistory()
		var mutate func(ptrace.Span)
		switch chunk1 {
		case "no content":
			mutate = noContent
		case "items insert failed":
			e.ch.mu.Lock()
			e.ch.failTrajItem = true
			e.ch.mu.Unlock()
		}
		postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xc0, 0x01, h, "r1", mutate))
		pod.drainNow(context.Background())
		if chunk1 == "items insert failed" {
			e.ch.mu.Lock()
			e.ch.failTrajItem = false
			e.ch.mu.Unlock()
			e.clock.Advance(trajectory.DefaultBreakerHold + time.Second)
		}
		h2 := append(append([]map[string]any{}, h...), map[string]any{"role": "user", "content": big})
		postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, chunk2Trace, chunk2Span, h2, "r2", nil))
		pod.drainNow(context.Background())
		h3 := append(append([]map[string]any{}, h2...), map[string]any{"role": "user", "content": "later"})
		postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xc9, 0x01, h3, "r3", nil))
		pod.drainNow(context.Background())
		entries := e.stream(t)
		if len(entries) != 3 {
			t.Fatalf("events %d, want 3", len(entries))
		}
		_, chunk2 = entryProps(t, entries[1])
		_, later = entryProps(t, entries[2])
		if chunk2.NewItemBytes < int64(len(big)) {
			t.Fatalf("fixture: chunk 2 must carry the big item as new (%d)", chunk2.NewItemBytes)
		}
		if seenRedis == trajectory.SeenRedisOff && e.seenFields(t) != 0 {
			t.Fatal("fixture: seen_redis off must not write seen keys")
		}
		return chunk2, later
	}
	for _, seenRedis := range []string{trajectory.SeenRedisOn, trajectory.SeenRedisOff} {
		t.Run("seen_redis "+seenRedis, func(t *testing.T) {
			for _, chunk1 := range []string{"items", "no content", "items insert failed"} {
				t.Run("same spans, chunk 1 "+chunk1, func(t *testing.T) {
					_, later := run(t, seenRedis, 0xc0, 0x01, chunk1)
					if later.NewItemBytes < int64(len(big)) {
						t.Fatalf("the later trace must write and bill chunk 2's item again: new_item_bytes %d < %d", later.NewItemBytes, len(big))
					}
				})
			}
			for name, trace := range map[string]byte{"another chunk of the trace": 0xc0, "its own trace": 0xc1} {
				t.Run("billed: chunk 2 is "+name, func(t *testing.T) {
					_, later := run(t, seenRedis, trace, 0x02, "items")
					if later.NewItemBytes >= int64(len(big)) {
						t.Fatalf("a billed chunk's items are credited later: new_item_bytes %d", later.NewItemBytes)
					}
				})
			}
		})
	}
}

// TestOverRedisBudgetKeepsClaimsAndPodLocalReuse: while Redis is above the
// seen store's memory budget the store writes no Redis key, but every
// single-trace storage event still claims its event_id in the transaction
// of its XADD, so its items are recorded in the pod LRU and a later trace on
// the same pod reuses them; only another pod does not (over budget costs only
// cross-pod dedup, as before claims existed). Before the fix no claim was
// written over budget, every item was recorded as unbilled, and the later
// trace on the same pod reused nothing.
func TestOverRedisBudgetKeepsClaimsAndPodLocalReuse(t *testing.T) {
	e := newBillingEnv(t)
	overStore := func() *trajectory.SeenStore {
		return trajectory.NewSeenStoreWithOptions(e.rdb, trajectory.SeenOptions{
			LRUSize: 1000, MaxReuseAge: 2 * time.Hour, Logger: e.log,
			MemoryProbe: func(context.Context) (int64, int64, error) { return 95, 100, nil },
		})
	}
	emitter := auth.NewUsageEmitter(e.rdb, nil, e.log, 1000)
	pod := e.podWithSeen(t, emitter, storageCfg(), overStore())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xd0, 0x01, billingHistory(), "r", nil))
	pod.drainNow(context.Background())
	if len(e.stream(t)) != 1 {
		t.Fatal("the usage event must still be written")
	}
	if n := e.seenFields(t); n != 0 {
		t.Fatalf("over budget, the seen store wrote %d Redis entries", n)
	}
	claims := 0
	for _, k := range e.mr.Keys() {
		if strings.HasPrefix(k, trajectory.BilledKeyPrefix) {
			claims++
		}
	}
	if claims != 1 {
		t.Fatalf("billed claims %d, want the event's one claim", claims)
	}
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xd1, 0x01, billingHistory(), "r", nil))
	pod.drainNow(context.Background())
	if _, p := entryProps(t, e.stream(t)[1]); p.ReusedItems == 0 {
		t.Fatal("the same pod must reuse the items it recorded in its LRU")
	}
	other := e.podWithSeen(t, emitter, storageCfg(), overStore())
	postTrajOTLP(t, other, trajTestOID, trajTestPID, billingTrace(t, 0xd2, 0x01, billingHistory(), "r", nil))
	other.drainNow(context.Background())
	if _, p := entryProps(t, e.stream(t)[2]); p.ReusedItems != 0 {
		t.Fatalf("another pod reused %d items that were never written to Redis", p.ReusedItems)
	}
}

// TestUsageStatsCountJobs: while the store is active the /healthz ingest
// section reports the usage queue and what the usage jobs did: events
// written, events not written (their items stay unrecorded) and events whose
// event_id was already claimed (the same chunk sent again). A dormant
// collector's section is unchanged.
func TestUsageStatsCountJobs(t *testing.T) {
	e := newBillingEnv(t)
	pod := e.pod(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), storageCfg())
	h := billingHistory()
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xe0, 0x01, h, "r1", nil))
	pod.drainNow(context.Background())
	h2 := append(append([]map[string]any{}, h...), map[string]any{"role": "user", "content": "chunk two"})
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xe0, 0x01, h2, "r2", nil))
	pod.drainNow(context.Background())
	if dormant := e.pod(t, &recordingTrajUsage{}, trajectory.Config{}.Normalize()); dormant.IngestStats().Usage != nil {
		t.Fatal("a dormant collector's /healthz must not carry the usage section")
	}
	stp := pod.IngestStats().Usage
	if stp == nil {
		t.Fatal("an active store's /healthz must carry the usage section")
	}
	st := *stp
	if st.Jobs != 2 || st.Records != 2 || st.RecordsNotFirst != 1 || st.RecordsFailed != 0 {
		t.Fatalf("usage stats %+v, want 2 jobs, 2 records, 1 not first, 0 failed", st)
	}
	if st.QueueCapacity <= 0 || st.QueueDepth != 0 || st.WorkersRunning {
		t.Fatalf("queue stats %+v", st)
	}
	failing := &attemptUsage{}
	failing.fail = true
	bad := e.pod(t, failing, storageCfg())
	postTrajOTLP(t, bad, trajTestOID, trajTestPID, billingTrace(t, 0xe1, 0x01, h, "r", nil))
	bad.drainNow(context.Background())
	if st := bad.UsageStats(); st.RecordsFailed != 1 || st.Records != 1 {
		t.Fatalf("failed write not counted: %+v", st)
	}
}

// TestDeferredDrainClaimedWriteFailureReportedAsLoss: the deferred drain
// path writes each single-trace storage event with a claim through the
// buffered emitter's EmitStorageBatch, outside its worker. When Redis refuses
// that write, the event is counted as failed in the drain's usage stats and in
// the emitter's Failed total, and the emitter's loss reporter logs a "usage
// loss" line with reason claimed_storage_batch_write_failed.
func TestDeferredDrainClaimedWriteFailureReportedAsLoss(t *testing.T) {
	e := newBillingEnv(t)
	var logs lockedBuffer
	usage := auth.NewBufferedUsageEmitter(e.rdb, nil, slog.New(slog.NewJSONHandler(&logs, nil)), 1000)
	t.Cleanup(usage.Close)
	pod := e.pod(t, usage, storageCfg())
	// A string at the stream key makes every XADD fail with WRONGTYPE.
	if err := e.mr.Set("usage:events", "not-a-stream"); err != nil {
		t.Fatal(err)
	}
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xe8, 0x01, billingHistory(), "r", nil))
	pod.drainNow(context.Background())
	if st := pod.UsageStats(); st.Jobs != 1 || st.Records != 1 || st.RecordsFailed != 1 {
		t.Fatalf("usage stats %+v, want one job with its one record failed", st)
	}
	usage.Close()
	if s := usage.UsageSnapshot(); s.Failed != 1 || s.Dropped != 0 || s.Written != 0 {
		t.Fatalf("usage snapshot %+v, want the claimed storage event counted as failed", s)
	}
	var reasoned []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		if line == "" {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("log line is not JSON: %s", line)
		}
		if rec["msg"] == "usage loss" && rec["reason"] == "claimed_storage_batch_write_failed" {
			reasoned = append(reasoned, rec)
		}
	}
	if len(reasoned) != 1 || reasoned[0]["claimed_failed_delta"] != float64(1) || reasoned[0]["claimed_failed_total"] != float64(1) {
		t.Fatalf("usage loss lines with the storage reason %v, want one with delta 1", reasoned)
	}
}

// TestRecordingUsageHonoursClaims: the shared test emitter answers claims as
// the real one does, so tests built on it see a chunk sent again as not first
// and its items as unrecorded.
func TestRecordingUsageHonoursClaims(t *testing.T) {
	e := newBillingEnv(t)
	u := &recordingTrajUsage{}
	pod := e.pod(t, u, storageCfg())
	h := billingHistory()
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xe8, 0x01, h, "r1", nil))
	pod.drainNow(context.Background())
	before := e.seenFields(t)
	h2 := append(append([]map[string]any{}, h...), map[string]any{"role": "user", "content": "chunk two " + strings.Repeat("z", 500)})
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xe8, 0x01, h2, "r2", nil))
	pod.drainNow(context.Background())
	u.mu.Lock()
	first := append([]bool(nil), u.first...)
	u.mu.Unlock()
	if len(first) != 2 || !first[0] || first[1] {
		t.Fatalf("first per event %v, want [true false]", first)
	}
	if after := e.seenFields(t); after != before {
		t.Fatalf("a not-first request recorded %d items", after-before)
	}
}

// TestQueuedUsageKeepsNoItemContent: a request's usage record keeps only the
// keys and commit records of its items, not their content, so a usage job
// waiting in the queue does not hold the request's payload after its drain
// released the memory it was accounted for. The batch's own items, which
// the drain inserts, keep their content.
func TestQueuedUsageKeepsNoItemContent(t *testing.T) {
	e := newBillingEnv(t)
	pod := e.pod(t, &recordingTrajUsage{}, storageCfg())
	b := trajectory.NewBatch()
	content := strings.Repeat("payload ", 1000)
	it := trajectory.Item{ProjectID: trajTestPID, ScopeID: "sess", ItemHash: strings.Repeat("a", 32), ItemType: "message", Role: "user", Content: content,
		Commit: trajectory.ItemCommit{Committer: "c0ffee", Refresh: true}}
	b.AddItem(it)
	traces := ptrace.NewTraces()
	traces.ResourceSpans().AppendEmpty().ScopeSpans().AppendEmpty().Spans().AppendEmpty().SetTraceID(pcommon.TraceID([16]byte{1}))
	u := pod.prepareUsage(context.Background(), traces, trajectoryResult{usage: trajectory.UsageReport{DedupApplied: true}, batch: b}, "k")
	if u == nil || len(u.items) != 1 {
		t.Fatalf("usage %+v", u)
	}
	got := u.items[0]
	if got.Content != "" || got.Role != "" || got.ItemType != "" {
		t.Fatalf("queued usage keeps item content (%d bytes)", len(got.Content))
	}
	if got.Key() != it.Key() || got.Commit != it.Commit {
		t.Fatalf("commit record changed: %+v", got)
	}
	if b.Items()[0].Content != content {
		t.Fatal("the batch's items must keep their content for the insert")
	}
}

// TestStoredBillCoversPersistedBytes checks the bill against what the fake
// ClickHouse received, not against the bill's own formula: a request that
// reuses another trace's history is billed below its raw bytes, yet never
// below the bytes it persisted (its span row's input, output and envelope,
// and the content and key columns of the items it wrote).
func TestStoredBillCoversPersistedBytes(t *testing.T) {
	e := newBillingEnv(t)
	seedHistory(t, e)
	e.ch.reset()
	pod := e.pod(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), storageCfg())
	q := "A new question " + strings.Repeat("n", 1500)
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xe4, 0x01, withQuestion(q), "A new reply "+strings.Repeat("r", 300), nil))
	pod.drainNow(context.Background())
	inserts := e.ch.snapshot()
	var kept int64
	str := func(row map[string]any, k string) int64 {
		v, _ := row[k].(string)
		return int64(len(v))
	}
	spanRows := 0
	for _, ins := range insertsInto(inserts, "spans") {
		for _, row := range ins.Rows {
			spanRows++
			kept += str(row, "input") + str(row, "output") + str(row, "payload_envelope")
		}
	}
	itemRows := 0
	for _, ins := range insertsInto(inserts, trajectory.ItemsTable) {
		for _, row := range ins.Rows {
			itemRows++
			kept += str(row, "content") + str(row, "scope_id") + str(row, "item_hash") + str(row, "item_type") + str(row, "role")
		}
	}
	if spanRows != 1 || itemRows == 0 {
		t.Fatalf("fixture: span rows %d, item rows %d", spanRows, itemRows)
	}
	entries := e.stream(t)
	if len(entries) != 1 {
		t.Fatalf("events %d", len(entries))
	}
	amount, p := entryProps(t, entries[0])
	if p.BillingBasis != auth.BasisDedupedStorage || amount != p.StoredBytes {
		t.Fatalf("basis %q amount %d stored %d", p.BillingBasis, amount, p.StoredBytes)
	}
	if amount < kept {
		t.Fatalf("billed %d below the %d bytes persisted for the request", amount, kept)
	}
	if amount >= p.RawBytes {
		t.Fatalf("billed %d of raw %d: the reused history must be credited", amount, p.RawBytes)
	}
	if p.ReusedItems == 0 {
		t.Fatal("fixture: the history must be reused")
	}
}

// TestBillRawKeyForcesRaw: while auth.BillRawKey exists, deduplicated
// storage requests are billed raw (basis "raw"); stored_bytes still reports
// the deduplicated size.
func TestBillRawKeyForcesRaw(t *testing.T) {
	e := newBillingEnv(t)
	seedHistory(t, e)
	if err := e.rdb.Set(context.Background(), auth.BillRawKey, "1", 0).Err(); err != nil {
		t.Fatal(err)
	}
	pod := e.pod(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), storageCfg())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xe0, 0x01, withQuestion("q"), "r", nil))
	pod.drainNow(context.Background())
	amount, p := entryProps(t, e.stream(t)[0])
	if p.BillingBasis != auth.BasisRaw || amount != p.RawBytes || p.StoredBytes >= p.RawBytes {
		t.Fatalf("forced raw: amount=%d %+v", amount, p)
	}
}

// payloadUsage records dev's EmitIngestion payload bytes.
type payloadUsage struct {
	mu    sync.Mutex
	bytes []int64
}

func (u *payloadUsage) EmitIngestion(_ string, _, _ int, b int64, _ string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.bytes = append(u.bytes, b)
}

// TestRawBytesMeasuredAfterNormalizationEqualsDev: raw_bytes is measured
// where dev measures its amount, after conversion normalized the request.
// The fixture carries a span event attribute normalization removes, so a
// measurement before conversion would differ.
func TestRawBytesMeasuredAfterNormalizationEqualsDev(t *testing.T) {
	e := newBillingEnv(t)
	body := billingTrace(t, 0xf0, 0x01, withQuestion("q"), "r", func(sp ptrace.Span) {
		sp.Attributes().PutStr("fi.normalization.profile", "test")
		ev := sp.Events().AppendEmpty()
		ev.SetName("note")
		ev.Attributes().PutStr("custom.dropped_by_normalization", strings.Repeat("z", 800))
	})
	dev := &payloadUsage{}
	devSrv := New(Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}, e.writer, nil, dev, NoopMetering{}, WithLogger(e.log))
	postTrajOTLP(t, devSrv, trajTestOID, trajTestPID, body)
	u := &attemptUsage{}
	pod := e.pod(t, u, storageCfg())
	postTrajOTLP(t, pod, trajTestOID, trajTestPID, body)
	pod.drainNow(context.Background())
	if len(dev.bytes) != 1 {
		t.Fatalf("dev events %d", len(dev.bytes))
	}
	if int(dev.bytes[0]) >= len(body)-700 {
		t.Fatalf("fixture: normalization must shrink the request (dev %d, body %d)", dev.bytes[0], len(body))
	}
	if p := u.only(t); p.RawBytes != dev.bytes[0] {
		t.Fatalf("raw_bytes %d, dev amount %d", p.RawBytes, dev.bytes[0])
	}
}

// TestDefaultConfigNeverBillsDedupedStorage: with every trajectory setting
// at its default no event carries a billing basis (dev's event).
func TestDefaultConfigNeverBillsDedupedStorage(t *testing.T) {
	e := newBillingEnv(t)
	srv := New(Config{BatchMaxRows: 100, BatchMaxAge: time.Minute}, e.writer, nil, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), NoopMetering{},
		WithLogger(e.log), WithTrajectory(trajectory.Config{}, nil))
	postTrajOTLP(t, srv, trajTestOID, trajTestPID, billingTrace(t, 0xf5, 0x01, withQuestion("q"), "r", nil))
	srv.drainNow(context.Background())
	entries := e.stream(t)
	if len(entries) != 1 || strings.Contains(entries[0].Values["properties"].(string), "billing_basis") {
		t.Fatalf("default config emitted %v", entries)
	}
}

// TestServerClaimsIsolatedByOrgSameTraceID verifies that two organisations
// sending the same client-chosen trace and span ids produce distinct event_ids and
// distinct Redis billed claims, and neither organisation's duplicate affects
// the other.
func TestServerClaimsIsolatedByOrgSameTraceID(t *testing.T) {
	e := newBillingEnv(t)
	const (
		orgA = "00000000-0000-4000-8000-0000000000a1"
		orgB = "00000000-0000-4000-8000-0000000000b2"
		pidA = "11111111-1111-4111-8111-1111111111a1"
		pidB = "11111111-1111-4111-8111-1111111111b2"
	)
	pod := e.pod(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), storageCfg())
	postTrajOTLP(t, pod, orgA, pidA, billingTrace(t, 0xaa, 0x01, billingHistory(), "reply A", nil))
	postTrajOTLP(t, pod, orgB, pidB, billingTrace(t, 0xaa, 0x01, billingHistory(), "reply B", nil))
	pod.drainNow(context.Background())

	entries := e.stream(t)
	if len(entries) != 2 {
		t.Fatalf("events %d, want 2", len(entries))
	}
	if entries[0].Values["event_id"] == entries[1].Values["event_id"] {
		t.Fatalf("two orgs with the same trace_id shared event_id %v", entries[0].Values["event_id"])
	}
	claimKeys := 0
	for _, k := range e.mr.Keys() {
		if strings.HasPrefix(k, trajectory.BilledKeyPrefix) {
			claimKeys++
		}
	}
	if claimKeys != 2 {
		t.Fatalf("claim keys %d, want 2 (one per org)", claimKeys)
	}
}

// TestServerUnconfirmedRowBillsOnlyAffectedOrgRaw verifies that when one
// organisation's span row in a shared drain is unconfirmed (dead-lettered),
// only that organisation bills raw_fallback while another organisation's
// confirmed row in the same drain keeps deduped_storage billing.
func TestServerUnconfirmedRowBillsOnlyAffectedOrgRaw(t *testing.T) {
	e := newBillingEnv(t)

	const (
		orgA = "00000000-0000-4000-8000-0000000000a1"
		orgB = "00000000-0000-4000-8000-0000000000b2"
		pidA = "11111111-1111-4111-8111-1111111111a1"
		pidB = "11111111-1111-4111-8111-1111111111b2"
	)
	// Seed history for both projects so both requests get dedup savings.
	seed := e.pod(t, &recordingTrajUsage{}, storageCfg())
	postTrajOTLP(t, seed, orgB, pidB, billingTrace(t, 0x12, 0x01, billingHistory(), "seed B", nil))
	postTrajOTLP(t, seed, orgA, pidA, billingTrace(t, 0x11, 0x01, billingHistory(), "seed A", nil))
	seed.drainNow(context.Background())

	e.ch.mu.Lock()
	e.ch.failStrictSpansWith = "fail-org-a-only"
	e.ch.mu.Unlock()

	u := &attemptUsage{}
	pod := e.pod(t, u, storageCfg())
	// Configure one insert per row after server.New (which resets writer limits),
	// so orgB's row confirms while orgA's row fails in the same drain.
	e.writer.SetMaxInsertBytes(1)
	e.writer.SetMaxConcurrentInserts(1)
	postTrajOTLP(t, pod, orgB, pidB, billingTrace(t, 0xc2, 0x01, withQuestion("qB"), "reply ok org B", nil))
	postTrajOTLP(t, pod, orgA, pidA, billingTrace(t, 0xc1, 0x01, withQuestion("qA"), "reply fail-org-a-only", nil))
	pod.drainNow(context.Background())

	if len(u.attempted) != 2 {
		t.Fatalf("storage records %d, want 2", len(u.attempted))
	}
	byOrg := map[string]auth.StorageUsageProperties{}
	for _, r := range u.attempted {
		byOrg[r.OrgID] = r.Properties
	}
	pA, okA := byOrg[orgA]
	pB, okB := byOrg[orgB]
	if !okA || !okB {
		t.Fatalf("missing org records: %+v", byOrg)
	}
	if pA.BillingBasis != auth.BasisRawFallback || pA.Amount() != pA.RawBytes || pA.DedupSavedBytes != 0 {
		t.Fatalf("orgA with unconfirmed row must bill raw_fallback: %+v", pA)
	}
	if pB.BillingBasis != auth.BasisDedupedStorage || pB.Amount() != pB.StoredBytes || pB.StoredBytes >= pB.RawBytes {
		t.Fatalf("orgB with confirmed row in same drain must keep deduped_storage: %+v", pB)
	}
}

// TestServerDeduplicatedBytesBillingPaths verifies every defined billing path
// for deduplicated bytes: default unset FI_BILL_DEDUPED_BYTES (deduped_storage),
// explicit false kill switch (raw_shadow), and Redis BillRawKey (raw).
func TestServerDeduplicatedBytesBillingPaths(t *testing.T) {
	for _, tc := range []struct {
		name        string
		billDeduped *bool
		setBillRaw  bool
		wantBasis   string
	}{
		{"unset defaults to deduped_storage", nil, false, auth.BasisDedupedStorage},
		{"explicit false bills raw_shadow", boolPtr(false), false, auth.BasisRawShadow},
		{"BillRawKey forces raw", nil, true, auth.BasisRaw},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newBillingEnv(t)
			seedHistory(t, e)
			if tc.setBillRaw {
				if err := e.rdb.Set(context.Background(), auth.BillRawKey, "1", 0).Err(); err != nil {
					t.Fatal(err)
				}
			}
			cfg := trajectory.Config{Mode: trajectory.ModeOn, BillDedupedBytes: tc.billDeduped}.Normalize()
			pod := e.pod(t, auth.NewUsageEmitter(e.rdb, nil, e.log, 1000), cfg)
			postTrajOTLP(t, pod, trajTestOID, trajTestPID, billingTrace(t, 0xd1, 0x01, withQuestion("billing path check"), "ok", nil))
			pod.drainNow(context.Background())
			entries := e.stream(t)
			if len(entries) != 1 {
				t.Fatalf("events %d, want 1", len(entries))
			}
			amount, p := entryProps(t, entries[0])
			if p.BillingBasis != tc.wantBasis {
				t.Fatalf("basis %q, want %q", p.BillingBasis, tc.wantBasis)
			}
			if tc.wantBasis == auth.BasisDedupedStorage {
				if amount != p.StoredBytes || p.StoredBytes >= p.RawBytes {
					t.Fatalf("deduped_storage: amount=%d stored=%d raw=%d", amount, p.StoredBytes, p.RawBytes)
				}
			} else {
				if amount != p.RawBytes || p.StoredBytes >= p.RawBytes {
					t.Fatalf("%s: amount=%d stored=%d raw=%d", tc.wantBasis, amount, p.StoredBytes, p.RawBytes)
				}
			}
		})
	}
}
