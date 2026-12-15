package providers

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/deepgram"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/providers/systemone"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// Registry manages provider instances and model-to-provider mapping.
type Registry struct {
	mu             sync.RWMutex
	providers      map[string]Provider
	modelMap       map[string]string   // model name → provider ID
	modelProviders map[string][]string // model name → all provider IDs that serve it
	skipped        map[string]bool     // immutable after startup; unknown provider formats
	router         *routing.Router     // nil if no routing configured
}

// NewRegistry creates a registry from config.
func NewRegistry(cfg *config.Config) (*Registry, error) {
	r := &Registry{
		providers:      make(map[string]Provider),
		modelMap:       make(map[string]string),
		skipped:        make(map[string]bool),
		modelProviders: make(map[string][]string),
	}

	for name, pcfg := range cfg.Providers {
		// Apply provider presets (auto-fill base_url, api_format from type).
		applyProviderPreset(&pcfg)
		if !slices.Contains(providerFormats, pcfg.APIFormat) {
			r.skipped[name] = true
			slog.Warn("skipping provider with unsupported api_format", "provider", name, "api_format", pcfg.APIFormat)
			continue
		}

		// Apply optimized defaults for local/self-hosted providers.
		applyLocalDefaults(&pcfg)

		// Auto-discover models if list is empty and discovery is enabled.
		if discovered := autoDiscoverModels(name, &pcfg); len(discovered) > 0 {
			pcfg.Models = append(pcfg.Models, discovered...)
		}

		p, err := createProvider(name, operatorProviderConfig(pcfg))
		if err != nil {
			return nil, fmt.Errorf("creating provider %q: %w", name, err)
		}
		r.providers[name] = p

		attrs := []any{"name", name, "format", pcfg.APIFormat, "base_url", models.RedactCredentials(pcfg.BaseURL)}
		if IsLocalProvider(pcfg) {
			attrs = append(attrs, "local", true)
		}
		slog.Info("provider registered", attrs...)

		// Register models from provider config.
		for _, model := range pcfg.Models {
			r.modelMap[model] = name
			r.modelProviders[model] = append(r.modelProviders[model], name)
		}

		// Non-blocking connectivity check for local providers.
		if IsLocalProvider(pcfg) {
			go connectivityCheck(name, pcfg.BaseURL, pcfg.EffectiveAPIPathPrefix(), pcfg.APIKey)
		}
	}

	// Apply explicit model map from config (overrides provider-level).
	for model, providerID := range cfg.ModelMap {
		if !r.skipped[providerID] {
			r.modelMap[model] = providerID
		}
	}

	// Create router if routing config is present or if models have multiple providers.
	if cfg.Routing.DefaultStrategy != "" || len(cfg.Routing.Targets) > 0 || r.hasMultiProviderModels() {
		providerIDs := make(map[string]bool, len(r.providers))
		for id := range r.providers {
			providerIDs[id] = true
		}
		router, err := routing.NewRouter(r.activeTargets(cfg.Routing), providerIDs, r.modelProviders)
		if err != nil {
			return nil, fmt.Errorf("creating router: %w", err)
		}
		r.router = router
	}

	slog.Info("provider registry initialized",
		"providers", len(r.providers),
		"models_mapped", len(r.modelMap),
		"router_enabled", r.router != nil,
	)

	return r, nil
}

// hasMultiProviderModels returns true if any model has more than one provider.
func (r *Registry) hasMultiProviderModels() bool {
	for _, providers := range r.modelProviders {
		if len(providers) > 1 {
			return true
		}
	}
	return false
}

// activeTargets drops only targets of deliberately skipped providers. A target
// naming an unconfigured provider is still a configuration error.
func (r *Registry) activeTargets(cfg config.RoutingConfig) config.RoutingConfig {
	if len(r.skipped) == 0 {
		return cfg
	}
	targets := make(map[string][]config.RoutingTargetConfig, len(cfg.Targets))
	for model, entries := range cfg.Targets {
		for _, target := range entries {
			if !r.skipped[target.Provider] {
				targets[model] = append(targets[model], target)
			}
		}
	}
	cfg.Targets = targets
	return cfg
}

