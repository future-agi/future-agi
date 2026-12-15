package openai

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
	anthropicwire "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

func TestResponsesBridgePreservesNativeSingleCallPolicy(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(map[bool]string{false: "complete", true: "stream"}[stream], func(t *testing.T) {
			var calls atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				var body map[string]json.RawMessage
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if string(body["parallel_tool_calls"]) != "false" {
					t.Errorf("parallel_tool_calls=%s, want false", body["parallel_tool_calls"])
				}
				if !strings.Contains(string(body["tools"]), "permitted_tool") {
					t.Error("permitted tool missing")
				}
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					sse(w, `{"type":"response.completed","response":{"id":"synthetic","model":"test","status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":1}}}`)
				} else {
					if _, err := io.WriteString(w, `{"id":"synthetic","model":"test","output":[],"usage":{"input_tokens":1,"output_tokens":1}}`); err != nil {
						t.Error(err)
					}
				}
			}))
			defer upstream.Close()
			p := newTestProvider(t, upstream.URL)
			defer func() {
				if err := p.Close(); err != nil {
					t.Error(err)
				}
			}()
			req, _, err := anthropicwire.New().RequestToCanonical([]byte(`{"model":"test","max_tokens":32,"messages":[{"role":"user","content":"synthetic"}],"tools":[{"name":"permitted_tool","input_schema":{"type":"object"}}],"tool_choice":{"type":"auto","disable_parallel_tool_use":true}}`))
			if err != nil {
				t.Fatal(err)
			}
			if stream {
				chunks, errs := p.StreamChatCompletionViaResponses(context.Background(), req)
				for range chunks {
				}
				err = <-errs
			} else {
				_, err = p.ChatCompletionViaResponses(context.Background(), req)
			}
			if err != nil {
				t.Fatal(err)
			}
			if calls.Load() != 1 {
				t.Errorf("calls=%d", calls.Load())
			}
		})
	}
}

func TestResponsesBridgeRefusesCallerContextsBeforeDispatch(t *testing.T) {
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if _, err := io.WriteString(w, `{"id":"synthetic","output":[]}`); err != nil {
			t.Error(err)
		}
	}))
	defer upstream.Close()
	p := newTestProvider(t, upstream.URL)
	defer func() {
		if err := p.Close(); err != nil {
			t.Error(err)
		}
	}()
	req, _, err := anthropicwire.New().RequestToCanonical([]byte(`{"model":"test","max_tokens":32,"messages":[{"role":"user","content":"synthetic"}],"tools":[{"name":"restricted_tool","allowed_callers":["code_execution_20260120"],"input_schema":{"type":"object"}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	_, err = p.ChatCompletionViaResponses(context.Background(), req)
	if apiErr, ok := err.(*models.APIError); !ok || apiErr.Status != 400 {
		t.Errorf("completion error=%v, want 400", err)
	}
	chunks, errs := p.StreamChatCompletionViaResponses(context.Background(), req)
	for range chunks {
	}
	err = <-errs
	if apiErr, ok := err.(*models.APIError); !ok || apiErr.Status != 400 {
		t.Errorf("stream error=%v, want 400", err)
	}
	if calls.Load() != 0 {
		t.Errorf("restricted request reached provider: calls=%d", calls.Load())
	}
}

func TestResponsesBridgeRefusesConflictingFunctionSelectors(t *testing.T) {
	const flatName = "func_alpha_private_a"
	const nestedName = "func_beta_private_b"

	twoTools := []models.Tool{
		{Type: "function", Function: models.ToolFunction{Name: flatName, Parameters: json.RawMessage(`{"type":"object"}`)}},
		{Type: "function", Function: models.ToolFunction{Name: nestedName, Parameters: json.RawMessage(`{"type":"object"}`)}},
	}

	cases := []struct {
		name   string
		choice string
	}{
		{
			name:   "direct conflicting flat and nested names",
			choice: `{"type":"function","name":"` + flatName + `","function":{"name":"` + nestedName + `"}}`,
		},
		{
			name:   "allowed_tools conflicting flat and nested names",
			choice: `{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","name":"` + flatName + `","function":{"name":"` + nestedName + `"}}]}}`,
		},
	}

	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			mode := "chat"
			if stream {
				mode = "stream"
			}
			t.Run(tc.name+"/"+mode, func(t *testing.T) {
				var calls atomic.Int32
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					w.WriteHeader(http.StatusOK)
					_, _ = io.WriteString(w, `{"id":"synthetic","model":"gpt-5.6-terra","output":[]}`)
				}))
				defer upstream.Close()
				p := newTestProvider(t, upstream.URL)
				defer func() {
					if err := p.Close(); err != nil {
						t.Error(err)
					}
				}()

				req := &models.ChatCompletionRequest{
					Model:      "gpt-5.6-terra",
					Messages:   []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
					Tools:      twoTools,
					ToolChoice: json.RawMessage(tc.choice),
					Stream:     stream,
				}
				var err error
				if stream {
					chunks, errs := p.StreamChatCompletionViaResponses(context.Background(), req)
					for range chunks {
					}
					err = <-errs
				} else {
					_, err = p.ChatCompletionViaResponses(context.Background(), req)
				}
				var apiErr *models.APIError
				if !errors.As(err, &apiErr) {
					t.Fatalf("error = %v, want *models.APIError", err)
				}
				if apiErr.Status != http.StatusBadRequest || apiErr.Code != "invalid_tool_choice" || !apiErr.IsToolRefusal() || !routing.IsGatewayToolRefusal(err) {
					t.Errorf("got status=%d code=%q marked=%v routing=%v, want marked 400 invalid_tool_choice", apiErr.Status, apiErr.Code, apiErr.IsToolRefusal(), routing.IsGatewayToolRefusal(err))
				}
				if strings.Contains(apiErr.Message, flatName) || strings.Contains(apiErr.Message, nestedName) || strings.Contains(err.Error(), flatName) || strings.Contains(err.Error(), nestedName) {
					t.Errorf("refusal echoed caller function name: %q", apiErr.Message)
				}
				if calls.Load() != 0 {
					t.Errorf("conflicting selector reached upstream %d time(s)", calls.Load())
				}
			})
		}
	}

	t.Run("agreeing flat and nested names translate cleanly", func(t *testing.T) {
		req := &models.ChatCompletionRequest{
			Model:      "gpt-5.6-terra",
			Messages:   []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
			Tools:      twoTools,
			ToolChoice: json.RawMessage(`{"type":"function","name":"` + flatName + `","function":{"name":"` + flatName + `"}}`),
		}
		got, apiErr := toResponsesRequest(req, false)
		if apiErr != nil {
			t.Fatalf("unexpected error: %v", apiErr)
		}
		want := `{"type":"function","name":"` + flatName + `"}`
		if string(got.ToolChoice) != want {
			t.Errorf("tool_choice = %s, want %s", got.ToolChoice, want)
		}
	})
}
