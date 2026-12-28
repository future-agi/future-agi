package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Claude and Amazon Bedrock refuse a function without a schema. The formats of OpenAI and
// Google allow one that has no parameters: it reaches them with the schema that says so,
// from each API and on each way. The other providers get what they got.
func TestAFunctionWithoutParametersReachesClaude(t *testing.T) {
	var sent []byte
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[],"models":[]}`)
			return
		}
		sent = body
		http.Error(w, `{"type":"error","error":{"type":"invalid_request_error","message":"synthetic: seen"}}`, http.StatusBadRequest)
	}))
	defer up.Close()
	const none, strictNone = `{"type":"object","properties":{}}`, `{"type":"object","properties":{},"additionalProperties":false}`
	type provider struct{ name, format, base, model string }
	claude := []provider{
		{"anthropic", "anthropic", "", "claude-x"},
		{"bedrock", "bedrock", "", "anthropic.claude-x"},
		{"bedrock converse", "bedrock", "", "us.anthropic.claude-x"},
		{"bedrock nova", "bedrock", "", "amazon.nova-x"},
		{"vertex", "gemini", "/aiplatform.googleapis.com", "claude-x"},
	}
	others := []provider{{"openai", "openai", "", "model-x"}, {"gemini", "gemini", "", "gemini-x"}}
	for i, p := range append(claude, others...) {
		srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{}, nil, func(c *config.Config) {
			pc := config.ProviderConfig{BaseURL: up.URL + p.base, APIKey: "k", APIFormat: p.format, Models: []string{p.model}}
			if p.format == "bedrock" {
				pc.APIKey, pc.AWSAccessKeyID, pc.AWSSecretAccessKey, pc.AWSRegion = "", "SYNTHETIC", "synthetic", "us-east-1"
			}
			if p.name == "vertex" {
				pc.Headers = map[string]string{"x-gcp-project": "p", "x-gcp-location": "global"}
			}
			c.Providers["vendor"] = pc
		})
		for _, api := range []struct{ name, path, body, field string }{
			{"chat", "/v1/chat/completions", `{"model":%q,"max_tokens":9,"messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"ping"%s}}]}`, "parameters"},
			{"chat, streamed", "/v1/chat/completions", `{"model":%q,"stream":true,"max_tokens":9,"messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"ping"%s}}]}`, "parameters"},
			{"google", "/v1beta/models/" + p.model + ":generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"ping"%s}]}]}`, "parameters"},
			{"messages", "/v1/messages", `{"model":%q,"max_tokens":9,"messages":[{"role":"user","content":"hi"}],"tools":[{"name":"ping"%s}]}`, "input_schema"},
			{"messages, streamed", "/v1/messages", `{"model":%q,"stream":true,"max_tokens":9,"messages":[{"role":"user","content":"hi"}],"tools":[{"name":"ping"%s}]}`, "input_schema"},
			{"count_tokens", "/v1/messages/count_tokens", `{"model":%q,"messages":[{"role":"user","content":"hi"}],"tools":[{"name":"ping"%s}]}`, "input_schema"},
		} {
			if api.name == "count_tokens" && p.format != "anthropic" {
				continue // only Anthropic counts
			}
			for given, want := range map[string]string{
				"": none, "null": none, "{}": none, `{"type":"object"}`: `{"type":"object"}`,
				`{"type":"object","properties":{"host":{"type":"string"}}}`: `{"type":"object","properties":{"host":{"type":"string"}}}`,
				"strict": strictNone,
			} {
				if given == "strict" && api.name == "google" {
					continue // it has no such setting
				}
				field := ""
				switch given {
				case "":
				case "strict":
					field = `,"strict":true`
				default:
					field = `,"` + api.field + `":` + given
				}
				sent = nil
				body := fmt.Sprintf(api.body, p.model, field)
				if api.name == "google" {
					body = fmt.Sprintf(api.body, field)
				}
				w := policyRouteSend(srv, api.path, body, "")
				got := schemaOf(sent)
				if i >= len(claude) {
					if (given == "" || given == "strict") && got != "" || strings.Contains(string(sent), `"properties":{}`) {
						t.Errorf("%s, %s with %q: the function got the schema %s", p.name, api.name, given, got)
					}
					continue
				}
				if got == "" || !jsonSame(t, got, want) {
					t.Errorf("%s, %s with %q: the schema is %q, want %s (HTTP %d: %.200s)", p.name, api.name, given, got, want, w.Code, w.Body)
				}
			}
		}
		srv.asyncWorker.Stop()
	}
}

// schemaOf is the schema of the one function in a request to a provider, "" for none.
func schemaOf(request []byte) string {
	type function struct {
		Schema     json.RawMessage `json:"input_schema"`
		Parameters json.RawMessage
	}
	var r struct {
		Tools []struct {
			function
			Function             function
			FunctionDeclarations []function
		}
		ToolConfig struct {
			Tools []struct {
				ToolSpec struct {
					InputSchema struct{ JSON json.RawMessage }
				}
			}
		}
	}
	if json.Unmarshal(request, &r) != nil {
		return ""
	}
	if len(r.ToolConfig.Tools) == 1 {
		return string(r.ToolConfig.Tools[0].ToolSpec.InputSchema.JSON)
	}
	if len(r.Tools) != 1 {
		return ""
	}
	tool := r.Tools[0]
	for _, f := range append([]function{tool.function, tool.Function}, tool.FunctionDeclarations...) {
		if len(f.Schema) > 0 {
			return string(f.Schema)
		}
		if len(f.Parameters) > 0 {
			return string(f.Parameters)
		}
	}
	return ""
}

func jsonSame(t *testing.T, a, b string) bool {
	t.Helper()
	var x, y any
	if json.Unmarshal([]byte(a), &x) != nil || json.Unmarshal([]byte(b), &y) != nil {
		return false
	}
	p, _ := json.Marshal(x)
	q, _ := json.Marshal(y)
	return string(p) == string(q)
}
