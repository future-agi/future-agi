package a2a

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func newTestA2AServer() *Server {
	return NewServer(CardConfig{
		Name:        "test-agentcc",
		Description: "Test gateway",
		Version:     "1.0",
	}, NewRegistry(nil))
}

func postA2A(t *testing.T, s *Server, msg *mcp.Message) *httptest.ResponseRecorder {
	t.Helper()
	body, _ := json.Marshal(msg)
	req := httptest.NewRequest("POST", "/a2a", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	s.HandleMessage(w, req)
	return w
}

func decodeA2AResponse(t *testing.T, w *httptest.ResponseRecorder) *mcp.Message {
	t.Helper()
	var msg mcp.Message
	if err := json.NewDecoder(w.Body).Decode(&msg); err != nil {
		t.Fatalf("decode: %v, body: %s", err, w.Body.String())
	}
	return &msg
}

func TestAgentCardEndpoint(t *testing.T) {
	s := newTestA2AServer()

	req := httptest.NewRequest("GET", "/.well-known/agent.json", nil)
	w := httptest.NewRecorder()
	s.HandleAgentCard(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}

	var card AgentCard
	if err := json.NewDecoder(w.Body).Decode(&card); err != nil {
		t.Fatal(err)
	}
	if card.Name != "test-agentcc" {
		t.Fatalf("expected test-agentcc, got %s", card.Name)
	}
	if !card.Capabilities.Streaming {
		t.Fatal("expected streaming capability")
	}
}

func TestMessageSend(t *testing.T) {
	s := newTestA2AServer()

	params := MessageSendParams{
		Message: Message{
			Role: "user",
			Parts: []MessagePart{
				{Type: "text", Text: "What is the weather?"},
			},
		},
	}
	paramsData, _ := json.Marshal(params)

	msg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodMessageSend,
		Params:  paramsData,
	}

	w := postA2A(t, s, msg)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}

	resp := decodeA2AResponse(t, w)
	if resp.Error != nil {
		t.Fatalf("unexpected error: %s", resp.Error.Message)
	}

	var task Task
	if err := json.Unmarshal(resp.Result, &task); err != nil {
		t.Fatal(err)
	}
	if task.ID == "" {
		t.Fatal("expected task ID")
	}
	if task.Status.State != TaskStatusCompleted {
		t.Fatalf("expected completed, got %s", task.Status.State)
	}
	if len(task.Artifacts) != 1 {
		t.Fatalf("expected 1 artifact, got %d", len(task.Artifacts))
	}
}

func TestMessageSendEmptyText(t *testing.T) {
	s := newTestA2AServer()

	params := MessageSendParams{
		Message: Message{
			Role:  "user",
			Parts: []MessagePart{{Type: "file", URI: "http://example.com/file.txt"}},
		},
	}
	paramsData, _ := json.Marshal(params)

	msg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodMessageSend,
		Params:  paramsData,
	}

	w := postA2A(t, s, msg)
	resp := decodeA2AResponse(t, w)
	if resp.Error != nil {
		t.Fatal("expected task result, not error")
	}

	var task Task
	json.Unmarshal(resp.Result, &task)
	if task.Status.State != TaskStatusFailed {
		t.Fatalf("expected failed for no text, got %s", task.Status.State)
	}
}

func TestTasksGet(t *testing.T) {
	s := newTestA2AServer()

	// First, send a message to create a task.
	sendParams := MessageSendParams{
		Message: Message{
			Role:  "user",
			Parts: []MessagePart{{Type: "text", Text: "Hello"}},
		},
	}
	sendData, _ := json.Marshal(sendParams)
	sendMsg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodMessageSend,
		Params:  sendData,
	}
	w := postA2A(t, s, sendMsg)
	sendResp := decodeA2AResponse(t, w)
	var createdTask Task
	json.Unmarshal(sendResp.Result, &createdTask)

	// Now get the task.
	getParams := TaskGetParams{TaskID: createdTask.ID}
	getData, _ := json.Marshal(getParams)
	getMsg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  MethodTasksGet,
		Params:  getData,
	}

	w = postA2A(t, s, getMsg)
	resp := decodeA2AResponse(t, w)
	if resp.Error != nil {
		t.Fatalf("unexpected error: %s", resp.Error.Message)
	}

	var task Task
	json.Unmarshal(resp.Result, &task)
	if task.ID != createdTask.ID {
		t.Fatalf("expected %s, got %s", createdTask.ID, task.ID)
	}
}

