package accountpool

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

const (
	vaultVersionPrefix = "v1:"
	gcmNonceSize       = 12
)

// Vault provides AES-256-GCM authenticated encryption at rest for credential material.
// Every ciphertext is bound to its workspaceID and accountID via AAD so credentials
// cannot be transplanted across workspaces or accounts.
type Vault struct {
	masterKey [32]byte
}

// NewVault creates a Vault from an explicit master key string.
// Accepts 64-char hex, base64-encoded 32 bytes, raw 32-byte string, or derives a 32-byte key via SHA-256.
// If rawKey is empty, generates a cryptographically random 32-byte ephemeral key.
func NewVault(rawKey string) (*Vault, error) {
	v := &Vault{}
	trimmed := strings.TrimSpace(rawKey)
	if trimmed == "" {
		if _, err := io.ReadFull(rand.Reader, v.masterKey[:]); err != nil {
			return nil, fmt.Errorf("generating ephemeral vault key: %w", err)
		}
		return v, nil
	}
	if len(trimmed) == 64 {
		if decoded, err := hex.DecodeString(trimmed); err == nil && len(decoded) == 32 {
			copy(v.masterKey[:], decoded)
			return v, nil
		}
	}
	if decoded, err := base64.StdEncoding.DecodeString(trimmed); err == nil && len(decoded) == 32 {
		copy(v.masterKey[:], decoded)
		return v, nil
	}
	if len(trimmed) == 32 {
		copy(v.masterKey[:], []byte(trimmed))
		return v, nil
	}
	sum := sha256.Sum256([]byte("futureagi-accountpool-master-v1:" + trimmed))
	v.masterKey = sum
	return v, nil
}

func isVaultMasterKeyRequired() bool {
	if config.IsCloudDeployment() {
		return true
	}
	if strings.EqualFold(strings.TrimSpace(os.Getenv("AGENTCC_ENV")), "production") ||
		strings.EqualFold(strings.TrimSpace(os.Getenv("ENV")), "production") {
		return true
	}
	req := strings.TrimSpace(os.Getenv("GATEWAY_POOL_REQUIRE_MASTER_KEY"))
	return strings.EqualFold(req, "true") || req == "1"
}

func hasMinDistinctBytes(b []byte, minDistinct int) bool {
	var seen [256]bool
	count := 0
	for _, c := range b {
		if !seen[c] {
			seen[c] = true
			count++
			if count >= minDistinct {
				return true
			}
		}
	}
	return false
}

// isStrongMasterKey validates production master key entropy (>= 32 bytes hex/base64
// or >= 32 raw bytes with at least 8 distinct bytes).
func isStrongMasterKey(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false
	}
	if len(trimmed) == 64 {
		if decoded, err := hex.DecodeString(trimmed); err == nil && len(decoded) == 32 {
			return hasMinDistinctBytes(decoded, 8)
		}
	}
	if decoded, err := base64.StdEncoding.DecodeString(trimmed); err == nil && len(decoded) >= 32 {
		return hasMinDistinctBytes(decoded, 8)
	}
	if len(trimmed) >= 32 {
		return hasMinDistinctBytes([]byte(trimmed), 8)
	}
	return false
}

// NewVaultFromEnv builds a Vault from GATEWAY_POOL_MASTER_KEY.
// It NEVER derives a vault key from an admin token or fallback seed.
// When GATEWAY_POOL_MASTER_KEY is unset:
//   - In cloud/production mode (CLOUD_DEPLOYMENT=US|EU|DEV, AGENTCC_ENV=production,
//     ENV=production, or GATEWAY_POOL_REQUIRE_MASTER_KEY=true), it fails closed
//     and returns ErrVaultMasterKeyRequired (or ErrVaultMasterKeyWeak for low-entropy keys).
//   - In non-production/dev mode, it logs a warning and generates an ephemeral random key.
func NewVaultFromEnv(_ string) (*Vault, error) {
	return NewVaultFromEnvRequired(false)
}

// NewVaultFromEnvRequired builds a Vault from GATEWAY_POOL_MASTER_KEY and fails closed
// when requireMasterKey is true (e.g. hosted deployment profile) or when cloud/prod env flags are set.
func NewVaultFromEnvRequired(requireMasterKey bool) (*Vault, error) {
	required := requireMasterKey || isVaultMasterKeyRequired()
	if envKey := strings.TrimSpace(os.Getenv("GATEWAY_POOL_MASTER_KEY")); envKey != "" {
		if required && !isStrongMasterKey(envKey) {
			return nil, ErrVaultMasterKeyWeak
		}
		return NewVault(envKey)
	}
	if required {
		return nil, ErrVaultMasterKeyRequired
	}
	slog.Warn("GATEWAY_POOL_MASTER_KEY is not set; generating ephemeral random vault master key for development (stored credentials will not survive restart)")
	return NewVault("")
}

