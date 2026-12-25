package budget

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/storetest"
)

// A budget in the config file knows a model by the last part of its name: a
// limit holds however much of the path the limit and the call give.

func spellings(model string) []string {
	return []string{model, "maker/" + model, "openrouter/maker/" + model, "a/b/c/" + model}
}

func TestNodeLimitHoldsForEverySpelling(t *testing.T) {
	for _, limit := range spellings("llama") {
		for _, call := range spellings("llama") {
			t.Run(limit+" limits "+call, func(t *testing.T) {
				onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
					cfg := keyLevel(routedLevel(100, map[string]float64{limit: 5}))

					g := gateways(cfg, 6)
					refuse(t, g[0], routedCall(call, call))

					g = gateways(cfg, 3)
					running := admit(t, g[0], routedCall(call, call))
					refuse(t, g[1], routedCall(call, call))
					running.RunFinalizers()
					settle(g[0], admit(t, g[1], routedCall(call, call)), "5")
					err := refuse(t, g[1], routedCall(call, call))
					if !strings.Contains(err.Message, "$5.00 of $5.00") {
						t.Errorf("refusal %q, want the recorded cost as the reason", err.Message)
					}
					// A fallback to the model is held to the same limit.
					if g[1].CheckHop(context.Background(), routedCall("other", "other"), "", call) == nil {
						t.Error("a fallback to the model with its limit spent was admitted")
					}
					admit(t, g[1], routedCall("maker/other", "maker/other"))
				})
			})
		}
	}
}

// Two makers whose model names end the same share the limit, the lower one.
func TestNodeLimitIsSharedByTheSameLastPart(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		g := gateways(keyLevel(routedLevel(100, map[string]float64{"r/one/llama": 5, "r/two/llama": 50})), 3)
		settle(g[0], admit(t, g[0], routedCall("r/one/llama", "r/one/llama")), "3")
		refuse(t, g[1], routedCall("r/two/llama", "r/two/llama"))
	})
}

// A Bedrock ARN is one name as a whole: the same profile in another region has
// its own limit.
func TestNodeLimitKeepsAnArnWhole(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		const east, west = "arn:aws:bedrock:us-east-1:1:inference-profile/llama", "arn:aws:bedrock:us-west-2:1:inference-profile/llama"
		g := gateways(keyLevel(routedLevel(100, map[string]float64{east: 5})), 3)
		settle(g[0], admit(t, g[0], routedCall(east, east)), "5")
		refuse(t, g[1], routedCall(east, east))
		admit(t, g[1], routedCall(west, west))
	})
}

// Until the spend is read back at a start, a call waits for a level with a limit
// on its model, whatever spelling the limit and the call use. So does a fallback
// to the model. A model without a limit is served.
func TestCallsWaitForTheSpendReadBackInEverySpelling(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		for _, limit := range spellings("llama") {
			cfg := keyLevel(routedLevel(0, map[string]float64{limit: 5}))
			for _, call := range spellings("llama") {
				p := gateways(cfg, 1)[0]
				ways := map[string]func() *models.APIError{
					"call": func() *models.APIError { return p.ProcessRequest(context.Background(), routedCall(call, call)).Error },
					"fallback": func() *models.APIError {
						return p.CheckHop(context.Background(), routedCall("other", "other"), "", call)
					},
				}
				p.RequireSpendSeed()
				for way, try := range ways {
					if err := try(); err == nil || err.Status != http.StatusServiceUnavailable || err.Code != "budget_state_unavailable" {
						t.Errorf("limit on %s, %s of %s before the spend is read: %v, want 503 budget_state_unavailable", limit, way, call, err)
					}
				}
				admit(t, p, routedCall("maker/other", "maker/other"))
				if err := p.CheckHop(context.Background(), routedCall("third", "third"), "", "maker/other"); err != nil {
					t.Errorf("limit on %s, a fallback to another model: %v, want it served", limit, err)
				}
				p.MarkSpendSeeded()
				for way, try := range ways {
					if err := try(); err != nil {
						t.Errorf("limit on %s, %s of %s after the spend is read: %v, want it served", limit, way, call, err)
					}
				}
			}
		}
	})
}

