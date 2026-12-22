package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The provider failover serves groupsModel from routing targets that each send
// another model. The key's access group holds groupsModel and every
// "granted-*" model, never a "denied-*" one.
const (
	groupsModel    = "team-model"
	groupsKey      = "fixture-team-key"
	groupsOpenKey  = "fixture-open-key"
	groupsListKey  = "fixture-list-key" // no groups; a model list of groupsModel
	groupsJudgedBy = "judged"
)

// failoverHost is one provider's upstream. It records the credential of every
// model call and answers with status, or in the shape of the route called.
type failoverHost struct {
	*httptest.Server
	status int
	mu     sync.Mutex
	auths  []string
}

func startFailoverHost(t *testing.T, status int) *failoverHost {
	t.Helper()
	u := &failoverHost{status: status}
	u.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprint(w, `{"object":"list","data":[]}`)
			return
		}
		var body struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		u.mu.Lock()
		u.auths = append(u.auths, r.Header.Get("Authorization"))
		u.mu.Unlock()
		switch {
		case u.status != http.StatusOK:
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(u.status)
			fmt.Fprint(w, `{"error":{"message":"fixture upstream failure","type":"server_error"}}`)
		case body.Stream && r.URL.Path == "/v1/responses":
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"completed\",\"model\":%q,\"output\":[],\"usage\":{\"input_tokens\":1000,\"output_tokens\":1000,\"total_tokens\":2000}}}\n\n", body.Model)
		default:
			okAnswer(w, r.URL.Path, body.Model, body.Stream)
		}
	}))
	t.Cleanup(u.Close)
	return u
}

func (u *failoverHost) calls() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]string(nil), u.auths...)
}

// attemptsProbe keeps the attempts the request log reads.
type attemptsProbe struct {
	mu       sync.Mutex
	attempts []string // "<provider> <outcome> <reason>"
}

func (p *attemptsProbe) Name() string      { return "attempts-probe" }
func (p *attemptsProbe) Priority() int     { return 900 }
func (p *attemptsProbe) PostPriority() int { return 900 }
func (p *attemptsProbe) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *attemptsProbe) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.attempts = nil
	for _, a := range rc.AttemptsSnapshot() {
		p.attempts = append(p.attempts, strings.TrimSpace(fmt.Sprintf("%s %s %s", a.Provider, a.Outcome, a.Reason)))
	}
	return pipeline.ResultContinue()
}

func (p *attemptsProbe) seen() []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]string(nil), p.attempts...)
}

type groupsTarget struct {
	provider string // also the model it is sent, as "<provider>-model"
	status   int
}

type groupsSetup struct {
	targets     []groupsTarget // tried in this order
	maxAttempts int
	// judged routes the request to a provider outside the targets, which the
	// key may use: the failover's own first pick is then one that resolution
	// never judged.
	judged bool
	// fallback adds a provider that serves "granted-fb-model", which the
	// request's own models[] can name.
	fallback bool
}

type groupsGateway struct {
	srv   *Server
	hosts map[string]*failoverHost
	probe *attemptsProbe
}

