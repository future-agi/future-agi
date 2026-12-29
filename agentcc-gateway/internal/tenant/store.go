package tenant

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"log/slog"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// Store is a thread-safe in-memory store for per-org gateway configurations.
// It maps organization IDs to their merged OrgConfig. All methods are safe
// for concurrent use.
type Store struct {
	initialSyncComplete atomic.Bool
	orgConfigsLoaded    atomic.Bool // see OrgConfigsLoaded
	syncMu              sync.Mutex  // one control-plane load at a time (SyncFromControlPlane)
	syncOversize        bool        // the last load was above orgSyncWarnBytes; guarded by syncMu
	syncMaxBytes        int         // the most bytes of one load (SetOrgSyncMaxBytes); guarded by syncMu
	metadataWarnings    map[string]bool
	mu                  sync.RWMutex
	configs             map[string]*storedConfig
	self                *Store
	native              atomic.Pointer[tenantLifecycle]
	nativeReady         bool                         // guarded by Gate and mu when bound
	touched             bool                         // any ordinary mutation precludes later binding
	configHash          map[string][32]byte          // SHA-256 of serialized config per org
	onChange            func(orgID string)           // optional callback fired when an org config changes
	observers           map[*configObserver]struct{} // synchronous lifecycle invalidation; guarded by mu

	// onUsageState is what OnUsageState set; guarded by syncMu.
	onUsageState func(ctx context.Context, mark string)

	// settings answers SettingsReady for an org without a config here.
	settings settingsState

	// redactors caches the per-org privacy.Redactor built from configs.
	// It lives here rather than in the plugins that use it so that every
	// path which changes a config also drops the stale redactor — a missed
	// invalidation would mean redacting with an org's previous patterns
	// after it tightened them.
	//
	// Guarded by mu, like configs. A separately synchronized cache is not
	// enough: a build that reads a config, loses the CPU, and stores after an
	// invalidation has already run caches a redactor older than the store.
	redactors       map[string]*privacy.Redactor
	providerIndexes map[string]*orgProviderIndex

	// Pushes (Set, Delete, LoadBulk) are numbered: gen is the last number
	// given, pushedGen the number of the last push that set or deleted each
	// org, loadedGen that of the last LoadBulk. A control-plane sync takes
	// Generation before it reads the bulk endpoint and hands it to
	// MergeFetched, which leaves alone what was pushed after it: the control
	// plane pushes from inside the transaction that saves a config, so a bulk
	// read that ran while the push arrived can answer with the org's previous
	// config, or without the org. Guarded by mu.
	gen       uint64
	pushedGen map[string]uint64
	loadedGen uint64
}

// NewStore creates a new empty tenant config store.
func NewStore() *Store {
	s := &Store{
		syncMaxBytes:     config.DefaultOrgSyncMaxBytes,
		configs:          make(map[string]*storedConfig),
		metadataWarnings: make(map[string]bool),
		configHash:       make(map[string][32]byte),
		redactors:        make(map[string]*privacy.Redactor),
		providerIndexes:  make(map[string]*orgProviderIndex),
		pushedGen:        make(map[string]uint64),
	}
	s.self = s
	return s
}

// SetOrgSyncMaxBytes sets the most bytes of org configs that one control-plane
// load may read. NewStore sets config.DefaultOrgSyncMaxBytes; main sets
// config's EffectiveOrgSyncMaxBytes.
func (s *Store) SetOrgSyncMaxBytes(n int) {
	s.syncMu.Lock()
	defer s.syncMu.Unlock()
	s.syncMaxBytes = n
}

// OnUsageState sets what every control-plane load calls with the mark that the
// control plane keeps in the Redis it writes usage pauses to
// (usageStateHeader), empty when it sent none. Call before the first load.
func (s *Store) OnUsageState(fn func(ctx context.Context, mark string)) {
	s.syncMu.Lock()
	defer s.syncMu.Unlock()
	s.onUsageState = fn
}

// Generation is the number of the last push (Set, Delete or LoadBulk). A
// control-plane sync reads it before it fetches the bulk configs and passes
// it to MergeFetched.
func (s *Store) Generation() uint64 {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.gen
}

// pushed numbers a push of orgID. Callers hold mu.
func (s *Store) pushed(orgID string) {
	s.gen++
	s.pushedGen[orgID] = s.gen
	s.notifyLocked(orgID)
}

// SetOnChange registers the unlocked, changed-MergeFetched-only callback.
// Set/Delete/LoadBulk use synchronous observers, not this callback.
func (s *Store) SetOnChange(fn func(orgID string)) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.onChange = fn
}

