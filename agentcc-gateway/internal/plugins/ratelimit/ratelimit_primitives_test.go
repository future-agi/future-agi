package ratelimit

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestLocalAllowNStrictTPMAndMixedWindows(t *testing.T) {
	rl := NewRateLimiter()
	defer rl.Stop()

	tpmKey := redisstate.OrgScopeKey("org-local", "tpm")
	rpsKey := redisstate.OrgScopeKey("org-local", "rps")
	rpmKey := redisstate.OrgScopeKey("org-local", "rpm")

	// Oversized single request is rejected immediately when Strict is set,
	// while legacy Strict:false allows an empty window to admit once.
	if d := rl.AllowN([]redisstate.LimitCheck{{Key: tpmKey, Limit: 1000, Cost: 1001, Strict: true}}); d.Allowed {
		t.Fatalf("oversized single request admitted under Strict:true: %+v", d)
	}

	// Reserve 600 + 400 (exact ceiling) across mixed 60s and 1s windows.
	c1 := []redisstate.LimitCheck{
		{Key: rpmKey, Limit: 10, Cost: 1, WindowSeconds: redisstate.RPMWindowSeconds},
		{Key: rpsKey, Limit: 2, Cost: 1, WindowSeconds: redisstate.RPSWindowSeconds},
		{Key: tpmKey, Limit: 1000, Cost: 600, WindowSeconds: redisstate.RPMWindowSeconds, Strict: true},
	}
	if d := rl.AllowN(c1); !d.Allowed || c1[2].Remaining != 400 || c1[1].ResetSeconds != 1 {
		t.Fatalf("first call: d=%+v checks=%+v", d, c1)
	}

	// Second call asking for 401 tokens fails strictly without consuming RPM or RPS.
	c2 := []redisstate.LimitCheck{
		{Key: rpmKey, Limit: 10, Cost: 1, WindowSeconds: redisstate.RPMWindowSeconds},
		{Key: rpsKey, Limit: 2, Cost: 1, WindowSeconds: redisstate.RPSWindowSeconds},
		{Key: tpmKey, Limit: 1000, Cost: 401, WindowSeconds: redisstate.RPMWindowSeconds, Strict: true},
	}
	if d := rl.AllowN(c2); d.Allowed || d.Refused != 2 {
		t.Fatalf("401 over 600/1000: d=%+v, want refused at TPM check", d)
	}

	// ReadCounters returns exact counts without mutating state.
	counts, err := rl.ReadCounters(context.Background(), []redisstate.CounterQuery{
		{Key: rpmKey, WindowSeconds: redisstate.RPMWindowSeconds},
		{Key: rpsKey, WindowSeconds: redisstate.RPSWindowSeconds},
		{Key: tpmKey, WindowSeconds: redisstate.RPMWindowSeconds},
		{Key: "unseen-key", WindowSeconds: redisstate.RPMWindowSeconds},
	})
	if err != nil {
		t.Fatalf("ReadCounters: %v", err)
	}
	if counts[0] != 1 || counts[1] != 1 || counts[2] != 600 || counts[3] != 0 {
		t.Fatalf("ReadCounters = %v, want [1 1 600 0]", counts)
	}

	// Exhaust 1s RPS limit (2nd call), verify 3rd fails on RPS, then recovers after 1.05s.
	if d := rl.AllowN([]redisstate.LimitCheck{{Key: rpsKey, Limit: 2, Cost: 1, WindowSeconds: redisstate.RPSWindowSeconds}}); !d.Allowed {
		t.Fatalf("2nd RPS call refused: %+v", d)
	}
	if d := rl.AllowN([]redisstate.LimitCheck{{Key: rpsKey, Limit: 2, Cost: 1, WindowSeconds: redisstate.RPSWindowSeconds}}); d.Allowed {
		t.Fatalf("3rd RPS call admitted: %+v", d)
	}
	time.Sleep(1050 * time.Millisecond)
	if d := rl.AllowN([]redisstate.LimitCheck{{Key: rpsKey, Limit: 2, Cost: 1, WindowSeconds: redisstate.RPSWindowSeconds}}); !d.Allowed {
		t.Fatalf("RPS call after 1s window roll still refused: %+v", d)
	}
}

