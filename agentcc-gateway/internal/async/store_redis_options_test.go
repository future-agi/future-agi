package async

import (
	"context"
	"net/http"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func queuedJob(req *models.ChatCompletionRequest) *Job {
	now := time.Now()
	return &Job{
		ID: GenerateJobID(), Status: StatusQueued, OrgID: "org-a", Principal: "org:org-a", EndpointType: "chat",
		Request: req, CreatedAt: now, TTL: time.Hour, ExpiresAt: now.Add(2 * time.Hour),
	}
}

// A job can have a fallback policy and no other routing option. The policy is
// not in the JSON of the options, so the record has a field of its own for it.
func TestStoredJobKeepsTheFallbackPolicy(t *testing.T) {
	onTimeout := false
	for name, routing := range map[string]*models.RoutingOptions{
		"disabled": {FallbackPolicy: &models.RequestFallbackPolicy{Disabled: true}},
		"rules": {FallbackPolicy: &models.RequestFallbackPolicy{
			OnStatusCodes: []int{429, 503}, StatusCodesSet: true, OnTimeout: &onTimeout,
		}},
		"none": {Route: "fallback"},
	} {
		t.Run(name, func(t *testing.T) {
			job := queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})
			job.Routing = routing
			raw, err := encodeStoredJob(job)
			if err != nil {
				t.Fatal(err)
			}
			got, err := decodeStoredJob(string(raw))
			if err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(got.Routing, job.Routing) {
				t.Errorf("routing = %+v, want %+v", got.Routing, job.Routing)
			}
		})
	}
}

func waitForEnd(t *testing.T, store *Store, id string) *Job {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(20 * time.Millisecond) {
		job, err := store.GetForPrincipalErr(id, "org:org-a")
		if err != nil {
			t.Fatal(err)
		}
		if job != nil && (job.Status == StatusCompleted || job.Status == StatusFailed) {
			return job
		}
	}
	t.Fatal("the job did not end")
	return nil
}

func TestRedisWorkerRunsWithTheFallbackPolicy(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	store := NewRedisStore(client, prefix+"async:v1:")
	ran := make(chan *models.RoutingOptions, 1)
	worker := NewWorker(store, WorkerConfig{MaxWorkers: 1, ProviderFn: func(ctx context.Context, req *models.ChatCompletionRequest, _ map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
		ran <- RoutingOptionsFromContext(ctx)
		return &models.ChatCompletionResponse{ID: "r", Model: req.Model}, nil, nil
	}})
	worker.SetLeaseTiming(300*time.Millisecond, 25*time.Millisecond, 50*time.Millisecond)
	worker.Start()
	defer worker.Drain(context.Background())

	job := queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o"})
	job.Routing = &models.RoutingOptions{FallbackPolicy: &models.RequestFallbackPolicy{Disabled: true}}
	if err := store.PutErr(job); err != nil {
		t.Fatal(err)
	}
	waitForEnd(t, store, job.ID)
	if got := <-ran; !reflect.DeepEqual(got, job.Routing) {
		t.Errorf("the provider call has routing %+v, want %+v", got, job.Routing)
	}
}

// A request near the limit leaves no room for its answer next to it. The
// answer was paid for, so it is what the record keeps; one that has no room
// even alone fails with the reason, not as an interrupted job.
func TestRedisWorkerKeepsTheAnswerOfALargeRequest(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	for _, tc := range []struct {
		name   string
		answer int
		status JobStatus
		code   string
	}{
		{"answer fits alone", 1500, StatusCompleted, ""},
		{"answer does not fit", 5000, StatusFailed, "result_too_large"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client, prefix := batchtest.RedisNamespace(t, addr)
			store := NewRedisStore(client, prefix+"async:v1:")
			store.SetMaxPayloadBytes(3000)
			worker := NewWorker(store, WorkerConfig{MaxWorkers: 1, ProviderFn: func(_ context.Context, req *models.ChatCompletionRequest, _ map[string]string) (*models.ChatCompletionResponse, map[string]string, error) {
				return &models.ChatCompletionResponse{ID: strings.Repeat("r", tc.answer), Model: req.Model}, nil, nil
			}})
			worker.SetLeaseTiming(300*time.Millisecond, 25*time.Millisecond, 50*time.Millisecond)
			worker.Start()
			defer worker.Drain(context.Background())

			job := queuedJob(&models.ChatCompletionRequest{Model: "gpt-4o", User: strings.Repeat("u", 2000)})
			if err := store.PutErr(job); err != nil {
				t.Fatal(err)
			}
			got := waitForEnd(t, store, job.ID)
			if got.Status != tc.status {
				t.Fatalf("status = %s (error %+v), want %s", got.Status, got.Error, tc.status)
			}
			if tc.code == "" && (got.Response == nil || len(got.Response.ID) != tc.answer) {
				t.Errorf("response = %+v, want the provider's answer", got.Response)
			}
			if tc.code != "" && (got.Error == nil || got.Error.Code != tc.code || got.Error.Status != http.StatusInsufficientStorage) {
				t.Errorf("error = %+v, want 507 %s", got.Error, tc.code)
			}
		})
	}
}
