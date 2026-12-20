package async

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type lockedLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// captureDebugLog routes slog's default logger into a buffer at debug level
// for the duration of the test.
func captureDebugLog(t *testing.T) *lockedLogBuffer {
	t.Helper()
	var buf lockedLogBuffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{
		Level: slog.LevelDebug,
	})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &buf
}

// waitLogLine returns the captured log once it holds want, or after 5 s. A
// worker stores a job's final status before it logs the outcome
// (logAsyncOutcome), so a test that has seen the status can read the log
// before the line is written.
func waitLogLine(buf *lockedLogBuffer, want string) string {
	deadline := time.Now().Add(5 * time.Second)
	for {
		out := buf.String()
		if strings.Contains(out, want) || time.Now().After(deadline) {
			return out
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func runFailingLogJob(t *testing.T, id string, jobErr error) *Job {
	t.Helper()
	s := NewStore()
	w := NewWorker(s, WorkerConfig{MaxWorkers: 1})
	w.Start()
	t.Cleanup(w.Stop)
	if apiErr := w.Submit(newTestJob(id, "org-a", func(context.Context) (*Execution, error) {
		return &Execution{Provider: "fixture"}, jobErr
	})); apiErr != nil {
		t.Fatalf("submit %s: %v", id, apiErr)
	}
	got := waitDone(t, s, id)
	if got == nil || got.Status != StatusFailed {
		t.Fatalf("job %s did not fail: %+v", id, got)
	}
	return got
}

func TestWorkerFailureLogOmitsProviderKey(t *testing.T) {
	// Fake values, built at runtime.
	shaped := "sk-" + strings.Repeat("a1B2", 8)
	plain := "orgkey" + strings.Repeat("Z9", 10)

	t.Run("api error", func(t *testing.T) {
		buf := captureDebugLog(t)
		runFailingLogJob(t, "api-error-job", &models.APIError{
			Status:  401,
			Type:    "authentication_error",
			Code:    "invalid_api_key",
			Message: "Incorrect API key provided: " + shaped + " / " + plain,
		})
		out := waitLogLine(buf, "async job failed")
		if !strings.Contains(out, "async job failed") {
			t.Fatalf("failure line missing from log output")
		}
		if !strings.Contains(out, "invalid_api_key") {
			t.Fatalf("failure line lost the error code")
		}
		for _, key := range []string{shaped, plain} {
			if strings.Contains(out, key) {
				t.Fatalf("log output contains a provider key (%s...)", key[:4])
			}
		}
	})

	t.Run("plain error", func(t *testing.T) {
		buf := captureDebugLog(t)
		runFailingLogJob(t, "plain-error-job",
			errors.New("upstream rejected key "+shaped))
		out := waitLogLine(buf, "async job failed")
		if !strings.Contains(out, "async job failed") {
			t.Fatalf("failure line missing from log output")
		}
		if strings.Contains(out, shaped) {
			t.Fatalf("log output contains a provider key (%s...)", shaped[:4])
		}
	})
}

// A failed job's error is served from the job store rather than through
// models.WriteError. The served copy keeps the diagnosis without a credential
// the upstream quoted back.
func TestJobResponseErrorOmitsProviderCredential(t *testing.T) {
	configKey := "async-config-credential-" + strings.Repeat("6", 16)
	shaped := "sk-" + strings.Repeat("c3D4", 8)
	models.AddConfigSecrets(configKey)

	job := runFailingLogJob(t, "served-error-job", &models.APIError{
		Status:  401,
		Type:    "authentication_error",
		Code:    "invalid_api_key",
		Message: "invalid key " + configKey + " or " + shaped + " at https://provider.invalid/v1?key=" + shaped,
	})
	if job == nil || job.Error == nil {
		t.Fatal("the job recorded no error")
	}
	served := job.ToResponse().Error
	if served == nil {
		t.Fatal("the response carries no error")
	}
	if strings.Contains(served.Message, configKey) {
		t.Error("the configured credential reached the served error")
	}
	if strings.Contains(served.Message, shaped) {
		t.Error("the key-shaped token reached the served error")
	}
	if !strings.Contains(served.Message, "invalid key") || served.Code != "invalid_api_key" || served.Status != 401 {
		t.Errorf("the served error lost its detail: code=%q status=%d", served.Code, served.Status)
	}
}

func TestWorkerLogAndStoredErrorOmitRequestOrgSecret(t *testing.T) {
	orgKey := "async-org-unshaped-secret-" + strings.Repeat("7", 16)
	buf := captureDebugLog(t)

	s := NewStore()
	s.Put(&Job{
		ID:      "org-secret-job",
		Status:  StatusQueued,
		Request: &models.ChatCompletionRequest{Model: "test"},
		Exec: func(ctx context.Context) (*Execution, error) {
			models.AddContextLogSecrets(ctx, orgKey)
			return &Execution{Provider: "fixture"}, errors.New("upstream rejected org key " + orgKey)
		},
	})
	w := NewWorker(s, WorkerConfig{MaxWorkers: 1})
	w.processJob("org-secret-job")

	out := buf.String()
	if !strings.Contains(out, "async job failed") {
		t.Fatal("failure line missing from log output")
	}
	if strings.Contains(out, orgKey) {
		t.Error("request org secret reached async worker log")
	}
	job := s.Get("org-secret-job")
	if job == nil || job.Error == nil {
		t.Fatal("job recorded no error")
	}
	if strings.Contains(job.Error.Message, orgKey) {
		t.Error("request org secret reached stored async job error")
	}
	if !strings.Contains(job.Error.Message, "upstream rejected org key") {
		t.Errorf("stored async job error lost diagnosis: %q", job.Error.Message)
	}
}

func TestSharedRedisWorkerLogAndStoredErrorOmitRequestOrgSecret(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	orgKey := "async-shared-unshaped-secret-" + strings.Repeat("8", 16)
	buf := captureDebugLog(t)

	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"async:v1:")
	w := NewWorker(store, WorkerConfig{
		MaxWorkers: 1,
		ProviderFn: func(ctx context.Context, _ *models.ChatCompletionRequest, _ map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
			rc := models.AcquireRequestContext()
			rc.AddLogSecrets(orgKey)
			models.AddContextLogSecrets(ctx, rc.LogSecrets()...)
			rc.Release()
			return nil, nil, errors.New("upstream rejected org key " + orgKey)
		},
	})
	w.SetLeaseTiming(5*time.Second, 10*time.Millisecond, time.Second)
	w.Start()
	defer w.Stop()

	now := time.Now()
	job := &Job{
		ID:        GenerateJobID(),
		Status:    StatusQueued,
		OrgID:     "org-shared-log",
		Principal: "org:org-shared-log",
		Request:   &models.ChatCompletionRequest{Model: "test"},
		CreatedAt: now,
		TTL:       time.Minute,
		ExpiresAt: now.Add(time.Hour),
	}
	if apiErr := w.Submit(job); apiErr != nil {
		t.Fatalf("submit %s: %v", job.ID, apiErr)
	}
	got := waitDone(t, store, job.ID)
	if got == nil || got.Status != StatusFailed {
		t.Fatalf("shared job %s did not fail: %+v", job.ID, got)
	}
	if got.Error == nil || strings.Contains(got.Error.Message, orgKey) {
		t.Fatalf("request org secret reached shared async job error: %+v", got.Error)
	}
	if !strings.Contains(got.Error.Message, "upstream rejected org key") {
		t.Errorf("shared async job error lost diagnosis: %q", got.Error.Message)
	}
	out := waitLogLine(buf, "async job failed")
	if !strings.Contains(out, "async job failed") {
		t.Fatalf("failure line missing from log output: %q", out)
	}
	if strings.Contains(out, orgKey) {
		t.Error("request org secret reached shared async worker log")
	}
}
