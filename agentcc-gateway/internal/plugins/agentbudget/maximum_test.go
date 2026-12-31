package agentbudget

import (
	"encoding/base64"
	"encoding/json"
	"math"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// creditsPlugin is testPlugin without the markup, for a call on credits to a model with
// these facts.
func creditsPlugin(facts ModelFacts) *Plugin {
	p := testPlugin(nil, cardTokens, nil)
	p.deps.Settings.MarkupPercent = 0
	p.UseModelFacts(func(*models.RequestContext, string, string) ModelFacts { return facts })
	return p
}

// creditsCall is call on credits.
func creditsCall(t *testing.T, maxTokens int) *models.RequestContext {
	t.Helper()
	rc := call(t, maxTokens)
	rc.Metadata["billing_mode"] = models.BillingModeManaged
	return rc
}

// On an own key a call counts at its estimate, whatever is known about the model and
// whatever the call asks for: the text is counted as tokens, and a file as the estimate
// counts it. Only a model without a price is refused.
func TestAnOwnKeyCallCountsAtItsEstimate(t *testing.T) {
	const pdf = `[{"type":"text","text":"hi"},{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}]`
	for _, tc := range []struct {
		name, content, tier string
	}{
		{"a short text", `"hi"`, ""},
		{"a long text", `"` + strings.Repeat("The quick brown fox jumps over the lazy dog. ", 40) + `"`, ""},
		{"a file", pdf, ""},
		{"another service tier", `"hi"`, "priority"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := testPlugin(nil, cardTokens, nil)
			p.UseModelFacts(func(*models.RequestContext, string, string) ModelFacts { return ModelFacts{ID: "other/m"} })
			for _, short := range []int64{0, 1} {
				rc := call(t, 200) // too few to be lowered
				rc.Request.Messages[0].Content, rc.Request.ServiceTier = json.RawMessage(tc.content), tc.tier
				worst := billing.EstimateWorstCaseMicros(rc.Request, cardTokens, 0, 4096)
				usd := billing.MicrosToUSD(worst - short)
				rc.Agent.MaxCostUSD = &usd
				if err := admit(p, rc, nil); (err != nil) != (short > 0) {
					t.Errorf("%d micros below the estimate of %d: %v", short, worst, err)
				}
			}
		})
	}
}

// A price that the organization set for a model counts where the list has none, or a
// higher one. A higher price of its own leaves the listed one, as before.
func TestAnOwnKeyCallCountsAtTheLowerOfItsPrices(t *testing.T) {
	for _, tc := range []struct {
		name, model string
		own         float64 // for a million output tokens; the list has $10
		limit       int     // that $0.005 leaves of 1,000
	}{
		{"none in the list", "unlisted", 10, 499},
		{"a lower price", "m", 1, 1000},
		{"a higher price", "m", 20, 499},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, usd := testPlugin(nil, cardTokens, nil), 0.005
			p.deps.OwnKeyHop = func(*models.RequestContext, models.AttemptKind, string, string) (admission.Hop, bool) {
				return admission.Hop{Cards: []models.PriceCard{{Prompt: 1e-6, Completion: tc.own / 1e6}}}, true
			}
			rc := call(t, 1000)
			rc.Model, rc.Request.Model, rc.Agent.MaxCostUSD = tc.model, tc.model, &usd
			if err := admit(p, rc, nil); err != nil {
				t.Fatal(err)
			}
			if got := *rc.Request.MaxTokens; got != tc.limit {
				t.Errorf("sent with a limit of %d, want %d", got, tc.limit)
			}
		})
	}
}

// On credits a maximum needs a price and a size. What is not known is refused, and the
// refusal says which part it is; a part that is only guessed counts as the whole
// context of the model.
func TestAMaximumSaysWhatIsNotKnown(t *testing.T) {
	const file = `[{"type":"text","text":"hi"},{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}]`
	official := ModelFacts{ID: "openai/gpt-4o", Context: 128_000, MaxOutput: 16_384, KeepsLimit: true, RefusesLongPrompts: true}
	other := ModelFacts{ID: "other/m", Context: 128_000, MaxOutput: 16_384}
	noOutput, noContext := other, official
	noOutput.MaxOutput, noContext.Context = 0, 0
	for _, tc := range []struct {
		name    string
		model   string
		facts   ModelFacts
		content string
		maximum float64
		code    string
		says    string
	}{
		{"no price", "unlisted", official, `"hi"`, 1, CodeCallCapUnenforceable, "unlisted"},
		{"max_tokens not sure, no maximum output", "m", noOutput, `"hi"`, 1, CodeCallCapUnenforceable, "The maximum output of model"},
		{"max_tokens not sure, room for the longest answer", "m", other, `"hi"`, 0.17, "", ""},
		{"max_tokens not sure, less room", "m", other, `"hi"`, 0.16, CodeCallCapExceeded, "the longest answer it can write (16384 tokens)"},
		{"a file, no context", "m", noContext, file, 1, CodeCallCapUnenforceable, "The context length of model"},
		{"a file, room for the context", "m", official, file, 0.139, "", ""},
		{"a file, less room", "m", official, file, 0.129, CodeCallCapExceeded, "worst-case cost"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, rc := creditsPlugin(tc.facts), creditsCall(t, 1000)
			rc.Model, rc.Request.Model = tc.model, tc.model
			rc.Request.Messages[0].Content = json.RawMessage(tc.content)
			rc.Agent.MaxCostUSD = &tc.maximum
			err := admit(p, rc, nil)
			if tc.code == "" {
				if err != nil {
					t.Fatalf("refused: %s", err.Message)
				}
				return
			}
			if err == nil || err.Status != 402 || err.Code != tc.code || !strings.Contains(err.Message, tc.says) {
				t.Fatalf("got %+v, want 402 %s that says %q", err, tc.code, tc.says)
			}
		})
	}
}

