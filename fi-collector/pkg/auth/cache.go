package auth

import (
	"crypto/sha256"
	"encoding/hex"
	"sync"
	"sync/atomic"
	"time"
)

// CacheKey computes a sha256 hash of apiKey+secretKey for use as a cache key.
func CacheKey(apiKey, secretKey string) string {
	h := sha256.Sum256([]byte(apiKey + ":" + secretKey))
	return hex.EncodeToString(h[:])
}

// keyFingerprintLen is the number of hex characters KeyFingerprint keeps.
const keyFingerprintLen = 12

// KeyFingerprint is a short, non-reversible name for an API key that log
// lines may carry: the first 12 hex characters of sha256(apiKey). Only the API
// key is hashed, never the secret, so one key has one fingerprint whatever
// secret is sent with it. An empty key has no fingerprint (""). An operator
// finds the key with
// left(encode(sha256(convert_to(api_key, 'UTF8')), 'hex'), 12) = '<key_fp>'.
func KeyFingerprint(apiKey string) string {
	if apiKey == "" {
		return ""
	}
	h := sha256.Sum256([]byte(apiKey))
	return hex.EncodeToString(h[:])[:keyFingerprintLen]
}

type cacheEntry struct {
	result            *ResolveResult
	apiKeyID          string
	fetchedAt         time.Time
	lastRevokeCheckMs atomic.Int64
}

func (e *cacheEntry) isFresh(ttl time.Duration) bool {
	return time.Since(e.fetchedAt) < ttl
}

func (e *cacheEntry) isWarm(warmTTL time.Duration) bool {
	return time.Since(e.fetchedAt) < warmTTL
}

// cache stores valid auth results only. Invalid keys are never cached
// — they always hit PG (deduplicated by singleflight). This prevents
// unbounded memory growth from scanners sending random keys.
type cache struct {
	m                 sync.Map
	ttl               time.Duration
	warmTTL           time.Duration
	generations       [64]keyGeneration
	apiKeyGenerations [64]keyGeneration
	apiKeyIndexMu     sync.Mutex
	apiKeyKeys        map[string]map[string]struct{}
	projectGenMu      sync.Mutex
	orgProjectGen     map[string]uint64
	globalProjectGen  uint64
}

type projectEpoch struct {
	org    uint64
	global uint64
}

func newCache(ttl, warmTTL time.Duration) *cache {
	return &cache{ttl: ttl, warmTTL: warmTTL}
}

// get returns the cached entry and a status:
//   - "fresh" — valid, serve immediately
//   - "warm"  — stale but within warm window, serve + trigger background refresh
//   - "miss"  — not found or expired past warm window
func (c *cache) get(key string) (*cacheEntry, string) {
	val, ok := c.m.Load(key)
	if !ok {
		return nil, "miss"
	}
	e := val.(*cacheEntry)

	if e.isFresh(c.ttl) {
		return e, "fresh"
	}
	if e.isWarm(c.warmTTL) {
		return e, "warm"
	}
	// An expired observation must not evict a concurrent fresh replacement.
	if c.m.CompareAndDelete(key, e) {
		c.removeAPIKeyIndex(e.apiKeyID, key)
	}
	return nil, "miss"
}

// peek is get without side effects: an expired entry is reported as a miss
// but left for get to remove.
func (c *cache) peek(key string) (*cacheEntry, string) {
	val, ok := c.m.Load(key)
	if !ok {
		return nil, "miss"
	}
	e := val.(*cacheEntry)
	switch {
	case e.isFresh(c.ttl):
		return e, "fresh"
	case e.isWarm(c.warmTTL):
		return e, "warm"
	}
	return nil, "miss"
}

func (c *cache) putPositive(key string, result *ResolveResult) {
	c.putPositiveWithAPIKeyID(key, "", result)
}

func (c *cache) putPositiveWithAPIKeyID(key, apiKeyID string, result *ResolveResult) {
	now := time.Now()
	e := &cacheEntry{
		result:    result,
		apiKeyID:  apiKeyID,
		fetchedAt: now,
	}
	e.lastRevokeCheckMs.Store(now.UnixMilli())
	c.m.Store(key, e)
	if apiKeyID != "" {
		c.apiKeyIndexMu.Lock()
		if c.apiKeyKeys == nil {
			c.apiKeyKeys = make(map[string]map[string]struct{})
		}
		if c.apiKeyKeys[apiKeyID] == nil {
			c.apiKeyKeys[apiKeyID] = make(map[string]struct{})
		}
		c.apiKeyKeys[apiKeyID][key] = struct{}{}
		c.apiKeyIndexMu.Unlock()
	}
}

func (c *cache) removeAPIKeyIndex(apiKeyID, ck string) {
	if c == nil || apiKeyID == "" {
		return
	}
	c.apiKeyIndexMu.Lock()
	if set := c.apiKeyKeys[apiKeyID]; set != nil {
		delete(set, ck)
		if len(set) == 0 {
			delete(c.apiKeyKeys, apiKeyID)
		}
	}
	c.apiKeyIndexMu.Unlock()
}

func (c *cache) addProjects(key string, projects map[string]string) {
	val, ok := c.m.Load(key)
	if !ok {
		return
	}
	e := val.(*cacheEntry)
	if e.result == nil {
		return
	}
	e.result.SetProjects(projects)
}

// projectEntry requires the exact authenticated result and a live cache entry.
// Expiry is lazy, so loading sync.Map directly would accept an expired result
// whenever no other request happened to evict it during project persistence.
func (c *cache) projectEntry(key string, expected *ResolveResult) *cacheEntry {
	if c == nil || key == "" || expected == nil || expected.OrgID == "" || expected.WorkspaceID == "" {
		return nil
	}
	e, _ := c.get(key)
	if e == nil || e.result != expected {
		return nil
	}
	return e
}