func newGroupsGateway(t *testing.T, s groupsSetup) *groupsGateway {
	t.Helper()
	g := &groupsGateway{hosts: map[string]*failoverHost{}, probe: &attemptsProbe{}}
	off := false
	cfg := config.DefaultConfig()
	add := func(id string, status int, model string) {
		g.hosts[id] = startFailoverHost(t, status)
		cfg.Providers[id] = config.ProviderConfig{APIFormat: "openai", BaseURL: g.hosts[id].URL, APIKey: "fixture-" + id, Models: []string{model}, AutoDiscover: &off, Local: &off}
	}
	var targets []config.RoutingTargetConfig
	var order []string
	for _, target := range s.targets {
		add(target.provider, target.status, target.provider+"-model")
		targets = append(targets, config.RoutingTargetConfig{Provider: target.provider, ModelOverride: target.provider + "-model"})
		order = append(order, target.provider)
	}
	if s.judged {
		add(groupsJudgedBy, http.StatusOK, groupsModel)
		cfg.Routing.ConditionalRoutes = []config.ConditionalRouteConfig{{
			Name:      "judged-route",
			Condition: config.ConditionConfig{Field: "model", Op: "$eq", Value: groupsModel},
			Action:    config.RouteActionConfig{Provider: groupsJudgedBy},
		}}
	}
	if s.fallback {
		add("granted-fb", http.StatusOK, "granted-fb-model")
	}
	cfg.Routing.DefaultStrategy = "least-latency"
	cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{groupsModel: targets}
	cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: s.maxAttempts}
	cfg.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: false}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"team": {Models: []string{groupsModel, "granted-*"}},
		"open": {Models: []string{groupsModel, "granted-*", "denied-*"}},
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "team", Key: groupsKey, Owner: "fixture", KeyType: "internal", Metadata: map[string]string{"access_groups": "team"}},
		{Name: "open", Key: groupsOpenKey, Owner: "fixture", KeyType: "internal", Metadata: map[string]string{"access_groups": "open"}},
		{Name: "list", Key: groupsListKey, Owner: "fixture", KeyType: "internal", Models: []string{groupsModel}},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	keyStore := auth.NewKeyStore(cfg.Auth)
	g.srv = New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true), g.probe), keyStore, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, g.srv)
	g.srv.ready.Store(true)
	seedLatencies(g.srv, order)
	return g
}

// seedLatencies makes least-latency routing take order as listed: each seed is
// far enough above the one before that no sample of the run reorders them.
func seedLatencies(s *Server, order []string) {
	seed := time.Hour
	for _, id := range order {
		s.handlers.registry.Router().RecordLatency(id, seed)
		seed *= 1000
	}
}

// failoverRoutes are the routes that use the gateway's provider failover.
var failoverRoutes = []struct{ name, path, body string }{
	{"chat", "/v1/chat/completions", `{"model":%q,"stream":%t,"messages":[{"role":"user","content":"hi"}]}`},
	{"responses", "/v1/responses", `{"model":%q,"stream":%t,"input":"hi"}`},
}

func eachFailoverRoute(t *testing.T, run func(t *testing.T, route string, post func(s *Server, key string) *httptest.ResponseRecorder)) {
	for _, route := range failoverRoutes {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", route.name, stream), func(t *testing.T) {
				run(t, route.name, func(s *Server, key string) *httptest.ResponseRecorder {
					r := httptest.NewRequest(http.MethodPost, route.path, strings.NewReader(fmt.Sprintf(route.body, groupsModel, stream)))
					r.Header.Set("Content-Type", "application/json")
					r.Header.Set("Authorization", "Bearer "+key)
					w := httptest.NewRecorder()
					s.httpServer.Handler.ServeHTTP(w, r)
					return w
				})
			})
		}
	}
}

// failoverAnswer is "<status> <code> <message>" of an error, or "<status>".
func failoverAnswer(w *httptest.ResponseRecorder) string {
	var e struct {
		Error struct{ Code, Message string } `json:"error"`
	}
	if w.Code == http.StatusOK || json.Unmarshal(w.Body.Bytes(), &e) != nil {
		return fmt.Sprint(w.Code)
	}
	return fmt.Sprintf("%d %s %s", w.Code, e.Error.Code, e.Error.Message)
}

