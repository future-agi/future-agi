package bedrock

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func toolChoiceRequest(choice string) *models.ChatCompletionRequest {
	return &models.ChatCompletionRequest{
		Model: "claude-3-sonnet",
		Messages: []models.Message{
			{Role: "user", Content: json.RawMessage(`"Hi"`)},
		},
		ToolChoice: json.RawMessage(choice),
	}
}

func TestTranslateToolChoice_NativeShapes(t *testing.T) {
	cases := []struct {
		name     string
		choice   string
		wantType string // "" means no tool_choice is sent
		wantName string
	}{
		{"any is required", `{"type":"any"}`, "any", ""},
		{"tool names a function", `{"type":"tool","name":"lookup_order"}`, "tool", "lookup_order"},
		{"auto", `{"type":"auto"}`, "auto", ""},
		{"none sends no choice", `{"type":"none"}`, "", ""},
		{"responses-style flat function", `{"type":"function","name":"lookup_order"}`, "tool", "lookup_order"},
		{"openai required unchanged", `"required"`, "any", ""},
		{"openai function unchanged", `{"type":"function","function":{"name":"lookup_order"}}`, "tool", "lookup_order"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			br, _ := translateRequest(toolChoiceRequest(tc.choice))
			if tc.wantType == "" {
				if br.ToolChoice != nil {
					t.Errorf("tool_choice = %+v, want none", br.ToolChoice)
				}
				return
			}
			if br.ToolChoice == nil {
				t.Fatal("tool_choice was dropped")
			}
			if br.ToolChoice.Type != tc.wantType || br.ToolChoice.Name != tc.wantName {
				t.Errorf("tool_choice = %+v, want type %q name %q", br.ToolChoice, tc.wantType, tc.wantName)
			}
		})
	}
}

func TestNormalizeToolChoice_RewritesNativeShapesToOpenAIForm(t *testing.T) {
	cases := []struct{ choice, want string }{
		{`{"type":"any"}`, `"required"`},
		{`{"type":"auto"}`, `"auto"`},
		{`{"type":"none"}`, `"none"`},
		{`{"type":"tool","name":"lookup_order"}`, `{"function":{"name":"lookup_order"},"type":"function"}`},
		{`"required"`, `"required"`},
		{`{"type":"function","name":"lookup_order"}`, `{"function":{"name":"lookup_order"},"type":"function"}`},
		{`{"type":"function","function":{"name":"lookup_order"}}`, `{"function":{"name":"lookup_order"},"type":"function"}`},
		{`{"type":"function","name":"lookup_order","function":{"name":"lookup_order"}}`, `{"function":{"name":"lookup_order"},"type":"function"}`},
	}
	for _, tc := range cases {
		t.Run(tc.choice, func(t *testing.T) {
			req := toolChoiceRequest(tc.choice)
			out, err := normalizeToolChoice(req)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if string(out.ToolChoice) != tc.want {
				t.Errorf("tool_choice = %s, want %s", out.ToolChoice, tc.want)
			}
			if string(req.ToolChoice) != tc.choice {
				t.Errorf("the caller's request was mutated: %s", req.ToolChoice)
			}
		})
	}
}

func TestNormalizeToolChoice_RefusalIsMarkedAtOrigin(t *testing.T) {
	_, err := normalizeToolChoice(toolChoiceRequest(`{"type":"bogus"}`))
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Code != "invalid_tool_choice" || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) {
		t.Fatalf("got %v, want a marked invalid_tool_choice", err)
	}
}

