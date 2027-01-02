package redisstate

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func newMiniBundleStore(t *testing.T, cfg ...BundleQuotaConfig) (*BundleQuotaStore, *miniredis.Miniredis, *Client) {
	t.Helper()
	mr := miniredis.RunT(t)
	client, err := NewClient(Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient(miniredis): %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	store := NewBundleQuotaStore(client, "", cfg...)
	t.Cleanup(func() { store.Close() })
	return store, mr, client
}

// crc16HashSlot implements the exact Redis Cluster CRC16-CCITT (XMODEM) hash
// slot algorithm (0..16383) with {hash_tag} extraction so tests mathematically
// verify ZERO CROSSSLOT violations across every Lua script invocation.
func crc16HashSlot(key string) uint16 {
	s := strings.IndexByte(key, '{')
	if s >= 0 {
		e := strings.IndexByte(key[s+1:], '}')
		if e > 0 {
			key = key[s+1 : s+1+e]
		}
	}
	var crc uint16
	for i := 0; i < len(key); i++ {
		crc ^= uint16(key[i]) << 8
		for b := 0; b < 8; b++ {
			if crc&0x8000 != 0 {
				crc = (crc << 1) ^ 0x1021
			} else {
				crc <<= 1
			}
		}
	}
	return crc & 16383
}

// crossSlotHook is a go-redis hook that inspects EVERY EVAL / EVALSHA command
// and rejects with a real Redis Cluster CROSSSLOT error if any Lua script ever
// touches keys hashing to more than one slot.
type crossSlotHook struct {
	scriptsChecked atomic.Int64
	violations     atomic.Int64
}

func (h *crossSlotHook) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *crossSlotHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}
func (h *crossSlotHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		name := strings.ToLower(cmd.Name())
		if name == "eval" || name == "evalsha" || name == "eval_ro" || name == "evalsha_ro" {
			args := cmd.Args()
			if len(args) >= 3 {
				numKeys := 0
				switch v := args[2].(type) {
				case int:
					numKeys = v
				case int64:
					numKeys = int(v)
				default:
					numKeys = int(asInt(v))
				}
				if numKeys > 1 && len(args) >= 3+numKeys {
					h.scriptsChecked.Add(1)
					firstSlot := crc16HashSlot(fmt.Sprint(args[3]))
					for i := 1; i < numKeys; i++ {
						slot := crc16HashSlot(fmt.Sprint(args[3+i]))
						if slot != firstSlot {
							h.violations.Add(1)
							err := errors.New("CROSSSLOT Keys in request don't hash to the same slot")
							cmd.SetErr(err)
							return err
						}
					}
				}
			}
		}
		return next(ctx, cmd)
	}
}

func TestBundleQuota_RedisClusterZeroCrossSlotAndGlobalRollback(t *testing.T) {
	mr := miniredis.RunT(t)
	now := time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC)
	mr.SetTime(now)

	client, err := NewClient(Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	hook := &crossSlotHook{}
	client.Redis().AddHook(hook)

	store := NewBundleQuotaStore(client, "gw:", BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return now },
	})
	t.Cleanup(func() { store.Close() })
	ctx := context.Background()

	// 1. Successful promo reserve + complete across {bundle_global} and {org-1:user-1}.
	res, err := store.Reserve(ctx, BundleReserveRequest{
		Subject:               "org-1:user-1",
		OrgID:                 "org-1",
		Nonce:                 "cs-1",
		Model:                 "glm-5.3",
		PeriodKey:             "2026-01:promo",
		WeekKey:               "2026-01-tranche-1",
		DayKey:                "2026-01-05",
		IsPromo:               true,
		PromoExpiresAtUnix:    now.Add(24 * time.Hour).Unix(),
		TryOSSBundle:          true,
		OSSPoolHoldUnits:      10_000_000, // 1%
		OSSBundleHold:         2_400_000,
		CampaignHold:          2_400_000,
		OSSConcLimit:          4,
		OSSPoolMonthlyCap:     BundlePoolFullUnits,
		OSSPoolWeeklyCap:      500_000_000,
		OSSPoolWin5hCap:       250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || res.Status != BundleStatusOK {
		t.Fatalf("Reserve failed under strict CROSSSLOT hook: res=%+v err=%v", res, err)
	}
	if _, err := store.Complete(ctx, BundleCompleteRequest{
		Subject:              "org-1:user-1",
		Nonce:                "cs-1",
		ActualPoolUnits:      5_000_000,
		ActualBundleMicros:   1_200_000,
		ActualCampaignMicros: 1_200_000,
	}); err != nil {
		t.Fatalf("Complete failed under CROSSSLOT hook: %v", err)
	}

	// 2. Per-seat denial (5h cap exceeded) MUST automatically roll back the Step 1
	//    global campaign hold so zero promo_held leaks!
	resDenied, err := store.Reserve(ctx, BundleReserveRequest{
		Subject:               "org-1:user-1",
		OrgID:                 "org-1",
		Nonce:                 "cs-rollback",
		Model:                 "glm-5.3",
		PeriodKey:             "2026-01:promo",
		WeekKey:               "2026-01-tranche-1",
		DayKey:                "2026-01-05",
		IsPromo:               true,
		PromoExpiresAtUnix:    now.Add(24 * time.Hour).Unix(),
		TryOSSBundle:          true,
		OSSPoolHoldUnits:      300_000_000, // > 250_000_000 5h cap
		OSSBundleHold:         72_000_000,
		CampaignHold:          72_000_000,
		OSSConcLimit:          4,
		OSSPoolMonthlyCap:     BundlePoolFullUnits,
		OSSPoolWeeklyCap:      500_000_000,
		OSSPoolWin5hCap:       250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || resDenied.Status != BundleStatusWindow5hExhausted {
		t.Fatalf("expected window_5h_exhausted, got res=%+v err=%v", resDenied, err)
	}
	camp, err := store.CampaignUsageSnapshot(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if camp.PromoHeldMicros != 0 || camp.PromoSpentMicros != 1_200_000 {
		t.Fatalf("global hold was NOT rolled back on seat denial: camp=%+v", camp)
	}

	// 3. UsageSnapshot & CampaignUsageSnapshot also obey single-slot invariant.
	if _, err := store.UsageSnapshot(ctx, BundleUsageQuery{
		Subject:                 "org-1:user-1",
		OrgID:                   "org-1",
		PeriodKey:               "2026-01:promo",
		WeekKey:                 "2026-01-tranche-1",
		DayKey:                  "2026-01-05",
		OSSPoolWin5hLimitUnits:  250_000_000,
		OSSPoolWeeklyLimitUnits: 500_000_000,
	}); err != nil {
		t.Fatalf("UsageSnapshot failed under CROSSSLOT hook: %v", err)
	}

	if hook.scriptsChecked.Load() == 0 {
		t.Fatal("expected CROSSSLOT hook to inspect multi-key Lua scripts")
	}
	if hook.violations.Load() != 0 {
		t.Fatalf("detected %d CROSSSLOT violations!", hook.violations.Load())
	}
}

func TestBundleQuota_SharedWeightedPoolSumNeverExceeds100PctAndWeeklyCOGSCap(t *testing.T) {
	ctx := context.Background()
	store, mr, _ := newMiniBundleStore(t)
	now := time.Date(2026, 2, 3, 12, 0, 0, 0, time.UTC)
	mr.SetTime(now)

	// Seat on paid OSS tier: ONE normalized shared pool (1e9 units = 100%).
	// Burn 50% in week 1 on glm-5.3, then 50% in week 2 on kimi-k3.1-pro.
	// Total = 100% monthly -> ANY further request on glm-5.4 or glm-5.3-flash in week 3 MUST BE DENIED with monthly_cap_exhausted (never summed across models).
	r1, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-pro:user-1", OrgID: "org-pro", Nonce: "sp-1", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 500_000_000, OSSBundleHold: 120_000_000, CampaignHold: 120_000_000,
		OSSConcLimit: 6, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r1.Status != BundleStatusOK {
		t.Fatalf("50%% GLM-5.3 reserve failed: res=%+v err=%v", r1, err)
	}
	if _, err := store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-pro:user-1", Nonce: "sp-1", ActualPoolUnits: 500_000_000, ActualBundleMicros: 120_000_000, ActualCampaignMicros: 120_000_000,
	}); err != nil {
		t.Fatal(err)
	}

	r2, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-pro:user-1", OrgID: "org-pro", Nonce: "sp-2", Model: "kimi-k3.1-pro",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-09", DayKey: "2026-02-10",
		TryOSSBundle: true, OSSPoolHoldUnits: 500_000_000, OSSBundleHold: 67_500_000, CampaignHold: 67_500_000,
		OSSConcLimit: 6, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r2.Status != BundleStatusOK {
		t.Fatalf("50%% Kimi reserve failed: res=%+v err=%v", r2, err)
	}
	if _, err := store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-pro:user-1", Nonce: "sp-2", ActualPoolUnits: 500_000_000, ActualBundleMicros: 67_500_000, ActualCampaignMicros: 67_500_000,
	}); err != nil {
		t.Fatal(err)
	}

	// Now shared monthly pool is at 100.0% (1,000,000,000 units). Trying to burn even 1 unit on glm-5.4 in week 3 MUST FAIL with monthly_cap_exhausted!
	r3, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-pro:user-1", OrgID: "org-pro", Nonce: "sp-3", Model: "glm-5.4",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-16", DayKey: "2026-02-17",
		TryOSSBundle: true, OSSPoolHoldUnits: 1, OSSBundleHold: 1, CampaignHold: 1,
		OSSConcLimit: 6, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r3.Status != BundleStatusMonthlyCapExhausted {
		t.Fatalf("shared pool allowed >100%% burn across models! res=%+v err=%v", r3, err)
	}

	// Per-seat weekly COGS cap in Lua: enforce unweighted wholesale COGS ceiling
	// (20 USD = 20,000,000 micros) even when weighted pool units are still below 50%.
	rCogs1, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-cogs:user-1", OrgID: "org-cogs", Nonce: "cogs-1", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 100_000_000, OSSBundleHold: 10_000_000, CampaignHold: 20_000_000, // 0.5x off-peak weighted, full 20 USD COGS
		OSSConcLimit: 4, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSPoolWin5hCap: 250_000_000, OSSWeeklyCOGSCap: 20_000_000,
	})
	if err != nil || rCogs1.Status != BundleStatusOK {
		t.Fatalf("first COGS-capped request failed: res=%+v err=%v", rCogs1, err)
	}
	_, _ = store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-cogs:user-1", Nonce: "cogs-1", ActualPoolUnits: 100_000_000, ActualBundleMicros: 10_000_000, ActualCampaignMicros: 20_000_000,
	})
	rCogs2, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-cogs:user-1", OrgID: "org-cogs", Nonce: "cogs-2", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 1_000, OSSBundleHold: 500, CampaignHold: 1_000,
		OSSConcLimit: 4, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSPoolWin5hCap: 250_000_000, OSSWeeklyCOGSCap: 20_000_000,
	})
	if err != nil || rCogs2.Status != BundleStatusWindowWeeklyExhausted {
		t.Fatalf("weekly COGS cap was NOT enforced in Lua: res=%+v err=%v", rCogs2, err)
	}
}

