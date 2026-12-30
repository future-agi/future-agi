package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strings"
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
		key := fmt.Sprintf("dedup-%04d", i+1)
		recs = append(recs, StorageUsageRecord{OrgID: goldenOrg, DedupKey: key, AcceptedAt: goldenAt, Properties: goldenProps(sp.basis, sp.credited)})
		entries = append(entries, goldenEntry{Name: sp.basis, DedupKey: key})
	}
	for i, r := range u.EmitStorageBatch(context.Background(), recs) {
		if r.Err != nil || !r.FirstBilled {
			t.Fatalf("record %d: %+v", i, r)
		}
	}
	eventsKey := "dedup-events"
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
	var pipelines, eventPipelines, singles atomic.Int32
	rdb.AddHook(countingHook{pipelines: &pipelines, eventPipelines: &eventPipelines, singles: &singles})
	var recs []StorageUsageRecord
	for i := 0; i < 5; i++ {
		r := StorageUsageRecord{OrgID: goldenOrg, DedupKey: "k" + string(rune('a'+i)), AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true)}
		if i%2 == 0 {
			r.Claim = testClaim()
		}
		recs = append(recs, r)
	}
	for _, r := range u.EmitStorageBatch(context.Background(), recs) {
		if r.Err != nil || !r.FirstBilled {
			t.Fatalf("result %+v", r)
		}
	}
	// One transaction carries every event; the ingest byte counter follows in
	// its own pipeline.
	if eventPipelines.Load() != 1 || singles.Load() != 0 {
		t.Fatalf("round trips: %d event pipelines, %d single commands; want one transaction", eventPipelines.Load(), singles.Load())
	}
	if p := pipelines.Load(); p != 2 {
		t.Fatalf("pipelines %d; want the transaction plus the counter flush", p)
	}
	if got := len(streamFields(t, rdb)); got != 5 {
		t.Fatalf("events %d", got)
	}
	// Five billed deduped records of 4000 stored bytes each, in the accept month.
	if got, err := rdb.Get(context.Background(), ObserveIngestKey(goldenOrg, goldenAt)).Result(); err != nil || got != "20000" {
		t.Fatalf("ingest counter %q, %v; want 20000", got, err)
	}
}

type countingHook struct{ pipelines, eventPipelines, singles *atomic.Int32 }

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
		if h.eventPipelines != nil {
			for _, c := range cmds {
				if c.Name() == "xadd" {
					h.eventPipelines.Add(1)
					break
				}
			}
		}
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

// TestBufferedEmitIngestionClaimedWritesClaimWithEvent: on the buffered
// worker (production), a claimed dev-path event is queued like EmitIngestion,
// written in submission order with EmitIngestion's fields, and its claim is
// set in the same transaction. Only XADDs count as written, and a later
// storage record for the same key is not first.
func TestBufferedEmitIngestionClaimedWritesClaimWithEvent(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	setTracingMode(t, rdb, goldenOrg, "storage")
	u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
	claim := testClaim()
	u.EmitIngestion(goldenOrg, 1, 3, 10_000, "trace-plain")
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-claimed", claim)
	u.Close()

	got := streamFields(t, rdb)
	if len(got) != 2 {
		t.Fatalf("events %d, want 2", len(got))
	}
	if got[0]["event_id"] != billingEventID("trace-plain") || got[1]["event_id"] != billingEventID("trace-claimed") {
		t.Fatalf("stream order %v", got)
	}
	plain, claimed := got[0], got[1]
	delete(plain, "timestamp")
	delete(claimed, "timestamp")
	delete(plain, "event_id")
	delete(claimed, "event_id")
	if !reflect.DeepEqual(plain, claimed) {
		t.Fatalf("claimed event %v, EmitIngestion %v", claimed, plain)
	}
	if mr.Exists(claim.key(goldenOrg, billingEventID("trace-plain"))) {
		t.Fatal("the unclaimed event wrote a claim")
	}
	key := claim.key(goldenOrg, billingEventID("trace-claimed"))
	if !mr.Exists(key) || mr.TTL(key) != claim.TTL {
		t.Fatalf("claim exists=%v ttl=%s, want ttl %s", mr.Exists(key), mr.TTL(key), claim.TTL)
	}
	if s := u.UsageSnapshot(); s.Written != 2 || s.Failed != 0 || s.Dropped != 0 {
		t.Fatalf("usage snapshot=%+v, want written=2 failed=0 dropped=0", s)
	}
	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{{OrgID: goldenOrg, DedupKey: "trace-claimed", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim}})
	if res[0].Err != nil || res[0].FirstBilled {
		t.Fatalf("a chunk after a buffered claimed event must not be first: %+v", res[0])
	}
}