var providerFormats = []string{"openai", "anthropic", "gemini", "google", "bedrock", "cohere", "azure", APIFormatSystemOne, apiFormatTypeSafe, "deepgram", "cartesia"}

// operatorProviderConfig grants ambient auth to the registry's copy only.
func operatorProviderConfig(cfg config.ProviderConfig) config.ProviderConfig {
	cfg.AllowAmbientGoogleAuth = true
	return cfg
}

func createProvider(name string, cfg config.ProviderConfig) (Provider, error) {
	switch cfg.APIFormat {
	case "openai":
		if cfg.DecisionProxy == nil && cfg.DecisionDialContext == nil && cfg.Proxy == nil && cfg.DialContext == nil {
			cfg.DecisionProxy = decisionProxy
		}
		return openai.New(name, cfg)
	case "anthropic":
		return anthropic.New(name, cfg)
	case "gemini", "google":
		return gemini.New(name, cfg)
	case "bedrock":
		return bedrock.New(name, cfg)
	case "cohere":
		return cohere.New(name, cfg)
	case "azure":
		return azure.New(name, cfg)
	case APIFormatSystemOne, apiFormatTypeSafe:
		// A decision provider takes the operator's proxy. One that comes with
		// its own dialer (an org's base_url, checked) comes with the proxy
		// that matches it, or connects directly.
		if cfg.Proxy == nil && cfg.DialContext == nil {
			cfg.Proxy = decisionProxy
		}
		return systemone.New(name, cfg)
	case "deepgram":
		return deepgram.New(name, cfg)
	case "cartesia":
		return speech.New(name, cfg)
	default:
		return nil, fmt.Errorf("unsupported api_format %q (supported: %s)", cfg.APIFormat, strings.Join(providerFormats, ", "))
	}
}

// APIFormatSystemOne is the api_format of a structured-decision provider.
// "typesafe" is accepted as its alias: TypeSafe defined the format.
const (
	APIFormatSystemOne = "systemone"
	apiFormatTypeSafe  = "typesafe"
)

// IsSystemOneFormat reports whether an api_format names System One.
func IsSystemOneFormat(apiFormat string) bool {
	return apiFormat == APIFormatSystemOne || apiFormat == apiFormatTypeSafe
}

// RegisterProvider adds a provider at runtime (e.g., a2a provider for agent delegation).
// Models are registered with the "providerID/" prefix for resolution.
func (r *Registry) RegisterProvider(id string, p Provider, modelNames []string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.providers[id] = p
	for _, model := range modelNames {
		r.modelMap[model] = id
		r.modelProviders[model] = append(r.modelProviders[model], id)
	}
	slog.Info("provider registered (runtime)", "id", id, "models", len(modelNames))
}

// GetProvider returns a specific provider by ID.
func (r *Registry) GetProvider(id string) (Provider, bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	p, ok := r.providers[id]
	return p, ok
}

// ProviderIDs returns all registered provider IDs.
func (r *Registry) ProviderIDs() []string {
	r.mu.RLock()
	defer r.mu.RUnlock()
	ids := make([]string, 0, len(r.providers))
	for id := range r.providers {
		ids = append(ids, id)
	}
	return ids
}

// ResolveResult contains the resolved provider and optional routing metadata.
type ResolveResult struct {
	Provider      Provider
	StrategyName  string // Non-empty if routing was used
	ModelOverride string // Non-empty if model should be overridden for this provider

	// ModelMapAfterRouting is true when the model has routing targets, none
	// of them could be picked, and the model map's provider for the model was
	// resolved instead.
	ModelMapAfterRouting bool
}

