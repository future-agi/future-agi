package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The failover targets below are named for what the org's rules say of them:
// they refuse every "refused-*" provider and no other.
type orgPolicyTarget struct {
	provider string
	status   int
}

// Keys of the org. The first three use its own providers only: the second is
// in an access group that holds orgPolicyModel alone, and the third may use no
// provider but "allowed-a". The last is an internal key that may use every
// provider but "allowed-b".
const (
	orgPolicyCustomerKey = "fixture-customer-key"
	orgPolicyGroupKey    = "fixture-customer-group-key"
	orgPolicyListKey     = "fixture-customer-list-key"
	orgPolicyWithoutBKey = "fixture-without-b-key"
)

func orgRuleRefuses(provider string) bool { return strings.HasPrefix(provider, "refused-") }

// orgPolicyFailoverRules set up an org that holds a credential for each of
// its providers, attested or in the region except for the refused ones. The
// rules hold on every endpoint.
var orgPolicyFailoverRules = []struct {
	name, reason string
	routing      tenant.RoutingConfig
}{
	{"deny_providers", eligibility.CodeOrgProviderDenied, tenant.RoutingConfig{ProviderRulesAllEndpoints: &onAllEndpoints,
		ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"refused-*"}}}},
	{"allowed_providers", eligibility.CodeOrgProviderDenied, tenant.RoutingConfig{ProviderRulesAllEndpoints: &onAllEndpoints,
		ProviderLock: &tenant.ProviderLockConfig{Enabled: true, AllowedProviders: []string{"allowed-*"}}}},
	{"zdr", eligibility.CodeDataPolicyZDR, tenant.RoutingConfig{ProviderRulesAllEndpoints: &onAllEndpoints,
		DataPolicy: &tenant.DataPolicyConfig{ZDR: true}}},
	{"data_collection", eligibility.CodeDataPolicyCollection, tenant.RoutingConfig{ProviderRulesAllEndpoints: &onAllEndpoints,
		DataPolicy: &tenant.DataPolicyConfig{DataCollection: "deny"}}},
	{"allowed_regions", eligibility.CodeRegionNotAllowed, tenant.RoutingConfig{ProviderRulesAllEndpoints: &onAllEndpoints,
		DataPolicy: &tenant.DataPolicyConfig{AllowedRegions: []string{"eu"}}}},
}

// orgAttemptsProbe is attemptsProbe with the model of each attempt:
// "<provider> <model> <outcome> <reason>".
type orgAttemptsProbe struct{ attemptsProbe }

func (p *orgAttemptsProbe) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.attempts = nil
	for _, a := range rc.AttemptsSnapshot() {
		p.attempts = append(p.attempts, strings.TrimSpace(fmt.Sprintf("%s %s %s %s", a.Provider, a.Model, a.Outcome, a.Reason)))
	}
	return pipeline.ResultContinue()
}

