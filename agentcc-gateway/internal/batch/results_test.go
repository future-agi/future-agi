package batch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// everyResult reads b as a get does, all results at once.
func (b *Batch) everyResult() ([]*Result, Summary) {
	var results []*Result
	_, summary, err := b.EachResult(context.Background(), func(text []byte) error {
		var r Result
		results = append(results, &r)
		return json.Unmarshal(text, &r)
	})
	if err != nil {
		panic(err)
	}
	return results, summary
}

func (b *Batch) GetResults() []*Result { results, _ := b.everyResult(); return results }
func (b *Batch) Summary() Summary      { _, summary := b.everyResult(); return summary }

// answers gives the item of each request an answer of its size.
func answers(sizes ...int) BatchHandler {
	return func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		i, _ := strconv.Atoi(strings.TrimPrefix(req.Model, "m"))
		return &models.ChatCompletionResponse{ID: strings.Repeat("a", sizes[i])}, map[string]string{"cost": "0.5", "cost_known": "true"}, nil
	}
}

func numbered(n int) []*models.ChatCompletionRequest {
	requests := make([]*models.ChatCompletionRequest, n)
	for i := range requests {
		requests[i] = &models.ChatCompletionRequest{Model: "m" + strconv.Itoa(i)}
	}
	return requests
}

// watchedStore tells before each write what it is, and refuses it with an error.
type watchedStore struct {
	SharedStore
	before func(w Write) error
}

func (s *watchedStore) Save(ctx context.Context, w Write) (bool, error) {
	if err := s.before(w); err != nil {
		return false, err
	}
	return s.SharedStore.Save(ctx, w)
}

func sizesRead(t *testing.T, p *Processor, id string) (status string, sizes []int) {
	t.Helper()
	b, err := p.GetFor(id, sharedOrg)
	if err != nil {
		t.Fatal(err)
	}
	status = b.GetStatus()
	for _, r := range b.GetResults() {
		if r.Response == nil {
			sizes = append(sizes, -1)
			continue
		}
		sizes = append(sizes, len(r.Response.ID))
	}
	return status, sizes
}

func TestMemoryHoldsNoResultThatRedisHas(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := newMemStore()
		last := make(chan struct{})
		quick := answers(10, 20, 30)
		p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			if req.Model == "m2" {
				<-last
			}
			return quick(ctx, req)
		}, WithSharedStore(store.replica("a"), "a"))
		t.Cleanup(p.Stop)
		b, err := p.SubmitFor(numbered(3), 3, "", sharedCaller)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(2 * time.Second)
		b.mu.Lock()
		for i, r := range b.Results[:2] {
			if r.text != nil || r.Response != nil || !r.inStore {
				t.Errorf("the running batch still holds the answer of item %d", i)
			}
		}
		b.mu.Unlock()
		close(last)
		time.Sleep(2 * time.Second)
		if _, held := p.Get(b.ID); held {
			t.Error("the ended batch is still in memory")
		}
		if status, sizes := sizesRead(t, p, b.ID); status != "completed" || !slices.Equal(sizes, []int{10, 20, 30}) {
			t.Errorf("it reads %s with answers of %v bytes, want completed and all three", status, sizes)
		}
	})
}

// Redis is away for one write in the middle, or for each until the end; the
// steps of the end go on where they stopped, and nobody reads the end before
// every result is there.
func TestNoResultIsLostWhenRedisMissesAWrite(t *testing.T) {
	const large = readStepBytes * 2 / 5
	for name, fails := range map[string]func(n int, w Write) bool{
		"one in the middle":          func(n int, _ Write) bool { return n == 3 },
		"all until the end":          func(_ int, w Write) bool { return w.Status == "processing" && len(w.Results) == 1 },
		"the second step of the end": func(n int, w Write) bool { return n < 7 || n == 8 },
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				store := newMemStore()
				other := NewProcessor(nil, WithSharedStore(store.replica("b"), "b"))
				t.Cleanup(other.Stop)
				n, sent, id := 0, map[int]int{}, ""
				var mu sync.Mutex
				watched := &watchedStore{SharedStore: store.replica("a"), before: func(w Write) error {
					mu.Lock()
					defer mu.Unlock()
					if id != "" {
						if status, sizes := sizesRead(t, other, id); status != "processing" && slices.Contains(sizes, -1) {
							t.Errorf("the batch reads %s without all results: %v", status, sizes)
						}
					}
					if n++; fails(n, w) {
						return errStoreDown
					}
					for i := range w.Results {
						sent[i]++
					}
					return nil
				}}
				p := NewProcessor(answers(large, large, large, large, large, large), WithSharedStore(watched, "a"))
				t.Cleanup(p.Stop)
				b, err := p.SubmitFor(numbered(6), 1, "", sharedCaller)
				if err != nil {
					t.Fatal(err)
				}
				mu.Lock()
				id = b.ID
				mu.Unlock()
				time.Sleep(10 * time.Second)
				status, sizes := sizesRead(t, other, b.ID)
				if want := []int{large, large, large, large, large, large}; status != "completed" || !slices.Equal(sizes, want) {
					t.Errorf("it reads %s with answers of %v bytes, want completed and %v", status, sizes, want)
				}
				for i := range 6 {
					if sent[i] != 1 {
						t.Errorf("Redis took result %d %d times, want once", i, sent[i])
					}
				}
			})
		})
	}
}