// Get returns the org config for the given org ID, or nil if not found.
func (s *Store) Get(orgID string) *OrgConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.configCopyLocked(orgID)
}

// GetWithHash returns the org config, its content hash, and whether the org is
// present in the store.
func (s *Store) GetWithHash(orgID string) (*OrgConfig, [32]byte, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	sc, ok := s.configs[orgID]
	if !ok || sc == nil || !sc.present {
		return nil, [32]byte{}, false
	}
	return s.configCopyLocked(orgID), s.configHash[orgID], true
}

// isStaleConfigPush reports whether incoming is older than existing. PushedAt,
// when the control plane last saved or activated that version, decides first: a
// rollback activates a lower version later than the one it replaces. The version
// decides when the times are equal or one cannot be read. Unversioned configs
// (Version <= 0 or missing Meta on either side) are never treated as stale so
// mixed-version deploys stay compatible.
func isStaleConfigPush(existing, incoming *OrgConfig) bool {
	if existing == nil || existing.Meta == nil || existing.Meta.Version <= 0 {
		return false
	}
	if incoming == nil || incoming.Meta == nil || incoming.Meta.Version <= 0 {
		return false
	}
	existingAt, errA := time.Parse(time.RFC3339Nano, existing.Meta.PushedAt)
	incomingAt, errB := time.Parse(time.RFC3339Nano, incoming.Meta.PushedAt)
	if errA == nil && errB == nil && !incomingAt.Equal(existingAt) {
		return incomingAt.Before(existingAt)
	}
	return incoming.Meta.Version < existing.Meta.Version
}

// Set updates the config for a single org, ignoring stale versioned pushes.
func (s *Store) Set(orgID string, cfg *OrgConfig) error {
	_, err := s.SetReturningApplied(orgID, cfg)
	return err
}

// SetReturningApplied is Set that also reports whether cfg was stored: false
// with a nil error means the store keeps a newer config of the org.
// It updates the config hash so MergeBulk detects no false change on next sync.
func (s *Store) SetReturningApplied(orgID string, cfg *OrgConfig) (bool, error) {
	if life := s.mutationLifecycle(); life != nil {
		return s.setNative(life, orgID, cfg)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if cur, ok := s.configs[orgID]; ok && cur.present && isStaleConfigPush(cur.ordinary, cfg) {
		return false, nil
	}
	s.setLocked(orgID, cfg)
	return true, nil
}

func (s *Store) setLocked(orgID string, cfg *OrgConfig) {
	clear(s.metadataWarnings)
	s.configs[orgID] = &storedConfig{present: true, ordinary: cfg}
	s.configHash[orgID] = hashConfig(cfg)
	delete(s.redactors, orgID)
	delete(s.providerIndexes, orgID)
	s.pushed(orgID)
}

// addFetched stores the config of one org that has none here, fetched from the
// control plane after push number fetchedAt (Generation). What came for the org
// since then stays as it is: a config, or a push that deleted it. It is numbered
// like a push, so a load that began before leaves it alone (MergeFetched), and
// fires the onChange callback like a load.
func (s *Store) addFetched(orgID string, cfg *OrgConfig, fetchedAt uint64) error {
	cameSince := func() bool {
		entry := s.configs[orgID]
		return entry != nil && entry.present || s.loadedGen > fetchedAt || s.pushedGen[orgID] > fetchedAt
	}
	if life := s.mutationLifecycle(); life != nil {
		_, err := s.putNative(life, orgID, cfg, []string{orgID}, cameSince)
		return err
	}
	s.mu.Lock()
	if cameSince() {
		s.mu.Unlock()
		return nil
	}
	s.setLocked(orgID, cfg)
	cb := s.onChange
	s.mu.Unlock()
	if cb != nil {
		cb(orgID)
	}
	return nil
}

// Delete removes the org config for the given org ID.
func (s *Store) Delete(orgID string) error {
	if life := s.mutationLifecycle(); life != nil {
		return s.deleteNative(life, orgID)
	}
	s.mu.Lock()
	clear(s.metadataWarnings)
	delete(s.configs, orgID)
	delete(s.configHash, orgID)
	delete(s.redactors, orgID)
	delete(s.providerIndexes, orgID)
	s.pushed(orgID)
	s.mu.Unlock()
	return nil
}

// GetAll returns a copy of all org configs.
func (s *Store) GetAll() map[string]*OrgConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	result := make(map[string]*OrgConfig, len(s.configs))
	for k, v := range s.configs {
		if v.present {
			result[k] = s.configCopyLocked(k)
		}
	}
	return result
}

