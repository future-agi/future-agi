package a2a

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Server handles incoming A2A requests (other agents sending tasks to Agentcc).
type Server struct {
	cardGen          *CardGenerator
	registry         *Registry
	tasks            *syncTaskStore
	taskCancels      sync.Map
	chatExecutor     ChatCompletionExecutor
	engine           *pipeline.Engine
	providerRegistry *providers.Registry
	done             chan struct{}
}

// ChatCompletionExecutor runs a chat completion on behalf of the A2A caller.
type ChatCompletionExecutor func(ctx context.Context, caller Caller, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)

// Caller is what the chat-completion path needs from the incoming A2A
// request: its credentials and the address it came from, so the address
// rules judge the A2A caller rather than the in-process request.
type Caller struct {
	Authorization string
	RemoteAddr    string   // the TCP peer, host:port
	ForwardedFor  []string // the X-Forwarded-For header lines, as received
}

// callerOf copies the caller's details out of r, so a returnImmediately worker
// can use them after the handler returns.
func callerOf(r *http.Request) Caller {
	return Caller{
		Authorization: r.Header.Get("Authorization"),
		RemoteAddr:    r.RemoteAddr,
		ForwardedFor:  append([]string(nil), r.Header.Values("X-Forwarded-For")...),
	}
}

// syncTaskStore is a thread-safe task store. It keeps its own copy of every
// task and hands out copies, so a returnImmediately worker filling in its task
// never shares memory with tasks/get, tasks/cancel or a response being encoded.
type syncTaskStore struct {
	mu    sync.RWMutex
	store *TaskStore
}

func newSyncTaskStore() *syncTaskStore {
	return &syncTaskStore{store: NewTaskStore()}
}

func (s *syncTaskStore) Store(task *Task) {
	snapshot := task.clone()
	s.mu.Lock()
	s.store.Store(snapshot)
	s.mu.Unlock()
}

// StoreUnlessCanceled stores task unless the stored copy was already
// canceled, so a worker that finishes after tasks/cancel cannot undo it.
func (s *syncTaskStore) StoreUnlessCanceled(task *Task) {
	snapshot := task.clone()
	s.mu.Lock()
	defer s.mu.Unlock()
	if existing, ok := s.store.Get(task.ID); ok && existing.Status.State == TaskStatusCanceled {
		return
	}
	s.store.Store(snapshot)
}

func (s *syncTaskStore) Get(id string) (*Task, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	task, ok := s.store.Get(id)
	if !ok {
		return nil, false
	}
	return task.clone(), true
}

// Update applies fn to the stored task under the write lock and returns a
// copy of the result.
func (s *syncTaskStore) Update(id string, fn func(*Task)) (*Task, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	task, ok := s.store.Get(id)
	if !ok {
		return nil, false
	}
	fn(task)
	return task.clone(), true
}

func (s *syncTaskStore) Cleanup(maxAge time.Duration) {
	s.mu.Lock()
	s.store.Cleanup(maxAge)
	s.mu.Unlock()
}

// NewServer creates an A2A server.
// If engine and providerRegistry are provided, message/send routes through the
// full pipeline (pre-plugins → provider call → post-plugins). Otherwise it
// falls back to a simple echo for testing.
func NewServer(cardCfg CardConfig, registry *Registry, opts ...ServerOption) *Server {
	s := &Server{
		cardGen:  NewCardGenerator(cardCfg),
		registry: registry,
		tasks:    newSyncTaskStore(),
		done:     make(chan struct{}),
	}
	for _, opt := range opts {
		opt(s)
	}

	// Background cleanup every 10 minutes.
	go func() {
		ticker := time.NewTicker(10 * time.Minute)
		defer ticker.Stop()
		for {
			select {
			case <-s.done:
				return
			case <-ticker.C:
				s.tasks.Cleanup(1 * time.Hour)
			}
		}
	}()

	return s
}

// HandleAgentCard serves GET /.well-known/agent.json.
func (s *Server) HandleAgentCard(w http.ResponseWriter, r *http.Request) {
	s.cardGen.HandleAgentCard(w, r)
}

