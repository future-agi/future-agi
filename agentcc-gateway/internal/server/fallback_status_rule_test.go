package server

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// With no status list set, a chain moves on when the provider answers 401,
// 402, 403 or 404, through each adapter and whether or not the adapter can read
// the error body. It stays on a 400 in the error object of the provider's API, and
// moves on from a refusal in another form, whether the caller would get it as a 502
// or with its own status. The refusals that move it without the default list also
// move it with a list that names only 429 and 5xx codes.
func TestModelFallbackFollowsTheProvidersOwnStatus(t *testing.T) {
	var answer atomic.Value // func(http.ResponseWriter)
	var fallbackCalls atomic.Int32
	primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		answer.Load().(func(http.ResponseWriter))(w)
	}))
	t.Cleanup(primary.Close)
	fallback := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fallbackCalls.Add(1)
		if body, _ := io.ReadAll(r.Body); strings.Contains(string(body), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"spare","choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","model":"spare","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
	}))
	t.Cleanup(fallback.Close)

	formats := []string{"openai", "azure", "anthropic", "gemini", "cohere"}
	const readable = `{"message":"refused","error":{"message":"refused","type":"some_error"}}`
	type refusal struct {
		name, body string
		status     int
		moves      bool
	}
	// OpenRouter's 403s: only error.metadata tells its moderation from a refused key.
	const flagged = `{"error":{"code":403,"message":"Your chosen model requires moderation and your input was flagged","metadata":{"reasons":["violence"],"flagged_input":"hi","provider_name":"p","model_slug":"m"}}}`
	const refusedKey = `{"error":{"code":403,"message":"Key limit exceeded","metadata":{"provider_name":"p"}}}`
	var refusals []refusal
	for _, status := range []int{401, 402, 403, 404} {
		for name, body := range map[string]string{"readable": readable, "text": "refused"} {
			refusals = append(refusals, refusal{fmt.Sprintf("%d %s", status, name), body, status, true})
		}
	}
	refusals = append(refusals,
		refusal{"400 of the caller", `{"message":"refused","error":{"message":"refused","type":"invalid_request_error","status":"INVALID_ARGUMENT"}}`, 400, false},
		refusal{"400 text", "refused", 400, true},
		refusal{"413 text", "refused", 413, true},
		refusal{"400 text about a content filter", "blocked by content filter", 400, true},
		refusal{"403 text about a content filter", "blocked by content filter", 403, true},
		refusal{"403 page about a content filter", "<html><body>Blocked by content filter</body></html>", 403, true},
		refusal{"400 in an array", `[{"error":{"code":400,"message":"refused","status":"INVALID_ARGUMENT"}}]`, 400, true})

	for _, mode := range []string{"chain", "chain and provider failover", "chain and a list of 429 and 5xx", "chain and a list with 403", "models"} {
		t.Run(mode, func(t *testing.T) {
			org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
				"spare": {Enabled: true, APIKey: "sk-spare", APIFormat: "openai", Models: []string{"spare"}},
			}}
			base := map[string]config.ProviderConfig{"spare": {BaseURL: fallback.URL + "/v1", APIFormat: "openai"}}
			chains := map[string][]string{}
			for _, format := range formats {
				org.Providers["p-"+format] = &tenant.ProviderConfig{Enabled: true, APIKey: "sk-first", APIFormat: format, Models: []string{"m-" + format}}
				base["p-"+format] = config.ProviderConfig{BaseURL: primary.URL, APIFormat: format}
				chains["m-"+format] = []string{"spare"}
			}
			extra := ""
			// The default list does not cover a 403 for content moderation. The caller's own
			// models do, and a saved list that names 403, even with the codes of the default
			// one. Any saved list that names 502 covers one that the caller gets as a 502.
			named403 := mode == "models" || mode == "chain and a list with 403"
			ownList := named403 || mode == "chain and a list of 429 and 5xx"
			switch mode {
			case "chain":
				org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: chains}
			case "chain and a list with 403":
				org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: chains, FallbackStatusCodes: slices.Clone(routing.DefaultFailoverStatusCodes)}
			case "chain and provider failover":
				org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: chains, Failover: &tenant.FailoverConfig{Enabled: true}}
			case "chain and a list of 429 and 5xx":
				org.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: chains, Failover: &tenant.FailoverConfig{Enabled: true, OnStatusCodes: []int{429, 500, 502, 503, 504}}}
			case "models":
				extra = `,"models":["spare"]`
			}
			tenants := tenant.NewStore()
			tenants.Set("org-rule", org)
			registry, err := providers.NewRegistry(config.DefaultConfig())
			if err != nil {
				t.Fatal(err)
			}
			keys := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
			key, raw := keys.Create("rule", "owner", nil, nil, map[string]string{"org_id": "org-rule"}, "off")
			key.KeyType = "byok"
			h := NewHandlers(registry, pipeline.NewEngine(authplugin.New(keys, true)), 1<<20, 5*time.Second, 10*time.Second, nil, nil, nil,
				routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)),
				nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, tenants, providers.NewOrgProviderCache(base, false), keys)

			for _, format := range formats {
				cases := refusals
				if format == "cohere" { // its JSON is read, so the caller gets the 403
					cases = append(cases[:len(cases):len(cases)],
						refusal{"403 message about a content filter", `{"message":"blocked by content filter"}`, 403, named403})
				}
				if format == "openai" {
					cases = append(cases[:len(cases):len(cases)],
						refusal{"403 content moderation", `{"error":{"message":"refused","code":"moderation_blocked"}}`, 403, named403},
						refusal{"403 content filter", `{"error":{"message":"refused","code":"content_filter"}}`, 403, named403},
						refusal{"403 blocked content", `{"error":{"message":"refused","code":"content_blocked"}}`, 403, mode == "chain and a list with 403"},
						refusal{"403 flagged input", flagged, 403, named403},
						refusal{"403 refused key with metadata", refusedKey, 403, true},
						refusal{"flagged input in the stream", "data: " + flagged + "\n\n", 200, ownList},
						refusal{"refused key in the stream", "data: " + refusedKey + "\n\n", 200, true})
				}
				if format == "openai" || format == "azure" { // forms of model servers, whose status the caller gets
					cases = append(cases[:len(cases):len(cases)],
						refusal{"400 detail", `{"detail":"this model takes at most 8192 tokens"}`, 400, true},
						refusal{"422 detail", `{"detail":[{"loc":["body"],"msg":"field required"}]}`, 422, true},
						refusal{"400 message", `{"object":"error","message":"maximum length is 8192","type":"BadRequestError","code":400}`, 400, true},
						refusal{"413 error text", `{"error":"payload too large"}`, 413, true},
						refusal{"429 message", `{"object":"error","message":"too many requests","code":"1300"}`, 429, true},
						refusal{"400 in place of the stream", `data: {"error":{"message":"refused","type":"invalid_request_error","code":400}}` + "\n\n", 200, true})
				}
				if format == "azure" { // Azure's own codes are text
					cases = append(cases[:len(cases):len(cases)],
						refusal{"400 with a number for a code", `{"error":{"message":"refused","type":"invalid_request_error","code":400}}`, 400, true},
						refusal{"400 with a text for a code", `{"error":{"message":"refused","type":"invalid_request_error","code":"BadRequest"}}`, 400, false})
				}
				if format == "anthropic" || format == "gemini" { // their error types, and not the status, make the caller's
					cases = append(cases[:len(cases):len(cases)],
						refusal{"400 of another type", `{"error":{"message":"refused","type":"some_error","status":"FAILED_PRECONDITION"}}`, 400, true},
						refusal{"413 of another type", `{"error":{"message":"refused","type":"request_too_large"}}`, 413, true})
				}
				for _, tc := range cases {
					for _, stream := range []bool{false, true} {
						if tc.status == http.StatusOK && !stream {
							continue
						}
						if mode == "chain and a list of 429 and 5xx" && tc.moves && (tc.body == readable || tc.body == refusedKey) && slices.Contains([]int{401, 402, 403, 404}, tc.status) {
							continue // the default list names their status, this one does not
						}
						answer.Store(func(w http.ResponseWriter) {
							if tc.status == http.StatusOK {
								w.Header().Set("Content-Type", "text/event-stream")
							}
							w.WriteHeader(tc.status)
							_, _ = io.WriteString(w, tc.body)
						})
						before := fallbackCalls.Load()
						req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(fmt.Sprintf(
							`{"model":"m-%s","stream":%t,"messages":[{"role":"user","content":"hi"}]%s}`, format, stream, extra)))
						req.Header.Set("Authorization", "Bearer "+raw)
						w := httptest.NewRecorder()
						h.ChatCompletion(w, req)
						if calls := fallbackCalls.Load() - before; (calls == 1) != tc.moves || (w.Code == http.StatusOK) != tc.moves {
							t.Errorf("%s, %s, stream=%t: status %d after %d fallback calls, want the fallback used = %t", format, tc.name, stream, w.Code, calls, tc.moves)
						}
					}
				}
			}
		})
	}
}

