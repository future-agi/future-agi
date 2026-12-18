package a2a

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A failed task's status message is stored and served on tasks/get; it keeps
// the diagnosis without a provider credential the upstream quoted back.
func TestFailedTaskMessageOmitsProviderCredential(t *testing.T) {
	configKey := "a2a-config-credential-" + strings.Repeat("2", 16)
	shapedKey := "sk-proj-" + strings.Repeat("Vb5", 12)
	models.AddConfigSecrets(configKey)

	executor := func(ctx context.Context, authHeader string, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
		return nil, &models.APIError{Status: 401, Code: "provider_authentication_error", Message: "invalid key " + configKey + " or " + shapedKey}
	}
	s := NewServer(CardConfig{Name: "test"}, NewRegistry(nil), WithChatCompletionExecutor(executor))
	defer s.Close()

	task := &Task{ID: "task-redaction", Status: TaskStatus{State: TaskStatusWorking}}
	s.tasks.Store(task)
	params := MessageSendParams{Metadata: json.RawMessage(`{"model":"gpt-4o"}`)}
	s.runMessageSendWithPipeline(context.Background(), "", task, "hello", params)

	stored, ok := s.tasks.GetForOrg(task.ID, "")
	if !ok {
		t.Fatal("task was not stored")
	}
	if stored.Status.State != TaskStatusFailed || len(stored.Status.Message) == 0 {
		t.Fatalf("task state = %q with %d message parts, want a failed task with a message", stored.Status.State, len(stored.Status.Message))
	}
	text := stored.Status.Message[0].Text
	if strings.Contains(text, configKey) {
		t.Error("the configured credential reached the task message")
	}
	if strings.Contains(text, shapedKey) {
		t.Error("the key-shaped token reached the task message")
	}
	if !strings.Contains(text, "invalid key") {
		t.Errorf("the task message lost its diagnosis: %q", text)
	}
}

// refusingPlugin stops every request before the provider call with err.
type refusingPlugin struct{ err *models.APIError }

func (p refusingPlugin) Name() string  { return "refusing" }
func (p refusingPlugin) Priority() int { return 1 }
func (p refusingPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(p.err)
}
func (p refusingPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// A task failed by the pipeline engine, rather than by a chat executor, keeps
// the diagnosis in its status message without a key-shaped token.
func TestEngineFailedTaskMessageOmitsKeyShapedToken(t *testing.T) {
	shapedKey := "sk-proj-" + strings.Repeat("Zm4", 12)
	remote := false
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"openai": {APIFormat: "openai", BaseURL: "https://api.example.test", APIKey: "operator-key", Models: []string{"engine-model"}, Local: &remote},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	engine := pipeline.NewEngine(refusingPlugin{err: &models.APIError{Status: 401, Code: "provider_authentication_error", Message: "invalid key " + shapedKey}})
	s := NewServer(CardConfig{Name: "test"}, NewRegistry(nil), WithPipeline(engine, registry))
	defer s.Close()

	task := &Task{ID: "task-engine-redaction", Status: TaskStatus{State: TaskStatusWorking}}
	s.tasks.Store(task)
	s.runMessageSendWithPipeline(context.Background(), "", task, "hello", MessageSendParams{Metadata: json.RawMessage(`{"model":"engine-model"}`)})

	stored, ok := s.tasks.GetForOrg(task.ID, "")
	if !ok {
		t.Fatal("task was not stored")
	}
	if stored.Status.State != TaskStatusFailed || len(stored.Status.Message) == 0 {
		t.Fatalf("task state = %q with %d message parts, want a failed task with a message", stored.Status.State, len(stored.Status.Message))
	}
	text := stored.Status.Message[0].Text
	if !strings.HasPrefix(text, "Pipeline error:") {
		t.Fatalf("the task did not fail in the pipeline engine: %q", strings.ReplaceAll(text, shapedKey, "<key>"))
	}
	if strings.Contains(text, shapedKey) {
		t.Error("the key-shaped token reached the task message")
	}
	if !strings.Contains(text, "invalid key") {
		t.Errorf("the task message lost its diagnosis: %q", text)
	}
}

// An agent that quotes back the token the gateway sent it, in an error body
// or a JSON-RPC error, does not get that token into the error the client
// returns; the rest of its text is kept.
func TestClientErrorsOmitConfiguredAgentToken(t *testing.T) {
	agentToken := "a2a-agent-token-" + strings.Repeat("6", 16)
	models.AddConfigSecrets(agentToken)

	for _, tt := range []struct {
		name   string
		status int
		body   string
	}{
		{"error body", http.StatusUnauthorized, `{"detail":"rejected credential ` + agentToken + `"}`},
		{"json-rpc error", http.StatusOK, `{"jsonrpc":"2.0","id":1,"error":{"code":-32001,"message":"rejected credential ` + agentToken + `"}}`},
	} {
		t.Run(tt.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tt.status)
				fmt.Fprint(w, tt.body)
			}))
			defer upstream.Close()

			agent := &Agent{Name: "helper", URL: upstream.URL, Auth: A2AAuth{Type: "bearer", Token: agentToken}}
			client := NewClient(agent)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()

			_, sendErr := client.SendMessage(ctx, TextMessage("user", "hi"))
			_, getErr := client.GetTask(ctx, "task-1")
			for name, err := range map[string]error{"SendMessage": sendErr, "GetTask": getErr} {
				if err == nil {
					t.Errorf("%s succeeded against a failing agent", name)
					continue
				}
				msg := err.Error()
				if strings.Contains(msg, agentToken) {
					t.Errorf("%s error kept the agent token", name)
				}
				if !strings.Contains(msg, "rejected credential") {
					t.Errorf("%s error lost the agent's text: %q", name, strings.ReplaceAll(msg, agentToken, "<token>"))
				}
			}
		})
	}
}

