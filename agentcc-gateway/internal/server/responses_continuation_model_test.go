package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// continuedGateway is a gateway in front of two OpenAI-format hosts, "a" and "b",
// that have the Responses API. Each answers with response IDs of its own.
type continuedGateway struct {
	srv     *Server
	tenants *tenant.Store
	mu      sync.Mutex
	calls   []string // "<host> <model> <credential>"
	down    string   // the host that answers 503
}

const (
	continuedOrg       = "org-continued"
	continuedOrgKey    = "sk-continued-own"        // uses the organization's own providers only
	continuedAnyKey    = "sk-continued-any"        // may use the gateway's providers
	continuedModelsKey = "sk-continued-team-model" // the same, for team-model only
)

func newContinuedGateway(t *testing.T, change func(*config.Config, *tenant.OrgConfig)) *continuedGateway {
	t.Helper()
	g := &continuedGateway{tenants: tenant.NewStore()}
	cfg := config.DefaultConfig()
	cfg.OrgProviders.AllowPrivateURLs = true
	cfg.Auth.Enabled = true
	org := map[string]string{"org_id": continuedOrg}
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "own", Key: continuedOrgKey, Owner: "user", KeyType: "byok", Metadata: org},
		{Name: "any", Key: continuedAnyKey, Owner: "user", KeyType: "internal", Metadata: org},
		{Name: "models", Key: continuedModelsKey, Owner: "user", KeyType: "internal", Models: []string{"team-model"}, Metadata: org},
	}
	for _, host := range []string{"a", "b"} {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { g.serve(host, w, r) }))
		t.Cleanup(up.Close)
		cfg.Providers[host] = config.ProviderConfig{BaseURL: up.URL, APIKey: "gateway-" + host, APIFormat: "openai", Models: []string{"m"}}
	}
	orgCfg := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{}}
	if change != nil {
		change(cfg, orgCfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	g.tenants.Set(continuedOrg, orgCfg)
	g.srv = New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), g.tenants, nil)
	releaseTestServer(t, g.srv)
	g.srv.ready.Store(true)
	return g
}