// deriveWorkspaceKey derives a 32-byte workspace-specific key encryption key (KEK)
// from the vault master key and workspaceID.
func (v *Vault) deriveWorkspaceKey(workspaceID string) [32]byte {
	h := sha256.New()
	h.Write([]byte("futureagi-accountpool-kek-v1:"))
	h.Write(v.masterKey[:])
	h.Write([]byte{0})
	h.Write([]byte(workspaceID))
	var out [32]byte
	copy(out[:], h.Sum(nil))
	return out
}

func aadFor(workspaceID, accountID string) []byte {
	return []byte(workspaceID + ":" + accountID)
}

// Encrypt seals CredentialMaterial using AES-256-GCM with a random 12-byte nonce
// and AAD = workspaceID + ":" + accountID.
func (v *Vault) Encrypt(workspaceID, accountID string, mat CredentialMaterial) (string, error) {
	if workspaceID == "" || accountID == "" {
		return "", fmt.Errorf("%w: workspace_id and account_id required for encryption", ErrInvalidInput)
	}
	plaintext, err := json.Marshal(mat)
	if err != nil {
		return "", fmt.Errorf("marshaling credentials: %w", err)
	}
	defer ZeroBytes(plaintext)

	kek := v.deriveWorkspaceKey(workspaceID)
	defer ZeroBytes(kek[:])

	block, err := aes.NewCipher(kek[:])
	if err != nil {
		return "", fmt.Errorf("initializing aes cipher: %w", err)
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return "", fmt.Errorf("initializing gcm: %w", err)
	}
	nonce := make([]byte, gcmNonceSize)
	if _, err := io.ReadFull(rand.Reader, nonce); err != nil {
		return "", fmt.Errorf("generating nonce: %w", err)
	}
	sealed := gcm.Seal(nonce, nonce, plaintext, aadFor(workspaceID, accountID))
	return vaultVersionPrefix + base64.StdEncoding.EncodeToString(sealed), nil
}

// Decrypt opens an AES-256-GCM ciphertext verifying the AAD (workspaceID + ":" + accountID).
// Returns ErrVaultTampered on any tampering, wrong key, or mismatched workspace/account ID.
func (v *Vault) Decrypt(workspaceID, accountID, encoded string) (CredentialMaterial, error) {
	var empty CredentialMaterial
	if workspaceID == "" || accountID == "" || !strings.HasPrefix(encoded, vaultVersionPrefix) {
		return empty, ErrVaultTampered
	}
	raw, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(encoded, vaultVersionPrefix))
	if err != nil || len(raw) < gcmNonceSize+16 {
		return empty, ErrVaultTampered
	}
	kek := v.deriveWorkspaceKey(workspaceID)
	defer ZeroBytes(kek[:])

	block, err := aes.NewCipher(kek[:])
	if err != nil {
		return empty, ErrVaultTampered
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return empty, ErrVaultTampered
	}
	nonce := raw[:gcmNonceSize]
	ciphertext := raw[gcmNonceSize:]
	plaintext, err := gcm.Open(nil, nonce, ciphertext, aadFor(workspaceID, accountID))
	if err != nil {
		return empty, ErrVaultTampered
	}
	defer ZeroBytes(plaintext)

	var mat CredentialMaterial
	if err := json.Unmarshal(plaintext, &mat); err != nil {
		return empty, ErrVaultTampered
	}
	return mat, nil
}

// EncryptRaw seals arbitrary sensitive plaintext bytes with AES-256-GCM bound to workspaceID and objectID via AAD.
func (v *Vault) EncryptRaw(workspaceID, objectID string, plaintext []byte) (string, error) {
	if workspaceID == "" || objectID == "" {
		return "", fmt.Errorf("%w: workspace_id and object_id required for encryption", ErrInvalidInput)
	}
	kek := v.deriveWorkspaceKey(workspaceID)
	defer ZeroBytes(kek[:])

	block, err := aes.NewCipher(kek[:])
	if err != nil {
		return "", fmt.Errorf("initializing aes cipher: %w", err)
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return "", fmt.Errorf("initializing gcm: %w", err)
	}
	nonce := make([]byte, gcmNonceSize)
	if _, err := io.ReadFull(rand.Reader, nonce); err != nil {
		return "", fmt.Errorf("generating nonce: %w", err)
	}
	sealed := gcm.Seal(nonce, nonce, plaintext, aadFor(workspaceID, objectID))
	return vaultVersionPrefix + base64.StdEncoding.EncodeToString(sealed), nil
}

