package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A job whose answer is too large to store is a job that failed: the GET of its owner is a
// 200, and the 507 is in the job's error.
func TestAsyncResultTooLargeIsAFailedJobInA200(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	h := asyncCallerHandlers()
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := async.NewRedisStore(client, prefix+"async:v1:")
	store.SetMaxPayloadBytes(3000)
	worker := async.NewWorker(store, async.WorkerConfig{MaxWorkers: 1, ProviderFn: func(context.Context, *models.ChatCompletionRequest, map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		return &models.ChatCompletionResponse{ID: strings.Repeat("r", 5000)}, nil, nil
	}})
	worker.SetLeaseTiming(time.Minute, 25*time.Millisecond, time.Minute)
	worker.Start()
	defer worker.Drain(context.Background())
	h.asyncStore, h.asyncWorker = store, worker

	id, now := async.GenerateJobID(), time.Now()
	if err := store.PutErr(&async.Job{
		ID: id, Status: async.StatusQueued, OrgID: "org-a", Principal: "org:org-a", EndpointType: "chat",
		Request: &models.ChatCompletionRequest{Model: "gpt-4o"}, CreatedAt: now, TTL: time.Hour, ExpiresAt: now.Add(2 * time.Hour),
	}); err != nil {
		t.Fatal(err)
	}

	var body map[string]any
	for deadline := time.Now().Add(5 * time.Second); body["status"] != "failed"; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("the job did not fail: %v", body)
		}
		w := httptest.NewRecorder()
		asyncGet(h)(w, asyncCallerRequest(http.MethodGet, id, "synthetic-a"))
		if w.Code != http.StatusOK || w.Header().Get("Content-Type") != "application/json" {
			t.Fatalf("GET = %d %s, want a 200 in JSON: %s", w.Code, w.Header().Get("Content-Type"), w.Body)
		}
		body = nil
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
	}
	for _, field := range []string{"created_at", "started_at", "completed_at", "expires_at"} {
		if at, _ := body[field].(string); at == "" {
			t.Errorf("%s is missing", field)
		}
		delete(body, field)
	}
	want := map[string]any{
		"id": id, "status": "failed", "endpoint_type": "chat",
		"error": map[string]any{
			"Status": 507.0, "Type": "server_error", "Code": "result_too_large",
			"Message": "The job ran, but its result is larger than this gateway can store. Ask for a shorter answer, or send the request without async.",
			"Param":   nil, "Metadata": nil, "RetryAfter": "", "RetryAfterSec": 0.0, "Provider": "", "UpstreamStatus": 0.0, "ProviderStatus": 0.0,
		},
	}
	if !reflect.DeepEqual(body, want) {
		t.Errorf("job = %v\nwant  %v", body, want)
	}

	w := httptest.NewRecorder()
	asyncGet(h)(w, asyncCallerRequest(http.MethodGet, id, "synthetic-b"))
	if w.Code != http.StatusNotFound {
		t.Errorf("another org's GET = %d, want 404", w.Code)
	}
}