func TestNormalizeToolChoice_UnknownShapeIsRejected(t *testing.T) {
	for _, choice := range []string{
		`{"type":"sometimes"}`,
		`{"type":"tool"}`,
		`{"type":"function","function":{}}`,
		`{}`,
		`"always"`,
		`42`,
		`[]`,
		// Flat and nested names that disagree select no function.
		`{"type":"function","name":"lookup_order","function":{"name":"cancel_order"}}`,
		// A single-call flag that is not a boolean is invalid, not absent.
		`{"type":"any","disable_parallel_tool_use":"true"}`,
		`{"type":"any","disable_parallel_tool_use":null}`,
		`{"type":"tool","name":"lookup_order","disable_parallel_tool_use":1}`,
	} {
		t.Run(choice, func(t *testing.T) {
			_, err := normalizeToolChoice(toolChoiceRequest(choice))
			if err == nil {
				t.Fatal("expected an error")
			}
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("error %T is not an APIError", err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != "invalid_tool_choice" {
				t.Errorf("got %d %q, want 400 invalid_tool_choice", apiErr.Status, apiErr.Code)
			}
		})
	}
}

func TestNormalizeToolChoice_RejectionDoesNotEchoRequestContent(t *testing.T) {
	const marker = "zq9-unique-marker-7f3"
	for _, choice := range []string{
		`"` + marker + `"`,
		`{"type":"` + marker + `"}`,
		`{"` + marker + `":1}`,
	} {
		_, err := normalizeToolChoice(toolChoiceRequest(choice))
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("%s: want an APIError, got %v", choice, err)
		}
		if strings.Contains(apiErr.Message, marker) || strings.Contains(err.Error(), marker) {
			t.Errorf("%s: error reflects request content: %q", choice, apiErr.Message)
		}
	}
}

func TestNormalizeToolChoice_NativeDisableParallelToolUseBecomesParallelFalse(t *testing.T) {
	req := toolChoiceRequest(`{"type":"any","disable_parallel_tool_use":true}`)
	req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}}
	out, err := normalizeToolChoice(req)
	if err != nil {
		t.Fatal(err)
	}
	if out.ParallelToolCalls == nil || *out.ParallelToolCalls {
		t.Fatalf("parallel_tool_calls = %v, want false", out.ParallelToolCalls)
	}
	if req.ParallelToolCalls != nil {
		t.Error("the caller's request was mutated")
	}
	br, _ := translateRequest(out)
	if br.ToolChoice == nil || br.ToolChoice.Type != "any" || !br.ToolChoice.DisableParallelToolUse {
		t.Errorf("tool_choice = %+v, want any with disable_parallel_tool_use", br.ToolChoice)
	}
}

// The entry points must normalise a native tool_choice before translating it.
func TestChatAndStream_NativeAnyToolChoiceReachesUpstreamAsAny(t *testing.T) {
	var mu sync.Mutex
	var bodies [][]byte
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		bodies = append(bodies, b)
		mu.Unlock()
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(`{"message":"stop here"}`))
	}))
	defer server.Close()
	p := newTestProvider(t, server.URL)
	defer p.Close()

	newReq := func() *models.ChatCompletionRequest {
		req := toolChoiceRequest(`{"type":"any"}`)
		req.Model = "us.test-profile" // Converse requires the normalized required string.
		req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup_order", Parameters: json.RawMessage(`{"type":"object"}`)}}}
		return req
	}
	_, _ = p.ChatCompletion(context.Background(), newReq())
	chunks, errs := p.StreamChatCompletion(context.Background(), newReq())
	for range chunks {
	}
	for range errs {
	}

	mu.Lock()
	defer mu.Unlock()
	if len(bodies) != 2 {
		t.Fatalf("upstream saw %d requests, want 2 (chat and stream)", len(bodies))
	}
	for i, body := range bodies {
		var cr converseRequest
		if err := json.Unmarshal(body, &cr); err != nil {
			t.Fatalf("request %d: %v", i, err)
		}
		if cr.ToolConfig == nil || cr.ToolConfig.ToolChoice["any"] == nil {
			t.Errorf("request %d: toolConfig = %+v, want toolChoice.any", i, cr.ToolConfig)
		}
	}
}

