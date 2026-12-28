package redisstate

import (
	"context"
	"fmt"
	"testing"
	"time"
)

// ---------------------------------------------------------------------------
// Unit tests (no Redis)
// ---------------------------------------------------------------------------

func TestCreditStore_NilClient(t *testing.T) {
	cs := NewCreditStore(nil, "test:credits:")
	if cs.Available() {
		t.Fatal("expected not available with nil client")
	}

	bal, ok := cs.GetBalance("key1")
	if ok || bal != -1 {
		t.Errorf("GetBalance = (%d, %v), want (-1, false)", bal, ok)
	}

	bal, ok = cs.DeductMicros("key1", 100)
	if ok || bal != -1 {
		t.Errorf("DeductMicros = (%d, %v), want (-1, false)", bal, ok)
	}

	bal, ok = cs.AddMicros("key1", 100)
	if ok || bal != -1 {
		t.Errorf("AddMicros = (%d, %v), want (-1, false)", bal, ok)
	}

	ok = cs.SetBalance("key1", 100)
	if ok {
		t.Fatal("SetBalance should return false with nil client")
	}
}

func TestCreditStore_UnavailableClient(t *testing.T) {
	client := openBreakerClient(t)

	cs := NewCreditStore(client, "test:credits:")
	if cs.Available() {
		t.Fatal("expected not available with open circuit")
	}

	bal, ok := cs.GetBalance("key1")
	if ok || bal != -1 {
		t.Errorf("GetBalance = (%d, %v), want (-1, false)", bal, ok)
	}
}

// ---------------------------------------------------------------------------
// Integration tests (require real Redis)
// ---------------------------------------------------------------------------

func TestCreditStore_Redis_SetAndGetBalance(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:"+ts+":")

	keyID := "key-" + ts

	// Set initial balance ($10 = 10,000,000 microdollars).
	ok := cs.SetBalance(keyID, 10_000_000)
	if !ok {
		t.Fatal("expected SetBalance to succeed")
	}

	bal, ok := cs.GetBalance(keyID)
	if !ok {
		t.Fatal("expected GetBalance to succeed")
	}
	if bal != 10_000_000 {
		t.Errorf("balance = %d, want 10000000", bal)
	}
}

func TestCreditStore_Redis_DeductMicros(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:deduct:"+ts+":")

	keyID := "key-deduct-" + ts

	// Set $10 balance.
	cs.SetBalance(keyID, 10_000_000)

	// Deduct $2.50 (2,500,000 micros).
	newBal, ok := cs.DeductMicros(keyID, 2_500_000)
	if !ok {
		t.Fatal("expected DeductMicros to succeed")
	}
	if newBal != 7_500_000 {
		t.Errorf("balance after deduct = %d, want 7500000", newBal)
	}

	// Verify via GetBalance.
	bal, ok := cs.GetBalance(keyID)
	if !ok {
		t.Fatal("expected GetBalance to succeed")
	}
	if bal != 7_500_000 {
		t.Errorf("GetBalance = %d, want 7500000", bal)
	}
}

func TestCreditStore_Redis_AddMicros(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:add:"+ts+":")

	keyID := "key-add-" + ts

	// Set $5 balance.
	cs.SetBalance(keyID, 5_000_000)

	// Add $3 (3,000,000 micros).
	newBal, ok := cs.AddMicros(keyID, 3_000_000)
	if !ok {
		t.Fatal("expected AddMicros to succeed")
	}
	if newBal != 8_000_000 {
		t.Errorf("balance after add = %d, want 8000000", newBal)
	}
}

func TestCreditStore_Redis_DeductBelowZero(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:belowzero:"+ts+":")

	keyID := "key-belowzero-" + ts

	// Set $1 balance.
	cs.SetBalance(keyID, 1_000_000)

	// Deduct $2 — the Lua script checks balance >= amount, so over-deduct is
	// refused with -1 and balance stays intact.
	newBal, ok := cs.DeductMicros(keyID, 2_000_000)
	if !ok {
		t.Fatal("expected DeductMicros to succeed")
	}
	if newBal != -1 {
		t.Errorf("balance after over-deduct = %d, want -1 (insufficient funds)", newBal)
	}
	if bal, ok := cs.GetBalance(keyID); !ok || bal != 1_000_000 {
		t.Errorf("balance after rejected over-deduct = (%d, %v), want (1000000, true)", bal, ok)
	}
}