// A call that the maximum cannot change counts as one without a limit when one of its
// two fields is 0 or below: a provider can read only that field.
func TestAPinnedCallWithAFieldOfZeroOrBelowHasNoLimit(t *testing.T) {
	const longest = 163_840 // micros for the 16,384 tokens that the model can write
	n := func(v int) *int { return &v }
	for _, tc := range []struct {
		name             string
		limit, completed *int
		most             int64 // that the call must have room for, without its prompt
	}{
		{"a limit", n(100), nil, 1_000},
		{"the same limit twice", n(100), n(100), 1_000},
		{"-1 in the new field", n(100), n(-1), longest},
		{"-1 in the old field", n(-1), n(100), longest},
		{"0 in the new field", n(100), n(0), longest},
		{"0 in the old field", n(0), n(100), longest},
		{"no field above 0", n(-1), n(0), longest},
		{"no field", nil, nil, longest},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := creditsPlugin(ModelFacts{ID: "openai/gpt-4o", Context: 128_000, MaxOutput: 16_384, KeepsLimit: true, RefusesLongPrompts: true})
			for micros, passes := range map[int64]bool{tc.most - 1: false, tc.most + 1_000: true} {
				rc := creditsCall(t, 0)
				rc.Request.MaxTokens, rc.Request.MaxCompletionTokens = tc.limit, tc.completed
				rc.Billing.Maximum = &models.CallMaximum{Micros: micros, CreditsMicros: -1, RunHeld: -1, CompareOnly: true}
				err := p.CapAttempt(rc, models.AttemptPrimary, "p", "m")
				if (err == nil) != passes || err != nil && err.Code != CodeCallCapExceeded {
					t.Errorf("room for %d micros: %+v, want it to pass: %t", micros, err, passes)
				}
				if rc.Request.MaxTokens != tc.limit || rc.Request.MaxCompletionTokens != tc.completed {
					t.Error("the request changed")
				}
			}
		})
	}
}

// What an earlier attempt can still be charged leaves less for the next one.
func TestAnEarlierAttemptCountsAtItsCharge(t *testing.T) {
	const maximum = 0.012 // the call counts at 10,008 micros: 8 for "hi" and 10 for a token
	for _, tc := range []struct {
		name    string
		earlier models.Attempt
		limit   int // of the next attempt, 0 for none
	}{
		{"a status", models.Attempt{Pricing: &models.AttemptPricing{MostMicros: 10_008}}, 1000},
		{"reported usage of 2,000 micros", models.Attempt{Billable: true, Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100},
			Pricing: &models.AttemptPricing{MostMicros: 10_008}}, 999},
		{"no answer", models.Attempt{Unanswered: true, Pricing: &models.AttemptPricing{MostMicros: 10_008}}, 0},
		{"no answer, and room for a shorter one", models.Attempt{Unanswered: true, Pricing: &models.AttemptPricing{MostMicros: 4_410}}, 758},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, rc, usd := testPlugin(nil, cardTokens, nil), call(t, 1000), maximum
			rc.Agent.MaxCostUSD = &usd
			if err := admit(p, rc, nil); err != nil {
				t.Fatal(err)
			}
			tc.earlier.CredentialType, tc.earlier.Provider, tc.earlier.Model = models.CredentialBYOK, "p", "m"
			tc.earlier.Pricing.CostOf = rc.Billing.Maximum.CostOf
			rc.AddAttempt(tc.earlier)
			err := p.CapAttempt(rc, models.AttemptRetry, "p", "m")
			if (err != nil) != (tc.limit == 0) {
				t.Fatalf("refusal %v, want a limit of %d", err, tc.limit)
			}
			if err == nil && *rc.Request.MaxTokens != tc.limit {
				t.Errorf("limit %d, want %d", *rc.Request.MaxTokens, tc.limit)
			}
		})
	}
}

