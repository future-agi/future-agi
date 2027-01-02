package routing

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// OSSFailoverStatusCodes are the HTTP status codes that trigger failover across
// the ZDR OSS pool (explicitly including 404 for upstream model-ID drift).
var OSSFailoverStatusCodes = []int{404, 429, 500, 502, 503, 504}

// OSSRoutingModeState is the shared fleet-wide routing mode persisted in Redis
// so POST /-/oss-routing/mode flips every gateway replica together.
type OSSRoutingModeState struct {
	Mode          OSSRoutingMode `json:"mode"`
	Generation    uint64         `json:"generation"`
	LastFlippedAt time.Time      `json:"last_flipped_at"`
	LastReason    string         `json:"last_reason,omitempty"`
}

// OSSRoutingModeStore persists OSSRoutingModeState in a shared store (Redis)
// so mode flips propagate across all gateway replicas immediately.
type OSSRoutingModeStore interface {
	GetMode(ctx context.Context) (OSSRoutingModeState, bool, error)
	SetMode(ctx context.Context, state OSSRoutingModeState) error
}

// OSSRoutingMode selects how OSS bundle traffic is routed across dedicated
// self-hosted GPUs (SGLang) and ZDR serverless wholesale providers.
type OSSRoutingMode string

const (
	// OSSRoutingModeServerless is the default launch mode: 100% of OSS traffic
	// uses ZDR serverless wholesale providers (Parasail, Nebius, Fireworks,
	// Together, DeepInfra) with zero dedicated GPU traffic.
	OSSRoutingModeServerless OSSRoutingMode = "serverless"

	// OSSRoutingModeHybrid routes OSS traffic to priority-1 dedicated SGLang
	// clusters up to their MaxConcurrent / saturation cap, automatically spills
	// peak traffic and faults over to priority-2 ZDR serverless pools, and fills
	// spare dedicated capacity with off-peak / nighttime eval-flex batches.
	OSSRoutingModeHybrid OSSRoutingMode = "hybrid"

	// OSSRoutingModeDedicatedPrimary routes strictly to dedicated SGLang
	// targets first (up to full MaxConcurrent), failing over to ZDR serverless
	// only on saturation, open circuit, or target outage.
	OSSRoutingModeDedicatedPrimary OSSRoutingMode = "dedicated_primary"
)

// Run-rate flip thresholds are supplied exclusively by operator configuration
// (0 means unconfigured -> readiness stays false and mode remains serverless).

var (
	// ErrInvalidOSSRoutingMode is returned when an unknown routing mode is requested.
	ErrInvalidOSSRoutingMode = errors.New("routing: invalid OSS routing mode")
	// ErrOSSPoolUnavailable is returned when all ZDR OSS targets are unavailable
	// and the request must fail closed (HTTP 503) rather than hitting proprietary models.
	ErrOSSPoolUnavailable = errors.New("routing: OSS ZDR target pool unavailable")
	// ErrOSSProprietaryFailoverBlocked is returned when an OSS-bundle or
	// free-taste request attempts to route or fail over to a proprietary provider/model.
	ErrOSSProprietaryFailoverBlocked = errors.New("routing: OSS-funded request cannot fail over to proprietary provider")
)

// OrderedStrategy selects the first remaining target in deterministic slice
// order so hybrid dedicated-first and ZDR serverless failover chains execute
// strictly in the order computed by OSSRoutingController.SelectTargets.
type OrderedStrategy struct{}

func (s *OrderedStrategy) Name() string { return "oss-ordered" }

func (s *OrderedStrategy) Select(targets []RoutingTarget, _ *LatencyTracker) (int, error) {
	if len(targets) == 0 {
		return 0, ErrOSSPoolUnavailable
	}
	return 0, nil
}

// ValidOSSRoutingMode reports whether mode is one of the supported OSS routing modes.
func ValidOSSRoutingMode(mode OSSRoutingMode) bool {
	switch mode {
	case OSSRoutingModeServerless, OSSRoutingModeHybrid, OSSRoutingModeDedicatedPrimary:
		return true
	default:
		return false
	}
}

// OSSTarget describes one dedicated or serverless OSS backend target.
type OSSTarget struct {
	ProviderID      string  `json:"provider_id"`
	ProviderType    string  `json:"provider_type,omitempty"`
	ModelOverride   string  `json:"model_override,omitempty"`
	Dedicated       bool    `json:"dedicated"`
	ZDRVerified     bool    `json:"zdr_verified"`
	Priority        int     `json:"priority"`
	Weight          int     `json:"weight"`
	MaxConcurrent   int     `json:"max_concurrent,omitempty"`
	SaturationRatio float64 `json:"saturation_ratio,omitempty"` // (0,1], default 1.0
	EvalBatchFill   bool    `json:"eval_batch_fill,omitempty"`
}

func (t OSSTarget) effectiveSaturationCap() int {
	if t.MaxConcurrent <= 0 {
		return 0
	}
	ratio := t.SaturationRatio
	if ratio <= 0 || ratio > 1 {
		ratio = 1.0
	}
	capVal := int(math.Floor(float64(t.MaxConcurrent) * ratio))
	if capVal < 1 {
		capVal = 1
	}
	return capVal
}

