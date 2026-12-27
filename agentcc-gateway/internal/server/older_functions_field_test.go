package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// OpenAI's field for functions from before tools reaches the providers that have it. Where
// it does not reach the model, the answer says so.
func TestTheOlderFunctionsFieldIsNamedWhenItIsLeftOut(t *testing.T) {
	var sent string
	answers := &dialectUpstream{reply: "the answer"}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			body, _ := io.ReadAll(r.Body)
			sent = string(body)
			r.Body = io.NopCloser(strings.NewReader(sent))
		}
		for _, a := range upInt2Adapters { // the forms that answers does not have
			if (a.format == "cohere" || a.format == "bedrock") && strings.HasSuffix(r.URL.Path, a.path) {
				_, _ = io.WriteString(w, upInt2Body(a, ""))
				return
			}
		}
		answers.ServeHTTP(w, r)
	}))
	defer up.Close()
	for _, p := range []struct {
		format, model string
		takes         bool
	}{
		{"openai", "model-x", true},
		{"anthropic", "claude-x", false}, {"gemini", "gemini-x", false}, {"cohere", "command-x", false},
		{"bedrock", "anthropic.claude-x", false}, {"bedrock", "us.anthropic.claude-x", false},
	} {
		srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{}, nil, func(c *config.Config) {
			pc := config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: p.format, Models: []string{p.model}}
			if p.format == "bedrock" {
				pc.APIKey, pc.AWSAccessKeyID, pc.AWSSecretAccessKey, pc.AWSRegion = "", "SYNTHETIC", "synthetic", "us-east-1"
			}
			c.Providers["vendor"] = pc
		})
		for _, stream := range []string{"", `"stream":true,`} {
			if stream != "" && (p.format == "cohere" || p.format == "bedrock") {
				continue // answered whole here
			}
			for functions, offers := range map[string]bool{`[{"name":"ping","parameters":{"type":"object"}}]`: true, `[]`: false, `null`: false} {
				sent = ""
				w := policyRouteSend(srv, "/v1/chat/completions", `{"model":"`+p.model+`",`+stream+`"max_tokens":9,"messages":[{"role":"user","content":"hi"}],"functions":`+functions+`}`, "")
				named := strings.Contains(w.Header().Get("x-agentcc-translation-drops"), "functions_unsupported")
				if want := offers && !p.takes; named != want || w.Code != http.StatusOK {
					t.Errorf("%s, %s with %s: the header names it %t, want %t (HTTP %d: %.200s)", p.format, p.model, functions, named, want, w.Code, w.Body)
				}
				if reached := strings.Contains(sent, `"ping"`); sent == "" || reached != (offers && p.takes) {
					t.Errorf("%s, %s with %s: the function reached the provider %t: %.300s", p.format, p.model, functions, reached, sent)
				}
			}
		}
		srv.asyncWorker.Stop()
	}
	request := &models.ChatCompletionRequest{Extra: map[string]json.RawMessage{"functions": json.RawMessage(`[{"name":"ping"}]`)}}
	for name, route := range map[string]models.ChatRoute{"a connected account": models.RouteAccount, "MiniMax": models.RouteMiniMax} { // the two that no server above has
		if got := models.OmittedParams(route, request); len(got) != 1 || got[0] != "functions" {
			t.Errorf("%s leaves out %q", name, got)
		}
	}
}