// A provider's 401 on the org's own key never moves the request to Future AGI
// credits, whichever chain it has, unless the node turned mixed billing chains
// on (managed.mixed_billing_chains), as for any other failure.
func TestARefusedOwnKeyNeverMovesTheRequestToCredits(t *testing.T) {
	for _, c := range mixedHopCases() {
		if c.to != models.CredentialManaged {
			continue
		}
		for _, stream := range []bool{false, true} {
			for _, mixed := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/stream=%t/mixed=%t", c.name, stream, mixed), func(t *testing.T) {
					g, w, _ := runMixedHop(t, c, stream, func(g *managedTestGateway) {
						g.operator.failFor.Store(mixedHopOwn, http.StatusUnauthorized)
						if mixed {
							allowMixedBillingChains(g)
						}
					})
					if (w.Code == http.StatusOK) != mixed || (g.managed.calls() == 1) != mixed {
						t.Errorf("status %d after %d calls on credits, want one only with mixed chains on", w.Code, g.managed.calls())
					}
					if spent, held := settledAccount(t, g); held != 0 || (spent > 0) != mixed {
						t.Errorf("spent %d and held %d of the org's credits", spent, held)
					}
				})
			}
		}
	}
}

// A 401 moves the request to the next provider of the model that the org's
// rules allow, and never to one they refuse.
func TestAProvidersRefusalMovesOnlyWhereTheOrgRulesAllow(t *testing.T) {
	const ok, refused = http.StatusOK, http.StatusUnauthorized
	for name, tc := range map[string]struct {
		targets []orgPolicyTarget
		answer  string
	}{
		"allowed_after_refused": {[]orgPolicyTarget{{"allowed-a", refused}, {"refused-b", ok}, {"allowed-c", ok}}, "200"},
		"none_left":             {[]orgPolicyTarget{{"allowed-a", refused}, {"refused-b", ok}}, `502 provider_auth_failed Provider "allowed-a" `},
	} {
		for _, rule := range orgPolicyFailoverRules {
			for _, route := range failoverRoutes {
				for _, stream := range []bool{false, true} {
					t.Run(fmt.Sprintf("%s/%s/%s/stream=%t", name, rule.name, route.name, stream), func(t *testing.T) {
						srv, hosts, _ := newOrgPolicyFailoverGateway(t, &rule.routing, tc.targets, "")
						w := orgPolicyPost(srv, orgPolicyKey, route.path, fmt.Sprintf(route.body, orgPolicyModel, stream))
						if got := failoverAnswer(w); !strings.HasPrefix(got, tc.answer) {
							t.Errorf("answer %s, want %s", got, tc.answer)
						}
						if a, b := len(hosts["allowed-a"].calls()), len(hosts["refused-b"].calls()); a != 1 || b != 0 {
							t.Errorf("%d calls to the first provider and %d to the refused one, want 1 and 0", a, b)
						}
					})
				}
			}
		}
	}
}