// A failover target whose model the key's access groups do not hold is never
// called, uses no attempt, and gives way to a later target they do hold. When
// they hold none, the caller is told that the key is the reason. Chat records
// a refused target as a skipped attempt.
func TestFailoverTargetsAreHeldToTheKeysAccessGroups(t *testing.T) {
	const ok, down = http.StatusOK, http.StatusServiceUnavailable
	for _, tc := range []struct {
		name    string
		key     string
		setup   groupsSetup
		served  string // the provider that answers; "" for none
		answer  string // the error when none does
		refused []string
	}{
		{"refused_after_a_failure", groupsKey,
			groupsSetup{targets: []groupsTarget{{"granted-a", down}, {"denied-b", ok}}, maxAttempts: 2},
			"", `502 provider_503 Provider "granted-a" returned HTTP 503: fixture upstream failure`, []string{"denied-b"}},
		{"later_target_after_a_failure", groupsKey,
			groupsSetup{targets: []groupsTarget{{"granted-a", down}, {"denied-b", ok}, {"granted-c", ok}}, maxAttempts: 2},
			"granted-c", "", []string{"denied-b"}},
		{"later_target_after_two_refused_picks", groupsKey,
			groupsSetup{targets: []groupsTarget{{"denied-a", ok}, {"denied-b", ok}, {"granted-c", ok}}, maxAttempts: 2, judged: true},
			"granted-c", "", []string{"denied-a", "denied-b"}},
		{"every_target_refused", groupsKey,
			groupsSetup{targets: []groupsTarget{{"denied-a", ok}, {"denied-b", ok}}, maxAttempts: 2, judged: true},
			"", `403 permission_denied Model "team-model" is routed to a model that is not available for this API key.`, []string{"denied-a", "denied-b"}},
		{"every_target_refused_by_the_model_list", groupsListKey,
			groupsSetup{targets: []groupsTarget{{"denied-a", ok}, {"denied-b", ok}}, maxAttempts: 2, judged: true},
			"", `403 model_not_permitted API key does not have access to model: team-model (it is routed to a model the key may not use)`, []string{"denied-a", "denied-b"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			eachFailoverRoute(t, func(t *testing.T, route string, post func(*Server, string) *httptest.ResponseRecorder) {
				g := newGroupsGateway(t, tc.setup)
				w := post(g.srv, tc.key)
				for _, id := range tc.refused {
					if n := len(g.hosts[id].calls()); n != 0 {
						t.Errorf("%s, whose model the key may not use, got %d calls", id, n)
					}
				}
				if tc.served != "" {
					if w.Code != http.StatusOK || w.Header().Get("x-agentcc-provider") != tc.served || len(g.hosts[tc.served].calls()) != 1 {
						t.Errorf("answer %s by %q, want 200 by %q", failoverAnswer(w), w.Header().Get("x-agentcc-provider"), tc.served)
					}
				} else if got := failoverAnswer(w); got != tc.answer {
					t.Errorf("answer %s, want %s", got, tc.answer)
				}
				if route != "chat" {
					return
				}
				var skipped []string
				for _, a := range g.probe.seen() {
					if id, ok := strings.CutSuffix(a, " skipped policy"); ok {
						skipped = append(skipped, id)
					}
				}
				if !slices.Equal(skipped, tc.refused) {
					t.Errorf("attempts %q, want %q skipped by policy", g.probe.seen(), tc.refused)
				}
			})
		})
	}
}

// The same targets serve a key whose access group holds their models.
func TestFailoverReachesATargetTheAccessGroupsHold(t *testing.T) {
	eachFailoverRoute(t, func(t *testing.T, route string, post func(*Server, string) *httptest.ResponseRecorder) {
		g := newGroupsGateway(t, groupsSetup{targets: []groupsTarget{{"granted-a", http.StatusServiceUnavailable}, {"denied-b", http.StatusOK}}, maxAttempts: 2})
		w := post(g.srv, groupsOpenKey)
		if w.Code != http.StatusOK || w.Header().Get("x-agentcc-provider") != "denied-b" || len(g.hosts["denied-b"].calls()) != 1 {
			t.Errorf("answer %s by %q, want 200 by the second target", failoverAnswer(w), w.Header().Get("x-agentcc-provider"))
		}
	})
}

// When the key may use no target, a chat request moves on to its own models[],
// with and without streaming.
func TestChatFallsBackWhenTheKeyMayUseNoTarget(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			g := newGroupsGateway(t, groupsSetup{targets: []groupsTarget{{"denied-a", http.StatusOK}, {"denied-b", http.StatusOK}}, maxAttempts: 2, judged: true, fallback: true})
			r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(fmt.Sprintf(
				`{"model":%q,"models":["granted-fb-model"],"stream":%t,"messages":[{"role":"user","content":"hi"}]}`, groupsModel, stream)))
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer "+groupsKey)
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, r)
			if w.Code != http.StatusOK || w.Header().Get("x-agentcc-provider") != "granted-fb" {
				t.Errorf("answer %s by %q, want 200 by the fallback model's provider", failoverAnswer(w), w.Header().Get("x-agentcc-provider"))
			}
			if a, b := len(g.hosts["denied-a"].calls()), len(g.hosts["denied-b"].calls()); a+b != 0 {
				t.Errorf("the refused targets got %d and %d calls", a, b)
			}
		})
	}
}

