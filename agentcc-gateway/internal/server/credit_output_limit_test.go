package server

import (
	"context"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/plugins/spendguard"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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

// holdAt is the estimate of a "hi" call to limitModel for out tokens:
// (8 x $2 + out x $10) per million, plus 5%, rounded up. It picks the output
// limit, it is the least that is held, and a call without an answer costs it.
func holdAt(out int64) int64 { return ((16+out*10)*105 + 99) / 100 }

// holdsFor reports whether held is the hold of a "hi" call for out tokens: its
// estimate, and at most $0.0015 more for the most that so short a prompt can
// count as.
func holdsFor(held, out int64) bool { return held > holdAt(out) && held <= holdAt(out)+1_500 }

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
			{"the last step needs only its own estimate", holdAt(4_096), 4_096, "4096"},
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
				// A balance of exactly the estimate does not cover the bound.
				onlyEstimate := tc.balance == holdAt(int64(tc.sent)) && held == tc.balance
				if !onlyEstimate && !holdsFor(held, int64(tc.sent)) {
					t.Errorf("held %d while the call ran, want the hold for %d tokens, the limit that was sent", held, tc.sent)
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
		t.Run("a lowered limit's header does not stay on an own-key answer", func(t *testing.T) {
			g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {"org-model"}}))
			allowMixedBillingChains(g)
			g.grant(t, "org-m", 4*holdAt(16_384))
			g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
			w := g.chat(t, limitBody(limitModel, "", stream), nil)
			if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != "" {
				t.Fatalf("HTTP %d, clamped %q; want 200 and no header", w.Code, w.Header().Get(clampedHeader))
			}
			wantLimits(t, g.managed, 16_384)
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

// The cache key does not hold the gateway's limit, so an answer that was cut at
// it is not stored. Every other answer is, also when the limit was lowered.
func TestAnswerCutAtTheGatewaysLimitIsNotCached(t *testing.T) {
	small := int64(4*holdAt(16_384) - 1)
	for _, tc := range []struct {
		name    string
		balance int64
		extra   string
		finish  string
		calls   int
	}{
		{"complete, full default", plentyMicros, "", "stop", 1},
		{"complete, lowered limit", small, "", "stop", 1},
		{"cut, full default", plentyMicros, "", "length", 2},
		{"cut, lowered limit", small, "", "length", 2},
		{"tool calls, full default", plentyMicros, "", "tool_calls", 1},
		{"tool calls, lowered limit", small, "", "tool_calls", 2},
		{"cut at the caller's own limit", plentyMicros, `,"max_tokens":50`, "length", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := managedOptIn()
			cfg.Cache = &tenant.CacheConfig{Enabled: true}
			g := newLimitGateway(t, cfg, cacheplugin.NewFromStore(cache.NewStore(10), time.Minute))
			g.grant(t, "org-m", tc.balance)
			answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":%q}],"usage":{"prompt_tokens":8,"completion_tokens":1,"total_tokens":9}}`, model, tc.finish)
			})
			g.managed.responseWith.Store(&answer)
			for range 2 {
				if w := g.chat(t, limitBody(limitModel, tc.extra, false), nil); w.Code != http.StatusOK {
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
	if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != "2000" {
		t.Fatalf("HTTP %d, clamped %q; want 200 and 2000", w.Code, w.Header().Get(clampedHeader))
	}
	wantLimits(t, g.managed, 2000)
}

// A caller's thinking budget needs a limit above it: a lower one is refused by
// the provider, so none is sent and the estimate is the smallest.
func TestLimitStaysAboveTheCallersThinkingBudget(t *testing.T) {
	for _, tc := range []struct {
		thinking int
		balance  int64
		sent     int
	}{
		{10_000, plentyMicros, 64_000},
		{10_000, 4*holdAt(16_384) - 1, 16_384}, // the lowest limit above the budget needs only its own estimate
		{10_000, holdAt(16_384), 16_384},
		{10_000, holdAt(16_384) - 1, 0},
		{20_000, holdAt(64_000), 64_000},
		{20_000, holdAt(64_000) - 1, 0},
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

// lockedBuffer collects log lines from the gateway's goroutines.
type lockedBuffer struct {
	mu sync.Mutex
	b  strings.Builder
}

func (l *lockedBuffer) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.Write(p)
}

func (l *lockedBuffer) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.b.String()
}

// A call that was sent and never answered is held for the larger limit and
// charged what it was charged before that limit existed: $0.043025, the estimate for
// 4,096 tokens. The log has one line with both amounts.
func TestUnansweredCallCostsNoMoreThanBefore(t *testing.T) {
	const before = 43_025
	hang := func(g *managedTestGateway) chan struct{} {
		_, dispatched := atHoldHangingUpstream(g, g.managed, false)
		return dispatched
	}
	for _, tc := range []struct {
		name     string
		stream   bool
		headers  map[string]string
		upstream func(*managedTestGateway) chan struct{} // the channel the caller leaves on, or nil
	}{
		{"the caller leaves", false, nil, hang},
		{"the gateway's timeout", false, map[string]string{"x-agentcc-request-timeout": "300"}, func(g *managedTestGateway) chan struct{} { hang(g); return nil }},
		{"the connection is lost", false, nil, func(g *managedTestGateway) chan struct{} { callEndAfterHeadersUpstream(g, g.managed, true); return nil }},
		{"a stream's connection is lost before its text", true, nil, func(g *managedTestGateway) chan struct{} {
			up := failedAcceptedStream("drop")
			g.managed.streamWith.Store(&up)
			return nil
		}},
		{"a stream's connection is lost after its text", true, nil, func(g *managedTestGateway) chan struct{} {
			up := upstreamStream(textThenFail)
			g.managed.streamWith.Store(&up)
			return nil
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newLimitGateway(t, managedOptIn())
			g.grant(t, "org-m", plentyMicros)
			leave := tc.upstream(g)
			logs := &lockedBuffer{}
			previous := slog.Default()
			slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
			defer slog.SetDefault(previous)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			if leave != nil {
				go cancelOnDispatch(leave, cancel)
			}
			atHoldChat(ctx, g, limitBody(limitModel, "", tc.stream), tc.headers)
			for end := time.Now().Add(5 * time.Second); len(g.outbox("org-m")) == 0 && time.Now().Before(end); {
				time.Sleep(5 * time.Millisecond)
			}
			out := g.outbox("org-m")
			if len(out) != 1 || out[0]["kind"] != "spend" || out[0]["billed_micros"] != fmt.Sprint(before) {
				t.Fatalf("settlement = %v, want one spend of %d", out, before)
			}
			held, err := strconv.ParseInt(out[0]["hold_micros"], 10, 64)
			if err != nil || !holdsFor(held, 64_000) {
				t.Fatalf("held %d (%v), want the hold for 64,000 tokens", held, err)
			}
			if a := g.account(t, "org-m"); a.HeldMicros != 0 || a.SpentMicros != before {
				t.Fatalf("account held %d, spent %d; want 0 and %d", a.HeldMicros, a.SpentMicros, before)
			}
			want := fmt.Sprintf(`"model":%q,"hold_micros":%d,"charged_micros":%d`, limitModel, held, before)
			if n := strings.Count(logs.String(), want); n != 1 {
				t.Errorf("%d log lines with %s, want 1", n, want)
			}
		})
	}
}

// The hold of a dear model that refused the call stays until the request ends.
// The next model's limit is chosen from what is free beside it: it steps down,
// and is not refused.
func TestNextHopStepsDownBesideAHoldThatIsKept(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {"openai/gpt-6-sol"}}))
		g.grant(t, "org-m", 4*holdAt(64_000)) // $2.69: $0.67 for the first, then $2.02 is free
		g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
		w := g.chat(t, limitBody(limitModel, "", stream), nil)
		if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != "16384" {
			t.Fatalf("HTTP %d, clamped %q; want 200 and 16384: %s", w.Code, w.Header().Get(clampedHeader), w.Body)
		}
		wantLimits(t, g.managed, 64_000, 16_384) // 64,000 tokens would hold $1.68
	})
}

