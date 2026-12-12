package tenant

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"log/slog"
	"sort"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// Store is a thread-safe in-memory store for per-org gateway configurations.
// It maps organization IDs to their merged OrgConfig. All methods are safe
// for concurrent use.
type Store struct {
	metadataWarnings map[string]bool
	mu               sync.RWMutex
	configs          map[string]*OrgConfig
	configHash       map[string][32]byte // SHA-256 of serialized config per org
	onChange         func(orgID string)  // optional callback fired when an org config changes

	// redactors caches the per-org privacy.Redactor built from configs.
	// It lives here rather than in the plugins that use it so that every
	// path which changes a config also drops the stale redactor — a missed
	// invalidation would mean redacting with an org's previous patterns
	// after it tightened them.
	//
	// Guarded by mu, like configs. A separately synchronized cache is not
	// enough: a build that reads a config, loses the CPU, and stores after an
	// invalidation has already run caches a redactor older than the store.
	redactors map[string]*privacy.Redactor
}

// NewStore creates a new empty tenant config store.
func NewStore() *Store {
	return &Store{
		configs:          make(map[string]*OrgConfig),
		metadataWarnings: make(map[string]bool),
		configHash:       make(map[string][32]byte),
		redactors:        make(map[string]*privacy.Redactor),
	}
}

// SetOnChange registers a callback that is invoked (outside the lock) for
// each org whose config was added, updated, or removed by MergeBulk. This is
// used to evict downstream caches (e.g., OrgProviderCache).
//
// Set, Delete and LoadBulk do not invoke it. Their only production callers,
// the admin handlers (server/admin_orgs.go), invoke the same change callback
// themselves after the write, and LoadBulk returns the orgs it removed so
// that its caller can.
func (s *Store) SetOnChange(fn func(orgID string)) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.onChange = fn
}

// Get returns the org config for the given org ID, or nil if not found.
func (s *Store) Get(orgID string) *OrgConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.configs[orgID]
}

// GetWithHash returns the org config together with the hash of its content,
// read under one lock, and whether the org has a config at all. Every write
// (Set, Delete, LoadBulk, MergeBulk) keeps the hash in step with the config,
// so the hash changes whenever the content does, and an equal copy written by
// MergeBulk keeps it.
func (s *Store) GetWithHash(orgID string) (*OrgConfig, [32]byte, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	cfg, ok := s.configs[orgID]
	return cfg, s.configHash[orgID], ok
}

// Set upserts the org config for the given org ID.
// Updates the config hash so MergeBulk detects no false change on next sync.
// It fires no onChange; the caller notifies (see SetOnChange).
func (s *Store) Set(orgID string, cfg *OrgConfig) {
	s.mu.Lock()
	clear(s.metadataWarnings)
	s.configs[orgID] = cfg
	s.configHash[orgID] = hashConfig(cfg)
	delete(s.redactors, orgID)
	s.mu.Unlock()
}

// Delete removes the org config for the given org ID.
// It fires no onChange; the caller notifies (see SetOnChange).
func (s *Store) Delete(orgID string) {
	s.mu.Lock()
	clear(s.metadataWarnings)
	delete(s.configs, orgID)
	delete(s.configHash, orgID)
	delete(s.redactors, orgID)
	s.mu.Unlock()
}

// GetAll returns a copy of all org configs.
func (s *Store) GetAll() map[string]*OrgConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	result := make(map[string]*OrgConfig, len(s.configs))
	for k, v := range s.configs {
		result[k] = v
	}
	return result
}

// Count returns the number of org configs in the store.
func (s *Store) Count() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.configs)
}

