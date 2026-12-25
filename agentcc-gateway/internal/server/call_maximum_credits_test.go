package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"math"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The maximum of a call on credits: the models here list max_tokens, except the
// Claude one.

const (
	sureCheap = "qwen/qwen3.7-flash" // at most 32,000 out
	sureDear  = "openai/gpt-6-sol"   // $5/$25, at most 64,000 out
)

// listSureLimits makes the catalogue say that sureCheap and sureDear take max_tokens.
func listSureLimits(t *testing.T, g *managedTestGateway) {
	t.Helper()
	all := maps.Clone(testCatalogModels)
	for _, id := range []string{sureCheap, sureDear} {
		m := *all[id]
		m.SupportedParameters = append([]string{"max_tokens"}, m.SupportedParameters...)
		all[id] = &m
	}
	installBillabilityModels(all)(t, g)
}

// sureMost is about the most that a "hi" call to sureDear costs for out tokens,
// in micros: its output with the markup.
func sureMost(out int) int64 { return int64(float64(out) * 25 * 1.05) }

// Both holds of an attempt, the org's budget and the credits, are taken for the
// limit that the maximum leaves, on every route.
func TestBothHoldsSeeTheLimitOfTheMaximum(t *testing.T) {
	// The hold of the first attempt stays until the call ends: 2,000 tokens at
	// $0.13 per million, and the prompt.
	const maximum, dearest = 0.02, 20_000 + 300
	for _, route := range []struct{ name, path, extra string }{
		{"chat", "/v1/chat/completions", ""},
		{"stream", "/v1/chat/completions", `,"stream":true`},
		{"Messages", "/v1/messages", ""},
		{"Messages stream", "/v1/messages", `,"stream":true`},
	} {
		t.Run(route.name, func(t *testing.T) {
			g := newCappedLimitGateway(t, ownKeyConfig(map[string][]string{sureCheap: {sureDear}}))
			listSureLimits(t, g)
			g.grant(t, "org-m", plentyMicros)
			g.managed.failFor.Store(sureCheap, http.StatusServiceUnavailable)
			var held int64
			var budgetLimit int
			g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
				if hook == hookRewriteUpstream { // after both holds of the attempt
					held = g.account(t, "org-m").HeldMicros
					if rc.Request != nil && rc.Request.MaxTokens != nil {
						budgetLimit = *rc.Request.MaxTokens
					}
				}
			}
			req := httptest.NewRequest(http.MethodPost, route.path, strings.NewReader(
				fmt.Sprintf(`{"model":%q,"max_tokens":2000,"messages":[{"role":"user","content":"hi"}]%s}`, sureCheap, route.extra)))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(maxCostHdr, usdHeader(maximum))
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, req)
			got := g.managed.limits()
			if w.Code != http.StatusOK || len(got) != 2 {
				t.Fatalf("HTTP %d, limits sent %v: %s", w.Code, got, w.Body)
			}
			t.Logf("limits sent %v, credits hold %d, request says %d", got, held, budgetLimit)
			if got[0] != 2000 || got[1] >= 2000 || got[1] < 256 {
				t.Errorf("limits sent %v, want 2000 and then a lower one", got)
			}
			if held > dearest || held < sureMost(got[1]) {
				t.Errorf("credits hold %d for %d tokens, want the most of that and at most %d", held, got[1], dearest)
			}
			if budgetLimit != got[1] {
				t.Errorf("the org's budget saw a limit of %d, want the %d that was sent", budgetLimit, got[1])
			}
		})
	}
}

// dearerForTheAttempt raises the prices of a call by one percent after the run
// has taken its hold, as another endpoint for the attempt does.
type dearerForTheAttempt struct{ on atomic.Bool }

func (*dearerForTheAttempt) Name() string  { return "dearer" }
func (*dearerForTheAttempt) Priority() int { return 511 } // after the credits