// The hold of a call without a limit is for all that the model can write. When
// the provider fails, the next model still gets the room that it had beside an
// estimate.
func TestFallbackRunsBesideAHoldAtTheBound(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		g := newLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {"openai/gpt-6-sol"}}))
		g.grant(t, "org-m", 750_000)
		all := maps.Clone(g.srv.handlers.catalog.Load().Snapshots()[0].Models)
		m := *all[limitModel]
		m.ContextLength = 22_393
		all[limitModel] = &m
		installBillabilityModels(all)(t, g)
		g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
		var held []int64
		g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
			if hook == hookRewriteUpstream {
				held = append(held, g.account(t, "org-m").HeldMicros)
			}
		}
		w := g.chat(t, strings.Replace(limitBody(limitModel, "", stream), `"hi"`, `"`+strings.Repeat("abcd", 4_000)+`"`, 1), nil)
		if w.Code != http.StatusOK || len(held) != 2 || held[0] < 700_000 || held[1] > 750_000 {
			t.Fatalf("HTTP %d, held %v; want 200 after the bound and a hop beside it: %s", w.Code, held, w.Body)
		}
	})
}

// An attempt that reported usage and failed keeps its whole hold. When the next
// attempt does not fit beside it, the caller gets the first one's error, and not
// a 402 that hides it.
func TestAttemptThatDoesNotFitLeavesTheFirstError(t *testing.T) {
	const second = "openai/gpt-6-sol"
	retry := managedOptIn()
	retry.Routing = &tenant.RoutingConfig{Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "2ms", OnStatusCodes: []int{http.StatusBadGateway}}}
	for name, org := range map[string]*tenant.OrgConfig{"retry": retry, "fallback": ownKeyConfig(map[string][]string{limitModel: {second}})} {
		t.Run(name, func(t *testing.T) {
			bothShapes(t, func(t *testing.T, stream bool) {
				// call answers the first attempt with usage and an error. It gives the
				// hold of each attempt.
				call := func(balance int64) (w *httptest.ResponseRecorder, g *managedTestGateway, held []int64) {
					probe := &attemptsAtHoldProbe{}
					g = newLimitGateway(t, org, probe)
					g.grant(t, "org-m", balance)
					answer := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
						held = append(held, g.account(t, "org-m").HeldMicros)
						reply := `{"error":{"code":502,"message":"the first failure"},"usage":{"prompt_tokens":8,"completion_tokens":3}}`
						if len(held) > 1 {
							reply = `{"id":"c1","object":"chat.completion","model":"m","choices":[{"index":0,"delta":{"content":"hi"},"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":3,"total_tokens":11}}`
						}
						if stream {
							w.Header().Set("Content-Type", "text/event-stream")
							reply = "data: " + reply + "\n\n"
						} else {
							w.Header().Set("Content-Type", "application/json")
						}
						if !stream && len(held) == 1 {
							w.WriteHeader(http.StatusBadGateway)
						}
						fmt.Fprint(w, reply)
					})
					g.managed.responseWith.Store(&answer)
					g.managed.streamWith.Store(&answer)
					w = g.chat(t, limitBody(limitModel, `,"max_tokens":64`, stream), nil)
					if a := probe.only(t).attempts; len(a) == 0 || !a[0].BilledByUsage() {
						t.Fatalf("attempts %+v, want a first one with usage", a)
					}
					return w, g, held
				}
				w, _, held := call(plentyMicros)
				if w.Code != http.StatusOK || len(held) != 2 {
					t.Fatalf("HTTP %d, held %v; want an answer from the second attempt: %s", w.Code, held, w.Body)
				}
				least := (held[1] - held[0]) / 8 // an estimate is far more than this
				w, g, held := call(held[0] + least)
				if len(held) != 1 || w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), "the first failure") {
					t.Errorf("HTTP %d after %d calls, want the first attempt's 502: %s", w.Code, len(held), w.Body)
				}
				if a := g.account(t, "org-m"); a.HeldMicros != 0 || a.AvailableMicros() < 0 {
					t.Errorf("account %+v, want nothing held and nothing below zero", a)
				}
			})
		})
	}
}