// HandleMessage handles POST /a2a — the main A2A JSON-RPC endpoint.
func (s *Server) HandleMessage(w http.ResponseWriter, r *http.Request) {
	var msg mcp.Message
	if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
		writeA2AError(w, nil, mcp.ErrCodeParse, "invalid JSON: "+err.Error())
		return
	}

	if msg.JSONRPC != "2.0" {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidRequest, "expected jsonrpc 2.0")
		return
	}

	switch msg.Method {
	case MethodMessageSend, MethodTasksSend:
		s.handleMessageSend(w, r, &msg)
	case MethodTasksGet:
		s.handleTasksGet(w, &msg)
	case MethodTasksCancel:
		s.handleTasksCancel(w, &msg)
	default:
		writeA2AError(w, msg.ID, mcp.ErrCodeMethodNotFound, "unknown method: "+msg.Method)
	}
}

// ListAgents serves GET /v1/agents — returns configured external agents.
func (s *Server) ListAgents(w http.ResponseWriter, r *http.Request) {
	agents := s.registry.List()

	type agentInfo struct {
		Name        string     `json:"name"`
		URL         string     `json:"url"`
		Description string     `json:"description,omitempty"`
		Skills      []Skill    `json:"skills,omitempty"`
		Healthy     bool       `json:"healthy"`
		Card        *AgentCard `json:"card,omitempty"`
	}

	// Each agent's URL is listed without a password or query key written
	// into it; those are the operator's.
	result := make([]agentInfo, 0, len(agents))
	for _, a := range agents {
		result = append(result, agentInfo{
			Name:        a.Name,
			URL:         models.RedactCredentials(a.URL),
			Description: a.Description,
			Skills:      a.Skills,
			Healthy:     a.Healthy(),
			Card:        a.Card(),
		})
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(result)
}

// ServerOption configures an A2A server.
type ServerOption func(*Server)

// WithPipeline enables pipeline integration for message/send.
func WithPipeline(engine *pipeline.Engine, providerRegistry *providers.Registry) ServerOption {
	return func(s *Server) {
		s.engine = engine
		s.providerRegistry = providerRegistry
	}
}

// WithChatCompletionExecutor routes A2A execution through an existing chat-completion path.
func WithChatCompletionExecutor(executor ChatCompletionExecutor) ServerOption {
	return func(s *Server) {
		s.chatExecutor = executor
	}
}

func (s *Server) handleMessageSend(w http.ResponseWriter, r *http.Request, msg *mcp.Message) {
	var params MessageSendParams
	if err := json.Unmarshal(msg.Params, &params); err != nil {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "invalid message/send params")
		return
	}

	// Create task.
	taskID := generateTaskID()
	task := &Task{
		ID: taskID,
		Status: TaskStatus{
			State: TaskStatusWorking,
		},
		History: []Message{params.Message},
	}

	// Extract text from the A2A message.
	var inputText string
	for _, part := range params.Message.Parts {
		if part.Type == "text" {
			if inputText != "" {
				inputText += "\n"
			}
			inputText += part.Text
		}
	}

	if inputText == "" {
		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{
			{Type: "text", Text: "No text content in message"},
		}
		s.tasks.Store(task)
		writeA2AResult(w, msg.ID, task)
		return
	}

	// If pipeline is wired, route through the full plugin pipeline.
	if s.engine != nil && s.providerRegistry != nil {
		if params.Configuration != nil && params.Configuration.ReturnImmediately {
			s.tasks.Store(task)
			ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
			s.taskCancels.Store(task.ID, cancel)
			// The worker gets its own copy; task stays with this handler for the response.
			go s.runMessageSendWithPipeline(ctx, callerOf(r), task.clone(), inputText, params)
			writeA2AResult(w, msg.ID, task)
			return
		}

		s.handleMessageSendWithPipeline(w, msg, callerOf(r), task, inputText, params)
		return
	}

	// Fallback: echo back (used in tests without full pipeline).
	task.Status.State = TaskStatusCompleted
	task.Status.Message = []MessagePart{
		{Type: "text", Text: "Task received and processed by Agentcc gateway"},
	}
	task.Artifacts = []Artifact{
		{
			Name:  "response",
			Index: 0,
			Parts: []MessagePart{
				{Type: "text", Text: fmt.Sprintf("Received: %s", inputText)},
			},
		},
	}
	s.tasks.Store(task)
	slog.Info("a2a task completed (echo)", "task_id", task.ID)
	writeA2AResult(w, msg.ID, task)
}

