package auth

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// USDToMicros converts a USD float to microdollars (millionths of a dollar).
func USDToMicros(usd float64) int64 {
	return int64(math.Round(usd * 1_000_000))
}

// MicrosToUSD converts microdollars to USD float.
func MicrosToUSD(micros int64) float64 {
	return float64(micros) / 1_000_000
}

// APIKey represents a virtual API key.
type APIKey struct {
	ID               string            `json:"id"`
	KeyHash          string            `json:"-"`
	KeyPrefix        string            `json:"key_prefix"`
	Name             string            `json:"name"`
	Owner            string            `json:"owner"`
	Status           string            `json:"status"`   // active, revoked, expired
	KeyType          string            `json:"key_type"` // "byok" or "managed"
	Source           string            `json:"source"`   // "config" (from config.yaml) or "sync" (from control plane)
	AllowedModels    []string          `json:"allowed_models,omitempty"`
	AllowedProviders []string          `json:"allowed_providers,omitempty"`
	AllowedIPs       []string          `json:"allowed_ips,omitempty"`
	AllowedTools     []string          `json:"allowed_tools,omitempty"`
	DeniedTools      []string          `json:"denied_tools,omitempty"`
	RateLimitRPM     int               `json:"rate_limit_rpm,omitempty"`
	RateLimitTPM     int               `json:"rate_limit_tpm,omitempty"`
	Metadata         map[string]string `json:"metadata,omitempty"`
	CreatedAt        time.Time         `json:"created_at"`
	UpdatedAt        time.Time         `json:"updated_at"`
	ExpiresAt        *time.Time        `json:"expires_at,omitempty"`

	// Requests using different configuration snapshots still account to the same key.
	*keyUsage `json:"-"`

	// addedSeq and addedAt mark a key this process added with Create or
	// LoadFromHashes: the store's add sequence and its monotonic clock at the
	// insert. Both are zero for a key from config.yaml or from a full key
	// sync. Unlike CreatedAt, a sync never resets them.
	addedSeq uint64
	addedAt  time.Duration
}

type keyUsage struct {
	// lastUsedAt is updated atomically on every Authenticate call.
	lastUsedAt atomic.Pointer[time.Time] `json:"-"`

	// creditBalance stores microdollars (1 USD = 1,000,000) for managed keys.
	creditBalance atomic.Int64 `json:"-"`
}

// BalanceUSD returns the current credit balance in USD.
func (k *APIKey) BalanceUSD() float64 {
	return MicrosToUSD(k.BalanceMicros())
}

// DeductMicros atomically deducts microdollars and returns the new balance in USD.
func (k *APIKey) DeductMicros(amount int64) float64 {
	newVal := k.creditBalance.Add(-amount)
	return MicrosToUSD(newVal)
}

// AddMicros atomically adds microdollars and returns the new balance in USD.
func (k *APIKey) AddMicros(amount int64) float64 {
	newVal := k.creditBalance.Add(amount)
	return MicrosToUSD(newVal)
}

// SetBalanceMicros sets the credit balance to an exact value.
// Used to sync local state to an authoritative source (e.g. Redis).
func (k *APIKey) SetBalanceMicros(micros int64) {
	k.creditBalance.Store(micros)
}

// BalanceMicros returns the current credit balance in microdollars.
// A key built outside the store's constructors has no usage record and reads as zero.
func (k *APIKey) BalanceMicros() int64 {
	if k.keyUsage == nil {
		return 0
	}
	return k.creditBalance.Load()
}

// IsManaged returns true if this is a managed key (credits-based).
func (k *APIKey) IsManaged() bool {
	return k.KeyType == "managed"
}

// CanAccessModel checks if this key is allowed to use the given model.
func (k *APIKey) CanAccessModel(model string) bool {
	if len(k.AllowedModels) == 0 {
		return true
	}
	for _, m := range k.AllowedModels {
		if m == model {
			return true
		}
	}
	return false
}