// A limit too large for the context is refused by the provider, and one above a
// host's maximum shuts that host out. The limit that is sent fits both.
func TestLimitFitsTheContextAndTheSmallestHost(t *testing.T) {
	long := strings.Repeat("abcd", 4_000) // an estimate of 4,007 tokens, 6,010 with the margin
	small := 2 * holdAt(16_384)           // holds 4,096 tokens, but not 16,384 at a quarter of it
	for _, tc := range []struct {
		name    string
		context int
		hosts   string
		prompt  string
		balance int64
		sent    int
		held    int64 // while the call runs, 0 is not checked
	}{
		{"room for a part of the default", 26_010, "", long, plentyMicros, 20_000, 0},
		{"room for the least that a context may set", 22_394, "", long, plentyMicros, 16_384, 0},
		{"one token less", 22_393, "", long, plentyMicros, 0, 0},
		// $0.75 allows 16,384 tokens and not 64,000. No limit is sent, so the
		// hold is for the 64,000 that the model can write: 16,596 prompt tokens at
		// most, at $2, and 64,000 at $10 per million, plus 5%.
		{name: "one token less and a middle balance", context: 22_393, prompt: long, balance: 750_000, held: 706_852},
		{"one token less and a small balance", 22_393, "", long, small, 4_096, 0},
		{"room for the smallest limit", 10_106, "", long, small, 4_096, 0},
		{"no room for it", 10_105, "", long, small, 0, 0},
		{"a small host", 1_000_000, `{"tag":"small","max_completion_tokens":7168,"pricing":{"prompt":"0.000002","completion":"0.00001"}},
			{"tag":"large","max_completion_tokens":64000,"pricing":{"prompt":"0.000002","completion":"0.00001"}}`, "hi", plentyMicros, 7_168, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newLimitGateway(t, managedOptIn())
			g.grant(t, "org-m", tc.balance)
			m := *g.srv.handlers.catalog.Load().Snapshots()[0].Models[limitModel]
			m.ContextLength = tc.context
			if tc.hosts != "" {
				eps, err := catalog.ParseOpenRouterEndpoints(limitModel, []byte(`{"data":{"id":"`+limitModel+`","endpoints":[`+tc.hosts+`]}}`))
				if err != nil {
					t.Fatal(err)
				}
				m.Endpoints = eps
			}
			installBillabilityModels(map[string]*catalog.Model{limitModel: &m})(t, g)
			var held int64
			g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
				if hook == hookRewriteUpstream {
					held = g.account(t, "org-m").HeldMicros
				}
			}
			w := g.chat(t, fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":%q}]}`, limitModel, tc.prompt), nil)
			if tc.held > 0 && held != tc.held {
				t.Errorf("held %d micros, want %d", held, tc.held)
			}
			if w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
			wantLimits(t, g.managed, tc.sent)
		})
	}
}

