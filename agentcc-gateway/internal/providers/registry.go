package providers

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net"
	"net/http"
	"net/url"
	"reflect"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/admission"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/azure"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/providers/deepgram"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/providers/systemone"
	"github.com/futureagi/agentcc-gateway/internal/providers/twelvelabs"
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
	managed        map[string]ManagedProvider

	// configs holds each config.yaml provider's config as its instance was
	// built from it (presets, local defaults and discovered models applied),
	// so key rotation can rebuild the instance with a new key.
	configs map[string]config.ProviderConfig

	// retired maps each instance a key rotation replaced to its provider id,
	// so CurrentInstance can hand work that captured it the instance serving
	// now. One entry per promote; an operator action, so it stays small.
	retired map[Provider]string
}

// ManagedProvider is a global provider FutureAGI supplies the credentials
// for. Orgs that opt in to managed models may use it.
type ManagedProvider struct {
	ID   string
	Type string // the config.yaml type, e.g. "openrouter"; selects the catalog format
	// CatalogURL is where the provider lists its models.
	CatalogURL string
	// Priority orders managed provider resolution (lower positive value wins;
	// 0/unset sorts after positive priorities, with ID as tie-breaker).
	Priority int
}

// NewRegistry creates a registry from config.
func NewRegistry(cfg *config.Config) (*Registry, error) {
	if err := verifyHostedOneKeyTLS(cfg); err != nil {
		return nil, err
	}
	r := &Registry{
		providers:      make(map[string]Provider),
		modelMap:       make(map[string]string),
		skipped:        make(map[string]bool),
		modelProviders: make(map[string][]string),
		managed:        make(map[string]ManagedProvider),
		configs:        make(map[string]config.ProviderConfig),
		retired:        make(map[Provider]string),
	}

	// Providers are registered in sorted id order, so what depends on the
	// order is the same on every start: a model several providers list maps
	// to the one with the smallest id (the direct lookup ResolveWithRouting
	// falls back to when no routing target is healthy), as an org's own
	// providers are chosen (server orgRouteFor), and its routing targets are
	// in id order.
	names := make([]string, 0, len(cfg.Providers))
	for name := range cfg.Providers {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		pcfg := cfg.Providers[name]
		// Apply provider presets (auto-fill base_url, api_format from type).
		applyProviderPreset(&pcfg)
		if strings.EqualFold(pcfg.APIFormat, "cohere") && isCohereCompatURL(pcfg.BaseURL) {
			pcfg.APIFormat = "openai"
		}
		if !slices.Contains(providerFormats, pcfg.APIFormat) {
			r.skipped[name] = true
			slog.Warn("skipping provider with unsupported api_format", "provider", name, "api_format", pcfg.APIFormat)
			continue
		}

		// Apply optimized defaults for local/self-hosted providers, then the
		// concurrency defaults and the gateway-wide queue wait.
		applyLocalDefaults(&pcfg)
		applyConcurrencyDefaults(&pcfg, cfg.ProviderDefaults.QueueTimeout)

		// Auto-discover models if list is empty and discovery is enabled.
		if discovered := autoDiscoverModels(name, &pcfg); len(discovered) > 0 {
			pcfg.Models = append(pcfg.Models, discovered...)
		}

		p, err := createProvider(name, operatorProviderConfig(pcfg))
		if err != nil {
			return nil, fmt.Errorf("creating provider %q: %w", name, err)
		}
		r.providers[name] = p
		r.configs[name] = pcfg
		if pcfg.Managed {
			r.managed[name] = ManagedProvider{
				ID:         name,
				Type:       pcfg.Type,
				CatalogURL: config.JoinEndpoint(strings.TrimRight(pcfg.BaseURL, "/"), pcfg.EffectiveAPIPathPrefix(), "/v1/models"),
				Priority:   pcfg.Priority,
			}
		}

		attrs := []any{"name", name, "format", pcfg.APIFormat, "base_url", models.RedactCredentials(pcfg.BaseURL)}
		if pcfg.Managed {
			attrs = append(attrs, "managed", true)
		}
		if IsLocalProvider(pcfg) {
			attrs = append(attrs, "local", true)
		}
		slog.Info("provider registered", attrs...)

		// Register models from provider config: a model a provider with a
		// smaller id already lists stays with that provider.
		for _, model := range pcfg.Models {
			if _, listed := r.modelMap[model]; !listed {
				r.modelMap[model] = name
			}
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

var providerFormats = []string{"openai", "anthropic", "gemini", "google", "bedrock", "cohere", "azure", APIFormatSystemOne, apiFormatTypeSafe, "deepgram", "cartesia", "twelvelabs"}

func createProvider(name string, cfg config.ProviderConfig) (Provider, error) {
	if strings.EqualFold(cfg.APIFormat, "cohere") && isCohereCompatURL(cfg.BaseURL) {
		cfg.APIFormat = "openai"
	}
	switch cfg.APIFormat {
	case "openai":
		if cfg.DecisionProxy == nil && cfg.DecisionDialContext == nil && cfg.Proxy == nil && cfg.DialContext == nil {
			cfg.DecisionProxy = decisionProxy
		}
		return openai.New(name, cfg)
	case "anthropic":
		return anthropic.New(name, cfg)
	case "gemini", "google":
		return newGemini(name, cfg)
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
	case "twelvelabs":
		return twelvelabs.New(name, cfg)
	default:
		return nil, fmt.Errorf("unsupported api_format %q (supported: openai, anthropic, gemini, bedrock, cohere, azure, systemone, deepgram, cartesia, twelvelabs)", cfg.APIFormat)
	}
}

// newGemini is the adapter for Google's APIs. A Vertex AI provider also gets the
// adapters for the other models that Vertex AI serves. Without them, for a header
// they cannot send, it still serves Gemini.
func newGemini(name string, cfg config.ProviderConfig) (Provider, error) {
	p, err := gemini.New(name, cfg)
	if err != nil {
		return nil, err
	}
	err = p.ServePartners(cfg,
		func(id string, cfg config.ProviderConfig) (gemini.PartnerAdapter, error) {
			return anthropic.New(id, cfg)
		},
		func(id string, cfg config.ProviderConfig) (gemini.PartnerAdapter, error) { return openai.New(id, cfg) })
	if err != nil {
		slog.Warn("this Vertex AI provider serves Gemini models only", "provider", name, "error", err)
	}
	return p, nil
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

// ServedByPrefix reports whether a "<provider>/<model>" id goes to the
// gateway's provider that its first segment names. One that is routed or mapped
// under its whole name goes where that says (resolveWithRouting).
func (r *Registry) ServedByPrefix(model string) bool {
	id, _, ok := strings.Cut(model, "/")
	if !ok {
		return false
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	if _, ok := r.providers[id]; !ok || (r.router != nil && r.router.TargetCount(model) > 0) {
		return false
	}
	mapped, ok := r.modelMap[model]
	return !ok || mapped == id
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

// IsManaged reports whether id is a managed provider.
func (r *Registry) IsManaged(id string) bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	_, ok := r.managed[id]
	return ok
}

// ManagedProviders returns the managed providers, sorted by ID.
func (r *Registry) ManagedProviders() []ManagedProvider {
	r.mu.RLock()
	defer r.mu.RUnlock()
	out := make([]ManagedProvider, 0, len(r.managed))
	for _, mp := range r.managed {
		out = append(out, mp)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}

// ResolveManaged finds the managed provider that serves model and the model
// ID to send it. In order: a model the config maps to a managed provider; a
// model in a managed provider's catalog (inCatalog); "<managed id>/<model>",
// sent upstream as <model>. ok is false when no managed provider serves it.
func (r *Registry) ResolveManaged(model string, inCatalog func(providerID, model string) bool) (p Provider, upstreamModel string, ok bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	if len(r.managed) == 0 {
		return nil, "", false
	}
	if id, found := r.modelMap[model]; found {
		if _, managed := r.managed[id]; managed {
			return r.providers[id], model, true
		}
	}
	if inCatalog != nil {
		for _, id := range r.sortedManagedIDs() {
			if inCatalog(id, model) {
				return r.providers[id], model, true
			}
		}
	}
	if idx := strings.Index(model, "/"); idx > 0 && idx < len(model)-1 {
		if _, managed := r.managed[model[:idx]]; managed {
			return r.providers[model[:idx]], model[idx+1:], true
		}
	}
	return nil, "", false
}

// ServesByName reports whether one of the gateway's own providers takes
// model by its name: a provider's config lists it, or it is
// "<provider>/<model>" with the ID of a provider that is not managed (a
// managed provider serves what its catalogue lists). Unlike
// ResolveWithRouting it never falls back to a lone provider, so a name no
// provider lists is not served.
func (r *Registry) ServesByName(model string) bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	if _, ok := r.modelMap[model]; ok {
		return true
	}
	if idx := strings.Index(model, "/"); idx > 0 {
		id := model[:idx]
		_, exists := r.providers[id]
		_, managed := r.managed[id]
		return exists && !managed
	}
	return false
}

func (r *Registry) sortedManagedIDs() []string {
	ids := make([]string, 0, len(r.managed))
	for id := range r.managed {
		ids = append(ids, id)
	}
	effectivePriority := func(id string) int {
		if p := r.managed[id].Priority; p > 0 {
			return p
		}
		return math.MaxInt
	}
	sort.Slice(ids, func(i, j int) bool {
		pi, pj := effectivePriority(ids[i]), effectivePriority(ids[j])
		if pi != pj {
			return pi < pj
		}
		return ids[i] < ids[j]
	})
	return ids
}

// ResolveResult contains the resolved provider and optional routing metadata.
type ResolveResult struct {
	Provider      Provider
	StrategyName  string // Non-empty if routing was used
	ModelOverride string // Non-empty if model should be overridden for this provider
	// Routed is set when a routing.targets entry chose the provider:
	// ModelOverride is then that target's model_override, a model the
	// request is sent as in place of the one it named (OME-1005), not the
	// provider-prefix form of the same model.
	Routed bool
	// ModelMapAfterRouting is set when model had routing targets that could
	// not serve it and the direct model_map entry was resolved instead.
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
	return r.resolveWithRouting(model, "", false, nil)
}

// ResolveWithPreferredProvider finds the provider for a model, preferring
// preferredProvider (e.g. sticky prompt_cache_key affinity) when it is healthy
// and eligible, before falling back to the normal routing strategy.
func (r *Registry) ResolveWithPreferredProvider(model, preferredProvider string) (*ResolveResult, error) {
	return r.resolveWithRouting(model, preferredProvider, false, nil)
}

// ResolveKnownWithRouting is ResolveWithRouting for a caller served only
// catalogue or configured models: a "<provider>/<model>" match, or the only
// configured provider, serves a model only when that provider lists it (its
// configured or discovered models) or known reports it for that provider
// (the catalogue). Any other name is not found. Router targets and the model
// map resolve as in ResolveWithRouting. known may be nil (no catalogue).
func (r *Registry) ResolveKnownWithRouting(model string, known func(providerID, model string) bool) (*ResolveResult, error) {
	return r.resolveWithRouting(model, "", true, known)
}

// ResolveKnownWithPreferredProvider is ResolveKnownWithRouting with sticky
// provider preference (e.g. prompt_cache_key affinity).
func (r *Registry) ResolveKnownWithPreferredProvider(model, preferredProvider string, known func(providerID, model string) bool) (*ResolveResult, error) {
	return r.resolveWithRouting(model, preferredProvider, true, known)
}

// knowsModel reports whether provider id lists one of names or known has one
// of them for it. The caller holds r.mu.
func (r *Registry) knowsModel(id string, known func(providerID, model string) bool, names ...string) bool {
	for _, name := range names {
		if slices.Contains(r.modelProviders[name], id) || (known != nil && known(id, name)) {
			return true
		}
	}
	return false
}

// KnowsModel reports whether provider id serves model for a caller served
// only catalogue or configured models (ResolveKnownWithRouting's rule) when
// the caller has already chosen id: id lists model or known has it for id,
// or model_map sends model to id. A name prefixed "<id>/" is also checked
// without that prefix. known may be nil (no catalogue).
func (r *Registry) KnowsModel(id, model string, known func(providerID, model string) bool) bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	if mapped, ok := r.modelMap[model]; ok && mapped == id {
		return true
	}
	names := []string{model}
	if rest, ok := strings.CutPrefix(model, id+"/"); ok && rest != "" {
		names = append(names, rest)
	}
	return r.knowsModel(id, known, names...)
}

func modelNotFound(model string) error {
	apiErr := models.ErrNotFound("model_not_found",
		fmt.Sprintf("model %q not found in any configured provider. Configure model_map or use 'provider/model' format.", model))
	apiErr.NotServed = true
	return apiErr
}

func (r *Registry) resolveWithRouting(model, preferredProvider string, knownOnly bool, known func(providerID, model string) bool) (*ResolveResult, error) {
	r.mu.RLock()
	defer r.mu.RUnlock()

	// Try routing first if the model has routing targets. A single target
	// routes too: it can name the provider and the model_override to send.
	if r.router != nil && r.router.TargetCount(model) > 0 {
		var (
			routingResult *routing.RoutingResult
			err           error
		)

		_, explicitModelRequested := r.modelMap[model]
		if preferredProvider != "" {
			routingResult, err = r.router.SelectPreferred(model, preferredProvider, nil)
		} else if explicitModelRequested {
			routingResult, err = r.router.SelectExactModel(model)
		} else {
			routingResult, err = r.router.Select(model)
		}
		if err == nil {
			if p, ok := r.providers[routingResult.Target.ProviderID]; ok {
				return &ResolveResult{
					Provider:      p,
					StrategyName:  routingResult.StrategyName,
					ModelOverride: routingResult.Target.ModelOverride,
					Routed:        true,
				}, nil
			}
			return nil, models.ErrInternal(fmt.Sprintf("routed to provider %q but not found", routingResult.Target.ProviderID))
		}

		if !explicitModelRequested {
			return nil, models.ErrServiceUnavailable(err.Error())
		}
	}

	// Direct lookup.
	if providerID, ok := r.modelMap[model]; ok {
		if p, ok := r.providers[providerID]; ok {
			return &ResolveResult{Provider: p}, nil
		}
		return nil, models.ErrInternal(fmt.Sprintf("provider %q configured for model %q but not found", providerID, model))
	}

	// Try prefix match: "openai/gpt-4o" → provider "openai", model "gpt-4o".
	if idx := strings.Index(model, "/"); idx > 0 {
		providerID := model[:idx]
		if p, ok := r.providers[providerID]; ok {
			if knownOnly && !r.knowsModel(providerID, known, model[idx+1:], model) {
				return nil, modelNotFound(model)
			}
			return &ResolveResult{Provider: p, ModelOverride: r.prefixUpstreamModel(providerID, p, model)}, nil
		}
	}

	// If only one provider is configured, use it as default.
	if len(r.providers) == 1 && len(r.skipped) == 0 {
		for id, p := range r.providers {
			if knownOnly && !r.knowsModel(id, known, model, ResolveModelName(model)) {
				return nil, modelNotFound(model)
			}
			return &ResolveResult{Provider: p}, nil
		}
	}

	return nil, modelNotFound(model)
}

// prefixUpstreamModel is the model a "<provider>/<model>" match is routed
// with, "" when the request keeps the model as it named it. An adapter that
// drops the "<provider>/" segment itself (UpstreamModelNamer) is routed with
// the id it sends, so what the request carries is what reaches the host:
// eligibility and catalogue lookups judge that id, and a native pass-through
// body, which no adapter cuts, names it. An adapter that sends its model as
// it is (the OpenAI adapter) is routed with the id behind the prefix when the
// provider lists that one and not the whole name: some hosts have the
// provider's name in ids of their own ("groq/compound-mini"), and Perplexity
// has them for one of its APIs only, so it gets every id whole. A managed
// provider, whose model id is cut by ResolveManaged, keeps the id as named. An
// id that still holds a "/" after the
// cut (a Bedrock inference-profile ARN) also keeps it: the adapter cuts its
// first segment on every call, so the id must reach it with that segment
// still on, and the host gets it cut exactly once (orgModelFor in the server
// package keeps the same rule). The caller holds r.mu.
func (r *Registry) prefixUpstreamModel(providerID string, p Provider, model string) string {
	if _, managed := r.managed[providerID]; managed {
		return ""
	}
	namer, ok := p.(UpstreamModelNamer)
	if !ok {
		if o, ok := p.(*openai.Provider); ok && o.KeepsModelPrefix() {
			return ""
		}
		listed := strings.TrimPrefix(model, providerID+"/")
		if slices.Contains(r.modelProviders[listed], providerID) && !slices.Contains(r.modelProviders[model], providerID) {
			return listed
		}
		return ""
	}
	bare := namer.UpstreamModelName(model)
	if bare == model || namer.UpstreamModelName(bare) != bare {
		return ""
	}
	return bare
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
		cfg.MaxConcurrent = admission.LocalMaxConcurrent
	}
	if cfg.ConnPoolSize == 0 {
		cfg.ConnPoolSize = admission.LocalConnPoolSize
	}
}

// applyConcurrencyDefaults fills what cfg leaves unset (zero) of an instance's
// upstream concurrency: max_concurrent and conn_pool_size, 10 for a local or
// self-hosted provider and 1024 for a remote one, and queue_timeout, the
// gateway-wide queueTimeout (provider_defaults.queue_timeout; when that is
// unset too, admission applies its 5s). A value the config states always
// wins. Every instance is built through it: config.yaml providers, their key
// rotations (built from the resolved config) and org instances.
func applyConcurrencyDefaults(cfg *config.ProviderConfig, queueTimeout time.Duration) {
	maxConcurrent, poolSize := admission.DefaultMaxConcurrent, admission.DefaultConnPoolSize
	if IsLocalProvider(*cfg) {
		maxConcurrent, poolSize = admission.LocalMaxConcurrent, admission.LocalConnPoolSize
	}
	if cfg.MaxConcurrent == 0 {
		cfg.MaxConcurrent = maxConcurrent
	}
	if cfg.ConnPoolSize == 0 {
		cfg.ConnPoolSize = poolSize
	}
	if cfg.QueueTimeout == 0 {
		cfg.QueueTimeout = queueTimeout
	}
}

// autoDiscoverModels calls GET /v1/models to discover available models from a provider.
// Returns discovered model IDs, or nil if discovery is disabled or fails.
var (
	autoDiscoverTransportMu sync.RWMutex
	autoDiscoverTransport   http.RoundTripper
)

// SetAutoDiscoverTransport overrides the HTTP transport used by
// autoDiscoverModels when a provider config has no custom DialContext.
// Returns a cleanup function that restores the previous transport.
func SetAutoDiscoverTransport(rt http.RoundTripper) func() {
	autoDiscoverTransportMu.Lock()
	prev := autoDiscoverTransport
	autoDiscoverTransport = rt
	autoDiscoverTransportMu.Unlock()
	return func() {
		autoDiscoverTransportMu.Lock()
		autoDiscoverTransport = prev
		autoDiscoverTransportMu.Unlock()
	}
}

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
	if cfg.DialContext != nil {
		if base, ok := http.DefaultTransport.(*http.Transport); ok {
			tr := base.Clone()
			tr.DialContext = cfg.DialContext
			client.Transport = tr
		} else {
			client.Transport = &http.Transport{DialContext: cfg.DialContext}
		}
	} else {
		autoDiscoverTransportMu.RLock()
		tr := autoDiscoverTransport
		autoDiscoverTransportMu.RUnlock()
		if tr != nil {
			client.Transport = tr
		}
	}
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
	if err := answer.Decode(resp.Body, common.MaxModelListBytes, &body); err != nil {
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

// RotationCandidate builds, without registering it, an instance of the
// config.yaml provider id that authenticates with key instead of its
// configured one, for a key rotation to validate the key on before it is
// applied. It also returns the provider's api_format and models. The caller
// closes the instance.
func (r *Registry) RotationCandidate(id, key string) (p Provider, apiFormat string, models []string, err error) {
	r.mu.RLock()
	pcfg, ok := r.configs[id]
	r.mu.RUnlock()
	if !ok {
		return nil, "", nil, fmt.Errorf("provider %q is not a config.yaml provider", id)
	}
	pcfg.APIKey = key
	p, err = createProvider(id, pcfg)
	if err != nil {
		return nil, "", nil, err
	}
	return p, pcfg.APIFormat, append([]string(nil), pcfg.Models...), nil
}

// RotateProviderKey rebuilds the config.yaml provider id from its config with
// key and swaps it in, under the registry lock: every lookup from then on
// returns the new instance, so every new upstream call (a retry included,
// since each attempt looks the provider up) sends key. A call already in
// flight finishes on the instance it holds. It returns that previous
// instance, which the caller closes once its drain period has passed.
func (r *Registry) RotateProviderKey(id, key string) (Provider, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	pcfg, ok := r.configs[id]
	if !ok {
		return nil, fmt.Errorf("provider %q is not a config.yaml provider", id)
	}
	old, ok := r.providers[id]
	if !ok {
		return nil, fmt.Errorf("provider %q is not registered", id)
	}
	pcfg.APIKey = key
	p, err := createProvider(id, pcfg)
	if err != nil {
		return nil, err
	}
	r.providers[id] = p
	r.configs[id] = pcfg
	if usableAsKey(old) {
		r.retired[old] = id
	}
	return old, nil
}

// CurrentInstance returns the instance that serves p's provider now when p is
// one a key rotation replaced (through any number of later rotations), and p
// unchanged otherwise: the current instance, an org's own provider (built
// apart from the registry with the org's key), a rotation candidate, nil.
// Work that captured an instance and runs later, such as an async job queued
// before a promote, calls it when it starts, so it sends the key in force
// then and never a rotated-out one, while an org's key stays the org's.
func (r *Registry) CurrentInstance(p Provider) Provider {
	if !usableAsKey(p) {
		return p
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	id, ok := r.retired[p]
	if !ok {
		return p
	}
	if cur, ok := r.providers[id]; ok {
		return cur
	}
	return p
}

// usableAsKey reports whether p can be a map key: every provider this
// registry builds is a pointer, but RegisterProvider takes any Provider, and
// a map lookup with an uncomparable dynamic type panics.
func usableAsKey(p Provider) bool {
	return p != nil && reflect.TypeOf(p).Comparable()
}

// Unrestricted is where a resolution of a model with nothing excluded would
// go when the model has routing targets.
type Unrestricted struct {
	Picks  []string
	Lookup string
}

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

func operatorProviderConfig(cfg config.ProviderConfig) config.ProviderConfig {
	cfg.AllowAmbientGoogleAuth = true
	return cfg
}

// UnrestrictedResolution reports where ResolveForScope(model, nil, independent)
// would go when model has routing targets.
func (r *Registry) UnrestrictedResolution(model string, independent func(string) bool) (picks []string, lookup string) {
	router, explicitModelRequested := r.routerFor(model)
	if router == nil {
		return nil, ""
	}
	u := r.unrestrictedFrom(router.Snapshot(model), explicitModelRequested, model, independent)
	return u.Picks, u.Lookup
}

// ResolveExcluding retains the model's routing semantics while skipping refused providers.
func (r *Registry) ResolveExcluding(model string, excluded map[string]bool) (*ResolveResult, error) {
	return r.ResolveForScope(model, excluded, nil)
}

// ResolveForScopeWithUnrestricted is ResolveForScope together with, when
// excluded is not empty, where the resolution of model with nothing excluded
// would go.
func (r *Registry) ResolveForScopeWithUnrestricted(model string, excluded map[string]bool, independent func(string) bool) (*ResolveResult, Unrestricted, error) {
	router, explicitModelRequested := r.routerFor(model)
	var snap routing.TargetSnapshot
	if router != nil {
		snap = router.Snapshot(model)
	}
	independent = askOnceEach(independent)
	result, err := r.resolveFrom(router, explicitModelRequested, snap, model, excluded, independent, false, nil)
	var u Unrestricted
	if router != nil && len(excluded) > 0 {
		u = r.unrestrictedFrom(snap, explicitModelRequested, model, independent)
	}
	return result, u, err
}

func (r *Registry) unrestrictedFrom(snap routing.TargetSnapshot, explicitModelRequested bool, model string, independent func(string) bool) Unrestricted {
	r.mu.RLock()
	lookup, _, _ := r.mappedProvider(model)
	r.mu.RUnlock()
	return Unrestricted{Picks: snap.Pickable(explicitModelRequested, independent), Lookup: lookup}
}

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
	return r.resolveFrom(router, explicitModelRequested, snap, model, excluded, independent, false, nil)
}

// ResolveKnownForScope is ResolveForScope under ResolveKnownWithRouting's
// catalogue-only rule: a "<provider>/<model>" match or the only configured
// provider serves only a model that provider lists or known has for it.
// Router targets and model_map entries are unchanged.
func (r *Registry) ResolveKnownForScope(model string, excluded map[string]bool, independent func(string) bool, known func(providerID, model string) bool) (*ResolveResult, error) {
	router, explicitModelRequested := r.routerFor(model)
	var snap routing.TargetSnapshot
	if router != nil {
		snap = router.Snapshot(model)
	}
	return r.resolveFrom(router, explicitModelRequested, snap, model, excluded, independent, true, known)
}

// ErrOnlyExcludedServe is in the error of a resolution when only providers that
// its caller excluded serve the model.
var ErrOnlyExcludedServe = errors.New("only excluded providers serve the model")

func (r *Registry) resolveFrom(router *routing.Router, explicitModelRequested bool, snap routing.TargetSnapshot, model string, excluded map[string]bool, independent func(string) bool, knownOnly bool, known func(providerID, model string) bool) (*ResolveResult, error) {
	if router != nil && snap.Len() > 0 {
		routingResult, err := router.SelectFromSnapshot(snap, excluded, explicitModelRequested, independent)
		if err == nil {
			if p, ok := r.GetProvider(routingResult.Target.ProviderID); ok {
				return &ResolveResult{
					Provider:      p,
					StrategyName:  routingResult.StrategyName,
					ModelOverride: routingResult.Target.ModelOverride,
					Routed:        true,
				}, nil
			}
			return nil, models.ErrInternal(fmt.Sprintf("routed to provider %q but not found", routingResult.Target.ProviderID))
		}

		if !explicitModelRequested {
			return nil, models.ErrServiceUnavailable(err.Error())
		}
	}

	r.mu.RLock()
	defer r.mu.RUnlock()
	if providerID, p, ok := r.mappedProvider(model); ok {
		routed := router != nil && snap.Len() > 0
		if p != nil && !excluded[providerID] {
			return &ResolveResult{Provider: p, ModelMapAfterRouting: routed}, nil
		}
		for _, altID := range r.modelProviders[model] {
			if excluded[altID] {
				continue
			}
			if altP, exists := r.providers[altID]; exists {
				return &ResolveResult{Provider: altP, ModelMapAfterRouting: routed}, nil
			}
		}
		if p != nil && snap.DownExcept(excluded, explicitModelRequested) {
			return nil, models.ErrServiceUnavailable(fmt.Sprintf("all providers for model %q are unavailable", model))
		}
		if p != nil {
			return nil, errors.Join(models.ErrInternal(fmt.Sprintf("no provider that may serve model %q is configured", model)), ErrOnlyExcludedServe)
		}
		return nil, models.ErrInternal(fmt.Sprintf("provider %q configured for model %q but not found", r.modelMap[model], model))
	}

	if idx := strings.Index(model, "/"); idx > 0 {
		providerID := model[:idx]
		if p, ok := r.providers[providerID]; ok && !excluded[providerID] {
			if knownOnly && !r.knowsModel(providerID, known, model[idx+1:], model) {
				return nil, modelNotFound(model)
			}
			return &ResolveResult{Provider: p, ModelOverride: r.prefixUpstreamModel(providerID, p, model)}, nil
		}
	}

	if len(r.providers) == 1 && len(r.skipped) == 0 {
		for id, p := range r.providers {
			if !excluded[id] {
				if knownOnly && !r.knowsModel(id, known, model, ResolveModelName(model)) {
					return nil, modelNotFound(model)
				}
				return &ResolveResult{Provider: p}, nil
			}
		}
	}

	return nil, modelNotFound(model)
}