// LoadBulk replaces all configs in the store with the provided map.
// Used for initial sync from the control plane on startup.
//
// The config hashes are replaced too, as Set and Delete keep them: a loaded
// org gets the hash of its new config and a dropped org loses its hash. A
// later MergeBulk then compares against what the store really holds, so a
// sync that brings back the config from before this load is a change and
// fires onChange.
//
// It returns the ids of the orgs it removed (held before, absent from
// configs), sorted. They are read under the same lock as the swap, so an org
// written just before the load is in the list and one written just after it
// is not: that write's own caller notifies for it.
func (s *Store) LoadBulk(configs map[string]*OrgConfig) (removed []string) {
	// Hashing serializes every config, so it runs before the write lock, as in MergeBulk.
	hashes := make(map[string][32]byte, len(configs))
	for orgID, cfg := range configs {
		hashes[orgID] = hashConfig(cfg)
	}

	s.mu.Lock()
	clear(s.metadataWarnings)
	defer s.mu.Unlock()
	for orgID := range s.configs {
		if _, kept := configs[orgID]; !kept {
			removed = append(removed, orgID)
		}
	}
	sort.Strings(removed)
	s.configs = make(map[string]*OrgConfig, len(configs))
	for k, v := range configs {
		s.configs[k] = v
	}
	s.configHash = hashes
	// LoadBulk replaces every config and deliberately fires no onChange, so
	// nothing downstream would otherwise learn these redactors are stale.
	clear(s.redactors)
	return removed
}

// MergeBulk merges successfully parsed org configs into the store.
//   - Orgs in parsedConfigs are added or updated.
//   - Orgs present in the control plane response (allOrgIDs) but NOT in
//     parsedConfigs failed to parse here — their existing store entries are
//     preserved.
//   - Orgs in the store that are NOT in allOrgIDs were removed from the control
//     plane — they are deleted from the store.
//
// Fires the onChange callback for each org that was added, updated, or removed.
func (s *Store) MergeBulk(parsedConfigs map[string]*OrgConfig, allOrgIDs map[string]struct{}) {
	s.mergeBulk(parsedConfigs, allOrgIDs, nil)
}

// mergeBulk is MergeBulk for a sync whose response also lists the orgs the
// control plane could not build (unbuilt, each also in allOrgIDs). The entry
// of each of those the store holds is replaced by a copy without providers,
// marked unbuilt (see OrgConfig.Unbuilt): the org keeps its other settings,
// but not credentials it may since have deleted or rotated. The entry it
// replaces is not modified, since a request may still be reading it. An
// unbuilt org the store does not hold gets no entry, and one that also has a
// parsed config takes that config. A later sync or admin write with a config
// that could be built replaces the copy.
func (s *Store) mergeBulk(parsedConfigs map[string]*OrgConfig, allOrgIDs map[string]struct{}, unbuilt []string) {
	// Hashing serializes every config, so it runs before the write lock every request's Get waits on.
	hashes := make(map[string][32]byte, len(parsedConfigs))
	for orgID, cfg := range parsedConfigs {
		hashes[orgID] = hashConfig(cfg)
	}

	s.mu.Lock()
	clear(s.metadataWarnings)

	// Track orgs that actually changed so we can fire onChange outside the lock.
	var changed []string

	// Remove orgs no longer present in the control plane response.
	for orgID := range s.configs {
		if _, inResponse := allOrgIDs[orgID]; !inResponse {
			delete(s.configs, orgID)
			delete(s.configHash, orgID)
			changed = append(changed, orgID)
		}
	}

	// Upsert configs. Only mark as changed if the config content differs
	// (compared via SHA-256 of JSON serialization).
	for orgID, cfg := range parsedConfigs {
		newHash := hashes[orgID]
		if oldHash, exists := s.configHash[orgID]; !exists || oldHash != newHash {
			changed = append(changed, orgID)
		}
		s.configs[orgID] = cfg
		s.configHash[orgID] = newHash
	}

	// Each copy is made from the entry it replaces, so it is built and hashed
	// under the lock. Few orgs are unbuilt at once.
	for _, orgID := range unbuilt {
		old := s.configs[orgID]
		if _, parsed := parsedConfigs[orgID]; parsed || old == nil || old.unbuilt {
			continue
		}
		suspended := *old
		suspended.Providers = nil
		suspended.unbuilt = true
		newHash := hashConfig(&suspended)
		if oldHash, exists := s.configHash[orgID]; !exists || oldHash != newHash {
			changed = append(changed, orgID)
		}
		s.configs[orgID] = &suspended
		s.configHash[orgID] = newHash
	}

	for _, orgID := range changed {
		delete(s.redactors, orgID)
	}

	cb := s.onChange
	s.mu.Unlock()

	// Fire onChange outside the lock to avoid deadlocks with downstream caches.
	if cb != nil {
		for _, orgID := range changed {
			cb(orgID)
		}
	}
}