// Resolve finds the provider for a given model name.
func (r *Registry) Resolve(model string) (Provider, error) {
	result, err := r.ResolveWithRouting(model)
	if err != nil {
		return nil, err
	}
	return result.Provider, nil
}

// ResolveWithRouting finds the provider for a model, using load balancing if available.
func (r *Registry) ResolveWithRouting(model string) (*ResolveResult, error) {
	return r.ResolveExcluding(model, nil)
}

// ResolveExcluding retains the model's routing semantics while skipping refused providers.
func (r *Registry) ResolveExcluding(model string, excluded map[string]bool) (*ResolveResult, error) {
	return r.ResolveForScope(model, excluded, nil)
}

// routerFor returns the router and whether model is named in the model map, in
// which case routing for it keeps to targets that send it under its own name.
func (r *Registry) routerFor(model string) (*routing.Router, bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	_, explicitModelRequested := r.modelMap[model]
	return r.router, explicitModelRequested
}

// ExcludeTargets runs the router's ExcludeTargets for model's routing targets.
// It returns nil, nil when there is no router.
func (r *Registry) ExcludeTargets(model string, admit func(string) error) (map[string]bool, error) {
	router, _ := r.routerFor(model)
	if router == nil {
		return nil, nil
	}
	return router.ExcludeTargets(model, admit)
}

// UnrestrictedResolution reports, without changing any routing state, where
// ResolveForScope(model, nil, independent) would go when model has routing
// targets: picks are the providers of the targets its routing pick could land
// on (the router's PickableTargets under the same exact-model rule), and
// lookup is the provider of the model-map entry for model, which it goes to
// when picks is empty. lookup is "" when the model map names no registered
// provider for model; with picks empty that resolution then fails. Both are
// empty when there is no router.
func (r *Registry) UnrestrictedResolution(model string, independent func(string) bool) (picks []string, lookup string) {
	router, explicitModelRequested := r.routerFor(model)
	if router == nil {
		return nil, ""
	}
	u := r.unrestrictedFrom(router.Snapshot(model), explicitModelRequested, model, independent)
	return u.Picks, u.Lookup
}

// Unrestricted is where a resolution of a model with nothing excluded would
// go when the model has routing targets: Picks are the providers of the
// targets its routing pick could land on, and Lookup is the provider of the
// model-map entry for the model, where it goes when Picks is empty. Lookup is
// "" when the model map names no registered provider for the model.
type Unrestricted struct {
	Picks  []string
	Lookup string
}

// ResolveForScopeWithUnrestricted is ResolveForScope together with, when
// excluded is not empty, where the resolution of model with nothing excluded
// would go (as UnrestrictedResolution reports it). Both are judged from one
// read of model's routing targets and their health, and independent is asked
// at most once per provider, so a target readmitted or put in cooldown while
// it runs cannot make the two disagree about that target. With excluded empty
// the Unrestricted half is zero and is not computed.
func (r *Registry) ResolveForScopeWithUnrestricted(model string, excluded map[string]bool, independent func(string) bool) (*ResolveResult, Unrestricted, error) {
	router, explicitModelRequested := r.routerFor(model)
	var snap routing.TargetSnapshot
	if router != nil {
		snap = router.Snapshot(model)
	}
	independent = askOnceEach(independent)
	result, err := r.resolveFrom(router, explicitModelRequested, snap, model, excluded, independent)
	var u Unrestricted
	if router != nil && len(excluded) > 0 {
		u = r.unrestrictedFrom(snap, explicitModelRequested, model, independent)
	}
	return result, u, err
}

// unrestrictedFrom is UnrestrictedResolution judged from snap. independent is
// called without the registry lock held.
func (r *Registry) unrestrictedFrom(snap routing.TargetSnapshot, explicitModelRequested bool, model string, independent func(string) bool) Unrestricted {
	r.mu.RLock()
	lookup, _, _ := r.mappedProvider(model)
	r.mu.RUnlock()
	return Unrestricted{Picks: snap.Pickable(explicitModelRequested, independent), Lookup: lookup}
}