// newOrgPolicyFailoverGateway serves orgPolicyModel from targets, tried in
// the order given, with two attempts. Routing itself always picks
// "allowed-routed", which is no target: every target is then one that only
// the failover can judge. fallbackOf serves "fallback-model" from the
// provider it names, the operator's model fallback of the unserved
// "missing-model" and of orgPolicyModel. A target with status 0 is down for
// now: its circuit is open.
func newOrgPolicyFailoverGateway(t *testing.T, rules *tenant.RoutingConfig, targets []orgPolicyTarget, fallbackOf string) (*Server, map[string]*failoverHost, *orgAttemptsProbe) {
	t.Helper()
	hosts, probe, off := map[string]*failoverHost{}, &orgAttemptsProbe{}, false
	cfg := config.DefaultConfig()
	org := &tenant.OrgConfig{Routing: rules, Providers: map[string]*tenant.ProviderConfig{}}
	add := func(id string, status int, model string) {
		hosts[id] = startFailoverHost(t, status)
		cfg.Providers[id] = config.ProviderConfig{APIFormat: "openai", BaseURL: hosts[id].URL, APIKey: "fixture-" + id, Models: []string{model}, AutoDiscover: &off, Local: &off}
		own := &tenant.ProviderConfig{Enabled: true, APIKey: "fixture-own-" + id, APIFormat: "openai", DataRegion: "us"}
		if !orgRuleRefuses(id) {
			own.ZDRAttested, own.DataRegion = true, "eu-west-1"
		}
		// An internal key calls the operator's instance, which config.yaml attests.
		pc := cfg.Providers[id]
		pc.ZDRAttested, pc.DataRegion = own.ZDRAttested, own.DataRegion
		cfg.Providers[id] = pc
		org.Providers[id] = own
	}
	var order []string
	var routed []config.RoutingTargetConfig
	for _, target := range targets {
		add(target.provider, target.status, orgPolicyModel)
		order = append(order, target.provider)
		routed = append(routed, config.RoutingTargetConfig{Provider: target.provider})
	}
	add("allowed-routed", http.StatusOK, orgPolicyModel)
	cfg.Routing.ConditionalRoutes = []config.ConditionalRouteConfig{{
		Name:      "routed",
		Condition: config.ConditionConfig{Field: "model", Op: "$eq", Value: orgPolicyModel},
		Action:    config.RouteActionConfig{Provider: "allowed-routed"},
	}}
	if fallbackOf != "" {
		add(fallbackOf, http.StatusOK, "fallback-model")
		cfg.Routing.ModelFallbacks = map[string][]string{"missing-model": {"fallback-model"}, orgPolicyModel: {"fallback-model"}}
	}
	cfg.Routing.DefaultStrategy = "least-latency"
	if len(routed) > 0 {
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{orgPolicyModel: routed}
	}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
	cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: time.Hour}
	cfg.A2A.Enabled = true
	cfg.Auth.Enabled = true
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{"team": {Models: []string{orgPolicyModel}}}
	key := func(token, keyType string, only ...string) config.AuthKeyConfig {
		return config.AuthKeyConfig{Name: token, Key: token, Owner: "fixture", KeyType: keyType, Providers: only, Metadata: map[string]string{"org_id": orgPolicyOrg}}
	}
	grouped := key(orgPolicyGroupKey, "byok")
	grouped.Metadata["access_groups"] = "team"
	cfg.Auth.Keys = []config.AuthKeyConfig{key(orgPolicyKey, "internal"), key(orgPolicyCustomerKey, "byok"), grouped,
		key(orgPolicyListKey, "byok", "allowed-a"), key(orgPolicyWithoutBKey, "internal", "allowed-routed", "allowed-c", "refused-a")}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("no gateway can load this config: %v", err)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	orgs := tenant.NewStore()
	orgs.Set(orgPolicyOrg, org)
	keys := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), probe), keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	seedLatencies(srv, order)
	for _, target := range targets {
		if target.status == 0 {
			srv.handlers.failover.Load().CircuitBreakers().Get(routing.BreakerKey(target.provider, orgPolicyModel, "")).RecordFailure(0, &models.APIError{Status: http.StatusBadGateway})
		}
	}
	return srv, hosts, probe
}