func TestBundleQuota_MonthlyPeriodResetAndPromoExpiryViaRedisTime(t *testing.T) {
	ctx := context.Background()
	store, mr, _ := newMiniBundleStore(t, BundleQuotaConfig{
		PromoCapMicros: 10_000_000_000,
	})
	preExpiry := time.Date(2028, 3, 15, 23, 50, 0, 0, time.UTC)
	promoExpiry := time.Date(2028, 3, 16, 0, 0, 0, 0, time.UTC)
	mr.SetTime(preExpiry)

	// 1. Exhaust 100% of promotional pool (2028-03:promo).
	rPromo, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-reset:u1", OrgID: "org-reset", Nonce: "promo-1", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-13:promo", DayKey: "2028-03-15",
		IsPromo: true, PromoExpiresAtUnix: promoExpiry.Unix(),
		TryOSSBundle: true, OSSPoolHoldUnits: BundlePoolFullUnits, OSSBundleHold: 100_000_000, CampaignHold: 40_000_000,
		OSSConcLimit: 4, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits,
		OSSPoolWin5hCap: BundlePoolFullUnits, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rPromo.Status != BundleStatusOK {
		t.Fatalf("promo reserve before expiry failed: res=%+v err=%v", rPromo, err)
	}
	_, _ = store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-reset:u1", Nonce: "promo-1", ActualPoolUnits: BundlePoolFullUnits, ActualBundleMicros: 100_000_000, ActualCampaignMicros: 40_000_000,
	})

	// 2. Advance Redis TIME past configured promo_expires_at -> Lua MUST atomically reject with promo_expired!
	mr.SetTime(promoExpiry.Add(time.Second))
	rExp, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-reset:u1", OrgID: "org-reset", Nonce: "promo-expired", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-13:promo", DayKey: "2028-03-16",
		IsPromo: true, PromoExpiresAtUnix: promoExpiry.Unix(),
		TryOSSBundle: true, OSSPoolHoldUnits: 1_000, OSSBundleHold: 1_000, CampaignHold: 1_000,
		OSSConcLimit: 4, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits,
		OSSPoolWin5hCap: BundlePoolFullUnits, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rExp.Status != BundleStatusPromoExpired {
		t.Fatalf("expected promo_expired after Redis TIME >= promo_expires_at, got res=%+v err=%v", rExp, err)
	}

	// 3. Same user upgrades to paid subscription in next period (2028-04:paid):
	//    Promo spend MUST NEVER block paid epoch or monthly reset!
	mr.SetTime(time.Date(2028, 4, 1, 0, 1, 0, 0, time.UTC))
	rNext, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-reset:u1", OrgID: "org-reset", Nonce: "next-paid-1", Model: "glm-5.3",
		PeriodKey: "2028-04:paid", WeekKey: "week-2028-03-27:paid", DayKey: "2028-04-01",
		IsPromo: false, TryOSSBundle: true, OSSPoolHoldUnits: 200_000_000, OSSBundleHold: 20_000_000, CampaignHold: 20_000_000,
		OSSConcLimit: 6, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rNext.Status != BundleStatusOK {
		t.Fatalf("next-month paid subscription was blocked by promo spend! res=%+v err=%v", rNext, err)
	}
}

func TestBundleQuota_ZeroCapFailsClosedUnlessExplicitlyUncapped(t *testing.T) {
	ctx := context.Background()
	store, _, _ := newMiniBundleStore(t)

	// OSSPoolWin5hCap == 0 WITHOUT OSSWin5hUncapped=true MUST fail closed!
	r1, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-z:u1", Nonce: "z-1", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 1_000, OSSBundleHold: 1_000, CampaignHold: 1_000,
		OSSConcLimit: 4, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSPoolWin5hCap: 0, OSSWin5hUncapped: false, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r1.Status != BundleStatusWindow5hExhausted {
		t.Fatalf("unconfigured 0 5h cap MUST fail closed, got res=%+v err=%v", r1, err)
	}

	// OSSPoolWeeklyCap == 0 WITHOUT OSSWeeklyUncapped=true MUST fail closed!
	r2, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-z:u1", Nonce: "z-2", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 1_000, OSSBundleHold: 1_000, CampaignHold: 1_000,
		OSSConcLimit: 4, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 0,
		OSSWin5hUncapped: true, OSSWeeklyUncapped: false, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r2.Status != BundleStatusWindowWeeklyExhausted {
		t.Fatalf("unconfigured 0 weekly cap MUST fail closed, got res=%+v err=%v", r2, err)
	}

	// OSSWeeklyCOGSCap == 0 WITHOUT OSSWeeklyCOGSUncapped=true MUST fail closed!
	r3, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-z:u1", Nonce: "z-3", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 1_000, OSSBundleHold: 1_000, CampaignHold: 1_000,
		OSSConcLimit: 4, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSCap: 0, OSSWeeklyCOGSUncapped: false,
	})
	if err != nil || r3.Status != BundleStatusWindowWeeklyExhausted {
		t.Fatalf("unconfigured 0 weekly COGS cap MUST fail closed, got res=%+v err=%v", r3, err)
	}

	// Frontier AllModelsWin5hCap == 0 WITHOUT AllModelsWin5hUncapped=true MUST fail closed!
	r4, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-z:u1", Nonce: "z-4", Model: "claude-opus-5.5",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryAllModelsBundle: true, AllModelsHold: 1_000, AllModelsConcLimit: 6,
		AllModelsMonthlyCap: 80_000_000, AllModelsWeeklyCap: 40_000_000, AllModelsWin5hCap: 0,
		AllModelsWin5hUncapped: false,
	})
	if err != nil || r4.Status != BundleStatusWindow5hExhausted {
		t.Fatalf("unconfigured 0 Frontier 5h cap MUST fail closed, got res=%+v err=%v", r4, err)
	}

	// Explicit OSSWin5hUncapped=true succeeds cleanly on uncapped 5h tiers!
	r5, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-z:u1", Nonce: "z-5", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-02", DayKey: "2026-02-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 1_000, OSSBundleHold: 1_000, CampaignHold: 1_000,
		OSSConcLimit: 6, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSPoolWin5hCap: 0, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r5.Status != BundleStatusOK {
		t.Fatalf("explicit OSSWin5hUncapped=true should succeed, got res=%+v err=%v", r5, err)
	}
}

