package logging

import (
	"encoding/json"
	"testing"
)

func TestEncodeLogs_CacheHitForcesZeroCostAndCostSource(t *testing.T) {
	t.Parallel()

	batch := []TraceRecord{
		{
			RequestID: "req-cache-1",
			Model:     "openai/gpt-4o-mini",
			Provider:  "openrouter",
			CacheHit:  true,
			Metadata:  map[string]string{"cost": "0.000022"},
		},
	}

	raw, err := encodeLogs(batch)
	if err != nil {
		t.Fatalf("encodeLogs: %v", err)
	}

	var payload logFlushPayload
	if err := json.Unmarshal(raw, &payload); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if len(payload.Logs) != 1 {
		t.Fatalf("len(Logs) = %d, want 1", len(payload.Logs))
	}
	if payload.Logs[0].Cost != 0 {
		t.Errorf("Cost = %v, want 0 on cache hit", payload.Logs[0].Cost)
	}
	if payload.Logs[0].Metadata["cost_source"] != "cache_hit" {
		t.Errorf("cost_source = %q, want cache_hit", payload.Logs[0].Metadata["cost_source"])
	}
}
