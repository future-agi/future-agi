package credits

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A price step or a dear kind of output raises the hold of a call, because it
// may apply. A call that was sent and never answered shows no such use, so it
// is charged the estimate of the same call at the base text prices.
func TestUnansweredCallIsNotChargedForAPriceThatMayNotHaveApplied(t *testing.T) {
	base := models.PriceCard{Prompt: 1e-6, Completion: 2e-6, Source: models.PriceSourceCatalog}
	dear := models.PriceCard{Prompt: 5e-6, Completion: 9e-6}
	with := func(edit func(*models.PriceCard)) models.PriceCard { c := base; edit(&c); return c }
	step := func(s models.PriceStep) models.PriceCard {
		s.Card = dear
		return with(func(c *models.PriceCard) { c.Steps = &models.PriceSteps{List: []models.PriceStep{s}} })
	}
	night, long := step(models.PriceStep{UTCStart: 100, UTCEnd: 500}), step(models.PriceStep{MinPromptTokens: 1000})
	other := models.PriceCard{Prompt: 2e-6, Completion: 3e-6, Source: models.PriceSourceCatalog}
	text := `"` + strings.Repeat("word ", 1000) + `"`
	const image = `[{"type":"image_url","image_url":{"url":"https://example.com/a.png"}}]`

	// send holds one call on set and leaves it without an answer.
	send := func(t *testing.T, set []models.PriceCard, content string, maxTokens int) (held, charged int64) {
		t.Helper()
		g := newManagedGateway(t, 1_000_000)
		rc := managedRequest("req-unanswered", maxTokens)
		defer rc.Release()
		rc.Request.Messages[0].Content = json.RawMessage(content)
		if maxTokens == 0 {
			rc.Request.MaxTokens = nil
		}
		if len(set) == 1 {
			g.plugin.SetPrices(func(string, string, string) (models.PriceCard, bool) { return set[0], true })
		} else {
			for _, card := range set {
				rc.Billing.EndpointSet = append(rc.Billing.EndpointSet, models.EndpointRef{Price: card})
			}
		}
		if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		held = g.account(t).HeldMicros
		rc.AddAttempt(models.Attempt{Provider: rc.Provider, Model: rc.Request.Model, CredentialType: models.CredentialManaged,
			Outcome: models.OutcomeTimeout, DispatchedWithoutUsage: true, Pricing: models.NewAttemptPricing(&rc.Billing)})
		g.plugin.ProcessResponse(context.Background(), rc)
		a := g.account(t)
		if a.HeldMicros != 0 || rc.Billing.BilledMicros != a.SpentMicros {
			t.Errorf("held %d after the call, billed %d, spent %d", a.HeldMicros, rc.Billing.BilledMicros, a.SpentMicros)
		}
		return held, a.SpentMicros
	}
	for _, tc := range []struct {
		name, content string
		set, plain    []models.PriceCard
		raised        bool
	}{
		{"time of day", `"hello"`, []models.PriceCard{night}, []models.PriceCard{base}, true},
		{"long prompt", text, []models.PriceCard{long}, []models.PriceCard{base}, true},
		{"image on a long prompt price", image, []models.PriceCard{long}, []models.PriceCard{base}, true},
		{"image output", `"hello"`, []models.PriceCard{with(func(c *models.PriceCard) { c.ImageOutput = 3e-5 })}, []models.PriceCard{base}, true},
		{"audio output", `"hello"`, []models.PriceCard{with(func(c *models.PriceCard) { c.AudioOutput = 3e-5 })}, []models.PriceCard{base}, true},
		// The step makes the first endpoint the dearest; at base prices it is the second.
		{"two endpoints", `"hello"`, []models.PriceCard{night, other}, []models.PriceCard{base, other}, true},
		{"no step", `"hello"`, []models.PriceCard{base}, []models.PriceCard{base}, false},
	} {
		for _, maxTokens := range []int{0, 1000} {
			held, charged := send(t, tc.set, tc.content, maxTokens)
			plain, want := send(t, tc.plain, tc.content, maxTokens)
			if want == 0 || charged != want || held <= charged || held > plain != tc.raised {
				t.Errorf("%s, max_tokens %d: held %d and charged %d, want a charge of %d", tc.name, maxTokens, held, charged, want)
			}
		}
	}
}