// OSSRoutingConfig initializes an OSSRoutingController.
type OSSRoutingConfig struct {
	InitialMode            OSSRoutingMode
	OffPeakStartHourUTC    int // inclusive, default 0
	OffPeakEndHourUTC      int // exclusive, default 8 (00:00-08:00 UTC)
	FlashFlipMonthlyMicros int64
	FlagshipFlipMicros     int64
	DedicatedTargets       map[string][]OSSTarget
	ServerlessTargets      map[string][]OSSTarget
	ModeStore              OSSRoutingModeStore
	Now                    func() time.Time
}

// OSSRouteRequest describes one OSS routing decision.
type OSSRouteRequest struct {
	Model             string
	FundingSource     string // oss_bundle, free_taste, slow_lane_fallback, all_models_bundle, paid_wallet
	PreferredProvider string // sticky prompt-cache affinity provider
	IsEvalFlex        bool
	Now               time.Time
}

// OSSRouteDecision records why SelectTargets produced a given ordered target list.
type OSSRouteDecision struct {
	Mode              OSSRoutingMode `json:"mode"`
	Spillover         bool           `json:"spillover"`
	EvalBatchFilled   bool           `json:"eval_batch_filled"`
	OffPeak           bool           `json:"off_peak"`
	DedicatedEligible int            `json:"dedicated_eligible"`
	ServerlessCount   int            `json:"serverless_eligible"`
	SkippedDedicated  []string       `json:"skipped_dedicated,omitempty"`
}

// OSSTargetRuntimeStatus captures live health and concurrency of one target.
type OSSTargetRuntimeStatus struct {
	ProviderID      string  `json:"provider_id"`
	Dedicated       bool    `json:"dedicated"`
	ZDRVerified     bool    `json:"zdr_verified"`
	Healthy         bool    `json:"healthy"`
	CircuitOpen     bool    `json:"circuit_open"`
	InFlight        int64   `json:"in_flight"`
	MaxConcurrent   int     `json:"max_concurrent"`
	SaturationCap   int     `json:"saturation_cap"`
	Saturated       bool    `json:"saturated"`
	SaturationRatio float64 `json:"saturation_ratio"`
}

// OSSRoutingSnapshot is an immutable point-in-time view of the OSS routing controller.
type OSSRoutingSnapshot struct {
	Mode          OSSRoutingMode                    `json:"mode"`
	Generation    uint64                            `json:"generation"`
	LastFlippedAt time.Time                         `json:"last_flipped_at"`
	LastReason    string                            `json:"last_reason,omitempty"`
	Targets       map[string]OSSTargetRuntimeStatus `json:"targets"`
	Readiness     DedicatedFlipReadiness            `json:"readiness"`
}

// OSSRoutingController coordinates zero-downtime live mode flips between
// serverless wholesale routing (default, zero dedicated GPU traffic) and hybrid / dedicated
// SGLang GPU clusters with automatic peak spillover, fault failover, nighttime
// eval batch filling, strict OSS-only isolation, and demand-readiness telemetry.
type OSSRoutingController struct {
	mu                  sync.RWMutex
	mode                OSSRoutingMode
	generation          uint64
	lastFlippedAt       time.Time
	lastReason          string
	modeStore           OSSRoutingModeStore
	lastStoreSync       time.Time
	storeSyncTTL        time.Duration
	storeSyncErrors     atomic.Int64
	offPeakStartHourUTC int
	offPeakEndHourUTC   int
	dedicatedTargets    map[string][]OSSTarget
	serverlessTargets   map[string][]OSSTarget
	healthy             map[string]bool
	circuitOpen         map[string]bool
	inFlight            map[string]*atomic.Int64
	swrrMu              sync.Mutex
	swrrState           map[string]map[string]int
	demand              *OSSDemandTracker
	now                 func() time.Time
}

// NewOSSRoutingController constructs an OSSRoutingController. When InitialMode
// is empty, it defaults to OSSRoutingModeServerless.
func NewOSSRoutingController(cfg OSSRoutingConfig) (*OSSRoutingController, error) {
	mode := cfg.InitialMode
	if mode == "" {
		mode = OSSRoutingModeServerless
	}
	if !ValidOSSRoutingMode(mode) {
		return nil, fmt.Errorf("%w: %q", ErrInvalidOSSRoutingMode, mode)
	}
	nowFn := cfg.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	startH, endH := cfg.OffPeakStartHourUTC, cfg.OffPeakEndHourUTC
	if startH == 0 && endH == 0 {
		startH, endH = 0, 8
	}
	c := &OSSRoutingController{
		mode:                mode,
		generation:          1,
		lastFlippedAt:       nowFn().UTC(),
		lastReason:          "initial",
		modeStore:           cfg.ModeStore,
		storeSyncTTL:        time.Second,
		offPeakStartHourUTC: startH,
		offPeakEndHourUTC:   endH,
		dedicatedTargets:    cloneTargetMap(cfg.DedicatedTargets, true),
		serverlessTargets:   cloneTargetMap(cfg.ServerlessTargets, false),
		healthy:             make(map[string]bool),
		circuitOpen:         make(map[string]bool),
		inFlight:            make(map[string]*atomic.Int64),
		swrrState:           make(map[string]map[string]int),
		demand:              NewOSSDemandTracker(cfg.FlashFlipMonthlyMicros, cfg.FlagshipFlipMicros, nowFn),
		now:                 nowFn,
	}
	for _, list := range c.dedicatedTargets {
		for _, t := range list {
			c.healthy[t.ProviderID] = true
			if _, ok := c.inFlight[t.ProviderID]; !ok {
				c.inFlight[t.ProviderID] = &atomic.Int64{}
			}
		}
	}
	for _, list := range c.serverlessTargets {
		for _, t := range list {
			c.healthy[t.ProviderID] = true
			if _, ok := c.inFlight[t.ProviderID]; !ok {
				c.inFlight[t.ProviderID] = &atomic.Int64{}
			}
		}
	}
	c.syncModeFromStore(true)
	return c, nil
}

