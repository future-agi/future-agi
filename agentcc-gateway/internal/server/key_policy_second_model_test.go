package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Under a guardrail policy that can refuse, a second model is checked under its own name
// before it is called, on every API, and a refused one ends the request: no other
// provider of it gets the text. A second provider of the model that routing chose is not
// checked again. The same holds for 200 requests at once: under -race this shows that no
// attempt of a request runs beside the check of the next one.
func TestKeyPolicy_ChecksASecondModelOnEveryAPI(t *testing.T) {
	messages := func(model string, stream bool) string {
		events := []string{
			`{"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"` + model + `","content":[],"usage":{"input_tokens":1,"output_tokens":1}}}`,
			`{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`,
			`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"the second answer"}}`,
			`{"type":"content_block_stop","index":0}`,
			`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}`,
			`{"type":"message_stop"}`,
		}
		if !stream {
			return `{"id":"m","type":"message","role":"assistant","model":"` + model + `","content":[{"type":"text","text":"the second answer"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":2}}`
		}
		var out strings.Builder
		for _, event := range events {
			var kind struct{ Type string }
			_ = json.Unmarshal([]byte(event), &kind)
			fmt.Fprintf(&out, "event: %s\ndata: %s\n\n", kind.Type, event)
		}
		return out.String()
	}
	responses := func(model string, stream bool) string {
		whole := `{"id":"r","object":"response","status":"completed","model":"` + model + `","output":[{"type":"message","id":"o","role":"assistant","status":"completed","content":[{"type":"output_text","text":"the second answer","annotations":[]}]}],"usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}`
		if !stream {
			return whole
		}
		return "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"item_id\":\"o\",\"output_index\":0,\"content_index\":0,\"delta\":\"the second answer\"}\n\nevent: response.completed\ndata: {\"type\":\"response.completed\",\"response\":" + whole + "}\n\n"
	}
	targets := func(name string, first, second string) func(*config.Config, *tenant.OrgConfig) {
		return func(cfg *config.Config, _ *tenant.OrgConfig) {
			two := cfg.Providers["two"]
			two.Models = append(two.Models, "first")
			cfg.Providers["two"] = two
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{name: {{Provider: "one", ModelOverride: first}, {Provider: "two", ModelOverride: second}}}
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{502, 503}}
		}
	}
	fallbacks := func(entries ...string) func(*config.Config, *tenant.OrgConfig) {
		return func(_ *config.Config, org *tenant.OrgConfig) {
			org.Routing = &tenant.RoutingConfig{ModelFallbacks: map[string][]string{"first": entries}}
		}
	}
	// The second provider lists its model with its own name in front, on the gateway's
	// configuration or as an organization's own provider.
	listed := func(own bool) func(*config.Config, *tenant.OrgConfig) {
		return func(cfg *config.Config, org *tenant.OrgConfig) {
			fallbacks("two/second")(cfg, org)
			two := cfg.Providers["two"]
			two.Models = []string{"two/second"}
			if own {
				org.Providers = map[string]*tenant.ProviderConfig{"two": {APIKey: "k", APIFormat: two.APIFormat, Models: two.Models, Enabled: true}}
				two.Models = []string{"another"} // the operator's own, at the same address
			}
			cfg.Providers["two"] = two
		}
	}
	type api struct {
		name, path, format, body string
		answer                   func(model string, stream bool) string
	}
	written := api{"messages, as written", "/v1/messages", "anthropic", `{"model":%q,"max_tokens":9,"stream":%v,"messages":[{"role":"user","content":"hello"}]}`, messages}
	responsesAPI := api{"responses", "/v1/responses", "openai", `{"model":%q,"stream":%v,"input":"hello"}`, responses}
	for _, tc := range []struct {
		name string
		api
		model   string // asked for
		routing func(*config.Config, *tenant.OrgConfig)
		up      bool   // the first provider answers too
		denies  string // the expression of the check
		sent    string // the provider and the model of each call
		code    int
	}{
		{"an allowed second model", written, "first", fallbacks("two/second"), false, `request.model == "other"`, "one:first two:second", 200},
		{"a denied second model", written, "first", fallbacks("second"), false, `request.model == "second"`, "one:first", 403},
		{"a denied second model at two providers", written, "first", fallbacks("two/second", "three/second"), false, `request.model == "second"`, "one:first", 403},
		{"the same, by a list of allowed models", written, "first", fallbacks("second", "three/second"), false, `request.model != "first"`, "one:first", 403},
		{"a denied second model before an allowed one", written, "first", fallbacks("second", "third"), false, `request.model == "second"`, "one:first", 403},
		{"an allowed second model that is down, before a denied one", written, "first", fallbacks("down", "second", "third"), false, `request.model == "second"`, "one:first two:down", 403},
		{"allowed by the name with its provider that is listed", written, "first", listed(false), false, `request.model != "first" && request.model != "two/second"`, "one:first two:two/second", 200},
		{"denied by that name", written, "first", listed(false), false, `request.model == "two/second"`, "one:first", 403},
		{"allowed by that name, an own provider", written, "first", listed(true), false, `request.model != "first" && request.model != "two/second"`, "one:first two:two/second", 200},
		{"denied by that name, an own provider", written, "first", listed(true), false, `request.model == "two/second"`, "one:first", 403},
		{"an alias, the first provider down", written, "fast", targets("fast", "first", "first"), false, `request.model != "first"`, "one:first two:first", 200},
		{"the same model with its provider in front", written, "first", targets("first", "", "two/first"), false, `request.model != "first"`, "one:first two:first", 200},
		{"an alias, all providers up", responsesAPI, "fast", targets("fast", "first", "first"), true, `request.model != "fast"`, "one:first", 200},
		{"an alias, the first provider down", responsesAPI, "fast", targets("fast", "first", "first"), false, `request.model != "fast"`, "one:first two:first", 200},
		{"the same model with its provider in front", responsesAPI, "first", targets("first", "", "two/first"), false, `request.model != "first"`, "one:first two:two/first", 200},
		// The config of a gateway refuses two targets that send different models.
		{"an allowed second model", responsesAPI, "first", targets("first", "", "second"), false, `request.model == "other"`, "one:first two:second", 200},
		{"a denied second model", responsesAPI, "first", targets("first", "", "second"), false, `request.model == "second"`, "one:first", 403},
	} {
		bothShapes(t, func(t *testing.T, stream bool) {
			t.Run(tc.api.name+"/"+tc.name, func(t *testing.T) {
				var mu sync.Mutex
				var sent []string
				upstream := func(id string) *httptest.Server {
					s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method != http.MethodPost {
							fmt.Fprint(w, `{"data":[]}`)
							return
						}
						var body struct{ Model string }
						_ = json.NewDecoder(r.Body).Decode(&body)
						mu.Lock()
						sent = append(sent, id+":"+body.Model)
						mu.Unlock()
						if (id == "one" && !tc.up) || body.Model == "down" {
							w.WriteHeader(http.StatusServiceUnavailable)
							fmt.Fprint(w, `{"type":"error","error":{"type":"api_error","message":"synthetic: down"}}`)
							return
						}
						w.Header().Set("Content-Type", map[bool]string{false: "application/json", true: "text/event-stream"}[stream])
						fmt.Fprint(w, tc.answer(body.Model, stream))
					}))
					t.Cleanup(s.Close)
					return s
				}
				policy := &tenant.GuardrailConfig{KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("custom-pre", "enforce", "block", true, map[string]interface{}{"expression": tc.denies})}}
				initial, _ := runtimePolicyServer(t, upstream("unused").URL, policy, nil, func(cfg *config.Config) {
					cfg.Guardrails.DefaultTimeout = 30 * time.Second // 200 checks at once need more than the 1 s of the other tests
				})
				initial.asyncWorker.Stop()
				cfg := initial.cfg
				for id, models := range map[string][]string{"one": {"first"}, "two": {"second", "down"}, "three": {"second", "third"}} {
					cfg.Providers[id] = config.ProviderConfig{BaseURL: upstream(id).URL, APIKey: "k", APIFormat: tc.format, Models: models}
				}
				tc.routing(cfg, initial.TenantStore.Get("org-runtime"))
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				srv := New(cfg, "", registry, initial.engine, initial.keyStore, nil, nil, nil, testModelDBPtr(), initial.TenantStore, nil)
				t.Cleanup(srv.asyncWorker.Stop)
				srv.ready.Store(true)
				ask := func() {
					req := httptest.NewRequest(http.MethodPost, tc.path, strings.NewReader(fmt.Sprintf(tc.body, tc.model, stream)))
					req.Header.Set("Authorization", "Bearer sk-agentcc-runtime-a")
					req.Header.Set("anthropic-version", "2023-06-01")
					req.Header.Set("anthropic-beta", chainBeta)
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, req)
					if w.Code != tc.code || strings.Contains(w.Body.String(), "the second answer") != (tc.code == 200) {
						t.Errorf("HTTP %d, want %d: %.300s", w.Code, tc.code, w.Body)
					}
					if tc.code == 403 && !strings.Contains(w.Body.String(), "guardrail") {
						t.Errorf("the refusal does not name the policy: %s", w.Body)
					}
				}
				ask()
				if got := strings.Join(sent, " "); got != tc.sent {
					t.Errorf("the calls were %q, want %q", got, tc.sent)
				}
				atOnce(200, ask)
				for _, call := range sent {
					if tc.code == 403 && !strings.Contains(tc.sent, call) {
						t.Fatalf("a refused model was called: %s", call)
					}
				}
			})
		})
	}
}

