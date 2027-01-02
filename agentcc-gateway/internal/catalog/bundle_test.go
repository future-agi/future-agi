package catalog

import (
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routerbilling"
)

func boolPtr(v bool) *bool { return &v }

func testBundlePolicyRegistry() *BundlePolicyRegistry {
	return NewBundlePolicyRegistry(map[BundleTier]BundleTierPolicySpec{
		"tier_free": {
			Tier:                  "tier_free",
			DisplayName:           "Free Tier",
			PriceMicros:           0,
			IsTasteTier:           true,
			AllowStaticAPIKey:     false,
			AllowSlowLane:         false,
			MaxContextTokens:      128000,
			MaxOutputTokens:       BundleMaxOutputTokens,
			SlowFallbackMaxOutput: BundleSlowFallbackMaxTokens,
			DailyRequestLimit:     80,
			Window5hRequestLimit:  20,
			Concurrency:           2,
			AllowedClasses:        []BundleModelClass{BundleClassOSSFlash},
		},
		"tier_a": {
			Tier:                    "tier_a",
			DisplayName:             "Tier A",
			PriceMicros:             10_000_000,
			AllowStaticAPIKey:       true,
			AllowSlowLane:           true,
			SlowLaneWeeklyCapMicros: 5_000_000,
			MaxContextTokens:        128000,
			MaxOutputTokens:         BundleMaxOutputTokens,
			SlowFallbackMaxOutput:   BundleSlowFallbackMaxTokens,
			Window5hBps:             2500,
			WindowWeeklyBps:         5000,
			WeeklyCOGSCapMicros:     15_000_000,
			Concurrency:             2,
			OSSModelMonthlyCapsMicros: map[string]int64{
				"glm-5.3":             50_000_000,
				"glm-5.3-flash":       25_000_000,
				"kimi-k3.1-pro":       25_000_000,
				"deepseek-v4.1-flash": 20_000_000,
				"glm-5.4":             20_000_000,
			},
			AllowedClasses: []BundleModelClass{BundleClassOSSFlash, BundleClassOSSFlagship, BundleClassOSSPremium},
		},
		"tier_b": {
			Tier:                    "tier_b",
			DisplayName:             "Tier B",
			PriceMicros:             30_000_000,
			AllowStaticAPIKey:       true,
			AllowSlowLane:           true,
			SlowLaneWeeklyCapMicros: 10_000_000,
			MaxOutputTokens:         BundleMaxOutputTokens,
			SlowFallbackMaxOutput:   BundleSlowFallbackMaxTokens,
			Window5hBps:             0,
			Window5hUncapped:        true,
			WindowWeeklyBps:         5000,
			WeeklyCOGSCapMicros:     60_000_000,
			Concurrency:             6,
			OSSModelMonthlyCapsMicros: map[string]int64{
				"glm-5.3":             200_000_000,
				"glm-5.3-flash":       100_000_000,
				"kimi-k3.1-pro":       100_000_000,
				"deepseek-v4.1-flash": 80_000_000,
				"glm-5.4":             80_000_000,
			},
			AllowedClasses:           []BundleModelClass{BundleClassOSSFlash, BundleClassOSSFlagship, BundleClassOSSPremium},
			PromoAllowStaticAPIKey:   boolPtr(false),
			PromoAllowSlowLane:       boolPtr(false),
			PromoMaxContextTokens:    128000,
			PromoWindow5hBps:         2500,
			PromoWindowWeeklyBps:     5000,
			PromoWeeklyCOGSCapMicros: 15_000_000,
			PromoConcurrency:         3,
			PromoLabel:               "Promo",
			AutoChargeAfterPromo:     boolPtr(false),
		},
		"tier_c": {
			Tier:                           "tier_c",
			DisplayName:                    "Tier C",
			PriceMicros:                    90_000_000,
			AllowStaticAPIKey:              true,
			AllowSlowLane:                  true,
			SlowLaneWeeklyCapMicros:        15_000_000,
			MaxOutputTokens:                BundleMaxOutputTokens,
			SlowFallbackMaxOutput:          BundleSlowFallbackMaxTokens,
			Window5hBps:                    0,
			Window5hUncapped:               true,
			WindowWeeklyBps:                5000,
			WeeklyCOGSCapMicros:            60_000_000,
			Concurrency:                    6,
			FrontierPoolMonthlyMicros:      50_000_000,
			FrontierWindow5hBps:            2500,
			FrontierWindowWeeklyBps:        5000,
			FrontierConcurrency:            6,
			FrontierRampDays:               14,
			RampedConcurrency:              10,
			RampedFrontierWindow5hBps:      0,
			RampedFrontierWindow5hUncapped: true,
			OSSModelMonthlyCapsMicros: map[string]int64{
				"glm-5.3":             200_000_000,
				"glm-5.3-flash":       100_000_000,
				"kimi-k3.1-pro":       100_000_000,
				"deepseek-v4.1-flash": 80_000_000,
				"glm-5.4":             80_000_000,
			},
			AllowedClasses: []BundleModelClass{BundleClassOSSFlash, BundleClassOSSFlagship, BundleClassOSSPremium, BundleClassFrontier},
		},
	})
}

