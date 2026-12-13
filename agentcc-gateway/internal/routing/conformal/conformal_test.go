package conformal

import (
	"math"
	"math/rand/v2"
	"sync"
	"testing"
)

func TestCalibrateFiniteSampleQuantileExact(t *testing.T) {
	// Invalid inputs.
	if _, err := Calibrate(nil, 0.05); err != ErrEmptyCalibration {
		t.Fatalf("expected ErrEmptyCalibration, got %v", err)
	}
	if _, err := Calibrate([]float64{0.1}, 0); err != ErrInvalidAlpha {
		t.Fatalf("expected ErrInvalidAlpha for alpha=0, got %v", err)
	}
	if _, err := Calibrate([]float64{0.1}, 1); err != ErrInvalidAlpha {
		t.Fatalf("expected ErrInvalidAlpha for alpha=1, got %v", err)
	}
	if _, err := Calibrate([]float64{0.1, math.NaN()}, 0.05); err != ErrInvalidScore {
		t.Fatalf("expected ErrInvalidScore for NaN, got %v", err)
	}

	// Exact order statistic: n = 19, alpha = 0.05 -> ceil(20 * 0.95) = 19 -> sorted[18].
	scores := make([]float64, 19)
	for i := range scores {
		scores[i] = float64(19-i) / 20.0 // unsorted input
	}
	cal, err := Calibrate(scores, 0.05)
	if err != nil {
		t.Fatalf("Calibrate failed: %v", err)
	}
	if got := cal.QHat(); math.Abs(got-0.95) > 1e-12 {
		t.Fatalf("expected q_hat=0.95 for n=19,alpha=0.05, got %v", got)
	}

	// Small n where ceil((n+1)*(1-alpha)) > n -> +Inf (conservative finite-sample guarantee).
	calSmall, err := Calibrate([]float64{0.2, 0.4, 0.6}, 0.05)
	if err != nil {
		t.Fatalf("Calibrate small n failed: %v", err)
	}
	if !math.IsInf(calSmall.QHat(), 1) {
		t.Fatalf("expected +Inf q_hat for n=3,alpha=0.05, got %v", calSmall.QHat())
	}
}

// TestSplitConformalDistributionFreeCoverage verifies the finite-sample
// Split Conformal Theorem P(S_test > q_hat) <= alpha across a heavy-tailed,
// skewed non-Gaussian distribution over 200 independent calibration/test splits.
func TestSplitConformalDistributionFreeCoverage(t *testing.T) {
	rng := rand.New(rand.NewPCG(42, 20261205))
	const (
		trials = 200
		nCal   = 500
		nTest  = 500
		alpha  = 0.05
	)

	sampleHeavyTail := func() float64 {
		// Mixture of exponential and bimodal beta-like distribution (strongly non-Gaussian).
		u := rng.Float64()
		if u < 0.7 {
			return rng.ExpFloat64() * 0.25
		}
		return 1.5 + rng.ExpFloat64()*0.8
	}

	totalMiscovered := 0
	totalEvaluated := 0
	for tr := 0; tr < trials; tr++ {
		calScores := make([]float64, nCal)
		for i := range calScores {
			calScores[i] = sampleHeavyTail()
		}
		cal, err := Calibrate(calScores, alpha)
		if err != nil {
			t.Fatalf("trial %d Calibrate: %v", tr, err)
		}
		qHat := cal.QHat()
		for i := 0; i < nTest; i++ {
			s := sampleHeavyTail()
			if s > qHat {
				totalMiscovered++
			}
			totalEvaluated++
		}
	}

	empMiscoverage := float64(totalMiscovered) / float64(totalEvaluated)
	t.Logf("Split Conformal Monte Carlo (%d trials x %d test): target alpha=%.4f, empirical miscoverage=%.5f",
		trials, nTest, alpha, empMiscoverage)

	// Theoretical expected miscoverage is <= alpha (actually floor(alpha*(n+1))/(n+1) = 25/501 = 0.0499).
	if empMiscoverage > alpha+0.002 {
		t.Fatalf("empirical miscoverage %.5f exceeded alpha=%.4f tolerance", empMiscoverage, alpha)
	}
}

