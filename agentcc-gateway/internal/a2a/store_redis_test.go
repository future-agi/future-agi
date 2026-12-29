package a2a

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestTasksNotFoundUsesFixedTextError(t *testing.T) {
	s := newTestA2AServer()
	defer s.Close()

	const probeID = "secret-probe-task-999"
	for _, method := range []string{MethodTasksGet, MethodTasksCancel} {
		data, _ := json.Marshal(TaskGetParams{TaskID: probeID})
		w := postA2A(t, s, &mcp.Message{
			JSONRPC: "2.0",
			ID:      json.RawMessage(`1`),
			Method:  method,
			Params:  data,
		})
		resp := decodeA2AResponse(t, w)
		if resp.Error == nil {
			t.Fatalf("%s: expected error for unknown task", method)
		}
		if resp.Error.Message != "task not found" {
			t.Errorf("%s: error message = %q, want fixed text %q", method, resp.Error.Message, "task not found")
		}
		if strings.Contains(w.Body.String(), probeID) {
			t.Errorf("%s: response echoed caller task ID: %s", method, w.Body.String())
		}
	}
}

func TestTasksStoreUnavailableReturns503(t *testing.T) {
	s := NewServer(CardConfig{Name: "test-a2a"}, NewRegistry(nil), WithRedisTasks(nil, "test:a2a:unavail:"))
	defer s.Close()

	sendParams, _ := json.Marshal(MessageSendParams{
		Message: Message{Role: "user", Parts: []MessagePart{{Type: "text", Text: "hi"}}},
	})
	getParams, _ := json.Marshal(TaskGetParams{TaskID: "task-1"})

	for _, tc := range []struct {
		method string
		params json.RawMessage
	}{
		{MethodMessageSend, sendParams},
		{MethodTasksGet, getParams},
		{MethodTasksCancel, getParams},
	} {
		w := postA2A(t, s, &mcp.Message{
			JSONRPC: "2.0",
			ID:      json.RawMessage(`1`),
			Method:  tc.method,
			Params:  tc.params,
		})
		if w.Code != http.StatusServiceUnavailable {
			t.Errorf("%s: status = %d, want 503; body=%s", tc.method, w.Code, w.Body.String())
		}
		resp := decodeA2AResponse(t, w)
		if resp.Error == nil || resp.Error.Message != "task store unavailable, try again" {
			t.Errorf("%s: error = %+v, want fixed unavailable text", tc.method, resp.Error)
		}
	}
}