// DecryptRaw opens a Vault-sealed AES-256-GCM payload verifying workspaceID and objectID AAD.
func (v *Vault) DecryptRaw(workspaceID, objectID, encoded string) ([]byte, error) {
	if workspaceID == "" || objectID == "" || !strings.HasPrefix(encoded, vaultVersionPrefix) {
		return nil, ErrVaultTampered
	}
	raw, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(encoded, vaultVersionPrefix))
	if err != nil || len(raw) < gcmNonceSize+16 {
		return nil, ErrVaultTampered
	}
	kek := v.deriveWorkspaceKey(workspaceID)
	defer ZeroBytes(kek[:])

	block, err := aes.NewCipher(kek[:])
	if err != nil {
		return nil, ErrVaultTampered
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return nil, ErrVaultTampered
	}
	nonce := raw[:gcmNonceSize]
	ciphertext := raw[gcmNonceSize:]
	plaintext, err := gcm.Open(nil, nonce, ciphertext, aadFor(workspaceID, objectID))
	if err != nil {
		return nil, ErrVaultTampered
	}
	return plaintext, nil
}

// MaskSecret returns a safe non-reversible masked fingerprint (e.g. "sk-...9f2a").
// It never exposes full secrets, even for short keys.
func MaskSecret(secret string) string {
	s := strings.TrimSpace(secret)
	if s == "" {
		return ""
	}
	n := len(s)
	if n <= 6 {
		return "****"
	}
	if n <= 10 {
		return "***..." + s[n-2:]
	}
	prefix := s[:3]
	if idx := strings.IndexByte(s[:min(6, n)], '-'); idx > 0 {
		prefix = s[:idx+1]
	}
	return prefix + "..." + s[n-4:]
}

// ZeroBytes overwrites a byte slice in place to reduce secret lifetime in memory.
func ZeroBytes(b []byte) {
	for i := range b {
		b[i] = 0
	}
}

// StoredOAuthClientConfig is the persisted form of a workspace OAuth app registration.
// ClientSecret is NEVER stored in plaintext; it lives only in Vault-encrypted Ciphertext.
type StoredOAuthClientConfig struct {
	Provider        string    `json:"provider"`
	ClientID        string    `json:"client_id"`
	HasClientSecret bool      `json:"has_client_secret"`
	Ciphertext      string    `json:"ciphertext,omitempty"`
	RedirectURI     string    `json:"redirect_uri,omitempty"`
	AuthURL         string    `json:"auth_url,omitempty"`
	TokenURL        string    `json:"token_url,omitempty"`
	Scopes          []string  `json:"scopes,omitempty"`
	UpdatedAt       time.Time `json:"updated_at"`
}

// StoredPendingOAuth is the persisted envelope for a pending OAuth2 PKCE state.
// Sensitive fields (CodeVerifier, ClientSecret) are sealed inside Ciphertext by Vault.
type StoredPendingOAuth struct {
	State       string    `json:"state"`
	WorkspaceID string    `json:"workspace_id"`
	OwnerUserID string    `json:"owner_user_id"`
	Ciphertext  string    `json:"ciphertext"`
	ExpiresAt   time.Time `json:"expires_at"`
}

// Store persists encrypted Account records.
type Store interface {
	List(workspaceID string) []*Account
	Get(id string) (*Account, bool)
	Put(acct *Account) error
	Update(id string, fn func(*Account) error) (*Account, error)
	Delete(id string) bool
}

// PolicyStore persists workspace PoolPolicy settings across restarts and replicas.
type PolicyStore interface {
	GetPolicy(workspaceID string) (PoolPolicy, bool)
	PutPolicy(workspaceID string, policy PoolPolicy) error
	ListPolicies() map[string]PoolPolicy
}

// OAuthConfigStore persists workspace OAuth client app configs across restarts and replicas.
type OAuthConfigStore interface {
	GetOAuthClientConfig(workspaceID, provider string) (StoredOAuthClientConfig, bool)
	PutOAuthClientConfig(workspaceID string, cfg StoredOAuthClientConfig) error
	DeleteOAuthClientConfig(workspaceID, provider string) error
	ListOAuthClientConfigs(workspaceID string) []StoredOAuthClientConfig
}

// PendingOAuthStore persists owner-bound, single-use, TTL-scoped pending OAuth PKCE states.
type PendingOAuthStore interface {
	PutPending(entry StoredPendingOAuth) error
	// ConsumePendingOwned atomically verifies workspaceID and ownerUserID, deletes the entry,
	// and returns it. Returns (entry, true, nil) on match; returns ErrForbidden without
	// deleting if another caller tries to consume someone else's state; returns (zero, false, nil)
	// if missing or expired.
	ConsumePendingOwned(state, workspaceID, ownerUserID string, now time.Time) (StoredPendingOAuth, bool, error)
	CountPending(workspaceID, ownerUserID string, now time.Time) (global, ws, user int)
	SweepExpiredPending(now time.Time) int
}

