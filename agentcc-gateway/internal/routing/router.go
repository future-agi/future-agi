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
	r.mu.RLock()
	targets := r.modelTargets[model]
	if requireExactModel && !anyTargetKeepsModel(targets, model) {
		requireExactModel = false
	}
	healthy := make([]RoutingTarget, 0, len(targets))
	for _, t := range targets {
		if !t.Healthy && independent == nil {
			continue
		}
		if exclude != nil && exclude[t.ProviderID] {
			continue
		}
		if requireExactModel && t.ModelOverride != "" && t.ModelOverride != model {
			continue
		}
		healthy = append(healthy, t)
	}
	r.mu.RUnlock()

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

func anyTargetKeepsModel(targets []RoutingTarget, model string) bool {
	for _, t := range targets {
		if t.ModelOverride == "" || t.ModelOverride == model {
			return true
		}
	}
	return false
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
// outside the router lock, on each target's provider, and one it answers with
// ExcludeTarget is put in the returned set, which a selection can then skip.
// Any other error from admit ends the walk and is returned. When every target
// was excluded, the error the last ExcludeTarget carried is returned with the
// set. The set is nil when nothing was excluded.
func (r *Router) ExcludeTargets(model string, admit func(string) error) (map[string]bool, error) {
	r.mu.RLock()
	ids := make([]string, 0, len(r.modelTargets[model]))
	for _, t := range r.modelTargets[model] {
		ids = append(ids, t.ProviderID)
	}
	r.mu.RUnlock()
	var excluded map[string]bool
	var exhausted error
	for _, id := range ids {
		if excluded[id] {
			continue
		}
		err := admit(id)
		if err == nil {
			continue
		}
		policy := exclusionOf(err)
		if policy == nil {
			return nil, err
		}
		if excluded == nil {
			excluded = make(map[string]bool)
		}
		excluded[id] = true
		exhausted = policy.exhausted
	}
	if exhausted != nil && r.everyTargetIn(model, excluded) {
		return excluded, exhausted
	}
	return excluded, nil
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