// handleMessageSendWithPipeline converts the A2A message to a ChatCompletionRequest,
// processes it through the full pipeline (pre-plugins → provider → post-plugins),
// and converts the response back to an A2A task.
func (s *Server) handleMessageSendWithPipeline(w http.ResponseWriter, msg *mcp.Message, caller Caller, task *Task, inputText string, params MessageSendParams) {
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()
	s.runMessageSendWithPipeline(ctx, caller, task, inputText, params)
	writeA2AResult(w, msg.ID, task)
}

func (s *Server) runMessageSendWithPipeline(ctx context.Context, caller Caller, task *Task, inputText string, params MessageSendParams) {
	defer s.taskCancels.Delete(task.ID)

	model := s.resolveA2AModel(params)
	if model == "" {
		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{{Type: "text", Text: "A2A request must include metadata.model"}}
		s.tasks.StoreUnlessCanceled(task)
		slog.Warn("a2a: missing metadata.model", "task_id", task.ID)
		return
	}

	// Build OpenAI ChatCompletionRequest.
	contentJSON, _ := json.Marshal(inputText)
	req := &models.ChatCompletionRequest{
		Model: model,
		Messages: []models.Message{
			{Role: "user", Content: contentJSON},
		},
	}

	if s.chatExecutor != nil {
		resp, err := s.chatExecutor(ctx, caller, req)
		if err != nil {
			if errors.Is(err, context.Canceled) || errors.Is(ctx.Err(), context.Canceled) {
				task.Status.State = TaskStatusCanceled
				task.Status.Message = []MessagePart{{Type: "text", Text: "Task canceled"}}
				s.tasks.StoreUnlessCanceled(task)
				return
			}
			task.Status.State = TaskStatusFailed
			// The task is stored and served for as long as it is kept: no
			// credential the upstream quoted back.
			task.Status.Message = []MessagePart{{Type: "text", Text: fmt.Sprintf("Pipeline error: %s", models.RedactSecrets(err.Error()))}}
			s.tasks.StoreUnlessCanceled(task)
			return
		}
		s.finishTaskFromResponse(task, resp)
		s.tasks.StoreUnlessCanceled(task)
		return
	}

	// Acquire RequestContext from pool.
	rc := models.AcquireRequestContext()
	defer rc.Release()

	rc.Model = model
	rc.Request = req
	rc.IsStream = false
	rc.SetMetadata("a2a_task_id", task.ID)
	rc.SetMetadata("a2a_context_id", params.ContextID)
	rc.SetMetadata("endpoint_type", "a2a")

	// Resolve provider.
	provider, err := s.providerRegistry.Resolve(model)
	if err != nil {
		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{
			{Type: "text", Text: fmt.Sprintf("No provider for model %q: %s", model, err.Error())},
		}
		s.tasks.StoreUnlessCanceled(task)
		slog.Warn("a2a: provider resolution failed", "model", model, "error", err)
		return
	}
	rc.Provider = provider.ID()

	// Define provider call function.
	providerCall := func(callCtx context.Context, callRC *models.RequestContext) error {
		resp, err := provider.ChatCompletion(callCtx, callRC.Request)
		if err != nil {
			return err
		}
		callRC.Response = resp
		callRC.ResolvedModel = resp.Model
		return nil
	}

	// Execute pipeline.
	if err := s.engine.Process(ctx, rc, providerCall); err != nil {
		if errors.Is(err, context.Canceled) || errors.Is(ctx.Err(), context.Canceled) {
			task.Status.State = TaskStatusCanceled
			task.Status.Message = []MessagePart{{Type: "text", Text: "Task canceled"}}
			s.tasks.StoreUnlessCanceled(task)
			slog.Info("a2a task canceled", "task_id", task.ID)
			return
		}

		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{{Type: "text", Text: fmt.Sprintf("Pipeline error: %s", rc.RedactForLog(err.Error()))}}
		s.tasks.StoreUnlessCanceled(task)
		slog.Warn("a2a: pipeline error", "task_id", task.ID, "error", rc.LoggedError(err))
		return
	}

	s.finishTaskFromResponse(task, rc.Response)

	s.tasks.StoreUnlessCanceled(task)
	slog.Info("a2a task completed (pipeline)", "task_id", task.ID, "model", model, "provider", rc.Provider)
}