func TestTasksGetNotFound(t *testing.T) {
	s := newTestA2AServer()

	params := TaskGetParams{TaskID: "nonexistent"}
	data, _ := json.Marshal(params)
	msg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodTasksGet,
		Params:  data,
	}

	w := postA2A(t, s, msg)
	resp := decodeA2AResponse(t, w)
	if resp.Error == nil {
		t.Fatal("expected error for nonexistent task")
	}
}

func TestUnknownMethod(t *testing.T) {
	s := newTestA2AServer()

	msg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  "unknown/method",
	}

	w := postA2A(t, s, msg)
	resp := decodeA2AResponse(t, w)
	if resp.Error == nil {
		t.Fatal("expected error for unknown method")
	}
	if resp.Error.Code != mcp.ErrCodeMethodNotFound {
		t.Fatalf("expected method not found, got %d", resp.Error.Code)
	}
}

func TestInvalidJSON(t *testing.T) {
	s := newTestA2AServer()

	req := httptest.NewRequest("POST", "/a2a", bytes.NewReader([]byte("not json")))
	w := httptest.NewRecorder()
	s.HandleMessage(w, req)

	resp := decodeA2AResponse(t, w)
	if resp.Error == nil {
		t.Fatal("expected parse error")
	}
	if resp.Error.Code != mcp.ErrCodeParse {
		t.Fatalf("expected parse error code, got %d", resp.Error.Code)
	}
}

func TestListAgents(t *testing.T) {
	agents := map[string]AgentConfig{
		"travel": {URL: "http://travel.local", Description: "Travel agent"},
		"code":   {URL: "http://code.local"},
	}
	reg := NewRegistry(agents)
	s := NewServer(CardConfig{Name: "test"}, reg)

	req := httptest.NewRequest("GET", "/v1/agents", nil)
	w := httptest.NewRecorder()
	s.ListAgents(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}

	var result []json.RawMessage
	if err := json.NewDecoder(w.Body).Decode(&result); err != nil {
		t.Fatal(err)
	}
	if len(result) != 2 {
		t.Fatalf("expected 2 agents, got %d", len(result))
	}
}

func TestTasksCancel(t *testing.T) {
	s := newTestA2AServer()

	created := Task{ID: "active", Status: TaskStatus{State: TaskStatusWorking}}
	s.tasks.Store(&created)

	// Cancel it.
	cancelData, _ := json.Marshal(TaskCancelParams{TaskID: created.ID})
	w := postA2A(t, s, &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  MethodTasksCancel,
		Params:  cancelData,
	})

	resp := decodeA2AResponse(t, w)
	if resp.Error != nil {
		t.Fatalf("unexpected error: %s", resp.Error.Message)
	}
	var task Task
	json.Unmarshal(resp.Result, &task)
	if task.Status.State != TaskStatusCanceled {
		t.Fatalf("expected canceled, got %s", task.Status.State)
	}
}

func TestListAgentsConcurrentWithFetchCards(t *testing.T) {
	cardSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(AgentCard{Name: "travel", Version: "1.0"})
	}))
	defer cardSrv.Close()

	reg := NewRegistry(map[string]AgentConfig{
		"travel": {URL: cardSrv.URL, Description: "Travel agent"},
	})
	s := NewServer(CardConfig{Name: "test"}, reg)
	defer s.Close()
	listSrv := httptest.NewServer(http.HandlerFunc(s.ListAgents))
	defer listSrv.Close()

	stop := make(chan struct{})
	var wg sync.WaitGroup
	var sawCard atomic.Bool
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			type agentInfo struct {
				Name string     `json:"name"`
				Card *AgentCard `json:"card"`
			}
			for {
				select {
				case <-stop:
					return
				default:
					resp, err := listSrv.Client().Get(listSrv.URL + "/v1/agents")
					if err != nil {
						t.Errorf("list agents: %v", err)
						return
					}
					var result []agentInfo
					err = json.NewDecoder(resp.Body).Decode(&result)
					resp.Body.Close()
					if resp.StatusCode != http.StatusOK {
						t.Errorf("expected 200, got %d", resp.StatusCode)
						return
					}
					if err != nil {
						t.Errorf("decode: %v", err)
						return
					}
					for _, info := range result {
						if info.Card != nil {
							sawCard.Store(true)
						}
					}
				}
			}
		}()
	}

	for i := 0; i < 20; i++ {
		reg.FetchCards(context.Background())
	}

	deadline := time.Now().Add(2 * time.Second)
	for !sawCard.Load() {
		if time.Now().After(deadline) {
			close(stop)
			wg.Wait()
			t.Fatal("timed out waiting for card in GET /v1/agents")
		}
		time.Sleep(5 * time.Millisecond)
	}

	close(stop)
	wg.Wait()
}

