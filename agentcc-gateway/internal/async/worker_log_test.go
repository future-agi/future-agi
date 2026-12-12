package async

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// captureDebugLog routes slog's default logger into a buffer at debug level
// for the duration of the test.
func captureDebugLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{
		Level: slog.LevelDebug,
	})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &buf
}

func runFailingJob(t *testing.T, id string, jobErr error) {
	t.Helper()
	s := NewStore()
	s.Put(&Job{
		ID: id, Status: StatusQueued,
		Request: &models.ChatCompletionRequest{Model: "test"},
	})
	w := NewWorker(s, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		return nil, nil, jobErr
	}, 1)
	w.processJob(id)
	if got := s.Get(id); got == nil || got.Status != StatusFailed {
		t.Fatalf("job %s did not fail: %+v", id, got)
	}
}

func TestWorkerFailureLogOmitsProviderKey(t *testing.T) {
	// Fake values, built at runtime.
	shaped := "sk-" + strings.Repeat("a1B2", 8)
	plain := "orgkey" + strings.Repeat("Z9", 10)

	t.Run("api error", func(t *testing.T) {
		buf := captureDebugLog(t)
		runFailingJob(t, "api-error-job", &models.APIError{
			Status:  401,
			Type:    "authentication_error",
			Code:    "invalid_api_key",
			Message: "Incorrect API key provided: " + shaped + " / " + plain,
		})
		out := buf.String()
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
		runFailingJob(t, "plain-error-job",
			errors.New("upstream rejected key "+shaped))
		out := buf.String()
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

	s := NewStore()
	s.Put(&Job{ID: "served-error-job", Status: StatusQueued, Request: &models.ChatCompletionRequest{Model: "test"}})
	w := NewWorker(s, func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		return nil, nil, &models.APIError{
			Status:  401,
			Type:    "authentication_error",
			Code:    "invalid_api_key",
			Message: "invalid key " + configKey + " or " + shaped + " at https://provider.invalid/v1?key=" + shaped,
		}
	}, 1)
	w.processJob("served-error-job")

	job := s.Get("served-error-job")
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
	s.Put(&Job{ID: "org-secret-job", Status: StatusQueued, Request: &models.ChatCompletionRequest{Model: "test"}})
	w := NewWorker(s, func(ctx context.Context, _ *models.ChatCompletionRequest, _ map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		models.AddContextLogSecrets(ctx, orgKey)
		return nil, nil, errors.New("upstream rejected org key " + orgKey)
	}, 1)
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
