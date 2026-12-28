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

// GetWithProviderIndex returns the org config alongside its cached O(1)
// case-insensitive custom provider matcher and sorted custom provider prefixes
// under one store lock acquisition, preventing config and provider index from
// tearing across concurrent config pushes.
func (s *Store) GetWithProviderIndex(orgID string) (*OrgConfig, func(string) bool, []string) {
	if s == nil || orgID == "" {
		return nil, nil, nil
	}
	s.mu.RLock()
	cfg := s.configCopyLocked(orgID)
	if cfg == nil {
		s.mu.RUnlock()
		return nil, nil, nil
	}
	idx, hit := s.providerIndexes[orgID]
	s.mu.RUnlock()
	if hit {
		return cfg, idx.matcher, idx.customProviders
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	cfg = s.configCopyLocked(orgID)
	if cfg == nil {
		return nil, nil, nil
	}
	idx, hit = s.providerIndexes[orgID]
	if !hit {
		data := s.configDataLocked(orgID)
		if data == nil {
			idx = emptyOrgProviderIndex
		} else {
			idx = buildOrgProviderIndex(data.Providers)
		}
		s.providerIndexes[orgID] = idx
	}
	return cfg, idx.matcher, idx.customProviders
}