// Native none must leave no callable declaration upstream through either entry
// point. Without normalisation the object keeps the declared function and sends
// no choice, so the model may still call it; an absent tool_choice alone does
// not tell the two apart.
func TestChatAndStream_NativeNoneSendsNoCallableTools(t *testing.T) {
	var mu sync.Mutex
	var bodies [][]byte
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		mu.Lock()
		bodies = append(bodies, b)
		mu.Unlock()
		w.WriteHeader(http.StatusBadRequest)
		_, _ = w.Write([]byte(`{"message":"stop here"}`))
	}))
	defer server.Close()
	p := newTestProvider(t, server.URL)
	defer p.Close()

	newReq := func() *models.ChatCompletionRequest {
		req := toolChoiceRequest(`{"type":"none"}`)
		req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "lookup_order"}}}
		return req
	}
	_, _ = p.ChatCompletion(context.Background(), newReq())
	chunks, errs := p.StreamChatCompletion(context.Background(), newReq())
	for range chunks {
	}
	for range errs {
	}

	mu.Lock()
	defer mu.Unlock()
	if len(bodies) != 2 {
		t.Fatalf("upstream saw %d requests, want 2 (chat and stream)", len(bodies))
	}
	for i, body := range bodies {
		var br bedrockRequest
		if err := json.Unmarshal(body, &br); err != nil {
			t.Fatalf("request %d: %v", i, err)
		}
		if len(br.Tools) != 0 || br.ToolChoice != nil {
			t.Errorf("request %d: tools = %+v, tool_choice = %+v, want no callable declaration", i, br.Tools, br.ToolChoice)
		}
	}
}

func TestConverseRefusesUnsatisfiableChoiceBeforeDispatch(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("unsatisfiable choice reached the upstream")
		w.WriteHeader(http.StatusBadRequest)
	}))
	defer server.Close()
	p := newTestProvider(t, server.URL)
	defer p.Close()
	for _, choice := range []string{`{"type":"any"}`, `{"type":"tool","name":"missing"}`} {
		req := toolChoiceRequest(choice)
		req.Model = "us.test-profile"
		if choice != `{"type":"any"}` {
			req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "other"}}}
		}
		_, err := p.ChatCompletion(context.Background(), req)
		if !routing.IsGatewayToolRefusal(err) {
			t.Errorf("chat %s: got %v, want a local refusal", choice, err)
		}
		chunks, errs := p.StreamChatCompletion(context.Background(), req)
		for range chunks {
			t.Error("refused stream returned a chunk")
		}
		if err := <-errs; !routing.IsGatewayToolRefusal(err) {
			t.Errorf("stream %s: got %v, want a local refusal", choice, err)
		}
	}
}

func TestNormalizeToolChoice_UnsetAndAllowedToolsPassThrough(t *testing.T) {
	for _, choice := range []string{
		``,
		`null`,
		`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"a"}]}}`,
	} {
		req := toolChoiceRequest(choice)
		out, err := normalizeToolChoice(req)
		if err != nil {
			t.Fatalf("%q: unexpected error: %v", choice, err)
		}
		if out != req {
			t.Errorf("%q: request was copied or changed", choice)
		}
	}
}