func (d *dearerForTheAttempt) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	d.on.Store(true)
	if card := rc.Billing.ReservePrice; card != nil {
		dearer := d.price(*card)
		rc.Billing.ReservePrice = &dearer
	}
	rc.Billing.EndpointSet = slices.Clone(rc.Billing.EndpointSet)
	for i := range rc.Billing.EndpointSet {
		rc.Billing.EndpointSet[i].Price = d.price(rc.Billing.EndpointSet[i].Price)
	}
	return pipeline.ResultContinue()
}

func (*dearerForTheAttempt) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (d *dearerForTheAttempt) price(card models.PriceCard) models.PriceCard {
	if d.on.Load() {
		card.Prompt, card.Completion = card.Prompt*1.01, card.Completion*1.01
	}
	return card
}

// The attempt can cost more than the run held for the call. The run then holds
// the rest. With no room for it the attempt gets a lower limit, or the caller gets
// the 402 of the run, and nothing stays held.
func TestTheRunHasRoomForTheCallButNotForItsAttempt(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, model := range []string{sureDear, "gpt-cheap"} { // on credits, on an own key
			// send makes one call and returns the most that its run held, and the limit sent.
			send := func(t *testing.T, limit int, budget int64) (code int, held int64, sent int) {
				prefix := fmt.Sprintf("test:attempt-room:%s:%d:", t.Name(), time.Now().UnixNano())
				store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
				org, dearer, extra := maxOrg, &dearerForTheAttempt{}, fmt.Sprintf(`,"max_tokens":%d`, limit)
				run := func() redisstate.AgentBudgetState {
					st, err := store.Peek(context.Background(), org, "r")
					if err != nil {
						t.Fatal(err)
					}
					return st
				}
				observe := func(hook, _ string, _ *models.RequestContext) {
					if hook == hookRewriteUpstream { // after the holds of the attempt
						held = run().HeldMicros
					}
				}
				var w *httptest.ResponseRecorder
				if model == sureDear {
					org = "org-m"
					g := newRunLimitGateway(t, managedOptIn(), store, dearer)
					listSureLimits(t, g)
					g.grant(t, org, plentyMicros)
					g.srv.handlers.hookObserver = observe
					w = g.chat(t, limitBody(model, extra, stream), map[string]string{"x-agentcc-run-id": "r", "x-agentcc-budget-usd": usdHeader(float64(budget) / 1e6)})
					if credits := g.account(t, org).HeldMicros; credits != 0 {
						t.Errorf("credits still hold %d", credits)
					}
					if got := g.managed.limits(); len(got) == 1 {
						sent = got[0]
					}
				} else {
					up := startBillingUpstream(t)
					srv := newMaxGateway(t, up, maxOptions{store: store, dearer: dearer})
					srv.handlers.hookObserver = observe
					w = maxCall(srv, "/v1/chat/completions", maxBody(model, "hi", extra, stream), "x-agentcc-run-id", "r", "x-agentcc-budget-usd", usdHeader(float64(budget)/1e6))
					if got := up.calls(); len(got) == 1 {
						_, _ = fmt.Sscanf(got[0], model+" %d", &sent)
					}
				}
				if st := run(); st.HeldMicros != 0 || (w.Code != http.StatusOK && st.SpentMicros != 0) {
					t.Errorf("run %+v after the call, want nothing held", st)
				}
				if w.Code == http.StatusPaymentRequired && errorCode(t, w) != "agent_budget_exhausted" {
					t.Errorf("refusal %s, want the one of the run", w.Body)
				}
				return w.Code, held, sent
			}
			for _, limit := range []int{2_000, 256} { // 256 is the smallest: it cannot be lowered
				t.Run(fmt.Sprintf("%s, %d", model, limit), func(t *testing.T) {
					code, both, sent := send(t, limit, 10_000_000)
					if code != http.StatusOK || sent != limit || both == 0 {
						t.Fatalf("HTTP %d with room, limit %d, held %d", code, sent, both)
					}
					room := both - both/200 // the call's hold is 1% lower
					code, held, sent := send(t, limit, room)
					t.Logf("held %d with room; with %d: HTTP %d, held %d, limit %d", both, room, code, held, sent)
					if limit == 256 {
						if code != http.StatusPaymentRequired || sent != 0 {
							t.Errorf("HTTP %d, limit sent %d, want the run's 402 and no call", code, sent)
						}
					} else if code != http.StatusOK || sent >= limit || sent < 256 || held > room {
						t.Errorf("HTTP %d, limit sent %d, held %d of %d, want a lower limit within the room", code, sent, held, room)
					}
				})
			}
		}
	})
}