func TestCreditStore_Redis_DeductFromZeroBalance(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:zerodeduct:"+ts+":")

	keyID := "key-zero-" + ts

	// Set zero balance.
	cs.SetBalance(keyID, 0)

	// Deduct should be rejected by the Lua script (balance <= 0).
	newBal, ok := cs.DeductMicros(keyID, 1_000_000)
	if !ok {
		t.Fatal("expected DeductMicros to succeed (Lua returns -1)")
	}
	if newBal != -1 {
		t.Errorf("balance = %d, want -1 (rejected by Lua)", newBal)
	}
}

func TestCreditStore_Redis_ForceDeductMicros(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:forcededuct:"+ts+":")

	keyID := "key-force-" + ts

	// Set $5 balance.
	cs.SetBalance(keyID, 5_000_000)

	// Force-deduct $3 — should succeed.
	newBal, ok := cs.ForceDeductMicros(keyID, 3_000_000)
	if !ok {
		t.Fatal("expected ForceDeductMicros to succeed")
	}
	if newBal != 2_000_000 {
		t.Errorf("balance after force-deduct = %d, want 2000000", newBal)
	}

	// Force-deduct $5 more — should go negative (no balance check).
	newBal, ok = cs.ForceDeductMicros(keyID, 5_000_000)
	if !ok {
		t.Fatal("expected ForceDeductMicros to succeed even going negative")
	}
	if newBal != -3_000_000 {
		t.Errorf("balance after over-deduct = %d, want -3000000", newBal)
	}
}

func TestCreditStore_Redis_ForceDeductFromZeroBalance(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:forcezero:"+ts+":")

	keyID := "key-forcezero-" + ts

	// Set zero balance.
	cs.SetBalance(keyID, 0)

	// ForceDeduct should still deduct (unlike DeductMicros which returns -1).
	newBal, ok := cs.ForceDeductMicros(keyID, 1_000_000)
	if !ok {
		t.Fatal("expected ForceDeductMicros to succeed")
	}
	if newBal != -1_000_000 {
		t.Errorf("balance = %d, want -1000000", newBal)
	}
}

func TestCreditStore_Redis_SeedBalance(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:seed:"+ts+":")

	keyID := "key-seed-" + ts

	// First seed should succeed (key doesn't exist).
	ok, _ := cs.SeedBalance(keyID, 10_000_000)
	if !ok {
		t.Fatal("expected first SeedBalance to succeed")
	}

	bal, ok := cs.GetBalance(keyID)
	if !ok {
		t.Fatal("expected GetBalance to succeed")
	}
	if bal != 10_000_000 {
		t.Errorf("balance = %d, want 10000000", bal)
	}

	// Second seed should be a no-op (SETNX fails, key exists).
	ok, _ = cs.SeedBalance(keyID, 20_000_000)
	if ok {
		t.Fatal("expected second SeedBalance to return false (key exists)")
	}

	// Balance should remain unchanged.
	bal, ok = cs.GetBalance(keyID)
	if !ok {
		t.Fatal("expected GetBalance to succeed")
	}
	if bal != 10_000_000 {
		t.Errorf("balance after second seed = %d, want 10000000 (unchanged)", bal)
	}
}

func TestCreditStore_Redis_SeedDoesNotOverwriteTraffic(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:seedtraffic:"+ts+":")

	keyID := "key-seedtraffic-" + ts

	// Simulate real traffic setting a balance via SetBalance (unconditional).
	cs.SetBalance(keyID, 8_000_000)

	// Seed should not overwrite the traffic-set balance.
	ok, _ := cs.SeedBalance(keyID, 15_000_000)
	if ok {
		t.Fatal("expected SeedBalance to return false when key already exists from traffic")
	}

	bal, ok := cs.GetBalance(keyID)
	if !ok {
		t.Fatal("expected GetBalance to succeed")
	}
	if bal != 8_000_000 {
		t.Errorf("balance = %d, want 8000000 (traffic value preserved)", bal)
	}
}