// StoredQuotaUsage holds persisted daily token and monthly USD usage counters for one account.
type StoredQuotaUsage struct {
	DailyResetDay     string  `json:"daily_reset_day,omitempty"`
	DailyTokensUsed   int64   `json:"daily_tokens_used,omitempty"`
	MonthlyResetMonth string  `json:"monthly_reset_month,omitempty"`
	MonthlyUSDUsed    float64 `json:"monthly_usd_used,omitempty"`
}

// QuotaStore persists per-account daily token and monthly USD usage across restarts and replicas.
type QuotaStore interface {
	IncrementQuotaUsage(accountID, dayKey, monthKey string, tokens int64, usd float64) (dailyTokens int64, monthlyUSD float64, ok bool)
	GetQuotaUsage(accountID, dayKey, monthKey string) (dailyTokens int64, monthlyUSD float64, ok bool)
	DeleteQuotaUsage(accountID string)
}

// FileStore is a thread-safe, JSON-atomic persistent store backed by disk (or in-memory when path == "").
type FileStore struct {
	mu                 sync.RWMutex
	path               string
	accounts           map[string]*Account
	byWorkspace        map[string]map[string]*Account
	policies           map[string]PoolPolicy
	oauthClientConfigs map[string]map[string]StoredOAuthClientConfig
	pendingOAuth       map[string]StoredPendingOAuth
	quotaUsage         map[string]StoredQuotaUsage
	shared             map[string]sharedEntry // SharedState
	locks              map[string]sharedEntry // SharedState; not written to disk
}

type persistedState struct {
	Version            int                                           `json:"version"`
	Accounts           []*Account                                    `json:"accounts"`
	Policies           map[string]PoolPolicy                         `json:"policies,omitempty"`
	OAuthClientConfigs map[string]map[string]StoredOAuthClientConfig `json:"oauth_client_configs,omitempty"`
	PendingOAuth       map[string]StoredPendingOAuth                 `json:"pending_oauth,omitempty"`
	QuotaUsage         map[string]StoredQuotaUsage                   `json:"quota_usage,omitempty"`
	Shared             map[string]sharedEntry                        `json:"shared,omitempty"`
}

// NewFileStore opens or initializes an atomic JSON store at path.
// If path is empty, operates as an in-memory store.
func NewFileStore(path string) (*FileStore, error) {
	fs := &FileStore{
		path:               strings.TrimSpace(path),
		accounts:           make(map[string]*Account),
		byWorkspace:        make(map[string]map[string]*Account),
		policies:           make(map[string]PoolPolicy),
		oauthClientConfigs: make(map[string]map[string]StoredOAuthClientConfig),
		pendingOAuth:       make(map[string]StoredPendingOAuth),
		quotaUsage:         make(map[string]StoredQuotaUsage),
		shared:             make(map[string]sharedEntry),
		locks:              make(map[string]sharedEntry),
	}
	if fs.path != "" {
		if err := fs.load(); err != nil {
			return nil, err
		}
	}
	return fs, nil
}

// IsDurable reports whether FileStore persists to a file path on disk.
func (s *FileStore) IsDurable() bool {
	return s != nil && s.path != ""
}

func (s *FileStore) load() error {
	data, err := os.ReadFile(s.path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return fmt.Errorf("reading account pool store: %w", err)
	}
	if len(strings.TrimSpace(string(data))) == 0 {
		return nil
	}
	var st persistedState
	if err := json.Unmarshal(data, &st); err != nil {
		return fmt.Errorf("decoding account pool store: %w", err)
	}
	for _, a := range st.Accounts {
		if a != nil && a.ID != "" {
			cp := cloneAccount(a)
			s.accounts[cp.ID] = cp
			s.indexAccountLocked(cp)
		}
	}
	for ws, pol := range st.Policies {
		if ws != "" {
			s.policies[ws] = pol
		}
	}
	for ws, byProv := range st.OAuthClientConfigs {
		if ws == "" || len(byProv) == 0 {
			continue
		}
		cp := make(map[string]StoredOAuthClientConfig, len(byProv))
		for prov, cfg := range byProv {
			if prov != "" {
				cp[prov] = cloneOAuthClientConfig(cfg)
			}
		}
		if len(cp) > 0 {
			s.oauthClientConfigs[ws] = cp
		}
	}
	now := time.Now()
	for state, entry := range st.PendingOAuth {
		if state != "" && now.Before(entry.ExpiresAt) {
			s.pendingOAuth[state] = entry
		}
	}
	for aid, qu := range st.QuotaUsage {
		if aid != "" {
			s.quotaUsage[aid] = qu
		}
	}
	for name, entry := range st.Shared {
		if now.Before(entry.ExpiresAt) {
			s.shared[name] = entry
		}
	}
	return nil
}