func TestLocalAcquireNAtomicRenewAndPodKillTTL(t *testing.T) {
	rl := NewRateLimiter()
	defer rl.Stop()
	ctx := context.Background()

	orgKey := redisstate.OrgScopeKey("org-local-c", "conc")
	teamKey := redisstate.OrgEntityKey("org-local-c", "team", "eng", "conc")
	checks := func() []redisstate.LeaseCheck {
		return []redisstate.LeaseCheck{
			{Key: orgKey, Limit: 2},
			{Key: teamKey, Limit: 1},
		}
	}

	c1 := checks()
	if d := rl.AcquireN(c1, "l1", 120*time.Millisecond); !d.Allowed || !d.Local || c1[0].Active != 1 || c1[0].Remaining != 1 || c1[1].Remaining != 0 {
		t.Fatalf("l1 acquire: d=%+v checks=%+v", d, c1)
	}

	// Second lease fails at teamKey and leaves orgKey count at 1.
	if d := rl.AcquireN(checks(), "l2", 120*time.Millisecond); d.Allowed || d.Refused != 1 {
		t.Fatalf("l2 should fail at index 1: %+v", d)
	}
	active, err := rl.ReadLeases(ctx, []string{orgKey, teamKey})
	if err != nil || active[0] != 1 || active[1] != 1 {
		t.Fatalf("ReadLeases after refusal = %v (err=%v), want [1 1]", active, err)
	}

	// Keepalive holds l1 past its 120ms TTL.
	stop := redisstate.StartLeaseKeepalive(ctx, rl, []string{orgKey, teamKey}, "l1", true, 120*time.Millisecond, 35*time.Millisecond)
	time.Sleep(190 * time.Millisecond)
	if d := rl.AcquireN(checks(), "l3", 120*time.Millisecond); d.Allowed {
		stop()
		t.Fatal("l3 admitted while l1 keepalive was active")
	}

	// Stop keepalive without ReleaseN -> lease expires after TTL.
	stop()
	time.Sleep(160 * time.Millisecond)
	if d := rl.AcquireN(checks(), "l4", time.Second); !d.Allowed {
		t.Fatalf("l4 refused after TTL expiry: %+v", d)
	}

	// ReleaseN frees immediately and subsequent RenewN does not resurrect l4.
	rl.ReleaseN([]string{orgKey, teamKey}, "l4", true)
	rl.RenewN([]string{orgKey, teamKey}, "l4", time.Second, true)
	active, err = rl.ReadLeases(ctx, []string{orgKey, teamKey})
	if err != nil || active[0] != 0 || active[1] != 0 {
		t.Fatalf("ReadLeases after release+renew = %v (err=%v), want [0 0]", active, err)
	}
}

func TestStrictTPMRejectsSingleOversizedRequest(t *testing.T) {
	rl := NewRateLimiter()
	defer rl.Stop()

	key := redisstate.OrgScopeKey("org-strict", "tpm")
	if d := rl.AllowN([]redisstate.LimitCheck{{Key: key, Limit: 100, Cost: 500, Strict: true}}); d.Allowed || d.Refused != 0 {
		t.Fatalf("Strict:true oversized check = %+v, want refused", d)
	}
	// Default Strict:false preserves legacy empty-window admission.
	if d := rl.AllowN([]redisstate.LimitCheck{{Key: key, Limit: 100, Cost: 500}}); !d.Allowed {
		t.Fatalf("Strict:false legacy check = %+v, want allowed", d)
	}
	// Same key with 60s vs 1s window durations must stay isolated in local windows.
	shared := redisstate.OrgScopeKey("org-win-iso", "shared")
	if d := rl.AllowN([]redisstate.LimitCheck{
		{Key: shared, Limit: 10, Cost: 1, WindowSeconds: redisstate.RPMWindowSeconds},
		{Key: shared, Limit: 1, Cost: 1, WindowSeconds: redisstate.RPSWindowSeconds},
	}); !d.Allowed {
		t.Fatalf("first mixed-window same-key call refused: %+v", d)
	}
	if d := rl.AllowN([]redisstate.LimitCheck{{Key: shared, Limit: 10, Cost: 1, WindowSeconds: redisstate.RPMWindowSeconds}}); !d.Allowed {
		t.Fatalf("60s window unexpectedly blocked by 1s window on same key: %+v", d)
	}
}
