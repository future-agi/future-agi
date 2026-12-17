package scheduled

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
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
		{"metadata refusal", models.ErrBadRequest("metadata_required", "Missing required property: application"), StatusFailed, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := NewMemoryStore(10)
			s := &Scheduler{store: store, executeAs: func(*ScheduledJob) (json.RawMessage, error) { return nil, tc.err }}
			job := ScheduledJob{ID: "sched-synthetic", Status: StatusRunning, MaxAttempts: 3, Request: json.RawMessage(`{}`)}
			if err := store.Create(&job); err != nil {
				t.Fatal(err)
			}
			attempt := job // A mutation without a store.Update must not pass.
			s.executeJob(&attempt)
			stored, err := store.Get(job.ID)
			if err != nil {
				t.Fatal(err)
			}
			if stored.Status != tc.wantStatus || stored.Attempts != tc.wantAttempt {
				t.Errorf("status = %q attempts = %d, want %q %d", stored.Status, stored.Attempts, tc.wantStatus, tc.wantAttempt)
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

// lockedBuffer is a log destination safe to read while goroutines write.
type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// An upstream's error text can quote a provider credential. A failed job's
// stored error, the webhook body sent to the job's owner and the scheduler's
// log lines all keep the diagnosis without it, whether the credential is a
// configured one with no common key format or a key-shaped token.
func TestFailedJobRecordsNoProviderCredential(t *testing.T) {
	configKey := "operator-config-credential-" + strings.Repeat("4", 16)
	shapedKey := "sk-proj-" + strings.Repeat("Hd7", 12)
	models.AddConfigSecrets(configKey)

	logs := &lockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	bodies := make(chan string, 4)
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		bodies <- string(body)
	}))
	t.Cleanup(hook.Close)

	upstream := "invalid key " + configKey + " or " + shapedKey
	for name, failure := range map[string]error{
		"api error": &models.APIError{Status: 401, Type: models.ErrTypeAuthentication, Code: "provider_authentication_error", Message: upstream},
		"plain":     errors.New(upstream),
	} {
		exec := func(json.RawMessage) (json.RawMessage, error) { return nil, failure }
		s := NewScheduler(NewMemoryStore(10), exec, 0, 0, 1, false)
		s.SetWebhookClient(&http.Client{Timeout: 5 * time.Second})

		// Not in the store, so the scheduler's own loop never picks it up.
		job := &ScheduledJob{ID: "sched-" + strings.ReplaceAll(name, " ", "-"), Status: StatusRunning, MaxAttempts: 2, WebhookURL: hook.URL}
		s.executeJob(job) // retried
		s.executeJob(job) // failed for good; posts the webhook

		var body string
		select {
		case body = <-bodies:
		case <-time.After(5 * time.Second):
			s.Stop()
			t.Fatalf("%s: the webhook was never posted", name)
		}
		s.Stop()

		if job.Status != StatusFailed {
			t.Fatalf("%s: status = %q, want %q", name, job.Status, StatusFailed)
		}
		for sink, text := range map[string]string{"stored error": job.Error, "webhook body": body, "log": logs.String()} {
			if strings.Contains(text, configKey) {
				t.Errorf("%s: the configured credential reached the %s", name, sink)
			}
			if strings.Contains(text, shapedKey) {
				t.Errorf("%s: the key-shaped token reached the %s", name, sink)
			}
		}
		if !strings.Contains(job.Error, "invalid key") || !strings.Contains(body, "invalid key") {
			t.Errorf("%s: the stored error lost its diagnosis: %q", name, job.Error)
		}
		if !strings.Contains(logs.String(), "job failed permanently") {
			t.Errorf("%s: no permanent-failure log line", name)
		}
	}
}

func TestFailedJobAndWebhookOmitRequestOrgSecret(t *testing.T) {
	orgKey := "scheduled-org-unshaped-secret-" + strings.Repeat("5", 16)

	logs := &lockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(prev)

	// Closed local server so webhook delivery fails and logs the delivery error.
	closedSrv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	closedURL := closedSrv.URL + "/hook?token=" + orgKey
	closedSrv.Close()

	store := NewMemoryStore(10)
	s := NewCredentialScheduler(store, func(job *ScheduledJob) (json.RawMessage, error) {
		return nil, errors.New("upstream rejected org key " + orgKey)
	}, time.Minute, time.Millisecond, 1, true)
	defer s.Stop()
	s.SetSecretProvider(func(job *ScheduledJob) []string {
		return []string{orgKey}
	})

	job := &ScheduledJob{
		ID:          "sched-org-secret-job",
		Model:       "gpt-4o",
		Status:      StatusPending,
		MaxAttempts: 2,
		WebhookURL:  closedURL,
		Request:     json.RawMessage(`{"model":"gpt-4o"}`),
	}
	if err := store.Create(job); err != nil {
		t.Fatalf("store.Create: %v", err)
	}
	s.executeJob(job)
	if job.Status != StatusPending {
		t.Fatalf("after attempt 1: status = %q, want %q", job.Status, StatusPending)
	}
	s.executeJob(job)
	if job.Status != StatusFailed {
		t.Fatalf("after attempt 2: status = %q, want %q", job.Status, StatusFailed)
	}

	// Wait briefly for the async fireWebhook failure log line.
	for deadline := time.Now().Add(3 * time.Second); !strings.Contains(logs.String(), "webhook delivery failed"); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("webhook delivery failure was not logged")
		}
	}

	if strings.Contains(job.Error, orgKey) {
		t.Error("request org secret reached stored scheduled job error")
	}
	if !strings.Contains(job.Error, "upstream rejected org key") {
		t.Errorf("stored scheduled job error lost diagnosis: %q", job.Error)
	}
	out := logs.String()
	if strings.Contains(out, orgKey) {
		t.Error("request org secret reached scheduler logs")
	}
	if !strings.Contains(out, "job failed, will retry") || !strings.Contains(out, "job failed permanently") {
		t.Error("expected retry and permanent-failure log lines")
	}
}