// An error body longer than what the client keeps does not leave the start of
// a configured credential behind where it is cut.
func TestClientErrorBodyOmitsCredentialAcrossTheCut(t *testing.T) {
	agentToken := "a2a-agent-long-body-token-" + strings.Repeat("9", 16)
	models.AddConfigSecrets(agentToken)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusBadRequest)
		// The first 12 characters of the token fall inside the 4096 bytes kept.
		fmt.Fprint(w, strings.Repeat("x", 4084)+agentToken+" rest of the body")
	}))
	defer upstream.Close()

	client := NewClient(&Agent{Name: "helper", URL: upstream.URL, Auth: A2AAuth{Type: "bearer", Token: agentToken}})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err := client.SendMessage(ctx, TextMessage("user", "hi"))
	if err == nil {
		t.Fatal("SendMessage succeeded against a failing agent")
	}
	if strings.Contains(err.Error(), agentToken[:8]) {
		t.Error("the client error kept the start of the agent token")
	}
}

// A failed agent card fetch is logged without the password or query key
// written into the agent's URL.
func TestAgentCardFetchLogOmitsURLCredentials(t *testing.T) {
	password := "a2a-url-password-" + strings.Repeat("7", 12)
	queryKey := "a2a-url-query-key-" + strings.Repeat("8", 12)
	closed := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	addr := closed.Listener.Addr().String()
	closed.Close()

	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })

	r := NewRegistry(map[string]AgentConfig{
		"helper": {URL: "http://agent:" + password + "@" + addr + "?key=" + queryKey},
	})
	r.FetchCards(context.Background())
	agent, _ := r.Get("helper")
	// The fetch logs its failure before it marks the agent unhealthy.
	for deadline := time.Now().Add(10 * time.Second); agent.Healthy(); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the card fetch against a closed server never failed")
		}
	}

	out := logs.String()
	if !strings.Contains(out, "a2a: failed to fetch agent card") {
		t.Fatal("the failed card fetch was not logged")
	}
	masked := strings.NewReplacer(password, "<password>", queryKey, "<query-key>").Replace(out)
	if strings.Contains(out, password) {
		t.Errorf("the card fetch log kept the URL password: %s", masked)
	}
	if strings.Contains(out, queryKey) {
		t.Errorf("the card fetch log kept the URL query key: %s", masked)
	}
}

// The agent list keeps each agent's host and path but not a password or query
// key written into its URL.
func TestListAgentsOmitsURLCredentials(t *testing.T) {
	password := "a2a-list-password-" + strings.Repeat("3", 12)
	queryKey := "a2a-list-query-key-" + strings.Repeat("4", 12)
	s := NewServer(CardConfig{Name: "test"}, NewRegistry(map[string]AgentConfig{
		"helper": {URL: "http://agent:" + password + "@helper.example.test/a2a?key=" + queryKey},
	}))
	defer s.Close()

	w := httptest.NewRecorder()
	s.ListAgents(w, httptest.NewRequest("GET", "/v1/agents", nil))
	body := w.Body.String()
	masked := strings.NewReplacer(password, "<password>", queryKey, "<query-key>").Replace(body)
	if strings.Contains(body, password) {
		t.Errorf("the agent list kept the URL password: %s", masked)
	}
	if strings.Contains(body, queryKey) {
		t.Errorf("the agent list kept the URL query key: %s", masked)
	}
	if !strings.Contains(body, "helper.example.test/a2a") {
		t.Errorf("the agent list lost the agent's host and path: %s", masked)
	}
}

// A request that fails to reach the agent returns an error without the
// password or query key written into the agent's URL.
func TestClientRequestErrorsOmitURLCredentials(t *testing.T) {
	user := "a2a-request-user-" + strings.Repeat("5", 12)
	queryKey := "a2a-request-query-key-" + strings.Repeat("6", 12)
	closed := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	addr := closed.Listener.Addr().String()
	closed.Close()

	client := NewClient(&Agent{Name: "helper", URL: "http://" + user + "@" + addr + "/a2a?key=" + queryKey})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, sendErr := client.SendMessage(ctx, TextMessage("user", "hi"))
	_, getErr := client.GetTask(ctx, "task-1")
	for name, err := range map[string]error{"SendMessage": sendErr, "GetTask": getErr} {
		if err == nil {
			t.Errorf("%s succeeded against a closed server", name)
			continue
		}
		msg := err.Error()
		masked := strings.NewReplacer(user, "<user>", queryKey, "<query-key>").Replace(msg)
		if strings.Contains(msg, user) || strings.Contains(msg, queryKey) {
			t.Errorf("%s error kept a URL credential: %s", name, masked)
		}
		if !strings.Contains(msg, addr) {
			t.Errorf("%s error lost the agent's address: %s", name, masked)
		}
	}
}
