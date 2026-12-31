package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	choiceAllowed     = "other" // the provider the rules of orgPolicyRulesFor allow
	choiceInternalKey = "fixture-choice-internal-key"
)

// The refused provider sorts before the allowed one, and after it.
var choiceRefused = []string{"native", "zulu"}

// newChoiceGateway serves each of served from every provider in ids: from the
// org's own ones for orgPolicyKey, from the gateway's for choiceInternalKey.
// calls counts the model calls of each provider.
func newChoiceGateway(t *testing.T, format string, ids, served []string, setUp func(*config.Config, *tenant.OrgConfig)) (*Server, map[string]*atomic.Int32) {
	t.Helper()
	if format == "" {
		format = "openai"
	}
	off, calls := false, map[string]*atomic.Int32{}
	cfg := config.DefaultConfig()
	org := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{}, Providers: map[string]*tenant.ProviderConfig{}}
	for _, id := range ids {
		upstream, n := startOrgPolicyUpstream(t)
		calls[id] = n
		cfg.Providers[id] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "fixture-operator", APIFormat: format, Models: served, AutoDiscover: &off, Local: &off}
		org.Providers[id] = &tenant.ProviderConfig{Enabled: true, APIKey: "fixture-own", APIFormat: format, Models: served, ZDRAttested: true, DataRegion: "eu"}
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = append(orgPolicyKeys(), config.AuthKeyConfig{Name: "internal", Key: choiceInternalKey, Owner: "fixture", KeyType: "internal", Metadata: map[string]string{"org_id": orgPolicyOrg}})
	cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
	setUp(cfg, org)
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
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, calls
}

// choosesProvider reports whether the gateway chooses the provider of e: not
// when the route, the path or a header names it.
func (e orgPolicyEndpoint) choosesProvider() bool {
	return e.provider == "" && !e.headerKey && !e.webSocket() && e.name != "gemini_qualified"
}

// When the org's rules refuse one provider of a model and allow another, the
// call goes to the allowed one, whichever comes first. When they refuse both,
// the caller gets the rule's 403 and no provider is called.
func TestACallGoesToTheProviderTheOrgRulesAllow(t *testing.T) {
	served := []string{orgPolicyModel}
	for _, e := range orgPolicyEndpoints() {
		if !e.choosesProvider() {
			continue
		}
		for _, refused := range choiceRefused {
			ids := []string{refused, choiceAllowed}
			for _, rule := range orgPolicyRulesFor(refused) {
				t.Run(fmt.Sprintf("%s/own/%s/%s", e.name, refused, rule.name), func(t *testing.T) {
					srv, calls := newChoiceGateway(t, e.format, ids, served, func(_ *config.Config, org *tenant.OrgConfig) {
						rule.refuse(org.Routing, org.Providers[refused])
					})
					w := e.call(srv)
					e.expectServed(t, w, calls[choiceAllowed].Load())
					if n := calls[refused].Load(); n != 0 {
						t.Errorf("the refused provider got %d calls", n)
					}
				})
			}
			// An internal key uses the gateway's own providers: the one the org
			// lists the model under, a routing target or one that lists the
			// model. Decision calls bring the caller's own key.
			for _, by := range []string{"org_list", "targets", "gateway_list"} {
				if e.name == "systemone" || e.name == "decisions" {
					continue
				}
				t.Run(fmt.Sprintf("%s/%s/%s", e.name, by, refused), func(t *testing.T) {
					srv, calls := newChoiceGateway(t, e.format, ids, served, func(cfg *config.Config, org *tenant.OrgConfig) {
						org.Routing = denyProviders(refused)
						if by != "org_list" {
							org.Providers = nil
						}
						if by == "targets" {
							cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{orgPolicyModel: {{Provider: refused}, {Provider: choiceAllowed}}}
						}
					})
					for range 2 { // round robin starts at each target once
						calls[choiceAllowed].Store(0)
						w := e.callWith(srv, choiceInternalKey)
						e.expectServed(t, w, calls[choiceAllowed].Load())
					}
					if n := calls[refused].Load(); n != 0 {
						t.Errorf("the refused provider got %d calls", n)
					}
				})
			}
		}
		rule := orgPolicyRulesFor("")[0]
		for _, key := range []string{orgPolicyKey, choiceInternalKey} {
			if key == choiceInternalKey && (e.name == "systemone" || e.name == "decisions") {
				continue
			}
			t.Run(e.name+"/every_provider_refused/"+key, func(t *testing.T) {
				srv, calls := newChoiceGateway(t, e.format, choiceRefused, served, func(_ *config.Config, org *tenant.OrgConfig) {
					org.Routing = denyProviders("*")
				})
				w := e.callWith(srv, key)
				e.expectRefusal(t, w, rule)
				if a, b := calls["native"].Load(), calls["zulu"].Load(); a+b != 0 {
					t.Errorf("the refused providers got %d and %d calls", a, b)
				}
			})
		}
	}
}