func TestBundleCatalog_ConfigDrivenTiersAndFailClosedUnconfigured(t *testing.T) {
	// Empty or nil registry MUST fail closed with ErrUnknownBundleTier.
	var nilReg *BundlePolicyRegistry
	if _, err := nilReg.Policy("tier_a", false, 0); !errors.Is(err, ErrUnknownBundleTier) {
		t.Fatalf("nil registry Policy = %v, want ErrUnknownBundleTier", err)
	}
	emptyReg := NewBundlePolicyRegistry(nil)
	if _, err := emptyReg.Policy("tier_b", false, 0); !errors.Is(err, ErrUnknownBundleTier) {
		t.Fatalf("empty registry Policy = %v, want ErrUnknownBundleTier", err)
	}

	reg := testBundlePolicyRegistry()
	if !(reg.TierPriority("tier_c") > reg.TierPriority("tier_b") &&
		reg.TierPriority("tier_b") > reg.TierPriority("tier_a") &&
		reg.TierPriority("tier_a") > reg.TierPriority("tier_free")) {
		t.Fatalf("config-driven TierPriority ordering broken: c=%d b=%d a=%d free=%d",
			reg.TierPriority("tier_c"), reg.TierPriority("tier_b"), reg.TierPriority("tier_a"), reg.TierPriority("tier_free"))
	}

	// 1. tier_free
	ft, err := reg.Policy("tier_free", false, 0)
	if err != nil {
		t.Fatal(err)
	}
	if ft.PriceMicros != 0 || !ft.IsTasteTier || ft.DailyRequestLimit != 80 || ft.Window5hRequestLimit != 20 || ft.Concurrency != 2 || ft.AllowStaticAPIKey || ft.MaxContextTokens != 128000 {
		t.Fatalf("tier_free policy mismatch: %+v", ft)
	}

	// 2. tier_a
	ta, err := reg.Policy("tier_a", false, 0)
	if err != nil {
		t.Fatal(err)
	}
	wantTierA := map[string]int64{
		"glm-5.3":             50_000_000,
		"glm-5.3-flash":       25_000_000,
		"kimi-k3.1-pro":       25_000_000,
		"deepseek-v4.1-flash": 20_000_000,
		"glm-5.4":             20_000_000,
	}
	for m, capWant := range wantTierA {
		if got := ta.OSSModelMonthlyCapsMicros[m]; got != capWant {
			t.Errorf("tier_a[%s] = %d, want %d", m, got, capWant)
		}
	}
	if ta.Window5hBps != 2500 || ta.WindowWeeklyBps != 5000 || ta.Concurrency != 2 || !ta.AllowStaticAPIKey || ta.MaxContextTokens != 128000 {
		t.Fatalf("tier_a windows mismatch: %+v", ta)
	}

	// 3a. tier_b paid
	tbPaid, err := reg.Policy("tier_b", false, 0)
	if err != nil {
		t.Fatal(err)
	}
	if tbPaid.Window5hBps != 0 || tbPaid.WindowWeeklyBps != 5000 || tbPaid.Concurrency != 6 || !tbPaid.AllowStaticAPIKey || !tbPaid.AllowSlowLane {
		t.Fatalf("tier_b paid policy mismatch: %+v", tbPaid)
	}

	// 3b. tier_b promo overrides
	tbPromo, err := reg.Policy("tier_b", true, 0)
	if err != nil {
		t.Fatal(err)
	}
	if tbPromo.PriceMicros != 0 || !tbPromo.IsPromo || tbPromo.Window5hBps != 2500 || tbPromo.WindowWeeklyBps != 5000 || tbPromo.Concurrency != 3 || tbPromo.AllowStaticAPIKey || tbPromo.AllowSlowLane || tbPromo.MaxContextTokens != 128000 {
		t.Fatalf("tier_b promo policy mismatch: %+v", tbPromo)
	}

	// 4. tier_c: Day 3 (ramp active) vs Day 14 (ramped)
	tcNew, err := reg.Policy("tier_c", false, 3)
	if err != nil {
		t.Fatal(err)
	}
	if tcNew.FrontierPoolMonthlyMicros != 50_000_000 || tcNew.Window5hBps != 0 || tcNew.FrontierWindow5hBps != 2500 || tcNew.Concurrency != 6 || tcNew.OSSModelMonthlyCapsMicros["glm-5.3"] != 200_000_000 {
		t.Fatalf("tier_c new policy mismatch: %+v", tcNew)
	}
	tcAged, err := reg.Policy("tier_c", false, 14)
	if err != nil {
		t.Fatal(err)
	}
	if tcAged.FrontierWindow5hBps != 0 || tcAged.Concurrency != 10 || tcAged.FrontierConcurrency != 10 {
		t.Fatalf("tier_c aged policy mismatch: %+v", tcAged)
	}
}

