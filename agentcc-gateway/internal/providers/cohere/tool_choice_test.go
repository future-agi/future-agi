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
		// A single-call flag that is not a boolean is invalid, not absent.
		{"native any with a string single-call flag", toolChoiceDeclared, `{"type":"any","disable_parallel_tool_use":"` + m + `"}`},
		{"native tool with a numeric single-call flag", toolChoiceDeclared, `{"type":"tool","name":"get_time","disable_parallel_tool_use":1}`},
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

// A native choice's disable_parallel_tool_use is the single-call limit that
// parallel_tool_calls=false spells at the top level. Cohere cannot carry it, so
// both spellings get the same refusal before any upstream call. none permits no
// call at all, so its flag is satisfied and the request goes through.
func TestToolChoice_NativeSingleCallFlagIsRefused(t *testing.T) {
	for _, tc := range []struct {
		name    string
		choice  string
		refused bool
	}{
		{"native auto", `{"type":"auto","disable_parallel_tool_use":true}`, true},
		{"native any", `{"type":"any","disable_parallel_tool_use":true}`, true},
		{"native named tool", `{"type":"tool","name":"get_time","disable_parallel_tool_use":true}`, true},
		{"native none", `{"type":"none","disable_parallel_tool_use":true}`, false},
		{"native any without the flag", `{"type":"any","disable_parallel_tool_use":false}`, false},
	} {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += "/stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, calls, _ := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequest(t, toolChoiceDeclared, tc.choice, ``)
				err := sendToolChoice(p, req, stream)
				if !tc.refused {
					if err != nil || calls.Load() != 1 {
						t.Fatalf("err=%v calls=%d, want the request sent once", err, calls.Load())
					}
					return
				}
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) {
					t.Fatalf("error = %v, want *models.APIError", err)
				}
				if apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) {
					t.Errorf("got status %d code %q refusal=%v, want a marked 400 unsupported_tool_policy", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal())
				}
				if calls.Load() != 0 {
					t.Errorf("refused request reached the upstream %d time(s)", calls.Load())
				}
			})
		}
	}
}

// A named declaration without "type" is a function to the canonical model
// (models.Tool.IsFunction). A named, a required and an allowed_tools choice
// that select it all send it, with REQUIRED.
func TestToolChoice_TypelessFunctionDeclaration(t *testing.T) {
	const typeless = `[{"function":{"name":"get_time","parameters":{"type":"object"}}}]`
	for _, tc := range []struct{ name, choice string }{
		{"named", `{"type":"function","function":{"name":"get_time"}}`},
		{"required", `"required"`},
		{"allowed tools", `{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"get_time"}}]}}`},
	} {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += "/stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, calls, body := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequest(t, typeless, tc.choice, ``)
				if err := sendToolChoice(p, req, stream); err != nil {
					t.Fatalf("request failed: %v", err)
				}
				if calls.Load() != 1 {
					t.Fatalf("upstream calls = %d, want 1", calls.Load())
				}
				var wire struct {
					ToolChoice string `json:"tool_choice"`
					Tools      []struct {
						Type     string `json:"type"`
						Function struct {
							Name string `json:"name"`
						} `json:"function"`
					} `json:"tools"`
				}
				if err := json.Unmarshal([]byte(body.Load().(string)), &wire); err != nil {
					t.Fatalf("decoding upstream body: %v", err)
				}
				if wire.ToolChoice != "REQUIRED" || len(wire.Tools) != 1 || wire.Tools[0].Type != "function" || wire.Tools[0].Function.Name != "get_time" {
					t.Errorf("upstream body = %s, want get_time declared as a function with tool_choice REQUIRED", body.Load())
				}
			})
		}
	}
}

