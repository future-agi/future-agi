package scheduled

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A request the gateway refused for its tool settings fails the same way on every
// attempt, so the job fails at once; an ordinary failure, and an upstream error that
// merely carries the same code, are still re-queued.
func TestExecuteJobDoesNotRequeueAToolRefusal(t *testing.T) {
	for _, tc := range []struct {
		name        string
		err         error
		wantStatus  string
		wantAttempt int
	}{
		{"refusal", models.ErrToolRefusal("invalid_tool_choice", "unsupported tool_choice"), StatusFailed, 1},
		{"wrapped refusal", fmt.Errorf("run: %w", models.ErrToolRefusal("unsupported_tool_policy", "x")), StatusFailed, 1},
		{"same code from upstream", models.ErrBadRequest("invalid_tool_choice", "x"), StatusPending, 1},
		{"ordinary failure", errors.New("upstream down"), StatusPending, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := NewScheduler(NewMemoryStore(10), func(json.RawMessage) (json.RawMessage, error) { return nil, tc.err }, 0, time.Hour, 1, false)
			t.Cleanup(s.Stop)
			job := &ScheduledJob{ID: "sched-synthetic", Status: StatusRunning, MaxAttempts: 3, Request: json.RawMessage(`{}`)}

			s.executeJob(job)

			if job.Status != tc.wantStatus || job.Attempts != tc.wantAttempt {
				t.Errorf("status = %q attempts = %d, want %q %d", job.Status, job.Attempts, tc.wantStatus, tc.wantAttempt)
			}
		})
	}
}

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
