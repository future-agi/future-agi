package conformal

import (
	"math"
	"sync"
	"testing"
)

func TestP1_2_SmallWindowFailsClosedToFrontierAndRejectsInvalidInputs(t *testing.T) {
	// 1. Small calibration window: n=3, alpha=0.05 => ceil(4 * 0.95) = 4 > 3 => unbounded (+Inf).
	// Calibrator MUST NOT be Ready() and DecideTurnRoute MUST fail closed to TierFrontier!
	calSmall, err := Calibrate([]float64{0.1, 0.2, 0.3}, 0.05)
	if err != nil {
		t.Fatalf("Calibrate small n: %v", err)
	}
	if calSmall.Ready() {
		t.Fatalf("P1-2 regression: unbounded small-n calibrator reported Ready()=true (qHat=%v)", calSmall.QHat())
	}
	dec := DecideTurnRoute(TurnRouteRequest{
		NonConformityScore:   0.99, // Frontier-hard turn!
		FrontierTurnCost:     0.20,
		FastTurnCost:         0.01,
		KVRehydrationPenalty: 0.001,
	}, calSmall)
	if dec.Tier != TierFrontier || dec.Reason != ReasonFrontierUncalibrated {
		t.Fatalf("P1-2 fail-open exploit: small-n calibrator routed hard turn to %s (%s), want TierFrontier/ReasonFrontierUncalibrated",
			dec.Tier, dec.Reason)
	}

	// 2. Reject NaN / ±Inf / out-of-range alpha in both Calibrate and CalibrateRiskControl.
	for _, badAlpha := range []float64{math.NaN(), math.Inf(1), math.Inf(-1), -0.1, 0, 1, 1.5} {
		if _, err := Calibrate([]float64{0.1, 0.2}, badAlpha); err != ErrInvalidAlpha {
			t.Fatalf("Calibrate(alpha=%v) = %v, want ErrInvalidAlpha", badAlpha, err)
		}
		if _, err := CalibrateRiskControl([]CalibrationSample{{Score: 0.1}}, badAlpha); err != ErrInvalidAlpha {
			t.Fatalf("CalibrateRiskControl(alpha=%v) = %v, want ErrInvalidAlpha", badAlpha, err)
		}
	}

	// 3. Reject NaN / ±Inf / negative economic inputs in DecideTurnRoute (fail closed to TierFrontier).
	calValid, err := Calibrate([]float64{0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95}, 0.10)
	if err != nil || !calValid.Ready() {
		t.Fatalf("valid calibrator failed: err=%v ready=%v", err, calValid.Ready())
	}
	badReqs := []TurnRouteRequest{
		{NonConformityScore: math.NaN(), FrontierTurnCost: 0.10, FastTurnCost: 0.01, KVRehydrationPenalty: 0.001},
		{NonConformityScore: math.Inf(-1), FrontierTurnCost: 0.10, FastTurnCost: 0.01, KVRehydrationPenalty: 0.001},
		{NonConformityScore: 0.05, FrontierTurnCost: math.Inf(1), FastTurnCost: 0.01, KVRehydrationPenalty: 0.001},
		{NonConformityScore: 0.05, FrontierTurnCost: 0.10, FastTurnCost: math.NaN(), KVRehydrationPenalty: 0.001},
		{NonConformityScore: 0.05, FrontierTurnCost: 0.10, FastTurnCost: 0.01, KVRehydrationPenalty: -0.50}, // negative penalty spoof!
		{NonConformityScore: 0.05, FrontierTurnCost: 0.10, FastTurnCost: -0.05, KVRehydrationPenalty: 0.01},
		{NonConformityScore: 0.05, FrontierTurnCost: -0.10, FastTurnCost: 0.01, KVRehydrationPenalty: 0.001},
	}
	for i, req := range badReqs {
		d := DecideTurnRoute(req, calValid)
		if d.Tier != TierFrontier || d.Reason != ReasonFrontierInvalidScore {
			t.Fatalf("P1-2 invalid economic input #%d routed to %s (%s), want TierFrontier/ReasonFrontierInvalidScore",
				i, d.Tier, d.Reason)
		}
	}

	// 4. EstimateKVRehydrationPenalty with NaN eviction prob must NOT return NaN.
	fp := PricingTier{UncachedInputPerM: 5.0, CachedInputPerM: 0.5, OutputPerM: 25.0}
	sp := PricingTier{UncachedInputPerM: 0.3, CachedInputPerM: 0.03, OutputPerM: 1.2}
	pen := EstimateKVRehydrationPenalty(fp, sp, 10_000, 10_000, math.NaN())
	if math.IsNaN(pen) || pen <= 0 {
		t.Fatalf("P1-2 regression: EstimateKVRehydrationPenalty(NaN) = %v, want finite positive fail-safe penalty", pen)
	}

	// 5. P2-5: CalibrateRiskControl with MaxFloat64 score must not produce +Inf qHat.
	maxSamples := make([]CalibrationSample, 25)
	for i := range maxSamples {
		maxSamples[i] = CalibrationSample{Score: math.MaxFloat64, QualityDropped: false}
	}
	calMax, err := CalibrateRiskControl(maxSamples, 0.10)
	if err != nil {
		t.Fatalf("CalibrateRiskControl(MaxFloat64): %v", err)
	}
	if math.IsInf(calMax.QHat(), 0) {
		t.Fatalf("P2-5 regression: CalibrateRiskControl produced infinite qHat=%v", calMax.QHat())
	}
}

func TestWave3_P1_1_AtomicSnapshotPreventsConcurrentUnboundedFailOpen(t *testing.T) {
	calValid, err := Calibrate([]float64{0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95}, 0.10)
	if err != nil || !calValid.Ready() {
		t.Fatalf("valid calibrator failed: err=%v", err)
	}
	calUnbounded, err := Calibrate([]float64{0.1, 0.2, 0.3}, 0.05) // qHat = +Inf, unbounded = true
	if err != nil || calUnbounded.Ready() {
		t.Fatalf("expected unbounded calibrator, err=%v ready=%v", err, calUnbounded.Ready())
	}

	cal := &Calibrator{}
	cal.Update(calValid)

	hardReq := TurnRouteRequest{
		NonConformityScore:   0.999, // strictly above calValid.QHat() (0.95), would fail open if qHat=+Inf leaks!
		FrontierTurnCost:     0.20,
		FastTurnCost:         0.01,
		KVRehydrationPenalty: 0.001,
	}

	stop := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			select {
			case <-stop:
				return
			default:
				cal.Update(calUnbounded)
				cal.Update(calValid)
			}
		}
	}()

	for i := 0; i < 20000; i++ {
		dec := DecideTurnRoute(hardReq, cal)
		if dec.Tier != TierFrontier {
			close(stop)
			wg.Wait()
			t.Fatalf("Wave-3 P1-1 TOCTOU fail-open at iter %d: routed hard turn to %s (qHat=%v, reason=%s)",
				i, dec.Tier, dec.QHat, dec.Reason)
		}
	}
	close(stop)
	wg.Wait()
}
