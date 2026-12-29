package redisstate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strconv"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	testBatchOrg   = "org-a"
	testOtherOrg   = "org-b"
	testBatchOwner = "replica-a"
	testBatchLease = 10 * time.Second
	testBatchTTL   = time.Hour
)

// batchStoreTestRedis connects to the test Redis: each connect is a client
// of its own, as each replica of a cluster has. Every key is under prefix,
// and is removed after the test.
func batchStoreTestRedis(t *testing.T) (connect func() *Client, prefix string) {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("skipping: TEST_REDIS_ADDR is not set")
	}
	db := 0
	if v := os.Getenv("TEST_REDIS_DB"); v != "" {
		var err error
		if db, err = strconv.Atoi(v); err != nil || db < 0 {
			t.Fatalf("TEST_REDIS_DB=%q is not a database number", v)
		}
	}
	dial := func() *Client {
		client, err := NewClient(Config{Address: addr, DB: db, Timeout: time.Second})
		if err != nil {
			t.Skipf("skipping: Redis not available at %s: %v", addr, err)
		}
		return client
	}
	prefix = fmt.Sprintf("test:batch:%s:%d:", t.Name(), time.Now().UnixNano())
	admin := dial()
	var clients []*Client
	t.Cleanup(func() {
		ctx := context.Background()
		iter := admin.Redis().Scan(ctx, 0, prefix+"*", 100).Iterator()
		for iter.Next(ctx) {
			admin.Redis().Del(ctx, iter.Val())
		}
		admin.Close()
		for _, client := range clients {
			client.Close()
		}
	})
	return func() *Client {
		client := dial()
		clients = append(clients, client)
		return client
	}, prefix
}

// newTestBatchStore is a store under prefix on a client of its own, and
// that client.
func newTestBatchStore(t *testing.T) (*BatchStore, *Client, string) {
	t.Helper()
	connect, prefix := batchStoreTestRedis(t)
	client := connect()
	return NewBatchStore(client, prefix), client, prefix
}

// testBatchRecord is a stored record of id for orgID with status, code and
// completed items.
func testBatchRecord(id, orgID, status, code string, completed int) []byte {
	return []byte(fmt.Sprintf(`{"batch_id":%q,"status":%q,"error_code":%q,"org_id":%q,"total":3,"counts":{"completed":%d,"failed":0,"cancelled":0}}`, id, status, code, orgID, completed))
}

// testBatchWrite is the owner's write of id with status and completed items.
func testBatchWrite(id, status string, completed int, final bool, results map[int][]byte) batch.Write {
	return batch.Write{
		ID:      id,
		OrgID:   testBatchOrg,
		Owner:   testBatchOwner,
		Status:  status,
		Record:  testBatchRecord(id, testBatchOrg, status, "", completed),
		Lost:    testBatchRecord(id, testBatchOrg, "failed", batch.OwnerLost, completed),
		Results: results,
		Final:   final,
		TTL:     testBatchTTL,
	}
}

// createTestBatch creates a processing batch id of orgID, leased by the
// test owner.
func createTestBatch(t *testing.T, store *BatchStore, id, orgID string) {
	t.Helper()
	if err := store.Create(context.Background(), id, orgID, testBatchOwner, testBatchRecord(id, orgID, "processing", "", 0), testBatchLease, testBatchTTL); err != nil {
		t.Fatalf("create %s: %v", id, err)
	}
}

func dropKey(t *testing.T, client *Client, key string) {
	t.Helper()
	if err := client.Redis().Del(context.Background(), key).Err(); err != nil {
		t.Fatalf("removing %s: %v", key, err)
	}
}

func storedRecord(t *testing.T, client *Client, key string) []byte {
	t.Helper()
	raw, err := client.Redis().Get(context.Background(), key).Bytes()
	if err != nil {
		t.Fatalf("reading %s: %v", key, err)
	}
	return raw
}

func keyCount(t *testing.T, client *Client, keys ...string) int64 {
	t.Helper()
	n, err := client.Redis().Exists(context.Background(), keys...).Result()
	if err != nil {
		t.Fatal(err)
	}
	return n
}