// newPipelineTestA2AServer returns a server that takes the pipeline path, with
// model calls going to executor.
func newPipelineTestA2AServer(t *testing.T, executor ChatCompletionExecutor) *Server {
	t.Helper()
	s := NewServer(CardConfig{Name: "test-agentcc"}, NewRegistry(nil),
		WithPipeline(pipeline.NewEngine(), &providers.Registry{}),
		WithChatCompletionExecutor(executor))
	t.Cleanup(s.Close)
	return s
}

// sendReturnImmediately starts a returnImmediately task and returns the task
// from the message/send response.
func sendReturnImmediately(t *testing.T, s *Server, metadata string) Task {
	t.Helper()
	params := MessageSendParams{
		Message:       Message{Role: "user", Parts: []MessagePart{{Type: "text", Text: "Hello"}}},
		Configuration: &MessageSendConfiguration{ReturnImmediately: true},
	}
	if metadata != "" {
		params.Metadata = json.RawMessage(metadata)
	}
	data, _ := json.Marshal(params)
	resp := decodeA2AResponse(t, postA2A(t, s, &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodMessageSend,
		Params:  data,
	}))
	if resp.Error != nil {
		t.Fatalf("unexpected send error: %s", resp.Error.Message)
	}
	var task Task
	if err := json.Unmarshal(resp.Result, &task); err != nil {
		t.Fatal(err)
	}
	return task
}

// callTaskMethod calls tasks/get or tasks/cancel, which take the same params,
// and returns the task from the response.
func callTaskMethod(t *testing.T, s *Server, method, taskID string) Task {
	t.Helper()
	data, _ := json.Marshal(TaskGetParams{TaskID: taskID})
	resp := decodeA2AResponse(t, postA2A(t, s, &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  method,
		Params:  data,
	}))
	if resp.Error != nil {
		t.Fatalf("unexpected %s error: %s", method, resp.Error.Message)
	}
	var task Task
	if err := json.Unmarshal(resp.Result, &task); err != nil {
		t.Fatal(err)
	}
	return task
}

// waitForTaskWorker waits until the background worker for taskID has returned.
// The worker drops its cancel func only after storing its final state.
func waitForTaskWorker(t *testing.T, s *Server, taskID string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		if _, running := s.taskCancels.Load(taskID); !running {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("worker for task %s did not finish", taskID)
		}
		time.Sleep(time.Millisecond)
	}
}

func TestReturnImmediatelyResponseDoesNotShareTaskWithWorker(t *testing.T) {
	// Without metadata.model the worker fails the task at once, while the
	// handler is still encoding the message/send response.
	s := newPipelineTestA2AServer(t, func(context.Context, Caller, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		t.Error("executor should not be called without a model")
		return nil, nil
	})

	sent := sendReturnImmediately(t, s, "")
	if sent.Status.State != TaskStatusWorking {
		t.Fatalf("message/send state = %q, want %q", sent.Status.State, TaskStatusWorking)
	}

	waitForTaskWorker(t, s, sent.ID)
	if got := callTaskMethod(t, s, MethodTasksGet, sent.ID); got.Status.State != TaskStatusFailed {
		t.Fatalf("tasks/get state = %q, want %q", got.Status.State, TaskStatusFailed)
	}
}