// SetModeStore attaches a shared fleet mode store (e.g. Redis) and immediately
// pulls any existing mode persisted by another replica.
func (c *OSSRoutingController) SetModeStore(store OSSRoutingModeStore) {
	if c == nil {
		return
	}
	c.mu.Lock()
	c.modeStore = store
	c.lastStoreSync = time.Time{}
	c.mu.Unlock()
	c.syncModeFromStore(true)
}

// StoreSyncErrors returns the count of Redis ModeStore read failures observed
// by this controller.
func (c *OSSRoutingController) StoreSyncErrors() int64 {
	if c == nil {
		return 0
	}
	return c.storeSyncErrors.Load()
}

func (c *OSSRoutingController) syncModeFromStore(force bool) {
	if c == nil {
		return
	}
	now := c.now().UTC()
	c.mu.RLock()
	store := c.modeStore
	lastSync := c.lastStoreSync
	ttl := c.storeSyncTTL
	c.mu.RUnlock()
	if store == nil {
		return
	}
	if !force && ttl > 0 && !lastSync.IsZero() && now.Sub(lastSync) < ttl {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	st, ok, err := store.GetMode(ctx)
	if err != nil {
		errCount := c.storeSyncErrors.Add(1)
		slog.Warn("oss routing mode store sync failed; retaining cached mode",
			"error", err,
			"sync_errors_total", errCount,
		)
		c.mu.Lock()
		c.lastStoreSync = now
		c.mu.Unlock()
		return
	}
	c.mu.Lock()
	c.lastStoreSync = now
	if ok && ValidOSSRoutingMode(st.Mode) {
		if st.Generation >= c.generation || st.Mode != c.mode {
			c.mode = st.Mode
			if st.Generation > c.generation {
				c.generation = st.Generation
			}
			if !st.LastFlippedAt.IsZero() {
				c.lastFlippedAt = st.LastFlippedAt.UTC()
			}
			c.lastReason = st.LastReason
		}
	}
	c.mu.Unlock()
}

func cloneTargetMap(src map[string][]OSSTarget, dedicated bool) map[string][]OSSTarget {
	out := make(map[string][]OSSTarget, len(src))
	for model, list := range src {
		key := strings.ToLower(strings.TrimSpace(model))
		cp := make([]OSSTarget, len(list))
		for i, t := range list {
			t.Dedicated = dedicated
			if t.Weight <= 0 {
				t.Weight = 1
			}
			cp[i] = t
		}
		out[key] = cp
	}
	return out
}

// Mode returns the currently active OSSRoutingMode (syncing from the shared
// fleet ModeStore when configured).
func (c *OSSRoutingController) Mode() OSSRoutingMode {
	if c == nil {
		return OSSRoutingModeServerless
	}
	c.syncModeFromStore(true)
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.mode
}

// DemandTracker returns the rolling 24h OSS demand telemetry tracker.
func (c *OSSRoutingController) DemandTracker() *OSSDemandTracker {
	if c == nil {
		return nil
	}
	return c.demand
}

// SetMode performs a zero-downtime thread-safe live mode flip without restart
// or redeploy. When a shared ModeStore (Redis) is attached, the new mode is
// persisted first so every gateway replica flips together.
func (c *OSSRoutingController) SetMode(mode OSSRoutingMode, reason string) (OSSRoutingSnapshot, error) {
	if c == nil {
		return OSSRoutingSnapshot{}, ErrOSSPoolUnavailable
	}
	if !ValidOSSRoutingMode(mode) {
		return OSSRoutingSnapshot{}, fmt.Errorf("%w: %q", ErrInvalidOSSRoutingMode, mode)
	}
	c.syncModeFromStore(true)
	c.mu.RLock()
	store := c.modeStore
	nextGen := c.generation + 1
	c.mu.RUnlock()

	nowUTC := c.now().UTC()
	trimmedReason := strings.TrimSpace(reason)
	state := OSSRoutingModeState{
		Mode:          mode,
		Generation:    nextGen,
		LastFlippedAt: nowUTC,
		LastReason:    trimmedReason,
	}
	if store != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if err := store.SetMode(ctx, state); err != nil {
			return OSSRoutingSnapshot{}, fmt.Errorf("persist OSS routing mode: %w", err)
		}
	}
	c.mu.Lock()
	c.mode = mode
	c.generation = nextGen
	c.lastFlippedAt = nowUTC
	c.lastReason = trimmedReason
	c.mu.Unlock()
	return c.Snapshot(), nil
}