// An alias call with limits on both models. Where the cost filled the limit of
// the model asked for, a longer name of either does not move it away.
func TestAliasCostStaysOnTheLimitItFills(t *testing.T) {
	for _, tc := range []struct {
		name, askedLimit, sentLimit, asked, sent string
		fills                                    string
	}{
		{"short names", "asked", "sent", "asked", "sent", "sent"},
		{"sent with its provider", "asked", "sent", "asked", "openrouter/sent", "sent"},
		{"sent with a longer path", "asked", "sent", "asked", "openrouter/maker/sent", "asked"},
		{"limit and sent with a longer path", "asked", "openrouter/maker/sent", "maker/asked", "openrouter/maker/sent", "asked"},
		{"only the sent model limited", "", "openrouter/maker/sent", "asked", "sent", "sent"},
		{"only the asked model limited", "openrouter/maker/asked", "", "openrouter/maker/asked", "sent", "asked"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
				for _, low := range []string{"asked", "sent"} {
					limits := map[string]float64{tc.askedLimit: 100, tc.sentLimit: 100}
					limits[map[string]string{"asked": tc.askedLimit, "sent": tc.sentLimit}[low]] = 5
					delete(limits, "")
					want := low == tc.fills

					// Held while the first call runs, and booked when it ends.
					g := gateways(keyLevel(routedLevel(1000, limits)), 3)
					first := admit(t, g[0], routedCall(tc.asked, tc.sent))
					if got := g[1].ProcessRequest(context.Background(), routedCall(tc.asked, tc.sent)).Error != nil; got != want {
						t.Errorf("$5 on %s, a call of $3 runs: second refused = %t, want %t", low, got, want)
					}
					settle(g[0], first, "5")
					if got := g[0].ProcessRequest(context.Background(), routedCall(tc.asked, tc.sent)).Error != nil; got != want {
						t.Errorf("$5 on %s, a call cost $5: second refused = %t, want %t", low, got, want)
					}
				}
			})
		})
	}
}

// The refusal names the model asked for, also when routing gives a longer path.
func TestRoutedRefusalDoesNotNameALongerModelSent(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		g := gateways(keyLevel(routedLevel(100, map[string]float64{"sent": 5})), 6)
		err := refuse(t, g[0], routedCall("asked", "openrouter/maker/sent"))
		if !strings.Contains(err.Message, "model 'asked' as routed") || strings.Contains(err.Message, "sent'") {
			t.Errorf("refusal %q, want it to name only the model asked for", err.Message)
		}
	})
}

// An organization's own budgets keep their rule: only the provider is stripped.
func TestOrgBudgetModelNamesStayAsTheyWere(t *testing.T) {
	const org = "org-names"
	for _, limit := range spellings("llama") {
		for _, call := range spellings("llama") {
			p := New(nil, testPricing(), false, testTenantStore(org, &tenant.BudgetsConfig{Enabled: true,
				Keys: map[string]*tenant.BudgetLevelConfig{routedKey: {Limit: 100, PerModel: map[string]float64{limit: 5}, Action: tenant.BudgetActionBlock}}}))
			rc := func() *models.RequestContext {
				rc := routedCall(call, call)
				rc.Metadata[tenant.MetadataKeyOrgID] = org
				return rc
			}
			settle(p, admit(t, p, rc()), "5")
			want := budgetpkg.CanonicalModel(limit) == budgetpkg.CanonicalModel(call)
			if got := p.ProcessRequest(context.Background(), rc()).Error != nil; got != want {
				t.Errorf("org limit on %s, call %s: refused = %t, want %t", limit, call, got, want)
			}
		}
	}
}

// videoGateway is a gateway whose config-file budget and video store share one
// ledger, as they do with video generation on.
type videoGateway struct {
	plugin *Plugin
	jobs   video.Store
	ledger *redisstate.BudgetStore
}

func newVideoGateways(t *testing.T, level config.BudgetLevelConfig) [2]videoGateway {
	t.Helper()
	prefix := crossReplicaPrefix(t, crossReplicaRedisClient(t))
	var out [2]videoGateway
	for i := range out {
		client := crossReplicaRedisClient(t)
		cfg := keyLevel(level)
		cfg.Enabled, cfg.DefaultPeriod = true, "monthly"
		ledger := redisstate.NewBudgetStore(client, prefix)
		p := New(budgetpkg.NewTracker(cfg), testPricing(), true, nil)
		p.SetRedisBudget(ledger)
		p.ShareGlobalBudgets()
		out[i] = videoGateway{p, video.NewRedisStore(client, video.StoreOptions{Prefix: prefix + "video:", Budget: ledger}), ledger}
	}
	return out
}

var errRefusedBeforeTheJob = errors.New("refused before the job")

// create submits a video as the video API does: the budget check, then the
// reservation of usd. usd 0 is a video without a known price.
func (g videoGateway) create(t *testing.T, model string, usd float64) error {
	t.Helper()
	rc := makeRC(model, "byteplus", map[string]string{"auth_key_name": routedKey})
	rc.EndpointType = "video"
	if g.plugin.ProcessRequest(context.Background(), rc).Error != nil {
		return errRefusedBeforeTheJob
	}
	var scopes []video.BudgetReservation
	if err := json.Unmarshal([]byte(rc.Metadata[models.MetadataVideoGlobalScopes]), &scopes); err != nil {
		t.Fatal(err)
	}
	job := storetest.Job(video.NewID(), "org")
	job.Model, job.ReservedMicros = model, int64(usd*1e6)
	_, err := g.jobs.Accept(context.Background(), video.AcceptRequest{Job: job, Operation: "submit", IdempotencyKey: job.ID, Reservations: scopes})
	return err
}

