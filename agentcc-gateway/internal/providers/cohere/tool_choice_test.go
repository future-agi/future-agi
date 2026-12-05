package cohere

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/testutil/policystream"
)

const toolChoiceMarker = "ZZ_MARKER_7"

const toolChoiceDeclared = `[{"type":"function","function":{"name":"get_weather","parameters":{"type":"object"}}},{"type":"function","function":{"name":"get_time","parameters":{"type":"object"}}}]`

// toolChoiceSupportedModel accepts tool_choice (Command A, from the catalog).
const toolChoiceSupportedModel = "command-a-03-2025"

func toolChoiceRequest(t *testing.T, tools, choice, extra string) *models.ChatCompletionRequest {
	t.Helper()
	return toolChoiceRequestFor(t, toolChoiceSupportedModel, tools, choice, extra)
}

func toolChoiceRequestFor(t *testing.T, model, tools, choice, extra string) *models.ChatCompletionRequest {
	t.Helper()
	body := `{"model":"` + model + `","messages":[{"role":"user","content":"hi"}]`
	if tools != "" {
		body += `,"tools":` + tools
	}
	if choice != "" {
		body += `,"tool_choice":` + choice
	}
	body += extra + `}`
	req := &models.ChatCompletionRequest{}
	if err := json.Unmarshal([]byte(body), req); err != nil {
		t.Fatalf("building request: %v", err)
	}
	return req
}

// toolChoiceServer records every upstream call and answers both the chat and
// the stream shapes with a minimal completed reply.
func toolChoiceServer(t *testing.T) (*httptest.Server, *atomic.Int32, *atomic.Value) {
	t.Helper()
	var calls atomic.Int32
	var body atomic.Value
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		data, _ := io.ReadAll(r.Body)
		body.Store(string(data))
		if r.Header.Get("Accept") == "text/event-stream" {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: {\"type\":\"message-end\",\"finish_reason\":\"COMPLETE\"}\n\n")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"x","message":{"role":"assistant","content":[{"type":"text","text":"ok"}]},"finish_reason":"COMPLETE"}`)
	}))
	t.Cleanup(srv.Close)
	return srv, &calls, &body
}

func sendToolChoice(p *Provider, req *models.ChatCompletionRequest, stream bool) error {
	if stream {
		_, err := policystream.Collect(p.StreamChatCompletion(context.Background(), req))
		return err
	}
	_, err := p.ChatCompletion(context.Background(), req)
	return err
}

func TestToolChoice_AcceptedShapes(t *testing.T) {
	both := []string{"get_weather", "get_time"}
	cases := []struct {
		name       string
		choice     string
		extra      string
		wantChoice string
		wantTools  []string
	}{
		{"absent", ``, ``, "", both},
		{"null", `null`, ``, "", both},
		{"auto", `"auto"`, ``, "", both},
		// On a model that takes tool_choice, none keeps the tools and sends NONE.
		{"none", `"none"`, ``, "NONE", both},
		{"none with single-call limit", `"none"`, `,"parallel_tool_calls":false`, "NONE", both},
		{"required", `"required"`, ``, "REQUIRED", both},
		{"nested named function", `{"type":"function","function":{"name":"get_time"}}`, ``, "REQUIRED", []string{"get_time"}},
		{"flat named function", `{"type":"function","name":"get_time"}`, ``, "REQUIRED", []string{"get_time"}},
		{"native named tool", `{"type":"tool","name":"get_time"}`, ``, "REQUIRED", []string{"get_time"}},
		{"native any", `{"type":"any"}`, ``, "REQUIRED", both},
		{"native auto", `{"type":"auto"}`, ``, "", both},
		{"native none", `{"type":"none"}`, ``, "NONE", both},
		{"native none with single-call limit", `{"type":"none"}`, `,"parallel_tool_calls":false`, "NONE", both},
		{"allowed tools required", `{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"get_weather"}}]}}`, ``, "REQUIRED", []string{"get_weather"}},
		{"allowed tools auto", `{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","function":{"name":"get_weather"}}]}}`, ``, "", []string{"get_weather"}},
	}
	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += "/stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, calls, body := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequest(t, toolChoiceDeclared, tc.choice, tc.extra)
				if err := sendToolChoice(p, req, stream); err != nil {
					t.Fatalf("request failed: %v", err)
				}
				if calls.Load() != 1 {
					t.Fatalf("upstream calls = %d, want 1", calls.Load())
				}
				var wire struct {
					ToolChoice *string `json:"tool_choice"`
					Tools      []struct {
						Function struct {
							Name string `json:"name"`
						} `json:"function"`
					} `json:"tools"`
				}
				if err := json.Unmarshal([]byte(body.Load().(string)), &wire); err != nil {
					t.Fatalf("decoding upstream body: %v", err)
				}
				switch {
				case tc.wantChoice == "" && wire.ToolChoice != nil:
					t.Errorf("tool_choice = %q, want the field absent", *wire.ToolChoice)
				case tc.wantChoice != "" && (wire.ToolChoice == nil || *wire.ToolChoice != tc.wantChoice):
					t.Errorf("tool_choice = %v, want %q", wire.ToolChoice, tc.wantChoice)
				}
				var got []string
				for _, tool := range wire.Tools {
					got = append(got, tool.Function.Name)
				}
				if strings.Join(got, ",") != strings.Join(tc.wantTools, ",") {
					t.Errorf("tools = %v, want %v", got, tc.wantTools)
				}
			})
		}
	}
}

