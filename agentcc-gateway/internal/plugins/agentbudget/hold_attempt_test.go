package agentbudget

import (
	"cmp"
	"net/http"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// fallbackTestPlugin is a plugin whose organization lets a call on an own key cost $0.005.
func fallbackTestPlugin(agents *tenant.AgentsConfig) *Plugin {
	cards := map[string]models.PriceCard{
		"cheaper":     {Prompt: 5e-7, Completion: 5e-7},
		"cheap":       {Prompt: 1e-6, Completion: 1e-6},
		"dear-clamp":  {Prompt: 1e-6, Completion: 1e-5},
		"dear-refuse": {Prompt: 1e-6, Completion: 1e-4},
	}
	limit := 0.005
	cfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{MaxCallCostUSD: &limit}, Routing: &tenant.RoutingConfig{Agents: agents}}
	return New(Deps{
		Settings: Settings{MarkupPercent: 5, HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096},
		Prices: func(provider, model, _ string) (models.PriceCard, bool) {
			if provider == "dear" {
				model = "dear-clamp"
			}
			c, ok := cards[model]
			return c, ok
		},
		Facts: func(*models.RequestContext, string, string) ModelFacts {
			return ModelFacts{ID: "openai/gpt-4o", Context: 128_000, KeepsLimit: true, RefusesLongPrompts: true}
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

// Each attempt on an own key is checked against the organization's limit for a call,
// at its own price, also when the caller or the run sets a limit that has more room.
// The checks run in the order of the server: CapAttempt, then the hold.
func TestHoldAttemptKeepsTheOrgsLimitOnAnOwnKey(t *testing.T) {
	for _, other := range []struct {
		name  string
		limit func(rc *models.RequestContext, usd float64)
	}{
		{"no other limit", func(*models.RequestContext, float64) {}},
		{"a maximum of the caller", func(rc *models.RequestContext, usd float64) { rc.Agent.MaxCostUSD = &usd }},
		{"a budget of the run", func(rc *models.RequestContext, usd float64) { inRun(rc, "run-"+rc.RequestID, usd) }},
	} {
		for _, tc := range []struct {
			name  string
			kind  models.AttemptKind
			to    []string
			limit []int // for each of them
			clamp []string
			code  string // of the refusal of the last
		}{
			{"a dearer model that fits", models.AttemptModelFallback, []string{"dear-clamp"}, []int{499}, []string{"499"}, ""},
			{"a dearer model that does not fit", models.AttemptModelFallback, []string{"dear-refuse"}, []int{1000}, []string{""}, CodeCallCapExceeded},
			{"a cheaper model", models.AttemptModelFallback, []string{"cheaper"}, []int{1000}, []string{""}, ""},
			{"a model without a price", models.AttemptModelFallback, []string{"unpriced"}, []int{1000}, []string{""}, CodeCallCapUnenforceable},
			{"a retry", models.AttemptRetry, []string{"cheap", "cheap"}, []int{1000, 1000}, []string{"", ""}, ""},
			{"a retry of a lowered fallback", models.AttemptRetry, []string{"dear-clamp", "dear-clamp"}, []int{499, 499}, []string{"499", "499"}, ""},
			{"a lowered fallback, then a cheaper one", models.AttemptModelFallback, []string{"dear-clamp", "cheaper"}, []int{499, 1000}, []string{"499", ""}, ""},
			{"the model that the request names", models.AttemptModelFallback, []string{""}, []int{1000}, []string{""}, ""},
		} {
			t.Run(other.name+"/"+tc.name, func(t *testing.T) {
				p, rc := fallbackTestPlugin(nil), fallbackCall(t, "cheap", 1000)
				engine := pipeline.NewEngine(p)
				other.limit(rc, 1)
				if apiErr := admit(p, rc, p.deps.OrgConfig("")); apiErr != nil {
					t.Fatalf("primary refused: %v", apiErr)
				}
				for i, model := range tc.to {
					apiErr := p.CapAttempt(rc, tc.kind, "p2", model)
					if model != "" && model != "unpriced" && apiErr != nil {
						t.Fatalf("%s: refused by the other limit: %v", model, apiErr)
					}
					apiErr = engine.HoldAttempt(bg, rc, tc.kind, "p2", model)
					if tc.code != "" && i == len(tc.to)-1 {
						wantRefusal(t, apiErr, http.StatusPaymentRequired, tc.code, models.LimitSourceCallCap)
						if tc.code == CodeCallCapUnenforceable && !strings.Contains(apiErr.Message, model) {
							t.Errorf("message %q, want the name of the model %s", apiErr.Message, model)
						}
					} else if apiErr != nil {
						t.Fatalf("%s: %v", model, apiErr)
					}
					if got, named := *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped); got != tc.limit[i] || named != tc.clamp[i] {
						t.Errorf("%s: limit %d, header %q, want %d and %q", model, got, named, tc.limit[i], tc.clamp[i])
					}
				}
			})
		}
	}
}

// The lower of the two limits counts, and the header names the limit that is sent. A
// fallback that the organization's limit refuses keeps nothing of what the caller's
// maximum lowered before.
func TestHoldAttemptBesideALowerMaximum(t *testing.T) {
	for _, tc := range []struct {
		name    string
		maximum float64
		model   string
		limit   int // -1 for one below 499
		refused bool
	}{
		{"the caller's is lower", 0.004, "dear-clamp", -1, false},
		{"both lower it, the org's more", 0.0105, "dear-clamp", 499, false},
		{"lowered for the caller, refused for the org", 0.05, "dear-refuse", 1000, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, rc := fallbackTestPlugin(nil), fallbackCall(t, "cheap", 1000)
			rc.Agent.MaxCostUSD = &tc.maximum
			if apiErr := admit(p, rc, p.deps.OrgConfig("")); apiErr != nil {
				t.Fatalf("primary refused: %v", apiErr)
			}
			if apiErr := p.CapAttempt(rc, models.AttemptModelFallback, "p2", tc.model); apiErr != nil {
				t.Fatalf("refused by the caller's maximum: %v", apiErr)
			}
			if lowered := *rc.Request.MaxTokens; lowered >= 1000 {
				t.Fatalf("the caller's maximum left a limit of %d", lowered)
			}
			apiErr := p.HoldAttempt(bg, rc, models.AttemptModelFallback, "p2", tc.model)
			if (apiErr != nil) != tc.refused {
				t.Fatalf("refusal %v, want one: %v", apiErr, tc.refused)
			}
			got, named := *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped)
			if tc.limit < 0 && (got < minClampTokens || got >= 499) || tc.limit >= 0 && got != tc.limit {
				t.Errorf("limit %d, want %d", got, tc.limit)
			}
			if want := map[bool]string{true: "", false: strconv.Itoa(got)}[tc.refused]; named != want {
				t.Errorf("header %q, want %q", named, want)
			}
		})
	}
}

// An organization that allows models without a price sends them as they are.
func TestHoldAttemptAllowsAModelWithoutAPrice(t *testing.T) {
	p, rc := fallbackTestPlugin(&tenant.AgentsConfig{UnpricedUnderCap: "allow"}), fallbackCall(t, "cheap", 1000)
	if apiErr := admit(p, rc, p.deps.OrgConfig("")); apiErr != nil {
		t.Fatalf("primary refused: %v", apiErr)
	}
	if apiErr := p.HoldAttempt(bg, rc, models.AttemptModelFallback, "p2", "unpriced"); apiErr != nil || *rc.Request.MaxTokens != 1000 {
		t.Errorf("refusal %v, limit %d, want the call as it was sent", apiErr, *rc.Request.MaxTokens)
	}
}

// The price is the one of the provider that the attempt goes to. A call that is pinned
// or on credits is not lowered here, and one that has ended is not checked any more.
func TestHoldAttemptOfTheSameModelOnADearerProvider(t *testing.T) {
	for _, tc := range []struct {
		name   string
		before func(rc *models.RequestContext)
		limit  int
	}{
		{"a call under way", func(*models.RequestContext) {}, 499},
		{"a pinned call", func(rc *models.RequestContext) { rc.Billing.Maximum.CompareOnly = true }, 1000},
		{"a call on credits", func(rc *models.RequestContext) { rc.Metadata["billing_mode"] = models.BillingModeManaged }, 1000},
		{"a call that has ended", func(rc *models.RequestContext) { rc.RunFinalizers() }, 1000},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, rc := fallbackTestPlugin(nil), fallbackCall(t, "cheap", 1000)
			if apiErr := admit(p, rc, p.deps.OrgConfig("")); apiErr != nil {
				t.Fatalf("primary refused: %v", apiErr)
			}
			tc.before(rc)
			if apiErr := p.HoldAttempt(bg, rc, models.AttemptFailover, "dear", "cheap"); apiErr != nil || *rc.Request.MaxTokens != tc.limit {
				t.Errorf("refusal %v, limit %d, want a limit of %d", apiErr, *rc.Request.MaxTokens, tc.limit)
			}
		})
	}
}