func TestBundleQuota_Default6mHoldTTLSweepBeforeReplayAndRetryOutbox(t *testing.T) {
	ctx := context.Background()
	store, mr, _ := newMiniBundleStore(t)
	start := time.Date(2026, 2, 10, 12, 0, 0, 0, time.UTC)
	mr.SetTime(start)

	// 1. Default HoldTTL >= 6m (never swept at 5m during a 5m long request!).
	rLong, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-ttl:u1", Nonce: "long-1", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-09", DayKey: "2026-02-10",
		TryOSSBundle: true, OSSPoolHoldUnits: 100_000_000, OSSBundleHold: 24_000_000, CampaignHold: 24_000_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rLong.Status != BundleStatusOK {
		t.Fatalf("reserve long-1: res=%+v err=%v", rLong, err)
	}
	// At +5m (full request timeout), hold MUST still be alive and settle cleanly!
	mr.SetTime(start.Add(5 * time.Minute))
	cLong, err := store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-ttl:u1", Nonce: "long-1", ActualPoolUnits: 50_000_000, ActualBundleMicros: 12_000_000, ActualCampaignMicros: 12_000_000,
	})
	if err != nil || cLong.SettledUnits != 50_000_000 {
		t.Fatalf("hold must survive 5m timeout (default TTL >= 6m): res=%+v err=%v", cLong, err)
	}

	// 2. Sweep expired holds BEFORE replay check: after HoldTTL elapses, re-submitting
	//    the same nonce sweeps the stale hold and creates a fresh reservation (NOT replayed!).
	rExp, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-ttl:u1", Nonce: "sweep-replay", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-09", DayKey: "2026-02-10",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000_000, OSSBundleHold: 2_400_000, CampaignHold: 2_400_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true, HoldTTL: 10 * time.Second, LeaseTTL: 10 * time.Second,
	})
	if err != nil || rExp.Status != BundleStatusOK || rExp.Replayed {
		t.Fatalf("initial sweep-replay reserve: %+v %v", rExp, err)
	}
	mr.SetTime(start.Add(5*time.Minute + 20*time.Second))
	rFresh, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-ttl:u1", Nonce: "sweep-replay", Model: "glm-5.3",
		PeriodKey: "2026-02:paid", WeekKey: "week-2026-02-09", DayKey: "2026-02-10",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000_000, OSSBundleHold: 2_400_000, CampaignHold: 2_400_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000,
		OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true, HoldTTL: 6 * time.Minute, LeaseTTL: 6 * time.Minute,
	})
	if err != nil || rFresh.Status != BundleStatusOK || rFresh.Replayed {
		t.Fatalf("expired hold MUST be swept before replay check (want fresh ok, Replayed=false): res=%+v err=%v", rFresh, err)
	}

	// 3. Bounded settlement retry outbox recovers failed Complete cleanly.
	store.EnqueueSettlementRetry(BundleCompleteRequest{
		Subject: "org-ttl:u1", Nonce: "sweep-replay", ActualPoolUnits: 5_000_000, ActualBundleMicros: 1_200_000, ActualCampaignMicros: 1_200_000,
	}, ErrBundleQuotaUnavailable)
	if remaining := store.DrainOutboxForceNow(ctx); remaining != 0 {
		t.Fatalf("expected outbox to drain to 0, remaining=%d stats=%+v", remaining, store.OutboxStats())
	}
	stats := store.OutboxStats()
	if stats.Enqueued != 1 || stats.Succeeded != 1 || stats.Pending != 0 {
		t.Fatalf("unexpected outbox stats: %+v", stats)
	}
	snap, err := store.Snapshot(ctx, "org-ttl:u1", "2026-02:paid", "glm-5.3", "week-2026-02-09", "2026-02-10")
	// 50M (long-1) + 10M (expired unsettled sweep-replay charged fail-closed on expiry) + 5M (outbox settlement) = 65M.
	if err != nil || snap.OSSPoolSpentUnits != 65_000_000 || snap.OSSPoolHeldUnits != 0 || snap.ExpiredUnsettledCount != 1 {
		t.Fatalf("outbox + fail-closed expiry accounting mismatch: snap=%+v err=%v", snap, err)
	}
}

func TestBundleQuota_50WayConcurrentBurstAtTwoCentsRemaining(t *testing.T) {
	store, mr, _ := newMiniBundleStore(t)
	mr.SetTime(time.Date(2026, 1, 5, 12, 0, 0, 0, time.UTC))
	ctx := context.Background()

	// 20,000,000 pool units cap (2%), each request holds 15,000,000 units (1.5%).
	// Out of 50 simultaneous goroutines, STRICTLY 1 may succeed and 49 MUST be denied.
	const workers = 50
	var admitted atomic.Int32
	var denied atomic.Int32
	var wg sync.WaitGroup
	start := make(chan struct{})

	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			<-start
			nonce := fmt.Sprintf("burst-%d", i)
			res, err := store.Reserve(ctx, BundleReserveRequest{
				Subject:               "org-b:user-burst",
				Nonce:                 nonce,
				Model:                 "glm-5.3",
				PeriodKey:             "2026-01:paid",
				WeekKey:               "2026-01-tranche-1",
				DayKey:                "2026-01-05",
				TryOSSBundle:          true,
				OSSPoolHoldUnits:      15_000_000,
				OSSBundleHold:         15_000,
				CampaignHold:          15_000,
				OSSConcLimit:          10,
				OSSPoolMonthlyCap:     20_000_000,
				OSSPoolWeeklyCap:      20_000_000,
				OSSPoolWin5hCap:       20_000_000,
				OSSWeeklyCOGSUncapped: true,
			})
			if err != nil {
				t.Errorf("worker %d unexpected err: %v", i, err)
				return
			}
			if res.Status == BundleStatusOK {
				admitted.Add(1)
				if _, err := store.Complete(ctx, BundleCompleteRequest{
					Subject:              "org-b:user-burst",
					Nonce:                nonce,
					ActualPoolUnits:      15_000_000,
					ActualBundleMicros:   15_000,
					ActualCampaignMicros: 15_000,
				}); err != nil {
					t.Errorf("worker %d complete err: %v", i, err)
				}
			} else {
				denied.Add(1)
			}
		}(i)
	}
	close(start)
	wg.Wait()

	if admitted.Load() != 1 || denied.Load() != 49 {
		t.Fatalf("admitted=%d denied=%d, want admitted=1 denied=49", admitted.Load(), denied.Load())
	}
	snap, err := store.Snapshot(ctx, "org-b:user-burst", "2026-01:paid", "glm-5.3", "2026-01-tranche-1", "2026-01-05")
	if err != nil {
		t.Fatal(err)
	}
	if snap.OSSPoolSpentUnits != 15_000_000 || snap.OSSPoolHeldUnits != 0 || snap.PrimaryConcurrency != 0 {
		t.Fatalf("unexpected final snapshot: %+v", snap)
	}
}

func TestBundleQuota_RedisDownMandatoryFailClosed(t *testing.T) {
	ctx := context.Background()

	// 1. Nil client fails closed.
	nilStore := NewBundleQuotaStore(nil, "")
	if err := nilStore.Ready(ctx); !errors.Is(err, ErrBundleQuotaUnavailable) {
		t.Fatalf("nil store Ready = %v, want ErrBundleQuotaUnavailable", err)
	}
	if _, err := nilStore.Reserve(ctx, BundleReserveRequest{
		Subject: "o:u1", Nonce: "n1", Model: "glm-5.3-flash", WeekKey: "w1", DayKey: "2026-01-02",
		TryOSSBundle: true, OSSPoolHoldUnits: 1000, OSSConcLimit: 1, OSSPoolMonthlyCap: BundlePoolFullUnits,
	}); !errors.Is(err, ErrBundleQuotaUnavailable) {
		t.Fatalf("nil store Reserve = %v, want ErrBundleQuotaUnavailable", err)
	}
	if ok, err := nilStore.AcquireStrict(ctx, "o:u1", "l1", 1, time.Minute); ok || !errors.Is(err, ErrBundleQuotaUnavailable) {
		t.Fatalf("nil store AcquireStrict = (%v, %v), want (false, ErrBundleQuotaUnavailable)", ok, err)
	}

	// 2. Live miniredis shut down mid-flight -> MUST fail closed (ZERO local fallback!).
	store, mr, _ := newMiniBundleStore(t)
	if err := store.Ready(ctx); err != nil {
		t.Fatalf("Ready while up: %v", err)
	}
	mr.Close()

	if err := store.Ready(ctx); !errors.Is(err, ErrBundleQuotaUnavailable) {
		t.Fatalf("Ready while Redis down = %v, want ErrBundleQuotaUnavailable", err)
	}
	if _, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:u1", Nonce: "n2", Model: "glm-5.3-flash", WeekKey: "w1", DayKey: "2026-01-02",
		TryOSSBundle: true, OSSPoolHoldUnits: 1000, OSSConcLimit: 1, OSSPoolMonthlyCap: BundlePoolFullUnits,
	}); !errors.Is(err, ErrBundleQuotaUnavailable) {
		t.Fatalf("Reserve while Redis down = %v, want ErrBundleQuotaUnavailable", err)
	}
	if ok, err := store.AcquireStrict(ctx, "o:u1", "l2", 5, time.Minute); ok || !errors.Is(err, ErrBundleQuotaUnavailable) {
		t.Fatalf("AcquireStrict while Redis down = (%v, %v), want (false, ErrBundleQuotaUnavailable)", ok, err)
	}
}

