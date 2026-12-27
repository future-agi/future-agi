package batch

import (
	"context"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Items that get no memory for their results end with an error. They are not sent, cost
// nothing, and count as failed. The results that are there stay.
func TestItemsWithoutMemoryForTheirResultsAreNotSent(t *testing.T) {
	room := newTestRoom(t)
	var sent atomic.Int32
	quick := answers(100, 100, 100, 100, 100)
	p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		if sent.Add(1) == 2 {
			room.over.Store(true)
		}
		return quick(ctx, req)
	})
	t.Cleanup(p.Stop)
	b, err := p.SubmitFor(numbered(5), 1, "", sharedCaller.WithRoom(room))
	if err != nil {
		t.Fatal(err)
	}
	room.isBack(t, "at the end")
	waitFor(t, "the end", func() bool { return b.GetCompletedAt() != nil })
	if sent.Load() != 2 || b.CompletedCount() != 2 || b.FailedCount() != 3 {
		t.Errorf("%d items sent, %d completed, %d failed; want 2, 2 and 3", sent.Load(), b.CompletedCount(), b.FailedCount())
	}
	if status := b.GetStatus(); status != endStatus("completed", 3, 5) {
		t.Errorf("the batch ended %q", status)
	}
	errs := 0
	for _, r := range b.Results {
		if r.Status != "error" {
			continue
		}
		errs++
		if !strings.HasPrefix(r.Error, "The gateway has no memory left for more results of this batch.") || r.Cost != 0 || !r.CostKnown || r.Billable {
			t.Errorf("item %d: %+v", r.Index, r)
		}
	}
	if errs != 3 {
		t.Errorf("%d results are errors, want 3", errs)
	}
}

// With Redis the results are not in memory: no item asks for room, before it starts or later.
// Without it, also with a folder, a batch without room ends with errors.
func TestOnlyWithoutRedisItemsAskForMemory(t *testing.T) {
	eachBatchStorage(t, func(t *testing.T, start func(BatchHandler) (*Processor, Caller), key string) {
		redis := strings.Contains(t.Name(), "shared") || strings.Contains(t.Name(), "replicated")
		var sent atomic.Int32
		p, caller := start(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			sent.Add(1)
			return successHandler(ctx, req)
		})
		room := newTestRoom(t)
		room.over.Store(true)
		if _, err := submitIn(p, caller.WithRoom(room), key, namedRequests(3)); err != nil {
			t.Fatal(err)
		}
		room.isBack(t, "at the end")
		want := int32(0)
		if redis {
			want = 3
		}
		if sent.Load() != want {
			t.Errorf("%d items sent, want %d", sent.Load(), want)
		}
		if asked := room.all.Load() + room.asks.Load(); asked != 0 || redis && room.kept.Load() != 0 {
			t.Errorf("%d items got room, and %d bytes count", asked, room.kept.Load())
		}
	})
}

// The key is revoked while an item waits for its place: that item gives back its memory.
func TestAnItemOfARevokedKeyGivesBackItsMemory(t *testing.T) {
	keys, k := callerTestKeys()
	var sent atomic.Int32
	p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		if sent.Add(1) == 1 {
			keys.Revoke(k.ID)
		}
		return successHandler(ctx, req)
	}, WithKeyStore(keys, true))
	t.Cleanup(p.Stop)
	room := newTestRoom(t)
	b, err := p.SubmitFor(namedRequests(3), 1, "", apiKeyTestCaller(t, p, k).WithRoom(room))
	if err != nil {
		t.Fatal(err)
	}
	room.isBack(t, "at the end")
	if started := room.all.Load(); sent.Load() != 1 || started < 2 || room.runs.Load() != 0 {
		t.Errorf("%d items sent, %d started and %d still count; want 1, at least 2 and none (%s)", sent.Load(), started, room.runs.Load(), b.GetStatus())
	}
}