// A maximum only lowers the limit that a call without one gets from the balance.
// It never raises it, and it is never the reason that the balance refuses.
func TestAMaximumKeepsTheStepsOfASmallBalance(t *testing.T) {
	var held int64 // while the last call ran
	send := func(t *testing.T, balance int64, headers map[string]string) (int, int) {
		g := newCappedLimitGateway(t, managedOptIn())
		listSureLimits(t, g)
		g.grant(t, "org-m", balance)
		g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
			if hook == hookRewriteUpstream {
				held = g.account(t, "org-m").HeldMicros
			}
		}
		w := g.chat(t, limitBody(sureDear, "", false), headers)
		if w.Code != http.StatusOK {
			return w.Code, 0
		}
		return w.Code, g.managed.limits()[0]
	}
	lowered := 0
	for _, balance := range []int64{sureMost(4_096) + 100, 3 * sureMost(16_384), 5 * sureMost(16_384), 5 * sureMost(64_000)} {
		code, plain := send(t, balance, nil)
		for _, maximum := range []float64{0.01, 0.2, 1, 5} {
			capped, limit := send(t, balance, map[string]string{maxCostHdr: usdHeader(maximum)})
			t.Logf("balance %d: %d tokens, with a maximum of $%.2f %d", balance, plain, maximum, limit)
			if code != http.StatusOK || capped != code {
				t.Errorf("balance %d, maximum $%.2f: HTTP %d, without it %d", balance, maximum, capped, code)
			}
			if limit > plain || limit <= 0 || float64(sureMost(limit)) > maximum*1e6 {
				t.Errorf("balance %d, maximum $%.2f: %d tokens, without it %d", balance, maximum, limit, plain)
			}
			if held > int64(maximum*1e6) {
				t.Errorf("balance %d: held %d, more than the maximum of $%.2f", balance, held, maximum)
			}
			if limit < plain {
				lowered++
			}
		}
	}
	if lowered == 0 {
		t.Error("no maximum lowered a limit")
	}
}

// One function says for which models on credits max_tokens is sure to hold.
func TestLimitIsSure(t *testing.T) {
	g := newCappedLimitGateway(t, managedOptIn())
	all := map[string]*catalog.Model{}
	for id, params := range map[string][]string{
		"acme/plain": {"max_tokens"}, "acme/completion": {"max_completion_tokens"}, "acme/silent": {"tools"},
		"acme/thinks": {"max_tokens", "reasoning"}, "acme/shows": {"max_tokens", "include_reasoning"},
		"anthropic/claude-test": {"max_tokens"}, "perplexity/sonar": {"max_tokens"}, "perplexity/sonar:online": {"max_tokens"},
	} {
		m := *testCatalogModels[sureDear]
		m.ID, m.SupportedParameters = id, params
		all[id] = &m
	}
	installBillabilityModels(all)(t, g)
	for id, want := range map[string]bool{
		"acme/plain": true, "acme/completion": true, "acme/silent": false, "acme/thinks": false, "acme/shows": false,
		"anthropic/claude-test": false, "perplexity/sonar": false, "perplexity/sonar:online": false, "acme/unlisted": false,
	} {
		if got := g.srv.handlers.limitIsSure("openrouter", id); got != want {
			t.Errorf("limitIsSure(%s) = %v, want %v", id, got, want)
		}
	}
}

