package tenant

import (
	"slices"
	"strings"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// orgProviderIndex caches precomputed lowercased custom provider names for an
// OrgConfig so per-request budget checks match custom prefixes in O(1) without
// allocating.
type orgProviderIndex struct {
	providerCount   int
	lower           map[string]struct{}
	customProviders []string
	matcher         func(string) bool
}

var emptyOrgProviderIndex = &orgProviderIndex{}

func buildOrgProviderIndex(providers map[string]*ProviderConfig) *orgProviderIndex {
	if len(providers) == 0 {
		return emptyOrgProviderIndex
	}
	var (
		lower      map[string]struct{}
		customSeen map[string]struct{}
		custom     []string
	)
	for name := range providers {
		if name == "" || strings.ContainsRune(name, '/') {
			continue
		}
		l := strings.ToLower(name)
		if budgetpkg.IsKnownModelProvider(l) {
			continue
		}
		if lower == nil {
			lower = make(map[string]struct{}, len(providers))
			customSeen = make(map[string]struct{}, len(providers))
		}
		lower[l] = struct{}{}
		if _, dup := customSeen[name]; !dup {
			customSeen[name] = struct{}{}
			custom = append(custom, name)
		}
		if l != name {
			if _, dup := customSeen[l]; !dup {
				customSeen[l] = struct{}{}
				custom = append(custom, l)
			}
		}
	}
	if len(lower) == 0 {
		return &orgProviderIndex{providerCount: len(providers)}
	}
	slices.Sort(custom)
	return &orgProviderIndex{
		providerCount:   len(providers),
		lower:           lower,
		customProviders: custom,
		matcher: func(prefix string) bool {
			_, ok := lower[strings.ToLower(prefix)]
			return ok
		},
	}
}

func (idx *orgProviderIndex) matches(providers map[string]*ProviderConfig) bool {
	if idx == nil || idx.providerCount != len(providers) {
		return false
	}
	for name := range providers {
		if name == "" || strings.ContainsRune(name, '/') {
			continue
		}
		l := strings.ToLower(name)
		if budgetpkg.IsKnownModelProvider(l) {
			continue
		}
		if _, ok := idx.lower[l]; !ok || !slices.Contains(idx.customProviders, name) {
			return false
		}
	}
	return true
}

// indexProviders populates cfg.providerIndex in place while retaining cfg's
// pointer identity for ordinary store callers.
func indexProviders(cfg *OrgConfig) *OrgConfig {
	if cfg == nil {
		return nil
	}
	if !cfg.providerIndex.matches(cfg.Providers) {
		cfg.providerIndex = buildOrgProviderIndex(cfg.Providers)
	}
	return cfg
}

// CustomProviderMatcher returns a case-insensitive O(1) predicate matching any
// custom (non-built-in) provider connection name configured on cfg, or nil when
// cfg configures none.
func (cfg *OrgConfig) CustomProviderMatcher() func(string) bool {
	if cfg == nil || len(cfg.Providers) == 0 {
		return nil
	}
	if cfg.providerIndex != nil {
		return cfg.providerIndex.matcher
	}
	return buildOrgProviderIndex(cfg.Providers).matcher
}

// CustomProviderPrefixes returns the sorted, deduplicated custom provider
// prefixes configured on cfg (including lowercased forms of mixed-case names),
// or nil when cfg configures none. Callers must not mutate the returned slice.
func (cfg *OrgConfig) CustomProviderPrefixes() []string {
	if cfg == nil || len(cfg.Providers) == 0 {
		return nil
	}
	if cfg.providerIndex != nil {
		return cfg.providerIndex.customProviders
	}
	return buildOrgProviderIndex(cfg.Providers).customProviders
}