// Count returns the number of org configs in the store.
func (s *Store) Count() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if s.native.Load() == nil {
		return len(s.configs)
	}
	n := 0
	for _, entry := range s.configs {
		if entry.present {
			n++
		}
	}
	return n
}

// LoadBulk replaces all configs in the store with the provided map.
// Used for initial sync from the control plane on startup.
func (s *Store) LoadBulk(configs map[string]*OrgConfig) error {
	_, err := s.LoadBulkReturningRemoved(configs)
	return err
}

// LoadBulkReturningRemoved replaces all configs in the store with the provided
// map and returns the org IDs that were present before the swap and removed by
// it (sorted). Captured under the same write lock as the swap so concurrent
// writes removed by the load are never missed.
func (s *Store) LoadBulkReturningRemoved(configs map[string]*OrgConfig) ([]string, error) {
	if life := s.mutationLifecycle(); life != nil {
		// Capture removed orgs after native load via snapshot diff when lifecycle is bound.
		prev := s.GetAll()
		if err := s.loadNative(life, configs); err != nil {
			return nil, err
		}
		var removed []string
		for orgID := range prev {
			if _, ok := configs[orgID]; !ok {
				removed = append(removed, orgID)
			}
		}
		slices.Sort(removed)
		return removed, nil
	}
	s.mu.Lock()
	clear(s.metadataWarnings)
	defer s.mu.Unlock()
	previous := s.configs
	var removed []string
	for orgID := range previous {
		if _, ok := configs[orgID]; !ok {
			removed = append(removed, orgID)
		}
	}
	slices.Sort(removed)
	s.configs = make(map[string]*storedConfig, len(configs))
	s.configHash = make(map[string][32]byte, len(configs))
	for k, v := range configs {
		s.configs[k] = &storedConfig{present: true, ordinary: v}
		s.configHash[k] = hashConfig(v)
	}
	// LoadBulk replaces every config and deliberately fires no onChange, so
	// nothing downstream would otherwise learn these redactors are stale.
	clear(s.redactors)
	clear(s.providerIndexes)
	s.gen++
	s.loadedGen = s.gen
	for orgID := range previous {
		s.notifyLocked(orgID)
	}
	for orgID := range configs {
		if _, existed := previous[orgID]; !existed {
			s.notifyLocked(orgID)
		}
	}
	return removed, nil
}

// MergeBulk merges successfully parsed org configs into the store, as
// MergeFetched does for configs fetched now (it leaves no push alone).
func (s *Store) MergeBulk(parsedConfigs map[string]*OrgConfig, allOrgIDs map[string]struct{}) error {
	return s.MergeFetched(parsedConfigs, allOrgIDs, s.Generation())
}

// MergeFetched merges successfully parsed org configs, fetched from the control
// plane after push number fetchedAt (Generation), into the store.
//   - Orgs in parsedConfigs are added or updated.
//   - Orgs present in the control plane response (allOrgIDs) but NOT in
//     parsedConfigs failed to parse here or could not be built by the control
//     plane — their existing store entries are preserved.
//   - Orgs in the store that are NOT in allOrgIDs were removed from the control
//     plane — they are deleted from the store.
//   - An org pushed (Set or Delete) after fetchedAt keeps what the push left,
//     and nothing changes when a LoadBulk ran after fetchedAt: the fetch may
//     predate the push. The next sync, fetched after the push, applies the
//     control plane's state to it again.
//
// Fires the onChange callback for each org that was added, updated, or removed.
func (s *Store) MergeFetched(parsedConfigs map[string]*OrgConfig, allOrgIDs map[string]struct{}, fetchedAt uint64) error {
	if life := s.mutationLifecycle(); life != nil {
		return s.mergeNative(life, parsedConfigs, allOrgIDs, fetchedAt)
	}
	// Hashing serializes every config, so it runs before the write lock every request's Get waits on.
	hashes := make(map[string][32]byte, len(parsedConfigs))
	for orgID, cfg := range parsedConfigs {
		hashes[orgID] = hashConfig(cfg)
	}

	s.mu.Lock()
	clear(s.metadataWarnings)

	if s.loadedGen > fetchedAt {
		s.mu.Unlock()
		return nil
	}
	pushedSince := func(orgID string) bool { return s.pushedGen[orgID] > fetchedAt }

	// Track orgs that actually changed so we can fire onChange outside the lock.
	var changed []string

	// Remove orgs no longer present in the control plane response.
	for orgID := range s.configs {
		if _, inResponse := allOrgIDs[orgID]; !inResponse && !pushedSince(orgID) {
			delete(s.configs, orgID)
			delete(s.configHash, orgID)
			changed = append(changed, orgID)
		}
	}

	// Upsert configs. Only mark as changed if the config content differs
	// (compared via SHA-256 of JSON serialization).
	for orgID, cfg := range parsedConfigs {
		if pushedSince(orgID) {
			continue
		}
		newHash := hashes[orgID]
		if oldHash, exists := s.configHash[orgID]; !exists || oldHash != newHash {
			changed = append(changed, orgID)
		}
		s.configs[orgID] = &storedConfig{present: true, ordinary: cfg}
		s.configHash[orgID] = newHash
	}

	for _, orgID := range changed {
		delete(s.redactors, orgID)
		delete(s.providerIndexes, orgID)
	}

	// Pushes numbered at or before fetchedAt leave the guard: it holds a push only
	// against a sync that began before it.
	for orgID, g := range s.pushedGen {
		if g <= fetchedAt {
			delete(s.pushedGen, orgID)
		}
	}

	cb := s.onChange
	for _, orgID := range changed {
		s.notifyLocked(orgID)
	}
	s.mu.Unlock()

	// Fire onChange outside the lock to avoid deadlocks with downstream caches.
	if cb != nil {
		for _, orgID := range changed {
			cb(orgID)
		}
	}
	return nil
}

