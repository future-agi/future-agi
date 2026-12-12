package auth

import (
	"context"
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

// ErrAuthStoreUnavailable indicates a transient backend error (such as a Redis
// timeout or open circuit breaker) while verifying key revocation state. Callers
// must fail closed with HTTP 503 + Retry-After rather than 401 invalid_api_key.
var ErrAuthStoreUnavailable = errors.New("auth store unavailable")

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
	MetadataEnforcement string            `json:"metadata_enforcement"`
	ID                  string            `json:"id"`
	KeyHash             string            `json:"-"`
	KeyPrefix           string            `json:"key_prefix"`
	Name                string            `json:"name"`
	Owner               string            `json:"owner"`
	Status              string            `json:"status"`   // active, revoked, expired
	KeyType             string            `json:"key_type"` // "byok" or "managed"
	Source              string            `json:"source"`   // "config" (from config.yaml) or "sync" (from control plane)
	AllowedModels       []string          `json:"allowed_models,omitempty"`
	AllowedProviders    []string          `json:"allowed_providers,omitempty"`
	AllowedIPs          []string          `json:"allowed_ips,omitempty"`
	AllowedTools        []string          `json:"allowed_tools,omitempty"`
	DeniedTools         []string          `json:"denied_tools,omitempty"`
	RateLimitRPM        int               `json:"rate_limit_rpm,omitempty"`
	RateLimitTPM        int               `json:"rate_limit_tpm,omitempty"`
	Metadata            map[string]string `json:"metadata,omitempty"`
	CreatedAt           time.Time         `json:"created_at"`
	UpdatedAt           time.Time         `json:"updated_at"`
	ExpiresAt           *time.Time        `json:"expires_at,omitempty"`

	// Requests using different configuration snapshots still account to the same key.
	*keyUsage `json:"-"`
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

	// legacyConfigIDs holds the key_N id each managed config key had before
	// config keys moved to cfg_N. It is fixed once NewKeyStore returns.
	legacyConfigIDs map[string]bool
	// legacyBalanceHeld reports whether a credit balance is still stored under
	// one of those ids. Nil when there is no shared credit store.
	legacyBalanceHeld func(id string) bool

	// revocationCheck optionally checks a shared store (e.g. Redis) for live
	// revocation state outside ks.mu. Returning a non-nil error causes
	// AuthenticateContext to return ErrAuthStoreUnavailable (503), never a
	// false 401 unknown_api_key.
	revocationCheck func(ctx context.Context, key *APIKey) (revoked bool, err error)
}

// SetRevocationChecker registers an optional external revocation check invoked
// by AuthenticateContext without holding ks.mu.
func (ks *KeyStore) SetRevocationChecker(fn func(ctx context.Context, key *APIKey) (revoked bool, err error)) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.revocationCheck = fn
}