// A fallback is checked at its own price, under a maximum for the call and under a
// budget for its run. One that is refused leaves the caller's request as it was.
func TestAFallbackIsCheckedAtItsOwnPrice(t *testing.T) {
	cards := map[string]models.PriceCard{"m": {Prompt: 1e-6, Completion: 1e-6}, "dear": {Prompt: 1e-6, Completion: 1e-5},
		"dearest": {Prompt: 1e-6, Completion: 1e-4}, "cheap": {Prompt: 5e-7, Completion: 5e-7}}
	for _, limit := range []struct{ name, code, source string }{
		{"a maximum", CodeCallCapExceeded, models.LimitSourceCallCap}, {"a run", CodeBudgetExhausted, models.LimitSourceAgentBudget},
	} {
		for _, tc := range []struct {
			name  string
			kind  models.AttemptKind
			to    []string
			lower []bool // for each of them
			code  string // of the refusal of the last
		}{
			{"a dearer model that fits", models.AttemptModelFallback, []string{"dear"}, []bool{true}, ""},
			{"a dearer model that does not fit", models.AttemptModelFallback, []string{"dearest"}, []bool{false}, limit.code},
			{"a cheaper model", models.AttemptModelFallback, []string{"cheap"}, []bool{false}, ""},
			{"a model without a price", models.AttemptModelFallback, []string{"unlisted"}, []bool{false}, CodeCallCapUnenforceable},
			{"a retry of a call that was not sent", models.AttemptRetry, []string{"m"}, []bool{false}, ""},
			{"a dearer model, then a cheaper one", models.AttemptModelFallback, []string{"dear", "cheap"}, []bool{true, false}, ""},
		} {
			t.Run(limit.name+"/"+tc.name, func(t *testing.T) {
				store, _, _ := testStore(t)
				p, rc, usd := testPlugin(store, cardTokens, nil), call(t, 1000), 0.005
				p.deps.Prices = func(_, model, _ string) (models.PriceCard, bool) {
					card, ok := cards[model]
					return card, ok
				}
				if limit.source == models.LimitSourceAgentBudget {
					rc = inRun(rc, "fallback", usd)
				} else {
					rc.Agent.MaxCostUSD = &usd
				}
				if err := admit(p, rc, nil); err != nil {
					t.Fatal(err)
				}
				for i, model := range tc.to {
					err := p.CapAttempt(rc, tc.kind, "p", model)
					if i == len(tc.to)-1 && tc.code != "" {
						source := limit.source
						if tc.code == CodeCallCapUnenforceable {
							source = "" // it is not a limit that ran out
						}
						wantRefusal(t, err, 402, tc.code, source)
					} else if err != nil {
						t.Fatalf("%s: %v", model, err)
					}
					got, named := *rc.Request.MaxTokens, header(rc, HeaderMaxTokensClamped)
					if tc.lower[i] && (got < minClampTokens || got >= 1000 || named != strconv.Itoa(got)) || !tc.lower[i] && (got != 1000 || named != "") {
						t.Errorf("%s: limit %d, header %q, want a lower one: %v", model, got, named, tc.lower[i])
					}
				}
			})
		}
	}
}

// An attempt counts at the price that it was checked at. An organization's price can
// go by the name that the caller used, and a fallback that starts later has no such
// name: the price then differs, but not for the attempt before it.
func TestALaterFallbackDoesNotChangeAnEarlierPrice(t *testing.T) {
	p, usd := testPlugin(nil, cardTokens, nil), 0.012
	p.deps.OwnKeyHop = func(rc *models.RequestContext, _ models.AttemptKind, _, _ string) (admission.Hop, bool) {
		card := models.PriceCard{Prompt: 1e-6, Completion: 1e-5}
		if rc.Metadata["fallback_model"] != "" {
			card = models.PriceCard{Prompt: 1e-7, Completion: 1e-6}
		}
		return admission.Hop{Cards: []models.PriceCard{card}}, true
	}
	rc := call(t, 1000)
	rc.Agent.MaxCostUSD = &usd
	if err := admit(p, rc, nil); err != nil {
		t.Fatal(err)
	}
	rc.AddAttempt(models.Attempt{CredentialType: models.CredentialBYOK, Provider: "p", Model: "m", Billable: true,
		Usage: &models.Usage{CompletionTokens: 1_100}, Pricing: models.NewAttemptPricing(&rc.Billing)}) // 11,000 micros
	if rc.Metadata == nil {
		rc.Metadata = map[string]string{}
	}
	rc.Metadata["fallback_model"] = "m2"
	if err := p.CapAttempt(rc, models.AttemptModelFallback, "p", "m2"); err != nil {
		t.Fatal(err)
	}
	if got := *rc.Request.MaxTokens; got >= 1000 {
		t.Errorf("limit %d for the fallback, want less: 1,000 micros are left", got)
	}
}