// CanAccessProvider checks if this key is allowed to use the given provider.
func (k *APIKey) CanAccessProvider(provider string) bool {
	if len(k.AllowedProviders) == 0 {
		return true
	}
	for _, p := range k.AllowedProviders {
		if p == provider {
			return true
		}
	}
	return false
}

// IsExpired checks if the key has expired.
func (k *APIKey) IsExpired() bool {
	if k.ExpiresAt == nil {
		return false
	}
	return time.Now().After(*k.ExpiresAt)
}

// IsActive checks if the key is in a usable state.
func (k *APIKey) IsActive() bool {
	return k.Status == "active" && !k.IsExpired()
}

// GetLastUsedAt returns the last-used timestamp (may be nil if never used).
func (k *APIKey) GetLastUsedAt() *time.Time {
	if k.keyUsage == nil {
		return nil
	}
	return k.lastUsedAt.Load()
}

// configKeyIDPrefix starts the counted ids of config-file keys. Control-plane
// keys have key_ ids, counted on older gateways and random since, so the two
// namespaces never meet.
const configKeyIDPrefix = "cfg_"

// legacyConfigKeyIDPrefix is the prefix config-file keys had before they got
// their own namespace. A credit balance stored then is still keyed key_N.
const legacyConfigKeyIDPrefix = "key_"

// KeyStore manages API keys.
type KeyStore struct {
	mu      sync.RWMutex
	byHash  map[string]*APIKey // SHA-256 hash → key
	byID    map[string]*APIKey // key ID → key
	counter int

	// Key sync ordering, guarded by mu. addSeq counts the keys added with
	// Create or LoadFromHashes; pullSeq numbers key sync pulls as they start;
	// appliedPullSeq is the latest pull whose response was applied.
	addSeq         uint64
	pullSeq        uint64
	appliedPullSeq uint64

	// revocationSeq increments on every Revoke call. revokedAtSeq and
	// revokedHashes record the sequence at which an ID or hash was revoked so
	// a key sync pull started before that revocation cannot reactivate the
	// key. Guarded by mu.
	revocationSeq uint64
	revokedAtSeq  map[string]uint64
	revokedHashes map[string]uint64

	// newKeyGrace is how long a key added before a pull started is kept
	// through that pull's complete, empty response.
	newKeyGrace time.Duration

	// monoNow reads the store's monotonic clock. Tests replace it.
	monoNow func() time.Duration

	// legacyConfigIDs holds the key_N id each managed config key had before
	// config keys moved to cfg_N. It is fixed once NewKeyStore returns.
	legacyConfigIDs map[string]bool
	// legacyBalanceHeld reports whether a credit balance is still stored under
	// one of those ids. Nil when there is no shared credit store.
	legacyBalanceHeld func(id string) bool
}

