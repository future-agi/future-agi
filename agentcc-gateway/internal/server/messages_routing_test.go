package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func messagesRoutingCall(srv *Server, key, model string, stream bool, extra string) *httptest.ResponseRecorder {
	body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hello"}],"max_tokens":32,"stream":%v%s}`, model, stream, extra)
	req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body))
	req.Header.Set("x-api-key", key)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// Native wire upstream, not a provider stub: requests traverse the real
// Anthropic adapter, including translation on the routed path.
func messagesRoutingNative(t *testing.T) *r7Upstream {
	t.Helper()
	u := &r7Upstream{}
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		if r.URL.Path != "/v1/messages" || json.NewDecoder(r.Body).Decode(&body) != nil {
			http.Error(w, "unexpected request", 400)
			return
		}
		u.mu.Lock()
		u.calls = append(u.calls, r7Call{Model: body.Model, Auth: "Bearer " + r.Header.Get("x-api-key")})
		u.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		if body.Model == "org-model" {
			w.WriteHeader(503)
			io.WriteString(w, `{"type":"error","error":{"type":"overloaded_error","message":"synthetic unavailable"}}`)
			return
		}
		if body.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_r\",\"type\":\"message\",\"role\":\"assistant\",\"model\":%q,\"content\":[],\"usage\":{\"input_tokens\":3,\"output_tokens\":0}}}\n\n", body.Model)
			io.WriteString(w, "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\nevent: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\nevent: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\nevent: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":1}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n")
			return
		}
		fmt.Fprintf(w, `{"id":"msg_r","type":"message","role":"assistant","model":%q,"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":3,"output_tokens":1}}`, body.Model)
	}))
	t.Cleanup(u.Close)
	return u
}

func messagesRoutingGateway(t *testing.T, native bool, routing string) (*Server, *r7Upstream) {
	t.Helper()
	up := messagesRoutingNative(t)
	format := "anthropic"
	if !native {
		up = r7StartUpstream(t, func(model string, _ int) bool { return model == "org-model" })
		format = "openai"
	}
	srv := r7Gateway(t, map[string]r7Op{"alpha": {up, []string{"org-model", "org-model-2"}}}, func(cfg *config.Config) {
		p := cfg.Providers["alpha"]
		p.APIFormat = format
		cfg.Providers["alpha"] = p
	})
	r7Push(t, srv, r7OrgA, `{"providers":{"alpha":{"api_key":"org-alpha-key","api_format":"`+format+`","models":["org-model","org-model-2"],"enabled":true}},"routing":`+routing+`}`)
	return srv, up
}

func TestMessagesRoutingOrgFallback(t *testing.T) {
	for _, native := range []bool{false, true} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("native=%v/stream=%v", native, stream), func(t *testing.T) {
				srv, up := messagesRoutingGateway(t, native, `{"model_fallbacks":{"org-model":["org-model-2"]}}`)
				w := messagesRoutingCall(srv, r7CustA, "org-model", stream, "")
				if w.Code != 200 || !strings.Contains(w.Body.String(), `"model":"org-model-2"`) {
					t.Fatalf("fallback -> %d %s; calls %v", w.Code, w.Body, up.snapshot())
				}
				calls := up.snapshot()
				if len(calls) != 2 || calls[0].Model != "org-model" || calls[1].Model != "org-model-2" {
					t.Fatalf("want primary then fallback, got %v", calls)
				}
				if stream && !strings.Contains(w.Body.String(), "event: message_stop") {
					t.Fatalf("Messages stream did not finish: %s", w.Body)
				}
				r7AssertOrgCredentialOnly(t, up)
			})
		}
	}
}