func TestDecideTurnRouteKVAffinityGuard(t *testing.T) {
	cal, err := Calibrate([]float64{0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95}, 0.10)
	if err != nil {
		t.Fatalf("Calibrate: %v", err)
	}

	// Uncalibrated / nil calibrator -> fail-closed to frontier.
	if dec := DecideTurnRoute(TurnRouteRequest{NonConformityScore: 0.01, FrontierTurnCost: 0.10, FastTurnCost: 0.01}, nil); dec.Tier != TierFrontier || dec.Reason != ReasonFrontierUncalibrated {
		t.Fatalf("expected fail-closed frontier when uncalibrated, got %+v", dec)
	}

	// Low difficulty score (< q_hat), high gross saving, low KV rehydration penalty -> Fast tier.
	decFast := DecideTurnRoute(TurnRouteRequest{
		NonConformityScore:   0.15,
		FrontierTurnCost:     0.080,
		FastTurnCost:         0.010,
		KVRehydrationPenalty: 0.015,
	}, cal)
	if decFast.Tier != TierFast || decFast.Reason != ReasonFastConformalAndEconomical {
		t.Fatalf("expected TierFast, got %+v", decFast)
	}

	// Same trivial score (< q_hat), BUT KV rehydration penalty exceeds gross turn saving -> stay on Frontier!
	decKV := DecideTurnRoute(TurnRouteRequest{
		NonConformityScore:   0.15,
		FrontierTurnCost:     0.040,
		FastTurnCost:         0.010,
		KVRehydrationPenalty: 0.035, // 0.040 - 0.010 = 0.030 <= 0.035
	}, cal)
	if decKV.Tier != TierFrontier || decKV.Reason != ReasonFrontierKVAffinity {
		t.Fatalf("expected TierFrontier preserving KV affinity, got %+v", decKV)
	}

	// High difficulty score (>= q_hat) -> Frontier even if fast tier is much cheaper.
	decHard := DecideTurnRoute(TurnRouteRequest{
		NonConformityScore:   cal.QHat(),
		FrontierTurnCost:     0.120,
		FastTurnCost:         0.005,
		KVRehydrationPenalty: 0.001,
	}, cal)
	if decHard.Tier != TierFrontier || decHard.Reason != ReasonFrontierConformalRisk {
		t.Fatalf("expected TierFrontier due to conformal score, got %+v", decHard)
	}
}

