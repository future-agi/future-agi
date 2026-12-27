package anthropic

import (
	"encoding/json"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A tool_use has JSON for its input, so an answer in this form cannot carry the free text
// of a custom call. That is the provider's fault, also when names were shortened.
func TestAnAnswerWithACustomCallIsRefused(t *testing.T) {
	var resp models.ChatCompletionResponse
	if err := json.Unmarshal([]byte(`{"id":"c","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":null,"tool_calls":[{"id":"c1","type":"custom","custom":{"name":"run_code","input":"print(1)"}}]},"finish_reason":"tool_calls"}]}`), &resp); err != nil {
		t.Fatal(err)
	}
	translator := &Translator{}
	_, plain := translator.ResponseFromCanonical(&resp)
	_, mapped := translator.ResponseFromCanonicalWithMapping(&resp, map[string]string{"a": "b"})
	for name, err := range map[string]error{"plain": plain, "with short names": mapped} {
		var refusal *models.APIError
		if !errors.As(err, &refusal) || refusal.Status != http.StatusBadGateway {
			t.Errorf("%s: %v, want a 502", name, err)
		}
	}
}
