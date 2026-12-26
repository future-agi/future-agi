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

	"github.com/futureagi/agentcc-gateway/internal/config"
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
	// responsesStatus and responsesError are another answer of the Responses API.
	responsesStatus int
	responsesError  string
	refuseModel     string // what chat completions say to every request
	cut             bool   // the stream of the Responses API ends in the middle
	hang            bool   // the Responses API does not answer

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
		if a.hang {
			<-r.Context().Done()
			return
		}
		if a.responsesStatus != 0 {
			w.WriteHeader(a.responsesStatus)
			_, _ = io.WriteString(w, a.responsesError)
			return
		}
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
			if a.cut {
				return
			}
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
	if a.refuseModel != "" {
		fail(http.StatusBadRequest, a.refuseModel)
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
	defer func() {
		if n := p.slots.InFlight(); n != 0 {
			t.Errorf("%d places are taken after the call", n)
		}
	}()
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

// A model that Azure does not serve on chat completions gets every request over the
// Responses API: at once with the model's name, and after Azure's refusal with any other.
func TestAModelThatIsNotOnChatCompletions(t *testing.T) {
	plain := func(deployment string) *models.ChatCompletionRequest {
		req := toolRequest(deployment, "")
		req.Tools = nil
		return req
	}
	for _, refusal := range []string{
		"The chatCompletion operation does not work with the specified model, gpt-5-pro. Please choose different model and try again.",
		"This model is only supported in v1/responses and not in v1/chat/completions.",
	} {
		eachWay(t, func(t *testing.T, stream bool) {
			a := &azureResource{refuse: always, refuseModel: refusal}
			p := newResource(t, a)
			for _, step := range []struct{ deployment, calls string }{
				{"gpt-5-pro", "responses"},
				{"azure/gpt-5.1-codex-mini", "responses"},
				{"slow-thinker", "chat responses"},
				{"slow-thinker", "responses"},
			} {
				if got := ask(t, p, plain(step.deployment), stream); got != calledTool {
					t.Errorf("%s: %s", step.deployment, got)
				}
				if calls := a.took(t); calls != step.calls {
					t.Errorf("%s: calls %q, want %q", step.deployment, calls, step.calls)
				}
			}
			if a.responses["model"] != "slow-thinker" || a.responses["tools"] != nil {
				t.Errorf("sent %v", a.responses)
			}

			// A model with neither API, for embeddings say, keeps its refusal, and is
			// asked twice only once.
			a = &azureResource{refuse: always, refuseModel: refusal, responsesStatus: 400,
				responsesError: `{"error":{"code":"OperationNotSupported","message":"The responses operation does not work with the specified model, embed. Please choose different model and try again."}}`}
			p = newResource(t, a)
			if got := ask(t, p, plain("embed"), stream); !strings.Contains(got, refusal) || a.took(t) != "chat responses" {
				t.Errorf("the first request: %s", got)
			}
			if got := ask(t, p, plain("embed"), stream); !strings.Contains(got, refusal) || a.took(t) != "chat" {
				t.Errorf("the next request: %s", got)
			}
			if got := ask(t, p, plain("gpt-5-pro"), stream); !strings.Contains(got, refusal) || a.took(t) != "responses chat" {
				t.Errorf("a resource without the Responses API: %s", got)
			}
			if ask(t, p, plain("gpt-5-pro"), stream); a.took(t) != "chat" {
				t.Error("a resource without the Responses API is asked for it again at once")
			}
		})
	}
}

// The name says what the model is, but its owner can have put another one behind it. What
// the Responses API would lose or refuse stays on chat completions then, as before.
func TestADeploymentNamedAsAModelThatItIsNot(t *testing.T) {
	five, twenty, two := 5, 20, 2
	for name, set := range map[string]struct {
		with func(*models.ChatCompletionRequest)
		on   string
	}{
		"plain":   {func(*models.ChatCompletionRequest) {}, "responses"},
		"a limit": {func(r *models.ChatCompletionRequest) { r.MaxTokens = &twenty }, "responses"},
		"an effort": {func(r *models.ChatCompletionRequest) {
			r.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}
		}, "responses"},
		"a very low limit": {func(r *models.ChatCompletionRequest) { r.MaxTokens = &five }, "chat"},
		"a seed":           {func(r *models.ChatCompletionRequest) { r.Seed = &five }, "chat"},
		"a stop word":      {func(r *models.ChatCompletionRequest) { r.Stop = json.RawMessage(`"END"`) }, "chat"},
		"two answers":      {func(r *models.ChatCompletionRequest) { r.N = &two }, "chat"},
		"a field we do not know": {func(r *models.ChatCompletionRequest) {
			r.Extra = map[string]json.RawMessage{"new_field": json.RawMessage(`1`)}
		}, "chat"},
	} {
		t.Run(name, func(t *testing.T) {
			eachWay(t, func(t *testing.T, stream bool) {
				a := &azureResource{refuse: always}
				p := newResource(t, a)
				req := toolRequest("o3-pro", "")
				req.Tools, req.Stream = nil, stream
				set.with(req)
				got := ask(t, p, req, stream)
				if calls := a.took(t); calls != set.on {
					t.Fatalf("calls %q, want %q; answer %s", calls, set.on, got)
				}
				// The model that the name promises: Azure's refusal shows it, and the next
				// request goes over the Responses API at once.
				a.refuseModel = "The chatCompletion operation does not work with the specified model, o3-pro. Please choose different model and try again."
				first := "responses"
				if set.on == "chat" {
					first = "chat responses"
				}
				for i, want := range []string{first, "responses"} {
					if got := ask(t, p, req, stream); got != calledTool {
						t.Errorf("request %d: %s", i+1, got)
					}
					if calls := a.took(t); calls != want {
						t.Errorf("request %d: calls %q, want %q", i+1, calls, want)
					}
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
		{400, "With function tools, n must be 1 on this endpoint and on /v1/responses.", false},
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

// Azure documents a 400 for a model that does not work with the Responses API. It ran
// nothing, so it is like a resource without that API.
func TestAModelWithoutTheResponsesAPI(t *testing.T) {
	for _, body := range []string{
		`{"error":{"code":"400","message":"Model not supported"}}`,
		`{"error":{"code":"OperationNotSupported","message":"The responses operation does not work with the specified model, gpt-4o. Please choose different model and try again."}}`,
	} {
		eachWay(t, func(t *testing.T, stream bool) {
			a := &azureResource{refuse: always, responsesStatus: 400, responsesError: body}
			p := newResource(t, a)
			for i, want := range []string{"responses chat", "chat"} {
				if got := ask(t, p, toolRequest("gpt-6.2-sol", ""), stream); !strings.Contains(got, "on chat") {
					t.Errorf("request %d: %s", i+1, got)
				}
				if calls := a.took(t); calls != want {
					t.Errorf("request %d: calls %q, want %q", i+1, calls, want)
				}
			}
			a.refuse = never
			if got := ask(t, p, toolRequest("team-chat", ""), stream); !strings.Contains(got, "Function tools with reasoning_effort") {
				t.Errorf("a free name: %s, want Azure's refusal", got)
			}
		})
	}
	a := &azureResource{refuse: always, responsesStatus: 400, responsesError: `{"error":{"code":"unsupported_parameter","message":"Unsupported parameter: 'top_p' is not supported with this model."}}`}
	if got := ask(t, newResource(t, a), toolRequest("gpt-6.2-sol", ""), false); !strings.Contains(got, "top_p") || a.took(t) != "responses" {
		t.Errorf("another 400 of the Responses API: %s", got)
	}
}

// What is missing now can be there in a few minutes.
func TestAMissingResponsesAPIIsSoonAskedAgain(t *testing.T) {
	eachWay(t, func(t *testing.T, stream bool) {
		a := &azureResource{refuse: never, noResponses: true}
		p := newResource(t, a)
		ask(t, p, toolRequest("team-chat", ""), stream)
		if left := time.Until(p.tools.get("team-chat").until); left <= 0 || left > 5*time.Minute {
			t.Errorf("remembered for %v, want at most five minutes", left)
		}
		// A deployment that was just made is not known there yet.
		a = &azureResource{refuse: never, responsesStatus: 404, responsesError: `{"error":{"code":"DeploymentNotFound","message":"The API deployment for this resource does not exist."}}`}
		p = newResource(t, a)
		for _, deployment := range []string{"team-chat", "gpt-6.2-sol"} {
			if got := ask(t, p, toolRequest(deployment, ""), stream); !strings.Contains(got, "Function tools with reasoning_effort") {
				t.Errorf("%s: %s", deployment, got)
			}
		}
		// Chat completions that did not answer say nothing.
		b := &azureResource{refuse: func(string) string { return "busy" }, refuseStatus: 429, noResponses: true}
		q := newResource(t, b)
		ask(t, q, toolRequest("gpt-6.2-sol", ""), stream)
		a.responsesStatus, b.noResponses = 0, false
		for name, p := range map[string]*Provider{"team-chat": p, "gpt-6.2-sol": q} {
			if got := ask(t, p, toolRequest(name, ""), stream); got != calledTool {
				t.Errorf("%s after a moment: %s", name, got)
			}
		}
	})
}

// A deployment is remembered when its second request was answered.
func TestAFailedSecondRequestTeachesNothing(t *testing.T) {
	a := &azureResource{refuse: never, responsesStatus: 500, responsesError: `{"error":{"message":"x"}}`}
	p := newResource(t, a)
	for range 2 {
		ask(t, p, toolRequest("team-chat", ""), false)
		if calls := a.took(t); calls != "chat responses" {
			t.Fatalf("calls %q, want chat responses", calls)
		}
	}
}

// Every end of a call gives its one place back, once: ask looks after each.
func TestEveryEndGivesThePlaceBack(t *testing.T) {
	for name, set := range map[string]func(*azureResource){
		"answered":         func(*azureResource) {},
		"no Responses API": func(a *azureResource) { a.noResponses = true },
		"no deployment":    func(a *azureResource) { a.missing = true },
		"an error":         func(a *azureResource) { a.responsesStatus, a.responsesError = 500, "{}" },
		"a cut stream":     func(a *azureResource) { a.cut = true },
		"no answer":        func(a *azureResource) { a.hang = true },
	} {
		t.Run(name, func(t *testing.T) {
			eachWay(t, func(t *testing.T, stream bool) {
				resource := &azureResource{refuse: never}
				set(resource)
				ts := httptest.NewServer(resource)
				t.Cleanup(ts.Close)
				p, err := New("azure-test", config.ProviderConfig{BaseURL: ts.URL, APIKey: "test-api-key", APIFormat: "azure", MaxConcurrent: 1, DefaultTimeout: 300 * time.Millisecond})
				if err != nil {
					t.Fatal(err)
				}
				for _, deployment := range []string{"team-chat", "gpt-6.2-sol", "team-chat"} {
					ask(t, p, toolRequest(deployment, ""), stream)
				}
			})
		})
	}
}

// The server hears of a second request before it is sent, on both ways.
func TestTheServerHearsOfASecondRequest(t *testing.T) {
	for deployment, a := range map[string]*azureResource{"team-chat": {refuse: never}, "gpt-6.2-sol": {refuse: always, noResponses: true}} {
		p, told := newResource(t, a), 0
		ctx := models.WithNextRequest(context.Background(), func(ctx context.Context) context.Context {
			if told++; len(a.calls) != 1 {
				t.Errorf("%s: told after %v", deployment, a.calls)
			}
			return ctx
		})
		if _, err := p.ChatCompletion(ctx, toolRequest(deployment, "")); err != nil || told != 1 {
			t.Errorf("%s: err = %v, told %d times", deployment, err, told)
		}
	}
}

// The caller hears which settings stay behind once the way is known.
func TestDropsOfARequestOverResponses(t *testing.T) {
	p := newResource(t, &azureResource{refuse: never})
	seed := 7
	req := toolRequest("gpt-6.2-sol", "")
	req.Seed = &seed
	req.Extra = map[string]json.RawMessage{"data_sources": json.RawMessage(`[{"type":"azure_search"}]`), "user_security_context": json.RawMessage(`{}`)}
	if route, drops := p.ChatRouteDrops(req); route != models.RouteResponses || strings.Join(drops, " ") != "seed data_sources user_security_context" {
		t.Errorf("route %q, drops %v; want the Responses API, seed and Azure's own fields", route, drops)
	}
	req.Tools = nil
	if route, drops := p.ChatRouteDrops(req); route != "" || drops != nil {
		t.Errorf("without tools: route %q, drops %v", route, drops)
	}
}

// The call's place goes back when the stream of the caller's own request is closed, and
// at once when there is no stream.
func TestAResponseGivesItsPlaceBack(t *testing.T) {
	free := func(p *Provider) bool {
		ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
		defer cancel()
		if p.acquireSemaphore(ctx) != nil {
			return false
		}
		p.releaseSemaphore(ctx)
		return true
	}
	a := &azureResource{refuse: always}
	ts := httptest.NewServer(a)
	t.Cleanup(ts.Close)
	p, err := New("azure", config.ProviderConfig{BaseURL: ts.URL, APIKey: "test-api-key", MaxConcurrent: 1})
	if err != nil {
		t.Fatal(err)
	}
	stream, status, err := p.StreamResponse(context.Background(), []byte(`{"model":"d","stream":true,"input":"hi"}`))
	if err != nil || status != http.StatusOK {
		t.Fatalf("stream: %d %v", status, err)
	}
	if free(p) {
		t.Error("the place is free while the stream is open")
	}
	stream.Close()
	if !free(p) {
		t.Error("the place is not free after the stream was closed")
	}
	a.responsesStatus, a.responsesError = http.StatusBadRequest, `{"error":{"message":"synthetic"}}`
	for _, body := range []string{`{"model":"d","stream":true}`, `{"model":"d"}`} {
		if strings.Contains(body, "stream") {
			_, status, err = p.StreamResponse(context.Background(), []byte(body))
		} else {
			_, status, err = p.CreateResponse(context.Background(), []byte(body))
		}
		if err == nil || status != http.StatusBadRequest || !free(p) {
			t.Errorf("%s: status %d, error %v, place free %v", body, status, err, free(p))
		}
	}
}

func TestResponsesBindingNamesTheResourceAndTheKey(t *testing.T) {
	bind := func(id string, cfg config.ProviderConfig) string {
		p, err := New(id, cfg)
		if err != nil {
			t.Fatal(err)
		}
		binding := p.ResponsesBinding(context.Background())
		if binding == "" || strings.Contains(binding, "fixture") {
			t.Fatalf("binding %q", binding)
		}
		return binding
	}
	cfg := config.ProviderConfig{BaseURL: "https://one.fixture.invalid", APIKey: "fixture-a"}
	want := bind("azure", cfg)
	if bind("azure", cfg) != want {
		t.Error("the same entry has another binding")
	}
	for name, got := range map[string]string{
		"another entry":    bind("azure-2", cfg),
		"another resource": bind("azure", config.ProviderConfig{BaseURL: "https://two.fixture.invalid", APIKey: "fixture-a"}),
		"another key":      bind("azure", config.ProviderConfig{BaseURL: "https://one.fixture.invalid", APIKey: "fixture-b"}),
		"another header":   bind("azure", config.ProviderConfig{BaseURL: "https://one.fixture.invalid", APIKey: "fixture-a", Headers: map[string]string{"x-project": "p"}}),
	} {
		if got == want {
			t.Errorf("%s has the same binding", name)
		}
	}
}

// An answer that is longer than the gateway reads is an error, not a cut answer.
func TestAResponseThatIsTooLongIsAnError(t *testing.T) {
	for _, length := range []int{maxResponseBytes, maxResponseBytes + 1} {
		a := &azureResource{refuse: always, responsesStatus: http.StatusOK, responsesError: strings.Repeat("x", length)}
		answer, _, err := newResource(t, a).CreateResponse(context.Background(), []byte(`{"model":"d"}`))
		if tooLong := length > maxResponseBytes; (err != nil) != tooLong || !tooLong && len(answer) != length {
			t.Errorf("%d bytes: got %d, error %v", length, len(answer), err)
		}
	}
}

// What a caller's own request shows about the resource is remembered, for chat too. A
// 404 for something that the request names shows nothing.
func TestARefusedResponseTeachesThatTheAPIIsMissing(t *testing.T) {
	for _, tc := range []struct {
		name          string
		status        int
		body          string
		lacks, cannot bool
	}{
		{"no such address", http.StatusNotFound, `{"error":{"code":"404","message":"Resource not found"}}`, true, true},
		{"the same in words only", http.StatusNotFound, `{"error":{"message":"Resource not found."}}`, true, true},
		{"the model", http.StatusBadRequest, `{"error":{"code":"OperationNotSupported","message":"The responses operation does not work with the specified model, d."}}`, true, true},
		{"no deployment", http.StatusNotFound, `{"error":{"code":"DeploymentNotFound","message":"The API deployment for this resource does not exist."}}`, false, true},
		{"no file", http.StatusNotFound, `{"error":{"code":"not_found","message":"No file with the id file-1 was found."}}`, false, true},
		{"the key", http.StatusUnauthorized, `{"error":{"code":"401","message":"Access denied"}}`, false, true},
		{"the right", http.StatusForbidden, `{"error":{"code":"403","message":"forbidden"}}`, false, true},
		{"the request", http.StatusBadRequest, `{"error":{"code":"invalid_value","message":"input is wrong"}}`, false, false},
		{"the rate", http.StatusTooManyRequests, `{"error":{"code":"429","message":"slow down"}}`, false, false},
		{"the server", http.StatusInternalServerError, `{"error":{"code":"500","message":"broken"}}`, false, false},
	} {
		eachWay(t, func(t *testing.T, stream bool) {
			t.Run(tc.name, func(t *testing.T) {
				p := newResource(t, &azureResource{refuse: always, responsesStatus: tc.status, responsesError: tc.body})
				var err error
				if stream {
					_, _, err = p.StreamResponse(context.Background(), []byte(`{"model":"d","stream":true}`))
				} else {
					_, _, err = p.CreateResponse(context.Background(), []byte(`{"model":"d"}`))
				}
				if err == nil || p.LacksResponses("azure/d") != tc.lacks || p.CannotServeResponses(err) != tc.cannot || p.LacksResponses("azure/other") {
					t.Errorf("lacks %v, cannot serve %v, error %v", p.LacksResponses("azure/d"), p.CannotServeResponses(err), err)
				}
			})
		})
	}
}
