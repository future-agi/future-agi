package budget

import (
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestHardBudgetBurstNeverOvershoots(t *testing.T) {
	tr := NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Org: &config.BudgetLevelConfig{
			Limit: 1.00,
			Hard:  boolPtr(true),
		},
	})

	const burst = 100
	start := make(chan struct{})
	var admitted atomic.Int64
	var blocked atomic.Int64
	var wg sync.WaitGroup
	var answered sync.WaitGroup
	answered.Add(burst)

	for i := 0; i < burst; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			res, hold := tr.ReserveBudget("", "alice", "", "gpt-4o", nil, 0.25)
			answered.Done()
			if !res.Allowed {
				blocked.Add(1)
				return
			}
			admitted.Add(1)
			answered.Wait()
			tr.RecordSpend("", "alice", "", "gpt-4o", nil, 0.25)
			hold.Release()
		}()
	}

	close(start)
	wg.Wait()

	if admitted.Load() != 4 {
		t.Fatalf("hard budget burst admission mismatch: expected exactly 4 admitted ($1.00 / $0.25), got %d (blocked=%d)",
			admitted.Load(), blocked.Load())
	}
	if blocked.Load() != burst-4 {
		t.Fatalf("expected %d blocked, got %d", burst-4, blocked.Load())
	}
	total, _ := tr.GetSpend("org", "")
	if total > 1.0001 {
		t.Fatalf("hard budget overspent: recorded spend=$%.4f > $1.00", total)
	}
}