// A Responses failover never changes who pays: it does not move a request
// from the org's own key to Future AGI credits, and one that lists the credits
// provider first is served on the org's own key without a hold or a charge.
// The org's own key on the second provider shows that the failover runs.
func TestResponsesFailoverKeepsWhoPays(t *testing.T) {
	const model, ownKey, ownSecondKey = "shared-model", "Bearer org-own-key", "Bearer org-second-key"
	for _, tc := range []struct {
		name      string
		order     []string
		ownStatus int
		second    bool // the org holds its own key for openrouter too
		want      string
		wantAuths map[string][]string
	}{
		{"own_key_fails", []string{"operator", "openrouter"}, http.StatusServiceUnavailable, false,
			`502 provider_503 Provider "operator" returned HTTP 503: fixture upstream failure`, map[string][]string{"operator": {ownKey}}},
		{"credits_listed_first", []string{"openrouter", "operator"}, http.StatusOK, false,
			"200", map[string][]string{"operator": {ownKey}}},
		{"own_key_on_both", []string{"operator", "openrouter"}, http.StatusServiceUnavailable, true,
			"200", map[string][]string{"operator": {ownKey}, "openrouter": {ownSecondKey}}},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", tc.name, stream), func(t *testing.T) {
				hosts := map[string]*failoverHost{"operator": startFailoverHost(t, tc.ownStatus), "openrouter": startFailoverHost(t, http.StatusOK)}
				org := managedOptIn()
				// The org maps the model to its own provider, which does not
				// list it: that route has provider failover on Responses.
				org.ModelMap = map[string]string{model: "operator"}
				own := []string{"other-a", "other-b"}
				org.Providers = map[string]*tenant.ProviderConfig{
					"operator": {APIKey: "org-own-key", APIFormat: "openai", Models: own, Enabled: true},
				}
				if tc.second {
					org.Providers["openrouter"] = &tenant.ProviderConfig{APIKey: "org-second-key", APIFormat: "openai", Models: own, Enabled: true}
				}
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{authPlugin: true, configure: func(cfg *config.Config) {
					var targets []config.RoutingTargetConfig
					for _, id := range tc.order {
						p := cfg.Providers[id]
						p.BaseURL = hosts[id].URL
						cfg.Providers[id] = p
						targets = append(targets, config.RoutingTargetConfig{Provider: id})
					}
					cfg.Routing.DefaultStrategy = "least-latency"
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{model: targets}
					cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
				}})
				seedLatencies(g.srv, tc.order)
				g.grant(t, "org-m", 10_000_000)
				before := g.account(t, "org-m")

				r := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(fmt.Sprintf(`{"model":%q,"stream":%t,"input":"hi"}`, model, stream)))
				r.Header.Set("Content-Type", "application/json")
				r.Header.Set("Authorization", "Bearer "+managedOrgKey)
				w := httptest.NewRecorder()
				g.srv.httpServer.Handler.ServeHTTP(w, r)

				if got := failoverAnswer(w); got != tc.want {
					t.Errorf("answer %s, want %s", got, tc.want)
				}
				for id, host := range hosts {
					if got := host.calls(); !slices.Equal(got, tc.wantAuths[id]) {
						t.Errorf("%s was called with %q, want %q", id, got, tc.wantAuths[id])
					}
				}
				if after := g.account(t, "org-m"); after != before {
					t.Errorf("the org's credits changed from %+v to %+v", before, after)
				}
				if got := g.outbox("org-m"); len(got) != 0 {
					t.Errorf("credits settlement records %v, want none", got)
				}
			})
		}
	}
}
