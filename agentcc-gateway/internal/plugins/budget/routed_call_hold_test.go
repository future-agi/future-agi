package budget

import (
	"context"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A call that a routing override sends to another model is held to the
// config-file budgets once, with its own estimate, and to the per-model limits
// of both names.

const routedKey = "routed-key"

func routedLevel(limit float64, perModel map[string]float64) config.BudgetLevelConfig {
	return config.BudgetLevelConfig{Limit: limit, PerModel: perModel}
}

// routedCall names the model asked and is sent to the model sent.
func routedCall(asked, sent string) *models.RequestContext {
	rc := makeRC(asked, "openai", map[string]string{"auth_key_name": routedKey, "key_team": "eng"})
	rc.Request = &models.ChatCompletionRequest{Model: asked}
	if sent != asked {
		rc.RoutedModel = sent
	}
	return rc
}

// onNodeLedgers runs a test on one gateway with its own counters and on two
// that share one Redis. gateways returns the two that take the calls in turn.
func onNodeLedgers(t *testing.T, run func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin)) {
	build := func(cfg config.BudgetsConfig, usd float64) *Plugin {
		cfg.Enabled, cfg.DefaultPeriod = true, "monthly"
		p := New(budgetpkg.NewTracker(cfg), testPricing(), true, nil)
		p.SetAdmissionEstimator(fixedEstimate(usd))
		return p
	}
	t.Run("one gateway", func(t *testing.T) {
		run(t, func(cfg config.BudgetsConfig, usd float64) [2]*Plugin {
			p := build(cfg, usd)
			return [2]*Plugin{p, p}
		})
	})
	t.Run("two gateways on one Redis", func(t *testing.T) {
		run(t, func(cfg config.BudgetsConfig, usd float64) [2]*Plugin {
			prefix := crossReplicaPrefix(t, crossReplicaRedisClient(t))
			var out [2]*Plugin
			for i := range out {
				out[i] = build(cfg, usd)
				out[i].SetRedisBudget(redisstate.NewBudgetStore(crossReplicaRedisClient(t), prefix))
				out[i].ShareGlobalBudgets()
			}
			return out
		})
	})
}

func keyLevel(l config.BudgetLevelConfig) config.BudgetsConfig {
	return config.BudgetsConfig{Keys: map[string]config.BudgetLevelConfig{routedKey: l}}
}

func TestRoutedCallIsHeldOnceAgainstTheTotal(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		g := gateways(keyLevel(routedLevel(10, nil)), 6)
		first := admit(t, g[0], routedCall("asked", "sent"))
		if got := first.Metadata["budget_remaining"]; got != "10.00" {
			t.Errorf("budget_remaining = %s with nothing spent of $10, want 10.00", got)
		}

		// $6 is held: $4 still fits, and nothing after that.
		for _, p := range g {
			p.SetAdmissionEstimator(fixedEstimate(4))
		}
		second := admit(t, g[1], routedCall("asked", "sent"))
		for _, p := range g {
			p.SetAdmissionEstimator(fixedEstimate(0.5))
		}
		refuse(t, g[0], routedCall("asked", "sent"))
		refuse(t, g[1], routedCall("other", "other"))

		// The whole hold goes when the calls end.
		first.RunFinalizers()
		second.RunFinalizers()
		for _, p := range g {
			p.SetAdmissionEstimator(fixedEstimate(10))
		}
		admit(t, g[1], routedCall("asked", "sent"))
	})
}

func TestRoutedCallOverTheTotalIsRefusedWithWhatIsSpent(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		g := gateways(keyLevel(routedLevel(5, nil)), 6)
		err := refuse(t, g[0], routedCall("asked", "sent"))
		if !strings.Contains(err.Message, "has spent $0.00 of $5.00") {
			t.Errorf("refusal %q, want it to name $0.00 spent of $5.00", err.Message)
		}
	})
}