func orgPolicyPost(srv *Server, key, path, body string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+key)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// A failover target the org's rules refuse is never called, uses no attempt,
// and gives way to a later target they allow. When they refuse every target,
// the caller gets the rule's 403. Chat records a refused target once.
func TestFailoverTargetsAreHeldToTheOrgRules(t *testing.T) {
	const ok, down = http.StatusOK, http.StatusServiceUnavailable
	for _, tc := range []struct {
		name    string
		targets []orgPolicyTarget
		served  string // the provider that answers; "" for none
		failed  string // how the answer starts when none does; "" for the rule's 403
	}{
		{"every_target_allowed", []orgPolicyTarget{{"allowed-a", down}, {"allowed-b", ok}}, "allowed-b", ""},
		{"refused_after_a_failure", []orgPolicyTarget{{"allowed-a", down}, {"refused-b", ok}}, "",
			"502 provider_503 "},
		{"later_target_after_a_failure", []orgPolicyTarget{{"allowed-a", down}, {"refused-b", ok}, {"allowed-c", ok}}, "allowed-c", ""},
		{"later_target_after_two_refused", []orgPolicyTarget{{"refused-a", ok}, {"refused-b", ok}, {"allowed-c", ok}}, "allowed-c", ""},
		{"allowed_target_down", []orgPolicyTarget{{"allowed-a", 0}, {"refused-b", ok}}, "", "503 all_providers_unavailable "},
		{"every_target_refused_one_down", []orgPolicyTarget{{"refused-a", 0}, {"refused-b", ok}}, "", ""},
		{"every_target_refused", []orgPolicyTarget{{"refused-a", ok}, {"refused-b", ok}}, "", ""},
	} {
		for _, rule := range orgPolicyFailoverRules {
			for _, route := range failoverRoutes {
				for _, stream := range []bool{false, true} {
					t.Run(fmt.Sprintf("%s/%s/%s/stream=%t", tc.name, rule.name, route.name, stream), func(t *testing.T) {
						srv, hosts, probe := newOrgPolicyFailoverGateway(t, &rule.routing, tc.targets, "")
						w := orgPolicyPost(srv, orgPolicyKey, route.path, fmt.Sprintf(route.body, orgPolicyModel, stream))
						var refused []string
						for _, target := range tc.targets {
							if !orgRuleRefuses(target.provider) {
								continue
							}
							if target.status != 0 { // selection passes over an open circuit without a record
								refused = append(refused, target.provider)
							}
							if n := len(hosts[target.provider].calls()); n != 0 {
								t.Errorf("%s, which the org's rules refuse, got %d calls", target.provider, n)
							}
						}
						switch {
						case tc.served != "":
							if w.Code != http.StatusOK || w.Header().Get("x-agentcc-provider") != tc.served || len(hosts[tc.served].calls()) != 1 {
								t.Errorf("answer %s by %q, want 200 by %q", failoverAnswer(w), w.Header().Get("x-agentcc-provider"), tc.served)
							}
						case tc.failed != "":
							if got := failoverAnswer(w); !strings.HasPrefix(got, tc.failed) {
								t.Errorf("answer %s, want %s", got, tc.failed)
							}
						default:
							if !strings.HasPrefix(failoverAnswer(w), "403 model_not_permitted ") || !strings.Contains(w.Body.String(), `"reason":"`+rule.reason+`"`) {
								t.Errorf("answer %s, want a 403 model_not_permitted with reason %s", w.Body, rule.reason)
							}
						}
						if route.name != "chat" {
							return
						}
						var skipped []string
						for _, a := range probe.seen() {
							if id, ok := strings.CutSuffix(a, " "+orgPolicyModel+" skipped policy"); ok {
								skipped = append(skipped, id)
							}
						}
						if !slices.Equal(skipped, refused) {
							t.Errorf("attempts %q, want each of %q skipped by policy once", probe.seen(), refused)
						}
					})
				}
			}
		}
	}
}

// A target that the org's rules refuse and one that the key's provider list
// leaves out give the rule's 403 in either order, and "unavailable" while a
// target that both allow is down.
func TestFailoverAnswersMixedRefusalsInAnyOrder(t *testing.T) {
	const ok = http.StatusOK
	rule := orgPolicyFailoverRules[0]
	for name, tc := range map[string]struct {
		targets []orgPolicyTarget
		want    string
	}{
		"rule_first": {[]orgPolicyTarget{{"refused-a", ok}, {"allowed-b", ok}}, "403 model_not_permitted "},
		"key_first":  {[]orgPolicyTarget{{"allowed-b", ok}, {"refused-a", ok}}, "403 model_not_permitted "},
		"one_down":   {[]orgPolicyTarget{{"refused-a", ok}, {"allowed-b", ok}, {"allowed-c", 0}}, "503 all_providers_unavailable "},
	} {
		for _, route := range failoverRoutes {
			t.Run(name+"/"+route.name, func(t *testing.T) {
				srv, hosts, _ := newOrgPolicyFailoverGateway(t, &rule.routing, tc.targets, "")
				w := orgPolicyPost(srv, orgPolicyWithoutBKey, route.path, fmt.Sprintf(route.body, orgPolicyModel, false))
				if got := failoverAnswer(w); !strings.HasPrefix(got, tc.want) {
					t.Errorf("answer %s, want %s", got, tc.want)
				}
				if a, b := len(hosts["refused-a"].calls()), len(hosts["allowed-b"].calls()); a+b != 0 {
					t.Errorf("the refused targets got %d and %d calls", a, b)
				}
			})
		}
	}
}

