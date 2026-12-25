package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

// claudeCodeBody is a request as Claude Code sends them: cache marks, thinking, a
// tool of Anthropic's own, a picture in the result of a tool.
const claudeCodeBody = `{"model":%q,"max_tokens":32,"stream":%v,"system":[{"type":"text","text":"Be brief.","cache_control":{"type":"ephemeral"}}],` +
	`"thinking":{"type":"enabled","budget_tokens":1024},"tools":[{"name":"look","input_schema":{"type":"object"},"cache_control":{"type":"ephemeral"}},{"type":"web_search_20250305","name":"web_search","max_uses":1}],` +
	`"messages":[{"role":"user","content":"hello"},{"role":"assistant","content":[{"type":"thinking","thinking":"so","signature":"c2ln"},{"type":"tool_use","id":"toolu_1","name":"look","input":{}}]},` +
	`{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_1","content":[{"type":"image","source":{"type":"base64","media_type":"image/png","data":"iVBORw0="}}]}]}]}`

const chainBeta = "interleaved-thinking-2025-05-14"

// messagesHost is an upstream that speaks the Messages API and keeps each call as
// it came. answer gives the status and the body of the n-th call for model, from 1.
type messagesHost struct {
	*httptest.Server
	mu     sync.Mutex
	bodies []string
	models []string
	keys   []string
	betas  []string
}

func startMessagesHost(t *testing.T, answer func(model string, n int, stream bool) (int, string)) *messagesHost {
	t.Helper()
	h := &messagesHost{}
	h.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		var body struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		_ = json.Unmarshal(raw, &body)
		h.mu.Lock()
		h.bodies, h.models = append(h.bodies, string(raw)), append(h.models, body.Model)
		h.keys, h.betas = append(h.keys, r.Header.Get("x-api-key")+r.Header.Get("Authorization")), append(h.betas, r.Header.Get("anthropic-beta"))
		n := len(h.bodies)
		h.mu.Unlock()
		status, text := answer(body.Model, n, body.Stream)
		if body.Stream && status == http.StatusOK {
			w.Header().Set("Content-Type", "text/event-stream")
		} else {
			w.Header().Set("Content-Type", "application/json")
		}
		w.WriteHeader(status)
		io.WriteString(w, text)
	}))
	t.Cleanup(h.Close)
	return h
}

func (h *messagesHost) calls() (bodies, models, keys, betas []string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]string(nil), h.bodies...), append([]string(nil), h.models...), append([]string(nil), h.keys...), append([]string(nil), h.betas...)
}

const chainOverloaded = `{"type":"error","error":{"type":"overloaded_error","message":"synthetic overload"}}`

// chainAnswer is a whole answer with parts that the chat shape has no place for.
func chainAnswer(model string, stream bool) string {
	if stream {
		return "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_c\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"" + model + "\",\"content\":[],\"usage\":{\"input_tokens\":30,\"output_tokens\":1}}}\n\n" +
			"event: ping\ndata: {\"type\":\"ping\"}\n\n" +
			"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\",\"signature\":\"\"}}\n\n" +
			"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"c2ln\"}}\n\n" +
			"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n" +
			"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n" +
			"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\n" +
			"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":1}\n\n" +
			"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"pause_turn\"},\"usage\":{\"output_tokens\":7}}\n\n" +
			"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
	}
	return `{"id":"msg_c","type":"message","role":"assistant","model":"` + model + `","content":[{"type":"thinking","thinking":"so","signature":"c2ln"},{"type":"text","text":"ok"}],"stop_reason":"pause_turn","usage":{"input_tokens":30,"output_tokens":7}}`
}