func TestBundleCatalog_AntiModelConfusionAndExclusions(t *testing.T) {
	valid := []struct {
		raw   string
		canon string
		class BundleModelClass
	}{
		{"glm-5.3-flash", "glm-5.3-flash", BundleClassOSSFlash},
		{"z-ai/glm-5.3-flash", "glm-5.3-flash", BundleClassOSSFlash},
		{"parasail/glm-5.3", "glm-5.3", BundleClassOSSFlagship},
		{"moonshotai/kimi-k3.1-pro", "kimi-k3.1-pro", BundleClassOSSFlagship},
		{"deepseek/deepseek-v4.1-flash", "deepseek-v4.1-flash", BundleClassOSSFlash},
		{"deepseek-v4.1-flash-1017", "deepseek-v4.1-flash", BundleClassOSSFlash},
		{"deepseek/deepseek-v4.1-flash-1017", "deepseek-v4.1-flash", BundleClassOSSFlash},
		{"deepseek-ai/deepseek-v4.1-flash-1017", "deepseek-v4.1-flash", BundleClassOSSFlash},
		{"nebius/glm-5.4", "glm-5.4", BundleClassOSSPremium},
		{"anthropic/claude-opus-5.5", "claude-opus-5.5", BundleClassFrontier},
		{"claude-fable-5", "claude-fable-5", BundleClassFrontier},
		{"openai/gpt-6.3-astra", "gpt-6.3-astra", BundleClassFrontier},
		{"google/gemini-3-pro", "gemini-3-pro", BundleClassFrontier},
		{"grok-4.7", "grok-4.7", BundleClassFrontier},
		{"x-ai/grok-4.7", "grok-4.7", BundleClassFrontier},
		{"xai/grok-4.7", "grok-4.7", BundleClassFrontier},
		{"x-ai/grok-5", "grok-5", BundleClassFrontier},
	}
	frontierPolicy := BundleTierPolicy{
		AllowedClasses: map[BundleModelClass]bool{
			BundleClassOSSFlash:    true,
			BundleClassOSSFlagship: true,
			BundleClassOSSPremium:  true,
			BundleClassFrontier:    true,
		},
	}
	for _, tc := range valid {
		spec, ok := ClassifyBundleModel(tc.raw)
		if !ok || spec.CanonicalID != tc.canon || spec.Class != tc.class {
			t.Errorf("ClassifyBundleModel(%q) = (%+v, %v), want canon=%q class=%q", tc.raw, spec, ok, tc.canon, tc.class)
		}
		if IsOSSBundleClass(spec.Class) && (!spec.ZDRVerified || spec.OffPeakFactor != 0.5 || spec.EvalFlexFactor != 0.5) {
			t.Errorf("OSS model %q missing ZDR or 0.5x factors: %+v", tc.raw, spec)
		}
		if spec.Class == BundleClassFrontier && spec.ZDRVerified {
			t.Errorf("Frontier model %q must report ZDRVerified=false: %+v", tc.raw, spec)
		}
		if !frontierPolicy.AllowsModel(spec) {
			t.Errorf("policy allowing %q unexpectedly rejected spec %+v", tc.raw, spec)
		}
	}
	// OSS models MUST still require ZDRVerified=true.
	unverifiedOSS := BundleModelSpec{CanonicalID: "glm-5.3-flash", Class: BundleClassOSSFlash, ZDRVerified: false}
	if frontierPolicy.AllowsModel(unverifiedOSS) {
		t.Fatal("AllowsModel must reject OSS model when ZDRVerified is false")
	}

	attacks := []string{
		"parasail/claude-opus-5.5",
		"z-ai/gpt-6.3-astra",
		"sglang/claude-fable-5",
		"claude-opus-5.5:free",
		"glm-5.3:nitro",
		"openai/o3-deep-research",
		"perplexity/sonar-deep-research",
		"openai/sora-2",
		"google/veo-3",
		"openai/dall-e-3",
		"black-forest/flux-pro",
		"openai/gpt-4o-realtime-preview",
		"openai/whisper-1",
		"../glm-5.3",
		"glm-5.3?tier=tier_c",
		"unknown-unpriced-model",
	}
	for _, raw := range attacks {
		spec, ok := ClassifyBundleModel(raw)
		if ok || spec.Class != BundleClassExcluded {
			t.Errorf("attack %q was NOT rejected fail-closed: spec=%+v ok=%v", raw, spec, ok)
		}
	}
}

