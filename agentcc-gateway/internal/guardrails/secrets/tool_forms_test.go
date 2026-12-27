package secrets

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A secret in a tools entry is found wherever a provider can read a text of the tool.
func TestASecretInEachFormOfATool(t *testing.T) {
	const secret = "AKIA" + "QYLPMN5HFIQR7BBC"
	block, mask := New(map[string]any{}), New(map[string]any{"remediation": "mask"})
	for _, entry := range []string{
		`{"type":"builtin_function","function":{"name":"f","description":"SECRET"}}`,
		`{"type":"builtin_function","function":{"name":"f","Description":"SECRET"}}`,
		`{"type":"builtin_function","Function":{"name":"f","description":"SECRET"}}`,
		`{"type":"builtin_function","function":{"name":"f","Parameters":{"type":"object","description":"SECRET"}}}`,
		`{"type":"builtin_function","function":{"name":"f","description":"SECRET"},"Function":{"name":"f"}}`,
		`{"type":"custom","custom":{"name":"f","description":"SECRET"},"Custom":{"name":"f"}}`,
		`{"type":"custom","custom":{"name":"f","Description":"SECRET"}}`,
		`{"type":"builtin_function","function":{"name":"f","description":"SECRET"},"Function":{"name":"f","description":"another text"}}`,
		`{"type":"custom","custom":{"name":"f","description":"SECRET"},"Custom":{"name":"f","description":"another text"}}`,
		`{"type":"custom","custom":{"name":"f"},"function":{"name":"f","description":"SECRET"}}`,
	} {
		for text, pass := range map[string]bool{secret: false, "what it does": true} {
			req := &models.ChatCompletionRequest{}
			if err := json.Unmarshal([]byte(`{"model":"m","messages":[],"tools":[`+strings.Replace(entry, "SECRET", text, 1)+`]}`), req); err != nil {
				t.Fatal(err)
			}
			if got := block.Check(context.Background(), &guardrails.CheckInput{Request: req}); got.Pass != pass {
				t.Errorf("%s with %q: pass %t: %s", entry, text, got.Pass, got.Message)
			}
			// Text that goes on with the caller's bytes cannot be masked, so the check says where.
			if got := mask.Check(context.Background(), &guardrails.CheckInput{Request: req, Action: guardrails.ActionMask}); (got.Places == nil) != pass {
				t.Errorf("masking, %s with %q: %+v", entry, text, got)
			}
		}
	}
}

// The secrets of the messages and those of a custom tool count together.
func TestSecretsInAMessageAndInATool(t *testing.T) {
	const one, two = "AKIA" + "QYLPMN5HFIQR7BBC", "AKIA" + "QYLPMN5HFIQR7BBD"
	for description, want := range map[string]float64{"what it does": 0.5, "uses " + one: 0.5, "uses " + two: 1} {
		req := &models.ChatCompletionRequest{}
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[{"role":"user","content":"`+one+`"}],"tools":[{"type":"custom","custom":{"name":"f","description":"`+description+`"}}]}`), req); err != nil {
			t.Fatal(err)
		}
		if got := New(map[string]any{"max_secrets": 2}).Check(context.Background(), &guardrails.CheckInput{Request: req}); got.Pass || got.Score != want {
			t.Errorf("%s: %+v, want a score of %v", description, got, want)
		}
	}
}
