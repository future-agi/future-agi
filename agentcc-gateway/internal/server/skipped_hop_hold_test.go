package server

import (
	"context"
	"net/http"
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
)

// A fallback on credits takes its hold before its provider's circuit and rate limit
// are asked. When one of them refuses it, it is never sent, and the next fallback
// finds the balance that it would find without it. A fallback that was sent keeps its
// hold.
func TestFallbackRefusedByItsProviderGivesItsHoldBack(t *testing.T) {
	const (
		primary = "anthropic/claude-sonnet-5.5"
		refused = "direct/card-model"
		next    = "openai/gpt-6-sol"
	)
	for name, refuse := range map[string]func(*testing.T, *managedTestGateway){
		"open circuit": func(t *testing.T, g *managedTestGateway) {
			cb := g.srv.handlers.healthMonitor.CircuitBreakerRegistry().Get("direct")
			for range 2 {
				generation, _ := cb.Allow()
				cb.RecordFailure(generation, &models.APIError{Status: http.StatusServiceUnavailable})
			}
			if !cb.Refusing() {
				t.Fatal("the circuit is not open")
			}
		},
		"full provider line": func(t *testing.T, g *managedTestGateway) {
			// Its one request of the minute.
			if w := g.chat(t, limitBody(refused, `,"max_tokens":1`, false), nil); w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
		},
	} {
		t.Run(name, func(t *testing.T) {
			bothShapes(t, func(t *testing.T, stream bool) {
				// run sends one call and returns its status, the models that were sent, and
				// what the org held when the last one was.
				run := func(balance int64, refuse func(*testing.T, *managedTestGateway), fail bool, fallbacks string) (int, []string, int64) {
					direct := startRecordingUpstream(t)
					if fail {
						direct.failFor.Store("card-model", http.StatusServiceUnavailable)
					}
					limits := config.RateLimitConfig{Enabled: true}
					limiter := ratelimit.New(limits, nil, nil)
					t.Cleanup(limiter.Stop)
					g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
						extraPlugins: []pipeline.Plugin{limiter},
						configure: func(c *config.Config) {
							off := false
							c.RateLimiting = limits
							c.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true,
								FailureThreshold: 2, SuccessThreshold: 1, HalfOpenMaxProbes: 1, Cooldown: time.Hour}
							p := config.ProviderConfig{BaseURL: direct.URL, APIKey: "fagi-direct-key", APIFormat: "openai",
								Type: "openai", Managed: true, CatalogSource: catalog.SourcePriceCard, AutoDiscover: &off}
							if name == "full provider line" {
								p.RateLimit = &config.ProviderRateLimitConfig{RPM: 1}
							}
							c.Providers["direct"] = p
						},
					})
					g.srv.handlers.catalog.Put(&catalog.Snapshot{ProviderID: "direct", Source: catalog.OriginPriceCard,
						CatalogSource: catalog.SourcePriceCard, FetchedAt: time.Now(), Models: map[string]*catalog.Model{
							"card-model": {ID: "card-model", InputPerToken: 3e-6, OutputPerToken: 15e-6,
								Endpoints: []catalog.Endpoint{directEndpoint("card-model", 3e-6)}},
						}})
					g.ledger.SetMicros("org-m", plentyMicros)
					if refuse != nil {
						refuse(t, g)
					}
					g.ledger.SetMicros("org-m", balance)
					g.managed.failFor.Store(primary, http.StatusServiceUnavailable)
					var sent []string
					var held int64
					g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
						if hook == hookRewriteUpstream {
							sent, held = append(sent, rc.Request.Model), g.account(t, "org-m").HeldMicros
						}
					}
					w := g.chat(t, limitBody(primary, `,"max_tokens":4096,"models":[`+fallbacks+`]`, stream), nil)
					acct, err := g.ledger.Account(context.Background(), "org-m")
					if err != nil || acct.HeldMicros != 0 {
						t.Errorf("after the call %d are held, %v; want none", acct.HeldMicros, err)
					}
					return w.Code, sent, held
				}

				list := `"` + refused + `","` + next + `"`
				_, _, first := run(plentyMicros, nil, false, list)
				code, _, second := run(plentyMicros, nil, false, `"`+next+`"`)
				if code != http.StatusOK || first <= 0 || second <= 0 {
					t.Fatalf("HTTP %d, held %d with the first fallback and %d with the second", code, first, second)
				}
				code, sent, all := run(plentyMicros, nil, true, list)
				if code != http.StatusOK || !slices.Equal(sent, []string{primary, "card-model", next}) {
					t.Fatalf("HTTP %d after %v were sent, want 200 after all three", code, sent)
				}
				// Enough for the first call and either fallback, not for all three.
				balance := max(first, second)
				if all <= balance {
					t.Fatalf("held %d with both fallbacks sent, want more than %d", all, balance)
				}
				code, sent, held := run(balance, refuse, false, list)
				if code != http.StatusOK || !slices.Equal(sent, []string{primary, next}) {
					t.Fatalf("HTTP %d after %v were sent, want 200 after %s and %s", code, sent, primary, next)
				}
				// The charge of the sent one: 8 tokens at $3 and 4,096 at $6 per million, plus 5%.
				if want := all - ((8*3+4_096*6)*105+99)/100; held != want {
					t.Errorf("held %d while the last fallback ran, want %d", held, want)
				}
			})
		})
	}
}