func TestBundleQuota_GlobalCampaignCapsKillSwitchAndRevocation(t *testing.T) {
	ctx := context.Background()
	store, mr, _ := newMiniBundleStore(t, BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
	})
	mr.SetTime(time.Date(2028, 3, 3, 12, 0, 0, 0, time.UTC))

	promoExp := time.Date(2028, 3, 16, 0, 0, 0, 0, time.UTC).Unix()
	// 1. Seed campaign promo spend right up to cap; next promo request MUST be refused!
	mr.HSet(BundleCampaignRedisKey, "promo_spent", "9999990000")
	res, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:promo-u1", Nonce: "p1", Model: "glm-5.3", PeriodKey: "2028-03:promo", WeekKey: "week-2028-02-28:promo", DayKey: "2028-03-03",
		IsPromo: true, PromoExpiresAtUnix: promoExp, TryOSSBundle: true, OSSPoolHoldUnits: 100_000, OSSBundleHold: 20_000, CampaignHold: 20_000,
		OSSConcLimit: 3, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true, AllowSlowLaneFallback: true,
	})
	if err != nil || res.Status != BundleStatusCampaignCapExhausted {
		t.Fatalf("expected campaign_cap_exhausted at promo cap, got res=%+v err=%v", res, err)
	}

	// 2. Daily taste cap (100 USD/day): seed 99.99 USD -> 0.02 USD taste request MUST be refused!
	mr.HSet(BundleCampaignRedisKey, "taste_day:2028-03-03:spent", "99990000")
	res, err = store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:taste-u1", Nonce: "t1", Model: "glm-5.3-flash", PeriodKey: "2028-03:paid", WeekKey: "week-2028-02-28:paid", DayKey: "2028-03-03",
		IsTaste: true, TryOSSBundle: true, OSSBundleHold: 20_000, CampaignHold: 20_000,
		OSSConcLimit: 2, OSSDailyReqLimit: 80, OSSWin5hReqLimit: 20,
	})
	if err != nil || res.Status != BundleStatusCampaignCapExhausted {
		t.Fatalf("expected campaign_cap_exhausted at daily taste cap, got res=%+v err=%v", res, err)
	}

	// 3. Redis kill-switch ({bundle_global}:freeze) blocks promo & taste, but NOT paid tiers!
	mr.HSet(BundleCampaignRedisKey, "promo_spent", "0")
	if err := store.SetPromoFreeze(ctx, true, "emergency_abuse_spike"); err != nil {
		t.Fatal(err)
	}
	res, err = store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:promo-u2", Nonce: "p2", Model: "glm-5.3", PeriodKey: "2028-03:promo", WeekKey: "week-2028-02-28:promo", DayKey: "2028-03-03",
		IsPromo: true, PromoExpiresAtUnix: promoExp, TryOSSBundle: true, OSSPoolHoldUnits: 100_000, OSSBundleHold: 10_000, CampaignHold: 10_000,
		OSSConcLimit: 3, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || res.Status != BundleStatusPromoFrozen {
		t.Fatalf("expected promo_frozen when freeze key set, got res=%+v err=%v", res, err)
	}
	paidRes, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:paid-u1", Nonce: "paid1", Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-05", DayKey: "2026-01-03",
		IsPromo: false, TryOSSBundle: true, OSSPoolHoldUnits: 100_000, OSSBundleHold: 10_000, CampaignHold: 10_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || paidRes.Status != BundleStatusOK || paidRes.FundingSource != FundingOSSBundle {
		t.Fatalf("paid tier_a should succeed while promo is frozen: res=%+v err=%v", paidRes, err)
	}

	// 4. Org revocation + restoration via SetBundleRevoked!
	_ = store.SetPromoFreeze(ctx, false, "")
	if err := store.RevokeBundle(ctx, "org-dispute-1", "dp_chargeback_123"); err != nil {
		t.Fatal(err)
	}
	if revoked, err := store.IsBundleRevoked(ctx, "org-dispute-1"); err != nil || !revoked {
		t.Fatalf("IsBundleRevoked = (%v, %v), want (true, nil)", revoked, err)
	}
	rRev, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-dispute-1:u1", OrgID: "org-dispute-1", Nonce: "rev-1",
		Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-05", DayKey: "2026-01-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000, OSSBundleHold: 10_000, OSSConcLimit: 6,
		OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rRev.Status != BundleStatusRevoked {
		t.Fatalf("expected bundle_revoked for disputed org_id, got res=%+v err=%v", rRev, err)
	}
	// Restore (dispute won):
	if err := store.SetBundleRevoked(ctx, "org-dispute-1", false, "dispute_won"); err != nil {
		t.Fatal(err)
	}
	rRestored, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-dispute-1:u1", OrgID: "org-dispute-1", Nonce: "rev-2",
		Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-05", DayKey: "2026-01-03",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000, OSSBundleHold: 10_000, OSSConcLimit: 6,
		OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rRestored.Status != BundleStatusOK {
		t.Fatalf("expected restored org to succeed, got res=%+v err=%v", rRestored, err)
	}
}

func TestBundleQuota_DeterministicDrawOrderWalletBurstAndSlowLane(t *testing.T) {
	ctx := context.Background()
	store, mr, _ := newMiniBundleStore(t)
	mr.SetTime(time.Date(2026, 1, 20, 12, 0, 0, 0, time.UTC))

	if err := store.SeedWalletBalance(ctx, "o:user-order", 50_000_000); err != nil {
		t.Fatal(err)
	}

	// Step 1: tier_c draws oss_bundle FIRST.
	r1, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:user-order", Nonce: "d1", Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-19", DayKey: "2026-01-20",
		TryOSSBundle: true, OSSPoolHoldUnits: BundlePoolFullUnits, OSSBundleHold: 10_000, OSSConcLimit: 6,
		OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		TryAllModelsBundle: true, AllModelsHold: 10_000, AllModelsConcLimit: 6, AllModelsMonthlyCap: 10_000, AllModelsWeeklyCap: 10_000, AllModelsWin5hUncapped: true,
		AllowWalletFallback: false, WalletHold: 10_000,
	})
	if err != nil || r1.Status != BundleStatusOK || r1.FundingSource != FundingOSSBundle {
		t.Fatalf("step 1 should draw oss_bundle first: res=%+v err=%v", r1, err)
	}
	_, _ = store.Complete(ctx, BundleCompleteRequest{Subject: "o:user-order", Nonce: "d1", ActualPoolUnits: BundlePoolFullUnits, ActualBundleMicros: 10_000})

	// Step 2: Shared OSS pool exhausted -> draws all_models_bundle SECOND.
	r2, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:user-order", Nonce: "d2", Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-19", DayKey: "2026-01-20",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000, OSSBundleHold: 10_000, OSSConcLimit: 6,
		OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		TryAllModelsBundle: true, AllModelsHold: 10_000, AllModelsConcLimit: 6, AllModelsMonthlyCap: 10_000, AllModelsWeeklyCap: 10_000, AllModelsWin5hUncapped: true,
		AllowWalletFallback: false, WalletHold: 10_000,
	})
	if err != nil || r2.Status != BundleStatusOK || r2.FundingSource != FundingAllModelsBundle {
		t.Fatalf("step 2 should draw all_models_bundle second: res=%+v err=%v", r2, err)
	}
	_, _ = store.Complete(ctx, BundleCompleteRequest{Subject: "o:user-order", Nonce: "d2", ActualBundleMicros: 10_000})

	// Step 3: Both exhausted with bundle_only -> hard stop, NEVER touches wallet!
	r3, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:user-order", Nonce: "d3", Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-19", DayKey: "2026-01-20",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000, OSSBundleHold: 10_000, OSSConcLimit: 6,
		OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		TryAllModelsBundle: true, AllModelsHold: 10_000, AllModelsConcLimit: 6, AllModelsMonthlyCap: 10_000, AllModelsWeeklyCap: 10_000, AllModelsWin5hUncapped: true,
		AllowWalletFallback: false, WalletHold: 10_000, AllowSlowLaneFallback: false,
	})
	if err != nil || r3.Status == BundleStatusOK {
		t.Fatalf("bundle_only hard stop violated: res=%+v err=%v", r3, err)
	}
	if bal, _ := store.GetWalletBalance(ctx, "o:user-order"); bal != 50_000_000 {
		t.Fatalf("bundle_only touched paid wallet! bal=%d", bal)
	}

	// Step 4: Opt-in bundle_then_wallet draws paid_wallet THIRD.
	r4, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:user-order", Nonce: "d4", Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-19", DayKey: "2026-01-20",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000, OSSBundleHold: 10_000, OSSConcLimit: 6,
		OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		AllowWalletFallback: true, WalletHold: 10_000, AllowSlowLaneFallback: true,
	})
	if err != nil || r4.Status != BundleStatusOK || r4.FundingSource != FundingPaidWallet {
		t.Fatalf("opt-in bundle_then_wallet should draw paid_wallet: res=%+v err=%v", r4, err)
	}
	_, _ = store.Complete(ctx, BundleCompleteRequest{Subject: "o:user-order", Nonce: "d4", ActualWalletMicros: 7_500})
	if bal, _ := store.GetWalletBalance(ctx, "o:user-order"); bal != 49_992_500 {
		t.Fatalf("wallet balance = %d, want 49992500", bal)
	}

	// Step 5: Interactive bundle_only falls into slow_lane_fallback (1 conc, 15 RPM, 2048 max out).
	r5, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:user-order", Nonce: "slow1", Model: "glm-5.3", PeriodKey: "2026-01:paid", WeekKey: "week-2026-01-19", DayKey: "2026-01-20",
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000, OSSBundleHold: 10_000, OSSConcLimit: 6,
		OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		AllowWalletFallback: false, AllowSlowLaneFallback: true, SlowLaneWeeklyUncapped: true,
	})
	if err != nil || r5.Status != BundleStatusOK || r5.FundingSource != FundingSlowLaneFallback || !r5.SlowLane || r5.MaxOutputTokensClamp != 2048 {
		t.Fatalf("expected slow_lane_fallback: res=%+v err=%v", r5, err)
	}
	_, _ = store.Complete(ctx, BundleCompleteRequest{Subject: "o:user-order", Nonce: "slow1"})
}

