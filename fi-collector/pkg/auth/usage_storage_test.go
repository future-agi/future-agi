package auth

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

var updateUsageFixture = flag.Bool("update-usage-fixture", false, "rewrite the collector usage golden fixture")

// usageFixturePath is the shared collector/consumer contract fixture.
var usageFixturePath = filepath.Join("..", "..", "..", "futureagi", "ee", "usage", "tests", "fixtures", "collector_observe_add.json")

const (
	goldenOrg = "00000000-0000-4000-8000-0000000000a1"
	goldenPID = "11111111-1111-4111-8111-111111111111"
)

var goldenAt = time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)

func goldenProps(basis string, credited bool) StorageUsageProperties {
	p := StorageUsageProperties{Spans: 3, Source: "fi-collector", BillingBasis: basis, RawBytes: 10_000, StoredBytes: 10_000, ProjectIDs: []string{goldenPID}}
	if credited {
		p.StoredBytes, p.NewItemBytes, p.DedupSavedBytes = 4_000, 1_500, 6_000
		p.NewItems, p.ReusedItems, p.SelfReusedBytes = 2, 10, 300
		p.RefreshItems, p.RefreshItemBytes = 1, 250
		p.ItemMetaBytes, p.PromotedCopyBytes = 200, 8_000
	}
	return p
}

type goldenEntry struct {
	Name     string            `json:"name"`
	DedupKey string            `json:"dedup_key"`
	Fields   map[string]string `json:"fields"`
}

type goldenDoc struct {
	Description string        `json:"description"`
	Entries     []goldenEntry `json:"entries"`
}

func newTestEmitter(t *testing.T) (*UsageEmitter, *redis.Client, *miniredis.Miniredis) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	return NewUsageEmitter(rdb, nil, slog.Default(), 0), rdb, mr
}

func streamFields(t *testing.T, rdb *redis.Client) []map[string]string {
	t.Helper()
	msgs, err := rdb.XRange(context.Background(), usageStreamKey, "-", "+").Result()
	if err != nil {
		t.Fatal(err)
	}
	out := make([]map[string]string, len(msgs))
	for i, m := range msgs {
		out[i] = map[string]string{}
		for k, v := range m.Values {
			out[i][k] = v.(string)
		}
	}
	return out
}

