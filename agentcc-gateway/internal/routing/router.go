package routing

import (
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// Router coordinates load balancing across multiple providers for the same model.
type Router struct {
	mu              sync.RWMutex
	modelTargets    map[string][]RoutingTarget // model → routing targets
	defaultStrategy Strategy
	latencyTracker  *LatencyTracker
	healthMonitor   *HealthMonitor
}

// RoutingResult is returned by Select with the chosen target and strategy name.
type RoutingResult struct {
	Target       RoutingTarget
	StrategyName string
}

// NewRouter creates a router from config.
// providerIDs is the set of valid provider IDs for validation.
// modelProviders maps model name → list of provider IDs that serve it.
func NewRouter(cfg config.RoutingConfig, providerIDs map[string]bool, modelProviders map[string][]string, existingHealth ...*HealthMonitor) (*Router, error) {
	var strategy Strategy
	if cfg.DefaultStrategy != "adaptive" {
		var err error
		strategy, err = NewStrategy(cfg.DefaultStrategy)
		if err != nil {
			return nil, fmt.Errorf("creating default strategy: %w", err)
		}
	}

	tracker := NewLatencyTracker(0.3)
	health := NewHealthMonitor(tracker, nil)
	if len(existingHealth) > 0 && existingHealth[0] != nil {
		health = existingHealth[0]
		if health.tracker == nil {
			return nil, fmt.Errorf("existing health monitor has no latency tracker")
		}
		tracker = health.tracker
	}

	r := &Router{
		modelTargets:    make(map[string][]RoutingTarget),
		defaultStrategy: strategy,
		latencyTracker:  tracker,
		healthMonitor:   health,
	}

	// Build targets from explicit config.
	for model, targets := range cfg.Targets {
		for _, tc := range targets {
			if !providerIDs[tc.Provider] {
				return nil, fmt.Errorf("routing target for model %q references unknown provider %q", model, tc.Provider)
			}
			weight := tc.Weight
			if weight <= 0 {
				weight = 1
			}
			r.modelTargets[model] = append(r.modelTargets[model], RoutingTarget{
				ProviderID:    tc.Provider,
				Weight:        weight,
				Priority:      tc.Priority,
				ModelOverride: tc.ModelOverride,
				Healthy:       true,
			})
		}
	}

	// Auto-build targets for models with multiple providers that aren't explicitly configured.
	for model, providers := range modelProviders {
		if _, exists := r.modelTargets[model]; exists {
			continue // explicit config takes precedence
		}
		if len(providers) <= 1 {
			continue // single provider, no routing needed
		}
		for _, pid := range providers {
			r.modelTargets[model] = append(r.modelTargets[model], RoutingTarget{
				ProviderID: pid,
				Weight:     1,
				Healthy:    true,
			})
		}
	}

	// Initialize adaptive routing only after all target validation has passed:
	// its constructor starts a background weight-update loop.
	if cfg.DefaultStrategy == "adaptive" {
		strategy = NewAdaptiveStrategy(cfg.Adaptive, tracker, health)
		r.defaultStrategy = strategy
	}

	slog.Info("router initialized",
		"strategy", strategy.Name(),
		"models_with_routing", len(r.modelTargets),
	)

	return r, nil
}

// HasTargets returns true if the model has routing targets configured.
func (r *Router) HasTargets(model string) bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	targets := r.modelTargets[model]
	return len(targets) > 1
}

// Select picks a provider for the given model using the configured strategy.
func (r *Router) Select(model string) (*RoutingResult, error) {
	return r.SelectForScope(model, nil, false, nil)
}

// SelectExactModel picks a provider for the given model but only from targets
// that preserve the requested model name, when any target does. When every
// target overrides it, the name is an alias and the overrides serve it.
func (r *Router) SelectExactModel(model string) (*RoutingResult, error) {
	return r.SelectExactModelExcluding(model, nil)
}

// SelectExactModelExcluding preserves exact model matching when retrying selection.
func (r *Router) SelectExactModelExcluding(model string, exclude map[string]bool) (*RoutingResult, error) {
	return r.SelectForScope(model, exclude, true, nil)
}