// NewKeyStore creates a KeyStore from config.
func NewKeyStore(cfg config.AuthConfig) *KeyStore {
	start := time.Now()
	ks := &KeyStore{
		byHash:        make(map[string]*APIKey),
		byID:          make(map[string]*APIKey),
		revokedAtSeq:  make(map[string]uint64),
		revokedHashes: make(map[string]uint64),
		newKeyGrace:   keySyncNewKeyGrace(cfg.KeySyncNewKeyGraceSeconds),
		monoNow:       func() time.Duration { return time.Since(start) },
	}

	for _, keyCfg := range cfg.Keys {
		if keyCfg.Key == "" {
			continue
		}

		hash := HashKey(keyCfg.Key)
		prefix := keyPrefix(keyCfg.Key)

		ks.counter++
		id := fmt.Sprintf("%s%d", configKeyIDPrefix, ks.counter)

		keyType := keyCfg.KeyType
		if keyType == "" {
			keyType = "byok"
		}
		if keyType == "managed" {
			if ks.legacyConfigIDs == nil {
				ks.legacyConfigIDs = make(map[string]bool)
			}
			ks.legacyConfigIDs[fmt.Sprintf("%s%d", legacyConfigKeyIDPrefix, ks.counter)] = true
		}

		key := &APIKey{
			keyUsage:         &keyUsage{},
			ID:               id,
			KeyHash:          hash,
			KeyPrefix:        prefix,
			Name:             keyCfg.Name,
			Owner:            keyCfg.Owner,
			Status:           "active",
			KeyType:          keyType,
			Source:           "config",
			AllowedModels:    keyCfg.Models,
			AllowedProviders: keyCfg.Providers,
			AllowedIPs:       keyCfg.AllowedIPs,
			AllowedTools:     keyCfg.AllowedTools,
			DeniedTools:      keyCfg.DeniedTools,
			RateLimitRPM:     keyCfg.RateLimitRPM,
			RateLimitTPM:     keyCfg.RateLimitTPM,
			Metadata:         keyCfg.Metadata,
			CreatedAt:        time.Now(),
			UpdatedAt:        time.Now(),
		}
		if keyType == "managed" && keyCfg.CreditBalance > 0 {
			key.creditBalance.Store(USDToMicros(keyCfg.CreditBalance))
		}

		if keyCfg.ExpiresAt != "" {
			if t, err := time.Parse(time.RFC3339, keyCfg.ExpiresAt); err == nil {
				key.ExpiresAt = &t
			}
		}

		ks.byHash[hash] = key
		ks.byID[id] = key

		slog.Info("api key loaded", "name", key.Name, "prefix", key.KeyPrefix, "id", id)
	}

	return ks
}

// Authenticate looks up a key by its raw value (hashes it first).
// Returns the APIKey if found, nil otherwise.
// Uses direct map lookup on the SHA-256 hash — safe because SHA-256 is a
// one-way function and timing on hash comparisons doesn't leak the raw key.
func (ks *KeyStore) Authenticate(rawKey string) *APIKey {
	hash := HashKey(rawKey)

	ks.mu.RLock()
	key, ok := ks.byHash[hash]
	ks.mu.RUnlock()

	if !ok || !key.IsActive() {
		return nil
	}
	// Best-effort last-used timestamp — atomic pointer swap, no write lock needed.
	now := time.Now()
	key.lastUsedAt.Store(&now)
	return key
}

// Lookup finds a key by its raw value without updating last-used metadata.
// Use this for read-only peeks (e.g., extracting org_id before full auth).
func (ks *KeyStore) Lookup(rawKey string) *APIKey {
	hash := HashKey(rawKey)

	ks.mu.RLock()
	key := ks.byHash[hash]
	ks.mu.RUnlock()

	return key
}

// Get returns a key by ID.
func (ks *KeyStore) Get(id string) *APIKey {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	return ks.byID[id]
}

// List returns all keys.
func (ks *KeyStore) List() []*APIKey {
	ks.mu.RLock()
	defer ks.mu.RUnlock()

	keys := make([]*APIKey, 0, len(ks.byID))
	for _, k := range ks.byID {
		keys = append(keys, k)
	}
	return keys
}

// Create adds a new key. Returns the APIKey and the raw key value.
func (ks *KeyStore) Create(name, owner string, models, providers []string, metadata map[string]string) (*APIKey, string) {
	rawKey := generateKey()
	hash := HashKey(rawKey)
	prefix := keyPrefix(rawKey)

	ks.mu.Lock()
	defer ks.mu.Unlock()

	id := newKeyID()
	for ks.byID[id] != nil {
		id = newKeyID()
	}

	key := &APIKey{
		keyUsage:         &keyUsage{},
		ID:               id,
		KeyHash:          hash,
		KeyPrefix:        prefix,
		Name:             name,
		Owner:            owner,
		Status:           "active",
		Source:           "sync", // mark as sync-sourced so periodic SyncFromHashes can manage lifecycle
		AllowedModels:    models,
		AllowedProviders: providers,
		Metadata:         metadata,
		CreatedAt:        time.Now(),
		UpdatedAt:        time.Now(),
	}
	ks.markAddedLocked(key)

	ks.byHash[hash] = key
	ks.byID[id] = key

	return key, rawKey
}