// Each hop keeps the lower amount of its own hold.
func TestUnansweredFailoverIsChargedPerHop(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	card := models.PriceCard{Prompt: 1e-6, Completion: 2e-6, Source: models.PriceSourceCatalog,
		Steps: &models.PriceSteps{List: []models.PriceStep{{UTCStart: 100, UTCEnd: 500, Card: models.PriceCard{Prompt: 5e-6, Completion: 9e-6}}}}}
	second := models.PriceCard{Prompt: 3e-6, Completion: 4e-6, Source: models.PriceSourceCatalog}
	rc := managedRequest("req-failover", 1000)
	defer rc.Release()
	hop := func(price models.PriceCard) {
		rc.Billing.EndpointSet = []models.EndpointRef{{Price: price}}
	}
	sent := func() {
		rc.AddAttempt(models.Attempt{Provider: rc.Provider, Model: rc.Request.Model, CredentialType: models.CredentialManaged,
			Outcome: models.OutcomeTimeout, DispatchedWithoutUsage: true, Pricing: models.NewAttemptPricing(&rc.Billing)})
	}
	hop(card)
	if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatal(res.Error)
	}
	sent()
	hop(second)
	if ok, err := g.plugin.ReserveAdd(rc, rc.Provider, rc.Request.Model); err != nil || !ok {
		t.Fatalf("second hold: %t, %v", ok, err)
	}
	sent()
	in := g.plugin.primaryEstimate(rc).Micros // the second hop's own hold
	g.plugin.ProcessResponse(context.Background(), rc)
	first := rc.AttemptsSnapshot()[0]
	if first.Pricing.UnansweredMicros == nil || first.BilledCostMicros != *first.Pricing.UnansweredMicros || first.BilledCostMicros >= first.Pricing.HoldMicros {
		t.Errorf("first hop charged %d of a hold of %d", first.BilledCostMicros, first.Pricing.HoldMicros)
	}
	if a := g.account(t); a.SpentMicros != first.BilledCostMicros+in || a.HeldMicros != 0 {
		t.Errorf("spent %d, held %d, want %d and %d together", a.SpentMicros, a.HeldMicros, first.BilledCostMicros, in)
	}
}

// What the caller is told of a call that was charged at its hold is what the ledger has.
// The amount is not told as known when another attempt's charge is not.
func TestWhatIsToldOfAChargeAtTheHold(t *testing.T) {
	for _, otherUnknown := range []bool{false, true} {
		g := newManagedGateway(t, 1_000_000)
		rc := managedRequest("req-told", 100)
		defer rc.Release()
		if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatal(res.Error)
		}
		rc.AddAttempt(models.Attempt{CredentialType: models.CredentialBYOK, Outcome: models.OutcomeTimeout, ChargeUnknown: otherUnknown})
		rc.AddAttempt(models.Attempt{Provider: rc.Provider, Model: rc.Request.Model, CredentialType: models.CredentialManaged, ChargeUnknown: true,
			Outcome: models.OutcomeTimeout, DispatchedWithoutUsage: true, Pricing: models.NewAttemptPricing(&rc.Billing)})
		rc.Billing.Charge = models.ChargeEvidence{Finalized: true}
		g.plugin.ProcessResponse(context.Background(), rc)
		want := models.ChargeEvidence{Finalized: true, Known: !otherUnknown, Billable: true, Micros: g.account(t).SpentMicros}
		if rc.Billing.Charge != want || want.Micros == 0 {
			t.Errorf("another attempt unknown %v: told %+v, want %+v", otherUnknown, rc.Billing.Charge, want)
		}
	}
}
