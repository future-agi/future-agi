package pricecards

import (
	"strings"
	"testing"
	"time"
)

func TestBundledAnthropicDirectCardFreshnessAndExpiryTelemetry(t *testing.T) {
	card, err := LoadBundledAnthropicDirect()
	if err != nil {
		t.Fatalf("failed to load bundled anthropic direct card: %v", err)
	}
	if card.Provider != "anthropic-direct" {
		t.Fatalf("provider = %q, want anthropic-direct", card.Provider)
	}
	now := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)
	if err := card.CheckCIFreshness(now, DefaultCIMinRemainingDays); err != nil {
		t.Fatalf("60-day CI freshness gate failed: %v", err)
	}
	healthy := card.EvaluateExpiry(now)
	if healthy.Stale || healthy.NearStale || healthy.Warning != "" {
		t.Fatalf("expected healthy card at as_of, got %+v", healthy)
	}
	near := card.EvaluateExpiry(now.Add(80 * 24 * time.Hour))
	if !near.NearStale || near.Stale || near.Warning == "" {
		t.Fatalf("expected near-stale warning at day 80, got %+v", near)
	}
	if !strings.Contains(PrometheusGaugeLine(near), `pricecard_days_until_stale{provider="anthropic-direct"`) {
		t.Fatalf("missing prometheus gauge")
	}
	stale := card.EvaluateExpiry(now.Add(91 * 24 * time.Hour))
	if !stale.Stale || !stale.NearStale || !strings.Contains(stale.Warning, "expired") {
		t.Fatalf("expected stale warning after 90 days, got %+v", stale)
	}
}