// atOnce runs call n times at the same moment and waits for all of them.
func atOnce(n int, call func()) {
	var all sync.WaitGroup
	start := make(chan struct{})
	for range n {
		all.Add(1)
		go func() {
			defer all.Done()
			<-start
			call()
		}()
	}
	close(start)
	all.Wait()
}

// The attempts of one request follow each other, also when the first provider is cut off
// in the middle: its answer can still be read then. The check for the second model reads
// the caller's own limit (none), and both providers get the gateway's.
func TestKeyPolicy_AnAttemptDoesNotMeetTheCheckOfTheNext(t *testing.T) {
	refuses := func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) }
	hangs := func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}
	for _, tc := range []struct {
		name  string
		first http.HandlerFunc
		limit string
	}{
		{"refused", refuses, "10s"},
		{"cut off while it answers", hangs, "300ms"},
		{"cut off while it is sent", hangs, "1ms"},
	} {
		bothShapes(t, func(t *testing.T, stream bool) {
			t.Run(tc.name, func(t *testing.T) {
				g := newKeyPolicyGateway(t, func(c *tenant.OrgConfig) {
					maximumCostPerCall(0.02)(c)
					c.Guardrails.KeyPolicies[0].Checks = map[string]*tenant.GuardrailCheck{"rule": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5, Config: map[string]interface{}{"expression": "request.max_tokens > 1000"}}}
					c.Providers["operator"].Models = []string{"org-model", "org-model-2"}
					c.CostTracking.CustomPricing["org-model-2"] = c.CostTracking.CustomPricing["org-model"]
					c.Routing.ModelFallbacks = map[string][]string{"org-model": {"org-model-2"}}
					c.Routing.ModelTimeouts = map[string]string{"org-model": tc.limit}
				}, nil)
				answer := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
					switch {
					case model == "org-model":
						tc.first(w, r)
					case stream:
						fmt.Fprint(w, "data: {\"id\":\"c\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"second answer\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
					default:
						fmt.Fprint(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"second answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
					}
				})
				g.operator.responseWith.Store(&answer)
				g.operator.streamWith.Store(&answer)
				atOnce(200, func() {
					if w := g.chat(t, limitBody("org-model", "", stream), nil); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "second answer") {
						t.Errorf("HTTP %d, want the second model's answer: %s", w.Code, w.Body)
					}
				})
				// A provider that is cut off often is left out after a while.
				if n := len(g.operator.limits()); n < 200 || n > 400 {
					t.Errorf("%d calls for 200 requests, want one or two for each", n)
				}
				for _, limit := range g.operator.limits() {
					if limit != 1998 { // what $0.02 pays for
						t.Fatalf("a call went out with the limit %d, want the gateway's 1998 on each", limit)
					}
				}
			})
		})
	}
}