// A named choice declares only the named function upstream, so a caller
// restriction Cohere cannot enforce refuses the request only when it is on that
// function; on a function left undeclared no caller can reach it.
func TestToolChoice_NamedChoiceChecksOnlyTheSelectedFunctionsCallers(t *testing.T) {
	const restricted = `[{"type":"function","function":{"name":"get_weather","parameters":{"type":"object"}},"allowed_callers":["code_execution_20260120"]},{"type":"function","function":{"name":"get_time","parameters":{"type":"object"}}}]`
	for _, tc := range []struct {
		name    string
		choice  string
		refused bool
	}{
		{"restriction on the unselected function", `{"type":"function","function":{"name":"get_time"}}`, false},
		{"restriction on the selected function", `{"type":"function","function":{"name":"get_weather"}}`, true},
	} {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += "/stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, calls, body := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequest(t, restricted, tc.choice, ``)
				err := sendToolChoice(p, req, stream)
				if tc.refused {
					var apiErr *models.APIError
					if !errors.As(err, &apiErr) || apiErr.Code != "unsupported_tool_policy" || !apiErr.IsToolRefusal() {
						t.Fatalf("error = %v, want a marked unsupported_tool_policy refusal", err)
					}
					if calls.Load() != 0 {
						t.Errorf("refused request reached the upstream %d time(s)", calls.Load())
					}
					return
				}
				if err != nil || calls.Load() != 1 {
					t.Fatalf("err=%v calls=%d, want the request sent once", err, calls.Load())
				}
				sent := body.Load().(string)
				if strings.Contains(sent, "get_weather") || !strings.Contains(sent, "get_time") || !strings.Contains(sent, `"tool_choice":"REQUIRED"`) {
					t.Errorf("upstream body = %s, want only get_time with tool_choice REQUIRED", sent)
				}
			})
		}
	}
}

// Cohere v2 sends message-end's finish reason and usage inside delta, which is
// how a forced call's stream ends: tool_calls, with its token counts.
func TestParseStreamData_V2MessageEndDelta(t *testing.T) {
	state := newStreamState(toolChoiceSupportedModel)
	chunk, done, err := state.parseStreamData(`{"type":"message-end","delta":{"finish_reason":"TOOL_CALL","usage":{"tokens":{"input_tokens":3,"output_tokens":2}}}}`)
	if err != nil || !done || chunk == nil || len(chunk.Choices) != 1 || chunk.Choices[0].FinishReason == nil {
		t.Fatalf("chunk=%+v done=%v err=%v, want a final chunk", chunk, done, err)
	}
	if got := *chunk.Choices[0].FinishReason; got != "tool_calls" {
		t.Errorf("finish_reason = %q, want tool_calls", got)
	}
	if u := chunk.Usage; u == nil || u.PromptTokens != 3 || u.CompletionTokens != 2 || u.TotalTokens != 5 {
		t.Errorf("usage = %+v, want 3 prompt, 2 completion and 5 total tokens", chunk.Usage)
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

// An explicit type:"function" declaration missing its name must be refused
// locally even under automatic tool choice, rather than silently stripped to an
// ordinary text request. Named declarations that omit "type" remain valid.
func TestToolChoice_ExplicitFunctionWithoutNameIsRefused(t *testing.T) {
	malformedCases := []struct {
		name   string
		tools  string
		choice string
	}{
		{"empty name with auto", `[{"type":"function","function":{"name":"","parameters":{"type":"object"}}}]`, `"auto"`},
		{"empty name with absent choice", `[{"type":"function","function":{"name":""}}]`, ``},
		{"missing function object with auto", `[{"type":"function"}]`, `"auto"`},
		{"whitespace name with auto", `[{"type":"function","function":{"name":"   "}}]`, `"auto"`},
	}
	for _, tc := range malformedCases {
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
				if apiErr.Status != http.StatusBadRequest || apiErr.Code != "invalid_tool_policy" || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) {
					t.Errorf("got status %d code %q refusal=%v routing=%v, want marked 400 invalid_tool_policy", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), routing.IsGatewayToolRefusal(err))
				}
				if calls.Load() != 0 {
					t.Errorf("malformed function declaration reached upstream %d time(s)", calls.Load())
				}
			})
		}
	}

	const typeless = `[{"function":{"name":"get_time","parameters":{"type":"object"}}}]`
	for _, stream := range []bool{false, true} {
		name := "typeless named function with auto"
		if stream {
			name += "/stream"
		}
		t.Run(name, func(t *testing.T) {
			srv, calls, body := toolChoiceServer(t)
			p := newTestProvider(t, srv.URL)
			req := toolChoiceRequest(t, typeless, `"auto"`, ``)
			if err := sendToolChoice(p, req, stream); err != nil {
				t.Fatalf("request failed: %v", err)
			}
			if calls.Load() != 1 {
				t.Fatalf("upstream calls = %d, want 1", calls.Load())
			}
			if sent := body.Load().(string); !strings.Contains(sent, `"name":"get_time"`) {
				t.Errorf("upstream body = %s, want get_time tool declared", sent)
			}
		})
	}
}