func TestResultsAreReadableAfterTheLeaseIsLost(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := newMemStore()
		quick := answers(10, 20, 30)
		p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			if req.Model == "m1" {
				time.Sleep(time.Minute) // as a provider that does not notice the stop
			}
			return quick(ctx, req)
		}, WithSharedStore(store.replica("a"), "a"))
		t.Cleanup(p.Stop)
		other := NewProcessor(nil, WithSharedStore(store.replica("b"), "b"))
		t.Cleanup(other.Stop)
		b, err := p.SubmitFor(numbered(3), 3, "", sharedCaller)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(2 * time.Second)
		store.expireLease(b.ID)
		time.Sleep(2 * time.Second)
		for name, replica := range map[string]*Processor{"its own": p, "another": other} {
			if status, sizes := sizesRead(t, replica, b.ID); status != "failed" || !slices.Equal(sizes, []int{10, -1, 30}) {
				t.Errorf("on %s replica it reads %s with answers of %v bytes", name, status, sizes)
			}
		}
		time.Sleep(2 * time.Minute)
		for name, replica := range map[string]*Processor{"its own": p, "another": other} {
			if status, sizes := sizesRead(t, replica, b.ID); status != "failed" || !slices.Equal(sizes, []int{10, 20, 30}) {
				t.Errorf("after the running item on %s replica it reads %s with answers of %v bytes", name, status, sizes)
			}
		}
	})
}

// A cancelled batch reads as ended while its last items still stop. A result
// that Redis did not take yet is then in the memory of its own replica only.
func TestTheOwnersReadHasResultsThatRedisLacks(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := newMemStore()
		quick := answers(10, 20, 30, 40)
		p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			if req.Model == "m2" {
				time.Sleep(time.Minute)
			}
			return quick(ctx, req)
		}, WithSharedStore(&watchedStore{SharedStore: store.replica("a"), before: func(w Write) error {
			if w.Results[1] != nil && !w.Final {
				return errStoreDown
			}
			return nil
		}}, "a"))
		t.Cleanup(p.Stop)
		b, err := p.SubmitFor(numbered(4), 4, "", sharedCaller)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(2 * time.Second)
		if _, err := p.CancelFor(b.ID, sharedOrg); err != nil {
			t.Fatal(err)
		}
		if status, sizes := sizesRead(t, p, b.ID); status != "cancelled" || !slices.Equal(sizes, []int{10, 20, -1, 40}) {
			t.Errorf("it reads %s with answers of %v bytes, want cancelled and all but the third", status, sizes)
		}
		time.Sleep(time.Minute)
	})
}