// TestConformalCascade40TurnTrajectories evaluates Split-Conformal Risk Control
// + KV-Aware DecideTurnRoute across realistic 40-turn mixed coding trajectories,
// proving:
//   - alpha = 0.05 -> empirical miscoverage (quality drop on fast-routed turns) <= 0.05
//   - net cost savings >= 40% vs always-frontier (including KV rehydration penalties)
func TestConformalCascade40TurnTrajectories(t *testing.T) {
	rng := rand.New(rand.NewPCG(1205, 99103))

	// Dec-2026 realistic pricing tiers ($ per 1M tokens).
	// Frontier: e.g., Claude Opus / GPT-5 frontier reasoning tier.
	// Fast: e.g., Haiku / Flash / GPT-5-mini economical tier.
	frontierPrice := PricingTier{
		UncachedInputPerM: 5.00,
		CachedInputPerM:   0.50,
		OutputPerM:        25.00,
	}
	fastPrice := PricingTier{
		UncachedInputPerM: 0.30,
		CachedInputPerM:   0.03,
		OutputPerM:        1.20,
	}

	type simTurn struct {
		turnIdx      int
		promptTokens int
		cachedTokens int
		outputTokens int
		score        float64
		qualityDrop  bool
		evictProb    float64
	}

	// Generate realistic 40-turn mixed coding trajectories:
	// ~65% routine turns (grep/read/format/test-parse/status/small-edit, low non-conformity score,
	//      rare fast-tier drop ~2-4%),
	// ~35% complex reasoning/refactor/debug/architecture turns (higher non-conformity score,
	//      high fast-tier drop probability ~45-85%).
	genTrajectory := func() []simTurn {
		turns := make([]simTurn, 40)
		prefixTok := 16_000
		for step := 0; step < 40; step++ {
			delta := 1_000 + rng.IntN(1_500)
			cached := prefixTok
			if step == 0 {
				cached = 0 // cold initial turn
			}
			promptTok := prefixTok + delta

			isHard := step == 0 || step == 1 || step%3 == 0 // ~35% hard turns
			var score float64
			var dropProb float64
			var outTok int
			if !isHard {
				// Routine turn: score concentrated in [0.05, 0.42].
				score = 0.05 + rng.Float64()*0.37
				// Smooth monotonic failure probability: ~0.01 at score=0.05, ~0.06 at score=0.40.
				dropProb = 0.008 + 0.12*score*score
				outTok = 1_200 + rng.IntN(1_400)
			} else {
				// Hard reasoning/edit turn: score in [0.48, 0.98].
				score = 0.48 + rng.Float64()*0.50
				dropProb = 0.25 + 0.65*(score-0.45)
				if dropProb > 0.95 {
					dropProb = 0.95
				}
				outTok = 1_800 + rng.IntN(2_000)
			}

			// Eviction probability is low when turns run back-to-back within the 15m TTL
			// (mostly stays warm on frontier unless a burst of fast turns exceeds TTL).
			evictProb := 0.08
			if step%10 == 9 {
				// Simulate occasional long pause where frontier KV eviction penalty is high.
				evictProb = 0.75
			}

			turns[step] = simTurn{
				turnIdx:      step,
				promptTokens: promptTok,
				cachedTokens: cached,
				outputTokens: outTok,
				score:        score,
				qualityDrop:  rng.Float64() < dropProb,
				evictProb:    evictProb,
			}
			prefixTok = promptTok
		}
		return turns
	}

	const (
		calTrajectories  = 100 // 4,000 calibration turns
		evalTrajectories = 150 // 6,000 held-out evaluation turns
		targetAlpha      = 0.05
	)

	// 1. Collect held-out calibration samples and run Split-Conformal Risk Control.
	calSamples := make([]CalibrationSample, 0, calTrajectories*40)
	for i := 0; i < calTrajectories; i++ {
		for _, turn := range genTrajectory() {
			calSamples = append(calSamples, CalibrationSample{
				Score:          turn.score,
				QualityDropped: turn.qualityDrop,
			})
		}
	}

	cal, err := CalibrateRiskControl(calSamples, targetAlpha)
	if err != nil {
		t.Fatalf("CalibrateRiskControl: %v", err)
	}

	// 2. Evaluate on independent 150 x 40 = 6,000 turns.
	var (
		totalTurns        int
		fastRouted        int
		kvGuardHeld       int
		fastQualityDrops  int
		alwaysFrontierUSD float64
		cascadeNetUSD     float64
	)

	for i := 0; i < evalTrajectories; i++ {
		traj := genTrajectory()
		fastWarmTokens := 0
		for _, turn := range traj {
			totalTurns++
			frontierCost := EstimateTurnCost(frontierPrice, turn.promptTokens, turn.cachedTokens, turn.outputTokens)
			alwaysFrontierUSD += frontierCost

			// Fast tier benefits from its own warm prefix if previous fast turns warmed it.
			fastCached := fastWarmTokens
			if fastCached > turn.cachedTokens {
				fastCached = turn.cachedTokens
			}
			fastCost := EstimateTurnCost(fastPrice, turn.promptTokens, fastCached, turn.outputTokens)
			fastColdTokens := turn.promptTokens - fastCached

			kvPenalty := EstimateKVRehydrationPenalty(
				frontierPrice,
				fastPrice,
				turn.cachedTokens,
				fastColdTokens,
				turn.evictProb,
			)

			dec := DecideTurnRoute(TurnRouteRequest{
				NonConformityScore:   turn.score,
				FrontierTurnCost:     frontierCost,
				FastTurnCost:         fastCost,
				KVRehydrationPenalty: kvPenalty,
			}, cal)

			if dec.Tier == TierFast {
				fastRouted++
				fastWarmTokens = turn.promptTokens
				cascadeNetUSD += dec.ExpectedCost
				if turn.qualityDrop {
					fastQualityDrops++
				}
			} else {
				cascadeNetUSD += frontierCost
				if dec.Reason == ReasonFrontierKVAffinity {
					kvGuardHeld++
				}
			}
		}
	}

	empMiscoverage := float64(fastQualityDrops) / float64(totalTurns)
	netSavings := (alwaysFrontierUSD - cascadeNetUSD) / alwaysFrontierUSD
	fastPct := float64(fastRouted) / float64(totalTurns)

	t.Logf("Split-Conformal 40-Turn Cascade (%d eval turns, alpha=%.2f, q_hat=%.4f):",
		totalTurns, targetAlpha, cal.QHat())
	t.Logf("  Fast-Tier Routed     : %d / %d (%.2f%%) | KV-Guard Held on Frontier: %d",
		fastRouted, totalTurns, fastPct*100, kvGuardHeld)
	t.Logf("  Empirical Miscoverage: %d / %d = %.4f (bound <= %.2f)",
		fastQualityDrops, totalTurns, empMiscoverage, targetAlpha)
	t.Logf("  Always-Frontier Cost : $%.4f | Cascade Net Cost (incl KV penalty): $%.4f",
		alwaysFrontierUSD, cascadeNetUSD)
	t.Logf("  Net Cost Reduction   : %.2f%% (target >= 40.00%%)", netSavings*100)

	if empMiscoverage > targetAlpha {
		t.Fatalf("empirical miscoverage %.4f exceeded alpha=%.2f", empMiscoverage, targetAlpha)
	}
	if netSavings < 0.40 {
		t.Fatalf("net cost reduction %.2f%% < required 40.00%%", netSavings*100)
	}
	if kvGuardHeld == 0 {
		t.Fatalf("expected KV rehydration guard to preserve frontier affinity on at least one high-penalty turn")
	}
}

