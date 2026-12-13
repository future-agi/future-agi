package a2a

// An external agent's URL can carry a credential (a query key, a SAS
// signature, an access token, userinfo), and so can the text an external
// agent fails a task with. What the A2A server writes to its caller carries
// each such URL with the credential redacted and every other byte as it was;
// text with no credential is written byte for byte.
//
// GET /v1/agents through the gateway's router (the configured agent URL) is
// pinned in internal/server (redact_final_a2a_test.go).

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// raCleanURL is a credential-free URL on the same host, the control.
const raCleanURL = "https://provider.invalid/a2a/helper"

// raCases are the URL forms that carry a synthetic credential, with the
// credential value each must not leak.
var raCases = []struct {
	name   string
	url    string
	secret string
}{
	{"key", "https://provider.invalid/a2a/helper?alt=json&key=SYNTHKEYvalue0001", "SYNTHKEYvalue0001"},
	{"sig", "https://provider.invalid/a2a/helper?sv=2024-11-04&sig=SYNTHSIGvalue0002", "SYNTHSIGvalue0002"},
	{"api_key", "https://provider.invalid/a2a/helper?api_key=SYNTHAPIKEYvalue0003", "SYNTHAPIKEYvalue0003"},
	{"access_token", "https://provider.invalid/a2a/helper?access_token=SYNTHACCESSvalue0004", "SYNTHACCESSvalue0004"},
	{"user_pass", "https://svc-account:SYNTHPASSvalue0005@provider.invalid/a2a/helper", "SYNTHPASSvalue0005"},
	{"user_only", "https://SYNTHUSERTOKENvalue0006@provider.invalid/a2a/helper", "SYNTHUSERTOKENvalue0006"},
	{"bad_percent_escape", "https://provider.invalid/a2a/helper?key=SYNTHBADESCvalue0007&q=%zz", "SYNTHBADESCvalue0007"},
}

// raCard is the card agent "helper" serves of itself, at url.
func raCard(url string) *AgentCard {
	return &AgentCard{
		Name:               "helper",
		Description:        "Answers <questions>",
		URL:                url,
		Version:            "2.1.0",
		Capabilities:       AgentCapabilities{Streaming: true},
		Skills:             []Skill{{ID: "qa", Name: "Q&A", Tags: []string{"qa"}}},
		SecuritySchemes:    []SecurityScheme{{Type: "apiKey", Name: "key", In: "query"}},
		DefaultInputModes:  []string{"text"},
		DefaultOutputModes: []string{"text"},
	}
}

// raListedWithCard is GET /v1/agents for one agent, "helper", configured at
// raCleanURL, whose fetched card is card.
func raListedWithCard(t *testing.T, card *AgentCard) string {
	t.Helper()
	reg := NewRegistry(map[string]AgentConfig{"helper": {URL: raCleanURL, Description: "Answers questions"}})
	agent, _ := reg.Get("helper")
	agent.card.Store(card)
	s := NewServer(CardConfig{Name: "gw"}, reg)
	t.Cleanup(s.Close)
	w := httptest.NewRecorder()
	s.ListAgents(w, httptest.NewRequest(http.MethodGet, "/v1/agents", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("status %d, want 200: %s", w.Code, w.Body.String())
	}
	if ct := w.Header().Get("Content-Type"); ct != "application/json" {
		t.Errorf("Content-Type %q, want application/json", ct)
	}
	return w.Body.String()
}

// raListingWithCard is the exact body GET /v1/agents writes for that agent
// with card as its card: the fields in the order and encoding the handler
// writes them.
func raListingWithCard(t *testing.T, card *AgentCard) string {
	t.Helper()
	type agentInfo struct {
		Name        string     `json:"name"`
		URL         string     `json:"url"`
		Description string     `json:"description,omitempty"`
		Healthy     bool       `json:"healthy"`
		Card        *AgentCard `json:"card,omitempty"`
	}
	var buf bytes.Buffer
	if err := json.NewEncoder(&buf).Encode([]agentInfo{{
		Name: "helper", URL: raCleanURL, Description: "Answers questions", Healthy: true, Card: card,
	}}); err != nil {
		t.Fatal(err)
	}
	return buf.String()
}

func TestListAgentsRedactsAgentCardURLCredentials(t *testing.T) {
	t.Run("control_no_credential", func(t *testing.T) {
		card := raCard(raCleanURL)
		if got, want := raListedWithCard(t, card), raListingWithCard(t, raCard(raCleanURL)); got != want {
			t.Errorf("body changed for a card URL with no credential:\n got %q\nwant %q", got, want)
		}
	})
	for _, tc := range raCases {
		t.Run(tc.name, func(t *testing.T) {
			card := raCard(tc.url)
			body := raListedWithCard(t, card)
			if strings.Contains(body, tc.secret) {
				t.Errorf("GET /v1/agents leaks the agent card URL credential %s:\n%s", tc.secret, body)
			}
			if want := raListingWithCard(t, raCard(models.RedactCredentials(tc.url))); body != want {
				t.Errorf("body differs from the listing with only the card URL redacted:\n got %q\nwant %q", body, want)
			}
			if card.URL != tc.url {
				t.Errorf("listing changed the agent's stored card URL to %q", card.URL)
			}
		})
	}
}

// raStatusPrefix and raStatusSuffix surround the URL in the failing agent's
// status text.
const (
	raStatusPrefix = "agent could not reach "
	raStatusSuffix = ": 401 Unauthorized"
)

// raSendTask sends one blocking message/send for model to s and returns the
// task's state and status text, and the whole body.
func raSendTask(t *testing.T, s *Server, model string) (string, string, string) {
	t.Helper()
	params, err := json.Marshal(MessageSendParams{
		Message:  Message{Role: "user", Parts: []MessagePart{{Type: "text", Text: "hi"}}},
		Metadata: json.RawMessage(`{"model":` + strconv.Quote(model) + `}`),
	})
	if err != nil {
		t.Fatal(err)
	}
	body, err := json.Marshal(&mcp.Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodMessageSend, Params: params})
	if err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	s.HandleMessage(w, httptest.NewRequest(http.MethodPost, "/a2a", bytes.NewReader(body)))
	var resp mcp.Message
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil || resp.Error != nil || w.Code != http.StatusOK {
		t.Fatalf("status %d, body %s: %v", w.Code, w.Body.String(), err)
	}
	var task Task
	if err := json.Unmarshal(resp.Result, &task); err != nil {
		t.Fatalf("decoding the task: %v (body %s)", err, w.Body.String())
	}
	var text string
	for _, p := range task.Status.Message {
		text += p.Text
	}
	return task.Status.State, text, w.Body.String()
}

