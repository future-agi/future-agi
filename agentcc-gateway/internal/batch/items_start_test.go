package batch

import (
	"context"
	"runtime"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"weak"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestAnItemHasNoGoroutineBeforeItHasItsPlace(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		const items = 500
		var once sync.Once
		running, end := make(chan struct{}, items), make(chan struct{})
		release := func() { once.Do(func() { close(end) }) }
		t.Cleanup(release)
		before := runtime.NumGoroutine()
		b := runCreditBatch(t, store, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			running <- struct{}{}
			<-end
			return successHandler(ctx, req)
		}, quickWait, namedRequests(items))
		for range 10 {
			<-running
		}
		time.Sleep(20 * time.Millisecond) // time for others to start
		if n := runtime.NumGoroutine() - before; n > 100 {
			t.Errorf("%d more goroutines while 10 of %d items run", n, items)
		}
		release()
		if n := countStatus(b.wait())["success"]; n != items {
			t.Errorf("%d answers, want %d", n, items)
		}
	})
}

// Otherwise items that need no credit would wait behind those that credit is short for.
func TestARefusedItemGoesAfterTheItemsThatWereNotSent(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		var mu sync.Mutex
		var sent []string
		b := runCreditBatch(t, store, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			mu.Lock()
			defer mu.Unlock()
			sent = append(sent, req.Model)
			if len(sent) == 1 {
				return nil, map[string]string{metaCreditHeld: "true"}, &models.APIError{Message: "held"}
			}
			return successHandler(ctx, req)
		}, quickWait, namedRequests(40))
		b.wait()
		mu.Lock()
		defer mu.Unlock()
		if i := slices.Index(sent[1:], sent[0]) + 1; len(sent) != 41 || i < 40-10 {
			t.Errorf("the refused item was sent again as number %d of %d", i+1, len(sent))
		}
	})
}

// requestsOnce is a store that gives each reader its own requests, as Redis does.
type requestsOnce struct {
	ReplicatedStore
	read func([]*models.ChatCompletionRequest)
}

func (s requestsOnce) Requests(ctx context.Context, id string) ([]*models.ChatCompletionRequest, error) {
	stored, err := s.ReplicatedStore.Requests(ctx, id)
	own := make([]*models.ChatCompletionRequest, len(stored))
	for i, req := range stored {
		own[i] = &models.ChatCompletionRequest{Model: req.Model}
	}
	s.read(own)
	return own, err
}

func TestARequestLeavesTheMemoryWhenItsItemEnds(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		const items = 40
		var requests []weak.Pointer[models.ChatCompletionRequest]
		watch := func(all []*models.ChatCompletionRequest) {
			for _, req := range all {
				requests = append(requests, weak.Make(req))
			}
		}
		submitted := namedRequests(items)
		if store == nil {
			watch(submitted)
		} else {
			store = requestsOnce{store, watch}
		}
		end := make(chan struct{})
		var ended atomic.Int32
		b := runCreditBatch(t, store, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			if req.Model == "m0" {
				<-end
			}
			ended.Add(1)
			return successHandler(ctx, &models.ChatCompletionRequest{Model: "any"})
		}, quickWait, submitted)
		submitted = nil
		waitFor(t, "all items but one", func() bool { return ended.Load() == items-1 })
		left := func() (n int) {
			runtime.GC()
			for _, req := range requests {
				if req.Value() != nil {
					n++
				}
			}
			return n
		}
		waitFor(t, "the requests of the ended items to go", func() bool { return left() <= 1 })
		close(end)
		b.wait()
	})
}

// A stop of a gateway that keeps its batches in memory lets them end, at the same pace.
func TestAStopStartsNoItemWithoutAPlace(t *testing.T) {
	var running, most, sent atomic.Int32
	p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		n := running.Add(1)
		defer running.Add(-1)
		for m := most.Load(); n > m && !most.CompareAndSwap(m, n); m = most.Load() {
		}
		sent.Add(1)
		time.Sleep(5 * time.Millisecond)
		return successHandler(ctx, req)
	})
	b := p.Submit(namedRequests(20), 2)
	waitFor(t, "the first item", func() bool { return sent.Load() > 0 })
	p.Stop()
	waitFor(t, "the batch to finish", func() bool { return b.GetCompletedAt() != nil })
	if n := countStatus(b)["success"]; n != 20 || most.Load() != 2 {
		t.Errorf("%d answers with up to %d at once, want 20 with 2", n, most.Load())
	}
}