// A request as Claude Code sends it is retried, fails over and falls back as a chat
// request is, and stays as it was written: every provider gets it with its own model
// and its own key, and the caller gets the answer byte for byte. A model of a
// provider that does not speak the Messages API is passed over.
func TestClaudeCodeRequestsFailOverAsWritten(t *testing.T) {
	const fallbacks = `"model_fallbacks":{"org-model":["gpt-other","org-model-2"]}`
	first := func(refuse func(model string, n int, stream bool) (int, string)) func(string, int, bool) (int, string) {
		return func(model string, n int, stream bool) (int, string) {
			if model == "org-model" {
				if status, text := refuse(model, n, stream); status != 0 {
					return status, text
				}
			}
			return http.StatusOK, chainAnswer(model, stream)
		}
	}
	down := first(func(string, int, bool) (int, string) { return 529, chainOverloaded })
	for _, tt := range []struct {
		name, routing string
		alpha, beta   func(model string, n int, stream bool) (int, string)
		toAlpha       []string
		toBeta        []string
		answered      string
	}{
		{"nothing fails", fallbacks, first(func(string, int, bool) (int, string) { return 0, "" }), down, []string{"org-model"}, nil, "org-model"},
		{"the next model", fallbacks, down, down, []string{"org-model", "org-model-2"}, []string{"org-model"}, "org-model-2"},
		{"a retry", `"retry":{"enabled":true,"max_retries":1,"initial_delay":"1ms","max_delay":"2ms","multiplier":1,"on_status_codes":[529]}`,
			first(func(_ string, n int, _ bool) (int, string) {
				if n == 1 {
					return 529, chainOverloaded
				}
				return 0, ""
			}), down, []string{"org-model", "org-model"}, nil, "org-model"},
		{"the next provider", `"failover":{"enabled":true,"max_attempts":2,"on_status_codes":[529]}`, down,
			first(func(string, int, bool) (int, string) { return 0, "" }), []string{"org-model"}, []string{"org-model"}, "org-model"},
		{"the next provider, then the next model", `"failover":{"enabled":true,"max_attempts":2,"on_status_codes":[529]},` + fallbacks, down, down,
			[]string{"org-model", "org-model-2"}, []string{"org-model"}, "org-model-2"},
		{"a routing strategy", `"strategy":"round_robin"`, first(func(string, int, bool) (int, string) { return 0, "" }), down, []string{"org-model"}, nil, "org-model"},
		{"an error as the first event", fallbacks, first(func(_ string, _ int, stream bool) (int, string) {
			if stream {
				return http.StatusOK, "event: error\ndata: " + chainOverloaded + "\n\n"
			}
			return 529, chainOverloaded
		}), down, []string{"org-model", "org-model-2"}, []string{"org-model"}, "org-model-2"},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tt.name, stream), func(t *testing.T) {
				alpha, beta := startMessagesHost(t, tt.alpha), startMessagesHost(t, tt.beta)
				other := r7StartUpstream(t, nil)
				srv := chainGateway(t, alpha, beta, other, tt.routing)
				body := fmt.Sprintf(claudeCodeBody, "org-model", stream)
				w := chainCall(srv, body)
				if w.Code != http.StatusOK || w.Body.String() != chainAnswer(tt.answered, stream) {
					t.Fatalf("-> %d %s\nwant the answer of %s as it came", w.Code, w.Body, tt.answered)
				}
				for _, host := range []struct {
					name string
					*messagesHost
					want []string
					key  string
				}{{"alpha", alpha, tt.toAlpha, "org-alpha-key"}, {"beta", beta, tt.toBeta, "org-beta-key"}} {
					bodies, models, keys, betas := host.calls()
					if fmt.Sprint(models) != fmt.Sprint(host.want) {
						t.Fatalf("%s was asked for %v, want %v", host.name, models, host.want)
					}
					for i := range bodies {
						if want := strings.Replace(body, `"org-model"`, `"`+models[i]+`"`, 1); bodies[i] != want {
							t.Errorf("%s, call %d got\n%s\nwant\n%s", host.name, i+1, bodies[i], want)
						}
						if keys[i] != host.key || betas[i] != chainBeta {
							t.Errorf("%s, call %d came with the key %q and the beta header %q", host.name, i+1, keys[i], betas[i])
						}
					}
				}
				if n := other.count(); n != 0 {
					t.Errorf("a provider that does not speak the Messages API was called %d times", n)
				}
				if got := w.Header().Get("x-agentcc-model-used"); got != "" && got != tt.answered {
					t.Errorf("x-agentcc-model-used = %q, want %s", got, tt.answered)
				}
			})
		}
	}
}

