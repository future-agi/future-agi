package redisstate

import (
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
)

func callMarkTestStore(t *testing.T) (*CallMarkStore, *FinalCostStore, *ManagedCreditStore) {
	t.Helper()
	calls, ledger := finalCostTestStore(t)
	return NewCallMarkStore(ledger.client, ledger.prefix), calls, ledger
}

func callMark(t *testing.T, org, hold string, micros, number int64) finalcost.Mark {
	t.Helper()
	rec := waitingCall(org, hold)
	rec.Version, rec.Fallback.BilledMicros = finalcost.RecordVersion, micros
	raw, err := json.Marshal(rec)
	if err != nil {
		t.Fatal(err)
	}
	return finalcost.Mark{OrgID: org, HoldID: hold, Record: raw, SentAt: at(50), Due: at(100), Number: number}
}

func (m *CallMarkStore) left(t *testing.T) int64 {
	t.Helper()
	n, err := m.store.redis.client.Redis().Exists(bg, m.store.keys...).Result()
	if err != nil {
		t.Fatal(err)
	}
	return n
}

// The store keeps the mark with the highest number, in whatever order they arrive, and
// gives it to one worker when it is due.
func TestCallMarkStoreKeepsTheLatestMark(t *testing.T) {
	m, _, _ := callMarkTestStore(t)
	for _, number := range []int64{1, 3, 3, 2} {
		mark := callMark(t, "org", "req", number*10, number)
		if number == 3 {
			mark.Due = at(200)
		}
		if err := m.Put(bg, mark); err != nil {
			t.Fatal(err)
		}
	}
	for _, key := range m.store.redis.markKeys() {
		if ttl := m.store.redis.client.Redis().PTTL(bg, key).Val(); ttl > 0 && ttl <= 6*24*time.Hour || ttl == -1 {
			t.Errorf("%s lives for %v", key, ttl)
		}
	}
	if c, err := m.Claim(bg, at(199), at(300)); c != nil || err != nil {
		t.Fatalf("claimed %+v (%v) before it was due", c, err)
	}
	c, err := m.Claim(bg, at(200), at(300))
	if err != nil || c == nil || c.Fallback.BilledMicros != 30 {
		t.Fatalf("claimed %+v (%v)", c, err)
	}
	if again, err := m.Claim(bg, at(299), at(400)); again != nil || err != nil {
		t.Fatalf("a second worker claimed %+v (%v)", again, err)
	}
	taken, err := m.Claim(bg, at(300), at(400))
	if err != nil || taken == nil {
		t.Fatalf("after the lease: %+v (%v)", taken, err)
	}
	if err := m.End(bg, c); !errors.Is(err, finalcost.ErrLost) {
		t.Errorf("the first worker ended it: %v", err)
	}
	if err := m.End(bg, taken); err != nil || m.left(t) != 0 {
		t.Errorf("%d keys left (%v)", m.left(t), err)
	}
}

// Whatever ends a call ends its mark, also when it is not the first to end it.
func TestTheEndOfACallEndsItsMark(t *testing.T) {
	rec := func(marked bool) billing.Settlement {
		return billing.Settlement{RequestID: "req", OrgID: "org", BilledMicros: 40, Marked: marked}
	}
	for name, tc := range map[string]struct {
		end  func(*FinalCostStore, *ManagedCreditStore) error
		left bool
	}{
		"settled": {end: func(_ *FinalCostStore, l *ManagedCreditStore) error {
			_, err := l.Settle(bg, "org", "req", rec(true))
			return err
		}},
		"voided": {end: func(_ *FinalCostStore, l *ManagedCreditStore) error {
			_, err := l.Void(bg, "org", "req", rec(true))
			return err
		}},
		"settled before": {end: func(_ *FinalCostStore, l *ManagedCreditStore) error {
			_, first := l.Settle(bg, "org", "req", rec(false))
			_, err := l.Settle(bg, "org", "req", rec(true))
			return errors.Join(first, err)
		}},
		"waits": {end: func(s *FinalCostStore, _ *ManagedCreditStore) error {
			return s.Save(bg, waitingCall("org", "req"), at(100), upTo(5))
		}},
		"cannot wait": {left: true, end: func(s *FinalCostStore, _ *ManagedCreditStore) error {
			return ignore(s.Save(bg, waitingCall("org", "req"), at(100), upTo(0)), finalcost.ErrOrgFull)
		}},
		"another one ends": {left: true, end: func(_ *FinalCostStore, l *ManagedCreditStore) error {
			r := rec(true)
			_, err := l.Settle(bg, "org", "req2", r)
			return err
		}},
		"not marked": {left: true, end: func(_ *FinalCostStore, l *ManagedCreditStore) error {
			_, err := l.Settle(bg, "org", "req", rec(false))
			return err
		}},
	} {
		t.Run(name, func(t *testing.T) {
			m, calls, ledger := callMarkTestStore(t)
			mustGrant(t, ledger, "org", 1_000, 1, 0)
			if err := m.Put(bg, callMark(t, "org", "req", 10, 1)); err != nil {
				t.Fatal(err)
			}
			if err := tc.end(calls, ledger); err != nil {
				t.Fatal(err)
			}
			if left := m.left(t) != 0; left != tc.left {
				t.Errorf("a mark is left: %v, want %v", left, tc.left)
			}
		})
	}
}

func ignore(err, expected error) error {
	if errors.Is(err, expected) {
		return nil
	}
	return err
}

// The calls that run count for no limit of the calls that wait.
func TestMarksTakeNoPlaceOfAWaitingCall(t *testing.T) {
	m, calls, _ := callMarkTestStore(t)
	for i, hold := range []string{"a", "b", "c"} {
		if err := m.Put(bg, callMark(t, "org", hold, 10, int64(i+1))); err != nil {
			t.Fatal(err)
		}
	}
	if err := calls.Save(bg, waitingCall("org", "w"), at(100), upTo(1)); err != nil {
		t.Fatal(err)
	}
	c, err := m.Claim(bg, at(100), at(200))
	if err != nil || c == nil {
		t.Fatalf("%+v, %v", c, err)
	}
	if err := m.End(bg, c); err != nil {
		t.Fatal(err)
	}
	if err := calls.Save(bg, waitingCall("org", "w2"), at(100), upTo(1)); !errors.Is(err, finalcost.ErrOrgFull) {
		t.Errorf("a second call waits: %v", err)
	}
}