// The org's own limit for a call counts the longest answer of a model on credits
// that may not keep max_tokens, and the refusal names the setting. A call on the
// org's own key is served as it was before.
func TestTheOrgsLimitForACallIsNamed(t *testing.T) {
	withLimit := func(usd float64) *tenant.OrgConfig {
		cfg := ownKeyConfig(nil)
		if usd > 0 {
			cfg.ManagedModels.MaxCallCostUSD = &usd
		}
		return cfg
	}
	bothShapes(t, func(t *testing.T, stream bool) {
		t.Run("credits", func(t *testing.T) {
			g := newCappedLimitGateway(t, withLimit(0.5))
			g.grant(t, "org-m", plentyMicros)
			w := g.chat(t, limitBody(limitModel, `,"max_tokens":500`, stream), nil)
			if w.Code != http.StatusPaymentRequired || errorCode(t, w) != "agent_call_cap_exceeded" || g.managed.calls() != 0 {
				t.Fatalf("HTTP %d after %d calls: %s", w.Code, g.managed.calls(), w.Body)
			}
			for _, want := range []string{"managed_models.max_call_cost_usd", "the longest answer it can write (64000 tokens)"} {
				if !strings.Contains(w.Body.String(), want) {
					t.Errorf("refusal %s does not say %q", w.Body, want)
				}
			}
		})
		for _, tc := range []struct {
			limit float64
			code  int
			sent  int
		}{{0, 200, 0}, {1, 200, 4_096}, {0.02, 200, 1_998}, {0.000001, 402, 0}} {
			t.Run(fmt.Sprintf("own key, $%g", tc.limit), func(t *testing.T) {
				g := newCappedLimitGateway(t, withLimit(tc.limit))
				in, out := 2e-6, 10e-6
				deps := *g.srv.handlers.Deps()
				listed := deps.Prices
				deps.Prices = func(providerID, model, endpointID string) (models.PriceCard, bool) {
					if providerID == "operator" {
						return models.PriceCard{Prompt: in, Completion: out, OwnKey: true}, true
					}
					return listed(providerID, model, endpointID)
				}
				g.srv.handlers.SetInjectedDeps(deps)
				w := g.chat(t, limitBody("org-model", "", stream), nil)
				if w.Code != tc.code {
					t.Fatalf("HTTP %d, want %d: %s", w.Code, tc.code, w.Body)
				}
				if tc.code != http.StatusOK {
					if errorCode(t, w) != "agent_call_cap_exceeded" || g.operator.calls() != 0 {
						t.Errorf("%d calls sent: %s", g.operator.calls(), w.Body)
					}
					return
				}
				wantLimits(t, g.operator, tc.sent)
			})
		}
	})
}

// makersAPI is an adapter that answers as its maker's own API does.
type makersAPI struct {
	providers.Provider
	vendor string
}

func (p makersAPI) OutputLimitVendor() string { return p.vendor }

// The limit that was checked is the one on the wire, in the field that each
// maker reads.
func TestTheCheckedLimitIsSentToEachMaker(t *testing.T) {
	for _, tc := range []struct {
		name, vendor, extra string
		field               []string
		make                func(id string, pc config.ProviderConfig) (providers.Provider, error)
	}{
		{"openai", "openai", `,"max_tokens":2000`, []string{"max_tokens"}, nil},
		{"openai, a limit below 0", "openai", `,"max_tokens":-1`, []string{"max_tokens"}, nil},
		{"openai, new field below 0", "openai", `,"max_completion_tokens":-1`, []string{"max_completion_tokens"}, nil},
		{"openai, new field", "openai", `,"max_completion_tokens":2000`, []string{"max_completion_tokens"}, nil},
		{"anthropic", "anthropic", `,"max_tokens":2000`, []string{"max_tokens"}, func(id string, pc config.ProviderConfig) (providers.Provider, error) { return anthropic.New(id, pc) }},
		{"gemini", "google", `,"max_tokens":2000`, []string{"generationConfig", "maxOutputTokens"}, func(id string, pc config.ProviderConfig) (providers.Provider, error) { return gemini.New(id, pc) }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := startBillingUpstream(t)
			var mu sync.Mutex
			var sent []byte
			tap := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				b, _ := io.ReadAll(r.Body)
				mu.Lock()
				defer mu.Unlock()
				sent = b
				w.WriteHeader(http.StatusBadRequest) // the answer does not matter here
			}))
			defer tap.Close()
			srv := newMaxGateway(t, up, maxOptions{})
			pc := config.ProviderConfig{BaseURL: tap.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{"gpt-cheap"}}
			if tc.make == nil {
				registerOfficialOpenAI(t, srv.handlers.registry, pc)
			} else {
				p, err := tc.make("openai", pc)
				if err != nil {
					t.Fatal(err)
				}
				srv.handlers.registry.RegisterProvider("openai", makersAPI{p, tc.vendor}, pc.Models)
			}
			maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", tc.extra, false), maxCostHdr, "0.004")
			mu.Lock()
			defer mu.Unlock()
			var at any
			if err := json.Unmarshal(sent, &at); err != nil {
				t.Fatalf("body on the wire %q: %v", sent, err)
			}
			for _, key := range tc.field {
				m, _ := at.(map[string]any)
				at = m[key]
			}
			// $0.004 pays for less than 1,000 tokens at $4 per million.
			if limit, _ := at.(float64); limit < 256 || limit >= 1000 {
				t.Errorf("%s on the wire is %v, want the lowered limit: %s", strings.Join(tc.field, "."), at, sent)
			}
		})
	}
}