func TestMessagesRoutingFallbackOffAndRetry(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, retry := range []bool{false, true} {
			t.Run(fmt.Sprintf("stream=%v/retry=%v", stream, retry), func(t *testing.T) {
				routing := `{"fallback_enabled":false,"model_fallbacks":{"org-model":["org-model-2"]}}`
				want := 1
				if retry {
					routing = `{"model_fallbacks":{"org-model":["org-model-2"]},"retry":{"enabled":true,"max_retries":1,"initial_delay":"1ms","max_delay":"2ms","multiplier":1,"on_status_codes":[503]}}`
					want = 3
				}
				srv, up := messagesRoutingGateway(t, false, routing)
				w := messagesRoutingCall(srv, r7CustA, "org-model", stream, "")
				if (w.Code == 200) != retry || len(up.snapshot()) != want {
					t.Fatalf("retry=%v -> %d %s, calls %v, want %d calls", retry, w.Code, w.Body, up.snapshot(), want)
				}
			})
		}
	}
}

func TestMessagesRoutingAutoSelectionAndFallback(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			up := r7StartUpstream(t, func(model string, _ int) bool { return model == "gpt-4o-mini" })
			srv := r7Gateway(t, map[string]r7Op{"alpha": {up, []string{"gpt-4o-mini", "gpt-4o"}}}, nil)
			r7Push(t, srv, r7OrgA, `{"providers":{"alpha":{"api_key":"org-alpha-key","api_format":"openai","models":["gpt-4o-mini","gpt-4o"],"enabled":true}},"routing":{"auto":{"preference":"cost","candidates":["gpt-4o-mini","gpt-4o"]}}}`)
			w := messagesRoutingCall(srv, r7CustA, "auto", stream, "")
			calls := up.snapshot()
			if w.Code != 200 || w.Header().Get("x-agentcc-auto-model") != "gpt-4o-mini" || len(calls) != 2 || calls[1].Model != "gpt-4o" {
				t.Fatalf("auto -> %d %s, chosen %q, calls %v", w.Code, w.Body, w.Header().Get("x-agentcc-auto-model"), calls)
			}
			r7AssertOrgCredentialOnly(t, up)
		})
	}
}

func TestMessagesRoutingEligibilityParity(t *testing.T) {
	const model = "openai/gpt-4o-mini"
	for _, policy := range []string{"lock", "data"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", policy, stream), func(t *testing.T) {
				org := optedIn()
				org.Routing = &tenant.RoutingConfig{}
				if policy == "lock" {
					org.Routing.ProviderLock = &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"openrouter"}}
				} else {
					org.Routing.DataPolicy = &tenant.DataPolicyConfig{ZDR: true}
				}
				g := newEligGateway(t, eligOpts{org: org, orModels: map[string]*catalog.Model{model: eligModel(model, 0.1e-6)}})
				chat := g.chat(t, eligChat(model, ""))
				msg := messagesRoutingCall(g.srv, eligKey, model, stream, "")
				var a, b struct {
					Error struct {
						Message string `json:"message"`
					} `json:"error"`
				}
				_ = json.Unmarshal(chat.Body.Bytes(), &a)
				_ = json.Unmarshal(msg.Body.Bytes(), &b)
				if chat.Code != 403 || msg.Code != chat.Code || a.Error.Message != b.Error.Message || len(g.or.received()) != 0 {
					t.Fatalf("chat=%d %s; messages=%d %s; upstream=%v", chat.Code, chat.Body, msg.Code, msg.Body, g.or.received())
				}
			})
		}
	}
}

func TestMessagesRoutingHopEligibilityAndFunding(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, deny := range []string{"policy", "funding"} {
			t.Run(fmt.Sprintf("%s/stream=%v", deny, stream), func(t *testing.T) {
				org := optedIn()
				org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{"qwen/qwen3.7-flash": {"openai/gpt-6-sol"}}}
				if deny == "policy" {
					org.ManagedModels.DenyModels = []string{"openai/gpt-6-sol"}
				}
				g := newEligGateway(t, eligOpts{org: org, orFails: 1, orModels: map[string]*catalog.Model{
					"qwen/qwen3.7-flash": eligModel("qwen/qwen3.7-flash", 0.03e-6), "openai/gpt-6-sol": eligModel("openai/gpt-6-sol", 5e-6),
				}})
				billing := &refusingBilling{}
				if deny == "funding" {
					g.srv.handlers.SetBilling(billing)
				}
				w := messagesRoutingCall(g.srv, eligKey, "qwen/qwen3.7-flash", stream, "")
				if w.Code < 400 || len(g.or.received()) != 1 {
					t.Fatalf("denied hop dispatched: %d %s, calls %v", w.Code, w.Body, g.or.received())
				}
				if deny == "funding" && billing.asked.Load() != 1 {
					t.Fatalf("funding gate asked %d times, want 1", billing.asked.Load())
				}
			})
		}
	}
}