func TestBundleCatalog_PoolScopedAutoNeverWidensIntoFrontier(t *testing.T) {
	reg := testBundlePolicyRegistry()
	autoAliases := []string{"auto", "agentcc/auto", "omega-default", "omega/auto", "openrouter/auto", "openrouter/auto-beta", "OpenRouter/Auto"}
	for _, name := range autoAliases {
		if !IsBundleAutoModel(name) {
			t.Errorf("IsBundleAutoModel(%q) = false, want true", name)
		}
	}

	// tier_free: ALWAYS oss_flash regardless of preference/complexity.
	ft, _ := reg.Policy("tier_free", false, 0)
	for _, pref := range []string{"cost", "balanced", "quality"} {
		for _, comp := range []int{1, 15, 50} {
			spec, err := ft.ResolveAutoModel(pref, comp)
			if err != nil {
				t.Fatal(err)
			}
			if spec.Class != BundleClassOSSFlash {
				t.Fatalf("tier_free auto widened to %s (%s)", spec.CanonicalID, spec.Class)
			}
		}
	}

	// tier_a and tier_b (paid & promo): NEVER widen into Frontier/proprietary!
	for _, tc := range []struct {
		tier  BundleTier
		promo bool
	}{
		{"tier_a", false},
		{"tier_b", false},
		{"tier_b", true},
	} {
		pol, _ := reg.Policy(tc.tier, tc.promo, 0)
		for _, pref := range []string{"cost", "balanced", "quality"} {
			for _, comp := range []int{1, 15, 40, 100} {
				spec, err := pol.ResolveAutoModel(pref, comp)
				if err != nil {
					t.Fatal(err)
				}
				if !IsOSSBundleClass(spec.Class) || spec.Class == BundleClassFrontier {
					t.Fatalf("tier=%s promo=%v auto widened into non-OSS %s (%s)", tc.tier, tc.promo, spec.CanonicalID, spec.Class)
				}
			}
		}
	}

	// tier_c: draws OSS for cost/simple, permits Frontier for quality/complex.
	tcPol, _ := reg.Policy("tier_c", false, 0)
	simpleSpec, _ := tcPol.ResolveAutoModel("cost", 5)
	if !IsOSSBundleClass(simpleSpec.Class) {
		t.Fatalf("tier_c simple/cost should pick OSS first, got %s", simpleSpec.CanonicalID)
	}
	complexSpec, _ := tcPol.ResolveAutoModel("quality", 40)
	if complexSpec.Class != BundleClassFrontier {
		t.Fatalf("tier_c quality/complex should allow Frontier, got %s", complexSpec.CanonicalID)
	}
}

func TestBundleCatalog_PayloadClampsAndEndpointExclusions(t *testing.T) {
	reg := testBundlePolicyRegistry()
	ta, _ := reg.Policy("tier_a", false, 0)

	n5 := 5
	maxOut := 65536
	req := &models.ChatCompletionRequest{
		Model:     "glm-5.3",
		N:         &n5,
		MaxTokens: &maxOut,
		Extra: map[string]json.RawMessage{
			"best_of": json.RawMessage(`10`),
			"n":       json.RawMessage(`8`),
		},
	}
	clamped, err := ta.ClampChatRequest(false, req, 50_000)
	if err != nil {
		t.Fatalf("ClampChatRequest: %v", err)
	}
	if *req.N != 1 || *req.MaxTokens != 16384 || clamped.N != 1 || clamped.MaxTokens != 16384 || !clamped.ClampedN || !clamped.ClampedMaxTokens {
		t.Fatalf("payload clamps failed: req.N=%d req.MaxTokens=%d res=%+v", *req.N, *req.MaxTokens, clamped)
	}
	if _, ok := req.Extra["best_of"]; ok {
		t.Fatal("best_of was not stripped")
	}

	// Slow-lane fallback clamps max_tokens <= 2048.
	ft, _ := reg.Policy("tier_free", false, 0)
	slowReq := &models.ChatCompletionRequest{Model: "glm-5.3-flash"}
	slowClamped, err := ft.ClampChatRequest(true, slowReq, 1000)
	if err != nil || slowClamped.MaxTokens != 2048 || *slowReq.MaxTokens != 2048 {
		t.Fatalf("slow fallback clamp failed: res=%+v err=%v", slowClamped, err)
	}

	// Context > 128K rejected on context-capped tiers.
	for _, tc := range []struct {
		tier  BundleTier
		promo bool
	}{
		{"tier_free", false},
		{"tier_a", false},
		{"tier_b", true},
	} {
		pol, _ := reg.Policy(tc.tier, tc.promo, 0)
		if _, err := pol.ClampChatRequest(false, &models.ChatCompletionRequest{Model: "glm-5.3-flash"}, 128_001); !errors.Is(err, ErrBundleContextExceeded) {
			t.Errorf("tier=%s promo=%v: expected ErrBundleContextExceeded for 128001 tokens, got %v", tc.tier, tc.promo, err)
		}
	}

	// Audio, image, video, realtime, legacy completions/embeddings/rerank/count_tokens/v1beta rejected.
	for _, ep := range [][2]string{
		{"/v1/audio/speech", "speech"},
		{"/v1/audio/transcriptions", "transcription"},
		{"/v1/images/generations", "image"},
		{"/v1/videos", "video"},
		{"/v1/realtime", "realtime"},
		{"/v1/completions", "completion"},
		{"/v1/embeddings", "embedding"},
		{"/v1/rerank", "rerank"},
		{"/v1/messages/count_tokens", "anthropic_count_tokens"},
		{"/v1beta/models/gemini-3-pro:generateContent", "genai"},
	} {
		if err := CheckBundleEndpointAllowed(ep[0], ep[1]); !errors.Is(err, ErrBundleEndpointExcluded) {
			t.Errorf("endpoint %v should be excluded, got %v", ep, err)
		}
	}
	// Multi-harness allowed endpoints: Chat, Claude Code (/v1/messages), Codex CLI (/v1/responses).
	for _, ep := range [][2]string{
		{"/v1/chat/completions", "chat"},
		{"/v1/messages", "anthropic_messages"},
		{"/v1/responses", "responses"},
	} {
		if err := CheckBundleEndpointAllowed(ep[0], ep[1]); err != nil {
			t.Errorf("endpoint %v should be admitted for bundle funding, got %v", ep, err)
		}
	}
}

