package budget

import (
	"math"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

type sharedHoldLedger struct {
	mu       sync.Mutex
	spent    map[string]float64
	held     map[string]float64
	holdMeta map[string]float64
}

func newSharedHoldLedger() *sharedHoldLedger {
	return &sharedHoldLedger{
		spent:    map[string]float64{},
		held:     map[string]float64{},
		holdMeta: map[string]float64{},
	}
}

func (s *sharedHoldLedger) key(org, level, key, period string) string {
	return org + "|" + level + "|" + key + "|" + period
}

func (s *sharedHoldLedger) GetSpend(org, level, key, period string) (float64, map[string]float64, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.spent[s.key(org, level, key, period)], nil, true
}

func (s *sharedHoldLedger) RecordSpend(org, level, key, period, _ string, cost float64) (float64, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	k := s.key(org, level, key, period)
	s.spent[k] += cost
	return s.spent[k], true
}

func (s *sharedHoldLedger) ReserveHold(org, level, key, period, _, holdID string, amount, limit, _ float64, _ time.Duration, _ bool, _ ...string) (float64, bool, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	k := s.key(org, level, key, period)
	if limit > 0 && s.spent[k]+s.held[k]+amount > limit+1e-9 {
		return -1, false, true
	}
	s.held[k] += amount
	s.holdMeta[k+":"+holdID] = amount
	return s.spent[k] + s.held[k], true, true
}

func (s *sharedHoldLedger) ReleaseHold(org, level, key, period, _, holdID string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	k := s.key(org, level, key, period)
	mk := k + ":" + holdID
	if amt, ok := s.holdMeta[mk]; ok {
		s.held[k] -= amt
		if s.held[k] < 1e-12 {
			s.held[k] = 0
		}
		delete(s.holdMeta, mk)
	}
	return true
}

func TestInvalidEstimatesFailClosedOnHardBudget(t *testing.T) {
	tr := NewTracker(config.BudgetsConfig{
		Enabled:       true,
		DefaultPeriod: "daily",
		Org:           &config.BudgetLevelConfig{Limit: 1.00, Hard: boolPtr(true)},
	})
	for _, bad := range []float64{math.NaN(), math.Inf(1), math.Inf(-1), -0.5} {
		res, hold := tr.ReserveBudget("", "alice", "", "gpt-4o", nil, bad)
		if res.Allowed || hold != nil {
			t.Fatalf("NaN/Inf/negative bypass: estimate=%v allowed=%v hold=%v (must fail closed)", bad, res.Allowed, hold)
		}
	}
}

// A burst over three replicas: every admitted call keeps its hold until the whole
// burst has its answer, so holds alone must keep it within the limit.
func TestMultiReplicaHardBudgetBurstNeverOvershoots(t *testing.T) {
	shared := newSharedHoldLedger()
	makeReplica := func() *Tracker {
		tr := NewTracker(config.BudgetsConfig{
			Enabled:       true,
			DefaultPeriod: "daily",
			Org:           &config.BudgetLevelConfig{Limit: 1.00, Hard: boolPtr(true)},
		})
		tr.SetGlobalBudgetBackend(shared)
		return tr
	}
	replicas := []*Tracker{makeReplica(), makeReplica(), makeReplica()}

	const totalRequests = 60
	start := make(chan struct{})
	var admitted atomic.Int64
	var wg, answered sync.WaitGroup
	answered.Add(totalRequests)

	for i := 0; i < totalRequests; i++ {
		wg.Add(1)
		replica := replicas[i%len(replicas)]
		go func() {
			defer wg.Done()
			<-start
			res, hold := replica.ReserveBudget("", "alice", "", "gpt-4o", nil, 0.25)
			answered.Done()
			if !res.Allowed {
				return
			}
			admitted.Add(1)
			answered.Wait()
			replica.RecordSpend("", "alice", "", "gpt-4o", nil, 0.25)
			hold.Release()
		}()
	}

	close(start)
	wg.Wait()

	if admitted.Load() != 4 {
		t.Fatalf("multi-replica budget overdraft: expected exactly 4 admitted across 3 replicas ($1.00 / $0.25), got %d", admitted.Load())
	}
}