// Only chat and Messages move to another model after a provider's 401. The
// other endpoints answer it after one call.
func TestOnlyChatAndMessagesMoveToAnotherModelAfterARefusal(t *testing.T) {
	for _, tc := range []struct {
		path, body string
		moves      bool
	}{
		{"/v1/chat/completions", `"messages":[{"role":"user","content":"hi"}]`, true},
		{"/v1/messages", `"max_tokens":16,"messages":[{"role":"user","content":"hi"}]`, true},
		{"/v1/responses", `"input":"hi"`, false},
		{"/v1/completions", `"prompt":"hi"`, false},
		{"/v1/embeddings", `"input":"hi"`, false},
		{"/v1/images/generations", `"prompt":"hi"`, false},
		{"/v1/audio/speech", `"input":"hi","voice":"alloy"`, false},
	} {
		t.Run(tc.path, func(t *testing.T) {
			srv, hosts, _ := newOrgPolicyFailoverGateway(t, nil, nil, "allowed-fb")
			hosts["allowed-routed"].status = http.StatusUnauthorized
			w := orgPolicyPost(srv, orgPolicyKey, tc.path, fmt.Sprintf(`{"model":%q,%s}`, orgPolicyModel, tc.body))
			first, second := len(hosts["allowed-routed"].calls()), len(hosts["allowed-fb"].calls())
			if first != 1 || (second == 1) != tc.moves || (w.Code == http.StatusOK) != tc.moves {
				t.Errorf("answer %s after %d calls to the provider and %d to the fallback model's, want the fallback used = %t", failoverAnswer(w), first, second, tc.moves)
			}
		})
	}
}