func TestBundleQuota_LiveUsageSnapshotClockResetsAndDurabilityList(t *testing.T) {
	ctx := context.Background()
	cur := time.Date(2028, 3, 7, 20, 0, 0, 0, time.UTC)
	store, mr, _ := newMiniBundleStore(t, BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	mr.SetTime(cur)

	// Verify DependentStoresWithBundle registers bundle_quota!
	stores := DependentStoresWithBundle(false, true)
	foundBundleQuota := false
	for _, st := range stores {
		if st == "bundle_quota" {
			foundBundleQuota = true
		}
	}
	if !foundBundleQuota {
		t.Fatalf("DependentStoresWithBundle(false, true) missing bundle_quota: %v", stores)
	}

	tranche1End := time.Date(2028, 3, 13, 0, 0, 0, 0, time.UTC)
	promoExp := time.Date(2028, 3, 16, 0, 0, 0, 0, time.UTC).Unix()
	// TUI call on glm-5.3 (10% of shared pool = 100_000_000 units, 24 USD settled) at 20:00Z.
	r1, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-live:u1", OrgID: "org-live", Nonce: "live-1", Model: "glm-5.3", Surface: SurfaceOmegaTUI,
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-06:promo", DayKey: "2028-03-07", IsPromo: true, PromoExpiresAtUnix: promoExp,
		TryOSSBundle: true, OSSPoolHoldUnits: 200_000_000, OSSBundleHold: 48_000_000, CampaignHold: 48_000_000,
		OSSConcLimit: 3, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r1.Status != BundleStatusOK {
		t.Fatalf("r1 reserve: %+v %v", r1, err)
	}
	if _, err := store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-live:u1", Nonce: "live-1", ActualPoolUnits: 100_000_000, ActualBundleMicros: 24_000_000, ActualCampaignMicros: 24_000_000,
	}); err != nil {
		t.Fatal(err)
	}

	snap, err := store.UsageSnapshot(ctx, BundleUsageQuery{
		Subject:                 "org-live:u1",
		OrgID:                   "org-live",
		PeriodKey:               "2028-03:promo",
		WeekKey:                 "week-2028-03-06:promo",
		WeekResetsAt:            tranche1End,
		DayKey:                  "2028-03-07",
		OSSPoolWin5hLimitUnits:  250_000_000,
		OSSPoolWeeklyLimitUnits: 500_000_000,
	})
	if err != nil {
		t.Fatal(err)
	}
	if snap.OSSPoolUsedUnits != 100_000_000 || snap.OSSPoolUsagePct != 10.0 {
		t.Fatalf("OSSPool usage mismatch: units=%d pct=%.2f", snap.OSSPoolUsedUnits, snap.OSSPoolUsagePct)
	}
	// 100M / 250M 5h cap = 40.0%; oldest entry at 20:00Z -> resets 5h later at 01:00Z.
	if snap.Window5hPct == nil || *snap.Window5hPct != 40.0 || snap.Window5hResetsAt != "2028-03-08T01:00:00Z" {
		t.Fatalf("5h window mismatch: pct=%v reset=%q", snap.Window5hPct, snap.Window5hResetsAt)
	}
	if snap.BySurface[SurfaceOmegaTUI] != (BundleSurfaceUsage{SpentMicros: 24_000_000, Requests: 1}) {
		t.Fatalf("surface mismatch: %+v", snap.BySurface)
	}

	// Advance Redis TIME > 5h -> 5h window resets to 0% while weekly & monthly persist!
	cur = cur.Add(5*time.Hour + time.Minute)
	mr.SetTime(cur)
	snapAfter5h, err := store.UsageSnapshot(ctx, BundleUsageQuery{
		Subject:                 "org-live:u1",
		OrgID:                   "org-live",
		PeriodKey:               "2028-03:promo",
		WeekKey:                 "week-2028-03-06:promo",
		WeekResetsAt:            tranche1End,
		DayKey:                  "2028-03-08",
		OSSPoolWin5hLimitUnits:  250_000_000,
		OSSPoolWeeklyLimitUnits: 500_000_000,
	})
	if err != nil {
		t.Fatal(err)
	}
	if snapAfter5h.Window5hUsedUnits != 0 || snapAfter5h.Window5hPct == nil || *snapAfter5h.Window5hPct != 0 {
		t.Fatalf("5h window should reset to 0 after >5h: %+v", snapAfter5h)
	}
	if snapAfter5h.OSSPoolUsedUnits != 100_000_000 {
		t.Fatalf("monthly shared pool should persist: %d", snapAfter5h.OSSPoolUsedUnits)
	}
}

func TestOSSRoutingModeStore_FleetWideRedisFlipAcrossReplicas(t *testing.T) {
	mr := miniredis.RunT(t)
	c1, err := NewClient(Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c1.Close() })
	c2, err := NewClient(Config{Address: mr.Addr(), Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c2.Close() })

	cfg := func(c *Client) routing.OSSRoutingConfig {
		return routing.OSSRoutingConfig{
			InitialMode: routing.OSSRoutingModeServerless,
			ModeStore:   NewOSSRoutingModeStore(c, "gw:"),
			DedicatedTargets: map[string][]routing.OSSTarget{
				"glm-5.3": {{ProviderID: "sglang_flagship", Priority: 1, Weight: 100, MaxConcurrent: 32, ZDRVerified: true}},
			},
			ServerlessTargets: map[string][]routing.OSSTarget{
				"glm-5.3": {{ProviderID: "parasail", Priority: 2, Weight: 100, ZDRVerified: true}},
			},
		}
	}

	replica1, err := routing.NewOSSRoutingController(cfg(c1))
	if err != nil {
		t.Fatal(err)
	}
	replica2, err := routing.NewOSSRoutingController(cfg(c2))
	if err != nil {
		t.Fatal(err)
	}

	// Both replicas start in serverless (zero dedicated traffic).
	if replica1.Mode() != routing.OSSRoutingModeServerless || replica2.Mode() != routing.OSSRoutingModeServerless {
		t.Fatalf("initial modes = (%s, %s), want serverless", replica1.Mode(), replica2.Mode())
	}

	// Flip on Replica 1 -> Replica 2 MUST immediately observe hybrid mode and select sglang_flagship!
	if _, err := replica1.SetMode(routing.OSSRoutingModeHybrid, "dedicated_flip"); err != nil {
		t.Fatal(err)
	}
	if got := replica2.Mode(); got != routing.OSSRoutingModeHybrid {
		t.Fatalf("replica2 mode after replica1 flip = %s, want hybrid", got)
	}
	targets, dec, err := replica2.SelectTargets(routing.OSSRouteRequest{
		Model:         "glm-5.3",
		FundingSource: FundingOSSBundle,
	})
	if err != nil || dec.Mode != routing.OSSRoutingModeHybrid || len(targets) == 0 || targets[0].ProviderID != "sglang_flagship" {
		t.Fatalf("replica2 did not route to dedicated SGLang after fleet flip: targets=%+v dec=%+v err=%v", targets, dec, err)
	}
}