// markAddedLocked gives a key being added with Create or LoadFromHashes the
// next add sequence and the current monotonic time. The caller holds ks.mu.
func (ks *KeyStore) markAddedLocked(key *APIKey) {
	ks.addSeq++
	key.addedSeq = ks.addSeq
	key.addedAt = ks.monoNow()
}

// keySyncNewKeyGrace converts the configured new-key grace. Config validation
// refuses an out-of-range value; a config built in code that skips it gets
// no grace rather than one nobody chose.
func keySyncNewKeyGrace(seconds *int) time.Duration {
	if seconds == nil {
		return config.DefaultKeySyncNewKeyGraceSeconds * time.Second
	}
	if *seconds < 0 || *seconds > config.MaxKeySyncNewKeyGraceSeconds {
		slog.Warn("key sync: new-key grace is out of range, using none",
			"setting", config.EnvKeySyncNewKeyGraceSeconds,
			"max_seconds", config.MaxKeySyncNewKeyGraceSeconds)
		return 0
	}
	return time.Duration(*seconds) * time.Second
}

// clone copies the configuration but shares the live usage counters.
func (k *APIKey) clone() *APIKey {
	next := *k
	next.Metadata = maps.Clone(k.Metadata)
	next.AllowedModels = slices.Clone(k.AllowedModels)
	next.AllowedProviders = slices.Clone(k.AllowedProviders)
	next.AllowedIPs = slices.Clone(k.AllowedIPs)
	next.AllowedTools = slices.Clone(k.AllowedTools)
	next.DeniedTools = slices.Clone(k.DeniedTools)
	if k.ExpiresAt != nil {
		expires := *k.ExpiresAt
		next.ExpiresAt = &expires
	}
	return &next
}

// replaceLocked updates both indexes without displacing a different entry
// if two configured IDs were assigned the same hash.
func (ks *KeyStore) replaceLocked(old, next *APIKey) {
	ks.byID[next.ID] = next
	if ks.byHash[next.KeyHash] == old {
		ks.byHash[next.KeyHash] = next
	}
}

// Revoke marks a key as revoked.
func (ks *KeyStore) Revoke(id string) bool {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	ks.revocationSeq++
	if ks.revokedAtSeq == nil {
		ks.revokedAtSeq = make(map[string]uint64)
	}
	ks.revokedAtSeq[id] = ks.revocationSeq

	key, ok := ks.byID[id]
	if !ok {
		return false
	}

	if ks.revokedHashes == nil {
		ks.revokedHashes = make(map[string]uint64)
	}
	if key.KeyHash != "" {
		ks.revokedHashes[key.KeyHash] = ks.revocationSeq
	}

	next := key.clone()
	next.Status = "revoked"
	next.UpdatedAt = time.Now()
	ks.replaceLocked(key, next)
	return true
}

// Update modifies key metadata.
func (ks *KeyStore) Update(id string, name, owner *string, models, providers []string, metadata map[string]string) (*APIKey, bool) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	key, ok := ks.byID[id]
	if !ok {
		return nil, false
	}

	next := key.clone()
	if name != nil {
		next.Name = *name
	}
	if owner != nil {
		next.Owner = *owner
	}
	if models != nil {
		next.AllowedModels = slices.Clone(models)
	}
	if providers != nil {
		next.AllowedProviders = slices.Clone(providers)
	}
	if metadata != nil {
		if next.Metadata == nil {
			next.Metadata = make(map[string]string)
		}
		maps.Copy(next.Metadata, metadata)
	}
	next.UpdatedAt = time.Now()
	ks.replaceLocked(key, next)
	return next, true
}

// AddCredits adds USD credits to a managed key. Returns the new balance and true, or 0 and false if not found.
func (ks *KeyStore) AddCredits(id string, amountUSD float64) (float64, bool) {
	ks.mu.RLock()
	key, ok := ks.byID[id]
	ks.mu.RUnlock()
	if !ok {
		return 0, false
	}
	if key.KeyType != "managed" {
		return 0, false
	}
	newBalance := key.AddMicros(USDToMicros(amountUSD))
	return newBalance, true
}