// The limit of either name refuses the call, by its estimate and by the calls
// that run already.
func TestRoutedCallIsHeldToTheLimitsOfBothModels(t *testing.T) {
	for _, limited := range []string{"asked", "sent"} {
		t.Run("limit on the model "+limited, func(t *testing.T) {
			onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
				g := gateways(keyLevel(routedLevel(100, map[string]float64{limited: 5})), 6)
				err := refuse(t, g[0], routedCall("asked", "sent"))
				if !strings.Contains(err.Message, "$0.00 of $5.00") || !strings.Contains(err.Message, "model 'asked'") || strings.Contains(err.Message, "'sent'") {
					t.Errorf("refusal %q, want $0.00 of $5.00 on the model asked for", err.Message)
				}

				g = gateways(keyLevel(routedLevel(100, map[string]float64{limited: 5})), 3)
				running := admit(t, g[0], routedCall("asked", "sent"))
				refuse(t, g[1], routedCall("asked", "sent"))
				running.RunFinalizers()
				admit(t, g[1], routedCall("asked", "sent"))
			})
		})
	}
}

// Of the limits of the two names, one that is reached is the reason, not one
// that only the estimate would pass.
func TestRoutedCallNamesTheReachedLimitOfEitherModel(t *testing.T) {
	for _, tc := range []struct {
		name      string
		asked     float64
		sent      float64
		wantSpent string
	}{
		{"the limit of the model asked is reached", 1, 1.2, "has spent $1.00 of $1.00"},
		{"the limit of the model sent is reached", 1.2, 1, "has spent $1.00 of $1.00"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
				g := gateways(keyLevel(routedLevel(100, map[string]float64{"asked": tc.asked, "sent": tc.sent})), 0.5)
				settle(g[0], routedCall("asked", "asked"), "1")
				settle(g[0], routedCall("sent", "sent"), "1")
				err := refuse(t, g[1], routedCall("asked", "sent"))
				if !strings.Contains(err.Message, tc.wantSpent) || strings.Contains(err.Message, "worst-case cost") {
					t.Errorf("refusal %q, want the reached limit as the reason", err.Message)
				}
			})
		})
	}
}

// Every level holds the call once, also where only one of them limits a model.
func TestRoutedCallIsHeldOnceAtEveryLevel(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		org := routedLevel(10, map[string]float64{"sent": 10})
		cfg := keyLevel(routedLevel(10, map[string]float64{"asked": 10}))
		cfg.Org = &org
		cfg.Teams = map[string]config.BudgetLevelConfig{"eng": routedLevel(10, nil)}
		g := gateways(cfg, 5)
		first := admit(t, g[0], routedCall("asked", "sent"))
		admit(t, g[1], routedCall("asked", "sent"))
		refuse(t, g[0], routedCall("asked", "sent"))
		first.RunFinalizers()
		admit(t, g[1], routedCall("asked", "sent"))
	})
}

// A refusal by the limit of the model sent names the model asked for, also when
// the route gives the model with its provider.
func TestRoutedRefusalDoesNotNameTheModelSent(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		g := gateways(keyLevel(routedLevel(100, map[string]float64{"sent": 5})), 6)
		err := refuse(t, g[0], routedCall("asked", "azure/sent"))
		if !strings.Contains(err.Message, "model 'asked' as routed") || strings.Contains(err.Message, "sent'") {
			t.Errorf("refusal %q, want it to name only the model asked for", err.Message)
		}
	})
}