// SetTargetHealth updates a target's health state for fault failover.
func (c *OSSRoutingController) SetTargetHealth(providerID string, healthy bool) {
	if c == nil || providerID == "" {
		return
	}
	c.mu.Lock()
	c.healthy[providerID] = healthy
	c.mu.Unlock()
}

// SetTargetCircuitOpen updates a target's circuit breaker state for fault failover.
func (c *OSSRoutingController) SetTargetCircuitOpen(providerID string, open bool) {
	if c == nil || providerID == "" {
		return
	}
	c.mu.Lock()
	c.circuitOpen[providerID] = open
	c.mu.Unlock()
}

// AcquireDedicatedSlot atomically reserves one concurrent slot on a dedicated
// SGLang target up to its peak saturation cap (MaxConcurrent * SaturationRatio
// in hybrid mode). Returns (releaseFunc, true) on success, or (nil, false) when
// saturated so the caller immediately spills over to the ZDR serverless pool.
func (c *OSSRoutingController) AcquireDedicatedSlot(model, providerID string) (func(), bool) {
	return c.AcquireDedicatedSlotFor(model, providerID, false)
}

// AcquireDedicatedSlotFor reserves one concurrent slot on a dedicated SGLang
// target. When allowEvalBatchFill is true (off-peak UTC or verified eval-flex)
// and the target enables EvalBatchFill, hybrid mode fills up to full
// MaxConcurrent instead of stopping at SaturationRatio.
func (c *OSSRoutingController) AcquireDedicatedSlotFor(model, providerID string, allowEvalBatchFill bool) (func(), bool) {
	if c == nil || providerID == "" {
		return nil, false
	}
	c.syncModeFromStore(false)
	c.mu.RLock()
	mode := c.mode
	counter := c.inFlight[providerID]
	target, found := c.findDedicatedLocked(model, providerID)
	healthy := c.isTargetHealthyLocked(providerID)
	c.mu.RUnlock()

	if mode == OSSRoutingModeServerless || !found || !healthy {
		return nil, false
	}
	if counter == nil {
		return func() {}, true
	}

	limit := target.MaxConcurrent
	if mode == OSSRoutingModeHybrid && !(allowEvalBatchFill && target.EvalBatchFill) {
		if sat := target.effectiveSaturationCap(); sat > 0 {
			limit = sat
		}
	}
	for {
		cur := counter.Load()
		if limit > 0 && int(cur) >= limit {
			return nil, false
		}
		if counter.CompareAndSwap(cur, cur+1) {
			var once sync.Once
			return func() {
				once.Do(func() {
					counter.Add(-1)
				})
			}, true
		}
	}
}

func (c *OSSRoutingController) findDedicatedLocked(model, providerID string) (OSSTarget, bool) {
	key := strings.ToLower(strings.TrimSpace(model))
	for _, t := range c.dedicatedTargets[key] {
		if t.ProviderID == providerID {
			return t, true
		}
	}
	for _, list := range c.dedicatedTargets {
		for _, t := range list {
			if t.ProviderID == providerID {
				return t, true
			}
		}
	}
	return OSSTarget{}, false
}

func (c *OSSRoutingController) isTargetHealthyLocked(providerID string) bool {
	if c.circuitOpen[providerID] {
		return false
	}
	h, ok := c.healthy[providerID]
	return !ok || h
}

// IsOffPeak reports whether t falls inside the configured off-peak UTC window.
func (c *OSSRoutingController) IsOffPeak(t time.Time) bool {
	if c == nil {
		return false
	}
	hour := t.UTC().Hour()
	start, end := c.offPeakStartHourUTC, c.offPeakEndHourUTC
	if start == end {
		return false
	}
	if start < end {
		return hour >= start && hour < end
	}
	return hour >= start || hour < end
}

