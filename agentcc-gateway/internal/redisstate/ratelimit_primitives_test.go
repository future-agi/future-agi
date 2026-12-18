package redisstate

import (
	"context"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestOrgHashTagAndClusterSafeKeys(t *testing.T) {
	tag := OrgHashTag("org-alpha")
	if tag != "{org:org-alpha}" {
		t.Fatalf("OrgHashTag = %q, want {org:org-alpha}", tag)
	}

	// All keys for the same org must carry the exact same hash tag prefix so
	// Redis Cluster maps every key in a multi-key Lua call to one hash slot.
	keys := []string{
		OrgScopeKey("org-alpha", "rpm"),
		OrgScopeKey("org-alpha", "tpm"),
		OrgEntityKey("org-alpha", "team", "eng", "rps"),
		OrgEntityKey("org-alpha", "key", "gk_1", "conc"),
		OrgEntityKey("org-alpha", "provider", "openai", "tpm"),
	}
	for _, k := range keys {
		if !strings.HasPrefix(k, tag+":") {
			t.Errorf("key %q does not start with org hash tag %q", k, tag+":")
		}
		if strings.Count(k, "{") != 1 || strings.Count(k, "}") != 1 {
			t.Errorf("key %q has unexpected brace count for Redis Cluster hash tag", k)
		}
	}

	// Special characters and long values hash into fixed-length tokens with no braces or colons.
	special := OrgEntityKey("org:{bad}:id", "user", strings.Repeat("u", 100)+"a", "rpm")
	if strings.Count(special, "{") != 1 || strings.Count(special, "}") != 1 {
		t.Fatalf("special key %q broke hash-tag framing", special)
	}
	other := OrgEntityKey("org:{bad}:id", "user", strings.Repeat("u", 100)+"b", "rpm")
	if special == other {
		t.Fatalf("distinct >64B user IDs collided: %q", special)
	}

	if got := ProviderGlobalKey("openai", "tpm"); got != "{prov:openai}:tpm" {
		t.Fatalf("ProviderGlobalKey = %q, want {prov:openai}:tpm", got)
	}
}

func TestResetSecondsFor(t *testing.T) {
	if got := resetSecondsFor(1_700_000_000_250, RPSWindowSeconds); got != 1 {
		t.Errorf("1s window reset = %d, want 1", got)
	}
	if got := resetSecondsFor(1_700_000_040_000, RPMWindowSeconds); got != 60 {
		t.Errorf("minute boundary reset = %d, want 60", got)
	}
	if got := resetSecondsFor(1_700_000_099_100, RPMWindowSeconds); got != 1 {
		t.Errorf("last second reset = %d, want 1", got)
	}
}

func TestCounterWindowKeyNoCollisionAtMinuteBoundary(t *testing.T) {
	// At a minute boundary (t % 60 == 0), 60s RPM and 1s RPS share the same
	// window start timestamp; distinct window suffixes prevent key collision.
	const minuteBoundary int64 = 1_700_000_040
	k60 := counterWindowKey("p:", "{org:o}:k", RPMWindowSeconds, minuteBoundary)
	k1 := counterWindowKey("p:", "{org:o}:k", RPSWindowSeconds, minuteBoundary)
	if k60 == k1 {
		t.Fatalf("60s and 1s keys collided at minute boundary: %q", k60)
	}
	if !strings.Contains(k1, ":w1:") {
		t.Errorf("1s key %q missing :w1: window tag", k1)
	}
}

type stubMultiConc struct {
	mu       sync.Mutex
	renewed  atomic.Int32
	released atomic.Int32
	keys     []string
}

func (s *stubMultiConc) Acquire(string, string, int64, time.Duration) (bool, bool) { return true, true }
func (s *stubMultiConc) Release(string, string, bool)                              {}
func (s *stubMultiConc) AcquireN([]LeaseCheck, string, time.Duration) LeaseDecision {
	return LeaseDecision{Allowed: true, Refused: -1, Local: true}
}
func (s *stubMultiConc) RenewN(keys []string, _ string, _ time.Duration, _ bool) {
	s.mu.Lock()
	s.keys = append([]string(nil), keys...)
	s.mu.Unlock()
	s.renewed.Add(1)
}
func (s *stubMultiConc) ReleaseN([]string, string, bool) { s.released.Add(1) }

func TestStartLeaseKeepaliveStopsCleanlyOnStopAndCancel(t *testing.T) {
	stub := &stubMultiConc{}
	stop := StartLeaseKeepalive(context.Background(), stub, []string{"k1", "k2"}, "lease-1", true, 60*time.Millisecond, 15*time.Millisecond)
	time.Sleep(55 * time.Millisecond)
	stop()
	stop() // idempotent

	afterStop := stub.renewed.Load()
	if afterStop < 1 {
		t.Fatalf("expected at least 1 renewal before stop, got %d", afterStop)
	}
	time.Sleep(40 * time.Millisecond)
	if got := stub.renewed.Load(); got != afterStop {
		t.Fatalf("keepalive kept renewing after stop: before=%d after=%d", afterStop, got)
	}

	// Context cancellation also terminates the keepalive goroutine.
	ctx, cancel := context.WithCancel(context.Background())
	stub2 := &stubMultiConc{}
	stop2 := StartLeaseKeepalive(ctx, stub2, []string{"k1"}, "lease-2", true, 60*time.Millisecond, 15*time.Millisecond)
	cancel()
	stop2()
}

type simpleLocalConc struct {
	mu     sync.Mutex
	counts map[string]int64
}

func (s *simpleLocalConc) Allow(string, int) (bool, int, int)       { return true, 1, 60 }
func (s *simpleLocalConc) AllowTokens(string, int) (bool, int, int) { return true, 1, 60 }
func (s *simpleLocalConc) AddTokens(string, int)                    {}
func (s *simpleLocalConc) Stop()                                    {}
func (s *simpleLocalConc) Acquire(key, _ string, limit int64, _ time.Duration) (bool, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.counts[key] >= limit {
		return false, true
	}
	s.counts[key]++
	return true, true
}
func (s *simpleLocalConc) Release(key, _ string, _ bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.counts[key] > 0 {
		s.counts[key]--
	}
}

func TestAcquireNLocalFallbackAtomicRollback(t *testing.T) {
	local := &simpleLocalConc{counts: map[string]int64{"k2": 1}}
	rl := NewRateLimiter(nil, local, "")

	checks := []LeaseCheck{
		{Key: "k1", Limit: 2},
		{Key: "k2", Limit: 1}, // already full
	}
	d := rl.AcquireN(checks, "l1", time.Second)
	if d.Allowed || !d.Local || d.Refused != 1 {
		t.Fatalf("AcquireN = %+v, want refused locally at index 1", d)
	}
	if local.counts["k1"] != 0 {
		t.Fatalf("k1 leaked count %d after refusal on k2", local.counts["k1"])
	}
}

// ---------------------------------------------------------------------------
// Real-Redis integration tests (run when TEST_REDIS_ADDR is set, including CI)
// ---------------------------------------------------------------------------

// TestRedis_ThreeReplicasAggregateStrictTPM proves 3 independent gateway
// replicas sharing Redis enforce an exact aggregate TPM ceiling with strict
// admission (total + cost <= limit) and post-response settlement.
func TestRedis_ThreeReplicasAggregateStrictTPM(t *testing.T) {
	_, prefix := r7Client(t)
	addr := os.Getenv("TEST_REDIS_ADDR")
	db, _ := strconv.Atoi(os.Getenv("TEST_REDIS_DB"))
	newReplica := func() *RateLimiter {
		rc, err := NewClient(Config{Address: addr, DB: db, Timeout: 2 * time.Second})
		if err != nil {
			t.Fatalf("replica redis client: %v", err)
		}
		t.Cleanup(func() { _ = rc.Close() })
		return NewRateLimiter(rc, &r7Local{}, prefix)
	}
	r1, r2, r3 := newReplica(), newReplica(), newReplica()

	tpmKey := OrgScopeKey("org-3rep", "tpm")
	rpmKey := OrgScopeKey("org-3rep", "rpm")

	// Legacy default (Strict: false) preserves total >= limit so an empty window
	// admits a single oversized estimate (PR 1 remains 100% additive/compatible).
	legacyKey := OrgScopeKey("org-3rep-legacy", "tpm")
	if d := r1.AllowN([]LimitCheck{{Key: legacyKey, Limit: 1000, Cost: 1001, WindowSeconds: RPMWindowSeconds}}); !d.Allowed {
		t.Fatalf("legacy non-strict empty window: %+v, want allowed", d)
	}

	// Strict TPM (Strict: true) rejects a single request whose estimate alone exceeds the ceiling.
	oversized := []LimitCheck{{Key: tpmKey, Limit: 1000, Cost: 1001, WindowSeconds: RPMWindowSeconds, Strict: true}}
	if d := r1.AllowN(oversized); d.Allowed || d.Refused != 0 {
		t.Fatalf("oversized single request: %+v, want refused", d)
	}

	// Replica 1 reserves 400 tokens + 1 RPM; Replica 2 reserves 400 tokens + 1 RPM.
	d1 := r1.AllowN([]LimitCheck{
		{Key: rpmKey, Limit: 10, Cost: 1, WindowSeconds: RPMWindowSeconds},
		{Key: tpmKey, Limit: 1000, Cost: 400, WindowSeconds: RPMWindowSeconds, Strict: true},
	})
	if !d1.Allowed || d1.Local {
		t.Fatalf("replica 1 reserve 400: %+v", d1)
	}
	d2 := r2.AllowN([]LimitCheck{
		{Key: rpmKey, Limit: 10, Cost: 1, WindowSeconds: RPMWindowSeconds},
		{Key: tpmKey, Limit: 1000, Cost: 400, WindowSeconds: RPMWindowSeconds, Strict: true},
	})
	if !d2.Allowed || d2.Local {
		t.Fatalf("replica 2 reserve 400: %+v", d2)
	}

	// Replica 3 asks for 300 tokens: 800 + 300 = 1100 > 1000 -> refused without spending RPM.
	d3Refused := r3.AllowN([]LimitCheck{
		{Key: rpmKey, Limit: 10, Cost: 1, WindowSeconds: RPMWindowSeconds},
		{Key: tpmKey, Limit: 1000, Cost: 300, WindowSeconds: RPMWindowSeconds, Strict: true},
	})
	if d3Refused.Allowed || d3Refused.Refused != 1 {
		t.Fatalf("replica 3 reserve 300: %+v, want refused at TPM check", d3Refused)
	}

	// Replica 3 asks for 200 tokens: 800 + 200 = 1000 <= 1000 -> admitted.
	d3OK := r3.AllowN([]LimitCheck{
		{Key: rpmKey, Limit: 10, Cost: 1, WindowSeconds: RPMWindowSeconds},
		{Key: tpmKey, Limit: 1000, Cost: 200, WindowSeconds: RPMWindowSeconds, Strict: true},
	})
	if !d3OK.Allowed || d3OK.Local {
		t.Fatalf("replica 3 reserve 200: %+v", d3OK)
	}

	// Replica 1 settles actual usage 150 (delta -250): aggregate drops from 1000 -> 750.
	r1.Settle([]string{tpmKey}, d1.Window, -250, false)

	counts, err := r2.ReadCounters(context.Background(), []CounterQuery{
		{Key: rpmKey, WindowSeconds: RPMWindowSeconds},
		{Key: tpmKey, WindowSeconds: RPMWindowSeconds},
	})
	if err != nil {
		t.Fatalf("ReadCounters: %v", err)
	}
	if counts[0] != 3 || counts[1] != 750 {
		t.Fatalf("ReadCounters = %v, want [3 750]", counts)
	}

	// Replica 2 can now admit 250 tokens (750 + 250 = 1000), but not 251.
	if d := r2.AllowN([]LimitCheck{{Key: tpmKey, Limit: 1000, Cost: 251, Strict: true}}); d.Allowed {
		t.Fatalf("251 over 750/1000 should be refused: %+v", d)
	}
	if d := r2.AllowN([]LimitCheck{{Key: tpmKey, Limit: 1000, Cost: 250, Strict: true}}); !d.Allowed {
		t.Fatalf("250 over 750/1000 should be admitted: %+v", d)
	}
}

func TestRedis_RPSWindowMixedWithRPM(t *testing.T) {
	c, prefix := r7Client(t)
	rl := NewRateLimiter(c, &r7Local{}, prefix)

	rpmKey := OrgScopeKey("org-rps", "rpm")
	rpsKey := OrgScopeKey("org-rps", "rps")

	checks := func() []LimitCheck {
		return []LimitCheck{
			{Key: rpmKey, Limit: 100, Cost: 1, WindowSeconds: RPMWindowSeconds},
			{Key: rpsKey, Limit: 2, Cost: 1, WindowSeconds: RPSWindowSeconds},
		}
	}

	// Wait until early in a 1-second window so all 3 burst calls land in the
	// same 1s bucket instead of straddling a second boundary.
	for time.Now().UnixMilli()%1000 >= 100 {
		time.Sleep(10 * time.Millisecond)
	}

	for i := 0; i < 2; i++ {
		if d := rl.AllowN(checks()); !d.Allowed {
			t.Fatalf("call %d refused: %+v", i+1, d)
		}
	}
	// 3rd call in the same second is refused by RPS without incrementing RPM.
	c3 := checks()
	d3 := rl.AllowN(c3)
	if d3.Allowed || d3.Refused != 1 || c3[1].ResetSeconds != 1 {
		t.Fatalf("3rd call in 1s: decision=%+v check=%+v, want refused at RPS with reset=1", d3, c3[1])
	}
	counts, err := rl.ReadCounters(context.Background(), []CounterQuery{{Key: rpmKey, WindowSeconds: RPMWindowSeconds}})
	if err != nil || counts[0] != 2 {
		t.Fatalf("RPM count after RPS refusal = %v (err=%v), want [2]", counts, err)
	}

	// Wait past the 1s sliding window and confirm traffic resumes.
	time.Sleep(1200 * time.Millisecond)
	if d := rl.AllowN(checks()); !d.Allowed {
		t.Fatalf("call after 1.2s still refused: %+v", d)
	}
}

func TestRedis_AcquireNMultiScopeAtomicAndPodKillTTLRecovery(t *testing.T) {
	c, prefix := r7Client(t)
	rl := NewRateLimiter(c, &r7Local{}, prefix)
	ctx := context.Background()

	orgKey := OrgScopeKey("org-conc", "conc")
	teamKey := OrgEntityKey("org-conc", "team", "eng", "conc")
	keyKey := OrgEntityKey("org-conc", "key", "k1", "conc")

	checks := func() []LeaseCheck {
		return []LeaseCheck{
			{Key: orgKey, Limit: 3},
			{Key: teamKey, Limit: 1},
			{Key: keyKey, Limit: 2},
		}
	}

	// 1. Lease A acquires all 3 scopes atomically.
	c1 := checks()
	d1 := rl.AcquireN(c1, "lease-a", 250*time.Millisecond)
	if !d1.Allowed || d1.Local || c1[0].Active != 1 || c1[0].Remaining != 2 || c1[1].Remaining != 0 {
		t.Fatalf("lease A acquire: d=%+v checks=%+v", d1, c1)
	}

	// 2. Lease B fails on teamKey (limit=1) and must leave orgKey & keyKey untouched.
	c2 := checks()
	d2 := rl.AcquireN(c2, "lease-b", 250*time.Millisecond)
	if d2.Allowed || d2.Refused != 1 {
		t.Fatalf("lease B should fail on team scope: d=%+v", d2)
	}
	active, err := rl.ReadLeases(ctx, []string{orgKey, teamKey, keyKey})
	if err != nil || active[0] != 1 || active[1] != 1 || active[2] != 1 {
		t.Fatalf("ReadLeases after refusal = %v (err=%v), want [1 1 1]", active, err)
	}

	// 3. Keepalive keeps Lease A alive past its 250ms TTL.
	stopKeepalive := StartLeaseKeepalive(ctx, rl, []string{orgKey, teamKey, keyKey}, "lease-a", false, 250*time.Millisecond, 70*time.Millisecond)
	time.Sleep(360 * time.Millisecond)
	if d := rl.AcquireN(checks(), "lease-c", 250*time.Millisecond); d.Allowed {
		stopKeepalive()
		t.Fatal("lease C admitted while lease A keepalive was running")
	}

	// 4. Simulate pod crash: stop keepalive WITHOUT calling ReleaseN; slot frees after TTL.
	stopKeepalive()
	time.Sleep(350 * time.Millisecond)
	if d := rl.AcquireN(checks(), "lease-d", 5*time.Second); !d.Allowed {
		t.Fatalf("lease D refused after dead-pod TTL expired: %+v", d)
	}

	// 5. Release Lease D and verify a late RenewN never resurrects it.
	rl.ReleaseN([]string{orgKey, teamKey, keyKey}, "lease-d", false)
	rl.RenewN([]string{orgKey, teamKey, keyKey}, "lease-d", 5*time.Second, false)
	active, err = rl.ReadLeases(ctx, []string{orgKey, teamKey, keyKey})
	if err != nil || active[0] != 0 || active[1] != 0 || active[2] != 0 {
		t.Fatalf("ReadLeases after release+renew = %v (err=%v), want [0 0 0]", active, err)
	}
}
