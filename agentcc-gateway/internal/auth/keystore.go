package auth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/netip"
	"slices"
	"sort"
	"strconv"
	"strings"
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
	Source              string            `json:"source"`   // "config", "sync" (control plane), "ephemeral", or "delegated" (in-process only)
	AllowedModels       []string          `json:"allowed_models,omitempty"`
	AllowedProviders    []string          `json:"allowed_providers,omitempty"`
	AllowedIPs          []string          `json:"allowed_ips,omitempty"`
	AllowedTools        []string          `json:"allowed_tools,omitempty"`
	DeniedTools         []string          `json:"denied_tools,omitempty"`
	MCPAllowedTools     []string          `json:"mcp_allowed_tools,omitempty"` // MCP only (bug 23): read through MCPToolLists
	MCPDeniedTools      []string          `json:"mcp_denied_tools,omitempty"`  // MCP only (bug 23): read through MCPToolLists
	RateLimitRPM        int               `json:"rate_limit_rpm,omitempty"`
	RateLimitTPM        int               `json:"rate_limit_tpm,omitempty"`
	Metadata            map[string]string `json:"metadata,omitempty"`
	CreatedAt           time.Time         `json:"created_at"`
	UpdatedAt           time.Time         `json:"updated_at"`
	ExpiresAt           *time.Time        `json:"expires_at,omitempty"`

	// PrevKeyHash is the hash of the secret a rotation replaced, which keeps
	// authenticating this key until PrevExpiresAt (TH-14033; see
	// keystore_rotation.go). Never serialized. Guarded by KeyStore.mu.
	PrevKeyHash string `json:"-"`
	// PrevExpiresAt is when the previous secret stops working. Guarded by
	// KeyStore.mu.
	PrevExpiresAt *time.Time `json:"previous_key_expires_at,omitempty"`

	// addedSeq and addedAt mark a key this process added with Create or
	// LoadFromHashes: the store's add sequence and its monotonic clock at the
	// insert. Both are zero for a key from config.yaml or from a full key
	// sync. Unlike CreatedAt, a sync never resets them.
	addedSeq uint64
	addedAt  time.Duration

	// lastUsedAt is updated atomically on every Authenticate call.
	lastUsedAt atomic.Pointer[time.Time] `json:"-"`

	// creditBalance stores microdollars (1 USD = 1,000,000) for managed keys.
	creditBalance atomic.Int64 `json:"-"`

	// mintedAt is when Create or an additive import first installed this key,
	// until a key sync lists it or it is revoked; zero for other keys.
	// CreatedAt cannot serve: sync rebuilds keys and stamps its own time.
	// Guarded by KeyStore.mu.
	mintedAt time.Time

	// createdExpiresAt is the expiry the admin API set when it created this
	// key (CreateExpiring); nil for other keys. An unversioned key sync that
	// rebuilds the key keeps it: such a list that carries no expiry for the
	// key, or a later one, never lengthens the key's life past it. A versioned
	// row is the control plane's own record of the key, which an admin may have
	// given a later expiry or none, so its expiry replaces this one. Guarded by
	// KeyStore.mu.
	createdExpiresAt *time.Time
}

// MCPToolLists returns the allow and deny lists the MCP path applies: the
// key's MCP lists, or, only when both are absent, allowed_tools and
// denied_tools as before, so an older key keeps its MCP filtering
// (NewKeyStore logs that deprecated fallback once per key). An empty
// mcp_allowed_tools list counts as set, which ends the fallback.
func (k *APIKey) MCPToolLists() (allowed, denied []string) {
	if k.mcpListsFallBack() {
		return k.AllowedTools, k.DeniedTools
	}
	return k.MCPAllowedTools, k.MCPDeniedTools
}

func (k *APIKey) mcpListsFallBack() bool {
	return k.MCPAllowedTools == nil && k.MCPDeniedTools == nil && (len(k.AllowedTools) > 0 || len(k.DeniedTools) > 0)
}