// SelectTargets returns the ordered failover chain for req under the active
// OSSRoutingMode. For OSS-funded requests (oss_bundle, free_taste,
// slow_lane_fallback), proprietary and non-ZDR targets are strictly excluded
// and ErrOSSPoolUnavailable is returned if no ZDR OSS target can serve.
func (c *OSSRoutingController) SelectTargets(req OSSRouteRequest) ([]OSSTarget, OSSRouteDecision, error) {
	if c == nil {
		return nil, OSSRouteDecision{}, ErrOSSPoolUnavailable
	}
	now := req.Now
	if now.IsZero() {
		now = c.now()
	}
	modelKey := strings.ToLower(strings.TrimSpace(req.Model))
	ossOnly := IsBundleOSSFunding(req.FundingSource)
	if ossOnly && IsProprietaryModel(modelKey) {
		return nil, OSSRouteDecision{}, fmt.Errorf("%w: model %q", ErrOSSProprietaryFailoverBlocked, req.Model)
	}

	c.syncModeFromStore(false)
	c.mu.RLock()
	mode := c.mode
	offPeak := c.IsOffPeak(now)
	rawDedicated := append([]OSSTarget(nil), c.dedicatedTargets[modelKey]...)
	rawServerless := append([]OSSTarget(nil), c.serverlessTargets[modelKey]...)

	var dedicatedReady []OSSTarget
	var skippedDedicated []string
	var evalBatchFilled bool

	if mode != OSSRoutingModeServerless {
		for _, t := range rawDedicated {
			if err := ValidateOSSFailoverTarget(req.FundingSource, t.ProviderID, t.ProviderType, effectiveTargetModel(req.Model, t), t.ZDRVerified); err != nil {
				skippedDedicated = append(skippedDedicated, t.ProviderID+":isolated")
				continue
			}
			if !c.isTargetHealthyLocked(t.ProviderID) {
				skippedDedicated = append(skippedDedicated, t.ProviderID+":unhealthy")
				continue
			}
			cur := int64(0)
			if ctr := c.inFlight[t.ProviderID]; ctr != nil {
				cur = ctr.Load()
			}
			capLimit := t.MaxConcurrent
			if mode == OSSRoutingModeHybrid {
				if sat := t.effectiveSaturationCap(); sat > 0 {
					capLimit = sat
				}
				// Off-peak / eval-flex batch filling may utilize dedicated GPUs up
				// to full MaxConcurrent so idle paid GPUs are saturated at night.
				if (req.IsEvalFlex || offPeak) && t.EvalBatchFill && t.MaxConcurrent > 0 {
					capLimit = t.MaxConcurrent
				}
			}
			if capLimit > 0 && int(cur) >= capLimit {
				skippedDedicated = append(skippedDedicated, t.ProviderID+":saturated")
				continue
			}
			if (req.IsEvalFlex || offPeak) && t.EvalBatchFill {
				evalBatchFilled = true
			}
			dedicatedReady = append(dedicatedReady, t)
		}
	}

	var serverlessReady []OSSTarget
	for _, t := range rawServerless {
		if err := ValidateOSSFailoverTarget(req.FundingSource, t.ProviderID, t.ProviderType, effectiveTargetModel(req.Model, t), t.ZDRVerified); err != nil {
			continue
		}
		if !c.isTargetHealthyLocked(t.ProviderID) {
			continue
		}
		serverlessReady = append(serverlessReady, t)
	}
	c.mu.RUnlock()

	c.orderOSSTargets(modelKey+":ded", dedicatedReady, req.PreferredProvider, req.IsEvalFlex || offPeak)
	c.orderOSSTargets(modelKey+":srv", serverlessReady, req.PreferredProvider, false)

	var ordered []OSSTarget
	spillover := false
	switch mode {
	case OSSRoutingModeServerless:
		// Zero dedicated GPU traffic in serverless mode.
		ordered = serverlessReady
	case OSSRoutingModeHybrid, OSSRoutingModeDedicatedPrimary:
		if len(dedicatedReady) == 0 && len(rawDedicated) > 0 && len(serverlessReady) > 0 {
			spillover = true
		}
		ordered = append(ordered, dedicatedReady...)
		ordered = append(ordered, serverlessReady...)
	}

	decision := OSSRouteDecision{
		Mode:              mode,
		Spillover:         spillover,
		EvalBatchFilled:   evalBatchFilled && len(dedicatedReady) > 0,
		OffPeak:           offPeak,
		DedicatedEligible: len(dedicatedReady),
		ServerlessCount:   len(serverlessReady),
		SkippedDedicated:  skippedDedicated,
	}
	if len(ordered) == 0 {
		return nil, decision, fmt.Errorf("%w: no healthy ZDR OSS target for model %q in mode %s", ErrOSSPoolUnavailable, req.Model, mode)
	}
	return ordered, decision, nil
}

func effectiveTargetModel(reqModel string, t OSSTarget) string {
	if t.ModelOverride != "" {
		return t.ModelOverride
	}
	return reqModel
}

// orderOSSTargets orders targets by sticky affinity -> eval-batch preference ->
// priority ASC, and within each equal-priority group distributes primary
// selection proportionally by target Weight using smooth weighted round-robin
// (with remaining peers in that priority tier following as failover backups).
func (c *OSSRoutingController) orderOSSTargets(scope string, targets []OSSTarget, preferredProvider string, preferEvalBatch bool) {
	if len(targets) <= 1 {
		return
	}
	sort.SliceStable(targets, func(i, j int) bool {
		if preferredProvider != "" {
			pi := targets[i].ProviderID == preferredProvider
			pj := targets[j].ProviderID == preferredProvider
			if pi != pj {
				return pi
			}
		}
		if preferEvalBatch && targets[i].EvalBatchFill != targets[j].EvalBatchFill {
			return targets[i].EvalBatchFill
		}
		if targets[i].Priority != targets[j].Priority {
			return targets[i].Priority < targets[j].Priority
		}
		if targets[i].Weight != targets[j].Weight {
			return targets[i].Weight > targets[j].Weight
		}
		return targets[i].ProviderID < targets[j].ProviderID
	})

	// Distribute equal-priority groups proportionally by weight (unless pinned
	// at index 0 by sticky prompt-cache affinity).
	start := 0
	if preferredProvider != "" && targets[0].ProviderID == preferredProvider {
		start = 1
	}
	for i := start; i < len(targets); {
		j := i + 1
		for j < len(targets) &&
			targets[j].Priority == targets[i].Priority &&
			(!preferEvalBatch || targets[j].EvalBatchFill == targets[i].EvalBatchFill) {
			j++
		}
		if j-i > 1 {
			c.promoteWeightedPrimary(scope+":p"+strconv.Itoa(targets[i].Priority), targets[i:j])
		}
		i = j
	}
}

