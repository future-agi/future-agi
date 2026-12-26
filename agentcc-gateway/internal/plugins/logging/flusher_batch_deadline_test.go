package logging

import (
	"context"
	"testing"
	"time"
)

// A default flusher must give each webhook send the deadline batchContext
// works out for its size. A client timeout below that deadline would cut
// every send off at the client timeout instead, so a large batch the control
// plane is still ingesting would time out and be sent again.
func TestLogFlusher_DefaultClientKeepsProportionalBatchDeadline(t *testing.T) {
	f := NewLogFlusher("http://127.0.0.1:9/webhook", "", time.Second, 5000)
	if f.client.Timeout != 0 && f.client.Timeout < maxBatchTimeout {
		t.Fatalf("client timeout %s is below the largest batch deadline %s", f.client.Timeout, maxBatchTimeout)
	}

	cases := []struct {
		count int
		want  time.Duration
	}{
		{1, minBatchTimeout + timeoutPerRecord},
		{defaultMaxWebhookBatch, minBatchTimeout + time.Duration(defaultMaxWebhookBatch)*timeoutPerRecord},
		{10000, maxBatchTimeout},
	}
	for _, tc := range cases {
		start := time.Now()
		ctx, cancel := f.batchContext(context.Background(), tc.count)
		deadline, ok := ctx.Deadline()
		cancel()
		if !ok {
			t.Fatalf("count %d: send context has no deadline", tc.count)
		}
		got := deadline.Sub(start)
		if got < tc.want-time.Second || got > tc.want+time.Second {
			t.Fatalf("count %d: deadline %s, want about %s", tc.count, got, tc.want)
		}
	}
}

// A parent deadline shorter than the batch's own still wins.
func TestLogFlusher_BatchDeadlineKeepsShorterParentDeadline(t *testing.T) {
	f := NewLogFlusher("http://127.0.0.1:9/webhook", "", time.Second, 5000)
	parent, cancelParent := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancelParent()
	ctx, cancel := f.batchContext(parent, defaultMaxWebhookBatch)
	defer cancel()
	deadline, ok := ctx.Deadline()
	if !ok || time.Until(deadline) > 2*time.Second {
		t.Fatalf("send deadline %v outlives the parent's 2s deadline", time.Until(deadline))
	}
}