func (s *Server) finishTaskFromResponse(task *Task, resp *models.ChatCompletionResponse) {
	if resp != nil && len(resp.Choices) > 0 {
		var responseText string
		if err := json.Unmarshal(resp.Choices[0].Message.Content, &responseText); err != nil {
			responseText = string(resp.Choices[0].Message.Content)
		}

		task.Status.State = TaskStatusCompleted
		task.Status.Message = []MessagePart{{Type: "text", Text: "Completed via pipeline"}}
		task.Artifacts = []Artifact{{
			Name:  "response",
			Index: 0,
			Parts: []MessagePart{{Type: "text", Text: responseText}},
		}}
		return
	}

	task.Status.State = TaskStatusFailed
	task.Status.Message = []MessagePart{{Type: "text", Text: "No response from provider"}}
}

func (s *Server) handleTasksGet(w http.ResponseWriter, msg *mcp.Message) {
	var params TaskGetParams
	if err := json.Unmarshal(msg.Params, &params); err != nil {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "invalid tasks/get params")
		return
	}

	task, ok := s.tasks.Get(params.TaskID)
	if !ok && params.TaskIDSnake != "" {
		task, ok = s.tasks.Get(params.TaskIDSnake)
	}
	if !ok {
		taskID := params.TaskID
		if taskID == "" {
			taskID = params.TaskIDSnake
		}
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "task not found: "+taskID)
		return
	}

	writeA2AResult(w, msg.ID, task)
}

func (s *Server) handleTasksCancel(w http.ResponseWriter, msg *mcp.Message) {
	var params TaskCancelParams
	if err := json.Unmarshal(msg.Params, &params); err != nil {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "invalid tasks/cancel params")
		return
	}

	task, ok := s.tasks.Get(params.TaskID)
	if !ok && params.TaskIDSnake != "" {
		task, ok = s.tasks.Get(params.TaskIDSnake)
	}
	if !ok {
		taskID := params.TaskID
		if taskID == "" {
			taskID = params.TaskIDSnake
		}
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "task not found: "+taskID)
		return
	}

	id := task.ID
	// Decide under the same lock that publishes the worker's result.
	task, ok = s.tasks.Update(id, func(t *Task) {
		if t.Status.State == TaskStatusCompleted {
			return
		}
		t.Status = TaskStatus{
			State:   TaskStatusCanceled,
			Message: []MessagePart{{Type: "text", Text: "Task canceled"}},
		}
	})
	if !ok {
		// Cleanup dropped the task after the lookup above.
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "task not found: "+id)
		return
	}
	if task.Status.State == TaskStatusCanceled {
		if cancelFn, ok := s.taskCancels.Load(id); ok {
			cancelFn.(context.CancelFunc)()
		}
	}
	writeA2AResult(w, msg.ID, task)
}

func (s *Server) resolveA2AModel(params MessageSendParams) string {
	return extractModelFromMetadata(params.Metadata)
}

func extractModelFromMetadata(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}

	var meta map[string]any
	if err := json.Unmarshal(raw, &meta); err != nil {
		return ""
	}

	model, _ := meta["model"].(string)
	return model
}

// Close stops the background cleanup goroutine.
func (s *Server) Close() {
	close(s.done)
}

// Registry returns the agent registry.
func (s *Server) Registry() *Registry {
	return s.registry
}

func writeA2AResult(w http.ResponseWriter, id json.RawMessage, result interface{}) {
	resp, err := mcp.NewResponse(id, result)
	if err != nil {
		writeA2AError(w, id, mcp.ErrCodeInternal, "failed to marshal result")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

func writeA2AError(w http.ResponseWriter, id json.RawMessage, code int, message string) {
	resp := mcp.NewErrorResponse(id, code, message)
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

func generateTaskID() string {
	b := make([]byte, 12)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "task-" + hex.EncodeToString(b)
}