// A provider the caller names, in the model or in a header, is refused when
// the org's rules refuse it. Another provider that lists the same name is not
// called in its place.
func TestAProviderTheCallerNamesIsNotReplaced(t *testing.T) {
	const named = "native/" + orgPolicyModel
	for _, e := range orgPolicyEndpoints() {
		keys := []string{orgPolicyKey, choiceInternalKey}
		switch e.name {
		case "chat", "messages", "responses", "embeddings":
		case "systemone", "decisions":
			keys = keys[:1]
		default:
			continue
		}
		for _, key := range keys {
			t.Run(e.name+"/model/"+key, func(t *testing.T) {
				srv, calls := newChoiceGateway(t, e.format, []string{"native", choiceAllowed}, []string{orgPolicyModel, named}, func(cfg *config.Config, org *tenant.OrgConfig) {
					org.Routing = denyProviders("native")
					if key == choiceInternalKey {
						// An id that two of the gateway's providers list is not
						// read as "<provider>/<model>".
						other := cfg.Providers[choiceAllowed]
						other.Models = []string{orgPolicyModel}
						cfg.Providers[choiceAllowed], org.Providers = other, nil
					}
				})
				e := e
				e.body = strings.Replace(e.body, orgPolicyModel, named, 1)
				w := e.callWith(srv, key)
				e.expectRefusal(t, w, orgPolicyRulesFor("native")[0])
				if a, b := calls["native"].Load(), calls[choiceAllowed].Load(); a+b != 0 {
					t.Errorf("%d calls to the named provider and %d to the other one, want none", a, b)
				}
			})
		}
	}
	for _, header := range []string{"x-agentcc-provider-lock", platformProviderHintHeader} {
		t.Run(header, func(t *testing.T) {
			srv, calls := newChoiceGateway(t, "", []string{"native", choiceAllowed}, []string{orgPolicyModel}, func(_ *config.Config, org *tenant.OrgConfig) {
				org.Routing = denyProviders("native")
			})
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"`+orgPolicyModel+`","messages":[{"role":"user","content":"hi"}]}`))
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer "+orgPolicyKey)
			r.Header.Set(header, "native")
			if header == platformProviderHintHeader {
				r.Header.Set(models.ProviderKeyHeader, "fixture-header-key")
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, r)
			if a, b := calls["native"].Load(), calls[choiceAllowed].Load(); w.Code != http.StatusForbidden || a+b != 0 {
				t.Errorf("status %d after %d calls to the named provider and %d to the other one, want 403 after none: %s", w.Code, a, b, w.Body)
			}
		})
	}
}

// A model fallback goes to the provider of its model that the rules allow too.
func TestAModelFallbackGoesToTheProviderTheOrgRulesAllow(t *testing.T) {
	for _, refused := range choiceRefused {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", refused, stream), func(t *testing.T) {
				srv, calls := newChoiceGateway(t, "", []string{refused, choiceAllowed}, []string{orgPolicyModel}, func(_ *config.Config, org *tenant.OrgConfig) {
					org.Routing = denyProviders(refused)
				})
				w := orgPolicyPost(srv, orgPolicyKey, "/v1/chat/completions", fmt.Sprintf(`{"model":"unlisted-model","models":[%q],"stream":%t,"messages":[{"role":"user","content":"hi"}]}`, orgPolicyModel, stream))
				if a, b := calls[refused].Load(), calls[choiceAllowed].Load(); w.Code != http.StatusOK || a != 0 || b != 1 {
					t.Errorf("status %d after %d calls to the refused provider and %d to the allowed one, want 200 after 0 and 1: %s", w.Code, a, b, w.Body)
				}
			})
		}
	}
}

// A rule only leaves providers out. A completion with an internal key, whose
// model no gateway provider serves, does not gain the org's own provider as a
// fallback because the org has a rule.
func TestARuleGivesAnInternalKeyNoOtherProvider(t *testing.T) {
	for _, ruled := range []bool{false, true} {
		t.Run(fmt.Sprintf("ruled=%t", ruled), func(t *testing.T) {
			srv, calls := newChoiceGateway(t, "", []string{choiceAllowed}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
				p := cfg.Providers[choiceAllowed]
				p.Models = []string{"gateway-model"}
				cfg.Providers[choiceAllowed] = p
				cfg.Routing.ModelFallbacks = map[string][]string{"unlisted-model": {orgPolicyModel}}
				if ruled {
					org.Routing = denyProviders("zulu")
				}
			})
			w := orgPolicyPost(srv, choiceInternalKey, "/v1/completions", `{"model":"unlisted-model","prompt":"hi"}`)
			if n := calls[choiceAllowed].Load(); w.Code != http.StatusNotFound || n != 0 {
				t.Errorf("status %d after %d calls, want 404 after none: %s", w.Code, n, w.Body)
			}
		})
	}
}

// The gateway's model_map names a provider that the rules refuse, and another
// provider lists the model: the call goes to that one.
func TestAMappedModelGoesToTheListingProviderTheOrgRulesAllow(t *testing.T) {
	srv, calls := newChoiceGateway(t, "", []string{"native", choiceAllowed}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
		org.Routing, org.Providers = denyProviders("native"), nil
		mapped := cfg.Providers["native"]
		mapped.Models = []string{"native-only-model"}
		cfg.Providers["native"] = mapped
		cfg.ModelMap = map[string]string{orgPolicyModel: "native"}
	})
	w := orgPolicyPost(srv, choiceInternalKey, "/v1/embeddings", `{"model":"`+orgPolicyModel+`","input":"hi"}`)
	if a, b := calls["native"].Load(), calls[choiceAllowed].Load(); w.Code != http.StatusOK || a != 0 || b != 1 {
		t.Errorf("status %d after %d calls to the refused provider and %d to the allowed one, want 200 after 0 and 1: %s", w.Code, a, b, w.Body)
	}
}

// The org's own model_map names one of its providers, and the org has a
// routing setting, so chat runs over its own providers with it. When the rules
// or the key's provider list leave the mapped provider out, the provider that
// lists the model serves every call. When they allow it, it keeps every call.
func TestAMappedModelKeepsItsProviderWithARoutingSetting(t *testing.T) {
	const listKey = "fixture-choice-list-key"
	settings := map[string]tenant.RoutingConfig{
		"strategy":        {Strategy: "round_robin"},
		"failover":        {Failover: &tenant.FailoverConfig{Enabled: true, MaxAttempts: 2}},
		"retry":           {Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: 1}},
		"circuit_breaker": {CircuitBreaker: &tenant.CircuitBreakerConfig{Enabled: true, FailureThreshold: 1, Cooldown: "1h"}},
	}
	for name, setting := range settings {
		for _, mapped := range choiceRefused {
			for _, model := range []string{orgPolicyModel, "vendor/" + orgPolicyModel} {
				for _, leftOutBy := range []string{"rule", "key", "nothing"} {
					for _, stream := range []bool{false, true} {
						t.Run(fmt.Sprintf("%s/%s/%s/left_out_by_%s/stream=%t", name, mapped, model, leftOutBy, stream), func(t *testing.T) {
							srv, calls := newChoiceGateway(t, "", []string{mapped, choiceAllowed}, []string{model}, func(cfg *config.Config, org *tenant.OrgConfig) {
								routing := setting
								if leftOutBy == "rule" {
									routing.ProviderLock = denyProviders(mapped).ProviderLock
								}
								org.Routing, org.ModelMap = &routing, map[string]string{model: mapped}
								cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: "list", Key: listKey, Owner: "fixture", KeyType: "byok", Providers: []string{choiceAllowed}, Metadata: map[string]string{"org_id": orgPolicyOrg}})
							})
							key, serves, other := orgPolicyKey, choiceAllowed, mapped
							switch leftOutBy {
							case "key":
								key = listKey
							case "nothing":
								serves, other = mapped, choiceAllowed
							}
							for i := int32(1); i <= 3; i++ {
								w := orgPolicyPost(srv, key, "/v1/chat/completions", fmt.Sprintf(failoverRoutes[0].body, model, stream))
								if a, b := calls[serves].Load(), calls[other].Load(); w.Code != http.StatusOK || a != i || b != 0 {
									t.Fatalf("call %d: answer %s after %d calls to %s and %d to %s, want 200 after %d and 0", i, failoverAnswer(w), a, serves, b, other, i)
								}
							}
						})
					}
				}
			}
		}
	}
}

// Only the refused provider lists the model, and the allowed one is a routing
// target. The router does not pick a target that sends a listed model under
// another name, so the rule is the answer. A target that is down for now makes
// it a 503.
func TestAnAllowedTargetThatCannotTakeTheCall(t *testing.T) {
	for path, input := range map[string]string{"/v1/chat/completions": `"messages":[{"role":"user","content":"hi"}]`, "/v1/embeddings": `"input":"hi"`} {
		for _, down := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/down=%t", path, down), func(t *testing.T) {
				srv, calls := newChoiceGateway(t, "", []string{"native", choiceAllowed}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
					org.Routing, org.Providers = denyProviders("native"), nil
					other, target := cfg.Providers[choiceAllowed], config.RoutingTargetConfig{Provider: choiceAllowed}
					other.Models = []string{"other-model"}
					cfg.Providers[choiceAllowed] = other
					if !down {
						target.ModelOverride = choiceAllowed + "/" + orgPolicyModel
					}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{orgPolicyModel: {{Provider: "native"}, target}}
				})
				if down {
					srv.handlers.registry.Router().SetHealthy(choiceAllowed, false)
				}
				w := orgPolicyPost(srv, choiceInternalKey, path, `{"model":"`+orgPolicyModel+`",`+input+`}`)
				if !down {
					expectOrgRefusal(t, w, "org_provider_denied")
				} else if w.Code != http.StatusServiceUnavailable || !strings.Contains(w.Body.String(), "all_providers_unavailable") {
					t.Errorf("status %d, body %s; want a 503 all_providers_unavailable", w.Code, w.Body)
				}
				if a, b := calls["native"].Load(), calls[choiceAllowed].Load(); a+b != 0 {
					t.Errorf("%d calls to the refused provider and %d to the allowed one, want none", a, b)
				}
			})
		}
	}
}

// Round robin and weights run among the allowed providers only: each of them
// keeps its turn, and none of the refused one's requests fail.
func TestTheRoutingStrategyRunsAmongTheAllowedProviders(t *testing.T) {
	for _, strategy := range []string{"round-robin", "weighted"} {
		t.Run(strategy, func(t *testing.T) {
			srv, calls := newChoiceGateway(t, "", []string{"native", choiceAllowed, "zulu"}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
				org.Routing, org.Providers = denyProviders("native"), nil
				cfg.Routing.DefaultStrategy = strategy
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{orgPolicyModel: {{Provider: "native", Weight: 98}, {Provider: choiceAllowed, Weight: 1}, {Provider: "zulu", Weight: 1}}}
				cfg.Routing.Failover.Enabled = false
			})
			for range 60 {
				if w := orgPolicyPost(srv, choiceInternalKey, "/v1/embeddings", `{"model":"`+orgPolicyModel+`","input":"hi"}`); w.Code != http.StatusOK {
					t.Fatalf("status %d: %s", w.Code, w.Body)
				}
			}
			refused, a, b := calls["native"].Load(), calls[choiceAllowed].Load(), calls["zulu"].Load()
			if refused != 0 || a+b != 60 || a == 0 || b == 0 || (strategy == "round-robin" && a != b) {
				t.Errorf("%d calls to the refused provider, %d and %d to the allowed ones", refused, a, b)
			}
		})
	}
}

// limitKeyProviders gives key the provider list ids in the config file.
func limitKeyProviders(cfg *config.Config, key string, ids ...string) {
	for i := range cfg.Auth.Keys {
		if cfg.Auth.Keys[i].Key == key {
			cfg.Auth.Keys[i].Providers = ids
		}
	}
}

// A key's own provider list narrows the choice too. A call goes to the provider
// that the list allows, whichever comes first, on every endpoint where the
// gateway chooses the provider. When the list leaves out both, the caller gets
// the key's 403 and no provider is called.
func TestACallGoesToTheProviderTheKeyAllows(t *testing.T) {
	served := []string{orgPolicyModel}
	for _, e := range orgPolicyEndpoints() {
		// Decision calls bring the caller's own key.
		if !e.choosesProvider() || e.name == "systemone" || e.name == "decisions" {
			continue
		}
		// The org's own providers for the org's key. For an internal key the
		// gateway's: one the org lists the model under, a routing target or one
		// that lists the model.
		for _, by := range []string{"own", "org_list", "targets", "gateway_list"} {
			key := choiceInternalKey
			if by == "own" {
				key = orgPolicyKey
			}
			setUp := func(cfg *config.Config, org *tenant.OrgConfig, ids []string) {
				limitKeyProviders(cfg, key, choiceAllowed)
				if by == "targets" || by == "gateway_list" {
					org.Providers = nil
				}
				if by == "targets" {
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{orgPolicyModel: {{Provider: ids[0]}, {Provider: ids[1]}}}
				}
			}
			for _, refused := range choiceRefused {
				t.Run(fmt.Sprintf("%s/%s/%s", e.name, by, refused), func(t *testing.T) {
					ids := []string{refused, choiceAllowed}
					srv, calls := newChoiceGateway(t, e.format, ids, served, func(cfg *config.Config, org *tenant.OrgConfig) { setUp(cfg, org, ids) })
					for range 4 { // round robin starts at each target
						calls[choiceAllowed].Store(0)
						w := e.callWith(srv, key)
						e.expectServed(t, w, calls[choiceAllowed].Load())
					}
					if n := calls[refused].Load(); n != 0 {
						t.Errorf("the provider the key leaves out got %d calls", n)
					}
				})
			}
			t.Run(fmt.Sprintf("%s/%s/none", e.name, by), func(t *testing.T) {
				srv, calls := newChoiceGateway(t, e.format, choiceRefused, served, func(cfg *config.Config, org *tenant.OrgConfig) { setUp(cfg, org, choiceRefused) })
				w := e.callWith(srv, key)
				if n := calls["native"].Load() + calls["zulu"].Load(); w.Code != http.StatusForbidden || n != 0 || !strings.Contains(w.Body.String(), "API key does not have access to") {
					t.Errorf("status %d after %d calls, want the key's 403 after none: %s", w.Code, n, w.Body)
				}
			})
		}
	}
}

// An org may list a model under a provider that only the org has. An internal key
// whose list leaves that one out is served by the gateway's provider on its list.
func TestAnInternalKeyGoesOnToTheGatewaysProviderItAllows(t *testing.T) {
	for _, e := range orgPolicyEndpoints() {
		// Decision calls bring the caller's own key.
		if !e.choosesProvider() || e.name == "systemone" || e.name == "decisions" {
			continue
		}
		t.Run(e.name, func(t *testing.T) {
			srv, calls := newChoiceGateway(t, e.format, []string{"native", choiceAllowed}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
				limitKeyProviders(cfg, choiceInternalKey, choiceAllowed)
				// An address that the gateway accepts for an org's provider. No call
				// goes there.
				cfg.OrgProviders.AllowPrivateURLs = true
				org.Providers["native"].BaseURL = "http://10.0.0.1:1"
				delete(cfg.Providers, "native")
				delete(org.Providers, choiceAllowed)
			})
			w := e.callWith(srv, choiceInternalKey)
			e.expectServed(t, w, calls[choiceAllowed].Load())
		})
	}
}

// The routing strategy runs among the providers of an internal key's list: every
// call goes to one of them, whatever the strategy. When the list allows none of
// the model's providers, or the caller names one that it leaves out, the answer
// is the key's 403.
func TestTheRoutingStrategyRunsAmongTheProvidersOfTheKey(t *testing.T) {
	routes := map[string]string{
		"/v1/chat/completions": `{"model":%q,"messages":[{"role":"user","content":"hi"}]}`,
		"/v1/messages":         `{"model":%q,"max_tokens":5,"messages":[{"role":"user","content":"hi"}]}`,
		"/v1/embeddings":       `{"model":%q,"input":"hi"}`,
	}
	for _, strategy := range []string{"", "round-robin", "weighted", "least-latency"} {
		for path, body := range routes {
			t.Run(strategy+path, func(t *testing.T) {
				srv, calls := newChoiceGateway(t, "", []string{"native", choiceAllowed, "zulu"}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
					org.Providers = nil
					limitKeyProviders(cfg, choiceInternalKey, choiceAllowed, "zulu")
					cfg.Routing.DefaultStrategy = strategy
					cfg.Routing.Failover.Enabled = false
				})
				for range 12 {
					if w := orgPolicyPost(srv, choiceInternalKey, path, fmt.Sprintf(body, orgPolicyModel)); w.Code != http.StatusOK {
						t.Fatalf("status %d: %s", w.Code, w.Body)
					}
				}
				refused, a, b := calls["native"].Load(), calls[choiceAllowed].Load(), calls["zulu"].Load()
				if refused != 0 || a+b != 12 || strategy == "round-robin" && a != b {
					t.Errorf("%d calls to the provider the key leaves out, %d and %d to the others", refused, a, b)
				}
				if w := orgPolicyPost(srv, choiceInternalKey, path, fmt.Sprintf(body, "native/"+orgPolicyModel)); w.Code != http.StatusForbidden || calls["native"].Load() != 0 {
					t.Errorf("a named provider that the key leaves out: status %d, want 403: %s", w.Code, w.Body)
				}
			})
		}
	}
	t.Run("none allowed", func(t *testing.T) {
		srv, calls := newChoiceGateway(t, "", []string{"native", "zulu"}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
			org.Providers = nil
			limitKeyProviders(cfg, choiceInternalKey, choiceAllowed)
		})
		w := orgPolicyPost(srv, choiceInternalKey, "/v1/chat/completions", fmt.Sprintf(routes["/v1/chat/completions"], orgPolicyModel))
		if w.Code != http.StatusForbidden || calls["native"].Load()+calls["zulu"].Load() != 0 {
			t.Errorf("status %d, want 403 and no call: %s", w.Code, w.Body)
		}
	})
}

// A model that the org's own refused provider and Future AGI both serve stays
// refused: the call never moves from the org's key to its credits.
func TestARefusedOwnProviderIsNotReplacedByCredits(t *testing.T) {
	for _, route := range failoverRoutes {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", route.name, stream), func(t *testing.T) {
				org := managedOptIn()
				org.Providers = map[string]*tenant.ProviderConfig{"operator": {APIKey: "org-own-key", APIFormat: "openai", Models: []string{managedModel}, Enabled: true}}
				org.Routing = denyProviders("operator")
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{authPlugin: true})
				g.grant(t, "org-m", 10_000_000)
				before := g.account(t, "org-m")
				w := orgPolicyPost(g.srv, managedOrgKey, route.path, fmt.Sprintf(route.body, managedModel, stream))
				if w.Code != http.StatusForbidden || g.managed.calls() != 0 || g.operator.calls() != 0 {
					t.Errorf("answer %s after %d calls on credits and %d on the org's key, want a 403 after none", failoverAnswer(w), g.managed.calls(), g.operator.calls())
				}
				if after := g.account(t, "org-m"); after != before {
					t.Errorf("the org's credits changed from %+v to %+v", before, after)
				}
			})
		}
	}
}

// A fallback to the org's own key after a primary on credits judges the org's
// providers as own keys: it passes over the refused one.
func TestAFallbackFromCreditsGoesToTheOwnProviderTheRulesAllow(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			second := startRecordingUpstream(t)
			org := mixedHopOrg()
			own := *org.Providers["operator"]
			org.Providers["second"] = &own
			org.Routing = denyProviders("operator")
			g := newManagedTestGatewayWith(t, org, managedGatewayOptions{authPlugin: true, configure: func(cfg *config.Config) {
				p := cfg.Providers["operator"]
				p.BaseURL = second.URL
				cfg.Providers["second"] = p
			}})
			g.grant(t, "org-m", 10_000_000)
			allowMixedBillingChains(g)
			failManaged(mixedHopManaged)(g)
			w := g.chat(t, mixedHopChat(mixedHopManaged, `,"models":["`+mixedHopOwn+`"]`)(stream), nil)
			if w.Code != http.StatusOK || g.managed.calls() != 1 || g.operator.calls() != 0 || second.calls() != 1 {
				t.Errorf("answer %s after %d calls on credits, %d to the refused provider and %d to the allowed one, want 200 after 1, 0 and 1", failoverAnswer(w), g.managed.calls(), g.operator.calls(), second.calls())
			}
		})
	}
}

// When the rules refuse the provider that the model map names and the one that
// the model's prefix names cannot be built, the call stays refused, as a first
// attempt and as a fallback, also where chains may mix billing modes.
func TestARefusalOutlivesAProviderThatCannotBeBuilt(t *testing.T) {
	prefix, _, _ := strings.Cut(managedModel, "/")
	for _, fallback := range []bool{false, true} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("fallback=%t/stream=%t", fallback, stream), func(t *testing.T) {
				second := startRecordingUpstream(t)
				org := mixedHopOrg()
				org.ModelMap = map[string]string{managedModel: "operator"}
				org.Providers[prefix] = &tenant.ProviderConfig{Enabled: true, APIKey: "org-own-key", APIFormat: "no-such-format", BaseURL: "://", Models: []string{managedModel}}
				org.Providers["second"] = &tenant.ProviderConfig{Enabled: true, APIKey: "org-own-key", APIFormat: "openai", Models: []string{"second-model"}}
				org.Routing = denyProviders("operator")
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{authPlugin: true, configure: func(cfg *config.Config) {
					p := cfg.Providers["operator"]
					p.BaseURL = second.URL
					cfg.Providers["second"] = p
				}})
				g.grant(t, "org-m", 10_000_000)
				allowMixedBillingChains(g)
				second.failFor.Store("second-model", http.StatusServiceUnavailable)
				body := mixedHopChat(managedModel, "")
				if fallback {
					body = mixedHopChat("second-model", `,"models":["`+managedModel+`"]`)
				}
				w := g.chat(t, body(stream), nil)
				if w.Code == http.StatusOK || g.managed.calls() != 0 || g.operator.calls() != 0 || (second.calls() == 1) != fallback {
					t.Errorf("answer %s after %d calls on credits and %d to the refused provider, want an error after none", failoverAnswer(w), g.managed.calls(), g.operator.calls())
				}
				if !fallback && (w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "org_provider_denied")) {
					t.Errorf("answer %s, want the rule's 403", failoverAnswer(w))
				}
			})
		}
	}
}

// A session pinned to a provider that the rules now refuse moves to an allowed
// one. A pin to an allowed provider holds while the others take turns.
func TestAStickySessionStaysOnlyOnAProviderTheRulesAllow(t *testing.T) {
	for _, pinned := range []string{"native", choiceAllowed, "zulu"} {
		t.Run(pinned, func(t *testing.T) {
			srv, calls := newChoiceGateway(t, "", []string{"native", choiceAllowed, "zulu"}, []string{orgPolicyModel}, func(cfg *config.Config, org *tenant.OrgConfig) {
				org.Routing, org.Providers = denyProviders("native"), nil
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{orgPolicyModel: {{Provider: "native"}, {Provider: choiceAllowed}, {Provider: "zulu"}}}
				cfg.Routing.Failover.Enabled = false
			})
			srv.handlers.promptCacheStore().Set(orgPolicyOrg, orgPolicyModel, "session", pinned)
			for range 4 {
				w := orgPolicyPost(srv, choiceInternalKey, "/v1/chat/completions", `{"model":"`+orgPolicyModel+`","prompt_cache_key":"session","messages":[{"role":"user","content":"hi"}]}`)
				if w.Code != http.StatusOK {
					t.Fatalf("answer %s", failoverAnswer(w))
				}
			}
			if n := calls["native"].Load(); n != 0 {
				t.Errorf("the refused provider got %d calls", n)
			}
			if n := calls[pinned].Load(); pinned != "native" && n != 4 {
				t.Errorf("the pinned provider got %d of 4 calls", n)
			}
		})
	}
}