func TestMessagesRoutingProviderFailover(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			alpha := r7StartUpstream(t, func(string, int) bool { return true })
			beta := r7StartUpstream(t, nil)
			srv := r7Gateway(t, map[string]r7Op{"alpha": {alpha, []string{"org-model"}}, "beta": {beta, []string{"org-model"}}}, nil)
			r7Push(t, srv, r7OrgA, `{"providers":{"alpha":{"api_key":"org-alpha-key","api_format":"openai","models":["org-model"],"enabled":true},"beta":{"api_key":"org-beta-key","api_format":"openai","models":["org-model"],"enabled":true}},"routing":{"failover":{"enabled":true,"max_attempts":2,"on_status_codes":[503]}}}`)
			w := messagesRoutingCall(srv, r7CustA, "org-model", stream, "")
			if w.Code != 200 || alpha.count() != 1 || beta.count() != 1 {
				t.Fatalf("provider failover -> %d %s; alpha=%v beta=%v", w.Code, w.Body, alpha.snapshot(), beta.snapshot())
			}
			r7AssertOrgCredentialOnly(t, alpha, beta)
		})
	}
}

// A chain saved for "writer", or for "Alpha/writer", leaves a call for
// "alpha/writer" on the pass-through: the provider gets the body as written and the
// caller its answer, also where the canonical path would change one of them without
// a word.
func TestMessagesUnderTheFullIDPassThroughAsWritten(t *testing.T) {
	for _, chain := range []string{"writer", "Alpha/writer"} {
		t.Run(chain, func(t *testing.T) { messagesPassThroughAsWritten(t, chain) })
	}
}