// The first attempt was checked before its hold, so its prompt is not read again. One that
// goes to another provider or model, or that was on credits then, is checked here.
func TestHoldAttemptChecksTheFirstAttemptOnce(t *testing.T) {
	for _, tc := range []struct {
		name            string
		credits         bool
		provider, model string // "" for the one that was checked
		again           bool
		limit           int
	}{
		{"as it was checked", false, "", "", false, 1000},
		{"on another provider", false, "dear", "", true, 499},
		{"with another model", false, "", "dear-clamp", true, 499},
		{"checked on credits", true, "", "", true, 1000},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, rc := fallbackTestPlugin(nil), fallbackCall(t, "cheap", 1000)
			if tc.credits {
				rc.Metadata["billing_mode"] = models.BillingModeManaged
			}
			if apiErr := admit(p, rc, p.deps.OrgConfig("")); apiErr != nil {
				t.Fatalf("primary refused: %v", apiErr)
			}
			delete(rc.Metadata, "billing_mode")
			reads, prices := 0, p.deps.Prices
			p.deps.Prices = func(provider, model, endpoint string) (models.PriceCard, bool) {
				reads++
				return prices(provider, model, endpoint)
			}
			apiErr := p.HoldAttempt(bg, rc, models.AttemptPrimary, cmp.Or(tc.provider, rc.Provider), cmp.Or(tc.model, "cheap"))
			if apiErr != nil || *rc.Request.MaxTokens != tc.limit || (reads > 0) != tc.again {
				t.Errorf("refusal %v, limit %d, %d prices read, want a limit of %d and a check: %v", apiErr, *rc.Request.MaxTokens, reads, tc.limit, tc.again)
			}
		})
	}
}