// Cohere v2 exposes strict_tools only at request scope. Any active declaration
// set that mixes strict and non-strict functions is refused with 400 before
// contacting upstream rather than silently dropping strictness.
func TestToolPolicy_MixedStrictToolsRefused(t *testing.T) {
	const (
		mixedTrueFalse  = `[{"type":"function","function":{"name":"strict_tool","parameters":{"type":"object"},"strict":true}},{"type":"function","function":{"name":"loose_tool","parameters":{"type":"object"},"strict":false}}]`
		mixedTrueNil    = `[{"type":"function","function":{"name":"strict_tool","parameters":{"type":"object"},"strict":true}},{"type":"function","function":{"name":"loose_tool","parameters":{"type":"object"}}}]`
		mixedLooseFirst = `[{"type":"function","function":{"name":"loose_tool","parameters":{"type":"object"},"strict":false}},{"type":"function","function":{"name":"strict_tool","parameters":{"type":"object"},"strict":true}}]`
		mixedTypeless   = `[{"function":{"name":"strict_tool","parameters":{"type":"object"},"strict":true}},{"function":{"name":"loose_tool","parameters":{"type":"object"}}}]`
	)
	cases := []struct {
		name   string
		model  string
		tools  string
		choice string
	}{
		{"true+false absent", toolChoiceSupportedModel, mixedTrueFalse, ``},
		{"true+false null", toolChoiceSupportedModel, mixedTrueFalse, `null`},
		{"true+false auto", toolChoiceSupportedModel, mixedTrueFalse, `"auto"`},
		{"true+false native auto", toolChoiceSupportedModel, mixedTrueFalse, `{"type":"auto"}`},
		{"true+false required", toolChoiceSupportedModel, mixedTrueFalse, `"required"`},
		{"true+false native any", toolChoiceSupportedModel, mixedTrueFalse, `{"type":"any"}`},
		{"true+false allowed_tools auto both", toolChoiceSupportedModel, mixedTrueFalse, `{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","function":{"name":"strict_tool"}},{"type":"function","function":{"name":"loose_tool"}}]}}`},
		{"true+false allowed_tools required both", toolChoiceSupportedModel, mixedTrueFalse, `{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"strict_tool"}},{"type":"function","function":{"name":"loose_tool"}}]}}`},
		{"true+nil absent", toolChoiceSupportedModel, mixedTrueNil, ``},
		{"true+nil auto", toolChoiceSupportedModel, mixedTrueNil, `"auto"`},
		{"loose-first absent", toolChoiceSupportedModel, mixedLooseFirst, ``},
		{"typeless auto", toolChoiceSupportedModel, mixedTypeless, `"auto"`},
		{"non-choice model absent", "command-r-plus", mixedTrueFalse, ``},
		{"non-choice model auto", "command-r-plus", mixedTrueFalse, `"auto"`},
	}
	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += "/stream"
			} else {
				name += "/non-stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, calls, _ := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequestFor(t, tc.model, tc.tools, tc.choice, ``)
				err := sendToolChoice(p, req, stream)
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) {
					t.Fatalf("error = %v, want *models.APIError", err)
				}
				if apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) {
					t.Fatalf("got status %d code %q refusal=%v routing=%v, want marked 400 unsupported_tool_policy", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), routing.IsGatewayToolRefusal(err))
				}
				if strings.Contains(apiErr.Message, "strict_tool") || strings.Contains(apiErr.Message, "loose_tool") {
					t.Errorf("error message echoes tool names: %q", apiErr.Message)
				}
				if calls.Load() != 0 {
					t.Fatalf("refused request reached upstream %d time(s)", calls.Load())
				}
			})
		}
	}
}