// expireLocalBillingModes makes the next lookup read the shared Redis cache
// again, after a test changed an org's mode there.
func expireLocalBillingModes(u *UsageEmitter) {
	u.modeMu.Lock()
	defer u.modeMu.Unlock()
	for i := range u.modes {
		u.modes[i].at = time.Time{}
	}
}

// testClaim is the claim the collector writes (server.billedClaim).
func testClaim() *BilledClaim {
	return &BilledClaim{KeyPrefix: "traj:billed:v2:", TTL: 73 * time.Hour}
}

// TestEmitStorageBatchCountsBilledRecordsOnly: the org's monthly ingest byte
// counter grows by each billed record's amount, once. A duplicate claim (the
// same trace's later chunk, in the same or a later job), a zero-amount record
// and a refused write add nothing.
func TestEmitStorageBatchCountsBilledRecordsOnly(t *testing.T) {
	u, rdb, mr := newTestEmitter(t)
	ctx := context.Background()
	key := ObserveIngestKey(goldenOrg, goldenAt)
	counter := func() string {
		t.Helper()
		if !mr.Exists(key) {
			return ""
		}
		v, err := mr.Get(key)
		if err != nil {
			t.Fatal(err)
		}
		return v
	}
	rec := func(dedupKey string, claim *BilledClaim, props StorageUsageProperties) StorageUsageRecord {
		return StorageUsageRecord{OrgID: goldenOrg, DedupKey: dedupKey, AcceptedAt: goldenAt, Properties: props, Claim: claim}
	}
	deduped := goldenProps(BasisDedupedStorage, true) // amount 4000
	raw := goldenProps(BasisRaw, false)               // amount 10000
	zero := deduped
	zero.StoredBytes = 0

	res := u.EmitStorageBatch(ctx, []StorageUsageRecord{
		rec("trace-a", testClaim(), deduped),
		rec("trace-a", testClaim(), deduped), // same trace, same job: not first
		rec("trace-b", nil, raw),
		rec("trace-c", testClaim(), zero),
	})
	if !res[0].FirstBilled || res[1].FirstBilled || !res[2].FirstBilled {
		t.Fatalf("results %+v", res)
	}
	if amount := zero.Amount(); amount != 0 {
		t.Fatalf("zero record amount %d", amount)
	}
	if got := counter(); got != "14000" {
		t.Fatalf("counter %q after the first job; want 14000", got)
	}

	// A later job re-sending the claimed trace counts nothing.
	if res := u.EmitStorageBatch(ctx, []StorageUsageRecord{rec("trace-a", testClaim(), deduped)}); res[0].Err != nil || res[0].FirstBilled {
		t.Fatalf("later duplicate %+v", res[0])
	}
	if got := counter(); got != "14000" {
		t.Fatalf("counter %q after a duplicate; want 14000", got)
	}

	// A refused write counts nothing, even though its claim was set. The
	// stream already exists, and miniredis will not turn it into a string.
	mr.Del(usageStreamKey)
	refuseUsageXAdds(t, rdb, mr)
	if res := u.EmitStorageBatch(ctx, []StorageUsageRecord{rec("trace-d", testClaim(), deduped)}); res[0].Err == nil {
		t.Fatalf("refused write reported success: %+v", res[0])
	}
	if got := counter(); got != "14000" {
		t.Fatalf("counter %q after a refused write; want 14000", got)
	}
}

