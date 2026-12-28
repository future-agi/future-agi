package a2a

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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
	caller           CallerFunc
	maxBodySize      int64
	ownerID          string
	leaseTTL         time.Duration
	done             chan struct{}
	closeOnce        sync.Once
	subCtx           context.Context
	subCancel        context.CancelFunc
	wg               sync.WaitGroup
}

// Caller is the API key a request was authenticated with. A task records the
// Caller that created it: the task belongs to that key's org.
type Caller struct {
	KeyID string
	OrgID string // "" for a key with no org, a license-authorized request, or auth off
}

// CallerFunc returns the Caller of an A2A request. ok is false when the
// request carries no authenticated caller although auth is on: such a request
// is refused, never served as a caller with no org.
type CallerFunc func(r *http.Request) (caller Caller, ok bool)

// singleTenant is the CallerFunc of a server built without WithCaller (auth
// off): every request is the same caller with no org.
func singleTenant(*http.Request) (Caller, bool) { return Caller{}, true }

type ChatCompletionExecutor func(ctx context.Context, authHeader string, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error)

// syncTaskStore is a thread-safe, copy-on-write task store backed by either
// process memory or Redis. It never shares a *Task with a caller: Store saves
// a copy and every read returns one, so a background execution, a cancel and a
// response encoder each work on their own copy and meet only under mu.
type syncTaskStore struct {
	mu    sync.RWMutex
	store *TaskStore
	redis *redisTaskStore
}

func newSyncTaskStore() *syncTaskStore {
	return &syncTaskStore{store: NewTaskStore()}
}

func (s *syncTaskStore) Shared() bool {
	return s.redis != nil
}

func (s *syncTaskStore) Store(task *Task) {
	_ = s.StoreErr(task)
}

func (s *syncTaskStore) StoreErr(task *Task) error {
	snapshot := cloneTask(task)
	if s.redis != nil {
		return s.redis.store(snapshot)
	}
	s.mu.Lock()
	s.store.Store(snapshot)
	s.mu.Unlock()
	return nil
}

func (s *syncTaskStore) ClaimLease(task *Task, owner string, leaseTTL time.Duration) (taskLease, error) {
	snapshot := task.clone()
	if s.redis != nil {
		return s.redis.claimLease(snapshot, owner, leaseTTL)
	}
	s.mu.Lock()
	s.store.Store(snapshot)
	s.mu.Unlock()
	return taskLease{}, nil
}

// StoreResult saves the outcome of a task's execution unless the stored task
// is already canceled: a cancel is final, so a result that loses the race
// with it is dropped.
func (s *syncTaskStore) StoreResult(task *Task) {
	s.StoreUnlessCanceled(task)
}

// StoreUnlessCanceled stores task unless the stored copy was already
// canceled, so a worker that finishes after tasks/cancel cannot undo it.
func (s *syncTaskStore) StoreUnlessCanceled(task *Task) {
	_ = s.StoreUnlessCanceledErr(context.Background(), task, taskLease{}, func() {})
}

