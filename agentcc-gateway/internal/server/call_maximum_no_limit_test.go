package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"reflect"
	"runtime/debug"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Calls that set no output limit, or one of 0 or below, under a maximum.

// breaksOff starts an answer and closes the connection.
func breaksOff(w http.ResponseWriter, r *http.Request, model string) {
	w.Header().Set("Content-Length", "1000")
	if r.Header.Get("Accept") == "text/event-stream" {
		w.Header().Set("Content-Type", "text/event-stream")
	}
	_, _ = fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"}}]}\n\n", model)
	w.(http.Flusher).Flush()
	panic(http.ErrAbortHandler)
}

// noLimitCall is what a call did.
type noLimitCall struct {
	code    int
	limits  []int  // sent, one for each attempt
	body    string // of the last attempt, as sent
	header  string
	held    int64 // by the credits, during the last attempt
	charged int64
}

// noLimitCase is one gateway for one call to a model on credits.
type noLimitCase struct {
	under  string  // what sets the maximum: call, organization, run or stored run
	usd    float64 // the maximum
	event  string  // answer, hang-up, retry or fallback
	stream bool
}

func (c noLimitCase) send(t *testing.T, extra string) (noLimitCall, redisstate.AgentBudgetState) {
	t.Helper()
	cfg, headers, model := ownKeyConfig(map[string][]string{sureCheap: {sureDear}}), map[string]string{}, sureDear
	cfg.Routing.Retry = &tenant.RetryConfig{Enabled: c.event == "retry", MaxRetries: 1, OnStatusCodes: []int{http.StatusBadGateway}, InitialDelay: "1ms", MaxDelay: "1ms"}
	prefix := fmt.Sprintf("test:no-limit:%s:%d:", t.Name(), time.Now().UnixNano())
	store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
	switch c.under {
	case "call":
		headers[maxCostHdr] = usdHeader(c.usd)
	case "organization":
		cfg.ManagedModels.MaxCallCostUSD = &c.usd
	case "run":
		headers["x-agentcc-run-id"], headers["x-agentcc-budget-usd"] = "r", usdHeader(c.usd)
	case "stored run":
		headers["x-agentcc-run-id"] = "r"
		if _, err := store.Reserve(context.Background(), "org-m", "r", "first", 0, int64(c.usd*1e6), time.Hour, time.Hour); err != nil {
			t.Fatal(err)
		}
	}
	g := newRunLimitGateway(t, cfg, store)
	listSureLimits(t, g)
	g.grant(t, "org-m", plentyMicros)
	if c.event == "fallback" {
		model = sureCheap
		g.managed.failFor.Store(sureCheap, http.StatusServiceUnavailable)
	}
	if c.event != "answer" {
		var calls atomic.Int32
		script := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
			if calls.Add(1) == 1 && c.event == "retry" {
				w.WriteHeader(http.StatusBadGateway)
				return
			}
			breaksOff(w, r, model)
		})
		g.managed.responseWith.Store(&script)
		g.managed.streamWith.Store(&script)
	}
	var out noLimitCall
	g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
		if hook == hookRewriteUpstream {
			out.held = g.account(t, "org-m").HeldMicros
		}
	}
	w := g.chat(t, limitBody(model, extra, c.stream), headers)
	run, err := store.Peek(context.Background(), "org-m", "r")
	if err != nil {
		t.Fatal(err)
	}
	after := g.account(t, "org-m")
	if after.HeldMicros != 0 || run.HeldMicros != 0 {
		t.Errorf("after the call the credits hold %d and the run %d", after.HeldMicros, run.HeldMicros)
	}
	out.code, out.limits, out.header, out.charged = w.Code, g.managed.limits(), w.Header().Get(clampedHeader), after.SpentMicros
	out.body = g.managed.lastBody()
	return out, run
}