func TestNodeLimitHoldsForVideos(t *testing.T) {
	for _, limit := range spellings("clip") {
		t.Run(limit, func(t *testing.T) {
			level := routedLevel(100, map[string]float64{limit: 5})

			g := newVideoGateways(t, level)
			if err := g[0].create(t, "byteplus/clip", 3); err != nil {
				t.Fatal(err)
			}
			for _, other := range []string{"byteplus/clip", "openrouter/maker/clip"} {
				if err := g[1].create(t, other, 3); !errors.Is(err, video.ErrBudgetExceeded) {
					t.Errorf("$3 held of $5, then a $3 video of %s: %v, want a budget refusal", other, err)
				}
			}
			if err := g[1].create(t, "openrouter/maker/clip", 2); err != nil {
				t.Errorf("$3 held of $5, then a $2 video: %v, want it admitted", err)
			}
			refuse(t, g[0].plugin, routedCall("clip", "clip"))

			// Calls that are not videos fill the same limit.
			g = newVideoGateways(t, level)
			settle(g[0].plugin, routedCall("clip", "clip"), "4")
			if err := g[1].create(t, "byteplus/clip", 3); !errors.Is(err, video.ErrBudgetExceeded) {
				t.Errorf("$4 spent of $5, then a $3 video: %v, want a budget refusal", err)
			}
		})
	}
}

func TestVideosWaitForTheSpendReadBackInEverySpelling(t *testing.T) {
	for _, limit := range spellings("clip") {
		g := newVideoGateways(t, routedLevel(0, map[string]float64{limit: 5}))[0]
		g.plugin.RequireSpendSeed()
		if err := g.create(t, "byteplus/other", 3); err != nil {
			t.Errorf("limit on %s, a video of another model before the spend is read: %v, want it admitted", limit, err)
		}
		if err := g.create(t, "byteplus/clip", 3); !errors.Is(err, errRefusedBeforeTheJob) {
			t.Errorf("limit on %s, a video before the spend is read: %v, want it refused", limit, err)
		}
		g.plugin.MarkSpendSeeded()
		if err := g.create(t, "byteplus/clip", 3); err != nil {
			t.Errorf("limit on %s, a video after the spend is read: %v, want it admitted", limit, err)
		}
	}
}

// A video without a known price reserves nothing, but is refused like any call
// once other videos have used the limit up.
func TestUnpricedVideoIsRefusedOnceTheLimitIsUsedUp(t *testing.T) {
	g := newVideoGateways(t, routedLevel(100, map[string]float64{"clip": 5}))
	for _, step := range []struct {
		usd  float64
		want error
	}{{4, nil}, {0, nil}, {1, nil}, {0, errRefusedBeforeTheJob}} {
		if err := g[1].create(t, "byteplus/clip", step.usd); !errors.Is(err, step.want) {
			t.Fatalf("a video of $%g: %v, want %v", step.usd, err, step.want)
		}
	}
}

// What an older gateway left in the ledger under a longer name still counts,
// and not twice when the same spend was also read back from the logs.
func TestNodeLimitCountsSpendUnderAnOlderName(t *testing.T) {
	const older = "byteplus/clip"
	for _, tc := range []struct {
		name     string
		ledger   float64
		readBack float64
		refused  bool
	}{
		{"only in the ledger", 5, 0, true},
		{"in the ledger and in the logs", 3, 3, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := newVideoGateways(t, routedLevel(100, map[string]float64{"clip": 5}))
			if _, ok := g[0].ledger.RecordSpend("", "global_key", routedKey, "monthly", older, tc.ledger); !ok {
				t.Fatal("the ledger did not take the spend")
			}
			if tc.readBack > 0 {
				g[1].plugin.tracker.SeedSpendAt("key", routedKey, "monthly", time.Now().UTC(), tc.readBack, map[string]float64{older: tc.readBack})
			}
			for _, call := range []string{"clip", older} {
				if got := g[1].plugin.ProcessRequest(context.Background(), routedCall(call, call)).Error != nil; got != tc.refused {
					t.Errorf("call %s: refused = %t, want %t", call, got, tc.refused)
				}
			}
		})
	}
}

// An organization's budget keeps a video under its full name, next to a
// config-file budget that keeps the short one.
func TestVideoKeepsItsFullNameInAnOrgBudget(t *testing.T) {
	g := newVideoGateways(t, routedLevel(100, map[string]float64{"clip": 5}))
	job := storetest.Job(video.NewID(), "org")
	job.Model, job.ReservedMicros = "byteplus/clip", 3_000_000
	if _, err := g[0].jobs.Accept(context.Background(), video.AcceptRequest{Job: job, Operation: "submit", IdempotencyKey: "both", Reservations: []video.BudgetReservation{
		{Level: "key", Key: routedKey, Period: "monthly", ModelLimit: 5},
		{Global: true, Level: "global_key", Key: routedKey, Period: "monthly", ModelLimit: 5},
	}}); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ org, level, model string }{{"org", "key", "byteplus/clip"}, {"", "global_key", "clip"}} {
		_, spend, _ := g[1].ledger.GetSpend(tc.org, tc.level, routedKey, "monthly")
		var names []string
		for name := range spend {
			names = append(names, name)
		}
		if !slices.Equal(names, []string{tc.model}) || spend[tc.model] != 3 {
			t.Errorf("%s booked %v, want $3 under %s only", tc.level, spend, tc.model)
		}
	}
}
