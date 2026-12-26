package sources

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func gaugeFor(t *testing.T, provider string) (float64, bool) {
	t.Helper()
	fams := PriceCardExpiryFamilies()
	if len(fams) != 1 || fams[0].Name != PriceCardDaysUntilStaleMetric || fams[0].Type != "gauge" {
		t.Fatalf("expiry collector = %+v", fams)
	}
	for _, s := range fams[0].Samples {
		if s.Labels["provider"] == provider {
			return s.Value, true
		}
	}
	return 0, false
}

// The gauge is set when Resolve first reads a card and again on every
// refresh re-read, from DaysUntilStale at that load's clock.
func TestPriceCardExpiryGaugeSetOnEveryLoad(t *testing.T) {
	ForgetPriceCards()
	t.Cleanup(ForgetPriceCards)
	card, err := LoadPriceCard("", "anthropic-direct")
	if err != nil {
		t.Fatal(err)
	}
	asOf, err := time.Parse(time.DateOnly, card.AsOf)
	if err != nil {
		t.Fatal(err)
	}
	prev := cardClock
	cardClock = func() time.Time { return asOf.Add(10 * 24 * time.Hour) }
	t.Cleanup(func() { cardClock = prev })

	load, _, err := cardLoader("anthropic-direct", config.ProviderConfig{})
	if err != nil {
		t.Fatal(err)
	}
	if v, ok := gaugeFor(t, "anthropic-direct"); !ok || v != 80 {
		t.Fatalf("gauge after first load = %v (present %v), want 80", v, ok)
	}

	near := asOf.Add(80 * 24 * time.Hour)
	if _, err := load(near); err != nil {
		t.Fatal(err)
	}
	if v, _ := gaugeFor(t, "anthropic-direct"); v != 10 {
		t.Fatalf("gauge after reload at as_of+80d = %v, want 10", v)
	}
	st := PriceCardExpiries(near)
	if len(st) != 1 || st[0].Provider != "anthropic-direct" || st[0].AsOf != card.AsOf ||
		!st[0].NearStale || st[0].Stale || st[0].DaysUntilStale != 10 || st[0].WarningBanner == "" {
		t.Fatalf("expiry at as_of+80d = %+v, want near_stale, not stale, 10 days", st)
	}

	expired := asOf.Add(91 * 24 * time.Hour)
	if _, err := load(expired); err != nil {
		t.Fatal(err)
	}
	if v, _ := gaugeFor(t, "anthropic-direct"); v >= 0 {
		t.Fatalf("gauge after reload at as_of+91d = %v, want negative", v)
	}
	st = PriceCardExpiries(expired)
	if len(st) != 1 || !st[0].Stale || !st[0].NearStale {
		t.Fatalf("expiry at as_of+91d = %+v, want stale", st)
	}

	fresh := PriceCardExpiries(asOf.Add(24 * time.Hour))
	if fresh[0].NearStale || fresh[0].Stale || fresh[0].WarningBanner != "" {
		t.Fatalf("expiry the day after as_of = %+v, want no warning", fresh[0])
	}
}

// Mythos rows have no recorded rate source, and the Haiku 5.5 row has no
// certified long-context rate: the card keeps them out of managed routing
// (Mythos) or caps the managed endpoint at 100K (Haiku 5.5).
func TestAnthropicDirectCardMythosHeldOutHaikuCapped(t *testing.T) {
	card, err := LoadPriceCard("", "anthropic-direct")
	if err != nil {
		t.Fatal(err)
	}
	asOf, _ := time.Parse(time.DateOnly, card.AsOf)
	snap := card.Snapshot("anthropic-direct", asOf.Add(24*time.Hour))
	for _, id := range []string{"claude-mythos-5", "claude-mythos-5-1", "claude-mythos-5-2"} {
		m := snap.Models[id]
		if m == nil || !m.Unpriced || len(m.Endpoints) != 0 {
			t.Errorf("%s must be listed unpriced with no managed endpoint, got %+v", id, m)
		}
	}
	h := snap.Models["claude-haiku-5-5"]
	if h == nil || len(h.Endpoints) != 1 || h.ContextLength != 100000 || h.Endpoints[0].ContextLength != 100000 {
		t.Fatalf("claude-haiku-5-5 must stay sellable with its endpoint capped at 100000 tokens, got %+v", h)
	}
}