// Redactor returns the privacy redactor for an org, or nil when the org has no
// privacy config or none is enabled. Built on first use and cached until the
// org's config changes.
//
// Every sink that exports request or response content must redact through this
// — the request-log webhook and exported trace spans alike — or one of them
// becomes a way around a privacy policy the operator configured.
func (s *Store) Redactor(orgID string) *privacy.Redactor {
	if s == nil || orgID == "" {
		return nil
	}
	s.mu.RLock()
	cached, hit := s.redactors[orgID]
	enabled := redactionEnabled(s.configs[orgID])
	s.mu.RUnlock()
	if hit {
		return cached
	}
	// Nothing to build, so nothing to cache either — orgs without privacy
	// stay off the write lock entirely.
	if !enabled {
		return nil
	}

	// The build holds the write lock: releasing it to compile the patterns is
	// what lets an invalidation slip in front of the store below.
	s.mu.Lock()
	defer s.mu.Unlock()
	if r, ok := s.redactors[orgID]; ok {
		return r
	}
	cfg := s.configs[orgID]
	if !redactionEnabled(cfg) {
		return nil // disabled while this call was waiting for the lock
	}

	patterns := make([]privacy.PatternConfig, 0, len(cfg.Privacy.Patterns))
	for _, pat := range cfg.Privacy.Patterns {
		if pat != nil && pat.Pattern != "" {
			patterns = append(patterns, privacy.PatternConfig{Name: pat.Name, Pattern: pat.Pattern})
		}
	}

	mode := cfg.Privacy.Mode
	if mode == "" {
		mode = privacy.ModePatterns
	}
	redactor := privacy.New(mode, patterns)
	s.redactors[orgID] = redactor
	return redactor
}

// redactionEnabled reports whether a config asks for any redaction at all.
func redactionEnabled(cfg *OrgConfig) bool {
	return cfg != nil && cfg.Privacy != nil && cfg.Privacy.Enabled
}

// hashConfig returns a SHA-256 hash of the JSON-serialized config.
// Used by MergeBulk to detect actual changes and avoid unnecessary cache evictions.
// On marshal failure, returns a unique hash based on the pointer address to
// ensure the config is treated as changed (safe fallback).
func hashConfig(cfg *OrgConfig) [32]byte {
	data, err := json.Marshal(cfg)
	if err != nil {
		// Marshal failed — return a unique hash so this config is always
		// treated as "changed" and the onChange callback fires.
		return sha256.Sum256([]byte(fmt.Sprintf("unmarshalable-%p-%d", cfg, time.Now().UnixNano())))
	}
	return sha256.Sum256(data)
}

// GetProviderConfig returns the provider config for a specific provider
// from an org's config. Returns nil if the org has no config or the
// provider is not configured.
func (s *Store) GetProviderConfig(orgID, providerName string) *ProviderConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	cfg := s.configs[orgID]
	if cfg == nil || cfg.Providers == nil {
		return nil
	}
	return cfg.Providers[providerName]
}

// MetadataSchema returns only the org's synced schema; it never borrows another org's.
func (s *Store) MetadataSchema(orgID string) *MetadataSchema {
	if s == nil {
		return nil
	}
	s.mu.RLock()
	if cfg := s.configs[orgID]; cfg != nil && cfg.MetadataSchema != nil {
		schema := cfg.MetadataSchema
		s.mu.RUnlock()
		return schema
	}
	warned := s.metadataWarnings[orgID]
	s.mu.RUnlock()
	if warned {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	// Config may have synced while acquiring the write lock.
	if cfg := s.configs[orgID]; cfg != nil && cfg.MetadataSchema != nil {
		return cfg.MetadataSchema
	}
	if !s.metadataWarnings[orgID] {
		slog.Warn("metadata enforcement is off because the organization schema has not synced", "org_id", orgID)
		if s.metadataWarnings == nil {
			s.metadataWarnings = make(map[string]bool)
		}
		s.metadataWarnings[orgID] = true
	}
	return nil
}
