package routing

import (
	"errors"
	"sync"
	"testing"
	"time"
)

func testOSSControllerConfig(nowFn func() time.Time) OSSRoutingConfig {
	return OSSRoutingConfig{
		// Omit InitialMode to verify default is strictly "serverless" ($0 idle GPU spend).
		OffPeakStartHourUTC: 0,
		OffPeakEndHourUTC:   8,
		DedicatedTargets: map[string][]OSSTarget{
			"glm-5.3-flash": {
				{
					ProviderID:      "sglang_flash_2xb200",
					ProviderType:    "sglang_dedicated",
					Priority:        1,
					Weight:          100,
					MaxConcurrent:   4,
					SaturationRatio: 0.75, // spills over at 3 in-flight during peak
					ZDRVerified:     true,
					EvalBatchFill:   true,
				},
			},
			"glm-5.3": {
				{
					ProviderID:      "sglang_glm53_8xb200",
					ProviderType:    "sglang_dedicated",
					Priority:        1,
					Weight:          100,
					MaxConcurrent:   2,
					SaturationRatio: 1.0,
					ZDRVerified:     true,
					EvalBatchFill:   true,
				},
			},
		},
		ServerlessTargets: map[string][]OSSTarget{
			"glm-5.3-flash": {
				{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, Weight: 60, ZDRVerified: true},
				{ProviderID: "nebius", ProviderType: "nebius", Priority: 2, Weight: 40, ZDRVerified: true},
				// Misconfigured proprietary & non-ZDR entries must NEVER be selected for OSS bundle!
				{ProviderID: "anthropic", ProviderType: "anthropic", Priority: 1, Weight: 100, ZDRVerified: true},
				{ProviderID: "non_zdr_cheap", ProviderType: "openai", Priority: 1, Weight: 100, ZDRVerified: false},
			},
			"glm-5.3": {
				{ProviderID: "parasail", ProviderType: "parasail", Priority: 2, Weight: 50, ZDRVerified: true},
				{ProviderID: "fireworks", ProviderType: "fireworks", Priority: 2, Weight: 50, ZDRVerified: true},
			},
		},
		Now: nowFn,
	}
}

func TestOSSRouting_DefaultServerlessZeroDedicatedTraffic(t *testing.T) {
	now := time.Date(2030, 6, 10, 14, 0, 0, 0, time.UTC)
	ctrl, err := NewOSSRoutingController(testOSSControllerConfig(func() time.Time { return now }))
	if err != nil {
		t.Fatalf("NewOSSRoutingController: %v", err)
	}
	if ctrl.Mode() != OSSRoutingModeServerless {
		t.Fatalf("default mode = %q, want %q", ctrl.Mode(), OSSRoutingModeServerless)
	}

	targets, dec, err := ctrl.SelectTargets(OSSRouteRequest{
		Model:         "glm-5.3-flash",
		FundingSource: "oss_bundle",
		Now:           now,
	})
	if err != nil {
		t.Fatalf("SelectTargets: %v", err)
	}
	if dec.Mode != OSSRoutingModeServerless || dec.DedicatedEligible != 0 {
		t.Fatalf("unexpected decision in serverless mode: %+v", dec)
	}
	for _, tgt := range targets {
		if tgt.Dedicated {
			t.Fatalf("serverless mode must send ZERO traffic to dedicated target %q", tgt.ProviderID)
		}
		if IsProprietaryProvider(tgt.ProviderID, tgt.ProviderType) || !tgt.ZDRVerified {
			t.Fatalf("selected ineligible target %+v", tgt)
		}
	}
	if len(targets) != 2 || targets[0].ProviderID != "parasail" || targets[1].ProviderID != "nebius" {
		t.Fatalf("targets = %+v, want [parasail, nebius]", targets)
	}

	// AcquireDedicatedSlot must refuse in serverless mode.
	if rel, ok := ctrl.AcquireDedicatedSlot("glm-5.3-flash", "sglang_flash_2xb200"); ok || rel != nil {
		t.Fatal("AcquireDedicatedSlot succeeded in serverless mode")
	}
}