func TestToolChoice_RefusedShapes(t *testing.T) {
	m := toolChoiceMarker
	cases := []struct {
		name   string
		tools  string
		choice string
	}{
		{"unknown string", toolChoiceDeclared, `"` + m + `"`},
		{"nested named function not declared", toolChoiceDeclared, `{"type":"function","function":{"name":"` + m + `"}}`},
		{"flat named function not declared", toolChoiceDeclared, `{"type":"function","name":"` + m + `"}`},
		{"native named tool not declared", toolChoiceDeclared, `{"type":"tool","name":"` + m + `"}`},
		{"unknown object type", toolChoiceDeclared, `{"type":"` + m + `"}`},
		{"conflicting names", toolChoiceDeclared, `{"type":"function","name":"` + m + `","function":{"name":"get_time"}}`},
		{"function without a name", toolChoiceDeclared, `{"type":"function"}`},
		{"number", toolChoiceDeclared, `5`},
		{"array", toolChoiceDeclared, `["` + m + `"]`},
		{"allowed tools not declared", toolChoiceDeclared, `{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","function":{"name":"` + m + `"}}]}}`},
		{"allowed tools bad mode", toolChoiceDeclared, `{"type":"allowed_tools","allowed_tools":{"mode":"` + m + `","tools":[{"type":"function","function":{"name":"get_time"}}]}}`},
		{"required without tools", ``, `"required"`},
		{"native any without tools", ``, `{"type":"any"}`},
		{"named function without tools", ``, `{"type":"function","function":{"name":"` + m + `"}}`},
	}
	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += "/stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, calls, _ := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequest(t, tc.tools, tc.choice, ``)
				err := sendToolChoice(p, req, stream)
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) {
					t.Fatalf("error = %v, want *models.APIError", err)
				}
				if !apiErr.IsToolRefusal() {
					t.Errorf("refusal is not marked as a gateway tool refusal")
				}
				if !routing.IsGatewayToolRefusal(err) {
					t.Errorf("routing does not treat the refusal as a gateway tool refusal")
				}
				if apiErr.Status != http.StatusBadRequest || apiErr.Code != "invalid_tool_choice" {
					t.Errorf("got status %d code %q, want 400 invalid_tool_choice", apiErr.Status, apiErr.Code)
				}
				if strings.Contains(apiErr.Message, m) {
					t.Errorf("error message echoes the caller's value: %q", apiErr.Message)
				}
				if calls.Load() != 0 {
					t.Errorf("refused request reached the upstream %d time(s)", calls.Load())
				}
			})
		}
	}
}

func TestToolChoice_ModelSupport(t *testing.T) {
	for _, tc := range []struct {
		model string
		want  bool
	}{
		{"command-r", false},
		{"command-r-plus", false},
		{"command-r-08-2024", false},
		{"command-r-plus-08-2024", false},
		{"cohere/command-r", false},
		{"unlisted-model", false},
		{"cohere-unknown-model", false},
		{"", false},
		{"my-command-a", false},
		{"command-a-custom-alias", false},
		{"command-a-03-2025-ft-1234", false},
		{"command-a-03-2025:ft-acme-2025", false},
		{"ft-5c1f0a0e-command-a", false},
		{"command-abc", false},
		{"command-a-03-25", false},
		{"command-a-03-2025/extra", false},
		{"command-r7b-12-2024", true},
		{"command-r7b", true},
		{"command-a", true},
		{"command-a-03-2025", true},
		{"command-a-plus-05-2026", true},
		{"cohere/command-a-03-2025", true},
		{"Command-A-03-2025", true},
	} {
		if got := modelSupportsToolChoice(tc.model); got != tc.want {
			t.Errorf("modelSupportsToolChoice(%q) = %v, want %v", tc.model, got, tc.want)
		}
	}
}

