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
	strategy, err := NewStrategy(cfg.DefaultStrategy)
	if err != nil {
		return nil, fmt.Errorf("creating default strategy: %w", err)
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
	if _, ok := strategy.(*AdaptiveStrategy); ok {
		// Tuned by routing.adaptive; its deps are bound after startup
		// (BindStrategyDeps), and a strategy with deps fixed here would never
		// take them. It keeps no state of its own: a router rebuilt on the same
		// health monitor ranks from what the monitor already holds.
		strategy = NewAdaptiveStrategy(cfg.Adaptive, nil)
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

	slog.Info("router initialized",
		"strategy", strategy.Name(),
		"models_with_routing", len(r.modelTargets),
	)

	return r, nil
}

// NewTargetRouter returns a router over targets (model -> its targets, in
// the order given) that selects with s and reads latencies from tracker: a
// router over an org's own provider instances, whose targets are no
// config.yaml provider. targets is the router's own from then on.
func NewTargetRouter(targets map[string][]RoutingTarget, s Strategy, tracker *LatencyTracker) *Router {
	if tracker == nil {
		tracker = NewLatencyTracker(0.3)
	}
	return &Router{modelTargets: targets, defaultStrategy: s, latencyTracker: tracker}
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
	return r.selectMatching(model, nil, false)
}

// SelectExactModel picks a provider for the given model but only from targets
// that preserve the requested model name, when any target does. When every
// target overrides it, the name is an alias and the overrides serve it.
func (r *Router) SelectExactModel(model string) (*RoutingResult, error) {
	return r.selectMatching(model, nil, true)
}

func (r *Router) selectMatching(model string, exclude map[string]bool, requireExactModel bool) (*RoutingResult, error) {
	// Copy healthy targets under read lock to avoid racing with SetHealthy.
	r.mu.RLock()
	targets := r.modelTargets[model]
	if requireExactModel && !anyTargetKeepsModel(targets, model) {
		requireExactModel = false
	}
	healthy := make([]RoutingTarget, 0, len(targets))
	for _, t := range targets {
		if !t.Healthy {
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

	if len(targets) == 0 {
		return nil, fmt.Errorf("no routing targets for model %q", model)
	}
	if len(healthy) == 0 {
		if requireExactModel {
			return nil, fmt.Errorf("no providers for model %q preserve the requested model", model)
		}
		return nil, fmt.Errorf("all providers for model %q are unavailable", model)
	}

	// Single healthy target — no strategy needed, unless the strategy
	// refuses open circuits (SkipOpenCircuits): a lone target whose circuit
	// is open is then refused with its 503 rather than returned, so a
	// failover over one target (an org's single provider for a customer
	// key) ends with that 503, not with "no targets" after it is excluded.
	if len(healthy) == 1 && !refusesOpenCircuits(r.defaultStrategy) {
		return &RoutingResult{
			Target:       healthy[0],
			StrategyName: r.defaultStrategy.Name(),
		}, nil
	}

	// A model-aware strategy (cost-optimized, adaptive, circuit-aware) prices
	// and checks each target for the model it serves.
	var idx int
	var err error
	if ms, ok := r.defaultStrategy.(ModelStrategy); ok {
		idx, err = ms.SelectModel(model, healthy, r.latencyTracker)
	} else {
		idx, err = r.defaultStrategy.Select(healthy, r.latencyTracker)
	}
	if err != nil {
		return nil, err
	}
	return &RoutingResult{
		Target:       healthy[idx],
		StrategyName: r.defaultStrategy.Name(),
	}, nil
}

// refusesOpenCircuits reports whether s is SkipOpenCircuits' strategy.
func refusesOpenCircuits(s Strategy) bool {
	_, ok := s.(*circuitAwareStrategy)
	return ok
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
	return r.selectMatching(model, exclude, false)
}

// SelectPreferred picks preferredProvider for model if it is a configured,
// healthy, non-excluded target whose circuit breaker is not refusing. When
// preferredProvider is unavailable or empty, it falls back seamlessly to the
// normal routing strategy. Used for sticky prompt_cache_key affinity so
// repeated turns land on the warm prompt-cache backend while still failing
// over automatically on outages or open circuits.
func (r *Router) SelectPreferred(model, preferredProvider string, exclude map[string]bool) (*RoutingResult, error) {
	if preferredProvider != "" && (exclude == nil || !exclude[preferredProvider]) {
		r.mu.RLock()
		targets := r.modelTargets[model]
		var found *RoutingTarget
		for i := range targets {
			t := targets[i]
			if t.ProviderID == preferredProvider && t.Healthy {
				cp := t
				found = &cp
				break
			}
		}
		strategy := r.defaultStrategy
		r.mu.RUnlock()

		if found != nil {
			refused := false
			if cas, ok := strategy.(*circuitAwareStrategy); ok && cas.reg != nil {
				refused = cas.reg.Refuses(found.ProviderID, found.ModelFor(model))
			}
			if !refused {
				return &RoutingResult{
					Target:       *found,
					StrategyName: "sticky_prompt_cache",
				}, nil
			}
		}
	}
	return r.selectMatching(model, exclude, false)
}

// TargetCount returns the number of routing targets for a model.
func (r *Router) TargetCount(model string) int {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return len(r.modelTargets[model])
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

// InheritAdaptiveState is kept for callers that rebuild a router: adaptive
// routing reads the shared health monitor at every selection and holds no
// weights of its own, so a router rebuilt on the old one's monitor (NewRouter's
// existingHealth) already has what the old one learned and nothing is copied.
func (r *Router) InheritAdaptiveState(old *Router, providerIDs map[string]bool) {}

// Close is safe to call repeatedly. No strategy owns a background worker, so
// there is nothing to stop.
func (r *Router) Close() {}