// Count returns the number of keys.
func (ks *KeyStore) Count() int {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	return len(ks.byID)
}

// SyncedKey is a key the Django control plane holds, as the store loads it.
// It carries the pre-computed SHA-256 hash (the raw key is never sent over the
// wire). SyncedKeyFromContract builds it from the wire shape.
type SyncedKey struct {
	ID        string
	Name      string
	Owner     string
	KeyHash   string
	KeyPrefix string
	Models    []string
	Providers []string
	Metadata  map[string]string
	ExpiresAt *time.Time
}

// SyncedKeyFromContract checks and converts a key as the control plane sends
// it, both when the gateway pulls the key set and when Django pushes keys to
// POST /-/keys/sync.
func SyncedKeyFromContract(k *gatewayadmin.SyncedKey) (SyncedKey, error) {
	if k == nil || k.ID == "" || !isSHA256Hex(k.KeyHash) {
		return SyncedKey{}, errors.New("id and a hex SHA-256 key_hash are required")
	}
	key := SyncedKey{
		ID:        k.ID,
		KeyHash:   k.KeyHash,
		Models:    k.Models,
		Providers: k.Providers,
		Metadata:  k.Metadata,
	}
	if k.Name != nil {
		key.Name = *k.Name
	}
	if k.Owner != nil {
		key.Owner = *k.Owner
	}
	if k.KeyPrefix != nil {
		key.KeyPrefix = *k.KeyPrefix
	}
	if k.ExpiresAt != nil {
		t, err := time.Parse(time.RFC3339, *k.ExpiresAt)
		if err != nil {
			return SyncedKey{}, fmt.Errorf("expires_at: %w", err)
		}
		key.ExpiresAt = &t
	}
	return key, nil
}

func isSHA256Hex(s string) bool {
	if len(s) != 64 {
		return false
	}
	_, err := hex.DecodeString(s)
	return err == nil
}

// syncedKeyToAPIKey is the single construction site for both sync paths, so a
// field can't be wired into one and missed in the other.
func syncedKeyToAPIKey(sk SyncedKey, id string) *APIKey {
	return &APIKey{
		keyUsage:         &keyUsage{},
		ID:               id,
		KeyHash:          sk.KeyHash,
		KeyPrefix:        sk.KeyPrefix,
		Name:             sk.Name,
		Owner:            sk.Owner,
		Status:           "active",
		KeyType:          "byok",
		Source:           "sync",
		AllowedModels:    sk.Models,
		AllowedProviders: sk.Providers,
		Metadata:         sk.Metadata,
		ExpiresAt:        sk.ExpiresAt,
		CreatedAt:        time.Now(),
		UpdatedAt:        time.Now(),
	}
}

// LoadFromHashes merges control-plane keys (identified by pre-computed hashes)
// into the store. Keys whose hash already exists are skipped (config.yaml wins).
// Returns the number of new keys added.
func (ks *KeyStore) LoadFromHashes(keys []SyncedKey) int {
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	defer ks.mu.Unlock()

	added := 0
	for _, sk := range keys {
		if sk.KeyHash == "" {
			continue
		}
		// Skip if hash already in store (config.yaml seed keys take precedence).
		if _, exists := ks.byHash[sk.KeyHash]; exists {
			continue
		}

		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		if refused[id] || idTaken(ks.byID, id, sk) {
			continue
		}

		key := syncedKeyToAPIKey(sk, id)
		ks.markAddedLocked(key)

		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		added++
	}

	return added
}