// The batch ends also when the store never takes some of its results. While the store
// takes nothing at all, no result is given up.
func TestAResultThatTheStoreRefusesForGoodBecomesAnError(t *testing.T) {
	const large, larger = 2 * readStepBytes, 3 * readStepBytes
	all := []int{10, large, 30, larger}
	always := func(err error) func(Write) error { return func(Write) error { return err } }
	over := func(size int, err error) func(Write) error {
		return func(w Write) error {
			for _, text := range w.Results {
				if len(text) > size && len(text) < size+readStepBytes {
					return err
				}
			}
			return nil
		}
	}
	missed := false
	for name, tc := range map[string]struct {
		fails func(Write) error // for longer than unstoredLimit
		want  []int
	}{
		"it refuses one":            {over(large, ErrRefused), []int{10, -1, 30, larger}},
		"it refuses each large one": {func(w Write) error { return errors.Join(over(large, ErrRefused)(w), over(larger, ErrRefused)(w)) }, []int{10, -1, 30, -1}},
		"it refuses one, and then takes a later one": {func(w Write) error {
			if !missed && len(w.Results[3]) > 0 {
				missed = true // so that the end still has to bring it
				return errStoreDown
			}
			return over(large, ErrRefused)(w)
		}, []int{10, -1, 30, larger}},
		"it refuses the record too":   {always(ErrRefused), all},
		"a large one takes too long":  {over(large, context.DeadlineExceeded), all},
		"no save is answered in time": {always(context.DeadlineExceeded), all},
		"no save is sent":             {always(errors.New("circuit open")), all},
		"it is away":                  {always(errStoreDown), all},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				store := newMemStore()
				var works atomic.Bool
				p := NewProcessor(answers(all...), WithSharedStore(&watchedStore{SharedStore: store.replica("a"), before: func(w Write) error {
					if works.Load() {
						return nil
					}
					return tc.fails(w)
				}}, "a"))
				t.Cleanup(p.Stop)
				b, err := p.SubmitFor(numbered(4), 4, "", sharedCaller)
				if err != nil {
					t.Fatal(err)
				}
				store.setDown("a", name == "it is away") // the renewals too
				time.Sleep(unstoredLimit - 5*time.Second)
				if name != "it is away" {
					if status, _ := sizesRead(t, p, b.ID); status != "processing" {
						t.Fatalf("it reads %s before its end is stored, want processing", status)
					}
				}
				time.Sleep(10 * time.Second)
				if slices.Contains(tc.want, -1) {
					if status, _ := sizesRead(t, p, b.ID); status != "completed" {
						t.Errorf("it reads %s after the limit, want completed", status)
					}
				}
				works.Store(true)
				store.setDown("a", false)
				time.Sleep(5 * time.Second)
				read, err := p.GetFor(b.ID, sharedOrg)
				if err != nil {
					t.Fatal(err)
				}
				failed := 0
				results, summary := read.everyResult()
				for i, r := range results {
					switch {
					case r.Cost != 0.5 || !r.CostKnown:
						t.Errorf("item %d has cost %v", i, r.Cost)
					case tc.want[i] >= 0 && (r.Status != "success" || len(r.Response.ID) != tc.want[i]):
						t.Errorf("item %d reads %s %q, want its answer", i, r.Status, r.Error)
					case tc.want[i] < 0:
						if failed++; r.Status != "error" || r.Error != notStoredMessage {
							t.Errorf("item %d reads %s %q, want an error", i, r.Status, r.Error)
						}
					}
				}
				if read.GetStatus() != "completed" || summary.Failed != failed || summary.Completed != 4-failed || read.FailedCount() != failed || read.CompletedCount() != 4-failed {
					t.Errorf("it reads %s with %+v, want completed with %d errors", read.GetStatus(), summary, failed)
				}
			})
		})
	}
}