// When no provider answers, the caller gets the first one's own error, with its
// status, as from chat.
func TestClaudeCodeRequestGetsTheErrorWhenAllFail(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			down := func(string, int, bool) (int, string) { return 529, chainOverloaded }
			alpha, beta := startMessagesHost(t, down), startMessagesHost(t, down)
			srv := chainGateway(t, alpha, beta, r7StartUpstream(t, nil), `"model_fallbacks":{"org-model":["gpt-other","org-model-2"]}`)
			w := chainCall(srv, fmt.Sprintf(claudeCodeBody, "org-model", stream))
			_, models, _, _ := alpha.calls()
			if w.Code != 529 || !strings.Contains(w.Body.String(), "synthetic overload") || !strings.Contains(w.Body.String(), `"type":"error"`) || len(models) != 2 {
				t.Fatalf("-> %d %s after %v", w.Code, w.Body, models)
			}
		})
	}
}

// The tool runner of Anthropic's SDKs keeps the conversation at Anthropic (thread) and
// sends only the new messages. That goes out as written too, with and without the beta
// header, so a turn never reaches the model without the ones before it.
func TestMessagesThreadGoesOutAsWrittenBesideAChain(t *testing.T) {
	for _, thread := range []string{`{"type":"create"}`, `{"type":"continue","previous_message_id":"msg_c"}`} {
		for _, beta := range []string{"", chainBeta} {
			t.Run(thread+"/beta="+beta, func(t *testing.T) {
				host := startMessagesHost(t, func(sent string, _ int, stream bool) (int, string) { return http.StatusOK, chainAnswer(sent, stream) })
				srv := chainGateway(t, host, host, r7StartUpstream(t, nil), `"model_fallbacks":{"org-model":["gpt-other","org-model-2"]}`)
				body := `{"model":"org-model","max_tokens":32,"thread":` + thread + `,"messages":[{"role":"user","content":"hello"}]}`
				req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body))
				req.Header.Set("x-api-key", r7CustA)
				req.Header.Set("Content-Type", "application/json")
				if beta != "" {
					req.Header.Set("anthropic-beta", beta)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				bodies, _, _, _ := host.calls()
				if w.Code != http.StatusOK || len(bodies) != 1 || bodies[0] != body {
					t.Fatalf("-> %d %s\nsent %q", w.Code, w.Body, bodies)
				}
			})
		}
	}
}

// A body that goes out as written cannot be lowered to fit a maximum price, so a
// request that names one is refused before any provider is called, as it is without
// a chain.
func TestClaudeCodeRequestWithAMaximumIsRefusedBeforeItGoesOut(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			host := startMessagesHost(t, func(sent string, _ int, stream bool) (int, string) { return http.StatusOK, chainAnswer(sent, stream) })
			srv := chainGateway(t, host, host, r7StartUpstream(t, nil), `"model_fallbacks":{"org-model":["org-model-2"]}`)
			req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(fmt.Sprintf(claudeCodeBody, "org-model", stream)))
			req.Header.Set("x-api-key", r7CustA)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("x-agentcc-max-cost-usd", "5")
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if bodies, _, _, _ := host.calls(); w.Code != http.StatusPaymentRequired || len(bodies) != 0 {
				t.Fatalf("-> %d after %d calls: %s", w.Code, len(bodies), w.Body)
			}
		})
	}
}

