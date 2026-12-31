package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing/reqopts"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/testutil/policystream"
)

// TestARequestForSeveralAnswersGetsOne: a provider that makes one answer only is asked
// all the same, and the header names n. Groq is not sent the field, which it refuses.
func TestARequestForSeveralAnswersGetsOne(t *testing.T) {
	const left = "n_unsupported"
	for _, tc := range []struct {
		name   string
		config config.ProviderConfig
		sentN  any // what the provider gets of n
		header string
	}{
		{"claude", config.ProviderConfig{APIFormat: "anthropic"}, nil, left},
		{"bedrock-claude", config.ProviderConfig{APIFormat: "bedrock"}, nil, left},
		{"cohere", config.ProviderConfig{APIFormat: "cohere"}, nil, left},
		{"team-router", config.ProviderConfig{APIFormat: "openai", Type: "openrouter"}, float64(2), left},
		{"fast", config.ProviderConfig{APIFormat: "openai", Type: "Groq"}, nil, left},
		{"seek", config.ProviderConfig{APIFormat: "openai", Type: "deepseek"}, float64(2), left},
		{"search", config.ProviderConfig{APIFormat: "openai", Type: "perplexity"}, float64(2), left},
		{"groq", config.ProviderConfig{APIFormat: "openai"}, float64(2), ""}, // only its name
		{"together", config.ProviderConfig{APIFormat: "openai", Type: "together"}, float64(2), ""},
	} {
		for _, stream := range []bool{false, true} {
			var sent map[string]any
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					sent = map[string]any{}
					_ = json.NewDecoder(r.Body).Decode(&sent)
				}
				writeOneAnswer(w, tc.config.APIFormat, stream)
			}))
			g := newOKGateway(t, func(cfg *config.Config, org *tenant.OrgConfig) {
				entry := tc.config
				entry.BaseURL, entry.APIKey = upstream.URL, "synthetic-key"
				own := &tenant.ProviderConfig{Enabled: true, APIKey: "org-key", Models: []string{"my-model"}}
				if entry.APIFormat == "bedrock" {
					entry.AWSRegion, entry.AWSAccessKeyID, entry.AWSSecretAccessKey = "us-east-1", "synthetic", "synthetic"
					own.AWSRegion, own.AWSAccessKeyID, own.AWSSecretAccessKey = "us-east-1", "synthetic", "synthetic"
				}
				cfg.Providers = map[string]config.ProviderConfig{tc.name: entry}
				org.Providers = map[string]*tenant.ProviderConfig{tc.name: own}
			})
			w := g.send(t, "/v1/chat/completions", "application/json",
				[]byte(fmt.Sprintf(`{"model":"my-model","messages":[{"role":"user","content":"hi"}],"n":2,"max_tokens":9,"stream":%v}`, stream)))
			upstream.Close()
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"content":"ok"`) {
				t.Errorf("%s, stream %v: %d %s", tc.name, stream, w.Code, w.Body)
			}
			if n := strings.Count(w.Body.String(), `"finish_reason":"stop"`); !stream && n != 1 {
				t.Errorf("%s: %d answers, want one; %s", tc.name, n, w.Body)
			}
			if sent["n"] != tc.sentN {
				t.Errorf("%s, stream %v: n = %v was sent, want %v", tc.name, stream, sent["n"], tc.sentN)
			}
			if got := w.Header().Get("x-agentcc-translation-drops"); got != tc.header {
				t.Errorf("%s, stream %v: x-agentcc-translation-drops = %q, want %q", tc.name, stream, got, tc.header)
			}
		}
	}
}

// writeOneAnswer is the answer "ok" in a provider's own form.
func writeOneAnswer(w http.ResponseWriter, format string, stream bool) {
	if stream {
		policystream.Reply(w, format, false)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	switch format {
	case "anthropic", "bedrock":
		fmt.Fprint(w, `{"id":"m","type":"message","role":"assistant","model":"my-model","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":1}}`)
	case "cohere":
		fmt.Fprint(w, `{"id":"m","finish_reason":"COMPLETE","message":{"role":"assistant","content":[{"type":"text","text":"ok"}]},"usage":{"tokens":{"input_tokens":3,"output_tokens":1}}}`)
	default:
		fmt.Fprint(w, `{"id":"m","object":"chat.completion","model":"my-model","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}`)
	}
}