// Without a maximum nothing changes, on credits and on an own key: the bytes on the
// wire, the hold, and the attempts and the answer when the provider hangs up are
// those of a gateway that has no such check.
func TestACallWithoutAMaximumIsUnchanged(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, model := range []string{"org-model", limitModel, sureCheap} {
			for _, extra := range []string{"", `,"max_tokens":777`, `,"max_completion_tokens":777`, `,"max_tokens":-1`, `,"max_completion_tokens":0`, `,"max_tokens":-1,"max_completion_tokens":100`} {
				send := func(g *managedTestGateway) (string, int64) {
					g.grant(t, "org-m", plentyMicros)
					var held int64
					g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
						if hook == hookRewriteUpstream {
							held = g.account(t, "org-m").HeldMicros
						}
					}
					up := g.managed
					if model == "org-model" {
						up = g.operator
					}
					if w := g.chat(t, limitBody(model, extra, stream), nil); w.Code != http.StatusOK {
						t.Fatalf("HTTP %d: %s", w.Code, w.Body)
					}
					return up.lastBody(), held
				}
				before, heldBefore := send(newLimitGateway(t, ownKeyConfig(nil)))
				after, heldAfter := send(newCappedLimitGateway(t, ownKeyConfig(nil)))
				if before != after || before == "" || heldBefore != heldAfter {
					t.Errorf("%s%s: sent %s and held %d, want %s and %d", model, extra, after, heldAfter, before, heldBefore)
				}
			}
			hangUps := func(gateway func(*testing.T, *tenant.OrgConfig) *managedTestGateway) string {
				cfg := ownKeyConfig(nil)
				cfg.Routing.Retry = &tenant.RetryConfig{Enabled: true, MaxRetries: 20, OnStatusCodes: []int{http.StatusBadGateway}, InitialDelay: "1ms", MaxDelay: "1ms"}
				g := gateway(t, cfg)
				g.grant(t, "org-m", plentyMicros)
				up := g.managed
				if model == "org-model" {
					up = g.operator
				}
				answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
					w.Header().Set("Content-Length", "1000")
					_, _ = w.Write([]byte("{"))
					w.(http.Flusher).Flush()
					panic(http.ErrAbortHandler)
				})
				up.responseWith.Store(&answer)
				up.streamWith.Store(&answer)
				w := g.chat(t, limitBody(model, "", stream), nil)
				return fmt.Sprintf("HTTP %d %s after %d calls", w.Code, errorCode(t, w), up.calls())
			}
			before := hangUps(func(t *testing.T, cfg *tenant.OrgConfig) *managedTestGateway { return newLimitGateway(t, cfg) })
			if after := hangUps(newCappedLimitGateway); before != after {
				t.Errorf("%s, the provider hangs up: %s, want %s", model, after, before)
			}
			// The record of attempts has room for 16 that can cost credits. One on an own
			// key can be left out of it.
			first, last := "HTTP 402", "after 16 calls"
			if model == "org-model" {
				first, last = "HTTP 502", "after 21 calls"
			}
			if !strings.HasPrefix(before, first) || !strings.HasSuffix(before, last) {
				t.Errorf("%s, the provider hangs up: %s, want %s %s", model, before, first, last)
			}
		}
	})
}

