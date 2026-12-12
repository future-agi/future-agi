package capability

import (
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// RotatingCredentials is the managed-key source behind a config reload. The
// keys are the operator's own providers.<vendor> entries (the same server-side
// secret config as managed model provider keys); nothing here is a new secret
// store, and no key is ever in org config.
//
// Reload swaps the operator's entries: calls that start after it use the new
// key. The keys a reload replaced stay in memory only for the overlap, so a
// call still in flight with the old key settles; EndOverlap drops them.
type RotatingCredentials struct {
	mu       sync.RWMutex
	operator map[string]config.ProviderConfig
	retired  map[string][]string // vendor -> replaced keys, held for the overlap
}

// NewRotatingCredentials returns a source holding operator.
func NewRotatingCredentials(operator map[string]config.ProviderConfig) *RotatingCredentials {
	return &RotatingCredentials{operator: operator, retired: map[string][]string{}}
}

// Reload replaces the operator's provider entries. A vendor whose key changed
// keeps its previous key, retired, until EndOverlap.
func (r *RotatingCredentials) Reload(operator map[string]config.ProviderConfig) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for vendor, old := range r.operator {
		if old.APIKey != "" && operator[vendor].APIKey != old.APIKey {
			r.retired[vendor] = append(r.retired[vendor], old.APIKey)
		}
	}
	r.operator = operator
}

// EndOverlap drops every retired key: after it, only the current keys are in
// memory.
func (r *RotatingCredentials) EndOverlap() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.retired = map[string][]string{}
}

// HeldKeys is every key the source holds for vendor: the current one first,
// then any retired one still in its overlap.
func (r *RotatingCredentials) HeldKeys(vendor string) []string {
	r.mu.RLock()
	defer r.mu.RUnlock()
	var out []string
	if k := r.operator[vendor].APIKey; k != "" {
		out = append(out, k)
	}
	return append(out, r.retired[vendor]...)
}

func (r *RotatingCredentials) config() ConfigCredentials {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return ConfigCredentials{Operator: r.operator}
}

// BYOK implements Credentials.
func (r *RotatingCredentials) BYOK(org *tenant.OrgConfig, vendor string) (Credential, BYOKState) {
	return r.config().BYOK(org, vendor)
}

// Managed implements Credentials.
func (r *RotatingCredentials) Managed(vendor string) (Credential, bool) {
	return r.config().Managed(vendor)
}