// newCappedLimitGateway is newLimitGateway with the plugin that enforces run
// budgets and x-agentcc-max-cost-usd.
func newCappedLimitGateway(t *testing.T, cfg *tenant.OrgConfig) *managedTestGateway {
	t.Helper()
	return newRunLimitGateway(t, cfg, nil)
}

// newRunLimitGateway is newCappedLimitGateway with runs in store, and plugins.
func newRunLimitGateway(t *testing.T, cfg *tenant.OrgConfig, store *redisstate.AgentBudgetStore, plugins ...pipeline.Plugin) *managedTestGateway {
	t.Helper()
	var g *managedTestGateway
	caps := agentbudget.New(agentbudget.Deps{
		Store:    store,
		Settings: agentbudget.Settings{HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096, MarkupPercent: 5},
		Prices: func(providerID, model, endpointID string) (models.PriceCard, bool) {
			return g.srv.handlers.Deps().Prices(providerID, model, endpointID)
		},
	})
	g = newLimitGateway(t, cfg, append(plugins, caps)...)
	g.srv.handlers.SetRunBudget(caps)
	return g
}

// Under a cost cap a call without a limit gets the most that the cap can pay
// for, on the first call and on a fallback. This one pays for the longest answer.
func TestCostCapPaysForTheLimitOfACreditCall(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		g := newCappedLimitGateway(t, ownKeyConfig(map[string][]string{limitModel: {"openai/gpt-6-sol"}}))
		g.grant(t, "org-m", plentyMicros)
		g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable)
		w := g.chat(t, limitBody(limitModel, "", stream), map[string]string{"x-agentcc-max-cost-usd": "3"})
		if w.Code != http.StatusOK {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body)
		}
		wantLimits(t, g.managed, 64_000, 64_000)
	})
}