// A provider gets no limit of 0 or below under a maximum: the call is the same as one
// without a limit, also when it is sent again and when nobody answers it.
func TestALimitOfZeroOrBelowCountsAsNoLimitUnderAMaximum(t *testing.T) {
	var none []string
	for _, n := range []int{0, -1, math.MinInt64} {
		none = append(none, fmt.Sprintf(`,"max_tokens":%d`, n), fmt.Sprintf(`,"max_completion_tokens":%d`, n), fmt.Sprintf(`,"max_tokens":%d,"max_completion_tokens":%d`, n, n))
	}
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, under := range []string{"call", "organization", "run"} {
			for _, usd := range []float64{0.02, 5} { // less than the longest answer costs, and more
				for _, event := range []string{"answer", "hang-up", "retry", "fallback"} {
					t.Run(fmt.Sprintf("%s/$%g/%s", under, usd, event), func(t *testing.T) {
						c := noLimitCase{under, usd, event, stream}
						want, _ := c.send(t, "")
						t.Logf("without a limit: %+v", want)
						if len(want.limits) == 0 || want.limits[len(want.limits)-1] < 256 {
							t.Errorf("limits sent %v, want one of at least 256", want.limits)
						}
						for _, extra := range none {
							got, _ := c.send(t, extra)
							if !reflect.DeepEqual(got, want) {
								t.Errorf("%s: %+v, without a limit %+v", extra, got, want)
							}
							if got.charged > int64(usd*1e6) && event != "answer" { // the mock reports a fixed price
								t.Errorf("%s: charged %d with a maximum of $%g", extra, got.charged, usd)
							}
						}
					})
				}
			}
		}
	})
}

// besideALimit is a call with limit in one field, and the same with 0 or below in the
// other field too.
func besideALimit(limit int) map[string][]string {
	const old, current = `,"max_tokens":%d`, `,"max_completion_tokens":%d`
	calls := map[string][]string{}
	for _, f := range [][2]string{{old, current}, {current, old}} {
		alone := fmt.Sprintf(f[0], limit)
		calls[alone] = []string{alone + fmt.Sprintf(f[1], 0), alone + fmt.Sprintf(f[1], -1)}
	}
	return calls
}

// Under a maximum a field of 0 or below beside a limit is not sent: a provider that
// reads only that field would keep no limit. Each attempt is the same as with the
// limit alone, when the limit fits and when it is lowered.
func TestAFieldOfZeroOrBelowBesideALimitIsNotSent(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, under := range []string{"call", "organization", "run"} {
			for limit, usd := range map[int]float64{300: 5, 60_000: 0.02} {
				for _, event := range []string{"answer", "hang-up", "retry", "fallback"} {
					t.Run(fmt.Sprintf("credits/%s/%d/%s", under, limit, event), func(t *testing.T) {
						c := noLimitCase{under, usd, event, stream}
						for alone, pairs := range besideALimit(limit) {
							want, _ := c.send(t, alone)
							if n := len(want.limits); n == 0 || want.limits[n-1] < 256 || (want.limits[n-1] < limit) != (limit == 60_000) {
								t.Errorf("%s: %+v", alone, want)
							}
							for _, extra := range pairs {
								if got, _ := c.send(t, extra); !reflect.DeepEqual(got, want) {
									t.Errorf("%s: %+v, with the limit alone %+v", extra, got, want)
								}
							}
						}
					})
				}
			}
		}
		for _, maker := range []struct {
			name, vendor string
			make         func(id string, pc config.ProviderConfig) (providers.Provider, error)
		}{
			{"openai", "openai", nil},
			{"anthropic", "anthropic", func(id string, pc config.ProviderConfig) (providers.Provider, error) { return anthropic.New(id, pc) }},
			{"gemini", "google", func(id string, pc config.ProviderConfig) (providers.Provider, error) { return gemini.New(id, pc) }},
		} {
			for limit, usd := range map[int]float64{300: 1, 5_000: 0.012} {
				for _, event := range []string{"answer", "retry", "fallback"} {
					t.Run(fmt.Sprintf("%s/%d/%s", maker.name, limit, event), func(t *testing.T) {
						send := func(extra string) (bodies []string) {
							var mu sync.Mutex
							tap := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
								b, _ := io.ReadAll(r.Body)
								mu.Lock()
								defer mu.Unlock()
								if bodies = append(bodies, string(b)); len(bodies) == 1 && event != "answer" {
									w.WriteHeader(http.StatusBadGateway)
									return
								}
								w.WriteHeader(http.StatusBadRequest) // the answer does not matter here
							}))
							defer tap.Close()
							o := maxOptions{}
							switch event {
							case "retry":
								o.retries = 1
							case "fallback":
								o.fallbacks = map[string][]string{"gpt-cheap": {"gpt-dear"}}
							}
							srv := newMaxGateway(t, startBillingUpstream(t), o)
							pc := config.ProviderConfig{BaseURL: tap.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{"gpt-cheap", "gpt-dear"}}
							if maker.make == nil {
								registerOfficialOpenAI(t, srv.handlers.registry, pc)
							} else {
								p, err := maker.make("openai", pc)
								if err != nil {
									t.Fatal(err)
								}
								srv.handlers.registry.RegisterProvider("openai", makersAPI{p, maker.vendor}, pc.Models)
							}
							maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", extra, stream), maxCostHdr, usdHeader(usd))
							mu.Lock()
							defer mu.Unlock()
							return bodies
						}
						attempts := 2
						if event == "answer" {
							attempts = 1
						}
						for alone, pairs := range besideALimit(limit) {
							want := send(alone)
							if len(want) != attempts || strings.Contains(want[0], fmt.Sprintf(":%d", limit)) != (limit == 300) {
								t.Errorf("%s: sent %q, want %d attempts", alone, want, attempts)
							}
							for _, extra := range pairs {
								if got := send(extra); !reflect.DeepEqual(got, want) {
									t.Errorf("%s: sent %q, with the limit alone %q", extra, got, want)
								}
							}
						}
					})
				}
			}
		}
	})
}

