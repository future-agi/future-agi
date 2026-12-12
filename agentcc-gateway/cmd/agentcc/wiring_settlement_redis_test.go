package main

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The outbox and dead-letter keys must not be evictable: an allkeys-*
// policy warns at start-up, noeviction (and volatile-*, which spares keys
// without a TTL) does not, and an unreadable policy never blocks start.
func TestWarnEvictableSettlementRedis(t *testing.T) {
	for policy, warns := range map[string]bool{"allkeys-lru": true, "allkeys-lfu": true, "allkeys-random": true,
		"noeviction": false, "volatile-lru": false, "": false} {
		var got []string
		warnEvictableSettlementRedis(func() (string, error) { return policy, nil }, func(m string) { got = append(got, m) })
		if (len(got) > 0) != warns {
			t.Errorf("policy %q: warnings %v, want warn=%v", policy, got, warns)
		}
		for _, m := range got {
			if !strings.Contains(m, "noeviction") || !strings.Contains(m, policy) {
				t.Errorf("warning %q does not name the policy and the fix", m)
			}
		}
	}
	var got []string
	warnEvictableSettlementRedis(func() (string, error) { return "", errors.New("NOPERM") }, func(m string) { got = append(got, m) })
	if len(got) != 0 {
		t.Fatalf("an unreadable policy warned: %v", got)
	}
}

// The requirement is documented with the settlement flag.
func TestManagedToolMeteringDocNamesTheRedisRequirement(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "docs", "gateway", "managed-tool-metering.md"))
	if err != nil {
		t.Fatalf("no managed tool metering doc: %v", err)
	}
	doc := string(raw)
	for _, want := range []string{"maxmemory-policy", "noeviction", "tool_settlement_emit", "platform_loss_micros", "retry_managed_dead_letter"} {
		if !strings.Contains(doc, want) {
			t.Errorf("the doc never mentions %q", want)
		}
	}
}