func TestBundleCatalog_SurfaceStaticKeyAndDatacenterGate(t *testing.T) {
	reg := testBundlePolicyRegistry()
	dcGate, err := NewDatacenterIPGate([]string{"198.51.100.0/24"}, []uint32{64512})
	if err != nil {
		t.Fatal(err)
	}

	ft, _ := reg.Policy("tier_free", false, 0)
	tbPromo, _ := reg.Policy("tier_b", true, 0)
	tbPaid, _ := reg.Policy("tier_b", false, 0)
	ta, _ := reg.Policy("tier_a", false, 0)

	// Raw static API keys blocked when AllowStaticAPIKey is false.
	if err := ft.CheckSurfaceAndKey(BundleCallerAuth{
		Tier:       "tier_free",
		AuthMethod: "static_api_key",
		ClientIP:   "73.162.10.5",
	}, dcGate); !errors.Is(err, ErrStaticKeyBlockedOnFreeTier) {
		t.Fatalf("expected static key blocked on tier_free, got %v", err)
	}
	if err := tbPromo.CheckSurfaceAndKey(BundleCallerAuth{
		Tier:       "tier_b",
		IsPromo:    true,
		AuthMethod: "static_api_key",
		ClientIP:   "73.162.10.5",
	}, dcGate); !errors.Is(err, ErrStaticKeyBlockedOnFreeTier) {
		t.Fatalf("expected static key blocked on promo tier_b, got %v", err)
	}

	// Paid tiers allow static API keys.
	if err := tbPaid.CheckSurfaceAndKey(BundleCallerAuth{
		Tier:       "tier_b",
		AuthMethod: "static_api_key",
		ClientIP:   "3.15.20.1",
	}, dcGate); err != nil {
		t.Fatalf("paid tier_b static key should be allowed: %v", err)
	}

	// Datacenter IP blocked on interactive non-static-key tier (including host:port & IPv4-mapped IPv6).
	for _, dcIP := range []string{"3.15.20.1", "3.15.20.1:54321", "::ffff:3.15.20.1", "[::ffff:3.15.20.1]:443"} {
		if err := tbPromo.CheckSurfaceAndKey(BundleCallerAuth{
			Tier:       "tier_b",
			IsPromo:    true,
			AuthMethod: "tui_jwt",
			Surface:    "omega_tui",
			ClientIP:   dcIP,
		}, dcGate); !errors.Is(err, ErrDatacenterIPBlocked) {
			t.Fatalf("expected AWS IP %q blocked on promo TUI, got %v", dcIP, err)
		}
	}

	// Datacenter IP bypassed ONLY for verified internal fe1 Console/Eval envelope!
	if err := tbPromo.CheckSurfaceAndKey(BundleCallerAuth{
		Tier:                   "tier_b",
		IsPromo:                true,
		AuthMethod:             "fe1_envelope",
		Surface:                "omega_eval",
		ClientIP:               "3.15.20.1",
		HasVerifiedFE1Envelope: true,
	}, dcGate); err != nil {
		t.Fatalf("verified fe1 envelope should bypass datacenter gate, got %v", err)
	}

	// Invalid billing_mode fails closed.
	badMode, set := keyscope.ParseBillingMode(map[string]string{keyscope.MetaBillingMode: "unlimited_wallet"})
	if !set || badMode.Valid() || badMode.AllowsWalletFallback() {
		t.Fatalf("invalid billing_mode did not fail closed: mode=%+v set=%v", badMode, set)
	}
	if err := ta.CheckSurfaceAndKey(BundleCallerAuth{
		Tier:           "tier_a",
		AuthMethod:     "static_api_key",
		BillingMode:    badMode,
		BillingModeSet: set,
	}, dcGate); !errors.Is(err, ErrInvalidBillingMode) {
		t.Fatalf("expected ErrInvalidBillingMode, got %v", err)
	}
}

