package batch

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"maps"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// One result a step: every read of a batch with more items is a large one.
type steppedKeyed struct{ *repMemStore }

func (s steppedKeyed) Results(ctx context.Context, id string, from, total int) (map[int][]byte, int, error) {
	all, _, err := s.repMemStore.Results(ctx, id, 0, total)
	maps.DeleteFunc(all, func(index int, _ []byte) bool { return index != from })
	return all, from + 1, err
}

type steppedShared struct{ SharedStore }

func (s steppedShared) Load(ctx context.Context, id string) (StoredBatch, bool, error) {
	stored, found, err := s.SharedStore.Load(ctx, id)
	all := stored.ResultsFrom
	stored.ResultsFrom = func(ctx context.Context, from, total int) (map[int][]byte, int, error) {
		step, _, err := all(ctx, 0, total)
		step = maps.Clone(step)
		maps.DeleteFunc(step, func(index int, _ []byte) bool { return index != from })
		return step, from + 1, err
	}
	return stored, found, err
}

// Items ended after Load read the record.
type olderRecord struct{ steppedShared }

func (s olderRecord) Load(ctx context.Context, id string) (StoredBatch, bool, error) {
	stored, found, err := s.steppedShared.Load(ctx, id)
	stored.Record = bytes.Replace(stored.Record, []byte(`"completed":3`), []byte(`"completed":1`), 1)
	return stored, found, err
}

func TestTheSummaryFitsTheResultsOfALargeRead(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		handler := func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			return &models.ChatCompletionResponse{}, nil, nil
		}
		shared := newMemStore()
		runs := NewProcessor(handler, WithSharedStore(shared.replica("a"), "a"))
		t.Cleanup(runs.Stop)
		other := NewProcessor(handler, WithSharedStore(olderRecord{steppedShared{shared.replica("b")}}, "b"))
		t.Cleanup(other.Stop)
		b, err := runs.SubmitFor(namedRequests(3), 1, "", Caller{OrgID: "org-1", KeyID: "key-1"})
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Second)
		read, err := other.GetFor(b.ID, "org-1")
		if err != nil {
			t.Fatal(err)
		}
		if results, summary := read.everyResult(); results[2].Status != "success" || summary.Completed != 3 {
			t.Errorf("read %+v, %+v; want 3 results and a summary of 3 completed", results, summary)
		}
	})
}

func takePlaces(t *testing.T, r *readTurns, owner string, n int) (leave func()) {
	t.Helper()
	for range n {
		var err error
		if leave, err = r.take(t.Context(), owner); err != nil {
			t.Fatalf("%s got no place: %v", owner, err)
		}
	}
	return leave
}

func TestLargeReadsKeepAPlaceForAnotherOwner(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := &readTurns{all: make(chan struct{}, largeReads)}
		leave := takePlaces(t, r, "a", largeReads-1)
		if _, err := r.take(t.Context(), "a"); !errors.Is(err, ErrReadsBusy) {
			t.Fatalf("one owner's read beyond its share: %v, want ErrReadsBusy", err)
		}
		takePlaces(t, r, "b", 1)
		if _, err := r.take(t.Context(), "c"); !errors.Is(err, ErrReadsBusy) {
			t.Fatalf("a read with every place taken: %v, want ErrReadsBusy", err)
		}
		time.AfterFunc(largeReadWait/2, leave)
		takePlaces(t, r, "c", 1)
	})
}

// A cancel answers without results, so it never waits for a place, and a batch
// that runs stops also while every place is taken.
func TestACancelNeedsNoPlaceAmongTheLargeReads(t *testing.T) {
	key := auth.Identity{OrgID: "org-1", KeyID: "key-1"}
	for name, keyed := range map[string]bool{"with an idempotency key": true, "without one": false} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				var ran atomic.Int32
				handler := func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					if ran.Add(1) > 2 {
						<-ctx.Done()
						return nil, nil, ctx.Err()
					}
					return &models.ChatCompletionResponse{}, nil, nil
				}
				shared, keyedStore := newMemStore(), steppedKeyed{newRepMemStore()}
				replica := func(name string) *Processor {
					p := NewSharedProcessor(handler, keyedStore, WithSharedStore(steppedShared{shared.replica(name)}, name))
					t.Cleanup(p.Stop)
					return p
				}
				runs, other := replica("a"), replica("b")
				caller := Caller{OrgID: key.OrgID, KeyID: key.KeyID}
				submit := func() (*Batch, error) { return runs.SubmitFor(namedRequests(50), 1, "", caller) }
				if keyed {
					submit = func() (*Batch, error) {
						return runs.SubmitWithKeyAs(t.Context(), caller, "idem", "", namedRequests(50), 1)
					}
				}
				b, err := submit()
				if err != nil {
					t.Fatal(err)
				}
				time.Sleep(time.Second)
				takePlaces(t, &other.reads, "x", largeReads-1)
				takePlaces(t, &other.reads, "y", 1)

				if read, err := other.GetForKey(t.Context(), b.ID, key); err != nil || read.GetStatus() != "processing" {
					t.Errorf("the running batch reads %v, %v; want processing", read, err)
				}
				if keyed {
					if again, err := other.SubmitWithKeyAs(t.Context(), caller, "idem", "", namedRequests(50), 1); err != nil || again.ID != b.ID {
						t.Errorf("the same submit again = %v, %v; want the same batch", again, err)
					}
				}
				if _, err := other.CancelForKey(b.ID, key); err != nil {
					t.Fatalf("the cancel with every place taken: %v", err)
				}
				time.Sleep(10 * time.Second)
				if got := ran.Load(); got != 3 {
					t.Errorf("%d items ran, want the 3 from before the cancel", got)
				}
				ended, err := other.GetForKey(t.Context(), b.ID, key)
				if err != nil {
					t.Fatal(err)
				}
				gone, leaves := context.WithCancel(t.Context())
				leaves()
				for ctx, want := range map[context.Context]error{t.Context(): ErrReadsBusy, gone: context.Canceled} {
					if _, _, err := ended.EachResult(ctx, func([]byte) error {
						t.Error("a result went out before the read had a place")
						return nil
					}); !errors.Is(err, want) {
						t.Errorf("the read of the ended batch: %v, want %v", err, want)
					}
				}
				read, err := runs.GetForKey(t.Context(), b.ID, key)
				if err != nil || read.GetStatus() != "cancelled" {
					t.Errorf("the batch reads %v, %v; want cancelled", read, err)
				}
			})
		})
	}
}