func (g *continuedGateway) serve(host string, w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost { // the start-up connectivity check
		fmt.Fprint(w, `{"data":[]}`)
		return
	}
	var req struct {
		Model  string `json:"model"`
		Stream bool   `json:"stream"`
	}
	raw, _ := io.ReadAll(r.Body)
	_ = json.Unmarshal(raw, &req)
	g.mu.Lock()
	g.calls = append(g.calls, host+" "+req.Model+" "+strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "))
	id := fmt.Sprintf("resp_%s_%d", host, len(g.calls))
	down := g.down == host
	g.mu.Unlock()
	if down {
		w.WriteHeader(http.StatusServiceUnavailable)
		fmt.Fprint(w, `{"error":{"message":"down"}}`)
		return
	}
	answer := fmt.Sprintf(`{"id":%q,"object":"response","status":"completed","model":%q,"output":[{"id":"msg_1","type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"ok","annotations":[]}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`, id, req.Model)
	if req.Stream {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", answer)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprint(w, answer)
}

var continuedID = regexp.MustCompile(`resp_[ab]_\d+`)

// ask sends one turn, continuing previous when it is not empty, and returns the
// status, the ID of the answer and its body.
func (g *continuedGateway) ask(t *testing.T, key, model, previous, fields string, stream bool) (int, string, string) {
	t.Helper()
	if previous != "" {
		fields += fmt.Sprintf(`"previous_response_id":%q,`, previous)
	}
	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(fmt.Sprintf(`{%s"model":%q,"stream":%t,"input":"hi"}`, fields, model, stream)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	return w.Code, continuedID.FindString(w.Body.String()), w.Body.String()
}

// Every turn of a conversation goes to the provider that made the response it
// continues, under the model name of the first turn.
func TestAContinuedResponseKeepsItsProviderAndModel(t *testing.T) {
	own := func(host string, models ...string) func(*config.Config, *tenant.OrgConfig) {
		return func(_ *config.Config, org *tenant.OrgConfig) {
			org.Providers[host] = &tenant.ProviderConfig{Enabled: true, APIKey: "own-" + host, Models: models}
		}
	}
	targets := func(failover bool, list ...config.RoutingTargetConfig) func(*config.Config, *tenant.OrgConfig) {
		return func(cfg *config.Config, _ *tenant.OrgConfig) {
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"team-model": list}
			cfg.Routing.Failover = config.FailoverConfig{Enabled: failover, MaxAttempts: 2}
		}
	}
	toA := config.RoutingTargetConfig{Provider: "a", Weight: 1, ModelOverride: "model-of-a"}
	toB := config.RoutingTargetConfig{Provider: "b", Weight: 1, ModelOverride: "model-of-b"}
	for _, tc := range []struct {
		name               string
		change             func(*config.Config, *tenant.OrgConfig)
		key, model, fields string
		want               []string // the call of each turn is one of them, for all turns the same
	}{
		{name: "own provider in front of the model", change: own("a", "gpt-4o-mini"), key: continuedOrgKey, model: "a/gpt-4o-mini", want: []string{"a gpt-4o-mini own-a"}},
		{name: "own provider in front of an id with a slash", change: own("a", "vendor/large"), key: continuedOrgKey, model: "a/vendor/large", want: []string{"a vendor/large own-a"}},
		{name: "own provider, the registered name", change: own("a", "vendor/large"), key: continuedOrgKey, model: "vendor/large", want: []string{"a vendor/large own-a"}},
		{name: "one target with a model_override", change: targets(false, toA), key: continuedAnyKey, model: "team-model", want: []string{"a model-of-a gateway-a"}},
		{name: "two targets with a model_override each", change: targets(false, toA, toB), key: continuedAnyKey, model: "team-model", want: []string{"a model-of-a gateway-a", "b model-of-b gateway-b"}},
		{name: "two targets and a failover", change: targets(true, toA, toB), key: continuedAnyKey, model: "team-model", want: []string{"a model-of-a gateway-a", "b model-of-b gateway-b"}},
		{name: "two targets without a model_override", change: targets(false, config.RoutingTargetConfig{Provider: "a", Weight: 1}, config.RoutingTargetConfig{Provider: "b", Weight: 1}),
			key: continuedAnyKey, model: "team-model", want: []string{"a team-model gateway-a", "b team-model gateway-b"}},
		{name: "a conditional route with a model_override", change: func(cfg *config.Config, _ *tenant.OrgConfig) {
			cfg.Routing.ConditionalRoutes = []config.ConditionalRouteConfig{{Name: "alice", Condition: config.ConditionConfig{Field: "user", Op: "$eq", Value: "alice"},
				Action: config.RouteActionConfig{Provider: "b", ModelOverride: "model-of-b"}}}
		}, key: continuedAnyKey, model: "m", fields: `"user":"alice",`, want: []string{"b model-of-b gateway-b"}},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", tc.name, stream), func(t *testing.T) {
				g := newContinuedGateway(t, tc.change)
				status, first, body := g.ask(t, tc.key, tc.model, "", tc.fields, stream)
				if status != http.StatusOK || !slices.Contains(tc.want, g.calls[0]) {
					t.Fatalf("first turn: %d after %q, want one of %q: %s", status, g.calls, tc.want, body)
				}
				// Load balancing would send one of the next two turns to the other target.
				for turn := 2; turn <= 3; turn++ {
					if status, _, body := g.ask(t, tc.key, tc.model, first, tc.fields, stream); status != http.StatusOK {
						t.Errorf("turn %d: %d %s", turn, status, body)
					}
				}
				if len(g.calls) != 3 || g.calls[1] != g.calls[0] || g.calls[2] != g.calls[0] {
					t.Errorf("calls %q, want three times the first", g.calls)
				}
			})
		}
	}
}