func TestOSSRouting_ZeroDowntimeFlipHybridSpilloverAndFailover(t *testing.T) {
	peakTime := time.Date(2030, 6, 15, 16, 0, 0, 0, time.UTC) // peak hour
	offPeakTime := time.Date(2030, 6, 15, 3, 0, 0, 0, time.UTC)
	ctrl, err := NewOSSRoutingController(testOSSControllerConfig(func() time.Time { return peakTime }))
	if err != nil {
		t.Fatalf("NewOSSRoutingController: %v", err)
	}

	// Live zero-downtime flip: serverless -> hybrid
	snap, err := ctrl.SetMode(OSSRoutingModeHybrid, "dedicated_flip_flash_ready")
	if err != nil {
		t.Fatalf("SetMode(hybrid): %v", err)
	}
	if snap.Mode != OSSRoutingModeHybrid || snap.Generation != 2 || snap.LastReason != "dedicated_flip_flash_ready" {
		t.Fatalf("unexpected snapshot after flip: %+v", snap)
	}

	// Priority 1 must now be dedicated SGLang, priority 2 ZDR serverless pool.
	targets, dec, err := ctrl.SelectTargets(OSSRouteRequest{
		Model:         "glm-5.3-flash",
		FundingSource: "oss_bundle",
		Now:           peakTime,
	})
	if err != nil {
		t.Fatalf("SelectTargets hybrid: %v", err)
	}
	if dec.Spillover || targets[0].ProviderID != "sglang_flash_2xb200" || !targets[0].Dedicated {
		t.Fatalf("expected dedicated first in hybrid mode: dec=%+v targets=%+v", dec, targets)
	}
	if len(targets) != 3 || targets[1].ProviderID != "parasail" || targets[2].ProviderID != "nebius" {
		t.Fatalf("expected serverless spillover pool behind dedicated: %+v", targets)
	}

	// Saturate dedicated target up to peak saturation cap (4 * 0.75 = 3 slots).
	var releases []func()
	for i := 0; i < 3; i++ {
		rel, ok := ctrl.AcquireDedicatedSlot("glm-5.3-flash", "sglang_flash_2xb200")
		if !ok {
			t.Fatalf("slot %d should have been acquired", i)
		}
		releases = append(releases, rel)
	}
	// 4th concurrent peak slot must refuse & trigger automatic spillover to ZDR serverless.
	if _, ok := ctrl.AcquireDedicatedSlot("glm-5.3-flash", "sglang_flash_2xb200"); ok {
		t.Fatal("peak saturation cap (3) should block 4th slot")
	}
	targets, dec, err = ctrl.SelectTargets(OSSRouteRequest{
		Model:         "glm-5.3-flash",
		FundingSource: "oss_bundle",
		Now:           peakTime,
	})
	if err != nil {
		t.Fatalf("SelectTargets during spillover: %v", err)
	}
	if !dec.Spillover || dec.DedicatedEligible != 0 || targets[0].Dedicated || (targets[0].ProviderID != "parasail" && targets[0].ProviderID != "nebius") {
		t.Fatalf("expected automatic serverless spillover when saturated: dec=%+v targets=%+v", dec, targets)
	}

	// Off-peak / nighttime eval-flex batch filling may utilize spare slot #4
	// (up to full MaxConcurrent=4) to keep paid GPUs saturated at night.
	targets, dec, err = ctrl.SelectTargets(OSSRouteRequest{
		Model:         "glm-5.3-flash",
		FundingSource: "oss_bundle",
		IsEvalFlex:    true,
		Now:           offPeakTime,
	})
	if err != nil {
		t.Fatalf("SelectTargets off-peak eval-flex: %v", err)
	}
	if !dec.EvalBatchFilled || !dec.OffPeak || targets[0].ProviderID != "sglang_flash_2xb200" {
		t.Fatalf("expected nighttime eval batch filling onto dedicated GPU: dec=%+v targets=%+v", dec, targets)
	}
	rel4, ok4 := ctrl.AcquireDedicatedSlotFor("glm-5.3-flash", "sglang_flash_2xb200", true)
	if !ok4 || rel4 == nil {
		t.Fatal("AcquireDedicatedSlotFor(..., allowEvalBatchFill=true) should acquire slot 4 up to full MaxConcurrent=4")
	}
	// Slot 5 exceeds full MaxConcurrent=4 even with eval batch fill!
	if _, ok5 := ctrl.AcquireDedicatedSlotFor("glm-5.3-flash", "sglang_flash_2xb200", true); ok5 {
		t.Fatal("AcquireDedicatedSlotFor should never exceed MaxConcurrent=4")
	}
	releases = append(releases, rel4)

	// Release dedicated slots; verify recovery back to dedicated.
	for _, rel := range releases {
		rel()
	}

	// Fault failover: open circuit on dedicated target -> automatic failover to serverless.
	ctrl.SetTargetCircuitOpen("sglang_flash_2xb200", true)
	targets, dec, err = ctrl.SelectTargets(OSSRouteRequest{
		Model:         "glm-5.3-flash",
		FundingSource: "oss_bundle",
		Now:           peakTime,
	})
	if err != nil || !dec.Spillover || targets[0].Dedicated || (targets[0].ProviderID != "parasail" && targets[0].ProviderID != "nebius") {
		t.Fatalf("expected fault failover to serverless when dedicated circuit open: err=%v dec=%+v targets=%+v", err, dec, targets)
	}

	// Sticky prompt-cache affinity pins preferred healthy provider to front of its tier.
	targets, _, err = ctrl.SelectTargets(OSSRouteRequest{
		Model:             "glm-5.3-flash",
		FundingSource:     "oss_bundle",
		PreferredProvider: "nebius",
		Now:               peakTime,
	})
	if err != nil || targets[0].ProviderID != "nebius" {
		t.Fatalf("expected sticky prompt-cache affinity to prefer nebius: err=%v targets=%+v", err, targets)
	}

	// Invalid mode rejected without altering state.
	if _, err := ctrl.SetMode("bogus_mode", "bad"); !errors.Is(err, ErrInvalidOSSRoutingMode) {
		t.Fatalf("expected ErrInvalidOSSRoutingMode, got %v", err)
	}
	if ctrl.Mode() != OSSRoutingModeHybrid {
		t.Fatalf("mode changed after invalid SetMode: %q", ctrl.Mode())
	}
}