func TestALargeReadGivesItsPlaceBack(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		broken := errors.New("broken")
		for name, last := range map[string]error{"after its last step": nil, "after a step that failed": broken} {
			r := &readTurns{all: make(chan struct{}, largeReads)}
			steps := &resultSteps{total: 3, owner: "a", turns: r, read: func(_ context.Context, from, _ int) (map[int][]byte, int, error) {
				if from == 2 {
					return nil, 3, last
				}
				return nil, from + 1, nil
			}}
			if _, err := steps.indexes(t.Context()); !errors.Is(err, last) {
				t.Fatalf("%s: %v", name, err)
			}
			takePlaces(t, r, "a", largeReads-1)
			takePlaces(t, r, "b", 1)
		}

		r := &readTurns{all: make(chan struct{}, largeReads)}
		leave := takePlaces(t, r, "x", largeReads-1)
		takePlaces(t, r, "y", 1)
		gone, leaves := context.WithCancel(t.Context())
		time.AfterFunc(time.Second, leaves)
		if _, err := r.take(gone, "a"); !errors.Is(err, context.Canceled) {
			t.Fatalf("a caller that left while it waited: %v, want context.Canceled", err)
		}
		if _, err := r.take(t.Context(), "a"); !errors.Is(err, ErrReadsBusy) {
			t.Fatalf("a read with every place taken: %v, want ErrReadsBusy", err)
		}
		if own, _ := r.owners.Load("a"); len(own.(chan struct{})) != 0 {
			t.Error("a read that got no place still counts for its owner")
		}
		leave()
		takePlaces(t, r, "a", 1)
	})
}

func TestAReadOfResultsEndsWithItsCallerAndAfterItsLimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		steps := 0
		ctx, leaves := context.WithCancel(t.Context())
		slow := &resultSteps{total: 1000, read: func(context.Context, int, int) (map[int][]byte, int, error) {
			steps++
			time.Sleep(time.Second)
			if steps == 3 {
				leaves()
			}
			return nil, steps, nil
		}}
		if _, err := slow.indexes(ctx); !errors.Is(err, context.Canceled) || steps != 3 {
			t.Errorf("after the caller left: %d steps, %v; want 3 and context.Canceled", steps, err)
		}
		began := time.Now()
		if _, err := slow.indexes(t.Context()); err == nil || time.Since(began) > resultReadLimit+2*time.Second {
			t.Errorf("a read of %s ended with %v; want an error at %s", time.Since(began), err, resultReadLimit)
		}
	})
}

// With an idempotency key the results come from Redis in the same steps.
func TestKeyedResultsAreReadInSteps(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("skipping: TEST_REDIS_ADDR is not set")
	}
	store, redis := newRedisTestStore(t, addr)
	ctx, id := t.Context(), "batch-0123456789ab"
	raw, err := json.Marshal(&Result{Status: "success", Error: strings.Repeat("a", 600<<10)})
	if err != nil {
		t.Fatal(err)
	}
	redis.rdb.HSet(ctx, store.key(id, "meta"), "total", 3)
	redis.rdb.HSet(ctx, store.key(id, "res"), 0, raw, 1, raw, 2, raw)
	for from := range 3 {
		if part, next, err := store.Results(ctx, id, from, 3); err != nil || next != from+1 || len(part) != 1 || part[from] == nil {
			t.Fatalf("the step from %d read %d results up to %d, %v", from, len(part), next, err)
		}
	}
	redis.rdb.Del(ctx, store.key(id, "res"))
	if part, _, err := store.Results(ctx, id, 1, 3); err == nil {
		t.Errorf("a step after the batch was gone read %d results without an error", len(part))
	}
}

