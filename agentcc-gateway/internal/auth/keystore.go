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
	// versions keeps, by ID, the control plane's version of each synced key
	// (see keyVersion). Guarded by mu, as the maps above are.
	versions map[string]*keyVersion
	// notices counts the notices (creates, updates, revokes and imports)
	// applied to synced keys. A pull records it as it begins (see
	// BeginKeySyncPull), and tells by it which keys a notice reached after
	// that. Guarded by mu.
	notices uint64
}

// walkStart is an internal alias for KeySyncPull used by package tests.
type walkStart = KeySyncPull

// keyVersion is what the store keeps of the control plane's version of one
// synced key. The control plane raises a key's version with every change to
// what the gateway is sent of it. A notice applies only when it is newer than
// the version held (see takesLocked); a walk row loads at the version held or
// above, unless the key is disabled at or above the row's version (see
// rowLoadsLocked). The record is kept while the key is held, after the key is
// dropped for as long as the key is disabled, and while it is a pending floor
// for a key not held yet. Config.yaml keys have none. A legacy walk forgets
// the records of the keys it serves (see applyLegacySetLocked).
type keyVersion struct {
	// version is the highest version applied to the key: 0 until a versioned
	// row or notice reaches it, as with a control plane that predates
	// versions.
	version int64
	// disabled is set while the key is revoked. No row at version or below
	// loads the key again.
	disabled bool
	// pending is set when a versioned update reached the key while the store
	// did not have it: the record is a floor below which no row or import
	// loads the key. A row at the floor or above loads it, and any other
	// applied notice clears it (see UpdateVersioned).
	pending bool
	// notice is the notice count (KeyStore.notices) when a notice last
	// applied to the key, 0 if none has. A versioned walk that began before
	// it keeps a pending floor the walk leaves out, and a legacy walk that
	// began before it leaves the key as the store has it when the walk serves
	// the key (see applyWalkLocked).
	notice uint64
	// unversioned is the notice count when a notice with no version last
	// applied to the key (a bare-id revoke, an unversioned update or create,
	// an import), 0 if none has. A versioned walk that began before it does
	// not load the key's row: the version rule cannot order such a notice
	// against the row.
	unversioned uint64
	// created is the notice count when CreateVersioned added the key, 0 for
	// a key it did not add. A walk that began before it does not drop the
	// key, since its pages can have been read before the control plane
	// stored the key.
	created uint64
}