// SelectForScope retains operator health filtering except for targets served by
// an independent credential. Evaluate that predicate outside the router lock:
// resolving an org adapter can involve validating an endpoint.
func (r *Router) SelectForScope(model string, exclude map[string]bool, requireExactModel bool, independent func(string) bool) (*RoutingResult, error) {
	return r.SelectFromSnapshot(r.Snapshot(model), exclude, requireExactModel, independent)
}

// TargetSnapshot is one read of a model's routing targets, each with its
// health as it was at that read. A selection and a pickability check made
// from the same snapshot agree on which targets were healthy, whatever
// changes in the router in between.
type TargetSnapshot struct {
	model   string
	targets []RoutingTarget
}

// Snapshot copies model's routing targets, health included, under the router
// lock. Later health changes do not reach the copy.
func (r *Router) Snapshot(model string) TargetSnapshot {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return TargetSnapshot{model: model, targets: append([]RoutingTarget(nil), r.modelTargets[model]...)}
}

// Len is the number of routing targets in s.
func (s TargetSnapshot) Len() int { return len(s.targets) }

// Pickable is PickableTargets judged from s instead of a fresh read.
func (s TargetSnapshot) Pickable(requireExactModel bool, independent func(string) bool) []string {
	exact := exactModelRequired(s.targets, s.model, requireExactModel)
	var ids []string
	for _, t := range s.targets {
		if pickable(t, s.model, exact, independent) {
			ids = append(ids, t.ProviderID)
		}
	}
	return ids
}

// SelectFromSnapshot is SelectForScope judged from s instead of a fresh read
// of the targets and their health. The strategy's own state (a round-robin
// counter, a weighted draw) is used and advanced as in SelectForScope.
func (r *Router) SelectFromSnapshot(s TargetSnapshot, exclude map[string]bool, requireExactModel bool, independent func(string) bool) (*RoutingResult, error) {
	model, targets := s.model, s.targets
	requireExactModel = exactModelRequired(targets, model, requireExactModel)
	healthy := make([]RoutingTarget, 0, len(targets))
	for _, t := range targets {
		if !t.Healthy && independent == nil {
			continue
		}
		if exclude != nil && exclude[t.ProviderID] {
			continue
		}
		if !offersModel(t, model, requireExactModel) {
			continue
		}
		healthy = append(healthy, t)
	}

	if independent != nil {
		eligible := healthy[:0]
		for _, target := range healthy {
			if target.Healthy || independent(target.ProviderID) {
				target.Healthy = true // Request-local eligibility, never shared state.
				eligible = append(eligible, target)
			}
		}
		healthy = eligible
	}
	if len(targets) == 0 {
		return nil, fmt.Errorf("no routing targets for model %q", model)
	}
	if len(healthy) == 0 {
		if requireExactModel {
			return nil, fmt.Errorf("no providers for model %q preserve the requested model", model)
		}
		return nil, fmt.Errorf("all providers for model %q are unavailable", model)
	}

	// Single healthy target — no strategy needed.
	if len(healthy) == 1 {
		return &RoutingResult{
			Target:       healthy[0],
			StrategyName: r.defaultStrategy.Name(),
		}, nil
	}

	idx, err := r.defaultStrategy.Select(healthy, r.latencyTracker)
	if err != nil {
		return nil, err
	}
	return &RoutingResult{
		Target:       healthy[idx],
		StrategyName: r.defaultStrategy.Name(),
	}, nil
}

// exactModelRequired reports whether a selection asked to preserve model
// (requireExactModel) leaves out the targets that override it. It does not
// when every target overrides it: the name is then an alias the overrides
// serve.
func exactModelRequired(targets []RoutingTarget, model string, requireExactModel bool) bool {
	if !requireExactModel {
		return false
	}
	for _, t := range targets {
		if offersModel(t, model, true) {
			return true
		}
	}
	return false
}

// offersModel reports whether a selection for model may offer t: any target
// when exact is false, otherwise only one that sends model under its own name.
func offersModel(t RoutingTarget, model string, exact bool) bool {
	return !exact || t.ModelOverride == "" || t.ModelOverride == model
}

// RecordLatency records a provider's response latency for least-latency routing.
func (r *Router) RecordLatency(providerID string, d time.Duration) {
	r.latencyTracker.Record(providerID, d)
}

// SetHealthy sets the health status of a provider across all models.
func (r *Router) SetHealthy(providerID string, healthy bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for model := range r.modelTargets {
		for i := range r.modelTargets[model] {
			if r.modelTargets[model][i].ProviderID == providerID {
				r.modelTargets[model][i].Healthy = healthy
			}
		}
	}
}