// When the org's rules refuse every target of the requested model, chat still
// moves on to a fallback model that they allow: the request's own models[],
// or the operator's model fallback.
func TestChatFallsBackWhenTheOrgRulesRefuseEveryTarget(t *testing.T) {
	for _, own := range []string{"", `"models":["fallback-model"],`} {
		for _, stream := range []bool{false, true} {
			if own == "" && stream {
				continue // the operator's fallback does not serve this stream, with or without the rules
			}
			t.Run(fmt.Sprintf("own_models=%t/stream=%t", own != "", stream), func(t *testing.T) {
				srv, hosts, _ := newOrgPolicyFailoverGateway(t, &orgPolicyFailoverRules[0].routing, []orgPolicyTarget{{"refused-a", http.StatusOK}, {"refused-b", http.StatusOK}}, "allowed-fb")
				w := orgPolicyPost(srv, orgPolicyKey, "/v1/chat/completions", fmt.Sprintf(`{"model":%q,%s"stream":%t,"messages":[{"role":"user","content":"hi"}]}`, orgPolicyModel, own, stream))
				if w.Code != http.StatusOK || len(hosts["allowed-fb"].calls()) != 1 {
					t.Errorf("answer %s after %d calls to the fallback model's provider, want 200 after 1", failoverAnswer(w), len(hosts["allowed-fb"].calls()))
				}
				if a, b := len(hosts["refused-a"].calls()), len(hosts["refused-b"].calls()); a+b != 0 {
					t.Errorf("the refused targets got %d and %d calls", a, b)
				}
			})
		}
	}
}

// customerFailoverRouting makes the org's own failover, the one its customer
// keys use, start each request at the next of its providers.
func customerFailoverRouting(rule tenant.RoutingConfig, maxAttempts int) *tenant.RoutingConfig {
	rule.Strategy = "round_robin"
	rule.Failover = &tenant.FailoverConfig{Enabled: true, MaxAttempts: maxAttempts}
	rule.CircuitBreaker = &tenant.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: "1h"}
	return &rule
}

// listOrgModels lists orgPolicyModel on each of the org's providers but
// except, for its customer keys to be routed over.
func listOrgModels(srv *Server, except string) {
	org := *srv.handlers.tenantStore.Get(orgPolicyOrg)
	for id, own := range org.Providers {
		if id != except {
			own.Models = []string{orgPolicyModel}
		}
	}
	srv.handlers.tenantStore.Set(orgPolicyOrg, &org)
}

