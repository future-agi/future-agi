package server

// A request the gateway refuses while choosing its provider counts in the
// organization's alert rules, as a refusal inside the pipeline does: one
// request and one failed request, with the status class of its answer. A
// request whose key does not authenticate counts for no organization.

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	alertplugin "github.com/futureagi/agentcc-gateway/internal/plugins/alerting"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	rraOrg   = "org-route-refusal-alert"
	rraModel = "no-such-model"
)

// rraFired is the part of an alert webhook the tests read.
type rraFired struct {
	Rule  string  `json:"alert"`
	Value float64 `json:"value"`
}

// rraGateway is a gateway with the auth and alerting plugins whose org has the
// given rules, all sent to one webhook. alerts waits for the alerts that are
// being sent and returns the value of each, by rule.
func rraGateway(t *testing.T, rules ...*tenant.AlertRuleConfig) (srv *Server, alerts func() map[string]float64) {
	t.Helper()
	fired := make(chan rraFired, 16)
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var got rraFired
		if err := json.NewDecoder(r.Body).Decode(&got); err != nil {
			t.Errorf("reading the alert: %v", err)
		}
		fired <- got
	}))
	t.Cleanup(hook.Close)
	up := newPLUpstream(t)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "rra", Key: rrlKey, Owner: "t", KeyType: "byok", Metadata: map[string]string{"org_id": rraOrg}},
	}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "operator-openai-key", APIFormat: "openai", Models: []string{"m-chat"}, AutoDiscover: &off}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })

	for _, rule := range rules {
		rule.Condition, rule.Window, rule.Channels = ">=", "5m", []string{"hook"}
	}
	tenants := tenant.NewStore()
	tenants.Set(rraOrg, &tenant.OrgConfig{Alerting: &tenant.AlertingConfig{
		Enabled:  true,
		Rules:    rules,
		Channels: []*tenant.AlertChannelConfig{{Name: "hook", Type: "webhook", URL: hook.URL}},
	}})
	dialer, err := egress.New(egress.Options{PrivateAllow: []string{"127.0.0.0/8"}})
	if err != nil {
		t.Fatal(err)
	}
	keyStore := auth.NewKeyStore(cfg.Auth)
	alertPlugin := alertplugin.New(nil, false, tenants, dialer)
	engine := pipeline.NewEngine(authplugin.New(keyStore, true), alertPlugin)
	srv = New(cfg, "", registry, engine, keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, func() map[string]float64 {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if unsent := alertPlugin.Close(ctx); unsent != 0 {
			t.Fatalf("%d alerts were not sent in time", unsent)
		}
		got := map[string]float64{}
		for {
			select {
			case a := <-fired:
				got[a.Rule] = a.Value
			default:
				return got
			}
		}
	}
}

func TestRouteRefusalCountsInAlertRules(t *testing.T) {
	for _, req := range []rrlRequest{
		rrlJSON("chat", "/v1/chat/completions", `{"model":"`+rraModel+`","messages":[{"role":"user","content":"hi"}]}`),
		rrlJSON("embeddings", "/v1/embeddings", `{"model":"`+rraModel+`","input":"hi"}`),
		rrlJSON("responses", "/v1/responses", `{"model":"`+rraModel+`","input":"hi"}`),
		rrlJSON("messages", "/v1/messages", `{"model":"`+rraModel+`","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`),
	} {
		t.Run(req.name, func(t *testing.T) {
			srv, alerts := rraGateway(t,
				&tenant.AlertRuleConfig{Name: "errors", Metric: "error_count", Threshold: 2},
				&tenant.AlertRuleConfig{Name: "requests", Metric: "request_count", Threshold: 2},
				&tenant.AlertRuleConfig{Name: "errors 4xx", Metric: "error_count", Threshold: 2, Filters: &tenant.AlertRuleFilter{StatusClasses: []string{"4xx"}}},
				&tenant.AlertRuleConfig{Name: "errors 5xx", Metric: "error_count", Threshold: 1, Filters: &tenant.AlertRuleFilter{StatusClasses: []string{"5xx", "provider"}}},
			)
			for range 2 {
				if w := rrlDo(srv, req, rrlKey, ""); w.Code != http.StatusNotFound {
					t.Fatalf("-> %d %s, want 404 for an unknown model", w.Code, w.Body.String())
				}
			}
			got := alerts()
			for _, rule := range []string{"errors", "requests", "errors 4xx"} {
				if got[rule] != 2 {
					t.Errorf("rule %q fired with %v, want 2 (0 means it did not fire)", rule, got[rule])
				}
			}
			if _, ok := got["errors 5xx"]; ok {
				t.Error("a rule on 5xx and provider errors counted a 404 of the gateway")
			}
		})
	}
}

func TestRouteRefusalOfAnUnknownKeyCountsInNoAlertRule(t *testing.T) {
	srv, alerts := rraGateway(t,
		&tenant.AlertRuleConfig{Name: "requests", Metric: "request_count", Threshold: 1})
	req := rrlJSON("chat", "/v1/chat/completions", `{"model":"`+rraModel+`","messages":[{"role":"user","content":"hi"}]}`)
	if w := rrlDo(srv, req, rrlBadKey, ""); w.Code != http.StatusUnauthorized {
		t.Fatalf("-> %d %s, want 401", w.Code, w.Body.String())
	}
	if got := alerts(); len(got) != 0 {
		t.Errorf("alerts = %v, want none for a key that does not authenticate", got)
	}
}