// A long prompt leaves less room for the answer than the model can write. A
// maximum that pays for the longest answer sends the call as it goes without one,
// and a lower one never sends a limit that does not fit beside the prompt.
func TestAMaximumLeavesRoomForALongPrompt(t *testing.T) {
	const window = 1_000_000
	send := func(t *testing.T, words int, headers map[string]string) (int, []int) {
		g := newRunLimitGateway(t, ownKeyConfig(nil), redisstate.NewAgentBudgetStore(r7AgentRedis(t, t.Name()), t.Name()))
		listSureLimits(t, g)
		g.grant(t, "org-m", plentyMicros)
		body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":%q}]}`, sureCheap, strings.Repeat("word ", words))
		w := g.chat(t, body, headers)
		return w.Code, g.managed.limits()
	}
	for _, words := range []int{600_000, 720_000, 768_000, 780_000, 792_000} { // about 1.25 tokens each by the estimate
		t.Run(fmt.Sprint(words), func(t *testing.T) {
			plainCode, plain := send(t, words, nil)
			code, capped := send(t, words, map[string]string{maxCostHdr: "900.000000"})
			t.Logf("without a maximum HTTP %d %v, with a high one HTTP %d %v", plainCode, plain, code, capped)
			if code != plainCode || fmt.Sprint(capped) != fmt.Sprint(plain) {
				t.Errorf("a high maximum: HTTP %d, limits %v, want HTTP %d and %v", code, capped, plainCode, plain)
			}
			_, inRun := send(t, words, map[string]string{"x-agentcc-run-id": fmt.Sprint("r", words), "x-agentcc-budget-usd": "900.000000"})
			if len(plain) == 1 && plain[0] > 0 && len(inRun) == 1 && inRun[0] > max(plain[0], 256) {
				t.Errorf("in a run the limit is %v, more than %v without one", inRun, plain)
			}
		})
	}
}

// A maximum that does not pay for the longest answer sends a limit. When the prompt
// leaves no known room in the context, that is the lowest limit: a provider refuses
// one that does not fit beside the prompt.
func TestAMaximumBesideALongPromptSendsTheLowestLimit(t *testing.T) {
	body := fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":%q}]}`, sureDear, strings.Repeat("word ", 760_000))
	lowest := 0
	for _, usd := range []float64{5, 5.3, 5.5, 5.8, 6.2, 6.8, 7.5, 9} {
		g := newCappedLimitGateway(t, ownKeyConfig(nil))
		listSureLimits(t, g)
		g.grant(t, "org-m", plentyMicros)
		w := g.chat(t, body, map[string]string{maxCostHdr: usdHeader(usd)})
		limits := g.managed.limits()
		t.Logf("maximum $%.4f: HTTP %d %v", usd, w.Code, limits)
		if w.Code != http.StatusOK {
			continue
		}
		if len(limits) != 1 || (limits[0] != 256 && limits[0] != 0) {
			t.Errorf("maximum $%.4f: limits %v, want 256, or none when the longest answer is paid", usd, limits)
		} else if limits[0] == 256 {
			lowest++
		}
	}
	if lowest == 0 {
		t.Error("no maximum between the price of the prompt and that of the longest answer was tried")
	}
}