// In the failover over the org's own providers too, a refused target uses no
// attempt: every request is served by the provider the rules allow, wherever
// the strategy starts, and records a refused target once at most.
func TestOrgFailoverPassesOverTargetsTheOrgRulesRefuse(t *testing.T) {
	for _, rule := range orgPolicyFailoverRules {
		for _, key := range []string{orgPolicyCustomerKey, orgPolicyGroupKey} {
			for _, maxAttempts := range []int{1, 2} {
				for _, stream := range []bool{false, true} {
					t.Run(fmt.Sprintf("%s/%s/max_attempts=%d/stream=%t", rule.name, key, maxAttempts, stream), func(t *testing.T) {
						srv, hosts, probe := newOrgPolicyFailoverGateway(t, customerFailoverRouting(rule.routing, maxAttempts),
							[]orgPolicyTarget{{"allowed-a", http.StatusOK}, {"refused-b", http.StatusOK}, {"refused-c", http.StatusOK}}, "")
						listOrgModels(srv, "allowed-routed")
						skips := 0
						for i := 1; i <= 6; i++ {
							w := orgPolicyPost(srv, key, "/v1/chat/completions", fmt.Sprintf(failoverRoutes[0].body, orgPolicyModel, stream))
							if w.Code != http.StatusOK || len(hosts["allowed-a"].calls()) != i {
								t.Errorf("request %d: answer %s after %d calls to the allowed provider", i, failoverAnswer(w), len(hosts["allowed-a"].calls()))
							}
							seen := probe.seen()
							for _, id := range []string{"refused-b", "refused-c"} {
								n := 0
								for _, a := range seen {
									if strings.HasPrefix(a, id+" ") {
										n++
									}
								}
								if n > 1 {
									t.Errorf("request %d: attempts %q record %s %d times", i, seen, id, n)
								}
								skips += n
							}
						}
						if skips == 0 {
							t.Error("no request started at a refused provider; the test exercised nothing")
						}
						if b, c := len(hosts["refused-b"].calls()), len(hosts["refused-c"].calls()); b+c != 0 {
							t.Errorf("the refused providers got %d and %d calls", b, c)
						}
					})
				}
			}
		}
	}
}

// The failover over the org's own providers passes over a provider that the
// key's own list leaves out, for an org with no rule too: every request is
// served by the listed one, wherever the strategy starts.
func TestOrgFailoverPassesOverProvidersTheKeyMayNotUse(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			srv, hosts, _ := newOrgPolicyFailoverGateway(t, customerFailoverRouting(tenant.RoutingConfig{}, 1),
				[]orgPolicyTarget{{"allowed-a", http.StatusOK}, {"allowed-b", http.StatusOK}, {"allowed-c", http.StatusOK}}, "")
			listOrgModels(srv, "allowed-routed")
			for i := 1; i <= 6; i++ {
				w := orgPolicyPost(srv, orgPolicyListKey, "/v1/chat/completions", fmt.Sprintf(failoverRoutes[0].body, orgPolicyModel, stream))
				if w.Code != http.StatusOK || len(hosts["allowed-a"].calls()) != i {
					t.Errorf("request %d: answer %s after %d calls to the listed provider", i, failoverAnswer(w), len(hosts["allowed-a"].calls()))
				}
			}
			if b, c := len(hosts["allowed-b"].calls()), len(hosts["allowed-c"].calls()); b+c != 0 {
				t.Errorf("the providers outside the key's list got %d and %d calls", b, c)
			}
		})
	}
}

// While the org's allowed provider is down for now, the caller is told that
// no provider is available, not that the org's rules refuse the call: the
// next try can be served.
func TestOrgFailoverKeepsUnavailableWhileTheAllowedTargetIsDown(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			srv, hosts, _ := newOrgPolicyFailoverGateway(t, customerFailoverRouting(orgPolicyFailoverRules[0].routing, 2),
				[]orgPolicyTarget{{"allowed-a", http.StatusServiceUnavailable}, {"refused-b", http.StatusOK}, {"refused-c", http.StatusOK}}, "")
			listOrgModels(srv, "allowed-routed")
			for i := 1; i <= 6; i++ {
				w := orgPolicyPost(srv, orgPolicyCustomerKey, "/v1/chat/completions", fmt.Sprintf(failoverRoutes[0].body, orgPolicyModel, stream))
				want := http.StatusServiceUnavailable
				if i == 1 {
					want = http.StatusBadGateway // the call that opens the circuit
				}
				if w.Code != want {
					t.Errorf("request %d: answer %s, want %d", i, failoverAnswer(w), want)
				}
			}
			if n := len(hosts["allowed-a"].calls()); n != 1 {
				t.Errorf("the allowed provider got %d calls, want 1", n)
			}
			if b, c := len(hosts["refused-b"].calls()), len(hosts["refused-c"].calls()); b+c != 0 {
				t.Errorf("the refused providers got %d and %d calls", b, c)
			}
		})
	}
}