// NewKeyStore creates a KeyStore from config.
func NewKeyStore(cfg config.AuthConfig) *KeyStore {
	start := time.Now()
	ks := &KeyStore{
		byHash:      make(map[string]*APIKey),
		byID:        make(map[string]*APIKey),
		newKeyGrace: keySyncNewKeyGrace(cfg.KeySyncNewKeyGraceSeconds),
		monoNow:     func() time.Duration { return time.Since(start) },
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
	return ks.CreateVersioned(0, name, owner, models, providers, metadata)
}

// CreateVersioned is Create for a key the control plane stores at version, 0
// from a control plane that predates versions. The store keeps the version,
// counts the create as a notice and records it as the key's create: a walk
// that began before it does not drop the key, since its pages can have been
// read before the control plane stored the key.
func (ks *KeyStore) CreateVersioned(version int64, name, owner string, models, providers []string, metadata map[string]string) (*APIKey, string) {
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
	ks.noticeLocked(id, version, false, false)
	ks.versions[id].created = ks.notices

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

// Revoke marks a key as revoked, whatever version the store has for it, as
// before versions existed, and reports whether the store has the key. It is
// what a bare-id broadcast and an unversioned notice apply: the version kept
// stays, and the key is disabled at it, so no row at that version or below
// loads it again. A legacy walk that serves the key active loads it again, as
// before versions (see applyLegacySetLocked).
func (ks *KeyStore) Revoke(id string) bool {
	return ks.RevokeVersioned(id, 0)
}

// RevokeVersioned marks a key as revoked at version, the control plane's
// version of the key. Unversioned (0), it is Revoke. Versioned, it applies
// when version is above the store's (see takesLocked): the key is revoked if
// held, and stays revoked against any row at version or below, held or not,
// and a pending floor becomes a disable. It then reports true, and so it does
// when the store already has a change at version or above, so the control
// plane counts the notice as delivered. A config.yaml key is revoked as
// before, and keeps no version.
func (ks *KeyStore) RevokeVersioned(id string, version int64) bool {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	key, held := ks.byID[id]
	if held && key.Source == "config" {
		return ks.revokeLocked(id)
	}
	if version > 0 && !ks.takesLocked(id, version) {
		return true
	}
	ks.noticeLocked(id, version, true, false)
	if !held {
		return version > 0
	}
	return ks.revokeLocked(id)
}

// revokeLocked publishes the key id as revoked, with no version kept.
// Callers lock mu.
func (ks *KeyStore) revokeLocked(id string) bool {
	key, ok := ks.byID[id]
	if !ok {
		return false
	}

	next := key.clone()
	next.Status = "revoked"
	next.UpdatedAt = time.Now()
	ks.replaceLocked(key, next)
	return true
}

// Update modifies key metadata, and leaves its status as it is: the metadata
// given is merged into the key's. It is unversioned, as from a control plane
// that predates versions, and always applies, as before versions existed,
// whatever version the store has for the key; that version stays as it is.
func (ks *KeyStore) Update(id string, name, owner *string, models, providers []string, metadata map[string]string) (*APIKey, bool) {
	return ks.UpdateVersioned(id, 0, name, owner, models, providers, metadata)
}

// UpdateVersioned is Update at version, the control plane's version of the
// key. Unversioned (0), it is Update. Versioned, the update carries the five
// fields of the update contract at that version: its metadata replaces the
// key's rather than merging into it, and it applies only when version is
// above the store's (see takesLocked). An older or equal one leaves the key as
// it is and returns it. A config.yaml key is updated as before, merging, with
// no version kept.
//
// For a key the store does not have, an unversioned update reports false. A
// versioned one reports (nil, true): the store cannot load the key from it,
// since it carries no key hash, so it records a pending floor at version
// instead (a disable at version or above is left as it is). No row or import
// below the floor loads the key, and the walk row at the floor or above does.
func (ks *KeyStore) UpdateVersioned(id string, version int64, name, owner *string, models, providers []string, metadata map[string]string) (*APIKey, bool) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	key, ok := ks.byID[id]
	if !ok {
		if version <= 0 {
			return nil, false
		}
		ks.floorLocked(id, version)
		return nil, true
	}
	if key.Source == "config" {
		return ks.updateLocked(key, name, owner, models, providers, metadata, false), true
	}
	if version > 0 && !ks.takesLocked(id, version) {
		return key, true
	}
	next := ks.updateLocked(key, name, owner, models, providers, metadata, version > 0)
	ks.noticeLocked(id, version, next.Status == "revoked", false)
	return next, true
}

// floorLocked records a versioned update at version for id, a key the store
// does not have. With no record, or one below version, the record becomes a
// pending floor at version; a disabled record below version stays disabled,
// raised to version, as a held revoked key stays revoked through an update. A
// record at version or above is left as it is. Callers lock mu.
func (ks *KeyStore) floorLocked(id string, version int64) {
	kv := ks.versions[id]
	if kv != nil && kv.version >= version {
		return
	}
	disabled := kv != nil && kv.disabled
	ks.noticeLocked(id, version, disabled, !disabled)
}

// updateLocked publishes key with the fields given changed, and returns it.
// With replace, metadata replaces the key's; otherwise it is merged into it.
// Callers lock mu.
func (ks *KeyStore) updateLocked(key *APIKey, name, owner *string, models, providers []string, metadata map[string]string, replace bool) *APIKey {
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
		if replace || next.Metadata == nil {
			next.Metadata = maps.Clone(metadata)
		} else {
			maps.Copy(next.Metadata, metadata)
		}
	}
	next.UpdatedAt = time.Now()
	ks.replaceLocked(key, next)
	return next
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
	// Version is the control plane's version of the key, 0 from a control
	// plane that predates versions and for an import. A versioned walk reads
	// it beside the contract's fields (see syncedKeyRow).
	Version int64
}