// SuspendUnbuilt replaces each listed unbuilt org's stored config with a copy
// whose Providers are cleared and unbuilt is set to true, unless the org was
// successfully parsed in parsedConfigs or pushed after fetchedAt.
func (s *Store) SuspendUnbuilt(unbuilt []string, parsedConfigs map[string]*OrgConfig, fetchedAt uint64) {
	if len(unbuilt) == 0 {
		return
	}
	s.mu.Lock()
	if s.loadedGen > fetchedAt {
		s.mu.Unlock()
		return
	}
	var changed []string
	for _, orgID := range unbuilt {
		if _, parsed := parsedConfigs[orgID]; parsed || s.pushedGen[orgID] > fetchedAt {
			continue
		}
		entry := s.configs[orgID]
		if entry == nil || !entry.present || entry.ordinary == nil || entry.ordinary.unbuilt {
			continue
		}
		suspended := *entry.ordinary
		suspended.Providers = nil
		suspended.unbuilt = true
		newHash := hashConfig(&suspended)
		if oldHash, exists := s.configHash[orgID]; !exists || oldHash != newHash {
			changed = append(changed, orgID)
		}
		s.configs[orgID] = &storedConfig{present: true, ordinary: &suspended}
		s.configHash[orgID] = newHash
	}
	for _, orgID := range changed {
		delete(s.redactors, orgID)
		delete(s.providerIndexes, orgID)
	}
	cb := s.onChange
	for _, orgID := range changed {
		s.notifyLocked(orgID)
	}
	s.mu.Unlock()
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
	enabled := redactionEnabled(s.configDataLocked(orgID))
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
	cfg := s.configDataLocked(orgID)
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
	if redactor.PatternCount() < len(patterns) {
		slog.Warn("privacy: an org redaction pattern does not compile and masks nothing", "org_id", orgID)
	}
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
	cfg := s.configCopyLocked(orgID)
	if cfg == nil || cfg.Providers == nil {
		return nil
	}
	return cfg.Providers[providerName]
}

// InitialSyncComplete is true only after a complete control-plane bulk read.
// Pushes and partially parsed lists cannot establish hosted readiness.
func (s *Store) InitialSyncComplete() bool { return s.initialSyncComplete.Load() }

// OrgConfigsLoaded reports whether a control-plane load has been applied: from
// then on the store holds the control plane's orgs. Unlike InitialSyncComplete
// it does not wait for an org whose config could not be built or parsed, so
// one broken org does not keep a gateway from serving the others. It stays
// true once set. A nil store has no org configs to load.
func (s *Store) OrgConfigsLoaded() bool { return s == nil || s.orgConfigsLoaded.Load() }

// MetadataSchema returns only the org's synced schema; it never borrows another org's.
func (s *Store) MetadataSchema(orgID string) *MetadataSchema {
	if s == nil {
		return nil
	}
	if cfg := s.Get(orgID); cfg != nil && cfg.MetadataSchema != nil {
		return cfg.MetadataSchema
	}
	s.mu.RLock()
	warned := s.metadataWarnings[orgID]
	s.mu.RUnlock()
	if warned {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	// Config may have synced while acquiring the write lock.
	if cfg := s.configCopyLocked(orgID); cfg != nil && cfg.MetadataSchema != nil {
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