func TestToolChoice_OlderModels(t *testing.T) {
	// Older catalog models and names that are not positively known to take
	// tool_choice (unknown, fine-tuned, aliased, odd date suffix) fail safe.
	for _, model := range []string{
		"command-r", "command-r-plus-08-2024", "cohere-unknown-model",
		"command-a-03-2025-ft-1234", "my-command-a", "command-a-03-25",
	} {
		// none strips the tools and sends no tool_choice.
		for _, choice := range []string{`"none"`, `{"type":"none"}`} {
			for _, stream := range []bool{false, true} {
				t.Run(model+"/none/"+choice, func(t *testing.T) {
					srv, calls, body := toolChoiceServer(t)
					p := newTestProvider(t, srv.URL)
					req := toolChoiceRequestFor(t, model, toolChoiceDeclared, choice, `,"parallel_tool_calls":false`)
					if err := sendToolChoice(p, req, stream); err != nil {
						t.Fatalf("request failed: %v", err)
					}
					if calls.Load() != 1 {
						t.Fatalf("upstream calls = %d, want 1", calls.Load())
					}
					var wire map[string]json.RawMessage
					if err := json.Unmarshal([]byte(body.Load().(string)), &wire); err != nil {
						t.Fatal(err)
					}
					if _, ok := wire["tools"]; ok {
						t.Errorf("tools were sent with tool_choice none: %s", wire["tools"])
					}
					if _, ok := wire["tool_choice"]; ok {
						t.Errorf("tool_choice was sent: %s", wire["tool_choice"])
					}
				})
			}
		}
		// required and named choices are refused before any upstream call.
		for _, choice := range []string{`"required"`, `{"type":"any"}`, `{"type":"function","function":{"name":"get_time"}}`} {
			for _, stream := range []bool{false, true} {
				t.Run(model+"/refused/"+choice, func(t *testing.T) {
					srv, calls, _ := toolChoiceServer(t)
					p := newTestProvider(t, srv.URL)
					req := toolChoiceRequestFor(t, model, toolChoiceDeclared, choice, ``)
					err := sendToolChoice(p, req, stream)
					var apiErr *models.APIError
					if !errors.As(err, &apiErr) {
						t.Fatalf("error = %v, want *models.APIError", err)
					}
					if apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) {
						t.Errorf("got status %d code %q refusal=%v, want a marked 400 unsupported_tool_policy", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal())
					}
					if strings.Contains(apiErr.Message, model) {
						t.Errorf("error message echoes the model: %q", apiErr.Message)
					}
					if calls.Load() != 0 {
						t.Errorf("refused request reached the upstream %d time(s)", calls.Load())
					}
				})
			}
		}
	}
}

func TestToolChoice_SupportedModelsSendRequired(t *testing.T) {
	for _, model := range []string{"command-r7b-12-2024", "command-a-03-2025", "command-a-plus-05-2026"} {
		for _, stream := range []bool{false, true} {
			t.Run(model, func(t *testing.T) {
				srv, calls, body := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequestFor(t, model, toolChoiceDeclared, `"required"`, ``)
				if err := sendToolChoice(p, req, stream); err != nil {
					t.Fatalf("request failed: %v", err)
				}
				if calls.Load() != 1 || !strings.Contains(body.Load().(string), `"tool_choice":"REQUIRED"`) {
					t.Errorf("calls=%d body=%v, want one call carrying tool_choice REQUIRED", calls.Load(), body.Load())
				}
			})
		}
	}
}

func TestToolChoice_PreparationLeavesCallerRequestUnchanged(t *testing.T) {
	req := toolChoiceRequest(t, toolChoiceDeclared, `{"type":"function","function":{"name":"get_time"}}`, ``)
	if _, err := prepareToolPolicy(req); err != nil {
		t.Fatalf("prepareToolPolicy: %v", err)
	}
	if len(req.Tools) != 2 {
		t.Errorf("caller's tools were narrowed to %d", len(req.Tools))
	}
	if string(req.ToolChoice) != `{"type":"function","function":{"name":"get_time"}}` {
		t.Errorf("caller's tool_choice was rewritten: %s", req.ToolChoice)
	}
}

func TestTranslateRequest_ToolChoiceNeedsTools(t *testing.T) {
	req := &models.ChatCompletionRequest{
		Model:      toolChoiceSupportedModel,
		ToolChoice: json.RawMessage(`"required"`),
	}
	if got := translateRequest(req).ToolChoice; got != "" {
		t.Errorf("tool_choice without tools = %q, want empty", got)
	}
}