// The size of a document, audio or video part is only guessed, so the context
// may have less room than it seems. Such a call gets at most 16,384. An image
// has a known size.
func TestCallWithADocumentGetsASmallerDefault(t *testing.T) {
	for _, tc := range []struct {
		name, part, extra string
		sent              int
		clamped           string
	}{
		{"a file", `{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}`, "", 16_384, "16384"},
		{"audio", `{"type":"input_audio","input_audio":{"data":"AAAA","format":"wav"}}`, "", 16_384, "16384"},
		{"video", `{"type":"video_url","video_url":{"url":"https://example.com/a.mp4"}}`, "", 16_384, "16384"},
		{"an image", `{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}`, "", 64_000, ""},
		{"the caller's limit", `{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}`, `,"max_tokens":50000`, 50_000, ""},
		{"a file and a thinking budget below it", `{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}`, `,"reasoning":{"max_tokens":16383}`, 16_384, "16384"},
		{"a file and a thinking budget that needs more", `{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}`, `,"reasoning":{"max_tokens":16384}`, 64_000, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newLimitGateway(t, managedOptIn())
			g.grant(t, "org-m", plentyMicros)
			m := *g.srv.handlers.catalog.Load().Snapshots()[0].Models[limitModel]
			m.InputModalities = []string{"text", "image", "file", "audio", "video"}
			installBillabilityModels(map[string]*catalog.Model{limitModel: &m})(t, g)
			w := g.chat(t, fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":[{"type":"text","text":"hi"},%s]}]%s}`, limitModel, tc.part, tc.extra), nil)
			if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != tc.clamped {
				t.Fatalf("HTTP %d, clamped %q, want %q: %s", w.Code, w.Header().Get(clampedHeader), tc.clamped, w.Body)
			}
			wantLimits(t, g.managed, tc.sent)
		})
	}
}

// The spend guard's default is $5 a minute, and it refuses one call that alone
// is above it. A dear model's hold for the larger limit is above it; the guard
// counts 4,096 tokens and lets the call pass.
func TestSpendGuardAdmitsADearCallHeldAboveItsCap(t *testing.T) {
	prefix := fmt.Sprintf("test-limit-guard-%d:", time.Now().UnixNano())
	guard := spendguard.NewGuard(redisstate.NewSpendGuardStore(r7AgentRedis(t, prefix), prefix), config.DefaultSpendGuard())
	estimator := &spendguard.Estimator{Settings: creditsplugin.DefaultSettings()}
	g := newLimitGateway(t, managedOptIn(), spendguard.New(guard, estimator.Estimate))
	estimator.Prices = func(providerID, model, endpointID string) (models.PriceCard, bool) {
		return g.srv.handlers.Deps().Prices(providerID, model, endpointID)
	}
	m := *g.srv.handlers.catalog.Load().Snapshots()[0].Models[limitModel]
	m.Prices.Prompt, m.Prices.Completion = 30e-6, 180e-6
	installBillabilityModels(map[string]*catalog.Model{limitModel: &m})(t, g)
	g.grant(t, "org-m", plentyMicros)
	var held int64
	g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
		if hook == hookRewriteUpstream {
			held = g.account(t, "org-m").HeldMicros
		}
	}
	if w := g.chat(t, limitBody(limitModel, "", false), nil); w.Code != http.StatusOK {
		t.Fatalf("HTTP %d: %s", w.Code, w.Body)
	}
	wantLimits(t, g.managed, 64_000)
	if held <= 5_000_000 {
		t.Fatalf("held %d micros, want more than the guard's $5", held)
	}
	if w := g.chat(t, limitBody(limitModel, `,"max_tokens":64000`, false), nil); w.Code != http.StatusTooManyRequests {
		t.Fatalf("the same limit from the caller: HTTP %d, want the guard's 429: %s", w.Code, w.Body)
	}
}

// Two models get no larger default. A free one gets no limit at all: a limit
// protects no credits there. A priced one whose maximum nobody publishes gets
// the smallest limit, because a host with a lower maximum refuses a larger one.
func TestFreeModelAndModelWithoutAMaximum(t *testing.T) {
	bundled, _, err := catalog.BundledOpenRouter()
	if err != nil {
		t.Fatal(err)
	}
	unknown := *bundled[limitModel]
	unknown.ID, unknown.MaxOutputTokens, unknown.Endpoints = "acme/new", 0, nil
	for _, tc := range []struct {
		name    string
		model   *catalog.Model
		sent    int
		clamped string
	}{
		{"free router", bundled["openrouter/free"], 0, ""},
		{"no published maximum", &unknown, 4_096, "4096"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newLimitGateway(t, managedOptIn())
			g.grant(t, "org-m", plentyMicros)
			installBillabilityModels(map[string]*catalog.Model{tc.model.ID: tc.model})(t, g)
			w := g.chat(t, limitBody(tc.model.ID, "", false), nil)
			if w.Code != http.StatusOK || w.Header().Get(clampedHeader) != tc.clamped {
				t.Fatalf("HTTP %d, clamped %q, want %q: %s", w.Code, w.Header().Get(clampedHeader), tc.clamped, w.Body)
			}
			wantLimits(t, g.managed, tc.sent)
		})
	}
}