func messagesPassThroughAsWritten(t *testing.T, chain string) {
	const answer = `{"id":"msg_1","type":"message","role":"assistant","model":"writer","content":[{"type":"text","text":"ok"}],"stop_reason":"stop_sequence","stop_sequence":"###","usage":{"input_tokens":3,"output_tokens":1}}`
	const events = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"writer\",\"content\":[],\"usage\":{\"input_tokens\":3,\"output_tokens\":0}}}\n\n" +
		"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"refusal\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":1}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
	const tooLarge = `{"type":"error","error":{"type":"request_too_large","message":"too large"}}`
	var status int
	var sent map[string]json.RawMessage
	calls := 0
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return // the gateway warms the connection
		}
		calls++
		sent = nil
		_ = json.NewDecoder(r.Body).Decode(&sent)
		switch {
		case status != 200:
			w.WriteHeader(status)
			io.WriteString(w, tooLarge)
		case string(sent["stream"]) == "true":
			w.Header().Set("Content-Type", "text/event-stream")
			io.WriteString(w, events)
		default:
			w.Header().Set("Content-Type", "application/json")
			io.WriteString(w, answer)
		}
	}))
	t.Cleanup(provider.Close)
	srv := r7Gateway(t, map[string]r7Op{"alpha": {&r7Upstream{Server: provider}, []string{"writer", "spare"}}}, func(cfg *config.Config) {
		p := cfg.Providers["alpha"]
		p.APIFormat = "anthropic"
		cfg.Providers["alpha"] = p
	})
	r7Push(t, srv, r7OrgA, `{"providers":{"alpha":{"api_key":"org-alpha-key","api_format":"anthropic","models":["writer","spare"],"enabled":true}},"routing":{"model_fallbacks":{"`+chain+`":["spare"]}}}`)

	long := strings.Repeat("documents_", 7)
	for _, tt := range []struct {
		name, extra, beta string
		status            int
	}{
		{name: "stop sequences", extra: `,"stop_sequences":["###"]`, status: 200},
		{name: "two text blocks", extra: `,"messages":[{"role":"user","content":[{"type":"text","text":"Total: 1"},{"type":"text","text":"2 items"}]}]`, status: 200},
		{name: "a system message between the others", extra: `,"messages":[{"role":"user","content":"a"},{"role":"system","content":"be short"},{"role":"user","content":"b"}]`, status: 200},
		{name: "tool names over 64 characters", extra: `,"tools":[{"name":"` + long + `search","input_schema":{"type":"object"}},{"name":"` + long + `delete","input_schema":{"type":"object"}}]`, status: 200},
		{name: "a cached system prompt", extra: `,"system":[{"type":"text","text":"x","cache_control":{"type":"ephemeral"}}]`, status: 200},
		{name: "thinking", extra: `,"thinking":{"type":"enabled","budget_tokens":1024}`, status: 200},
		{name: "a beta header", beta: "synthetic-native-feature", status: 200},
		{name: "a request the provider finds too large", status: 413},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tt.name, stream), func(t *testing.T) {
				status, calls = tt.status, 0
				messages := `,"messages":[{"role":"user","content":"hello"}]`
				if strings.Contains(tt.extra, `"messages"`) {
					messages = ""
				}
				body := fmt.Sprintf(`{"model":"alpha/writer","max_tokens":32,"stream":%v%s%s}`, stream, messages, tt.extra)
				req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body))
				req.Header.Set("x-api-key", r7CustA)
				if tt.beta != "" {
					req.Header.Set("anthropic-beta", tt.beta)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)

				if w.Code != tt.status || calls != 1 {
					t.Fatalf("status = %d after %d calls, want %d after one; %s", w.Code, calls, tt.status, w.Body)
				}
				var want map[string]json.RawMessage
				if err := json.Unmarshal([]byte(body), &want); err != nil {
					t.Fatal(err)
				}
				want["model"] = json.RawMessage(`"writer"`)
				if !reflect.DeepEqual(sent, want) {
					t.Errorf("the provider got\n%s\nwant\n%s", sent, want)
				}
				if tt.status != 200 {
					return
				}
				if !stream && w.Body.String() != answer {
					t.Errorf("the caller got %s", w.Body)
				}
				if stream && !strings.Contains(w.Body.String(), `"stop_reason":"refusal"`) {
					t.Errorf("the caller got %s", w.Body)
				}
			})
		}
	}
}

// The chain runs under either name of the model, whichever it is saved for. The Fallbacks
// page offers the plain names, and the model pages show the ids with the provider.
func TestMessagesFallbackRunsForEitherNameOfTheModel(t *testing.T) {
	for _, tt := range []struct {
		model, chain string
		calls        int
	}{
		{"alpha/org-model", "org-model", 2},
		{"Alpha/org-model", "org-model", 2},
		{"alpha/org-model", "alpha/org-model", 2},
		{"alpha/org-model", "Alpha/org-model", 2},
		{"org-model", "org-model", 2},
		{"alpha/org-model", "another-model", 1},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s with a chain for %s/stream=%v", tt.model, tt.chain, stream), func(t *testing.T) {
				srv, up := messagesRoutingGateway(t, true, `{"model_fallbacks":{"`+tt.chain+`":["org-model-2"]}}`)
				w := messagesRoutingCall(srv, r7CustA, tt.model, stream, "")
				if (w.Code == 200) != (tt.calls == 2) || len(up.snapshot()) != tt.calls {
					t.Fatalf("-> %d %s, calls %v, want %d", w.Code, w.Body, up.snapshot(), tt.calls)
				}
			})
		}
	}
}