// While the owner holds the lease, a write stores its record and results
// and leaves the lease and a cancel request; its final write ends both.
func TestBatchStoreSaveWhileTheLeaseIsHeldStoresTheOwnersRecord(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	createTestBatch(t, store, "batch-held", testBatchOrg)
	if err := store.RequestCancel(ctx, "batch-held", testBatchTTL); err != nil {
		t.Fatal(err)
	}

	progress := testBatchWrite("batch-held", "processing", 1, false, map[int][]byte{0: []byte(`{"status":"success"}`)})
	if kept, err := store.Save(ctx, progress); err != nil || !kept {
		t.Fatalf("a progress write under the lease = %v, %v; want kept", kept, err)
	}
	if got := storedRecord(t, client, prefix+"batch-held"); !bytes.Equal(got, progress.Record) {
		t.Fatalf("stored record %s, want %s", got, progress.Record)
	}
	if n := keyCount(t, client, prefix+"batch-held:lease", prefix+"batch-held:cancel"); n != 2 {
		t.Fatalf("a progress write left %d of the lease and the cancel request, want both", n)
	}

	final := testBatchWrite("batch-held", "completed", 3, true, nil)
	if kept, err := store.Save(ctx, final); err != nil || !kept {
		t.Fatalf("the final write under the lease = %v, %v; want kept", kept, err)
	}
	if got := storedRecord(t, client, prefix+"batch-held"); !bytes.Equal(got, final.Record) {
		t.Fatalf("stored record %s, want %s", got, final.Record)
	}
	if n := keyCount(t, client, prefix+"batch-held:lease", prefix+"batch-held:cancel"); n != 0 {
		t.Fatalf("the final write left %d of the lease and the cancel request, want none", n)
	}
	if got, err := client.Redis().HGet(ctx, prefix+"batch-held:results", "0").Result(); err != nil || got != `{"status":"success"}` {
		t.Fatalf("stored result 0 = %q, %v", got, err)
	}
}

// Once the owner's lease is gone, its write of a batch every replica reads
// as lost stores the batch as failed with owner_lost, with the write's
// counts and results: a late completion never replaces that outcome.
func TestBatchStoreSaveAfterTheLeaseIsGoneStoresAProcessingBatchAsLost(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	createTestBatch(t, store, "batch-lost", testBatchOrg)
	dropKey(t, client, prefix+"batch-lost:lease")

	late := testBatchWrite("batch-lost", "completed", 3, true, map[int][]byte{2: []byte(`{"status":"success"}`)})
	kept, err := store.Save(ctx, late)
	if err != nil || kept {
		t.Fatalf("a late final write = %v, %v; want not kept", kept, err)
	}
	if got := storedRecord(t, client, prefix+"batch-lost"); !bytes.Equal(got, late.Lost) {
		t.Fatalf("stored record %s, want the lost one %s", got, late.Lost)
	}
	if got, err := client.Redis().HGet(ctx, prefix+"batch-lost:results", "2").Result(); err != nil || got != `{"status":"success"}` {
		t.Fatalf("stored result 2 = %q, %v; want the late result", got, err)
	}
	if kept, err := store.Save(ctx, late); err != nil || kept {
		t.Fatalf("the late write again = %v, %v; want not kept", kept, err)
	}
	if got := storedRecord(t, client, prefix+"batch-lost"); !bytes.Equal(got, late.Lost) {
		t.Fatalf("stored record after the write again %s, want the lost one", got)
	}
}

// Once the owner's lease is gone, an outcome stored while it was held
// stands: a write with that status still updates its counts (a final write
// tried again after its answer was lost stays completed), and a write with
// another status changes nothing of the record.
func TestBatchStoreSaveAfterTheLeaseIsGoneKeepsAnOutcomeStoredUnderIt(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	createTestBatch(t, store, "batch-done", testBatchOrg)
	cancelled := testBatchWrite("batch-done", "cancelled", 1, false, nil)
	if kept, err := store.Save(ctx, cancelled); err != nil || !kept {
		t.Fatalf("the cancel write under the lease = %v, %v; want kept", kept, err)
	}
	dropKey(t, client, prefix+"batch-done:lease")

	again := testBatchWrite("batch-done", "cancelled", 2, true, nil)
	if kept, err := store.Save(ctx, again); err != nil || !kept {
		t.Fatalf("a final write with the stored status = %v, %v; want kept", kept, err)
	}
	if got := storedRecord(t, client, prefix+"batch-done"); !bytes.Equal(got, again.Record) {
		t.Fatalf("stored record %s, want %s", got, again.Record)
	}
	other := testBatchWrite("batch-done", "completed", 3, true, nil)
	if kept, err := store.Save(ctx, other); err != nil || kept {
		t.Fatalf("a final write with another status = %v, %v; want not kept", kept, err)
	}
	if got := storedRecord(t, client, prefix+"batch-done"); !bytes.Equal(got, again.Record) {
		t.Fatalf("stored record %s, want it unchanged %s", got, again.Record)
	}

	createTestBatch(t, store, "batch-retried", testBatchOrg)
	completed := testBatchWrite("batch-retried", "completed", 3, true, nil)
	for try := 1; try <= 2; try++ {
		if kept, err := store.Save(ctx, completed); err != nil || !kept {
			t.Fatalf("final write %d = %v, %v; want kept", try, kept, err)
		}
	}
	if got := storedRecord(t, client, prefix+"batch-retried"); !bytes.Equal(got, completed.Record) {
		t.Fatalf("stored record %s, want %s", got, completed.Record)
	}
}