func (c *OSSRoutingController) promoteWeightedPrimary(groupKey string, group []OSSTarget) {
	if len(group) <= 1 {
		return
	}
	c.swrrMu.Lock()
	defer c.swrrMu.Unlock()
	if c.swrrState == nil {
		c.swrrState = make(map[string]map[string]int)
	}
	state := c.swrrState[groupKey]
	if state == nil {
		state = make(map[string]int, len(group))
		c.swrrState[groupKey] = state
	}
	totalWeight := 0
	bestIdx := 0
	bestScore := math.MinInt
	for idx, t := range group {
		w := t.Weight
		if w <= 0 {
			w = 1
		}
		totalWeight += w
		score := state[t.ProviderID] + w
		state[t.ProviderID] = score
		if score > bestScore || (score == bestScore && t.ProviderID < group[bestIdx].ProviderID) {
			bestScore = score
			bestIdx = idx
		}
	}
	state[group[bestIdx].ProviderID] -= totalWeight
	if bestIdx > 0 {
		chosen := group[bestIdx]
		copy(group[1:bestIdx+1], group[0:bestIdx])
		group[0] = chosen
	}
}

// Snapshot returns a thread-safe immutable view of current mode, target status,
// and dedicated GPU flip readiness.
func (c *OSSRoutingController) Snapshot() OSSRoutingSnapshot {
	if c == nil {
		return OSSRoutingSnapshot{Mode: OSSRoutingModeServerless}
	}
	c.syncModeFromStore(true)
	c.mu.RLock()
	mode := c.mode
	gen := c.generation
	flipped := c.lastFlippedAt
	reason := c.lastReason
	targets := make(map[string]OSSTargetRuntimeStatus)
	recordGroup := func(groups map[string][]OSSTarget) {
		for _, list := range groups {
			for _, t := range list {
				if _, exists := targets[t.ProviderID]; exists {
					continue
				}
				cur := int64(0)
				if ctr := c.inFlight[t.ProviderID]; ctr != nil {
					cur = ctr.Load()
				}
				satCap := t.effectiveSaturationCap()
				satRatio := 0.0
				if t.MaxConcurrent > 0 {
					satRatio = float64(cur) / float64(t.MaxConcurrent)
				}
				targets[t.ProviderID] = OSSTargetRuntimeStatus{
					ProviderID:      t.ProviderID,
					Dedicated:       t.Dedicated,
					ZDRVerified:     t.ZDRVerified,
					Healthy:         c.isTargetHealthyLocked(t.ProviderID),
					CircuitOpen:     c.circuitOpen[t.ProviderID],
					InFlight:        cur,
					MaxConcurrent:   t.MaxConcurrent,
					SaturationCap:   satCap,
					Saturated:       satCap > 0 && int(cur) >= satCap,
					SaturationRatio: satRatio,
				}
			}
		}
	}
	recordGroup(c.dedicatedTargets)
	recordGroup(c.serverlessTargets)
	c.mu.RUnlock()

	return OSSRoutingSnapshot{
		Mode:          mode,
		Generation:    gen,
		LastFlippedAt: flipped,
		LastReason:    reason,
		Targets:       targets,
		Readiness:     c.demand.DedicatedFlipReadiness(),
	}
}

// ---------------------------------------------------------------------------
// Strict OSS-only Failover Isolation
// ---------------------------------------------------------------------------

// IsBundleOSSFunding reports whether fundingSource is an OSS-only bundle lane
// that MUST NEVER fail over to proprietary providers or models.
func IsBundleOSSFunding(fundingSource string) bool {
	switch strings.ToLower(strings.TrimSpace(fundingSource)) {
	case "oss_bundle", "free_taste", "slow_lane_fallback":
		return true
	default:
		return false
	}
}

var proprietaryProviderPrefixes = []string{
	"openai",
	"anthropic",
	"bedrock",
	"aws-bedrock",
	"aws_bedrock",
	"gemini",
	"google",
	"vertex",
	"azure",
	"xai",
	"x-ai",
	"cohere",
	"perplexity",
}

// IsProprietaryProvider reports whether a provider ID or preset type belongs to
// a proprietary model provider barred from OSS-only failover.
func IsProprietaryProvider(providerID, providerType string) bool {
	check := func(raw string) bool {
		s := strings.ToLower(strings.TrimSpace(raw))
		if s == "" {
			return false
		}
		for _, p := range proprietaryProviderPrefixes {
			if s == p || strings.HasPrefix(s, p+"-") || strings.HasPrefix(s, p+"_") || strings.HasPrefix(s, p+"/") {
				return true
			}
		}
		return false
	}
	return check(providerID) || check(providerType)
}

var proprietaryModelTokens = []string{
	"claude",
	"opus-",
	"opus/",
	"sonnet",
	"haiku",
	"fable",
	"gpt-",
	"chatgpt",
	"o1-",
	"o1/",
	"o3-",
	"o3/",
	"o4-",
	"o4/",
	"gemini",
	"grok",
	"command-r",
	"sonar",
	"titan",
	"nova-",
}

