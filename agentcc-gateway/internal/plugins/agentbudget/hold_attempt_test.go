package agentbudget

import (
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func fallbackTestPlugin(cfg *tenant.OrgConfig) *Plugin {
	cards := map[string]models.PriceCard{
		"cheaper":     {Prompt: 5e-7, Completion: 5e-7},
		"cheap":       {Prompt: 1e-6, Completion: 1e-6},
		"dear-clamp":  {Prompt: 1e-6, Completion: 1e-5},
		"dear-refuse": {Prompt: 1e-6, Completion: 1e-4},
	}
	return New(Deps{
		Settings: Settings{MarkupPercent: 5, HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096},
		Prices: func(_, model, _ string) (models.PriceCard, bool) {
			c, ok := cards[model]
			return c, ok
		},
		OrgConfig: func(string) *tenant.OrgConfig { return cfg },
	})
}

func fallbackCall(t *testing.T, model string, maxTokens int) *models.RequestContext {
	t.Helper()
	rc := call(t, maxTokens)
	rc.Model = model
	rc.Request.Model = model
	return rc
}

// A fallback to a dearer model re-checks the call's per-call cost cap and run
// budget: it clamps max_tokens when the fallback model still fits, refuses the
// hop without mutating max_tokens when it cannot fit even at 256 tokens, and
// lets a cheaper fallback run as before.
func TestHoldAttemptChecksFallbackAgainstCostCapAndRunBudget(t *testing.T) {
	p := fallbackTestPlugin(nil)
	engine := pipeline.NewEngine(p)

	for _, mode := range []struct {
		name     string
		applyCap func(t *testing.T, rc *models.RequestContext)
		wantCode string
		wantFrom string
	}{
		{
			name: "per-call max-cost-usd",
			applyCap: func(_ *testing.T, rc *models.RequestContext) {
				capUSD := 0.005
				rc.Agent.MaxCostUSD = &capUSD
			},
			wantCode: CodeCallCapExceeded,
			wantFrom: models.LimitSourceCallCap,
		},
		{
			name: "run budget-usd",
			applyCap: func(t *testing.T, rc *models.RequestContext) {
				inRun(rc, "run-fallback-"+t.Name(), 0.005)
			},
			wantCode: CodeBudgetExhausted,
			wantFrom: models.LimitSourceAgentBudget,
		},
	} {
		t.Run(mode.name, func(t *testing.T) {
			t.Run("dearer fallback clamps max_tokens when it fits", func(t *testing.T) {
				rc := fallbackCall(t, "cheap", 1000)
				mode.applyCap(t, rc)
				if apiErr := admit(p, rc, nil); apiErr != nil {
					t.Fatalf("primary refused: %v", apiErr)
				}
				if *rc.Request.MaxTokens != 1000 || header(rc, HeaderMaxTokensClamped) != "" {
					t.Fatalf("primary unexpectedly clamped: max_tokens=%d header=%q", *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped))
				}

				if apiErr := engine.HoldAttempt(bg, rc, models.AttemptModelFallback, "p2", "dear-clamp"); apiErr != nil {
					t.Fatalf("clampable fallback refused: %v", apiErr)
				}
				if *rc.Request.MaxTokens != 499 || header(rc, HeaderMaxTokensClamped) != "499" {
					t.Fatalf("fallback clamped to %d (header %q), want 499", *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped))
				}
			})

			t.Run("dearer fallback over cap is refused without mutating max_tokens", func(t *testing.T) {
				rc := fallbackCall(t, "cheap", 1000)
				mode.applyCap(t, rc)
				if apiErr := admit(p, rc, nil); apiErr != nil {
					t.Fatalf("primary refused: %v", apiErr)
				}

				apiErr := engine.HoldAttempt(bg, rc, models.AttemptModelFallback, "p2", "dear-refuse")
				wantRefusal(t, apiErr, http.StatusPaymentRequired, mode.wantCode, mode.wantFrom)
				if *rc.Request.MaxTokens != 1000 || header(rc, HeaderMaxTokensClamped) != "" {
					t.Fatalf("refused fallback mutated max_tokens=%d header=%q", *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped))
				}
			})

			t.Run("cheaper fallback runs without clamping", func(t *testing.T) {
				rc := fallbackCall(t, "cheap", 1000)
				mode.applyCap(t, rc)
				if apiErr := admit(p, rc, nil); apiErr != nil {
					t.Fatalf("primary refused: %v", apiErr)
				}

				if apiErr := engine.HoldAttempt(bg, rc, models.AttemptModelFallback, "p2", "cheaper"); apiErr != nil {
					t.Fatalf("cheaper fallback refused: %v", apiErr)
				}
				if *rc.Request.MaxTokens != 1000 || header(rc, HeaderMaxTokensClamped) != "" {
					t.Fatalf("cheaper fallback clamped: max_tokens=%d header=%q", *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped))
				}
			})

			t.Run("unpriced fallback under cap is refused", func(t *testing.T) {
				rc := fallbackCall(t, "cheap", 1000)
				mode.applyCap(t, rc)
				if apiErr := admit(p, rc, nil); apiErr != nil {
					t.Fatalf("primary refused: %v", apiErr)
				}

				apiErr := engine.HoldAttempt(bg, rc, models.AttemptModelFallback, "p2", "unpriced")
				wantRefusal(t, apiErr, http.StatusPaymentRequired, CodeCallCapUnenforceable, models.LimitSourceCallCap)
			})
		})
	}
}

// Retrying the same provider and model changes nothing.
func TestHoldAttemptRetryChangesNothing(t *testing.T) {
	p := fallbackTestPlugin(nil)
	rc := fallbackCall(t, "cheap", 1000)
	capUSD := 0.005
	rc.Agent.MaxCostUSD = &capUSD
	if apiErr := admit(p, rc, nil); apiErr != nil {
		t.Fatalf("primary refused: %v", apiErr)
	}
	if apiErr := p.HoldAttempt(bg, rc, models.AttemptRetry, "p", "cheap"); apiErr != nil {
		t.Fatalf("retry refused: %v", apiErr)
	}
	if *rc.Request.MaxTokens != 1000 || header(rc, HeaderMaxTokensClamped) != "" {
		t.Fatalf("retry mutated max_tokens=%d header=%q", *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped))
	}
}