func TestOSSRouting_StrictOSSFailoverIsolationFailClosed(t *testing.T) {
	now := time.Date(2030, 6, 10, 12, 0, 0, 0, time.UTC)
	ctrl, err := NewOSSRoutingController(OSSRoutingConfig{
		InitialMode: OSSRoutingModeServerless,
		ServerlessTargets: map[string][]OSSTarget{
			"glm-5.3": {
				{ProviderID: "parasail", ProviderType: "parasail", ZDRVerified: true},
				{ProviderID: "anthropic", ProviderType: "anthropic", ZDRVerified: true},
				{ProviderID: "openai", ProviderType: "openai", ZDRVerified: true},
				{ProviderID: "bedrock", ProviderType: "bedrock", ZDRVerified: true},
				{ProviderID: "vertex-prod", ProviderType: "vertex", ZDRVerified: true},
				{ProviderID: "gemini", ProviderType: "gemini", ZDRVerified: true},
			},
		},
		Now: func() time.Time { return now },
	})
	if err != nil {
		t.Fatal(err)
	}

	// Mark the only OSS ZDR target unhealthy: MUST fail closed (503), NEVER fail over to proprietary!
	ctrl.SetTargetHealth("parasail", false)
	for _, funding := range []string{"oss_bundle", "free_taste", "slow_lane_fallback"} {
		_, _, err := ctrl.SelectTargets(OSSRouteRequest{
			Model:         "glm-5.3",
			FundingSource: funding,
			Now:           now,
		})
		if !errors.Is(err, ErrOSSPoolUnavailable) {
			t.Fatalf("funding=%s: expected ErrOSSPoolUnavailable when all OSS ZDR down, got %v", funding, err)
		}
	}

	// Direct proprietary model requests on OSS funding are blocked.
	for _, model := range []string{"claude-opus-5.5", "anthropic/claude-fable-5", "gpt-6.3-astra", "openai/o3", "gemini-3-pro", "grok-5"} {
		err := ValidateOSSFailoverTarget("oss_bundle", "parasail", "parasail", model, true)
		if !errors.Is(err, ErrOSSProprietaryFailoverBlocked) {
			t.Errorf("model %q: expected ErrOSSProprietaryFailoverBlocked, got %v", model, err)
		}
	}

	// Proprietary providers are blocked even if model name looks OSS.
	for _, prov := range [][2]string{
		{"openai", "openai"},
		{"anthropic", "anthropic"},
		{"bedrock", "bedrock"},
		{"gemini", "gemini"},
		{"vertex-us", "vertex"},
		{"azure-east", "azure"},
		{"xai", "xai"},
	} {
		err := ValidateOSSFailoverTarget("free_taste", prov[0], prov[1], "glm-5.3-flash", true)
		if !errors.Is(err, ErrOSSProprietaryFailoverBlocked) {
			t.Errorf("provider %v: expected ErrOSSProprietaryFailoverBlocked, got %v", prov, err)
		}
	}
}

