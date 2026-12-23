package trajectory

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

func locationRedis(t *testing.T) (*miniredis.Miniredis, *redis.Client) {
	t.Helper()
	mr := miniredis.RunT(t)
	c := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = c.Close() })
	return mr, c
}

func readLocation(t *testing.T, mr *miniredis.Miniredis, writer string) (SeenLocation, bool) {
	t.Helper()
	raw := mr.HGet(SeenStoreLocationKey, writer)
	if raw == "" {
		return SeenLocation{}, false
	}
	var l SeenLocation
	if err := json.Unmarshal([]byte(raw), &l); err != nil {
		t.Fatalf("location field %s = %q: %v", writer, raw, err)
	}
	return l, true
}

func locationPod(store *redis.Client, writer string) *SeenStore {
	return NewSeenStoreWithOptions(store, SeenOptions{
		WriterID: writer,
		Logger:   slog.New(slog.NewTextHandler(io.Discard, nil)),
	})
}

func TestWriteLocationNamesTheStoreRedisOnTheCollectorRedis(t *testing.T) {
	ctx := context.Background()
	storeMr, store := locationRedis(t)
	sharedMr, shared := locationRedis(t)
	pod := locationPod(store, "pod-a")
	// Without the collector's Redis nothing is written.
	if err := pod.WriteLocation(ctx); err != nil || storeMr.Exists(SeenStoreIDKey) {
		t.Fatalf("a store without a location client must write nothing: %v", err)
	}
	pod.PublishLocationTo(shared)
	if err := pod.WriteLocation(ctx); err != nil {
		t.Fatal(err)
	}
	id, err := storeMr.Get(SeenStoreIDKey)
	if err != nil || len(id) != 32 {
		t.Fatalf("the store Redis must hold a 32-hex id: %q %v", id, err)
	}
	if ttl := storeMr.TTL(SeenStoreIDKey); ttl != 0 {
		t.Fatalf("the store id must not expire: %v", ttl)
	}
	if l, ok := readLocation(t, sharedMr, "pod-a"); !ok || l.Store != id {
		t.Fatalf("location field = %+v, want store %s", l, id)
	}
	if last, err := sharedMr.Get(SeenStoreLastKey); err != nil || last != id || sharedMr.TTL(SeenStoreLastKey) != 0 {
		t.Fatalf("the last named store must be %s with no TTL: %q %v", id, last, err)
	}
	if sharedMr.Exists(SeenStoreIDKey) || storeMr.Exists(SeenStoreLocationKey) || storeMr.Exists(SeenStoreLastKey) {
		t.Fatal("the id belongs on the store's Redis and the location on the collector's")
	}
	// A second pod on the same store names the same id.
	other := locationPod(store, "pod-b")
	other.PublishLocationTo(shared)
	if err := other.WriteLocation(ctx); err != nil {
		t.Fatal(err)
	}
	if l, _ := readLocation(t, sharedMr, "pod-b"); l.Store != id {
		t.Fatalf("pods on one store must name one id: %+v, want %s", l, id)
	}
	// The next write removes a field older than SeenContractTTL.
	stale, err := json.Marshal(SeenLocation{Store: "gone", WrittenAt: time.Now().Add(-SeenContractTTL - time.Hour).Unix()})
	if err != nil {
		t.Fatal(err)
	}
	sharedMr.HSet(SeenStoreLocationKey, "pod-gone", string(stale))
	if err := pod.WriteLocation(ctx); err != nil {
		t.Fatal(err)
	}
	if _, ok := readLocation(t, sharedMr, "pod-gone"); ok {
		t.Fatal("a stale location field must be removed")
	}
	if ttl := sharedMr.TTL(SeenStoreLocationKey); ttl != SeenContractTTL {
		t.Fatalf("location key TTL = %v, want %v", ttl, SeenContractTTL)
	}
}

// The field is stamped with the collector Redis's TIME, the clock the backend
// reads too, not this pod's.
func TestWriteLocationStampsTheCollectorRedisClock(t *testing.T) {
	_, store := locationRedis(t)
	sharedMr, shared := locationRedis(t)
	at := time.Date(2023, 11, 14, 22, 13, 20, 0, time.UTC)
	sharedMr.SetTime(at)
	pod := locationPod(store, "pod-a")
	pod.PublishLocationTo(shared)
	if err := pod.WriteLocation(context.Background()); err != nil {
		t.Fatal(err)
	}
	if l, _ := readLocation(t, sharedMr, "pod-a"); l.WrittenAt != at.Unix() {
		t.Fatalf("written_at = %d, want the collector Redis clock %d", l.WrittenAt, at.Unix())
	}
}