// On Messages too, a provider gets no limit of 0 or below under a maximum.
func TestALimitOfZeroOrBelowOnMessagesUnderAMaximum(t *testing.T) {
	for _, n := range []int{0, -1, math.MinInt64} {
		for _, usd := range []float64{0.02, 5} {
			g := newCappedLimitGateway(t, managedOptIn())
			listSureLimits(t, g)
			g.grant(t, "org-m", plentyMicros)
			req := httptest.NewRequest(http.MethodPost, "/v1/messages", strings.NewReader(fmt.Sprintf(`{"model":%q,"max_tokens":%d,"messages":[{"role":"user","content":"hi"}]}`, sureDear, n)))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set(maxCostHdr, usdHeader(usd))
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, req)
			limits := g.managed.limits()
			t.Logf("max_tokens %d, maximum $%g: HTTP %d, limits %v", n, usd, w.Code, limits)
			if len(limits) > 0 && (limits[0] < 256 || float64(sureMost(limits[0])) > usd*1e6) {
				t.Errorf("max_tokens %d: limits sent %v with a maximum of $%g", n, limits, usd)
			}
		}
	}
}

// A run without room for the usual limit lowers a call that sets none, as it lowers
// one with a high limit. Below 256 tokens the run refuses both.
func TestARunLowersACallWithoutALimit(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, under := range []string{"run", "stored run"} {
			for _, tokens := range []int{100, 400, 1_000, 3_700, 4_200} { // that the run has room for, with those that a short prompt can count as
				for _, event := range []string{"answer", "hang-up"} {
					t.Run(fmt.Sprintf("%s/%d/%s", under, tokens, event), func(t *testing.T) {
						room := sureMost(tokens)
						c := noLimitCase{under, float64(room) / 1e6, event, stream}
						got, run := c.send(t, "")
						high, _ := c.send(t, `,"max_tokens":60000`)
						t.Logf("room %d: %+v, run %+v, with a high limit %+v", room, got, run, high)
						if tokens < 256 {
							if got.code != http.StatusPaymentRequired || len(got.limits) != 0 || high.code != got.code {
								t.Errorf("HTTP %d after %d calls, with a high limit HTTP %d, want a 402 and no call", got.code, len(got.limits), high.code)
							}
							return
						}
						if len(got.limits) != 1 || got.limits[0] < 256 || got.limits[0] > min(tokens, 4_096) {
							t.Fatalf("HTTP %d, limits %v, want one call for at most %d tokens", got.code, got.limits, min(tokens, 4_096))
						}
						if got.code == http.StatusOK && got.header != fmt.Sprint(got.limits[0]) {
							t.Errorf("%s = %q, want %d", clampedHeader, got.header, got.limits[0])
						}
						if tokens < 4_096 && (len(high.limits) != 1 || high.limits[0]-got.limits[0] > 5 || got.limits[0]-high.limits[0] > 5) {
							t.Errorf("limits %v, with a high limit %v, want about the same", got.limits, high.limits)
						}
						if got.held > room || (event != "answer" && (got.charged > room || run.SpentMicros > room)) {
							t.Errorf("held %d, charged %d, the run counts %d, want at most %d", got.held, got.charged, run.SpentMicros, room)
						}
					})
				}
			}
		}
	})
}

