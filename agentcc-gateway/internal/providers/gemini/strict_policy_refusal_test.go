package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// OME-1514: Gemini must refuse parallel_tool_calls=false (and native
// disable_parallel_tool_use=true) with a typed 400 (unsupported_tool_policy)
// rather than silently dropping enforcement.
func TestOME1514_ParallelFalseRefused400(t *testing.T) {
	p, err := New("gemini", config.ProviderConfig{APIKey: "test-key", BaseURL: "http://127.0.0.1:1"})
	if err != nil {
		t.Fatal(err)
	}

	cases := []struct {
		name string
		body string
	}{
		{
			name: "parallel_tool_calls false with callable tool",
			body: `{"model":"gemini-3.6-flash","messages":[{"role":"user","content":"hi"}],"parallel_tool_calls":false,"tools":[{"type":"function","function":{"name":"a","parameters":{"type":"object"}}}]}`,
		},
		{
			name: "native disable_parallel_tool_use true",
			body: `{"model":"gemini-3.6-flash","messages":[{"role":"user","content":"hi"}],"tool_choice":{"type":"auto","disable_parallel_tool_use":true},"tools":[{"type":"function","function":{"name":"a","parameters":{"type":"object"}}}]}`,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(tc.body), &req); err != nil {
				t.Fatalf("unmarshal: %v", err)
			}
			_, err := p.ChatCompletion(context.Background(), &req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %v", err)
			}
			if apiErr.Status != http.StatusBadRequest || apiErr.Code != "unsupported_tool_policy" {
				t.Fatalf("got status=%d code=%q msg=%q, want 400 unsupported_tool_policy", apiErr.Status, apiErr.Code, apiErr.Message)
			}
		})
	}
}

// Mixed strict and non-strict function tools under AUTO (the shape PydanticAI
// emits when simple tools have strict:true and optional/union/dict tools have
// strict:false or omitted) degrade gracefully to AUTO with normalized schemas
// and strict_unsupported drop observability instead of refusing with 400.
func TestMixedStrictToolsUnderAutoDegradeWithDropNote(t *testing.T) {
	p, err := New("gemini", config.ProviderConfig{APIKey: "test-key", BaseURL: "http://127.0.0.1:1"})
	if err != nil {
		t.Fatal(err)
	}

	cases := []struct {
		name           string
		body           string
		wantMode       string
		wantDrops      []string
		translatedFrom string
	}{
		{
			name:      "mixed strict and omitted under default AUTO",
			body:      `{"model":"gemini-3.6-flash","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"a","strict":true,"parameters":{"type":"object","properties":{"x":{"type":"string"}},"required":["x"],"additionalProperties":false}}},{"type":"function","function":{"name":"b","parameters":{"type":"object"}}}]}`,
			wantMode:  "",
			wantDrops: []string{"strict_unsupported"},
		},
		{
			name:      "mixed strict and false under explicit auto",
			body:      `{"model":"gemini-3.6-flash","messages":[{"role":"user","content":"hi"}],"tool_choice":"auto","tools":[{"type":"function","function":{"name":"a","strict":true,"parameters":{"type":"object","properties":{"x":{"type":"string"}},"required":["x"],"additionalProperties":false}}},{"type":"function","function":{"name":"b","strict":false,"parameters":{"type":"object"}}}]}`,
			wantMode:  "AUTO",
			wantDrops: []string{"strict_unsupported"},
		},
		{
			name:           "pydantic-ai mixed strict primitive and non-strict dict/union tools",
			body:           `{"model":"gemini-3.8-flash","messages":[{"role":"user","content":"lookup"}],"tool_choice":"auto","tools":[{"type":"function","function":{"name":"get_customer","strict":true,"parameters":{"type":"object","properties":{"customer_id":{"type":"string"}},"required":["customer_id"],"additionalProperties":false}}},{"type":"function","function":{"name":"search_notes","strict":false,"parameters":{"type":"object","properties":{"filters":{"type":"object"},"limit":{"anyOf":[{"type":"integer"},{"type":"null"}]}}}}}]}`,
			wantMode:       "AUTO",
			wantDrops:      []string{"strict"},
			translatedFrom: "responses",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(tc.body), &req); err != nil {
				t.Fatalf("unmarshal: %v", err)
			}
			req.TranslatedFrom = tc.translatedFrom

			route, drops := p.ChatRouteDrops(&req)
			if route != models.RouteGemini {
				t.Fatalf("ChatRouteDrops route = %v, want RouteGemini", route)
			}
			if !slices.Equal(drops, []string{"strict"}) {
				t.Fatalf("ChatRouteDrops drops = %v, want [strict]", drops)
			}
			notes := models.RouteNotes(&req, drops)
			if !slices.Equal(notes, tc.wantDrops) {
				t.Fatalf("RouteNotes = %v, want %v", notes, tc.wantDrops)
			}

			sent := requestSentFor(t, tc.body)
			var mode string
			if rawCfg := sent["toolConfig"]; len(rawCfg) > 0 {
				var cfg struct {
					FunctionCallingConfig struct {
						Mode string `json:"mode"`
					} `json:"functionCallingConfig"`
				}
				if err := json.Unmarshal(rawCfg, &cfg); err != nil {
					t.Fatalf("unmarshal toolConfig: %v", err)
				}
				mode = cfg.FunctionCallingConfig.Mode
			}
			if mode == "VALIDATED" {
				t.Fatalf("mixed strict/non-strict tool set must not upgrade to VALIDATED; toolConfig=%s", sent["toolConfig"])
			}
			if mode != tc.wantMode {
				t.Fatalf("toolConfig mode = %q, want %q (toolConfig=%s)", mode, tc.wantMode, sent["toolConfig"])
			}
			entries := toolsEntries(t, sent)
			if len(entries) != 1 {
				t.Fatalf("tools entries = %d, want 1", len(entries))
			}
			var decls []geminiFuncDecl
			if err := json.Unmarshal(entries[0]["functionDeclarations"], &decls); err != nil {
				t.Fatalf("unmarshal functionDeclarations: %v", err)
			}
			if len(decls) != 2 {
				t.Fatalf("decls = %d, want 2", len(decls))
			}
			// Strict tool schema should be normalized (additionalProperties stripped).
			if bytesContains(decls[0].ParametersJSONSchema, "additionalProperties") {
				t.Errorf("strict tool parameters were not normalized: %s", decls[0].ParametersJSONSchema)
			}
		})
	}
}

func bytesContains(raw json.RawMessage, sub string) bool {
	return len(raw) > 0 && json.Valid(raw) && len(sub) > 0 && func() bool {
		for i := 0; i+len(sub) <= len(raw); i++ {
			if string(raw[i:i+len(sub)]) == sub {
				return true
			}
		}
		return false
	}()
}