// failSetNX refuses every SETNX, as a store at its memory limit may.
type failSetNX struct{}

func (failSetNX) DialHook(next redis.DialHook) redis.DialHook { return next }

func (failSetNX) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() == "setnx" {
			cmd.SetErr(errors.New("OOM command not allowed when used memory > 'maxmemory'"))
			return cmd.Err()
		}
		return next(ctx, cmd)
	}
}

func (failSetNX) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

// An id the store already holds is read, not written, so a store that
// refuses writes still names it.
func TestWriteLocationReadsAnExistingIDWithoutWriting(t *testing.T) {
	storeMr, store := locationRedis(t)
	sharedMr, shared := locationRedis(t)
	if err := storeMr.Set(SeenStoreIDKey, "existing-id"); err != nil {
		t.Fatal(err)
	}
	store.AddHook(failSetNX{})
	pod := locationPod(store, "pod-a")
	pod.PublishLocationTo(shared)
	if err := pod.WriteLocation(context.Background()); err != nil {
		t.Fatalf("an existing id must be read without a write: %v", err)
	}
	if l, _ := readLocation(t, sharedMr, "pod-a"); l.Store != "existing-id" {
		t.Fatalf("the field must name the existing id: %+v", l)
	}
}

// An empty stored id names no store: it is reported as an error on every
// write, and the field names no store, which the backend refuses.
func TestWriteLocationRefusesAnEmptyStoredID(t *testing.T) {
	storeMr, store := locationRedis(t)
	sharedMr, shared := locationRedis(t)
	if err := storeMr.Set(SeenStoreIDKey, ""); err != nil {
		t.Fatal(err)
	}
	pod := locationPod(store, "pod-a")
	pod.PublishLocationTo(shared)
	if err := pod.WriteLocation(context.Background()); err == nil {
		t.Fatal("an empty store id must be reported")
	}
	if l, ok := readLocation(t, sharedMr, "pod-a"); !ok || l.Store != "" {
		t.Fatalf("the field must name no store: %+v", l)
	}
	if sharedMr.Exists(SeenStoreLastKey) {
		t.Fatal("an empty id must not become the last named store")
	}
}

// With the store's Redis unreadable, the field still goes out naming no
// store (the backend refuses that), the last named store is kept, and the
// error is returned.
func TestWriteLocationNamesNoStoreWhenItsIDCannotBeRead(t *testing.T) {
	ctx := context.Background()
	storeMr, store := locationRedis(t)
	sharedMr, shared := locationRedis(t)
	pod := locationPod(store, "pod-a")
	pod.PublishLocationTo(shared)
	if err := pod.WriteLocation(ctx); err != nil {
		t.Fatal(err)
	}
	id, _ := storeMr.Get(SeenStoreIDKey)
	storeMr.Close()
	if err := pod.WriteLocation(ctx); err == nil {
		t.Fatal("an unreadable store id must be returned as an error")
	}
	if l, ok := readLocation(t, sharedMr, "pod-a"); !ok || l.Store != "" {
		t.Fatalf("the field must name no store: %+v", l)
	}
	if last, _ := sharedMr.Get(SeenStoreLastKey); last != id {
		t.Fatalf("the last named store must stay %s, got %q", id, last)
	}
}

func TestSeenRunPublishesItsLocationAndRemovesItOnShutdown(t *testing.T) {
	_, store := locationRedis(t)
	sharedMr, shared := locationRedis(t)
	pod := locationPod(store, "pod-a")
	pod.PublishLocationTo(shared)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { pod.run(ctx, time.Hour); close(done) }()
	deadline := time.Now().Add(5 * time.Second)
	for {
		if _, ok := readLocation(t, sharedMr, "pod-a"); ok {
			break
		}
		if time.Now().After(deadline) {
			cancel()
			<-done
			t.Fatal("Run did not publish its location")
		}
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not stop on shutdown")
	}
	if _, ok := readLocation(t, sharedMr, "pod-a"); ok {
		t.Fatal("Run must remove its location field on shutdown")
	}
	// The last named store outlives the shutdown, so a reset run while the
	// collectors are down still knows which store they use.
	if last, _ := sharedMr.Get(SeenStoreLastKey); last == "" {
		t.Fatal("the last named store must survive the shutdown")
	}
}