// A submit again and a cancel show no results of a batch that has ended, so
// they read none: the record counts the items that failed.
func TestAnEndedKeyedBatchTellsItsStatusWithoutItsResults(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("skipping: TEST_REDIS_ADDR is not set")
	}
	store, redis := newRedisTestStore(t, addr)
	p := NewSharedProcessor(func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		return nil, nil, errors.New(strings.Repeat("a", 600<<10))
	}, store)
	t.Cleanup(p.Stop)
	key := auth.Identity{OrgID: "org-1", KeyID: "key-1"}
	caller := Caller{OrgID: key.OrgID, KeyID: key.KeyID}
	submit := func() (*Batch, error) {
		return p.SubmitWithKeyAs(t.Context(), caller, "idem", "", namedRequests(3), 3)
	}
	b, err := submit()
	if err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if m, err := store.Meta(t.Context(), b.ID); err == nil && m.CompletedAt != nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the batch did not end")
		}
	}
	redis.rdb.Del(t.Context(), store.key(b.ID, "res"))
	if again, err := submit(); err != nil || again.ID != b.ID || again.GetStatus() != "failed" {
		t.Errorf("the same submit again = %v, %v; want the failed batch", again, err)
	}
	if ended, err := p.CancelForKey(b.ID, key); err != nil || ended.GetStatus() != "failed" {
		t.Errorf("a cancel of the ended batch = %v, %v; want failed", ended, err)
	}

	// A record of an older version holds no counts, so its results are read.
	redis.rdb.HDel(t.Context(), store.key(b.ID, "meta"), "count_failed")
	redis.rdb.HSet(t.Context(), store.key(b.ID, "res"), 0, `{"status":"error"}`, 1, `{"status":"error"}`, 2, `{"status":"error"}`)
	if again, err := submit(); err != nil || again.GetStatus() != "failed" {
		t.Errorf("without counts the same submit = %v, %v; want the failed batch", again, err)
	}
}

func TestLegacyBatchLargeValuesAndListing(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	store, runner := newRedisTestStore(t, addr)
	ctx, id := t.Context(), "batch-legacy"
	req := []*models.ChatCompletionRequest{{Model: strings.Repeat("r", 1536<<10)}}
	body, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	result, err := json.Marshal(&Result{Status: "success", RequestID: strings.Repeat("x", 1536<<10)})
	if err != nil {
		t.Fatal(err)
	}
	if err := runner.rdb.Set(ctx, store.key(id, "req"), body, time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	if err := runner.rdb.HSet(ctx, store.key(id, "meta"), "owner", testOwner, "total", 3, "accepted", "1", "status", "completed").Err(); err != nil {
		t.Fatal(err)
	}
	if err := runner.rdb.HSet(ctx, store.key(id, "res"), 0, result, 2, `{"status":"error"}`).Err(); err != nil {
		t.Fatal(err)
	}
	if err := runner.rdb.SAdd(ctx, store.indexAllKey(), id).Err(); err != nil {
		t.Fatal(err)
	}
	if got, err := store.Requests(ctx, id); err != nil || len(got) != 1 || got[0].Model != req[0].Model {
		t.Fatalf("legacy request read failed, %v", err)
	}
	if got, next, err := store.Results(ctx, id, 0, 3); err != nil || next != 1 || !bytes.Equal(got[0], result) {
		t.Fatalf("legacy result read %d bytes to %d, %v", len(got[0]), next, err)
	}
	if rows, err := store.List(ctx, ""); err != nil || len(rows) != 1 || rows[0].Counts.Completed != 1 || rows[0].Counts.Failed != 1 {
		t.Fatalf("legacy listing = %+v, %v", rows, err)
	}
}

func TestMissingBatchPieceFailsTheRead(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	store, runner := newRedisTestStore(t, addr)
	ctx, id := t.Context(), "batch-missing-part"
	m := Meta{ID: id, Owner: testOwner, Status: "processing", Total: 1, CreatedAt: time.Now()}
	if err := store.Create(ctx, m, namedRequests(1), time.Hour); err != nil {
		t.Fatal(err)
	}
	if err := store.Confirm(ctx, id); err != nil {
		t.Fatal(err)
	}
	lease, err := store.Claim(ctx, id, "a", time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.SetResult(ctx, lease, 0, &Result{Status: "success", RequestID: strings.Repeat("x", 1536<<10)}, time.Hour); err != nil {
		t.Fatal(err)
	}
	fields, err := runner.rdb.HKeys(ctx, store.key(id, "res:parts")).Result()
	if err != nil || len(fields) != 2 {
		t.Fatalf("stored %d pieces, %v", len(fields), err)
	}
	if err := runner.rdb.HDel(ctx, store.key(id, "res:parts"), fields[1]).Err(); err != nil {
		t.Fatal(err)
	}
	var failure *StoreError
	if got, _, err := store.Results(ctx, id, 0, 1); !errors.As(err, &failure) || len(got) != 0 {
		t.Fatalf("incomplete read returned %d items, %v", len(got), err)
	}
}
