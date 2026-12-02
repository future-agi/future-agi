package scheduled

import (
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

// A job's webhook_url is the API caller's: by default the scheduler refuses
// one on loopback, whether or not private addresses are allowed.
func TestWebhookRefusesLoopbackByDefault(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	t.Cleanup(local.Close)
	job := &ScheduledJob{ID: "sched-synthetic", Status: StatusCompleted, WebhookURL: local.URL}

	for _, allowPrivate := range []bool{false, true} {
		s := NewScheduler(NewMemoryStore(10), nil, 0, 0, 1, allowPrivate)
		t.Cleanup(s.Stop)

		s.fireWebhook(job)
		if n := hits.Load(); n != 0 {
			t.Fatalf("allowPrivate=%v: loopback webhook got %d requests, want 0", allowPrivate, n)
		}

		// The same call with a plain client reaches the server, so the
		// refusal above came from the default client.
		s.SetWebhookClient(&http.Client{Timeout: 5 * time.Second})
		s.fireWebhook(job)
		if n := hits.Swap(0); n != 1 {
			t.Fatalf("allowPrivate=%v: with a plain client the webhook got %d requests, want 1", allowPrivate, n)
		}
	}
}