func TestCreditStore_NilClient_SeedBalance(t *testing.T) {
	cs := NewCreditStore(nil, "test:credits:")
	ok, _ := cs.SeedBalance("key1", 100)
	if ok {
		t.Fatal("SeedBalance should return false with nil client")
	}
}

func TestCreditStore_Redis_NonexistentKey(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	cs := NewCreditStore(client, "test:credits:nokey:"+ts+":")

	bal, ok := cs.GetBalance("nonexistent-" + ts)
	if !ok {
		t.Fatal("expected ok=true for nonexistent key")
	}
	if bal != 0 {
		t.Errorf("balance = %d, want 0 for nonexistent key", bal)
	}
}

// A gateway that dies during a call leaves its hold behind. The key gets it
// back at its next call, also when that comes much later.
func TestCreditStore_Redis_HoldOfAQuietKeyComesBack(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()
	ctx, rdb := context.Background(), client.Redis()
	now := time.Now()
	cs := NewCreditStore(client, "test:credits:quiet:")
	cs.now = func() time.Time { return now }
	keys := []string{cs.prefix + "key1", cs.prefix + "key1:holds", cs.prefix + "key1:holdexp"}
	rdb.Del(ctx, keys...) // a test that was stopped leaves them behind
	defer rdb.Del(ctx, keys...)

	cs.SetBalance("key1", 1_000_000)
	if bal, ok := cs.ReserveKeyHold("key1", "hold-1", 400_000, 5*time.Minute); !ok || bal != 600_000 {
		t.Fatalf("ReserveKeyHold = (%d, %v), want (600000, true)", bal, ok)
	}
	for _, key := range keys[1:] {
		if left := rdb.PTTL(ctx, key).Val(); left > 0 {
			t.Errorf("%s expires in %v", key, left)
		}
		rdb.Expire(ctx, key, 10*time.Minute) // as a gateway before this version does
	}
	cs.ReserveKeyHold("key1", "hold-2", 1, 5*time.Minute)
	const quiet = 7 * 24 * time.Hour
	now = now.Add(quiet)
	for _, key := range keys {
		if left := rdb.PTTL(ctx, key).Val(); left > 0 && left <= quiet {
			rdb.Del(ctx, key) // Redis has dropped it by now
		}
	}
	if bal, ok := cs.GetBalance("key1"); !ok || bal != 1_000_000 {
		t.Errorf("GetBalance after a quiet week = (%d, %v), want (1000000, true)", bal, ok)
	}
}

// The answer to a hold that is sent twice never looks like a refusal, also when
// another gateway took the balance below zero in between.
func TestCreditStore_Redis_HoldSentTwiceBelowZeroIsNoRefusal(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()
	cs := NewCreditStore(client, "test:credits:twice:")
	keys := []string{cs.prefix + "key1", cs.prefix + "key1:holds", cs.prefix + "key1:holdexp"}
	client.Redis().Del(context.Background(), keys...)
	defer client.Redis().Del(context.Background(), keys...)

	cs.SetBalance("key1", 100_000)
	cs.ReserveKeyHold("key1", "hold-1", 100_000, time.Minute)
	cs.ForceDeductMicros("key1", 5_000)
	if bal, ok := cs.ReserveKeyHold("key1", "hold-1", 100_000, time.Minute); !ok || bal != 0 {
		t.Errorf("ReserveKeyHold sent twice = (%d, %v), want (0, true)", bal, ok)
	}
	if bal, _, _ := cs.ReleaseKeyHold("key1", "hold-1"); bal != 95_000 {
		t.Errorf("balance after the release = %d, want 95000", bal)
	}
}