// The org's status list does not hold a request that sends its own models[].
// The caller's own fallback settings do.
func TestOwnModelsAreHeldToTheCallersStatusList(t *testing.T) {
	for name, tc := range map[string]struct {
		models, config string
		moves          bool
	}{
		"the org's chain":        {"", "", false},
		"own models":             {`"models":["fallback-model"],`, "", true},
		"own models, own list":   {`"models":["fallback-model"],`, `{"fallback":{"on_status_codes":[429,503]}}`, false},
		"own models, turned off": {`"models":["fallback-model"],`, `{"fallback":{"enabled":false}}`, false},
	} {
		t.Run(name, func(t *testing.T) {
			srv, hosts, _ := newOrgPolicyFailoverGateway(t, &tenant.RoutingConfig{
				FallbackEnabled: true,
				ModelFallbacks:  map[string][]string{orgPolicyModel: {"fallback-model"}},
				Failover:        &tenant.FailoverConfig{Enabled: true, OnStatusCodes: []int{429, 500, 502, 503, 504}},
			}, nil, "allowed-fb")
			hosts["allowed-routed"].status = http.StatusUnauthorized
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(fmt.Sprintf(`{"model":%q,%s"messages":[{"role":"user","content":"hi"}]}`, orgPolicyModel, tc.models)))
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer "+orgPolicyKey)
			if tc.config != "" {
				r.Header.Set("x-agentcc-config", tc.config)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, r)
			if n := len(hosts["allowed-fb"].calls()); (n == 1) != tc.moves || (w.Code == http.StatusOK) != tc.moves {
				t.Errorf("answer %s after %d calls to the fallback model's provider, want it used = %t", failoverAnswer(w), n, tc.moves)
			}
		})
	}
}