func TestScoreTurnDifficultyAndConcurrentCalibratorUpdate(t *testing.T) {
	easy := ScoreTurnDifficulty(TurnFeatures{PromptTokens: 4000, ToolCount: 1})
	hard := ScoreTurnDifficulty(TurnFeatures{
		PromptTokens:         90_000,
		ToolCount:            6,
		ReasoningKeywords:    3,
		PreviousTurnFailed:   true,
		MultiFileMutation:    true,
		RequiresVerification: true,
	})
	if !(easy < hard && easy >= 0 && hard <= 1) {
		t.Fatalf("expected 0 <= easy < hard <= 1, got easy=%v hard=%v", easy, hard)
	}

	cal, err := Calibrate([]float64{0.1, 0.2, 0.3, 0.4, 0.5}, 0.2)
	if err != nil {
		t.Fatalf("Calibrate: %v", err)
	}
	var wg sync.WaitGroup
	for g := 0; g < 16; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for i := 0; i < 200; i++ {
				if id == 0 && i%10 == 0 {
					next, _ := Calibrate([]float64{0.15, 0.25, 0.35, 0.45, 0.55}, 0.2)
					cal.Update(next)
				}
				_ = DecideTurnRoute(TurnRouteRequest{
					NonConformityScore:   0.25,
					FrontierTurnCost:     0.10,
					FastTurnCost:         0.01,
					KVRehydrationPenalty: 0.01,
				}, cal)
			}
		}(g)
	}
	wg.Wait()
}