// deadHolds is a key of 1,000,000 micros on a clock that the test moves.
func deadHolds(t *testing.T) (cs *CreditStore, pass func(time.Duration), listed func() int64) {
	client := skipIfNoRedis(t)
	ctx, rdb := context.Background(), client.Redis()
	now := time.Now()
	cs = NewCreditStore(client, "test:credits:"+t.Name()+":")
	cs.now = func() time.Time { return now }
	key := cs.prefix + "key1"
	clean := func() { rdb.Del(ctx, key, key+":holds", key+":holdexp", key+":settled") }
	clean()
	t.Cleanup(func() { clean(); client.Close() })
	cs.SetBalance("key1", 1_000_000)
	return cs, func(d time.Duration) { now = now.Add(d) }, func() int64 {
		return max(rdb.HLen(ctx, key+":holds").Val(), rdb.ZCard(ctx, key+":holdexp").Val())
	}
}

// The hold of a gateway that died comes back once. What that gateway still
// sent, and Redis runs late, does not add it again, and the charge counts once.
func TestCreditStore_Redis_DeadHoldComesBackOnce(t *testing.T) {
	cs, pass, listed := deadHolds(t)
	cs.ReserveKeyHold("key1", "dead", 1_000_000, 5*time.Minute)
	pass(4 * time.Minute)
	if bal, _ := cs.GetBalance("key1"); bal != 0 {
		t.Fatalf("balance before the hold ends = %d, want 0", bal)
	}
	pass(2 * time.Minute)
	// The next call needs the whole balance.
	if bal, ok := cs.ReserveKeyHold("key1", "next", 1_000_000, 5*time.Minute); !ok || bal != 0 {
		t.Fatalf("next call = (%d, %v), want (0, true)", bal, ok)
	}
	for _, step := range []struct {
		name string
		run  func() (bal int64, exists, ok bool)
		want int64
	}{
		{"next call ends", func() (int64, bool, bool) { return cs.ReleaseKeyHold("key1", "next") }, 1_000_000},
		{"second read", func() (int64, bool, bool) {
			bal, exists, err := cs.LookupBalance("key1")
			return bal, exists, err == nil
		}, 1_000_000},
		{"late release", func() (int64, bool, bool) { return cs.ReleaseKeyHold("key1", "dead") }, 1_000_000},
		{"late charge", func() (int64, bool, bool) { return cs.SettleKeyHold("key1", "dead", 30_000) }, 970_000},
		{"late charge again", func() (int64, bool, bool) { return cs.SettleKeyHold("key1", "dead", 30_000) }, 970_000},
		{"release after the charge", func() (int64, bool, bool) { return cs.ReleaseKeyHold("key1", "dead") }, 970_000},
	} {
		if bal, exists, ok := step.run(); !ok || !exists || bal != step.want {
			t.Errorf("%s: balance (%d, %v, %v), want (%d, true, true)", step.name, bal, exists, ok, step.want)
		}
	}
	if n := listed(); n != 0 {
		t.Errorf("%d holds listed, want none", n)
	}
}

// The lists have no expiry, so the calls on the key must empty them. One call
// gives at most 64 holds back.
func TestCreditStore_Redis_DeadHoldsDoNotPileUp(t *testing.T) {
	t.Run("many at once", func(t *testing.T) {
		cs, pass, listed := deadHolds(t)
		for i := range 200 {
			cs.ReserveKeyHold("key1", fmt.Sprint("dead-", i), 1_000, 5*time.Minute)
		}
		pass(6 * time.Minute)
		for _, want := range []int64{864_000, 928_000, 992_000, 1_000_000} {
			if bal, _ := cs.GetBalance("key1"); bal != want {
				t.Errorf("balance %d, want %d", bal, want)
			}
		}
		if n := listed(); n != 0 {
			t.Errorf("%d holds listed, want none", n)
		}
	})
	t.Run("a refused call gives them back too", func(t *testing.T) {
		cs, pass, _ := deadHolds(t)
		for i := range 200 {
			cs.ReserveKeyHold("key1", fmt.Sprint("dead-", i), 5_000, 5*time.Minute)
		}
		pass(6 * time.Minute)
		for try, want := range []int64{-1, -1, 60_000} { // -1 is a refusal
			if bal, _ := cs.ReserveKeyHold("key1", "next", 900_000, 5*time.Minute); bal != want {
				t.Errorf("try %d: hold = %d, want %d", try+1, bal, want)
			}
		}
	})
	t.Run("one with each call", func(t *testing.T) {
		cs, pass, listed := deadHolds(t)
		most := int64(0)
		for i := range 500 {
			cs.ReserveKeyHold("key1", fmt.Sprint("dead-", i), 1_000, 5*time.Minute)
			cs.ReserveKeyHold("key1", fmt.Sprint("live-", i), 1_000, 5*time.Minute)
			cs.SettleKeyHold("key1", fmt.Sprint("live-", i), 100)
			most = max(most, listed())
			pass(time.Minute)
		}
		if most > 5 {
			t.Errorf("%d holds listed at once, want the 5 of the last 5 minutes", most)
		}
		pass(6 * time.Minute)
		if bal, _ := cs.GetBalance("key1"); bal != 950_000 || listed() != 0 {
			t.Errorf("balance %d and %d holds listed, want 950000 and none", bal, listed())
		}
	})
}