// A write of a batch that has expired stores nothing.
func TestBatchStoreSaveLeavesAnExpiredBatchAlone(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	late := testBatchWrite("batch-expired", "completed", 3, true, map[int][]byte{0: []byte(`{"status":"success"}`)})
	if kept, err := store.Save(context.Background(), late); err != nil || kept {
		t.Fatalf("a write of an expired batch = %v, %v; want not kept", kept, err)
	}
	if n := keyCount(t, client, prefix+"batch-expired", prefix+"batch-expired:results"); n != 0 {
		t.Fatalf("a write of an expired batch stored %d keys, want none", n)
	}
}

// Renewing holds the lease while it exists and reports a cancel request; a
// lease that is gone stays gone.
func TestBatchStoreRenewNeverBringsBackAnExpiredLease(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	createTestBatch(t, store, "batch-renew", testBatchOrg)
	if err := store.RequestCancel(ctx, "batch-renew", testBatchTTL); err != nil {
		t.Fatal(err)
	}
	if held, cancel, err := store.Renew(ctx, "batch-renew", testBatchOrg, testBatchOwner, testBatchLease, testBatchTTL); err != nil || !held || !cancel {
		t.Fatalf("renew = held %v, cancel %v, %v; want held with a cancel request", held, cancel, err)
	}
	dropKey(t, client, prefix+"batch-renew:lease")
	if held, _, err := store.Renew(ctx, "batch-renew", testBatchOrg, testBatchOwner, testBatchLease, testBatchTTL); err != nil || held {
		t.Fatalf("renew of a lease that is gone = held %v, %v; want not held", held, err)
	}
	if n := keyCount(t, client, prefix+"batch-renew:lease"); n != 0 {
		t.Fatal("renewing brought back a lease that was gone")
	}
}

// List reads one org's batches and ListAll every org's, each record with
// whether its lease is held; a batch whose record has expired leaves both.
func TestBatchStoreListsAnOrgsBatchesOrEveryOrgsAndForgetsExpiredOnes(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	createTestBatch(t, store, "batch-a", testBatchOrg)
	createTestBatch(t, store, "batch-b", testOtherOrg)
	dropKey(t, client, prefix+"batch-b:lease")

	held := func(stored []batch.StoredBatch) map[string]bool {
		out := map[string]bool{}
		for _, s := range stored {
			var rec struct {
				ID string `json:"batch_id"`
			}
			if err := json.Unmarshal(s.Record, &rec); err != nil {
				t.Fatal(err)
			}
			out[rec.ID] = s.LeaseHeld
		}
		return out
	}
	if got, err := store.List(ctx, testBatchOrg); err != nil || fmt.Sprint(held(got)) != "map[batch-a:true]" {
		t.Fatalf("the org's listing = %v, %v; want batch-a with its lease", held(got), err)
	}
	if got, err := store.ListAll(ctx); err != nil || fmt.Sprint(held(got)) != "map[batch-a:true batch-b:false]" {
		t.Fatalf("the listing of every org = %v, %v; want batch-a leased and batch-b not", held(got), err)
	}

	dropKey(t, client, prefix+"batch-a")
	if got, err := store.List(ctx, testBatchOrg); err != nil || len(got) != 0 {
		t.Fatalf("the org's listing after its batch expired = %v, %v; want nothing", held(got), err)
	}
	if got, err := store.ListAll(ctx); err != nil || fmt.Sprint(held(got)) != "map[batch-b:false]" {
		t.Fatalf("the listing of every org after a batch expired = %v, %v; want batch-b", held(got), err)
	}
	for _, set := range []string{prefix + "org:" + testBatchOrg, prefix + "all"} {
		if in, err := client.Redis().SIsMember(ctx, set, "batch-a").Result(); err != nil || in {
			t.Errorf("%s still holds the expired batch: %v, %v", set, in, err)
		}
	}
}

// Looking up batches that do not exist is an answer, not a Redis failure: it
// never opens the circuit the gateway's other Redis state shares.
func TestBatchStoreLookupsOfMissingBatchesKeepTheCircuitClosed(t *testing.T) {
	store, client, _ := newTestBatchStore(t)
	for i := 0; i < 5; i++ {
		if _, found, err := store.Load(context.Background(), fmt.Sprintf("batch-missing-%d", i)); err != nil || found {
			t.Fatalf("load of a missing batch = %v, %v; want not found, nil", found, err)
		}
	}
	if !client.Available() {
		t.Fatal("lookups of missing batches opened the Redis circuit")
	}
}

