// Package conformal implements Split-Conformal Per-Turn Difficulty Cascade
// routing with KV-cache rehydration awareness.
//
// Mathematical foundation:
//   - Standard Split Conformal Prediction (Vovk et al.): given n exchangeable
//     calibration non-conformity scores s_1..s_n and target miscoverage risk
//     alpha in (0, 1), the finite-sample quantile
//         q_hat = s_{(ceil((n+1)*(1-alpha)))}
//     guarantees P(S_test > q_hat) <= alpha distribution-free.
//   - Conformal Risk Control (Angelopoulos et al.): given n exchangeable
//     calibration turns (score_i, qualityDrop_i), choosing the maximal threshold
//     q_hat such that
//         (sum_i 1[score_i < q_hat && qualityDrop_i] + 1) / (n + 1) <= alpha
//     guarantees finite-sample E[1[routed_fast && quality_drop]] <= alpha
//     without parametric assumptions.
//
// KV-Aware Joint Routing:
//   Even when a turn's non-conformity score is below q_hat, DecideTurnRoute
//   routes to the fast tier ONLY if
//       (frontierTurnCost - fastTurnCost) > kvRehydrationPenalty
//   preserving warm frontier KV-cache affinity whenever switching tiers would
//   destroy more prefix-cache value than the fast tier saves.
package conformal

import (
	"errors"
	"math"
	"slices"
	"sync"
)

var (
	// ErrInvalidAlpha is returned when riskAlpha is outside (0, 1).
	ErrInvalidAlpha = errors.New("conformal: riskAlpha must be strictly in (0, 1)")
	// ErrEmptyCalibration is returned when no calibration samples are provided.
	ErrEmptyCalibration = errors.New("conformal: calibration set must be non-empty")
	// ErrInvalidScore is returned when a calibration score is NaN or Inf.
	ErrInvalidScore = errors.New("conformal: calibration score must be finite")
)

// RouteTier selects which model tier serves a turn.
type RouteTier string

const (
	TierFrontier RouteTier = "frontier"
	TierFast     RouteTier = "fast"
)

// DecisionReason explains why DecideTurnRoute selected a tier.
type DecisionReason string

const (
	ReasonFastConformalAndEconomical DecisionReason = "fast_conformal_and_economical"
	ReasonFrontierUncalibrated       DecisionReason = "frontier_uncalibrated"
	ReasonFrontierInvalidScore       DecisionReason = "frontier_invalid_score"
	ReasonFrontierConformalRisk      DecisionReason = "frontier_conformal_score_above_qhat"
	ReasonFrontierKVAffinity         DecisionReason = "frontier_kv_rehydration_exceeds_savings"
)

// CalibrationSample pairs a turn's difficulty/non-conformity score with the
// empirical binary outcome of whether routing that turn to the fast tier
// caused a quality drop relative to the frontier tier.
type CalibrationSample struct {
	Score          float64
	QualityDropped bool
}

// Calibrator holds an immutable, concurrency-safe Split Conformal threshold.
type Calibrator struct {
	mu               sync.RWMutex
	qHat             float64
	riskAlpha        float64
	calibrationCount int
	empiricalRisk    float64
	unbounded        bool
}