// persistLocked saves the store to its file. A failure is an
// ErrStoreUnavailable: without GATEWAY_POOL_STORE_PATH or Redis the file is in
// the working directory, which the gateway image's user cannot write.
func (s *FileStore) persistLocked() error {
	if s.path == "" {
		return nil
	}
	if err := s.writeFileLocked(); err != nil {
		return fmt.Errorf("%w: %w", ErrStoreUnavailable, err)
	}
	return nil
}

func (s *FileStore) writeFileLocked() error {
	dir := filepath.Dir(s.path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("creating store dir: %w", err)
	}
	list := make([]*Account, 0, len(s.accounts))
	for _, a := range s.accounts {
		list = append(list, a)
	}
	sort.Slice(list, func(i, j int) bool { return list[i].ID < list[j].ID })

	var policies map[string]PoolPolicy
	if len(s.policies) > 0 {
		policies = make(map[string]PoolPolicy, len(s.policies))
		for ws, pol := range s.policies {
			policies[ws] = pol
		}
	}
	var oauthCfgs map[string]map[string]StoredOAuthClientConfig
	if len(s.oauthClientConfigs) > 0 {
		oauthCfgs = make(map[string]map[string]StoredOAuthClientConfig, len(s.oauthClientConfigs))
		for ws, byProv := range s.oauthClientConfigs {
			if len(byProv) == 0 {
				continue
			}
			cp := make(map[string]StoredOAuthClientConfig, len(byProv))
			for prov, cfg := range byProv {
				cp[prov] = cloneOAuthClientConfig(cfg)
			}
			oauthCfgs[ws] = cp
		}
	}
	var pending map[string]StoredPendingOAuth
	now := time.Now()
	for state, entry := range s.pendingOAuth {
		if now.Before(entry.ExpiresAt) {
			if pending == nil {
				pending = make(map[string]StoredPendingOAuth)
			}
			pending[state] = entry
		}
	}

	var quotaUsageCopy map[string]StoredQuotaUsage
	if len(s.quotaUsage) > 0 {
		quotaUsageCopy = make(map[string]StoredQuotaUsage, len(s.quotaUsage))
		for aid, qu := range s.quotaUsage {
			quotaUsageCopy[aid] = qu
		}
	}
	payload, err := json.MarshalIndent(persistedState{
		Version:            2,
		Accounts:           list,
		Policies:           policies,
		OAuthClientConfigs: oauthCfgs,
		PendingOAuth:       pending,
		QuotaUsage:         quotaUsageCopy,
		Shared:             s.shared,
	}, "", "  ")
	if err != nil {
		return fmt.Errorf("encoding account pool store: %w", err)
	}

	tmp, err := os.CreateTemp(dir, ".account-pools-*.tmp")
	if err != nil {
		return fmt.Errorf("creating temp store file: %w", err)
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()
	if err := tmp.Chmod(0o600); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("chmod temp store: %w", err)
	}
	if _, err := tmp.Write(payload); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("writing temp store: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("syncing temp store: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("closing temp store: %w", err)
	}
	if err := os.Rename(tmpPath, s.path); err != nil {
		return fmt.Errorf("renaming temp store: %w", err)
	}
	cleanup = false
	return nil
}

func (s *FileStore) indexAccountLocked(a *Account) {
	if a == nil || a.ID == "" {
		return
	}
	if s.byWorkspace == nil {
		s.byWorkspace = make(map[string]map[string]*Account)
	}
	wsMap := s.byWorkspace[a.WorkspaceID]
	if wsMap == nil {
		wsMap = make(map[string]*Account)
		s.byWorkspace[a.WorkspaceID] = wsMap
	}
	wsMap[a.ID] = a
}

func (s *FileStore) unindexAccountLocked(a *Account) {
	if a == nil || a.ID == "" || s.byWorkspace == nil {
		return
	}
	if wsMap := s.byWorkspace[a.WorkspaceID]; wsMap != nil {
		delete(wsMap, a.ID)
		if len(wsMap) == 0 {
			delete(s.byWorkspace, a.WorkspaceID)
		}
	}
}