// SelectExcluding picks a provider, excluding the given provider IDs.
func (r *Router) SelectExcluding(model string, exclude map[string]bool) (*RoutingResult, error) {
	return r.SelectForScope(model, exclude, false, nil)
}

// TargetCount returns the number of routing targets for a model.
func (r *Router) TargetCount(model string) int {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return len(r.modelTargets[model])
}

// everyTargetIn reports whether the model has targets and each one's provider
// is in set, whether or not the target is healthy.
func (r *Router) everyTargetIn(model string, set map[string]bool) bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	targets := r.modelTargets[model]
	for _, t := range targets {
		if !set[t.ProviderID] {
			return false
		}
	}
	return len(targets) > 0
}

// ExcludeTargets makes, before a target of model is selected, the admission
// decision a failover traversal makes for each target it selects: admit runs,
// outside the router lock, once on each target's provider, and one it answers
// with ExcludeTarget is put in the returned set, which a selection can then
// skip. Any other error from admit ends the walk and is returned without a set.
// The set is nil when nothing was excluded. It decides nothing else: whether
// a selection that skips the set may still serve the request is for the
// caller to judge (see PickableTargets).
func (r *Router) ExcludeTargets(model string, admit func(string) error) (map[string]bool, error) {
	r.mu.RLock()
	targets := append([]RoutingTarget(nil), r.modelTargets[model]...)
	r.mu.RUnlock()
	var excluded, admitted map[string]bool
	for _, t := range targets {
		id := t.ProviderID
		if excluded[id] || admitted[id] {
			continue
		}
		err := admit(id)
		if err == nil {
			if admitted == nil {
				admitted = make(map[string]bool)
			}
			admitted[id] = true
			continue
		}
		if exclusionOf(err) == nil {
			return nil, err
		}
		if excluded == nil {
			excluded = make(map[string]bool)
		}
		excluded[id] = true
	}
	return excluded, nil
}

// PickableTargets returns, in target order, the providers of model's targets
// that SelectForScope(model, nil, requireExactModel, independent) could pick:
// each target the exact-model rule offers that is healthy or, given
// independent, served by an independent credential. It is nil when there are
// none. It changes no strategy state (no round-robin counter or weighted draw
// is taken), and independent is called without the router lock held.
func (r *Router) PickableTargets(model string, requireExactModel bool, independent func(string) bool) []string {
	return r.Snapshot(model).Pickable(requireExactModel, independent)
}

// pickable reports whether SelectForScope, with nothing excluded, may pick t
// for model: t offersModel and is healthy or, given independent, served by an
// independent credential. independent is called without the router lock held.
func pickable(t RoutingTarget, model string, exact bool, independent func(string) bool) bool {
	if !offersModel(t, model, exact) {
		return false
	}
	return t.Healthy || (independent != nil && independent(t.ProviderID))
}

// Strategy returns the default strategy name.
func (r *Router) Strategy() string {
	return r.defaultStrategy.Name()
}

// GetLatencyTracker returns the latency tracker for external health monitoring.
func (r *Router) GetLatencyTracker() *LatencyTracker {
	return r.latencyTracker
}

// GetHealthMonitor exposes the monitor used to score adaptive routing.
// The server records request results into this same monitor.
func (r *Router) GetHealthMonitor() *HealthMonitor {
	return r.healthMonitor
}

// InheritAdaptiveState keeps what adaptive routing learned across a reload:
// weights for providers in providerIDs and the learning phase. It does nothing
// unless both routers use the adaptive strategy.
func (r *Router) InheritAdaptiveState(old *Router, providerIDs map[string]bool) {
	if r == nil || old == nil {
		return
	}
	next, ok := r.defaultStrategy.(*AdaptiveStrategy)
	if !ok {
		return
	}
	prev, ok := old.defaultStrategy.(*AdaptiveStrategy)
	if !ok {
		return
	}
	next.inheritFrom(prev, providerIDs)
}

// Close stops strategy-owned background workers. It is safe to call repeatedly.
func (r *Router) Close() {
	if r == nil {
		return
	}
	if adaptive, ok := r.defaultStrategy.(*AdaptiveStrategy); ok {
		adaptive.Stop()
	}
}