// Without Redis every read and write is an error, and a lookup never
// answers not found.
func TestBatchStoreAnswersAnErrorWithoutRedis(t *testing.T) {
	store, client, _ := newTestBatchStore(t)
	client.Close()
	ctx := context.Background()
	if err := store.Create(ctx, "batch-x", testBatchOrg, testBatchOwner, testBatchRecord("batch-x", testBatchOrg, "processing", "", 0), testBatchLease, testBatchTTL); err == nil {
		t.Error("create without Redis succeeded")
	}
	if _, found, err := store.Load(ctx, "batch-x"); err == nil || found {
		t.Errorf("load without Redis = found %v, %v; want an error", found, err)
	}
	if _, err := store.List(ctx, testBatchOrg); err == nil {
		t.Error("the org's listing without Redis succeeded")
	}
	if _, err := store.ListAll(ctx); err == nil {
		t.Error("the listing of every org without Redis succeeded")
	}
	if err := store.RequestCancel(ctx, "batch-x", testBatchTTL); err == nil {
		t.Error("a cancel request without Redis succeeded")
	}
}

// A finished batch keeps its record, results and listing entries for the
// retention after its final write, and holds no lease.
func TestBatchStoreKeepsAFinishedBatchForTheRetentionWithoutALease(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	createTestBatch(t, store, "batch-kept", testBatchOrg)
	if kept, err := store.Save(ctx, testBatchWrite("batch-kept", "completed", 3, true, map[int][]byte{0: []byte(`{}`)})); err != nil || !kept {
		t.Fatalf("final write = %v, %v", kept, err)
	}
	for _, key := range []string{prefix + "batch-kept", prefix + "batch-kept:results", prefix + "org:" + testBatchOrg, prefix + "all"} {
		if ttl, err := client.Redis().PTTL(ctx, key).Result(); err != nil || ttl <= 59*time.Minute || ttl > time.Hour {
			t.Errorf("%s is kept %v, %v; want the 1 h retention", key, ttl, err)
		}
	}
	if n := keyCount(t, client, prefix+"batch-kept:lease", prefix+"batch-kept:cancel"); n != 0 {
		t.Fatalf("a finished batch keeps %d of its lease and cancel keys, want none", n)
	}
}

// The retention is a setting, so batches with different ones share the two
// listing sets, also when a replica of an earlier version runs next to this
// one. A write with a shorter time never takes an older batch off a listing.
func TestBatchStoreAShorterRetentionKeepsOlderBatchesListed(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	const long, short = 72 * time.Hour, time.Minute
	sets := []string{prefix + "org:" + testBatchOrg, prefix + "all"}
	setsAreKept := func(after string, min, max time.Duration) {
		t.Helper()
		for _, key := range sets {
			if ttl, err := client.Redis().PTTL(ctx, key).Result(); err != nil || ttl <= min || ttl > max {
				t.Errorf("after %s %s is kept %v, %v; want more than %v and at most %v", after, key, ttl, err, min, max)
			}
		}
	}
	create := func(id string, ttl time.Duration) {
		t.Helper()
		if err := store.Create(ctx, id, testBatchOrg, testBatchOwner, testBatchRecord(id, testBatchOrg, "processing", "", 0), testBatchLease, ttl); err != nil {
			t.Fatal(err)
		}
	}

	create("batch-short-first", short)
	setsAreKept("a first batch kept a minute", 0, short)
	create("batch-long", long)
	setsAreKept("a batch kept 72 h", 71*time.Hour, long)
	create("batch-short", short)
	setsAreKept("a new batch kept a minute", 71*time.Hour, long)
	if _, _, err := store.Renew(ctx, "batch-short", testBatchOrg, testBatchOwner, testBatchLease, short); err != nil {
		t.Fatal(err)
	}
	setsAreKept("a renewal of it", 71*time.Hour, long)
	w := testBatchWrite("batch-short", "completed", 3, true, nil)
	w.TTL = short
	if kept, err := store.Save(ctx, w); err != nil || !kept {
		t.Fatalf("final write = %v, %v", kept, err)
	}
	setsAreKept("its final write", 71*time.Hour, long)
	if ttl, err := client.Redis().PTTL(ctx, prefix+"batch-short").Result(); err != nil || ttl > short {
		t.Errorf("the batch itself is kept %v, %v; want at most a minute", ttl, err)
	}

	// The other two writes lengthen the time as well.
	for _, write := range []struct {
		name string
		do   func() error
	}{
		{"a renewal with 72 h", func() error {
			_, _, err := store.Renew(ctx, "batch-long", testBatchOrg, testBatchOwner, testBatchLease, long)
			return err
		}},
		{"a final write with 72 h", func() error {
			w := testBatchWrite("batch-long", "completed", 3, true, nil)
			w.TTL = long
			_, err := store.Save(ctx, w)
			return err
		}},
	} {
		for _, key := range sets {
			if err := client.Redis().PExpire(ctx, key, short).Err(); err != nil {
				t.Fatal(err)
			}
		}
		if err := write.do(); err != nil {
			t.Fatalf("%s: %v", write.name, err)
		}
		setsAreKept(write.name, 71*time.Hour, long)
	}
}