// IsProprietaryModel reports whether model names a proprietary family that an
// OSS-only funded request may never route or fail over to.
func IsProprietaryModel(model string) bool {
	s := strings.ToLower(strings.TrimSpace(model))
	if s == "" {
		return false
	}
	// Exact short OpenAI reasoning names
	switch s {
	case "o1", "o3", "o4", "o1-mini", "o3-mini", "o4-mini":
		return true
	}
	// Strip vendor prefix for exact check too
	if idx := strings.LastIndexByte(s, '/'); idx >= 0 {
		vendor := s[:idx]
		if IsProprietaryProvider(vendor, "") {
			return true
		}
		base := s[idx+1:]
		switch base {
		case "o1", "o3", "o4", "o1-mini", "o3-mini", "o4-mini":
			return true
		}
	}
	for _, tok := range proprietaryModelTokens {
		if strings.Contains(s, tok) {
			return true
		}
	}
	return false
}

// ValidateOSSFailoverTarget enforces strict OSS-only failover isolation. When
// fundingSource is oss_bundle, free_taste, or slow_lane_fallback, proprietary
// providers/models and unverified non-ZDR targets are rejected fail-closed.
func ValidateOSSFailoverTarget(fundingSource, providerID, providerType, model string, zdrVerified bool) error {
	if !IsBundleOSSFunding(fundingSource) {
		return nil
	}
	if IsProprietaryProvider(providerID, providerType) || IsProprietaryModel(model) {
		return fmt.Errorf("%w: provider=%q type=%q model=%q", ErrOSSProprietaryFailoverBlocked, providerID, providerType, model)
	}
	if !zdrVerified {
		return fmt.Errorf("%w: provider %q is not ZDR-verified for OSS bundle traffic", ErrOSSPoolUnavailable, providerID)
	}
	return nil
}

// ---------------------------------------------------------------------------
// Demand-Readiness Telemetry Tracker (Rolling 24h)
// ---------------------------------------------------------------------------

// OSSDemandEvent records one completed OSS inference call for rolling 24h
// dedicated-GPU flip telemetry.
type OSSDemandEvent struct {
	Timestamp         time.Time
	Model             string
	ModelClass        string // "oss_flash", "oss_flagship", "oss_premium"
	SpendMicros       int64
	InputTokens       int64
	CachedInputTokens int64
	OutputTokens      int64
}

// ModelDemandMetrics summarizes rolling 24h usage for one OSS model.
type ModelDemandMetrics struct {
	Model                   string  `json:"model"`
	ModelClass              string  `json:"model_class"`
	Spend24hMicros          int64   `json:"spend_24h_micros"`
	AnnualizedMonthlyMicros int64   `json:"annualized_monthly_micros"`
	Tokens24h               int64   `json:"tokens_24h"`
	InputTokens24h          int64   `json:"input_tokens_24h"`
	CachedInputTokens24h    int64   `json:"cached_input_tokens_24h"`
	OutputTokens24h         int64   `json:"output_tokens_24h"`
	PromptCacheHitRatio     float64 `json:"prompt_cache_hit_ratio"`
	Requests24h             int64   `json:"requests_24h"`
}

// DedicatedFlipReadiness reports whether rolling 24h serverless spend justifies
// flipping dedicated Flash (2x B200) and/or Flagship (8x B200) clusters online.
type DedicatedFlipReadiness struct {
	WindowHours                  int                           `json:"window_hours"`
	ComputedAt                   time.Time                     `json:"computed_at"`
	FlashSpend24hMicros          int64                         `json:"flash_spend_24h_micros"`
	FlashMonthlyRunRateMicros    int64                         `json:"flash_monthly_run_rate_micros"`
	FlashThresholdMicros         int64                         `json:"flash_threshold_micros"`
	FlashReady                   bool                          `json:"flash_ready"`
	FlagshipSpend24hMicros       int64                         `json:"flagship_spend_24h_micros"`
	FlagshipMonthlyRunRateMicros int64                         `json:"flagship_monthly_run_rate_micros"`
	FlagshipThresholdMicros      int64                         `json:"flagship_threshold_micros"`
	FlagshipReady                bool                          `json:"flagship_ready"`
	TotalTokens24h               int64                         `json:"total_tokens_24h"`
	PromptCacheHitRatio          float64                       `json:"prompt_cache_hit_ratio"`
	RecommendedMode              OSSRoutingMode                `json:"recommended_mode"`
	ByModel                      map[string]ModelDemandMetrics `json:"by_model"`
}

// OSSDemandTracker tracks rolling 24h spend, token volume, and prompt-cache hit
// ratio across OSS models against operator-configured monthly run-rate flip
// thresholds.
type OSSDemandTracker struct {
	mu                sync.Mutex
	events            []OSSDemandEvent
	flashThreshold    int64
	flagshipThreshold int64
	now               func() time.Time
	window            time.Duration
}

// NewOSSDemandTracker creates a rolling 24h demand tracker with explicit
// monthly run-rate thresholds (0 = unconfigured; readiness remains false).
func NewOSSDemandTracker(flashThresholdMicros, flagshipThresholdMicros int64, now func() time.Time) *OSSDemandTracker {
	if flashThresholdMicros < 0 {
		flashThresholdMicros = 0
	}
	if flagshipThresholdMicros < 0 {
		flagshipThresholdMicros = 0
	}
	if now == nil {
		now = time.Now
	}
	return &OSSDemandTracker{
		flashThreshold:    flashThresholdMicros,
		flagshipThreshold: flagshipThresholdMicros,
		now:               now,
		window:            24 * time.Hour,
	}
}