// Count returns the number of accounts stored for workspaceID (or all accounts when workspaceID == "") in O(1).
func (s *FileStore) Count(workspaceID string) int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if workspaceID == "" {
		return len(s.accounts)
	}
	return len(s.byWorkspace[workspaceID])
}

// List returns deep copies of all accounts belonging to workspaceID (or all if workspaceID == "").
func (s *FileStore) List(workspaceID string) []*Account {
	s.mu.RLock()
	defer s.mu.RUnlock()
	var src map[string]*Account
	if workspaceID != "" {
		src = s.byWorkspace[workspaceID]
		if len(src) == 0 {
			return nil
		}
	} else {
		src = s.accounts
	}
	out := make([]*Account, 0, len(src))
	for _, a := range src {
		out = append(out, cloneAccount(a))
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].CreatedAt.Equal(out[j].CreatedAt) {
			return out[i].ID < out[j].ID
		}
		return out[i].CreatedAt.Before(out[j].CreatedAt)
	})
	return out
}

// Get returns a deep copy of the account with id.
func (s *FileStore) Get(id string) (*Account, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	a, ok := s.accounts[id]
	if !ok {
		return nil, false
	}
	return cloneAccount(a), true
}

// Put inserts or replaces an account and atomically persists to disk.
// On persistence failure, the previous in-memory state is restored so memory and disk stay in sync.
func (s *FileStore) Put(acct *Account) error {
	if acct == nil || acct.ID == "" {
		return ErrInvalidInput
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	prev, existed := s.accounts[acct.ID]
	if existed {
		s.unindexAccountLocked(prev)
	}
	cp := cloneAccount(acct)
	s.accounts[acct.ID] = cp
	s.indexAccountLocked(cp)
	if err := s.persistLocked(); err != nil {
		s.unindexAccountLocked(cp)
		if existed {
			s.accounts[acct.ID] = prev
			s.indexAccountLocked(prev)
		} else {
			delete(s.accounts, acct.ID)
		}
		return err
	}
	return nil
}

// Update atomically reads the current account under the store lock, applies fn to a deep copy,
// and persists the result. Returns ErrNotFound if the account does not exist (e.g., concurrently deleted),
// preventing stale snapshots from resurrecting deleted accounts or clobbering concurrent mutations.
func (s *FileStore) Update(id string, fn func(*Account) error) (*Account, error) {
	if id == "" || fn == nil {
		return nil, ErrInvalidInput
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	cur, ok := s.accounts[id]
	if !ok {
		return nil, ErrNotFound
	}
	cp := cloneAccount(cur)
	if err := fn(cp); err != nil {
		return nil, err
	}
	s.unindexAccountLocked(cur)
	s.accounts[id] = cp
	s.indexAccountLocked(cp)
	if err := s.persistLocked(); err != nil {
		s.unindexAccountLocked(cp)
		s.accounts[id] = cur
		s.indexAccountLocked(cur)
		return nil, err
	}
	return cloneAccount(cp), nil
}

// Delete removes an account, clearing its ciphertext in memory before persisting.
func (s *FileStore) Delete(id string) bool {
	deleted, err := s.DeleteDurable(id)
	return deleted && err == nil
}

// DeleteDurable removes an account and returns any persistence error, rolling back memory on disk failure.
func (s *FileStore) DeleteDurable(id string) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	a, ok := s.accounts[id]
	if !ok {
		return false, nil
	}
	delete(s.accounts, id)
	s.unindexAccountLocked(a)
	if err := s.persistLocked(); err != nil {
		s.accounts[id] = a
		s.indexAccountLocked(a)
		return false, err
	}
	a.Ciphertext = ""
	a.KeyFingerprint = ""
	return true, nil
}

// GetPolicy returns a persisted workspace PoolPolicy if present.
func (s *FileStore) GetPolicy(workspaceID string) (PoolPolicy, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	p, ok := s.policies[workspaceID]
	return p, ok
}

// PutPolicy atomically persists a workspace PoolPolicy to disk.
func (s *FileStore) PutPolicy(workspaceID string, policy PoolPolicy) error {
	if workspaceID == "" {
		return ErrInvalidInput
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	prev, existed := s.policies[workspaceID]
	s.policies[workspaceID] = policy
	if err := s.persistLocked(); err != nil {
		if existed {
			s.policies[workspaceID] = prev
		} else {
			delete(s.policies, workspaceID)
		}
		return err
	}
	return nil
}

// ListPolicies returns a copy of all persisted workspace policies.
func (s *FileStore) ListPolicies() map[string]PoolPolicy {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make(map[string]PoolPolicy, len(s.policies))
	for ws, p := range s.policies {
		out[ws] = p
	}
	return out
}

// GetOAuthClientConfig returns a persisted workspace OAuth client registration if present.
func (s *FileStore) GetOAuthClientConfig(workspaceID, provider string) (StoredOAuthClientConfig, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	byProv := s.oauthClientConfigs[workspaceID]
	if byProv == nil {
		return StoredOAuthClientConfig{}, false
	}
	cfg, ok := byProv[provider]
	if !ok {
		return StoredOAuthClientConfig{}, false
	}
	return cloneOAuthClientConfig(cfg), true
}

// PutOAuthClientConfig atomically persists a workspace OAuth client registration to disk.
func (s *FileStore) PutOAuthClientConfig(workspaceID string, cfg StoredOAuthClientConfig) error {
	if workspaceID == "" || cfg.Provider == "" {
		return ErrInvalidInput
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.oauthClientConfigs[workspaceID] == nil {
		s.oauthClientConfigs[workspaceID] = make(map[string]StoredOAuthClientConfig)
	}
	prev, existed := s.oauthClientConfigs[workspaceID][cfg.Provider]
	s.oauthClientConfigs[workspaceID][cfg.Provider] = cloneOAuthClientConfig(cfg)
	if err := s.persistLocked(); err != nil {
		if existed {
			s.oauthClientConfigs[workspaceID][cfg.Provider] = prev
		} else {
			delete(s.oauthClientConfigs[workspaceID], cfg.Provider)
		}
		return err
	}
	return nil
}

// DeleteOAuthClientConfig removes a persisted OAuth client registration.
func (s *FileStore) DeleteOAuthClientConfig(workspaceID, provider string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	byProv := s.oauthClientConfigs[workspaceID]
	if byProv == nil {
		return nil
	}
	prev, existed := byProv[provider]
	delete(byProv, provider)
	if err := s.persistLocked(); err != nil {
		if existed {
			byProv[provider] = prev
		}
		return err
	}
	return nil
}

// ListOAuthClientConfigs returns all persisted OAuth client registrations for workspaceID.
func (s *FileStore) ListOAuthClientConfigs(workspaceID string) []StoredOAuthClientConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	byProv := s.oauthClientConfigs[workspaceID]
	out := make([]StoredOAuthClientConfig, 0, len(byProv))
	for _, cfg := range byProv {
		out = append(out, cloneOAuthClientConfig(cfg))
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Provider < out[j].Provider })
	return out
}

// PutPending atomically persists an encrypted pending OAuth PKCE state.
func (s *FileStore) PutPending(entry StoredPendingOAuth) error {
	if entry.State == "" {
		return ErrInvalidInput
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	prev, existed := s.pendingOAuth[entry.State]
	s.pendingOAuth[entry.State] = entry
	if err := s.persistLocked(); err != nil {
		if existed {
			s.pendingOAuth[entry.State] = prev
		} else {
			delete(s.pendingOAuth, entry.State)
		}
		return err
	}
	return nil
}

// UpdatePendingIfExists atomically updates an existing pending OAuth state
// without resurrecting states that were deleted or consumed.
func (s *FileStore) UpdatePendingIfExists(entry StoredPendingOAuth) (bool, error) {
	if entry.State == "" {
		return false, ErrInvalidInput
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	prev, exists := s.pendingOAuth[entry.State]
	if !exists {
		return false, nil
	}
	s.pendingOAuth[entry.State] = entry
	if err := s.persistLocked(); err != nil {
		s.pendingOAuth[entry.State] = prev
		return false, err
	}
	return true, nil
}

// PeekPendingOwned verifies workspace & owner identity and returns the pending
// OAuth entry without deleting it (used for RFC 8628 device-code polling).
func (s *FileStore) PeekPendingOwned(state, workspaceID, ownerUserID string, _ time.Time) (StoredPendingOAuth, bool, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	entry, ok := s.pendingOAuth[state]
	if !ok {
		return StoredPendingOAuth{}, false, nil
	}
	if entry.WorkspaceID != workspaceID || (entry.OwnerUserID != "" && entry.OwnerUserID != ownerUserID) {
		return StoredPendingOAuth{}, false, ErrForbidden
	}
	return entry, true, nil
}

// ConsumePendingOwned verifies workspace & owner identity, deletes state single-use, and persists.
func (s *FileStore) ConsumePendingOwned(state, workspaceID, ownerUserID string, now time.Time) (StoredPendingOAuth, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for k, v := range s.pendingOAuth {
		if now.After(v.ExpiresAt) {
			delete(s.pendingOAuth, k)
		}
	}
	entry, ok := s.pendingOAuth[state]
	if !ok {
		return StoredPendingOAuth{}, false, nil
	}
	if entry.WorkspaceID != workspaceID || (entry.OwnerUserID != "" && entry.OwnerUserID != ownerUserID) {
		return StoredPendingOAuth{}, false, ErrForbidden
	}
	delete(s.pendingOAuth, state)
	if err := s.persistLocked(); err != nil {
		s.pendingOAuth[state] = entry
		return StoredPendingOAuth{}, false, err
	}
	return entry, true, nil
}

// CountPending returns active non-expired pending state counts (global, workspace, user).
func (s *FileStore) CountPending(workspaceID, ownerUserID string, now time.Time) (global, ws, user int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for k, v := range s.pendingOAuth {
		if now.After(v.ExpiresAt) {
			delete(s.pendingOAuth, k)
			continue
		}
		global++
		if v.WorkspaceID == workspaceID {
			ws++
			if ownerUserID != "" && v.OwnerUserID == ownerUserID {
				user++
			}
		}
	}
	return global, ws, user
}

// SweepExpiredPending evicts expired pending OAuth states and persists if any were removed.
func (s *FileStore) SweepExpiredPending(now time.Time) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	evicted := 0
	for k, v := range s.pendingOAuth {
		if now.After(v.ExpiresAt) {
			delete(s.pendingOAuth, k)
			evicted++
		}
	}
	if evicted > 0 {
		_ = s.persistLocked()
	}
	return evicted
}

func cloneOAuthClientConfig(c StoredOAuthClientConfig) StoredOAuthClientConfig {
	cp := c
	if c.Scopes != nil {
		cp.Scopes = append([]string(nil), c.Scopes...)
	}
	return cp
}

func cloneAccount(a *Account) *Account {
	if a == nil {
		return nil
	}
	cp := *a
	if a.Models != nil {
		cp.Models = append([]string(nil), a.Models...)
	}
	if a.UserModels != nil {
		cp.UserModels = append([]string(nil), a.UserModels...)
	}
	if a.DiscoveredModels != nil {
		cp.DiscoveredModels = append([]string(nil), a.DiscoveredModels...)
	}
	if a.OAuthScopes != nil {
		cp.OAuthScopes = append([]string(nil), a.OAuthScopes...)
	}
	if a.TokenExpiresAt != nil {
		t := *a.TokenExpiresAt
		cp.TokenExpiresAt = &t
	}
	if a.LastModelsSyncAt != nil {
		t := *a.LastModelsSyncAt
		cp.LastModelsSyncAt = &t
	}
	if a.LastModelsAttemptAt != nil {
		t := *a.LastModelsAttemptAt
		cp.LastModelsAttemptAt = &t
	}
	if a.NextModelsAttemptAt != nil {
		t := *a.NextModelsAttemptAt
		cp.NextModelsAttemptAt = &t
	}
	return &cp
}

// IncrementQuotaUsage atomically increments and persists daily token and monthly USD usage.
func (s *FileStore) IncrementQuotaUsage(accountID, dayKey, monthKey string, tokens int64, usd float64) (int64, float64, bool) {
	if accountID == "" {
		return 0, 0, false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	qu := s.quotaUsage[accountID]
	if qu.DailyResetDay != dayKey {
		qu.DailyResetDay = dayKey
		qu.DailyTokensUsed = 0
	}
	if qu.MonthlyResetMonth != monthKey {
		qu.MonthlyResetMonth = monthKey
		qu.MonthlyUSDUsed = 0
	}
	if tokens > 0 {
		qu.DailyTokensUsed += tokens
	}
	if usd > 0 {
		qu.MonthlyUSDUsed += usd
	}
	s.quotaUsage[accountID] = qu
	_ = s.persistLocked()
	return qu.DailyTokensUsed, qu.MonthlyUSDUsed, true
}

// GetQuotaUsage returns persisted daily token and monthly USD usage for the current window.
func (s *FileStore) GetQuotaUsage(accountID, dayKey, monthKey string) (int64, float64, bool) {
	if accountID == "" {
		return 0, 0, false
	}
	s.mu.RLock()
	qu, ok := s.quotaUsage[accountID]
	s.mu.RUnlock()
	if !ok {
		return 0, 0, true
	}
	daily := qu.DailyTokensUsed
	if qu.DailyResetDay != dayKey {
		daily = 0
	}
	monthly := qu.MonthlyUSDUsed
	if qu.MonthlyResetMonth != monthKey {
		monthly = 0
	}
	return daily, monthly, true
}

// DeleteQuotaUsage removes persisted quota usage for a deleted account.
func (s *FileStore) DeleteQuotaUsage(accountID string) {
	if accountID == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.quotaUsage[accountID]; ok {
		delete(s.quotaUsage, accountID)
		_ = s.persistLocked()
	}
}