func TestTasksCancelWhileReturnImmediatelyTaskRuns(t *testing.T) {
	started := make(chan struct{})
	s := newPipelineTestA2AServer(t, func(ctx context.Context, _ Caller, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		close(started)
		<-ctx.Done()
		return nil, ctx.Err()
	})

	sent := sendReturnImmediately(t, s, `{"model":"test-model"}`)
	<-started

	// The worker wakes as soon as the cancel func runs and records the
	// cancellation while tasks/cancel is still updating the same task.
	if got := callTaskMethod(t, s, MethodTasksCancel, sent.ID); got.Status.State != TaskStatusCanceled {
		t.Fatalf("tasks/cancel state = %q, want %q", got.Status.State, TaskStatusCanceled)
	}

	waitForTaskWorker(t, s, sent.ID)
	if got := callTaskMethod(t, s, MethodTasksGet, sent.ID); got.Status.State != TaskStatusCanceled {
		t.Fatalf("tasks/get state = %q, want %q", got.Status.State, TaskStatusCanceled)
	}
}

func TestTasksCancelIsNotOverwrittenByLateResult(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	s := newPipelineTestA2AServer(t, func(context.Context, Caller, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		close(started)
		<-release
		return &models.ChatCompletionResponse{Choices: []models.Choice{{
			Message: models.Message{Role: "assistant", Content: json.RawMessage(`"late answer"`)},
		}}}, nil
	})

	sent := sendReturnImmediately(t, s, `{"model":"test-model"}`)
	<-started

	if got := callTaskMethod(t, s, MethodTasksCancel, sent.ID); got.Status.State != TaskStatusCanceled {
		t.Fatalf("tasks/cancel state = %q, want %q", got.Status.State, TaskStatusCanceled)
	}

	// The model call returns a result after the task was canceled.
	close(release)
	waitForTaskWorker(t, s, sent.ID)

	if got := callTaskMethod(t, s, MethodTasksGet, sent.ID); got.Status.State != TaskStatusCanceled {
		t.Fatalf("tasks/get state = %q, want %q", got.Status.State, TaskStatusCanceled)
	}
}

// Start cancellation either alongside the provider's successful return or
// after the worker has committed it. Both callers must see the same winner.
func TestTasksCancelAtCompletion(t *testing.T) {
	for _, phase := range []string{"during", "after"} {
		t.Run(phase, func(t *testing.T) {
			entered, release := make(chan struct{}), make(chan struct{})
			s := newPipelineTestA2AServer(t, func(context.Context, Caller, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
				close(entered)
				select {
				case <-release:
				case <-time.After(5 * time.Second):
					return nil, context.DeadlineExceeded
				}
				return &models.ChatCompletionResponse{Choices: []models.Choice{{
					Message: models.Message{Role: "assistant", Content: json.RawMessage(`"answer"`)},
				}}}, nil
			})
			sent := sendReturnImmediately(t, s, `{"model":"test-model"}`)
			select {
			case <-entered:
			case <-time.After(5 * time.Second):
				t.Fatal("provider not entered")
			}
			close(release)
			var completed Task
			if phase == "after" {
				waitForTaskWorker(t, s, sent.ID)
				completed = callTaskMethod(t, s, MethodTasksGet, sent.ID)
				if completed.Status.State != TaskStatusCompleted {
					t.Fatalf("expected completed task before cancel, got %+v", completed)
				}
			}
			got := callTaskMethod(t, s, MethodTasksCancel, sent.ID)
			if phase == "after" && !reflect.DeepEqual(got, completed) {
				t.Fatalf("late cancel changed completed task: got %+v, want %+v", got, completed)
			}
			waitForTaskWorker(t, s, sent.ID)
			if settled := callTaskMethod(t, s, MethodTasksGet, sent.ID); !reflect.DeepEqual(settled, got) {
				t.Fatalf("cancel result differs from stored task: got %+v, stored %+v", got, settled)
			}
			want := sent
			switch got.Status.State {
			case TaskStatusCanceled:
				want.Status = TaskStatus{State: TaskStatusCanceled, Message: []MessagePart{{Type: "text", Text: "Task canceled"}}}
			case TaskStatusCompleted:
				want.Status = TaskStatus{State: TaskStatusCompleted, Message: []MessagePart{{Type: "text", Text: "Completed via pipeline"}}}
				want.Artifacts = []Artifact{{Name: "response", Parts: []MessagePart{{Type: "text", Text: "answer"}}}}
			default:
				t.Fatalf("unexpected winner: %+v", got)
			}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("inconsistent winner payload: got %+v, want %+v", got, want)
			}
		})
	}
}