func TestBundleCatalog_HoldAlignmentOffPeakAndTrancheResets(t *testing.T) {
	spec, _ := ClassifyBundleModel("glm-5.3")
	peak, err := EstimateBundleHold(spec, routerbilling.Caps{InputTokens: 10000, MaxTokens: 4000, N: 1}, false, false)
	if err != nil {
		t.Fatal(err)
	}
	offPeak, err := EstimateBundleHold(spec, routerbilling.Caps{InputTokens: 10000, MaxTokens: 4000, N: 1}, true, false)
	if err != nil {
		t.Fatal(err)
	}
	if offPeak.CampaignHoldMicros != peak.CampaignHoldMicros {
		t.Fatalf("campaign hold should stay unweighted: peak=%d offPeak=%d", peak.CampaignHoldMicros, offPeak.CampaignHoldMicros)
	}
	if offPeak.BundleHoldMicros != (peak.BundleHoldMicros+1)/2 {
		t.Fatalf("off-peak bundle hold = %d, want 0.5x of %d", offPeak.BundleHoldMicros, peak.BundleHoldMicros)
	}

	// Operator-configured promotional tranches (no hardcoded calendar promo dates):
	tranches := []BundlePromoTranche{
		{
			ID:    "promo-window-1",
			Start: time.Date(2028, 6, 1, 0, 0, 0, 0, time.UTC),
			End:   time.Date(2028, 6, 8, 0, 0, 0, 0, time.UTC),
		},
		{
			ID:    "promo-window-2",
			Start: time.Date(2028, 6, 8, 0, 0, 0, 0, time.UTC),
			End:   time.Date(2028, 6, 16, 0, 0, 0, 0, time.UTC),
		},
	}
	w1, r1 := BundleWeekWindowForSchedule(time.Date(2028, 6, 7, 23, 59, 0, 0, time.UTC), true, tranches)
	w2, r2 := BundleWeekWindowForSchedule(time.Date(2028, 6, 8, 0, 0, 0, 0, time.UTC), true, tranches)
	if w1 != "promo-window-1:promo" || !r1.Equal(time.Date(2028, 6, 8, 0, 0, 0, 0, time.UTC)) {
		t.Fatalf("tranche 1 = (%q, %s)", w1, r1.Format(time.RFC3339))
	}
	if w2 != "promo-window-2:promo" || !r2.Equal(time.Date(2028, 6, 16, 0, 0, 0, 0, time.UTC)) {
		t.Fatalf("tranche 2 = (%q, %s)", w2, r2.Format(time.RFC3339))
	}

	// Standard ISO Monday UTC week (Thursday 2028-06-22) -> week-2028-06-19:paid resetting Monday 2028-06-26 00:00Z,
	// and never collides with promo week on the exact same date.
	wp, rp := BundleWeekTrancheWindow(time.Date(2028, 6, 22, 15, 30, 0, 0, time.UTC), false)
	wPromoLate, _ := BundleWeekTrancheWindow(time.Date(2028, 6, 22, 15, 30, 0, 0, time.UTC), true)
	if wp != "week-2028-06-19:paid" || !rp.Equal(time.Date(2028, 6, 26, 0, 0, 0, 0, time.UTC)) {
		t.Fatalf("paid week = (%q, %s), want (week-2028-06-19:paid, 2028-06-26T00:00:00Z)", wp, rp.Format(time.RFC3339))
	}
	if wPromoLate != "week-2028-06-19:promo" || wPromoLate == wp {
		t.Fatalf("promo week key must be distinct from paid week key: promo=%q paid=%q", wPromoLate, wp)
	}
}

func TestBundleCatalog_VerifiedDec312026RateCardAndAntiAliasing(t *testing.T) {
	wantRates := []struct {
		raw        string
		canon      string
		prompt     string
		completion string
		cacheRead  string
		cacheWrite string
	}{
		{"claude-opus-5-5", "claude-opus-5.5", "0.00000400", "0.00002000", "0.00000040", "0.00000500"},
		{"claude-opus-5-6", "claude-opus-5.6", "0.00000400", "0.00002000", "0.00000040", "0.00000500"},
		{"claude-fable-5", "claude-fable-5", "0.00001000", "0.00005000", "0.00000100", "0.00001250"},
		{"claude-fable-5-1", "claude-fable-5-1", "0.00001000", "0.00005000", "0.00000100", "0.00001250"},
		{"claude-fable-5-2", "claude-fable-5-2", "0.00001000", "0.00005000", "0.00000100", "0.00001250"},
		{"gpt-6.3-astra", "gpt-6.3-astra", "0.00000800", "0.00004000", "0.00000080", "0.00000800"},
		{"gemini-3-pro", "gemini-3-pro", "0.00000200", "0.00001200", "0.00000020", "0.00000200"},
		{"grok-4.7", "grok-4.7", "0.00000200", "0.00000600", "0.00000050", "0.00000200"},
		{"grok-5", "grok-5", "0.00000300", "0.00001500", "0.00000030", "0.00000300"},
		{"kimi-k3.1-pro", "kimi-k3.1-pro", "0.00000200", "0.00001000", "0.00000020", "0.00000200"},
		{"glm-5.3", "glm-5.3", "0.00000140", "0.00000440", "0.00000026", "0.00000140"},
		{"glm-5.4", "glm-5.4", "0.00000140", "0.00000440", "0.00000026", "0.00000140"},
		{"glm-5.3-flash", "glm-5.3-flash", "0.00000015", "0.00000050", "0.00000003", "0.00000015"},
		{"deepseek-v4.1-flash", "deepseek-v4.1-flash", "0.00000015", "0.00000060", "0.000000003", "0.00000015"},
		{"zai-org/GLM-5.3", "glm-5.3", "0.00000140", "0.00000440", "0.00000026", "0.00000140"},
	}
	for _, tc := range wantRates {
		spec, ok := ClassifyBundleModel(tc.raw)
		if !ok || spec.CanonicalID != tc.canon {
			t.Fatalf("ClassifyBundleModel(%q) = (%+v, %v), want canon=%q", tc.raw, spec, ok, tc.canon)
		}
		if spec.PromptRateUSD != tc.prompt || spec.CompletionRateUSD != tc.completion ||
			spec.CacheReadRateUSD != tc.cacheRead || spec.CacheWriteRateUSD != tc.cacheWrite {
			t.Errorf("rate mismatch for %s: got prompt=%s comp=%s read=%s write=%s",
				tc.canon, spec.PromptRateUSD, spec.CompletionRateUSD, spec.CacheReadRateUSD, spec.CacheWriteRateUSD)
		}
	}

	// Anti-aliasing red-team: claude-fable-5.5 must NOT alias to Fable 5; grok-4 must NOT alias to grok-5; gemini-2.5-pro must NOT alias to gemini-3-pro!
	for _, bad := range []string{"claude-fable-5.5", "anthropic/claude-fable-5.5", "fable-5.x", "grok-4", "x-ai/grok-4", "gemini-2.5-pro", "google/gemini-2.5-pro"} {
		if spec, ok := ClassifyBundleModel(bad); ok || spec.Class != BundleClassExcluded {
			t.Fatalf("bad alias %q must fail closed, got spec=%+v ok=%v", bad, spec, ok)
		}
	}
}