// The credits hold the estimate of a prompt, also for the part above the model's
// context. A maximum counts it at every limit that it tries, so the hold stays
// under the maximum.
func TestTheHoldOfAPromptAboveTheContextStaysUnderTheMaximum(t *testing.T) {
	served := 0
	for _, share := range []float64{1.001, 1.01, 1.05, 1.2, 1.5} {
		g := newCappedLimitGateway(t, managedOptIn())
		listSureLimits(t, g)
		g.grant(t, "org-m", plentyMicros)
		var held int64
		g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
			if hook == hookRewriteUpstream {
				held = g.account(t, "org-m").HeldMicros
			}
		}
		const window, price = 1_000_000, 5 * 1.05 // of sureDear, micros for a prompt token
		body := fmt.Sprintf(`{"model":%q,"max_tokens":60000,"messages":[{"role":"user","content":%q}]}`, sureDear, strings.Repeat("word ", 900_000))
		maximum := share * window * price
		start := time.Now()
		w := g.chat(t, body, map[string]string{maxCostHdr: usdHeader(maximum / 1e6)})
		t.Logf("maximum %.0f: HTTP %d, held %d, limits %v, %v", maximum, w.Code, held, g.managed.limits(), time.Since(start))
		if w.Code == http.StatusOK {
			served++
		}
		if float64(held) > maximum {
			t.Errorf("held %d with a maximum of %.0f", held, maximum)
		}
	}
	if served == 0 {
		t.Error("no call was served")
	}
}

// A model that may not keep the limit counts with its longest answer beside the whole
// estimate of such a prompt, whatever limit the call sends.
func TestALongPromptCountsBesideTheLongestAnswer(t *testing.T) {
	// The estimate of the prompt and 64,000 tokens cost 7,822,537; the context and them 6,930,000.
	for maximum, want := range map[string]int{"7.400000": http.StatusPaymentRequired, "7.900000": http.StatusOK} {
		g := newCappedLimitGateway(t, managedOptIn())
		g.grant(t, "org-m", plentyMicros)
		body := fmt.Sprintf(`{"model":%q,"max_tokens":100,"messages":[{"role":"user","content":%q}]}`, sureDear, strings.Repeat("word ", 900_000))
		w := g.chat(t, body, map[string]string{maxCostHdr: maximum})
		if w.Code != want || (g.managed.calls() > 0) != (want == http.StatusOK) {
			t.Errorf("maximum $%s: HTTP %d after %d calls, want %d: %.300s", maximum, w.Code, g.managed.calls(), want, w.Body)
		}
	}
}

// A credit call that ends without an answer is charged the estimate of its hold,
// also for a prompt above the context. That is not more than the maximum.
func TestAHangUpAfterALongPromptIsChargedUnderTheMaximum(t *testing.T) {
	g := newCappedLimitGateway(t, managedOptIn())
	listSureLimits(t, g)
	g.grant(t, "org-m", plentyMicros)
	answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
		w.Header().Set("Content-Length", "1000")
		_, _ = w.Write([]byte("{"))
		w.(http.Flusher).Flush()
		panic(http.ErrAbortHandler)
	})
	g.managed.responseWith.Store(&answer)
	const maximum = 7_000_000 // the context and 60,000 tokens cost 6,825,000, the estimate of the prompt and them 7,717,537
	body := fmt.Sprintf(`{"model":%q,"max_tokens":60000,"messages":[{"role":"user","content":%q}]}`, sureDear, strings.Repeat("word ", 900_000))
	w := g.chat(t, body, map[string]string{maxCostHdr: usdHeader(maximum / 1e6)})
	charged := g.account(t, "org-m").SpentMicros
	t.Logf("HTTP %d, limits %v, charged %d", w.Code, g.managed.limits(), charged)
	if g.managed.calls() != 1 || charged <= 0 || charged > maximum {
		t.Errorf("%d calls, charged %d, want one call and a charge of at most %d", g.managed.calls(), charged, int64(maximum))
	}
}

