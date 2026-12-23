package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A call on Future AGI credits that sets no output limit is sent with the
// limit its hold was taken for: an answer cannot cost more than was held. The
// limit is 65,536 tokens or the model's own maximum; with a small balance it
// steps down to 16,384 and then 4,096 before the call is refused.

const (
	limitModel      = "anthropic/claude-sonnet-5.5" // $2/$10, at most 64,000 out
	limitCheapModel = "qwen/qwen3.7-flash"          // at most 32,000 out
	clampedHeader   = "x-agentcc-max-tokens-clamped"
	plentyMicros    = 1_000_000_000
)

// holdAt is the hold of a "hi" call to limitModel for out tokens:
// (8 x $2 + out x $10) per million, plus 5%, rounded up.
func holdAt(out int64) int64 { return ((16+out*10)*105 + 99) / 100 }

func newLimitGateway(t *testing.T, cfg *tenant.OrgConfig, plugins ...pipeline.Plugin) *managedTestGateway {
	t.Helper()
	g := newManagedTestGatewayWith(t, cfg, managedGatewayOptions{extraPlugins: plugins})
	g.credits.SetMaxOutput(func(_, model string) int {
		if m := testCatalogModels[model]; m != nil {
			return m.MaxOutputTokens
		}
		return 0
	})
	return g
}

// limits is the output limit each upstream call carried, 0 for none.
func (u *recordingUpstream) limits() []int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]int(nil), u.maxTokens...)
}

func wantLimits(t *testing.T, u *recordingUpstream, want ...int) {
	t.Helper()
	if got := u.limits(); fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("output limits sent = %v, want %v", got, want)
	}
}

func limitBody(model, extra string, stream bool) string {
	return fmt.Sprintf(`{"model":%q,"stream":%v,"messages":[{"role":"user","content":"hi"}]%s}`, model, stream, extra)
}

func bothShapes(t *testing.T, run func(t *testing.T, stream bool)) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) { run(t, stream) })
	}
}

func TestCreditCallWithoutALimitIsSentWithTheOneItIsHeldFor(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name    string
			balance int64
			sent    int
			clamped string
		}{
			{"plenty: the model's maximum", plentyMicros, 64_000, ""},
			{"exactly four holds", 4 * holdAt(64_000), 64_000, ""},
			{"one micro less steps down", 4*holdAt(64_000) - 1, 16_384, "16384"},
			{"a small balance steps down again", 4*holdAt(16_384) - 1, 4_096, "4096"},
			{"the last step needs only its own hold", holdAt(4_096), 4_096, "4096"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				g := newLimitGateway(t, managedOptIn())
				g.grant(t, "org-m", tc.balance)
				var held int64
				g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
					if hook == hookRewriteUpstream {
						held = g.account(t, "org-m").HeldMicros
					}
				}
				w := g.chat(t, limitBody(limitModel, "", stream), nil)
				if w.Code != http.StatusOK {
					t.Fatalf("HTTP %d: %s", w.Code, w.Body)
				}
				wantLimits(t, g.managed, tc.sent)
				if want := holdAt(int64(tc.sent)); held != want {
					t.Errorf("held %d while the call ran, want %d (the limit that was sent)", held, want)
				}
				if got := w.Header().Get(clampedHeader); got != tc.clamped {
					t.Errorf("%s = %q, want %q", clampedHeader, got, tc.clamped)
				}
			})
		}
	})
}

// The hold of 4,096 tokens is what every such call needed before the larger
// default. One call that fitted then fits now, at any balance, and one that did
// not is refused as before.
func TestLargerDefaultRefusesNoCallThatFitsTheSmallestLimit(t *testing.T) {
	least := holdAt(4_096)
	for _, balance := range []int64{least - 1, least, least + 1, 2 * least, holdAt(16_384), 4 * holdAt(16_384), holdAt(64_000), 4 * holdAt(64_000), plentyMicros} {
		g := newLimitGateway(t, managedOptIn())
		g.grant(t, "org-m", balance)
		w := g.chat(t, chatBody(limitModel), nil)
		if fits := balance >= least; (w.Code == http.StatusOK) != fits {
			t.Errorf("balance %d: HTTP %d, want served = %v", balance, w.Code, fits)
		} else if !fits && (w.Code != http.StatusPaymentRequired || g.managed.calls() != 0) {
			t.Errorf("balance %d: HTTP %d after %d upstream calls, want 402 and none", balance, w.Code, g.managed.calls())
		}
	}
}

