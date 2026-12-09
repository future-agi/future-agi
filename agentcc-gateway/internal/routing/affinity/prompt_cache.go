package affinity

import (
	"sync"
	"time"
)

// DefaultPromptCacheTTL is the default sticky routing lifetime for a
// prompt_cache_key pin (matches provider prompt-cache warmth windows).
const DefaultPromptCacheTTL = 15 * time.Minute

// DefaultPromptCacheEntries bounds the in-memory sticky prompt_cache_key table.
const DefaultPromptCacheEntries = 50_000

// DefaultMaxPromptCacheKeyLen caps key length inside the store as defense-in-depth.
const DefaultMaxPromptCacheKeyLen = 256

const defaultMaxPromptCacheTenants = 4_096

// PromptCacheStore keeps sticky provider affinity for OpenAI Responses API and
// Chat Completions requests carrying a prompt_cache_key. Each tenant (orgID) is
// isolated in its own bounded LRU partition so one noisy tenant can NEVER evict
// another tenant's sticky provider routes.
type PromptCacheStore struct {
	mu           sync.RWMutex
	tenants      map[string]*LRU[string]
	perTenantCap int
	maxTenants   int
	ttl          time.Duration
	now          func() time.Time
}

// NewPromptCacheStore returns a tenant-partitioned, bounded, thread-safe
// prompt_cache_key affinity store.
func NewPromptCacheStore(maxEntries int, ttl time.Duration, now func() time.Time) *PromptCacheStore {
	if maxEntries <= 0 {
		maxEntries = DefaultPromptCacheEntries
	}
	if ttl <= 0 {
		ttl = DefaultPromptCacheTTL
	}
	if now == nil {
		now = time.Now
	}
	// Partition capacity per tenant so a single tenant cannot exhaust the whole
	// cache or evict other tenants' pins.
	perTenant := maxEntries / 8
	if maxEntries <= 1024 {
		perTenant = maxEntries
	}
	if perTenant < 1 {
		perTenant = 1
	}
	maxTenants := defaultMaxPromptCacheTenants
	if maxEntries > 0 && maxEntries/perTenant > maxTenants {
		maxTenants = maxEntries / perTenant
	}
	return &PromptCacheStore{
		tenants:      make(map[string]*LRU[string]),
		perTenantCap: perTenant,
		maxTenants:   maxTenants,
		ttl:          ttl,
		now:          now,
	}
}

func normalizeTenantPartition(orgID string) string {
	if orgID == "" {
		return "\x00default"
	}
	return orgID
}

func promptCacheEntryKey(model, cacheKey string) string {
	if len(cacheKey) > DefaultMaxPromptCacheKeyLen {
		cacheKey = cacheKey[:DefaultMaxPromptCacheKeyLen]
	}
	return model + "\x00" + cacheKey
}

func (s *PromptCacheStore) tenantLRU(orgID string, create bool) *LRU[string] {
	partition := normalizeTenantPartition(orgID)
	s.mu.RLock()
	lru := s.tenants[partition]
	s.mu.RUnlock()
	if lru != nil || !create {
		return lru
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if lru = s.tenants[partition]; lru != nil {
		return lru
	}
	if len(s.tenants) >= s.maxTenants {
		// Prune any empty tenant partitions first before rejecting/recycling.
		for k, existing := range s.tenants {
			if existing.Len() == 0 {
				delete(s.tenants, k)
			}
		}
		if len(s.tenants) >= s.maxTenants {
			return nil
		}
	}
	lru = NewLRU[string](s.perTenantCap, s.now)
	s.tenants[partition] = lru
	return lru
}

// Get returns the pinned provider ID for (orgID, model, cacheKey), if still fresh.
func (s *PromptCacheStore) Get(orgID, model, cacheKey string) (string, bool) {
	if s == nil || cacheKey == "" {
		return "", false
	}
	lru := s.tenantLRU(orgID, false)
	if lru == nil {
		return "", false
	}
	return lru.Get(promptCacheEntryKey(model, cacheKey))
}

// Set pins providerID for (orgID, model, cacheKey) for the store's TTL within
// orgID's isolated LRU partition.
func (s *PromptCacheStore) Set(orgID, model, cacheKey, providerID string) {
	if s == nil || cacheKey == "" || providerID == "" {
		return
	}
	lru := s.tenantLRU(orgID, true)
	if lru == nil {
		return
	}
	lru.Set(promptCacheEntryKey(model, cacheKey), providerID, s.ttl)
}

// Delete removes the pin for (orgID, model, cacheKey).
func (s *PromptCacheStore) Delete(orgID, model, cacheKey string) {
	if s == nil || cacheKey == "" {
		return
	}
	lru := s.tenantLRU(orgID, false)
	if lru == nil {
		return
	}
	lru.Delete(promptCacheEntryKey(model, cacheKey))
}