func TestBundleQuota_P0Audit_PromoNoExpiryEpochIsolationIdempotentGlobalAndFailClosedExpiry(t *testing.T) {
	ctx := context.Background()
	_, mr, client := newMiniBundleStore(t)
	store := NewBundleQuotaStore(client, "", BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
	})
	t.Cleanup(store.Close)
	cur := time.Date(2028, 3, 31, 22, 0, 0, 0, time.UTC)
	mr.SetTime(cur)

	// 1. P0-2: Promo reserve WITHOUT PromoExpiresAtUnix MUST fail closed with promo_expired!
	rNoExp, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-p0:seat1", OrgID: "org-p0", Nonce: "promo-noexp", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-27:promo", DayKey: "2028-03-31",
		IsPromo: true, PromoExpiresAtUnix: 0,
		TryOSSBundle: true, OSSPoolHoldUnits: 10_000_000, OSSBundleHold: 2_400_000, CampaignHold: 2_400_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rNoExp.Status != BundleStatusPromoExpired {
		t.Fatalf("promo without expiry MUST fail closed promo_expired, got res=%+v err=%v", rNoExp, err)
	}

	// 2. P0-3: Exhaust promo 5h window, promo concurrency (conc=1), AND promo week key at month end ->
	//    paid subscription on the SAME seat & SAME week/5h window MUST NOT be blocked!
	promoExp := cur.Add(4 * time.Hour).Unix()
	rPromo, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-p0:seat1", OrgID: "org-p0", Nonce: "promo-full-5h", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-27:promo", DayKey: "2028-03-31",
		IsPromo: true, PromoExpiresAtUnix: promoExp,
		TryOSSBundle: true, OSSPoolHoldUnits: 250_000_000, OSSBundleHold: 60_000_000, CampaignHold: 60_000_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 250_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rPromo.Status != BundleStatusOK {
		t.Fatalf("promo reserve failed: %+v %v", rPromo, err)
	}
	// While promo concurrency=1 AND promo 5h/weekly caps are 100% full, paid request on same seat & date succeeds!
	rPaid, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-p0:seat1", OrgID: "org-p0", Nonce: "paid-unblocked", Model: "glm-5.3",
		PeriodKey: "2028-03:paid", WeekKey: "week-2028-03-27:paid", DayKey: "2028-03-31",
		IsPromo:      false,
		TryOSSBundle: true, OSSPoolHoldUnits: 200_000_000, OSSBundleHold: 48_000_000, CampaignHold: 48_000_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rPaid.Status != BundleStatusOK {
		t.Fatalf("paid epoch MUST NOT be blocked by promo 5h/weekly/concurrency exhaustion: res=%+v err=%v", rPaid, err)
	}
	_, _ = store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-p0:seat1", Nonce: "paid-unblocked", ActualPoolUnits: 50_000_000, ActualBundleMicros: 12_000_000, ActualCampaignMicros: 12_000_000,
	})

	// 3. P0-4(a): Simulate seat Complete committing while client timed out BEFORE globalComplete ran:
	//    run bundleSeatCompleteScript directly (hg=1), verify global promo_spent is still 0 & promo_held=60M,
	//    then call store.Complete (idempotent replay, Idempotent=true) -> globalComplete MUST still run and settle 30M!
	seatKeys, _ := store.seatKeys("org-p0:seat1")
	if err := store.run(ctx, func(opCtx context.Context, rdb redis.UniversalClient) error {
		return bundleSeatCompleteScript.Run(opCtx, rdb, seatKeys,
			"promo-full-5h", 125_000_000, 30_000_000, 30_000_000, 0, 0, SurfaceOmegaTUI, BundleTerminalTTLMs).Err()
	}); err != nil {
		t.Fatalf("direct seat complete failed: %v", err)
	}
	campBefore, err := store.CampaignUsageSnapshot(ctx)
	if err != nil || campBefore.PromoSpentMicros != 0 || campBefore.PromoHeldMicros != 60_000_000 {
		t.Fatalf("expected unsettled global campaign hold before replay: %+v %v", campBefore, err)
	}
	replayRes, err := store.Complete(ctx, BundleCompleteRequest{
		Subject: "org-p0:seat1", Nonce: "promo-full-5h", ActualPoolUnits: 125_000_000, ActualBundleMicros: 30_000_000, ActualCampaignMicros: 30_000_000,
	})
	if err != nil || !replayRes.Idempotent {
		t.Fatalf("expected idempotent replay result, got res=%+v err=%v", replayRes, err)
	}
	campAfter, err := store.CampaignUsageSnapshot(ctx)
	if err != nil || campAfter.PromoSpentMicros != 30_000_000 || campAfter.PromoHeldMicros != 0 {
		t.Fatalf("idempotent seat Complete replay MUST still settle global campaign hold (30M spent, 0 held): %+v %v", campAfter, err)
	}

	// 4. P0-4(c): Hold expiring unsettled (crash / outage > HoldTTL) MUST charge conservative hold
	//    on BOTH seat AND global campaign AND increment ExpiredUnsettledCount instead of refunding 100%!
	rCrash, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "org-p0:seat-crash", OrgID: "org-p0", Nonce: "crash-1", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-27:promo", DayKey: "2028-03-31",
		IsPromo: true, PromoExpiresAtUnix: cur.Add(24 * time.Hour).Unix(),
		TryOSSBundle: true, OSSPoolHoldUnits: 80_000_000, OSSBundleHold: 19_200_000, CampaignHold: 19_200_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: 500_000_000, OSSPoolWin5hCap: 250_000_000,
		OSSWeeklyCOGSUncapped: true, HoldTTL: 10 * time.Second, LeaseTTL: 10 * time.Second,
	})
	if err != nil || rCrash.Status != BundleStatusOK {
		t.Fatalf("crash hold reserve failed: %+v %v", rCrash, err)
	}
	mr.SetTime(cur.Add(30 * time.Second))
	// UsageSnapshot & CampaignUsageSnapshot sweep expired holds via Redis TIME.
	crashUsage, err := store.UsageSnapshot(ctx, BundleUsageQuery{
		Subject: "org-p0:seat-crash", OrgID: "org-p0", PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-27:promo", DayKey: "2028-03-31",
	})
	if err != nil {
		t.Fatal(err)
	}
	if crashUsage.OSSPoolUsedUnits != 80_000_000 || crashUsage.ExpiredUnsettledCount != 1 || crashUsage.ActiveConcurrency != 0 {
		t.Fatalf("expired unsettled seat hold MUST charge 80M units, release conc lease, and record ExpiredUnsettledCount=1: %+v", crashUsage)
	}
	crashCamp, err := store.CampaignUsageSnapshot(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if crashCamp.PromoSpentMicros != 30_000_000+19_200_000 || crashCamp.PromoHeldMicros != 0 || crashCamp.ExpiredUnsettledCount != 1 {
		t.Fatalf("expired unsettled global hold MUST charge 19.2M to promo_spent and record ExpiredUnsettledCount=1: %+v", crashCamp)
	}
}

func TestBundleQuota_TUIFamilyRevocationTTLAndFailClosed(t *testing.T) {
	ctx := context.Background()
	store, mr, _ := newMiniBundleStore(t)

	// 1. Fresh family is not revoked.
	if rev, err := store.IsTUIFamilyRevoked(ctx, "fam-live-1"); err != nil || rev {
		t.Fatalf("fresh family should not be revoked: rev=%v err=%v", rev, err)
	}

	// 2. Invalid family IDs (empty, braces, spaces) fail closed with ErrInvalidBundleRequest.
	for _, bad := range []string{"", "fam{bad}", "fam bad", " fam"} {
		if err := store.SetTUIFamilyRevoked(ctx, bad, true, 1200*time.Second, "logout"); !errors.Is(err, ErrInvalidBundleRequest) {
			t.Errorf("SetTUIFamilyRevoked(%q) = %v, want ErrInvalidBundleRequest", bad, err)
		}
		if rev, err := store.IsTUIFamilyRevoked(ctx, bad); !rev || !errors.Is(err, ErrInvalidBundleRequest) {
			t.Errorf("IsTUIFamilyRevoked(%q) = (%v, %v), want (true, ErrInvalidBundleRequest)", bad, rev, err)
		}
	}

	// 3. Revoke with default TTL (0 -> DefaultTUIFamilyRevokeTTL = 1200s) stores {bundle_global}:revoked_tui_fam:<fam>.
	if err := store.SetTUIFamilyRevoked(ctx, "fam-live-1", true, 0, "refresh_token_reused"); err != nil {
		t.Fatalf("SetTUIFamilyRevoked: %v", err)
	}
	expectedKey := BundleRevokedTUIFamPrefix + "fam-live-1"
	if !mr.Exists(expectedKey) {
		t.Fatalf("expected Redis key %q to exist", expectedKey)
	}
	if ttl := mr.TTL(expectedKey); ttl != DefaultTUIFamilyRevokeTTL {
		t.Fatalf("TTL(%q) = %v, want %v", expectedKey, ttl, DefaultTUIFamilyRevokeTTL)
	}
	if rev, err := store.IsTUIFamilyRevoked(ctx, "fam-live-1"); err != nil || !rev {
		t.Fatalf("revoked family should report revoked=true: rev=%v err=%v", rev, err)
	}
	// Sibling family remains unaffected.
	if rev, err := store.IsTUIFamilyRevoked(ctx, "fam-live-2"); err != nil || rev {
		t.Fatalf("sibling family must stay unrevoked: rev=%v err=%v", rev, err)
	}

	// 4. Un-revoke deletes the key immediately.
	if err := store.SetTUIFamilyRevoked(ctx, "fam-live-1", false, 0, "restored"); err != nil {
		t.Fatalf("un-revoke failed: %v", err)
	}
	if rev, err := store.IsTUIFamilyRevoked(ctx, "fam-live-1"); err != nil || rev {
		t.Fatalf("un-revoked family should report revoked=false: rev=%v err=%v", rev, err)
	}

	// 5. Custom short TTL expires automatically.
	if err := store.SetTUIFamilyRevoked(ctx, "fam-short", true, 30*time.Second, "logout"); err != nil {
		t.Fatalf("short TTL revoke failed: %v", err)
	}
	mr.FastForward(31 * time.Second)
	if rev, err := store.IsTUIFamilyRevoked(ctx, "fam-short"); err != nil || rev {
		t.Fatalf("expired revocation key should report revoked=false: rev=%v err=%v", rev, err)
	}

	// 6. Redis outage MUST fail closed (revoked=true, ErrBundleQuotaUnavailable).
	mr.Close()
	if rev, err := store.IsTUIFamilyRevoked(ctx, "fam-live-2"); !rev || !errors.Is(err, ErrBundleQuotaUnavailable) {
		t.Fatalf("Redis down MUST fail closed: rev=%v err=%v", rev, err)
	}
}