func TestRedisTasks_CrossReplicaReadCancelAndRestart(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	a2aPrefix := prefix + "a2a:v1:"

	// 1. Sync echo task created on replica A is visible on replica B and after A restarts.
	replicaA := NewServer(CardConfig{Name: "replica-a"}, NewRegistry(nil), WithRedisTasks(client, a2aPrefix))
	replicaB := NewServer(CardConfig{Name: "replica-b"}, NewRegistry(nil), WithRedisTasks(client, a2aPrefix))
	defer replicaB.Close()

	sendData, _ := json.Marshal(MessageSendParams{
		Message: Message{Role: "user", Parts: []MessagePart{{Type: "text", Text: "ping from A"}}},
	})
	w := postA2A(t, replicaA, &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodMessageSend,
		Params:  sendData,
	})
	sendResp := decodeA2AResponse(t, w)
	if sendResp.Error != nil {
		t.Fatalf("message/send error: %s", sendResp.Error.Message)
	}
	var created Task
	if err := json.Unmarshal(sendResp.Result, &created); err != nil {
		t.Fatal(err)
	}

	// Read on replica B.
	gotB := callTaskMethod(t, replicaB, MethodTasksGet, created.ID)
	if gotB.ID != created.ID || gotB.Status.State != TaskStatusCompleted {
		t.Fatalf("replica B tasks/get = %+v", gotB)
	}

	// Restart replica A -> replica C still reads the task.
	if err := replicaA.Drain(context.Background()); err != nil {
		t.Fatalf("replicaA.Drain: %v", err)
	}
	replicaC := NewServer(CardConfig{Name: "replica-c"}, NewRegistry(nil), WithRedisTasks(client, a2aPrefix))
	defer replicaC.Close()

	gotC := callTaskMethod(t, replicaC, MethodTasksGet, created.ID)
	if gotC.ID != created.ID || gotC.Status.State != TaskStatusCompleted {
		t.Fatalf("replica C tasks/get after restart = %+v", gotC)
	}

	// 2. returnImmediately task on replica A2 cancelled from replica B aborts A2's worker
	// and cannot be overwritten by a late completion.
	started := make(chan struct{})
	canceledObserved := make(chan struct{})
	release := make(chan struct{})
	replicaA2 := NewServer(
		CardConfig{Name: "replica-a2"},
		NewRegistry(nil),
		WithPipeline(pipeline.NewEngine(), &providers.Registry{}),
		WithChatCompletionExecutor(func(ctx context.Context, _ string, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
			close(started)
			select {
			case <-ctx.Done():
				close(canceledObserved)
			case <-time.After(3 * time.Second):
			}
			<-release
			return &models.ChatCompletionResponse{Choices: []models.Choice{{
				Message: models.Message{Role: "assistant", Content: json.RawMessage(`"late"`)},
			}}}, nil
		}),
		WithRedisTasks(client, a2aPrefix),
		WithLeaseTTL(200*time.Millisecond),
	)
	defer replicaA2.Drain(context.Background())

	// Give pub/sub subscriber a moment to register.
	time.Sleep(30 * time.Millisecond)

	sent := sendReturnImmediately(t, replicaA2)
	<-started

	// Replica B sees working state before cancellation.
	workingB := callTaskMethod(t, replicaB, MethodTasksGet, sent.ID)
	if workingB.Status.State != TaskStatusWorking {
		t.Fatalf("replica B working state = %q, want %q", workingB.Status.State, TaskStatusWorking)
	}

	// Cancel from replica B.
	canceledB := callTaskMethod(t, replicaB, MethodTasksCancel, sent.ID)
	if canceledB.Status.State != TaskStatusCanceled {
		t.Fatalf("replica B cancel state = %q, want %q", canceledB.Status.State, TaskStatusCanceled)
	}

	select {
	case <-canceledObserved:
	case <-time.After(3 * time.Second):
		t.Fatal("replica A2 worker context was not canceled after replica B tasks/cancel")
	}

	close(release)
	waitForTaskWorker(t, replicaA2, sent.ID)

	finalC := callTaskMethod(t, replicaC, MethodTasksGet, sent.ID)
	if finalC.Status.State != TaskStatusCanceled {
		t.Fatalf("final state on replica C = %q, want %q", finalC.Status.State, TaskStatusCanceled)
	}
}