// TestEmitStorageBatchClaimFirstOnlyOnce: the first event for an event_id
// claims it; a later event for the same id (an export chunk of the same
// trace, in the same or a later job, or claimed by another pod at any time
// within the claim's TTL) is not first; another id is. Each claim is its own
// key with the claim's TTL, and a later claim does not extend it.
func TestEmitStorageBatchClaimFirstOnlyOnce(t *testing.T) {
	u, rdb, mr := newTestEmitter(t)
	claim := testClaim()
	rec := func(key string) StorageUsageRecord {
		return StorageUsageRecord{OrgID: goldenOrg, DedupKey: key, AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim}
	}
	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{rec("t1"), rec("t1"), rec("t2")})
	if !res[0].FirstBilled || res[1].FirstBilled || !res[2].FirstBilled {
		t.Fatalf("same job: %+v", res)
	}
	key := claim.key(goldenOrg, billingEventID("t1"))
	if ttl := mr.TTL(key); ttl != claim.TTL {
		t.Fatalf("claim key %s ttl %s, want %s", key, ttl, claim.TTL)
	}
	mr.FastForward(claim.TTL - time.Hour)
	if res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{rec("t1")}); res[0].FirstBilled {
		t.Fatal("a later job's duplicate within the TTL must not be first")
	}
	if ttl := mr.TTL(key); ttl != time.Hour {
		t.Fatalf("a duplicate must not extend the claim: ttl %s", ttl)
	}
	// Another pod's claim, whatever its clock, is the same key.
	if err := rdb.Set(context.Background(), claim.key(goldenOrg, billingEventID("t3")), "1", time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
	if res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{rec("t3")}); res[0].FirstBilled {
		t.Fatal("an id another pod claimed must not be first")
	}
	for _, k := range mr.Keys() {
		if strings.HasPrefix(k, claim.KeyPrefix) && mr.Type(k) != "string" {
			t.Fatalf("claim %s is a %s, want one string key per event", k, mr.Type(k))
		}
	}
	if got := len(streamFields(t, rdb)); got != 5 {
		t.Fatalf("every event is still written: %d", got)
	}
}

// TestEmitStorageBatchZeroAmountClaimNotFirst: a zero-amount record writes
// nothing, so it cannot claim its event_id: with a claim it is not first
// (its items are recorded as unbilled); without one it is.
func TestEmitStorageBatchZeroAmountClaimNotFirst(t *testing.T) {
	u, rdb, _ := newTestEmitter(t)
	zero := goldenProps(BasisRawShadow, false)
	zero.RawBytes = 0
	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{
		{OrgID: goldenOrg, DedupKey: "z1", AcceptedAt: goldenAt, Properties: zero, Claim: testClaim()},
		{OrgID: goldenOrg, DedupKey: "", AcceptedAt: goldenAt, Properties: zero},
	})
	if res[0].Err != nil || res[0].FirstBilled {
		t.Fatalf("zero amount with a claim: %+v", res[0])
	}
	if res[1].Err != nil || !res[1].FirstBilled {
		t.Fatalf("zero amount without a claim: %+v", res[1])
	}
	if got := len(streamFields(t, rdb)); got != 0 {
		t.Fatalf("a zero amount writes nothing: %d events", got)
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
	claim := testClaim()
	for _, mode := range []string{"storage", "events"} {
		mr.FlushAll()
		setTracingMode(t, rdb, goldenOrg, mode)
		expireLocalBillingModes(u)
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
		claimed := mr.Exists(claim.key(goldenOrg, billingEventID("trace-y")))
		if claimed != (mode == "storage") {
			t.Fatalf("%s: claimed=%v", mode, claimed)
		}
		if claimed && mr.TTL(claim.key(goldenOrg, billingEventID("trace-y"))) != claim.TTL {
			t.Fatalf("%s: dev-path claim has no TTL", mode)
		}
	}
	// A storage chunk after a claimed dev-path event of the same trace is
	// not first.
	mr.FlushAll()
	setTracingMode(t, rdb, goldenOrg, "storage")
	expireLocalBillingModes(u)
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-z", claim)
	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{{OrgID: goldenOrg, DedupKey: "trace-z", AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim}})
	if res[0].Err != nil || res[0].FirstBilled {
		t.Fatalf("a chunk after a claimed dev-path event must not be first: %+v", res[0])
	}
}

// ingestCounterNow returns the org's monthly ingest byte counter for the
// current month, and whether its key exists.
func ingestCounterNow(t *testing.T, mr *miniredis.Miniredis, orgID string) (string, bool) {
	t.Helper()
	key := ObserveIngestKey(orgID, time.Now().UTC())
	if !mr.Exists(key) {
		return "", false
	}
	v, err := mr.Get(key)
	if err != nil {
		t.Fatal(err)
	}
	return v, true
}