// NewKeyStore creates a KeyStore from config.
func NewKeyStore(cfg config.AuthConfig) *KeyStore {
	ks := &KeyStore{
		byHash: make(map[string]*APIKey),
		byID:   make(map[string]*APIKey),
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
			keyUsage:            &keyUsage{},
			ID:                  id,
			KeyHash:             hash,
			KeyPrefix:           prefix,
			Name:                keyCfg.Name,
			Owner:               keyCfg.Owner,
			Status:              "active",
			KeyType:             keyType,
			Source:              "config",
			AllowedModels:       keyCfg.Models,
			AllowedProviders:    keyCfg.Providers,
			AllowedIPs:          keyCfg.AllowedIPs,
			AllowedTools:        keyCfg.AllowedTools,
			DeniedTools:         keyCfg.DeniedTools,
			RateLimitRPM:        keyCfg.RateLimitRPM,
			RateLimitTPM:        keyCfg.RateLimitTPM,
			Metadata:            keyCfg.Metadata,
			MetadataEnforcement: metadataEnforcementOrOff(keyCfg.MetadataEnforcement),
			CreatedAt:           time.Now(),
			UpdatedAt:           time.Now(),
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
	key, err := ks.AuthenticateContext(context.Background(), rawKey)
	if err != nil {
		return nil
	}
	return key
}

// AuthenticateContext looks up rawKey and, if a revocation checker is configured,
// verifies revocation outside the store lock. If a concurrent SyncFromHashes
// replaces the map entry while the revocation check is in flight, identity is
// re-verified by key ID, hash, and active status rather than pointer equality so
// active keys are never rejected with 401 across a periodic key sync.
//
// Transient revocation-store errors return ErrAuthStoreUnavailable so callers
// fail closed with HTTP 503 + Retry-After instead of 401 invalid_api_key.
func (ks *KeyStore) AuthenticateContext(ctx context.Context, rawKey string) (*APIKey, error) {
	hash := HashKey(rawKey)

	ks.mu.RLock()
	key, ok := ks.byHash[hash]
	checkFn := ks.revocationCheck
	ks.mu.RUnlock()

	if !ok || !key.IsActive() {
		return nil, nil
	}

	if checkFn != nil {
		revoked, err := checkFn(ctx, key)
		if err != nil {
			return nil, fmt.Errorf("%w: %v", ErrAuthStoreUnavailable, err)
		}
		if revoked {
			return nil, nil
		}
		// Re-check identity (ID + hash + active status), never pointer equality,
		// so a concurrent periodic sync that swaps map entries cannot cause a
		// false nil/401 for an active key.
		ks.mu.RLock()
		cur, stillExists := ks.byHash[hash]
		ks.mu.RUnlock()
		if !stillExists || cur == nil || cur.ID != key.ID || cur.KeyHash != key.KeyHash || !cur.IsActive() {
			return nil, nil
		}
		key = cur
	}

	// Best-effort last-used timestamp — atomic pointer swap, no write lock needed.
	now := time.Now()
	key.lastUsedAt.Store(&now)
	return key, nil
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
func (ks *KeyStore) Create(name, owner string, models, providers []string, metadata map[string]string, enforcement string) (*APIKey, string) {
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

	key.MetadataEnforcement = metadataEnforcementOrOff(enforcement)
	ks.byHash[hash] = key
	ks.byID[id] = key

	return key, rawKey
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

// Update modifies key metadata.
func (ks *KeyStore) Update(id string, name, owner *string, models, providers []string, metadata map[string]string, enforcement string) (*APIKey, bool) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	key, ok := ks.byID[id]
	if !ok {
		return nil, false
	}

	next := key.clone()
	if enforcement != "" {
		next.MetadataEnforcement = metadataEnforcementOrOff(enforcement)
	}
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
	MetadataEnforcement string
	ID                  string
	Name                string
	Owner               string
	KeyHash             string
	KeyPrefix           string
	Models              []string
	Providers           []string
	Metadata            map[string]string
	ExpiresAt           *time.Time
}

// SyncedKeyFromContract checks and converts a key as the control plane sends
// it, both when the gateway pulls the key set and when Django pushes keys to
// POST /-/keys/sync.
func SyncedKeyFromContract(k *gatewayadmin.SyncedKey) (SyncedKey, error) {
	if k == nil || k.ID == "" || !isSHA256Hex(k.KeyHash) {
		return SyncedKey{}, errors.New("id and a hex SHA-256 key_hash are required")
	}
	if k.MetadataEnforcement != nil && !config.ValidMetadataEnforcement(*k.MetadataEnforcement) {
		return SyncedKey{}, errors.New("invalid metadata_enforcement")
	}
	key := SyncedKey{
		ID:        k.ID,
		KeyHash:   k.KeyHash,
		Models:    k.Models,
		Providers: k.Providers,
		Metadata:  k.Metadata,
	}
	if k.MetadataEnforcement != nil {
		key.MetadataEnforcement = *k.MetadataEnforcement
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
		keyUsage:            &keyUsage{},
		ID:                  id,
		KeyHash:             sk.KeyHash,
		KeyPrefix:           sk.KeyPrefix,
		Name:                sk.Name,
		Owner:               sk.Owner,
		Status:              "active",
		KeyType:             "byok",
		Source:              "sync",
		AllowedModels:       sk.Models,
		AllowedProviders:    sk.Providers,
		Metadata:            sk.Metadata,
		MetadataEnforcement: metadataEnforcementOrOff(sk.MetadataEnforcement),
		ExpiresAt:           sk.ExpiresAt,
		CreatedAt:           time.Now(),
		UpdatedAt:           time.Now(),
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
// An empty input leaves both indexes untouched. Returns the number of keys loaded.
func (ks *KeyStore) SyncFromHashes(keys []SyncedKey) int {
	// Guard: refuse to wipe all keys when the control plane returns an
	// empty set. This protects against transient errors (DB timeout,
	// partial response) that would otherwise cause a full blackout.
	if len(keys) == 0 {
		hasSyncedKey := func(index map[string]*APIKey) bool {
			for _, key := range index {
				if key.Source == "sync" {
					return true
				}
			}
			return false
		}
		ks.mu.RLock()
		hasSynced := hasSyncedKey(ks.byHash) || hasSyncedKey(ks.byID)
		ks.mu.RUnlock()
		if hasSynced {
			slog.Warn("key sync: received empty set but store has synced keys, skipping destructive sync")
		}
		return 0
	}

	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	defer ks.mu.Unlock()

	// Build replacement maps atomically, preserving config-sourced keys and
	// carrying forward keyUsage (lastUsedAt, creditBalance) for unchanged keys.
	// No previously synced key is copied into either new index, so a synced ID
	// left only in byID (a later duplicate hash took its byHash slot) cannot
	// block a replacement that reuses it.
	nextByHash := make(map[string]*APIKey, len(ks.byHash))
	nextByID := make(map[string]*APIKey, len(ks.byID))
	for hash, key := range ks.byHash {
		if key.Source != "sync" {
			nextByHash[hash] = key
			nextByID[key.ID] = key
		}
	}
	// Seed byID from its own index too: two configured IDs can share a hash,
	// leaving one of them only in byID, and it must stay resolvable and reserved.
	for id, key := range ks.byID {
		if key.Source != "sync" {
			nextByID[id] = key
		}
	}

	// Load the new set from the control plane.
	loaded := 0
	for _, sk := range keys {
		if sk.KeyHash == "" {
			continue
		}
		// Skip if hash belongs to a config key (config.yaml wins).
		if existing, exists := nextByHash[sk.KeyHash]; exists && existing.Source == "config" {
			continue
		}

		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		if refused[id] || idTaken(nextByID, id, sk) {
			continue
		}

		key := syncedKeyToAPIKey(sk, id)
		if prev, hadPrev := ks.byHash[sk.KeyHash]; hadPrev && prev != nil && prev.Source == "sync" && prev.ID == id {
			// Preserve existing usage counters and timestamps across syncs.
			key.keyUsage = prev.keyUsage
		}

		nextByHash[sk.KeyHash] = key
		nextByID[id] = key
		loaded++
	}

	ks.byHash = nextByHash
	ks.byID = nextByID

	return loaded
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

func metadataEnforcementOrOff(value string) string {
	if value == "" {
		return "off"
	}
	return value
}