// The first model's own timeout ends its attempt, not the request: the chain runs
// after it on /v1/messages as on chat. A call without a chain and one with a time that
// its caller set end with it, as before.
func TestMessagesFallbackFollowsTheModelsOwnTimeout(t *testing.T) {
	const limits = `"model_timeouts":{"org-model":"150ms"}`
	for _, tt := range []struct {
		name, format, model, routing string
		header, extra                string
		calls                        int
	}{
		{"plain name", "anthropic", "org-model", `{"model_fallbacks":{"org-model":["org-model-2"]},` + limits + `}`, "", "", 2},
		{"full name", "anthropic", "alpha/org-model", `{"model_fallbacks":{"alpha/org-model":["org-model-2"]},` + limits + `}`, "", "", 2},
		{"full name in another case", "anthropic", "Alpha/org-model", `{"model_fallbacks":{"alpha/org-model":["org-model-2"]},` + limits + `}`, "", "", 2},
		{"a provider of another format", "openai", "alpha/org-model", `{"model_fallbacks":{"org-model":["org-model-2"]},` + limits + `}`, "", "", 2},
		{"no chain", "openai", "org-model", `{` + limits + `}`, "", "", 1},
		{"full name, a chain for the plain one", "anthropic", "alpha/org-model", `{"model_fallbacks":{"org-model":["org-model-2"]},` + limits + `}`, "", "", 2},
		{"the caller's own time", "anthropic", "org-model", `{"model_fallbacks":{"org-model":["org-model-2"]}}`, "150ms", "", 1},
		{"as written, with a chain", "anthropic", "org-model", `{"model_fallbacks":{"org-model":["org-model-2"]},` + limits + `}`, "", `,"thinking":{"type":"adaptive"}`, 2},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tt.name, stream), func(t *testing.T) {
				answers := messagesRoutingNative(t)
				if tt.format == "openai" {
					answers = r7StartUpstream(t, func(string, int) bool { return false })
				}
				up := &r7Upstream{}
				up.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					var body struct {
						Model string `json:"model"`
					}
					_ = json.Unmarshal(raw, &body)
					if r.Method == http.MethodPost {
						up.mu.Lock()
						up.calls = append(up.calls, r7Call{Model: body.Model})
						up.mu.Unlock()
					}
					if body.Model == "org-model" { // longer than its timeout, shorter than the gateway's
						select {
						case <-r.Context().Done():
						case <-time.After(2 * time.Second):
						}
						return
					}
					r.Body = io.NopCloser(strings.NewReader(string(raw)))
					answers.Config.Handler.ServeHTTP(w, r)
				}))
				t.Cleanup(up.Close)
				srv := r7Gateway(t, map[string]r7Op{"alpha": {up, []string{"org-model", "org-model-2"}}}, func(cfg *config.Config) {
					p := cfg.Providers["alpha"]
					p.APIFormat = tt.format
					cfg.Providers["alpha"] = p
				})
				r7Push(t, srv, r7OrgA, `{"providers":{"alpha":{"api_key":"org-alpha-key","api_format":"`+tt.format+`","models":["org-model","org-model-2"],"enabled":true}},"routing":`+tt.routing+`}`)
				body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hello"}],"max_tokens":32,"stream":%v%s}`, tt.model, stream, tt.extra)
				req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body))
				req.Header.Set("x-api-key", r7CustA)
				req.Header.Set("Content-Type", "application/json")
				if tt.header != "" {
					req.Header.Set("x-agentcc-timeout", tt.header)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				want := http.StatusOK
				if tt.calls == 1 {
					want = http.StatusGatewayTimeout
				}
				if w.Code != want || len(up.snapshot()) != tt.calls {
					t.Fatalf("-> %d %s, calls %v, want %d and %d calls", w.Code, w.Body, up.snapshot(), want, tt.calls)
				}
			})
		}
	}
}

