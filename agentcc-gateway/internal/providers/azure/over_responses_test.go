package azure

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	toolsRefusal   = "Function tools with reasoning_effort are not supported for this model in /v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'."
	responseAnswer = `{"id":"resp_1","object":"response","status":"completed","model":"gpt","output":[{"id":"fc_1","type":"function_call","status":"completed","call_id":"call_2","name":"get_weather","arguments":"{\"city\":\"Paris\"}"}],"usage":{"input_tokens":12,"output_tokens":4,"total_tokens":16}}`
	chatAnswer     = `{"id":"chatcmpl-1","object":"chat.completion","model":"gpt","choices":[{"index":0,"message":{"role":"assistant","content":"on chat"},"finish_reason":"stop"}]}`
)

// azureResource stands for one Azure resource. refuse says what its chat completions
// have against a request with function tools and this effort ("" for none sent), or
// "" to answer it.
type azureResource struct {
	refuse       func(effort string) string
	refuseStatus int  // 400 when it is 0
	noResponses  bool // the resource has no Responses API
	missing      bool // there is no such deployment

	mu        sync.Mutex
	calls     []string // "chat" or "responses", in their order
	problems  []string
	responses map[string]any // the last body on the Responses API
}

func (a *azureResource) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	a.mu.Lock()
	defer a.mu.Unlock()
	fail := func(status int, message string) {
		w.WriteHeader(status)
		fmt.Fprintf(w, `{"error":{"message":%q,"type":"invalid_request_error","code":"x"}}`, message)
	}
	if r.Header.Get("api-key") != "test-api-key" {
		a.problems = append(a.problems, "no key on "+r.URL.Path)
	}
	raw, _ := io.ReadAll(r.Body)
	if r.URL.Path == "/openai/v1/responses" {
		a.calls = append(a.calls, "responses")
		if r.URL.RawQuery != "" {
			a.problems = append(a.problems, "the v1 path got "+r.URL.RawQuery)
		}
		a.responses = map[string]any{}
		_ = json.Unmarshal(raw, &a.responses)
		if a.noResponses || a.missing {
			fail(http.StatusNotFound, "Resource not found")
			return
		}
		if a.responses["stream"] != true {
			_, _ = io.WriteString(w, responseAnswer)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, event := range []string{
			`{"type":"response.created","response":{"id":"resp_1","status":"in_progress","model":"gpt","output":[]}}`,
			`{"type":"response.output_item.added","output_index":0,"item":{"id":"fc_1","type":"function_call","status":"in_progress","arguments":"","call_id":"call_2","name":"get_weather"}}`,
			`{"type":"response.function_call_arguments.delta","item_id":"fc_1","output_index":0,"delta":"{\"city\":\"Paris\"}"}`,
			`{"type":"response.completed","response":` + responseAnswer + `}`,
		} {
			fmt.Fprintf(w, "data: %s\n\n", event)
		}
		return
	}
	a.calls = append(a.calls, "chat")
	var req struct {
		Stream bool              `json:"stream"`
		Effort string            `json:"reasoning_effort"`
		Tools  []json.RawMessage `json:"tools"`
	}
	_ = json.Unmarshal(raw, &req)
	if a.missing {
		fail(http.StatusNotFound, "The API deployment for this resource does not exist.")
		return
	}
	if message := a.refuse(req.Effort); message != "" && len(req.Tools) > 0 {
		fail(max(a.refuseStatus, http.StatusBadRequest), message)
		return
	}
	if !req.Stream {
		_, _ = io.WriteString(w, chatAnswer)
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	_, _ = io.WriteString(w, `data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"gpt","choices":[{"index":0,"delta":{"content":"on chat"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
}

// took returns the calls since the last time it was asked.
func (a *azureResource) took(t *testing.T) string {
	t.Helper()
	a.mu.Lock()
	defer a.mu.Unlock()
	if len(a.problems) > 0 {
		t.Error(a.problems)
	}
	calls := strings.Join(a.calls, " ")
	a.calls = nil
	return calls
}

func never(string) string  { return toolsRefusal }
func always(string) string { return "" }
func onlyNone(effort string) string {
	if effort == "none" {
		return ""
	}
	return toolsRefusal
}

func newResource(t *testing.T, a *azureResource) *Provider {
	t.Helper()
	ts := httptest.NewServer(a)
	t.Cleanup(ts.Close)
	return newTestProvider(t, ts.URL)
}

func toolRequest(deployment, effort string) *models.ChatCompletionRequest {
	req := &models.ChatCompletionRequest{
		Model:    deployment,
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"Weather in Paris?"`)}},
		Tools:    []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "get_weather"}}},
	}
	if effort != "" {
		req.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"` + effort + `"`)}
	}
	return req
}

// ask sends req and returns what the answer holds: the tool call, the text, or the
// error's message.
func ask(t *testing.T, p *Provider, req *models.ChatCompletionRequest, stream bool) string {
	t.Helper()
	if !stream {
		resp, err := p.ChatCompletion(context.Background(), req)
		if err != nil {
			return err.Error()
		}
		msg := resp.Choices[0].Message
		if len(msg.ToolCalls) > 0 {
			return msg.ToolCalls[0].Function.Name + msg.ToolCalls[0].Function.Arguments
		}
		return string(msg.Content)
	}
	var out strings.Builder
	chunks, errs := p.StreamChatCompletion(context.Background(), req)
	for chunk := range chunks {
		for _, choice := range chunk.Choices {
			for _, call := range choice.Delta.ToolCalls {
				out.WriteString(call.Function.Name + call.Function.Arguments)
			}
			if choice.Delta.Content != nil {
				out.WriteString(*choice.Delta.Content)
			}
		}
	}
	if err := <-errs; err != nil {
		return err.Error()
	}
	return out.String()
}

const calledTool = `get_weather{"city":"Paris"}`

func eachWay(t *testing.T, test func(t *testing.T, stream bool)) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) { test(t, stream) })
	}
}

// A deployment with a model's name goes by the table, with no refused call first.
func TestToolsOfADeploymentNamedAsItsModel(t *testing.T) {
	for _, tc := range []struct{ deployment, effort, calls string }{
		{"gpt-6.2-sol", "", "responses"},
		{"gpt-6.2-sol", "low", "responses"},
		{"azure/gpt-6.3-astra", "", "responses"},
		{"gpt-6-sol", "", "responses"},
		{"gpt-6-sol", "none", "chat"},
		{"gpt-6.1-terra", "none", "chat"},
		{"gpt-6.1-terra-2026-10-26", "high", "responses"},
		{"gpt-5.6-sol", "", "chat"},
		{"gpt-5.6-sol", "high", "responses"},
		{"gpt-5.5", "high", "chat"},
		{"gpt-5.4-pro", "", "responses"},
		{"gpt-4o", "", "chat"},
		{"gpt-35-turbo", "", "chat"},
		// Not a name of the table: nothing is known before Azure says it.
		{"gpt-6.9-nova", "", "chat"},
	} {
		t.Run(tc.deployment+"/"+tc.effort, func(t *testing.T) {
			eachWay(t, func(t *testing.T, stream bool) {
				a := &azureResource{refuse: always}
				got := ask(t, newResource(t, a), toolRequest(tc.deployment, tc.effort), stream)
				if calls := a.took(t); calls != tc.calls {
					t.Fatalf("calls %q, want %q", calls, tc.calls)
				}
				if tc.calls == "chat" {
					return
				}
				if got != calledTool {
					t.Errorf("answer %s, want %s", got, calledTool)
				}
				if name := strings.TrimPrefix(tc.deployment, "azure/"); a.responses["model"] != name {
					t.Errorf("the model sent is %v, want the deployment %s", a.responses["model"], name)
				}
				reasoning, _ := a.responses["reasoning"].(map[string]any)
				if effort, _ := reasoning["effort"].(string); effort != tc.effort {
					t.Errorf("the effort sent is %q, want %q", effort, tc.effort)
				}
			})
		})
	}
}

// Any other name: Azure's refusal sends the call over the Responses API once, and the
// next ones go there at once.
func TestToolsOfADeploymentWithAFreeName(t *testing.T) {
	eachWay(t, func(t *testing.T, stream bool) {
		a := &azureResource{refuse: never}
		p := newResource(t, a)
		for i, want := range []string{"chat responses", "responses", "responses"} {
			if got := ask(t, p, toolRequest("team-chat", ""), stream); got != calledTool {
				t.Fatalf("request %d: %s", i+1, got)
			}
			if calls := a.took(t); calls != want {
				t.Errorf("request %d: calls %q, want %q", i+1, calls, want)
			}
		}
		plain := toolRequest("team-chat", "")
		plain.Tools = nil
		ask(t, p, plain, stream)
		if calls := a.took(t); calls != "chat" {
			t.Errorf("a request without tools: calls %q, want chat", calls)
		}
		// What was seen is this deployment's, and this provider entry's.
		ask(t, p, toolRequest("other", ""), stream)
		if calls := a.took(t); calls != "chat responses" {
			t.Errorf("another deployment: calls %q", calls)
		}
		entry := newTestProvider(t, p.baseURL)
		ask(t, entry, toolRequest("team-chat", ""), stream)
		if calls := a.took(t); calls != "chat responses" {
			t.Errorf("another provider entry: calls %q", calls)
		}
		// It ends, so another model behind the name is found.
		p.tools.mu.Lock()
		seen := p.tools.byDeployment["team-chat"]
		seen.until = time.Now()
		p.tools.byDeployment["team-chat"] = seen
		p.tools.mu.Unlock()
		a.refuse = always
		if got := ask(t, p, toolRequest("team-chat", ""), stream); !strings.Contains(got, "on chat") {
			t.Errorf("after the hour: %s", got)
		}
	})
}

// A refusal beside one effort says nothing about a milder one.
func TestARefusalTeachesOnlyWhatItSays(t *testing.T) {
	a := &azureResource{refuse: onlyNone}
	p := newResource(t, a)
	for _, step := range []struct{ effort, calls string }{
		{"low", "chat responses"},
		{"none", "chat"},
		{"high", "responses"},
		{"", "chat responses"},
		{"", "responses"},
		{"none", "chat"},
	} {
		ask(t, p, toolRequest("gpt-5.5", step.effort), false) // the name of another model
		if calls := a.took(t); calls != step.calls {
			t.Fatalf("effort %q: calls %q, want %q", step.effort, calls, step.calls)
		}
	}
}

// The refusal is known by its parts, not by one sentence or by its status alone.
func TestWhatIsARefusalOfTools(t *testing.T) {
	for _, tc := range []struct {
		status  int
		message string
		moved   bool
	}{
		{400, toolsRefusal, true},
		{400, "FUNCTION TOOLS are not supported for gpt-6.2-sol on this endpoint. Use /V1/RESPONSES.", true},
		{400, "Invalid schema for function 'get_weather'", false},
		{400, "Unsupported value: 'reasoning_effort' does not support 'none' with this model.", false},
		{429, toolsRefusal, false},
		{403, toolsRefusal, false},
	} {
		eachWay(t, func(t *testing.T, stream bool) {
			a := &azureResource{refuse: func(string) string { return tc.message }, refuseStatus: tc.status}
			got := ask(t, newResource(t, a), toolRequest("team-chat", ""), stream)
			want := "chat"
			if tc.moved {
				want = "chat responses"
			} else if !strings.Contains(got, tc.message) {
				t.Errorf("%d %q: the caller got %s", tc.status, tc.message, got)
			}
			if calls := a.took(t); calls != want {
				t.Errorf("%d %q: calls %q, want %q", tc.status, tc.message, calls, want)
			}
		})
	}
}

// A resource without the Responses API keeps what works there today, and the caller
// gets Azure's own reason.
func TestAResourceWithoutTheResponsesAPI(t *testing.T) {
	eachWay(t, func(t *testing.T, stream bool) {
		a := &azureResource{refuse: never, noResponses: true}
		p := newResource(t, a)
		for i, want := range []string{"chat responses", "chat"} {
			if got := ask(t, p, toolRequest("team-chat", ""), stream); !strings.Contains(got, "Function tools with reasoning_effort") {
				t.Errorf("request %d: %s, want Azure's refusal", i+1, got)
			}
			if calls := a.took(t); calls != want {
				t.Errorf("request %d: calls %q, want %q", i+1, calls, want)
			}
		}
		// An older model behind a newer model's name.
		a.refuse = always
		for i, want := range []string{"responses chat", "chat"} {
			if got := ask(t, p, toolRequest("gpt-6.2-sol", ""), stream); !strings.Contains(got, "on chat") {
				t.Errorf("an older model, request %d: %s", i+1, got)
			}
			if calls := a.took(t); calls != want {
				t.Errorf("an older model, request %d: calls %q, want %q", i+1, calls, want)
			}
		}
		// No such deployment is nothing to remember.
		a.missing = true
		ask(t, p, toolRequest("gpt-6-astra", ""), stream)
		a.missing, a.noResponses = false, false
		a.took(t)
		if got := ask(t, p, toolRequest("gpt-6-astra", ""), stream); got != calledTool {
			t.Errorf("a deployment that was made since: %s", got)
		}
	})
}

// The caller hears which settings stay behind once the way is known.
func TestDropsOfARequestOverResponses(t *testing.T) {
	p := newResource(t, &azureResource{refuse: never})
	seed := 7
	req := toolRequest("gpt-6.2-sol", "")
	req.Seed = &seed
	if route, drops := p.ChatRouteDrops(req); route != models.RouteResponses || strings.Join(drops, " ") != "seed" {
		t.Errorf("route %q, drops %v; want the Responses API and seed", route, drops)
	}
	req.Tools = nil
	if route, drops := p.ChatRouteDrops(req); route != "" || drops != nil {
		t.Errorf("without tools: route %q, drops %v", route, drops)
	}
}