// SyncedKeyFromContract checks and converts a key as the control plane sends
// it, both when the gateway pulls the key set and when Django pushes keys to
// POST /-/keys/sync. The version is not in the contract: an import loads its
// keys unversioned, and a versioned walk sets the version it reads (see
// appendSyncedKeys).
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
// into the store. Keys whose hash already exists are skipped (config.yaml wins),
// so an import never replaces a key the store has. A row does not load for a
// key disabled at its version or above, nor below a version the store keeps
// for its key, a pending floor included (see rowLoadsLocked); imports are
// unversioned (0). Each key loaded counts as a notice with no version, so a
// versioned walk that began before it leaves the key's row unloaded. It is not
// a create: a walk whose set leaves the key out drops it, as it drops every
// synced key it leaves out that was not created after it began. Returns the
// number of new keys added.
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
		if refused[id] || idTaken(ks.byID, id, sk) || !ks.rowLoadsLocked(id, sk.Version) {
			continue
		}

		key := syncedKeyToAPIKey(sk, id)
		ks.markAddedLocked(key)

		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		ks.noticeLocked(id, sk.Version, false, false)
		added++
	}

	return added
}

// SyncFromHashes replaces all control-plane-sourced keys with the given set,
// as an unversioned pull does. Keys loaded from config.yaml (Source="config")
// are preserved. Keys from a previous sync that are no longer present in the
// incoming set are removed, ensuring revoked keys in Django don't persist in
// the Go gateway forever. Returns the number of keys loaded from the incoming
// set. A key sync pull applies its response with ApplyPulledKeys or
// ApplyPulledKeysVersioned instead.
func (ks *KeyStore) SyncFromHashes(keys []SyncedKey) int {
	loaded, _ := ks.ApplyPulledKeys(ks.BeginKeySyncPull(), keys)
	return loaded
}

// beginWalk is an internal helper for package tests, equivalent to
// BeginKeySyncPull.
func (ks *KeyStore) beginWalk() walkStart {
	return ks.BeginKeySyncPull()
}

// loadWalk is an internal helper for package tests, equivalent to
// ApplyPulledKeysVersioned.
func (ks *KeyStore) loadWalk(keys []SyncedKey, start walkStart, versioned bool) int {
	loaded, _ := ks.ApplyPulledKeysVersioned(start, keys, versioned)
	return loaded
}

// KeySyncPull is what a key sync pull records when it starts, before its
// request is sent. The pull hands it back with its response, so the store
// can tell which keys were added or noticed while the request was out and
// which pulls started after it.
type KeySyncPull struct {
	seq     uint64        // the pull's place in start order
	addSeq  uint64        // the store's add sequence when the pull started
	started time.Duration // the store's monotonic clock when the pull started
	notices uint64        // the store's notice count when the pull started
}

// BeginKeySyncPull starts a key sync pull. Call it before the request is
// sent, and pass the result to ApplyPulledKeys, ApplyPulledKeysVersioned, or
// ApplyCompleteEmptyPull.
func (ks *KeyStore) BeginKeySyncPull() KeySyncPull {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	ks.pullSeq++
	return KeySyncPull{
		seq:     ks.pullSeq,
		addSeq:  ks.addSeq,
		started: ks.monoNow(),
		notices: ks.notices,
	}
}

// pullSupersededLocked reports whether a pull that started after p has
// already been applied, or p was never started. The caller holds ks.mu.
func (ks *KeyStore) pullSupersededLocked(p KeySyncPull) bool {
	return p.seq == 0 || p.seq <= ks.appliedPullSeq
}