// A chain that is saved for the plain name changes nothing for a call that it cannot
// help: the caller gets the same answer as without one, whatever the provider says, and
// the provider gets the same request. "x-agentcc-config" turns it off, and an
// organization with a maximum for a call has none here.
func TestAPlainChainChangesNoMessagesAnswerThatItCannotHelp(t *testing.T) {
	const answered = `{"id":"msg_1","type":"message","role":"assistant","model":"org-model","content":[{"type":"text","text":"synthetic answer","citations":null}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":3,"output_tokens":2,"service_tier":"standard"}}`
	const events = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"org-model\",\"content\":[],\"usage\":{\"input_tokens\":3,\"output_tokens\":1}}}\n\nevent: ping\ndata: {\"type\": \"ping\"}\n\nevent: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\nevent: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"synthetic\"}}\n\nevent: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\nevent: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":2}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
	kinds := map[int]string{400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error", 413: "request_too_large", 429: "rate_limit_error", 500: "api_error", 529: "overloaded_error"}
	type outcome struct {
		code  int
		body  string
		head  http.Header
		sent  []string // to the provider, for the first model
		calls int
	}
	relayed := events
	call := func(t *testing.T, routing string, status int, stream bool, headers map[string]string) outcome {
		var out outcome
		provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost {
				return // the gateway warms the connection
			}
			raw, _ := io.ReadAll(r.Body)
			out.calls++
			if strings.Contains(string(raw), `"org-model"`) {
				out.sent = append(out.sent, string(raw)+r.Header.Get("anthropic-beta"))
			}
			switch {
			case status != http.StatusOK:
				w.WriteHeader(status)
				fmt.Fprintf(w, `{"type":"error","error":{"type":%q,"message":"synthetic: %d"},"request_id":"req_1"}`, kinds[status], status)
			case stream:
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, relayed)
			default:
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, answered)
			}
		}))
		defer provider.Close()
		srv := r7Gateway(t, map[string]r7Op{"alpha": {&r7Upstream{Server: provider}, []string{"org-model", "org-model-2"}}}, func(cfg *config.Config) {
			p := cfg.Providers["alpha"]
			p.APIFormat = "anthropic"
			cfg.Providers["alpha"] = p
		})
		h := srv.handlers // with the plugin that says what a call was charged
		h.engine = pipeline.NewEngine(authplugin.New(h.keyStore, true), costplugin.New(true, testModelDBPtr().Load, h.tenantStore, nil))
		r7Push(t, srv, r7OrgA, `{"providers":{"alpha":{"api_key":"org-alpha-key","api_format":"anthropic","models":["org-model","org-model-2"],"enabled":true}}`+routing+`}`)
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(fmt.Sprintf(`{"model":"alpha/org-model","max_tokens":32,"stream":%v,"system":[{"type":"text","text":"x","cache_control":{"type":"ephemeral"}}],"messages":[{"role":"user","content":"hello"}]}`, stream)))
		req.Header.Set("x-api-key", r7CustA)
		req.Header.Set("X-Request-ID", "req-fixed")
		for name, value := range headers {
			req.Header.Set(name, value)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		out.code, out.body, out.head = w.Code, w.Body.String(), w.Header()
		for _, name := range []string{"X-Agentcc-Latency-Ms", "X-Agentcc-Request-Id", "X-Agentcc-Trace-Id"} {
			out.head.Del(name)
		}
		return out
	}
	const chain = `,"routing":{"model_fallbacks":{"org-model":["org-model-2"]}}`
	for _, status := range []int{200, 400, 401, 403, 404, 413, 429, 500, 529} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%d/stream=%v", status, stream), func(t *testing.T) {
				without, with := call(t, "", status, stream, nil), call(t, chain, status, stream, nil)
				if with.code != without.code || with.body != without.body || !reflect.DeepEqual(with.sent, without.sent) {
					t.Errorf("with a chain %d after %v\n%s\nwithout %d after %v\n%s", with.code, with.sent, with.body, without.code, without.sent, without.body)
				}
				if status == http.StatusOK && with.calls != 1 {
					t.Errorf("%d calls for an answered request, want one", with.calls)
				}
				if stream && status == http.StatusOK { // a chain's stream also names the model that serves
					if got := with.head.Get("X-Agentcc-Model-Used"); got != "org-model" {
						t.Errorf("the model used is %q", got)
					}
					with.head.Del("X-Agentcc-Model-Used")
				}
				if !reflect.DeepEqual(with.head, without.head) {
					t.Errorf("the headers\n%v\nwant\n%v", with.head, without.head)
				}
			})
		}
	}
	for name, broken := range map[string]string{
		"an error first": "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"synthetic: first\"}}\n\n",
		"no event":       "",
		"cut":            events[:strings.Index(events, "event: content_block_stop")],
	} {
		t.Run("stream with "+name, func(t *testing.T) {
			relayed = broken
			defer func() { relayed = events }()
			without, with := call(t, "", 200, true, nil), call(t, chain, 200, true, nil)
			if name != "cut" {
				// It failed before its first words, so the next model is asked, and the
				// caller is told when that fails too.
				if without.code != http.StatusOK || with.code != http.StatusBadGateway || with.calls != 2 {
					t.Errorf("with a chain HTTP %d after %d calls, without HTTP %d\n%s", with.code, with.calls, without.code, with.body)
				}
				return
			}
			with.head.Del("X-Agentcc-Model-Used")
			if with.code != without.code || with.body != without.body || !reflect.DeepEqual(with.head, without.head) {
				t.Errorf("with a chain %d %v after %d calls\n%s\nwithout %d %v after %d\n%s", with.code, with.head, with.calls, with.body, without.code, without.head, without.calls, without.body)
			}
		})
	}
	for _, tt := range []struct {
		name, routing string
		headers       map[string]string
	}{
		{"turned off by the caller", chain, map[string]string{"x-agentcc-config": `{"fallback":{"enabled":false}}`}},
		{"a maximum for a call", chain + `,"managed_models":{"max_call_cost_usd":1}`, nil},
	} {
		t.Run(tt.name, func(t *testing.T) {
			if got := call(t, tt.routing, 500, false, tt.headers); got.calls != 1 {
				t.Errorf("%d calls, want one: %s", got.calls, got.body)
			}
			if got := call(t, tt.routing, 200, false, tt.headers); got.code != http.StatusOK || got.body != answered {
				t.Errorf("HTTP %d, want the provider's answer: %s", got.code, got.body)
			}
		})
	}
}