// TestEmitIngestionGoldenFixture writes one observe_add per billing basis
// (EmitStorageBatch) and one events-mode tracing_event (EmitIngestion) and
// compares every stream field with the fixture the Python consumer contract
// tests parse. Properties are compared decoded. Regenerate with
//
//	go test ./pkg/auth -run TestEmitIngestionGoldenFixture -update-usage-fixture
func TestEmitIngestionGoldenFixture(t *testing.T) {
	u, rdb, _ := newTestEmitter(t)
	specs := []struct {
		basis    string
		credited bool
	}{
		{BasisDedupedStorage, true}, {BasisRawShadow, true}, {BasisRaw, true},
		{BasisRawFallback, false}, {BasisRawModeUnknown, false},
	}
	var recs []StorageUsageRecord
	var entries []goldenEntry
	for i, sp := range specs {
		key := "4bf92f3577b34da6a3ce929d0e0e47" + string(rune('0'+(i+1)/10)) + string(rune('0'+(i+1)%10))
		recs = append(recs, StorageUsageRecord{OrgID: goldenOrg, DedupKey: key, AcceptedAt: goldenAt, Properties: goldenProps(sp.basis, sp.credited)})
		entries = append(entries, goldenEntry{Name: sp.basis, DedupKey: key})
	}
	for i, r := range u.EmitStorageBatch(context.Background(), recs) {
		if r.Err != nil || !r.FirstBilled {
			t.Fatalf("record %d: %+v", i, r)
		}
	}
	eventsKey := "4bf92f3577b34da6a3ce929d0e0e4706"
	setTracingMode(t, rdb, goldenOrg, "events")
	u.EmitIngestion(goldenOrg, 1, 3, 10_000, eventsKey)
	entries = append(entries, goldenEntry{Name: "events", DedupKey: eventsKey})

	got := streamFields(t, rdb)
	if len(got) != len(entries) {
		t.Fatalf("stream entries %d, want %d", len(got), len(entries))
	}
	for i := range entries {
		entries[i].Fields = got[i]
	}
	if *updateUsageFixture {
		entries[len(entries)-1].Fields["timestamp"] = goldenAt.Format(time.RFC3339)
		b, err := json.MarshalIndent(goldenDoc{
			Description: "usage:events entries exactly as fi-collector XADDs them (flat string fields): one observe_add per storage billing basis and one events-mode tracing_event. Generated and checked by fi-collector pkg/auth TestEmitIngestionGoldenFixture; parsed by ee/usage/tests/test_collector_usage_contract.py. The events entry's timestamp is the emit time and is not compared.",
			Entries:     entries,
		}, "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(usageFixturePath, append(b, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	raw, err := os.ReadFile(usageFixturePath)
	if err != nil {
		t.Fatalf("read %s: %v", usageFixturePath, err)
	}
	var want goldenDoc
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatal(err)
	}
	if len(want.Entries) != len(entries) {
		t.Fatalf("fixture entries %d, want %d", len(want.Entries), len(entries))
	}
	for i, w := range want.Entries {
		g := entries[i]
		if w.Name != g.Name || w.DedupKey != g.DedupKey {
			t.Fatalf("entry %d is %s/%s, fixture %s/%s", i, g.Name, g.DedupKey, w.Name, w.DedupKey)
		}
		for _, k := range []string{"event_id", "org_id", "event_type", "amount"} {
			if g.Fields[k] != w.Fields[k] {
				t.Errorf("%s: %s = %q, fixture %q", g.Name, k, g.Fields[k], w.Fields[k])
			}
		}
		if g.Name != "events" && g.Fields["timestamp"] != w.Fields["timestamp"] {
			t.Errorf("%s: timestamp %q, fixture %q", g.Name, g.Fields["timestamp"], w.Fields["timestamp"])
		}
		var gp, wp map[string]any
		if err := json.Unmarshal([]byte(g.Fields["properties"]), &gp); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal([]byte(w.Fields["properties"]), &wp); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(gp, wp) {
			t.Errorf("%s: properties %s, fixture %s", g.Name, g.Fields["properties"], w.Fields["properties"])
		}
		if len(g.Fields) != len(w.Fields) {
			t.Errorf("%s: fields %v, fixture %v", g.Name, g.Fields, w.Fields)
		}
	}
}

// TestBillingBasisLabels: the amount is stored_bytes only for
// deduped_storage; every other basis bills raw_bytes.
func TestBillingBasisLabels(t *testing.T) {
	for basis, want := range map[string]int64{
		BasisDedupedStorage: 4_000,
		BasisRawShadow:      10_000,
		BasisRaw:            10_000,
		BasisRawFallback:    10_000,
		BasisRawModeUnknown: 10_000,
	} {
		p := goldenProps(basis, true)
		if got := p.Amount(); got != want {
			t.Errorf("%s: amount %d, want %d", basis, got, want)
		}
	}
}

// TestEmitStorageBatchOneTransactionPerJob: a job's records (and claims) go
// to Redis in one MULTI/EXEC round trip.
func TestEmitStorageBatchOneTransactionPerJob(t *testing.T) {
	u, rdb, _ := newTestEmitter(t)
	// Initialize the connection first, so only the job's traffic is counted.
	if err := rdb.Ping(context.Background()).Err(); err != nil {
		t.Fatal(err)
	}
	var pipelines, singles atomic.Int32
	rdb.AddHook(countingHook{pipelines: &pipelines, singles: &singles})
	w := "traj:billed:v1:1"
	var recs []StorageUsageRecord
	for i := 0; i < 5; i++ {
		r := StorageUsageRecord{OrgID: goldenOrg, DedupKey: "k" + string(rune('a'+i)), AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true)}
		if i%2 == 0 {
			r.Claim = &BilledClaim{WriteKey: w, ReadKeys: []string{"traj:billed:v1:0"}, ExpireAt: goldenAt.Add(72 * time.Hour)}
		}
		recs = append(recs, r)
	}
	for _, r := range u.EmitStorageBatch(context.Background(), recs) {
		if r.Err != nil || !r.FirstBilled {
			t.Fatalf("result %+v", r)
		}
	}
	if pipelines.Load() != 1 || singles.Load() != 0 {
		t.Fatalf("round trips: %d pipelines, %d single commands; want one transaction", pipelines.Load(), singles.Load())
	}
	if got := len(streamFields(t, rdb)); got != 5 {
		t.Fatalf("events %d", got)
	}
}

