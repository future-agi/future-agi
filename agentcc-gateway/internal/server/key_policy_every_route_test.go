package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// policyRoutes is a request on every route on which a policy can read the whole request.
// The model %s stands in its path or its body, and a provider in format answers it. On the
// last two only the organization's own checks do: they refuse a key's policy that blocks.
var policyRoutes = []struct{ name, path, format, body string }{
	{"chat", "/v1/chat/completions", "openai", `{"model":"%s","messages":[{"role":"user","content":"hello"}]}`},
	{"chat, streamed", "/v1/chat/completions", "openai", `{"model":"%s","stream":true,"messages":[{"role":"user","content":"hello"}]}`},
	{"completions", "/v1/completions", "openai", `{"model":"%s","prompt":"hello"}`},
	{"embeddings", "/v1/embeddings", "openai", `{"model":"%s","input":"hello"}`},
	{"speech", "/v1/audio/speech", "openai", `{"model":"%s","input":"hello","voice":"alloy"}`},
	{"messages, as written", "/v1/messages", "anthropic", `{"model":"%s","max_tokens":9,"messages":[{"role":"user","content":"hello"}]}`},
	{"messages, as written and streamed", "/v1/messages", "anthropic", `{"model":"%s","max_tokens":9,"stream":true,"messages":[{"role":"user","content":"hello"}]}`},
	{"messages, translated", "/v1/messages", "openai", `{"model":"%s","max_tokens":9,"messages":[{"role":"user","content":"hello"}]}`},
	{"responses", "/v1/responses", "openai", `{"model":"%s","input":"hello"}`},
	{"responses, streamed", "/v1/responses", "openai", `{"model":"%s","input":"hello","stream":true}`},
	{"generateContent", "/v1beta/models/%s:generateContent", "gemini", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"streamGenerateContent", "/v1beta/models/%s:streamGenerateContent", "gemini", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"generateContent, translated", "/v1beta/models/%s:generateContent", "openai", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"streamGenerateContent, translated", "/v1beta/models/%s:streamGenerateContent", "openai", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"countTokens", "/v1beta/models/%s:countTokens", "gemini", `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`},
	{"embedContent", "/v1beta/models/%s:embedContent", "gemini", `{"content":{"parts":[{"text":"hello"}]}}`},
}

// A rule on the model holds on every route: one that denies it refuses the call, and one
// that allows it alone lets it through. So for the organization's own check and for a
// policy of the key, which is asked for the model by an alias too, but on /v1/responses.
func TestAPolicyReadsTheModelOnEveryRoute(t *testing.T) {
	for _, tc := range []struct {
		rule string
		code int
	}{
		{`request.model == "first"`, 403},
		{`!(request.model in ["first", "fast"])`, 200},
		{`request.model == "other"`, 200},
		{`request.model != "other"`, 403},
		{`request.model matches "^$"`, 200},
	} {
		for _, of := range []string{"the key", "the organization"} {
			routes, names := policyRoutes, []string{"first"}
			if of == "the key" {
				routes, names = policyRoutes[:len(policyRoutes)-2], []string{"first", "fast"}
			}
			for _, rt := range routes {
				for _, asked := range names {
					if asked != "first" && rt.path == "/v1/responses" {
						continue // a policy reads the alias there
					}
					t.Run(strings.Join([]string{tc.rule, of, rt.name, asked}, "/"), func(t *testing.T) {
						answers := &dialectUpstream{reply: "the answer"}
						calls := 0
						up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
							body, _ := io.ReadAll(r.Body)
							r.Body = io.NopCloser(bytes.NewReader(body))
							if r.Method == http.MethodPost {
								calls++
							}
							switch path := r.URL.Path; {
							case path == "/v1/audio/speech":
								fmt.Fprint(w, "the answer")
							case path == "/v1/completions":
								fmt.Fprint(w, `{"id":"c","object":"text_completion","model":"first","choices":[{"index":0,"text":"the answer","finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}`)
							case strings.HasSuffix(path, ":countTokens"):
								fmt.Fprint(w, `{"totalTokens":5}`)
							case strings.HasSuffix(path, ":embedContent"):
								fmt.Fprint(w, `{"embedding":{"values":[0.1,0.2]}}`)
							default:
								answers.ServeHTTP(w, r)
							}
						}))
						defer up.Close()
						rule := map[string]interface{}{"expression": tc.rule}
						cfg := &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{"models": {Enabled: true, Action: "block", ConfidenceThreshold: .5, Config: rule}}}
						if of == "the key" {
							cfg = &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("models", "enforce", "block", true, rule)}}
						}
						srv, _ := runtimePolicyServer(t, up.URL, cfg, nil, func(c *config.Config) {
							c.Providers["one"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: rt.format, Models: []string{"first"}}
							c.Routing.Targets = map[string][]config.RoutingTargetConfig{"fast": {{Provider: "one", ModelOverride: "first"}}}
						})
						defer srv.asyncWorker.Stop()
						w := policyRouteSend(srv, rt.path, rt.body, asked)
						if want := map[int]int{200: 1}[tc.code]; w.Code != tc.code || calls != want {
							t.Errorf("HTTP %d after %d calls, want %d after %d: %.200s", w.Code, calls, tc.code, want, w.Body)
						}
					})
				}
			}
		}
	}
}