// A final write carries every result of a large batch.
func TestBatchStoreFinalWriteTakesThousandsOfResults(t *testing.T) {
	store, client, prefix := newTestBatchStore(t)
	ctx := context.Background()
	createTestBatch(t, store, "batch-large", testBatchOrg)
	results := make(map[int][]byte, 10000)
	for i := 0; i < 10000; i++ {
		results[i] = []byte(`{"status":"success"}`)
	}
	if kept, err := store.Save(ctx, testBatchWrite("batch-large", "completed", 10000, true, results)); err != nil || !kept {
		t.Fatalf("final write of 10000 results = %v, %v", kept, err)
	}
	if n, err := client.Redis().HLen(ctx, prefix+"batch-large:results").Result(); err != nil || n != 10000 {
		t.Fatalf("stored %d results, %v; want 10000", n, err)
	}
}

// Oversized batch records are refused before any Redis call, and transport
// failures on the state stores' own breaker leave the main circuit breaker
// closed.
func TestBatchStoreRefusesOversizedPayloadWithoutTouchingMainBreaker(t *testing.T) {
	rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1"})
	mainClient := &Client{rdb: rdb, breaker: newCircuitBreaker(3, time.Minute)}
	t.Cleanup(func() { _ = mainClient.Close() })

	stateClient := mainClient.WithOwnBreaker()
	store := NewBatchStoreWithMaxCallBytes(stateClient, "test:batch:", 512)
	ctx := context.Background()

	oversized := bytes.Repeat([]byte("a"), 600)
	if err := store.Create(ctx, "batch-big", testBatchOrg, testBatchOwner, oversized, testBatchLease, testBatchTTL); !errors.Is(err, ErrBatchPayloadTooLarge) {
		t.Fatalf("Create with oversized record = %v, want ErrBatchPayloadTooLarge", err)
	}

	bigRecordWrite := testBatchWrite("batch-big", "completed", 1, true, nil)
	bigRecordWrite.Record = oversized
	if kept, err := store.Save(ctx, bigRecordWrite); kept || !errors.Is(err, ErrBatchPayloadTooLarge) {
		t.Fatalf("Save with oversized record = %v, %v; want false, ErrBatchPayloadTooLarge", kept, err)
	}

	if !stateClient.Available() {
		t.Fatal("payload-size refusals opened the state breaker")
	}
	if !mainClient.Available() {
		t.Fatal("payload-size refusals opened the main breaker")
	}

	for i := 0; i < 3; i++ {
		_ = stateClient.Do(func(redis.UniversalClient) error { return context.DeadlineExceeded })
	}
	if stateClient.Available() {
		t.Fatal("state breaker stayed closed after 3 transport failures")
	}
	if err := store.Create(ctx, "batch-ok", testBatchOrg, testBatchOwner, []byte(`{"id":"ok"}`), testBatchLease, testBatchTTL); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("Create with open state breaker = %v, want ErrCircuitOpen", err)
	}
	if !mainClient.Available() {
		t.Fatal("batch store breaker failures opened the main breaker")
	}
}