// The store loses results that it took. The batch does not end without them: an answer is
// then an error with its cost, and an item without an answer reads as before.
func TestABatchEndsWithAResultOfEachItem(t *testing.T) {
	const refused = "the provider refused it"
	for name, loses := range map[string]func(Result) bool{
		"an answer":        func(r Result) bool { return r.Status == "success" },
		"an error":         func(r Result) bool { return r.Status == "error" },
		"a cancelled item": func(r Result) bool { return r.Status == "cancelled" },
		"everything":       func(Result) bool { return true },
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				store := newMemStore()
				var id string
				lost, ends := map[string]int{}, 0
				watched := &watchedStore{SharedStore: store.replica("a"), before: func(w Write) error {
					switch {
					case !w.Final && len(w.Results) == 1 && len(w.Results[slices.Collect(maps.Keys(w.Results))[0]]) > readStepBytes:
						return errStoreDown // so that the end has two steps
					case !w.Final || ends > 0:
						return nil
					}
					ends++
					store.mu.Lock()
					defer store.mu.Unlock()
					for i, text := range store.results[w.ID] {
						var r Result
						if err := json.Unmarshal(text, &r); err != nil {
							return err
						}
						if loses(r) {
							lost[r.Status]++
							delete(store.results[w.ID], i)
						}
					}
					return nil
				}}
				var p *Processor
				calls := 0
				started := make(chan struct{})
				p = NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					<-started
					switch calls++; calls {
					case 1:
						return answers(10, 10, 10, 10)(ctx, req)
					case 2:
						return nil, nil, errors.New(refused)
					}
					if _, err := p.CancelFor(id, sharedOrg); err != nil {
						t.Error(err)
					}
					return answers(slices.Repeat([]int{2 * readStepBytes}, 4)...)(ctx, req)
				}, WithSharedStore(watched, "a"))
				t.Cleanup(p.Stop)
				b, err := p.SubmitFor(numbered(4), 1, "", sharedCaller)
				if err != nil {
					t.Fatal(err)
				}
				id = b.ID
				close(started)
				time.Sleep(5 * time.Second)
				read, err := p.GetFor(id, sharedOrg)
				if err != nil {
					t.Fatal(err)
				}
				results, summary := read.everyResult()
				seen := map[string]int{}
				for _, r := range results {
					seen[r.Status+": "+r.Error]++
				}
				gone := lost["success"]
				want := map[string]int{"success: ": 2 - gone, "error: " + refused: 1, "error: " + notStoredMessage: gone, "cancelled: ": 1}
				maps.DeleteFunc(want, func(_ string, n int) bool { return n == 0 })
				if !maps.Equal(seen, want) || ends == 0 || len(lost) == 0 {
					t.Errorf("after the loss of %v the items read %v, want %v", lost, seen, want)
				}
				if read.GetStatus() != "cancelled" || summary.Completed != 2-gone || summary.Failed != 1+gone || summary.Cancelled != 1 || summary.TotalCost != 1 {
					t.Errorf("it reads %s with %+v", read.GetStatus(), summary)
				}
				if read.CompletedCount() != summary.Completed || read.FailedCount() != summary.Failed {
					t.Errorf("the record counts %d and %d, its items %+v", read.CompletedCount(), read.FailedCount(), summary)
				}
			})
		})
	}
}

// A store that loses results again and again does not keep the batch in memory for ever.
func TestABatchEndsAlsoWhenTheStoreGoesOnLosingResults(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := newMemStore()
		ends := 0
		p := NewProcessor(answers(10, 20, 30), WithSharedStore(&watchedStore{SharedStore: store.replica("a"), before: func(w Write) error {
			if w.Final {
				ends++
				return MissingResults{ends % 3}
			}
			return nil
		}}, "a"))
		t.Cleanup(p.Stop)
		b, err := p.SubmitFor(numbered(3), 1, "", sharedCaller)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(unstoredLimit - 5*time.Second)
		if status, _ := sizesRead(t, p, b.ID); status != "processing" {
			t.Errorf("it reads %s without a result of each item", status)
		}
		time.Sleep(10 * time.Second)
		if _, held := p.Get(b.ID); held || ends > 1300 {
			t.Errorf("after %d tries the batch is in memory: %v", ends, held)
		}
		store.expireLease(b.ID)
		if read, err := p.GetFor(b.ID, sharedOrg); err != nil || read.GetStatus() != "failed" || read.ErrorCode != OwnerLost {
			t.Errorf("it reads %+v, %v", read, err)
		}
	})
}

// One loss, and then a store that is away for long: that is no store that goes on losing.
func TestAStoreThatIsAwayAfterALossCostsNoAnswer(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := newMemStore()
		ends := 0
		var back atomic.Bool
		p := NewProcessor(answers(10, 20, 30), WithSharedStore(&watchedStore{SharedStore: store.replica("a"), before: func(w Write) error {
			switch {
			case !w.Final || back.Load():
				return nil
			case ends < 2: // the first try and its repair
				ends++
				return MissingResults{0}
			}
			return errStoreDown
		}}, "a"))
		t.Cleanup(p.Stop)
		b, err := p.SubmitFor(numbered(3), 1, "", sharedCaller)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(unstoredLimit + time.Minute)
		back.Store(true)
		time.Sleep(2 * time.Second)
		if status, sizes := sizesRead(t, p, b.ID); status != "completed" || !slices.Equal(sizes, []int{-1, 20, 30}) {
			t.Errorf("after the store came back it reads %s with %v", status, sizes)
		}
	})
}

