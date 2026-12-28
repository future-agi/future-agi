package redisstate

import (
	"context"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// lostBalance is a key whose hold "call" of 400,000 micros is in Redis, while
// its balance is gone.
func lostBalance(t *testing.T) (cs *CreditStore, pass func(time.Duration), listed func() int64) {
	t.Helper()
	cs, pass, listed = deadHolds(t)
	if bal, ok := cs.ReserveKeyHold("key1", "call", 400_000, 5*time.Minute); !ok || bal != 600_000 {
		t.Fatalf("ReserveKeyHold = (%d, %v), want (600000, true)", bal, ok)
	}
	cs.client.Redis().Del(context.Background(), cs.prefix+"key1")
	return cs, pass, listed
}

func wantNoBalance(t *testing.T, cs *CreditStore) {
	t.Helper()
	ctx, rdb := context.Background(), cs.client.Redis()
	if bal, err := rdb.Get(ctx, cs.prefix+"key1").Int64(); err != redis.Nil {
		t.Errorf("balance %d (%v), want none", bal, err)
	}
	if booked := rdb.HGetAll(ctx, cs.prefix+"key1:settled").Val(); len(booked) != 0 {
		t.Errorf("booked %v, want nothing", booked)
	}
}

func wantBalance(t *testing.T, cs *CreditStore, want int64) {
	t.Helper()
	if bal, exists, err := cs.LookupBalance("key1"); err != nil || !exists || bal != want {
		t.Errorf("LookupBalance = (%d, %v, %v), want %d", bal, exists, err, want)
	}
}

// Redis lost everything. A charge makes no balance out of its own amount, and
// is not booked: it counts once when a balance is there.
func TestCreditStore_Redis_ChargeWaitsForABalance(t *testing.T) {
	cs, _, _ := deadHolds(t)
	cs.client.Redis().Del(context.Background(), cs.prefix+"key1")
	if bal, exists, ok := cs.SettleKeyHold("key1", "call", 30_000); bal != 0 || exists || !ok {
		t.Errorf("SettleKeyHold = (%d, %v, %v), want (0, false, true)", bal, exists, ok)
	}
	wantNoBalance(t, cs)
	if seeded, answered := cs.SeedBalance("key1", 1_000_000); !seeded || !answered {
		t.Errorf("SeedBalance = (%v, %v), want (true, true)", seeded, answered)
	}
	for range 2 {
		if bal, exists, ok := cs.SettleKeyHold("key1", "call", 30_000); bal != 970_000 || !exists || !ok {
			t.Errorf("SettleKeyHold = (%d, %v, %v), want (970000, true, true)", bal, exists, ok)
		}
	}
	wantBalance(t, cs, 970_000)
}

// Redis lost only the balance: neither the end of a call nor its charge makes
// one out of the hold.
func TestCreditStore_Redis_EndOfACallMakesNoBalance(t *testing.T) {
	for name, end := range map[string]func(cs *CreditStore) (int64, bool, bool){
		"release":                  func(cs *CreditStore) (int64, bool, bool) { return cs.ReleaseKeyHold("key1", "call") },
		"charge above the hold":    func(cs *CreditStore) (int64, bool, bool) { return cs.SettleKeyHold("key1", "call", 500_000) },
		"charge below the hold":    func(cs *CreditStore) (int64, bool, bool) { return cs.SettleKeyHold("key1", "call", 30_000) },
		"charge equal to the hold": func(cs *CreditStore) (int64, bool, bool) { return cs.SettleKeyHold("key1", "call", 400_000) },
	} {
		t.Run(name, func(t *testing.T) {
			cs, _, listed := lostBalance(t)
			if bal, exists, ok := end(cs); bal != 0 || exists || !ok {
				t.Errorf("answer (%d, %v, %v), want (0, false, true)", bal, exists, ok)
			}
			wantNoBalance(t, cs)
			if n := listed(); n != 0 {
				t.Errorf("%d holds listed, want none", n)
			}
		})
	}
}

// The hold was taken from the balance that Redis lost. The next balance pays the
// whole charge and gets nothing back from the hold.
func TestCreditStore_Redis_NextBalancePaysTheWholeCharge(t *testing.T) {
	cs, pass, _ := lostBalance(t)
	cs.SettleKeyHold("key1", "call", 30_000)
	cs.SetBalance("key1", 1_000_000)
	cs.SettleKeyHold("key1", "call", 30_000)
	pass(6 * time.Minute) // the hold's time is over
	wantBalance(t, cs, 970_000)
}

// A charge that Redis booked before it lost the balance is not booked again.
func TestCreditStore_Redis_BookedChargeStaysBookedAfterALoss(t *testing.T) {
	cs, _, _ := deadHolds(t)
	cs.SettleKeyHold("key1", "call", 30_000)
	cs.client.Redis().Del(context.Background(), cs.prefix+"key1")
	if bal, exists, ok := cs.SettleKeyHold("key1", "call", 30_000); exists || !ok {
		t.Errorf("SettleKeyHold = (%d, %v, %v), want no balance, not a balance of 0", bal, exists, ok)
	}
	cs.SeedBalance("key1", 1_000_000)
	cs.SettleKeyHold("key1", "call", 30_000)
	wantBalance(t, cs, 1_000_000)
}

// The caller learns whether Redis answered: a seed without an answer is owed.
func TestCreditStore_Redis_SeedTellsWhetherRedisAnswered(t *testing.T) {
	cs, _, _ := deadHolds(t)
	if seeded, answered := cs.SeedBalance("key1", 5_000_000); seeded || !answered {
		t.Errorf("balance is there: (%v, %v), want (false, true)", seeded, answered)
	}
	cs.client.Redis().Del(context.Background(), cs.prefix+"key1")
	if seeded, answered := cs.SeedBalance("key1", 5_000_000); !seeded || !answered {
		t.Errorf("no balance: (%v, %v), want (true, true)", seeded, answered)
	}
	if seeded, answered := NewCreditStore(openBreakerClient(t), cs.prefix).SeedBalance("key1", 5_000_000); seeded || answered {
		t.Errorf("Redis away: (%v, %v), want (false, false)", seeded, answered)
	}
}