func chainGateway(t *testing.T, alpha, beta *messagesHost, other *r7Upstream, routing string) *Server {
	t.Helper()
	srv := r7Gateway(t, map[string]r7Op{
		"alpha": {&r7Upstream{Server: alpha.Server}, []string{"org-model", "org-model-2"}},
		"beta":  {&r7Upstream{Server: beta.Server}, []string{"org-model"}},
		"other": {other, []string{"gpt-other"}},
	}, func(cfg *config.Config) {
		for _, id := range []string{"alpha", "beta"} {
			p := cfg.Providers[id]
			p.APIFormat = "anthropic"
			cfg.Providers[id] = p
		}
	})
	r7Push(t, srv, r7OrgA, `{"providers":{`+
		`"alpha":{"api_key":"org-alpha-key","api_format":"anthropic","models":["org-model","org-model-2"],"enabled":true},`+
		`"beta":{"api_key":"org-beta-key","api_format":"anthropic","models":["org-model"],"enabled":true},`+
		`"other":{"api_key":"org-other-key","api_format":"openai","models":["gpt-other"],"enabled":true}},"routing":{`+routing+`}}`)
	return srv
}

func chainCall(srv *Server, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(body))
	req.Header.Set("x-api-key", r7CustA)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	req.Header.Set("anthropic-beta", chainBeta)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// Such a request costs what the same call costs without a chain: the call that was
// answered, under the model that answered, once. A failed one before it costs
// nothing. The log names both.
func TestClaudeCodeRequestIsChargedForTheCallThatAnswered(t *testing.T) {
	const primary, spare = "anthropic/claude-haiku-4-5", "myrouter/anthropic/claude-sonnet-4"
	call := func(t *testing.T, model string, stream, chain bool, broken, answered string) map[string]any {
		t.Helper()
		host := startMessagesHost(t, func(sent string, _ int, stream bool) (int, string) {
			if sent == broken {
				return 529, chainOverloaded
			}
			return http.StatusOK, strings.ReplaceAll(strings.ReplaceAll(chainAnswer(sent, stream), `tokens":30`, `tokens":30000`), `tokens":7`, `tokens":7000`)
		})
		g := newOKGateway(t, func(cfg *config.Config, org *tenant.OrgConfig) {
			for _, id := range []string{"anthropic", "myrouter"} {
				p := cfg.Providers[id]
				p.BaseURL = host.URL
				cfg.Providers[id] = p
			}
			if chain {
				org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{primary: {spare}}}
			}
		})
		w := g.send(t, "/v1/messages", "application/json", []byte(fmt.Sprintf(claudeCodeBody, model, stream)))
		if w.Code != http.StatusOK {
			t.Fatalf("%s -> %d %s", model, w.Code, w.Body)
		}
		if _, models, _, _ := host.calls(); models[len(models)-1] != answered {
			t.Errorf("the host was asked for %v, want %s in the end, its own name of the model", models, answered)
		}
		if used := g.probe.usage; used == nil || used.PromptTokens != 30000 || used.CompletionTokens != 7000 {
			if chain {
				t.Errorf("the attempt that answered has the usage %+v, want 30000 and 7000", used)
			}
		}
		return g.logged(t)
	}
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			const haiku, sonnet = "claude-haiku-4-5", "anthropic/claude-sonnet-4"
			alone, spareAlone := call(t, primary, stream, false, "", haiku), call(t, spare, stream, false, "", sonnet)
			chained, fellBack := call(t, primary, stream, true, "", haiku), call(t, primary, stream, true, haiku, sonnet)
			for _, field := range []string{"cost", "prompt_tokens", "completion_tokens", "total_tokens", "provider", "status_code", "billing_mode"} {
				if fmt.Sprint(chained[field]) != fmt.Sprint(alone[field]) {
					t.Errorf("%s = %v with a chain, %v without", field, chained[field], alone[field])
				}
				if fmt.Sprint(fellBack[field]) != fmt.Sprint(spareAlone[field]) {
					t.Errorf("%s = %v after a fallback, %v for the same model asked for itself", field, fellBack[field], spareAlone[field])
				}
			}
			if cost, _ := alone["cost"].(float64); cost <= 0 {
				t.Errorf("the call alone costs %v, so this proves nothing", alone["cost"])
			}
			if fellBack["fallback_used"] != true || fmt.Sprint(fellBack["attempt_count"]) != "2" {
				t.Errorf("the log says fallback_used %v and attempt_count %v, want true and 2", fellBack["fallback_used"], fellBack["attempt_count"])
			}
		})
	}
}