// SyncFromHashes replaces all control-plane-sourced keys with the given set.
// Keys loaded from config.yaml (Source="config") are preserved. Keys from a
// previous sync that are no longer present in the incoming set are removed,
// ensuring revoked keys in Django don't persist in the Go gateway forever.
// Returns the number of keys loaded from the incoming set. A key sync pull
// applies its response with ApplyPulledKeys instead.
func (ks *KeyStore) SyncFromHashes(keys []SyncedKey) int {
	// The legacy balance check reads the credit store, so it runs before the
	// lock. The empty-set guard runs under the lock, in syncFromHashesLocked.
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	defer ks.mu.Unlock()

	// A direct sync is not a pull that was out while keys were revoked, so
	// every revocation so far is already reflected in keys.
	loaded, _ := ks.syncFromHashesLocked(keys, refused, nil, ks.revocationSeq)
	return loaded
}

// KeySyncPull is what a key sync pull records when it starts, before its
// request is sent. The pull hands it back with its response, so the store
// can tell which keys were added while the request was out and which pulls
// started after it.
type KeySyncPull struct {
	seq     uint64        // the pull's place in start order
	addSeq  uint64        // the store's add sequence when the pull started
	started time.Duration // the store's monotonic clock when the pull started
	revSeq  uint64        // the store's revocation sequence when the pull started
}

// BeginKeySyncPull starts a key sync pull. Call it before the request is
// sent, and pass the result to ApplyPulledKeys or ApplyCompleteEmptyPull.
func (ks *KeyStore) BeginKeySyncPull() KeySyncPull {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	ks.pullSeq++
	return KeySyncPull{seq: ks.pullSeq, addSeq: ks.addSeq, started: ks.monoNow(), revSeq: ks.revocationSeq}
}

// pullSupersededLocked reports whether a pull that started after p has
// already been applied, or p was never started. The caller holds ks.mu.
func (ks *KeyStore) pullSupersededLocked(p KeySyncPull) bool {
	return p.seq == 0 || p.seq <= ks.appliedPullSeq
}

// ApplyPulledKeys applies a pull's key set as SyncFromHashes does, under the
// same lock as the check that no later pull has been applied. ok is false
// when one has, and then the store is left as it is. An empty set the guard
// refuses does not count as applied.
func (ks *KeyStore) ApplyPulledKeys(p KeySyncPull, keys []SyncedKey) (loaded int, ok bool) {
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	defer ks.mu.Unlock()

	if ks.pullSupersededLocked(p) {
		return 0, false
	}
	loaded, replaced := ks.syncFromHashesLocked(keys, refused, &p, p.revSeq)
	if replaced {
		ks.appliedPullSeq = p.seq
	}
	return loaded, true
}