// askOnceEach returns independent answering at most once per provider, the
// first answer being kept, or nil when independent is nil (nil means no
// target is independently served, which a non-nil predicate does not).
func askOnceEach(independent func(string) bool) func(string) bool {
	if independent == nil {
		return nil
	}
	answers := make(map[string]bool)
	return func(id string) bool {
		v, ok := answers[id]
		if !ok {
			v = independent(id)
			answers[id] = v
		}
		return v
	}
}

// mappedProvider is the direct model-map lookup for model: the registered
// provider the model map names for it, with its ID, and whether the model map
// names one at all. id is "" when the named provider is not registered. The
// caller holds r.mu.
func (r *Registry) mappedProvider(model string) (id string, p Provider, mapped bool) {
	providerID, mapped := r.modelMap[model]
	if !mapped {
		return "", nil, false
	}
	p, ok := r.providers[providerID]
	if !ok {
		return "", nil, true
	}
	return providerID, p, true
}

// ResolveForScope preserves normal model matching. An independently credentialed
// adapter can serve a routing target whose operator instance is unhealthy.
func (r *Registry) ResolveForScope(model string, excluded map[string]bool, independent func(string) bool) (*ResolveResult, error) {
	router, explicitModelRequested := r.routerFor(model)
	var snap routing.TargetSnapshot
	if router != nil {
		snap = router.Snapshot(model)
	}
	return r.resolveFrom(router, explicitModelRequested, snap, model, excluded, independent)
}

// resolveFrom is ResolveForScope with model's routing targets and their
// health read once, in snap.
func (r *Registry) resolveFrom(router *routing.Router, explicitModelRequested bool, snap routing.TargetSnapshot, model string, excluded map[string]bool, independent func(string) bool) (*ResolveResult, error) {
	// Try routing first if the model has routing targets. A single target
	// routes too: it can name the provider and the model_override to send.
	if router != nil && snap.Len() > 0 {
		routingResult, err := router.SelectFromSnapshot(snap, excluded, explicitModelRequested, independent)
		if err == nil {
			if p, ok := r.GetProvider(routingResult.Target.ProviderID); ok {
				return &ResolveResult{
					Provider:      p,
					StrategyName:  routingResult.StrategyName,
					ModelOverride: routingResult.Target.ModelOverride,
				}, nil
			}
			return nil, models.ErrInternal(fmt.Sprintf("routed to provider %q but not found", routingResult.Target.ProviderID))
		}

		if !explicitModelRequested {
			return nil, models.ErrProvidersUnavailable(err.Error())
		}
	}

	r.mu.RLock()
	defer r.mu.RUnlock()
	// Direct lookup.
	if providerID, p, ok := r.mappedProvider(model); ok {
		if p != nil && !excluded[providerID] {
			routed := router != nil && snap.Len() > 0
			return &ResolveResult{Provider: p, ModelMapAfterRouting: routed}, nil
		}
		return nil, models.ErrInternal(fmt.Sprintf("provider %q configured for model %q but not found", r.modelMap[model], model))
	}

	// Try prefix match: "openai/gpt-4o" → provider "openai", model "gpt-4o".
	if idx := strings.Index(model, "/"); idx > 0 {
		providerID := model[:idx]
		if p, ok := r.providers[providerID]; ok && !excluded[providerID] {
			return &ResolveResult{Provider: p}, nil
		}
	}

	// If only one provider is configured, use it as default.
	if len(r.providers) == 1 && len(r.skipped) == 0 {
		for id, p := range r.providers {
			if !excluded[id] {
				return &ResolveResult{Provider: p}, nil
			}
		}
	}

	return nil, models.ErrNotFound("model_not_found",
		fmt.Sprintf("model %q not found in any configured provider. Configure model_map or use 'provider/model' format.", model))
}