// Redis lost only the balance. An old hold makes no balance out of its own
// amount, and adds nothing to the balance that is seeded later.
func TestCreditStore_Redis_DeadHoldOfALostBalance(t *testing.T) {
	for _, after := range []time.Duration{time.Minute, 7 * time.Minute, 24 * time.Hour} {
		for _, read := range []bool{false, true} {
			t.Run(fmt.Sprintf("seeded after %v, read before %v", after, read), func(t *testing.T) {
				cs, pass, listed := deadHolds(t)
				cs.ReserveKeyHold("key1", "dead", 400_000, 5*time.Minute)
				cs.client.Redis().Del(context.Background(), cs.prefix+"key1")
				pass(after)
				if read {
					if bal, exists, err := cs.LookupBalance("key1"); exists || err != nil {
						t.Errorf("LookupBalance = (%d, %v, %v), want an absent balance", bal, exists, err)
					}
				}
				if seeded, _ := cs.SeedBalance("key1", 1_000_000); !seeded {
					t.Error("no balance seeded")
				}
				pass(6 * time.Minute)
				if bal, _ := cs.GetBalance("key1"); bal != 1_000_000 || listed() != 0 {
					t.Errorf("balance %d and %d holds listed, want 1000000 and none", bal, listed())
				}
			})
		}
	}
}

// Each gateway seeds at its start, while calls of the others run.
func TestCreditStore_Redis_SeedDuringACall(t *testing.T) {
	t.Run("the balance is there", func(t *testing.T) {
		cs, _, _ := deadHolds(t)
		cs.ReserveKeyHold("key1", "running", 400_000, 5*time.Minute)
		if seeded, _ := cs.SeedBalance("key1", 5_000_000); seeded {
			t.Error("the seed changed a balance that is there")
		}
		if bal, _, _ := cs.ReleaseKeyHold("key1", "running"); bal != 1_000_000 {
			t.Errorf("balance after the release = %d, want 1000000", bal)
		}
	})
	// The new balance does not have the hold deducted, so the call pays in full.
	t.Run("the balance was lost", func(t *testing.T) {
		cs, _, _ := deadHolds(t)
		cs.ReserveKeyHold("key1", "running", 400_000, 5*time.Minute)
		cs.client.Redis().Del(context.Background(), cs.prefix+"key1")
		if seeded, _ := NewCreditStore(cs.client, cs.prefix).SeedBalance("key1", 1_000_000); !seeded {
			t.Fatal("no balance seeded")
		}
		if bal, _, _ := cs.ReleaseKeyHold("key1", "running"); bal != 1_000_000 {
			t.Errorf("balance after a release = %d, want 1000000", bal)
		}
		for range 2 {
			if bal, _, _ := cs.SettleKeyHold("key1", "running", 300_000); bal != 700_000 {
				t.Errorf("balance after the charge = %d, want 700000", bal)
			}
		}
		if bal, _, _ := cs.ReleaseKeyHold("key1", "running"); bal != 700_000 {
			t.Errorf("balance after a late release = %d, want 700000", bal)
		}
	})
}