// syncFromHashesLocked is SyncFromHashes. refused names the ids that must not
// load (legacyBalanceRefusals, read before the lock). pull is the key sync
// pull the set came from (nil for a direct sync): synced keys it must keep
// (added after it started, or within the new-key grace) survive the
// replacement. snapshotRevSeq is the revocation sequence when the snapshot
// was taken: a key revoked after it is left out, so a stale snapshot cannot
// reactivate it. replaced is false when the guard refused an empty set. The
// caller holds ks.mu.
func (ks *KeyStore) syncFromHashesLocked(keys []SyncedKey, refused map[string]bool, pull *KeySyncPull, snapshotRevSeq uint64) (loaded int, replaced bool) {
	// Guard: refuse to wipe all keys when the control plane returns an
	// empty set. This protects against transient errors (DB timeout,
	// partial response) that would otherwise cause a full blackout. Only a
	// synced key that is not revoked counts, and the check runs under the
	// same lock as the apply. A response that says the set is complete goes
	// through ApplyCompleteEmptyPull instead.
	if len(keys) == 0 && ks.hasUnrevokedSyncedLocked() {
		slog.Warn("key sync: received empty set but store has synced keys, skipping destructive sync")
		return 0, false
	}

	// Remove all previously synced keys (not from config), preserving keys
	// added after the pull started or within the new-key grace window so a
	// newly minted key is not dropped before the control plane persists it.
	for hash, key := range ks.byHash {
		if key.Source != "sync" {
			continue
		}
		if pull != nil && ks.keptThroughPullLocked(key, *pull) {
			continue
		}
		delete(ks.byHash, hash)
		if byIDKey, ok := ks.byID[key.ID]; ok && byIDKey == key {
			delete(ks.byID, key.ID)
		}
	}

	presentIDs := make(map[string]struct{}, len(keys))
	presentHashes := make(map[string]struct{}, len(keys))

	// Load the new set from the control plane.
	for _, sk := range keys {
		if sk.KeyHash == "" {
			continue
		}
		// Skip if hash belongs to a config key (config.yaml wins).
		existing, exists := ks.byHash[sk.KeyHash]
		if exists && existing.Source == "config" {
			continue
		}

		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		presentIDs[id] = struct{}{}
		presentHashes[sk.KeyHash] = struct{}{}

		// Explicit revocation precedence: never reactivate a key revoked
		// after this snapshot was taken.
		if seq, revoked := ks.revokedAtSeq[id]; revoked && seq > snapshotRevSeq {
			continue
		}
		if seq, revoked := ks.revokedHashes[sk.KeyHash]; revoked && seq > snapshotRevSeq {
			continue
		}

		if refused[id] || idTaken(ks.byID, id, sk) {
			continue
		}

		// If a preserved newly added key is now present in the control-plane
		// snapshot under a different ID, remove the stale local ID entry.
		if exists && existing.Source == "sync" && existing.ID != id {
			if byIDKey, ok := ks.byID[existing.ID]; ok && byIDKey == existing {
				delete(ks.byID, existing.ID)
			}
		}

		key := syncedKeyToAPIKey(sk, id)

		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		loaded++
	}

	ks.pruneRevocationsLocked(snapshotRevSeq, presentIDs, presentHashes)
	return loaded, true
}

// pruneRevocationsLocked drops revocation tombstones that predate a snapshot
// taken at snapshotRevSeq and that the snapshot no longer lists. The caller
// holds ks.mu.
func (ks *KeyStore) pruneRevocationsLocked(snapshotRevSeq uint64, presentIDs, presentHashes map[string]struct{}) {
	for id, seq := range ks.revokedAtSeq {
		if seq <= snapshotRevSeq {
			if _, stillPresent := presentIDs[id]; !stillPresent {
				delete(ks.revokedAtSeq, id)
			}
		}
	}
	for hash, seq := range ks.revokedHashes {
		if seq <= snapshotRevSeq {
			if _, stillPresent := presentHashes[hash]; !stillPresent {
				delete(ks.revokedHashes, hash)
			}
		}
	}
}

// hasUnrevokedSyncedLocked reports whether a control-plane key that is not
// revoked is in the store. The caller holds ks.mu.
func (ks *KeyStore) hasUnrevokedSyncedLocked() bool {
	for _, key := range ks.byHash {
		if key.Source == "sync" && key.Status != "revoked" {
			return true
		}
	}
	return false
}

// ApplyCompleteEmptyPull applies pull p's response saying the control plane
// holds no keys at all; an empty set that does not say so goes through
// ApplyPulledKeys and its guard. Under one lock it checks that no later pull
// has been applied (ok is false, and nothing changes, when one has), then
// drops control-plane keys (Source="sync") from both indexes and keeps
// config.yaml keys. A synced key that is not revoked stays when it was added
// with Create or LoadFromHashes after p started, or within the new-key grace
// before p started: the control plane may not have stored it yet. A revoked
// key always goes. Each index entry is judged by itself, so an entry of
// another source is never removed through a shared hash or ID. Returns the
// number of synced keys removed and kept, counted in the ID index.
func (ks *KeyStore) ApplyCompleteEmptyPull(p KeySyncPull) (removed, kept int, ok bool) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	if ks.pullSupersededLocked(p) {
		return 0, 0, false
	}
	ks.appliedPullSeq = p.seq
	ks.pruneRevocationsLocked(p.revSeq, nil, nil)

	for hash, key := range ks.byHash {
		if key.Source == "sync" && !ks.keptThroughPullLocked(key, p) {
			delete(ks.byHash, hash)
		}
	}
	for id, key := range ks.byID {
		if key.Source != "sync" {
			continue
		}
		if ks.keptThroughPullLocked(key, p) {
			kept++
			continue
		}
		delete(ks.byID, id)
		removed++
	}
	return removed, kept, true
}