// BalanceUSD returns the current credit balance in USD.
func (k *APIKey) BalanceUSD() float64 {
	return MicrosToUSD(k.creditBalance.Load())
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
func (k *APIKey) BalanceMicros() int64 {
	return k.creditBalance.Load()
}

// IsManaged returns true if this is a managed key (credits-based).
func (k *APIKey) IsManaged() bool {
	return k.KeyType == "managed"
}

// CanAccessModel checks if this key is allowed to use the given model.
func (k *APIKey) CanAccessModel(model string) bool {
	return MatchesPatternList(k.AllowedModels, model)
}

// IsModelExcluded reports whether an explicit exclude rule in AllowedModels
// matches model.
func (k *APIKey) IsModelExcluded(model string) bool {
	return IsPatternExcluded(k.AllowedModels, model)
}

// CanAccessProvider checks if this key is allowed to use the given provider.
func (k *APIKey) CanAccessProvider(provider string) bool {
	return MatchesPatternList(k.AllowedProviders, provider)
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
	return k.lastUsedAt.Load()
}

// KeyStore manages API keys.
type KeyStore struct {
	mu     sync.RWMutex
	byHash map[string]*APIKey // SHA-256 hash → key
	byID   map[string]*APIKey // key ID → key
	// byPrevHash indexes the previous secret of rotated keys (previous hash
	// → key); see keystore_rotation.go. Guarded by mu.
	byPrevHash map[string]*APIKey
	// retiredHashes records, per key ID, every hash a rotation replaced on
	// this process (hash → key ID). A secret is never issued twice, so a
	// push naming one is older than what the store holds. Guarded by mu.
	retiredHashes map[string]string
	counter       int
	delegation    delegatedEligibility
	revocation    *keyRevocationCheck                                     // guarded by mu; nil only in single-instance mode
	sharedLookup  func(ctx context.Context, hash string) (*APIKey, error) // guarded by mu; nil in single-instance mode
	// revocationTurn is what SetRevocationCheckTurn set. Guarded by mu.
	revocationTurn func(context.Context) (done func(), err error)
	// orgsMet are the organizations whose keys were ever here, listMet whether a
	// control-plane list was, and onNewOrg what SetOnNewOrg set. Guarded by mu.
	orgsMet  map[string]struct{}
	listMet  bool
	onNewOrg func(orgID string, since time.Time)
	// gone holds, by hash, the keys that a key sync removed, with the time its list
	// was fetched, for as long as another replica's copy of one can last: the list
	// decides over the copy. Guarded by mu.
	gone map[string]time.Time
	// listedAt is when the latest list that names the control plane's keys was
	// fetched. An empty list that may be a fault names none. Guarded by mu.
	listedAt         time.Time
	bundleTierRanker func(tier string) int // optional config-driven tier priority ranker; guarded by mu

	// syncGrace is how long a key Create made survives key syncs whose list
	// lacks it (see SetSyncGrace). Guarded by mu.
	syncGrace time.Duration
	// lastListFetchedAt is when the key list last applied by a sync was
	// fetched; a list fetched before it is older and is ignored. Guarded by mu.
	lastListFetchedAt time.Time
	// now is the clock behind Create, the key sync's grace window and the
	// startup sync window; tests replace it via SetClock before using the store.
	now func() time.Time
	// createdAt is when this store was created on ks.now, bounding how long
	// KeySyncPending answers 503 gateway_starting. Guarded by mu.
	createdAt time.Time
	// listLoaded is set once a key list from the control plane has been
	// applied (syncFromList), and never cleared. See KeyListLoaded.
	listLoaded atomic.Bool
	// listApplied is set once any control-plane key list has been applied
	// (syncFromList), even one that has not yet settled config-seed conflicts.
	// It only decides KeySyncPending (unknown keys get 401 after it); readiness
	// and config seeds keep using listLoaded.
	listApplied atomic.Bool
	// startupWindowExpiredLogged records that the startup 503 window expiry
	// was logged once when no key list loaded in time.
	startupWindowExpiredLogged atomic.Bool
	// appHasNoKeyTable is whether the control plane's latest answer to a key
	// sync was 503 migrations_pending. See AppHasNoKeyTable.
	appHasNoKeyTable atomic.Bool

	// Immutable mode; the remaining fields are guarded by mu.
	controlPlane  bool
	configSeeds   map[string]string // original hash -> id, even after refusal
	blockedHashes map[string]bool   // negative knowledge survives empty lists
	configRefused map[string]int
	// latched733 is the 733 latch: set once a 733 answer (one
	// carrying the snapshot, KeySyncState.personKeysOnly) has been applied,
	// and never cleared, even when a later answer lacks the snapshot. From
	// then on, in control-plane mode, a synced key needs user_id on every
	// list and every additive push, every list drops each held synced key
	// without one (dropUnownedSyncedLocked), however non-authoritative it is,
	// and only an answer carrying config_conflicts settles the seeds
	// (conflictsAnsweredLocked). Before it, a pre-733 Django's list and push
	// load its org keys, as before 733. A push before any list needs no
	// owner either: that admits no more than a push already could (the admin
	// token that authorizes one can name any user_id, and a 733 Django never
	// pushes an unowned key), and the first list, if it is a 733 one, drops
	// what it pushed without an owner.
	latched733 bool
	// pre733 is whether, in control-plane mode, a pre-733 answer (no
	// snapshot) was applied before any 733 answer: the control plane is
	// pre-733 until the latch (ControlPlanePre733). Logged once.
	pre733 bool
	// latchHeldLogged is whether an answer without the snapshot after the
	// latch has been logged; once is enough.
	latchHeldLogged bool

	// Key sync ordering, guarded by mu. addSeq counts the keys added with
	// Create or LoadFromHashes; pullSeq numbers key sync pulls as they start;
	// appliedPullSeq is the latest pull whose response was applied.
	addSeq         uint64
	pullSeq        uint64
	appliedPullSeq uint64

	// newKeyGrace is how long a key added before a pull started is kept
	// through that pull's complete, empty response.
	newKeyGrace time.Duration

	// versions keeps, by key ID, the control plane's version of each synced
	// key the store holds: the highest version a versioned update applied
	// or a key list row loaded. The control plane raises a key's version
	// with every change to what the gateway is sent of it, so an update at
	// or below the version held, or a list row below it, is older than what
	// the store has and changes nothing (see UpdateVersioned and
	// syncFromListLocked). A key no versioned change has reached has none.
	// Guarded by mu.
	versions map[string]int64

	// monoNow reads the store's monotonic clock. Tests replace it.
	monoNow func() time.Duration
	// legacyConfigIDs holds the key_N id each managed config key had before
	// config keys moved to cfg_N. Fixed once NewKeyStore returns.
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
func NewKeyStore(cfg config.AuthConfig, controlPlane ...bool) *KeyStore {
	start := time.Now()
	ks := &KeyStore{
		byHash:        make(map[string]*APIKey),
		byPrevHash:    make(map[string]*APIKey),
		byID:          make(map[string]*APIKey),
		syncGrace:     config.DefaultKeySyncGrace,
		now:           time.Now,
		createdAt:     time.Now(),
		controlPlane:  len(controlPlane) > 0 && controlPlane[0],
		configSeeds:   make(map[string]string),
		blockedHashes: make(map[string]bool),
		configRefused: make(map[string]int),
		newKeyGrace:   keySyncNewKeyGrace(cfg.KeySyncNewKeyGraceSeconds),
		versions:      make(map[string]int64),
		monoNow:       func() time.Duration { return time.Since(start) },
	}

	for _, keyCfg := range cfg.Keys {
		if keyCfg.Key == "" {
			continue
		}

		hash := HashKey(keyCfg.Key)
		prefix := keyPrefix(keyCfg.Key)

		ks.counter++
		legacyID := fmt.Sprintf("key_%d", ks.counter)
		id := fmt.Sprintf("cfg_%d", ks.counter)

		var expiresAt *time.Time
		if keyCfg.ExpiresAt != "" {
			t, err := time.Parse(time.RFC3339, keyCfg.ExpiresAt)
			if err != nil {
				ks.configRefused["invalid_expires_at"]++
				slog.Error("config key refused", "id", id, "name", keyCfg.Name, "reason", "invalid_expires_at")
				continue
			}
			expiresAt = &t
		}

		keyType := keyCfg.KeyType
		if keyType == "" {
			keyType = "byok"
		}
		if keyType == "managed" {
			if ks.legacyConfigIDs == nil {
				ks.legacyConfigIDs = make(map[string]bool)
			}
			ks.legacyConfigIDs[legacyID] = true
		}

		if ks.controlPlane {
			_, hasOrg := keyCfg.Metadata["org_id"]
			_, hasUser := keyCfg.Metadata["user_id"]
			if keyType != "internal" || hasOrg || hasUser {
				ks.configRefused["not_deployment_identity"]++
				slog.Error("config key refused", "id", id, "reason", "not_deployment_identity")
				continue
			}
			if len(ks.configSeeds) >= 32 {
				ks.configRefused["seed_limit"]++
				slog.Error("config key refused", "id", id, "reason", "seed_limit")
				continue
			}
			ks.configSeeds[hash] = id
		}

		key := &APIKey{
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
			MCPAllowedTools:     keyCfg.MCPAllowedTools,
			MCPDeniedTools:      keyCfg.MCPDeniedTools,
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

		if expiresAt != nil {
			key.ExpiresAt = expiresAt
		}

		ks.byHash[hash] = key
		ks.byID[id] = key

		slog.Info("api key loaded", "name", key.Name, "prefix", key.KeyPrefix, "id", id)
		if key.mcpListsFallBack() {
			slog.Warn("api key: allowed_tools and denied_tools also filter its MCP tools; set mcp_allowed_tools or mcp_denied_tools instead (deprecated fallback)",
				"name", key.Name, "id", id)
		}
	}

	return ks
}

// Authenticate looks up a key by its raw value (hashes it first).
// Returns the canonical APIKey if found, nil otherwise. Read mutable fields
// through Snapshot, Peek, Identity or MetadataOf, not directly on this pointer.
// Uses direct map lookup on the SHA-256 hash — safe because SHA-256 is a
// one-way function and timing on hash comparisons doesn't leak the raw key.
func (ks *KeyStore) Authenticate(rawKey string) *APIKey {
	key, err := ks.AuthenticateContext(context.Background(), rawKey)
	if err != nil {
		return nil
	}
	return key
}

// AuthenticateContext verifies rawKey against the store and any configured
// revocation authority, returning ErrAuthStoreUnavailable on transient store errors.
func (ks *KeyStore) AuthenticateContext(ctx context.Context, rawKey string) (*APIKey, error) {
	key, _, err := ks.activeWithRevocationCtx(ctx, HashKey(rawKey), true)
	return key, err
}

// Identity is what a request may rely on about the key it authenticated with:
// a copy taken under the store lock, so a later Update cannot change it or race
// a reader of it.
type Identity struct {
	KeyID  string
	OrgID  string // the key's metadata org_id; "" for a key with no org
	UserID string // canonical person id from trusted issuance only; never an Owner label
	// KeyPrint names a key of the config file by its value. It is "" for a key
	// that is not of that file: its KeyID names it.
	KeyPrint string
	// Internal marks a key of type "internal": the deployment's own, set by its
	// config or control plane. No caller can set it.
	Internal bool
	// FromConfig marks a key of the gateway's own config, such as the backend's
	// from AGENTCC_INTERNAL_API_KEY, not one the control plane synced.
	FromConfig bool
}

func (k *APIKey) print() string {
	if k.Source != "config" {
		return ""
	}
	sum := sha256.Sum256([]byte("agentcc-config-key\x00" + k.KeyHash))
	return hex.EncodeToString(sum[:16])
}

// Identity returns key's identity, read under the store lock. It does not
// authenticate the key: callers must first apply status, expiry and revocation.
// Admin-token-authenticated Create and hash sync both count as control-plane
// issuance in standalone as well as control-plane mode: that transport may set
// reserved user_id. Config seeds never confer person identity in either mode.
func (ks *KeyStore) Identity(key *APIKey) Identity {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	id := Identity{
		KeyID: key.ID, OrgID: key.Metadata["org_id"], KeyPrint: key.print(),
		Internal: key.KeyType == "internal", FromConfig: key.Source == "config",
	}
	// Only the control-plane transport and verified in-process delegation
	// write authority metadata. Config seeds (including standalone ones) and
	// keys of unknown provenance never identify a person. The same canonical
	// UUID syntax as fe1 is exactly str(Django User.pk); do not normalize input.
	if key.Source == "sync" || key.Source == "delegated" || key.Source == "ephemeral" {
		if user := key.Metadata["user_id"]; uuidRE.MatchString(user) {
			id.UserID = user
		}
	}
	return id
}

// KeyPeek is what the early key peek reads about a key (the server's
// peekKeyOrgID), copied under the store lock, so an Update in flight never
// races it. Update replaces the metadata map and the allowed lists whole and
// never writes into them, so the copies keep the values they were read with.
type KeyPeek struct {
	KeyType          string
	AllowedModels    []string
	AllowedProviders []string
	Metadata         map[string]string
}

// Peek returns key's KeyPeek, read under the store lock.
func (ks *KeyStore) Peek(key *APIKey) KeyPeek {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	return KeyPeek{
		KeyType:          key.KeyType,
		AllowedModels:    key.AllowedModels,
		AllowedProviders: key.AllowedProviders,
		Metadata:         key.Metadata,
	}
}

// Snapshot returns a read-only view of key under the store lock, or nil.
// Maps and slices must not be modified: Update replaces them rather than
// mutating their contents. No atomic is copied after use; only its value is
// loaded into the new view. Credit mutations must use the canonical key from
// Get/Authenticate, never this detached view, so concurrent Update cannot lose
// deductions. Delegated principals are immutable and need no snapshot.
func (ks *KeyStore) Snapshot(key *APIKey) *APIKey {
	if key == nil {
		return nil
	}
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	return snapshotLocked(key)
}

// snapshotLocked is Snapshot for a caller that holds the store's lock.
func snapshotLocked(key *APIKey) *APIKey {
	view := &APIKey{
		ID:               key.ID,
		KeyHash:          key.KeyHash,
		KeyPrefix:        key.KeyPrefix,
		Name:             key.Name,
		Owner:            key.Owner,
		Status:           key.Status,
		KeyType:          key.KeyType,
		Source:           key.Source,
		AllowedModels:    key.AllowedModels,
		AllowedProviders: key.AllowedProviders,
		AllowedIPs:       key.AllowedIPs,
		AllowedTools:     key.AllowedTools,
		DeniedTools:      key.DeniedTools,
		MCPAllowedTools:  key.MCPAllowedTools,
		MCPDeniedTools:   key.MCPDeniedTools,
		RateLimitRPM:     key.RateLimitRPM,
		RateLimitTPM:     key.RateLimitTPM,
		Metadata:         key.Metadata,
		CreatedAt:        key.CreatedAt,
		UpdatedAt:        key.UpdatedAt,
		ExpiresAt:        key.ExpiresAt,
	}
	view.lastUsedAt.Store(key.lastUsedAt.Load())
	view.creditBalance.Store(key.creditBalance.Load())
	return view
}

// MetadataOf returns key's metadata map, read under the store lock. Update
// swaps in a new map rather than writing into this one, so the caller may
// read it without the lock afterwards; it must never write to it.
func (ks *KeyStore) MetadataOf(key *APIKey) map[string]string {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	return key.Metadata
}

// LookupActive finds an active key by its raw value, with its metadata read
// under the store lock, without counting it as used: for a route that does
// not accept keys but must recognise a scoped one (keyscope). nil when the
// key is unknown, revoked or expired.
func (ks *KeyStore) LookupActive(rawKey string) (*APIKey, map[string]string) {
	return ks.activeWithRevocation(HashKey(rawKey), false)
}

// SetSharedKeyLookup installs a shared-store fallback called when a key hash is
// not yet in this replica's local map (for example, a key just minted on
// another replica). Nil leaves single-instance local-only lookup in place.
func (ks *KeyStore) SetSharedKeyLookup(fn func(ctx context.Context, hash string) (*APIKey, error)) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.sharedLookup = fn
}

// lookupOrFetch resolves hash locally, falling back to sharedLookup on miss so
// a key created on another replica is immediately visible here without waiting
// for periodic control-plane sync. Locally revoked or blocked keys are never
// replaced.
func (ks *KeyStore) lookupOrFetch(ctx context.Context, hash string) *APIKey {
	ks.mu.RLock()
	if key := ks.lookupLocked(hash); key != nil {
		ks.mu.RUnlock()
		return key
	}
	lookup := ks.sharedLookup
	ks.mu.RUnlock()
	if lookup == nil {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	fetchCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
	fetched, err := lookup(fetchCtx, hash)
	cancel()
	if err != nil || fetched == nil || fetched.ID == "" || fetched.KeyHash != hash {
		return nil
	}

	ks.mu.Lock()
	defer ks.mu.Unlock()
	if existing := ks.lookupLocked(hash); existing != nil {
		return existing
	}
	if ks.blockedHashes[hash] || ks.retiredHashes[hash] != "" || ks.copyOutdatedLocked(fetched) {
		return nil
	}
	if existingByID := ks.byID[fetched.ID]; existingByID != nil {
		return nil
	}
	if fetched.mintedAt.IsZero() {
		fetched.mintedAt = ks.clock()
	}
	if fetched.ExpiresAt != nil && fetched.createdExpiresAt == nil {
		exp := *fetched.ExpiresAt
		fetched.createdExpiresAt = &exp
	}
	fetched.takeLimitsFromMetadata()
	ks.markAddedLocked(fetched)
	ks.meetOrgLocked(fetched.Metadata["org_id"], ks.now())
	ks.byHash[hash] = fetched
	ks.byID[fetched.ID] = fetched
	return fetched
}

// SharedKeyCopyLife is how long a replica's copy of a key it created or changed lasts
// for the others, which take it while the control plane's list does not have the key yet.
// The copy of an ephemeral key, which that list never has, lasts until the key expires.
const SharedKeyCopyLife = 15 * time.Minute

// copyOutdatedLocked reports whether the control plane has said more about a key than
// the copy of it that another replica left: a key sync removed the key, or a list that
// was fetched after the copy lacks it. An ephemeral key is never listed. The caller
// holds ks.mu.
func (ks *KeyStore) copyOutdatedLocked(shared *APIKey) bool {
	if _, removed := ks.gone[shared.KeyHash]; removed {
		return true
	}
	if shared.heldAsEphemeral(shared.CreatedAt, shared.ExpiresAt) {
		return false
	}
	return ks.listedAt.After(shared.UpdatedAt.Add(ks.syncGrace))
}

// removedLocked remembers those of hashes, the keys that the store had before the list
// fetched at was applied, that it has no more, and forgets the ones whose copies are
// gone by now. The caller holds ks.mu.
func (ks *KeyStore) removedLocked(at time.Time, hashes ...string) {
	if ks.gone == nil {
		ks.gone = make(map[string]time.Time)
	}
	for hash, removed := range ks.gone {
		if at.Sub(removed) > SharedKeyCopyLife {
			delete(ks.gone, hash)
		}
	}
	for _, hash := range hashes {
		if ks.byHash[hash] == nil {
			ks.gone[hash] = at
		}
	}
}

// Lookup finds a canonical key by its raw value without updating last-used
// metadata. Use Snapshot or a locked accessor before reading mutable fields.
func (ks *KeyStore) Lookup(rawKey string) *APIKey {
	return ks.lookupOrFetch(context.Background(), HashKey(rawKey))
}

// Get returns the canonical key by ID, including its live credit balance.
// Use Snapshot or a locked accessor before reading mutable fields.
func (ks *KeyStore) Get(id string) *APIKey {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	return ks.byID[id]
}

// IsActiveForOrg reports whether the key with id exists, is active (not revoked
// or expired), and belongs to orgID, all checked under the store lock.
func (ks *KeyStore) IsActiveForOrg(id, orgID string) bool {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	k := ks.byID[id]
	if k == nil || !k.IsActive() {
		return false
	}
	return k.Metadata["org_id"] == orgID
}

// SnapshotActiveForOrg returns a Snapshot of the key with id when IsActiveForOrg
// holds for it, or nil. The lookup, the check and the copy share one hold of the
// store lock, so no revoke, sync or update can come between them.
func (ks *KeyStore) SnapshotActiveForOrg(id, orgID string) *APIKey {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	k := ks.byID[id]
	if k == nil || !k.IsActive() || k.Metadata["org_id"] != orgID {
		return nil
	}
	return snapshotLocked(k)
}

// List returns all canonical keys. Snapshot each before reading mutable fields.
func (ks *KeyStore) List() []*APIKey {
	ks.mu.RLock()
	defer ks.mu.RUnlock()

	keys := make([]*APIKey, 0, len(ks.byID))
	for _, k := range ks.byID {
		keys = append(keys, k)
	}
	return keys
}

// SetSyncGrace sets how long a newly created or additively imported key survives
// a sync whose list may predate its positive control-plane row. A committed
// personal key is PENDING during its hash import, then becomes ACTIVE. Older
// callers create here before committing the control-plane row. Either list can
// miss the new key. A d of 0 or less is ignored; the default is
// config.DefaultKeySyncGrace. Main sets config's EffectiveKeySyncGrace.
func (ks *KeyStore) SetSyncGrace(d time.Duration) {
	if d <= 0 {
		return
	}
	ks.mu.Lock()
	ks.syncGrace = d
	ks.mu.Unlock()
}

// Create adds a new key. Returns the APIKey and the raw key value.
func (ks *KeyStore) Create(name, owner string, models, providers []string, metadata map[string]string, enforcement ...string) (*APIKey, string) {
	enforcementMode := ""
	if len(enforcement) > 0 {
		enforcementMode = enforcement[0]
	}
	return ks.create(name, owner, models, providers, metadata, enforcementMode, nil, "")
}

// CreateExpiring is Create for a key that authenticates only until expiresAt
// (nil: no expiry). The key is stored with its expiry already set, so it is
// never usable without it, and a later key sync keeps that expiry (see
// APIKey.createdExpiresAt). The caller checks that expiresAt is in the future.
func (ks *KeyStore) CreateExpiring(name, owner string, models, providers []string, metadata map[string]string, enforcement string, expiresAt *time.Time) (*APIKey, string) {
	return ks.create(name, owner, models, providers, metadata, enforcement, expiresAt, "")
}

// Metadata in which the control plane gives a key limits of its own, and which of them
// hold (names, with commas between). Keys made before they were held have the numbers
// alone: these stay notes, so that no key in use gets a limit that it never had.
const (
	metadataRateLimitRPM   = "rate_limit_rpm"
	metadataRateLimitTPM   = "rate_limit_tpm"
	metadataLimitsEnforced = "rate_limits_enforced"
)

// takeLimitsFromMetadata sets the key's own limits from the metadata that the control
// plane gives it. A key of the config file has its limits from there.
func (k *APIKey) takeLimitsFromMetadata() {
	if k.Source == "config" {
		return
	}
	held := strings.Split(k.Metadata[metadataLimitsEnforced], ",")
	limit := func(name string) int {
		n, err := strconv.Atoi(strings.TrimSpace(k.Metadata[name]))
		if err != nil || n < 0 || !slices.Contains(held, name) {
			return 0
		}
		return n
	}
	if rpm := limit(metadataRateLimitRPM); rpm != k.RateLimitRPM {
		k.RateLimitRPM = rpm
	}
	if tpm := limit(metadataRateLimitTPM); tpm != k.RateLimitTPM {
		k.RateLimitTPM = tpm
	}
}

// LimitsOnlyTighten reports whether the key's own limits cannot lift one that its
// organization or the node sets for every key: whoever may make a key chooses them. The
// operator's own, in the config file, replace those.
func (k *APIKey) LimitsOnlyTighten() bool { return k.Source != "config" }

// OwnLimits returns the limits per minute of the key with this ID, 0 for none, and its
// LimitsOnlyTighten, read under the store lock: an edit of the key changes them.
func (ks *KeyStore) OwnLimits(id string) (rpm, tpm int, onlyTighten bool) {
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	key := ks.byID[id]
	if key == nil {
		return 0, 0, false
	}
	return key.RateLimitRPM, key.RateLimitTPM, key.LimitsOnlyTighten()
}

// metadataExpiry is the expiry an ephemeral key's metadata asks for:
// expires_at (RFC 3339, with or without fractional seconds), else a positive
// ttl_seconds from now. nil when neither is set or parses.
func metadataExpiry(metadata map[string]string, now time.Time) *time.Time {
	if rawExp := strings.TrimSpace(metadata["expires_at"]); rawExp != "" {
		if parsed, err := time.Parse(time.RFC3339Nano, rawExp); err == nil {
			return &parsed
		}
		if parsed, err := time.Parse(time.RFC3339, rawExp); err == nil {
			return &parsed
		}
	}
	if rawTTL := strings.TrimSpace(metadata["ttl_seconds"]); rawTTL != "" {
		if ttlSec, err := strconv.Atoi(rawTTL); err == nil && ttlSec > 0 {
			t := now.Add(time.Duration(ttlSec) * time.Second)
			return &t
		}
	}
	return nil
}

// KeyTypePlatformSandbox is the type of a key the platform mints for one of
// its own sandbox runs. Such a key may call the gateway's own providers, not
// only its org's, and is otherwise a customer key: its model list, expiry,
// budget and limits all hold. Only CreatePlatformSandbox sets it; the key
// sync and the config file never do.
const KeyTypePlatformSandbox = "platform_sandbox"

// ErrPlatformSandboxKeyUnbounded is CreatePlatformSandbox's refusal of a key
// with no model list or no expiry within maxHeldEphemeralKeyLife.
var ErrPlatformSandboxKeyUnbounded = errors.New("a platform_sandbox key requires models and an expires_at at most 24 hours ahead")

// CreatePlatformSandbox is CreateExpiring for a KeyTypePlatformSandbox key.
// The key must name its models and expire within maxHeldEphemeralKeyLife, so
// its reach into the gateway's own providers is always bounded.
func (ks *KeyStore) CreatePlatformSandbox(name, owner string, models, providers []string, metadata map[string]string, enforcement string, expiresAt *time.Time) (*APIKey, string, error) {
	ks.mu.RLock()
	now := ks.now()
	ks.mu.RUnlock()
	if len(models) == 0 || expiresAt == nil || expiresAt.Sub(now) > maxHeldEphemeralKeyLife {
		return nil, "", ErrPlatformSandboxKeyUnbounded
	}
	key, rawKey := ks.create(name, owner, models, providers, metadata, enforcement, expiresAt, KeyTypePlatformSandbox)
	return key, rawKey, nil
}

func (ks *KeyStore) create(name, owner string, models, providers []string, metadata map[string]string, enforcementMode string, expiresAt *time.Time, keyType string) (*APIKey, string) {
	// Defense-in-depth: block caller-supplied bundle_* and billing_mode metadata
	// on key creation (these may only be populated by control-plane key sync or
	// operator config seeds, never via key creation).
	for k := range metadata {
		if k == "billing_mode" || strings.HasPrefix(k, "bundle_") {
			return nil, ""
		}
	}
	// Own the authority map: the caller cannot mutate it after Create.
	ownedMetadata := make(map[string]string, len(metadata))
	for name, value := range metadata {
		ownedMetadata[name] = value
	}
	metadata = ownedMetadata
	rawKey := generateKey()
	hash := HashKey(rawKey)
	prefix := keyPrefix(rawKey)

	ks.mu.Lock()
	defer ks.mu.Unlock()

	// In control-plane mode, require org_id and user_id unless the store has
	// applied a pre-733 key list and has not yet latched 733 semantics.
	// Checked under ks.mu so a concurrent 733 sync cannot race with Create.
	if ks.controlPlane && (!ks.pre733 || ks.latched733) && !personMetadata(metadata) {
		return nil, ""
	}

	id := newKeyID()
	for ks.byID[id] != nil {
		id = newKeyID()
	}

	now := ks.now()
	// A platform-minted ephemeral key (a sandbox run's key) may carry its
	// expiry in metadata instead of the admin API's expires_at: honour
	// metadata expires_at (RFC 3339) or ttl_seconds when none was passed. On
	// any other key these names are the customer's own tags and set no expiry.
	ephemeral := strings.EqualFold(strings.TrimSpace(metadata["ephemeral"]), "true")
	if ephemeral && expiresAt == nil {
		expiresAt = metadataExpiry(metadata, now)
	}
	source := "sync"
	if ephemeral && expiresAt != nil {
		// Kept through key syncs until it expires (the control plane never
		// lists it); an ephemeral key always has an expiry, so it cannot
		// outlive a sync forever.
		source = "ephemeral"
	}

	key := &APIKey{
		ID:               id,
		KeyHash:          hash,
		KeyPrefix:        prefix,
		Name:             name,
		Owner:            owner,
		Status:           "active",
		KeyType:          keyType,
		Source:           source,
		AllowedModels:    models,
		AllowedProviders: providers,
		Metadata:         metadata,
		CreatedAt:        now,
		UpdatedAt:        now,
		mintedAt:         now, // a sync that misses it inside the grace window keeps it
	}
	key.takeLimitsFromMetadata()
	if expiresAt != nil {
		expires := *expiresAt
		key.ExpiresAt = &expires
		key.createdExpiresAt = &expires
	}
	ks.markAddedLocked(key)

	key.MetadataEnforcement = metadataEnforcementOrOff(enforcementMode)
	ks.meetOrgLocked(key.Metadata["org_id"], ks.now())
	ks.byHash[hash] = key
	ks.byID[id] = key

	return key, rawKey
}

// maxHeldEphemeralKeyLife is the longest life a key sync holds an unlisted
// ephemeral key for: the platform's longest sandbox key life, plus room for
// the minting host's clock running ahead of the gateway's.
const maxHeldEphemeralKeyLife = 24*time.Hour + 5*time.Minute

// heldUntilExpiry reports whether a key sync at fetchedAt keeps this key,
// created here and not listed, past the new-key grace: an ephemeral key
// (metadata ephemeral=true) the admin API created with an expiry at most
// maxHeldEphemeralKeyLife after its mint, until that expiry. The control
// plane never lists such a key (a sandbox run's has no row there). Revoke
// clears mintedAt, so a revoked key is never held. The caller holds ks.mu.
func (k *APIKey) heldUntilExpiry(fetchedAt time.Time) bool {
	if k.mintedAt.IsZero() || k.Status == "revoked" || !k.heldAsEphemeral(k.mintedAt, k.createdExpiresAt) {
		return false
	}
	return fetchedAt.Before(*k.createdExpiresAt)
}

// heldAsEphemeral reports whether k is an ephemeral key, made and to expire at these
// times, that the gateways hold though the control plane lists none.
func (k *APIKey) heldAsEphemeral(made time.Time, expires *time.Time) bool {
	return k.Metadata["ephemeral"] == "true" && expires != nil && expires.Sub(made) <= maxHeldEphemeralKeyLife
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

// Revoke marks a key as revoked. It also ends the key's sync grace window,
// so the next sync whose list lacks the key removes it.
func (ks *KeyStore) Revoke(id string) bool {
	revoked, _ := ks.RevokeWithIdentity(id)
	return revoked
}

// ErrKeyNotFound is returned by Update for an unknown key ID.
var ErrKeyNotFound = errors.New("key not found")

// reservedMetadataKeys are the key metadata names a tenant may never set. The
// auth plugin copies a key's metadata into the request as "key_<name>", so a
// name is reserved when the gateway reads key_<name> as authority, or when
// key_<name> would stand in for one of the key's own fields:
//   - authority (authorityMetadataKeys): org_id picks the org whose config,
//     provider credentials, budgets and guardrails the key uses; access_groups
//     grants model access groups; role is the RBAC role; team picks the RBAC
//     team (its role, member roles and model list) and the team budget the
//     key's spend counts against; allow_policy_override lets a request choose
//     its guardrail policy; workspace_id is the workspace the per-workspace
//     managed-tools switch applies to.
//   - the key's own fields: "type" would replace key_type, which decides
//     whether a managed key pays for its requests and whether a request is
//     logged at all; key_type goes with it. id, name and owner would read as
//     the key's identity (key_id, key_name, key_owner) in the request log,
//     next to the real auth_key_id, auth_key_name and auth_key_owner.
//
// The platform sets the authority entries when a key is created and they never
// change afterwards. Django rejects the same list
// (RESERVED_KEY_METADATA in futureagi/agentcc/validators.py); a Django test
// parses this map literal, so keep its shape.
var reservedMetadataKeys = map[string]struct{}{
	"org_id":                {},
	"user_id":               {},
	"access_groups":         {},
	"type":                  {},
	"key_type":              {},
	"role":                  {},
	"allow_policy_override": {},
	"team":                  {},
	"id":                    {},
	"name":                  {},
	"owner":                 {},
	"workspace_id":          {}, // the workspace a key is issued for: authority for the per-workspace managed-tools switch
	"mcp_personal":          {}, // MCP personal key (reserved); only the MCP credential flow sets it, with a server-owned user id
	// The key may act for the org's end users (X-Agentcc-End-User): only the
	// control plane sets it, never a tenant's metadata.
	"end_users": {},
	// A platform-minted key's scope and spend budget (internal/keyscope):
	// only the control plane sets them, from records no tenant can write.
	"scopes":           {},
	"budget_limit_usd": {},
	"budget_period":    {},
	// A platform-minted key's billing (billing: platform_funded) and bundle
	// billing mode (billing_mode: bundle_only | bundle_then_wallet) and bundle
	// seat entitlement fields: only the control plane sync sets them, never a
	// tenant on key create or update.
	"billing":                 {},
	"billing_mode":            {},
	"bundle_account_age_days": {},
	"bundle_promo":            {},
	"bundle_promo_expires_at": {},
	"bundle_seat_user_id":     {},
	"bundle_tier":             {},
	// Privileged account-pool / proxy markers: tenants may never set them on
	// customer API keys (Security P0-1).
	"is_admin":         {},
	"internal_service": {},
}

// authorityMetadataKeys are the reserved entries the gateway reads as
// authority. The auth plugin writes each to the request as key_<name> from the
// key's own metadata, after the labels, and drops every other reserved name.
var authorityMetadataKeys = []string{"org_id", "user_id", "access_groups", "role", "team", "allow_policy_override", "workspace_id"}

// IsReservedMetadataKey reports whether name is a reserved key metadata name:
// one a tenant may not set, and that the auth plugin never copies as a label.
func IsReservedMetadataKey(name string) bool {
	if _, reserved := reservedMetadataKeys[name]; reserved {
		return true
	}
	return strings.HasPrefix(name, "bundle_")
}

// ReservedMetadataKeys returns every reserved key metadata name, sorted.
func ReservedMetadataKeys() []string {
	names := make([]string, 0, len(reservedMetadataKeys))
	for name := range reservedMetadataKeys {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

// AuthorityMetadataKeys returns the reserved metadata entries the gateway reads
// as authority, in a new slice.
func AuthorityMetadataKeys() []string {
	return append([]string(nil), authorityMetadataKeys...)
}

// platformSetMetadataKeys are the reserved names a key takes from the admin
// API (POST /-/keys) and from the key sync: the platform binds org_id to every
// key it creates or syncs, and sets allow_policy_override on its own
// guardrail playground key. A platform-minted key may also carry its scope
// and spend budget (scopes, budget_limit_usd, budget_period; see
// internal/keyscope) and, on a key the platform pays for itself, its billing
// (billing: platform_funded; see models.PlatformFunded). A mint that sets them
// must take them from records no tenant can write and send them on the create
// and on every sync, since they only narrow a key and the sync rebuilds each
// key from its payload. The only such mint in this build is Simulate's sandbox
// key (simulate/services/sandbox_ephemeral_key.py): it sets budget_limit_usd
// and budget_period from settings no tenant can write, org_id and, on a
// platform-org key, billing from the platform's own records, never scopes.
// The sync clause does not apply to it: the control plane never lists a
// sandbox key, so the sync never rebuilds it; it is held as minted until it
// expires or is revoked (APIKey.heldUntilExpiry).
// The other reserved names never come from the platform (Django drops them
// before it calls the gateway): access_groups, role and team are authority a
// config-file key may hold, type, key_type, id, name and owner would stand in
// for the key's own fields, and mcp_personal is set only by the per-user connect flow, which this
// build does not have. Kept apart from reservedMetadataKeys, whose literal a
// Django parity test parses.
var platformSetMetadataKeys = map[string]struct{}{
	"org_id":                  {},
	"workspace_id":            {},
	"user_id":                 {},
	"allow_policy_override":   {},
	"scopes":                  {},
	"budget_limit_usd":        {},
	"budget_period":           {},
	"billing":                 {},
	"billing_mode":            {},
	"bundle_account_age_days": {},
	"bundle_promo":            {},
	"bundle_promo_expires_at": {},
	"bundle_seat_user_id":     {},
	"bundle_tier":             {},
	"end_users":               {},
}

func isSyncSettableReservedKey(k string) bool {
	if _, ok := platformSetMetadataKeys[k]; ok {
		return true
	}
	return strings.HasPrefix(k, "bundle_")
}

// NotPlatformSetMetadata returns the reserved names in metadata that the
// control-plane key sync never takes, in order.
func NotPlatformSetMetadata(metadata map[string]string) []string {
	var names []string
	for k := range metadata {
		if IsReservedMetadataKey(k) && !isSyncSettableReservedKey(k) {
			names = append(names, k)
		}
	}
	sort.Strings(names)
	return names
}

// NotCreateSettableMetadata returns the reserved metadata names that POST /-/keys
// and KeyStore.Create must reject. In addition to every non-platform-settable
// reserved key, caller-supplied bundle_* and billing_mode entries are strictly
// forbidden on key creation (they may only arrive via control-plane key sync).
func NotCreateSettableMetadata(metadata map[string]string) []string {
	var names []string
	for k := range metadata {
		if k == "billing_mode" || strings.HasPrefix(k, "bundle_") {
			names = append(names, k)
			continue
		}
		if IsReservedMetadataKey(k) && !isSyncSettableReservedKey(k) {
			names = append(names, k)
		}
	}
	sort.Strings(names)
	return names
}

// withoutNotPlatformSetMetadata is metadata without the reserved names the
// key sync never takes: metadata itself when it holds none, else a copy.
func withoutNotPlatformSetMetadata(metadata map[string]string) map[string]string {
	if len(NotPlatformSetMetadata(metadata)) == 0 {
		return metadata
	}
	kept := make(map[string]string, len(metadata))
	for k, v := range metadata {
		if !IsReservedMetadataKey(k) || isSyncSettableReservedKey(k) {
			kept[k] = v
		}
	}
	return kept
}

// SetBundleTierRanker installs a config-driven priority ranker used by
// BundleSeatMetadata when a seat holds multiple active bundle keys.
func (ks *KeyStore) SetBundleTierRanker(fn func(tier string) int) {
	if ks == nil {
		return
	}
	ks.mu.Lock()
	ks.bundleTierRanker = fn
	ks.mu.Unlock()
}

// defaultBundleTierRank computes a generic, schema-driven deterministic priority
// when no deployment tier ranker is installed (non-promo beats promo, wallet
// fallback beats bundle-only, and explicit numeric bundle_tier_priority wins).
func defaultBundleTierRank(md map[string]string) int {
	if raw := strings.TrimSpace(md["bundle_tier_priority"]); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil {
			return n
		}
	}
	rank := 1
	if !strings.EqualFold(strings.TrimSpace(md["bundle_promo"]), "true") {
		rank += 2
	}
	if strings.EqualFold(strings.TrimSpace(md["billing_mode"]), "bundle_then_wallet") {
		rank += 1
	}
	return rank
}

// BundleSeatMetadata returns a deterministic copy of the synced/config bundle
// entitlement metadata for an active (orgID, userID) seat, if present in the
// key store. Used by verified fe1 Console/Eval delegated envelopes to resolve
// the seat's authoritative bundle tier, promo expiry, and billing mode.
func (ks *KeyStore) BundleSeatMetadata(orgID, userID string) map[string]string {
	if ks == nil || orgID == "" || userID == "" {
		return nil
	}
	ks.mu.RLock()
	defer ks.mu.RUnlock()
	var best *APIKey
	bestRank := -1
	for _, key := range ks.byID {
		if key == nil || !key.IsActive() || len(key.Metadata) == 0 {
			continue
		}
		tier := strings.TrimSpace(key.Metadata["bundle_tier"])
		if tier == "" || strings.EqualFold(tier, "inactive") {
			continue
		}
		if strings.TrimSpace(key.Metadata["org_id"]) != orgID {
			continue
		}
		seatUID := strings.TrimSpace(key.Metadata["bundle_seat_user_id"])
		if seatUID == "" {
			seatUID = strings.TrimSpace(key.Metadata["user_id"])
		}
		if seatUID != userID {
			continue
		}
		var rank int
		if ks.bundleTierRanker != nil {
			rank = ks.bundleTierRanker(tier)
		} else {
			rank = defaultBundleTierRank(key.Metadata)
		}
		if best == nil || rank > bestRank || (rank == bestRank && key.ID < best.ID) {
			best = key
			bestRank = rank
		}
	}
	if best == nil {
		return nil
	}
	cp := make(map[string]string, len(best.Metadata))
	for mk, mv := range best.Metadata {
		cp[mk] = mv
	}
	return cp
}

// ReservedMetadataError is returned by Update for a metadata change to a
// reserved entry. Keys lists them in order.
type ReservedMetadataError struct {
	Keys []string
}

func (e *ReservedMetadataError) Error() string {
	return fmt.Sprintf("metadata %s cannot be changed on an existing key: it is set when the key is created",
		strings.Join(e.Keys, ", "))
}

// reservedChanges returns the reserved entries metadata would change on key,
// in order. Setting one to the value it already has is not a change.
// Platform-managed bundle_* keys are also immutable via key updates.
func reservedChanges(key *APIKey, metadata map[string]string) []string {
	var changed []string
	for k, v := range metadata {
		if !IsReservedMetadataKey(k) && !strings.HasPrefix(k, "bundle_") {
			continue
		}
		if current, set := key.Metadata[k]; !set || current != v {
			changed = append(changed, k)
		}
	}
	sort.Strings(changed)
	return changed
}

// Update modifies a key. Metadata is merged into a copy of the key's own, which
// then replaces it; a change to a reserved entry fails with a
// *ReservedMetadataError and changes nothing, so an update can never move a key
// to another org.
// ValidateAllowedIPs checks and normalizes a list of IPv4, IPv6, or CIDR
// entries for per-key IP allowlists.
func ValidateAllowedIPs(raw []string) ([]string, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	cleaned := make([]string, 0, len(raw))
	for _, entry := range raw {
		trimmed := strings.TrimSpace(entry)
		if trimmed == "" {
			return nil, errors.New("allowed_ips entries must be non-empty IP addresses or CIDR ranges")
		}
		if strings.Contains(trimmed, "/") {
			if _, err := netip.ParsePrefix(trimmed); err != nil {
				return nil, fmt.Errorf("invalid CIDR in allowed_ips: %q", trimmed)
			}
		} else {
			if _, err := netip.ParseAddr(trimmed); err != nil {
				return nil, fmt.Errorf("invalid IP address in allowed_ips: %q", trimmed)
			}
		}
		cleaned = append(cleaned, trimmed)
	}
	return cleaned, nil
}

func (ks *KeyStore) Update(id string, name, owner *string, models, providers []string, metadata map[string]string, enforcement ...string) (*APIKey, error) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	key, ok := ks.byID[id]
	if !ok {
		return nil, ErrKeyNotFound
	}
	return ks.updateLocked(key, name, owner, models, providers, metadata, nil, enforcement...)
}

// UpdateVersioned is Update at version, the control plane's version of the
// key; 0, from a control plane that predates versions, is Update. A versioned
// update of a synced key applies only when version is above the version the
// store holds for it (see KeyStore.versions): at or below it, the store
// already has this change or a newer one, and the key is returned as it is.
// An applied one records version. A config.yaml key is updated as Update
// does, and keeps no version.
func (ks *KeyStore) UpdateVersioned(id string, version int64, name, owner *string, models, providers []string, metadata map[string]string, enforcement ...string) (*APIKey, error) {
	return ks.UpdateVersionedWithAllowedIPs(id, version, name, owner, models, providers, metadata, nil, enforcement...)
}

// UpdateVersionedWithAllowedIPs is UpdateVersioned with an optional allowed_ips
// replacement applied atomically under the same version check. A nil slice
// leaves AllowedIPs unchanged; a non-nil empty slice clears AllowedIPs.
func (ks *KeyStore) UpdateVersionedWithAllowedIPs(id string, version int64, name, owner *string, models, providers []string, metadata map[string]string, allowedIPs []string, enforcement ...string) (*APIKey, error) {
	return ks.UpdateVersionedWithExpiry(id, version, name, owner, models, providers, metadata, allowedIPs, nil, enforcement...)
}

// KeyExpiry is a change of a key's expiry, to none when At is nil.
type KeyExpiry struct{ At *time.Time }

// UpdateVersionedWithExpiry is UpdateVersionedWithAllowedIPs with an optional change of
// the key's expiry under the same version check. A nil expiry leaves it unchanged; the
// next list of the control plane then brings a change of it.
func (ks *KeyStore) UpdateVersionedWithExpiry(id string, version int64, name, owner *string, models, providers []string, metadata map[string]string, allowedIPs []string, expiry *KeyExpiry, enforcement ...string) (*APIKey, error) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	key, ok := ks.byID[id]
	if !ok {
		return nil, ErrKeyNotFound
	}
	versioned := version > 0 && key.Source != "config"
	if versioned && version <= ks.versions[id] {
		return key, nil
	}
	next, err := ks.updateLocked(key, name, owner, models, providers, metadata, allowedIPs, enforcement...)
	if err != nil {
		return nil, err
	}
	if expiry != nil {
		next.ExpiresAt = expiry.At
		if next.createdExpiresAt != nil {
			next.createdExpiresAt = expiry.At
		}
	}
	if versioned {
		ks.versions[id] = version
	}
	return next, nil
}

// SetAllowedIPs replaces a key's allowed IP/CIDR list copy-on-write.
func (ks *KeyStore) SetAllowedIPs(id string, allowedIPs []string) (*APIKey, error) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	key, ok := ks.byID[id]
	if !ok {
		return nil, ErrKeyNotFound
	}
	if len(allowedIPs) == 0 {
		key.AllowedIPs = nil
	} else {
		cp := make([]string, len(allowedIPs))
		copy(cp, allowedIPs)
		key.AllowedIPs = cp
	}
	key.UpdatedAt = ks.now()
	return key, nil
}

// updateLocked applies an update to key; see Update. The caller holds ks.mu.
func (ks *KeyStore) updateLocked(key *APIKey, name, owner *string, models, providers []string, metadata map[string]string, allowedIPs []string, enforcement ...string) (*APIKey, error) {
	if changed := reservedChanges(key, metadata); len(changed) > 0 {
		return nil, &ReservedMetadataError{Keys: changed}
	}

	if len(enforcement) > 0 && enforcement[0] != "" {
		key.MetadataEnforcement = metadataEnforcementOrOff(enforcement[0])
	}
	if name != nil {
		key.Name = *name
	}
	if owner != nil {
		key.Owner = *owner
	}
	if models != nil {
		key.AllowedModels = models
	}
	if providers != nil {
		key.AllowedProviders = providers
	}
	if allowedIPs != nil {
		if len(allowedIPs) == 0 {
			key.AllowedIPs = nil
		} else {
			cp := make([]string, len(allowedIPs))
			copy(cp, allowedIPs)
			key.AllowedIPs = cp
		}
	}
	if metadata != nil {
		// Copy on write: in-flight requests range over key.Metadata without
		// ks.mu (the auth plugin copies it into the request), and a write into
		// that map aborts the whole process with "concurrent map iteration and
		// map write". Readers keep the map they loaded; it never changes.
		merged := make(map[string]string, len(key.Metadata)+len(metadata))
		for k, v := range key.Metadata {
			merged[k] = v
		}
		for k, v := range metadata {
			merged[k] = v
		}
		key.Metadata = merged
		key.takeLimitsFromMetadata()
	}
	key.UpdatedAt = ks.now()

	return key, nil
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
	AllowedIPs          []string
	Metadata            map[string]string
	CreatedAt           *time.Time
	ExpiresAt           *time.Time
	// Version is the control plane's version of the key, from the key list's
	// versions map; 0 from a control plane that predates versions and for a
	// pushed key.
	Version int64
	KeyType string
	// PrevKeyHash and PrevExpiresAt describe a secret rotation (TH-14033):
	// PrevExpiresAt marks a key whose hash was replaced in place, and
	// PrevKeyHash, when set, is the replaced secret that keeps working until
	// PrevExpiresAt.
	PrevKeyHash   string
	PrevExpiresAt *time.Time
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
	allowedIPs, err := ValidateAllowedIPs(k.AllowedIps)
	if err != nil {
		return SyncedKey{}, err
	}
	key := SyncedKey{
		ID:         k.ID,
		KeyHash:    strings.ToLower(k.KeyHash),
		Models:     k.Models,
		Providers:  k.Providers,
		AllowedIPs: allowedIPs,
		Metadata:   k.Metadata,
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
	if k.CreatedAt != nil && strings.TrimSpace(*k.CreatedAt) != "" {
		t, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(*k.CreatedAt))
		if err != nil {
			t, err = time.Parse(time.RFC3339, strings.TrimSpace(*k.CreatedAt))
			if err != nil {
				return SyncedKey{}, fmt.Errorf("created_at: %w", err)
			}
		}
		key.CreatedAt = &t
	}
	if k.ExpiresAt != nil {
		t, err := time.Parse(time.RFC3339, *k.ExpiresAt)
		if err != nil {
			return SyncedKey{}, fmt.Errorf("expires_at: %w", err)
		}
		key.ExpiresAt = &t
	}
	if k.KeyType != nil {
		key.KeyType = *k.KeyType
	}
	if key.KeyType != "" && key.KeyType != "byok" && key.KeyType != "internal" {
		return SyncedKey{}, errors.New("unsupported key type")
	}
	if key.KeyType == "internal" && (!strings.HasPrefix(key.ID, "harness_authoring_") || key.ExpiresAt == nil || len(key.Models) == 0) {
		return SyncedKey{}, errors.New("internal imports require an expiring, model-scoped authoring key")
	}
	if k.PreviousKeyHash != nil && *k.PreviousKeyHash != "" {
		if !isSHA256Hex(*k.PreviousKeyHash) {
			return SyncedKey{}, errors.New("previous_key_hash must be a hex SHA-256")
		}
		key.PrevKeyHash = strings.ToLower(*k.PreviousKeyHash)
	}
	if k.PreviousKeyExpiresAt != nil && strings.TrimSpace(*k.PreviousKeyExpiresAt) != "" {
		t, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(*k.PreviousKeyExpiresAt))
		if err != nil {
			return SyncedKey{}, fmt.Errorf("previous_key_expires_at: %w", err)
		}
		key.PrevExpiresAt = &t
	} else if key.PrevKeyHash != "" {
		return SyncedKey{}, errors.New("previous_key_hash requires previous_key_expires_at")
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
	now := time.Now()
	createdAt := now
	if sk.CreatedAt != nil && !sk.CreatedAt.IsZero() {
		createdAt = *sk.CreatedAt
	}
	key := newSyncedAPIKey(sk, id, createdAt, now)
	key.takeLimitsFromMetadata()
	applyPreviousSecret(key, sk)
	return key
}

func newSyncedAPIKey(sk SyncedKey, id string, createdAt, now time.Time) *APIKey {
	keyType := "byok"
	if sk.KeyType == "internal" {
		keyType = "internal"
	}
	return &APIKey{
		ID:                  id,
		KeyHash:             sk.KeyHash,
		KeyPrefix:           sk.KeyPrefix,
		Name:                sk.Name,
		Owner:               sk.Owner,
		Status:              "active",
		KeyType:             keyType,
		Source:              "sync",
		AllowedModels:       sk.Models,
		AllowedProviders:    sk.Providers,
		AllowedIPs:          sk.AllowedIPs,
		Metadata:            withoutNotPlatformSetMetadata(sk.Metadata),
		MetadataEnforcement: metadataEnforcementOrOff(sk.MetadataEnforcement),
		ExpiresAt:           sk.ExpiresAt,
		CreatedAt:           createdAt,
		UpdatedAt:           now,
	}
}

// LoadFromHashes merges control-plane keys (identified by pre-computed hashes)
// into the store. Keys whose hash already exists are skipped (config.yaml wins).
// Newly added hashes receive the same sync grace as Create. Duplicates do not
// renew that window, and retirement/revocation facts always override it.
// Returns the number of new keys added.
func (ks *KeyStore) LoadFromHashes(keys []SyncedKey) int {
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	refused, newlyRefused := ks.recheckLegacyBalanceLocked(keys, refused)
	added := 0
	for _, sk := range keys {
		if sk.KeyHash == "" || refused[sk.ID] {
			continue
		}
		if ks.refuseSyncedHash(sk, ks.latched733) || ks.blockedHashes[sk.KeyHash] {
			continue
		}
		if existing, exists := ks.byHash[sk.KeyHash]; exists {
			// The key already holds this secret: apply any notice updates to
			// its previous secret, prefix, and expiry without waiting for the
			// next periodic walk.
			ks.applyNoticeUpdateLocked(existing, sk)
			continue
		}

		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		// A secret rotation: the same key under a new hash (either with a
		// grace expiry or naming the replaced hash directly).
		if existing := ks.byID[id]; existing != nil && isRotationNotice(existing, sk) {
			if ks.rotateLocked(existing, sk) {
				added++
			}
			continue
		}
		if idTaken(ks.byID, id, sk) {
			continue
		}

		key := syncedKeyToAPIKey(sk, id)
		// Additive imports include committed personal-key creation. A pull
		// fetched before this import (or during local PENDING) can omit it.
		// Reuse Create's bounded grace; explicit negative facts still clear it.
		key.mintedAt = ks.now()
		ks.markAddedLocked(key)

		ks.meetOrgLocked(key.Metadata["org_id"], ks.now())
		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		ks.indexPrevLocked(key)
		added++
	}
	ks.mu.Unlock()

	logLegacyBalanceRefusals(newlyRefused)
	return added
}

// SyncFromHashes replaces all control-plane-sourced keys with the given set.
// Keys loaded from config.yaml (Source="config") are preserved. Keys from a
// previous sync that are no longer present in the incoming set are removed,
// ensuring revoked keys in Django don't persist in the Go gateway forever.
// The one exception is a key created or additively imported within the sync
// grace window (see SetSyncGrace) measured at fetch start, taken here as now:
// Django may not list it as ACTIVE yet. A revoked key stays revoked when its hash
// comes back: the control plane never re-activates a key, so a set that still
// lists it was read before the revoke reached it (Django revokes a key here
// before it drops the key from the set). A key the admin API created with an
// expiry keeps that expiry when the set lists it unversioned with none or a
// later one; a versioned row's expiry applies as listed. A set fetched before
// the last one applied is older than what the store holds and is ignored. An
// empty set loads
// nothing and keeps the keys in both indexes (it still counts as an applied
// list); under the 733 latch it drops synced keys without user_id. Returns the
// number of keys loaded from the incoming set. A key sync pull applies its
// response with ApplyPulledKeys or applyPulledList instead.
func (ks *KeyStore) SyncFromHashes(keys []SyncedKey) int {
	return ks.syncFromList(keys, ks.now())
}

// syncFromList is SyncFromHashes for a set fetched at fetchedAt.
func (ks *KeyStore) syncFromList(keys []SyncedKey, fetchedAt time.Time, states ...KeySyncState) int {
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	refused, newlyRefused := ks.recheckLegacyBalanceLocked(keys, refused)
	var state KeySyncState
	if len(states) > 0 {
		state = states[0]
	}

	loaded, _ := ks.syncFromListLocked(keys, fetchedAt, state, refused)
	ks.mu.Unlock()

	logLegacyBalanceRefusals(newlyRefused)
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
}

// BeginKeySyncPull starts a key sync pull. Call it before the request is
// sent, and pass the result to ApplyPulledKeys or ApplyCompleteEmptyPull.
func (ks *KeyStore) BeginKeySyncPull() KeySyncPull {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	ks.pullSeq++
	return KeySyncPull{seq: ks.pullSeq, addSeq: ks.addSeq, started: ks.monoNow()}
}

// pullSupersededLocked reports whether a pull that started after p has
// already been applied, or p was never started. The caller holds ks.mu.
func (ks *KeyStore) pullSupersededLocked(p KeySyncPull) bool {
	return p.seq == 0 || p.seq <= ks.appliedPullSeq
}

// ApplyPulledKeys applies a pull's key set directly, under the same lock as
// the check that no later pull has been applied. ok is false when one has,
// and then the store is left as it is. An empty set the guard refuses does
// not count as applied.
func (ks *KeyStore) ApplyPulledKeys(p KeySyncPull, keys []SyncedKey) (loaded int, ok bool) {
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	if ks.pullSupersededLocked(p) {
		ks.mu.Unlock()
		return 0, false
	}
	refused, newlyRefused := ks.recheckLegacyBalanceLocked(keys, refused)
	loaded, replaced, skippedEmpty := ks.syncFromHashesLocked(keys, refused, &p)
	if replaced {
		ks.appliedPullSeq = p.seq
	}
	ks.mu.Unlock()

	if skippedEmpty {
		slog.Warn("key sync: received empty set but store has synced keys, skipping destructive sync")
	}
	logLegacyBalanceRefusals(newlyRefused)
	return loaded, true
}

// applyPulledList applies a control-plane pull's key set with full list
// semantics (grace window, 733 latch, negative facts) and pull ordering.
func (ks *KeyStore) applyPulledList(p KeySyncPull, keys []SyncedKey, fetchedAt time.Time, state KeySyncState) (loaded int, ok bool) {
	refused := ks.legacyBalanceRefusals(keys)

	ks.mu.Lock()
	if ks.pullSupersededLocked(p) {
		ks.mu.Unlock()
		return 0, false
	}
	refused, newlyRefused := ks.recheckLegacyBalanceLocked(keys, refused)
	loaded, replaced := ks.syncFromListLocked(keys, fetchedAt, state, refused)
	if replaced {
		ks.appliedPullSeq = p.seq
	}
	ks.mu.Unlock()

	logLegacyBalanceRefusals(newlyRefused)
	return loaded, true
}

// pruneExpiredEphemeralLocked removes ephemeral keys (platform-minted
// sandbox keys, Source "ephemeral") a key sync no longer holds: expired,
// revoked, or past the new-key grace with an expiry beyond
// maxHeldEphemeralKeyLife (heldUntilExpiry). A key sync keeps the others: the
// control plane never lists them. The caller holds ks.mu.
func (ks *KeyStore) pruneExpiredEphemeralLocked(now time.Time) {
	for hash, key := range ks.byHash {
		if key.Source != "ephemeral" {
			continue
		}
		inGrace := !key.mintedAt.IsZero() && now.Sub(key.mintedAt) < ks.syncGrace
		if key.ExpiresAt != nil && !now.After(*key.ExpiresAt) && (key.heldUntilExpiry(now) || inGrace) {
			continue
		}
		delete(ks.byHash, hash)
		if byIDKey, ok := ks.byID[key.ID]; ok && byIDKey == key {
			delete(ks.byID, key.ID)
		}
	}
}

// syncFromHashesLocked replaces synced keys, preserving keys added after the
// pull started or within the new-key grace window when pull is non-nil.
// The caller holds ks.mu.
func (ks *KeyStore) syncFromHashesLocked(keys []SyncedKey, refused map[string]bool, pull *KeySyncPull) (loaded int, replaced bool, skippedEmpty bool) {
	if len(keys) == 0 && ks.hasUnrevokedSyncedLocked() {
		return 0, false, true
	}

	for id, key := range ks.byID {
		if key.Source == "sync" && ks.byHash[key.KeyHash] != key {
			delete(ks.byID, id)
		}
	}
	// Remove all previously synced keys (not from config), preserving keys
	// added after the pull started or within the new-key grace window so a
	// newly minted key is not dropped before the control plane persists it.
	// Active ephemeral sandbox keys stay; expired ones are pruned.
	ks.pruneExpiredEphemeralLocked(ks.now())
	ks.listedAt = ks.now()
	var removedHashes []string
	for hash, key := range ks.byHash {
		if key.Source != "sync" {
			continue
		}
		if pull != nil && ks.keptThroughPullLocked(key, *pull) {
			continue
		}
		removedHashes = append(removedHashes, hash)
		delete(ks.byHash, hash)
		if byIDKey, ok := ks.byID[key.ID]; ok && byIDKey == key {
			delete(ks.byID, key.ID)
		}
	}

	ks.meetListLocked(keys)
	for _, sk := range keys {
		if sk.KeyHash == "" || refused[sk.ID] {
			continue
		}
		existing, exists := ks.byHash[sk.KeyHash]
		if exists && existing.Source == "config" {
			continue
		}
		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		if idTaken(ks.byID, id, sk) {
			continue
		}
		if exists && existing.Source == "sync" && existing.ID != id {
			if byIDKey, ok := ks.byID[existing.ID]; ok && byIDKey == existing {
				delete(ks.byID, existing.ID)
			}
		}
		key := syncedKeyToAPIKey(sk, id)
		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		ks.indexPrevLocked(key)
		loaded++
	}
	ks.prunePrevLocked()
	ks.removedLocked(ks.listedAt, removedHashes...)
	return loaded, true, false
}

// syncFromListLocked applies a control-plane key list under ks.mu.
func (ks *KeyStore) syncFromListLocked(keys []SyncedKey, fetchedAt time.Time, state KeySyncState, refused map[string]bool) (int, bool) {
	// Syncs can overlap (at boot the startup sync retries next to the periodic
	// one). A set whose fetch began before the last applied one's is older: it
	// could drop a key the newer set listed, which no longer has a grace
	// window, or bring back a key revoked since.
	if fetchedAt.Before(ks.lastListFetchedAt) {
		slog.Info("key sync: ignoring a key list fetched before the one already applied",
			"fetched_earlier_by", ks.lastListFetchedAt.Sub(fetchedAt).String())
		return 0, false
	}
	ks.lastListFetchedAt = fetchedAt
	// Only an answer this sync applies latches: an older one ignored above
	// never does.
	ks.noteAnswerGenerationLocked(state)

	// Negative facts precede every positive list, including legacy empty lists.
	ks.applyNegativeSync(state)
	defer ks.listApplied.Store(true)
	if !ks.controlPlane || len(ks.configSeeds) == 0 || ks.conflictsAnsweredLocked(state) {
		defer ks.listLoaded.Store(true)
	}
	// Under the latch no list, not even an empty non-authoritative one that
	// keeps the keys held, keeps an unowned synced key.
	if ks.controlPlane && ks.latched733 {
		ks.dropUnownedSyncedLocked()
	}
	if len(keys) == 0 && !state.authoritative() {
		// Today's guard: only a store holding an unrevoked synced key has
		// anything to keep, so an app with no keys yet is not a WARN on every
		// sync, and revoked-only synced keys can still be cleared.
		if ks.hasUnrevokedSyncedLocked() {
			slog.Warn("key sync: non-authoritative empty list; keeping unlisted keys")
			return 0, false
		}
	}

	ks.listedAt = fetchedAt

	// One set can list a hash twice: the later entry takes the byHash slot and
	// the earlier ID stays in byID alone. Drop each synced entry that is no
	// longer the key at its own hash, so a replacement reusing its ID loads.
	// Config keys and synced keys still at their hash are handled below.
	for id, key := range ks.byID {
		if key.Source == "sync" && ks.byHash[key.KeyHash] != key {
			delete(ks.byID, id)
		}
	}

	// A key Create made is kept only while the set lists neither its hash nor
	// its ID: a listed key goes through the load below, as every synced key.
	listedHash := make(map[string]bool, len(keys))
	listedID := make(map[string]bool, len(keys))
	for _, sk := range keys {
		if sk.KeyHash != "" {
			listedHash[sk.KeyHash] = true
			listedID[sk.ID] = true
		}
	}

	// Remove all previously synced keys (not from config), except keys made
	// here that the set may predate, remembering which of them were revoked
	// and their original CreatedAt so re-syncs never reset creation time.
	// Revoke ends a key's grace window, so a kept key is never a revoked one.
	revoked := make(map[string]bool)
	// The synced keys removed below, by ID: a row older than the version the
	// store holds for its key puts the key back instead of loading.
	removedByID := make(map[string]*APIKey)
	var removedHashes []string
	prevCreatedAt := make(map[string]time.Time)
	// The expiry the admin API set on a key it created: a key reloaded from an
	// unversioned row keeps it (see APIKey.createdExpiresAt).
	createdExpiry := make(map[string]time.Time)
	// Ephemeral keys made here are never listed: they stay until they expire.
	ks.pruneExpiredEphemeralLocked(fetchedAt)
	for hash, key := range ks.byHash {
		if key.Source != "sync" {
			continue
		}
		if !key.CreatedAt.IsZero() {
			prevCreatedAt[hash] = key.CreatedAt
		}
		if key.createdExpiresAt != nil {
			createdExpiry[hash] = *key.createdExpiresAt
		}
		if !key.mintedAt.IsZero() && !listedHash[hash] && !listedID[key.ID] {
			age := fetchedAt.Sub(key.mintedAt)
			if age < ks.syncGrace {
				slog.Info("key sync: keeping a key created here that the control plane does not list yet",
					"id", key.ID, "name", key.Name, "age", age.Round(time.Second).String(),
					"grace", ks.syncGrace.String())
				continue
			}
			slog.Warn("key sync: removing a key created here that the control plane never listed",
				"id", key.ID, "name", key.Name, "age", age.Round(time.Second).String(),
				"grace", ks.syncGrace.String())
		}
		if key.Status == "revoked" {
			revoked[hash] = true
		}
		removedByID[key.ID] = key
		removedHashes = append(removedHashes, hash)
		delete(ks.byHash, hash)
		delete(ks.byID, key.ID)
	}

	// Load the new set from the control plane.
	requireOwner := ks.latched733
	loaded := 0
	ks.meetListLocked(keys)
	for _, sk := range keys {
		if sk.KeyHash == "" || refused[sk.ID] {
			continue
		}
		if ks.refuseSyncedHash(sk, requireOwner) {
			continue
		}
		// Standalone config keys retain their operator-owned precedence.
		existing, exists := ks.byHash[sk.KeyHash]
		if exists && existing.Source == "config" {
			continue
		}

		id := sk.ID
		if id == "" {
			id = newKeyID()
		}
		if idTaken(ks.byID, id, sk) {
			continue
		}
		// A row older than the version the store holds for its key was read
		// before a change the store already has: the key the store held stays
		// as it was.
		if held := removedByID[id]; held != nil && sk.Version > 0 && sk.Version < ks.versions[id] {
			if _, taken := ks.byHash[held.KeyHash]; !taken {
				ks.byHash[held.KeyHash] = held
				ks.byID[id] = held
				ks.indexPrevLocked(held)
				loaded++
			}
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
		if sk.Version > 0 {
			ks.versions[id] = sk.Version
		} else {
			delete(ks.versions, id)
		}
		if (sk.CreatedAt == nil || sk.CreatedAt.IsZero()) && !prevCreatedAt[sk.KeyHash].IsZero() {
			key.CreatedAt = prevCreatedAt[sk.KeyHash]
		}
		if expires, held := createdExpiry[sk.KeyHash]; held && sk.Version == 0 {
			key.createdExpiresAt = &expires
			if key.ExpiresAt == nil || expires.Before(*key.ExpiresAt) {
				key.ExpiresAt = &expires
			}
		}
		if revoked[sk.KeyHash] || ks.blockedHashes[sk.KeyHash] {
			key.Status = "revoked"
		}

		ks.byHash[sk.KeyHash] = key
		ks.byID[id] = key
		ks.indexPrevLocked(key)
		loaded++
	}
	ks.prunePrevLocked()

	ks.removedLocked(fetchedAt, removedHashes...)

	// A key the store no longer holds keeps no version.
	for id := range ks.versions {
		if ks.byID[id] == nil {
			delete(ks.versions, id)
		}
	}

	return loaded, true
}

// hasUnrevokedSyncedLocked reports whether a control-plane key that is not
// revoked is in the store. The caller holds ks.mu.
func (ks *KeyStore) hasUnrevokedSyncedLocked() bool {
	for _, key := range ks.byHash {
		if key.Source == "sync" && key.Status != "revoked" {
			return true
		}
	}
	for _, key := range ks.byID {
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
	removed, kept = ks.clearCompleteEmptyLocked(p, ks.now())
	return removed, kept, true
}

// applyCompleteEmptyPull applies a complete empty pull from the control plane,
// recording list generation, negative facts, and readiness state alongside the
// pull ordering and grace rules of ApplyCompleteEmptyPull.
func (ks *KeyStore) applyCompleteEmptyPull(p KeySyncPull, fetchedAt time.Time, state KeySyncState) (removed, kept int, ok bool) {
	ks.mu.Lock()
	defer ks.mu.Unlock()

	if ks.pullSupersededLocked(p) || fetchedAt.Before(ks.lastListFetchedAt) {
		return 0, 0, false
	}
	ks.appliedPullSeq = p.seq
	ks.lastListFetchedAt = fetchedAt
	ks.noteAnswerGenerationLocked(state)
	ks.applyNegativeSync(state)
	ks.listApplied.Store(true)
	if !ks.controlPlane || len(ks.configSeeds) == 0 || ks.conflictsAnsweredLocked(state) {
		ks.listLoaded.Store(true)
	}
	if ks.controlPlane && ks.latched733 {
		ks.dropUnownedSyncedLocked()
	}
	removed, kept = ks.clearCompleteEmptyLocked(p, fetchedAt)
	return removed, kept, true
}

func (ks *KeyStore) clearCompleteEmptyLocked(p KeySyncPull, fetchedAt time.Time) (removed, kept int) {
	ks.pruneExpiredEphemeralLocked(fetchedAt)
	ks.listedAt = fetchedAt
	var removedHashes []string
	for hash, key := range ks.byHash {
		if key.Source == "sync" && !ks.keptThroughPullLocked(key, p) {
			removedHashes = append(removedHashes, hash)
			delete(ks.byHash, hash)
		}
	}
	ks.removedLocked(fetchedAt, removedHashes...)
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
	return removed, kept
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

// SetLegacyConfigBalanceCheck sets how the store learns whether a credit
// balance is still stored under a managed config key's legacy key_N id. Set it
// before the first sync.
func (ks *KeyStore) SetLegacyConfigBalanceCheck(held func(id string) bool) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.legacyBalanceHeld = held
}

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

// recheckLegacyBalanceLocked re-evaluates legacyBalanceHeld under ks.mu for
// any legacy config ID not already refused in the pre-lock scan so a balance
// written concurrently cannot slip past refusal. Caller holds ks.mu.
func (ks *KeyStore) recheckLegacyBalanceLocked(keys []SyncedKey, refused map[string]bool) (map[string]bool, []string) {
	if len(ks.legacyConfigIDs) == 0 || ks.legacyBalanceHeld == nil {
		return refused, nil
	}
	var newlyRefused []string
	checked := make(map[string]bool)
	for _, sk := range keys {
		if !ks.legacyConfigIDs[sk.ID] || refused[sk.ID] || checked[sk.ID] {
			continue
		}
		checked[sk.ID] = true
		if !ks.legacyBalanceHeld(sk.ID) {
			continue
		}
		if refused == nil {
			refused = make(map[string]bool)
		}
		refused[sk.ID] = true
		newlyRefused = append(newlyRefused, sk.ID)
	}
	return refused, newlyRefused
}

func logLegacyBalanceRefusals(ids []string) {
	for _, id := range ids {
		slog.Warn("key sync: refusing key whose id holds a config key's legacy credit balance",
			"code", "legacy_config_balance", "id", id)
	}
}

// KeyListLoaded reports whether a key list from the control plane has been
// applied since the store was made: until then the store holds only its
// config keys, the keys made here and keys pushed to it one by one, so a key
// made in the app is not known yet. A gateway whose control plane syncs keys
// is not ready before this (Server's /readyz). An empty first list counts:
// the app lists no key until one is made.
func (ks *KeyStore) KeyListLoaded() bool {
	return ks.listLoaded.Load()
}

// AppHasNoKeyTable reports whether the control plane answered the latest key
// sync with 503 migrations_pending (ErrAppNotMigrated): its database has no
// key table yet, as on a new install before its bootstrap job has migrated it,
// so no key has been made in the app. The store then knows every key the app
// has, as after an empty first list, but holds no list: any other answer, a
// failure or a list, clears it, and keys already loaded stay. Server's /readyz
// counts it in place of a loaded list, so that `helm install --wait`, which
// runs the chart's post-install bootstrap job only once the gateway is ready,
// can finish an install with bundled datastores.
func (ks *KeyStore) AppHasNoKeyTable() bool {
	return ks.appHasNoKeyTable.Load()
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

// AllowsEndUsers reports whether key carries the end_users permission: its
// reserved end_users metadata entry is "true". Only the control plane sets it
// (a tenant's metadata write is refused, as for every reserved name).
func (ks *KeyStore) AllowsEndUsers(key *APIKey) bool {
	if key == nil {
		return false
	}
	return ks.MetadataOf(key)["end_users"] == "true"
}

func metadataEnforcementOrOff(value string) string {
	if value == "" {
		return "off"
	}
	return value
}