// Completions with a key held to a model and a provider answers as before,
// with or without a rule of the org that allows the provider.
func TestCompletionsServesAKeyHeldToItsLists(t *testing.T) {
	for _, denied := range []string{"", "other"} {
		srv, calls := orgPolicyGateway(t, "", func(r *tenant.RoutingConfig, _ *tenant.ProviderConfig) {
			if denied != "" {
				r.ProviderLock = &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{denied}}
				r.ProviderRulesAllEndpoints = &onAllEndpoints
			}
		})
		for _, lists := range []struct {
			models, providers []string
			status            int
		}{
			{[]string{orgPolicyModel}, []string{orgPolicyProvider}, http.StatusOK},
			{nil, []string{"other"}, http.StatusForbidden},
			{[]string{"other"}, nil, http.StatusForbidden},
		} {
			_, token := srv.keyStore.Create("lists", "fixture", lists.models, lists.providers, map[string]string{"org_id": orgPolicyOrg})
			before := calls.Load()
			w := orgPolicyPost(srv, token, "/v1/completions", `{"model":"`+orgPolicyModel+`","prompt":"hi"}`)
			want := int32(0)
			if lists.status == http.StatusOK {
				want = 1
			}
			if n := calls.Load() - before; w.Code != lists.status || n != want {
				t.Errorf("denied %q, key lists %v %v: status %d after %d calls, want %d after %d: %s", denied, lists.models, lists.providers, w.Code, n, lists.status, want, w.Body)
			}
		}
	}
}

// Completions and the Gemini routes run no provider failover: their one hop
// is the model fallback that routing itself takes for a model nobody serves.
// The rules hold on the provider it moved to.
func TestResolutionFallbackIsHeldToTheOrgRules(t *testing.T) {
	for _, route := range []struct{ name, path, body string }{
		{"completions", "/v1/completions", `{"model":"missing-model","prompt":"hi"}`},
		{"completions_stream", "/v1/completions", `{"model":"missing-model","prompt":"hi","stream":true}`},
		{"gemini", "/v1beta/models/missing-model:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
	} {
		for _, rule := range orgPolicyFailoverRules {
			for _, provider := range []string{"allowed-fb", "refused-fb"} {
				t.Run(fmt.Sprintf("%s/%s/%s", route.name, rule.name, provider), func(t *testing.T) {
					srv, hosts, _ := newOrgPolicyFailoverGateway(t, &rule.routing, nil, provider)
					w := orgPolicyPost(srv, orgPolicyKey, route.path, route.body)
					status, calls := http.StatusOK, 1
					if orgRuleRefuses(provider) {
						status, calls = http.StatusForbidden, 0
					}
					if n := len(hosts[provider].calls()); w.Code != status || n != calls {
						t.Errorf("status %d after %d calls, want %d after %d: %s", w.Code, n, status, calls, w.Body)
					}
					if status == http.StatusForbidden && !strings.Contains(w.Body.String(), `"reason":"`+rule.reason+`"`) {
						t.Errorf("body %s, want reason %s", w.Body, rule.reason)
					}
				})
			}
		}
	}
}

// Rules that the org has not extended to every endpoint hold on chat's failover
// and leave the failover of Responses as it was: the target they refuse serves.
func TestFailoverIsHeldToTheOrgRulesWhereTheyReach(t *testing.T) {
	for _, rule := range orgPolicyFailoverRules {
		for _, route := range failoverRoutes {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/stream=%t", rule.name, route.name, stream), func(t *testing.T) {
					routing := rule.routing
					routing.ProviderRulesAllEndpoints = nil
					srv, hosts, _ := newOrgPolicyFailoverGateway(t, &routing,
						[]orgPolicyTarget{{"allowed-a", http.StatusServiceUnavailable}, {"refused-b", http.StatusOK}}, "")
					w := orgPolicyPost(srv, orgPolicyKey, route.path, fmt.Sprintf(route.body, orgPolicyModel, stream))
					status, calls := http.StatusOK, 1
					if route.name == "chat" {
						status, calls = http.StatusBadGateway, 0
					}
					if n := len(hosts["refused-b"].calls()); w.Code != status || n != calls {
						t.Errorf("answer %s after %d calls of the refused target, want %d after %d", failoverAnswer(w), n, status, calls)
					}
				})
			}
		}
	}
}

