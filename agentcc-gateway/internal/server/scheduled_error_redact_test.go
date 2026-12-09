package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// schedRedactProvider is a registered provider whose chat completion fails
// with the error text keyed by the request's user message.
type schedRedactProvider struct{ errs map[string]string }

func (schedRedactProvider) ID() string { return "synth-up" }
func (p schedRedactProvider) ChatCompletion(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	var content string
	if len(req.Messages) > 0 {
		_ = json.Unmarshal(req.Messages[0].Content, &content)
	}
	if text, ok := p.errs[content]; ok {
		return nil, errors.New(text)
	}
	return nil, fmt.Errorf("schedRedactProvider: no error for %q", content)
}
func (schedRedactProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	errs := make(chan error, 1)
	errs <- errors.New("schedRedactProvider: not streamed")
	close(errs)
	return nil, errs
}
func (schedRedactProvider) ListModels(context.Context) ([]models.ModelObject, error) { return nil, nil }
func (schedRedactProvider) Close() error                                             { return nil }

// schedWebhookSink collects job webhook bodies by job_id.
type schedWebhookSink struct {
	mu     sync.Mutex
	bodies map[string]string
	got    map[string]chan struct{}
}

func (s *schedWebhookSink) ch(id string) chan struct{} {
	s.mu.Lock()
	defer s.mu.Unlock()
	c, ok := s.got[id]
	if !ok {
		c = make(chan struct{})
		s.got[id] = c
	}
	return c
}

func (s *schedWebhookSink) wait(t *testing.T, id string) string {
	t.Helper()
	select {
	case <-s.ch(id):
	case <-time.After(15 * time.Second):
		t.Fatalf("no webhook for job %s", id)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.bodies[id]
}

// A scheduled job that fails permanently stores the provider's error text as
// job.Error unredacted (scheduler.go executeJob), and that text leaves the
// gateway twice: in GET /v1/scheduled/{id} and in the job's webhook. An
// upstream URL in that text carrying a query key, an access token, a
// user:password, a user-only token or an unparseable query publishes the
// credential to the caller and to the webhook receiver.
func TestScheduledJobErrorRedactsURLSecrets(t *testing.T) {
	const tail = `: dial tcp 10.0.0.1:443: connect: connection refused`
	forms := []struct {
		name, text, secret string
	}{
		{"query_key", `Post "https://provider.invalid/v1/chat?alt=sse&key=SYNTHQK0001"` + tail, "SYNTHQK0001"},
		{"query_access_token", `Post "https://provider.invalid/v1/chat?access_token=SYNTHAT0002"` + tail, "SYNTHAT0002"},
		{"userinfo_user_pass", `Post "https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat"` + tail, "SYNTHPW0003"},
		{"userinfo_user_only_token", `Post "https://SYNTHUT0004@provider.invalid/v1/chat"` + tail, "SYNTHUT0004"},
		{"bad_percent_escape", `Post "https://provider.invalid/v1/chat?q=SYNTHBE0005%zz"` + tail, "SYNTHBE0005"},
	}
	controls := []struct{ name, text string }{
		{"rate_limit_text", `provider error (HTTP 429): rate limit reached, retry in 30s`},
		{"url_without_credentials", `Post "https://provider.invalid/v1/chat": EOF`},
	}

	errs := map[string]string{}
	for _, f := range forms {
		errs[f.name] = f.text
	}
	for _, c := range controls {
		errs[c.name] = c.text
	}

	sink := &schedWebhookSink{bodies: map[string]string{}, got: map[string]chan struct{}{}}
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		var p struct {
			JobID string `json:"job_id"`
		}
		_ = json.Unmarshal(b, &p)
		c := sink.ch(p.JobID)
		sink.mu.Lock()
		if _, dup := sink.bodies[p.JobID]; !dup {
			sink.bodies[p.JobID] = string(b)
			close(c)
		}
		sink.mu.Unlock()
		w.WriteHeader(http.StatusOK)
	}))
	t.Cleanup(hook.Close)

	cfg := config.DefaultConfig()
	cfg.Routing.Scheduled = config.ScheduledConfig{Enabled: true, RetryBackoff: time.Millisecond, WorkerCount: 4}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	registry.RegisterProvider("synth-up", schedRedactProvider{errs: errs}, []string{"synth-model"})
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	// Each job fails on its only attempt, so the failure is permanent.
	now := time.Now()
	for name := range errs {
		body, _ := json.Marshal(models.ChatCompletionRequest{Model: "synth-model", Messages: []models.Message{{Role: "user", Content: json.RawMessage(fmt.Sprintf("%q", name))}}})
		err := srv.handlers.scheduledStore.Create(&scheduled.ScheduledJob{
			ID: "sched-redact-" + name, Status: scheduled.StatusPending, ScheduledAt: now, CreatedAt: now, UpdatedAt: now,
			Request: body, Model: "synth-model", MaxAttempts: 1, WebhookURL: hook.URL,
		})
		if err != nil {
			t.Fatalf("storing job %s: %v", name, err)
		}
	}

	// fetch waits for the job's webhook (sent after the job's last store
	// update), then reads the job through the router.
	fetch := func(t *testing.T, name string) (webhookBody, webhookErr, getBody, getErr string) {
		t.Helper()
		id := "sched-redact-" + name
		webhookBody = sink.wait(t, id)
		var hp struct {
			Status string `json:"status"`
			Error  string `json:"error"`
		}
		if err := json.Unmarshal([]byte(webhookBody), &hp); err != nil {
			t.Fatalf("webhook body is not JSON: %s", webhookBody)
		}
		if hp.Status != scheduled.StatusFailed {
			t.Fatalf("webhook status %q, want failed: %s", hp.Status, webhookBody)
		}
		w := jobRoutesCall(srv, "", "GET", "/v1/scheduled/"+id, "")
		if w.Code != http.StatusOK {
			t.Fatalf("GET /v1/scheduled/%s: status %d, body %s", id, w.Code, w.Body)
		}
		getBody = w.Body.String()
		var job scheduled.ScheduledJob
		if err := json.Unmarshal(w.Body.Bytes(), &job); err != nil {
			t.Fatalf("GET body is not a job: %s", getBody)
		}
		if job.Status != scheduled.StatusFailed {
			t.Fatalf("GET job status %q, want failed: %s", job.Status, getBody)
		}
		return webhookBody, hp.Error, getBody, job.Error
	}

	for _, f := range forms {
		t.Run(f.name, func(t *testing.T) {
			webhookBody, webhookErr, getBody, getErr := fetch(t, f.name)
			if strings.Contains(getBody, f.secret) {
				t.Errorf("GET /v1/scheduled/{id} body carries the credential %s: %s", f.secret, getBody)
			}
			if !strings.Contains(getErr, "provider.invalid") {
				t.Errorf("GET job error lost the host provider.invalid: %q", getErr)
			}
			if strings.Contains(webhookBody, f.secret) {
				t.Errorf("job webhook body carries the credential %s: %s", f.secret, webhookBody)
			}
			if !strings.Contains(webhookErr, "provider.invalid") {
				t.Errorf("webhook error lost the host provider.invalid: %q", webhookErr)
			}
		})
	}
	for _, c := range controls {
		t.Run(c.name, func(t *testing.T) {
			_, webhookErr, _, getErr := fetch(t, c.name)
			if getErr != c.text {
				t.Errorf("GET job error = %q, want unchanged %q", getErr, c.text)
			}
			if webhookErr != c.text {
				t.Errorf("webhook error = %q, want unchanged %q", webhookErr, c.text)
			}
		})
	}
}