func TestRedisTasks_AbandonedTaskFailsAndExpiredLeaseCannotPublish(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	a2aPrefix := prefix + "a2a-lease:v1:"

	store := &syncTaskStore{store: NewTaskStore(), redis: newRedisTaskStore(client, a2aPrefix)}
	task := &Task{
		ID: "task-abandoned-1",
		Status: TaskStatus{
			State: TaskStatusWorking,
		},
	}
	lease, err := store.ClaimLease(task, "worker-crashed", 60*time.Millisecond)
	if err != nil {
		t.Fatalf("ClaimLease: %v", err)
	}

	// While lease is live, task reads as working.
	gotLive, ok, err := store.GetErr(task.ID)
	if err != nil || !ok || gotLive.Status.State != TaskStatusWorking {
		t.Fatalf("live GetErr = (%+v, %v, %v), want working", gotLive, ok, err)
	}

	// Wait for lease to expire without heartbeats (simulating crashed worker).
	time.Sleep(110 * time.Millisecond)

	// A late worker holding the expired lease must NOT publish a completion.
	late := cloneTask(task)
	late.Status = TaskStatus{
		State:   TaskStatusCompleted,
		Message: []MessagePart{{Type: "text", Text: "stale completion"}},
	}
	if err := store.StoreUnlessCanceledErr(t.Context(), late, lease, func() {}); err != ErrLeaseLost {
		t.Fatalf("StoreUnlessCanceledErr with expired lease = %v, want ErrLeaseLost", err)
	}

	// Reading the abandoned task marks it failed.
	gotFailed, ok, err := store.GetErr(task.ID)
	if err != nil || !ok {
		t.Fatalf("abandoned GetErr = (%+v, %v, %v)", gotFailed, ok, err)
	}
	if gotFailed.Status.State != TaskStatusFailed {
		t.Fatalf("abandoned state = %q, want %q", gotFailed.Status.State, TaskStatusFailed)
	}

	// Subsequent late publish still fails and cannot overwrite failed state.
	if err := store.StoreUnlessCanceledErr(t.Context(), late, lease, func() {}); err != ErrLeaseLost {
		t.Fatalf("second late StoreUnlessCanceledErr = %v, want ErrLeaseLost", err)
	}
	gotStillFailed, ok, err := store.GetErr(task.ID)
	if err != nil || !ok || gotStillFailed.Status.State != TaskStatusFailed {
		t.Fatalf("post-late GetErr = (%+v, %v, %v), want failed", gotStillFailed, ok, err)
	}
}

func TestRedisTaskStore_RejectsOversizedPayloadBeforeRedisWrite(t *testing.T) {
	if DefaultMaxPayloadBytes <= 0 || DefaultMaxPayloadBytes >= 50<<20 {
		t.Fatalf("DefaultMaxPayloadBytes = %d, want positive and well below 50 MiB", DefaultMaxPayloadBytes)
	}

	r := newRedisTaskStore(nil, "test:a2a:limit:")
	r.maxPayloadBytes = 256

	redisCalls := 0
	r.exec = func(func(rdb redis.UniversalClient) error) error {
		redisCalls++
		return nil
	}

	oversized := &Task{
		ID: "task-oversized-1",
		Status: TaskStatus{
			State: TaskStatusWorking,
			Message: []MessagePart{
				{Type: "text", Text: strings.Repeat("a", 300)},
			},
		},
	}
	if err := r.store(oversized); !errors.Is(err, ErrPayloadTooLarge) {
		t.Fatalf("store oversized = %v, want ErrPayloadTooLarge", err)
	}
	if _, err := r.claimLease(oversized, "worker-1", time.Second); !errors.Is(err, ErrPayloadTooLarge) {
		t.Fatalf("claimLease oversized = %v, want ErrPayloadTooLarge", err)
	}
	if err := r.storeUnlessCanceled(t.Context(), oversized, taskLease{TaskID: oversized.ID, Owner: "worker-1", Fence: 1}, func() {}); !errors.Is(err, ErrPayloadTooLarge) {
		t.Fatalf("storeUnlessCanceled oversized = %v, want ErrPayloadTooLarge", err)
	}
	if redisCalls != 0 {
		t.Fatalf("oversized A2A payloads made %d Redis calls, want 0", redisCalls)
	}

	rec := httptest.NewRecorder()
	writeA2AStoreUnavailable(rec, json.RawMessage(`1`), ErrPayloadTooLarge)
	if rec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("HTTP status = %d, want %d", rec.Code, http.StatusRequestEntityTooLarge)
	}

	small := &Task{
		ID:     "task-small-1",
		Status: TaskStatus{State: TaskStatusWorking},
	}
	if err := r.store(small); err != nil {
		t.Fatalf("store small = %v, want nil", err)
	}
	if redisCalls != 1 {
		t.Fatalf("in-limit A2A payload made %d Redis calls, want 1", redisCalls)
	}
}