// A scheduled chat job's failover is held to the rules that the org extends to
// every endpoint, as they are when it runs: a refused target gets no call, and
// allowed ones serve as before. Other rules leave the failover as it is.
func TestScheduledFailoverIsHeldToTheOrgRules(t *testing.T) {
	for _, tc := range []struct {
		name     string
		deny     []string
		extended *bool
		served   string // "" when the job fails
	}{
		{"no_rule", nil, nil, "sched-b"},
		{"targets_allowed", []string{"other"}, &onAllEndpoints, "sched-b"},
		{"refused_then_allowed", []string{"sched-b"}, &onAllEndpoints, "sched-c"},
		{"no_allowed_target_left", []string{"sched-b", "sched-c"}, &onAllEndpoints, ""},
		{"rules_not_extended", []string{"sched-b", "sched-c"}, nil, "sched-b"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ups := map[string]*scheduledTargetUpstream{
				"sched-a": newScheduledTargetUpstream(t, http.StatusServiceUnavailable),
				"sched-b": newScheduledTargetUpstream(t, http.StatusOK),
				"sched-c": newScheduledTargetUpstream(t, http.StatusOK),
			}
			f := newScheduledFailoverFixture(t, []config.RoutingTargetConfig{{Provider: "sched-a"}, {Provider: "sched-b"}, {Provider: "sched-c"}}, ups, nil)
			if tc.deny != nil {
				org := *f.srv.handlers.tenantStore.Get("alpha")
				org.Routing = &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: tc.deny}, ProviderRulesAllEndpoints: tc.extended}
				f.srv.handlers.tenantStore.Set("alpha", &org)
			}
			out, err := f.srv.executeScheduled(scheduledCreatorJob(f))
			if ups["sched-a"].calls.Load() == 0 {
				t.Fatal("the first target was never called; failover was not exercised")
			}
			for _, id := range []string{"sched-b", "sched-c"} {
				want := int32(0)
				if id == tc.served {
					want = 1
				}
				if n := ups[id].calls.Load(); n != want {
					t.Errorf("%s was called %d times, want %d", id, n, want)
				}
			}
			if served := err == nil && strings.Contains(string(out), "target answer"); served != (tc.served != "") {
				t.Errorf("result %s, error %v; want served=%t", out, err, tc.served != "")
			}
		})
	}
}

// The same holds for a scheduled job's failover over the org's own providers,
// which the org turns on for its keys.
func TestScheduledOrgFailoverIsHeldToTheOrgRules(t *testing.T) {
	for _, tc := range []struct {
		name     string
		extended *bool
		served   bool
	}{
		{"rules_extended", &onAllEndpoints, false},
		{"rules_not_extended", nil, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ups := map[string]*scheduledTargetUpstream{
				"sched-a": newScheduledTargetUpstream(t, http.StatusServiceUnavailable),
				"sched-b": newScheduledTargetUpstream(t, http.StatusOK),
			}
			f := newScheduledFailoverFixture(t, nil, ups, nil)
			org := *f.srv.handlers.tenantStore.Get("alpha")
			org.Routing = customerFailoverRouting(tenant.RoutingConfig{ProviderRulesAllEndpoints: tc.extended,
				ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"sched-b"}}}, 2)
			f.srv.handlers.tenantStore.Set("alpha", &org)
			// Wherever the strategy starts, only sched-b can answer.
			out, err := f.srv.executeScheduled(scheduledCreatorJob(f))
			served := err == nil && strings.Contains(string(out), "target answer")
			if n := ups["sched-b"].calls.Load(); served != tc.served || (n == 1) != tc.served {
				t.Errorf("result %s, error %v after %d calls of the refused provider; want served=%t", out, err, n, tc.served)
			}
		})
	}
}