func TestBundleCatalog_CacheWriteAndReasoningDimensionalAccounting(t *testing.T) {
	// Claude Opus 5.5 list rates: 4 USD/M input, 0.40 USD/M cache_read, 5.00 USD/M cache_write, 20 USD/M output & reasoning.
	opus, ok := ClassifyBundleModel("claude-opus-5-5")
	if !ok {
		t.Fatal("claude-opus-5-5 not classified")
	}
	// 1,000,000 total input = 300k uncached (1.20 USD) + 400k cache_read (0.16 USD) + 300k cache_write (1.50 USD) = 2.86 USD
	// 200,000 completion (inclusive of 120k reasoning) -> 80k visible (1.60 USD) + 120k reasoning (2.40 USD) = 4.00 USD
	// Total = 6.86 USD = 6,860,000 micros.
	rawPromptDet := json.RawMessage(`{"cached_tokens":400000,"cache_write_tokens":300000}`)
	rawCompDet := json.RawMessage(`{"reasoning_tokens":120000}`)
	u := &models.Usage{
		PromptTokens:            1_000_000,
		CompletionTokens:        200_000,
		TotalTokens:             1_200_000,
		PromptTokensDetails:     &rawPromptDet,
		CompletionTokensDetails: &rawCompDet,
	}
	norm := NormalizeBundleUsage(u)
	if !norm.HasUsage || norm.UncachedInput != 300_000 || norm.CachedInput != 400_000 || norm.CacheWriteInput != 300_000 ||
		norm.OutputTokens != 80_000 || norm.ReasoningTokens != 120_000 {
		t.Fatalf("unexpected normalized usage: %+v", norm)
	}
	bundleM, campM, walletM, err := ComputeBundleSettlementNormalized(opus, norm, false, false)
	if err != nil {
		t.Fatal(err)
	}
	if bundleM != 6_860_000 || campM != 6_860_000 || walletM != 6_860_000 {
		t.Fatalf("settlement = (%d, %d, %d), want 6860000 micros (6.86 USD)", bundleM, campM, walletM)
	}

	// Verify additive reasoning (when provider reports reasoning outside completion_tokens):
	// 100k visible + 200k reasoning = 300k * 20 USD/M = 6.00 USD (6,000,000 micros).
	uAdd := &models.Usage{
		PromptTokens:     0,
		CompletionTokens: 100_000,
		TotalTokens:      300_000,
		CompletionDetails: models.CompletionTokensDetails{
			ReasoningTokens: 200_000,
		},
	}
	normAdd := NormalizeBundleUsage(uAdd)
	bAdd, _, _, err := ComputeBundleSettlementNormalized(opus, normAdd, false, false)
	if err != nil || bAdd != 6_000_000 {
		t.Fatalf("additive reasoning settlement = (%d, %v), want 6000000 micros", bAdd, err)
	}
}

