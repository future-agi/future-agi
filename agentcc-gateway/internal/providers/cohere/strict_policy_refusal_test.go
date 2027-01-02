package cohere

import (
	"context"
	"errors"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestCohereMixedStrictToolsRefused400(t *testing.T) {
	p, err := New("test-key", config.ProviderConfig{BaseURL: "http://127.0.0.1:1"})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	mixedTools := `[{"type":"function","function":{"name":"a","strict":true,"parameters":{"type":"object"}}},{"type":"function","function":{"name":"b","strict":false,"parameters":{"type":"object"}}}]`

	for _, tc := range []struct {
		name   string
		choice string
	}{
		{"unset", ""},
		{"auto", `"auto"`},
		{"required", `"required"`},
	} {
		t.Run(tc.name+"/non-stream", func(t *testing.T) {
			req := toolChoiceRequest(t, mixedTools, tc.choice, "")
			_, err := p.ChatCompletion(context.Background(), req)
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError, got %T (%v)", err, err)
			}
			if apiErr.Status != 400 || apiErr.Code != "unsupported_tool_policy" {
				t.Fatalf("expected 400 unsupported_tool_policy, got %d %q", apiErr.Status, apiErr.Code)
			}
		})
		t.Run(tc.name+"/stream", func(t *testing.T) {
			req := toolChoiceRequest(t, mixedTools, tc.choice, "")
			chunks, errCh := p.StreamChatCompletion(context.Background(), req)
			for range chunks {
			}
			err := <-errCh
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) {
				t.Fatalf("expected *models.APIError on stream, got %T (%v)", err, err)
			}
			if apiErr.Status != 400 || apiErr.Code != "unsupported_tool_policy" {
				t.Fatalf("expected 400 unsupported_tool_policy on stream, got %d %q", apiErr.Status, apiErr.Code)
			}
		})
	}
}