func TestBundleQuota_RevokeVersionCAS_PromoByWeek_AndSlowLaneWeeklyCap(t *testing.T) {
	ctx := context.Background()
	cur := time.Date(2028, 3, 6, 12, 0, 0, 0, time.UTC)
	store, mr, _ := newMiniBundleStore(t, BundleQuotaConfig{
		PromoCapMicros:      10_000_000_000,
		TasteCapMicros:      2_000_000_000,
		TasteDailyCapMicros: 100_000_000,
		Now:                 func() time.Time { return cur },
	})
	mr.SetTime(cur)

	// A5: Monotonic revocation CAS.
	if applied, err := store.SetBundleRevokedVersioned(ctx, "org-cas:u1", true, "dispute", 2000); err != nil || !applied {
		t.Fatalf("initial revoke v2000 = (%v, %v), want (true, nil)", applied, err)
	}
	// Strictly older un-revoke ignored.
	if applied, err := store.SetBundleRevokedVersioned(ctx, "org-cas:u1", false, "stale_restore", 1000); err != nil || applied {
		t.Fatalf("stale un-revoke v1000 = (%v, %v), want (false, nil)", applied, err)
	}
	if rev, _ := store.IsBundleRevoked(ctx, "org-cas:u1"); !rev {
		t.Fatalf("seat must remain revoked after stale un-revoke")
	}
	// Equal-version un-revoke tie-breaks fail-closed to revoked=true.
	if applied, err := store.SetBundleRevokedVersioned(ctx, "org-cas:u1", false, "tie_restore", 2000); err != nil || applied {
		t.Fatalf("equal-version un-revoke v2000 = (%v, %v), want (false, nil)", applied, err)
	}
	// Newer version un-revoke applies cleanly.
	if applied, err := store.SetBundleRevokedVersioned(ctx, "org-cas:u1", false, "dispute_won", 3000); err != nil || !applied {
		t.Fatalf("newer un-revoke v3000 = (%v, %v), want (true, nil)", applied, err)
	}
	if rev, _ := store.IsBundleRevoked(ctx, "org-cas:u1"); rev {
		t.Fatalf("seat should be restored after v3000")
	}
	// Backwards-compatible unversioned call (0) still applies unconditionally.
	if err := store.SetBundleRevoked(ctx, "org-cas:u1", true, "admin_revoke"); err != nil {
		t.Fatalf("unversioned revoke failed: %v", err)
	}
	if rev, _ := store.IsBundleRevoked(ctx, "org-cas:u1"); !rev {
		t.Fatalf("unversioned revoke must set revoked=true")
	}

	// B3: Promo spend bucketed by week key in CampaignUsageSnapshot.
	exp := cur.Add(14 * 24 * time.Hour).Unix()
	if r, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:pw1", Nonce: "pw-n1", Model: "glm-5.3", PeriodKey: "2028-03:promo", WeekKey: "promo-w1", DayKey: "2028-03-06",
		IsPromo: true, PromoExpiresAtUnix: exp, TryOSSBundle: true,
		OSSPoolHoldUnits: 1_000, OSSBundleHold: 50_000, CampaignHold: 50_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits,
		OSSPoolWin5hCap: BundlePoolFullUnits, OSSWeeklyCOGSUncapped: true,
	}); err != nil || r.Status != BundleStatusOK {
		t.Fatalf("promo w1 reserve failed: res=%+v err=%v", r, err)
	}
	if _, err := store.Complete(ctx, BundleCompleteRequest{
		Subject: "o:pw1", Nonce: "pw-n1", ActualPoolUnits: 500, ActualBundleMicros: 25_000, ActualCampaignMicros: 25_000,
	}); err != nil {
		t.Fatalf("promo w1 complete failed: %v", err)
	}
	if r, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:pw1", Nonce: "pw-n2", Model: "glm-5.3", PeriodKey: "2028-03:promo", WeekKey: "promo-w2", DayKey: "2028-03-10",
		IsPromo: true, PromoExpiresAtUnix: exp, TryOSSBundle: true,
		OSSPoolHoldUnits: 1_000, OSSBundleHold: 40_000, CampaignHold: 40_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits,
		OSSPoolWin5hCap: BundlePoolFullUnits, OSSWeeklyCOGSUncapped: true,
	}); err != nil || r.Status != BundleStatusOK {
		t.Fatalf("promo w2 reserve failed: res=%+v err=%v", r, err)
	}
	campSnap, err := store.CampaignUsageSnapshot(ctx)
	if err != nil {
		t.Fatalf("CampaignUsageSnapshot: %v", err)
	}
	if campSnap.PromoByWeek["promo-w1"].SpentMicros != 25_000 || campSnap.PromoByWeek["promo-w2"].HeldMicros != 40_000 {
		t.Fatalf("unexpected PromoByWeek: %+v", campSnap.PromoByWeek)
	}

	// P1-11: Slow lane weekly COGS ceiling (0 without uncapped fails closed, positive cap enforced & refunded on cancel).
	if r, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:sl1", Nonce: "sl-closed", Model: "glm-5.3", PeriodKey: "2028-03:paid", WeekKey: "week-2028-03-06", DayKey: "2028-03-06",
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 10_000, CampaignHold: 10_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: 50, OSSPoolWeeklyCap: 50, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		AllowSlowLaneFallback: true, SlowLaneWeeklyCapMicros: 0, SlowLaneWeeklyUncapped: false,
	}); err != nil || r.Status != BundleStatusWindowWeeklyExhausted {
		t.Fatalf("slow lane cap=0 without uncapped MUST fail closed window_weekly_exhausted, got res=%+v err=%v", r, err)
	}
	rOK, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:sl1", Nonce: "sl-1", Model: "glm-5.3", PeriodKey: "2028-03:paid", WeekKey: "week-2028-03-06", DayKey: "2028-03-06",
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 10_000, CampaignHold: 10_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: 50, OSSPoolWeeklyCap: 50, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		AllowSlowLaneFallback: true, SlowLaneWeeklyCapMicros: 15_000,
	})
	if err != nil || rOK.Status != BundleStatusOK || rOK.FundingSource != FundingSlowLaneFallback {
		t.Fatalf("slow lane under cap should succeed: res=%+v err=%v", rOK, err)
	}
	if _, err := store.Complete(ctx, BundleCompleteRequest{Subject: "o:sl1", Nonce: "sl-1", ActualCampaignMicros: 10_000}); err != nil {
		t.Fatalf("slow lane complete failed: %v", err)
	}
	if rDeny, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:sl1", Nonce: "sl-2", Model: "glm-5.3", PeriodKey: "2028-03:paid", WeekKey: "week-2028-03-06", DayKey: "2028-03-06",
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 10_000, CampaignHold: 10_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: 50, OSSPoolWeeklyCap: 50, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		AllowSlowLaneFallback: true, SlowLaneWeeklyCapMicros: 15_000,
	}); err != nil || rDeny.Status != BundleStatusWindowWeeklyExhausted {
		t.Fatalf("slow lane over weekly cap MUST deny window_weekly_exhausted, got res=%+v err=%v", rDeny, err)
	}
	// Next week resets slow-lane weekly ceiling.
	if rNext, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:sl1", Nonce: "sl-3", Model: "glm-5.3", PeriodKey: "2028-03:paid", WeekKey: "week-2028-03-13", DayKey: "2028-03-13",
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 10_000, CampaignHold: 10_000,
		OSSConcLimit: 1, OSSPoolMonthlyCap: 50, OSSPoolWeeklyCap: 50, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
		AllowSlowLaneFallback: true, SlowLaneWeeklyCapMicros: 15_000,
	}); err != nil || rNext.Status != BundleStatusOK || rNext.FundingSource != FundingSlowLaneFallback {
		t.Fatalf("slow lane next week should reset: res=%+v err=%v", rNext, err)
	}
	if _, err := store.Cancel(ctx, "o:sl1", "sl-3"); err != nil {
		t.Fatalf("slow lane cancel failed: %v", err)
	}
}