// A run without a budget holds a call on credits at the limit that its maximum leaves.
func TestARunWithoutABudgetHoldsTheLimitThatIsSent(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		const maximum = 20_000 // micros; 60,000 tokens cost 1,575,000
		prefix := fmt.Sprintf("test:no-limit:%s:%d:", t.Name(), time.Now().UnixNano())
		store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
		g := newRunLimitGateway(t, managedOptIn(), store)
		listSureLimits(t, g)
		g.grant(t, "org-m", plentyMicros)
		var held int64
		g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
			if hook == hookRewriteUpstream {
				run, err := store.Peek(context.Background(), "org-m", "r")
				if err != nil {
					t.Error(err)
				}
				held = run.HeldMicros
			}
		}
		w := g.chat(t, limitBody(sureDear, `,"max_tokens":60000`, stream), map[string]string{"x-agentcc-run-id": "r", maxCostHdr: usdHeader(maximum / 1e6)})
		if limits := g.managed.limits(); w.Code != http.StatusOK || len(limits) != 1 || held < sureMost(limits[0]) || held > maximum {
			t.Errorf("HTTP %d, limits %v, the run held %d, want the price of that limit and at most %d", w.Code, limits, held, maximum)
		}
	})
}

// passed counts the calls that got all their holds, and calls then after each.
type passed struct {
	atomic.Int32
	then func()
}

func (*passed) Name() string  { return "passed" }
func (*passed) Priority() int { return 511 } // after the credits
func (p *passed) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.Add(1)
	if p.then != nil {
		p.then()
	}
	return pipeline.ResultContinue()
}

func (*passed) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// The run gets room after a call took its hold, so the attempt asks for a higher
// limit, and another call takes the room first. The attempt is then sent with the
// limit that its first hold pays for.
func TestAnAttemptIsSentOnTheHoldThatItsCallHas(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, extra := range []string{"", `,"max_tokens":60000`} {
			t.Run(extra, func(t *testing.T) {
				const limit, others, room, more = 500_000, 440_000, 60_000, 20_000 // micros
				ctx, prefix := context.Background(), fmt.Sprintf("test:no-limit:%s:%d:", t.Name(), time.Now().UnixNano())
				store := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix)
				hold := func(id string, micros int64) {
					if st, err := store.Reserve(ctx, "org-m", "r", id, micros, limit, time.Hour, time.Hour); err != nil || st.Status != redisstate.AgentBudgetOK {
						t.Errorf("hold %s: %+v, %v", id, st, err)
					}
				}
				hold("other", others)
				g := newRunLimitGateway(t, managedOptIn(), store, &passed{then: func() {
					if _, err := store.Void(ctx, "org-m", "r", "other", time.Hour); err != nil {
						t.Error(err)
					}
					hold("the rest of other", others-more)
				}})
				listSureLimits(t, g)
				g.grant(t, "org-m", plentyMicros)
				var taken atomic.Bool
				rb, _ := runBudgets.Load(g.srv.handlers)
				rb.(*agentbudget.Plugin).UseModelFacts(func(rc *models.RequestContext, providerID, model string) agentbudget.ModelFacts {
					// holdMore has read the room, and has not taken it yet.
					if strings.Contains(string(debug.Stack()), ".holdMore(") && taken.CompareAndSwap(false, true) {
						hold("another", more)
					}
					return g.srv.handlers.ModelFacts(rc, providerID, model)
				})
				w := g.chat(t, limitBody(sureDear, extra, stream), map[string]string{"x-agentcc-run-id": "r"})
				limits := g.managed.limits()
				run, err := store.Peek(ctx, "org-m", "r")
				t.Logf("HTTP %d, limits %v, run %+v, %v", w.Code, limits, run, err)
				if !taken.Load() {
					t.Fatal("the attempt did not ask the run for more")
				}
				if w.Code != http.StatusOK || len(limits) != 1 || limits[0] < 256 || sureMost(limits[0]) > room {
					t.Errorf("HTTP %d, limits %v, want one call within the %d that it holds: %s", w.Code, limits, room, w.Body)
				}
				if run.HeldMicros != others {
					t.Errorf("the run holds %d after the call, want the %d of the others", run.HeldMicros, others)
				}
			})
		}
	})
}