// A long error text is in memory once at most, and an item that lost it is still an error.
func TestALongErrorTextLeavesMemory(t *testing.T) {
	for _, size := range []int{keptError, keptError + 1} {
		r := &Result{Index: 0, Status: "error", Error: strings.Repeat("e", size), Cost: 0.5}
		b := &Batch{ID: "b", Total: 1, Status: "completed", Results: []*Result{r}}
		r.keepJSON()
		if kept := len(r.Error); kept > keptError || size <= keptError && kept != size {
			t.Errorf("of an error of %d bytes, %d stay beside its JSON", size, kept)
		}
		var stored Result
		if err := json.Unmarshal(r.text, &stored); err != nil || len(stored.Error) != size {
			t.Errorf("the JSON has %d bytes of an error of %d, %v", len(stored.Error), size, err)
		}
		b.notStored([]int{0}, false)
		want := strings.Repeat("e", size)
		if size > keptError {
			want = notStoredMessage
		}
		if again := b.Results[0]; again.Status != "error" || again.Error != want || again.Cost != 0.5 {
			t.Errorf("after the loss of an error of %d bytes the item is %s %.40q with cost %v", size, again.Status, again.Error, again.Cost)
		}
	}
}

// Redis loses the whole batch while it runs.
func TestABatchThatTheStoreLostStartsNoOtherItem(t *testing.T) {
	for name, leaseToo := range map[string]bool{"all of it": true, "its record alone": false} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				store := newMemStore()
				var began atomic.Int32
				p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					began.Add(1)
					time.Sleep(time.Minute)
					return answers(10, 10, 10, 10, 10)(ctx, req)
				}, WithSharedStore(store.replica("a"), "a"))
				t.Cleanup(p.Stop)
				other := NewProcessor(nil, WithSharedStore(store.replica("b"), "b"))
				t.Cleanup(other.Stop)
				b, err := p.SubmitFor(numbered(5), 2, "", sharedCaller)
				if err != nil {
					t.Fatal(err)
				}
				time.Sleep(90 * time.Second)
				store.mu.Lock()
				delete(store.records, b.ID)
				delete(store.results, b.ID)
				if leaseToo {
					delete(store.leases, b.ID)
				}
				store.mu.Unlock()
				time.Sleep(5 * time.Minute)
				if n := began.Load(); n != 4 {
					t.Errorf("%d items began, want the 4 that had begun before", n)
				}
				if _, held := p.Get(b.ID); held {
					t.Error("the batch is still in memory")
				}
				for name, replica := range map[string]*Processor{"its own": p, "another": other} {
					if _, err := replica.GetFor(b.ID, sharedOrg); !errors.Is(err, ErrNotFound) {
						t.Errorf("on %s replica it reads %v, want not found", name, err)
					}
				}
			})
		})
	}
}

// A read of a batch in the folder holds one step of its results at a time.
// A file of an older gateway can have many results in one line.
func TestTheFolderReadsResultsInSteps(t *testing.T) {
	path := t.TempDir()
	store, err := OpenDiskStore(statedir.Share{Path: path, MaxBytes: 64 << 20}, diskRetention)
	if err != nil {
		t.Fatal(err)
	}
	id := generateBatchID()
	record, _ := json.Marshal(sharedRecord{ID: id, Status: "processing", Total: 6})
	if err := store.Create(t.Context(), id, "org", "a", record, time.Minute, time.Minute); err != nil {
		t.Fatal(err)
	}
	result := func(i, size int) json.RawMessage {
		return json.RawMessage(fmt.Sprintf(`{"index":%d,"status":"success","request_id":%q}`, i, strings.Repeat("r", size)))
	}
	const large = readStepBytes * 2 / 5
	if err := store.append(id, false, diskLine{Results: map[int]json.RawMessage{4: result(4, 10), 0: result(0, 10), 1: result(1, large)}}); err != nil {
		t.Fatal(err)
	}
	for _, i := range []int{5, 2} {
		if _, err := store.Save(t.Context(), Write{ID: id, Record: record, Results: map[int][]byte{i: result(i, large)}}); err != nil {
			t.Fatal(err)
		}
	}
	stored, found, err := store.Load(t.Context(), id)
	if err != nil || !found {
		t.Fatal(found, err)
	}
	var steps [][]int
	for from := 0; from < 6; {
		results, next, err := stored.ResultsFrom(t.Context(), from, 6)
		if err != nil {
			t.Fatal(err)
		}
		for i, text := range results {
			var r Result
			if err := json.Unmarshal(text, &r); err != nil || r.Index != i {
				t.Errorf("result %d reads as %d, %v", i, r.Index, err)
			}
		}
		steps = append(steps, slices.Sorted(maps.Keys(results)))
		from = next
	}
	if want := [][]int{{0, 1, 2, 4}, {5}}; !reflect.DeepEqual(steps, want) {
		t.Errorf("the steps read %v, want %v", steps, want)
	}
	if err := os.Remove(store.file(id)); err != nil {
		t.Fatal(err)
	}
	stored, _, _ = store.Load(t.Context(), id)
	if _, _, err := stored.ResultsFrom(t.Context(), 0, 6); !errors.Is(err, ErrNotFound) {
		t.Errorf("a batch that has just expired reads as %v, want not found", err)
	}
}