// The organization's maximum for calls on credits needs no refusal of its own on
// an async call: no key gets an async call as far as the credits.
func TestAnAsyncCallDoesNotReachTheCredits(t *testing.T) {
	g := newCappedLimitGateway(t, ownKeyConfig(nil))
	usd := 0.5
	cfg := *g.tenants.Get("org-m")
	mm := *cfg.ManagedModels
	mm.MaxCallCostUSD = &usd
	cfg.ManagedModels = &mm
	g.tenants.Set("org-m", &cfg)
	g.grant(t, "org-m", plentyMicros)
	for keyType, want := range map[string]string{"internal": "model_not_found", "managed": "deferred_run_unavailable", "byok": "deferred_run_unavailable", "": "deferred_run_unavailable"} {
		key := "sk-async-" + keyType
		g.srv.handlers.keyStore.LoadFromHashes([]auth.SyncedKey{{ID: "k" + keyType, Name: "k" + keyType, Owner: "t", KeyType: keyType, KeyHash: auth.HashKey(key),
			Metadata: map[string]string{"org_id": "org-m", "key_type": keyType}}})
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(limitBody(limitModel, `,"max_tokens":50`, false)))
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("x-agentcc-async", "true")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		if code := errorCode(t, w); w.Code < 400 || code != want {
			t.Errorf("key type %q: HTTP %d %s, want %s", keyType, w.Code, code, want)
		}
	}
	if g.managed.calls() != 0 {
		t.Errorf("%d calls on credits, want none", g.managed.calls())
	}
}

// A caller can send any max_tokens. The estimate of so many tokens is a very large
// number, and the limit that goes out is still the one that the maximum pays for.
func TestAHugeLimitGetsWhatTheMaximumPaysFor(t *testing.T) {
	card := models.PriceCard{Prompt: 5e-6, Completion: 25e-6} // sureDear
	// The estimate rises by 26.25 micros for a token. That rise times the tokens is
	// just under 2^63 here.
	edge := int(math.Sqrt(math.MaxInt64 / 26.25))
	for _, tc := range []struct {
		name    string
		words   int
		maximum float64
	}{
		{"a short prompt", 1, 0.5}, {"a prompt above the context", 900_000, 6.3},
	} {
		send := func(maxTokens int) (code, limit int, held int64, req *models.ChatCompletionRequest) {
			g := newCappedLimitGateway(t, managedOptIn())
			listSureLimits(t, g)
			g.grant(t, "org-m", plentyMicros)
			g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
				if hook == hookRewriteUpstream {
					seen := *rc.Request
					held, req = g.account(t, "org-m").HeldMicros, &seen
				}
			}
			w := g.chat(t, fmt.Sprintf(`{"model":%q,"max_tokens":%d,"messages":[{"role":"user","content":%q}]}`,
				sureDear, maxTokens, strings.Repeat("word ", tc.words)), map[string]string{maxCostHdr: usdHeader(tc.maximum)})
			if limits := g.managed.limits(); len(limits) == 1 {
				limit = limits[0]
			}
			return w.Code, limit, held, req
		}
		_, usual, _, _ := send(60_000)
		if usual <= 256 || usual >= 60_000 {
			t.Fatalf("%s: limit %d for 60,000 tokens, want a lower one", tc.name, usual)
		}
		for _, maxTokens := range []int{edge - 1, edge + 1, 2_000_000_000, math.MaxInt64} {
			t.Run(fmt.Sprintf("%s/%d", tc.name, maxTokens), func(t *testing.T) {
				code, limit, held, req := send(maxTokens)
				if code != http.StatusOK || req == nil {
					t.Fatalf("HTTP %d, limit %d, want a served call with a lower limit", code, limit)
				}
				estimate := billing.EstimateWorstCaseMicros(req, card, 500, limit)
				t.Logf("HTTP %d, limit %d (%d for 60,000 tokens), held %d, estimate at the limit %d", code, limit, usual, held, estimate)
				if most := int64(tc.maximum * 1e6); held <= 0 || held > most || estimate > most {
					t.Errorf("held %d, estimate %d, want at most %d", held, estimate, most)
				}
				if limit < usual-5 || limit > usual { // the digits of max_tokens count in the prompt
					t.Errorf("limit %d, want about %d as for 60,000 tokens", limit, usual)
				}
			})
		}
	}
}