// addProjectsScoped merges only into the exact result this request authenticated
// with. Even a same-scope refresh must be retried: a stale lookup may not update
// a replacement authentication result or resurrect an invalidated cache entry.
func (c *cache) addProjectsScoped(key string, expected *ResolveResult, projects map[string]string) bool {
	e := c.projectEntry(key, expected)
	if e == nil || !expected.SetProjectsInWorkspace(expected.WorkspaceID, projects) {
		return false
	}
	// Confirm that the same live entry survived the merge. Never store it back:
	// revocation, expiry or refresh may have happened during the merge.
	return c.projectEntry(key, expected) == e
}

// addTypedProjectsScoped mirrors the projects of each name by trace_type into
// a cache entry under the same scope check as addProjectsScoped.
func (c *cache) addTypedProjectsScoped(key string, expected *ResolveResult, typed map[string]map[string]string) bool {
	e := c.projectEntry(key, expected)
	if e == nil || !expected.SetTypedProjectsInWorkspace(expected.WorkspaceID, typed) {
		return false
	}
	return c.projectEntry(key, expected) == e
}

// addProjectTypesScoped mirrors project trace_types into a cache entry under
// the same scope check as addProjectsScoped.
func (c *cache) addProjectTypesScoped(key string, expected *ResolveResult, types map[string]string) bool {
	e := c.projectEntry(key, expected)
	if e == nil || !expected.SetProjectTypesInWorkspace(expected.WorkspaceID, types) {
		return false
	}
	return c.projectEntry(key, expected) == e
}

// addProjectPIIRedactionScoped mirrors project PII redaction settings into a
// cache entry under the same scope check as addProjectsScoped.
func (c *cache) addProjectPIIRedactionScoped(key string, expected *ResolveResult, settings map[string]bool) bool {
	e := c.projectEntry(key, expected)
	if e == nil || !expected.SetProjectPIIRedactionInWorkspace(expected.WorkspaceID, settings) {
		return false
	}
	return c.projectEntry(key, expected) == e
}

func (c *cache) projectEpoch(orgID string) projectEpoch {
	if c == nil {
		return projectEpoch{}
	}
	c.projectGenMu.Lock()
	defer c.projectGenMu.Unlock()
	return projectEpoch{
		org:    c.orgProjectGen[orgID],
		global: c.globalProjectGen,
	}
}

func (c *cache) projectEpochMatchesLocked(orgID string, epoch projectEpoch) bool {
	return c.orgProjectGen[orgID] == epoch.org && c.globalProjectGen == epoch.global
}

func (c *cache) projectEpochMatches(orgID string, epoch projectEpoch) bool {
	if c == nil {
		return false
	}
	c.projectGenMu.Lock()
	defer c.projectGenMu.Unlock()
	return c.projectEpochMatchesLocked(orgID, epoch)
}

// publishForProjectEpoch runs apply and verifies the cache entry only while the
// organization's project generation (and legacy global fallback generation) still
// match epoch. Because invalidateProjectIDs acquires projectGenMu around both the
// generation bump and eviction, an in-flight lookup from before an invalidation
// cannot repopulate a deleted or mutated project.
func (c *cache) publishForProjectEpoch(key string, expected *ResolveResult, epoch projectEpoch, apply func() bool) bool {
	if c == nil || expected == nil {
		return false
	}
	c.projectGenMu.Lock()
	defer c.projectGenMu.Unlock()
	if !c.projectEpochMatchesLocked(expected.OrgID, epoch) {
		return false
	}
	e := c.projectEntry(key, expected)
	if e == nil {
		return false
	}
	if apply != nil && !apply() {
		return false
	}
	return c.projectEntry(key, expected) == e
}

// invalidateProjectIDs advances the project generation (for orgID when known,
// or globally for legacy org-less payloads) and drops every name mapped to any
// id in projectIDs from matching cached entries. Returns entries touched.
func (c *cache) invalidateProjectIDs(orgID string, projectIDs []string) int {
	if c == nil {
		return 0
	}
	ids := make([]string, 0, len(projectIDs))
	for _, pid := range projectIDs {
		if pid != "" {
			ids = append(ids, pid)
		}
	}
	if len(ids) == 0 && orgID == "" {
		return 0
	}
	c.projectGenMu.Lock()
	defer c.projectGenMu.Unlock()
	if orgID != "" {
		if c.orgProjectGen == nil {
			c.orgProjectGen = make(map[string]uint64)
		}
		c.orgProjectGen[orgID]++
	} else {
		c.globalProjectGen++
	}
	if len(ids) == 0 {
		return 0
	}
	touched := 0
	c.m.Range(func(_, val any) bool {
		e, ok := val.(*cacheEntry)
		if !ok || e.result == nil {
			return true
		}
		if orgID != "" && e.result.OrgID != orgID {
			return true
		}
		entryTouched := false
		for _, pid := range ids {
			if e.result.DeleteProjectByID(pid) {
				entryTouched = true
			}
		}
		if entryTouched {
			touched++
		}
		return true
	})
	return touched
}

// evictProjectID drops every name mapped to projectID from all cached entries
// so the next ingest re-resolves it from PG. Returns entries touched.
func (c *cache) evictProjectID(projectID string) int {
	if projectID == "" {
		return 0
	}
	return c.invalidateProjectIDs("", []string{projectID})
}
