package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// goneThenServed adds to org-m two providers whose hosts do not resolve, and a
// fallback from their models to a model of the org's other provider: from
// gone-mini at once, and from gone-long over the second one.
func goneThenServed(g *managedTestGateway) {
	cfg := *g.tenants.Get("org-m")
	cfg.Providers = map[string]*tenant.ProviderConfig{
		"gone":     {Enabled: true, APIKey: "k", BaseURL: "https://no-such-host.invalid/v1", APIFormat: "openai", Models: []string{"gone-mini", "gone-long"}},
		"lost":     {Enabled: true, APIKey: "k", BaseURL: "https://another-host.invalid/v1", APIFormat: "openai", Models: []string{"lost-mini"}},
		"operator": {Enabled: true, APIKey: "synthetic-org-key", APIFormat: "openai", Models: []string{"gpt-4o"}},
	}
	routing := tenant.RoutingConfig{}
	if cfg.Routing != nil {
		routing = *cfg.Routing
	}
	routing.FallbackEnabled = true
	routing.ModelFallbacks = map[string][]string{"gone-mini": {"gpt-4o"}, "gone-long": {"lost-mini", "gpt-4o"}}
	cfg.Routing = &routing
	g.tenants.Set("org-m", &cfg)
}

// waitPlugin holds a request for the time it is set to, before it is sent.
type waitPlugin struct{ wait atomic.Int64 }

func (*waitPlugin) Name() string  { return "wait" }
func (*waitPlugin) Priority() int { return 600 }
func (p *waitPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	time.Sleep(time.Duration(p.wait.Load()))
	return pipeline.ResultContinue()
}
func (*waitPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// send posts body to path of the gateway with org-m's key.
func (g *managedTestGateway) send(path, body string, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// A provider that could not be set up was never called, so the answer of the
// fallback says the same charge as an answer asked for directly.
func TestFallbackFromAProviderThatCouldNotBeSetUpChargesTheSame(t *testing.T) {
	capture, slow := &attemptsCapture{}, &waitPlugin{}
	g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{extraPlugins: []pipeline.Plugin{capture, slow}})
	goneThenServed(g)

	const chat, messages = "/v1/chat/completions", "/v1/messages"
	ask := `,"max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`
	for _, tc := range []struct{ name, path, direct, saved string }{
		{"the org's chain", chat, `{"model":"gpt-4o"` + ask, `{"model":"gone-mini"` + ask},
		{"such a provider behind a model that nobody serves", chat, `{"model":"gpt-4o"` + ask, `{"model":"nobody-has-it","models":["lost-mini","gpt-4o"]` + ask},
		{"a chain with another such provider", chat, `{"model":"gpt-4o"` + ask, `{"model":"gone-long"` + ask},
		{"the caller's models[]", chat, `{"model":"gpt-4o"` + ask, `{"model":"gone-mini","models":["gpt-4o"]` + ask},
		{"messages", messages, `{"model":"gpt-4o"` + ask, `{"model":"gone-mini"` + ask},
	} {
		t.Run(tc.name, func(t *testing.T) {
			charged := func(body string) map[string]string {
				t.Helper()
				w := g.send(tc.path, body, nil)
				if w.Code != http.StatusOK {
					t.Fatalf("%s: %d %s", body, w.Code, w.Body)
				}
				got := map[string]string{}
				for _, name := range []string{"x-agentcc-charge", "x-agentcc-charge-known", "x-agentcc-charge-billable", "x-agentcc-cost"} {
					got[name] = w.Header().Get(name)
				}
				return got
			}
			want, got := charged(tc.direct), charged(tc.saved)
			attempts, _, _, _ := capture.last()
			last := len(attempts) - 1
			if want := map[bool]int{false: 2, true: 3}[strings.Contains(tc.saved, "gone-long")]; last != want-1 || attempts[0].Outcome != models.OutcomeError || !attempts[0].NotSent || attempts[last].Outcome != models.OutcomeSuccess {
				t.Fatalf("attempts %+v; want the failed providers and the fallback", attempts)
			}
			if want["x-agentcc-charge"] == "" || want["x-agentcc-charge-known"] != "true" {
				t.Fatalf("a direct answer says %v; want a known charge", want)
			}
			for name := range want {
				if got[name] != want[name] {
					t.Errorf("%s = %q, want %q as for a direct answer", name, got[name], want[name])
				}
			}
		})
	}

	// A deadline that passes before the fallback is sent: nothing was called.
	t.Run("nothing sent", func(t *testing.T) {
		calls := g.operator.calls()
		slow.wait.Store(int64(500 * time.Millisecond))
		defer slow.wait.Store(0)
		w := g.send(chat, `{"model":"gone-mini"`+ask, map[string]string{"x-agentcc-deadline-ms": "400"})
		if w.Code == http.StatusOK || g.operator.calls() != calls {
			t.Fatalf("answered %d, %d calls more; want none after the deadline", w.Code, g.operator.calls()-calls)
		}
		if known, charge := w.Header().Get("x-agentcc-charge-known"), w.Header().Get("x-agentcc-charge"); known != "true" || charge != "0.000000" {
			t.Errorf("charge %q known %q, want a known zero", charge, known)
		}
		attempts, _, _, _ := capture.last()
		if len(attempts) != 2 || attempts[0].Provider != "gone" || attempts[1].Kind != models.AttemptModelFallback || attempts[1].Outcome != models.OutcomeSkipped {
			t.Errorf("attempts %+v; want the failed provider and the fallback that was not sent", attempts)
		}
	})

	t.Run("batch", func(t *testing.T) {
		handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			r.Header.Set("Authorization", "Bearer "+managedOrgKey)
			g.srv.httpServer.Handler.ServeHTTP(w, r)
		})
		want, _ := runChargeBatchOn(t, handler, "gpt-4o")
		got, data := runChargeBatchOn(t, handler, "gone-mini")
		if want.Summary.Cost == nil || !want.Summary.Known {
			t.Fatalf("a batch asked for directly has no cost: %+v", want)
		}
		if got.Summary.Cost == nil || *got.Summary.Cost != *want.Summary.Cost || !got.Summary.Known || got.Summary.Unpriced != 0 || !got.Results[0].Known {
			t.Errorf("batch %s; want the cost %v, known", data, *want.Summary.Cost)
		}
	})
}