// Large result maps are split into bounded Redis calls without losing any
// item or touching the main breaker, and expired batches stay untouched.
func TestBatchStoreSaveSplitsLargeResultsAcrossBoundedCalls(t *testing.T) {
	connect, prefix := batchStoreTestRedis(t)
	mainClient := connect()
	stateClient := mainClient.WithOwnBreaker()
	store := NewBatchStoreWithMaxCallBytes(stateClient, prefix, 512)
	ctx := context.Background()

	createTestBatch(t, store, "batch-chunked", testBatchOrg)
	hook := &batchTransferHook{t: t, payloadLimit: 512}
	mainClient.Redis().AddHook(hook)
	results := make(map[int][]byte, 20)
	payload := string(bytes.Repeat([]byte("x"), 100))
	for i := 0; i < 20; i++ {
		results[i] = []byte(fmt.Sprintf(`{"i":%d,"body":%q}`, i, payload))
	}

	write := testBatchWrite("batch-chunked", "completed", 20, true, results)
	write.Total = len(results)
	if kept, err := store.Save(ctx, write); err != nil || !kept {
		t.Fatalf("chunked Save = %v, %v; want kept", kept, err)
	}

	if hook.uploads.Load() < 2 {
		t.Fatalf("result payloads sent in %d calls", hook.uploads.Load())
	}
	stored, found, err := store.Load(ctx, "batch-chunked")
	if err != nil || !found {
		t.Fatalf("Load after chunked Save = found %v, %v", found, err)
	}
	read := make(map[int][]byte)
	for from := 0; from < 20; {
		part, next, err := stored.ResultsFrom(ctx, from, 20)
		if err != nil || next <= from || next > 20 {
			t.Fatalf("step from %d to %d, %v", from, next, err)
		}
		size := 0
		for i, value := range part {
			read[i] = value
			size += len(value)
		}
		if size > 512 {
			t.Fatalf("result page holds %d bytes", size)
		}
		from = next
	}
	for i, want := range results {
		if !bytes.Equal(read[i], want) {
			t.Fatalf("result %d mismatch: got %q, want %q", i, read[i], want)
		}
	}
	if stored.LeaseHeld {
		t.Fatal("final chunked Save kept the lease")
	}

	expiredWrite := testBatchWrite("batch-chunked-expired", "completed", 20, true, results)
	if kept, err := store.Save(ctx, expiredWrite); err != nil || kept {
		t.Fatalf("chunked Save on expired batch = %v, %v; want not kept", kept, err)
	}
	if n := keyCount(t, mainClient, prefix+"batch-chunked-expired", prefix+"batch-chunked-expired:results"); n != 0 {
		t.Fatalf("chunked Save on expired batch stored %d keys, want none", n)
	}
	if !mainClient.Available() {
		t.Fatal("chunked batch writes opened the main breaker")
	}
}

// Measure the arguments go-redis actually sends, including EVAL fallback,
// keys, array headers and bulk string framing. For script replies, count
// the returned indexes, metadata and bytes together.
type batchTransferHook struct {
	payloadLimit  int
	uploads       atomic.Int64
	t             *testing.T
	writes, reads atomic.Int64
	afterWrite    func() error
}

func (h *batchTransferHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func batchBulkSize(n int) int {
	return n + len(strconv.Itoa(n)) + 5
}

func batchCommandSize(cmd redis.Cmder) int {
	args := cmd.Args()
	n := 3 + len(strconv.Itoa(len(args)))
	for _, arg := range args {
		switch v := arg.(type) {
		case []byte:
			n += batchBulkSize(len(v))
		case string:
			n += batchBulkSize(len(v))
		case bool:
			n += batchBulkSize(1)
		default:
			n += batchBulkSize(len(fmt.Sprint(arg)))
		}
	}
	return n
}

func batchReplySize(value any) int {
	switch v := value.(type) {
	case []any:
		n := 3 + len(strconv.Itoa(len(v)))
		for _, item := range v {
			n += batchReplySize(item)
		}
		return n
	case int64:
		return len(strconv.FormatInt(v, 10)) + 3
	case string:
		return batchBulkSize(len(v))
	default:
		return 5
	}
}

func (h *batchTransferHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if h.payloadLimit > 0 {
			// Batch records, results and pieces are byte slice arguments.
			payload := 0
			for _, arg := range cmd.Args() {
				if raw, ok := arg.([]byte); ok {
					payload += len(raw)
				}
			}
			if payload > h.payloadLimit {
				h.t.Errorf("%s holds %d payload bytes, limit %d", cmd.Name(), payload, h.payloadLimit)
			}
			if payload > 0 {
				h.uploads.Add(1)
			}
		}
		sent := batchCommandSize(cmd)
		if sent > DefaultBatchMaxCallBytes {
			h.t.Errorf("%s sent %d bytes", cmd.Name(), sent)
		}
		if err := next(ctx, cmd); err != nil {
			return err
		}
		var received int
		switch c := cmd.(type) {
		case *redis.Cmd:
			received = batchReplySize(c.Val())
		case *redis.StringCmd:
			received = batchBulkSize(len(c.Val()))
		case *redis.MapStringStringCmd:
			for k, v := range c.Val() {
				received += batchBulkSize(len(k)) + batchBulkSize(len(v))
			}
		}
		if received > DefaultBatchMaxCallBytes {
			h.t.Errorf("%s returned %d bytes", cmd.Name(), received)
		}
		if received >= 256<<10 {
			h.reads.Add(1)
		}
		if sent >= 256<<10 {
			h.writes.Add(1)
			if h.afterWrite != nil {
				return h.afterWrite()
			}
		}
		return nil
	}
}

