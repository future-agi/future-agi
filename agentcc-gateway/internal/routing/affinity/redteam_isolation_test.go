package affinity

import (
	"fmt"
	"testing"
	"time"
)

func TestP1_5_PromptCacheStoreZeroCrossTenantEviction(t *testing.T) {
	now := time.Date(2026, 12, 6, 0, 0, 0, 0, time.UTC)
	store := NewPromptCacheStore(128, 15*time.Minute, func() time.Time { return now })

	// Victim tenant pins its warm prompt cache key.
	store.Set("tenant-victim", "gpt-5", "victim-session-key", "provider-warm-a")

	// Noisy/adversarial tenant floods 5,000 unique keys (far exceeding store capacity).
	for i := 0; i < 5000; i++ {
		store.Set("tenant-attacker", "gpt-5", fmt.Sprintf("flood-key-%d", i), "provider-b")
	}

	// Victim tenant's sticky provider route MUST survive 100% intact (0 cross-tenant eviction).
	got, ok := store.Get("tenant-victim", "gpt-5", "victim-session-key")
	if !ok || got != "provider-warm-a" {
		t.Fatalf("P1-5 cross-tenant eviction: victim pin evicted by attacker flood (got=%q ok=%v)", got, ok)
	}
}