// ApplyPulledKeys applies an unversioned pull's key set under the same lock as
// the check that no later pull has been applied. ok is false when one has, and
// then the store is left as it is. An empty set the guard refuses does not
// count as applied.
func (ks *KeyStore) ApplyPulledKeys(p KeySyncPull, keys []SyncedKey) (loaded int, ok bool) {
	return ks.ApplyPulledKeysVersioned(p, keys, false)
}

// ApplyPulledKeysVersioned applies a pull's key set (versioned when every page
// carried versioned=true) under the same lock as the check that no later pull
// has been applied. ok is false when a later pull has already been applied.
func (ks *KeyStore) ApplyPulledKeysVersioned(p KeySyncPull, keys []SyncedKey, versioned bool) (loaded int, ok bool) {
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	defer ks.mu.Unlock()

	if ks.pullSupersededLocked(p) {
		slog.Info("key sync: a pull that began later has loaded its key set first, leaving this pull's set unloaded",
			"pull", p.seq, "applied_pull", ks.appliedPullSeq)
		return 0, false
	}

	if len(keys) == 0 {
		if versioned {
			ks.appliedPullSeq = p.seq
			if ks.hasUnrevokedSyncedLocked() {
				slog.Warn("key sync: received empty set but store has synced keys, skipping destructive sync")
			}
			return 0, true
		}
		if ks.hasUnrevokedSyncedLocked() {
			slog.Warn("key sync: received empty set but store has synced keys, skipping destructive sync")
			return 0, true
		}
		inSet := ks.servedLocked(keys, refused)
		loaded = ks.applyLegacySetLocked(keys, refused, p.notices, inSet)
		return loaded, true
	}

	ks.appliedPullSeq = p.seq
	inSet := ks.servedLocked(keys, refused)
	if !versioned {
		return ks.applyLegacySetLocked(keys, refused, p.notices, inSet), true
	}
	return ks.applyVersionedSetLocked(keys, refused, p.notices, inSet), true
}

// applyVersionedSetLocked loads a non-empty versioned key set read by a pull
// that started at startNotices. Callers lock mu.
func (ks *KeyStore) applyVersionedSetLocked(keys []SyncedKey, refused map[string]bool, startNotices uint64, inSet map[string]bool) int {
	for id, key := range ks.byID {
		if key.Source != "sync" || inSet[id] || ks.createdAfterLocked(id, startNotices) {
			continue
		}
		ks.dropLocked(key)
	}
	for id, kv := range ks.versions {
		if kv.pending && !inSet[id] && kv.notice <= startNotices && ks.byID[id] == nil {
			delete(ks.versions, id)
		}
	}

	loaded := 0
	loadedIDs := make(map[string]bool, len(keys))
	for _, sk := range keys {
		if sk.KeyHash == "" {
			continue
		}
		// Skip if hash belongs to a config key (config.yaml wins).
		if existing, exists := ks.byHash[sk.KeyHash]; exists && existing.Source == "config" {
			continue
		}

		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		if refused[id] || ks.unversionedAfterLocked(id, startNotices) {
			continue
		}
		held := ks.byID[id]
		// A synced key held from before is replaced by its row. A config.yaml
		// key keeps its ID, and so does a key an earlier row of this set
		// loaded.
		if held != nil && (held.Source != "sync" || loadedIDs[id]) && idTaken(ks.byID, id, sk) {
			continue
		}
		if other, taken := ks.byHash[sk.KeyHash]; taken && other != held {
			slog.Warn("key sync: leaving out a key whose hash belongs to another key",
				"id", id, "existing_id", other.ID, "existing_source", other.Source)
			continue
		}
		if !ks.rowLoadsLocked(id, sk.Version) {
			continue
		}

		key := syncedKeyToAPIKey(sk, id)
		if held != nil {
			ks.unindexLocked(held)
		}
		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		kv := ks.versionLocked(id)
		kv.version = max(kv.version, sk.Version)
		kv.disabled = false
		kv.pending = false
		loadedIDs[id] = true
		loaded++
	}

	return loaded
}