func policyRouteSend(srv *Server, path, body, model string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, strings.Replace(path, "%s", model, 1), strings.NewReader(strings.Replace(body, "%s", model, 1)))
	r.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
	r.Header.Set("anthropic-version", "2023-06-01")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// The gateway's own log says once for each key that a policy refuses a request in Google's
// format for its model, and nothing for a refusal that such a request had before.
func TestTheFirstRefusalOfAModelInGooglesFormatIsLogged(t *testing.T) {
	var logs lockedAsyncLogBuffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	up := httptest.NewServer(&dialectUpstream{reply: "the answer"})
	defer up.Close()
	for _, tc := range []struct {
		rule, native string
		lines        int
	}{
		{`request.model == "first"`, "", 1},
		{`request.model == "first"`, "generateContent", 1},
		{`request.model == "first"`, "streamGenerateContent", 1},
		{`len(request.messages) > 0`, "", 0},
		{`request.model != "other"`, "", 0}, // it refused every such request before
	} {
		srv, _ := runtimePolicyServer(t, up.URL, &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("models", "enforce", "block", true, map[string]interface{}{"expression": tc.rule})}}, nil, func(c *config.Config) {
			c.Providers["one"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "gemini", Models: []string{"first"}}
			c.Providers["two"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "openai", Models: []string{"first"}}
			c.Routing.Targets = map[string][]config.RoutingTargetConfig{"translated": {{Provider: "two", ModelOverride: "first"}}, "first": {{Provider: "one", ModelOverride: "first"}}}
		})
		// A translated request had its model before too: nothing is new about its refusal.
		for form, want := range []int{0, tc.lines} {
			before := len(logs.String())
			for _, rt := range policyRoutes {
				translated := strings.HasSuffix(rt.name, "translated")
				if !strings.HasPrefix(rt.path, "/v1beta") || translated != (form == 0) || !translated && tc.native != "" && rt.name != tc.native {
					continue
				}
				model := map[bool]string{true: "translated", false: "first"}[translated]
				for range 3 {
					if w := policyRouteSend(srv, rt.path, rt.body, model); w.Code != 403 {
						t.Errorf("%s, %s: HTTP %d: %s", tc.rule, rt.name, w.Code, w.Body)
					}
				}
			}
			lines := 0
			for line := range strings.Lines(logs.String()[before:]) {
				var entry map[string]any
				if json.Unmarshal([]byte(line), &entry) == nil && strings.Contains(fmt.Sprint(entry["msg"]), "in the Gemini format for its model") {
					lines++
					if entry["key_id"] != "cfg_1" || entry["policy_id"] != "runtime-policy" || entry["guardrail"] != "models" {
						t.Errorf("the line is %s", line)
					}
				}
			}
			if lines != want {
				t.Errorf("%s, %q: %d lines, want %d", tc.rule, tc.native, lines, want)
			}
		}
		srv.asyncWorker.Stop()
	}
}