// QHat returns the calibrated finite-sample quantile threshold q_hat.
func (c *Calibrator) QHat() float64 {
	if c == nil {
		return math.NaN()
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.qHat
}

// RiskAlpha returns the configured miscoverage risk bound alpha.
func (c *Calibrator) RiskAlpha() float64 {
	if c == nil {
		return 0
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.riskAlpha
}

// SampleCount returns the number of calibration points used.
func (c *Calibrator) SampleCount() int {
	if c == nil {
		return 0
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.calibrationCount
}

// EmpiricalRisk returns the empirical miscoverage/drop rate on the calibration set.
func (c *Calibrator) EmpiricalRisk() float64 {
	if c == nil {
		return 1.0
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.empiricalRisk
}

// Ready reports whether the calibrator holds a valid finite threshold.
// Unbounded (+Inf) or negative-infinity (-Inf) thresholds from undersized
// calibration windows return false so DecideTurnRoute fails closed to TierFrontier.
func (c *Calibrator) Ready() bool {
	_, ready := c.Snapshot()
	return ready
}

// Snapshot atomically reads the threshold and readiness under a single read lock,
// eliminating TOCTOU races between Ready() and QHat() during concurrent Update() calls.
func (c *Calibrator) Snapshot() (float64, bool) {
	if c == nil {
		return math.NaN(), false
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	ready := c.calibrationCount > 0 && !c.unbounded && !math.IsNaN(c.qHat) && !math.IsInf(c.qHat, 0)
	return c.qHat, ready
}

// Calibrate computes the exact finite-sample Split Conformal quantile
// threshold q_hat_{1-alpha} from calibration non-conformity scores:
//
//	k = ceil((n + 1) * (1 - alpha))   (1-indexed order statistic)
//
// For any exchangeable test score S_test, this guarantees:
//
//	P(S_test <= q_hat) >= 1 - alpha   <=>   P(S_test > q_hat) <= alpha.
//
// When ceil((n+1)*(1-alpha)) > n (too few samples for the requested alpha),
// q_hat is set to +Inf (unbounded) so finite-sample coverage still holds.
func Calibrate(scores []float64, riskAlpha float64) (*Calibrator, error) {
	if math.IsNaN(riskAlpha) || math.IsInf(riskAlpha, 0) || riskAlpha <= 0 || riskAlpha >= 1 {
		return nil, ErrInvalidAlpha
	}
	n := len(scores)
	if n == 0 {
		return nil, ErrEmptyCalibration
	}
	sorted := make([]float64, n)
	for i, s := range scores {
		if math.IsNaN(s) || math.IsInf(s, 0) {
			return nil, ErrInvalidScore
		}
		sorted[i] = s
	}
	slices.Sort(sorted)

	// Exact finite-sample order statistic rank k = ceil((n + 1) * (1 - alpha)).
	k := int(math.Ceil(float64(n+1) * (1.0 - riskAlpha)))
	if k < 1 {
		k = 1
	}
	if k > n {
		return &Calibrator{
			qHat:             math.Inf(1),
			riskAlpha:        riskAlpha,
			calibrationCount: n,
			empiricalRisk:    0,
			unbounded:        true,
		}, nil
	}

	qHat := sorted[k-1]
	exceed := 0
	for _, s := range sorted {
		if s > qHat {
			exceed++
		}
	}
	return &Calibrator{
		qHat:             qHat,
		riskAlpha:        riskAlpha,
		calibrationCount: n,
		empiricalRisk:    float64(exceed) / float64(n),
		unbounded:        false,
	}, nil
}

// CalibrateRiskControl computes the exact finite-sample Conformal Risk Control
// threshold q_hat for selective fast-tier routing from labeled calibration
// samples (Score, QualityDropped).
//
// Routing a turn to the fast tier when Score < q_hat incurs bounded monotone
// loss L_i(lambda) = 1[Score_i < lambda && QualityDropped_i] in {0, 1}.
// Choosing the largest threshold lambda satisfying
//
//	(sum_{i=1}^n L_i(lambda) + 1) / (n + 1) <= riskAlpha
//
// mathematically guarantees for any exchangeable test distribution:
//
//	P(routed_fast && quality_drop) <= riskAlpha.
//
// When n < ceil(1/riskAlpha) - 1 (impossible to guarantee riskAlpha even with 0
// calibration drops), q_hat is set to -Inf (fail-closed to frontier tier).
func CalibrateRiskControl(samples []CalibrationSample, riskAlpha float64) (*Calibrator, error) {
	if math.IsNaN(riskAlpha) || math.IsInf(riskAlpha, 0) || riskAlpha <= 0 || riskAlpha >= 1 {
		return nil, ErrInvalidAlpha
	}
	n := len(samples)
	if n == 0 {
		return nil, ErrEmptyCalibration
	}

	sorted := make([]CalibrationSample, n)
	for i, s := range samples {
		if math.IsNaN(s.Score) || math.IsInf(s.Score, 0) {
			return nil, ErrInvalidScore
		}
		sorted[i] = s
	}
	// Sort ascending by score; on equal scores put QualityDropped=true first so
	// strict `< lambda` never under-counts tied failure points.
	slices.SortFunc(sorted, func(a, b CalibrationSample) int {
		if a.Score < b.Score {
			return -1
		}
		if a.Score > b.Score {
			return 1
		}
		if a.QualityDropped && !b.QualityDropped {
			return -1
		}
		if !a.QualityDropped && b.QualityDropped {
			return 1
		}
		return 0
	})

	// Maximum number of calibration quality drops allowed under
	// (drops + 1) / (n + 1) <= riskAlpha  <=>  drops <= floor(riskAlpha*(n+1) - 1).
	maxAllowedFloat := math.Floor(riskAlpha*float64(n+1) - 1.0)
	if maxAllowedFloat < 0 {
		// Fail-closed: sample size too small to certify riskAlpha.
		return &Calibrator{
			qHat:             math.Inf(-1),
			riskAlpha:        riskAlpha,
			calibrationCount: n,
			empiricalRisk:    0,
			unbounded:        true,
		}, nil
	}
	maxAllowedDrops := int(maxAllowedFloat)

	// Walk ascending score groups; as lambda increases to a distinct score s,
	// every sample with Score < s is routed to fast tier. Find the largest
	// candidate threshold s whose cumulative drops strictly below s is <= maxAllowedDrops.
	cumDrops := 0
	qHat := sorted[0].Score
	bestDrops := 0

	i := 0
	for i < n {
		score := sorted[i].Score
		// If threshold lambda == score, strict `< score` includes all previous groups (cumDrops).
		if cumDrops <= maxAllowedDrops {
			qHat = score
			bestDrops = cumDrops
		} else {
			break
		}
		// Consume all samples tied at `score`.
		for i < n && sorted[i].Score == score {
			if sorted[i].QualityDropped {
				cumDrops++
			}
			i++
		}
	}
	// If even routing every calibration point keeps drops <= maxAllowedDrops,
	// allow up to the next representable finite float above max calibration score.
	if cumDrops <= maxAllowedDrops {
		next := math.Nextafter(sorted[n-1].Score, math.Inf(1))
		if !math.IsInf(next, 0) {
			qHat = next
		} else {
			qHat = sorted[n-1].Score
		}
		bestDrops = cumDrops
	}

	return &Calibrator{
		qHat:             qHat,
		riskAlpha:        riskAlpha,
		calibrationCount: n,
		empiricalRisk:    float64(bestDrops) / float64(n),
	}, nil
}

// Update atomically swaps the calibrator threshold from a newly calibrated snapshot.
func (c *Calibrator) Update(next *Calibrator) {
	if c == nil || next == nil {
		return
	}
	next.mu.RLock()
	q, a, n, r, u := next.qHat, next.riskAlpha, next.calibrationCount, next.empiricalRisk, next.unbounded
	next.mu.RUnlock()

	c.mu.Lock()
	c.qHat = q
	c.riskAlpha = a
	c.calibrationCount = n
	c.empiricalRisk = r
	c.unbounded = u
	c.mu.Unlock()
}

// TurnRouteRequest captures the economic, KV-cache, and conformal risk inputs
// for a single agent turn.
type TurnRouteRequest struct {
	// NonConformityScore is the turn's difficulty / non-conformity score.
	// Lower scores indicate routine turns; higher scores indicate frontier-hard turns.
	NonConformityScore float64
	// FrontierTurnCost is the expected dollar cost of executing this turn on the frontier tier.
	FrontierTurnCost float64
	// FastTurnCost is the expected dollar cost of executing this turn on the fast tier.
	FastTurnCost float64
	// KVRehydrationPenalty is the expected KV-cache rehydration / prefix-miss cost
	// incurred if this turn switches away from a warm frontier prefix replica.
	KVRehydrationPenalty float64
}

// TurnRouteDecision is the output of DecideTurnRoute.
type TurnRouteDecision struct {
	Tier                 RouteTier
	Reason               DecisionReason
	NonConformityScore   float64
	QHat                 float64
	GrossTurnSavings     float64
	KVRehydrationPenalty float64
	NetExpectedSavings   float64
	ExpectedCost         float64
}

// DecideTurnRoute executes KV-Aware Joint Dynamic Routing:
//
// A turn is routed to TierFast ONLY when:
//  1. cal is calibrated and non-nil,
//  2. NonConformityScore is finite and strictly less than cal.QHat(), AND
//  3. (FrontierTurnCost - FastTurnCost) > KVRehydrationPenalty.
//
// Otherwise the turn stays on TierFrontier, guaranteeing both the conformal
// quality-preservation bound and warm KV-prefix economic optimality.
func DecideTurnRoute(req TurnRouteRequest, cal *Calibrator) TurnRouteDecision {
	gross := req.FrontierTurnCost - req.FastTurnCost
	net := gross - req.KVRehydrationPenalty

	dec := TurnRouteDecision{
		Tier:                 TierFrontier,
		NonConformityScore:   req.NonConformityScore,
		GrossTurnSavings:     gross,
		KVRehydrationPenalty: req.KVRehydrationPenalty,
		NetExpectedSavings:   net,
		ExpectedCost:         req.FrontierTurnCost,
	}

	qHat, ready := cal.Snapshot()
	if !ready || math.IsNaN(qHat) || math.IsInf(qHat, 0) {
		dec.Reason = ReasonFrontierUncalibrated
		return dec
	}
	dec.QHat = qHat

	if math.IsNaN(req.NonConformityScore) || math.IsInf(req.NonConformityScore, 0) ||
		math.IsNaN(req.FrontierTurnCost) || math.IsInf(req.FrontierTurnCost, 0) || req.FrontierTurnCost < 0 ||
		math.IsNaN(req.FastTurnCost) || math.IsInf(req.FastTurnCost, 0) || req.FastTurnCost < 0 ||
		math.IsNaN(req.KVRehydrationPenalty) || math.IsInf(req.KVRehydrationPenalty, 0) || req.KVRehydrationPenalty < 0 {
		dec.Reason = ReasonFrontierInvalidScore
		return dec
	}

	// Gate 1: Split-Conformal safety bound.
	if !(req.NonConformityScore < qHat) {
		dec.Reason = ReasonFrontierConformalRisk
		return dec
	}

	// Gate 2: KV-Aware economic optimality.
	if !(gross > req.KVRehydrationPenalty) {
		dec.Reason = ReasonFrontierKVAffinity
		return dec
	}

	dec.Tier = TierFast
	dec.Reason = ReasonFastConformalAndEconomical
	dec.ExpectedCost = req.FastTurnCost + req.KVRehydrationPenalty
	return dec
}

// PricingTier models per-1M-token inference prices in USD.
type PricingTier struct {
	UncachedInputPerM float64
	CachedInputPerM   float64
	OutputPerM        float64
}

// EstimateTurnCost computes the USD cost of a turn given total prompt tokens,
// warm cached prefix tokens on that tier, and expected completion tokens.
func EstimateTurnCost(p PricingTier, promptTokens, cachedPromptTokens, outputTokens int) float64 {
	if promptTokens < 0 {
		promptTokens = 0
	}
	if cachedPromptTokens < 0 {
		cachedPromptTokens = 0
	}
	if cachedPromptTokens > promptTokens {
		cachedPromptTokens = promptTokens
	}
	if outputTokens < 0 {
		outputTokens = 0
	}
	uncached := promptTokens - cachedPromptTokens
	return (float64(uncached)*p.UncachedInputPerM +
		float64(cachedPromptTokens)*p.CachedInputPerM +
		float64(outputTokens)*p.OutputPerM) / 1_000_000.0
}

// EstimateKVRehydrationPenalty estimates the expected KV-cache rehydration
// penalty (in USD) of switching from a warm frontier replica to a fast replica:
//   - fastColdPrefillTokens: prefix tokens that must be prefilled cold on the fast tier
//   - frontierWarmTokens: warm prefix tokens currently held on the frontier replica
//   - frontierEvictionProb: probability [0, 1] that leaving the frontier replica causes
//     TTL/LRU eviction before the next frontier turn, forcing cold re-prefill.
func EstimateKVRehydrationPenalty(
	frontier, fast PricingTier,
	frontierWarmTokens int,
	fastColdPrefillTokens int,
	frontierEvictionProb float64,
) float64 {
	if math.IsNaN(frontierEvictionProb) || math.IsInf(frontierEvictionProb, 1) || frontierEvictionProb > 1 {
		frontierEvictionProb = 1
	} else if math.IsInf(frontierEvictionProb, -1) || frontierEvictionProb < 0 {
		frontierEvictionProb = 0
	}
	if frontierWarmTokens < 0 {
		frontierWarmTokens = 0
	}
	if fastColdPrefillTokens < 0 {
		fastColdPrefillTokens = 0
	}
	if math.IsNaN(frontier.UncachedInputPerM) || math.IsInf(frontier.UncachedInputPerM, 0) ||
		math.IsNaN(frontier.CachedInputPerM) || math.IsInf(frontier.CachedInputPerM, 0) ||
		math.IsNaN(fast.UncachedInputPerM) || math.IsInf(fast.UncachedInputPerM, 0) ||
		math.IsNaN(fast.CachedInputPerM) || math.IsInf(fast.CachedInputPerM, 0) {
		return math.Inf(1)
	}
	frontierMissDelta := frontier.UncachedInputPerM - frontier.CachedInputPerM
	if frontierMissDelta < 0 {
		frontierMissDelta = 0
	}
	fastMissDelta := fast.UncachedInputPerM - fast.CachedInputPerM
	if fastMissDelta < 0 {
		fastMissDelta = 0
	}
	expectedFrontierRehydrate := frontierEvictionProb * float64(frontierWarmTokens) * frontierMissDelta / 1_000_000.0
	fastRehydrate := float64(fastColdPrefillTokens) * fastMissDelta / 1_000_000.0
	return expectedFrontierRehydrate + fastRehydrate
}

// TurnFeatures captures live observable turn features for deterministic
// non-conformity difficulty scoring.
type TurnFeatures struct {
	PromptTokens         int
	ToolCount            int
	ReasoningKeywords    int
	PreviousTurnFailed   bool
	MultiFileMutation    bool
	RequiresVerification bool
	TurnIndex            int
}

// ScoreTurnDifficulty computes a bounded [0, 1] non-conformity difficulty score
// from observable turn features without external model calls.
func ScoreTurnDifficulty(f TurnFeatures) float64 {
	score := 0.08
	if f.PromptTokens > 0 {
		// Saturating log-like contribution up to +0.20 for very large prompts.
		ratio := float64(f.PromptTokens) / 120_000.0
		if ratio > 1.0 {
			ratio = 1.0
		}
		score += 0.20 * ratio
	}
	if f.ToolCount > 0 {
		t := float64(f.ToolCount) / 8.0
		if t > 1.0 {
			t = 1.0
		}
		score += 0.15 * t
	}
	if f.ReasoningKeywords > 0 {
		r := float64(f.ReasoningKeywords) / 4.0
		if r > 1.0 {
			r = 1.0
		}
		score += 0.22 * r
	}
	if f.PreviousTurnFailed {
		score += 0.25
	}
	if f.MultiFileMutation {
		score += 0.22
	}
	if f.RequiresVerification {
		score += 0.12
	}
	if score > 1.0 {
		return 1.0
	}
	if score < 0.0 {
		return 0.0
	}
	return score
}