// ProvidersFor returns, in ID order, the providers that list model exactly or
// that config.yaml's model_map maps it to. Nothing is inferred: no routing
// targets, no "provider/model" guess, no only-provider default.
func (r *Registry) ProvidersFor(model string) []string {
	r.mu.RLock()
	defer r.mu.RUnlock()
	ids := append([]string(nil), r.modelProviders[model]...)
	if id, ok := r.modelMap[model]; ok && !slices.Contains(ids, id) {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return slices.Compact(ids)
}

// ResolveModelName extracts the actual model name (strips provider prefix if present).
func ResolveModelName(model string) string {
	if idx := strings.Index(model, "/"); idx > 0 {
		return model[idx+1:]
	}
	return model
}

// ListAllModels aggregates models from all providers.
func (r *Registry) ListAllModels() []models.ModelObject {
	r.mu.RLock()
	defer r.mu.RUnlock()

	var all []models.ModelObject

	for model := range r.modelMap {
		all = append(all, models.ModelObject{
			ID:      model,
			Object:  "model",
			Created: 0,
			OwnedBy: r.modelMap[model],
		})
	}

	return all
}

// Close shuts down the router's background tasks and all providers.
func (r *Registry) Close() error {
	r.mu.Lock()
	defer r.mu.Unlock()

	if r.router != nil {
		r.router.Close()
	}
	for name, p := range r.providers {
		if err := p.Close(); err != nil {
			slog.Warn("error closing provider", "name", name, "error", err)
		}
	}
	return nil
}

// ProviderCount returns the number of registered providers.
func (r *Registry) ProviderCount() int {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return len(r.providers)
}

// Router returns the load balancing router, or nil if not configured.
func (r *Registry) Router() *routing.Router {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.router
}

// IsLocalProvider returns true if the provider is targeting a local/self-hosted endpoint.
func IsLocalProvider(cfg config.ProviderConfig) bool {
	if cfg.Local != nil {
		return *cfg.Local
	}
	return isLocalURL(cfg.BaseURL)
}

// isLocalURL checks if a URL points to a local or private network address.
func isLocalURL(rawURL string) bool {
	u, err := url.Parse(rawURL)
	if err != nil {
		return false
	}
	host := u.Hostname()

	if host == "localhost" || host == "::1" {
		return true
	}

	ip := net.ParseIP(host)
	if ip == nil {
		return false
	}

	// Check loopback (127.x.x.x) and private ranges (10.x, 172.16-31.x, 192.168.x).
	return ip.IsLoopback() || ip.IsPrivate()
}

// applyLocalDefaults sets optimized defaults for local/self-hosted providers.
// Only sets values that are zero (not explicitly configured).
func applyLocalDefaults(cfg *config.ProviderConfig) {
	if !IsLocalProvider(*cfg) {
		return
	}
	if cfg.DefaultTimeout == 0 {
		cfg.DefaultTimeout = 120 * time.Second
	}
	if cfg.MaxConcurrent == 0 {
		cfg.MaxConcurrent = 10
	}
	if cfg.ConnPoolSize == 0 {
		cfg.ConnPoolSize = 10
	}
}

// autoDiscoverModels calls GET /v1/models to discover available models from a provider.
// Returns discovered model IDs, or nil if discovery is disabled or fails.
func autoDiscoverModels(name string, cfg *config.ProviderConfig) []string {
	// Decision vendors serve no model listing; their models are configured.
	if IsSystemOneFormat(cfg.APIFormat) {
		return nil
	}

	// Determine if auto-discover is enabled.
	if cfg.AutoDiscover != nil {
		if !*cfg.AutoDiscover {
			return nil
		}
	} else if len(cfg.Models) > 0 {
		// Models already configured; skip auto-discovery unless explicitly requested.
		return nil
	}

	client := &http.Client{Timeout: 5 * time.Second}
	baseURL := strings.TrimRight(cfg.BaseURL, "/")
	// Built the same way the provider builds its own URLs, or a provider that
	// serves no /v1 would be probed at a path it does not have.
	modelsURL := config.JoinEndpoint(baseURL, cfg.EffectiveAPIPathPrefix(), "/v1/models")
	resp, err := getModels(client, modelsURL, cfg.APIKey)
	if err != nil {
		slog.Warn("auto-discover: failed to reach provider",
			"provider", name, "url", models.RedactCredentials(modelsURL), "error", models.RedactRequestError(err))
		return nil
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		slog.Warn("auto-discover: unexpected status from provider",
			"provider", name, "status", resp.StatusCode)
		return nil
	}

	var body struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		slog.Warn("auto-discover: failed to parse models response",
			"provider", name, "error", err)
		return nil
	}

	modelIDs := make([]string, 0, len(body.Data))
	for _, m := range body.Data {
		if m.ID != "" {
			modelIDs = append(modelIDs, m.ID)
		}
	}

	if len(modelIDs) > 0 {
		slog.Info("auto-discover: found models",
			"provider", name, "count", len(modelIDs), "models", modelIDs)
	}
	return modelIDs
}