func TestCreditCallKeepsTheCallersLimit(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, extra := range []string{`,"max_tokens":100000`, `,"max_completion_tokens":100000`, `,"max_tokens":7`} {
			g := newLimitGateway(t, managedOptIn())
			g.grant(t, "org-m", plentyMicros)
			w := g.chat(t, limitBody(limitModel, extra, stream), nil)
			want := 100_000
			if strings.HasSuffix(extra, ":7") {
				want = 7
			}
			if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != "" {
				t.Fatalf("%s: HTTP %d, clamped %q", extra, w.Code, w.Header().Get(clampedHeader))
			}
			wantLimits(t, g.managed, want)
		}
	})
}

func ownKeyConfig(fallbacks map[string][]string) *tenant.OrgConfig {
	cfg := managedOptIn()
	cfg.Providers = map[string]*tenant.ProviderConfig{
		"operator": {APIKey: "org-operator-key", APIFormat: "openai", Models: []string{"org-model"}, Enabled: true},
	}
	cfg.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: fallbacks}
	return cfg
}

func TestOwnKeyCallGetsNoLimitFromTheGateway(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		g := newLimitGateway(t, ownKeyConfig(nil))
		g.grant(t, "org-m", plentyMicros)
		if w := g.chat(t, limitBody("org-model", "", stream), nil); w.Code != http.StatusOK {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body)
		}
		wantLimits(t, g.operator, 0)
	})
}

func TestEachHopGetsItsOwnLimit(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		t.Run("credits to the org's own key: none", func(t *testing.T) {
			g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {"org-model"}}))
			allowMixedBillingChains(g)
			g.grant(t, "org-m", plentyMicros)
			g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
			if w := g.chat(t, limitBody(limitModel, "", stream), nil); w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
			wantLimits(t, g.managed, 64_000)
			wantLimits(t, g.operator, 0)
		})
		t.Run("the org's own key to credits", func(t *testing.T) {
			g := newLimitGateway(t, ownKeyConfig(map[string][]string{"org-model": {limitModel}}))
			allowMixedBillingChains(g)
			g.grant(t, "org-m", plentyMicros)
			g.operator.failFor.Store("org-model", http.StatusServiceUnavailable)
			if w := g.chat(t, limitBody("org-model", "", stream), nil); w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
			wantLimits(t, g.operator, 0)
			wantLimits(t, g.managed, 64_000)
		})
		t.Run("a model with a lower maximum", func(t *testing.T) {
			g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {limitCheapModel}}))
			g.grant(t, "org-m", plentyMicros)
			g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
			w := g.chat(t, limitBody(limitModel, "", stream), nil)
			if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != "" {
				t.Fatalf("HTTP %d, clamped %q: %s", w.Code, w.Header().Get(clampedHeader), w.Body)
			}
			wantLimits(t, g.managed, 64_000, 32_000)
		})
		t.Run("a hop that gets no limit does not keep the last one", func(t *testing.T) {
			g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {limitCheapModel}}))
			g.grant(t, "org-m", plentyMicros)
			g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
			// The thinking budget is above the second model's maximum.
			if w := g.chat(t, limitBody(limitModel, `,"reasoning":{"max_tokens":40000}`, stream), nil); w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
			wantLimits(t, g.managed, 64_000, 0)
		})
		t.Run("the header is the serving hop's", func(t *testing.T) {
			g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {limitCheapModel}}))
			g.grant(t, "org-m", 4*holdAt(16_384)-1)
			g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
			w := g.chat(t, limitBody(limitModel, "", stream), nil)
			if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != "" {
				t.Fatalf("HTTP %d, clamped %q; the hop that served was not lowered", w.Code, w.Header().Get(clampedHeader))
			}
			wantLimits(t, g.managed, 4_096, 32_000)
		})
	})
}

// limitProbe records the limit the plugins that hold budgets see.
type limitProbe struct {
	mu   sync.Mutex
	seen []bool
}

func (p *limitProbe) note(rc *models.RequestContext) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.seen = append(p.seen, rc.Request.MaxTokens != nil || rc.Request.MaxCompletionTokens != nil)
}
func (p *limitProbe) Name() string  { return "limit-probe" }
func (p *limitProbe) Priority() int { return 511 }
func (p *limitProbe) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.note(rc)
	return pipeline.ResultContinue()
}
func (p *limitProbe) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.note(rc)
	return pipeline.ResultContinue()
}
func (p *limitProbe) HoldAttempt(_ context.Context, rc *models.RequestContext, _ models.AttemptKind, _, _ string) *models.APIError {
	p.note(rc)
	return nil
}

