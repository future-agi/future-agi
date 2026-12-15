package gemini

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// OME-1514: Gemini must refuse mixed strict/non-strict function tools under AUTO
// and parallel_tool_calls=false with a typed 400 (unsupported_tool_policy) rather
// than silently dropping enforcement.
func TestOME1514_MixedStrictToolsUnderAutoAndParallelFalseRefused400(t *testing.T) {
	p, err := New("gemini", config.ProviderConfig{APIKey: "test-key", BaseURL: "http://127.0.0.1:1"})
	if err != nil {
		t.Fatal(err)
	}

	cases := []struct {
		name string
		body string
	}{
		{
			name: "mixed strict and omitted under default AUTO",
			body: `{"model":"gemini-3.6-flash","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"a","strict":true,"parameters":{"type":"object","properties":{"x":{"type":"string"}},"required":["x"],"additionalProperties":false}}},{"type":"function","function":{"name":"b","parameters":{"type":"object"}}}]}`,
		},
		{
			name: "mixed strict and false under explicit auto",
			body: `{"model":"gemini-3.6-flash","messages":[{"role":"user","content":"hi"}],"tool_choice":"auto","tools":[{"type":"function","function":{"name":"a","strict":true}},{"type":"function","function":{"name":"b","strict":false}}]}`,
		},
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