// getModels issues a GET against a provider's models endpoint, sending the
// configured API key as a bearer token so servers that require auth (for
// example vLLM started with --api-key) can be discovered and health-checked.
// An empty key sends no Authorization header. It is a startup probe, not a
// request's provider call, so it runs under a background context bounded by
// the client's timeout.
func getModels(client *http.Client, modelsURL, apiKey string) (*http.Response, error) {
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, modelsURL, nil)
	if err != nil {
		return nil, err
	}
	if apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+apiKey)
	}
	return client.Do(req)
}

// connectivityCheck performs a non-blocking health check against a provider.
// Runs in a goroutine; logs result but never blocks startup.
func connectivityCheck(name, baseURL, pathPrefix, apiKey string) {
	client := &http.Client{Timeout: 3 * time.Second}
	url := config.JoinEndpoint(baseURL, pathPrefix, "/v1/models")
	resp, err := getModels(client, url, apiKey)
	if err != nil {
		slog.Warn("connectivity check: provider unreachable (may start later)",
			"provider", name, "url", models.RedactCredentials(url), "error", models.RedactRequestError(err))
		return
	}
	resp.Body.Close()
	slog.Info("connectivity check: provider reachable", "provider", name, "status", resp.StatusCode)
}

// ReloadRouter rebuilds the load balancing router from new routing config.
func (r *Registry) ReloadRouter(routingCfg config.RoutingConfig, health ...*routing.HealthMonitor) error {
	r.mu.RLock()
	providerIDs := make(map[string]bool, len(r.providers))
	for id := range r.providers {
		providerIDs[id] = true
	}
	modelProviders := r.modelProviders
	var sharedHealth *routing.HealthMonitor
	if r.router != nil {
		sharedHealth = r.router.GetHealthMonitor()
	}
	if len(health) > 0 && health[0] != nil {
		sharedHealth = health[0]
	}
	r.mu.RUnlock()

	// Build a replacement before changing the active router. Keep the same
	// health monitor across reloads so in-flight request results still count.
	var newRouter *routing.Router
	if routingCfg.DefaultStrategy != "" || len(routingCfg.Targets) > 0 {
		var err error
		newRouter, err = routing.NewRouter(r.activeTargets(routingCfg), providerIDs, modelProviders, sharedHealth)
		if err != nil {
			return err
		}
	}

	r.mu.Lock()
	oldRouter := r.router
	newRouter.InheritAdaptiveState(oldRouter, providerIDs)
	r.router = newRouter
	r.mu.Unlock()
	if oldRouter != nil {
		oldRouter.Close()
	}
	return nil
}