func TestBundleQuota_DynamicCampaignOverridesAndEffectiveExpiry(t *testing.T) {
	ctx := context.Background()
	cur := time.Date(2028, 3, 6, 12, 0, 0, 0, time.UTC)
	store, mr, _ := newMiniBundleStore(t, BundleQuotaConfig{
		PromoCapMicros:      1_000_000,
		TasteCapMicros:      500_000,
		TasteDailyCapMicros: 200_000,
		Now:                 func() time.Time { return cur },
	})
	mr.SetTime(cur)

	int64Ptr := func(v int64) *int64 { return &v }
	pastExp := cur.Add(-time.Minute).Unix()
	futureExp := cur.Add(48 * time.Hour).Unix()
	tooFarExp := cur.Add(366 * 24 * time.Hour).Unix()
	longMultiByteReason := strings.Repeat("é", 257)

	// Validation guards fail closed with ErrInvalidBundleRequest.
	for _, tc := range []struct {
		name string
		upd  BundleCampaignLimitsUpdate
	}{
		{"empty_reason", BundleCampaignLimitsUpdate{PromoCapMicros: int64Ptr(2_000_000), Reason: "  "}},
		{"long_reason", BundleCampaignLimitsUpdate{PromoCapMicros: int64Ptr(2_000_000), Reason: longMultiByteReason}},
		{"no_fields", BundleCampaignLimitsUpdate{Reason: "noop"}},
		{"reset_with_override", BundleCampaignLimitsUpdate{Reset: true, PromoCapMicros: int64Ptr(2_000_000), Reason: "bad"}},
		{"zero_cap", BundleCampaignLimitsUpdate{PromoCapMicros: int64Ptr(0), Reason: "bad"}},
		{"over_max_cap", BundleCampaignLimitsUpdate{PromoCapMicros: int64Ptr(MaxCampaignCapMicros + 1), Reason: "bad"}},
		{"past_expiry", BundleCampaignLimitsUpdate{PromoExpiresAtUnix: int64Ptr(pastExp), Reason: "bad"}},
		{"over_365d_expiry", BundleCampaignLimitsUpdate{PromoExpiresAtUnix: int64Ptr(tooFarExp), Reason: "bad"}},
		{"daily_gt_taste_direct", BundleCampaignLimitsUpdate{TasteCapMicros: int64Ptr(1_000_000), TasteDailyCapMicros: int64Ptr(1_000_001), Reason: "bad"}},
		{"daily_gt_taste_default", BundleCampaignLimitsUpdate{TasteDailyCapMicros: int64Ptr(600_000), Reason: "bad"}},
	} {
		if _, err := store.SetCampaignLimits(ctx, tc.upd); !errors.Is(err, ErrInvalidBundleRequest) {
			t.Fatalf("%s: expected ErrInvalidBundleRequest, got %v", tc.name, err)
		}
	}

	// Exhaust configured $1.00 promo cap.
	seatExp := cur.Add(2 * time.Hour).Unix()
	r1, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:dyn1", Nonce: "dyn-1", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-06:promo", DayKey: "2028-03-06",
		IsPromo: true, PromoExpiresAtUnix: seatExp,
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 900_000, CampaignHold: 900_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r1.Status != BundleStatusOK {
		t.Fatalf("initial reserve failed: res=%+v err=%v", r1, err)
	}
	rDeny, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:dyn1", Nonce: "dyn-2", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-06:promo", DayKey: "2028-03-06",
		IsPromo: true, PromoExpiresAtUnix: seatExp,
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 200_000, CampaignHold: 200_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rDeny.Status != BundleStatusCampaignCapExhausted {
		t.Fatalf("expected campaign_cap_exhausted before override, got res=%+v err=%v", rDeny, err)
	}

	// Raise caps and extend cutoff dynamically; snapshot returned atomically in same call.
	snap, err := store.SetCampaignLimits(ctx, BundleCampaignLimitsUpdate{
		PromoCapMicros:      int64Ptr(5_000_000),
		TasteCapMicros:      int64Ptr(2_000_000),
		TasteDailyCapMicros: int64Ptr(400_000),
		PromoExpiresAtUnix:  int64Ptr(futureExp),
		Reason:              "scale campaign capacity",
	})
	if err != nil {
		t.Fatalf("SetCampaignLimits failed: %v", err)
	}
	if _, err := store.SetCampaignLimits(ctx, BundleCampaignLimitsUpdate{
		TasteDailyCapMicros: int64Ptr(2_500_000),
		Reason:              "exceeds retained taste cap",
	}); !errors.Is(err, ErrInvalidBundleRequest) {
		t.Fatalf("partial taste_daily_cap > retained taste_cap must fail ErrInvalidBundleRequest, got %v", err)
	}
	if _, err := store.SetCampaignLimits(ctx, BundleCampaignLimitsUpdate{
		PromoCapMicros:       int64Ptr(6_000_000),
		MaxCombinedCapMicros: int64Ptr(7_500_000),
		Reason:               "exceeds combined cap with retained taste cap",
	}); !errors.Is(err, ErrInvalidBundleRequest) {
		t.Fatalf("partial promo_cap + retained taste_cap > max_combined_cap must fail ErrInvalidBundleRequest, got %v", err)
	}
	if _, err := store.SetCampaignLimits(ctx, BundleCampaignLimitsUpdate{
		PromoExpiresAtUnix: int64Ptr(cur.Add(24 * time.Hour).Unix()),
		Reason:             "shorten existing override",
	}); !errors.Is(err, ErrInvalidBundleRequest) {
		t.Fatalf("non-monotonic promo_expires_at must fail ErrInvalidBundleRequest, got %v", err)
	}
	if _, err := store.SetCampaignLimits(ctx, BundleCampaignLimitsUpdate{
		MaxCombinedCapMicros: int64Ptr(10_000_000),
		Reason:               "combined cap alone",
	}); !errors.Is(err, ErrInvalidBundleRequest) {
		t.Fatalf("max_combined_cap alone must fail ErrInvalidBundleRequest, got %v", err)
	}
	if snap.PromoCapMicros != 5_000_000 || snap.ConfiguredPromoCapMicros != 1_000_000 ||
		snap.TasteCapMicros != 2_000_000 || snap.ConfiguredTasteCapMicros != 500_000 ||
		snap.TasteDayCapMicros != 400_000 || snap.ConfiguredTasteDailyCapMicros != 200_000 ||
		snap.PromoExpiresAtOverride != time.Unix(futureExp, 0).UTC().Format(time.RFC3339) ||
		snap.OverrideReason != "scale campaign capacity" || snap.OverrideUpdatedAt == "" {
		t.Fatalf("unexpected snapshot after override: %+v", snap)
	}

	// Advance past seatExp (still before futureExp):
	// - non-extended seat (seatExp in past) MUST fail closed promo_expired even when override exists!
	// - extended seat (PromoExpiresAtUnix: futureExp) MUST succeed using the raised cap!
	// - unset seat expiry (0) MUST fail closed promo_expired!
	mr.SetTime(cur.Add(4 * time.Hour))
	rExpiredSeat, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:dyn1", Nonce: "dyn-expired-seat", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-06:promo", DayKey: "2028-03-06",
		IsPromo: true, PromoExpiresAtUnix: seatExp,
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 200_000, CampaignHold: 200_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rExpiredSeat.Status != BundleStatusPromoExpired {
		t.Fatalf("non-extended seat past seatExp MUST stay fail-closed promo_expired even with override, got res=%+v err=%v", rExpiredSeat, err)
	}
	r2, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:dyn1", Nonce: "dyn-2", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-06:promo", DayKey: "2028-03-06",
		IsPromo: true, PromoExpiresAtUnix: futureExp,
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 200_000, CampaignHold: 200_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || r2.Status != BundleStatusOK {
		t.Fatalf("expected extended seat with raised cap to admit dyn-2, got res=%+v err=%v", r2, err)
	}
	rNoExp, err := store.Reserve(ctx, BundleReserveRequest{
		Subject: "o:dyn1", Nonce: "dyn-noexp", Model: "glm-5.3",
		PeriodKey: "2028-03:promo", WeekKey: "week-2028-03-06:promo", DayKey: "2028-03-06",
		IsPromo: true, PromoExpiresAtUnix: 0,
		TryOSSBundle: true, OSSPoolHoldUnits: 100, OSSBundleHold: 100_000, CampaignHold: 100_000,
		OSSConcLimit: 2, OSSPoolMonthlyCap: BundlePoolFullUnits, OSSPoolWeeklyCap: BundlePoolFullUnits, OSSWin5hUncapped: true, OSSWeeklyCOGSUncapped: true,
	})
	if err != nil || rNoExp.Status != BundleStatusPromoExpired {
		t.Fatalf("unset seat expiry MUST stay fail-closed promo_expired even with override, got res=%+v err=%v", rNoExp, err)
	}
	if eff, err := store.EffectivePromoExpiry(ctx, 0); err != nil || eff != 0 {
		t.Fatalf("EffectivePromoExpiry(0) = (%d, %v), want (0, nil)", eff, err)
	}
	if eff, err := store.EffectivePromoExpiry(ctx, seatExp); err != nil || eff != futureExp {
		t.Fatalf("EffectivePromoExpiry(seatExp) = (%d, %v), want (%d, nil)", eff, err, futureExp)
	}

	// Reset removes override hash and reverts to configured caps; shorter expiry is allowed after reset.
	afterReset, err := store.SetCampaignLimits(ctx, BundleCampaignLimitsUpdate{Reset: true, Reason: "restore defaults"})
	if err != nil {
		t.Fatalf("SetCampaignLimits reset failed: %v", err)
	}
	if afterReset.PromoCapMicros != 1_000_000 || afterReset.PromoExpiresAtOverride != "" || afterReset.OverrideReason != "" {
		t.Fatalf("unexpected snapshot after reset: %+v", afterReset)
	}
	reSet, err := store.SetCampaignLimits(ctx, BundleCampaignLimitsUpdate{
		PromoExpiresAtUnix: int64Ptr(cur.Add(24 * time.Hour).Unix()),
		Reason:             "allowed after reset",
	})
	if err != nil || reSet.PromoExpiresAtOverride == "" {
		t.Fatalf("setting shorter expiry after reset failed: snap=%+v err=%v", reSet, err)
	}
}