type countingHook struct{ pipelines, singles *atomic.Int32 }

func (countingHook) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h countingHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		h.singles.Add(1)
		return next(ctx, cmd)
	}
}
func (h countingHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		h.pipelines.Add(1)
		return next(ctx, cmds)
	}
}

// TestEmitStorageBatchFieldsMatchSingleEmit: a raw-billed storage record
// writes the same event_id, org, event type and amount as dev's
// EmitIngestion for the same request, with the accept time as timestamp.
func TestEmitStorageBatchFieldsMatchSingleEmit(t *testing.T) {
	u, rdb, mr := newTestEmitter(t)
	setTracingMode(t, rdb, goldenOrg, "storage")
	u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-x")
	dev := streamFields(t, rdb)[0]
	mr.Del(usageStreamKey)
	u.EmitStorageBatch(context.Background(), []StorageUsageRecord{{OrgID: goldenOrg, DedupKey: "trace-x", AcceptedAt: goldenAt, Properties: goldenProps(BasisRawShadow, true)}})
	got := streamFields(t, rdb)[0]
	for _, k := range []string{"event_id", "org_id", "event_type", "amount"} {
		if got[k] != dev[k] {
			t.Errorf("%s = %q, dev %q", k, got[k], dev[k])
		}
	}
	if got["timestamp"] != "2026-11-28T12:00:00Z" {
		t.Errorf("timestamp %q, want the accept time", got["timestamp"])
	}
}

// TestEmitStorageBatchClaimFirstOnlyOnce: the first event for an event_id
// claims it; a later event for the same id (an export chunk of the same
// trace, in the same or a later job, or found in an older generation) is
// not first; another id is.
func TestEmitStorageBatchClaimFirstOnlyOnce(t *testing.T) {
	u, rdb, _ := newTestEmitter(t)
	claim := &BilledClaim{WriteKey: "traj:billed:v1:10", ReadKeys: []string{"traj:billed:v1:9", "traj:billed:v1:8"}, ExpireAt: time.Now().Add(72 * time.Hour)}
	rec := func(key string) StorageUsageRecord {
		return StorageUsageRecord{OrgID: goldenOrg, DedupKey: key, AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim}
	}
	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{rec("t1"), rec("t1"), rec("t2")})
	if !res[0].FirstBilled || res[1].FirstBilled || !res[2].FirstBilled {
		t.Fatalf("same job: %+v", res)
	}
	if res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{rec("t1")}); res[0].FirstBilled {
		t.Fatal("a later job's duplicate must not be first")
	}
	if err := rdb.HSet(context.Background(), "traj:billed:v1:8", billingEventID("t3"), "1").Err(); err != nil {
		t.Fatal(err)
	}
	if res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{rec("t3")}); res[0].FirstBilled {
		t.Fatal("an id claimed two generations ago must not be first")
	}
	if ttl := rdb.TTL(context.Background(), claim.WriteKey).Val(); ttl <= 0 {
		t.Fatalf("claim key has no expiry (ttl %s)", ttl)
	}
	if got := len(streamFields(t, rdb)); got != 5 {
		t.Fatalf("every event is still written: %d", got)
	}
}

// TestEmitStorageBatchWriteFailureReported: when Redis is down no record is
// reported written, so the caller records none of their items.
func TestEmitStorageBatchWriteFailureReported(t *testing.T) {
	u, _, mr := newTestEmitter(t)
	mr.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	for _, r := range u.EmitStorageBatch(ctx, []StorageUsageRecord{{OrgID: goldenOrg, DedupKey: "k", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true)}}) {
		if r.Err == nil {
			t.Fatal("a failed write must be reported")
		}
	}
	var nilU *UsageEmitter
	if r := nilU.EmitStorageBatch(ctx, make([]StorageUsageRecord, 1)); !errors.Is(r[0].Err, errNoUsageEmitter) {
		t.Fatalf("nil emitter: %+v", r)
	}
}

