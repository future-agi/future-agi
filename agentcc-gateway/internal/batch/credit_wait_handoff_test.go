package batch

import (
	"context"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type slowResultStore struct {
	ReplicatedStore
	writeStarted chan struct{}
	allowWrite   chan struct{}
	writes       atomic.Int32
}

func (s *slowResultStore) SetResult(ctx context.Context, l Lease, idx int, r *Result, maxAge time.Duration) error {
	if s.writes.Add(1) == 1 {
		close(s.writeStarted)
		<-s.allowWrite
	}
	return s.ReplicatedStore.SetResult(ctx, l, idx, r, maxAge)
}

func TestBatchHandsPlaceToNextItemBeforeResultWriteCompletes(t *testing.T) {
	forEachStore(t, func(t *testing.T, base ReplicatedStore) {
		store := &slowResultStore{
			ReplicatedStore: base,
			writeStarted:    make(chan struct{}),
			allowWrite:      make(chan struct{}),
		}
		secondStarted := make(chan struct{})
		var calls atomic.Int32
		handler := func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			if calls.Add(1) == 2 {
				close(secondStarted)
			}
			resp, meta, err := successHandler(ctx, req)
			meta[metaCreditPaid] = "true"
			return resp, meta, err
		}

		p := fastReplica(t, handler, store)
		p.creditWait = quickWait
		b, err := p.SubmitWithKeyAs(context.Background(), Caller{OrgID: "org-1"}, "", "", r7Requests(2), 1)
		if err != nil {
			t.Fatal(err)
		}

		select {
		case <-store.writeStarted:
		case <-time.After(5 * time.Second):
			t.Fatal("first item did not reach SetResult")
		}

		// While item 1's SetResult is still blocked, item 2 must already
		// acquire the released concurrency place and enter the handler.
		select {
		case <-secondStarted:
		case <-time.After(2 * time.Second):
			close(store.allowWrite)
			t.Fatal("second item waited for first item's SetResult before starting")
		}

		close(store.allowWrite)
		done := waitDoneFor(t, p, "org-1", b.ID)
		if done.Status != "completed" {
			t.Fatalf("batch status = %q, want completed", done.Status)
		}
	})
}
