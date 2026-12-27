package batch

import (
	"context"
	"runtime"
	"slices"
	"sync"
	"testing"
	"time"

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

// Items that need no credit would wait behind those that credit is short for.
func TestARefusedItemGoesAfterTheItemsThatWereNotSent(t *testing.T) {
	inEachMode(t, func(t *testing.T, store ReplicatedStore) {
		var mu sync.Mutex
		var sent []string
		b := runCreditBatch(t, store, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			mu.Lock()
			defer mu.Unlock()
			// All items of the first wave have a place before the first is refused.
			time.Sleep(time.Millisecond)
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