// TestEmitStorageBatchNeverEmitsTracingEvent: storage records are always
// observe_add, whatever the cached mode now says: the mode was resolved when
// the request was accepted, and events-mode requests never reach the batch.
func TestEmitStorageBatchNeverEmitsTracingEvent(t *testing.T) {
	u, rdb, _ := newTestEmitter(t)
	setTracingMode(t, rdb, goldenOrg, "events")
	u.EmitStorageBatch(context.Background(), []StorageUsageRecord{{OrgID: goldenOrg, DedupKey: "k", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true)}})
	for _, f := range streamFields(t, rdb) {
		if f["event_type"] != "observe_add" {
			t.Fatalf("storage batch wrote %v", f)
		}
	}
}

// TestResolveTracingBillingModeKnown: a cached mode and a missing Postgres
// are known; a Postgres error with no cached value is unknown (and, as on
// dev, EmitIngestion still bills storage and does not cache it).
func TestResolveTracingBillingModeKnown(t *testing.T) {
	u, rdb, _ := newTestEmitter(t)
	if mode, known := u.ResolveTracingBillingMode("org-none"); mode != "storage" || !known {
		t.Fatalf("no pg: %s %v", mode, known)
	}
	setTracingMode(t, rdb, "org-ev", "events")
	if mode, known := u.ResolveTracingBillingMode("org-ev"); mode != "events" || !known {
		t.Fatalf("cached: %s %v", mode, known)
	}
	pool, err := pgxpool.New(context.Background(), "postgres://u:p@127.0.0.1:1/db?connect_timeout=1")
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	u.pg = pool
	if mode, known := u.ResolveTracingBillingMode("org-down"); mode != "storage" || known {
		t.Fatalf("pg down: %s %v", mode, known)
	}
	if n := rdb.Exists(context.Background(), "tracing_billing_mode:org-down").Val(); n != 0 {
		t.Fatal("an unknown mode must not be cached")
	}
}

// TestBillRawForcedReadsKey: BillRawKey present forces raw; absent does not.
func TestBillRawForcedReadsKey(t *testing.T) {
	u, rdb, _ := newTestEmitter(t)
	if u.BillRawForced(context.Background()) {
		t.Fatal("no key: not forced")
	}
	u2 := NewUsageEmitter(rdb, nil, slog.Default(), 0)
	if err := rdb.Set(context.Background(), BillRawKey, "1", 0).Err(); err != nil {
		t.Fatal(err)
	}
	if !u2.BillRawForced(context.Background()) {
		t.Fatal("key set: forced")
	}
}

// TestEmitIngestionClaimedFieldsMatchDev: the claimed variant writes dev's
// EmitIngestion event field for field (timestamp aside) and claims the
// event_id for a storage-mode org; an events-mode org gets dev's
// tracing_event and no claim.
func TestEmitIngestionClaimedFieldsMatchDev(t *testing.T) {
	u, rdb, mr := newTestEmitter(t)
	claim := &BilledClaim{WriteKey: "traj:billed:v1:10", ReadKeys: []string{"traj:billed:v1:9"}, ExpireAt: time.Now().Add(72 * time.Hour)}
	for _, mode := range []string{"storage", "events"} {
		mr.FlushAll()
		setTracingMode(t, rdb, goldenOrg, mode)
		u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-y")
		dev := streamFields(t, rdb)[0]
		mr.Del(usageStreamKey)
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-y", claim)
		got := streamFields(t, rdb)
		if len(got) != 1 {
			t.Fatalf("%s: events %d", mode, len(got))
		}
		delete(dev, "timestamp")
		delete(got[0], "timestamp")
		if !reflect.DeepEqual(got[0], dev) {
			t.Fatalf("%s: claimed event %v, dev %v", mode, got[0], dev)
		}
		claimed := rdb.HExists(context.Background(), claim.WriteKey, billingEventID("trace-y")).Val()
		if claimed != (mode == "storage") {
			t.Fatalf("%s: claimed=%v", mode, claimed)
		}
	}
	// A storage chunk after a claimed dev-path event of the same trace is
	// not first.
	mr.FlushAll()
	setTracingMode(t, rdb, goldenOrg, "storage")
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-z", claim)
	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{{OrgID: goldenOrg, DedupKey: "trace-z", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim}})
	if res[0].Err != nil || res[0].FirstBilled {
		t.Fatalf("a chunk after a claimed dev-path event must not be first: %+v", res[0])
	}
}