// keptThroughPullLocked reports whether a synced key stays through pull
// p's complete, empty response. A key with no add mark came from the control
// plane, which no longer lists it. The caller holds ks.mu.
func (ks *KeyStore) keptThroughPullLocked(key *APIKey, p KeySyncPull) bool {
	if key.Status == "revoked" || key.addedSeq == 0 {
		return false
	}
	if key.addedSeq > p.addSeq {
		return true // added while the pull's request was out
	}
	return p.started-key.addedAt < ks.newKeyGrace
}

// idTaken reports whether id already belongs to a different key, and logs it.
// Such a synced key is skipped rather than loaded over the other one: the
// displaced key would stay usable by hash but drop out of byID, and revoking
// the synced ID would then revoke the wrong key.
func idTaken(byID map[string]*APIKey, id string, sk SyncedKey) bool {
	existing, ok := byID[id]
	if !ok || existing.KeyHash == sk.KeyHash {
		return false
	}
	slog.Warn("key sync: skipping key whose id belongs to another key",
		"id", id, "name", sk.Name, "existing_name", existing.Name, "existing_source", existing.Source)
	return true
}

// SetLegacyConfigBalanceCheck sets how the store learns whether a credit
// balance is still stored under a managed config key's legacy key_N id. Set it
// before the first sync.
func (ks *KeyStore) SetLegacyConfigBalanceCheck(held func(id string) bool) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.legacyBalanceHeld = held
}

// legacyBalanceRefusals returns the ids in keys that must not load because a
// managed config key's legacy balance is still stored under them: a synced key
// with that id would spend it. Postgres stays the authority for balances, so
// nothing is moved or deleted; the key is refused until the balance is gone.
// It runs before the store is locked because the check can call Redis, and it
// logs each refused id once, with the id only.
func (ks *KeyStore) legacyBalanceRefusals(keys []SyncedKey) map[string]bool {
	if len(ks.legacyConfigIDs) == 0 {
		return nil
	}
	ks.mu.RLock()
	held := ks.legacyBalanceHeld
	ks.mu.RUnlock()
	if held == nil {
		return nil
	}

	var refused map[string]bool
	checked := make(map[string]bool)
	for _, sk := range keys {
		if !ks.legacyConfigIDs[sk.ID] || checked[sk.ID] {
			continue
		}
		checked[sk.ID] = true
		if !held(sk.ID) {
			continue
		}
		if refused == nil {
			refused = make(map[string]bool)
		}
		refused[sk.ID] = true
		slog.Warn("key sync: refusing key whose id holds a config key's legacy credit balance",
			"code", "legacy_config_balance", "id", sk.ID)
	}
	return refused
}

// --- Helpers ---

// newKeyID returns the ID for a key the gateway mints. It is random, not
// counted: the control plane stores keys by ID and outlives this process, so a
// counter that restarts at key_1 would reissue IDs it already holds.
func newKeyID() string {
	b := make([]byte, 12)
	if _, err := rand.Read(b); err != nil {
		panic(fmt.Sprintf("crypto/rand.Read failed: %v", err))
	}
	return "key_" + hex.EncodeToString(b)
}

// HashKey returns the SHA-256 hex hash of a key.
func HashKey(key string) string {
	h := sha256.Sum256([]byte(key))
	return hex.EncodeToString(h[:])
}

func keyPrefix(key string) string {
	if len(key) <= 12 {
		return key[:len(key)/2] + "..."
	}
	return key[:12] + "..."
}

func generateKey() string {
	b := make([]byte, 24)
	if _, err := rand.Read(b); err != nil {
		panic(fmt.Sprintf("crypto/rand.Read failed: %v", err))
	}
	return "sk-agentcc-" + hex.EncodeToString(b)
}