// An output guardrail replaces the provider's refusal on Responses with the
// gateway's own words. Failover still tells flagged input from a refused key.
func TestInspectedResponsesKeepFlaggedInputAtItsProvider(t *testing.T) {
	for _, tc := range []struct {
		name, body string
		calls      int32
	}{
		{"flagged input", `{"error":{"code":403,"message":"Your input was refused","metadata":{"reasons":["violence"],"flagged_input":"hi"}}}`, 1},
		{"moderation code", `{"error":{"code":"moderation_blocked","message":"refused"}}`, 1},
		{"refused key", `{"error":{"code":403,"message":"Key limit exceeded"}}`, 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// Both providers refuse alike, so the calls show if the request moved.
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if r.Method != http.MethodPost {
					_, _ = io.WriteString(w, `{"data":[]}`)
					return
				}
				calls.Add(1)
				w.WriteHeader(http.StatusForbidden)
				_, _ = io.WriteString(w, tc.body)
			}))
			defer up.Close()
			policy := runtimePolicy("runtime-post", "enforce", "block", true, nil)
			srv, _ := runtimePolicyServer(t, up.URL, routeR2Org(policy), nil, func(cfg *config.Config) {
				cfg.Providers["spare"] = cfg.Providers["openai"]
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-5.5": {{Provider: "openai"}, {Provider: "spare"}}}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
			})
			defer srv.asyncWorker.Stop()
			w := runtimePolicySend(srv, guardedRoute{"responses", "/v1/responses", `{"model":"gpt-5.5","stream":%v,"input":%q}`}, false, "a")
			if w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), models.UpstreamRejectionMessage(http.StatusForbidden)) {
				t.Errorf("answer %d %s, want the gateway's own words for a provider's 403", w.Code, w.Body.String())
			}
			if got := calls.Load(); got != tc.calls {
				t.Errorf("%d provider calls, want %d", got, tc.calls)
			}
		})
	}
}

// The caller's own status list matches the status that the client gets too, also of a
// refusal for moderation. It never moves the request on a refusal of the gateway's own.
func TestTheCallersStatusListFollowsTheProvidersOwnStatus(t *testing.T) {
	providerErr := func(status int, body string) error {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(status)
			_, _ = io.WriteString(w, body)
		}))
		defer upstream.Close()
		p, err := openai.New("p", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai"})
		if err != nil {
			t.Fatal(err)
		}
		_, err = p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{Model: "m"})
		return err
	}
	blocked := &tenant.ProviderConfig{Enabled: true, APIKey: "k", APIFormat: "openai", BaseURL: "http://169.254.169.254/v1"}
	_, blockedErr := providers.NewOrgProviderCache(nil, false).GetOrCreateWithTenantConfig("org", "p", "k", blocked)

	for _, tc := range []struct {
		name   string
		err    error
		status int // what the client gets, and the only code in the list
		moves  bool
	}{
		{"a provider's 403 for moderation", providerErr(http.StatusForbidden, `{"error":{"message":"refused","code":"moderation_blocked"}}`), http.StatusForbidden, true},
		{"the gateway's own 403 for a blocked base_url", orgProviderError("m", "p", blockedErr), http.StatusForbidden, false},
		{"a provider's 400 that the adapter cannot read", providerErr(http.StatusBadRequest, "refused"), http.StatusBadGateway, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var apiErr *models.APIError
			if !errors.As(tc.err, &apiErr) || apiErr.Status != tc.status {
				t.Fatalf("error %v, want one with status %d", tc.err, tc.status)
			}
			rc := models.AcquireRequestContext()
			rc.Routing.FallbackPolicy = &models.RequestFallbackPolicy{StatusCodesSet: true, OnStatusCodes: []int{tc.status}}
			if trigger, decided := requestFallbackDecision(rc, nil, tc.err); trigger != tc.moves || !decided {
				t.Errorf("list [%d]: fallback %t (decided %t), want %t", tc.status, trigger, decided, tc.moves)
			}
		})
	}
}