// TestMultipleChoicesOnRoutedRequests: n > 1 reaches an OpenAI-format upstream
// as sent, OpenRouter included, streamed or not, and that upstream decides.
func TestMultipleChoicesOnRoutedRequests(t *testing.T) {
	g := newRoutingGateway(t, byokOrg())
	for _, fields := range []string{`"n":2`, `"n":2,"stream":true`} {
		if w := g.chat(t, body(managedModel, fields)); w.Code != http.StatusOK {
			t.Fatalf("%s to the organization's OpenRouter key: status %d body %s", fields, w.Code, w.Body)
		}
		if got := lastBody(t, g.openrouter)["n"]; got != float64(2) {
			t.Fatalf("%s: OpenRouter upstream n = %v, want 2", fields, got)
		}
	}

	if w := g.chat(t, body("gpt-4o", `"n":2`)); w.Code != http.StatusOK {
		t.Fatalf("n > 1 to the operator provider: status %d body %s", w.Code, w.Body)
	}
	if got := lastBody(t, g.operator)["n"]; got != float64(2) {
		t.Fatalf("operator upstream n = %v, want 2", got)
	}
}

// A request for several managed answers keeps the refusal of the managed allowlist.
func TestSeveralManagedAnswersAreRefused(t *testing.T) {
	m := newRoutingGateway(t, managedOrg())
	expect400(t, m.chat(t, body(managedModel, `"n":3`)), reqopts.CodeUnsupportedFieldForManaged, "n")
}

// TestMultipleChoicesOnAnAnthropicProvider: the Anthropic API has no n, so the
// request is answered with the one choice that API returns, and n is not sent.
func TestMultipleChoicesOnAnAnthropicProvider(t *testing.T) {
	const model = "claude-sonnet-5-5"
	sent := make(chan map[string]any, 4)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path != "/v1/messages" {
			_, _ = w.Write([]byte(`{"data":[]}`))
			return
		}
		var request map[string]any
		_ = json.NewDecoder(r.Body).Decode(&request)
		sent <- request
		_, _ = w.Write([]byte(`{"id":"msg_1","type":"message","role":"assistant","model":"` + model +
			`","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":1}}`))
	}))
	defer upstream.Close()

	off := false
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "choices", Key: "sk-choices", Owner: "t", KeyType: "internal"}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic-key",
		APIFormat: "anthropic", Models: []string{model}, AutoDiscover: &off}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	srv.ready.Store(true)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body(model, `"n":2`)))
	req.Header.Set("Authorization", "Bearer sk-choices")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)

	var answer struct {
		Choices []json.RawMessage `json:"choices"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil || w.Code != http.StatusOK || len(answer.Choices) != 1 {
		t.Fatalf("status %d, %d choices, want 200 with one; body %s", w.Code, len(answer.Choices), w.Body)
	}
	if len(sent) != 1 {
		t.Fatalf("the upstream received %d requests, want 1", len(sent))
	}
	if _, ok := (<-sent)["n"]; ok {
		t.Fatal("n was sent to the Anthropic API")
	}
}

func TestOperatorGuardrailChecksOmitsSecrets(t *testing.T) {
	checks := operatorGuardrailChecks(&config.Config{
		Guardrails: config.GuardrailsConfig{
			Enabled: true,
			Rules: []config.GuardrailRuleConfig{
				{Name: "pii-detection", Stage: "pre", Action: "block", Config: map[string]interface{}{"api_key": "top-secret"}},
			},
		},
	})
	if len(checks) != 1 || checks[0]["name"] != "pii-detection" || checks[0]["action"] != "block" {
		t.Fatalf("unexpected checks: %+v", checks)
	}
	if _, leaked := checks[0]["config"]; leaked {
		t.Fatal("operatorGuardrailChecks must not include rule config or secrets")
	}
}