// Calls on credits of one run at the same time never spend more than its budget, and
// a call that has its holds is sent.
func TestParallelCallsOnCreditsStayUnderTheLimitOfTheirRun(t *testing.T) {
	for _, extra := range []string{"", `,"max_tokens":60000`} {
		for _, share := range []float64{1, 0.01} { // of the limit that is sent, as the answer
			t.Run(fmt.Sprintf("%s/%g", extra, share), func(t *testing.T) {
				prefix := fmt.Sprintf("test:no-limit:%s:%d:", t.Name(), time.Now().UnixNano())
				store, held := redisstate.NewAgentBudgetStore(r7AgentRedis(t, prefix), prefix), &passed{}
				g := newRunLimitGateway(t, managedOptIn(), store, held)
				listSureLimits(t, g)
				g.grant(t, "org-m", plentyMicros)
				script := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
					var req models.ChatCompletionRequest
					raw, _ := io.ReadAll(r.Body)
					_ = json.Unmarshal(raw, &req)
					out := int(share * float64(billing.OutputCap(&req, 1_000_000)))
					usage := fmt.Sprintf(`{"prompt_tokens":8,"completion_tokens":%d,"total_tokens":%d,"cost":%g}`, out, out+8, 8*5e-6+float64(out)*25e-6)
					if req.Stream {
						w.Header().Set("Content-Type", "text/event-stream")
						_, _ = fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":\"stop\"}]}\n\n"+
							"data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[],\"usage\":%s}\n\ndata: [DONE]\n\n", model, model, usage)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					_, _ = fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":%s}`, model, usage)
				})
				g.managed.responseWith.Store(&script)
				g.managed.streamWith.Store(&script)
				const limit = 500_000 // micros: four calls of 4,096 tokens and a part of one
				var wg sync.WaitGroup
				var served, refused atomic.Int32
				for i := range 40 {
					wg.Go(func() {
						w := g.chat(t, limitBody(sureDear, extra, i%2 == 0), map[string]string{"x-agentcc-run-id": "many", "x-agentcc-budget-usd": usdHeader(limit / 1e6)})
						switch {
						case w.Code == http.StatusOK:
							served.Add(1)
						case w.Code == http.StatusPaymentRequired && errorCode(t, w) == "agent_budget_exhausted":
							refused.Add(1)
						default:
							t.Errorf("HTTP %d: %s", w.Code, w.Body)
						}
					})
				}
				wg.Wait()
				run, err := store.Peek(context.Background(), "org-m", "many")
				if err != nil {
					t.Fatal(err)
				}
				credits := g.account(t, "org-m")
				t.Logf("%d served, %d refused, %d had their holds, limits %v, run %+v, credits spent %d", served.Load(), refused.Load(), held.Load(), g.managed.limits(), run, credits.SpentMicros)
				if served.Load() == 0 || run.SpentMicros > limit || credits.SpentMicros > limit || run.HeldMicros != 0 || credits.HeldMicros != 0 {
					t.Errorf("%d served, run %+v, credits %+v, want at most %d spent and nothing held", served.Load(), run, credits, limit)
				}
				if served.Load() != held.Load() {
					t.Errorf("%d of the %d calls with holds were served", served.Load(), held.Load())
				}
			})
		}
	}
}