// What a check masks stays masked on this road too.
func TestClaudeCodeRequestIsSentAsAMaskingCheckLeftIt(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			checks := &tenant.GuardrailConfig{PipelineMode: "sequential", TimeoutMs: 1000, Checks: map[string]*tenant.GuardrailCheck{
				"pii-detection": {Enabled: true, Action: "log", ConfidenceThreshold: .8, Config: map[string]interface{}{"remediation": "redact"}}}}
			srv, wire, _ := nativeRedactServer(t, checks, "")
			srv.TenantStore.Set("org-nr", &tenant.OrgConfig{Guardrails: checks, Routing: &tenant.RoutingConfig{
				FallbackEnabled: true, ModelFallbacks: map[string][]string{"claude-sonnet-5-5": {"gpt-5.5"}}}})
			body := fmt.Sprintf(`{"model":"claude-sonnet-5-5","stream":%v,"max_tokens":16,"thinking":{"type":"adaptive"},"messages":[{"role":"user","content":"contact %s today"}]}`, stream, nativeRedactEmail)
			w := nativeRedactSend(srv, "/v1/messages", body, "a")
			paths, bodies := wire.snapshot()
			if w.Code != http.StatusOK || len(bodies) != 1 || paths[0] != "/v1/messages" {
				t.Fatalf("-> %d, calls %v: %s", w.Code, paths, w.Body)
			}
			if sent := string(bodies[0]); strings.Contains(sent, nativeRedactEmail) || !strings.Contains(sent, "[REDACTED:email]") || !strings.Contains(sent, `"thinking":{"type":"adaptive"}`) {
				t.Fatalf("sent %s", sent)
			}
		})
	}
}

// A hop on Future AGI credits is not taken, whatever its provider speaks: such a
// call is priced and limited on the translated road only.
func TestMessagesChainTakesOnlyTheCallersOwnProviders(t *testing.T) {
	native, err := anthropicprov.New("a", config.ProviderConfig{BaseURL: "https://api.anthropic.com", APIKey: "k", APIFormat: "anthropic"})
	if err != nil {
		t.Fatal(err)
	}
	other, err := openai.New("o", config.ProviderConfig{BaseURL: "https://api.openai.com", APIKey: "k", APIFormat: "openai"})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, mode string
		p          providers.Provider
		want       bool
	}{{"own key", billingBYOK, native, true}, {"credits", billingManaged, native, false}, {"another API", billingBYOK, other, false}} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["billing_mode"] = tc.mode
			if got := (&messagesChain{}).takes(rc, tc.p); got != tc.want {
				t.Errorf("takes = %v, want %v", got, tc.want)
			}
		})
	}
}

// goneCaller is a caller whose connection breaks with the first byte of the answer.
type goneCaller struct{ *httptest.ResponseRecorder }

func (goneCaller) Write([]byte) (int, error) { return 0, errors.New("synthetic: the caller is gone") }