// applyLegacySetLocked loads keys from an unversioned pull. Callers lock mu.
func (ks *KeyStore) applyLegacySetLocked(keys []SyncedKey, refused map[string]bool, start uint64, inSet map[string]bool) int {
	// Remove previously synced keys (not from config), except those kept by
	// the pull-start notice/create rules.
	keeps := func(id string) bool {
		return ks.createdAfterLocked(id, start) || (inSet[id] && ks.noticedAfterLocked(id, start))
	}
	for hash, key := range ks.byHash {
		if key.Source == "sync" && !keeps(key.ID) {
			delete(ks.byHash, hash)
		}
	}
	for id, key := range ks.byID {
		if key.Source == "sync" && !keeps(id) {
			delete(ks.byID, id)
			if kv := ks.versions[id]; kv != nil && !kv.disabled {
				delete(ks.versions, id)
			}
		}
	}

	loaded := 0
	// Load the new set from the control plane.
	for _, sk := range keys {
		if sk.KeyHash == "" {
			continue
		}
		// Skip if hash belongs to a config key (config.yaml wins).
		if existing, exists := ks.byHash[sk.KeyHash]; exists && existing.Source == "config" {
			continue
		}

		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		if refused[id] || ks.noticedAfterLocked(id, start) || idTaken(ks.byID, id, sk) {
			continue
		}
		if other, taken := ks.byHash[sk.KeyHash]; taken && other.ID != id {
			slog.Warn("key sync: leaving out a key whose hash belongs to another key",
				"id", id, "existing_id", other.ID, "existing_source", other.Source)
			continue
		}

		key := syncedKeyToAPIKey(sk, id)

		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		delete(ks.versions, id)
		loaded++
	}

	return loaded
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

	for hash, key := range ks.byHash {
		if key.Source == "sync" && !ks.keptThroughEmptyPullLocked(key, p) {
			delete(ks.byHash, hash)
		}
	}
	for id, key := range ks.byID {
		if key.Source != "sync" {
			continue
		}
		if ks.keptThroughEmptyPullLocked(key, p) {
			kept++
			continue
		}
		delete(ks.byID, id)
		removed++
	}
	return removed, kept, true
}

// keptThroughEmptyPullLocked reports whether a synced key stays through pull
// p's complete, empty response. A key with no add mark came from the control
// plane, which no longer lists it. The caller holds ks.mu.
func (ks *KeyStore) keptThroughEmptyPullLocked(key *APIKey, p KeySyncPull) bool {
	if key.Status == "revoked" || key.addedSeq == 0 {
		return false
	}
	if key.addedSeq > p.addSeq {
		return true // added while the pull's request was out
	}
	return p.started-key.addedAt < ks.newKeyGrace
}

// takesLocked reports whether a notice at version v applies to the synced key
// id: v is above the version the store keeps for the key, or v and that
// version are both 0 (a key no versioned change has reached), which applies
// as before versions existed. Otherwise the store already has the same change
// or a newer one: an equal version changes nothing, and a lower one is
// ignored. Walk rows and imports do not come here (see rowLoadsLocked), nor
// do unversioned notices, which apply as before versions existed. Callers
// lock mu.
func (ks *KeyStore) takesLocked(id string, v int64) bool {
	kv := ks.versions[id]
	if kv == nil {
		return true
	}
	return v > kv.version || (v == 0 && kv.version == 0)
}