func TestStraightLine(t *testing.T) {
	const most = math.MaxInt64
	for _, tc := range []struct {
		low, high   int64
		top, output int
		want        int64
	}{
		{10, 110, 101, 1, 10}, {10, 110, 101, 101, 110}, {10, 110, 101, 51, 60},
		{10, 11, 101, 2, 11}, // a part of a micro counts as one
		{5, 5, 1, 1, 5}, {5, 5, 0, 0, 5},
		{0, 2e14, 2e12 + 1, 1e12 + 1, 1e14}, {0, most, most, most, most}, {0, most, most, 1, 0},
	} {
		if got := straightLine(tc.low, tc.high, tc.top)(tc.output); got != tc.want {
			t.Errorf("from %d to %d at %d, at %d: %d, want %d", tc.low, tc.high, tc.top, tc.output, got, tc.want)
		}
	}
}

// An attempt with usage and without a reported cost counts with the fee for reading
// its PDF, so two attempts stay under the maximum together.
func TestAnAnsweredAttemptCountsItsReadingFee(t *testing.T) {
	const pages, attempt = 40, 128_590 + 10_000 + 88_000 // micros: the context, the output and the fee
	pdf := "%PDF-1.7\n" + strings.Repeat("1 0 obj<</Type/Page>>endobj\n", pages) + "startxref\n9\n%%EOF"
	inside := "data:application/pdf;base64," + base64.StdEncoding.EncodeToString([]byte(pdf))
	reported := 0.1
	for _, tc := range []struct {
		name, file string
		cost       *float64 // that the provider reports
		noFiles    bool
		spent      int64
	}{
		{"40 pages", inside, nil, true, 2_000 + 88_000},
		{"a link", "https://files.test/a.pdf", nil, true, 2_000 + 2_200_000},
		{"a higher reported cost", inside, &reported, true, 100_000},
		{"a model that takes files", inside, nil, false, 2_000},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := creditsPlugin(ModelFacts{ID: "deepseek/deepseek-chat", Context: 128_000, NoFiles: tc.noFiles, KeepsLimit: true, RefusesLongPrompts: true})
			rc, usd := creditsCall(t, 1000), 3.0
			rc.Request.Messages[0].Content = json.RawMessage(`[{"type":"file","file":{"file_data":"` + tc.file + `"}}]`)
			rc.Agent.MaxCostUSD = &usd
			if err := admit(p, rc, nil); err != nil {
				t.Fatal(err)
			}
			rc.AddAttempt(models.Attempt{CredentialType: models.CredentialManaged, Provider: "p", Model: "m", Billable: true,
				Usage: &models.Usage{PromptTokens: 1000, CompletionTokens: 100, Cost: tc.cost}, Pricing: models.NewAttemptPricing(&rc.Billing)})
			if got := spent(rc); got != tc.spent {
				t.Errorf("the first attempt counts %d, want %d", got, tc.spent)
			}
			// Room for one attempt and the tokens of two, but not for two fees.
			if rc.Billing.Maximum.Micros = attempt + 5_000; tc.name == "40 pages" {
				wantRefusal(t, p.CapAttempt(rc, models.AttemptModelFallback, "p", "m"), 402, CodeCallCapExceeded, "")
			}
		})
	}
}

// A call that ends without a settlement gives back the holds of all its attempts.
func TestAnAbandonedCallGivesBackEveryHold(t *testing.T) {
	store, _, _ := testStore(t)
	p := testPlugin(store, cardTokens, nil)
	rc := inRun(call(t, 1000), "abandoned", 0.05)
	if err := admit(p, rc, nil); err != nil {
		t.Fatal(err)
	}
	one := peek(t, store, "abandoned").HeldMicros
	rc.AddAttempt(models.Attempt{CredentialType: models.CredentialBYOK, Provider: "p", Model: "m", Unanswered: true, Pricing: &models.AttemptPricing{MostMicros: one}})
	if err := p.CapAttempt(rc, models.AttemptRetry, "p", "m"); err != nil {
		t.Fatal(err)
	}
	if held := peek(t, store, "abandoned").HeldMicros; one == 0 || held != 2*one {
		t.Fatalf("held %d with a second attempt, want twice %d", held, one)
	}
	rc.RunFinalizers()
	if st := peek(t, store, "abandoned"); st.HeldMicros != 0 || st.SpentMicros != 0 {
		t.Errorf("run %+v after the call, want nothing held or spent", st)
	}
}