func TestOSSRouting_DemandTrackerDedicatedFlipReadiness(t *testing.T) {
	cur := time.Date(2030, 6, 18, 12, 0, 0, 0, time.UTC)
	tracker := NewOSSDemandTracker(3_000_000_000, 9_000_000_000, func() time.Time { return cur })

	// Below thresholds: $85/day Flash ($2,550/mo < $3,000/mo), $250/day Flagship ($7,500/mo < $9,000/mo).
	tracker.Record(OSSDemandEvent{
		Timestamp:         cur.Add(-2 * time.Hour),
		Model:             "glm-5.3-flash",
		ModelClass:        "oss_flash",
		SpendMicros:       85_000_000,
		InputTokens:       1_000_000,
		CachedInputTokens: 880_000, // 88% cache hit ratio
		OutputTokens:      200_000,
	})
	tracker.Record(OSSDemandEvent{
		Timestamp:         cur.Add(-1 * time.Hour),
		Model:             "glm-5.3",
		ModelClass:        "oss_flagship",
		SpendMicros:       250_000_000,
		InputTokens:       1_000_000,
		CachedInputTokens: 900_000,
		OutputTokens:      250_000,
	})
	// Stale event (> 24h ago) must be pruned and excluded from run-rate.
	tracker.Record(OSSDemandEvent{
		Timestamp:   cur.Add(-25 * time.Hour),
		Model:       "glm-5.3-flash",
		ModelClass:  "oss_flash",
		SpendMicros: 900_000_000,
	})

	r := tracker.DedicatedFlipReadiness(cur)
	if r.FlashReady || r.FlagshipReady || r.RecommendedMode != OSSRoutingModeServerless {
		t.Fatalf("should NOT be ready below thresholds: %+v", r)
	}
	if r.FlashMonthlyRunRateMicros != 2_550_000_000 {
		t.Fatalf("FlashMonthlyRunRateMicros = %d, want 2550000000", r.FlashMonthlyRunRateMicros)
	}
	if r.PromptCacheHitRatio != 0.89 {
		t.Fatalf("PromptCacheHitRatio = %v, want 0.89", r.PromptCacheHitRatio)
	}

	// Cross Flash threshold: +$15/day => $100/day * 30 = $3,000/mo -> flash_ready = true!
	tracker.Record(OSSDemandEvent{
		Timestamp:   cur,
		Model:       "deepseek-v4.1-flash",
		ModelClass:  "oss_flash",
		SpendMicros: 15_000_000,
		InputTokens: 100_000,
	})
	r = tracker.DedicatedFlipReadiness(cur)
	if !r.FlashReady || r.FlagshipReady || r.RecommendedMode != OSSRoutingModeHybrid {
		t.Fatalf("expected flash_ready=true flagship_ready=false hybrid: %+v", r)
	}

	// Cross Flagship threshold: +$51/day => $301/day * 30 = $9,030/mo -> flagship_ready = true!
	tracker.Record(OSSDemandEvent{
		Timestamp:   cur,
		Model:       "glm-5.4",
		ModelClass:  "oss_premium",
		SpendMicros: 51_000_000,
		InputTokens: 100_000,
	})
	r = tracker.DedicatedFlipReadiness(cur)
	if !r.FlashReady || !r.FlagshipReady {
		t.Fatalf("expected both flash_ready and flagship_ready true: %+v", r)
	}
}