// A caller that leaves in the middle of a stream says nothing about the provider:
// its circuit stays closed, and the next request goes there again.
func TestClaudeCodeStreamThatItsCallerLeftIsNoFaultOfTheProvider(t *testing.T) {
	const primary, spare = "anthropic/claude-haiku-4-5", "myrouter/anthropic/claude-sonnet-4"
	host := startMessagesHost(t, func(sent string, _ int, stream bool) (int, string) { return http.StatusOK, chainAnswer(sent, stream) })
	g := newOKGateway(t, func(cfg *config.Config, org *tenant.OrgConfig) {
		for _, id := range []string{"anthropic", "myrouter"} {
			p := cfg.Providers[id]
			p.BaseURL = host.URL
			cfg.Providers[id] = p
		}
		cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true, HalfOpenMaxProbes: 1, FailureThreshold: 1, SuccessThreshold: 1, Cooldown: time.Minute}
		org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{primary: {spare}}}
	})
	for range 2 {
		req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(fmt.Sprintf(claudeCodeBody, primary, true)))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+okOrgKey)
		g.srv.httpServer.Handler.ServeHTTP(goneCaller{httptest.NewRecorder()}, req)
	}
	if w := g.send(t, "/v1/messages", "application/json", []byte(fmt.Sprintf(claudeCodeBody, primary, true))); w.Code != http.StatusOK {
		t.Fatalf("the next request -> %d %s", w.Code, w.Body)
	}
	if _, models, _, _ := host.calls(); fmt.Sprint(models) != "[claude-haiku-4-5 claude-haiku-4-5 claude-haiku-4-5]" {
		t.Errorf("the host was asked for %v, want the first model each time", models)
	}
}

// The plugins around a passed-through call find rc.Request as they left it: empty.
// With a request in it they would take the call for a chat call.
func TestMessagesChainLeavesNoChatRequestBehind(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	chain := &messagesChain{model: "org-model", req: toolview.Anthropic([]byte(fmt.Sprintf(claudeCodeBody, "asked", false)))}
	failed := errors.New("synthetic")
	err := chain.carrying(context.Background(), rc, func(ctx context.Context) error {
		if messagesChainFrom(ctx) != chain || rc.Request == nil || rc.Request.Model != "org-model" || len(rc.Request.Messages) == 0 {
			t.Errorf("in the loop: chain %v, request %+v", messagesChainFrom(ctx), rc.Request)
		}
		return failed
	})
	if err != failed || rc.Request != nil {
		t.Errorf("after the loop: error %v, request %+v", err, rc.Request)
	}
}

// slowMessagesHost answers with a stream that has begun and does not end.
type slowMessagesHost struct {
	providers.Provider
	providers.AnthropicNativeProvider
	*io.PipeReader
	closed chan struct{}
}

func (s *slowMessagesHost) StreamAnthropicMessage(context.Context, []byte, map[string]string) (io.ReadCloser, int, error) {
	return s, http.StatusOK, nil
}

func (s *slowMessagesHost) Close() error {
	close(s.closed) // a second close panics
	return s.PipeReader.Close()
}

// The loop can give up an attempt whose stream has begun: its time is over just
// then. The stream is closed, once, so the provider's place is free again.
func TestMessagesChainClosesAStreamThatIsGivenUp(t *testing.T) {
	reader, writer := io.Pipe()
	host := &slowMessagesHost{PipeReader: reader, closed: make(chan struct{})}
	go io.WriteString(writer, "event: message_start\ndata: {\"type\":\"message_start\"}\n\n")
	rc := models.AcquireRequestContext()
	defer rc.Release()
	chain := &messagesChain{h: &Handlers{}, model: "org-model", req: toolview.Anthropic([]byte(fmt.Sprintf(claudeCodeBody, "asked", true)))}
	ctx, giveUp := context.WithCancel(context.Background())
	chunks, _ := chain.begin(ctx, rc, host, "org-model")
	if _, begun := <-chunks; !begun {
		t.Fatal("the stream did not begin")
	}
	giveUp()
	select {
	case <-host.closed:
	case <-time.After(5 * time.Second):
		t.Fatal("the stream is still open")
	}
	stream, _ := chain.begun.Load(chunks)
	if err := stream.(*begunStream).Close(); err != nil {
		t.Errorf("closing it again: %v", err)
	}
}