func (h *batchTransferHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		sent := 0
		for _, cmd := range cmds {
			sent += batchCommandSize(cmd)
		}
		if sent > DefaultBatchMaxCallBytes {
			h.t.Errorf("pipeline sent %d bytes", sent)
		}
		return next(ctx, cmds)
	}
}

func TestBatchSavePublishesAllIndexesTogether(t *testing.T) {
	for name, sizes := range map[string][]int{
		"aggregate":         {600 << 10, 600 << 10, 600 << 10},
		"one large answer":  {1536 << 10},
		"record and result": {batch.RedisBodyBytes - 64},
		"boundary":          {DefaultBatchMaxCallBytes - 1, DefaultBatchMaxCallBytes, DefaultBatchMaxCallBytes + 1},
	} {
		t.Run(name, func(t *testing.T) {
			connect, prefix := batchStoreTestRedis(t)
			main, peer := connect(), connect()
			store, reader := NewBatchStore(main.WithOwnBreaker(), prefix), NewBatchStore(peer, prefix)
			ctx, id := t.Context(), "batch-atomic"
			createTestBatch(t, store, id, testBatchOrg)
			results := map[int][]byte{}
			for i, size := range sizes {
				results[i] = bytes.Repeat([]byte{byte('a' + i)}, size)
			}
			w := testBatchWrite(id, "completed", len(results), true, results)
			w.Total = len(results)
			interrupted := errors.New("interrupted upload")
			hook := &batchTransferHook{t: t, afterWrite: func() error { return interrupted }}
			main.Redis().AddHook(hook)
			if kept, err := store.Save(ctx, w); kept || !errors.Is(err, interrupted) {
				t.Fatalf("interruption = %v, %v", kept, err)
			}
			old, found, err := reader.Load(ctx, id)
			if err != nil || !found || !old.LeaseHeld || !bytes.Equal(old.Record, testBatchRecord(id, testBatchOrg, "processing", "", 0)) {
				t.Fatalf("interrupted save changed the batch, found %v, lease %v, err %v", found, old.LeaseHeld, err)
			}
			if values, _, err := old.ResultsFrom(ctx, 0, w.Total); err != nil || len(values) != 0 {
				t.Fatalf("interrupted save published %d results, %v", len(values), err)
			}
			hook.afterWrite = nil
			peer.Redis().AddHook(hook)
			if kept, err := store.Save(ctx, w); err != nil || !kept {
				t.Fatalf("retry = %v, %v", kept, err)
			}
			stored, found, err := reader.Load(ctx, id)
			if err != nil || !found || stored.LeaseHeld || !bytes.Equal(stored.Record, w.Record) {
				t.Fatalf("retry found %v, lease %v, err %v", found, stored.LeaseHeld, err)
			}
			for from := 0; from < w.Total; {
				values, next, err := stored.ResultsFrom(ctx, from, w.Total)
				if err != nil || next <= from || next > w.Total {
					t.Fatalf("step from %d to %d, %v", from, next, err)
				}
				for i := from; i < next; i++ {
					if !bytes.Equal(values[i], results[i]) {
						t.Fatalf("result %d differs", i)
					}
				}
				from = next
			}
			if hook.writes.Load() < 2 || hook.reads.Load() == 0 || !main.Available() {
				t.Fatalf("large commands sent %d, received %d, main available %v", hook.writes.Load(), hook.reads.Load(), main.Available())
			}
		})
	}
}

func TestBatchUploadKeepsAnotherOwnersLease(t *testing.T) {
	connect, prefix := batchStoreTestRedis(t)
	client, peer := connect(), connect()
	store := NewBatchStore(client, prefix)
	ctx, id := t.Context(), "batch-fenced"
	createTestBatch(t, store, id, testBatchOrg)
	client.Redis().AddHook(&batchTransferHook{t: t, afterWrite: func() error {
		return peer.Redis().Set(ctx, store.leaseKey(id), "another", time.Minute).Err()
	}})
	w := testBatchWrite(id, "completed", 1, true, map[int][]byte{0: bytes.Repeat([]byte("a"), 1536<<10)})
	w.Total = 1
	if kept, err := store.Save(ctx, w); err != nil || kept {
		t.Fatalf("stale write = %v, %v", kept, err)
	}
	if held, _, err := store.Renew(ctx, id, testBatchOrg, testBatchOwner, testBatchLease, testBatchTTL); err != nil || held {
		t.Fatalf("stale renewal = %v, %v", held, err)
	}
	if got := string(storedRecord(t, peer, store.leaseKey(id))); got != "another" {
		t.Fatalf("lease = %q", got)
	}
	if keyCount(t, peer, store.resultsKey(id)) != 0 {
		t.Fatal("published stale result")
	}
	if ttl := peer.Redis().PTTL(ctx, store.resultsKey(id)+":parts").Val(); ttl <= 0 || ttl > testBatchTTL {
		t.Fatalf("interrupted pieces kept for %s", ttl)
	}
}