func TestOSSRouting_ConcurrentModeFlipAndSelectRaceFree(t *testing.T) {
	now := time.Date(2030, 6, 15, 14, 0, 0, 0, time.UTC)
	ctrl, err := NewOSSRoutingController(testOSSControllerConfig(func() time.Time { return now }))
	if err != nil {
		t.Fatal(err)
	}

	var wg sync.WaitGroup
	for g := 0; g < 16; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for i := 0; i < 100; i++ {
				if id%4 == 0 {
					modes := []OSSRoutingMode{OSSRoutingModeServerless, OSSRoutingModeHybrid, OSSRoutingModeDedicatedPrimary}
					_, _ = ctrl.SetMode(modes[i%3], "concurrent-flip")
				} else {
					_, _, _ = ctrl.SelectTargets(OSSRouteRequest{
						Model:         "glm-5.3-flash",
						FundingSource: "oss_bundle",
						Now:           now,
					})
					_ = ctrl.Snapshot()
				}
			}
		}(g)
	}
	wg.Wait()
}

func TestOSSRouting_WeightedDistributionOnEqualPriorityTargetsAnd404Failover(t *testing.T) {
	// Verify 404 is included in OSSFailoverStatusCodes.
	has404 := false
	for _, code := range OSSFailoverStatusCodes {
		if code == 404 {
			has404 = true
			break
		}
	}
	if !has404 {
		t.Fatalf("OSSFailoverStatusCodes missing 404: %v", OSSFailoverStatusCodes)
	}

	ctrl, err := NewOSSRoutingController(OSSRoutingConfig{
		InitialMode: OSSRoutingModeServerless,
		ServerlessTargets: map[string][]OSSTarget{
			"glm-5.3": {
				{ProviderID: "parasail", Priority: 2, Weight: 60, ZDRVerified: true, ModelOverride: "zai-org/GLM-5.3"},
				{ProviderID: "nebius", Priority: 2, Weight: 40, ZDRVerified: true, ModelOverride: "zai-org/GLM-5.3"},
				{ProviderID: "deepinfra", Priority: 3, Weight: 100, ZDRVerified: true, ModelOverride: "zai-org/GLM-5.3"},
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	counts := map[string]int{}
	for i := 0; i < 100; i++ {
		targets, _, err := ctrl.SelectTargets(OSSRouteRequest{
			Model:         "glm-5.3",
			FundingSource: "oss_bundle",
		})
		if err != nil {
			t.Fatal(err)
		}
		if len(targets) != 3 {
			t.Fatalf("expected 3 targets, got %d", len(targets))
		}
		// Priority 3 target must ALWAYS stay behind Priority 2 targets.
		if targets[2].ProviderID != "deepinfra" {
			t.Fatalf("priority 3 target deepinfra promoted ahead of priority 2: %+v", targets)
		}
		counts[targets[0].ProviderID]++
	}
	if counts["parasail"] != 60 || counts["nebius"] != 40 {
		t.Fatalf("equal-priority weighted distribution mismatch: got %v, want parasail=60 nebius=40", counts)
	}
}