// The last write of a batch can bring many results. Each gets its own line, so a
// step reads no more than it needs. A line with many of them, which an older
// gateway wrote, is read once and not once for each.
func TestTheFolderReadsALineOnce(t *testing.T) {
	store, err := OpenDiskStore(statedir.Share{Path: t.TempDir(), MaxBytes: 64 << 20}, diskRetention)
	if err != nil {
		t.Fatal(err)
	}
	id := generateBatchID()
	record, _ := json.Marshal(sharedRecord{ID: id, Status: "processing", Total: 1003})
	if err := store.Create(t.Context(), id, "org", "a", record, time.Minute, time.Minute); err != nil {
		t.Fatal(err)
	}
	result := func(i int) []byte {
		return fmt.Appendf(nil, `{"index":%d,"status":"success","request_id":%q}`, i, strings.Repeat("r", 10_000))
	}
	older := make(map[int]json.RawMessage)
	for i := range 1000 {
		older[i] = result(i)
	}
	if err := store.append(id, false, diskLine{Results: older}); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Save(t.Context(), Write{ID: id, Record: record, Results: map[int][]byte{1000: result(1000), 1001: result(1001), 1002: result(1002)}}); err != nil {
		t.Fatal(err)
	}
	var lines []int
	info, err := os.Stat(store.file(id))
	if err != nil {
		t.Fatal(err)
	}
	if err := store.eachLine(id, info.Size(), func(_, _ int64, line diskLine) error {
		if n := len(line.Results); n > 0 {
			lines = append(lines, n)
		}
		return nil
	}); err != nil || !slices.Equal(lines, []int{1000, 1, 1, 1}) {
		t.Errorf("the lines have %v results, %v", lines, err)
	}
	stored, _, err := store.Load(t.Context(), id)
	if err != nil {
		t.Fatal(err)
	}
	began, n := time.Now(), 0
	for from := 0; from < 1003; {
		results, next, err := stored.ResultsFrom(t.Context(), from, 1003)
		if err != nil {
			t.Fatal(err)
		}
		n, from = n+len(results), next
	}
	if took := time.Since(began); n != 1003 || took > 10*time.Second {
		t.Errorf("read %d results in %s", n, took)
	}
}

// An item whose answer has no JSON form ran, and its cost is known: it must not
// read as if it never ran.
func TestAnAnswerWithoutAJSONFormIsAnError(t *testing.T) {
	run := func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		answer, metadata, err := answers(10, 20, 30)(ctx, req)
		if req.Model == "m1" {
			answer.Choices = []models.Choice{{Message: models.Message{Content: json.RawMessage("{")}}}
		}
		return answer, metadata, err
	}
	folder, err := OpenDiskStore(statedir.Share{Path: t.TempDir(), MaxBytes: 64 << 20}, diskRetention)
	if err != nil {
		t.Fatal(err)
	}
	for name, option := range map[string]Option{"redis": WithSharedStore(newMemStore().replica("a"), "a"), "a state folder": WithDiskStore(folder), "memory": WithRetention(time.Hour)} {
		t.Run(name, func(t *testing.T) {
			p := NewProcessor(run, option)
			t.Cleanup(p.Stop)
			b, err := p.SubmitFor(numbered(3), 3, "", sharedCaller)
			if err != nil {
				t.Fatal(err)
			}
			for deadline := time.Now().Add(sharedWait); ; time.Sleep(10 * time.Millisecond) {
				if b, err = p.GetFor(b.ID, sharedOrg); err != nil {
					t.Fatal(err)
				}
				if b.GetStatus() != "processing" {
					break
				}
				if time.Now().After(deadline) {
					t.Fatal("the batch does not end")
				}
			}
			results, summary := b.everyResult()
			if r := results[1]; r.Index != 1 || r.Status != "error" || r.Error != notStoredMessage || !r.CostKnown || r.Cost != 0.5 {
				t.Errorf("the item reads %+v", r)
			}
			if summary.Completed != 2 || summary.Failed != 1 || !summary.CostKnown || summary.TotalCost != 1.5 || b.CompletedCount() != 2 || b.FailedCount() != 1 {
				t.Errorf("the batch counts %+v", summary)
			}
		})
	}
}