// countedByAnotherPod leaves the claim of an event that another pod wrote, and
// the marker of its bytes, which that pod counted this month.
func countedByAnotherPod(t *testing.T, rdb *redis.Client, claim *BilledClaim, orgID, dedupKey string) {
	t.Helper()
	ctx := context.Background()
	claimKey := claim.key(orgID, billingEventID(dedupKey))
	counterKey := ObserveIngestKey(orgID, time.Now())
	if err := rdb.Set(ctx, claimKey, counterKey, time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
	if err := rdb.Set(ctx, ingestSlotKey(counterKey, "counted:"+claimKey), "another-pod", time.Hour).Err(); err != nil {
		t.Fatal(err)
	}
}

// TestEmitIngestionClaimedCountsIngestBytesOnce: a claimed dev-path event
// whose claim is first and whose XADD returned its entry id adds its payload
// bytes to the org's monthly ingest byte counter once, on the key
// EmitIngestion uses, with or without the buffered worker.
func TestEmitIngestionClaimedCountsIngestBytesOnce(t *testing.T) {
	claim := testClaim()
	t.Run("unbuffered", func(t *testing.T) {
		u, rdb, mr := newTestEmitter(t)
		setTracingMode(t, rdb, goldenOrg, "storage")
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-c1", claim)
		if v, ok := ingestCounterNow(t, mr, goldenOrg); !ok || v != "10000" {
			t.Fatalf("counter %q (exists %v), want 10000", v, ok)
		}
		// dev's EmitIngestion adds to the same key.
		u.EmitIngestion(goldenOrg, 1, 3, 2_000, "trace-plain")
		if v, _ := ingestCounterNow(t, mr, goldenOrg); v != "12000" {
			t.Fatalf("after EmitIngestion: counter %q, want 12000", v)
		}
	})
	t.Run("buffered", func(t *testing.T) {
		mr := miniredis.RunT(t)
		rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
		t.Cleanup(func() { _ = rdb.Close() })
		setTracingMode(t, rdb, goldenOrg, "storage")
		u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-c2", claim)
		u.Close()
		if v, ok := ingestCounterNow(t, mr, goldenOrg); !ok || v != "10000" {
			t.Fatalf("counter %q (exists %v), want 10000", v, ok)
		}
		if got := streamFields(t, rdb); len(got) != 1 || got[0]["event_id"] != billingEventID("trace-c2") {
			t.Fatalf("stream %v, want the one claimed event", got)
		}
	})
}

// TestEmitIngestionClaimedDuplicateClaimNotCounted: a claimed dev-path event
// whose claim is already held (by an earlier event, in the same worker batch
// or not, or by another pod) is a duplicate the consumer drops, so it adds
// nothing to the ingest byte counter, with or without the buffered worker.
func TestEmitIngestionClaimedDuplicateClaimNotCounted(t *testing.T) {
	claim := testClaim()
	t.Run("unbuffered", func(t *testing.T) {
		u, rdb, mr := newTestEmitter(t)
		setTracingMode(t, rdb, goldenOrg, "storage")
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-dup", claim)
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-dup", claim)
		if v, _ := ingestCounterNow(t, mr, goldenOrg); v != "10000" {
			t.Fatalf("counter %q, want 10000: the duplicate claim must not count", v)
		}
		if got := len(streamFields(t, rdb)); got != 2 {
			t.Fatalf("events %d, want both written", got)
		}
		// Another pod's event on a fresh org: nothing counted at all.
		const otherOrg = "00000000-0000-4000-8000-0000000000b1"
		setTracingMode(t, rdb, otherOrg, "storage")
		countedByAnotherPod(t, rdb, claim, otherOrg, "trace-other-pod")
		u.EmitIngestionClaimed(otherOrg, 1, 3, 10_000, "trace-other-pod", claim)
		if v, ok := ingestCounterNow(t, mr, otherOrg); ok {
			t.Fatalf("a claim held by another pod counted %q bytes", v)
		}
	})
	t.Run("buffered", func(t *testing.T) {
		var logs bytes.Buffer
		u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
		// The worker is inside its first entry, so both join one batch and
		// one MULTI/EXEC.
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-dup", claim)
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-dup", claim)
		close(release)
		u.Close()
		if v, _ := ingestCounterNow(t, mr, goldenOrg); v != "10000" {
			t.Fatalf("counter %q, want 10000: the duplicate claim must not count", v)
		}
		if got := len(streamFields(t, rdb)); got != 2 {
			t.Fatalf("events %d, want both written", got)
		}
		if s := u.UsageSnapshot(); s.Written != 2 || s.Failed != 0 {
			t.Fatalf("usage snapshot=%+v, want written=2 failed=0", s)
		}
		// After Close a claimed event is written by its caller: a third
		// duplicate counts nothing, a first claim counts once.
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-dup", claim)
		if v, _ := ingestCounterNow(t, mr, goldenOrg); v != "10000" {
			t.Fatalf("inline duplicate: counter %q, want 10000", v)
		}
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-late", claim)
		if v, _ := ingestCounterNow(t, mr, goldenOrg); v != "20000" {
			t.Fatalf("inline first claim: counter %q, want 20000", v)
		}
		if s := u.UsageSnapshot(); s.ClaimedInlineAttempted != 2 || s.ClaimedInlineWritten != 2 {
			t.Fatalf("usage snapshot=%+v, want two inline writes", s)
		}
	})
}

// TestEmitIngestionClaimedRefusedWriteNotCounted: MULTI/EXEC does not roll
// back, so a claim can be set while its XADD fails. Such an event was not
// written: it adds nothing to the ingest byte counter (and is a claimed
// loss), with or without the buffered worker. An unclaimed event that was not
// written counts nothing either.
func TestEmitIngestionClaimedRefusedWriteNotCounted(t *testing.T) {
	claim := testClaim()
	t.Run("unbuffered", func(t *testing.T) {
		u, rdb, mr := newTestEmitter(t)
		setTracingMode(t, rdb, goldenOrg, "storage")
		refuseUsageXAdds(t, rdb, mr)
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-refused", claim)
		if !mr.Exists(claim.key(goldenOrg, billingEventID("trace-refused"))) {
			t.Fatal("fixture: the claim must be set in the same transaction as the refused XADD")
		}
		if v, ok := ingestCounterNow(t, mr, goldenOrg); ok {
			t.Fatalf("a refused claimed write counted %q bytes", v)
		}
		if s := u.UsageSnapshot(); s.ClaimedFailedUnbuffered != 1 {
			t.Fatalf("usage snapshot=%+v, want claimed_failed_unbuffered=1", s)
		}
		u.EmitIngestion(goldenOrg, 1, 3, 2_000, "trace-unclaimed")
		if v, ok := ingestCounterNow(t, mr, goldenOrg); ok {
			t.Fatalf("a refused unclaimed write counted %q bytes", v)
		}
	})
	t.Run("buffered", func(t *testing.T) {
		mr := miniredis.RunT(t)
		rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
		t.Cleanup(func() { _ = rdb.Close() })
		setTracingMode(t, rdb, goldenOrg, "storage")
		u := NewBufferedUsageEmitter(rdb, nil, slog.Default(), 0)
		refuseUsageXAdds(t, rdb, mr)
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-refused", claim)
		u.Close()
		if !mr.Exists(claim.key(goldenOrg, billingEventID("trace-refused"))) {
			t.Fatal("fixture: the claim must be set in the same transaction as the refused XADD")
		}
		if v, ok := ingestCounterNow(t, mr, goldenOrg); ok {
			t.Fatalf("a refused claimed write counted %q bytes", v)
		}
		if s := u.UsageSnapshot(); s.Failed != 1 || s.Written != 0 || s.ClaimedFailedBatch+s.ClaimedFailedInline+s.ClaimedFailedClose != 1 {
			t.Fatalf("usage snapshot=%+v, want one claimed failure and nothing written", s)
		}
		// After Close the caller writes it: still refused, still not counted.
		u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-refused-late", claim)
		if v, ok := ingestCounterNow(t, mr, goldenOrg); ok {
			t.Fatalf("a refused inline claimed write counted %q bytes", v)
		}
	})
}

// TestBufferedClaimedEventQueuedAtCloseDeadlineCountsOnce: a claimed event
// still queued when the close deadline cancelled the worker is written in
// the final transaction and, its claim being first, counts its bytes once.
// The unclaimed event queued with it is dropped as on dev, its bytes with it.
func TestBufferedClaimedEventQueuedAtCloseDeadlineCountsOnce(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	// Fill the held batch, so the next entries stay queued after it.
	for i := 1; i < usageBatchSize; i++ {
		u.submit(func() map[string]any { return nil })
	}
	claim := testClaim()
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-queued", claim)
	u.EmitIngestion(goldenOrg, 1, 3, 2_000, "trace-plain")

	// The close deadline fired while the worker was still busy.
	u.worker.cancel()
	close(release)
	u.Close()

	assertClaimedWritten(t, rdb, mr, claim, "trace-queued")
	if s := u.UsageSnapshot(); s.Dropped != 1 || s.ClaimedInlineAttempted != 1 || s.ClaimedInlineWritten != 1 || s.ClaimedFailedClose != 0 {
		t.Fatalf("after the deadline: %+v", s)
	}
	if v, ok := ingestCounterNow(t, mr, goldenOrg); !ok || v != "10000" {
		t.Fatalf("counter %q (exists %v), want 10000 from the claimed event only", v, ok)
	}
}

// TestBufferedClaimedBatchStartedBeforeCloseDeadlineCountsBytes: a batch
// holding a claimed event that started just before the close deadline is
// written under its own fresh deadline, and its byte counters (the claimed
// event's and an unclaimed one's in the same batch) are flushed under that
// deadline too, not under the cancelled worker context.
func TestBufferedClaimedBatchStartedBeforeCloseDeadlineCountsBytes(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	claim := testClaim()
	// The worker is inside its first entry, so both join that batch.
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-in-batch", claim)
	u.EmitIngestion(goldenOrg, 1, 3, 2_000, "trace-plain")

	// The close deadline fires after the batch started, before its write.
	u.worker.cancel()
	close(release)
	u.Close()

	if got := len(streamFields(t, rdb)); got != 2 {
		t.Fatalf("events %d, want both written", got)
	}
	if s := u.UsageSnapshot(); s.Dropped != 0 || s.Written != 2 || s.Failed != 0 {
		t.Fatalf("after the deadline: %+v", s)
	}
	if v, ok := ingestCounterNow(t, mr, goldenOrg); !ok || v != "12000" {
		t.Fatalf("counter %q (exists %v), want 12000", v, ok)
	}
}

// TestBufferedUnclaimedCountsBesideDuplicateClaim: in a worker batch that
// holds a duplicate claimed event, the duplicate adds nothing while an
// unclaimed event in the same batch still counts its bytes, as on dev.
func TestBufferedUnclaimedCountsBesideDuplicateClaim(t *testing.T) {
	var logs bytes.Buffer
	u, rdb, mr, release := blockedBufferedEmitter(t, &logs)
	claim := testClaim()
	// Another pod already wrote and counted the event.
	countedByAnotherPod(t, rdb, claim, goldenOrg, "trace-dup")
	// The worker is inside its first entry, so both join that batch.
	u.EmitIngestionClaimed(goldenOrg, 1, 3, 10_000, "trace-dup", claim)
	u.EmitIngestion(goldenOrg, 1, 3, 2_000, "trace-plain")
	close(release)
	u.Close()

	if got := len(streamFields(t, rdb)); got != 2 {
		t.Fatalf("events %d, want both written", got)
	}
	if v, ok := ingestCounterNow(t, mr, goldenOrg); !ok || v != "2000" {
		t.Fatalf("counter %q (exists %v), want 2000 from the unclaimed event only", v, ok)
	}
}

// TestBilledClaimsIsolatedByOrg verifies that two organisations using the same
// dedup key receive independent Redis claims and neither organisation's claim
// marks the other's event as a duplicate.
func TestBilledClaimsIsolatedByOrg(t *testing.T) {
	u, _, mr := newTestEmitter(t)
	const (
		orgA = "00000000-0000-4000-8000-0000000000a1"
		orgB = "00000000-0000-4000-8000-0000000000b2"
	)
	claim := testClaim()
	sharedKey := "shared-trace-id"
	res := u.EmitStorageBatch(context.Background(), []StorageUsageRecord{
		{OrgID: orgA, DedupKey: sharedKey, AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim},
		{OrgID: orgB, DedupKey: sharedKey, AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim},
		{OrgID: orgA, DedupKey: sharedKey, AcceptedAt: goldenAt, Properties: goldenProps(BasisDedupedStorage, true), Claim: claim},
	})
	if len(res) != 3 || res[0].Err != nil || res[1].Err != nil || res[2].Err != nil {
		t.Fatalf("unexpected errors: %+v", res)
	}
	if !res[0].FirstBilled || !res[1].FirstBilled || res[2].FirstBilled {
		t.Fatalf("want orgA=first, orgB=first, orgA-dup=not-first; got %+v", res)
	}
	id := billingEventID(sharedKey)
	keyA, keyB := claim.key(orgA, id), claim.key(orgB, id)
	if keyA == keyB {
		t.Fatalf("claim keys must differ by org: %q", keyA)
	}
	if !mr.Exists(keyA) || !mr.Exists(keyB) {
		t.Fatalf("both org claims must exist: orgA=%v orgB=%v", mr.Exists(keyA), mr.Exists(keyB))
	}
}