// rowLoadsLocked reports whether a walk or import row at version v loads for
// the synced key id. It never does for a key disabled at v or above: such a
// row was read before the disable, and the control plane does not serve a
// revoked key again. Otherwise it does when the store keeps no version for
// the key, or one at v or below. A row at the kept version loads, over a held
// key and over a pending floor alike: the control plane raises the version
// with every change to what the gateway is sent, so that row is the state the
// notice at v was built from, with the fields a notice does not carry
// (key_hash, key_prefix, expires_at). Callers lock mu.
func (ks *KeyStore) rowLoadsLocked(id string, v int64) bool {
	kv := ks.versions[id]
	if kv == nil {
		return true
	}
	if kv.disabled && v <= kv.version {
		return false
	}
	return v >= kv.version
}

// noticedAfterLocked reports whether any notice reached the key id after a
// walk that began at start, the notice count it recorded as it began
// (walkStart.notices, see beginWalk). Callers lock mu.
func (ks *KeyStore) noticedAfterLocked(id string, start uint64) bool {
	kv := ks.versions[id]
	return kv != nil && kv.notice > start
}

// unversionedAfterLocked reports whether a notice with no version reached the
// key id after a walk that began at start. Callers lock mu.
func (ks *KeyStore) unversionedAfterLocked(id string, start uint64) bool {
	kv := ks.versions[id]
	return kv != nil && kv.unversioned > start
}

// createdAfterLocked reports whether CreateVersioned added the key id after a
// walk that began at start. Callers lock mu.
func (ks *KeyStore) createdAfterLocked(id string, start uint64) bool {
	kv := ks.versions[id]
	return kv != nil && kv.created > start
}

// servedLocked returns the ids a whole set a walk read serves. A row with no
// id or no key hash, one refused for a legacy config balance, or one whose
// hash is a config.yaml key's serves none. Callers lock mu.
func (ks *KeyStore) servedLocked(keys []SyncedKey, refused map[string]bool) map[string]bool {
	inSet := make(map[string]bool, len(keys))
	for _, sk := range keys {
		if sk.ID == "" || sk.KeyHash == "" || refused[sk.ID] {
			continue
		}
		if existing, ok := ks.byHash[sk.KeyHash]; ok && existing.Source == "config" {
			continue
		}
		inSet[sk.ID] = true
	}
	return inSet
}

// versionLocked returns the version record of id, made empty if there is
// none. Callers lock mu.
func (ks *KeyStore) versionLocked(id string) *keyVersion {
	kv := ks.versions[id]
	if kv == nil {
		if ks.versions == nil {
			ks.versions = make(map[string]*keyVersion)
		}
		kv = &keyVersion{}
		ks.versions[id] = kv
	}
	return kv
}

// noticeLocked records a notice for id at version, 0 for a notice with no
// version: the version kept moves up to it, disabled is whether the key is
// revoked after the notice, pending whether the record is a floor for a key
// the store does not have, and the notice is counted, and counted as one with
// no version when version is 0, for a walk that began before it to tell (see
// applyWalkLocked). Callers lock mu.
func (ks *KeyStore) noticeLocked(id string, version int64, disabled, pending bool) {
	kv := ks.versionLocked(id)
	kv.version = max(kv.version, version)
	kv.disabled = disabled
	kv.pending = pending
	ks.notices++
	kv.notice = ks.notices
	if version <= 0 {
		kv.unversioned = ks.notices
	}
}

// dropLocked removes the synced key from both indexes. Its version record
// stays while it is disabled, so a row read before the disable cannot load
// the key again, and goes with the key otherwise. Callers lock mu.
func (ks *KeyStore) dropLocked(key *APIKey) {
	ks.unindexLocked(key)
	if kv := ks.versions[key.ID]; kv != nil && !kv.disabled {
		delete(ks.versions, key.ID)
	}
}

// unindexLocked removes key from both indexes, leaving an entry that is
// another key's. Callers lock mu.
func (ks *KeyStore) unindexLocked(key *APIKey) {
	if ks.byID[key.ID] == key {
		delete(ks.byID, key.ID)
	}
	if ks.byHash[key.KeyHash] == key {
		delete(ks.byHash, key.KeyHash)
	}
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