// lookupProvider counts how often the policy check asks a provider about its
// wire format, the first provider lookup the check makes.
type lookupProvider struct {
	providers.Provider
	lookups int
}

func (p *lookupProvider) UsesOpenRouter() bool { p.lookups++; return false }

// An org without a rule costs no lookup: the check ends before it reads the
// provider or the catalogue.
func TestOrgWithoutARuleCostsNoLookup(t *testing.T) {
	h := &Handlers{}
	for _, tc := range []struct {
		name    string
		org     *tenant.OrgConfig
		lookups int
	}{
		{"no_org", nil, 0},
		{"no_routing", &tenant.OrgConfig{}, 0},
		{"no_rule", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Strategy: "round_robin"}}, 0},
		{"lock_off", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{DenyProviders: []string{"native"}}}}, 0},
		{"empty_policy", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{DataCollection: "allow"}}}, 0},
		{"lock", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true}}}, 1},
		{"preview_block", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{BlockPreviewInEnvs: []string{"prod"}}}}, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			p := &lookupProvider{}
			if refusal := h.orgPolicyRefusal(rc, tc.org, "native", "m", p); refusal != nil {
				t.Errorf("refused: %v", refusal)
			}
			if p.lookups != tc.lookups {
				t.Errorf("%d provider lookups, want %d", p.lookups, tc.lookups)
			}
		})
	}
}

// A refusal by the org's rules never moves a call from the org's own key to
// Future AGI credits, and holds or charges none; an allowed call stays on the
// own key.
func TestOrgRulesNeverMoveACallToCredits(t *testing.T) {
	const model = "shared-model"
	for _, route := range []struct{ name, path, body string }{
		{"responses", "/v1/responses", `{"model":"` + model + `","input":"hi"}`},
		{"completions", "/v1/completions", `{"model":"` + model + `","prompt":"hi"}`},
		{"embeddings", "/v1/embeddings", `{"model":"` + model + `","input":"hi"}`},
		{"images", "/v1/images/generations", `{"model":"` + model + `","prompt":"hi"}`},
	} {
		for _, denied := range []string{"operator", "openrouter"} {
			t.Run(route.name+"/denied="+denied, func(t *testing.T) {
				hosts := map[string]*failoverHost{"operator": startFailoverHost(t, http.StatusOK), "openrouter": startFailoverHost(t, http.StatusOK)}
				org := managedOptIn()
				org.Providers = map[string]*tenant.ProviderConfig{"operator": {APIKey: "org-own-key", APIFormat: "openai", Models: []string{model}, Enabled: true}}
				if org.Routing == nil {
					org.Routing = &tenant.RoutingConfig{}
				}
				org.Routing.ProviderLock = &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{denied}}
				org.Routing.ProviderRulesAllEndpoints = &onAllEndpoints
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{authPlugin: true, configure: func(cfg *config.Config) {
					for id, host := range hosts {
						p := cfg.Providers[id]
						p.BaseURL = host.URL
						cfg.Providers[id] = p
					}
				}})
				g.grant(t, "org-m", 10_000_000)
				before := g.account(t, "org-m")
				r := httptest.NewRequest(http.MethodPost, route.path, strings.NewReader(route.body))
				r.Header.Set("Content-Type", "application/json")
				r.Header.Set("Authorization", "Bearer "+managedOrgKey)
				w := httptest.NewRecorder()
				g.srv.httpServer.Handler.ServeHTTP(w, r)
				status, own := http.StatusOK, []string{"Bearer org-own-key"}
				if denied == "operator" {
					status, own = http.StatusForbidden, nil
				}
				if w.Code != status || !slices.Equal(hosts["operator"].calls(), own) || len(hosts["openrouter"].calls()) != 0 {
					t.Errorf("status %d, own key calls %q, credits calls %q; want %d, %q and none: %s", w.Code, hosts["operator"].calls(), hosts["openrouter"].calls(), status, own, w.Body)
				}
				if after := g.account(t, "org-m"); after != before {
					t.Errorf("credits account %+v, want it unchanged at %+v", after, before)
				}
			})
		}
	}
}