// A strict cap refuses everything while it does not know what a call cost. A
// provider that was never called costs nothing, so the caps book what the
// fallback cost and admit the next request.
func TestStrictCapsBookAFallbackFromAProviderThatCouldNotBeSetUp(t *testing.T) {
	g, client, prefix := capComposedGateway(t)
	limit := 1.0
	cfg := g.tenants.Get("org-m")
	cfg.Routing.Agents.MaxRunUSD = &limit
	goneThenServed(g)
	state := prefix + "bhold:{org-m}:" + time.Now().UTC().Format("2006-01-02") + ":state"
	field := func(name string) int64 {
		n, _ := strconv.ParseInt(client.Redis().HGet(context.Background(), state, name+":agent:worker").Val(), 10, 64)
		return n
	}
	spent, runLeft := int64(0), limit
	for i, model := range []string{"gone-mini", "gone-long", "gpt-4o"} {
		w := g.send("/v1/chat/completions", chatBody(model), map[string]string{"x-agentcc-run-id": "run-1"})
		if w.Code != http.StatusOK {
			t.Fatalf("request %d to %s: %d %s", i+1, model, w.Code, w.Body)
		}
		now := field("spent")
		if now <= spent || field("held") != 0 || field("uncertain") != 0 {
			t.Errorf("after request %d: spent %d (before %d), held %d, uncertain %d; want its cost booked and nothing held", i+1, now, spent, field("held"), field("uncertain"))
		}
		left, err := strconv.ParseFloat(w.Header().Get("x-agentcc-budget-remaining-usd"), 64)
		if err != nil || left >= runLeft {
			t.Errorf("after request %d the run has %q left, before it %v; want its cost booked", i+1, w.Header().Get("x-agentcc-budget-remaining-usd"), runLeft)
		}
		spent, runLeft = now, left
	}
	if g.operator.calls() != 3 {
		t.Errorf("%d calls served, want 3", g.operator.calls())
	}
}