// When tool_choice prohibits any call (none) or narrows declarations to a
// uniform strictness subset (named or allowed_tools selecting one tool), a
// mixed tool list can be represented faithfully upstream and succeeds.
func TestToolPolicy_MixedStrictToolsAllowedWhenUniformOrNone(t *testing.T) {
	const mixed = `[{"type":"function","function":{"name":"strict_tool","parameters":{"type":"object"},"strict":true}},{"type":"function","function":{"name":"loose_tool","parameters":{"type":"object"},"strict":false}}]`
	cases := []struct {
		name       string
		model      string
		choice     string
		wantStrict bool
		wantChoice string
		wantTools  []string
	}{
		{"none", toolChoiceSupportedModel, `"none"`, false, "NONE", []string{"strict_tool", "loose_tool"}},
		{"native none", toolChoiceSupportedModel, `{"type":"none"}`, false, "NONE", []string{"strict_tool", "loose_tool"}},
		{"none non-choice model", "command-r-plus", `"none"`, false, "", nil},
		{"named strict tool", toolChoiceSupportedModel, `{"type":"function","function":{"name":"strict_tool"}}`, true, "REQUIRED", []string{"strict_tool"}},
		{"named loose tool", toolChoiceSupportedModel, `{"type":"function","function":{"name":"loose_tool"}}`, false, "REQUIRED", []string{"loose_tool"}},
		{"allowed_tools auto strict only", toolChoiceSupportedModel, `{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","function":{"name":"strict_tool"}}]}}`, true, "", []string{"strict_tool"}},
		{"allowed_tools required loose only", toolChoiceSupportedModel, `{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"loose_tool"}}]}}`, false, "REQUIRED", []string{"loose_tool"}},
	}
	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			name := tc.name
			if stream {
				name += "/stream"
			} else {
				name += "/non-stream"
			}
			t.Run(name, func(t *testing.T) {
				srv, calls, body := toolChoiceServer(t)
				p := newTestProvider(t, srv.URL)
				req := toolChoiceRequestFor(t, tc.model, mixed, tc.choice, ``)
				if err := sendToolChoice(p, req, stream); err != nil {
					t.Fatalf("request failed: %v", err)
				}
				if calls.Load() != 1 {
					t.Fatalf("upstream calls = %d, want 1", calls.Load())
				}
				var wire struct {
					StrictTools bool    `json:"strict_tools"`
					ToolChoice  *string `json:"tool_choice"`
					Tools       []struct {
						Function struct {
							Name string `json:"name"`
						} `json:"function"`
					} `json:"tools"`
				}
				if err := json.Unmarshal([]byte(body.Load().(string)), &wire); err != nil {
					t.Fatalf("decoding upstream body: %v", err)
				}
				if wire.StrictTools != tc.wantStrict {
					t.Errorf("strict_tools = %v, want %v (body=%s)", wire.StrictTools, tc.wantStrict, body.Load())
				}
				switch {
				case tc.wantChoice == "" && wire.ToolChoice != nil:
					t.Errorf("tool_choice = %q, want absent", *wire.ToolChoice)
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
