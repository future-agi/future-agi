package config

import (
	"strings"
	"testing"
)

func TestHostedModeRefusesPositiveToolMarkupPercent(t *testing.T) {
	base := hostedFixture(t)
	err := loadHostedFixture(t, base+"managed: {tool_markup_percent: 5, spend_guard: {max_usd_per_minute: 5}}\n")
	if err == nil || !strings.Contains(err.Error(), "managed.tool_markup_percent") {
		t.Fatalf("expected hosted refusal mentioning managed.tool_markup_percent, got %v", err)
	}
	if err := loadHostedFixture(t, base+"managed: {tool_markup_percent: 0, spend_guard: {max_usd_per_minute: 5}}\n"); err != nil {
		t.Fatalf("managed.tool_markup_percent=0 should pass hosted validation, got %v", err)
	}
}