func TestBatchUploadFailuresOpenOnlyTheStateBreaker(t *testing.T) {
	for _, keyed := range []bool{false, true} {
		t.Run(strconv.FormatBool(keyed), func(t *testing.T) {
			connect, prefix := batchStoreTestRedis(t)
			main := connect()
			state := main.WithOwnBreaker()
			store := NewBatchStore(state, prefix)
			ctx, id := t.Context(), "batch-breaker"
			createTestBatch(t, store, id, testBatchOrg)
			hook := &batchTransferHook{t: t, afterWrite: func() error { return context.DeadlineExceeded }}
			main.Redis().AddHook(hook)
			body := bytes.Repeat([]byte("x"), 1536<<10)
			w := testBatchWrite(id, "completed", 1, true, map[int][]byte{0: body})
			upload := func() error {
				_, err := store.Save(ctx, w)
				return err
			}
			if keyed {
				replicated := batch.NewRedisStore(state, prefix+"v2:")
				m := batch.Meta{ID: id, Owner: testBatchOrg, Status: "processing", Total: 1, CreatedAt: time.Now()}
				requests := []*models.ChatCompletionRequest{{Model: string(body)}}
				upload = func() error { return replicated.Create(ctx, m, requests, time.Hour) }
			}
			for range 3 {
				if err := upload(); err == nil {
					t.Fatal("expected an interrupted upload")
				}
			}
			if state.Available() || !main.Available() || hook.writes.Load() != 3 {
				t.Fatalf("state available %v, main available %v, transfers %d", state.Available(), main.Available(), hook.writes.Load())
			}
			if err := upload(); err == nil || hook.writes.Load() != 3 {
				t.Fatalf("open circuit sent an upload, %v", err)
			}
			if err := main.Do(func(rdb redis.UniversalClient) error { return rdb.Ping(ctx).Err() }); err != nil {
				t.Fatalf("main client ping = %v", err)
			}
		})
	}
}

func TestBatchFinalSaveChecksPiecesFromProgress(t *testing.T) {
	store, client, _ := newTestBatchStore(t)
	ctx, id := t.Context(), "batch-progress-pieces"
	createTestBatch(t, store, id, testBatchOrg)
	result := bytes.Repeat([]byte("x"), 1536<<10)
	progress := testBatchWrite(id, "processing", 1, false, map[int][]byte{0: result})
	progress.Total = 1
	if kept, err := store.Save(ctx, progress); err != nil || !kept {
		t.Fatalf("progress = %v, %v", kept, err)
	}
	parts := store.resultsKey(id) + ":parts"
	if held, _, err := store.Renew(ctx, id, testBatchOrg, testBatchOwner, testBatchLease, time.Minute); err != nil || !held {
		t.Fatalf("renewal = %v, %v", held, err)
	}
	if ttl := client.Redis().PTTL(ctx, parts).Val(); ttl <= 0 || ttl > time.Minute {
		t.Fatalf("renewed parts kept for %s", ttl)
	}
	dropKey(t, client, parts)
	final := testBatchWrite(id, "completed", 1, true, nil)
	final.Total = 1
	var missing batch.MissingResults
	if kept, err := store.Save(ctx, final); kept || !errors.As(err, &missing) || len(missing) != 1 || missing[0] != 0 {
		t.Fatalf("incomplete final save = %v, %v", kept, err)
	}
	stored, found, err := store.Load(ctx, id)
	if err != nil || !found || !stored.LeaseHeld || !bytes.Equal(stored.Record, progress.Record) {
		t.Fatalf("incomplete final changed progress, %v", err)
	}
	final.Results = progress.Results
	if kept, err := store.Save(ctx, final); err != nil || !kept {
		t.Fatalf("repair = %v, %v", kept, err)
	}
	if values, next, err := stored.ResultsFrom(ctx, 0, 1); err != nil || next != 1 || !bytes.Equal(values[0], result) {
		t.Fatalf("repaired item has %d bytes, %v", len(values[0]), err)
	}
	if ttl := client.Redis().PTTL(ctx, parts).Val(); ttl < 59*time.Minute || ttl > testBatchTTL {
		t.Fatalf("finished parts kept for %s", ttl)
	}
}
