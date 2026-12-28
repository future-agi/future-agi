package keyscope

import (
	"math"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// forgetfulShared counts each id once. It can lose its answers, or refuse the charges.
type forgetfulShared struct {
	mu       sync.Mutex
	counted  map[string]float64
	usd      float64
	sends    int
	takes    time.Duration // for each send
	silent   bool          // counts, and does not confirm
	refusing bool
	// What happens while a charge is on its way, and after the counter was read.
	inSend, afterRead func()
}

func (f *forgetfulShared) RecordSpendOnce(id, _, _, _, _, _ string, cost float64) (float64, bool) {
	time.Sleep(f.takes)
	f.mu.Lock()
	f.sends++
	f.mu.Unlock()
	if f.inSend != nil {
		f.inSend()
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.refusing {
		return -1, false
	}
	old, ok := f.counted[id]
	if ok && old != cost {
		panic("one id with two amounts")
	}
	if !ok {
		f.counted[id] = cost
		f.usd += cost
	}
	return f.usd, !f.silent
}

func (f *forgetfulShared) GetSpend(_, _, _, _ string) (float64, map[string]float64, bool) {
	f.mu.Lock()
	usd := f.usd
	f.mu.Unlock()
	if f.afterRead != nil {
		f.afterRead()
	}
	return usd, nil, true
}

func (f *forgetfulShared) Available() bool { return true }

func (f *forgetfulShared) set(silent, refusing bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.silent, f.refusing = silent, refusing
}

func TestGrantSendsAnOpenChargeAgainWithItsIDAndAmount(t *testing.T) {
	grant, now := Budget{Period: PeriodGrant}, time.Now()
	f := &forgetfulShared{counted: map[string]float64{}}
	s := NewSpend(f)
	record := func(micros int64) { s.Record("org", "key", grant, micros, now) }
	f.silent = true
	record(100_000) // counted, and not confirmed
	record(200_000) // waits for the first one
	record(300_000)
	if f.sends != 3 || len(f.counted) != 1 {
		t.Fatalf("%d sends of %d charges, want the first one 3 times", f.sends, len(f.counted))
	}
	f.silent = false
	record(50_000)
	if got := s.Spent("org", "key", grant, now); got != 650_000 {
		t.Fatalf("spent %d of 650000", got)
	}
	if len(s.open) != 0 || len(f.counted) != 2 {
		t.Fatalf("%d open, %d charges, want none and 2", len(s.open), len(f.counted))
	}
}

// A store that refuses for long gets one send for each new charge, and nothing piles up.
func TestGrantKeepsOneChargeOpenWhileTheStoreRefuses(t *testing.T) {
	grant, now := Budget{Period: PeriodGrant}, time.Now()
	f := &forgetfulShared{counted: map[string]float64{}, refusing: true}
	s := NewSpend(f)
	for range 1_000 {
		s.Record("org", "key", grant, 100, now)
	}
	if o := s.open[spendKey{"org", "key"}]; f.sends != 1_000 || len(o.sent) != 1 || o.micros() != 100_000 {
		t.Fatalf("%d sends, %d open with %d, want 1000, 1 and 100000", f.sends, len(o.sent), o.micros())
	}
	f.refusing = false
	s.Record("org", "key", grant, 100, now)
	if got := s.Spent("org", "key", grant, now); got != 100_100 || f.sends != 1_002 {
		t.Fatalf("spent %d after %d sends, want 100100 after 1002", got, f.sends)
	}
}

// Calls of one key that end together, while the store refuses, loses its answers and then
// answers: what is open does not pile up, a check sees all that was spent, and the store
// has the exact sum at the end.
func TestGrantCallsThatEndTogether(t *testing.T) {
	grant, now := Budget{Period: PeriodGrant}, time.Now()
	f := &forgetfulShared{counted: map[string]float64{}, takes: 200 * time.Microsecond}
	s := NewSpend(f)
	const calls, rounds = 50, 20
	var spent atomic.Int64
	stop, checked := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(checked)
		for {
			select {
			case <-stop:
				return
			default:
			}
			if want, got := spent.Load(), s.Spent("org", "key", grant, now); got < want {
				t.Errorf("a check sees %d of %d", got, want)
				return
			}
		}
	}()
	for _, store := range []struct{ silent, refusing bool }{{refusing: true}, {silent: true}, {}} {
		f.set(store.silent, store.refusing)
		var wg sync.WaitGroup
		for range calls {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for range rounds {
					s.Record("org", "key", grant, 7, now)
					spent.Add(7)
				}
			}()
		}
		wg.Wait()
		if o := s.open[spendKey{"org", "key"}]; o != nil && len(o.sent) > calls {
			t.Errorf("%d charges are open after %d calls, %d at once", len(o.sent), calls*rounds, calls)
		}
	}
	// The last call that sent can have left something open (sendOpenFor).
	for range calls {
		if len(s.open) > 0 {
			s.Record("org", "key", grant, 7, now)
			spent.Add(7)
		}
	}
	close(stop)
	<-checked
	all := spent.Load()
	if got := int64(math.Round(f.usd * 1_000_000)); got != all || len(s.open) != 0 {
		t.Fatalf("the store has %d of %d, and %d keys are open", got, all, len(s.open))
	}
}

// A call does not send for the others for as long as they come: here one more ends during
// each send.
func TestGrantCallSendsForTheOthersForAShortTime(t *testing.T) {
	grant, now := Budget{Period: PeriodGrant}, time.Now()
	f := &forgetfulShared{counted: map[string]float64{}, refusing: true}
	s := NewSpend(f)
	calls := 0
	record := func() {
		calls++
		s.Record("org", "key", grant, 7, now)
	}
	record()
	f.set(false, false)
	f.sends, f.takes = 0, 10*time.Millisecond
	f.inSend = func() {
		if f.sends < 100 {
			record()
		}
	}
	record()
	if f.sends > 50 {
		t.Errorf("one call sent %d times, 10 ms each", f.sends)
	}
	f.inSend = nil
	record()
	if got := int64(math.Round(f.usd * 1_000_000)); got != int64(calls)*7 || len(s.open) != 0 {
		t.Fatalf("the store has %d of %d, and %d keys are open", got, calls*7, len(s.open))
	}
}

// An open charge that the store confirms while a check reads is not missed by that check.
func TestGrantCheckDuringAConfirmation(t *testing.T) {
	grant, now := Budget{Period: PeriodGrant}, time.Now()
	f := &forgetfulShared{counted: map[string]float64{}, refusing: true}
	s := NewSpend(f)
	s.Record("org", "key", grant, 100_000, now)
	f.afterRead = func() {
		f.set(false, false)
		s.Record("org", "key", grant, 50_000, now)
	}
	if got := s.Spent("org", "key", grant, now); got < 100_000 {
		t.Fatalf("a check sees %d of 100000", got)
	}
}

func (f *forgetfulShared) RecordLateSpend(id, org, level, key, period, model string, cost float64) bool {
	_, ok := f.RecordSpendOnce(id, org, level, key, period, model, cost)
	return ok
}