func TestBundleCatalog_SharedWeightedPoolUnitsAndPeriodKey(t *testing.T) {
	// 80 USD on Model A (out of 200 USD test allowance) = 40% = 400,000,000 units.
	u1, err := USDToSharedPoolUnits(80_000_000, 200_000_000)
	if err != nil || u1 != 400_000_000 {
		t.Fatalf("model A 40%% = (%d, %v), want 400000000", u1, err)
	}
	// 60 USD on Model B (out of 100 USD test allowance) = 60% = 600,000,000 units.
	u2, err := USDToSharedPoolUnits(60_000_000, 100_000_000)
	if err != nil || u2 != 600_000_000 {
		t.Fatalf("model B 60%% = (%d, %v), want 600000000", u2, err)
	}
	if u1+u2 != BundlePoolFullUnits {
		t.Fatalf("40%% + 60%% = %d, want %d (100%%)", u1+u2, BundlePoolFullUnits)
	}
	// Zero allowance fails closed.
	if _, err := USDToSharedPoolUnits(1000, 0); !errors.Is(err, ErrBundleHoldInvalid) {
		t.Fatalf("zero allowance must fail closed, got %v", err)
	}
	// Monthly period key separates promo vs paid epochs and resets across months.
	m1 := time.Date(2028, 3, 15, 12, 0, 0, 0, time.UTC)
	m2 := time.Date(2028, 4, 1, 0, 0, 1, 0, time.UTC)
	if got := BundlePeriodKey(m1, true); got != "2028-03:promo" {
		t.Fatalf("promo period = %q, want 2028-03:promo", got)
	}
	if got := BundlePeriodKey(m1, false); got != "2028-03:paid" {
		t.Fatalf("paid period = %q, want 2028-03:paid", got)
	}
	if got := BundlePeriodKey(m2, false); got != "2028-04:paid" {
		t.Fatalf("next-month paid period = %q, want 2028-04:paid", got)
	}
}

func TestBundleCatalog_ClampChatRequestEqualizesDualMaxTokenFields(t *testing.T) {
	reg := testBundlePolicyRegistry()
	pol, err := reg.Policy("tier_a", false, 0)
	if err != nil {
		t.Fatal(err)
	}
	mc := 512
	mt := 50000
	req := &models.ChatCompletionRequest{
		Model:               "glm-5.3",
		MaxCompletionTokens: &mc,
		MaxTokens:           &mt,
	}
	res, err := pol.ClampChatRequest(false, req, 100)
	if err != nil {
		t.Fatalf("ClampChatRequest failed: %v", err)
	}
	if res.MaxTokens != 512 || *req.MaxCompletionTokens != 512 || *req.MaxTokens != 512 {
		t.Fatalf("expected dual max-token fields equalized to 512, got res=%d mct=%d mt=%d",
			res.MaxTokens, *req.MaxCompletionTokens, *req.MaxTokens)
	}
}

func TestBundleCatalog_ExtendedPromoRetainsLastTrancheAndMonthBucket(t *testing.T) {
	t1Start := time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)
	t1End := time.Date(2030, 1, 16, 0, 0, 0, 0, time.UTC)
	t2Start := time.Date(2030, 1, 16, 0, 0, 0, 0, time.UTC)
	t2End := time.Date(2030, 1, 31, 0, 0, 0, 0, time.UTC)
	tranches := []BundlePromoTranche{
		{ID: "tranche-2", Start: t2Start, End: t2End},
		{ID: "tranche-1", Start: t1Start, End: t1End},
	}

	// Extended past final tranche end across a month boundary (into Feb 2030).
	extendedNow := time.Date(2030, 2, 5, 12, 0, 0, 0, time.UTC)
	extendedExp := time.Date(2030, 2, 20, 0, 0, 0, 0, time.UTC)

	wk, resetsAt := BundleWeekWindowForScheduleWithExpiry(extendedNow, true, tranches, extendedExp)
	if wk != "tranche-2:promo" || !resetsAt.Equal(extendedExp) {
		t.Fatalf("extended promo week window = (%q, %s), want (tranche-2:promo, %s)", wk, resetsAt, extendedExp)
	}
	wkDefault, resetsDefault := BundleWeekWindowForSchedule(extendedNow, true, tranches)
	if wkDefault != "tranche-2:promo" || !resetsDefault.Equal(t2End) {
		t.Fatalf("extended promo default window = (%q, %s), want (tranche-2:promo, %s)", wkDefault, resetsDefault, t2End)
	}
	period := BundlePeriodKeyForSchedule(extendedNow, true, tranches)
	if period != "2030-01:promo" {
		t.Fatalf("extended promo period key = %q, want 2030-01:promo", period)
	}

	// Paid epoch and in-window promo behave normally.
	if got := BundlePeriodKeyForSchedule(extendedNow, false, tranches); got != "2030-02:paid" {
		t.Fatalf("paid period key = %q, want 2030-02:paid", got)
	}
	inT1 := time.Date(2030, 1, 10, 0, 0, 0, 0, time.UTC)
	if got, gotEnd := BundleWeekWindowForScheduleWithExpiry(inT1, true, tranches, extendedExp); got != "tranche-1:promo" || !gotEnd.Equal(t1End) {
		t.Fatalf("in-tranche week window = (%q, %s), want (tranche-1:promo, %s)", got, gotEnd, t1End)
	}
	// Inside the final configured tranche, an extended seat expiry reports the extended reset timestamp.
	inFinal := time.Date(2030, 1, 20, 0, 0, 0, 0, time.UTC)
	if got, gotEnd := BundleWeekWindowForScheduleWithExpiry(inFinal, true, tranches, extendedExp); got != "tranche-2:promo" || !gotEnd.Equal(extendedExp) {
		t.Fatalf("in-final-tranche extended week window = (%q, %s), want (tranche-2:promo, %s)", got, gotEnd, extendedExp)
	}
}