// raFailingAgentServer is an A2A server that runs tasks through its own
// pipeline, with an external agent "helper" (model a2a/helper) that fails
// every task with statusText.
func raFailingAgentServer(t *testing.T, statusText string) *Server {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		task, _ := json.Marshal(Task{ID: "upstream-task-1", Status: TaskStatus{
			State:   TaskStatusFailed,
			Message: []MessagePart{{Type: "text", Text: statusText}},
		}})
		reply, _ := json.Marshal(mcp.Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Result: task})
		w.Header().Set("Content-Type", "application/json")
		w.Write(reply)
	}))
	t.Cleanup(upstream.Close)
	agents := NewRegistry(map[string]AgentConfig{"helper": {URL: upstream.URL}})
	registry, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatal(err)
	}
	registry.RegisterProvider("a2a", NewProvider(agents), []string{"a2a/helper"})
	s := NewServer(CardConfig{Name: "gw"}, agents, WithPipeline(pipeline.NewEngine(), registry))
	t.Cleanup(s.Close)
	return s
}

// The status text an external agent fails a task with reaches the caller of
// this server's task inside its own status text.
func TestPipelineTaskFailedByAgentStatusTextRedactsURLCredentials(t *testing.T) {
	cleanText := raStatusPrefix + raCleanURL + raStatusSuffix
	state, control, _ := raSendTask(t, raFailingAgentServer(t, cleanText), "a2a/helper")
	if state != TaskStatusFailed || !strings.Contains(control, cleanText) {
		t.Fatalf("control: task %q with %q; want failed, carrying the agent's text %q unchanged", state, control, cleanText)
	}
	for _, tc := range raCases {
		t.Run(tc.name, func(t *testing.T) {
			agentText := raStatusPrefix + tc.url + raStatusSuffix
			state, text, body := raSendTask(t, raFailingAgentServer(t, agentText), "a2a/helper")
			if state != TaskStatusFailed {
				t.Errorf("task %q, want %q", state, TaskStatusFailed)
			}
			if strings.Contains(body, tc.secret) {
				t.Errorf("the task leaks the agent's URL credential %s:\n%s", tc.secret, body)
			}
			if want := strings.Replace(control, cleanText, models.RedactCredentials(agentText), 1); text != want {
				t.Errorf("status text\n got %q\nwant %q", text, want)
			}
		})
	}
}

// An error the chat executor fails a task with reaches the caller inside the
// task's status text.
func TestExecutorTaskErrorStatusTextRedactsURLCredentials(t *testing.T) {
	serverFailingWith := func(message string) *Server {
		registry, err := providers.NewRegistry(config.DefaultConfig())
		if err != nil {
			t.Fatal(err)
		}
		s := NewServer(CardConfig{Name: "gw"}, NewRegistry(nil), WithPipeline(pipeline.NewEngine(), registry),
			WithChatCompletionExecutor(func(context.Context, string, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
				return nil, errors.New(message)
			}))
		t.Cleanup(s.Close)
		return s
	}
	cleanText := raStatusPrefix + raCleanURL + raStatusSuffix
	state, control, _ := raSendTask(t, serverFailingWith(cleanText), "gpt-4o")
	if state != TaskStatusFailed || control != "Pipeline error: "+cleanText {
		t.Fatalf("control: task %q with %q; want failed with %q", state, control, "Pipeline error: "+cleanText)
	}
	for _, tc := range raCases {
		t.Run(tc.name, func(t *testing.T) {
			message := raStatusPrefix + tc.url + raStatusSuffix
			state, text, body := raSendTask(t, serverFailingWith(message), "gpt-4o")
			if state != TaskStatusFailed {
				t.Errorf("task %q, want %q", state, TaskStatusFailed)
			}
			if strings.Contains(body, tc.secret) {
				t.Errorf("the task leaks the executor error's URL credential %s:\n%s", tc.secret, body)
			}
			if want := "Pipeline error: " + models.RedactCredentials(message); text != want {
				t.Errorf("status text\n got %q\nwant %q", text, want)
			}
		})
	}
}
