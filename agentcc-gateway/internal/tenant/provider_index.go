package tenant

import (
	"slices"
	"strings"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
)

// orgProviderIndex caches precomputed lowercased custom provider names for an
// org so per-request budget checks match custom prefixes in O(1) without
// allocating. It is stored on tenant.Store alongside redactors rather than on
// OrgConfig so OrgConfig stays a pure value struct for reflect.DeepEqual and
// JSON round-trips.
type orgProviderIndex struct {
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
		return emptyOrgProviderIndex
	}
	slices.Sort(custom)
	return &orgProviderIndex{
		lower:           lower,
		customProviders: custom,
		matcher: func(prefix string) bool {
			_, ok := lower[strings.ToLower(prefix)]
			return ok
		},
	}
}

func (s *Store) providerIndexFor(orgID string) *orgProviderIndex {
	if s == nil || orgID == "" {
		return emptyOrgProviderIndex
	}
	s.mu.RLock()
	cached, hit := s.providerIndexes[orgID]
	s.mu.RUnlock()
	if hit {
		return cached
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if cached, hit := s.providerIndexes[orgID]; hit {
		return cached
	}
	cfg := s.configDataLocked(orgID)
	var idx *orgProviderIndex
	if cfg == nil {
		idx = emptyOrgProviderIndex
	} else {
		idx = buildOrgProviderIndex(cfg.Providers)
	}
	s.providerIndexes[orgID] = idx
	return idx
}

// CustomProviderIndex returns the cached case-insensitive O(1) custom provider
// matcher and sorted custom provider prefixes for orgID.
func (s *Store) CustomProviderIndex(orgID string) (func(string) bool, []string) {
	idx := s.providerIndexFor(orgID)
	return idx.matcher, idx.customProviders
}

// CustomProviderMatcher returns the cached case-insensitive O(1) custom
// provider matcher for orgID, or nil when the org has no custom providers.
func (s *Store) CustomProviderMatcher(orgID string) func(string) bool {
	return s.providerIndexFor(orgID).matcher
}

// CustomProviderPrefixes returns the cached sorted custom provider connection
// prefixes for orgID.
func (s *Store) CustomProviderPrefixes(orgID string) []string {
	return s.providerIndexFor(orgID).customProviders
}

// CustomProviderMatcher builds a case-insensitive matcher directly from cfg.
// Hot paths with a tenant.Store should prefer Store.CustomProviderMatcher.
func (cfg *OrgConfig) CustomProviderMatcher() func(string) bool {
	if cfg == nil || len(cfg.Providers) == 0 {
		return nil
	}
	return buildOrgProviderIndex(cfg.Providers).matcher
}

// CustomProviderPrefixes returns the sorted custom provider connection names
// from cfg. Hot paths with a tenant.Store should prefer Store.CustomProviderPrefixes.
func (cfg *OrgConfig) CustomProviderPrefixes() []string {
	if cfg == nil || len(cfg.Providers) == 0 {
		return nil
	}
	return buildOrgProviderIndex(cfg.Providers).customProviders
}