// StoreUnlessCanceledErr saves task in the shared store and ends lease. It calls
// stopRenewal between the turn of the task, for which it can wait, and the save.
func (s *syncTaskStore) StoreUnlessCanceledErr(ctx context.Context, task *Task, lease taskLease, stopRenewal func()) error {
	snapshot := cloneTask(task)
	if s.redis != nil {
		return s.redis.storeUnlessCanceled(ctx, snapshot, lease, stopRenewal)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if existing, ok := s.store.Get(task.ID); ok && existing.Status.State == TaskStatusCanceled {
		return nil
	}
	s.store.Store(snapshot)
	return nil
}

// CancelForCaller marks a stored task canceled, whatever its state, and returns a
// copy, but only for the key and org that created it. Another key's or org's task
// is reported missing, exactly like an unknown id, and is left unchanged; a caller
// with no org or key reaches only tasks created with the same empty owner.
func (s *syncTaskStore) CancelForCaller(id string, caller Caller) (*Task, bool) {
	task, ok, _ := s.CancelForCallerErr(context.Background(), id, caller)
	return task, ok
}

func (s *syncTaskStore) CancelForCallerErr(ctx context.Context, id string, caller Caller) (*Task, bool, error) {
	if id == "" {
		return nil, false, nil
	}
	if s.redis != nil {
		return s.redis.cancelTaskForCaller(ctx, id, caller)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	cur, ok := s.store.Get(id)
	if !ok || cur.owner != caller {
		return nil, false, nil
	}
	canceled := cloneTask(cur)
	canceled.Status = TaskStatus{
		State:   TaskStatusCanceled,
		Message: []MessagePart{{Type: "text", Text: "Task canceled"}},
	}
	s.store.Store(canceled)
	return cloneTask(canceled), true, nil
}

// GetForCaller returns a copy of the task only to the key and org that created it.
// Another key's or org's task is reported missing, exactly like an unknown id; a
// caller with no org or key reaches only tasks created with the same empty owner.
func (s *syncTaskStore) GetForCaller(id string, caller Caller) (*Task, bool) {
	task, ok, _ := s.GetForCallerErr(context.Background(), id, caller)
	return task, ok
}

func (s *syncTaskStore) GetForCallerErr(ctx context.Context, id string, caller Caller) (*Task, bool, error) {
	if id == "" {
		return nil, false, nil
	}
	if s.redis != nil {
		task, ok, err := s.redis.get(ctx, id)
		if err != nil || !ok || task.owner != caller {
			return nil, false, err
		}
		return task, true, nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	task, ok := s.store.Get(id)
	if !ok || task.owner != caller {
		return nil, false, nil
	}
	return cloneTask(task), true, nil
}

// CancelForOrg marks a stored task canceled for orgID (matching any key in orgID).
// Deprecated: prefer CancelForCaller for per-key isolation.
func (s *syncTaskStore) CancelForOrg(id, orgID string) (*Task, bool) {
	task, ok, _ := s.CancelForOrgErr(id, orgID)
	return task, ok
}

func (s *syncTaskStore) CancelForOrgErr(id, orgID string) (*Task, bool, error) {
	if id == "" {
		return nil, false, nil
	}
	if s.redis != nil {
		return s.redis.cancelTaskForOrg(id, orgID)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	cur, ok := s.store.Get(id)
	if !ok || cur.owner.OrgID != orgID {
		return nil, false, nil
	}
	canceled := cloneTask(cur)
	canceled.Status = TaskStatus{
		State:   TaskStatusCanceled,
		Message: []MessagePart{{Type: "text", Text: "Task canceled"}},
	}
	s.store.Store(canceled)
	return cloneTask(canceled), true, nil
}

// GetForOrg returns a copy of the task to any caller in orgID.
// Deprecated: prefer GetForCaller for per-key isolation.
func (s *syncTaskStore) GetForOrg(id, orgID string) (*Task, bool) {
	task, ok, _ := s.GetForOrgErr(id, orgID)
	return task, ok
}

func (s *syncTaskStore) GetForOrgErr(id, orgID string) (*Task, bool, error) {
	if id == "" {
		return nil, false, nil
	}
	if s.redis != nil {
		task, ok, err := s.redis.get(context.Background(), id)
		if err != nil || !ok || task.owner.OrgID != orgID {
			return nil, false, err
		}
		return task, true, nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	task, ok := s.store.Get(id)
	if !ok || task.owner.OrgID != orgID {
		return nil, false, nil
	}
	return cloneTask(task), true, nil
}

func (s *syncTaskStore) Get(id string) (*Task, bool) {
	task, ok, _ := s.GetErr(id)
	return task, ok
}

func (s *syncTaskStore) GetErr(id string) (*Task, bool, error) {
	if s.redis != nil {
		return s.redis.get(context.Background(), id)
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	task, ok := s.store.Get(id)
	if !ok {
		return nil, false, nil
	}
	return cloneTask(task), true, nil
}

// CancelErr transitions a non-completed task to canceled atomically and returns
// its snapshot.
func (s *syncTaskStore) CancelErr(id string) (*Task, bool, error) {
	if s.redis != nil {
		return s.redis.cancelTask(id)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	task, ok := s.store.Get(id)
	if !ok {
		return nil, false, nil
	}
	if task.Status.State != TaskStatusCompleted {
		task.Status = TaskStatus{
			State:   TaskStatusCanceled,
			Message: []MessagePart{{Type: "text", Text: "Task canceled"}},
		}
	}
	return cloneTask(task), true, nil
}

// cloneTask copies every slice a writer could replace or modify. Raw JSON
// fields are never modified in place, so the copy shares them.
func cloneTask(task *Task) *Task {
	c := *task
	c.Status.Message = slices.Clone(task.Status.Message)
	c.Artifacts = slices.Clone(task.Artifacts)
	for i := range c.Artifacts {
		c.Artifacts[i].Parts = slices.Clone(c.Artifacts[i].Parts)
	}
	c.History = slices.Clone(task.History)
	for i := range c.History {
		c.History[i].Parts = slices.Clone(c.History[i].Parts)
	}
	return &c
}

func (s *syncTaskStore) Cleanup(maxAge time.Duration) {
	if s.redis != nil {
		return
	}
	s.mu.Lock()
	s.store.Cleanup(maxAge)
	s.mu.Unlock()
}

const defaultMaxBodySize int64 = 50 * 1024 * 1024

// NewServer creates an A2A server.
// If engine and providerRegistry are provided, message/send routes through the
// full pipeline (pre-plugins → provider call → post-plugins). Otherwise it
// falls back to a simple echo for testing.
func NewServer(cardCfg CardConfig, registry *Registry, opts ...ServerOption) *Server {
	subCtx, subCancel := context.WithCancel(context.Background())
	s := &Server{
		cardGen:     NewCardGenerator(cardCfg),
		registry:    registry,
		tasks:       newSyncTaskStore(),
		caller:      singleTenant,
		maxBodySize: defaultMaxBodySize,
		ownerID:     generateOwnerID(),
		leaseTTL:    defaultLeaseTTL,
		done:        make(chan struct{}),
		subCtx:      subCtx,
		subCancel:   subCancel,
	}
	for _, opt := range opts {
		opt(s)
	}

	if s.tasks.Shared() {
		s.wg.Add(1)
		go func() {
			defer s.wg.Done()
			s.tasks.redis.subscribeCancels(s.subCtx, s.cancelLocalTask)
		}()
	} else {
		// Background cleanup every 10 minutes.
		s.wg.Add(1)
		go func() {
			defer s.wg.Done()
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
	}

	return s
}

// HandleAgentCard serves GET /.well-known/agent.json.
func (s *Server) HandleAgentCard(w http.ResponseWriter, r *http.Request) {
	s.cardGen.HandleAgentCard(w, r)
}

// HandleMessage handles POST /a2a — the main A2A JSON-RPC endpoint.
func (s *Server) HandleMessage(w http.ResponseWriter, r *http.Request) {
	caller, ok := s.caller(r)
	if !ok {
		writeA2AUnauthorized(w)
		return
	}

	if r.Body == nil {
		writeA2AError(w, nil, mcp.ErrCodeParse, "invalid JSON: empty body")
		return
	}

	limit := s.maxBodySize
	if limit <= 0 {
		limit = defaultMaxBodySize
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil {
		if middleware.AnsweredBodyWithoutRoom(w, r) {
			return
		}
		if errors.Is(err, middleware.ErrInFlightBodyBudgetExceeded) {
			writeA2ABodyBudgetExceeded(w)
			return
		}
		writeA2AError(w, nil, mcp.ErrCodeParse, "invalid JSON: "+err.Error())
		return
	}
	if int64(len(body)) > limit {
		writeA2ABodyTooLarge(w, limit)
		return
	}
	if !middleware.RoomForEntries(w, r, "/a2a", func() middleware.CallerChecks { return middleware.NoChecks }, body) {
		return
	}

	var msg mcp.Message
	if err := json.Unmarshal(body, &msg); err != nil {
		writeA2AError(w, nil, mcp.ErrCodeParse, "invalid JSON: "+err.Error())
		return
	}

	if msg.JSONRPC != "2.0" {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidRequest, "expected jsonrpc 2.0")
		return
	}

	switch msg.Method {
	case MethodMessageSend, MethodTasksSend:
		s.handleMessageSend(w, r, &msg, caller)
	case MethodTasksGet:
		s.handleTasksGet(w, r, &msg, caller)
	case MethodTasksCancel:
		s.handleTasksCancel(w, r, &msg, caller)
	default:
		writeA2AError(w, msg.ID, mcp.ErrCodeMethodNotFound, "unknown method: "+msg.Method)
	}
}

// ListAgents serves GET /v1/agents — returns configured external agents.
//
// An agent's URL, as configured or as its card gives it, can carry a
// credential (a query key, userinfo); it is listed with the credential
// redacted (models.RedactCredentials) and every other byte as it was.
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

	result := make([]agentInfo, 0, len(agents))
	for _, a := range agents {
		result = append(result, agentInfo{
			Name:        a.Name,
			URL:         models.RedactCredentials(a.URL),
			Description: a.Description,
			Skills:      a.Skills,
			Healthy:     a.Healthy(),
			Card:        redactCardURL(a.Card()),
		})
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(result)
}

// redactCardURL is card with its URL's credential redacted: card itself when
// its URL has none, else a copy, so the agent's stored card is not changed.
func redactCardURL(card *AgentCard) *AgentCard {
	if card == nil {
		return nil
	}
	redacted := models.RedactCredentials(card.URL)
	if redacted == card.URL {
		return card
	}
	c := *card
	c.URL = redacted
	return &c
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

// WithCaller sets how the server learns who sent a request: the gateway passes
// the identity its KeyAuth recorded. Tasks are scoped to the org it returns.
// Without it every request is the same caller with no org (auth off).
func WithCaller(fn CallerFunc) ServerOption {
	return func(s *Server) {
		if fn != nil {
			s.caller = fn
		}
	}
}

// WithChatCompletionExecutor routes A2A execution through an existing chat-completion path.
func WithChatCompletionExecutor(executor ChatCompletionExecutor) ServerOption {
	return func(s *Server) {
		s.chatExecutor = executor
	}
}

// WithRedisTasks stores A2A tasks in Redis so every gateway replica can read
// and cancel tasks created on any other replica.
func WithRedisTasks(client *redisstate.Client, prefix string) ServerOption {
	return func(s *Server) {
		s.tasks.redis = newRedisTaskStore(client, prefix)
	}
}

// WithMaxBodySize sets the maximum request body size accepted by HandleMessage.
func WithMaxBodySize(limit int64) ServerOption {
	return func(s *Server) {
		if limit > 0 {
			s.maxBodySize = limit
		}
	}
}

// WithLeaseTTL overrides the Redis lease duration for returnImmediately tasks.
func WithLeaseTTL(ttl time.Duration) ServerOption {
	return func(s *Server) {
		if ttl > 0 {
			s.leaseTTL = ttl
		}
	}
}

func (s *Server) handleMessageSend(w http.ResponseWriter, r *http.Request, msg *mcp.Message, caller Caller) {
	var params MessageSendParams
	if err := json.Unmarshal(msg.Params, &params); err != nil {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "invalid message/send params")
		return
	}

	// Create task. It belongs to the caller's org from here on.
	taskID := generateTaskID()
	task := &Task{
		ID: taskID,
		Status: TaskStatus{
			State: TaskStatusWorking,
		},
		History: []Message{params.Message},
		owner:   caller,
	}

	// Extract text from the A2A message.
	var text strings.Builder
	for _, part := range params.Message.Parts {
		if part.Type == "text" {
			if text.Len() > 0 {
				text.WriteByte('\n')
			}
			text.WriteString(part.Text)
		}
	}
	inputText := text.String()

	if inputText == "" {
		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{
			{Type: "text", Text: "No text content in message"},
		}
		if err := s.tasks.StoreErr(task); err != nil {
			writeA2AStoreUnavailable(w, msg.ID, err)
			return
		}
		writeA2AResult(r.Context(), w, msg.ID, task)
		return
	}

	// If pipeline is wired, route through the full plugin pipeline.
	if s.engine != nil && s.providerRegistry != nil {
		traceID, clientIP := requestTraceID(w, r), middleware.ClientIP(r)
		if params.Configuration != nil && params.Configuration.ReturnImmediately {
			lease, err := s.tasks.ClaimLease(task, s.ownerID, s.leaseTTL)
			if err != nil {
				writeA2AStoreUnavailable(w, msg.ID, err)
				return
			}
			ctx, cancel := taskContext(r, traceID, clientIP)
			s.taskCancels.Store(task.ID, cancel)
			// The execution gets its own copy: it writes the result while this
			// handler is still encoding the accepted task. It releases its
			// context when it returns, as the blocking path does.
			authHeader, execTask := r.Header.Get("Authorization"), cloneTask(task)
			s.wg.Add(1)
			go func() {
				defer s.wg.Done()
				defer cancel()
				s.runMessageSendWithPipelineLeased(ctx, authHeader, execTask, inputText, params, lease)
			}()
			// This answer is small. It does not wait: the turns of r are the run's now.
			writeA2AResult(context.Background(), w, msg.ID, task)
			return
		}

		if s.tasks.Shared() {
			if err := s.tasks.StoreErr(task); err != nil {
				writeA2AStoreUnavailable(w, msg.ID, err)
				return
			}
		}
		s.handleMessageSendWithPipeline(w, r, msg, r.Header.Get("Authorization"), traceID, clientIP, task, inputText, params)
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
	if err := s.tasks.StoreErr(task); err != nil {
		writeA2AStoreUnavailable(w, msg.ID, err)
		return
	}
	slog.Info("a2a task completed (echo)", "task_id", task.ID)
	writeA2AResult(r.Context(), w, msg.ID, task)
}

// handleMessageSendWithPipeline converts the A2A message to a ChatCompletionRequest,
// processes it through the full pipeline (pre-plugins → provider → post-plugins),
// and converts the response back to an A2A task.
func (s *Server) handleMessageSendWithPipeline(w http.ResponseWriter, r *http.Request, msg *mcp.Message, authHeader, traceID, clientIP string, task *Task, inputText string, params MessageSendParams) {
	ctx, cancel := taskContext(r, traceID, clientIP)
	defer cancel()
	s.runMessageSendWithPipeline(ctx, authHeader, task, inputText, params)
	writeA2AResult(r.Context(), w, msg.ID, task)
}

// requestTraceID is the trace id of the A2A request r: the one the gateway's
// RequestID middleware set on its response (the caller's x-agentcc-trace-id,
// or one it made), else the caller's header. The task's run carries it.
func requestTraceID(w http.ResponseWriter, r *http.Request) string {
	if id := w.Header().Get("x-agentcc-trace-id"); id != "" {
		return id
	}
	return r.Header.Get("x-agentcc-trace-id")
}

// taskContext is the context a task's run gets: 120 s, apart from the A2A
// request's own context (a return-immediately task outlives it), carrying
// that request's trace id and its client IP (middleware.ClientIP), so the
// task's model call meets the IP rules (ip_acl, a key's allowed_ips) as the
// caller, not as the address of a request the gateway built itself. The large answers of
// the run take the turns of r.
func taskContext(r *http.Request, traceID, clientIP string) (context.Context, context.CancelFunc) {
	ctx := middleware.WithClientIP(models.WithTraceID(context.Background(), traceID), clientIP)
	return context.WithTimeout(answer.WithTurnsOf(ctx, r.Context()), 120*time.Second)
}

func (s *Server) runMessageSendWithPipeline(ctx context.Context, authHeader string, task *Task, inputText string, params MessageSendParams) {
	s.runMessageSendWithPipelineLeased(ctx, authHeader, task, inputText, params, taskLease{})
}

func (s *Server) runMessageSendWithPipelineLeased(ctx context.Context, authHeader string, task *Task, inputText string, params MessageSendParams, lease taskLease) {
	defer s.taskCancels.Delete(task.ID)

	stopHeartbeat := func() {}
	if lease.Fence > 0 && s.tasks.Shared() {
		hbDone := make(chan struct{})
		hbExited := make(chan struct{})
		renewEvery := s.leaseTTL / 3
		if renewEvery < 20*time.Millisecond {
			renewEvery = 20 * time.Millisecond
		}
		go func() {
			defer close(hbExited)
			ticker := time.NewTicker(renewEvery)
			defer ticker.Stop()
			for {
				select {
				case <-hbDone: // not at the end of ctx: the result can still wait for its turn
					return
				case <-ticker.C:
					ok, err := s.tasks.redis.renewLease(lease, s.leaseTTL)
					if err == nil && !ok {
						s.cancelLocalTask(task.ID)
						return
					}
				}
			}
		}()
		var hbOnce sync.Once
		stopHeartbeat = func() {
			hbOnce.Do(func() {
				close(hbDone)
				<-hbExited
			})
		}
		defer stopHeartbeat()
	}

	persist := func() {
		if err := s.tasks.StoreUnlessCanceledErr(ctx, task, lease, stopHeartbeat); err != nil {
			slog.Warn("a2a: failed to persist task state", "task_id", task.ID, "error", err)
		}
	}

	model := s.resolveA2AModel(params)
	if model == "" {
		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{{Type: "text", Text: "A2A request must include metadata.model"}}
		persist()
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
		resp, err := s.chatExecutor(ctx, authHeader, req)
		if err != nil {
			if errors.Is(err, context.Canceled) || errors.Is(ctx.Err(), context.Canceled) {
				task.Status.State = TaskStatusCanceled
				task.Status.Message = []MessagePart{{Type: "text", Text: "Task canceled"}}
				persist()
				return
			}
			task.Status.State = TaskStatusFailed
			task.Status.Message = []MessagePart{{Type: "text", Text: fmt.Sprintf("Pipeline error: %s", models.RedactSecrets(err.Error()))}}
			persist()
			return
		}
		answer.InTurn(ctx, 0, func() { s.finishTaskFromResponse(task, resp) })
		persist()
		return
	}

	// Acquire RequestContext from pool.
	rc := models.AcquireRequestContext()
	defer rc.Release()

	// The run's own ids, as the RequestID middleware gives a request: a new
	// request id, and the trace id of the A2A request that started the task
	// (one of its own when that request had none).
	rc.RequestID = middleware.NewID()
	rc.TraceID = models.GetTraceID(ctx)
	if rc.TraceID == "" {
		rc.TraceID = middleware.NewID()
	}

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
			{Type: "text", Text: fmt.Sprintf("No provider for model %q: %s", model, models.RedactSecrets(err.Error()))},
		}
		persist()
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
			persist()
			slog.Info("a2a task canceled", "task_id", task.ID)
			return
		}

		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{{Type: "text", Text: fmt.Sprintf("Pipeline error: %s", rc.RedactForLog(err.Error()))}}
		persist()
		slog.Warn("a2a: pipeline error", "task_id", task.ID, "error", rc.LoggedError(err))
		return
	}
	// An output check that withheld the answer (a guardrail's block) dropped
	// it and recorded its error: the task fails with that error, as a task
	// through the chat executor does, not as a provider that sent nothing.
	if apiErr := models.WithheldAnswerError(rc); apiErr != nil {
		task.Status.State = TaskStatusFailed
		task.Status.Message = []MessagePart{{Type: "text", Text: fmt.Sprintf("Pipeline error: %s", rc.LoggedError(apiErr))}}
		persist()
		slog.Warn("a2a: an output check withheld the answer", "task_id", task.ID, "error", rc.LoggedError(apiErr))
		return
	}

	answer.InTurn(ctx, 0, func() { s.finishTaskFromResponse(task, rc.Response) })

	persist()
	slog.Info("a2a task completed (pipeline)", "task_id", task.ID, "model", model, "provider", rc.Provider)
}

func (s *Server) finishTaskFromResponse(task *Task, resp *models.ChatCompletionResponse) {
	if resp != nil && len(resp.Choices) > 0 {
		responseText := models.AnswerText(resp.Choices[0].Message.Content)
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

func (s *Server) handleTasksGet(w http.ResponseWriter, r *http.Request, msg *mcp.Message, caller Caller) {
	var params TaskGetParams
	if err := json.Unmarshal(msg.Params, &params); err != nil {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "invalid tasks/get params")
		return
	}

	// Another key's or org's task answers "task not found", the same as an unknown id.
	task, ok, err := s.tasks.GetForCallerErr(r.Context(), params.TaskID, caller)
	if err != nil {
		writeA2AStoreUnavailable(w, msg.ID, err)
		return
	}
	if !ok {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "task not found")
		return
	}

	writeA2AResult(r.Context(), w, msg.ID, task)
}

func (s *Server) handleTasksCancel(w http.ResponseWriter, r *http.Request, msg *mcp.Message, caller Caller) {
	var params TaskCancelParams
	if err := json.Unmarshal(msg.Params, &params); err != nil {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "invalid tasks/cancel params")
		return
	}

	// Another key's or org's task answers "task not found", the same as an unknown id,
	// and is neither cancelled nor changed.
	task, ok, err := s.tasks.CancelForCallerErr(r.Context(), params.TaskID, caller)
	if err != nil {
		writeA2AStoreUnavailable(w, msg.ID, err)
		return
	}
	if !ok {
		writeA2AError(w, msg.ID, mcp.ErrCodeInvalidParams, "task not found")
		return
	}
	// The task is already marked canceled, so whatever the stopped execution
	// stores from here on is dropped by StoreResult.
	if task.Status.State == TaskStatusCanceled {
		s.cancelLocalTask(task.ID)
	}
	writeA2AResult(r.Context(), w, msg.ID, task)
}

func (s *Server) cancelLocalTask(id string) {
	if cancelFn, ok := s.taskCancels.Load(id); ok {
		cancelFn.(context.CancelFunc)()
	}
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

// Close stops background goroutines cleanly. Idempotent.
func (s *Server) Close() {
	s.closeOnce.Do(func() {
		s.subCancel()
		close(s.done)
	})
}

// Drain stops background subscribers and waits for active returnImmediately
// task workers to persist their state before ctx expires.
func (s *Server) Drain(ctx context.Context) error {
	s.Close()
	done := make(chan struct{})
	go func() {
		s.wg.Wait()
		close(done)
	}()
	select {
	case <-done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Registry returns the agent registry.
func (s *Server) Registry() *Registry {
	return s.registry
}

// writeA2AResult answers with task. The client gets it after the turn for its text.
func writeA2AResult(ctx context.Context, w http.ResponseWriter, id json.RawMessage, task *Task) {
	size := 0
	for _, a := range task.Artifacts {
		for _, p := range a.Parts {
			size += len(p.Text) + len(p.Data)
		}
	}
	var body bytes.Buffer
	var err error
	answer.InTurn(ctx, size, func() {
		var resp *mcp.Message
		if resp, err = mcp.NewResponse(id, task); err == nil {
			_ = json.NewEncoder(&body).Encode(resp)
		}
	})
	if err != nil {
		writeA2AError(w, id, mcp.ErrCodeInternal, "failed to marshal result")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(body.Bytes())
}

// writeA2AUnauthorized answers a request that carries no authenticated caller
// although auth is on. The gateway's KeyAuth refuses such a request before it
// gets here; this is the last line. The request has not been parsed, so the
// JSON-RPC error carries a null id.
func writeA2AUnauthorized(w http.ResponseWriter) {
	w.Header().Set("WWW-Authenticate", models.BearerChallenge)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusUnauthorized)
	json.NewEncoder(w).Encode(mcp.NewErrorResponse(json.RawMessage("null"), mcp.ErrCodeInvalidRequest, "Invalid or missing API key"))
}

func writeA2ABodyTooLarge(w http.ResponseWriter, limit int64) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusRequestEntityTooLarge)
	json.NewEncoder(w).Encode(mcp.NewErrorResponse(
		json.RawMessage("null"),
		mcp.ErrCodeInvalidRequest,
		fmt.Sprintf("request body exceeds maximum size of %d bytes", limit),
	))
}

func writeA2ABodyBudgetExceeded(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Retry-After", "1")
	w.WriteHeader(http.StatusServiceUnavailable)
	json.NewEncoder(w).Encode(map[string]any{
		"error": map[string]any{
			"message": "Gateway in-flight request body limit exceeded; please retry after backoff",
			"type":    models.ErrTypeServer,
			"code":    "server_overloaded",
		},
	})
}

func writeA2AError(w http.ResponseWriter, id json.RawMessage, code int, message string) {
	resp := mcp.NewErrorResponse(id, code, message)
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

func writeA2AStoreUnavailable(w http.ResponseWriter, id json.RawMessage, err error) {
	if errors.Is(err, ErrPayloadTooLarge) {
		resp := mcp.NewErrorResponse(id, mcp.ErrCodeInvalidParams, ErrPayloadTooLarge.Error())
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusRequestEntityTooLarge)
		json.NewEncoder(w).Encode(resp)
		return
	}
	slog.Warn("a2a task store unavailable", "error", err)
	resp := mcp.NewErrorResponse(id, mcp.ErrCodeInternal, "task store unavailable, try again")
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusServiceUnavailable)
	json.NewEncoder(w).Encode(resp)
}

func generateTaskID() string {
	b := make([]byte, 12)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "task-" + hex.EncodeToString(b)
}

func generateOwnerID() string {
	b := make([]byte, 8)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "a2a-" + hex.EncodeToString(b)
}