// A named function declaration without an explicit "type" is recognized by
// models.Tool.IsFunction(). Bedrock Converse must accept it and emit its
// toolSpec and toolChoice across required, named, and allowed_tools choices
// in both chat and stream modes.
func TestConverse_TypelessFunctionDeclaration(t *testing.T) {
	cases := []struct {
		name       string
		choice     string
		wantAny    bool
		wantToolNm string
	}{
		{"required", `"required"`, true, ""},
		{"native any", `{"type":"any"}`, true, ""},
		{"named function", `{"type":"function","function":{"name":"lookup_order"}}`, false, "lookup_order"},
		{"native tool", `{"type":"tool","name":"lookup_order"}`, false, "lookup_order"},
		{"allowed_tools required", `{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"lookup_order"}}]}}`, true, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var bodies [][]byte
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				b, _ := io.ReadAll(r.Body)
				mu.Lock()
				bodies = append(bodies, b)
				mu.Unlock()
				w.WriteHeader(http.StatusBadRequest)
				_, _ = w.Write([]byte(`{"message":"stop here"}`))
			}))
			defer server.Close()
			p := newTestProvider(t, server.URL)
			defer p.Close()

			newReq := func() *models.ChatCompletionRequest {
				req := toolChoiceRequest(tc.choice)
				req.Model = "us.test-profile"
				var tool models.Tool
				if err := json.Unmarshal([]byte(`{"function":{"name":"lookup_order","parameters":{"type":"object"}}}`), &tool); err != nil {
					t.Fatal(err)
				}
				req.Tools = []models.Tool{tool}
				return req
			}

			_, chatErr := p.ChatCompletion(context.Background(), newReq())
			if routing.IsGatewayToolRefusal(chatErr) {
				t.Fatalf("chat returned local tool refusal: %v", chatErr)
			}
			chunks, errs := p.StreamChatCompletion(context.Background(), newReq())
			for range chunks {
			}
			for err := range errs {
				if routing.IsGatewayToolRefusal(err) {
					t.Fatalf("stream returned local tool refusal: %v", err)
				}
			}

			mu.Lock()
			defer mu.Unlock()
			if len(bodies) != 2 {
				t.Fatalf("upstream saw %d requests, want 2 (chat and stream)", len(bodies))
			}
			for i, body := range bodies {
				var cr converseRequest
				if err := json.Unmarshal(body, &cr); err != nil {
					t.Fatalf("request %d: %v", i, err)
				}
				if cr.ToolConfig == nil || len(cr.ToolConfig.Tools) != 1 || cr.ToolConfig.Tools[0].ToolSpec.Name != "lookup_order" {
					t.Fatalf("request %d: toolConfig = %+v, want toolSpec lookup_order", i, cr.ToolConfig)
				}
				if tc.wantAny {
					if cr.ToolConfig.ToolChoice["any"] == nil {
						t.Errorf("request %d: toolChoice = %+v, want any", i, cr.ToolConfig.ToolChoice)
					}
				} else {
					toolChoice, _ := cr.ToolConfig.ToolChoice["tool"].(map[string]any)
					if toolChoice == nil || toolChoice["name"] != tc.wantToolNm {
						t.Errorf("request %d: toolChoice = %+v, want tool %q", i, cr.ToolConfig.ToolChoice, tc.wantToolNm)
					}
				}
			}
		})
	}
}

func parallelOffRequest(choice string) *models.ChatCompletionRequest {
	req := toolChoiceRequest(choice)
	off := false
	req.ParallelToolCalls = &off
	req.Tools = []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}}}
	return req
}

func TestTranslateRequest_ParallelOffDoesNotTurnToolChoiceNoneIntoAuto(t *testing.T) {
	for _, choice := range []string{`"none"`, `{"type":"none"}`} {
		br, _ := translateRequest(parallelOffRequest(choice))
		if br.ToolChoice != nil {
			t.Errorf("%s: tool_choice = %+v, want none sent", choice, br.ToolChoice)
		}
	}
}

func TestTranslateRequest_ParallelOffStillCarriesTheSettingForOtherChoices(t *testing.T) {
	cases := []struct{ choice, wantType string }{
		{`"auto"`, "auto"},
		{`"required"`, "any"},
		{``, "auto"},
	}
	for _, tc := range cases {
		req := parallelOffRequest(tc.choice)
		if tc.choice == "" {
			req.ToolChoice = nil
		}
		br, _ := translateRequest(req)
		if br.ToolChoice == nil || br.ToolChoice.Type != tc.wantType || !br.ToolChoice.DisableParallelToolUse {
			t.Errorf("choice %q: tool_choice = %+v, want %s with disable_parallel_tool_use", tc.choice, br.ToolChoice, tc.wantType)
		}
	}
}