// Budgets hold for the caller's request: the gateway's limit is never in it,
// also not for the second attempt.
func TestGatewayLimitNeverReachesTheBudgetHolds(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		probe := &limitProbe{}
		g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {limitCheapModel}}), probe)
		g.grant(t, "org-m", plentyMicros)
		g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
		if w := g.chat(t, limitBody(limitModel, "", stream), nil); w.Code != http.StatusOK {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body)
		}
		wantLimits(t, g.managed, 64_000, 32_000)
		probe.mu.Lock()
		defer probe.mu.Unlock()
		if len(probe.seen) < 3 {
			t.Fatalf("the probe saw %d steps, want the request and both attempts", len(probe.seen))
		}
		for i, set := range probe.seen {
			if set {
				t.Errorf("step %d saw a limit the caller did not send", i)
			}
		}
	})
}

// The cache key does not hold the lowered limit, so an answer that a small
// balance may have cut is not given to a later caller.
func TestLoweredAnswerIsNotCached(t *testing.T) {
	for _, tc := range []struct {
		name    string
		balance int64
		calls   int
	}{
		{"full default: cached", plentyMicros, 1},
		{"lowered: not cached", 4*holdAt(16_384) - 1, 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := managedOptIn()
			cfg.Cache = &tenant.CacheConfig{Enabled: true}
			g := newLimitGateway(t, cfg, cacheplugin.NewFromStore(cache.NewStore(10), time.Minute))
			g.grant(t, "org-m", tc.balance)
			for range 2 {
				if w := g.chat(t, chatBody(limitModel), nil); w.Code != http.StatusOK {
					t.Fatalf("HTTP %d: %s", w.Code, w.Body)
				}
			}
			if n := g.managed.calls(); n != tc.calls {
				t.Fatalf("%d upstream calls for two equal requests, want %d", n, tc.calls)
			}
		})
	}
}

// An org's own estimate is its hold, and now also the limit it is sent with.
func TestOrgEstimateIsTheLimitSent(t *testing.T) {
	estimate := 2000
	cfg := managedOptIn()
	cfg.ManagedModels.DefaultMaxTokensEstimate = &estimate
	g := newLimitGateway(t, cfg)
	g.grant(t, "org-m", plentyMicros)
	w := g.chat(t, chatBody(limitModel), nil)
	if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != "" {
		t.Fatalf("HTTP %d, clamped %q", w.Code, w.Header().Get(clampedHeader))
	}
	wantLimits(t, g.managed, 2000)
}

// A caller's thinking budget needs a limit above it: a lower one is refused by
// the provider, so none is sent and the hold is the smallest.
func TestLimitStaysAboveTheCallersThinkingBudget(t *testing.T) {
	for _, tc := range []struct {
		thinking int
		balance  int64
		sent     int
	}{
		{10_000, plentyMicros, 64_000},
		{10_000, 4*holdAt(16_384) - 1, 0},
		{70_000, plentyMicros, 0},
	} {
		g := newLimitGateway(t, managedOptIn())
		g.grant(t, "org-m", tc.balance)
		w := g.chat(t, limitBody(limitModel, fmt.Sprintf(`,"reasoning":{"max_tokens":%d}`, tc.thinking), false), nil)
		if w.Code != http.StatusOK {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body)
		}
		wantLimits(t, g.managed, tc.sent)
	}
}

// A call that was sent and never answered is charged at its hold. That charge
// stays at the size it had before the larger default.
func TestUnansweredCallCostsNoMoreThanBefore(t *testing.T) {
	g := newLimitGateway(t, managedOptIn())
	g.grant(t, "org-m", plentyMicros)
	held, dispatched := atHoldHangingUpstream(g, g.managed, false)
	ctx, cancel := context.WithCancel(context.Background())
	go func() { <-dispatched; cancel() }()
	req := newManagedChatRequest(chatBody(limitModel)).WithContext(ctx)
	serveManaged(g, req)
	if want := holdAt(64_000); held.Load() != want {
		t.Errorf("held %d while the call ran, want %d", held.Load(), want)
	}
	deadline := time.Now().Add(5 * time.Second)
	for len(g.outbox("org-m")) == 0 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	out := g.outbox("org-m")
	if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["billed_micros"] != fmt.Sprint(holdAt(4_096)) {
		b, _ := json.Marshal(out)
		t.Fatalf("outbox = %s, want one spend of %d", b, holdAt(4_096))
	}
	if a := g.account(t, "org-m"); a.HeldMicros != 0 {
		t.Fatalf("%d micros still held", a.HeldMicros)
	}
}

func newManagedChatRequest(body string) *http.Request {
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	return req
}

func serveManaged(g *managedTestGateway, req *http.Request) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}
