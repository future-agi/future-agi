package metrics

import (
	"strings"
	"sync"
	"testing"
)

func TestRecordStateStoreDurability_GaugeRenderingAndConcurrency(t *testing.T) {
	r := NewRegistry()
	stores := []string{"budget", "credit", "rate_limit", "run_charge", "batch"}

	r.RecordStateStoreDurability(stores, "snapshot_only", false)
	out := r.Render()
	if !strings.Contains(out, "# TYPE agentcc_state_store_durable gauge") {
		t.Fatalf("missing gauge type header:\n%s", out)
	}
	for _, store := range stores {
		want := `agentcc_state_store_durable{reason="snapshot_only",store="` + store + `"} 0`
		if !strings.Contains(out, want) {
			t.Fatalf("missing %q in:\n%s", want, out)
		}
	}

	// Updating replaces stale reason series cleanly.
	r.RecordStateStoreDurability(stores, "durable", true)
	out = r.Render()
	if strings.Contains(out, `reason="snapshot_only"`) {
		t.Fatalf("stale snapshot_only series lingered:\n%s", out)
	}
	for _, store := range stores {
		want := `agentcc_state_store_durable{reason="durable",store="` + store + `"} 1`
		if !strings.Contains(out, want) {
			t.Fatalf("missing %q in:\n%s", want, out)
		}
	}

	// Race check under concurrent writes and renders.
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			for j := 0; j < 20; j++ {
				r.RecordStateStoreDurability(stores, "durable", idx%2 == 0)
				_ = r.Render()
			}
		}(i)
	}
	wg.Wait()
}