// Record adds one completed OSS usage event to the rolling 24h window.
func (t *OSSDemandTracker) Record(ev OSSDemandEvent) {
	if t == nil {
		return
	}
	if ev.Timestamp.IsZero() {
		ev.Timestamp = t.now()
	}
	ev.Model = strings.ToLower(strings.TrimSpace(ev.Model))
	ev.ModelClass = strings.ToLower(strings.TrimSpace(ev.ModelClass))
	if ev.ModelClass == "" {
		ev.ModelClass = inferOSSDemandClass(ev.Model)
	}
	if ev.SpendMicros < 0 {
		ev.SpendMicros = 0
	}
	if ev.InputTokens < 0 {
		ev.InputTokens = 0
	}
	if ev.CachedInputTokens < 0 {
		ev.CachedInputTokens = 0
	}
	if ev.CachedInputTokens > ev.InputTokens && ev.InputTokens > 0 {
		ev.CachedInputTokens = ev.InputTokens
	}
	if ev.OutputTokens < 0 {
		ev.OutputTokens = 0
	}

	t.mu.Lock()
	defer t.mu.Unlock()
	t.events = append(t.events, ev)
	t.pruneLocked(ev.Timestamp)
}

func (t *OSSDemandTracker) pruneLocked(now time.Time) {
	cutoff := now.Add(-t.window)
	keep := t.events[:0]
	for _, ev := range t.events {
		if !ev.Timestamp.Before(cutoff) {
			keep = append(keep, ev)
		}
	}
	t.events = keep
}

// DedicatedFlipReadiness computes current rolling 24h telemetry and annualized
// monthly run-rates against the configured Flash and Flagship flip thresholds.
func (t *OSSDemandTracker) DedicatedFlipReadiness(nowOpt ...time.Time) DedicatedFlipReadiness {
	if t == nil {
		return DedicatedFlipReadiness{
			WindowHours:     24,
			RecommendedMode: OSSRoutingModeServerless,
			ByModel:         map[string]ModelDemandMetrics{},
		}
	}
	now := t.now()
	if len(nowOpt) > 0 && !nowOpt[0].IsZero() {
		now = nowOpt[0]
	}

	t.mu.Lock()
	t.pruneLocked(now)
	events := append([]OSSDemandEvent(nil), t.events...)
	flashThresh := t.flashThreshold
	flagshipThresh := t.flagshipThreshold
	t.mu.Unlock()

	byModel := make(map[string]ModelDemandMetrics)
	var flash24h, flagship24h int64
	var totalIn, totalCached, totalOut int64

	for _, ev := range events {
		m := byModel[ev.Model]
		m.Model = ev.Model
		m.ModelClass = ev.ModelClass
		m.Spend24hMicros += ev.SpendMicros
		m.InputTokens24h += ev.InputTokens
		m.CachedInputTokens24h += ev.CachedInputTokens
		m.OutputTokens24h += ev.OutputTokens
		m.Tokens24h += ev.InputTokens + ev.OutputTokens
		m.Requests24h++
		byModel[ev.Model] = m

		totalIn += ev.InputTokens
		totalCached += ev.CachedInputTokens
		totalOut += ev.OutputTokens

		if ev.ModelClass == "oss_flash" {
			flash24h += ev.SpendMicros
		} else {
			flagship24h += ev.SpendMicros
		}
	}

	for k, m := range byModel {
		m.AnnualizedMonthlyMicros = m.Spend24hMicros * 30
		if m.InputTokens24h > 0 {
			m.PromptCacheHitRatio = math.Round(float64(m.CachedInputTokens24h)/float64(m.InputTokens24h)*10000) / 10000
		}
		byModel[k] = m
	}

	flashMonthly := flash24h * 30
	flagshipMonthly := flagship24h * 30
	flashReady := flashThresh > 0 && flashMonthly >= flashThresh
	flagshipReady := flagshipThresh > 0 && flagshipMonthly >= flagshipThresh
	recMode := OSSRoutingModeServerless
	if flashReady || flagshipReady {
		recMode = OSSRoutingModeHybrid
	}
	cacheRatio := 0.0
	if totalIn > 0 {
		cacheRatio = math.Round(float64(totalCached)/float64(totalIn)*10000) / 10000
	}
	return DedicatedFlipReadiness{
		WindowHours:                  24,
		ComputedAt:                   now.UTC(),
		FlashSpend24hMicros:          flash24h,
		FlashMonthlyRunRateMicros:    flashMonthly,
		FlashThresholdMicros:         flashThresh,
		FlashReady:                   flashReady,
		FlagshipSpend24hMicros:       flagship24h,
		FlagshipMonthlyRunRateMicros: flagshipMonthly,
		FlagshipThresholdMicros:      flagshipThresh,
		FlagshipReady:                flagshipReady,
		TotalTokens24h:               totalIn + totalOut,
		PromptCacheHitRatio:          cacheRatio,
		RecommendedMode:              recMode,
		ByModel:                      byModel,
	}
}

func inferOSSDemandClass(model string) string {
	if strings.Contains(model, "flash") {
		return "oss_flash"
	}
	if strings.Contains(model, "5.4") {
		return "oss_premium"
	}
	return "oss_flagship"
}