// A refusal names the provider whose answer it is, also when the chain asked another one
// after it in vain.
func TestAMessagesRefusalNamesTheProviderThatAnswered(t *testing.T) {
	down := func(name string) *httptest.Server {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusInternalServerError)
			fmt.Fprintf(w, `{"type":"error","error":{"type":"api_error","message":"synthetic: %s"}}`, name)
		}))
		t.Cleanup(s.Close)
		return s
	}
	srv := r7Gateway(t, map[string]r7Op{
		"alpha": {&r7Upstream{Server: down("alpha")}, []string{"org-model"}},
		"beta":  {&r7Upstream{Server: down("beta")}, []string{"beta-model"}},
	}, func(cfg *config.Config) {
		for _, id := range []string{"alpha", "beta"} {
			p := cfg.Providers[id]
			p.APIFormat = "anthropic"
			cfg.Providers[id] = p
		}
	})
	r7Push(t, srv, r7OrgA, `{"providers":{"alpha":{"api_key":"a","api_format":"anthropic","models":["org-model"],"enabled":true},"beta":{"api_key":"b","api_format":"anthropic","models":["beta-model"],"enabled":true}},"routing":{"model_fallbacks":{"org-model":["beta-model"]}}}`)
	w := messagesRoutingCall(srv, r7CustA, "alpha/org-model", false, "")
	if got := w.Header().Get("x-agentcc-provider"); got != "alpha" || !strings.Contains(w.Body.String(), "synthetic: alpha") {
		t.Errorf("HTTP %d names the provider %q: %s", w.Code, got, w.Body)
	}
}