// However a call ends, its whole hold goes, under the name it was placed with.
func TestRoutedHoldIsGivenBackAtEveryEnd(t *testing.T) {
	const org = "org-routed"
	store := testTenantStore(org, &tenant.BudgetsConfig{Enabled: true, AdmissionEstimate: true,
		Keys: map[string]*tenant.BudgetLevelConfig{routedKey: {Limit: 1, Action: tenant.BudgetActionBlock}}})
	for _, tc := range []struct {
		name  string
		end   func(p *Plugin, rc *models.RequestContext)
		spent float64
	}{
		{"finished", func(p *Plugin, rc *models.RequestContext) { settle(p, rc, "1") }, 1},
		{"finished by a fallback model", func(p *Plugin, rc *models.RequestContext) {
			rc.FallbackModel = "azure/spare"
			settle(p, rc, "1")
		}, 1},
		{"failed, or the client is gone", func(_ *Plugin, rc *models.RequestContext) { rc.RunFinalizers() }, 0},
		{"refused by a later budget", nil, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
				g := gateways(keyLevel(routedLevel(10, map[string]float64{"sent": 10, "asked": 10})), 6)
				rc := routedCall("openai/asked", "azure/sent")
				if tc.end == nil {
					rc.Metadata[tenant.MetadataKeyOrgID] = org
					g[0].tenantStore = store
					refuse(t, g[0], rc)
				} else {
					admit(t, g[0], rc)
				}
				for _, p := range g {
					p.SetAdmissionEstimator(fixedEstimate(10 - tc.spent))
				}
				refuse(t, g[1], routedCall("openai/asked", "azure/sent"))
				if tc.end == nil {
					rc.RunFinalizers()
				} else {
					tc.end(g[0], rc)
				}
				admit(t, g[1], routedCall("openai/asked", "azure/sent"))
			})
		})
	}
}

// Only the model is renamed in the refusal, not a key with the same name.
func TestRoutedRefusalKeepsTheNameOfTheKey(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		g := gateways(config.BudgetsConfig{Keys: map[string]config.BudgetLevelConfig{
			"sent": routedLevel(100, map[string]float64{"sent": 5}),
		}}, 6)
		rc := routedCall("asked", "sent")
		rc.Metadata["auth_key_name"] = "sent"
		err := refuse(t, g[0], rc)
		if strings.Contains(err.Message, "key 'asked'") || !strings.Contains(err.Message, "model 'asked' as routed") {
			t.Errorf("refusal %q, want the key 'sent' and the model 'asked' as routed", err.Message)
		}
	})
}

// With limits for both models, calls at the same time on two gateways pass
// neither the total nor the limit of the model that is held.
func TestRoutedCallsAtOnceStayInsideTheLimits(t *testing.T) {
	for name, level := range map[string]config.BudgetLevelConfig{
		"total":               routedLevel(10, map[string]float64{"asked": 100, "sent": 100}),
		"limit of model sent": routedLevel(100, map[string]float64{"asked": 100, "sent": 10}),
	} {
		t.Run(name, func(t *testing.T) {
			onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
				g := gateways(keyLevel(level), 3)
				var wg sync.WaitGroup
				var admitted atomic.Int32
				start := make(chan struct{})
				for i := range 12 {
					wg.Add(1)
					go func() {
						defer wg.Done()
						<-start
						if r := g[i%2].ProcessRequest(context.Background(), routedCall("asked", "sent")); r.Error == nil {
							admitted.Add(1)
						}
					}()
				}
				close(start)
				wg.Wait()
				if got := admitted.Load(); got != 3 {
					t.Errorf("%d calls of $3 admitted at once under $10, want 3", got)
				}
			})
		})
	}
}

// When the shared ledger refuses at a later level, the levels held before it
// are given back.
func TestRoutedCallRefusedByTheLedgerLeavesNoHold(t *testing.T) {
	onNodeLedgers(t, func(t *testing.T, gateways func(config.BudgetsConfig, float64) [2]*Plugin) {
		cfg := keyLevel(routedLevel(6, nil))
		cfg.Teams = map[string]config.BudgetLevelConfig{"eng": routedLevel(10, nil)}
		g := gateways(cfg, 4)
		running := routedCall("asked", "sent")
		running.Metadata["key_team"] = "other"
		admit(t, g[0], running)

		err := refuse(t, g[1], routedCall("asked", "sent"))
		if g[0] != g[1] && !strings.Contains(err.Message, "concurrent multi-replica limit") {
			t.Fatalf("refusal %q did not come from the shared ledger", err.Message)
		}
		for _, p := range g {
			p.SetAdmissionEstimator(fixedEstimate(10))
		}
		whole := routedCall("asked", "sent")
		whole.Metadata["auth_key_name"] = "another-key"
		admit(t, g[0], whole)
	})
}
