package routing

import (
	"fmt"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ProviderLockResolver validates and resolves provider lock requests.
// Immutable after creation — safe for concurrent use.
type ProviderLockResolver struct {
	enabled bool
	allowed map[string]bool // nil = all allowed
	denied  map[string]bool
}

// NewProviderLockResolver creates a resolver from config.
func NewProviderLockResolver(cfg config.ProviderLockConfig) *ProviderLockResolver {
	enabled := cfg.Enabled

	var allowed map[string]bool
	if len(cfg.AllowedProviders) > 0 {
		allowed = make(map[string]bool, len(cfg.AllowedProviders))
		for _, p := range cfg.AllowedProviders {
			allowed[p] = true
		}
	}

	denied := make(map[string]bool, len(cfg.DenyProviders))
	for _, p := range cfg.DenyProviders {
		denied[p] = true
	}

	return &ProviderLockResolver{
		enabled: enabled,
		allowed: allowed,
		denied:  denied,
	}
}

// IsEnabled returns true if provider locking is active.
func (r *ProviderLockResolver) IsEnabled() bool {
	return r != nil && r.enabled
}

// ExtractLock checks request headers and metadata for a provider lock target.
// Returns empty string if no lock is present.
func (r *ProviderLockResolver) ExtractLock(rc *models.RequestContext, header http.Header) string {
	// Header takes priority, including when explicitly sent empty.
	if vals := header.Values("x-agentcc-provider-lock"); len(vals) > 0 {
		return strings.TrimSpace(vals[0])
	}
	// Metadata fallback.
	if v, ok := rc.Metadata["provider_lock"]; ok {
		return strings.TrimSpace(v)
	}
	return ""
}

// Validate checks if the lock target is allowed by access control rules.
func (r *ProviderLockResolver) Validate(lockTarget string) error {
	return r.ValidateForOrg(lockTarget, nil, nil)
}

// ValidateForOrg enforces global and organization deny lists, then requires the
// lock target to satisfy both the global allow list (when configured) and any
// nonempty organization allow list. Organization settings can only narrow
// operator policy. Organization entries are patterns (matchesLockPattern); the
// global lists match exactly.
func (r *ProviderLockResolver) ValidateForOrg(lockTarget string, orgAllowed, orgDenied []string) error {
	if r.denied[lockTarget] || matchesAnyLockPattern(orgDenied, lockTarget) {
		return fmt.Errorf("provider %q is in the deny list and cannot be locked to", lockTarget)
	}
	if r.allowed != nil && !r.allowed[lockTarget] {
		return fmt.Errorf("provider %q is not in the allowed providers list", lockTarget)
	}
	if len(orgAllowed) > 0 && !matchesAnyLockPattern(orgAllowed, lockTarget) {
		return fmt.Errorf("provider %q is not in the allowed providers list", lockTarget)
	}
	return nil
}