// While the provider that made a response fails, a request that continues it gets the
// failure: no other target has that response. A first request goes to the next target.
func TestAContinuedResponseIsNotFailedOver(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			g := newContinuedGateway(t, func(cfg *config.Config, _ *tenant.OrgConfig) {
				cfg.Routing.DefaultStrategy = "round-robin"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"team-model": {
					{Provider: "a", Weight: 1, ModelOverride: "model-of-a"}, {Provider: "b", Weight: 1, ModelOverride: "model-of-b"}}}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{http.StatusServiceUnavailable}}
			})
			status, first, body := g.ask(t, continuedAnyKey, "team-model", "", "", stream)
			if status != http.StatusOK {
				t.Fatalf("first turn: %d %s", status, body)
			}
			made := g.calls[0]
			g.mu.Lock()
			g.down = made[:1]
			g.mu.Unlock()
			// Load balancing alone would send one of the two to the other target.
			for turn := 2; turn <= 3; turn++ {
				if status, _, body := g.ask(t, continuedAnyKey, "team-model", first, "", stream); status != http.StatusBadGateway || !strings.Contains(body, "provider_503") {
					t.Errorf("turn %d: %d, want the provider's failure: %s", turn, status, body)
				}
			}
			for _, call := range g.calls {
				if call != made {
					t.Errorf("calls %q, want only %q", g.calls, made)
					break
				}
			}
			for range 2 {
				if status, _, body := g.ask(t, continuedAnyKey, "team-model", "", "", stream); status != http.StatusOK {
					t.Errorf("a first request: %d, want the other target's answer: %s", status, body)
				}
			}
		})
	}
}

// A continued response widens nothing: the key's models, the providers it may use
// and the provider that made the response all still hold.
func TestAContinuedResponseIsRefusedWhereANewOneIs(t *testing.T) {
	ownAAndB := func(cfg *config.Config, org *tenant.OrgConfig) {
		org.Providers["a"] = &tenant.ProviderConfig{Enabled: true, APIKey: "own-a", Models: []string{"m"}}
		org.Providers["b"] = &tenant.ProviderConfig{Enabled: true, APIKey: "own-b", Models: []string{"other"}}
	}
	for _, tc := range []struct {
		name                string
		change              func(*config.Config, *tenant.OrgConfig)
		firstKey, firstName string
		between             func(*continuedGateway)
		key, model          string
		status              int // 0 for any refusal
	}{
		{name: "a routed model outside the key's list", change: func(cfg *config.Config, _ *tenant.OrgConfig) {
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"team-model": {{Provider: "a", Weight: 1, ModelOverride: "model-of-a"}}}
		}, firstKey: continuedAnyKey, firstName: "team-model", key: continuedModelsKey, model: "team-model", status: http.StatusForbidden},
		{name: "own provider that was removed", change: ownAAndB, firstKey: continuedOrgKey, firstName: "m", between: func(g *continuedGateway) {
			g.tenants.Set(continuedOrg, &tenant.OrgConfig{})
		}, key: continuedOrgKey, model: "m"},
		{name: "a model of another provider", change: ownAAndB, firstKey: continuedOrgKey, firstName: "m", key: continuedOrgKey, model: "other", status: http.StatusNotFound},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", tc.name, stream), func(t *testing.T) {
				g := newContinuedGateway(t, tc.change)
				status, first, body := g.ask(t, tc.firstKey, tc.firstName, "", "", stream)
				if status != http.StatusOK {
					t.Fatalf("first turn: %d %s", status, body)
				}
				if tc.between != nil {
					tc.between(g)
				}
				status, _, body = g.ask(t, tc.key, tc.model, first, "", stream)
				if status < 400 || (tc.status != 0 && status != tc.status) {
					t.Errorf("continued: %d, want the refusal %d: %s", status, tc.status, body)
				}
				if len(g.calls) != 1 {
					t.Errorf("calls %q, want only that of the first turn", g.calls)
				}
			})
		}
	}
}

// A response that was recorded without the ID of its provider is continued where
// routing sends the request, when that provider made it.
func TestAContinuedResponseWithoutARecordedProvider(t *testing.T) {
	g := newContinuedGateway(t, func(_ *config.Config, org *tenant.OrgConfig) {
		org.Providers["a"] = &tenant.ProviderConfig{Enabled: true, APIKey: "own-a", Models: []string{"m"}}
	})
	h := g.srv.handlers
	p, err := h.orgProviderOverride(continuedOrg, g.tenants.Get(continuedOrg), "a")
	if err != nil {
		t.Fatal(err)
	}
	binding := p.(providers.ResponsesBindingProvider).ResponsesBinding(t.Context())
	if _, err := h.responsesStore.PutWithRefreshErr("resp_a_9", continuedOrg, binding, "", []byte(`{"id":"resp_a_9"}`), nil); err != nil {
		t.Fatal(err)
	}
	if status, _, body := g.ask(t, continuedOrgKey, "a/m", "resp_a_9", "", false); status != http.StatusOK || !slices.Equal(g.calls, []string{"a m own-a"}) {
		t.Errorf("%d after %q: %s", status, g.calls, body)
	}
}
